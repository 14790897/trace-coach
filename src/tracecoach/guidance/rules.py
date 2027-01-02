"""本地确定性布线策略规则库与噪声/禁走区推导。"""
from __future__ import annotations

import math
import re

from tracecoach.model import BoardModel, KeepoutZone, SelectedTarget, StrategySpec
from tracecoach.pcb.current import estimate_net_current_ma, trace_width_for_current, via_recommendation
from tracecoach.pcb.roles import ROLE_LABELS, classify_net, is_usb_diff_net


def _target_net(target: SelectedTarget) -> str:
    if target.net:
        return target.net
    if target.nets:
        return target.nets[0]
    return ""


def _ceil_to_5(value: float) -> float:
    return float(max(5, int(math.ceil(value / 5.0 - 1e-9)) * 5))


def _rail_voltage(rail: str, power_rails: dict) -> float | None:
    """从 power_rails 或网络名（5V / 3V3 / +5V / 1V8 等）解析电压值。"""
    if not rail:
        return None
    if rail in (power_rails or {}):
        val = power_rails[rail]
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            return float(val)
    u = rail.upper()
    m = re.search(r"(\d)V(\d)", u)
    if m:
        return float(f"{m.group(1)}.{m.group(2)}")
    m = re.search(r"(\d+(?:\.\d+)?)\s*V", u)
    if m:
        return float(m.group(1))
    return None


def _parse_ohms(info: dict) -> float | None:
    ohms = info.get("ohms")
    if isinstance(ohms, (int, float)) and not isinstance(ohms, bool):
        return float(ohms)
    val = info.get("value")
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return float(val)
    if isinstance(val, str):
        s = val.strip().lower().replace("ω", "").replace("ohm", "").strip()
        m = re.search(r"([\d.]+)\s*([km]?)", s)
        if m:
            try:
                num = float(m.group(1))
            except ValueError:
                return None
            unit = m.group(2)
            if unit == "k":
                return num * 1000.0
            if unit == "m":
                return num * 1e6
            return num
    return None


def derive_avoid_zones(board: BoardModel, topology=None, net: str = "") -> list[KeepoutZone]:
    """生成禁走/避让区：SW 节点焊盘外扩 100mil、晶振网络焊盘外扩 60mil，并合并 board.keepouts 去重。"""
    zones: list[KeepoutZone] = []
    sw_nets = set(getattr(topology, "sw_nodes", None) or []) if topology is not None else set()
    xtal_nets = set(getattr(topology, "xtal_nets", None) or []) if topology is not None else set()

    for p in board.pads:
        if not p.net or p.net == net:
            continue
        if p.net in sw_nets:
            hw = max(p.width, 1.0) / 2.0 + 100.0
            hh = max(p.height, 1.0) / 2.0 + 100.0
            zones.append(KeepoutZone(
                name=f"SW禁走-{p.refdes or p.net}.{p.number}",
                x1=p.x - hw, y1=p.y - hh, x2=p.x + hw, y2=p.y + hh,
                reason="Buck 开关节点高频 dv/dt 噪声区，信号/电源线严禁穿越",
                layer=None,
                source="buck_sw",
            ))
        elif p.net in xtal_nets:
            hw = max(p.width, 1.0) / 2.0 + 60.0
            hh = max(p.height, 1.0) / 2.0 + 60.0
            zones.append(KeepoutZone(
                name=f"晶振禁走-{p.refdes or p.net}.{p.number}",
                x1=p.x - hw, y1=p.y - hh, x2=p.x + hw, y2=p.y + hh,
                reason="晶振时钟高 Q 谐振节点，禁止其它走线靠近/穿越以免频偏与串扰",
                layer=None,
                source="xtal",
            ))

    for z in board.keepouts:
        zones.append(z)

    out: list[KeepoutZone] = []
    seen: set[tuple] = set()
    for z in zones:
        b = z.box
        key = (round(b[0], 3), round(b[1], 3), round(b[2], 3), round(b[3], 3), z.source or "", z.layer)
        if key in seen:
            continue
        seen.add(key)
        out.append(z)
    return out


