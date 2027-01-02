"""TraceCoach 在嘉立创EDA invoke 沙箱中执行的 JS 源码常量（纯字符串，无第三方依赖）。

所有脚本：
- 以 async 函数体运行（支持顶层 await / return）。
- 参数统一从 __CLI__.args 读取（兼容 __CLI__ 不存在）。
- 业务失败返回 { __tracecoach_error: '具体原因' }，由 Python 侧转成 EdaOperationError。
- 叠加图元只使用层 3（丝印层），ID 记录在 globalThis.__tcOverlay，清除时只删这些 ID。
- 不调用 setLayerVisible / setInactiveLayerDisplayMode / generateIndicatorMarkers
  （实测 headless 下这些接口会导致铜皮变黑/不渲染）。
"""
from __future__ import annotations

# 公共 JS 前导：参数、sleep、安全 getter、PCB 标签页就绪、多边形坐标解析、焊盘/器件装载等。
_JS_PRELUDE = r"""
const args = (typeof __CLI__ !== 'undefined' && __CLI__.args) ? __CLI__.args : {};
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
function num(v, d) {
  const n = Number(v);
  return Number.isFinite(n) ? n : (d === undefined ? 0 : d);
}
function round2(v) {
  return Math.round(num(v, 0) * 100) / 100;
}
function safeGet(obj, names, fallback) {
  for (const n of names) {
    try {
      if (obj && typeof obj[n] === 'function') {
        const v = obj[n]();
        if (v !== undefined && v !== null && !(v instanceof Promise)) return v;
      } else if (obj && obj[n] !== undefined && obj[n] !== null) {
        return obj[n];
      }
    } catch (e) {}
  }
  return fallback;
}
async function safeGetAsync(obj, names, fallback) {
  for (const n of names) {
    try {
      if (obj && typeof obj[n] === 'function') {
        const v = await Promise.resolve(obj[n]());
        if (v !== undefined && v !== null) return v;
      } else if (obj && obj[n] !== undefined && obj[n] !== null) {
        return await Promise.resolve(obj[n]);
      }
    } catch (e) {}
  }
  return fallback;
}
function asIdArray(v) {
  if (!v) return [];
  if (Array.isArray(v)) return v.map((x) => String(x)).filter(Boolean);
  try { return Array.from(v).map((x) => String(x)).filter(Boolean); } catch (e) {}
  if (typeof v === 'object') {
    try { return Object.values(v).map((x) => String(x)).filter(Boolean); } catch (e) {}
  }
  return [String(v)];
}

async function ensurePcbTab(preferredUuid) {
  const wantUuid = preferredUuid || '';
  const cachedTab = (typeof globalThis.__tcTabId === 'string') ? globalThis.__tcTabId : '';
  if (cachedTab && (!wantUuid || globalThis.__tcPcbUuid === wantUuid)) {
    try {
      const st = await eda.dmt_EditorControl.getDocumentReadyState(cachedTab);
      if (st === 'ready') {
        return {
          tabId: cachedTab,
          pcbUuid: globalThis.__tcPcbUuid || '',
          name: globalThis.__tcPcbName || 'PCB1',
        };
      }
    } catch (e) {}
  }
  try { await eda.dmt_Project.waitForReady(); } catch (e) {}
  let pcbs = [];
  for (let i = 0; i < 200; i++) {
    try { pcbs = await eda.dmt_Pcb.getAllPcbsInfo(); } catch (e) { pcbs = []; }
    if (pcbs && pcbs.length) break;
    await sleep(300);
  }
  if (!pcbs || !pcbs.length) {
    return { __tracecoach_error: '等待 PCB 列表超时：60s 内 getAllPcbsInfo 为空' };
  }
  let target = null;
  const pickUuid = wantUuid || '';
  if (pickUuid) {
    target = pcbs.find((p) => p && p.uuid === pickUuid) || null;
    if (!target) return { __tracecoach_error: '未找到指定 PCB uuid: ' + pickUuid };
  } else {
    target = pcbs[0];
  }
  const tabId = await eda.dmt_EditorControl.openDocument(target.uuid);
  if (!tabId) return { __tracecoach_error: 'openDocument 返回空: ' + target.uuid };
  let ready = false;
  for (let i = 0; i < 200; i++) {
    let st = '';
    try { st = await eda.dmt_EditorControl.getDocumentReadyState(tabId); } catch (e) {}
    if (st === 'ready') { ready = true; break; }
    if (st === 'failed') return { __tracecoach_error: 'PCB 文档加载失败: ' + target.uuid };
    await sleep(300);
  }
  if (!ready) return { __tracecoach_error: '等待 PCB 文档 ready 超时: ' + target.uuid };
  await eda.dmt_EditorControl.activateDocument(tabId);
  await sleep(300);
  globalThis.__tcTabId = tabId;
  globalThis.__tcPcbUuid = target.uuid;
  globalThis.__tcPcbName = target.name || 'PCB1';
  return { tabId, pcbUuid: target.uuid, name: target.name || 'PCB1' };
}

// 解析 EasyEDA polygon source 为笛卡尔坐标点数组（'R' 从左上点 (x,y) 向 -Y 延伸 h）
function polySrcToPoints(src) {
  if (!Array.isArray(src) || !src.length) return [];
  if (Array.isArray(src[0])) {
    let all = [];
    for (const s of src) all = all.concat(polySrcToPoints(s));
    return all;
  }
  if (src[0] === 'R') {
    const x = num(src[1]), y = num(src[2]), w = num(src[3]), h = num(src[4]), deg = num(src[5], 0);
    const rad = deg * Math.PI / 180, c = Math.cos(rad), sn = Math.sin(rad);
    const local = [[0, 0], [w, 0], [w, -h], [0, -h]];
    return local.map(([dx, dy]) => [round2(x + dx * c - dy * sn), round2(y + dx * sn + dy * c)]);
  }
  if (src[0] === 'CIRCLE') {
    const cx = num(src[1]), cy = num(src[2]), r = Math.abs(num(src[3]));
    const pts = [];
    for (let k = 0; k < 16; k++) {
      const a = 2 * Math.PI * k / 16;
      pts.push([round2(cx + r * Math.cos(a)), round2(cy + r * Math.sin(a))]);
    }
    return pts;
  }
  const pts = [];
  let i = 0;
  while (i < src.length) {
    const t = src[i];
    if (t === 'L') {
      i += 1;
      while (i + 1 < src.length && typeof src[i] === 'number') {
        pts.push([num(src[i]), num(src[i + 1])]);
        i += 2;
      }
    } else if (t === 'ARC' || t === 'CARC') {
      if (i + 3 < src.length) pts.push([num(src[i + 2]), num(src[i + 3])]);
      i += 4;
    } else if (t === 'C') {
      if (i + 6 < src.length) pts.push([num(src[i + 5]), num(src[i + 6])]);
      i += 7;
    } else if (t === 'R') {
      const sub = polySrcToPoints(src.slice(i, i + 7));
      for (const p of sub) pts.push(p);
      i += 7;
    } else if (typeof t === 'number' && i + 1 < src.length && typeof src[i + 1] === 'number') {
      pts.push([num(t), num(src[i + 1])]);
      i += 2;
    } else {
      i += 1;
    }
  }
  return pts;
}

function bboxOfPoints(pts) {
  if (!pts || !pts.length) return null;
  let x1 = Infinity, y1 = Infinity, x2 = -Infinity, y2 = -Infinity;
  for (const p of pts) {
    if (!p || p.length < 2) continue;
    const x = num(p[0], NaN), y = num(p[1], NaN);
    if (!Number.isFinite(x) || !Number.isFinite(y)) continue;
    if (x < x1) x1 = x;
    if (y < y1) y1 = y;
    if (x > x2) x2 = x;
    if (y > y2) y2 = y;
  }
  if (!Number.isFinite(x1)) return null;
  return [round2(x1), round2(y1), round2(x2), round2(y2)];
}

function padShapeWH(shape) {
  if (!Array.isArray(shape) || shape.length < 2) return [20, 20];
  if (shape[0] === 'POLYGON') {
    const pts = polySrcToPoints(shape.slice(1));
    const b = bboxOfPoints(pts);
    if (b) return [Math.max(1, b[2] - b[0]), Math.max(1, b[3] - b[1])];
    return [20, 20];
  }
  const w = num(shape[1], 20);
  const h = num(shape[2], w);
  return [w > 0 ? w : 20, h > 0 ? h : 20];
}

function holeDiameterOf(hole) {
  if (!Array.isArray(hole) || hole.length < 2) return 0;
  if (hole[0] === 'SLOT' && hole.length >= 3) {
    return Math.min(Math.abs(num(hole[1])), Math.abs(num(hole[2])));
  }
  return Math.abs(num(hole[1], 0));
}

function pointSegDist(px, py, x1, y1, x2, y2) {
  const dx = x2 - x1, dy = y2 - y1;
  const l2 = dx * dx + dy * dy;
  let t = l2 > 1e-9 ? ((px - x1) * dx + (py - y1) * dy) / l2 : 0;
  t = Math.max(0, Math.min(1, t));
  const qx = x1 + t * dx, qy = y1 + t * dy;
  return Math.hypot(px - qx, py - qy);
}

async function loadBasicPadsAndComps() {
  let compsRaw = [];
  try { compsRaw = await eda.pcb_PrimitiveComponent.getAll(); } catch (e) { compsRaw = []; }
  if (!compsRaw || !compsRaw.length) {
    try {
      const ids = await eda.pcb_PrimitiveComponent.getAllPrimitiveId();
      if (ids && ids.length) compsRaw = await eda.pcb_PrimitiveComponent.get(ids);
    } catch (e) {}
  }
  compsRaw = compsRaw || [];
  const padsRaw = (await eda.pcb_PrimitivePad.getAll()) || [];

  const comps = [];
  for (const c of compsRaw) {
    const cid = String(safeGet(c, ['getState_PrimitiveId'], (c && c.primitiveId) || '') || '');
    if (!cid) continue;
    const fp = safeGet(c, ['getState_Footprint'], null);
    let other = safeGet(c, ['getState_OtherProperty'], {}) || {};
    if (typeof other !== 'object') other = {};
    const sup = safeGet(c, ['getState_SupplierId'], '');
    const mfr = safeGet(c, ['getState_ManufacturerId'], '');
    comps.push({
      comp_id: cid,
      refdes: String(safeGet(c, ['getState_Designator'], '') || ''),
      value: String(safeGet(c, ['getState_Name'], '') || other.Value || other.Comment || ''),
      footprint_name: String((fp && fp.name) || other.Footprint || ''),
      lcsc: typeof sup === 'string' ? sup : String(sup || other['LCSC Part'] || other['Supplier Part'] || ''),
      mpn: typeof mfr === 'string' ? mfr : String(mfr || other['Manufacturer Part'] || ''),
      pcb_x: num(safeGet(c, ['getState_X'], 0)),
      pcb_y: num(safeGet(c, ['getState_Y'], 0)),
      pcb_rotation: num(safeGet(c, ['getState_Rotation'], 0)),
      pcb_layer: Math.round(num(safeGet(c, ['getState_Layer'], 1), 1)),
      rawPads: safeGet(c, ['getState_Pads'], []) || [],
    });
  }

  const pads = [];
  const padById = {};
  for (const p of padsRaw) {
    const pid = String(safeGet(p, ['getState_PrimitiveId'], '') || '');
    if (!pid) continue;
    const wh = padShapeWH(safeGet(p, ['getState_Pad'], null));
    const rec = {
      primitive_id: pid,
      component_id: '',
      refdes: '',
      number: String(safeGet(p, ['getState_PadNumber'], '') || ''),
      net: String(safeGet(p, ['getState_Net'], '') || ''),
      x: num(safeGet(p, ['getState_X'], 0)),
      y: num(safeGet(p, ['getState_Y'], 0)),
      width: wh[0],
      height: wh[1],
      layer: Math.round(num(safeGet(p, ['getState_Layer'], 1), 1)),
      hole_diameter: holeDiameterOf(safeGet(p, ['getState_Hole'], null)),
      pin_name: '',
    };
    pads.push(rec);
    padById[pid] = rec;
  }

  // 归属第 1 轮：component.getState_Pads() 的 primitiveId（可能是 'e1' 短号或完整号）
  for (const c of comps) {
    for (const rp of c.rawPads) {
      let rpid = '';
      if (typeof rp === 'string') rpid = rp;
      else if (rp && typeof rp === 'object') rpid = String(rp.primitiveId || safeGet(rp, ['getState_PrimitiveId'], '') || '');
      if (!rpid) continue;
      const candidates = [rpid, c.comp_id + rpid];
      for (const cand of candidates) {
        const rec = padById[cand];
        if (rec && !rec.component_id) {
          rec.component_id = c.comp_id;
          rec.refdes = c.refdes;
          break;
        }
      }
    }
  }
  // 归属第 2 轮：焊盘 ID 前缀等于器件 ID
  const sortedCids = comps.map((c) => c.comp_id).filter(Boolean).sort((a, b) => b.length - a.length);
  const compByCid = {};
  for (const c of comps) compByCid[c.comp_id] = c;
  for (const rec of pads) {
    if (rec.component_id) continue;
    for (const cid of sortedCids) {
      if (rec.primitive_id.indexOf(cid) === 0) {
        rec.component_id = cid;
        rec.refdes = compByCid[cid].refdes;
        break;
      }
    }
  }
  // 归属第 3 轮：仍有未归属焊盘时才调用 getAllPinsByPrimitiveId
  const unownedCount = pads.filter((r) => !r.component_id).length;
  if (unownedCount > 0) {
    for (const c of comps) {
      try {
        const pins = await eda.pcb_PrimitiveComponent.getAllPinsByPrimitiveId(c.comp_id);
        for (const p of (pins || [])) {
          const pid = String(safeGet(p, ['getState_PrimitiveId'], '') || '');
          const rec = padById[pid];
          if (rec && !rec.component_id) {
            rec.component_id = c.comp_id;
            rec.refdes = c.refdes;
          }
        }
      } catch (e) {}
    }
  }
  for (const c of comps) delete c.rawPads;
  return { pads, padById, comps };
}

function padLabelOf(rec) {
  if (!rec) return '';
  const ref = rec.refdes || '';
  const numStr = rec.number || '';
  if (ref && numStr) return ref + '.' + numStr;
  return ref || numStr;
}

function nearestPadLabel(px, py, net, pads, maxDist) {
  let best = null, bestD = maxDist === undefined ? 30 : maxDist;
  for (const p of pads) {
    if (net && p.net !== net) continue;
    const d = Math.hypot(p.x - px, p.y - py);
    if (d <= bestD) { bestD = d; best = p; }
  }
  return best ? padLabelOf(best) : '';
}

function normalizeRegion(r) {
  if (!r) return null;
  let l, rr, t, b;
  if (Array.isArray(r) && r.length >= 4) {
    l = num(r[0]); rr = num(r[1]); t = num(r[2]); b = num(r[3]);
  } else if (typeof r === 'object') {
    if ('left' in r || 'right' in r) {
      l = num(r.left); rr = num(r.right); t = num(r.top); b = num(r.bottom);
    } else {
      const x1 = num(r.x1 !== undefined ? r.x1 : r.minX), x2 = num(r.x2 !== undefined ? r.x2 : r.maxX);
      const y1 = num(r.y1 !== undefined ? r.y1 : r.minY), y2 = num(r.y2 !== undefined ? r.y2 : r.maxY);
      l = x1; rr = x2; t = y2; b = y1;
    }
  } else {
    return null;
  }
  let left = Math.min(l, rr), right = Math.max(l, rr);
  let bottom = Math.min(b, t), top = Math.max(b, t);
  if (right - left < 40) { const m = (left + right) / 2; left = m - 20; right = m + 20; }
  if (top - bottom < 40) { const m = (top + bottom) / 2; bottom = m - 20; top = m + 20; }
  return [left, right, top, bottom];
}

// 真缩放（闭环）：zoomTo 的 x/y 参数单位为 mil，返回的 bounds 单位为 10mil；scaleRatio 为百分比。
// 不使用 navigateToRegion（它只画交叉探针定位框、不缩放，且会改变图层显示）。
async function tcZoomRegionMils(reg, tabId) {
  try {
    try { await eda.dmt_EditorControl.removeIndicatorMarkers(tabId || undefined); } catch (e) {}
    try { await eda.pcb_SelectControl.clearSelected(); } catch (e) {}
    try { await eda.pcb_Layer.selectLayer(1); } catch (e) {}
    const left = Number(reg[0]), right = Number(reg[1]), top = Number(reg[2]), bottom = Number(reg[3]);
    if (![left, right, top, bottom].every(Number.isFinite) || right <= left || top <= bottom) return false;
    const cx = (left + right) / 2, cy = (top + bottom) / 2;
    const b0 = await eda.dmt_EditorControl.zoomTo(cx, cy, 100, tabId || undefined);
    if (!b0 || typeof b0.left !== 'number') return false;
    const wAt100Mil = Math.max(1, Math.abs(Number(b0.right) - Number(b0.left)) * 10);
    const targetW = Math.max(right - left, (top - bottom) * 1.35);
    const scale = Math.min(3000, Math.max(5, 100 * (wAt100Mil / targetW)));
    await eda.dmt_EditorControl.zoomTo(cx, cy, scale, tabId || undefined);
    return true;
  } catch (e) {
    return false;
  }
}

async function clearTrackedOverlayIds() {
  const st = globalThis.__tcOverlay || { poly: [], str: [] };
  const trackedPoly = Array.isArray(st.poly) ? st.poly.map(String).filter(Boolean) : [];
  const trackedStr = Array.isArray(st.str) ? st.str.map(String).filter(Boolean) : [];
  const listAllIds = async (apiObj) => {
    try {
      const arr = (await apiObj.getAll()) || [];
      const out = new Set();
      for (const it of arr) {
        const id = safeGet(it, ['getState_PrimitiveId'], '');
        if (id) out.add(String(id));
      }
      return out;
    } catch (e) {
      return null; // 查询失败返回 null，不谎称 0 残留
    }
  };
  let remainingPoly = trackedPoly.slice();
  let remainingStr = trackedStr.slice();
  let verified = false;
  // 轮询：先按「当前确认存在的 ID」删除（避免混入幽灵 ID 导致整批 delete 静默失败），删后重查真实画布
  for (let attempt = 0; attempt < 8; attempt++) {
    const curPoly = await listAllIds(eda.pcb_PrimitivePolyline);
    const curStr = await listAllIds(eda.pcb_PrimitiveString);
    if (curPoly === null || curStr === null) break;
    remainingPoly = remainingPoly.filter((id) => curPoly.has(id));
    remainingStr = remainingStr.filter((id) => curStr.has(id));
    verified = true;
    if (!remainingPoly.length && !remainingStr.length) break;
    if (remainingPoly.length) {
      try { await eda.pcb_PrimitivePolyline.delete(remainingPoly.slice()); } catch (e) {}
    }
    if (remainingStr.length) {
      try { await eda.pcb_PrimitiveString.delete(remainingStr.slice()); } catch (e) {}
    }
    await sleep(250);
    let afterPoly = await listAllIds(eda.pcb_PrimitivePolyline);
    let afterStr = await listAllIds(eda.pcb_PrimitiveString);
    if (afterPoly === null || afterStr === null) break;
    const leftPoly = remainingPoly.filter((id) => afterPoly.has(id));
    const leftStr = remainingStr.filter((id) => afterStr.has(id));
    for (const id of leftPoly) {
      try { await eda.pcb_PrimitivePolyline.delete([id]); } catch (e2) {}
    }
    for (const id of leftStr) {
      try { await eda.pcb_PrimitiveString.delete([id]); } catch (e2) {}
    }
    if (leftPoly.length || leftStr.length) await sleep(200);
  }
  const finalPoly = await listAllIds(eda.pcb_PrimitivePolyline);
  const finalStr = await listAllIds(eda.pcb_PrimitiveString);
  if (finalPoly !== null && finalStr !== null) {
    remainingPoly = remainingPoly.filter((id) => finalPoly.has(id));
    remainingStr = remainingStr.filter((id) => finalStr.has(id));
    verified = true;
  }
  // 清不掉的 ID 继续保留在 __tcOverlay 供后续重试，不谎报已清干净
  globalThis.__tcOverlay = { poly: remainingPoly, str: remainingStr };
  const remainingCount = verified ? (remainingPoly.length + remainingStr.length) : (trackedPoly.length + trackedStr.length);
  return {
    polyCount: trackedPoly.length,
    strCount: trackedStr.length,
    removedCount: trackedPoly.length + trackedStr.length - remainingCount,
    remainingTracked: remainingCount,
    remainingPolyIds: remainingPoly,
    remainingStrIds: remainingStr,
    verified,
  };
}

async function readRatlineItems() {
  const out = [];
  let cursor = undefined;
  for (let page = 0; page < 25; page++) {
    const opt = { limit: 1000 };
    if (cursor) opt.cursor = cursor;
    let res = null;
    try { res = await eda.pcb_Document.getRatlines(opt); } catch (e) { break; }
    if (!res) break;
    if (Array.isArray(res.items)) out.push(...res.items);
    if (!res.hasMore || !res.nextCursor) break;
    cursor = res.nextCursor;
  }
  return out;
}

function ratlineToTarget(r, padById, pads) {
  const sx = num(r.start && r.start.x, 0), sy = num(r.start && r.start.y, 0);
  const ex = num(r.end && r.end.x, 0), ey = num(r.end && r.end.y, 0);
  const sid = String(r.startId || '');
  const eid = String(r.endId || '');
  const sLabel = (padById[sid] && padLabelOf(padById[sid])) || nearestPadLabel(sx, sy, r.net, pads, 20);
  const eLabel = (padById[eid] && padLabelOf(padById[eid])) || nearestPadLabel(ex, ey, r.net, pads, 20);
  const net = String(r.net || '');
  return {
    kind: 'ratline',
    net,
    nets: net ? [net] : [],
    primitive_ids: [String(r.primitiveId || '')].filter(Boolean),
    start: [round2(sx), round2(sy)],
    end: [round2(ex), round2(ey)],
    start_id: sid,
    end_id: eid,
    start_label: sLabel,
    end_label: eLabel,
    extra: { length: num(r.length, 0), ratline_id: String(r.primitiveId || '') },
  };
}
"""


