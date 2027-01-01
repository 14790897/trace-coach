"""网络电气角色识别：结合原理图拓扑结果与网络命名启发式规则。"""
from __future__ import annotations

import re

from tracecoach.model import SelectedTarget

ROLE_LABELS: dict[str, str] = {
    "power": "电源分配",
    "gnd": "地回流",
    "buck_sw": "Buck 开关节点",
    "i2c": "I²C 总线",
    "usb_cc": "Type-C CC 配置通道",
    "usb_diff": "USB 差分对",
    "xtal": "晶振时钟",
    "led": "LED 指示/负载",
    "signal": "普通信号",
}

_GND_EXACT = {"GND", "AGND", "DGND", "PGND", "VSS", "VSSA", "VSSD", "VEE", "EARTH", "GNDA", "GNDD"}
_SW_EXACT = {"SW", "SW1", "SW2", "LX", "PH", "SW_NODE", "BUCK_SW", "SW_PIN"}
_I2C_EXACT = {"SCL", "SDA", "I2C_SCL", "I2C_SDA", "I2C0_SCL", "I2C0_SDA", "I2C1_SCL", "I2C1_SDA"}
_USB_CC_EXACT = {"CC", "CC1", "CC2", "USB_CC", "USB_CC1", "USB_CC2", "TYPEC_CC1", "TYPEC_CC2"}
_USB_DIFF_EXACT = {
    "USB_DP", "USB_DM", "USB_D+", "USB_D-", "USBD+", "USBD-", "USBD_P", "USBD_N",
    "USBDP", "USBDM", "D+", "D-", "DP", "DM", "USB_P", "USB_N",
}
_POWER_EXACT = {
    "VCC", "VDD", "3V3", "5V", "12V", "1V8", "1V2", "2V5", "AVCC", "AVDD", "DVDD",
    "VDDIO", "VCCIO", "VBAT", "VBUS", "VIN", "VOUT", "VBATT", "PWR", "POWER",
}


def _name_role(net: str) -> str | None:
    """按网络名启发式判断角色；判不出返回 None。"""
    u = net.strip().upper()
    if not u:
        return None
    if u in _GND_EXACT or u.startswith("GND") or u.endswith("_GND"):
        return "gnd"
    if u in _SW_EXACT or re.match(r"^(SW|LX)\d+$", u):
        return "buck_sw"
    if u in _USB_CC_EXACT or u.endswith("_CC1") or u.endswith("_CC2"):
        return "usb_cc"
    if u in _USB_DIFF_EXACT or "USB_DP" in u or "USB_DM" in u or u.startswith("USB_D"):
        return "usb_diff"
    if u in _I2C_EXACT or u.startswith("I2C") or u.endswith("_SCL") or u.endswith("_SDA"):
        return "i2c"
    if "XTAL" in u or "OSC_IN" in u or "OSC_OUT" in u or u.startswith("XIN") or u.startswith("XOUT"):
        return "xtal"
    if "LED" in u:
        return "led"
    if u in _POWER_EXACT or u.startswith(("VCC", "VDD", "+")) or re.match(r"^[+-]?\d+(?:\.\d+)?V", u):
        return "power"
    if re.match(r"^\dV\d$", u):
        return "power"
    return None


def classify_net(net: str, topology=None) -> str:
    """识别网络角色，返回 ROLE_LABELS 中的 key（未知归为 'signal'）。"""
    net = (net or "").strip() if isinstance(net, str) else ""
    if topology is not None and net:
        roles_by_net = getattr(topology, "roles_by_net", None) or {}
        r = roles_by_net.get(net)
        if isinstance(r, str) and r in ROLE_LABELS:
            return r
        if net in (getattr(topology, "gnd_nets", None) or []):
            return "gnd"
        if net in (getattr(topology, "sw_nodes", None) or []):
            return "buck_sw"
        cc_pins = getattr(topology, "cc_pins", None) or {}
        if net in cc_pins:
            return "usb_cc"
        for pair in getattr(topology, "diff_pairs", None) or []:
            if isinstance(pair, (list, tuple)) and net in pair and len(pair) == 2:
                # 仅把 USB 差分对归 usb_diff；其它差分对也先按 usb_diff 高速差分规则给约束
                return "usb_diff"
        if net in (getattr(topology, "xtal_nets", None) or []):
            return "xtal"
        led_nets = getattr(topology, "led_nets", None) or {}
        if net in led_nets:
            return "led"
        power_rails = getattr(topology, "power_rails", None) or {}
        if net in power_rails:
            return "power"

    named = _name_role(net)
    if named:
        return named
    if topology is not None and net:
        # 拓扑里出现过但 roles_by_net 未覆盖的网络兜底
        if net in (getattr(topology, "power_rails", None) or {}):
            return "power"
    return "signal"


def classify_selection(target: SelectedTarget, topology=None) -> str:
    """根据选中目标（飞线/焊盘/走线）识别其网络角色。"""
    net = getattr(target, "net", "") or ""
    if not net:
        nets = getattr(target, "nets", None) or []
        net = nets[0] if nets else ""
    if not net:
        extra = getattr(target, "extra", None) or {}
        if isinstance(extra, dict):
            net = extra.get("net", "") or ""
    return classify_net(net, topology)
