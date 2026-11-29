# -*- coding: utf-8 -*-
"""续跑字段白名单修复验证：update_task 必须能写 checkpoint_id / interrupt_payload。

背景：mark_interrupted 靠 update_task 把断点写进 tasks 表，之前白名单不含这两个字段
导致被静默丢弃 → 中断后 tasks 表没有 checkpoint_id → 续跑恒判 failure。
"""
import pytest


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    db_file = tmp_path / "test_task.db"
    monkeypatch.setenv("MJ_DB_URL", f"sqlite:///{db_file}")
    from src import config as _cfg
    monkeypatch.setattr(_cfg.settings, "db_url", f"sqlite:///{db_file}")
    from src.db import engine as dbeng
    dbeng._engine = None
    dbeng._initialized = False
    dbeng.init_db()
    yield
    dbeng._engine = None
    dbeng._initialized = False


def test_update_task_写checkpoint_断点():
    from src.db import repo

    t = repo.create_task("u1", "s1", "tool", "查询订单")
    assert t["checkpoint_id"] is None          # 初始无断点
    assert t["interrupt_payload"] is None

    repo.update_task(t["id"], status="interrupted",
                     checkpoint_id="ck_123",
                     interrupt_payload={"plan": ["a", "b"]})

    t2 = repo.get_task(t["id"])
    assert t2["status"] == "interrupted"
    assert t2["checkpoint_id"] == "ck_123"     # 断点写进去了
    assert t2["interrupt_payload"] == {"plan": ["a", "b"]}


def test_mark_interrupted_写断点():
    from src.db import repo
    from src.tasks import dispatch

    t = repo.create_task("u1", "s1", "tool", "查询订单")
    dispatch.mark_interrupted("u1", t["id"], "ck_abc", {"plan": ["x"]})

    t2 = repo.get_task(t["id"])
    assert t2["checkpoint_id"] == "ck_abc"
    assert t2["interrupt_payload"] == {"plan": ["x"]}


def test_update_task_空payload不丢其他字段():
    from src.db import repo

    t = repo.create_task("u1", "s1", "tool", "查询订单")
    repo.update_task(t["id"], status="running", celery_id="celery-1")
    repo.update_task(t["id"], status="interrupted", checkpoint_id="ck_1",
                     interrupt_payload=None)
    t2 = repo.get_task(t["id"])
    assert t2["checkpoint_id"] == "ck_1"
    assert t2["interrupt_payload"] is None     # 空 payload 清空
    assert t2["celery_id"] == "celery-1"       # 其他字段不被覆盖
