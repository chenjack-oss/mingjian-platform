# -*- coding: utf-8 -*-
"""Judge 人工校准：从评测报告导出标注模板 → 人工填 label → 计算 Cohen's κ / Spearman。

为什么要做：LLM-as-Judge 只是另一个模型，不校准就无法证明「judge 判对 = 人判对」。
用法：
    # 1) 从 L2 报告导出一份待人工标注的 jsonl（每行 judge 标签已知、human 留空）
    python scripts/judge_calibration.py --report .data/eval_l2_xxx.json --export labels.jsonl
    # 2) 人工把 human 值填成 true/false 后计算一致率
    python scripts/judge_calibration.py --compute labels.jsonl
    # 可选：--min-kappa 0.6 时 κ 不达标返回 1（可作准入门槛）
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Sequence, Tuple


def cohen_kappa(a: Sequence[Any], b: Sequence[Any]) -> float:
    """Cohen's κ（分类标签一致性）。n=0 返回 0；只有单一标签且完全一致返回 1。"""
    if len(a) != len(b):
        raise ValueError("a/b 长度不一致")
    n = len(a)
    if n == 0:
        return 0.0
    labels = set(a) | set(b)
    po = sum(1 for x, y in zip(a, b) if x == y) / n
    pe = sum((list(a).count(l) / n) * (list(b).count(l) / n) for l in labels)
    if abs(1.0 - pe) < 1e-12:
        return 1.0 if po == 1.0 else 0.0
    return round((po - pe) / (1.0 - pe), 4)


def _ranks(vals: Sequence[float]) -> List[float]:
    """平均秩（处理并列）。"""
    order = sorted(range(len(vals)), key=lambda i: vals[i])
    ranks = [0.0] * len(vals)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and vals[order[j + 1]] == vals[order[i]]:
            j += 1
        avg = (i + j) / 2.0 + 1.0
        for k in range(i, j + 1):
            ranks[order[k]] = avg
        i = j + 1
    return ranks


def spearman(x: Sequence[float], y: Sequence[float]) -> float:
    """Spearman 秩相关（无第三方依赖）。常数序列/样本<2 返回 0。"""
    if len(x) != len(y):
        raise ValueError("x/y 长度不一致")
    if len(x) < 2:
        return 0.0
    rx, ry = _ranks(x), _ranks(y)
    mx, my = sum(rx) / len(rx), sum(ry) / len(ry)
    num = sum((a - mx) * (b - my) for a, b in zip(rx, ry))
    dx = sum((a - mx) ** 2 for a in rx) ** 0.5
    dy = sum((b - my) ** 2 for b in ry) ** 0.5
    if dx == 0 or dy == 0:
        return 0.0
    return round(num / (dx * dy), 4)


def export_template(report: Dict[str, Any], metric: str = "task_success") -> List[Dict[str, Any]]:
    """从 L2 报告 per_q 抽出 (id,tier,judge) 行，human 留空给人工标注。"""
    out = []
    for q in report.get("per_q", []):
        if q.get("judge_missing"):
            continue
        if metric not in q or q[metric] is None:
            continue
        out.append({"id": q.get("id"), "tier": q.get("tier"),
                    "judge": bool(q[metric]), "human": None})
    return out


def compute_report(rows: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """计算 judge vs human 一致率与 κ（human 为空的行忽略）。"""
    pairs = []
    for r in rows:
        if r.get("human") is None:
            continue
        human = r["human"]
        if isinstance(human, str):
            human = human.strip().lower() in ("1", "true", "yes", "y", "是", "对")
        pairs.append((bool(r.get("judge")), bool(human)))
    if not pairs:
        return {"n": 0, "kappa": None, "agreement": None}
    a = [p[0] for p in pairs]
    b = [p[1] for p in pairs]
    agree = sum(1 for x, y in pairs if x == y) / len(pairs)
    return {"n": len(pairs), "kappa": cohen_kappa(a, b),
            "agreement": round(agree, 4)}


def main() -> int:
    ap = argparse.ArgumentParser(description="Judge 人工校准")
    ap.add_argument("--report", help="L2 报告 JSON（--export 时需要）")
    ap.add_argument("--export", help="导出标注模板到该 jsonl 路径")
    ap.add_argument("--compute", help="计算已标注 jsonl 的 κ")
    ap.add_argument("--metric", default="task_success")
    ap.add_argument("--min-kappa", type=float, default=0.0)
    args = ap.parse_args()

    if args.export:
        if not args.report:
            print("❌ --export 需要同时给 --report")
            return 1
        rep = json.loads(Path(args.report).read_text(encoding="utf-8"))
        rows = export_template(rep, metric=args.metric)
        out = Path(args.export)
        out.parent.mkdir(parents=True, exist_ok=True)
        with open(out, "w", encoding="utf-8") as f:
            for r in rows:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
        print(f"导出 {len(rows)} 条待标注 → {out}（把 human 填 true/false 后运行 --compute）")
        return 0

    if args.compute:
        rows = [json.loads(l) for l in open(args.compute, encoding="utf-8") if l.strip()]
        res = compute_report(rows)
        print(json.dumps(res, ensure_ascii=False))
        if res["kappa"] is not None and res["kappa"] < args.min_kappa:
            print(f"🔴 κ={res['kappa']} < min_kappa={args.min_kappa}")
            return 1
        return 0

    ap.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
