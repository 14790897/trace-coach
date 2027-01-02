// TraceCoach 前端入口：事件绑定、动作编排与 ~1.5s 定时轮询

import * as api from './api.js';
import {
  getState as getStore,
  subscribe,
  emit,
  setServerData,
  setRatlines,
  setBusy,
  setNotice,
  pushClientLog,
  recordPushedEvents,
  clearLocalLogs,
} from './state.js';
import { renderAll, renderNetFilter, renderRatlineSelect } from './components.js';

subscribe((store) => renderAll(store));

const $ = (id) => document.getElementById(id);

let sliderDragging = false;
let pollInFlight = false;
let netFilterInflight = false;

// ------------------------------------------------------------------
// 工具
// ------------------------------------------------------------------
function syncSliderFromData() {
  const data = getStore().data;
  const slider = $('current-slider');
  const out = $('current-value');
  if (!slider || sliderDragging) return;
  let val = 500;
  if (data && data.plan && data.plan.params && data.plan.params.current_ma != null) {
    val = Number(data.plan.params.current_ma);
  } else if (data && data.current_ma != null) {
    val = Number(data.current_ma);
  }
  if (!Number.isFinite(val) || val <= 0) val = 500;
  val = Math.max(Number(slider.min), Math.min(Number(slider.max), val));
  slider.value = String(Math.round(val / Number(slider.step)) * Number(slider.step));
  out.textContent = `${slider.value} mA`;
}

function buildLlmParams() {
  const enabled = $('llm-enabled').checked;
  if (!enabled) return { use_llm: false };
  const p = { use_llm: true };
  const prov = $('llm-provider').value.trim();
  const model = $('llm-model').value.trim();
  const baseUrl = $('llm-base-url').value.trim();
  const key = $('llm-api-key').value;
  if (prov) p.provider = prov;
  if (model) p.model = model;
  if (baseUrl) p.base_url = baseUrl;
  if (key) p.api_key = key; // 只在请求体内传到本机后端内存，用完即弃，绝不写日志
  return p;
}

function buildDiffPeerFields() {
  const peerEl = $('diff-peer-net');
  const tolEl = $('diff-skew-tol');
  const out = {};
  const peer = peerEl && peerEl.value ? peerEl.value.trim() : '';
  if (peer) out.peer_net = peer;
  if (tolEl && tolEl.value !== '') {
    const tol = Number(tolEl.value);
    if (Number.isFinite(tol) && tol > 0) out.diff_skew_tol_mil = tol;
  }
  return out;
}

function summarizeResponse(res) {
  const plan = (res && res.plan) || (res && res.state && res.state.plan) || null;
  const report = (res && res.report) || (res && res.state && res.state.report) || null;
  const parts = [];
  if (res && res.status && report) parts.push(`检查 ${res.status}`);
  else if (report && res && res.report) parts.push(`检查 ${report.status}`);
  if (plan && (!report || (res && (res.status || res.report)))) {
    parts.push(`网络 ${plan.net} 推荐线宽 ${plan.recommended_width_mil}mil`);
  } else if (plan) {
    parts.push(`网络 ${plan.net} · 推荐 ${plan.recommended_width_mil}mil`);
  }
  if (res && typeof res.appliedCount === 'number') parts.push(`appliedCount=${res.appliedCount}`);
  if (res && res.undone !== undefined) parts.push(`undone=${res.undone}`);
  return parts.join('；');
}

async function runAction(label, fn, { refreshRatlinesAfter = false } = {}) {
  const store = getStore();
  if (store.busy) return;
  setBusy(true, label);
  setNotice('');
  emit('busy');
  const t0 = performance.now();
  try {
    const res = await fn();
    const dt = Math.round(performance.now() - t0);
    setServerData(res, { bumpView: true });
    const summary = summarizeResponse(res);
    pushClientLog(`${label} 完成（${dt}ms）${summary ? '：' + summary : ''}`);
    if (refreshRatlinesAfter) {
      try {
        const list = await api.listRatlines($('net-filter').value || '', 100);
        setRatlines(list);
      } catch (_) { /* 列表刷新失败不影响主结果 */ }
    }
  } catch (err) {
    const msg = err && err.message ? err.message : String(err);
    pushClientLog(`${label} 失败：${msg}`);
    setNotice(`${label}失败：${msg}`, 'error');
  } finally {
    setBusy(false);
    syncSliderFromData();
    emit('action-done');
  }
}

async function refreshRatlines(netFilter = '') {
  try {
    const items = await api.listRatlines(netFilter, 100);
    setRatlines(items);
    emit('ratlines');
  } catch (err) {
    pushClientLog(`拉取飞线列表失败：${err.message || err}`);
    emit('ratlines');
  }
}

