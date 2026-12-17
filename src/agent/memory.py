# -*- coding: utf-8 -*-
"""
长期记忆（P-1 记忆底座）：用户级 + 组织级共享。

设计原则（对应中台总体方案 §3）：
- **异步提炼，不阻塞主链路**：记忆是"增强"不是"必需"，提炼塞进请求链路
  会把 1.5s 变 3s+。所以提炼在 send_message 返回后走后台（Celery / 线程）。
- **分层**：fact（稳定事实）/ preference（偏好）/ episode（情节，P-1 暂不做）。
- **注入时"无关请忽略"**：防止过时记忆带偏模型。
- **用户可见可删**：隐私合规底线（尤其企业数据）。

为什么不用全局变量存记忆：多租户 + 多进程，记忆必须落库（Postgres/SQLite），
按 owner_id 隔离，复用现有 SQLAlchemy 层。
"""
from __future__ import annotations

import asyncio
import json
from typing import Any, Dict, List, Optional

from src import context
from src.agent import embedding
from src.db import repo
from src.observe.logging_setup import get_logger

logger = get_logger(__name__)

# 语义检索注入条数：按 query 召回 top-K（替换「全量前 20 条」）。
# 记忆不是「越全越好」，是「对的时候注入对的那几条」。
_SEARCH_TOP_K = 5

# 全量回退上限：向量检索不可用（无 vec / embedding 降级）时的兜底，按 importance 取前 N。
_MAX_INJECT = 20


def _gate_memory_text(content: str, user_id: str = "") -> Optional[str]:
    """记忆写入前的输出闸门（本地确定性规则）：block → None（不存）；mask → 脱敏后的文本。

    记忆来自模型提炼/摘要/反思，可能带出 PII 或命中词表内容；写库、向量化前先过闸门，
    保证「已经进库的历史事实」本身不带可确认的敏感个人信息。
    """
    from src.governance import content as content_gate
    res = content_gate.gate_sync(content, "output", user_id=user_id)
    if res.action == "block":
        return None
    if res.action == "mask":
        return res.text
    return content


async def _encode_both(text: str):
    """编码 dense + sparse，返回 (vec_json, sparse_json)。CPU 密集走 to_thread。"""
    vec = await asyncio.to_thread(embedding.encode_dense, text)
    svec = await asyncio.to_thread(embedding.encode_sparse, text)
    return json.dumps(vec), json.dumps(svec)


async def _extract_entities(content: str) -> List[Dict[str, str]]:
    """LLM 提取专有名词实体。失败返回空列表。"""
    prompt = (
        "从下面这句话里提取【专有名词实体】（项目名、技术名、工具名、人名、公司名）。\n"
        "规则：\n"
        "1. 只提取专有名词（如「掌柜问数」「LangGraph」「BGE-M3」），不提取通用词（如「用户」「项目」）；\n"
        "2. 输出 JSON 数组，每项 {\"name\":\"...\",\"type\":\"project|tech|tool|person|company\"}；\n"
        "3. 没有就输出 []。\n\n"
        f"记忆：{content}"
    )
    try:
        from src.agent.core import build_model
        model = build_model("direct")
        resp = await model.ainvoke([("human", prompt)])
        text = (getattr(resp, "content", "") or "").strip()
        s = text.strip()
        if s.startswith("```"):
            s = s.strip("`")
            if s.lower().startswith("json"):
                s = s[4:]
            s = s.strip()
        i, j = s.find("["), s.rfind("]")
        if i >= 0 and j > i:
            s = s[i:j + 1]
        import json as _json
        data = _json.loads(s)
        return data if isinstance(data, list) else []
    except Exception as e:          # noqa: BLE001
        logger.warning(f"[memory] 实体提取失败: {type(e).__name__}: {e}")
        return []


