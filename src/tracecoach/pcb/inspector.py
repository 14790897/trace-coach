"""手画走线检查器：短路风险、线宽载流、禁走区、去耦绕行、锐角与未完成进度检查。"""
from __future__ import annotations

import math
from dataclasses import dataclass

from tracecoach.model import BoardModel, InspectFinding, InspectReport, SelectedTarget, Track
from tracecoach.pcb.current import estimate_net_current_ma, trace_width_for_current
from tracecoach.pcb.diff_length import (
    DEFAULT_DIFF_SKEW_TOL_MIL,
    DEFAULT_ENDPOINT_TOL_MIL,
    evaluate_diff_pair,
)
from tracecoach.pcb.roles import classify_net
from tracecoach.pcb.router import plan_route, point_to_segment_dist, segment_intersects_rect


@dataclass
class _Seg:
    x1: float
    y1: float
    x2: float
    y2: float
    width: float
    net: str
    layer: int
    orig_index: int


def _to_float(v, default: float = 0.0) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _normalize_tracks(drawn_tracks) -> list[_Seg]:
    """兼容 Track 对象与 dict（startX/startY 或 x1/y1 键名）。"""
    out: list[_Seg] = []
    for idx, item in enumerate(list(drawn_tracks or [])):
        try:
            if isinstance(item, Track):
                seg = _Seg(item.x1, item.y1, item.x2, item.y2, float(item.width), item.net or "", int(item.layer), idx)
            elif isinstance(item, dict):
                x1 = _to_float(item["x1"] if "x1" in item else item.get("startX", item.get("startx", 0.0)))
                y1 = _to_float(item["y1"] if "y1" in item else item.get("startY", item.get("starty", 0.0)))
                x2 = _to_float(item["x2"] if "x2" in item else item.get("endX", item.get("endx", 0.0)))
                y2 = _to_float(item["y2"] if "y2" in item else item.get("endY", item.get("endy", 0.0)))
                w = _to_float(item.get("width", item.get("lineWidth", 10.0)), 10.0)
                layer = int(_to_float(item.get("layer", 1), 1))
                seg = _Seg(x1, y1, x2, y2, w, item.get("net", "") or "", layer, idx)
            else:
                continue
            out.append(seg)
        except Exception:
            continue
    return out


def _resolve_endpoints(board: BoardModel, target: SelectedTarget, net: str) -> tuple[tuple[float, float], tuple[float, float]]:
    start = (float(target.start[0]), float(target.start[1]))
    end = (float(target.end[0]), float(target.end[1]))
    if target.kind == "pad" and math.hypot(end[0], end[1]) < 1e-9:
        others = [
            p for p in board.pads
            if p.net == net and p.primitive_id != target.start_id and math.hypot(p.x - start[0], p.y - start[1]) > 1.0
        ]
        if others:
            best = min(others, key=lambda p: math.hypot(p.x - start[0], p.y - start[1]))
            end = (float(best.x), float(best.y))
    return start, end


class _UnionFind:
    def __init__(self, n: int):
        self.p = list(range(n))

    def find(self, x: int) -> int:
        while self.p[x] != x:
            self.p[x] = self.p[self.p[x]]
            x = self.p[x]
        return x

    def union(self, a: int, b: int) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.p[rb] = ra


def _connected_to_goal(segs: list[_Seg], start: tuple[float, float], goal: tuple[float, float], tol: float = 3.0) -> bool:
    """线段端点 3mil 容差并查，判断用户画的线是否已把 start→goal 连通。"""
    pts: list[tuple[float, float]] = [start, goal]
    for s in segs:
        pts.append((s.x1, s.y1))
        pts.append((s.x2, s.y2))
    uf = _UnionFind(len(pts))
    # 同一根线段的两个端点本身由铜皮连通
    for k in range(len(segs)):
        a = 2 + 2 * k
        uf.union(a, a + 1)
    # 不同节点（含 start/goal 与相邻段端点）间距在容差内也视为连通
    for i in range(len(pts)):
        xi, yi = pts[i]
        for j in range(i + 1, len(pts)):
            xj, yj = pts[j]
            if abs(xi - xj) > tol or abs(yi - yj) > tol:
                continue
            if math.hypot(xi - xj, yi - yj) <= tol:
                uf.union(i, j)
    return uf.find(0) == uf.find(1)


