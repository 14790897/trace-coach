"""细间距器件焊盘扇出（fanout / escape）识别与扇出质量检查（纯标准库，离线/在线统一 BoardModel）。

能力边界（如实说明）：
- 只做扇出状态识别与质量检查，不自动生成扇出布线铜线。
- BoardModel 不含铺铜 polygon：GND 与电源轨常通过内层铺铜直连而不体现为 tracks，因此 GND/电源焊盘
  无铜线无过孔时仅记 ``power_plane_only``（info），绝不误报为未扇出 warning。
- BGA 盘中孔（via-in-pad）识别为正常过孔扇出；SMD 焊盘仅与同层 tracks 直接接触，PTH 焊盘可跨层接触。
"""
from __future__ import annotations

import heapq
import math
import re
from dataclasses import dataclass, field
from typing import Any, Optional

from tracecoach.model import BoardModel, InspectFinding, Pad, SelectedTarget, to_plain
from tracecoach.pcb.diff_length import find_diff_pair
from tracecoach.pcb.roles import classify_net

DEFAULT_PITCH_MAX_MIL = 32.0          # 0.8mm 及以下视为细间距（mil 单位）
DEFAULT_PITCH_MIN_PADS = 8            # 至少 8 脚的多脚封装才按密间距 IC 处理
DEFAULT_MAX_STUB_MIL = 80.0           # 信号焊盘扇出短截线参考上限
DEFAULT_MIN_NECK_WIDTH_MIL = 5.0      # 扇出细颈线宽下限（且需 < 0.4 倍焊盘短边）
DEFAULT_DIFF_STUB_TOL_MIL = 10.0      # 差分 P/N 扇出长度差容差
DEFAULT_SEARCH_RADIUS_MIL = 400.0     # 局部扇出图搜索半径

_FINE_PITCH_PKG_RE = re.compile(r"(BGA|QFP|QFN|DFN|WLCSP|LGA)", re.IGNORECASE)


@dataclass
class PadFanoutInfo:
    pad_id: str = ""
    refdes: str = ""
    number: str = ""
    pin_name: str = ""
    net: str = ""
    role: str = "signal"
    x: float = 0.0
    y: float = 0.0
    layer: int = 1
    pad_short_mil: float = 20.0
    status: str = "unfanned"   # ok | unfanned | power_plane_only | stub_long | neck_thin
    stub_length_mil: float = 0.0
    escape_reach_mil: float = 0.0
    min_track_width_mil: float = 0.0
    via_count: int = 0
    track_count: int = 0
    has_track: bool = False
    has_via: bool = False
    has_escape: bool = False

    def to_dict(self) -> dict[str, Any]:
        return to_plain(self)


@dataclass
class FanoutReport:
    scope: str = "all_fine_pitch"        # all_fine_pitch | refdes | target_pad
    refdes: str = ""
    target_net: str = ""
    devices: list[dict[str, Any]] = field(default_factory=list)
    pads: list[dict[str, Any]] = field(default_factory=list)
    findings: list[InspectFinding] = field(default_factory=list)
    summary: str = ""
    signal_pads: int = 0
    fanned_signal_pads: int = 0
    unfanned_signal_pads: int = 0
    fanout_rate_pct: float = 0.0
    is_fine_pitch_scope: bool = True
    params: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return to_plain(self)

    def to_inspect_report(self, target_net: str = "") -> Any:
        from tracecoach.model import InspectReport
        n_warn = sum(1 for f in self.findings if f.severity == "warning")
        n_err = sum(1 for f in self.findings if f.severity == "error")
        status = "fail" if n_err else ("warn" if n_warn else "pass")
        return InspectReport(
            target_net=target_net or self.target_net,
            status=status,
            summary=self.summary,
            findings=list(self.findings),
            checked_track_count=sum(int(p.get("track_count", 0)) for p in self.pads),
            netlist_unchanged=True,
        )


# ---------------------------------------------------------------------------
# 基础几何
# ---------------------------------------------------------------------------


def _dist(a: tuple[float, float], b: tuple[float, float]) -> float:
    return math.hypot(a[0] - b[0], a[1] - b[1])


