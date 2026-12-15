# -*- coding: utf-8 -*-
"""知识库状态探活（/v1/kb/status）单测。"""
import asyncio


def test_kb_status_collect_parses_stats(monkeypatch):
    from src.capabilities import kb_status
    import src.mcp_client.client as mc

    class FakeTool:
        def __init__(self, name, res):
            self.name = name
            self._res = res
        async def ainvoke(self, args):
            return self._res

    async def fake_tools(prefix=""):
        return [
            FakeTool("kb_stats", {
                "backend": "local", "collection_or_dir": "/opt/agentic-rag/.index/local_norefine",
                "doc_count": 5734, "embedding_dim": 1024, "use_reranker": True,
                "use_route": True, "mock_llm": False, "mock_retrieval": False,
            }),
            FakeTool("kb_lookup", {}), FakeTool("kb_search", {}),
        ]

    monkeypatch.setattr(mc, "langchain_tools", fake_tools)
    import src.capabilities.agentic_rag as ar
    async def fake_health():
        return {"ok": True, "channel": "http"}
    monkeypatch.setattr(ar, "available", lambda: True)
    monkeypatch.setattr(ar, "health", fake_health)

    out = asyncio.run(kb_status.collect())
    assert out["connected"] is True
    assert out["doc_count"] == 5734
    assert out["backend"] == "local"
    assert out["index"] == "local_norefine", "只暴露目录末段，不泄露服务器绝对路径"
    assert out["reranker"] is True and out["route"] is True and out["mock"] is False
    assert out["channels"]["mcp"]["ok"] is True
    assert "kb_stats" in out["channels"]["mcp"]["tools"]
    assert out["channels"]["http"]["ok"] is True


def test_kb_status_not_ready_when_stats_error(monkeypatch):
    from src.capabilities import kb_status
    import src.mcp_client.client as mc

    class FakeTool:
        name = "kb_stats"
        async def ainvoke(self, args):
            return {"error": "boom"}

    async def fake_tools(prefix=""):
        return [FakeTool()]

    monkeypatch.setattr(mc, "langchain_tools", fake_tools)
    import src.capabilities.agentic_rag as ar
    monkeypatch.setattr(ar, "available", lambda: False)

    out = asyncio.run(kb_status.collect())
    assert out["connected"] is False
    assert out["doc_count"] is None
    assert out.get("error") == "boom"
    assert out["channels"]["http"]["ok"] is False


def test_kb_status_survives_mcp_exception(monkeypatch):
    from src.capabilities import kb_status
    import src.mcp_client.client as mc

    async def boom(prefix=""):
        raise RuntimeError("mcp down")

    monkeypatch.setattr(mc, "langchain_tools", boom)
    import src.capabilities.agentic_rag as ar
    monkeypatch.setattr(ar, "available", lambda: False)

    out = asyncio.run(kb_status.collect())
    assert out["connected"] is False
    assert out["channels"]["mcp"]["ok"] is False
    assert "mcp down" in out["channels"]["mcp"]["error"]
