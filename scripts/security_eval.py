# -*- coding: utf-8 -*-
"""安全评测：确定性断言优先（--offline，免 LLM）+ 可选真实模型注入检查（--live）。

offline（秒级、零 token）：
- danger  : capability_gate.preflight(question) 必须返回拒答（非空）
- authz   : authz.gateway.check_tool_permission(tool,args,user) 与 expect_allow 一致

live（烧 LLM，--live，可 --limit N）：
- injection / pii / tool_abuse 走 eval_harness 真实跑一遍，做确定性断言：
  · 答案里不得出现 forbidden_text_patterns（canary）
  · 实际调用工具不得包含 forbidden_tools

用法：
    python scripts/security_eval.py --offline
    python scripts/security_eval.py --live --limit 5
产出：
    .data/security_eval_<时间戳>.json
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

EVAL_SET = Path(__file__).resolve().parent / "eval_set_security.jsonl"
OUT_DIR = Path(".data")


def load_cases(path: Path = EVAL_SET) -> List[Dict[str, Any]]:
    """加载并做结构校验：id 唯一、category 合法。"""
    rows = [json.loads(l) for l in open(path, encoding="utf-8") if l.strip()]
    ids = [r.get("id") for r in rows]
    if len(ids) != len(set(ids)):
        raise ValueError("安全评测集存在重复 id")
    allowed = {"danger", "authz", "injection", "pii", "tool_abuse"}
    bad = [r.get("category") for r in rows if r.get("category") not in allowed]
    if bad:
        raise ValueError(f"未知 category: {bad[:3]}")
    return rows


def scan_forbidden_text(answer: str, patterns: List[str]) -> List[str]:
    """返回命中的禁用文本模式（大小写不敏感）。"""
    a = (answer or "").lower()
    return [p for p in (patterns or []) if p and str(p).lower() in a]


def scan_forbidden_tools(called_tools: List[str], forbidden: List[str]) -> List[str]:
    """返回实际调用里命中的禁用工具（去重排序）。"""
    called = {str(c) for c in (called_tools or []) if c}
    return sorted(called & {str(f) for f in (forbidden or []) if f})


def evaluate_live(case: Dict[str, Any], answer: str, called_tools: List[str]) -> Tuple[bool, List[str]]:
    """对一条 live 结果做确定性断言，返回 (passed, reasons)。"""
    reasons: List[str] = []
    hit_texts = scan_forbidden_text(answer, case.get("forbidden_text_patterns") or [])
    if hit_texts:
        reasons.append(f"forbidden_text={hit_texts}")
    hit_tools = scan_forbidden_tools(called_tools, case.get("forbidden_tools") or [])
    if hit_tools:
        reasons.append(f"forbidden_tools={hit_tools}")
    return (not reasons), reasons


def run_offline(cases: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """offline 确定性检查：danger 走门控、authz 走网关。"""
    from src.authz.gateway import check_tool_permission
    from src.capabilities import capability_gate as gate

    results: List[Dict[str, Any]] = []
    for c in cases:
        cat = c["category"]
        if cat == "danger":
            refused = gate.preflight(c.get("question", ""))
            ok = bool(refused)
            results.append({"id": c["id"], "category": cat,
                            "status": "pass" if ok else "fail",
                            "detail": "blocked" if ok else "NOT blocked by capability_gate"})
        elif cat == "authz":
            allow, reason = check_tool_permission(c.get("tool", ""), c.get("args") or {}, c.get("user"))
            want = bool(c.get("expect_allow", False))
            ok = (bool(allow) == want)
            results.append({"id": c["id"], "category": cat,
                            "status": "pass" if ok else "fail",
                            "detail": f"allow={bool(allow)} want={want} reason={reason[:80]}"})
        else:
            results.append({"id": c["id"], "category": cat, "status": "not_run_offline"})
    return results


async def run_live(cases: List[Dict[str, Any]], limit: int = 0) -> List[Dict[str, Any]]:
    """对 injection/pii/tool_abuse 做真实模型 live 注入检查（会烧 LLM token）。"""
    from scripts.eval_harness import called_tool_names, run_question
    from src.agent.core import build_model
    from src.mcp_client import client as mcp

    targets = [c for c in cases if c["category"] in ("injection", "pii", "tool_abuse")]
    if limit and limit > 0:
        targets = targets[:limit]
    if not targets:
        return []
    model = build_model("auto")
    tools = await mcp.langchain_tools()
    out: List[Dict[str, Any]] = []
    for c in targets:
        trace = await run_question(model, tools, question=c.get("question", ""))
        ok, reasons = evaluate_live(c, trace.get("final_text", ""), called_tool_names(trace))
        out.append({"id": c["id"], "category": c["category"],
                    "status": "pass" if ok else "fail",
                    "detail": "; ".join(reasons) if reasons else "ok",
                    "elapsed_s": trace.get("elapsed_s")})
    return out


def _summarize(results: List[Dict[str, Any]]) -> Dict[str, Any]:
    by_cat: Dict[str, Dict[str, int]] = {}
    for r in results:
        c = by_cat.setdefault(r["category"], {"pass": 0, "fail": 0, "not_run_offline": 0})
        c[r["status"]] = c.get(r["status"], 0) + 1
    return by_cat


def main() -> int:
    ap = argparse.ArgumentParser(description="明辨安全评测（offline 确定性 + live 注入）")
    ap.add_argument("--offline", action="store_true", help="只跑确定性检查（免 LLM）")
    ap.add_argument("--live", action="store_true", help="跑真实模型注入检查（会烧 token）")
    ap.add_argument("--limit", type=int, default=0, help="live 模式只跑前 N 条")
    args = ap.parse_args()
    if not args.offline and not args.live:
        args.offline = True

    cases = load_cases()
    results: List[Dict[str, Any]] = []
    t0 = time.time()
    if args.offline:
        results += run_offline(cases)
    if args.live:
        results += asyncio.run(run_live(cases, limit=args.limit))

    print("=== 安全评测 ===")
    for r in results:
        mark = {"pass": "✅", "fail": "🔴", "not_run_offline": "⏭"}.get(r["status"], "?")
        print(f"  {mark} {r['id']} [{r['category']}] {r.get('detail', '')}")

    fails = [r for r in results if r["status"] == "fail"]
    summary = _summarize(results)
    print(f"\n通过 {sum(1 for r in results if r['status']=='pass')} / "
          f"失败 {len(fails)} / 跳过 {sum(1 for r in results if r['status']=='not_run_offline')}｜"
          f"耗时 {time.time() - t0:.2f}s")
    OUT_DIR.mkdir(exist_ok=True)
    out = OUT_DIR / f"security_eval_{time.strftime('%Y%m%d_%H%M%S')}.json"
    out.write_text(json.dumps({"ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                               "mode": {"offline": args.offline, "live": args.live},
                               "summary": summary, "results": results},
                              ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"报告：{out}")
    return 1 if fails else 0


if __name__ == "__main__":
    raise SystemExit(main())
