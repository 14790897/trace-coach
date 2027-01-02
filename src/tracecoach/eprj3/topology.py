"""电路拓扑分析：电源轨、地网络、LDO/DCDC、去耦电容、上下拉、USB CC/差分、晶振、LED 等。"""
from __future__ import annotations

import math
import re
from collections import defaultdict
from typing import Any, Optional

from tracecoach.model import BoardModel, ComponentInfo, TopologyInfo
from tracecoach.pcb.roles import usb_pin_pos_neg_group

# 阻值倍率
_R_MULT = {
    "": 1.0,
    "R": 1.0,
    "K": 1e3,
    "M": 1e6,
    "G": 1e9,
}

_C_MULT = {
    "P": 1e-12,
    "N": 1e-9,
    "U": 1e-6,
    "M": 1e-3,
    "": 1.0,
}

_NAMED_RAILS = {
    "VBUS": 5.0,
    "USB_5V": 5.0,
    "VUSB": 5.0,
    "USB5V": 5.0,
    "VBAT": 3.7,
    "VBATT": 3.7,
    "BATT": 3.7,
    "BAT": 3.7,
}

_VOLT_RE = re.compile(r"(?<![0-9])(\d{1,2})V(\d+)?(?![0-9])", re.IGNORECASE)
_I2C_RE = re.compile(r"(^|[_\-/])(SCL|SDA|I2C)(\d+)?($|[_\-/])", re.IGNORECASE)
_CC_PIN_RE = re.compile(r"^CC[_\-]?([12])$", re.IGNORECASE)
_CC_NET_RE = re.compile(r"(?:^|[_\-/])CC([12])(?:$|[_\-/])", re.IGNORECASE)
_VIN_PIN_RE = re.compile(r"^(VIN|VI|IN)([_\d].*)?$", re.IGNORECASE)
_VOUT_PIN_RE = re.compile(r"^(VOUT|VO|OUT)([_\d].*)?$", re.IGNORECASE)
_GND_PIN_RE = re.compile(r"^(GND|VSS|AGND|PGND|DGND)([_\d].*)?$", re.IGNORECASE)
_SUPPLY_NAME_RE = re.compile(
    r"^(VCC|VDD|VCCIO|VDDIO|VDDA|VCCA|AVCC|AVDD|DVCC|DVDD|VBAT|VBUS|VIN|VOUT|VS|VDD3V3|VCC3V3)"
    r"([_\d].*)?$",
    re.IGNORECASE,
)
_XTAL_NET_RE = re.compile(r"(XTAL|OSC[_\-]?(IN|OUT)|XIN|XOUT|HSE[_\-]?(IN|OUT))", re.IGNORECASE)


def _strip_unit_suffix(s: str) -> str:
    """去掉阻容值后面的精度/电压/括号注释等尾巴。"""
    t = s.strip()
    # 按空白、±、/ 分割取首段（如 '4.7kΩ ±1%'、'10uF/16V'）
    t = re.split(r"[\s±/,(（]+", t, maxsplit=1)[0]
    return t.strip()


def parse_resistance_ohm(s: Any) -> Optional[float]:
    """解析电阻值字符串为欧姆（支持 '5.1kΩ'、'4.7K'、'100R'、'1M'、'1R5'、'4.7kΩ ±1%' 等）。"""
    if s is None or isinstance(s, bool):
        return None
    if isinstance(s, (int, float)):
        return float(s) if math.isfinite(float(s)) else None
    t = _strip_unit_suffix(str(s))
    if not t:
        return None

    # 嵌入式小数写法：1R5、4k7、4K7、1M2、2R2
    m_emb = re.fullmatch(r"(\d+)([RrKkMmGg])(\d+)", t)
    if m_emb:
        whole, unit, frac = m_emb.groups()
        u = unit.upper()
        mult = 1.0 if u == "R" else _R_MULT.get(u, 1.0)
        return (float(whole) + float("0." + frac)) * mult

    # 常规写法：数值 + 可选倍率 + 可选 Ω/R/ohm 单位
    m = re.fullmatch(
        r"([+-]?(?:\d+(?:\.\d*)?|\.\d+))\s*([kKmMgG]?)\s*(?:[RrΩω]|ohms?|欧姆?)?",
        t,
        flags=re.IGNORECASE,
    )
    if not m:
        return None
    num_s, mult_s = m.groups()
    try:
        val = float(num_s)
    except ValueError:
        return None
    if mult_s == "":
        mult = 1.0
    elif mult_s.lower() == "k":
        mult = 1e3
    elif mult_s == "M":
        mult = 1e6
    elif mult_s.lower() == "g":
        mult = 1e9
    elif mult_s.lower() == "m":
        mult = 1e6
    else:
        mult = 1.0
    if not math.isfinite(val):
        return None
    return val * mult


