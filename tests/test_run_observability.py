# -*- coding: utf-8 -*-
"""回答过程可观测性（轻量运行摘要）单测。

覆盖：
  1. _stream_graph 统计模型轮次 / 工具次数 / 首字延迟，并透传 pre-prefetch 统计；
  2. attach_run_summary 的字段形状与非法值兜底；
  3. 流式通道 done.meta 带 timing/run_stats（含来源条数）；
  4. 非流式 executor.execute 产出 stats 且 meta 带运行摘要；
  5. 缓存写入剔除 timing/run_stats，避免缓存回放旧耗时。
"""
import asyncio

import pytest

lc = pytest.importorskip("langchain_core.messages")
AIMessageChunk = lc.AIMessageChunk


def _chunk(id_, text=None, tool_calls=None):
    kwargs = {"content": text or "", "id": id_}
    if tool_calls:
        kwargs["tool_calls"] = tool_calls
    return AIMessageChunk(**kwargs)


class _FakeGraph:
    def __init__(self, chunks):
        self._chunks = chunks

    async def astream(self, stream_input, config=None, stream_mode="messages"):
        for c in self._chunks:
            yield (c, {"langgraph_node": "agent"})


def _collect(events):
    async def _go():
        return [e async for e in events]
    return asyncio.run(_go())


def test_stream_graph_records_rounds_tools_and_ttft():
    from src.agent.core import _stream_graph

    graph = _FakeGraph([
        _chunk("m1", "", tool_calls=[{"name": "kb_lookup", "args": {}, "id": "c1"}]),
        _chunk("m2", "最终答案"),
    ])
    evs = _collect(_stream_graph(graph, {"messages": []}, {},
                                 base_stats={"prefetch_ms": 123}))
    done = evs[-1]
    assert done["type"] == "done"
    st = done["stats"]
    assert st["model_rounds"] == 2
    assert st["tool_calls"] == 1
    assert st["prefetch_ms"] == 123
    assert isinstance(st["ttft_ms"], int) and st["ttft_ms"] >= 0


def test_attach_run_summary_shape_and_bad_values():
    from src.routing.executor import attach_run_summary

    meta = {"sources": [{"a": 1}, {"b": 2}]}
    attach_run_summary(meta, 4.72, ["kb_lookup", "task"], "abcdef",
                       {"model_rounds": 3, "prefetch_ms": "80", "ttft_ms": 950})
    assert meta["timing"] == {"total_ms": 4720, "prefetch_ms": 80, "first_token_ms": 950}
    assert meta["run_stats"] == {"model_rounds": 3, "tool_calls": 2,
                                 "sources": 2, "chars": 6}
    # 非法/缺失值一律归零，不抛异常
    meta2 = {}
    attach_run_summary(meta2, "bad", None, None,
                       {"model_rounds": "x", "prefetch_ms": -5, "ttft_ms": None})
    assert meta2["timing"] == {"total_ms": 0, "prefetch_ms": 0, "first_token_ms": 0}
    assert meta2["run_stats"]["sources"] == 0


@pytest.fixture
def _db(tmp_path, monkeypatch):
    db_file = tmp_path / "test_obs.db"
    storage = tmp_path / "files"
    monkeypatch.setenv("MJ_DB_URL", f"sqlite:///{db_file}")
    monkeypatch.setenv("MJ_STORAGE_ROOT", str(storage))
    from src import config as _cfg
    monkeypatch.setattr(_cfg.settings, "db_url", f"sqlite:///{db_file}")
    monkeypatch.setattr(_cfg.settings, "storage_root", str(storage))
    monkeypatch.setattr(_cfg.settings, "cache_enabled", False)
    monkeypatch.setattr(_cfg.settings, "redis_url", "")
    from src.db import engine as dbeng
    dbeng._engine = None
    dbeng._initialized = False
    dbeng.init_db()
    yield
    dbeng._engine = None
    dbeng._initialized = False


