"""TraceCoach 主编排器：LLM 策略建议 + 白名单护栏 + 本地安全保底 + 确定性几何路径。"""
from __future__ import annotations

import inspect
import math
from dataclasses import replace
from typing import Any

from tracecoach.model import BoardModel, GuidancePlan, GuidanceStep, SelectedTarget, StrategySpec
from tracecoach.pcb.current import estimate_net_current_ma, trace_width_for_current, via_recommendation
from tracecoach.pcb.diff_length import evaluate_diff_pair
from tracecoach.pcb.roles import ROLE_LABELS, classify_net, is_usb_diff_net
from tracecoach.pcb.router import plan_route
from tracecoach.guidance.rules import derive_avoid_zones, local_strategy
from tracecoach.guidance.schema import validate_strategy

_CIRCLED = ("①", "②", "③", "④", "⑤", "⑥")


def _resolve_net(board: BoardModel, target: SelectedTarget) -> str:
    if target.net:
        return target.net
    if target.nets:
        return target.nets[0]
    if target.start_id:
        p = board.pad_by_id(target.start_id)
        if p is not None and p.net:
            return p.net
    for pid in target.primitive_ids or []:
        p = board.pad_by_id(pid)
        if p is not None and p.net:
            return p.net
    near = [
        p for p in board.pads
        if p.net and math.hypot(p.x - target.start[0], p.y - target.start[1]) <= 30.0
    ]
    if near:
        near.sort(key=lambda p: math.hypot(p.x - target.start[0], p.y - target.start[1]))
        return near[0].net
    if board.pads:
        return board.pads[0].net or ""
    return ""


def _resolve_start_goal(board: BoardModel, target: SelectedTarget, net: str) -> tuple[tuple[float, float], tuple[float, float]]:
    start = (float(target.start[0]), float(target.start[1]))
    end = (float(target.end[0]), float(target.end[1]))
    if target.kind == "pad":
        if math.hypot(end[0], end[1]) < 1e-9:
            others = [
                p for p in board.pads
                if p.net == net and p.primitive_id != target.start_id and math.hypot(p.x - start[0], p.y - start[1]) > 1.0
            ]
            if others:
                best = min(others, key=lambda p: math.hypot(p.x - start[0], p.y - start[1]))
                end = (float(best.x), float(best.y))
            else:
                end = start
    return start, end


def _normalize_point_target(board: BoardModel, target: SelectedTarget, net: str) -> SelectedTarget:
    """单引脚/焊盘/器件被点选（起点≈终点）时，自动把目标端解析为同网络的一根待连飞线对端。

    这样用户在画布上单击一个引脚也能得到完整「从该脚到对端」的走廊与步骤，
    而不是起终点重合的原地短线。已给定有效两端（飞线、走线、双点目标）时保持不变。
    """
    if not net or target.kind in ("ratline", "net", "track", "wire"):
        return target
    start = (float(target.start[0]), float(target.start[1]))
    end = (float(target.end[0]), float(target.end[1]))
    if math.hypot(end[0] - start[0], end[1] - start[1]) > 1.0:
        return target

    # 1) 优先匹配与起点相连的飞线：取飞线另一端作为待连目标（即画布上的未连接关系）
    best_rat_peer = None
    for r in board.ratslines or []:
        if (r.net or "") != net:
            continue
        rs = (float(r.start[0]), float(r.start[1]))
        re_ = (float(r.end[0]), float(r.end[1]))
        ds = math.hypot(rs[0] - start[0], rs[1] - start[1])
        de = math.hypot(re_[0] - start[0], re_[1] - start[1])
        if target.start_id and r.start_id == target.start_id:
            ds = 0.0
            de = math.hypot(re_[0] - start[0], re_[1] - start[1])
        elif target.start_id and r.end_id == target.start_id:
            de = 0.0
            ds = math.hypot(rs[0] - start[0], rs[1] - start[1])
        if min(ds, de) <= 12.0:
            other_pt, other_lbl, other_id = (re_, r.end_label, r.end_id) if ds <= de else (rs, r.start_label, r.start_id)
            d_other = math.hypot(other_pt[0] - start[0], other_pt[1] - start[1])
            if d_other > 1.0 and (best_rat_peer is None or d_other < best_rat_peer[0]):
                best_rat_peer = (d_other, other_pt, other_lbl, other_id)

    if best_rat_peer is not None:
        _, pt, lbl, pid = best_rat_peer
        end_label = lbl or next((f"{p.refdes}.{p.number}" for p in board.pads if pid and p.primitive_id == pid and p.refdes), "")
        return replace(target, net=net, end=(float(pt[0]), float(pt[1])), end_id=pid or target.end_id, end_label=end_label or target.end_label)

    # 2) 没有飞线（已布通或未解析）时，退到最近的同网络其它焊盘
    others = [
        p for p in board.pads
        if p.net == net and (not target.start_id or p.primitive_id != target.start_id)
        and math.hypot(p.x - start[0], p.y - start[1]) > 5.0
    ]
    if others:
        best = min(others, key=lambda p: math.hypot(p.x - start[0], p.y - start[1]))
        lbl = f"{best.refdes}.{best.number}" if best.refdes else (target.end_label or "")
        return replace(target, net=net, end=(float(best.x), float(best.y)), end_id=best.primitive_id or target.end_id, end_label=lbl)
    return target


