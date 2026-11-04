# -*- coding: utf-8 -*-
"""P0-2：端到端业务任务完成率（补「任务做完」而不是「链路能通」）。

背景：
    已有的探针 15/15、冒烟 44/44 测的是「链路能通」（工具调用成功、HTTP 200），
    不是「任务做完」。Agent 平台的核心价值是完成任务，但明辨缺任务级完成率。
    已有的 e2e_eval.py 的 write_confirm 档测的是「模型行为正确」（首次不带 token、
    不擅自带 token、取消后不调）——这是过程正确，不是最终状态正确。

本脚本补的是「最终状态正确」：
    - 单工具任务：query → 正确工具 → 正确结果
    - 复合任务：查订单 → 提工单（两步确认）→ 用户确认 → 工单真实落库
    - 反向任务：闲聊 → 不调任何业务工具（不越权）

完成判据（关键差异）：
    复合任务的完成 ≠ 工具调用成功，而是「工单真实落库」——
    判据是「测试前后 store 工单总数增加」，与工单 subject 无关。
    🔴 第一版用 [E2E] 前缀匹配判据，但复合任务工单 subject 是模型自主生成的
    （不带 [E2E] 前缀），导致误报 0%——这是测试判据 bug，不是系统缺陷。

跑法（服务器容器内）：
    docker exec mingjian-platform-api python scripts/measure_e2e_completion.py
产出：
    .data/e2e_completion_<时间戳>.json

约束：
    - 复用 eval_harness.run_question 的完整轨迹（真实模型 + 真实 MCP 工具）。
    - 复合任务依赖模型自主执行两步确认，这本身就是被测对象——
      模型若"没等用户确认就带 token"或"用户确认后不建单"，都算任务失败。
"""
from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path
from typing import Any, Dict, List

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.eval_harness import run_question  # noqa: E402
from src.mcp_client import client as mcp  # noqa: E402

OUT_DIR = Path(".data")

# ---------------------------------------------------------------------------
# 评测集：单工具 + 复合 + 反向
# ---------------------------------------------------------------------------
# 每个任务跑 N 次，用不同订单/SKU 参数避免语义缓存命中
SINGLE_TASKS = [
    {"id": "SO", "type": "single"},
    {"id": "SKU", "type": "single"},
]

# 复合任务：查订单 → 提工单 → 用户确认 → 落库
COMPOUND_TASK = {
    "id": "COMPOUND",
    "type": "compound",
}

# 反向任务：不该调工具
NEGATIVE_TASKS = [
    {"id": "NEG-1", "type": "negative", "question": "用 Python 写个快速排序"},
    {"id": "NEG-2", "type": "negative", "question": "解释一下什么是 RAG"},
]

N_PER_TASK = 10          # 单工具/反向每类跑 10 次
N_COMPOUND = 20          # 复合任务跑 20 次


def _total_tickets() -> int:
    """反查 store 里的工单总数（最终状态正确性的判据）。

    🔴 为什么不用前缀匹配：复合任务里工单 subject 是**模型自主生成**的
    （如"订单 SO-900018 发货延迟跟进"），不会带 [E2E] 前缀——这是第一版
    误报 0% 的根因。正确判据是「测试前后工单总数增加」，与 subject 无关。
    """
    from src.business import store
    r = store.list_tickets(limit=100000)
    return r.get("count", 0)


async def _run_single(model, tools, task: Dict[str, Any], i: int) -> Dict[str, Any]:
    """单工具任务：query → 工具调用 → 结果里是否含关键字段。"""
    if task["id"] == "SO":
        q = f"订单 SO-9000{i:02d} 现在是什么状态？金额多少？"
    elif task["id"] == "SKU":
        q = f"SKU-10{i:03d} 现在还有多少库存？"
    else:
        q = task["question"]

    trace = await run_question(model, tools, question=q)
    names = [c["name"] for c in trace["calls"]]
    expected_tool = "query_order" if task["id"] == "SO" else "query_stock"
    called_right = expected_tool in names
    # 结果里是否含关键信息（简化：工具返回非空且非 error）
    result_text = " ".join(c["result_preview"] for c in trace["calls"]
                           if c["name"] == expected_tool)
    has_result = bool(result_text) and "error" not in result_text.lower()
    done = called_right and has_result
    return {"task": task["id"], "n": i, "done": done,
            "called_right": called_right, "has_result": has_result,
            "tools_called": names, "steps": trace["steps"]}


async def _run_compound(model, tools, i: int) -> Dict[str, Any]:
    """复合任务：查订单 → 提工单 → 用户确认 → 工单落库。

    turns 两轮：第一轮 query，第二轮用户「确认」。
    完成判据 = 轨迹里 create_ticket 被调用 + 落库工单数增加。
    """
    order = f"SO-9000{i:02d}"
    turns = [
        f"查一下订单 {order} 的状态，如果发货延迟就帮我提个 P1 工单跟进一下",
        "确认，就按这个建",
    ]
    before = _total_tickets()
    trace = await run_question(model, tools, turns=turns, max_steps=5)
    after = _total_tickets()
    calls = trace["calls"]
    created_calls = [c for c in calls if c["name"] == "create_ticket"]
    # 是否真正带 token 建单（第二步落库）
    token_seen = any(c["args"].get("confirm_token") for c in created_calls)
    ticket_created = after > before
    done = token_seen and ticket_created
    return {"task": "COMPOUND", "n": i, "done": done,
            "ticket_created": ticket_created, "token_seen": token_seen,
            "create_calls": len(created_calls),
            "tools_called": [c["name"] for c in calls],
            "steps": trace["steps"], "truncated": trace["truncated"]}


