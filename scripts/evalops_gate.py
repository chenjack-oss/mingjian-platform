# -*- coding: utf-8 -*-
"""评测门禁（D10）：读 evalops 报告 + GatePolicy，被测系统不再自带裁判。

为什么换掉旧 regression_gate.py 的口径：
- 旧门禁读的是明辨自己产出的 `.data/baseline_locked/eval_l1|l2|l3_*.json`，
  指标名/评测集/judge 都是明辨自研的一套，和 RAG 侧不统一 —— 等于「被测系统自带裁判」；
- D10 把评测收归 evalops 中台：它用零侵入 HTTP 适配器调明辨，产出 `evalops.v1` 报告
  （`summary.metrics` 规范指标名 + `snapshot_fp` 可复现指纹 + dataset_version）；
- 明辨仓库只保留两样东西：
    1. `scripts/evalops_adapter.py`：HTTP 适配器契约清单 + 契约自检（被测系统的义务）；
    2. 本脚本：读 evalops 报告，按 evalops GatePolicy 语义判定，结果接 CI。

判定语义（与 evalops 领域层 GateEvaluator 保持一致，自包含实现，不依赖 evalops 包）：
  - guardrail：护栏规则，失败即 block（且不允许把 failure 降级为 warn）；
  - threshold：阈值规则，`>=` / `<=` 比绝对阈值，失败按 failure（block / warn）；
  - regression：`max_drop` 相对 baseline 跌幅，`baseline - current <= threshold` 为通过；
  - 不可测 ≠ 0：指标缺失按 `on_missing`（skip / warn / block）处理，绝不拿 0 去比；
  - levels：只执行包含当前 level（pr / release / post_release）的规则；
  - 可比性：dataset_version / model / tier / judge / harness 不一致 → 告警（`--require-comparable`
    下直接阻断）；dataset_version 不同时跳过 regression 规则（跨数据集比数字没有意义）。

用法：
    python scripts/evalops_gate.py \
        --policy evals/gate_policy_mingjian.json \
        --report evals/evalops_report_mingjian.json \
        --baseline evals/evalops_baseline_mingjian.json
    # --json-out /tmp/gate.json 可落机器可读结论；--strict-warn 让 warn 也非零退出；
    # --require-comparable 让不可比直接阻断。

退出码：0 = pass / warn；1 = block 或输入/策略非法。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

SCHEMA_VERSION = "evalops.v1"
GATE_LEVELS = ("pr", "release", "post_release")
RULE_KINDS = ("guardrail", "threshold", "regression")
OPS = (">=", "<=", "max_drop")
FAILURES = ("block", "warn")
ON_MISSING = ("block", "warn", "skip")
# 参与「可比性」判断的快照字段：模型/档位/评测器/评测集/裁判版本/运行框架。
# 故意不含 code_commit（被测代码变了本来就该是新候选）与 extra（base_url 等环境信息）。
_COMPARE_FIELDS = ("model_id", "model_params", "provider", "judge_version",
                   "harness", "prompt_version", "knowledge_snapshot_id")


def flatten_metrics(summary: Dict[str, Any]) -> Dict[str, float]:
    """把 evalops 报告 summary.metrics 的嵌套数值拍平成 `a.b.c -> float`，None/非数值不进入。"""
    out: Dict[str, float] = {}
    metrics = (summary or {}).get("metrics") if isinstance(summary, dict) else None

    def walk(prefix: str, node: Any) -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                walk(f"{prefix}.{k}" if prefix else str(k), v)
        elif isinstance(node, bool):
            return
        elif isinstance(node, (int, float)):
            out[prefix] = float(node)

    if isinstance(metrics, dict):
        walk("", metrics)
    return out


def validate_policy(policy: Any) -> List[str]:
    """校验 GatePolicy 结构（语义同 evalops 领域模型，返回问题列表，空=合法）。"""
    errs: List[str] = []
    if not isinstance(policy, dict):
        return ["policy 必须是 JSON 对象"]
    if not str(policy.get("policy_id") or "").strip():
        errs.append("policy_id 不能为空")
    if str(policy.get("level") or "pr") not in GATE_LEVELS:
        errs.append(f"level 必须是 {GATE_LEVELS}")
    rules = policy.get("rules")
    if not isinstance(rules, list) or not rules:
        errs.append("rules 必须是非空数组")
        return errs
    seen = set()
    for i, r in enumerate(rules):
        tag = f"rules[{i}]"
        if not isinstance(r, dict):
            errs.append(f"{tag} 必须是对象")
            continue
        rid = str(r.get("rule_id") or "").strip()
        if not rid:
            errs.append(f"{tag}.rule_id 不能为空")
        elif rid in seen:
            errs.append(f"rule_id 重复: {rid}")
        seen.add(rid)
        kind = r.get("kind")
        if kind not in RULE_KINDS:
            errs.append(f"{tag}.kind 必须是 {RULE_KINDS}")
        if not str(r.get("metric") or "").strip():
            errs.append(f"{tag}.metric 不能为空")
        if r.get("op", ">=") not in OPS:
            errs.append(f"{tag}.op 必须是 {OPS}")
        th = r.get("threshold")
        if isinstance(th, bool) or not isinstance(th, (int, float)):
            errs.append(f"{tag}.threshold 必须是数字")
        failure = r.get("failure", "block")
        if failure not in FAILURES:
            errs.append(f"{tag}.failure 必须是 {FAILURES}")
        # 护栏不允许降级为 warn（安全失败不能被平均分抵消）
        if kind == "guardrail" and failure != "block":
            errs.append(f"guardrail 规则 {rid or tag!r} 必须 failure=block（护栏不允许降级为 warn）")
        if r.get("on_missing", "warn") not in ON_MISSING:
            errs.append(f"{tag}.on_missing 必须是 {ON_MISSING}")
        lv = r.get("levels") or ["pr", "release"]
        if not isinstance(lv, list) or any(x not in GATE_LEVELS for x in lv):
            errs.append(f"{tag}.levels 必须是 {GATE_LEVELS} 的子集")
    return errs


def _check(rule: Dict[str, Any], observed: float, base: Optional[float]) -> Tuple[bool, str]:
    op = rule.get("op", ">=")
    th = float(rule["threshold"])
    metric = rule["metric"]
    if op == ">=":
        return observed >= th, f"{metric}={observed}，要求 >= {th}"
    if op == "<=":
        return observed <= th, f"{metric}={observed}，要求 <= {th}"
    # max_drop：相对 baseline 允许的最大跌幅
    if base is None:
        return True, "baseline 缺失，regression 规则跳过比较"
    drop = round(base - observed, 6)
    return drop <= th, f"{metric} 从 {base} 到 {observed}（跌幅 {drop}，上限 {th}）"


def compare_snapshots(base_report: Optional[Dict[str, Any]],
                      cur_report: Dict[str, Any]) -> List[str]:
    """可比性检查：返回不可比原因列表（空 = 可比）。"""
    if not base_report:
        return []
    issues: List[str] = []
    bds, cds = base_report.get("dataset_version"), cur_report.get("dataset_version")
    if bds != cds:
        issues.append(f"dataset_version: 基线={bds!r} → 当前={cds!r}")
    bs = base_report.get("snapshot") or {}
    cs = cur_report.get("snapshot") or {}
    for k in _COMPARE_FIELDS:
        if bs.get(k) != cs.get(k):
            issues.append(f"snapshot.{k}: 基线={bs.get(k)!r} → 当前={cs.get(k)!r}")
    return issues


def evaluate(policy: Dict[str, Any],
             cur_report: Dict[str, Any],
             base_report: Optional[Dict[str, Any]] = None,
             *,
             level: Optional[str] = None,
             require_comparable: bool = False) -> Dict[str, Any]:
    """执行门禁判定（纯函数，返回 verdict dict）。

    verdict: pass | warn | block；reasons 中每条含 rule_id/kind/metric/severity/observed/
    threshold/detail。不可比问题以 rule_id="comparability" 出现（severity=warn 或 block）。
    """
    lvl = level or str(policy.get("level") or "pr")
    cur_summary = cur_report.get("summary") or {}
    base_summary = (base_report or {}).get("summary") or {}
    current = flatten_metrics(cur_summary)
    baseline = flatten_metrics(base_summary) if base_report else {}

    reasons: List[Dict[str, Any]] = []
    checked = skipped = 0

    issues = compare_snapshots(base_report, cur_report)
    comparable = not issues
    if issues:
        reasons.append({
            "rule_id": "comparability", "kind": "regression", "metric": "(snapshot)",
            "severity": "block" if require_comparable else "warn",
            "observed": None, "threshold": 0.0,
            "detail": "报告不可比：" + "；".join(issues),
        })
    skip_regression = bool(issues) and any(i.startswith("dataset_version:") for i in issues)

    for rule in policy.get("rules") or []:
        levels = rule.get("levels") or ["pr", "release"]
        if lvl not in levels:
            skipped += 1
            continue
        kind = rule.get("kind")
        if kind == "regression" and skip_regression:
            # 数据集不同 → 跨数据集比跌幅没有意义（不是通过，是跳过）
            skipped += 1
            continue
        metric = rule["metric"]
        op = rule.get("op", ">=")
        observed = current.get(metric)
        base = baseline.get(metric) if op == "max_drop" else None

        # 指标缺失/不可测 ≠ 0：按 on_missing 处理
        baseline_missing = op == "max_drop" and (not baseline or base is None)
        if observed is None or baseline_missing:
            om = rule.get("on_missing", "warn")
            if om == "skip":
                skipped += 1
                continue
            checked += 1
            reasons.append({
                "rule_id": rule["rule_id"], "kind": kind, "metric": metric,
                "severity": "block" if om == "block" else "warn",
                "observed": None, "threshold": float(rule["threshold"]),
                "detail": ("指标缺失/不可测" + ("（baseline 无该指标）" if baseline_missing else "")),
            })
            continue

        checked += 1
        ok, detail = _check(rule, float(observed), base)
        if not ok:
            severity = "block" if kind == "guardrail" else rule.get("failure", "warn")
            reasons.append({
                "rule_id": rule["rule_id"], "kind": kind, "metric": metric,
                "severity": severity, "observed": float(observed),
                "threshold": float(rule["threshold"]), "detail": detail,
            })

    sevs = {r["severity"] for r in reasons}
    verdict = "block" if "block" in sevs else ("warn" if "warn" in sevs else "pass")
    return {
        "policy_id": policy.get("policy_id"), "policy_version": policy.get("version", "v1"),
        "level": lvl, "verdict": verdict, "reasons": reasons,
        "rules_checked": checked, "rules_skipped": skipped,
        "comparable": comparable, "comparability_issues": issues,
    }


def _load_json(path: str) -> Dict[str, Any]:
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"文件不存在: {p}")
    return json.loads(p.read_text(encoding="utf-8"))


def _validate_report(report: Any, name: str) -> Optional[str]:
    if not isinstance(report, dict):
        return f"{name} 必须是 JSON 对象"
    if report.get("schema_version") != SCHEMA_VERSION:
        return f"{name}.schema_version 必须是 {SCHEMA_VERSION}（实际 {report.get('schema_version')!r}）"
    if not isinstance(report.get("summary"), dict):
        return f"{name}.summary 缺失或不是对象"
    return None


def format_report(result: Dict[str, Any], cur_report: Dict[str, Any],
                  base_report: Optional[Dict[str, Any]]) -> str:
    lines = []
    lines.append(f"门禁策略：{result['policy_id']} {result['policy_version']}（level={result['level']}）")
    lines.append(f"当前报告：{cur_report.get('run_id')}  dataset={cur_report.get('dataset_version')}  "
                 f"fp={cur_report.get('snapshot_fp')}")
    if base_report:
        lines.append(f"基线报告：{base_report.get('run_id')}  dataset={base_report.get('dataset_version')}  "
                     f"fp={base_report.get('snapshot_fp')}")
    else:
        lines.append("基线报告：（未提供，regression 规则将按 on_missing 处理）")
    lines.append("")
    icon = {"block": "🔴", "warn": "🟡", "pass": "🟢"}
    for r in result["reasons"]:
        obs = "-" if r["observed"] is None else r["observed"]
        lines.append(f"  {icon[r['severity']]} [{r['severity']}] {r['rule_id']}（{r['kind']}）"
                     f" {r['metric']}: {r['detail']}  (observed={obs})")
    if not result["reasons"]:
        lines.append("  🟢 所有生效规则均通过")
    lines.append("")
    lines.append(f"规则：检查 {result['rules_checked']} 条 / 跳过 {result['rules_skipped']} 条；"
                 f"可比性：{'可比' if result['comparable'] else '不可比（见 comparability）'}")
    verdict = result["verdict"]
    label = {"pass": "🟢 pass（通过）", "warn": "🟡 warn（告警，需人工看一眼）",
             "block": "🔴 block（阻断）"}[verdict]
    lines.append(f"结论：{label}")
    return "\n".join(lines)


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="evalops 报告门禁（D10）")
    ap.add_argument("--policy", required=True, help="GatePolicy JSON（evalops 格式）")
    ap.add_argument("--report", required=True, help="候选 evalops.v1 报告 JSON")
    ap.add_argument("--baseline", default="", help="基线 evalops.v1 报告 JSON（可选）")
    ap.add_argument("--level", default="", choices=["", *GATE_LEVELS],
                    help="覆盖 policy.level")
    ap.add_argument("--json-out", default="", help="把判定结论写到 JSON 文件")
    ap.add_argument("--strict-warn", action="store_true", help="warn 也返回非零退出码")
    ap.add_argument("--require-comparable", action="store_true",
                    help="与基线不可比时直接阻断（默认仅告警）")
    args = ap.parse_args(argv)

    try:
        policy = _load_json(args.policy)
        cur_report = _load_json(args.report)
        base_report = _load_json(args.baseline) if args.baseline else None
    except Exception as e:      # noqa: BLE001 输入错误直接非零并打印
        print(f"🔴 读取输入失败：{type(e).__name__}: {e}")
        return 1

    errs = validate_policy(policy)
    if errs:
        print("🔴 门禁策略非法：")
        for e in errs:
            print("  -", e)
        return 1
    for name, rep in (("report", cur_report), ("baseline", base_report)):
        if rep is not None:
            err = _validate_report(rep, name)
            if err:
                print(f"🔴 {err}")
                return 1

    result = evaluate(policy, cur_report, base_report,
                      level=args.level or None,
                      require_comparable=args.require_comparable)
    print(format_report(result, cur_report, base_report))
    if args.json_out:
        out = Path(args.json_out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")

    if result["verdict"] == "block":
        return 1
    if result["verdict"] == "warn" and args.strict_warn:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
