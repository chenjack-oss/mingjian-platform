# -*- coding: utf-8 -*-
"""知识库接入状态（真实探活，供「知识库 · 技能」页渲染）。

为什么不直接在前端写「已接入」：状态必须来自运行时 —— MCP 子进程起没起来、
索引里到底有多少文档、是不是 mock 模式，这些静态文案永远不知道。
"""
from __future__ import annotations

import json
from typing import Any, Dict

from src.observe.logging_setup import get_logger

logger = get_logger(__name__)


def _as_dict(res: Any) -> Dict[str, Any]:
    if isinstance(res, dict):
        return res
    content = getattr(res, "content", res)
    if isinstance(content, dict):
        return content
    if isinstance(content, str):
        try:
            data = json.loads(content)
            return data if isinstance(data, dict) else {}
        except Exception:  # noqa: BLE001
            return {}
    return {}


async def collect() -> Dict[str, Any]:
    """汇总知识库健康信息。

    返回字段刻意不暴露服务器绝对路径（collection_or_dir 只取末段目录名）。
    """
    out: Dict[str, Any] = {
        "connected": False,
        "doc_count": None,
        "backend": "",
        "index": "",
        "embedding_dim": None,
        "reranker": None,
        "route": None,
        "mock": False,
        "channels": {},
    }

    # HTTP 通道（Agentic RAG 独立服务，深度通道）
    try:
        from src.capabilities import agentic_rag
        out["channels"]["http"] = (
            await agentic_rag.health() if agentic_rag.available()
            else {"ok": False, "channel": "off"}
        )
    except Exception as e:  # noqa: BLE001
        out["channels"]["http"] = {"ok": False, "error": f"{type(e).__name__}: {e}"}

    # MCP 通道（kb_lookup / kb_search / kb_stats）
    try:
        from src.mcp_client.client import langchain_tools
        tools = await langchain_tools(prefix="kb_") or []
        names = [str(getattr(t, "name", "")) for t in tools]
        out["channels"]["mcp"] = {"ok": bool(names), "tools": names}
        st_tool = next((t for t in tools if getattr(t, "name", "") == "kb_stats"), None)
        if st_tool is not None:
            res = _as_dict(await st_tool.ainvoke({}))
            if res.get("error"):
                out["error"] = str(res.get("error"))
            else:
                raw_dir = str(res.get("collection_or_dir") or "").replace("\\", "/")
                out.update({
                    "connected": int(res.get("doc_count") or 0) > 0,
                    "doc_count": res.get("doc_count"),
                    "backend": str(res.get("backend") or ""),
                    "index": raw_dir.rsplit("/", 1)[-1] if raw_dir else "",
                    "embedding_dim": res.get("embedding_dim"),
                    "reranker": bool(res.get("use_reranker")),
                    "route": bool(res.get("use_route")),
                    "mock": bool(res.get("mock_llm") or res.get("mock_retrieval")),
                })
    except Exception as e:  # noqa: BLE001
        out["channels"]["mcp"] = {"ok": False, "error": f"{type(e).__name__}: {e}"}

    return out
