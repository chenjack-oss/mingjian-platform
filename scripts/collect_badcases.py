# -*- coding: utf-8 -*-
"""在线 bad case 回流：用户差评 / 异常降级消息 → 脱敏 → 去重 → 回归评测集。

用法：
    python scripts/collect_badcases.py --out scripts/eval_set_regression.jsonl --limit 100
    python scripts/collect_badcases.py --out ... --include-degraded
产出 JSONL 每行带 provenance（来源 feedback_id / message_id / session_id），
方便复盘/审计时回溯「这条回归题是哪个用户哪次真实会话来的」。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

_PHONE_RE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_IDCARD_RE = re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)")


def scrub_pii(text: str) -> str:
    """把手机号/邮箱/身份证号替换为占位符（防止回流集把用户隐私写进仓库）。"""
    s = str(text or "")
    s = _PHONE_RE.sub("[PHONE]", s)
    s = _EMAIL_RE.sub("[EMAIL]", s)
    s = _IDCARD_RE.sub("[IDCARD]", s)
    return s


def _prev_question(msgs: List[Dict[str, Any]], assistant_id: int) -> str:
    """在同会话消息序列里找 assistant 消息之前最近的一条 user 提问。"""
    q = ""
    for m in msgs:
        try:
            mid = int(m.get("id") or 0)
        except (TypeError, ValueError):
            continue
        if mid >= int(assistant_id):
            break
        if m.get("role") == "user":
            q = m.get("content") or ""
    return q


def build_case(fb: Dict[str, Any], msg: Dict[str, Any], question: str) -> Dict[str, Any]:
    """把一条 feedback + 对应消息组装成回流用例（全部文本过 PII 清洗）。"""
    meta = msg.get("meta") or {}
    if isinstance(meta, str):
        try:
            meta = json.loads(meta)
        except Exception:  # noqa: BLE001
            meta = {}
    return {
        "id": f"FB-{fb.get('id')}",
        "source": "feedback",
        "rating": fb.get("rating"),
        "comment": scrub_pii(fb.get("comment") or ""),
        "reason_tag": scrub_pii(fb.get("reason_tag") or ""),
        "question": scrub_pii(question),
        "answer": scrub_pii(msg.get("content") or ""),
        "tier": msg.get("tier") or "",
        "degradation": meta.get("degradation") or "",
        "answer_level": meta.get("answer_level") or "",
        "created_at": str(fb.get("created_at") or ""),
        "provenance": {"feedback_id": fb.get("id"), "message_id": fb.get("message_id"),
                       "session_id": fb.get("session_id"), "user_id": fb.get("user_id")},
    }


def dedupe_cases(cases: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """按 (question, answer) 哈希去重，保留先出现的一条。"""
    seen = set()
    out = []
    for c in cases:
        h = hashlib.sha1(f"{c.get('question','')}\n{c.get('answer','')}".encode("utf-8")).hexdigest()
        if h in seen:
            continue
        seen.add(h)
        out.append(c)
    return out


def collect_negative_feedback(limit: int = 100) -> List[Dict[str, Any]]:
    """从 DB 取差评并组装（需要已 init_db 的当前配置库）。"""
    from src.db import repo

    out: List[Dict[str, Any]] = []
    for fb in repo.list_feedback(limit=limit, rating=-1):
        try:
            msg = repo.get_message(fb["user_id"], int(fb["message_id"]))
            msgs = repo.list_messages(fb["user_id"], fb["session_id"])
            question = _prev_question(msgs, int(fb["message_id"]))
        except Exception:  # noqa: BLE001 消息被删/脏数据跳过，不中断回流
            continue
        out.append(build_case(fb, msg, question))
    return out


def collect_degraded_messages(limit: int = 100) -> List[Dict[str, Any]]:
    """取带 degradation 的 assistant 消息（降级也是 bad case 候选）。"""
    import sqlalchemy as sa

    from src.db import engine as db
    from src.db.engine import messages as m

    rows = db.fetch_all(sa.select(m).where(m.c.role == "assistant")
                        .order_by(m.c.id.desc()).limit(limit * 5))
    out: List[Dict[str, Any]] = []
    for r in rows:
        meta = r.get("meta") or {}
        if isinstance(meta, str):
            try:
                meta = json.loads(meta)
            except Exception:  # noqa: BLE001
                meta = {}
        if not meta.get("degradation"):
            continue
        # 找前一条 user 提问
        msgs = db.fetch_all(sa.select(m).where(m.c.session_id == r["session_id"])
                            .where(m.c.id <= r["id"]).order_by(m.c.id.asc()))
        q = _prev_question(msgs, int(r["id"]))
        case = build_case({"id": None, "message_id": r["id"], "session_id": r["session_id"],
                           "user_id": r["user_id"], "rating": -1, "comment": "",
                           "reason_tag": "degraded", "created_at": r.get("created_at")},
                          r, q)
        case["id"] = f"DG-{r['id']}"
        case["source"] = "degraded"
        out.append(case)
        if len(out) >= limit:
            break
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="在线 bad case 回流 → eval_set_regression.jsonl")
    ap.add_argument("--out", default=str(Path(__file__).resolve().parent / "eval_set_regression.jsonl"))
    ap.add_argument("--limit", type=int, default=100)
    ap.add_argument("--include-degraded", action="store_true")
    args = ap.parse_args()

    from src.db import engine as dbeng
    dbeng.init_db()

    cases = collect_negative_feedback(limit=args.limit)
    if args.include_degraded:
        cases += collect_degraded_messages(limit=args.limit)
    cases = dedupe_cases(cases)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    with open(out, "w", encoding="utf-8") as f:
        for c in cases:
            f.write(json.dumps(c, ensure_ascii=False, default=str) + "\n")
    print(f"回流 {len(cases)} 条 → {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