def _compute_via_points(board: BoardModel, net: str, via_refdes: list[str], start: tuple[float, float]) -> list[tuple[float, float]]:
    """按 via_refdes 顺序在 board.pads 中找同网络焊盘（多焊盘取距上一点最近者，跳过与 start 重合的）。"""
    pts: list[tuple[float, float]] = []
    prev = start
    for ref in via_refdes or []:
        cands = [
            p for p in board.pads
            if p.refdes == ref and p.net == net and math.hypot(p.x - start[0], p.y - start[1]) >= 1.0
        ]
        if not cands:
            continue
        cands.sort(key=lambda p: math.hypot(p.x - prev[0], p.y - prev[1]))
        chosen = (float(cands[0].x), float(cands[0].y))
        if math.hypot(chosen[0] - prev[0], chosen[1] - prev[1]) >= 1e-6:
            pts.append(chosen)
            prev = chosen
    return pts


def _cum_lengths(poly: list[tuple[float, float]]) -> list[float]:
    cum = [0.0]
    for i in range(1, len(poly)):
        cum.append(cum[-1] + math.hypot(poly[i][0] - poly[i - 1][0], poly[i][1] - poly[i - 1][1]))
    return cum


def _point_at_s(poly: list[tuple[float, float]], cum: list[float], s: float) -> tuple[float, float]:
    if not poly:
        return (0.0, 0.0)
    if s <= 0.0 or len(poly) == 1:
        return poly[0]
    if s >= cum[-1]:
        return poly[-1]
    for i in range(1, len(poly)):
        if cum[i] >= s - 1e-9:
            seg_l = cum[i] - cum[i - 1]
            if seg_l <= 1e-12:
                return poly[i]
            t = max(0.0, min(1.0, (s - cum[i - 1]) / seg_l))
            return (
                poly[i - 1][0] + (poly[i][0] - poly[i - 1][0]) * t,
                poly[i - 1][1] + (poly[i][1] - poly[i - 1][1]) * t,
            )
    return poly[-1]


def _project_s(poly: list[tuple[float, float]], cum: list[float], pt: tuple[float, float]) -> float:
    best_d = float("inf")
    best_s = 0.0
    px, py = pt
    for i in range(1, len(poly)):
        x1, y1 = poly[i - 1]
        x2, y2 = poly[i]
        dx, dy = x2 - x1, y2 - y1
        l2 = dx * dx + dy * dy
        t = 0.0 if l2 <= 1e-12 else max(0.0, min(1.0, ((px - x1) * dx + (py - y1) * dy) / l2))
        qx, qy = x1 + t * dx, y1 + t * dy
        d = math.hypot(px - qx, py - qy)
        if d < best_d:
            best_d = d
            best_s = cum[i - 1] + t * math.sqrt(l2)
    return best_s


