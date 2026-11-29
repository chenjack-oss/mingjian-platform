# benchmark 评测（度量地基）

这是明辨「可持续优化」的度量层：把评测固化成可重复跑的脚本 + 版本化基线，
让每次优化都有「before → after」的数字对比，而不是「我感觉变好了」。

## 评测清单

| 脚本 | 测什么 | 指标 |
|---|---|---|
| `memory_recall.py` | 记忆五信号检索准不准 | Recall@K / MRR |
| `compare.py` | 对比两次评测报告 | 各指标 Δ 差值 |

> 明辨已有的 L1/L2/L3、降级 A/B、门控 A/B 评测入口在 `scripts/run_eval.py`
> （`--all` 跑全部层），基线评测在 `scripts/baseline_eval.py`。本目录聚焦
> 「记忆系统」这一块 M1~M5 做完但还没度量的能力。

## 标准流程（可持续优化的核心循环）

```bash
# 1. 跑评测，产出基线（.data/benchmark/memory_recall_<时间戳>.json）
python scripts/benchmark/memory_recall.py --k 5

# 2. 改代码（比如调检索权重、加信号）

# 3. 再跑一次，产出新基线
python scripts/benchmark/memory_recall.py --k 5

# 4. 对比 before → after
python scripts/benchmark/compare.py .data/benchmark/memory_recall_旧.json .data/benchmark/memory_recall_新.json
```

## 关键约定

- 🔴 **语义有效性依赖真实 BGE-M3**（服务器 `MJ_EMBEDDING_BACKEND=bge-m3`）。
  本地 mock 向量无语义，只验证「代码路径」，不代表「召回质量」。
- 评测用**隔离的测试 owner**（`benchmark_memory_recall`），跑完自动清理，不污染生产库。
- 评测报告落在 `.data/benchmark/`（gitignore），基线要**留档对比**，不要依赖 git 追溯。
