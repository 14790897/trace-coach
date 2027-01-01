#!/usr/bin/env python3
"""Build the two TraceCoach reference fixtures with the real EasyEDA Pro client.

Outputs (kept in the repository):
  examples/fixtures/sensor_node_good/       (clean USB-C 5V -> ME6211 3V3 -> CH32V203 design)
  examples/fixtures/sensor_node_faults/     (same design with 3 deliberate schematic faults)
  examples/fixtures/manifest.json

Only Python stdlib is used.  All sessions we open are ``origin == "cli"`` and are
closed in ``finally`` blocks; user-owned sessions (``origin == "user"``) are never
touched.
"""
from __future__ import annotations

import json
import math
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from tracecoach.eprj3.skeleton import write_skeleton  # noqa: E402

CLI = "lceda-pro"
BOARD_W = 2200.0
BOARD_H = 1500.0

# Verified LCSC supplier part numbers -> reference designators used here.
PART_LCSC = {
    "J1": "C2765186",   # USB-C 16pin (TYPE-C 16PIN 2MD(073))
    "U2": "C82942",     # ME6211C33M5G-N LDO
    "U1": "C3001172",   # CH32V203C8T6 MCU
    "R4": "C25905",     # 5.1k CC1 pulldown
    "R5": "C25905",     # 5.1k CC2 pulldown
    "R2": "C25900",     # 4.7k I2C_SCL pullup
    "R3": "C25900",     # 4.7k I2C_SDA pullup
    "C1": "C1525",      # 100nF on 5V
    "C2": "C45783",     # 22uF on 5V
    "C3": "C45783",     # 22uF on 3V3
    "C4": "C1525",      # 100nF near-decoupling on 3V3 (close to U1)
    "C5": "C1525",      # 100nF far-decoupling on 3V3 (board corner)
}

# Schematic anchors in source units (10 mil each); generous cell spacing keeps
# independent stubs and net flags completely separated.
SCH_POSITIONS = {
    "J1": (300, 600),
    "R4": (1100, 600),
    "R5": (1900, 600),
    "U2": (2700, 600),
    "C1": (300, 1250),
    "C2": (1100, 1250),
    "C3": (1900, 1250),
    "U1": (2700, 1250),
    "C4": (300, 1900),
    "C5": (1100, 1900),
    "R2": (1900, 1900),
    "R3": (2700, 1900),
}

POWER_RAILS = ("GND", "5V", "3V3")

JS_HELPERS = r"""
async function waitReadyAll() {
  try { await eda.dmt_Project.waitForReady(); } catch (e) {}
  let pages = [], schs = [], pcbs = [];
  for (let i = 0; i < 80; i++) {
    try { pages = (await eda.dmt_Schematic.getAllSchematicPagesInfo()) || []; } catch (e) {}
    try { schs = (await eda.dmt_Schematic.getAllSchematicsInfo()) || []; } catch (e) {}
    try { pcbs = (await eda.dmt_Pcb.getAllPcbsInfo()) || []; } catch (e) {}
    if (pages.length && schs.length && pcbs.length) break;
    await new Promise(r => setTimeout(r, 500));
  }
  return {pages, schs, pcbs};
}
async function openDoc(uuid) {
  let tab = null;
  for (let i = 0; i < 12; i++) {
    tab = await eda.dmt_EditorControl.openDocument(uuid).catch(() => null);
    if (tab) break;
    await new Promise(r => setTimeout(r, 500));
  }
  if (tab) await eda.dmt_EditorControl.activateDocument(tab).catch(() => {});
  for (let i = 0; i < 24; i++) {
    const ok = await eda.dmt_EditorControl.waitForDocumentReady(uuid, 5000).catch(() => false);
    if (ok) break;
    await new Promise(r => setTimeout(r, 500));
  }
  await new Promise(r => setTimeout(r, 500));
  return tab;
}
function plain(o) {
  try { return JSON.parse(JSON.stringify(o)); } catch (e) { return o; }
}
"""


# --------------------------------------------------------------------------- CLI helpers


def run_cli(args: list[str], input_text: str | None = None, timeout: float = 180.0) -> dict[str, Any]:
    proc = subprocess.run(
        [CLI] + args,
        input=input_text,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=timeout,
    )
    out = (proc.stdout or "").strip()
    try:
        return json.loads(out)
    except Exception:
        return {
            "ok": False,
            "raw_stdout": out[:2000],
            "raw_stderr": (proc.stderr or "")[:2000],
            "returncode": proc.returncode,
        }


def session_list() -> list[dict[str, Any]]:
    d = run_cli(["session", "list"])
    v = d.get("value")
    return v if isinstance(v, list) else []


def close_own_session(sid: str) -> None:
    """Close only our own session, after verifying origin == 'cli' in session list."""
    for s in session_list():
        if s.get("sessionId") == sid:
            if s.get("origin") != "cli":
                print(f"  [安全] 跳过关闭非 cli 会话 {sid} (origin={s.get('origin')})")
                return
            run_cli(["session", "close", "--session", sid, "--destroy", "true"], timeout=60)
            return


def open_own_session(eprj3_path: Path, mode: str = "half_offline") -> str:
    d = run_cli(["open", "--path", str(eprj3_path), "--headless", "true", "--mode", mode], timeout=180)
    v = d.get("value")
    sid = None
    if isinstance(v, dict):
        sid = v.get("sessionId") or v.get("session") or v.get("id")
    elif isinstance(v, str):
        sid = v
    if not sid:
        raise RuntimeError(f"lceda-pro open failed: {json.dumps(d, ensure_ascii=False)[:1000]}")

    deadline = time.time() + 60
    entry = None
    while time.time() < deadline:
        for s in session_list():
            if s.get("sessionId") == sid and s.get("status") == "alive":
                entry = s
                break
        if entry:
            break
        time.sleep(0.5)
    if not entry:
        close_own_session(sid)
        raise RuntimeError(f"session {sid} never became alive")
    if entry.get("origin") != "cli":
        raise RuntimeError(f"refusing non-cli session {sid} (origin={entry.get('origin')})")

    try:
        invoke(sid, JS_HELPERS + "const r = await waitReadyAll(); return {np: r.pages.length, ns: r.schs.length};")
    except Exception:
        close_own_session(sid)
        raise
    return sid


