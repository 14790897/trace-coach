"""几何避障路径规划：精确间距校验 + 网格 A*（逐段经途经点求解）+ L 形兜底。"""
from __future__ import annotations

import heapq
import math

from tracecoach.model import BoardModel

_SQRT2 = 1.4142135623730951
# 8 邻域偏移（前 4 个直线方向，后 4 个对角方向）
_DIRS: tuple[tuple[int, int], ...] = (
    (1, 0), (-1, 0), (0, 1), (0, -1),
    (1, 1), (1, -1), (-1, 1), (-1, -1),
)
# A* 额外安全余量（mil），抵消最终坐标 round(2) 带来的边界误差
_ASTAR_PAD = 0.6
_VERIFY_EPS = 0.05
_MAX_EXPAND = 60000


def point_to_segment_dist(px: float, py: float, x1: float, y1: float, x2: float, y2: float) -> float:
    """点到线段的最短距离（零长线段退化为点到端点距离）。"""
    dx = x2 - x1
    dy = y2 - y1
    seg_len_sq = dx * dx + dy * dy
    if seg_len_sq <= 1e-12:
        return math.hypot(px - x1, py - y1)
    t = ((px - x1) * dx + (py - y1) * dy) / seg_len_sq
    if t < 0.0:
        t = 0.0
    elif t > 1.0:
        t = 1.0
    return math.hypot(px - (x1 + t * dx), py - (y1 + t * dy))


def segment_intersects_rect(x1: float, y1: float, x2: float, y2: float, rect) -> bool:
    """Liang-Barsky 精确线段-矩形裁剪判定（接触边界也视为相交）。"""
    rx1, ry1, rx2, ry2 = rect[0], rect[1], rect[2], rect[3]
    minx, maxx = (rx1, rx2) if rx1 <= rx2 else (rx2, rx1)
    miny, maxy = (ry1, ry2) if ry1 <= ry2 else (ry2, ry1)
    dx = x2 - x1
    dy = y2 - y1
    t0, t1 = 0.0, 1.0
    # (p, q) 对应 p*t <= q 半平面
    for p, q in ((-dx, x1 - minx), (dx, maxx - x1), (-dy, y1 - miny), (dy, maxy - y1)):
        if abs(p) < 1e-12:
            if q < 0.0:
                return False
            continue
        r = q / p
        if p < 0.0:
            if r > t1:
                return False
            if r > t0:
                t0 = r
        else:
            if r < t0:
                return False
            if r < t1:
                t1 = r
    return True


def polyline_length(points: list) -> float:
    """折线总长（mil）。"""
    total = 0.0
    for i in range(1, len(points)):
        x1, y1 = points[i - 1][0], points[i - 1][1]
        x2, y2 = points[i][0], points[i][1]
        total += math.hypot(x2 - x1, y2 - y1)
    return float(total)


def _seg_seg_dist(ax: float, ay: float, bx: float, by: float, cx: float, cy: float, dx: float, dy: float) -> float:
    """两线段最短距离（相交为 0，否则为四个端点到对方线段距离的最小值）。"""
    def cross(ox, oy, ux, uy, vx, vy) -> float:
        return (ux - ox) * (vy - oy) - (uy - oy) * (vx - ox)

    d1 = cross(ax, ay, bx, by, cx, cy)
    d2 = cross(ax, ay, bx, by, dx, dy)
    d3 = cross(cx, cy, dx, dy, ax, ay)
    d4 = cross(cx, cy, dx, dy, bx, by)
    if ((d1 > 0) != (d2 > 0)) and ((d3 > 0) != (d4 > 0)):
        return 0.0
    return min(
        point_to_segment_dist(ax, ay, cx, cy, dx, dy),
        point_to_segment_dist(bx, by, cx, cy, dx, dy),
        point_to_segment_dist(cx, cy, ax, ay, bx, by),
        point_to_segment_dist(dx, dy, ax, ay, bx, by),
    )


def _point_to_rect_dist(px: float, py: float, rminx: float, rminy: float, rmaxx: float, rmaxy: float) -> float:
    dx = max(rminx - px, 0.0, px - rmaxx)
    dy = max(rminy - py, 0.0, py - rmaxy)
    return math.hypot(dx, dy)


