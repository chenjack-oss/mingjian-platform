# -*- coding: utf-8 -*-
"""接入方 · 应用（D3-4）单测：apps/app_keys + 应用 Key 认证 + scope 守卫 + 应用配额。

覆盖：
  1. scope 目录与「路径 → scope」纯函数判定（默认拒 / 豁免 / 规范化）
  2. 应用管理 API（admin token）：CRUD、校验、审计
  3. 应用 Key 生命周期：签发（明文只现一次）、前缀、无哈希外泄、轮换宽限期、吊销、停用即 401
  4. 应用 Key 的 scope 守卫：缺 scope 403、管理接口 403、加 scope 后放行
  5. 用量归属：app Key 消耗记 usage.app_id，不计个人配额；应用配额 429（X-Quota-Scope=app）
  6. 应用绑定组织：不带 X-Org-Id 也自动进入租户上下文（计组织共享池）
  7. 异步任务 app_id 透传（_arun 重绑 ContextVar / 任务行落 app_id）
  8. 管理后台「应用管理」面板前端契约
"""
from tests.frontend_utils import frontend_source
import asyncio

import pytest


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    db_file = tmp_path / "test_apps.db"
    storage = tmp_path / "files"
    monkeypatch.setenv("MJ_DB_URL", f"sqlite:///{db_file}")
    monkeypatch.setenv("MJ_STORAGE_ROOT", str(storage))
    from src import config as _cfg
    monkeypatch.setattr(_cfg.settings, "db_url", f"sqlite:///{db_file}")
    monkeypatch.setattr(_cfg.settings, "storage_root", str(storage))
    monkeypatch.setattr(_cfg.settings, "admin_token", "adm-test-token")
    monkeypatch.setattr(_cfg.settings, "cache_enabled", False)
    monkeypatch.setattr(_cfg.settings, "rate_enabled", False)
    monkeypatch.setattr(_cfg.settings, "allow_anonymous", False)
    monkeypatch.setattr(_cfg.settings, "redis_url", "")
    from src.db import engine as dbeng
    dbeng._engine = None
    dbeng._initialized = False
    dbeng.init_db()
    yield
    dbeng._engine = None
    dbeng._initialized = False


HDR = {"X-Admin-Token": "adm-test-token"}


def _user(client, name="员工甲", role="employee"):
    r = client.post("/v1/users", headers=HDR, json={"name": name, "role": role})
    assert r.status_code == 200, r.text
    d = r.json()
    return d["user"]["id"], {"X-API-Key": d["api_key"]}


def _app(client, owner_id, name="财务系统", **kw):
    body = {"name": name, "owner_id": owner_id, "scopes": kw.pop("scopes", "chat,files,usage")}
    body.update(kw)
    r = client.post("/v1/apps", headers=HDR, json=body)
    assert r.status_code == 200, r.text
    return r.json()["app"]["id"]


def _key(client, app_id, label="生产环境"):
    r = client.post(f"/v1/apps/{app_id}/keys", headers=HDR, json={"label": label})
    assert r.status_code == 200, r.text
    d = r.json()
    return d["key"]["id"], d["api_key"]


def _fake_execute(monkeypatch, answer="应用回答"):
    from src.session import service

    async def fake_execute(query, history, tier, thread_id):
        return {"content": answer, "meta": {"ok": True},
                "tools_used": [], "artifacts": [], "usage": {}}

    monkeypatch.setattr(service.executor, "execute", fake_execute)
    from src.agent import memory as mem

    async def _noop(*a, **k):
        return None

    monkeypatch.setattr(mem, "extract_memories", _noop)
    monkeypatch.setattr(mem, "summarize_episode", _noop)


