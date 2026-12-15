# -*- coding: utf-8 -*-
"""统计严谨性工具：Wilson CI / McNemar 配对检验 / bootstrap 差值 / pass^k / MDE。

零第三方依赖（只用标准库 math/random），可被评测脚本与单测直接 import。
设计原则：
- 二值指标（成功率/召回率）一律用 **Wilson 置信区间**，不用正态近似（小样本/极端比例下会越界或过窄）。
- 同题两版本对比用 **McNemar 配对检验**（只看不一致的配对：b=A对B错、c=A错B对）；
  配对设计比两独立样本检验所需样本量小一个量级。
- `pass^k` 是「同一条题 k 次全部成功」才计的严格口径（τ-bench 风格），`pass@k` 是「k 次至少一次成功」。
  两者一起报，才能区分「能力够但随机性大」与「能力本身不足」。
"""
from __future__ import annotations

import math
import random
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple


def wilson_ci(k: int, n: int, z: float = 1.96) -> Tuple[float, float]:
    """二值比例的 Wilson score 置信区间（默认 95%）。

    :param k: 成功数；:param n: 总数；:param z: 1.96=95%，1.645=90%
    :return: (low, high) 均在 [0, 1]
    """
    if n <= 0:
        return (0.0, 1.0)
    if k < 0 or k > n:
        raise ValueError(f"k 必须在 [0, n] 内：k={k}, n={n}")
    p = k / n
    z2 = z * z
    denom = 1.0 + z2 / n
    center = (p + z2 / (2.0 * n)) / denom
    half = z * math.sqrt((p * (1.0 - p) + z2 / (4.0 * n)) / n) / denom
    return (max(0.0, center - half), min(1.0, center + half))


def format_ci(k: int, n: int, digits: int = 1) -> str:
    """统一格式：89.8% (123/137, 95%CI 83.6–93.8%)。"""
    if n <= 0:
        return "n/a"
    lo, hi = wilson_ci(k, n)
    r = lambda x: round(x * 100, digits)  # noqa: E731
    return f"{r(k / n)}% ({k}/{n}, 95%CI {r(lo)}–{r(hi)}%)"


def mcnemar(b: int, c: int, exact_if_small: bool = True) -> Dict[str, Any]:
    """McNemar 配对检验（双侧）。b=A对B错数，c=A错B对数。

    n = b+c 很小时（<25）用精确二项检验，否则用带连续性校正的卡方（1 df）。
    """
    if b < 0 or c < 0:
        raise ValueError("b/c 必须非负")
    n = b + c
    if n == 0:
        return {"b": b, "c": c, "p_value": 1.0, "method": "none"}
    if exact_if_small and n < 25:
        m = min(b, c)
        p = 2.0 * sum(math.comb(n, i) for i in range(m + 1)) * (0.5 ** n)
        return {"b": b, "c": c, "p_value": min(1.0, p), "method": "exact"}
    chi2 = (abs(b - c) - 1) ** 2 / n
    # 1 自由度卡方生存函数 = erfc(sqrt(chi2/2))
    p = math.erfc(math.sqrt(max(0.0, chi2) / 2.0))
    return {"b": b, "c": c, "p_value": max(0.0, min(1.0, p)), "method": "chi2_cc"}


def mcnemar_from_pairs(a: Sequence[bool], b: Sequence[bool]) -> Dict[str, Any]:
    """从两版本逐题结果（True/False 序列，等长）算配对 McNemar。"""
    if len(a) != len(b):
        raise ValueError(f"两条结果序列长度不一致：{len(a)} vs {len(b)}")
    bb = sum(1 for x, y in zip(a, b) if x and not y)
    cc = sum(1 for x, y in zip(a, b) if y and not x)
    return mcnemar(bb, cc)


