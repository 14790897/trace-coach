"""载流线宽与过孔数量估算（IPC-2221 + 工程保守降额）。"""
from __future__ import annotations

import math

# IPC-2221 公式常数：I = k * dT^0.44 * A^0.725（I 单位 A，A 单位 sq mil）
_K_EXTERNAL = 0.048
_K_INTERNAL = 0.024
# 1 oz 铜箔厚度（mil）
_OZ_TO_MIL = 1.378
# IPC-2221 理论值基于理想散热，实际密闭/小型设备需留截面降额裕量（兼顾「1A≈40mil/1mm」工程经验）
_DERATING_FACTOR = 3.5
# 12mil 钻孔过孔的保守载流能力（mA/颗）
_VIA_AMPACITY_MA_AT_12MIL = 350.0


def _ceil_half(value: float) -> float:
    """向上取整到 0.5mil，消除浮点误差导致的整数误判。"""
    return math.ceil(round(value * 2.0, 6)) / 2.0


def trace_width_for_current(
    current_ma: float,
    copper_oz: float = 1.0,
    temp_rise_c: float = 10.0,
    internal: bool = False,
) -> float:
    """按 IPC-2221 反解最小线宽（mil），乘保守降额系数后向上取整到 0.5mil。

    外层 k=0.048、内层 k=0.024，铜厚按 1oz=1.378mil 折算。
    1000mA / 1oz / 外层 / 10°C 结果约为 41.5mil。
    """
    try:
        cur = float(current_ma)
        oz = float(copper_oz)
        dt = float(temp_rise_c)
    except (TypeError, ValueError):
        return 0.5
    if cur <= 0 or oz <= 0 or dt <= 0 or not (math.isfinite(cur) and math.isfinite(oz) and math.isfinite(dt)):
        return 0.5
    k = _K_INTERNAL if internal else _K_EXTERNAL
    area_sq_mil = (cur / 1000.0 / (k * (dt ** 0.44))) ** (1.0 / 0.725)
    raw_width = area_sq_mil / (oz * _OZ_TO_MIL)
    return max(0.5, _ceil_half(raw_width * _DERATING_FACTOR))


def via_recommendation(current_ma: float, hole_mil: float = 12.0) -> tuple[int, float, float]:
    """按电流估算过孔需求，返回 (数量, 外径 mil, 钻孔 mil)。

    12mil 钻孔按 0.35A/颗保守估算；默认钻孔 12mil、外径 24mil。
    """
    try:
        cur = float(current_ma)
        hole = float(hole_mil)
    except (TypeError, ValueError):
        cur, hole = 0.0, 12.0
    if not math.isfinite(hole) or hole <= 0:
        hole = 12.0
    if not math.isfinite(cur) or cur < 0:
        cur = 0.0
    per_via_ma = _VIA_AMPACITY_MA_AT_12MIL * (hole / 12.0)
    count = max(1, int(math.ceil(cur / per_via_ma - 1e-9)))
    diameter = max(24.0, hole + 12.0)
    return count, round(diameter, 2), round(hole, 2)


def estimate_net_current_ma(
    net: str,
    role: str = "signal",
    topology=None,
    default_ma: float | None = None,
) -> float:
    """估算网络负载电流（mA）。

    显式传入 default_ma 时优先采用；否则按角色经验值：
    电源/GND 回流 500mA、buck_sw 1000mA、led 20mA、普通信号 20mA。
    """
    if default_ma is not None:
        try:
            v = float(default_ma)
            if math.isfinite(v) and v > 0:
                return v
        except (TypeError, ValueError):
            pass

    if topology is not None and net:
        led_info = (getattr(topology, "led_nets", None) or {}).get(net)
        if isinstance(led_info, dict):
            for key in ("current_ma", "current", "ma"):
                val = led_info.get(key)
                if isinstance(val, (int, float)) and not isinstance(val, bool) and val > 0:
                    return float(val)

    role_defaults = {
        "power": 500.0,
        "gnd": 500.0,
        "buck_sw": 1000.0,
        "led": 20.0,
        "signal": 20.0,
        "i2c": 20.0,
        "usb_cc": 20.0,
        "usb_diff": 20.0,
        "xtal": 20.0,
    }
    return float(role_defaults.get(role, 20.0))
