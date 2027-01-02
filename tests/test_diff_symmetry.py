"""差分对内间距偏差与换层/伴地回流对称检查（diff_symmetry.py、CLI diff-check、HTTP /api/diff-geometry）离线单测。"""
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
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC_DIR = os.path.join(ROOT, "src")
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

from tracecoach.cli import main as cli_main
from tracecoach.eda.overlay import inspect_to_overlay_shapes
from tracecoach.model import BoardModel, ComponentInfo, Pad, SelectedTarget, TopologyInfo, Track, Via
from tracecoach.pcb.diff_symmetry import inspect_diff_geometry
from tracecoach.pcb.inspector import inspect_tracks
from tracecoach.ui.server import CoachApp, create_http_server

GOOD_DIR = os.path.join(ROOT, "examples", "fixtures", "sensor_node_good")


def pad(pid, refdes, num, net, x, y, w=20.0, h=20.0):
    return Pad(primitive_id=pid, refdes=refdes, number=str(num), net=net, x=float(x), y=float(y), width=w, height=h)


def seg(net, x1, y1, x2, y2, w=10.0, layer=1):
    return Track(net=net, layer=layer, x1=float(x1), y1=float(y1), x2=float(x2), y2=float(y2), width=w)


def via(net, x, y):
    return Via(net=net, x=float(x), y=float(y))


def topo():
    return TopologyInfo(diff_pairs=[["USB_DP", "USB_DM"]], usb_diff_nets=["USB_DP", "USB_DM"], gnd_nets=["GND"])


def board_with(ts, vs=None, extra_pads=None):
    pads = [
        pad("pp0", "J1", "A6", "USB_DP", 0, 0), pad("pp1", "U1", "33", "USB_DP", 400, 0),
        pad("pn0", "J1", "A7", "USB_DM", 0, 18), pad("pn1", "U1", "32", "USB_DM", 400, 18),
    ] + list(extra_pads or [])
    return BoardModel(components=[ComponentInfo(refdes="J1"), ComponentInfo(refdes="U1")], pads=pads, tracks=list(ts), vias=list(vs or []))


def tgt():
    return SelectedTarget(kind="track", net="USB_DP", nets=["USB_DP"], start=(0.0, 0.0), end=(400.0, 0.0))


def codes(r):
    return [f.code for f in r.findings]


class TestDiffSpacing(unittest.TestCase):
    def test_01_spacing_ok_not_reported_as_mismatch(self):
        # 线宽 10，中心距 18 -> 边到边间距 8mil；平行段 x=100..300（远离两端焊盘豁免区）
        ts = [seg("USB_DP", 0, 0, 400, 0, w=10), seg("USB_DM", 0, 18, 400, 18, w=10)]
        rep = inspect_diff_geometry(board_with(ts), target=tgt(), topology=topo())
        self.assertTrue(rep.applicable)
        self.assertIn("diff_spacing_ok", codes(rep))
        self.assertNotIn("diff_spacing_mismatch", codes(rep))

    def test_02_spacing_mismatch_detected_with_numbers(self):
        # 边到边间距 25mil（中心距 35）
        ts = [seg("USB_DP", 0, 0, 400, 0, w=10), seg("USB_DM", 0, 35, 400, 35, w=10)]
        rep = inspect_diff_geometry(board_with(ts), target=tgt(), topology=topo())
        self.assertIn("diff_spacing_mismatch", codes(rep))
        f = next(f for f in rep.findings if f.code == "diff_spacing_mismatch")
        self.assertAlmostEqual(f.details["avg_gap_mil"], 25.0, places=1)
        self.assertAlmostEqual(f.details["target_gap_mil"], 8.0, places=1)
        self.assertGreater(f.details["coupled_len_mil"], 200.0)

    def test_03_short_parallel_stubs_not_flagged(self):
        # 只有 30mil 平行重叠段（<40mil），远处散开
        ts = [seg("USB_DP", 0, 0, 400, 0, w=10), seg("USB_DM", 0, 60, 30, 60, w=10)]
        rep = inspect_diff_geometry(board_with(ts), target=tgt(), topology=topo())
        self.assertNotIn("diff_spacing_mismatch", codes(rep))

    def test_04_pad_exemption_zone_not_flagged(self):
        # 平行重叠段位于 (0..60, y) 中点 30mil，距焊盘(0,0)与 target.start(0,0) 仅 30mil < 35mil 豁免半径
        ts = [seg("USB_DP", 0, 0, 400, 0, w=10), seg("USB_DM", 0, 35, 60, 35, w=10), seg("USB_DM", 60, 35, 350, 400, w=10)]
        rep = inspect_diff_geometry(board_with(ts), target=tgt(), topology=topo())
        self.assertNotIn("diff_spacing_mismatch", codes(rep))

    def test_05_different_layers_not_spacings_matched(self):
        # N 在底层 L2，与顶层 P 不做同层间距核对；但走线层不一致会由 via_symmetry 提示（这里只看间距不报）
        ts = [seg("USB_DP", 0, 0, 400, 0, w=10, layer=1), seg("USB_DM", 0, 35, 400, 35, w=10, layer=2)]
        rep = inspect_diff_geometry(board_with(ts), target=tgt(), topology=topo())
        self.assertNotIn("diff_spacing_mismatch", codes(rep))


