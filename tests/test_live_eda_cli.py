import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

import hashlib
import math
import shutil
import tempfile
import unittest

from tracecoach.model import GuidancePlan, GuidanceStep, KeepoutZone, SelectedTarget
from tracecoach.eda.cli_client import LcedaCli
from tracecoach.eda.session import EdaSession

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FIXTURE_DIR = os.path.join(PROJECT_ROOT, "examples", "fixtures", "sensor_node_good")


def _find_fixture_eprj3():
    if not os.path.isdir(FIXTURE_DIR):
        return None
    matches = []
    for root, dirs, files in os.walk(FIXTURE_DIR):
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d != "__pycache__")
        for f in sorted(files):
            if f.lower().endswith(".eprj3") and os.path.isfile(os.path.join(root, f)):
                matches.append(os.path.join(root, f))
    if not matches:
        return None
    # 优先 fixture 根目录直属的 .eprj3 索引文件
    matches.sort(key=lambda p: (os.path.dirname(os.path.abspath(p)) != os.path.abspath(FIXTURE_DIR), len(p)))
    return matches[0]


def _hash_tree(root_dir):
    digests = {}
    if not os.path.isdir(root_dir):
        return digests
    for r, dirs, files in os.walk(root_dir):
        dirs[:] = sorted(d for d in dirs if d not in ("__pycache__", ".git"))
        for f in sorted(files):
            p = os.path.join(r, f)
            rel = os.path.relpath(p, root_dir)
            h = hashlib.sha256()
            with open(p, "rb") as fh:
                for chunk in iter(lambda: fh.read(65536), b""):
                    h.update(chunk)
            digests[rel] = h.hexdigest()
    return digests


