"""EasyEDA Pro V3 日志流（.esch2 / .epcb2）重放与文档记录工具。

每行格式：``outerJSON || innerJSON |``。
- ``outerJSON`` 含 ``type``、``ticket``、``id``（DOCHEAD 无 id）。
- ``innerJSON`` 为空串（形如 ``|||`` 或 ``||""|``）表示删除墓碑。
- 同一文档内按 ``(type, id)`` 重放：ticket 大者胜，ticket 相同则 client 字符串小者胜。
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Optional


@dataclass
class DocBlock:
    """一个 DOCHEAD 起始的逻辑文档块。"""

    doc_type: str
    uuid: str
    client: str
    header: dict
    records: dict  # (type, id_str) -> (ticket, inner_dict_or_None)


def _to_int(value: Any, default: int = 0) -> int:
    try:
        if value is None or isinstance(value, bool):
            return default
        return int(value)
    except (TypeError, ValueError):
        try:
            return int(float(str(value)))
        except (TypeError, ValueError):
            return default


def _parse_line(line: str) -> tuple[Optional[dict], Any, bool]:
    """解析单行日志，返回 (outer, inner_or_None, ok)。墓碑时 inner 为 None。"""
    s = line.strip("\r\n \t\ufeff")
    if not s:
        return None, None, False
    outer_s, sep, inner_s = s.partition("||")
    if not sep:
        return None, None, False
    try:
        outer = json.loads(outer_s)
    except (ValueError, TypeError):
        return None, None, False
    if not isinstance(outer, dict) or not outer.get("type"):
        return None, None, False

    if inner_s.endswith("|"):
        inner_s = inner_s[:-1]
    inner_s = inner_s.strip()
    if not inner_s or inner_s == '""' or inner_s == "null":
        return outer, None, True
    try:
        inner = json.loads(inner_s)
    except (ValueError, TypeError):
        return None, None, False
    if not isinstance(inner, dict):
        return outer, None, True
    return outer, inner, True


def _put_record(records: dict, clients: dict, key: tuple[str, str], ticket: int, client: str, inner: Any) -> None:
    """按最终一致性规则写入一条重放记录（墓碑也保留）。"""
    prev = records.get(key)
    if prev is None:
        records[key] = (ticket, inner)
        clients[key] = client
        return
    prev_t = prev[0]
    prev_c = clients.get(key, "")
    if ticket > prev_t or (ticket == prev_t and client <= prev_c):
        records[key] = (ticket, inner)
        clients[key] = client


def replay_documents(text: str) -> list[DocBlock]:
    """将 .esch2/.epcb2 全文重放为按出现顺序排列的 DocBlock 列表。"""
    if text.startswith("\ufeff"):
        text = text[1:]
    docs: list[DocBlock] = []
    cur: Optional[DocBlock] = None
    cur_clients: dict[tuple[str, str], str] = {}

    for raw_line in text.splitlines():
        outer, inner, ok = _parse_line(raw_line)
        if not ok or outer is None:
            continue
        rtype = str(outer.get("type"))
        if rtype == "DOCHEAD":
            header = inner if isinstance(inner, dict) else {}
            client = str(header.get("client") or outer.get("client") or "")
            cur = DocBlock(
                doc_type=str(header.get("docType") or ""),
                uuid=str(header.get("uuid") or ""),
                client=client,
                header=header,
                records={},
            )
            docs.append(cur)
            cur_clients = {}
            continue
        if cur is None:
            continue
        oid = outer.get("id")
        key = (rtype, oid if isinstance(oid, str) else ("" if oid is None else str(oid)))
        t_raw = outer.get("ticket")
        ticket = t_raw if isinstance(t_raw, int) and not isinstance(t_raw, bool) else _to_int(t_raw, 0)
        rec_client = str(outer.get("client") or cur.client or "")
        _put_record(cur.records, cur_clients, key, ticket, rec_client, inner)
    return docs


def merge_doc_blocks(blocks: list[DocBlock]) -> DocBlock:
    """合并多个同一逻辑文档的 DocBlock（按 ticket/client 最终一致性规则）。"""
    if not blocks:
        raise ValueError("merge_doc_blocks 需要非空列表")
    base = blocks[-1]
    merged = DocBlock(
        doc_type=base.doc_type,
        uuid=base.uuid,
        client=base.client,
        header=dict(base.header or {}),
        records={},
    )
    clients: dict[tuple[str, str], str] = {}
    for b in blocks:
        bc = str(b.client or "")
        for k, item in b.records.items():
            ticket, inner = item
            _put_record(merged.records, clients, k, ticket, bc, inner)
    return merged


def alive_items(doc: DocBlock) -> list[tuple[str, str, dict]]:
    """返回文档内全部活记录 ``[(type, id, inner_dict), ...]``（已按类型与 id 排序）。"""
    records = doc.records if isinstance(doc, DocBlock) else dict(doc.get("records") or {})
    out: list[tuple[str, str, dict]] = []
    for (rtype, oid), item in sorted(records.items(), key=lambda kv: kv[0]):
        if not item:
            continue
        inner = item[1] if isinstance(item, (tuple, list)) and len(item) >= 2 else item
        if isinstance(inner, dict):
            out.append((rtype, oid, inner))
    return out


def read_documents(path: str) -> list[DocBlock]:
    """从 UTF-8 文件读取日志流并重放。"""
    with open(path, "r", encoding="utf-8-sig", errors="replace") as f:
        text = f.read()
    return replay_documents(text)


def block_doc_type(d: Any) -> str:
    """兼容 DocBlock 或 dict 形式提取 docType。"""
    if isinstance(d, DocBlock):
        return d.doc_type
    if isinstance(d, dict):
        if "doc_type" in d:
            return str(d.get("doc_type") or "")
        h = d.get("header") or {}
        if isinstance(h, dict):
            return str(h.get("docType") or d.get("docType") or "")
        return str(d.get("docType") or "")
    return ""


def block_uuid(d: Any) -> str:
    """兼容 DocBlock 或 dict 形式提取文档 uuid。"""
    if isinstance(d, DocBlock):
        return d.uuid
    if isinstance(d, dict):
        if "uuid" in d and not isinstance(d.get("uuid"), dict):
            return str(d.get("uuid") or "")
        h = d.get("header") or {}
        if isinstance(h, dict):
            return str(h.get("uuid") or "")
    return ""
