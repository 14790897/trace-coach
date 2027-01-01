"""原理图页面（.esch2 SCH_PAGE）解析：元件、符号引脚变换、导线与标签连通性。"""
from __future__ import annotations

import math
from collections import defaultdict
from typing import Any

from tracecoach.model import ComponentInfo, PinInfo

from .logdoc import alive_items, merge_doc_blocks, replay_documents
from .symbols import parse_device_metas, parse_symbols

# 连通性判定容差（原理图单位，1 单位 = 10 mil）
_CONTACT_EPS = 0.05
_BUCKET = 25.0
_AUTO_NET_PREFIX = "N$"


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


def transform_point(
    px: float, py: float, cx: float, cy: float, rotation: float, mirror: bool
) -> tuple[float, float]:
    """符号局部坐标变换到原理图页面坐标（Y 向上，逆时针角度，mirror 沿局部 X 镜像）。"""
    lx = -float(px) if mirror else float(px)
    ly = float(py)
    rad = math.radians(float(rotation or 0.0))
    c, s = math.cos(rad), math.sin(rad)
    ax = cx + lx * c - ly * s
    ay = cy + lx * s + ly * c
    return (_r4(ax), _r4(ay))


class _UnionFind:
    """轻量并查集（路径压缩）。"""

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
    t = ((px - x1) * dx + (py - y1) * dy) / l2
    if t < 0.0:
        t = 0.0
    elif t > 1.0:
        t = 1.0
    return math.hypot(px - (x1 + t * dx), py - (y1 + t * dy))


