import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

import math
import time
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
from tracecoach.pcb.roles import ROLE_LABELS, classify_net, classify_selection
from tracecoach.pcb.current import estimate_net_current_ma, trace_width_for_current, via_recommendation
from tracecoach.pcb.router import (
    plan_route,
    point_to_segment_dist,
    polyline_length,
    segment_intersects_rect,
)
from tracecoach.guidance.schema import validate_strategy
from tracecoach.guidance.rules import derive_avoid_zones, local_strategy
from tracecoach.guidance.coach import Coach, make_guidance_plan


def make_comp(refdes: str, value: str = "") -> ComponentInfo:
    return ComponentInfo(refdes=refdes, value=value, footprint_name="R0603")


def make_pad(pid: str, refdes: str, number: str, net: str, x: float, y: float, w: float = 24.0, h: float = 24.0) -> Pad:
    return Pad(primitive_id=pid, component_id=refdes, refdes=refdes, number=number, net=net, x=x, y=y, width=w, height=h, layer=1)


def dist_point_to_polyline(pt, poly) -> float:
    return min(point_to_segment_dist(pt[0], pt[1], poly[i - 1][0], poly[i - 1][1], poly[i][0], poly[i][1]) for i in range(1, len(poly)))


def base_power_board() -> tuple[BoardModel, TopologyInfo, SelectedTarget]:
    board = BoardModel(
        name="T",
        bbox=(-100.0, -150.0, 500.0, 150.0),
        components=[make_comp("U1"), make_comp("C1"), make_comp("U2")],
        pads=[
            make_pad("p_src", "U1", "1", "3V3", 0.0, 0.0),
            make_pad("p_c1", "C1", "1", "3V3", 100.0, 0.0),
            make_pad("p_c1_g", "C1", "2", "GND", 100.0, -40.0),
            make_pad("p_dst", "U2", "3", "3V3", 300.0, 0.0),
        ],
    )
    topo = TopologyInfo(
        gnd_nets=["GND"],
        power_rails={"3V3": 3.3},
        decoupling_caps_by_net={"3V3": ["C1"]},
        roles_by_net={"3V3": "power"},
    )
    target = SelectedTarget(kind="ratline", net="3V3", start=(0.0, 0.0), end=(300.0, 0.0), start_id="p_src", end_id="p_dst")
    return board, topo, target


class TestRolesAndCurrent(unittest.TestCase):
    def test_role_labels_exact(self):
        self.assertEqual(ROLE_LABELS["power"], "电源分配")
        self.assertEqual(ROLE_LABELS["gnd"], "地回流")
        self.assertEqual(ROLE_LABELS["buck_sw"], "Buck 开关节点")
        self.assertEqual(ROLE_LABELS["i2c"], "I²C 总线")
        self.assertEqual(ROLE_LABELS["usb_cc"], "Type-C CC 配置通道")
        self.assertEqual(ROLE_LABELS["usb_diff"], "USB 差分对")
        self.assertEqual(ROLE_LABELS["xtal"], "晶振时钟")
        self.assertEqual(ROLE_LABELS["led"], "LED 指示/负载")
        self.assertEqual(ROLE_LABELS["signal"], "普通信号")
        self.assertEqual(len(ROLE_LABELS), 9)

    def test_classify_net_and_selection(self):
        topo = TopologyInfo(
            gnd_nets=["GND"],
            power_rails={"VCC": 5.0},
            sw_nodes=["SW1"],
            diff_pairs=[["USB_DP", "USB_DM"]],
            xtal_nets=["XTAL_I"],
            cc_pins={"CC2": "CC2"},
            led_nets={"LED_R": {}},
        )
        self.assertEqual(classify_net("GND", topo), "gnd")
        self.assertEqual(classify_net("SW1", topo), "buck_sw")
        self.assertEqual(classify_net("USB_DP", topo), "usb_diff")
        self.assertEqual(classify_net("XTAL_I", topo), "xtal")
        self.assertEqual(classify_net("CC2", topo), "usb_cc")
        self.assertEqual(classify_net("LED_R", topo), "led")
        self.assertEqual(classify_net("VCC", topo), "power")
        self.assertEqual(classify_net("SCL", None), "i2c")
        self.assertEqual(classify_net("3V3", None), "power")
        self.assertEqual(classify_net("GPIO12", None), "signal")
        sel = SelectedTarget(kind="ratline", net="SW1")
        self.assertEqual(classify_selection(sel, topo), "buck_sw")


