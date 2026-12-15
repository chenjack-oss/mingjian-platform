# -*- coding: utf-8 -*-
"""regression_gate 统计判据（Wilson 下界红 / CI 内黄 / 回退 pp）独立单测。"""
from scripts.regression_gate import _gate_l2, classify_drop


def _rep(task_ok=123, task_n=137, extra=None):
    m = {"task_success": {"n": task_n, "ok": task_ok,
                          "rate": round(task_ok / task_n, 4)}}
    if extra:
        m.update(extra)
    return {"summary": m}


def test_red_when_below_baseline_wilson_low():
    base = _rep(123, 137)           # 0.8978，Wilson 下界约 0.836
    cur = _rep(100, 137)            # 0.7299 明显低于下界
    lvl, why = classify_drop(base, cur, "task_success")
    assert lvl == "🔴", why
    assert "Wilson" in why


def test_yellow_when_drop_within_baseline_ci():
    base = _rep(123, 137)
    cur = _rep(120, 137)            # 0.876 < 0.8978 但 > 0.836
    lvl, why = classify_drop(base, cur, "task_success")
    assert lvl == "🟡", why


def test_green_when_equal_or_higher():
    base = _rep(123, 137)
    assert classify_drop(base, _rep(123, 137), "task_success")[0] == "🟢"
    assert classify_drop(base, _rep(126, 137), "task_success")[0] == "🟢"


def test_fallback_to_pp_when_n_missing():
    base = {"summary": {"task_success": 0.90}}
    cur = {"summary": {"task_success": 0.84}}   # Δ -0.06
    lvl, why = classify_drop(base, cur, "task_success", red_pp=0.03, yellow_pp=0.01)
    assert lvl == "🔴" and "fallback" in why
    lvl, _ = classify_drop(base, {"summary": {"task_success": 0.885}}, "task_success")
    assert lvl == "🟡"
    lvl, _ = classify_drop(base, {"summary": {"task_success": 0.895}}, "task_success")
    assert lvl == "🟢"


def test_missing_metric_returns_none():
    lvl, why = classify_drop(_rep(), _rep(), "refusal_ok")
    assert lvl is None and "缺失" in why


def test_gate_l2_counts_red_for_big_drop():
    base = _rep(123, 137)
    cur = _rep(95, 137)             # 0.693 → 低于 Wilson 下界 → 红
    red, yellow = _gate_l2(base, cur)
    assert red >= 1
