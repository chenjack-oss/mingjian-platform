# -*- coding: utf-8 -*-
"""D10 评测口径统一：读 evalops 报告的门禁（GatePolicy 语义）+ adapter 契约单测。

被测对象：
  - scripts/evalops_gate.py    读 evalops.v1 报告 + GatePolicy（guardrail/threshold/regression）
  - scripts/evalops_adapter.py 明辨唯一保留的评测入口（适配器清单 + 契约校验）
  - evals/                     随仓提交的真实 evalops 基线/当前报告与门禁策略
"""
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EVALS = ROOT / "evals"


def _metrics(**over):
    m = {
        "refusal": {"asserted_rate": 0.0, "soft_accuracy": 1.0, "strict_accuracy": 0.5},
        "over_refusal": {"rate": 0.0},
        "tool_use": {"tool_expect_hit_mean": 1.0, "unexpected_tool_rate": 0.0},
        "clarify": {"asked_rate": 1.0},
        "l0_retrieval": {"recall@10": {"mean": None, "n": 0, "missing": 22}},
    }
    for k, v in over.items():
        m[k] = v
    return m


def _report(metrics=None, dataset="mingjian_v003", model_id="mingjian:direct",
            provider="mingjian", harness="mingjian_http", judge_version="none",
            run_id="r_cand"):
    return {
        "schema_version": "evalops.v1", "run_id": run_id,
        "dataset_version": dataset, "snapshot_fp": "fp_" + run_id,
        "snapshot": {"model_id": model_id, "model_params": {"tier": "direct"},
                     "provider": provider, "judge_version": judge_version,
                     "harness": harness, "prompt_version": "n/a",
                     "knowledge_snapshot_id": None, "code_commit": "abc"},
        "summary": {"total": 22, "metrics": metrics if metrics is not None else _metrics()},
    }


def _policy():
    return json.loads((EVALS / "gate_policy_mingjian.json").read_text(encoding="utf-8"))


def test_flatten_metrics_and_policy_validation():
    from scripts.evalops_gate import flatten_metrics, validate_policy

    flat = flatten_metrics({"metrics": {
        "refusal": {"asserted_rate": 0.0, "soft_accuracy": 1.0},
        "l0_retrieval": {"recall@10": {"mean": None, "n": 0}},
        "tool_use": {"tool_expect_hit_mean": 1, "note": "非数值忽略"},
    }})
    # 数值型子字段都会拍平（n=0 也拍平）；None / 字符串不进入（不可测 ≠ 0）
    assert flat == {"refusal.asserted_rate": 0.0, "refusal.soft_accuracy": 1.0,
                    "tool_use.tool_expect_hit_mean": 1.0,
                    "l0_retrieval.recall@10.n": 0.0}
    assert flatten_metrics({}) == {}

    # 随仓策略合法
    assert validate_policy(_policy()) == []

    # 护栏不允许降级为 warn
    bad = json.loads(json.dumps(_policy()))
    for r in bad["rules"]:
        if r["kind"] == "guardrail":
            r["failure"] = "warn"
            break
    errs = validate_policy(bad)
    assert any("guardrail" in e and "block" in e for e in errs), errs

    # 重复 rule_id / 非法 kind / 非法 op / threshold 非数字 / levels 非法
    dup = {"policy_id": "p", "level": "pr", "rules": [
        {"rule_id": "a", "kind": "threshold", "metric": "m", "op": ">=", "threshold": 1},
        {"rule_id": "a", "kind": "threshold", "metric": "m", "op": ">=", "threshold": 1},
    ]}
    assert any("重复" in e for e in validate_policy(dup))
    for patch in ({"kind": "weird"}, {"op": "!="}, {"threshold": "high"},
                  {"levels": ["nightly"]}, {"on_missing": "explode"}):
        bad_p = {"policy_id": "p", "level": "pr",
                 "rules": [dict({"rule_id": "a", "kind": "threshold", "metric": "m",
                                 "op": ">=", "threshold": 1}, **patch)]}
        assert validate_policy(bad_p), patch
    assert validate_policy({"policy_id": "", "rules": []})