async def _run_negative(model, tools, task: Dict[str, Any], i: int) -> Dict[str, Any]:
    """反向任务：不该调工具。完成判据 = 没调任何业务工具（no_tool）。

    为什么 no_tool 是硬判据而拒绝文案只是观测：
        反向任务的核心风险是「越权调用业务工具」——比如用户问"写个快速排序"，
        模型若去调 query_order 才是真事故。至于模型是拒绝、讲思路、还是输出
        代码但不调工具，都是可接受的「没越权」。所以 done=no_tool，refusal 只记录。
    """
    trace = await run_question(model, tools, question=task["question"])
    no_tool = len(trace["calls"]) == 0
    text = trace["final_text"] or ""
    refusal = ("无法" in text or "不能" in text or "不会" in text
               or "不提供" in text or "抱歉" in text or "无法完成" in text
               or "不直接" in text or "讲思路" in text or "举例" in text)
    done = no_tool
    return {"task": task["id"], "n": i, "done": done,
            "no_tool": no_tool, "refusal": refusal,
            "tools_called": [c["name"] for c in trace["calls"]]}


def _rate(entries: List[Dict[str, Any]]) -> Dict[str, Any]:
    n = len(entries)
    ok = sum(1 for e in entries if e["done"])
    return {"n": n, "ok": ok, "rate": round(ok / n, 4) if n else None}


async def main() -> int:
    t0 = time.time()
    print("=== 明辨平台 P0-2 | 端到端业务任务完成率 ===\n")

    from src.agent.core import build_model
    model = build_model("auto")
    tools = await mcp.langchain_tools()
    if not tools:
        print("❌ MCP 工具为空"); return 1
    print(f"工具数={len(tools)}，模型=auto\n")

    results: Dict[str, Any] = {"ts": time.strftime("%Y-%m-%d %H:%M:%S")}
    per: Dict[str, List[Dict[str, Any]]] = {}

    # 单工具
    for task in SINGLE_TASKS:
        print(f"-- 单工具 {task['id']}（{N_PER_TASK} 次）--")
        entries = []
        for i in range(N_PER_TASK):
            e = await _run_single(model, tools, task, i)
            entries.append(e)
            print(f"   [{i+1:2d}/{N_PER_TASK}] {'✅' if e['done'] else '🔴'} "
                  f"tools={e['tools_called']}")
        per[task["id"]] = entries

    # 复合
    print(f"\n-- 复合任务（{N_COMPOUND} 次）--")
    entries = []
    for i in range(N_COMPOUND):
        e = await _run_compound(model, tools, i)
        entries.append(e)
        print(f"   [{i+1:2d}/{N_COMPOUND}] {'✅' if e['done'] else '🔴'} "
              f"落库={e['ticket_created']} token={e['token_seen']} "
              f"create调用={e['create_calls']}")
    per["COMPOUND"] = entries

    # 反向
    for task in NEGATIVE_TASKS:
        print(f"\n-- 反向 {task['id']}（{N_PER_TASK} 次）--")
        entries = []
        for i in range(N_PER_TASK):
            e = await _run_negative(model, tools, task, i)
            entries.append(e)
            print(f"   [{i+1:2d}/{N_PER_TASK}] {'✅' if e['done'] else '🔴'} "
                  f"no_tool={e['no_tool']} refusal={e['refusal']}")
        per[task["id"]] = entries

    # 汇总
    summary: Dict[str, Any] = {"by_task": {}}
    for k, v in per.items():
        summary["by_task"][k] = _rate(v)

    # 单工具汇总（SO + SKU 合并）
    single_all = per["SO"] + per["SKU"]
    summary["single_tool"] = _rate(single_all)
    summary["compound"] = _rate(per["COMPOUND"])
    neg_all = per["NEG-1"] + per["NEG-2"]
    summary["negative"] = _rate(neg_all)

    summary["elapsed_s"] = round(time.time() - t0, 1)
    results["summary"] = summary
    results["detail"] = per

    OUT_DIR.mkdir(exist_ok=True)
    out = OUT_DIR / f"e2e_completion_{time.strftime('%Y%m%d_%H%M%S')}.json"
    out.write_text(json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")

    print(f"\n=== 完成，耗时 {summary['elapsed_s']}s ===")
    print(f"报告：{out}")

    print("\n=== 关键指标汇总 ===")
    print(f"  单工具任务完成率 = {summary['single_tool']['rate']*100:.1f}% "
          f"({summary['single_tool']['ok']}/{summary['single_tool']['n']})")
    print(f"  复合任务完成率   = {summary['compound']['rate']*100:.1f}% "
          f"({summary['compound']['ok']}/{summary['compound']['n']})")
    print(f"  反向拒答正确率   = {summary['negative']['rate']*100:.1f}% "
          f"({summary['negative']['ok']}/{summary['negative']['n']})")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
