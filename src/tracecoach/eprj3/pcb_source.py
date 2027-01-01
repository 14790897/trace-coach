"""PCB 容器（.epcb2）解析与离线飞线（MST 估算）计算。

坐标单位均为 mil、Y 轴向上。焊盘局部坐标经元件旋转/底层镜像变换到板面坐标。
"""
from __future__ import annotations

import json
import math
from collections import defaultdict
from typing import Any, Optional

from tracecoach.model import BoardModel, ComponentInfo, KeepoutZone, Pad, RatsnestLink, Track, Via

from .logdoc import alive_items, merge_doc_blocks, replay_documents
from .symbols import parse_device_metas


def _fnum(v: Any, default: float = 0.0) -> float:
    try:
        if v is None or isinstance(v, bool):
            return default
        return float(v)
    except (TypeError, ValueError):
        return default


def _r4(v: float) -> float:
    r = round(v, 4)
    return 0.0 if r == 0.0 else r


def _is_num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _normalize_subpaths(path: Any) -> list[list]:
    """把 path 统一为子路径列表（每个子路径是扁平命令/坐标列表）。"""
    if not isinstance(path, (list, tuple)):
        return []
    if path and isinstance(path[0], (list, tuple)):
        return [list(p) for p in path if isinstance(p, (list, tuple))]
    return [list(path)]


def _subpath_points(sp: list) -> list[tuple[float, float]]:
    """解析单个扁平子路径中的数值点，兼容 R/L/CIRCLE/ARC 等标记。"""
    pts: list[tuple[float, float]] = []
    n = len(sp)
    i = 0
    while i < n:
        tok = sp[i]
        if isinstance(tok, dict) and "x" in tok and "y" in tok:
            pts.append((_fnum(tok.get("x")), _fnum(tok.get("y"))))
            i += 1
            continue
        if isinstance(tok, str):
            cmd = tok.upper()
            if cmd == "R":
                j = i + 1
                nums: list[float] = []
                while j < n and _is_num(sp[j]) and len(nums) < 6:
                    nums.append(float(sp[j]))
                    j += 1
                if len(nums) >= 4:
                    x, y, w, h = nums[:4]
                    # EasyEDA 'R' 矩形向 -Y 延伸
                    pts.extend([(x, y), (x + w, y), (x + w, y - h), (x, y - h)])
                i = j
                continue
            if cmd == "CIRCLE":
                if i + 3 < n and _is_num(sp[i + 1]) and _is_num(sp[i + 2]) and _is_num(sp[i + 3]):
                    cx, cy, r = float(sp[i + 1]), float(sp[i + 2]), float(sp[i + 3])
                    pts.extend([(cx - r, cy), (cx + r, cy), (cx, cy - r), (cx, cy + r)])
                    i += 4
                else:
                    i += 1
                continue
            if cmd == "ARC":
                # EasyEDA path 中 ARC 参数为 (角度, 终点x, 终点y) 三个数值
                if i + 3 < n and all(_is_num(sp[i + k]) for k in (1, 2, 3)):
                    pts.append((float(sp[i + 2]), float(sp[i + 3])))
                    i += 4
                else:
                    i += 1
                continue
            # 其它命令标记（L/M/Z 等）仅跳过标记本身
            i += 1
            continue
        if _is_num(tok):
            if i + 1 < n and _is_num(sp[i + 1]):
                pts.append((float(tok), float(sp[i + 1])))
                i += 2
            else:
                i += 1
            continue
        i += 1
    return pts


def path_bbox(path: Any) -> Optional[tuple[float, float, float, float]]:
    """稳健求 path 数值点包围盒，忽略 R/L/CIRCLE/ARC 等非坐标标记。"""
    all_pts: list[tuple[float, float]] = []
    for sp in _normalize_subpaths(path):
        all_pts.extend(_subpath_points(sp))
    if not all_pts:
        return None
    xs = [p[0] for p in all_pts]
    ys = [p[1] for p in all_pts]
    return (min(xs), min(ys), max(xs), max(ys))


