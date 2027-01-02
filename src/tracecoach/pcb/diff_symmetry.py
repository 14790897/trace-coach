"""差分对（USB / 通用差分）对内耦合间距偏差与换层/伴地回流对称检查（纯标准库）。

检查三类在 Issue #10 等长核对之外的高频差分布线问题：
1. ``diff_spacing_mismatch``：同一层平行重叠段的铜皮边到边间距偏离目标耦合间距；
2. ``diff_via_asymmetry``：P/N 过孔数不一致或走线信号层集合不一致（两侧均已布线时判定）；
3. ``diff_missing_return_via``：差分信号换层过孔附近缺少就近 GND 伴地回流过孔。

边界说明：间距按中心线法向距离减线宽均值计算（边到边），伴地距离为几何半径经验阈值，
不等同于场求解器阻抗/回路电感仿真，最终需结合板厂叠层与嘉立创原生 DRC 复核。
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Optional

from tracecoach.model import BoardModel, InspectFinding, SelectedTarget, to_plain
from tracecoach.pcb.diff_length import find_diff_pair
from tracecoach.pcb.roles import classify_net

DEFAULT_TARGET_GAP_MIL = 8.0            # 默认目标耦合间距（与 usb_diff 规则 track_gap_mil 一致）
DEFAULT_GAP_TOL_MIL = 3.0               # 间距偏差容差
DEFAULT_MIN_OVERLAP_MIL = 40.0          # 平行投影重叠最短长度才算耦合段
DEFAULT_MIN_COUPLED_LEN_MIL = 60.0      # 累计平行重叠长度下限，低于此不做全程间距结论
DEFAULT_EXEMPT_PAD_MIL = 35.0           # 起终点/焊盘扇出豁免半径
DEFAULT_MAX_ANGLE_DEG = 12.0            # 平行判定的最大方向夹角（度）
DEFAULT_RETURN_VIA_DIST_MIL = 80.0      # 换层过孔与最近 GND 过孔的最大允许距离

_COS_12 = math.cos(math.radians(DEFAULT_MAX_ANGLE_DEG))


@dataclass
class DiffGeometryReport:
    applicable: bool = False
    net: str = ""
    peer_net: str = ""
    pos_net: str = ""
    neg_net: str = ""
    findings: list[InspectFinding] = field(default_factory=list)
    summary: str = ""
    details: dict[str, Any] = field(default_factory=dict)
    params: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return to_plain(self)

    def to_inspect_report(self) -> Any:
        from tracecoach.model import InspectReport
        n_err = sum(1 for f in self.findings if f.severity == "error")
        n_warn = sum(1 for f in self.findings if f.severity == "warning")
        status = "fail" if n_err else ("warn" if n_warn else "pass")
        return InspectReport(
            target_net=self.net,
            status=status,
            summary=self.summary,
            findings=list(self.findings),
            checked_track_count=int(self.details.get("checked_track_count", 0) or 0),
            netlist_unchanged=True,
        )


# ---------------------------------------------------------------------------
# 几何工具
# ---------------------------------------------------------------------------


def _t_get(t: Any, name: str, default: Any = None) -> Any:
    return t.get(name, default) if isinstance(t, dict) else getattr(t, name, default)


def _num(v: Any, default: float = 0.0) -> float:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return default
    return f if math.isfinite(f) else default


def _seg_tuple(t: Any) -> tuple[float, float, float, float, float, int]:
    return (
        _num(_t_get(t, "x1")), _num(_t_get(t, "y1")),
        _num(_t_get(t, "x2")), _num(_t_get(t, "y2")),
        max(1.0, _num(_t_get(t, "width"), 10.0)), int(_num(_t_get(t, "layer"), 1)),
    )


def _seg_len_coords(x1: float, y1: float, x2: float, y2: float) -> float:
    return math.hypot(x2 - x1, y2 - y1)


def _dist(a: tuple[float, float], b: tuple[float, float]) -> float:
    return math.hypot(a[0] - b[0], a[1] - b[1])


def _merge_segments(segs_a: list[Any], segs_b: list[Any]) -> list[tuple[float, float, float, float, float, int]]:
    out: list[tuple[float, float, float, float, float, int]] = []
    seen: set[tuple[float, float, float, float, int]] = set()
    for item in list(segs_a) + list(segs_b):
        t = _seg_tuple(item)
        x1, y1, x2, y2, _w, layer = t
        # 归一方向避免重复段
        key = (round(min(x1, x2), 2), round(min(y1, y2), 2), round(max(x1, x2), 2), round(max(y1, y2), 2), layer)
        if _seg_len_coords(x1, y1, x2, y2) < 0.5 or key in seen:
            continue
        seen.add(key)
        out.append(t)
    return out


def _exempt_positions(board: BoardModel, net: str, target: Optional[SelectedTarget]) -> list[tuple[float, float]]:
    pts: list[tuple[float, float]] = []
    for p in (board.pads or []):
        if (p.net or "") == net:
            pts.append((float(p.x), float(p.y)))
    if target is not None:
        if target.start:
            pts.append((_num(target.start[0]), _num(target.start[1])))
        if target.end:
            pts.append((_num(target.end[0]), _num(target.end[1])))
    return pts


def _pos_near_exempt(pos: tuple[float, float], ex_pts: list[tuple[float, float]], radius: float) -> bool:
    return any(_dist(pos, p) <= radius for p in ex_pts)


# ---------------------------------------------------------------------------
# 三项检查
# ---------------------------------------------------------------------------


def _spacing_analysis(
    tracks_p: list[tuple[float, float, float, float, float, int]],
    tracks_n: list[tuple[float, float, float, float, float, int]],
    *,
    target_gap: float,
    ex_pts: list[tuple[float, float]],
    min_overlap: float,
    min_coupled_len: float,
    gap_tol: float,
    exempt_radius: float,
) -> tuple[Optional[InspectFinding], dict[str, Any]]:
    weight_len = 0.0
    weighted_gap = 0.0
    pairs_used = 0
    best_ov = 0.0
    rep_pos: Optional[tuple[float, float]] = None

    # 按层分组
    by_layer_p: dict[int, list] = {}
    for t in tracks_p:
        by_layer_p.setdefault(t[5], []).append(t)

    for tn in tracks_n:
        layer_n = tn[5]
        for tp in by_layer_p.get(layer_n, []):
            x1, y1, x2, y2, wp, _ = tp
            nx1, ny1, nx2, ny2, wn, _ = tn
            lp = _seg_len_coords(x1, y1, x2, y2)
            ln = _seg_len_coords(nx1, ny1, nx2, ny2)
            if lp < 20.0 or ln < 20.0:
                continue
            ux, uy = (x2 - x1) / lp, (y2 - y1) / lp
            ux_n, uy_n = (nx2 - nx1) / ln, (ny2 - ny1) / ln
            if ux * ux_n + uy * uy_n < _COS_12:
                continue
            # tn 端点沿 tp 方向投影（以 tp 起点为原点）
            proj1 = (nx1 - x1) * ux + (ny1 - y1) * uy
            proj2 = (nx2 - x1) * ux + (ny2 - y1) * uy
            lo, hi = min(proj1, proj2), max(proj1, proj2)
            ov_lo, ov_hi = max(0.0, lo), min(lp, hi)
            ov = ov_hi - ov_lo
            if ov < min_overlap:
                continue
            # 法向偏移：用 tn 线段中点减 tp 线段上对应中点的法向投影
            mx_n, my_n = (nx1 + nx2) / 2.0, (ny1 + ny2) / 2.0
            mx_p, my_p = (x1 + x2) / 2.0, (y1 + y2) / 2.0
            nvx, nvy = -uy, ux
            d_center = abs((mx_n - mx_p) * nvx + (my_n - my_p) * nvy)
            gap = max(0.0, d_center - (wp + wn) / 2.0)

            mid_along = (ov_lo + ov_hi) / 2.0
            pos = (x1 + ux * mid_along, y1 + uy * mid_along)
            if _pos_near_exempt(pos, ex_pts, exempt_radius):
                continue
            weight_len += ov
            weighted_gap += gap * ov
            pairs_used += 1
            if ov > best_ov:
                best_ov = ov
                rep_pos = pos

    info: dict[str, Any] = {
        "coupled_len_mil": round(weight_len, 2),
        "parallel_pairs_checked": pairs_used,
        "target_gap_mil": round(float(target_gap), 2),
        "gap_tol_mil": round(float(gap_tol), 2),
    }
    if weight_len < min_coupled_len:
        return None, info

    avg_gap = weighted_gap / weight_len
    dev = abs(avg_gap - float(target_gap))
    info.update({
        "avg_gap_mil": round(avg_gap, 2),
        "gap_deviation_mil": round(dev, 2),
    })
    pos_out = rep_pos if rep_pos is not None else (0.0, 0.0)
    if dev > gap_tol:
        f = InspectFinding(
            code="diff_spacing_mismatch", severity="warning",
            message=(
                f"差分对内平行耦合段间距偏离目标：实测边到边间距加权均值 {avg_gap:.2f}mil"
                f"（目标 {target_gap:g}mil，偏差 {dev:.2f}mil > 容差 {gap_tol:g}mil），"
                f"涉及平行重叠长度 {weight_len:.1f}mil。建议调整 P/N 线间距使其贴合目标耦合间距并保持连续。"
            ),
            position=(round(pos_out[0], 2), round(pos_out[1], 2)),
            measured=f"Gap {avg_gap:.1f}mil", expected=f"{target_gap:g}±{gap_tol:g}mil",
            details=dict(info),
        )
        return f, info
    f_ok = InspectFinding(
        code="diff_spacing_ok", severity="ok",
        message=f"差分对内平行段间距达标：实测均值 {avg_gap:.2f}mil（目标 {target_gap:g}mil，容差 ±{gap_tol:g}mil）。",
        position=(round(pos_out[0], 2), round(pos_out[1], 2)),
        measured=f"Gap {avg_gap:.1f}mil", expected=f"{target_gap:g}±{gap_tol:g}mil",
        details=dict(info),
    )
    return f_ok, info


def _via_symmetry_analysis(
    tracks_p, tracks_n, vias_p: list, vias_n: list, pos: tuple[float, float], pos_label_net: str, peer_label_net: str
) -> Optional[InspectFinding]:
    vp, vn = len(vias_p), len(vias_n)
    lp_layers = sorted({t[5] for t in tracks_p if _seg_len_coords(t[0], t[1], t[2], t[3]) > 1.0})
    ln_layers = sorted({t[5] for t in tracks_n if _seg_len_coords(t[0], t[1], t[2], t[3]) > 1.0})
    both_copper = bool(tracks_p) and bool(tracks_n)

    if not both_copper:
        if tracks_p or tracks_n or vp or vn:
            return InspectFinding(
                code="in_progress", severity="info",
                message=f"差分换层对称暂不能完整判定：伴生一侧尚未布线（P 过孔 {vp} 个 / N 过孔 {vn} 个），继续对称布线后再核对。",
                position=(round(pos[0], 2), round(pos[1], 2)), measured=f"Via {vp}/{vn}", expected="P/N 对称换层",
            )
        return None

    if vp != vn:
        return InspectFinding(
            code="diff_via_asymmetry", severity="warning",
            message=f"差分 P/N 换层过孔数不一致：{pos_label_net} 侧过孔 {vp} 个，{peer_label_net} 侧过孔 {vn} 个（差 {abs(vp - vn)} 个）。差分换层应成对对称，否则引入回流与延迟不对称。",
            position=(round(pos[0], 2), round(pos[1], 2)), measured=f"Via {vp}/{vn}", expected="P/N 过孔数相等",
            details={"via_count_p": vp, "via_count_n": vn, "layers_p": lp_layers, "layers_n": ln_layers},
        )
    if lp_layers != ln_layers:
        return InspectFinding(
            code="diff_via_asymmetry", severity="warning",
            message=f"差分 P/N 走线信号层不一致：{pos_label_net} 侧使用层 {lp_layers}，{peer_label_net} 侧使用层 {ln_layers}（层号 layerId）。建议 P/N 全程同层或对称换层走线。",
            position=(round(pos[0], 2), round(pos[1], 2)), measured=f"L{lp_layers}/L{ln_layers}", expected="P/N 走线层一致",
            details={"via_count_p": vp, "via_count_n": vn, "layers_p": lp_layers, "layers_n": ln_layers},
        )
    return None


def _return_via_analysis(
    vias_p: list, vias_n: list, gnd_vias: list, max_dist_mil: float
) -> tuple[Optional[InspectFinding], dict[str, Any]]:
    sig_vias = [v for v in list(vias_p) + list(vias_n)]
    info: dict[str, Any] = {
        "signal_via_count": len(sig_vias),
        "gnd_via_count": len(gnd_vias),
        "return_via_max_dist_mil": round(float(max_dist_mil), 2),
    }
    if not sig_vias:
        return None, info

    missing: list[tuple[float, float]] = []
    worst_d = 0.0
    for v in sig_vias:
        vx, vy = float(v.x), float(v.y)
        if not gnd_vias:
            d = float("inf")
        else:
            d = min(math.hypot(vx - float(g.x), vy - float(g.y)) for g in gnd_vias)
        if d > max_dist_mil:
            missing.append((round(vx, 2), round(vy, 2)))
            if math.isfinite(d):
                worst_d = max(worst_d, d)
    info.update({"missing_return_via_count": len(missing), "missing_positions": missing, "worst_gnd_dist_mil": round(worst_d, 2) if math.isfinite(worst_d) else None})

    if not missing:
        return None, info
    p0 = missing[0]
    if not gnd_vias:
        msg_tail = "（当前模型全板无 GND 过孔可对照，若使用大面积 GND 铺铜回流请结合铺铜检查确认）"
    else:
        msg_tail = f"（最远信号过孔距最近 GND 过孔 {worst_d:.1f}mil）"
    f = InspectFinding(
        code="diff_missing_return_via", severity="warning",
        message=f"差分换层缺少就近伴地回流过孔：{len(missing)}/{len(sig_vias)} 个信号过孔在 {max_dist_mil:g}mil 半径内无 GND 过孔{msg_tail}。建议差分换层处就近放置成对伴地过孔以降低回流环路面积。",
        position=(round(p0[0], 2), round(p0[1], 2)),
        measured=f"缺伴地{len(missing)}", expected=f"≤ {max_dist_mil:g}mil 有 GND 过孔",
        details=dict(info),
    )
    return f, info


# ---------------------------------------------------------------------------
# 主入口
# ---------------------------------------------------------------------------


def inspect_diff_geometry(
    board: BoardModel,
    target: Optional[SelectedTarget] = None,
    topology=None,
    *,
    net: str | None = None,
    peer_net: str | None = None,
    params: dict | None = None,
    drawn_tracks=None,
) -> DiffGeometryReport:
    p = dict(params or {})
    target_net = (net or (target.net if target is not None else "") or "").strip()
    explicit_peer = (peer_net or p.get("diff_peer_net") or "").strip()

    if not target_net:
        return DiffGeometryReport(applicable=False, summary="未指定目标网络，跳过差分几何对称检查。", params=p)

    if explicit_peer and explicit_peer != target_net:
        pair_pos, pair_neg, pair_peer, pair_is_usb = target_net, explicit_peer, explicit_peer, False
    else:
        pm = find_diff_pair(target_net, topology=topology, board=board)
        if pm is None:
            return DiffGeometryReport(
                applicable=False, net=target_net, peer_net=explicit_peer,
                summary=f"网络 {target_net} 不属于已知差分对，未执行差分间距/对称检查。", params=p,
            )
        pair_pos, pair_neg, pair_peer, pair_is_usb = pm.pos, pm.neg, pm.peer, pm.is_usb

    target_gap = _num(p.get("target_gap_mil", p.get("track_gap_mil", DEFAULT_TARGET_GAP_MIL)), DEFAULT_TARGET_GAP_MIL)
    if target_gap <= 0:
        target_gap = DEFAULT_TARGET_GAP_MIL
    gap_tol = abs(_num(p.get("gap_tol_mil"), DEFAULT_GAP_TOL_MIL)) or DEFAULT_GAP_TOL_MIL
    min_overlap = max(10.0, _num(p.get("min_overlap_mil"), DEFAULT_MIN_OVERLAP_MIL))
    min_coupled = max(min_overlap, _num(p.get("min_coupled_len_mil"), DEFAULT_MIN_COUPLED_LEN_MIL))
    exempt_radius = max(0.0, _num(p.get("exempt_radius_mil"), DEFAULT_EXEMPT_PAD_MIL))
    return_max_dist = max(10.0, _num(p.get("return_via_max_dist_mil"), DEFAULT_RETURN_VIA_DIST_MIL))

    # 网名归属纪律（与 diff_length.py 一致）：无 net 的增量段只归本侧；伴生只接收显式标伴生网名的段
    dt = list(drawn_tracks) if drawn_tracks is not None else None
    if dt is None:
        tracks_p = _merge_segments([t for t in (board.tracks or []) if (t.net or "") == target_net], [])
        tracks_n = _merge_segments([t for t in (board.tracks or []) if (t.net or "") == pair_peer], [])
    else:
        base_p = [t for t in (board.tracks or []) if (t.net or "") == target_net]
        base_n = [t for t in (board.tracks or []) if (t.net or "") == pair_peer]
        inc_p = [t for t in dt if str(_t_get(t, "net", "") or "") in ("", target_net)]
        inc_n = [t for t in dt if str(_t_get(t, "net", "") or "") == pair_peer]
        tracks_p = _merge_segments(base_p, inc_p)
        tracks_n = _merge_segments(base_n, inc_n)

    vias_p = [v for v in (board.vias or []) if (v.net or "") == target_net]
    vias_n = [v for v in (board.vias or []) if (v.net or "") == pair_peer]
    gnd_vias = [
        v for v in (board.vias or [])
        if classify_net(v.net or "", topology) == "gnd" or (v.net or "").strip().upper() in ("GND", "AGND", "DGND", "PGND", "VSS", "GNDA")
    ]

    ex_p = _exempt_positions(board, target_net, target)
    ex_n = _exempt_positions(board, pair_peer, None)
    ex_all = ex_p + ex_n
    rep_pos = ex_p[0] if ex_p else (0.0, 0.0)

    findings: list[InspectFinding] = []
    f_sp, sp_info = _spacing_analysis(
        tracks_p, tracks_n,
        target_gap=target_gap, ex_pts=ex_all,
        min_overlap=min_overlap, min_coupled_len=min_coupled, gap_tol=gap_tol, exempt_radius=exempt_radius,
    )
    if f_sp is not None:
        findings.append(f_sp)
    elif tracks_p and tracks_n:
        # 两侧已布线但平行重叠段不足（散开或未画到平行区）
        findings.append(InspectFinding(
            code="in_progress", severity="info",
            message=f"差分平行耦合段累计长度 {sp_info['coupled_len_mil']:.1f}mil 尚不足 {min_coupled:g}mil（平行段过短或重叠 <{min_overlap:g}mil），暂不评判全程耦合间距。",
            position=(round(rep_pos[0], 2), round(rep_pos[1], 2)),
            measured=f"耦合 {sp_info['coupled_len_mil']:.0f}mil", expected=f"≥ {min_coupled:g}mil 平行重叠",
            details=dict(sp_info),
        ))

    # 换层对称（避免与间距 in_progress 重复追加第二条 in_progress）
    f_via = _via_symmetry_analysis(tracks_p, tracks_n, vias_p, vias_n, rep_pos, target_net, pair_peer)
    if f_via is not None:
        if f_via.code == "in_progress" and any(x.code == "in_progress" for x in findings):
            pass
        else:
            findings.append(f_via)

    # 换层伴地回流（仅当两侧确实有信号换层过孔时检查；没过孔时跳过）
    f_ret = None
    ret_info: dict[str, Any] = {"signal_via_count": len(vias_p) + len(vias_n)}
    if vias_p or vias_n:
        f_ret, ret_info = _return_via_analysis(vias_p, vias_n, gnd_vias, return_max_dist)
        if f_ret is not None:
            findings.append(f_ret)

    n_warn = sum(1 for f in findings if f.severity == "warning")
    sp_desc = ""
    if sp_info.get("avg_gap_mil") is not None:
        sp_desc = f"间距均值 {sp_info['avg_gap_mil']:.2f}mil（目标 {target_gap:g}±{gap_tol:g}mil）"
    else:
        sp_desc = f"平行重叠 {sp_info.get('coupled_len_mil', 0):.1f}mil"
    summary = (
        f"差分几何对称检查（{pair_pos} / {pair_neg}）：{sp_desc}；"
        f"过孔数 P={len(vias_p)} / N={len(vias_n)}；伴地过孔检查信号过孔 {ret_info.get('signal_via_count', 0)} 个"
        f"（缺伴地 {ret_info.get('missing_return_via_count', 0)} 个）；共 {n_warn} 条警告。"
    )
    details = dict(sp_info)
    details.update({
        "via_count_p": len(vias_p), "via_count_n": len(vias_n),
        "missing_return_via_count": ret_info.get("missing_return_via_count", 0),
        "checked_track_count": len(tracks_p) + len(tracks_n),
        "boundary_note": "间距按几何边到边距离、回流按几何半径经验阈值估算，不等同于阻抗场求解/回流电感仿真，最终结合嘉立创 DRC 与板厂叠层复核。",
    })

    return DiffGeometryReport(
        applicable=True, net=target_net, peer_net=pair_peer, pos_net=pair_pos, neg_net=pair_neg,
        findings=findings, summary=summary, details=details, params=p,
    )


__all__ = ["DiffGeometryReport", "inspect_diff_geometry", "DEFAULT_TARGET_GAP_MIL", "DEFAULT_GAP_TOL_MIL", "DEFAULT_RETURN_VIA_DIST_MIL"]
