# -*- coding: utf-8 -*-
"""在线反馈闭环（feedback 表 + repo + API + collect_badcases）独立单测。"""
import pytest


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    db_file = tmp_path / "test_feedback.db"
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


def _seed():
    from src.db import repo
    a = repo.create_user("alice")
    b = repo.create_user("bob")
    sid = repo.create_session(a["user"]["id"], "t")["id"]
    mid = repo.add_message(sid, a["user"]["id"], "assistant", "回答内容", tier="direct")
    return a, b, sid, mid


def test_add_feedback_upsert_single_row():
    from src.db import repo
    a, _, sid, mid = _seed()
    uid = a["user"]["id"]
    fb1 = repo.add_feedback(uid, mid, -1, "不对", "wrong_fact")
    assert fb1["rating"] == -1 and fb1["session_id"] == sid
    fb2 = repo.add_feedback(uid, mid, 1, "改主意了", "ok")
    assert fb2["id"] == fb1["id"], "同用户同消息应 upsert 不新增"
    rows = repo.list_feedback(limit=10)
    assert len(rows) == 1 and rows[0]["rating"] == 1


def test_feedback_rejects_other_users_message():
    from src.db import repo
    a, b, _, mid = _seed()
    with pytest.raises(repo.Forbidden):
        repo.add_feedback(b["user"]["id"], mid, -1)


def test_feedback_missing_message_not_found():
    from src.db import repo
    a, _, _, _ = _seed()
    with pytest.raises(repo.NotFound):
        repo.add_feedback(a["user"]["id"], 999999, -1)


def test_feedback_invalid_rating_raises():
    from src.db import repo
    a, _, _, mid = _seed()
    with pytest.raises(ValueError):
        repo.add_feedback(a["user"]["id"], mid, 0)


def test_feedback_api_flow_and_permissions(monkeypatch):
    from fastapi.testclient import TestClient

    from src.api.server import app
    from src import config as _cfg

    monkeypatch.setattr(_cfg.settings, "admin_token", "adm-token")
    monkeypatch.setattr(_cfg.settings, "allow_anonymous", False)  # 本地 .env 可能开了匿名，这里锁成关
    a, b, sid, mid = _seed()
    with TestClient(app) as client:
        h_a = {"X-API-Key": a["api_key"]}
        h_b = {"X-API-Key": b["api_key"]}

        # 未登录 → 401
        assert client.post(f"/v1/messages/{mid}/feedback", json={"rating": 1}).status_code == 401
        # 正常提交
        r = client.post(f"/v1/messages/{mid}/feedback", headers=h_a,
                        json={"rating": 1, "comment": "有用"})
        assert r.status_code == 200
        assert r.json()["feedback"]["rating"] == 1
        # 别人评价我的消息 → 403
        r = client.post(f"/v1/messages/{mid}/feedback", headers=h_b, json={"rating": -1})
        assert r.status_code == 403
        # 非法 rating → 400
        r = client.post(f"/v1/messages/{mid}/feedback", headers=h_a, json={"rating": 0})
        assert r.status_code == 400
        # 消息不存在 → 404
        r = client.post("/v1/messages/999999/feedback", headers=h_a, json={"rating": -1})
        assert r.status_code == 404
        # 管理端列表：无令牌 403，有令牌 200 且只看到 1 条
        assert client.get("/v1/feedback").status_code == 403
        r = client.get("/v1/feedback", headers={"X-Admin-Token": "adm-token"})
        assert r.status_code == 200 and r.json()["count"] == 1


def test_collect_badcases_scrubs_pii_and_dedupes():
    from scripts.collect_badcases import (build_case, collect_negative_feedback,
                                          dedupe_cases, scrub_pii)

    assert scrub_pii("电话 13800138000 邮箱 a@b.com 身份证 110101199001011234") \
        == "电话 [PHONE] 邮箱 [EMAIL] 身份证 [IDCARD]"

    case = build_case({"id": 1, "message_id": 2, "session_id": "s1", "user_id": "u1",
                       "rating": -1, "comment": "联系我 13800138000", "reason_tag": "wrong"},
                      {"content": "答案 abc 110101199001011234", "tier": "direct", "meta": {}},
                      "问题 邮箱 x@y.com")
    assert "[PHONE]" in case["comment"] and "[IDCARD]" in case["answer"]
    assert "[EMAIL]" in case["question"]
    assert dedupe_cases([case, dict(case)]) == [case]

    from src.db import repo
    a, _, sid, mid = _seed()
    repo.add_feedback(a["user"]["id"], mid, -1, "bad")
    got = collect_negative_feedback(limit=10)
    assert len(got) == 1 and got[0]["rating"] == -1
    assert got[0]["provenance"]["message_id"] == mid
    assert got[0]["question"] == ""  # 没有前序 user 消息
