import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

import base64
import json
import math
import subprocess
import tempfile
import unittest
from unittest import mock

from tracecoach.model import (
    BoardModel,
    GuidancePlan,
    GuidanceStep,
    InspectFinding,
    InspectReport,
    KeepoutZone,
    SelectedTarget,
    TopologyInfo,
)
from tracecoach.eda.cli_client import (
    CliError,
    CliNotFoundError,
    EdaOperationError,
    LcedaCli,
    find_cli,
)
from tracecoach.eda import scripts
from tracecoach.eda.overlay import inspect_to_overlay_shapes, plan_to_overlay_shapes
from tracecoach.eda.session import EdaSession, board_from_snapshot_dict, target_from_selection_dict


def _all_finite(obj) -> bool:
    if isinstance(obj, bool):
        return True
    if isinstance(obj, (int, float)):
        return math.isfinite(obj)
    if isinstance(obj, (list, tuple)):
        return all(_all_finite(v) for v in obj)
    if isinstance(obj, dict):
        return all(_all_finite(v) for v in obj.values())
    return True


def _completed_proc(stdout_text, returncode=0, stderr=""):
    return subprocess.CompletedProcess(args=["lceda-pro"], returncode=returncode, stdout=stdout_text, stderr=stderr)


class FakeCli:
    """不启动任何真实进程/EDA 的内存版 LcedaCli 替身。"""

    def __init__(self):
        self.opened_paths = []
        self.sessions = []
        self.created_session_ids = set()
        self.calls = []
        self.close_calls = []
        self.next_session_num = 1
        self.invoke_handlers = []

    def open_session(self, path=None, headless=True, mode=None, reuse=False):
        sid = f"fake-sid-{self.next_session_num}"
        self.next_session_num += 1
        self.opened_paths.append((path, headless, mode, reuse))
        self.created_session_ids.add(sid)
        self.sessions.append({"sessionId": sid, "origin": "cli", "status": "alive", "path": path})
        return sid

    def list_sessions(self):
        return [dict(s) for s in self.sessions]

    def invoke(self, session_id, code, args=None, timeout_ms=60000):
        self.calls.append((session_id, code, args, timeout_ms))
        for marker, response in self.invoke_handlers:
            if marker == code or (isinstance(marker, str) and marker in code):
                return response() if callable(response) else response
        return {}

    def close_session(self, session_id, destroy=True, force=False):
        self.close_calls.append((session_id, destroy, force))
        self.created_session_ids.discard(session_id)
        for s in self.sessions:
            if s["sessionId"] == session_id:
                s["status"] = "closed"
        return True