def _orient(ax: float, ay: float, bx: float, by: float, cx: float, cy: float) -> float:
    return (bx - ax) * (cy - ay) - (by - ay) * (cx - ax)


def _seg_intersect(a1, a2, b1, b2) -> bool:
    o1 = _orient(a1[0], a1[1], a2[0], a2[1], b1[0], b1[1])
    o2 = _orient(a1[0], a1[1], a2[0], a2[1], b2[0], b2[1])
    o3 = _orient(b1[0], b1[1], b2[0], b2[1], a1[0], a1[1])
    o4 = _orient(b1[0], b1[1], b2[0], b2[1], a2[0], a2[1])
    return (o1 * o2 < 0) and (o3 * o4 < 0)


def _point_rect_dist(px: float, py: float, cx: float, cy: float, w: float, h: float) -> float:
    dx = max(abs(px - cx) - w / 2.0, 0.0)
    dy = max(abs(py - cy) - h / 2.0, 0.0)
    return math.hypot(dx, dy)


def _seg_rect_min_dist(x1: float, y1: float, x2: float, y2: float, cx: float, cy: float, w: float, h: float) -> float:
    """线段与矩形的精确最短距离（相交为 0，否则在端点或角点取得）。"""
    rx0, rx1 = cx - w / 2.0, cx + w / 2.0
    ry0, ry1 = cy - h / 2.0, cy + h / 2.0

    def inside(px: float, py: float) -> bool:
        return rx0 - 1e-6 <= px <= rx1 + 1e-6 and ry0 - 1e-6 <= py <= ry1 + 1e-6

    if inside(x1, y1) or inside(x2, y2):
        return 0.0
    corners = [(rx0, ry0), (rx1, ry0), (rx1, ry1), (rx0, ry1)]
    for i in range(4):
        if _seg_intersect((x1, y1), (x2, y2), corners[i], corners[(i + 1) % 4]):
            return 0.0

    def pt_seg(px: float, py: float) -> float:
        dx, dy = x2 - x1, y2 - y1
        l2 = dx * dx + dy * dy
        t = 0.0 if l2 <= 1e-12 else max(0.0, min(1.0, ((px - x1) * dx + (py - y1) * dy) / l2))
        return math.hypot(px - (x1 + t * dx), py - (y1 + t * dy))

    return min(
        min(pt_seg(c[0], c[1]) for c in corners),
        _point_rect_dist(x1, y1, cx, cy, w, h),
        _point_rect_dist(x2, y2, cx, cy, w, h),
    )


# ---------------------------------------------------------------------------
# 器件与单焊盘扇出分析
# ---------------------------------------------------------------------------


def component_pitch_mil(pads: list[Pad]) -> float:
    """同器件焊盘两两最小中心间距（排除坐标完全重合的重复焊盘）。"""
    best = float("inf")
    for i in range(len(pads)):
        for j in range(i + 1, len(pads)):
            d = math.hypot(pads[i].x - pads[j].x, pads[i].y - pads[j].y)
            if 1.0 < d < best:
                best = d
    return round(best, 2) if math.isfinite(best) else 0.0


def is_fine_pitch_device(refdes: str, comp: Any, comp_pads: list[Pad], pitch_max_mil: float = DEFAULT_PITCH_MAX_MIL) -> tuple[bool, float]:
    fp = str(getattr(comp, "footprint_name", "") or "") if comp is not None else ""
    pitch = component_pitch_mil(comp_pads) if len(comp_pads) >= 2 else 0.0
    fp_hit = bool(fp and _FINE_PITCH_PKG_RE.search(fp))
    pitch_hit = len(comp_pads) >= DEFAULT_PITCH_MIN_PADS and 0.0 < pitch <= pitch_max_mil
    return (fp_hit or pitch_hit), pitch