def invoke(sid: str, code: str, args: dict[str, Any] | None = None, timeout_ms: int = 240000) -> Any:
    cmd = [
        "invoke", "--session", sid, "--code-file", "-", "--timeout", str(timeout_ms),
    ]
    if args is not None:
        cmd += ["--args", json.dumps(args, ensure_ascii=False)]
    d = run_cli(cmd, input_text=code, timeout=timeout_ms / 1000.0 + 60)
    if not d.get("ok"):
        raise RuntimeError(f"invoke transport failed: {json.dumps(d, ensure_ascii=False)[:2000]}")
    return d.get("value")


def validate_file(path: Path) -> None:
    d = run_cli(["format", "validate", "--file", str(path), "--max-problems", "20"])
    v = d.get("value") or {}
    if not v.get("ok"):
        errs = [p for p in (v.get("problems") or []) if p.get("severity") == "error"]
        raise RuntimeError(f"format validate failed for {path}: {json.dumps(errs, ensure_ascii=False)[:2000]}")


# ----------------------------------------------------------------------- design / net rules


def pin_net_rule(ref: str, pin_number: str, pin_name: str, i2c_map: dict[str, str], faults: bool) -> str | None:
    """Return target net name for a pin, or None for NC (no-connect)."""
    n = pin_name or ""
    nu = n.upper()
    pn = str(pin_number)

    if ref == "J1":
        if nu.startswith("VBUS"):
            return "5V"
        if nu.startswith("GND"):
            return "GND"
        if n == "CC1":
            return "CC1"
        if n == "CC2":
            return "CC2"
        return None

    if ref == "U2":
        if n in ("VIN", "CE", "EN"):
            return "5V"
        if n == "VOUT":
            return "3V3"
        if nu.startswith("VSS") or nu.startswith("GND"):
            return "GND"
        return None

    if ref == "U1":
        if pn in i2c_map:
            return i2c_map[pn]
        if "VDD" in nu or "VCC" in nu:
            return "3V3"
        if "VSS" in nu or "GND" in nu:
            return "GND"
        return None

    # Two-pin passives: pin "1" and pin "2" verified from footprint pad numbers.
    pullup_rail = "5V" if faults else "3V3"
    if ref == "R4":
        return {"1": "CC1", "2": "GND"}.get(pn)
    if ref == "R5":
        if faults:
            return {"2": "GND"}.get(pn)  # pin 1 left open (NC) -> CC2 lacks pulldown
        return {"1": "CC2", "2": "GND"}.get(pn)
    if ref == "R2":
        return {"1": "I2C_SCL", "2": pullup_rail}.get(pn)
    if ref == "R3":
        return {"1": "I2C_SDA", "2": pullup_rail}.get(pn)
    if ref in ("C1", "C2"):
        return {"1": "5V", "2": "GND"}.get(pn)
    if ref in ("C3", "C4", "C5"):
        return {"1": "3V3", "2": "GND"}.get(pn)
    return None


def compute_i2c_pin_map(u1_pins: list[dict[str, Any]]) -> dict[str, str]:
    """Map CH32V203 I2C pins -> I2C_SCL / I2C_SDA.

    Prefer pin names containing SCL/SDA; CH32V203C8T6 symbol names GPIO pins
    ``PB6``/``PB7`` (I2C1 default SCL=PB6 pin 42, SDA=PB7 pin 43), so fall back to
    those measured pin names/numbers when no explicit SCL/SDA name exists.
    """
    out: dict[str, str] = {}
    for p in u1_pins:
        name = (p.get("pinName") or "").upper()
        if "SCL" in name and p["pinNumber"] not in out:
            out[p["pinNumber"]] = "I2C_SCL"
        elif "SDA" in name and p["pinNumber"] not in out:
            out[p["pinNumber"]] = "I2C_SDA"
    if "I2C_SCL" not in out.values():
        for p in u1_pins:
            nm = (p.get("pinName") or "").split("/")[0].upper()
            if nm == "PB6" or str(p["pinNumber"]) == "42":
                out[p["pinNumber"]] = "I2C_SCL"
                break
    if "I2C_SDA" not in out.values():
        for p in u1_pins:
            nm = (p.get("pinName") or "").split("/")[0].upper()
            if nm == "PB7" or str(p["pinNumber"]) == "43":
                out[p["pinNumber"]] = "I2C_SDA"
                break
    return out


def flag_rotation(net: str, dx: int, dy: int) -> int:
    """Choose net-flag rotation so its body points away from the incoming stub.

    Measured on client 4.1.148: flag pin hotspot equals (x, y) anchor for every
    rotation; Power rot 0 pin faces bottom (body above anchor), Ground rot 0 pin
    faces top (body below anchor).
    """
    is_gnd = net == "GND"
    if dy > 0:      # stub travels up from pin -> incoming wire below flag
        return 180 if is_gnd else 0
    if dy < 0:      # stub travels down -> incoming wire above flag
        return 0 if is_gnd else 180
    if dx < 0:      # stub travels left -> incoming wire to the right of flag
        return 270 if is_gnd else 90
    return 90 if is_gnd else 270  # dx > 0 -> incoming wire to the left of flag


def outward_dir(pin: dict[str, Any], comp_x: float, comp_y: float) -> tuple[int, int]:
    rot = pin.get("rotation")
    if rot is not None:
        r = int(round(float(rot))) % 360
        if r == 0:
            return 1, 0
        if r == 90:
            return 0, 1
        if r == 180:
            return -1, 0
        if r == 270:
            return 0, -1
    dx, dy = float(pin["x"]) - comp_x, float(pin["y"]) - comp_y
    if abs(dx) >= abs(dy):
        return (1 if dx >= 0 else -1), 0
    return 0, (1 if dy >= 0 else -1)


