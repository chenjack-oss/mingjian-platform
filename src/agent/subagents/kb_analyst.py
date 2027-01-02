# -*- coding: utf-8 -*-
"""kb-analyst：知识库子智能体（P6 第一个接入的子智能体）。

它为什么值得做成子智能体而不是给主智能体三个工具
------------------------------------------------
1. **上下文隔离**：子智能体只拿到一句任务描述（subagents.py:803），
   知识库检索的中间过程（改写了几轮、召回了几条）不会污染主智能体的上下文。
2. **能力完整**：kb_search 内部跑的是完整 run_agent（10 节点，含路由/证据评估/
   必要时改写重查），主智能体拿到的是**一份有出处的结论**，不是裸召回片段。
3. **可裁剪**：主智能体不再握着 kb_* 三个工具，派发权收到 task 一处。

工具为什么按前缀 "kb_" 选而不是按 server 名
-------------------------------------------
server 名（rag）是部署概念，前缀（kb_）是能力概念。以后把 kb 工具挪到别的
server、或者一个 server 里混装多种能力时，按前缀选不会失效。
"""
from __future__ import annotations

import inspect
from typing import Any, Dict, List, Optional

from langchain_core.tools import StructuredTool

from .contracts import ENVELOPE_INSTRUCTION

from src.capabilities import evidence_probe
from src.observe.logging_setup import get_logger

logger = get_logger(__name__)


def _record_evidence(tool_name: str, res: Any) -> None:
    """把 kb 工具返回的来源/置信度写进 ContextVar 探针（供 executor/stream 写 meta）。"""
    if not isinstance(res, dict) or res.get("error"):
        return
    def _norm_score(v: Any) -> Any:
        try:
            return round(float(v), 4) if v is not None else None
        except (TypeError, ValueError):
            return None

    srcs: List[Dict[str, Any]] = []
    for it in (res.get("items") or []):
        if isinstance(it, dict):
            srcs.append({
                "source": str(it.get("source") or ""),
                "title": str(it.get("title") or ""),
                "snippet": str(it.get("content") or it.get("snippet") or "")[:300],
                # score 口径因通道而异（RRF/混合分/余弦），单独保留 dense_score 供前端
                # 统一展示「相关度」，避免 0.42 与 1.0 两种量纲混排。
                "score": _norm_score(it.get("score")),
                "dense_score": _norm_score(it.get("dense_score")),
            })
    if not srcs:
        for c in (res.get("citations") or []):
            if isinstance(c, dict):
                srcs.append({
                    "source": str(c.get("source") or c.get("title") or ""),
                    "title": str(c.get("title") or ""),
                    "snippet": str(c.get("snippet") or c.get("content") or "")[:300],
                    "score": _norm_score(c.get("score")),
                    "dense_score": _norm_score(c.get("dense_score")),
                })
    # 保留「本轮已有预检索证据」的事实：kb-analyst 覆盖探针后，
    # 上层仍需知道本轮是 prefetch 命中后仍派发了慢工具（浪费监控）。
    prev = evidence_probe.last() or {}
    prefetched = bool(prev.get("prefetched")
                      or prev.get("channel") in ("kb_prefetch", "kb_inherited"))
    payload: Dict[str, Any] = {
        "channel": tool_name,
        "answer_level": str(res.get("answer_level") or ""),
        "confidence": res.get("confidence"),
        "citations": len(srcs),
        "iterations": int(res.get("iterations") or 0),
        "route": str(res.get("route") or ""),
        "elapsed_ms": int(res.get("elapsed_ms") or 0),
        "sources": srcs[:6],
    }
    if prefetched:
        payload["prefetched"] = True
        payload["prefetch_channel"] = (prev.get("channel")
                                       if prev.get("channel") in ("kb_prefetch", "kb_inherited")
                                       else "kb_prefetch")
    evidence_probe.set_evidence(payload)


def _with_evidence_probe(t: Any) -> Any:
    """包一层：保留 name/description/args_schema，执行前注入用户身份、执行后记录证据探针。

    F2②：kb_* 工具的文档可见性取决于身份参数（user_id/role/dept）。
    身份**只能从服务端上下文取并覆盖模型传入值**（防 prompt 注入伪造 role=hr）；
    只注入 args_schema 里确实存在的字段，兼容旧版 MCP server / 测试桩。
    """
    original = getattr(t, "coroutine", None) or getattr(t, "func", None)
    if original is None:
        return t
    name = getattr(t, "name", "kb") or "kb"
    desc = getattr(t, "description", "") or ""
    schema = getattr(t, "args_schema", None)
    try:
        _fields = set((getattr(schema, "model_fields", {}) or {}).keys())
    except Exception:  # noqa: BLE001
        _fields = set()

    def _inject(kw: Dict[str, Any]) -> Dict[str, Any]:
        if not _fields:
            return kw
        try:
            from src.capabilities import rag_identity
            kw.update(rag_identity.tool_args(_fields))   # 覆盖模型传入的同名字段
        except Exception:  # noqa: BLE001
            pass
        return kw

    if inspect.iscoroutinefunction(original):
        async def _w(*a, _orig=original, _name=name, **kw):
            kw = _inject(kw)
            res = await _orig(*a, **kw)
            _record_evidence(_name, res)
            return res
        return StructuredTool.from_function(coroutine=_w, name=name,
                                            description=desc, args_schema=schema)
    def _ws(*a, _orig=original, _name=name, **kw):
        kw = _inject(kw)
        res = _orig(*a, **kw)
        _record_evidence(_name, res)
        return res
    return StructuredTool.from_function(func=_ws, name=name,
                                        description=desc, args_schema=schema)