def analyze_pad_fanout(
    board: BoardModel,
    pad: Pad,
    topology=None,
    *,
    max_stub_mil: float = DEFAULT_MAX_STUB_MIL,
    min_neck_width_mil: float = DEFAULT_MIN_NECK_WIDTH_MIL,
    search_radius_mil: float = DEFAULT_SEARCH_RADIUS_MIL,
) -> PadFanoutInfo:
    role = classify_net(pad.net, topology)
    is_pg = role in ("gnd", "power")
    pw, ph = max(2.0, float(pad.width or 20.0)), max(2.0, float(pad.height or 20.0))
    info = PadFanoutInfo(
        pad_id=pad.primitive_id, refdes=pad.refdes, number=str(pad.number or ""), pin_name=pad.pin_name or "",
        net=pad.net or "", role=role, x=float(pad.x), y=float(pad.y), layer=int(pad.layer or 1),
        pad_short_mil=min(pw, ph),
    )
    if not pad.net:
        info.status = "power_plane_only" if is_pg else "unfanned"
        return info

    is_pth = float(pad.hole_diameter or 0.0) > 0.0
    via_limit_dist = max(pw, ph) / 2.0
    net_tracks = [t for t in (board.tracks or []) if (t.net or "") == pad.net]
    vias_all = [v for v in (board.vias or []) if (v.net or "") == pad.net]

    direct_vias = [
        v for v in vias_all
        if _point_rect_dist(float(v.x), float(v.y), pad.x, pad.y, pw, ph) <= float(v.diameter or 24.0) / 2.0 + 1.0
        or math.hypot(float(v.x) - pad.x, float(v.y) - pad.y) <= via_limit_dist + 2.0
    ]
    touching: list[Any] = []
    for t in net_tracks:
        if not is_pth and int(t.layer or 1) != int(pad.layer or 1):
            continue
        if _seg_rect_min_dist(float(t.x1), float(t.y1), float(t.x2), float(t.y2), pad.x, pad.y, pw, ph) <= float(t.width or 10.0) / 2.0 + 0.5:
            touching.append(t)

    info.track_count = len(touching)
    if touching:
        info.min_track_width_mil = round(min(float(t.width or 10.0) for t in touching), 2)

    local_tracks = [
        t for t in net_tracks
        if _dist(((float(t.x1) + float(t.x2)) / 2.0, (float(t.y1) + float(t.y2)) / 2.0), (pad.x, pad.y)) <= search_radius_mil
    ]

    # 分层节点图：(x, y, layer) 端点 2mil 容差合并；跨层只通过同网络过孔桥接
    nodes: list[tuple[float, float, int]] = []
    adj: dict[int, list[tuple[int, float]]] = {}

    def nidx(x: float, y: float, layer: int) -> int:
        for i, (nx, ny, nl) in enumerate(nodes):
            if nl == layer and math.hypot(nx - x, ny - y) <= 2.0:
                return i
        nodes.append((x, y, layer))
        adj[len(nodes) - 1] = []
        return len(nodes) - 1

    edge_set: set[tuple[int, int]] = set()

    def add_edge(a: int, b: int, w: float) -> None:
        key = (min(a, b), max(a, b))
        if a == b or key in edge_set:
            return
        edge_set.add(key)
        adj.setdefault(a, []).append((b, w))
        adj.setdefault(b, []).append((a, w))

    touch_ids = {id(t) for t in touching}
    for t in local_tracks:
        if id(t) in touch_ids:
            continue
        layer = int(t.layer or 1)
        a = nidx(float(t.x1), float(t.y1), layer)
        b = nidx(float(t.x2), float(t.y2), layer)
        add_edge(a, b, _dist((float(t.x1), float(t.y1)), (float(t.x2), float(t.y2))))

    # 1) 接触 track 按「焊盘中心在线段上的最近投影点」切分成两段并入图，避免起点短接铜线长度
    cut_nodes: list[int] = []
    for t in touching:
        layer = int(t.layer or 1)
        x1, y1, x2, y2 = float(t.x1), float(t.y1), float(t.x2), float(t.y2)
        dx, dy = x2 - x1, y2 - y1
        l2 = dx * dx + dy * dy
        tt = 0.0 if l2 <= 1e-12 else max(0.0, min(1.0, ((pad.x - x1) * dx + (pad.y - y1) * dy) / l2))
        qx, qy = x1 + tt * dx, y1 + tt * dy
        m_node = nidx(qx, qy, layer)
        a = nidx(x1, y1, layer)
        b = nidx(x2, y2, layer)
        add_edge(m_node, a, _dist((qx, qy), (x1, y1)))
        add_edge(m_node, b, _dist((qx, qy), (x2, y2)))
        cut_nodes.append(m_node)

    # 2) 所有铜线节点（含切分点与两端）入齐后，再建过孔跨层桥接节点
    via_nodes: list[int] = []
    for v in vias_all:
        vx, vy = float(v.x), float(v.y)
        rad = float(v.diameter or 24.0) / 2.0 + 3.0
        group = [ni for ni, (nx, ny, nl) in enumerate(nodes) if nl != -1 and math.hypot(nx - vx, ny - vy) <= rad]
        if group:
            vn = len(nodes)
            nodes.append((vx, vy, -1))
            adj[vn] = []
            for u in group:
                add_edge(vn, u, 0.5)
            via_nodes.append(vn)

    # 3) 最后创建起点虚拟节点，只连接焊盘投影切点（0.1mil）与盘内/盘边过孔（0.5mil）
    start_node = len(nodes)
    nodes.append((float(pad.x), float(pad.y), int(pad.layer or 1)))
    adj[start_node] = []
    for m_node in cut_nodes:
        add_edge(start_node, m_node, 0.1)
    for v in direct_vias:
        for vn in via_nodes:
            nx, ny, _nl = nodes[vn]
            if math.hypot(nx - float(v.x), ny - float(v.y)) <= 0.5:
                add_edge(start_node, vn, 0.5)

    # Dijkstra 最短路径
    dist: dict[int, float] = {start_node: 0.0}
    pq: list[tuple[float, int]] = [(0.0, start_node)]
    while pq:
        d0, u = heapq.heappop(pq)
        if d0 > dist.get(u, float("inf")) + 1e-9:
            continue
        for v, w in adj.get(u, []):
            nd = d0 + w
            if nd < dist.get(v, float("inf")) - 1e-9:
                dist[v] = nd
                heapq.heappush(pq, (nd, v))

    via_dists = [dist[vn] for vn in via_nodes if vn in dist and vn != start_node]
    end_cands = [
        dval for u, dval in dist.items()
        if u != start_node and (len(adj.get(u, [])) == 1 or len(adj.get(u, [])) >= 3)
    ]

    info.escape_reach_mil = round(max(dist.values()) if dist else 0.0, 2)
    if via_dists:
        info.stub_length_mil = round(min(via_dists), 2)
        info.via_count = len({vn for vn in via_nodes if vn in dist})
    elif end_cands:
        info.stub_length_mil = round(min(end_cands), 2)
        info.via_count = len(direct_vias)
    else:
        info.stub_length_mil = 0.0
        info.via_count = len(direct_vias)

    info.has_via = bool(via_dists) or bool(direct_vias)
    info.has_track = bool(touching)
    info.has_escape = bool(touching) or info.has_via

    # 状态判定
    if is_pg and not info.has_escape:
        info.status = "power_plane_only"
    elif not info.has_escape:
        info.status = "unfanned"
    elif info.has_via and info.stub_length_mil > float(max_stub_mil):
        info.status = "stub_long"
    elif touching and 0 < info.min_track_width_mil < min_neck_width_mil and info.min_track_width_mil < 0.4 * min(pw, ph):
        info.status = "neck_thin"
    else:
        info.status = "ok"
    return info


