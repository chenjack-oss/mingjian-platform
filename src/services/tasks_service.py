# -*- coding: utf-8 -*-
"""异步任务服务（服务层拆分第四刀）：任务异常映射 + 取消/续跑审计。

从 `src/api/server.py` 迁出：
  - 任务不存在与越权统一 404「任务不存在」（不泄露存在性）；
  - 重跑只允许 stalled / failure，续跑只允许 interrupted —— 否则 409（ConflictError）；
  - 取消在 already_finished / eager_mode 时 409（「没撤回来」不能返回 200）；
  - 取消/续跑成功写 `task_cancel` / `task_resume` 审计。
实际派发仍由 `src.tasks.dispatch` 负责，这里只做领域口径与审计。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from src.db import repo
from src.governance import content as content_gate
from src.services.errors import ConflictError, NotFoundError
from src.tasks import dispatch as tasks


async def gate_result(user_id: str, row: Dict[str, Any]) -> Dict[str, Any]:
    """D8-9 补口：任务结果重放（读取历史 result）过输出闸门。

    写入时 service.send_message 已过输出闸门，但策略可能已收紧（mask→block / 新增词表），
    或结果产生于闸门上线之前 —— 每次重放/读取都按**当前策略**重判（与缓存命中重判同口径）：
    `mask` 改写返回内容、`block` 换成固定拦截文案，并在 `meta.safety.output` 留摘要（不含原文）。
    只改返回的副本，**不动库里的原始 result**（策略放宽后仍可再次查看）。
    """
    res_obj = row.get("result")
    if not isinstance(res_obj, dict):
        return row
    content = res_obj.get("content")
    if not isinstance(content, str) or not content.strip():
        return row
    gate = await content_gate.gate_output(content, user_id=user_id,
                                          session_id=row.get("session_id") or "")
    if gate.action == "pass":
        return row
    new_result = dict(res_obj)
    new_result["content"] = (content_gate.BLOCKED_OUTPUT_TEXT
                             if gate.action == "block" else gate.text)
    meta = dict(res_obj.get("meta") or {})
    safety = dict(meta.get("safety") or {})
    safety["output"] = gate.to_meta()
    meta["safety"] = safety
    new_result["meta"] = meta
    new_row = dict(row)
    new_row["result"] = new_result
    return new_row


async def get_task(user_id: str, task_id: str) -> Dict[str, Any]:
    """取任务行（含 result，重放过输出闸门）。不存在/越权 → 404 任务不存在。"""
    try:
        row = tasks.get(user_id, task_id)
    except (repo.NotFound, repo.Forbidden):
        raise NotFoundError("任务不存在")
    return await gate_result(user_id, row)


async def retry_task(user_id: str, task_id: str) -> Dict[str, Any]:
    """重跑 stalled / failure 任务。状态不允许 → 409。"""
    try:
        ok, row = await tasks.retry(user_id, task_id)
    except (repo.NotFound, repo.Forbidden):
        raise NotFoundError("任务不存在")
    if not ok:
        raise ConflictError(f"当前状态 {row['status']} 不支持重跑（仅 stalled/failure 可重跑）")
    return await gate_result(user_id, row)


def cancel_task(user_id: str, task_id: str) -> Dict[str, Any]:
    """取消任务；已结束/eager 模式无法取消 → 409；成功写 task_cancel 审计。"""
    try:
        res = tasks.cancel(user_id, task_id)
    except (repo.NotFound, repo.Forbidden):
        raise NotFoundError("任务不存在")
    if not res["ok"] and res["reason"] in ("already_finished", "eager_mode"):
        # 409 而不是 200：客户端需要知道"我没撤回来"，否则会以为已经停了
        raise ConflictError(f"任务无法取消（{res['reason']}），当前状态 {res['status']}")
    repo.add_audit(user_id, "task_cancel", target=task_id)
    return {"status": res["status"], "task_id": task_id}


async def resume_task(user_id: str, task_id: str, confirmed: bool = True,
                      plan: Optional[List[str]] = None) -> Dict[str, Any]:
    """从 interrupt 断点续跑 interrupted 任务；状态不允许 → 409；写 task_resume 审计。"""
    confirmation = {"confirmed": confirmed, "plan": plan or []}
    try:
        ok, row = await tasks.resume(user_id, task_id, confirmation)
    except (repo.NotFound, repo.Forbidden):
        raise NotFoundError("任务不存在")
    if not ok:
        raise ConflictError(f"当前状态 {row['status']} 不支持续跑（仅 interrupted 可续跑）")
    repo.add_audit(user_id, "task_resume", target=task_id,
                   detail=f"confirmed={confirmed}, plan_count={len(plan or [])}")
    return await gate_result(user_id, row)
