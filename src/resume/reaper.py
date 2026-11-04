# -*- coding: utf-8 -*-
"""停滞任务回收器：让"worker 挂了"这件事能自愈。

## 两段式扫描，不能合并

    第一段：running 且心跳超时  → 标 stalled（带 updated_at 条件，天然防误杀）
    第二段：stalled             → 判可续 → 抢租约 → 派发续跑

为什么不一步到位（直接扫 running 超时的任务去续）：
"超时"是**推断**出来的状态，写回之前谁也不知道它是真死还是心跳慢了一拍。
先落成 stalled 再处理，等于把这个推断固化成一次带条件的状态迁移
（`UPDATE ... WHERE status='running' AND updated_at < cutoff`，这条语句本身就是 CAS，
心跳刚更新过的任务一定不在条件里）。多一步写，换来"绝不误杀活任务"。

## 🔴 派发后立刻返回，不等待执行

第一版这里是 `await resume_task(...)`，后果很严重：一个 research 续跑要 125s，
reaper 循环就被阻塞 125s，期间**所有**停滞任务都得不到处理，而且扫描间隔形同虚设。
所以改成 `create_task` 后台跑 + `_inflight` 集合防重复派发 + 全局信号量限并发。

## 为什么放主进程的后台协程，不放 Celery beat

1. beat 是独立常驻进程，单机部署不值得多加一个组件；
2. eager 模式根本没有 beat，而 eager 正是本地开发的主路径；
3. 最关键：reaper 要救的就是"worker 死了"，它自己绝不能跑在可能被 kill 的 worker 里。
"""
from __future__ import annotations

import asyncio
import datetime as dt
from typing import Any, Dict, List, Optional, Set

import sqlalchemy as sa

from src.db import engine as db
from src.db.engine import tasks
from src.identity.namespace import make_thread_id
from src.observe.logging_setup import get_logger
from src.resume import config as rcfg
from src.resume import store
from src.resume.runner import retry_instead
from src.resume.state import describe_state

logger = get_logger(__name__)

_task: Optional[asyncio.Task] = None
_inflight: Set[str] = set()
_futures: Dict[str, asyncio.Future] = {}

# 累计计数（进程内，重启归零）。用于 /v1/resume/stats 观察运行状况。
_stats: Dict[str, int] = {"stalled": 0, "resumed": 0, "rerun": 0,
                          "skipped": 0, "failed": 0, "busy": 0}


def _cutoff(sec: int) -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=sec)


def _rows(stmt) -> List[Dict[str, Any]]:
    with db.get_engine().connect() as conn:
        return [dict(r._mapping) for r in conn.execute(stmt)]


def mark_stalled(limit: int = 0) -> int:
    """第一段：把心跳超时的 running 任务标成 stalled。

    🔴 条件里必须有 `updated_at < cutoff`：只按 status 更新会把**刚刚心跳过**的
    活任务也标死。心跳间隔 15~30s、判定阈值 120s，中间有数倍余量，正常情况下
    这条语句不会命中任何活任务。
    """
    cutoff = _cutoff(rcfg.STALL_SEC)
    stmt = (tasks.update()
            .where(sa.and_(tasks.c.status == "running",
                           tasks.c.updated_at < cutoff))
            .values(status="stalled",
                    error=f"超过 {rcfg.STALL_SEC}s 无心跳，判定执行者已终止"))
    res = db.execute(stmt)
    n = int(getattr(res, "rowcount", 0) or 0)
    if n:
        logger.warning(f"[reaper] {n} 个任务心跳中断，已标 stalled")
    return n


def pick_stalled(limit: int = 0) -> List[Dict[str, Any]]:
    stmt = (sa.select(tasks)
            .where(tasks.c.status == "stalled")
            .order_by(tasks.c.updated_at.asc())
            .limit(limit or rcfg.BATCH))
    return _rows(stmt)


async def _dispatch_or_run(row: Dict[str, Any], *, manual: bool) -> Dict[str, Any]:
    """阶段3：续跑优先走 worker，eager 退化为内联。

    非 eager 时 schedule_resume 派发到 Celery worker 并立即返回（mode=worker）；
    eager 时返回 mode=inline，这里再内联 await resume_task（本函数已在
    sweep_once 用 ensure_future 后台跑，不会阻塞回收循环）。
    """
    from src.resume.runner import resume_task, schedule_resume
    sched = schedule_resume(row, manual=manual)
    if sched.get("mode") == "worker":
        # 已派发到 worker，本函数立即返回；执行结果由 worker 落库。
        # 这里把 stats 归为 resumed（派发成功即算），真实结果看 attempts 表。
        return {"ok": True, "task_id": row["id"], "mode": "worker"}
    return await resume_task(row, manual=manual)