def _build_steps(
    polyline: list[tuple[float, float]],
    via_pts: list[tuple[float, float]],
    via_refdes: list[str],
    start: tuple[float, float],
    goal: tuple[float, float],
    target: SelectedTarget,
    min_width: float,
) -> list[GuidanceStep]:
    """沿推荐折线生成 ①②③... 有序步骤，保证 from_xy/to_xy 落在推荐路径且途经点成为分段点。"""
    poly = polyline if len(polyline) >= 2 else [start, goal]
    cum = _cum_lengths(poly)
    total_l = cum[-1]

    via_s: list[tuple[float, str]] = []
    for i, vp in enumerate(via_pts):
        label = via_refdes[i] if i < len(via_refdes) else f"途经点{i + 1}"
        via_s.append((_project_s(poly, cum, vp), label))

    breaks = [0.0]
    for s_pos, _ in via_s:
        if s_pos - breaks[-1] > 1.0 and total_l - s_pos > 1.0:
            breaks.append(s_pos)
    breaks.append(total_l)

    intervals = [(breaks[i], breaks[i + 1]) for i in range(len(breaks) - 1) if breaks[i + 1] - breaks[i] > 1e-6]
    while len(intervals) < 3 and total_l > 1e-6:
        # 等长细分最长段，凑足 ①②③ 三步且全部带真实几何 from/to
        k = max(range(len(intervals)), key=lambda idx: intervals[idx][1] - intervals[idx][0])
        lo, hi = intervals[k]
        mid = (lo + hi) / 2.0
        intervals[k:k + 1] = [(lo, mid), (mid, hi)]

    steps: list[GuidanceStep] = []
    used_via_labels: set[str] = set()
    for idx, (lo, hi) in enumerate(intervals):
        mark = _CIRCLED[idx] if idx < len(_CIRCLED) else f"{idx + 1}."
        from_xy = tuple(round(v, 2) for v in _point_at_s(poly, cum, lo))
        to_xy = tuple(round(v, 2) for v in _point_at_s(poly, cum, hi))

        reached_via = None
        for s_pos, label in via_s:
            if abs(hi - s_pos) <= 1.5 and label not in used_via_labels and s_pos > 1.0:
                reached_via = label
                break

        if reached_via is not None:
            used_via_labels.add(reached_via)
            title = f"{mark} 先连接途经器件 {reached_via}"
            detail = (
                f"从当前位置按 ≥{min_width:g}mil 线宽走到 {reached_via} 焊盘（{to_xy[0]:.1f}, {to_xy[1]:.1f}），"
                "先去耦/途经器件再进负载，切勿直连跨过。"
            )
        elif hi >= total_l - 1.5:
            end_desc = target.end_label or f"({goal[0]:.1f}, {goal[1]:.1f})"
            title = f"{mark} 接入目标端 {end_desc}"
            detail = f"沿推荐走廊接入目标位置 {end_desc}，全程保持线宽 ≥{min_width:g}mil、优先 45° 拐角、避开禁走区。"
        else:
            title = f"{mark} 沿推荐路径段布线"
            detail = f"按建议线宽 {min_width:g}mil 从 {from_xy} 画到 {to_xy}，注意与异网铜皮保持安全间距。"
        steps.append(GuidanceStep(order=idx + 1, title=title, detail=detail, from_xy=from_xy, to_xy=to_xy))

    if not steps:
        # 完全退化情况兜底，仍然返回 3 个结构完整的步骤
        for idx in range(3):
            mark = _CIRCLED[idx]
            steps.append(GuidanceStep(order=idx + 1, title=f"{mark} 核对焊盘与线宽", detail="确认起终点与网络无误后布线。", from_xy=start, to_xy=goal))
    return steps


