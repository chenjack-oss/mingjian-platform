# -*- coding: utf-8 -*-
"""续跑执行器：把"一个停在半路的任务"接着跑完。

## 一次续跑的完整顺序（顺序不能换）

    探测 → 守卫 → 抢租约 → 复检 → 执行（带心跳）→ 落结果

- **探测在租约之前**：探测只读，先做可以避免"抢到租约才发现不能续"然后还得改回去
  （改两次必然有一次是错的）。
- **复检**：探测与抢租约之间存在窗口（探测时可续、抢到时已被别人跑完），
  所以抢到之后必须再探一次。
- **心跳**：续跑本身可能跑 125s，没有心跳会被下一轮 reaper 当成新的停滞任务。
  这不是理论风险 —— 没有心跳的话，续跑一定会被自己重复触发。

## 为什么不经过 executor

`routing.executor.execute` 是"首次执行"的入口，内部做档位解析、编排前置、降级链、
质量闸门。续跑这三样都不该重做：档位在任务创建时已定；编排（plan 拆解）已经做过，
重做会得到第二份 plan 并拼进 query；降级链是"主链路失败才启用备用"，与续跑语义不同。

## 已知降级：effort 丢失

`tasks` 表没有 effort 字段，续跑时 effort 用默认值（""）。同一个 thread 上
checkpoint 仍然能读到（checkpoint 按 thread_id 存，不按图存），但模型构造参数
可能与首次执行不同。这个差异会写进 `meta.effort_lost`，不静默。
"""
from __future__ import annotations

import asyncio
import time
from typing import Any, Dict, Optional

from src import context
from src.config import settings
from src.db import repo
from src.identity.namespace import make_thread_id
from src.observe import tracing
from src.observe.logging_setup import get_logger
from src.resume import config as rcfg
from src.resume import store
from src.resume.guard import risk_note, should_auto_resume, should_manual_resume
from src.resume.state import already_generated_text, describe_state

logger = get_logger(__name__)

# 全局并发闸门：同时续跑的任务数上限。
# 为什么需要：每个续跑都要调模型，5 个同时续跑会瞬间打满配额，
# 而且 eager 模式下它们共享一个事件循环，并发过高会拖慢整个 API。
_SEM: Optional[asyncio.Semaphore] = None


def _sem() -> asyncio.Semaphore:
    global _SEM
    if _SEM is None:
        _SEM = asyncio.Semaphore(max(1, rcfg.MAX_CONCURRENT))
    return _SEM


async def _with_heartbeat(task_id: str, coro, interval: int = 0):
    """执行期间定期刷新 updated_at。

    🔴 心跳间隔必须明显小于判定阈值（默认 15s vs 120s，8 倍余量）。
    否则「续跑自己」会被 reaper 判定为停滞，反复触发 —— 这是自动续跑最容易踩的坑：
    reaper 救了任务，任务因为没心跳又被判死，再救一次。
    """
    interval = interval or rcfg.HEARTBEAT_SEC

    async def beat():
        while True:
            await asyncio.sleep(interval)
            try:
                repo.touch_task(task_id)
            except Exception:                     # noqa: BLE001 心跳失败不该让主任务挂掉
                pass

    beater = asyncio.ensure_future(beat())
    try:
        return await coro
    finally:
        beater.cancel()


async def _execute(row: Dict[str, Any], attempt: int, st):
    """真正跑图。抽出来是为了能被心跳包住。

    `st` 由调用方传入（已经探测过两次），这里不再重复读 checkpointer ——
    一次续跑读三次状态既慢又可能读到不一致的快照。
    """
    task_id = row["id"]
    user_id, session_id = row["user_id"], row["session_id"]
    tier = row.get("tier") or "auto"
    thread_id = make_thread_id(user_id, session_id)

    ctx = context.bind(user_id=user_id, session_id=session_id,
                       thread_id=thread_id, effort="")
    tr = tracing.start_trace("mingjian.resume", user_id=user_id,
                             session_id=session_id, input=row.get("query", ""),
                             metadata={"task_id": task_id, "tier": tier,
                                       "attempt": attempt,
                                       "checkpoint_id": st.checkpoint_id})
    content, usage, tools_used, error = "", {}, [], ""
    try:
        from src.agent import core

        graph = await core.get_graph(tier, "")
        config = {"configurable": {"thread_id": thread_id},
                  "recursion_limit": core.recursion_limit()}

        # 🔴 全部改动就是这一个参数：
        # 传 None = 从最后一个 checkpoint 继续；传 {"messages": [...]} = 新一轮。
        # 事件解析统一走 core._stream_graph（P-4 正式集成，不再复制一份 stream 逻辑）。
        async for ev in core._stream_graph(graph, None, config,
                                           initial_text=already_generated_text(st)):
            t = ev.get("type")
            if t == "token":
                content += ev.get("text", "")
            elif t == "tool":
                name = ev.get("name") or ""
                if name and name not in tools_used:
                    tools_used.append(name)
            elif t == "error":
                error = ev.get("error", "")
            elif t == "done":
                content = ev.get("content") or content
                usage = ev.get("usage") or {}
    finally:
        ctx.reset()

    return {"st": st, "content": content, "usage": usage,
            "tools_used": tools_used, "error": error, "tr": tr}


