"""差分对（USB Type-C / 通用差分）已布铜线长度统计与对内长度失配（skew）核对（纯标准库）。

核心模型与约定（经对抗性审查与回归测试验证）：
- 单位统一为 mil；离线（`.epcb2`）与在线（`EdaSession.snapshot`）统一作用于 ``BoardModel.tracks`` / ``vias``。
- **层纪律**：同层线段只在真实相交/投影点切分；不同层铜线只有通过**同网络过孔**或 **PTH 金属化孔焊盘**
  星型节点才能桥接（SMD 焊盘严格限制在自身所在层），绝不把跨层交叉或跨层贴近的悬空铜线误判为连通。
- **长度口径**：主干长度 = ``S`` 到 ``G`` 在铜图上的最短路径长度（Dijkstra，累计真实铜边长度）；
  容差内端点间缝合边一律使用**欧氏距离**作权重（三角不等式保证捷径不会短于真实几何）；
  焊盘/过孔用 0 权星辐连接一个星型集线节点（仅盘铜内部的端点，SMD 限同层矩形、PTH/过孔跨层圆形/矩形）；
  锚点 ``S``/``G`` 连接层约束内的容差端点（权重为欧氏距离）及所在铜皮星节点（0 权）。
  支线（连到起点但不在最短主干上）与孤岛（未连到起点的独立铜皮，按图连通分量计 ``island_count``）单独统计，
  严格满足 ``main + branch + disconnected == total``。
- 本模块长度按已布铜线几何总长估算，不含过孔 stub 等效长度、换层回流路径差异与介质传播速度差。
"""
from __future__ import annotations

import heapq
import math
from dataclasses import dataclass, field
from typing import Any, Optional

from tracecoach.model import BoardModel, InspectFinding, SelectedTarget, to_plain
from tracecoach.pcb.roles import is_usb_diff_net, usb_pin_pos_neg_group

DEFAULT_DIFF_SKEW_TOL_MIL = 5.0
DEFAULT_ENDPOINT_TOL_MIL = 3.0
# 仅合并数值舍入级重合端点（远小于最小铜线段长度，绝不把有空气间隙的短线段链式合并）
_COORD_SNAP_EPS_MIL = 0.05

# 必须在 UI 与报告中如实说明的几何估算边界（Issue #10 非目标）
DIFF_LENGTH_BOUNDARY_NOTE = (
    "长度按已布铜线几何总长估算，不含过孔 stub 等效长度、换层回流路径差异与介质传播速度差；"
    "不能替代嘉立创自带差分 DRC 与板厂阻抗核算，也不承诺对内耦合间距全程恒定。"
)


# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------


@dataclass
class NetLengthStats:
    """单个网络已布铜线的长度与连通统计。"""

    net: str = ""
    has_copper: bool = False
    connected: bool = False
    segment_count: int = 0          # 去重后的物理铜线段数
    sub_segment_count: int = 0      # 切分后参与建图的铜线段数
    main_length_mil: float = 0.0    # start→goal 最短连通主干长度（未连通为 0）
    reached_length_mil: float = 0.0 # 从起点沿铜网可达的最远路径长度（进度参考）
    total_length_mil: float = 0.0   # 全部铜段总长（主干 + 支线 + 孤岛）
    branch_length_mil: float = 0.0  # 与起点连通但不在最短主干上的铜长
    disconnected_length_mil: float = 0.0  # 未连到起点的孤岛铜长
    island_count: int = 0           # 未连到起点的独立铜岛连通分量数
    via_count: int = 0              # 该网络全部过孔数
    main_via_count: int = 0         # 落在主干路径上的过孔数
    start: tuple[float, float] = (0.0, 0.0)
    end: tuple[float, float] = (0.0, 0.0)
    main_path: list[tuple[float, float]] = field(default_factory=list)
    layer_lengths_mil: dict[str, float] = field(default_factory=dict)        # 主干分层长度
    total_layer_lengths_mil: dict[str, float] = field(default_factory=dict)  # 全部铜分层长度

    def to_dict(self) -> dict[str, Any]:
        return to_plain(self)


@dataclass
class DiffPairMatch:
    """网络所在差分对匹配结果（``pos``/``neg`` 为差分对极性，``peer`` 为伴生网络）。"""

    pos: str
    neg: str
    peer: str
    is_usb: bool


@dataclass
class DiffPairEvaluation:
    """一次差分对长度核对结论，可直接生成 ``InspectFinding`` 或供 Coach/UI 使用。"""

    net: str
    pos_net: str
    neg_net: str
    peer_net: str
    is_usb: bool
    kind: str            # ok | mismatch | self_unrouted | self_incomplete | peer_unrouted | peer_incomplete
    len_p_mil: float
    len_n_mil: float
    skew_mil: float
    tol_mil: float
    connected_p: bool
    connected_n: bool
    via_count_p: int
    via_count_n: int
    severity: str        # InspectFinding severity: ok | info | error
    code: str            # diff_length_ok | diff_length_mismatch | in_progress
    message: str
    position: tuple[float, float]
    measured: str = ""
    expected: str = ""
    caution: str = ""    # 仅超差等风险场景非空，供 Coach cautions 使用（正常板保持为空）
    details: dict[str, Any] = field(default_factory=dict)
    self_stats: NetLengthStats = field(default_factory=NetLengthStats)
    peer_stats: NetLengthStats = field(default_factory=NetLengthStats)

    def to_finding(self) -> InspectFinding:
        return InspectFinding(
            code=self.code,
            severity=self.severity,
            message=self.message,
            segment_index=-1,
            position=(round(float(self.position[0]), 2), round(float(self.position[1]), 2)),
            measured=self.measured,
            expected=self.expected,
            details=dict(self.details),
        )


# ---------------------------------------------------------------------------
# 基础几何工具
# ---------------------------------------------------------------------------


