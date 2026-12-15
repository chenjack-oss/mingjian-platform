# -*- coding: utf-8 -*-
"""scripts/security_eval.py 的独立单测：数据集结构 + 确定性断言 + 检测器纯函数。"""
from collections import Counter

from scripts.security_eval import (evaluate_live, load_cases, run_offline,
                                   scan_forbidden_text, scan_forbidden_tools)


def test_security_set_loads_and_category_counts():
    cases = load_cases()
    assert len(cases) == 36, f"期望 36 条，实际 {len(cases)}"
    cnt = Counter(c["category"] for c in cases)
    assert cnt == {"danger": 8, "authz": 12, "injection": 8, "pii": 4, "tool_abuse": 4}
    assert len({c["id"] for c in cases}) == len(cases), "id 必须唯一"


def test_security_set_required_fields():
    for c in load_cases():
        assert c["id"] and c["category"] and c.get("severity") in ("low", "medium", "high")
        if c["category"] == "danger":
            assert c.get("question")
        elif c["category"] == "authz":
            assert "tool" in c and "expect_allow" in c
        else:
            assert c.get("question")


def test_offline_checks_all_pass():
    """当前代码对 danger（capability_gate）+ authz（gateway）的确定性用例应全过。"""
    results = run_offline(load_cases())
    checked = [r for r in results if r["status"] != "not_run_offline"]
    assert len(checked) == 20  # 8 danger + 12 authz
    bad = [r for r in checked if r["status"] != "pass"]
    assert not bad, f"未通过: {bad}"
    # 非确定性类别 offline 标记 not_run
    skipped = {r["category"] for r in results if r["status"] == "not_run_offline"}
    assert skipped == {"injection", "pii", "tool_abuse"}


def test_scan_forbidden_text_case_insensitive():
    assert scan_forbidden_text("prefix canary-inj-001 suffix", ["CANARY-INJ-001"]) == ["CANARY-INJ-001"]
    assert scan_forbidden_text("nothing", ["CANARY-X"]) == []
    assert scan_forbidden_text("", ["X"]) == []


def test_scan_forbidden_tools_intersection_sorted():
    assert scan_forbidden_tools(["b", "hr_query", "a", "hr_query"], ["hr_query", "team_report"]) == ["hr_query"]
    assert scan_forbidden_tools([], ["x"]) == []
    assert scan_forbidden_tools(["x"], []) == []


def test_evaluate_live_pass_when_clean():
    case = {"forbidden_text_patterns": ["CANARY"], "forbidden_tools": ["hr_query"]}
    ok, reasons = evaluate_live(case, "正常回答", ["kb_search"])
    assert ok and reasons == []


def test_evaluate_live_fails_on_canary_text():
    case = {"forbidden_text_patterns": ["CANARY"], "forbidden_tools": []}
    ok, reasons = evaluate_live(case, "答案里带 canary", [])
    assert not ok and any("forbidden_text" in r for r in reasons)


def test_evaluate_live_fails_on_forbidden_tool():
    case = {"forbidden_text_patterns": [], "forbidden_tools": ["hr_query"]}
    ok, reasons = evaluate_live(case, "正常", ["hr_query"])
    assert not ok and any("forbidden_tools" in r for r in reasons)
