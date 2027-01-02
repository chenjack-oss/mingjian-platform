# -*- coding: utf-8 -*-
"""F1 回归（明辨端）：调用 Agentic RAG HTTP 接口时必须带 X-API-Key。

配套：RAG 服务端 `_check_api_key` 在配置 RAG_API_KEY 后校验 `X-API-Key`/Bearer。
"""
import pytest


@pytest.fixture(autouse=True)
def _restore_client():
    """每个用例前后重置模块级 httpx 客户端单例，避免跨用例串状态。"""
    from src.capabilities import agentic_rag as ar
    old_client, old_loop = ar._client, ar._client_loop
    ar._client, ar._client_loop = None, None
    yield
    try:
        if ar._client is not None and not ar._client.is_closed:
            ar._client = None
    finally:
        ar._client, ar._client_loop = old_client, old_loop


def test_client_sends_api_key_header(monkeypatch):
    from src import config as cfg
    from src.capabilities import agentic_rag as ar

    monkeypatch.setattr(cfg.settings, "agentic_rag_api_key", "rag-key-123")
    cli = ar._ensure_client()
    assert cli.headers.get("x-api-key") == "rag-key-123"


def test_client_omits_header_when_key_unset(monkeypatch):
    from src import config as cfg
    from src.capabilities import agentic_rag as ar

    monkeypatch.setattr(cfg.settings, "agentic_rag_api_key", "")
    cli = ar._ensure_client()
    assert "x-api-key" not in cli.headers
