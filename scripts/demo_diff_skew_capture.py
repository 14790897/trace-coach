#!/usr/bin/env python3
"""在真实嘉立创EDA客户端（严格串行、单会话、临时副本、save=False）采集 USB/差分等长核对证据。

演示对象：原创测试工程 sensor_node_good 中 Type-C 座 J1 的真实 USB2.0 D+/D- 引脚
`J1.A6 (Dp1)` / `J1.A7 (Dn1)`（未手动命名，PCB 网络名为 `N$J1.A6` / `N$J1.A7`）。

流程：
1. 离线预演干净无遮挡的 P/N 铜线走廊（避开异网焊盘/禁走区，保证无线宽/短路/锐角干扰）；
2. 在临时副本画布画入两条长度失配的 P/N 走线 → 在线快照 `inspect_tracks` 识别 `diff_length_mismatch`
   → 非铜层（层 3）叠加 `Skew ... > 5mil` 与 `P ... / N ...mil` 标注并截图，断言 `netlistUnchanged=True`；
3. 对较短侧补偿等长后重新快照复检 → `diff_length_ok` 且 `status='pass'` → 截图，断言网表不变；
4. 清理本脚本创建的叠加与铜线（实测层 3 图元数恢复叠加前水平、跟踪残留为 0、测试铜线回到基线），
   关闭自己创建的会话并检查 close() 返回值；校验原工程文件哈希逐字节不变后才写出证据 JSON。

输出：
  docs/images/demo_04_diff_skew.png
  docs/images/demo_05_diff_skew_pass.png
  docs/images/demo_diff_evidence.json

用法：
  python scripts/demo_diff_skew_capture.py
"""
from __future__ import annotations

import copy
import hashlib
import json
import math
import os
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))

from tracecoach.eda.cli_client import LcedaCli
from tracecoach.eda.overlay import inspect_to_overlay_shapes
from tracecoach.eda.session import EdaSession
from tracecoach.eprj3.project import load_project
from tracecoach.model import BoardModel, SelectedTarget, Track
from tracecoach.pcb.inspector import inspect_tracks

CREATE_TRACKS_JS = r"""
const a = __CLI__.args || {};
const out = [];
for (const s of (a.segs || [])) {
  try {
    const l = await eda.pcb_PrimitiveLine.create(a.net, a.layer || 1, s[0], s[1], s[2], s[3], a.width || 10, false);
    if (l) out.push(String(l.getState_PrimitiveId() || ''));
  } catch (e) {}
}
return out;
"""

LIST_NET_TRACK_IDS_JS = r"""
const a = __CLI__.args || {};
const ls = (await eda.pcb_PrimitiveLine.getAll()) || [];
return ls.filter(l => (a.nets || []).includes(l.getState_Net())).map(l => String(l.getState_PrimitiveId() || ''));
"""

DELETE_IDS_JS = r"""
const a = __CLI__.args || {};
const ids = Array.isArray(a.ids) ? a.ids : [];
if (ids.length) { try { await eda.pcb_PrimitiveLine.delete(ids); } catch (e) {} }
return ids.length;
"""

LAYER3_COUNTS_JS = r"""
const ps = (await eda.pcb_PrimitivePolyline.getAll()) || [];
const ss = (await eda.pcb_PrimitiveString.getAll()) || [];
let poly = 0, str = 0;
for (const p of ps) { try { if (Number(p.getState_Layer()) === 3) poly += 1; } catch (e) {} }
for (const s of ss) { try { if (Number(s.getState_Layer()) === 3) str += 1; } catch (e) {} }
return { poly, str };
"""


def _hash_tree(root_dir: str) -> dict[str, str]:
    digests: dict[str, str] = {}
    for r, dirs, files in os.walk(root_dir):
        dirs[:] = sorted(d for d in dirs if d not in ("__pycache__", ".git"))
        for f in sorted(files):
            p = os.path.join(r, f)
            with open(p, "rb") as fh:
                digests[os.path.relpath(p, root_dir)] = hashlib.sha256(fh.read()).hexdigest()
    return digests