def _pick_power_decoupling(board: BoardModel, net: str, target: SelectedTarget, topology) -> str | None:
    """为电源网络挑选一颗途经去耦电容：排除起点所在电容，取离 target.end 最近者。"""
    caps = list((getattr(topology, "decoupling_caps_by_net", None) or {}).get(net, []) or []) if topology is not None else []
    best_ref = None
    best_dist = float("inf")
    seen: set[str] = set()
    ex, ey = float(target.end[0]), float(target.end[1])
    for ref in caps:
        if not isinstance(ref, str) or not ref or ref in seen:
            continue
        seen.add(ref)
        cpads = [p for p in board.pads if p.refdes == ref and p.net == net]
        if not cpads:
            continue
        if target.start_id and any(p.primitive_id == target.start_id for p in cpads):
            continue
        d = min(math.hypot(p.x - ex, p.y - ey) for p in cpads)
        if d < best_dist - 1e-9:
            best_dist = d
            best_ref = ref
    return best_ref


def _i2c_pullup_warnings(net: str, topology) -> list[str]:
    if topology is None:
        return []
    pullups = getattr(topology, "pullups", None) or {}
    power_rails = getattr(topology, "power_rails", None) or {}
    if not pullups:
        return []

    lookup_keys: list[str] = []
    for k in [net, "SCL", "SDA"]:
        if k and k not in lookup_keys:
            lookup_keys.append(k)
    u_net = (net or "").upper()
    for k in pullups:
        ku = k.upper()
        if k not in lookup_keys and u_net and (
            ku == u_net or ("SCL" in u_net and "SCL" in ku) or ("SDA" in u_net and "SDA" in ku)
        ):
            lookup_keys.append(k)

    warnings: list[str] = []
    checked: set[str] = set()
    for k in lookup_keys:
        if k not in pullups:
            continue
        info = pullups[k]
        if not isinstance(info, dict):
            continue
        res = str(info.get("resistor") or info.get("refdes") or "上拉电阻")
        dedup_key = f"{res}:{k}"
        if dedup_key in checked:
            continue
        checked.add(dedup_key)
        rail = str(info.get("rail") or "")
        v = _rail_voltage(rail, power_rails)
        if v is not None and v > 3.6:
            extra = "（即接到 5V 电源轨）" if 4.5 <= v <= 5.5 else f"（高于 3.3V 耐压上限）"
            warnings.append(
                f"I²C 上拉耐压告警：上拉电阻 {res} 接到 {rail}（{v:g}V）{extra}，"
                f"{k or net} 总线 3.3V IO 不耐 5V 风险！请改上拉到 3.3V 或增加 I²C 电平转换电路。"
            )
    return warnings


def _usb_cc_pulldown_warning(net: str, topology) -> tuple[str | None, dict | None]:
    pds = (getattr(topology, "pulldowns", None) or {}) if topology is not None else {}
    pd = pds.get(net)
    if pd is None and net:
        for k, v in pds.items():
            if k.upper() == net.upper():
                pd = v
                break
    ohms = _parse_ohms(pd) if isinstance(pd, dict) else None
    if ohms is not None and 4500.0 <= ohms <= 5600.0:
        return None, pd
    return (
        f"{net or 'CC'} 缺少 5.1kΩ Rd 下拉！未检测到 4.5kΩ~5.6kΩ 对地下拉电阻，"
        f"Type-C 接口 {net or 'CC'} 必须接 5.1kΩ Rd 下拉才能被 Source 正确识别为 Sink 设备。"
    ), pd


