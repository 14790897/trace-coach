"""TraceCoach CLI 与 Web UI 共用的纯离线辅助函数（仅标准库）。

包含：工程离线摘要汇总、飞线摘要格式化、默认目标选择、离线指导生成与中文排版。
不连接嘉立创客户端，不发起网络请求。
"""
from __future__ import annotations

import math
from typing import Any, Optional

from tracecoach.eprj3.project import load_project
from tracecoach.guidance.coach import Coach
from tracecoach.guidance.rules import local_strategy
from tracecoach.model import (
    BoardModel,
    ProjectModel,
    RatsnestLink,
    SelectedTarget,
    TopologyInfo,
    to_plain,
)
from tracecoach.pcb.roles import ROLE_LABELS, classify_net


def _pt2(pt: Any) -> list[float]:
    try:
        return [round(float(pt[0]), 2), round(float(pt[1]), 2)]
    except (TypeError, ValueError, IndexError):
        return [0.0, 0.0]


def pad_label(board: BoardModel, pad_id: str, xy: Any = None) -> str:
    """根据焊盘 primitive_id（或最近坐标）生成友好标签，如 ``U1.24``。"""
    if pad_id:
        p = board.pad_by_id(pad_id)
        if p is not None:
            return f"{p.refdes}.{p.number}" if p.refdes else (p.number or pad_id)
    if xy is not None and len(xy) >= 2:
        try:
            x, y = float(xy[0]), float(xy[1])
            best = None
            best_d = 40.0
            for p in board.pads:
                d = math.hypot(p.x - x, p.y - y)
                if d <= best_d:
                    best, best_d = p, d
            if best is not None:
                return f"{best.refdes}.{best.number}"
        except (TypeError, ValueError, IndexError):
            pass
    return "起点" if pad_id == "" else str(pad_id)[:18]


def ratline_to_summary(r: RatsnestLink, board: Optional[BoardModel] = None) -> dict[str, Any]:
    """把 RatsnestLink 转成前端下拉与画布通用的 JSON 摘要。"""
    s_label = r.start_label or (pad_label(board, r.start_id, r.start) if board is not None else (r.start_id or "起点"))
    e_label = r.end_label or (pad_label(board, r.end_id, r.end) if board is not None else (r.end_id or "终点"))
    length = float(r.length or 0.0)
    if length <= 0.0:
        length = math.hypot(float(r.end[0]) - float(r.start[0]), float(r.end[1]) - float(r.start[1]))
    length = round(length, 2)
    rid = str(r.primitive_id or "")
    label = f"{r.net or '(无网络)'} · {s_label} → {e_label} · {length:.0f} mil"
    return {
        "ratline_id": rid,
        "primitive_id": rid,
        "net": r.net or "",
        "start": _pt2(r.start),
        "end": _pt2(r.end),
        "start_id": r.start_id or "",
        "end_id": r.end_id or "",
        "start_label": s_label,
        "end_label": e_label,
        "length": length,
        "label": label,
    }


def target_from_ratline(r: RatsnestLink, board: Optional[BoardModel] = None) -> SelectedTarget:
    s = ratline_to_summary(r, board)
    return SelectedTarget(
        kind="ratline",
        net=s["net"],
        nets=[s["net"]] if s["net"] else [],
        primitive_ids=[s["primitive_id"]] if s["primitive_id"] else [],
        start=(float(r.start[0]), float(r.start[1])),
        end=(float(r.end[0]), float(r.end[1])),
        start_id=s["start_id"],
        end_id=s["end_id"],
        start_label=s["start_label"],
        end_label=s["end_label"],
        extra={"length": s["length"], "ratline_id": s["ratline_id"]},
    )


