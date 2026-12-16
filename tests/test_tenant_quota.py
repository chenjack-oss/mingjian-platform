# -*- coding: utf-8 -*-
"""租户配额（P7）单测：个人每日配额 + 组织共享池 + 租户上下文归属 + 越权/审计。

覆盖：
  1. 租户上下文解析：X-Org-Id 非成员/不存在 → 403（不泄漏组织是否存在）
  2. 用量归属：带 X-Org-Id 的消耗记到 org_id；个人工作区不进组织共享池
  3. 组织共享池：占满后成员被 429 拦下（X-Quota-Scope=org + X-Org-Quota-* 头）
  4. 两层同时超限：X-Quota-Scope 同时含 user,org，detail 两段都说清
  5. 个人配额覆盖：PATCH /v1/users/{id} 设置/清除覆盖；非法值 400/422
  6. 组织配额接口：成员可读不可改、owner/admin 可改并落审计；0=不限制、null=继承默认
  7. 租户上下文透传到异步任务（eager/Celery 共用 _arun 的参数与 ContextVar 重绑）
  8. /v1/usage 配额快照：不带头无 org 块；带合法头带 org 块
"""
import asyncio

import pytest


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    db_file = tmp_path / "test_tenant_quota.db"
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


def _user(client, name, role="employee"):
    r = client.post("/v1/users", headers=HDR, json={"name": name, "role": role})
    assert r.status_code == 200, r.text
    d = r.json()
    return d["user"]["id"], {"Authorization": "Bearer " + d["api_key"]}


def _org(client, owner_h, name="租户A"):
    r = client.post("/v1/orgs", headers=owner_h, json={"name": name})
    assert r.status_code == 200, r.text
    return r.json()["org"]["id"]


def _quota_metric(scope, dimension):
    """读 Prometheus 配额拒绝计数当前值（未装 prometheus-client 时为 None）。"""
    from src.observe import metrics
    child = metrics.QUOTA_EXCEEDED.labels(scope, dimension)
    val = getattr(child, "_value", None)
    return val.get() if val is not None else None


def _fake_execute(monkeypatch, answer="租户配额测试答案"):
    """把执行核换成固定返回，避免测试真的调 LLM。"""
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


def test_tenant_header_rejects_non_member():
    from fastapi.testclient import TestClient
    from src.api.server import app

    with TestClient(app) as client:
        owner_id, owner_h = _user(client, "owner")
        member_id, member_h = _user(client, "member")
        _, outsider_h = _user(client, "outsider")
        org_id = _org(client, owner_h)
        client.post(f"/v1/orgs/{org_id}/members", headers=owner_h,
                    json={"user_id": member_id, "role": "member"})
        sid = client.post("/v1/sessions", headers=owner_h, json={}).json()["session"]["id"]

        # 非成员带 X-Org-Id → 403（在依赖层就拦下，不会进执行核）
        r = client.post(f"/v1/sessions/{sid}/messages", headers={**outsider_h, "X-Org-Id": org_id},
                        json={"content": "你好", "tier": "direct"})
        assert r.status_code == 403, r.text
        assert "非组织成员" in r.json()["detail"]

        # 不存在的组织 → 同样 403（不区分「不存在」和「无权」，避免枚举组织 id）
        r2 = client.post(f"/v1/sessions/{sid}/messages", headers={**outsider_h, "X-Org-Id": "o_nope"},
                         json={"content": "你好", "tier": "direct"})
        assert r2.status_code == 403

        # 成员带 X-Org-Id 不会被租户层拦（这里直接测依赖解析，不触发 LLM）
        from src.api.tenant import resolve_tenant
        t = resolve_tenant(owner_id, org_id)
        assert t["org_id"] == org_id and t["role"] == "owner" and t["org"]["id"] == org_id
        assert resolve_tenant(owner_id, None)["org_id"] == ""


