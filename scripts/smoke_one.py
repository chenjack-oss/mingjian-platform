# -*- coding: utf-8 -*-
"""明辨 L2 冒烟：只跑指定 id 的题，验证 MCP + 模型 + harness 链路。

用法：
    python scripts/smoke_one.py MJ-071                    # 单题
    python scripts/smoke_one.py MJ-071 MJ-069 --off       # 多题，且关掉能力门控

为什么单独写：e2e_eval 只能按 tier 整批跑，冒烟要的是"一条也不多跑"。
"""
import asyncio
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

EVAL_SET = Path(__file__).resolve().parent / "eval_set_agent.jsonl"


async def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    off = "--off" in sys.argv[1:]
    if off:
        os.environ["MJ_CAPABILITY_GATE"] = "0"
    # 环境变量必须在 import 前生效 —— 门控模块是 import 时读开关的
    import importlib
    from src.capabilities import capability_gate as gate
    importlib.reload(gate)
    print(f"门控开关: {gate.ENABLED}")

    from src.agent.core import build_model
    from src.mcp_client import client as mcp
    from scripts.eval_harness import run_question

    rows = {json.loads(l)["id"]: json.loads(l)
            for l in open(EVAL_SET, encoding="utf-8") if l.strip()}
    model = build_model("auto")
    tools = await mcp.langchain_tools()
    print(f"MCP 工具数: {len(tools)}")

    for rid in args:
        r = rows[rid]
        tr = await run_question(model, tools,
                                question=r.get("question", ""),
                                turns=r.get("turns"))
        print(f"\n=== {rid} | tier={r['tier']} | steps={tr['steps']} "
              f"| calls={[c['name'] for c in tr['calls']]}")
        print(f"Q: {r.get('question','')[:60]}")
        print(f"A: {tr['final_text'][:220]}")

    await mcp.shutdown() if hasattr(mcp, "shutdown") else None


if __name__ == "__main__":
    asyncio.run(main())