class TestCurrentCalc(unittest.TestCase):
    def test_trace_width_range_and_monotonic(self):
        w1000 = trace_width_for_current(1000.0, copper_oz=1.0, temp_rise_c=10.0, internal=False)
        self.assertGreaterEqual(w1000, 35.0)
        self.assertLessEqual(w1000, 60.0)
        self.assertAlmostEqual(w1000 * 2, round(w1000 * 2), places=6)
        w500 = trace_width_for_current(500.0)
        w2000 = trace_width_for_current(2000.0)
        self.assertLess(w500, w1000)
        self.assertLess(w1000, w2000)
        w_internal = trace_width_for_current(1000.0, internal=True)
        self.assertGreater(w_internal, w1000)

    def test_estimate_current_and_via(self):
        self.assertEqual(estimate_net_current_ma("VCC", "power"), 500.0)
        self.assertEqual(estimate_net_current_ma("SW", "buck_sw"), 1000.0)
        self.assertEqual(estimate_net_current_ma("LED1", "led"), 20.0)
        self.assertEqual(estimate_net_current_ma("IO1", "signal"), 20.0)
        cnt, dia, drill = via_recommendation(1000.0)
        self.assertEqual(cnt, 3)
        self.assertEqual(dia, 24.0)
        self.assertEqual(drill, 12.0)
        self.assertEqual(via_recommendation(0.0)[0], 1)


class TestGeometryAndRouter(unittest.TestCase):
    def test_point_seg_dist_and_rect_clip(self):
        self.assertAlmostEqual(point_to_segment_dist(5, 5, 0, 0, 10, 0), 5.0)
        self.assertAlmostEqual(point_to_segment_dist(-3, 4, 0, 0, 10, 0), 5.0)
        self.assertAlmostEqual(point_to_segment_dist(1, 2, 3, 4, 3, 4), math.hypot(2, 2))
        self.assertTrue(segment_intersects_rect(-10, 5, 20, 5, (0, 0, 10, 10)))
        self.assertFalse(segment_intersects_rect(-10, 15, 20, 15, (0, 0, 10, 10)))
        self.assertTrue(segment_intersects_rect(-5, -5, 0, 0, (0, 0, 10, 10)))
        self.assertFalse(segment_intersects_rect(1, 1, 2, 2, (0, 0, 10, 10)) is False)
        self.assertEqual(polyline_length([(0, 0), (30, 0), (30, 40)]), 70.0)

    def test_router_avoids_foreign_pad(self):
        board = BoardModel(
            bbox=(-100.0, -200.0, 500.0, 200.0),
            pads=[
                make_pad("a", "U1", "1", "3V3", 0.0, 0.0),
                make_pad("b", "R1", "1", "GND", 150.0, 0.0, w=30.0, h=30.0),
                make_pad("c", "U2", "1", "3V3", 300.0, 0.0),
            ],
        )
        t0 = time.perf_counter()
        res = plan_route(board, (0, 0), (300, 0), net="3V3", line_width=15.0)
        elapsed = time.perf_counter() - t0
        self.assertLess(elapsed, 0.5)
        self.assertTrue(res["clear_of_obstacles"], msg=str(res))
        self.assertFalse(res["used_fallback"])
        self.assertEqual(res["violations"], [])
        self.assertAlmostEqual(res["points"][0][0], 0.0, places=2)
        self.assertAlmostEqual(res["points"][0][1], 0.0, places=2)
        self.assertAlmostEqual(res["points"][-1][0], 300.0, places=2)
        self.assertAlmostEqual(res["points"][-1][1], 0.0, places=2)
        self.assertGreater(max(abs(y) for _, y in res["points"]), 20.0)
        self.assertAlmostEqual(res["length_mil"], polyline_length(res["points"]), places=1)

    def test_router_avoid_zones_and_start_keepout_exemption(self):
        board = BoardModel(bbox=(0.0, -200.0, 400.0, 200.0), pads=[])
        avoid = [KeepoutZone("az1", 100.0, -40.0, 200.0, 40.0, source="buck_sw")]
        res = plan_route(board, (0, 0), (300, 0), net="SIG", avoid_zones=avoid)
        self.assertTrue(res["clear_of_obstacles"], msg=str(res))
        self.assertFalse(res["used_fallback"])
        # 路径绕过矩形上方或下方（含线宽/间距膨胀）
        for i in range(1, len(res["points"])):
            x1, y1 = res["points"][i - 1]
            x2, y2 = res["points"][i]
            for k in range(21):
                t = k / 20.0
                px, py = x1 + (x2 - x1) * t, y1 + (y2 - y1) * t
                inside_raw = 100.0 <= px <= 200.0 and -40.0 <= py <= 40.0
                self.assertFalse(inside_raw, f"路径穿越原始禁走区: {(px, py)}")

        # 起点压在一个小禁走区内（30mil 豁免内）不应困死
        near_start = KeepoutZone("ks", -15.0, -15.0, 15.0, 15.0, source="keepout")
        res2 = plan_route(board, (0, 0), (200, 0), net="SIG", avoid_zones=[near_start])
        self.assertAlmostEqual(res2["points"][-1][0], 200.0, places=2)
        self.assertFalse(res2["used_fallback"])

    def test_router_waypoints_and_l_fallback(self):
        board = BoardModel(bbox=(-100.0, -300.0, 500.0, 300.0), pads=[])
        res = plan_route(board, (0, 0), (200, 0), net="SIG", waypoints=[(80, -60), (80, -60)])
        self.assertTrue(res["clear_of_obstacles"])
        self.assertAlmostEqual(dist_point_to_polyline((80, -60), res["points"]), 0.0, places=1)
        for i in range(1, len(res["points"])):
            self.assertNotEqual(res["points"][i], res["points"][i - 1])

        # 高墙完全封死板框 -> A* 失败回退 L 形
        wall = KeepoutZone("wall", 80.0, -400.0, 220.0, 400.0, source="buck_sw")
        res_fb = plan_route(board, (0, 0), (300, 0), net="SIG", avoid_zones=[wall])
        self.assertTrue(res_fb["used_fallback"])
        self.assertFalse(res_fb["clear_of_obstacles"])
        self.assertEqual(res_fb["points"][0], (0.0, 0.0))
        self.assertEqual(res_fb["points"][-1], (300.0, 0.0))