def _bbox_area(box: Optional[tuple[float, float, float, float]]) -> float:
    if box is None:
        return 0.0
    return max(0.0, box[2] - box[0]) * max(0.0, box[3] - box[1])


def _boxes_intersect(a: tuple, b: tuple) -> bool:
    return not (a[2] < b[0] or a[0] > b[2] or a[3] < b[1] or a[1] > b[3])


def _bbox_of_points(pts: list[tuple[float, float]]) -> Optional[tuple[float, float, float, float]]:
    if not pts:
        return None
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    return (min(xs), min(ys), max(xs), max(ys))


def _convex_hull(pts: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """单调链凸包，输出逆时针顶点（用于多段板框拼接）。"""
    uniq = sorted(set((round(x, 4), round(y, 4)) for x, y in pts))
    if len(uniq) <= 2:
        return uniq

    def cross(o, a, b):
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])

    lower: list[tuple[float, float]] = []
    for p in uniq:
        while len(lower) >= 2 and cross(lower[-2], lower[-1], p) <= 0:
            lower.pop()
        lower.append(p)
    upper: list[tuple[float, float]] = []
    for p in reversed(uniq):
        while len(upper) >= 2 and cross(upper[-2], upper[-1], p) <= 0:
            upper.pop()
        upper.append(p)
    return lower[:-1] + upper[:-1]


def _transform_pad_local(
    lx: float, ly: float, cx: float, cy: float, angle: float, comp_layer: int
) -> tuple[float, float]:
    """焊盘局部坐标 -> 板面绝对坐标（实测顶层 99.28% 精确命中走线端点）。

    顶层：逆时针旋转 angle 后平移；底层（layerId==2）：先对局部 y 取反再旋转平移。
    """
    if comp_layer == 2:
        ly = -ly
    rad = math.radians(angle)
    c, s = math.cos(rad), math.sin(rad)
    wx = cx + lx * c - ly * s
    wy = cy + lx * s + ly * c
    return (_r4(wx), _r4(wy))


def _make_pad(
    pad_oid: str,
    primitive_id: str,
    number: str,
    net: str,
    pinn: dict,
    refdes: str,
    comp_id: str,
    comp_layer: int,
) -> Pad:
    lx = _fnum(pinn.get("centerX"))
    ly = _fnum(pinn.get("centerY"))
    dp = pinn.get("defaultPad")
    dp = dp if isinstance(dp, dict) else {}
    w = _fnum(dp.get("width"), 20.0)
    h = _fnum(dp.get("height"), 20.0)
    if w <= 0:
        w = 20.0
    if h <= 0:
        h = 20.0
    hole = pinn.get("hole")
    hole_d = 0.0
    if isinstance(hole, dict):
        hole_d = _fnum(hole.get("width"), 0.0)
        if hole_d <= 0 and "diameter" in hole:
            hole_d = _fnum(hole.get("diameter"), 0.0)
    elif _is_num(hole):
        hole_d = float(hole)
    pb_layer = int(_fnum(pinn.get("layerId"), 1)) or 1
    layer = 2 if (pb_layer == 1 and comp_layer == 2) else pb_layer
    return Pad(
        primitive_id=primitive_id,
        component_id=comp_id,
        refdes=refdes,
        number=number,
        pin_name="",
        net=net,
        x=lx,
        y=ly,
        width=w,
        height=h,
        layer=layer,
        hole_diameter=hole_d,
    )


class _UnionFind:
    def __init__(self) -> None:
        self.parent: dict[Any, Any] = {}

    def find(self, x: Any) -> Any:
        p = self.parent
        if x not in p:
            p[x] = x
            return x
        root = x
        while p[root] != root:
            root = p[root]
        while x != root:
            nxt = p[x]
            p[x] = root
            x = nxt
        return root

    def union(self, a: Any, b: Any) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[ra] = rb


def _pt_seg_dist(px: float, py: float, x1: float, y1: float, x2: float, y2: float) -> float:
    dx, dy = x2 - x1, y2 - y1
    l2 = dx * dx + dy * dy
    if l2 <= 1e-15:
        return math.hypot(px - x1, py - y1)
    t = max(0.0, min(1.0, ((px - x1) * dx + (py - y1) * dy) / l2))
    return math.hypot(px - (x1 + t * dx), py - (y1 + t * dy))