def build_wiring_plan(comps: list[dict[str, Any]], faults: bool, stagger_base: int = 40, stagger_step: int = 50) -> tuple[list[dict[str, Any]], dict[str, dict[str, str]], dict[str, dict[str, str]]]:
    """Build stub/flag/NC plan from measured rendered pin coordinates.

    Returns (wiring_plan, expected_pin_nets, pin_meta_by_refdes).
    """
    i2c_map: dict[str, str] = {}
    for c in comps:
        if c["refdes"] == "U1":
            i2c_map = compute_i2c_pin_map(c["pins"])

    plan: list[dict[str, Any]] = []
    expected: dict[str, dict[str, str]] = {}
    pin_meta: dict[str, dict[str, str]] = {}

    for c in sorted(comps, key=lambda x: x["refdes"]):
        ref = c["refdes"]
        expected[ref] = {}
        pin_meta[ref] = {}
        # Per-side counters so adjacent power flags get staggered stub lengths.
        side_counts: dict[tuple[int, int], int] = {}
        items = []
        for p in sorted(c["pins"], key=lambda x: str(x["pinNumber"])):
            pn = str(p["pinNumber"])
            pname = str(p.get("pinName") or "")
            net = pin_net_rule(ref, pn, pname, i2c_map, faults)
            pin_meta[ref][pn] = pname
            expected[ref][pn] = net or ""
            entry = {
                "pinId": p["pinId"],
                "pinNumber": pn,
                "pinName": pname,
                "x": p["x"],
                "y": p["y"],
                "net": net,
                "endX": p["x"],
                "endY": p["y"],
                "flagType": None,
                "flagRot": 0,
            }
            if net is not None:
                dx, dy = outward_dir(p, c["x"], c["y"])
                side = (dx, dy)
                k = side_counts.get(side, 0)
                side_counts[side] = k + 1
                if net in POWER_RAILS:
                    length = stagger_base + stagger_step * (k % 3)
                    entry["flagType"] = "Ground" if net == "GND" else "Power"
                    entry["flagRot"] = flag_rotation(net, dx, dy)
                else:
                    length = 30
                ex = round(p["x"] + dx * length, 4)
                ey = round(p["y"] + dy * length, 4)
                # Ensure horizontal/vertical integer-friendly coordinates
                if dx == 0:
                    ex = p["x"]
                if dy == 0:
                    ey = p["y"]
                entry["endX"] = ex
                entry["endY"] = ey
            items.append(entry)
        plan.append({"refdes": ref, "primitiveId": c["primitiveId"], "pins": items})
    return plan, expected, pin_meta


# -------------------------------------------------------------------------- netlist helpers


def parse_client_netlist(raw: Any) -> dict[str, dict[str, str]]:
    """Parse JLCEDA netlist JSON -> {refdes: {pinNumber: net}}."""
    data = json.loads(raw) if isinstance(raw, str) else raw
    out: dict[str, dict[str, str]] = {}
    comps = data.get("components") or {}
    iterable = comps.values() if isinstance(comps, dict) else comps
    for c in iterable:
        props = c.get("props") or {}
        des = props.get("Designator") or c.get("designator")
        if not des:
            continue
        des = str(des)
        # Skip net-flag pseudo symbols (they have no board footprint designator).
        pin_map = c.get("pinInfoMap") or c.get("pins") or {}
        if isinstance(pin_map, dict):
            entries = pin_map.items()
        else:
            entries = [(str(p.get("number") or p.get("pinNumber")), p) for p in pin_map]
        dmap: dict[str, str] = {}
        for k, pi in entries:
            num = str(pi.get("number") or pi.get("pinNumber") or k)
            net = pi.get("net") or ""
            dmap[num] = net
        out.setdefault(des, {}).update(dmap)
    return out


def check_golden_netlist(
    actual: dict[str, dict[str, str]],
    expected: dict[str, dict[str, str]],
) -> list[str]:
    """Verify every pin's net AND exact net membership (no shorts / stray nets)."""
    problems: list[str] = []
    expected_members: dict[str, set[str]] = {}
    actual_members: dict[str, set[str]] = {}

    for ref, pins in expected.items():
        if ref not in actual:
            problems.append(f"component {ref} missing from schematic netlist")
            continue
        for pn, exp_net in pins.items():
            act_net = actual[ref].get(pn, "<missing>")
            tag = f"{ref}.{pn}"
            if exp_net == "":
                if act_net not in ("", "<missing>"):
                    problems.append(f"NC pin {tag} expected no net, got {act_net!r}")
                # NC pins still appear in pinInfoMap with net ""
                if pn in actual[ref]:
                    actual_members.setdefault("__NC__", set()).add(tag)
                continue
            if act_net != exp_net:
                problems.append(f"pin {tag} expected net {exp_net!r}, got {act_net!r}")
            expected_members.setdefault(exp_net, set()).add(tag)
            if act_net:
                actual_members.setdefault(act_net, set()).add(tag)

    for net, exp_set in expected_members.items():
        act_set = actual_members.get(net, set())
        if act_set != exp_set:
            extra = sorted(act_set - exp_set)
            missing = sorted(exp_set - act_set)
            if extra or missing:
                problems.append(f"net {net!r} membership mismatch: extra={extra[:12]} missing={missing[:12]}")
    return problems


# --------------------------------------------------------------------------- JS snippets


JS_PLACE = JS_HELPERS + r"""
const plan = __CLI__.args;
const {pages, schs} = await waitReadyAll();
if (!pages.length || !schs.length) throw new Error('no schematic pages after waitReadyAll');
const page = pages[0];
const sch = schs.find(s => s.name === plan.schematicName) || schs[0];
const projId = sch.parentProjectUuid;
const out = {projId, schUuid: sch.uuid, schName: sch.name, pageName: page.name, placed: [], errors: []};

const sys = await eda.lib_LibrariesList.getSystemLibraryUuid();
const devices = {};
const lcscList = Array.from(new Set(Object.values(plan.lcscMap)));
for (const lcsc of lcscList) {
  let items = [];
  for (let tries = 0; tries < 4 && !items.length; tries++) {
    try {
      items = (await eda.lib_Device.searchByProperties({supplierId: lcsc}, sys, undefined, undefined, 5, 1)) || [];
    } catch (e) { items = []; }
    if (!items.length) await new Promise(r => setTimeout(r, 800));
  }
  if (!items.length) { out.errors.push('device not found: ' + lcsc); continue; }
  const d = items[0];
  devices[lcsc] = {name: d.name, libraryUuid: d.libraryUuid || sys, uuid: d.uuid};
}
out.devices = devices;

for (const [ref, lcsc] of Object.entries(plan.lcscMap)) {
  const dev = devices[lcsc];
  if (!dev) continue;
  const xy = plan.positions[ref];
  const r = await eda.sch_SourcePrimitiveComponent.add({
    projectId: projId, schematicName: sch.name, pageName: page.name,
    libraryUuid: dev.libraryUuid, name: dev.name, x: xy[0], y: xy[1],
    designator: ref, rotation: 0, mirror: false
  });
  const ok = !!(r && r.ok !== false && r.value && r.value.primitiveId);
  out.placed.push({ref, ok, id: r && r.value && r.value.primitiveId, err: r && r.error ? plain(r.error) : null});
  if (!ok) out.errors.push('add failed for ' + ref + ': ' + JSON.stringify(r && r.error));
}

await eda.sch_SourceDocument.waitForPersistReady({projectId: projId, timeoutMs: 60000});
await openDoc(page.uuid);
await eda.sch_Document.save();
await eda.sch_SourceDocument.waitForPersistReady({projectId: projId, timeoutMs: 60000});
return out;
"""