def _js(body: str) -> str:
    return _JS_PRELUDE.strip() + "\n" + body.strip() + "\n"


WAIT_PCB_READY_JS = _js(
    r"""
// 可选快速路径：已就绪且 uuid 匹配时不重复 openDocument
const prefUuid = typeof args.pcbUuid === 'string' ? args.pcbUuid : '';
if (!prefUuid && typeof globalThis.__tcTabId === 'string' && globalThis.__tcTabId) {
  try {
    const st = await eda.dmt_EditorControl.getDocumentReadyState(globalThis.__tcTabId);
    if (st === 'ready') {
      return {
        tabId: globalThis.__tcTabId,
        pcbUuid: globalThis.__tcPcbUuid || '',
        name: globalThis.__tcPcbName || 'PCB1',
      };
    }
  } catch (e) {}
}
const info = await ensurePcbTab(prefUuid);
if (!info || info.__tracecoach_error) {
  return info || { __tracecoach_error: 'PCB 就绪检查失败' };
}
return { tabId: info.tabId, pcbUuid: info.pcbUuid, name: info.name };
"""
)


READ_SNAPSHOT_JS = _js(
    r"""
const tabInfo = await ensurePcbTab(typeof args.pcbUuid === 'string' ? args.pcbUuid : '');
if (!tabInfo || tabInfo.__tracecoach_error) {
  return tabInfo || { __tracecoach_error: 'PCB 未就绪' };
}

let netlist = {};
try {
  const nlText = await eda.pcb_Net.getNetlist();
  netlist = typeof nlText === 'string' ? JSON.parse(nlText) : (nlText || {});
} catch (e) { netlist = {}; }
const nlComps = (netlist && netlist.components && typeof netlist.components === 'object') ? netlist.components : {};
const nlByDes = {};
for (const key of Object.keys(nlComps)) {
  const item = nlComps[key] || {};
  const props = item.props || {};
  const des = String(props.Designator || '');
  if (!des) continue;
  nlByDes[des] = { props, pinInfoMap: item.pinInfoMap || {} };
}

const { pads, padById, comps } = await loadBasicPadsAndComps();
for (const c of comps) {
  const nl = nlByDes[c.refdes];
  const pim = nl ? nl.pinInfoMap : {};
  c.pins = [];
  for (const pn of Object.keys(pim || {})) {
    const pi = pim[pn] || {};
    c.pins.push({
      designator: c.refdes,
      pin_number: String(pi.number || pn),
      pin_name: String(pi.name || ''),
      net: String(pi.net || ''),
    });
  }
  if (nl) {
    const props = nl.props || {};
    if (!c.footprint_name) c.footprint_name = String(props.FootprintName || props.Footprint || '');
    if (!c.value) c.value = String(props.Value || props.Name || props.DeviceName || '');
    if (!c.lcsc) c.lcsc = String(props['LCSC Part'] || props['Supplier Part'] || props.LCSC || '');
    if (!c.mpn) c.mpn = String(props['Manufacturer Part'] || props['ManufacturerPart'] || '');
  }
}

// 补焊盘 pin_name（来自 pinInfoMap）
const pinNameByRefNum = {};
for (const des of Object.keys(nlByDes)) {
  const pim = nlByDes[des].pinInfoMap || {};
  for (const pn of Object.keys(pim)) {
    const pi = pim[pn] || {};
    pinNameByRefNum[des + '.' + String(pi.number || pn)] = String(pi.name || '');
  }
}
for (const p of pads) {
  p.pin_name = pinNameByRefNum[p.refdes + '.' + p.number] || '';
}

// 走线（仅铜层，排除板框层 11）
let allLines = [];
try { allLines = (await eda.pcb_PrimitiveLine.getAll()) || []; } catch (e) {}
let signalLayerSet = { 1: true, 2: true };
let layers = [1, 2];
try {
  const ls = await eda.pcb_Layer.getAllLayers();
  const sig = (ls || []).filter((l) => l && l.type === 'SIGNAL' && l.layerStatus === 1).map((l) => Math.round(num(l.id)));
  if (sig.length) {
    layers = sig.slice();
    signalLayerSet = {};
    for (const id of sig) signalLayerSet[id] = true;
  }
} catch (e) {}
signalLayerSet[1] = true;
signalLayerSet[2] = true;

const tracks = [];
const outlineLines = [];
for (const t of allLines) {
  const layer = Math.round(num(safeGet(t, ['getState_Layer'], 1), 1));
  const rec = {
    primitive_id: String(safeGet(t, ['getState_PrimitiveId'], '') || ''),
    net: String(safeGet(t, ['getState_Net'], '') || ''),
    layer,
    x1: num(safeGet(t, ['getState_StartX'], 0)),
    y1: num(safeGet(t, ['getState_StartY'], 0)),
    x2: num(safeGet(t, ['getState_EndX'], 0)),
    y2: num(safeGet(t, ['getState_EndY'], 0)),
    width: num(safeGet(t, ['getState_LineWidth'], 10), 10),
  };
  if (layer === 11) outlineLines.push(rec);
  else if (signalLayerSet[layer] || (layer >= 15 && layer <= 44)) tracks.push(rec);
}

const viasRaw = [];
try {
  const vs = (await eda.pcb_PrimitiveVia.getAll()) || [];
  for (const v of vs) {
    viasRaw.push({
      primitive_id: String(safeGet(v, ['getState_PrimitiveId'], '') || ''),
      net: String(safeGet(v, ['getState_Net'], '') || ''),
      x: num(safeGet(v, ['getState_X'], 0)),
      y: num(safeGet(v, ['getState_Y'], 0)),
      diameter: num(safeGet(v, ['getState_Diameter'], 24), 24),
      hole_diameter: num(safeGet(v, ['getState_HoleDiameter'], 12), 12),
    });
  }
} catch (e) {}

// 板框（层 11 的 Polyline + Line + Arc）
const outlinePts = [];
try {
  const polys = (await eda.pcb_PrimitivePolyline.getAll()) || [];
  for (const pl of polys) {
    if (Math.round(num(safeGet(pl, ['getState_Layer'], -1), -1)) !== 11) continue;
    const pg = safeGet(pl, ['getState_Polygon'], null);
    const src = pg && typeof pg.getSource === 'function' ? pg.getSource() : null;
    const pts = polySrcToPoints(src);
    if (pts.length) {
      for (const pt of pts) outlinePts.push([round2(pt[0]), round2(pt[1])]);
    }
  }
} catch (e) {}
if (!outlinePts.length && outlineLines.length) {
  for (const l of outlineLines) {
    outlinePts.push([l.x1, l.y1]);
    outlinePts.push([l.x2, l.y2]);
  }
}
try {
  if (eda.pcb_PrimitiveArc && !outlineLines.length) {
    const arcs = (await eda.pcb_PrimitiveArc.getAll()) || [];
    for (const a of arcs) {
      if (Math.round(num(safeGet(a, ['getState_Layer'], -1), -1)) !== 11) continue;
      const sx = num(safeGet(a, ['getState_StartX'], 0)), sy = num(safeGet(a, ['getState_StartY'], 0));
      const ex = num(safeGet(a, ['getState_EndX'], sx)), ey = num(safeGet(a, ['getState_EndY'], sy));
      outlinePts.push([sx, sy], [ex, ey]);
    }
  }
} catch (e) {}

let bbox = bboxOfPoints(outlinePts);
if (!bbox) {
  const geomPts = [];
  for (const p of pads) geomPts.push([p.x - p.width / 2, p.y - p.height / 2], [p.x + p.width / 2, p.y + p.height / 2]);
  for (const t of tracks) geomPts.push([t.x1, t.y1], [t.x2, t.y2]);
  for (const v of viasRaw) geomPts.push([v.x, v.y]);
  bbox = bboxOfPoints(geomPts) || [0, 0, 0, 0];
}

// 禁走/约束区域
const keepouts = [];
try {
  const regs = (await eda.pcb_PrimitiveRegion.getAll()) || [];
  const ruleNames = { 2: 'NO_COMPONENTS', 5: 'NO_WIRES', 6: 'NO_FILLS', 7: 'NO_POURS', 8: 'NO_INNER_ELECTRICAL_LAYERS', 9: 'FOLLOW_REGION_RULE' };
  for (const r of regs) {
    let rules = safeGet(r, ['getState_RuleType'], []) || [];
    if (!Array.isArray(rules)) rules = [rules];
    const reason = rules.map((x) => ruleNames[x] || String(x)).join(',');
    const cp = safeGet(r, ['getState_ComplexPolygon'], null);
    let src = null;
    try { src = cp && typeof cp.getSource === 'function' ? cp.getSource() : null; } catch (e) {}
    const b = bboxOfPoints(polySrcToPoints(src));
    if (!b) continue;
    keepouts.push({
      name: String(safeGet(r, ['getState_RegionName'], '') || 'Region'),
      x1: b[0],
      y1: b[1],
      x2: b[2],
      y2: b[3],
      reason: reason || 'region',
      layer: Math.round(num(safeGet(r, ['getState_Layer'], 1), 1)),
      source: 'pcb_PrimitiveRegion',
    });
  }
} catch (e) {}

// 叠层信息（转纯 JSON 字段）
let stackup = {};
try {
  const su = await eda.pcb_Layer.getStackup();
  if (su) {
    stackup = {
      totalThickness: num(su.totalThickness, 0),
      unit: String(su.unit || 'mil'),
      layers: (su.layers || []).map((l) => ({
        layerId: l && l.layerId !== undefined ? l.layerId : null,
        layerName: String((l && l.layerName) || ''),
        layerType: String((l && l.layerType) || ''),
        thickness: num(l && l.thickness, 0),
        material: l && l.material !== undefined ? l.material : null,
      })),
    };
  }
} catch (e) { stackup = {}; }

// 飞线：首次初始化计算，避免每次 snapshot 触发新的命令组影响 undo
if (!globalThis.__tcRatInitDone) {
  try { await eda.pcb_Document.startCalculatingRatline(); } catch (e) {}
  globalThis.__tcRatInitDone = true;
  await sleep(800);
}
let rawRats = await readRatlineItems();
if (!rawRats.length && !globalThis.__tcRatsNonEmptyOnce) {
  try { await eda.pcb_Document.startCalculatingRatline(); } catch (e) {}
  await sleep(600);
  rawRats = await readRatlineItems();
}
if (rawRats.length) globalThis.__tcRatsNonEmptyOnce = true;

const ratslines = [];
for (const r of rawRats) {
  const t = ratlineToTarget(r, padById, pads);
  ratslines.push({
    primitive_id: String(r.primitiveId || ''),
    net: String(r.net || ''),
    start: t.start,
    end: t.end,
    start_id: t.start_id,
    end_id: t.end_id,
    start_label: t.start_label,
    end_label: t.end_label,
    length: num(r.length, 0),
  });
}

return {
  name: tabInfo.name || 'PCB1',
  uuid: tabInfo.pcbUuid || '',
  outline: outlinePts,
  bbox,
  components: comps,
  pads,
  tracks,
  vias: viasRaw,
  keepouts,
  ratslines,
  layers,
  stackup,
};
"""
)


