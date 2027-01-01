"""加载 EasyEDA Pro 文件夹格式工程（.eprj3 + sch/*.esch2 + pcb/*.epcb2）为 ProjectModel。"""
from __future__ import annotations

import glob
import json
import os
from collections import defaultdict
from typing import Any

from tracecoach.model import ComponentInfo, PinInfo, ProjectModel

from .pcb_source import compute_offline_ratslines, parse_epcb2_text
from .schematic import parse_esch2_text
from .topology import analyze_topology

_AUTO_PREFIX = "N$"


def _resolve_index_file(eprj3_path: str) -> tuple[str, str]:
    """返回 (index_file_abs, root_dir_abs)，路径无效时抛带中文说明的 FileNotFoundError。"""
    if not eprj3_path or not str(eprj3_path).strip():
        raise FileNotFoundError("未提供 .eprj3 工程路径（路径为空）")
    p = os.path.abspath(str(eprj3_path))
    if os.path.isdir(p):
        cands = sorted(glob.glob(os.path.join(p, "*.eprj3")))
        if not cands:
            raise FileNotFoundError(
                f"目录 {p} 下找不到 *.eprj3 工程索引文件；请确认这是嘉立创EDA 文件夹格式工程目录（而非单个 .eprj/.epro 文件）。"
            )
        if len(cands) > 1:
            base_stem = os.path.basename(p.rstrip(os.sep))
            preferred = [c for c in cands if os.path.splitext(os.path.basename(c))[0] == base_stem]
            index_file = preferred[0] if preferred else cands[0]
        else:
            index_file = cands[0]
        return index_file, p
    if os.path.isfile(p):
        return p, os.path.dirname(p)
    raise FileNotFoundError(f"找不到工程路径：{p}（请传入 *.eprj3 文件或包含它的工程目录）")


def _profile_items(obj: Any) -> list[tuple[str, dict]]:
    """profile 子表（dict 或 list 形式）统一转成 [(key, value_dict), ...]。"""
    if isinstance(obj, dict):
        return [(str(k), v) for k, v in obj.items() if isinstance(v, dict)]
    if isinstance(obj, list):
        out = []
        for i, v in enumerate(obj):
            if isinstance(v, dict):
                out.append((str(v.get("uuid") or i), v))
        return out
    return []


def _cross_page_flag(index: dict) -> bool:
    try:
        data = index["config"]["settings"]["UNIVERSAL"]["data"]
        val = data.get("netLabelCrossPageConnection", True)
        if isinstance(val, str):
            return val.lower() not in ("false", "no", "0", "")
        return bool(val)
    except (KeyError, TypeError):
        return True


def _locate_sheet_files(root: str, index: dict) -> list[str]:
    """按 profile 定位各 sheet 的 .esch2 路径，找不到时回退 glob('sch/**/*.esch2')。"""
    profile = index.get("profile") or {}
    if not isinstance(profile, dict):
        profile = {}
    sch_name_by_uuid: dict[str, str] = {}
    for k, s in _profile_items(profile.get("schematics")):
        name = str(s.get("name") or "")
        uid = str(s.get("uuid") or k)
        if name:
            sch_name_by_uuid[uid] = name

    sheets = _profile_items(profile.get("sheets"))
    sheets.sort(key=lambda kv: (kv[1].get("zIndex") or 0, str(kv[1].get("title") or kv[0])))

    def all_sch_glob() -> list[str]:
        return sorted(glob.glob(os.path.join(root, "sch", "**", "*.esch2"), recursive=True))

    resolved: list[str] = []
    need_glob_cache = None

    for _k, s in sheets:
        title = str(s.get("title") or "")
        sch_uid = str(s.get("schematic_uuid") or "")
        sch_name = sch_name_by_uuid.get(sch_uid, "")
        found = ""
        if title and sch_name:
            cand = os.path.join(root, "sch", sch_name, f"{title}.esch2")
            if os.path.isfile(cand):
                found = cand
        if not found and title:
            if need_glob_cache is None:
                need_glob_cache = all_sch_glob()
            matches = [
                f for f in need_glob_cache
                if os.path.splitext(os.path.basename(f))[0] == title
                and (not sch_name or os.path.basename(os.path.dirname(f)) == sch_name)
            ]
            if not matches:
                matches = [f for f in need_glob_cache if os.path.splitext(os.path.basename(f))[0] == title]
            if matches:
                found = matches[0]
        if not found and sch_name:
            sub = sorted(glob.glob(os.path.join(root, "sch", sch_name, "*.esch2")))
            if len(sub) == 1:
                found = sub[0]
        if found and os.path.isfile(found):
            resolved.append(found)

    if not resolved:
        resolved = all_sch_glob()

    # 去重保持顺序
    seen: set[str] = set()
    out: list[str] = []
    for f in resolved:
        key = os.path.normcase(os.path.abspath(f))
        if key not in seen and os.path.isfile(f):
            seen.add(key)
            out.append(os.path.abspath(f))
    return out


