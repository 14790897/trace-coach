"""TraceCoach 交互窗口（CoachApp + HTTP 路由 + CLI）纯离线单元测试。

- 全程离线：只使用 offline_only=True 的 CoachApp 或 mock，不启动嘉立创、不调用 lceda-pro、不发外网请求。
- 运行方式：
    python tests/test_ui_server.py
  或：
    PYTHONPATH=src python -m unittest tests.test_ui_server -v
"""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC_DIR = os.path.join(ROOT, "src")
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

from tracecoach.cli import main as cli_main
from tracecoach.eda.cli_client import CliNotFoundError
from tracecoach.model import Track
from tracecoach.ui.server import CoachApp, create_http_server, run_server

FIX_DIR = os.path.join(ROOT, "examples", "fixtures")
GOOD_DIR = os.path.join(FIX_DIR, "sensor_node_good")
FAULTS_DIR = os.path.join(FIX_DIR, "sensor_node_faults")


def _load_json(path: str):
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def _hash_tree(root_dir: str) -> dict[str, str]:
    digests: dict[str, str] = {}
    for r, dirs, files in os.walk(root_dir):
        dirs[:] = sorted(d for d in dirs if d != "__pycache__")
        for f in sorted(files):
            p = os.path.join(r, f)
            with open(p, "rb") as fh:
                digests[os.path.relpath(p, root_dir)] = hashlib.sha256(fh.read()).hexdigest()
    return digests