def test_app_scope_pure_rules():
    from src.identity import app_scope as S

    assert S.required_scope("POST", "/v1/sessions/s1/messages") == "chat"
    assert S.required_scope("POST", "/v1/sessions/s1/messages/stream") == "chat"
    assert S.required_scope("GET", "/v1/sessions") == "chat"
    assert S.required_scope("POST", "/v1/sessions/s1/files") == "files"
    assert S.required_scope("GET", "/v1/sessions/s1/artifacts/report.md") == "files"
    assert S.required_scope("GET", "/v1/files") == "files"
    assert S.required_scope("POST", "/v1/tasks") == "chat"
    assert S.required_scope("POST", "/v1/messages/1/feedback") == "chat"
    assert S.required_scope("GET", "/v1/usage") == "usage"
    assert S.required_scope("GET", "/v1/cost") == "usage"
    assert S.required_scope("GET", "/v1/memories") == "memory"
    for p in ("/v1/me", "/v1/meta", "/v1/tiers", "/v1/models", "/v1/kb/status"):
        assert S.required_scope("GET", p) is None, p
    for p in ("/v1/orgs", "/v1/orgs/o1/members", "/v1/prompts", "/v1/audit",
              "/v1/stats/overview", "/v1/users", "/v1/apps"):
        assert S.required_scope("GET", p) == S.DENY, p

    assert S.normalize_scopes("memory, chat, memory") == "chat,memory"
    assert S.normalize_scopes(["usage", "files"]) == "files,usage"
    assert S.normalize_scopes("") == ""
    with pytest.raises(ValueError):
        S.normalize_scopes("chat,bogus")
    assert S.has_scope("chat,files", "chat") is True
    assert S.has_scope("chat,files", "usage") is False
    assert S.has_scope("", None) is True
    assert S.has_scope("chat", S.DENY) is False


def test_app_crud_api_and_audit():
    from fastapi.testclient import TestClient
    from src.api.server import app
    from src.db import repo

    repo.create_user("app_admin", "admin")
    with TestClient(app) as client:
        owner_id, _ = _user(client, "业务owner")
        # admin token ACL
        assert client.get("/v1/apps").status_code == 403
        assert client.post("/v1/apps", json={"name": "x", "owner_id": owner_id}).status_code == 403
        # 校验
        assert client.post("/v1/apps", headers=HDR,
                           json={"name": "x", "owner_id": "u_nope"}).status_code == 404
        assert client.post("/v1/apps", headers=HDR,
                           json={"name": "x", "owner_id": owner_id,
                                 "scopes": "chat,hacker"}).status_code == 400
        assert client.post("/v1/apps", headers=HDR,
                           json={"name": "x", "owner_id": owner_id,
                                 "org_id": "o_nope"}).status_code == 404
        # 创建（scopes 会被规范化）
        r = client.post("/v1/apps", headers=HDR,
                        json={"name": "财务系统", "owner_id": owner_id,
                              "scopes": "usage, chat, files, chat", "description": "财务对接"})
        assert r.status_code == 200, r.text
        d = r.json(); a = d["app"]; app_id = a["id"]
        assert app_id.startswith("a_") and a["status"] == "active"
        assert a["scopes"] == "chat,files,usage"
        assert d["quota"]["effective"]["messages"]["limit"] == 500
        assert d["quota"]["effective"]["messages"]["source"] == "default"
        # 列表
        lst = client.get("/v1/apps", headers=HDR).json()
        assert lst["count"] == 1 and lst["apps"][0]["keys_count"] == 0
        assert lst["apps"][0]["today"] == {"messages": 0, "searches": 0}
        assert "chat" in lst["scope_catalog"]
        # 更新
        p = client.patch(f"/v1/apps/{app_id}", headers=HDR,
                         json={"scopes": "memory,chat", "quota_messages_per_day": 50,
                               "status": "disabled"})
        assert p.status_code == 200, p.text
        pd = p.json()
        assert pd["app"]["scopes"] == "chat,memory"
        assert pd["app"]["quota_messages_per_day"] == 50
        assert pd["app"]["status"] == "disabled"
        assert pd["changed"]["status"] == ["active", "disabled"]
        # 非法更新
        assert client.patch(f"/v1/apps/{app_id}", headers=HDR,
                            json={"scopes": "nope"}).status_code == 400
        assert client.patch(f"/v1/apps/{app_id}", headers=HDR,
                            json={"quota_messages_per_day": -1}).status_code == 400
        assert client.patch(f"/v1/apps/{app_id}", headers=HDR,
                            json={"status": "weird"}).status_code == 400
        assert client.patch(f"/v1/apps/{app_id}", headers=HDR, json={}).status_code == 400
        assert client.patch(f"/v1/apps/{app_id}", headers=HDR,
                            json={"name": ""}).status_code == 400
        # 删除
        assert client.delete(f"/v1/apps/{app_id}", headers=HDR).status_code == 200
        assert client.get(f"/v1/apps/{app_id}", headers=HDR).status_code == 404
        assert client.delete(f"/v1/apps/{app_id}", headers=HDR).status_code == 404
        assert client.get("/v1/apps", headers=HDR).json()["count"] == 0

    acts = [x["action"] for x in repo.list_audit(limit=100)]
    for want in ("app_create", "app_update", "app_delete"):
        assert want in acts, acts
    row = next(x for x in repo.list_audit(limit=100) if x["action"] == "app_create")
    assert row["target"].startswith("a_") and "by=admin" in (row["detail"] or "")