class _GroupUnion:
    """跨页连通组并查集（整数下标）。"""

    def __init__(self, n: int) -> None:
        self.p = list(range(n))

    def find(self, i: int) -> int:
        while self.p[i] != i:
            self.p[i] = self.p[self.p[i]]
            i = self.p[i]
        return i

    def union(self, a: int, b: int) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.p[ra] = rb


def _merge_components_into(comp_map: dict[str, ComponentInfo], comp_list: list[ComponentInfo], new_comps: list[ComponentInfo]) -> None:
    for c in new_comps:
        if not c.refdes:
            continue
        if c.refdes not in comp_map:
            comp_map[c.refdes] = c
            comp_list.append(c)
            continue
        dst = comp_map[c.refdes]
        for attr in ("value", "footprint_name", "lcsc", "mpn", "symbol_uuid", "device_uuid"):
            if not getattr(dst, attr) and getattr(c, attr):
                setattr(dst, attr, getattr(c, attr))
        for k, v in c.attrs.items():
            if k not in dst.attrs or dst.attrs[k] in ("", None):
                dst.attrs[k] = v
        existing_nums = {str(p.pin_number) for p in dst.pins}
        for p in c.pins:
            if str(p.pin_number) not in existing_nums:
                dst.pins.append(
                    PinInfo(
                        designator=p.designator,
                        pin_number=p.pin_number,
                        pin_name=p.pin_name,
                        net=p.net,
                        sch_x=p.sch_x,
                        sch_y=p.sch_y,
                    )
                )
                existing_nums.add(str(p.pin_number))


def _merge_nets_across_pages(page_results: list[dict]) -> tuple[dict[str, list[str]], dict[str, str]]:
    """合并各图页网络：同名非 N$ 网络与共享同一 REF.PIN 的组跨页合并。"""
    nodes: list[tuple[int, str]] = []
    node_pins: list[list[str]] = []
    name_to_first_node: dict[str, int] = {}
    pin_to_first_node: dict[str, int] = {}
    edges: list[tuple[int, int]] = []

    for page_idx, res in enumerate(page_results):
        for local_name, pins in (res.get("nets") or {}).items():
            idx = len(nodes)
            nodes.append((page_idx, str(local_name)))
            p_list = [str(p) for p in pins]
            node_pins.append(p_list)

            if local_name and not str(local_name).startswith(_AUTO_PREFIX):
                if local_name in name_to_first_node:
                    edges.append((idx, name_to_first_node[local_name]))
                else:
                    name_to_first_node[local_name] = idx

            for rp in p_list:
                if rp in pin_to_first_node:
                    edges.append((idx, pin_to_first_node[rp]))
                else:
                    pin_to_first_node[rp] = idx

    uf = _GroupUnion(len(nodes))
    for a, b in edges:
        uf.union(a, b)

    grouped_nodes: dict[int, list[int]] = defaultdict(list)
    for i in range(len(nodes)):
        grouped_nodes[uf.find(i)].append(i)

    out_nets: dict[str, list[str]] = {}
    out_pin_to_net: dict[str, str] = {}
    for root in sorted(grouped_nodes):
        idxs = grouped_nodes[root]
        names = {nodes[i][1] for i in idxs if nodes[i][1]}
        real_names = sorted(n for n in names if not n.startswith(_AUTO_PREFIX))
        auto_names = sorted(n for n in names if n.startswith(_AUTO_PREFIX))
        if real_names:
            canonical = real_names[0]
        elif auto_names:
            canonical = auto_names[0]
        else:
            continue
        pins: set[str] = set()
        for i in idxs:
            pins.update(node_pins[i])
        pin_list = sorted(pins)
        out_nets[canonical] = pin_list
        for rp in pin_list:
            out_pin_to_net[rp] = canonical

    return out_nets, out_pin_to_net


