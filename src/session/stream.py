"""
流式发送（P5：打字机效果）

为什么单独开一个文件而不是把 send_message 改造成双模式：
    send_message 里"落库 + 记帐 + 缓存写"的顺序是调过的（先落用户消息、
    命中缓存也要落库、缓存只写零工具），把它改成"流式/非流式"两个分支
    会让那套顺序出现两份，改一处漏一处是迟早的事。
    这里只做**流式这一件事**：复用同一批 repo / cache / tracing 调用，
    差别只在"边跑边 yield"。

事件类型（前端据此渲染）：
    start  {tier, decision, model}           —— 先告诉前端档位，好显示状态文案
    token  {text}                            —— 模型增量文本，打字机的原料
    tool   {name, args}                      —— 正在调哪个工具（rag 档会看到 kb_search）
    done   {content, meta, tools_used, ...}  —— 收尾，含落库后的 message_id
    error  {error}

🔴 两个必须注意的点：
    1. token 是**增量**不是全量。前端直接 append 即可，不要每次用新文本替换 ——
       替换会让已经渲染出的内容闪一下，而且长答案下性能很差。
    2. 缓存命中时也要走流式，否则前端会卡在"等待首字"。这里把命中内容切成
       若干块推过去，视觉上一样是打字机。
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, AsyncIterator, Dict, List, Optional

from src import context
from src.agent import core
from src.cache import cache_get, cache_key, cache_set
from src.cache.redis_client import history_digest, needs_context
from src.capabilities import search
from src.config import settings
from src.db import repo
from src.identity.namespace import make_thread_id
from src.observe import tracing
from src.routing import executor
from src.routing.tiers import AUTO, resolve_tier

from .service import CACHEABLE_TIERS, _model_label

# 缓存命中时把文本切成多大的块往外推
_CHUNK = 24


def _cacheable(tier: str) -> bool:
    return settings.cache_enabled and settings.redis_on and tier in CACHEABLE_TIERS


async def _agent_events_with_progress(query: str, history: List[Dict[str, str]],
                                     tier: str, thread_id: str,
                                     t0: float, timeout_sec: float
                                     ) -> AsyncIterator[Dict[str, Any]]:
    """转发 core.run_agent 事件，并在长时间无事件时定期产出 progress（心跳式耗时）。

    为什么用队列 + wait_for：工具/子智能体执行期间 core 不会产出任何事件，
    前端只能看到一行“思考中”干等几十秒。这里每 1.5s 补一个 progress 事件，
    前端把已耗时显示出来；同时检查总时限，避免卡死后无限等待。
    """
    q: asyncio.Queue = asyncio.Queue()

    async def _producer() -> None:
        try:
            async for ev in core.run_agent(query, history, tier, thread_id):
                await q.put(("ev", ev))
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            await q.put(("exc", e))
        finally:
            await q.put(("eof", None))

    task = asyncio.create_task(_producer())
    try:
        while True:
            if time.time() - t0 > timeout_sec:
                yield {"type": "error",
                       "error": f"本轮回答超过 {timeout_sec:.0f} 秒未完成，已停止。"
                                f"请简化问题后重试，或改用「深度调研」异步执行。"}
                break
            try:
                kind, item = await asyncio.wait_for(q.get(), timeout=1.5)
            except asyncio.TimeoutError:
                yield {"type": "progress", "elapsed": round(time.time() - t0, 1)}
                continue
            if kind == "eof":
                break
            if kind == "exc":
                raise item
            yield item
    finally:
        if not task.done():
            task.cancel()
            try:
                await task
            except BaseException:  # noqa: BLE001
                pass


async def send_message_stream(user: Dict[str, Any], session_id: str, query: str,
                              requested_tier: Optional[str] = None,
                              effort: str = "", model: str = "",
                              reuse_user_message: bool = False,
                              user_message_id: Optional[int] = None
                              ) -> AsyncIterator[Dict[str, Any]]:
    user_id = user["id"]
    sess = repo.get_session(user_id, session_id)
    thread_id = make_thread_id(user_id, session_id)

    # D5-6 预算判定摘要（请求入口绑定；warn/over 非空 → meta.budget）
    from src.governance import budget as _budget_mod
    from src.governance import content as content_gate
    _bdec = _budget_mod.current_decision()

    decision = resolve_tier(requested_tier, sess.get("preferred_tier", AUTO), query=query)
    tier = decision.tier
    _model = _model_label(tier, model, query)

    # 重新生成 / 编辑重问：user 消息已存在，不能再落一条重复提问
    if reuse_user_message:
        user_msg_id = int(user_message_id or 0)
    else:
        user_msg_id = repo.add_message(session_id, user_id, "user", query, tier=tier)
    search_before = search.usage(user_id)
    history = repo.recent_turns(user_id, session_id,
                                settings.context_turns, settings.context_msg_chars)
    # 去掉末尾本轮 user 提问：run_agent 末尾会再追加一次（含预检索/引导语），
    # 不去掉模型会看到同一个问题两遍（详见 core.dedup_history）。
    if history and history[-1].get("role") == "user":
        history = history[:-1]

    yield {"type": "start", "tier": tier, "decision": decision.to_dict(),
           "model": _model, "thread_id": thread_id,
           "user_message_id": user_msg_id}

    tr = tracing.start_trace(
        "mingjian.chat", user_id=user_id, session_id=session_id, input=query,
        metadata={"tier": tier, "decision_source": decision.source,
                  "model": _model, "async": False, "stream": True},
    )

    # 重新生成/编辑重问绕过缓存读（要拿新答案，不能直接回放旧缓存）
    ck = ""
    if _cacheable(tier) and not reuse_user_message:
        digest = "" if not needs_context(query) else history_digest(history)
        try:
            from src.prompts import store as _prompts
            _psig = _prompts.prompt_signature(tier, user_id)
        except Exception:      # noqa: BLE001 版本签名失败回退旧缓存键格式
            _psig = ""
        ck = cache_key(tier, _model, query, digest, user_id=user_id, prompt_sig=_psig)
        # D5-6 预算降级：不读不写语义缓存（降级答案不污染正常缓存键空间）
        if _bdec and _bdec.get("effect") == "downgrade":
            ck = ""
        hit = cache_get(ck) if ck else None
        if isinstance(hit, dict) and hit.get("content"):
            # D8-9 输出闸门：缓存命中同样按当前策略重判（策略可能比写入时更严）
            raw = hit["content"]
            gate_out = await content_gate.gate_output(raw, user_id=user_id,
                                                      session_id=session_id)
            if gate_out.action == "block":
                content = content_gate.BLOCKED_OUTPUT_TEXT
            elif gate_out.action == "mask":
                content = gate_out.text
            else:
                content = raw
            for i in range(0, len(content), _CHUNK):
                yield {"type": "token", "text": content[i:i + _CHUNK]}
            meta = dict(hit.get("meta", {}))
            meta.update({"cached": True, "elapsed_sec": 0.0,
                         "decision": decision.to_dict()})
            if _bdec:
                meta["budget"] = _bdec
            _safety = content_gate.meta_for(gate_out)
            if _safety:
                meta["safety"] = _safety
            msg_id = repo.add_message(session_id, user_id, "assistant", content,
                                      tier=tier, meta=meta)
            repo.add_usage(user_id, "message", 1, session_id=session_id)
            repo.add_usage(user_id, "cache_hit", 1, session_id=session_id)
            repo.touch_session(session_id)
            tr.span("cache.hit", metadata={"key": ck}).end(output="命中")
            tracing.end_trace(tr, output=content,
                              metadata={"cached": True, "tier": tier, "elapsed_sec": 0.0})
            yield {"type": "done", "content": content, "cached": True,
                   "message_id": msg_id, "user_message_id": user_msg_id,
                   "tier": tier,
                   "tools_used": hit.get("tools_used", []),
                   "artifacts": hit.get("artifacts", []), "meta": meta,
                   "elapsed_sec": 0.0}
            return

    t0 = time.time()
    ctx = context.bind(user_id=user_id, session_id=session_id, thread_id=thread_id,
                       effort=effort, model=model)
    sp = tr.span("agent.execute", input=query,
                 metadata={"tier": tier, "stream": True})

    content = ""
    usage: Dict[str, int] = {}
    tools_used: List[str] = []
    artifacts: List[Dict[str, Any]] = []
    stats: Dict[str, Any] = {}
    error = ""
    try:
        from src.capabilities import artifact_probe, evidence_probe
        evidence_probe.begin()
        artifact_probe.begin()
    except Exception:  # noqa: BLE001
        pass

    # D8-9 输出闸门模式：
    #   - buffered：需要拦截（输出词表 / PII=block / 外部审核）→ 先攒完整段再审再发
    #     （已流出的 token 收不回来，安全优先于打字机；此时 token 事件会整段到达）
    #   - masker：只需 PII 脱敏 → 边流边脱敏，尾部 HOLD 字符缓冲防跨 chunk 泄漏
    #   - 其余（策略 off 且无词表/审核）：原样透传
    _buffered = content_gate.stream_requires_buffering()
    _masker = (None if _buffered else
               (content_gate.StreamMasker() if content_gate.output_pii_masks() else None))
    _raw_content = ""
    gate_out = None

    try:
        # 未接入档（如知识库没挂上）在这里就返回，不会去调模型编造
        if tier not in executor.AGENT_TIERS and not (
                tier == executor.RAG and await executor.kb_wired()):
            degradation = f"{tier}_not_wired"
            content = executor.NOT_WIRED.get(tier, f"档位 {tier} 尚未接入。")
            yield {"type": "token", "text": content}
            meta = {"ok": False, "degradation": degradation,
                    "decision": decision.to_dict(), "elapsed_sec": 0.0,
                    "tools_used": [], "artifacts": [], "search_used": 0}
            _safety = content_gate.meta_for(None)
            if _safety:
                meta["safety"] = _safety
            msg_id = repo.add_message(session_id, user_id, "assistant", content,
                                      tier=tier, meta=meta)
            repo.touch_session(session_id)
            yield {"type": "done", "content": content, "message_id": msg_id,
                   "user_message_id": user_msg_id,
                   "tier": tier, "tools_used": [], "artifacts": [], "meta": meta,
                   "elapsed_sec": 0.0}
            return

        agen = _agent_events_with_progress(
            query, history, tier, thread_id, t0, settings.chat_timeout)
        try:
            async for ev in agen:
                t = ev.get("type")
                if t == "token":
                    txt = ev.get("text", "")
                    _raw_content += txt
                    if _buffered:
                        continue                 # 整段缓冲：先审后发
                    if _masker is not None:
                        out = _masker.feed(txt)
                        if out:
                            content += out
                            yield {"type": "token", "text": out}
                    else:
                        content += txt
                        yield ev
                elif t == "tool":
                    name = ev.get("name", "")
                    if name:
                        tools_used.append(name)
                    yield {"type": "tool", "name": name, "args": ev.get("args", {})}
                elif t == "progress":
                    yield ev
                elif t == "error":
                    error = ev.get("error", "")
                    yield {"type": "error", "error": error}
                elif t == "done":
                    # 执行核只保留最后一条 AI 消息，这里以它为准
                    _raw_content = ev.get("content", "") or _raw_content
                    usage = ev.get("usage") or {}
                    stats = ev.get("stats") or {}
        except (asyncio.CancelledError, GeneratorExit):
            # 客户端断开/用户点了停止：先显式关闭内层流（取消生产任务，别让后台继续调模型/烧 token），
            # 再把已有内容（或中断说明）落库，刷新后不丢提问。
            try:
                await agen.aclose()
            except BaseException:  # noqa: BLE001
                pass
            try:
                artifacts = executor._collect_artifacts()
            except Exception:  # noqa: BLE001
                artifacts = []
            if not content:
                content = "（本轮回答被中断：连接断开或已取消，请重新发送重试）"
            _meta = {
                "decision": decision.to_dict(), "model": _model,
                "elapsed_sec": round(time.time() - t0, 3),
                "tools_used": tools_used, "artifacts": artifacts,
                "search_used": search.usage(user_id) - search_before,
                "ok": False, "degradation": "client_aborted",
            }
            try:
                repo.add_message(session_id, user_id, "assistant", content,
                                 tier=tier, meta=_meta)
                repo.touch_session(session_id)
            except Exception:  # noqa: BLE001 落库失败不能掩盖中断本身
                pass
            raise
        # 🔴 必须在 ctx.reset() 之前收集：_collect_artifacts 靠 ContextVar 里的
        #    user_id/session_id 定位目录，reset 之后会落到 anonymous/default 目录 → 恒为空。
        #    流式通道之前就因为这个顺序 bug 永远返回 artifacts=[]。
        artifacts = executor._collect_artifacts()
    finally:
        ctx.reset()

    # D8-9 输出闸门收尾
    if _buffered:
        # 整段缓冲模式：有内容才判定（出错且无内容留给下面的兜底文案）
        if _raw_content:
            gate_out = await content_gate.gate_output(_raw_content, user_id=user_id,
                                                      session_id=session_id)
            if gate_out.action == "block":
                content = content_gate.BLOCKED_OUTPUT_TEXT
            elif gate_out.action == "mask":
                content = gate_out.text
            else:
                content = _raw_content
            for i in range(0, len(content), _CHUNK):
                yield {"type": "token", "text": content[i:i + _CHUNK]}
    elif _masker is not None:
        tail = _masker.flush()
        if tail:
            content += tail
            yield {"type": "token", "text": tail}
        gate_out = _masker.result()
        content_gate.observe("output", gate_out, user_id=user_id, session_id=session_id)
        # done.content 与累计 token 正常情况下一致；若不一致以整段脱敏结果为准
        canonical = content_gate.mask_pii(_raw_content)[0]
        if canonical != content:
            content = canonical
    elif _raw_content:
        content = _raw_content

    # 出错且没有任何文本时给一句明确的用户可读说明（而不是空气泡）
    if error and not content:
        content = "（本轮回答未完成，请重试或简化问题）"

    elapsed = round(time.time() - t0, 3)
    search_used = search.usage(user_id) - search_before

    meta: Dict[str, Any] = {
        "decision": decision.to_dict(),
        "model": _model,
        "elapsed_sec": elapsed,
        "tools_used": tools_used,
        "artifacts": artifacts,
        "search_used": search_used,
        "ok": not error,
    }
    if error:
        meta["degradation"] = "agent_error"
        meta["error"] = error
    if _bdec:
        meta["budget"] = _bdec
    if usage:
        meta["usage"] = usage
    _safety = content_gate.meta_for(gate_out)
    if _safety:
        meta["safety"] = _safety

    # 🔴 补三道质量闸门（与 executor 对齐）。
    # 之前流式通道缺失：rag 档走 SSE 时拿不到证据探针 / 引用校验信号，
    # 同一套平台两条通道能力不一致。现在复用 executor.apply_quality_gates。
    if tier == executor.RAG and not executor.kb_retrieved(tools_used):
        meta["degradation"] = "rag_no_retrieval"
        meta["warn"] = "本轮未发生知识库派发，答案为模型自有知识，未经验证"
    try:
        from src.routing import executor as _exec
        _exec.apply_quality_gates(tier, tools_used, content, meta)
    except Exception as e:  # 闸门不可用不影响主流程
        meta["quality_gates_error"] = f"{type(e).__name__}: {e}"
    try:
        executor.attach_run_summary(meta, elapsed, tools_used, content, stats)
    except Exception:  # noqa: BLE001 摘要失败不影响主流程
        meta.pop("timing", None)

    sp.end(output={"tools_used": tools_used, "ok": not error, "chars": len(content)},
           metadata={"elapsed_sec": elapsed, "tools_used": tools_used,
                     "search_used": search_used, "ok": not error})

    if (ck and not error and (gate_out is None or gate_out.action != "block")
            and not (settings.cache_zero_tool_only and tools_used)):
        cache_set(ck, {"content": content, "tools_used": tools_used,
                       "artifacts": artifacts,
                       # safety 每次读缓存时按当时策略重算，不固化旧策略的判定
                       "meta": {k: v for k, v in meta.items()
                                if k not in ("elapsed_sec", "timing", "run_stats", "safety")}},
                  settings.cache_ttl)

    msg_id = repo.add_message(session_id, user_id, "assistant", content,
                              tier=tier, meta=meta)
    repo.add_usage(user_id, "message", 1, session_id=session_id)
    if meta.get("degradation"):
        repo.add_usage(user_id, f"degraded:{meta['degradation']}", 1, session_id=session_id)
    if (meta.get("evidence") or {}).get("redundant_task"):
        repo.add_usage(user_id, "waste:kb_prefetch_task", 1, session_id=session_id)
    for t in set(tools_used):
        repo.add_usage(user_id, f"tool:{t}", 1, session_id=session_id)
    repo.touch_session(session_id)
    if sess.get("title") in ("新对话", "", None):
        title = (query or "").strip().replace("\n", " ")[:20] or "新对话"
        repo.update_session(user_id, session_id, title=title)

    tr.span("llm.generate", as_type="generation", model=_model,
            input=query).end(output=content,
                             usage_details=tracing.usage_details_from(usage),
                             metadata={"usage_raw": usage or None, "elapsed_sec": elapsed})
    tracing.end_trace(tr, output=content,
                      metadata={"tier": tier, "cached": False, "elapsed_sec": elapsed,
                                "tools_used": tools_used, "stream": True},
                      usage_details=tracing.usage_details_from(usage))

    yield {"type": "done", "content": content, "message_id": msg_id,
           "user_message_id": user_msg_id, "tier": tier,
           "tools_used": tools_used, "artifacts": artifacts, "meta": meta,
           "elapsed_sec": elapsed, "thread_id": thread_id, "cached": False}
