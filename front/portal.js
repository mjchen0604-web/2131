const PortalState = {
  apiKey: '',
  autoTimer: null,
};

function setPortalStatus(message, type = 'info') {
  const statusEl = document.getElementById('portalLoginStatus');
  if (!statusEl) return;
  statusEl.textContent = message;
  statusEl.className = `status ${type}`;
  statusEl.classList.remove('hidden');
}

function hidePortalStatus() {
  const statusEl = document.getElementById('portalLoginStatus');
  if (statusEl) statusEl.classList.add('hidden');
}

function getPortalHeaders() {
  return {
    'Content-Type': 'application/json',
    'Authorization': `Bearer ${PortalState.apiKey}`
  };
}

async function portalLogin() {
  const keyInput = document.getElementById('portalApiKey');
  const apiKey = keyInput ? keyInput.value.trim() : '';
  if (!apiKey) {
    setPortalStatus('请输入 API Key', 'error');
    return;
  }
  PortalState.apiKey = apiKey;
  localStorage.setItem('mj3gc_portal_key', apiKey);

  try {
    const response = await fetch('./portal/usage', {
      headers: getPortalHeaders()
    });
    const data = await response.json();

    if (!response.ok) {
      setPortalStatus(data.detail || 'API Key 无效', 'error');
      return;
    }

    hidePortalStatus();
    document.getElementById('portalLogin').classList.add('hidden');
    document.getElementById('portalMain').classList.remove('hidden');
    updatePortalUsage(data);
    updatePortalAccessInfo();
    portalLoadLogs();
    startPortalAutoRefresh();
  } catch (error) {
    setPortalStatus(`登录失败: ${error.message}`, 'error');
  }
}

function portalLogout() {
  localStorage.removeItem('mj3gc_portal_key');
  PortalState.apiKey = '';
  stopPortalAutoRefresh();
  document.getElementById('portalMain').classList.add('hidden');
  document.getElementById('portalLogin').classList.remove('hidden');
  const keyInput = document.getElementById('portalApiKey');
  if (keyInput) keyInput.value = '';
}

async function portalRefresh() {
  await portalLoadUsage();
  await portalLoadLogs();
}

async function portalLoadUsage() {
  try {
    const response = await fetch('./portal/usage', { headers: getPortalHeaders() });
    const data = await response.json();
    if (!response.ok) {
      throw new Error(data.detail || '获取使用信息失败');
    }
    updatePortalUsage(data);
  } catch (error) {
    const logsEl = document.getElementById('portalLogs');
    if (logsEl) logsEl.textContent = `加载失败: ${error.message}`;
  }
}

function updatePortalUsage(data) {
  const grid = document.getElementById('portalUsageGrid');
  if (!grid) return;

  const remaining = data.remaining === null || data.remaining === undefined ? '无限制' : data.remaining;
  const total = data.total_limit > 0 ? data.total_limit : '无限制';
  const usdQuota = data.quota_usd && data.quota_usd > 0 ? data.quota_usd : null;
  const usdUsed = data.usd_used ?? 0;
  const remainingUsd = data.remaining_usd ?? null;
  const priceInput = data.price_input_per_m ?? 0;
  const priceCached = data.price_cached_input_per_m ?? 0;
  const priceOutput = data.price_output_per_m ?? 0;
  const formatUsd = (value) => {
    if (value === null || value === undefined) return '无限制';
    const num = Number(value);
    if (Number.isNaN(num)) return value;
    return num.toFixed(6);
  };

  grid.innerHTML = `
    <div class="field">
      <label>标签</label>
      <input type="text" value="${data.label || '未命名'}" readonly />
    </div>
    <div class="field">
      <label>绑定用户</label>
      <input type="text" value="${data.user_id || '未绑定'}" readonly />
    </div>
    <div class="field">
      <label>总次数上限</label>
      <input type="text" value="${total}" readonly />
    </div>
    <div class="field">
      <label>已使用次数</label>
      <input type="text" value="${data.used_count || 0}" readonly />
    </div>
    <div class="field">
      <label>剩余额度</label>
      <input type="text" value="${remaining}" readonly />
    </div>
    <div class="field">
      <label>并发上限</label>
      <input type="text" value="${data.concurrency_limit || 0}" readonly />
    </div>
    <div class="field">
      <label>余额额度（US$）</label>
      <input type="text" value="${formatUsd(usdQuota)}" readonly />
    </div>
    <div class="field">
      <label>已用金额（US$）</label>
      <input type="text" value="${formatUsd(usdUsed)}" readonly />
    </div>
    <div class="field">
      <label>剩余金额（US$）</label>
      <input type="text" value="${formatUsd(remainingUsd)}" readonly />
    </div>
    <div class="field">
      <label>输入价格（US$ / 1M）</label>
      <input type="text" value="${formatUsd(priceInput)}" readonly />
    </div>
    <div class="field">
      <label>缓存输入价格（US$ / 1M）</label>
      <input type="text" value="${formatUsd(priceCached)}" readonly />
    </div>
    <div class="field">
      <label>输出价格（US$ / 1M）</label>
      <input type="text" value="${formatUsd(priceOutput)}" readonly />
    </div>
  `;

  const tag = document.getElementById('portalKeyTag');
  if (tag) {
    tag.textContent = `API Key: ${data.api_key.slice(0, 6)}...`;
  }
}

