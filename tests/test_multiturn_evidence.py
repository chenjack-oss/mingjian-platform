# -*- coding: utf-8 -*-
"""多轮证据继承 / 预检索短追问 / 上下文去重单测。

覆盖：
  1. 追问识别：短句 + 回指词才算追问，独立长问题/普通短问题不算；
  2. 追问合并检索：短追问单独检索分数低，合并上一轮问题后命中；
  3. 追问未命中时沿用上一轮 sources（inherited），证据探针/质量闸门/前端标记齐全；
  4. 非追问即使上一轮有 sources 也不继承（不污染新问题）；
  5. repo.previous_turn 取最近一条 assistant 的 meta.sources 及其前 user 提问；
  6. service 历史上下文去掉末尾本轮提问（不再重复出现两遍）；
  7. core.dedup_history 处理原文与截断口径。
"""
import asyncio

import pytest


@pytest.fixture(autouse=True)
def _clean_probe():
    from src.capabilities import evidence_probe
    evidence_probe.reset()
    yield
    evidence_probe.reset()


@pytest.fixture
def _db(tmp_path, monkeypatch):
    db_file = tmp_path / "test_multiturn.db"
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


def _res(dense_list):
    return {
        "found": True, "elapsed_ms": 9,
        "items": [
            {"source": f"电池手册{i}.pdf", "title": f"电池手册{i}",
             "content": f"第{i}条：电池充电温度要求片断", "score": 0.5,
             "dense_score": ds}
            for i, ds in enumerate(dense_list)
        ],
    }


def test_is_followup_detection():
    from src.routing.kb_prefetch import is_followup

    assert is_followup("那第二条呢") is True
    assert is_followup("它有什么要求？") is True
    assert is_followup("继续") is True
    assert is_followup("第 2 条详细说说") is True
    assert is_followup("电池充电注意事项有哪些？") is False
    assert is_followup("介绍一下 Kubernetes 调度器的工作原理") is False
    # 超过短句上限，不当作追问
    assert is_followup("那请结合上面所有内容再详细说明一下电池充电温度与寿命的具体关系") is False


def test_followup_merges_previous_question_for_lookup(monkeypatch):
    from src.routing import kb_prefetch as P
    from src.capabilities import evidence_probe

    seen = []

    async def fake_lookup(query, top_k=5):
        seen.append(query)
        # 只有合并了上一轮问题（含「电池」）才命中高分，短追问单独检索分数低
        if "电池" in query:
            return _res([0.78, 0.71])
        return _res([0.41])

    monkeypatch.setattr(P, "_lookup", fake_lookup)
    evidence_probe.begin()
    out = asyncio.run(P.prefetch(
        "那第二条呢", "auto",
        previous={"question": "电池充电注意事项有哪些？", "sources": []}))
    assert out is not None
    assert out.get("followup") is True
    assert any("电池" in q and "那第二条呢" in q for q in seen), \
        "追问必须先合并上一轮问题一起检索"
    assert "本轮为追问" in out["block"]
    assert "电池手册0.pdf" in out["block"]
    assert evidence_probe.last().get("channel") == "kb_prefetch"
    assert evidence_probe.last().get("followup") is True


def test_followup_inherits_previous_sources_when_lookup_below_threshold(monkeypatch):
    from src.routing import kb_prefetch as P
    from src.routing import executor
    from src.capabilities import evidence_probe

    async def fake_lookup(query, top_k=5):
        return _res([0.45, 0.50])  # 全部低于阈值

    monkeypatch.setattr(P, "_lookup", fake_lookup)
    prev_sources = [
        {"source": "电池安全手册.pdf", "title": "电池安全手册",
         "snippet": "第一条：充电温度 0-45 度；第二条：避免过充", "score": 0.8},
        {"source": "维护指南.pdf", "title": "维护指南",
         "snippet": "每月检查电池外观", "score": 0.7},
    ]
    evidence_probe.begin()
    out = asyncio.run(P.prefetch(
        "那第二条呢", "auto",
        previous={"question": "电池充电注意事项有哪些？", "sources": prev_sources}))
    assert out is not None
    assert out.get("inherited") is True
    assert len(out["sources"]) == 2
    assert out["sources"][0]["inherited"] is True
    assert "上一轮知识库证据" in out["block"]
    assert "避免过充" in out["block"]
    probe = evidence_probe.last() or {}
    assert probe.get("channel") == "kb_inherited"
    assert probe.get("inherited") is True
    assert probe.get("citations") == 2
    # kb_retrieved 认继承证据，不会把追问轮误标成 rag_no_retrieval
    assert executor.kb_retrieved([]) is True
    # 质量闸门把 inherited 写进 meta.evidence，并把 sources 带进 meta
    meta = {}
    executor.apply_quality_gates("auto", [], "回答", meta)
    assert meta["evidence"].get("inherited") is True
    assert meta["sources"][0]["source"] == "电池安全手册.pdf"
    assert meta.get("degradation") != "rag_no_evidence"