def _build_attr_map(attrs: list[tuple[str, str, dict]]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = defaultdict(dict)
    for _, oid, inn in attrs:
        pid = inn.get("parentId")
        key = inn.get("key")
        if pid is None or key is None:
            continue
        out[str(pid)][str(key)] = inn.get("value")
    return dict(out)


def _pt_node(x: float, y: float) -> tuple:
    return ("PT", round(x, 3), round(y, 3))


def _net_anchor(net: str) -> tuple:
    return ("NET_ANCHOR", net)


def _select_symbol_pins(sym_pins: list[dict], part_id: Any) -> list[dict]:
    """优先匹配 partId 的符号引脚，为空时取全部 PIN。"""
    if part_id is not None:
        matched = [p for p in sym_pins if p.get("partId") == part_id]
        if matched:
            return matched
    return list(sym_pins)


def _symbol_part_pins(
    symbols: dict, sym_uuid: str, part_id: Any, cx: float, cy: float, rot: float, mirror: bool
) -> list[tuple[str, str, float, float, str]]:
    """返回 [(pin_num, pin_name, wx, wy, pin_elem_id), ...]。"""
    sym = symbols.get(sym_uuid)
    sym_pins = sym.get("pins", []) if sym else []
    chosen = _select_symbol_pins(sym_pins, part_id)
    out = []
    for p in chosen:
        wx, wy = transform_point(p["x"], p["y"], cx, cy, rot, mirror)
        num = str(p.get("num") or "")
        name = str(p.get("name") or "")
        if not num:
            num = name or str(p.get("id") or "")
        out.append((num, name, wx, wy, str(p.get("id") or "")))
    return out


def _footprint_name(a: dict[str, Any], dev_meta: dict[str, Any]) -> str:
    cand = a.get("Supplier Footprint") or dev_meta.get("Supplier Footprint")
    if cand:
        return str(cand)
    cand2 = a.get("Footprint") or dev_meta.get("Footprint")
    return str(cand2) if cand2 is not None else ""


def _connectivity(
    segs: list[tuple[float, float, float, float, str]],
    device_pins: list[tuple[str, float, float, bool]],
    flag_tips: list[tuple[float, float, str]],
    wire_nets: dict[str, list[str]],
    root_labels: list[tuple[float, float, str]],
) -> tuple[dict[str, list[str]], dict[str, str]]:
    """用并查集 + 空间哈希网格计算连通组并命名。

    segs: (x1, y1, x2, y2, wire_id)
    device_pins: (refpin, wx, wy, is_nc)
    flag_tips: (wx, wy, net_name)
    wire_nets: wire_id -> [net_name, ...]
    root_labels: 悬浮 _NETLABEL_ 标签 (x, y, net_name)
    返回 (nets, pin_to_net)。
    """
    uf = _UnionFind()
    grid: dict[tuple[int, int], list[int]] = defaultdict(list)
    seg_nodes: list[tuple[tuple, tuple]] = []

    for i, (x1, y1, x2, y2, _wid) in enumerate(segs):
        na, nb = _pt_node(x1, y1), _pt_node(x2, y2)
        seg_nodes.append((na, nb))
        uf.union(na, nb)
        bx0 = math.floor((min(x1, x2) - _CONTACT_EPS) / _BUCKET)
        bx1 = math.floor((max(x1, x2) + _CONTACT_EPS) / _BUCKET)
        by0 = math.floor((min(y1, y2) - _CONTACT_EPS) / _BUCKET)
        by1 = math.floor((max(y1, y2) + _CONTACT_EPS) / _BUCKET)
        for bx in range(bx0, bx1 + 1):
            for by in range(by0, by1 + 1):
                grid[(bx, by)].append(i)

    # 收集关键点（引脚尖、电源脚尖、线段端点、标签点），统一并到所落线段
    key_points: dict[Any, tuple[float, float]] = {}

    def add_key(node: Any, x: float, y: float) -> None:
        if node not in key_points:
            key_points[node] = (x, y)

    for x1, y1, x2, y2, _ in segs:
        add_key(_pt_node(x1, y1), x1, y1)
        add_key(_pt_node(x2, y2), x2, y2)
    for _refpin, wx, wy, is_nc in device_pins:
        if not is_nc:
            add_key(_pt_node(wx, wy), wx, wy)
    for fx, fy, _net in flag_tips:
        add_key(_pt_node(fx, fy), fx, fy)
    for lx, ly, _net in root_labels:
        add_key(_pt_node(lx, ly), lx, ly)

    for node, (px, py) in key_points.items():
        bx0 = math.floor((px - _CONTACT_EPS) / _BUCKET)
        bx1 = math.floor((px + _CONTACT_EPS) / _BUCKET)
        by0 = math.floor((py - _CONTACT_EPS) / _BUCKET)
        by1 = math.floor((py + _CONTACT_EPS) / _BUCKET)
        cand: set[int] = set()
        for bx in range(bx0, bx1 + 1):
            for by in range(by0, by1 + 1):
                cand.update(grid.get((bx, by), ()))
        for idx in cand:
            x1, y1, x2, y2, _ = segs[idx]
            if _pt_seg_dist(px, py, x1, y1, x2, y2) < _CONTACT_EPS:
                uf.union(node, seg_nodes[idx][0])

    # 同名非空网络锚点合并（导线 NET 属性 + 电源/端口 Global Net Name + _NETLABEL_）
    named_anchors: dict[str, tuple] = {}

    def anchor_for(net: str) -> tuple:
        a = named_anchors.get(net)
        if a is None:
            a = _net_anchor(net)
            named_anchors[net] = a
            uf.find(a)
        return a

    wid_to_idx: dict[str, list[int]] = defaultdict(list)
    for i, seg in enumerate(segs):
        wid_to_idx[seg[4]].append(i)

    for wid, nets_for_wire in wire_nets.items():
        for net in nets_for_wire:
            if not net:
                continue
            a = anchor_for(net)
            for idx in wid_to_idx.get(wid, ()):
                uf.union(seg_nodes[idx][0], a)

    for fx, fy, net in flag_tips:
        if net:
            uf.union(_pt_node(fx, fy), anchor_for(net))

    for lx, ly, net in root_labels:
        if net:
            uf.union(_pt_node(lx, ly), anchor_for(net))

    # 汇总每个连通组根节点对应的显式命名集合
    root_names: dict[Any, set[str]] = defaultdict(set)
    for net, a in named_anchors.items():
        root_names[uf.find(a)].add(net)

    # 汇总各连通组的器件引脚
    group_pins: dict[Any, list[str]] = defaultdict(list)
    for refpin, wx, wy, is_nc in device_pins:
        node = ("NC_PIN", refpin, round(wx, 3), round(wy, 3)) if is_nc else _pt_node(wx, wy)
        group_pins[uf.find(node)].append(refpin)

    pin_to_net: dict[str, str] = {}
    merged_nets: dict[str, list[str]] = defaultdict(list)

    for root in sorted(group_pins.keys(), key=repr):
        pins = sorted(set(group_pins[root]))
        names = root_names.get(root)
        net_name = sorted(names)[0] if names else (_AUTO_NET_PREFIX + pins[0])
        for rp in pins:
            pin_to_net[rp] = net_name
        merged_nets[net_name].extend(pins)

    nets = {k: sorted(set(v)) for k, v in sorted(merged_nets.items())}
    return nets, pin_to_net


def _power_flag_net(a: dict[str, Any], sym: dict | None) -> str:
    """识别电源/地符号与网络端口的网络名：优先 Global Net Name，缺失时回退 Name。

    排除图框 Drawing-Symbol（META docType=20）等无电气属性器件。
    """
    sym = sym or {}
    stitle = str(sym.get("title") or "")
    sdt = sym.get("doc_type")
    tags = sym.get("tags") or []
    if sdt == 20 or stitle.startswith("Drawing-Symbol"):
        return ""
    gnn = a.get("Global Net Name")
    if gnn is not None and str(gnn).strip():
        return str(gnn).strip()
    des = a.get("Designator")
    if des is not None and str(des).strip():
        return ""
    name = a.get("Name")
    name_s = str(name).strip() if name is not None else ""
    if not name_s:
        return ""
    is_power_meta = sdt in (8, 18, 19) or any(str(t) in ("特殊器件", "网络标识", "Power") for t in tags)
    if is_power_meta or stitle.startswith(("Power-", "Ground-", "PORT")):
        return name_s
    return ""


def parse_esch2_text(text: str, cross_page_labels: bool = True) -> dict:
    """解析单个 .esch2 原理图页文本，提取器件、网络、引脚映射与电源旗标。"""
    empty = {
        "components": [],
        "pin_to_net": {},
        "nets": {},
        "flag_points": [],
        "power_flags": [],
    }
    if not text or not text.strip():
        return empty

    docs = replay_documents(text)
    page_blocks = [d for d in docs if d.doc_type == "SCH_PAGE"]
    if not page_blocks:
        return empty

    page_doc = page_blocks[0] if len(page_blocks) == 1 else merge_doc_blocks(page_blocks)
    symbols = parse_symbols(docs)
    device_metas = parse_device_metas(docs)

    items = alive_items(page_doc)
    attrs = [it for it in items if it[0] == "ATTR"]
    attr_map = _build_attr_map(attrs)

    # NO_CONNECT 的 parentId 形如 "<compId>-<pinElemId>"
    nc_keys: set[str] = set()
    for _, _, inn in attrs:
        if inn.get("key") == "NO_CONNECT" and inn.get("parentId") is not None:
            val = inn.get("value")
            if val is not False and str(val).lower() not in ("no", "false", "0"):
                nc_keys.add(str(inn.get("parentId")))

    wire_ids: set[str] = set()
    all_wire_record_ids: set[str] = set()
    for rtype, oid, _inn in items:
        if rtype == "WIRE":
            all_wire_record_ids.add(oid)
            wire_ids.add(oid)

    segs: list[tuple[float, float, float, float, str]] = []
    for rtype, _oid, inn in items:
        if rtype != "LINE":
            continue
        wid = str(inn.get("lineGroup") or "")
        # 导线段的 lineGroup 必须指向活 WIRE（实测客户端删除 WIRE 后会残留孤儿 LINE 记录，必须剔除）；
        # 仅在整个文档完全没有 WIRE 记录（极简构造文本）时才放行独立 LINE。
        if all_wire_record_ids and wid not in wire_ids:
            continue
        x1, y1, x2, y2 = (_fnum(inn.get(k)) for k in ("startX", "startY", "endX", "endY"))
        segs.append((x1, y1, x2, y2, wid))

    # 导线 NET 命名（一条导线可能有多个 NET 属性，全部收集）
    wire_nets: dict[str, list[str]] = defaultdict(list)
    root_labels: list[tuple[float, float, str]] = []
    for _, _, inn in attrs:
        key = inn.get("key")
        val = inn.get("value")
        if key not in ("NET", "_NETLABEL_"):
            continue
        if val is None or str(val).strip() == "":
            continue
        net = str(val).strip()
        pid = str(inn.get("parentId") or "")
        if pid in wire_ids and key == "NET":
            if net not in wire_nets[pid]:
                wire_nets[pid].append(net)
        elif key == "_NETLABEL_" and pid not in wire_ids:
            if inn.get("x") is not None and inn.get("y") is not None:
                root_labels.append((_fnum(inn.get("x")), _fnum(inn.get("y")), net))
        elif key == "_NETLABEL_" and pid in wire_ids:
            if net not in wire_nets[pid]:
                wire_nets[pid].append(net)

    components: list[ComponentInfo] = []
    power_flags: list[dict] = []
    flag_points: list[tuple] = []
    device_pins: list[tuple[str, float, float, bool]] = []
    flag_tips: list[tuple[float, float, str]] = []

    comp_items = [it for it in items if it[0] == "COMPONENT"]
    for _, oid, inn in comp_items:
        a = attr_map.get(oid, {})
        sym_uuid = str(a.get("Symbol") or "")
        dev_uuid = str(a.get("Device") or "")
        dev_meta = device_metas.get(dev_uuid, {})
        cx = _fnum(inn.get("x"))
        cy = _fnum(inn.get("y"))
        rot = _fnum(inn.get("rotation"))
        mirror = bool(inn.get("isMirror"))
        part_id = inn.get("partId")

        tpins = _symbol_part_pins(symbols, sym_uuid, part_id, cx, cy, rot, mirror)
        flag_net = _power_flag_net(a, symbols.get(sym_uuid))

        if flag_net:
            # 电源符号 / 地符号 / 网络端口：引脚尖即电气连接点
            if tpins:
                tips = [(t[2], t[3]) for t in tpins]
            else:
                tips = [(_r4(cx), _r4(cy))]
            for tx, ty in tips:
                flag_points.append((tx, ty))
                flag_tips.append((tx, ty, flag_net))
            power_flags.append({"net": flag_net, "x": tips[0][0], "y": tips[0][1]})
            continue

        des_raw = a.get("Designator")
        des = str(des_raw).strip() if des_raw is not None else ""
        if not des:
            # 图框等非电气器件跳过
            continue

        value = a.get("Value")
        if value is None:
            value = dev_meta.get("Value")
        value_str = str(value) if value is not None else ""

        pins_info: list[PinInfo] = []
        for num_s, name_s, wx, wy, pin_id in tpins:
            is_nc = f"{oid}-{pin_id}" in nc_keys
            pins_info.append(
                PinInfo(
                    designator=des,
                    pin_number=num_s,
                    pin_name=name_s,
                    net="",
                    sch_x=wx,
                    sch_y=wy,
                )
            )
            device_pins.append((f"{des}.{num_s}", wx, wy, is_nc))

        attrs_str = {str(k): str(v) for k, v in a.items() if v is not None}
        comp = ComponentInfo(
            refdes=des,
            value=value_str,
            footprint_name=_footprint_name(a, dev_meta),
            lcsc=str(a.get("Supplier Part") or dev_meta.get("Supplier Part") or ""),
            mpn=str(a.get("Manufacturer Part") or dev_meta.get("Manufacturer Part") or ""),
            comp_id=oid,
            symbol_uuid=sym_uuid,
            device_uuid=dev_uuid,
            sch_x=cx,
            sch_y=cy,
            sch_rotation=rot,
            sch_mirror=mirror,
            pins=pins_info,
            attrs=attrs_str,
        )
        components.append(comp)

    nets, pin_to_net = _connectivity(segs, device_pins, flag_tips, dict(wire_nets), root_labels)

    for comp in components:
        for pin in comp.pins:
            pin.net = pin_to_net.get(f"{comp.refdes}.{pin.pin_number}", "")

    return {
        "components": components,
        "pin_to_net": pin_to_net,
        "nets": nets,
        "flag_points": flag_points,
        "power_flags": power_flags,
    }
