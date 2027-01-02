"""差分对配对、已布铜线长度统计与差分长度失配（diff_length_mismatch）离线单测。

全部测试仅用 Python 标准库，无需嘉立创客户端、不打开任何 EDA 会话。
运行方式：
  python tests/test_diff_length.py
  或 PYTHONPATH=src python -m unittest tests.test_diff_length -v
"""
from __future__ import annotations

import copy
import json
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
        board, _topo, target = _pair_fixture(p1, [_seg("USB_DM", 0, 30, 100, 30)])
        st = analyze_net_length(board, "USB_DP", target=target)
        self.assertFalse(st.connected)
        self.assertEqual(st.main_length_mil, 0.0)

        # 加上 (50,0) 过孔 -> 跨层桥接成功，分层长度分别 50mil，过孔数 1
        board.vias.append(Via(primitive_id="v1", net="USB_DP", x=50, y=0, diameter=24, hole_diameter=12))
        st2 = analyze_net_length(board, "USB_DP", target=target)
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


if __name__ == "__main__":
    import unittest

    unittest.main(verbosity=2)
