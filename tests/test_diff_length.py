"""差分对配对、已布铜线长度统计与差分长度失配（diff_length_mismatch）离线单测。

全部测试仅用 Python 标准库，无需嘉立创客户端、不打开任何 EDA 会话。
运行方式：
  python tests/test_diff_length.py
  或 PYTHONPATH=src python -m unittest tests.test_diff_length -v
"""
from __future__ import annotations

import copy
import json
import math
import os
import sys
import threading
import unittest
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC_DIR = os.path.join(ROOT, "src")
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

from tracecoach.eprj3.project import load_project
from tracecoach.eprj3.topology import analyze_topology
from tracecoach.eda.overlay import inspect_to_overlay_shapes
from tracecoach.guidance.coach import Coach, make_guidance_plan
from tracecoach.guidance.rules import local_strategy
from tracecoach.model import (
    BoardModel,
    ComponentInfo,
    InspectFinding,
    InspectReport,
    Pad,
    PinInfo,
    SelectedTarget,
    TopologyInfo,
    Track,
    Via,
    to_plain,
)
from tracecoach.pcb.diff_length import (
    DIFF_LENGTH_BOUNDARY_NOTE,
    analyze_net_length,
    evaluate_diff_pair,
    find_diff_pair,
)
from tracecoach.pcb.inspector import inspect_tracks
from tracecoach.pcb.roles import ROLE_LABELS, classify_net, is_usb_diff_net


def _pad(pid: str, refdes: str, num: str, net: str, x: float, y: float, w: float = 20.0, h: float = 20.0, pin_name: str = "") -> Pad:
    return Pad(
        primitive_id=pid, component_id=refdes, refdes=refdes, number=num, pin_name=pin_name,
        net=net, x=x, y=y, width=w, height=h, layer=1,
    )


def _seg(net: str, x1: float, y1: float, x2: float, y2: float, width: float = 10.0, layer: int = 1, pid: str = "") -> Track:
    return Track(primitive_id=pid, net=net, layer=layer, x1=x1, y1=y1, x2=x2, y2=y2, width=width)


def _net_tracks(board: BoardModel, net: str) -> list[Track]:
    return [t for t in board.tracks if t.net == net]


def _pair_fixture(
    p_tracks: list[Track],
    n_tracks: list[Track],
    pos_net: str = "USB_DP",
    neg_net: str = "USB_DM",
    vias: list[Via] | None = None,
    is_usb: bool = True,
    p_end: tuple[float, float] = (100.0, 0.0),
    n_end: tuple[float, float] = (100.0, 30.0),
    p_start: tuple[float, float] = (0.0, 0.0),
    n_start: tuple[float, float] = (0.0, 30.0),
):
    """构造干净的差分对测试板（焊盘与走线端点重合，避免触发无关短路告警）。"""
    pads = [
        _pad("pp_s", "J1", "A6", pos_net, p_start[0], p_start[1], pin_name="Dp1"),
        _pad("pp_e", "U1", "33", pos_net, p_end[0], p_end[1], pin_name="USB_DP"),
        _pad("pn_s", "J1", "A7", neg_net, n_start[0], n_start[1], pin_name="Dn1"),
        _pad("pn_e", "U1", "32", neg_net, n_end[0], n_end[1], pin_name="USB_DM"),
    ]
    board = BoardModel(
        name="DiffBoard",
        bbox=(-100.0, -100.0, 400.0, 200.0),
        components=[ComponentInfo(refdes="J1"), ComponentInfo(refdes="U1")],
        pads=pads,
        tracks=list(p_tracks) + list(n_tracks),
        vias=list(vias or []),
    )
    topo = TopologyInfo(
        diff_pairs=[[pos_net, neg_net]],
        usb_diff_nets=[pos_net, neg_net] if is_usb else [],
        roles_by_net={pos_net: "usb_diff" if is_usb else "signal", neg_net: "usb_diff" if is_usb else "signal"},
    )
    target = SelectedTarget(
        kind="ratline", net=pos_net, nets=[pos_net],
        start=p_start, end=p_end, start_id="pp_s", end_id="pp_e",
        start_label="J1.A6", end_label="U1.33",
    )
    return board, topo, target


def _detour_n(net: str = "USB_DM", y: float = 30.0, bump: float = 10.0, width: float = 10.0) -> list[Track]:
    """N 走线在 x=30~70 中段向上绕凸台（避开两端焊盘铜皮），总长 = 100 + 2*bump，全部 90° 拐角。"""
    yb = y + bump
    return [
        _seg(net, 0.0, y, 30.0, y, width=width),
        _seg(net, 30.0, y, 30.0, yb, width=width),
        _seg(net, 30.0, yb, 70.0, yb, width=width),
        _seg(net, 70.0, yb, 70.0, y, width=width),
        _seg(net, 70.0, y, 100.0, y, width=width),
    ]


def _finding(rep: InspectReport, code: str) -> InspectFinding | None:
    for f in rep.findings:
        if f.code == code:
            return f
    return None


class TestUsbPairingAndTopology(unittest.TestCase):
    def test_typec_dp1_dn1_dp2_dn2_no_cross_pairing(self):
        pins_j1 = [
            ("A6", "Dp1", "USB2_DP_A"), ("A7", "Dn1", "USB2_DM_A"),
            ("B6", "Dp2", "USB2_DP_B"), ("B7", "Dn2", "USB2_DM_B"),
        ]
        pins_j2 = [
            ("1", "DP1", "J2_DP1"), ("2", "DN1", "J2_DN1"),
            ("3", "DP2", "J2_DP2"), ("4", "DN2", "J2_DN2"),
        ]
        comps = [
            ComponentInfo(refdes="J1", pins=[PinInfo("J1", pn, name) for pn, name, _n in pins_j1]),
            ComponentInfo(refdes="J2", pins=[PinInfo("J2", pn, name) for pn, name, _n in pins_j2]),
        ]
        p2n = {f"J1.{pn}": net for pn, _name, net in pins_j1}
        p2n.update({f"J2.{pn}": net for pn, _name, net in pins_j2})
        nets: dict[str, list[str]] = {}
        for k, n in p2n.items():
            nets.setdefault(n, []).append(k)

        topo = analyze_topology(comps, p2n, nets)
        self.assertIn(["USB2_DP_A", "USB2_DM_A"], topo.diff_pairs)
        self.assertIn(["USB2_DP_B", "USB2_DM_B"], topo.diff_pairs)
        self.assertIn(["J2_DP1", "J2_DN1"], topo.diff_pairs)
        self.assertIn(["J2_DP2", "J2_DN2"], topo.diff_pairs)
        for bad in (["USB2_DP_A", "USB2_DM_B"], ["J2_DP1", "J2_DN2"], ["USB2_DP_A", "J2_DN1"]):
            self.assertNotIn(bad, topo.diff_pairs)
        for n in ("USB2_DP_A", "USB2_DM_A", "USB2_DP_B", "USB2_DM_B"):
            self.assertIn(n, topo.usb_diff_nets)
            self.assertTrue(is_usb_diff_net(n, topo))
            self.assertEqual(classify_net(n, topo), "usb_diff")

    def test_net_names_dp1_dn1_and_dp2_dn2_pair(self):
        nets = {
            "DP1": ["J1.A6"], "DN1": ["J1.A7"],
            "DP2": ["J1.B6"], "DN2": ["J1.B7"],
            "USB_DP2": ["J3.1"], "USB_DN2": ["J3.2"],
        }
        topo = analyze_topology([], {}, nets)
        self.assertIn(["DP1", "DN1"], topo.diff_pairs)
        self.assertIn(["DP2", "DN2"], topo.diff_pairs)
        self.assertIn(["USB_DP2", "USB_DN2"], topo.diff_pairs)
        self.assertIn("USB_DP2", topo.usb_diff_nets)
        self.assertIn("DN1", topo.usb_diff_nets)

    def test_mcu_composite_pin_names_and_group_isolation(self):
        c = ComponentInfo(refdes="U1", pins=[
            PinInfo("U1", "33", "PA12/USB1DP"), PinInfo("U1", "32", "PA11/USB1DM"),
            PinInfo("U1", "10", "USB_DP"), PinInfo("U1", "11", "USB_DM"),
        ])
        p2n = {"U1.33": "USB1_P", "U1.32": "USB1_N", "U1.10": "USB0_P", "U1.11": "USB0_N"}
        nets: dict[str, list[str]] = {}
        for k, n in p2n.items():
            nets.setdefault(n, []).append(k)
        topo = analyze_topology([c], p2n, nets)
        self.assertIn(["USB0_P", "USB0_N"], topo.diff_pairs)
        self.assertIn(["USB1_P", "USB1_N"], topo.diff_pairs)
        self.assertNotIn(["USB0_P", "USB1_N"], topo.diff_pairs)
        self.assertEqual(len(topo.diff_pairs), 2)

    def test_auto_net_only_paired_when_actually_wired(self):
        # 悬空引脚：N$ 自动网只属于 1 个引脚 -> 不配对
        j_only = ComponentInfo(refdes="J1", pins=[
            PinInfo("J1", "A6", "Dp1"), PinInfo("J1", "A7", "Dn1"),
        ])
        p2n_unwired = {"J1.A6": "N$J1.A6", "J1.A7": "N$J1.A7"}
        nets_unwired = {"N$J1.A6": ["J1.A6"], "N$J1.A7": ["J1.A7"]}
        t1 = analyze_topology([j_only], p2n_unwired, nets_unwired)
        self.assertEqual(t1.diff_pairs, [])
        self.assertEqual(t1.usb_diff_nets, [])

        # 已连线但用 N$ 自动网名（接到 U1）-> 允许配对并识别为 USB 差分
        u_pins = ComponentInfo(refdes="U1", pins=[
            PinInfo("U1", "33", "PA12/USB1DP"), PinInfo("U1", "32", "PA11/USB1DM"),
        ])
        p2n_wired = {
            "J1.A6": "N$J1.A6", "J1.A7": "N$J1.A7",
            "U1.33": "N$J1.A6", "U1.32": "N$J1.A7",
        }
        nets_wired = {
            "N$J1.A6": ["J1.A6", "U1.33"], "N$J1.A7": ["J1.A7", "U1.32"],
        }
        t2 = analyze_topology([j_only, u_pins], p2n_wired, nets_wired)
        self.assertIn(["N$J1.A6", "N$J1.A7"], t2.diff_pairs)
        self.assertTrue(is_usb_diff_net("N$J1.A6", t2))
        self.assertEqual(classify_net("N$J1.A6", t2), "usb_diff")

    def test_pads_fallback_pairing_without_topology(self):
        board = BoardModel(pads=[
            _pad("p1", "J1", "A6", "N$1", 0, 0, pin_name="Dp1"),
            _pad("p2", "U1", "33", "N$1", 100, 0, pin_name="USB_DP"),
            _pad("p3", "J1", "A7", "N$2", 0, 30, pin_name="Dn1"),
            _pad("p4", "U1", "32", "N$2", 100, 30, pin_name="USB_DM"),
        ])
        m = find_diff_pair("N$2", topology=None, board=board)
        self.assertIsNotNone(m)
        self.assertEqual((m.pos, m.neg, m.peer), ("N$1", "N$2", "N$1"))

    def test_real_fixture_unwired_typec_pins_not_mispaired(self):
        fix = os.path.join(ROOT, "examples", "fixtures", "sensor_node_good")
        pm = load_project(fix)
        # 原工程 J1 的 Dp1/Dn1/Dp2/Dn2 目前悬空（各为单引脚 N$ 网），不应误判为已连差分对
        self.assertEqual(pm.topology.diff_pairs, [])
        self.assertNotIn("N$J1.A6", pm.topology.usb_diff_nets)
        # 既有电源/I2C/CC 网络检查绝不产生差分误报
        for net in ("3V3", "I2C_SCL", "CC1"):
            t = SelectedTarget(kind="net", net=net, nets=[net], start=(0, 0), end=(100, 0))
            rep = inspect_tracks(pm.boards[0], t, [], pm.topology)
            self.assertFalse(any(f.code in ("diff_length_mismatch", "diff_length_ok") for f in rep.findings))


