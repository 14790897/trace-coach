"""TraceCoach 本地交互指导窗口（纯标准库 HTTP 服务 + 零构建原生 ES Module 前端）。"""
from __future__ import annotations

__all__ = ["CoachApp", "create_http_server", "run_server"]


def __getattr__(name: str):
    # 延迟导入，避免仅 import tracecoach.ui 时加载 http.server 与 EDA 会话模块
    if name in __all__:
        from . import server as _server

        return getattr(_server, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
