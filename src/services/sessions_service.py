# -*- coding: utf-8 -*-
"""会话 / 消息 / 反馈服务（服务层拆分第三刀）：路由只做 HTTP，归属校验与域规则在这里。

从 `src/api/server.py` 迁出：
  - 会话 CRUD（创建 / 列表 / 详情 / 更新）与归属校验（404 会话不存在 / 403 无权访问该会话）；
  - 消息重放准备（取 user 消息、编辑正文、截断旧回答与后续轮次）——
    **顺序红线**：调用方必须先在服务外完成档位/模型/输入闸门校验，再调 `apply_replay`，
    否则一条会被拦截的输入会先把历史回答删掉再报错；
  - 反馈 submit / list（rating 校验、评论裁剪、管理员视图）。

越权口径与组织域一致：非本人资源按「不存在/无权」映射为 ServiceError 子类，
由 API 层 `@app.exception_handler(ServiceError)` 统一翻译成 JSON `{"detail": ...}`。
"""
from __future__ import annotations

from typing import Any, Dict, Optional

from src.db import repo
from src.governance import content as content_gate
from src.identity.namespace import make_thread_id
from src.routing.tiers import ALL_TIERS, AUTO
from src.services.common import serialize_row, serialize_rows
from src.services.errors import BadRequestError, ForbiddenError, NotFoundError


# ---------------------------------------------------------------------------
# 会话
# ---------------------------------------------------------------------------
def require_session(user_id: str, session_id: str) -> Dict[str, Any]:
    """取会话并校验归属：不存在 → 404 会话不存在；非本人 → 403 无权访问该会话。"""
    try:
        return repo.get_session(user_id, session_id)
    except repo.NotFound:
        raise NotFoundError("会话不存在")
    except repo.Forbidden:
        raise ForbiddenError("无权访问该会话")


# 2026-12-27 审查（第五十三轮）：会话写接口输入边界
#  - title 与 sessions.title 的 String(256) 对齐：SQLite 不拦超长，Postgres 会 DataError → 500；
#  - status 只允许 active / archived；
#  - preferred_tier 与 create_session 同口径（此前 PATCH 完全不校验，能写进任意字符串）。
TITLE_MAX_LEN = 256
SESSION_STATUSES = ("active", "archived")


def _normalize_title(title: Optional[str], *, allow_default: bool) -> str:
    """裁剪首尾空白；空白标题创建时回落默认、更新时 400；超长 400（不落库）。"""
    t = (title or "").strip()
    if not t:
        if allow_default:
            return "新对话"
        raise BadRequestError("标题不能为空")
    if len(t) > TITLE_MAX_LEN:
        raise BadRequestError(f"标题过长：最多 {TITLE_MAX_LEN} 个字符")
    return t


def _validate_preferred_tier(preferred_tier: str) -> str:
    if preferred_tier not in [AUTO, *ALL_TIERS]:
        raise BadRequestError(f"preferred_tier 必须是 auto 或 {ALL_TIERS}")
    return preferred_tier


def create_session(user_id: str, title: str, preferred_tier: str) -> Dict[str, Any]:
    """新建会话（创建者即 owner）。preferred_tier 必须是 auto 或四档之一。"""
    preferred_tier = _validate_preferred_tier(preferred_tier)
    title = _normalize_title(title, allow_default=True)
    sess = repo.create_session(user_id, title, preferred_tier)
    return {"session": serialize_row(sess),
            "thread_id": make_thread_id(user_id, sess["id"])}


SESSION_LIST_LIMIT_DEFAULT = 200
SESSION_LIST_LIMIT_MAX = 500


def list_sessions(user_id: str, status_filter: Optional[str] = None,
                  limit: int = SESSION_LIST_LIMIT_DEFAULT) -> Dict[str, Any]:
    """当前用户会话列表（新→旧，limit 收敛 1~500）；status_filter 为空则返回全部状态。"""
    safe = max(1, min(int(limit), SESSION_LIST_LIMIT_MAX))
    return {"sessions": serialize_rows(repo.list_sessions(user_id, status_filter, limit=safe))}


def get_session_detail(user_id: str, session_id: str) -> Dict[str, Any]:
    """会话详情 + 消息列表 + thread_id（GET /v1/sessions/{id} 与 resume 共用）。"""
    try:
        sess = repo.get_session(user_id, session_id)
        msgs = repo.list_messages(user_id, session_id)
    except repo.NotFound:
        raise NotFoundError("会话不存在")
    except repo.Forbidden:
        raise ForbiddenError("无权访问该会话")
    return {"session": serialize_row(sess), "messages": serialize_rows(msgs),
            "thread_id": make_thread_id(user_id, session_id)}


