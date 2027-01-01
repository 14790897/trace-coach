"""LLM strategy proposer for TraceCoach.

The LLM only proposes circuit strategy and explanations (role, summary,
explain_points, whitelisted ``via_refdes``, width/gap/via hints, warnings).
Exact geometry, coordinates, routing and clearance decisions stay in the
deterministic geometry engine.
"""
from __future__ import annotations

import json
from typing import Any

from .providers import LLMError

_SYSTEM_PROMPT = """你是 TraceCoach（画布布线私教）的 PCB 布线策略顾问。
只输出一个严格的 JSON 对象，不要输出 Markdown 代码围栏或多余文字。
输出字段要求：
- role: 字符串，目标连线角色（如 decoupling、power、signal、ground、i2c、cc 等）。
- summary: 字符串，一句话概括布线策略。
- explain_points: 字符串数组，逐条用通俗中文解释电路原因（去耦先后、回流路径、上拉/下拉作用等）。
- via_refdes: 字符串数组，按建议经过顺序列出途经器件位号；**只能从 context.allowed_via_refdes 白名单中选取**，绝不编造器件位号，不要输出坐标。若无合适器件或不需要途经器件则给空数组 []。
- min_width_mil: 数字，建议最小线宽（单位 mil，正数）。
- track_gap_mil: 数字，建议线间距（单位 mil，正数）。
- recommended_vias: 整数，建议换层过孔数量（>=0）。
- avoid_sources: 字符串数组，建议避开的干扰源标签（如 SW 节点、晶振等）。
- warnings: 字符串数组，必须完整保留 context.safety_warnings 中的所有安全告警，可补充风险提示，不得删除或篡改已有安全告警。
严格遵守电路安全约束与 context 中给出的工程约束。"""


class LLMStrategyPlanner:
    """Wrap a ``complete_json(system_prompt, user_prompt)`` provider."""

    def __init__(self, provider: Any, provider_name: str = "") -> None:
        self.provider = provider
        self.provider_name = provider_name or getattr(provider, "name", "") or type(provider).__name__

    def propose(self, context: dict[str, Any], user_prompt: str | None = None) -> dict[str, Any]:
        """Ask the configured provider for a strategy JSON dict.

        The user message carries the JSON-serialized ``context`` followed by the
        optional extra ``user_prompt``.
        """
        user_content = json.dumps(context, ensure_ascii=False)
        if user_prompt:
            user_content += "\n\n用户补充要求：\n" + str(user_prompt)
        result = self.provider.complete_json(_SYSTEM_PROMPT, user_content)
        if not isinstance(result, dict):
            raise LLMError("parse", provider=self.provider_name, message="strategy proposal is not a JSON object")
        return result
