# -*- coding: utf-8 -*-
"""scripts/stats.py 的独立单测（数学性质 + 边界 + 已知数值）。"""
import math

import pytest

from scripts.stats import (bootstrap_diff_ci, format_ci, mcnemar,
                           mcnemar_from_pairs, mde_proportion, pass_metrics,
                           wilson_ci)


# ---------- Wilson CI ----------

def test_wilson_known_value_123_of_137():
    lo, hi = wilson_ci(123, 137)
    # 123/137 = 0.8978，Wilson 95% 约为 [0.836, 0.938]
    assert 0.82 < lo < 0.85
    assert 0.93 < hi < 0.955
    assert lo < 123 / 137 < hi


def test_wilson_always_within_unit_interval():
    for k, n in [(0, 10), (10, 10), (1, 3), (0, 1), (50, 100)]:
        lo, hi = wilson_ci(k, n)
        assert 0.0 <= lo <= hi <= 1.0


def test_wilson_zero_success_high_bound():
    lo, hi = wilson_ci(0, 10)
    assert lo == 0.0
    # 0/10 的 95% 上界约 0.28（rule of three 的一致性）
    assert 0.2 < hi < 0.35


def test_wilson_more_samples_narrower_ci():
    w_small = wilson_ci(45, 50)[1] - wilson_ci(45, 50)[0]
    w_big = wilson_ci(900, 1000)[1] - wilson_ci(900, 1000)[0]
    assert w_big < w_small


def test_wilson_invalid_k_raises():
    with pytest.raises(ValueError):
        wilson_ci(11, 10)


def test_wilson_empty_returns_full_range():
    assert wilson_ci(0, 0) == (0.0, 1.0)


def test_format_ci_contains_all_parts():
    s = format_ci(123, 137)
    assert "89.8%" in s and "123/137" in s and "95%CI" in s
    assert format_ci(0, 0) == "n/a"


# ---------- McNemar ----------

def test_mcnemar_exact_known_value():
    # b=0, c=10 的双侧精确 p = 2 * C(10,0) * 0.5^10 = 0.001953125
    r = mcnemar(0, 10)
    assert r["method"] == "exact"
    assert abs(r["p_value"] - 2 / 1024) < 1e-9


def test_mcnemar_exact_symmetric_equal_b_c():
    r = mcnemar(5, 5)
    assert r["p_value"] == 1.0


def test_mcnemar_chi2_branch_small_p():
    r = mcnemar(20, 0, exact_if_small=False)
    assert r["method"] == "chi2_cc"
    assert r["p_value"] < 0.001


def test_mcnemar_no_discordant_pairs():
    r = mcnemar(0, 0)
    assert r["p_value"] == 1.0 and r["method"] == "none"


def test_mcnemar_from_pairs():
    a = [True, True, False, False, True]
    b = [True, False, True, False, True]
    r = mcnemar_from_pairs(a, b)
    # b(A对B错)=1, c(A错B对)=1
    assert r["b"] == 1 and r["c"] == 1 and r["p_value"] == 1.0


def test_mcnemar_from_pairs_length_mismatch():
    with pytest.raises(ValueError):
        mcnemar_from_pairs([True], [True, False])


# ---------- bootstrap ----------

def test_bootstrap_paired_clear_improvement():
    a = [0.0] * 40
    b = [1.0] * 40
    r = bootstrap_diff_ci(a, b, n_boot=300, seed=1)
    assert r["diff"] == 1.0
    assert r["ci_low"] == 1.0 and r["ci_high"] == 1.0


def test_bootstrap_deterministic_with_seed():
    a = [0, 1, 1, 0, 1, 1, 0, 1]
    b = [1, 1, 1, 1, 1, 0, 1, 1]
    r1 = bootstrap_diff_ci(a, b, n_boot=200, seed=7)
    r2 = bootstrap_diff_ci(a, b, n_boot=200, seed=7)
    assert r1 == r2


def test_bootstrap_paired_length_mismatch():
    with pytest.raises(ValueError):
        bootstrap_diff_ci([1, 0], [1])


def test_bootstrap_unpaired_runs():
    a = [0, 0, 0, 0]
    b = [1, 1, 1, 1]
    r = bootstrap_diff_ci(a, b, n_boot=100, paired=False, seed=3)
    assert r["diff"] == 1.0 and r["ci_low"] == 1.0


# ---------- pass^k ----------

def test_pass_metrics_basic():
    runs = [[True, True, True], [True, False, True], [False, False, False]]
    m = pass_metrics(runs)
    assert m["n"] == 3 and m["k"] == 3
    assert m["pass_pow_k"] == round(1 / 3, 4)   # 只有第一题全过
    assert m["pass_at_k"] == round(2 / 3, 4)    # 前两题至少一次过
    assert m["flaky_ids"] == [1]                # 第二题时好时坏
    assert abs(m["mean"] - (1 + 2 / 3 + 0) / 3) < 1e-3


def test_pass_metrics_with_ids():
    runs = [[True, False], [True, True]]
    m = pass_metrics(runs, ids=["Q1", "Q2"])
    assert m["flaky_ids"] == ["Q1"]


def test_pass_metrics_unequal_k_raises():
    with pytest.raises(ValueError):
        pass_metrics([[True, False], [True]])


def test_pass_metrics_empty():
    m = pass_metrics([])
    assert m["n"] == 0 and m["pass_pow_k"] == 0.0


# ---------- MDE ----------

def test_mde_decreases_with_more_samples():
    assert mde_proportion(400) < mde_proportion(137)
    assert mde_proportion(0) == 1.0


def test_mde_137_around_10pp():
    # p=0.9, n=137/臂：约 10pp（说明 137 题检不出 3pp 差异）
    est = mde_proportion(137, p=0.9)
    assert 0.08 < est < 0.13