READ_SELECTION_JS = _js(
    r"""
const tabInfo = await ensurePcbTab(typeof args.pcbUuid === 'string' ? args.pcbUuid : '');
if (!tabInfo || tabInfo.__tracecoach_error) {
  return tabInfo || { __tracecoach_error: 'PCB 未就绪' };
}

const { pads, padById } = await loadBasicPadsAndComps();

let rawRats = await readRatlineItems();
if (!rawRats.length && args.ratlineId) {
  try { await eda.pcb_Document.startCalculatingRatline(); } catch (e) {}
  await sleep(600);
  rawRats = await readRatlineItems();
}
const ratById = {};
for (const r of rawRats) ratById[String(r.primitiveId || '')] = r;

function emptyTarget(errMsg) {
  return {
    kind: '',
    net: '',
    nets: [],
    primitive_ids: [],
    start: [0, 0],
    end: [0, 0],
    start_id: '',
    end_id: '',
    start_label: '',
    end_label: '',
    extra: errMsg ? { error: errMsg } : {},
  };
}

function padToTarget(rec, label) {
  const lbl = label || padLabelOf(rec);
  return {
    kind: 'pad',
    net: rec.net || '',
    nets: rec.net ? [rec.net] : [],
    primitive_ids: [rec.primitive_id],
    start: [round2(rec.x), round2(rec.y)],
    end: [round2(rec.x), round2(rec.y)],
    start_id: rec.primitive_id,
    end_id: rec.primitive_id,
    start_label: lbl,
    end_label: lbl,
    extra: {
      number: rec.number,
      refdes: rec.refdes,
      width: rec.width,
      height: rec.height,
      layer: rec.layer,
      hole_diameter: rec.hole_diameter,
    },
  };
}

// 1) 指定 ratlineId
if (args.ratlineId !== undefined && args.ratlineId !== null && String(args.ratlineId) !== '') {
  const rid = String(args.ratlineId);
  const r = ratById[rid];
  if (!r) {
    const t = emptyTarget('ratline 不存在或已连接消除: ' + rid);
    t.primitive_ids = [rid];
    return t;
  }
  return ratlineToTarget(r, padById, pads);
}

// 2) 指定附近坐标点 point {x, y}
if (args.point && typeof args.point === 'object' && args.point.x !== undefined && args.point.y !== undefined) {
  const px = num(args.point.x, NaN), py = num(args.point.y, NaN);
  if (Number.isFinite(px) && Number.isFinite(py)) {
    // 优先焊盘中心命中
    let hitPad = null;
    for (const p of pads) {
      if (Math.abs(px - p.x) <= p.width / 2 + 2 && Math.abs(py - p.y) <= p.height / 2 + 2) {
        if (!hitPad || Math.hypot(px - p.x, py - p.y) < Math.hypot(px - hitPad.x, py - hitPad.y)) hitPad = p;
      }
    }
    if (hitPad) return padToTarget(hitPad);

    // 其次飞线段（25mil 容差）
    let bestRat = null, bestRatD = 25;
    for (const r of rawRats) {
      const d = pointSegDist(px, py, num(r.start && r.start.x), num(r.start && r.start.y), num(r.end && r.end.x), num(r.end && r.end.y));
      if (d <= bestRatD) { bestRatD = d; bestRat = r; }
    }

    // 走线命中
    const lines = (await eda.pcb_PrimitiveLine.getAll()) || [];
    let hitLine = null, hitLineD = Infinity;
    for (const l of lines) {
      const layer = Math.round(num(safeGet(l, ['getState_Layer'], 1), 1));
      if (layer === 11) continue;
      const x1 = num(safeGet(l, ['getState_StartX'], 0)), y1 = num(safeGet(l, ['getState_StartY'], 0));
      const x2 = num(safeGet(l, ['getState_EndX'], 0)), y2 = num(safeGet(l, ['getState_EndY'], 0));
      const w = num(safeGet(l, ['getState_LineWidth'], 10), 10);
      const d = pointSegDist(px, py, x1, y1, x2, y2);
      if (d <= w / 2 + 2 && d < hitLineD) {
        hitLineD = d;
        hitLine = { net: String(safeGet(l, ['getState_Net'], '') || ''), x1, y1, x2, y2, width: w, layer, pid: String(safeGet(l, ['getState_PrimitiveId'], '') || '') };
      }
    }
    if (hitLine) {
      const net = hitLine.net;
      return {
        kind: 'track',
        net,
        nets: net ? [net] : [],
        primitive_ids: hitLine.pid ? [hitLine.pid] : [],
        start: [round2(hitLine.x1), round2(hitLine.y1)],
        end: [round2(hitLine.x2), round2(hitLine.y2)],
        start_id: '',
        end_id: '',
        start_label: nearestPadLabel(hitLine.x1, hitLine.y1, net, pads, 30),
        end_label: nearestPadLabel(hitLine.x2, hitLine.y2, net, pads, 30),
        extra: { width: hitLine.width, layer: hitLine.layer },
      };
    }
    if (bestRat) return ratlineToTarget(bestRat, padById, pads);

    // 器件（距中心 120mil 内或焊盘包围盒内）
    const comps = (await eda.pcb_PrimitiveComponent.getAll()) || [];
    for (const c of comps) {
      const cx = num(safeGet(c, ['getState_X'], 0)), cy = num(safeGet(c, ['getState_Y'], 0));
      if (Math.hypot(px - cx, py - cy) <= 120) {
        const cid = String(safeGet(c, ['getState_PrimitiveId'], '') || '');
        const cpads = pads.filter((p) => p.component_id === cid);
        const nets = [...new Set(cpads.map((p) => p.net).filter(Boolean))];
        const des = String(safeGet(c, ['getState_Designator'], '') || '');
        return {
          kind: 'component',
          net: nets[0] || '',
          nets,
          primitive_ids: cid ? [cid] : [],
          start: [round2(cx), round2(cy)],
          end: [round2(cx), round2(cy)],
          start_id: '',
          end_id: '',
          start_label: des,
          end_label: des,
          extra: { refdes: des, pad_count: cpads.length },
        };
      }
    }
  }
  return emptyTarget('指定坐标附近未找到焊盘/飞线/走线/器件');
}

// 3) 指定 net
if (args.net !== undefined && args.net !== null && String(args.net) !== '') {
  const net = String(args.net);
  const netRats = rawRats.filter((r) => String(r.net || '') === net);
  const netPads = pads.filter((p) => p.net === net);
  const netLines = [];
  try {
    const ls = (await eda.pcb_PrimitiveLine.getAll()) || [];
    for (const l of ls) {
      if (String(safeGet(l, ['getState_Net'], '') || '') !== net) continue;
      const layer = Math.round(num(safeGet(l, ['getState_Layer'], 1), 1));
      if (layer !== 11) netLines.push(l);
    }
  } catch (e) {}
  const pids = netPads.map((p) => p.primitive_id);
  let sPt = [0, 0], ePt = [0, 0], sid = '', eid = '', sl = '', el = '';
  if (netRats.length) {
    const r0 = netRats[0];
    sPt = [round2(num(r0.start && r0.start.x)), round2(num(r0.start && r0.start.y))];
    ePt = [round2(num(r0.end && r0.end.x)), round2(num(r0.end && r0.end.y))];
    sid = String(r0.startId || '');
    eid = String(r0.endId || '');
    sl = (padById[sid] && padLabelOf(padById[sid])) || '';
    el = (padById[eid] && padLabelOf(padById[eid])) || '';
  } else if (netPads.length >= 2) {
    sPt = [round2(netPads[0].x), round2(netPads[0].y)];
    ePt = [round2(netPads[netPads.length - 1].x), round2(netPads[netPads.length - 1].y)];
    sid = netPads[0].primitive_id;
    eid = netPads[netPads.length - 1].primitive_id;
    sl = padLabelOf(netPads[0]);
    el = padLabelOf(netPads[netPads.length - 1]);
  } else if (netPads.length === 1) {
    sPt = ePt = [round2(netPads[0].x), round2(netPads[0].y)];
    sid = eid = netPads[0].primitive_id;
    sl = el = padLabelOf(netPads[0]);
  }
  return {
    kind: 'net',
    net,
    nets: [net],
    primitive_ids: pids,
    start: sPt,
    end: ePt,
    start_id: sid,
    end_id: eid,
    start_label: sl,
    end_label: el,
    extra: {
      pad_count: netPads.length,
      track_count: netLines.length,
      ratline_count: netRats.length,
      first_ratline_id: netRats.length ? String(netRats[0].primitiveId || '') : '',
    },
  };
}

// 4) 默认当前画布选中
const selIds = asIdArray(await safeGetAsync(eda.pcb_SelectControl, ['getAllSelectedPrimitives_PrimitiveId'], []));
if (!selIds.length) return emptyTarget('当前未选中任何图元，且未指定 ratlineId/point/net');

for (const id of selIds) {
  if (ratById[id]) return ratlineToTarget(ratById[id], padById, pads);
}

const objs = await safeGetAsync(eda.pcb_SelectControl, ['getAllSelectedPrimitives'], []);
const items = Array.isArray(objs) ? objs : [];
if (!items.length) {
  // 有些版本 getAllSelectedPrimitives 对焊盘返回空，回退用 selIds 查 padById
  const byIdPads = selIds.map((id) => padById[id]).filter(Boolean);
  if (byIdPads.length === 1) return padToTarget(byIdPads[0]);
  return emptyTarget('选中了图元但无法读取其属性');
}

const first = items[0];
const ptype = String((await safeGetAsync(first, ['getState_PrimitiveType'], first && first.primitiveType)) || '');
const nets = [];
const allPids = [];
const points = [];
for (const o of items) {
  const pid = String((await safeGetAsync(o, ['getState_PrimitiveId'], '')) || '');
  if (pid) allPids.push(pid);
  if (ratById[pid]) {
    const rt = ratlineToTarget(ratById[pid], padById, pads);
    if (rt.net && !nets.includes(rt.net)) nets.push(rt.net);
    points.push(rt.start, rt.end);
    continue;
  }
  const net = String((await safeGetAsync(o, ['getState_Net'], '')) || '');
  if (net && !nets.includes(net)) nets.push(net);
  const x = num(await safeGetAsync(o, ['getState_X'], null), NaN);
  const y = num(await safeGetAsync(o, ['getState_Y'], null), NaN);
  const x1 = num(await safeGetAsync(o, ['getState_StartX'], null), NaN);
  const y1 = num(await safeGetAsync(o, ['getState_StartY'], null), NaN);
  const x2 = num(await safeGetAsync(o, ['getState_EndX'], null), NaN);
  const y2 = num(await safeGetAsync(o, ['getState_EndY'], null), NaN);
  if (Number.isFinite(x1) && Number.isFinite(y1) && Number.isFinite(x2) && Number.isFinite(y2)) {
    points.push([round2(x1), round2(y1)], [round2(x2), round2(y2)]);
  } else if (Number.isFinite(x) && Number.isFinite(y)) {
    points.push([round2(x), round2(y)]);
  }
}

if (ptype === 'Pad' && items.length === 1) {
  const pid = allPids[0] || '';
  if (padById[pid]) return padToTarget(padById[pid]);
  const net = String((await safeGetAsync(first, ['getState_Net'], '')) || '');
  const numStr = String((await safeGetAsync(first, ['getState_PadNumber'], '')) || '');
  const x = num(await safeGetAsync(first, ['getState_X'], 0));
  const y = num(await safeGetAsync(first, ['getState_Y'], 0));
  const rec = { primitive_id: pid, refdes: '', number: numStr, net, x, y, width: 20, height: 20, layer: 1, hole_diameter: 0 };
  return padToTarget(rec, numStr);
}

if (ptype === 'Component') {
  const cid = allPids[0] || '';
  const des = String((await safeGetAsync(first, ['getState_Designator'], '')) || '');
  const cpads = pads.filter((p) => p.component_id === cid);
  const cnets = [...new Set(cpads.map((p) => p.net).filter(Boolean))];
  const useNets = cnets.length ? cnets : nets;
  const x = num(await safeGetAsync(first, ['getState_X'], 0));
  const y = num(await safeGetAsync(first, ['getState_Y'], 0));
  return {
    kind: 'component',
    net: useNets[0] || '',
    nets: useNets,
    primitive_ids: allPids,
    start: [round2(x), round2(y)],
    end: [round2(x), round2(y)],
    start_id: '',
    end_id: '',
    start_label: des,
    end_label: des,
    extra: { refdes: des, pad_count: cpads.length },
  };
}

const kind = ptype === 'Pad' ? 'pad' : 'track';
const s0 = points[0] || [0, 0];
const e0 = points.length > 1 ? points[points.length - 1] : s0;
const widthVal = num(await safeGetAsync(first, ['getState_LineWidth'], 0), 0);
const layerVal = num(await safeGetAsync(first, ['getState_Layer'], 0), 0);
return {
  kind,
  net: nets[0] || '',
  nets,
  primitive_ids: allPids.length ? allPids : selIds,
  start: s0,
  end: e0,
  start_id: '',
  end_id: '',
  start_label: s0 ? nearestPadLabel(s0[0], s0[1], nets[0] || '', pads, 30) : '',
  end_label: e0 ? nearestPadLabel(e0[0], e0[1], nets[0] || '', pads, 30) : '',
  extra: { primitiveType: ptype, selectedCount: items.length, width: widthVal, layer: layerVal },
};
"""
)