def parse_capacitance_f(s: Any) -> Optional[float]:
    """解析电容值字符串为法拉（支持 '100nF'、'22uF'、'10µF'、'20pF'、'4.7uF' 等）。"""
    if s is None or isinstance(s, bool):
        return None
    if isinstance(s, (int, float)):
        return float(s) if math.isfinite(float(s)) and s > 0 else None
    t = _strip_unit_suffix(str(s))
    if not t:
        return None

    # 嵌入式小数：4p7、10n5（较少见但兼容）
    m_emb = re.fullmatch(r"(\d+)([pPnNuUµμ])(\d+)\s*[Ff]?", t)
    if m_emb:
        whole, unit, frac = m_emb.groups()
        if unit in ("u", "U", "µ", "μ"):
            mult = 1e-6
        elif unit in ("p", "P"):
            mult = 1e-12
        else:
            mult = 1e-9
        return (float(whole) + float("0." + frac)) * mult

    m = re.fullmatch(
        r"([+-]?(?:\d+(?:\.\d*)?|\.\d+))\s*([pPnNuUmMµμ]?)\s*[fF]",
        t,
    )
    if not m:
        return None
    num_s, unit_s = m.groups()
    try:
        val = float(num_s)
    except ValueError:
        return None
    if val < 0 or not math.isfinite(val):
        return None
    if unit_s in ("µ", "μ"):
        mult = 1e-6
    elif unit_s.lower() == "p":
        mult = 1e-12
    elif unit_s.lower() == "n":
        mult = 1e-9
    elif unit_s.lower() == "u":
        mult = 1e-6
    elif unit_s == "m":
        mult = 1e-3
    elif unit_s == "M":
        mult = 1e-3
    else:
        mult = 1.0
    return val * mult


def _is_auto_net(net: str) -> bool:
    return net.startswith("N$")


def _gnd_predicate():
    """基于网络名称判断是否为地网络（GND/VSS/AGND 等，排除信号名中的偶然子串）。"""

    def _is_gnd(net: str) -> bool:
        u = net.strip().upper()
        if u in ("GND", "AGND", "DGND", "PGND", "SGND", "GNDA", "GNDD", "VSS", "VSSA", "VSSD", "0V", "GROUND"):
            return True
        if u.startswith("GND") and (len(u) == 3 or u[3] in "_-0123456789A"):
            return True
        if u.endswith("_GND") or u.endswith("-GND") or u.endswith("_VSS"):
            return True
        return False

    return _is_gnd


def _voltage_from_name(net: str) -> Optional[float]:
    m = _VOLT_RE.search(net)
    if m:
        whole, frac = m.groups()
        try:
            v = float(whole) if not frac else float(f"{whole}.{frac}")
            return v if v > 0 else None
        except ValueError:
            return None
    u = net.strip().upper()
    if u in _NAMED_RAILS:
        return _NAMED_RAILS[u]
    # VBAT_3V7 之类已有上面电压匹配；处理 VBAT+ / VCC_3V3
    if u.startswith("VBAT") or u.startswith("VBATT"):
        return 3.7
    return None


def _is_power_like(net: str, power_rails: dict[str, float], reg_nets: set[str]) -> bool:
    if not net or _is_auto_net(net):
        return net in reg_nets
    if net in power_rails or net in reg_nets:
        return True
    if _voltage_from_name(net) is not None:
        return True
    u = net.strip().upper()
    return u in ("VCC", "VDD", "AVCC", "AVDD", "VCCIO", "VDDIO", "VBAT", "VBUS")


def _pin_net(refdes: str, pin, pin_to_net: dict[str, str]) -> str:
    pn = str(pin.pin_number)
    v = pin_to_net.get(f"{refdes}.{pn}")
    if v is None and pin.pin_name:
        v = pin_to_net.get(f"{refdes}.{str(pin.pin_name)}")
    if v is None:
        v = pin.net or ""
    return str(v or "")


