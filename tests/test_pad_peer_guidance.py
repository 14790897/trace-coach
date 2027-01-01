"""单引脚/焊盘被选中时自动解析同网飞线对端的回归测试。"""
from __future__ import annotations

import math
import os
import unittest

from tracecoach.eprj3.project import load_project
from tracecoach.guidance.coach import Coach
from tracecoach.model import SelectedTarget
from tracecoach.ui.server import CoachApp

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
GOOD_FIXTURE = os.path.join(ROOT, "examples", "fixtures", "sensor_node_good")


def poly_len(pts):
    return sum(math.hypot(pts[i + 1][0] - pts[i][0], pts[i + 1][1] - pts[i][1]) for i in range(len(pts) - 1))


class TestPadPeerGuidance(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pm = load_project(GOOD_FIXTURE)
        cls.board = cls.pm.boards[0]

    def _pad(self, refdes, net):
        for p in self.board.pads:
            if p.refdes == refdes and p.net == net:
                return p
        self.fail(f"pad {refdes} on {net} not found in fixture")

    def test_single_pad_resolves_ratline_peer(self):
        p = self._pad("R2", "I2C_SCL")
        t = SelectedTarget(
            kind="pad", net="I2C_SCL", nets=["I2C_SCL"],
            start=(p.x, p.y), end=(p.x, p.y), start_id=p.primitive_id, end_id=p.primitive_id,
            start_label="R2.1", end_label="R2.1",
        )
        plan = Coach().make_plan(self.board, t, self.pm.topology, params={"current_ma": 100})
        self.assertEqual(plan.target.start_label, "R2.1")
        self.assertNotEqual(plan.target.end_label, "R2.1")
        self.assertGreater(poly_len(plan.polyline), 150.0)
        self.assertTrue(any("U1.42" in s.title or "U1.42" in s.detail for s in plan.steps), [s.title for s in plan.steps])

    def test_component_single_point_also_resolves(self):
        p = self._pad("C3", "3V3")
        t = SelectedTarget(
            kind="component", net="3V3", nets=["3V3"],
            start=(p.x, p.y), end=(p.x, p.y), start_id=p.primitive_id,
            start_label="C3", end_label="C3",
        )
        plan = Coach().make_plan(self.board, t, self.pm.topology, params={"current_ma": 500})
        self.assertNotEqual(plan.target.end_label, "C3")
        self.assertGreater(poly_len(plan.polyline), 50.0)

    def test_ratline_target_unchanged(self):
        r = next(r for r in self.board.ratslines if r.net == "I2C_SCL" and r.length > 100)
        t = SelectedTarget(
            kind="ratline", net=r.net, nets=[r.net],
            start=r.start, end=r.end, start_id=r.start_id, end_id=r.end_id,
            start_label=r.start_label, end_label=r.end_label,
        )
        plan = Coach().make_plan(self.board, t, self.pm.topology)
        self.assertEqual(plan.target.start_label, r.start_label)
        self.assertEqual(plan.target.end_label, r.end_label)

    def test_offline_app_target_syncs_with_plan(self):
        p = self._pad("R2", "I2C_SCL")
        app = CoachApp(GOOD_FIXTURE, offline_only=True)
        try:
            st = app.select_target(kind="pad", net="I2C_SCL", start=(p.x, p.y), end=(p.x, p.y))
            t_dict = st["target"]
            end_lbl = t_dict.get("end_label")
            self.assertNotEqual(end_lbl, t_dict.get("start_label"))
            self.assertEqual(app.target.end_label, app.plan.target.end_label)
            self.assertGreater(poly_len(app.plan.polyline), 150.0)
        finally:
            app.close()


if __name__ == "__main__":
    unittest.main()