class TestSchemaValidate(unittest.TestCase):
    def setUp(self):
        self.board, _, _ = base_power_board()

    def test_valid_and_truncation(self):
        data = {
            "summary": "ok",
            "role": "power",
            "via_refdes": ["C1"],
            "min_width_mil": 25,
            "track_gap_mil": 8,
            "recommended_vias": 2,
            "explain_points": ["x" * 400] * 20,
            "warnings": ["w1"],
        }
        spec, errors = validate_strategy(data, self.board, "3V3")
        self.assertEqual(errors, [])
        self.assertIsNotNone(spec)
        self.assertEqual(spec.via_refdes, ["C1"])
        self.assertEqual(len(spec.explain_points), 12)
        self.assertTrue(all(len(s) <= 300 for s in spec.explain_points))

    def test_reject_bad_via_refdes(self):
        # R_GND 只有 GND 焊盘，用于 3V3 网络必须拒绝
        self.board.components.append(make_comp("R_GND"))
        self.board.pads.append(make_pad("p_rg", "R_GND", "1", "GND", 250.0, 60.0))
        s1, e1 = validate_strategy({"via_refdes": ["R_GND"]}, self.board, "3V3")
        self.assertIsNone(s1)
        self.assertTrue(e1)
        # C1 在 3V3/GND 上有焊盘，但对没有 C1 焊盘的 5V 网络同样拒绝
        s2, e2 = validate_strategy({"via_refdes": ["C1"]}, self.board, "5V")
        self.assertIsNone(s2)
        self.assertTrue(e2)
        # 器件不存在 -> 拒绝
        s_404, e_404 = validate_strategy({"via_refdes": ["C404"]}, self.board, "3V3")
        self.assertIsNone(s_404)
        self.assertTrue(e_404)
        # C1 在 GND 网络确实有焊盘 -> 合法通过
        s_ok, e_ok = validate_strategy({"via_refdes": ["C1"]}, self.board, "GND")
        self.assertEqual(e_ok, [])
        self.assertIsNotNone(s_ok)
        # 超过 5 个 -> 拒绝
        board = self.board
        for i in range(10):
            board.components.append(make_comp(f"CX{i}"))
            board.pads.append(make_pad(f"px{i}", f"CX{i}", "1", "3V3", 400 + i * 20, 80))
        s3, e3 = validate_strategy({"via_refdes": [f"CX{i}" for i in range(6)]}, board, "3V3")
        self.assertIsNone(s3)
        self.assertTrue(e3)

    def test_numeric_ranges_and_types(self):
        for bad in ({"min_width_mil": 1}, {"min_width_mil": 600}, {"min_width_mil": "20"},
                    {"track_gap_mil": 1}, {"track_gap_mil": 200},
                    {"recommended_vias": -1}, {"recommended_vias": 99}, {"recommended_vias": 1.5},
                    {"summary": 123}, {"explain_points": "abc"}, {"warnings": [1, 2]}):
            with self.subTest(bad=bad):
                spec, errs = validate_strategy(bad, self.board, "3V3")
                self.assertIsNone(spec)
                self.assertTrue(errs)
        # 边界值允许
        spec, errs = validate_strategy({"min_width_mil": 2, "track_gap_mil": 100, "recommended_vias": 32}, self.board, "3V3")
        self.assertEqual(errs, [])
        self.assertIsNotNone(spec)

    def test_non_dict_never_raises(self):
        for bad in (None, "text", 123, ["a"], 3.14, True):
            with self.subTest(bad=bad):
                spec, errs = validate_strategy(bad, self.board, "3V3")
                self.assertIsNone(spec)
                self.assertIsInstance(errs, list)
                self.assertTrue(errs)


