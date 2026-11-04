# -*- coding: utf-8 -*-
"""阶段1 验收：_stream_graph 首跑/续跑共用同一条解析路径。

验证三点（纯逻辑，用 fake graph 的 astream 喂假 chunk，不碰真实 LLM）：
1. 首跑（stream_input={"messages": [...]}）产出 token/tool/done 事件；
2. 续跑（stream_input=None）也走同一路径（行为一致，不再是两份代码）；
3. initial_text 兜底：续跑没产出新文本时，done.content 回落到 initial_text。
"""
import asyncio

import pytest

lc = pytest.importorskip("langchain_core.messages")
AIMessageChunk = lc.AIMessageChunk

from src.agent.core import _stream_graph


def _chunk(id_, text=None, tool_calls=None, usage=None):
    kwargs = {"content": text or "", "id": id_}
    if tool_calls:
        kwargs["tool_calls"] = tool_calls
    if usage:
        # usage_metadata 需要 total_tokens（pydantic 校验）
        kwargs["usage_metadata"] = dict(usage, total_tokens=sum(usage.values()))
    return AIMessageChunk(**kwargs)


class _FakeGraph:
    """假图：astream 返回预设的 chunk 序列。"""
    def __init__(self, chunks):
        self._chunks = chunks
        self.last_input = None

    async def astream(self, stream_input, config=None, stream_mode="messages"):
        self.last_input = stream_input
        for c in self._chunks:
            yield (c, {"langgraph_node": "agent"})


def _collect(events):
    async def _go():
        return [e async for e in events]
    return asyncio.run(_go())


def test_首跑产出token和done():
    graph = _FakeGraph([_chunk("m1", "你好", usage={"input_tokens": 10, "output_tokens": 2})])
    evs = _collect(_stream_graph(graph, {"messages": [{"role": "user", "content": "hi"}]}, {}))
    types = [e["type"] for e in evs]
    assert "token" in types and "done" in types
    assert graph.last_input == {"messages": [{"role": "user", "content": "hi"}]}
    done = evs[-1]
    assert done["type"] == "done"
    assert done["content"] == "你好"
    # _stream_graph 会收集 usage_metadata 里所有 int/float 字段（含 total_tokens），
    # 这里只断言关键字段存在且值正确，不精确断言完整 dict。
    assert done["usage"]["input_tokens"] == 10
    assert done["usage"]["output_tokens"] == 2


def test_续跑传None从checkpoint继续():
    graph = _FakeGraph([_chunk("m1", "续跑内容")])
    evs = _collect(_stream_graph(graph, None, {}))
    assert graph.last_input is None          # 续跑：input 必须是 None
    assert evs[-1]["content"] == "续跑内容"


def test_续跑无新文本时回落initial_text():
    graph = _FakeGraph([_chunk("m1", "", tool_calls=[{"name": "query_order", "args": {}, "id": "c1"}])])
    evs = _collect(_stream_graph(graph, None, {}, initial_text="之前已生成的半截"))
    assert evs[-1]["type"] == "done"
    assert evs[-1]["content"] == "之前已生成的半截"


def test_首跑无文本时用默认兜底():
    graph = _FakeGraph([_chunk("m1", "")])
    evs = _collect(_stream_graph(graph, {"messages": []}, {}))
    assert evs[-1]["content"] == "（模型未返回内容）"


def test_工具名去重():
    # 同一工具分片只推一次 name 事件（第二片 name 为空、index 相同）
    graph = _FakeGraph([
        _chunk("m1", "", tool_calls=[{"name": "query_order", "args": {}, "id": "c1"}]),
        _chunk("m1", "", tool_calls=[{"name": "", "args": {}, "id": "c1"}]),
    ])
    evs = _collect(_stream_graph(graph, {"messages": []}, {}))
    tool_evs = [e for e in evs if e["type"] == "tool"]
    assert len(tool_evs) == 1
    assert tool_evs[0]["name"] == "query_order"


def test_异常产出error事件():
    class _Boom:
        async def astream(self, stream_input, config=None, stream_mode="messages"):
            raise RuntimeError("boom")
            yield  # pragma: no cover
    evs = _collect(_stream_graph(_Boom(), {"messages": []}, {}))
    assert evs[0]["type"] == "error"
    assert "RuntimeError" in evs[0]["error"]
