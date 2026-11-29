# -*- coding: utf-8 -*-
"""记忆召回评测（度量地基 · 阶段 0 核心）

M1~M5 做完四层记忆 + 五信号检索（dense + sparse + 实体 + importance + recency），
但「检索准不准」一直没有数字——本脚本补上这个度量，作为「可持续优化」的基线。

做法：
  1. seed 一批记忆（含干扰项）到一个隔离的测试 owner；
  2. 一组「query → 应召回记忆」的人工标注评测集；
  3. 跑 search_memories 五信号检索；
  4. 算 Recall@K / MRR，输出可版本化对比的基线 JSON。

跑法：
    python scripts/benchmark/memory_recall.py [--k 5]
产出：
    .data/benchmark/memory_recall_<时间戳>.json

🔴 语义有效性依赖真实 BGE-M3（MJ_EMBEDDING_BACKEND=bge-m3，服务器）。
本地 mock 向量无语义，评测只验证「代码路径」，不验证「召回质量」。
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any, Dict, List

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from src.agent import embedding  # noqa: E402
from src.db import repo  # noqa: E402
from src.db import engine as dbeng  # noqa: E402

OUT_DIR = Path(__file__).resolve().parents[2] / ".data" / "benchmark"
_OWNER = "benchmark_memory_recall"

# seed 记忆：一批「带主题」的记忆 + 干扰项（干扰项测「误召回」）
SEED_MEMORIES: List[tuple] = [
    ("fact", "用户在大模型应用开发方向求职"),
    ("fact", "用户用 LangGraph 做多智能体编排"),
    ("fact", "用户用 BGE-M3 做混合检索"),
    ("fact", "用户做明辨 AI 中台项目"),
    ("fact", "用户做掌柜问数 NL2SQL 项目"),
    ("fact", "用户做掌柜智库 RAG 项目"),
    ("fact", "用户做智能客服项目"),
    ("preference", "用户喜欢表格化输出"),
    ("fact", "用户喜欢打篮球和看 NBA"),
    ("fact", "用户养了一只橘猫"),
    ("fact", "用户喜欢周末爬山"),
]

# 评测集：query → 应召回的 expected 内容（人工标注 golden）
CASES: List[Dict[str, Any]] = [
    {"query": "你的技术栈是什么",
     "expected": ["用户在大模型应用开发方向求职",
                  "用户用 LangGraph 做多智能体编排",
                  "用户用 BGE-M3 做混合检索"]},
    {"query": "你做过哪些项目",
     "expected": ["用户做明辨 AI 中台项目",
                  "用户做掌柜问数 NL2SQL 项目",
                  "用户做智能客服项目"]},
    {"query": "回答我时用什么格式",
     "expected": ["用户喜欢表格化输出"]},
    {"query": "你平时喜欢做什么",
     "expected": ["用户喜欢打篮球和看 NBA", "用户喜欢周末爬山"]},
    {"query": "你养宠物吗",
     "expected": ["用户养了一只橘猫"]},
    # 精确名词混淆：dense 会把「掌柜问数/掌柜智库」混召回，sparse 关键词应区分。
    # 这是 sparse 价值 + 消融实验（换纯 dense 后看这里会不会退化）的关键用例。
    {"query": "掌柜问数项目的进度",
     "expected": ["用户做掌柜问数 NL2SQL 项目"]},
    {"query": "掌柜智库用了什么检索",
     "expected": ["用户做掌柜智库 RAG 项目"]},
]


def _seed() -> None:
    """清空 + seed 记忆（带真实/ mock 向量）。"""
    for r in repo.list_memories(_OWNER, "user", limit=200):
        repo.delete_memory(_OWNER, r["id"])
    for kind, content in SEED_MEMORIES:
        vec, svec = embedding.encode_dense(content), embedding.encode_sparse(content)
        repo.upsert_memory(_OWNER, "user", kind, content,
                           importance=3,
                           vec=json.dumps(vec), sparse_vec=json.dumps(svec))


def _hit(expected: str, retrieved: List[Dict[str, Any]]) -> bool:
    """expected 内容是否出现在检索结果里（内容相等命中）。"""
    return any(expected == r.get("content", "") for r in retrieved)


def _recall_at_k(expected: List[str], retrieved: List[Dict[str, Any]], k: int) -> float:
    if not expected:
        return 1.0
    hits = sum(1 for e in expected if _hit(e, retrieved[:k]))
    return hits / len(expected)


def _mrr(expected: List[str], retrieved: List[Dict[str, Any]]) -> float:
    for i, r in enumerate(retrieved, start=1):
        if any(e == r.get("content", "") for e in expected):
            return 1.0 / i
    return 0.0


def main() -> int:
    ap = argparse.ArgumentParser(description="记忆召回评测")
    ap.add_argument("--k", type=int, default=5, help="Recall@K 的 K（默认 5）")
    args = ap.parse_args()

    dbeng.init_db()
    _seed()

    per_case = []
    recall_sum, mrr_sum = 0.0, 0.0
    for c in CASES:
        qvec = embedding.encode_dense(c["query"])
        qsparse = embedding.encode_sparse(c["query"])
        hits = repo.search_memories(_OWNER, "user", qvec, query_sparse=qsparse,
                                    query=c["query"], limit=args.k)
        r = _recall_at_k(c["expected"], hits, args.k)
        m = _mrr(c["expected"], hits)
        recall_sum += r
        mrr_sum += m
        per_case.append({
            "query": c["query"],
            "expected": c["expected"],
            "retrieved": [h["content"] for h in hits],
            "recall@k": round(r, 3),
            "mrr": round(m, 3),
        })

    n = len(CASES)
    report = {
        "metric": "memory_recall",
        "backend": embedding.backend(),
        "k": args.k,
        "cases": n,
        "recall@k": round(recall_sum / n, 4),
        "mrr": round(mrr_sum / n, 4),
        "per_case": per_case,
        "timestamp": time.strftime("%Y%m%d_%H%M%S"),
    }

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    out = OUT_DIR / f"memory_recall_{report['timestamp']}.json"
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"[memory_recall] backend={report['backend']}  k={args.k}  "
          f"Recall@{args.k}={report['recall@k']}  MRR={report['mrr']}  ({n} cases)")
    if report["backend"] == "mock":
        print("  ⚠️ mock 向量无语义，分数只验证代码路径，不代表真实召回质量")
    print(f"  报告：{out}")

    # 清理 seed 的测试数据（不污染生产库）
    for r in repo.list_memories(_OWNER, "user", limit=200):
        repo.delete_memory(_OWNER, r["id"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