def test_usage_attribution_tenant_vs_personal(monkeypatch):
    from fastapi.testclient import TestClient
    from src.api.server import app
    from src.db import repo
    from src import context

    _fake_execute(monkeypatch)
    with TestClient(app) as client:
        owner_id, owner_h = _user(client, "owner")
        member_id, member_h = _user(client, "member")
        org_id = _org(client, owner_h)
        client.post(f"/v1/orgs/{org_id}/members", headers=owner_h,
                    json={"user_id": member_id, "role": "member"})
        s_owner = client.post("/v1/sessions", headers=owner_h, json={}).json()["session"]["id"]
        s_member = client.post("/v1/sessions", headers=member_h, json={}).json()["session"]["id"]
        kinds = ("message", "tool:internet_search")

        # 1) owner 在租户上下文下发一条 → 记到组织账 + 个人账
        r = client.post(f"/v1/sessions/{s_owner}/messages",
                        headers={**owner_h, "X-Org-Id": org_id},
                        json={"content": "租户内提问", "tier": "direct"})
        assert r.status_code == 200, r.text
        assert repo.usage_today_org(org_id, kinds)["message"] == 1
        assert repo.usage_today(owner_id, kinds)["message"] == 1

        # 2) owner 切回个人工作区（不带 X-Org-Id）→ 个人账 +1，组织账不变
        r = client.post(f"/v1/sessions/{s_owner}/messages",
                        headers=owner_h,
                        json={"content": "个人空间提问", "tier": "direct"})
        assert r.status_code == 200, r.text
        assert repo.usage_today(owner_id, kinds)["message"] == 2
        assert repo.usage_today_org(org_id, kinds)["message"] == 1, \
            "个人工作区的消耗不能进入组织共享池"

        # 3) member 在租户上下文下发一条 → 组织账 +1（不是按「成员反推」，是写入定性）
        r = client.post(f"/v1/sessions/{s_member}/messages",
                        headers={**member_h, "X-Org-Id": org_id},
                        json={"content": "成员提问", "tier": "direct"})
        assert r.status_code == 200, r.text
        assert repo.usage_today_org(org_id, kinds)["message"] == 2
        assert repo.usage_today(member_id, kinds)["message"] == 1

        # 4) 成员离组：今天已经发生的租户消耗不会被改写（账本不可篡改）
        client.delete(f"/v1/orgs/{org_id}/members/{member_id}", headers=owner_h)
        assert repo.usage_today_org(org_id, kinds)["message"] == 2
        assert repo.usage_today(member_id, kinds)["message"] == 1

        # 5) repo.add_usage 直接读请求级 ContextVar 归属（service 层不用改签名）
        with context.bind(org_id=org_id):
            repo.add_usage(owner_id, "message", 1)
        assert repo.usage_today_org(org_id, kinds)["message"] == 3
        repo.add_usage(owner_id, "message", 1)
        assert repo.usage_today_org(org_id, kinds)["message"] == 3, "上下文外默认不归属租户"
        assert repo.usage_today(owner_id, kinds)["message"] == 4