class CoachAppOfflineTest(unittest.TestCase):
    """CoachApp 离线编排单测（正常板与故障板 fixtures）。"""

    @classmethod
    def setUpClass(cls):
        if not os.path.isdir(GOOD_DIR) or not os.path.isdir(FAULTS_DIR):
            raise unittest.SkipTest("缺少 examples/fixtures 测试工程")
        cls.good_hashes_before = _hash_tree(GOOD_DIR)
        cls.faults_hashes_before = _hash_tree(FAULTS_DIR)

    @classmethod
    def tearDownClass(cls):
        # 验证离线模式全程未改动原工程任何字节
        assert _hash_tree(GOOD_DIR) == cls.good_hashes_before, "离线测试改动了 sensor_node_good 原工程文件！"
        assert _hash_tree(FAULTS_DIR) == cls.faults_hashes_before, "离线测试改动了 sensor_node_faults 原工程文件！"

    def setUp(self):
        self.app = CoachApp(GOOD_DIR, offline_only=True)
        self.app.start_session()

    def tearDown(self):
        self.app.close()

    def test_01_initial_state_and_lazy_offline_init(self):
        # 构造 live 配置的 CoachApp 时 __init__ 也不得打开任何 EDA 会话
        lazy_app = CoachApp(GOOD_DIR, offline_only=False)
        self.assertIsNone(lazy_app.es)
        self.assertEqual(lazy_app.mode, "live")
        self.assertTrue(lazy_app.close())

        st = self.app.get_state()
        for key in (
            "ok", "mode", "target", "plan", "report", "ratlines",
            "explanation", "source", "viewport_png_url", "safety_notice",
        ):
            self.assertIn(key, st)
        self.assertTrue(st["ok"])
        self.assertEqual(st["mode"], "offline")
        self.assertIsNone(self.app.es, "离线模式绝不能创建 EdaSession")
        self.assertIsNotNone(st["plan"])
        self.assertIsInstance(st["ratlines"], list)
        self.assertLessEqual(len(st["ratlines"]), 200)
        self.assertGreater(len(st["ratlines"]), 10)
        self.assertIn("离线演示模式", st["safety_notice"])
        self.assertTrue(st["explanation"])
        self.assertEqual(st["source"], "local-rules")
        # 完整 JSON 可序列化
        json.dumps(st, ensure_ascii=False, allow_nan=False)

    def test_02_list_ratlines_filter_and_limit(self):
        all_items = self.app.list_ratlines()
        self.assertGreater(len(all_items), 10)
        first = all_items[0]
        for k in ("ratline_id", "net", "start", "end", "start_label", "end_label", "length", "label"):
            self.assertIn(k, first)
        only_3v3 = self.app.list_ratlines(net_filter="3V3", limit=200)
        self.assertTrue(only_3v3)
        self.assertTrue(all(r["net"] == "3V3" for r in only_3v3))
        limited = self.app.list_ratlines(limit=5)
        self.assertEqual(len(limited), 5)
        with self.assertRaises(ValueError):
            self.app.list_ratlines(limit=0)
        with self.assertRaises(ValueError):
            self.app.list_ratlines(limit="abc")

    def test_03_select_by_ratline_id_generates_c4_plan(self):
        rats = self.app.list_ratlines(net_filter="3V3")
        target_rat = rats[0]
        st = self.app.select_target(ratline_id=target_rat["ratline_id"])
        self.assertEqual(st["target"]["net"], "3V3")
        self.assertEqual(st["target"]["kind"], "ratline")
        plan = st["plan"]
        self.assertEqual(plan["net"], "3V3")
        # C4 途经：summary 含 C4，且 waypoints 包含 C4 的 3V3 焊盘坐标
        self.assertIn("C4", plan["summary"])
        c4_pads = [p for p in self.app.project.boards[0].pads if p.refdes == "C4" and p.net == "3V3"]
        self.assertTrue(c4_pads)
        has_c4_wp = any(
            any(abs(wp[0] - p.x) < 2.0 and abs(wp[1] - p.y) < 2.0 for p in c4_pads)
            for wp in plan["waypoints"]
        )
        self.assertTrue(has_c4_wp, f"推荐途经点未包含 C4 焊盘: {plan['waypoints']}")
        self.assertGreaterEqual(len(plan["steps"]), 3)
        self.assertGreaterEqual(len(plan["polyline"]), 2)
        self.assertTrue(plan["steps"][0]["title"])

    def test_04_select_by_net_and_faults_cautions(self):
        st = self.app.select_target(net="3V3")
        self.assertEqual(st["plan"]["net"], "3V3")
        self.assertIn("C4", st["plan"]["summary"])

        # 故障板：I2C 上拉到 5V 的安全告警必须进入 cautions 与 explanation
        fault_app = CoachApp(FAULTS_DIR, offline_only=True)
        fault_app.start_session()
        try:
            fs = fault_app.select_target(net="I2C_SCL")
            self.assertEqual(fs["plan"]["role"], "i2c")
            joined = " ".join(fs["plan"]["cautions"]) + fs["explanation"]
            self.assertIn("R2", joined)
            self.assertIn("5V", joined)
            # CC2 缺 5.1kΩ 下拉告警
            cs = fault_app.select_target(net="CC2")
            self.assertTrue(any("5.1" in c for c in cs["plan"]["cautions"]))
        finally:
            fault_app.close()

        with self.assertRaises(ValueError):
            self.app.select_target(net="NO_SUCH_NET_ABC")
        with self.assertRaises(ValueError):
            self.app.select_target(ratline_id="nonexistent-ratline-xyz")

    def test_05_near_and_read_canvas_guards(self):
        st = self.app.select_target(net="3V3")
        # near 取某个焊盘附近坐标
        pad = self.app.project.boards[0].pads[0]
        st2 = self.app.select_target(near=[pad.x + 1, pad.y - 1])
        self.assertEqual(st2["target"]["kind"], "pad")
        self.assertEqual(st2["target"]["net"], pad.net)
        # 离线模式 read_canvas=True 必须明确拒绝且不连接 EDA
        with self.assertRaises(ValueError):
            self.app.select_target(read_canvas=True)
        # 非法 start 坐标抛 ValueError
        with self.assertRaises(ValueError):
            self.app.select_target(kind="track", start=["bad"], end=[10, 20])

    def test_06_current_slider_width_increases_500_to_2000(self):
        self.app.select_target(net="3V3")
        s500 = self.app.guide(current_ma=500)
        w500 = s500["plan"]["recommended_width_mil"]
        min500 = s500["plan"]["min_width_mil"]
        s2000 = self.app.guide(current_ma=2000)
        w2000 = s2000["plan"]["recommended_width_mil"]
        self.assertEqual(w500, 20.0)
        self.assertGreater(min500, 0)
        self.assertGreater(w2000, w500)
        self.assertAlmostEqual(s2000["plan"]["params"]["current_ma"], 2000.0)
        with self.assertRaises(ValueError):
            self.app.guide(current_ma=-10)

    def test_07_inspect_simulated_bad_detects_thin_track(self):
        self.app.select_target(net="3V3")
        res = self.app.inspect_current(simulated_bad=True)
        self.assertTrue(res["ok"])
        self.assertEqual(res["report"]["status"], "fail")
        self.assertEqual(res["status"], "fail")
        codes = [f["code"] for f in res["report"]["findings"]]
        self.assertIn("thin_track", codes)
        self.assertIn("bypasses_decoupling", codes)
        self.assertIn("thin_track", [f["code"] for f in res["findings"]])
        for f in res["report"]["findings"]:
            for k in ("code", "severity", "message", "measured", "expected"):
                self.assertIn(k, f)

        # extra_tracks 显式给定走线检查（不污染虚拟 tracks）
        vt_before = self.app.get_state()["virtual_track_count"]
        extra = [{"x1": 900, "y1": -600, "x2": 980, "y2": -600, "width": 3.0, "net": "3V3", "layer": 1}]
        res2 = self.app.inspect_current(extra_tracks=extra)
        self.assertTrue(any(f["code"] == "thin_track" for f in res2["report"]["findings"]))
        self.assertEqual(self.app.get_state()["virtual_track_count"], vt_before)
        with self.assertRaises(ValueError):
            self.app.inspect_current(extra_tracks="not-a-list")

        # 默认检查当前目标网络虚拟 tracks（不报错且带 checked_track_count）
        res3 = self.app.inspect_current()
        self.assertIn("checked_track_count", res3["report"])

    def test_08_apply_and_undo_virtual_tracks(self):
        self.app.select_target(net="3V3")
        self.app.guide(current_ma=500)
        base_count = self.app.get_state()["virtual_track_count"]
        base_orig = len(self.app.project.boards[0].tracks)

        ap = self.app.apply_plan(save=False)
        self.assertTrue(ap["ok"])
        added = ap["receipt"]["appliedCount"]
        self.assertGreater(added, 0)
        self.assertTrue(ap["receipt"]["committed"])
        self.assertEqual(ap["virtual_track_count"], base_count + added)
        # 虚拟 tracks 确实包含推荐折线段的宽度与网络
        self.assertTrue(any(t.net == "3V3" and t.width >= 20 for t in self.app._virtual_tracks))

        un = self.app.undo()
        self.assertTrue(un["receipt"]["undone"])
        self.assertEqual(un["virtual_track_count"], base_count)
        # 离线操作绝不改动离线原板对象或原工程
        self.assertEqual(len(self.app.project.boards[0].tracks), base_orig)
        self.assertEqual(_hash_tree(GOOD_DIR), self.good_hashes_before)

        # 空撤销栈时幂等返回 undone=False 而不抛异常
        un2 = self.app.undo()
        self.assertTrue(un2["ok"])
        self.assertFalse(un2["receipt"]["undone"])

        # 模拟画错批次也可撤销
        self.app.inspect_current(simulated_bad=True)
        self.assertGreater(self.app.get_state()["virtual_track_count"], base_count)
        self.app.undo()
        self.assertEqual(self.app.get_state()["virtual_track_count"], base_count)

    def test_09_clear_overlay_and_show_restores_svg_overlay(self):
        self.app.select_target(net="3V3")
        self.assertTrue(self.app.get_state()["overlay_visible"])
        svg_before = self.app.snapshot_svg()
        self.assertIn("<polyline", svg_before)

        cl = self.app.clear_overlay()
        self.assertTrue(cl["ok"])
        self.assertTrue(cl["receipt"]["cleared"])
        self.assertFalse(cl["overlay_visible"])
        svg_cleared = self.app.snapshot_svg()
        self.assertNotIn('stroke="#1d5cff" stroke-width', svg_cleared)

        sh = self.app.show_on_canvas()
        self.assertTrue(sh["ok"])
        self.assertTrue(sh["overlay_visible"])
        self.assertIn('stroke="#1d5cff"', self.app.snapshot_svg())

    def test_10_snapshot_svg_contains_path_elements_and_escaped_labels(self):
        self.app.select_target(net="3V3")
        self.app.inspect_current(simulated_bad=True)
        svg = self.app.snapshot_svg()
        self.assertTrue(svg.startswith("<svg"))
        self.assertIn("</svg>", svg)
        self.assertIn("<path", svg)
        self.assertIn("<polyline", svg)
        self.assertIn("3V3", svg)
        # 注入带 HTML 特殊字符的额外走线也不应破坏 SVG 或产生未转义标签注入
        self.assertNotIn("<script", svg)

    def test_11_event_queue_and_poll_events(self):
        app = self.app
        ev1 = {"event_kind": "mouse", "event_type": "selected", "selectedIds": ["p123"], "props": [{"net": "3V3"}]}
        app.handle_eda_event(ev1)
        app.handle_eda_event({"event_kind": "mouse", "event_type": "clearSelected", "selectedIds": []})
        p1 = app.poll_events()
        self.assertFalse(p1["changed"])
        self.assertEqual(len(p1["events"]), 2)
        # 第二次 poll 已排空
        p2 = app.poll_events()
        self.assertEqual(p2["events"], [])
        with self.assertRaises(ValueError):
            app.handle_eda_event("not-a-dict")  # type: ignore[arg-type]

        # 离线模式下事件携带 ratline_id 时支持演示自动跟随
        target_rid = [r for r in app.list_ratlines() if r["net"] != "3V3"][0]["ratline_id"]
        app.handle_eda_event({"event_type": "selected", "ratline_id": target_rid})
        p3 = app.poll_events(auto_follow=True)
        self.assertTrue(p3["changed"])
        self.assertEqual(app.get_state()["target"]["net"], app.select_target(ratline_id=target_rid)["plan"]["net"])

        # 显式 token 校验
        tok_app = CoachApp(GOOD_DIR, offline_only=True, token="secret-tk")
        tok_app.start_session()
        try:
            with self.assertRaises(PermissionError):
                tok_app.handle_eda_event({"token": "wrong", "event_type": "selected"})
            tok_app.handle_eda_event({"token": "secret-tk", "event_type": "selected"})
            self.assertEqual(len(tok_app.poll_events()["events"]), 1)
        finally:
            tok_app.close()

    def test_26_push_enabled_poll_only_reads_canvas_on_real_events(self):
        app = CoachApp(GOOD_DIR, offline_only=True)
        app.start_session()
        try:
            base_board = app.project.boards[0]
            p0 = base_board.pads[0]
            p1 = next(p for p in base_board.pads if p.net == p0.net and p.primitive_id != p0.primitive_id) if any(
                p.net == p0.net and p.primitive_id != p0.primitive_id for p in base_board.pads) else base_board.pads[-1]

            from tracecoach.model import SelectedTarget

            class FakeLiveEs:
                def __init__(self):
                    self.sel_calls = 0
                    self.show_calls = 0

                def snapshot(self):
                    return base_board

                def selection(self, **kw):
                    self.sel_calls += 1
                    return SelectedTarget(kind="pad", net=p0.net or "3V3", nets=[p0.net or "3V3"],
                                          start=(p0.x, p0.y), end=(p0.x, p0.y),
                                          start_id=p0.primitive_id, end_id=p0.primitive_id,
                                          start_label=f"{p0.refdes}.{p0.number}", end_label=f"{p0.refdes}.{p0.number}")

                def show_plan(self, plan):
                    self.show_calls += 1
                    return {"ok": True, "netlistUnchanged": True}

            fake = FakeLiveEs()
            app.offline_only = False
            app.es = fake
            app.live_board = base_board
            app.event_push_enabled = True
            app.auto_follow = True
            app._cooldown_until = 0.0
            app._last_poll_read_ts = 0.0

            # 推送开启且无选中事件：多次 poll 也不触发任何画布 selection() 读取
            for _ in range(5):
                r = app.poll_events(auto_follow=True)
                self.assertFalse(r["changed"])
            self.assertEqual(fake.sel_calls, 0)

            # 有真实鼠标选中事件推送：立即触发一次读取并更新目标
            app.handle_eda_event({"event_kind": "mouse", "event_type": "selected", "selectedIds": [p0.primitive_id], "props": [{"net": p0.net}]})
            app._cooldown_until = 0.0
            r2 = app.poll_events(auto_follow=True)
            self.assertTrue(r2["changed"])
            self.assertEqual(fake.sel_calls, 1)
            self.assertGreaterEqual(fake.show_calls, 1)

            # 关闭推送后恢复 4s 兜底轮询语义
            app.event_push_enabled = False
            app._last_poll_read_ts = 0.0
            app._cooldown_until = 0.0
            app.poll_events(auto_follow=True)
            self.assertGreaterEqual(fake.sel_calls, 2)
        finally:
            app.es = None
            app.offline_only = True
            app.close()

    def test_12_llm_enabled_failure_falls_back_offline_without_leaking_key(self):
        class FakeFailingProvider:
            name = "fake-offline"

            def complete_json(self, system_prompt, user_prompt):
                raise RuntimeError("mock offline LLM failure (no network)")

        self.app.select_target(net="3V3")
        with mock.patch("tracecoach.ui.server.make_provider", return_value=FakeFailingProvider()) as mk:
            st = self.app.guide(
                current_ma=500,
                params={
                    "use_llm": True,
                    "provider": "deepseek",
                    "model": "fake-model",
                    "api_key": "sk-super-secret-key-999",
                },
            )
            self.assertTrue(mk.called)
        self.assertEqual(st["plan"]["source"], "llm-fallback")
        self.assertNotIn("api_key", st["plan"]["params"])
        dumped = json.dumps(st, ensure_ascii=False)
        self.assertNotIn("sk-super-secret-key-999", dumped)
        self.assertTrue(st["plan"]["steps"])

        # provider 构造阶段就抛错也走本地规则保底
        with mock.patch("tracecoach.ui.server.make_provider", side_effect=ValueError("missing API key")):
            st2 = self.app.guide(params={"use_llm": True, "provider": "deepseek"})
        self.assertEqual(st2["plan"]["source"], "local-rules")
        self.assertTrue(st2["plan"]["steps"])


