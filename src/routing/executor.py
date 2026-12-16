"""
档位执行器（P2：接执行核）

职责：把档位翻译成"跑哪个图 + 收集事件 + 诚实降级"。

诚实原则没变：没接后端就明说没接后端，绝不用"假装检索到了"的话术糊弄。
rag 档在知识库接入（P4）之前会直接返回降级说明，不会去调模型编检索结果。
"""

from __future__ import annotations

import os
from typing import Any, Dict, List, Optional

from src.agent import core
from src.config import settings
from src.routing.tiers import AGENT_TIERS, RAG, RESEARCH, TIER_META
from src.observe.logging_setup import get_logger

# 🔴 2026-10-19 补：这个文件一直在用 logger 但从没定义/导入过它（第 112 行就在用）。
#    平时不炸是因为那条分支只在 research 档编排失败时才走到 —— 一旦走到，
#    抛的是 NameError 而不是编排异常，把真正的失败原因盖掉了。顺手修掉。
logger = get_logger(__name__)

NOT_WIRED = {
    RAG: (
        "【检索答】档尚未接入知识库。\n\n"
        "原因是 kb_search / kb_lookup 这两个 MCP 工具没挂上："
        "需要 MJ_MCP_SERVERS 含 rag，并用 MJ_MCP_RAG_CMD / MJ_MCP_RAG_CWD "
        "指向 Agentic RAG 项目自己的虚拟环境（两边依赖装不进同一个环境）。\n"
        "我不编造检索结果 —— 可以切到【自动】档：模型会自己判断要不要联网检索，"
        "或【深度调研】档走完整方法论。"
    ),
}


def _to_int(v: Any) -> int:
    try:
        return max(0, int(float(v or 0)))
    except (TypeError, ValueError):
        return 0