JS_MEASURE_PINS = JS_HELPERS + r"""
const {pages, schs} = await waitReadyAll();
await openDoc(pages[0].uuid);
await eda.sch_Document.waitForAllDocsConsistent({timeoutMs: 60000}).catch(() => {});
const wanted = new Set(__CLI__.args.refs);
const result = [];
for (let attempt = 0; attempt < 25; attempt++) {
  result.length = 0;
  const all = await eda.sch_PrimitiveComponent.getAll();
  for (const c of all) {
    const des = c.getState_Designator ? String(c.getState_Designator() || '') : '';
    if (!wanted.has(des)) continue;
    const id = c.getState_PrimitiveId();
    const pinsRaw = await eda.sch_PrimitiveComponent.getAllPinsByPrimitiveId(id).catch(() => []);
    const pins = (plain(pinsRaw) || []).map(p => ({
      pinId: p.primitiveId || p.pinId,
      pinNumber: String(p.pinNumber),
      pinName: p.pinName || '',
      x: p.x, y: p.y, rotation: p.rotation,
      noConnected: !!p.noConnected
    }));
    result.push({refdes: des, primitiveId: id, x: c.getState_X(), y: c.getState_Y(), pins});
  }
  const okAll = result.length === wanted.size && result.every(c => c.pins && c.pins.length > 0);
  if (okAll) break;
  await new Promise(r => setTimeout(r, 600));
}
return {count: result.length, comps: result};
"""


JS_APPLY_WIRING = JS_HELPERS + r"""
const plan = __CLI__.args;
const {pages, schs} = await waitReadyAll();
const page = pages[0];
const sch = schs.find(s => s.name === plan.schName) || schs[0];
const projId = sch.parentProjectUuid;
const schName = sch.name, pageName = page.name;
const out = {wiresOk: 0, wiresFail: [], flagsOk: 0, flagsFail: [], ncOk: 0, ncFail: []};

for (const comp of plan.plan) {
  for (const p of comp.pins) {
    if (p.net === null) {
      try {
        const r = await eda.sch_SourcePin.setNoConnect({
          projectId: projId, schematicName: schName, pageName: pageName,
          primitiveId: comp.primitiveId, pinId: p.pinId, noConnect: true
        });
        if (r && r.ok !== false) out.ncOk++;
        else out.ncFail.push({ref: comp.refdes, pn: p.pinNumber, err: plain(r && r.error)});
      } catch (e) {
        out.ncFail.push({ref: comp.refdes, pn: p.pinNumber, err: String(e)});
      }
      continue;
    }
    const line = [[p.x, p.y], [p.endX, p.endY]];
    try {
      const r = await eda.sch_SourcePrimitiveWire.add({
        projectId: projId, schematicName: schName, pageName: pageName,
        line: line, net: p.net
      });
      if (r && r.ok !== false) out.wiresOk++;
      else out.wiresFail.push({ref: comp.refdes, pn: p.pinNumber, net: p.net, err: plain(r && r.error)});
    } catch (e) {
      out.wiresFail.push({ref: comp.refdes, pn: p.pinNumber, net: p.net, err: String(e)});
    }
    if (p.flagType) {
      try {
        const fr = await eda.sch_SourcePrimitiveComponent.addNetFlag({
          projectId: projId, schematicName: schName, pageName: pageName,
          type: p.flagType, net: p.net, x: p.endX, y: p.endY, rotation: p.flagRot
        });
        if (fr && fr.ok !== false) out.flagsOk++;
        else out.flagsFail.push({ref: comp.refdes, pn: p.pinNumber, net: p.net, err: plain(fr && fr.error)});
      } catch (e) {
        out.flagsFail.push({ref: comp.refdes, pn: p.pinNumber, net: p.net, err: String(e)});
      }
    }
  }
}

await eda.sch_SourceDocument.waitForPersistReady({projectId: projId, timeoutMs: 120000});
await openDoc(page.uuid);
await eda.sch_Document.save();
await eda.sch_SourceDocument.waitForPersistReady({projectId: projId, timeoutMs: 120000});
await new Promise(r => setTimeout(r, 1200));
return out;
"""


JS_READ_SCH_NETLIST = JS_HELPERS + r"""
const {pages} = await waitReadyAll();
await openDoc(pages[0].uuid);
await eda.sch_Document.waitForAllDocsConsistent({timeoutMs: 60000}).catch(() => {});
let raw = null;
for (let i = 0; i < 8; i++) {
  try {
    raw = await eda.sch_Netlist.getNetlist('JLCEDA');
    const data = typeof raw === 'string' ? JSON.parse(raw) : raw;
    if (data && data.components && Object.keys(data.components).length) break;
  } catch (e) {}
  await new Promise(r => setTimeout(r, 1000));
}
const schs = await eda.dmt_Schematic.getAllSchematicsInfo();
return {netlist: raw, schUuid: schs[0].uuid};
"""


