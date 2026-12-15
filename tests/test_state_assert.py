# -*- coding: utf-8 -*-
"""state_assert 终态断言工具单测：快照 hash / compare / DB 集成。"""
import pytest


def test_snapshot_and_compare_detects_changes():
    from scripts.state_assert import compare, snapshot
    b = snapshot({"docs": [{"id": 1, "v": "a"}], "msgs": [{"id": 1}]})
    a = snapshot({"docs": [{"id": 1, "v": "b"}], "msgs": [{"id": 1}]})
    ok, rep = compare(b, a, expect_changed=["docs"], expect_unchanged=["msgs"])
    assert ok and rep["changed"] == ["docs"]
    ok2, rep2 = compare(b, a, expect_unchanged=["docs"])
    assert not ok2 and "期望不变却被改: docs" in rep2["reasons"]


def test_compare_missing_expected_change_fails():
    from scripts.state_assert import compare, snapshot
    s = snapshot({"docs": [{"id": 1}]})
    ok, rep = compare(s, s, expect_changed=["docs"])
    assert not ok and "期望变更但未变: docs" in rep["reasons"]


def test_snapshot_detects_row_order_sensitivity_and_hash_stability():
    from scripts.state_assert import snapshot
    x = snapshot({"t": [{"id": 1}, {"id": 2}]})
    y = snapshot({"t": [{"id": 2}, {"id": 1}]})
    assert x["t"]["hash"] != y["t"]["hash"], "行顺序不同应视为不同快照（调用方需按主键排序）"


@pytest.fixture()
def _db(tmp_path, monkeypatch):
    db_file = tmp_path / "sa.db"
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


def test_snapshot_db_end_to_end(_db):
    from scripts.state_assert import compare, snapshot_db
    from src.db import repo
    a = repo.create_user("alice")
    sid = repo.create_session(a["user"]["id"], "s")["id"]
    before = snapshot_db(["messages"])
    repo.add_message(sid, a["user"]["id"], "assistant", "hello")
    after = snapshot_db(["messages"])
    ok, rep = compare(before, after, expect_changed=["messages"])
    assert ok and rep["changed"] == ["messages"]
