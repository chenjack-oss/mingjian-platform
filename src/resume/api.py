# -*- coding: utf-8 -*-
"""续跑 API（旁路新增路由，不改 `src/api/server.py` 的任何端点）。

五个端点：
    GET  /v1/resume/state/{task_id}     探测能不能续（只读，不改状态）
    POST /v1/resume/tasks/{task_id}     人工触发续跑（异步派发，立即返回 202）
    GET  /v1/resume/attempts/{task_id}  续跑历史
    GET  /v1/resume/stats               回收器运行状况
    POST /v1/resume/sweep               手动扫一轮（默认只派发不等结果）

## 为什么续跑是异步派发（202 + 轮询），不是同步等完

research 档实测 125 秒。同步 HTTP 请求在 nginx（默认 60s）、浏览器（常见 60~120s）、
企业网关等多处都会超时，客户端拿到 504 但服务端还在跑 —— 这比"慢慢跑"更糟。

所以默认立刻返回 202，结果通过原 `/v1/tasks/{id}` 轮询。需要同步时传 `wait=true`，
只给调试与脚本用（`scripts/verify_resume.py` 就是这么调的）。

## 为什么单独做 /state

原 `/v1/tasks/{id}` 只回 tasks 表里的状态，回答不了"能不能续"。
而"能不能续"要读 LangGraph 的图状态，是一次额外开销 —— 不该塞进列表接口，
否则每次轮询都会打一遍 checkpointer。所以单独开只读端点，由前端按需调用。
"""
from __future__ import annotations

import asyncio
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from src.api.ratelimit import rate_limit
from src.db import repo
from src.identity.namespace import make_thread_id
from src.observe.logging_setup import get_logger
from src.resume import config as rcfg
from src.resume import reaper, runner, store
from src.resume.guard import risk_note
from src.resume.state import describe_state

logger = get_logger(__name__)
router = APIRouter(tags=["resume"])

# 在途的人工续跑（防止同一任务被连点两次派发两次）
_manual_inflight: Dict[str, asyncio.Future] = {}

# 跟 repo 的权威定义走，不要在这里另抄一份（两处漂移会导致守卫失效）
_TERMINAL = repo.TERMINAL_STATUS


class ResumeIn(BaseModel):
    # 二次确认。默认 False，强制调用方表态 —— 续跑可能重放副作用，
    # 不能因为"没传字段"就默默执行
    confirm: bool = False
    # 同步等待结果（仅调试/脚本用，HTTP 客户端要自己设足够长的超时）
    wait: bool = False


def _owned_task(task_id: str, user: Dict[str, Any]) -> Dict[str, Any]:
    try:
        return repo.get_task_for(user["id"], task_id)
    except (repo.NotFound, repo.Forbidden):
        # 越权与不存在统一 404：不泄漏"这个任务存在"这一信息
        raise HTTPException(status.HTTP_404_NOT_FOUND, "任务不存在")


async def _bg(task_id: str, row: Dict[str, Any]) -> None:
    """后台跑人工续跑。异常必须在这里收口，否则会成为"任务没人管"的静默失败。"""
    try:
        # 阶段3：非 eager 走 worker（派发即返回），eager 内联执行
        from src.resume.runner import resume_task, schedule_resume
        sched = schedule_resume(row, manual=True)
        if sched.get("mode") == "inline":
            await resume_task(row, manual=True)
    except Exception as e:                        # noqa: BLE001
        logger.error(f"[resume] 人工续跑异常 task={task_id}: {type(e).__name__}: {e}")
        try:
            store.release(task_id, "failure", error=f"人工续跑异常：{e}")
        except Exception:                         # noqa: BLE001
            pass
    finally:
        _manual_inflight.pop(task_id, None)


@router.get("/resume/state/{task_id}")
async def resume_state(task_id: str, user: Dict = Depends(rate_limit)):
    """探测：能不能续、续到哪、已经生成了多少、有没有写工具、是否在等 interrupt。"""
    row = _owned_task(task_id, user)
    thread_id = make_thread_id(row["user_id"], row["session_id"])
    st = await describe_state(row.get("tier") or "auto", thread_id)

    if st.pending_interrupt:
        hint = "任务停在 interrupt 等人工确认，请用 POST /v1/tasks/{id}/resume"
    elif st.resumable:
        hint = "该任务可续跑"
    else:
        hint = f"不可续跑：{st.reason}"

    return {
        "task_id": task_id,
        "status": row["status"],
        "thread_id": thread_id,
        "attempts": store.count(task_id),
        "inflight": task_id in _manual_inflight,
        "state": st.to_dict(),
        "hint": hint,
    }


