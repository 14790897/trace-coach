"""LLM 策略 JSON 白名单校验护栏（绝不抛异常，不校验通过绝不放行）。"""
from __future__ import annotations

import math

from tracecoach.model import BoardModel, StrategySpec


def _is_num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _is_int_like(v) -> bool:
    return _is_num(v) and float(v).is_integer()


def _clean_str_list(value, field_name: str, errors: list[str]) -> list[str]:
    """校验 list[str]，截断到最多 12 条、每条最多 300 字。"""
    if not isinstance(value, list) or any(not isinstance(x, str) for x in value):
        errors.append(f"{field_name} 必须为 list[str]")
        return []
    return [x[:300] for x in value[:12]]


def validate_strategy(data: dict, board: BoardModel, net: str, topology=None) -> tuple[StrategySpec | None, list[str]]:
    """校验 LLM 提议的策略字典，返回 (StrategySpec | None, errors)。

    所有字段类型/范围/白名单不符均记录 error 并返回 None；本函数绝不向外抛异常。
    """
    try:
        errors: list[str] = []
        if not isinstance(data, dict):
            return None, [f"LLM 策略输出不是 JSON 对象(dict)，实际类型 {type(data).__name__}"]

        # 1. via_refdes：最多 5 个字符串，且器件存在并有同网络焊盘
        via_refdes: list[str] = []
        raw_via = data.get("via_refdes")
        if raw_via is not None:
            if not isinstance(raw_via, list) or any(not isinstance(x, str) or not x.strip() for x in raw_via):
                errors.append("via_refdes 必须为字符串列表（元素为非空 refdes）")
            elif len(raw_via) > 5:
                errors.append(f"via_refdes 数量 {len(raw_via)} 超过上限 5")
            else:
                comp_refdes = {c.refdes for c in (board.components or [])}
                seen: set[str] = set()
                for ref in raw_via:
                    if ref in seen:
                        continue
                    seen.add(ref)
                    if ref not in comp_refdes:
                        errors.append(f"via_refdes 中的器件 {ref} 在 board.components 中不存在")
                        continue
                    has_net_pad = any(p.refdes == ref and p.net == net for p in (board.pads or []))
                    if not has_net_pad:
                        errors.append(f"via_refdes 中的器件 {ref} 没有网络 {net} 的焊盘（拒绝异网器件）")
                    else:
                        via_refdes.append(ref)

        # 2. 数值范围
        min_w = 10.0
        if "min_width_mil" in data and data["min_width_mil"] is not None:
            v = data["min_width_mil"]
            if not _is_num(v) or not (2.0 <= float(v) <= 500.0):
                errors.append(f"min_width_mil={v!r} 超出允许范围 [2, 500] 或不是数值")
            else:
                min_w = float(v)

        gap = 8.0
        if "track_gap_mil" in data and data["track_gap_mil"] is not None:
            v = data["track_gap_mil"]
            if not _is_num(v) or not (2.0 <= float(v) <= 100.0):
                errors.append(f"track_gap_mil={v!r} 超出允许范围 [2, 100] 或不是数值")
            else:
                gap = float(v)

        rec_vias = 0
        if "recommended_vias" in data and data["recommended_vias"] is not None:
            v = data["recommended_vias"]
            if not _is_int_like(v) or not (0 <= int(v) <= 32):
                errors.append(f"recommended_vias={v!r} 必须为 [0, 32] 内整数")
            else:
                rec_vias = int(v)

        # 3. 字符串与字符串列表字段
        summary = ""
        if "summary" in data and data["summary"] is not None:
            if not isinstance(data["summary"], str):
                errors.append("summary 必须为 str")
            else:
                summary = data["summary"][:300]

        role = ""
        if "role" in data and data["role"] is not None:
            if not isinstance(data["role"], str):
                errors.append("role 必须为 str")
            else:
                role = data["role"]

        explain_points: list[str] = []
        if "explain_points" in data and data["explain_points"] is not None:
            explain_points = _clean_str_list(data["explain_points"], "explain_points", errors)

        warnings: list[str] = []
        if "warnings" in data and data["warnings"] is not None:
            warnings = _clean_str_list(data["warnings"], "warnings", errors)

        avoid_sources: list[str] = []
        if "avoid_sources" in data and data["avoid_sources"] is not None:
            avoid_sources = _clean_str_list(data["avoid_sources"], "avoid_sources", errors)

        if errors:
            return None, errors

        spec = StrategySpec(
            role=role,
            summary=summary,
            explain_points=explain_points,
            via_refdes=via_refdes,
            min_width_mil=min_w,
            track_gap_mil=gap,
            recommended_vias=rec_vias,
            avoid_sources=avoid_sources,
            warnings=warnings,
        )
        return spec, []
    except Exception as exc:  # 双保险：任何意外都不外抛
        return None, [f"策略校验内部异常: {type(exc).__name__}: {exc}"]