def pick_default_ratline(
    board: BoardModel, topology: Optional[TopologyInfo] = None, net: Optional[str] = None
) -> Optional[RatsnestLink]:
    """挑选一根代表飞线：指定 net 时取该网络首根；未指定时优先电源网络第一根。"""
    rats = list(board.ratslines or [])
    if net:
        for r in rats:
            if r.net == net:
                return r
        return None
    if not rats:
        return None
    rails = set((topology.power_rails or {}).keys()) if topology is not None else set()
    gnds = set((topology.gnd_nets or []) if topology is not None else [])
    for r in rats:  # 优先非地电源网络
        if r.net in rails and r.net not in gnds:
            return r
    for r in rats:
        if r.net in rails:
            return r
    return rats[0]


def target_for_net(board: BoardModel, net: str) -> SelectedTarget:
    """按网络构造目标：优先该网第一根飞线，否则退到焊盘对或单焊盘。"""
    r = pick_default_ratline(board, net=net)
    if r is not None:
        return target_from_ratline(r, board)
    pads = board.pads_on_net(net)
    if not pads:
        raise ValueError(f"板内未找到网络「{net}」的飞线或焊盘，请检查网络名拼写")
    if len(pads) == 1:
        p = pads[0]
        return SelectedTarget(
            kind="pad",
            net=net,
            nets=[net],
            primitive_ids=[p.primitive_id],
            start=(float(p.x), float(p.y)),
            end=(float(p.x), float(p.y)),
            start_id=p.primitive_id,
            start_label=f"{p.refdes}.{p.number}",
            end_label=f"{p.refdes}.{p.number}",
        )
    # 选距离最远的一对焊盘，几何指导更有代表性
    best_pair = (pads[0], pads[1])
    best_d = -1.0
    for i in range(len(pads)):
        for j in range(i + 1, len(pads)):
            d = math.hypot(pads[i].x - pads[j].x, pads[i].y - pads[j].y)
            if d > best_d:
                best_d, best_pair = d, (pads[i], pads[j])
    a, b = best_pair
    return SelectedTarget(
        kind="net",
        net=net,
        nets=[net],
        primitive_ids=[p.primitive_id for p in pads],
        start=(float(a.x), float(a.y)),
        end=(float(b.x), float(b.y)),
        start_id=a.primitive_id,
        end_id=b.primitive_id,
        start_label=f"{a.refdes}.{a.number}",
        end_label=f"{b.refdes}.{b.number}",
        extra={"pad_count": len(pads)},
    )


def pick_guide_target(pm: ProjectModel, net: Optional[str] = None) -> SelectedTarget:
    """CLI `guide` 与初始化默认目标共用：有 net 按 net，无 net 选电源网络首根飞线。"""
    if not pm.boards:
        raise ValueError(f"工程 {pm.name or pm.path} 中未解析到 PCB（boards 为空），无法生成布线几何指导")
    board = pm.boards[0]
    if net and str(net).strip():
        return target_for_net(board, str(net).strip())
    r = pick_default_ratline(board, topology=pm.topology)
    if r is not None:
        return target_from_ratline(r, board)
    if len(board.pads) >= 1:
        p0 = board.pads[0]
        p1 = board.pads[1] if len(board.pads) > 1 else p0
        net0 = p0.net or ""
        return SelectedTarget(
            kind="pad" if p0 is p1 else "net",
            net=net0,
            nets=[net0] if net0 else [],
            start=(float(p0.x), float(p0.y)),
            end=(float(p1.x), float(p1.y)),
            start_id=p0.primitive_id,
            end_id=p1.primitive_id,
            start_label=f"{p0.refdes}.{p0.number}",
            end_label=f"{p1.refdes}.{p1.number}",
        )
    raise ValueError("板内既没有飞线也没有焊盘，无法选择指导目标")


def collect_topology_warnings(pm: ProjectModel) -> list[str]:
    """汇总各命名网络的本地电气安全告警（I²C 上拉电压、CC 下拉、去耦等）并去重。"""
    warnings: list[str] = []
    if not pm.boards:
        return warnings
    board = pm.boards[0]
    seen_nets: set[str] = set()
    # 先遍历 topology.roles_by_net，再补充 nets 中的其它命名网络
    candidate_nets = list(pm.topology.roles_by_net.keys()) + sorted(pm.nets.keys())
    for net in candidate_nets:
        if not net or net in seen_nets or net.startswith("N$"):
            continue
        seen_nets.add(net)
        role = classify_net(net, pm.topology)
        if role not in ("i2c", "usb_cc", "usb_diff", "power", "gnd", "buck_sw", "xtal"):
            continue
        tgt = SelectedTarget(kind="net", net=net, nets=[net])
        try:
            spec = local_strategy(board, tgt, pm.topology, role=role)
        except Exception:
            continue
        for w in spec.warnings:
            if w not in warnings:
                warnings.append(w)
    return warnings


