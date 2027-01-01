// TraceCoach 前端 API 封装（原生 fetch，与后端 server.py 路由一一对应）

export class ApiError extends Error {
  constructor(message, status = 0, payload = null) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.payload = payload;
  }
}

async function request(path, { method = 'GET', body = null, timeoutMs = 90000 } = {}) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  const opts = {
    method,
    headers: { Accept: 'application/json' },
    signal: controller.signal,
    cache: 'no-store',
  };
  if (body !== null && body !== undefined) {
    opts.headers['Content-Type'] = 'application/json';
    opts.body = JSON.stringify(body);
  }
  let resp;
  try {
    resp = await fetch(path, opts);
  } catch (err) {
    const msg = err && err.name === 'AbortError'
      ? `请求超时（${Math.round(timeoutMs / 1000)}s）：${path}`
      : `无法连接 TraceCoach 本地服务：${(err && err.message) || err}`;
    throw new ApiError(msg, 0, null);
  } finally {
    clearTimeout(timer);
  }

  let data = null;
  try {
    data = await resp.json();
  } catch (_) {
    throw new ApiError(`服务端返回非 JSON 响应（HTTP ${resp.status}）`, resp.status, null);
  }
  if (!resp.ok || (data && data.ok === false)) {
    const msg = (data && data.error) || `请求失败（HTTP ${resp.status}）`;
    throw new ApiError(msg, resp.status, data);
  }
  return data;
}

export function getState() {
  return request('/api/state');
}

export async function listRatlines(net = '', limit = 100) {
  const qs = new URLSearchParams();
  if (net) qs.set('net', net);
  qs.set('limit', String(limit));
  const data = await request(`/api/ratlines?${qs.toString()}`);
  return Array.isArray(data.ratlines) ? data.ratlines : [];
}

export function selectTarget(payload = {}) {
  return request('/api/select', { method: 'POST', body: payload });
}

export function guide(payload = {}) {
  return request('/api/guide', { method: 'POST', body: payload });
}

export function inspectTracks(payload = {}) {
  return request('/api/inspect', { method: 'POST', body: payload });
}

export function applyPlan(save = false) {
  return request('/api/apply', { method: 'POST', body: { save: Boolean(save) } });
}

export function undo() {
  return request('/api/undo', { method: 'POST', body: {} });
}

export function clearOverlay() {
  return request('/api/clear', { method: 'POST', body: {} });
}

export function showOnCanvas() {
  return request('/api/show', { method: 'POST', body: {} });
}

export function poll(autoFollow = true) {
  return request(`/api/poll?autoFollow=${autoFollow ? '1' : '0'}`, { timeoutMs: 20000 });
}