class TestNetLengthGraph(unittest.TestCase):
    def test_main_branch_and_island_lengths_separated(self):
        p_tracks = [
            _seg("USB_DP", 0, 0, 100, 0),
            _seg("USB_DP", 50, 0, 50, 40),      # T 型支线 40mil（应切分主干但不计入主干长度）
            _seg("USB_DP", 200, 0, 280, 0),     # 完全断开的孤岛铜皮 80mil
        ]
        n_tracks = [_seg("USB_DM", 0, 30, 100, 30)]
        board, topo, target = _pair_fixture(p_tracks, n_tracks)
        st = analyze_net_length(board, "USB_DP", target=target)
        self.assertTrue(st.connected)
        self.assertAlmostEqual(st.main_length_mil, 100.0, places=2)
        self.assertAlmostEqual(st.branch_length_mil, 40.0, places=2)
        self.assertAlmostEqual(st.disconnected_length_mil, 80.0, places=2)
        self.assertAlmostEqual(st.total_length_mil, 220.0, places=2)
        self.assertEqual(st.island_count, 1)
        self.assertAlmostEqual(st.main_length_mil + st.branch_length_mil + st.disconnected_length_mil, st.total_length_mil, places=2)

        # 支线/孤岛不虚增主干长度 -> 与 N=100mil 核对仍判等长达标（同时如实披露孤岛铜长）
        rep = inspect_tracks(board, target, p_tracks, topo)
        self.assertNotIn("diff_length_mismatch", [f.code for f in rep.findings])
        ok_f = _finding(rep, "diff_length_ok")
        self.assertIsNotNone(ok_f)
        self.assertEqual(ok_f.details["len_p_mil"], 100.0)
        self.assertEqual(ok_f.details["disconnected_length_p_mil"], 80.0)
        self.assertIn("boundary_note", ok_f.details)

    def test_layer_bridge_requires_via_or_pth(self):
        # L1 与 L2 在 (50,0) 相交但无过孔 -> 不能算连通
        p1 = [_seg("USB_DP", 0, 0, 50, 0, layer=1), _seg("USB_DP", 50, 0, 100, 0, layer=2)]
        b0 = BoardModel(
            pads=[
                Pad(primitive_id="ps", net="USB_DP", x=0, y=0, width=20, height=20, layer=1),
                Pad(primitive_id="pe", net="USB_DP", x=100, y=0, width=20, height=20, layer=2),
                Pad(primitive_id="ns", net="USB_DM", x=0, y=30, width=20, height=20, layer=1),
                Pad(primitive_id="ne", net="USB_DM", x=100, y=30, width=20, height=20, layer=1),
            ],
            tracks=p1 + [_seg("USB_DM", 0, 30, 100, 30, layer=1)],
        )
        target = SelectedTarget(kind="ratline", net="USB_DP", start=(0.0, 0.0), end=(100.0, 0.0))
        st = analyze_net_length(b0, "USB_DP", target=target)
        self.assertFalse(st.connected)
        self.assertEqual(st.main_length_mil, 0.0)

        # 加上 (50,0) 过孔 -> 跨层桥接成功，分层长度分别 50mil，过孔数 1
        b0.vias.append(Via(primitive_id="v1", net="USB_DP", x=50, y=0, diameter=24, hole_diameter=12))
        st2 = analyze_net_length(b0, "USB_DP", target=target)
        self.assertTrue(st2.connected)
        self.assertAlmostEqual(st2.main_length_mil, 100.0, places=2)
        self.assertEqual(st2.via_count, 1)
        self.assertEqual(st2.main_via_count, 1)
        self.assertEqual(st2.layer_lengths_mil, {"1": 50.0, "2": 50.0})

    def test_multilayer_vias_pair_length_and_counts(self):
        # P: L1 30 + L2 20 + L1 50 = 100mil，2 颗过孔；N: L1 直连 100mil，0 过孔
        p = [
            _seg("USB_DP", 0, 0, 30, 0, layer=1),
            _seg("USB_DP", 30, 0, 30, 20, layer=2),
            _seg("USB_DP", 30, 20, 80, 20, layer=1),
        ]
        n = [_seg("USB_DM", 0, 50, 100, 50, layer=1)]
        vias = [
            Via(primitive_id="v1", net="USB_DP", x=30, y=0, diameter=24, hole_diameter=12),
            Via(primitive_id="v2", net="USB_DP", x=30, y=20, diameter=24, hole_diameter=12),
        ]
        board, topo, _t = _pair_fixture(p, n, vias=vias, p_end=(80, 20), n_end=(100, 50), n_start=(0, 50))
        rep = inspect_tracks(board, _t, p, topo)
        ok_f = _finding(rep, "diff_length_ok")
        self.assertIsNotNone(ok_f, msg=str(to_plain(rep)))
        d = ok_f.details
        self.assertEqual(d["len_p_mil"], 100.0)
        self.assertEqual(d["len_n_mil"], 100.0)
        self.assertEqual(d["via_count_p"], 2)
        self.assertEqual(d["via_count_n"], 0)
        self.assertEqual(d["main_via_count_p"], 2)
        self.assertEqual(d["layer_lengths_p_mil"], {"1": 80.0, "2": 20.0})
        self.assertTrue(d["connected_p"] and d["connected_n"])

    def test_incremental_drawn_tracks_merge_without_double_count(self):
        p_existing = [_seg("USB_DP", 0, 0, 60, 0)]
        n_tracks = [_seg("USB_DM", 0, 30, 100, 30)]
        board, _topo, target = _pair_fixture(p_existing, n_tracks)
        p_delta = [_seg("USB_DP", 60, 0, 100, 0)]  # 用户刚画的后半段 40mil
        st = analyze_net_length(board, "USB_DP", drawn_tracks=p_delta, target=target)
        self.assertTrue(st.connected)
        self.assertAlmostEqual(st.main_length_mil, 100.0, places=2)
        self.assertEqual(st.segment_count, 2)

        # 若 drawn_tracks 传的是包含已有段的全量同网线，去重后结果一致
        st_all = analyze_net_length(board, "USB_DP", drawn_tracks=p_existing + p_delta, target=target)
        self.assertAlmostEqual(st_all.main_length_mil, st.main_length_mil, places=2)
        self.assertEqual(st_all.segment_count, st.segment_count)

    def test_dict_track_format_supported(self):
        board, _topo, target = _pair_fixture([], [])
        dict_segs = [
            {"startX": 0, "startY": 0, "endX": 40, "endY": 0, "width": 10, "net": "USB_DP", "layer": 1},
            {"x1": 40, "y1": 0, "x2": 100, "y2": 0, "width": 10, "net": "USB_DP", "layer": 1},
        ]
        board.tracks = list(dict_segs) + [_seg("USB_DM", 0, 30, 100, 30)]
        st = analyze_net_length(board, "USB_DP", drawn_tracks=dict_segs, target=target)
        self.assertTrue(st.connected)
        self.assertAlmostEqual(st.main_length_mil, 100.0, places=2)

    def test_no_target_span_fallbacks(self):
        # 无 target 时：有 >=2 焊盘取最远焊盘对
        p = [_seg("USB_DP", 0, 0, 80, 0), _seg("USB_DP", 80, 0, 140, 0)]
        board, _topo, _t = _pair_fixture(p, [])
        st = analyze_net_length(board, "USB_DP", target=None)
        self.assertEqual(st.start, (0.0, 0.0))
        self.assertEqual(st.end, (100.0, 0.0))
        # 焊盘在 (0,0) 与 (100,0)，铜线连到 140 且焊盘间已连通 -> 焊盘间主干 100mil，超出到 140 的部分为支线 40mil
        self.assertTrue(st.connected)
        self.assertAlmostEqual(st.main_length_mil, 100.0, places=2)
        self.assertAlmostEqual(st.branch_length_mil, 40.0, places=2)

        # 单焊盘网络（只 1 个焊盘）：退到铜线最远两端，连通且等于全链长
        board1 = BoardModel(
            pads=[_pad("only1", "J1", "A6", "NET1", 0, 0)],
            tracks=[_seg("NET1", 0, 0, 30, 0), _seg("NET1", 30, 0, 30, 50)],
        )
        st1 = analyze_net_length(board1, "NET1", target=None)
        self.assertTrue(st1.connected)
        self.assertAlmostEqual(st1.main_length_mil, 80.0, places=2)

    def test_generic_pair_skew_uses_own_tolerance_and_label(self):
        p = [_seg("RS485_P", 0, 0, 100, 0)]
        n = _detour_n(net="RS485_N", y=30.0, bump=10.0)  # skew = 20mil
        board, topo, target = _pair_fixture(
            p, n, pos_net="RS485_P", neg_net="RS485_N", is_usb=False,
        )
        # 通用差分对同样做长度核对，但容差可独立放大；文案不硬写「USB 差分对」
        rep_loose = inspect_tracks(board, target, p, topo, diff_skew_tol_mil=25.0)
        self.assertIn("diff_length_ok", [f.code for f in rep_loose.findings])
        rep_tight = inspect_tracks(board, target, p, topo, diff_skew_tol_mil=10.0)
        self.assertEqual(rep_tight.status, "fail")
        f = _finding(rep_tight, "diff_length_mismatch")
        self.assertIn("20.0", f.message)
        self.assertNotIn("USB 差分对", f.message)