DRAW_OVERLAY_JS = _js(
    r"""
const tabInfo = await ensurePcbTab(typeof args.pcbUuid === 'string' ? args.pcbUuid : '');
if (!tabInfo || tabInfo.__tracecoach_error) {
  return tabInfo || { __tracecoach_error: 'PCB 未就绪' };
}

let nlBefore = '';
try { nlBefore = String(await eda.pcb_Net.getNetlist() || ''); } catch (e) { nlBefore = ''; }

// 清旧：只删 globalThis.__tcOverlay 记录的图元
await clearTrackedOverlayIds();

try { await Promise.resolve(eda.pcb_SelectControl.clearSelected()); } catch (e) {}
try { await eda.pcb_Layer.selectLayer(1); } catch (e) {}

const shapes = (args.shapes && typeof args.shapes === 'object') ? args.shapes : {};
const polylines = Array.isArray(shapes.polylines) ? shapes.polylines : [];
const strings = Array.isArray(shapes.strings) ? shapes.strings : [];

const newPolyIds = [];
const newStrIds = [];
let failedCount = 0;
const errors = [];

for (const p of polylines) {
  try {
    const rawPts = Array.isArray(p && p.points) ? p.points : [];
    const clean = [];
    for (const pt of rawPts) {
      if (!pt || pt.length < 2) continue;
      const x = Number(pt[0]), y = Number(pt[1]);
      if (!Number.isFinite(x) || !Number.isFinite(y)) continue;
      const rx = Math.round(x * 100) / 100, ry = Math.round(y * 100) / 100;
      if (!clean.length || clean[clean.length - 1][0] !== rx || clean[clean.length - 1][1] !== ry) {
        clean.push([rx, ry]);
      }
    }
    if (clean.length < 2) { failedCount += 1; continue; }
    const layer = Math.round(num(p.layer, 3) || 3);
    const width = num(p.width, 20) > 0 ? num(p.width, 20) : 20;
    // 数组格式：x0, y0, 'L', x1, y1, x2, y2 ...
    const flat = [clean[0][0], clean[0][1], 'L'];
    for (let i = 1; i < clean.length; i++) flat.push(clean[i][0], clean[i][1]);
    const item = await eda.pcb_PrimitivePolyline.create('', layer, eda.pcb_MathPolygon.createPolygon(flat), width, false);
    const pid = item ? String(item.getState_PrimitiveId() || '') : '';
    if (pid) newPolyIds.push(pid);
    else failedCount += 1;
  } catch (e) {
    failedCount += 1;
    if (errors.length < 5) errors.push(String(e && e.message ? e.message : e));
  }
}

for (const s of strings) {
  try {
    const text = String(s && s.text !== undefined ? s.text : '');
    if (!text) continue;
    const x = Number(s.x), y = Number(s.y);
    if (!Number.isFinite(x) || !Number.isFinite(y)) { failedCount += 1; continue; }
    const layer = Math.round(num(s.layer, 3) || 3);
    const fontSize = num(s.fontSize, 44) > 0 ? num(s.fontSize, 44) : 44;
    const lw = num(s.lineWidth !== undefined ? s.lineWidth : s.strokeWidth, 7);
    const lineWidth = lw > 0 ? lw : 7;
    const rotation = num(s.rotation, 0);
    // 参数顺序：layer, x, y, text, fontFamily, fontSize, lineWidth, alignMode, rotation,
    //          reverse, expansion, mirror, primitiveLock
    // alignMode=3 左下、mirror=false 正向可读；字体固定 'default'（实测最清晰）
    const item = await eda.pcb_PrimitiveString.create(layer, x, y, text, 'default', fontSize, lineWidth, 3, rotation, false, 0, false, false);
    const sid = item ? String(item.getState_PrimitiveId() || '') : '';
    if (sid) newStrIds.push(sid);
    else failedCount += 1;
  } catch (e) {
    failedCount += 1;
    if (errors.length < 5) errors.push(String(e && e.message ? e.message : e));
  }
}

globalThis.__tcOverlay = { poly: newPolyIds, str: newStrIds };

const reg = normalizeRegion(args.region);
try { await eda.pcb_Layer.selectLayer(1); } catch (e) {}
if (reg) {
  await tcZoomRegionMils(reg, tabInfo.tabId);
  await sleep(750);
}

let nlAfter = '';
try { nlAfter = String(await eda.pcb_Net.getNetlist() || ''); } catch (e) { nlAfter = nlBefore; }

return {
  ok: true,
  polyCount: newPolyIds.length,
  strCount: newStrIds.length,
  netlistUnchanged: nlBefore === nlAfter,
  overlayIds: { poly: newPolyIds.slice(), str: newStrIds.slice() },
  failedCount,
  errors,
};
"""
)


