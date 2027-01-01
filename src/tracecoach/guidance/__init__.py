"""TraceCoach 指导策略与主编排模块（纯标准库）。"""
from tracecoach.guidance.schema import validate_strategy
from tracecoach.guidance.rules import derive_avoid_zones, local_strategy
from tracecoach.guidance.coach import Coach, make_guidance_plan

__all__ = [
    "validate_strategy",
    "derive_avoid_zones",
    "local_strategy",
    "Coach",
    "make_guidance_plan",
]
