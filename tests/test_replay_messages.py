# -*- coding: utf-8 -*-
"""重新生成 / 编辑重问单测。

覆盖：
  1. repo：只删目标 user 消息之后的消息，且连带清理 feedback（Postgres 外键约束）；
  2. 重新生成：不重复落 user 消息、替换旧 assistant 回答；
  3. 编辑重问：就地更新原 user 消息正文，截断旧回答与后续轮次；
  4. 校验顺序：档位非法返回 400 时不能先把旧消息删掉；
  5. 权限与角色校验：别人的消息 403/404、assistant 消息不能重生成；
  6. 流式通道：start/done 带 user_message_id，落库仍是一问一答；
  7. 异步任务路径：force_new + reuse_user_message 透传到 service。
"""
import asyncio
import json

import pytest


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    db_file = tmp_path / "test_replay.db"
    storage = tmp_path / "files"
    monkeypatch.setenv("MJ_DB_URL", f"sqlite:///{db_file}")
    monkeypatch.setenv("MJ_STORAGE_ROOT", str(storage))
    from src import config as _cfg
    monkeypatch.setattr(_cfg.settings, "db_url", f"sqlite:///{db_file}")
    monkeypatch.setattr(_cfg.settings, "storage_root", str(storage))
    monkeypatch.setattr(_cfg.settings, "cache_enabled", False)
    monkeypatch.setattr(_cfg.settings, "allow_anonymous", False)
    monkeypatch.setattr(_cfg.settings, "admin_token", "adm-token")
    monkeypatch.setattr(_cfg.settings, "redis_url", "")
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
    return a, b, sid


def _fake_execute(monkeypatch, calls=None, answer="新答案"):
    from src.session import service

    async def fake_execute(query, history, tier, thread_id):
        if calls is not None:
            calls.append({"query": query, "history": history, "tier": tier})
        return {"content": answer, "meta": {"ok": True},
                "tools_used": [], "artifacts": [], "usage": {}}

    monkeypatch.setattr(service.executor, "execute", fake_execute)

    # 记忆提炼是 fire-and-forget，测试里换成 no-op，避免后台任务干扰
    from src.agent import memory as mem

    async def _noop(*a, **k):
        return None

    monkeypatch.setattr(mem, "extract_memories", _noop)
    monkeypatch.setattr(mem, "summarize_episode", _noop)


def test_repo_delete_messages_after_cleans_feedback():
    from src.db import repo
    a, _, sid = _seed()
    uid = a["user"]["id"]
    m1 = repo.add_message(sid, uid, "user", "第一问")
    repo.add_message(sid, uid, "assistant", "第一答")
    m2 = repo.add_message(sid, uid, "user", "第二问")
    a2 = repo.add_message(sid, uid, "assistant", "第二答")
    repo.add_feedback(uid, a2, 1, "有用")

    removed = repo.delete_messages_after(uid, sid, m1)
    assert removed == 3
    msgs = repo.list_messages(uid, sid)
    assert [(m["role"], m["content"]) for m in msgs] == [("user", "第一问")]
    # 旧回答上的反馈必须连带清理（否则 Postgres 外键会阻止删除）
    assert repo.list_feedback(limit=10) == []
    assert m2 > m1


