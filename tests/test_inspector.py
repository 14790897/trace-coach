import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

import math
import unittest

from tracecoach.model import (
    BoardModel,
    ComponentInfo,
    KeepoutZone,
    Pad,
    SelectedTarget,
    TopologyInfo,
    Track,
)
from tracecoach.pcb.inspector import inspect_tracks
from tracecoach.pcb.router import point_to_segment_dist


def _pad(pid, refdes, num, net, x, y, w=24.0, h=24.0):
    return Pad(primitive_id=pid, component_id=refdes, refdes=refdes, number=num, net=net, x=x, y=y, width=w, height=h, layer=1)


def build_fixture(extra_keepouts=None):
    board = BoardModel(
        name="InspBoard",
        bbox=(-50.0, -200.0, 700.0, 200.0),
        components=[
            ComponentInfo(refdes="U1"),
            ComponentInfo(refdes="C1"),
            ComponentInfo(refdes="U2"),
            ComponentInfo(refdes="R1"),
        ],
        pads=[
            _pad("pad_src", "U1", "1", "3V3", 0.0, 0.0),
            _pad("pad_c1", "C1", "1", "3V3", 100.0, 0.0),
            _pad("pad_c1g", "C1", "2", "GND", 100.0, -120.0),
            _pad("pad_dst", "U2", "3", "3V3", 300.0, 0.0),
            # 异网 GND 电阻焊盘放在 (200, 120)，正常沿 y=0 或 y=±60 的测试线都有充足间距
            _pad("pad_gnd_r", "R1", "1", "GND", 200.0, 120.0),
        ],
        keepouts=list(extra_keepouts or []),
    )
    topo = TopologyInfo(
        gnd_nets=["GND"],
        power_rails={"3V3": 3.3},
        decoupling_caps_by_net={"3V3": ["C1"]},
        roles_by_net={"3V3": "power"},
    )
    target = SelectedTarget(
        kind="ratline", net="3V3", start=(0.0, 0.0), end=(300.0, 0.0),
        start_id="pad_src", end_id="pad_dst", start_label="U1.1", end_label="U2.3",
    )
    return board, topo, target


def codes_of(report):
    return [f.code for f in report.findings]


