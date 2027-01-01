"""Minimal ``.eprj3`` folder-project skeleton writer for EasyEDA Pro.

Record shapes and preamble conventions are adapted from the MIT-licensed
``easyeda-eprj3`` skill (``scripts/init.js`` / ``scripts/lib/eprj3.js`` /
``scripts/lib/pcb-preamble.js``) and cross-checked with the local reference
project in ``.tmp/skel1`` and ``lceda-pro format validate``.

Layout produced under ``root_dir``::

    <root_dir>/<name>.eprj3
    <root_dir>/sch/Schematic1/Schematic1.ecfg
    <root_dir>/sch/Schematic1/Schematic1.evar   (empty)
    <root_dir>/sch/Schematic1/P1.esch2
    <root_dir>/pcb/PCB1.epcb2

``Board1`` is shared by the schematic and the PCB so ``importChanges`` works.
Coordinates: schematic source units are 10 mil (0.01 in); PCB units are mil with
Y pointing up and the board rectangle spanning ``x in [0, W]``, ``y in [-H, 0]``
(POLY rect path ``["R", 0, 0, W, H, 0, 0]``: anchor is min-x / max-y corner and
``h`` extends toward ``-y``).
"""
from __future__ import annotations

import json
import os
import time
import uuid
from typing import Any

SCHEMATIC_NAME = "Schematic1"
SHEET_TITLE = "P1"
PCB_TITLE = "PCB1"
BOARD_TITLE = "Board1"

# (layerId, layerType, layerName, use, show, activeColor, activateTransparency, inactiveColor, inactiveTransparency)
_LAYERS: list[tuple[Any, ...]] = [
    (1, "TOP", "Top Layer", True, True, "#ff0000", 1, "#7f0000", 1),
    (2, "BOTTOM", "Bottom Layer", True, True, "#0000ff", 1, "#00007f", 1),
    (3, "TOP_SILK", "Top Silkscreen Layer", True, True, "#ffcc00", 1, "#7f6600", 1),
    (4, "BOT_SILK", "Bottom Silkscreen Layer", True, True, "#66cc33", 1, "#336619", 1),
    (5, "TOP_SOLDER_MASK", "Top Solder Mask Layer", True, True, "#800080", 0.7, "#400040", 1),
    (6, "BOT_SOLDER_MASK", "Bottom Solder Mask Layer", True, True, "#aa00ff", 0.7, "#55007f", 1),
    (7, "TOP_PASTE_MASK", "Top Paste Mask Layer", True, True, "#808080", 1, "#404040", 1),
    (8, "BOT_PASTE_MASK", "Bottom Paste Mask Layer", True, True, "#800000", 1, "#400000", 1),
    (9, "TOP_ASSEMBLY", "Top Assembly Layer", True, True, "#33cc99", 1, "#19664c", 1),
    (10, "BOT_ASSEMBLY", "Bottom Assembly Layer", True, True, "#5555ff", 1, "#2a2a7f", 1),
    (11, "OUTLINE", "Board Outline Layer", True, True, "#ff00ff", 1, "#7f007f", 1),
    (12, "MULTI", "Multi-Layer", True, True, "#c0c0c0", 1, "#606060", 1),
    (13, "DOCUMENT", "Document Layer", True, True, "#ffffff", 1, "#7f7f7f", 1),
]

_PRIMITIVE_KEYS = [
    "ALL", "COMPONENT", "PROPERTY", "TRACK", "FPC_STIFFENER", "TESTPOINT",
    "PAD", "VIA", "SUTUREHOLE", "TEXT", "IMAGE", "PICTURE", "DIMENSION",
    "BOARDOUTLINE", "SLOTREGION", "COPPEROUTLINE", "COPPERFILLED", "FILLREGIEN",
    "PROHIBITEDREGION", "LINE", "CONSTRAINT", "NETWORK", "TEARDROP", "GROUP",
    "LOCKED", "UNLOCKED", "COMPONENTSILK", "RATLINE", "PLANE", "PARTITION",
]


def _num(v: float) -> int | float:
    f = float(v)
    return int(f) if f.is_integer() else f