async def _link_entities_for(owner_id: str, memory_id: str, content: str) -> None:
    """提取实体 + 落库 + 关联记忆 + 写关系图（失败不抛出，实体/图是增强不是必需）。"""
    if not memory_id:
        return
    ents = await _extract_entities(content)
    entity_names = []
    for e in ents:
        if not isinstance(e, dict):
            continue
        name = str(e.get("name", "")).strip()
        if not name:
            continue
        etype = str(e.get("type", "tech")).strip()
        eid = repo.upsert_entity(owner_id, name, etype)
        if eid:
            repo.link_memory_entity(memory_id, eid)
        entity_names.append(name)

    # M5：提取实体关系三元组 + 写 Neo4j 图（≥2 个实体才可能有关系，省 LLM 调用）
    if len(entity_names) >= 2:
        from src.agent import graph_memory as _graph
        rels = await _graph.extract_relations(content)
        for r in rels:
            if not isinstance(r, dict):
                continue
            a = str(r.get("from", "")).strip()
            b = str(r.get("to", "")).strip()
            rel = str(r.get("relation", "related")).strip()
            if a and b and a != b:
                _graph.merge_entity(a, "entity")
                _graph.merge_entity(b, "entity")
                _graph.merge_relation(a, b, rel)


def _model_fast():
    """快模型（用于提炼，避免用主模型烧钱）。失败则退回主模型名。"""
    from src.config import settings
    return settings.llm_model_fast or settings.llm_model


async def extract_memories(user_id: str, session_id: str) -> None:
    """异步提炼：把该会话自上次提炼以来的新消息，抽成用户事实/偏好。

    幂等：memory_extracts 记录 last_message_id，重复调用不会重复提炼。
    提炼失败不抛出（记忆是增强，不是必需），只记日志。
    """
    from src.observe import tracing
    tr = tracing.start_trace("memory.extract", user_id=user_id,
                             input={"session_id": session_id})
    n_extracted = 0
    try:
        last = repo.get_memory_extract(session_id)
        # 拉取该会话中 id > last 的消息
        from src.db.engine import messages
        from src.db import engine as db
        rows = db.fetch_all(
            messages.select()
            .where(messages.c.session_id == session_id)
            .where(messages.c.id > last)
            .order_by(messages.c.id.asc())
            .limit(50)
        )
        if not rows:
            return

        new_last = max(r["id"] for r in rows)
        dialogue = "\n".join(
            f"{r['role']}: {r['content']}" for r in rows if r.get("content")
        )[:6000]

        facts = await _llm_extract(user_id, dialogue)
        for f in facts:
            content = str(f.get("content", "")).strip()
            kind = str(f.get("kind", "")).strip()
            if not content or kind not in ("fact", "preference"):
                continue
            imp = int(f.get("importance", 1) or 1)
            imp = max(1, min(5, imp))
            content = _gate_memory_text(content, user_id)
            if content is None:
                logger.info("[memory] 提炼内容命中内容安全策略，已跳过写入")
                continue
            # 向量化（BGE-M3 dense+sparse，CPU 密集 → to_thread 不阻塞事件循环）
            vec, svec = await _encode_both(content)
            mid = repo.upsert_memory(user_id, "user", kind, content,
                                     source_session=session_id, importance=imp,
                                     vec=vec, sparse_vec=svec)
            # M4：提取实体 + 关联（异步 LLM，失败不致命）
            await _link_entities_for(user_id, mid, content)

        repo.set_memory_extract(session_id, new_last)
        n_extracted = len(facts)
        logger.info(f"[memory] 提炼完成：session={session_id} +{len(facts)} 条")
    except Exception as e:          # noqa: BLE001 记忆增强，失败不致命
        logger.warning(f"[memory] 提炼失败（忽略）: {type(e).__name__}: {e}")
    finally:
        tracing.end_trace(tr, output={"n_extracted": n_extracted})