def _poly_to_tracks(net: str, pts: list, width: float = 10.0, layer: int = 1) -> list[Track]:
    out: list[Track] = []
    for i in range(len(pts) - 1):
        x1, y1 = float(pts[i][0]), float(pts[i][1])
        x2, y2 = float(pts[i + 1][0]), float(pts[i + 1][1])
        if math.hypot(x2 - x1, y2 - y1) >= 1.0:
            out.append(Track(net=net, layer=layer, x1=round(x1, 2), y1=round(y1, 2), x2=round(x2, 2), y2=round(y2, 2), width=width))
    return out


def _region_for_report(report) -> list[float]:
    shapes = inspect_to_overlay_shapes(report)
    xs: list[float] = []
    ys: list[float] = []
    for p in shapes["polylines"]:
        for x, y in p["points"]:
            xs.append(x)
            ys.append(y)
    for s in shapes["strings"]:
        fs = float(s.get("fontSize", 40))
        txt = str(s.get("text", ""))
        est_w = sum(fs if ord(ch) > 127 else fs * 0.6 for ch in txt)
        xs.extend([s["x"], s["x"] + est_w])
        ys.extend([s["y"], s["y"] + fs * 1.4])
    if not xs:
        return [0, 1000, 500, -500]
    x1, x2 = min(xs), max(xs)
    y1, y2 = min(ys), max(ys)
    return [round(x1 - 120, 2), round(x2 + 120, 2), round(y2 + 100, 2), round(y1 - 120, 2)]


def _draw_tracks(es: EdaSession, net: str, segs: list[Track]) -> list:
    args = {
        "net": net, "layer": 1, "width": 10,
        "segs": [[s.x1, s.y1, s.x2, s.y2] for s in segs],
    }
    return es.cli.invoke(es.session_id, CREATE_TRACKS_JS, args=args, timeout_ms=45000)


def _net_track_ids_live(es: EdaSession, nets: list[str]) -> set[str]:
    ids = es.cli.invoke(es.session_id, LIST_NET_TRACK_IDS_JS, args={"nets": nets}, timeout_ms=30000)
    return {str(x) for x in (ids or []) if x}


def _layer3_counts_live(es: EdaSession) -> dict:
    d = es.cli.invoke(es.session_id, LAYER3_COUNTS_JS, args={}, timeout_ms=30000)
    return {"poly": int(d.get("poly", -1)), "str": int(d.get("str", -1))} if isinstance(d, dict) else {"poly": -1, "str": -1}


def _delete_net_ids_diff(es: EdaSession, nets: list[str], baseline_ids: set[str]) -> None:
    """按 ID 差集精确清理临时副本上的测试铜线（只删基线之外且当前真实存在的 ID，轮询确认）。"""
    import time

    for _ in range(14):
        cur = _net_track_ids_live(es, nets)
        extra = sorted(cur - baseline_ids)
        if not extra:
            return
        es.cli.invoke(es.session_id, DELETE_IDS_JS, args={"ids": extra}, timeout_ms=30000)
        time.sleep(0.4)


def _pair_paths(cx: float, cy: float, bump_p: float, bump_n: float) -> tuple[list, list]:
    """生成平行间距 40mil 的一对正交折线：P 基准 y=cy，N 基准 y=cy-40，补偿凸台在中段 x∈[cx+120, cx+180]。

    无凸台（bump=0）长度 = 300 + 160 = 460mil；凸台高度 b 时长度 = 460 + 2*b mil。
    """
    def build(y0: float, b: float) -> list[tuple[float, float]]:
        if not b:
            return [(cx, y0), (cx + 300.0, y0), (cx + 300.0, y0 - 160.0)]
        yb = y0 + b
        return [
            (cx, y0), (cx + 120.0, y0), (cx + 120.0, yb), (cx + 180.0, yb),
            (cx + 180.0, y0), (cx + 300.0, y0), (cx + 300.0, y0 - 160.0),
        ]
    return build(cy, bump_p), build(cy - 40.0, bump_n)