def bootstrap_diff_ci(a: Sequence[float], b: Sequence[float],
                      n_boot: int = 2000, alpha: float = 0.05,
                      paired: bool = True, seed: int = 42) -> Dict[str, Any]:
    """两版本指标差（b - a）的 bootstrap 置信区间。

    配对模式（默认）：对逐题差值 d_i=b_i-a_i 做有放回重采样（要求等长）。
    非配对：分别对两组重采样后相减。
    """
    a = list(a)
    b = list(b)
    if paired and len(a) != len(b):
        raise ValueError("paired=True 要求等长")
    if not a or not b:
        return {"diff": 0.0, "ci_low": 0.0, "ci_high": 0.0, "n_boot": n_boot}
    rng = random.Random(seed)
    diffs: List[float] = []
    if paired:
        base = [y - x for x, y in zip(a, b)]
        m = len(base)
        for _ in range(n_boot):
            diffs.append(sum(base[rng.randrange(m)] for _ in range(m)) / m)
    else:
        na, nb = len(a), len(b)
        for _ in range(n_boot):
            ma = sum(a[rng.randrange(na)] for _ in range(na)) / na
            mb = sum(b[rng.randrange(nb)] for _ in range(nb)) / nb
            diffs.append(mb - ma)
    diffs.sort()
    lo_i = int((alpha / 2) * (n_boot - 1))
    hi_i = int((1 - alpha / 2) * (n_boot - 1))
    point = (sum(b) / len(b) - sum(a) / len(a)) if not paired else sum(y - x for x, y in zip(a, b)) / len(a)
    return {"diff": round(point, 6), "ci_low": round(diffs[lo_i], 6),
            "ci_high": round(diffs[hi_i], 6), "n_boot": n_boot}


def pass_metrics(runs: Sequence[Sequence[bool]],
                 ids: Optional[Sequence[Any]] = None) -> Dict[str, Any]:
    """重复采样指标：输入每题的 k 次成败序列。

    - pass_pow_k：同题 k 次**全成功**的题目占比（严格口径，τ-bench pass^k）
    - pass_at_k：同题 k 次**至少一次成功**的题目占比
    - mean / std：逐题成功率的均值/标准差（反映题目难度分布）
    - flaky_ids：有成功也有失败的题（不稳定题）
    """
    rows = [list(map(bool, r)) for r in runs if len(r) > 0]
    n = len(rows)
    if n == 0:
        return {"n": 0, "k": 0, "pass_pow_k": 0.0, "pass_at_k": 0.0,
                "mean": 0.0, "std": 0.0, "flaky_ids": []}
    ks = {len(r) for r in rows}
    if len(ks) != 1:
        raise ValueError(f"每题重复次数必须一致：{sorted(ks)}")
    k = len(rows[0])
    rates = [sum(r) / len(r) for r in rows]
    mean = sum(rates) / n
    var = sum((x - mean) ** 2 for x in rates) / n
    flaky = []
    for i, r in enumerate(rows):
        if any(r) and not all(r):
            fid = ids[i] if ids is not None and i < len(ids) else i
            flaky.append(fid)
    return {
        "n": n, "k": k,
        "pass_pow_k": round(sum(1 for r in rows if all(r)) / n, 4),
        "pass_at_k": round(sum(1 for r in rows if any(r)) / n, 4),
        "mean": round(mean, 4), "std": round(math.sqrt(var), 4),
        "flaky_ids": flaky,
    }


def mde_proportion(n_per_arm: int, p: float = 0.5,
                   alpha: float = 0.05, power: float = 0.8) -> float:
    """两独立臂、同等样本量下，能检出的最小比例差（近似，双侧）。"""
    if n_per_arm <= 0:
        return 1.0
    from statistics import NormalDist
    nd = NormalDist()
    z_a = nd.inv_cdf(1.0 - alpha / 2.0)
    z_b = nd.inv_cdf(power)
    se = math.sqrt(2.0 * p * (1.0 - p) / n_per_arm)
    return round((z_a + z_b) * se, 4)


__all__ = ["wilson_ci", "format_ci", "mcnemar", "mcnemar_from_pairs",
           "bootstrap_diff_ci", "pass_metrics", "mde_proportion"]
