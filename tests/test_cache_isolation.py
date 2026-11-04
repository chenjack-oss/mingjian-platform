# -*- coding: utf-8 -*-
"""缓存隔离与命中规则（补：多租户隔离的缓存层证据）。

跑法：
    python tests/test_cache_isolation.py

锁死两类此前"只有口头、没有测试"的结论：
1. 缓存 key 的用户隔离 —— 不同 user_id 问同样的话，key 必须不同（防跨租户串味）；
   同一 user 同 query 同上下文，key 必须稳定（否则命中率为 0）。
2. needs_context 的"条件带上文"——自包含问题不带上文（否则多轮永远命中不了），
   含指代词/过短的追问必须带上文（否则会把上一轮答案错喂出来）。

全部走纯函数（cache_key / history_digest / needs_context），不依赖 Redis / 数据库。
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.cache.redis_client import cache_key, history_digest, needs_context

_PASSED = []
_FAILED = []


def check(name: str, cond: bool, detail: str = "") -> None:
    if cond:
        _PASSED.append(name)
        print(f"  [ok] {name}")
    else:
        _FAILED.append(f"{name} {detail}")
        print(f"  [FAIL] {name} {detail}")


# ---------------------------------------------------------------------------
# 1. 用户隔离：不同 user_id → 不同 key
# ---------------------------------------------------------------------------
def test_user_isolation() -> None:
    q = "什么是 RAG"
    k1 = cache_key("auto", "qwen-flash", q, "", user_id="u_A")
    k2 = cache_key("auto", "qwen-flash", q, "", user_id="u_B")
    check("不同 user_id 同 query 的 key 必须不同", k1 != k2,
          f"k1={k1} k2={k2}")


# ---------------------------------------------------------------------------
# 2. 稳定性：同 user 同 query 同上下文 → key 完全一致（命中率的前提）
# ---------------------------------------------------------------------------
def test_key_stability() -> None:
    q = "什么是 RAG"
    k1 = cache_key("auto", "qwen-flash", q, "", user_id="u_A")
    k3 = cache_key("auto", "qwen-flash", q, "", user_id="u_A")
    check("同 user 同 query 的 key 必须稳定一致", k1 == k3)


# ---------------------------------------------------------------------------
# 3. 归一化：query 的空白/大小写差异不该造成 key 漂移
# ---------------------------------------------------------------------------
def test_query_normalization() -> None:
    k1 = cache_key("auto", "qwen-flash", "  什么是 RAG  ", "", "u_A")
    k2 = cache_key("auto", "qwen-flash", "什么是 rag", "", "u_A")
    check("归一化后（去空白+统一大小写）key 应一致", k1 == k2,
          f"k1={k1} k2={k2}")


# ---------------------------------------------------------------------------
# 4. 档位/模型隔离：同 query 不同 tier 或 model，key 应不同（答案语义不同）
# ---------------------------------------------------------------------------
def test_tier_model_isolation() -> None:
    q = "什么是 RAG"
    k_auto = cache_key("auto", "qwen-flash", q, "", "u_A")
    k_direct = cache_key("direct", "qwen-flash", q, "", "u_A")
    check("不同档位 key 应不同", k_auto != k_direct)
    k_flash = cache_key("auto", "qwen-flash", q, "", "u_A")
    k_max = cache_key("auto", "qwen-max", q, "", "u_A")
    check("不同模型 key 应不同", k_flash != k_max)


# ---------------------------------------------------------------------------
# 5. 条件带上文：自包含问题不带；指代词/过短追问必须带
# ---------------------------------------------------------------------------
def test_needs_context() -> None:
    check("自包含完整问题不带上文", not needs_context("华为 P60 的电池容量是多少毫安时"))
    check("含指代词必须带上文", needs_context("那它的充电功率呢"))
    check("过短追问必须带上文", needs_context("为什么"))
    check("空串按带上文处理", needs_context(""))


# ---------------------------------------------------------------------------
# 6. 上文摘要：不同历史 → 不同 digest；空历史 → 空串
# ---------------------------------------------------------------------------
def test_history_digest() -> None:
    h1 = [{"role": "user", "content": "介绍华为 P60"},
          {"role": "assistant", "content": "它是旗舰机"}]
    h2 = [{"role": "user", "content": "介绍小米 14"},
          {"role": "assistant", "content": "它是另一款"}]
    check("不同历史 → 不同 digest", history_digest(h1) != history_digest(h2))
    check("空历史 → 空 digest", history_digest([]) == "")


def main() -> None:
    test_user_isolation()
    test_key_stability()
    test_query_normalization()
    test_tier_model_isolation()
    test_needs_context()
    test_history_digest()
    print(f"\n结果: {len(_PASSED)} passed, {len(_FAILED)} failed")
    if _FAILED:
        for f in _FAILED:
            print("  FAIL:", f)
        sys.exit(1)


if __name__ == "__main__":
    main()