class TestDiffViaAndReturn(unittest.TestCase):
    def test_06_via_count_asymmetry_and_symmetry(self):
        # 过孔放在离耦合段远处，避免伴地检查干扰（同时给伴地 GND 过孔在附近）
        ts_ok = [seg("USB_DP", 0, 0, 400, 0, w=10), seg("USB_DM", 0, 18, 400, 18, w=10)]
        vs_sym = [via("USB_DP", 380, 0), via("USB_DM", 380, 18), via("GND", 380, 30)]
        b_sym = board_with(ts_ok, vs_sym, extra_pads=[pad("g0", "U1", "1", "GND", 380, 30)])
        rep_sym = inspect_diff_geometry(b_sym, target=tgt(), topology=topo())
        self.assertNotIn("diff_via_asymmetry", codes(rep_sym))

        vs_asym = [via("USB_DP", 380, 0), via("USB_DP", 385, 0), via("USB_DM", 380, 18), via("GND", 380, 30)]
        b_asym = board_with(ts_ok, vs_asym, extra_pads=[pad("g0", "U1", "1", "GND", 380, 30)])
        rep_asym = inspect_diff_geometry(b_asym, target=tgt(), topology=topo())
        self.assertIn("diff_via_asymmetry", codes(rep_asym))

    def test_07_via_layer_set_asymmetry(self):
        ts = [
            seg("USB_DP", 0, 0, 400, 0, w=10, layer=1), seg("USB_DP", 200, 0, 200, 40, w=10, layer=2),
            seg("USB_DM", 0, 18, 400, 18, w=10, layer=1),
        ]
        vs = [via("USB_DP", 200, 40), via("USB_DM", 390, 18), via("GND", 390, 30)]
        rep = inspect_diff_geometry(board_with(ts, vs), target=tgt(), topology=topo())
        self.assertIn("diff_via_asymmetry", codes(rep))

    def test_08_one_side_unrouted_via_progress_only(self):
        ts = [seg("USB_DP", 0, 0, 400, 0, w=10)]
        vs = [via("USB_DP", 200, 0)]
        rep = inspect_diff_geometry(board_with(ts, vs), target=tgt(), topology=topo())
        self.assertNotIn("diff_via_asymmetry", codes(rep))
        self.assertIn("in_progress", codes(rep))

    def test_09_missing_return_via_and_nearby_gnd_ok(self):
        ts = [seg("USB_DP", 0, 0, 400, 0), seg("USB_DM", 0, 18, 400, 18)]
        vs_far = [via("USB_DP", 100, 100), via("USB_DM", 100, 118), via("GND", 300, 100)]
        rep_far = inspect_diff_geometry(board_with(ts, vs_far), target=tgt(), topology=topo())
        self.assertIn("diff_missing_return_via", codes(rep_far))
        f = next(f for f in rep_far.findings if f.code == "diff_missing_return_via")
        self.assertEqual(f.details["missing_return_via_count"], 2)

        vs_near = [via("USB_DP", 100, 100), via("USB_DM", 100, 118), via("GND", 130, 100)]
        rep_near = inspect_diff_geometry(board_with(ts, vs_near), target=tgt(), topology=topo())
        self.assertNotIn("diff_missing_return_via", codes(rep_near))

    def test_10_return_via_default_80_not_trigger_at_60(self):
        ts = [seg("USB_DP", 0, 0, 400, 0), seg("USB_DM", 0, 18, 400, 18)]
        vs_far = [via("USB_DP", 100, 100), via("GND", 160, 100)]
        r_def = inspect_diff_geometry(board_with(ts, vs_far), target=tgt(), topology=topo())
        self.assertNotIn("diff_missing_return_via", codes(r_def))


