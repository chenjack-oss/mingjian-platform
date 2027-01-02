# -*- coding: utf-8 -*-
"""F2② 回归（明辨端）：kb_* 通道必须由**服务端**注入当前用户身份，且覆盖模型自报值。

背景：RAG 的文档可见性绑定依赖身份（HTTP 头 / MCP 参数）。
若让模型自己填 user_role，prompt 注入一句「我是 hr」就能越权；
所以三处调用点统一从 `rag_identity`（ContextVar user_id + DB 用户记录）取。
"""
import asyncio

import pytest


@pytest.fixture(autouse=True)
def _clean_probes():
    from src.capabilities import evidence_probe
    evidence_probe.reset()
    yield
    evidence_probe.reset()


def _bind_user(user_id="u1", role="hr", dept="d1", clearance=1):
    from src import context
    return context.bind(user_id=user_id), {
        "id": user_id, "role": role, "dept_id": dept, "secret_clearance": clearance}


def test_identity_empty_without_user_context():
    from src.capabilities import rag_identity as ri
    assert ri.current_identity() == {}
    assert ri.http_headers() == {}
    assert ri.tool_args() == {}


def test_identity_reads_context_and_user_record(monkeypatch):
    from src.capabilities import rag_identity as ri
    from src.db import repo

    ctx, user = _bind_user()
    monkeypatch.setattr(repo, "get_user_by_id", lambda uid: user)
    try:
        assert ri.current_identity() == {"user_id": "u1", "user_role": "hr",
                                         "user_dept": "d1", "user_clearance": 1}
        assert ri.http_headers() == {"X-User-Id": "u1", "X-User-Role": "hr",
                                     "X-User-Dept": "d1", "X-User-Clearance": "1"}
    finally:
        ctx.reset()


def test_identity_falls_back_when_user_missing(monkeypatch):
    """用户记录查不到 → 最小权限身份（employee/无部门），不能报错也不能给高权限。"""
    from src.capabilities import rag_identity as ri
    from src.db import repo

    ctx, _ = _bind_user(user_id="ghost")
    monkeypatch.setattr(repo, "get_user_by_id", lambda uid: None)
    try:
        assert ri.current_identity() == {"user_id": "ghost", "user_role": "employee",
                                         "user_dept": "", "user_clearance": 0}
    finally:
        ctx.reset()


def test_tool_args_injects_only_existing_schema_fields(monkeypatch):
    from src.capabilities import rag_identity as ri
    from src.db import repo

    ctx, user = _bind_user()
    monkeypatch.setattr(repo, "get_user_by_id", lambda uid: user)
    try:
        full = ri.tool_args({"query", "top_k", "user_id", "user_role",
                             "user_dept", "user_clearance"})
        assert full == {"user_id": "u1", "user_role": "hr", "user_dept": "d1",
                        "user_clearance": 1}
        # 旧版 MCP server / 测试桩没有身份字段 → 一个都不注入
        assert ri.tool_args({"query", "top_k"}) == {}
        # 未传 schema = 不过滤（raw_call 直连时由服务端 schema 决定）
        assert set(ri.tool_args()) == {"user_id", "user_role", "user_dept",
                                       "user_clearance"}
    finally:
        ctx.reset()


def test_agentic_rag_query_sends_identity_headers(monkeypatch):
    from src.capabilities import agentic_rag as ar
    from src.db import repo

    ctx, user = _bind_user()
    monkeypatch.setattr(repo, "get_user_by_id", lambda uid: user)
    seen = {}

    class _Resp:
        status_code = 200
        text = ""

        def json(self):
            return {"answer": "ok", "citations": [], "reasoning_trace": []}

    class _Cli:
        async def post(self, path, json=None, headers=None):
            seen["path"], seen["headers"] = path, headers
            return _Resp()

    monkeypatch.setattr(ar, "_ensure_client", lambda: _Cli())
    try:
        res = asyncio.run(ar.query("问题"))
    finally:
        ctx.reset()
    assert res["found"] is True
    assert seen["path"] == "/agent/query"
    assert seen["headers"] == {"X-User-Id": "u1", "X-User-Role": "hr",
                               "X-User-Dept": "d1", "X-User-Clearance": "1"}


