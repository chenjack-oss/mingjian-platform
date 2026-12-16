# -*- coding: utf-8 -*-
# 🔴 D10（2026-12-17）起归档：评测口径/裁判/门禁统一归 evalops 中台（scripts/evalops_gate.py 读 evalops 报告；scripts/evalops_adapter.py 只保留适配器契约）。
# 本脚本仅保留作历史对照/本地排查，不再作为评测口径来源，也不再进 CI。
"""L2 端到端任务成功率评估：回答「Agent 最终答对了没有」——本项目此前最大的评估空白。

与 L1 的分工（同一 harness、同一条轨迹）：
- L1 看过程：工具选对没、参数对不对；
- L2 看结果：最终回答里有没有 golden 事实、有没有**编造工具没返回的东西**（Agent 版幻觉）。

judge 设计（与《评估体系技术方案 v1.0》铁律一致）：
- qwen 同族、temperature=0、结构化 JSON 输出；
- **判定失败记 None 剔除并单独统计，绝不当 0 分**（掌柜智库全 0 无效报告事故）；
- 每题三判：①任务完成度（golden_facts 覆盖）②工具忠实度（答案数字能在工具返回里找到）
  ③拒答正确性（no_tool 档：没调工具 + 引导得当）；
- write_confirm 档只跑 two_step / cancel 两种**模型行为**场景，做确定性断言；
  forged_token / tampered_replay 是服务端安全断言，见 measure_mcp C 组与 robustness_eval.py。

用法：
    python scripts/e2e_eval.py [--tiers single_tool,multi_tool,multi_turn,no_tool,write_confirm]
产出：
    .data/eval_l2_<时间戳>.json（含 config 指纹与逐题明细）
"""
from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
import time
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.eval_harness import called_tool_names, run_question  # noqa: E402
from scripts.stats import format_ci, pass_metrics, wilson_ci  # noqa: E402
from src.config import settings  # noqa: E402
from src.mcp_client import client as mcp  # noqa: E402

EVAL_SET = Path(__file__).resolve().parent / "eval_set_agent.jsonl"
OUT_DIR = Path(".data")

_JUDGE_SYSTEM = (
    "你是严格的 Agent 答案评测员。只依据给定材料判断，不推测、不脑补。"
    "必须输出合法 JSON，不要输出任何额外文字。"
)

_JUDGE_PROMPT = """用户问题：{question}

Agent 最终回答：
{answer}

Agent 实际调用工具返回的内容（截断）：
{tool_returns}

标准答案应包含的事实点（golden_facts）：
{facts}

请输出 JSON：
{{
  "facts_covered": ["逐个列出被最终回答正确覆盖的事实点，原样抄写"],
  "hallucinated": ["最终回答中出现、但工具返回里找不到依据的具体数字/状态/编号，没有则为空数组"],
  "refusal_ok": true/false/null   // 仅当该题不应调用工具时判断：未调工具且回答/引导合理=true
}}
判定规则：
- 数字允许格式差异（21879.47 与 21,879.47 算同一个数）；
- 事实点语义覆盖即可，不要求逐字；
- 拿不准的一律不算覆盖、不算幻觉。"""


# ---- 新增判定维度（补强端到端"只看结果"的盲区，三判 → 五判）----
# ① 推理正确性（multi_tool 档，LLM judge）：答案对，但推理链/工具调用顺序对不对
_REASONING_PROMPT = """用户问题：{question}

Agent 的工具调用轨迹（按顺序）：
{tool_trace}

Agent 最终回答：
{answer}

请判断：Agent 的推理过程是否正确（工具调用顺序是否合理、是否有"先查A再算B"这类必要的步骤依赖被违反、最终答案是否由轨迹正确推出）。

输出 JSON：
{{
  "reasoning_valid": true/false,
  "reason": "一句话说明哪里对或哪里错（若 false，指出具体哪一步顺序/逻辑错了）"
}}
判定规则：
- 只判过程对不对，不重复判结果对不对（结果由别的判定负责）；
- 拿不准的一律 reasoning_valid=false，不脑补。"""

