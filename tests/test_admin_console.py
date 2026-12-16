# -*- coding: utf-8 -*-
"""管理后台单测：用户列表不泄露密钥哈希 / 建用户与轮换 Key 流程 / 前端管理页契约。"""
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    db_file = tmp_path / "test_admin.db"
    storage = tmp_path / "files"
    monkeypatch.setenv("MJ_DB_URL", f"sqlite:///{db_file}")
    monkeypatch.setenv("MJ_STORAGE_ROOT", str(storage))
    from src import config as _cfg
    monkeypatch.setattr(_cfg.settings, "db_url", f"sqlite:///{db_file}")
    monkeypatch.setattr(_cfg.settings, "storage_root", str(storage))
    monkeypatch.setattr(_cfg.settings, "admin_token", "adm-test-token")
    monkeypatch.setattr(_cfg.settings, "cache_enabled", False)
    monkeypatch.setattr(_cfg.settings, "rate_enabled", False)
    from src.db import engine as dbeng
    dbeng._engine = None
    dbeng._initialized = False
    dbeng.init_db()
    yield
    dbeng._engine = None
    dbeng._initialized = False


def test_public_user_strips_both_key_hashes():
    from src.api.server import _public_user

    row = {"id": "u_1", "name": "alice", "role": "employee", "status": "active",
           "api_key_prefix": "mj_1234", "api_key_hash": "hash-main",
           "prev_key_hash": "hash-old", "expires_at": None}
    out = _public_user(row)
    assert "api_key_hash" not in out
    assert "prev_key_hash" not in out
    assert out["api_key_prefix"] == "mj_1234"


def test_admin_user_endpoints_acl_and_key_rotation():
    from fastapi.testclient import TestClient
    from src.api.server import app

    hdr = {"X-Admin-Token": "adm-test-token"}
    with TestClient(app) as client:
        # 无令牌 / 错令牌拒绝
        assert client.get("/v1/users").status_code in (401, 403)
        assert client.get("/v1/users", headers={"X-Admin-Token": "wrong"}).status_code in (401, 403)

        # 建用户：明文 key 只返回这一次
        r = client.post("/v1/users", headers=hdr,
                        json={"name": "临时员工", "role": "employee"})
        assert r.status_code == 200, r.text
        created = r.json()
        key1 = created["api_key"]
        uid = created["user"]["id"]
        assert key1.startswith("mj_")
        assert "api_key_hash" not in created["user"]

        # 列表：不返回任何哈希/明文
        r2 = client.get("/v1/users", headers=hdr)
        assert r2.status_code == 200
        users = r2.json()["users"]
        u = [x for x in users if x["id"] == uid][0]
        assert "api_key_hash" not in u and "prev_key_hash" not in u
        assert "api_key" not in u

        # 轮换 key：返回新明文，库里旧 key 进入宽限期（prev_key_hash 不外泄）
        r3 = client.post("/v1/users/rotate-key", headers=hdr, json={"user_id": uid})
        assert r3.status_code == 200, r3.text
        key2 = r3.json()["api_key"]
        assert key2 != key1
        r4 = client.get("/v1/users", headers=hdr)
        u2 = [x for x in r4.json()["users"] if x["id"] == uid][0]
        assert "prev_key_hash" not in u2 and "api_key_hash" not in u2
        assert key2.startswith(u2["api_key_prefix"])

        # 不存在的用户轮换 → 404
        assert client.post("/v1/users/rotate-key", headers=hdr,
                           json={"user_id": "u_missing"}).status_code == 404


def test_admin_feedback_endpoint_and_ui_contract():
    from fastapi.testclient import TestClient
    from src.api.server import app
    from src.db import repo

    u = repo.create_user("fb_user", "employee")
    uid = u["user"]["id"]
    sid = repo.create_session(uid, "t")["id"]
    m1 = repo.add_message(sid, uid, "assistant", "好答案", tier="auto", meta={})
    m2 = repo.add_message(sid, uid, "assistant", "差答案", tier="auto", meta={})
    repo.add_feedback(uid, m1, 1, comment="清楚", reason_tag="accurate")
    repo.add_feedback(uid, m2, -1, comment="<b>不对</b>", reason_tag="wrong")

    hdr = {"X-Admin-Token": "adm-test-token"}
    with TestClient(app) as client:
        assert client.get("/v1/feedback").status_code in (401, 403)
        r = client.get("/v1/feedback?limit=50", headers=hdr)
        assert r.status_code == 200, r.text
        data = r.json()
        assert data["count"] == 2
        assert {f["rating"] for f in data["feedback"]} == {1, -1}
        bad = client.get("/v1/feedback?rating=0", headers=hdr)
        assert bad.status_code == 400
        neg = client.get("/v1/feedback?rating=-1", headers=hdr).json()
        assert neg["count"] == 1 and neg["feedback"][0]["comment"] == "<b>不对</b>"

    html = (Path(__file__).resolve().parents[1] / "src" / "web" / "index_v2.html").read_text(
        encoding="utf-8")
    assert "admLoadFeedback" in html and "admFbFilter" in html and "admFbSummary" in html
    assert "/v1/feedback?limit=100" in html
    assert "esc(f.comment || '-')" in html, "反馈备注必须转义（用户输入）"
    assert "👍 有用" in html and "👎 没用" in html
    assert "admLoadFeedback();" in html, "加载令牌后应同时刷新用户与反馈"


def test_admin_console_frontend_contract():
    html = (Path(__file__).resolve().parents[1] / "src" / "web" / "index_v2.html").read_text(
        encoding="utf-8")
    assert 'id="navAdmin"' in html and 'id="view-admin"' in html
    assert "me.user.role) || ''" in html and "meRole === 'admin'" in html
    assert "X-Admin-Token" in html and "sessionStorage" in html
    assert "localStorage.setItem(ADM_TOK" not in html, "管理员令牌不能进 localStorage"
    assert "/v1/users/rotate-key" in html
    assert "加载用户列表" in html and "创建并签发 Key" in html and "轮换 Key" in html
    assert "只显示这一次" in html
    assert "文档上传/删除/重建索引需在 Agentic RAG 服务侧维护" in html