CLEAR_OVERLAY_JS = _js(
    r"""
const removed = await clearTrackedOverlayIds();
return {
  cleared: removed.verified ? removed.remainingTracked === 0 : false,
  remainingTracked: removed.remainingTracked,
  remainingPolyCount: (removed.remainingPolyIds || []).length,
  remainingStrCount: (removed.remainingStrIds || []).length,
  removedPolyCount: removed.polyCount - (removed.remainingPolyIds || []).length,
  removedStrCount: removed.strCount - (removed.remainingStrIds || []).length,
  removedCount: removed.removedCount,
  verified: removed.verified,
};
"""
)


APPLY_COPPER_JS = _js(
    r"""
const tabInfo = await ensurePcbTab(typeof args.pcbUuid === 'string' ? args.pcbUuid : '');
if (!tabInfo || tabInfo.__tracecoach_error) {
  return tabInfo || { __tracecoach_error: 'PCB 未就绪' };
}

const baseNet = String(args.net || '');
const baseLayer = Math.round(num(args.layer, 1) || 1);
const baseWidth = num(args.width, 10) > 0 ? num(args.width, 10) : 10;
const tracks = Array.isArray(args.tracks) ? args.tracks : [];
const vias = Array.isArray(args.vias) ? args.vias : [];

function parseTrackSeg(t) {
  if (Array.isArray(t) && t.length >= 4) {
    return { x1: num(t[0], NaN), y1: num(t[1], NaN), x2: num(t[2], NaN), y2: num(t[3], NaN), width: num(t[4], baseWidth), net: baseNet, layer: baseLayer };
  }
  if (t && typeof t === 'object') {
    return {
      x1: num(t.x1, NaN),
      y1: num(t.y1, NaN),
      x2: num(t.x2, NaN),
      y2: num(t.y2, NaN),
      width: num(t.width, baseWidth) > 0 ? num(t.width, baseWidth) : baseWidth,
      net: t.net !== undefined && t.net !== null ? String(t.net) : baseNet,
      layer: Math.round(num(t.layer, baseLayer) || baseLayer),
    };
  }
  return null;
}

function parseViaSpec(v) {
  if (Array.isArray(v) && v.length >= 2) {
    return {
      x: num(v[0], NaN),
      y: num(v[1], NaN),
      diameter: v.length >= 3 ? num(v[2], 24) : 24,
      hole: v.length >= 4 ? num(v[3], 12) : 12,
      net: baseNet,
    };
  }
  if (v && typeof v === 'object') {
    const hole = num(v.hole_diameter !== undefined ? v.hole_diameter : v.holeDiameter, 12);
    const dia = num(v.diameter, 24);
    return {
      x: num(v.x, NaN),
      y: num(v.y, NaN),
      diameter: dia,
      hole,
      net: v.net !== undefined && v.net !== null ? String(v.net) : baseNet,
    };
  }
  return null;
}

let groupId = '';
try {
  const g = await eda.pcb_Document.beginCommandGroup('TraceCoach apply plan');
  groupId = typeof g === 'string' ? g : String((g && g.groupId) || '');
} catch (e) {
  return { __tracecoach_error: 'beginCommandGroup 失败: ' + String(e && e.message ? e.message : e) };
}
if (!groupId) {
  return { __tracecoach_error: 'beginCommandGroup 未返回 groupId' };
}

const createdTrackIds = [];
const createdViaIds = [];
const errors = [];

try {
  for (const raw of tracks) {
    const seg = parseTrackSeg(raw);
    if (!seg) continue;
    if (![seg.x1, seg.y1, seg.x2, seg.y2].every((v) => Number.isFinite(v))) {
      errors.push('走线坐标非法');
      continue;
    }
    if (Math.hypot(seg.x2 - seg.x1, seg.y2 - seg.y1) < 1e-6) continue;
    if (!(seg.width > 0)) {
      errors.push('走线宽度必须为正');
      continue;
    }
    try {
      const item = await eda.pcb_PrimitiveLine.create(seg.net, seg.layer, seg.x1, seg.y1, seg.x2, seg.y2, seg.width, false);
      const pid = item ? String(item.getState_PrimitiveId() || '') : '';
      if (pid) createdTrackIds.push(pid);
      else errors.push('走线创建返回空对象');
    } catch (e) {
      errors.push('走线失败: ' + String(e && e.message ? e.message : e));
    }
  }

  for (const raw of vias) {
    const v = parseViaSpec(raw);
    if (!v) continue;
    if (![v.x, v.y, v.diameter, v.hole].every((n) => Number.isFinite(n))) {
      errors.push('过孔参数非法');
      continue;
    }
    if (v.hole <= 0 || v.diameter <= v.hole) {
      errors.push('过孔外径必须大于孔径且孔径>0');
      continue;
    }
    try {
      // 实测参数顺序：create(net, x, y, holeDiameter, diameter, viaType, ...)
      const item = await eda.pcb_PrimitiveVia.create(v.net, v.x, v.y, v.hole, v.diameter, 0);
      const pid = item ? String(item.getState_PrimitiveId() || '') : '';
      if (pid) createdViaIds.push(pid);
      else errors.push('过孔创建返回空对象');
    } catch (e) {
      errors.push('过孔失败: ' + String(e && e.message ? e.message : e));
    }
  }

  const appliedCount = createdTrackIds.length + createdViaIds.length;
  if (appliedCount === 0) {
    try { await eda.pcb_Document.rollbackCommandGroup(groupId); } catch (e) {}
    return {
      appliedCount: 0,
      createdTrackIds: [],
      createdViaIds: [],
      committed: false,
      errors,
    };
  }

  const committed = await eda.pcb_Document.commitCommandGroup(groupId);
  if (!committed) {
    try { await eda.pcb_Document.rollbackCommandGroup(groupId); } catch (e) {}
    return {
      appliedCount: 0,
      createdTrackIds: [],
      createdViaIds: [],
      committed: false,
      errors: errors.concat(['commitCommandGroup 返回 false，已回滚']),
    };
  }

  if (args.save === true) {
    try { await eda.pcb_Document.save(); } catch (e) {}
  }

  return {
    appliedCount,
    createdTrackIds,
    createdViaIds,
    committed: true,
    errors,
  };
} catch (e) {
  try { await eda.pcb_Document.rollbackCommandGroup(groupId); } catch (e2) {}
  return { __tracecoach_error: '落铜异常已回滚: ' + String(e && e.message ? e.message : e) };
}
"""
)


