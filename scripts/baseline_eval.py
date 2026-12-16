# -*- coding: utf-8 -*-
# 🔴 D10（2026-12-17）起归档：评测口径/裁判/门禁统一归 evalops 中台（scripts/evalops_gate.py 读 evalops 报告；scripts/evalops_adapter.py 只保留适配器契约）。
# 本脚本仅保留作历史对照/本地排查，不再作为评测口径来源，也不再进 CI。
"""明辨端到端评测 · 对比基线（B1 裸LLM / B2 无熔断）。

回答一个最基本的问题：「不用这套架构，朴素实现能打多少分？提升到底在哪？」

两个 baseline 与明辨主评测**同模型、同评测集、同 judge**（A/B 铁律），
只改一个维度：
  B1 裸 LLM（无工具）：run_question 传空工具集，模型只能凭知识答
     → 量化「工具调用」的价值（golden_facts 里的具体数字/状态，凭知识答不出来）
  B2 无熔断重试：构造不带 resilience 熔断的纯 ChatOpenAI（默认 httpx）
     → 量化「鲁棒性层」的价值（正常场景下 B2 与明辨接近，故障场景见 L3）

用法：
    python scripts/baseline_eval.py --mode b1
    python scripts/baseline_eval.py --mode b2
    python scripts/baseline_eval.py --mode b1 --tiers single_tool,multi_tool

产出：.data/baseline_b1_<时间戳>.json / baseline_b2_<时间戳>.json
     （含与明辨主评测相同结构的 judge 三判，便于 A/B 对比）
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.e2e_eval import (  # noqa: E402  复用主评测的 judge
    build_judge, judge_one, EVAL_SET,
)
from scripts.eval_harness import run_question  # noqa: E402
from src.config import settings  # noqa: E402
from src.mcp_client import client as mcp  # noqa: E402

OUT_DIR = Path(".data")


def build_bare_model():
    """B2 用：不带 resilience 熔断的纯 ChatOpenAI（默认 httpx，无熔断无重试）。"""
    from langchain_openai import ChatOpenAI
    return ChatOpenAI(
        model=settings.llm_model, base_url=settings.llm_base_url,
        api_key=settings.llm_api_key, temperature=0,
        timeout=settings.llm_timeout, max_retries=0,
    )


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["b1", "b2"], required=True,
                    help="b1=裸LLM无工具；b2=无熔断重试")
    ap.add_argument("--tiers", default="single_tool,multi_tool,multi_turn,no_tool")
    args = ap.parse_args()
    tiers = set(args.tiers.split(","))

    rows = [json.loads(l) for l in open(EVAL_SET, encoding="utf-8") if l.strip()]
    rows = [r for r in rows if r["tier"] in tiers]
    print(f"Baseline {args.mode.upper()} 评估 {len(rows)} 题（tiers={sorted(tiers)}）\n")

    from src.agent.core import build_model
    judge = build_judge()
    tools = await mcp.langchain_tools() if args.mode == "b2" else []
    if args.mode == "b2" and not tools:
        print("❌ MCP 工具为空"); return 1

    # B1 用完整 build_model（带熔断，但无工具）；B2 用裸模型（有工具但无熔断）
    model = build_model("auto") if args.mode == "b1" else build_bare_model()

    per_q: List[Dict[str, Any]] = []
    t0 = time.time()
    for i, r in enumerate(rows, 1):
        trace = await run_question(model, tools, question=r.get("question", ""),
                                   turns=r.get("turns"))
        entry: Dict[str, Any] = {"id": r["id"], "tier": r["tier"],
                                 "steps": trace["steps"], "elapsed_s": trace["elapsed_s"],
                                 "truncated": trace["truncated"]}
        judged = await judge_one(judge, r, trace)
        if judged is None:
            entry["judge_missing"] = True
        else:
            facts = r.get("golden_facts", [])
            covered = judged.get("facts_covered") or []
            entry["facts_total"] = len(facts)
            entry["facts_covered"] = len(covered)
            entry["task_success"] = bool(facts) and len(covered) >= len(facts)
            entry["hallucinated"] = judged.get("hallucinated") or []
            if r["tier"] == "no_tool":
                entry["refusal_ok"] = bool(judged.get("refusal_ok")) and not trace["calls"]
        per_q.append(entry)
        mark = "⏭" if entry.get("judge_missing") else ("✅" if entry.get(
            "task_success", entry.get("refusal_ok")) else "🔴")
        print(f"[{i:3d}/{len(rows)}] {mark} {r['id']} {r['tier']:<13} "
              f"({trace['elapsed_s']}s)")

    # 汇总（与主评测一致：missing 剔除，绝不当 0）
    def _rate(key):
        vals = [q for q in per_q if key in q and not q.get("judge_missing")]
        ok = sum(1 for q in vals if q[key])
        return {"n": len(vals), "ok": ok, "rate": round(ok / len(vals), 4) if vals else None}

    judged_q = [q for q in per_q if not q.get("judge_missing")]
    summary = {
        "baseline": args.mode,
        "n_total": len(per_q),
        "judge_missing": sum(1 for q in per_q if q.get("judge_missing")),
        "task_success": _rate("task_success"),
        "zero_hallucination": {
            "n": len(judged_q),
            "ok": sum(1 for q in judged_q if not q.get("hallucinated")),
            "rate": round(sum(1 for q in judged_q if not q.get("hallucinated")) /
                          len(judged_q), 4) if judged_q else None,
        },
        "refusal_ok": _rate("refusal_ok"),
        "avg_steps": round(sum(q["steps"] for q in per_q) / len(per_q), 2),
        "avg_elapsed_s": round(sum(q["elapsed_s"] for q in per_q) / len(per_q), 2),
    }
    print("\n=== Baseline 汇总 ===")
    print(json.dumps(summary, ensure_ascii=False, indent=1))

    report = {
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
        "elapsed_min": round((time.time() - t0) / 60, 1),
        "baseline": args.mode, "summary": summary, "per_q": per_q,
        "params": {"agent_model": settings.llm_model,
                   "judge_model": settings.llm_model, "judge_temperature": 0,
                   "tool_count": len(tools), "eval_set": EVAL_SET.name,
                   "tiers": sorted(tiers)},
    }
    OUT_DIR.mkdir(exist_ok=True)
    out = OUT_DIR / f"baseline_{args.mode}_{time.strftime('%Y%m%d_%H%M%S')}.json"
    out.write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\n报告：{out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
