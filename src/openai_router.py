"""
OpenAI Router - Handles OpenAI format API requests
处理OpenAI格式请求的路由模块
"""

import asyncio
import json
import time
import uuid
from typing import Any, Callable, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse

from config import (
    get_anti_truncation_max_attempts,
    get_codex_api_key,
    get_codex_base_url,
)
from src.utils import (
    get_available_models,
    get_base_model_from_feature_model,
    get_base_model_name,
    is_anti_truncation_model,
    is_codex_model,
    is_fake_streaming_model,
    authenticate_bearer,
)
from log import log

from .anti_truncation import apply_anti_truncation_to_stream
from .api_key_manager import ApiKeyContext, get_api_key_manager
from .credential_manager import CredentialManager
from .gcli_chat_api import send_gemini_request
from .httpx_client import get_streaming_post_context, safe_post_async
from .models import ChatCompletionRequest, Model, ModelList
from .openai_transfer import (
    _convert_usage_metadata,
    gemini_response_to_openai,
    gemini_stream_chunk_to_openai,
    openai_request_to_gemini_payload,
)
from .task_manager import create_managed_task

# 创建路由器
router = APIRouter()

# 全局凭证管理器实例
credential_manager = None


async def get_credential_manager():
    """获取全局凭证管理器实例"""
    global credential_manager
    if not credential_manager:
        credential_manager = CredentialManager()
        await credential_manager.initialize()
    return credential_manager


def _normalize_codex_base_url(base_url: str) -> str:
    normalized = base_url.rstrip("/")
    if normalized.endswith("/v1"):
        return normalized
    return f"{normalized}/v1"


async def forward_codex_request(
    raw_data: dict,
    ctx: ApiKeyContext,
    model_name: str,
    start_time: float,
    key_manager: "APIKeyManager",
    endpoint: str,
) -> StreamingResponse | JSONResponse:
    base_url = await get_codex_base_url()
    if not base_url:
        raise HTTPException(status_code=500, detail="未配置 CODEX_BASE_URL")

    api_key = await get_codex_api_key()
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    request_url = f"{_normalize_codex_base_url(base_url)}/chat/completions"
    is_streaming = bool(raw_data.get("stream"))
    status_code = 200
    usage: Optional[Dict[str, Any]] = None
    error_message: Optional[str] = None

    async def finalize_request():
        latency_ms = (time.monotonic() - start_time) * 1000
        await key_manager.release_slot(ctx)
        await key_manager.record_request(ctx, endpoint, model_name, status_code, latency_ms, usage, error_message)

    if not is_streaming:
        try:
            response = await safe_post_async(request_url, json=raw_data, headers=headers, timeout=60.0)
            response_data = response.json()
            usage = response_data.get("usage")
            return JSONResponse(content=response_data)
        except HTTPException as exc:
            status_code = exc.status_code
            error_message = str(exc.detail)
            raise
        except Exception as exc:
            status_code = 500
            error_message = str(exc)
            raise HTTPException(status_code=500, detail="Codex 上游请求失败")
        finally:
            await finalize_request()

    async def stream_generator():
        nonlocal status_code, usage, error_message
        try:
            async with get_streaming_post_context(
                request_url, json=raw_data, headers=headers, timeout=None
            ) as response:
                status_code = response.status_code
                if status_code >= 400:
                    error_text = await response.aread()
                    error_message = error_text.decode(errors="ignore") if isinstance(error_text, (bytes, bytearray)) else str(error_text)
                    raise HTTPException(status_code=status_code, detail="Codex 上游返回错误")

                async for line in response.aiter_lines():
                    if not line:
                        continue
                    if line.startswith("data: "):
                        payload = line[6:]
                        if payload.strip() == "[DONE]":
                            yield "data: [DONE]\n\n"
                            break
                        try:
                            data_obj = json.loads(payload)
                            if isinstance(data_obj, dict) and data_obj.get("usage"):
                                usage = data_obj.get("usage")
                        except json.JSONDecodeError:
                            pass
                        yield f"{line}\n\n"
                    else:
                        yield f"{line}\n"
        except HTTPException as exc:
            error_message = str(exc.detail)
            raise
        except Exception as exc:
            error_message = str(exc)
            raise
        finally:
            await finalize_request()

    return StreamingResponse(stream_generator(), media_type="text/event-stream")