UNDO_JS = _js(
    r"""
const tabInfo = await ensurePcbTab(typeof args.pcbUuid === 'string' ? args.pcbUuid : '');
if (!tabInfo || tabInfo.__tracecoach_error) {
  return tabInfo || { __tracecoach_error: 'PCB 未就绪' };
}
try {
  const undone = await eda.pcb_Document.undoLastCommandGroup();
  await sleep(300);
  return { undone: Boolean(undone) };
} catch (e) {
  return { undone: false, error: String(e && e.message ? e.message : e) };
}
"""
)


CAPTURE_PNG_JS = _js(
    r"""
const tabInfo = await ensurePcbTab(typeof args.pcbUuid === 'string' ? args.pcbUuid : '');
if (!tabInfo || tabInfo.__tracecoach_error) {
  return tabInfo || { __tracecoach_error: 'PCB 未就绪' };
}
const tabId = args.tabId || tabInfo.tabId || globalThis.__tcTabId;

const clearSel = args.clearSelection !== false && args.clearSelection !== 0;
let savedIds = [];
let cleared = false;

try {
  if (clearSel) {
    savedIds = asIdArray(await safeGetAsync(eda.pcb_SelectControl, ['getAllSelectedPrimitives_PrimitiveId'], []));
    if (savedIds.length) {
      await Promise.resolve(eda.pcb_SelectControl.clearSelected());
      cleared = true;
      await sleep(400);
    }
  }

  const reg = normalizeRegion(args.region);
  if (reg) {
    await tcZoomRegionMils(reg, tabId);
    await sleep(800);
  } else if (args.zoomToBoard === true) {
    try { await eda.pcb_Document.zoomToBoardOutline(); } catch (e) {}
    await sleep(500);
  }

  const blob = await eda.dmt_EditorControl.getCurrentRenderedAreaImage(tabId);
  if (!blob) {
    return { __tracecoach_error: 'getCurrentRenderedAreaImage 返回空（画布可能未激活）' };
  }
  const dataUrl = await new Promise((resolve, reject) => {
    const fr = new FileReader();
    fr.onload = () => resolve(String(fr.result || ''));
    fr.onerror = () => reject(new Error('FileReader 读取 Blob 失败'));
    fr.readAsDataURL(blob);
  });
  const commaIdx = dataUrl.indexOf(',');
  const header = commaIdx >= 0 ? dataUrl.slice(0, commaIdx) : '';
  const b64 = commaIdx >= 0 ? dataUrl.slice(commaIdx + 1) : dataUrl;
  let mime = 'image/png';
  if (header.indexOf('data:') === 0 && header.indexOf(';') > 5) mime = header.slice(5, header.indexOf(';'));
  else if (blob.type) mime = blob.type;
  const size = Math.floor(b64.length * 3 / 4) - (b64.endsWith('==') ? 2 : (b64.endsWith('=') ? 1 : 0));
  return { base64: b64, mime, size: size > 0 ? size : (blob.size || 0) };
} catch (e) {
  return { __tracecoach_error: '截图失败: ' + String(e && e.message ? e.message : e) };
} finally {
  if (cleared && savedIds.length) {
    try { await Promise.resolve(eda.pcb_SelectControl.doSelectPrimitives(savedIds)); } catch (e) {}
  }
}
"""
)


