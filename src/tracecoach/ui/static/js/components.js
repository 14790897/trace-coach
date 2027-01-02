// TraceCoach 各面板渲染组件（纯 DOM 构建 + SVG 字符串转义，防 XSS）

export function escapeHtml(value) {
  return String(value ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

function n(v, fallback = 0) {
  const f = Number(v);
  return Number.isFinite(f) ? f.toFixed(2) : String(fallback);
}

// 创建 HTML 元素（一律走 textContent，外部字符串绝不进 innerHTML）
function h(tag, attrs = {}, ...children) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === undefined || v === null || v === false) continue;
    if (k === 'class') el.className = String(v);
    else if (k === 'text') el.textContent = String(v);
    else if (k.startsWith('data-') || k === 'for' || k === 'title' || k === 'type' || k === 'value') {
      el.setAttribute(k, String(v));
    } else el.setAttribute(k, String(v));
  }
  for (const c of children.flat()) {
    if (c === null || c === undefined || c === false) continue;
    el.appendChild(typeof c === 'string' || typeof c === 'number' ? document.createTextNode(String(c)) : c);
  }
  return el;
}

function svgFromString(svgText) {
  const parser = new DOMParser();
  const doc = parser.parseFromString(svgText, 'image/svg+xml');
  const root = doc.documentElement;
  if (!root || root.nodeName.toLowerCase() !== 'svg' || doc.querySelector('parsererror')) {
    return h('div', { class: 'empty-state', text: 'SVG 解析失败' });
  }
  return document.importNode(root, true);
}

function mountSvg(container, svgText) {
  if (!container) return;
  container.replaceChildren(svgFromString(svgText));
}

function badge(text, kind = 'neutral') {
  return h('span', { class: `badge badge-${kind}`, text });
}

const ROLE_KIND = {
  power: 'ok',
  gnd: 'neutral',
  i2c: 'info',
  usb_cc: 'warn',
  usb_diff: 'info',
  buck_sw: 'err',
  xtal: 'warn',
  led: 'ok',
  signal: 'neutral',
};

export function currentRatlineId(data) {
  const t = data && data.target;
  if (!t) return '';
  if (t.extra && t.extra.ratline_id) return String(t.extra.ratline_id);
  if (Array.isArray(t.primitive_ids) && t.primitive_ids.length && t.kind === 'ratline') {
    return String(t.primitive_ids[0]);
  }
  return '';
}

// ------------------------------------------------------------------
// 顶栏、模式与下拉
// ------------------------------------------------------------------
export function renderTopbar(store) {
  const { data } = store;
  const modeBadge = document.getElementById('mode-badge');
  const srcBadge = document.getElementById('source-badge');
  const modeDesc = document.getElementById('mode-desc');
  const busyPill = document.getElementById('busy-pill');
  const autoFollow = document.getElementById('auto-follow');
  const readBtn = document.getElementById('btn-read-canvas');

  if (data) {
    const offline = data.mode === 'offline';
    modeBadge.className = `badge ${offline ? 'badge-warn' : 'badge-ok'}`;
    modeBadge.textContent = offline
      ? '离线演示模式（未连接 EDA 画布）'
      : 'live 模式 · 已连接嘉立创画布';
    srcBadge.textContent = data.source === 'local-rules' ? '本地规则引擎' : `策略来源：${data.source}`;
    modeDesc.textContent = offline
      ? '离线演示模式（未连接 EDA 画布）：几何计算与虚拟 tracks 均在本地完成。'
      : 'live 模式：在临时副本画布上实时叠加指导，点击「读取画布当前选中」可跟随鼠标。';
    readBtn.title = offline
      ? '仅 live 模式可用（当前为离线演示，点击可查看说明）'
      : '读取嘉立创画布当前选中的图元并生成指导';
  }

  busyPill.hidden = !store.busy;
  busyPill.textContent = store.busy ? `处理中：${store.busyLabel || '请稍候'}` : '';
  if (autoFollow.checked !== store.autoFollow) autoFollow.checked = store.autoFollow;

  // 按钮禁用状态
  const btnIds = [
    'btn-read-canvas', 'btn-refresh-ratlines', 'btn-guide', 'btn-show', 'btn-sim-bad',
    'btn-inspect', 'btn-apply', 'btn-undo', 'btn-clear', 'btn-refresh-view',
  ];
  for (const id of btnIds) {
    const b = document.getElementById(id);
    if (b) b.disabled = store.busy;
  }
  const ratSel = document.getElementById('ratline-select');
  if (ratSel) ratSel.disabled = store.busy;
  const slider = document.getElementById('current-slider');
  if (slider) slider.disabled = store.busy;

  const banner = document.getElementById('alert-banner');
  if (store.notice) {
    banner.hidden = false;
    banner.className = store.noticeLevel === 'error'
      ? 'alert-banner'
      : 'alert-banner notice-info';
    banner.style.background = store.noticeLevel === 'error' ? '' : '#eff6ff';
    banner.style.borderColor = store.noticeLevel === 'error' ? '' : '#bfdbfe';
    banner.style.color = store.noticeLevel === 'error' ? '' : '#1e40af';
    document.getElementById('alert-text').textContent = store.notice;
  } else {
    banner.hidden = true;
  }
}