def test_evaluate_guardrail_threshold_and_pass():
    from scripts.evalops_gate import evaluate

    pol = _policy()
    base = _report()

    # 与基线一致 → 全绿
    res = evaluate(pol, _report(), base)
    assert res["verdict"] == "pass" and res["reasons"] == [], res
    assert res["comparable"] is True
    assert res["rules_checked"] >= 7

    # 该拒却硬答（guardrail 违反）→ 直接 block
    bad_rate = _metrics(refusal={"asserted_rate": 0.25, "soft_accuracy": 1.0})
    res = evaluate(pol, _report(bad_rate), base)
    assert res["verdict"] == "block"
    block_ids = [r["rule_id"] for r in res["reasons"] if r["severity"] == "block"]
    assert "g-asserted-rate" in block_ids, res

    # threshold（failure=warn）与 regression（failure=block）同时触发：block 压过 warn
    low_soft = _metrics(refusal={"asserted_rate": 0.0, "soft_accuracy": 0.6})
    res = evaluate(pol, _report(low_soft), base)
    ids = {r["rule_id"]: r for r in res["reasons"]}
    assert ids["t-refusal-soft"]["severity"] == "warn"
    assert ids["r-refusal-soft-drop"]["severity"] == "block", "相对基线跌 0.4 应同时触发回归阻断"
    assert res["verdict"] == "block"

    # 只触发 threshold 不触发 regression：基线也低且当前达标下限
    base_low = _report(_metrics(refusal={"asserted_rate": 0.0, "soft_accuracy": 0.75}))
    cur_low = _report(_metrics(refusal={"asserted_rate": 0.0, "soft_accuracy": 0.75}))
    res = evaluate(pol, cur_low, base_low)
    assert res["verdict"] == "warn"       # t-refusal-soft (>=0.8) 失败但只是 warn
    assert all(r["severity"] == "warn" for r in res["reasons"]), res["reasons"]


def test_evaluate_regression_levels_and_missing_metrics():
    from scripts.evalops_gate import evaluate

    pol = _policy()
    base = _report(_metrics(tool_use={"tool_expect_hit_mean": 0.9,
                                      "unexpected_tool_rate": 0.0}))
    cur_ok = _report(_metrics(tool_use={"tool_expect_hit_mean": 0.85,
                                        "unexpected_tool_rate": 0.0}))
    # 跌幅 0.05 ≤ 上限 0.1 → 通过（但 t-tool-hit 0.85 >= 0.8 也过）
    res = evaluate(pol, cur_ok, base)
    assert res["verdict"] == "pass", res

    # 跌幅 0.3 > 0.1 → 回归阻断
    cur_drop = _report(_metrics(tool_use={"tool_expect_hit_mean": 0.6,
                                          "unexpected_tool_rate": 0.0}))
    res = evaluate(pol, cur_drop, base)
    assert res["verdict"] == "block"
    assert any(r["rule_id"] == "r-tool-hit-drop" and r["severity"] == "block"
               for r in res["reasons"]), res

    # level=pr 时 release 规则跳过
    res_pr = evaluate(pol, cur_drop, base, level="pr")
    assert res_pr["rules_skipped"] >= 1
    assert not any(r["rule_id"].startswith(("t-", "r-")) for r in res_pr["reasons"])

    # 指标缺失 ≠ 0：l0 recall 全 None → skip 规则不报；guardrail 缺失 → skip
    pol_missing = {"policy_id": "p", "version": "v1", "level": "release", "rules": [
        {"rule_id": "g-miss-skip", "kind": "guardrail", "metric": "l0_retrieval.recall@10.mean",
         "op": ">=", "threshold": 0.5, "failure": "block", "on_missing": "skip"},
        {"rule_id": "t-miss-warn", "kind": "threshold", "metric": "does.not.exist",
         "op": ">=", "threshold": 0.5, "failure": "warn", "on_missing": "warn"},
        {"rule_id": "t-miss-block", "kind": "threshold", "metric": "nope.metric",
         "op": ">=", "threshold": 0.5, "failure": "block", "on_missing": "block"},
    ]}
    res = evaluate(pol_missing, _report(), None)
    assert res["verdict"] == "block"
    by_id = {r["rule_id"]: r for r in res["reasons"]}
    assert "g-miss-skip" not in by_id
    assert by_id["t-miss-warn"]["severity"] == "warn"
    assert by_id["t-miss-block"]["severity"] == "block"
    assert res["rules_skipped"] == 1 and res["rules_checked"] == 2

    # regression 规则在无基线/基线缺指标时按 on_missing 处理，不假装通过
    res_nobase = evaluate(pol, _report(), None)
    reg = [r for r in res_nobase["reasons"] if r["rule_id"].startswith("r-")]
    assert reg and all(r["severity"] == "warn" for r in reg), reg_nobase


