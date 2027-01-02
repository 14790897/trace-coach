"""TraceCoach 本地交互指导窗口后端（纯 Python 3.10+ 标准库）。

包含：
- ``CoachApp``：与 HTTP 解耦的业务编排类，支持 ``offline``（纯离线 + 虚拟 tracks）与
  ``live``（嘉立创 EdaSession + 临时副本沙箱）两种模式，对前端暴露一致的状态结构。
- ``create_http_server`` / ``run_server`` / ``main``：多线程本地 HTTP 服务，提供静态页面、
  JSON REST 路由、SVG 快照与 live 模式实时画布截图接口，以及 ``/api/eda-event`` 事件推送接收端。

安全约定：
- 开发/测试默认离线；live 模式默认先把 ``.eprj3`` 工程目录复制到系统临时目录再打开，绝不动用户原工程。
- 事件推送 token 校验、静态目录 realpath 防穿越、API 参数类型校验，异常统一转 JSON 而不崩溃服务。
"""
from __future__ import annotations

import argparse
import dataclasses
import html
import json
import math
import os
import secrets
import shutil
import sys
import tempfile
import threading
import time
import traceback
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Optional

# 兼容直接 `python src/tracecoach/ui/server.py ...` 运行（把 src/ 加入导入路径）
if __package__ in (None, "") or not __package__:
    _src_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    if _src_root not in sys.path:
        sys.path.insert(0, _src_root)

from tracecoach.cli_helpers import (
    pad_label,
    pick_default_ratline,
    ratline_to_summary,
    target_for_net,
    target_from_ratline,
)
from tracecoach.eprj3.project import load_project
from tracecoach.guidance.coach import Coach
from tracecoach.llm.planner import LLMStrategyPlanner
from tracecoach.llm.providers import make_provider
from tracecoach.model import (
    BoardModel,
    InspectReport,
    SelectedTarget,
    Track,
    to_plain,
)
from tracecoach.pcb.current import estimate_net_current_ma, trace_width_for_current
from tracecoach.pcb.inspector import inspect_tracks
from tracecoach.pcb.roles import classify_net
from tracecoach.pcb.router import plan_route, point_to_segment_dist

STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")

ALLOWED_TARGET_KINDS = {"ratline", "pad", "track", "component", "net"}

MIME_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml; charset=utf-8",
    ".png": "image/png",
    ".ico": "image/x-icon",
}

SIM_TRACK_JS = """
const a = __CLI__.args || {};
const out = [];
for (const s of (a.segs || [])) {
  try {
    const l = await eda.pcb_PrimitiveLine.create(a.net, a.layer || 1, s[0], s[1], s[2], s[3], a.width, false);
    if (l) out.push(l.getState_PrimitiveId());
  } catch (e) {}
}
return out;
"""

DELETE_TRACKS_JS = """
const a = __CLI__.args || {};
const ids = Array.isArray(a.ids) ? a.ids : [];
if (ids.length) {
  try { await eda.pcb_PrimitiveLine.delete(ids); } catch (e) {}
}
return ids;
"""


def _norm_point(v: Any, name: str = "point") -> tuple[float, float]:
    if isinstance(v, dict):
        x, y = v.get("x"), v.get("y")
    elif isinstance(v, (list, tuple)) and len(v) >= 2:
        x, y = v[0], v[1]
    else:
        raise ValueError(f"参数 {name} 必须是 [x, y] 或 {{'x','y'}} 坐标，收到 {v!r}")
    try:
        fx, fy = float(x), float(y)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"参数 {name} 坐标必须是数字，收到 {v!r}") from exc
    if not math.isfinite(fx) or not math.isfinite(fy):
        raise ValueError(f"参数 {name} 坐标必须是有限数值")
    return (fx, fy)


def _positive_float(v: Any, name: str) -> float:
    if isinstance(v, bool) or not isinstance(v, (int, float, str)):
        raise ValueError(f"参数 {name} 必须是正数，收到 {v!r}")
    try:
        f = float(v)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"参数 {name} 必须是正数，收到 {v!r}") from exc
    if not math.isfinite(f) or f <= 0:
        raise ValueError(f"参数 {name} 必须为正数，收到 {v!r}")
    return f


def _fmt_xy(pt: Any) -> str:
    try:
        return f"({float(pt[0]):.0f}, {float(pt[1]):.0f})"
    except (TypeError, ValueError, IndexError):
        return "(0, 0)"