# ---------------------------------------------------------------------------
# 报告组装
# ---------------------------------------------------------------------------


def _finding_for_pad(info: PadFanoutInfo, max_stub_mil: float, min_neck_width_mil: float, include_ok: bool) -> Optional[InspectFinding]:
    label = f"{info.refdes}.{info.number}" if info.number else info.refdes
    pos = (round(info.x, 2), round(info.y, 2))
    base_details = {"refdes": info.refdes, "number": info.number, "net": info.net, "status": info.status, "pin_label": label}

    if info.status == "unfanned":
        return InspectFinding(
            code="fanout_unrouted", severity="warning",
            message=f"{label}（网络 {info.net}，{info.role}）尚未扇出：焊盘周围未发现引出铜线或直连过孔，建议先扇出到过孔/可布区再主干布线。",
            position=pos, measured=f"{label} 未扇出",
            expected=f"扇出 stub ≤ {max_stub_mil:g}mil 至过孔或可布区",
            details=dict(base_details, stub_length_mil=0.0),
        )
    if info.status == "stub_long":
        return InspectFinding(
            code="fanout_stub_long", severity="warning",
            message=f"{label}（网络 {info.net}）扇出到过孔的短截线偏长：{info.stub_length_mil:.1f}mil > {max_stub_mil:g}mil，会增加寄生参数与信号 stub。",
            position=pos, measured=f"Stub {info.stub_length_mil:.0f}mil",
            expected=f"≤ {max_stub_mil:g}mil",
            details=dict(base_details, stub_length_mil=info.stub_length_mil),
        )
    if info.status == "neck_thin":
        return InspectFinding(
            code="fanout_neck_thin", severity="warning",
            message=f"{label}（网络 {info.net}）扇出线颈过细：最小线宽 {info.min_track_width_mil:g}mil，低于 {min_neck_width_mil:g}mil 且小于焊盘短边 {info.pad_short_mil:g}mil 的 40%。",
            position=pos, measured=f"Neck {info.min_track_width_mil:g}mil",
            expected=f"≥ {min_neck_width_mil:g}mil 且与焊盘匹配",
            details=dict(base_details, neck_width_mil=info.min_track_width_mil),
        )
    if info.status == "power_plane_only":
        return InspectFinding(
            code="fanout_power_plane_info", severity="info",
            message=f"{label}（网络 {info.net}，{info.role}）未见表层扇出铜线/过孔；若已通过铺铜平面直连属正常（铺铜多边形未纳入模型，请人工确认）。",
            position=pos, measured=f"{label} 铺铜待核",
            expected="确认铺铜已连接或补扇出过孔",
            details=dict(base_details, pin_label=label),
        )
    if include_ok:
        return InspectFinding(
            code="fanout_ok", severity="ok",
            message=f"{label}（网络 {info.net}）已扇出（扇出路径 {info.stub_length_mil:.1f}mil，过孔 {info.via_count} 个）。",
            position=pos, measured=f"Stub {info.stub_length_mil:.0f}mil",
            expected=f"≤ {max_stub_mil:g}mil",
            details=dict(base_details, stub_length_mil=info.stub_length_mil),
        )
    return None