class TestDiffInspectorFindings(unittest.TestCase):
    def test_equal_length_usb_zero_false_positive(self):
        p = [_seg("USB_DP", 0, 0, 100, 0)]
        n = [_seg("USB_DM", 0, 30, 100, 30)]
        board, topo, target = _pair_fixture(p, n)
        rep = inspect_tracks(board, target, p, topo)
        self.assertEqual(rep.status, "pass", msg=str(to_plain(rep)))
        codes = [f.code for f in rep.findings]
        self.assertIn("diff_length_ok", codes)
        self.assertIn("width_ok", codes)
        self.assertNotIn("diff_length_mismatch", codes)
        self.assertNotIn("in_progress", codes)
        f = _finding(rep, "diff_length_ok")
        self.assertEqual(f.severity, "ok")
        for key in ("len_p_mil", "len_n_mil", "skew_mil", "via_count_p", "via_count_n", "connected_p", "connected_n", "diff_skew_tol_mil"):
            self.assertIn(key, f.details)
        self.assertIn("几何总长估算", f.details["boundary_note"])
        self.assertIn("差分等长达标", rep.summary)
        # to_plain / JSON 可序列化（前端 HTTP 直接消费）
        json.dumps(to_plain(rep), ensure_ascii=False, allow_nan=False)

    def test_skew_20mil_reports_mismatch_exact_numbers(self):
        p = [_seg("USB_DP", 0, 0, 100, 0)]
        n = _detour_n(bump=10.0)  # 100 + 20 = 120mil
        board, topo, target = _pair_fixture(p, n)
        rep = inspect_tracks(board, target, p, topo)
        self.assertEqual(rep.status, "fail")
        f = _finding(rep, "diff_length_mismatch")
        self.assertIsNotNone(f)
        self.assertEqual(f.severity, "error")
        self.assertEqual(f.details["len_p_mil"], 100.0)
        self.assertEqual(f.details["len_n_mil"], 120.0)
        self.assertEqual(f.details["skew_mil"], 20.0)
        self.assertEqual(f.details["signed_skew_mil"], -20.0)
        self.assertEqual(f.details["diff_skew_tol_mil"], 5.0)
        self.assertIn("20.0", f.measured)
        self.assertIn("100.0", f.message)
        self.assertIn("120.0", f.message)

        # 选中负端 N 网络时，len_p 仍固定对应正端 P 网络，数值不颠倒
        n_target = SelectedTarget(kind="net", net="USB_DM", nets=["USB_DM"], start=(0, 30), end=(100, 30))
        rep_n = inspect_tracks(board, n_target, n, topo)
        f_n = _finding(rep_n, "diff_length_mismatch")
        self.assertIsNotNone(f_n)
        self.assertEqual(f_n.details["len_p_mil"], 100.0)
        self.assertEqual(f_n.details["len_n_mil"], 120.0)
        self.assertEqual(f_n.details["skew_mil"], 20.0)

    def test_tolerance_override_kw_and_params(self):
        p = [_seg("USB_DP", 0, 0, 100, 0)]
        n = _detour_n(bump=4.0)  # N = 108mil，skew = 8mil
        board, topo, target = _pair_fixture(p, n)
        self.assertIn("diff_length_mismatch", [f.code for f in inspect_tracks(board, target, p, topo).findings])
        self.assertEqual(inspect_tracks(board, target, p, topo, diff_skew_tol_mil=10.0).status, "pass")
        self.assertEqual(inspect_tracks(board, target, p, topo, params={"diff_skew_tol_mil": 8.5}).status, "pass")
        # 非法容差回退默认 5mil
        rep_def = inspect_tracks(board, target, p, topo, diff_skew_tol_mil=-3)
        self.assertEqual(_finding(rep_def, "diff_length_mismatch").details["diff_skew_tol_mil"], 5.0)

    def test_peer_unrouted_and_partial_do_not_false_mismatch(self):
        p = [_seg("USB_DP", 0, 0, 100, 0)]
        # 1) 伴生网络完全未布线：in_progress 提示 + status 不因差分 fail
        board1, topo1, target1 = _pair_fixture(p, [])
        rep1 = inspect_tracks(board1, target1, p, topo1)
        self.assertEqual(rep1.status, "pass", msg=str(to_plain(rep1)))
        self.assertIsNone(_finding(rep1, "diff_length_mismatch"))
        inf1 = _finding(rep1, "in_progress")
        self.assertIsNotNone(inf1)
        self.assertEqual(inf1.details["reason"], "peer_unrouted")
        self.assertIn("尚未布线", inf1.message)
        self.assertIn("USB_DM", inf1.message)

        # 2) 伴生网络画了一半未连通：in_progress 而非按当前 40mil 误报 60mil 失配
        board2, topo2, target2 = _pair_fixture(p, [_seg("USB_DM", 0, 30, 40, 30)])
        rep2 = inspect_tracks(board2, target2, p, topo2)
        self.assertIsNone(_finding(rep2, "diff_length_mismatch"))
        inf2 = _finding(rep2, "in_progress")
        self.assertIsNotNone(inf2)
        self.assertEqual(inf2.details["reason"], "peer_incomplete")
        self.assertEqual(rep2.status, "pass")

        # 3) 目标侧增量手画未连通：in_progress 且不与通用进度提示重复
        board3, topo3, target3 = _pair_fixture([], [_seg("USB_DM", 0, 30, 100, 30)])
        partial_p = [_seg("USB_DP", 0, 0, 35, 0)]
        rep3 = inspect_tracks(board3, target3, partial_p, topo3)
        self.assertIsNone(_finding(rep3, "diff_length_mismatch"))
        infs3 = [f for f in rep3.findings if f.code == "in_progress"]
        self.assertEqual(len(infs3), 1)
        self.assertEqual(infs3[0].details.get("reason"), "self_incomplete")

    def test_thin_track_coexists_with_diff_length_ok(self):
        p = [_seg("USB_DP", 0, 0, 100, 0, width=6.0)]
        n = [_seg("USB_DM", 0, 30, 100, 30, width=6.0)]
        board, topo, target = _pair_fixture(p, n)
        rep = inspect_tracks(board, target, p, topo)
        self.assertEqual(rep.status, "fail")
        codes = [f.code for f in rep.findings]
        self.assertIn("thin_track", codes)
        self.assertIn("diff_length_ok", codes)

    def test_inputs_not_mutated(self):
        p = [_seg("USB_DP", 0, 0, 100, 0)]
        n = _detour_n(bump=12.0)
        board, topo, target = _pair_fixture(p, n)
        before_b = to_plain(board)
        before_t = to_plain(topo)
        before_d = to_plain(p)
        inspect_tracks(board, target, p, topo)
        evaluate_diff_pair(board, "USB_DP", topo, drawn_tracks=p, target=target)
        make_guidance_plan(board, target, topo, params={"force_local": True})
        self.assertEqual(to_plain(board), before_b)
        self.assertEqual(to_plain(topo), before_t)
        self.assertEqual(to_plain(p), before_d)


