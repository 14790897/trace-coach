"""TraceCoach 嘉立创EDA（lceda-pro CLI）连接、叠加绘制与会话封装模块。"""
from tracecoach.eda.cli_client import (
    CliError,
    CliNotFoundError,
    EdaOperationError,
    LcedaCli,
    find_cli,
)
from tracecoach.eda.overlay import inspect_to_overlay_shapes, plan_to_overlay_shapes
from tracecoach.eda.session import EdaSession, board_from_snapshot_dict, target_from_selection_dict

__all__ = [
    "CliError",
    "CliNotFoundError",
    "EdaOperationError",
    "LcedaCli",
    "find_cli",
    "EdaSession",
    "board_from_snapshot_dict",
    "target_from_selection_dict",
    "plan_to_overlay_shapes",
    "inspect_to_overlay_shapes",
]