export function renderNetFilter(store) {
  const sel = document.getElementById('net-filter');
  if (!sel) return;
  const data = store.data;
  const allRats = (data && Array.isArray(data.ratlines)) ? data.ratlines : store.ratlines;
  const nets = Array.from(new Set(allRats.map((r) => r.net).filter(Boolean))).sort((a, b) => {
    // 电源与常用信号排前面
    const rank = (x) => (x === '3V3' ? 0 : x === '5V' ? 1 : x === 'GND' ? 3 : 2);
    return rank(a) - rank(b) || a.localeCompare(b);
  });
  const sig = nets.join('|');
  if (sel.dataset.sig !== sig) {
    const cur = sel.value;
    sel.replaceChildren();
    sel.appendChild(h('option', { value: '', text: '全部网络' }));
    for (const net of nets) sel.appendChild(h('option', { value: net, text: net }));
    sel.value = nets.includes(cur) ? cur : '';
    sel.dataset.sig = sig;
  }
}

export function renderRatlineSelect(store) {
  const sel = document.getElementById('ratline-select');
  if (!sel) return;
  const items = store.ratlines.length ? store.ratlines : (store.data && store.data.ratlines) || [];
  const sig = items.map((r) => r.ratline_id).join('|');
  if (sel.dataset.sig !== sig) {
    sel.replaceChildren();
    if (!items.length) {
      sel.appendChild(h('option', { value: '', text: '（当前板暂无未连接飞线，可在画布选焊盘/走线）' }));
    }
    for (const r of items) {
      const lbl = r.label || `${r.net} · ${r.start_label} → ${r.end_label} · ${Math.round(r.length || 0)} mil`;
      sel.appendChild(h('option', { value: r.ratline_id, text: lbl, title: `${r.net} 长度 ${r.length} mil` }));
    }
    sel.dataset.sig = sig;
  }
  const activeRid = currentRatlineId(store.data || {});
  let matched = false;
  for (const opt of sel.options) {
    const isMatch = Boolean(activeRid) && opt.value === activeRid;
    opt.selected = isMatch;
    if (isMatch) matched = true;
  }
  if (!matched && activeRid && store.data && store.data.target) {
    // 目标可能来自画布选中的焊盘/走线而非下拉项，不强行改选下拉项
  }
}

// ------------------------------------------------------------------
// 目标摘要 / KPI / 铜与回执
// ------------------------------------------------------------------
function fmtPt(pt) {
  if (!Array.isArray(pt) || pt.length < 2) return '(0, 0)';
  return `(${Number(pt[0]).toFixed(0)}, ${Number(pt[1]).toFixed(0)})`;
}

export function renderTargetInfo(store) {
  const data = store.data;
  const mini = document.getElementById('target-mini');
  const ov = document.getElementById('target-overview');
  const kpi = document.getElementById('kpi-grid');
  const safety = document.getElementById('safety-notice');
  const stats = document.getElementById('copper-stats');
  if (!data) {
    mini.textContent = '正在加载状态…';
    return;
  }
  safety.textContent = data.safety_notice || '';

  const t = data.target;
  const plan = data.plan;
  if (!t) {
    mini.textContent = '尚未选择目标：可在下拉框选一根飞线，或点击「生成指导」自动选择电源网络。';
    ov.replaceChildren(h('div', { class: 'empty-state', text: '尚未选择目标' }));
    kpi.replaceChildren();
    return;
  }

  const kindLabels = { ratline: '飞线', pad: '焊盘', track: '走线', component: '器件', net: '网络' };
  mini.replaceChildren(
    h('div', {}, h('strong', { text: `网络 ${t.net || '(未命名)'}` }), ` · ${kindLabels[t.kind] || t.kind || '目标'}`),
    h('div', { class: 'small muted', text: `${t.start_label || fmtPt(t.start)} → ${t.end_label || fmtPt(t.end)}` }),
    h('div', { class: 'small muted', text: `起 ${fmtPt(t.start)} / 终 ${fmtPt(t.end)}` }),
  );

  ov.replaceChildren(
    h('div', { class: 'ov-top' },
      h('span', { class: 'ov-net', text: (plan && plan.net) || t.net || '(未命名网络)' }),
      plan ? badge(plan.role_label || plan.role, ROLE_KIND[plan.role] || 'neutral') : null,
      badge(kindLabels[t.kind] || t.kind || '目标', 'neutral'),
      data.source === 'local-rules' ? badge('本地规则引擎', 'info') : badge(data.source, 'ok'),
    ),
    h('div', { class: 'ov-route', text: `${t.start_label || fmtPt(t.start)}  →  ${t.end_label || fmtPt(t.end)}   （起点 ${fmtPt(t.start)}，终点 ${fmtPt(t.end)}${t.extra && t.extra.length ? `，飞线长 ${Number(t.extra.length).toFixed(1)} mil` : ''}）` }),
    plan ? h('div', { class: 'ov-summary', text: plan.summary || '' }) : null,
  );

  if (plan) {
    const curMa = plan.params && plan.params.current_ma != null ? Number(plan.params.current_ma) : null;
    kpi.replaceChildren(
      kpiTile('推荐画线宽度', plan.recommended_width_mil, 'mil', '按当前负载与角色推荐（IPC-2221 + 余量）'),
      kpiTile('最小允许线宽', plan.min_width_mil, 'mil', curMa != null ? `核算负载电流 ${curMa.toFixed(0)} mA` : '按载流与规则下限'),
      kpiTile('建议线间距', plan.track_gap_mil, 'mil', `层号 L${plan.layer}（顶层=1）`),
      kpiTile('建议过孔', plan.recommended_vias, '颗', `过孔 ${plan.via_diameter_mil}mil / 钻孔 ${plan.via_drill_mil}mil`),
    );
  }

  if (data.mode === 'offline') {
    stats.textContent = `虚拟 tracks 当前 ${data.virtual_track_count} 段（原始工程已有 ${data.base_track_count} 段），仅内存模拟，可随时撤销。`;
  } else {
    stats.textContent = `实时画布走线约 ${data.virtual_track_count} 段；落铜默认 save=False（不会自动覆盖存盘）。`;
  }
}