class CoachApp:
    """TraceCoach 业务编排核心（线程安全；与 HTTP 传输解耦，便于单元测试）。"""

    def __init__(
        self,
        project_path: str,
        offline_only: bool = True,
        headless: bool = True,
        in_place: bool = False,
        token: str | None = None,
    ) -> None:
        if not project_path or not str(project_path).strip():
            raise ValueError("project_path 不能为空")
        self.project_path = str(project_path)
        self.offline_only = bool(offline_only)
        self.headless = bool(headless)
        self.in_place = bool(in_place)
        self._token_explicit = bool(token is not None and str(token).strip())
        self.token = str(token) if token is not None else secrets.token_urlsafe(16)
        self.auto_follow = True

        self._lock = threading.RLock()
        self._started = False
        self.project = None
        self.topology = None
        self.es = None
        self.live_board: Optional[BoardModel] = None
        self.fallback_reason = ""

        self.target: Optional[SelectedTarget] = None
        self.plan = None
        self.report: Optional[InspectReport] = None
        self.current_ma: Optional[float] = None
        self._user_prompt: Optional[str] = None
        self._guide_params: dict[str, Any] = {}

        self._virtual_tracks: list[Track] = []
        self._track_undo_stack: list[list[Track]] = []
        self._sim_track_ids: list[str] = []
        self._batch_seq = 0

        self._event_queue: list[dict[str, Any]] = []
        self._cooldown_until = 0.0
        self._last_poll_read_ts = 0.0
        self._last_selected_ids_sig: tuple[str, ...] | None = None

        self._tmp_dir: Optional[str] = None
        self._shot_dir: Optional[str] = None
        self._view_version = 1
        self._overlay_visible = True
        self.last_receipt: Optional[dict[str, Any]] = None
        self.event_push_enabled = False
        self.logs: list[str] = []

    # ------------------------------------------------------------------
    # 基础属性与生命周期
    # ------------------------------------------------------------------
    @property
    def mode(self) -> str:
        return "offline" if self.offline_only else "live"

    def _log(self, msg: str) -> None:
        ts = time.strftime("%H:%M:%S")
        line = f"[{ts}] {msg}"
        self.logs.append(line)
        if len(self.logs) > 120:
            self.logs = self.logs[-120:]

    def _bump_view(self) -> None:
        self._view_version += 1

    def _touch_cooldown(self, seconds: float = 3.0) -> None:
        self._cooldown_until = time.time() + seconds

    def _ensure_started(self) -> None:
        with self._lock:
            if not self._started or self.project is None:
                self.start_session()

    def _require_live(self, action: str) -> None:
        if self.offline_only:
            raise ValueError(f"「{action}」仅在 live 模式可用；当前为离线演示模式（未连接 EDA 画布）")
        if self.es is None or not getattr(self.es, "session_id", None):
            raise ValueError(f"「{action}」失败：嘉立创 EDA 会话尚未打开")

    def start_session(self) -> dict:
        """初始化离线工程与拓扑；live 模式复制临时副本并打开 EdaSession 与 ensure_ready。"""
        with self._lock:
            if self._started and self.project is not None:
                return self.get_state()

            pm = load_project(self.project_path, include_pcb=True, compute_ratslines=True)
            if not pm.boards:
                raise ValueError(f"工程 {pm.name}（{pm.path}）未解析到 PCB 板，TraceCoach 需要 PCB 几何")
            self.project = pm
            self.topology = pm.topology
            base_board = pm.boards[0]
            self._virtual_tracks = [Track(**dataclasses.asdict(t)) for t in base_board.tracks]
            self._track_undo_stack = []

            self._log(
                f"离线解析完成：工程 {pm.name}，器件 {len(pm.components)} 个，网络 {len(pm.nets)} 个，"
                f"初始焊盘 {len(base_board.pads)}、走线 {len(base_board.tracks)}、飞线 {len(base_board.ratslines)}"
            )

            if not self.offline_only:
                from tracecoach.eda.session import EdaSession

                live_proj = self._prepare_live_project_copy(pm)
                es = EdaSession()
                es.open(live_proj, headless=self.headless, mode=None)
                es.ensure_ready()
                self.es = es
                self.live_board = es.snapshot()
                self._log(
                    f"live 会话已就绪（{'原工程直开 in_place' if self.in_place else '临时副本沙箱，原工程不受影响'}），"
                    f"实时走线 {len(self.live_board.tracks)}、实时飞线 {len(self.live_board.ratslines)}"
                )
            else:
                self._log("运行于离线演示模式：未连接 EDA 画布，落铜/撤销仅作用于虚拟 tracks。")

            self._started = True
            board = self._geom_board()
            t = self._default_target_for_board(board)
            self.target = t
            self.plan = self._build_plan()
            self._overlay_visible = True
            if not self.offline_only and self.es is not None:
                try:
                    self.last_receipt = self.es.show_plan(self.plan)
                except Exception as exc:
                    self.last_receipt = {"ok": False, "error": str(exc)}
                    self._log(f"初始画布叠加绘制告警：{exc}")
                self._touch_cooldown(4.0)
            return self.get_state()

    def _prepare_live_project_copy(self, pm) -> str:
        idx_file = (pm.meta or {}).get("eprj3_file") or self.project_path
        if self.in_place:
            self._log("警告：in_place=True，live 会话将直接打开原工程路径（已显式确认）")
            return idx_file

        root_dir = os.path.abspath(pm.path) if os.path.isdir(pm.path) else os.path.dirname(os.path.abspath(idx_file))
        parent_tmp = tempfile.mkdtemp(prefix="tracecoach_live_")
        dst_root = os.path.join(parent_tmp, os.path.basename(root_dir.rstrip(os.sep)) or "project")
        shutil.copytree(
            root_dir,
            dst_root,
            ignore=shutil.ignore_patterns("__pycache__", ".git", "*.tmp", ".DS_Store"),
        )
        self._tmp_dir = parent_tmp
        cand = os.path.join(dst_root, os.path.basename(idx_file))
        if os.path.isfile(cand):
            return cand
        for name in sorted(os.listdir(dst_root)):
            if name.lower().endswith(".eprj3"):
                return os.path.join(dst_root, name)
        raise FileNotFoundError(f"临时副本目录 {dst_root} 中未找到 .eprj3 索引文件")

    def start_event_push(self, port: int) -> bool:
        """live 模式下向嘉立创注册画布事件推送（失败只记录日志，不影响主功能）。"""
        with self._lock:
            if self.offline_only or self.es is None:
                return False
            try:
                self.es.start_event_push(int(port), self.token or "")
                self.event_push_enabled = True
                self._log(f"已启用画布事件推送（127.0.0.1:{int(port)}/api/eda-event）")
                return True
            except Exception as exc:
                self.event_push_enabled = False
                self._log(f"画布事件推送注册未成功（不影响轮询兜底）：{exc}")
                return False

    def close(self) -> bool:
        with self._lock:
            ok = True
            if self.es is not None:
                try:
                    # 先清理可能残留的模拟细铜线（只删本进程记录的 ID）
                    if self._sim_track_ids and getattr(self.es, "session_id", None):
                        try:
                            self.es.cli.invoke(
                                self.es.session_id, DELETE_TRACKS_JS,
                                args={"ids": list(self._sim_track_ids)}, timeout_ms=20000,
                            )
                        except Exception:
                            pass
                        self._sim_track_ids = []
                    self.es.close()
                except Exception:
                    ok = False
                self.es = None
            for attr in ("_tmp_dir", "_shot_dir"):
                d = getattr(self, attr, None)
                if d and os.path.isdir(d):
                    shutil.rmtree(d, ignore_errors=True)
                setattr(self, attr, None)
            self.event_push_enabled = False
            self._started = False
            self._log("会话与临时资源已清理")
            return ok

    # ------------------------------------------------------------------
    # 内部几何辅助
    # ------------------------------------------------------------------
    def _geom_board(self) -> BoardModel:
        if not self.offline_only and self.live_board is not None:
            return self.live_board
        base = self.project.boards[0]
        if self.offline_only:
            return dataclasses.replace(base, tracks=list(self._virtual_tracks))
        return base

    def _refresh_live_board(self) -> BoardModel:
        if not self.offline_only and self.es is not None:
            try:
                self.live_board = self.es.snapshot()
            except Exception as exc:
                self._log(f"刷新实时画布快照失败（沿用上次快照）：{exc}")
        return self._geom_board()

    def _default_target_for_board(self, board: BoardModel) -> SelectedTarget:
        r = pick_default_ratline(board, self.topology)
        if r is not None:
            return target_from_ratline(r, board)
        rails = list((self.topology.power_rails or {}).keys()) if self.topology is not None else []
        for net in rails:
            try:
                return target_for_net(board, net)
            except ValueError:
                continue
        if board.pads:
            p0 = board.pads[0]
            p1 = board.pads[1] if len(board.pads) > 1 else p0
            return SelectedTarget(
                kind="net" if p0 is not p1 else "pad",
                net=p0.net or "",
                nets=[p0.net] if p0.net else [],
                start=(float(p0.x), float(p0.y)),
                end=(float(p1.x), float(p1.y)),
                start_id=p0.primitive_id,
                end_id=p1.primitive_id,
                start_label=f"{p0.refdes}.{p0.number}",
                end_label=f"{p1.refdes}.{p1.number}",
            )
        raise ValueError("板内没有可选的飞线或焊盘")

    def _target_from_ratline_id(self, ratline_id: Any) -> SelectedTarget:
        rid = str(ratline_id)
        board = self._geom_board()
        for r in board.ratslines or []:
            if str(r.primitive_id) == rid:
                return target_from_ratline(r, board)
        if not self.offline_only and self.es is not None:
            t = self.es.selection(ratline_id=rid)
            if t is not None and t.kind:
                return t
        raise ValueError(f"找不到飞线 ratline_id={rid}（可能已被连铜消除，请刷新列表）")

    def _target_near(self, board: BoardModel, pt: tuple[float, float]) -> SelectedTarget:
        px, py = pt
        best_pad = None
        best_d = float("inf")
        for p in board.pads:
            reach = max(float(p.width), float(p.height)) / 2.0 + 8.0
            d = math.hypot(p.x - px, p.y - py)
            if d <= reach and d < best_d:
                best_pad, best_d = p, d
        if best_pad is not None:
            p = best_pad
            return SelectedTarget(
                kind="pad",
                net=p.net or "",
                nets=[p.net] if p.net else [],
                primitive_ids=[p.primitive_id],
                start=(float(p.x), float(p.y)),
                end=(float(p.x), float(p.y)),
                start_id=p.primitive_id,
                end_id=p.primitive_id,
                start_label=f"{p.refdes}.{p.number}",
                end_label=f"{p.refdes}.{p.number}",
            )
        best_r = None
        best_rd = 45.0
        for r in board.ratslines or []:
            d = point_to_segment_dist(px, py, r.start[0], r.start[1], r.end[0], r.end[1])
            if d <= best_rd:
                best_r, best_rd = r, d
        if best_r is not None:
            return target_from_ratline(best_r, board)
        raise ValueError(f"坐标 {pt} 附近 45mil 内未找到焊盘或飞线")

    @staticmethod
    def _target_sig(t: Optional[SelectedTarget]) -> Optional[tuple]:
        if t is None:
            return None
        s = t.start or (0, 0)
        e = t.end or (0, 0)
        return (
            t.kind,
            t.net or "",
            round(float(s[0]), 1),
            round(float(s[1]), 1),
            round(float(e[0]), 1),
            round(float(e[1]), 1),
            tuple(str(x) for x in (t.primitive_ids or [])[:4]),
        )

    # ------------------------------------------------------------------
    # 指导生成（本地规则 + 可选 LLM 策略层）
    # ------------------------------------------------------------------
    def _build_plan(
        self,
        *,
        current_ma: Any = None,
        user_prompt: Optional[str] = None,
        params: Optional[dict] = None,
    ):
        if params is not None and not isinstance(params, dict):
            raise ValueError(f"params 必须是 JSON 对象（dict），收到 {type(params).__name__}")
        merged = dict(self._guide_params)
        if params:
            merged.update(params)

        if current_ma is not None:
            cur = _positive_float(current_ma, "current_ma")
            self.current_ma = cur
            merged["current_ma"] = cur
        elif "current_ma" in merged and merged["current_ma"] is not None:
            cur = _positive_float(merged["current_ma"], "current_ma")
            self.current_ma = cur
            merged["current_ma"] = cur
        elif self.current_ma is not None:
            merged["current_ma"] = self.current_ma

        if user_prompt is not None:
            if not isinstance(user_prompt, str):
                raise ValueError("user_prompt 必须是字符串")
            self._user_prompt = user_prompt

        # api_key 绝不写入持久参数或 plan.params，仅本次构造 provider 在内存中使用
        api_key = merged.pop("api_key", None)
        if not isinstance(api_key, str):
            api_key = None

        use_llm = bool(merged.get("use_llm") or merged.get("enable_llm"))
        llm_planner = None
        llm_init_error = ""
        if use_llm:
            spec = str(merged.get("provider") or ("openai-compat" if merged.get("base_url") else "")).strip()
            model = merged.get("model") or None
            base_url = merged.get("base_url") or None
            timeout_s = 15.0
            try:
                timeout_s = float(merged.get("llm_timeout_s") or 15.0)
                timeout_s = max(2.0, min(60.0, timeout_s))
            except (TypeError, ValueError):
                timeout_s = 15.0
            if not spec:
                llm_init_error = "已勾选 LLM 但未提供 provider（或 base_url）"
            else:
                try:
                    provider = make_provider(
                        spec, api_key=api_key or None, model=model, base_url=base_url, timeout_s=timeout_s
                    )
                    llm_planner = LLMStrategyPlanner(provider, provider_name=spec)
                except Exception as exc:
                    llm_init_error = f"{type(exc).__name__}: {exc}"
            if llm_init_error:
                self._log(f"LLM 配置未生效，自动使用本地规则引擎：{llm_init_error}")

        board = self._geom_board()
        if not self.offline_only and self.es is not None:
            board = self._refresh_live_board()

        plan = Coach(llm_planner=llm_planner).make_plan(
            board,
            self.target,
            self.topology,
            user_prompt=self._user_prompt or None,
            params=merged or None,
        )
        if isinstance(plan.params, dict):
            plan.params.pop("api_key", None)
        if llm_init_error and isinstance(plan.llm_meta, dict):
            plan.llm_meta.setdefault("fallback_reason", llm_init_error)

        # 记住非敏感参数供下一次滑块/按钮操作沿用
        saved_params = dict(merged)
        saved_params.pop("api_key", None)
        self._guide_params = saved_params

        self.target = plan.target if getattr(plan, "target", None) is not None else self.target
        self.plan = plan
        self._overlay_visible = True
        self._bump_view()
        return plan

    # ------------------------------------------------------------------
    # 公开业务 API
    # ------------------------------------------------------------------
    def get_state(self) -> dict:
        with self._lock:
            board = self._geom_board() if self.project is not None else BoardModel()
            rats = [
                ratline_to_summary(r, board) for r in (board.ratslines or [])[:200]
            ]
            plan_plain = to_plain(self.plan) if self.plan is not None else None
            report_plain = to_plain(self.report) if self.report is not None else None
            target_plain = to_plain(self.target) if self.target is not None else None

            if self.offline_only:
                safety = (
                    "离线演示模式（未连接 EDA 画布）：所有指导与检查在 .eprj3 离线模型上计算；"
                    "落铜与模拟画线仅修改内存中的虚拟 tracks（可撤销），不会修改任何真实工程文件。"
                )
            elif self.in_place:
                safety = (
                    "live 模式（in_place=True）：直接连接原工程画布！叠加指导不改动网表；"
                    "落铜请确认无误后再执行，默认 save=False 不自动存盘。"
                )
            else:
                safety = (
                    "live 模式（临时副本沙箱）：EDA 会话运行在系统临时目录的工程副本上，原工程文件不受影响；"
                    "叠加绘制自动校验网表不变，落铜默认 save=False。"
                )

            if self.offline_only:
                viewport_png_url = ""
            else:
                viewport_png_url = f"/api/screenshot.png?v={self._view_version}"

            geom = self._board_geometry_summary(board)
            return {
                "ok": True,
                "mode": self.mode,
                "target": target_plain,
                "plan": plan_plain,
                "report": report_plain,
                "ratlines": rats,
                "explanation": self.plan.explanation if self.plan is not None else "",
                "source": self.plan.source if self.plan is not None else "local-rules",
                "viewport_png_url": viewport_png_url,
                "viewport_svg": "" if not self.offline_only else self.snapshot_svg(),
                "safety_notice": safety,
                "project_name": self.project.name if self.project is not None else "",
                "current_ma": self.plan.params.get("current_ma") if plan_plain else self.current_ma,
                "receipt": to_plain(self.last_receipt) if self.last_receipt is not None else None,
                "logs": list(self.logs[-40:]),
                "virtual_track_count": len(self._virtual_tracks) if self.offline_only else len(board.tracks),
                "base_track_count": len(self.project.boards[0].tracks) if self.project is not None else 0,
                "overlay_visible": self._overlay_visible,
                "auto_follow": self.auto_follow,
                "event_push_enabled": self.event_push_enabled,
                "board_geometry": geom,
                "topology_brief": self._topology_brief(),
            }

    @staticmethod
    def _board_geometry_summary(board: BoardModel) -> dict[str, Any]:
        pads = [
            {
                "refdes": p.refdes,
                "number": str(p.number),
                "net": p.net or "",
                "x": round(float(p.x), 2),
                "y": round(float(p.y), 2),
                "w": round(float(p.width), 2),
                "h": round(float(p.height), 2),
                "layer": p.layer,
            }
            for p in (board.pads or [])[:200]
        ]
        tracks = [
            {
                "net": t.net or "",
                "x1": round(float(t.x1), 2),
                "y1": round(float(t.y1), 2),
                "x2": round(float(t.x2), 2),
                "y2": round(float(t.y2), 2),
                "width": round(float(t.width), 2),
            }
            for t in (board.tracks or [])[:400]
        ]
        return {
            "bbox": list(board.bbox) if board.bbox else [0, 0, 0, 0],
            "outline": [[float(x), float(y)] for x, y in (board.outline or [])],
            "pads": pads,
            "tracks": tracks,
        }

    def _topology_brief(self) -> dict[str, Any]:
        if self.topology is None:
            return {}
        return {
            "power_rails": dict(self.topology.power_rails or {}),
            "decoupling_caps_by_net": {
                k: list(v) for k, v in (self.topology.decoupling_caps_by_net or {}).items()
            },
            "diff_pairs": [list(p) for p in (self.topology.diff_pairs or [])],
            "usb_diff_nets": list(self.topology.usb_diff_nets or []),
        }

    def list_ratlines(self, net_filter: str | None = None, limit: int = 100) -> list[dict]:
        self._ensure_started()
        with self._lock:
            try:
                lim = int(limit)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"limit 必须是整数，收到 {limit!r}") from exc
            if lim < 1:
                raise ValueError(f"limit 必须 ≥ 1，收到 {limit}")
            lim = min(lim, 200)
            board = self._geom_board()
            out = []
            nf = str(net_filter).strip().lower() if net_filter and str(net_filter).strip() else ""
            for r in board.ratslines or []:
                if nf and nf not in (r.net or "").lower():
                    continue
                out.append(ratline_to_summary(r, board))
                if len(out) >= lim:
                    break
            return out

    def select_target(
        self,
        *,
        ratline_id=None,
        net=None,
        near=None,
        read_canvas=False,
        kind=None,
        start=None,
        end=None,
    ) -> dict:
        self._ensure_started()
        with self._lock:
            t: Optional[SelectedTarget] = None
            if read_canvas:
                self._require_live("读取画布当前选中")
                t = self.es.selection(
                    ratline_id=ratline_id if ratline_id else None,
                    near=_norm_point(near, "near") if near is not None else None,
                    net=net,
                )
                if t is None or not t.kind:
                    msg = ""
                    if t is not None and isinstance(t.extra, dict):
                        msg = str(t.extra.get("error") or "")
                    raise ValueError(msg or "画布当前未选中有效飞线/焊盘/走线")

            elif ratline_id is not None and str(ratline_id) != "":
                t = self._target_from_ratline_id(ratline_id)

            elif near is not None:
                pt = _norm_point(near, "near")
                board = self._geom_board()
                if not self.offline_only and self.es is not None:
                    t = self.es.selection(near=pt)
                    if t is None or not t.kind:
                        t = self._target_near(board, pt)
                else:
                    t = self._target_near(board, pt)

            elif kind is not None or start is not None or end is not None:
                board = self._geom_board()
                k = str(kind or ("net" if net else "ratline"))
                if k not in ALLOWED_TARGET_KINDS:
                    raise ValueError(f"非法目标类型 kind={k!r}，允许值：{sorted(ALLOWED_TARGET_KINDS)}")
                if start is None and end is None and net:
                    t = target_for_net(board, str(net))
                    if k != t.kind and kind is not None:
                        t.kind = k
                else:
                    s = _norm_point(start, "start") if start is not None else (0.0, 0.0)
                    e = _norm_point(end, "end") if end is not None else s
                    t = SelectedTarget(
                        kind=k,
                        net=str(net or ""),
                        nets=[str(net)] if net else [],
                        start=s,
                        end=e,
                        start_label=pad_label(board, "", s),
                        end_label=pad_label(board, "", e),
                    )

            elif net is not None and str(net).strip():
                board = self._geom_board()
                t = target_for_net(board, str(net).strip())

            else:
                board = self._geom_board()
                t = self._default_target_for_board(board)

            if t is None:
                raise ValueError("未能确定目标")
            if not t.net and t.nets:
                t.net = t.nets[0]
            if t.net and not t.nets:
                t.nets = [t.net]
            board = self._geom_board()
            if not t.start_label:
                t.start_label = pad_label(board, t.start_id, t.start)
            if not t.end_label:
                t.end_label = pad_label(board, t.end_id, t.end)

            self.target = t
            self.report = None
            self._overlay_visible = True
            self._build_plan()

            if not self.offline_only and self.es is not None:
                try:
                    self.last_receipt = self.es.show_plan(self.plan)
                    self._log(
                        f"已选定 {t.kind}（网络 {t.net}）并叠加指导到画布，网表不变="
                        f"{self.last_receipt.get('netlistUnchanged') if isinstance(self.last_receipt, dict) else '?'}"
                    )
                except Exception as exc:
                    self.last_receipt = {"ok": False, "error": str(exc)}
                    self._log(f"画布叠加绘制失败（已保留离线计算结果）：{exc}")
            else:
                self.last_receipt = {
                    "ok": True,
                    "mode": "offline",
                    "message": "离线模式：已在右侧 SVG 示意图展示推荐路径",
                }
                self._log(f"已选定目标 {t.kind} 网络 {t.net}（{t.start_label} → {t.end_label}），生成指导")

            self._touch_cooldown(4.0)
            self._bump_view()
            return self.get_state()

    def guide(self, *, current_ma=None, user_prompt=None, params=None) -> dict:
        self._ensure_started()
        with self._lock:
            if self.target is None:
                self.target = self._default_target_for_board(self._geom_board())
            plan = self._build_plan(current_ma=current_ma, user_prompt=user_prompt, params=params)

            if not self.offline_only and self.es is not None:
                try:
                    self.last_receipt = self.es.show_plan(plan)
                    self._log(
                        f"已重新生成指导（{plan.net}，{plan.params.get('current_ma', 0):.0f}mA，"
                        f"推荐线宽 {plan.recommended_width_mil:g}mil，来源 {plan.source}）并刷新画布叠加"
                    )
                except Exception as exc:
                    self.last_receipt = {"ok": False, "error": str(exc)}
                    self._log(f"指导已生成，但画布叠加刷新失败：{exc}")
            else:
                self.last_receipt = {
                    "ok": True,
                    "mode": "offline",
                    "message": f"已按 {plan.params.get('current_ma', 0):.0f}mA 重新规划（推荐线宽 {plan.recommended_width_mil:g}mil）",
                }
                self._log(
                    f"重新规划 {plan.net}：电流 {plan.params.get('current_ma', 0):.0f}mA → "
                    f"最小线宽 {plan.min_width_mil:g}mil / 推荐 {plan.recommended_width_mil:g}mil"
                )
            self._touch_cooldown(3.0)
            st = self.get_state()
            st.update({
                "receipt": self.last_receipt,
                "min_width_mil": plan.min_width_mil,
                "recommended_width_mil": plan.recommended_width_mil,
            })
            return st

    def _min_width_for_target(self, target_net: str, current_ma: Optional[float]) -> tuple[float, Optional[float]]:
        """返回 (用于检查的 min_width_mil, 传入 inspect_tracks 的 current_ma)。"""
        role = classify_net(target_net, self.topology)
        cur_ma_eff = float(current_ma) if current_ma is not None else estimate_net_current_ma(
            target_net, role, self.topology
        )
        if self.plan is not None and self.plan.net == target_net and current_ma is None:
            return float(self.plan.min_width_mil), float(self.plan.params.get("current_ma", cur_ma_eff))
        from tracecoach.guidance.rules import local_strategy

        board = self._geom_board()
        spec = local_strategy(board, self.target, self.topology, current_ma=cur_ma_eff, role=role)
        min_w = max(float(spec.min_width_mil), trace_width_for_current(cur_ma_eff), 2.0)
        return min_w, cur_ma_eff

    def _resolve_goal_xy(self, board: BoardModel, target_net: str) -> tuple[float, float]:
        s = (float(self.target.start[0]), float(self.target.start[1]))
        e = (float(self.target.end[0]), float(self.target.end[1]))
        if self.target.kind == "pad" and math.hypot(e[0], e[1]) < 1e-9:
            others = [
                p for p in board.pads
                if p.net == target_net and math.hypot(p.x - s[0], p.y - s[1]) > 1.0
            ]
            if others:
                best = min(others, key=lambda p: math.hypot(p.x - s[0], p.y - s[1]))
                return (float(best.x), float(best.y))
        return e

    def _bad_track_points(self, board: BoardModel, target_net: str, width: float) -> list[tuple[float, float]]:
        """生成一段偏细且故意绕开去耦电容的参考折线。"""
        from tracecoach.model import KeepoutZone
        from tracecoach.guidance.rules import derive_avoid_zones

        start = (float(self.target.start[0]), float(self.target.start[1]))
        goal = self._resolve_goal_xy(board, target_net)
        avoid = list(derive_avoid_zones(board, self.topology, net=target_net))

        cap_refs = list((self.topology.decoupling_caps_by_net or {}).get(target_net, [])) if self.topology else []
        cands = [
            p for p in board.pads
            if p.refdes in cap_refs and (not target_net or p.net == target_net)
            and math.hypot(p.x - start[0], p.y - start[1]) > 20.0
        ]
        if cands:
            gx, gy = goal
            cap = min(cands, key=lambda p: math.hypot(p.x - gx, p.y - gy))
            avoid.append(KeepoutZone(
                name=f"模拟绕开{cap.refdes}",
                x1=cap.x - 130, y1=cap.y - 130, x2=cap.x + 130, y2=cap.y + 130,
                reason="模拟用户绕过电容直连", source="user",
            ))
        try:
            res = plan_route(board, start, goal, net=target_net, line_width=width,
                             avoid_zones=avoid, clearance=8.0, grid_step=10.0)
            pts = [(float(p[0]), float(p[1])) for p in res.get("points") or []]
        except Exception:
            pts = []
        clean: list[tuple[float, float]] = []
        for p in pts:
            if not clean or math.hypot(p[0] - clean[-1][0], p[1] - clean[-1][1]) >= 1.0:
                clean.append(p)
        if len(clean) < 2:
            clean = [start, goal]
        return clean

    def inspect_current(
        self,
        *,
        simulated_bad: bool = False,
        current_ma=None,
        extra_tracks=None,
        peer_net=None,
        diff_skew_tol_mil=None,
    ) -> dict:
        self._ensure_started()
        with self._lock:
            board = self._geom_board()
            if self.target is None:
                self.target = self._default_target_for_board(board)
            target_net = self.target.net or (self.target.nets[0] if self.target.nets else "")

            if peer_net is not None and not isinstance(peer_net, str):
                raise ValueError("peer_net 必须是字符串网络名")
            peer_eff = peer_net.strip() if isinstance(peer_net, str) else ""
            # 不做跨调用残留偷换：未显式传 peer_net（或传空字符串）即按自动差分对配对
            if peer_eff and peer_eff == target_net:
                raise ValueError(f"伴生对比网络不能与目标网络相同（均为 {target_net}）")
            peer_arg = peer_eff or None

            skew_raw = diff_skew_tol_mil if diff_skew_tol_mil is not None else self._guide_params.get("diff_skew_tol_mil")
            skew_tol_eff = _positive_float(skew_raw, "diff_skew_tol_mil") if skew_raw is not None else None

            cur_ma: Optional[float] = None
            if current_ma is not None:
                cur_ma = _positive_float(current_ma, "current_ma")

            min_w_override, cur_ma_eff = self._min_width_for_target(target_net, cur_ma)
            self._overlay_visible = True

            if extra_tracks is not None and not isinstance(extra_tracks, (list, tuple)):
                raise ValueError("extra_tracks 必须是走线列表（元素为 dict 或 Track）")

            if extra_tracks is not None:
                tracks_to_check = list(extra_tracks)
                report = inspect_tracks(
                    board, self.target, tracks_to_check, self.topology,
                    min_width_mil=min_w_override, current_ma=cur_ma_eff,
                    diff_skew_tol_mil=skew_tol_eff, peer_net=peer_arg, include_diff_geometry=True,
                )
                note = f"按给定 extra_tracks 检查网络 {target_net}（{len(tracks_to_check)} 段）"
                self._log(note)

            elif simulated_bad:
                bad_w = max(1.0, min(8.0, round(min_w_override * 0.45, 1)))
                if bad_w >= min_w_override:
                    bad_w = max(0.5, round(min_w_override / 2.0, 2))
                pts = self._bad_track_points(board, target_net, bad_w)
                layer = int(self.plan.layer) if self.plan is not None else 1

                if self.offline_only:
                    self._batch_seq += 1
                    sim_tracks = [
                        Track(
                            primitive_id=f"sim-bad-{self._batch_seq}-{i}",
                            net=target_net,
                            layer=layer,
                            x1=pts[i][0], y1=pts[i][1], x2=pts[i + 1][0], y2=pts[i + 1][1],
                            width=bad_w,
                        )
                        for i in range(len(pts) - 1)
                    ]
                    self._track_undo_stack.append(list(self._virtual_tracks))
                    if len(self._track_undo_stack) > 60:
                        self._track_undo_stack = self._track_undo_stack[-60:]
                    self._virtual_tracks = list(self._virtual_tracks) + sim_tracks
                    board = self._geom_board()
                    report = inspect_tracks(
                        board, self.target, sim_tracks, self.topology,
                        min_width_mil=min_w_override, current_ma=cur_ma_eff,
                        diff_skew_tol_mil=skew_tol_eff, peer_net=peer_arg, include_diff_geometry=True,
                    )
                    self.last_receipt = {
                        "ok": True,
                        "mode": "offline",
                        "offline_simulated": True,
                        "addedVirtualTracks": len(sim_tracks),
                        "width_mil": bad_w,
                        "message": "离线模式：已向虚拟 tracks 注入偏细绕行铜线（可点「撤销上一步」移除）",
                    }
                    self._log(
                        f"模拟画错（离线虚拟 tracks）：注入 {len(sim_tracks)} 段 {bad_w:g}mil 绕行线，检查结果 {report.status}"
                    )
                else:
                    self._require_live("模拟画错并检查")
                    segs_args = [
                        [round(pts[i][0], 2), round(pts[i][1], 2), round(pts[i + 1][0], 2), round(pts[i + 1][1], 2)]
                        for i in range(len(pts) - 1)
                    ]
                    created_ids = self.es.cli.invoke(
                        self.es.session_id, SIM_TRACK_JS,
                        args={"net": target_net, "layer": layer, "width": bad_w, "segs": segs_args},
                        timeout_ms=45000,
                    )
                    id_list = [str(x) for x in (created_ids or []) if x]
                    self._sim_track_ids.extend(id_list)
                    live = self._refresh_live_board()
                    created_set = set(id_list)
                    new_tracks = [t for t in live.tracks if t.primitive_id in created_set]
                    if not new_tracks:
                        new_tracks = [
                            Track(net=target_net, layer=layer, x1=pts[i][0], y1=pts[i][1],
                                  x2=pts[i + 1][0], y2=pts[i + 1][1], width=bad_w)
                            for i in range(len(pts) - 1)
                        ]
                    report = inspect_tracks(
                        live, self.target, new_tracks, self.topology,
                        min_width_mil=min_w_override, current_ma=cur_ma_eff,
                        diff_skew_tol_mil=skew_tol_eff, peer_net=peer_arg, include_diff_geometry=True,
                    )
                    self.last_receipt = {
                        "ok": True,
                        "mode": "live",
                        "createdTrackIds": id_list,
                        "message": "已在临时副本画布画入测试细线（仅本次沙箱，撤销或关闭会话可清理）",
                    }
                    self._log(f"模拟画错（live 沙箱）：画入 {len(id_list)} 段 {bad_w:g}mil 细线，检查 {report.status}")

            else:
                tracks_to_check = [
                    t for t in board.tracks if (t.net == target_net if target_net else True)
                ]
                report = inspect_tracks(
                    board, self.target, tracks_to_check, self.topology,
                    min_width_mil=min_w_override, current_ma=cur_ma_eff,
                    diff_skew_tol_mil=skew_tol_eff, peer_net=peer_arg, include_diff_geometry=True,
                )
                if report.checked_track_count == 0:
                    report.summary = (
                        f"网络 {target_net or '(未指定)'} 当前尚无已画铜线（检查 0 段）；"
                        "可点击「帮我落这一段铜」或「模拟画错并检查」后再检查。"
                    )
                self._log(
                    f"检查当前走线：网络 {target_net} 共 {report.checked_track_count} 段，结论 {report.status}"
                )

            self.report = report
            if not self.offline_only and self.es is not None:
                try:
                    draw_receipt = self.es.show_inspect(report)
                    if isinstance(self.last_receipt, dict) and isinstance(draw_receipt, dict):
                        merged_rcpt = dict(self.last_receipt)
                        merged_rcpt.update(draw_receipt)
                        self.last_receipt = merged_rcpt
                    else:
                        self.last_receipt = draw_receipt
                    self._log(f"检查结果已叠加到嘉立创画布（netlistUnchanged={report.netlist_unchanged}）")
                except Exception as exc:
                    if isinstance(self.last_receipt, dict):
                        self.last_receipt["overlayError"] = str(exc)
                    self._log(f"检查标注上画布失败（报告已保留）：{exc}")

            self._touch_cooldown(3.5)
            self._bump_view()
            st = self.get_state()
            st.update({
                "receipt": self.last_receipt,
                "status": report.status,
                "summary": report.summary,
                "findings": to_plain(report.findings),
                "target_net": report.target_net,
                "checked_track_count": report.checked_track_count,
                "netlist_unchanged": report.netlist_unchanged,
            })
            return st

    def apply_plan(self, save=False) -> dict:
        self._ensure_started()
        with self._lock:
            if self.plan is None:
                if self.target is None:
                    self.target = self._default_target_for_board(self._geom_board())
                self._build_plan()

            poly = [(float(p[0]), float(p[1])) for p in (self.plan.polyline or [])]
            has_seg = any(
                math.hypot(poly[i + 1][0] - poly[i][0], poly[i + 1][1] - poly[i][1]) >= 1.0
                for i in range(len(poly) - 1)
            )
            if len(poly) < 2 or not has_seg:
                raise ValueError("当前推荐折线过短或退化（无 ≥1mil 有效线段），无法落铜")

            if not self.offline_only:
                self._require_live("帮我落这一段铜")
                receipt = self.es.apply_plan(self.plan, save=bool(save))
                self.last_receipt = receipt if isinstance(receipt, dict) else {"result": receipt}
                self._refresh_live_board()
                cnt = self.last_receipt.get("appliedCount", "?")
                committed = self.last_receipt.get("committed", "?")
                self._log(f"落铜请求完成（save={bool(save)}）：appliedCount={cnt}，committed={committed}")
            else:
                width = float(self.plan.recommended_width_mil or self.plan.min_width_mil or 10.0)
                layer = int(self.plan.layer or 1)
                net = self.plan.net or (self.target.net if self.target else "")
                self._batch_seq += 1
                new_tracks: list[Track] = []
                for i in range(len(poly) - 1):
                    x1, y1 = poly[i]
                    x2, y2 = poly[i + 1]
                    if math.hypot(x2 - x1, y2 - y1) < 0.5:
                        continue
                    new_tracks.append(Track(
                        primitive_id=f"vt-{self._batch_seq}-{i}",
                        net=net, layer=layer,
                        x1=x1, y1=y1, x2=x2, y2=y2, width=width,
                    ))
                if not new_tracks:
                    raise ValueError("推荐折线去重后没有有效线段，未执行落铜")
                self._track_undo_stack.append(list(self._virtual_tracks))
                if len(self._track_undo_stack) > 60:
                    self._track_undo_stack = self._track_undo_stack[-60:]
                self._virtual_tracks = list(self._virtual_tracks) + new_tracks
                self.last_receipt = {
                    "committed": True,
                    "appliedCount": len(new_tracks),
                    "save": False,
                    "mode": "offline",
                    "offline_simulated": True,
                    "message": f"离线演示：已把 {len(new_tracks)} 段 {width:g}mil 铜线加入虚拟 tracks（可撤销），未写入真实 PCB",
                }
                self._log(f"离线落铜：虚拟 tracks 新增 {len(new_tracks)} 段，总段数 {len(self._virtual_tracks)}")

            self.report = None
            self._touch_cooldown(3.0)
            self._bump_view()
            st = self.get_state()
            st["receipt"] = self.last_receipt
            st["appliedCount"] = self.last_receipt.get("appliedCount", 0) if isinstance(self.last_receipt, dict) else 0
            return st

    def undo(self) -> dict:
        self._ensure_started()
        with self._lock:
            if not self.offline_only:
                self._require_live("撤销上一步")
                if self._sim_track_ids:
                    ids = list(dict.fromkeys(self._sim_track_ids))
                    self.es.cli.invoke(
                        self.es.session_id, DELETE_TRACKS_JS, args={"ids": ids}, timeout_ms=30000
                    )
                    self._sim_track_ids = []
                    receipt = {"undone": True, "method": "sim-track-id-delete", "removedCount": len(ids)}
                    self._log(f"已按 ID 精确删除模拟测试细线 {len(ids)} 根")
                else:
                    receipt = self.es.undo()
                    self._log(f"已执行画布撤销：{receipt}")
                self.last_receipt = receipt if isinstance(receipt, dict) else {"result": receipt}
                self._refresh_live_board()
            else:
                if self._track_undo_stack:
                    prev = self._track_undo_stack.pop()
                    removed = max(0, len(self._virtual_tracks) - len(prev))
                    self._virtual_tracks = list(prev)
                    receipt = {
                        "undone": True,
                        "method": "virtual-snapshot",
                        "removedCount": removed,
                        "remainingVirtualTracks": len(self._virtual_tracks),
                        "offline_simulated": True,
                        "message": f"离线模式：已回退上一批铜线操作（减少 {removed} 段，剩余虚拟走线 {len(prev)} 段）",
                    }
                else:
                    receipt = {
                        "undone": False,
                        "method": "virtual-snapshot",
                        "removedCount": 0,
                        "remainingVirtualTracks": len(self._virtual_tracks),
                        "offline_simulated": True,
                        "message": "没有可撤销的离线落铜或模拟画线批次",
                    }
                self.last_receipt = receipt
                self._log(receipt["message"])

            self.report = None
            self._touch_cooldown(3.0)
            self._bump_view()
            st = self.get_state()
            st["receipt"] = self.last_receipt
            st["undone"] = bool(receipt.get("undone", False)) if isinstance(receipt, dict) else False
            return st

    def fanout_report(self, *, refdes=None, params=None) -> dict:
        """离线/在线统一扇出分析（不修改画布；在线模式读取实时 tracks/vias）。"""
        self._ensure_started()
        if refdes is not None and not isinstance(refdes, str):
            raise ValueError("refdes 必须是字符串器件位号")
        if params is not None and not isinstance(params, dict):
            raise ValueError("params 必须是对象")
        with self._lock:
            board = self._refresh_live_board()
            from tracecoach.pcb.fanout import analyze_fanout
            rep = analyze_fanout(board, self.topology, refdes=(refdes or None), params=params)
            payload = rep.to_dict()
            payload["ok"] = True
            self._log(f"扇出检查完成：{rep.summary}")
            return payload

    def diff_geometry_report(self, *, net=None, peer_net=None, params=None) -> dict:
        """离线/在线差分间距、换层/过孔对称与伴地回流检查（只读，不修改画布）。"""
        self._ensure_started()
        if net is not None and not isinstance(net, str):
            raise ValueError("net 必须是字符串网络名")
        if peer_net is not None and not isinstance(peer_net, str):
            raise ValueError("peer_net 必须是字符串网络名")
        if params is not None and not isinstance(params, dict):
            raise ValueError("params 必须是对象")
        net_eff = (net or "").strip() or (self.target.net if self.target is not None else "")
        if not net_eff:
            raise ValueError("未指定网络且当前没有选中目标")
        peer_eff = (peer_net or "").strip() or None
        if peer_eff and peer_eff == net_eff:
            raise ValueError(f"伴生网络不能与目标网络相同（均为 {net_eff}）")
        with self._lock:
            board = self._refresh_live_board()
            from tracecoach.pcb.diff_symmetry import inspect_diff_geometry
            tgt = self.target if (self.target is not None and self.target.net == net_eff) else None
            rep = inspect_diff_geometry(board, target=tgt, topology=self.topology, net=net_eff, peer_net=peer_eff, params=params)
            payload = rep.to_dict()
            payload["ok"] = True
            self._log(f"差分几何对称检查完成：{rep.summary}")
            return payload

    def clear_overlay(self) -> dict:
        self._ensure_started()
        with self._lock:
            if not self.offline_only and self.es is not None:
                receipt = self.es.clear_overlay()
                self._log(f"已清除画布叠加：removed={receipt.get('removedCount') if isinstance(receipt, dict) else '?'}")
            else:
                receipt = {
                    "cleared": True,
                    "remainingTracked": 0,
                    "removedCount": 0,
                    "mode": "offline",
                    "offline_simulated": True,
                    "message": "离线模式：已隐藏 SVG 图上的指导叠加（走线铜皮保留，点「在画布显示指导」可恢复显示）",
                }
                self._log("离线叠加标记已隐藏（清除叠加）")
            self.last_receipt = receipt if isinstance(receipt, dict) else {"cleared": True, "result": receipt}
            self._overlay_visible = False
            self._touch_cooldown(3.0)
            self._bump_view()
            st = self.get_state()
            st["receipt"] = self.last_receipt
            st["cleared"] = True
            return st

    def show_on_canvas(self) -> dict:
        """「在画布显示指导」按钮：live 调 es.show_plan；offline 恢复 SVG 叠加显示。"""
        self._ensure_started()
        with self._lock:
            if self.target is None:
                self.target = self._default_target_for_board(self._geom_board())
            if self.plan is None:
                self._build_plan()
            self._overlay_visible = True
            if not self.offline_only and self.es is not None:
                try:
                    self.last_receipt = self.es.show_plan(self.plan)
                    self._log(f"已在画布显示指导，netlistUnchanged={self.last_receipt.get('netlistUnchanged') if isinstance(self.last_receipt, dict) else '?'}")
                except Exception as exc:
                    self.last_receipt = {"ok": False, "error": str(exc)}
                    self._log(f"画布显示指导失败：{exc}")
            else:
                self.last_receipt = {
                    "ok": True,
                    "mode": "offline",
                    "shown_on": "svg",
                    "message": "已在离线 SVG 图恢复显示推荐路径、途经点与禁走区叠加",
                }
                self._log("离线模式：恢复显示 SVG 推荐路径叠加")
            self._touch_cooldown(3.5)
            self._bump_view()
            st = self.get_state()
            st["receipt"] = self.last_receipt
            return st

    # ------------------------------------------------------------------
    # 事件队列与轮询自动跟随
    # ------------------------------------------------------------------
    def handle_eda_event(self, body: dict) -> None:
        if not isinstance(body, dict):
            raise ValueError("事件推送体必须是 JSON 对象")
        tok = body.get("token")
        if self._token_explicit and self.token and tok not in (None, "", self.token):
            raise PermissionError("事件推送 token 校验失败")

        with self._lock:
            rec = {
                "event_kind": str(body.get("event_kind") or body.get("kind") or ""),
                "event_type": str(body.get("event_type") or ""),
                "selectedIds": [str(x) for x in (body.get("selectedIds") or [])][:20]
                if isinstance(body.get("selectedIds"), list) else [],
                "props": body.get("props") if isinstance(body.get("props"), list) else [],
                "ts": body.get("ts") or int(time.time() * 1000),
                "received_at": round(time.time(), 3),
            }
            if "ratline_id" in body:
                rec["ratline_id"] = str(body.get("ratline_id") or "")
            self._event_queue.append(rec)
            if len(self._event_queue) > 500:
                self._event_queue = self._event_queue[-500:]

            if rec["selectedIds"] or rec["event_type"] in ("selected", "clearSelected"):
                self._last_selected_ids_sig = tuple(rec["selectedIds"])
                if len(self.logs) < 200:
                    self._log(
                        f"收到画布事件 {rec['event_type'] or rec['event_kind']}，"
                        f"选中图元数 {len(rec['selectedIds'])}"
                    )

    def poll_events(self, auto_follow: Optional[bool] = None) -> dict:
        self._ensure_started()
        with self._lock:
            events = list(self._event_queue)
            self._event_queue = []
            changed = False

            auto = self.auto_follow if auto_follow is None else bool(auto_follow)
            base_resp: dict[str, Any] = {"ok": True, "changed": False, "events": events}

            # 离线模式下若事件显式带了 ratline_id，也支持演示跟随
            if auto and self.offline_only:
                for ev in reversed(events):
                    rid = ev.get("ratline_id")
                    if rid:
                        try:
                            t = self._target_from_ratline_id(rid)
                        except ValueError:
                            continue
                        if self._target_sig(t) != self._target_sig(self.target):
                            self.select_target(ratline_id=rid)
                            changed = True
                            base_resp.update({
                                "changed": True,
                                "target": to_plain(self.target),
                                "plan": to_plain(self.plan),
                                "state": self.get_state(),
                            })
                        break
                return base_resp

            if self.offline_only or self.es is None or not auto:
                return base_resp

            now = time.time()
            if now < self._cooldown_until:
                base_resp["cooldown"] = True
                return base_resp

            # 事件推送已生效时，仅由真实推送的选中事件触发画布读取，避免每 4s 空跑 CLI 抢占会话锁；
            # 未启用事件推送时保留 4s 轮询兜底。
            has_sel_event = any(
                ev.get("selectedIds") or ev.get("event_type") in ("selected", "clearSelected")
                or (ev.get("event_kind") == "mouse" and ev.get("props"))
                for ev in events
            )
            if not has_sel_event and (self.event_push_enabled or (now - self._last_poll_read_ts) < 4.0):
                base_resp["cooldown"] = not has_sel_event and now < self._cooldown_until
                return base_resp

            self._last_poll_read_ts = now
            try:
                t = self.es.selection()
            except Exception as exc:
                base_resp["error"] = str(exc)
                return base_resp

            if t is None or not t.kind:
                return base_resp

            sig = self._target_sig(t)
            if sig != self._target_sig(self.target):
                try:
                    self.target = t
                    self.report = None
                    self.plan = self._build_plan()
                    try:
                        self.last_receipt = self.es.show_plan(self.plan)
                    except Exception as exc:
                        self.last_receipt = {"ok": False, "error": str(exc)}
                    self._touch_cooldown(3.0)
                    changed = True
                    self._log(
                        f"自动跟随画布选中：切换到网络 {t.net}（{t.kind}），推荐线宽 {self.plan.recommended_width_mil:g}mil"
                    )
                    base_resp.update({
                        "changed": True,
                        "target": to_plain(self.target),
                        "plan": to_plain(self.plan),
                        "state": self.get_state(),
                    })
                except Exception as exc:
                    self._log(f"自动跟随生成指导失败：{exc}")
            return base_resp

    # ------------------------------------------------------------------
    # SVG 与截图
    # ------------------------------------------------------------------
    def snapshot_svg(self) -> str:
        """生成全板 SVG（坐标 y 取负使屏幕方向与嘉立创画布一致），用于离线全板视图。"""
        with self._lock:
            board = self._geom_board() if self.project is not None else BoardModel()
            return self._render_svg(board, full_board=True)

    def _svg_bounds(self, board: BoardModel) -> tuple[float, float, float, float]:
        xs: list[float] = []
        ys: list[float] = []
        for x, y in board.outline or []:
            xs.append(float(x))
            ys.append(-float(y))
        bx = board.bbox
        if bx and (bx[2] - bx[0]) > 1e-3 and (bx[3] - bx[1]) != 0:
            xs.extend([float(bx[0]), float(bx[2])])
            ys.extend([-float(bx[1]), -float(bx[3])])
        for p in board.pads or []:
            xs.append(float(p.x))
            ys.append(-float(p.y))
        if self.plan is not None:
            for x, y in self.plan.polyline or []:
                xs.append(float(x))
                ys.append(-float(y))
        if not xs:
            xs, ys = [0.0, 1000.0], [0.0, 1000.0]
        min_x, max_x = min(xs), max(xs)
        min_y, max_y = min(ys), max(ys)
        margin = max(60.0, (max_x - min_x) * 0.05)
        w = max(300.0, max_x - min_x + 2 * margin)
        h = max(300.0, max_y - min_y + 2 * margin)
        return (round(min_x - margin, 2), round(min_y - margin, 2), round(w, 2), round(h, 2))

    def _render_svg(self, board: BoardModel, full_board: bool = True) -> str:
        vx, vy, vw, vh = self._svg_bounds(board)
        esc = lambda s: html.escape(str(s or ""), quote=True)
        target_net = self.target.net if self.target is not None else (self.plan.net if self.plan else "")

        parts: list[str] = [
            f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="{vx} {vy} {vw} {vh}" '
            'class="tc-board-svg" role="img" aria-label="TraceCoach PCB 全板指导图" '
            'preserveAspectRatio="xMidYMid meet">',
            "<title>TraceCoach 全板视图（蓝色为推荐路径，红色虚框为禁走区）</title>",
            "<defs>"
            f'<marker id="tcArr" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="{max(28.0, vw / 90.0):.1f}" '
            f'markerHeight="{max(28.0, vw / 90.0):.1f}" orient="auto-start-reverse" markerUnits="userSpaceOnUse">'
            '<path d="M0,0 L10,5 L0,10 z" fill="#1d5cff"/></marker>'
            "</defs>",
        ]

        # 背景与板框
        parts.append(f'<rect x="{vx}" y="{vy}" width="{vw}" height="{vh}" fill="#f6f8fb"/>')
        if board.outline:
            d = "M " + " L ".join(f"{float(x):.2f},{-float(y):.2f}" for x, y in board.outline) + " Z"
            parts.append(f'<path d="{d}" fill="#eef3ee" stroke="#64748b" stroke-width="{max(2.0, vw / 700.0):.2f}"/>')
        else:
            x0, x1 = vx + 20, vx + vw - 20
            y0, y1 = vy + 20, vy + vh - 20
            parts.append(
                f'<rect x="{x0}" y="{y0}" width="{x1 - x0}" height="{y1 - y0}" fill="#eef3ee" stroke="#64748b"/>'
            )

        # 离线飞线（浅灰虚线）
        for r in (board.ratslines or [])[:200]:
            parts.append(
                f'<line x1="{float(r.start[0]):.2f}" y1="{-float(r.start[1]):.2f}" '
                f'x2="{float(r.end[0]):.2f}" y2="{-float(r.end[1]):.2f}" '
                f'stroke="#94a3b8" stroke-width="{max(2.0, vw / 900.0):.2f}" stroke-dasharray="{max(8.0, vw / 220.0):.1f} {max(8.0, vw / 220.0):.1f}" opacity="0.7"/>'
            )

        # 当前铜走线（虚拟 tracks 或实时 tracks）
        for t in board.tracks or []:
            is_tnet = bool(target_net) and t.net == target_net
            color = "#2563eb" if is_tnet else "#64748b"
            op = "0.85" if is_tnet else "0.6"
            w = max(float(t.width), vw / 500.0)
            parts.append(
                f'<path d="M {float(t.x1):.2f},{-float(t.y1):.2f} L {float(t.x2):.2f},{-float(t.y2):.2f}" '
                f'stroke="{color}" stroke-width="{w:.2f}" stroke-linecap="round" fill="none" opacity="{op}"/>'
            )

        # 禁走区（不依赖 overlay_visible 也画基础禁走，使离线板图始终可读；叠加态控制推荐线与标注）
        avoid_zones = self.plan.avoid_zones if (self.plan is not None and self._overlay_visible) else []
        for z in avoid_zones:
            b = z.box
            parts.append(
                f'<rect x="{b[0]:.2f}" y="{-b[3]:.2f}" width="{b[2] - b[0]:.2f}" height="{b[3] - b[1]:.2f}" '
                f'fill="#ef4444" fill-opacity="0.10" stroke="#ef4444" stroke-width="{max(2.0, vw / 800.0):.2f}" stroke-dasharray="10 6"/>'
            )

        # 焊盘与器件位号
        pad_w = max(2.0, vw / 1200.0)
        for p in board.pads or []:
            pw, ph = float(p.width), float(p.height)
            px, py = float(p.x), float(p.y)
            is_tnet = bool(target_net) and p.net == target_net
            fill = "#f59e0b" if is_tnet else "#cbd5e1"
            stroke = "#b45309" if is_tnet else "#94a3b8"
            parts.append(
                f'<rect x="{px - pw / 2:.2f}" y="{-py - ph / 2:.2f}" width="{pw:.2f}" height="{ph:.2f}" '
                f'fill="{fill}" stroke="{stroke}" stroke-width="{pad_w:.2f}" rx="{min(pw, ph) * 0.18:.2f}"/>'
            )

        # 器件位号（按 refdes 聚合中位位置）
        by_ref: dict[str, list[tuple[float, float]]] = {}
        for p in board.pads or []:
            if p.refdes:
                by_ref.setdefault(p.refdes, []).append((float(p.x), -float(p.y)))
        fs_ref = max(20.0, vw / 72.0)
        for ref, coords in sorted(by_ref.items()):
            cx = sum(c[0] for c in coords) / len(coords)
            cy = sum(c[1] for c in coords) / len(coords)
            parts.append(
                f'<text x="{cx:.2f}" y="{cy - fs_ref * 0.7:.2f}" font-size="{fs_ref:.1f}" '
                f'text-anchor="middle" fill="#334155" font-family="system-ui, Microsoft YaHei, sans-serif" '
                f'font-weight="600">{esc(ref)}</text>'
            )

        # 推荐路径与步骤叠加
        if self.plan is not None and self._overlay_visible:
            for sp in self.plan.secondary_paths or []:
                if len(sp) >= 2:
                    pts_s = " ".join(f"{float(x):.2f},{-float(y):.2f}" for x, y in sp)
                    parts.append(
                        f'<polyline points="{pts_s}" fill="none" stroke="#7c3aed" '
                        f'stroke-width="{max(float(self.plan.recommended_width_mil), 8.0):.2f}" '
                        'stroke-opacity="0.35" stroke-linejoin="round" stroke-linecap="round"/>'
                    )
            poly = self.plan.polyline or []
            if len(poly) >= 2:
                pts_s = " ".join(f"{float(x):.2f},{-float(y):.2f}" for x, y in poly)
                w_line = max(float(self.plan.recommended_width_mil), vw / 260.0)
                parts.append(
                    f'<polyline points="{pts_s}" fill="none" stroke="#1d5cff" stroke-width="{w_line:.2f}" '
                    'stroke-opacity="0.88" stroke-linejoin="round" stroke-linecap="round" marker-mid="url(#tcArr)"/>'
                )
            r_dot = max(10.0, vw / 160.0)
            for i, wp in enumerate(self.plan.waypoints or []):
                wx, wy = float(wp[0]), -float(wp[1])
                wp_label = f"途经{i + 1}"
                for tp in self.plan.target_pads or []:
                    if tp.get("kind") == "decoupling" and math.hypot(float(tp.get("x", 0)) - wx, -float(tp.get("y", 0)) - wy) < r_dot * 4.0:
                        wp_label = f"途经 {tp.get('refdes') or i + 1}"
                        break
                parts.append(
                    f'<circle cx="{wx:.2f}" cy="{wy:.2f}" r="{r_dot:.2f}" '
                    f'fill="#ffffff" stroke="#1d5cff" stroke-width="{max(3.0, r_dot * 0.28):.2f}"/>'
                )
                parts.append(
                    f'<text x="{wx:.2f}" y="{wy - r_dot * 1.8:.2f}" font-size="{fs_ref * 0.9:.1f}" '
                    f'text-anchor="middle" fill="#1d5cff" font-weight="700" '
                    f'font-family="system-ui, Microsoft YaHei, sans-serif">{esc(wp_label)}</text>'
                )
            if self.target is not None:
                for pt, col, lbl in (
                    (self.target.start, "#16a34a", "起点"),
                    (self.target.end, "#dc2626", "终点"),
                ):
                    if pt and math.hypot(float(pt[0]), float(pt[1])) > 0:
                        parts.append(
                            f'<circle cx="{float(pt[0]):.2f}" cy="{-float(pt[1]):.2f}" r="{r_dot * 1.2:.2f}" '
                            f'fill="none" stroke="{col}" stroke-width="{max(3.0, r_dot * 0.3):.2f}"/>'
                        )

        # 左上角网络与线宽信息徽标
        badge_h = fs_ref * 1.75
        badge_w = min(vw * 0.62, fs_ref * 19)
        parts.append(
            f'<rect x="{vx + fs_ref * 0.6:.2f}" y="{vy + fs_ref * 0.5:.2f}" width="{badge_w:.2f}" height="{badge_h:.2f}" '
            f'rx="{fs_ref * 0.45:.2f}" fill="#ffffff" fill-opacity="0.94" stroke="#cbd5e1" stroke-width="2"/>'
        )
        info_txt = f"网络 {target_net or '-'} · 推荐线宽 {self.plan.recommended_width_mil:g}mil" if self.plan else "TraceCoach 全板视图"
        parts.append(
            f'<text x="{vx + fs_ref * 1.4:.2f}" y="{vy + fs_ref * 1.85:.2f}" font-size="{fs_ref * 0.88:.1f}" '
            f'font-weight="700" fill="#1e3a8a" font-family="system-ui, Microsoft YaHei, sans-serif">{esc(info_txt)}</text>'
        )

        # 检查结果标注（打叉 + 修正路径，同一 code 的标签只画一次避免堆叠）
        if self.report is not None and self._overlay_visible:
            fs_f = max(18.0, vw / 88.0)
            # 差分长度核对：先画 P/N 实测主干折线（与画布非铜层叠加对应）
            for f in self.report.findings:
                if f.code not in ("diff_length_mismatch", "diff_length_ok") or not isinstance(f.details, dict):
                    continue
                for key, stroke in (("p_main_path", "#7c3aed"), ("n_main_path", "#0d9488")):
                    pts_d = f.details.get(key) or []
                    if len(pts_d) >= 2:
                        d_str = " ".join(f"{float(p[0]):.2f},{-float(p[1]):.2f}" for p in pts_d)
                        parts.append(
                            f'<polyline points="{d_str}" fill="none" stroke="{stroke}" '
                            f'stroke-width="{max(6.0, vw / 320.0):.2f}" stroke-opacity="0.75" stroke-linecap="round"/>'
                        )
            labeled_codes: set[str] = set()
            for f in self.report.findings:
                if f.code == "diff_length_mismatch" and isinstance(f.details, dict):
                    px, py = float(f.position[0]), -float(f.position[1])
                    rr = max(14.0, vw / 150.0)
                    parts.append(
                        f'<circle cx="{px:.2f}" cy="{py:.2f}" r="{rr * 1.5:.2f}" fill="#fff1f2" fill-opacity="0.92" stroke="#e11d48" stroke-width="3"/>'
                    )
                    parts.append(
                        f'<path d="M {px - rr:.2f},{py - rr:.2f} L {px + rr:.2f},{py + rr:.2f} M {px + rr:.2f},{py - rr:.2f} L {px - rr:.2f},{py + rr:.2f}" '
                        f'stroke="#e11d48" stroke-width="{max(4.0, rr * 0.3):.2f}" stroke-linecap="round"/>'
                    )
                    if "diff_length_mismatch" not in labeled_codes:
                        labeled_codes.add("diff_length_mismatch")
                        lp = f.details.get("len_p_mil", 0)
                        ln = f.details.get("len_n_mil", 0)
                        sk = f.details.get("skew_mil", 0)
                        tv = f.details.get("diff_skew_tol_mil", 5)
                        lbl = f"Skew {float(sk):.1f}mil > {float(tv):g}mil (P {float(lp):.1f} / N {float(ln):.1f})"
                        parts.append(
                            f'<text x="{px + rr * 2:.2f}" y="{py - rr * 2.2:.2f}" font-size="{fs_f:.1f}" fill="#be123c" font-weight="700" '
                            f'font-family="system-ui, Microsoft YaHei, sans-serif" paint-order="stroke" stroke="#ffffff" stroke-width="6">{esc(lbl)}</text>'
                        )
                    continue
                if f.code == "diff_length_ok":
                    if "diff_length_ok" not in labeled_codes:
                        labeled_codes.add("diff_length_ok")
                        px, py = float(f.position[0]), -float(f.position[1])
                        sk = float(f.details.get("skew_mil", 0)) if isinstance(f.details, dict) else 0.0
                        parts.append(
                            f'<text x="{px:.2f}" y="{py - fs_f * 1.8:.2f}" font-size="{fs_f:.1f}" fill="#15803d" font-weight="700" '
                            f'text-anchor="middle" font-family="system-ui, Microsoft YaHei, sans-serif" paint-order="stroke" stroke="#ffffff" stroke-width="6">Diff OK Skew {sk:.1f}mil</text>'
                        )
                    continue
                if f.severity not in ("error", "warning"):
                    continue
                if f.fix_polyline and len(f.fix_polyline) >= 2:
                    pts_f = " ".join(f"{float(x):.2f},{-float(y):.2f}" for x, y in f.fix_polyline)
                    parts.append(
                        f'<polyline points="{pts_f}" fill="none" stroke="#16a34a" stroke-width="{max(8.0, vw / 240.0):.2f}" '
                        'stroke-dasharray="14 8" stroke-opacity="0.9"/>'
                    )
                px, py = float(f.position[0]), -float(f.position[1])
                col = "#dc2626" if f.severity == "error" else "#d97706"
                rr = max(12.0, vw / 165.0)
                parts.append(
                    f'<circle cx="{px:.2f}" cy="{py:.2f}" r="{rr * 1.35:.2f}" fill="#ffffff" fill-opacity="0.88" stroke="{col}" stroke-width="3"/>'
                )
                parts.append(
                    f'<path d="M {px - rr:.2f},{py - rr:.2f} L {px + rr:.2f},{py + rr:.2f} M {px + rr:.2f},{py - rr:.2f} L {px - rr:.2f},{py + rr:.2f}" '
                    f'stroke="{col}" stroke-width="{max(4.0, rr * 0.32):.2f}" stroke-linecap="round"/>'
                )
                if f.code not in labeled_codes:
                    labeled_codes.add(f.code)
                    ly = py + rr * 3.2 if f.severity == "warning" else py - rr * 2.4
                    parts.append(
                        f'<text x="{px:.2f}" y="{ly:.2f}" font-size="{fs_f:.1f}" fill="{col}" font-weight="700" '
                        f'text-anchor="middle" font-family="system-ui, Microsoft YaHei, sans-serif" '
                        f'paint-order="stroke" stroke="#ffffff" stroke-width="6">{esc(f.code)}</text>'
                    )

        parts.append("</svg>")
        return "".join(parts)

    def screenshot_png(self) -> bytes:
        """live 模式截取真实画布 PNG 字节；offline 模式返回 SVG 字节（由路由决定 Content-Type）。"""
        self._ensure_started()
        if self.offline_only or self.es is None:
            return self.snapshot_svg().encode("utf-8")

        with self._lock:
            if self._shot_dir is None or not os.path.isdir(self._shot_dir):
                self._shot_dir = tempfile.mkdtemp(prefix="tracecoach_shot_")
            out_path = os.path.join(self._shot_dir, f"viewport_{self._view_version}_{int(time.time() * 1000)}.png")
            self.es.capture_png(out_path, clear_selection=False, region=None)
            with open(out_path, "rb") as f:
                data = f.read()
            # 清理旧截图文件，仅保留最新一张
            try:
                for name in os.listdir(self._shot_dir):
                    p = os.path.join(self._shot_dir, name)
                    if p != out_path and os.path.isfile(p):
                        os.remove(p)
            except OSError:
                pass
            return data


