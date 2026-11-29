# -*- coding: utf-8 -*-
"""记忆主动查询工具（M6）：把记忆从「被动注入」升级为「可被 Agent 主动检索」。

之前记忆是 inject_memories 每次对话被动塞 top-5 条，Agent 无法主动说「帮我回忆一下
之前聊过的 X」。这里把两条记忆能力暴露成工具，让 Agent 主动检索：

- memory_search：按 query 五信号检索（dense + sparse + 实体 + importance + recency）
- memory_entities：按实体名做多跳图遍历（Neo4j 关系图）

这与被动注入是「正交互补」：注入保证「默认记得」，主动查询保证「按需深挖」。

🔴 语义质量依赖 BGE-M3（服务器 MJ_EMBEDDING_BACKEND=bge-m3），本地 mock 只验证代码路径。
"""
from __future__ import annotations

import asyncio
import json

from langchain_core.tools import tool

from src import context


@tool
async def memory_search(query: str, limit: int = 5) -> str:
    """检索关于当前用户的长期记忆（事实/偏好/历史会话摘要）。

    当需要回忆用户之前说过的事实、偏好、做过的项目或决策时调用。
    Args:
        query: 检索关键词或问题，如「用户的技术栈」「用户做过的项目」「用户喜欢什么格式」
        limit: 返回条数，默认 5
    Returns:
        JSON 数组，每项含 kind（fact/preference/episode）与 content；无结果返回 []
    """
    from src.agent import embedding
    from src.db import repo

    uid = context.get_user_id() or ""
    if not uid:
        return "[]"
    qvec = await asyncio.to_thread(embedding.encode_dense, query)
    qsparse = await asyncio.to_thread(embedding.encode_sparse, query)
    hits = repo.search_memories(uid, "user", qvec, query_sparse=qsparse,
                                query=query, limit=limit)
    return json.dumps(
        [{"kind": h.get("kind"), "content": h.get("content")} for h in hits],
        ensure_ascii=False)


@tool
def memory_entities(name: str, depth: int = 2) -> str:
    """查询与某个实体相关的其他实体（多跳图遍历）。

    当需要回忆「和 X 有关的项目/技术/人」时调用。
    Args:
        name: 实体名，如「LangGraph」「掌柜问数」
        depth: 遍历深度（1=直接相关，2=间接相关），默认 2
    Returns:
        JSON 数组，每项含 name 与 type；无结果返回 []
    """
    from src.agent import graph_memory as _graph

    related = _graph.related_entities(name, depth=depth)
    return json.dumps(related, ensure_ascii=False)