@router.get("/v1/models", response_model=ModelList)
async def list_models():
    """返回OpenAI格式的模型列表"""
    models = get_available_models("openai")
    return ModelList(data=[Model(id=m) for m in models])


@router.post("/v1/chat/completions")
async def chat_completions(
    request: Request,
    ctx: ApiKeyContext = Depends(authenticate_bearer)
):
    """处理OpenAI格式的聊天完成请求"""

    # 获取原始请求数据
    try:
        raw_data = await request.json()
    except Exception as e:
        log.error(f"Failed to parse JSON request: {e}")
        raise HTTPException(status_code=400, detail=f"Invalid JSON: {str(e)}")

    # 创建请求对象
    try:
        request_data = ChatCompletionRequest(**raw_data)
    except Exception as e:
        log.error(f"Request validation failed: {e}")
        raise HTTPException(status_code=400, detail=f"Request validation error: {str(e)}")

    # 健康检查
    if (
        len(request_data.messages) == 1
        and getattr(request_data.messages[0], "role", None) == "user"
        and getattr(request_data.messages[0], "content", None) == "Hi"
    ):
        return JSONResponse(
            content={
                "choices": [{"message": {"role": "assistant", "content": "gcli2api正常工作中"}}]
            }
        )

    key_manager = await get_api_key_manager()
    await key_manager.acquire_slot(ctx)
    start_time = time.monotonic()
    endpoint = "/v1/chat/completions"
    status_code = 200
    usage: Optional[Dict[str, Any]] = None
    error_message: Optional[str] = None

    # 限制max_tokens
    if getattr(request_data, "max_tokens", None) is not None and request_data.max_tokens > 65535:
        request_data.max_tokens = 65535

    # 覆写 top_k 为 64
    setattr(request_data, "top_k", 64)

    # 过滤空消息
    filtered_messages = []
    for m in request_data.messages:
        content = getattr(m, "content", None)
        if content:
            if isinstance(content, str) and content.strip():
                filtered_messages.append(m)
            elif isinstance(content, list) and len(content) > 0:
                has_valid_content = False
                for part in content:
                    if isinstance(part, dict):
                        if part.get("type") == "text" and part.get("text", "").strip():
                            has_valid_content = True
                            break
                        elif part.get("type") == "image_url" and part.get("image_url", {}).get(
                            "url"
                        ):
                            has_valid_content = True
                            break
                if has_valid_content:
                    filtered_messages.append(m)

    request_data.messages = filtered_messages

    # 处理模型名称和功能检测
    model = request_data.model
    use_fake_streaming = is_fake_streaming_model(model)
    use_anti_truncation = is_anti_truncation_model(model)

    # Codex 模型走 OpenAI 兼容上游转发
    if is_codex_model(model):
        base_model = get_base_model_name(get_base_model_from_feature_model(model))
        request_data.model = base_model
        raw_data["model"] = base_model
        return await forward_codex_request(raw_data, ctx, model, start_time, key_manager, endpoint)

    # 获取基础模型名
    real_model = get_base_model_from_feature_model(model)
    request_data.model = real_model

    # 获取凭证管理器
    from src.credential_manager import get_credential_manager

    cred_mgr = await get_credential_manager()

    # 获取有效凭证
    credential_result = await cred_mgr.get_valid_credential()
    if not credential_result:
        log.error("当前无可用凭证，请去控制台获取")
        raise HTTPException(status_code=500, detail="当前无可用凭证，请去控制台获取")

    current_file = credential_result
    log.debug(f"Using credential: {current_file}")

    # 转换为Gemini API payload格式
    try:
        api_payload = await openai_request_to_gemini_payload(request_data)
    except Exception as e:
        log.error(f"OpenAI to Gemini conversion failed: {e}")
        raise HTTPException(status_code=500, detail="Request conversion failed")

    # 处理假流式
    if use_fake_streaming and getattr(request_data, "stream", False):
        request_data.stream = False

        async def on_complete(final_status: int, final_usage: Optional[Dict[str, Any]], error: Optional[str]) -> None:
            latency_ms = (time.monotonic() - start_time) * 1000
            await key_manager.release_slot(ctx)
            await key_manager.record_request(ctx, endpoint, model, final_status, latency_ms, final_usage, error)

        return await fake_stream_response(api_payload, cred_mgr, on_complete=on_complete)

    # 处理抗截断 (仅流式传输时有效)
    is_streaming = getattr(request_data, "stream", False)
    if use_anti_truncation and is_streaming:
        log.info("启用流式抗截断功能")
        max_attempts = await get_anti_truncation_max_attempts()

        # 使用流式抗截断处理器
        gemini_response = await apply_anti_truncation_to_stream(
            lambda api_payload: send_gemini_request(api_payload, is_streaming, cred_mgr),
            api_payload,
            max_attempts,
        )

        async def on_complete(final_status: int, final_usage: Optional[Dict[str, Any]], error: Optional[str]) -> None:
            latency_ms = (time.monotonic() - start_time) * 1000
            await key_manager.release_slot(ctx)
            await key_manager.record_request(ctx, endpoint, model, final_status, latency_ms, final_usage, error)

        return await convert_streaming_response(gemini_response, model, on_complete=on_complete)
    elif use_anti_truncation and not is_streaming:
        log.warning("抗截断功能仅在流式传输时有效，非流式请求将忽略此设置")

    # 发送请求（429重试已在google_api_client中处理）
    is_streaming = getattr(request_data, "stream", False)
    log.debug(f"Sending request: streaming={is_streaming}, model={real_model}")

    try:
        response = await send_gemini_request(api_payload, is_streaming, cred_mgr)

        # 如果是流式响应，直接返回
        if is_streaming:
            async def on_complete(final_status: int, final_usage: Optional[Dict[str, Any]], error: Optional[str]) -> None:
                latency_ms = (time.monotonic() - start_time) * 1000
                await key_manager.release_slot(ctx)
                await key_manager.record_request(ctx, endpoint, model, final_status, latency_ms, final_usage, error)

            return await convert_streaming_response(response, model, on_complete=on_complete)

        # 转换非流式响应
        if hasattr(response, "body"):
            response_data = json.loads(
                response.body.decode() if isinstance(response.body, bytes) else response.body
            )
        else:
            response_data = json.loads(
                response.content.decode()
                if isinstance(response.content, bytes)
                else response.content
            )

        openai_response = gemini_response_to_openai(response_data, model)
        usage = openai_response.get("usage")
        return JSONResponse(content=openai_response)

    except HTTPException as exc:
        status_code = exc.status_code
        error_message = str(exc.detail)
        raise
    except Exception as exc:
        log.error(f"Response conversion failed: {exc}")
        status_code = 500
        error_message = str(exc)
        raise HTTPException(status_code=500, detail="Response conversion failed")
    finally:
        if not is_streaming:
            latency_ms = (time.monotonic() - start_time) * 1000
            await key_manager.release_slot(ctx)
            await key_manager.record_request(ctx, endpoint, model, status_code, latency_ms, usage, error_message)