def test_regenerate_replaces_assistant_without_duplicating_user(monkeypatch):
    from fastapi.testclient import TestClient
    from src.api.server import app
    from src.db import repo

    a, b, sid = _seed()
    uid = a["user"]["id"]
    calls = []
    _fake_execute(monkeypatch, calls, answer="重答内容")

    # 先造一轮历史：user → assistant(old)
    m_user = repo.add_message(sid, uid, "user", "原问题")
    m_old = repo.add_message(sid, uid, "assistant", "旧回答")
    repo.add_feedback(uid, m_old, -1, "不好")

    with TestClient(app) as client:
        h = {"X-API-Key": a["api_key"]}
        r = client.post(f"/v1/sessions/{sid}/messages",
                        headers=h, json={"regenerate_of": m_user, "tier": "direct"})
        assert r.status_code == 200, r.text
        data = r.json()
        assert data["content"] == "重答内容"
        assert data["user_message_id"] == m_user

    msgs = repo.list_messages(uid, sid)
    assert [m["role"] for m in msgs] == ["user", "assistant"], \
        "重新生成不能重复落 user 消息，也必须清掉旧回答"
    assert msgs[0]["id"] == m_user and msgs[0]["content"] == "原问题"
    assert msgs[1]["content"] == "重答内容"
    # 注：SQLite 删除最大行后可能复用 rowid，故不断言新 id != 旧 id；
    # 旧回答上的反馈必须已清理（见 repo 单测）。
    assert repo.list_feedback(limit=10) == []
    assert len(calls) == 1 and calls[0]["query"] == "原问题"


def test_edit_updates_user_content_and_truncates_later_turns(monkeypatch):
    from fastapi.testclient import TestClient
    from src.api.server import app
    from src.db import repo

    a, b, sid = _seed()
    uid = a["user"]["id"]
    calls = []
    _fake_execute(monkeypatch, calls, answer="编辑后的答案")

    m1 = repo.add_message(sid, uid, "user", "原始问题")
    repo.add_message(sid, uid, "assistant", "旧回答一")
    m2 = repo.add_message(sid, uid, "user", "后续追问")
    repo.add_message(sid, uid, "assistant", "旧回答二")

    with TestClient(app) as client:
        h = {"X-API-Key": a["api_key"]}
        r = client.post(f"/v1/sessions/{sid}/messages",
                        headers=h,
                        json={"edit_of": m1, "content": "改过的问题", "tier": "direct"})
        assert r.status_code == 200, r.text
        assert r.json()["content"] == "编辑后的答案"
        assert r.json()["user_message_id"] == m1

    msgs = repo.list_messages(uid, sid)
    assert [(m["role"], m["content"]) for m in msgs] == [
        ("user", "改过的问题"), ("assistant", "编辑后的答案")]
    # 后续轮次（m2 及其回答）已随截断删除
    assert all(m["id"] != m2 for m in msgs)
    assert calls and calls[0]["query"] == "改过的问题"


def test_invalid_tier_does_not_delete_history(monkeypatch):
    from fastapi.testclient import TestClient
    from src.api.server import app
    from src.db import repo

    a, _, sid = _seed()
    uid = a["user"]["id"]
    _fake_execute(monkeypatch)
    m1 = repo.add_message(sid, uid, "user", "原问题")
    repo.add_message(sid, uid, "assistant", "原回答")

    with TestClient(app) as client:
        h = {"X-API-Key": a["api_key"]}
        r = client.post(f"/v1/sessions/{sid}/messages",
                        headers=h,
                        json={"edit_of": m1, "content": "新问题", "tier": "not-a-tier"})
        assert r.status_code == 400
    msgs = repo.list_messages(uid, sid)
    assert len(msgs) == 2 and msgs[0]["content"] == "原问题", \
        "参数校验失败时不能先破坏历史消息"