def _fanout_findings_for_pads(
    board: BoardModel,
    pads_in_scope: list[Pad],
    topology,
    *,
    max_stub_mil: float,
    min_neck_width_mil: float,
    diff_stub_tol_mil: float,
    include_ok: bool,
) -> tuple[list[InspectFinding], list[PadFanoutInfo]]:
    infos: list[PadFanoutInfo] = []
    findings: list[InspectFinding] = []

    for pad in pads_in_scope:
        pi = analyze_pad_fanout(board, pad, topology, max_stub_mil=max_stub_mil, min_neck_width_mil=min_neck_width_mil)
        infos.append(pi)
        f = _finding_for_pad(pi, max_stub_mil, min_neck_width_mil, include_ok)
        if f is not None:
            findings.append(f)

    # 差分对称扇出核对：仅当当前 scope 覆盖了差分某一侧焊盘时触发（避免无关差分对重复告警）
    scope_ids = {id(p) for p in pads_in_scope}
    seen_unordered: set[tuple[str, str]] = set()
    nets_in_scope = {p.net for p in pads_in_scope if p.net}
    for net in sorted(nets_in_scope):
        pair = find_diff_pair(net, topology=topology, board=board)
        if pair is None:
            continue
        key_pair = tuple(sorted([pair.pos, pair.neg]))
        if key_pair in seen_unordered:
            continue
        seen_unordered.add(key_pair)

        scope_pos = [p for p in pads_in_scope if p.net == pair.pos]
        scope_neg = [p for p in pads_in_scope if p.net == pair.neg]
        pos_iter = scope_pos if scope_pos else []
        if not pos_iter and scope_neg:
            # scope 只含 N 侧：以 scope_neg 为主循环，从板上找对应 P 焊盘
            pos_iter = []
            for np_ in scope_neg:
                peers = [p for p in (board.pads or []) if p.refdes == np_.refdes and p.net == pair.pos] or [p for p in (board.pads or []) if p.net == pair.pos]
                if peers:
                    pp = min(peers, key=lambda q: _dist((np_.x, np_.y), (q.x, q.y)))
                    pos_iter.append(pp)

        checked_dup: set[tuple[str, str]] = set()
        for pp in pos_iter:
            if scope_neg:
                neg_cands = [p for p in scope_neg if p.refdes == pp.refdes] or scope_neg
            else:
                neg_cands = [p for p in (board.pads or []) if p.refdes == pp.refdes and p.net == pair.neg] or [p for p in (board.pads or []) if p.net == pair.neg]
            if not neg_cands:
                continue
            np_ = min(neg_cands, key=lambda q: _dist((pp.x, pp.y), (q.x, q.y)))
            # 必须至少有一侧焊盘在当前 scope 内
            if id(pp) not in scope_ids and id(np_) not in scope_ids:
                continue
            dup = tuple(sorted([f"{pp.refdes}.{pp.number}", f"{np_.refdes}.{np_.number}"]))
            if dup in checked_dup:
                continue
            checked_dup.add(dup)

            info_p = analyze_pad_fanout(board, pp, topology, max_stub_mil=max_stub_mil, min_neck_width_mil=min_neck_width_mil)
            info_n = analyze_pad_fanout(board, np_, topology, max_stub_mil=max_stub_mil, min_neck_width_mil=min_neck_width_mil)

            p_has = info_p.has_escape
            n_has = info_n.has_escape
            reason = ""
            if p_has != n_has:
                reason = f"{'P已扇' if p_has else 'P未扇'}/{'N已扇' if n_has else 'N未扇'}"
            elif not info_p.has_track and not info_n.has_track:
                # 两侧纯盘中孔扇出（via-in-pad），铜 stub 同为 0 视为对称
                continue
            elif abs(info_p.stub_length_mil - info_n.stub_length_mil) > float(diff_stub_tol_mil):
                reason = f"Δstub {abs(info_p.stub_length_mil - info_n.stub_length_mil):.1f}"
            elif info_p.via_count != info_n.via_count and (info_p.via_count > 0 or info_n.via_count > 0):
                reason = f"Via {info_p.via_count}/{info_n.via_count}"

            if reason:
                mx, my = (pp.x + np_.x) / 2.0, (pp.y + np_.y) / 2.0
                findings.append(InspectFinding(
                    code="diff_fanout_asymmetry",
                    severity="warning",
                    message=(
                        f"差分对（{pair.pos} / {pair.neg}）源头扇出不对称：{reason}；"
                        f"P stub {info_p.stub_length_mil:.1f}mil / N stub {info_n.stub_length_mil:.1f}mil（容差 {diff_stub_tol_mil:g}mil）。"
                        "差分 P/N 应在源头对称引出、成对换层，否则引入初始 skew 与共模转换。"
                    ),
                    position=(round(mx, 2), round(my, 2)),
                    measured=reason,
                    expected=f"P/N stub 差 ≤ {diff_stub_tol_mil:g}mil 且对称扇出",
                    details={
                        "pos_net": pair.pos, "neg_net": pair.neg,
                        "p_pad": f"{pp.refdes}.{pp.number}", "n_pad": f"{np_.refdes}.{np_.number}",
                        "stub_p_mil": info_p.stub_length_mil, "stub_n_mil": info_n.stub_length_mil,
                        "stub_diff_mil": round(abs(info_p.stub_length_mil - info_n.stub_length_mil), 2),
                        "diff_stub_tol_mil": float(diff_stub_tol_mil),
                    },
                ))
    return findings, infos