def _clip_interval_rect(x1, y1, x2, y2, rect) -> tuple[float, float] | None:
    """Liang-Barsky 返回线段落在矩形内的参数区间 [t0, t1]。"""
    minx, miny, maxx, maxy = min(rect[0], rect[2]), min(rect[1], rect[3]), max(rect[0], rect[2]), max(rect[1], rect[3])
    dx, dy = x2 - x1, y2 - y1
    t0, t1 = 0.0, 1.0
    for p, q in ((-dx, x1 - minx), (dx, maxx - x1), (-dy, y1 - miny), (dy, maxy - y1)):
        if abs(p) < 1e-12:
            if q < 0.0:
                return None
            continue
        r = q / p
        if p < 0.0:
            if r > t1:
                return None
            t0 = max(t0, r)
        else:
            if r < t0:
                return None
            t1 = min(t1, r)
    return (t0, t1) if t1 >= t0 else None


def _subtract_circle(intervals: list[tuple[float, float]], x1, y1, dx, dy, cx, cy, r) -> list[tuple[float, float]]:
    """从参数区间集合中扣除落在圆心 (cx,cy) 半径 r 内的部分。"""
    a = dx * dx + dy * dy
    if a < 1e-12:
        return intervals
    b = 2.0 * ((x1 - cx) * dx + (y1 - cy) * dy)
    c = (x1 - cx) ** 2 + (y1 - cy) ** 2 - r * r
    disc = b * b - 4.0 * a * c
    if disc <= 0.0:
        return intervals
    sq = math.sqrt(disc)
    c_lo, c_hi = (-b - sq) / (2.0 * a), (-b + sq) / (2.0 * a)
    out: list[tuple[float, float]] = []
    for lo, hi in intervals:
        if c_hi <= lo or c_lo >= hi:
            out.append((lo, hi))
            continue
        if c_lo > lo:
            out.append((lo, min(hi, c_lo)))
        if c_hi < hi:
            out.append((max(lo, c_hi), hi))
    return [(lo, hi) for lo, hi in out if hi - lo > 1e-5]


def _keepout_hit_beyond_endpoints(seg: _Seg, rect, start, goal, radius: float = 30.0):
    """线段侵入矩形且侵入部分不紧贴起终点 30mil 范围内时，返回侵入中点坐标。"""
    clipped = _clip_interval_rect(seg.x1, seg.y1, seg.x2, seg.y2, rect)
    if clipped is None:
        return None
    dx, dy = seg.x2 - seg.x1, seg.y2 - seg.y1
    intervals = [clipped]
    intervals = _subtract_circle(intervals, seg.x1, seg.y1, dx, dy, start[0], start[1], radius)
    intervals = _subtract_circle(intervals, seg.x1, seg.y1, dx, dy, goal[0], goal[1], radius)
    if not intervals:
        return None
    lo, hi = max(intervals, key=lambda ab: ab[1] - ab[0])
    tm = (lo + hi) / 2.0
    return (seg.x1 + dx * tm, seg.y1 + dy * tm)


def _angle_deg(v1x: float, v1y: float, v2x: float, v2y: float) -> float:
    n1 = math.hypot(v1x, v1y)
    n2 = math.hypot(v2x, v2y)
    if n1 < 1e-9 or n2 < 1e-9:
        return 180.0
    cos_a = max(-1.0, min(1.0, (v1x * v2x + v1y * v2y) / (n1 * n2)))
    return math.degrees(math.acos(cos_a))


def _find_decoupling_cap(board: BoardModel, net: str, target: SelectedTarget, topology, strategy_cap_refs: list[str]):
    refs = list(strategy_cap_refs or [])
    if not refs and topology is not None:
        refs = list((getattr(topology, "decoupling_caps_by_net", None) or {}).get(net, []) or [])
    for ref in refs:
        if not isinstance(ref, str):
            continue
        pads = [p for p in board.pads if p.refdes == ref and (p.net == net if net else True)]
        if not pads:
            continue
        # 排除已经在起点焊盘上的电容
        pads_not_start = [p for p in pads if p.primitive_id != target.start_id] or pads
        mx = (float(target.start[0]) + float(target.end[0])) / 2.0
        my = (float(target.start[1]) + float(target.end[1])) / 2.0
        best = min(pads_not_start, key=lambda p: math.hypot(p.x - mx, p.y - my))
        return ref, best
    return None, None