REGISTER_EVENTS_JS = _js(
    r"""
const port = Math.round(num(args.port, 0));
const token = args.token !== undefined && args.token !== null ? String(args.token) : '';
if (port <= 0 || port > 65535) {
  return { __tracecoach_error: '非法端口: ' + String(args.port) };
}

// 先移除旧的监听器与计时器
const oldIds = Array.isArray(globalThis.__tcEventIds) ? globalThis.__tcEventIds : [];
for (const id of oldIds) {
  try { eda.pcb_Event.removeEventListener(id); } catch (e) {}
}
if (globalThis.__tcEventTimers && typeof globalThis.__tcEventTimers === 'object') {
  for (const k of Object.keys(globalThis.__tcEventTimers)) {
    try { clearTimeout(globalThis.__tcEventTimers[k]); } catch (e) {}
  }
}
globalThis.__tcEventTimers = {};
globalThis.__tcEventConfig = { port, token };

function isOverlayPrimitive(props) {
  const st = globalThis.__tcOverlay || { poly: [], str: [] };
  const own = new Set([...(st.poly || []), ...(st.str || [])].map(String));
  const arr = Array.isArray(props) ? props : (props ? [props] : []);
  if (!arr.length || !own.size) return false;
  return arr.every((p) => p && own.has(String(p.primitiveId || (typeof p.getState_PrimitiveId === 'function' ? p.getState_PrimitiveId() : '') || '')));
}

function postEvent(kind, eventType, props, rawType) {
  try {
    const cfg = globalThis.__tcEventConfig || { port, token };
    let summaryProps = [];
    try {
      const arr = Array.isArray(props) ? props.slice(0, 8) : (props ? [props] : []);
      summaryProps = arr.map((p) => {
        if (!p || typeof p !== 'object') return p;
        const out = {};
        for (const k of ['primitiveId', 'primitiveType', 'net', 'padNumber']) {
          if (p[k] !== undefined && (typeof p[k] !== 'object' || p[k] === null)) out[k] = p[k];
        }
        return out;
      });
    } catch (e) { summaryProps = []; }

    Promise.resolve()
      .then(async () => {
        let selIds = [];
        try {
          const ids = await Promise.resolve(eda.pcb_SelectControl.getAllSelectedPrimitives_PrimitiveId());
          selIds = asIdArray(ids).slice(0, 20);
        } catch (e) { selIds = []; }
        const basePayload = {
          token: cfg.token || token || '',
          source: 'tracecoach-eda',
          event_kind: kind,
          event_type: String(eventType || ''),
          cb_arg_type: String(rawType === undefined ? '' : rawType).slice(0, 40),
          ts: Date.now(),
          selectedIds: selIds,
          props: summaryProps,
        };
        // 嘉立创扩展沙箱禁用原生 fetch（抛 [pro-api] 扩展内 fetch() 方法已被禁用），
        // 且实测 4.1.148 SYS_ClientUrl.request 会丢弃请求 body，因此用官方 SYS_ClientUrl GET + URL 查询参数推送。
        const url = 'http://127.0.0.1:' + cfg.port + '/api/eda-event?payload=' + encodeURIComponent(JSON.stringify(basePayload));
        if (eda.sys_ClientUrl && typeof eda.sys_ClientUrl.request === 'function') {
          try {
            await eda.sys_ClientUrl.request(url, 'GET', undefined, { headers: { 'Content-Type': 'application/json' } });
            return;
          } catch (e1) {}
        }
        if (typeof fetch === 'function') {
          try { await fetch('http://127.0.0.1:' + cfg.port + '/api/eda-event', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(basePayload) }); } catch (e2) {}
        }
      })
      .catch(() => {});
  } catch (e) {}
}

const tag = String(Date.now()) + '_' + Math.floor(Math.random() * 100000);
const idsToAdd = [
  { id: 'tc_ev_mouse_sel_' + tag, kind: 'mouse', type: 'selected', via: 'mouse' },
  { id: 'tc_ev_mouse_clr_' + tag, kind: 'mouse', type: 'clearSelected', via: 'mouse' },
  { id: 'tc_ev_prim_' + tag, kind: 'primitive', type: 'all', via: 'primitive' },
];
const registered = [];
const failed = [];
const newIds = [];

for (const spec of idsToAdd) {
  try {
    const cb = (eventType, props) => {
      try {
        if (spec.kind === 'primitive') {
          if (isOverlayPrimitive(props)) return;
          // 图元事件节流合并，300ms 内只推一次
          const timers = globalThis.__tcEventTimers || (globalThis.__tcEventTimers = {});
          if (timers[spec.id]) clearTimeout(timers[spec.id]);
          timers[spec.id] = setTimeout(() => {
            try { postEvent(spec.kind, spec.type, props, eventType); } catch (e) {}
          }, 300);
          return;
        }
        postEvent(spec.kind, spec.type, props, eventType);
      } catch (e) {}
    };
    if (spec.via === 'mouse') {
      eda.pcb_Event.addMouseEventListener(spec.id, spec.type, cb, false);
    } else {
      eda.pcb_Event.addPrimitiveEventListener(spec.id, spec.type, cb, false);
    }
    let exists = true;
    try { exists = !!eda.pcb_Event.isEventListenerAlreadyExist(spec.id); } catch (e) {}
    if (exists) {
      registered.push(spec.id);
      newIds.push(spec.id);
    } else {
      failed.push({ id: spec.id, error: 'isEventListenerAlreadyExist=false' });
    }
  } catch (e) {
    failed.push({ id: spec.id, error: String(e && e.message ? e.message : e) });
  }
}

globalThis.__tcEventIds = newIds;
return {
  ok: registered.length > 0,
  port,
  token,
  registered,
  failed,
  count: registered.length,
};
"""
)


REMOVE_EVENTS_JS = _js(
    r"""
const ids = Array.isArray(globalThis.__tcEventIds) ? globalThis.__tcEventIds.slice() : [];
let removed = 0;
for (const id of ids) {
  try {
    eda.pcb_Event.removeEventListener(id);
    removed += 1;
  } catch (e) {}
}
const timers = globalThis.__tcEventTimers || {};
for (const k of Object.keys(timers)) {
  try { clearTimeout(timers[k]); } catch (e) {}
}
globalThis.__tcEventTimers = {};
globalThis.__tcEventIds = [];
return { ok: true, removed, remainingTracked: 0 };
"""
)


__all__ = [
    "WAIT_PCB_READY_JS",
    "READ_SNAPSHOT_JS",
    "READ_SELECTION_JS",
    "DRAW_OVERLAY_JS",
    "CLEAR_OVERLAY_JS",
    "APPLY_COPPER_JS",
    "UNDO_JS",
    "CAPTURE_PNG_JS",
    "REGISTER_EVENTS_JS",
    "REMOVE_EVENTS_JS",
]