function kpiTile(label, val, unit, sub) {
  return h('div', { class: 'kpi-tile' },
    h('div', { class: 'kpi-label', text: label }),
    h('div', { class: 'kpi-val' }, String(Number(val ?? 0)), h('em', { text: unit })),
    h('div', { class: 'kpi-sub', text: sub }),
  );
}

export function renderReceipt(store) {
  const box = document.getElementById('receipt-box');
  const rc = store.data && store.data.receipt;
  box.replaceChildren();
  if (!rc || typeof rc !== 'object') {
    box.appendChild(h('div', { class: 'muted small', text: '执行按钮操作后，这里显示嘉立创 EDA 回执（如 netlistUnchanged、committed）或离线模拟结果。' }));
    return;
  }
  const chips = h('div', { class: 'receipt-chips' });
  const boolKeys = ['netlistUnchanged', 'committed', 'undone', 'cleared'];
  for (const k of boolKeys) {
    if (k in rc) {
      const okVal = Boolean(rc[k]);
      chips.appendChild(h('span', {
        class: `receipt-chip ${okVal ? 'good' : 'bad'}`,
        text: `${k}=${rc[k]}`,
      }));
    }
  }
  for (const k of ['appliedCount', 'removedCount', 'remainingTracked', 'polyCount', 'strCount', 'addedVirtualTracks']) {
    if (rc[k] !== undefined && rc[k] !== null) {
      chips.appendChild(h('span', { class: 'receipt-chip', text: `${k}=${rc[k]}` }));
    }
  }
  if (chips.children.length) box.appendChild(chips);
  const msg = rc.message || rc.error || (rc.errors && rc.errors.length ? `EDA 提示：${rc.errors.join('；')}` : '');
  if (msg) box.appendChild(h('div', { class: 'receipt-msg', text: String(msg) }));
}

// ------------------------------------------------------------------
// 讲解、步骤、告警、自检
// ------------------------------------------------------------------
export function renderExplanation(store) {
  const box = document.getElementById('explanation-body');
  box.replaceChildren();
  const plan = store.data && store.data.plan;
  if (!plan || !plan.explanation) {
    box.appendChild(h('div', { class: 'empty-state', text: '生成指导后，这里逐段讲解网络角色、去耦先后、线宽依据与禁走避让原因。' }));
    return;
  }
  const lines = String(plan.explanation).split('\n').filter((s) => s.trim());
  for (const line of lines) {
    let cls = '';
    if (line.startsWith('【')) cls = 'exp-head';
    else if (line.startsWith('·')) cls = 'exp-bullet';
    else if (line.includes('⚠')) cls = 'exp-warn';
    box.appendChild(h('p', { class: cls, text: line }));
  }

  const brief = store.data.topology_brief || {};
  const decap = (brief.decoupling_caps_by_net || {})[plan.net] || [];
  if (decap.length) {
    box.appendChild(h('p', { class: 'small muted', text: `拓扑识别到 ${plan.net} 关联去耦电容：${decap.join('、')}（按距电源脚物理距离排序）` }));
  }
}

export function renderSteps(store) {
  const ol = document.getElementById('steps-list');
  ol.replaceChildren();
  const steps = (store.data && store.data.plan && store.data.plan.steps) || [];
  if (!steps.length) {
    ol.appendChild(h('li', { class: 'empty-state', text: '暂无分步步骤' }));
    return;
  }
  for (const s of steps) {
    ol.appendChild(h('li', { class: 'step-item' },
      h('span', { class: 'step-num', text: String(s.order) }),
      h('div', {},
        h('div', { class: 'step-title', text: s.title }),
        h('div', { class: 'step-detail', text: s.detail || '' }),
        h('div', { class: 'step-geom', text: `from ${fmtPt(s.from_xy)} → to ${fmtPt(s.to_xy)}` }),
      ),
    ));
  }
}

export function renderCautionsAndChecks(store) {
  const cbox = document.getElementById('cautions-body');
  const checksUl = document.getElementById('checks-list');
  cbox.replaceChildren();
  checksUl.replaceChildren();

  const plan = store.data && store.data.plan;
  const cautions = (plan && plan.cautions) || [];
  if (!cautions.length) {
    cbox.appendChild(h('div', { class: 'empty-state', text: '当前目标网络未触发额外电气安全告警（正常板 0 误报）。仍请留意下方禁走区与实际间距。' }));
  } else {
    const ul = h('ul', { class: 'caution-list' });
    for (const c of cautions) ul.appendChild(h('li', { class: 'caution-item', text: c }));
    cbox.appendChild(ul);
  }

  const checks = (plan && plan.checks) || [];
  if (!checks.length) {
    checksUl.appendChild(h('li', { text: '生成指导后给出针对性自检项' }));
  } else {
    for (const c of checks) checksUl.appendChild(h('li', { text: c }));
  }
}