def inspect_tracks(
    board: BoardModel,
    target: SelectedTarget,
    drawn_tracks,
    topology=None,
    *,
    min_width_mil: float | None = None,
    current_ma: float | None = None,
    diff_skew_tol_mil: float | None = None,
    params: dict | None = None,
    peer_net: str | None = None,
    include_fanout: bool | None = None,
    include_diff_geometry: bool | None = None,
) -> InspectReport:
    """检查用户刚画的一段或多段走线，给出 pass / warn / fail 与修正参考折线。"""
    raw_list = list(drawn_tracks or [])
    segs_all = _normalize_tracks(raw_list)
    peer_clean = peer_net.strip() if isinstance(peer_net, str) else ""
    # 显式 peer_net 模式下允许调用方把伴生网络的增量铜线一并放入 drawn_tracks：伴生线段不当作目标网络短接/错线
    segs = [s for s in segs_all if not (peer_clean and s.net == peer_clean)]
    raw_count = len(segs)
    net = target.net or (target.nets[0] if target.nets else "")
    if not net and segs:
        net = segs[0].net
    role = classify_net(net, topology)

    # 延迟导入 guidance.rules，避免 pcb 包初始化与 guidance 包之间循环依赖
    from tracecoach.guidance.rules import derive_avoid_zones, local_strategy

    cur_ma = float(current_ma) if current_ma is not None else estimate_net_current_ma(net, role, topology)
    strategy = local_strategy(board, target, topology, current_ma=cur_ma, role=role)
    if min_width_mil is not None:
        min_w = float(min_width_mil)
    else:
        min_w = max(float(strategy.min_width_mil), trace_width_for_current(cur_ma), 2.0)

    start, goal = _resolve_endpoints(board, target, net)
    all_zones = derive_avoid_zones(board, topology, net=net)
    findings: list[InspectFinding] = []

    fix_line_w = max([min_w] + [s.width for s in segs])

    # 1. 短路风险 & 2. 线宽 & 3. 禁走区（逐段）
    for s in segs:
        seg_net = net or s.net
        seg_len = math.hypot(s.x2 - s.x1, s.y2 - s.y1)
        mid = ((s.x1 + s.x2) / 2.0, (s.y1 + s.y2) / 2.0)

        short_reported = False
        if s.net and net and s.net != net:
            findings.append(InspectFinding(
                code="short_risk",
                severity="error",
                message=f"该段走线网络为 {s.net}，与目标网络 {net} 不同，直接连接会造成短路！",
                segment_index=s.orig_index,
                position=mid,
                measured=f"网络 {s.net}",
                expected=f"网络 {net}",
            ))
            short_reported = True

        if not short_reported and seg_net:
            other_pads = [
                p for p in board.pads
                if p.net and p.net != seg_net and (p.layer == s.layer or p.hole_diameter > 0 or p.layer not in (1, 2))
            ]
            n_samples = max(1, int(math.ceil(seg_len / 5.0)))
            for k in range(n_samples + 1):
                if short_reported:
                    break
                t = k / n_samples
                px = s.x1 + (s.x2 - s.x1) * t
                py = s.y1 + (s.y2 - s.y1) * t
                for p in other_pads:
                    reach = max(p.width, p.height) / 2.0 + s.width / 2.0
                    d = math.hypot(px - p.x, py - p.y)
                    if d <= reach:
                        findings.append(InspectFinding(
                            code="short_risk",
                            severity="error",
                            message=f"走线距异网焊盘 {p.refdes}.{p.number}（网络 {p.net}）中心仅 {d:.1f}mil，铜皮重叠短路风险！",
                            segment_index=s.orig_index,
                            position=(round(px, 2), round(py, 2)),
                            measured=f"间距约 {d:.1f}mil",
                            expected=f"避开 {p.net} 焊盘（>{reach:.1f}mil）",
                        ))
                        short_reported = True
                        break

        # 线宽检查
        if s.width < min_w - 1e-6:
            findings.append(InspectFinding(
                code="thin_track",
                severity="error",
                message=f"线宽 {s.width:g}mil 小于 {role} 所需最小线宽 {min_w:g}mil，载流/压降不达标。",
                segment_index=s.orig_index,
                position=mid,
                measured=f"{s.width:g}mil",
                expected=f"{min_w:g}mil",
            ))
        else:
            findings.append(InspectFinding(
                code="width_ok",
                severity="ok",
                message=f"线宽 {s.width:g}mil 满足最小线宽 {min_w:g}mil 要求。",
                segment_index=s.orig_index,
                position=mid,
                measured=f"{s.width:g}mil",
                expected=f"{min_w:g}mil",
            ))

        # 禁走区检查
        reported_zones: set[tuple] = set()
        for z in all_zones:
            rect = z.box
            hit = _keepout_hit_beyond_endpoints(s, rect, start, goal, 30.0)
            if hit is None:
                continue
            zkey = (round(rect[0], 2), round(rect[1], 2), round(rect[2], 2), round(rect[3], 2))
            if zkey in reported_zones:
                continue
            reported_zones.add(zkey)
            sev = "error" if z.source == "buck_sw" else "warning"
            route_res = plan_route(
                board, (s.x1, s.y1), (s.x2, s.y2),
                net=s.net or net, line_width=fix_line_w, avoid_zones=all_zones, clearance=8.0,
            )
            findings.append(InspectFinding(
                code="enters_keepout",
                severity=sev,
                message=f"走线进入禁走区「{z.name}」（{z.reason or z.source or '禁止布线区域'}），请沿修正路径绕行。",
                segment_index=s.orig_index,
                position=(round(hit[0], 2), round(hit[1], 2)),
                measured=f"侵入 {z.name}",
                expected="禁走区外绕行",
                fix_polyline=list(route_res["points"]),
            ))

    # 4. 去耦电容顺序 / 进度检查
    connected = _connected_to_goal(segs, start, goal, 3.0) if segs else False

    # 4b. 差分对 P/N 已布铜长度失配核对（仅当目标属于 topology.diff_pairs 或焊盘引脚可配对时触发）
    raw_tol = diff_skew_tol_mil
    if raw_tol is None and isinstance(params, dict):
        raw_tol = params.get("diff_skew_tol_mil")
    skew_tol = _to_float(raw_tol, DEFAULT_DIFF_SKEW_TOL_MIL)
    if skew_tol <= 0:
        skew_tol = DEFAULT_DIFF_SKEW_TOL_MIL
    diff_ev = evaluate_diff_pair(
        board, net, topology,
        drawn_tracks=raw_list, target=target,
        diff_skew_tol_mil=skew_tol, tolerance_mil=DEFAULT_ENDPOINT_TOL_MIL,
        peer_net=peer_net,
    ) if net else None
    diff_covers_progress = False
    if diff_ev is not None:
        findings.append(diff_ev.to_finding())
        # 差分核对已基于板级铜线给出明确连通进度/等长结论时，不再重复追加通用「尚未连通」提示
        diff_covers_progress = True

    cap_ref, cap_pad = (None, None)
    if role == "power":
        cap_ref, cap_pad = _find_decoupling_cap(board, net, target, topology, strategy.via_refdes)

    if role == "power" and cap_pad is not None:
        touch_thresh = max(cap_pad.width, cap_pad.height) / 2.0 + 5.0
        touched = any(
            point_to_segment_dist(cap_pad.x, cap_pad.y, s.x1, s.y1, s.x2, s.y2) <= touch_thresh
            for s in segs
        )
        if connected and not touched:
            route_res = plan_route(
                board, start, goal,
                net=net, line_width=fix_line_w, waypoints=[(cap_pad.x, cap_pad.y)],
                avoid_zones=all_zones, clearance=8.0,
            )
            findings.append(InspectFinding(
                code="bypasses_decoupling",
                severity="warning",
                message=f"走线已连通起点与终点，但绕过了去耦电容 {cap_ref}！应先经过 {cap_ref} 电源焊盘再进芯片电源脚。",
                segment_index=segs[0].orig_index if segs else -1,
                position=(float(cap_pad.x), float(cap_pad.y)),
                measured=f"未经过 {cap_ref} 焊盘",
                expected=f"途经 {cap_ref}（容差 {touch_thresh:.1f}mil 内）",
                fix_polyline=list(route_res["points"]),
            ))
        elif not connected:
            findings.append(InspectFinding(
                code="in_progress",
                severity="info",
                message=f"已连接部分走线，但尚未从起点连通到终点（且需经过 {cap_ref} 去耦电容），继续沿推荐路径画。",
                segment_index=-1,
                position=start,
            ))
    elif segs and not connected and not diff_covers_progress:
        findings.append(InspectFinding(
            code="in_progress",
            severity="info",
            message="走线尚未连通所选起点与终点（画线进行中），继续保持线宽与间距画完剩余段。",
            segment_index=-1,
            position=start,
        ))

    # 5. 锐角检查（相连两段在公共顶点处的夹角 < 40°）
    checked_pairs: set[tuple[int, int]] = set()
    tol_pt = 3.0
    for i in range(len(segs)):
        si = segs[i]
        for j in range(i + 1, len(segs)):
            sj = segs[j]
            if (i, j) in checked_pairs:
                continue
            endpoints_i = [((si.x1, si.y1), (si.x2, si.y2)), ((si.x2, si.y2), (si.x1, si.y1))]
            endpoints_j = [((sj.x1, sj.y1), (sj.x2, sj.y2)), ((sj.x2, sj.y2), (sj.x1, sj.y1))]
            found_vertex = False
            for pi, oi in endpoints_i:
                for pj, oj in endpoints_j:
                    if math.hypot(pi[0] - pj[0], pi[1] - pj[1]) > tol_pt:
                        continue
                    vx = (oi[0] - pi[0], oi[1] - pi[1])
                    wx = (oj[0] - pj[0], oj[1] - pj[1])
                    ang = _angle_deg(vx[0], vx[1], wx[0], wx[1])
                    checked_pairs.add((i, j))
                    found_vertex = True
                    if ang < 40.0 - 1e-6:
                        findings.append(InspectFinding(
                            code="acute_angle",
                            severity="warning",
                            message=f"相连两段走线夹角约 {ang:.1f}°（<40°），形成锐角酸蚀陷阱/信号反射隐患，建议改为 ≥45° 斜角或圆弧。",
                            segment_index=sj.orig_index,
                            position=(round(pi[0], 2), round(pi[1], 2)),
                            measured=f"{ang:.1f}°",
                            expected="≥40°（建议 45° 或 90°）",
                            fix_polyline=[tuple(oi), (round((oi[0] + oj[0]) / 2.0, 2), round((oi[1] + oj[1]) / 2.0, 2)), tuple(oj)],
                        ))
                    break
                if found_vertex:
                    break

    # 5b. 可选：目标焊盘扇出/差分对称扇出检查（默认关闭，绝不改变未开启时的既有输出）
    do_fanout = bool((params or {}).get("include_fanout", False)) if include_fanout is None else bool(include_fanout)
    if do_fanout:
        from tracecoach.pcb.fanout import analyze_fanout
        fanout_rep = analyze_fanout(board, topology, target=target, params=params)
        for ff in fanout_rep.findings:
            findings.append(ff)

    # 5c. 可选：差分间距/换层/伴地对称检查（默认关闭；非差分目标自动跳过）
    do_diff_geo = bool((params or {}).get("include_diff_geometry", False)) if include_diff_geometry is None else bool(include_diff_geometry)
    if do_diff_geo:
        from tracecoach.pcb.diff_symmetry import inspect_diff_geometry
        dg = inspect_diff_geometry(board, target=target, topology=topology, params=params, drawn_tracks=raw_list)
        if dg.applicable:
            existing_codes = {f.code for f in findings}
            for gf in dg.findings:
                if gf.code == "in_progress" and "in_progress" in existing_codes:
                    continue
                findings.append(gf)

    # 汇总状态
    has_error = any(f.severity == "error" for f in findings)
    has_warn = any(f.severity == "warning" for f in findings)
    if has_error:
        status = "fail"
    elif has_warn:
        status = "warn"
    else:
        status = "pass"
        if not findings:
            findings.append(InspectFinding(
                code="width_ok",
                severity="ok",
                message="未发现违规走线。",
                expected=f"{min_w:g}mil",
            ))

    n_err = sum(1 for f in findings if f.severity == "error")
    n_warn = sum(1 for f in findings if f.severity == "warning")
    if status == "pass":
        summary = f"检查通过：{raw_count} 段走线线宽、间距与禁走区均符合 {net or '目标'} 网络要求。"
        if diff_ev is not None and diff_ev.kind == "ok":
            summary += f" 差分等长达标：P {diff_ev.len_p_mil:.1f}mil / N {diff_ev.len_n_mil:.1f}mil，长度差 {diff_ev.skew_mil:.1f}mil ≤ {diff_ev.tol_mil:g}mil。"
    elif status == "warn":
        summary = f"检查发现 {n_warn} 处警告（无短路/线宽错误），请查看修正建议。"
    else:
        summary = f"检查发现 {n_err} 处错误、{n_warn} 处警告，请按提示立即纠偏。"

    return InspectReport(
        target_net=net,
        status=status,
        summary=summary,
        findings=findings,
        checked_track_count=raw_count,
        netlist_unchanged=True,
    )
