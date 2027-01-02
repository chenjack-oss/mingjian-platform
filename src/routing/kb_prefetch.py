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

import asyncio
import json
import re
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


# ---------------------------------------------------------------------------
# 查询清洗：真实问句常带包装前缀/指令后缀（"每日回归：…简答。"），
# 直接拿去向量检索会把 dense_score 拉到阈值以下 → 预检索落空 →
# 主模型改派 kb-analyst 子智能体（实测整个请求 31s）。清洗后再检一次兜底。
# ---------------------------------------------------------------------------
_LEAD_LABEL_RE = re.compile(r"^(?:每日回归|回归测试|测试用例|测试|问题|query)\s*[:：]\s*", re.I)
_LEAD_PREFIXES = ("请", "帮我", "麻烦", "问一下", "查一下", "查询", "告诉我",
                  "知识库里", "知识库中", "在知识库里", "在知识库中", "根据知识库", "从知识库中")
_TAIL_INSTR_RE = re.compile(
    r"[，,。.！!？?\s]*(?:简答|简要回答|简短回答|简单回答|用一句话(?:回答|概括|说明)|"
    r"一句话(?:回答|概括|说明)|只(?:回答|输出|说)[^，,。.!！?？]{0,12})[。.!！?？\s]*$")


def clean_query(query: str) -> str:
    """去掉问句包装（"每日回归：" 前缀、"简答。" 指令后缀、"知识库里" 引导词）。"""
    s = (query or "").strip()
    if not s:
        return ""
    s = _LEAD_LABEL_RE.sub("", s).strip()
    changed = True
    while changed and s:
        changed = False
        for p in _LEAD_PREFIXES:
            if s.startswith(p):
                s = s[len(p):].lstrip("，, ：:")
                changed = True
                break
    s = _TAIL_INSTR_RE.sub("", s).strip(" ，,。.")
    return s or (query or "").strip()


def _norm_for_cmp(q: str) -> str:
    return re.sub(r"[\s，,。.！!？?：:]+", "", (q or "").strip().lower())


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
    """通过 MCP 调 kb_lookup（只读工具，不经过网关；失败返回空 dict）。

    用 raw_call 直连而不是 langchain_tools：后者每次都会 list_tools + 重建
    StructuredTool（实测给每次预检索多加 100~400ms）；只需一次 JSON-RPC 调用。
    配置里没有 rag server 时退回 langchain_tools（兼容单 server 部署与测试）。
    """
    from src.capabilities import rag_identity
    from src.mcp_client import client as _mc

    # F2②：预检索也必须带用户身份（否则 kb_lookup 拉到全员可见的片段，
    # 等于绕过文档级权限——预检索的片段会直接贴进提示词）。
    _args = {"query": query, "top_k": top_k}
    _args.update(rag_identity.tool_args())
    try:
        names = _mc.server_names()
        if "rag" in names:
            res, _ms = await _mc.raw_call("kb_lookup", _args, server="rag")
            return _as_dict(res)
    except Exception as e:  # noqa: BLE001 退回旧路径
        logger.warning(f"[kb_prefetch] raw_call 失败，退回 langchain_tools: {type(e).__name__}: {e}")
    tools = await _mc.langchain_tools(prefix="kb_") or []
    tool = next((t for t in tools if getattr(t, "name", "") == "kb_lookup"), None)
    if tool is None:
        return {}
    _schema = getattr(tool, "args_schema", None)
    _fields = set((getattr(_schema, "model_fields", {}) or {}).keys()) if _schema is not None else set()
    _call_args = {"query": query, "top_k": top_k}
    _call_args.update(rag_identity.tool_args(_fields))
    res = await tool.ainvoke(_call_args)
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