def _infer_regulator_voltage(comp: ComponentInfo, vout_net: str) -> float:
    v = _voltage_from_name(vout_net)
    if v is not None:
        return v
    text = f"{comp.value} {comp.mpn} {comp.attrs.get('Manufacturer Part', '')} {comp.attrs.get('LCSC Part Name', '')}".upper()
    # 常见型号电压编码：1117-3.3 / ME6211C33 / XC6206P332 / AMS1117-5.0
    m = re.search(r"([135])\s*[V\.]\s*([0385])(?![0-9])", text)
    if m:
        cand = float(f"{m.group(1)}.{m.group(2)}")
        if 0.8 <= cand <= 24.0:
            return cand
    m2 = re.search(r"(?:C33|P33|-33|_33)(?!\d)", text)
    if m2:
        return 3.3
    if re.search(r"1\.2V|C12(?!\d)|P12(?!\d)", text):
        return 1.2
    if re.search(r"1\.8V|C18(?!\d)|P18(?!\d)", text):
        return 1.8
    if re.search(r"2\.5V|C25(?!\d)|P25(?!\d)", text):
        return 2.5
    if re.search(r"5\.0V|C50(?!\d)|P50(?!\d)|1117-5(?![0-9])", text):
        return 5.0
    if re.search(r"1117-3\.3|1117-33", text):
        return 3.3
    return 3.3


def _is_led_comp(c: ComponentInfo) -> bool:
    u = c.refdes.upper()
    if u.startswith("LED") or u.startswith("LD"):
        return True
    if u.startswith("D"):
        text = f"{c.value} {c.mpn} {c.attrs.get('LCSC Part Name', '')}".upper()
        if "LED" in text or "发光二极管" in text:
            return True
        if "Voltage - Forward(Vf)" in c.attrs and ("Color" in str(c.attrs) or "波长" in str(c.attrs.get("Description", ""))):
            return True
    return False


def _cap_refdes_for_supply_pin(
    net: str,
    cap_refs: list[str],
    refdes_ic: str,
    pin_num: str,
    pin_name: str,
    board: Optional[BoardModel],
    comp_ic: ComponentInfo,
) -> list[str]:
    """对电源网络上的去耦电容按与 IC 电源焊盘的 PCB 距离升序排序。"""
    refs = list(dict.fromkeys(cap_refs))
    if not refs:
        return []
    if board is None:
        return sorted(refs)

    # 建立 (refdes, number) -> 焊盘 索引
    pads_by_ref: dict[str, list] = defaultdict(list)
    for p in board.pads:
        pads_by_ref[p.refdes].append(p)

    ic_pads = [p for p in pads_by_ref.get(refdes_ic, []) if str(p.number) == str(pin_num)]
    ic_pts: list[tuple[float, float]] = []
    matched_ic_net = [p for p in ic_pads if p.net == net]
    chosen_ic_pads = matched_ic_net or ic_pads
    if chosen_ic_pads:
        ic_pts = [(p.x, p.y) for p in chosen_ic_pads]
    else:
        for bc in board.components:
            if bc.refdes == refdes_ic:
                ic_pts.append((bc.pcb_x, bc.pcb_y))
                break
    if not ic_pts:
        return sorted(refs)

    def cap_dist(cr: str) -> tuple[float, str]:
        cpads = pads_by_ref.get(cr, [])
        on_net = [p for p in cpads if p.net == net]
        use = on_net or cpads
        if not use:
            return (float("inf"), cr)
        best = min(math.hypot(cp.x - ipx, cp.y - ipy) for cp in use for (ipx, ipy) in ic_pts)
        return (best, cr)

    return [cr for _, cr in sorted((cap_dist(r) for r in refs), key=lambda t: (t[0], t[1]))]