class TestInspector(unittest.TestCase):
    def test_good_tracks_pass_and_have_ok(self):
        board, topo, target = build_fixture()
        tracks = [
            Track(primitive_id="t1", net="3V3", x1=0, y1=0, x2=100, y2=0, width=25.0),
            Track(primitive_id="t2", net="3V3", x1=100, y1=0, x2=300, y2=0, width=25.0),
        ]
        rep = inspect_tracks(board, target, tracks, topo)
        self.assertEqual(rep.status, "pass", msg=rep.summary)
        self.assertEqual(rep.target_net, "3V3")
        self.assertEqual(rep.checked_track_count, 2)
        self.assertTrue(rep.netlist_unchanged)
        self.assertTrue(any(f.code == "width_ok" and f.severity == "ok" for f in rep.findings))
        self.assertFalse(any(f.severity in ("error", "warning") for f in rep.findings))

        # 一根直线穿过 C_dec 焊盘同样算途经，不应报 bypass
        rep2 = inspect_tracks(board, target, [Track(net="3V3", x1=0, y1=0, x2=300, y2=0, width=20.0)], topo)
        self.assertEqual(rep2.status, "pass", msg=str(codes_of(rep2)))

    def test_dict_tracks_key_aliases(self):
        board, topo, target = build_fixture()
        d1 = {"startX": 0, "startY": 0, "endX": 100, "endY": 0, "width": 25, "net": "3V3"}
        d2 = {"x1": 100, "y1": 0, "x2": 300, "y2": 0, "width": 25, "net": "3V3"}
        rep = inspect_tracks(board, target, [d1, d2], topo)
        self.assertEqual(rep.status, "pass", msg=str(codes_of(rep)))

    def test_thin_track_numeric_measured_expected(self):
        board, topo, target = build_fixture()
        tracks = [Track(net="3V3", x1=0, y1=0, x2=300, y2=0, width=8.0)]
        rep = inspect_tracks(board, target, tracks, topo, min_width_mil=20.0)
        self.assertEqual(rep.status, "fail")
        thins = [f for f in rep.findings if f.code == "thin_track"]
        self.assertEqual(len(thins), 1)
        f = thins[0]
        self.assertEqual(f.severity, "error")
        self.assertIn("8", f.measured)
        self.assertIn("mil", f.measured)
        self.assertIn("20", f.expected)
        self.assertIn("mil", f.expected)

    def test_thin_track_uses_current_estimate_default(self):
        board, topo, target = build_fixture()
        # 不传 min_width_mil，传 current_ma=1500 -> 最小线宽很大，15mil 必报细线
        rep = inspect_tracks(board, target, [Track(net="3V3", x1=0, y1=0, x2=300, y2=0, width=15.0)], topo, current_ma=1500.0)
        self.assertIn("thin_track", codes_of(rep))
        self.assertEqual(rep.status, "fail")

    def test_bypasses_decoupling_warn_and_fix_polyline(self):
        board, topo, target = build_fixture()
        # 从上方绕行，已连通 start->goal，但没碰到 (100,0) 的 C1 焊盘
        tracks = [
            Track(net="3V3", x1=0, y1=0, x2=0, y2=60, width=25.0),
            Track(net="3V3", x1=0, y1=60, x2=300, y2=60, width=25.0),
            Track(net="3V3", x1=300, y1=60, x2=300, y2=0, width=25.0),
        ]
        rep = inspect_tracks(board, target, tracks, topo)
        self.assertEqual(rep.status, "warn", msg=str(codes_of(rep)))
        self.assertIn("bypasses_decoupling", codes_of(rep))
        f = [f for f in rep.findings if f.code == "bypasses_decoupling"][0]
        self.assertEqual(f.severity, "warning")
        self.assertGreaterEqual(len(f.fix_polyline), 3)
        # fix_polyline 经过电容焊盘且首尾仍接原起终点
        self.assertLessEqual(
            point_to_segment_dist(100.0, 0.0, f.fix_polyline[0][0], f.fix_polyline[0][1], f.fix_polyline[-1][0], f.fix_polyline[-1][1]),
            200.0,
        )
        self.assertLess(math.hypot(f.fix_polyline[0][0] - 0.0, f.fix_polyline[0][1] - 0.0), 2.0)
        self.assertLess(math.hypot(f.fix_polyline[-1][0] - 300.0, f.fix_polyline[-1][1] - 0.0), 2.0)
        # 修正路径上有采样点贴近 (100,0)
        near_cap = any(math.hypot(x - 100.0, y - 0.0) < 8.0 for x, y in f.fix_polyline)
        self.assertTrue(near_cap, msg=str(f.fix_polyline))

    def test_half_drawn_in_progress_not_fail(self):
        board, topo, target = build_fixture()
        # 只画了一小段 (0,0)->(40,0)，既没连到 goal(300,0) 也没到 C1(100,0)
        tracks = [Track(net="3V3", x1=0, y1=0, x2=40, y2=0, width=25.0)]
        rep = inspect_tracks(board, target, tracks, topo)
        self.assertNotEqual(rep.status, "fail")
        self.assertIn("in_progress", codes_of(rep))
        self.assertNotIn("bypasses_decoupling", codes_of(rep))
        info = [f for f in rep.findings if f.code == "in_progress"][0]
        self.assertEqual(info.severity, "info")

    def test_short_risk_wrong_net_track(self):
        board, topo, target = build_fixture()
        tracks = [Track(net="GND", x1=0, y1=0, x2=300, y2=0, width=25.0)]
        rep = inspect_tracks(board, target, tracks, topo)
        self.assertEqual(rep.status, "fail")
        self.assertIn("short_risk", codes_of(rep))
        sr = [f for f in rep.findings if f.code == "short_risk"][0]
        self.assertEqual(sr.severity, "error")

    def test_short_risk_near_foreign_pad_samples(self):
        board, topo, target = build_fixture()
        # 目标网 3V3 的走线斜穿 GND 电阻焊盘 (200, 120)
        tracks = [Track(net="3V3", x1=120, y1=120, x2=280, y2=120, width=20.0)]
        rep = inspect_tracks(board, target, tracks, topo)
        self.assertEqual(rep.status, "fail")
        self.assertIn("short_risk", codes_of(rep))

    def test_enters_keepout_buck_sw_error_with_avoiding_fix(self):
        kz = KeepoutZone("SW_ZONE", 120.0, -30.0, 180.0, 30.0, reason="SW 测试禁走", source="buck_sw")
        board, topo, target = build_fixture(extra_keepouts=[kz])
        tracks = [Track(net="3V3", x1=0, y1=0, x2=300, y2=0, width=25.0)]
        rep = inspect_tracks(board, target, tracks, topo)
        self.assertEqual(rep.status, "fail")
        ek = [f for f in rep.findings if f.code == "enters_keepout"]
        self.assertTrue(ek)
        self.assertTrue(any(f.severity == "error" for f in ek))
        fix = ek[0].fix_polyline
        self.assertGreaterEqual(len(fix), 2)
        # fix_polyline 绕开原始禁走矩形
        for i in range(1, len(fix)):
            x1, y1 = fix[i - 1]
            x2, y2 = fix[i]
            for s in range(21):
                t = s / 20.0
                px, py = x1 + (x2 - x1) * t, y1 + (y2 - y1) * t
                self.assertFalse(120.0 <= px <= 180.0 and -30.0 <= py <= 30.0, msg=f"fix 穿过禁走区 {(px, py)}")

    def test_enters_keepout_non_buck_source_warning(self):
        kz = KeepoutZone("XT_ZONE", 120.0, -30.0, 180.0, 30.0, reason="晶振避让", source="xtal")
        board, topo, target = build_fixture(extra_keepouts=[kz])
        tracks = [Track(net="3V3", x1=0, y1=0, x2=300, y2=0, width=25.0)]
        rep = inspect_tracks(board, target, tracks, topo)
        ek = [f for f in rep.findings if f.code == "enters_keepout"]
        self.assertTrue(ek)
        self.assertTrue(all(f.severity == "warning" for f in ek))
        self.assertEqual(rep.status, "warn")

    def test_keepout_within_30mil_of_start_exempt(self):
        # 紧贴起点的小禁走区：仅在起点 30mil 内接触则豁免
        kz = KeepoutZone("START_K", -10.0, -20.0, 15.0, 20.0, source="buck_sw")
        board, topo, target = build_fixture(extra_keepouts=[kz])
        tracks = [
            Track(net="3V3", x1=0, y1=0, x2=100, y2=0, width=25.0),
            Track(net="3V3", x1=100, y1=0, x2=300, y2=0, width=25.0),
        ]
        rep = inspect_tracks(board, target, tracks, topo)
        self.assertNotIn("enters_keepout", codes_of(rep))
        self.assertEqual(rep.status, "pass", msg=str(codes_of(rep)))

    def test_acute_angle_warning_and_right_angle_ok(self):
        board, topo, target = build_fixture()
        acute_tracks = [
            Track(net="3V3", x1=0, y1=0, x2=150, y2=0, width=25.0),
            Track(net="3V3", x1=150, y1=0, x2=138, y2=8, width=25.0),
        ]
        rep = inspect_tracks(board, target, acute_tracks, topo)
        self.assertIn("acute_angle", codes_of(rep))
        af = [f for f in rep.findings if f.code == "acute_angle"][0]
        self.assertEqual(af.severity, "warning")
        self.assertEqual(rep.status, "warn")

        ok_tracks = [
            Track(net="3V3", x1=0, y1=0, x2=100, y2=0, width=25.0),
            Track(net="3V3", x1=100, y1=0, x2=100, y2=60, width=25.0),
            Track(net="3V3", x1=100, y1=60, x2=300, y2=60, width=25.0),
            Track(net="3V3", x1=300, y1=60, x2=300, y2=0, width=25.0),
        ]
        # 注意这条路径绕过 C1 -> 会有 bypass 警告，但绝不该有 acute_angle
        rep2 = inspect_tracks(board, target, ok_tracks, topo)
        self.assertNotIn("acute_angle", codes_of(rep2))

    def test_signal_track_min_width_and_empty_tracks(self):
        board, topo, _ = build_fixture()
        sig_target = SelectedTarget(kind="ratline", net="GPIO", start=(0, -50), end=(300, -50))
        # signal 默认最小 10mil，画 10mil 好线不 thin_track
        rep = inspect_tracks(board, sig_target, [Track(net="GPIO", x1=0, y1=-50, x2=300, y2=-50, width=10.0)], topo)
        self.assertEqual(rep.status, "pass", msg=str(codes_of(rep)))
        # 画 6mil -> thin_track
        rep2 = inspect_tracks(board, sig_target, [Track(net="GPIO", x1=0, y1=-50, x2=300, y2=-50, width=6.0)], topo)
        self.assertIn("thin_track", codes_of(rep2))
        # 空输入不崩溃
        rep3 = inspect_tracks(board, sig_target, [], topo)
        self.assertEqual(rep3.checked_track_count, 0)
        self.assertEqual(rep3.status, "pass")

    def test_board_model_not_mutated(self):
        board, topo, target = build_fixture()
        before_pads = [(p.x, p.y, p.net) for p in board.pads]
        before_tracks = len(board.tracks)
        tracks = [Track(net="3V3", x1=0, y1=0, x2=0, y2=60, width=8.0)]
        inspect_tracks(board, target, tracks, topo)
        self.assertEqual([(p.x, p.y, p.net) for p in board.pads], before_pads)
        self.assertEqual(len(board.tracks), before_tracks)


if __name__ == "__main__":
    import unittest
    unittest.main()
