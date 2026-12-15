# -*- coding: utf-8 -*-
"""online_eval 采样与汇总单测（临时 SQLite，不调 LLM）。"""
import pytest


@pytest.fixture()
def _db(tmp_path, monkeypatch):
    db_file = tmp_path / "online.db"
    monkeypatch.setenv("MJ_DB_URL", f"sqlite:///{db_file}")
    from src import config as cfg
    monkeypatch.setattr(cfg.settings, "db_url", f"sqlite:///{db_file}")
    from src.db import engine as dbeng
    dbeng._engine = None
    dbeng._initialized = False
    dbeng.init_db()
    yield
    dbeng._engine = None
    dbeng._initialized = False


def _seed():
    from src.db import repo
    a = repo.create_user("alice")
    uid = a["user"]["id"]
    sid = repo.create_session(uid, "s")["id"]
    m_ok = repo.add_message(sid, uid, "assistant", "ok", tier="direct",
                            meta={"elapsed_sec": 1.0})
    m_deg = repo.add_message(sid, uid, "assistant", "degraded", tier="rag",
                             meta={"degradation": "rag_no_evidence", "elapsed_sec": 3.0})
    m_neg = repo.add_message(sid, uid, "assistant", "bad", tier="direct",
                             meta={"elapsed_sec": 5.0})
    repo.add_feedback(uid, m_neg, -1, "不对")
    return sid, m_ok, m_deg, m_neg


def test_sample_priority_negative_then_degraded_then_recent(_db):
    from scripts.online_eval import sample_messages
    sid, m_ok, m_deg, m_neg = _seed()
    rows = sample_messages(limit=2)
    assert [r["id"] for r in rows][0] == m_neg, "差评消息应最优先"
    assert rows[1]["id"] == m_deg, "其次应是降级消息"


def test_sample_tier_filter(_db):
    from scripts.online_eval import sample_messages
    sid, m_ok, m_deg, m_neg = _seed()
    rows = sample_messages(limit=10, tiers=["rag"])
    assert [r["id"] for r in rows] == [m_deg]


def test_summarize_metrics(_db):
    from scripts.online_eval import sample_messages, summarize
    sid, *_ = _seed()
    res = summarize(sample_messages(limit=10))
    assert res["n"] == 3
    assert res["degraded"] == 1
    assert res["by_tier"] == {"direct": 2, "rag": 1}
    assert res["avg_elapsed_sec"] == pytest.approx(3.0)
    assert res["p95_elapsed_sec"] is not None


def test_online_eval_cli_entrypoint(_db):
    """脚本以子进程方式直接跑也必须能找到 src（修复过 No module named src）。"""
    import os
    import subprocess
    import sys
    from pathlib import Path

    _seed()
    root = Path(__file__).resolve().parents[1]
    r = subprocess.run([sys.executable, str(root / "scripts" / "online_eval.py"), "--limit", "2"],
                       cwd=str(root), capture_output=True, text=True, env=dict(os.environ), timeout=60)
    assert r.returncode == 0, r.stderr
    assert "online_eval_samples" in r.stdout