// ------------------------------------------------------------------
// 检查报告
// ------------------------------------------------------------------
export function renderReport(store) {
  const body = document.getElementById('report-body');
  const badgeEl = document.getElementById('report-status-badge');
  body.replaceChildren();

  const report = store.data && store.data.report;
  if (!report) {
    badgeEl.className = 'badge badge-neutral';
    badgeEl.textContent = '未检查';
    body.appendChild(h('div', { class: 'empty-state', text: '尚未运行检查。可点左侧「模拟画错并检查」体验细线/绕电容自动纠偏，或手画后点「检查当前走线」。' }));
    return;
  }

  const statusMap = {
    pass: ['badge-ok', 'PASS · 通过'],
    warn: ['badge-warn', 'WARN · 有警告'],
    fail: ['badge-err', 'FAIL · 需纠偏'],
  };
  const [cls, label] = statusMap[report.status] || ['badge-neutral', report.status || '未知'];
  badgeEl.className = `badge ${cls}`;
  badgeEl.textContent = label;

  body.appendChild(h('div', { class: 'report-summary', text: report.summary || '' }));
  body.appendChild(h('div', { class: 'report-meta' },
    badge(`网络 ${report.target_net || '-'}`, 'neutral'),
    badge(`检查走线 ${report.checked_track_count} 段`, 'neutral'),
    store.data.mode === 'live'
      ? badge(`网表校验 netlist_unchanged=${report.netlist_unchanged}`, report.netlist_unchanged ? 'ok' : 'err')
      : badge('离线虚拟 tracks 检查（未触碰 EDA）', 'info'),
  ));

  const list = h('div', { class: 'findings-list' });
  const sevLabel = { ok: '通过', info: '提示', warning: '警告', error: '错误' };
  const sevBadgeKind = { ok: 'ok', info: 'info', warning: 'warn', error: 'err' };
  for (const f of report.findings || []) {
    const sev = f.severity || 'info';
    const kids = [
      h('div', { class: 'finding-top' },
        badge(sevLabel[sev] || sev, sevBadgeKind[sev] || 'neutral'),
        h('span', { class: 'finding-code', text: f.code }),
      ),
      h('div', { class: 'finding-msg', text: f.message }),
    ];
    const kv = [];
    if (f.measured) kv.push(h('span', {}, h('b', { text: '实测' }), String(f.measured)));
    if (f.expected) kv.push(h('span', {}, h('b', { text: '期望' }), String(f.expected)));
    if (kv.length) kids.push(h('div', { class: 'finding-kv' }, ...kv));
    const d = f.details;
    if (d && typeof d === 'object' && d.len_p_mil !== undefined && d.len_n_mil !== undefined) {
      const fmt = (v) => Number(v).toFixed(1);
      const bothConn = Boolean(d.connected_p && d.connected_n);
      kids.push(h('div', { class: 'finding-kv' },
        h('span', {}, h('b', { text: 'P主干 ' }), `${fmt(d.len_p_mil)}mil`),
        h('span', {}, h('b', { text: 'N主干 ' }), `${fmt(d.len_n_mil)}mil`),
        h('span', {}, h('b', { text: 'Skew ' }), bothConn ? `${fmt(d.skew_mil)}mil` : '暂不判定（未全连通）'),
        h('span', {}, h('b', { text: '容差 ' }), `≤${Number(d.diff_skew_tol_mil ?? 5)}mil`),
      ));
      kids.push(h('div', { class: 'finding-kv' },
        h('span', {}, h('b', { text: '过孔 P/N ' }), `${Number(d.via_count_p ?? 0)}/${Number(d.via_count_n ?? 0)}`),
        h('span', {}, h('b', { text: '主干连通 ' }), `P${d.connected_p ? '通' : '未通'}/N${d.connected_n ? '通' : '未通'}`),
        (Number(d.disconnected_length_p_mil || 0) + Number(d.disconnected_length_n_mil || 0)) > 1
          ? h('span', {}, h('b', { text: '未计孤岛铜 ' }), `${(Number(d.disconnected_length_p_mil || 0) + Number(d.disconnected_length_n_mil || 0)).toFixed(1)}mil`)
          : null,
      ));
      if (d.boundary_note) {
        kids.push(h('div', { class: 'small muted', text: String(d.boundary_note) }));
      }
    }
    list.appendChild(h('div', { class: `finding sev-${sev}` }, ...kids));
  }
  body.appendChild(list);
}

// ------------------------------------------------------------------
// 画布视图（离线全板 SVG / live 实时截图 PNG）
// ------------------------------------------------------------------
export function renderBoardView(store) {
  const box = document.getElementById('board-view-box');
  const sub = document.getElementById('canvas-view-sub');
  const data = store.data;
  if (!data) return;
  const sig = `${data.mode}|${store.viewNonce}|${data.viewport_png_url || ''}|${data.overlay_visible}`;
  if (box.dataset.sig === sig) return;
  box.dataset.sig = sig;

  if (data.mode === 'offline') {
    sub.textContent = '离线 SVG 全板图';
    sub.title = '随虚拟落铜、撤销与叠加状态实时更新的离线全板图';
    if (data.viewport_svg) mountSvg(box, data.viewport_svg);
  } else {
    sub.textContent = '嘉立创实时画布截图';
    sub.title = '通过 EDA API 渲染的实时画布截图（叠加层已绘制在画布）';
    const img = h('img', { alt: '嘉立创实时画布截图' });
    const stamp = `v=${store.viewNonce}&t=${Date.now()}`;
    img.src = `/api/screenshot.png?${stamp}`;
    img.addEventListener('error', () => {
      // 截图接口失败时退回 SVG 快照，保证窗口始终有图可看
      if (img.dataset.fallback === '1') return;
      img.dataset.fallback = '1';
      img.src = `/api/board.svg?t=${Date.now()}`;
    });
    box.replaceChildren(img);
  }
}