async def summarize_episode(user_id: str, session_id: str) -> None:
    """会话结束时生成一条 episode（情节）摘要：做了什么 → 决策 → 结果。

    与 extract_memories（提炼 fact/preference）互补：
    - extract 抽「稳定事实/偏好」（跨会话有效）
    - episode 存「本次会话做了什么」（跨会话连续性，recency 检索）

    失败不抛出（记忆是增强，不是必需）。
    """
    from src.observe import tracing
    tr = tracing.start_trace("memory.summarize", user_id=user_id,
                             input={"session_id": session_id})
    summarized = False
    try:
        from src.db.engine import messages
        from src.db import engine as db
        rows = db.fetch_all(
            messages.select()
            .where(messages.c.session_id == session_id)
            .order_by(messages.c.id.asc())
            .limit(50)
        )
        if not rows:
            return
        dialogue = "\n".join(
            f"{r['role']}: {r['content']}" for r in rows if r.get("content")
        )[:6000]

        summary = await _llm_summarize(dialogue)
        if not summary:
            return
        summary = _gate_memory_text(summary, user_id)
        if summary is None:
            logger.info("[memory] episode 摘要命中内容安全策略，已跳过写入")
            return
        vec, svec = await _encode_both(summary)
        mid = repo.upsert_memory(user_id, "user", "episode", summary,
                                 source_session=session_id, importance=2,
                                 vec=vec, sparse_vec=svec)
        await _link_entities_for(user_id, mid, summary)
        summarized = True
        logger.info(f"[memory] episode 总结完成：session={session_id}")
        # M2：episode 累积到阈值就触发 reflection（episode → fact/preference）
        # reflect_episodes 内部有阈值判断 + 幂等 + 兜底，这里直接 await 即可
        await reflect_episodes(user_id)
    except Exception as e:          # noqa: BLE001
        logger.warning(f"[memory] episode 总结失败（忽略）: {type(e).__name__}: {e}")
    finally:
        tracing.end_trace(tr, output={"summarized": summarized})


async def _llm_summarize(dialogue: str) -> str:
    """用快模型生成会话摘要（一句话：做了什么 + 结论）。失败返回空串。"""
    prompt = (
        "用一句话总结这次对话用户做了什么、得出什么结论。\n"
        "规则：\n"
        "1. 只写「做了什么事 + 关键结论/决策」，不写寒暄；\n"
        "2. 30 字以内；\n"
        "3. 直接输出那句话，不要任何前缀。\n\n"
        f"对话：\n{dialogue}"
    )
    try:
        from src.agent.core import build_model
        model = build_model("direct")
        resp = await model.ainvoke([("human", prompt)])
        text = (getattr(resp, "content", "") or "").strip()
        return text[:200]
    except Exception as e:          # noqa: BLE001
        logger.warning(f"[memory] episode LLM 总结失败: {type(e).__name__}: {e}")
        return ""


# 未反思 episode 达到这个数才触发 reflection（避免每条 episode 都反思，浪费 token）
_REFLECT_THRESHOLD = 10


async def reflect_episodes(user_id: str, scope: str = "user") -> None:
    """定期反思（M2）：把累积的 episode 提炼成稳定的 fact/preference。

    触发条件：未反思的 episode 数量 >= _REFLECT_THRESHOLD。
    幂等：反思后标记 reflected_at，重复调用不会重复反思同一批 episode。
    失败不抛出（记忆是增强，不是必需）。
    """
    from src.observe import tracing
    tr = tracing.start_trace("memory.reflect", user_id=user_id, input={"scope": scope})
    n_eps = 0
    n_facts = 0
    cleaned = 0
    try:
        eps = repo.list_unreflected_episodes(user_id, scope, limit=20)
        if len(eps) < _REFLECT_THRESHOLD:
            return
        text = "\n".join(f"- {e['content']}" for e in eps if e.get("content"))
        facts = await _llm_reflect(text)
        for f in facts:
            content = str(f.get("content", "")).strip()
            kind = str(f.get("kind", "")).strip()
            if not content or kind not in ("fact", "preference"):
                continue
            imp = int(f.get("importance", 1) or 1)
            imp = max(1, min(5, imp))
            content = _gate_memory_text(content, user_id)
            if content is None:
                continue
            vec, svec = await _encode_both(content)
            mid = repo.upsert_memory(user_id, scope, kind, content, importance=imp,
                                     vec=vec, sparse_vec=svec)
            await _link_entities_for(user_id, mid, content)
        repo.mark_episodes_reflected(user_id, [e["id"] for e in eps])
        n_eps = len(eps)
        n_facts = len(facts)
        # M7/B6：顺带清理「已反思 + 过期」的 episode（防情节记忆无限膨胀）
        cleaned = cleanup_stale_episodes(user_id, scope)
        logger.info(f"[memory] reflection 完成：user={user_id} "
                    f"{len(eps)} 条 episode → {len(facts)} 条事实/偏好，"
                    f"清理 {cleaned} 条过期 episode")
    except Exception as e:          # noqa: BLE001
        logger.warning(f"[memory] reflection 失败（忽略）: {type(e).__name__}: {e}")
    finally:
        tracing.end_trace(tr, output={"n_episodes": n_eps, "n_facts": n_facts,
                                      "cleaned": cleaned})