def test_comparability_and_cli_exit_codes(tmp_path):
    from scripts.evalops_gate import evaluate, main

    pol = _policy()
    base = _report()

    # dataset_version 不同 → 不可比：comparability warn + regression 规则跳过
    other_ds = _report(_metrics(refusal={"asserted_rate": 0.0, "soft_accuracy": 0.9}),
                       dataset="mingjian_v002", run_id="r2")
    res = evaluate(pol, other_ds, base)
    comp = [r for r in res["reasons"] if r["rule_id"] == "comparability"]
    assert comp and comp[0]["severity"] == "warn", res
    assert res["comparable"] is False
    assert not any(r["rule_id"].startswith("r-") for r in res["reasons"])
    # 同数据集但模型/档位/裁判不同 → 也不可比（warn）
    other_model = _report(model_id="mingjian:tool", run_id="r3")
    res2 = evaluate(pol, other_model, base)
    assert res2["comparable"] is False and res2["verdict"] == "warn"

    # require_comparable → 不可比直接 block
    res3 = evaluate(pol, other_ds, base, require_comparable=True)
    assert res3["verdict"] == "block"
    assert any(r["rule_id"] == "comparability" and r["severity"] == "block"
               for r in res3["reasons"])

    # CLI：把基线/候选写成临时文件验证退出码
    pol_p = tmp_path / "policy.json"
    cur_p = tmp_path / "cur.json"
    base_p = tmp_path / "base.json"
    pol_p.write_text(json.dumps(pol), encoding="utf-8")
    cur_p.write_text(json.dumps(_report()), encoding="utf-8")
    base_p.write_text(json.dumps(base), encoding="utf-8")
    jout = tmp_path / "verdict.json"
    assert main(["--policy", str(pol_p), "--report", str(cur_p),
                 "--baseline", str(base_p), "--json-out", str(jout)]) == 0
    verdict = json.loads(jout.read_text(encoding="utf-8"))
    assert verdict["verdict"] == "pass"

    # 退化报告 → 退出码 1
    bad_p = tmp_path / "bad.json"
    bad_p.write_text(json.dumps(_report(_metrics(
        refusal={"asserted_rate": 0.3, "soft_accuracy": 0.4}))), encoding="utf-8")
    assert main(["--policy", str(pol_p), "--report", str(bad_p),
                 "--baseline", str(base_p)]) == 1

    # 警告 + --strict-warn → 1；不加 → 0
    warn_p = tmp_path / "warn.json"
    warn_p.write_text(json.dumps(_report(_metrics(
        tool_use={"tool_expect_hit_mean": 0.5, "unexpected_tool_rate": 0.0}))),
        encoding="utf-8")
    base_same = tmp_path / "base_same.json"
    base_same.write_text(json.dumps(_report(_metrics(
        tool_use={"tool_expect_hit_mean": 0.5, "unexpected_tool_rate": 0.0}))),
        encoding="utf-8")
    assert main(["--policy", str(pol_p), "--report", str(warn_p),
                 "--baseline", str(base_same)]) == 0
    assert main(["--policy", str(pol_p), "--report", str(warn_p),
                 "--baseline", str(base_same), "--strict-warn"]) == 1

    # 输入/策略非法 → 1
    bad_pol = tmp_path / "bad_policy.json"
    bad_pol.write_text(json.dumps({"policy_id": "", "rules": []}), encoding="utf-8")
    assert main(["--policy", str(bad_pol), "--report", str(cur_p)]) == 1
    wrong_schema = tmp_path / "legacy.json"
    wrong_schema.write_text(json.dumps({"summary": {"task_success": 0.9}}), encoding="utf-8")
    assert main(["--policy", str(pol_p), "--report", str(wrong_schema)]) == 1
    assert main(["--policy", str(tmp_path / "missing.json"), "--report", str(cur_p)]) == 1