def compute_offline_ratslines(board: BoardModel) -> list[RatsnestLink]:
    """基于同网络走线/过孔/焊盘几何连通分组，对未连通组用 Prim MST 生成离线飞线。"""
    pads = board.pads
    tracks = board.tracks
    vias = board.vias

    uf = _UnionFind()
    pad_net: dict[int, str] = {}
    for i, p in enumerate(pads):
        uf.find(("p", i))
        if p.net:
            pad_net[i] = p.net
    for i, t in enumerate(tracks):
        uf.find(("t", i))
    for i, v in enumerate(vias):
        uf.find(("v", i))

    # 按网络分组处理，避免跨网络比较
    track_idx_by_net: dict[str, list[int]] = defaultdict(list)
    for ti, t in enumerate(tracks):
        if t.net:
            track_idx_by_net[t.net].append(ti)
    via_idx_by_net: dict[str, list[int]] = defaultdict(list)
    for vi, v in enumerate(vias):
        if v.net:
            via_idx_by_net[v.net].append(vi)
    pad_idx_by_net: dict[str, list[int]] = defaultdict(list)
    for pi, net in pad_net.items():
        pad_idx_by_net[net].append(pi)

    all_nets = set(track_idx_by_net) | set(via_idx_by_net) | set(pad_idx_by_net)
    for net in all_nets:
        t_idxs = track_idx_by_net.get(net, [])
        v_idxs = via_idx_by_net.get(net, [])
        p_idxs = pad_idx_by_net.get(net, [])

        # 走线-走线：端点间距 ≤ 2mil 或端点落在另一线段 2mil 内
        for ii, ti in enumerate(t_idxs):
            t1 = tracks[ti]
            for tj in t_idxs[ii + 1:]:
                t2 = tracks[tj]
                d_ee = min(
                    math.hypot(t1.x1 - t2.x1, t1.y1 - t2.y1),
                    math.hypot(t1.x1 - t2.x2, t1.y1 - t2.y2),
                    math.hypot(t1.x2 - t2.x1, t1.y2 - t2.y1),
                    math.hypot(t1.x2 - t2.x2, t1.y2 - t2.y2),
                )
                if d_ee <= 2.0:
                    uf.union(("t", ti), ("t", tj))
                    continue
                d_pt = min(
                    _pt_seg_dist(t1.x1, t1.y1, t2.x1, t2.y1, t2.x2, t2.y2),
                    _pt_seg_dist(t1.x2, t1.y2, t2.x1, t2.y1, t2.x2, t2.y2),
                    _pt_seg_dist(t2.x1, t2.y1, t1.x1, t1.y1, t1.x2, t1.y2),
                    _pt_seg_dist(t2.x2, t2.y2, t1.x1, t1.y1, t1.x2, t1.y2),
                )
                if d_pt <= 2.0:
                    uf.union(("t", ti), ("t", tj))

        # 走线-过孔
        for ti in t_idxs:
            t = tracks[ti]
            for vi in v_idxs:
                v = vias[vi]
                tol = (v.diameter or 24.0) / 2.0 + (t.width or 10.0) / 2.0
                if _pt_seg_dist(v.x, v.y, t.x1, t.y1, t.x2, t.y2) <= tol:
                    uf.union(("t", ti), ("v", vi))

        # 焊盘-走线 / 焊盘-过孔
        for pi in p_idxs:
            p = pads[pi]
            reach = max(p.width, p.height) / 2.0
            for ti in t_idxs:
                t = tracks[ti]
                tol = reach + (t.width or 10.0) / 2.0
                if _pt_seg_dist(p.x, p.y, t.x1, t.y1, t.x2, t.y2) <= tol:
                    uf.union(("p", pi), ("t", ti))
            for vi in v_idxs:
                v = vias[vi]
                tol = reach + (v.diameter or 24.0) / 2.0
                if math.hypot(p.x - v.x, p.y - v.y) <= tol:
                    uf.union(("p", pi), ("v", vi))

    # 收集每个网络的含焊盘连通组
    groups_by_net: dict[str, list[list[Pad]]] = defaultdict(list)
    tmp_groups: dict[tuple, list[Pad]] = defaultdict(list)
    for pi, net in pad_net.items():
        root = uf.find(("p", pi))
        tmp_groups[(net, root)].append(pads[pi])

    def pad_sort_key(p: Pad) -> tuple:
        return (p.refdes, p.number, p.x, p.y, p.primitive_id)

    for (net, _root), g_pads in tmp_groups.items():
        g_pads.sort(key=pad_sort_key)
        groups_by_net[net].append(g_pads)

    links: list[RatsnestLink] = []
    for net in sorted(groups_by_net):
        groups = groups_by_net[net]
        if len(groups) < 2:
            continue
        groups.sort(key=lambda gp: pad_sort_key(gp[0]))
        m = len(groups)

        # 组间最近焊盘对缓存：(i, j) i<j -> (dist, pad_i, pad_j)
        edge_cache: dict[tuple[int, int], tuple[float, Pad, Pad]] = {}

        def best_pair(i: int, j: int) -> tuple[float, Pad, Pad]:
            key = (i, j) if i < j else (j, i)
            cached = edge_cache.get(key)
            if cached is not None:
                return cached
            ga, gb = groups[key[0]], groups[key[1]]
            best: Optional[tuple[float, Pad, Pad]] = None
            for pa in ga:
                for pb in gb:
                    d = math.hypot(pa.x - pb.x, pa.y - pb.y)
                    if best is None or d < best[0]:
                        best = (d, pa, pb)
            assert best is not None
            edge_cache[key] = best
            return best

        # Prim MST：从 0 号组开始扩张连通集合
        in_tree = [False] * m
        in_tree[0] = True
        best_to_tree: list[Optional[tuple[float, Pad, Pad, int]]] = [None] * m
        for j in range(1, m):
            d, pa, pb = best_pair(0, j)
            best_to_tree[j] = (d, pa, pb, 0)

        added = 1
        while added < m:
            best_j = -1
            best_val: Optional[tuple] = None
            for j in range(1, m):
                if in_tree[j] or best_to_tree[j] is None:
                    continue
                d, pa, pb, _from = best_to_tree[j]
                cand_key = (d, j, pa.refdes, pa.number, pb.refdes, pb.number)
                if best_val is None or cand_key < best_val:
                    best_val = cand_key
                    best_j = j
            if best_j < 0:
                break
            in_tree[best_j] = True
            added += 1
            _d, pa, pb, _from = best_to_tree[best_j]  # type: ignore[misc]
            dist = math.hypot(pa.x - pb.x, pa.y - pb.y)
            link_id = f"offline-{net}-{best_j}-{pa.primitive_id}-{pb.primitive_id}"
            links.append(
                RatsnestLink(
                    primitive_id=link_id,
                    net=net,
                    start=(pa.x, pa.y),
                    end=(pb.x, pb.y),
                    start_id=pa.primitive_id,
                    end_id=pb.primitive_id,
                    start_label=f"{pa.refdes}.{pa.number}",
                    end_label=f"{pb.refdes}.{pb.number}",
                    length=dist,
                )
            )
            for j in range(1, m):
                if in_tree[j]:
                    continue
                d, pa2, pb2 = best_pair(best_j, j)
                cur = best_to_tree[j]
                if cur is None or d < cur[0]:
                    best_to_tree[j] = (d, pa2, pb2, best_j)

    links.sort(key=lambda l: (l.net, l.start, l.end, l.start_label, l.end_label))
    return links