class TestRules(unittest.TestCase):
    def test_derive_avoid_zones_sources_and_dedup(self):
        kz = KeepoutZone("user", 10, 20, 30, 40, source="manual")
        board = BoardModel(
            pads=[
                make_pad("sw1", "U5", "1", "SW", 200, 0, 20, 20),
                make_pad("xt1", "Y1", "1", "XT", 600, 0, 20, 20),
            ],
            keepouts=[kz, KeepoutZone("user", 10, 20, 30, 40, source="manual")],
        )
        topo = TopologyInfo(sw_nodes=["SW"], xtal_nets=["XT"])
        zones = derive_avoid_zones(board, topo, net="3V3")
        sources = [z.source for z in zones]
        self.assertIn("buck_sw", sources)
        self.assertIn("xtal", sources)
        self.assertEqual(sum(1 for z in zones if z.source == "manual"), 1)
        sw_zone = [z for z in zones if z.source == "buck_sw"][0]
        self.assertLessEqual(sw_zone.x1, 200 - 110 + 1e-6)
        self.assertGreaterEqual(sw_zone.x2, 200 + 110 - 1e-6)
        # net == 'SW' 时排除自身焊盘生成的 SW 禁走区
        zones_self = derive_avoid_zones(board, topo, net="SW")
        self.assertEqual(sum(1 for z in zones_self if z.source == "buck_sw"), 0)

    def test_power_strategy_cap_pick_and_exclusion(self):
        board, topo, target = base_power_board()
        # 添加一颗离目标更近的电容 C2，以及目标起点就在其上的电容 C_start
        board.components.extend([make_comp("C2"), make_comp("C_start")])
        board.pads.extend([
            make_pad("p_c2", "C2", "1", "3V3", 260.0, 10.0),
            make_pad("p_cstart", "C_start", "1", "3V3", 0.0, 0.0),
        ])
        # 把 p_src 设为 C_start 的焊盘，测试 start_id 排除
        target.start_id = "p_cstart"
        topo.decoupling_caps_by_net["3V3"] = ["C_start", "C1", "C2"]
        spec = local_strategy(board, target, topo, role="power")
        # start_id 排除后，C2 离 target.end(300,0) 最近
        self.assertEqual(spec.via_refdes, ["C2"])
        self.assertEqual(spec.min_width_mil % 5, 0)
        self.assertEqual(spec.avoid_sources, ["buck_sw"])
        self.assertTrue(spec.explain_points)
        self.assertIn("去耦", " ".join(spec.explain_points))
        self.assertIn("线宽", " ".join(spec.explain_points))

    def test_power_strategy_no_caps(self):
        board, topo, target = base_power_board()
        topo.decoupling_caps_by_net = {}
        spec = local_strategy(board, target, topo, role="power")
        self.assertEqual(spec.via_refdes, [])
        self.assertGreaterEqual(spec.min_width_mil, 5.0)

    def test_i2c_5v_pullup_warning_local(self):
        board, topo, _ = base_power_board()
        topo.pullups = {
            "SCL": {"resistor": "R9", "rail": "5V", "value": "4.7k", "ohms": 4700.0},
            "SDA": {"resistor": "R10", "rail": "3V3", "value": "4.7k", "ohms": 4700.0},
        }
        # power_rails 里故意不填 5V，测试按名字 5V -> 5.0 解析
        target = SelectedTarget(kind="ratline", net="SCL", start=(0, 0), end=(200, 0))
        spec = local_strategy(board, target, topo, role="i2c")
        self.assertTrue(any("R9" in w and "5V" in w and "不耐" in w for w in spec.warnings), msg=str(spec.warnings))
        self.assertFalse(any("R10" in w for w in spec.warnings))
        self.assertTrue(any("SCL" in p and "SDA" in p for p in spec.explain_points))

    def test_usb_cc_pulldown_check(self):
        board, topo, _ = base_power_board()
        topo.pulldowns = {}
        t_cc = SelectedTarget(kind="ratline", net="CC1", start=(0, 0), end=(100, 0))
        spec = local_strategy(board, t_cc, topo, role="usb_cc")
        self.assertTrue(any("CC1" in w and "5.1kΩ" in w and "Rd" in w for w in spec.warnings), msg=str(spec.warnings))

        topo.pulldowns = {"CC1": {"resistor": "R5", "ohms": 5100.0, "value": "5.1k"}}
        spec_ok = local_strategy(board, t_cc, topo, role="usb_cc")
        self.assertEqual(spec_ok.warnings, [])

        topo.pulldowns = {"CC1": {"resistor": "R5", "ohms": 10000.0}}
        spec_bad = local_strategy(board, t_cc, topo, role="usb_cc")
        self.assertTrue(spec_bad.warnings)

    def test_other_roles_strategy_values(self):
        board, topo, _ = base_power_board()
        mk = lambda net, kind="ratline": SelectedTarget(kind=kind, net=net, start=(0, 0), end=(100, 0))
        sw = local_strategy(board, mk("SW"), topo, role="buck_sw")
        self.assertGreaterEqual(sw.min_width_mil, 35.0)
        self.assertTrue(any("FB" in w and "模拟" in w for w in sw.warnings))
        self.assertTrue(any("短" in p or "热环路" in p for p in sw.explain_points))

        gnd = local_strategy(board, mk("GND"), topo, role="gnd", current_ma=700)
        self.assertGreaterEqual(gnd.recommended_vias, 1)

        diff = local_strategy(board, mk("USB_DP"), topo, role="usb_diff")
        self.assertEqual(diff.min_width_mil, 10.0)
        self.assertEqual(diff.track_gap_mil, 8.0)
        self.assertTrue(any("等长" in p and "同层" in p for p in diff.explain_points))

        xtal = local_strategy(board, mk("XT"), topo, role="xtal")
        self.assertEqual(xtal.recommended_vias, 0)
        led = local_strategy(board, mk("LED1"), topo, role="led")
        self.assertTrue(8.0 <= led.min_width_mil <= 10.0)
        sig = local_strategy(board, mk("GPIO"), topo, role="signal")
        self.assertEqual(sig.min_width_mil, 10.0)