def local_strategy(
    board: BoardModel,
    target: SelectedTarget,
    topology=None,
    *,
    current_ma: float | None = None,
    role: str | None = None,
) -> StrategySpec:
    """基于电路拓扑与角色的本地规则策略（离线可用、确定性）。"""
    net = _target_net(target)
    role = role or classify_net(net, topology)
    cur_ma = float(current_ma) if current_ma is not None else estimate_net_current_ma(net, role, topology)
    if cur_ma <= 0:
        cur_ma = estimate_net_current_ma(net, role, topology)

    label = ROLE_LABELS.get(role, ROLE_LABELS["signal"])
    spec = StrategySpec(role=role, summary=f"{label}：{net or '所选网络'} 布线策略", min_width_mil=10.0)

    if role == "power":
        spec.min_width_mil = _ceil_to_5(trace_width_for_current(cur_ma))
        cap_ref = _pick_power_decoupling(board, net, target, topology)
        spec.via_refdes = [cap_ref] if cap_ref else []
        cap_txt = f"先去耦电容 {cap_ref} 再进芯片电源脚" if cap_ref else "先去耦电容再进芯片电源脚（本网络暂未识别到去耦电容归属）"
        spec.summary = f"电源分配 {net}：{cap_txt}，线宽 ≥{spec.min_width_mil:.0f}mil"
        spec.explain_points = [
            f"去耦顺序：电流应{cap_txt}，让高频瞬态电流就近由去耦电容供给，缩短高频电流回路、降低电源引脚纹波。",
            f"线宽载流依据：按负载电流 {cur_ma:.0f}mA 采用 IPC-2221 公式（1oz 铜、10°C 温升，外留降额裕量）计算并向上取整到 5mil，得最小线宽 {spec.min_width_mil:.0f}mil。",
            "走线全程避开 Buck SW 开关节点与电感强磁场区，减少开关噪声耦合进电源轨。",
        ]
        if cap_ref:
            spec.explain_points.append(f"推荐路径先经过 {cap_ref} 接在 {net} 上的焊盘，再前往目标电源焊盘。")
        spec.avoid_sources = ["buck_sw"]

    elif role == "gnd":
        vias_cnt, _, _ = via_recommendation(cur_ma)
        spec.recommended_vias = min(32, max(1, vias_cnt))
        spec.min_width_mil = max(10.0, _ceil_to_5(trace_width_for_current(cur_ma)))
        spec.summary = f"地回流 {net}：低阻抗就近回流、就近打孔（建议 {spec.recommended_vias} 颗地过孔）"
        spec.explain_points = [
            "低阻抗回流：地线应短而宽、就近打孔接到完整地平面，避免长细地线带来地弹与回流压降。",
            f"过孔数量按回流电流约 {cur_ma:.0f}mA 估算（12mil 钻孔按 0.35A/颗保守估算），建议 {spec.recommended_vias} 颗过孔并联。",
            "回流路径要紧贴信号/电源路径下方的参考地平面，禁止跨越地平面分割槽。",
        ]
        spec.avoid_sources = ["buck_sw"]

    elif role == "buck_sw":
        sw_cur = float(current_ma) if current_ma is not None and current_ma > 0 else 1000.0
        spec.min_width_mil = _ceil_to_5(trace_width_for_current(sw_cur))
        spec.summary = f"Buck 开关节点 {net}：短而直连接电感/续流管、缩小功率热环路"
        spec.explain_points = [
            f"短而直：SW 节点承载着开关方波高 di/dt 电流（按 {sw_cur:.0f}mA 估算线宽 {spec.min_width_mil:.0f}mil），走线越短直寄生电感越小。",
            "缩小热环路：SW 节点到电感、输入陶瓷电容与续流回路的功率环路面积要最小，减少辐射 EMI 与开关振铃。",
            "铜皮面积够用即可，不要盲目大面积铺铜扩大 SW 噪声辐射天线。",
        ]
        spec.warnings = [
            "Buck SW 节点必须远离 FB 反馈分压电阻与模拟敏感信号（补偿网络、电流采样、NTC 等），防止高频 dv/dt 耦合导致误调压或环路震荡！"
        ]
        spec.avoid_sources = ["xtal"]

    elif role == "i2c":
        spec.min_width_mil = 10.0
        spec.warnings = _i2c_pullup_warnings(net, topology)
        spec.summary = f"I²C 总线 {net}：SCL/SDA 同层平行、远离开关节点"
        spec.explain_points = [
            "建议 SCL/SDA 同层平行伴行、保持相同参考地平面，方便控制阻抗一致并降低线间串扰差异。",
            "远离 Buck SW 开关节点、电感与晶振等噪声源，避免时钟线边沿触发误采样。",
            "上拉电阻应可靠接到正确的逻辑电压轨（3.3V），阻值与总线电容匹配以支持目标速率。",
        ]
        spec.avoid_sources = ["buck_sw", "xtal"]

    elif role == "usb_cc":
        spec.min_width_mil = 10.0
        cc_warn, _ = _usb_cc_pulldown_warning(net, topology)
        if cc_warn:
            spec.warnings.append(cc_warn)
        spec.summary = f"Type-C CC 配置通道 {net}：短直走线并确认 5.1kΩ Rd 下拉"
        spec.explain_points = [
            "CC 线是 Type-C 角色识别（Source/Sink/线材方向）的配置通道，走线应短直、远离高速差分对和开关电源噪声。",
            "作为 Sink（受电设备）时 CC1/CC2 各需一颗 5.1kΩ Rd 下拉到 GND；切勿把两颗 CC 短接在一起共用一个下拉。",
            "下拉电阻尽量靠近 Type-C 连接器 CC 引脚放置，减少 CC 节点寄生电容与干扰拾取。",
        ]
        spec.avoid_sources = ["buck_sw", "xtal"]

    elif role == "usb_diff":
        if is_usb_diff_net(net, topology):
            spec.min_width_mil = 10.0
            spec.track_gap_mil = 8.0
            spec.summary = "USB 差分对：10mil 线宽 / 8mil 间距、等长同层同参考面"
            spec.explain_points = [
                "等长同层：P/N 两根线同层并排走、保持等长（差分对内长度失配越小越好，尽量 <5mil），转弯成对对称补偿。",
                "同参考面：全程参考同一连续地平面（建议线宽 10mil、对内间距 8mil 按板厂阻抗微调），不跨分割、避免 stub。",
                "少换层、少打过孔；如必须换层，P/N 成对换层并在旁边放伴随地回流过孔。",
                "远离晶振、Buck SW 节点、电感与其它高速时钟线，平行间距不足时加大隔离。",
            ]
        else:
            # 通用非 USB 差分对（如 RS-485_P/N、LVDS_P/N）：不硬套 USB 固定 10/8mil 经验值
            spec.min_width_mil = 10.0
            spec.track_gap_mil = 10.0
            spec.summary = f"通用差分对 {net}：同层伴行、按目标差分阻抗定线宽/间距并核对等长（非 USB 10/8mil）"
            spec.explain_points = [
                "非 USB 差分说明：该网络属于通用差分对而非 USB D+/D-，线宽与对内间距应按目标差分阻抗（如 RS-485/CAN 120Ω、LVDS 100Ω）及板厂叠层介质参数计算，10mil 仅为信号初始线宽参考、间距 10mil 为占位初值需按阻抗重算。",
                "等长同层：P/N 同层并排伴行、尽量等长（失配容差按信号边沿速率确定，可用 diff_skew_tol_mil 参数覆盖默认 5mil 参考容差），不跨地平面分割。",
                "端接与拓扑匹配总线规范（如 RS-485 总线末端 120Ω 端接电阻），少换层、换层成对并配地回流过孔，远离晶振与 Buck SW。",
            ]
        spec.avoid_sources = ["buck_sw", "xtal"]

    elif role == "xtal":
        spec.min_width_mil = 10.0
        spec.recommended_vias = 0
        spec.summary = f"晶振时钟 {net}：最短直连、少过孔（优先 0 过孔）、包地保护"
        spec.explain_points = [
            "晶振网络走线必须最短直连，优先同层 0 过孔连接芯片 OSC 引脚与晶振焊盘，减少寄生电容与天线效应。",
            "晶振本体与负载电容紧贴 IC 放置，下方保持完整干净地平面、不走其它信号线。",
            "远离 SW 开关节点、电感与 USB/开关电源走线，必要时用地线包围（包地）隔离。",
        ]
        spec.avoid_sources = ["buck_sw"]

    elif role == "led":
        spec.min_width_mil = 10.0
        spec.summary = f"LED 指示/负载 {net}：8~10mil 线宽、限流回路清晰"
        spec.explain_points = [
            f"LED 支路电流约 {cur_ma:.0f}mA，采用 8~10mil 线宽（推荐 10mil）足以承载并留足裕量。",
            "确认回路串有限流电阻且限流电阻靠近 LED 或驱动端，避免 LED 电流倒灌进 MCU IO。",
            "指示走线同样避开 SW 开关节点与晶振区域。",
        ]
        spec.avoid_sources = ["buck_sw"]

    else:
        spec.role = role if role in ROLE_LABELS else "signal"
        spec.min_width_mil = 10.0
        spec.summary = f"普通信号 {net}：10mil 标准信号线宽、短直走线"
        spec.explain_points = [
            "普通数字/模拟小信号采用 10mil（约 0.254mm）线宽，兼顾载流、加工良率与阻抗一致性。",
            "走线短直、优先 45° 拐角，避免锐角与长距离平行紧贴高速线。",
            "避开 Buck SW 开关节点与晶振禁走区域，保持参考地连续。",
        ]
        spec.avoid_sources = ["buck_sw"]

    return spec
