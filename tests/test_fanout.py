"""细间距扇出识别与扇出质量检查（fanout.py、CLI fanout、CoachApp /api/fanout）离线单测。

全部测试纯 Python 标准库、不打开任何嘉立创 EDA 会话。
运行：python tests/test_fanout.py  或  PYTHONPATH=src python -m unittest tests.test_fanout -v
"""
from __future__ import annotations

import contextlib
import io
import json
import math
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC_DIR = os.path.join(ROOT, "src")
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

from tracecoach.cli import main as cli_main
from tracecoach.eda.overlay import inspect_to_overlay_shapes
from tracecoach.model import BoardModel, ComponentInfo, Pad, SelectedTarget, TopologyInfo, Track, Via
from tracecoach.pcb.fanout import analyze_fanout, analyze_pad_fanout, component_pitch_mil, is_fine_pitch_device
from tracecoach.pcb.inspector import inspect_tracks
from tracecoach.ui.server import CoachApp, create_http_server

GOOD_DIR = os.path.join(ROOT, "examples", "fixtures", "sensor_node_good")


def pad(pid, refdes, num, net, x, y, w=20.0, h=20.0, layer=1, hole=0.0, pin_name=""):
    return Pad(
        primitive_id=pid, component_id=refdes, refdes=refdes, number=str(num), pin_name=pin_name,
        net=net, x=float(x), y=float(y), width=float(w), height=float(h), layer=layer, hole_diameter=hole,
    )


def seg(net, x1, y1, x2, y2, width=10.0, layer=1):
    return Track(net=net, layer=layer, x1=float(x1), y1=float(y1), x2=float(x2), y2=float(y2), width=float(width))


def via(net, x, y, d=24.0):
    return Via(net=net, x=float(x), y=float(y), diameter=float(d), hole_diameter=12.0)


def fine_board(pads, tracks=None, vias=None, refdes="U1", footprint="LQFP-48_L7.0-P0.5"):
    comps = [ComponentInfo(refdes=refdes, footprint_name=footprint)]
    return BoardModel(components=comps, pads=list(pads), tracks=list(tracks or []), vias=list(vias or []))


def codes(rep_or_findings):
    fs = rep_or_findings.findings if hasattr(rep_or_findings, "findings") else rep_or_findings
    return [f.code for f in fs]