// ------------------------------------------------------------------
// 局部推荐路径 SVG（纯字符串拼接，所有外部文字经 escapeHtml、坐标经数值校验）
// ------------------------------------------------------------------
export function renderLocalSvg(store) {
  const box = document.getElementById('local-svg-box');
  const data = store.data;
  if (!box || !data) return;
  const sig = JSON.stringify([
    store.viewNonce,
    data.overlay_visible,
    data.plan && data.plan.recommended_width_mil,
    data.plan && data.plan.polyline,
    data.report && data.report.findings ? data.report.findings.length : 0,
    data.virtual_track_count,
  ]);
  if (box.dataset.sig === sig) return;
  box.dataset.sig = sig;

  const plan = data.plan;
  if (!plan) {
    box.replaceChildren(h('div', { class: 'empty-state', text: '暂无推荐路径' }));
    return;
  }
  box.replaceChildren(svgFromString(buildLocalSvgMarkup(plan, data)));
}

function buildLocalSvgMarkup(plan, data) {
  const pts = [];
  const addPt = (p) => {
    if (Array.isArray(p) && p.length >= 2 && Number.isFinite(Number(p[0])) && Number.isFinite(Number(p[1]))) {
      pts.push([Number(p[0]), -Number(p[1])]); // y 取负，与 EDA 画布方向一致
    }
  };
  (plan.polyline || []).forEach(addPt);
  (plan.waypoints || []).forEach(addPt);
  if (data.target) {
    addPt(data.target.start);
    addPt(data.target.end);
  }
  if (pts.length < 2) pts.push([0, 0], [400, 300]);

  const xs = pts.map((p) => p[0]);
  const ys = pts.map((p) => p[1]);
  let minX = Math.min(...xs), maxX = Math.max(...xs);
  let minY = Math.min(...ys), maxY = Math.max(...ys);
  const span0 = Math.max(maxX - minX, maxY - minY, 360);
  const cx = (minX + maxX) / 2, cy = (minY + maxY) / 2;
  const halfW = Math.max((maxX - minX) / 2 + 130, span0 * 0.62);
  const halfH = Math.max((maxY - minY) / 2 + 110, span0 * 0.5);
  minX = cx - halfW; maxX = cx + halfW; minY = cy - halfH; maxY = cy + halfH;

  const vw = maxX - minX, vh = maxY - minY;
  const unit = Math.max(vw, vh) / 640; // 以 640 像素宽度为基准的比例尺
  const net = plan.net || '';
  const geom = data.board_geometry || { pads: [], tracks: [] };
  const report = data.report && data.overlay_visible !== false ? data.report : null;

  const out = [
    `<svg xmlns="http://www.w3.org/2000/svg" viewBox="${n(minX)} ${n(minY)} ${n(vw)} ${n(vh)}" role="img" aria-label="推荐路径局部示意图">`,
    '<defs>',
    `<pattern id="tcGrid" width="${n(unit * 40)}" height="${n(unit * 40)}" patternUnits="userSpaceOnUse">`,
    `<path d="M ${n(unit * 40)} 0 L 0 0 0 ${n(unit * 40)}" fill="none" stroke="#e6ecf5" stroke-width="${n(unit * 1.2)}"/>`,
    '</pattern>',
    '</defs>',
    `<rect x="${n(minX)}" y="${n(minY)}" width="${n(vw)}" height="${n(vh)}" fill="#ffffff"/>`,
    `<rect x="${n(minX)}" y="${n(minY)}" width="${n(vw)}" height="${n(vh)}" fill="url(#tcGrid)"/>`,
  ];

  // 禁走区（仅画视野附近 ±60% 内的，避免远处大框撑爆视野；全量由画布叠加层呈现）
  let nearZoneCount = 0;
  let farZoneCount = 0;
  for (const z of plan.avoid_zones || []) {
    const x1 = Math.min(z.x1, z.x2), x2 = Math.max(z.x1, z.x2);
    const syTop = -Math.max(z.y1, z.y2), syBot = -Math.min(z.y1, z.y2);
    const zcx = (x1 + x2) / 2, zcy = (syTop + syBot) / 2;
    if (zcx < minX - vw * 0.3 || zcx > maxX + vw * 0.3 || zcy < minY - vh * 0.3 || zcy > maxY + vh * 0.3) {
      farZoneCount += 1;
      continue;
    }
    nearZoneCount += 1;
    out.push(`<rect x="${n(x1)}" y="${n(syTop)}" width="${n(x2 - x1)}" height="${n(syBot - syTop)}" rx="${n(unit * 6)}" fill="#ef4444" fill-opacity="0.09" stroke="#ef4444" stroke-width="${n(unit * 2)}" stroke-dasharray="${n(unit * 10)} ${n(unit * 6)}"/>`);
    const label = `禁走：${z.name || z.source || ''}`;
    out.push(`<text x="${n(x1 + unit * 8)}" y="${n(syTop - unit * 6)}" font-size="${n(unit * 15)}" fill="#b91c1c" font-weight="600" font-family="system-ui, Microsoft YaHei, sans-serif">${escapeHtml(label)}</text>`);
  }

  // 周边已有/虚拟走线
  for (const t of geom.tracks || []) {
    const aX = Number(t.x1), aY = -Number(t.y1), bX = Number(t.x2), bY = -Number(t.y2);
    if (Math.max(aX, bX) < minX || Math.min(aX, bX) > maxX || Math.max(aY, bY) < minY || Math.min(aY, bY) > maxY) continue;
    const isNet = t.net === net;
    out.push(`<line x1="${n(aX)}" y1="${n(aY)}" x2="${n(bX)}" y2="${n(bY)}" stroke="${isNet ? '#60a5fa' : '#cbd5e1'}" stroke-width="${n(Math.max(Number(t.width) || 10, unit * 6))}" stroke-linecap="round" opacity="0.85"/>`);
  }

  // 周边焊盘（只画目标网络焊盘与推荐途经点附近的焊盘，保持局部图干净）
  const tpById = {};
  for (const tp of plan.target_pads || []) {
    if (tp.primitive_id) tpById[tp.primitive_id] = tp;
  }
  const relevantPads = (geom.pads || []).filter((p) => {
    if (p.net === net) return true;
    if (tpById[`${p.refdes}.${p.number}`]) return true;
    const px = Number(p.x), py = -Number(p.y);
    return (plan.polyline || []).some((q) => Math.hypot(px - q[0], py + q[1]) < unit * 90);
  });
  for (const p of relevantPads) {
    const px = Number(p.x), py = -Number(p.y), pw = Number(p.w) || 30, ph = Number(p.h) || 30;
    if (px < minX - 80 || px > maxX + 80 || py < minY - 80 || py > maxY + 80) continue;
    const isNet = p.net === net;
    out.push(`<rect x="${n(px - pw / 2)}" y="${n(py - ph / 2)}" width="${n(pw)}" height="${n(ph)}" rx="${n(Math.min(pw, ph) * 0.2)}" fill="${isNet ? '#fbbf24' : '#e2e8f0'}" stroke="${isNet ? '#b45309' : '#94a3b8'}" stroke-width="${n(unit * 1.6)}"/>`);
    if (isNet) {
      out.push(`<text x="${n(px)}" y="${n(py + ph / 2 + unit * 17)}" font-size="${n(unit * 14)}" text-anchor="middle" fill="#475569" font-family="system-ui, Microsoft YaHei, sans-serif">${escapeHtml(`${p.refdes}.${p.number}`)}</text>`);
    }
  }

  // 差分伴随示意线
  for (const sp of plan.secondary_paths || []) {
    if (sp.length >= 2) {
      const pointsAttr = sp.map((p) => `${n(p[0])},${n(-p[1])}`).join(' ');
      out.push(`<polyline points="${pointsAttr}" fill="none" stroke="#7c3aed" stroke-width="${n(Math.max(plan.recommended_width_mil * 0.5, unit * 6))}" stroke-opacity="0.4" stroke-dasharray="${n(unit * 12)} ${n(unit * 8)}"/>`);
    }
  }

  // 推荐主路径 + 方向箭头
  const poly = (plan.polyline || []).map((p) => [Number(p[0]), -Number(p[1])]).filter((p) => Number.isFinite(p[0]) && Number.isFinite(p[1]));
  if (poly.length >= 2) {
    const pointsAttr = poly.map((p) => `${n(p[0])},${n(p[1])}`).join(' ');
    const lw = Math.min(Math.max(Number(plan.recommended_width_mil) * 0.55, unit * 10), unit * 26);
    out.push(`<polyline points="${pointsAttr}" fill="none" stroke="#1d5cff" stroke-opacity="0.22" stroke-width="${n(lw * 1.7)}" stroke-linejoin="round" stroke-linecap="round"/>`);
    out.push(`<polyline points="${pointsAttr}" fill="none" stroke="#1d5cff" stroke-width="${n(lw)}" stroke-linejoin="round" stroke-linecap="round"/>`);

    // 每段方向小箭头
    for (let i = 0; i < poly.length - 1; i++) {
      const [x1, y1] = poly[i], [x2, y2] = poly[i + 1];
      const len = Math.hypot(x2 - x1, y2 - y1);
      if (len < unit * 20) continue;
      const mx = (x1 + x2) / 2, my = (y1 + y2) / 2;
      const ang = Math.atan2(y2 - y1, x2 - x1) * 180 / Math.PI;
      const s = unit * 11;
      out.push(`<polygon points="0,${n(-s)} ${n(s * 1.5)},0 0,${n(s)}" transform="translate(${n(mx)} ${n(my)}) rotate(${n(ang)})" fill="#ffffff" fill-opacity="0.95"/>`);
    }
  }

  // 步骤序号圆点（按折线弧长等距取点，确保序号落在蓝色推荐路径上）
  const stepsArr = plan.steps || [];
  if (poly.length >= 2 && stepsArr.length) {
    const cum = [0];
    for (let i = 1; i < poly.length; i++) {
      cum.push(cum[i - 1] + Math.hypot(poly[i][0] - poly[i - 1][0], poly[i][1] - poly[i - 1][1]));
    }
    const total = cum[cum.length - 1] || 1;
    stepsArr.forEach((s, idx) => {
      const targetS = ((idx + 0.5) / stepsArr.length) * total;
      let mx = poly[0][0], my = poly[0][1];
      for (let i = 1; i < poly.length; i++) {
        if (cum[i] >= targetS) {
          const segL = cum[i] - cum[i - 1] || 1;
          const t = Math.max(0, Math.min(1, (targetS - cum[i - 1]) / segL));
          mx = poly[i - 1][0] + (poly[i][0] - poly[i - 1][0]) * t;
          my = poly[i - 1][1] + (poly[i][1] - poly[i - 1][1]) * t;
          break;
        }
      }
      out.push(`<circle cx="${n(mx)}" cy="${n(my)}" r="${n(unit * 16)}" fill="#1d5cff" stroke="#ffffff" stroke-width="${n(unit * 3.5)}"><title>${escapeHtml(s.title)}</title></circle>`);
      out.push(`<text x="${n(mx)}" y="${n(my + unit * 5.5)}" font-size="${n(unit * 15)}" font-weight="700" text-anchor="middle" fill="#ffffff" font-family="system-ui, sans-serif">${escapeHtml(String(idx + 1))}</text>`);
    });
  }

  // 途经点（去耦电容）高亮（绘制在步骤序号之上，保证“先去耦 C4”标签始终清晰）
  const decapPads = (plan.target_pads || []).filter((tp) => tp.kind === 'decoupling');
  (plan.waypoints || []).forEach((wp, idx) => {
    const wx = Number(wp[0]), wy = -Number(wp[1]);
    let label = `途经${idx + 1}`;
    for (const dp of decapPads) {
      if (Math.hypot(Number(dp.x) - wx, -Number(dp.y) - wy) < unit * 40) {
        label = `先去耦 ${dp.refdes}`;
        break;
      }
    }
    out.push(`<circle cx="${n(wx)}" cy="${n(wy)}" r="${n(unit * 22)}" fill="#dcfce7" stroke="#15803d" stroke-width="${n(unit * 3)}"/>`);
    out.push(`<circle cx="${n(wx)}" cy="${n(wy)}" r="${n(unit * 8)}" fill="#15803d"/>`);
    out.push(`<rect x="${n(wx - unit * 52)}" y="${n(wy - unit * 52)}" width="${n(unit * 104)}" height="${n(unit * 26)}" rx="${n(unit * 6)}" fill="#ecfdf5" stroke="#86efac" stroke-width="${n(unit * 1.2)}"/>`);
    out.push(`<text x="${n(wx)}" y="${n(wy - unit * 33)}" font-size="${n(unit * 16)}" font-weight="700" text-anchor="middle" fill="#15803d" font-family="system-ui, Microsoft YaHei, sans-serif">${escapeHtml(label)}</text>`);
  });

  // 起点与终点标注
  if (data.target) {
    const s = data.target.start, e = data.target.end;
    if (s && Number.isFinite(Number(s[0]))) {
      out.push(`<circle cx="${n(s[0])}" cy="${n(-s[1])}" r="${n(unit * 14)}" fill="#16a34a" stroke="#ffffff" stroke-width="${n(unit * 3)}"/>`);
      out.push(`<text x="${n(Number(s[0]) + unit * 22)}" y="${n(-Number(s[1]) - unit * 18)}" font-size="${n(unit * 17)}" font-weight="700" fill="#15803d" font-family="system-ui, Microsoft YaHei, sans-serif" paint-order="stroke" stroke="#ffffff" stroke-width="${n(unit * 6)}">起点 ${escapeHtml(data.target.start_label || '')}</text>`);
    }
    if (e && Number.isFinite(Number(e[0]))) {
      out.push(`<circle cx="${n(e[0])}" cy="${n(-e[1])}" r="${n(unit * 15)}" fill="none" stroke="#dc2626" stroke-width="${n(unit * 4)}"/>`);
      out.push(`<text x="${n(Number(e[0]) + unit * 22)}" y="${n(-Number(e[1]) + unit * 30)}" font-size="${n(unit * 17)}" font-weight="700" fill="#b91c1c" font-family="system-ui, Microsoft YaHei, sans-serif" paint-order="stroke" stroke="#ffffff" stroke-width="${n(unit * 6)}">目标 ${escapeHtml(data.target.end_label || '')}</text>`);
    }
  }

  // 检查问题点与修正路径（先画标记与修正线，最后统一画标签保证文字在最上层）
  if (report && (report.target_net === net || !report.target_net)) {
    // 差分 P/N 实测主干折线与长度差标签
    for (const f of report.findings || []) {
      if ((f.code !== 'diff_length_mismatch' && f.code !== 'diff_length_ok') || !f.details) continue;
      const d = f.details;
      for (const [key, col] of [['p_main_path', '#7c3aed'], ['n_main_path', '#0d9488']]) {
        const arr = Array.isArray(d[key]) ? d[key] : [];
        if (arr.length >= 2) {
          const pAttr = arr.map((p) => `${n(p[0])},${n(-p[1])}`).join(' ');
          out.push(`<polyline points="${pAttr}" fill="none" stroke="${col}" stroke-width="${n(unit * 7)}" stroke-opacity="0.65" stroke-linecap="round"/>`);
        }
      }
      if (f.code === 'diff_length_ok') {
        const ox = Number(f.position && f.position[0]), oy = -Number(f.position && f.position[1]);
        out.push(`<text x="${n(ox)}" y="${n(oy - unit * 28)}" font-size="${n(unit * 15)}" font-weight="700" text-anchor="middle" fill="#15803d" font-family="system-ui, sans-serif" paint-order="stroke" stroke="#ffffff" stroke-width="${n(unit * 6)}">Diff OK Skew ${Number(d.skew_mil || 0).toFixed(1)}mil</text>`);
      }
    }
    const labeled = new Set();
    const labelOps = [];
    for (const f of report.findings || []) {
      if (f.severity !== 'error' && f.severity !== 'warning') continue;
      const fx = Number(f.position && f.position[0]), fy = -Number(f.position && f.position[1]);
      if (!Number.isFinite(fx) || !Number.isFinite(fy)) continue;
      const col = f.severity === 'error' ? '#dc2626' : '#d97706';
      if (f.fix_polyline && f.fix_polyline.length >= 2) {
        const pAttr = f.fix_polyline.map((p) => `${n(p[0])},${n(-p[1])}`).join(' ');
        out.push(`<polyline points="${pAttr}" fill="none" stroke="#16a34a" stroke-width="${n(unit * 8)}" stroke-dasharray="${n(unit * 16)} ${n(unit * 10)}" stroke-linecap="round"/>`);
      }
      out.push(`<circle cx="${n(fx)}" cy="${n(fy)}" r="${n(unit * 14)}" fill="#ffffff" fill-opacity="0.92" stroke="${col}" stroke-width="${n(unit * 3)}"/>`);
      out.push(`<path d="M ${n(fx - unit * 7)},${n(fy - unit * 7)} L ${n(fx + unit * 7)},${n(fy + unit * 7)} M ${n(fx + unit * 7)},${n(fy - unit * 7)} L ${n(fx - unit * 7)},${n(fy + unit * 7)}" stroke="${col}" stroke-width="${n(unit * 3.5)}" stroke-linecap="round"/>`);
      if (!labeled.has(f.code)) {
        labeled.add(f.code);
        const isDiff = f.code === 'diff_length_mismatch';
        const ly = isDiff ? fy - unit * 40 : (f.severity === 'warning' ? fy + unit * 44 : fy - unit * 34);
        const lx = f.severity === 'warning' && !isDiff ? fx : fx - unit * 20;
        const txt = isDiff && f.details
          ? `Skew ${Number(f.details.skew_mil || 0).toFixed(1)}mil (P ${Number(f.details.len_p_mil || 0).toFixed(1)} / N ${Number(f.details.len_n_mil || 0).toFixed(1)})`
          : f.code;
        labelOps.push(`<text x="${n(lx)}" y="${n(ly)}" font-size="${n(unit * 15)}" font-weight="700" text-anchor="middle" fill="${col}" font-family="system-ui, sans-serif" paint-order="stroke" stroke="#ffffff" stroke-width="${n(unit * 6)}">${escapeHtml(txt)}</text>`);
      }
    }
    out.push(...labelOps);
  }

  // 左下角参数角标（带半透明白底避免压字）
  const totalZones = (plan.avoid_zones || []).length;
  const zoneText = totalZones ? `禁走框 视野内${nearZoneCount}/共${totalZones}处` : '本网络无 SW/晶振禁走框';
  const note = `推荐线宽 ${plan.recommended_width_mil}mil（最小 ≥${plan.min_width_mil}mil） · ${zoneText} · 蓝线=推荐走廊，绿虚线=纠偏参考`;
  out.push(`<rect x="${n(minX + unit * 8)}" y="${n(maxY - unit * 38)}" width="${n(Math.min(vw - unit * 16, note.length * unit * 15))}" height="${n(unit * 30)}" rx="${n(unit * 6)}" fill="#ffffff" fill-opacity="0.9"/>`);
  out.push(`<text x="${n(minX + unit * 16)}" y="${n(maxY - unit * 17)}" font-size="${n(unit * 14)}" fill="#334155" font-family="system-ui, Microsoft YaHei, sans-serif">${escapeHtml(note)}</text>`);
  out.push('</svg>');
  return out.join('');
}