def build_project_summary(pm: ProjectModel) -> dict[str, Any]:
    """生成 `tracecoach inspect` 的 JSON 可序列化工程摘要。"""
    topo = pm.topology
    boards_info = []
    for b in pm.boards:
        boards_info.append({
            "name": b.name,
            "bbox": list(b.bbox) if b.bbox else [0, 0, 0, 0],
            "pad_count": len(b.pads),
            "track_count": len(b.tracks),
            "via_count": len(b.vias),
            "keepout_count": len(b.keepouts),
            "ratline_count": len(b.ratslines),
        })
    warnings = collect_topology_warnings(pm)
    summary = {
        "ok": True,
        "project_name": pm.name,
        "project_path": pm.path,
        "board_count": len(pm.boards),
        "component_count": len(pm.components),
        "net_count": len(pm.nets),
        "nets": sorted(pm.nets.keys()),
        "power_rails": dict(topo.power_rails or {}),
        "gnd_nets": list(topo.gnd_nets or []),
        "decoupling": {k: list(v) for k, v in (topo.decoupling_caps_by_net or {}).items()},
        "decoupling_caps_by_net": {k: list(v) for k, v in (topo.decoupling_caps_by_net or {}).items()},
        "pullups": to_plain(topo.pullups or {}),
        "pulldowns": to_plain(topo.pulldowns or {}),
        "regulators": to_plain(topo.regulators or []),
        "sw_nodes": list(topo.sw_nodes or []),
        "xtal_nets": list(topo.xtal_nets or []),
        "cc_pins": dict(topo.cc_pins or {}),
        "diff_pairs": [list(d) for d in (topo.diff_pairs or [])],
        "usb_diff_nets": list(topo.usb_diff_nets or []),
        "ic_supply_pin_count": sum(len(v) for v in (topo.ic_supply_pins or {}).values()),
        "boards": boards_info,
        "warnings": warnings,
        "warning_count": len(warnings),
        "topology": to_plain(topo),
        "meta": to_plain(pm.meta or {}),
    }
    return summary


def load_project_summary(project_path: str) -> dict[str, Any]:
    pm = load_project(project_path, include_pcb=True, compute_ratslines=True)
    return build_project_summary(pm)


def build_guide_payload(
    pm: ProjectModel,
    net: Optional[str] = None,
    current_ma: Optional[float] = None,
    llm_planner: Any = None,
    user_prompt: Optional[str] = None,
) -> dict[str, Any]:
    """离线对指定（或自动选择的）网络生成一条布线指导。"""
    if not pm.boards:
        raise ValueError(f"工程 {pm.name} 未解析到 PCB，无法生成指导")
    board = pm.boards[0]
    target = pick_guide_target(pm, net=net)
    params: dict[str, Any] = {}
    if current_ma is not None:
        cur = float(current_ma)
        if not math.isfinite(cur) or cur <= 0:
            raise ValueError(f"负载电流 current_ma 必须为正数，收到 {current_ma!r}")
        params["current_ma"] = cur
    plan = Coach(llm_planner=llm_planner).make_plan(
        board, target, pm.topology, user_prompt=user_prompt, params=params or None
    )
    via_refs: list[str] = []
    for tp in plan.target_pads:
        if tp.get("kind") == "decoupling" and tp.get("refdes") and tp["refdes"] not in via_refs:
            via_refs.append(tp["refdes"])
    payload = to_plain(plan)
    payload.update({
        "ok": True,
        "project_name": pm.name,
        "via_refdes": via_refs,
        "steps_text": [f"{s.order}. {s.title}：{s.detail}" for s in plan.steps],
    })
    return payload


