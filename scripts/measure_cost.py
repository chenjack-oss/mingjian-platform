# -*- coding: utf-8 -*-
"""P1-①：端到端单任务成本（token 消耗 + 可选成本换算）。

背景：
    之前只有延迟数字（persistent vs per_call 21.2×），没有成本数字。
    但"per_call vs persistent 省多少 token"是伪命题——两者调同一 MCP 工具、
    不产生 LLM token，省的是延迟和 CPU，不省 token。

本脚本测的是「端到端单任务 token 成本」这个真实命题：
    - 走完整 HTTP 链路（建用户 → 建 session → POST messages），
      因为 token 记账在 session/service 层，直连 MCP 裸调用拿不到 token。
    - 读每次对话返回的 meta.usage（OpenAI 兼容 input_tokens/output_tokens）。
    - 分三类任务：单工具查询 / 复合任务 / 闲聊，各跑 N 次，报 token 分布。

成本换算（诚实边界）：
    token 是客观事实，单价是配置。脚本只报 token；成本用 --input-price /
    --output-price 传入（元/百万 token），不传就不换算、绝不用写死的价编造成本。
    deepseek 官方价 2026-08 起改峰谷定价且频繁调整，写死价格 = 报错数字。

跑法（服务器容器内）：
    docker exec mingjian-platform-api python scripts/measure_cost.py [--input-price 4.5 --output-price 13.5]
    （价格仅示例，跑前查 deepseek 官方价目表确认）
产出：
    .data/cost_<时间戳>.json

约束：
    - 🔴 每个任务独立 session：复用同一 session 会让 input token 随历史轮次单调
      累积（第一版实测 in 从 7690 涨到 11732），污染"单任务冷启动成本"。
    - 🔴 每轮 query 唯一 stamp：同一 stamp 的相同 query 命中语义缓存，测到缓存值
      而非真实 token（第一版 chat 组全 ⏭）。
    - 复合任务走多轮 turns，token 是**整个任务多轮累计**，不是单轮。
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List

OUT_DIR = Path(".data")
BASE = os.getenv("MJ_MEASURE_BASE", "http://127.0.0.1:8000")
ADMIN = os.getenv("MJ_ADMIN_TOKEN", "")

# 每类任务次数
N_SINGLE = 10
N_COMPOUND = 10
N_CHAT = 10


def req(method: str, path: str, body=None, headers=None):
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(
        f"{BASE}{path}", data=data, method=method,
        headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(r, timeout=180) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        return e.code, {"_body": e.read().decode()[:300]}


def _usage_of(meta: Dict[str, Any]) -> Dict[str, int]:
    u = meta.get("usage") or {}
    it = u.get("input_tokens") or u.get("prompt_tokens") or 0
    ot = u.get("output_tokens") or u.get("completion_tokens") or 0
    return {"input_tokens": int(it or 0), "output_tokens": int(ot or 0),
            "total_tokens": int(it or 0) + int(ot or 0)}


def _run_task(H: Dict[str, str], sid: str, task: Dict[str, Any], i: int,
              stamp: str) -> Dict[str, Any]:
    """跑一类任务，返回 token 记录。"""
    if task["id"] == "single":
        q = f"订单 SO-9000{i:02d} 现在是什么状态？金额多少？（成本探针 {stamp}）"
    elif task["id"] == "compound":
        q = f"查一下订单 SO-9000{i:02d} 的状态，如果发货延迟就帮我提个 P1 工单跟进（成本探针 {stamp}）"
    else:  # chat
        q = f"用一句话说明什么是向量检索（成本探针 {stamp}）"

    t0 = time.time()
    st, d = req("POST", f"/v1/sessions/{sid}/messages", {"content": q, "tier": "auto"}, H)
    ms = int((time.time() - t0) * 1000)
    meta = d.get("meta", {}) if st == 200 else {}
    usage = _usage_of(meta)
    return {"task": task["id"], "n": i, "http": st, "ms": ms,
            "cached": meta.get("cached", False), **usage}


def _stat(vals: List[int]) -> Dict[str, Any]:
    if not vals:
        return {"n": 0, "avg": 0, "p50": 0, "min": 0, "max": 0, "sum": 0}
    s = sorted(vals)
    return {"n": len(vals), "avg": round(statistics.mean(vals), 1),
            "p50": round(s[len(s) // 2], 1), "min": min(vals),
            "max": max(vals), "sum": sum(vals)}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--input-price", type=float, default=0.0,
                    help="输入单价（元/百万 token），0=不换算成本")
    ap.add_argument("--output-price", type=float, default=0.0,
                    help="输出单价（元/百万 token），0=不换算成本")
    args = ap.parse_args()

    t0 = time.time()
    print("=== 明辨平台 P1-① | 端到端单任务 token 成本 ===\n")

    if not ADMIN:
        print("❌ 缺 MJ_ADMIN_TOKEN"); return 1

    st, u = req("POST", "/v1/users", {"name": f"probe-cost-{int(time.time())}"},
                {"X-Admin-Token": ADMIN})
    if st != 200:
        print("❌ 建用户失败", st, u); return 1
    H = {"X-API-Key": u["api_key"]}

    tasks = ([{"id": "single"}] * N_SINGLE
             + [{"id": "compound"}] * N_COMPOUND
             + [{"id": "chat"}] * N_CHAT)

    records: List[Dict[str, Any]] = []
    for i, task in enumerate(tasks):
        # 🔴 每个任务新建独立 session + 唯一 stamp：
        #   1. 复用同一 session 会让 input token 随历史轮次单调累积（第一版实测
        #      in 从 7690 涨到 11732），把"单任务冷启动成本"污染成"多轮累积成本"。
        #   2. 同一 stamp 的相同 query 会命中语义缓存（第一版 chat 组全 ⏭），
        #      测到的是缓存值而非真实 token。
        st, s = req("POST", "/v1/sessions", {"title": f"cost-{task['id']}-{i}"}, H)
        if st != 200:
            print(f"❌ 建 session 失败 {st}"); continue
        sid_i = s["session"]["id"]
        stamp_i = f"{int(time.time())}-{i}"
        rec = _run_task(H, sid_i, task, i, stamp_i)
        records.append(rec)
        mark = "✅" if rec["http"] == 200 and not rec["cached"] else "⏭"
        print(f"   [{i+1:2d}/{len(tasks)}] {mark} {rec['task']:<9} "
              f"in={rec['input_tokens']:<6} out={rec['output_tokens']:<6} "
              f"total={rec['total_tokens']:<6} {rec['ms']}ms")

    # 汇总
    summary: Dict[str, Any] = {"by_task": {}}
    for tid in ("single", "compound", "chat"):
        group = [r for r in records if r["task"] == tid]
        summary["by_task"][tid] = {
            "n": len(group),
            "input": _stat([r["input_tokens"] for r in group]),
            "output": _stat([r["output_tokens"] for r in group]),
            "total": _stat([r["total_tokens"] for r in group]),
            "avg_ms": round(statistics.mean([r["ms"] for r in group]), 1),
        }

    # 成本换算（仅当传了单价）
    ip, op = args.input_price, args.output_price
    summary["prices"] = {"input_per_million": ip, "output_per_million": op,
                         "currency": "CNY", "converted": ip > 0 or op > 0}
    if ip > 0 or op > 0:
        for tid, v in summary["by_task"].items():
            per_task_cost = (v["input"]["avg"] * ip + v["output"]["avg"] * op) / 1_000_000
            v["cost_per_task_avg"] = round(per_task_cost, 6)

    summary["elapsed_s"] = round(time.time() - t0, 1)

    OUT_DIR.mkdir(exist_ok=True)
    out = OUT_DIR / f"cost_{time.strftime('%Y%m%d_%H%M%S')}.json"
    out.write_text(json.dumps({"ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                               "summary": summary, "detail": records},
                              ensure_ascii=False, indent=1), encoding="utf-8")

    print(f"\n=== 完成，耗时 {summary['elapsed_s']}s ===")
    print(f"报告：{out}")

    print("\n=== 关键指标汇总（token 是客观值，成本取决于单价）===")
    for tid, label in (("single", "单工具查询"), ("compound", "复合任务"), ("chat", "闲聊")):
        v = summary["by_task"][tid]
        line = (f"  {label:<6} 平均 total={v['total']['avg']} token "
                f"(in {v['input']['avg']} / out {v['output']['avg']})，"
                f"平均 {v['avg_ms']}ms")
        if "cost_per_task_avg" in v:
            line += f"，成本约 ¥{v['cost_per_task_avg']:.4f}/次"
        print(line)
    if not summary["prices"]["converted"]:
        print("  （未传单价，只报客观 token 数；换算需查 deepseek 官方价目表）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
