# -*- coding: utf-8 -*-
"""基线对比：对比两次评测报告的指标差异（before/after）。

这是「可持续优化」的关键——每次改代码后跑一次评测，用本脚本对比前后基线，
让「有没有变好」变成数字，而不是「我感觉变好了」。

用法：
    python scripts/benchmark/compare.py <旧基线.json> <新基线.json>

输出：各数值指标的 before → after（Δ 差值），以及 per_case 里变化最大的条目。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


def _nums(d: dict, prefix: str = "") -> dict:
    """递归收集数值型字段（跳过 timestamp / per_case 等非指标字段）。"""
    out = {}
    for k, v in d.items():
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            key = f"{prefix}.{k}" if prefix else k
            if k not in ("k", "cases"):  # 配置项不参与对比
                out[key] = v
        elif isinstance(v, dict) and k != "per_case":
            out.update(_nums(v, prefix=k))
    return out


def _per_case_compare(old: list, new: list) -> list:
    """对比 per_case 里 recall 变化最大的条目。"""
    if not old or not new:
        return []
    by_query = {}
    for c in old:
        by_query.setdefault(c.get("query", ""), {})["old"] = c.get("recall@k", 0)
    for c in new:
        by_query.setdefault(c.get("query", ""), {})["new"] = c.get("recall@k", 0)
    diffs = []
    for q, v in by_query.items():
        o, n = v.get("old", 0), v.get("new", 0)
        diffs.append((abs(n - o), q, o, n))
    diffs.sort(reverse=True)
    return diffs


def main() -> int:
    ap = argparse.ArgumentParser(description="基线对比")
    ap.add_argument("old", help="旧基线 JSON")
    ap.add_argument("new", help="新基线 JSON")
    args = ap.parse_args()

    old = json.loads(Path(args.old).read_text(encoding="utf-8"))
    new = json.loads(Path(args.new).read_text(encoding="utf-8"))

    old_nums = _nums(old)
    new_nums = _nums(new)

    print("=== 指标对比（旧 → 新，Δ）===")
    keys = sorted(set(old_nums) | set(new_nums))
    for k in keys:
        o, n = old_nums.get(k), new_nums.get(k)
        if o is None or n is None:
            print(f"  {k}: 仅一方有（旧={o} 新={n}）")
            continue
        delta = n - o
        mark = "↑" if delta > 0 else ("↓" if delta < 0 else "=")
        print(f"  {k}: {o:.4f} → {n:.4f}  {mark}{abs(delta):.4f}")

    diffs = _per_case_compare(old.get("per_case", []), new.get("per_case", []))
    if diffs:
        print("\n=== per_case 变化最大 ===")
        for _, q, o, n in diffs[:5]:
            print(f"  {q}: {o:.3f} → {n:.3f}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
