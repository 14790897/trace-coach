import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

import json
import math
import tempfile
import time
import unittest

from tracecoach.eprj3.logdoc import DocBlock, alive_items, read_documents, replay_documents
from tracecoach.eprj3.symbols import parse_device_metas, parse_symbols
from tracecoach.eprj3.schematic import parse_esch2_text, transform_point
from tracecoach.eprj3.pcb_source import compute_offline_ratslines, parse_epcb2_text, path_bbox
from tracecoach.eprj3.topology import analyze_topology, parse_capacitance_f, parse_resistance_ohm
from tracecoach.eprj3.project import load_project
from tracecoach.eprj3 import (
    load_project as pkg_load_project,
    parse_epcb2_text as pkg_parse_epcb2_text,
)
from tracecoach.model import BoardModel, ComponentInfo, Pad, PinInfo, Track, to_plain


def rec(rtype, rid, obj=None, ticket=1, extra=None):
    """构造一行 EasyEDA V3 日志记录（末尾带 |，obj=None 生成墓碑 |||）。"""
    outer = {"type": rtype, "ticket": ticket}
    if rtype != "DOCHEAD":
        outer["id"] = rid
    if extra:
        outer.update(extra)
    body = "" if obj is None else json.dumps(obj, ensure_ascii=False)
    return json.dumps(outer, ensure_ascii=False) + "||" + body + "|"


def dochead(doc_type, uuid, client="cli001", ticket=1):
    return rec(
        "DOCHEAD",
        None,
        {"docType": doc_type, "client": client, "uuid": uuid, "updateTime": 1, "version": "1"},
        ticket=ticket,
    )


def comp_lines(cid, refdes, x, y, rot=0, mirror=False, part_id="P.1", sym_uuid="sym1", extra_attrs=None, ticket_base=10):
    """生成一个 COMPONENT 及其常用 ATTR 记录。"""
    lines = [rec("COMPONENT", cid, {
        "partId": part_id, "x": x, "y": y, "rotation": rot, "isMirror": mirror,
    }, ticket=ticket_base)]
    attrs = {}
    if refdes is not None:
        attrs["Designator"] = refdes
    if sym_uuid:
        attrs["Symbol"] = sym_uuid
    if extra_attrs:
        attrs.update(extra_attrs)
    for i, (k, v) in enumerate(attrs.items()):
        lines.append(rec("ATTR", f"{cid}-a{i}", {
            "parentId": cid, "key": k, "value": v,
        }, ticket=ticket_base + 1 + i))
    return lines


def wire_lines(wid, coords, net=None, ticket_base=100):
    """生成 WIRE + 折线 LINE（相邻坐标成段）+ 可选 NET ATTR。"""
    lines = [rec("WIRE", wid, {"zIndex": 1}, ticket=ticket_base)]
    t = ticket_base + 1
    for i in range(len(coords) - 1):
        (x1, y1), (x2, y2) = coords[i], coords[i + 1]
        lines.append(rec("LINE", f"{wid}-l{i}", {
            "startX": x1, "startY": y1, "endX": x2, "endY": y2, "lineGroup": wid,
        }, ticket=t))
        t += 1
    if net is not None:
        lines.append(rec("ATTR", f"{wid}-net", {
            "parentId": wid, "key": "NET", "value": net,
        }, ticket=t))
    return lines


def make_simple_symbol(sym_uuid, title, pins, part_id="P.1"):
    """构造一个内嵌 SYMBOL 日志行列表；pins = [(id, x, y, num, name, rot)]。"""
    lines = [
        dochead("SYMBOL", sym_uuid),
        rec("META", "META", {"title": title, "docType": 2}, ticket=1),
        rec("PART", part_id, {"BBOX": [-20, -20, 20, 20]}, ticket=2),
    ]
    t = 10
    for pid, x, y, num, name, prot in pins:
        lines.append(rec("PIN", pid, {
            "partId": part_id, "x": x, "y": y, "length": 10, "rotation": prot,
        }, ticket=t))
        lines.append(rec("ATTR", f"{pid}-pn", {
            "parentId": pid, "key": "Pin Name", "value": name,
        }, ticket=t + 1))
        lines.append(rec("ATTR", f"{pid}-num", {
            "parentId": pid, "key": "Pin Number", "value": num,
        }, ticket=t + 2))
        t += 10
    return lines


class TestLogReplay(unittest.TestCase):
    def test_ticket_new_overrides_old_and_tombstone(self):
        text = "\n".join([
            dochead("SCH_PAGE", "page1", client="c1"),
            rec("ATTR", "a1", {"key": "NET", "value": "V1"}, ticket=5),
            rec("ATTR", "a1", {"key": "NET", "value": "V2"}, ticket=9),
            rec("ATTR", "a1", {"key": "NET", "value": "OLD"}, ticket=7),  # 旧 ticket 不覆盖
            rec("ATTR", "a2", {"key": "NET", "value": "X"}, ticket=3),
            rec("ATTR", "a2", None, ticket=8),  # 墓碑 |||
            rec("ATTR", "a3", {"key": "NET", "value": "Y"}, ticket=4),
            '{"type":"ATTR","ticket":10,"id":"a3"}||""|',  # 显式空串墓碑
            rec("ATTR", "a4", {"key": "NET", "value": "Z"}, ticket=2),
            rec("ATTR", "a4", None, ticket=6),  # 更高 ticket 墓碑覆盖旧活记录
        ]) + "\n"
        docs = replay_documents(text)
        self.assertEqual(len(docs), 1)
        d = docs[0]
        self.assertEqual(d.doc_type, "SCH_PAGE")
        self.assertEqual(d.uuid, "page1")
        self.assertEqual(d.client, "c1")
        # 墓碑保留在 records 里，inner 为 None
        self.assertIn(("ATTR", "a2"), d.records)
        self.assertIsNone(d.records[("ATTR", "a2")][1])
        self.assertIsNone(d.records[("ATTR", "a3")][1])
        alive = alive_items(d)
        ids = [oid for (_, oid, _) in alive]
        self.assertEqual(ids, ["a1"])
        self.assertEqual(alive[0][2]["value"], "V2")

    def test_tombstone_then_recreate_and_client_tiebreak(self):
        # 同一文档跨两个 DOCHEAD（同 uuid，不同 client），ticket 相同 -> client 小者胜
        t1 = "\n".join([
            dochead("SCH_PAGE", "p1", client="client_b"),
            rec("ATTR", "x1", {"key": "NET", "value": "FROM_B"}, ticket=10),
        ])
        t2 = "\n".join([
            dochead("SCH_PAGE", "p1", client="client_a"),
            rec("ATTR", "x1", {"key": "NET", "value": "FROM_A"}, ticket=10),
        ])
        # 通过 parse_esch2_text 合并同 uuid 的 SCH_PAGE（或直接验证 merge_doc_blocks）
        from tracecoach.eprj3.logdoc import merge_doc_blocks
        blocks = replay_documents(t1 + "\n" + t2)
        merged = merge_doc_blocks(blocks)
        alive = alive_items(merged)
        self.assertEqual(len(alive), 1)
        self.assertEqual(alive[0][2]["value"], "FROM_A")
        # 反转顺序结果一致（最终一致性，与文件顺序无关）
        blocks_rev = replay_documents(t2 + "\n" + t1)
        merged_rev = merge_doc_blocks(blocks_rev)
        self.assertEqual(alive_items(merged_rev)[0][2]["value"], "FROM_A")

        # 墓碑后更高 ticket 复活
        t3 = "\n".join([
            dochead("PCB", "pcb1"),
            rec("LINE", "l1", {"width": 6}, ticket=5),
            rec("LINE", "l1", None, ticket=6),
            rec("LINE", "l1", {"width": 12}, ticket=7),
        ])
        d3 = replay_documents(t3)[0]
        self.assertEqual(len(alive_items(d3)), 1)
        self.assertEqual(alive_items(d3)[0][2]["value"] if "value" in alive_items(d3)[0][2] else alive_items(d3)[0][2]["width"], 12)

    def test_read_documents_from_utf8_file(self):
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "a.esch2")
            content = "\n".join([
                dochead("SCH_PAGE", "pg"),
                rec("META", "META", {"title": "中文页"}, ticket=1),
            ]) + "\n"
            with open(p, "w", encoding="utf-8") as f:
                f.write(content)
            docs = read_documents(p)
            self.assertEqual(len(docs), 1)
            alive = alive_items(docs[0])
            self.assertEqual(alive[0][2]["title"], "中文页")