class TestOverlayShapes(unittest.TestCase):
    def test_plan_overlay_contains_required_elements(self):
        plan = GuidancePlan(
            target=SelectedTarget(kind="ratline", net="3V3", start=(100, 100), end=(500, 100)),
            net="3V3",
            min_width_mil=20.0,
            recommended_width_mil=20.0,
            polyline=[(100, 100), (250, 100), (380, 180), (500, 100)],
            waypoints=[(250, 100)],
            steps=[
                GuidanceStep(order=1, title="① 先连接途经器件 C4", from_xy=(100, 100), to_xy=(250, 100)),
                GuidanceStep(order=2, title="接入目标端 U1.3", from_xy=(380, 180), to_xy=(500, 100)),
            ],
            secondary_paths=[[(100, 120), (300, 200)]],
            avoid_zones=[KeepoutZone(name="SW节点禁走区很长得截断", x1=180, y1=-20, x2=320, y2=20, reason="buck SW")],
        )
        shapes = plan_to_overlay_shapes(plan, overlay_layer=3)
        self.assertIn("polylines", shapes)
        self.assertIn("strings", shapes)
        polys = shapes["polylines"]
        strs = shapes["strings"]

        widths = [p["width"] for p in polys]
        self.assertIn(14.0, widths, "主走廊 width 应为 14")
        self.assertIn(14.0, widths, "secondary_paths width 应为 14")
        self.assertTrue(any(p["width"] == 12.0 and len(p["points"]) >= 5 for p in polys), "应有禁走区闭合框")
        self.assertTrue(any(len(p["points"]) >= 24 for p in polys), "应有 24 边形圆环")

        texts = [s["text"] for s in strs]
        self.assertIn("W>=20mil", texts)
        self.assertTrue(any("先连接途经器件" in t for t in texts), f"步骤短标题缺失: {texts}")
        self.assertTrue(all(p["layer"] == 3 for p in polys))
        self.assertTrue(all(s["layer"] == 3 for s in strs))
        # 所有点 round 2 位且有限
        for p in polys:
            for x, y in p["points"]:
                self.assertTrue(math.isfinite(x) and math.isfinite(y))
                self.assertEqual(round(x, 2), x)
                self.assertEqual(round(y, 2), y)

    def test_plan_overlay_labels_spread_and_length_caps(self):
        plan = GuidancePlan(
            polyline=[(0, 0), (200, 0)],
            steps=[GuidanceStep(order=1, title="① 这是一个超级无敌长的步骤标题用来验证字数截断", from_xy=(0, 0), to_xy=(200, 0))],
            avoid_zones=[KeepoutZone(name="这是一个非常非常非常非常长的禁走区名字", x1=10, y1=-50, x2=50, y2=-10)],
        )
        shapes = plan_to_overlay_shapes(plan)
        step_texts = [s for s in shapes["strings"] if "超" in s["text"] or s["text"].startswith("1 ")]
        self.assertTrue(step_texts)
        st = step_texts[0]
        # 单步骤位于中点 x=100，法线偏移至少 40mil（含防重叠微调后不小于 40）
        self.assertAlmostEqual(st["x"], 100.0, places=1)
        self.assertGreaterEqual(st["y"], 40.0)
        self.assertLessEqual(len(st["text"]), 14)
        avoid_labels = [s for s in shapes["strings"] if s["y"] > 0 and s["text"] != "W>=10mil" and s not in step_texts]
        for s in avoid_labels:
            self.assertLessEqual(len(s["text"]), 14)

    def test_plan_overlay_labels_non_overlapping(self):
        steps = [
            GuidanceStep(order=i, title=f"{i} 步标题相同位置密集测试", from_xy=(100, 0), to_xy=(120, 0))
            for i in range(1, 7)
        ]
        plan = GuidancePlan(polyline=[(0, 0), (200, 0)], steps=steps)
        shapes = plan_to_overlay_shapes(plan)
        strs = [s for s in shapes["strings"] if s["text"] != "W>=10mil"]
        self.assertGreaterEqual(len(strs), 5)
        boxes = []
        for s in strs:
            fs = s["fontSize"]
            w = sum(fs if ord(ch) > 127 else fs * 0.56 for ch in s["text"])
            boxes.append((s["x"], s["y"], s["x"] + w, s["y"] + fs * 1.35))
        for i in range(len(boxes)):
            for j in range(i + 1, len(boxes)):
                a, b = boxes[i], boxes[j]
                overlap = (a[0] < b[2] and a[2] > b[0] and a[1] < b[3] and a[3] > b[1])
                self.assertFalse(overlap, f"标签重叠: {a} vs {b}")

    def test_plan_overlay_sanitizes_nan_inf_and_caps_30_strings(self):
        steps = [GuidanceStep(order=i, title=f"步骤{i}", from_xy=(i * 10, 0), to_xy=(i * 10 + 10, 5)) for i in range(60)]
        plan = GuidancePlan(
            polyline=[(0, 0), (float("nan"), 50), (float("inf"), 80), (200, 100)],
            steps=steps,
            secondary_paths=[[(float("-inf"), 0), (10, 10)], [(0, 0), (1, 1)]],
            avoid_zones=[KeepoutZone(name="区", x1=float("nan"), y1=0, x2=10, y2=10)],
        )
        shapes = plan_to_overlay_shapes(plan)
        self.assertTrue(_all_finite(shapes))
        self.assertLessEqual(len(shapes["strings"]), 30)
        # 确保 NaN/inf 没有通过 json 严格检查
        json.dumps(shapes, allow_nan=False)

    def test_plan_overlay_fallback_polyline_from_target_or_waypoints(self):
        plan = GuidancePlan(
            target=SelectedTarget(kind="ratline", start=(0, 0), end=(300, 0)),
            waypoints=[(150, 50)],
            polyline=[],
        )
        shapes = plan_to_overlay_shapes(plan, overlay_layer=5)
        self.assertTrue(any(p["width"] == 14.0 for p in shapes["polylines"]))
        for p in shapes["polylines"]:
            self.assertEqual(p["layer"], 5)

    def test_inspect_overlay_error_warning_ok_and_fix_line(self):
        report = InspectReport(
            target_net="3V3",
            status="fail",
            findings=[
                InspectFinding(code="WIDTH_TOO_SMALL", severity="error", message="线宽太细", position=(100, 50), measured="6mil", fix_polyline=[(100, 60), (160, 60)]),
                InspectFinding(code="CLEARANCE_WARN", severity="warning", message="间距偏小", position=(300, 50), measured="4mil"),
                InspectFinding(code="OK_SEGMENT", severity="ok", message="良好", position=(500, 50)),
            ],
        )
        shapes = inspect_to_overlay_shapes(report)
        polys, strs = shapes["polylines"], shapes["strings"]
        # error 两条交叉线 + fix_polyline(width=18)
        cross_lines = [p for p in polys if p["width"] == 16.0 and len(p["points"]) == 2]
        self.assertGreaterEqual(len(cross_lines), 2)
        self.assertTrue(any(p["width"] == 18.0 for p in polys), "fix_polyline 应以 width=18 画出")
        # warning 与 ok 圆环（>=24 点）
        rings = [p for p in polys if len(p["points"]) >= 24]
        self.assertGreaterEqual(len(rings), 2)

        texts = [s["text"] for s in strs]
        self.assertIn("OK", texts)
        self.assertTrue(any("6mil" in t and "X" in t for t in texts))
        for t in texts:
            for bad in ("✓", "✔", "✗", "✘"):
                self.assertNotIn(bad, t)

    def test_inspect_overlay_sanitize_and_string_budget(self):
        findings = []
        for i in range(50):
            findings.append(
                {
                    "severity": "error" if i % 2 == 0 else "warning",
                    "code": f"E{i}",
                    "message": "问题",
                    "position": [float("nan") if i == 0 else i * 10, float("inf") if i == 1 else 0],
                    "measured": "1mil",
                }
            )
        shapes = inspect_to_overlay_shapes(InspectReport(findings=findings))
        self.assertTrue(_all_finite(shapes))
        self.assertLessEqual(len(shapes["strings"]), 30)
        json.dumps(shapes, allow_nan=False)


