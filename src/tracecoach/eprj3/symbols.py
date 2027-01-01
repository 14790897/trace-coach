"""SYMBOL / DEVICE 库文档解析（从 .esch2 或 .epcb2 重放结果中提取）。"""
from __future__ import annotations

from typing import Any

from .logdoc import DocBlock, alive_items, block_doc_type, merge_doc_blocks


def _fmt_str(val: Any) -> str:
    """把引脚编号/名称统一转成干净字符串（整数浮点不带 .0）。"""
    if val is None:
        return ""
    if isinstance(val, float) and val.is_integer():
        return str(int(val))
    return str(val).strip()


def _group_blocks_by_uuid(docs: list, doc_type: str) -> dict[str, list[DocBlock]]:
    grouped: dict[str, list[DocBlock]] = {}
    for d in docs or []:
        if block_doc_type(d) != doc_type:
            continue
        if not isinstance(d, DocBlock):
            continue
        grouped.setdefault(d.uuid or "", []).append(d)
    return grouped


def _symbol_from_block(block: DocBlock) -> dict:
    """从单个 SYMBOL 文档块解析 title、part_ids 和 pins。"""
    title = ""
    meta_doc_type: Any = None
    meta_tags: list = []
    part_ids: list[str] = []
    raw_pins: list[tuple[str, dict]] = []
    pin_attrs: dict[str, dict[str, Any]] = {}

    for rtype, oid, inn in alive_items(block):
        if rtype == "META":
            if not title and inn.get("title") is not None:
                title = str(inn.get("title") or "")
            if meta_doc_type is None and inn.get("docType") is not None:
                meta_doc_type = inn.get("docType")
            if isinstance(inn.get("tags"), list):
                meta_tags = list(inn.get("tags"))
        elif rtype == "PART":
            part_ids.append(oid)
        elif rtype == "PIN":
            raw_pins.append((oid, inn))
        elif rtype == "ATTR":
            pid = inn.get("parentId")
            if pid is not None and inn.get("key") is not None:
                pin_attrs.setdefault(str(pid), {})[str(inn.get("key"))] = inn.get("value")

    pins: list[dict] = []
    pin_part_ids: list[str] = []
    for oid, inn in raw_pins:
        x = inn.get("x")
        if x is None:
            x = inn.get("dotX", 0)
        y = inn.get("y")
        if y is None:
            y = inn.get("dotY", 0)
        try:
            xf = float(x or 0)
            yf = float(y or 0)
        except (TypeError, ValueError):
            xf, yf = 0.0, 0.0
        try:
            length = float(inn.get("length") or 0)
        except (TypeError, ValueError):
            length = 0.0
        try:
            rotation = float(inn.get("rotation") or 0)
        except (TypeError, ValueError):
            rotation = 0.0
        part_id = _fmt_str(inn.get("partId"))
        if part_id and part_id not in pin_part_ids:
            pin_part_ids.append(part_id)
        a = pin_attrs.get(oid, {})
        pins.append(
            {
                "id": oid,
                "x": xf,
                "y": yf,
                "length": length,
                "rotation": rotation,
                "partId": part_id,
                "num": _fmt_str(a.get("Pin Number", "")),
                "name": _fmt_str(a.get("Pin Name", "")),
            }
        )

    if not part_ids:
        part_ids = pin_part_ids

    return {
        "uuid": block.uuid,
        "title": title,
        "part_ids": list(part_ids),
        "pins": pins,
        "doc_type": meta_doc_type,
        "tags": meta_tags,
    }


def parse_symbols(docs: list) -> dict[str, dict]:
    """解析所有 SYMBOL 文档，返回 ``{symbol_uuid: {uuid, title, part_ids, pins}}``。"""
    out: dict[str, dict] = {}
    for uuid, blocks in _group_blocks_by_uuid(docs, "SYMBOL").items():
        merged = blocks[0] if len(blocks) == 1 else merge_doc_blocks(blocks)
        entry = _symbol_from_block(merged)
        key = uuid or merged.uuid
        if key:
            out[key] = entry
    return out


def parse_device_metas(docs: list) -> dict[str, dict]:
    """解析所有 DEVICE 文档，返回 ``{device_uuid: META.attributes + {'_title': title}}``。"""
    out: dict[str, dict] = {}
    for uuid, blocks in _group_blocks_by_uuid(docs, "DEVICE").items():
        merged = blocks[0] if len(blocks) == 1 else merge_doc_blocks(blocks)
        attrs: dict[str, Any] = {}
        title = ""
        for rtype, oid, inn in alive_items(merged):
            if rtype == "META":
                title = str(inn.get("title") or "")
                raw_attrs = inn.get("attributes")
                if isinstance(raw_attrs, dict):
                    attrs = dict(raw_attrs)
                break
        attrs["_title"] = title
        key = uuid or merged.uuid
        if key:
            out[key] = attrs
    return out
