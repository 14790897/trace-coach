// TraceCoach 前端集中状态与订阅（零依赖轻量 store）

const store = {
  data: null,              // /api/state 或动作接口返回的状态字典
  ratlines: [],            // 当前下拉框展示的连线列表
  ratlinesSig: '',         // 避免无变化时重建下拉 DOM
  busy: false,
  busyLabel: '',
  autoFollow: true,
  viewNonce: 0,            // 仅在内容真实变化时自增，避免定时 poll 刷新闪烁
  notice: '',              // 提示信息（蓝/黄色横幅）
  noticeLevel: 'info',
  clientLogs: [],          // 浏览器侧操作日志（与后端 logs 合并显示）
  pushedEvents: [],        // 最近收到的 EDA 事件摘要
  hideLogsBefore: 0,       // “清空本地显示”点击时的时间戳
};

const listeners = new Set();

export function getState() {
  return store;
}

export function subscribe(fn) {
  listeners.add(fn);
  return () => listeners.delete(fn);
}

export function emit(reason = 'update') {
  for (const fn of listeners) {
    try {
      fn(store, reason);
    } catch (err) {
      console.error('TraceCoach render listener error:', err);
    }
  }
}

export function setServerData(data, { bumpView = false } = {}) {
  if (!data || typeof data !== 'object') return;
  // 有些接口把完整状态包在 data.state 中（例如 poll changed=true）
  const payload = (data.state && typeof data.state === 'object' && data.state.plan !== undefined)
    ? data.state
    : data;
  store.data = payload;
  if (bumpView) store.viewNonce += 1;
}

export function setRatlines(items) {
  store.ratlines = Array.isArray(items) ? items : [];
}

export function setBusy(flag, label = '') {
  store.busy = Boolean(flag);
  store.busyLabel = flag ? label : '';
}

export function setNotice(text, level = 'info') {
  store.notice = text || '';
  store.noticeLevel = level;
}

export function pushClientLog(message, tag = 'ui') {
  const now = new Date();
  const ts = now.toTimeString().slice(0, 8);
  store.clientLogs.push({ ts, text: String(message), tag, seq: now.getTime() + Math.random() });
  if (store.clientLogs.length > 120) {
    store.clientLogs = store.clientLogs.slice(-120);
  }
}

export function recordPushedEvents(events) {
  if (!Array.isArray(events) || !events.length) return;
  for (const ev of events) {
    store.pushedEvents.push({
      ts: new Date().toTimeString().slice(0, 8),
      text: `画布事件 ${ev.event_type || ev.event_kind || '(未知)'} · 选中 ${Array.isArray(ev.selectedIds) ? ev.selectedIds.length : 0} 个图元`,
      tag: 'eda-event',
      seq: Date.now() + Math.random(),
    });
  }
  if (store.pushedEvents.length > 50) {
    store.pushedEvents = store.pushedEvents.slice(-50);
  }
}

export function clearLocalLogs() {
  store.clientLogs = [];
  store.pushedEvents = [];
  store.hideLogsBefore = Date.now();
}