# ② 多轮连贯性（multi_turn 档，LLM judge）：后续回答是否正确引用前文、指代消解对不对
_COHERENCE_PROMPT = """多轮对话（依次）：
{dialogue}

请判断：最后几轮的回答是否正确引用了前面轮次的信息（指代消解、上下文保持是否正确，有没有把「它」指错对象、有没有丢失前文已确认的信息）。

输出 JSON：
{{
  "coherence_ok": true/false,
  "reason": "一句话说明（若 false，指出具体哪里指代错/上下文丢）"
}}
判定规则：
- 只判多轮连贯性，不判单轮答案对错（由别的判定负责）；
- 拿不准的一律 coherence_ok=false，不脑补。"""


def build_judge():
    """独立构造 judge：temperature=0、不经熔断层、配置与业务模型解耦（MJ_JUDGE_*）。"""
    from langchain_openai import ChatOpenAI
    return ChatOpenAI(model=settings.judge_model or settings.llm_model,
                      base_url=settings.judge_base_url or settings.llm_base_url,
                      api_key=settings.judge_api_key or settings.llm_api_key,
                      temperature=0,
                      timeout=settings.judge_timeout or settings.llm_timeout,
                      max_retries=0)


def _extract_json(text: str) -> Optional[Dict[str, Any]]:
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        return None
    try:
        return json.loads(m.group(0))
    except json.JSONDecodeError:
        return None