JS_IMPORT_AND_PLACE_PCB = JS_HELPERS + r"""
const plan = __CLI__.args;
const {pages, schs, pcbs} = await waitReadyAll();
if (!pcbs.length) throw new Error('no PCB document');
const pcb = pcbs[0];
const sch = schs[0];

// Make schematic netlist engine warm before importing into PCB.
await openDoc(pages[0].uuid);
await eda.sch_Document.waitForAllDocsConsistent({timeoutMs: 60000}).catch(() => {});
await eda.sch_Netlist.getNetlist('JLCEDA').catch(() => {});

await openDoc(pcb.uuid);
let imported = false;
try { imported = await eda.pcb_Document.importChanges(sch.uuid, true); } catch (e) {}
if (!imported) { try { imported = await eda.pcb_Document.importChanges(); } catch (e) {} }

const wanted = Array.from(new Set(Object.keys(plan.positions).concat(['C4'])));
let comps = [];
for (let i = 0; i < 40; i++) {
  comps = (await eda.pcb_PrimitiveComponent.getAll()) || [];
  const have = new Set(comps.map(c => String(c.getState_Designator ? c.getState_Designator() : '')));
  if (wanted.every(w => have.has(w))) break;
  await new Promise(r => setTimeout(r, 500));
}

const out = {imported, pcbUuid: pcb.uuid, found: 0, moves: [], errors: []};
const byRef = {};
for (const c of comps) byRef[String(c.getState_Designator())] = c;
out.found = wanted.filter(w => byRef[w]).length;

async function moveRef(ref, x, y) {
  const c = byRef[ref];
  if (!c) { out.errors.push('missing footprint ' + ref); return; }
  const id = c.getState_PrimitiveId();
  await eda.pcb_PrimitiveComponent.modify(id, {x: x, y: y, rotation: 0});
}

async function padsOf(ref) {
  const c = byRef[ref];
  if (!c) return [];
  const id = c.getState_PrimitiveId();
  const raw = await eda.pcb_PrimitiveComponent.getAllPinsByPrimitiveId(id).catch(() => []);
  return (plain(raw) || []).map(p => ({
    refdes: ref, id: p.primitiveId, padNumber: String(p.padNumber),
    x: p.x, y: p.y, net: p.net || '', layer: p.layer, pad: p.pad,
    compId: p.parentComponentPrimitiveId || id
  }));
}

// Place fixed-position components first.
for (const [ref, xy] of Object.entries(plan.positions)) {
  await moveRef(ref, xy[0], xy[1]);
}
// Provisional placement for C4 so we can read its real pad offsets.
await moveRef('C4', plan.c4Provisional[0], plan.c4Provisional[1]);
await new Promise(r => setTimeout(r, 800));

// Compute C4 position near a U1 3V3 pad (center ~100-130 mil from that pad),
// strictly outward along the pad row normal, avoiding all other real pads.
const u1Pads = await padsOf('U1');
const c4PadsProv = await padsOf('C4');
const c4CompObj = await eda.pcb_PrimitiveComponent.get(byRef['C4'].getState_PrimitiveId());
const c4Ax = c4CompObj ? c4CompObj.getState_X() : plan.c4Provisional[0];
const c4Ay = c4CompObj ? c4CompObj.getState_Y() : plan.c4Provisional[1];
const c4Offsets = c4PadsProv.map(p => ({
  dx: p.x - c4Ax, dy: p.y - c4Ay, net: p.net, w: (p.pad && p.pad[1]) || 20, h: (p.pad && p.pad[2]) || 20
}));
const u1_3v3 = u1Pads.filter(p => p.net === plan.rail3v3);
if (!u1_3v3.length) throw new Error('U1 has no pads on rail ' + plan.rail3v3);

const otherPads = [];
for (const ref of Object.keys(plan.positions)) {
  if (ref === 'C4') continue;
  const ps = await padsOf(ref);
  for (const p of ps) otherPads.push({ref, x: p.x, y: p.y, w: (p.pad && p.pad[1]) || 20, h: (p.pad && p.pad[2]) || 20});
}

const cands = [];
for (const P of u1_3v3) {
  const dx0 = P.x - plan.positions.U1[0], dy0 = P.y - plan.positions.U1[1];
  const dirs = [];
  if (Math.abs(dx0) >= Math.abs(dy0)) dirs.push([(dx0 >= 0 ? 1 : -1), 0]);
  else dirs.push([0, (dy0 >= 0 ? 1 : -1)]);
  for (const [ux, uy] of dirs) {
    for (const dist of [105, 112, 120]) {
      const cx = Math.round(P.x + ux * dist);
      const cy = Math.round(P.y + uy * dist);
      if (cx < 200 || cx > 2000 || cy < -1380 || cy > -170) continue;
      // Compute candidate C4 pads and verify board clearance & non-overlap with all other pads.
      const candPads = c4Offsets.map(o => ({x: cx + o.dx, y: cy + o.dy, w: o.w, h: o.h, net: o.net}));
      let okPads = true;
      for (const cp of candPads) {
        if (cp.x < 40 || cp.x > 2160 || cp.y < -1460 || cp.y > -40) { okPads = false; break; }
      }
      if (!okPads) continue;
      for (const cp of candPads) {
        for (const op of otherPads) {
          const ox = (cp.w + op.w) / 2 + 12 - Math.abs(cp.x - op.x);
          const oy = (cp.h + op.h) / 2 + 12 - Math.abs(cp.y - op.y);
          if (ox > 0 && oy > 0) { okPads = false; break; }
        }
        if (!okPads) break;
      }
      if (!okPads) continue;
      const c4RailPads = candPads.filter(p => p.net === plan.rail3v3);
      let padDist = Infinity;
      for (const rp of (c4RailPads.length ? c4RailPads : candPads)) padDist = Math.min(padDist, Math.hypot(rp.x - P.x, rp.y - P.y));
      cands.push({x: cx, y: cy, padNum: P.padNumber, padX: P.x, padY: P.y, centerDist: Math.hypot(cx - P.x, cy - P.y), padDist});
    }
  }
}
if (!cands.length) throw new Error('no valid C4 candidate position found');
cands.sort((a, b) => (a.padDist - b.padDist) || (a.centerDist - b.centerDist));
const chosen = cands[0];
await moveRef('C4', chosen.x, chosen.y);
await new Promise(r => setTimeout(r, 800));

// Read back positions and verify pad-bbox non-overlap & in-board bounds.
const allPads = [];
const perComp = {};
for (const ref of wanted) {
  const c = byRef[ref];
  const back = await eda.pcb_PrimitiveComponent.get(c.getState_PrimitiveId());
  const bx = back ? back.getState_X() : null, by = back ? back.getState_Y() : null;
  const pads = await padsOf(ref);
  perComp[ref] = {x: bx, y: by, pads};
  allPads.push(...pads);
  out.moves.push({ref, x: bx, y: by, padCount: pads.length});
}

// Pick two nearby GND pads on layer 1 from different components to pre-route.
const gndLayer1 = allPads.filter(p => p.net === plan.gndNet && p.layer === 1);
let bestPair = null, bestD = Infinity;
for (let i = 0; i < gndLayer1.length; i++) {
  for (let j = i + 1; j < gndLayer1.length; j++) {
    const a = gndLayer1[i], b = gndLayer1[j];
    if (a.refdes === b.refdes) continue;
    const d = Math.hypot(a.x - b.x, a.y - b.y);
    // Prefer comfortably separated pair so a straight/L track is clear and visible.
    if (d < 60 || d > 500) continue;
    if (d < bestD) { bestD = d; bestPair = [a, b]; }
  }
}
out.gndTracks = [];
if (bestPair) {
  const [a, b] = bestPair;
  try {
    if (Math.abs(a.y - b.y) < 1 || Math.abs(a.x - b.x) < 1) {
      const l = await eda.pcb_PrimitiveLine.create(plan.gndNet, 1, a.x, a.y, b.x, b.y, 16, false);
      out.gndTracks.push({ok: !!l, x1: a.x, y1: a.y, x2: b.x, y2: b.y, id: l && l.getState_PrimitiveId ? l.getState_PrimitiveId() : null});
    } else {
      const mx = b.x, my = a.y;
      const l1 = await eda.pcb_PrimitiveLine.create(plan.gndNet, 1, a.x, a.y, mx, my, 16, false);
      const l2 = await eda.pcb_PrimitiveLine.create(plan.gndNet, 1, mx, my, b.x, b.y, 16, false);
      out.gndTracks.push({ok: !!(l1 && l2), x1: a.x, y1: a.y, mx, my, x2: b.x, y2: b.y});
    }
    out.gndPair = {from: a.refdes + '.' + a.padNumber, to: b.refdes + '.' + b.padNumber, distance: bestD};
  } catch (e) {
    out.errors.push('GND track create failed: ' + String(e));
  }
}

await new Promise(r => setTimeout(r, 800));
try { await eda.pcb_Document.startCalculatingRatline(); } catch (e) {}
await new Promise(r => setTimeout(r, 1500));
await eda.pcb_Document.save();
await eda.sch_Document.save().catch(() => {});
await new Promise(r => setTimeout(r, 1500));

const lines = await eda.pcb_PrimitiveLine.getAll();
out.lineCount = (lines || []).length;
out.chosenC4 = chosen;
out.c4Near = {};
// Nearest 3V3 pad distance from each decap to U1 3V3 pads
function minCapToU1(pads) {
  const cp = pads.filter(p => p.net === plan.rail3v3);
  let best = Infinity;
  for (const a of cp) for (const b of u1_3v3) best = Math.min(best, Math.hypot(a.x - b.x, a.y - b.y));
  return best;
}
out.c4Near.C4 = {anchorToUPadDist: chosen.centerDist, padToUPadMin: minCapToU1(perComp['C4'] ? perComp['C4'].pads : [])};
out.c4Near.C3 = {padToUPadMin: minCapToU1(perComp['C3'] ? perComp['C3'].pads : [])};
out.c4Near.C5 = {padToUPadMin: minCapToU1(perComp['C5'] ? perComp['C5'].pads : [])};
out.perComp = perComp;
return out;
"""


