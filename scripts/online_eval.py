# -*- coding: utf-8 -*-
"""在线影子评测：从真实线上 messages 分层采样 + 汇总质量信号（第一版：采样/脱敏/指标）。

采样优先级（失败优先）：
  1. 有差评 feedback.rating=-1 的消息
  2. meta.degradation 非空的降级消息
  3. 其余最近 assistant 消息
产出 JSONL（默认 .data/online_eval_samples_<ts>.jsonl），供离线人工/LLM 复核。
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

# 支持 `python scripts/online_eval.py` 直接运行（sys.path[0] 是 scripts/ 而不是项目根）
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _meta_of(row: Dict[str, Any]) -> Dict[str, Any]:
    m = row.get("meta") or {}
    if isinstance(m, str):
        try:
            m = json.loads(m)
        except Exception:  # noqa: BLE001
            m = {}
    return m if isinstance(m, dict) else {}


def sample_messages(limit: int = 50, tiers: Optional[Sequence[str]] = None,
                    assistant_only: bool = True) -> List[Dict[str, Any]]:
    """从当前库取线上消息，按「差评 > 降级 > 最新」优先级采样。"""
    import sqlalchemy as sa

    from src.db import engine as db
    from src.db.engine import feedback as fb
    from src.db.engine import messages as m

    stmt = sa.select(m).order_by(m.c.id.desc()).limit(limit * 5)
    if assistant_only:
        stmt = stmt.where(m.c.role == "assistant")
    if tiers:
        stmt = stmt.where(m.c.tier.in_(list(tiers)))
    rows = db.fetch_all(stmt)

    neg = set()
    try:
        neg = {r["message_id"] for r in
               db.fetch_all(sa.select(fb).where(fb.c.rating == -1))}
    except Exception:  # noqa: BLE001 表不存在/无反馈时降级为空集合
        pass

    def _priority(row: Dict[str, Any]) -> tuple:
        meta = _meta_of(row)
        p = 0 if row.get("id") in neg else (1 if meta.get("degradation") else 2)
        # 同级内按 id 倒序（越新越优先）
        return (p, -int(row.get("id") or 0))

    rows.sort(key=_priority)
    return rows[:limit]


def summarize(rows: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """汇总采样质量信号：数量、降级率、按档位、延迟均值/P95（有 elapsed_sec 才算）。"""
    n = len(rows)
    by_tier: Dict[str, int] = {}
    degraded = 0
    elapsed: List[float] = []
    for r in rows:
        t = r.get("tier") or ""
        by_tier[t] = by_tier.get(t, 0) + 1
        meta = _meta_of(r)
        if meta.get("degradation"):
            degraded += 1
        e = meta.get("elapsed_sec")
        if isinstance(e, (int, float)):
            elapsed.append(float(e))
    elapsed.sort()

    def _p95(xs: List[float]) -> Optional[float]:
        if not xs:
            return None
        idx = min(len(xs) - 1, int(round(0.95 * (len(xs) - 1))))
        return round(xs[idx], 3)

    return {"n": n, "by_tier": by_tier,
            "degraded": degraded,
            "degraded_rate": round(degraded / n, 4) if n else 0.0,
            "avg_elapsed_sec": round(sum(elapsed) / len(elapsed), 3) if elapsed else None,
            "p95_elapsed_sec": _p95(elapsed)}


def main() -> int:
    ap = argparse.ArgumentParser(description="在线影子评测采样")
    ap.add_argument("--limit", type=int, default=50)
    ap.add_argument("--tiers", default="", help="逗号分隔，如 direct,rag")
    args = ap.parse_args()
    tiers = [t for t in args.tiers.split(",") if t] or None

    from src.db import engine as dbeng
    dbeng.init_db()
    rows = sample_messages(limit=args.limit, tiers=tiers)
    out = Path(".data") / f"online_eval_samples_{time.strftime('%Y%m%d_%H%M%S')}.jsonl"
    out.parent.mkdir(exist_ok=True)
    with open(out, "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps({"id": r.get("id"), "session_id": r.get("session_id"),
                                "tier": r.get("tier"), "content": r.get("content"),
                                "meta": _meta_of(r)}, ensure_ascii=False, default=str) + "\n")
    print(json.dumps({"out": str(out), **summarize(rows)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