# ----------------------------------------------------------------------
# HTTP 服务
# ----------------------------------------------------------------------

class _CoachThreadingHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address, RequestHandlerClass, app: CoachApp):
        self.app = app
        super().__init__(server_address, RequestHandlerClass)


def _has_traversal(raw_target: str) -> bool:
    """检查原始或多次 URL 解码后的路径是否包含目录穿越片段或反斜杠。"""
    candidates = [raw_target]
    cur = raw_target
    for _ in range(3):
        nxt = urllib.parse.unquote(cur)
        if nxt == cur:
            break
        candidates.append(nxt)
        cur = nxt
    for text in candidates:
        if "\x00" in text or "\\" in text:
            return True
        parts = text.split("/")
        if any(p == ".." for p in parts):
            return True
    return False


def _safe_static_file(url_path: str) -> Optional[str]:
    """把 URL 路径安全映射到 STATIC_DIR 内允许的文件；越界或不存在返回 None。"""
    rel: Optional[str] = None
    if url_path in ("/", "/index.html"):
        rel = "index.html"
    elif url_path.startswith("/static/"):
        rel = url_path[len("/static/"):]
    elif url_path.startswith("/css/") or url_path.startswith("/js/"):
        rel = url_path.lstrip("/")
    else:
        return None

    if not rel or _has_traversal(rel) or rel.startswith("/") or (len(rel) >= 2 and rel[1] == ":"):
        return None

    root = os.path.realpath(STATIC_DIR)
    full = os.path.realpath(os.path.join(root, rel.replace("/", os.sep)))
    try:
        if os.path.commonpath([root, full]) != root:
            return None
    except ValueError:
        return None
    if not os.path.isfile(full):
        return None
    ext = os.path.splitext(full)[1].lower()
    if ext not in MIME_TYPES:
        return None
    return full