def test_replay_acl_and_role_validation(monkeypatch):
    from fastapi.testclient import TestClient
    from src.api.server import app
    from src.db import repo

    a, b, sid = _seed()
    uid = a["user"]["id"]
    _fake_execute(monkeypatch)
    m_user = repo.add_message(sid, uid, "user", "问题")
    m_asst = repo.add_message(sid, uid, "assistant", "回答")

    with TestClient(app) as client:
        h_a = {"X-API-Key": a["api_key"]}
        h_b = {"X-API-Key": b["api_key"]}
        # assistant 消息不能"重新生成"
        r = client.post(f"/v1/sessions/{sid}/messages",
                        headers=h_a, json={"regenerate_of": m_asst})
        assert r.status_code == 400
        # 别人的消息不能操作
        r = client.post(f"/v1/sessions/{sid}/messages",
                        headers=h_b, json={"regenerate_of": m_user})
        assert r.status_code in (403, 404)
        # 同时指定两个模式 → 400
        r = client.post(f"/v1/sessions/{sid}/messages",
                        headers=h_a,
                        json={"regenerate_of": m_user, "edit_of": m_user,
                              "content": "x"})
        assert r.status_code == 400
        # 普通发送不传 content → 400（schema 现在 required=False，由业务层拦）
        r = client.post(f"/v1/sessions/{sid}/messages", headers=h_a, json={})
        assert r.status_code == 400
    assert len(repo.list_messages(uid, sid)) == 2


def test_stream_regenerate_emits_user_message_id(monkeypatch):
    from fastapi.testclient import TestClient
    from src.agent import core
    from src.api.server import app
    from src.db import repo

    a, _, sid = _seed()
    uid = a["user"]["id"]
    m_user = repo.add_message(sid, uid, "user", "流式原问题")
    repo.add_message(sid, uid, "assistant", "旧回答")

    async def fake_run_agent(query, history, tier, thread_id, provider=None):
        yield {"type": "token", "text": "新"}
        yield {"type": "token", "text": "答案"}
        yield {"type": "done", "content": "新答案", "usage": {}}

    monkeypatch.setattr(core, "run_agent", fake_run_agent)

    with TestClient(app) as client:
        h = {"X-API-Key": a["api_key"]}
        r = client.post(f"/v1/sessions/{sid}/messages/stream", headers=h,
                        json={"regenerate_of": m_user, "tier": "direct"})
        assert r.status_code == 200
        events = []
        ev = None
        for ln in r.text.splitlines():
            if ln.startswith("event: "):
                ev = ln[7:]
            elif ln.startswith("data: ") and ev:
                events.append((ev, json.loads(ln[6:])))
                ev = None
    starts = [d for t, d in events if t == "start"]
    dones = [d for t, d in events if t == "done"]
    assert starts and starts[0]["user_message_id"] == m_user
    assert dones and dones[0]["content"] == "新答案"
    assert dones[0]["user_message_id"] == m_user

    msgs = repo.list_messages(uid, sid)
    assert [m["role"] for m in msgs] == ["user", "assistant"]
    assert msgs[0]["id"] == m_user and msgs[0]["content"] == "流式原问题"
    assert msgs[1]["content"] == "新答案"


def test_async_dispatch_passes_reuse_and_force_new(monkeypatch):
    from src.db import repo
    from src.tasks import dispatch, jobs
    from src.session import service

    a, _, sid = _seed()
    uid = a["user"]["id"]
    m_user = repo.add_message(sid, uid, "user", "调研问题")
    seen = {}

    async def fake_send(user, session_id, query, tier, requested_tier=None,
                        effort="", model="", reuse_user_message=False,
                        user_message_id=None):
        seen["reuse"] = reuse_user_message
        return {"content": "ok", "message_id": 99, "user_message_id": user_message_id}

    monkeypatch.setattr(service, "send_message", fake_send)

    async def go():
        row1, reused1 = await dispatch.create(
            a["user"], sid, "调研问题", "research", force_new=True,
            reuse_user_message=True)
        row2, reused2 = await dispatch.create(
            a["user"], sid, "调研问题", "research", force_new=True,
            reuse_user_message=True)
        return row1, reused1, row2, reused2

    row1, reused1, row2, reused2 = asyncio.run(go())
    assert reused1 is False and reused2 is False, "force_new 必须跳过幂等复用"
    assert row1["id"] != row2["id"]
    # eager 路径（无 Redis）走 _arun → service.send_message(..., reuse_user_message=True)
    assert seen.get("reuse") is True