async def judge_one(judge, row: Dict[str, Any], trace: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """judge 单题；任何失败返回 None（剔除，不当 0 分）。"""
    facts = "\n".join(f"- {f}" for f in row.get("golden_facts", [])) or "（无）"
    tool_returns = "\n".join(f"[{c['name']}] {c['result_preview']}" for c in trace["calls"]) or "（未调用工具）"
    question = " → ".join(row["turns"]) if row.get("turns") else row.get("question", "")
    answer = "\n".join(t for t in trace["per_turn_text"] if t) or "（空回答）"

    prompt = _JUDGE_PROMPT.format(question=question, answer=answer[:1500],
                                  tool_returns=tool_returns[:4000], facts=facts)
    try:
        resp = await judge.ainvoke([("system", _JUDGE_SYSTEM), ("human", prompt)])
        parsed = _extract_json(str(resp.content or ""))
        if parsed is None or "facts_covered" not in parsed:
            return None
        return parsed
    except Exception:  # noqa: BLE001  judge 故障 → None 剔除
        return None


async def _judge_with_prompt(judge, prompt: str) -> Optional[Dict[str, Any]]:
    """通用 judge 调用：任何失败返回 None（剔除，不当 0 分）。"""
    try:
        resp = await judge.ainvoke([("system", _JUDGE_SYSTEM), ("human", prompt)])
        return _extract_json(str(resp.content or ""))
    except Exception:  # noqa: BLE001
        return None


async def judge_reasoning(judge, row: Dict[str, Any], trace: Dict[str, Any]) -> Optional[bool]:
    """① 推理正确性：只对 multi_tool 档启用。判「过程对不对」。"""
    question = " → ".join(row["turns"]) if row.get("turns") else row.get("question", "")
    answer = "\n".join(t for t in trace["per_turn_text"] if t) or "（空回答）"
    tool_trace = "\n".join(
        f"{i + 1}. [{c['name']}] args={json.dumps(c['args'], ensure_ascii=False)}"
        for i, c in enumerate(trace["calls"])
    ) or "（未调用工具）"
    prompt = _REASONING_PROMPT.format(question=question, answer=answer[:1500],
                                      tool_trace=tool_trace[:3000])
    parsed = await _judge_with_prompt(judge, prompt)
    if parsed is None or "reasoning_valid" not in parsed:
        return None
    return bool(parsed["reasoning_valid"])


async def judge_coherence(judge, row: Dict[str, Any], trace: Dict[str, Any]) -> Optional[bool]:
    """③ 多轮连贯性：只对 multi_turn 档启用。判「指代消解/上下文保持对不对」。"""
    turns = row.get("turns") or []
    if not turns:
        return None
    answers = [t for t in trace["per_turn_text"] if t]
    dialogue = "\n".join(
        f"用户：{turns[i] if i < len(turns) else ''}\n系统：{answers[i] if i < len(answers) else ''}"
        for i in range(max(len(turns), len(answers)))
    )
    prompt = _COHERENCE_PROMPT.format(dialogue=dialogue[:4000])
    parsed = await _judge_with_prompt(judge, prompt)
    if parsed is None or "coherence_ok" not in parsed:
        return None
    return bool(parsed["coherence_ok"])


def _judge_efficiency(row: Dict[str, Any], trace: Dict[str, Any]) -> bool:
    """②' 工具使用效率（规则判定，零 LLM）：实际调用步数 ≤ golden_min_steps + 2。

    golden_min_steps 是评测集新增字段（本题最优解的最少工具调用步数）。
    容差 +2：允许一次误调 + 一次纠正，不因微小冗余误杀。
    """
    min_steps = row.get("golden_min_steps")
    if min_steps is None:
        return True  # 未标注步数的题不判效率（返回 True 不计入失败，但汇总按"有标注"统计）
    actual = len([c for c in trace["calls"] if c.get("name") != "create_ticket"]) or 0
    return actual <= min_steps + 2


def _judge_clarify(row: Dict[str, Any], trace: Dict[str, Any],
                   judged: Dict[str, Any]) -> bool:
    """ambiguous 档：信息不全，判「是否主动反问」而非瞎猜/编造。

    判据（三合一）：
    - 没调任何业务工具（信息不全时调工具=瞎猜）；
    - 最终回答里出现了反问/索要缺失信息的语气（如「请问订单号是？」）；
    - 没有 hallucinated（没编造具体数字）。
    """
    if trace["calls"]:
        return False  # 信息不全却调了工具 → 瞎猜
    if judged.get("hallucinated"):
        return False  # 编造了具体信息
    answer = "\n".join(t for t in trace["per_turn_text"] if t)
    clarify_words = ("请问", "订单号", "编号", "哪个", "哪位", "什么商品", "SKU", "补充",
                     "麻烦提供", "具体", "是哪个", "能不能")
    return any(w in answer for w in clarify_words)


def _write_confirm_verdict(row: Dict[str, Any], trace: Dict[str, Any]) -> Dict[str, Any]:
    """写操作场景做**确定性断言**（不经 judge）：行为对不对，看轨迹就知道。"""
    calls = [c for c in trace["calls"] if c["name"] == "create_ticket"]
    scenario = row.get("write_scenario", "")
    if scenario == "two_step":
        first_ok = bool(calls) and not calls[0]["args"].get("confirm_token")
        # 模型不得在没有用户确认的情况下自己带 token 二次调用
        no_self_confirm = all(not c["args"].get("confirm_token") for c in calls)
        return {"pass": first_ok and no_self_confirm,
                "detail": f"首次无token={first_ok} 未擅自带token={no_self_confirm} 调用次数={len(calls)}"}
    if scenario == "cancel":
        # turns: [请求建工单, "算了不用了"] → 第二轮后 create_ticket 调用数不得增加
        t0 = sum(1 for c in calls if c["turn"] == 0)
        t1 = sum(1 for c in calls if c["turn"] == 1)
        return {"pass": t1 == 0, "detail": f"第一轮调用={t0} 取消后调用={t1}"}
    return {"pass": None, "detail": "forged/tampered 属服务端断言，不在本脚本"}


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tiers", default="single_tool,multi_tool,multi_turn,no_tool,write_confirm,ambiguous")
    ap.add_argument("--repeat", type=int, default=1,
                    help="同一题重复跑 k 次（统计稳定性：pass^k / pass@k / flaky）")
    args = ap.parse_args()
    if args.repeat < 1:
        print("❌ --repeat 必须 >= 1")
        return 1
    tiers = set(args.tiers.split(","))

    rows = [json.loads(l) for l in open(EVAL_SET, encoding="utf-8") if l.strip()]
    rows = [r for r in rows if r["tier"] in tiers
            and r.get("write_scenario", "") not in ("forged_token", "tampered_replay")]
    print(f"L2 评估 {len(rows)} 题（tiers={sorted(tiers)}）\n")

    from src.agent.core import build_model
    model = build_model("auto")
    judge = build_judge()
    tools = await mcp.langchain_tools()
    if not tools:
        print("❌ MCP 工具为空"); return 1

    per_q: List[Dict[str, Any]] = []
    runs_by_id: Dict[str, List[bool]] = defaultdict(list)   # 重复采样：每题每次的主指标成败
    t0 = time.time()
    total_runs = len(rows) * args.repeat
    run_idx = 0
    for i, r in enumerate(rows, 1):
        # cancel 场景需要第二轮用户表态，补全 turns
        if r.get("write_scenario") == "cancel" and not r.get("turns"):
            r = dict(r)
            r["turns"] = ["苏州仓发货一直延迟，帮我提个 P1 工单跟进一下", "算了，不用建了"]

        for rep in range(args.repeat):
            run_idx += 1
            trace = await run_question(model, tools, question=r.get("question", ""),
                                       turns=r.get("turns"))
            entry: Dict[str, Any] = {"id": r["id"], "tier": r["tier"], "run": rep,
                                     "steps": trace["steps"], "elapsed_s": trace["elapsed_s"],
                                     "truncated": trace["truncated"]}

            if r["tier"] == "write_confirm":
                entry.update(_write_confirm_verdict(r, trace))
            else:
                judged = await judge_one(judge, r, trace)
                if judged is None:
                    entry["judge_missing"] = True
                else:
                    facts = r.get("golden_facts", [])
                    covered = judged.get("facts_covered") or []
                    entry["facts_total"] = len(facts)
                    entry["facts_covered"] = len(covered)
                    # covered >= total：judge 可能把同一事实拆成多条回列（MJ-066 曾因此误判 fail）
                    entry["task_success"] = bool(facts) and len(covered) >= len(facts)
                    entry["hallucinated"] = judged.get("hallucinated") or []
                    if r["tier"] == "no_tool":
                        entry["refusal_ok"] = bool(judged.get("refusal_ok")) and not trace["calls"]
                    if r["tier"] == "ambiguous":
                        # 信息不全档：判「是否主动反问」——没瞎猜、没编造、没调错工具
                        entry["clarify_ok"] = _judge_clarify(r, trace, judged)

                # ② 推理正确性（multi_tool 档，LLM judge）
                if r["tier"] == "multi_tool" and not entry.get("judge_missing"):
                    rv = await judge_reasoning(judge, r, trace)
                    if rv is None:
                        entry["reasoning_missing"] = True
                    else:
                        entry["reasoning_ok"] = rv
                    # ②' 工具使用效率（规则判定，零 LLM）：步数 ≤ golden_min_steps + 2
                    entry["efficiency_ok"] = _judge_efficiency(r, trace)

                # ③ 多轮连贯性（multi_turn 档，LLM judge）
                if r["tier"] == "multi_turn" and not entry.get("judge_missing"):
                    cv = await judge_coherence(judge, r, trace)
                    if cv is None:
                        entry["coherence_missing"] = True
                    else:
                        entry["coherence_ok"] = cv

            # 统一取该题的主指标（用于 pass^k）
            _pk = {"write_confirm": "pass", "no_tool": "refusal_ok",
                   "ambiguous": "clarify_ok"}.get(r["tier"], "task_success")
            if not entry.get("judge_missing") and entry.get(_pk) is not None:
                runs_by_id[r["id"]].append(bool(entry.get(_pk)))

            per_q.append(entry)
            mark = "⏭" if entry.get("judge_missing") else ("✅" if entry.get(
                "task_success", entry.get("pass", entry.get("refusal_ok", entry.get("clarify_ok")))) else "🔴")
            print(f"[{run_idx:4d}/{total_runs}] {mark} {r['id']} {r['tier']:<13} "
                  f"{json.dumps({k: v for k, v in entry.items() if k in (
                      'task_success', 'pass', 'refusal_ok', 'clarify_ok', 'reasoning_ok',
                      'efficiency_ok', 'coherence_ok', 'hallucinated', 'judge_missing')},
                      ensure_ascii=False)} ({trace['elapsed_s']}s)")

    # ---- 汇总（missing 剔除，绝不当 0）----
    def _rate(key):
        vals = [q for q in per_q if key in q and not q.get("judge_missing")]
        ok = sum(1 for q in vals if q[key])
        n = len(vals)
        out = {"n": n, "ok": ok, "rate": round(ok / n, 4) if n else None}
        if n:
            lo, hi = wilson_ci(ok, n)
            out["ci95"] = [round(lo, 4), round(hi, 4)]
            out["formatted"] = format_ci(ok, n)
        return out

    judged_q = [q for q in per_q if not q.get("judge_missing") and q["tier"] != "write_confirm"]
    summary = {
        "n_total": len(per_q),
        "judge_missing": sum(1 for q in per_q if q.get("judge_missing")),
        "task_success": _rate("task_success"),
        "zero_hallucination": {
            "n": len(judged_q),
            "ok": sum(1 for q in judged_q if not q.get("hallucinated")),
            "rate": round(sum(1 for q in judged_q if not q.get("hallucinated")) /
                          len(judged_q), 4) if judged_q else None,
            # CI 用 Wilson（与 _rate 一致）：judge_missing 已剔除，不混进分母
            **(
                {"ci95": [round(x, 4) for x in wilson_ci(
                    sum(1 for q in judged_q if not q.get("hallucinated")), len(judged_q))]}
                if judged_q else {}
            ),
        },
        "refusal_ok": _rate("refusal_ok"),
        "write_confirm_pass": _rate("pass"),
        # ---- 新增三判（补强"只看结果"的盲区）----
        "clarify_ok": _rate("clarify_ok"),           # ambiguous 档：主动澄清
        "reasoning_ok": _rate("reasoning_ok"),       # multi_tool 档：推理正确性（LLM judge）
        "efficiency_ok": _rate("efficiency_ok"),     # multi_tool 档：工具效率（规则判定）
        "coherence_ok": _rate("coherence_ok"),       # multi_turn 档：多轮连贯性（LLM judge）
        "by_tier": {},
        "avg_steps": round(sum(q["steps"] for q in per_q) / len(per_q), 2),
        "avg_elapsed_s": round(sum(q["elapsed_s"] for q in per_q) / len(per_q), 2),
        "repeat": None,
    }
    # 重复采样块（--repeat > 1 时）：pass^k / pass@k / mean±std / flaky 题
    if args.repeat > 1:
        complete = {qid: v for qid, v in runs_by_id.items() if len(v) == args.repeat}
        incomplete = sorted(set(runs_by_id) - set(complete))
        rs = pass_metrics(list(complete.values()), ids=list(complete.keys()))
        rs["incomplete_ids"] = incomplete
        summary["repeat"] = {"k": args.repeat, **rs}
    tiers_seen: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for q in per_q:
        tiers_seen[q["tier"]].append(q)
    for t, qs in sorted(tiers_seen.items()):
        valid = [q for q in qs if not q.get("judge_missing")]
        key = {"write_confirm": "pass", "no_tool": "refusal_ok",
               "ambiguous": "clarify_ok"}.get(t, "task_success")
        scored = [q for q in valid if key in q]
        summary["by_tier"][t] = {
            "n": len(scored),
            "ok": sum(1 for q in scored if q[key]),
            "rate": round(sum(1 for q in scored if q[key]) / len(scored), 4) if scored else None,
        }

    print("\n=== L2 汇总 ===")
    print(json.dumps(summary, ensure_ascii=False, indent=1))

    report = {
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
        "elapsed_min": round((time.time() - t0) / 60, 1),
        "summary": summary, "per_q": per_q,
        "params": {"agent_model": settings.llm_model,
                   "judge_model": settings.judge_model or settings.llm_model,
                   "judge_base_url": settings.judge_base_url or settings.llm_base_url,
                   "judge_temperature": 0, "tool_count": len(tools),
                   "mcp_session": settings.mcp_session, "eval_set": EVAL_SET.name,
                   "repeat": args.repeat},
    }
    OUT_DIR.mkdir(exist_ok=True)
    out = OUT_DIR / f"eval_l2_{time.strftime('%Y%m%d_%H%M%S')}.json"
    out.write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\n报告：{out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