// ------------------------------------------------------------------
// 日志合并
// ------------------------------------------------------------------
export function renderLogs(store) {
  const box = document.getElementById('logs-box');
  if (!box) return;
  const nearBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 40;

  const lines = [];
  const serverLogs = (store.data && Array.isArray(store.data.logs)) ? store.data.logs : [];
  for (const line of serverLogs) {
    const m = String(line).match(/^\[(.*?)\]\s*(.*)$/);
    if (m) lines.push({ ts: m[1], text: m[2], tag: 'server' });
    else lines.push({ ts: '', text: String(line), tag: 'server' });
  }
  for (const l of store.clientLogs) lines.push(l);
  for (const l of store.pushedEvents) lines.push(l);

  // 只按时间字符串排序稳定（同一天 HH:MM:SS 字典序即时间序）
  lines.sort((a, b) => String(a.ts || '').localeCompare(String(b.ts || '')) || (a.seq || 0) - (b.seq || 0));
  const slice = lines.slice(-90);

  const sig = slice.map((l) => `${l.ts}:${l.text}`).join('\n');
  if (box.dataset.sig === sig) return;
  box.dataset.sig = sig;

  box.replaceChildren();
  if (!slice.length) {
    box.appendChild(h('div', { class: 'log-line muted', text: '暂无日志' }));
    return;
  }
  for (const l of slice) {
    box.appendChild(h('div', {
      class: `log-line ${l.tag === 'eda-event' ? 'log-event' : ''}`,
    }, h('span', { class: 'lt', text: l.ts || '' }), String(l.text)));
  }
  if (nearBottom) box.scrollTop = box.scrollHeight;
}

export function renderAll(store) {
  renderTopbar(store);
  renderNetFilter(store);
  renderRatlineSelect(store);
  renderTargetInfo(store);
  renderReceipt(store);
  renderExplanation(store);
  renderSteps(store);
  renderCautionsAndChecks(store);
  renderReport(store);
  renderBoardView(store);
  renderLocalSvg(store);
  renderLogs(store);
}
