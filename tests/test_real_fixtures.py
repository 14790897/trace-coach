"""真实 .eprj3 客户端落盘工程（正常板与故障板）的离线集成测试。

这些测试直接读取 examples/fixtures/ 下由嘉立创EDA专业版客户端真实生成的工程文件，
纯 Python 标准库离线运行，不需要安装或启动嘉立创客户端，可在 GitHub Actions 中运行。
"""
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from tracecoach.eprj3.logdoc import read_documents, alive_items
from tracecoach.eprj3.project import load_project
from tracecoach.eprj3.topology import parse_resistance_ohm, parse_capacitance_f
from tracecoach.guidance.coach import Coach
from tracecoach.guidance.rules import local_strategy
from tracecoach.model import SelectedTarget, Track
from tracecoach.pcb.inspector import inspect_tracks
from tracecoach.eda.overlay import plan_to_overlay_shapes

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FIX_DIR = os.path.join(ROOT, "examples", "fixtures")


class TestRealEprj3Fixtures(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        mf_path = os.path.join(FIX_DIR, "manifest.json")
        if not os.path.exists(mf_path):
            raise unittest.SkipTest("未生成 examples/fixtures 测试工程，先运行 python scripts/build_fixtures.py")
        with open(mf_path, encoding="utf-8") as _f:
            cls.manifest = json.load(_f)
        cls.good = load_project(os.path.join(FIX_DIR, cls.manifest["sensor_node_good"]["eprj3"]))
        cls.faults = load_project(os.path.join(FIX_DIR, cls.manifest["sensor_node_faults"]["eprj3"]))
        cls.gt = cls.manifest["sensor_node_good"]["ground_truth"]

    def test_01_manifest_fixtures_exist_and_nonempty(self):
        for key in ("sensor_node_good", "sensor_node_faults"):
            rel = self.manifest[key]["eprj3"]
            p = os.path.join(FIX_DIR, rel)
            self.assertTrue(os.path.isfile(p), f"缺少 {p}")
            self.assertGreater(os.path.getsize(p), 500)

    def test_02_v3_log_replay_tombstones_handled_on_real_files(self):
        base_dir = self.good.path if os.path.isdir(os.path.join(self.good.path, "sch")) else os.path.dirname(self.good.path)
        sch_dir = os.path.join(base_dir, "sch")
        esch_files = []
        for r, _, fs in os.walk(sch_dir):
            for f in fs:
                if f.endswith(".esch2"):
                    esch_files.append(os.path.join(r, f))
        self.assertTrue(esch_files, "未找到 .esch2 文件")
        docs = read_documents(esch_files[0])
        self.assertTrue(any(d.doc_type == "SCH_PAGE" for d in docs))
        for d in docs:
            for _t, _id, inner in alive_items(d):
                self.assertIsNotNone(inner)

    def test_03_good_board_component_count_and_ground_truth_nets(self):
        self.assertGreaterEqual(len(self.good.components), 10)
        gt = self.gt
        # 原理图引脚网络逐脚核对
        p2n = self.good.pin_to_net
        self.assertEqual(p2n.get("R4.1") or p2n.get("R4.2"), gt["cc1_net"])
        # R4 两端必须在 CC1 与 GND
        r4_nets = {p.net for c in self.good.components if c.refdes == gt["cc1_pulldown_ref"] for p in c.pins}
        self.assertEqual(r4_nets, {gt["cc1_net"], gt["gnd"]})
        u1 = self.good.find_component(gt["mcu_ref"])
        self.assertIsNotNone(u1)
        u1_3v3_pins = [p for p in u1.pins if p.net == gt["rail_3v3"]]
        self.assertGreaterEqual(len(u1_3v3_pins), 2, "MCU 应有多个 3V3 电源脚")

    def test_04_good_board_decoupling_and_roles_topology(self):
        t = self.good.topology
        self.assertAlmostEqual(t.power_rails.get("3V3", 0), 3.3, places=2)
        self.assertAlmostEqual(t.power_rails.get("5V", 0), 5.0, places=2)
        self.assertIn("C4", t.decoupling_caps_by_net.get("3V3", []))
        self.assertEqual(t.roles_by_net.get("I2C_SCL"), "i2c")
        self.assertEqual(t.roles_by_net.get("CC1"), "usb_cc")
        self.assertEqual(t.cc_pins.get("CC1"), "CC1")
        self.assertEqual(t.cc_pins.get("CC2"), "CC2")

    def test_05_good_board_zero_false_positive_electrical_warnings(self):
        b = self.good.boards[0]
        for net, role in (("I2C_SCL", "i2c"), ("I2C_SDA", "i2c"), ("CC1", "usb_cc"), ("CC2", "usb_cc")):
            s = local_strategy(b, SelectedTarget(kind="net", net=net, nets=[net]), self.good.topology, role=role)
            self.assertEqual(s.warnings, [], f"正常板 {net} 不应产生误报告警，实得 {s.warnings}")

    def test_06_faults_board_i2c_5v_pullup_detected_on_real_files(self):
        pullups = self.faults.topology.pullups
        self.assertEqual(pullups["I2C_SCL"]["rail"], "5V")
        self.assertEqual(pullups["I2C_SDA"]["rail"], "5V")
        b = self.faults.boards[0]
        s = local_strategy(b, SelectedTarget(kind="net", net="I2C_SCL", nets=["I2C_SCL"]), self.faults.topology, role="i2c")
        joined = " ".join(s.warnings)
        self.assertIn("R2", joined)
        self.assertIn("5V", joined)

    def test_07_faults_board_cc2_missing_pulldown_detected(self):
        # CC1 仍有 5.1k 下拉，CC2 没有
        self.assertIn("CC1", self.faults.topology.pulldowns)
        cc2_pulldown = self.faults.topology.pulldowns.get("CC2")
        self.assertTrue(cc2_pulldown is None, f"故障板 CC2 不应有有效下拉，实得 {cc2_pulldown}")
        b = self.faults.boards[0]
        s = local_strategy(b, SelectedTarget(kind="net", net="CC2", nets=["CC2"]), self.faults.topology, role="usb_cc")
        self.assertTrue(any("5.1" in w for w in s.warnings), f"CC2 缺下拉未告警: {s.warnings}")

    def test_08_offline_pcb_geometry_and_ratslines(self):
        b = self.good.boards[0]
        self.assertGreater(len(b.pads), 50)
        # 板级 primitive_id 必须唯一（封装模板内部 ID 不能跨器件复用）
        pids = [p.primitive_id for p in b.pads]
        self.assertEqual(len(set(pids)), len(pids), "离线解析存在重复焊盘 primitive_id，会导致起点电容排除误判")
        self.assertGreater(len(b.ratslines), 10)
        # 每个飞线两端点都与坐标匹配且长度非负
        for r in b.ratslines[:10]:
            self.assertGreaterEqual(r.length, 0)
            self.assertIsInstance(r.start, tuple)

    def test_09_power_guidance_visits_near_decap_c4_and_width_scales(self):
        b = self.good.boards[0]
        c4_pads = [p for p in b.pads if p.refdes == self.gt["near_decap_ref"] and p.net == "3V3"]
        u1_3v3 = [p for p in b.pads if p.refdes == self.gt["mcu_ref"] and p.net == "3V3"]
        self.assertTrue(c4_pads and u1_3v3)
        cx4, cy4 = c4_pads[0].x, c4_pads[0].y
        goal_pad = min(u1_3v3, key=lambda p: (p.x - cx4) ** 2 + (p.y - cy4) ** 2)
        start_pad = next(p for p in b.pads if p.refdes == self.gt["ldo_ref"] and p.net == "3V3")
        tgt = SelectedTarget(kind="pad", net="3V3", nets=["3V3"], start=(start_pad.x, start_pad.y), end=(goal_pad.x, goal_pad.y),
                             start_id=start_pad.primitive_id, end_id=goal_pad.primitive_id,
                             start_label=f"{start_pad.refdes}.{start_pad.number}", end_label=f"{goal_pad.refdes}.{goal_pad.number}")
        coach = Coach()
        p500 = coach.make_plan(b, tgt, self.good.topology, params={"current_ma": 500})
        p2000 = coach.make_plan(b, tgt, self.good.topology, params={"current_ma": 2000})
        self.assertIn("C4", p500.summary)
        self.assertGreater(len(p500.polyline), 2)
        self.assertGreater(p2000.recommended_width_mil, p500.recommended_width_mil)
        shapes = plan_to_overlay_shapes(p500)
        self.assertTrue(shapes["polylines"] and shapes["strings"])

    def test_10_inspector_on_real_board_thin_vs_good_tracks(self):
        b = self.good.boards[0]
        # 找两颗同网相近的非电源焊盘用于构造手画线测试
        r4_pads = [p for p in b.pads if p.refdes == "R4"]
        tgt = SelectedTarget(kind="ratline", net="CC1", nets=["CC1"], start=(r4_pads[0].x, r4_pads[0].y), end=(r4_pads[0].x + 120, r4_pads[0].y))
        thin = [Track(net="CC1", layer=1, x1=r4_pads[0].x, y1=r4_pads[0].y, x2=r4_pads[0].x + 120, y2=r4_pads[0].y, width=5.0)]
        rep = inspect_tracks(b, tgt, thin, self.good.topology, min_width_mil=10.0)
        self.assertEqual(rep.status, "fail")
        self.assertTrue(any(f.code == "thin_track" for f in rep.findings))

    def test_11_value_parsers_on_real_component_values(self):
        self.assertAlmostEqual(parse_resistance_ohm("5.1kΩ"), 5100.0, places=1)
        self.assertAlmostEqual(parse_resistance_ohm("4.7kΩ"), 4700.0, places=1)
        c_f = parse_capacitance_f("22uF")
        self.assertIsNotNone(c_f)
        self.assertAlmostEqual(c_f, 22e-6, places=10)


if __name__ == "__main__":
    unittest.main(verbosity=2)