class TestModelDictConversion(unittest.TestCase):
    def test_board_from_snapshot_dict_nested_types(self):
        d = {
            "name": "PCB1",
            "uuid": "abc123",
            "outline": [[0, 0], [1000, 0], [1000, -800], [0, -800]],
            "bbox": [0, -800, 1000, 0],
            "components": [
                {
                    "refdes": "U1",
                    "comp_id": "c_u1",
                    "pcb_x": 100,
                    "pcb_y": -200,
                    "pcb_rotation": 90,
                    "pcb_layer": 1,
                    "value": "MCU",
                    "lcsc": "C123",
                    "mpn": "STM32",
                    "footprint_name": "LQFP-32",
                    "unknown_extra": "ignore me",
                    "pins": [{"designator": "U1", "pin_number": "3", "pin_name": "VDD", "net": "3V3", "extra": 1}],
                }
            ],
            "pads": [
                {"primitive_id": "p1", "component_id": "c_u1", "refdes": "U1", "number": "3", "net": "3V3", "x": 120, "y": -200, "width": 30, "height": 20, "layer": 1, "hole_diameter": 0, "bogus": True},
                {"primitive_id": "p2", "component_id": "c_c1", "refdes": "C1", "number": "1", "net": "3V3", "x": 220, "y": -200, "width": 30, "height": 20, "layer": 1},
            ],
            "tracks": [{"primitive_id": "t1", "net": "3V3", "layer": 1, "x1": 0, "y1": 0, "x2": 100, "y2": 0, "width": 20}],
            "vias": [{"primitive_id": "v1", "net": "GND", "x": 50, "y": 50, "diameter": 24, "hole_diameter": 12}],
            "keepouts": [{"name": "SW", "x1": 10, "y1": 10, "x2": 30, "y2": 40, "reason": "NO_WIRES", "layer": 1, "source": "region"}],
            "ratslines": [{"primitive_id": "r1", "net": "3V3", "start": [120, -200], "end": [220, -200], "start_id": "p1", "end_id": "p2", "start_label": "U1.3", "end_label": "C1.1", "length": 100}],
            "layers": [1, 2],
            "stackup": {"totalThickness": 63},
            "extra_root_key": "should be ignored",
        }
        board = board_from_snapshot_dict(d, topology=TopologyInfo())
        self.assertIsInstance(board, BoardModel)
        self.assertEqual(board.bbox, (0.0, -800.0, 1000.0, 0.0))
        self.assertIsInstance(board.bbox, tuple)
        self.assertIsInstance(board.outline[0], tuple)
        self.assertEqual(board.name, "PCB1")
        self.assertEqual(board.components[0].refdes, "U1")
        self.assertEqual(board.components[0].pins[0].net, "3V3")
        self.assertEqual(board.components[0].pins[0].pin_name, "VDD")
        self.assertEqual(board.components[0].pins[0].pin_number, "3")
        self.assertEqual(len(board.pads_on_net("3V3")), 2)
        self.assertIsNotNone(board.pad_by_id("p1"))
        self.assertEqual(board.keepouts[0].box, (10.0, 10.0, 30.0, 40.0))
        self.assertIsInstance(board.ratslines[0].start, tuple)
        self.assertEqual(board.ratslines[0].start, (120.0, -200.0))
        self.assertEqual(board.ratslines[0].end_label, "C1.1")

    def test_board_from_empty_dict_defaults(self):
        b = board_from_snapshot_dict({})
        self.assertIsInstance(b, BoardModel)
        self.assertEqual(b.pads, [])
        self.assertIsInstance(b.bbox, tuple)

    def test_target_from_selection_dict(self):
        d = {
            "kind": "ratline",
            "net": "3V3",
            "nets": ["3V3"],
            "primitive_ids": ["r1"],
            "start": [10, 20],
            "end": [30, 40],
            "start_id": "p1",
            "end_id": "p2",
            "start_label": "U1.3",
            "end_label": "C1.1",
            "extra": {"length": 22.36},
            "unexpected": 99,
        }
        t = target_from_selection_dict(d)
        self.assertIsInstance(t, SelectedTarget)
        self.assertEqual(t.start, (10, 20))
        self.assertEqual(t.end, (30, 40))
        self.assertIsInstance(t.start, tuple)
        self.assertEqual(t.net, "3V3")
        self.assertEqual(t.extra["length"], 22.36)