def _offset_polyline(poly: list[tuple[float, float]], offset: float) -> list[tuple[float, float]]:
    """按法向平移折线（用于差分伴随线示意）。"""
    if len(poly) < 2:
        return []
    normals: list[tuple[float, float]] = []
    for i in range(1, len(poly)):
        dx = poly[i][0] - poly[i - 1][0]
        dy = poly[i][1] - poly[i - 1][1]
        ln = math.hypot(dx, dy)
        normals.append((0.0, 1.0) if ln < 1e-9 else (-dy / ln, dx / ln))
    out: list[tuple[float, float]] = []
    for i, (x, y) in enumerate(poly):
        if i == 0:
            nx, ny = normals[0]
        elif i == len(poly) - 1:
            nx, ny = normals[-1]
        else:
            nx = normals[i - 1][0] + normals[i][0]
            ny = normals[i - 1][1] + normals[i][1]
            nl = math.hypot(nx, ny)
            nx, ny = (normals[i] if nl < 1e-9 else (nx / nl, ny / nl))
        out.append((round(x + nx * offset, 2), round(y + ny * offset, 2)))
    return out


def _build_target_pads(board: BoardModel, net: str, target: SelectedTarget, strategy: StrategySpec, start, goal) -> list[dict[str, Any]]:
    wanted_ids = set(target.primitive_ids or []) | {target.start_id, target.end_id}
    wanted_ids.discard("")
    via_refs = set(strategy.via_refdes or [])
    out: list[dict[str, Any]] = []
    seen: set = set()
    for p in board.pads:
        is_target_pad = p.primitive_id in wanted_ids
        is_net_pad = bool(net) and p.net == net
        if not (is_target_pad or is_net_pad):
            continue
        key = p.primitive_id or (p.refdes, p.number, round(p.x, 3), round(p.y, 3))
        if key in seen:
            continue
        seen.add(key)
        if (target.start_id and p.primitive_id == target.start_id) or math.hypot(p.x - start[0], p.y - start[1]) <= 1.0:
            kind = "start"
        elif p.refdes in via_refs and p.net == net:
            kind = "decoupling"
        elif (target.end_id and p.primitive_id == target.end_id) or math.hypot(p.x - goal[0], p.y - goal[1]) <= 1.0:
            kind = "goal"
        else:
            kind = "net_pad"
        out.append({
            "refdes": p.refdes,
            "number": p.number,
            "net": p.net,
            "x": round(float(p.x), 2),
            "y": round(float(p.y), 2),
            "kind": kind,
            "pin_name": p.pin_name,
            "primitive_id": p.primitive_id,
        })
    return out


