# -*- coding: utf-8 -*-
"""流式链路韧性单测：静默工具期心跳 progress / 总超时 / 客户端断开落库部分答案。"""
import asyncio
import time

import pytest


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    db_file = tmp_path / "test_stream_res.db"
    storage = tmp_path / "files"
    monkeypatch.setenv("MJ_DB_URL", f"sqlite:///{db_file}")
    monkeypatch.setenv("MJ_STORAGE_ROOT", str(storage))
    from src import config as _cfg
    monkeypatch.setattr(_cfg.settings, "db_url", f"sqlite:///{db_file}")
    monkeypatch.setattr(_cfg.settings, "storage_root", str(storage))
    monkeypatch.setattr(_cfg.settings, "cache_enabled", False)
    from src.db import engine as dbeng
    dbeng._engine = None
    dbeng._initialized = False
    dbeng.init_db()
    yield
    dbeng._engine = None
    dbeng._initialized = False


def test_progress_emitted_while_agent_silent(monkeypatch):
    from src.agent import core
    from src.session import stream

    async def fake_run_agent(*a, **k):
        await asyncio.sleep(1.8)
        yield {"type": "token", "text": "好"}
        yield {"type": "done", "content": "好", "usage": {}}

    monkeypatch.setattr(core, "run_agent", fake_run_agent)

    async def go():
        out = []
        async for ev in stream._agent_events_with_progress(
                "q", [], "auto", "t", time.time(), 10):
            out.append(ev)
        return out

    evs = asyncio.run(go())
    assert any(e.get("type") == "progress" for e in evs), "静默期必须有 progress 心跳"
    assert any(e.get("type") == "token" for e in evs)
    assert evs[-1]["type"] == "done"


def test_timeout_stops_and_emits_error(monkeypatch):
    from src.agent import core
    from src.session import stream

    async def slow_agent(*a, **k):
        await asyncio.sleep(10)
        yield {"type": "done", "content": "too late", "usage": {}}

    monkeypatch.setattr(core, "run_agent", slow_agent)

    async def go():
        out = []
        async for ev in stream._agent_events_with_progress(
                "q", [], "auto", "t", time.time(), 0.3):
            out.append(ev)
        return out

    t0 = time.time()
    evs = asyncio.run(go())
    assert time.time() - t0 < 3, "超时后必须快速结束"
    errs = [e for e in evs if e.get("type") == "error"]
    assert errs and "超过" in errs[0]["error"]


def test_client_disconnect_saves_partial_answer(monkeypatch):
    from src.agent import core
    from src.db import repo
    from src.session import stream

    u = repo.create_user("alice")["user"]
    sid = repo.create_session(u["id"], "t")["id"]

    async def fake_run_agent(*a, **k):
        yield {"type": "token", "text": "已经生成一半的答案"}
        await asyncio.sleep(30)
        yield {"type": "done", "content": "完整答案", "usage": {}}

    monkeypatch.setattr(core, "run_agent", fake_run_agent)

    async def go():
        gen = stream.send_message_stream(
            {"id": u["id"], "role": "employee"}, sid, "请回答", "auto")
        await gen.__anext__()          # start
        tok = await gen.__anext__()    # token
        assert tok["type"] == "token"
        await gen.aclose()             # 模拟浏览器断开/用户点停止

    asyncio.run(go())
    msgs = repo.list_messages(u["id"], sid)
    assert [m["role"] for m in msgs] == ["user", "assistant"], \
        "断线也要把 assistant 中断状态落库，刷新不能只剩提问"
    am = msgs[-1]
    assert "已经生成一半的答案" in am["content"]
    meta = am["meta"] or {}
    assert meta.get("degradation") == "client_aborted"
    assert meta.get("ok") is False
