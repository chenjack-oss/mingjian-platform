# -*- coding: utf-8 -*-
"""M7/B6 记忆自动清理（list_stale_episodes + cleanup_stale_episodes）验证。"""
import datetime as dt

import pytest


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    db_file = tmp_path / "test_mem.db"
    monkeypatch.setenv("MJ_DB_URL", f"sqlite:///{db_file}")
    monkeypatch.setenv("MJ_EMBEDDING_BACKEND", "mock")
    from src import config as _cfg
    monkeypatch.setattr(_cfg.settings, "db_url", f"sqlite:///{db_file}")
    from src.db import engine as dbeng
    dbeng._engine = None
    dbeng._initialized = False
    dbeng.init_db()
    yield
    dbeng._engine = None
    dbeng._initialized = False


def _seed(monkeypatch):
    """seed 三条 episode：已反思过期 / 未反思过期 / 已反思未过期。"""
    import sqlalchemy as sa
    from src.db import repo
    from src.db import engine as db
    from src.db.engine import memories

    old = dt.datetime.now() - dt.timedelta(days=60)
    e1 = repo.upsert_memory("u1", "user", "episode", "旧-已反思-过期")
    e2 = repo.upsert_memory("u1", "user", "episode", "旧-未反思")
    e3 = repo.upsert_memory("u1", "user", "episode", "新-已反思-未过期")

    # e1：已反思 + 60 天前
    db.execute(memories.update().where(memories.c.id == e1)
               .values(reflected_at=sa.func.now(), created_at=old))
    # e2：未反思（reflected_at 保持 NULL）+ 60 天前
    db.execute(memories.update().where(memories.c.id == e2)
               .values(created_at=old))
    # e3：已反思 + 现在（未过期）
    db.execute(memories.update().where(memories.c.id == e3)
               .values(reflected_at=sa.func.now()))
    return e1, e2, e3


def test_list_stale_episodes_只返回已反思过期(monkeypatch):
    from src.db import repo
    e1, e2, e3 = _seed(monkeypatch)

    stale = repo.list_stale_episodes("u1", "user", max_age_days=30)
    ids = [r["id"] for r in stale]
    assert e1 in ids
    assert e2 not in ids      # 未反思不清理
    assert e3 not in ids      # 未过期不清理


def test_cleanup_清理已反思过期(monkeypatch):
    from src.db import repo
    from src.agent import memory
    e1, e2, e3 = _seed(monkeypatch)

    cleaned = memory.cleanup_stale_episodes("u1", max_age_days=30)
    assert cleaned == 1       # 只清理 e1

    remain = [m["id"] for m in repo.list_memories("u1", "user", limit=100)]
    assert e1 not in remain   # e1 被删
    assert e2 in remain       # 未反思保留
    assert e3 in remain       # 未过期保留


def test_cleanup_不清理未反思即使过期(monkeypatch):
    from src.db import repo
    from src.agent import memory

    import sqlalchemy as sa
    from src.db import engine as db
    from src.db.engine import memories

    old = dt.datetime.now() - dt.timedelta(days=90)
    e = repo.upsert_memory("u1", "user", "episode", "超旧但未反思")
    db.execute(memories.update().where(memories.c.id == e)
               .values(created_at=old))   # 未反思（reflected_at NULL）

    cleaned = memory.cleanup_stale_episodes("u1", max_age_days=30)
    assert cleaned == 0       # 未反思的不清，即使过期 90 天
    remain = [m["id"] for m in repo.list_memories("u1", "user", limit=100)]
    assert e in remain