def test_app_key_lifecycle_and_scope_guard():
    from fastapi.testclient import TestClient
    from src.api.server import app

    with TestClient(app) as client:
        owner_id, owner_h = _user(client, "owner")
        app_id = _app(client, owner_id, name="财务系统")
        kid, plain = _key(client, app_id, label="生产环境")
        assert plain.startswith("mj_app_") and kid.startswith("ak_")
        ah = {"X-API-Key": plain}

        # 列表/详情不泄漏哈希与明文
        kj = client.get(f"/v1/apps/{app_id}/keys", headers=HDR)
        assert kj.status_code == 200
        ks = kj.json()["keys"]
        assert len(ks) == 1 and ks[0]["id"] == kid and ks[0]["label"] == "生产环境"
        assert ks[0]["key_prefix"].startswith("mj_app_")
        raw = kj.text
        assert "key_hash" not in raw and "prev_key_hash" not in raw and plain not in raw
        detail = client.get(f"/v1/apps/{app_id}", headers=HDR).json()
        assert "key_hash" not in str(detail)

        # 应用 Key 自检身份（/v1/me 豁免 scope）
        me = client.get("/v1/me", headers=ah)
        assert me.status_code == 200, me.text
        md = me.json()
        assert md["app"]["id"] == app_id and md["app"]["name"] == "财务系统"
        assert md["app"]["scopes"] == "chat,files,usage"
        assert md["user"]["id"] == owner_id
        assert "_app" not in md["user"] and "_app_id" not in md["user"]

        # scope 守卫：未授权 scope 403；管理接口一律 403
        r_mem = client.get("/v1/memories", headers=ah)
        assert r_mem.status_code == 403 and "scope: memory" in r_mem.json()["detail"]
        for path in ("/v1/apps", "/v1/orgs", "/v1/prompts", "/v1/audit", "/v1/stats/overview"):
            rr = client.get(path, headers=ah)
            assert rr.status_code == 403, (path, rr.status_code)
        assert client.post("/v1/sessions", headers=ah, json={}).status_code == 200
        # 加 scope 后放行（用户 Key 不受 scope 限制，admin 用用户 Key 访问 /v1/memories）
        assert client.patch(f"/v1/apps/{app_id}", headers=HDR,
                            json={"scopes": "chat,files,usage,memory"}).status_code == 200
        assert client.get("/v1/memories", headers=ah).status_code == 200

        # 轮换：新 Key 生效；旧 Key 宽限期内仍可用
        rot = client.post(f"/v1/apps/{app_id}/keys/{kid}/rotate", headers=HDR,
                          json={"grace_hours": 2})
        assert rot.status_code == 200, rot.text
        new_plain = rot.json()["api_key"]
        assert new_plain.startswith("mj_app_") and new_plain != plain
        assert client.get("/v1/me", headers=ah).status_code == 200       # 旧 Key 宽限期
        assert client.get("/v1/me", headers={"X-API-Key": new_plain}).status_code == 200
        ks2 = client.get(f"/v1/apps/{app_id}/keys", headers=HDR).json()["keys"]
        assert ks2[0]["last_used_at"] is not None, "应用 Key 认证成功应更新最后使用时间"

        # 吊销：新旧 Key 立即 401；已吊销 Key 不能轮换
        assert client.delete(f"/v1/apps/{app_id}/keys/{kid}", headers=HDR).status_code == 200
        assert client.get("/v1/me", headers={"X-API-Key": new_plain}).status_code == 401
        assert client.get("/v1/me", headers=ah).status_code == 401
        assert client.post(f"/v1/apps/{app_id}/keys/{kid}/rotate", headers=HDR,
                           json={}).status_code == 400
        ks3 = client.get(f"/v1/apps/{app_id}/keys", headers=HDR).json()["keys"]
        assert ks3[0]["status"] == "revoked"

        # 停用应用：新签发的 Key 也 401；停用中不能签发；重新启用恢复
        kid2, plain2 = _key(client, app_id, label="备用")
        assert client.patch(f"/v1/apps/{app_id}", headers=HDR,
                            json={"status": "disabled"}).status_code == 200
        assert client.get("/v1/me", headers={"X-API-Key": plain2}).status_code == 401
        assert client.post(f"/v1/apps/{app_id}/keys", headers=HDR,
                           json={"label": "x"}).status_code == 400
        assert client.patch(f"/v1/apps/{app_id}", headers=HDR,
                            json={"status": "active"}).status_code == 200
        assert client.get("/v1/me", headers={"X-API-Key": plain2}).status_code == 200
        # 不存在的 Key / 不存在的应用
        assert client.get("/v1/me", headers={"X-API-Key": "mj_app_deadbeef"}).status_code == 401
        assert client.get("/v1/apps/a_nope", headers=HDR).status_code == 404
        assert client.post("/v1/apps/a_nope/keys", headers=HDR,
                           json={"label": "x"}).status_code == 404
        # 用户 Key 不受影响
        assert client.get("/v1/me", headers=owner_h).status_code == 200