class TestCliClientOffline(unittest.TestCase):
    def _make_cli(self):
        return LcedaCli(cli_path="C:/fake-bin/lceda-pro.exe", timeout=10.0)

    def test_find_cli_priority_param_env_path_common(self):
        # 1) 显式参数优先
        with patch_env({"TRACECOACH_LCEDA_CLI": "C:/env/lceda-pro.exe"}):
            self.assertEqual(find_cli("C:/param/lceda-pro.exe"), "C:/param/lceda-pro.exe")
            # 2) env 优先于 PATH（which 对带目录分隔符的路径返回 None，模拟 shutil.which 真实行为）
            with mock.patch("tracecoach.eda.cli_client.shutil.which", side_effect=lambda n: None if ("/" in n or "\\" in n) else "C:/path/lceda-pro.exe"):
                self.assertEqual(find_cli(), "C:/env/lceda-pro.exe")
        # 3) PATH 查找
        with mock.patch.dict(os.environ, {"TRACECOACH_LCEDA_CLI": ""}):
            with mock.patch("tracecoach.eda.cli_client.shutil.which", side_effect=lambda n: "C:/path/" + n if n == "lceda-pro" else None):
                self.assertEqual(find_cli(), "C:/path/lceda-pro")
            # 4) 全部找不到抛 CliNotFoundError
            with mock.patch("tracecoach.eda.cli_client.shutil.which", return_value=None), \
                 mock.patch("tracecoach.eda.cli_client.os.path.isfile", return_value=False):
                with self.assertRaises(CliNotFoundError):
                    find_cli()

    def test_run_parses_json_with_leading_blank_lines(self):
        cli = self._make_cli()
        fake_out = '\n\r\n   {"ok": true, "value": {"connected": true, "answer": 42}}\n'
        with mock.patch("tracecoach.eda.cli_client.subprocess.run", return_value=_completed_proc(fake_out)) as m_run:
            res = cli.run(["doctor"], input_text="hello", timeout=5)
            self.assertTrue(res["ok"])
            self.assertEqual(res["value"]["answer"], 42)
            kwargs = m_run.call_args.kwargs
            self.assertEqual(kwargs.get("input"), "hello")
            self.assertEqual(kwargs.get("timeout"), 5)
            self.assertEqual(m_run.call_args.args[0][0], cli.cli_path)

    def test_run_error_envelope_and_bad_json_and_timeout_and_missing(self):
        cli = self._make_cli()
        with mock.patch("tracecoach.eda.cli_client.subprocess.run", return_value=_completed_proc('{"ok": false, "error": {"code": "BAD_FLAG", "message": "未知参数"}}')):
            with self.assertRaises(CliError) as ctx:
                cli.run(["open", "--bogus"])
            self.assertEqual(ctx.exception.code, "BAD_FLAG")
            self.assertIn("未知参数", ctx.exception.message)

        with mock.patch("tracecoach.eda.cli_client.subprocess.run", return_value=_completed_proc("not json at all")):
            with self.assertRaises(CliError) as ctx2:
                cli.run(["doctor"])
            self.assertEqual(ctx2.exception.code, "INVALID_JSON")

        with mock.patch("tracecoach.eda.cli_client.subprocess.run", side_effect=FileNotFoundError("no exe")):
            with self.assertRaises(CliNotFoundError):
                cli.run(["doctor"])

        with mock.patch("tracecoach.eda.cli_client.subprocess.run", side_effect=subprocess.TimeoutExpired(cmd="lceda-pro", timeout=10)):
            with self.assertRaises(CliError) as ctx3:
                cli.run(["doctor"])
            self.assertEqual(ctx3.exception.code, "TIMEOUT")

    def test_doctor_and_list_sessions_unwrap_value(self):
        cli = self._make_cli()
        doc_out = '{"ok": true, "value": {"connected": true, "bridgeVersion": "4.1"}}'
        with mock.patch("tracecoach.eda.cli_client.subprocess.run", return_value=_completed_proc("\n" + doc_out)):
            d = cli.doctor()
            self.assertTrue(d["ok"])
            self.assertTrue(d["connected"])
        sl_out = '{"ok": true, "value": [{"sessionId": "s1", "origin": "user"}]}'
        with mock.patch("tracecoach.eda.cli_client.subprocess.run", return_value=_completed_proc(sl_out)):
            lst = cli.list_sessions()
            self.assertEqual(len(lst), 1)
            self.assertEqual(lst[0]["sessionId"], "s1")

    def test_invoke_stdin_code_file_dash_and_args_json(self):
        cli = self._make_cli()
        resp = '\n{"ok": true, "value": {"polyCount": 3, "netlistUnchanged": true}}\n'
        with mock.patch("tracecoach.eda.cli_client.subprocess.run", return_value=_completed_proc(resp)) as m_run:
            val = cli.invoke("sid-123", "return { polyCount: 3 };", args={"a": 1, "b": "中文"}, timeout_ms=45000)
            self.assertEqual(val["polyCount"], 3)
            self.assertTrue(val["netlistUnchanged"])
            cmd = m_run.call_args.args[0]
            self.assertIn("--code-file", cmd)
            self.assertEqual(cmd[cmd.index("--code-file") + 1], "-")
            self.assertNotIn("--code", cmd)
            args_json = cmd[cmd.index("--args") + 1]
            self.assertEqual(json.loads(args_json), {"a": 1, "b": "中文"})
            self.assertEqual(m_run.call_args.kwargs["input"], "return { polyCount: 3 };")
            self.assertIn("45000", cmd[cmd.index("--timeout") + 1])

    def test_invoke_tracecoach_error_and_exec_error_raise_eda_operation_error(self):
        cli = self._make_cli()
        biz_fail = '{"ok": true, "value": {"__tracecoach_error": "板框不存在"}}'
        with mock.patch("tracecoach.eda.cli_client.subprocess.run", return_value=_completed_proc(biz_fail)):
            with self.assertRaises(EdaOperationError) as ctx:
                cli.invoke("sid", "return 1;")
            self.assertIn("板框不存在", str(ctx.exception))

        exec_fail = '{"ok": false, "error": {"code": "EXECUTION_ERROR", "message": "ReferenceError: foo is not defined"}}'
        with mock.patch("tracecoach.eda.cli_client.subprocess.run", return_value=_completed_proc(exec_fail)):
            with self.assertRaises(EdaOperationError) as ctx2:
                cli.invoke("sid", "foo()")
            self.assertIn("ReferenceError", str(ctx2.exception))

    def test_close_session_safety_guards(self):
        cli = self._make_cli()
        sessions = [
            {"sessionId": "user-1", "origin": "user", "status": "alive"},
            {"sessionId": "other-cli", "origin": "cli", "status": "alive"},
            {"sessionId": "own-cli", "origin": "cli", "status": "alive"},
            {"sessionId": "closed-cli", "origin": "cli", "status": "closed"},
        ]
        cli.created_session_ids.add("own-cli")
        cli.created_session_ids.add("user-1")  # 即使误加进 created 也绝不能关 user
        cli.created_session_ids.add("closed-cli")  # 本实例之前创建、现已 closed 的会话 -> 幂等返回 True

        with mock.patch.object(cli, "list_sessions", return_value=sessions), \
             mock.patch.object(cli, "run") as m_run:
            m_run.return_value = {"ok": True, "value": True}

            # origin=user 拒绝，即使 force=True 也不执行 close
            self.assertFalse(cli.close_session("user-1", force=False))
            self.assertFalse(cli.close_session("user-1", force=True))
            self.assertFalse(any("close" in c.args[0] for c in m_run.call_args_list))

            # 非本实例创建的 cli 会话，非 force 拒绝
            self.assertFalse(cli.close_session("other-cli", force=False))
            self.assertFalse(any("close" in c.args[0] for c in m_run.call_args_list))

            # force=True 可以关 origin=cli 的会话
            self.assertTrue(cli.close_session("other-cli", force=True))
            self.assertTrue(any("close" in c.args[0] for c in m_run.call_args_list))
            m_run.reset_mock()

            # 本实例创建的会话正常关闭，且带 --destroy true，并从集合移除
            self.assertTrue(cli.close_session("own-cli", destroy=True, force=False))
            close_args = [c.args[0] for c in m_run.call_args_list if "close" in c.args[0]][0]
            self.assertEqual(close_args[close_args.index("--session") + 1], "own-cli")
            self.assertEqual(close_args[close_args.index("--destroy") + 1], "true")
            self.assertNotIn("own-cli", cli.created_session_ids)
            m_run.reset_mock()

            # 不存在的会话视为已关闭 -> True，不执行 close
            self.assertTrue(cli.close_session("does-not-exist"))
            # 已 closed 状态的会话 -> True，不重复执行 close
            self.assertTrue(cli.close_session("closed-cli"))
            self.assertEqual(m_run.call_count, 0)

    def test_open_session_records_created_and_reuse_safe(self):
        cli = self._make_cli()
        with mock.patch.object(cli, "run", return_value={"ok": True, "value": {"sessionId": "new-sid", "renderId": 1}}) as m_run:
            sid = cli.open_session(path="C:/proj/a.eprj3", headless=True, mode="offline")
            self.assertEqual(sid, "new-sid")
            self.assertIn("new-sid", cli.created_session_ids)
            open_args = m_run.call_args.args[0]
            self.assertEqual(open_args[0], "open")
            self.assertIn("--mode", open_args)

        # reuse=True 时即便有同路径 origin=user 会话也不复用；只复用 created_session_ids 里的 cli 会话
        sessions = [
            {"sessionId": "user-same", "origin": "user", "status": "alive", "path": "C:/proj/a.eprj3"},
            {"sessionId": "other-cli", "origin": "cli", "status": "alive", "path": "C:/proj/a.eprj3"},
            {"sessionId": "own-old", "origin": "cli", "status": "alive", "path": "C:/proj/a.eprj3"},
        ]
        cli.created_session_ids.add("own-old")
        with mock.patch.object(cli, "list_sessions", return_value=sessions), \
             mock.patch.object(cli, "run") as m_run:
            got = cli.open_session(path="C:/proj/a.eprj3", reuse=True)
            self.assertEqual(got, "own-old")
            self.assertEqual(m_run.call_count, 0)


