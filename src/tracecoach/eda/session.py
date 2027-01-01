"""EdaSession：把 BoardModel/GuidancePlan/InspectReport 与嘉立创画布串起来（纯标准库）。"""
from __future__ import annotations

import base64
import dataclasses
import math
import os
from typing import Any, Optional

from tracecoach.model import (
    BoardModel,
    ComponentInfo,
    KeepoutZone,
    Pad,
    PinInfo,
    RatsnestLink,
    SelectedTarget,
    Track,
    Via,
    target_from_dict,
)

from tracecoach.eda.cli_client import EdaOperationError, LcedaCli
from tracecoach.eda.overlay import inspect_to_overlay_shapes, plan_to_overlay_shapes
from tracecoach.eda.scripts import (
    APPLY_COPPER_JS,
    CAPTURE_PNG_JS,
    CLEAR_OVERLAY_JS,
    DRAW_OVERLAY_JS,
    READ_SELECTION_JS,
    READ_SNAPSHOT_JS,
    REGISTER_EVENTS_JS,
    REMOVE_EVENTS_JS,
    UNDO_JS,
    WAIT_PCB_READY_JS,
)


def _field(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _kwargs_for(cls: type, d: dict[str, Any]) -> dict[str, Any]:
    known = {f.name for f in dataclasses.fields(cls)}
    return {k: v for k, v in d.items() if k in known}


def _to_point2(v: Any) -> tuple[float, float]:
    """把 [x, y] / (x, y) / {x, y} 转成二元浮点 tuple。"""
    x, y = 0.0, 0.0
    if isinstance(v, dict):
        try:
            x, y = float(v.get("x", 0.0)), float(v.get("y", 0.0))
        except (TypeError, ValueError):
            x, y = 0.0, 0.0
    elif isinstance(v, (list, tuple)) and len(v) >= 2:
        try:
            x, y = float(v[0]), float(v[1])
        except (TypeError, ValueError):
            x, y = 0.0, 0.0
    if not math.isfinite(x):
        x = 0.0
    if not math.isfinite(y):
        y = 0.0
    return (x, y)


def _pin_from_dict(p: Any) -> PinInfo:
    if isinstance(p, PinInfo):
        return p
    if not isinstance(p, dict):
        return PinInfo(designator="", pin_number=str(p))
    kw = _kwargs_for(PinInfo, p)
    kw.setdefault("designator", "")
    kw.setdefault("pin_number", "")
    kw["pin_number"] = str(kw["pin_number"])
    kw["designator"] = str(kw["designator"])
    return PinInfo(**kw)


def _comp_from_dict(c: Any) -> ComponentInfo:
    if isinstance(c, ComponentInfo):
        return c
    d = c if isinstance(c, dict) else {}
    kw = _kwargs_for(ComponentInfo, d)
    kw.setdefault("refdes", "")
    kw["refdes"] = str(kw.get("refdes") or "")
    pins = d.get("pins") or []
    kw["pins"] = [_pin_from_dict(p) for p in pins] if isinstance(pins, list) else []
    attrs = d.get("attrs")
    if attrs is not None and not isinstance(attrs, dict):
        kw["attrs"] = {}
    return ComponentInfo(**kw)


def _simple_dc_from_dict(cls: type, item: Any, required_defaults: Optional[dict[str, Any]] = None) -> Any:
    if isinstance(item, cls):
        return item
    d = item if isinstance(item, dict) else {}
    kw = _kwargs_for(cls, d)
    for k, v in (required_defaults or {}).items():
        kw.setdefault(k, v)
    return cls(**kw)


def _to_bbox(v: Any) -> tuple[float, float, float, float]:
    if isinstance(v, dict):
        if "minX" in v or "minY" in v:
            vals = (v.get("minX", 0), v.get("minY", 0), v.get("maxX", 0), v.get("maxY", 0))
        else:
            vals = (v.get("x1", 0), v.get("y1", 0), v.get("x2", 0), v.get("y2", 0))
    elif isinstance(v, (list, tuple)) and len(v) >= 4:
        vals = (v[0], v[1], v[2], v[3])
    else:
        return (0.0, 0.0, 0.0, 0.0)
    out = []
    for x in vals:
        try:
            f = float(x)
        except (TypeError, ValueError):
            f = 0.0
        out.append(f if math.isfinite(f) else 0.0)
    return (out[0], out[1], out[2], out[3])


def board_from_snapshot_dict(d: dict, topology: Any = None) -> BoardModel:
    """把 READ_SNAPSHOT_JS 返回的嵌套 dict 转成 BoardModel。

    topology 参数保留用于调用方统一传参（BoardModel 本身不含 topology 字段）。
    bbox 统一为 (min_x, min_y, max_x, max_y)。
    """
    data = d if isinstance(d, dict) else {}
    outline = [_to_point2(p) for p in (data.get("outline") or [])]
    bbox = _to_bbox(data.get("bbox"))
    if bbox == (0.0, 0.0, 0.0, 0.0) and outline:
        xs = [p[0] for p in outline]
        ys = [p[1] for p in outline]
        bbox = (min(xs), min(ys), max(xs), max(ys))

    comps = [_comp_from_dict(c) for c in (data.get("components") or [])]
    pads = []
    for p in data.get("pads") or []:
        pd = p if isinstance(p, dict) else {}
        pads.append(_simple_dc_from_dict(Pad, pd, {"primitive_id": str(pd.get("primitive_id", "") or "")}))
    tracks = [_simple_dc_from_dict(Track, t if isinstance(t, dict) else {}) for t in (data.get("tracks") or [])]
    vias = [_simple_dc_from_dict(Via, v if isinstance(v, dict) else {}) for v in (data.get("vias") or [])]
    keepouts = []
    for k in data.get("keepouts") or []:
        kd = k if isinstance(k, dict) else {}
        keepouts.append(
            _simple_dc_from_dict(
                KeepoutZone,
                kd,
                {
                    "name": str(kd.get("name") or "Keepout"),
                    "x1": 0.0,
                    "y1": 0.0,
                    "x2": 0.0,
                    "y2": 0.0,
                },
            )
        )
    ratslines = []
    for r in data.get("ratslines") or []:
        rd = r if isinstance(r, dict) else {}
        kw = _kwargs_for(RatsnestLink, rd)
        kw.setdefault("primitive_id", "")
        kw.setdefault("net", "")
        kw["start"] = _to_point2(rd.get("start"))
        kw["end"] = _to_point2(rd.get("end"))
        ratslines.append(RatsnestLink(**kw))

    layers_raw = data.get("layers")
    layers = [int(x) for x in layers_raw if isinstance(x, (int, float))] if isinstance(layers_raw, list) else []
    stackup = data.get("stackup") if isinstance(data.get("stackup"), dict) else {}

    return BoardModel(
        name=str(data.get("name") or "PCB1"),
        uuid=str(data.get("uuid") or ""),
        outline=outline,
        bbox=bbox,
        components=comps,
        pads=pads,
        tracks=tracks,
        vias=vias,
        keepouts=keepouts,
        ratslines=ratslines,
        layers=layers or [1, 2],
        stackup=dict(stackup),
    )


def target_from_selection_dict(d: dict) -> SelectedTarget:
    """把 READ_SELECTION_JS 返回的 dict 转成 SelectedTarget（start/end 为 tuple）。"""
    data = dict(d) if isinstance(d, dict) else {}
    t = target_from_dict(data)
    t.start = _to_point2(t.start)
    t.end = _to_point2(t.end)
    t.nets = [str(n) for n in (t.nets or []) if n]
    t.primitive_ids = [str(p) for p in (t.primitive_ids or []) if p]
    if t.kind == "net" and not t.net and t.nets:
        t.net = t.nets[0]
    return t


def _shapes_region(shapes: dict[str, Any], margin: float = 150.0) -> Optional[list[float]]:
    pts: list[tuple[float, float]] = []
    right_extra = 0.0
    for p in shapes.get("polylines") or []:
        for xy in p.get("points") or []:
            pts.append(_to_point2(xy))
    for s in shapes.get("strings") or []:
        pts.append(_to_point2((s.get("x", 0), s.get("y", 0))))
        fs = float(s.get("fontSize", 40) or 40)
        txt = str(s.get("text", "") or "")
        est_w = sum(fs if ord(ch) > 127 else fs * 0.6 for ch in txt)
        right_extra = max(right_extra, est_w + 80.0)
    if not pts:
        return None
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    x1, x2 = min(xs), max(xs)
    y1, y2 = min(ys), max(ys)
    mx = max(margin, (x2 - x1) * 0.2)
    my = max(margin, (y2 - y1) * 0.2)
    left, right = x1 - mx, x2 + mx + right_extra
    bottom, top = y1 - my, y2 + my
    if right - left < 400:
        cx = (left + right) / 2.0
        left, right = cx - 200.0, cx + 200.0
    if top - bottom < 400:
        cy = (top + bottom) / 2.0
        bottom, top = cy - 200.0, cy + 200.0
    return [round(left, 2), round(right, 2), round(top, 2), round(bottom, 2)]


def _norm_region_arg(region: Any) -> Optional[list[float]]:
    """把 region 归一成 [left, right, top, bottom]（保证 right>left 且 top>bottom）。"""
    if region is None:
        return None
    if isinstance(region, (list, tuple)) and len(region) >= 4:
        l, r, t, b = float(region[0]), float(region[1]), float(region[2]), float(region[3])
        return [min(l, r), max(l, r), max(t, b), min(t, b)]
    if isinstance(region, dict):
        if any(k in region for k in ("left", "right", "top", "bottom")):
            l = float(region.get("left", 0.0))
            r = float(region.get("right", 0.0))
            t = float(region.get("top", 0.0))
            b = float(region.get("bottom", 0.0))
            return [min(l, r), max(l, r), max(t, b), min(t, b)]
        x1 = float(region.get("x1", region.get("minX", 0.0)))
        x2 = float(region.get("x2", region.get("maxX", 0.0)))
        y1 = float(region.get("y1", region.get("minY", 0.0)))
        y2 = float(region.get("y2", region.get("maxY", 0.0)))
        return [min(x1, x2), max(x1, x2), max(y1, y2), min(y1, y2)]
    raise ValueError(f"非法 region 参数: {region!r}")


class EdaSession:
    """管理一个由 TraceCoach 创建的嘉立创 CLI 会话。"""

    def __init__(self, cli=None) -> None:
        self.cli = cli if cli is not None else LcedaCli()
        self.session_id: Optional[str] = None
        self.project_path: Optional[str] = None
        self.headless: bool = True
        self.mode: Optional[str] = None
        self.tab_id: Optional[str] = None
        self.pcb_uuid: Optional[str] = None
        self._events_registered = False

    def open(self, project_path=None, headless=True, mode=None):
        if self.session_id:
            return self
        self.session_id = self.cli.open_session(path=project_path, headless=headless, mode=mode, reuse=False)
        self.project_path = project_path
        self.headless = bool(headless)
        self.mode = mode
        return self

    def _require_session(self) -> str:
        if not self.session_id:
            raise EdaOperationError("EDA 会话尚未打开，请先调用 open()", code="SESSION_NOT_OPEN")
        return self.session_id

    def ensure_ready(self, pcb_uuid=None):
        sid = self._require_session()
        args: dict[str, Any] = {}
        if pcb_uuid:
            args["pcbUuid"] = str(pcb_uuid)
        res = self.cli.invoke(sid, WAIT_PCB_READY_JS, args=args, timeout_ms=120000)
        if isinstance(res, dict):
            self.tab_id = res.get("tabId") or self.tab_id
            self.pcb_uuid = res.get("pcbUuid") or self.pcb_uuid
        return res

    def snapshot(self) -> BoardModel:
        sid = self._require_session()
        d = self.cli.invoke(sid, READ_SNAPSHOT_JS, args={}, timeout_ms=90000)
        return board_from_snapshot_dict(d or {})

    def selection(self, ratline_id=None, near=None, net=None) -> SelectedTarget:
        sid = self._require_session()
        args: dict[str, Any] = {}
        if ratline_id is not None:
            args["ratlineId"] = str(ratline_id)
        if near is not None:
            px, py = _to_point2(near)
            args["point"] = {"x": px, "y": py}
        if net is not None:
            args["net"] = str(net)
        d = self.cli.invoke(sid, READ_SELECTION_JS, args=args, timeout_ms=60000)
        return target_from_selection_dict(d or {})

    def show_plan(self, plan, overlay_layer=3):
        sid = self._require_session()
        shapes = plan_to_overlay_shapes(plan, overlay_layer=overlay_layer)
        args: dict[str, Any] = {"shapes": shapes, "overlayLayer": overlay_layer}
        region = _shapes_region(shapes)
        if region is not None:
            args["region"] = region
        return self.cli.invoke(sid, DRAW_OVERLAY_JS, args=args, timeout_ms=90000)

    def show_inspect(self, report, overlay_layer=3):
        sid = self._require_session()
        shapes = inspect_to_overlay_shapes(report, overlay_layer=overlay_layer)
        args: dict[str, Any] = {"shapes": shapes, "overlayLayer": overlay_layer}
        region = _shapes_region(shapes)
        if region is not None:
            args["region"] = region
        return self.cli.invoke(sid, DRAW_OVERLAY_JS, args=args, timeout_ms=90000)

    def clear_overlay(self):
        if not self.session_id:
            return {"cleared": True, "remainingTracked": 0}
        return self.cli.invoke(self.session_id, CLEAR_OVERLAY_JS, args={}, timeout_ms=60000)

    def apply_plan(self, plan, save=False):
        sid = self._require_session()
        poly_raw = _field(plan, "polyline", None)
        if not isinstance(poly_raw, (list, tuple)) or len(poly_raw) < 2:
            raise ValueError("apply_plan 需要 plan.polyline 至少包含 2 个点 (len>=2)")

        pts: list[tuple[float, float]] = []
        for p in poly_raw:
            pt = _to_point2(p)
            if not pts or math.hypot(pt[0] - pts[-1][0], pt[1] - pts[-1][1]) >= 1.0:
                pts.append(pt)
        if len(pts) < 2:
            raise ValueError("apply_plan 的 plan.polyline 退化（缺少长度 ≥1mil 的有效线段）")

        w_rec = _field(plan, "recommended_width_mil", 0) or 0
        w_min = _field(plan, "min_width_mil", 10.0) or 10.0
        width = float(w_rec) if float(w_rec) > 0 else float(w_min)
        layer = int(_field(plan, "layer", 1) or 1)
        net = _field(plan, "net", "") or _field(_field(plan, "target", None), "net", "") or ""

        tracks = []
        for i in range(len(pts) - 1):
            tracks.append(
                {
                    "x1": round(pts[i][0], 2),
                    "y1": round(pts[i][1], 2),
                    "x2": round(pts[i + 1][0], 2),
                    "y2": round(pts[i + 1][1], 2),
                    "width": round(width, 2),
                    "net": net,
                    "layer": layer,
                }
            )

        # 只在调用方显式给出 drill_vias/apply_vias 时落过孔，绝不把途经器件点当成钻孔
        vias = []
        params = _field(plan, "params", {}) or {}
        if isinstance(params, dict):
            raw_vias = params.get("drill_vias", params.get("apply_vias"))
            if isinstance(raw_vias, list):
                vias = raw_vias

        # 落铜前记录画布已有铜走线与过孔的 primitiveId 集合。
        # 原因：EasyEDA 会把共线/相接走线合并成带新 ID 的图元，仅记 create 返回的 ID 会漏掉合并产生的新段。
        snap_ids_code = (
            "const ls = (await eda.pcb_PrimitiveLine.getAll()) || [];\n"
            "const t = ls.filter(l => [1,2,15,16,17,18,19,20,21,22,23,24].includes(l.getState_Layer())).map(l => l.getState_PrimitiveId());\n"
            "const vs = (await eda.pcb_PrimitiveVia.getAll()) || [];\n"
            "return {tracks: t, vias: vs.map(v => v.getState_PrimitiveId())};"
        )
        try:
            pre = self.cli.invoke(sid, snap_ids_code, timeout_ms=30000)
            self._pre_apply_track_ids = set(pre.get("tracks") or []) if isinstance(pre, dict) else set()
            self._pre_apply_via_ids = set(pre.get("vias") or []) if isinstance(pre, dict) else set()
        except Exception:
            self._pre_apply_track_ids = None
            self._pre_apply_via_ids = None
        self._last_apply_tracked = True

        args = {
            "net": net,
            "layer": layer,
            "width": round(width, 2),
            "tracks": tracks,
            "vias": vias,
            "save": bool(save),
        }
        res = self.cli.invoke(sid, APPLY_COPPER_JS, args=args, timeout_ms=90000)
        # 记录本次落铜创建的图元 ID，供 undo() 做精确幂等回滚。
        # 实测发现 4.1.148 headless 下通过 API create 的走线不可靠地进入 undoLastCommandGroup 栈。
        if isinstance(res, dict):
            self._last_applied_tracks = list(res.get("createdTrackIds") or [])
            self._last_applied_vias = list(res.get("createdViaIds") or [])
        return res

    def undo(self):
        """撤销最近一次 apply_plan 的落铜。

        默认按上次 apply_plan 返回的 primitiveId 精确删除（只删 TraceCoach 自己创建的图元，
        绝不误删用户手画的线，且重复调用幂等）。没有可回滚记录或精确删除未生效时才退回官方
        undoLastCommandGroup。
        """
        sid = self._require_session()
        track_ids = list(getattr(self, "_last_applied_tracks", None) or [])
        via_ids = list(getattr(self, "_last_applied_vias", None) or [])
        if getattr(self, "_last_apply_tracked", False):
            track_ids = list(getattr(self, "_last_applied_tracks", None) or [])
            pre_t = getattr(self, "_pre_apply_track_ids", None)
            pre_v = getattr(self, "_pre_apply_via_ids", None)
            import time as _time

            list_ids_code = (
                "const ls = (await eda.pcb_PrimitiveLine.getAll()) || [];\n"
                "const t = ls.filter(l => [1,2,15,16,17,18,19,20,21,22,23,24].includes(l.getState_Layer())).map(l => l.getState_PrimitiveId());\n"
                "const vs = (await eda.pcb_PrimitiveVia.getAll()) || [];\n"
                "return {tracks: t, vias: vs.map(v => v.getState_PrimitiveId())};"
            )
            del_code = (
                "const a = __CLI__.args || {};\n"
                "try { if ((a.t||[]).length) await eda.pcb_PrimitiveLine.delete(a.t); } catch(e) {}\n"
                "try { if ((a.v||[]).length) await eda.pcb_PrimitiveVia.delete(a.v); } catch(e) {}\n"
                "return true;"
            )

            removed_total = 0
            gone = False
            for _ in range(14):
                cur = self.cli.invoke(sid, list_ids_code, timeout_ms=15000)
                cur_t = set((cur or {}).get("tracks") or []) if isinstance(cur, dict) else set()
                cur_v = set((cur or {}).get("vias") or []) if isinstance(cur, dict) else set()
                extra_t = (cur_t - pre_t) if pre_t is not None else set(track_ids)
                extra_v = (cur_v - pre_v) if pre_v is not None else set(via_ids)
                # 只传当前确认存在的 ID（实测混入不存在 ID 会导致整批 delete 静默失败！）
                del_t = list(extra_t)
                del_v = list(extra_v)
                if not del_t and not del_v:
                    gone = True
                    break
                self.cli.invoke(sid, del_code, args={"t": del_t, "v": del_v}, timeout_ms=30000)
                removed_total += len(del_t) + len(del_v)
                _time.sleep(0.4)

            if gone:
                self._last_applied_tracks = []
                self._last_applied_vias = []
                self._last_apply_tracked = False
                return {
                    "undone": True,
                    "method": "id-set-diff",
                    "removedCount": removed_total,
                }
        res = self.cli.invoke(sid, UNDO_JS, args={}, timeout_ms=60000)
        if isinstance(res, dict):
            res.setdefault("method", "command-group-fallback")
        return res

    def capture_png(self, out_path, clear_selection=True, region=None):
        sid = self._require_session()
        reg = _norm_region_arg(region)
        args: dict[str, Any] = {
            "clearSelection": bool(clear_selection),
            "region": reg,
            "zoomToBoard": False,
        }
        res = self.cli.invoke(sid, CAPTURE_PNG_JS, args=args, timeout_ms=90000)
        b64 = res.get("base64") if isinstance(res, dict) else None
        if not b64:
            raise EdaOperationError("截图结果缺少 base64 数据", code="EMPTY_SCREENSHOT")
        try:
            raw = base64.b64decode(b64)
        except Exception as exc:
            raise EdaOperationError(f"截图 base64 解码失败: {exc}", code="BAD_SCREENSHOT") from exc

        target = str(out_path)
        parent = os.path.dirname(os.path.abspath(target))
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(target, "wb") as f:
            f.write(raw)
        size = os.path.getsize(target)
        assert size > 1000, f"截图文件大小不足 1000 字节: {size} ({target})"
        return target

    def start_event_push(self, port, token):
        sid = self._require_session()
        res = self.cli.invoke(
            sid,
            REGISTER_EVENTS_JS,
            args={"port": int(port), "token": str(token or "")},
            timeout_ms=60000,
        )
        if not (isinstance(res, dict) and res.get("ok") and int(res.get("count") or 0) > 0):
            self._events_registered = False
            raise RuntimeError(f"画布事件监听器注册未成功：{res}")
        self._events_registered = True
        return res

    def stop_event_push(self):
        if not self.session_id:
            self._events_registered = False
            return {"ok": True, "removed": 0}
        res = self.cli.invoke(self.session_id, REMOVE_EVENTS_JS, args={}, timeout_ms=60000)
        self._events_registered = False
        return res

    def close(self):
        sid = self.session_id
        if not sid:
            return True
        try:
            self.stop_event_push()
        except Exception:
            pass
        try:
            self.clear_overlay()
        except Exception:
            pass
        ok = False
        try:
            fast = getattr(self.cli, "close_created_session_fast", None)
            if callable(fast):
                ok = bool(fast(sid, destroy=True))
            else:
                ok = bool(self.cli.close_session(sid, destroy=True, force=False))
        except Exception:
            ok = False
        self.session_id = None
        self._events_registered = False
        return ok

    def __enter__(self) -> "EdaSession":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()
        return False


__all__ = [
    "EdaSession",
    "board_from_snapshot_dict",
    "target_from_selection_dict",
]