def _zone_box(zone) -> tuple[float, float, float, float, str]:
    """兼容 KeepoutZone / dict / 四元组矩形，返回归一化 (minx, miny, maxx, maxy, label)。"""
    if hasattr(zone, "box"):
        raw = zone.box
        label = getattr(zone, "name", "") or getattr(zone, "source", "") or "keepout"
    elif isinstance(zone, dict):
        if "box" in zone:
            raw = zone["box"]
        else:
            raw = (zone.get("x1", 0.0), zone.get("y1", 0.0), zone.get("x2", 0.0), zone.get("y2", 0.0))
        label = zone.get("name") or zone.get("source") or "avoid_zone"
    elif isinstance(zone, (list, tuple)) and len(zone) >= 4:
        raw = zone[:4]
        label = "avoid_zone"
    else:
        raise ValueError(f"无法识别的禁走区格式: {zone!r}")
    xs = (float(raw[0]), float(raw[2]))
    ys = (float(raw[1]), float(raw[3]))
    return min(xs), min(ys), max(xs), max(ys), str(label)


def _dedup_consecutive(points: list[tuple[float, float]], tol: float = 1e-6) -> list[tuple[float, float]]:
    out: list[tuple[float, float]] = []
    for pt in points:
        p = (float(pt[0]), float(pt[1]))
        if not out or math.hypot(p[0] - out[-1][0], p[1] - out[-1][1]) > tol:
            out.append(p)
    return out