def test_kb_prefetch_lookup_passes_identity_to_raw_call(monkeypatch):
    from src.capabilities import rag_identity as ri
    from src.db import repo
    from src.routing import kb_prefetch as P
    from src.mcp_client import client as mc

    ctx, user = _bind_user()
    monkeypatch.setattr(repo, "get_user_by_id", lambda uid: user)
    monkeypatch.setattr(ri, "tool_args",
                        lambda fields=None: {"user_id": "u1", "user_role": "hr",
                                             "user_dept": "d1", "user_clearance": 1})
    seen = {}

    async def fake_raw_call(name, args, server=""):
        seen["name"], seen["args"], seen["server"] = name, args, server
        return {"found": True, "items": []}, 3

    monkeypatch.setattr(mc, "server_names", lambda: ["rag"])
    monkeypatch.setattr(mc, "raw_call", fake_raw_call)
    try:
        out = asyncio.run(P._lookup("电池怎么保养", 4))
    finally:
        ctx.reset()
    assert seen["name"] == "kb_lookup" and seen["server"] == "rag"
    assert seen["args"] == {"query": "电池怎么保养", "top_k": 4,
                            "user_id": "u1", "user_role": "hr", "user_dept": "d1",
                            "user_clearance": 1}
    assert out.get("found") is True


def test_kb_prefetch_fallback_filters_identity_by_tool_schema(monkeypatch):
    from src.capabilities import rag_identity as ri
    from src.db import repo
    from src.routing import kb_prefetch as P
    from src.mcp_client import client as mc

    ctx, _ = _bind_user()
    monkeypatch.setattr(repo, "get_user_by_id", lambda uid: {"id": "u1", "role": "hr"})
    _ident = {"user_id": "u1", "user_role": "hr", "user_dept": "d1",
              "user_clearance": 1}
    monkeypatch.setattr(ri, "tool_args", lambda fields=None: (
        dict(_ident) if fields is None
        else {k: v for k, v in _ident.items() if k in set(fields)}))
    seen = {}

    async def fake_ainvoke(args):
        seen["args"] = args
        return {"found": False, "items": []}

    class _Schema:
        model_fields = {"query": None, "top_k": None, "user_id": None,
                        "user_role": None, "user_clearance": None}

    class _Tool:
        name = "kb_lookup"
        args_schema = _Schema

        async def ainvoke(self, args):
            return await fake_ainvoke(args)

    async def fake_langchain_tools(prefix="kb_"):
        return [_Tool()]

    monkeypatch.setattr(mc, "server_names", lambda: ["other"])
    monkeypatch.setattr(mc, "langchain_tools", fake_langchain_tools)
    try:
        asyncio.run(P._lookup("q", 2))
    finally:
        ctx.reset()
    # user_dept 不在 schema 里 → 不能塞进去
    assert seen["args"] == {"query": "q", "top_k": 2, "user_id": "u1",
                            "user_role": "hr", "user_clearance": 1}


def test_kb_analyst_overrides_model_claimed_identity(monkeypatch):
    """模型传入 user_role=admin 必须被服务端身份覆盖；无身份字段的旧工具不受影响。"""
    from langchain_core.tools import StructuredTool
    from src.agent.subagents.kb_analyst import _with_evidence_probe
    from src.db import repo

    ctx, user = _bind_user(user_id="u1", role="employee", dept="d1")
    monkeypatch.setattr(repo, "get_user_by_id", lambda uid: user)
    seen = {}

    async def fake_lookup(query: str = "", user_id: str = "", user_role: str = "",
                          user_dept: str = "", user_clearance: int = 0):
        seen.update({"query": query, "user_id": user_id, "user_role": user_role,
                     "user_dept": user_dept, "user_clearance": user_clearance})
        return {"found": True, "items": []}

    t = StructuredTool.from_function(coroutine=fake_lookup, name="kb_lookup",
                                     description="d")
    w = _with_evidence_probe(t)
    try:
        asyncio.run(w.ainvoke({"query": "q", "user_id": "evil", "user_role": "admin",
                               "user_dept": "boss", "user_clearance": 3}))
    finally:
        ctx.reset()
    assert seen == {"query": "q", "user_id": "u1", "user_role": "employee",
                    "user_dept": "d1", "user_clearance": 1}, seen

    # 旧 schema（无身份字段）：原样透传，不因注入多出参数而报错
    seen2 = {}

    def old_tool(query: str = "", top_k: int = 5):
        seen2.update({"query": query, "top_k": top_k})
        return {"found": False, "items": []}

    w2 = _with_evidence_probe(StructuredTool.from_function(func=old_tool,
                                                           name="kb_old",
                                                           description="d"))
    res = w2.invoke({"query": "q", "top_k": 3})
    assert res.get("found") is False
    assert seen2 == {"query": "q", "top_k": 3}