class TestFanoutCore(unittest.TestCase):
    def test_01_fine_pitch_detection_and_pitch(self):
        pads = [pad(f"p{i}", "U1", i, f"N{i}", i * 20.0, 0, w=10, h=12) for i in range(12)]
        b = fine_board(pads, footprint="Custom-12")
        self.assertAlmostEqual(component_pitch_mil(pads), 20.0, places=2)
        fine, pitch = is_fine_pitch_device("U1", b.components[0], pads, pitch_max_mil=32.0)
        self.assertTrue(fine)
        self.assertAlmostEqual(pitch, 20.0, places=2)
        # 普通 0402 两焊盘不算细间距 IC
        small = [pad("a", "R1", 1, "A", 0, 0, w=20, h=20), pad("b", "R1", 2, "B", 30, 0, w=20, h=20)]
        self.assertFalse(is_fine_pitch_device("R1", None, small)[0])

    def test_02_unfanned_signal_vs_gnd_power_exemption(self):
        pads = [
            pad("s1", "U1", "1", "SIG1", 0, 0), pad("s2", "U1", "2", "SIG2", 20, 0),
            pad("g1", "U1", "3", "GND", 40, 0), pad("p1", "U1", "4", "3V3", 60, 0),
        ]
        b = fine_board(pads)
        topo = TopologyInfo(gnd_nets=["GND"], power_rails={"3V3": 3.3})
        rep = analyze_fanout(b, topo, refdes="U1")
        cd = codes(rep)
        self.assertEqual(cd.count("fanout_unrouted"), 2)
        self.assertEqual(cd.count("fanout_power_plane_info"), 2)
        for f in rep.findings:
            if f.code == "fanout_power_plane_info":
                self.assertEqual(f.severity, "info")
        self.assertEqual(rep.signal_pads, 2)
        self.assertEqual(rep.fanned_signal_pads, 0)
        self.assertEqual(rep.unfanned_signal_pads, 2)
        self.assertAlmostEqual(rep.fanout_rate_pct, 0.0)

    def test_03_bga_via_in_pad_counts_as_fanned(self):
        # BGA 盘中孔：过孔中心就在焊盘中心，没有任何表层 track 也是正常扇出
        pads = [pad("b1", "U2", "A1", "SIG_B", 100, 100, w=18, h=18), pad("b2", "U2", "A2", "SIG_C", 140, 100, w=18, h=18)]
        b = BoardModel(
            components=[ComponentInfo(refdes="U2", footprint_name="BGA-64_8x8")],
            pads=pads, tracks=[], vias=[via("SIG_B", 100, 100)],
        )
        info_b1 = analyze_pad_fanout(b, pads[0])
        info_b2 = analyze_pad_fanout(b, pads[1])
        self.assertNotEqual(info_b1.status, "unfanned")
        self.assertTrue(info_b1.has_via)
        self.assertEqual(info_b2.status, "unfanned")

    def test_04_smd_ignores_other_layer_track_crossing(self):
        p = pad("s1", "U1", "1", "SIG1", 0, 0, w=20, h=20, layer=1)
        # 同网络铜线位于底层 L2 从焊盘上方穿过（无过孔桥接）：SMD 不可直接连接，不能误判为已扇出
        t = seg("SIG1", -50, 0, 50, 0, width=10, layer=2)
        b = fine_board([p], tracks=[t])
        info = analyze_pad_fanout(b, p)
        self.assertEqual(info.status, "unfanned")

    def test_05_via_stub_length_and_tolerance(self):
        p = pad("s1", "U1", "1", "SIG1", 0, 0, w=20, h=20)
        # 焊盘 0,0 -> 铜线到 (120,0)，过孔在 (120,0)：焊盘中心到过孔路径约 120mil
        t = seg("SIG1", 5, 0, 120, 0, width=10)
        b = fine_board([p], tracks=[t], vias=[via("SIG1", 120, 0)])
        tight = analyze_pad_fanout(b, p, max_stub_mil=80.0)
        self.assertEqual(tight.status, "stub_long")
        self.assertGreater(tight.stub_length_mil, 100.0)
        self.assertLess(tight.stub_length_mil, 125.0)
        loose = analyze_pad_fanout(b, p, max_stub_mil=200.0)
        self.assertEqual(loose.status, "ok")

    def test_06_neck_width_thin_detection(self):
        p = pad("s1", "U1", "1", "SIG1", 0, 0, w=24, h=24)
        t = seg("SIG1", 5, 0, 80, 0, width=3.0)
        b = fine_board([p], tracks=[t])
        info = analyze_pad_fanout(b, p, min_neck_width_mil=5.0)
        self.assertEqual(info.status, "neck_thin")

    def test_07_fanout_report_counts_and_rate(self):
        pads = [
            pad("s1", "U1", "1", "S1", 0, 0), pad("s2", "U1", "2", "S2", 20, 0),
            pad("s3", "U1", "3", "S3", 40, 0), pad("s4", "U1", "4", "S4", 60, 0),
            pad("g1", "U1", "5", "GND", 80, 0), pad("g2", "U1", "6", "GND", 100, 0),
        ]
        # S1、S2 有短线扇出（不到过孔也不超长），S3、S4 未扇出
        ts = [seg("S1", 5, 0, 40, 0), seg("S2", 25, 0, 60, 0)]
        b = fine_board(pads, tracks=ts)
        rep = analyze_fanout(b, TopologyInfo(gnd_nets=["GND"]), refdes="U1")
        self.assertEqual(rep.signal_pads, 4)
        self.assertEqual(rep.fanned_signal_pads, 2)
        self.assertEqual(rep.unfanned_signal_pads, 2)
        self.assertAlmostEqual(rep.fanout_rate_pct, 50.0)
        self.assertEqual(rep.devices[0]["fanout_rate_pct"], 50.0)


class TestFanoutDiffSymmetry(unittest.TestCase):
    def _topo(self):
        return TopologyInfo(diff_pairs=[["USB_DP", "USB_DM"]], usb_diff_nets=["USB_DP", "USB_DM"])

    def test_08_diff_fanout_one_side_unrouted(self):
        p_p = pad("pp", "J1", "A6", "USB_DP", 0, 0, w=16, h=16)
        p_n = pad("pn", "J1", "A7", "USB_DM", 0, 25, w=16, h=16)
        t_p = seg("USB_DP", 5, 0, 60, 0, width=10)
        b = fine_board([p_p, p_n], tracks=[t_p], refdes="J1", footprint="USB-C-SMD")
        rep = analyze_fanout(b, self._topo(), refdes="J1")
        asym = [f for f in rep.findings if f.code == "diff_fanout_asymmetry"]
        self.assertEqual(len(asym), 1)
        self.assertIn("未扇", asym[0].measured)

    def test_09_diff_fanout_stub_imbalance_and_balanced(self):
        p_p = pad("pp", "J1", "A6", "USB_DP", 0, 0, w=16, h=16)
        p_n = pad("pn", "J1", "A7", "USB_DM", 0, 25, w=16, h=16)
        # P 铜线 40mil 无过孔（链末端 stub≈40），N 铜线 95mil 无过孔（链末端 stub≈95）：差 ≈55mil > 10mil
        ts = [seg("USB_DP", 5, 0, 45, 0), seg("USB_DM", 5, 25, 100, 25)]
        b = fine_board([p_p, p_n], tracks=ts, refdes="J1", footprint="USB-C-SMD")
        rep = analyze_fanout(b, self._topo(), refdes="J1", params={"diff_stub_tol_mil": 10.0})
        self.assertIn("diff_fanout_asymmetry", codes(rep))

        # 对称扇出：两侧同长铜线 -> 不报不对称
        ts_ok = [seg("USB_DP", 5, 0, 45, 0), seg("USB_DM", 5, 25, 45, 25)]
        b_ok = fine_board([p_p, p_n], tracks=ts_ok, refdes="J1", footprint="USB-C-SMD")
        rep_ok = analyze_fanout(b_ok, self._topo(), refdes="J1")
        self.assertNotIn("diff_fanout_asymmetry", codes(rep_ok))