def load_project(
    eprj3_path: str, include_pcb: bool = True, compute_ratslines: bool = True
) -> ProjectModel:
    """加载 .eprj3 文件夹工程为 ProjectModel。

    Args:
        eprj3_path: .eprj3 索引文件路径，或包含唯一 *.eprj3 的工程目录路径。
        include_pcb: 是否解析 pcb/*.epcb2。
        compute_ratslines: 是否对离线未布通网络计算 MST 飞线并填入 board.ratslines。
    """
    index_file, root = _resolve_index_file(eprj3_path)
    try:
        with open(index_file, "r", encoding="utf-8-sig") as f:
            index = json.load(f)
    except json.JSONDecodeError as exc:
        raise ValueError(f"工程索引文件 {index_file} 不是合法 JSON：{exc}") from exc
    if not isinstance(index, dict):
        raise ValueError(f"工程索引文件 {index_file} 顶层不是 JSON 对象")

    cross_page = _cross_page_flag(index)
    project_name = str(index.get("name") or os.path.splitext(os.path.basename(index_file))[0])
    model = ProjectModel(
        path=root,
        name=project_name,
        cross_page_labels=cross_page,
    )

    # 解析并合并原理图页
    sheet_files = _locate_sheet_files(root, index)
    page_results: list[dict] = []
    comp_map: dict[str, ComponentInfo] = {}
    comp_list: list[ComponentInfo] = []
    for sf in sheet_files:
        with open(sf, "r", encoding="utf-8-sig", errors="replace") as f:
            text = f.read()
        res = parse_esch2_text(text, cross_page_labels=cross_page)
        page_results.append(res)
        _merge_components_into(comp_map, comp_list, res.get("components") or [])

    nets, pin_to_net = _merge_nets_across_pages(page_results)
    model.components = comp_list
    model.nets = nets
    model.pin_to_net = pin_to_net

    for c in model.components:
        for p in c.pins:
            p.net = model.pin_to_net.get(f"{c.refdes}.{p.pin_number}", p.net or "")

    # 原理图引脚名称索引，用于回填 PCB 焊盘 pin_name
    pin_name_lookup: dict[tuple[str, str], str] = {}
    for c in model.components:
        for p in c.pins:
            pin_name_lookup[(c.refdes, str(p.pin_number))] = p.pin_name

    boards = []
    if include_pcb:
        pcb_files = sorted(glob.glob(os.path.join(root, "pcb", "*.epcb2")))
        if not pcb_files:
            pcb_files = sorted(glob.glob(os.path.join(root, "pcb", "**", "*.epcb2"), recursive=True))
        for pf in pcb_files:
            with open(pf, "r", encoding="utf-8-sig", errors="replace") as f:
                ptext = f.read()
            board = parse_epcb2_text(ptext)
            b_comp_ref = {bc.comp_id: bc.refdes for bc in board.components}
            for pad in board.pads:
                if not pad.refdes and pad.component_id in b_comp_ref:
                    pad.refdes = b_comp_ref[pad.component_id]
                pn = pin_name_lookup.get((pad.refdes, str(pad.number)))
                if pn:
                    pad.pin_name = pn
                if not pad.net and f"{pad.refdes}.{pad.number}" in model.pin_to_net:
                    pad.net = model.pin_to_net[f"{pad.refdes}.{pad.number}"]
            if not board.ratslines and compute_ratslines:
                board.ratslines = compute_offline_ratslines(board)
            boards.append(board)
    model.boards = boards

    model.topology = analyze_topology(
        model.components,
        model.pin_to_net,
        model.nets,
        model.boards[0] if model.boards else None,
    )
    model.meta = {
        "eprj3_file": index_file,
        "root": root,
        "sheet_files": sheet_files,
        "schematic_pages": len(page_results),
        "board_count": len(model.boards),
    }
    return model