def test_org_shared_pool_blocks_with_scoped_headers(monkeypatch):
    from fastapi.testclient import TestClient
    from src.api.server import app
    from src.db import repo
    from src import config as _cfg

    _fake_execute(monkeypatch)
    with TestClient(app) as client:
        owner_id, owner_h = _user(client, "owner")
        member_id, member_h = _user(client, "member")
        org_id = _org(client, owner_h)
        client.post(f"/v1/orgs/{org_id}/members", headers=owner_h,
                    json={"user_id": member_id, "role": "member"})
        s_member = client.post("/v1/sessions", headers=member_h, json={}).json()["session"]["id"]

        # 把组织共享池消息上限设为 2
        r = client.patch(f"/v1/orgs/{org_id}/quota", headers=owner_h,
                         json={"quota_messages_per_day": 2})
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["configured"]["messages_per_day"] == 2
        assert d["effective"]["messages"]["limit"] == 2
        assert d["effective"]["messages"]["source"] == "org"

        # 组织已消耗 2 条（由 owner 在租户上下文产生，成员个人额度此时仍是 0/200）
        repo.add_usage(owner_id, "message", 2, org_id=org_id)

        # 成员个人额度还很充裕（0/200），但组织共享池已满 → 429，scope=org
        org_before = _quota_metric("org", "messages")
        r = client.post(f"/v1/sessions/{s_member}/messages",
                        headers={**member_h, "X-Org-Id": org_id},
                        json={"content": "再问一条", "tier": "direct"})
        assert r.status_code == 429, r.text
        h = r.headers
        assert h.get("X-Quota-Scope") == "org"
        assert h.get("X-Org-Quota-Messages-Used") == "2"
        assert h.get("X-Org-Quota-Messages-Limit") == "2"
        assert h.get("X-Quota-Messages-Used") == "0"
        assert int(h.get("Retry-After", "0")) > 0
        assert "租户共享池" in r.json()["detail"] and org_id in r.json()["detail"]
        if org_before is not None:
            assert _quota_metric("org", "messages") == org_before + 1, \
                "429 必须按拦截层与维度上报 mj_quota_exceeded_total"

        # 同一成员不带 X-Org-Id（个人工作区）不受组织池影响 → 放行
        r_ok = client.post(f"/v1/sessions/{s_member}/messages", headers=member_h,
                           json={"content": "个人空间问", "tier": "direct"})
        assert r_ok.status_code == 200, r_ok.text

        # 两层同时超限：成员个人配额（覆盖成 1，且已用 1）+ 组织池已满 → scope=user,org
        r_u = client.patch(f"/v1/users/{member_id}", headers=HDR,
                           json={"quota_messages_per_day": 1})
        assert r_u.status_code == 200, r_u.text
        user_before = _quota_metric("user", "messages")
        org_before2 = _quota_metric("org", "messages")
        r_both = client.post(f"/v1/sessions/{s_member}/messages",
                             headers={**member_h, "X-Org-Id": org_id},
                             json={"content": "两层都超", "tier": "direct"})
        assert r_both.status_code == 429
        assert r_both.headers.get("X-Quota-Scope") == "user,org"
        detail = r_both.json()["detail"]
        assert "个人配额上限 1" in detail and "租户共享池上限 2" in detail
        if user_before is not None and org_before2 is not None:
            assert _quota_metric("user", "messages") == user_before + 1
            assert _quota_metric("org", "messages") == org_before2 + 1

        # 组织配额设 0 = 不限制 → 组织层放行（此时个人层也已满，先把个人覆盖清掉）
        client.patch(f"/v1/users/{member_id}", headers=HDR,
                     json={"quota_messages_per_day": None})
        r_un = client.patch(f"/v1/orgs/{org_id}/quota", headers=owner_h,
                            json={"quota_messages_per_day": 0})
        assert r_un.status_code == 200
        assert r_un.json()["effective"]["messages"]["unlimited"] is True
        r_pass = client.post(f"/v1/sessions/{s_member}/messages",
                             headers={**member_h, "X-Org-Id": org_id},
                             json={"content": "池子不限了", "tier": "direct"})
        assert r_pass.status_code == 200, r_pass.text

        # 审计留痕
        acts = [a["action"] for a in repo.list_audit(limit=50)]
        assert "org_quota_update" in acts
        _ = _cfg