async def _handle(row: Dict[str, Any]) -> None:
    """处理单个停滞任务。所有异常必须在这里收口，不能让后台任务静默死掉。"""
    task_id = row["id"]
    try:
        thread_id = make_thread_id(row["user_id"], row["session_id"])
        st = await describe_state(row.get("tier") or "auto", thread_id)

        # 停在 interrupt 上：不是故障，是在等人确认。
        # 🔴 必须落成 interrupted，否则它一直是 stalled，下一轮又被扫到 —— 无限循环。
        if st.pending_interrupt:
            logger.info(f"[reaper] task={task_id} 停在 interrupt → 标 interrupted 等人工")
            store.mark_interrupted(task_id, st.interrupt_payload)
            _stats["skipped"] += 1
            return

        # checkpoint 不属于主图：拿主图去续会污染线程，重跑同样会写进同一个 thread。
        # 安全做法是判死，交给人工判断（多半是编排层接错线程导致的历史脏数据）。
        if st.wrong_graph:
            logger.warning(f"[reaper] task={task_id} checkpoint 属于编排图，判死")
            store.release(task_id, "failure", error=f"不可续跑：{st.reason}")
            _stats["failed"] += 1
            return

        if not st.resumable:
            # 图已 END 或没有 checkpoint：走重跑，**日志里与续跑分开**
            logger.info(f"[reaper] 不可续 task={task_id} 原因={st.reason} → 重跑")
            await retry_instead(row)
            _stats["rerun"] += 1
            return

        out = await _dispatch_or_run(row, manual=False)
        if out.get("ok"):
            _stats["resumed"] += 1
        else:
            reason = out.get("reason", "")
            if "上限" in reason or "写工具" in reason or "租约" in reason:
                _stats["skipped"] += 1
            else:
                _stats["failed"] += 1
    except Exception as e:                        # noqa: BLE001
        logger.error(f"[reaper] 处理失败 task={task_id}: {type(e).__name__}: {e}")
        _stats["failed"] += 1
        try:
            store.release(task_id, "failure", error=f"回收失败：{e}")
        except Exception:                         # noqa: BLE001
            pass
    finally:
        _inflight.discard(task_id)
        _futures.pop(task_id, None)


async def sweep_once(wait: bool = False) -> Dict[str, int]:
    """扫一轮。

    :param wait: True 时等所有派发的续跑跑完再返回（仅用于测试与手动 sweep）。
        默认 False —— reaper 循环必须立刻回到 sleep，否则会被长任务拖住。

    返回本轮**派发情况**，不是执行结果。执行结果看 `stats()`。
    """
    stat = {"stalled": 0, "dispatched": 0, "busy": 0}
    stat["stalled"] = mark_stalled()
    _stats["stalled"] += stat["stalled"]

    spawned = []
    for row in pick_stalled():
        tid = row["id"]
        if tid in _inflight:
            stat["busy"] += 1
            _stats["busy"] += 1
            continue
        _inflight.add(tid)
        fut = asyncio.ensure_future(_handle(row))
        _futures[tid] = fut
        spawned.append(fut)
        stat["dispatched"] += 1

    if wait and spawned:
        await asyncio.gather(*spawned, return_exceptions=True)
    return stat


def stats() -> Dict[str, Any]:
    """运行状况快照。续跑成功率要基于 resumed/rerun/failed 分开算，不能混。"""
    return {**_stats, "inflight": len(_inflight),
            "enabled": rcfg.REAPER_ENABLED,
            "interval_sec": rcfg.REAPER_INTERVAL_SEC,
            "stall_sec": rcfg.STALL_SEC,
            "max_resume": rcfg.MAX_RESUME,
            "max_concurrent": rcfg.MAX_CONCURRENT}


async def _loop(interval: int) -> None:
    store.ensure()
    logger.info(f"[reaper] 已启动：间隔 {interval}s，判定 {rcfg.STALL_SEC}s，"
                f"续跑上限 {rcfg.MAX_RESUME}，并发上限 {rcfg.MAX_CONCURRENT}")
    while True:
        try:
            stat = await sweep_once()
            if stat["dispatched"] or stat["stalled"]:
                logger.info(f"[reaper] 本轮 {stat} 累计 {stats()}")
        except asyncio.CancelledError:
            logger.info("[reaper] 收到取消，退出")
            raise
        except Exception as e:                    # noqa: BLE001 单轮失败不能让循环退出
            logger.error(f"[reaper] 本轮异常（忽略，下一轮继续）: {type(e).__name__}: {e}")
        await asyncio.sleep(interval)


def start(interval: Optional[int] = None) -> Optional[asyncio.Task]:
    """启动后台循环。已启动则返回现有 task（幂等）。"""
    global _task
    if not rcfg.REAPER_ENABLED:
        logger.info("[reaper] MJ_REAPER_ENABLED=0，未启动")
        return None
    if _task is not None and not _task.done():
        return _task
    _task = asyncio.ensure_future(_loop(interval or rcfg.REAPER_INTERVAL_SEC))
    return _task


async def stop() -> None:
    """停止循环，并等已经派发的续跑收尾（最多 8 秒）。

    为什么要等：进程退出时直接 cancel 的话，正在写的 checkpoint 可能停在半截，
    反而制造出更多需要续跑的任务 —— 收尾要收干净。
    """
    global _task
    if _task is not None:
        _task.cancel()
        try:
            await _task
        except (asyncio.CancelledError, Exception):   # noqa: BLE001
            pass
        _task = None

    pending = [f for f in _futures.values() if not f.done()]
    if not pending:
        return
    logger.info(f"[reaper] 等待 {len(pending)} 个在途续跑收尾…")
    try:
        await asyncio.wait_for(asyncio.gather(*pending, return_exceptions=True),
                               timeout=8)
    except asyncio.TimeoutError:
        logger.warning(f"[reaper] 收尾超时，仍有 {len(_futures)} 个在途（进程退出后它们会变成停滞任务）")
