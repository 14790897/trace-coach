#!/usr/bin/env python3
"""一键运行 TraceCoach 测试案例并生成可归档的验收报告（JSON + Markdown）。

用法：
  python scripts/run_cases.py --mode offline      # 纯离线全部测试（无需嘉立创客户端）
  python scripts/run_cases.py --mode live         # 在线嘉立创 CLI 集成测试（需本机已安装并运行专业版 4.1.70+）
  python scripts/run_cases.py --mode all          # 离线 + 在线
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

CASE_GROUPS = [
    {
        "id": "T1",
        "name": "离线 .eprj3 V3 日志重放与原理图/PCB 解析单测",
        "cmd": [sys.executable, "tests/test_eprj3_parser.py"],
        "needs_eda": False,
        "expected": "全部用例 OK（ticket 覆盖、墓碑剔除、引脚旋转变换、去耦距离排序、MST 飞线等）",
    },
    {
        "id": "T2",
        "name": "真实 .eprj3 正常/故障板对照与拓扑识别测试",
        "cmd": [sys.executable, "tests/test_real_fixtures.py"],
        "needs_eda": False,
        "expected": "正常板 0 误报；故障板准确报出 I2C 上拉到 5V 和 CC2 缺 5.1kΩ 下拉；选中电源线推荐途经 C4",
    },
    {
        "id": "T3",
        "name": "几何避障路径规划、载流线宽、LLM 护栏回退、手画线纠偏、USB/差分等长与扇出核对单测",
        "cmd": [
            sys.executable, "-m", "unittest",
            "tests.test_guidance", "tests.test_inspector",
            "tests.test_llm_offline", "tests.test_id_undo",
            "tests.test_pad_peer_guidance", "tests.test_diff_length",
            "tests.test_fanout", "-v",
        ],
        "needs_eda": False,
        "expected": "125 项全部 OK（载流线宽单调、异网障碍规避、去耦途经、单引脚自动找同网飞线对端、USB/Type-C 差分配对与长度失配、细间距扇出未扇出/stub/细颈/差分对称扇出核对、边界回归、I2C/CC 安全告警不被抹掉、超时降级与密钥脱敏）",
    },
    {
        "id": "T4",
        "name": "EDA CLI 封装、安全护栏与叠加图元防重叠离线单测",
        "cmd": [sys.executable, "tests/test_eda_offline.py"],
        "needs_eda": False,
        "expected": "全部用例 OK（非本实例会话拒绝关闭、叠加形状无 NaN、标签互不重叠）",
    },
    {
        "id": "T5",
        "name": "交互窗口 CoachApp、HTTP 路由安全与 CLI 入口离线测试",
        "cmd": [sys.executable, "tests/test_ui_server.py"],
        "needs_eda": False,
        "expected": "26 项全部 OK（离线模式完整交互、500→2000mA 线宽变化、模拟画错检查、落铜/虚拟撤销、事件推送开启时仅由真实事件触发画布读取、路由防目录穿越、CLI doctor/inspect/guide 输出正确、原工程哈希不变）",
    },
    {
        "id": "L1",
        "name": "在线嘉立创 CLI 端到端集成测试（真实客户端）",
        "cmd": [sys.executable, "tests/test_live_eda_cli.py"],
        "needs_eda": True,
        "expected": "5 项全 OK：真实飞线读取与选中、画布叠加网表零变化、截图 >10KB、落铜与撤销精确回退、原工程哈希不变",
    },
]


def run_group(g: dict, timeout_s: int, extra_env: dict) -> dict:
    env = os.environ.copy()
    env["PYTHONPATH"] = os.path.join(ROOT, "src")
    env.update(extra_env)
    t0 = time.time()
    p = subprocess.run(
        g["cmd"], cwd=ROOT, env=env,
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=timeout_s,
    )
    dt_s = time.time() - t0
    out = ((p.stdout or "") + "\n" + (p.stderr or "")).strip()
    tail = "\n".join(out.splitlines()[-18:])
    passed = (p.returncode == 0)
    summary_line = ""
    for line in out.splitlines():
        if line.startswith("Ran "):
            summary_line = line.strip()
    return {
        "id": g["id"], "name": g["name"], "cmd": " ".join(g["cmd"]),
        "expected": g["expected"], "passed": passed, "returncode": p.returncode,
        "duration_s": round(dt_s, 2), "summary_line": summary_line, "output_tail": tail,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="TraceCoach 一键测试与验收报告生成")
    ap.add_argument("--mode", choices=["offline", "live", "all"], default="offline")
    ap.add_argument("--out", default=os.path.join(ROOT, "reports"), help="报告输出目录")
    ap.add_argument("--timeout", type=int, default=300, help="每组测试超时秒数")
    args = ap.parse_args()

    os.makedirs(args.out, exist_ok=True)
    results = []
    for g in CASE_GROUPS:
        if args.mode == "offline" and g["needs_eda"]:
            continue
        if args.mode == "live" and not g["needs_eda"]:
            continue
        print(f"[{g['id']}] 运行: {g['name']} ...", flush=True)
        extra = {"TRACECOACH_LIVE_EDA": "1"} if g["needs_eda"] else {}
        r = run_group(g, args.timeout, extra)
        print(f"    -> {'PASS' if r['passed'] else 'FAIL'} ({r['duration_s']}s) {r['summary_line']}", flush=True)
        results.append(r)

    all_pass = all(r["passed"] for r in results)
    stamp = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    report = {
        "project": "TraceCoach · 画布布线私教",
        "topic": "#嘉立创EDA AI生态热身赛",
        "generated_at": stamp,
        "mode": args.mode,
        "all_pass": all_pass,
        "groups": results,
    }
    jpath = os.path.join(args.out, f"test-report-{args.mode}.json")
    with open(jpath, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)

    lines = [
        "# TraceCoach 测试运行报告",
        "",
        f"- 生成时间：{stamp}",
        f"- 运行模式：`{args.mode}`",
        f"- 总体结论：**{'全部通过 PASS' if all_pass else '存在失败 FAIL'}**",
        "- 参赛话题：`#嘉立创EDA AI生态热身赛`",
        "",
        "| 案例 | 名称 | 结果 | 耗时 | 测试统计 | 预期结果 |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for r in results:
        lines.append(f"| {r['id']} | {r['name']} | {'PASS' if r['passed'] else 'FAIL'} | {r['duration_s']}s | {r['summary_line'] or ('exit=' + str(r['returncode']))} | {r['expected']} |")
    lines.append("")
    for r in results:
        lines += [f"## {r['id']} 输出末尾", "", "```text", f"$ {r['cmd']}", r["output_tail"], "```", ""]

    mpath = os.path.join(args.out, f"test-report-{args.mode}.md")
    with open(mpath, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))

    print(f"\n报告已写入:\n  {jpath}\n  {mpath}")
    return 0 if all_pass else 1


if __name__ == "__main__":
    sys.exit(main())
