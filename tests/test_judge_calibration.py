# -*- coding: utf-8 -*-
"""judge 校准工具单测：Cohen's κ / Spearman / 模板导出 / 计算。"""
from scripts.judge_calibration import (cohen_kappa, compute_report,
                                       export_template, spearman)


def test_cohen_kappa_perfect_and_known():
    assert cohen_kappa([True, True, False, False], [True, True, False, False]) == 1.0
    # 经典例子：po = .75, pe = .5 → κ = .5
    assert cohen_kappa([1, 1, 0, 0], [1, 0, 0, 0]) == 0.5
    assert cohen_kappa([], []) == 0.0


def test_cohen_kappa_length_mismatch():
    try:
        cohen_kappa([1], [1, 0])
        assert False, "应抛 ValueError"
    except ValueError:
        pass


def test_spearman_monotonic_and_reverse():
    assert spearman([1, 2, 3, 4], [10, 20, 30, 40]) == 1.0
    assert spearman([1, 2, 3, 4], [40, 30, 20, 10]) == -1.0


def test_spearman_constant_or_short():
    assert spearman([1, 1, 1], [1, 2, 3]) == 0.0
    assert spearman([1], [1]) == 0.0


def test_export_template_skips_missing_and_none():
    rep = {"per_q": [
        {"id": "Q1", "tier": "single_tool", "task_success": True},
        {"id": "Q2", "tier": "single_tool", "task_success": False},
        {"id": "Q3", "tier": "no_tool", "judge_missing": True},
        {"id": "Q4", "tier": "no_tool", "task_success": None},
    ]}
    rows = export_template(rep)
    assert [r["id"] for r in rows] == ["Q1", "Q2"]
    assert rows[0]["human"] is None and rows[0]["judge"] is True


def test_compute_report_parses_human_strings_and_ignores_blank():
    rows = [
        {"judge": True, "human": "true"},
        {"judge": True, "human": "false"},
        {"judge": False, "human": "0"},
        {"judge": False, "human": None},
    ]
    res = compute_report(rows)
    assert res["n"] == 3
    assert res["agreement"] == round(2 / 3, 4)
    assert "kappa" in res