def _build_checks(role: str, net: str, strategy: StrategySpec, min_width: float, current_ma: float) -> list[str]:
    """角色相关的 4 条中文自检清单。"""
    w = f"{min_width:g}mil"
    cap = strategy.via_refdes[0] if strategy.via_refdes else "去耦电容"
    mapping = {
        "power": [
            f"① 电流路径是否先经过去耦电容 {cap} 的 {net} 焊盘、再进入芯片电源脚？",
            f"② 全程实际线宽是否 ≥ {w}（按 {current_ma:.0f}mA 负载核算）？",
            "③ 是否完全避开 Buck SW 开关节点、电感本体及其下方禁走区？",
            f"④ 是否还有属于 {net} 的电源飞线未连完（DRC/飞线复核）？",
        ],
        "gnd": [
            f"① 地回流是否短而宽（线宽 ≥{w}）、没有细长瓶颈段？",
            f"② 是否就近打了足够数量的接地过孔（建议 ≥{strategy.recommended_vias} 颗）并接到完整地平面？",
            "③ 回流路径下方地平面是否连续、没有跨分割槽或孤岛？",
            "④ 功率地与敏感模拟地的汇接点是否合理、远离大 di/dt 回路？",
        ],
        "buck_sw": [
            f"① SW 节点走线是否短而直（线宽 ≥{w}）、寄生环路面积最小？",
            "② SW 铜皮面积是否克制、没有不必要的大面积铺铜扩大辐射？",
            "③ 是否远离 FB 反馈分压、补偿网络与电流采样等模拟敏感信号？",
            "④ 输入陶瓷电容到开关管的回路是否就近紧凑闭合？",
        ],
        "i2c": [
            "① 已确认上拉电阻所接电压轨为 3.3V（或 IO 耐压允许），无 5V 过压上拉？",
            "② SCL 与 SDA 是否同层平行伴行、间距一致且参考地完整？",
            f"③ 是否避开 SW/晶振禁走区、线宽 ≥{w} 且没有锐角支线？",
            "④ 上拉电阻阻值是否匹配总线电容与通信速率（如 400kHz 常用 2.2kΩ）？",
        ],
        "usb_cc": [
            f"① {net or 'CC'} 对 GND 是否有独立 5.1kΩ Rd 下拉电阻（4.5k~5.6kΩ）？",
            "② CC1 与 CC2 是否各自独立下拉、没有共用一个电阻或短接？",
            f"③ CC 走线是否短直（≥{w}）、远离高速差分对与 SW 噪声源？",
            "④ 下拉电阻是否靠近 Type-C 连接器 CC 引脚摆放？",
        ],
        "usb_diff": [
            f"① 差分对 P/N 是否同层同参考面并排走线、间距保持约 {strategy.track_gap_mil:g}mil？",
            f"② P/N 单线宽度是否均为 {w}（或按阻抗计算值）且线宽一致？",
            "③ 是否做了等长核对、转角成对对称补偿、未跨地平面分割？",
            "④ 换层是否成对进行并配有回流地过孔、全程避开晶振与 SW？",
        ],
        "xtal": [
            f"① {net} 是否最短直连、尽量 0 过孔（推荐过孔数 {strategy.recommended_vias}）？",
            "② 晶振与负载电容是否紧贴芯片 OSC 引脚摆放、回路最小？",
            "③ 晶振下方是否保持完整地平面、没有其它信号线穿越？",
            f"④ 是否远离 SW 噪声源、线宽保持 {w} 左右且无多余测试 stub？",
        ],
        "led": [
            f"① 限流回路是否串有合适阻值的限流电阻（目标电流约 {current_ma:.0f}mA）？",
            f"② LED 走线宽度是否 ≥{w}（8~10mil 范围即可满足指示电流）？",
            "③ LED 电流是否从驱动脚经限流电阻到 LED、没有倒灌其它 IO？",
            "④ 走线是否避开 SW 开关节点并保持良好工艺间距？",
        ],
    }
    default_checks = [
        f"① 线宽是否满足建议值 ≥{w} 且全程均匀无细颈？",
        "② 是否优先 45°/90° 拐角、避免 <40° 锐角与环线？",
        "③ 是否与异网焊盘/走线保持足够安全间距、避开禁走区？",
        f"④ 该段是否已连通目标网络的起点与终点、无遗漏飞线？",
    ]
    checks = mapping.get(role, default_checks)
    return [str(c) for c in checks[:4]]


