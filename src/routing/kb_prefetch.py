# -*- coding: utf-8 -*-
"""知识库自动预检索（KB-first）。

为什么要有这一层
----------------
实测（2026-12-16）：auto 档问「电池充电注意事项有哪些？」时，主模型直接凭
参数记忆作答、一次工具都没调、0 条来源 —— 答案看起来很像样，但在企业场景里
这是不可接受的：用户无法分辨哪句来自公司文档、哪句是模型自己编的。

只靠提示词约束不够（软约束，模型会偷懒）。这里做**确定性预检索**：
请求进图之前用 kb_lookup（纯检索，热态 0.4s）查一次，只有稠密余弦分数
>= 阈值（默认 0.60；实测相关问句 0.70+，无关问句 0.48~0.52）的片段才会被
注入上下文。命中时模型拿到原文片段 + 强约束提示词，并且证据探针已写入
meta.sources，前端会显示参考来源；未命中则完全走原流程，不拖慢普通问答。

适用范围：auto / rag 两档。direct 明确不检索；tool 走业务工具；research 有自己的
多步检索与联网流程。
"""
from __future__ import annotations

import json
from typing import Any, Dict, List, Optional

from src.config import settings
from src.observe.logging_setup import get_logger

logger = get_logger(__name__)

# 只在这两个档位做预检索：rag 是必检、auto 是知识类问题兜底
PREFETCH_TIERS = ("auto", "rag")
# 最多注入几条片段（多了会挤占上下文，且末尾低相关片段反而干扰）
_MAX_ITEMS = 5
# 单条片段截断长度（kb_lookup 原始 content 已截过一次，这里再兜一层）
_SNIPPET_CHARS = 1200


def _as_dict(res: Any) -> Dict[str, Any]:
    """MCP 工具返回值统一成 dict（兼容 ToolMessage / JSON 字符串 / 已是 dict）。"""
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
    if isinstance(content, list):
        # MCP content 列表：[{"type": "text", "text": "{...json...}"}]
        for part in content:
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                try:
                    data = json.loads(part["text"])
                    if isinstance(data, dict):
                        return data
                except Exception:  # noqa: BLE001
                    continue
    return {}


async def _lookup(query: str, top_k: int = 5) -> Dict[str, Any]:
    """通过 MCP 调 kb_lookup（只读工具，不经过网关；失败返回空 dict）。"""
    from src.mcp_client.client import langchain_tools

    tools = await langchain_tools(prefix="kb_") or []
    tool = next((t for t in tools if getattr(t, "name", "") == "kb_lookup"), None)
    if tool is None:
        return {}
    res = await tool.ainvoke({"query": query, "top_k": top_k})
    return _as_dict(res)


def select_items(items: Any, min_score: float) -> List[Dict[str, Any]]:
    """只保留 dense_score >= 阈值的片段，按相关度降序截取前 N 条。

    为什么不用 RRF score：RRF 只用于排序，最高分恒为 1.0，无法判断绝对相关性；
    dense_score 是余弦原值，才有绝对意义。
    """
    kept: List[tuple] = []
    for it in items or []:
        if not isinstance(it, dict):
            continue
        try:
            ds = float(it.get("dense_score") or 0.0)
        except (TypeError, ValueError):
            ds = 0.0
        if ds >= min_score:
            kept.append((ds, it))
    kept.sort(key=lambda x: -x[0])
    out: List[Dict[str, Any]] = []
    for ds, it in kept[:_MAX_ITEMS]:
        item = dict(it)
        item["dense_score"] = ds
        out.append(item)
    return out


def to_sources(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """转成前端来源卡片 / meta.sources 的统一结构。"""
    out: List[Dict[str, Any]] = []
    for it in items:
        out.append({
            "source": str(it.get("source") or ""),
            "title": str(it.get("title") or ""),
            "snippet": str(it.get("content") or it.get("snippet") or "")[:300],
            "score": it.get("score"),
            "dense_score": round(float(it.get("dense_score") or 0.0), 4),
        })
    return out


def format_block(items: List[Dict[str, Any]]) -> str:
    """拼成注入上下文的原文片段块（带硬性引用要求）。"""
    lines = [
        "【知识库预检索结果】以下片段由系统自动从企业知识库检索得到，已通过相关性阈值。",
        "回答硬性要求：",
        "1. 只能依据下列片段作答，禁止用片段之外的常识或记忆补写；",
        "2. 每个关键结论后用「（来源：文件名）」标注出处；",
        "3. 片段不足以回答时，如实说明「知识库未覆盖」，不要猜测；",
        "4. 不要重复调用知识库检索工具（kb-analyst / kb_lookup / kb_search），证据已经给全。",
        "",
    ]
    for i, it in enumerate(items, 1):
        src = str(it.get("source") or "未知来源")
        snippet = str(it.get("content") or it.get("snippet") or "")[:_SNIPPET_CHARS]
        lines.append(f"[{i}] 来源：{src}\n{snippet}\n")
    return "\n".join(lines)


async def prefetch(query: str, tier: str) -> Optional[Dict[str, Any]]:
    """预检索入口。命中返回 {items, sources, block}；未命中/失败返回 None。

    失败静默降级：预检索是增强，不是必需；知识库挂了不能拖垮普通问答。
    """
    if tier not in PREFETCH_TIERS:
        return None
    if not settings.kb_prefetch or not query:
        return None
    try:
        res = await _lookup(query)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[kb_prefetch] 预检索失败（降级原流程）: {type(e).__name__}: {e}")
        return None
    if not isinstance(res, dict) or res.get("error") or not res.get("found"):
        return None
    items = select_items(res.get("items"), settings.kb_prefetch_min_score)
    if not items:
        # 检索返回了结果但全部低于阈值：不注入，避免无关片段污染回答
        logger.info("[kb_prefetch] 命中片段均低于阈值 %.2f，跳过注入", settings.kb_prefetch_min_score)
        return None

    sources = to_sources(items)
    try:
        from src.capabilities import evidence_probe
        evidence_probe.set_evidence({
            "channel": "kb_prefetch",
            "answer_level": "",
            "confidence": None,
            "citations": len(sources),
            "iterations": 0,
            "route": "kb_lookup",
            "elapsed_ms": int(res.get("elapsed_ms") or 0),
            "sources": sources,
        })
    except Exception:  # noqa: BLE001 探针失败不影响回答
        pass
    logger.info("[kb_prefetch] tier=%s 注入 %d 条片段，top_dense=%.3f",
                tier, len(items), items[0].get("dense_score") or 0.0)
    return {"items": items, "sources": sources, "block": format_block(items)}
