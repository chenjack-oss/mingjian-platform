# -*- coding: utf-8 -*-
# 🔴 D10（2026-12-17）起归档：评测口径/裁判/门禁统一归 evalops 中台（scripts/evalops_gate.py 读 evalops 报告；scripts/evalops_adapter.py 只保留适配器契约）。
# 本脚本仅保留作历史对照/本地排查，不再作为评测口径来源，也不再进 CI。
"""明辨多智能体编排评测 —— 补上「AI 中台 + 多智能体」这个评测盲区。

背景（为什么需要这一层）
--------------------------
明辨 L1/L2/L3 三层评测测的是「单个 Agent 会不会用工具」，但明辨的
核心卖点是「AI 中台 + 多智能体编排」。这个编排层（orchestrator）此前
**完全没被评测覆盖**——因为编排只在 RESEARCH 档 / 复杂任务时触发，
而评测 100 题全是轻量查询。

本脚本测编排层的两个**确定性子环节**（不依赖完整多智能体执行，可单独判定）：
  A. 复杂度判断（complexity.judge，纯规则，零 LLM）：
     判「simple / complex 分对了没」——这是编排层的入口，分错了后面全错。
  B. 规划拆解（orchestrator._plan，LLM）：
     判「拆出的子任务是否覆盖原问题要点、是否可独立执行」。

为什么这两个子环节可以单独评测：
  - 复杂度判断是纯规则函数，正反例可枚举，秒级可测、零成本；
  - 规划拆解虽是 LLM，但只判「拆解得合不合理」，用 LLM judge 单次判定即可，
    不需要真的跑完整个多智能体执行（那是另一个评测问题，且成本高）。

用法：
    python scripts/orchestration_eval.py
    python scripts/orchestration_eval.py --skip-plan   # 只跑 A 复杂度判断（零 LLM，秒级）

产出：.data/orchestration_eval_<时间戳>.json
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path
from typing import Any, Dict, List

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

OUT_DIR = Path(".data")

# ============================================================
# A 段评测集：复杂度判断（纯规则，正反例）
# 每条：query + 期望 level（simple/complex）
# 覆盖 complexity.py 的全部 6 个判定分支
# ============================================================
_COMPLEXITY_CASES = [
    # 分支1：明显简单词 → simple（优先级最高，兜住复杂词误命中）
    ("你好", "simple"),
    ("谢谢", "simple"),
    ("你是谁", "simple"),
    ("现在几点", "simple"),
    ("这个多少钱", "simple"),
    # 分支2：复杂信号词 → complex
    ("帮我分析一下上个季度的销售情况", "complex"),
    ("对比一下两款产品的差异", "complex"),
    ("总结这份报告的要点", "complex"),
    ("评估一下这个方案的可行性", "complex"),
    ("竞品分析报告怎么写", "complex"),
    ("为什么库存会突然下降", "complex"),
    ("怎么办才能提升转化率", "complex"),
    ("如何搭建一个数据看板", "complex"),
    # 分支3：多子问题编号 → complex
    ("1. 查订单状态 2. 查发货情况", "complex"),
    ("① 苏州仓库存 ② 上海仓库存 ③ 杭州仓库存", "complex"),
    # 分支4：长文本 → complex
    ("这是一个很长的需求描述" + "字" * 130, "complex"),
    # 分支5：短句 → simple
    ("查订单", "simple"),
    ("库存多少", "simple"),
    # 分支6：中等长度无强信号 → simple（宁简勿繁）
    ("帮我查一下这个订单现在的状态是什么", "simple"),
]


def part_a() -> Dict[str, Any]:
    """A 复杂度判断评测：纯规则，零 LLM，秒级。"""
    from src.routing.complexity import judge
    results = []
    ok = 0
    for query, expect in _COMPLEXITY_CASES:
        got = judge(query)
        passed = got.level == expect
        if passed:
            ok += 1
        results.append({
            "query": query[:40] + ("..." if len(query) > 40 else ""),
            "expect": expect, "got": got.level,
            "reason": got.reason, "pass": passed,
        })
    return {"n": len(results), "ok": ok,
            "rate": round(ok / len(results), 4), "items": results}


# ============================================================
# B 段评测集：规划拆解（LLM，判子任务覆盖度）
# 每条：复杂任务 query + 该任务应覆盖的要点（golden_aspects）
# ============================================================
_PLAN_CASES = [
    {
        "query": "帮我调研一下智能客服和人工客服的成本对比，并给出选型建议",
        "golden_aspects": ["成本对比", "智能客服", "人工客服", "选型建议"],
    },
    {
        "query": "分析苏州仓最近一个月的发货延迟原因，并给出改善方案",
        "golden_aspects": ["发货延迟", "原因分析", "改善方案", "苏州仓"],
    },
    {
        "query": "对比三个供应商的报价和交期，选出最优的一个",
        "golden_aspects": ["报价对比", "交期对比", "供应商", "选最优"],
    },
    {
        "query": "总结本季度各仓库的库存周转情况，找出积压最严重的品类",
        "golden_aspects": ["库存周转", "各仓库", "积压", "品类"],
    },
]

_PLAN_JUDGE_PROMPT = """原任务：{query}