def attach_run_summary(meta: Dict[str, Any], elapsed_sec: float,
                       tools_used: List[str], content: str,
                       stats: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """把轻量运行摘要（耗时分解 / 模型轮次 / 工具次数 / 来源条数）写进 meta。

    企业用户需要知道「答案从哪来、慢在哪」：只有总耗时看不到瓶颈，
    拆成首字延迟 + 预检索耗时 + 模型轮次后，前端一行 tag 就能解释清楚。
    纯函数（就地修改并返回 meta），两条通道（executor / stream）共用同一口径。
    """
    st = stats if isinstance(stats, dict) else {}
    try:
        total_ms = max(0, int(float(elapsed_sec or 0) * 1000))
    except (TypeError, ValueError):
        total_ms = 0
    meta["timing"] = {
        "total_ms": total_ms,
        "prefetch_ms": _to_int(st.get("prefetch_ms")),
        "first_token_ms": _to_int(st.get("ttft_ms")),
    }
    meta["run_stats"] = {
        "model_rounds": _to_int(st.get("model_rounds")),
        "tool_calls": max(len(tools_used or []), _to_int(st.get("tool_calls"))),
        "sources": len(meta.get("sources") or []),
        "chars": len(content or ""),
    }
    # Prompt 资产版本留痕（D1-2）：本轮实际生效的 system.base / tier.* / tier_prefetch.*
    # 版本号与通道（production / canary / builtin），便于回答级溯源与灰度对比。
    pv = st.get("prompt_versions")
    if isinstance(pv, dict) and pv:
        meta["prompt_versions"] = pv
    return meta


def _done_stats(events: List[Dict[str, Any]]) -> Dict[str, Any]:
    for ev in reversed(events or []):
        if ev.get("type") == "done":
            return ev.get("stats") or {}
    return {}


def _last_done(events: List[Dict[str, Any]]) -> tuple:
    """从事件流里取最后一条 done 的正文与 usage。

    为什么倒着找：一轮 ReAct 里模型会先吐一段"我将：1. 检索…"再调工具，
    检索完再吐最终答案。按顺序全拼会把中间自白混进最终答案（实测踩到）。
    """
    for ev in reversed(events or []):
        if ev.get("type") == "done":
            return ev.get("content", ""), ev.get("usage") or {}
    return "", {}


async def kb_wired() -> bool:
    """知识库真的挂上了吗（有 kb_ 开头的工具才算）。

    为什么看工具名而不是看配置开关：
    开关是"我打算挂"，工具是"真挂上了"。排障时这两个必须分得开。
    """
    try:
        tools = await core.mcp_tools()
    except Exception:
        return False
    return any(getattr(t, "name", "").startswith("kb_") for t in tools or [])


async def execute(query: str, history: List[Dict[str, str]], tier: str,
                  thread_id: str) -> Dict[str, Any]:
    """
    返回：
      {
        "content": 最终文本,
        "events":  事件列表（token/tool/done，供前端逐步渲染）,
        "tools_used": 调用过的工具名列表,
        "artifacts": 产出的文档（由 write_document 返回）,
        "meta":     {"ok":bool, "degradation":str}
      }
    """
    # P5：rag 档能不能用，取决于知识库 MCP Server 是否真的挂上了。
    # 这里**运行时探测**而不是写死常量 —— 否则"挂上了但配置错"和"压根没配"
    # 会表现成一回事，排障时无从下手。
    if tier == RAG and not await kb_wired():
        content = NOT_WIRED.get(tier, f"档位 {tier} 尚未接入。")
        return {
            "content": content,
            "events": [],
            "tools_used": [],
            "artifacts": [],
            "meta": {"ok": False, "degradation": f"{tier}_not_wired",
                     "label": TIER_META.get(tier, {}).get("label", tier)},
        }

    if tier not in AGENT_TIERS and tier != RAG:
        content = NOT_WIRED.get(tier, f"档位 {tier} 尚未接入。")
        return {
            "content": content,
            "events": [],
            "tools_used": [],
            "artifacts": [],
            "meta": {"ok": False, "degradation": f"{tier}_not_wired",
                     "label": TIER_META.get(tier, {}).get("label", tier)},
        }

    import time as _time
    _t_exec = _time.time()
    events: List[Dict[str, Any]] = []
    tools_used: List[str] = []
    artifacts: List[Dict[str, Any]] = []
    error = ""
    try:
        from src.capabilities import artifact_probe, evidence_probe
        evidence_probe.begin()
        artifact_probe.begin()
    except Exception:  # noqa: BLE001
        pass

    # P-2 下半场：编排前置层。只在 research 档触发 —— 深度调研是唯一需要
    # "显式规划拆解"的档位，direct/auto/rag/tool 都不该被强制规划
    # （吸收旧项目"永远出报告"的教训：简单任务绝不进规划）。
    # 编排只做"复杂度判断 + 规划拆解"，把拆解清单拼进 query 交给主 Agent；
    # 并发派发由主图内置的 gather 完成，不在这里重造。
    effective_query = query
    orchestration: Dict[str, Any] = {}
    if tier == RESEARCH:
        try:
            from src.agent import orchestrator
            # S2：规划确认中断。开关打开时，复杂任务规划后先 interrupt 等人工确认，
            # 而不是直接跑 125 秒才发现方向错。默认关闭（MJ_PLAN_CONFIRM=0），
            # 不影响现有行为。
            if settings.plan_confirm:
                from src import context as _ctx
                from src.identity.namespace import make_plan_thread_id
                from src.agent.exceptions import PlanInterrupted
                _uid = _ctx.get_user_id() or ""
                _sid = _ctx.get_session_id() or ""
                # 🔴 编排图用独立的 plan: 命名空间，绝不能与主图共用 thread_id，
                #    否则两张图的 checkpoint 互相覆盖（见 namespace.make_plan_thread_id）。
                _plan_tid = make_plan_thread_id(_uid, _sid)
                orchestration = await orchestrator.orchestrate_with_interrupt(
                    query, _plan_tid)
                if orchestration.get("interrupted"):
                    # 中断不是错误：穿透到 jobs 层标 interrupted，等人工确认
                    raise PlanInterrupted(orchestration)
            else:
                orchestration = await orchestrator.orchestrate(query)
            plan_text = orchestration.get("plan_text", "")
            if plan_text:
                effective_query = f"{plan_text}\n\n{query}"
        except PlanInterrupted:
            # 直接往上抛：中断信号必须穿透，不能被下面的 except Exception 吞掉
            raise
        except Exception as e:      # noqa: BLE001 编排失败降级为原问题直跑
            logger.warning(f"编排前置失败（降级直跑）: {type(e).__name__}: {e}")
            orchestration = {}

    async def _drain(prov) -> tuple:
        """跑一轮执行核并收集事件。prov=None 走主链路，否则走指定供应商。"""
        evs: List[Dict[str, Any]] = []
        tools: List[str] = []
        err = ""
        async for ev in core.run_agent(effective_query, history, tier,
                                       thread_id, prov):
            evs.append(ev)
            t = ev.get("type")
            if t == "tool":
                name = ev.get("name", "")
                if name:
                    tools.append(name)
            elif t == "error":
                err = ev.get("error", "")
        return evs, tools, err

    events, tools_used, error = await _drain(None)

    # 🔴 主链路"模型侧不可用" → 换**备用供应商**整轮重跑一次（不是换个型号重试）。
    #    为什么放在 executor 而不是把备用模型包进模型对象：
    #      with_fallbacks 会把 ChatOpenAI 包成 RunnableWithFallbacks，它不是
    #      BaseChatModel 子类，deepagents 的 resolve_model 的 isinstance 检查
    #      拦不住它 → 工具调用路径 500（2026-10-14 实测，auto/tool/research 档必崩）。
    #    为什么只在 is_llm_down 时触发：
    #      参数写错、工具报错、用户取消这类错误换一家供应商再跑一遍毫无意义，
    #      只会把账单翻倍、把真实 bug 藏起来。
    if error:
        try:
            from src.llm import providers as P
            from src.llm import resilience
            if resilience.is_llm_down(error):
                fb = P.fallback()
                if fb is not None:
                    logger.warning(
                        "主模型链路不可用，切换备用供应商重跑：%s / %s @ %s",
                        fb.name, fb.model, fb.base_url)
                    evs2, tools2, err2 = await _drain(fb)
                    if not err2:
                        fb_content, _fb_usage = _last_done(evs2)
                        _fb_stats = _done_stats(evs2)
                        _fb_meta = {
                            "ok": True,
                            "degradation": "llm_fallback_vendor",
                            "label": "已切换到备用供应商（主模型不可用）",
                            "vendor": fb.name, "model": fb.model,
                            "base_url": fb.base_url,
                            "primary_error": error, "retryable": False,
                        }
                        _fb_content2 = (fb_content or "") + resilience.FALLBACK_NOTE_VENDOR
                        attach_run_summary(_fb_meta, _time.time() - _t_exec,
                                           tools2, _fb_content2, _fb_stats)
                        return {
                            "content": _fb_content2,
                            "events": evs2, "tools_used": tools2,
                            "artifacts": _collect_artifacts(),
                            "stats": _fb_stats,
                            "meta": _fb_meta,
                        }
                    # 备用也失败：两条错误信息都要留下，排障时才知道不是"没切"
                    error = (f"{error} ｜ 备用链路（{fb.name}/{fb.model}）"
                             f"同样失败：{err2}")
        except Exception as _e:      # noqa: BLE001 切换失败按普通错误处理
            logger.warning("备用供应商切换失败（按普通错误处理）: "
                           f"{type(_e).__name__}: {_e}")

    # write_document 的产物从工具返回结果里拿不到（astream messages 模式不含工具结果），
    # 改为直接从产物目录里识别本轮新增的 .md 文件（P3 会改成显式回传工具结果）
    artifacts = _collect_artifacts()

    if error:
        # 模型侧不可用（熔断 / 超时 / 5xx / 429）不该把裸异常抛给用户：
        # 用户看不懂 "Connection reset by peer"，还会以为是自己问错了。
        # 这里换成明确的兜底话术，但 **降级必须可见** ——
        # meta.degradation 标明降级原因，不假装这是一次正常回答。
        try:
            from src.llm import resilience
            if resilience.is_llm_down(error):
                return {
                    "content": resilience.FALLBACK_NO_MODEL,
                    "events": events, "tools_used": tools_used,
                    "artifacts": artifacts,
                    "meta": {"ok": False, "degradation": "llm_unavailable",
                             "error": error, "retryable": True},
                }
        except Exception:               # noqa: BLE001 判定失败就按普通错误处理
            pass
        return {
            "content": f"执行核出错：{error}",
            "events": events, "tools_used": tools_used, "artifacts": artifacts,
            "meta": {"ok": False, "degradation": "agent_error", "error": error},
        }

    content = ""
    usage: Dict[str, int] = {}
    stats: Dict[str, Any] = {}
    for ev in reversed(events):
        if ev.get("type") == "done":
            content = ev.get("content", "")
            usage = ev.get("usage") or {}
            stats = ev.get("stats") or {}
            break

    # 御史台式的兜底：rag 档本该把活派给 kb-analyst，一次 task 都没发
    # 就说明模型绕过检索直接凭记忆作答了 —— 这时答案是不可信的。
    # 不静默放行，也不擅自改写模型的话，而是把事实写进 meta 让上层可观测。
    # （2026-09-29 实测到过一次：模型编出《NR 系列 Web 手册 V1.02》和不存在的
    #   source ID kb-h3c-nr-web-v102-202403，根因是提示词还在命令它调已被下放的 kb_*。）
    meta: Dict[str, Any] = {"ok": True, "degradation": ""}
    if tier == RAG and not kb_retrieved(tools_used):
        meta = {"ok": True, "degradation": "rag_no_retrieval",
                "warn": "本轮未发生知识库派发，答案为模型自有知识，未经验证"}

    # P-1 + P-2：任务复杂度信号 + 编排结果写进 meta（可观测）。
    # research 档走编排前置层（有 plan），其他档只打复杂度标签不改路径。
    try:
        if orchestration.get("complexity"):
            # 编排已判过，直接复用（避免重复判断，也保证 meta 与编排一致）
            meta["complexity"] = orchestration["complexity"]
        else:
            from src.routing.complexity import judge
            meta["complexity"] = judge(query).to_dict()
    except Exception:   # noqa: BLE001 复杂度判定失败不影响主流程
        meta["complexity"] = {"level": "unknown", "reason": "judge_error"}
    if orchestration:
        meta["orchestration"] = {
            "needs_planning": orchestration.get("needs_planning", False),
            "plan_count": len(orchestration.get("plan", []) or []),
        }

    # 三道质量闸门抽成公共函数，供 executor 与 stream 两个通道共用
    # （避免复制粘贴导致两条通道行为漂移 —— 曾排查发现流式通道缺失这些闸门）。
    apply_quality_gates(tier, tools_used, content, meta)
    attach_run_summary(meta, _time.time() - _t_exec, tools_used, content, stats)

    return {
        "content": content,
        "events": events,
        "tools_used": tools_used,
        "artifacts": artifacts,
        "usage": usage,
        "stats": stats,
        "meta": meta,
    }


def kb_retrieved(tools_used: List[str]) -> bool:
    """本轮是否真的拿到了知识库证据。

    两条路径都算：①派发了 kb-analyst（task）；②KB-first 预检索命中
    （evidence_probe 里已有 sources，channel=kb_prefetch）。
    只查 "task" 会把预检索命中的 rag 回答误标成 rag_no_retrieval。
    """
    if "task" in (tools_used or []):
        return True
    try:
        from src.capabilities import evidence_probe
        p = evidence_probe.last() or {}
        return bool(p.get("sources")) and int(p.get("citations") or 0) > 0
    except Exception:  # noqa: BLE001
        return False


def apply_quality_gates(tier: str, tools_used: List[str], content: str,
                        meta: Dict[str, Any]) -> None:
    """把证据质量探针 + 引用溯源校验写进 meta（就地修改，不返回）。

    executor 与 stream 两个通道都调用它，保证 rag 档的可观测性一致。
    rag_no_retrieval 在调用方单独判断（因为 stream 的 tools_used 收集时机不同），
    这里只做 ①② 两件事。

    ① P7：证据质量探针（answer_level / confidence / citations）
    ② P7：引用溯源校验（citation_check）
    """
    # ① 证据质量探针。
    # 之前只有一道"有没有派发"的闸门，kb-analyst 即使召回了弱证据、
    # 甚至明确拒答（answer_level=refuse），响应里也看不出来 —— 信号死在模型上下文里。
    # 工具是被模型在 ReAct 循环里调用的，平台拿不到它的返回值，
    # 所以走 ContextVar 探针（协程隔离，多用户并发不串台）把结果带回请求边界。
    try:
        probe = None
        # 新探针（kb_lookup / kb_search / agentic_rag_query 统一包装层）优先
        from src.capabilities import evidence_probe
        probe = evidence_probe.last()
        if probe:
            evidence_probe.reset()
        # 兼容旧的 HTTP 通道探针，并保证无论用哪个都要清掉，避免串到下一轮
        from src.capabilities import agentic_rag
        legacy = agentic_rag.last_probe()
        if legacy:
            agentic_rag.reset_probe()
        if not probe and legacy:
            probe = legacy
        if probe:
            ev = {
                "channel": probe.get("channel", ""),
                "answer_level": probe.get("answer_level", ""),
                "confidence": probe.get("confidence"),
                "citations": probe.get("citations", 0),
                "iterations": probe.get("iterations", 0),
                "route": probe.get("route", ""),
                "elapsed_ms": probe.get("elapsed_ms", 0),
            }
            # 多轮证据继承 / 追问合并检索标记：前端据此显示「沿用上一轮」等提示
            if probe.get("inherited"):
                ev["inherited"] = True
            if probe.get("followup"):
                ev["followup"] = True
            # 预检索已提供证据，模型却仍派发了 kb-analyst（task）→ 冗余慢路径。
            # 这是「KB-first 预检索是否真的省掉慢工具」的可观测信号：
            # 记指标 + 写进 meta.evidence，服务层再记一笔 waste usage 供产品统计。
            prefetched = bool(probe.get("prefetched")
                              or probe.get("channel") in ("kb_prefetch", "kb_inherited"))
            prefetch_channel = probe.get("prefetch_channel") or probe.get("channel") or ""
            if prefetched:
                ev["prefetched"] = True
                if prefetch_channel:
                    ev["prefetch_channel"] = prefetch_channel
            if prefetched and "task" in (tools_used or []):
                ev["redundant_task"] = True
                meta.setdefault("warn", "预检索已提供证据，本轮仍派发了 kb-analyst（冗余慢路径）")
                try:
                    from src.observe import metrics
                    metrics.record_kb_prefetch_redundant(prefetch_channel)
                except Exception:  # noqa: BLE001 埋点失败不影响主流程
                    pass
            srcs = probe.get("sources") or []
            if srcs:
                ev["sources"] = srcs
                meta["sources"] = srcs
            meta["evidence"] = ev
            # 拒答或零证据：这轮检索实质失败，如实写进 degradation
            # （不改写模型的话，只标注事实 —— 跟 rag_no_retrieval 同一条纪律）
            if probe.get("answer_level") == "refuse" or not probe.get("citations"):
                meta["degradation"] = "rag_no_evidence"
                meta["warn"] = "知识库证据不足或已拒答，答案未获证据支撑"
    except Exception as e:  # 探针不可用不影响主流程
        meta["evidence_error"] = f"{type(e).__name__}: {e}"

    # ② 引用溯源校验。
    # 原来 citation_guard 只在 write_document 落盘前跑一次（files.py:88），
    # 而用户实际看到答案的地方是聊天 —— 模型在这儿编的 URL 没有任何一道校验。
    # 只在"本次真的联网检索过"时才校验：注册表为空时每个 URL 都会判为未溯源，
    # 那是在制造噪声（用户自己贴的链接、代码块里的链接都会被误伤）。
    # 校验结果只**写进 meta**，不改写正文：聊天里追加一大段"校验章节"等于污染答案。
    try:
        from src import context
        from src.capabilities import citation_guard
        key = context.citation_key() or ""
        if citation_guard.get_registered(key):
            res = citation_guard.verify_citations(content, key)
            if res.get("total"):
                meta["citation_check"] = {
                    "total": res["total"],
                    "verified": res["verified"],
                    "coverage": res["coverage"],
                    "unverified": res["unverified"][:5],
                }
                if res["unverified"]:
                    meta["degradation"] = meta.get("degradation") or "citation_unverified"
                    meta.setdefault("warn", "正文存在无法在本次检索结果中溯源的链接")
    except Exception as e:  # 校验失败不影响主流程
        meta["citation_error"] = f"{type(e).__name__}: {e}"


def _collect_artifacts() -> List[Dict[str, Any]]:
    """列出当前用户/会话目录下最近产出的 .md 文档。

    - 排除用户上传的文件（f_<hex>_xxx）：上传目录与产物目录是同一个，
      不过滤会把用户刚上传的 .md 当成“系统生成的文档”返回；
    - **不返回服务器绝对路径**：path 会进 API 响应、消息 meta 与 trace，
      属于内部路径泄露；下载统一走 GET /v1/sessions/{sid}/artifacts/{name}。
    """
    try:
        import time
        from pathlib import Path

        from src import context
        from src.capabilities.files import is_uploaded_name
        from src.config import settings
        from src.identity.namespace import storage_dir

        uid = context.get_user_id() or "anonymous"
        sid = context.get_session_id() or "default"
        d = Path(storage_dir(settings.storage_root, uid, sid))
        if not d.exists():
            return []
        # 优先用产物探针：只返回本轮 write_document 真正写过的文件（避免旧版本/
        # 上一轮产物在 10 分钟窗口内串进本轮交付）。探针未启用时回退目录扫描。
        from src.capabilities import artifact_probe
        probed = artifact_probe.last()
        if probed:
            out = []
            for it in probed:
                name = str(it.get("name") or "")
                if not name or is_uploaded_name(name):
                    continue
                fp = d / name
                if fp.is_file():
                    out.append({"name": name, "size": fp.stat().st_size})
            if out:
                return out
        now = time.time()
        out = []
        for p in sorted(d.iterdir(), key=lambda x: x.stat().st_mtime, reverse=True):
            if not p.is_file() or p.suffix != ".md":
                continue
            if is_uploaded_name(p.name):
                continue
            if (now - p.stat().st_mtime) >= 600:
                continue
            out.append({"name": p.name, "size": p.stat().st_size})
        return out
    except Exception:
        return []