def test_non_followup_does_not_inherit_previous_sources(monkeypatch):
    from src.routing import kb_prefetch as P
    from src.capabilities import evidence_probe

    async def fake_lookup(query, top_k=5):
        return _res([0.42])

    monkeypatch.setattr(P, "_lookup", fake_lookup)
    evidence_probe.begin()
    out = asyncio.run(P.prefetch(
        "介绍一下 Kubernetes 调度器工作原理", "auto",
        previous={"question": "电池充电注意事项有哪些？",
                  "sources": [{"source": "电池安全手册.pdf",
                               "snippet": "充电温度 0-45 度"}]}))
    assert out is None
    assert evidence_probe.last() is None, "非追问不应注入上一轮证据"


def test_previous_turn_repo_returns_last_assistant_sources(_db):
    from src.db import repo

    a = repo.create_user("alice")
    uid = a["user"]["id"]
    sid = repo.create_session(uid, "t")["id"]
    assert repo.previous_turn(uid, sid) == {}
    repo.add_message(sid, uid, "user", "电池充电注意事项有哪些？")
    repo.add_message(sid, uid, "assistant", "第一条…第二条…", tier="auto", meta={
        "sources": [{"source": "电池安全手册.pdf", "snippet": "充电温度 0-45 度"}],
        "evidence": {"channel": "kb_prefetch", "citations": 1},
    })
    # 当前轮已经落库了新的 user 提问
    repo.add_message(sid, uid, "user", "那第二条呢")
    prev = repo.previous_turn(uid, sid)
    assert prev["question"] == "电池充电注意事项有哪些？"
    assert prev["sources"][0]["source"] == "电池安全手册.pdf"


def test_service_history_excludes_current_query(_db, monkeypatch):
    from src.db import repo
    from src.session import service
    from src.agent import memory as mem

    a = repo.create_user("alice")
    uid = a["user"]["id"]
    sid = repo.create_session(uid, "t")["id"]
    repo.add_message(sid, uid, "user", "电池充电注意事项有哪些？")
    repo.add_message(sid, uid, "assistant", "第一条…第二条…")

    calls = []

    async def fake_execute(query, history, tier, thread_id):
        calls.append({"query": query, "history": list(history)})
        return {"content": "新回答", "meta": {"ok": True},
                "tools_used": [], "artifacts": [], "usage": {}}

    async def _noop(*a, **k):
        return None

    monkeypatch.setattr(service.executor, "execute", fake_execute)
    monkeypatch.setattr(mem, "extract_memories", _noop)
    monkeypatch.setattr(mem, "summarize_episode", _noop)

    asyncio.run(service.send_message(a["user"], sid, "那第二条呢",
                                     requested_tier="direct"))
    assert calls, "应调用执行器"
    hist = calls[0]["history"]
    assert [m["role"] for m in hist] == ["user", "assistant"], \
        "历史里不应再包含本轮 user 提问（否则模型看到问题两遍）"
    assert hist[-1]["content"].startswith("第一条")
    assert all(m["content"] != "那第二条呢" for m in hist)


def test_dedup_history_plain_and_truncated():
    from src.agent.core import dedup_history

    hist = [
        {"role": "user", "content": "上一问"},
        {"role": "assistant", "content": "上一答"},
        {"role": "user", "content": "那第二条呢"},
    ]
    out = dedup_history(hist, "那第二条呢")
    assert [m["role"] for m in out] == ["user", "assistant"]
    # 超长提问被 recent_turns 截断后的格式也要认出来
    long_q = "电池" * 1000
    hist2 = [{"role": "assistant", "content": "答"},
             {"role": "user", "content": long_q[:1200] + " …（已截断）"}]
    out2 = dedup_history(hist2, long_q)
    assert [m["role"] for m in out2] == ["assistant"]
    # 不同的 user 消息（不是本轮提问）不能误删
    hist3 = [{"role": "user", "content": "别的历史问题"}]
    assert len(dedup_history(hist3, "本轮新问题")) == 1
    # 原列表不被就地修改
    assert len(hist) == 3
