# -*- coding: utf-8 -*-
"""缓存命中率天花板测量（回答"语义缓存真实价值接近多少"）。

方法：不用 Redis、不调模型，只用 cache_key 的 key 生成逻辑，模拟一批真实提问，
量"归一化精确匹配"能命中多少。

三类提问场景，各自量化：
1. 完全重复（同一用户连续问两次同一句话）—— 归一化后 key 应一致 → 命中
2. 同义改写（"什么是RAG" vs "RAG是什么"）—— 归一化精确匹配**命中不了**（这不是语义缓存）
3. 多轮追问（带指代词）—— 必须带上文 → 历史一变 key 就变 → 命中不了

结论用于诚实对外口径：这个缓存是"归一化精确缓存"，只对**字面完全重复**的提问有效，
对同义改写、多轮追问命中率为 0。不要对外称"语义缓存"。
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.cache.redis_client import cache_key, history_digest, needs_context


def simulate_hit(query_a: str, query_b: str, history_a=None, history_b=None,
                 user_a="u_A", user_b="u_A", tier="auto", model="qwen-flash") -> bool:
    da = "" if not needs_context(query_a) else history_digest(history_a or [])
    db = "" if not needs_context(query_b) else history_digest(history_b or [])
    return cache_key(tier, model, query_a, da, user_a) == cache_key(tier, model, query_b, db, user_b)


def main() -> None:
    print("=== 场景 1：完全重复（同用户连问两次同句）===")
    q = "华为 P60 的电池容量是多少"
    same = simulate_hit(q, q)
    print(f"  命中: {same}  （{q!r} 两次）")

    print("\n=== 场景 2：同义改写 ===")
    pairs = [
        ("什么是 RAG", "RAG 是什么"),
        ("华为 P60 电池多大", "华为 P60 的电池容量"),
        ("怎么退款", "退款流程是什么"),
    ]
    hit_paraphrase = 0
    for a, b in pairs:
        hit = simulate_hit(a, b)
        hit_paraphrase += 1 if hit else 0
        print(f"  命中: {hit}  {a!r} vs {b!r}")
    print(f"  → 同义改写命中率 {hit_paraphrase}/{len(pairs)}")

    print("\n=== 场景 3：多轮追问（带指代词）===")
    h1 = [{"role": "user", "content": "介绍华为 P60"}, {"role": "assistant", "content": "它是旗舰机"}]
    # 第二轮问"那它的充电功率呢"，历史里多了第一轮的内容 → digest 变
    q1 = "那它的充电功率呢"
    q2 = "那它的充电功率呢"
    hit_followup = simulate_hit(q1, q2, history_a=[], history_b=h1)
    print(f"  命中（第二轮历史已变）: {hit_followup}")

    print("\n=== 结论 ===")
    print("归一化精确缓存只对「字面完全重复 + 自包含 + 同用户」有效；")
    print("对同义改写、多轮追问命中率为 0 —— 这就是它真实价值的边界，")
    print("对外口径应是「归一化精确缓存」，不是「语义缓存」。")


if __name__ == "__main__":
    main()