class _FakePlanner:
    def __init__(self, payload=None, exc=None, provider_name="fake-model"):
        self.payload = payload
        self.exc = exc
        self.provider_name = provider_name
        self.seen_context = None

    def propose(self, context):
        self.seen_context = context
        if self.exc is not None:
            raise self.exc
        return self.payload


class TestCoach(unittest.TestCase):
    def test_power_plan_visits_decoupling_cap(self):
        board, topo, target = base_power_board()
        plan = make_guidance_plan(board, target, topo)
        self.assertEqual(plan.net, "3V3")
        self.assertEqual(plan.role, "power")
        self.assertEqual(plan.role_label, "电源分配")
        self.assertTrue(plan.waypoints)
        self.assertAlmostEqual(plan.waypoints[0][0], 100.0, places=2)
        self.assertAlmostEqual(plan.waypoints[0][1], 0.0, places=2)
        # 推荐折线经过 C1 焊盘中心附近
        self.assertLess(dist_point_to_polyline((100.0, 0.0), plan.polyline), 2.0)
        # polyline 保留途经分段点
        self.assertTrue(any(math.hypot(x - 100.0, y - 0.0) < 1.0 for x, y in plan.polyline))
        self.assertAlmostEqual(plan.polyline[0][0], 0.0, places=2)
        self.assertAlmostEqual(plan.polyline[-1][0], 300.0, places=2)
        self.assertEqual(len(plan.checks), 4)
        self.assertGreaterEqual(len(plan.steps), 3)
        self.assertTrue(plan.steps[0].title.startswith("①"))
        for st in plan.steps:
            self.assertEqual(len(st.from_xy), 2)
            self.assertEqual(len(st.to_xy), 2)
        kinds = [p["kind"] for p in plan.target_pads]
        self.assertIn("decoupling", kinds)
        for p in plan.target_pads:
            for k in ("refdes", "number", "net", "x", "y", "kind"):
                self.assertIn(k, p)
        self.assertIn("\n", plan.explanation)

    def test_current_slider_increases_min_width(self):
        board, topo, target = base_power_board()
        p1 = make_guidance_plan(board, target, topo, params={"current_ma": 500})
        p2 = make_guidance_plan(board, target, topo, params={"current_ma": 2000})
        self.assertGreater(p2.min_width_mil, p1.min_width_mil)
        self.assertGreater(p2.recommended_width_mil, p1.recommended_width_mil)
        self.assertGreaterEqual(p2.recommended_width_mil, p2.min_width_mil)
        self.assertAlmostEqual(p2.recommended_width_mil % 5.0, 0.0, places=6)
        self.assertGreaterEqual(p2.recommended_width_mil, 8.0)

    def test_i2c_5v_warning_kept_local_and_with_llm(self):
        board, topo, _ = base_power_board()
        topo.pullups = {"SCL": {"resistor": "R77", "rail": "5V", "ohms": 4700.0}}
        topo.power_rails = {"5V": 5.0, "3V3": 3.3}
        target = SelectedTarget(kind="ratline", net="SCL", start=(0, 0), end=(200, 0))

        local_plan = make_guidance_plan(board, target, topo)
        self.assertTrue(any("R77" in c and "5V" in c for c in local_plan.cautions))

        fake = _FakePlanner(payload={"summary": "LLM 版 I2C 策略", "warnings": [], "explain_points": ["正常走线"]})
        llm_plan = make_guidance_plan(board, target, topo, llm_planner=fake)
        self.assertEqual(llm_plan.source, "llm:fake-model")
        self.assertEqual(llm_plan.summary, "LLM 版 I2C 策略")
        self.assertTrue(any("R77" in c and "5V" in c and "不耐" in c for c in llm_plan.cautions), msg=str(llm_plan.cautions))
        self.assertIn("R77", llm_plan.explanation)
        # context 契约键齐全
        for key in ("net", "role", "current_ma", "target", "pads", "allowed_via_refdes", "safety_warnings", "min_width_mil"):
            self.assertIn(key, fake.seen_context)

    def test_llm_exception_fallback(self):
        board, topo, target = base_power_board()
        fake = _FakePlanner(exc=RuntimeError("API timeout"))
        plan = Coach(llm_planner=fake).make_plan(board, target, topo)
        self.assertEqual(plan.source, "llm-fallback")
        self.assertIn("fallback_reason", plan.llm_meta)
        self.assertTrue(plan.llm_meta["fallback_reason"])
        self.assertTrue(plan.polyline)
        self.assertEqual(plan.min_width_mil, local_strategy(board, target, topo).min_width_mil)

    def test_llm_foreign_via_rejected_and_fallback(self):
        board, topo, target = base_power_board()
        board.components.append(make_comp("R_GND"))
        board.pads.append(make_pad("p_rg", "R_GND", "1", "GND", 150.0, -80.0))
        fake = _FakePlanner(payload={"summary": "绕过电阻", "via_refdes": ["R_GND"], "min_width_mil": 30})
        plan = Coach(llm_planner=fake).make_plan(board, target, topo)
        self.assertEqual(plan.source, "llm-fallback")
        self.assertIn("R_GND", plan.llm_meta["fallback_reason"])
        # 不会把 R_GND 作为途经点
        self.assertFalse(any(math.hypot(x - 150.0, y + 80.0) < 1.0 for x, y in plan.waypoints))

    def test_llm_non_dict_returns_fallback_no_crash(self):
        board, topo, target = base_power_board()
        for payload in (None, "not a json", ["via"], 42, True):
            with self.subTest(payload=payload):
                fake = _FakePlanner(payload=payload)
                plan = Coach(llm_planner=fake).make_plan(board, target, topo)
                self.assertEqual(plan.source, "llm-fallback")
                self.assertTrue(plan.llm_meta.get("fallback_reason"))
                self.assertTrue(len(plan.polyline) >= 2)

    def test_llm_callable_object_and_lambda_and_force_local(self):
        board, topo, target = base_power_board()

        class CallablePlanner:
            provider = "callable-prov"

            def __call__(self, ctx):
                return {"summary": "callable ok", "via_refdes": ["C1"], "min_width_mil": 32.0, "explain_points": ["p1"]}

        plan = make_guidance_plan(board, target, topo, llm_planner=CallablePlanner())
        self.assertEqual(plan.source, "llm:callable-prov")
        self.assertEqual(plan.min_width_mil, 32.0)
        self.assertEqual(plan.recommended_width_mil, 35.0)
        self.assertEqual(plan.summary, "callable ok")

        # 普通 lambda
        plan2 = Coach(llm_planner=lambda ctx: {"summary": "lambda ok"}).make_plan(board, target, topo)
        self.assertEqual(plan2.summary, "lambda ok")
        self.assertTrue(plan2.source.startswith("llm:"))

        # force_local 强制本地
        fake = _FakePlanner(exc=AssertionError("不应调用 LLM"))
        plan3 = Coach(llm_planner=fake).make_plan(board, target, topo, params={"force_local": True})
        self.assertEqual(plan3.source, "local-rules")
        self.assertIsNone(fake.seen_context)

    def test_usb_diff_secondary_path_and_explanation(self):
        board, topo, _ = base_power_board()
        topo.diff_pairs = [["USB_DP", "USB_DM"]]
        board.pads.append(make_pad("p_dp0", "J1", "1", "USB_DP", 0, 80))
        board.pads.append(make_pad("p_dp1", "U2", "5", "USB_DP", 300, 80))
        target = SelectedTarget(kind="ratline", net="USB_DP", start=(0, 80), end=(300, 80))
        plan = make_guidance_plan(board, target, topo)
        self.assertEqual(plan.role, "usb_diff")
        self.assertTrue(plan.secondary_paths)
        self.assertIn("示意", plan.explanation)
        self.assertIn("间距", plan.explanation)
        comp = plan.secondary_paths[0]
        d = math.hypot(comp[0][0] - plan.polyline[0][0], comp[0][1] - plan.polyline[0][1])
        self.assertAlmostEqual(d, plan.track_gap_mil + plan.recommended_width_mil, delta=1.5)

    def test_pad_target_goal_from_nearest_net_pad(self):
        board = BoardModel(
            bbox=(-100, -100, 400, 300),
            components=[make_comp("U1")],
            pads=[
                make_pad("p1", "U1", "1", "SIG", 20.0, 30.0),
                make_pad("p2", "U1", "2", "SIG", 180.0, 120.0),
                make_pad("p3", "U1", "3", "SIG", 30.0, 40.0),  # 更近
            ],
        )
        target = SelectedTarget(kind="pad", net="SIG", start=(20.0, 30.0), end=(0.0, 0.0), start_id="p1")
        plan = make_guidance_plan(board, target, None)
        self.assertAlmostEqual(plan.polyline[-1][0], 30.0, delta=1.0)
        self.assertAlmostEqual(plan.polyline[-1][1], 40.0, delta=1.0)


if __name__ == "__main__":
    import unittest
    unittest.main()