class TestEdaSessionOffline(unittest.TestCase):
    def test_open_ensure_ready_snapshot_selection_and_context(self):
        fake = FakeCli()
        fake.invoke_handlers = [
            (scripts.WAIT_PCB_READY_JS, {"tabId": "t1", "pcbUuid": "u1", "name": "PCB1"}),
            (scripts.READ_SNAPSHOT_JS, {
                "name": "PCB1", "uuid": "u1", "bbox": [0, -500, 1000, 0],
                "pads": [{"primitive_id": "p1", "net": "3V3", "number": "1", "refdes": "U1", "x": 10, "y": 10}],
                "ratslines": [{"primitive_id": "r1", "net": "3V3", "start": [10, 10], "end": [50, 50]}],
            }),
            (scripts.READ_SELECTION_JS, {
                "kind": "ratline", "net": "3V3", "nets": ["3V3"], "primitive_ids": ["r1"],
                "start": [10, 10], "end": [50, 50], "start_label": "U1.1",
            }),
        ]
        with EdaSession(cli=fake) as s:
            self.assertIs(s.open("C:/tmp/a.eprj3", headless=True, mode="offline"), s)
            s.ensure_ready()
            self.assertEqual(s.tab_id, "t1")
            b = s.snapshot()
            self.assertIsInstance(b, BoardModel)
            self.assertEqual(len(b.pads), 1)
            t = s.selection(ratline_id="r1")
            self.assertEqual(t.kind, "ratline")
            self.assertEqual(t.start, (10.0, 10.0))
            # 确认 selection 参数透传
            s.selection(near=(12, 13), net="3V3")
            last_args = fake.calls[-1][2]
            self.assertEqual(last_args["point"], {"x": 12.0, "y": 13.0})
            self.assertEqual(last_args["net"], "3V3")
            sid = s.session_id
        # 退出 with 自动 close，调用了 close_session 且尽力清理了事件和 overlay
        self.assertEqual(len(fake.close_calls), 1)
        self.assertEqual(fake.close_calls[0][0], sid)
        self.assertFalse(fake.close_calls[0][2], "close 应以 force=False 调用")
        invoked_codes = [c[1] for c in fake.calls]
        self.assertIn(scripts.REMOVE_EVENTS_JS, invoked_codes)
        self.assertIn(scripts.CLEAR_OVERLAY_JS, invoked_codes)

    def test_session_plan_apply_undo_flow_with_fake_cli(self):
        fake = FakeCli()
        fake.invoke_handlers = [
            (scripts.DRAW_OVERLAY_JS, {"ok": True, "polyCount": 5, "strCount": 2, "netlistUnchanged": True, "overlayIds": {}}),
            (scripts.CLEAR_OVERLAY_JS, {"cleared": True, "remainingTracked": 0}),
            (scripts.APPLY_COPPER_JS, {"appliedCount": 2, "createdTrackIds": ["t1", "t2"], "createdViaIds": [], "committed": True}),
            (scripts.UNDO_JS, {"undone": True}),
        ]
        s = EdaSession(cli=fake)
        s.session_id = "fake-sess"  # 直接指定已存在的会话 ID，避免触发真实 open

        plan = GuidancePlan(polyline=[(0, 0), (100, 0), (200, 50)], net="3V3", min_width_mil=20, recommended_width_mil=25, layer=1)
        res = s.show_plan(plan)
        self.assertTrue(res["netlistUnchanged"])
        draw_call = [c for c in fake.calls if c[1] is scripts.DRAW_OVERLAY_JS][-1]
        self.assertIn("shapes", draw_call[2])
        self.assertIn("region", draw_call[2])

        insp = s.show_inspect(InspectReport(findings=[InspectFinding(code="OK", severity="ok", message="良好", position=(5, 5))]))
        self.assertTrue(insp["ok"])

        clr = s.clear_overlay()
        self.assertEqual(clr["remainingTracked"], 0)

        with self.assertRaises(ValueError):
            s.apply_plan(GuidancePlan(polyline=[(0, 0)]))
        with self.assertRaises(ValueError):
            s.apply_plan(GuidancePlan(polyline=[]))

        ap = s.apply_plan(plan, save=False)
        self.assertGreater(ap["appliedCount"], 0)
        self.assertTrue(ap["committed"])
        ap_args = [c for c in fake.calls if c[1] is scripts.APPLY_COPPER_JS][-1][2]
        self.assertFalse(ap_args["save"])
        self.assertEqual(len(ap_args["tracks"]), 2)
        self.assertEqual(ap_args["tracks"][0]["width"], 25)

        un = s.undo()
        self.assertTrue(un["undone"])

        # 未打开会话时 apply 抛 ValueError 仍应先于会话检查？当前先 require_session：
        s2 = EdaSession(cli=FakeCli())
        with self.assertRaises(EdaOperationError):
            s2.snapshot()

    def test_capture_png_writes_file_and_asserts_min_size(self):
        fake = FakeCli()
        big_bytes = b"\x89PNG\r\n\x1a\n" + b"\x01" * 5000
        small_bytes = b"12345"
        fake.invoke_handlers = [
            (scripts.CAPTURE_PNG_JS, lambda: {"base64": base64.b64encode(big_bytes).decode(), "mime": "image/png", "size": len(big_bytes)})
        ]
        s = EdaSession(cli=fake)
        s.session_id = "fake-sess"
        with tempfile.TemporaryDirectory() as td:
            out = os.path.join(td, "sub", "shot.png")
            got = s.capture_png(out, clear_selection=True)
            self.assertEqual(got, out)
            self.assertTrue(os.path.getsize(out) > 1000)
            cap_args = fake.calls[-1][2]
            self.assertTrue(cap_args["clearSelection"])

        fake.invoke_handlers = [
            (scripts.CAPTURE_PNG_JS, {"base64": base64.b64encode(small_bytes).decode(), "mime": "image/png", "size": 5})
        ]
        with tempfile.TemporaryDirectory() as td:
            out = os.path.join(td, "tiny.png")
            with self.assertRaises(AssertionError):
                s.capture_png(out)

    def test_event_push_start_stop_and_idempotent_close(self):
        fake = FakeCli()
        fake.invoke_handlers = [
            (scripts.REGISTER_EVENTS_JS, {"ok": True, "registered": ["e1"], "count": 1}),
            (scripts.REMOVE_EVENTS_JS, {"ok": True, "removed": 1}),
        ]
        s = EdaSession(cli=fake)
        s.session_id = "fake-sess"
        r = s.start_event_push(8765, "secret-token")
        self.assertTrue(r["ok"])
        self.assertEqual(fake.calls[-1][2], {"port": 8765, "token": "secret-token"})
        s.stop_event_push()
        self.assertFalse(s._events_registered)
        self.assertTrue(s.close())
        # 重复 close 幂等
        self.assertTrue(s.close())
        self.assertEqual(len(fake.close_calls), 1)