function updatePortalAccessInfo() {
  const base = window.location.origin;
  const openaiBase = document.getElementById('portalOpenaiBase');
  const headerEl = document.getElementById('portalAuthHeader');
  if (openaiBase) openaiBase.value = `${base}/v1`;
  if (headerEl) headerEl.value = `Bearer ${PortalState.apiKey}`;
}

function formatLogTime(timestamp) {
  if (!timestamp) return '-';
  const date = new Date(timestamp * 1000);
  return date.toLocaleString();
}

async function portalLoadLogs() {
  const logsEl = document.getElementById('portalLogs');
  if (!logsEl) return;

  try {
    const response = await fetch('./portal/logs?limit=200', {
      headers: getPortalHeaders()
    });
    const data = await response.json();
    if (!response.ok) {
      throw new Error(data.detail || '获取日志失败');
    }

    if (!Array.isArray(data.items) || data.items.length === 0) {
      logsEl.textContent = '暂无日志';
      return;
    }

    logsEl.textContent = data.items.map(item => {
      const timeStr = formatLogTime(item.created_at);
      const status = item.status_code || '-';
      const model = item.model || '-';
      const endpoint = item.endpoint || '-';
      const tokens = item.total_tokens || 0;
      const error = item.error ? ` | ${item.error}` : '';
      return `[${timeStr}] ${status} ${model} ${endpoint} tokens=${tokens}${error}`;
    }).join('\n');

    if (document.getElementById('portalLogAuto')?.checked) {
      logsEl.scrollTop = logsEl.scrollHeight;
    }
  } catch (error) {
    logsEl.textContent = `加载失败: ${error.message}`;
  }
}

function startPortalAutoRefresh() {
  stopPortalAutoRefresh();
  const checkbox = document.getElementById('portalLogAuto');
  if (!checkbox) return;

  PortalState.autoTimer = setInterval(() => {
    if (checkbox.checked && PortalState.apiKey) {
      portalLoadLogs();
    }
  }, 4000);
}

function stopPortalAutoRefresh() {
  if (PortalState.autoTimer) {
    clearInterval(PortalState.autoTimer);
    PortalState.autoTimer = null;
  }
}

window.addEventListener('DOMContentLoaded', () => {
  const saved = localStorage.getItem('mj3gc_portal_key');
  if (saved) {
    PortalState.apiKey = saved;
    document.getElementById('portalApiKey').value = saved;
    portalLogin();
  }

  const checkbox = document.getElementById('portalLogAuto');
  if (checkbox) {
    checkbox.addEventListener('change', () => {
      if (checkbox.checked) {
        portalLoadLogs();
      }
    });
  }
});
