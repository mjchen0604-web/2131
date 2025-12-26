"""API key manager for multi-customer access."""

from __future__ import annotations

import asyncio
import secrets
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from fastapi import HTTPException, status

from config import get_api_password
from log import log
from .storage_adapter import get_storage_adapter


@dataclass
class ApiKeyContext:
    api_key: str
    label: str = ""
    user_id: Optional[str] = None
    total_limit: int = 0
    used_count: int = 0
    concurrency_limit: int = 0
    quota_usd: float = 0.0
    enabled: bool = True
    is_master: bool = False

    @property
    def remaining(self) -> Optional[int]:
        if self.total_limit and self.total_limit > 0:
            return max(self.total_limit - self.used_count, 0)
        return None


class APIKeyManager:
    def __init__(self):
        self._storage = None
        self._initialized = False
        self._lock = asyncio.Lock()
        self._active_counts: Dict[str, int] = {}

    async def initialize(self) -> None:
        async with self._lock:
            if self._initialized:
                return
            self._storage = await get_storage_adapter()
            self._initialized = True

    async def _ensure_initialized(self) -> None:
        if not self._initialized:
            await self.initialize()

    async def generate_key(self) -> str:
        prefix = "sk-"
        token = secrets.token_urlsafe(24)
        return f"{prefix}{token}"

    async def list_api_keys(self) -> List[Dict[str, Any]]:
        await self._ensure_initialized()
        return await self._storage.list_api_keys()

    async def get_api_key(self, api_key: str) -> Optional[Dict[str, Any]]:
        await self._ensure_initialized()
        return await self._storage.get_api_key(api_key)

    async def create_api_key(
        self,
        label: str = "",
        user_id: Optional[str] = None,
        total_limit: int = 0,
        concurrency_limit: int = 0,
        quota_usd: float = 0.0,
        enabled: bool = True,
        api_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        await self._ensure_initialized()
        if not api_key:
            api_key = await self.generate_key()

        record = {
            "api_key": api_key,
            "label": label or "",
            "user_id": user_id,
            "total_limit": int(total_limit or 0),
            "used_count": 0,
            "concurrency_limit": int(concurrency_limit or 0),
            "quota_usd": float(quota_usd or 0.0),
            "enabled": bool(enabled),
        }

        ok = await self._storage.create_api_key(api_key, record)
        if not ok:
            raise HTTPException(status_code=500, detail="创建 API Key 失败")
        return await self._storage.get_api_key(api_key)

    async def update_api_key(self, api_key: str, updates: Dict[str, Any]) -> bool:
        await self._ensure_initialized()
        return await self._storage.update_api_key(api_key, updates)

    async def delete_api_key(self, api_key: str) -> bool:
        await self._ensure_initialized()
        return await self._storage.delete_api_key(api_key)

    async def validate_api_key(self, api_key: str) -> ApiKeyContext:
        await self._ensure_initialized()
        master_key = await get_api_password()

        if api_key == master_key:
            return ApiKeyContext(api_key=api_key, label="master", is_master=True)

        record = await self._storage.get_api_key(api_key)
        if not record:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="API Key 无效")

        if not record.get("enabled", True):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="API Key 已禁用")

        total_limit = int(record.get("total_limit") or 0)
        used_count = int(record.get("used_count") or 0)
        if total_limit > 0 and used_count >= total_limit:
            raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail="API Key 已用尽")

        return ApiKeyContext(
            api_key=api_key,
            label=record.get("label") or "",
            user_id=record.get("user_id"),
            total_limit=total_limit,
            used_count=used_count,
            concurrency_limit=int(record.get("concurrency_limit") or 0),
            quota_usd=float(record.get("quota_usd") or 0.0),
            enabled=bool(record.get("enabled", True)),
            is_master=False,
        )

    async def acquire_slot(self, ctx: ApiKeyContext) -> None:
        if ctx.is_master:
            return
        limit = int(ctx.concurrency_limit or 0)
        if limit <= 0:
            return
        async with self._lock:
            current = self._active_counts.get(ctx.api_key, 0)
            if current >= limit:
                raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail="并发超过上限")
            self._active_counts[ctx.api_key] = current + 1

    async def release_slot(self, ctx: ApiKeyContext) -> None:
        if ctx.is_master:
            return
        limit = int(ctx.concurrency_limit or 0)
        if limit <= 0:
            return
        async with self._lock:
            current = self._active_counts.get(ctx.api_key, 0)
            if current <= 1:
                self._active_counts.pop(ctx.api_key, None)
            else:
                self._active_counts[ctx.api_key] = current - 1

    async def record_request(
        self,
        ctx: ApiKeyContext,
        endpoint: str,
        model: Optional[str],
        status_code: int,
        latency_ms: float,
        usage: Optional[Dict[str, Any]] = None,
        error: Optional[str] = None,
    ) -> None:
        if ctx.is_master:
            return
        await self._ensure_initialized()

        try:
            await self._storage.increment_api_key_usage(ctx.api_key, 1)
            cached_tokens = 0
            if usage:
                cached_tokens = int(
                    usage.get("cached_tokens")
                    or ((usage.get("prompt_tokens_details") or {}).get("cached_tokens") or 0)
                    or ((usage.get("input_tokens_details") or {}).get("cached_tokens") or 0)
                )
            log_entry = {
                "api_key": ctx.api_key,
                "endpoint": endpoint,
                "model": model or "",
                "status_code": int(status_code),
                "prompt_tokens": int((usage or {}).get("prompt_tokens") or 0),
                "completion_tokens": int((usage or {}).get("completion_tokens") or 0),
                "total_tokens": int((usage or {}).get("total_tokens") or 0),
                "cached_tokens": cached_tokens,
                "latency_ms": float(latency_ms),
                "error": error,
                "created_at": time.time(),
            }
            await self._storage.record_api_key_log(log_entry)
        except Exception as exc:
            log.error(f"API key log failed: {exc}")


_api_key_manager: Optional[APIKeyManager] = None


async def get_api_key_manager() -> APIKeyManager:
    global _api_key_manager
    if _api_key_manager is None:
        _api_key_manager = APIKeyManager()
        await _api_key_manager.initialize()
    return _api_key_manager
