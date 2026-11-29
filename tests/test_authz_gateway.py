# -*- coding: utf-8 -*-
"""Tool Gateway P2 验证：工具级 + 资源级 + 参数级三级鉴权，越权必须被拒。"""
import pytest


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    db_file = tmp_path / "test_gw.db"
    monkeypatch.setenv("MJ_DB_URL", f"sqlite:///{db_file}")
    from src import config as _cfg
    monkeypatch.setattr(_cfg.settings, "db_url", f"sqlite:///{db_file}")
    from src.db import engine as dbeng
    dbeng._engine = None
    dbeng._initialized = False
    dbeng.init_db()
    yield
    dbeng._engine = None
    dbeng._initialized = False


def _u(uid, role="employee", dept="d_ai"):
    return {"id": uid, "role": role, "dept_id": dept, "secret_clearance": None}


# ---------------------------------------------------------------------------
# 1. 工具级
# ---------------------------------------------------------------------------

def test_员工调HR工具被拒():
    from src.authz import check_tool_permission
    ok, reason = check_tool_permission("hr_query", {}, _u("u1", "employee"))
    assert not ok and "无权" in reason


def test_HR调HR工具放行():
    from src.authz import check_tool_permission
    ok, _ = check_tool_permission("hr_query", {"target_id": "h1"}, _u("h1", "hr"))
    assert ok


def test_员工调知识库放行():
    from src.authz import check_tool_permission
    ok, _ = check_tool_permission("kb_search", {"query": "x"}, _u("u1"))
    assert ok


def test_未认证用户一律拒():
    from src.authz import check_tool_permission
    ok, _ = check_tool_permission("kb_search", {}, None)
    assert not ok


# ---------------------------------------------------------------------------
# 2. 资源级（doc_id → can_access）
# ---------------------------------------------------------------------------

def test_无权文档被拒():
    from src.authz import check_tool_permission
    from src.db import engine as db
    from src.db.engine import documents as docs
    db.execute(docs.insert().values(id="doc1", org_id="o1", dept_id="d_hr",
                                    secret_level=3, owner_id="h1"))
    ok, reason = check_tool_permission("read_uploaded_file", {"doc_id": "doc1"},
                                       _u("u1", "employee", "d_ai"))
    assert not ok and "无权访问文档" in reason


def test_有权文档放行():
    from src.authz import check_tool_permission
    from src.db import engine as db
    from src.db.engine import documents as docs
    db.execute(docs.insert().values(id="doc2", org_id="o1", dept_id="d_ai",
                                    secret_level=2, owner_id="u2"))
    ok, _ = check_tool_permission("read_uploaded_file", {"doc_id": "doc2"},
                                  _u("u1", "employee", "d_ai"))
    assert ok


# ---------------------------------------------------------------------------
# 3. 参数级（只能查自己）
# ---------------------------------------------------------------------------

def test_查他人数据被拒():
    from src.authz import check_tool_permission
    ok, reason = check_tool_permission("hr_query", {"target_id": "u2"}, _u("h1", "hr"))
    assert not ok and "只能查询自己" in reason


def test_查自己数据放行():
    from src.authz import check_tool_permission
    ok, _ = check_tool_permission("hr_query", {"target_id": "h1"}, _u("h1", "hr"))
    assert ok


# ---------------------------------------------------------------------------
# 4. 包装后越权返回 denied（而非抛异常）
# ---------------------------------------------------------------------------

def test_包装后员工越权返回denied(monkeypatch):
    from langchain_core.tools import tool

    from src.authz import gateway as gw

    @tool
    def hr_query(target_id: str = "") -> str:
        """人事数据查询（仅 HR）"""
        return "secret-salary"

    monkeypatch.setattr(gw, "_current_user",
                        lambda: {"id": "u1", "role": "employee", "dept_id": "d_ai"})
    guarded = gw.wrap_tools_with_authz([hr_query])
    out = guarded[0].invoke({"target_id": "u1"})
    assert isinstance(out, dict) and out.get("denied") is True
    assert "无权" in str(out.get("error", ""))


def test_包装后HR放行(monkeypatch):
    from langchain_core.tools import tool

    from src.authz import gateway as gw

    @tool
    def hr_query(target_id: str = "") -> str:
        """人事数据查询（仅 HR）"""
        return "ok-data"

    monkeypatch.setattr(gw, "_current_user",
                        lambda: {"id": "h1", "role": "hr", "dept_id": "d_hr"})
    guarded = gw.wrap_tools_with_authz([hr_query])
    out = guarded[0].invoke({"target_id": "h1"})
    assert out == "ok-data"           # 有权 → 正常执行


def test_重复包装幂等(monkeypatch):
    from langchain_core.tools import tool

    from src.authz import gateway as gw

    @tool
    def kb_search(query: str = "") -> str:
        """知识库检索"""
        return "hit"

    monkeypatch.setattr(gw, "_current_user",
                        lambda: {"id": "u1", "role": "employee", "dept_id": "d_ai"})
    once = gw.wrap_tools_with_authz([kb_search])
    twice = gw.wrap_tools_with_authz(once)   # 已包过应跳过
    assert twice[0].invoke({"query": "x"}) == "hit"