def _rec(rtype: str, body: dict[str, Any] | None, ticket: int, rid: str | None = None) -> str:
    head: dict[str, Any] = {"type": rtype}
    if rtype != "DOCHEAD":
        head["ticket"] = ticket
        head["id"] = rid if rid is not None else rtype
    payload = json.dumps(body, ensure_ascii=False, separators=(",", ":")) if body else ""
    return f"{json.dumps(head, separators=(',', ':'))}||{payload}|"


def _dochead(doc_type: str, client: str, doc_uuid: str, ms: int, edit_version: str = "2.3.0") -> str:
    body = {
        "docType": doc_type,
        "client": client,
        "uuid": doc_uuid,
        "updateTime": ms,
        "version": str(ms),
        "editVersion": edit_version,
        "user": {},
    }
    return _rec("DOCHEAD", body, 1)


def _write_text(path: str, text: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)


def _build_ecfg(sch_uuid: str, board_uuid: str, ms: int, client: str) -> str:
    doc = _dochead("SCH", client, sch_uuid, ms)
    meta = _rec("META", {"title": SCHEMATIC_NAME, "source": "", "board": board_uuid, "zIndex": None}, 1, "META")
    return doc + "\n" + meta + "\n"


def _build_esch2(sheet_uuid: str, sch_uuid: str, ms: int, client: str) -> str:
    lines = [
        _dochead("SCH_PAGE", client, sheet_uuid, ms),
        _rec("CANVAS", {"originX": 0, "originY": 0, "yAxisDirection": "up"}, 1, "CANVAS"),
        _rec("META", {
            "title": SHEET_TITLE,
            "schematic": sch_uuid,
            "source": "",
            "zIndex": 1,
        }, 2, "META"),
    ]
    return "\n".join(lines) + "\n"


def _build_epcb2(pcb_uuid: str, board_uuid: str, w_mil: float, h_mil: float, ms: int, client: str) -> str:
    w, h = _num(w_mil), _num(h_mil)
    lines: list[str] = [
        _dochead("PCB", client, pcb_uuid, ms),
        _rec("META", {
            "title": PCB_TITLE,
            "parent": "",
            "source": "",
            "board": board_uuid,
            "zIndex": None,
        }, 2, "META"),
    ]
    ticket = 10
    for key in _PRIMITIVE_KEYS:
        pick = key not in ("ALL", "NETWORK", "RATLINE", "PLANE", "PARTITION")
        lines.append(_rec("PRIMITIVE", {"display": True, "pick": pick}, ticket, json.dumps(["PRIMITIVE", key], separators=(",", ":"))))
        ticket += 1
    lines.append(_rec("CANVAS", {
        "originX": 0,
        "originY": 0,
        "unit": "mil",
        "gridXSize": 5,
        "gridYSize": 5,
        "snapXSize": 5,
        "snapYSize": 5,
        "altSnapXSize": 1,
        "altSnapYSize": 1,
        "gridType": "GRID",
        "multiGridType": "NONE",
        "multiGridRatio": 5,
        "highlightValue": 0.5,
        "layerBrightness": "NORMAL",
    }, ticket, "CANVAS"))
    ticket += 1
    for layer_id, layer_type, layer_name, use, show, ac, at, ic, it in _LAYERS:
        body = {
            "layerId": layer_id,
            "layerType": layer_type,
            "layerName": layer_name,
            "use": use,
            "show": show,
            "locked": False,
            "activeColor": ac,
            "activateTransparency": at,
            "inactiveColor": ic,
            "inactiveTransparency": it,
        }
        lines.append(_rec("LAYER", body, ticket, json.dumps(["LAYER", layer_id])))
        ticket += 1
    lines.append(_rec("ACTIVE_LAYER", {"layerId": 1}, ticket, "ACTIVE_LAYER"))
    ticket += 1
    # Empty NET placeholder record (body intentionally empty, as in client files).
    lines.append(_rec("NET", None, ticket, json.dumps(["NET", ""])))
    ticket += 1
    # Rectangle anchor (0, 0) is min-x / max-y; H extends toward -y => y in [-H, 0].
    lines.append(_rec("POLY", {
        "partitionId": "",
        "groupId": 0,
        "netName": "",
        "layerId": 11,
        "width": 10,
        "path": ["R", 0, 0, w, h, 0, 0],
        "locked": False,
        "zIndex": -1,
        "polyType": "BOARD_OUTLINE",
    }, ticket, uuid.uuid4().hex[:16]))
    return "\n".join(lines) + "\n"