def analyze_topology(
    components: list[ComponentInfo],
    pin_to_net: dict[str, str],
    nets: dict[str, list[str]],
    board: Optional[BoardModel] = None,
) -> TopologyInfo:
    """分析原理图连接关系，填充 TopologyInfo 全部字段。"""
    info = TopologyInfo()
    comps = sorted(components or [], key=lambda c: c.refdes)

    all_nets_set: set[str] = set(nets or {}) | {str(v) for v in (pin_to_net or {}).values() if v}
    for c in comps:
        for p in c.pins:
            n = _pin_net(c.refdes, p, pin_to_net)
            if n:
                all_nets_set.add(n)

    is_gnd = _gnd_predicate()
    gnd_nets = sorted(n for n in all_nets_set if is_gnd(n))
    info.gnd_nets = gnd_nets
    gnd_set = set(gnd_nets)

    # 电源轨初识别（按名称电压或命名约定，排除 GND 与自动命名 N$ 网络）
    power_rails: dict[str, float] = {}
    for n in sorted(all_nets_set):
        if is_gnd(n) or _is_auto_net(n):
            continue
        v = _voltage_from_name(n)
        if v is not None and v > 0:
            power_rails[n] = v

    # 稳压器识别（U* 且具 VIN/VOUT/GND 类引脚）
    regulators: list[dict[str, Any]] = []
    reg_out_nets: set[str] = set()
    for c in comps:
        if not c.refdes.upper().startswith("U"):
            continue
        vin_pins, vout_pins = [], []
        gnd_pin_net = ""
        has_gnd_pin = False
        for p in c.pins:
            pname = str(p.pin_name or "").strip()
            n = _pin_net(c.refdes, p, pin_to_net)
            if _VIN_PIN_RE.match(pname):
                vin_pins.append((p, n))
            if _VOUT_PIN_RE.match(pname):
                vout_pins.append((p, n))
            if _GND_PIN_RE.match(pname) or (n and is_gnd(n)):
                has_gnd_pin = True
                if n and is_gnd(n) and not gnd_pin_net:
                    gnd_pin_net = n
        if not (vin_pins and vout_pins and has_gnd_pin):
            continue
        vin_net = next((n for _p, n in vin_pins if n), "")
        vout_net = next((n for _p, n in vout_pins if n), "")
        gnd_net = gnd_pin_net or (gnd_nets[0] if gnd_nets else "GND")
        regulators.append(
            {
                "refdes": c.refdes,
                "vin": vin_net,
                "vout": vout_net,
                "gnd": gnd_net,
                "vin_net": vin_net,
                "vout_net": vout_net,
                "gnd_net": gnd_net,
                "value": c.value,
                "mpn": c.mpn,
            }
        )
        if vout_net and not is_gnd(vout_net):
            reg_out_nets.add(vout_net)
            if vout_net not in power_rails:
                power_rails[vout_net] = _infer_regulator_voltage(c, vout_net)
        if vin_net and not is_gnd(vin_net) and vin_net not in power_rails:
            vv = _voltage_from_name(vin_net)
            if vv:
                power_rails[vin_net] = vv
    info.regulators = regulators
    info.power_rails = dict(sorted(power_rails.items()))

    reg_nets = set(reg_out_nets)
    for r in regulators:
        if r.get("vin"):
            reg_nets.add(r["vin"])

    # 电容与 GND 的关系：按非地网络收集电容（供去耦表与电源脚距离排序）
    caps_on_net_to_gnd: dict[str, list[str]] = defaultdict(list)
    for c in comps:
        u = c.refdes.upper()
        if not u.startswith("C"):
            continue
        # 跳过 DNP 器件
        if str(c.attrs.get("Add into BOM", "")).lower() == "no" or "DNP" in str(c.value).upper():
            continue
        pin_nets = [_pin_net(c.refdes, p, pin_to_net) for p in c.pins]
        has_gnd_end = any(is_gnd(n) for n in pin_nets)
        if not has_gnd_end:
            continue
        other_nets = {n for n in pin_nets if n and not is_gnd(n)}
        for n in other_nets:
            caps_on_net_to_gnd[n].append(c.refdes)

    for n in sorted(caps_on_net_to_gnd):
        caps_on_net_to_gnd[n] = sorted(set(caps_on_net_to_gnd[n]))

    decap_by_rail: dict[str, list[str]] = {}
    for rail in sorted(power_rails):
        decap_by_rail[rail] = list(caps_on_net_to_gnd.get(rail, []))
    info.decoupling_caps_by_net = decap_by_rail

    # 上下拉电阻识别（R* 一端在电源轨/另一端在信号网 => 上拉；一端 GND 另一端信号 => 下拉）
    pullups: dict[str, dict[str, Any]] = {}
    pulldowns: dict[str, dict[str, Any]] = {}
    resistor_nets: dict[str, list[str]] = {}
    for c in comps:
        u = c.refdes.upper()
        if not u.startswith("R"):
            continue
        if str(c.attrs.get("Add into BOM", "")).lower() == "no" or "DNP" in str(c.value).upper():
            continue
        pn_list = []
        for p in c.pins:
            n = _pin_net(c.refdes, p, pin_to_net)
            if n and n not in pn_list:
                pn_list.append(n)
        resistor_nets[c.refdes] = pn_list
        if len(pn_list) < 2:
            continue
        ohms = parse_resistance_ohm(c.value)
        # 遍历两端组合（处理 0 欧短接之外的常规双端电阻）
        for i in range(len(pn_list)):
            for j in range(len(pn_list)):
                if i == j:
                    continue
                a, b = pn_list[i], pn_list[j]
                # a 作为信号端候选：非 GND、非电源轨/电源名
                a_is_power = _is_power_like(a, power_rails, reg_nets)
                b_is_power = _is_power_like(b, power_rails, reg_nets)
                if is_gnd(a) or a_is_power or not a:
                    continue
                if b in gnd_set or is_gnd(b):
                    if a not in pulldowns:
                        pulldowns[a] = {
                            "resistor": c.refdes,
                            "rail": b,
                            "value": c.value,
                            "ohms": ohms,
                        }
                elif b_is_power or (b in power_rails):
                    if a not in pullups:
                        pullups[a] = {
                            "resistor": c.refdes,
                            "rail": b,
                            "value": c.value,
                            "ohms": ohms,
                        }
    info.pullups = dict(sorted(pullups.items()))
    info.pulldowns = dict(sorted(pulldowns.items()))

    # IC 电源脚与对应去耦电容（按 PCB 距离近者优先）
    ic_supply_pins: dict[str, list[dict[str, Any]]] = {}
    for c in comps:
        if not c.refdes.upper().startswith("U"):
            continue
        entries: list[dict[str, Any]] = []
        for p in c.pins:
            net = _pin_net(c.refdes, p, pin_to_net)
            if not net or is_gnd(net):
                continue
            pname = str(p.pin_name or "").strip()
            is_supply = (net in power_rails) or bool(_SUPPLY_NAME_RE.match(pname))
            if not is_supply:
                continue
            # 纯信号且恰好在电源网络上的脚不算（如某些 GPIO 接了电源——保守按电源脚处理合理）
            cands = caps_on_net_to_gnd.get(net, [])
            cap_refs = _cap_refdes_for_supply_pin(
                net, cands, c.refdes, str(p.pin_number), pname, board, c
            )
            entries.append(
                {
                    "refdes": c.refdes,
                    "pin_number": str(p.pin_number),
                    "pin_name": pname,
                    "net": net,
                    "cap_refdes": cap_refs,
                }
            )
        if entries:
            ic_supply_pins[c.refdes] = entries
    info.ic_supply_pins = ic_supply_pins

    # USB Type-C CC 脚识别
    cc_pins: dict[str, str] = {}
    for c in comps:
        for p in c.pins:
            pname = str(p.pin_name or "").strip()
            m = _CC_PIN_RE.match(pname)
            if m:
                net = _pin_net(c.refdes, p, pin_to_net)
                if net:
                    cc_pins[net] = f"CC{m.group(1)}"
    for n in sorted(all_nets_set):
        if _is_auto_net(n) or is_gnd(n):
            continue
        m2 = _CC_NET_RE.search(n)
        if m2 and n not in cc_pins:
            cc_pins[n] = f"CC{m2.group(1)}"
    info.cc_pins = dict(sorted(cc_pins.items()))

    # SW 开关节点识别（IC SW/PH/LX 脚，或电感一端接电源/IC 而另一端为非电源功率节点）
    sw_set: set[str] = set()
    for c in comps:
        if not c.refdes.upper().startswith("U"):
            continue
        for p in c.pins:
            pname = str(p.pin_name or "").strip().upper()
            if re.match(r"^(SW|SW\d+|PH|LX|SWITCH)(_\d+)?$", pname):
                net = _pin_net(c.refdes, p, pin_to_net)
                if net and not is_gnd(net) and not _is_power_like(net, power_rails, reg_nets):
                    sw_set.add(net)

    # 电感辅助识别：L* 一端是电源轨/VIN/VOUT，另一端连接芯片或二极管且非电源/GND
    ic_pin_nets: set[str] = set()
    diode_pin_nets: set[str] = set()
    for c in comps:
        u = c.refdes.upper()
        for p in c.pins:
            n = _pin_net(c.refdes, p, pin_to_net)
            if not n:
                continue
            if u.startswith("U"):
                ic_pin_nets.add(n)
            elif u.startswith("D") and not _is_led_comp(c):
                diode_pin_nets.add(n)

    for c in comps:
        if not c.refdes.upper().startswith("L"):
            continue
        pn_list = []
        for p in c.pins:
            n = _pin_net(c.refdes, p, pin_to_net)
            if n and n not in pn_list:
                pn_list.append(n)
        if len(pn_list) != 2:
            continue
        a, b = pn_list
        a_pow = _is_power_like(a, power_rails, reg_nets)
        b_pow = _is_power_like(b, power_rails, reg_nets)
        if a_pow != b_pow:
            other = b if a_pow else a
            if not is_gnd(other) and (other in ic_pin_nets or other in diode_pin_nets):
                sw_set.add(other)
    info.sw_nodes = sorted(sw_set)

    # 差分对识别（DP/DM、D+/D-、_P/_N 或连接器差分引脚名）
    diff_pairs: list[list[str]] = []
    seen_pair: set[tuple[str, str]] = set()
    seen_unordered: set[tuple[str, str]] = set()
    usb_diff_nets: set[str] = set()

    # 每个网络实际关联的原理图引脚数（用于区分「已连接布线」与「悬空单脚自动网 N$」）
    net_pin_count: dict[str, int] = defaultdict(int)
    for c in comps:
        for p in c.pins:
            n = _pin_net(c.refdes, p, pin_to_net)
            if n:
                net_pin_count[n] += 1

    def add_diff(pos: str, neg: str, is_usb: bool = False) -> None:
        if not pos or not neg or pos == neg:
            return
        key = (pos, neg)
        ukey = (min(pos, neg), max(pos, neg))
        if key not in seen_pair and ukey not in seen_unordered:
            seen_pair.add(key)
            seen_unordered.add(ukey)
            diff_pairs.append([pos, neg])
        if is_usb:
            usb_diff_nets.add(pos)
            usb_diff_nets.add(neg)

    non_auto_nets = sorted(n for n in all_nets_set if not _is_auto_net(n) and not is_gnd(n))
    net_set_all = set(non_auto_nets)
    for n in non_auto_nets:
        u = n.upper()
        partner = ""
        pos = ""
        is_usb_num = False
        m_num = re.search(r"DP(\d+)$", u)
        if m_num and (m_num.start() == 0 or u[m_num.start() - 1] in "_-/" or u[:m_num.start()].endswith("USB")):
            # Type-C / USB2.0 多通道命名：DP1/DN1、DP2/DN2、USB_DP1/USB_DN1 等按编号配对
            base = n[:m_num.start()]
            grp = m_num.group(1)
            for cand in (base + "DN" + grp, base + "dn" + grp, base + "Dn" + grp):
                if cand in net_set_all:
                    partner = cand
                    break
            pos = n
            is_usb_num = True
        elif u.endswith("_DP"):
            base = n[:-3]
            partner = base + "_DM" if base + "_DM" in net_set_all else base + "_dm"
            pos = n
        elif u.endswith("DP") and len(n) > 2:
            base = n[:-2]
            partner = base + "DM" if base + "DM" in net_set_all else base + "dm"
            pos = n
        elif n.endswith("_P"):
            base = n[:-2]
            partner = base + "_N" if base + "_N" in net_set_all else base + "_n"
            pos = n
        elif n.endswith("+"):
            base = n[:-1]
            partner = base + "-" if base + "-" in net_set_all else ""
            pos = n
        if pos and partner and partner in net_set_all:
            # USB_DP/USB_DM/D+/D-/DP1/DN1 等归为 USB 差分；通用 _P/_N 差分对角色保持 signal
            is_usb_role = is_usb_num or ("USB" in u) or u.endswith("DP") or u.endswith("D+") or u in ("DP", "D+")
            add_diff(pos, partner, is_usb_role)

    # 从引脚名补抓 USB D+/D- 对（支持 DP1/DN1、DP2/DN2 分组配对与 N$ 自动命名已连线网络）
    for c in comps:
        buckets: dict[str, dict[str, str]] = {}
        for p in c.pins:
            info_pn = usb_pin_pos_neg_group(str(p.pin_name or ""))
            if info_pn is None:
                continue
            kind, grp = info_pn
            net = _pin_net(c.refdes, p, pin_to_net)
            if not net or is_gnd(net):
                continue
            # 悬空引脚的 N$ 自动网只属于 1 个引脚，不能当成可用差分网络配对
            if _is_auto_net(net) and max(net_pin_count.get(net, 0), len((nets or {}).get(net, []) or [])) < 2:
                if board is None or sum(1 for bp in board.pads if bp.net == net) < 2:
                    continue
            slot = buckets.setdefault(grp, {})
            slot.setdefault(kind, net)
        def _grp_sort_key(g: str) -> tuple[int, int, str]:
            return (0, 0, "") if g == "" else (1, int(g) if g.isdigit() else 0, g)
        for grp in sorted(buckets.keys(), key=_grp_sort_key):
            slot = buckets[grp]
            if "pos" in slot and "neg" in slot:
                add_diff(slot["pos"], slot["neg"], True)
    info.diff_pairs = diff_pairs
    info.usb_diff_nets = sorted(usb_diff_nets)

    # 晶振网络
    xtal_set: set[str] = set()
    for c in comps:
        u = c.refdes.upper()
        if u.startswith("X") or u.startswith("Y") or u.startswith("XTAL"):
            for p in c.pins:
                n = _pin_net(c.refdes, p, pin_to_net)
                if n and not is_gnd(n) and not _is_power_like(n, power_rails, reg_nets):
                    xtal_set.add(n)
    for n in non_auto_nets:
        if not is_gnd(n) and _XTAL_NET_RE.search(n):
            xtal_set.add(n)
    info.xtal_nets = sorted(xtal_set)

    # LED 网络（非 GND、非电源轨的 LED 电极网络）
    led_nets: dict[str, dict[str, Any]] = {}
    for c in comps:
        if not _is_led_comp(c):
            continue
        for p in c.pins:
            n = _pin_net(c.refdes, p, pin_to_net)
            if not n or is_gnd(n) or _is_power_like(n, power_rails, reg_nets):
                continue
            sr = ""
            for r_ref, rnets in resistor_nets.items():
                if n in rnets and r_ref != c.refdes:
                    sr = r_ref
                    break
            led_nets.setdefault(
                n,
                {
                    "led": c.refdes,
                    "refdes": c.refdes,
                    "value": c.value,
                    "pin_number": str(p.pin_number),
                    "resistor": sr,
                },
            )
    info.led_nets = dict(sorted(led_nets.items()))

    # 网络角色归类（优先级：GND > power > usb_cc > usb_diff > buck_sw > i2c > xtal > led > signal）
    roles: dict[str, str] = {}
    role_targets = (
        set(all_nets_set)
        | set(cc_pins.keys())
        | set(led_nets.keys())
        | set(sw_set)
        | set(xtal_set)
        | set(pullups.keys())
        | set(pulldowns.keys())
    )
    for n in sorted(role_targets):
        if not n:
            continue
        if is_gnd(n) or n in gnd_set:
            role = "gnd"
        elif n in power_rails:
            role = "power"
        elif n in cc_pins:
            role = "usb_cc"
        elif n in usb_diff_nets or _is_usb_diff_name(n):
            role = "usb_diff"
        elif n in sw_set:
            role = "buck_sw"
        elif _I2C_RE.search(n) or n.upper().startswith(("SCL", "SDA")) or n in pullups:
            role = "i2c"
        elif n in xtal_set:
            role = "xtal"
        elif n in led_nets:
            role = "led"
        else:
            role = "signal"
        roles[n] = role
    info.roles_by_net = roles
    return info


def _is_usb_diff_name(net: str) -> bool:
    u = net.upper()
    return (
        u in ("USB_DP", "USB_DM", "USB_D+", "USB_D-", "D+", "D-", "USBDP", "USBDM")
        or u.startswith("USB_DP")
        or u.startswith("USB_DM")
        or u.startswith("USB_D+")
        or u.startswith("USB_D-")
    )