拆解出的子任务清单：
{plan}

原任务应覆盖的关键要点（golden_aspects）：
{aspects}

请判断：拆解出的子任务清单是否**覆盖了原任务的所有关键要点**，且每个子任务是否**可独立执行**（不是把一句话拆成几个空话）。

输出 JSON：
{{
  "coverage": [逐个列出被正确覆盖的关键要点，原样抄写],
  "missing": [列出未被覆盖的关键要点，没有则为空数组],
  "all_covered": true/false,
  "reason": "一句话"
}}
判定规则：语义覆盖即可，不要求逐字；拿不准的不算覆盖。"""


def _render_plan(plan: List[str]) -> str:
    if not plan:
        return "（未拆解出任何子任务）"
    return "\n".join(f"- {p}" for p in plan)


async def part_b(judge_model) -> Dict[str, Any]:
    """B 规划拆解评测：LLM 拆解 + LLM judge 判覆盖度。"""
    from src.agent import orchestrator

    results = []
    ok = 0
    for case in _PLAN_CASES:
        # 走 orchestrator 的规划拆解（不触发完整执行，只测 _plan 逻辑）
        state = {"query": case["query"], "complexity": {}, "plan": [],
                 "needs_planning": True, "require_confirmation": False,
                 "confirmed": True}
        try:
            out = await orchestrator._plan(state)
            plan = out.get("plan") or []
        except Exception as e:  # noqa: BLE001
            plan = []
            print(f"  ⚠️ 规划拆解异常: {type(e).__name__}: {e}")

        # LLM judge 判覆盖度
        prompt = _PLAN_JUDGE_PROMPT.format(
            query=case["query"], plan=_render_plan(plan),
            aspects="\n".join(f"- {a}" for a in case["golden_aspects"]),
        )
        verdict = None
        try:
            resp = await judge_model.ainvoke([("human", prompt)])
            import re
            m = re.search(r"\{.*\}", str(resp.content or ""), re.S)
            if m:
                verdict = json.loads(m.group(0))
        except Exception as e:  # noqa: BLE001
            pass

        all_covered = bool(verdict.get("all_covered")) if verdict else False
        if all_covered:
            ok += 1
        results.append({
            "query": case["query"], "plan": plan,
            "golden_aspects": case["golden_aspects"],
            "verdict": verdict, "pass": all_covered,
        })
        mark = "✅" if all_covered else "🔴"
        print(f"  {mark} 覆盖={bool(verdict.get('all_covered')) if verdict else 'judge失败'} "
              f"子任务数={len(plan)} | {case['query'][:30]}")
    return {"n": len(results), "ok": ok,
            "rate": round(ok / len(results), 4) if results else None, "items": results}


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--skip-plan", action="store_true", help="只跑 A 复杂度判断（零 LLM）")
    args = ap.parse_args()

    print("=== 明辨多智能体编排评测 ===\n")

    # A 复杂度判断（零 LLM）
    print("-- A. 复杂度判断（纯规则，零 LLM）--")
    a = part_a()
    print(f"  复杂度判断 {a['ok']}/{a['n']}（{a['rate']}）\n")

    # B 规划拆解（LLM）
    b = {"n": 0, "ok": 0, "rate": None, "items": [], "skipped": True}
    if not args.skip_plan:
        print("-- B. 规划拆解（LLM 拆解 + judge 判覆盖）--")
        from scripts.e2e_eval import build_judge
        judge_model = build_judge()   # 独立 judge 配置（MJ_JUDGE_*），避免业务模型自评
        b = await part_b(judge_model)
        b["skipped"] = False
        print(f"  规划拆解 {b['ok']}/{b['n']}（{b['rate']}）\n")

    report = {
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
        "complexity": a,
        "planning": b,
    }
    OUT_DIR.mkdir(exist_ok=True)
    out = OUT_DIR / f"orchestration_eval_{time.strftime('%Y%m%d_%H%M%S')}.json"
    out.write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\n报告：{out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