// ------------------------------------------------------------------
// 事件绑定
// ------------------------------------------------------------------
function bindEvents() {
  const slider = $('current-slider');
  slider.addEventListener('input', () => {
    sliderDragging = true;
    $('current-value').textContent = `${slider.value} mA`;
  });
  slider.addEventListener('change', () => {
    sliderDragging = false;
    const cur = Number(slider.value);
    $('current-value').textContent = `${slider.value} mA`;
    runAction(`负载电流调整至 ${cur}mA`, () => api.guide({
      current_ma: cur,
      user_prompt: $('user-prompt').value,
      params: buildLlmParams(),
    }));
  });
  slider.addEventListener('blur', () => { sliderDragging = false; });

  $('ratline-select').addEventListener('change', (ev) => {
    const rid = ev.target.value;
    if (!rid) return;
    runAction(`选中飞线 ${rid.slice(0, 22)}…`, () => api.selectTarget({ ratline_id: rid }), { refreshRatlinesAfter: false });
  });

  $('net-filter').addEventListener('change', async (ev) => {
    if (netFilterInflight) return;
    netFilterInflight = true;
    try {
      await refreshRatlines(ev.target.value || '');
    } finally {
      netFilterInflight = false;
    }
  });

  $('btn-read-canvas').addEventListener('click', () => {
    const data = getStore().data;
    if (data && data.mode === 'offline') {
      setNotice('当前是「离线演示模式（未连接 EDA 画布）」，没有真实画布可选中。请直接通过上方下拉框选飞线，或启动时去掉 --offline-only 使用 live 模式。', 'info');
      pushClientLog('点击「读取画布当前选中」：当前离线模式，提示改用下拉框选线');
      emit('notice');
      return;
    }
    runAction('读取画布当前选中', () => api.selectTarget({ read_canvas: true }));
  });

  $('btn-refresh-ratlines').addEventListener('click', () => refreshRatlines($('net-filter').value || ''));

  $('btn-guide').addEventListener('click', () => {
    const cur = Number(slider.value);
    runAction('生成指导', () => api.guide({
      current_ma: cur,
      user_prompt: $('user-prompt').value,
      params: buildLlmParams(),
    }));
  });

  $('btn-show').addEventListener('click', () => {
    runAction('在画布显示指导', () => api.showOnCanvas());
  });

  $('btn-sim-bad').addEventListener('click', () => {
    runAction('模拟画错并检查', () => api.inspectTracks({
      simulated_bad: true,
      current_ma: Number(slider.value),
      ...buildDiffPeerFields(),
    }), { refreshRatlinesAfter: true });
  });

  $('btn-inspect').addEventListener('click', () => {
    runAction('检查当前走线', () => api.inspectTracks({
      current_ma: Number(slider.value),
      ...buildDiffPeerFields(),
    }));
  });

  $('btn-apply').addEventListener('click', () => {
    runAction('帮我落这一段铜', () => api.applyPlan(false), { refreshRatlinesAfter: true });
  });

  $('btn-undo').addEventListener('click', () => {
    runAction('撤销上一步', () => api.undo(), { refreshRatlinesAfter: true });
  });

  $('btn-clear').addEventListener('click', () => {
    runAction('清除叠加', () => api.clearOverlay());
  });

  $('btn-refresh-view').addEventListener('click', async () => {
    const store = getStore();
    if (store.data && store.data.mode === 'offline') {
      emit('view-refresh');
      pushClientLog('已刷新离线 SVG 视图');
      emit('log');
    } else {
      // 通过 bump viewNonce 重新拉取最新截图
      setServerData(store.data, { bumpView: true });
      emit('view-refresh');
    }
  });

  $('auto-follow').addEventListener('change', (ev) => {
    getStore().autoFollow = Boolean(ev.target.checked);
    pushClientLog(`自动跟随已${getStore().autoFollow ? '开启' : '关闭'}`);
    emit('toggle');
  });

  $('alert-close').addEventListener('click', () => {
    setNotice('');
    emit('notice');
  });

  $('btn-clear-logs').addEventListener('click', () => {
    clearLocalLogs();
    emit('logs');
  });
}

// ------------------------------------------------------------------
// 定时轮询（每 1.5s）：接收 EDA 推送事件 + 非冷却期自动跟随画布选中
// ------------------------------------------------------------------
async function tickPoll() {
  const store = getStore();
  if (pollInFlight || store.busy || document.hidden || !store.data) return;
  pollInFlight = true;
  try {
    const res = await api.poll(store.autoFollow);
    let dirty = false;
    if (res && Array.isArray(res.events) && res.events.length) {
      recordPushedEvents(res.events);
      dirty = true;
    }
    if (res && res.changed && (res.state || res.plan)) {
      setServerData(res, { bumpView: true });
      const net = (res.plan && res.plan.net) || (res.target && res.target.net) || '';
      pushClientLog(`自动跟随画布选中：已切换到网络 ${net} 并生成指导`);
      syncSliderFromData();
      dirty = true;
    }
    if (dirty) emit('poll');
  } catch (err) {
    // 轮询偶发失败不打断界面，只在控制台记录
    console.debug('TraceCoach poll skipped:', err && err.message);
  } finally {
    pollInFlight = false;
  }
}

// ------------------------------------------------------------------
// 启动
// ------------------------------------------------------------------
async function bootstrap() {
  bindEvents();
  emit('init');
  try {
    const data = await api.getState();
    setServerData(data, { bumpView: true });
    if (Array.isArray(data.ratlines)) setRatlines(data.ratlines);
    syncSliderFromData();
    pushClientLog(`已连接 TraceCoach 服务（模式：${data.mode === 'offline' ? '离线演示' : 'live 画布联动'}，工程：${data.project_name}）`);
    emit('boot');
  } catch (err) {
    setNotice(`初始化失败：${err.message || err}`, 'error');
    pushClientLog(`初始化失败：${err.message || err}`);
    emit('boot-error');
    return;
  }

  // 初次拉取完整连线列表（上限 100 条用于下拉展示，左侧最多 200 条在 state 内）
  await refreshRatlines('');
  renderNetFilter(getStore());
  renderRatlineSelect(getStore());
  syncSliderFromData();

  setInterval(tickPoll, 1500);
  // 页面重新可见时立即补一次轮询
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden) tickPoll();
  });
}

bootstrap();