class TestFanoutIntegration(unittest.TestCase):
    def test_10_inspect_tracks_fanout_opt_in_and_default_unchanged(self):
        p = pad("s1", "U1", "1", "SIG_FAN", 0, 0, w=16, h=16)
        # 另给远端无接触 track 以免 inspector 默认无走线分支干扰判断——直接传空 drawn_tracks 看默认分支
        b = fine_board([p])
        t = SelectedTarget(kind="pad", net="SIG_FAN", start=(0, 0), end=(0, 0), start_id="s1", start_label="U1.1", end_label="U1.1")
        rep_def = inspect_tracks(b, t, [], TopologyInfo())
        self.assertNotIn("fanout_unrouted", codes(rep_def))
        rep_on = inspect_tracks(b, t, [], TopologyInfo(), include_fanout=True)
        self.assertIn("fanout_unrouted", codes(rep_on))

    def test_11_overlay_shapes_from_fanout_report_finite(self):
        b = fine_board([pad("s1", "U1", "1", "SIG1", 0, 0), pad("g1", "U1", "2", "GND", 20, 0)])
        rep = analyze_fanout(b, TopologyInfo(gnd_nets=["GND"]), refdes="U1").to_inspect_report("SIG1")
        shapes = inspect_to_overlay_shapes(rep)
        self.assertTrue(shapes["strings"] or shapes["polylines"])
        for s in shapes["strings"]:
            self.assertTrue(math.isfinite(s["x"]) and math.isfinite(s["y"]))
            self.assertNotIn("NaN", s["text"])

    def test_12_cli_fanout_json_and_text(self):
        with tempfile.TemporaryDirectory(prefix="tc_fanout_") as td:
            out_j = os.path.join(td, "fanout.json")
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cli_main(["fanout", "--project", GOOD_DIR, "--refdes", "U1", "--json-out", out_j])
            self.assertEqual(rc, 0)
            self.assertIn("扇出检查", buf.getvalue())
            with open(out_j, encoding="utf-8") as fh:
                data = json.load(fh)
            self.assertTrue(data["ok"])
            self.assertEqual(data["devices"][0]["refdes"], "U1")
            self.assertGreater(data["devices"][0]["pitch_mil"], 0)

            buf2 = io.StringIO()
            with contextlib.redirect_stdout(buf2):
                rc2 = cli_main(["fanout", "--project", GOOD_DIR, "--refdes", "U1", "--json"])
            self.assertEqual(rc2, 0)
            self.assertTrue(json.loads(buf2.getvalue())["ok"])

    def test_13_fanout_missing_refdes_returns_clean_summary(self):
        from tracecoach.eprj3.project import load_project
        pm = load_project(GOOD_DIR, include_pcb=True, compute_ratslines=False)
        rep = analyze_fanout(pm.boards[0], pm.topology, refdes="U99")
        self.assertIn("U99", rep.summary)
        self.assertEqual(rep.findings, [])


class TestFanoutHttpApi(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = CoachApp(GOOD_DIR, offline_only=True)
        cls.app.start_session()
        cls.srv = create_http_server(cls.app, "127.0.0.1", port=0)
        cls.port = cls.srv.server_address[1]
        cls.thread = threading.Thread(target=cls.srv.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        cls.app.close()

    def _req(self, method, path, body=None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=data, method=method)
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8"))

    def test_14_get_and_post_fanout_routes(self):
        st, d = self._req("GET", "/api/fanout?refdes=U1")
        self.assertEqual(st, 200)
        self.assertTrue(d["ok"])
        self.assertEqual(d["devices"][0]["refdes"], "U1")

        st2, d2 = self._req("POST", "/api/fanout", {"refdes": "U1", "params": {"max_stub_mil": 60}})
        self.assertEqual(st2, 200)
        self.assertEqual(d2["scope"], "refdes")

        st3, d3 = self._req("POST", "/api/action", {"action": "fanout", "refdes": "U1"})
        self.assertEqual(st3, 200)
        self.assertTrue(d3["ok"])

    def test_15_fanout_param_validation_and_method_404(self):
        st, _ = self._req("POST", "/api/fanout", {"refdes": 123})
        self.assertEqual(st, 400)
        st2, _ = self._req("POST", "/api/fanout", {"params": "bad"})
        self.assertEqual(st2, 400)

    def test_16_app_fanout_report_method_direct(self):
        d = self.app.fanout_report(refdes="U1")
        self.assertTrue(d["ok"])
        self.assertEqual(d["signal_pads"], 40)


if __name__ == "__main__":
    unittest.main()