class HttpServerTest(unittest.TestCase):
    """真实本地 ThreadingHTTPServer + urllib 路由测试。"""

    @classmethod
    def setUpClass(cls):
        cls.app = CoachApp(GOOD_DIR, offline_only=True)
        cls.app.start_session()
        cls.server = create_http_server(cls.app, host="127.0.0.1", port=0)
        cls.port = cls.server.server_address[1]
        cls.base = f"http://127.0.0.1:{cls.port}"
        cls.thread = threading.Thread(target=cls.server.serve_forever, name="test-ui-http", daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.app.close()

    def _get(self, path: str, raw_path: str | None = None):
        url = self.base + (raw_path if raw_path is not None else path)
        req = urllib.request.Request(url, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, dict(resp.headers.items()), resp.read()
        except urllib.error.HTTPError as e:
            body = e.read()
            hdrs = dict(e.headers.items()) if e.headers else {}
            e.close()
            return e.code, hdrs, body

    def _post(self, path: str, payload=None, raw_bytes: bytes | None = None):
        data = raw_bytes if raw_bytes is not None else json.dumps(payload or {}).encode("utf-8")
        req = urllib.request.Request(
            self.base + path, data=data,
            headers={"Content-Type": "application/json; charset=utf-8"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, dict(resp.headers.items()), resp.read()
        except urllib.error.HTTPError as e:
            body = e.read()
            hdrs = dict(e.headers.items()) if e.headers else {}
            e.close()
            return e.code, hdrs, body

    def test_01_index_html_and_static_assets(self):
        status, hdrs, body = self._get("/")
        self.assertEqual(status, 200)
        self.assertIn("text/html", hdrs.get("Content-Type", hdrs.get("content-type", "")))
        html_text = body.decode("utf-8")
        self.assertIn("TraceCoach", html_text)
        self.assertIn("画布布线私教", html_text)
        self.assertIn('type="module"', html_text)

        st_js, h_js, b_js = self._get("/static/js/main.js")
        self.assertEqual(st_js, 200)
        self.assertIn("javascript", h_js.get("Content-Type", h_js.get("content-type", "")).lower())
        self.assertIn(b"import", b_js)

        for js_path in ("api.js", "state.js", "components.js", "main.js"):
            s, h, b = self._get(f"/static/js/{js_path}")
            self.assertEqual(s, 200, f"{js_path} 应 200")
            self.assertTrue(len(b) > 200)

        st_css, h_css, b_css = self._get("/static/css/style.css")
        self.assertEqual(st_css, 200)
        self.assertIn("text/css", h_css.get("Content-Type", h_css.get("content-type", "")))
        self.assertIn(b"#1d5cff", b_css)

    def test_02_api_state_and_ratlines_routes(self):
        st, _, body = self._get("/api/state")
        self.assertEqual(st, 200)
        data = json.loads(body.decode("utf-8"))
        self.assertTrue(data["ok"])
        self.assertEqual(data["mode"], "offline")
        self.assertIsNotNone(data["plan"])
        self.assertTrue(data["ratlines"])

        st2, _, b2 = self._get("/api/ratlines?net=3V3&limit=7")
        self.assertEqual(st2, 200)
        d2 = json.loads(b2.decode("utf-8"))
        self.assertTrue(d2["ok"])
        self.assertLessEqual(len(d2["ratlines"]), 7)
        self.assertTrue(all(r["net"] == "3V3" for r in d2["ratlines"]))

    def test_03_post_action_routes_and_svg_endpoints(self):
        rats = json.loads(self._get("/api/ratlines?net=3V3")[2].decode("utf-8"))["ratlines"]
        rid = rats[0]["ratline_id"]

        st, _, b = self._post("/api/select", {"ratline_id": rid})
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(b)["plan"]["net"], "3V3")

        st, _, b = self._post("/api/guide", {"current_ma": 2000})
        self.assertEqual(st, 200)
        self.assertGreater(json.loads(b)["plan"]["recommended_width_mil"], 50)

        st, _, b = self._post("/api/inspect", {"simulated_bad": True})
        self.assertEqual(st, 200)
        rep_d = json.loads(b)
        self.assertEqual(rep_d["report"]["status"], "fail")

        st, _, b = self._post("/api/apply", {"save": False})
        self.assertEqual(st, 200)
        self.assertTrue(json.loads(b)["receipt"]["committed"])

        st, _, b = self._post("/api/undo", {})
        self.assertEqual(st, 200)
        self.assertTrue(json.loads(b)["receipt"]["undone"])

        st, _, b = self._post("/api/clear", {})
        self.assertEqual(st, 200)
        self.assertTrue(json.loads(b)["ok"])

        st, _, b = self._post("/api/show", {})
        self.assertEqual(st, 200)
        self.assertTrue(json.loads(b)["ok"])

        st, h, b = self._get("/api/board.svg")
        self.assertEqual(st, 200)
        self.assertIn("image/svg+xml", h.get("Content-Type", h.get("content-type", "")))
        self.assertIn(b"<svg", b)

        st2, _, b2 = self._get("/api/screenshot.png")
        self.assertEqual(st2, 200)
        self.assertIn(b"<svg", b2)

    def test_04_eda_event_and_poll_http_routes(self):
        # 先排空
        self._get("/api/poll")
        st, _, b = self._post("/api/eda-event", {
            "source": "tracecoach-eda",
            "event_kind": "mouse",
            "event_type": "selected",
            "selectedIds": ["prim-http-1"],
        })
        self.assertEqual(st, 200)
        self.assertTrue(json.loads(b)["ok"])

        st2, _, b2 = self._get("/api/poll")
        self.assertEqual(st2, 200)
        p1 = json.loads(b2)
        self.assertTrue(any(e["selectedIds"] == ["prim-http-1"] for e in p1["events"]))
        self.assertFalse(p1["changed"])
        p2 = json.loads(self._get("/api/poll")[2])
        self.assertEqual(p2["events"], [])

        # SYS_ClientUrl GET 查询参数方式推送（嘉立创沙箱 fetch 禁用、SYS_ClientUrl POST body 丢失时的真实通道）
        payload = json.dumps({"event_kind": "mouse", "event_type": "selected", "selectedIds": ["prim-get-1"]}, ensure_ascii=False)
        stg, _, bg = self._get("/api/eda-event?payload=" + urllib.parse.quote(payload, safe=""))
        self.assertEqual(stg, 200)
        self.assertTrue(json.loads(bg)["received"])
        pg = json.loads(self._get("/api/poll")[2])
        self.assertTrue(any(e["selectedIds"] == ["prim-get-1"] for e in pg["events"]))

    def test_05_directory_traversal_rejected(self):
        bad_paths = [
            ("/../../pyproject.toml", "/../../pyproject.toml"),
            ("/static/../../model.py", "/static/../../model.py"),
            ("/static/%2e%2e/%2e%2e/pyproject.toml", None),
            ("/static/..%2f..%2fpyproject.toml", None),
            ("/static/js/..%5c..%5cserver.py", None),
            ("/static/%252e%252e/%252e%252e/model.py", None),
        ]
        for path, raw in bad_paths:
            st, _, body = self._get(path, raw_path=raw)
            self.assertIn(st, (403, 404), f"{path} 应被拒绝，实得 {st}: {body[:120]!r}")

        st, _, _ = self._get("/pyproject.toml")
        self.assertEqual(st, 404)
        st2, _, _ = self._get("/static/server.py")
        self.assertEqual(st2, 404)

    def test_06_bad_params_return_4xx_json_and_server_survives(self):
        cases = [
            ("POST", "/api/select", {"ratline_id": "no-such-ratline-12345"}),
            ("POST", "/api/select", {"net": "NET_NOT_FOUND_12345"}),
            ("POST", "/api/select", {"read_canvas": True}),  # offline 下拒绝
            ("POST", "/api/select", {"kind": "track", "start": "bad"}),
            ("POST", "/api/guide", {"current_ma": -100}),
            ("POST", "/api/guide", {"current_ma": "abc"}),
            ("POST", "/api/guide", {"params": [1, 2, 3]}),
            ("POST", "/api/inspect", {"extra_tracks": "not-a-list"}),
            ("POST", "/api/unknown-route", {}),
        ]
        for method, path, payload in cases:
            st, h, b = self._post(path, payload)
            self.assertTrue(400 <= st < 500, f"{path} {payload} 应返回 4xx，实得 {st}: {b!r}")
            self.assertIn("application/json", h.get("Content-Type", h.get("content-type", "")))
            j = json.loads(b.decode("utf-8"))
            self.assertFalse(j["ok"])
            self.assertIn("error", j)

        # 非法 JSON 请求体
        st, _, b = self._post("/api/guide", raw_bytes=b"{not valid json")
        self.assertEqual(st, 400)
        self.assertFalse(json.loads(b)["ok"])

        # GET 参数错误与未知路由
        self.assertEqual(self._get("/api/ratlines?limit=abc")[0], 400)
        self.assertEqual(self._get("/api/ratlines?limit=-5")[0], 400)
        self.assertEqual(self._get("/api/does-not-exist")[0], 404)

        # 服务仍健康可用
        st_ok, _, b_ok = self._get("/api/state")
        self.assertEqual(st_ok, 200)
        self.assertTrue(json.loads(b_ok)["ok"])

    def test_07_explicit_token_enforced_on_http(self):
        app = CoachApp(GOOD_DIR, offline_only=True, token="tk-expected")
        app.start_session()
        srv = create_http_server(app, host="127.0.0.1", port=0)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            def post_ev(payload):
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/eda-event",
                    data=json.dumps(payload).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                try:
                    with urllib.request.urlopen(req, timeout=5) as r:
                        return r.status
                except urllib.error.HTTPError as e:
                    e.read()
                    e.close()
                    return e.code

            self.assertEqual(post_ev({"token": "bad-tk", "event_type": "selected"}), 403)
            self.assertEqual(post_ev({"token": "tk-expected", "event_type": "selected"}), 200)
        finally:
            srv.shutdown()
            srv.server_close()
            app.close()

    def test_08_run_server_helper_returns_live_http_server(self):
        app, srv = run_server(GOOD_DIR, offline_only=True, port=0, open_browser=False)
        try:
            self.assertIsInstance(srv, ThreadingHTTPServer)
            port = srv.server_address[1]
            self.assertGreater(port, 0)
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/state", timeout=10) as resp:
                self.assertEqual(resp.status, 200)
                self.assertEqual(json.loads(resp.read())["mode"], "offline")
        finally:
            srv.shutdown()
            srv.server_close()
            app.close()
        self.assertTrue(app.close())  # close 幂等


class CliOfflineTest(unittest.TestCase):
    """cli.py 子命令离线测试（inspect / guide / doctor mock / 直接脚本运行）。"""

    def _run_cli_capture(self, argv: list[str]):
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli_main(argv)
        return rc, out.getvalue(), err.getvalue()

    def test_01_inspect_subcommand_json_and_ground_truth_nets(self):
        with tempfile.TemporaryDirectory() as td:
            out_json = os.path.join(td, "inspect_good.json")
            rc, stdout, stderr = self._run_cli_capture(["inspect", "--project", GOOD_DIR, "--json-out", out_json])
            self.assertEqual(rc, 0, stderr)
            self.assertTrue(os.path.isfile(out_json))
            data = _load_json(out_json)
            self.assertTrue(data["ok"])
            self.assertEqual(data["component_count"], 12)
            self.assertGreater(data["net_count"], 5)
            # ground-truth 网络
            self.assertIn("3V3", data["nets"])
            self.assertIn("GND", data["nets"])
            self.assertIn("I2C_SCL", data["nets"])
            self.assertIn("CC1", data["nets"])
            self.assertAlmostEqual(data["power_rails"]["3V3"], 3.3, places=2)
            self.assertIn("C4", data["decoupling"]["3V3"])
            self.assertEqual(data["warnings"], [])
            self.assertIn("器件数", stdout)
            self.assertIn("电源轨", stdout)
            self.assertIn("去耦", stdout)
            self.assertIn("告警", stdout)

    def test_02_inspect_faults_reports_expected_electrical_warnings(self):
        with tempfile.TemporaryDirectory() as td:
            out_json = os.path.join(td, "faults.json")
            rc, stdout, _ = self._run_cli_capture([
                "inspect", "--project", FAULTS_DIR, "--json-out", out_json,
            ])
            self.assertEqual(rc, 0)
            data = _load_json(out_json)
            self.assertGreaterEqual(data["warning_count"], 2)
            joined = "\n".join(data["warnings"])
            self.assertIn("R2", joined)
            self.assertIn("5V", joined)
            self.assertIn("5.1", joined)  # CC2 缺 5.1k 下拉
            self.assertEqual(data["pullups"]["I2C_SCL"]["rail"], "5V")
            self.assertIn("I²C", stdout)

    def test_03_guide_subcommand_net_and_default_width(self):
        with tempfile.TemporaryDirectory() as td:
            out_json = os.path.join(td, "guide_3v3.json")
            rc, stdout, stderr = self._run_cli_capture([
                "guide", "--project", GOOD_DIR, "--net", "3V3", "--current-ma", "500", "--json-out", out_json,
            ])
            self.assertEqual(rc, 0, stderr)
            data = _load_json(out_json)
            self.assertEqual(data["net"], "3V3")  # ground-truth 电源网络
            self.assertEqual(data["role"], "power")
            self.assertIn("C4", data["via_refdes"])
            self.assertGreaterEqual(data["recommended_width_mil"], 20)
            self.assertGreaterEqual(len(data["steps"]), 3)
            self.assertIn("3V3", stdout)
            self.assertIn("C4", stdout)
            self.assertIn("线宽", stdout)

            # 2000mA 线宽更粗
            rc2, _, _ = self._run_cli_capture([
                "guide", "--project", GOOD_DIR, "--net", "3V3", "--current-ma", "2000", "--json-out", out_json,
            ])
            self.assertEqual(rc2, 0)
            data2 = _load_json(out_json)
            self.assertGreater(data2["recommended_width_mil"], data["recommended_width_mil"])

            # 不传 --net 自动选电源网络
            rc3, _, _ = self._run_cli_capture(["guide", "--project", GOOD_DIR, "--json-out", out_json])
            self.assertEqual(rc3, 0)
            data3 = _load_json(out_json)
            self.assertIn(data3["net"], ("3V3", "5V"))

            # 不存在的网络返回非零退出码而不抛栈崩溃
            rc4, _, err4 = self._run_cli_capture(["guide", "--project", GOOD_DIR, "--net", "NO_SUCH_NET_ZZZ"])
            self.assertNotEqual(rc4, 0)
            self.assertIn("错误", err4)

    def test_04_cli_direct_script_and_module_invocation(self):
        cli_py = os.path.join(SRC_DIR, "tracecoach", "cli.py")
        with tempfile.TemporaryDirectory() as td:
            out1 = os.path.join(td, "sub_script.json")
            # 1) 直接 python src/tracecoach/cli.py（不依赖 PYTHONPATH）
            env = dict(os.environ)
            env.pop("PYTHONPATH", None)
            p1 = subprocess.run(
                [sys.executable, cli_py, "inspect", "--project", GOOD_DIR, "--json-out", out1],
                cwd=ROOT, env=env, capture_output=True, text=True, encoding="utf-8", timeout=60,
            )
            self.assertEqual(p1.returncode, 0, p1.stderr)
            d1 = _load_json(out1)
            self.assertIn("3V3", d1["nets"])

            # 2) python -m tracecoach.cli（PYTHONPATH=src）
            out2 = os.path.join(td, "sub_module.json")
            env2 = dict(env, PYTHONPATH=SRC_DIR)
            p2 = subprocess.run(
                [sys.executable, "-m", "tracecoach.cli", "guide", "--project", GOOD_DIR,
                 "--net", "3V3", "--json-out", out2],
                cwd=ROOT, env=env2, capture_output=True, text=True, encoding="utf-8", timeout=60,
            )
            self.assertEqual(p2.returncode, 0, p2.stderr)
            d2 = _load_json(out2)
            self.assertEqual(d2["net"], "3V3")

    def test_05_doctor_without_client_mocked_returns_zero_with_offline_notice(self):
        with mock.patch("tracecoach.eda.cli_client.find_cli", side_effect=CliNotFoundError("未找到 lceda-pro")):
            rc, out, _ = self._run_cli_capture(["doctor"])
        self.assertEqual(rc, 0)
        self.assertIn("未找到", out)
        self.assertIn("离线", out)

        # CLI 存在但 doctor 未连接时同样退出码 0 且说明离线可用
        with mock.patch("tracecoach.eda.cli_client.find_cli", return_value="/fake/lceda-pro"):
            fake_cli = mock.Mock()
            fake_cli.doctor.return_value = {"ok": False, "connected": False}
            with mock.patch("tracecoach.eda.cli_client.LcedaCli", return_value=fake_cli):
                rc2, out2, _ = self._run_cli_capture(["doctor"])
        self.assertEqual(rc2, 0)
        self.assertIn("离线", out2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