async def resume_task(row: Dict[str, Any], *, manual: bool = False) -> Dict[str, Any]:
    """续跑一个任务。

    :param manual: True=人工触发，False=reaper 自动触发。守卫强度不同：
        自动模式遇写工具直接放弃；人工模式放行但把风险写进响应。
    """
    task_id = row["id"]
    user_id = row["user_id"]
    session_id = row["session_id"]
    tier = row.get("tier") or "auto"
    thread_id = make_thread_id(user_id, session_id)

    # ---- 1. 探测 ----
    st = await describe_state(tier, thread_id)
    prev_attempts = store.count(task_id)

    ok, why = (should_manual_resume(st) if manual
               else should_auto_resume(st, prev_attempts, rcfg.MAX_RESUME))

    if not ok:
        # 停在 interrupt 上的任务不是"坏了"，是"等人工确认"——指路而不是判死
        if st.pending_interrupt:
            logger.info(f"[resume] task={task_id} 停在 interrupt，交由原 /v1/tasks/resume 处理")
            store.record(task_id, prev_attempts + 1, "skipped", why)
            return {"ok": False, "task_id": task_id, "reason": why,
                    "hint": "该任务在等待人工确认，请用 POST /v1/tasks/{id}/resume",
                    "state": st.to_dict()}

        logger.info(f"[resume] 放弃 task={task_id} 原因={why}")
        store.record(task_id, prev_attempts + 1, "skipped", why)
        store.release(task_id, "failure", error=f"不可续跑：{why}")
        return {"ok": False, "task_id": task_id, "reason": why, "state": st.to_dict()}

    # ---- 2. 抢租约（人工与自动都抢，否则两个人工请求会双跑） ----
    leased = (store.force_lease(task_id, rcfg.MAX_RESUME) if manual
              else store.try_lease(task_id, rcfg.MAX_RESUME))
    if not leased:
        store.record(task_id, prev_attempts + 1, "skipped", "租约未获取")
        return {"ok": False, "task_id": task_id,
                "reason": ("租约未获取：任务状态已变、已被他人续跑，或已达上限。"
                           "这不是失败，是有人在处理了")}

    # ---- 3. 复检（窗口里状态可能已变） ----
    st = await describe_state(tier, thread_id)
    if not st.resumable:
        store.record(task_id, prev_attempts + 1, "skipped", f"复检不可续: {st.reason}")
        store.release(task_id, "failure", error=f"复检不可续：{st.reason}")
        return {"ok": False, "task_id": task_id, "reason": st.reason}

    attempt = store.count(task_id)      # 此时 retry_count 已原子自增，取的是新值
    store.record(task_id, attempt, "started",
                 f"manual={manual} next={st.next_nodes}")

    # ---- 4. 执行（并发闸门 + 心跳） ----
    t0 = time.time()
    async with _sem():
        try:
            out = await _with_heartbeat(
                task_id, _execute(row, attempt, st))
        except Exception as e:                    # noqa: BLE001
            msg = f"{type(e).__name__}: {e}"
            logger.error(f"[resume] 执行异常 task={task_id}: {msg}")
            store.record(task_id, attempt, "failed", msg)
            store.release(task_id, "failure", error=f"续跑失败：{msg}")
            return {"ok": False, "task_id": task_id, "reason": msg}

    st, content = out["st"], out["content"]
    usage, tools_used, error = out["usage"], out["tools_used"], out["error"]
    elapsed = round(time.time() - t0, 3)
    tr = out["tr"]

    # D8-9 输出闸门：续跑直接读 checkpoint 生成，不走 service/executor，这里必须同样过闸门
    from src.governance import content as content_gate
    gate_out = None
    if content and not error:
        gate_out = await content_gate.gate_output(content, user_id=user_id,
                                                  session_id=session_id)
        if gate_out.action == "block":
            content = content_gate.BLOCKED_OUTPUT_TEXT
        elif gate_out.action == "mask":
            content = gate_out.text

    meta: Dict[str, Any] = {
        "resumed": True, "attempt": attempt, "elapsed_sec": elapsed,
        "tools_used": tools_used, "checkpoint_id": st.checkpoint_id,
        "ok": not error,
        # effort 丢失要显式标注：续跑的模型参数可能与首次执行不同
        "effort_lost": True,
        "generated_before": len(st.generated_text or ""),
    }
    if usage:
        meta["usage"] = usage
    _safety = content_gate.meta_for(gate_out)
    if _safety:
        meta["safety"] = _safety

    # ---- 5. 落结果 ----
    if error:
        meta["degradation"] = "resume_error"
        meta["error"] = error
        store.record(task_id, attempt, "failed", error)
        tr.span("resume.end", metadata=meta).end(output=error)
        tracing.end_trace(tr, output=error, metadata=meta)
        store.release(task_id, "failure", error=f"续跑失败：{error}")
        return {"ok": False, "task_id": task_id, "reason": error,
                "state": st.to_dict()}

    msg_id = repo.add_message(session_id, user_id, "assistant", content,
                              tier=tier, meta=meta)
    repo.add_usage(user_id, "message", 1, session_id=session_id)
    repo.add_usage(user_id, "resume", 1, session_id=session_id)
    for t in tools_used:
        repo.add_usage(user_id, f"tool:{t}", 1, session_id=session_id)

    result = {"content": content, "message_id": msg_id, "tier": tier,
              "tools_used": tools_used, "meta": meta}
    repo.update_task(task_id, status="success", result=result, error=None)
    store.record(task_id, attempt, "success", f"{elapsed}s")
    try:
        repo.add_audit(user_id, "task_resume", target=task_id,
                       detail=f"manual={manual} attempt={attempt} "
                              f"elapsed={elapsed} tools={tools_used}")
    except Exception:                             # noqa: BLE001 审计失败不影响结果
        pass

    tr.span("resume.end", metadata=meta).end(output=content)
    tracing.end_trace(tr, output=content, metadata=meta)
    logger.info(f"[resume] 完成 task={task_id} attempt={attempt} "
                f"{elapsed}s tools={tools_used}")

    return {"ok": True, "task_id": task_id, "result": result,
            "attempt": attempt, "risk": risk_note(st, attempt)}