JS_REOPEN_VERIFY_PCB = JS_HELPERS + r"""
const {pages, schs, pcbs} = await waitReadyAll();
if (!pcbs.length) throw new Error('reopened project has no PCB');
const pcb = pcbs[0];
const tab = await openDoc(pcb.uuid);
const allComp = await eda.pcb_PrimitiveComponent.getAll();
const perComp = {};
const allPads = [];
for (const c of allComp) {
  const ref = String(c.getState_Designator ? c.getState_Designator() : '');
  if (!ref) continue;
  const id = c.getState_PrimitiveId();
  const raw = await eda.pcb_PrimitiveComponent.getAllPinsByPrimitiveId(id).catch(() => []);
  const pads = (plain(raw) || []).map(p => ({
    refdes: ref, id: p.primitiveId, padNumber: String(p.padNumber),
    x: p.x, y: p.y, net: p.net || '', layer: p.layer,
    w: (p.pad && p.pad[1]) || 20, h: (p.pad && p.pad[2]) || 20
  }));
  perComp[ref] = {x: c.getState_X(), y: c.getState_Y(), pads};
  allPads.push(...pads);
}
let rats = null;
try { await eda.pcb_Document.startCalculatingRatline(); } catch (e) {}
await new Promise(r => setTimeout(r, 1500));
for (let i = 0; i < 10; i++) {
  try {
    rats = await eda.pcb_Document.getRatlines({limit: 1000});
    const n = rats && (typeof rats.total === 'number' ? rats.total : (rats.items || rats || []).length);
    if (n > 0) break;
  } catch (e) {}
  await new Promise(r => setTimeout(r, 800));
}
const nlRaw = await eda.pcb_Net.getNetlist('JLCEDA');
const nl = typeof nlRaw === 'string' ? JSON.parse(nlRaw) : nlRaw;
const lines = await eda.pcb_PrimitiveLine.getAll();
const tracks = (lines || []).map(l => ({
  net: l.getState_Net ? l.getState_Net() : '',
  layer: l.getState_Layer ? l.getState_Layer() : 1
}));
const ratItems = rats ? (rats.items || (Array.isArray(rats) ? rats : [])) : [];
const ratTotal = rats && typeof rats.total === 'number' ? rats.total : ratItems.length;
return {
  pcbName: pcb.name,
  pcbUuid: pcb.uuid,
  tabId: tab,
  compCount: allComp.length,
  padCount: allPads.length,
  ratTotal,
  ratSample: ratItems.slice(0, 3),
  tracks,
  perComp,
  netlist: nl
};
"""


# ----------------------------------------------------------------------------- build logic


def _safe_reset_fixture_dir(fixtures_root: Path, name: str) -> Path:
    proj_dir = (fixtures_root / name).resolve()
    root_res = fixtures_root.resolve()
    if proj_dir.parent != root_res or name not in ("sensor_node_good", "sensor_node_faults"):
        raise RuntimeError(f"unsafe fixture dir: {proj_dir}")
    if proj_dir.exists():
        shutil.rmtree(proj_dir)
    proj_dir.mkdir(parents=True, exist_ok=True)
    return proj_dir


def _extract_pin_nets_from_pads(pin_meta: dict[str, dict[str, str]], per_comp: dict[str, Any]) -> dict[str, dict[str, str]]:
    out: dict[str, dict[str, str]] = {}
    for ref, info in per_comp.items():
        out[ref] = {}
        for p in info["pads"]:
            pn = str(p["padNumber"])
            out[ref][pn] = p.get("net") or ""
    return out