def format_block(items: List[Dict[str, Any]], note: str = "") -> str:
    """拼成注入上下文的原文片段块（带硬性引用要求）。

    note 用于多轮追问命中时的补充说明（例如「已合并上一轮问题一起检索」）。
    """
    lines = [
        "【知识库预检索结果】以下片段由系统自动从企业知识库检索得到，已通过相关性阈值。",
        "回答硬性要求：",
        "1. 只能依据下列片段作答，禁止用片段之外的常识或记忆补写；",
        "2. 每个关键结论后用「（来源：文件名）」标注出处；",
        "3. 片段不足以回答时，如实说明「知识库未覆盖」，不要猜测；",
        "4. 不要重复调用知识库检索工具（kb-analyst / kb_lookup / kb_search），证据已经给全。",
    ]
    if note:
        lines.append(note)
    lines.append("")
    for i, it in enumerate(items, 1):
        src = str(it.get("source") or "未知来源")
        snippet = str(it.get("content") or it.get("snippet") or "")[:_SNIPPET_CHARS]
        lines.append(f"[{i}] 来源：{src}\n{snippet}\n")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 多轮追问识别 + 证据继承
# ---------------------------------------------------------------------------
# 追问信号：短句 + 回指/序号/承接词。必须同时满足「短」和「有回指词」，
# 否则像「那家公司的财报」这种独立新问题会被误判。
_FOLLOWUP_CUES = ("那", "这", "它", "其", "上述", "上面", "前面", "刚才",
                  "第", "呢", "继续", "还有", "同样", "前者", "后者",
                  "展开", "详细说", "再说", "然后")
_FOLLOWUP_MAX_CHARS = 24


def is_followup(query: str) -> bool:
    """判断本轮提问是否是短追问（如「那第二条呢」「它有什么要求」）。"""
    q = (query or "").strip()
    if not q or len(q) > _FOLLOWUP_MAX_CHARS:
        return False
    return any(cue in q for cue in _FOLLOWUP_CUES)


def _inherited_sources(prev_sources: Any) -> List[Dict[str, Any]]:
    """把上一轮的 sources 规范成可展示、可注入的继承证据（最多 5 条）。"""
    out: List[Dict[str, Any]] = []
    for s in prev_sources or []:
        if not isinstance(s, dict):
            continue
        snippet = str(s.get("snippet") or s.get("content") or "")
        if not snippet:
            continue
        item = {
            "source": str(s.get("source") or ""),
            "title": str(s.get("title") or ""),
            "snippet": snippet[:300],
            "score": s.get("score"),
            "dense_score": s.get("dense_score"),
            "inherited": True,
        }
        out.append(item)
        if len(out) >= _MAX_ITEMS:
            break
    return out


def _format_inherited_block(sources: List[Dict[str, Any]], prev_question: str) -> str:
    """上一轮证据沿用时的注入块：明确告知证据来自上一轮，避免模型当作新检索。"""
    lines = [
        "【上一轮知识库证据（本轮追问沿用）】",
        "说明：本轮追问未重新命中知识库，以下为上一轮问题已命中的证据片段。",
        "回答硬性要求：",
        "1. 只能依据下列片段与上一轮回答作答，禁止用片段之外的常识或记忆补写；",
        "2. 每个关键结论后用「（来源：文件名）」标注出处；",
        "3. 片段不足以回答时，如实说明「知识库未覆盖」，不要猜测；",
        "4. 不要重复调用知识库检索工具（kb-analyst / kb_lookup / kb_search）。",
    ]
    if prev_question:
        lines.append(f"上一轮问题：{prev_question[:100]}")
    lines.append("")
    for i, s in enumerate(sources, 1):
        src = str(s.get("source") or s.get("title") or "未知来源")
        lines.append(f"[{i}] 来源：{src}\n{s.get('snippet', '')}\n")
    return "\n".join(lines)


async def _lookup_items(query: str) -> Optional[Dict[str, Any]]:
    """调一次 kb_lookup 并过滤阈值；失败/未命中/超时返回 None（不抛异常）。"""
    try:
        # 必须有短超时：MCP 卡死时的默认超时是 120s，会把整轮问答拖住两分钟
        res = await asyncio.wait_for(_lookup(query),
                                     timeout=max(0.5, float(settings.kb_prefetch_timeout)))
    except asyncio.TimeoutError:
        logger.warning("[kb_prefetch] 预检索超时（>%.1fs），跳过注入",
                       settings.kb_prefetch_timeout)
        return None
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[kb_prefetch] 预检索失败（降级原流程）: {type(e).__name__}: {e}")
        return None
    if not isinstance(res, dict) or res.get("error") or not res.get("found"):
        return None
    items = select_items(res.get("items"), settings.kb_prefetch_min_score)
    if not items:
        return None
    return {"items": items, "elapsed_ms": int(res.get("elapsed_ms") or 0)}