class TestSymbolsAndSchematic(unittest.TestCase):
    def test_parse_symbols_and_device_metas(self):
        lines = make_simple_symbol("sym_r", "R0603", [
            ("e1", -30, 0, "1", "A", 0),
            ("e2", 30, 0, "2", "B", 180),
        ], part_id="R0603.1")
        # 再加一个 dotX/dotY 形式的引脚记录
        lines += [
            rec("PIN", "e3", {"partId": "R0603.1", "dotX": 0, "dotY": 50, "length": 8, "rotation": 90}, ticket=99),
        ]
        lines += [
            dochead("DEVICE", "dev_r"),
            rec("META", "META", {"title": "R0603", "attributes": {"Supplier Part": "C25804", "Footprint": "fp1"}}, ticket=1),
        ]
        docs = replay_documents("\n".join(lines))
        syms = parse_symbols(docs)
        self.assertIn("sym_r", syms)
        s = syms["sym_r"]
        self.assertEqual(s["title"], "R0603")
        self.assertEqual(s["part_ids"], ["R0603.1"])
        self.assertEqual(len(s["pins"]), 3)
        p1 = [p for p in s["pins"] if p["id"] == "e1"][0]
        self.assertEqual(p1["num"], "1")
        self.assertEqual(p1["name"], "A")
        self.assertEqual((p1["x"], p1["y"]), (-30.0, 0.0))
        p3 = [p for p in s["pins"] if p["id"] == "e3"][0]
        self.assertEqual((p3["x"], p3["y"]), (0.0, 50.0))

        devs = parse_device_metas(docs)
        self.assertEqual(devs["dev_r"]["Supplier Part"], "C25804")
        self.assertEqual(devs["dev_r"]["_title"], "R0603")

    def test_transform_point_rotation_and_mirror(self):
        x, y = transform_point(10, 5, 100, 200, 90, False)
        self.assertAlmostEqual(x, 95.0, places=4)
        self.assertAlmostEqual(y, 210.0, places=4)
        x2, y2 = transform_point(10, 5, 100, 200, 90, True)
        self.assertAlmostEqual(x2, 95.0, places=4)
        self.assertAlmostEqual(y2, 190.0, places=4)
        x3, y3 = transform_point(10, 5, 0, 0, 180, True)
        self.assertAlmostEqual(x3, 10.0, places=4)
        self.assertAlmostEqual(y3, -5.0, places=4)

    def test_component_pin_transform_and_partid_filter(self):
        # 双 PART 符号：C.1 有 2 脚，C.2 有 2 脚；元件只引 partId='C.2' 应只取 C.2 的脚
        sym_lines = [
            dochead("SYMBOL", "sym2"),
            rec("META", "META", {"title": "DualPart"}, ticket=1),
            rec("PART", "C.1", {}, ticket=1),
            rec("PART", "C.2", {}, ticket=2),
            rec("PIN", "p1", {"partId": "C.1", "x": 10, "y": 0, "length": 10, "rotation": 0}, ticket=3),
            rec("ATTR", "pn1", {"parentId": "p1", "key": "Pin Number", "value": "1"}, ticket=4),
            rec("PIN", "p2", {"partId": "C.2", "x": 0, "y": 20, "length": 10, "rotation": 0}, ticket=5),
            rec("ATTR", "pn2", {"parentId": "p2", "key": "Pin Number", "value": "2"}, ticket=6),
        ]
        page = [
            dochead("SCH_PAGE", "pg1"),
            # C.2 的局部引脚 (0, 20)，rot=90, mirror=True：px=0, ax=cx+0, ay=cy+0 => (100, 200)
            # 用 mirror 旋转不同点验证：引脚 (0, 20), mirror=True -> px=-0=0 不变；改用 x=20 的非零项
        ]
        # 重新放 p2 到 (20, 10)：mirror=True -> px=-20；rot=90 -> ax=cx+0-10=cx-10, ay=cy-20
        sym_lines_rot = [
            dochead("SYMBOL", "sym2"),
            rec("META", "META", {"title": "DualPart"}, ticket=1),
            rec("PART", "C.1", {}, ticket=1),
            rec("PART", "C.2", {}, ticket=2),
            rec("PIN", "p1", {"partId": "C.1", "x": 99, "y": 99, "length": 10}, ticket=3),
            rec("ATTR", "pn1", {"parentId": "p1", "key": "Pin Number", "value": "1"}, ticket=4),
            rec("PIN", "p2", {"partId": "C.2", "x": 20, "y": 10, "length": 10}, ticket=5),
            rec("ATTR", "pn2", {"parentId": "p2", "key": "Pin Number", "value": "2"}, ticket=6),
        ]
        page = [dochead("SCH_PAGE", "pg1")] + comp_lines(
            "c1", "U1", 100, 200, rot=90, mirror=True, part_id="C.2", sym_uuid="sym2",
            extra_attrs={"Value": "5.1kΩ", "Supplier Part": "C25905", "Supplier Footprint": "0603"},
        )
        res = parse_esch2_text("\n".join(sym_lines_rot + page))
        self.assertEqual(len(res["components"]), 1)
        c = res["components"][0]
        self.assertEqual(c.refdes, "U1")
        self.assertEqual(c.value, "5.1kΩ")
        self.assertEqual(c.lcsc, "C25905")
        self.assertEqual(c.footprint_name, "0603")
        # partId 过滤只应有编号 2 的引脚
        self.assertEqual(len(c.pins), 1)
        self.assertEqual(c.pins[0].pin_number, "2")
        # px=-20, py=10, rot=90: ax = 100 + (-20)*0 - 10*1 = 90, ay = 200 + (-20)*1 + 10*0 = 180
        self.assertAlmostEqual(c.pins[0].sch_x, 90.0, places=4)
        self.assertAlmostEqual(c.pins[0].sch_y, 180.0, places=4)

    def test_wire_attr_net_union_and_tjunction(self):
        # R1 引脚在 (0, 10)，R2 引脚在 (100, 10)
        sym = make_simple_symbol("symR", "R", [("e1", 0, 0, "1", "1", 0), ("e2", 0, 10, "2", "2", 0)], part_id="R.1")
        lines = list(sym) + [dochead("SCH_PAGE", "pg_wire")]
        lines += comp_lines("r1", "R1", 0, 0, sym_uuid="symR", part_id="R.1")
        # R2 放在 (100,0)，引脚 2 在 (100,10)
        lines += comp_lines("r2", "R2", 100, 0, sym_uuid="symR", part_id="R.1", ticket_base=200)
        # 导线 w1: (0,10)->(50,10) 未直接碰到 (100,10)，但带 NET=SIG_A
        lines += wire_lines("w1", [(0, 10), (50, 10)], net="SIG_A")
        # 导线 w2: (50,10)->(100,10) 与 w1 共端点相连，但 NET 写成另一个名（同名组以非空名合并；这里验证共端点并查）
        # 另起 w3 放在远处 (0,10)->(100,10) 中间 T 接：用竖线 (25,10)->(25,30) 接到 w1 内部
        lines += wire_lines("w3", [(25, 30), (25, 10)], net=None)  # T 接落在 w1 线段内部
        # w4 不与 w1 几何接触，但同名 SIG_A -> 同名网络合并；w4 上接 R3.2 (300,10)
        lines += wire_lines("w4", [(300, 10), (350, 10)], net="SIG_A")
        lines += comp_lines("r3", "R3", 300, 0, sym_uuid="symR", part_id="R.1", ticket_base=300)

        # R1.2 在 (0,10)、R2.2 在 (100,10)：R2.2 不在 w1 端点上！
        # 加一段 (50,10)->(100,10) 把 R2.2 接进 w1 几何连通
        lines += wire_lines("w2", [(50, 10), (100, 10)], net="")

        res = parse_esch2_text("\n".join(lines))
        self.assertEqual(res["pin_to_net"]["R1.2"], "SIG_A")
        self.assertEqual(res["pin_to_net"]["R2.2"], "SIG_A")
        self.assertEqual(res["pin_to_net"]["R3.2"], "SIG_A")
        self.assertIn("SIG_A", res["nets"])
        self.assertEqual(res["nets"]["SIG_A"], ["R1.2", "R2.2", "R3.2"])
        # 未连接的另一只脚独立成 N$ 自动网
        self.assertTrue(res["pin_to_net"]["R1.1"].startswith("N$"))
        self.assertNotEqual(res["pin_to_net"]["R1.1"], res["pin_to_net"]["R2.1"])

    def test_global_net_name_merge_and_power_flags(self):
        sym_ic = make_simple_symbol("symU", "MCU", [("e1", 0, 0, "1", "VDD", 0), ("e2", 10, 0, "2", "GND", 180)], part_id="U.1")
        sym_pwr = make_simple_symbol("symP", "Power-5V", [("ep", 0, 0, "1", "Pin1", 0)], part_id="PP.1")
        lines = list(sym_ic) + list(sym_pwr) + [dochead("SCH_PAGE", "pg_pwr")]
        lines += comp_lines("u1", "U1", 100, 100, sym_uuid="symU", part_id="U.1")
        # 电源符号标题是 Power-5V，但 Global Net Name 为 3V3
        lines += comp_lines("pf1", None, 100, 100, sym_uuid="symP", part_id="PP.1",
                            extra_attrs={"Global Net Name": "3V3", "Name": "3V3"}, ticket_base=300)
        # 远处的第二个 3V3 旗标通过导线连到 U1.2？U1.2 是 GND 名，先只测同名旗标互连：
        lines += comp_lines("pf2", None, 500, 500, sym_uuid="symP", part_id="PP.1",
                            extra_attrs={"Global Net Name": "3V3", "Name": "5V"}, ticket_base=400)
        # 给 pf2 放一根不连任何东西的短线（没有器件脚连到它的网络上 -> nets 不收录纯电源旗标组）
        # 再让 U1.2 通过导线连到 pf2（远处导线连到 pf2 坐标）
        # 注意 U1.2 在 (110,100)：接一根线 (110,100)->(110,500)->(500,500)
        lines += wire_lines("wg", [(110, 100), (110, 500), (500, 500)], net="")
        # 图框 Drawing-Symbol_A4（无 Designator、无 Global Net Name）不应进 components
        lines += comp_lines("frame", None, 0, 0, sym_uuid="symF", part_id="pid8a0e77bacb214e",
                            extra_attrs={"Name": ""}, ticket_base=500)

        res = parse_esch2_text("\n".join(lines))
        refs = [c.refdes for c in res["components"]]
        self.assertEqual(refs, ["U1"])
        # U1.1 与 pf1 同坐标直接相连 -> 3V3；U1.2 经导线连到 pf2(500,500) -> Global Net Name 也是 3V3，全部并入 3V3
        self.assertEqual(res["pin_to_net"]["U1.1"], "3V3")
        self.assertEqual(res["pin_to_net"]["U1.2"], "3V3")
        self.assertEqual(res["nets"]["3V3"], ["U1.1", "U1.2"])
        self.assertEqual(len(res["power_flags"]), 2)
        self.assertTrue(all(pf["net"] == "3V3" for pf in res["power_flags"]))
        self.assertEqual(len(res["flag_points"]), 2)

    def test_nc_independent_nets_and_no_connect_flag(self):
        sym = make_simple_symbol("symU4", "U4P", [
            ("p1", 0, 0, "1", "A", 0),
            ("p2", 0, 20, "2", "B", 0),
            ("p3", 0, 40, "3", "C", 0),
        ], part_id="U.1")
        sym_r = make_simple_symbol("symR1p", "R", [("rp1", 0, 0, "1", "1", 0)], part_id="R.1")
        lines = list(sym) + list(sym_r) + [dochead("SCH_PAGE", "pg_nc")]
        lines += comp_lines("u1", "U1", 100, 100, sym_uuid="symU4", part_id="U.1")
        # U1.1 在 (100,100) 完全悬空 -> N$ 网
        # U1.2 在 (100,120) 标记 NO_CONNECT（即使有导线穿过也不并入导线网）
        lines.append(rec("ATTR", "ncattr", {
            "parentId": "u1-p2", "key": "NO_CONNECT", "value": "yes", "x": 100, "y": 120,
        }, ticket=999))
        lines += wire_lines("wn", [(100, 120), (150, 120)], net="SOME_SIG")
        # 放一只 R1 使其 1 脚落在 (150,120) 连接到 SOME_SIG，验证该网仍在 nets 里且不含 NC 的 U1.2
        lines += comp_lines("r1", "R1", 150, 120, sym_uuid="symR1p", part_id="R.1", ticket_base=800)
        # 一根没有任何器件脚连上去的孤立命名导线，不应出现在 nets（nets 只收 ≥1 器件引脚的组）
        lines += wire_lines("wiso", [(900, 900), (950, 900)], net="FLOAT_ONLY")

        res = parse_esch2_text("\n".join(lines))
        n1 = res["pin_to_net"]["U1.1"]
        n2 = res["pin_to_net"]["U1.2"]
        self.assertTrue(n1.startswith("N$"))
        self.assertTrue(n2.startswith("N$"))
        self.assertNotEqual(n1, n2)
        self.assertNotEqual(n2, "SOME_SIG")
        self.assertIn("SOME_SIG", res["nets"])
        self.assertNotIn("FLOAT_ONLY", res["nets"])
        for k, v in res["nets"].items():
            self.assertGreaterEqual(len(v), 1)

    def test_orphan_line_excluded_and_name_fallback_power_port(self):
        # 真实客户端保存中删除 WIRE 后可能残留 lineGroup 指向不存在 WIRE 的孤儿 LINE：
        # 孤儿 LINE 不得把不相干的网络短接到一起。
        sym = make_simple_symbol("symU9", "MCU9", [
            ("p1", 0, 0, "1", "A", 0),
            ("p2", 40, 0, "2", "B", 0),
        ], part_id="U.1")
        sym_gnd = [
            dochead("SYMBOL", "sym_gnd_only"),
            rec("META", "META", {"title": "GND", "docType": 18, "tags": ["特殊器件", "网络标识"]}, ticket=1),
            rec("PART", "1", {"title": "1"}, ticket=2),
            rec("PIN", "gp", {"partId": "1", "x": 0, "y": 0, "length": 10, "rotation": 0}, ticket=3),
        ]
        sym_port = [
            dochead("SYMBOL", "sym_port_bi"),
            rec("META", "META", {"title": "PORT_BI", "docType": 19, "tags": ["特殊器件", "网络标识"]}, ticket=1),
            rec("PART", "1", {}, ticket=2),
            rec("PIN", "pp", {"partId": "1", "x": 0, "y": 0, "length": 5, "rotation": 0}, ticket=3),
        ]
        page = [dochead("SCH_PAGE", "pg_orphan")]
        # U1 放在 (100, 100)：U1.1 在 (100,100)，U1.2 在 (140,100)
        page += comp_lines("u1", "U1", 100, 100, sym_uuid="symU9", part_id="U.1")
        # 孤儿 LINE：WIRE wid='ghost_wire' 已被墓碑（物理消失），lineGroup='ghost_wire' 的 LINE 仍活着
        # 若错误纳入，会把 (100,100) 与 (500,500) 连起来
        page += [rec("LINE", "orphan_l1", {
            "startX": 100, "startY": 100, "endX": 500, "endY": 500, "lineGroup": "ghost_wire",
        }, ticket=300)]
        page += [rec("WIRE", "ghost_wire", None, ticket=299)]
        # U1.2 (140,100) 通过正常导线 (140,100)->(200,100) 接 Name='BUS_A' 的端口（无 Global Net Name）
        page += wire_lines("w_ok", [(140, 100), (200, 100)], ticket_base=400)
        page += comp_lines("port1", None, 200, 100, sym_uuid="sym_port_bi", part_id="1",
                           extra_attrs={"Name": "BUS_A"}, ticket_base=500)
        # 远处再放一个 Name='BUS_A' 的端口 -> 同名合并
        page += comp_lines("port2", None, 600, 600, sym_uuid="sym_port_bi", part_id="1",
                           extra_attrs={"Name": "BUS_A"}, ticket_base=600)
        # 再放一个 Name='GND' 的电源符号（无 Global Net Name），放在 (700,700) 不与 port2 重叠
        page += comp_lines("gnd1", None, 700, 700, sym_uuid="sym_gnd_only", part_id="1",
                           extra_attrs={"Name": "GND"}, ticket_base=700)

        text = "\n".join(list(sym) + sym_gnd + sym_port + page)
        res = parse_esch2_text(text)
        # 孤儿线没有把 U1.1 与远处点连接；U1.1 独自成 N$ 网，不等于 BUS_A
        self.assertNotEqual(res["pin_to_net"]["U1.1"], "BUS_A")
        self.assertTrue(res["pin_to_net"]["U1.1"].startswith("N$"))
        # U1.2 经正常导线连接 Name 回退命名的端口 BUS_A
        self.assertEqual(res["pin_to_net"]["U1.2"], "BUS_A")
        self.assertEqual(res["nets"]["BUS_A"], ["U1.2"])
        self.assertEqual(len(res["power_flags"]), 3)
        self.assertIn("GND", {pf["net"] for pf in res["power_flags"]})

    def test_global_net_name_priority_over_name(self):
        sym_pwr = [
            dochead("SYMBOL", "sym_p1"),
            rec("META", "META", {"title": "Power-5V", "docType": 18}, ticket=1),
            rec("PART", "PP.1", {}, ticket=2),
            rec("PIN", "ep", {"partId": "PP.1", "x": 0, "y": 0, "length": 10}, ticket=3),
        ]
        page = [dochead("SCH_PAGE", "pg_p1")]
        # Global Net Name='3V3' 而 Name='5V' 时以 Global Net Name 为准
        page += comp_lines("pf", None, 50, 60, sym_uuid="sym_p1", part_id="PP.1",
                           extra_attrs={"Global Net Name": "3V3", "Name": "5V"})
        res = parse_esch2_text("\n".join(sym_pwr + page))
        self.assertEqual(len(res["power_flags"]), 1)
        self.assertEqual(res["power_flags"][0]["net"], "3V3")
        self.assertEqual(res["power_flags"][0]["x"], 50.0)
        self.assertEqual(res["power_flags"][0]["y"], 60.0)

    def test_1500_segments_performance(self):
        # 构造 1500 条线段的大板（20 条长干线 + 1460 支线），验证空间网格连通 <1s
        sym = make_simple_symbol("symPerf", "Perf", [("p1", 0, 0, "1", "P1", 0)], part_id="X.1")
        lines = list(sym) + [dochead("SCH_PAGE", "perf_pg")]
        seg_count = 0
        t = 1000
        # 20 条横向干线，每条 10 段 -> 200 段
        for row in range(20):
            y = row * 100
            coords = [(col * 100, y) for col in range(11)]
            lines += wire_lines(f"bus{row}", coords, net=f"BUS{row}", ticket_base=t)
            t += 100
            seg_count += 10
        # 150 条纵向支线 × 多段，共 1500 段；再放 200 个元件把引脚放在交点上
        extra_needed = 1500 - seg_count
        idx = 0
        while extra_needed > 0:
            x = (idx % 10) * 100 + 50
            y0 = (idx // 10) * 30
            lines += wire_lines(f"stub{idx}", [(x, y0), (x, y0 + 15), (x, y0 + 30)], ticket_base=t)
            t += 50
            extra_needed -= 2
            idx += 1
        for k in range(200):
            row = k % 20
            col = k // 20
            # 引脚偏移到 (col*100, row*100) 交点：元件放在 (col*100 - 0, row*100) 引脚就在 (col*100, row*100)
            lines += comp_lines(f"c{k}", f"U{k+1}", col * 100, row * 100, sym_uuid="symPerf", part_id="X.1", ticket_base=t)
            t += 100

        text = "\n".join(lines)
        t0 = time.perf_counter()
        res = parse_esch2_text(text)
        elapsed = time.perf_counter() - t0
        self.assertLess(elapsed, 1.0, f"1500 线段原理图解析+连通耗时 {elapsed:.3f}s 超出 1s")
        # 同一 bus 行上的 10 个引脚应连通
        self.assertEqual(res["pin_to_net"]["U1.1"], "BUS0")
        self.assertEqual(res["pin_to_net"]["U10.1"], "BUS0")


def make_epcb2_text(pad_angle_test=True):
    """构造最小可用的 .epcb2 文本（含 FOOTPRINT PAD、PCB COMPONENT/PAD_NET/LINE/VIA/POLY/REGION）。"""
    fp_uuid = "fp_0402_uuid"
    lines = [
        dochead("FOOTPRINT", fp_uuid),
        rec("META", "META", {"title": "R0402"}, ticket=1),
        rec("PAD", "e1", {
            "num": "1", "centerX": -20, "centerY": 0, "layerId": 1,
            "defaultPad": {"width": 24, "height": 28, "padType": "RECT"},
            "hole": None,
        }, ticket=2),
        rec("PAD", "e2", {
            "num": "2", "centerX": 20, "centerY": 0, "layerId": 1,
            "defaultPad": {"width": 24, "height": 28, "padType": "RECT"},
            "hole": {"width": 12, "height": 12},
        }, ticket=3),
    ]
    lines += [
        dochead("PCB", "pcb_main_uuid"),
        rec("META", "META", {"title": "PCB_Test"}, ticket=1),
        rec("LAYER", '["LAYER",1]', {"layerId": 1, "layerType": "TOP", "use": True}, ticket=2),
        rec("LAYER", '["LAYER",2]', {"layerId": 2, "layerType": "BOTTOM", "use": True}, ticket=3),
        # R1: 顶层 (1000, -1000)，angle=90（逆时针），局部 (-20,0)->(0,-20) 故 pad1=(1000,-1020), pad2=(1000,-980)
        rec("COMPONENT", "c_r1", {"x": 1000, "y": -1000, "angle": 90, "layerId": 1}, ticket=10),
        rec("ATTR", "a_r1d", {"parentId": "c_r1", "key": "Designator", "value": "R1"}, ticket=11),
        rec("ATTR", "a_r1f", {"parentId": "c_r1", "key": "Footprint", "value": fp_uuid}, ticket=12),
        # C1: 底层 layerId=2 (2000, -500), angle=0，局部 (-20,0) 不变 y -> (1980,-500)
        rec("COMPONENT", "c_c1", {"x": 2000, "y": -500, "angle": 0, "layerId": 2}, ticket=20),
        rec("ATTR", "a_c1d", {"parentId": "c_c1", "key": "Designator", "value": "C1"}, ticket=21),
        rec("ATTR", "a_c1f", {"parentId": "c_c1", "key": "Footprint", "value": fp_uuid}, ticket=22),
        # PAD_NET: arr = ["PAD_NET", compId, padNum, padPrimId]
        rec("PAD_NET", json.dumps(["PAD_NET", "c_r1", "1", "e1"]), {"padNet": "3V3"}, ticket=30),
        rec("PAD_NET", json.dumps(["PAD_NET", "c_r1", "2", "e2"]), {"padNet": "GND"}, ticket=31),
        rec("PAD_NET", json.dumps(["PAD_NET", "c_c1", "1", "e1"]), {"padNet": "3V3"}, ticket=32),
        rec("PAD_NET", json.dumps(["PAD_NET", "c_c1", "2", "e2"]), {"padNet": "GND"}, ticket=33),
        # 走线 3V3 从 (1000,-1020) 到 (1500,-1020)，width=10
        rec("LINE", "trk1", {"netName": "3V3", "layerId": 1, "startX": 1000, "startY": -1020, "endX": 1500, "endY": -1020, "width": 10}, ticket=40),
        # 过孔
        rec("VIA", "via1", {"netName": "3V3", "centerX": 1500, "centerY": -1020, "viaDiameter": 24, "holeDiameter": 12}, ticket=41),
        # 板框 R：x=0,y=0,w=3000,h=2000 -> y 向 -Y 延伸到 -2000
        rec("POLY", "poly1", {"layerId": 11, "polyType": "NORMAL", "path": ["R", 0, 0, 3000, 2000, 0, 0]}, ticket=50),
        # 禁走区 REGION TRACK (CIRCLE 包络 bbox)
        rec("REGION", "reg1", {"layerId": 1, "prohibitType": ["TRACK"], "name": "PROHIBIT", "path": [["CIRCLE", 800, -800, 50]]}, ticket=51),
        # 非 TRACK 的 REGION 不应进入 keepouts
        rec("REGION", "reg2", {"layerId": 1, "prohibitType": ["COPPER"]}, ticket=52),
    ]
    return "\n".join(lines)


class TestPcbSource(unittest.TestCase):
    def test_parse_epcb2_pads_tracks_outline(self):
        b = parse_epcb2_text(make_epcb2_text())
        self.assertEqual(b.name, "PCB_Test")
        self.assertEqual(b.uuid, "pcb_main_uuid")
        self.assertEqual(len(b.components), 2)
        self.assertEqual(len(b.pads), 4)
        self.assertEqual(len(b.tracks), 1)
        self.assertEqual(len(b.vias), 1)
        self.assertEqual(len(b.keepouts), 1)
        self.assertIn(1, b.layers)
        self.assertIn(2, b.layers)

        by_label = {(p.refdes, p.number): p for p in b.pads}
        r1p1 = by_label[("R1", "1")]
        self.assertEqual(r1p1.net, "3V3")
        self.assertTrue(r1p1.primitive_id.startswith("c_r1:1:"))
        self.assertEqual(len({p.primitive_id for p in b.pads}), len(b.pads), "板级焊盘 primitive_id 必须唯一")
        self.assertEqual(r1p1.component_id, "c_r1")
        # angle=90 CCW: (-20,0) -> (0,-20)
        self.assertAlmostEqual(r1p1.x, 1000.0, places=3)
        self.assertAlmostEqual(r1p1.y, -1020.0, places=3)
        self.assertEqual(r1p1.width, 24.0)
        self.assertEqual(r1p1.height, 28.0)

        c1p1 = by_label[("C1", "1")]
        # 底层 angle=0：ly 取反 (0) 不影响，x=-20 -> (1980, -500)
        self.assertAlmostEqual(c1p1.x, 1980.0, places=3)
        self.assertAlmostEqual(c1p1.y, -500.0, places=3)
        self.assertEqual(c1p1.layer, 2)  # layerId==1 的贴片焊盘随底层元件翻到底层

        c1p2 = by_label[("C1", "2")]
        self.assertAlmostEqual(c1p2.y, -500.0, places=3)  # local y=0
        self.assertAlmostEqual(c1p2.x, 2020.0, places=3)
        self.assertEqual(c1p2.hole_diameter, 12.0)

        tr = b.tracks[0]
        self.assertEqual(tr.net, "3V3")
        self.assertEqual((tr.x1, tr.y1, tr.x2, tr.y2, tr.width), (1000.0, -1020.0, 1500.0, -1020.0, 10.0))
        v = b.vias[0]
        self.assertEqual((v.x, v.y, v.diameter, v.hole_diameter), (1500.0, -1020.0, 24.0, 12.0))

        # 板框 'R' 向 -Y 延伸：(0,0)-(3000,-2000)
        self.assertEqual(len(b.outline), 4)
        self.assertAlmostEqual(min(y for _, y in b.outline), -2000.0, places=3)
        x1, y1, x2, y2 = b.bbox
        self.assertGreater(x2 - x1, 0)
        self.assertGreater(y2 - y1, 0)
        self.assertAlmostEqual(x1, 0.0, places=3)
        self.assertAlmostEqual(x2, 3000.0, places=3)
        self.assertAlmostEqual(y1, -2000.0, places=3)

        kz = b.keepouts[0]
        self.assertEqual(kz.layer, 1)
        self.assertAlmostEqual(kz.box[0], 750.0, places=3)
        self.assertAlmostEqual(kz.box[2], 850.0, places=3)

    def test_bottom_component_mirror_transform(self):
        # 底层 angle=90 且非零 ly：local (0, 10) -> ly=-10 -> rot90: (10, 0) 偏移
        lines = [
            dochead("FOOTPRINT", "fpb"),
            rec("PAD", "p1", {"num": "1", "centerX": 0, "centerY": 10, "layerId": 1, "defaultPad": {"width": 20, "height": 20}}, ticket=2),
            dochead("PCB", "pcb_b"),
            rec("COMPONENT", "cb", {"x": 100, "y": 200, "angle": 90, "layerId": 2}, ticket=3),
            rec("ATTR", "ab", {"parentId": "cb", "key": "Designator", "value": "U9"}, ticket=4),
            rec("ATTR", "abf", {"parentId": "cb", "key": "Footprint", "value": "fpb"}, ticket=5),
        ]
        b = parse_epcb2_text("\n".join(lines))
        self.assertEqual(len(b.pads), 1)
        p = b.pads[0]
        self.assertAlmostEqual(p.x, 110.0, places=3)
        self.assertAlmostEqual(p.y, 200.0, places=3)

    def test_offline_ratslines_mst_and_routed_zero(self):
        board = BoardModel(name="T")
        # 3 个同网焊盘在一条直线上 0 / 100 / 220：MST 应选 (0-100) 和 (100-220) 两条边（总长度 220，而非 100+120+220）
        board.pads = [
            Pad(primitive_id="padA", refdes="U1", number="1", net="SIG", x=0, y=0, width=20, height=20),
            Pad(primitive_id="padB", refdes="U1", number="2", net="SIG", x=100, y=0, width=20, height=20),
            Pad(primitive_id="padC", refdes="C1", number="1", net="SIG", x=220, y=0, width=20, height=20),
        ]
        links = compute_offline_ratslines(board)
        self.assertEqual(len(links), 2)
        for l in links:
            self.assertEqual(l.net, "SIG")
            self.assertTrue(l.start_label)
            self.assertIn(".", l.start_label)
            self.assertIn(".", l.end_label)
            self.assertAlmostEqual(l.length, math.hypot(l.end[0] - l.start[0], l.end[1] - l.start[1]), places=6)
            self.assertTrue(l.start_id)
            self.assertTrue(l.end_id)
        total_len = sum(l.length for l in links)
        self.assertAlmostEqual(total_len, 220.0, places=6)

        # 只把 A 和 B 用线连起来 -> 还剩 1 条飞线（连接 C）
        board.tracks = [
            Track(primitive_id="t1", net="SIG", x1=0, y1=0, x2=100, y2=0, width=10),
        ]
        links2 = compute_offline_ratslines(board)
        self.assertEqual(len(links2), 1)

        # 全部布通 -> 0 条飞线
        board.tracks.append(Track(primitive_id="t2", net="SIG", x1=100, y1=0, x2=220, y2=0, width=10))
        links3 = compute_offline_ratslines(board)
        self.assertEqual(links3, [])

    def test_path_bbox_helpers(self):
        self.assertEqual(path_bbox(["R", 10, 20, 30, 40, 0, 0]), (10.0, -20.0, 40.0, 20.0))
        self.assertEqual(path_bbox([0, 0, "L", 50, 10, "L", 50, 60]), (0.0, 0.0, 50.0, 60.0))
        self.assertEqual(path_bbox([["CIRCLE", 100, -50, 20]]), (80.0, -70.0, 120.0, -30.0))


class TestTopology(unittest.TestCase):
    def test_parse_resistance_values(self):
        cases = {
            "5.1kΩ": 5100.0,
            "4.7K": 4700.0,
            "10k": 10000.0,
            "100R": 100.0,
            "1M": 1e6,
            "0Ω": 0.0,
            "1R5": 1.5,
            "4.7kΩ ±1%": 4700.0,
            "4k7": 4700.0,
            "2R2": 2.2,
            "220": 220.0,
        }
        for s, expected in cases.items():
            got = parse_resistance_ohm(s)
            self.assertIsNotNone(got, f"failed to parse {s!r}")
            self.assertAlmostEqual(got, expected, places=5, msg=f"{s} -> {got} != {expected}")
        for bad in ("", None, "NC", "100nF", "abc"):
            self.assertIsNone(parse_resistance_ohm(bad), f"expected None for {bad!r}")

    def test_parse_capacitance_values(self):
        cases = {
            "100nF": 100e-9,
            "22uF": 22e-6,
            "10µF": 10e-6,
            "10μF": 10e-6,
            "20pF": 20e-12,
            "4.7uF": 4.7e-6,
            "0.1uF ±10%": 0.1e-6,
        }
        for s, expected in cases.items():
            got = parse_capacitance_f(s)
            self.assertIsNotNone(got, f"failed to parse {s!r}")
            self.assertTrue(math.isclose(got, expected, rel_tol=1e-9), f"{s} -> {got} != {expected}")
        for bad in ("", None, "10k", "DNP"):
            self.assertIsNone(parse_capacitance_f(bad), f"expected None for {bad!r}")

    def test_decoupling_cap_distance_ordering(self):
        # U1 VDD 在 (0, 0)；C_far 在元件列表最前但 PCB 在 (2000,0)，C_near 列表在后但 PCB 在 (15,0)
        comps = [
            ComponentInfo(refdes="C_far", value="100nF", pins=[
                PinInfo(designator="C_far", pin_number="1", pin_name="1"),
                PinInfo(designator="C_far", pin_number="2", pin_name="2"),
            ]),
            ComponentInfo(refdes="U1", value="MCU", pins=[
                PinInfo(designator="U1", pin_number="8", pin_name="VDD"),
                PinInfo(designator="U1", pin_number="7", pin_name="GND"),
            ]),
            ComponentInfo(refdes="C_near", value="100nF", pins=[
                PinInfo(designator="C_near", pin_number="1", pin_name="1"),
                PinInfo(designator="C_near", pin_number="2", pin_name="2"),
            ]),
        ]
        pin_to_net = {
            "C_far.1": "3V3", "C_far.2": "GND",
            "U1.8": "3V3", "U1.7": "GND",
            "C_near.1": "3V3", "C_near.2": "GND",
        }
        nets = {"3V3": ["C_far.1", "C_near.1", "U1.8"], "GND": ["C_far.2", "C_near.2", "U1.7"]}
        board = BoardModel(pads=[
            Pad(primitive_id="p_u8", refdes="U1", number="8", net="3V3", x=0.0, y=0.0),
            Pad(primitive_id="p_cf1", refdes="C_far", number="1", net="3V3", x=2000.0, y=0.0),
            Pad(primitive_id="p_cn1", refdes="C_near", number="1", net="3V3", x=15.0, y=0.0),
        ])
        info = analyze_topology(comps, pin_to_net, nets, board)
        self.assertIn("3V3", info.decoupling_caps_by_net)
        self.assertEqual(set(info.decoupling_caps_by_net["3V3"]), {"C_far", "C_near"})
        u1_supply = info.ic_supply_pins.get("U1", [])
        self.assertTrue(u1_supply)
        vdd_entry = [e for e in u1_supply if e["pin_name"] == "VDD"][0]
        self.assertEqual(vdd_entry["net"], "3V3")
        self.assertEqual(vdd_entry["cap_refdes"][0], "C_near")
        # 不传 board 也能正常返回按名字排序的列表，不崩溃
        info2 = analyze_topology(comps, pin_to_net, nets, None)
        self.assertEqual(set(info2.ic_supply_pins["U1"][0]["cap_refdes"]), {"C_far", "C_near"})

    def test_pullup_5v_pulldown_cc_and_roles(self):
        def mk(ref, val, p1, p2):
            return ComponentInfo(refdes=ref, value=val, pins=[
                PinInfo(designator=ref, pin_number="1", pin_name=p1),
                PinInfo(designator=ref, pin_number="2", pin_name=p2),
            ])
        comps = [
            mk("R1", "4.7kΩ", "1", "2"),
            mk("R2", "10kΩ", "1", "2"),
            mk("R3", "5.1kΩ", "1", "2"),
            ComponentInfo(refdes="J1", pins=[
                PinInfo(designator="J1", pin_number="A5", pin_name="CC1"),
                PinInfo(designator="J1", pin_number="B5", pin_name="CC2"),
                PinInfo(designator="J1", pin_number="A12", pin_name="GND"),
            ]),
            ComponentInfo(refdes="X1", pins=[
                PinInfo(designator="X1", pin_number="1", pin_name="1"),
                PinInfo(designator="X1", pin_number="2", pin_name="2"),
            ]),
            ComponentInfo(refdes="Y2", pins=[]),
            ComponentInfo(refdes="LED1", value="RED LED", pins=[
                PinInfo(designator="LED1", pin_number="1", pin_name="K"),
                PinInfo(designator="LED1", pin_number="2", pin_name="A"),
            ]),
            ComponentInfo(refdes="J2", pins=[
                PinInfo(designator="J2", pin_number="1", pin_name="USB_DP"),
                PinInfo(designator="J2", pin_number="2", pin_name="USB_DM"),
            ]),
        ]
        pin_to_net = {
            "R1.1": "5V", "R1.2": "I2C_SDA",
            "R2.1": "BOOT0", "R2.2": "GND",
            "R3.1": "CC1_NET", "R3.2": "GND",
            "J1.A5": "CC1_NET", "J1.B5": "CC2_NET", "J1.A12": "GND",
            "X1.1": "XTAL_IN", "X1.2": "XTAL_OUT",
            "LED1.1": "LED_DRV", "LED1.2": "3V3",
            "J2.1": "USB_DP", "J2.2": "USB_DM",
        }
        nets = {}
        for rp, n in pin_to_net.items():
            nets.setdefault(n, []).append(rp)
        info = analyze_topology(comps, pin_to_net, nets)

        self.assertEqual(info.gnd_nets, ["GND"])
        self.assertEqual(info.power_rails["5V"], 5.0)
        self.assertEqual(info.power_rails["3V3"], 3.3)
        self.assertIn("I2C_SDA", info.pullups)
        self.assertEqual(info.pullups["I2C_SDA"]["resistor"], "R1")
        self.assertEqual(info.pullups["I2C_SDA"]["rail"], "5V")
        self.assertAlmostEqual(info.pullups["I2C_SDA"]["ohms"], 4700.0, places=4)
        self.assertIn("BOOT0", info.pulldowns)
        self.assertEqual(info.pulldowns["BOOT0"]["resistor"], "R2")
        self.assertAlmostEqual(info.pulldowns["BOOT0"]["ohms"], 10000.0, places=4)

        self.assertEqual(info.cc_pins.get("CC1_NET"), "CC1")
        self.assertEqual(info.cc_pins.get("CC2_NET"), "CC2")
        self.assertEqual(info.roles_by_net["CC1_NET"], "usb_cc")
        self.assertEqual(info.roles_by_net["I2C_SDA"], "i2c")
        self.assertEqual(info.roles_by_net["5V"], "power")
        self.assertEqual(info.roles_by_net["GND"], "gnd")
        self.assertEqual(info.roles_by_net["USB_DP"], "usb_diff")
        self.assertIn(["USB_DP", "USB_DM"], info.diff_pairs)
        self.assertIn("XTAL_IN", info.xtal_nets)
        self.assertEqual(info.roles_by_net["XTAL_IN"], "xtal")
        self.assertIn("LED_DRV", info.led_nets)
        self.assertEqual(info.roles_by_net["LED_DRV"], "led")

    def test_regulator_and_sw_node(self):
        u1 = ComponentInfo(refdes="U1", value="MP2315", mpn="MP2315", pins=[
            PinInfo(designator="U1", pin_number="1", pin_name="VIN"),
            PinInfo(designator="U1", pin_number="2", pin_name="SW"),
            PinInfo(designator="U1", pin_number="3", pin_name="GND"),
            PinInfo(designator="U1", pin_number="4", pin_name="VOUT"),
        ])
        l1 = ComponentInfo(refdes="L1", value="10uH", pins=[
            PinInfo(designator="L1", pin_number="1", pin_name="1"),
            PinInfo(designator="L1", pin_number="2", pin_name="2"),
        ])
        # 注意：本例 VOUT 直接给 3V3，电感放 VIN 到 SW 测试降压开关节点
        l_in = ComponentInfo(refdes="L2", value="10uH", pins=[
            PinInfo(designator="L2", pin_number="1", pin_name="1"),
            PinInfo(designator="L2", pin_number="2", pin_name="2"),
        ])
        pin_to_net = {
            "U1.1": "5V", "U1.2": "SW_NODE", "U1.3": "GND", "U1.4": "3V3",
            "L1.1": "3V3", "L1.2": "3V3",
            "L2.1": "5V", "L2.2": "SW_NODE",
        }
        nets = {}
        for rp, n in pin_to_net.items():
            nets.setdefault(n, []).append(rp)
        info = analyze_topology([u1, l1, l_in], pin_to_net, nets)
        self.assertEqual(len(info.regulators), 1)
        self.assertEqual(info.regulators[0]["refdes"], "U1")
        self.assertEqual(info.regulators[0]["vin"], "5V")
        self.assertEqual(info.regulators[0]["vout"], "3V3")
        self.assertIn("SW_NODE", info.sw_nodes)
        self.assertEqual(info.roles_by_net["SW_NODE"], "buck_sw")


def build_demo_project(root_dir):
    """在临时目录构造两图页 + 一 PCB 的 .eprj3 文件夹工程。"""
    sch_dir = os.path.join(root_dir, "sch", "Schematic1")
    pcb_dir = os.path.join(root_dir, "pcb")
    os.makedirs(sch_dir, exist_ok=True)
    os.makedirs(pcb_dir, exist_ok=True)

    sym_r = make_simple_symbol("sym_R0402", "R", [("p1", 0, -20, "1", "1", 270), ("p2", 0, 20, "2", "2", 90)], part_id="R0402.1")
    sym_u = make_simple_symbol("sym_U1", "MCU", [("u1", -20, 0, "1", "VDD", 0), ("u2", 20, 0, "2", "GPIO", 180)], part_id="U.1")

    # P1 图页内容（所有库符号 DOCHEAD 放在前面，SCH_PAGE 单独一个 DOCHEAD）
    p1_page = []
    p1_page += comp_lines("p1_r1", "R1", 200, 100, sym_uuid="sym_R0402", part_id="R0402.1",
                          extra_attrs={"Value": "4.7kΩ", "Supplier Part": "C25905", "Supplier Footprint": "0402"}, ticket_base=50)
    # 5V 电源旗标直接放在 R1.1 (200, 80)
    p1_page += comp_lines("p1_pf", None, 200, 80, sym_uuid="sym_PWR", part_id="PP.1",
                          extra_attrs={"Global Net Name": "5V", "Name": "5V"}, ticket_base=150)
    # 导线从 (200,120) 连到标签点，NET 为跨页信号 SIG_X
    p1_page += wire_lines("p1_w1", [(200, 120), (300, 120)], net="SIG_X", ticket_base=200)
    # P1 上再放一颗 U1 使跨页合并非 N$ 网名可验证：U1.1 也接 SIG_X
    p1_page += comp_lines("p1_u1", "U1", 400, 120, sym_uuid="sym_U1", part_id="U.1", ticket_base=300)
    # U1.1 局部 (-20,0) -> (380,120)，引线 (380,120)->(300,120) 把 R1.2 和 U1.1 连在 SIG_X
    p1_page += wire_lines("p1_w2", [(300, 120), (380, 120)], net="", ticket_base=400)
    p1_lines = list(sym_r) + list(make_simple_symbol("sym_PWR", "Power-5V", [("ep", 0, 0, "1", "Pin1", 0)], part_id="PP.1")) + list(sym_u) + [dochead("SCH_PAGE", "page_P1")] + p1_page

    # P2 图页内容
    p2_page = []
    p2_page += comp_lines("p2_u2", "U2", 100, 100, sym_uuid="sym_U1", part_id="U.1",
                          extra_attrs={"Value": "MCU2"}, ticket_base=50)
    # U2.1 在 (80,100)
    p2_page += wire_lines("p2_w1", [(80, 100), (40, 100)], net="SIG_X", ticket_base=200)
    # U2.2 在 (120,100) 悬空 NC
    p2_page += comp_lines("p2_r9", "R9", 500, 500, sym_uuid="sym_R0402", part_id="R0402.1",
                          extra_attrs={"Value": "1kΩ"}, ticket_base=600)
    p2_lines = list(sym_u) + list(sym_r) + [dochead("SCH_PAGE", "page_P2")] + p2_page

    with open(os.path.join(sch_dir, "P1.esch2"), "w", encoding="utf-8") as f:
        f.write("\n".join(p1_lines) + "\n")
    with open(os.path.join(sch_dir, "P2.esch2"), "w", encoding="utf-8") as f:
        f.write("\n".join(p2_lines) + "\n")
    with open(os.path.join(sch_dir, "Schematic1.ecfg"), "w", encoding="utf-8") as f:
        f.write("{}")

    # PCB：C1、U2、R1 三个器件（含 FOOTPRINT 和 PAD_NET），留出未布通网络测离线飞线
    fp_uuid = "fp_sch_demo"
    pcb_lines = [
        dochead("FOOTPRINT", fp_uuid),
        rec("META", "META", {"title": "0402"}, ticket=1),
        rec("PAD", "pd1", {"num": "1", "centerX": -15, "centerY": 0, "layerId": 1, "defaultPad": {"width": 20, "height": 22}}, ticket=2),
        rec("PAD", "pd2", {"num": "2", "centerX": 15, "centerY": 0, "layerId": 1, "defaultPad": {"width": 20, "height": 22}}, ticket=3),
        dochead("PCB", "pcb_demo_uuid"),
        rec("META", "META", {"title": "PCB1"}, ticket=1),
        rec("POLY", "ol", {"layerId": 11, "polyType": "NORMAL", "path": ["R", 0, 0, 1000, 800, 0, 0]}, ticket=4),
    ]
    placements = [
        ("cr1", "R1", 100, -100, "1", "5V", "2", "SIG_X"),
        ("cu2", "U2", 400, -300, "1", "SIG_X", "2", "GPIO2"),
        ("cc1", "C1", 150, -100, "1", "5V", "2", "GND"),
    ]
    t = 10
    for cid, ref, x, y, n1, net1, n2, net2 in placements:
        pcb_lines.append(rec("COMPONENT", cid, {"x": x, "y": y, "angle": 0, "layerId": 1}, ticket=t))
        pcb_lines.append(rec("ATTR", f"{cid}d", {"parentId": cid, "key": "Designator", "value": ref}, ticket=t + 1))
        pcb_lines.append(rec("ATTR", f"{cid}f", {"parentId": cid, "key": "Footprint", "value": fp_uuid}, ticket=t + 2))
        # 焊盘 num '1' 对应 pd1，num '2' 对应 pd2（不同封装实例分别映射）
        pcb_lines.append(rec("PAD_NET", json.dumps(["PAD_NET", cid, n1, "pd1"]), {"padNet": net1}, ticket=t + 3))
        pcb_lines.append(rec("PAD_NET", json.dumps(["PAD_NET", cid, n2, "pd2"]), {"padNet": net2}, ticket=t + 4))
        t += 20

    with open(os.path.join(pcb_dir, "PCB1.epcb2"), "w", encoding="utf-8") as f:
        f.write("\n".join(pcb_lines) + "\n")

    index = {
        "name": "DemoBoard",
        "format": "folder",
        "profile": {
            "schematics": {"sch1": {"uuid": "sch1", "name": "Schematic1"}},
            "sheets": {
                "sh1": {"uuid": "sh1", "title": "P1", "schematic_uuid": "sch1", "zIndex": 1},
                "sh2": {"uuid": "sh2", "title": "P2", "schematic_uuid": "sch1", "zIndex": 2},
            },
            "pcbs": {"pcb1": {"uuid": "pcb1", "title": "PCB1", "board": "b1"}},
        },
        "config": {"settings": {"UNIVERSAL": {"data": {"netLabelCrossPageConnection": True}}}},
    }
    eprj3_file = os.path.join(root_dir, "DemoBoard.eprj3")
    with open(eprj3_file, "w", encoding="utf-8") as f:
        json.dump(index, f, ensure_ascii=False, indent=2)
    return eprj3_file


class TestLoadProject(unittest.TestCase):
    def test_dir_and_index_path_equivalent_and_cross_page_merge(self):
        with tempfile.TemporaryDirectory() as td:
            root = os.path.join(td, "DemoBoard")
            os.makedirs(root, exist_ok=True)
            eprj3_file = build_demo_project(root)

            m_dir = load_project(root)
            m_file = pkg_load_project(eprj3_file)
            self.assertEqual(to_plain(m_dir), to_plain(m_file))
            self.assertEqual(m_dir.name, "DemoBoard")

            # 同名非 N$ 网络 SIG_X 跨 P1（R1.2、U1.1）与 P2（U2.1）合并为一个网络
            self.assertIn("SIG_X", m_dir.nets)
            self.assertEqual(m_dir.nets["SIG_X"], ["R1.2", "U1.1", "U2.1"])
            self.assertEqual(m_dir.pin_to_net["R1.2"], "SIG_X")
            self.assertEqual(m_dir.pin_to_net["U2.1"], "SIG_X")
            # 5V 电源旗标命名 R1.1
            self.assertEqual(m_dir.pin_to_net["R1.1"], "5V")
            # 同一 refdes 合并：U1 只有一个 ComponentInfo
            self.assertEqual(len([c for c in m_dir.components if c.refdes == "U1"]), 1)
            # R9.2 悬空独立 N$ 网，不与其它 NC 合并
            self.assertTrue(m_dir.pin_to_net["R9.2"].startswith("N$"))
            self.assertNotEqual(m_dir.pin_to_net["R9.1"], m_dir.pin_to_net["R9.2"])

            # PCB 回填 pad.pin_name、离线飞线与板框
            self.assertEqual(len(m_dir.boards), 1)
            b = m_dir.boards[0]
            # U2 的焊盘在原理图引脚名 VDD / GPIO，PAD_NET 中 pin_number='1' -> VDD
            u2_pad1 = [p for p in b.pads if p.refdes == "U2" and p.number == "1"][0]
            self.assertEqual(u2_pad1.pin_name, "VDD")
            # R1.1 和 C1.1 都在 5V 且相距 50mil 无走线 -> 应有离线飞线连接；SIG_X 的 R1.2 和 U2.1 也未布通
            self.assertGreater(len(b.ratslines), 0)
            for rl in b.ratslines:
                self.assertIn(".", rl.start_label)
            self.assertEqual(b.bbox[2] - b.bbox[0], 1000.0)

            # include_pcb=False / compute_ratslines=False 行为
            m_no_pcb = load_project(root, include_pcb=False, compute_ratslines=False)
            self.assertEqual(m_no_pcb.boards, [])
            self.assertEqual(m_no_pcb.topology.power_rails.get("5V"), 5.0)
            m_no_rl = load_project(eprj3_file, compute_ratslines=False)
            self.assertEqual(m_no_rl.boards[0].ratslines, [])

    def test_file_not_found_chinese_message(self):
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(FileNotFoundError) as ctx:
                load_project(td)
            self.assertIn("eprj3", str(ctx.exception).lower())
            with self.assertRaises(FileNotFoundError):
                load_project(os.path.join(td, "not_exist.eprj3"))

    def test_profile_missing_fallback_glob(self):
        with tempfile.TemporaryDirectory() as td:
            root = os.path.join(td, "FallbackProj")
            os.makedirs(root)
            eprj3_file = build_demo_project(root)
            # 改写 profile.sheets 指向不存在的 title，迫使回退 glob
            with open(eprj3_file, encoding="utf-8") as f:
                idx = json.load(f)
            idx["profile"]["sheets"] = {}
            with open(eprj3_file, "w", encoding="utf-8") as f:
                json.dump(idx, f, ensure_ascii=False)
            m = load_project(root, include_pcb=False)
            self.assertIn("SIG_X", m.nets)
            self.assertIn("U2.1", m.nets["SIG_X"])


if __name__ == "__main__":
    import unittest
    unittest.main()