def test_budget_block_does_not_mutate_history_on_replay(monkeypatch):
    """第四十六轮：超预算 429 发生在编辑/重新生成落库之前，历史必须原样保留。

    此前 `_prepare_message_request` 里先 `apply_replay`（改正文 + 截断旧回答/后续轮次），
    路由随后才 `_apply_budget` —— 预算 block 返回 429 时用户的历史回答已经被删掉/改写。
    """
    from fastapi.testclient import TestClient
    from src.api.server import app
    from src.db import repo

    _fake_execute(monkeypatch, answer="不应被调用")
    with TestClient(app) as client:
        adm = {"X-Admin-Token": "adm-token"}
        u = client.post("/v1/users", headers=adm,
                        json={"name": "预算用户", "role": "employee"}).json()
        uid, h_user = u["user"]["id"], {"X-API-Key": u["api_key"]}
        app_id = client.post("/v1/apps", headers=adm, json={
            "name": "预算应用", "owner_id": uid, "scopes": "chat",
            "budget_tokens": 100, "budget_action": "block"}).json()["app"]["id"]
        h_app = {"X-API-Key": client.post(f"/v1/apps/{app_id}/keys", headers=adm,
                                          json={"label": "k"}).json()["api_key"]}
        # 本月该应用已用 200 tokens（> 100 → over + block）
        repo.add_usage(uid, "token_input", 200, model="m", app_id=app_id)

        sid = client.post("/v1/sessions", headers=h_user, json={}).json()["session"]["id"]
        m1 = repo.add_message(sid, uid, "user", "原始问题")
        m_asst = repo.add_message(sid, uid, "assistant", "原始回答")
        m2 = repo.add_message(sid, uid, "user", "后续追问")
        repo.add_message(sid, uid, "assistant", "后续回答")
        repo.add_feedback(uid, m_asst, -1, "保留的反馈")
        before = [(m["role"], m["content"]) for m in repo.list_messages(uid, sid)]

        # 编辑重问 / 重新生成 / 流式：三条路径都应 429，且历史一行不少、正文不改
        r_edit = client.post(f"/v1/sessions/{sid}/messages", headers=h_app,
                             json={"edit_of": m1, "content": "改过的问题", "tier": "direct"})
        assert r_edit.status_code == 429, r_edit.text
        assert r_edit.headers.get("X-Budget-Scope") == "app"
        r_regen = client.post(f"/v1/sessions/{sid}/messages", headers=h_app,
                              json={"regenerate_of": m1, "tier": "direct"})
        assert r_regen.status_code == 429, r_regen.text
        r_stream = client.post(f"/v1/sessions/{sid}/messages/stream", headers=h_app,
                               json={"edit_of": m1, "content": "流式改题", "tier": "direct"})
        assert r_stream.status_code == 429, r_stream.text

        after = [(m["role"], m["content"]) for m in repo.list_messages(uid, sid)]
        assert after == before, "预算 block(429) 时不能先截断/改写历史消息"
        assert repo.list_messages(uid, sid)[0]["id"] == m1
        assert any(m["id"] == m2 for m in repo.list_messages(uid, sid))
        assert len(repo.list_feedback(limit=10)) == 1, "历史回答上的反馈也不能被连带删除"

        # 放开预算动作后同样路径能正常提交编辑 + 截断（确认 _commit_replay 没被漏掉）
        assert client.patch(f"/v1/apps/{app_id}", headers=adm,
                            json={"budget_action": "alert"}).status_code == 200
        with TestClient(app) as client2:
            r_ok = client2.post(f"/v1/sessions/{sid}/messages", headers=h_app,
                                json={"edit_of": m1, "content": "改过的问题", "tier": "direct"})
            assert r_ok.status_code == 200, r_ok.text
        msgs = repo.list_messages(uid, sid)
        assert [(m["role"], m["content"]) for m in msgs] == [
            ("user", "改过的问题"), ("assistant", "不应被调用")]
