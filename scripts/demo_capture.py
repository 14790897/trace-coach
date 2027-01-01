#!/usr/bin/env python3
"""在真实嘉立创EDA客户端（串行、单会话、临时副本）采集可复现的画布指导与纠偏证据截图。

用法：
  python scripts/demo_capture.py
输出：
  docs/images/demo_01_guidance_500ma.png
  docs/images/demo_02_guidance_2000ma.png
  docs/images/demo_03_inspect_feedback.png
  docs/images/demo_evidence.json
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))

from tracecoach.model import SelectedTarget, to_plain
from tracecoach.eprj3.project import load_project
from tracecoach.guidance.coach import Coach
from tracecoach.pcb.inspector import inspect_tracks
from tracecoach.eda.session import EdaSession
from tracecoach.eda.cli_client import LcedaCli


def main() -> int:
    fixture_name = sys.argv[1] if len(sys.argv) > 1 else "sensor_node_good"
    fix_dir = os.path.join(ROOT, "examples", "fixtures", fixture_name)
    mf_all = json.load(open(os.path.join(ROOT, "examples", "fixtures", "manifest.json"), encoding="utf-8"))
    mf = mf_all[fixture_name]["ground_truth"]

    pm = load_project(fix_dir)
    tmp = tempfile.mkdtemp(prefix="tracecoach_demo_")
    shutil.copytree(fix_dir, os.path.join(tmp, fixture_name))
    proj_copy = os.path.join(tmp, fixture_name, f"{fixture_name}.eprj3").replace("\\", "/")

    out_dir = os.path.join(ROOT, "docs", "images")
    os.makedirs(out_dir, exist_ok=True)

    cli = LcedaCli(timeout=90)
    es = EdaSession(cli=cli)
    evidence = {"fixture": fixture_name, "session_mode": "headless-temp-copy"}
    try:
        es.open(proj_copy, headless=True)
        es.ensure_ready()
        live = es.snapshot()
        evidence["initial"] = {"pads": len(live.pads), "tracks": len(live.tracks), "ratslines": len(live.ratslines)}

        ldo_pads = [p for p in live.pads if p.refdes == mf["ldo_ref"] and p.net == mf["rail_3v3"]]
        c4_pads = [p for p in live.pads if p.refdes == mf["near_decap_ref"] and p.net == mf["rail_3v3"]]
        u1_pads = [p for p in live.pads if p.refdes == mf["mcu_ref"] and p.net == mf["rail_3v3"]]
        cx4, cy4 = c4_pads[0].x, c4_pads[0].y
        goal_pad = min(u1_pads, key=lambda p: (p.x - cx4) ** 2 + (p.y - cy4) ** 2)
        start_pad = ldo_pads[0]
        target = SelectedTarget(kind="pad", net=mf["rail_3v3"], nets=[mf["rail_3v3"]],
                                start=(start_pad.x, start_pad.y), end=(goal_pad.x, goal_pad.y),
                                start_id=start_pad.primitive_id, end_id=goal_pad.primitive_id,
                                start_label=f"{start_pad.refdes}.{start_pad.number}",
                                end_label=f"{goal_pad.refdes}.{goal_pad.number}")

        coach = Coach()
        plan = coach.make_plan(live, target, pm.topology, params={"current_ma": 500})
        sh1 = es.show_plan(plan)
        p1 = es.capture_png(os.path.join(out_dir, "demo_01_guidance_500ma.png"), clear_selection=True)
        evidence["plan_500"] = to_plain(plan)
        evidence["show_500_netlist_unchanged"] = sh1.get("netlistUnchanged")

        plan2 = coach.make_plan(live, target, pm.topology, params={"current_ma": 2000})
        es.show_plan(plan2)
        p2 = es.capture_png(os.path.join(out_dir, "demo_02_guidance_2000ma.png"), clear_selection=True)
        evidence["plan_2000_width"] = plan2.recommended_width_mil

        # 模拟手画一段偏细且绕开 C4 的线（用 router 绕开 C4 邻域，避免误碰其它焊盘）
        from tracecoach.pcb.router import plan_route
        from tracecoach.model import KeepoutZone
        avoid_c4 = [KeepoutZone(name="模拟避开C4", x1=cx4 - 130, y1=cy4 - 130, x2=cx4 + 130, y2=cy4 + 130, reason="test", source="user")]
        det = plan_route(live, target.start, target.end, net=target.net, line_width=8.0, avoid_zones=avoid_c4, clearance=8.0, grid_step=10.0)
        pts = det["points"]
        segs = [[pts[i][0], pts[i][1], pts[i+1][0], pts[i+1][1], 8.0] for i in range(len(pts)-1)]
        ids = es.cli.invoke(es.session_id, (
            "const a=__CLI__.args||{}; const out=[]; for (const s of a.segs) { const l=await eda.pcb_PrimitiveLine.create(a.net,1,s[0],s[1],s[2],s[3],8,false); if(l) out.push(l.getState_PrimitiveId()); } return out;"
        ), args={"net": target.net, "segs": segs}, timeout_ms=45000)

        live2 = es.snapshot()
        net_tracks = [t for t in live2.tracks if t.net == target.net]
        rep = inspect_tracks(live2, target, net_tracks, pm.topology, current_ma=500)
        es.show_inspect(rep)
        # 截图带上 plan 范围（plan 走廊完整展示在修复提示里）
        xs = [p[0] for p in plan.polyline] + [p[0] for p in pts]
        ys = [p[1] for p in plan.polyline] + [p[1] for p in pts]
        reg = [min(xs) - 320, max(xs) + 320, max(ys) + 260, min(ys) - 260]
        p3 = es.capture_png(os.path.join(out_dir, "demo_03_inspect_feedback.png"), clear_selection=True, region=reg)
        evidence["inspect_report"] = to_plain(rep)

        # 差集精确清理手画铜线：只删除本网络本次新画的 8mil 细线（原工程没有 3V3 8mil 走线）
        net_code = "const a=__CLI__.args||{}; const ls=(await eda.pcb_PrimitiveLine.getAll())||[]; const ids=ls.filter(l=>l.getState_Net()===a.net && l.getState_LineWidth()===8).map(l=>l.getState_PrimitiveId()); if(ids.length) await eda.pcb_PrimitiveLine.delete(ids); return ids;"
        deleted = es.cli.invoke(es.session_id, net_code, args={"net": target.net}, timeout_ms=30000)
        es.clear_overlay()
        evidence["cleanup"] = {"created_ids": ids, "deleted_thin_ids": deleted, "pngs": [p1, p2, p3]}
        print(json.dumps(evidence["initial"], ensure_ascii=False))
        print("500mA width:", plan.recommended_width_mil, "| 2000mA width:", plan2.recommended_width_mil)
        print("Inspect status:", rep.status, "| codes:", [f.code for f in rep.findings])
        with open(os.path.join(out_dir, "demo_evidence.json"), "w", encoding="utf-8") as f:
            json.dump(evidence, f, ensure_ascii=False, indent=2)
        print("Saved 3 demo PNGs and demo_evidence.json under docs/images/")
        return 0
    finally:
        ok = es.close()
        print(f"Session closed: {ok}")


if __name__ == "__main__":
    sys.exit(main())