def test_app_usage_quota_and_personal_isolation(monkeypatch):
    from fastapi.testclient import TestClient
    from src.api.server import app
    from src.db import repo
    from src import config as _cfg

    _fake_execute(monkeypatch)
    kinds = ("message", "tool:internet_search")
    with TestClient(app) as client:
        owner_id, _ = _user(client, "owner")
        app_id = _app(client, owner_id, name="财务系统")
        _, plain = _key(client, app_id)
        ah = {"X-API-Key": plain}
        sid = client.post("/v1/sessions", headers=ah, json={}).json()["session"]["id"]

        r1 = client.post(f"/v1/sessions/{sid}/messages", headers=ah,
                         json={"content": "你好", "tier": "direct"})
        assert r1.status_code == 200, r1.text
        # 归属应用账本；个人账本（usage_today 过滤 app_id）不受影响
        assert repo.usage_today_app(app_id, kinds)["message"] == 1
        assert repo.usage_today(owner_id, kinds)["message"] == 0
        assert repo.app_usage_by_kind(app_id, 1).get("message") == 1

        # 应用配额：设为 1 → 第二条 429（scope=app + X-App-Quota-* 头）
        r_q = client.patch(f"/v1/apps/{app_id}", headers=HDR,
                           json={"quota_messages_per_day": 1})
        assert r_q.status_code == 200
        assert r_q.json()["quota"]["effective"]["messages"]["source"] == "app"
        r2 = client.post(f"/v1/sessions/{sid}/messages", headers=ah,
                         json={"content": "再问", "tier": "direct"})
        assert r2.status_code == 429, r2.text
        h = r2.headers
        assert h.get("X-Quota-Scope") == "app"
        assert h.get("X-App-Quota-Messages-Used") == "1"
        assert h.get("X-App-Quota-Messages-Limit") == "1"
        assert h.get("X-Quota-Messages-Used") == "0"
        assert "应用配额上限 1" in r2.json()["detail"] and "财务系统" in r2.json()["detail"]
        # 指标按 scope=app 上报
        from src.observe import metrics
        child = metrics.QUOTA_EXCEEDED.labels("app", "messages")
        val = getattr(child, "_value", None)
        assert val is None or val.get() >= 1

        # 应用 Key 不受 owner 个人配额限制（两本账）
        assert client.patch(f"/v1/users/{owner_id}", headers=HDR,
                            json={"quota_messages_per_day": 1}).status_code == 200
        repo.add_usage(owner_id, "message", 1)      # 个人 Key 消耗，个人配额已满
        assert client.patch(f"/v1/apps/{app_id}", headers=HDR,
                            json={"quota_messages_per_day": 0}).status_code == 200  # 应用不限
        r3 = client.post(f"/v1/sessions/{sid}/messages", headers=ah,
                         json={"content": "应用不受个人配额限制", "tier": "direct"})
        assert r3.status_code == 200, r3.text
        assert repo.usage_today_app(app_id, kinds)["message"] == 2

        # /v1/usage（应用 Key，带 usage scope）返回应用层配额快照
        u = client.get("/v1/usage", headers=ah)
        assert u.status_code == 200, u.text
        q = u.json()["quota"]
        assert q["app"]["app_id"] == app_id and q["app"]["messages"]["used"] == 2
        assert q["user"]["messages"]["used"] == 1, "个人层只统计个人 Key 消耗"
        assert q["org"] is None

        # 管理端应用详情/用量：能回答「调了多少、花了多少」
        d = client.get(f"/v1/apps/{app_id}", headers=HDR).json()
        assert d["usage"]["calls"]["messages"] == 2
        assert "totals" in d["usage"] and "by_model" in d["usage"]
        us = client.get(f"/v1/apps/{app_id}/usage?since_days=1", headers=HDR)
        assert us.status_code == 200
        assert us.json()["usage"]["calls"]["messages"] == 2
        lst = client.get("/v1/apps", headers=HDR).json()["apps"]
        assert lst[0]["today"]["messages"] == 2 and lst[0]["keys_count"] == 1
        _ = _cfg