class Coach:
    """LLM 策略 + 确定性几何的布线私教编排器。"""

    def __init__(self, llm_planner=None):
        self.llm_planner = llm_planner

    def _provider_name(self, raw: Any = None) -> str:
        p = self.llm_planner
        for attr in ("provider_name", "provider", "name", "model"):
            v = getattr(p, attr, None) if p is not None else None
            if isinstance(v, str) and v.strip():
                return v.strip()
        if isinstance(raw, dict):
            for k in ("provider_name", "provider"):
                v = raw.get(k)
                if isinstance(v, str) and v.strip():
                    return v.strip()
        return "llm"

    def _call_llm(self, context: dict[str, Any]) -> Any:
        p = self.llm_planner
        fn = None
        if callable(getattr(p, "propose", None)):
            fn = p.propose
        elif callable(p):
            fn = p
        if fn is None:
            raise TypeError("llm_planner 既不是可调用对象也没有可调用的 propose 方法")

        kwargs: dict[str, Any] = {}
        try:
            sig = inspect.signature(fn)
            params = sig.parameters
            has_var_kw = any(par.kind == inspect.Parameter.VAR_KEYWORD for par in params.values())
            if "user_prompt" in params or has_var_kw:
                kwargs["user_prompt"] = context.get("user_prompt")
        except (TypeError, ValueError):
            pass
        return fn(context, **kwargs)

    def make_plan(
        self,
        board: BoardModel,
        target: SelectedTarget,
        topology=None,
        *,
        user_prompt: str | None = None,
        params: dict | None = None,
    ) -> GuidancePlan:
        params = dict(params or {})
        force_local = bool(params.get("force_local", False))

        net = _resolve_net(board, target)
        target = _normalize_point_target(board, target, net)
        raw_peer = params.get("diff_peer_net")
        peer_arg = raw_peer.strip() if isinstance(raw_peer, str) and raw_peer.strip() != net else None
        diff_ev = evaluate_diff_pair(
            board, net, topology, target=target,
            diff_skew_tol_mil=params.get("diff_skew_tol_mil"),
            peer_net=peer_arg,
        )
        role = params.get("role") or classify_net(net, topology)
        if role not in ROLE_LABELS:
            role = classify_net(net, topology)
        # 仅「自动配对的非 USB 通用差分信号对」（如 RS485_P/N，roles_by_net 为 signal）才采用通用差分策略；
        # 手动 peer_net 只是长度对比，绝不改写 I²C/电源/其它角色的线宽、去耦途经或安全告警！
        generic_diff_only = (diff_ev is not None and not peer_arg and role == "signal" and not diff_ev.is_usb)
        rule_role = "usb_diff" if (role == "usb_diff" or generic_diff_only) else role

        raw_cur = params.get("current_ma")
        current_ma = estimate_net_current_ma(net, role, topology, default_ma=raw_cur)
        if current_ma <= 0:
            current_ma = estimate_net_current_ma(net, role, topology)

        target_for_rules = replace(target, net=net)
        local_spec = local_strategy(board, target_for_rules, topology, current_ma=current_ma, role=rule_role)

        strategy: StrategySpec = local_spec
        source = "local-rules"
        llm_meta: dict[str, Any] = {}

        if self.llm_planner is not None and not force_local:
            context = {
                "net": net,
                "role": role,
                "role_label": ROLE_LABELS.get(role, role),
                "current_ma": current_ma,
                "target": {
                    "kind": target.kind,
                    "net": net,
                    "start": list(target.start),
                    "end": list(target.end),
                    "start_id": target.start_id,
                    "end_id": target.end_id,
                    "start_label": target.start_label,
                    "end_label": target.end_label,
                    "primitive_ids": list(target.primitive_ids or []),
                },
                "pads": [
                    {"refdes": p.refdes, "number": p.number, "pin_name": p.pin_name, "net": p.net, "x": p.x, "y": p.y, "primitive_id": p.primitive_id}
                    for p in board.pads if p.net == net
                ],
                "allowed_via_refdes": list((getattr(topology, "decoupling_caps_by_net", None) or {}).get(net, []) or []) if topology is not None else [],
                "safety_warnings": list(local_spec.warnings),
                "min_width_mil": local_spec.min_width_mil,
                "user_prompt": user_prompt or "",
            }
            try:
                raw = self._call_llm(context)
                spec, errors = validate_strategy(raw, board, net, topology)
                if spec is not None and not errors and isinstance(raw, dict):
                    # 采用 LLM 提供的字段，未提供的用本地规则补齐
                    via_refdes = list(spec.via_refdes) if "via_refdes" in raw and raw["via_refdes"] is not None else list(local_spec.via_refdes)
                    min_w = spec.min_width_mil if "min_width_mil" in raw and raw["min_width_mil"] is not None else local_spec.min_width_mil
                    gap = spec.track_gap_mil if "track_gap_mil" in raw and raw["track_gap_mil"] is not None else local_spec.track_gap_mil
                    rec_vias = spec.recommended_vias if "recommended_vias" in raw and raw["recommended_vias"] is not None else local_spec.recommended_vias
                    avoid_sources = list(spec.avoid_sources) if spec.avoid_sources else list(local_spec.avoid_sources)
                    explain = list(spec.explain_points) if spec.explain_points else list(local_spec.explain_points)

                    # 安全红线：local_spec.warnings 全部去重保留，LLM 永远不能删掉安全告警
                    merged_warnings = list(dict.fromkeys(list(local_spec.warnings) + list(spec.warnings)))[:12]

                    strategy = StrategySpec(
                        role=role,
                        summary=spec.summary or local_spec.summary,
                        explain_points=explain,
                        via_refdes=via_refdes,
                        min_width_mil=min_w,
                        track_gap_mil=gap,
                        recommended_vias=rec_vias,
                        avoid_sources=avoid_sources,
                        warnings=merged_warnings,
                    )
                    prov = self._provider_name(raw)
                    source = f"llm:{prov}"
                    llm_meta = {"provider": prov, "validated": True}
                else:
                    strategy = local_spec
                    source = "llm-fallback"
                    reason = "; ".join(errors) if errors else "LLM 策略校验未通过"
                    llm_meta = {"fallback_reason": reason}
            except Exception as exc:
                strategy = local_spec
                source = "llm-fallback"
                llm_meta = {"fallback_reason": f"{type(exc).__name__}: {exc}"}

        # 线宽下限：必须 ≥ 按 current_ma 计算的线宽；推荐线宽取 ≥min_width 的 5mil 整数倍（最小 8）
        cur_w = trace_width_for_current(current_ma)
        min_width = round(max(float(strategy.min_width_mil), cur_w, 2.0), 2)
        recommended_width = float(math.ceil(max(min_width, 8.0) / 5.0 - 1e-9) * 5.0)
        track_gap = float(strategy.track_gap_mil)

        via_cnt_calc, via_d, via_drill = via_recommendation(current_ma)
        recommended_vias = int(strategy.recommended_vias)
        if role == "gnd" and recommended_vias <= 0:
            recommended_vias = min(32, via_cnt_calc)

        start, goal = _resolve_start_goal(board, target, net)
        via_pts = _compute_via_points(board, net, strategy.via_refdes, start)

        all_avoid = derive_avoid_zones(board, topology, net=net)
        sources = set(strategy.avoid_sources or [])
        avoid_zones = [z for z in all_avoid if z.source in sources] if sources else list(all_avoid)

        layer = 1
        if isinstance(target.extra, dict) and isinstance(target.extra.get("layer"), int):
            layer = int(target.extra["layer"])

        route_res = plan_route(
            board, start, goal,
            net=net,
            line_width=recommended_width,
            waypoints=via_pts if via_pts else None,
            avoid_zones=avoid_zones,
            clearance=8.0,
            layer=layer,
        )
        polyline = route_res["points"]

        steps = _build_steps(polyline, via_pts, strategy.via_refdes, start, goal, target, min_width)
        target_pads = _build_target_pads(board, net, target, strategy, start, goal)

        secondary_paths: list[list[tuple[float, float]]] = []
        explanation_lines: list[str] = [
            f"【网络与角色】{net or '(未命名网络)'} · {ROLE_LABELS.get(role, role)}（估算负载电流 {current_ma:.0f}mA）",
            f"【策略摘要】{strategy.summary}",
        ]
        for pt in strategy.explain_points:
            explanation_lines.append(f"· {pt}")

        explanation_lines.append(
            f"【线宽依据】按 {current_ma:.0f}mA 经 IPC-2221（含降额）算得参考线宽 {cur_w:g}mil，"
            f"综合角色规则后最小线宽定为 {min_width:g}mil，推荐画线宽度 {recommended_width:g}mil。"
        )
        if strategy.via_refdes:
            explanation_lines.append(
                f"【途经顺序】推荐依次经过：{' → '.join(strategy.via_refdes)}，对应焊盘坐标 {via_pts}。"
            )
        if avoid_zones:
            explanation_lines.append(
                f"【禁走避让】本次标出 {len(avoid_zones)} 处禁走/避让框（SW 高频节点、晶振或板级禁布区），推荐折线已尽量绕开；"
                "紧贴起终点 30mil 内的接触段已做起点豁免，出焊盘后请立即并入推荐走廊。"
            )
        show_pair_companion = (role == "usb_diff" or generic_diff_only)
        if show_pair_companion:
            offset = track_gap + recommended_width
            secondary_paths = [_offset_polyline(polyline, offset)]
            if is_usb_diff_net(net, topology):
                explanation_lines.append(
                    f"【差分伴随示意】secondary_paths 中给出了将主路径平移 间距 track_gap+线宽 "
                    f"（{track_gap:g}+{recommended_width:g}={offset:g}mil）得到的伴随线示意位置。"
                    "注意：该伴随线仅用于示意差分 P/N 间距与平行走向，正式布线时请开启差分对布线模式成对绘制并做等长调谐。"
                )
            else:
                explanation_lines.append(
                    f"【差分伴随示意】通用差分对 secondary_paths 按间距 track_gap+线宽 "
                    f"（{offset:g}mil）给出伴随线示意位置，仅示意平行走向；"
                    "具体线宽与对内间距请按目标差分阻抗与板厂叠层重新计算。"
                )
        if diff_ev is not None:
            head = "【差分长度核对】" if (role == "usb_diff" or generic_diff_only) else "【长度对比核对】"
            explanation_lines.append(f"{head}{diff_ev.message}")
            explanation_lines.append(f"【长度估算边界】{diff_ev.details.get('boundary_note', '')}")
        if strategy.warnings:
            explanation_lines.append("【安全与风险告警（不可忽略）】")
            for wtext in strategy.warnings:
                explanation_lines.append(f"⚠ {wtext}")
        if route_res["used_fallback"] or not route_res["clear_of_obstacles"]:
            explanation_lines.append(
                "【几何提示】部分路段障碍密集，已给出参考绕行/L 形折线，请结合实际丝印与铜皮位置微调确认间距。"
            )

        cautions: list[str] = list(strategy.warnings)
        if avoid_zones:
            sw_cnt = sum(1 for z in avoid_zones if z.source == "buck_sw")
            if sw_cnt:
                cautions.append(f"画布上有 {sw_cnt} 处 Buck SW 高频开关节点禁走框，走线严禁穿越。")
        if route_res["used_fallback"]:
            cautions.append("存在未完全绕开障碍的参考线段（L 形兜底），落铜前请人工复核间距。")
        if diff_ev is not None and diff_ev.caution:
            cautions.append(diff_ev.caution)
        # 去重保持顺序
        cautions = list(dict.fromkeys(cautions))

        eff_params = dict(params)
        eff_params["current_ma"] = current_ma
        if diff_ev is not None:
            eff_params["diff_skew_tol_mil"] = diff_ev.tol_mil
            eff_params["diff_length"] = diff_ev.details

        role_label = ROLE_LABELS.get(role, "普通信号")
        if generic_diff_only:
            role_label = "通用差分对"
        summary_text = strategy.summary
        checks_role = "usb_diff" if show_pair_companion else role
        checks = _build_checks(checks_role, net, strategy, min_width, current_ma)
        if show_pair_companion and diff_ev is not None and diff_ev.kind in ("ok", "mismatch"):
            st_txt = "已达标" if diff_ev.kind == "ok" else "超标需补偿"
            checks[2] = (
                f"③ 差分等长核对：当前 P {diff_ev.len_p_mil:.1f} / N {diff_ev.len_n_mil:.1f}mil，"
                f"长度差 {diff_ev.skew_mil:.1f}mil（容差 ≤{diff_ev.tol_mil:g}mil，{st_txt}）？"
            )

        return GuidancePlan(
            target=target,
            net=net,
            role=role,
            role_label=role_label,
            summary=summary_text,
            explanation="\n".join(explanation_lines),
            steps=steps,
            min_width_mil=min_width,
            recommended_width_mil=recommended_width,
            track_gap_mil=track_gap,
            recommended_vias=recommended_vias,
            via_diameter_mil=via_d,
            via_drill_mil=via_drill,
            layer=layer,
            waypoints=via_pts,
            polyline=polyline,
            secondary_paths=secondary_paths,
            avoid_zones=avoid_zones,
            target_pads=target_pads,
            cautions=cautions,
            checks=checks,
            source=source,
            llm_meta=llm_meta,
            params=eff_params,
        )


def make_guidance_plan(board: BoardModel, target: SelectedTarget, topology=None, llm_planner=None, **kw) -> GuidancePlan:
    """便捷函数：一次调用直接生成 GuidancePlan。"""
    user_prompt = kw.pop("user_prompt", None)
    params = dict(kw.pop("params", None) or {})
    params.update(kw)
    return Coach(llm_planner=llm_planner).make_plan(
        board, target, topology=topology, user_prompt=user_prompt, params=params or None
    )