def build_fixture(fixtures_root: Path, name: str, faults: bool) -> dict[str, Any]:
    print(f"\n=== Building fixture {name} (faults={faults}) ===", flush=True)

    expected_faults = ["i2c_pullup_to_5v", "cc2_missing_pulldown"] if faults else []

    # Fixed PCB target positions (C4 computed from real U1 3V3 pad coordinates).
    fixed_pcb = {
        "J1": [350, -500],
        "U2": [780, -500],
        "C1": [560, -350],
        "C2": [560, -700],
        "C3": [980, -600],
        "U1": [1520, -550],
        "C5": [1920, -1280],
        "R2": [1220, -200],
        "R3": [1220, -950],
        "R4": [520, -950],
        "R5": [520, -1180],
    }

    last_err: Exception | None = None
    for attempt, (st_base, st_step) in enumerate([(40, 50), (50, 75), (60, 90)], start=1):
        try:
            proj_dir = _safe_reset_fixture_dir(fixtures_root, name)
            eprj3_path = Path(write_skeleton(str(proj_dir), name, BOARD_W, BOARD_H))
            validate_file(proj_dir / "sch" / "Schematic1" / "P1.esch2")
            validate_file(proj_dir / "pcb" / "PCB1.epcb2")
            print(f"  [attempt {attempt}] skeleton written and format validate OK: {eprj3_path}")

            # Phase A: resolve LCSC parts and place symbols.
            sid = open_own_session(eprj3_path)
            try:
                place_res = invoke(sid, JS_PLACE, {
                    "lcscMap": PART_LCSC,
                    "positions": SCH_POSITIONS,
                    "schematicName": "Schematic1",
                }, timeout_ms=300000)
            finally:
                close_own_session(sid)
            if place_res.get("errors"):
                raise RuntimeError(f"symbol placement errors: {place_res['errors']}")
            print(f"  [attempt {attempt}] placed {len(place_res['placed'])} schematic symbols")

            # Phase B: measure pins on fresh session, wire + flags + NC, save & persist.
            sid = open_own_session(eprj3_path)
            try:
                meas = invoke(sid, JS_MEASURE_PINS, {"refs": sorted(PART_LCSC.keys())}, timeout_ms=240000)
                comps = meas["comps"]
                if len(comps) != len(PART_LCSC):
                    raise RuntimeError(f"measured {len(comps)} components, expected {len(PART_LCSC)}")
                plan, expected, pin_meta = build_wiring_plan(comps, faults, st_base, st_step)
                wire_res = invoke(sid, JS_APPLY_WIRING, {
                    "plan": plan, "schName": "Schematic1",
                }, timeout_ms=360000)
                print(f"  [attempt {attempt}] wires={wire_res['wiresOk']} flags={wire_res['flagsOk']} nc={wire_res['ncOk']}")
                if wire_res["wiresFail"] or wire_res["flagsFail"] or wire_res["ncFail"]:
                    raise RuntimeError(f"wiring failures: {json.dumps(wire_res, ensure_ascii=False)[:1500]}")
            finally:
                close_own_session(sid)

            # Phase C (session 3): golden netlist check BEFORE PCB import, then import & place PCB.
            sid = open_own_session(eprj3_path)
            try:
                nl_res = invoke(sid, JS_READ_SCH_NETLIST, {}, timeout_ms=180000)
                sch_net = parse_client_netlist(nl_res["netlist"])
                problems = check_golden_netlist(sch_net, expected)
                if problems:
                    raise RuntimeError("golden schematic netlist mismatch:\n  " + "\n  ".join(problems[:40]))
                print(f"  [attempt {attempt}] golden schematic netlist 100% matched ({len(sch_net)} components)")

                # Ground-truth nets read back from real schematic netlist.
                u1_3v3_pins = [pn for pn, net in sch_net["U1"].items() if net == "3V3"]
                if not u1_3v3_pins:
                    raise RuntimeError("no U1 pins found on 3V3 in schematic netlist")
                cc1_pins = [pn for pn, net in sch_net["J1"].items() if net == "CC1"]
                cc2_pins = [pn for pn, net in sch_net["J1"].items() if net == "CC2"]
                if not cc1_pins or not cc2_pins:
                    raise RuntimeError(f"CC pins not on expected nets: CC1={cc1_pins} CC2={cc2_pins}")

                ground_truth = {
                    "mcu_ref": "U1",
                    "ldo_ref": "U2",
                    "near_decap_ref": "C4",
                    "far_decap_ref": "C5",
                    "i2c_scl_net": sch_net["U1"][next(pn for pn, m in pin_meta["U1"].items() if expected["U1"][pn] == "I2C_SCL")],
                    "i2c_sda_net": sch_net["U1"][next(pn for pn, m in pin_meta["U1"].items() if expected["U1"][pn] == "I2C_SDA")],
                    "i2c_pullup_refs": ["R2", "R3"],
                    "cc1_net": sch_net["J1"][cc1_pins[0]],
                    "cc2_net": sch_net["J1"][cc2_pins[0]],
                    "cc1_pulldown_ref": "R4",
                    "cc2_pulldown_ref": "R5",
                    "rail_3v3": sch_net["U1"][u1_3v3_pins[0]],
                    "rail_5v": sch_net["U2"][next(pn for pn, net in expected["U2"].items() if net == "5V")],
                    "gnd": sch_net["U2"][next(pn for pn, net in expected["U2"].items() if net == "GND")],
                }

                pcb_res = invoke(sid, JS_IMPORT_AND_PLACE_PCB, {
                    "positions": fixed_pcb,
                    "c4Provisional": [1850, -900],
                    "rail3v3": ground_truth["rail_3v3"],
                    "gndNet": ground_truth["gnd"],
                }, timeout_ms=360000)
                if pcb_res["errors"]:
                    raise RuntimeError(f"PCB placement errors: {pcb_res['errors']}")
                if not pcb_res["imported"] and pcb_res["found"] != len(PART_LCSC):
                    raise RuntimeError(f"importChanges failed to import footprints: {pcb_res['found']}")
                print(f"  [attempt {attempt}] PCB imported footprints={pcb_res['found']}, GND tracks={pcb_res.get('gndTracks')}")
            finally:
                close_own_session(sid)

            # Phase D: brand-new temporary session reopen persisted .eprj3 to verify.
            sid = open_own_session(eprj3_path)
            try:
                ver = invoke(sid, JS_REOPEN_VERIFY_PCB, {}, timeout_ms=300000)
            finally:
                close_own_session(sid)

            assert ver["pcbName"] == "PCB1", f"unexpected PCB name {ver['pcbName']}"
            assert ver["compCount"] == len(PART_LCSC), f"PCB comp count {ver['compCount']} != {len(PART_LCSC)}"
            assert ver["padCount"] > 30, f"pad count too small: {ver['padCount']}"
            assert ver["ratTotal"] > 10, f"ratline count too small: {ver['ratTotal']}"

            pcb_pin_nets = _extract_pin_nets_from_pads(pin_meta, ver["perComp"])
            pcb_nl = parse_client_netlist(ver["netlist"])

            # U1 power pins on 3V3 in BOTH pad readback and pcb_Net.getNetlist().
            for pn in u1_3v3_pins:
                assert pcb_pin_nets["U1"].get(pn) == ground_truth["rail_3v3"], (
                    f"reopened PCB U1.{pn} pad net {pcb_pin_nets['U1'].get(pn)!r} != {ground_truth['rail_3v3']!r}"
                )
                pn_net = (pcb_nl.get("U1") or {}).get(pn)
                assert pn_net == ground_truth["rail_3v3"], (
                    f"pcb_Net.getNetlist U1.{pn} net {pn_net!r} != {ground_truth['rail_3v3']!r}"
                )

            # R2 two-end nets correct in reopened PCB netlist.
            r2_expected = {expected["R2"]["1"], expected["R2"]["2"]}
            r2_actual_pad = {pcb_pin_nets["R2"]["1"], pcb_pin_nets["R2"]["2"]}
            r2_actual_nl = {pcb_nl.get("R2", {}).get("1"), pcb_nl.get("R2", {}).get("2")}
            assert r2_actual_pad == r2_expected, f"reopened PCB R2 pad nets {r2_actual_pad} != {r2_expected}"
            assert r2_actual_nl == r2_expected, f"reopened PCB getNetlist R2 nets {r2_actual_nl} != {r2_expected}"

            # C4 must be the closest 3V3 decoupling cap to U1's 3V3 power pads.
            rail = ground_truth["rail_3v3"]
            u1_pads_3v3 = [p for p in ver["perComp"]["U1"]["pads"] if p["net"] == rail]

            def min_cap_pad_dist(ref: str) -> float:
                caps = [p for p in ver["perComp"][ref]["pads"] if p["net"] == rail]
                return min(math.hypot(a["x"] - b["x"], a["y"] - b["y"]) for a in caps for b in u1_pads_3v3)

            d_c4, d_c3, d_c5 = min_cap_pad_dist("C4"), min_cap_pad_dist("C3"), min_cap_pad_dist("C5")
            assert d_c4 < d_c3 and d_c4 < d_c5, f"C4 not closest 3V3 decap: C4={d_c4:.1f} C3={d_c3:.1f} C5={d_c5:.1f}"

            # C4 anchor distance to one U1 3V3 pad within ~100-130 mil.
            c4x, c4y = ver["perComp"]["C4"]["x"], ver["perComp"]["C4"]["y"]
            anchor_dists = [math.hypot(c4x - p["x"], c4y - p["y"]) for p in u1_pads_3v3]
            best_anchor_d = min(anchor_dists)
            assert 95.0 <= best_anchor_d <= 135.0, f"C4 anchor to U1 3V3 pad distance {best_anchor_d:.1f} out of ~100-130 mil"

            # GND tracks persisted.
            gnd_tracks = [t for t in ver["tracks"] if t["net"] == ground_truth["gnd"]]
            assert gnd_tracks, "no GND tracks found after reopening PCB"

            # All pads inside board outline (x in [0,W], y in [-H,0]) and no cross-component pad overlap.
            for ref, info in ver["perComp"].items():
                for p in info["pads"]:
                    assert 0 < p["x"] < BOARD_W and -BOARD_H < p["y"] < 0, (
                        f"pad {ref}.{p['padNumber']} out of board: ({p['x']}, {p['y']})"
                    )
            refs_list = sorted(ver["perComp"].keys())
            for i, ra in enumerate(refs_list):
                for rb in refs_list[i + 1:]:
                    for pa in ver["perComp"][ra]["pads"]:
                        for pb in ver["perComp"][rb]["pads"]:
                            ox = (pa["w"] + pb["w"]) / 2 - abs(pa["x"] - pb["x"])
                            oy = (pa["h"] + pb["h"]) / 2 - abs(pa["y"] - pb["y"])
                            assert ox <= 0 or oy <= 0, (
                                f"pad overlap {ra}.{pa['padNumber']} and {rb}.{pb['padNumber']}"
                            )

            print(
                f"  Reopen verification OK: pads={ver['padCount']}, ratlines={ver['ratTotal']}, "
                f"tracks={len(ver['tracks'])}, C4/C3/C5 dist to U1 3V3 = {d_c4:.1f}/{d_c3:.1f}/{d_c5:.1f} mil"
            )

            rel_eprj3 = f"{name}/{name}.eprj3"
            return {
                "eprj3": rel_eprj3,
                "expected_faults": expected_faults,
                "ground_truth": ground_truth,
                "verification": {
                    "component_count": ver["compCount"],
                    "pad_count": ver["padCount"],
                    "ratline_count": ver["ratTotal"],
                    "track_count": len(ver["tracks"]),
                    "gnd_track_count": len(gnd_tracks),
                    "decap_pad_dist_to_u1_3v3_mil": {"C4": round(d_c4, 2), "C3": round(d_c3, 2), "C5": round(d_c5, 2)},
                    "c4_anchor_dist_to_u1_3v3_pad_mil": round(best_anchor_d, 2),
                    "i2c_scl_pins_u1": sorted([pn for pn, n in expected["U1"].items() if n == "I2C_SCL"], key=str),
                    "i2c_sda_pins_u1": sorted([pn for pn, n in expected["U1"].items() if n == "I2C_SDA"], key=str),
                    "u1_3v3_pin_numbers": sorted(u1_3v3_pins, key=str),
                },
            }
        except Exception as e:
            last_err = e
            print(f"  [attempt {attempt}] FAILED: {e}", flush=True)
            # Ensure no leftover session for this attempt remains: close any cli session whose path is our fixture.
            target = str(eprj3_path).replace("/", "\\").lower() if "eprj3_path" in locals() else ""
            for s in session_list():
                sp = (s.get("path") or "").replace("/", "\\").lower()
                if s.get("origin") == "cli" and target and sp == target:
                    close_own_session(s["sessionId"])
            continue

    raise RuntimeError(f"fixture {name} failed after all attempts: {last_err}")


def main() -> None:
    fixtures_root = PROJECT_ROOT / "examples" / "fixtures"
    fixtures_root.mkdir(parents=True, exist_ok=True)

    good = build_fixture(fixtures_root, "sensor_node_good", faults=False)
    faults = build_fixture(fixtures_root, "sensor_node_faults", faults=True)

    manifest = {
        "version": 1,
        "description": "TraceCoach fixtures generated by real lceda-pro client (scripts/build_fixtures.py)",
        "board": {"width_mil": BOARD_W, "height_mil": BOARD_H, "outline_y_range": [-BOARD_H, 0.0]},
        "fixtures": {
            "sensor_node_good": good,
            "sensor_node_faults": faults,
        },
        # Convenience top-level aliases (same content).
        "sensor_node_good": good,
        "sensor_node_faults": faults,
    }
    manifest_path = fixtures_root / "manifest.json"
    with open(manifest_path, "w", encoding="utf-8", newline="\n") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2)
    print(f"\nWrote {manifest_path}")
    print("ALL FIXTURES BUILT AND VERIFIED SUCCESSFULLY")


if __name__ == "__main__":
    main()