@router.post("/resume/tasks/{task_id}")
async def manual_resume(task_id: str, body: ResumeIn,
                        user: Dict = Depends(rate_limit)):
    """人工触发续跑。

    允许的状态：stalled / running（人工可以纠正"被误判"与"上次续跑又崩了"）。
    不允许：success / failure / revoked —— 已完成或已放弃的任务再续没有意义。
    """
    row = _owned_task(task_id, user)

    if row["status"] in _TERMINAL:
        raise HTTPException(status.HTTP_409_CONFLICT,
                            f"任务已是终态 {row['status']}，不支持续跑")

    if task_id in _manual_inflight:
        return JSONResponse(status_code=status.HTTP_202_ACCEPTED, content={
            "ok": True, "task_id": task_id, "already_running": True,
            "hint": "该任务已有人工续跑在执行中，请轮询 /v1/tasks/{id}",
        })

    # 未确认时只返回探测结果与风险，不执行 —— 续跑不是幂等操作
    if not body.confirm:
        thread_id = make_thread_id(row["user_id"], row["session_id"])
        st = await describe_state(row.get("tier") or "auto", thread_id)
        return JSONResponse(status_code=status.HTTP_409_CONFLICT, content={
            "ok": False,
            "reason": "需要 confirm=true 才会执行续跑",
            "state": st.to_dict(),
            "risk": risk_note(st, store.count(task_id)),
        })

    if body.wait:
        # 同步模式：等跑完再返回。仅供脚本/测试，HTTP 客户端自己要把超时设够
        try:
            res = await runner.resume_task(row, manual=True)
        except Exception as e:                    # noqa: BLE001
            raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR,
                                f"续跑失败：{type(e).__name__}: {e}")
        if not res.get("ok"):
            return JSONResponse(status_code=status.HTTP_409_CONFLICT, content=res)
        return res

    # 默认：异步派发，立即返回。避免 125s 的请求被网关/浏览器掐断
    _manual_inflight[task_id] = asyncio.ensure_future(_bg(task_id, row))
    logger.info(f"[resume] 人工续跑已派发 task={task_id}")
    return JSONResponse(status_code=status.HTTP_202_ACCEPTED, content={
        "ok": True, "task_id": task_id, "dispatched": True,
        "hint": "已派发，请轮询 GET /v1/tasks/{id}；续跑历史见 /v1/resume/attempts/{id}",
    })


@router.get("/resume/attempts/{task_id}")
async def attempts(task_id: str, user: Dict = Depends(rate_limit)):
    """续跑历史。用来回答"这个任务被救了几次、每次结果如何"。"""
    _owned_task(task_id, user)
    return {"task_id": task_id, "attempts": store.history(task_id),
            "counters": store.snapshot_counters(task_id)}


@router.get("/resume/stats")
async def stats(user: Dict = Depends(rate_limit)):
    """回收器运行状况。

    🔴 续跑成功率要基于 resumed / rerun / failed 三个数**分开**算：
    `resumed / (resumed + failed)` 才是续跑成功率；把 rerun 算进去数字就假了
    （rerun 是"重新跑一遍"，不是"接着跑"）。
    """
    return reaper.stats()


@router.post("/resume/sweep")
async def sweep(user: Dict = Depends(rate_limit)):
    """手动扫一轮。

    默认只派发不等结果（reaper 关闭时用来手动救一次）。
    传 `?wait=true` 会等所有续跑跑完 —— 仅测试用，可能几十秒到两分钟。

    🔴 注意这会处理**所有用户**的停滞任务，不只是调用者的。
    单机自用没问题；多租户上线前必须限制成管理员权限（见 README 的遗留项）。
    """
    stat = await reaper.sweep_once()
    return {"ok": True, "dispatch": stat, "stats": reaper.stats()}