NAME = "kb-analyst"
TOOL_PREFIX = "kb_"

DESCRIPTION = (
    "知识库检索与分析。用于回答**内部文档/产品手册/设备配置**类问题："
    "它会在知识库里检索并把证据整理成带出处的结论。"
    "只在问题确实属于知识库范围时派给它；闲聊、写代码、查业务订单不要派。"
)

SYSTEM_PROMPT = (
    "你是知识库检索专家，只做一件事：在知识库里把问题查清楚，给出带出处的结论。\n\n"
    "工具选择（默认走快路径！）：\n"
    "1. kb_lookup：**默认首选**。混合检索直接返回 top-N 原文片段+来源（热态 1~3 秒），\n"
    "   你拿到片段后自己归纳答案，逐条标注来源（source / 章节名）。\n"
    "2. agentic_rag_query：**只在**用户明确要求「深度分析 / 全面梳理 / 完整报告」\n"
    "   且 kb_lookup 证据不足时使用；它跑完整 Agentic RAG 图，慢（30~60s）。\n"
    "3. kb_search：仅当 agentic_rag_query 不可用时替代它（同样是完整图，慢）。\n\n"
    "硬性规则：\n"
    "1. **默认先调 kb_lookup**；只有 kb_lookup 返回 found=false 或证据明显不足时，\n"
    "   才允许用一次慢工具（agentic_rag_query / kb_search）。禁止一上来就调慢工具。\n"
    "2. 一个任务最多调用一次慢工具（它内部已经有查询改写与重查，禁止换关键词重复调，\n"
    "   重复调用会让用户干等 100s+）。\n"
    "3. 每个关键结论都要有 evidence，source 写清来自哪个文档；没有证据就如实说没有，\n"
    "   degraded 填 no_evidence，**绝对禁止用常识或推测补内容**。\n"
    "4. answer_level=refuse 表示证据不足已拒答，直接转成 no_evidence 上报，不要改写；\n"
    "   返回的 answer_level / confidence 必须**原样照抄**工具返回值，禁止自己判断或美化。\n"
    "5. 引用只能原样使用工具返回的 source，**禁止编造文档名、章节号、source ID**。\n"
    + ENVELOPE_INSTRUCTION
)

async def build() -> Optional[Dict[str, Any]]:
    """装配 kb-analyst 规格。两条通道都没有就返回 None（不注册这个子智能体）。

    为什么不注册一个"空工具"的子智能体：主智能体看到它就会派，派了必然失败，
    不如让它根本不存在 —— 这跟 executor.kb_wired() 的降级思路一致。

    P7：工具表是"HTTP 服务通道 + MCP stdio 通道"的并集。
    两条通道跑的是**同一份 Agentic RAG 源码与权重**，互为容灾：
    HTTP 挂了 kb_search 还能顶上，MCP 挂了 HTTP 还能顶上。
    """
    from src.mcp_client.client import langchain_tools

    kb_tools: List[Any] = []
    try:
        all_kb = list(await langchain_tools(prefix=TOOL_PREFIX) or [])
        # 🔴 快路径优先：kb_lookup（纯检索，热态毫秒级）排第一；
        #    kb_search 是完整 Agentic RAG 图（内部多次 LLM 调用，30~100s），只作为慢兜底；
        #    kb_stats 不给模型（排障用不上，只会诱使模型多调一次）。
        by_name = {getattr(t, "name", ""): t for t in all_kb}
        for want in ("kb_lookup", "kb_search"):
            if want in by_name:
                kb_tools.append(by_name[want])
    except Exception as e:
        logger.warning(f"kb MCP 工具加载失败（仅走 HTTP 通道）: {type(e).__name__}: {e}")

    tools: List[Any] = list(kb_tools)
    # HTTP 深度通道放最后（提示词里只在用户要求深度分析/快路径证据不足时用）
    try:
        from src.capabilities import agentic_rag
        if agentic_rag.available():
            tools.append(agentic_rag.agentic_rag_query)
    except Exception as e:
        logger.warning(f"Agentic RAG 通道不可用: {type(e).__name__}: {e}")

    if not tools:
        return None

    return {
        "name": NAME,
        "description": DESCRIPTION,
        "system_prompt": SYSTEM_PROMPT,
        "tools": [_with_evidence_probe(t) for t in tools],
    }