class _CoachHandler(BaseHTTPRequestHandler):
    server_version = "TraceCoachHTTP/0.1"

    @property
    def app(self) -> CoachApp:
        return self.server.app  # type: ignore[attr-defined]

    def log_message(self, fmt: str, *args) -> None:
        # 保持测试输出干净；错误通过 JSON 返回，异常在服务端 stderr 简要记录
        if os.environ.get("TRACECOACH_HTTP_DEBUG") == "1":
            super().log_message(fmt, *args)

    # ---- 响应工具 ----
    def _send_bytes(self, status: int, data: bytes, content_type: str, cache: str = "no-store") -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", cache)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _send_json(self, status: int, obj: Any) -> None:
        raw = json.dumps(to_plain(obj), ensure_ascii=False, default=str).encode("utf-8")
        self._send_bytes(status, raw, "application/json; charset=utf-8")

    def _send_error_json(self, status: int, msg: str, code: str = "BAD_REQUEST") -> None:
        self._send_json(status, {"ok": False, "error": msg, "code": code})

    def _read_json_body(self) -> dict:
        length_s = self.headers.get("Content-Length")
        try:
            length = int(length_s) if length_s is not None else 0
        except ValueError as exc:
            raise ValueError("非法 Content-Length") from exc
        if length < 0 or length > 2 * 1024 * 1024:
            raise OverflowError("请求体过大（上限 2MB）")
        raw = self.rfile.read(length) if length > 0 else b""
        if not raw.strip():
            return {}
        try:
            obj = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"请求体不是合法 UTF-8 JSON：{exc}") from exc
        if not isinstance(obj, dict):
            raise ValueError("JSON 请求体必须是对象（dict）")
        return obj

    @staticmethod
    def _pick_body(body: dict, *keys: str) -> Any:
        for k in keys:
            if k in body:
                return body[k]
        return None

    # ---- GET ----
    def do_GET(self) -> None:  # noqa: N802
        raw_target = self.path or "/"
        try:
            if _has_traversal(raw_target):
                self._send_error_json(403, "禁止访问 static 目录以外的路径（目录穿越被拒绝）", "FORBIDDEN")
                return

            parsed = urllib.parse.urlsplit(raw_target)
            path = urllib.parse.unquote(parsed.path)
            qs = urllib.parse.parse_qs(parsed.query)

            if path.startswith("/api/"):
                self._dispatch_get_api(path, qs)
                return

            # 非 API 路径：静态文件或 403/404
            if path == "/" or path.startswith("/static/") or path.startswith("/css/") or path.startswith("/js/") or path == "/index.html":
                full = _safe_static_file(path)
                if full is None:
                    self._send_error_json(404, f"静态文件不存在：{path}", "NOT_FOUND")
                    return
                with open(full, "rb") as f:
                    data = f.read()
                ext = os.path.splitext(full)[1].lower()
                self._send_bytes(200, data, MIME_TYPES.get(ext, "application/octet-stream"), cache="no-cache")
                return

            if path == "/favicon.ico":
                self._send_bytes(204, b"", "image/x-icon")
                return

            self._send_error_json(404, f"未知路径：{path}", "NOT_FOUND")
        except OverflowError as exc:
            self._send_error_json(413, str(exc), "PAYLOAD_TOO_LARGE")
        except Exception as exc:
            self._handle_exc(exc)

    def _dispatch_get_api(self, path: str, qs: dict) -> None:
        if path == "/api/state":
            self.app._ensure_started()
            self._send_json(200, self.app.get_state())
        elif path == "/api/ratlines":
            net = (qs.get("net") or [None])[0]
            limit_s = (qs.get("limit") or ["100"])[0]
            try:
                limit = int(limit_s)
            except ValueError:
                self._send_error_json(400, f"limit 参数必须是整数：{limit_s!r}", "BAD_LIMIT")
                return
            items = self.app.list_ratlines(net_filter=net, limit=limit)
            self._send_json(200, {"ok": True, "ratlines": items, "count": len(items)})
        elif path == "/api/fanout":
            refdes = (qs.get("refdes") or [None])[0]
            self._send_json(200, self.app.fanout_report(refdes=refdes or None))
        elif path == "/api/diff-geometry":
            net = (qs.get("net") or [None])[0]
            peer = (qs.get("peer_net") or [None])[0]
            self._send_json(200, self.app.diff_geometry_report(net=net or None, peer_net=peer or None))
        elif path == "/api/eda-event":
            # 支持嘉立创 SYS_ClientUrl GET 查询参数推送（沙箱内 fetch 被禁用且 SYS_ClientUrl 丢 body）
            body: dict[str, Any] = {}
            raw_p = (qs.get("payload") or [None])[0]
            if raw_p:
                parsed_p = json.loads(str(raw_p))
                if not isinstance(parsed_p, dict):
                    raise ValueError("payload 参数解码后必须是 JSON 对象")
                body = parsed_p
            else:
                body["event_kind"] = (qs.get("event_kind") or [""])[0]
                body["event_type"] = (qs.get("event_type") or [""])[0]
                sids = qs.get("selectedIds") or qs.get("selectedId") or []
                body["selectedIds"] = [str(x) for x in sids if str(x)]
                if (qs.get("token") or [None])[0] is not None:
                    body["token"] = qs.get("token")[0]
            self.app.handle_eda_event(body)
            self._send_json(200, {"ok": True, "received": True})
        elif path == "/api/poll":
            af_raw = (qs.get("autoFollow") or qs.get("auto_follow") or [None])[0]
            auto: Optional[bool] = None
            if af_raw is not None:
                auto = str(af_raw).strip().lower() not in ("0", "false", "no", "off")
            res = self.app.poll_events(auto_follow=auto)
            self._send_json(200, res)
        elif path == "/api/screenshot.png":
            data = self.app.screenshot_png()
            ctype = "image/png" if self.app.mode == "live" else "image/svg+xml; charset=utf-8"
            self._send_bytes(200, data, ctype, cache="no-store")
        elif path in ("/api/board.svg", "/api/snapshot.svg"):
            svg = self.app.snapshot_svg().encode("utf-8")
            self._send_bytes(200, svg, "image/svg+xml; charset=utf-8", cache="no-store")
        else:
            self._send_error_json(404, f"未知 API：GET {path}", "NOT_FOUND")

    # ---- POST ----
    def do_POST(self) -> None:  # noqa: N802
        raw_target = self.path or "/"
        try:
            if _has_traversal(raw_target):
                self._send_error_json(403, "禁止目录穿越", "FORBIDDEN")
                return
            parsed = urllib.parse.urlsplit(raw_target)
            path = urllib.parse.unquote(parsed.path)
            body = self._read_json_body()

            if path == "/api/eda-event":
                self.app.handle_eda_event(body)
                self._send_json(200, {"ok": True, "received": True})
                return

            # 其余 POST 均走业务 API，懒启动会话
            self.app._ensure_started()

            if path == "/api/select":
                near = self._pick_body(body, "near")
                if near is not None and not isinstance(near, (list, tuple, dict)):
                    raise ValueError("near 必须是 [x, y] 或 {x, y}")
                start = self._pick_body(body, "start")
                end = self._pick_body(body, "end")
                if start is not None:
                    _norm_point(start, "start")
                if end is not None:
                    _norm_point(end, "end")
                read_canvas = bool(self._pick_body(body, "read_canvas", "readCanvas") or False)
                res = self.app.select_target(
                    ratline_id=self._pick_body(body, "ratline_id", "ratlineId"),
                    net=body.get("net"),
                    near=near,
                    read_canvas=read_canvas,
                    kind=body.get("kind"),
                    start=start,
                    end=end,
                )
                self._send_json(200, res)

            elif path == "/api/guide":
                current_ma = self._pick_body(body, "current_ma", "currentMa")
                if current_ma is not None:
                    _positive_float(current_ma, "current_ma")
                user_prompt = self._pick_body(body, "user_prompt", "userPrompt")
                if user_prompt is not None and not isinstance(user_prompt, str):
                    raise ValueError("user_prompt 必须是字符串")
                params = body.get("params")
                if params is not None and not isinstance(params, dict):
                    raise ValueError("params 必须是对象")
                res = self.app.guide(current_ma=current_ma, user_prompt=user_prompt, params=params)
                self._send_json(200, res)

            elif path == "/api/inspect":
                simulated_bad = bool(self._pick_body(body, "simulated_bad", "simulatedBad") or False)
                current_ma = self._pick_body(body, "current_ma", "currentMa")
                if current_ma is not None:
                    _positive_float(current_ma, "current_ma")
                extra_tracks = self._pick_body(body, "extra_tracks", "extraTracks")
                if extra_tracks is not None and not isinstance(extra_tracks, list):
                    raise ValueError("extra_tracks 必须是列表")
                peer_net = self._pick_body(body, "peer_net", "peerNet", "diff_peer_net")
                skew_tol = self._pick_body(body, "diff_skew_tol_mil", "diffSkewTolMil")
                if skew_tol is not None:
                    _positive_float(skew_tol, "diff_skew_tol_mil")
                res = self.app.inspect_current(
                    simulated_bad=simulated_bad, current_ma=current_ma, extra_tracks=extra_tracks,
                    peer_net=peer_net, diff_skew_tol_mil=skew_tol,
                )
                self._send_json(200, res)

            elif path == "/api/fanout":
                refdes = self._pick_body(body, "refdes", "designator")
                if refdes is not None and not isinstance(refdes, str):
                    raise ValueError("refdes 必须是字符串器件位号")
                params = body.get("params")
                if params is not None and not isinstance(params, dict):
                    raise ValueError("params 必须是对象")
                self._send_json(200, self.app.fanout_report(refdes=refdes or None, params=params))

            elif path == "/api/diff-geometry":
                net = self._pick_body(body, "net")
                peer = self._pick_body(body, "peer_net", "peerNet")
                if net is not None and not isinstance(net, str):
                    raise ValueError("net 必须是字符串")
                if peer is not None and not isinstance(peer, str):
                    raise ValueError("peer_net 必须是字符串")
                params = body.get("params")
                if params is not None and not isinstance(params, dict):
                    raise ValueError("params 必须是对象")
                self._send_json(200, self.app.diff_geometry_report(net=net or None, peer_net=peer or None, params=params))

            elif path == "/api/apply":
                res = self.app.apply_plan(save=bool(body.get("save", False)))
                self._send_json(200, res)
            elif path == "/api/undo":
                self._send_json(200, self.app.undo())

            elif path == "/api/clear":
                self._send_json(200, self.app.clear_overlay())

            elif path == "/api/show":
                self._send_json(200, self.app.show_on_canvas())

            elif path == "/api/action":
                # 便捷聚合入口：{"action": "select"|"guide"|"inspect"|"apply"|"undo"|"clear"|"show", ...}
                action = str(body.get("action") or "").strip().lower()
                forward = {k: v for k, v in body.items() if k != "action"}
                mapping = {
                    "select": lambda: self.do_post_delegate("/api/select", forward),
                    "guide": lambda: self.do_post_delegate("/api/guide", forward),
                    "inspect": lambda: self.do_post_delegate("/api/inspect", forward),
                    "fanout": lambda: self.do_post_delegate("/api/fanout", forward),
                    "diff_geometry": lambda: self.do_post_delegate("/api/diff-geometry", forward),
                    "diff-geometry": lambda: self.do_post_delegate("/api/diff-geometry", forward),
                    "apply": lambda: self.do_post_delegate("/api/apply", forward),
                    "undo": lambda: self.do_post_delegate("/api/undo", forward),
                    "clear": lambda: self.do_post_delegate("/api/clear", forward),
                    "show": lambda: self.do_post_delegate("/api/show", forward),
                }
                fn = mapping.get(action)
                if fn is None:
                    self._send_error_json(400, f"未知 action：{action!r}", "BAD_ACTION")
                    return
                fn()
            else:
                self._send_error_json(404, f"未知 API：POST {path}", "NOT_FOUND")

        except OverflowError as exc:
            self._send_error_json(413, str(exc), "PAYLOAD_TOO_LARGE")
        except Exception as exc:
            self._handle_exc(exc)

    def do_post_delegate(self, path: str, body: dict) -> None:
        """内部 action 聚合分发（复用路由校验与状态码）。"""
        tmp_body = body

        # 直接复用各路由处理逻辑而不重新读 socket
        if path == "/api/select":
            near = self._pick_body(tmp_body, "near")
            if near is not None and not isinstance(near, (list, tuple, dict)):
                raise ValueError("near 必须是 [x, y] 或 {x, y}")
            start = tmp_body.get("start")
            end = tmp_body.get("end")
            if start is not None:
                _norm_point(start, "start")
            if end is not None:
                _norm_point(end, "end")
            res = self.app.select_target(
                ratline_id=self._pick_body(tmp_body, "ratline_id", "ratlineId"),
                net=tmp_body.get("net"),
                near=near,
                read_canvas=bool(self._pick_body(tmp_body, "read_canvas", "readCanvas") or False),
                kind=tmp_body.get("kind"),
                start=start,
                end=end,
            )
        elif path == "/api/guide":
            cm = self._pick_body(tmp_body, "current_ma", "currentMa")
            if cm is not None:
                _positive_float(cm, "current_ma")
            params = tmp_body.get("params")
            if params is not None and not isinstance(params, dict):
                raise ValueError("params 必须是对象")
            res = self.app.guide(
                current_ma=cm,
                user_prompt=self._pick_body(tmp_body, "user_prompt", "userPrompt"),
                params=params,
            )
        elif path == "/api/inspect":
            cm = self._pick_body(tmp_body, "current_ma", "currentMa")
            if cm is not None:
                _positive_float(cm, "current_ma")
            et = self._pick_body(tmp_body, "extra_tracks", "extraTracks")
            if et is not None and not isinstance(et, list):
                raise ValueError("extra_tracks 必须是列表")
            skew_tol = self._pick_body(tmp_body, "diff_skew_tol_mil", "diffSkewTolMil")
            if skew_tol is not None:
                _positive_float(skew_tol, "diff_skew_tol_mil")
            res = self.app.inspect_current(
                simulated_bad=bool(self._pick_body(tmp_body, "simulated_bad", "simulatedBad") or False),
                current_ma=cm,
                extra_tracks=et,
                peer_net=self._pick_body(tmp_body, "peer_net", "peerNet", "diff_peer_net"),
                diff_skew_tol_mil=skew_tol,
            )
        elif path == "/api/fanout":
            refdes = self._pick_body(tmp_body, "refdes", "designator")
            if refdes is not None and not isinstance(refdes, str):
                raise ValueError("refdes 必须是字符串器件位号")
            params = tmp_body.get("params")
            if params is not None and not isinstance(params, dict):
                raise ValueError("params 必须是对象")
            res = self.app.fanout_report(refdes=refdes or None, params=params)
        elif path == "/api/diff-geometry":
            net = self._pick_body(tmp_body, "net")
            peer = self._pick_body(tmp_body, "peer_net", "peerNet")
            if net is not None and not isinstance(net, str):
                raise ValueError("net 必须是字符串")
            if peer is not None and not isinstance(peer, str):
                raise ValueError("peer_net 必须是字符串")
            params = tmp_body.get("params")
            if params is not None and not isinstance(params, dict):
                raise ValueError("params 必须是对象")
            res = self.app.diff_geometry_report(net=net or None, peer_net=peer or None, params=params)
        elif path == "/api/apply":
            res = self.app.apply_plan(save=bool(tmp_body.get("save", False)))
        elif path == "/api/undo":
            res = self.app.undo()
        elif path == "/api/clear":
            res = self.app.clear_overlay()
        elif path == "/api/show":
            res = self.app.show_on_canvas()
        else:
            raise ValueError(f"未知转发路径 {path}")
        self._send_json(200, res)

    def do_PUT(self) -> None:  # noqa: N802
        self._send_error_json(405, "仅支持 GET/POST 方法", "METHOD_NOT_ALLOWED")

    def do_DELETE(self) -> None:  # noqa: N802
        self._send_error_json(405, "仅支持 GET/POST 方法", "METHOD_NOT_ALLOWED")

    def _handle_exc(self, exc: Exception) -> None:
        if isinstance(exc, PermissionError):
            self._send_error_json(403, str(exc) or "无权限", "FORBIDDEN")
        elif isinstance(exc, OverflowError):
            self._send_error_json(413, str(exc), "PAYLOAD_TOO_LARGE")
        elif isinstance(exc, (ValueError, TypeError, KeyError, FileNotFoundError)):
            msg = str(exc) or type(exc).__name__
            self._send_error_json(400, msg, "BAD_REQUEST")
        else:
            self.app._log(f"服务端处理异常 {type(exc).__name__}: {exc}")
            if os.environ.get("TRACECOACH_HTTP_DEBUG") == "1":
                traceback.print_exc()
            self._send_error_json(500, f"{type(exc).__name__}: {exc}", "INTERNAL_ERROR")