def write_skeleton(
    root_dir: str,
    name: str,
    board_w_mil: float = 2200.0,
    board_h_mil: float = 1500.0,
) -> str:
    """Write a minimal ``.eprj3`` project into ``root_dir`` and return the index file path."""
    if not name:
        raise ValueError("project name must be non-empty")
    if board_w_mil <= 0 or board_h_mil <= 0:
        raise ValueError("board_w_mil and board_h_mil must be positive")

    root_dir = os.path.abspath(root_dir)
    os.makedirs(root_dir, exist_ok=True)

    ms = int(time.time() * 1000)
    owner_uuid = uuid.uuid4().hex
    client = owner_uuid[:16]
    board_uuid = uuid.uuid4().hex[:16]
    sch_uuid = uuid.uuid4().hex[:16]
    sheet_uuid = uuid.uuid4().hex[:16]
    pcb_uuid = uuid.uuid4().hex[:16]

    index = {
        "name": name,
        "owner_uuid": owner_uuid,
        "creator_uuid": owner_uuid,
        "created_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ms / 1000)),
        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ms / 1000)),
        "modifier_uuid": owner_uuid,
        "content": "",
        "archive": False,
        "cbb_project": 0,
        "thumb": "",
        "ticket": 1,
        "g_ticket": 1,
        "boards": [],
        "block_symbol_attrs_groups": {},
        "default_sheet": sheet_uuid,
        "branch_uuid": "",
        "pcb_count": 1,
        "format": "folder",
        "profile": {
            "boards": {
                board_uuid: {"uuid": board_uuid, "title": BOARD_TITLE, "zIndex": 1},
            },
            "schematics": {
                sch_uuid: {
                    "uuid": sch_uuid,
                    "name": SCHEMATIC_NAME,
                    "board": board_uuid,
                    "source": "",
                    "version": str(ms),
                    "updateTime": ms,
                },
            },
            "sheets": {
                sheet_uuid: {
                    "uuid": sheet_uuid,
                    "title": SHEET_TITLE,
                    "schematic_uuid": sch_uuid,
                    "zIndex": 1,
                    "source": "",
                    "version": str(ms),
                    "updateTime": ms,
                },
            },
            "pcbs": {
                pcb_uuid: {
                    "uuid": pcb_uuid,
                    "title": PCB_TITLE,
                    "board": board_uuid,
                    "parent_uuid": "",
                    "source": "",
                    "version": str(ms),
                    "updateTime": ms,
                },
            },
            "panels": {},
            "blockSymbols": {},
            "owner": {"uuid": owner_uuid},
            "simSchematics": {},
            "simulations": {},
        },
        "config": {"defaultSheet": sheet_uuid, "settings": {}},
    }

    eprj3_path = os.path.join(root_dir, f"{name}.eprj3")
    with open(eprj3_path, "w", encoding="utf-8", newline="\n") as f:
        json.dump(index, f, ensure_ascii=False, indent=2)

    sch_dir = os.path.join(root_dir, "sch", SCHEMATIC_NAME)
    _write_text(os.path.join(sch_dir, f"{SCHEMATIC_NAME}.ecfg"), _build_ecfg(sch_uuid, board_uuid, ms + 1, client))
    _write_text(os.path.join(sch_dir, f"{SCHEMATIC_NAME}.evar"), "")
    _write_text(os.path.join(sch_dir, f"{SHEET_TITLE}.esch2"), _build_esch2(sheet_uuid, sch_uuid, ms + 2, client))
    _write_text(os.path.join(root_dir, "pcb", f"{PCB_TITLE}.epcb2"), _build_epcb2(pcb_uuid, board_uuid, board_w_mil, board_h_mil, ms + 3, client))
    return eprj3_path
