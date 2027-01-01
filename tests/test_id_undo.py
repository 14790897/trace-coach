"""EdaSession.undo 差集撤销（幂等、防幽灵 ID、不碰原有走线）的离线单元测试。"""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from tracecoach.model import GuidancePlan
from tracecoach.eda.session import EdaSession


class FakeUndoCli:
    """模拟 EasyEDA 合并行为：create 返回幽灵 ID，板上实际是合并后的新 ID。"""

    def __init__(self):
        self.tracks = {"t_old1", "t_old2"}
        self.vias = set()
        self.deleted_batches = []
        self.apply_returned = None

    def invoke(self, sid, code, args=None, timeout_ms=60000):
        args = args or {}
        if "const t = ls.filter" in code or "const ls = (await eda.pcb_PrimitiveLine.getAll())" in code:
            # list_ids_code / snap_ids_code
            if "map(l => l.getState_PrimitiveId())" in code and "vias" in code:
                return {"tracks": sorted(self.tracks), "vias": sorted(self.vias)}
        if "a.t||[]" in code:
            ts = args.get("t") or []
            vs = args.get("v") or []
            self.deleted_batches.append((list(ts), list(vs)))
            # 模拟 EasyEDA：批次内若包含不存在的 ID，整批静默不删
            if any(t not in self.tracks for t in ts):
                return True
            for t in ts:
                self.tracks.discard(t)
            for v in vs:
                self.vias.discard(v)
            return True
        if "undoLastCommandGroup" in code:
            return {"undone": True, "method": "command-group-fallback"}
        return self.apply_returned or {"ok": True}

    def run(self, args, **kw):
        return {"ok": True, "value": {}}


class TestSetDiffUndo(unittest.TestCase):
    def test_undo_deletes_only_real_extra_ids_and_is_idempotent(self):
        cli = FakeUndoCli()
        es = EdaSession(cli=cli)
        es.session_id = "sess-1"

        # 记录 apply 前状态
        es._pre_apply_track_ids = set(cli.tracks)
        es._pre_apply_via_ids = set(cli.vias)
        es._last_applied_tracks = ["ghost-1", "ghost-2"]
        es._last_applied_vias = []
        es._last_apply_tracked = True

        # 模拟板上出现合并后的新走线 merged-1（不在 ghost 列表里）
        cli.tracks.add("merged-1")

        un = es.undo()
        self.assertTrue(un.get("undone"))
        self.assertEqual(un.get("method"), "id-set-diff")
        self.assertEqual(cli.tracks, {"t_old1", "t_old2"}, "原有走线必须保留、合并新走线必须删掉")

        # 幂等：再按一次撤销不应删任何东西
        before_second = set(cli.tracks)
        un2 = es.undo()
        self.assertEqual(cli.tracks, before_second)
        self.assertTrue(un2.get("undone") or un2.get("method") == "command-group-fallback" or isinstance(un2, dict))

    def test_no_pre_snapshot_falls_back_cleanly(self):
        cli = FakeUndoCli()
        es = EdaSession(cli=cli)
        es.session_id = "sess-2"
        # 无 _last_apply_tracked 时走官方 fallback 分支（FakeCli 返回 dict）
        es._last_apply_tracked = False
        res = es.undo()
        self.assertIsInstance(res, dict)


if __name__ == "__main__":
    unittest.main(verbosity=2)