def test_app_org_binding_and_async_context(monkeypatch):
    from fastapi.testclient import TestClient
    from src.api.server import app
    from src.db import repo
    from src.session import service, checkpointer

    _fake_execute(monkeypatch)
    kinds = ("message", "tool:internet_search")
    with TestClient(app) as client:
        owner_id, owner_h = _user(client, "org_owner")
        org_id = client.post("/v1/orgs", headers=owner_h,
                             json={"name": "财务部"}).json()["org"]["id"]
        app_id = _app(client, owner_id, name="财务系统", org_id=org_id)
        _, plain = _key(client, app_id)
        ah = {"X-API-Key": plain}
        sid = client.post("/v1/sessions", headers=ah, json={}).json()["session"]["id"]

        # 不带 X-Org-Id：应用绑定组织自动进入租户上下文 → 计组织共享池
        r = client.post(f"/v1/sessions/{sid}/messages", headers=ah,
                        json={"content": "租户上下文自动归属", "tier": "direct"})
        assert r.status_code == 200, r.text
        assert repo.usage_today_org(org_id, kinds)["message"] == 1
        u = client.get("/v1/usage", headers=ah).json()
        assert u["quota"]["org"]["org_id"] == org_id
        assert u["quota"]["org"]["role"] == "app"
        assert u["quota"]["app"]["messages"]["used"] == 1

    # 异步任务：_arun 重绑 app_id + org_id；任务行落 app_id
    uid = owner_id
    captured = {}

    async def fake_send(user, session_id, query, tier, requested_tier=None,
                        effort="", model="", reuse_user_message=False,
                        user_message_id=None):
        from src import context
        captured["app"] = context.get_app_id()
        captured["org"] = context.get_org_id()
        return {"content": "ok", "message_id": 1, "user_message_id": 1}

    monkeypatch.setattr(service, "send_message", fake_send)
    from src.tasks import dispatch, jobs

    async def _noop_cp():
        return None

    monkeypatch.setattr(checkpointer, "get_checkpointer", _noop_cp)
    asyncio.run(jobs._arun(uid, "s_x", "异步问题", "research",
                           org_id=org_id, app_id=app_id))
    assert captured == {"app": app_id, "org": org_id}

    row, _ = asyncio.run(dispatch.create({"id": uid}, "s_x", "租户应用任务", "research",
                                         force_new=True, org_id=org_id, app_id=app_id))
    assert row["app_id"] == app_id
    assert repo.get_task(row["id"])["app_id"] == app_id
    assert captured == {"app": app_id, "org": org_id}
    _ = owner_h


def test_apps_frontend_contract():
    from pathlib import Path
    html = frontend_source()
    for token in ('id="admApps"', 'id="admAppDetail"', 'id="admAppKeys"', 'id="admAppUsage"',
                  'id="admAppOwner"', 'id="admAppKeyCreate"', 'id="admAppNewKey"',
                  "async function admLoadApps()", "async function admOpenApp(",
                  "async function admCreateApp()", "async function admCreateAppKey()",
                  "async function admRotateAppKey(", "async function admRevokeAppKey(",
                  "async function admSaveApp()", "/v1/apps", "mj_app_", "admAppFillOwners",
                  "app_key_rotate:'轮换应用 Key'", "app_create:'创建应用'"):
        assert token in html, token
