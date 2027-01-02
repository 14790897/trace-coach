"""把 GuidancePlan / InspectReport 转成嘉立创画布叠加图元（纯 Python，不依赖 EDA）。

约定输出结构（供 DRAW_OVERLAY_JS 消费）：
{
  "polylines": [{"points": [[x, y], ...], "width": 22, "layer": 3}, ...],
  "strings":   [{"x": .., "y": .., "text": .., "fontSize": 42, "lineWidth": 7, "rotation": 0, "layer": 3}],
}
所有坐标做有限性清洗并保留 2 位小数；字符串总数不超过 30。
"""
from __future__ import annotations

import math
import unicodedata
from typing import Any, Optional

from tracecoach.model import GuidancePlan, InspectReport

DEFAULT_FONT_SIZE = 42.0
DEFAULT_LINE_WIDTH = 7.0
MAX_STRINGS = 30

_CIRCLED_MAP = {chr(0x2460 + i): f"{i + 1} " for i in range(20)}
_TEXT_REPLACEMENTS = {
    "≥": ">=",
    "≤": "<=",
    "✓": "OK",
    "✔": "OK",
    "✗": "X",
    "✘": "X",
    "×": "x",
}


def _field(obj: Any, name: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _clean_num(v: Any, default: Optional[float] = None) -> Optional[float]:
    if isinstance(v, bool) or v is None:
        return default
    try:
        f = float(v)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(f):
        return default
    return f


def _clean_pt(p: Any) -> Optional[tuple[float, float]]:
    if isinstance(p, dict):
        x = _clean_num(p.get("x"))
        y = _clean_num(p.get("y"))
    elif isinstance(p, (list, tuple)) and len(p) >= 2:
        x = _clean_num(p[0])
        y = _clean_num(p[1])
    else:
        return None
    if x is None or y is None:
        return None
    return (round(x, 2), round(y, 2))


def _clean_points(seq: Any) -> list[tuple[float, float]]:
    if not isinstance(seq, (list, tuple)):
        return []
    pts: list[tuple[float, float]] = []
    for item in seq:
        p = _clean_pt(item)
        if p is None:
            continue
        if pts and abs(pts[-1][0] - p[0]) < 1e-9 and abs(pts[-1][1] - p[1]) < 1e-9:
            continue
        pts.append(p)
    return pts


def _clean_label_text(text: Any, max_len: int) -> str:
    s = "" if text is None else str(text)
    for k, v in _CIRCLED_MAP.items():
        s = s.replace(k, v)
    for k, v in _TEXT_REPLACEMENTS.items():
        s = s.replace(k, v)
    s = "".join(ch for ch in s if not unicodedata.category(ch).startswith("C"))
    s = " ".join(s.split()).strip()
    if max_len > 0 and len(s) > max_len:
        s = s[:max_len].rstrip()
    return s


def _poly(pts: list[tuple[float, float]], width: float, layer: int) -> dict[str, Any]:
    clean = _clean_points(pts)
    return {
        "points": [[round(x, 2), round(y, 2)] for x, y in clean],
        "width": round(float(width), 2),
        "layer": int(layer),
    }


def _circle_poly(cx: float, cy: float, radius: float, width: float, layer: int, segments: int = 24) -> dict[str, Any]:
    pts: list[tuple[float, float]] = []
    for i in range(segments):
        a = 2.0 * math.pi * i / segments
        pts.append((cx + radius * math.cos(a), cy + radius * math.sin(a)))
    pts.append(pts[0])
    return _poly(pts, width, layer)


def _string(x: float, y: float, text: str, layer: int, font_size: float = DEFAULT_FONT_SIZE, line_width: float = DEFAULT_LINE_WIDTH) -> dict[str, Any]:
    return {
        "x": round(float(x), 2),
        "y": round(float(y), 2),
        "text": str(text),
        "fontSize": round(float(font_size), 2),
        "lineWidth": round(float(line_width), 2),
        "rotation": 0.0,
        "layer": int(layer),
    }


def _polyline_length(pts: list[tuple[float, float]]) -> float:
    return sum(math.hypot(pts[i + 1][0] - pts[i][0], pts[i + 1][1] - pts[i][1]) for i in range(len(pts) - 1))


def _point_and_normal_at_fraction(pts: list[tuple[float, float]], frac: float) -> tuple[tuple[float, float], tuple[float, float]]:
    """返回折线上按比例 frac（0~1）处的点与单位左法线。"""
    total = _polyline_length(pts)
    if total <= 1e-9:
        return pts[0], (0.0, 1.0)
    target = total * max(0.0, min(1.0, frac))
    acc = 0.0
    for i in range(len(pts) - 1):
        x1, y1 = pts[i]
        x2, y2 = pts[i + 1]
        seg = math.hypot(x2 - x1, y2 - y1)
        if seg <= 1e-9:
            continue
        if acc + seg >= target or i == len(pts) - 2:
            t = max(0.0, min(1.0, (target - acc) / seg))
            ux, uy = (x2 - x1) / seg, (y2 - y1) / seg
            return (x1 + t * (x2 - x1), y1 + t * (y2 - y1)), (-uy, ux)
        acc += seg
    return pts[-1], (0.0, 1.0)


def _resolve_main_polyline(plan: Any) -> list[tuple[float, float]]:
    pts = _clean_points(_field(plan, "polyline", []))
    if len(pts) >= 2:
        return pts
    target = _field(plan, "target", None)
    t_start = _clean_pt(_field(target, "start", None))
    t_end = _clean_pt(_field(target, "end", None))
    way = _clean_points(_field(plan, "waypoints", []))
    cand: list[tuple[float, float]] = []
    if t_start:
        cand.append(t_start)
    cand.extend(way)
    if t_end:
        cand.append(t_end)
    pts2 = _clean_points(cand)
    return pts2 if len(pts2) >= 2 else []


def _resolve_via_points(plan: Any) -> list[tuple[float, float]]:
    pts = _clean_points(_field(plan, "waypoints", []))
    params = _field(plan, "params", {}) or {}
    if isinstance(params, dict):
        extra = _clean_points(params.get("via_points"))
        for p in extra:
            if not any(math.hypot(p[0] - q[0], p[1] - q[1]) < 5.0 for p in pts):
                pts.append(p)
    if not pts:
        for tp in _field(plan, "target_pads", []) or []:
            if str(_field(tp, "kind", "") or "") == "decoupling":
                p = _clean_pt(tp)
                if p is not None and not any(math.hypot(p[0] - q[0], p[1] - q[1]) < 5.0 for q in pts):
                    pts.append(p)
    return pts


def _seg_hits_rect(x1: float, y1: float, x2: float, y2: float, rect: tuple[float, float, float, float]) -> bool:
    """Liang-Barsky：线段是否与矩形内部相交。"""
    rx1, ry1, rx2, ry2 = rect
    dx, dy = x2 - x1, y2 - y1
    p = (-dx, dx, -dy, dy)
    q = (x1 - rx1, rx2 - x1, y1 - ry1, ry2 - y1)
    u1, u2 = 0.0, 1.0
    for pi, qi in zip(p, q):
        if abs(pi) < 1e-12:
            if qi < 0:
                return False
        else:
            t = qi / pi
            if pi < 0:
                if t > u2:
                    return False
                if t > u1:
                    u1 = t
            else:
                if t < u1:
                    return False
                if t < u2:
                    u2 = t
    return u1 <= u2


def _seg_rect_min_clear(seg_pts: list[tuple[float, float]], box: tuple[float, float, float, float], pad_mil: float) -> bool:
    """判断线段列表是否与给定外扩 pad_mil 的矩形相交。"""
    bx1, by1, bx2, by2 = box[0] - pad_mil, box[1] - pad_mil, box[2] + pad_mil, box[3] + pad_mil
    for i in range(len(seg_pts) - 1):
        if _seg_hits_rect(seg_pts[i][0], seg_pts[i][1], seg_pts[i + 1][0], seg_pts[i + 1][1], (bx1, by1, bx2, by2)):
            return True
    return False


def _finalize(polylines: list[dict[str, Any]], strings: list[dict[str, Any]], overlay_layer: int) -> dict[str, Any]:
    out_polys: list[dict[str, Any]] = []
    for p in polylines:
        pts = _clean_points(p.get("points"))
        if len(pts) < 2:
            continue
        w = _clean_num(p.get("width"), 20.0)
        if w is None or w <= 0:
            w = 20.0
        layer_v = p.get("layer", overlay_layer)
        try:
            layer_i = int(layer_v)
        except (TypeError, ValueError):
            layer_i = overlay_layer
        out_polys.append(
            {
                "points": [[round(x, 2), round(y, 2)] for x, y in pts],
                "width": round(w, 2),
                "layer": layer_i,
            }
        )

    out_strs: list[dict[str, Any]] = []
    placed_boxes: list[tuple[float, float, float, float]] = []
    seen: set[tuple[float, float, str]] = set()
    for s in strings:
        pt = _clean_pt((s.get("x"), s.get("y")))
        text = str(s.get("text") or "")
        if pt is None or not text:
            continue
        key = (pt[0], pt[1], text)
        if key in seen:
            continue
        seen.add(key)
        fs = _clean_num(s.get("fontSize"), DEFAULT_FONT_SIZE) or DEFAULT_FONT_SIZE
        lw = _clean_num(s.get("lineWidth"), DEFAULT_LINE_WIDTH) or DEFAULT_LINE_WIDTH
        rot = _clean_num(s.get("rotation"), 0.0) or 0.0
        try:
            layer_i = int(s.get("layer", overlay_layer))
        except (TypeError, ValueError):
            layer_i = overlay_layer

        # 估算左下对齐文本包围盒，同时对「已放置标签」和「叠加折线（走廊/圆环/箭头/修正线）」做避让
        est_w = sum(fs if ord(ch) > 127 else fs * 0.56 for ch in text)
        x0, y0 = pt
        w_box, h_box = est_w + 14.0, fs * 1.35 + 12.0
        poly_point_lists = [p.get("points") or [] for p in out_polys]
        for _ in range(16):
            box = (x0, y0, x0 + w_box, y0 + h_box)
            y_next = None
            for b in placed_boxes:
                if box[0] < b[2] + 14 and box[2] + 14 > b[0] and box[1] < b[3] + 12 and box[3] + 12 > b[1]:
                    cand_y = b[3] + 24.0
                    y_next = cand_y if y_next is None else max(y_next, cand_y)
            for pl_pts in poly_point_lists:
                if len(pl_pts) >= 2 and _seg_rect_min_clear(pl_pts, box, pad_mil=fs * 0.45 + 6.0):
                    # 推到线段所在盒子上方之上（把折线的最大 y 作为参考减少迭代）
                    max_py = max(p[1] for p in pl_pts)
                    min_py = min(p[1] for p in pl_pts)
                    cand_y = max(min(max_py, y0 + fs * 2.2) + 20.0, y0 + fs * 1.4)
                    # 若当前盒底低于线段顶且盒顶高于线段底，抬到线段顶上方
                    if y0 < max_py and y0 + h_box > min_py:
                        cand_y = max_py + 24.0
                    y_next = cand_y if y_next is None else max(y_next, cand_y)
            if y_next is None:
                break
            y0 = y_next
        placed_boxes.append((x0, y0, x0 + w_box, y0 + h_box))
        out_strs.append(
            {
                "x": round(x0, 2),
                "y": round(y0, 2),
                "text": text,
                "fontSize": round(fs, 2),
                "lineWidth": round(lw, 2),
                "rotation": round(rot, 2),
                "layer": layer_i,
            }
        )
        if len(out_strs) >= MAX_STRINGS:
            break

    return {"polylines": out_polys, "strings": out_strs}


def plan_to_overlay_shapes(plan: GuidancePlan, overlay_layer: int = 3) -> dict[str, Any]:
    """把布线指导方案转换为画布叠加折线与文字。

    - 主走廊 width=22 + 末端箭头 + 起点/终点 24 边形圆环；
    - via 点（plan.waypoints 等途经器件点）画圆环；
    - 每个步骤在 from_xy->to_xy 中点沿单位法线偏移 35mil 放短标题（≤20 字）；
    - 线宽标签如 W>=20mil；avoid_zones 闭合框与短标签（≤14 字）；secondary_paths width=14。
    """
    try:
        layer = int(overlay_layer)
    except (TypeError, ValueError):
        layer = 3

    polylines: list[dict[str, Any]] = []
    strings: list[dict[str, Any]] = []

    main_pts = _resolve_main_polyline(plan)
    if len(main_pts) >= 2:
        polylines.append(_poly(main_pts, 14.0, layer))

        # 末端箭头：取最后一个非零长度方向
        tip = main_pts[-1]
        ux, uy = 1.0, 0.0
        for i in range(len(main_pts) - 2, -1, -1):
            dx = tip[0] - main_pts[i][0]
            dy = tip[1] - main_pts[i][1]
            d = math.hypot(dx, dy)
            if d > 1e-6:
                ux, uy = dx / d, dy / d
                break
        total_len = _polyline_length(main_pts)
        a_len = min(80.0, max(35.0, total_len * 0.2)) if total_len > 1e-6 else 50.0
        half_w = a_len * 0.55
        bcx, bcy = tip[0] - ux * a_len, tip[1] - uy * a_len
        nx, ny = -uy, ux
        w1 = (bcx + nx * half_w, bcy + ny * half_w)
        w2 = (bcx - nx * half_w, bcy - ny * half_w)
        polylines.append(_poly([w1, tip, w2], 18.0, layer))

        # 起终点 24 边形圆环
        polylines.append(_circle_poly(main_pts[0][0], main_pts[0][1], 28.0, 10.0, layer))
        polylines.append(_circle_poly(tip[0], tip[1], 28.0, 10.0, layer))

        # 线宽标签（放在主走廊 15% 处法线反向 60mil，避开步骤标题）
        w_rec = _clean_num(_field(plan, "recommended_width_mil"), 0.0) or 0.0
        w_min = _clean_num(_field(plan, "min_width_mil"), 10.0) or 10.0
        w_val = w_rec if w_rec > 0 else w_min
        w_text = f"W>={w_val:g}mil"
        w_pos, w_norm = _point_and_normal_at_fraction(main_pts, 0.15)
        strings.append(_string(w_pos[0] - w_norm[0] * 60.0, w_pos[1] - w_norm[1] * 60.0, w_text, layer))

    # via 点圆环（途经器件焊盘点）
    for vx, vy in _resolve_via_points(plan):
        polylines.append(_circle_poly(vx, vy, 18.0, 10.0, layer))

    # 步骤短标题：中点法线偏移 35mil，≤20 字
    steps = _field(plan, "steps", []) or []
    if isinstance(steps, (list, tuple)):
        for idx, step in enumerate(steps):
            a = _clean_pt(_field(step, "from_xy", None))
            b = _clean_pt(_field(step, "to_xy", None))
            if not (a and b and math.hypot(b[0] - a[0], b[1] - a[1]) >= 1.0):
                if len(main_pts) >= 2:
                    seg_idx = min(idx, len(main_pts) - 2)
                    a, b = main_pts[seg_idx], main_pts[seg_idx + 1]
                else:
                    continue
            dx, dy = b[0] - a[0], b[1] - a[1]
            seg_len = math.hypot(dx, dy)
            if seg_len <= 1e-6:
                continue
            nx, ny = -dy / seg_len, dx / seg_len
            mx, my = (a[0] + b[0]) / 2.0, (a[1] + b[1]) / 2.0
            title = _clean_label_text(_field(step, "title", ""), 14) or f"{idx + 1}"
            # 沿整条主路径均匀分布步骤标签，并按序号交替法线距离，避免集中在同一中点重叠
            frac = (idx + 0.5) / max(len(steps), 1)
            sp, sn = _point_and_normal_at_fraction(main_pts, frac) if main_pts else ((mx, my), (nx, ny))
            dist_off = 68.0 if idx % 2 == 0 else -78.0
            strings.append(_string(sp[0] + sn[0] * dist_off, sp[1] + sn[1] * dist_off, title, layer))

    # 次选路径 width=14
    sec = _field(plan, "secondary_paths", []) or []
    if isinstance(sec, (list, tuple)):
        for path in sec:
            pts = _clean_points(path)
            if len(pts) >= 2:
                polylines.append(_poly(pts, 14.0, layer))

    # 禁走区闭合框与短标签（≤14 字）
    zones = _field(plan, "avoid_zones", []) or []
    if isinstance(zones, (list, tuple)):
        for z in zones:
            x1 = _clean_num(_field(z, "x1", None))
            y1 = _clean_num(_field(z, "y1", None))
            x2 = _clean_num(_field(z, "x2", None))
            y2 = _clean_num(_field(z, "y2", None))
            if None in (x1, y1, x2, y2):
                continue
            bx1, bx2 = min(x1, x2), max(x1, x2)
            by1, by2 = min(y1, y2), max(y1, y2)
            if bx2 - bx1 < 1.0 or by2 - by1 < 1.0:
                continue
            box_pts = [(bx1, by1), (bx2, by1), (bx2, by2), (bx1, by2), (bx1, by1)]
            polylines.append(_poly(box_pts, 12.0, layer))
            label = _clean_label_text(_field(z, "name", "") or _field(z, "reason", ""), 14) or "Avoid"
            strings.append(_string(bx1, by2 + 12.0, label, layer))

    return _finalize(polylines, strings, layer)


def inspect_to_overlay_shapes(report: InspectReport, overlay_layer: int = 3) -> dict[str, Any]:
    """把走线检查报告转换为画布叠加图元（OK/X 文字，不用特殊勾叉符号）。"""
    try:
        layer = int(overlay_layer)
    except (TypeError, ValueError):
        layer = 3

    polylines: list[dict[str, Any]] = []
    strings: list[dict[str, Any]] = []

    findings = _field(report, "findings", []) or []
    has_diff = isinstance(findings, (list, tuple)) and any(
        str(_field(f, "code", "") or "") in ("diff_length_mismatch", "diff_length_ok") for f in findings
    )
    if isinstance(findings, (list, tuple)):
        # 优先放置差分长度核对结论标签，避免在前面大量线宽/短路标签占满 30 条配额后被挤掉
        ordered_findings = (
            [f for f in findings if str(_field(f, "code", "") or "") in ("diff_length_mismatch", "diff_length_ok")]
            + [f for f in findings if str(_field(f, "code", "") or "") not in ("diff_length_mismatch", "diff_length_ok")]
        )
        for f in ordered_findings:
            raw_code_check = str(_field(f, "code", "") or "")
            # 差分结论已给出整体长度核对结果时，跳过逐段重复的 width_ok 圆环/文字，避免堆叠遮挡走线
            if has_diff and raw_code_check == "width_ok" and str(_field(f, "severity", "") or "").lower() == "ok":
                continue
            pos = _clean_pt(_field(f, "position", None)) or (0.0, 0.0)
            x, y = pos
            sev = str(_field(f, "severity", "") or "").strip().lower()

            measured = _clean_label_text(_field(f, "measured", ""), 18)
            raw_code = str(_field(f, "code", "") or "")
            code = _clean_label_text(raw_code, 18)
            d = _field(f, "details", None)
            d = d if isinstance(d, dict) else {}
            msg = _clean_label_text(_field(f, "message", ""), 18)
            base_label = measured or code or msg

            fix_pts = _clean_points(_field(f, "fix_polyline", []))
            if len(fix_pts) >= 2:
                polylines.append(_poly(fix_pts, 18.0, layer))

            if raw_code == "diff_length_mismatch":
                # 差分长度失配：不画覆盖铜皮的粗线（让画布真实红铜走线可见），只画小标记 + 层 3 文字标签
                lp = _clean_num(d.get("len_p_mil"), None)
                ln = _clean_num(d.get("len_n_mil"), None)
                sk = _clean_num(d.get("skew_mil"), None)
                tv = _clean_num(d.get("diff_skew_tol_mil"), 5.0) or 5.0
                p_pts = _clean_points(d.get("p_main_path") or [])
                n_pts = _clean_points(d.get("n_main_path") or [])
                r = 16.0
                polylines.append(_poly([(x - r, y - r), (x + r, y + r)], 8.0, layer))
                polylines.append(_poly([(x - r, y + r), (x + r, y - r)], 8.0, layer))
                all_pts = p_pts + n_pts
                lx = min(pt[0] for pt in all_pts) if all_pts else (x - 120.0)
                ly_base = min(pt[1] for pt in all_pts) if all_pts else y
                # 放在所有走线最低点下方（避开线框 24mil 避让边界），两行间距 105mil 防互推
                y_row1 = ly_base - 118.0
                y_row2 = y_row1 - 105.0
                if sk is not None:
                    strings.append(_string(lx, y_row1, f"Skew {sk:.1f}mil > {tv:g}mil", layer, font_size=40.0, line_width=6.0))
                if lp is not None and ln is not None:
                    strings.append(_string(lx, y_row2, f"P {lp:.1f} / N {ln:.1f}mil", layer, font_size=40.0, line_width=6.0))
                continue

            if raw_code == "diff_length_ok":
                sk = _clean_num(d.get("skew_mil"), None)
                p_pts = _clean_points(d.get("p_main_path") or [])
                n_pts = _clean_points(d.get("n_main_path") or [])
                all_pts = p_pts + n_pts
                lx = min(pt[0] for pt in all_pts) if all_pts else x
                ly_base = min(pt[1] for pt in all_pts) if all_pts else y
                ok_lbl = f"Diff OK  Skew {sk:.1f}mil <= {(_clean_num(d.get('diff_skew_tol_mil'), 5.0) or 5.0):g}mil" if sk is not None else "Diff OK"
                strings.append(_string(lx, ly_base - 118.0, ok_lbl, layer, font_size=40.0, line_width=6.0))
                continue

            if sev == "error":
                r = 20.0
                polylines.append(_poly([(x - r, y - r), (x + r, y + r)], 16.0, layer))
                polylines.append(_poly([(x - r, y + r), (x + r, y - r)], 16.0, layer))
                label = _clean_label_text(f"X {base_label}" if base_label else "X", 22)
                strings.append(_string(x + 28.0, y + 16.0, label, layer))
            elif sev in ("warning", "warn"):
                polylines.append(_circle_poly(x, y, 22.0, 10.0, layer))
                label = _clean_label_text(base_label, 22) or "WARN"
                strings.append(_string(x + 30.0, y + 12.0, label, layer))
            elif sev == "ok":
                polylines.append(_circle_poly(x, y, 20.0, 10.0, layer))
                strings.append(_string(x + 28.0, y + 12.0, "OK", layer))
            else:
                polylines.append(_circle_poly(x, y, 18.0, 8.0, layer))
                label = _clean_label_text(base_label, 22) or "INFO"
                strings.append(_string(x + 26.0, y + 12.0, label, layer))

    return _finalize(polylines, strings, layer)


__all__ = ["plan_to_overlay_shapes", "inspect_to_overlay_shapes"]