def analyze_fanout(
    board: BoardModel,
    topology=None,
    *,
    refdes: str | None = None,
    target: Optional[SelectedTarget] = None,
    params: dict | None = None,
) -> FanoutReport:
    """分析扇出状态与质量（纯函数，不修改 board）。

    - ``target`` 指定：只分析目标焊盘本身，并与同器件差分伴生脚做对称扇出对比（适合增量检查）；
    - ``refdes`` 指定：分析该位号器件全部焊盘（不要求它是细间距封装）；
    - 均不指定：分析全板所有细间距器件（封装名含 BGA/QFP/QFN/DFN 等或 ≥8 脚且 pitch ≤ 32mil）。
    """
    p = dict(params or {})
    max_stub = float(p.get("max_stub_mil", DEFAULT_MAX_STUB_MIL) or DEFAULT_MAX_STUB_MIL)
    if max_stub <= 0:
        max_stub = DEFAULT_MAX_STUB_MIL
    min_neck = float(p.get("min_neck_width_mil", DEFAULT_MIN_NECK_WIDTH_MIL) or DEFAULT_MIN_NECK_WIDTH_MIL)
    if min_neck <= 0:
        min_neck = DEFAULT_MIN_NECK_WIDTH_MIL
    diff_stub_tol = float(p.get("diff_stub_tol_mil", DEFAULT_DIFF_STUB_TOL_MIL) or DEFAULT_DIFF_STUB_TOL_MIL)
    if diff_stub_tol <= 0:
        diff_stub_tol = DEFAULT_DIFF_STUB_TOL_MIL
    pitch_max = float(p.get("pitch_max_mil", DEFAULT_PITCH_MAX_MIL) or DEFAULT_PITCH_MAX_MIL)

    all_pads = list(board.pads or [])
    by_ref: dict[str, list[Pad]] = {}
    for pad in all_pads:
        if pad.refdes:
            by_ref.setdefault(pad.refdes, []).append(pad)
    comp_by_ref = {c.refdes: c for c in (board.components or [])}

    include_ok = bool(p.get("include_ok", False))
    if target is not None:
        start = tuple(target.start) if target.start else (0.0, 0.0)
        cand = None
        if target.start_id:
            cand = next((pad for pad in all_pads if pad.primitive_id == target.start_id), None)
        if cand is None and all_pads:
            near = [pad for pad in all_pads if _point_rect_dist(pad.x, pad.y, start[0], start[1], pad.width, pad.height) <= 8.0]
            if near:
                cand = min(near, key=lambda q: _dist((q.x, q.y), start))
            else:
                nearest = min(all_pads, key=lambda q: _dist((q.x, q.y), start))
                if _dist((nearest.x, nearest.y), start) <= 80.0:
                    cand = nearest
        if cand is None:
            return FanoutReport(scope="target_pad", summary="未定位到目标焊盘，未执行扇出检查。", params=p)
        findings, infos = _fanout_findings_for_pads(
            board, [cand], topology,
            max_stub_mil=max_stub, min_neck_width_mil=min_neck, diff_stub_tol_mil=diff_stub_tol, include_ok=include_ok,
        )
        return _assemble_report(
            scope="target_pad", refdes=cand.refdes, target_net=target.net or cand.net,
            dev_refs=[cand.refdes], infos=infos, findings=findings, params=p,
            by_ref=by_ref, comp_by_ref=comp_by_ref, pitch_max_mil=pitch_max,
        )

    if refdes:
        key_ref = str(refdes).strip()
        if key_ref not in by_ref:
            return FanoutReport(scope="refdes", refdes=key_ref, summary=f"工程中未找到位号 {key_ref} 的焊盘。", params=p)
        chosen_refs = [key_ref]
    else:
        chosen_refs = []
        for ref, plist in sorted(by_ref.items()):
            fine, _pitch = is_fine_pitch_device(ref, comp_by_ref.get(ref), plist, pitch_max_mil=pitch_max)
            if fine:
                chosen_refs.append(ref)

    scope_pads = [p for ref in chosen_refs for p in by_ref.get(ref, [])]
    findings, infos = _fanout_findings_for_pads(
        board, scope_pads, topology,
        max_stub_mil=max_stub, min_neck_width_mil=min_neck, diff_stub_tol_mil=diff_stub_tol, include_ok=include_ok,
    )
    return _assemble_report(
        scope="refdes" if refdes else "all_fine_pitch", refdes=refdes or "", target_net="",
        dev_refs=chosen_refs, infos=infos, findings=findings, params=p,
        by_ref=by_ref, comp_by_ref=comp_by_ref, pitch_max_mil=pitch_max,
    )