async def fake_stream_response(
    api_payload: dict,
    cred_mgr: CredentialManager,
    on_complete: Optional[Callable[[int, Optional[Dict[str, Any]], Optional[str]], None]] = None,
) -> StreamingResponse:
    """处理假流式响应"""

    async def stream_generator():
        status_code = 200
        usage: Optional[Dict[str, Any]] = None
        error_message: Optional[str] = None
        try:
            # 发送心跳
            heartbeat = {
                "choices": [
                    {
                        "index": 0,
                        "delta": {"role": "assistant", "content": ""},
                        "finish_reason": None,
                    }
                ]
            }
            yield f"data: {json.dumps(heartbeat)}\n\n".encode()

            # 异步发送实际请求
            async def get_response():
                return await send_gemini_request(api_payload, False, cred_mgr)

            # 创建请求任务
            response_task = create_managed_task(get_response(), name="openai_fake_stream_request")

            try:
                # 每3秒发送一次心跳，直到收到响应
                while not response_task.done():
                    await asyncio.sleep(3.0)
                    if not response_task.done():
                        yield f"data: {json.dumps(heartbeat)}\n\n".encode()

                # 获取响应结果
                response = await response_task

            except asyncio.CancelledError:
                # 取消任务并传播取消
                response_task.cancel()
                try:
                    await response_task
                except asyncio.CancelledError:
                    pass
                raise
            except Exception as e:
                # 取消任务并处理其他异常
                response_task.cancel()
                try:
                    await response_task
                except asyncio.CancelledError:
                    pass
                log.error(f"Fake streaming request failed: {e}")
                raise

            # 发送实际请求
            # response 已在上面获取

            # 处理结果
            if hasattr(response, "body"):
                body_str = (
                    response.body.decode()
                    if isinstance(response.body, bytes)
                    else str(response.body)
                )
            elif hasattr(response, "content"):
                body_str = (
                    response.content.decode()
                    if isinstance(response.content, bytes)
                    else str(response.content)
                )
            else:
                body_str = str(response)

            try:
                response_data = json.loads(body_str)

                # 从Gemini响应中提取内容，使用思维链分离逻辑
                content = ""
                reasoning_content = ""
                if "candidates" in response_data and response_data["candidates"]:
                    # Gemini格式响应 - 使用思维链分离
                    from .openai_transfer import _extract_content_and_reasoning

                    candidate = response_data["candidates"][0]
                    if "content" in candidate and "parts" in candidate["content"]:
                        parts = candidate["content"]["parts"]
                        content, reasoning_content = _extract_content_and_reasoning(parts)
                elif "choices" in response_data and response_data["choices"]:
                    # OpenAI格式响应
                    content = response_data["choices"][0].get("message", {}).get("content", "")

                # 如果没有正常内容但有思维内容，给出警告
                if not content and reasoning_content:
                    log.warning("Fake stream response contains only thinking content")
                    content = "[模型正在思考中，请稍后再试或重新提问]"

                if content:
                    # 构建响应块，包括思维内容（如果有）
                    delta = {"role": "assistant", "content": content}
                    if reasoning_content:
                        delta["reasoning_content"] = reasoning_content

                    # 转换usageMetadata为OpenAI格式
                    usage = _convert_usage_metadata(response_data.get("usageMetadata"))

                    # 构建完整的OpenAI格式的流式响应块
                    content_chunk = {
                        "id": str(uuid.uuid4()),
                        "object": "chat.completion.chunk",
                        "created": int(time.time()),
                        "model": "gcli2api-streaming",
                        "choices": [{"index": 0, "delta": delta, "finish_reason": "stop"}],
                    }

                    # 只有在有usage数据时才添加usage字段（确保在最后一个chunk中）
                    if usage:
                        content_chunk["usage"] = usage

                    yield f"data: {json.dumps(content_chunk)}\n\n".encode()
                else:
                    log.warning(f"No content found in response: {response_data}")
                    # 如果完全没有内容，提供默认回复
                    error_chunk = {
                        "id": str(uuid.uuid4()),
                        "object": "chat.completion.chunk",
                        "created": int(time.time()),
                        "model": "gcli2api-streaming",
                        "choices": [
                            {
                                "index": 0,
                                "delta": {"role": "assistant", "content": "[响应为空，请重新尝试]"},
                                "finish_reason": "stop",
                            }
                        ],
                    }
                    yield f"data: {json.dumps(error_chunk)}\n\n".encode()
            except json.JSONDecodeError:
                error_chunk = {
                    "id": str(uuid.uuid4()),
                    "object": "chat.completion.chunk",
                    "created": int(time.time()),
                    "model": "gcli2api-streaming",
                    "choices": [
                        {
                            "index": 0,
                            "delta": {"role": "assistant", "content": body_str},
                            "finish_reason": "stop",
                        }
                    ],
                }
                yield f"data: {json.dumps(error_chunk)}\n\n".encode()

            yield "data: [DONE]\n\n".encode()

        except Exception as e:
            log.error(f"Fake streaming error: {e}")
            status_code = 500
            error_message = str(e)
            error_chunk = {
                "id": str(uuid.uuid4()),
                "object": "chat.completion.chunk",
                "created": int(time.time()),
                "model": "gcli2api-streaming",
                "choices": [
                    {
                        "index": 0,
                        "delta": {"role": "assistant", "content": f"Error: {str(e)}"},
                        "finish_reason": "stop",
                    }
                ],
            }
            yield f"data: {json.dumps(error_chunk)}\n\n".encode()
            yield "data: [DONE]\n\n".encode()
        finally:
            if on_complete:
                await on_complete(status_code, usage, error_message)

    return StreamingResponse(stream_generator(), media_type="text/event-stream")