def _plan_clean_pair(live0: BoardModel, topo, pos_net: str, neg_net: str):
    """在离线快照上确定一组干净（无 short/thin/acute 干扰）的失配与补偿后路径。"""
    anchors = [(700.0, -750.0), (700.0, -800.0), (700.0, -850.0), (750.0, -800.0), (800.0, -900.0), (600.0, -900.0)]
    for cx, cy in anchors:
        p_bad_poly, n_bad_poly = _pair_paths(cx, cy, 0.0, 20.0)   # P=460 / N=500 -> skew 40mil
        p_fix_poly, _ = _pair_paths(cx, cy, 20.0, 20.0)           # P=500 / N=500 -> skew 0mil
        p_segs = _poly_to_tracks(pos_net, p_bad_poly)
        n_segs = _poly_to_tracks(neg_net, n_bad_poly)
        p_fix_segs = _poly_to_tracks(pos_net, p_fix_poly)

        target_p = SelectedTarget(
            kind="net", net=pos_net, nets=[pos_net],
            start=p_bad_poly[0], end=p_bad_poly[-1], start_label=f"J1.A6({pos_net})", end_label=f"({p_bad_poly[-1][0]:.0f},{p_bad_poly[-1][1]:.0f})",
        )
        checked: dict[str, bool] = {}
        details_cache: dict[str, dict] = {}
        for label, pp in (("bad", p_segs), ("fix", p_fix_segs)):
            sim = copy.deepcopy(live0)
            sim.tracks = list(live0.tracks) + pp + n_segs
            rep = inspect_tracks(sim, target_p, pp, topo, min_width_mil=10.0, diff_skew_tol_mil=5.0)
            codes = {f.code for f in rep.findings}
            clean = not (codes & {"short_risk", "thin_track", "acute_angle", "enters_keepout", "bypasses_decoupling"})
            f_d = next((f for f in rep.findings if f.code in ("diff_length_mismatch", "diff_length_ok")), None)
            if label == "bad":
                ok = clean and f_d is not None and f_d.code == "diff_length_mismatch"
            else:
                ok = clean and f_d is not None and f_d.code == "diff_length_ok" and rep.status == "pass"
            checked[label] = ok
            if f_d is not None:
                details_cache[label] = f_d.details
        if checked["bad"] and checked["fix"]:
            return p_segs, n_segs, p_fix_segs, target_p, {"anchor": [cx, cy], "precheck": details_cache}
    raise RuntimeError("未找到满足干净约束的演示差分路径组合（未触碰 EDA 画布）")