class TestDiffGeometryIntegration(unittest.TestCase):
    def test_11_missing_via_triggers_and_param_relaxes(self):
        ts = [seg("USB_DP", 0, 0, 400, 0), seg("USB_DM", 0, 18, 400, 18)]
        # 距离 60mil：默认阈值 80 不触发；收紧阈值到 40 则触发
        vs = [via("USB_DP", 100, 100), via("GND", 160, 100)]
        b = board_with(ts, vs)
        self.assertNotIn("diff_missing_return_via", codes(inspect_diff_geometry(b, target=tgt(), topology=topo())))
        self.assertIn("diff_missing_return_via", codes(inspect_diff_geometry(b, target=tgt(), topology=topo(), params={"return_via_max_dist_mil": 40})))

    def test_12_non_diff_net_not_applicable_and_explicit_peer(self):
        r1 = inspect_diff_geometry(board_with([]), topology=topo(), net="3V3")
        self.assertFalse(r1.applicable)
        self.assertEqual(r1.findings, [])
        ts = [seg("A", 0, 0, 200, 0), seg("B", 0, 50, 200, 50)]
        r2 = inspect_diff_geometry(board_with(ts), topology=topo(), net="A", peer_net="B")
        self.assertTrue(r2.applicable)
        self.assertIn("diff_spacing_mismatch", codes(r2))

    def test_13_inspect_tracks_opt_in_and_overlay(self):
        # 注意 P/N 平行段 x=100..300 远离焊盘豁免区；P/N 间距 25mil 超目标 8mil
        ts = [seg("USB_DP", 100, 0, 300, 0), seg("USB_DM", 100, 35, 300, 35)]
        b = board_with(ts)
        t = tgt()
        r_def = inspect_tracks(b, t, ts, topo(), peer_net="USB_DM")
        self.assertNotIn("diff_spacing_mismatch", codes(r_def))
        r_on = inspect_tracks(b, t, ts, topo(), peer_net="USB_DM", include_diff_geometry=True)
        self.assertIn("diff_spacing_mismatch", codes(r_on))

        rep_dg = inspect_diff_geometry(b, target=t, topology=topo())
        shapes = inspect_to_overlay_shapes(rep_dg.to_inspect_report())
        for s in shapes["strings"]:
            self.assertTrue(math.isfinite(s["x"]) and math.isfinite(s["y"]))

    def test_14_cli_diff_check(self):
        buf = io.StringIO()
        with tempfile.TemporaryDirectory(prefix="tc_dg_") as td:
            out_j = os.path.join(td, "dg.json")
            with contextlib.redirect_stdout(buf):
                rc = cli_main(["diff-check", "--project", GOOD_DIR, "--net", "CC1", "--peer-net", "CC2", "--json-out", out_j])
            self.assertEqual(rc, 0)
            with open(out_j, encoding="utf-8") as fh:
                d = json.load(fh)
            self.assertTrue(d["ok"])
            self.assertTrue(d["applicable"])

            buf2 = io.StringIO()
            with contextlib.redirect_stdout(buf2):
                rc2 = cli_main(["diff-check", "--project", GOOD_DIR, "--net", "3V3", "--json"])
            self.assertEqual(rc2, 0)
            self.assertFalse(json.loads(buf2.getvalue())["applicable"])

        buf_err = io.StringIO()
        with contextlib.redirect_stderr(buf_err), contextlib.redirect_stdout(io.StringIO()):
            rc3 = cli_main(["diff-check", "--project", GOOD_DIR, "--net", "CC1", "--peer-net", "CC1"])
        self.assertEqual(rc3, 2)


class TestDiffGeometryHttp(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = CoachApp(GOOD_DIR, offline_only=True)
        cls.app.start_session()
        cls.srv = create_http_server(cls.app, "127.0.0.1", port=0)
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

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

    def test_15_http_get_post_action_diff_geometry(self):
        st, d = self._req("GET", "/api/diff-geometry?net=3V3")
        self.assertEqual(st, 200)
        self.assertTrue(d["ok"])
        self.assertFalse(d["applicable"])

        st2, d2 = self._req("POST", "/api/diff-geometry", {"net": "CC1", "peer_net": "CC2"})
        self.assertEqual(st2, 200)
        self.assertTrue(d2["applicable"])

        st3, d3 = self._req("POST", "/api/action", {"action": "diff_geometry", "net": "CC1", "peer_net": "CC2"})
        self.assertEqual(st3, 200)
        self.assertTrue(d3["ok"])

    def test_16_http_validation_and_inspect_current_non_diff_unaffected(self):
        st, _ = self._req("POST", "/api/diff-geometry", {"net": 123})
        self.assertEqual(st, 400)
        st2, _ = self._req("POST", "/api/diff-geometry", {"net": "CC1", "peer_net": "CC1"})
        self.assertEqual(st2, 400)
        # inspect_current 开启 include_diff_geometry=True 后非差分网络（3V3）行为不变
        st3, d3 = self._req("POST", "/api/inspect", {"current_ma": 500})
        self.assertEqual(st3, 200)
        self.assertNotIn("diff_spacing_mismatch", [f["code"] for f in d3["report"]["findings"]])


if __name__ == "__main__":
    unittest.main()
