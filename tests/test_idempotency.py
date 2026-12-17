# -*- coding: utf-8 -*-
"""阶段2 验收：工具幂等层（idempotency + toolwrap）的纯逻辑与存储语义。

不碰真实 LLM / MCP，用 SQLite 临时库验证：
1. 幂等键：同 args 稳定、不同 args 不同、键序无关；
2. claim/commit/rollback/lookup 的完整生命周期；
3. wrap_tool：重复调用只执行一次、写工具 running 残留拦截、只读工具放行。
"""
import asyncio
import os

import pytest


@pytest.fixture(autouse=True)
def _sqlite_env(tmp_path, monkeypatch):
    """把 DB 指到临时 SQLite，隔离真实库。"""
    db_file = tmp_path / "test_idem.db"
    monkeypatch.setenv("MJ_DB_URL", f"sqlite:///{db_file}")
    monkeypatch.setenv("MJ_TOOL_IDEMPOTENCY", "1")
    # 确保 settings 用环境变量重载
    from src import config as _cfg
    monkeypatch.setattr(_cfg.settings, "db_url", f"sqlite:///{db_file}")
    # 必须重建 engine：否则沿用前一个用例残留的 engine（指向别的库/真实本地库）→ 串库
    from src.db import engine as _dbeng
    from src.resume import idempotency as _idm
    _dbeng._engine = None
    _dbeng._initialized = False
    _idm._ensured_engine = None
    yield
    _dbeng._engine = None
    _dbeng._initialized = False
    _idm._ensured_engine = None


def test_幂等键_同参数稳定():
    from src.resume.idempotency import make_call_id
    a = make_call_id("t1", "query_order", {"order_id": "A001"})
    b = make_call_id("t1", "query_order", {"order_id": "A001"})
    assert a == b


def test_幂等键_不同参数不同():
    from src.resume.idempotency import make_call_id
    a = make_call_id("t1", "query_order", {"order_id": "A001"})
    b = make_call_id("t1", "query_order", {"order_id": "A002"})
    assert a != b


def test_幂等键_键序无关():
    from src.resume.idempotency import make_call_id
    a = make_call_id("t1", "query_order", {"order_id": "A001", "sku": "S1"})
    b = make_call_id("t1", "query_order", {"sku": "S1", "order_id": "A001"})
    assert a == b


def test_幂等键_不同线程隔离():
    from src.resume.idempotency import make_call_id
    a = make_call_id("t1", "query_order", {"order_id": "A001"})
    b = make_call_id("t2", "query_order", {"order_id": "A001"})
    assert a != b


def test_claim_commit_lookup_生命周期():
    from src.resume import idempotency as idm
    idm.ensure()
    cid = idm.make_call_id("t_life", "query_order", {"order_id": "LIFE"})
    assert idm.lookup_done(cid) is None
    assert idm.lookup_status(cid) is None

    assert idm.claim(cid, "t_life", "query_order", {"order_id": "LIFE"}) is True
    assert idm.lookup_status(cid) == "running"
    assert idm.lookup_done(cid) is None          # running 不等于 done

    idm.commit(cid, {"found": True, "amount": 100})
    assert idm.lookup_status(cid) == "done"
    assert idm.lookup_done(cid) == {"found": True, "amount": 100}


def test_claim_重复抢占返回False():
    from src.resume import idempotency as idm
    idm.ensure()
    cid = idm.make_call_id("t_dup", "query_order", {"order_id": "DUP"})
    assert idm.claim(cid, "t_dup", "query_order", {"order_id": "DUP"}) is True
    # 第二次抢同一个 call_id 应失败（主键冲突被捕获）
    assert idm.claim(cid, "t_dup", "query_order", {"order_id": "DUP"}) is False


def test_rollback_删除running占位():
    from src.resume import idempotency as idm
    idm.ensure()
    cid = idm.make_call_id("t_rb", "query_order", {"order_id": "RB"})
    assert idm.claim(cid, "t_rb", "query_order", {"order_id": "RB"}) is True
    idm.rollback(cid)
    assert idm.lookup_status(cid) is None        # 回滚后无记录，可重试


def test_wrap_tool_重复调用只执行一次():
    from src.resume import idempotency as idm
    from src.resume import toolwrap as tw
    idm.ensure()

    calls = []

    def _fake_query(order_id: str) -> dict:
        calls.append(order_id)
        return {"order_id": order_id, "amount": 100}

    from langchain_core.tools import StructuredTool
    t = StructuredTool.from_function(
        func=_fake_query, name="query_order",
        description="查询订单")

    wrapped = tw.wrap_tool(t)

    # 绑定 thread_id（模拟工具执行时的 ContextVar 作用域）
    from src import context
    ctx = context.bind(user_id="u1", session_id="s1", thread_id="t_wrap1")
    try:
        r1 = wrapped.invoke({"order_id": "A001"})
        r2 = wrapped.invoke({"order_id": "A001"})   # 同参数重复调用
        r3 = wrapped.invoke({"order_id": "A002"})   # 不同参数，应放行
    finally:
        ctx.reset()

    assert len(calls) == 2                          # A001 只执行一次，A002 执行一次
    assert r1 == {"order_id": "A001", "amount": 100}
    assert r2 == {"order_id": "A001", "amount": 100}  # 命中缓存，返回第一次结果
    assert r3 == {"order_id": "A002", "amount": 100}


def test_wrap_tool_写工具running残留拦截():
    from src.resume import idempotency as idm
    from src.resume import toolwrap as tw
    idm.ensure()

    calls = []

    def _fake_create(**kwargs) -> dict:
        calls.append(1)
        return {"ticket_id": "T001"}

    from langchain_core.tools import StructuredTool
    t = StructuredTool.from_function(
        func=_fake_create, name="create_ticket",
        description="建工单（写操作）")

    wrapped = tw.wrap_tool(t)

    # 预埋一条 running 占位，模拟「上次执行了副作用但没落表」
    cid = idm.make_call_id("t_wrap2", "create_ticket", {})
    idm.claim(cid, "t_wrap2", "create_ticket", {})

    from src import context
    ctx = context.bind(user_id="u1", session_id="s1", thread_id="t_wrap2")
    try:
        with pytest.raises(RuntimeError):
            wrapped.invoke({})
    finally:
        ctx.reset()

    assert calls == []                              # 写工具被拦截，没有二次执行


def test_wrap_tool_未启用时透传原工具():
    from src.resume import toolwrap as tw
    from langchain_core.tools import StructuredTool

    def _f() -> str:
        return "ok"

    t = StructuredTool.from_function(func=_f, name="dummy",
                                     description="d")
    assert tw.enabled() is True
    # 关闭开关后，wrap_tool 返回原对象
    os.environ["MJ_TOOL_IDEMPOTENCY"] = "0"
    try:
        assert tw.wrap_tool(t) is t
    finally:
        os.environ["MJ_TOOL_IDEMPOTENCY"] = "1"


def test_wrap_tools_非工具透传():
    from src.resume import toolwrap as tw
    sentinel = object()
    assert tw.wrap_tools([sentinel]) == [sentinel]