def _simplify_collinear(points: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """去除共线中间点（保留折角与起终点）。"""
    pts = _dedup_consecutive(points)
    if len(pts) <= 2:
        return pts
    out = [pts[0]]
    for i in range(1, len(pts) - 1):
        ax, ay = out[-1]
        bx, by = pts[i]
        cx, cy = pts[i + 1]
        cross = (bx - ax) * (cy - by) - (by - ay) * (cx - bx)
        dot = (bx - ax) * (cx - bx) + (by - ay) * (cy - by)
        if abs(cross) <= 1e-6 and dot >= 0:
            continue
        out.append(pts[i])
    out.append(pts[-1])
    return out


class _ObstacleSet:
    """单 leg 的障碍集合（矩形膨胀区 + 异网走线最小间距线段）。"""

    def __init__(self, rects: list[tuple], segs: list[tuple], bounds: tuple[float, float, float, float]):
        # rects: (minx, miny, maxx, maxy, label)
        # segs: (x1, y1, x2, y2, min_dist, label)
        self.rects = rects
        self.segs = segs
        self.bounds = bounds

    def seg_clear(self, x1: float, y1: float, x2: float, y2: float) -> bool:
        sx0, sx1 = min(x1, x2), max(x1, x2)
        sy0, sy1 = min(y1, y2), max(y1, y2)
        for rx0, ry0, rx1, ry1, _ in self.rects:
            if sx1 < rx0 or sx0 > rx1 or sy1 < ry0 or sy0 > ry1:
                continue
            if segment_intersects_rect(x1, y1, x2, y2, (rx0, ry0, rx1, ry1)):
                return False
        for tx1, ty1, tx2, ty2, mind, _ in self.segs:
            # 包围盒快速排除（外扩 mind）
            if sx1 < min(tx1, tx2) - mind or sx0 > max(tx1, tx2) + mind:
                continue
            if sy1 < min(ty1, ty2) - mind or sy0 > max(ty1, ty2) + mind:
                continue
            if _seg_seg_dist(x1, y1, x2, y2, tx1, ty1, tx2, ty2) < mind:
                return False
        return True

    def point_free(self, x: float, y: float) -> bool:
        bx0, by0, bx1, by1 = self.bounds
        if x < bx0 - 1e-6 or x > bx1 + 1e-6 or y < by0 - 1e-6 or y > by1 + 1e-6:
            return False
        for rx0, ry0, rx1, ry1, _ in self.rects:
            if rx0 < x < rx1 and ry0 < y < ry1:
                return False
        for tx1, ty1, tx2, ty2, mind, _ in self.segs:
            if x < min(tx1, tx2) - mind or x > max(tx1, tx2) + mind:
                continue
            if y < min(ty1, ty2) - mind or y > max(ty1, ty2) + mind:
                continue
            if point_to_segment_dist(x, y, tx1, ty1, tx2, ty2) < mind:
                return False
        return True


def _collect_obstacles(
    board: BoardModel,
    net: str,
    line_width: float,
    clearance: float,
    layer: int,
    avoid_zones: list,
    leg_a: tuple[float, float],
    leg_b: tuple[float, float],
    bounds: tuple[float, float, float, float],
    extra_pad: float,
) -> _ObstacleSet:
    """按当前 leg 起终点豁免规则收集膨胀障碍物。"""
    infl = clearance + line_width / 2.0 + extra_pad
    rects: list[tuple] = []
    segs: list[tuple] = []
    ax, ay = leg_a
    bx, by = leg_b

    for p in board.pads:
        pnet = p.net or ""
        if pnet == (net or ""):
            continue
        # 仅同层或通孔焊盘会阻挡当前层
        if p.layer not in (layer, 0) and p.hole_diameter <= 0:
            continue
        if math.hypot(p.x - ax, p.y - ay) < 1.0 or math.hypot(p.x - bx, p.y - by) < 1.0:
            continue
        hw = max(p.width, 1.0) / 2.0 + infl
        hh = max(p.height, 1.0) / 2.0 + infl
        rects.append((p.x - hw, p.y - hh, p.x + hw, p.y + hh, f"异网焊盘 {p.refdes}.{p.number}"))

    for t in board.tracks:
        if (t.net or "") == (net or "") or t.layer != layer:
            continue
        half_w = (clearance + line_width / 2.0 + t.width / 2.0 + extra_pad)
        segs.append((t.x1, t.y1, t.x2, t.y2, half_w, f"异网走线 {t.net}"))

    raw_zones: list = []
    for z in avoid_zones or []:
        raw_zones.append(z)
    for z in board.keepouts:
        raw_zones.append(z)
    seen: set[tuple] = set()
    for z in raw_zones:
        try:
            zminx, zminy, zmaxx, zmaxy, label = _zone_box(z)
        except Exception:
            continue
        key = (round(zminx, 3), round(zminy, 3), round(zmaxx, 3), round(zmaxy, 3), label)
        if key in seen:
            continue
        seen.add(key)
        # 距 leg 起终点 < 30mil 的禁走区对该 leg 豁免，避免起点/终点困死在区内
        if _point_to_rect_dist(ax, ay, zminx, zminy, zmaxx, zmaxy) < 30.0:
            continue
        if _point_to_rect_dist(bx, by, zminx, zminy, zmaxx, zmaxy) < 30.0:
            continue
        rects.append((zminx - infl, zminy - infl, zmaxx + infl, zmaxy + infl, f"禁走区 {label}"))

    # 器件本体（焊盘中心外接盒）障碍：避免主路径横穿芯片/接插件封装内部；
    # 若本 leg 的起点或终点落在盒内（或距盒 <30mil，即进出本器件焊盘的短接段）则对该 leg 豁免。
    comp_boxes: dict[str, list[float]] = {}
    for p in board.pads:
        ref = p.refdes or ""
        if not ref or (p.layer not in (layer, 0) and p.hole_diameter <= 0):
            continue
        if ref not in comp_boxes:
            comp_boxes[ref] = [p.x, p.y, p.x, p.y]
        else:
            cb = comp_boxes[ref]
            cb[0] = min(cb[0], p.x); cb[1] = min(cb[1], p.y)
            cb[2] = max(cb[2], p.x); cb[3] = max(cb[3], p.y)
    for ref, (x1, y1, x2, y2) in comp_boxes.items():
        if x2 - x1 < 5.0 and y2 - y1 < 5.0:
            continue
        if _point_to_rect_dist(ax, ay, x1, y1, x2, y2) < 30.0:
            continue
        if _point_to_rect_dist(bx, by, x1, y1, x2, y2) < 30.0:
            continue
        rects.append((x1, y1, x2, y2, f"器件本体 {ref}"))

    return _ObstacleSet(rects, segs, bounds)


def _reconstruct(parent: dict, state: tuple[int, int, int]) -> list[tuple[float, float]]:
    out: list[tuple[float, float]] = []
    cur = state
    while cur is not None:
        out.append((float(cur[0]), float(cur[1])))
        cur = parent.get(cur)
    out.reverse()
    return out


def _astar_leg(obs: _ObstacleSet, start: tuple[float, float], goal: tuple[float, float], step: float) -> list[tuple[float, float]] | None:
    """网格 A*（8 方向，对角 1.414 步、转弯罚 0.2 步、上限 20000 次扩展），接近终点后视线直连。"""
    ax, ay = start
    bx, by = goal
    step = max(1.0, float(step))
    leg_len = math.hypot(bx - ax, by - ay)
    if leg_len < 1e-6:
        return [(ax, ay)]
    if obs.seg_clear(ax, ay, bx, by):
        return [(ax, ay), (bx, by)]

    pad = max(400.0, leg_len * 1.5)
    bx0, by0, bx1, by1 = obs.bounds
    wx0 = max(bx0, min(ax, bx) - pad)
    wx1 = min(bx1, max(ax, bx) + pad)
    wy0 = max(by0, min(ay, by) - pad)
    wy1 = min(by1, max(ay, by) + pad)

    ix_min = max(math.floor((wx0 - ax) / step), math.ceil((bx0 - ax) / step - 1e-9))
    ix_max = min(math.ceil((wx1 - ax) / step), math.floor((bx1 - ax) / step + 1e-9))
    iy_min = max(math.floor((wy0 - ay) / step), math.ceil((by0 - ay) / step - 1e-9))
    iy_max = min(math.ceil((wy1 - ay) / step), math.floor((by1 - ay) / step + 1e-9))
    if not (ix_min <= 0 <= ix_max and iy_min <= 0 <= iy_max):
        return None

    gx_f = (bx - ax) / step
    gy_f = (by - ay) / step

    def heuristic(ix: int, iy: int) -> float:
        dx = abs(gx_f - ix)
        dy = abs(gy_f - iy)
        return (dx + dy) + (_SQRT2 - 2.0) * min(dx, dy)

    start_state = (0, 0, 8)
    best_g: dict[tuple[int, int, int], float] = {start_state: 0.0}
    parent: dict = {start_state: None}
    counter = 0
    pq: list[tuple[float, float, int, tuple[int, int, int]]] = [(heuristic(0, 0), 0.0, counter, start_state)]
    point_cache: dict[tuple[int, int], bool] = {}
    expanded = 0

    while pq and expanded < _MAX_EXPAND:
        _, g, _, state = heapq.heappop(pq)
        if g > best_g.get(state, float("inf")) + 1e-9:
            continue
        expanded += 1
        ix, iy, d = state
        px = ax + ix * step
        py = ay + iy * step

        # 视线可达终点则直接收束到精确终点坐标
        if obs.seg_clear(px, py, bx, by):
            grid_pts = _reconstruct(parent, state)
            world_pts = [(ax + gx * step, ay + gy * step) for gx, gy in grid_pts]
            world_pts.append((bx, by))
            return _dedup_consecutive(world_pts)

        for nd, (ox, oy) in enumerate(_DIRS):
            nx, ny = ix + ox, iy + oy
            if nx < ix_min or nx > ix_max or ny < iy_min or ny > iy_max:
                continue
            nkey_xy = (nx, ny)
            free = point_cache.get(nkey_xy)
            if free is None:
                free = obs.point_free(ax + nx * step, ay + ny * step)
                point_cache[nkey_xy] = free
            if not free:
                continue
            nx_pos = ax + nx * step
            ny_pos = ay + ny * step
            if not obs.seg_clear(px, py, nx_pos, ny_pos):
                continue
            move_cost = _SQRT2 if (ox != 0 and oy != 0) else 1.0
            if d != 8 and nd != d:
                move_cost += 0.2
            ng = g + move_cost
            nstate = (nx, ny, nd)
            if ng < best_g.get(nstate, float("inf")) - 1e-9:
                best_g[nstate] = ng
                parent[nstate] = state
                counter += 1
                heapq.heappush(pq, (ng + heuristic(nx, ny), ng, counter, nstate))

    return None


def _l_fallback(start: tuple[float, float], goal: tuple[float, float], obs: _ObstacleSet) -> list[tuple[float, float]]:
    """L 形兜底：优先选不撞障碍的拐角方向。"""
    ax, ay = start
    bx, by = goal
    cand1 = _dedup_consecutive([start, (bx, ay), goal])
    cand2 = _dedup_consecutive([start, (ax, by), goal])
    for cand in (cand1, cand2):
        ok = all(obs.seg_clear(cand[i][0], cand[i][1], cand[i + 1][0], cand[i + 1][1]) for i in range(len(cand) - 1))
        if ok:
            return cand
    return cand1


def _verify_polyline(
    points: list[tuple[float, float]],
    obs: _ObstacleSet,
) -> list[str]:
    """精确线段判定 + 每 ≤5mil 采样复核，返回违规原因列表（去重、最多 20 条）。"""
    violations: list[str] = []

    def add(msg: str) -> None:
        if msg not in violations and len(violations) < 20:
            violations.append(msg)

    for i in range(1, len(points)):
        x1, y1 = points[i - 1]
        x2, y2 = points[i]
        sx0, sx1 = min(x1, x2), max(x1, x2)
        sy0, sy1 = min(y1, y2), max(y1, y2)
        for rx0, ry0, rx1, ry1, label in obs.rects:
            if sx1 < rx0 or sx0 > rx1 or sy1 < ry0 or sy0 > ry1:
                continue
            # 微缩 0.05mil 作为数值容差，避免压线浮点抖动误判
            if segment_intersects_rect(x1, y1, x2, y2, (rx0 + _VERIFY_EPS, ry0 + _VERIFY_EPS, rx1 - _VERIFY_EPS, ry1 - _VERIFY_EPS)):
                add(f"段{i}: 侵入{label}")
        for tx1, ty1, tx2, ty2, mind, label in obs.segs:
            if sx1 < min(tx1, tx2) - mind or sx0 > max(tx1, tx2) + mind:
                continue
            if sy1 < min(ty1, ty2) - mind or sy0 > max(ty1, ty2) + mind:
                continue
            if _seg_seg_dist(x1, y1, x2, y2, tx1, ty1, tx2, ty2) < mind - _VERIFY_EPS:
                add(f"段{i}: 与{label}间距不足")

        seg_len = math.hypot(x2 - x1, y2 - y1)
        n = max(1, int(math.ceil(seg_len / 5.0)))
        for k in range(n + 1):
            t = k / n
            px = x1 + (x2 - x1) * t
            py = y1 + (y2 - y1) * t
            for rx0, ry0, rx1, ry1, label in obs.rects:
                if rx0 + _VERIFY_EPS < px < rx1 - _VERIFY_EPS and ry0 + _VERIFY_EPS < py < ry1 - _VERIFY_EPS:
                    add(f"段{i}: 采样点侵入{label}")
                    break
    return violations


def _board_bounds(board: BoardModel, edge_margin: float, start: tuple[float, float], goal: tuple[float, float]) -> tuple[float, float, float, float]:
    """板框内缩 edge_margin 后的安全边界（bbox 全 0 则从焊盘算，保证起终点在界内）。"""
    bx0, by0, bx1, by1 = (float(v) for v in board.bbox)
    if abs(bx0) < 1e-9 and abs(by0) < 1e-9 and abs(bx1) < 1e-9 and abs(by1) < 1e-9:
        pts = [(p.x, p.y) for p in board.pads]
        if not pts:
            pts = [start, goal]
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        bx0, bx1 = min(xs) - 100.0, max(xs) + 100.0
        by0, by1 = min(ys) - 100.0, max(ys) + 100.0
    minx, maxx = min(bx0, bx1), max(bx0, bx1)
    miny, maxy = min(by0, by1), max(by0, by1)
    ix0, ix1 = minx + edge_margin, maxx - edge_margin
    iy0, iy1 = miny + edge_margin, maxy - edge_margin
    if ix0 >= ix1:
        mid = (minx + maxx) / 2.0
        ix0, ix1 = mid - 50.0, mid + 50.0
    if iy0 >= iy1:
        mid = (miny + maxy) / 2.0
        iy0, iy1 = mid - 50.0, mid + 50.0
    # 起终点焊盘可能贴近板边，允许包含起终点
    ix0, ix1 = min(ix0, start[0], goal[0]), max(ix1, start[0], goal[0])
    iy0, iy1 = min(iy0, start[1], goal[1]), max(iy1, start[1], goal[1])
    return ix0, iy0, ix1, iy1


def plan_route(
    board: BoardModel,
    start: tuple,
    goal: tuple,
    *,
    net: str = "",
    line_width: float = 10.0,
    waypoints: list | None = None,
    avoid_zones: list | None = None,
    clearance: float = 8.0,
    edge_margin: float = 15.0,
    grid_step: float = 10.0,
    layer: int = 1,
) -> dict:
    """规划避开异网焊盘/走线/禁走区的推荐路径。

    逐段（start -> waypoints... -> goal）求解后拼接；共线简化后精确复核，失败回退 L 形。
    返回 {'points', 'length_mil', 'clear_of_obstacles', 'violations', 'used_fallback'}。
    """
    s = (float(start[0]), float(start[1]))
    g = (float(goal[0]), float(goal[1]))
    legs_points: list[tuple[float, float]] = [s]
    for wp in waypoints or []:
        legs_points.append((float(wp[0]), float(wp[1])))
    legs_points.append(g)
    milestones = _dedup_consecutive(legs_points, tol=1e-6)
    if len(milestones) < 2:
        # 起终点重合时给出一个非退化参考终点，避免完全空折线
        milestones = [s, (s[0] + max(line_width, 10.0), s[1])]

    used_fallback = False
    combined: list[tuple[float, float]] = []
    violations: list[str] = []

    for idx in range(len(milestones) - 1):
        la = milestones[idx]
        lb = milestones[idx + 1]
        leg_bounds = _board_bounds(board, edge_margin, la, lb)
        obs_astar = _collect_obstacles(board, net, line_width, clearance, layer, avoid_zones or [], la, lb, leg_bounds, _ASTAR_PAD)
        obs_exact = _collect_obstacles(board, net, line_width, clearance, layer, avoid_zones or [], la, lb, leg_bounds, 0.0)

        raw = _astar_leg(obs_astar, la, lb, max(grid_step, 20.0) if math.hypot(lb[0] - la[0], lb[1] - la[1]) > 500.0 else grid_step)
        leg_pts: list[tuple[float, float]] | None = None
        if raw is not None and len(raw) >= 2:
            simp = _simplify_collinear(raw)
            if not _verify_polyline(simp, obs_exact):
                leg_pts = simp
            elif not _verify_polyline(_dedup_consecutive(raw), obs_exact):
                leg_pts = _dedup_consecutive(raw)

        if leg_pts is None:
            used_fallback = True
            leg_pts = _l_fallback(la, lb, obs_exact)

        rounded_leg = [(round(x, 2), round(y, 2)) for x, y in leg_pts]
        for msg in _verify_polyline(rounded_leg, obs_exact):
            tagged = f"leg{idx + 1} {msg}"
            if tagged not in violations and len(violations) < 20:
                violations.append(tagged)

        if not combined:
            combined.extend(rounded_leg)
        else:
            tail = rounded_leg[1:] if rounded_leg and rounded_leg[0] == combined[-1] else rounded_leg
            for pt in tail:
                if math.hypot(pt[0] - combined[-1][0], pt[1] - combined[-1][1]) > 1e-6:
                    combined.append(pt)

    return {
        "points": combined,
        "length_mil": round(polyline_length(combined), 2),
        "clear_of_obstacles": len(violations) == 0,
        "violations": violations,
        "used_fallback": used_fallback,
    }
