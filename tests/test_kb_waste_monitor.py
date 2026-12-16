# -*- coding: utf-8 -*-
"""预检索冗余任务监控单测 + 部署文档同步契约。"""
import asyncio
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _clean_probe():
    from src.capabilities import evidence_probe
    evidence_probe.begin()
    yield
    evidence_probe.reset()


@pytest.fixture
def _db(tmp_path, monkeypatch):
    db_file = tmp_path / "test_waste.db"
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


def test_prefetch_flag_survives_kb_analyst_overwrite():
    from src.agent.subagents.kb_analyst import _record_evidence
    from src.capabilities import evidence_probe

    evidence_probe.set_evidence({
        "channel": "kb_prefetch", "prefetched": True, "citations": 3,
        "sources": [{"source": "a.pdf", "title": "A", "snippet": "x"}],
    })
    _record_evidence("kb_lookup", {
        "items": [{"source": "a.pdf", "title": "A", "content": "x",
                   "score": 0.5, "dense_score": 0.7}],
        "citations": 1,
    })
    p = evidence_probe.last()
    assert p["channel"] == "kb_lookup"
    assert p.get("prefetched") is True
    assert p.get("prefetch_channel") == "kb_prefetch"


def test_redundant_task_detected_and_metric_recorded(monkeypatch):
    from src.agent.subagents.kb_analyst import _record_evidence
    from src.capabilities import evidence_probe
    from src.observe import metrics
    from src.routing import executor

    calls = []
    monkeypatch.setattr(metrics, "record_kb_prefetch_redundant",
                        lambda ch: calls.append(ch))
    evidence_probe.set_evidence({
        "channel": "kb_prefetch", "prefetched": True, "citations": 2,
        "sources": [{"source": "a.pdf", "title": "A", "snippet": "x"},
                    {"source": "b.pdf", "title": "B", "snippet": "y"}],
    })
    _record_evidence("kb_lookup", {
        "items": [{"source": "a.pdf", "title": "A", "content": "x",
                   "score": 0.5, "dense_score": 0.7}], "citations": 1})
    meta = {"ok": True, "degradation": ""}
    executor.apply_quality_gates("auto", ["task"], "答案", meta)
    assert meta["evidence"]["prefetched"] is True
    assert meta["evidence"]["prefetch_channel"] == "kb_prefetch"
    assert meta["evidence"]["redundant_task"] is True
    assert calls == ["kb_prefetch"]
    assert "冗余慢路径" in meta.get("warn", "")


def test_no_redundant_flag_without_task_call(monkeypatch):
    from src.capabilities import evidence_probe
    from src.observe import metrics
    from src.routing import executor

    calls = []
    monkeypatch.setattr(metrics, "record_kb_prefetch_redundant",
                        lambda ch: calls.append(ch))
    evidence_probe.set_evidence({
        "channel": "kb_prefetch", "prefetched": True, "citations": 2,
        "sources": [{"source": "a.pdf", "title": "A", "snippet": "x"}]})
    meta = {"ok": True, "degradation": ""}
    executor.apply_quality_gates("auto", [], "答案", meta)
    assert meta["evidence"]["prefetched"] is True
    assert "redundant_task" not in meta["evidence"]
    assert calls == []


def test_kb_prefetch_sets_prefetched_marker(monkeypatch):
    from src.routing import kb_prefetch as P
    from src.capabilities import evidence_probe

    async def fake_lookup(query, top_k=5):
        return {"found": True, "elapsed_ms": 5, "items": [
            {"source": "电池手册.pdf", "title": "电池手册",
             "content": "充电温度要求", "score": 0.5, "dense_score": 0.77}]}

    monkeypatch.setattr(P, "_lookup", fake_lookup)
    out = asyncio.run(P.prefetch("电池充电注意事项", "auto"))
    assert out is not None
    assert evidence_probe.last().get("prefetched") is True

    # 追问继承路径同样打标
    evidence_probe.begin()

    async def fake_low(query, top_k=5):
        return {"found": True, "elapsed_ms": 5, "items": [
            {"source": "x", "content": "y", "dense_score": 0.4}]}

    monkeypatch.setattr(P, "_lookup", fake_low)
    prev = {"question": "电池充电注意事项", "sources": [
        {"source": "电池手册.pdf", "title": "电池手册", "snippet": "充电温度要求"}]}
    out2 = asyncio.run(P.prefetch("那第二条呢", "auto", previous=prev))
    assert out2 is not None
    assert evidence_probe.last().get("channel") == "kb_inherited"
    assert evidence_probe.last().get("prefetched") is True


def test_stream_records_waste_usage_row(_db, monkeypatch):
    import sqlalchemy as sa
    from src.agent import core
    from src.capabilities import evidence_probe
    from src.db import engine as dbeng
    from src.db import repo
    from src.session import stream

    u = repo.create_user("alice")["user"]
    sid = repo.create_session(u["id"], "t")["id"]

    async def fake_run_agent(*a, **k):
        evidence_probe.set_evidence({
            "channel": "kb_prefetch", "prefetched": True, "citations": 1,
            "sources": [{"source": "a.pdf", "title": "A", "snippet": "x"}]})
        yield {"type": "tool", "name": "task", "args": {}}
        yield {"type": "token", "text": "答案"}
        yield {"type": "done", "content": "答案", "usage": {}, "stats": {}}

    monkeypatch.setattr(core, "run_agent", fake_run_agent)

    async def go():
        evs = []
        async for ev in stream.send_message_stream(
                {"id": u["id"], "role": "employee"}, sid, "电池充电注意事项", "auto"):
            evs.append(ev)
        return evs

    evs = asyncio.run(go())
    done = [e for e in evs if e["type"] == "done"][-1]
    assert done["meta"]["evidence"]["redundant_task"] is True
    rows = dbeng.fetch_all(
        sa.select(dbeng.usage.c.kind).where(dbeng.usage.c.user_id == u["id"]))
    kinds = [r["kind"] for r in rows]
    assert "waste:kb_prefetch_task" in kinds


def test_deploy_doc_covers_env_gotchas():
    doc = (Path(__file__).resolve().parents[1] / "deploy" / "CD_DEPLOY.md").read_text(
        encoding="utf-8")
    assert "LOCAL_INDEX_DIR=/opt/agentic-rag/.index/local_norefine" in doc
    assert "MJ_BAILIAN_API_KEY" in doc and "MJ_LLM_FALLBACK" in doc
    assert "MJ_ASYNC_AUTO_RESEARCH=1" in doc
    assert "MJ_ADMIN_TOKEN" in doc
    assert "当前 **182** 项" not in doc
