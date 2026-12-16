# -*- coding: utf-8 -*-
# 🔴 D10（2026-12-17）起归档：评测口径/裁判/门禁统一归 evalops 中台（scripts/evalops_gate.py 读 evalops 报告；scripts/evalops_adapter.py 只保留适配器契约）。
# 本脚本仅保留作历史对照/本地排查，不再作为评测口径来源，也不再进 CI。
"""明辨侧退化门禁：当前评测报告 vs 锁定基线，指标异常跌落标红。

为什么需要它（补齐生产级评测的最后一块）：
- RAG 侧已有 regression.py + baseline_locked，明辨侧一直是「跑一次看一次」，
  改完代码不知道数字有没有退化，要人肉翻报告。
- 本脚本把明辨 L1/L2/L3 也纳入门禁：跑完自动 diff 锁定基线，超阈值标红。

门禁规则：
- L2 端到端（样本量最大，最能反映整体）：
    任务成功率 task_success 跌落 >3pp → 红；>1pp → 黄
    零幻觉率 zero_hallucination 跌落 >3pp → 红；>1pp → 黄
    拒答率 refusal_ok 跌落 >5pp → 红（样本仅 27，波动大，阈值放宽）
    其余五判维度（reasoning/efficiency/coherence/clarify/write_confirm）只黄不红
      （样本 15~26 偏小，是方向性信号，不做硬门禁）
- L1 工具选择 exact 跌落 >5pp → 红
- L3 鲁棒性：断言数减少 → 红（断言只能增不能减）
- 配置指纹不一致 → 黄（提醒不可比，不直接红）

退出码：0=绿/黄，1=红（可接 CI）。

用法：
    python scripts/regression_gate.py --layer l2 [--current .data/eval_l2_xxx.json]
    python scripts/regression_gate.py --layer l1
    python scripts/regression_gate.py --layer l3
    # 不传 --current 自动取 .data/ 下该层最新一份（跳过 baseline_locked 本身）
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
DATA = SCRIPTS.parent / ".data"
LOCKED = DATA / "baseline_locked"
if str(SCRIPTS.parent) not in sys.path:
    sys.path.insert(0, str(SCRIPTS.parent))

# 阈值（绝对值 pp，明辨侧 judge temp=0 但模型生成仍有采样随机性，未做 σ 实测，先用保守绝对值）
L2_TASK_RED = 0.03
L2_TASK_YELLOW = 0.01
L2_HALL_RED = 0.03
L2_HALL_YELLOW = 0.01
L2_REFUSAL_RED = 0.05
L1_EXACT_RED = 0.05
L1_EXACT_YELLOW = 0.02

# L2 硬门禁指标（红档）
L2_RED_METRICS = ("task_success", "zero_hallucination", "refusal_ok")
# L2 软门禁指标（只黄不红：样本小，方向性信号）
L2_YELLOW_METRICS = ("reasoning_ok", "efficiency_ok", "coherence_ok",
                     "clarify_ok", "write_confirm_pass")

_BASELINE_MAP = {
    "l1": LOCKED / "eval_l1_baseline.json",
    "l2": LOCKED / "eval_l2_baseline.json",
    "l3": LOCKED / "eval_l3_baseline.json",
}

_PATTERN_MAP = {
    "l1": "eval_l1_*.json",
    "l2": "eval_l2_*.json",
    "l3": "eval_l3_*.json",
}


def _load(p: Path) -> dict:
    return json.loads(p.read_text(encoding="utf-8"))


def _flatten_metrics(report: dict) -> dict:
    """把明辨评测报告的 summary 摊平成 {指标名: rate}。

    明辨 summary 结构是嵌套的 {"task_success": {"n":..,"ok":..,"rate":0.89}, ...}，
    这里提取 rate。L1 的报告结构可能是 {"exact": .., ...}，需兼容。
    """
    s = report.get("summary", {})
    out: dict = {}
    for k, v in s.items():
        if isinstance(v, dict) and "rate" in v and v["rate"] is not None:
            out[k] = float(v["rate"])
        elif isinstance(v, (int, float)):
            out[k] = float(v)
    return out


def _latest_current(pattern: str) -> Path | None:
    cands = sorted(DATA.glob(pattern),
                   key=lambda p: p.stat().st_mtime, reverse=True)
    for c in cands:
        if "baseline_locked" not in str(c):
            return c
    return None


def _compare_params(base: dict, cur: dict) -> list:
    diffs = []
    bp, cp = base.get("params", {}), cur.get("params", {})
    if not bp:
        return diffs  # 基线没记 params 就跳过
    for k in sorted(set(bp) | set(cp)):
        if bp.get(k) != cp.get(k):
            diffs.append(f"  params.{k}: 基线={bp.get(k)!r} → 当前={cp.get(k)!r}")
    return diffs


def _metric_stats(report: dict, key: str):
    """从 summary 取 {rate,n,ok}；兼容平铺的 float 指标（无 n/ok）。"""
    s = report.get("summary", {})
    v = s.get(key)
    if isinstance(v, dict) and v.get("rate") is not None:
        return {"rate": float(v["rate"]), "n": v.get("n"), "ok": v.get("ok")}
    if isinstance(v, (int, float)):
        return {"rate": float(v), "n": None, "ok": None}
    return None


def classify_drop(base_report: dict, cur_report: dict, key: str,
                  red_pp: float = L2_TASK_RED, yellow_pp: float = L2_TASK_YELLOW):
    """统计判据：有 n/ok 时用基线 Wilson 95% 下界；否则回退 pp 阈值。

    - 当前点估计 < 基线 Wilson 下界 → 🔴（已超出采样波动，可判定退化）
    - 当前 < 基线但仍在 CI 内 → 🟡（方向性下降，样本量不足以宣判）
    - 否则 🟢
    """
    from scripts.stats import wilson_ci

    b = _metric_stats(base_report, key)
    c = _metric_stats(cur_report, key)
    if not b or not c:
        return None, "缺失指标"
    bn, cn = b.get("n"), c.get("n")
    if bn and cn and b.get("ok") is not None and c.get("ok") is not None:
        blo, _ = wilson_ci(int(b["ok"]), int(bn))
        if c["rate"] < blo - 1e-12:
            return "🔴", f"cur {c['rate']:.4f} < baseline Wilson low {blo:.4f}"
        if c["rate"] < b["rate"] - 1e-12:
            return "🟡", f"cur {c['rate']:.4f} < baseline {b['rate']:.4f} but within CI [{blo:.3f},]"
        return "🟢", f"cur {c['rate']:.4f} >= baseline {b['rate']:.4f}"
    d = c["rate"] - b["rate"]
    lvl = "🔴" if d < -red_pp else ("🟡" if d < -yellow_pp else "🟢")
    return lvl, f"fallback pp Δ{d:+.4f}"


def _gate_l2(base: dict, cur: dict) -> tuple[int, int]:
    """L2 端到端五判对比（统计判据版）。"""
    red = yellow = 0
    print("L2 端到端五判对比（基线 Wilson 95% 下界为红；CI 内下降为黄）：")
    for k in L2_RED_METRICS:
        if k == "refusal_ok":
            rp, yp = L2_REFUSAL_RED, 0.01
        else:
            rp, yp = (L2_TASK_RED, L2_TASK_YELLOW) if k == "task_success" else (L2_HALL_RED, L2_HALL_YELLOW)
        lvl, why = classify_drop(base, cur, k, red_pp=rp, yellow_pp=yp)
        if lvl is None:
            continue
        if lvl == "🔴":
            red += 1
        elif lvl == "🟡":
            yellow += 1
        print(f"  {lvl} {k:<22} {why}")

    print("  （软门禁·方向性信号，只黄不红）")
    for k in L2_YELLOW_METRICS:
        b = _metric_stats(base, k)
        c = _metric_stats(cur, k)
        if not b or not c:
            continue
        d = c["rate"] - b["rate"]
        lvl = "🟢" if d >= 0 else "🟡"
        if lvl == "🟡":
            yellow += 1
        print(f"  {lvl} {k:<22} 基线 {b['rate']:.4f} → 当前 {c['rate']:.4f}  Δ{d:+.4f}")
    return red, yellow


def _gate_l1(base: dict, cur: dict) -> tuple[int, int]:
    """L1 工具选择门禁。关键指标：tool_accuracy（工具准确率，等价 exact）。

    报告结构：summary 里平铺 {"tool_accuracy": 0.943, "param_precision": 1.0, ...}
    """
    red = yellow = 0
    print("L1 工具选择对比：")
    bm = base.get("summary", {})
    cm = cur.get("summary", {})
    for k in ("tool_accuracy", "exact", "param_precision"):
        if k not in bm or k not in cm:
            continue
        d = cm[k] - bm[k]
        lvl = "🔴" if d < -L1_EXACT_RED else ("🟡" if d < -L1_EXACT_YELLOW else "🟢")
        if lvl == "🔴":
            red += 1
        elif lvl == "🟡":
            yellow += 1
        print(f"  {lvl} {k:<22} 基线 {bm[k]:.4f} → 当前 {cm[k]:.4f}  Δ{d:+.4f}")
    if not any(k in bm for k in ("tool_accuracy", "exact", "param_precision")):
        print("  🟡 未找到 tool_accuracy/exact 指标，L1 门禁跳过（需人工确认 L1 报告结构）")
        yellow += 1
    return red, yellow


def _gate_l3(base: dict, cur: dict) -> tuple[int, int]:
    """L3 鲁棒性门禁。报告结构：顶层 {"passed": 11, "total": 11, "assertions": [...]}。

    断言数只能增不能减，减少即红。
    """
    red = yellow = 0
    print("L3 鲁棒性对比（断言只能增不能减）：")
    bp = base.get("passed")
    cp = cur.get("passed")
    if bp is None or cp is None:
        # 兼容某些报告用 summary 嵌套
        bp = base.get("summary", {}).get("passed", base.get("summary", {}).get("ok"))
        cp = cur.get("summary", {}).get("passed", cur.get("summary", {}).get("ok"))
    if bp is None or cp is None:
        print("  🟡 未识别 L3 断言通过数（passed），跳过（需人工确认结构）")
        yellow += 1
        return red, yellow
    d = cp - bp
    lvl = "🔴" if d < 0 else "🟢"
    if lvl == "🔴":
        red += 1
    bt, ct = base.get("total"), cur.get("total")
    tot = f"（total 基线 {bt} → 当前 {ct}）" if bt is not None and ct is not None else ""
    print(f"  {lvl} passed            基线 {bp} → 当前 {cp}  Δ{d:+d} {tot}")
    return red, yellow


def main() -> int:
    ap = argparse.ArgumentParser(description="明辨侧退化门禁")
    ap.add_argument("--layer", required=True, choices=["l1", "l2", "l3"])
    ap.add_argument("--current", default="", help="当前报告路径，缺省取 .data 下最新")
    ap.add_argument("--baseline", default="", help="基线路径，缺省取 baseline_locked 对应层")
    args = ap.parse_args()

    base_p = Path(args.baseline) if args.baseline else _BASELINE_MAP[args.layer]
    if not base_p.exists():
        print(f"🔴 找不到基线文件：{base_p}（需先锁定基线）")
        return 1

    cur_p = Path(args.current) if args.current else _latest_current(_PATTERN_MAP[args.layer])
    if not cur_p or not cur_p.exists():
        print(f"🔴 找不到当前报告（{args.layer}），请先跑评测或用 --current 指定")
        return 1

    base, cur = _load(base_p), _load(cur_p)
    print(f"门禁层：{args.layer}\n基线：{base_p}\n当前：{cur_p}\n")

    red = yellow = 0
    pdiffs = _compare_params(base, cur)
    if pdiffs:
        yellow += 1
        print("🟡 配置指纹不一致（两份报告可能不可比）：")
        print("\n".join(pdiffs) + "\n")

    if args.layer == "l2":
        r, y = _gate_l2(base, cur)
    elif args.layer == "l1":
        r, y = _gate_l1(base, cur)   # L1 直接读 summary 平铺
    else:
        r, y = _gate_l3(base, cur)   # L3 直接读顶层 passed/total
    red += r
    yellow += y

    verdict = "🔴 红（退化，阻断）" if red else ("🟡 黄（需人工看一眼）" if yellow else "🟢 绿（无退化）")
    print(f"\n结论：{verdict}")
    return 1 if red else 0


if __name__ == "__main__":
    sys.exit(main())