def main() -> int:
    fixture_name = "sensor_node_good"
    fix_dir = os.path.join(ROOT, "examples", "fixtures", fixture_name)
    hashes_before = _hash_tree(fix_dir)
    pm = load_project(fix_dir)

    # 识别 J1 的 Type-C USB2.0 Dp1/Dn1 引脚对应的真实网络（本工程未改网名，为 N$J1.A6 / N$J1.A7）
    comp_j1 = pm.find_component("J1")
    pos_pin = next(p for p in comp_j1.pins if str(p.pin_name).strip().lower() in ("dp1", "dp", "usb_dp") and str(p.pin_number).upper().startswith("A"))
    neg_pin = next(p for p in comp_j1.pins if str(p.pin_name).strip().lower() in ("dn1", "dn", "dm", "usb_dm") and str(p.pin_number).upper().startswith("A"))
    pos_net, neg_net = pos_pin.net, neg_pin.net
    assert pos_net and neg_net and pos_net != neg_net, (pos_net, neg_net)

    topo = copy.deepcopy(pm.topology)
    topo.diff_pairs = [list(d) for d in topo.diff_pairs] + [[pos_net, neg_net]]
    topo.usb_diff_nets = sorted(set(list(topo.usb_diff_nets or []) + [pos_net, neg_net]))
    topo.roles_by_net[pos_net] = "usb_diff"
    topo.roles_by_net[neg_net] = "usb_diff"

    out_dir = os.path.join(ROOT, "docs", "images")
    os.makedirs(out_dir, exist_ok=True)
    tmp = tempfile.mkdtemp(prefix="tc_diff_demo_")
    copy_root = os.path.join(tmp, fixture_name)
    shutil.copytree(fix_dir, copy_root)
    proj_copy = os.path.join(copy_root, f"{fixture_name}.eprj3")

    cli = LcedaCli(timeout=90)
    es = EdaSession(cli=cli)
    nets = [pos_net, neg_net]
    baseline_ids: set[str] = set()
    evidence: dict = {
        "fixture": fixture_name,
        "session_mode": "headless-temp-copy-save=False",
        "usb_pair": {
            "pos_pin": f"J1.{pos_pin.pin_number} ({pos_pin.pin_name})",
            "neg_pin": f"J1.{neg_pin.pin_number} ({neg_pin.pin_name})",
            "pos_net": pos_net,
            "neg_net": neg_net,
        },
    }
    ok_exit = False
    try:
        es.open(proj_copy, headless=True)
        es.ensure_ready()
        sid = es.session_id
        evidence["session_id"] = sid
        live0 = es.snapshot()
        baseline_ids = _net_track_ids_live(es, nets)

        # 1) 离线预演路径（未上画布前先确保数值与约束成立）
        p_segs, n_segs, p_fix_segs, target_p, precheck = _plan_clean_pair(live0, topo, pos_net, neg_net)
        evidence["offline_precheck"] = precheck

        # 2) 画布落失配铜线并在线快照检查
        l3_before = _layer3_counts_live(es)
        ids_p1 = _draw_tracks(es, pos_net, p_segs)
        ids_n1 = _draw_tracks(es, neg_net, n_segs)
        live1 = es.snapshot()
        p_now1 = [t for t in live1.tracks if t.net == pos_net]
        n_now1 = [t for t in live1.tracks if t.net == neg_net]
        rep1 = inspect_tracks(live1, target_p, p_now1, topo, min_width_mil=10.0, diff_skew_tol_mil=5.0)
        mism = [f for f in rep1.findings if f.code == "diff_length_mismatch"]
        assert mism, f"真实画布快照未识别到 diff_length_mismatch: {[f.code for f in rep1.findings]}"
        assert not any(f.code in ("short_risk", "thin_track") for f in rep1.findings), "失配演示画布出现意外短路/细线干扰"
        assert len(p_now1) > 0 and len(n_now1) > 0

        sh1 = es.show_inspect(rep1)
        assert sh1.get("netlistUnchanged") is True, f"叠加改变网表: {sh1}"
        assert sh1.get("failedCount", 0) == 0, f"叠加图元绘制失败: {sh1}"
        png1 = es.capture_png(os.path.join(out_dir, "demo_04_diff_skew.png"), clear_selection=True, region=_region_for_report(rep1))
        evidence["mismatch"] = {
            "status": rep1.status,
            "codes": [f.code for f in rep1.findings],
            "len_p_mil": mism[0].details["len_p_mil"],
            "len_n_mil": mism[0].details["len_n_mil"],
            "skew_mil": mism[0].details["skew_mil"],
            "tol_mil": mism[0].details["diff_skew_tol_mil"],
            "canvas_track_count_p": len(p_now1),
            "canvas_track_count_n": len(n_now1),
            "created_ids": list(ids_p1) + list(ids_n1),
            "overlay_polyCount": sh1.get("polyCount"),
            "overlay_strCount": sh1.get("strCount"),
            "netlistUnchanged": sh1.get("netlistUnchanged"),
            "png": os.path.relpath(png1, ROOT).replace("\\", "/"),
            "png_bytes": os.path.getsize(png1),
        }

        # 3) 清理测试铜线后画入补偿等长版本（ID 差集精确删除，轮询确认）
        _delete_net_ids_diff(es, nets, baseline_ids)
        ids_p2 = _draw_tracks(es, pos_net, p_fix_segs)
        ids_n2 = _draw_tracks(es, neg_net, n_segs)
        live2 = es.snapshot()
        p_now2 = [t for t in live2.tracks if t.net == pos_net]
        n_now2 = [t for t in live2.tracks if t.net == neg_net]
        rep2 = inspect_tracks(live2, target_p, p_now2, topo, min_width_mil=10.0, diff_skew_tol_mil=5.0)
        ok_f = [f for f in rep2.findings if f.code == "diff_length_ok"]
        assert ok_f and rep2.status == "pass", f"补偿后未通过: {rep2.status}, {[f.code for f in rep2.findings]}"
        sh2 = es.show_inspect(rep2)
        assert sh2.get("netlistUnchanged") is True, f"补偿后叠加改变网表: {sh2}"
        assert sh2.get("failedCount", 0) == 0, f"补偿后叠加图元绘制失败: {sh2}"
        png2 = es.capture_png(os.path.join(out_dir, "demo_05_diff_skew_pass.png"), clear_selection=True, region=_region_for_report(rep2))
        evidence["after_compensation"] = {
            "status": rep2.status,
            "codes": [f.code for f in rep2.findings],
            "len_p_mil": ok_f[0].details["len_p_mil"],
            "len_n_mil": ok_f[0].details["len_n_mil"],
            "skew_mil": ok_f[0].details["skew_mil"],
            "tol_mil": ok_f[0].details["diff_skew_tol_mil"],
            "canvas_track_count_p": len(p_now2),
            "netlistUnchanged": sh2.get("netlistUnchanged"),
            "png": os.path.relpath(png2, ROOT).replace("\\", "/"),
            "png_bytes": os.path.getsize(png2),
            "created_ids": list(ids_p2) + list(ids_n2),
        }

        # 4) 清理画布叠加与测试铜线并确认恢复基线（实测层 3 图元数与剩余跟踪数双核验）
        import time

        clr = es.clear_overlay()
        l3_after = _layer3_counts_live(es)
        for _ in range(10):
            if l3_after == l3_before and clr.get("remainingTracked") == 0:
                break
            time.sleep(0.3)
            clr = es.clear_overlay()
            l3_after = _layer3_counts_live(es)
        _delete_net_ids_diff(es, nets, baseline_ids)
        end_ids = _net_track_ids_live(es, nets)
        assert clr.get("cleared") is True and clr.get("remainingTracked") == 0, f"叠加跟踪 ID 未清净: {clr}"
        assert l3_after == l3_before, f"层 3 图元数未恢复基线: before={l3_before}, after={l3_after}"
        assert end_ids == baseline_ids, f"测试铜线未完全清理: diff={end_ids ^ baseline_ids}"
        evidence["cleanup"] = {
            "overlay_remaining_tracked": clr.get("remainingTracked"),
            "overlay_cleared_flag": clr.get("cleared"),
            "layer3_counts_before": l3_before,
            "layer3_counts_after_clear": l3_after,
            "layer3_restored_to_baseline": l3_after == l3_before,
            "test_tracks_restored_to_baseline": end_ids == baseline_ids,
        }
        closed_ok = bool(es.close())
        assert closed_ok is True and es.session_id is None, f"自有会话 close() 未成功返回 True: closed_ok={closed_ok}"
        evidence["session_closed"] = True
        evidence["origin_fixture_sha256_unchanged"] = (_hash_tree(fix_dir) == hashes_before)
        assert evidence["origin_fixture_sha256_unchanged"], "原工程哈希发生变化！"
        ok_exit = True
    finally:
        own_sid = evidence.get("session_id")
        if es.session_id:
            try:
                es.close()
            except Exception:
                pass
        if own_sid and not evidence.get("session_closed"):
            # close() 返回 False 的兜底重试（仅针对本脚本自己创建的 sessionId）
            try:
                if cli.close_created_session_fast(own_sid, destroy=True):
                    evidence["session_closed_after_retry"] = True
            except Exception:
                pass
        shutil.rmtree(tmp, ignore_errors=True)
        if not evidence.get("origin_fixture_sha256_unchanged"):
            evidence["origin_fixture_sha256_unchanged"] = (_hash_tree(fix_dir) == hashes_before)

    assert ok_exit and evidence.get("session_closed") and evidence.get("origin_fixture_sha256_unchanged")
    # 只在全流程真实成功时才写证据 JSON；失败绝不覆盖上一次好证据
    with open(os.path.join(out_dir, "demo_diff_evidence.json"), "w", encoding="utf-8", newline="\n") as f:
        json.dump(evidence, f, ensure_ascii=False, indent=2)
        f.write("\n")

    print(json.dumps({
        "mismatch": evidence["mismatch"],
        "after_compensation": evidence["after_compensation"],
        "cleanup": evidence["cleanup"],
        "origin_fixture_sha256_unchanged": evidence["origin_fixture_sha256_unchanged"],
        "session_closed": evidence["session_closed"],
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