def _fp_info(fp_docs: dict[str, Any]) -> tuple[dict, dict, dict]:
    """返回 (pads_by_oid, pads_by_num, title_by_uuid)。"""
    pads_by_oid: dict[str, dict[str, dict]] = {}
    pads_by_num: dict[str, dict[str, list[tuple[str, dict]]]] = {}
    titles: dict[str, str] = {}
    for uuid, d in fp_docs.items():
        by_oid: dict[str, dict] = {}
        by_num: dict[str, list[tuple[str, dict]]] = defaultdict(list)
        title = ""
        for rtype, oid, inn in alive_items(d):
            if rtype == "META" and not title:
                title = str(inn.get("title") or "")
            elif rtype == "PAD":
                by_oid[str(oid)] = inn
                by_num[str(inn.get("num"))].append((str(oid), inn))
        pads_by_oid[uuid] = by_oid
        pads_by_num[uuid] = dict(by_num)
        titles[uuid] = title
    return pads_by_oid, pads_by_num, titles


def parse_epcb2_text(text: str) -> BoardModel:
    """解析 .epcb2 文本为 BoardModel（不含在线 ratslines，由调用方按需生成）。"""
    docs = replay_documents(text) if text else []
    pcb_blocks = [d for d in docs if d.doc_type == "PCB"]
    fp_blocks = [d for d in docs if d.doc_type == "FOOTPRINT"]

    # 合并相同 uuid 的 FOOTPRINT 文档块
    fp_by_uuid: dict[str, list] = defaultdict(list)
    for d in fp_blocks:
        fp_by_uuid[d.uuid].append(d)
    fp_docs = {
        u: (bs[0] if len(bs) == 1 else merge_doc_blocks(bs))
        for u, bs in fp_by_uuid.items()
        if u
    }
    pads_by_oid, pads_by_num, fp_titles = _fp_info(fp_docs)
    device_metas = parse_device_metas(docs)

    board = BoardModel(name="PCB1")
    if not pcb_blocks:
        return board

    last_uuid = pcb_blocks[-1].uuid
    same_last = [b for b in pcb_blocks if b.uuid == last_uuid]
    pcb_doc = same_last[0] if len(same_last) == 1 else merge_doc_blocks(same_last)
    board.uuid = pcb_doc.uuid or ""

    items = alive_items(pcb_doc)
    attrs_by_parent: dict[str, dict[str, Any]] = defaultdict(dict)
    for rtype, _oid, inn in items:
        if rtype == "ATTR" and inn.get("parentId") is not None and inn.get("key") is not None:
            attrs_by_parent[str(inn.get("parentId"))][str(inn.get("key"))] = inn.get("value")

    # 板名 / 层叠 / 铜层列表
    copper_layers: set[int] = {1, 2}
    layer_names: dict[int, str] = {}
    for rtype, oid, inn in items:
        if rtype == "META" and inn.get("title"):
            board.name = str(inn.get("title"))
        elif rtype == "LAYER":
            lid_raw = inn.get("layerId")
            if lid_raw is None:
                try:
                    arr = json.loads(str(oid))
                    lid_raw = arr[1] if isinstance(arr, list) and len(arr) > 1 else None
                except Exception:
                    lid_raw = None
            if lid_raw is None:
                continue
            lid = int(_fnum(lid_raw, 0))
            ltype = str(inn.get("layerType") or "").upper()
            layer_names[lid] = str(inn.get("layerName") or ltype)
            if inn.get("use", True) and (lid in (1, 2) or (ltype == "SIGNAL" and lid >= 15)):
                copper_layers.add(lid)

    # 解析器件
    comp_rows: dict[str, tuple[str, float, float, float, int, str]] = {}
    comp_order: list[str] = []
    for rtype, oid, inn in items:
        if rtype != "COMPONENT":
            continue
        a = attrs_by_parent.get(oid, {})
        refdes = str(a.get("Designator") or oid)
        cx = _fnum(inn.get("x"))
        cy = _fnum(inn.get("y"))
        angle = _fnum(inn.get("angle"), 0.0)
        layer_id = int(_fnum(inn.get("layerId"), 1)) or 1
        fu = str(a.get("Footprint") or "")
        comp_rows[oid] = (refdes, cx, cy, angle, layer_id, fu)
        comp_order.append(oid)

        dev_uuid = str(a.get("Device") or "")
        dev_meta = device_metas.get(dev_uuid, {})
        fp_title = fp_titles.get(fu, "")
        fp_name = str(a.get("Supplier Footprint") or fp_title or "")
        board.components.append(
            ComponentInfo(
                refdes=refdes,
                value=str(dev_meta.get("Value") or a.get("Value") or ""),
                footprint_name=fp_name,
                lcsc=str(a.get("Supplier Part") or dev_meta.get("Supplier Part") or ""),
                mpn=str(a.get("Manufacturer Part") or dev_meta.get("Manufacturer Part") or ""),
                comp_id=oid,
                device_uuid=dev_uuid,
                pcb_x=cx,
                pcb_y=cy,
                pcb_rotation=angle,
                pcb_layer=layer_id,
                attrs={str(k): str(v) for k, v in a.items() if v is not None},
            )
        )

    # PAD_NET 映射与焊盘生成
    pad_net_rows: list[tuple[str, str, str, str]] = []  # (cid, pnum, prim, net)
    for rtype, oid, inn in items:
        if rtype != "PAD_NET":
            continue
        try:
            arr = json.loads(oid)
        except (ValueError, TypeError):
            continue
        if not isinstance(arr, list) or len(arr) < 3 or arr[0] != "PAD_NET":
            continue
        cid = str(arr[1])
        pnum = str(arr[2])
        prim = str(arr[3]) if len(arr) >= 4 else ""
        net = str(inn.get("padNet") or "")
        pad_net_rows.append((cid, pnum, prim, net))

    used_fp_pad_oids: dict[str, set[str]] = defaultdict(set)
    pads: list[Pad] = []

    for cid, pnum, prim, net in pad_net_rows:
        cinfo = comp_rows.get(cid)
        if cinfo is None:
            continue
        refdes, cx, cy, angle, layer_id, fu = cinfo
        pinn = pads_by_oid.get(fu, {}).get(prim) if prim else None
        matched_oid = prim if pinn is not None else ""
        if pinn is None:
            # 兜底：按 padNum 找该元件尚未占用的封装 PAD
            for cand_oid, cand_inn in pads_by_num.get(fu, {}).get(pnum, []):
                if cand_oid not in used_fp_pad_oids[cid]:
                    pinn = cand_inn
                    matched_oid = cand_oid
                    break
        if pinn is None:
            continue
        used_fp_pad_oids[cid].add(matched_oid)
        pad = _make_pad(matched_oid, f"{cid}:{pnum}:{prim or matched_oid}", pnum, net, pinn, refdes, cid, layer_id)
        pad.x, pad.y = _transform_pad_local(pad.x, pad.y, cx, cy, angle, layer_id)
        pads.append(pad)

    # 补齐没有 PAD_NET 记录但实际存在的封装焊盘（如机械孔或精简测试文件）
    for cid in comp_order:
        refdes, cx, cy, angle, layer_id, fu = comp_rows[cid]
        seen_oids = used_fp_pad_oids.get(cid, set())
        for pad_oid, pinn in sorted(
            ((o, inn) for olist in pads_by_num.get(fu, {}).values() for o, inn in olist),
            key=lambda x: x[0],
        ):
            if pad_oid in seen_oids:
                continue
            pnum = str(pinn.get("num") or "")
            net = str(pinn.get("netName") or "")
            pad = _make_pad(pad_oid, f"{cid}:{pnum}:{pad_oid}", pnum, net, pinn, refdes, cid, layer_id)
            pad.x, pad.y = _transform_pad_local(pad.x, pad.y, cx, cy, angle, layer_id)
            pads.append(pad)

    board.pads = pads

    # 走线、过孔
    for rtype, oid, inn in items:
        if rtype == "LINE":
            lid = int(_fnum(inn.get("layerId"), 1)) or 1
            copper_layers.add(lid)
            board.tracks.append(
                Track(
                    primitive_id=str(oid),
                    net=str(inn.get("netName") or ""),
                    layer=lid,
                    x1=_fnum(inn.get("startX")),
                    y1=_fnum(inn.get("startY")),
                    x2=_fnum(inn.get("endX")),
                    y2=_fnum(inn.get("endY")),
                    width=_fnum(inn.get("width"), 10.0) or 10.0,
                )
            )
        elif rtype == "VIA":
            board.vias.append(
                Via(
                    primitive_id=str(oid),
                    net=str(inn.get("netName") or ""),
                    x=_fnum(inn.get("centerX")),
                    y=_fnum(inn.get("centerY")),
                    diameter=_fnum(inn.get("viaDiameter"), 24.0) or 24.0,
                    hole_diameter=_fnum(inn.get("holeDiameter"), 12.0) or 12.0,
                )
            )

    board.layers = sorted(copper_layers)
    board.stackup = {
        "layer_count": len(board.layers),
        "layer_names": {str(k): v for k, v in sorted(layer_names.items()) if k in board.layers},
    }

    # 板框（layerId==11 或 polyType=='BOARD_OUTLINE'）
    outline_lists: list[list[tuple[float, float]]] = []
    for rtype, _oid, inn in items:
        if rtype != "POLY":
            continue
        lid = inn.get("layerId")
        if lid != 11 and str(inn.get("polyType") or "").upper() != "BOARD_OUTLINE":
            continue
        subs = _normalize_subpaths(inn.get("path"))
        sub_pts = [pts for pts in (_subpath_points(sp) for sp in subs) if pts]
        if not sub_pts:
            continue
        # 取面积最大的子路径作为该 POLY 的外轮廓
        best = max(sub_pts, key=lambda ps: _bbox_area(_bbox_of_points(ps)))
        outline_lists.append(best)

    if outline_lists:
        if len(outline_lists) == 1:
            outline = list(outline_lists[0])
        else:
            outline = _convex_hull([p for lst in outline_lists for p in lst])
        # 若板框与焊盘分布完全不相交，尝试修正 Y 符号（R 锚点翻转优先，其次全局 -Y）
        ref_pts = [(p.x, p.y) for p in pads]
        if not ref_pts:
            ref_pts = [(t.x1, t.y1) for t in board.tracks] + [(t.x2, t.y2) for t in board.tracks]
        pb = _bbox_of_points(ref_pts)
        ob = _bbox_of_points(outline)
        if pb and ob and not _boxes_intersect(ob, pb):
            # 候选 1：绕上边界 y_max 翻转高度方向（对应 'R' 向 +Y 延伸）；
            # 候选 2：整体 y 坐标取反。
            candidates: list[list[tuple[float, float]]] = []
            if outline:
                ymax = max(y for _, y in outline)
                candidates.append([(x, 2.0 * ymax - y) for x, y in outline])
                candidates.append([(x, -y) for x, y in outline])
            for cand in candidates:
                cb = _bbox_of_points(cand)
                if cb and _boxes_intersect(cb, pb):
                    outline = cand
                    break
        board.outline = outline

    # 禁走区 REGION
    for rtype, _oid, inn in items:
        if rtype != "REGION":
            continue
        pt = inn.get("prohibitType")
        pt_list = pt if isinstance(pt, list) else ([pt] if pt is not None else [])
        if not any("TRACK" in str(x).upper() for x in pt_list):
            continue
        bb = path_bbox(inn.get("path"))
        if bb is None:
            continue
        layer_val = inn.get("layerId")
        layer_int = int(_fnum(layer_val)) if layer_val is not None else None
        board.keepouts.append(
            KeepoutZone(
                name=str(inn.get("name") or "PROHIBIT"),
                x1=bb[0],
                y1=bb[1],
                x2=bb[2],
                y2=bb[3],
                reason="TRACK 禁走区",
                layer=layer_int,
                source="epcb2.REGION",
            )
        )

    # bbox：板框与所有焊盘的并集（保证非零正面积）
    all_bbox_pts = list(board.outline) + [(p.x, p.y) for p in board.pads]
    if not all_bbox_pts:
        all_bbox_pts = [(t.x1, t.y1) for t in board.tracks] + [(t.x2, t.y2) for t in board.tracks]
    bb = _bbox_of_points(all_bbox_pts)
    if bb is not None:
        x1, y1, x2, y2 = bb
        if x2 - x1 <= 0:
            x1, x2 = x1 - 0.5, x2 + 0.5
        if y2 - y1 <= 0:
            y1, y2 = y1 - 0.5, y2 + 0.5
        board.bbox = (x1, y1, x2, y2)

    return board