class TestRolesRulesCoachAndOverlay(unittest.TestCase):
    def test_generic_non_usb_diff_pair_rules_not_usb_10_8(self):
        pos_net, neg_net = "RS485_P", "RS485_N"
        p = [_seg(pos_net, 0, 0, 100, 0)]
        n = [_seg(neg_net, 0, 30, 100, 30)]
        board, topo, target = _pair_fixture(p, n, pos_net=pos_net, neg_net=neg_net, is_usb=False)
        self.assertFalse(is_usb_diff_net(pos_net, topo))
        self.assertEqual(classify_net(pos_net, topo), "signal")  # 保持 classify_net 既有契约
        self.assertEqual(len(ROLE_LABELS), 9)

        spec = local_strategy(board, target, topo, role="usb_diff")
        joined = " ".join(spec.explain_points) + spec.summary
        self.assertIn("通用差分", joined)
        self.assertIn("阻抗", joined)
        self.assertNotIn("USB 差分对：10mil 线宽 / 8mil 间距", spec.summary)

        plan = make_guidance_plan(board, target, topo, params={"force_local": True})
        self.assertEqual(plan.role_label, "通用差分对")
        self.assertTrue(plan.secondary_paths)
        self.assertIn("非 USB", plan.explanation)
        # 等长板不应在 cautions 报长度失配
        self.assertFalse(any("长度失配" in c for c in plan.cautions))

    def test_coach_cautions_only_when_skew_exceeds_tolerance(self):
        # 等长：cautions 无差分告警，但 explanation/params 有核对结论
        p_eq = [_seg("USB_DP", 0, 0, 100, 0)]
        n_eq = [_seg("USB_DM", 0, 30, 100, 30)]
        board_eq, topo_eq, target_eq = _pair_fixture(p_eq, n_eq)
        plan_ok = make_guidance_plan(board_eq, target_eq, topo_eq, params={"force_local": True})
        self.assertEqual(plan_ok.role, "usb_diff")
        self.assertFalse(any("失配" in c or "skew" in c.lower() for c in plan_ok.cautions))
        self.assertIn("【差分长度核对】", plan_ok.explanation)
        self.assertIn("几何总长估算", plan_ok.explanation)
        self.assertEqual(plan_ok.params["diff_length"]["skew_mil"], 0.0)
        self.assertIn("已达标", plan_ok.checks[2])

        # 超差 20mil：cautions 追加长度失配提醒，数值准确
        board_bad, topo_bad, target_bad = _pair_fixture(p_eq, _detour_n(bump=10.0))
        plan_bad = Coach().make_plan(board_bad, target_bad, topo_bad, params={"force_local": True})
        diff_cautions = [c for c in plan_bad.cautions if "长度失配" in c]
        self.assertEqual(len(diff_cautions), 1, msg=str(plan_bad.cautions))
        self.assertIn("100.0", diff_cautions[0])
        self.assertIn("120.0", diff_cautions[0])
        self.assertIn("20.0", diff_cautions[0])
        self.assertIn("超标需补偿", plan_bad.checks[2])

        # 伴生未布（手画初期）：explanation 如实说明，cautions 不报超差失配
        board_peer, topo_peer, target_peer = _pair_fixture(p_eq, [])
        plan_peer = make_guidance_plan(board_peer, target_peer, topo_peer, params={"force_local": True})
        self.assertFalse(any("长度失配" in c for c in plan_peer.cautions))
        self.assertIn("尚未布线", plan_peer.explanation)

    def test_llm_cannot_erase_skew_caution(self):
        p_eq = [_seg("USB_DP", 0, 0, 100, 0)]
        board, topo, target = _pair_fixture(p_eq, _detour_n(bump=15.0))

        class BadLLM:
            provider_name = "bad-llm"

            def propose(self, ctx):
                return {"summary": "模型说不用管等长", "warnings": [], "explain_points": ["随便连"]}

        plan = Coach(llm_planner=BadLLM()).make_plan(board, target, topo)
        self.assertEqual(plan.source, "llm:bad-llm")
        self.assertTrue(any("长度失配" in c and "30.0" in c for c in plan.cautions), msg=str(plan.cautions))

    def test_overlay_shapes_layer3_labels_and_non_overlap(self):
        p = [_seg("USB_DP", 0, 0, 100, 0)]
        # bump = 9.25 -> N = 118.5, P = 100 -> 构造 P 120 / N 101.5 组合验证精确文本
        f = InspectFinding(
            code="diff_length_mismatch", severity="error", message="失配",
            position=(100.0, 0.0), measured="Skew 18.5mil > 5mil", expected="<=5mil",
            details={
                "len_p_mil": 120.0, "len_n_mil": 101.5, "skew_mil": 18.5, "diff_skew_tol_mil": 5.0,
                "p_main_path": [[0, 0], [50, 0], [120, 0]],
                "n_main_path": [[0, 30], [101.5, 30]],
            },
        )
        rep = InspectReport(target_net="USB_DP", status="fail", findings=[f])
        shapes = inspect_to_overlay_shapes(rep, overlay_layer=3)
        self.assertTrue(shapes["polylines"])
        self.assertTrue(all(pl["layer"] == 3 for pl in shapes["polylines"]))
        self.assertTrue(all(s["layer"] == 3 for s in shapes["strings"]))
        texts = [s["text"] for s in shapes["strings"]]
        self.assertIn("Skew 18.5mil > 5mil", texts)
        self.assertIn("P 120.0 / N 101.5mil", texts)
        json.dumps(shapes, allow_nan=False)

        # 标签包围盒互不重叠（与 overlay._finalize 估算口径一致）
        boxes = []
        for s in shapes["strings"]:
            fs = s["fontSize"]
            w = sum(fs if ord(ch) > 127 else fs * 0.56 for ch in s["text"]) + 14.0
            h = fs * 1.35 + 12.0
            boxes.append((s["x"], s["y"], s["x"] + w, s["y"] + h))
        for i in range(len(boxes)):
            for j in range(i + 1, len(boxes)):
                a, b = boxes[i], boxes[j]
                overlap = (a[0] < b[2] and a[2] > b[0] and a[1] < b[3] and a[3] > b[1])
                self.assertFalse(overlap, f"差分标签重叠: {a} vs {b}")

        # ok 情况叠加
        f_ok = InspectFinding(
            code="diff_length_ok", severity="ok", message="ok", position=(50, 0),
            details={"skew_mil": 1.2, "p_main_path": [[0, 0], [50, 0]], "n_main_path": [[0, 30], [50, 30]]},
        )
        s_ok = inspect_to_overlay_shapes(InspectReport(findings=[f_ok]))
        self.assertTrue(any("Diff OK" in t for t in [x["text"] for x in s_ok["strings"]]))

    def test_coachapp_offline_end_to_end_and_http_json(self):
        from tracecoach.ui.server import CoachApp, create_http_server

        fix = os.path.join(ROOT, "examples", "fixtures", "sensor_node_good")
        app = CoachApp(fix, offline_only=True)
        app.start_session()
        try:
            pos_net, neg_net = "USB_TP", "USB_TM"
            app.topology.diff_pairs = [list(p) for p in app.topology.diff_pairs] + [[pos_net, neg_net]]
            app.topology.usb_diff_nets = list(app.topology.usb_diff_nets or []) + [pos_net, neg_net]
            app.topology.roles_by_net[pos_net] = "usb_diff"
            app.topology.roles_by_net[neg_net] = "usb_diff"

            p_tr = [_seg(pos_net, 600.0, -100.0, 700.0, -100.0, width=10.0, pid="vtp1")]
            n_tr = [
                _seg(neg_net, 600.0, -70.0, 600.0, -60.0, width=10.0, pid="vtn1"),
                _seg(neg_net, 600.0, -60.0, 700.0, -60.0, width=10.0, pid="vtn2"),
                _seg(neg_net, 700.0, -60.0, 700.0, -70.0, width=10.0, pid="vtn3"),
            ]
            app._virtual_tracks = list(app._virtual_tracks) + p_tr + n_tr
            st_sel = app.select_target(kind="net", net=pos_net, start=[600.0, -100.0], end=[700.0, -100.0])
            self.assertEqual(st_sel["plan"]["role"], "usb_diff")
            self.assertIn("【差分长度核对】", st_sel["explanation"])
            # 检查当前走线（非模拟画错，走 board.tracks 分支）
            st_insp = app.inspect_current()
            self.assertEqual(st_insp["status"], "fail")
            self.assertEqual(st_insp["target_net"], pos_net)
            json.dumps(st_insp, ensure_ascii=False, allow_nan=False)
            mism = [x for x in st_insp["findings"] if x["code"] == "diff_length_mismatch"]
            self.assertEqual(len(mism), 1, msg=str(st_insp["findings"]))
            self.assertEqual(mism[0]["details"]["skew_mil"], 20.0)
            self.assertEqual(mism[0]["details"]["boundary_note"], DIFF_LENGTH_BOUNDARY_NOTE)
            svg = app.snapshot_svg()
            self.assertIn("Skew 20.0mil", svg)
            self.assertIn(DIFF_LENGTH_BOUNDARY_NOTE, st_insp["plan"]["explanation"])

            # HTTP 端到端：/api/state 与 /api/inspect extra_tracks 序列化不丢 details
            srv = create_http_server(app, host="127.0.0.1", port=0)
            port = srv.server_address[1]
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/state", timeout=10) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(data["ok"])
                self.assertIn("diff_pairs", data["topology_brief"])

                req_body = json.dumps({
                    "extra_tracks": [
                        {"net": pos_net, "x1": 600, "y1": -100, "x2": 700, "y2": -100, "width": 10, "layer": 1},
                    ]
                }).encode("utf-8")
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/inspect", data=req_body,
                    headers={"Content-Type": "application/json"}, method="POST",
                )
                with urllib.request.urlopen(req, timeout=10) as resp:
                    http_st = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(http_st["ok"])
                self.assertTrue(any(x["code"] == "diff_length_mismatch" for x in http_st["findings"]))
            finally:
                srv.shutdown()
                srv.server_close()

            # guide 后 cautions 含长度失配提醒
            st_g = app.guide()
            self.assertTrue(any("长度失配" in c for c in st_g["plan"]["cautions"]))
        finally:
            app.close()

    def test_peer_net_manual_override_on_non_diff_nets(self):
        p = [_seg("I2C_SCL", 0, 0, 100, 0)]
        n = _detour_n(net="I2C_SDA", y=30.0, bump=10.0)  # N=120, skew=20
        board, topo, target = _pair_fixture(p, n, pos_net="I2C_SCL", neg_net="I2C_SDA", is_usb=False)
        topo.diff_pairs = []
        topo.roles_by_net = {"I2C_SCL": "i2c", "I2C_SDA": "i2c"}

        # 未指定 peer_net 且不在 diff_pairs 中 -> 不做差分核对（既有行为不变）
        rep_auto = inspect_tracks(board, target, p, topo)
        self.assertIsNone(_finding(rep_auto, "diff_length_mismatch"))

        # 显式指定 peer_net -> 按 P=self、N=peer 核对主干长度差
        rep_p = inspect_tracks(board, target, p, topo, peer_net="I2C_SDA")
        f = _finding(rep_p, "diff_length_mismatch")
        self.assertIsNotNone(f)
        self.assertEqual(f.details["len_p_mil"], 100.0)
        self.assertEqual(f.details["len_n_mil"], 120.0)
        self.assertEqual(f.details["skew_mil"], 20.0)

        # 容差调大到 25mil 后达标
        rep_tol = inspect_tracks(board, target, p, topo, peer_net="I2C_SDA", diff_skew_tol_mil=25.0)
        self.assertIsNotNone(_finding(rep_tol, "diff_length_ok"))

    def test_coachapp_peer_net_http_and_validation(self):
        import urllib.error
        from tracecoach.ui.server import CoachApp, create_http_server

        fix = os.path.join(ROOT, "examples", "fixtures", "sensor_node_good")
        app = CoachApp(fix, offline_only=True)
        app.start_session()
        try:
            app.select_target(net="I2C_SCL")
            # 在离线验证过的干净位置 (700,-750) 注入 I2C_SCL=460 / I2C_SDA=500 铜线
            cx, cy = 700.0, -750.0
            p_poly = [(cx, cy), (cx + 300, cy), (cx + 300, cy - 160)]
            y0 = cy - 40
            n_poly = [(cx, y0), (cx + 120, y0), (cx + 120, y0 + 20), (cx + 180, y0 + 20),
                      (cx + 180, y0), (cx + 300, y0), (cx + 300, y0 - 160)]
            p_tr = [_seg("I2C_SCL", p_poly[i][0], p_poly[i][1], p_poly[i + 1][0], p_poly[i + 1][1], 10.0) for i in range(len(p_poly) - 1)]
            n_tr = [_seg("I2C_SDA", n_poly[i][0], n_poly[i][1], n_poly[i + 1][0], n_poly[i + 1][1], 10.0) for i in range(len(n_poly) - 1)]
            peer_name = "I2C_SDA_CMP_TEST"
            for i, t in enumerate(n_tr):
                t.net = peer_name
                t.primitive_id = f"vtn-{i}"
            app._virtual_tracks = list(app._virtual_tracks) + p_tr + n_tr
            app.select_target(kind="net", net="I2C_SCL", start=[cx, cy], end=[cx + 300, cy - 160])

            st1 = app.inspect_current(peer_net=peer_name)
            self.assertTrue(any(x["code"] == "diff_length_mismatch" and x["details"]["skew_mil"] == 40.0 for x in st1["findings"]), msg=str(st1["findings"]))
            st2 = app.inspect_current(peer_net=peer_name, diff_skew_tol_mil=50.0)
            self.assertTrue(any(x["code"] == "diff_length_ok" for x in st2["findings"]))

            with self.assertRaises(ValueError):
                app.inspect_current(peer_net="I2C_SCL")
            with self.assertRaises(ValueError):
                app.inspect_current(peer_net=123)
            with self.assertRaises(ValueError):
                app.inspect_current(peer_net=peer_name, diff_skew_tol_mil=-5)

            srv = create_http_server(app, host="127.0.0.1", port=0)
            port = srv.server_address[1]
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            try:
                def post(payload):
                    req = urllib.request.Request(
                        f"http://127.0.0.1:{port}/api/inspect",
                        data=json.dumps(payload).encode("utf-8"),
                        headers={"Content-Type": "application/json"}, method="POST",
                    )
                    try:
                        with urllib.request.urlopen(req, timeout=10) as r:
                            return r.status, json.loads(r.read().decode("utf-8"))
                    except urllib.error.HTTPError as e:
                        return e.code, json.loads(e.read().decode("utf-8"))

                code_ok, body_ok = post({"peer_net": peer_name, "diff_skew_tol_mil": 50})
                self.assertEqual(code_ok, 200)
                self.assertTrue(any(x["code"] == "diff_length_ok" for x in body_ok["findings"]))

                code_same, body_same = post({"peer_net": "I2C_SCL"})
                self.assertEqual(code_same, 400)
                self.assertFalse(body_same["ok"])
            finally:
                srv.shutdown()
                srv.server_close()
        finally:
            app.close()