def test_stream_done_meta_contains_run_summary(_db, monkeypatch):
    from src.agent import core
    from src.capabilities import evidence_probe
    from src.db import repo
    from src.session import stream

    u = repo.create_user("alice")["user"]
    sid = repo.create_session(u["id"], "t")["id"]

    async def fake_run_agent(*a, **k):
        evidence_probe.set_evidence({
            "channel": "kb_prefetch", "citations": 2,
            "sources": [{"source": "a.pdf", "title": "A", "snippet": "x"},
                        {"source": "b.pdf", "title": "B", "snippet": "y"}],
        })
        yield {"type": "token", "text": "答案"}
        yield {"type": "done", "content": "答案", "usage": {},
               "stats": {"model_rounds": 2, "tool_calls": 1,
                         "ttft_ms": 350, "prefetch_ms": 120}}

    monkeypatch.setattr(core, "run_agent", fake_run_agent)

    async def go():
        out = []
        async for ev in stream.send_message_stream(
                {"id": u["id"], "role": "employee"}, sid, "问一下", "auto"):
            out.append(ev)
        return out

    evs = asyncio.run(go())
    done = [e for e in evs if e["type"] == "done"][-1]
    meta = done["meta"]
    assert meta["timing"]["prefetch_ms"] == 120
    assert meta["timing"]["first_token_ms"] == 350
    assert meta["timing"]["total_ms"] >= 0
    assert meta["run_stats"]["model_rounds"] == 2
    assert meta["run_stats"]["tool_calls"] == 1
    assert meta["run_stats"]["sources"] == 2
    assert meta["run_stats"]["chars"] == len("答案")
    # 落库的 meta 同样带摘要（刷新历史后还能看到）
    saved = repo.list_messages(u["id"], sid)[-1]
    assert saved["meta"]["run_stats"]["model_rounds"] == 2


def test_executor_returns_stats_and_meta_summary(monkeypatch):
    from src.agent import core
    from src.routing import executor

    async def fake_run_agent(*a, **k):
        yield {"type": "tool", "name": "query_order", "args": {}}
        yield {"type": "token", "text": "已查到"}
        yield {"type": "done", "content": "已查到", "usage": {},
               "stats": {"model_rounds": 2, "tool_calls": 1,
                         "ttft_ms": 410, "prefetch_ms": 0}}

    monkeypatch.setattr(core, "run_agent", fake_run_agent)

    res = asyncio.run(executor.execute("查订单 SO-9001", [], "auto", "t-obs"))
    assert res["stats"]["model_rounds"] == 2
    meta = res["meta"]
    assert meta["timing"]["first_token_ms"] == 410
    assert meta["timing"]["total_ms"] >= 0
    assert meta["run_stats"]["tool_calls"] == 1
    assert meta["run_stats"]["chars"] == len("已查到")


def test_cache_write_excludes_timing_and_run_stats(_db, monkeypatch):
    from src.agent import core
    from src.db import repo
    from src.session import stream

    u = repo.create_user("bob")["user"]
    sid = repo.create_session(u["id"], "t")["id"]

    async def fake_run_agent(*a, **k):
        yield {"type": "token", "text": "hi"}
        yield {"type": "done", "content": "hi", "usage": {},
               "stats": {"model_rounds": 1, "tool_calls": 0,
                         "ttft_ms": 10, "prefetch_ms": 0}}

    monkeypatch.setattr(core, "run_agent", fake_run_agent)
    monkeypatch.setattr(stream, "_cacheable", lambda tier: True)
    monkeypatch.setattr(stream, "cache_get", lambda key: None)
    saved = {}
    monkeypatch.setattr(stream, "cache_set",
                        lambda key, payload, ttl: saved.update(payload))

    async def go():
        async for _ in stream.send_message_stream(
                {"id": u["id"], "role": "employee"}, sid, "你好", "auto"):
            pass

    asyncio.run(go())
    assert saved, "应当写入缓存"
    assert "timing" not in saved["meta"] and "run_stats" not in saved["meta"]
    assert "elapsed_sec" not in saved["meta"]