def test_personal_quota_override_and_clear(monkeypatch):
    from fastapi.testclient import TestClient
    from src.api.server import app
    from src.db import repo
    from src import config as _cfg

    _fake_execute(monkeypatch)
    with TestClient(app) as client:
        uid, h = _user(client, "quota_user")
        sid = client.post("/v1/sessions", headers=h, json={}).json()["session"]["id"]

        # 覆盖成 1 条/日
        r = client.patch(f"/v1/users/{uid}", headers=HDR,
                         json={"quota_messages_per_day": 1})
        assert r.status_code == 200, r.text
        assert r.json()["user"]["quota_messages_per_day"] == 1
        assert "quota_messages_per_day" in r.json()["changed"]

        repo.add_usage(uid, "message", 1)
        r_block = client.post(f"/v1/sessions/{sid}/messages", headers=h,
                              json={"content": "第一条后", "tier": "direct"})
        assert r_block.status_code == 429
        assert r_block.headers.get("X-Quota-Scope") == "user"
        assert r_block.headers.get("X-Quota-Messages-Limit") == "1"
        assert r_block.headers.get("X-Quota-Messages-Used") == "1"
        assert "个人配额上限 1" in r_block.json()["detail"]

        # 显式 null = 清除覆盖，继承平台默认（200）
        r_clr = client.patch(f"/v1/users/{uid}", headers=HDR,
                             json={"quota_messages_per_day": None})
        assert r_clr.status_code == 200, r_clr.text
        assert r_clr.json()["user"]["quota_messages_per_day"] is None
        r_ok = client.post(f"/v1/sessions/{sid}/messages", headers=h,
                           json={"content": "清除覆盖后", "tier": "direct"})
        assert r_ok.status_code == 200, r_ok.text

        # 非法值：负数 → 400；非整数 → 422
        assert client.patch(f"/v1/users/{uid}", headers=HDR,
                            json={"quota_messages_per_day": -1}).status_code == 400
        assert client.patch(f"/v1/users/{uid}", headers=HDR,
                            json={"quota_messages_per_day": 99999999}).status_code == 400
        assert client.patch(f"/v1/users/{uid}", headers=HDR,
                            json={"quota_messages_per_day": "abc"}).status_code == 422

        # 检索配额覆盖为 0 = 不限制：用纯函数验证（避免真的触发联网）
        from src.api import quota as quota_mod
        u = repo.get_user_by_id(uid)
        u = dict(u)
        u["quota_searches_per_day"] = 0
        repo.add_usage(uid, "tool:internet_search", 999)
        state = quota_mod.quota_state(u, None)
        assert state["user"]["searches"]["unlimited"] is True
        assert state["user"]["searches"]["remaining"] is None
        assert state["user"]["messages"]["limit"] == _cfg.settings.quota_messages_per_day
        assert state["user"]["messages"]["source"] == "default"


def test_org_quota_endpoint_permissions_and_view():
    from fastapi.testclient import TestClient
    from src.api.server import app
    from src.db import repo
    from src import config as _cfg

    with TestClient(app) as client:
        owner_id, owner_h = _user(client, "owner")
        member_id, member_h = _user(client, "member")
        _, outsider_h = _user(client, "outsider")
        org_id = _org(client, owner_h)
        client.post(f"/v1/orgs/{org_id}/members", headers=owner_h,
                    json={"user_id": member_id, "role": "member"})

        # 非成员 403
        assert client.get(f"/v1/orgs/{org_id}/quota", headers=outsider_h).status_code == 403
        assert client.patch(f"/v1/orgs/{org_id}/quota", headers=outsider_h,
                            json={"quota_messages_per_day": 1}).status_code == 403
        # 成员可读、不可改；看不到成员明细
        g_m = client.get(f"/v1/orgs/{org_id}/quota", headers=member_h)
        assert g_m.status_code == 200, g_m.text
        dm = g_m.json()
        assert dm["can_edit"] is False and "members_today" not in dm
        assert dm["configured"]["messages_per_day"] is None
        assert dm["effective"]["messages"]["limit"] == _cfg.settings.org_quota_messages_per_day
        assert dm["effective"]["messages"]["source"] == "default"
        assert dm["effective"]["messages"]["default_limit"] == _cfg.settings.org_quota_messages_per_day
        assert dm["today"] == {"messages": 0, "searches": 0}
        assert client.patch(f"/v1/orgs/{org_id}/quota", headers=member_h,
                            json={"quota_messages_per_day": 1}).status_code == 403

        # 成员消耗后，owner 可见成员明细
        repo.add_usage(member_id, "message", 2, org_id=org_id)
        repo.add_usage(member_id, "tool:internet_search", 1, org_id=org_id)
        g_o = client.get(f"/v1/orgs/{org_id}/quota", headers=owner_h)
        assert g_o.status_code == 200
        do = g_o.json()
        assert do["can_edit"] is True
        assert do["today"] == {"messages": 2, "searches": 1}
        mt = do["members_today"]
        assert len(mt) == 1 and mt[0]["user_id"] == member_id
        assert mt[0]["messages"] == 2 and mt[0]["searches"] == 1

        # 非法处理：空 body 400；负数 400
        assert client.patch(f"/v1/orgs/{org_id}/quota", headers=owner_h,
                            json={}).status_code == 400
        assert client.patch(f"/v1/orgs/{org_id}/quota", headers=owner_h,
                            json={"quota_searches_per_day": -5}).status_code == 400

        # 只改一个字段 → 另一个保持原值；显式 null 清除覆盖
        r1 = client.patch(f"/v1/orgs/{org_id}/quota", headers=owner_h,
                          json={"quota_messages_per_day": 5, "quota_searches_per_day": 2})
        assert r1.status_code == 200
        r2 = client.patch(f"/v1/orgs/{org_id}/quota", headers=owner_h,
                          json={"quota_messages_per_day": None})
        assert r2.status_code == 200
        d2 = r2.json()
        assert d2["configured"]["messages_per_day"] is None
        assert d2["effective"]["messages"]["source"] == "default"
        assert d2["configured"]["searches_per_day"] == 2
        assert d2["effective"]["searches"]["limit"] == 2
        assert d2["effective"]["searches"]["source"] == "org"