def schedule_resume(row: Dict[str, Any], *, manual: bool = False) -> Dict[str, Any]:
    """把续跑派发到正确的执行路径（阶段3：续跑 worker 化）。

    - 非 eager（配了 Redis/Celery）：派发 `mingjian.resume` 到 worker 进程执行，
      调用方立即返回，不占用主进程事件循环。
    - eager（本地无 Redis）：返回 `mode="inline"` 信号，由调用方内联执行
      `resume_task`（后台协程 + 信号量，行为与之前完全一致）。

    🔴 为什么 eager 不能也走 Celery：eager 下 `delay()` 会**同步内联**执行，
    一个 125s 的续跑会把 reaper 循环 / API 请求整个堵死。所以 eager 必须
    保持「后台协程」的执行方式，只有真 worker 才派发。

    :return: {"ok", "task_id", "mode": "worker"|"inline", ...}
    """
    task_id = row["id"]
    if not settings.eager:
        try:
            from src.tasks.jobs import run_resume
            ar = run_resume.delay(task_id, manual)
            logger.info(f"[resume] 续跑已派发到 worker task={task_id} manual={manual}")
            return {"ok": True, "task_id": task_id, "mode": "worker",
                    "celery_id": getattr(ar, "id", "") or ""}
        except Exception as e:            # noqa: BLE001 broker 不可用时退回内联
            logger.warning(f"[resume] worker 派发失败，转内联: {type(e).__name__}: {e}")
    return {"ok": True, "task_id": task_id, "mode": "inline"}


async def retry_instead(row: Dict[str, Any]) -> Dict[str, Any]:
    """图已到 END / 无 checkpoint 时的兜底：**重跑**，而不是假装续跑。

    这两种情况在日志与响应里必须分开统计，否则"续跑成功率"会把重跑算进去，数字就假了。
    重跑复用原有 `tasks.jobs`，不新增执行路径。
    """
    from src.tasks.jobs import _arun, run_message

    task_id = row["id"]
    user_id, session_id = row["user_id"], row["session_id"]
    tier = row.get("tier") or "auto"
    repo.update_task(task_id, status="pending", error=None)

    try:
        run_message.delay(task_id, user_id, session_id, row["query"], tier,
                          row.get("model") or "", False, row.get("org_id") or "",
                          row.get("app_id") or "")
        logger.info(f"[resume] 改为重跑（走队列） task={task_id}")
        return {"ok": True, "task_id": task_id, "mode": "rerun_queue"}
    except Exception as e:                        # noqa: BLE001 没有 broker 时退回内联
        logger.warning(f"[resume] 队列不可用，转内联重跑: {type(e).__name__}: {e}")

    # 🔴 `_arun` 的签名是 (user_id, session_id, query, tier) —— 四个参数，没有 resume。
    # 上一版这里多传了一个 False，会直接 TypeError。这是本次修复的实打实 bug。
    try:
        result = await _arun(user_id, session_id, row["query"], tier,
                             org_id=row.get("org_id") or "",
                             app_id=row.get("app_id") or "")
    except Exception as e:                        # noqa: BLE001
        msg = f"{type(e).__name__}: {e}"
        logger.error(f"[resume] 内联重跑失败 task={task_id}: {msg}")
        # 不能停在 pending：那会让任务永远挂着且没人处理
        repo.update_task(task_id, status="failure", error=f"重跑失败：{msg}")
        return {"ok": False, "task_id": task_id, "mode": "rerun_inline",
                "reason": msg}
    repo.update_task(task_id, status="success", result=result)
    return {"ok": True, "task_id": task_id, "mode": "rerun_inline"}