class TestLiveEdaCli(unittest.TestCase):
    """在线集成测试：仅在 TRACECOACH_LIVE_EDA=1、fixture 就绪且 doctor ok 时运行。

    全程只打开复制到临时目录的 fixture 副本，并在结束时只关闭自己创建的 session。
    """

    cli = None
    session = None
    tmp_dir = None
    board = None
    target = None
    plan = None
    hashes_before = None
    chosen_eprj3 = None

    @classmethod
    def setUpClass(cls):
        if os.environ.get("TRACECOACH_LIVE_EDA") != "1":
            raise unittest.SkipTest("未设置 TRACECOACH_LIVE_EDA=1，跳过在线嘉立创测试")

        eprj3 = _find_fixture_eprj3()
        if not eprj3:
            raise unittest.SkipTest("examples/fixtures/sensor_node_good 下未找到 .eprj3 工程文件")
        cls.chosen_eprj3 = eprj3

        try:
            cli = LcedaCli()
            doc = cli.doctor()
        except Exception as exc:
            raise unittest.SkipTest(f"lceda-pro doctor 不可用: {exc}")
        if not isinstance(doc, dict) or not doc.get("ok") or doc.get("connected") is False:
            raise unittest.SkipTest(f"lceda-pro doctor 未连接: {doc}")
        cls.cli = cli

        cls.hashes_before = _hash_tree(FIXTURE_DIR)
        cls.tmp_dir = tempfile.mkdtemp(prefix="tc_live_fixture_")
        copied_root = os.path.join(cls.tmp_dir, "sensor_node_good")
        try:
            shutil.copytree(FIXTURE_DIR, copied_root)
            rel = os.path.relpath(eprj3, FIXTURE_DIR)
            copied_eprj3 = os.path.join(copied_root, rel)
            self_eprj3 = os.path.abspath(copied_eprj3)

            # 依次尝试默认模式 / offline / half_offline 打开临时副本；失败会话立即关闭不留残留
            last_exc = None
            for m in (None, "offline", "half_offline"):
                s = EdaSession(cli=cli)
                try:
                    s.open(self_eprj3, headless=True, mode=m)
                    s.ensure_ready()
                    cls.session = s
                    break
                except Exception as exc:
                    last_exc = exc
                    try:
                        s.close()
                    except Exception:
                        pass
            if cls.session is None:
                raise RuntimeError(f"临时 fixture 工程打开/就绪失败（已清理自开会话）: {last_exc}")
        except Exception:
            cls._cleanup_all()
            raise

    @classmethod
    def _cleanup_all(cls):
        if cls.session is not None:
            try:
                cls.session.close()
            except Exception:
                pass
            cls.session = None
        if cls.cli is not None:
            for sid in list(getattr(cls.cli, "created_session_ids", set())):
                try:
                    cls.cli.close_session(sid, destroy=True, force=True)
                except Exception:
                    pass
        if cls.tmp_dir and os.path.isdir(cls.tmp_dir):
            shutil.rmtree(cls.tmp_dir, ignore_errors=True)
        cls.tmp_dir = None

    @classmethod
    def tearDownClass(cls):
        cls._cleanup_all()

    def _require_running(self):
        if self.session is None or not self.session.session_id:
            self.skipTest("前序步骤未建立可用会话（或已关闭），跳过后续依赖步骤")

    def test_01_snapshot_and_select_3v3_ratline(self):
        self._require_running()
        board = self.session.snapshot()
        self.assertGreater(len(board.pads), 0, "snapshot 应包含焊盘")
        self.assertGreater(len(board.ratslines), 0, "snapshot 应包含飞线")
        self.assertIsInstance(board.bbox, tuple)
        type(self).board = board

        def is_3v3_net(net):
            u = str(net or "").upper().replace("_", "").replace(" ", "")
            return ("3V3" in u) or ("3.3" in u) or u in ("VCC", "VDD", "+3V3")

        candidates = [r for r in board.ratslines if is_3v3_net(r.net)]
        r = candidates[0] if candidates else board.ratslines[0]
        t = self.session.selection(ratline_id=r.primitive_id)
        self.assertEqual(t.kind, "ratline")
        self.assertEqual(t.net, r.net)
        self.assertIsInstance(t.start, tuple)
        self.assertIsInstance(t.end, tuple)
        type(self).target = t

        # 额外验证 near 与 net 查询方式
        near_t = self.session.selection(near=r.start)
        self.assertIsInstance(near_t, SelectedTarget)
        net_t = self.session.selection(net=r.net)
        self.assertIsInstance(net_t, SelectedTarget)
        self.assertEqual(net_t.net, r.net)

        # 事件推送注册/注销冒烟测试（不依赖外部 server 接收）
        reg = self.session.start_event_push(port=59983, token="live-test-token")
        self.assertIsInstance(reg, dict)
        self.session.stop_event_push()

        # 构造最小 GuidancePlan
        sx, sy = t.start
        ex, ey = t.end
        if math.hypot(ex - sx, ey - sy) < 10:
            ex, ey = sx + 200.0, sy
        mx, my = (sx + ex) / 2.0, (sy + ey) / 2.0
        plan = GuidancePlan(
            target=t,
            net=t.net or r.net,
            role="power",
            role_label="电源去耦",
            summary="最小测试指导方案",
            min_width_mil=20.0,
            recommended_width_mil=20.0,
            layer=1,
            polyline=[(sx, sy), (mx, my), (ex, ey)],
            steps=[
                GuidanceStep(order=1, title="1 先去耦电容", from_xy=(sx, sy), to_xy=(mx, my)),
                GuidanceStep(order=2, title="2 接入负载端", from_xy=(mx, my), to_xy=(ex, ey)),
            ],
            avoid_zones=[KeepoutZone(name="测试禁走", x1=min(sx, ex) - 40, y1=min(sy, ey) - 120, x2=min(sx, ex), y2=min(sy, ey) - 60, reason="test")],
        )
        type(self).plan = plan

    def test_02_show_plan_capture_png_and_clear_overlay(self):
        self._require_running()
        self.assertIsNotNone(self.plan)
        res = self.session.show_plan(self.plan)
        self.assertTrue(res.get("netlistUnchanged"), f"叠加绘制不应改变网表: {res}")
        self.assertGreater(res.get("polyCount", 0), 0)

        png_path = os.path.join(self.tmp_dir, "live_plan_overlay.png")
        out_path = self.session.capture_png(png_path)
        size = os.path.getsize(out_path)
        self.assertGreater(size, 10 * 1024, f"截图应大于 10KB，实际 {size}")

        clr = self.session.clear_overlay()
        self.assertEqual(clr.get("remainingTracked"), 0)

    def test_03_coach_extra_integration_if_available(self):
        self._require_running()
        try:
            from tracecoach.guidance import make_guidance_plan
            from tracecoach.guidance import Coach  # noqa: F401
        except Exception as exc:
            self.skipTest(f"guidance Coach 尚不可导入: {exc}")

        coach_plan = make_guidance_plan(self.board, self.target, params={"force_local": True})
        self.assertIsInstance(coach_plan, GuidancePlan)
        res = self.session.show_plan(coach_plan)
        self.assertTrue(res.get("netlistUnchanged"), "Coach 方案叠加不应改变网表")
        self.session.clear_overlay()

    def test_04_apply_plan_snapshot_undo_tracks(self):
        self._require_running()
        self.assertIsNotNone(self.plan)

        before = self.session.snapshot()
        tracks_before = len(before.tracks)

        ap = self.session.apply_plan(self.plan, save=False)
        self.assertGreater(ap.get("appliedCount", 0), 0, f"apply_plan appliedCount 应 >0: {ap}")
        self.assertTrue(ap.get("committed"), "apply_plan 应提交命令组")

        after = self.session.snapshot()
        tracks_after = len(after.tracks)
        self.assertGreater(tracks_after, tracks_before, f"落铜后走线段数应增加: {tracks_before} -> {tracks_after}")

        un = self.session.undo()
        self.assertTrue(un.get("undone"), f"undo 应成功: {un}")

        reverted = self.session.snapshot()
        tracks_reverted = len(reverted.tracks)
        self.assertLess(tracks_reverted, tracks_after, f"undo 后走线段数应回落: {tracks_after} -> {tracks_reverted}")

    def test_05_close_session_not_alive_user_guard_and_fixture_untouched(self):
        self._require_running()
        sid = self.session.session_id
        ok = self.session.close()
        self.assertTrue(ok)
        self.assertIsNone(self.session.session_id)

        sessions = self.cli.list_sessions()
        still_alive = [s for s in sessions if s.get("sessionId") == sid and s.get("status") == "alive"]
        self.assertEqual(still_alive, [], "close 后本 session 不应仍在 alive 列表")

        # 安全护栏在线验证：绝不关闭 origin=user 会话，也不关闭其它非本实例创建的 cli 会话
        for s in sessions:
            if s.get("status") != "alive":
                continue
            other_sid = s.get("sessionId")
            if other_sid == sid:
                continue
            if s.get("origin") == "user":
                self.assertFalse(self.cli.close_session(other_sid, force=False))
                self.assertFalse(self.cli.close_session(other_sid, force=True))
            elif other_sid not in self.cli.created_session_ids:
                self.assertFalse(self.cli.close_session(other_sid, force=False))

        after_sessions = self.cli.list_sessions()
        for s in sessions:
            if s.get("status") == "alive" and s.get("origin") == "user":
                matched = [x for x in after_sessions if x.get("sessionId") == s.get("sessionId")]
                self.assertTrue(matched and matched[0].get("status") == "alive", "用户会话必须保持存活未被触碰")

        # 原 fixture 绝不能被改动（sha256 全树比对）
        self.assertEqual(_hash_tree(FIXTURE_DIR), self.hashes_before, "原始 fixture 文件哈希发生变化！")


if __name__ == '__main__':
    import unittest
    unittest.main()