# 已反思 episode 的保留天数：超过这个天数的「已反思」episode 可安全清理
_STALE_EPISODE_DAYS = 30


def cleanup_stale_episodes(owner_id: str, scope: str = "user",
                           max_age_days: int = _STALE_EPISODE_DAYS) -> int:
    """清理「已反思 + 过期」的 episode（M7/B6），防情节记忆无限膨胀。

    只清「已反思」的 —— reflection 已把稳定信息沉淀到 fact/preference，episode 本身
    可安全删除；未反思的 episode 保留（它是 reflection 的原料）。
    返回清理条数。失败不抛出（清理是增强，不是必需）。
    """
    try:
        stale = repo.list_stale_episodes(owner_id, scope, max_age_days)
        for r in stale:
            repo.delete_memory(owner_id, r["id"])
        if stale:
            logger.info(f"[memory] 清理 {len(stale)} 条过期 episode（>={max_age_days} 天）")
        return len(stale)
    except Exception as e:          # noqa: BLE001
        logger.warning(f"[memory] episode 清理失败（忽略）: {type(e).__name__}: {e}")
        return 0


async def _llm_reflect(episodes_text: str) -> List[Dict[str, Any]]:
    """从 episode 摘要反思出稳定的 fact/preference。失败返回空列表。"""
    import json as _json
    prompt = (
        "下面是关于用户的一批「会话摘要」。从中提炼出【稳定、跨会话有效】的事实和偏好。\n"
        "规则：\n"
        "1. 只提取长期有效的信息（身份、技术栈、稳定的偏好、反复出现的主题）；\n"
        "2. 忽略一次性的、临时的事项（某次的具体操作、某次的临时问题）；\n"
        "3. 输出 JSON 数组，每项 {\"content\":\"...\",\"kind\":\"fact|preference\","
        "\"importance\":1~5}；\n"
        "4. 没有可提取的就输出 []。\n\n"
        f"会话摘要：\n{episodes_text}"
    )
    try:
        from src.agent.core import build_model
        model = build_model("direct")
        resp = await model.ainvoke([("human", prompt)])
        text = (getattr(resp, "content", "") or "").strip()
        s = text.strip()
        if s.startswith("```"):
            s = s.strip("`")
            if s.lower().startswith("json"):
                s = s[4:]
            s = s.strip()
        i, j = s.find("["), s.rfind("]")
        if i >= 0 and j > i:
            s = s[i:j + 1]
        data = _json.loads(s)
        return data if isinstance(data, list) else []
    except Exception as e:          # noqa: BLE001
        logger.warning(f"[memory] reflection LLM 失败: {type(e).__name__}: {e}")
        return []


async def _llm_extract(user_id: str, dialogue: str) -> List[Dict[str, Any]]:
    """用快模型提炼事实/偏好。返回 [{"content","kind","importance"}, ...]。"""
    import json
    prompt = (
        "从下面这段对话中提取关于用户的【稳定、跨会话有效】的事实和偏好。\n"
        "规则：\n"
        "1. 只提取长期有效的信息（如身份、职业、技术栈、做事风格、明确的偏好）；\n"
        "2. 不要提取临时/会话性的内容（如\"帮我查一下\"\"这次的结果\"）；\n"
        "3. 输出 JSON 数组，每项 {\"content\":\"...\",\"kind\":\"fact|preference\","
        "\"importance\":1~5}；\n"
        "4. 没有可提取的就输出 []。\n\n"
        f"对话：\n{dialogue}"
    )
    try:
        from src.agent.core import build_model
        model = build_model("direct")
        resp = await model.ainvoke([("human", prompt)])
        text = getattr(resp, "content", "") or ""
        # 容错：剥掉可能的 ```json 围栏
        s = text.strip()
        if s.startswith("```"):
            s = s.strip("`")
            if s.lower().startswith("json"):
                s = s[4:]
            s = s.strip()
        i, j = s.find("["), s.rfind("]")
        if i >= 0 and j > i:
            s = s[i:j + 1]
        data = json.loads(s)
        return data if isinstance(data, list) else []
    except Exception as e:          # noqa: BLE001
        logger.warning(f"[memory] LLM 提炼失败: {type(e).__name__}: {e}")
        return []


