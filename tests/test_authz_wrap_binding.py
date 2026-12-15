# -*- coding: utf-8 -*-
"""鉴权包装回归：多工具循环包装必须各自绑定自己的原函数（闭包晚绑定曾导致全调最后一个工具）。"""
import asyncio

import pytest
from langchain_core.tools import tool


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    db_file = tmp_path / "test_wrap.db"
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


def _fake_user():
    return {"id": "u_wrap", "role": "admin"}


def test_sync_tools_each_call_own_func(monkeypatch):
    from src.authz import gateway
    monkeypatch.setattr(gateway, "_current_user", _fake_user)

    @tool
    def tool_a(x: str) -> str:
        """A tool."""
        return "A:" + x

    @tool
    def tool_b(x: str) -> str:
        """B tool."""
        return "B:" + x

    wrapped = gateway.wrap_tools_with_authz([tool_a, tool_b])
    assert wrapped[0].name == "tool_a" and wrapped[1].name == "tool_b"
    assert wrapped[0].func(x="1") == "A:1"
    assert wrapped[1].func(x="2") == "B:2"


def test_async_tools_each_call_own_func(monkeypatch):
    from src.authz import gateway
    monkeypatch.setattr(gateway, "_current_user", _fake_user)

    @tool
    async def atool_a(x: str) -> str:
        """A async tool."""
        return "A:" + x

    @tool
    async def atool_b(x: str) -> str:
        """B async tool."""
        return "B:" + x

    wrapped = gateway.wrap_tools_with_authz([atool_a, atool_b])
    ra = asyncio.run(wrapped[0].ainvoke({"x": "1"}))
    rb = asyncio.run(wrapped[1].ainvoke({"x": "2"}))
    assert ra == "A:1"
    assert rb == "B:2"


def test_harness_profile_excludes_deepagents_virtual_fs_tools():
    """内置虚拟文件工具必须从模型可见工具里排除（否则模型会用它假装写文件）。"""
    from src.agent import core
    for name in ("ls", "read_file", "write_file", "edit_file", "glob", "grep"):
        assert name in core._DEEPAGENT_BUILTIN_FS_TOOLS
    from deepagents._models import get_model_identifier, get_model_provider
    from deepagents.profiles.harness.harness_profiles import _harness_profile_for_model
    from langchain_openai import ChatOpenAI
    m = ChatOpenAI(model="qwen-plus", base_url="https://example.invalid/v1",
                   api_key="k", max_retries=0)
    assert get_model_provider(m) == "openai"
    prof = _harness_profile_for_model(m, None)
    assert {"write_file", "ls", "glob", "read_file"} <= set(prof.excluded_tools)