async def convert_streaming_response(
    gemini_response,
    model: str,
    on_complete: Optional[Callable[[int, Optional[Dict[str, Any]], Optional[str]], None]] = None,
) -> StreamingResponse:
    """转换流式响应为OpenAI格式"""
    response_id = str(uuid.uuid4())

    async def openai_stream_generator():
        status_code = 200
        usage: Optional[Dict[str, Any]] = None
        error_message: Optional[str] = None
        try:
            # 处理不同类型的响应对象
            if hasattr(gemini_response, "body_iterator"):
                # FastAPI StreamingResponse
                async for chunk in gemini_response.body_iterator:
                    if not chunk:
                        continue

                    # 处理不同数据类型的startswith问题
                    if isinstance(chunk, bytes):
                        if not chunk.startswith(b"data: "):
                            continue
                        payload = chunk[len(b"data: ") :]
                    else:
                        chunk_str = str(chunk)
                        if not chunk_str.startswith("data: "):
                            continue
                        payload = chunk_str[len("data: ") :].encode()
                    try:
                        gemini_chunk = json.loads(payload.decode())
                        openai_chunk = gemini_stream_chunk_to_openai(
                            gemini_chunk, model, response_id
                        )
                        if isinstance(openai_chunk, dict) and openai_chunk.get("usage"):
                            usage = openai_chunk.get("usage")
                        yield f"data: {json.dumps(openai_chunk, separators=(',', ':'))}\n\n".encode()
                    except json.JSONDecodeError:
                        continue
            else:
                # 其他类型的响应，尝试直接处理
                log.warning(f"Unexpected response type: {type(gemini_response)}")
                error_chunk = {
                    "id": response_id,
                    "object": "chat.completion.chunk",
                    "created": int(time.time()),
                    "model": model,
                    "choices": [
                        {
                            "index": 0,
                            "delta": {"role": "assistant", "content": "Response type error"},
                            "finish_reason": "stop",
                        }
                    ],
                }
                yield f"data: {json.dumps(error_chunk)}\n\n".encode()

            # 发送结束标记
            yield "data: [DONE]\n\n".encode()

        except Exception as e:
            log.error(f"Stream conversion error: {e}")
            status_code = 500
            error_message = str(e)
            error_chunk = {
                "id": response_id,
                "object": "chat.completion.chunk",
                "created": int(time.time()),
                "model": model,
                "choices": [
                    {
                        "index": 0,
                        "delta": {"role": "assistant", "content": f"Stream error: {str(e)}"},
                        "finish_reason": "stop",
                    }
                ],
            }
            yield f"data: {json.dumps(error_chunk)}\n\n".encode()
            yield "data: [DONE]\n\n".encode()
        finally:
            if on_complete:
                await on_complete(status_code, usage, error_message)

    return StreamingResponse(openai_stream_generator(), media_type="text/event-stream")