def create_http_server(app: CoachApp, host: str = "127.0.0.1", port: int = 0) -> ThreadingHTTPServer:
    """创建未启动 serve_forever 的多线程 HTTP 服务器，``server.server_address[1]`` 为实际端口。"""
    if not isinstance(app, CoachApp):
        raise TypeError("create_http_server 的第一个参数必须是 CoachApp 实例")
    srv = _CoachThreadingHTTPServer((host, int(port)), _CoachHandler, app)
    return srv


def run_server(
    project_path: str,
    offline_only: bool = False,
    headless: bool = True,
    port: int = 0,
    open_browser: bool = True,
) -> tuple[CoachApp, ThreadingHTTPServer]:
    """启动交互窗口服务（后台守护线程运行 serve_forever）并返回 (app, server)。"""
    app = CoachApp(project_path, offline_only=offline_only, headless=headless)
    app.start_session()
    server = create_http_server(app, host="127.0.0.1", port=port)
    actual_port = server.server_address[1]
    if not app.offline_only:
        app.start_event_push(actual_port)

    t = threading.Thread(target=server.serve_forever, name="tracecoach-run-server", daemon=True)
    t.start()

    url = f"http://127.0.0.1:{actual_port}/"
    app._log(f"HTTP 服务已启动：{url}")
    if open_browser:
        try:
            webbrowser.open(url)
        except Exception:
            pass
    return app, server


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="TraceCoach · 画布布线私教交互窗口服务")
    ap.add_argument("--project", required=True, help=".eprj3 文件路径或所在工程目录")
    ap.add_argument("--offline-only", action="store_true", help="纯离线模式，不连接嘉立创")
    ap.add_argument("--headless", dest="headless", action="store_true", default=True, help="live 无头模式（默认）")
    ap.add_argument("--no-headless", dest="headless", action="store_false", help="live 可见编辑器窗口")
    ap.add_argument("--in-place", action="store_true", help="live 不复制临时目录（危险，默认关闭）")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=0, help="HTTP 端口，0 表示自动选择")
    ap.add_argument("--token", default=None, help="可选：事件推送 token")
    ap.add_argument("--no-browser", action="store_true", help="不自动打开浏览器")
    args = ap.parse_args(argv)

    app = CoachApp(
        args.project,
        offline_only=args.offline_only,
        headless=args.headless,
        in_place=args.in_place,
        token=args.token,
    )
    try:
        app.start_session()
    except Exception as exc:
        if args.offline_only:
            raise
        print(f"live 会话启动失败，自动切换到离线演示模式：{exc}", flush=True)
        app.offline_only = True
        app.fallback_reason = str(exc)
        app.start_session()

    server = create_http_server(app, host=args.host, port=args.port)
    actual_port = server.server_address[1]
    if not app.offline_only:
        app.start_event_push(actual_port)
    url = f"http://127.0.0.1:{actual_port}/"
    print(f"TraceCoach 交互窗口：{url}", flush=True)
    print(f"运行模式：{'离线演示模式（未连接 EDA 画布）' if app.offline_only else 'live 嘉立创画布联动'}", flush=True)
    if not args.no_browser:
        try:
            webbrowser.open(url)
        except Exception:
            pass
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        app.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