class TestAdversarialRegression(unittest.TestCase):
    """针对独立对抗审查复现并确认的边界缺陷编写的回归测试（每条对应一类真实复现根因）。"""

    def test_r01_sub_tol_short_segments_not_dropped(self):
        # 十条 2mil 短线串联（每条 < 默认 3mil 容差；无焊盘纯铜线）：主干必须是 20mil 而不是 0 或丢段
        p = [_seg("USB_DP", i * 2.0, 0, (i + 1) * 2.0, 0) for i in range(10)]
        n = [_seg("USB_DM", 0, 30, 20, 30)]
        board = BoardModel(tracks=p + n, pads=[])
        topo = TopologyInfo(diff_pairs=[["USB_DP", "USB_DM"]], usb_diff_nets=["USB_DP", "USB_DM"])
        target = SelectedTarget(kind="ratline", net="USB_DP", start=(0, 0), end=(20, 0))
        st = analyze_net_length(board, "USB_DP", target=target)
        self.assertTrue(st.connected)
        self.assertAlmostEqual(st.main_length_mil, 20.0, places=2)
        path_len = sum(math.hypot(st.main_path[i][0] - st.main_path[i - 1][0], st.main_path[i][1] - st.main_path[i - 1][1]) for i in range(1, len(st.main_path)))
        self.assertAlmostEqual(path_len, st.main_length_mil, places=1)
        rep = inspect_tracks(board, target, p, topo)
        self.assertIn("diff_length_ok", [f.code for f in rep.findings])

        # 50 + 2 + 50 短折角路线：主干必须是 102mil，不能把 2mil 段当支线丢掉
        jog = [_seg("USB_DP", 0, 0, 50, 0), _seg("USB_DP", 50, 0, 50, 2), _seg("USB_DP", 50, 2, 100, 2)]
        board2 = BoardModel(tracks=jog, pads=[])
        t2 = SelectedTarget(kind="net", net="USB_DP", start=(0, 0), end=(100, 2))
        st2 = analyze_net_length(board2, "USB_DP", target=t2)
        self.assertTrue(st2.connected)
        self.assertAlmostEqual(st2.main_length_mil, 102.0, places=2)
        self.assertAlmostEqual(st2.branch_length_mil, 0.0, places=2)

    def test_r02_smd_pad_anchor_never_bridges_other_layer(self):
        # SMD L1 焊盘 (0,0)/(100,0)，L1 仅画了 (0,0)-(20,0)，L2 悬空线 (5,5)-(95,5) 无过孔：不能借 SMD 焊盘算 L2 长度
        board = BoardModel(
            pads=[
                _pad("ps", "J1", "A6", "USB_DP", 0, 0),
                _pad("pe", "U1", "33", "USB_DP", 100, 0),
                _pad("ns", "J1", "A7", "USB_DM", 0, 60),
                _pad("ne", "U1", "32", "USB_DM", 90, 60),
            ],
            tracks=[
                _seg("USB_DP", 0, 0, 20, 0, layer=1),
                _seg("USB_DP", 5, 5, 95, 5, layer=2),
                _seg("USB_DM", 0, 60, 90, 60, layer=1),
            ],
        )
        topo = TopologyInfo(diff_pairs=[["USB_DP", "USB_DM"]], usb_diff_nets=["USB_DP", "USB_DM"])
        target = SelectedTarget(kind="ratline", net="USB_DP", start=(0, 0), end=(100, 0))
        st = analyze_net_length(board, "USB_DP", target=target)
        self.assertFalse(st.connected, msg=f"L2 悬空线被 SMD 焊盘错误桥接: {st.to_dict()}")
        self.assertEqual(st.main_length_mil, 0.0)
        rep = inspect_tracks(board, target, _net_tracks(board, "USB_DP"), topo)
        self.assertNotIn("diff_length_ok", [f.code for f in rep.findings])

    def test_r03_netless_drawn_tracks_never_become_peer_copper(self):
        # 1) 无 net 的 extra_tracks dict 只能算目标网络 self，绝不能同时变成伴生 USB_DM 的铜线
        board = BoardModel(
            pads=[_pad("ps", "J1", "A6", "USB_DP", 0, 0), _pad("pe", "U1", "33", "USB_DP", 100, 0)],
            tracks=[],
        )
        topo = TopologyInfo(diff_pairs=[["USB_DP", "USB_DM"]], usb_diff_nets=["USB_DP", "USB_DM"])
        target = SelectedTarget(kind="ratline", net="USB_DP", start=(0, 0), end=(100, 0))
        untagged = [{"x1": 0, "y1": 0, "x2": 100, "y2": 0, "width": 10, "layer": 1}]
        rep = inspect_tracks(board, target, untagged, topo, peer_net="USB_DM")
        self.assertNotIn("diff_length_ok", [f.code for f in rep.findings])
        infs = [f for f in rep.findings if f.code == "in_progress"]
        self.assertTrue(infs)
        self.assertFalse(infs[0].details["has_copper_peer"])
        self.assertEqual(infs[0].details["reason"], "peer_unrouted")

        # 2) 无 net 的 L2 线段穿过 N 的 L1 断口也不应桥接伴生 N
        board2 = BoardModel(
            tracks=[
                _seg("USB_DP", 0, 0, 100, 0),
                _seg("USB_DM", 0, 30, 30, 30, layer=1),
                _seg("USB_DM", 70, 30, 100, 30, layer=1),
            ],
            pads=[],
        )
        drawn_l2 = [{"x1": 0, "y1": 30, "x2": 100, "y2": 30, "width": 10, "layer": 2}]
        t2 = SelectedTarget(kind="net", net="USB_DP", start=(0, 0), end=(100, 0))
        rep2 = inspect_tracks(board2, t2, drawn_l2, topo, peer_net="USB_DM")
        for f in rep2.findings:
            if isinstance(f.details, dict) and f.details:
                self.assertFalse(f.details["connected_n"], msg=str(f.details))

        # 3) 正向对照：显式标 peer 网名的 drawn_tracks 确实能计入伴生（且不误报 short_risk）
        rep3 = inspect_tracks(board2, t2, [_seg("USB_DM", 30, 30, 70, 30, layer=1)], topo, peer_net="USB_DM")
        self.assertIn("diff_length_ok", [f.code for f in rep3.findings], msg=str(to_plain(rep3)))
        self.assertEqual(rep3.status, "pass", msg=str(to_plain(rep3)))

    def test_r04_track_kind_target_uses_canonical_span_for_both_sides(self):
        # 真实选中中间一段 track 的返回形状：两侧等长 500mil 整网时绝不能只拿本侧 60mil 子段去比
        p = [_seg("USB_DP", 0, 0, 200, 0), _seg("USB_DP", 200, 0, 260, 0), _seg("USB_DP", 260, 0, 500, 0)]
        n = [_seg("USB_DM", 0, 40, 500, 40)]
        board, topo, _t = _pair_fixture(p, n, p_end=(500, 0), n_end=(500, 40))
        from tracecoach.eda.session import target_from_selection_dict
        t_sel = target_from_selection_dict({
            "kind": "track", "net": "USB_DP", "nets": ["USB_DP"], "primitive_ids": ["t_mid"],
            "start": [200.0, 0.0], "end": [260.0, 0.0],
        })
        rep = inspect_tracks(board, t_sel, p, topo)
        self.assertNotIn("diff_length_mismatch", [f.code for f in rep.findings], msg=str(to_plain(rep)))
        f = _finding(rep, "diff_length_ok")
        self.assertIsNotNone(f)
        self.assertEqual(f.details["len_p_mil"], 500.0)
        self.assertEqual(f.details["len_n_mil"], 500.0)
        plan = make_guidance_plan(board, t_sel, topo, params={"force_local": True})
        self.assertFalse(any("长度失配" in c for c in plan.cautions))

        # 非共线转角 150mil 等长对，选中中段也不误报
        pc = [_seg("USB_DP", 0, 0, 50, 0), _seg("USB_DP", 50, 0, 50, 50), _seg("USB_DP", 50, 50, 100, 50)]
        nc = [_seg("USB_DM", 0, 30, 50, 30), _seg("USB_DM", 50, 30, 50, 80), _seg("USB_DM", 50, 80, 100, 80)]
        b_c, topo_c, _ = _pair_fixture(pc, nc, p_end=(100, 50), n_end=(100, 80))
        t_mid = SelectedTarget(kind="track", net="USB_DP", start=(50, 0), end=(50, 50))
        rep_c = inspect_tracks(b_c, t_mid, pc, topo_c)
        self.assertNotIn("diff_length_mismatch", [f.code for f in rep_c.findings])

    def test_r05_same_layer_interior_crossings_and_overlaps_connect(self):
        # X/+ 十字交叉的同层同网铜皮在中点电气相连（BoardModel 里是不拆开的 LINE 图元）
        board = BoardModel(
            pads=[_pad("ps", "J1", "A6", "USB_DP", 0, 0), _pad("pe", "U1", "33", "USB_DP", 100, 0),
                  _pad("ns", "J1", "A7", "USB_DM", 0, 40), _pad("ne", "U1", "32", "USB_DM", 50, 160)],
            tracks=[
                _seg("USB_DP", 0, 0, 100, 0),
                _seg("USB_DM", 0, 40, 100, 40),
                _seg("USB_DM", 50, 10, 50, 160),
            ],
        )
        topo = TopologyInfo(diff_pairs=[["USB_DP", "USB_DM"]], usb_diff_nets=["USB_DP", "USB_DM"])
        st_n = analyze_net_length(board, "USB_DM", target=SelectedTarget(kind="net", net="USB_DM", start=(0, 40), end=(50, 160)))
        self.assertTrue(st_n.connected, msg=f"十字交叉未连通: {st_n.to_dict()}")
        self.assertAlmostEqual(st_n.main_length_mil, 170.0, places=2)

        t_p = SelectedTarget(kind="ratline", net="USB_DP", start=(0, 0), end=(100, 0))
        rep = inspect_tracks(board, t_p, _net_tracks(board, "USB_DP"), topo)
        f = _finding(rep, "diff_length_mismatch")
        self.assertIsNotNone(f, msg=f"真实 70mil 失配被 in_progress 掩盖: {to_plain(rep)}")
        self.assertEqual(f.details["len_n_mil"], 170.0)
        self.assertEqual(f.details["skew_mil"], 70.0)

        # 共线重叠段 (0-60) 与 (40-100)：主干 100mil（重叠不重复计长）
        b_ov = BoardModel(tracks=[_seg("S", 0, 0, 60, 0), _seg("S", 40, 0, 100, 0)])
        st_ov = analyze_net_length(b_ov, "S", target=SelectedTarget(kind="net", net="S", start=(0, 0), end=(100, 0)))
        self.assertTrue(st_ov.connected)
        self.assertAlmostEqual(st_ov.main_length_mil, 100.0, places=2)

    def test_r06_single_pad_and_zero_end_placeholder_use_canonical(self):
        # 占位 end=(0,0)（SelectedTarget(kind='pad') 默认 end）绝不能把板原点 (0,0) 当成终点而掩盖真实失配
        p = [_seg("USB_DP", 1000, 1050, 1500, 1050)]
        n = [
            _seg("USB_DM", 1000, 1100, 1000, 1250),
            _seg("USB_DM", 1000, 1250, 1500, 1250),
            _seg("USB_DM", 1500, 1250, 1500, 1100),
        ]
        board = BoardModel(
            pads=[_pad("ps", "J1", "A6", "USB_DP", 1000, 1050), _pad("pe", "U1", "33", "USB_DP", 1500, 1050),
                  _pad("ns", "J1", "A7", "USB_DM", 1000, 1100), _pad("ne", "U1", "32", "USB_DM", 1500, 1100)],
            tracks=p + n,
        )
        topo = TopologyInfo(diff_pairs=[["USB_DP", "USB_DM"]], usb_diff_nets=["USB_DP", "USB_DM"])
        t_default = SelectedTarget(kind="pad", net="USB_DP", start=(1000, 1050))  # end 默认 (0,0)
        rep = inspect_tracks(board, t_default, p, topo)
        f = _finding(rep, "diff_length_mismatch")
        self.assertIsNotNone(f, msg=f"end=(0,0) 导致漏报失配: {to_plain(rep)}")
        self.assertEqual(f.details["len_p_mil"], 500.0)
        self.assertEqual(f.details["len_n_mil"], 800.0)
        self.assertEqual(f.details["skew_mil"], 300.0)

        # start==end 单焊盘点选：等长整网两侧都走规范跨度 -> 不误报失配
        p_eq = [_seg("USB_DP", 0, 0, 100, 0)]
        n_eq = [_seg("USB_DM", 0, 30, 100, 30)]
        b2, topo2, _ = _pair_fixture(p_eq, n_eq)
        t_pad = SelectedTarget(kind="pad", net="USB_DP", start=(50, 0), end=(50, 0))
        rep2 = inspect_tracks(b2, t_pad, p_eq, topo2)
        self.assertIn("diff_length_ok", [f.code for f in rep2.findings])

    def test_r07_stacked_parallel_segments_performance_bounded(self):
        import time

        # 审查实测旧实现 n=200（1mil 间距平行贴近段）耗时 9.72s 且切出 18800 段；新模型应远快于此
        tracks = [_seg("USB_DP", 0, i * 1.0, 100, i * 1.0) for i in range(200)]
        board = BoardModel(tracks=tracks, pads=[])
        t0 = time.perf_counter()
        st = analyze_net_length(board, "USB_DP", target=SelectedTarget(kind="net", net="USB_DP", start=(0, 0), end=(100, 0)))
        dt = time.perf_counter() - t0
        self.assertTrue(st.connected)
        self.assertLess(dt, 2.5, msg=f"并行贴近铜线统计耗时过长: {dt:.2f}s, subsegs={st.sub_segment_count}")
        self.assertAlmostEqual(st.main_length_mil, 100.0, delta=10.0)

    def test_r08_island_count_counts_connected_copper_islands(self):
        # L 形两段的孤岛是一个连通铜岛而不是 2 个；再加一条不相干直线孤岛 -> 共 2 个岛
        p = [
            _seg("USB_DP", 0, 0, 100, 0),
            _seg("USB_DP", 200, 0, 250, 0),
            _seg("USB_DP", 250, 0, 250, 40),   # 第一段 L 形孤岛：长 50+40=90
            _seg("USB_DP", 300, 0, 360, 0),    # 第二个独立孤岛：长 60
        ]
        n = [_seg("USB_DM", 0, 30, 100, 30)]
        board, _topo, target = _pair_fixture(p, n)
        st = analyze_net_length(board, "USB_DP", target=target)
        self.assertTrue(st.connected)
        self.assertAlmostEqual(st.main_length_mil, 100.0, places=2)
        self.assertAlmostEqual(st.disconnected_length_mil, 150.0, places=2)
        self.assertEqual(st.island_count, 2, msg=str(st.to_dict()))
        self.assertAlmostEqual(st.main_length_mil + st.branch_length_mil + st.disconnected_length_mil, st.total_length_mil, places=2)

    def test_r09_manual_peer_never_overwrites_role_strategy_or_safety(self):
        # 故障板 I2C_SCL 手动对比 I2C_SDA：R2 接 5V 的安全告警必须保留，角色/标签/规则仍是 I²C
        fix_faults = os.path.join(ROOT, "examples", "fixtures", "sensor_node_faults")
        pm_f = load_project(fix_faults)
        b_f = pm_f.boards[0]
        t_i2c = SelectedTarget(kind="net", net="I2C_SCL", nets=["I2C_SCL"], start=(100, 100), end=(300, 100))
        plan_i2c = make_guidance_plan(b_f, t_i2c, pm_f.topology, params={"force_local": True, "diff_peer_net": "I2C_SDA"})
        self.assertEqual(plan_i2c.role, "i2c")
        self.assertEqual(plan_i2c.role_label, "I²C 总线")
        self.assertTrue(any("R2" in c and "5V" in c for c in plan_i2c.cautions), msg=f"I²C 5V 告警被 peer_net 抹掉: {plan_i2c.cautions}")
        self.assertIn("5V", plan_i2c.explanation)
        self.assertIn("长度对比核对", plan_i2c.explanation)
        self.assertFalse(plan_i2c.secondary_paths, "手动长度对比不应给 I²C 画差分伴随线")

        # 电源 3V3 手动对比：从 LDO U2 电源脚出发到 MCU U1 电源脚，载流线宽与途经去耦电容 C4 不受 peer_net 影响
        fix_good = os.path.join(ROOT, "examples", "fixtures", "sensor_node_good")
        pm_g = load_project(fix_good)
        b_g = pm_g.boards[0]
        c4_pads = [p for p in b_g.pads if p.refdes == "C4" and p.net == "3V3"]
        u1_pads = [p for p in b_g.pads if p.refdes == "U1" and p.net == "3V3"]
        u2_pad = next(p for p in b_g.pads if p.refdes == "U2" and p.net == "3V3")
        cp = c4_pads[0]
        gp = min(u1_pads, key=lambda p: (p.x - cp.x) ** 2 + (p.y - cp.y) ** 2)
        t_pwr = SelectedTarget(kind="pad", net="3V3", nets=["3V3"], start=(u2_pad.x, u2_pad.y), end=(gp.x, gp.y))
        p_base = make_guidance_plan(b_g, t_pwr, pm_g.topology, params={"force_local": True, "current_ma": 500})
        p_peer = make_guidance_plan(b_g, t_pwr, pm_g.topology, params={"force_local": True, "current_ma": 500, "diff_peer_net": "I2C_SCL"})
        self.assertEqual(p_peer.role_label, "电源分配")
        self.assertEqual(p_peer.min_width_mil, p_base.min_width_mil)
        self.assertEqual(p_peer.waypoints, p_base.waypoints)
        self.assertTrue(p_peer.waypoints, "去耦途经点被手动 peer_net 清掉")
        self.assertEqual(p_peer.secondary_paths, [])
        # 普通键名 'peer_net' 不会误被 Coach 当成持久差分参数
        p_plain_key = make_guidance_plan(b_g, t_pwr, pm_g.topology, params={"force_local": True, "current_ma": 500, "peer_net": "I2C_SCL"})
        self.assertEqual(p_plain_key.waypoints, p_base.waypoints)
        self.assertEqual(p_plain_key.role_label, "电源分配")

    def test_r12_inspect_current_has_no_stale_peer_across_targets(self):
        from tracecoach.ui.server import CoachApp

        fix_faults = os.path.join(ROOT, "examples", "fixtures", "sensor_node_faults")
        app = CoachApp(fix_faults, offline_only=True)
        app.start_session()
        try:
            app.select_target(net="I2C_SCL")
            app.guide(params={"force_local": True, "diff_peer_net": "I2C_SDA"})
            # 切到伴生同名网络后，空 peer / 不传 peer 都绝不能再套用上次的 diff_peer_net 而抛 400
            app.select_target(net="I2C_SDA")
            st1 = app.inspect_current()
            st2 = app.inspect_current(peer_net="")
            st3 = app.inspect_current(peer_net="   ")
            for st in (st1, st2, st3):
                self.assertTrue(st["ok"])
                self.assertFalse(any(isinstance(x.get("details"), dict) and x["details"].get("manual_peer") for x in st["findings"]))

            # 切到无差分配对关系的电源网络，也不能静默沿用旧 peer
            app.select_target(net="3V3")
            st4 = app.inspect_current()
            self.assertFalse(any(isinstance(x.get("details"), dict) and x["details"].get("manual_peer") for x in st4["findings"]))
        finally:
            app.close()

    def test_r18_clear_overlay_js_measures_real_remaining(self):
        import shutil
        import subprocess
        import tempfile

        node = shutil.which("node")
        if not node:
            self.skipTest("本机无 node，跳过 JS 执行级验证")
        from tracecoach.eda.scripts import CLEAR_OVERLAY_JS

        js_driver = r"""
const vm = require('vm');
const code = __CODE_JSON__;
function runScenario(mode) {
  const polyStore = new Map([['P1', { id: 'P1' }], ['P2', { id: 'P2' }]]);
  const strStore = new Map([['S1', { id: 'S1' }]]);
  let batchFailedOnce = false;
  const mkApi = (store, kind) => ({
    getAll: async () => Array.from(store.values()).map(o => ({ getState_PrimitiveId: () => o.id })),
    delete: async (ids) => {
      if (mode === 'never_delete') return true; // 模拟静默不删
      if (mode === 'batch_silent_fail' && !batchFailedOnce) { batchFailedOnce = true; return true; }
      for (const id of ids) store.delete(id);
      return true;
    },
  });
  const sandbox = {
    setTimeout, clearTimeout, Promise, Set, Map, Array, Object, String, Number, JSON,
    __CLI__: { args: {} },
    eda: {
      pcb_PrimitivePolyline: mkApi(polyStore, 'poly'),
      pcb_PrimitiveString: mkApi(strStore, 'str'),
    },
  };
  const wrapped = '(async () => {\n' + code + '\n})()';
  const script = new vm.Script(wrapped);
  sandbox.globalThis = sandbox;
  // 预置本脚本之前画在画布上的叠加 ID
  vm.createContext(sandbox);
  sandbox.globalThis.__tcOverlay = { poly: ['P1', 'P2'], str: ['S1'] };
  return vm.runInContext(wrapped, sandbox).then(r => ({ r, overlayState: sandbox.globalThis.__tcOverlay, leftPoly: polyStore.size, leftStr: strStore.size }));
}
(async () => {
  const a = await runScenario('batch_silent_fail');
  const b = await runScenario('never_delete');
  console.log(JSON.stringify({ a, b }));
})().catch(e => { console.error(e); process.exit(1); });
""".replace("__CODE_JSON__", json.dumps(CLEAR_OVERLAY_JS))

        fd, js_path = tempfile.mkstemp(suffix=".js", prefix="tc_clear_test_")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(js_driver)
            proc = subprocess.run([node, js_path], capture_output=True, text=True, timeout=40)
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            data = json.loads(proc.stdout.strip().splitlines()[-1])
            # 场景 A：批量删除第一次静默失败 -> 循环重试后真实清净
            self.assertEqual(data["a"]["r"]["remainingTracked"], 0, msg=str(data["a"]))
            self.assertTrue(data["a"]["r"]["cleared"])
            self.assertEqual(data["a"]["leftPoly"], 0)
            self.assertEqual(data["a"]["leftStr"], 0)
            # 场景 B：始终删不掉 -> remainingTracked 如实 >0、cleared=False，且残留 ID 仍留在 __tcOverlay 供重试
            self.assertGreater(data["b"]["r"]["remainingTracked"], 0)
            self.assertFalse(data["b"]["r"]["cleared"])
            self.assertEqual(data["b"]["r"]["remainingTracked"], data["b"]["leftPoly"] + data["b"]["leftStr"])
            self.assertTrue(data["b"]["overlayState"]["poly"] or data["b"]["overlayState"]["str"])
        finally:
            try:
                os.remove(js_path)
            except OSError:
                pass

    def test_overlay_diff_labels_not_crowded_out_by_30_cap(self):
        findings = [
            InspectFinding(code="thin_track", severity="error", message="细线", position=(i * 30, 0), measured="5mil")
            for i in range(35)
        ]
        findings.append(InspectFinding(
            code="diff_length_mismatch", severity="error", message="失配", position=(50, 50),
            details={"len_p_mil": 120.0, "len_n_mil": 101.5, "skew_mil": 18.5, "diff_skew_tol_mil": 5.0},
        ))
        shapes = inspect_to_overlay_shapes(InspectReport(findings=findings))
        texts = [s["text"] for s in shapes["strings"]]
        self.assertLessEqual(len(texts), 30)
        self.assertIn("Skew 18.5mil > 5mil", texts)
        self.assertIn("P 120.0 / N 101.5mil", texts)

    def test_r15_r17_demo_capture_script_failure_never_overwrites_good_evidence(self):
        import importlib.util
        import tempfile
        from types import SimpleNamespace
        from unittest import mock

        script_path = os.path.join(ROOT, "scripts", "demo_diff_skew_capture.py")
        fix_good = os.path.join(ROOT, "examples", "fixtures", "sensor_node_good")
        pm_real = load_project(fix_good)

        def _load_fresh_module(tag):
            spec = importlib.util.spec_from_file_location(f"tc_demo_diff_mod_{tag}", script_path)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod

        from tracecoach.pcb.inspector import inspect_tracks as real_inspect

        def run_case(tag, close_ret, fail_on_second_inspect):
            with tempfile.TemporaryDirectory(prefix="tc_demo_ut_") as td:
                fake_root = os.path.join(td, "repo")
                os.makedirs(os.path.join(fake_root, "examples", "fixtures", "sensor_node_good"), exist_ok=True)
                mod = _load_fresh_module(tag)
                mod.ROOT = fake_root
                mod._hash_tree = lambda _d: {"a": "hash-fixed"}

                class FakeEs:
                    def __init__(self, cli=None):
                        self.cli = SimpleNamespace(invoke=lambda *a, **k: {}, close_created_session_fast=mock.Mock(return_value=True))
                        self.session_id = None

                    def open(self, path, headless=True):
                        self.session_id = "own-sid-" + tag

                    def ensure_ready(self):
                        return {}

                    def snapshot(self):
                        return pm_real.boards[0]

                    def show_inspect(self, rep):
                        return {"netlistUnchanged": True, "failedCount": 0}

                    def clear_overlay(self):
                        return {"cleared": True, "remainingTracked": 0}

                    def capture_png(self, out_path, **kw):
                        with open(out_path, "wb") as fh:
                            fh.write(b"\x89PNG\r\n\x1a\n" + b"0" * 2048)
                        return out_path

                    def close(self):
                        self.session_id = None
                        return close_ret  # 模拟底层 close_created_session_fast 失败仍清 session_id 的情形

                out_dir = os.path.join(fake_root, "docs", "images")
                os.makedirs(out_dir, exist_ok=True)
                sentinel_path = os.path.join(out_dir, "demo_diff_evidence.json")
                sentinel = '{"sentinel": "previous-good-evidence"}'
                with open(sentinel_path, "w", encoding="utf-8") as fh:
                    fh.write(sentinel)

                state = {"armed": False, "main_calls": 0}

                def fake_draw_tracks(es, net, segs):
                    state["armed"] = True
                    return ["id1"]

                def fake_inspect(board, target, segs, topo, **kw):
                    if not state["armed"]:
                        # 离线预演阶段始终用真实检查器结果
                        return real_inspect(board, target, segs, topo, **kw)
                    state["main_calls"] += 1
                    if fail_on_second_inspect and state["main_calls"] >= 2:
                        return InspectReport(target_net=target.net, status="pass", findings=[
                            InspectFinding(code="width_ok", severity="ok", message="ok")
                        ])
                    return real_inspect(board, target, segs, topo, **kw)

                fake_cli_cls = mock.Mock()
                fake_cli_instance = SimpleNamespace(close_created_session_fast=mock.Mock(return_value=True))
                fake_cli_cls.return_value = fake_cli_instance

                with mock.patch.object(mod, "EdaSession", FakeEs), \
                     mock.patch.object(mod, "LcedaCli", fake_cli_cls), \
                     mock.patch.object(mod, "load_project", return_value=pm_real), \
                     mock.patch.object(mod.shutil, "copytree", return_value=None), \
                     mock.patch.object(mod, "_draw_tracks", side_effect=fake_draw_tracks), \
                     mock.patch.object(mod, "_net_track_ids_live", return_value=set()), \
                     mock.patch.object(mod, "_delete_net_ids_diff", return_value=None), \
                     mock.patch.object(mod, "_layer3_counts_live", return_value={"poly": 0, "str": 0}), \
                     mock.patch.object(mod, "inspect_tracks", side_effect=fake_inspect):
                    with self.assertRaises(AssertionError):
                        mod.main()

                with open(sentinel_path, encoding="utf-8") as fh:
                    self.assertEqual(fh.read(), sentinel, f"{tag}: 失败时覆盖了上次好证据 JSON！")
                if not close_ret:
                    # close() 返回 False 时必须触发按自有 sessionId 的兜底关闭重试
                    self.assertTrue(fake_cli_instance.close_created_session_fast.called)
                    self.assertEqual(fake_cli_instance.close_created_session_fast.call_args[0][0], "own-sid-" + tag)

        run_case("close_false", close_ret=False, fail_on_second_inspect=False)
        run_case("mid_fail", close_ret=True, fail_on_second_inspect=True)

    def test_r19_anchor_on_smd_pad_never_links_l2_endpoint(self):
        # 第一轮 #2 残留变体：L1 有 20mil 断路，L2 悬空线两端距 S/G 仅 0.5mil -> 也不能借 SMD 焊盘跨层连通
        board = BoardModel(
            pads=[_pad("ps", "J1", "A6", "USB_DP", 0, 0), _pad("pe", "U1", "33", "USB_DP", 100, 0),
                  _pad("ns", "J1", "A7", "USB_DM", 0, 60), _pad("ne", "U1", "32", "USB_DM", 100, 60)],
            tracks=[
                _seg("USB_DP", 2, 0, 40, 0, layer=1),
                _seg("USB_DP", 60, 0, 98, 0, layer=1),
                _seg("USB_DP", 0.5, 0, 99.5, 0, layer=2),
                _seg("USB_DM", 0, 60, 100, 60, layer=1),
            ],
        )
        topo = TopologyInfo(diff_pairs=[["USB_DP", "USB_DM"]], usb_diff_nets=["USB_DP", "USB_DM"])
        target = SelectedTarget(kind="ratline", net="USB_DP", start=(0, 0), end=(100, 0))
        st = analyze_net_length(board, "USB_DP", target=target)
        self.assertFalse(st.connected, msg=f"SMD 锚点跨层误接 L2: {st.to_dict()}")
        rep = inspect_tracks(board, target, _net_tracks(board, "USB_DP"), topo)
        self.assertNotIn("diff_length_ok", [f.code for f in rep.findings])

        # 锚点落在 SMD 焊盘矩形之外 15mil（细长焊盘 w40 h10）-> 不能按外接圆半径错误连上焊盘星节点
        b2 = BoardModel(
            pads=[_pad("p0", "U1", "1", "USB_DP", 0, 0, w=40, h=10)],
            tracks=[_seg("USB_DP", -15, 0, 50, 0, width=10, layer=1)],
        )
        st2 = analyze_net_length(b2, "USB_DP", target=SelectedTarget(kind="net", net="USB_DP", start=(0, 15), end=(50, 0)))
        self.assertFalse(st2.connected, msg=f"焊盘外 15mil 锚点被圆半径误连: {st2.to_dict()}")

    def test_r20_offcenter_trace_through_via_and_pth_connects(self):
        # L1 线中心线偏移过孔中心 8mil（< 过孔半径 12mil，物理铜皮压住孔盘环）且端点不在盘内：必须切分并连上孔盘
        board = BoardModel(
            tracks=[
                _seg("USB_DP", 0, 8, 100, 8, layer=1),
                _seg("USB_DP", 50, 0, 100, 0, layer=2),
            ],
            vias=[Via(primitive_id="v1", net="USB_DP", x=50, y=0, diameter=24, hole_diameter=12)],
        )
        st = analyze_net_length(board, "USB_DP", target=SelectedTarget(kind="net", net="USB_DP", start=(0, 8), end=(100, 0)))
        self.assertTrue(st.connected, msg=f"穿过过孔环的 L1 线未连上过孔: {st.to_dict()}")
        self.assertAlmostEqual(st.main_length_mil, 100.0, delta=2.0)
        self.assertEqual(st.main_via_count, 1)

        # PTH 焊盘同理（30x30 盘、孔 12、走线偏移 8mil）
        board_p = BoardModel(
            pads=[Pad(primitive_id="pth", net="USB_DP", x=50, y=0, width=30, height=30, layer=1, hole_diameter=12)],
            tracks=[
                _seg("USB_DP", 0, 8, 100, 8, layer=1),
                _seg("USB_DP", 50, 0, 100, 0, layer=2),
            ],
        )
        stp = analyze_net_length(board_p, "USB_DP", target=SelectedTarget(kind="net", net="USB_DP", start=(0, 8), end=(100, 0)))
        self.assertTrue(stp.connected, msg=f"穿过 PTH 铜盘的 L1 线未连通: {stp.to_dict()}")
        self.assertAlmostEqual(stp.main_length_mil, 100.0, delta=2.0)

    def test_r21_small_copper_overlaps_and_near_taps_connect(self):
        # (a) 共线重叠 2mil（小于默认 3mil 容差）：两根铜皮直接重叠导通
        ba = BoardModel(tracks=[_seg("S", 0, 0, 50, 0), _seg("S", 48, 0, 100, 0)])
        sta = analyze_net_length(ba, "S", target=SelectedTarget(kind="net", net="S", start=(0, 0), end=(100, 0)))
        self.assertTrue(sta.connected, msg=str(sta.to_dict()))
        self.assertAlmostEqual(sta.main_length_mil, 100.0, delta=1.0)

        # (b) T 型支线端点距主干中心线 1.5mil（10mil 宽铜皮实际重叠 8.5mil）：计入支线而不是误报孤岛
        bb = BoardModel(tracks=[_seg("S", 0, 0, 100, 0), _seg("S", 50, 1.5, 50, 40)])
        stb = analyze_net_length(bb, "S", target=SelectedTarget(kind="net", net="S", start=(0, 0), end=(100, 0)))
        self.assertTrue(stb.connected)
        self.assertAlmostEqual(stb.branch_length_mil, 40.0, delta=2.0)
        self.assertAlmostEqual(stb.disconnected_length_mil, 0.0, delta=0.01)
        self.assertEqual(stb.island_count, 0)

        # (c) 端点间 0.5mil 铜重叠接头：连通且主干总长恰为 100mil（不重复不计少）
        bc = BoardModel(tracks=[_seg("S", 0, 0, 50, 0), _seg("S", 50.5, 0, 100, 0)])
        stc = analyze_net_length(bc, "S", target=SelectedTarget(kind="net", net="S", start=(0, 0), end=(100, 0)))
        self.assertTrue(stc.connected)
        self.assertAlmostEqual(stc.main_length_mil, 100.0, delta=0.6)

    def test_r22_close_t_taps_not_shifted_or_dropped(self):
        # (a) 相距 0.4mil 的两个精确 T 型 tap：都在主干上切出精确节点，支线 30+30=60mil，0 孤岛
        ba = BoardModel(tracks=[
            _seg("S", 0, 0, 100, 0),
            _seg("S", 50.0, 0, 50.0, 30),
            _seg("S", 50.4, 0, 50.4, -30),
        ])
        sta = analyze_net_length(ba, "S", target=SelectedTarget(kind="net", net="S", start=(0, 0), end=(100, 0)))
        self.assertTrue(sta.connected)
        self.assertAlmostEqual(sta.branch_length_mil, 60.0, delta=0.5)
        self.assertAlmostEqual(sta.disconnected_length_mil, 0.0, delta=0.01)
        self.assertEqual(sta.island_count, 0)

        # (b) 距主干端点 0.9mil 处的 T 型 tap（铜皮重叠内）：从支线端连到主干远端必须连通且长度正确
        bb = BoardModel(tracks=[_seg("S", 0, 0, 100, 0), _seg("S", 0.9, 0, 0.9, -20)])
        stb = analyze_net_length(bb, "S", target=SelectedTarget(kind="net", net="S", start=(0.9, -20), end=(100, 0)))
        self.assertTrue(stb.connected)
        self.assertAlmostEqual(stb.main_length_mil, 119.1, delta=0.6)

        # (c) 150 个 10mil 等距 T tap 不因 128 抽稀丢节点产生假孤岛
        tracks_c = [_seg("S", 0, 0, 1500, 0)] + [_seg("S", 5 + 10 * i, 0, 5 + 10 * i, 20) for i in range(150)]
        bc = BoardModel(tracks=tracks_c)
        stc = analyze_net_length(bc, "S", target=SelectedTarget(kind="net", net="S", start=(0, 0), end=(1500, 0)))
        self.assertTrue(stc.connected)
        self.assertEqual(stc.island_count, 0, msg=f"150 tap 丢了节点: island={stc.island_count}, branch={stc.branch_length_mil}")
        self.assertAlmostEqual(stc.branch_length_mil, 3000.0, delta=30.0)
        self.assertAlmostEqual(stc.main_length_mil, 1500.0, places=1)

    def test_r23_peer_tracks_in_drawn_no_false_short_risk(self):
        # 手动 peer_net 模式下 drawn_tracks 混入伴生网络的线，不应被判为相对目标网络的 short_risk
        board = BoardModel(
            tracks=[
                _seg("USB_DP", 0, 0, 100, 0),
                _seg("USB_DM", 0, 30, 30, 30),
                _seg("USB_DM", 70, 30, 100, 30),
            ],
        )
        topo = TopologyInfo(diff_pairs=[["USB_DP", "USB_DM"]], usb_diff_nets=["USB_DP", "USB_DM"])
        target = SelectedTarget(kind="net", net="USB_DP", start=(0, 0), end=(100, 0))
        drawn_peer = [_seg("USB_DM", 30, 30, 70, 30)]
        rep = inspect_tracks(board, target, drawn_peer, topo, peer_net="USB_DM")
        self.assertNotIn("short_risk", [f.code for f in rep.findings])
        self.assertEqual(rep.status, "pass", msg=str(to_plain(rep)))
        self.assertIn("diff_length_ok", [f.code for f in rep.findings])


if __name__ == "__main__":
    import unittest

    unittest.main(verbosity=2)
