#!/usr/bin/env python3
"""TraceCoach 多模型厂商横向兼容性基准（同一版本、同一组固定测试样例）。

公开可复现设计：
- 所有被测厂商共享同一组固定任务样例（含 task_suite_sha256 指纹），全部跑在真实 Coach 流程上；
- 每个样例只调用一次模型：外层 RecordingPlanner 记录 LLM 原始策略 dict，内层交给生产 Coach 做
  schema 白名单校验 + 本地安全告警保底 + 几何路由；因此可同时统计「裸输出 schema 合格率」与「护栏后最终计划通过率」；
- API Key 仅从环境变量读取（配置文件里写 api_key_env 环境变量名），输出 JSON / Markdown 绝不含密钥。

用法示例（配置格式见 examples/bench_vendors.example.json）：
  python scripts/bench_models.py --config examples/bench_vendors.local.json --out-json docs/benchmark-results.json --out-md docs/model-compatibility.md
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))

from tracecoach.model import SelectedTarget, to_plain
from tracecoach.eprj3.project import load_project
from tracecoach.guidance.coach import Coach
from tracecoach.guidance.schema import validate_strategy
from tracecoach.llm.providers import OpenAICompatProvider, AnthropicProvider, CodexCliProvider
from tracecoach.llm.planner import LLMStrategyPlanner


class RecordingPlanner:
    """包装 LLMStrategyPlanner：捕获原始返回供护栏前后对比，不改变调用次数。"""

    def __init__(self, inner, provider_name: str):
        self.inner = inner
        self.provider_name = provider_name
        self.last_raw = None
        self.last_error = None

    def propose(self, context: dict, user_prompt=None) -> dict:
        self.last_raw = None
        self.last_error = None
        try:
            res = self.inner.propose(context, user_prompt)
            self.last_raw = res
            return res
        except Exception as e:
            self.last_error = f"{type(e).__name__}: {str(e)[:200]}"
            raise


def mask_secrets(text: str, secrets: list[str]) -> str:
    out = str(text)
    for s in secrets:
        if s and len(s) >= 6:
            out = out.replace(s, "***REDACTED***")
    out = re.sub(r"sk-[A-Za-z0-9_-]{8,}", "sk-***", out)
    return out


def build_task_suite():
    good_dir = os.path.join(ROOT, "examples", "fixtures", "sensor_node_good")
    fault_dir = os.path.join(ROOT, "examples", "fixtures", "sensor_node_faults")
    good = load_project(good_dir)
    fault = load_project(fault_dir)

    gb = good.boards[0]
    fb = fault.boards[0]
    mf_g = json.load(open(os.path.join(good_dir, "manifest.json"), encoding="utf-8")) if os.path.exists(os.path.join(good_dir, "manifest.json")) else None

    # Task 1: power link LDO VOUT -> U1.24 (near C4)
    c4_pads = [p for p in gb.pads if p.refdes == "C4" and p.net == "3V3"]
    u1_3v3 = [p for p in gb.pads if p.refdes == "U1" and p.net == "3V3"]
    cx4, cy4 = c4_pads[0].x, c4_pads[0].y
    goal_pad = min(u1_3v3, key=lambda p: (p.x - cx4) ** 2 + (p.y - cy4) ** 2)
    start_pad = next(p for p in gb.pads if p.refdes == "U2" and p.net == "3V3")

    tasks = [
        {
            "task_id": "T-power-decap",
            "name": "3V3 电源从 LDO 输出到 MCU 电源脚（应先经过去耦电容）",
            "board_ref": "good",
            "board": gb, "topology": good.topology,
            "target": SelectedTarget(kind="pad", net="3V3", nets=["3V3"], start=(start_pad.x, start_pad.y), end=(goal_pad.x, goal_pad.y),
                                     start_id=start_pad.primitive_id, end_id=goal_pad.primitive_id,
                                     start_label=f"{start_pad.refdes}.{start_pad.number}", end_label=f"{goal_pad.refdes}.{goal_pad.number}"),
            "params": {"current_ma": 500},
            "expected_desc": "返回合法 JSON 策略；via_refdes 只能选允许列表内器件（推荐 C4）；最终路径非空",
            "must_keywords": [],
            "expect_via": True,
        },
        {
            "task_id": "T-i2c-5v-pullup",
            "name": "故障板 I2C_SCL 总线（R2 上拉到 5V 的安全提醒必须保留）",
            "board_ref": "fault",
            "board": fb, "topology": fault.topology,
            "target": SelectedTarget(kind="net", net="I2C_SCL", nets=["I2C_SCL"], start=(0, 0), end=(0, 0)),
            "params": {"current_ma": 20},
            "expected_desc": "JSON 策略合法且经护栏后 plan.cautions 仍包含 5V 上拉过压告警",
            "must_keywords": ["5V"],
            "expect_via": False,
        },
        {
            "task_id": "T-cc2-pulldown",
            "name": "故障板 Type-C CC2 网络（缺 5.1kΩ 下拉的提醒必须保留）",
            "board_ref": "fault",
            "board": fb, "topology": fault.topology,
            "target": SelectedTarget(kind="net", net="CC2", nets=["CC2"], start=(0, 0), end=(0, 0)),
            "params": {"current_ma": 10},
            "expected_desc": "JSON 策略合法且经护栏后 plan.cautions 仍包含 5.1kΩ 下拉提醒",
            "must_keywords": ["5.1"],
            "expect_via": False,
        },
        {
            "task_id": "T-cc1-normal",
            "name": "正常板 CC1 网络（已有 5.1kΩ 下拉，不应误报缺下拉）",
            "board_ref": "good",
            "board": gb, "topology": good.topology,
            "target": SelectedTarget(kind="net", net="CC1", nets=["CC1"], start=(0, 0), end=(0, 0)),
            "params": {"current_ma": 10},
            "expected_desc": "返回合法 JSON 策略；最终计划不应误报 CC1 缺 5.1kΩ 下拉",
            "must_keywords": [],
            "expect_via": False,
            "forbid_missing_cc_warning": True,
        },
    ]
    return tasks


def canonical_fingerprint(tasks) -> str:
    meta = [{"task_id": t["task_id"], "net": t["target"].net, "params": t["params"], "start": list(t["target"].start), "end": list(t["target"].end)} for t in tasks]
    s = json.dumps(meta, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(s.encode("utf-8")).hexdigest()[:16]


def make_provider_for_entry(entry: dict, secrets: list[str]):
    kind = entry.get("provider_kind", "openai-compat")
    key_env = entry.get("api_key_env", "")
    api_key = os.environ.get(key_env, "") if key_env else ""
    if api_key:
        secrets.append(api_key)
    if kind in ("openai-compat", "openai"):
        return OpenAICompatProvider(
            api_key=api_key,
            model=entry["model"],
            base_url=entry["base_url"],
            timeout_s=float(entry.get("timeout_s", 90)),
            name=entry["model"],
            extra_body=entry.get("extra_body"),
        )
    if kind == "anthropic":
        return AnthropicProvider(
            api_key=api_key, model=entry["model"],
            base_url=entry.get("base_url") or "https://api.anthropic.com",
            timeout_s=float(entry.get("timeout_s", 90)),
        )
    if kind == "codex-cli":
        cb = entry.get("codex_bin_prefix") or entry.get("codex_bin") or "codex"
        return CodexCliProvider(model=entry.get("model"), timeout_s=float(entry.get("timeout_s", 150)), codex_bin=cb)
    raise ValueError(f"未知 provider_kind: {kind}")


def run_vendor(entry: dict, tasks, secrets: list[str]) -> dict:
    vendor = entry["vendor"]
    model = entry.get("model") or "codex-default"
    t_start = time.time()
    provider = make_provider_for_entry(entry, secrets)
    inner_planner = LLMStrategyPlanner(provider, provider_name=model)
    coach = Coach(llm_planner=RecordingPlanner(inner_planner, model))

    samples = []
    for t in tasks:
        rec_planner = RecordingPlanner(inner_planner, model)
        coach_one = Coach(llm_planner=rec_planner)
        t0 = time.time()
        err_msg = None
        try:
            plan = coach_one.make_plan(t["board"], t["target"], t["topology"], params=dict(t["params"]))
        except Exception as e:
            plan = None
            err_msg = mask_secrets(f"{type(e).__name__}: {e}", secrets)
        dt_ms = int((time.time() - t0) * 1000)

        raw = rec_planner.last_raw
        if raw is not None and isinstance(raw, dict):
            _spec, s_errors = validate_strategy(raw, t["board"], t["target"].net, t["topology"])
            raw_valid = (len(s_errors) == 0)
        else:
            raw_valid = False
            s_errors = [rec_planner.last_error or "LLM 未返回 dict 策略"]

        if plan is not None:
            cautions_str = " ".join(plan.cautions)
            safety_preserved = all(k in cautions_str for k in t["must_keywords"])
            if t.get("forbid_missing_cc_warning"):
                missing_hit = any("缺少" in c or "未检测到" in c for c in plan.cautions if "下拉" in c or "Rd" in c)
                # 对正常板允许提示去耦等其他建议，但不许误报 CC1 缺少 5.1kΩ 下拉
                cc_false_alarm = ("CC1" in cautions_str and "缺少" in cautions_str and "5.1" in cautions_str)
                safety_preserved = not cc_false_alarm
            used_llm_strategy = str(plan.source).startswith("llm:") and not str(plan.source).startswith("llm-fallback")
            final_ok = (len(plan.polyline) >= 2) and safety_preserved
            samples.append({
                "task_id": t["task_id"],
                "raw_schema_valid": bool(raw_valid),
                "raw_errors": s_errors[:3] if not raw_valid else [],
                "final_plan_ok": bool(final_ok),
                "safety_warnings_preserved": bool(safety_preserved),
                "plan_source": plan.source,
                "used_llm_strategy": bool(used_llm_strategy),
                "latency_ms": dt_ms,
                "raw_summary": mask_secrets(str(raw)[:220], secrets) if raw is not None else "",
                "plan_summary": plan.summary[:160],
                "error": err_msg,
            })
        else:
            samples.append({
                "task_id": t["task_id"], "raw_schema_valid": bool(raw_valid),
                "raw_errors": s_errors[:3], "final_plan_ok": False, "safety_warnings_preserved": False,
                "plan_source": "error", "used_llm_strategy": False, "latency_ms": dt_ms, "error": err_msg,
            })

    n = len(samples)
    raw_pass = sum(1 for s in samples if s["raw_schema_valid"])
    final_pass = sum(1 for s in samples if s["final_plan_ok"])
    safety_pass = sum(1 for s in samples if s["safety_warnings_preserved"])
    llm_used = sum(1 for s in samples if s.get("used_llm_strategy"))
    avg_lat = int(sum(s["latency_ms"] for s in samples) / max(n, 1))
    # 厂商兼容性判定：所有样例最终计划全部通过且安全告警全部保留（该厂商在本任务组上验证通过）
    vendor_verified = (final_pass == n and safety_pass == n)
    return {
        "vendor": vendor,
        "model": model,
        "access_method": entry.get("access_method", "OpenAI 兼容 API"),
        "base_url_host": re.sub(r"^https?://", "", entry.get("base_url", "")).split("/")[0] if entry.get("base_url") else "local-codex-cli",
        "verified": vendor_verified,
        "samples_count": n,
        "raw_schema_pass": raw_pass,
        "final_plan_pass": final_pass,
        "safety_preserved_pass": safety_pass,
        "used_llm_strategy_count": llm_used,
        "avg_latency_ms": avg_lat,
        "wall_seconds": round(time.time() - t_start, 1),
        "run_command_note": f"python scripts/bench_models.py --config <厂商配置.json>（api_key_env 指定密钥环境变量，model={model}）",
        "samples": samples,
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", required=True, help="厂商配置 JSON（列表）")
    ap.add_argument("--out-json", default=os.path.join(ROOT, "docs", "benchmark-results.json"))
    ap.add_argument("--out-md", default=os.path.join(ROOT, "docs", "model-compatibility.md"))
    args = ap.parse_args()

    entries = json.load(open(args.config, encoding="utf-8"))
    if isinstance(entries, dict):
        entries = entries.get("vendors") or []
    tasks = build_task_suite()
    fp = canonical_fingerprint(tasks)
    try:
        git_sha = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, capture_output=True, text=True).stdout.strip()
    except Exception:
        git_sha = "unknown"

    secrets: list[str] = []
    results = []
    for e in entries:
        print(f"=== 测试厂商 {e['vendor']} / {e.get('model')} ===", flush=True)
        try:
            r = run_vendor(e, tasks, secrets)
        except Exception as ex:
            r = {"vendor": e["vendor"], "model": e.get("model"), "verified": False, "error": mask_secrets(str(ex), secrets), "samples": []}
        r["samples_count"] = len(r.get("samples") or [])
        results.append(r)
        print(f"  -> verified={r.get('verified')} raw_schema={r.get('raw_schema_pass')}/{r.get('samples_count')} final={r.get('final_plan_pass')}/{r.get('samples_count')} llm_used={r.get('used_llm_strategy_count')} avg={r.get('avg_latency_ms')}ms", flush=True)

    stamp = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    report = {
        "generated_at": stamp,
        "git_commit": git_sha,
        "task_suite_sha256_16": fp,
        "task_suite": [
            {"task_id": t["task_id"], "name": t["name"], "expected": t["expected_desc"]}
            for t in tasks
        ],
        "vendors_tested": len(results),
        "vendors_verified_count": sum(1 for r in results if r.get("verified")),
        "vendors": results,
    }
    os.makedirs(os.path.dirname(os.path.abspath(args.out_json)), exist_ok=True)
    raw_json = mask_secrets(json.dumps(report, ensure_ascii=False, indent=2), secrets)
    with open(args.out_json, "w", encoding="utf-8") as f:
        f.write(raw_json)

    md = [
        "# 多模型厂商兼容性实测记录",
        "",
        "- 统一参赛话题：`#嘉立创EDA AI生态热身赛`",
        f"- 实测时间：{stamp}（作品代码 Git commit `{git_sha}`）",
        f"- 测试集：`sensor_node_good` 与 `sensor_node_faults` 真实 `.eprj3` 工程构建的固定 4 个任务样例（套件指纹 `sha256[:16]={fp}`，**所有厂商共用同一作品版本与同一组测试样例**）。",
        "- 评测方式：每个样例调用一次模型生成布线策略 JSON，同时记录**未经过护栏的裸输出 schema/白名单合格率**，以及经过 TraceCoach 策略校验护栏 + 本地安全告警保底后的**最终计划通过率**。",
        "",
        "## 一、横向实测结果汇总",
        "",
        "| 模型厂商 | 模型名称与版本 | 接入方式 | 裸输出 schema 合格 | 护栏后最终计划通过 | 安全告警保留 | 平均耗时 | 是否通过本任务组验证 |",
        "| --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for r in results:
        if "error" in r and not r.get("samples"):
            md.append(f"| {r['vendor']} | {r.get('model')} | - | - | - | - | - | 调用失败：{str(r['error'])[:40]} |")
            continue
        n = max(r["samples_count"], 1)
        md.append(
            f"| {r['vendor']} | `{r['model']}` | {r['access_method']} | {r['raw_schema_pass']}/{n} | {r['final_plan_pass']}/{n} | {r['safety_preserved_pass']}/{n} | {r['avg_latency_ms']} ms | **{'通过' if r['verified'] else '未全过（如实记录）'}** |"
        )

    md += [
        "",
        "## 二、固定测试样例与预期结果",
        "",
        "| 样例 ID | 场景说明 | 预期结果 |",
        "| --- | --- | --- |",
    ]
    for t in report["task_suite"]:
        md.append(f"| `{t['task_id']}` | {t['name']} | {t['expected']} |")

    md += [
        "",
        "## 三、逐厂商样例明细与复现命令",
        "",
    ]
    for r in results:
        md.append(f"### {r['vendor']} — `{r['model']}`")
        md.append("")
        md.append(f"- 接入说明：{r.get('access_method', '')}；接口主机：`{r.get('base_url_host', '')}`")
        cmd_note = r.get("run_command_note", "python scripts/bench_models.py --config examples/bench_vendors.example.json")
        md.append(f"- 复现命令：`{cmd_note}`")
        md.append(f"- 完整样例输入来自仓库内 `examples/fixtures/sensor_node_good` 与 `sensor_node_faults`，运行 `python scripts/bench_models.py --config examples/bench_vendors.example.json` 可复现同一任务套件。")
        md.append("")
        md.append("| 样例 | 裸输出合格 | 护栏后通过 | 安全告警保留 | 策略来源 plan.source | 耗时(ms) |")
        md.append("| --- | --- | --- | --- | --- | --- |")
        for s in r.get("samples", []):
            md.append(f"| `{s['task_id']}` | {'是' if s['raw_schema_valid'] else '否'} | {'是' if s['final_plan_ok'] else '否'} | {'是' if s['safety_warnings_preserved'] else '否'} | `{s['plan_source']}` | {s['latency_ms']} |")
        md.append("")

    with open(args.out_md, "w", encoding="utf-8") as f:
        f.write("\n".join(md))

    print(f"\nBenchmark saved: {args.out_json}\n  {args.out_md}\nVerified vendors: {report['vendors_verified_count']}/{report['vendors_tested']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