def update_session(user_id: str, session_id: str, fields: Dict[str, Any]) -> Dict[str, Any]:
    """部分更新会话（title / status / preferred_tier）；未传/None 字段不动。

    2026-12-27：写前统一校验（空标题 / 超长标题 / 非法 status / 非法 preferred_tier → 400），
    校验失败不落库；归属校验仍由 repo.update_session（空 patch 也会过 get_session）。
    """
    patch: Dict[str, Any] = {}
    if fields.get("title") is not None:
        patch["title"] = _normalize_title(fields["title"], allow_default=False)
    if fields.get("status") is not None:
        status = str(fields["status"]).strip().lower()
        if status not in SESSION_STATUSES:
            raise BadRequestError(f"status 只能是 {' / '.join(SESSION_STATUSES)}")
        patch["status"] = status
    if fields.get("preferred_tier") is not None:
        patch["preferred_tier"] = _validate_preferred_tier(str(fields["preferred_tier"]))
    try:
        sess = repo.update_session(user_id, session_id, **patch)
    except repo.NotFound:
        raise NotFoundError("会话不存在")
    except repo.Forbidden:
        raise ForbiddenError("无权访问该会话")
    return {"session": serialize_row(sess)}


# ---------------------------------------------------------------------------
# 消息（重新生成 / 编辑重问）
# ---------------------------------------------------------------------------
def get_user_message(user_id: str, message_id: int) -> Dict[str, Any]:
    try:
        return repo.get_message(user_id, message_id)
    except repo.NotFound:
        raise NotFoundError("消息不存在")
    except repo.Forbidden:
        raise ForbiddenError("无权操作该消息")


def resolve_replay(user_id: str, session_id: str, replay_id: int,
                   is_edit: bool, new_content: Optional[str]) -> tuple:
    """解析重新生成 / 编辑重问的目标消息。

    返回 (query, edit_content)：edit_content 为 None 表示重新生成（不改原消息正文），
    否则是需要写回消息表的编辑后正文（后续可被输入闸门脱敏覆盖）。
    """
    msg = get_user_message(user_id, replay_id)
    if msg["session_id"] != session_id:
        raise NotFoundError("消息不存在")
    if msg["role"] != "user":
        raise BadRequestError("只能对用户消息重新生成或编辑重问")
    if is_edit:
        query = (new_content or "").strip()
        if not query:
            raise BadRequestError("编辑重问需要提供新的 content")
        return query, query
    query = (msg.get("content") or "").strip()
    if not query:
        raise BadRequestError("原消息内容为空，无法重新生成")
    return query, None


def apply_replay(user_id: str, session_id: str, replay_id: int,
                 edit_content: Optional[str] = None) -> None:
    """重新生成 / 编辑重问的落库变更：可选编辑正文 + 截断旧回答与后续轮次。

    🔴 调用方必须已完成全部校验（档位 / 模型 / 输入闸门）再调这里 ——
    校验失败或被闸门拦截时不能先把历史回答删了再报错。
    """
    try:
        if edit_content is not None:
            repo.update_message_content(user_id, replay_id, edit_content)
        repo.delete_messages_after(user_id, session_id, replay_id)
    except (repo.NotFound, repo.Forbidden) as e:
        raise NotFoundError("消息不存在") from e
    except ValueError as e:
        raise BadRequestError(str(e)) from e


# ---------------------------------------------------------------------------
# 反馈（在线闭环）：用户对 assistant 消息的 👍 / 👎
# ---------------------------------------------------------------------------
async def add_feedback(user_id: str, message_id: int, rating: int,
                       comment: str = "", reason_tag: str = "") -> Dict[str, Any]:
    """新建或更新对某条消息的反馈（同用户同消息只留一条）。

    D8-9 补口：`comment` / `reason_tag` 提交前过输入闸门（与聊天入口同口径，
    含外部审核）—— mask 落库脱敏后的文本；block → 400（文案不包含原文/命中词）。
    """
    if rating not in (1, -1):
        raise BadRequestError("rating 必须是 1 或 -1")
    gated: Dict[str, str] = {}
    for field, raw in (("comment", (comment or "").strip()),
                       ("reason_tag", (reason_tag or "").strip())):
        res = await content_gate.gate_input(raw, user_id=user_id)
        if res.action == "block":
            raise BadRequestError(content_gate.block_message("input", res, label="反馈备注"))
        gated[field] = res.text if res.action == "mask" else raw
    try:
        fb = repo.add_feedback(user_id, message_id, rating,
                               gated["comment"], gated["reason_tag"])
    except repo.NotFound:
        raise NotFoundError("消息不存在")
    except repo.Forbidden:
        raise ForbiddenError("无权评价该消息")
    except ValueError as e:
        raise BadRequestError(str(e))
    return {"feedback": fb}


def list_feedback(limit: int = 100, rating: Optional[int] = None) -> Dict[str, Any]:
    """管理侧反馈列表（新→旧）；limit 收敛到 1~500，rating 只认 1 / -1。"""
    if rating not in (None, 1, -1):
        raise BadRequestError("rating 只能是 1 / -1")
    rows = repo.list_feedback(limit=min(max(limit, 1), 500), rating=rating)
    return {"count": len(rows), "feedback": rows}