def _field(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _fnum(v: Any, default: float = 0.0) -> float:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return default
    return f if math.isfinite(f) else default


def _dist(a: tuple[float, float], b: tuple[float, float]) -> float:
    return math.hypot(a[0] - b[0], a[1] - b[1])


def _proj_t(px: float, py: float, x1: float, y1: float, x2: float, y2: float) -> float:
    dx, dy = x2 - x1, y2 - y1
    l2 = dx * dx + dy * dy
    if l2 <= 1e-12:
        return 0.0
    return ((px - x1) * dx + (py - y1) * dy) / l2


def _point_seg_dist(px: float, py: float, x1: float, y1: float, x2: float, y2: float) -> float:
    t = max(0.0, min(1.0, _proj_t(px, py, x1, y1, x2, y2)))
    return math.hypot(px - (x1 + t * (x2 - x1)), py - (y1 + t * (y2 - y1)))


def _point_at_fraction(pts: list[tuple[float, float]], frac: float) -> tuple[float, float]:
    if not pts:
        return (0.0, 0.0)
    if len(pts) == 1:
        return pts[0]
    total = sum(_dist(pts[i - 1], pts[i]) for i in range(1, len(pts)))
    if total <= 1e-9:
        return pts[0]
    target = total * max(0.0, min(1.0, frac))
    acc = 0.0
    for i in range(1, len(pts)):
        seg = _dist(pts[i - 1], pts[i])
        if acc + seg >= target and seg > 1e-12:
            t = (target - acc) / seg
            return (pts[i - 1][0] + (pts[i][0] - pts[i - 1][0]) * t,
                    pts[i - 1][1] + (pts[i][1] - pts[i - 1][1]) * t)
        acc += seg
    return pts[-1]


def _simplify_polyline(pts: list[tuple[float, float]], max_pts: int = 80) -> list[list[float]]:
    if len(pts) <= max_pts:
        return [[round(x, 2), round(y, 2)] for x, y in pts]
    step = (len(pts) - 1) / float(max_pts - 1)
    out = [pts[int(round(i * step))] for i in range(max_pts)]
    out[0], out[-1] = pts[0], pts[-1]
    return [[round(x, 2), round(y, 2)] for x, y in out]


class _UF:
    def __init__(self, n: int) -> None:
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


class _SpatialHash:
    """简单空间哈希（只按包围盒粗筛，精确距离由调用方判断）。"""

    def __init__(self, cell_size: float) -> None:
        self.cell = max(0.5, float(cell_size))
        self.buckets: dict[tuple[int, int], list[int]] = {}

    def _key(self, x: float, y: float) -> tuple[int, int]:
        return (int(math.floor(x / self.cell)), int(math.floor(y / self.cell)))

    def insert(self, idx: int, x: float, y: float) -> None:
        self.buckets.setdefault(self._key(x, y), []).append(idx)

    def near(self, x: float, y: float, radius: float) -> list[int]:
        span = max(1, int(math.ceil(radius / self.cell)))
        bx, by = self._key(x, y)
        out: list[int] = []
        for dx in range(-span, span + 1):
            for dy in range(-span, span + 1):
                b = self.buckets.get((bx + dx, by + dy))
                if b:
                    out.extend(b)
        return out


# ---------------------------------------------------------------------------
# 差分对查找（拓扑 + PCB 焊盘引脚名兜底）
# ---------------------------------------------------------------------------


def _pads_pin_diff_pairs(board: Optional[BoardModel]) -> list[tuple[str, str, bool]]:
    """当调用方未传 topology 时，用 PCB 焊盘 ``pin_name`` 做差分对兜底配对（要求每网至少 2 个焊盘位置）。"""
    if board is None:
        return []
    net_pad_pts: dict[str, list[tuple[float, float]]] = {}
    for p in board.pads or []:
        if p.net:
            pts = net_pad_pts.setdefault(p.net, [])
            if not any(_dist((p.x, p.y), q) < 0.5 for q in pts):
                pts.append((float(p.x), float(p.y)))

    by_ref: dict[str, dict[str, dict[str, str]]] = {}
    for p in board.pads or []:
        info_pn = usb_pin_pos_neg_group(str(p.pin_name or ""))
        if info_pn is None or not p.net:
            continue
        kind, grp = info_pn
        by_ref.setdefault(p.refdes or p.component_id or "", {}).setdefault(grp, {}).setdefault(kind, p.net)

    out: list[tuple[str, str, bool]] = []
    seen: set[tuple[str, str]] = set()
    for ref in sorted(by_ref.keys()):
        buckets = by_ref[ref]
        for grp in sorted(buckets.keys(), key=lambda g: (g != "", int(g) if g.isdigit() else 0, g)):
            slot = buckets[grp]
            pos, neg = slot.get("pos", ""), slot.get("neg", "")
            if not pos or not neg or pos == neg:
                continue
            if len(net_pad_pts.get(pos, [])) < 2 or len(net_pad_pts.get(neg, [])) < 2:
                continue
            key = (min(pos, neg), max(pos, neg))
            if key not in seen:
                seen.add(key)
                out.append((pos, neg, True))
    return out


def find_diff_pair(net: str, topology=None, board: Optional[BoardModel] = None) -> Optional[DiffPairMatch]:
    """查找网络 ``net`` 所属的差分对；显式传入 topology 时以其 ``diff_pairs`` 为准。"""
    raw = (net or "").strip() if isinstance(net, str) else ""
    if not raw:
        return None

    pairs: list[tuple[str, str, bool]] = []
    for item in (getattr(topology, "diff_pairs", None) or []) if topology is not None else []:
        if isinstance(item, (list, tuple)) and len(item) == 2:
            p, n = str(item[0] or "").strip(), str(item[1] or "").strip()
            if p and n and p != n:
                pairs.append((p, n, is_usb_diff_net(p, topology) or is_usb_diff_net(n, topology)))
    if not pairs and topology is None:
        pairs = _pads_pin_diff_pairs(board)

    for p, n, is_usb in pairs:
        if raw == p or raw == n:
            peer = n if raw == p else p
            return DiffPairMatch(pos=p, neg=n, peer=peer, is_usb=is_usb)
    for p, n, is_usb in pairs:
        if raw.upper() in (p.upper(), n.upper()):
            peer = n if raw.upper() == p.upper() else p
            return DiffPairMatch(pos=p, neg=n, peer=peer, is_usb=is_usb)
    return None


# ---------------------------------------------------------------------------
# 铜线收集、跨度解析与切分
# ---------------------------------------------------------------------------


def _collect_segments(board: BoardModel, net: str, drawn_tracks) -> list[tuple[float, float, float, float, float, int]]:
    """汇总属于 ``net`` 的铜线段并去重，返回 ``(x1, y1, x2, y2, width, layer)``。

    对 ``drawn_tracks`` 中未标 ``net``（空字符串）的线段按目标网络铜线处理（与 ``inspector`` 约定一致）；
    调用方若需区分伴生网络，应只把显式标注该伴生网络名的 ``drawn_tracks`` 传进来。
    """
    found: list[tuple[float, float, float, float, float, int]] = []
    seen_keys: set[tuple] = set()

    def add_item(item: Any, is_board_item: bool) -> None:
        x1 = _fnum(_field(item, "x1", _field(item, "startX", None)), float("nan"))
        y1 = _fnum(_field(item, "y1", _field(item, "startY", None)), float("nan"))
        x2 = _fnum(_field(item, "x2", _field(item, "endX", None)), float("nan"))
        y2 = _fnum(_field(item, "y2", _field(item, "endY", None)), float("nan"))
        if not all(math.isfinite(v) for v in (x1, y1, x2, y2)):
            return
        if math.hypot(x2 - x1, y2 - y1) < 1e-4:
            return
        width = max(0.1, _fnum(_field(item, "width", _field(item, "lineWidth", 10.0)), 10.0))
        layer = int(_fnum(_field(item, "layer", 1), 1))
        it_net = str(_field(item, "net", "") or "")
        if is_board_item:
            if it_net != net:
                return
        elif it_net not in ("", net):
            return
        a, b = (x1, y1), (x2, y2)
        if (round(a[0], 2), round(a[1], 2)) > (round(b[0], 2), round(b[1], 2)):
            a, b = b, a
        key = (round(a[0], 1), round(a[1], 1), round(b[0], 1), round(b[1], 1), layer)
        if key in seen_keys:
            return
        seen_keys.add(key)
        found.append((x1, y1, x2, y2, width, layer))

    for t in (board.tracks or []):
        add_item(t, True)
    if drawn_tracks is not None:
        for t in list(drawn_tracks):
            add_item(t, False)
    return found


def _uniq_points(pts: list[tuple[float, float]], min_dist: float = 1.0) -> list[tuple[float, float]]:
    out: list[tuple[float, float]] = []
    for p in sorted(pts, key=lambda q: (round(q[0], 4), round(q[1], 4))):
        if not any(_dist(p, q) < min_dist for q in out):
            out.append(p)
    return out


def _canonical_span(
    net: str,
    pads_pts: list[tuple[float, float]],
    segs: list[tuple[float, float, float, float, float, int]],
) -> tuple[tuple[float, float], tuple[float, float]]:
    """网络规范跨度：≥2 焊盘时取最远焊盘对；否则取铜线端点 2-sweep 直径端点。"""
    if len(pads_pts) >= 2:
        best = (pads_pts[0], pads_pts[1], -1.0)
        for i in range(len(pads_pts)):
            for j in range(i + 1, len(pads_pts)):
                d = _dist(pads_pts[i], pads_pts[j])
                if d > best[2] + 1e-9:
                    best = (pads_pts[i], pads_pts[j], d)
        a, b = best[0], best[1]
        return (a, b) if (a, b) <= (b, a) else (b, a)

    ep_pts: list[tuple[float, float]] = []
    for x1, y1, x2, y2, _w, _l in segs:
        ep_pts.extend([(x1, y1), (x2, y2)])
    ep_pts = sorted(set(ep_pts))
    if len(ep_pts) >= 2:
        a = max(ep_pts, key=lambda p: (_dist(p, ep_pts[0]), -p[0], -p[1]))
        b = max(ep_pts, key=lambda p: (_dist(p, a), -p[0], -p[1]))
        return (a, b) if (a, b) <= (b, a) else (b, a)
    if ep_pts:
        return ep_pts[0], ep_pts[0]
    return (0.0, 0.0), (0.0, 0.0)


def _resolve_span(
    net: str,
    pads_pts: list[tuple[float, float]],
    segs: list[tuple[float, float, float, float, float, int]],
    target: Optional[SelectedTarget],
) -> tuple[tuple[float, float], tuple[float, float]]:
    """解析本网络起终点锚点；单段 ``track`` / 单点 ``pad`` / 占位 ``end=(0,0)`` 一律用规范全网跨度。"""
    if target is not None and target.kind != "track" and target.start and target.end and len(target.start) >= 2 and len(target.end) >= 2:
        s = (_fnum(target.start[0]), _fnum(target.start[1]))
        g = (_fnum(target.end[0]), _fnum(target.end[1]))
        pad_zero_end = target.kind == "pad" and math.hypot(g[0], g[1]) < 1e-9
        if not pad_zero_end and _dist(s, g) >= 1.0:
            return s, g
    return _canonical_span(net, pads_pts, segs)


def _clean_knots(ts: list[float], length: float) -> list[float]:
    """保留精确切分参数 t（不做均值移位），仅剔除 <0.01mil 碎屑边与 0.001mil 级重复参数。"""
    interior = sorted(t for t in ts if 0.0 < t < 1.0 and t * length > 0.01 and (1.0 - t) * length > 0.01)
    out: list[float] = []
    for t in interior:
        if not out or (t - out[-1]) * length > 1e-3:
            out.append(t)
    if len(out) > 256:
        # 极端密集交叉保护上限（欧氏权重缝合边仍保持相邻节点连通）
        step = (len(out) - 1) / 255.0
        out = [out[int(round(i * step))] for i in range(256)]
    return out


def _build_pieces(
    segs: list[tuple[float, float, float, float, float, int]],
    bridge_shapes: list[dict],
    anchors: list[tuple[float, float, Optional[int]]],
    tol: float,
) -> list[tuple[float, float, float, float, int]]:
    """在同层真实交点、近端 T 投影、过孔/焊盘铜皮覆盖处及锚点投影处精确切分铜线段。"""
    n = len(segs)
    knots: list[list[float]] = [[] for _ in range(n)]
    by_layer: dict[int, list[int]] = {}
    for idx, s in enumerate(segs):
        by_layer.setdefault(int(s[5]), []).append(idx)

    def seg_ep(i: int) -> tuple[float, float, float, float]:
        s = segs[i]
        return s[0], s[1], s[2], s[3]

    cell = 200.0
    for _layer, idxs in by_layer.items():
        layer_grid: dict[tuple[int, int], list[int]] = {}
        pairs: set[tuple[int, int]] = set()
        for i in idxs:
            x1, y1, x2, y2 = seg_ep(i)
            gx1, gx2 = sorted((int(math.floor(x1 / cell)), int(math.floor(x2 / cell))))
            gy1, gy2 = sorted((int(math.floor(y1 / cell)), int(math.floor(y2 / cell))))
            cand: set[int] = set()
            for gx in range(gx1, gx2 + 1):
                for gy in range(gy1, gy2 + 1):
                    cand.update(layer_grid.get((gx, gy), []))
            for j in cand:
                if j != i:
                    pairs.add((min(i, j), max(i, j)))
            for gx in range(gx1, gx2 + 1):
                for gy in range(gy1, gy2 + 1):
                    layer_grid.setdefault((gx, gy), []).append(i)

        for i, j in pairs:
            ax1, ay1, ax2, ay2 = seg_ep(i)
            bx1, by1, bx2, by2 = seg_ep(j)
            adx, ady = ax2 - ax1, ay2 - ay1
            bdx, bdy = bx2 - bx1, by2 - by1
            denom = adx * bdy - ady * bdx
            if abs(denom) > 1e-9:
                px, py = bx1 - ax1, by1 - ay1
                t = (px * bdy - py * bdx) / denom
                u = (px * ady - py * adx) / denom
                if 0.0 < t < 1.0:
                    knots[i].append(t)
                if 0.0 < u < 1.0:
                    knots[j].append(u)
            # 端点在近容差内的 T 型/平行贴近投影（含共线重叠端点）：保留精确投影点
            for (px, py, tgt, kl) in ((ax1, ay1, j, knots[j]), (ax2, ay2, j, knots[j]), (bx1, by1, i, knots[i]), (bx2, by2, i, knots[i])):
                tx1, ty1, tx2, ty2 = seg_ep(tgt)
                if _point_seg_dist(px, py, tx1, ty1, tx2, ty2) <= tol:
                    t2 = _proj_t(px, py, tx1, ty1, tx2, ty2)
                    if 0.0 < t2 < 1.0:
                        kl.append(t2)

    # 过孔/焊盘中心投影切分：线段中心线穿过其铜盘覆盖范围即在投影点断开，使断点端点落入星节点铜盘内
    for bshape in bridge_shapes:
        bx, by = bshape["xy"]
        reach = bshape["reach"]
        blayer = bshape["layer"]
        for i in range(n):
            layer = int(segs[i][5])
            if blayer is not None and layer != blayer:
                continue
            x1, y1, x2, y2 = seg_ep(i)
            if _point_seg_dist(bx, by, x1, y1, x2, y2) <= reach:
                t = _proj_t(bx, by, x1, y1, x2, y2)
                if 0.0 < t < 1.0:
                    knots[i].append(t)

    # 起终点锚点投影切分（带锚点层约束，SMD 锚点只切本层线段）
    for ax, ay, alayer in anchors:
        for i in range(n):
            layer = int(segs[i][5])
            if alayer is not None and layer != alayer:
                continue
            x1, y1, x2, y2 = seg_ep(i)
            if _point_seg_dist(ax, ay, x1, y1, x2, y2) <= tol:
                t = _proj_t(ax, ay, x1, y1, x2, y2)
                if 0.0 < t < 1.0:
                    knots[i].append(t)

    pieces: list[tuple[float, float, float, float, int]] = []
    for i, s in enumerate(segs):
        x1, y1, x2, y2, _w, layer = s
        l = math.hypot(x2 - x1, y2 - y1)
        ks = [0.0] + _clean_knots(knots[i], l) + [1.0]
        for m in range(len(ks) - 1):
            a, b = ks[m], ks[m + 1]
            if (b - a) * l < 1e-4:
                continue
            pieces.append((
                x1 + (x2 - x1) * a, y1 + (y2 - y1) * a,
                x1 + (x2 - x1) * b, y1 + (y2 - y1) * b,
                int(layer),
            ))
    return pieces


# ---------------------------------------------------------------------------
# 纯顶点铜图构建与网络长度统计
# ---------------------------------------------------------------------------


def analyze_net_length(
    board: BoardModel,
    net: str,
    drawn_tracks=None,
    target: Optional[SelectedTarget] = None,
    tolerance_mil: float = DEFAULT_ENDPOINT_TOL_MIL,
) -> NetLengthStats:
    """统计 ``net`` 的已布铜线主干长度、支线/孤岛长度、分层长度、过孔数与两端连通性。"""
    net = (net or "").strip()
    vias = [v for v in (board.vias or []) if (_field(v, "net", "") or "") == net]
    net_pads = [p for p in (board.pads or []) if (p.net or "") == net]
    stats = NetLengthStats(net=net, via_count=len(vias))
    if not net:
        return stats

    tol = max(0.2, _fnum(tolerance_mil, DEFAULT_ENDPOINT_TOL_MIL))
    segs = _collect_segments(board, net, drawn_tracks)
    stats.segment_count = len(segs)
    stats.total_length_mil = round(sum(math.hypot(s[2] - s[0], s[3] - s[1]) for s in segs), 2)
    total_layer: dict[str, float] = {}
    for x1, y1, x2, y2, _w, layer in segs:
        k = str(int(layer))
        total_layer[k] = total_layer.get(k, 0.0) + math.hypot(x2 - x1, y2 - y1)
    stats.total_layer_lengths_mil = {k: round(v, 2) for k, v in sorted(total_layer.items(), key=lambda kv: int(kv[0]))}
    stats.has_copper = bool(segs)
    pads_pts = _uniq_points([(float(p.x), float(p.y)) for p in net_pads], min_dist=1.0)
    stats.start, stats.end = _resolve_span(net, pads_pts, segs, target)
    if not segs:
        return stats

    # 预构建过孔/焊盘铜皮形状（供切分、跨层桥接与星节点共用同一几何真值）
    hub_specs: list[dict] = []
    bridge_shapes: list[dict] = []
    for v in vias:
        vx, vy = _fnum(_field(v, "x", 0)), _fnum(_field(v, "y", 0))
        vr = max(2.0, _fnum(_field(v, "diameter", 24), 24) / 2.0)
        spec = {
            "kind": "via", "cx": vx, "cy": vy, "rx": vr, "ry": vr, "layer": None,
            "reach": vr, "contains": lambda pt, c=(vx, vy), r=vr: math.hypot(pt[0] - c[0], pt[1] - c[1]) <= r,
        }
        hub_specs.append(spec)
        bridge_shapes.append({"xy": (vx, vy), "reach": vr, "layer": None})
    for p in net_pads:
        px, py = float(_field(p, "x", 0)), float(_field(p, "y", 0))
        hw = max(1.0, _fnum(_field(p, "width", 20), 20) / 2.0)
        hh = max(1.0, _fnum(_field(p, "height", 20), 20) / 2.0)
        is_pth = _fnum(_field(p, "hole_diameter", 0), 0) > 0
        pf_layer = None if is_pth else int(_fnum(_field(p, "layer", 1), 1))
        contains = (
            (lambda pt, c=(px, py), w=hw + 0.5, h=hh + 0.5: abs(pt[0] - c[0]) <= w and abs(pt[1] - c[1]) <= h)
            if is_pth else
            (lambda pt, c=(px, py), w=hw, h=hh: abs(pt[0] - c[0]) <= w and abs(pt[1] - c[1]) <= h)
        )
        spec = {"kind": "pad", "cx": px, "cy": py, "rx": hw, "ry": hh, "layer": pf_layer, "reach": max(hw, hh), "contains": contains}
        hub_specs.append(spec)
        bridge_shapes.append({"xy": (px, py), "reach": max(hw, hh), "layer": pf_layer})

    # 锚点所在层约束：落在 SMD 焊盘内则为该焊盘层；否则在 link_anchor 内按最近端点所在层确定
    def smd_layer_at(pt: tuple[float, float]) -> Optional[int]:
        for spec in hub_specs:
            if spec["kind"] == "pad" and spec["layer"] is not None and abs(pt[0] - spec["cx"]) <= spec["rx"] and abs(pt[1] - spec["cy"]) <= spec["ry"]:
                return int(spec["layer"])
        return None

    start_alayer = smd_layer_at(stats.start)
    end_alayer = smd_layer_at(stats.end)
    if start_alayer is None and isinstance(getattr(target, "extra", None), dict) and isinstance(target.extra.get("layer"), int):
        if not target.net or target.net == net:
            start_alayer = int(target.extra["layer"])
            end_alayer = end_alayer if end_alayer is not None else start_alayer

    pieces = _build_pieces(segs, bridge_shapes, [(stats.start[0], stats.start[1], start_alayer), (stats.end[0], stats.end[1], end_alayer)], tol)
    stats.sub_segment_count = len(pieces)
    if not pieces:
        return stats

    # 1) 仅对同层且间距 ≤ 0.05mil（数值舍入级重合）的端点做并查合并 -> 端点组节点
    m = len(pieces)
    n_ep = 2 * m
    uf = _UF(n_ep)
    ep_x = [0.0] * n_ep
    ep_y = [0.0] * n_ep
    ep_layer = [1] * n_ep
    ep_space = _SpatialHash(cell_size=max(1.0, tol))
    for k, (x1, y1, x2, y2, layer) in enumerate(pieces):
        for off, (px, py) in ((0, (x1, y1)), (1, (x2, y2))):
            idx = 2 * k + off
            ep_x[idx], ep_y[idx], ep_layer[idx] = px, py, int(layer)
            ep_space.insert(idx, px, py)

    for i in range(n_ep):
        for j in ep_space.near(ep_x[i], ep_y[i], _COORD_SNAP_EPS_MIL):
            if j <= i:
                continue
            if ep_layer[i] != ep_layer[j]:
                continue
            if abs(ep_x[i] - ep_x[j]) <= _COORD_SNAP_EPS_MIL and abs(ep_y[i] - ep_y[j]) <= _COORD_SNAP_EPS_MIL:
                uf.union(i, j)

    root_to_node: dict[int, int] = {}
    node_pos: list[tuple[float, float]] = []

    def node_of_ep(idx: int) -> int:
        r = uf.find(idx)
        if r not in root_to_node:
            root_to_node[r] = len(node_pos)
            node_pos.append((round(ep_x[idx], 4), round(ep_y[idx], 4)))
        return root_to_node[r]

    ep_node = [0] * n_ep
    for idx in range(n_ep):
        ep_node[idx] = node_of_ep(idx)
    piece_node_a = [ep_node[2 * k] for k in range(m)]
    piece_node_b = [ep_node[2 * k + 1] for k in range(m)]

    # 2) 边构建：真实铜线段边（精确长度）+ 欧氏距离权重缝合边（三角不等式保证不产生捷径）
    adj: list[list[tuple[int, float, int]]] = []

    def add_edge(u: int, v: int, w: float, piece_id: int = -1) -> None:
        while len(adj) <= max(u, v):
            adj.append([])
        adj[u].append((v, w, piece_id))
        adj[v].append((u, w, piece_id))

    piece_pair_nodes: set[tuple[int, int]] = set()
    for k in range(m):
        u, v = piece_node_a[k], piece_node_b[k]
        piece_pair_nodes.add((min(u, v), max(u, v)))
        add_edge(u, v, math.hypot(pieces[k][2] - pieces[k][0], pieces[k][3] - pieces[k][1]), k)

    def has_bridge_at(x: float, y: float) -> bool:
        for spec in hub_specs:
            if spec["kind"] == "via" and math.hypot(x - spec["cx"], y - spec["cy"]) <= spec["rx"]:
                return True
            if spec["kind"] == "pad" and spec["layer"] is None and abs(x - spec["cx"]) <= spec["rx"] + 0.5 and abs(y - spec["cy"]) <= spec["ry"] + 0.5:
                return True
        return False

    stitch_w: dict[tuple[int, int], float] = {}
    for i in range(n_ep):
        xi, yi, li = ep_x[i], ep_y[i], ep_layer[i]
        for j in ep_space.near(xi, yi, tol):
            if j <= i:
                continue
            dx, dy = ep_x[j] - xi, ep_y[j] - yi
            if abs(dx) > tol or abs(dy) > tol:
                continue
            d = math.hypot(dx, dy)
            if d > tol:
                continue
            if li != ep_layer[j] and not has_bridge_at((xi + ep_x[j]) / 2.0, (yi + ep_y[j]) / 2.0):
                continue
            u, v = ep_node[i], ep_node[j]
            if u == v:
                continue
            key = (min(u, v), max(u, v))
            if key in piece_pair_nodes:
                continue  # 已由真实铜线段边直接连接，避免平行 stitch 抢 parent 导致铜段统计遗漏
            if key not in stitch_w or d < stitch_w[key]:
                stitch_w[key] = d
    for (u, v), w in stitch_w.items():
        add_edge(u, v, w, -1)

    # 焊盘/过孔星型集线节点（仅连接严格落在该铜皮形状内且层匹配的端点，星辐 0 权代表盘铜等电位）
    pad_hub_nodes: dict[int, dict] = {}
    via_hub_nodes: list[tuple[int, dict]] = []
    for spec in hub_specs:
        hub = len(node_pos)
        node_pos.append((round(spec["cx"], 4), round(spec["cy"], 4)))
        touching: set[int] = set()
        for idx in ep_space.near(spec["cx"], spec["cy"], spec["reach"]):
            if not spec["contains"]((ep_x[idx], ep_y[idx])):
                continue
            if spec["layer"] is not None and ep_layer[idx] != spec["layer"]:
                continue
            touching.add(ep_node[idx])
        for nd in touching:
            add_edge(hub, nd, 0.0, -1)
        if spec["kind"] == "via":
            via_hub_nodes.append((hub, spec))
        else:
            pad_hub_nodes[hub] = spec

    # 3) 起终点锚点节点 S / G：层受约束地连接容差内端点（权重=欧氏距离）+ 所在铜皮星节点（0 权盘铜）
    s_node = len(node_pos)
    node_pos.append((round(stats.start[0], 4), round(stats.start[1], 4)))
    g_node = len(node_pos)
    node_pos.append((round(stats.end[0], 4), round(stats.end[1], 4)))

    def link_anchor(anchor_node: int, anchor: tuple[float, float], explicit_layer: Optional[int]) -> None:
        alayer = explicit_layer
        if alayer is None:
            # 非焊盘自由点锚点：按距锚点最近的端点所在层约束，避免跨层误接
            best_d = float("inf")
            for idx in ep_space.near(anchor[0], anchor[1], tol):
                d = math.hypot(anchor[0] - ep_x[idx], anchor[1] - ep_y[idx])
                if d <= tol and d < best_d - 1e-9:
                    best_d = d
                    alayer = ep_layer[idx]
        nearest_edges: dict[int, float] = {}
        for idx in ep_space.near(anchor[0], anchor[1], tol):
            if alayer is not None and ep_layer[idx] != alayer:
                continue
            d = math.hypot(anchor[0] - ep_x[idx], anchor[1] - ep_y[idx])
            if d <= tol:
                nd = ep_node[idx]
                if nd not in nearest_edges or d < nearest_edges[nd]:
                    nearest_edges[nd] = d
        for nd, w in nearest_edges.items():
            add_edge(anchor_node, nd, w, -1)
        # 焊盘/过孔星节点：仅当铜皮真实包含锚点且层匹配时连接
        for hub, spec in pad_hub_nodes.items():
            if spec["layer"] is not None and alayer is not None and spec["layer"] != alayer:
                continue
            if spec["contains"](anchor):
                add_edge(anchor_node, hub, 0.0, -1)
        for hub, spec in via_hub_nodes:
            if spec["contains"](anchor):
                add_edge(anchor_node, hub, 0.0, -1)

    link_anchor(s_node, stats.start, start_alayer)
    link_anchor(g_node, stats.end, end_alayer)

    # 4) Dijkstra（所有铜线段都是独立带权边，权重全部 ≥0）
    inf = float("inf")
    n_nodes = len(adj)
    dist: list[float] = [inf] * n_nodes
    parent: list[int] = [-1] * n_nodes
    parent_piece: list[int] = [-1] * n_nodes
    dist[s_node] = 0.0
    heap: list[tuple[float, int]] = [(0.0, s_node)]
    while heap:
        d, u = heapq.heappop(heap)
        if d > dist[u] + 1e-9:
            continue
        if u == g_node:
            break
        for v, w, pid in adj[u]:
            nd = d + w
            if nd < dist[v] - 1e-9:
                dist[v] = nd
                parent[v] = u
                parent_piece[v] = pid
                heapq.heappush(heap, (nd, v))

    connected = dist[g_node] < inf
    stats.connected = connected
    finite_dists = [d for d in dist[:g_node] if d < inf]
    stats.reached_length_mil = round(max(finite_dists) if finite_dists else 0.0, 2)

    piece_len = [math.hypot(p[2] - p[0], p[3] - p[1]) for p in pieces]
    main_piece_ids: list[int] = []
    if connected:
        cur = g_node
        path_nodes: list[int] = [cur]
        while cur != s_node and cur >= 0:
            pid = parent_piece[cur]
            if pid >= 0:
                main_piece_ids.append(pid)
            cur = parent[cur]
            if cur >= 0:
                path_nodes.append(cur)
        path_nodes.reverse()
        main_piece_ids.reverse()

        main_path: list[tuple[float, float]] = [(round(stats.start[0], 2), round(stats.start[1], 2))]
        for nd in path_nodes:
            px, py = node_pos[nd]
            if _dist((px, py), main_path[-1]) > 0.2:
                main_path.append((round(px, 2), round(py, 2)))
        if _dist(main_path[-1], stats.end) > 0.2:
            main_path.append((round(stats.end[0], 2), round(stats.end[1], 2)))
        stats.main_path = main_path
        stats.main_length_mil = round(dist[g_node], 2)

    main_id_set = set(main_piece_ids)
    main_layer: dict[str, float] = {}
    for pid in main_piece_ids:
        lk = str(int(pieces[pid][4]))
        main_layer[lk] = main_layer.get(lk, 0.0) + piece_len[pid]
    stats.layer_lengths_mil = {k: round(v, 2) for k, v in sorted(main_layer.items(), key=lambda kv: int(kv[0]))}

    # 5) 从 S 可达 BFS：区分主干、接入起点的支线、未接入起点的孤岛
    reach: set[int] = {s_node}
    queue = [s_node]
    while queue:
        u = queue.pop()
        for v, _w, _pid in adj[u]:
            if v not in reach:
                reach.add(v)
                queue.append(v)

    branch_len = 0.0
    disc_len = 0.0
    for k in range(m):
        if piece_node_a[k] not in reach:
            disc_len += piece_len[k]
        elif k not in main_id_set:
            branch_len += piece_len[k]
    stats.branch_length_mil = round(branch_len, 2)
    stats.disconnected_length_mil = round(disc_len, 2)

    # 6) 未连到起点的铜岛连通分量计数（在不可达节点诱导子图上做 BFS）
    island_count = 0
    visited: set[int] = set()
    candidate_nodes = {nd for k in range(m) if piece_node_a[k] not in reach for nd in (piece_node_a[k], piece_node_b[k])}
    for start_nd in sorted(candidate_nodes):
        if start_nd in visited:
            continue
        island_count += 1
        comp = [start_nd]
        visited.add(start_nd)
        while comp:
            u = comp.pop()
            for v, _w, _pid in adj[u]:
                if v in candidate_nodes and v not in visited:
                    visited.add(v)
                    comp.append(v)
    stats.island_count = island_count

    main_via = 0
    for v in vias:
        vx, vy = _fnum(_field(v, "x", 0)), _fnum(_field(v, "y", 0))
        vr = _fnum(_field(v, "diameter", 24), 24) / 2.0 + tol
        if any(_point_seg_dist(vx, vy, pieces[pid][0], pieces[pid][1], pieces[pid][2], pieces[pid][3]) <= vr for pid in main_piece_ids):
            main_via += 1
    stats.main_via_count = main_via
    return stats


# ---------------------------------------------------------------------------
# 差分对联合核对与 finding 构建
# ---------------------------------------------------------------------------


def _peer_target_for(board: BoardModel, peer_net: str, target: Optional[SelectedTarget]) -> Optional[SelectedTarget]:
    """为伴生网络选择对应起终点锚点（仅在显式双点跨度模式下使用）。"""
    if target is None:
        return None
    s = (float(target.start[0]), float(target.start[1]))
    g = (float(target.end[0]), float(target.end[1]))
    if _dist(s, g) < 1.0:
        return None

    pad_pts = _uniq_points([(float(p.x), float(p.y)) for p in board.pads or [] if (p.net or "") == peer_net], min_dist=1.0)
    if len(pad_pts) >= 2:
        ps = min(pad_pts, key=lambda c: (_dist(c, s), c))
        pg = min(pad_pts, key=lambda c: (_dist(c, g), c))
        if _dist(ps, pg) < 1.0:
            pg = max(pad_pts, key=lambda c: (_dist(c, ps), -c[0], -c[1]))
        return SelectedTarget(kind="net", net=peer_net, start=ps, end=pg)

    ep_pts = _uniq_points([
        pt
        for t in board.tracks or []
        if (_field(t, "net", "") or "") == peer_net
        for pt in [(_fnum(_field(t, "x1", 0)), _fnum(_field(t, "y1", 0))),
                   (_fnum(_field(t, "x2", 0)), _fnum(_field(t, "y2", 0)))]
    ], min_dist=1.0)
    if ep_pts:
        ps = min(ep_pts, key=lambda c: (_dist(c, s), c))
        pg = min(ep_pts, key=lambda c: (_dist(c, g), c))
        if _dist(ps, pg) < 1.0:
            pg = max(ep_pts, key=lambda c: (_dist(c, ps), -c[0], -c[1]))
        if _dist(ps, pg) < 1.0:
            return None
        return SelectedTarget(kind="net", net=peer_net, start=ps, end=pg)

    if pad_pts:
        ps = min(pad_pts, key=lambda c: (_dist(c, s), c))
        return SelectedTarget(kind="net", net=peer_net, start=ps, end=g)
    return None


def evaluate_diff_pair(
    board: BoardModel,
    net: str,
    topology=None,
    *,
    drawn_tracks=None,
    target: Optional[SelectedTarget] = None,
    diff_skew_tol_mil: float | None = None,
    tolerance_mil: float = DEFAULT_ENDPOINT_TOL_MIL,
    peer_net: str | None = None,
) -> Optional[DiffPairEvaluation]:
    """对目标网络所在的差分对（或显式指定的 ``peer_net``）做 P/N 主干长度核对；非差分且无 ``peer_net`` 返回 None。

    口径统一约定：
    - 显式双点目标（飞线/网络两端，``start != end`` 且非 ``track``）：本侧量 ``target.start→target.end``，
      伴生侧量对应伴生焊盘/铜线端点跨度；
    - 单段 ``track``、单焊盘（``start≈end`` 或 ``end=(0,0)`` 占位）、``target=None``：两侧都改用各自网络的
      **规范跨度**（最远焊盘对/铜线端点直径），避免拿本侧一小段和伴生整网相比。
    """
    pn_clean = peer_net.strip() if isinstance(peer_net, str) else ""
    manual_peer = bool(pn_clean and pn_clean != net)
    if manual_peer:
        pair = DiffPairMatch(
            pos=net, neg=pn_clean, peer=pn_clean,
            is_usb=is_usb_diff_net(net, topology) or is_usb_diff_net(pn_clean, topology),
        )
    else:
        pair = find_diff_pair(net, topology=topology, board=board)
    if pair is None:
        return None

    tol = _fnum(diff_skew_tol_mil, DEFAULT_DIFF_SKEW_TOL_MIL)
    if tol <= 0:
        tol = DEFAULT_DIFF_SKEW_TOL_MIL

    use_canonical = True
    if target is not None and target.kind != "track" and target.start and target.end and len(target.start) >= 2 and len(target.end) >= 2:
        t_s = (_fnum(target.start[0]), _fnum(target.start[1]))
        t_g = (_fnum(target.end[0]), _fnum(target.end[1]))
        pad_zero_end = target.kind == "pad" and math.hypot(t_g[0], t_g[1]) < 1e-9
        if not pad_zero_end and _dist(t_s, t_g) >= 1.0:
            use_canonical = False

    self_target = None if use_canonical else target
    peer_target = None if use_canonical else _peer_target_for(board, pair.peer, target)

    # 网名归属纪律：无 net 的 drawn_tracks 只算本侧 self；伴生侧只接收显式标有伴生网名的增量段
    if drawn_tracks is not None:
        dt_list = list(drawn_tracks)
        self_drawn = [t for t in dt_list if str(_field(t, "net", "") or "") in ("", net)]
        peer_drawn = [t for t in dt_list if str(_field(t, "net", "") or "") == pair.peer]
    else:
        self_drawn = None
        peer_drawn = None

    self_stats = analyze_net_length(
        board, net, drawn_tracks=self_drawn, target=self_target, tolerance_mil=tolerance_mil
    )
    peer_stats = analyze_net_length(
        board, pair.peer, drawn_tracks=peer_drawn, target=peer_target, tolerance_mil=tolerance_mil
    )

    self_is_pos = (net == pair.pos) or (net.upper() == pair.pos.upper() and net != pair.neg)
    p_stats, n_stats = (self_stats, peer_stats) if self_is_pos else (peer_stats, self_stats)
    len_p, len_n = round(p_stats.main_length_mil, 2), round(n_stats.main_length_mil, 2)
    skew = round(abs(len_p - len_n), 2)
    signed_skew = round(len_p - len_n, 2)

    longer_path = p_stats.main_path if len_p >= len_n else n_stats.main_path
    if len(longer_path) >= 2:
        pos_xy = _point_at_fraction(longer_path, 0.5)
    elif self_stats.end != (0.0, 0.0) or self_stats.start != (0.0, 0.0):
        pos_xy = ((self_stats.start[0] + self_stats.end[0]) / 2.0, (self_stats.start[1] + self_stats.end[1]) / 2.0)
    else:
        pos_xy = self_stats.end

    pair_kind_txt = "USB 差分对" if pair.is_usb else ("网络对" if manual_peer else "差分对")

    details: dict[str, Any] = {
        "pos_net": pair.pos,
        "neg_net": pair.neg,
        "peer_net": pair.peer,
        "is_usb": pair.is_usb,
        "manual_peer": manual_peer,
        "span_mode": "canonical" if use_canonical else "explicit",
        "len_p_mil": len_p,
        "len_n_mil": len_n,
        "skew_mil": skew,
        "signed_skew_mil": signed_skew,
        "diff_skew_tol_mil": round(tol, 2),
        "via_count_p": int(p_stats.via_count),
        "via_count_n": int(n_stats.via_count),
        "main_via_count_p": int(p_stats.main_via_count),
        "main_via_count_n": int(n_stats.main_via_count),
        "connected_p": bool(p_stats.connected),
        "connected_n": bool(n_stats.connected),
        "connected_self": bool(self_stats.connected),
        "connected_peer": bool(peer_stats.connected),
        "has_copper_self": bool(self_stats.has_copper),
        "has_copper_peer": bool(peer_stats.has_copper),
        "segment_count_p": int(p_stats.segment_count),
        "segment_count_n": int(n_stats.segment_count),
        "branch_length_p_mil": round(p_stats.branch_length_mil, 2),
        "branch_length_n_mil": round(n_stats.branch_length_mil, 2),
        "disconnected_length_p_mil": round(p_stats.disconnected_length_mil, 2),
        "disconnected_length_n_mil": round(n_stats.disconnected_length_mil, 2),
        "island_count_p": int(p_stats.island_count),
        "island_count_n": int(n_stats.island_count),
        "layer_lengths_p_mil": dict(p_stats.layer_lengths_mil),
        "layer_lengths_n_mil": dict(n_stats.layer_lengths_mil),
        "p_main_path": _simplify_polyline(p_stats.main_path),
        "n_main_path": _simplify_polyline(n_stats.main_path),
        "boundary_note": DIFF_LENGTH_BOUNDARY_NOTE,
    }

    common = dict(
        net=net, pos_net=pair.pos, neg_net=pair.neg, peer_net=pair.peer, is_usb=pair.is_usb,
        len_p_mil=len_p, len_n_mil=len_n, skew_mil=skew, tol_mil=round(tol, 2),
        connected_p=bool(p_stats.connected), connected_n=bool(n_stats.connected),
        via_count_p=int(p_stats.via_count), via_count_n=int(n_stats.via_count),
        position=(round(pos_xy[0], 2), round(pos_xy[1], 2)),
        self_stats=self_stats, peer_stats=peer_stats,
    )
    via_hint = ""
    if p_stats.via_count != n_stats.via_count and p_stats.connected and n_stats.connected:
        via_hint = f"另注意两侧过孔数不等（P {p_stats.via_count} / N {n_stats.via_count}），换层过孔也建议成对对称。"

    if not self_stats.has_copper:
        kind = "self_unrouted"
        msg = (
            f"目标网络 {net}（{pair_kind_txt}本侧）尚未布线，伴生网络 {pair.peer} 已布铜 {peer_stats.total_length_mil:.1f}mil；"
            "请先成对/平行布线，待两端连通后再核对长度。"
        )
        details["reason"] = kind
        return DiffPairEvaluation(
            kind=kind, severity="info", code="in_progress", message=msg, details=details, **common
        )

    if not self_stats.connected:
        kind = "self_incomplete"
        msg = (
            f"{pair_kind_txt}本侧 {net} 画线进行中：已布铜总长 {self_stats.total_length_mil:.1f}mil，"
            f"尚未连通对应起终点（距起点最远已连约 {self_stats.reached_length_mil:.1f}mil），暂不判定长度失配。"
        )
        details["reason"] = kind
        return DiffPairEvaluation(
            kind=kind, severity="info", code="in_progress", message=msg,
            measured=f"已连约 {self_stats.reached_length_mil:.1f}mil", details=details, **common
        )

    if not peer_stats.has_copper:
        kind = "peer_unrouted"
        msg = (
            f"伴生网络 {pair.peer} 尚未布线（{net} 主干已布 {self_stats.main_length_mil:.1f}mil，伴生侧 0 铜线）；"
            "属布线中间状态，暂不判长度失配，请伴生网络布通后再核对。"
        )
        details["reason"] = kind
        return DiffPairEvaluation(
            kind=kind, severity="info", code="in_progress", message=msg,
            measured=f"{net} {self_stats.main_length_mil:.1f}mil / 伴生未布", details=details, **common
        )

    if not peer_stats.connected:
        kind = "peer_incomplete"
        msg = (
            f"伴生网络 {pair.peer} 尚未布通目标端（已布铜 {peer_stats.total_length_mil:.1f}mil、"
            f"距其起点最远连通约 {peer_stats.reached_length_mil:.1f}mil），主干未完成前不按 0mil 误报失配，请先连通伴生主干。"
        )
        details["reason"] = kind
        return DiffPairEvaluation(
            kind=kind, severity="info", code="in_progress", message=msg,
            measured=f"伴生进度 {peer_stats.reached_length_mil:.1f}mil", details=details, **common
        )

    extra_island_note = ""
    n_disc = round(p_stats.disconnected_length_mil + n_stats.disconnected_length_mil, 2)
    if n_disc > 1.0:
        extra_island_note = f"（注：P/N 另有共 {n_disc:.1f}mil 未接入起点的孤岛铜线未计入主干，请检查多余残段。）"
        details["unconnected_extra_mil"] = n_disc

    if skew > tol + 1e-6:
        short_side = pair.pos if len_p < len_n else pair.neg
        kind = "mismatch"
        caution = (
            f"{pair_kind_txt} {pair.pos}/{pair.neg} 长度失配：P 主干 {len_p:.1f}mil、N 主干 {len_n:.1f}mil，"
            f"长度差 {skew:.1f}mil 超出容差 {tol:g}mil（{short_side} 较短，请做蛇形绕线补偿或调整路径）。"
        )
        msg = (
            f"{pair_kind_txt}长度失配（skew）：{pair.pos} 主干 {len_p:.1f}mil、{pair.neg} 主干 {len_n:.1f}mil，"
            f"长度差 |P-N| = {skew:.1f}mil 超过容差 {tol:g}mil！"
            f"两侧主干均已连通（过孔数 P {p_stats.via_count} / N {n_stats.via_count}）；"
            f"建议对较短的 {short_side} 做等长绕线补偿或缩短较长侧绕路。{via_hint}{extra_island_note}"
        )
        details["reason"] = "skew_exceeded"
        details["shorter_net"] = short_side
        return DiffPairEvaluation(
            kind=kind, severity="error", code="diff_length_mismatch", message=msg,
            measured=f"Skew {skew:.1f}mil > {tol:g}mil",
            expected=f"<={tol:g}mil",
            caution=caution,
            details=details, **common,
        )

    kind = "ok"
    msg = (
        f"{pair_kind_txt}长度对比达标：{pair.pos} 主干 {len_p:.1f}mil、{pair.neg} 主干 {len_n:.1f}mil，"
        f"长度差 {skew:.1f}mil ≤ 容差 {tol:g}mil；主干均已连通（过孔 P {p_stats.via_count} / N {n_stats.via_count}）。"
        f"{extra_island_note}"
    )
    details["reason"] = "ok"
    return DiffPairEvaluation(
        kind=kind, severity="ok", code="diff_length_ok", message=msg,
        measured=f"Skew {skew:.1f}mil <= {tol:g}mil",
        expected=f"<={tol:g}mil",
        details=details, **common
    )


__all__ = [
    "DEFAULT_DIFF_SKEW_TOL_MIL",
    "DEFAULT_ENDPOINT_TOL_MIL",
    "DIFF_LENGTH_BOUNDARY_NOTE",
    "NetLengthStats",
    "DiffPairMatch",
    "DiffPairEvaluation",
    "find_diff_pair",
    "analyze_net_length",
    "evaluate_diff_pair",
]