def test_usage_snapshot_with_and_without_tenant():
    from fastapi.testclient import TestClient
    from src.api.server import app
    from src.db import repo

    with TestClient(app) as client:
        owner_id, owner_h = _user(client, "owner")
        _, outsider_h = _user(client, "outsider")
        org_id = _org(client, owner_h)
        repo.add_usage(owner_id, "message", 1, org_id=org_id)
        repo.add_usage(owner_id, "message", 1)

        # 不带 X-Org-Id：只有个人层
        r = client.get("/v1/usage", headers=owner_h)
        assert r.status_code == 200, r.text
        q = r.json()["quota"]
        assert q["org"] is None
        assert q["messages_per_day"] > 0
        assert q["today"] == {"messages": 2, "searches": 0}
        assert q["user"]["messages"]["used"] == 2
        assert q["source"]["messages"] == "default"

        # 带合法头：带 org 块（且只统计 org 账的 1 条）
        r2 = client.get("/v1/usage", headers={**owner_h, "X-Org-Id": org_id})
        assert r2.status_code == 200, r2.text
        q2 = r2.json()["quota"]
        assert q2["org"] and q2["org"]["org_id"] == org_id
        assert q2["org"]["messages"]["used"] == 1
        assert q2["org"]["role"] == "owner"

        # 非成员带头 → 403
        assert client.get("/v1/usage", headers={**outsider_h, "X-Org-Id": org_id}).status_code == 403


def test_async_task_carries_tenant_context(monkeypatch):
    from src.db import repo
    from src.tasks import dispatch, jobs
    from src.session import service, checkpointer

    a = repo.create_user("任务用户")
    uid, key = a["user"]["id"], a["api_key"]
    sid = repo.create_session(uid, "t")["id"]
    org_id = repo.create_org(uid, "任务租户")["id"]

    seen = {}

    async def fake_send(user, session_id, query, tier, requested_tier=None,
                        effort="", model="", reuse_user_message=False,
                        user_message_id=None):
        from src import context
        seen["org"] = context.get_org_id()
        return {"content": "ok", "message_id": 1, "user_message_id": 1}

    monkeypatch.setattr(service, "send_message", fake_send)

    async def _noop_cp():
        return None

    monkeypatch.setattr(checkpointer, "get_checkpointer", _noop_cp)

    # 1) 带 org_id 调 _arun（Celery/eager 共用）：worker 内能重新绑定租户上下文
    asyncio.run(jobs._arun(uid, sid, "异步问题", "research", org_id=org_id))
    assert seen["org"] == org_id

    # 2) 不带 org_id：个人工作区，上下文为空
    asyncio.run(jobs._arun(uid, sid, "个人异步", "research"))
    assert seen["org"] == ""

    # 3) dispatch.create 把 org_id 落在任务行上，并在 eager 执行时传给 _arun
    row, _ = asyncio.run(dispatch.create({"id": uid}, sid, "租户任务", "research",
                                         force_new=True, org_id=org_id))
    assert row["org_id"] == org_id
    assert repo.get_task(row["id"])["org_id"] == org_id
    assert seen["org"] == org_id
    _ = key