from contextlib import contextmanager  # noqa: E402


@contextmanager
def patch_env(env_dict):
    with mock.patch.dict(os.environ, env_dict):
        yield


class TestScriptsConstants(unittest.TestCase):
    def test_all_js_constants_well_formed_and_safe(self):
        names = [
            "WAIT_PCB_READY_JS", "READ_SNAPSHOT_JS", "READ_SELECTION_JS", "DRAW_OVERLAY_JS",
            "CLEAR_OVERLAY_JS", "APPLY_COPPER_JS", "UNDO_JS", "CAPTURE_PNG_JS",
            "REGISTER_EVENTS_JS", "REMOVE_EVENTS_JS",
        ]
        for name in names:
            src = getattr(scripts, name)
            self.assertIsInstance(src, str)
            self.assertGreater(len(src), 100)
            self.assertIn("const args = (typeof __CLI__", src)
            self.assertIn("return", src)
            # 防止回归：绝不使用实测会压黑画布的接口
            self.assertNotIn("setLayerVisible(", src, name)
            self.assertNotIn("setInactiveLayerDisplayMode(", src, name)
            self.assertNotIn("generateIndicatorMarkers(", src, name)
            # 绝不 import / require 外部模块
            self.assertNotIn("require(", src, name)
            self.assertNotIn("import ", src, name)

        self.assertIn("globalThis.__tcOverlay", scripts.DRAW_OVERLAY_JS)
        self.assertIn("netlistUnchanged", scripts.DRAW_OVERLAY_JS)
        self.assertIn("beginCommandGroup", scripts.APPLY_COPPER_JS)
        self.assertIn("commitCommandGroup", scripts.APPLY_COPPER_JS)
        self.assertIn("rollbackCommandGroup", scripts.APPLY_COPPER_JS)
        # 过孔参数顺序：net, x, y, holeDiameter, diameter
        self.assertIn("pcb_PrimitiveVia.create(v.net, v.x, v.y, v.hole, v.diameter", scripts.APPLY_COPPER_JS)
        self.assertIn("/api/eda-event", scripts.REGISTER_EVENTS_JS)
        self.assertIn("sys_ClientUrl.request", scripts.REGISTER_EVENTS_JS)
        self.assertIn("encodeURIComponent", scripts.REGISTER_EVENTS_JS)


if __name__ == '__main__':
    import unittest
    unittest.main()
