"""TraceCoach PCB 几何与电气计算模块（纯标准库）。"""
from tracecoach.pcb.roles import ROLE_LABELS, classify_net, classify_selection
from tracecoach.pcb.current import (
    estimate_net_current_ma,
    trace_width_for_current,
    via_recommendation,
)
from tracecoach.pcb.router import (
    plan_route,
    point_to_segment_dist,
    polyline_length,
    segment_intersects_rect,
)
from tracecoach.pcb.inspector import inspect_tracks
from tracecoach.pcb.diff_length import (
    analyze_net_length,
    evaluate_diff_pair,
    find_diff_pair,
)

__all__ = [
    "ROLE_LABELS",
    "classify_net",
    "classify_selection",
    "estimate_net_current_ma",
    "trace_width_for_current",
    "via_recommendation",
    "plan_route",
    "point_to_segment_dist",
    "polyline_length",
    "segment_intersects_rect",
    "inspect_tracks",
    "analyze_net_length",
    "evaluate_diff_pair",
    "find_diff_pair",
]