def _assemble_report(
    *,
    scope: str,
    refdes: str,
    target_net: str,
    dev_refs: list[str],
    infos: list[PadFanoutInfo],
    findings: list[InspectFinding],
    params: dict[str, Any],
    by_ref: dict[str, list[Pad]],
    comp_by_ref: dict[str, Any],
    pitch_max_mil: float,
) -> FanoutReport:
    devices: list[dict[str, Any]] = []
    for ref in dev_refs:
        dev_infos = [i for i in infos if i.refdes == ref]
        plist_all = by_ref.get(ref, [])
        _fine, pitch = is_fine_pitch_device(ref, comp_by_ref.get(ref), plist_all, pitch_max_mil=pitch_max_mil)
        sig = [i for i in dev_infos if i.role not in ("gnd", "power")]
        fanned = [i for i in sig if i.has_escape]
        unf = [i for i in sig if i.status == "unfanned"]
        rate = round(100.0 * len(fanned) / len(sig), 2) if sig else 100.0
        comp = comp_by_ref.get(ref)
        devices.append({
            "refdes": ref,
            "footprint": str(getattr(comp, "footprint_name", "") or "") if comp is not None else "",
            "is_fine_pitch": _fine,
            "pitch_mil": pitch,
            "scope_note": "仅含本次范围内焊盘（非整器件全脚统计）" if scope == "target_pad" else "器件全部焊盘统计",
            "analyzed_pads": len(dev_infos),
            "signal_pads": len(sig),
            "fanned_signal_pads": len(fanned),
            "unfanned_signal_pads": len(unf),
            "fanout_rate_pct": rate,
        })

    sig_infos = [i for i in infos if i.role not in ("gnd", "power")]
    fanned_sig = [i for i in sig_infos if i.has_escape]
    unfanned_sig = [i for i in sig_infos if i.status == "unfanned"]
    rate_all = round(100.0 * len(fanned_sig) / len(sig_infos), 2) if sig_infos else 100.0

    n_warn = sum(1 for f in findings if f.severity == "warning")
    n_diff_warn = sum(1 for f in findings if f.code == "diff_fanout_asymmetry")
    if not infos and not findings:
        summary = "扇出检查：当前范围内未找到匹配的细间距器件焊盘。"
    else:
        scope_txt = f"器件 {refdes}" if refdes and scope == "refdes" else ("目标焊盘范围" if scope == "target_pad" else f"{len(dev_refs)} 个细间距器件")
        summary = (
            f"扇出检查（{scope_txt}）：分析 {len(infos)} 个焊盘（信号焊盘 {len(sig_infos)} 个，"
            f"已扇出 {len(fanned_sig)} 个，未扇出 {len(unfanned_sig)} 个，扇出完成率 {rate_all:.1f}%）；"
            f"{n_warn} 条扇出警告（含差分扇出不对称 {n_diff_warn} 条）。"
        )

    return FanoutReport(
        scope=scope, refdes=refdes, target_net=target_net, devices=devices,
        pads=[i.to_dict() for i in infos], findings=findings, summary=summary,
        signal_pads=len(sig_infos), fanned_signal_pads=len(fanned_sig),
        unfanned_signal_pads=len(unfanned_sig), fanout_rate_pct=rate_all,
        is_fine_pitch_scope=True, params=params,
    )


__all__ = [
    "FanoutReport", "PadFanoutInfo",
    "DEFAULT_PITCH_MAX_MIL", "DEFAULT_MAX_STUB_MIL", "DEFAULT_MIN_NECK_WIDTH_MIL", "DEFAULT_DIFF_STUB_TOL_MIL",
    "component_pitch_mil", "is_fine_pitch_device", "analyze_pad_fanout", "analyze_fanout",
]
