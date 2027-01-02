"""Core data contracts shared across TraceCoach modules.

Units:
- All PCB geometry uses **mil** (1 mil = 0.0254 mm), matching the EasyEDA PCB API.
- Schematic coordinates (`sch_x`/`sch_y`) use EasyEDA schematic source units (**10 mil = 0.01 inch**).
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field, is_dataclass
from typing import Any, Optional

Point = tuple[float, float]


@dataclass
class PinInfo:
    designator: str
    pin_number: str
    pin_name: str = ""
    net: str = ""
    # Schematic absolute coordinates (10-mil units)
    sch_x: float = 0.0
    sch_y: float = 0.0


@dataclass
class ComponentInfo:
    refdes: str
    value: str = ""
    footprint_name: str = ""
    lcsc: str = ""
    mpn: str = ""
    comp_id: str = ""
    symbol_uuid: str = ""
    device_uuid: str = ""
    sch_x: float = 0.0
    sch_y: float = 0.0
    sch_rotation: float = 0.0
    sch_mirror: bool = False
    pcb_x: float = 0.0
    pcb_y: float = 0.0
    pcb_rotation: float = 0.0
    pcb_layer: int = 1
    pins: list[PinInfo] = field(default_factory=list)
    attrs: dict[str, str] = field(default_factory=dict)


@dataclass
class Pad:
    primitive_id: str
    component_id: str = ""
    refdes: str = ""
    number: str = ""
    pin_name: str = ""
    net: str = ""
    x: float = 0.0
    y: float = 0.0
    width: float = 20.0
    height: float = 20.0
    layer: int = 1
    hole_diameter: float = 0.0


@dataclass
class Track:
    primitive_id: str = ""
    net: str = ""
    layer: int = 1
    x1: float = 0.0
    y1: float = 0.0
    x2: float = 0.0
    y2: float = 0.0
    width: float = 10.0


@dataclass
class Via:
    primitive_id: str = ""
    net: str = ""
    x: float = 0.0
    y: float = 0.0
    diameter: float = 24.0
    hole_diameter: float = 12.0


@dataclass
class KeepoutZone:
    name: str
    x1: float
    y1: float
    x2: float
    y2: float
    reason: str = ""
    layer: Optional[int] = None
    source: str = ""

    @property
    def box(self) -> tuple[float, float, float, float]:
        return (min(self.x1, self.x2), min(self.y1, self.y2), max(self.x1, self.x2), max(self.y1, self.y2))


@dataclass
class RatsnestLink:
    primitive_id: str
    net: str
    start: Point
    end: Point
    start_id: str = ""
    end_id: str = ""
    start_label: str = ""
    end_label: str = ""
    length: float = 0.0


@dataclass
class BoardModel:
    name: str = "PCB1"
    uuid: str = ""
    outline: list[Point] = field(default_factory=list)
    bbox: tuple[float, float, float, float] = (0.0, 0.0, 0.0, 0.0)
    components: list[ComponentInfo] = field(default_factory=list)
    pads: list[Pad] = field(default_factory=list)
    tracks: list[Track] = field(default_factory=list)
    vias: list[Via] = field(default_factory=list)
    keepouts: list[KeepoutZone] = field(default_factory=list)
    ratslines: list[RatsnestLink] = field(default_factory=list)
    layers: list[int] = field(default_factory=lambda: [1, 2])
    stackup: dict[str, Any] = field(default_factory=dict)

    def pad_by_id(self, pid: str) -> Optional[Pad]:
        for p in self.pads:
            if p.primitive_id == pid:
                return p
        return None

    def pads_on_net(self, net: str) -> list[Pad]:
        return [p for p in self.pads if p.net == net]


@dataclass
class SelectedTarget:
    kind: str  # "ratline" | "pad" | "track" | "component" | "net"
    net: str = ""
    nets: list[str] = field(default_factory=list)
    primitive_ids: list[str] = field(default_factory=list)
    start: Point = (0.0, 0.0)
    end: Point = (0.0, 0.0)
    start_id: str = ""
    end_id: str = ""
    start_label: str = ""
    end_label: str = ""
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass
class TopologyInfo:
    gnd_nets: list[str] = field(default_factory=list)
    power_rails: dict[str, float] = field(default_factory=dict)
    decoupling_caps_by_net: dict[str, list[str]] = field(default_factory=dict)
    ic_supply_pins: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    pullups: dict[str, dict[str, Any]] = field(default_factory=dict)
    pulldowns: dict[str, dict[str, Any]] = field(default_factory=dict)
    cc_pins: dict[str, str] = field(default_factory=dict)
    sw_nodes: list[str] = field(default_factory=list)
    diff_pairs: list[list[str]] = field(default_factory=list)
    xtal_nets: list[str] = field(default_factory=list)
    led_nets: dict[str, dict[str, Any]] = field(default_factory=dict)
    regulators: list[dict[str, Any]] = field(default_factory=list)
    roles_by_net: dict[str, str] = field(default_factory=dict)
    # 明确属于 USB（含 Type-C USB2.0）差分对的网络名；未列入 diff_pairs 的通用 _P/_N 不在此列
    usb_diff_nets: list[str] = field(default_factory=list)


@dataclass
class ProjectModel:
    path: str = ""
    name: str = ""
    components: list[ComponentInfo] = field(default_factory=list)
    # net name -> list of pin references ["R1.1", "U2.3"]
    nets: dict[str, list[str]] = field(default_factory=dict)
    # "REFDES.PIN" -> net name
    pin_to_net: dict[str, str] = field(default_factory=dict)
    boards: list[BoardModel] = field(default_factory=list)
    topology: TopologyInfo = field(default_factory=TopologyInfo)
    cross_page_labels: bool = True
    meta: dict[str, Any] = field(default_factory=dict)

    def find_component(self, refdes: str) -> Optional[ComponentInfo]:
        for c in self.components:
            if c.refdes == refdes:
                return c
        return None


@dataclass
class GuidanceStep:
    order: int
    title: str
    detail: str = ""
    from_xy: Point = (0.0, 0.0)
    to_xy: Point = (0.0, 0.0)


@dataclass
class StrategySpec:
    """Validated strategy layer (produced by local rules or proposed by LLM)."""
    role: str = ""
    summary: str = ""
    explain_points: list[str] = field(default_factory=list)
    # Intermediate component refdes to visit in order, e.g. ["C4"] for decoupling cap
    via_refdes: list[str] = field(default_factory=list)
    min_width_mil: float = 10.0
    track_gap_mil: float = 8.0
    recommended_vias: int = 0
    avoid_sources: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


@dataclass
class GuidancePlan:
    target: SelectedTarget = field(default_factory=lambda: SelectedTarget(kind="ratline"))
    net: str = ""
    role: str = "signal"
    role_label: str = "普通信号"
    summary: str = ""
    explanation: str = ""
    steps: list[GuidanceStep] = field(default_factory=list)
    min_width_mil: float = 10.0
    recommended_width_mil: float = 10.0
    track_gap_mil: float = 8.0
    recommended_vias: int = 0
    via_diameter_mil: float = 24.0
    via_drill_mil: float = 12.0
    layer: int = 1
    waypoints: list[Point] = field(default_factory=list)
    polyline: list[Point] = field(default_factory=list)
    secondary_paths: list[list[Point]] = field(default_factory=list)
    avoid_zones: list[KeepoutZone] = field(default_factory=list)
    target_pads: list[dict[str, Any]] = field(default_factory=list)
    cautions: list[str] = field(default_factory=list)
    checks: list[str] = field(default_factory=list)
    source: str = "local-rules"
    llm_meta: dict[str, Any] = field(default_factory=dict)
    params: dict[str, Any] = field(default_factory=dict)


@dataclass
class InspectFinding:
    code: str
    severity: str  # "ok" | "info" | "warning" | "error"
    message: str
    segment_index: int = -1
    position: Point = (0.0, 0.0)
    measured: str = ""
    expected: str = ""
    fix_polyline: list[Point] = field(default_factory=list)
    # 结构化附加数据（如差分长度核对的 P/N 长度、skew、过孔数、连通标志等），便于 UI 与脚本消费
    details: dict[str, Any] = field(default_factory=dict)


@dataclass
class InspectReport:
    target_net: str = ""
    status: str = "pass"  # "pass" | "warn" | "fail"
    summary: str = ""
    findings: list[InspectFinding] = field(default_factory=list)
    checked_track_count: int = 0
    netlist_unchanged: bool = True


def to_plain(obj: Any) -> Any:
    """Recursively convert dataclasses/tuples to JSON-serializable structures."""
    if is_dataclass(obj) and not isinstance(obj, type):
        return {k: to_plain(v) for k, v in asdict(obj).items()}
    if isinstance(obj, (list, tuple)):
        return [to_plain(v) for v in obj]
    if isinstance(obj, dict):
        return {str(k): to_plain(v) for k, v in obj.items()}
    return obj


def _dc_from_dict(cls: type, data: dict[str, Any]) -> Any:
    if not isinstance(data, dict):
        return data
    kwargs = {}
    for k, v in data.items():
        kwargs[k] = _pointify(v) if k in ("start", "end", "from_xy", "to_xy") else v
    if cls is SelectedTarget:
        kwargs["start"] = tuple(kwargs.get("start") or (0, 0))
        kwargs["end"] = tuple(kwargs.get("end") or (0, 0))
    known = {f.name for f in cls.__dataclass_fields__.values()}
    return cls(**{k: v for k, v in kwargs.items() if k in known})


def _pointify(v: Any) -> Any:
    return tuple(v) if isinstance(v, list) else v


def target_from_dict(d: dict[str, Any]) -> SelectedTarget:
    return _dc_from_dict(SelectedTarget, d)
