"""差分对（USB Type-C / 通用差分）已布铜线长度统计与对内长度失配（skew）核对（纯标准库）。

核心约定与诚实边界：
- 长度单位统一为 mil；离线与在线统一作用于 ``BoardModel.tracks`` / ``BoardModel.vias``。
- 连通性按铜皮物理连接建模：同一层内端点在 ``tolerance_mil``（默认 3mil）容差内相连，
  不同层之间只有通过过孔（via 外径范围）或金属化通孔焊盘（PTH）才桥接，避免把跨层交叉走线误判连通。
- 主干长度取「起点锚点 → 终点锚点」在铜线连通图上的最短路径长度（Dijkstra）；
  同网支线铜皮与未接入起点的孤岛铜皮分开统计，绝不混入主干造成「假等长」。
- 增量手画模式（``drawn_tracks`` 只给本次新画的几段）下，会把 ``board.tracks`` 中该网络已有铜线与
  ``drawn_tracks`` 去重合并后再评估；尚未连通起点与终点时归入 ``in_progress`` 提示而非误报失配。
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
    sub_segment_count: int = 0      # T 型节点切分后的图边数
    main_length_mil: float = 0.0    # start→goal 最短连通主干长度（未连通为 0）
    reached_length_mil: float = 0.0 # 从起点沿铜网可达的最远路径长度（进度参考）
    total_length_mil: float = 0.0   # 全部铜段总长（主干 + 支线 + 孤岛）
    branch_length_mil: float = 0.0  # 与起点连通但不在最短主干上的铜长
    disconnected_length_mil: float = 0.0  # 未连到起点的孤岛铜长
    island_count: int = 0           # 未连到起点的独立铜岛数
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
    kind: str            # ok | mismatch | unrouted | self_unrouted | self_incomplete | peer_unrouted | peer_incomplete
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
# 内部几何与图论小工具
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


def _point_seg_dist(px: float, py: float, x1: float, y1: float, x2: float, y2: float) -> float:
    dx, dy = x2 - x1, y2 - y1
    l2 = dx * dx + dy * dy
    if l2 <= 1e-12:
        return math.hypot(px - x1, py - y1)
    t = max(0.0, min(1.0, ((px - x1) * dx + (py - y1) * dy) / l2))
    return math.hypot(px - (x1 + t * dx), py - (y1 + t * dy))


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


# ---------------------------------------------------------------------------
# 差分对查找（拓扑 + PCB 焊盘引脚名兜底）
# ---------------------------------------------------------------------------


def _pads_pin_diff_pairs(board: Optional[BoardModel]) -> list[tuple[str, str, bool]]:
    """当调用方未传 topology 时，用 PCB 焊盘 ``pin_name`` 做差分对兜底配对。

    仅配对在板上至少有两个不同焊盘位置的网络（排除只有一个焊盘的悬空网络）。
    """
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
    """查找网络 ``net`` 所属的差分对，返回极性方向与伴生网络；非差分网络返回 None。"""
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
        # 仅在调用方未提供 topology 时才用 PCB 焊盘 pin_name 启发式兜底；显式给了 topology 则以 topology.diff_pairs 为准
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
# 网络铜线收集与连通图构建
# ---------------------------------------------------------------------------


def _collect_segments(board: BoardModel, net: str, drawn_tracks) -> list[tuple[float, float, float, float, float, int]]:
    """汇总 board.tracks 与 drawn_tracks 中属于 net 的铜线并按几何去重。

    返回 ``(x1, y1, x2, y2, width, layer)`` 列表。去重使「drawn_tracks 传入全板同网走线」或
    「drawn_tracks 只传新增增量走线」两种调用方式都得到相同的板级铜线全集。
    """
    found: list[tuple[float, float, float, float, float, int]] = []
    seen_keys: set[tuple] = set()

    def add_item(item: Any, is_board_item: bool) -> None:
        try:
            x1 = _fnum(_field(item, "x1", _field(item, "startX", None)), float("nan"))
            y1 = _fnum(_field(item, "y1", _field(item, "startY", None)), float("nan"))
            x2 = _fnum(_field(item, "x2", _field(item, "endX", None)), float("nan"))
            y2 = _fnum(_field(item, "y2", _field(item, "endY", None)), float("nan"))
        except Exception:
            return
        vals = (x1, y1, x2, y2)
        if not all(math.isfinite(v) for v in vals):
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
        # 规范化方向用于去重（不修改后续几何长度）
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


def _resolve_span(
    board: BoardModel,
    net: str,
    target: Optional[SelectedTarget],
    segs: list[tuple[float, float, float, float, float, int]],
) -> tuple[tuple[float, float], tuple[float, float]]:
    """确定网络长度测量的起终点锚点。"""
    if target is not None:
        s = (_fnum(target.start[0]), _fnum(target.start[1])) if target.start and len(target.start) >= 2 else (0.0, 0.0)
        g = (_fnum(target.end[0]), _fnum(target.end[1])) if target.end and len(target.end) >= 2 else s
        if _dist(s, g) >= 1.0:
            return s, g
    else:
        s, g = (0.0, 0.0), (0.0, 0.0)

    pads = [p for p in (board.pads or []) if (p.net or "") == net]
    uniq_pts: list[tuple[float, float]] = []
    for p in pads:
        pt = (float(p.x), float(p.y))
        if not any(_dist(pt, q) < 1.0 for q in uniq_pts):
            uniq_pts.append(pt)
    if len(uniq_pts) >= 2:
        best = (uniq_pts[0], uniq_pts[1], -1.0)
        for i in range(len(uniq_pts)):
            for j in range(i + 1, len(uniq_pts)):
                d = _dist(uniq_pts[i], uniq_pts[j])
                if d > best[2]:
                    best = (uniq_pts[i], uniq_pts[j], d)
        return (best[0], best[1])

    # 铜线端点 2-sweep 近似直径作为退化兜底
    ep_pts: list[tuple[float, float]] = []
    for x1, y1, x2, y2, _w, _l in segs:
        ep_pts.append((x1, y1))
        ep_pts.append((x2, y2))
    if len(ep_pts) >= 2:
        a = max(ep_pts, key=lambda p: _dist(p, ep_pts[0]))
        b = max(ep_pts, key=lambda p: _dist(p, a))
        return (a, b)
    return s, g


def _split_segment_at_taps(
    seg: tuple[float, float, float, float, float, int],
    layer_pts: dict[int, list[tuple[float, float]]],
    bridge_pts: list[tuple[float, float]],
    tol: float,
) -> list[tuple[float, float, float, float, int]]:
    """把一条线段在与本层端点 / 过孔 / PTH 交点处切开（T 型分支建图关键步骤）。"""
    x1, y1, x2, y2, _w, layer = seg
    length = math.hypot(x2 - x1, y2 - y1)
    ts: list[float] = []
    candidates = list(layer_pts.get(layer, [])) + list(bridge_pts)
    for px, py in candidates:
        t = ((px - x1) * (x2 - x1) + (py - y1) * (y2 - y1)) / (length * length)
        if t <= 0.0 or t >= 1.0:
            continue
        qx, qy = x1 + t * (x2 - x1), y1 + t * (y2 - y1)
        if _dist((px, py), (qx, qy)) > tol:
            continue
        if _dist((qx, qy), (x1, y1)) <= tol or _dist((qx, qy), (x2, y2)) <= tol:
            continue
        ts.append(t)
    if not ts:
        return [(x1, y1, x2, y2, layer)]
    ts.sort()
    uniq_t: list[float] = []
    for t in ts:
        if not uniq_t or (t - uniq_t[-1]) * length > 0.5:
            uniq_t.append(t)
    if len(uniq_t) > 128:
        stride = len(uniq_t) / 128.0
        uniq_t = [uniq_t[int(i * stride)] for i in range(128)]
    knots = [0.0] + uniq_t + [1.0]
    out: list[tuple[float, float, float, float, int]] = []
    for i in range(len(knots) - 1):
        a, b = knots[i], knots[i + 1]
        if (b - a) * length < 1e-4:
            continue
        out.append((
            x1 + (x2 - x1) * a, y1 + (y2 - y1) * a,
            x1 + (x2 - x1) * b, y1 + (y2 - y1) * b,
            layer,
        ))
    return out


def _split_subsegs_at_points(
    subsegs: list[tuple[float, float, float, float, int]],
    points: list[tuple[float, float]],
    tol: float,
) -> list[tuple[float, float, float, float, int]]:
    """在距给定参考点 <= tol 的线段内部投影处继续切分子线段，返回切分后的列表。"""
    out: list[tuple[float, float, float, float, int]] = []
    for x1, y1, x2, y2, layer in subsegs:
        length = math.hypot(x2 - x1, y2 - y1)
        ts: list[float] = []
        for px, py in points:
            t = ((px - x1) * (x2 - x1) + (py - y1) * (y2 - y1)) / (length * length)
            if t <= 0.0 or t >= 1.0:
                continue
            qx, qy = x1 + t * (x2 - x1), y1 + t * (y2 - y1)
            if _dist((px, py), (qx, qy)) > tol:
                continue
            if _dist((qx, qy), (x1, y1)) <= tol or _dist((qx, qy), (x2, y2)) <= tol:
                continue
            ts.append(t)
        if not ts:
            out.append((x1, y1, x2, y2, layer))
            continue
        ts.sort()
        uniq_t: list[float] = []
        for t in ts:
            if not uniq_t or (t - uniq_t[-1]) * length > tol:
                uniq_t.append(t)
        knots = [0.0] + uniq_t + [1.0]
        for i in range(len(knots) - 1):
            a, b = knots[i], knots[i + 1]
            out.append((
                x1 + (x2 - x1) * a, y1 + (y2 - y1) * a,
                x1 + (x2 - x1) * b, y1 + (y2 - y1) * b,
                layer,
            ))
    return out


def analyze_net_length(
    board: BoardModel,
    net: str,
    drawn_tracks=None,
    target: Optional[SelectedTarget] = None,
    tolerance_mil: float = DEFAULT_ENDPOINT_TOL_MIL,
) -> NetLengthStats:
    """统计 ``net`` 的已布铜线主干长度、支/岛线长度、分层长度、过孔数与两端连通性。"""
    net = (net or "").strip()
    vias = [v for v in (board.vias or []) if (_field(v, "net", "") or "") == net]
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
    stats.start, stats.end = _resolve_span(board, net, target, segs)
    if not segs:
        return stats

    pth_pads = [p for p in (board.pads or []) if (p.net or "") == net and _fnum(_field(p, "hole_diameter", 0), 0) > 0]

    # 切分 T 型节点，得到图边（sub-segments）
    layer_pts: dict[int, list[tuple[float, float]]] = {}
    for s in segs:
        layer_pts.setdefault(int(s[5]), []).extend([(s[0], s[1]), (s[2], s[3])])
    bridge_pts = [(float(_field(v, "x", 0)), float(_field(v, "y", 0))) for v in vias] + [
        (float(_field(p, "x", 0)), float(_field(p, "y", 0))) for p in pth_pads
    ]

    subsegs: list[tuple[float, float, float, float, int]] = []
    for s in segs:
        for sub in _split_segment_at_taps(s, layer_pts, bridge_pts, tol):
            if math.hypot(sub[2] - sub[0], sub[3] - sub[1]) >= 1e-4:
                subsegs.append(sub)

    # 把起终点锚点投影到途经线段并切分，使锚点本身成为图节点（处理走线中途穿过焊盘/锚点未断开端点的情况）
    subsegs = _split_subsegs_at_points(subsegs, [stats.start, stats.end], tol)
    stats.sub_segment_count = len(subsegs)
    if not subsegs:
        return stats

    n_ep = 2 * len(subsegs)
    uf = _UF(n_ep)
    pts: list[tuple[float, float, int]] = []  # (x, y, layer)
    for sx1, sy1, sx2, sy2, slayer in subsegs:
        pts.append((sx1, sy1, slayer))
        pts.append((sx2, sy2, slayer))

    # 空间哈希加速容差内端点查找
    cell = tol
    buckets: dict[tuple[int, int], list[int]] = {}

    def bucket_of(x: float, y: float) -> tuple[int, int]:
        return (int(math.floor(x / cell)), int(math.floor(y / cell)))

    for idx, (px, py, _l) in enumerate(pts):
        buckets.setdefault(bucket_of(px, py), []).append(idx)

    def candidates_near(x: float, y: float, radius: float) -> list[int]:
        span = max(1, int(math.ceil(radius / cell)))
        bx, by = bucket_of(x, y)
        out: list[int] = []
        for dx in range(-span, span + 1):
            for dy in range(-span, span + 1):
                out.extend(buckets.get((bx + dx, by + dy), []))
        return out

    def has_bridge_at(x: float, y: float) -> bool:
        for v in vias:
            vr = _fnum(_field(v, "diameter", 24), 24) / 2.0 + tol
            if math.hypot(_fnum(_field(v, "x", 0)) - x, _fnum(_field(v, "y", 0)) - y) <= vr:
                return True
        for p in pth_pads:
            pr = max(_fnum(_field(p, "width", 20), 20), _fnum(_field(p, "height", 20), 20)) / 2.0 + tol
            if math.hypot(_fnum(_field(p, "x", 0)) - x, _fnum(_field(p, "y", 0)) - y) <= pr:
                return True
        return False

    # 1) 同层端点容差互连（跨层仅当接触点有过孔或 PTH 铜筒）
    for i, (xi, yi, li) in enumerate(pts):
        for j in candidates_near(xi, yi, tol):
            if j <= i:
                continue
            xj, yj, lj = pts[j]
            if math.hypot(xi - xj, yi - yj) > tol:
                continue
            if li == lj or has_bridge_at((xi + xj) / 2.0, (yi + yj) / 2.0):
                uf.union(i, j)

    # 2) 过孔 barrel 桥接各层端点
    for v in vias:
        vx, vy = _fnum(_field(v, "x", 0)), _fnum(_field(v, "y", 0))
        vr = _fnum(_field(v, "diameter", 24), 24) / 2.0 + tol
        touching = [j for j in candidates_near(vx, vy, vr) if _dist((vx, vy), (pts[j][0], pts[j][1])) <= vr]
        for j in touching[1:]:
            uf.union(touching[0], j)

    # 3) 焊盘铜皮互连同焊盘上的多段线（SMD 同层、PTH 跨层）
    for p in board.pads or []:
        if (p.net or "") != net:
            continue
        px, py = float(_field(p, "x", 0)), float(_field(p, "y", 0))
        pr = max(_fnum(_field(p, "width", 20), 20), _fnum(_field(p, "height", 20), 20)) / 2.0 + tol
        is_pth = _fnum(_field(p, "hole_diameter", 0), 0) > 0
        player = int(_fnum(_field(p, "layer", 1), 1))
        touching = [
            j for j in candidates_near(px, py, pr)
            if _dist((px, py), (pts[j][0], pts[j][1])) <= pr and (is_pth or pts[j][2] == player)
        ]
        for j in touching[1:]:
            uf.union(touching[0], j)

    # 建无向加权邻接表（key 为 UF 根节点）
    adj: dict[int, list[tuple[int, float, int]]] = {}
    sub_len: list[float] = []
    for k, (sx1, sy1, sx2, sy2, _sl) in enumerate(subsegs):
        w = math.hypot(sx2 - sx1, sy2 - sy1)
        sub_len.append(w)
        ra, rb = uf.find(2 * k), uf.find(2 * k + 1)
        adj.setdefault(ra, []).append((rb, w, k))
        adj.setdefault(rb, []).append((ra, w, k))

    def anchor_roots(anchor: tuple[float, float]) -> list[int]:
        roots: set[int] = set()
        for j in candidates_near(anchor[0], anchor[1], tol):
            if _dist(anchor, (pts[j][0], pts[j][1])) <= tol:
                roots.add(uf.find(j))
        # 锚点落在同网络焊盘/过孔内时，等价于接触该焊盘/过孔铜皮上的走线端点
        for p in board.pads or []:
            if (p.net or "") != net:
                continue
            px, py = float(_field(p, "x", 0)), float(_field(p, "y", 0))
            pr = max(_fnum(_field(p, "width", 20), 20), _fnum(_field(p, "height", 20), 20)) / 2.0 + tol
            if _dist(anchor, (px, py)) <= pr:
                for j in candidates_near(px, py, pr):
                    if _dist((px, py), (pts[j][0], pts[j][1])) <= pr:
                        roots.add(uf.find(j))
        for v in vias:
            vx, vy = _fnum(_field(v, "x", 0)), _fnum(_field(v, "y", 0))
            vr = _fnum(_field(v, "diameter", 24), 24) / 2.0 + tol
            if _dist(anchor, (vx, vy)) <= vr:
                for j in candidates_near(vx, vy, vr):
                    if _dist((vx, vy), (pts[j][0], pts[j][1])) <= vr:
                        roots.add(uf.find(j))
        return sorted(roots)

    start_roots = anchor_roots(stats.start)
    goal_roots = anchor_roots(stats.end)

    # 多源 Dijkstra 求最短主干（全部走真实铜线边权）
    inf = float("inf")
    dist: dict[int, float] = {r: 0.0 for r in start_roots}
    parent: dict[int, tuple[int, int]] = {}
    heap: list[tuple[float, int]] = [(0.0, r) for r in start_roots]
    heapq.heapify(heap)
    while heap:
        d, u = heapq.heappop(heap)
        if d > dist.get(u, inf) + 1e-9:
            continue
        for v, w, sub_id in adj.get(u, []):
            if v == u:
                continue
            nd = d + w
            if nd < dist.get(v, inf) - 1e-9:
                dist[v] = nd
                parent[v] = (u, sub_id)
                heapq.heappush(heap, (nd, v))

    goal_reached = [r for r in goal_roots if r in dist]
    connected = bool(start_roots and goal_roots and goal_reached)
    stats.connected = connected
    stats.reached_length_mil = round(max(dist.values()) if dist else 0.0, 2)

    main_sub_ids: list[int] = []
    if connected:
        best_goal = min(goal_reached, key=lambda r: dist[r])
        cur = best_goal
        while cur not in start_roots and cur in parent:
            prev, sub_id = parent[cur]
            main_sub_ids.append(sub_id)
            cur = prev
        main_sub_ids.reverse()

        # 串起主干折线坐标（以起终点锚点收尾，便于在画布/局部图准确标注位置）
        main_path: list[tuple[float, float]] = [(round(stats.start[0], 2), round(stats.start[1], 2))]
        for sid in main_sub_ids:
            x1, y1, x2, y2, _l = subsegs[sid]
            p_a, p_b = (x1, y1), (x2, y2)
            if _dist(p_b, main_path[-1]) + 1.0 < _dist(p_a, main_path[-1]):
                p_a, p_b = p_b, p_a
            if _dist(p_a, main_path[-1]) > 0.5:
                main_path.append((round(p_a[0], 2), round(p_a[1], 2)))
            main_path.append((round(p_b[0], 2), round(p_b[1], 2)))
        if _dist(main_path[-1], stats.end) > 0.5:
            main_path.append((round(stats.end[0], 2), round(stats.end[1], 2)))
        stats.main_path = main_path
        stats.main_length_mil = round(sum(sub_len[sid] for sid in main_sub_ids), 2)

    main_id_set = set(main_sub_ids)
    main_layer: dict[str, float] = {}
    for sid in main_sub_ids:
        lk = str(int(subsegs[sid][4]))
        main_layer[lk] = main_layer.get(lk, 0.0) + sub_len[sid]
    stats.layer_lengths_mil = {k: round(v, 2) for k, v in sorted(main_layer.items(), key=lambda kv: int(kv[0]))}

    # 从起点可达的所有根（BFS），区分「接入起点的支线」与「未连到起点的孤岛铜皮」
    reach_roots: set[int] = set(start_roots)
    queue = list(start_roots)
    while queue:
        u = queue.pop()
        for v, _w, _k in adj.get(u, []):
            if v not in reach_roots:
                reach_roots.add(v)
                queue.append(v)

    branch_len = 0.0
    disc_len = 0.0
    island_roots: set[int] = set()
    for sid, (sx1, sy1, _sx2, _sy2, _sl) in enumerate(subsegs):
        r = uf.find(2 * sid)
        if r not in reach_roots:
            disc_len += sub_len[sid]
            island_roots.add(r)
        elif sid not in main_id_set:
            branch_len += sub_len[sid]
    stats.branch_length_mil = round(branch_len, 2)
    stats.disconnected_length_mil = round(disc_len, 2)
    stats.island_count = len(island_roots)

    main_via = 0
    for v in vias:
        vx, vy = _fnum(_field(v, "x", 0)), _fnum(_field(v, "y", 0))
        vr = _fnum(_field(v, "diameter", 24), 24) / 2.0 + tol
        on_main = any(
            _point_seg_dist(vx, vy, subsegs[sid][0], subsegs[sid][1], subsegs[sid][2], subsegs[sid][3]) <= vr
            for sid in main_sub_ids
        )
        if on_main:
            main_via += 1
    stats.main_via_count = main_via
    return stats


# ---------------------------------------------------------------------------
# 差分对联合核对与 finding 构建
# ---------------------------------------------------------------------------


def _peer_target_for(board: BoardModel, peer_net: str, target: Optional[SelectedTarget]) -> Optional[SelectedTarget]:
    """为伴生网络选择对应起终点锚点。

    - 伴生网络有焊盘时，锚定离本侧两端最近的伴生焊盘（真实目的地引脚；若伴生只画了一半，
      因其铜线尚未连到目的焊盘会正确落入 ``peer_incomplete``，而不是把当前画到的线头当成终点）；
    - 伴生网络无焊盘（如纯测试铜线）时，锚定离本侧两端最近的伴生铜线端点。
    """
    if target is None:
        return None
    s = (float(target.start[0]), float(target.start[1]))
    g = (float(target.end[0]), float(target.end[1]))
    if _dist(s, g) < 1.0:
        return None

    def _uniq(pts: list[tuple[float, float]]) -> list[tuple[float, float]]:
        out: list[tuple[float, float]] = []
        for p in pts:
            if not any(_dist(p, q) < 0.5 for q in out):
                out.append(p)
        return out

    pad_pts = _uniq([(float(p.x), float(p.y)) for p in board.pads or [] if (p.net or "") == peer_net])
    if len(pad_pts) >= 2:
        ps = min(pad_pts, key=lambda c: _dist(c, s))
        pg = min(pad_pts, key=lambda c: _dist(c, g))
        if _dist(ps, pg) < 1.0:
            pg = max(pad_pts, key=lambda c: _dist(c, ps))
        return SelectedTarget(kind="net", net=peer_net, start=ps, end=pg)

    ep_pts = _uniq([
        pt
        for t in board.tracks or []
        if (_field(t, "net", "") or "") == peer_net
        for pt in [(_fnum(_field(t, "x1", 0)), _fnum(_field(t, "y1", 0))),
                   (_fnum(_field(t, "x2", 0)), _fnum(_field(t, "y2", 0)))]
    ])
    if ep_pts:
        ps = min(ep_pts, key=lambda c: _dist(c, s))
        pg = min(ep_pts, key=lambda c: _dist(c, g))
        if _dist(ps, pg) < 1.0:
            pg = max(ep_pts, key=lambda c: _dist(c, ps))
        if _dist(ps, pg) < 1.0:
            return None
        return SelectedTarget(kind="net", net=peer_net, start=ps, end=pg)

    if pad_pts:
        ps = min(pad_pts, key=lambda c: _dist(c, s))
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
    """对目标网络所在的差分对做 P/N 主干长度核对；``net`` 不属于差分对且未显式指定 ``peer_net`` 时返回 None。

    ``peer_net`` 用于调用方/UI 手动指定要对比的伴生网络（此时本侧 ``net`` 记为 P、伴生侧 ``peer_net`` 记为 N），
    便于在未预先标定差分对的工程上核对 Type-C/USB 或 I²C 等信号线长度。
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

    self_stats = analyze_net_length(
        board, net, drawn_tracks=drawn_tracks, target=target, tolerance_mil=tolerance_mil
    )
    peer_target = _peer_target_for(board, pair.peer, target)
    peer_stats = analyze_net_length(
        board, pair.peer, drawn_tracks=drawn_tracks, target=peer_target, tolerance_mil=tolerance_mil
    )

    self_is_pos = (net == pair.pos) or (net.upper() == pair.pos.upper() and net != pair.neg)
    p_stats, n_stats = (self_stats, peer_stats) if self_is_pos else (peer_stats, self_stats)
    len_p, len_n = round(p_stats.main_length_mil, 2), round(n_stats.main_length_mil, 2)
    skew = round(abs(len_p - len_n), 2)
    signed_skew = round(len_p - len_n, 2)

    # 标注位置取较长一侧主干中点（无主干则取目标起点/终点中点）
    longer_path = p_stats.main_path if len_p >= len_n else n_stats.main_path
    if len(longer_path) >= 2:
        pos_xy = _point_at_fraction(longer_path, 0.5)
    elif target is not None:
        pos_xy = ((float(target.start[0]) + float(target.end[0])) / 2.0,
                  (float(target.start[1]) + float(target.end[1])) / 2.0)
    else:
        pos_xy = self_stats.end

    details: dict[str, Any] = {
        "pos_net": pair.pos,
        "neg_net": pair.neg,
        "peer_net": pair.peer,
        "is_usb": pair.is_usb,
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
    # 两侧过孔数不一致提示（若主干已连通）
    via_hint = ""
    if p_stats.via_count != n_stats.via_count and p_stats.connected and n_stats.connected:
        via_hint = f"另注意两侧过孔数不等（P {p_stats.via_count} / N {n_stats.via_count}），换层过孔也建议成对对称。"

    if not self_stats.has_copper:
        kind = "self_unrouted"
        msg = (
            f"目标差分网络 {net} 尚未布线，伴生网络 {pair.peer} 已布铜 {peer_stats.total_length_mil:.1f}mil；"
            "请先成对同层伴行布线，待两端连通后再核对等长。"
        )
        details["reason"] = kind
        return DiffPairEvaluation(
            kind=kind, severity="info", code="in_progress", message=msg, details=details, **common
        )

    if not self_stats.connected:
        kind = "self_incomplete"
        msg = (
            f"差分网络 {net} 画线进行中：已布铜总长 {self_stats.total_length_mil:.1f}mil，"
            f"尚未连通所选起点与终点（距起点最远已连约 {self_stats.reached_length_mil:.1f}mil），暂不判定等长失配。"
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
            "属画线中间状态，暂不判等长失配，请伴生网络布通后再核对。"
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

    pair_kind_txt = "USB 差分对" if pair.is_usb else ("网络对" if manual_peer else "差分对")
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