def format_memories(mems: List[Dict[str, Any]]) -> str:
    """把记忆列表格式化成注入提示词的文本块。空列表返回空串。"""
    if not mems:
        return ""
    lines = ["## 关于用户的已知信息（若与当前请求无关请忽略）"]
    _tag = {"fact": "事实", "preference": "偏好", "episode": "经历"}
    from src.governance import content as content_gate
    user_id = context.get_user_id() or ""
    for m in mems:
        tag = _tag.get(m.get("kind"), "事实")
        text = str(m.get("content", "") or "")
        # D8-9 补口：历史记忆可能写于闸门上线之前 —— 注入提示词前再判一次
        res = content_gate.gate_sync(text, "output", user_id=user_id,
                                     session_id=str(m.get("id") or ""))
        if res.action == "block":
            continue
        lines.append(f"- [{tag}] {res.text if res.action == 'mask' else text}")
    return "\n".join(lines) + "\n"


async def inject_memories(owner_id: str, org_id: str = "",
                          query: str = "", dept_id: str = "") -> str:
    """装配记忆文本块：按 query 语义检索 top-K（替换「全量前 20 条」）。

    🔴 语义检索依赖 BGE-M3（生产）。本地 mock 向量无语义，检索无意义 → 回退全量，
    保持原行为（本地开发不受影响，生产才走语义检索）。
    记忆是「增强」不是「必需」：任何一步失败都回退全量 / 静默跳过，不阻塞主链路。

    观测（阶段 1）：开 memory.inject trace + memory.search 子 span，
    Langfuse 里能看到「这次检索命中了哪些记忆、注入了多少」，让记忆链路可观测。
    """
    from src.observe import tracing

    def _full_inject(oid: str, scope: str) -> str:
        try:
            mems = repo.list_memories(oid, scope,
                                      kinds=("fact", "preference"),
                                      limit=_MAX_INJECT)
            return format_memories(mems)
        except Exception as e:      # noqa: BLE001
            logger.warning(f"[memory] 记忆读取失败: {type(e).__name__}: {e}")
            return ""

    backend = embedding.backend()
    tr = tracing.start_trace("memory.inject", user_id=owner_id,
                             input={"query": query})
    block = ""
    n_hits = 0
    try:
        parts = []
        if backend == "bge-m3" and query:
            try:
                qvec = await asyncio.to_thread(embedding.encode_dense, query)
                qsparse = await asyncio.to_thread(embedding.encode_sparse, query)
                # 双路召回（dense 语义 + sparse 关键词）+ 实体命中 + importance/recency 排序
                user_mems = repo.search_memories(
                    owner_id, "user", qvec, query_sparse=qsparse,
                    query=query, kinds=("fact", "preference", "episode"),
                    limit=_SEARCH_TOP_K)
                n_hits = len(user_mems)
                # 双路检索无结果（向量化未完成）→ 回退全量
                parts.append(format_memories(user_mems) if user_mems
                             else _full_inject(owner_id, "user"))
                # org 级记忆也走语义检索（复用 qvec/qsparse，不再全量注入）
                # P2：带 dept_id 做部门隔离（全组织可见 dept 为空 / 部门记忆只本部门可见）
                if org_id:
                    org_mems = repo.search_memories(
                        org_id, "org", qvec, query_sparse=qsparse,
                        query=query, kinds=("fact", "preference"),
                        limit=_SEARCH_TOP_K, dept_id=dept_id)
                    parts.append(format_memories(org_mems) if org_mems
                                 else _full_inject(org_id, "org"))
            except Exception as e:  # noqa: BLE001 检索失败回退全量
                logger.warning(f"[memory] 检索失败（回退全量）: {type(e).__name__}: {e}")
                parts.append(_full_inject(owner_id, "user"))
                if org_id:
                    parts.append(_full_inject(org_id, "org"))
        else:
            parts.append(_full_inject(owner_id, "user"))
            if org_id:
                parts.append(_full_inject(org_id, "org"))

        block = "\n".join(p for p in parts if p)
    finally:
        mode = "semantic" if backend == "bge-m3" else "full"
        tr.span("memory.search", input=query,
                metadata={"backend": backend}).end(
            output={"n_hits": n_hits, "mode": mode})
        tracing.end_trace(tr, output={"n_chars": len(block), "backend": backend})
        from src.observe import metrics as _m
        _m.record_memory_inject(mode)
    return block