def format_guide_text(payload: dict[str, Any]) -> str:
    """把指导 payload 排版为易读的中文终端文本。"""
    lines = [
        f"TraceCoach 离线布线指导 · 工程：{payload.get('project_name', '')}",
        f"目标网络：{payload.get('net', '')}  角色：{payload.get('role_label', '')}（{payload.get('role', '')}）",
        f"来源：{payload.get('source', 'local-rules')}",
        f"策略摘要：{payload.get('summary', '')}",
        f"线宽建议：最小线宽 ≥{payload.get('min_width_mil', 0):g} mil，推荐线宽 {payload.get('recommended_width_mil', 0):g} mil；"
        f"线距 {payload.get('track_gap_mil', 0):g} mil",
    ]
    via_refs = payload.get("via_refdes") or []
    if via_refs:
        lines.append(f"途经器件顺序：{' → '.join(via_refs)}")
    lines.append("分步操作：")
    for s in payload.get("steps") or []:
        lines.append(f"  {s.get('order')}. {s.get('title')}")
        lines.append(f"     {s.get('detail')}")
    cautions = payload.get("cautions") or []
    lines.append(f"安全与风险提醒（{len(cautions)} 条）：")
    if cautions:
        for c in cautions:
            lines.append(f"  ⚠ {c}")
    else:
        lines.append("  无额外电气安全告警。")
    return "\n".join(lines)


def format_project_summary_text(summary: dict[str, Any]) -> str:
    """把工程摘要排版为中文终端文本。"""
    lines = [
        f"TraceCoach 离线工程解析 · {summary['project_name']}（{summary['project_path']}）",
        f"器件数：{summary['component_count']}    网络数：{summary['net_count']}    板数：{summary['board_count']}",
        "电源轨：" + (", ".join(f"{k}={v:g}V" for k, v in summary["power_rails"].items()) or "未识别到"),
        f"地网络：{', '.join(summary['gnd_nets']) or '未识别到'}",
        "去耦电容归属：",
    ]
    if summary["decoupling"]:
        for net, caps in summary["decoupling"].items():
            lines.append(f"  {net}: {', '.join(caps)}")
    else:
        lines.append("  （无）")
    lines.append("上拉电阻：")
    if summary["pullups"]:
        for net, info in summary["pullups"].items():
            lines.append(f"  {net}: {info.get('resistor', '')} ({info.get('value', '')}) → {info.get('rail', '')}")
    else:
        lines.append("  （无）")
    lines.append("下拉电阻：")
    if summary["pulldowns"]:
        for net, info in summary["pulldowns"].items():
            lines.append(f"  {net}: {info.get('resistor', '')} ({info.get('value', '')}) → {info.get('rail', '')}")
    else:
        lines.append("  （无）")
    for b in summary["boards"]:
        lines.append(
            f"PCB {b['name']}：焊盘 {b['pad_count']}、走线 {b['track_count']}、过孔 {b['via_count']}、飞线 {b['ratline_count']}"
        )
    if summary.get("diff_pairs"):
        pair_str = ", ".join(f"{p}/{n}" for p, n in summary["diff_pairs"])
        lines.append(f"差分对（{len(summary['diff_pairs'])} 组）：{pair_str}")
    lines.append(f"电气告警项（{summary['warning_count']} 条）：")
    if summary["warnings"]:
        for w in summary["warnings"]:
            lines.append(f"  ⚠ {w}")
    else:
        lines.append("  未发现原理图电气上下文风险告警（正常板 0 误报）。")
    return "\n".join(lines)


__all__ = [
    "ROLE_LABELS",
    "build_guide_payload",
    "build_project_summary",
    "collect_topology_warnings",
    "format_guide_text",
    "format_project_summary_text",
    "load_project_summary",
    "pad_label",
    "pick_default_ratline",
    "pick_guide_target",
    "ratline_to_summary",
    "target_for_net",
    "target_from_ratline",
]