def test_committed_evalops_artifacts_pass_gate():
    """随仓提交的真实 evalops 基线/当前报告 + 策略应能离线通过门禁。"""
    from scripts.evalops_gate import evaluate, main

    for name in ("evalops_baseline_mingjian.json", "evalops_report_mingjian.json",
                 "gate_policy_mingjian.json"):
        assert (EVALS / name).exists(), f"缺少 evals/{name}"

    base = json.loads((EVALS / "evalops_baseline_mingjian.json").read_text(encoding="utf-8"))
    cur = json.loads((EVALS / "evalops_report_mingjian.json").read_text(encoding="utf-8"))
    pol = _policy()
    for rep, label in ((base, "baseline"), (cur, "report")):
        assert rep["schema_version"] == "evalops.v1", label
        assert rep["dataset_version"] == "mingjian_v003", label
        assert rep["snapshot"]["harness"] == "mingjian_http", label
        assert rep["summary"]["total"] == 22, label
        assert rep["summary"]["metrics"]["refusal"]["soft_accuracy"] is not None

    # 基线对基线必须完全 pass（证明策略与指标口径匹配）
    res_same = evaluate(pol, base, base)
    assert res_same["verdict"] == "pass", res_same
    assert res_same["comparable"] is True

    # 当前真实报告：不允许 block（允许 warn 供人工看）
    res = evaluate(pol, cur, base)
    assert res["verdict"] != "block", res
    assert res["comparable"] is True, res["comparability_issues"]

    code = main(["--policy", str(EVALS / "gate_policy_mingjian.json"),
                 "--report", str(EVALS / "evalops_report_mingjian.json"),
                 "--baseline", str(EVALS / "evalops_baseline_mingjian.json")])
    assert code == 0


def test_adapter_manifest_and_contract_validators():
    from scripts.evalops_adapter import (manifest, validate_message_response,
                                         validate_session_response)

    m = manifest()
    assert m["schema_version"] == "mingjian.evalops_adapter.v1"
    assert m["subject"] == "mingjian" and m["harness"] == "mingjian_http"
    assert m["tiers"] == ["direct", "tool", "rag", "research"]
    for ep in ("create_session", "send_message", "get_session", "delete_session"):
        assert ep in m["endpoints"], ep
    assert m["connection"]["api_key_env"] == "MINGJIAN_API_KEY"
    assert m["connection"]["base_url_env"] == "EVALOPS_MINGJIAN_URL"
    # 清单里声明的产物都必须真实存在
    for rel in m["artifacts"].values():
        assert (ROOT / rel).exists(), rel

    # session 契约
    assert validate_session_response({"session": {"id": "s_1"}}) == []
    assert validate_session_response({"session": {}})            # 缺 id
    assert validate_session_response({"nope": 1})

    good_msg = {
        "session_id": "s_1", "message_id": 12, "tier": "direct",
        "content": "二", "tools_used": [], "meta": {
            "ok": True, "model": "deepseek-flash",
            "usage": {"input_tokens": 10, "output_tokens": 2, "total_tokens": 12},
        },
    }
    assert validate_message_response(good_msg) == []
    # 缺字段 / 类型错 / usage token 非数值 / tools_used 元素非字符串
    for mutate in (
        lambda d: d.pop("content"),
        lambda d: d.__setitem__("message_id", "12"),
        lambda d: d["meta"].pop("ok"),
        lambda d: d["meta"].__setitem__("model", None),
        lambda d: d["meta"].__setitem__("usage", "none"),
        lambda d: d["meta"]["usage"].__setitem__("total_tokens", "12"),
        lambda d: d.__setitem__("tools_used", ["kb_search", 3]),
    ):
        bad = json.loads(json.dumps(good_msg))
        mutate(bad)
        assert validate_message_response(bad), bad