async def prefetch(query: str, tier: str,
                   previous: Optional[Dict[str, Any]] = None
                   ) -> Optional[Dict[str, Any]]:
    """预检索入口。命中返回 {items, sources, block}；未命中/失败返回 None。

    多轮追问（previous 带上一轮 question/sources）：
      1. 原问题短且含回指词时，先把「上一轮问题 + 本轮追问」合并再检索一次
         （短追问单独检索 dense 分数通常低于阈值）；
      2. 合并检索仍未命中、且上一轮有 sources → 沿用上一轮证据注入（inherited），
         避免追问轮 0 来源、模型只能对着被截断的历史硬答。

    失败静默降级：预检索是增强，不是必需；知识库挂了不能拖垮普通问答。
    """
    if tier not in PREFETCH_TIERS:
        return None
    if not settings.kb_prefetch or not query:
        return None
    prev = previous if isinstance(previous, dict) else {}
    prev_question = str(prev.get("question") or "").strip()
    prev_sources = prev.get("sources") or []
    followup = is_followup(query)

    # ① 追问优先合并上一轮问题检索（只有存在上一轮提问时才合并）
    hit: Optional[Dict[str, Any]] = None
    mode = "direct"
    if followup and prev_question:
        merged = f"{prev_question[:100]} {query}".strip()
        hit = await _lookup_items(merged)
        if hit:
            mode = "followup"
    # ② 未命中（或非追问）时用原问题检索
    if hit is None:
        hit = await _lookup_items(query)
    # ②b 仍未命中：去掉包装前缀/指令后缀再试一次（如「每日回归：…简答。」）
    if hit is None:
        cleaned = clean_query(query)
        if cleaned and _norm_for_cmp(cleaned) != _norm_for_cmp(query):
            hit = await _lookup_items(cleaned)
            if hit is not None:
                mode = "cleaned"

    if hit is not None:
        items = hit["items"]
        sources = to_sources(items)
        note = ""
        if mode == "followup":
            note = f"（本轮为追问：已合并上一轮问题「{prev_question[:60]}」一起检索，命中 {len(items)} 条片段。）"
        try:
            from src.capabilities import evidence_probe
            evidence_probe.set_evidence({
                "channel": "kb_prefetch",
                "prefetched": True,
                "answer_level": "",
                "confidence": None,
                "citations": len(sources),
                "iterations": 0,
                "route": "kb_lookup",
                "elapsed_ms": hit["elapsed_ms"],
                "sources": sources,
                **({"followup": True} if mode == "followup" else {}),
            })
        except Exception:  # noqa: BLE001 探针失败不影响回答
            pass
        logger.info("[kb_prefetch] tier=%s mode=%s 注入 %d 条片段，top_dense=%.3f",
                    tier, mode, len(items), items[0].get("dense_score") or 0.0)
        return {"items": items, "sources": sources,
                "block": format_block(items, note=note),
                **({"followup": True} if mode == "followup" else {})}

    # ③ 追问 + 上一轮有证据 → 沿用上一轮证据
    if followup and prev_sources:
        inherited = _inherited_sources(prev_sources)
        if inherited:
            try:
                from src.capabilities import evidence_probe
                evidence_probe.set_evidence({
                    "channel": "kb_inherited",
                    "prefetched": True,
                    "answer_level": "",
                    "confidence": None,
                    "citations": len(inherited),
                    "iterations": 0,
                    "route": "prev_turn",
                    "elapsed_ms": 0,
                    "inherited": True,
                    "sources": inherited,
                })
            except Exception:  # noqa: BLE001 探针失败不影响回答
                pass
            logger.info("[kb_prefetch] tier=%s 追问未命中，沿用上一轮 %d 条证据",
                        tier, len(inherited))
            return {"items": [], "sources": inherited, "inherited": True,
                    "block": _format_inherited_block(inherited, prev_question)}

    # 检索返回了结果但全部低于阈值：不注入，避免无关片段污染回答
    logger.info("[kb_prefetch] 命中片段均低于阈值 %.2f，跳过注入", settings.kb_prefetch_min_score)
    return None
