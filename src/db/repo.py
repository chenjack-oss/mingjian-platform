"""
数据访问层

两条硬规则（这是多用户隔离的最后一道防线）：
1. **所有查询必须带 user_id 条件**。本文件不提供任何"只按 session_id 查"的方法，
   从 API 上杜绝了"换个 id 就能看别人数据"的可能。
2. **越权必须抛异常，不能返回 None 了事**。返回 None 时调用方容易写成
   `if not row: return {"error": "not found"}`，于是"不存在"和"无权访问"混为一谈，
   反而泄漏了"该资源存在"这一信息。
"""

from __future__ import annotations

import datetime as dt
import json
import time
from typing import Any, Dict, List, Optional

import sqlalchemy as sa

from src.db import engine as db
from src.db.engine import (app_keys, apps, audit, departments, documents, entities,
                           feedback, files, memories, memory_entities, memory_extracts,
                           messages, org_members, orgs, sessions, tasks, usage, users)
from src.identity import keys
from src.config import settings
from src import context


class NotFound(Exception):
    pass


class Forbidden(Exception):
    pass


class Conflict(Exception):
    """状态冲突（与当前归属/已有记录冲突，服务层翻译为 409）。"""
    pass


# ---------------------------------------------------------------------------
# 用户
# ---------------------------------------------------------------------------
def create_user(name: str, role: str = "user",
                expires_in_days: Optional[int] = None) -> Dict[str, Any]:
    """
    创建用户并返回 (user, 明文 API Key)。

    明文 Key 只在此处返回一次，之后只剩哈希 —— 调用方（CLI / 管理接口）
    必须立刻展示给用户，不要写进日志。

    :param expires_in_days: Key 有效天数。None 走默认（settings.key_ttl_days，180 天），
        0 表示永久有效，正数按指定天数。
    """
    uid = keys.new_id("user")
    plain = keys.new_api_key()
    db.execute(users.insert().values(
        id=uid,
        name=name or uid,
        api_key_hash=keys.hash_key(plain),
        api_key_prefix=keys.key_prefix(plain),
        role=role,
        status="active",
        expires_at=_expiry(_resolve_ttl(expires_in_days)),
    ))
    return {"user": get_user_by_id(uid), "api_key": plain}


def _resolve_ttl(expires_in_days: Optional[int]) -> Optional[int]:
    """把 None 解析成默认 TTL，0 解析成永久（None）。"""
    if expires_in_days is None:
        return settings.key_ttl_days or None   # 0 也当永久
    return expires_in_days or None             # 显式 0 = 永久


def _expiry(expires_in_days: Optional[int]) -> Optional[dt.datetime]:
    if not expires_in_days:
        return None
    return dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=expires_in_days)


def get_user_by_id(user_id: str) -> Optional[Dict[str, Any]]:
    return db.fetch_one(users.select().where(users.c.id == user_id))


def get_user_by_key(plain: str) -> Optional[Dict[str, Any]]:
    """按明文 API Key 找用户。只对 active 且未过期的用户生效。

    同时匹配两类 key：
    1. 当前主 key（api_key_hash），受 expires_at 约束；
    2. 宽限期内的旧 key（prev_key_hash），受 prev_key_expires_at 约束 ——
       rotate 后旧 key 不会立刻 401，给客户端一个切换窗口。
    """
    if not plain:
        return None
    now = dt.datetime.now(dt.timezone.utc)
    h = keys.hash_key(plain)
    return db.fetch_one(
        users.select().where(
            (users.c.status == "active")
            & (
                ((users.c.api_key_hash == h)
                 & ((users.c.expires_at.is_(None)) | (users.c.expires_at > now)))
                | ((users.c.prev_key_hash == h)
                   & (users.c.prev_key_expires_at.is_not(None))
                   & (users.c.prev_key_expires_at > now))
            )
        )
    )


def list_users() -> List[Dict[str, Any]]:
    return db.fetch_all(users.select().order_by(users.c.created_at.desc()))


USER_ROLES = ("employee", "manager", "hr", "admin")
USER_STATUSES = ("active", "disabled")


def set_user_status(user_id: str, status: str) -> None:
    db.execute(users.update().where(users.c.id == user_id).values(status=status))


def update_user(user_id: str, fields: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """按字段更新用户（管理后台用）。只写调用方传入且已校验过的字段。

    为什么不让调用方直接拼 SQL：角色/状态/密级/部门这四类字段同时是鉴权输入
    （ABAC 密级、Tool Gateway 角色白名单、get_user_by_key 的 active 判定），
    变更入口必须唯一，才能保证「改完立刻生效、且每条变更都有审计」。
    """
    allowed = {"name", "role", "status", "dept_id", "secret_clearance",
               # 租户配额 P7：个人每日配额覆盖（NULL=继承平台默认，0=不限制）
               "quota_messages_per_day", "quota_searches_per_day"}
    values = {k: v for k, v in (fields or {}).items() if k in allowed}
    if not values:
        return get_user_by_id(user_id)
    db.execute(users.update().where(users.c.id == user_id).values(**values))
    return get_user_by_id(user_id)


def count_active_admins() -> int:
    """活跃管理员数：防止管理后台把最后一个可用管理员停用/降级后锁死系统。"""
    rows = db.fetch_all(users.select().where(
        (users.c.role == "admin") & (users.c.status == "active")))
    return len(rows)


def any_active_admin_id() -> Optional[str]:
    """取一个活跃管理员 id（管理员令牌操作落审计时作为 actor；没有则 None）。

    audit.user_id 有外键约束，不能填 "admin" 这种自由基；管理员令牌是无用户的
    共享凭据，落审计时归到当时存在的管理员账号上并在 detail 注明 by=admin。
    """
    row = db.fetch_one(users.select()
                       .where((users.c.role == "admin") & (users.c.status == "active"))
                       .order_by(users.c.created_at.asc()).limit(1))
    return row["id"] if row else None


def rotate_api_key(user_id: str, expires_in_days: Optional[int] = None,
                   grace_hours: Optional[int] = None) -> str:
    """轮换 API Key。

    旧 key 不立即失效，而是进入宽限期（grace_hours，默认 settings.key_grace_hours=24h）：
    把它挪到 prev_key_hash，并记 prev_key_expires_at。宽限期内新旧 key 都能用，
    之后旧 key 自动失效 —— 避免"轮换瞬间正在用旧 key 的客户端全部 401"。

    :param grace_hours: 宽限小时数，0 表示旧 key 立即失效，None 走默认。
    """
    plain = keys.new_api_key()
    now = dt.datetime.now(dt.timezone.utc)
    grace = settings.key_grace_hours if grace_hours is None else grace_hours

    # 读旧 key 哈希，挪到 prev_key_hash
    old = get_user_by_id(user_id)
    prev_hash = old["api_key_hash"] if old else None
    prev_expiry = (now + dt.timedelta(hours=grace)) if (grace and prev_hash) else None

    db.execute(users.update().where(users.c.id == user_id).values(
        api_key_hash=keys.hash_key(plain),
        api_key_prefix=keys.key_prefix(plain),
        expires_at=_expiry(_resolve_ttl(expires_in_days)),
        prev_key_hash=prev_hash,
        prev_key_expires_at=prev_expiry,
    ))
    return plain


# ---------------------------------------------------------------------------
# 会话
# ---------------------------------------------------------------------------
def create_session(user_id: str, title: str = "新对话",
                   preferred_tier: str = "auto") -> Dict[str, Any]:
    sid = keys.new_id("session")
    db.execute(sessions.insert().values(
        id=sid, user_id=user_id, title=title or "新对话",
        preferred_tier=preferred_tier, status="active",
    ))
    return get_session(user_id, sid)


def get_session(user_id: str, session_id: str) -> Dict[str, Any]:
    row = db.fetch_one(sessions.select().where(sessions.c.id == session_id))
    if row is None:
        raise NotFound(f"会话不存在: {session_id}")
    if row["user_id"] != user_id:
        raise Forbidden(f"无权访问会话: {session_id}")
    return row


def list_sessions(user_id: str, status: Optional[str] = "active",
                  limit: Optional[int] = None) -> List[Dict[str, Any]]:
    stmt = sessions.select().where(sessions.c.user_id == user_id)
    if status:
        stmt = stmt.where(sessions.c.status == status)
    stmt = stmt.order_by(sessions.c.updated_at.desc())
    if limit is not None:
        stmt = stmt.limit(max(1, int(limit)))
    return db.fetch_all(stmt)


def update_session(user_id: str, session_id: str, **fields) -> Dict[str, Any]:
    allowed = {"title", "status", "preferred_tier"}
    patch = {k: v for k, v in fields.items() if k in allowed and v is not None}
    if not patch:
        return get_session(user_id, session_id)
    get_session(user_id, session_id)  # 先做归属校验，防止改到别人的会话
    patch["updated_at"] = sa.func.now()
    db.execute(sessions.update().where(sessions.c.id == session_id).values(**patch))
    return get_session(user_id, session_id)


def delete_session(user_id: str, session_id: str) -> Dict[str, int]:
    """删除会话并级联清理全部派生数据（返回各类删除条数，供审计留痕）。

    顺序与数据治理（2026-12-17）：
      ① feedback 引用 messages.id（Postgres 外键）→ 必须先删，否则删消息 FK violation；
      ② messages / files / tasks 引用 sessions.id → 先于会话删除；
      ③ 记忆派生：source_session=本会话的 memories + memory_entities 关联 +
         memory_extracts 进度 —— 会话删了但提炼出的「事实」还在被召回 = 隐私泄漏；
      ④ sessions 本身。
    SQLite 默认不启用外键级联，SQLite/Postgres 都靠这里的显式顺序保证一致。
    磁盘文件/产物目录由服务层（data_service）负责清理。
    """
    get_session(user_id, session_id)
    msg_ids = [r["id"] for r in db.fetch_all(
        messages.select().where(messages.c.session_id == session_id))]
    fb_deleted = 0
    if msg_ids:
        res = db.execute(feedback.delete().where(
            sa.or_(feedback.c.session_id == session_id,
                   feedback.c.message_id.in_(msg_ids))))
        fb_deleted = int(res.rowcount or 0)
    else:
        res = db.execute(feedback.delete().where(feedback.c.session_id == session_id))
        fb_deleted = int(res.rowcount or 0)
    res = db.execute(messages.delete().where(messages.c.session_id == session_id))
    msg_deleted = int(res.rowcount or 0)
    res = db.execute(files.delete().where(files.c.session_id == session_id))
    file_deleted = int(res.rowcount or 0)
    res = db.execute(tasks.delete().where(tasks.c.session_id == session_id))
    task_deleted = int(res.rowcount or 0)

    mem_ids = [r["id"] for r in db.fetch_all(
        memories.select().where(memories.c.source_session == session_id))]
    if mem_ids:
        db.execute(memory_entities.delete().where(memory_entities.c.memory_id.in_(mem_ids)))
        db.execute(memories.delete().where(memories.c.id.in_(mem_ids)))
    res = db.execute(memory_extracts.delete().where(
        memory_extracts.c.session_id == session_id))
    extract_deleted = int(res.rowcount or 0)
    # 派生记忆删掉后，不再被任何记忆引用的实体一并清理（实体名也是可识别信息）
    entity_deleted = _prune_orphan_entities(user_id)

    db.execute(sessions.delete().where(sessions.c.id == session_id))
    return {"messages": msg_deleted, "files": file_deleted, "feedback": fb_deleted,
            "tasks": task_deleted, "memories": len(mem_ids),
            "memory_extracts": extract_deleted, "entities": entity_deleted}


def touch_session(session_id: str) -> None:
    db.execute(sessions.update().where(sessions.c.id == session_id)
               .values(updated_at=sa.func.now()))


# ---------------------------------------------------------------------------
# 消息
# ---------------------------------------------------------------------------
def add_message(session_id: str, user_id: str, role: str, content: str,
                tier: str = "", meta: Optional[Dict[str, Any]] = None) -> int:
    res = db.execute(messages.insert().values(
        session_id=session_id, user_id=user_id, role=role,
        content=content or "", tier=tier, meta=meta or {},
    ))
    # SQLAlchemy Core 的 insert 拿不到 returning 的主键（方言差异），用 max(id) 兜底
    row = db.fetch_one(sa.select(sa.func.max(messages.c.id)).where(messages.c.session_id == session_id))
    return int(row[list(row.keys())[0]] or 0) if row else 0


def list_messages(user_id: str, session_id: str, limit: int = 200) -> List[Dict[str, Any]]:
    get_session(user_id, session_id)
    rows = db.fetch_all(
        messages.select().where(messages.c.session_id == session_id)
        .order_by(messages.c.id.asc())
    )
    return rows[-limit:] if limit else rows


def update_message_content(user_id: str, message_id: int, content: str) -> Dict[str, Any]:
    """编辑重问：只允许改本人某条 user 消息的正文（assistant 消息不可改写）。"""
    msg = get_message(user_id, message_id)
    if msg["role"] != "user":
        raise ValueError("只能编辑用户消息")
    db.execute(messages.update().where(messages.c.id == message_id)
               .values(content=content or ""))
    return get_message(user_id, message_id)


def mark_message_artifacts_deleted(user_id: str, session_id: str,
                                    names: Any) -> int:
    """把本会话历史消息 `meta.artifacts` 中指向已删除产物的引用标记为 `deleted=True`。

    2026-12-25 审查（第五十一轮）：产物可单独删除后，历史消息卡片仍指向磁盘上已不存在
    的文件 —— 再点下载必 404，用户也看不出该文档已删。这里只**追加** `deleted: True`
    标记（不改正文、不删旧条目，保留可追溯），只动本会话的消息。
    返回被更新的消息条数（幂等：已标记过的不重复写库）。
    """
    want = {str(n) for n in (names or []) if n}
    if not want:
        return 0
    get_session(user_id, session_id)
    rows = db.fetch_all(
        messages.select().where(messages.c.session_id == session_id))
    updated = 0
    for r in rows:
        meta = r.get("meta")
        if isinstance(meta, str):
            try:
                meta = json.loads(meta)
            except (ValueError, TypeError):
                continue
        if not isinstance(meta, dict):
            continue
        arts = meta.get("artifacts")
        if not isinstance(arts, list):
            continue
        changed = False
        new_arts = []
        for a in arts:
            if isinstance(a, dict):
                an = a.get("name") or a.get("filename")
                if an in want and not a.get("deleted"):
                    a = {**a, "deleted": True}
                    changed = True
            new_arts.append(a)
        if changed:
            meta = {**meta, "artifacts": new_arts}
            db.execute(messages.update().where(messages.c.id == r["id"])
                       .values(meta=meta))
            updated += 1
    return updated


def list_referenced_artifact_names(user_id: str, session_id: str) -> List[str]:
    """收集本会话历史消息 `meta.artifacts` 里引用过（且尚未标记 deleted）的产物名。

    用于列表接口的幂等对账：历史上已删除/丢失但未标记的旧引用也一并补标。
    """
    get_session(user_id, session_id)
    rows = db.fetch_all(
        messages.select().where(messages.c.session_id == session_id))
    names: List[str] = []
    seen = set()
    for r in rows:
        meta = r.get("meta")
        if isinstance(meta, str):
            try:
                meta = json.loads(meta)
            except (ValueError, TypeError):
                continue
        if not isinstance(meta, dict):
            continue
        arts = meta.get("artifacts")
        if not isinstance(arts, list):
            continue
        for a in arts:
            if not isinstance(a, dict) or a.get("deleted"):
                continue
            an = a.get("name") or a.get("filename")
            if an and str(an) not in seen:
                seen.add(str(an))
                names.append(str(an))
    return names


def delete_messages_after(user_id: str, session_id: str, message_id: int) -> int:
    """删除会话里 id 大于 message_id 的消息（重新生成 / 编辑重问前清掉旧回答及后续轮次）。

    返回删除的消息条数。连带清理这些消息上的 feedback：Postgres 有外键约束，
    不先删子表会直接报 FK violation；SQLite 也不该留孤儿反馈。
    """
    msg = get_message(user_id, message_id)
    if msg["session_id"] != session_id:
        raise NotFound(f"消息不存在: {message_id}")
    rows = db.fetch_all(
        messages.select().where(messages.c.session_id == session_id,
                               messages.c.id > message_id))
    ids = [r["id"] for r in rows]
    if not ids:
        return 0
    db.execute(feedback.delete().where(feedback.c.message_id.in_(ids)))
    db.execute(messages.delete().where(messages.c.session_id == session_id,
                                       messages.c.id > message_id))
    return len(ids)


# ---------------------------------------------------------------------------
# 反馈（在线闭环 P0）：用户对 assistant 消息的 +1/-1 评价
# ---------------------------------------------------------------------------
def get_message(user_id: str, message_id: int) -> Dict[str, Any]:
    """按 id 取单条消息并校验归属（与 get_session 同口径：不存在 404 / 越权 403）。"""
    row = db.fetch_one(messages.select().where(messages.c.id == message_id))
    if row is None:
        raise NotFound(f"消息不存在: {message_id}")
    if str(row["user_id"]) != str(user_id):
        raise Forbidden(f"无权操作该消息: {message_id}")
    return row


def add_feedback(user_id: str, message_id: int, rating: int,
                 comment: str = "", reason_tag: str = "") -> Dict[str, Any]:
    """新建或更新反馈（同用户同消息只保留一条）。rating 只接受 +1 / -1。"""
    if rating not in (1, -1):
        raise ValueError("rating 必须是 1 或 -1")
    msg = get_message(user_id, message_id)
    existing = db.fetch_one(
        feedback.select().where(feedback.c.message_id == message_id,
                                feedback.c.user_id == user_id)
    )
    if existing:
        db.execute(feedback.update().where(feedback.c.id == existing["id"]).values(
            rating=rating, comment=comment or "", reason_tag=reason_tag or "",
            updated_at=sa.func.now(),
        ))
        fb_id = int(existing["id"])
    else:
        db.execute(feedback.insert().values(
            message_id=message_id, session_id=msg["session_id"], user_id=user_id,
            rating=rating, comment=comment or "", reason_tag=reason_tag or "",
        ))
        row = db.fetch_one(sa.select(sa.func.max(feedback.c.id)))
        fb_id = int(list(row.values())[0] or 0) if row else 0
    return {"id": fb_id, "message_id": message_id, "session_id": msg["session_id"],
            "user_id": user_id, "rating": rating, "comment": comment or "",
            "reason_tag": reason_tag or ""}


def list_feedback(limit: int = 100, rating: Optional[int] = None) -> List[Dict[str, Any]]:
    """管理侧列出反馈（新→旧）；rating 为空则不过滤。"""
    stmt = feedback.select()
    if rating in (1, -1):
        stmt = stmt.where(feedback.c.rating == rating)
    return db.fetch_all(stmt.order_by(feedback.c.id.desc()).limit(limit))


def list_feedback_for_user(user_id: str, limit: int = 500) -> List[Dict[str, Any]]:
    """某个用户自己的反馈（数据导出用），新→旧。"""
    return db.fetch_all(
        feedback.select().where(feedback.c.user_id == user_id)
        .order_by(feedback.c.id.desc()).limit(max(1, min(limit, 5000))))


def purge_user_data(user_id: str) -> Dict[str, int]:
    """清空用户的个人工作区数据（一键清空/数据治理，返回各类删除条数）。

    删除：会话/消息/反馈/上传文件记录/异步任务/个人记忆（scope=user）及其
    实体关联/记忆提取进度。**保留**：用户账号与 Key（仍可登录）、用量账本
    （计费/配额审计不可篡改）、审计日志（合规留痕）、组织与应用配置。
    外键顺序：feedback → messages → files → tasks → sessions。
    """
    sids = [r["id"] for r in db.fetch_all(
        sessions.select().where(sessions.c.user_id == user_id))]
    msg_ids = []
    if sids:
        msg_ids = [r["id"] for r in db.fetch_all(
            messages.select().where(messages.c.session_id.in_(sids)))]
    fb_deleted = 0
    if sids:
        cond = sa.or_(feedback.c.user_id == user_id,
                      feedback.c.session_id.in_(sids))
        if msg_ids:
            cond = sa.or_(cond, feedback.c.message_id.in_(msg_ids))
        fb_deleted = int(db.execute(feedback.delete().where(cond)).rowcount or 0)
    else:
        fb_deleted = int(db.execute(
            feedback.delete().where(feedback.c.user_id == user_id)).rowcount or 0)
    msg_deleted = int(db.execute(
        messages.delete().where(messages.c.user_id == user_id)).rowcount or 0)
    file_deleted = int(db.execute(
        files.delete().where(files.c.user_id == user_id)).rowcount or 0)
    task_deleted = int(db.execute(
        tasks.delete().where(tasks.c.user_id == user_id)).rowcount or 0)
    mem_ids = [r["id"] for r in db.fetch_all(
        memories.select().where(memories.c.owner_id == user_id,
                                memories.c.scope == "user"))]
    if mem_ids:
        db.execute(memory_entities.delete().where(
            memory_entities.c.memory_id.in_(mem_ids)))
        db.execute(memories.delete().where(memories.c.id.in_(mem_ids)))
    extract_deleted = 0
    if sids:
        extract_deleted = int(db.execute(
            memory_extracts.delete().where(memory_extracts.c.session_id.in_(sids))
        ).rowcount or 0)
    # 记忆清空后回收不再被引用的实体（此前 purge 后 entities 里仍残留人名/客户名）
    entity_deleted = _prune_orphan_entities(user_id)
    sess_deleted = int(db.execute(
        sessions.delete().where(sessions.c.user_id == user_id)).rowcount or 0)
    return {"sessions": sess_deleted, "messages": msg_deleted, "feedback": fb_deleted,
            "files": file_deleted, "tasks": task_deleted, "memories": len(mem_ids),
            "memory_extracts": extract_deleted, "entities": entity_deleted}


def recent_turns(user_id: str, session_id: str, turns: int,
                 msg_chars: int) -> List[Dict[str, str]]:
    """
    取最近 N 轮对话作为模型上下文。

    两个保护：
    - 只取最近 N 轮，避免长会话把 prompt 撑爆（这是 P1 的粗粒度做法，
      P2 会换成 SummarizationMiddleware 做真正的上下文压缩）
    - 单条超过 msg_chars 的做截断：旧报告动辄几千字，全量塞进去既费钱又稀释注意力
    """
    rows = list_messages(user_id, session_id, limit=turns * 2)
    out = []
    for r in rows:
        content = (r.get("content") or "").strip()
        if not content:
            continue
        if len(content) > msg_chars:
            content = content[:msg_chars] + " …（已截断）"
        out.append({"role": r["role"], "content": content})
    return out[-(turns * 2):]


def previous_turn(user_id: str, session_id: str) -> Dict[str, Any]:
    """取上一轮问答摘要：最近一条 assistant 消息的 meta.sources 及它之前的 user 提问。

    用于**多轮证据继承**：用户追问「那第二条呢」时，本轮预检索可能命中不了，
    需要沿用上一轮已经检索到的知识库证据（来源卡片 + 片段），而不是让模型凭空答。
    只返回必要字段（不返回整段回答正文，正文已经在 recent_turns 的历史里）。
    """
    try:
        rows = list_messages(user_id, session_id, limit=20)
    except Exception:  # noqa: BLE001 会话不存在/库异常时按"没有上一轮"处理
        return {}
    last_asst_idx = -1
    for i in range(len(rows) - 1, -1, -1):
        if rows[i].get("role") == "assistant":
            last_asst_idx = i
            break
    if last_asst_idx < 0:
        return {}
    meta = rows[last_asst_idx].get("meta") or {}
    if isinstance(meta, str):
        import json
        try:
            meta = json.loads(meta)
        except Exception:  # noqa: BLE001
            meta = {}
    if not isinstance(meta, dict):
        meta = {}
    sources = meta.get("sources") or (meta.get("evidence") or {}).get("sources") or []
    question = ""
    for j in range(last_asst_idx - 1, -1, -1):
        if rows[j].get("role") == "user":
            question = rows[j].get("content") or ""
            break
    return {"question": question, "sources": list(sources or [])}


# ---------------------------------------------------------------------------
# 文件
# ---------------------------------------------------------------------------
def add_file(user_id: str, session_id: str, filename: str,
             storage_path: str, size: int) -> Dict[str, Any]:
    fid = keys.new_id("file")
    db.execute(files.insert().values(
        id=fid, user_id=user_id, session_id=session_id,
        filename=filename, storage_path=storage_path, size=size,
    ))
    return db.fetch_one(files.select().where(files.c.id == fid))


def get_file(user_id: str, file_id: str) -> Dict[str, Any]:
    row = db.fetch_one(files.select().where(files.c.id == file_id))
    if row is None:
        raise NotFound(f"文件不存在: {file_id}")
    if row["user_id"] != user_id:
        raise Forbidden(f"无权访问文件: {file_id}")
    return row


def list_files(user_id: str, session_id: Optional[str] = None,
               limit: Optional[int] = None) -> List[Dict[str, Any]]:
    stmt = files.select().where(files.c.user_id == user_id)
    if session_id:
        stmt = stmt.where(files.c.session_id == session_id)
    stmt = stmt.order_by(files.c.created_at.desc())
    if limit is not None:
        stmt = stmt.limit(max(1, int(limit)))
    return db.fetch_all(stmt)


def user_storage_bytes(user_id: str) -> int:
    """当前用户 files 表记录占用总字节数（跨会话累计；用于存储配额判定）。"""
    row = db.fetch_one(
        sa.select(sa.func.coalesce(sa.func.sum(files.c.size), 0))
        .where(files.c.user_id == user_id)
    )
    if row is None:
        return 0
    return int(list(row.values())[0] or 0)


def delete_file(user_id: str, file_id: str) -> Dict[str, Any]:
    row = get_file(user_id, file_id)
    db.execute(files.delete().where(files.c.id == file_id))
    return row


# ---------------------------------------------------------------------------
# 用量
# ---------------------------------------------------------------------------
def add_usage(user_id: str, kind: str, amount: int = 1,
              session_id: Optional[str] = None, model: Optional[str] = None,
              org_id: Optional[str] = None, app_id: Optional[str] = None) -> None:
    """记一笔用量。写入时定性归属：org_id / app_id 为空则读请求级上下文。

    为什么 attributing 在写入时做（而不是统计时按组织成员反推）：
      ① 成员离组会改写历史归属（今天用爆的成员被移出，组织用量凭空变少）；
      ② 一人多组织时，反推无法区分这笔消耗发生在哪个租户上下文；
      ③ 应用（接入方）的用量/成本要能独立结算，归属同样必须在写入时定性。
    个人工作区（没有 X-Org-Id 支持）的调用 org_id 留 NULL；
    非应用 Key 发起的调用 app_id 留 NULL（个人配额只统计 app_id IS NULL 的行）。
    """
    if not org_id or not app_id:
        try:
            if not org_id:
                org_id = context.get_org_id() or None
            if not app_id:
                app_id = context.get_app_id() or None
        except Exception:        # noqa: BLE001 上下文异常不能影响记账主流程
            pass
    db.execute(usage.insert().values(
        user_id=user_id, session_id=session_id, kind=kind, amount=amount,
        model=model, org_id=org_id, app_id=app_id,
    ))


def ops_assistant_rows(since_dt: dt.datetime, user_id: Optional[str] = None) -> List[Dict[str, Any]]:
    """运营看板数据源：时间窗内 assistant 消息的 meta（可按用户过滤；None=全平台）。"""
    stmt = (sa.select(messages.c.id, messages.c.user_id, messages.c.tier,
                      messages.c.meta, messages.c.created_at)
            .where(messages.c.role == "assistant")
            .where(messages.c.created_at >= since_dt))
    if user_id:
        stmt = stmt.where(messages.c.user_id == user_id)
    return db.fetch_all(stmt.order_by(messages.c.id))


def ops_usage_rows(since_dt: dt.datetime, user_id: Optional[str] = None) -> List[Dict[str, Any]]:
    """时间窗内 usage 按 kind 汇总（可选按用户）。"""
    stmt = (sa.select(usage.c.kind, sa.func.sum(usage.c.amount).label("total"))
            .where(usage.c.created_at >= since_dt))
    if user_id:
        stmt = stmt.where(usage.c.user_id == user_id)
    return db.fetch_all(stmt.group_by(usage.c.kind))


def ops_feedback_summary(since_dt: dt.datetime, user_id: Optional[str] = None) -> Dict[str, int]:
    stmt = sa.select(feedback.c.rating, sa.func.count(feedback.c.id).label("n")) \
        .where(feedback.c.created_at >= since_dt)
    if user_id:
        stmt = stmt.where(feedback.c.user_id == user_id)
    rows = db.fetch_all(stmt.group_by(feedback.c.rating))
    out = {1: 0, -1: 0}
    for r in rows:
        out[int(r["rating"])] = int(r["n"] or 0)
    return out


def usage_summary(user_id: str) -> Dict[str, int]:
    rows = db.fetch_all(
        sa.select(usage.c.kind, sa.func.sum(usage.c.amount).label("total"))
        .where(usage.c.user_id == user_id).group_by(usage.c.kind)
    )
    return {r["kind"]: int(r["total"] or 0) for r in rows}


def _utc_day_start() -> dt.datetime:
    """UTC 日界（今日 00:00:00Z）。个人配额与租户配额共用同一把尺，避免两套边界。"""
    return dt.datetime.now(dt.timezone.utc).replace(
        hour=0, minute=0, second=0, microsecond=0)


def usage_today(user_id: str, kinds: tuple) -> Dict[str, int]:
    """今日（UTC 日界）某几类用量的合计，用于配额硬限流。

    为什么按 UTC 日界而不是本地时区：服务器可能跨时区部署，
    本地"今天"的边界在不同机器上不一致会导致配额判定飘忽。
    UTC 日界是唯一全局一致、可复现的切分点。
    返回 {kind: count}（只含 kinds 里出现的）。
    """
    rows = db.fetch_all(
        sa.select(usage.c.kind, sa.func.sum(usage.c.amount).label("total"))
        .where(usage.c.user_id == user_id)
        # D3-4：个人配额只统计「个人 Key」的消耗（应用 Key 的消耗按 app 结算）；
        # 应用 Key 的 owner 即使本人也在用个人 Key，两本账互不污染。
        .where(usage.c.app_id.is_(None))
        .where(usage.c.kind.in_(kinds))
        .where(usage.c.created_at >= _utc_day_start())
        .group_by(usage.c.kind)
    )
    out = {k: 0 for k in kinds}
    for r in rows:
        out[r["kind"]] = int(r["total"] or 0)
    return out


def usage_today_app(app_id: str, kinds: tuple) -> Dict[str, int]:
    """应用（接入方）今日用量：按 usage.app_id 聚合（UTC 日界）。"""
    rows = db.fetch_all(
        sa.select(usage.c.kind, sa.func.sum(usage.c.amount).label("total"))
        .where(usage.c.app_id == app_id)
        .where(usage.c.kind.in_(kinds))
        .where(usage.c.created_at >= _utc_day_start())
        .group_by(usage.c.kind)
    )
    out = {k: 0 for k in kinds}
    for r in rows:
        out[r["kind"]] = int(r["total"] or 0)
    return out


def app_usage_by_kind(app_id: str, since_days: int = 30) -> Dict[str, int]:
    """应用近 N 天按 kind 的用量合计（messages / searches / uploads / token_* ...）。"""
    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=max(1, int(since_days)))
    rows = db.fetch_all(
        sa.select(usage.c.kind, sa.func.sum(usage.c.amount).label("total"))
        .where(usage.c.app_id == app_id)
        .where(usage.c.created_at >= cutoff)
        .group_by(usage.c.kind)
    )
    return {r["kind"]: int(r["total"] or 0) for r in rows}


def app_token_usage(app_id: str, since_days: int = 30) -> Dict[str, Dict[str, int]]:
    """应用近 N 天按模型的 token 用量（与 token_usage 同口径，维度换成 app_id）。"""
    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=max(1, int(since_days)))
    rows = db.fetch_all(
        sa.select(usage.c.model, usage.c.kind, sa.func.sum(usage.c.amount).label("total"))
        .where(usage.c.app_id == app_id)
        .where(usage.c.kind.in_(["token_input", "token_output"]))
        .where(usage.c.created_at >= cutoff)
        .group_by(usage.c.model, usage.c.kind)
    )
    out: Dict[str, Dict[str, int]] = {}
    for r in rows:
        model = r["model"] or "unknown"
        bucket = out.setdefault(model, {"input_tokens": 0, "output_tokens": 0})
        if r["kind"] == "token_input":
            bucket["input_tokens"] = int(r["total"] or 0)
        elif r["kind"] == "token_output":
            bucket["output_tokens"] = int(r["total"] or 0)
    return out


def usage_today_org(org_id: str, kinds: tuple) -> Dict[str, int]:
    """租户（组织）今日用量：只统计写入时 org_id=该组织的账。

    与「按当前组织成员汇总」的差别：成员在个人工作区（不带 X-Org-Id）的消耗
    不进共享池；成员离组也不改写今天已经发生过的租户消耗。口径写在写入时，
    查询只做加法 —— 这是账本，不是推测。
    """
    rows = db.fetch_all(
        sa.select(usage.c.kind, sa.func.sum(usage.c.amount).label("total"))
        .where(usage.c.org_id == org_id)
        .where(usage.c.kind.in_(kinds))
        .where(usage.c.created_at >= _utc_day_start())
        .group_by(usage.c.kind)
    )
    out = {k: 0 for k in kinds}
    for r in rows:
        out[r["kind"]] = int(r["total"] or 0)
    return out


def usage_today_org_members(org_id: str, kinds: tuple) -> List[Dict[str, Any]]:
    """租户今日按成员的用量明细（附姓名），供组织 owner/admin 看谁在消耗共享池。"""
    rows = db.fetch_all(
        sa.select(usage.c.user_id, users.c.name, usage.c.kind,
                  sa.func.sum(usage.c.amount).label("total"))
        .select_from(usage.join(users, usage.c.user_id == users.c.id))
        .where(usage.c.org_id == org_id)
        .where(usage.c.kind.in_(kinds))
        .where(usage.c.created_at >= _utc_day_start())
        .group_by(usage.c.user_id, users.c.name, usage.c.kind)
    )
    agg: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        item = agg.setdefault(r["user_id"], {
            "user_id": r["user_id"], "name": r["name"] or "",
            "messages": 0, "searches": 0})
        if r["kind"] == "message":
            item["messages"] = int(r["total"] or 0)
        elif r["kind"] == "tool:internet_search":
            item["searches"] = int(r["total"] or 0)
    return sorted(agg.values(),
                  key=lambda x: (-(x["messages"] + x["searches"]), x["user_id"]))


def seconds_until_utc_midnight() -> int:
    """距离下一个 UTC 0 点的秒数（配额重置倒计时，用于 Retry-After）。"""
    now = dt.datetime.now(dt.timezone.utc)
    midnight = (now + dt.timedelta(days=1)).replace(
        hour=0, minute=0, second=0, microsecond=0)
    return int((midnight - now).total_seconds())


def token_usage(user_id: str, since_days: int = 30) -> Dict[str, int]:
    """P-4：按模型聚合 token 用量（输入/输出分开）。

    用于成本核算：token 数是客观事实，成本换算在 API 层按配置单价做。
    返回 {model: {input_tokens, output_tokens}}
    """
    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=since_days)
    rows = db.fetch_all(
        sa.select(usage.c.model, usage.c.kind, sa.func.sum(usage.c.amount).label("total"))
        .where(usage.c.user_id == user_id)
        .where(usage.c.kind.in_(["token_input", "token_output"]))
        .where(usage.c.created_at >= cutoff)
        .group_by(usage.c.model, usage.c.kind)
    )
    out: Dict[str, Dict[str, int]] = {}
    for r in rows:
        model = r["model"] or "unknown"
        bucket = out.setdefault(model, {"input_tokens": 0, "output_tokens": 0})
        if r["kind"] == "token_input":
            bucket["input_tokens"] = int(r["total"] or 0)
        elif r["kind"] == "token_output":
            bucket["output_tokens"] = int(r["total"] or 0)
    return out


# ---------------------------------------------------------------------------
# 异步任务（P3）
# ---------------------------------------------------------------------------
# 终态：不会再变的状态。非终态才允许被 dedupe 命中。
TERMINAL_STATUS = ("success", "failure", "revoked")
# P-3：interrupted 是**非终态**（等人工确认后可 resume），但要与 pending/running 区分。
# 不放进 TERMINAL_STATUS —— 它还能继续（resume），不是"不会再变"。
INTERRUPTED = "interrupted"


def create_task(user_id: str, session_id: str, tier: str, query: str,
                dedupe_key: str = "", model: str = "",
                org_id: Optional[str] = None,
                app_id: Optional[str] = None) -> Dict[str, Any]:
    tid = keys.new_id("task")
    db.execute(tasks.insert().values(
        id=tid, user_id=user_id, session_id=session_id, celery_id="",
        status="pending", tier=tier, query=query, dedupe_key=dedupe_key,
        model=model or None,
        org_id=org_id or None,     # 租户配额 P7：异步任务跨进程时靠它重启租户上下文
        app_id=app_id or None,     # D3-4：应用归属（worker 里重绑应用上下文，记账不丢）
    ))
    return get_task(tid)


def get_task(task_id: str) -> Dict[str, Any]:
    row = db.fetch_one(tasks.select().where(tasks.c.id == task_id))
    if row is None:
        raise NotFound(f"任务不存在: {task_id}")
    return row


def get_task_for(user_id: str, task_id: str) -> Dict[str, Any]:
    """带归属校验。别人的任务一律当作不存在，不泄露"它确实存在"。"""
    row = get_task(task_id)
    if row["user_id"] != user_id:
        raise Forbidden(f"无权访问任务: {task_id}")
    return row


def list_tasks(user_id: str, limit: int = 50) -> List[Dict[str, Any]]:
    return db.fetch_all(
        tasks.select().where(tasks.c.user_id == user_id)
        .order_by(tasks.c.created_at.desc()).limit(limit)
    )


def find_reusable_task(user_id: str, dedupe_key: str,
                       window_sec: int = 120) -> Optional[Dict[str, Any]]:
    """
    幂等查询：同一用户 + 同会话 + 同档位 + 归一化后相同的提问。

    命中规则：
    - **未终止**（pending/running）的任务：无条件复用 —— 这正是要拦的"狂点按钮"
    - **已终止**的任务：只在 `window_sec` 秒内复用（断线重连场景）。
      超过窗口就真的再跑一次，否则用户永远拿不到新答案。

    时间比较放在 Python 里做而不是写进 SQL：SQLite 的 datetime 存成字符串，
    跨方言写时间比较容易踩到格式不一致的坑，这里量级很小（取最近 20 条）。
    """
    if not dedupe_key:
        return None
    rows = db.fetch_all(
        tasks.select().where((tasks.c.user_id == user_id)
                             & (tasks.c.dedupe_key == dedupe_key))
        .order_by(tasks.c.created_at.desc()).limit(20)
    )
    for r in rows:
        if r["status"] not in TERMINAL_STATUS:
            return r
    for r in rows:
        ts = r.get("updated_at") or r.get("created_at")
        if isinstance(ts, dt.datetime):
            now = dt.datetime.now(dt.timezone.utc)
            ref = ts if ts.tzinfo else ts.replace(tzinfo=dt.timezone.utc)
            if (now - ref).total_seconds() <= window_sec:
                return r
    return None


def touch_task(task_id: str) -> None:
    """
    心跳：只刷 updated_at，不改状态。

    为什么必须有它：stalled 判定依赖"running 状态多久没更新"。
    没有心跳的话，一个正常的 125 秒任务在跑到第 120 秒时也会被误判成 stalled。
    """
    db.execute(tasks.update().where(tasks.c.id == task_id)
               .values(updated_at=sa.func.now()))


def update_task(task_id: str, **fields) -> Dict[str, Any]:
    # 🔴 checkpoint_id / interrupt_payload 必须进白名单：mark_interrupted 靠它们
    # 把断点写进 tasks 表，续跑（resume）时再读出来从断点续。之前不在白名单里，
    # 这两个字段被静默丢弃 → 中断后 tasks 表没有 checkpoint_id → 续跑分支恒判 failure。
    allowed = {"celery_id", "status", "result", "error",
               "checkpoint_id", "interrupt_payload"}
    patch = {k: v for k, v in fields.items() if k in allowed}
    if not patch:
        return get_task(task_id)
    patch["updated_at"] = sa.func.now()
    db.execute(tasks.update().where(tasks.c.id == task_id).values(**patch))
    return get_task(task_id)


# ---------------------------------------------------------------------------
# 长期记忆（P-1）
# ---------------------------------------------------------------------------
# 语义去重阈值：向量余弦 > 此值视为「同一事实」的重复，合并 importance 跳过新建
_DEDUP_SIM_THRESHOLD = 0.95


def upsert_memory(owner_id: str, scope: str, kind: str, content: str,
                  source_session: str = "", importance: int = 1,
                  memory_id: str = "", vec: str = "", sparse_vec: str = "",
                  occurred_at=None, dept_id: str = "") -> str:
    """写入一条记忆。同 owner+scope+kind+content 存在时更新 importance，否则新建。

    返回 memory_id。用"内容相等"做去重（而非 exact 匹配）需要额外字段，
    P-1 先做最简：同 content 就更新 importance 取较大值。

    vec：dense 向量（JSON 序列化字符串），语义检索用；空串 = 未向量化。
    sparse_vec：sparse 词项权重（JSON），关键词检索用；空串 = 未向量化。
    occurred_at：事件发生时间（M3 时间推理用），None = 用 created_at。
    """
    existing = db.fetch_all(
        memories.select()
        .where(memories.c.owner_id == owner_id)
        .where(memories.c.scope == scope)
        .where(memories.c.kind == kind)
        .where(memories.c.content == content)
        .limit(1)
    )
    if existing:
        old = existing[0]
        new_imp = max(old["importance"], importance)
        db.execute(memories.update().where(memories.c.id == old["id"])
                   .values(importance=new_imp, updated_at=sa.func.now()))
        return old["id"]

    # 语义去重（M8）：ADD-only 会堆积语义相近的 fact（如「喜欢篮球」「爱打篮球」）。
    # vec 非空时，查同 kind 候选算余弦，超过阈值则合并 importance 跳过新建，防冗余。
    if vec:
        try:
            import json as _json
            qv = _json.loads(vec)
            # 🔴 低维（mock）向量不做语义去重：低维向量余弦都偏高，会误合并不同内容。
            # 真实 BGE-M3 是 1024 维，语义相近/相近但可区分才有意义。
            if len(qv) >= 100:
                candidates = db.fetch_all(
                    memories.select()
                    .where(memories.c.owner_id == owner_id)
                    .where(memories.c.scope == scope)
                    .where(memories.c.kind == kind)
                    .where(memories.c.vec.isnot(None))
                    .limit(50)
                )
                for c in candidates:
                    try:
                        cv = _json.loads(c["vec"])
                        sim = _cosine(qv, cv)
                        if _DEDUP_SIM_THRESHOLD < sim < 1.0 - 1e-6:
                            new_imp = max(c["importance"], importance)
                            db.execute(memories.update().where(memories.c.id == c["id"])
                                       .values(importance=new_imp, updated_at=sa.func.now()))
                            return c["id"]
                    except Exception:   # noqa: BLE001 脏向量跳过
                        continue
        except Exception:               # noqa: BLE001 语义去重失败不影响写入
            pass

    mid = memory_id or keys.new_id("mem")
    db.execute(memories.insert().values(
        id=mid, scope=scope, owner_id=owner_id, kind=kind, content=content,
        source_session=source_session or None, importance=importance,
        vec=vec or None, sparse_vec=sparse_vec or None, occurred_at=occurred_at,
        dept_id=dept_id or None,
    ))
    return mid


def list_memories(owner_id: str, scope: str = "user", kinds: tuple = (),
                  limit: int = 50) -> List[Dict[str, Any]]:
    """列出一个 owner 的记忆。kinds 为空 = 全部。按 importance 降序、时间倒序。"""
    stmt = (memories.select()
            .where(memories.c.owner_id == owner_id)
            .where(memories.c.scope == scope)
            .order_by(memories.c.importance.desc(), memories.c.updated_at.desc())
            .limit(limit))
    if kinds:
        stmt = stmt.where(memories.c.kind.in_(kinds))
    return db.fetch_all(stmt)


def search_memories_by_vec(owner_id: str, scope: str, query_vec: List[float],
                           kinds: tuple = (), limit: int = 5,
                           floor: float = 0.0) -> List[Dict[str, Any]]:
    """按余弦相似度检索记忆（应用层算）。

    🔴 为什么应用层算而不是 PGVector：记忆量小（每 owner 几百条），O(n) 余弦秒级够用，
    且 SQLite/Postgres 方言无关（本地可测）。量大（万级以上）再上 PGVector 原生索引。

    返回带 `_score` 字段的记忆列表，按相似度降序。floor 为最低相似度阈值（过滤无关）。
    """
    stmt = (memories.select()
            .where(memories.c.owner_id == owner_id)
            .where(memories.c.scope == scope)
            .where(memories.c.vec.isnot(None)))
    if kinds:
        stmt = stmt.where(memories.c.kind.in_(kinds))
    rows = db.fetch_all(stmt)
    if not rows or not query_vec:
        return []

    scored = []
    for r in rows:
        try:
            import json as _json
            v = _json.loads(r["vec"])
        except Exception:        # noqa: BLE001 脏向量跳过
            continue
        s = _cosine(query_vec, v)
        if s < floor:
            continue
        r["_score"] = s
        scored.append(r)
    scored.sort(key=lambda x: x["_score"], reverse=True)
    return scored[:limit]


def _cosine(a: List[float], b: List[float]) -> float:
    """余弦相似度。维度不一致或零向量返回 0。"""
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = sum(x * x for x in a) ** 0.5
    nb = sum(y * y for y in b) ** 0.5
    if na == 0 or nb == 0:
        return 0.0
    return dot / (na * nb)


def search_memories(owner_id: str, scope: str, query_dense: List[float],
                    query_sparse: Optional[Dict[str, float]] = None,
                    query: str = "", kinds: tuple = (), limit: int = 5,
                    now=None,
                    dept_id: Optional[str] = None) -> List[Dict[str, Any]]:
    """双路召回（dense 语义 + sparse 关键词）+ 实体命中 + importance/recency 融合排序。

    返回带 _score / _dense / _sparse / _ent 的记忆列表，按融合分降序。
    query：当前提问原文，用于实体命中加分（包含记忆关联的实体名则加分）。
    now 为 None 时用当前时间（时间衰减的基准，测试可注入固定值）。
    dept_id：企业权限 P2 三态——
        None  = 不过滤（向后兼容/内部调用）
        ""    = 无部门用户，只召回 dept 为空（全组织可见）的记忆
        "d_x" = 召回「全组织 + 本部门」的记忆
    """
    stmt = (memories.select()
            .where(memories.c.owner_id == owner_id)
            .where(memories.c.scope == scope)
            .where(memories.c.vec.isnot(None)))
    if kinds:
        stmt = stmt.where(memories.c.kind.in_(kinds))
    # 企业权限 P2：org 级记忆按部门隔离（三态，见 docstring）
    if dept_id is not None:
        if dept_id:
            stmt = stmt.where(sa.or_(memories.c.dept_id.is_(None),
                                     memories.c.dept_id == dept_id))
        else:
            stmt = stmt.where(memories.c.dept_id.is_(None))
    rows = db.fetch_all(stmt)
    if not rows or not query_dense:
        return []

    if now is None:
        now = dt.datetime.now(dt.timezone.utc)

    # 批量查实体名（实体命中加分用），一次 JOIN 查完
    entity_map = get_memory_entity_names([r["id"] for r in rows])

    scored = []
    for r in rows:
        try:
            import json as _json
            v = _json.loads(r["vec"])
        except Exception:        # noqa: BLE001 脏向量跳过
            continue
        dense = _cosine(query_dense, v)
        sparse = 0.0
        if query_sparse and r.get("sparse_vec"):
            try:
                sv = _json.loads(r["sparse_vec"])
                sparse = _sparse_cos(query_sparse, sv)
            except Exception:    # noqa: BLE001
                sparse = 0.0
        imp = _norm_importance(r.get("importance") or 1)
        ts = r.get("occurred_at") or r.get("created_at")
        rec = _recency(ts, now, r.get("kind"))
        ent = _entity_boost(query or "", entity_map.get(r["id"], []))
        r["_score"] = _fuse(dense, sparse, imp, rec, ent, r.get("kind"))
        r["_dense"] = dense
        r["_sparse"] = sparse
        r["_ent"] = ent
        scored.append(r)
    scored.sort(key=lambda x: x["_score"], reverse=True)
    return scored[:limit]


def _sparse_cos(q: Dict[str, float], m: Dict[str, float]) -> float:
    """稀疏余弦：公共词项内积 / (||q|| × ||m||)。归一化到 0~1，与 dense 同量纲。"""
    if not q or not m:
        return 0.0
    dot = sum(w * m.get(k, 0.0) for k, w in q.items())
    nq = (sum(w * w for w in q.values())) ** 0.5
    nm = (sum(w * w for w in m.values())) ** 0.5
    if nq == 0 or nm == 0:
        return 0.0
    return dot / (nq * nm)


def _norm_importance(imp) -> float:
    """importance 1~5 归一化到 0~1。"""
    try:
        return max(0.0, min(1.0, (int(imp) - 1) / 4.0))
    except (TypeError, ValueError):
        return 0.0


def _recency(ts, now, kind: str) -> float:
    """时间衰减：0~1，越新越接近 1。episode 半衰期短（7 天），fact/preference 长（90 天）。"""
    if ts is None:
        return 0.5  # 无时间信息，中性
    try:
        age = (now - ts).total_seconds()
    except (TypeError, OverflowError):
        # 时区不一致（aware vs naive）：SQLite 读出是 naive，now 可能是 aware
        # 去掉 tzinfo 再算（只关心「时间差」，不关心绝对时区）
        try:
            age = (now.replace(tzinfo=None) - ts.replace(tzinfo=None)).total_seconds()
        except Exception:        # noqa: BLE001
            return 0.5
    half_life = {"fact": 90 * 86400, "preference": 90 * 86400,
                 "episode": 7 * 86400}.get(kind, 30 * 86400)
    return 0.5 ** (age / half_life)


def _fuse(dense: float, sparse: float, imp: float, rec: float,
          ent: float, kind: str) -> float:
    """加权融合：dense 主导（语义），sparse 关键词补充，ent 实体命中，imp/rec 微调。"""
    w = {
        "fact":       {"dense": 0.50, "sparse": 0.27, "imp": 0.05, "rec": 0.10, "ent": 0.08},
        "preference": {"dense": 0.42, "sparse": 0.23, "imp": 0.18, "rec": 0.10, "ent": 0.07},
        "episode":    {"dense": 0.32, "sparse": 0.18, "imp": 0.10, "rec": 0.35, "ent": 0.05},
    }.get(kind, {"dense": 0.50, "sparse": 0.27, "imp": 0.05, "rec": 0.10, "ent": 0.08})
    return (w["dense"] * dense + w["sparse"] * sparse +
            w["imp"] * imp + w["rec"] * rec + w["ent"] * ent)


def _entity_boost(query: str, names: List[str]) -> float:
    """实体命中加分：query 包含记忆关联的实体名 → 每个命中 +0.1，封顶 0.2。"""
    if not query or not names:
        return 0.0
    hits = sum(1 for n in names if n and n in query)
    return min(0.2, hits * 0.1)


def list_unreflected_episodes(owner_id: str, scope: str = "user",
                              limit: int = 20) -> List[Dict[str, Any]]:
    """取「未反思」的 episode（reflected_at IS NULL），按时间升序。M2 reflection 用。"""
    return db.fetch_all(
        memories.select()
        .where(memories.c.owner_id == owner_id)
        .where(memories.c.scope == scope)
        .where(memories.c.kind == "episode")
        .where(memories.c.reflected_at.is_(None))
        .order_by(memories.c.created_at.asc())
        .limit(limit)
    )


def mark_episodes_reflected(owner_id: str, ids: List[str]) -> int:
    """标记 episode 已反思（reflected_at=now）。返回影响行数。"""
    if not ids:
        return 0
    res = db.execute(
        memories.update()
        .where(memories.c.owner_id == owner_id)
        .where(memories.c.id.in_(ids))
        .values(reflected_at=sa.func.now())
    )
    return int(res.rowcount or 0)


def list_stale_episodes(owner_id: str, scope: str = "user",
                        max_age_days: int = 30) -> List[Dict[str, Any]]:
    """取「已反思 + 过期」的 episode（可安全清理，B6）。

    清理条件（AND）：① kind=episode ② reflected_at 非空（已反思，稳定信息已沉淀到
    fact/preference）③ created_at 早于 now - max_age_days（过期）。
    未反思的 episode 不在这里 —— 它是 reflection 的原料，不能提前删。
    时区在 Python 侧对齐（SQLite naive / Postgres aware 都兼容）。
    """
    rows = db.fetch_all(
        memories.select()
        .where(memories.c.owner_id == owner_id)
        .where(memories.c.scope == scope)
        .where(memories.c.kind == "episode")
        .where(memories.c.reflected_at.isnot(None))
    )
    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=max_age_days)
    out: List[Dict[str, Any]] = []
    for r in rows:
        ts = r.get("created_at")
        if ts is None:
            continue
        try:
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=dt.timezone.utc)
            if ts < cutoff:
                out.append(r)
        except (TypeError, OverflowError):      # noqa: BLE001
            continue
    return out


def upsert_entity(owner_id: str, name: str, etype: str = "tech") -> str:
    """写入实体（同 owner+name 去重）。返回 entity_id。"""
    name = (name or "").strip()
    if not name:
        return ""
    existing = db.fetch_all(
        entities.select()
        .where(entities.c.owner_id == owner_id)
        .where(entities.c.name == name)
        .limit(1)
    )
    if existing:
        return existing[0]["id"]
    eid = keys.new_id("ent")
    try:
        db.execute(entities.insert().values(
            id=eid, owner_id=owner_id, name=name, etype=etype,
        ))
        return eid
    except Exception:        # noqa: BLE001 并发下唯一约束冲突，读回已存在的
        again = db.fetch_all(
            entities.select()
            .where(entities.c.owner_id == owner_id)
            .where(entities.c.name == name)
            .limit(1)
        )
        return again[0]["id"] if again else ""


def link_memory_entity(memory_id: str, entity_id: str) -> None:
    """建立记忆 ↔ 实体关联（幂等：联合主键，重复插入忽略）。"""
    if not memory_id or not entity_id:
        return
    try:
        db.execute(memory_entities.insert().values(
            memory_id=memory_id, entity_id=entity_id,
        ))
    except Exception:        # noqa: BLE001 联合主键冲突 = 已关联，忽略
        pass


def get_memory_entity_names(memory_ids: List[str]) -> Dict[str, List[str]]:
    """批量查记忆关联的实体名，返回 {memory_id: [entity_name, ...]}。"""
    if not memory_ids:
        return {}
    rows = db.fetch_all(
        sa.select(memory_entities.c.memory_id, entities.c.name)
        .join(entities, entities.c.id == memory_entities.c.entity_id)
        .where(memory_entities.c.memory_id.in_(memory_ids))
    )
    out: Dict[str, List[str]] = {}
    for r in rows:
        out.setdefault(r["memory_id"], []).append(r["name"])
    return out


def list_entities(owner_id: str, limit: int = 1000) -> List[Dict[str, Any]]:
    """列出一个 owner 名下的实体（数据导出用）。按创建时间正序、名称升序。"""
    return db.fetch_all(
        entities.select().where(entities.c.owner_id == owner_id)
        .order_by(entities.c.created_at.asc(), entities.c.name.asc())
        .limit(max(1, min(limit, 5000))))


def export_totals(user_id: str) -> Dict[str, int]:
    """数据导出用：有单次条数上限的集合的真实总行数。

    为什么需要：`/v1/me/export` 对 tasks/entities/memories/feedback 有单次导出上限
    （避免一次导出把内存/响应打爆），但此前超出上限是**静默截断** —— 用户看到
    counts.memories=1000 以为是全部，而「清空」会把 1200 条全删掉，导出与清空对不上账。
    导出侧拿 totals 与 counts 比对，把被截断的集合显式标出来。
    """
    return {
        "tasks": _count_rows(tasks, tasks.c.user_id == user_id),
        "entities": _count_rows(entities, entities.c.owner_id == user_id),
        "memories": _count_rows(
            memories, memories.c.owner_id == user_id, memories.c.scope == "user"),
        "feedback": _count_rows(feedback, feedback.c.user_id == user_id),
    }


def _count_rows(table, *conds) -> int:
    row = db.fetch_one(sa.select(sa.func.count()).select_from(table).where(*conds))
    if row is None:
        return 0
    return int(list(row.values())[0] or 0)


def _prune_orphan_entities(owner_id: str) -> int:
    """删除 owner 名下不再被任何记忆引用的实体（派生残留治理）。

    实体由对话提炼并挂在 memory_entities 上；记忆被删/清空后，实体名（人名/客户名/
    项目名等）仍是可识别信息，必须一并清理。仍被其他记忆引用的实体保留。
    用相关 EXISTS 而不是 NOT IN 子查询：避免 entity_id 为 NULL 时 NOT IN 整体不生效。
    """
    linked = sa.exists().where(memory_entities.c.entity_id == entities.c.id)
    res = db.execute(entities.delete().where(
        entities.c.owner_id == owner_id, ~linked))
    return int(res.rowcount or 0)


def delete_memory(owner_id: str, memory_id: str) -> bool:
    """删除一条记忆（仅 owner 可删）：同时清掉实体关联并回收孤实体。

    返回是否删到。此前只删 memories 行，memory_entities 留悬空关联、entities 留孤儿名。
    """
    res = db.execute(memories.delete()
                     .where(memories.c.id == memory_id)
                     .where(memories.c.owner_id == owner_id))
    if not res.rowcount:
        return False
    db.execute(memory_entities.delete()
               .where(memory_entities.c.memory_id == memory_id))
    _prune_orphan_entities(owner_id)
    return True


def get_memory_extract(session_id: str) -> int:
    """该会话已提炼到的消息 id（0 = 还没提炼过）。"""
    rows = db.fetch_all(memory_extracts.select()
                        .where(memory_extracts.c.session_id == session_id).limit(1))
    return int(rows[0]["last_message_id"]) if rows else 0


def set_memory_extract(session_id: str, last_message_id: int) -> None:
    """更新提炼进度（幂等 upsert）。"""
    db.execute(memory_extracts.delete()
               .where(memory_extracts.c.session_id == session_id))
    db.execute(memory_extracts.insert().values(
        session_id=session_id, last_message_id=last_message_id,
    ))


# ---------------------------------------------------------------------------
# 审计日志（P-4）
# ---------------------------------------------------------------------------
def add_audit(user_id: str, action: str, target: Optional[str] = None,
              detail: Optional[str] = None) -> None:
    """记录一条审计日志。失败不抛 —— 审计是旁路，不能因为记日志失败拖垮主操作。"""
    try:
        db.execute(audit.insert().values(
            user_id=user_id, action=action, target=target, detail=detail,
        ))
    except Exception:           # noqa: BLE001 审计失败不影响主流程
        pass


def list_audit(user_id: Optional[str] = None, limit: int = 200,
               action: Optional[str] = None) -> List[Dict[str, Any]]:
    """查询审计日志。user_id 为空 = 全部（仅管理员用）。按时间倒序。"""
    stmt = audit.select().order_by(audit.c.id.desc()).limit(max(1, min(limit, 1000)))
    if user_id:
        stmt = stmt.where(audit.c.user_id == user_id)
    if action:
        stmt = stmt.where(audit.c.action == action)
    return db.fetch_all(stmt)


# ---------------------------------------------------------------------------
# 多租户（P-6）：组织 + 成员。叠加式，不碰现有业务表的 user_id 隔离。
#
# 隔离规则（与现有"个人数据"同一条红线）：
#   1. 查组织详情/成员/用量，必须先确认"当前用户是该组织成员"，否则 Forbidden。
#   2. 越权抛 Forbidden（不是返回 None），避免"不存在"和"无权"混为一谈。
#   3. owner 唯一、且不可被移除（移除 owner 等于解散组织，走 delete_org）。
# ---------------------------------------------------------------------------
ORG_ROLES = ("owner", "admin", "member")


def create_org(user_id: str, name: str) -> Dict[str, Any]:
    """创建组织，创建者自动成为 owner。"""
    oid = keys.new_id("org")
    db.execute(orgs.insert().values(id=oid, name=name or "未命名组织", owner_id=user_id))
    db.execute(org_members.insert().values(org_id=oid, user_id=user_id, role="owner"))
    return get_org(user_id, oid)


def get_org(user_id: str, org_id: str) -> Dict[str, Any]:
    """查组织详情。非成员一律 Forbidden（不泄露组织是否存在）。"""
    _require_member(org_id, user_id)
    row = db.fetch_one(orgs.select().where(orgs.c.id == org_id))
    if row is None:
        raise NotFound(f"组织不存在: {org_id}")
    return row


def get_org_row(org_id: str) -> Optional[Dict[str, Any]]:
    """按 id 取组织行（不做成员校验，仅供租户解析/配额判定等内部路径使用）。

    对外接口一律走 get_org(user_id, org_id)（含成员校验，越权抛 Forbidden）。
    """
    return db.fetch_one(orgs.select().where(orgs.c.id == org_id))


def update_org_quota(org_id: str, fields: Dict[str, Any]) -> Dict[str, Any]:
    """更新组织级每日配额（已由调用方做 owner/admin 鉴权与取值校验）。

    fields 只认 quota_* 两列；值语义：None=继承平台默认，0=不限制，>0=上限。
    """
    allowed = {"quota_messages_per_day", "quota_searches_per_day"}
    values = {k: v for k, v in (fields or {}).items() if k in allowed}
    if values:
        db.execute(orgs.update().where(orgs.c.id == org_id).values(**values))
    row = get_org_row(org_id)
    if row is None:
        raise NotFound(f"组织不存在: {org_id}")
    return row


def list_orgs(user_id: str) -> List[Dict[str, Any]]:
    """列出用户所属的组织（含角色）。"""
    rows = db.fetch_all(
        sa.select(orgs, org_members.c.role)
        .join(org_members, orgs.c.id == org_members.c.org_id)
        .where(org_members.c.user_id == user_id)
        .order_by(orgs.c.created_at.desc())
    )
    out = []
    for r in rows:
        item = dict(r)
        item["role"] = item.pop("role", "member")
        out.append(item)
    return out


def delete_org(user_id: str, org_id: str) -> Dict[str, Any]:
    """删除组织（仅 owner）。成员关系、组织级记忆、部门、组织文档一并清理。

    2026-12-31 审查（第五十七轮）：
      - 归属该组织的应用 `apps.org_id` 无 FK：此前删组织后悬空保留 → 应用列表仍显示
        已删组织，应用 Key 走 resolve_tenant 查不到组织会静默退化为个人工作区；
        现在先解绑（置 NULL，应用本身与 Key 保留、转为个人应用）。
      - 该组织的 `documents` 行此前原样保留：组织已删仍可按 doc_id 走 ABAC 放行，现一并删除。
    返回 {"apps_unbound", "documents_removed"} 供服务层回显与写审计。
    """
    role = _role_in(org_id, user_id)
    if role != "owner":
        raise Forbidden("仅组织 owner 可删除组织")
    # 解绑归属该组织的应用（应用与 Key 保留，转为个人应用；用量历史账本保留）
    bound_apps = db.fetch_all(apps.select().where(apps.c.org_id == org_id))
    apps_unbound = len(bound_apps)
    if apps_unbound:
        db.execute(apps.update().where(apps.c.org_id == org_id).values(org_id=None))
    # 清理该组织的文档元数据（防止组织删除后文档仍按 ABAC 被访问）
    org_docs = db.fetch_all(documents.select().where(documents.c.org_id == org_id))
    documents_removed = len(org_docs)
    if documents_removed:
        db.execute(documents.delete().where(documents.c.org_id == org_id))
    # 清理组织级记忆（scope=org, owner_id=org_id）
    db.execute(memories.delete()
               .where(memories.c.scope == "org")
               .where(memories.c.owner_id == org_id))
    # 部门行即将被删：先清空归属这些部门的 users.dept_id（users.dept_id 是全局列，
    # 留着会变成指向已删部门的悬空引用，仍参与 ABAC 同部门判定与部门预算归属）
    dept_ids = [r["id"] for r in db.fetch_all(
        departments.select().where(departments.c.org_id == org_id))]
    if dept_ids:
        db.execute(users.update().where(users.c.dept_id.in_(dept_ids)).values(dept_id=None))
    db.execute(departments.delete().where(departments.c.org_id == org_id))
    db.execute(org_members.delete().where(org_members.c.org_id == org_id))
    db.execute(orgs.delete().where(orgs.c.id == org_id))
    return {"apps_unbound": apps_unbound, "documents_removed": documents_removed}


def add_member(org_id: str, user_id: str, role: str = "member") -> None:
    """加入组织。role 仅允许 admin/member（owner 只能由创建产生）。

    写前校验 + IntegrityError 兜底（并发重复加入不再冒 500）：
      - 用户不存在 → NotFound（避免 SQLite 下写入幽灵成员行 / Postgres 下 FK violation）；
      - 已是成员 → ValueError（与角色非法同口径 400）。
    """
    if role not in ("admin", "member"):
        raise ValueError("成员角色只能是 admin 或 member")
    if get_user_by_id(user_id) is None:
        raise NotFound(f"用户不存在: {user_id}")
    if get_membership(org_id, user_id) is not None:
        raise ValueError("该用户已是组织成员")
    try:
        db.execute(org_members.insert().values(org_id=org_id, user_id=user_id, role=role))
    except sa.exc.IntegrityError as e:
        raise ValueError("该用户已是组织成员或组织不存在") from e


def list_members(org_id: str) -> List[Dict[str, Any]]:
    rows = db.fetch_all(
        sa.select(org_members.c.user_id, org_members.c.role, org_members.c.created_at,
                  users.c.name)
        .join(users, org_members.c.user_id == users.c.id)
        .where(org_members.c.org_id == org_id)
        .order_by(org_members.c.created_at.asc())
    )
    return [dict(r) for r in rows]


def get_membership(org_id: str, user_id: str) -> Optional[Dict[str, Any]]:
    return db.fetch_one(org_members.select().where(
        (org_members.c.org_id == org_id) & (org_members.c.user_id == user_id)))


def update_member_role(org_id: str, user_id: str, role: str) -> None:
    """改成员角色。仅 owner/admin 可操作；不能改 owner；不能把别人升成 owner。"""
    if role not in ("admin", "member"):
        raise ValueError("角色只能是 admin 或 member（owner 不可授予）")
    cur = get_membership(org_id, user_id)
    if cur is None:
        raise NotFound(f"成员不存在: {user_id}")
    if cur["role"] == "owner":
        raise Forbidden("不能修改 owner 的角色")
    db.execute(org_members.update()
               .where((org_members.c.org_id == org_id) & (org_members.c.user_id == user_id))
               .values(role=role))


def _clear_dept_of_member(org_id: str, user_id: str) -> str:
    """若该用户的 users.dept_id 指向本组织下的部门，清空并返回部门 id；否则返回 ""。

    2026-12-30 审查（第五十六轮）：users.dept_id 是全局单列，与组织成员关系分开存。
    成员被移出组织后若不清 dept_id，会同时造成：
      1. 已离开的人仍被 ABAC「同部门 + 密级」判定为部门内成员（权限残留）；
      2. 部门 member_count 仍显示 1、delete_department 永远 400「仍有 N 名用户」；
      3. 部门预算仍按该用户 dept_id 归集消耗。
    """
    u = get_user_by_id(user_id)
    did = (u or {}).get("dept_id")
    if not did:
        return ""
    if _dept_in_org(org_id, did) is None:
        return ""
    db.execute(users.update().where(users.c.id == user_id).values(dept_id=None))
    return did


def _unbind_owner_apps_in_org(org_id: str, owner_id: str) -> int:
    """把该成员在本组织下作为 owner 的应用解绑为个人应用（org_id→NULL）。

    2027-01-01 审查（第五十八轮）：应用绑定组织要求 owner 是组织成员（服务层创建/
    PATCH 校验）；成员离组织后若不把其名下绑定应用解绑，应用 Key 走 resolve_tenant
    仍会进入组织租户上下文（配额/账本残留），与 delete_org 解绑口径不一致。
    """
    bound = db.fetch_all(apps.select().where(
        (apps.c.org_id == org_id) & (apps.c.owner_id == owner_id)))
    if bound:
        db.execute(apps.update().where(
            (apps.c.org_id == org_id) & (apps.c.owner_id == owner_id)
        ).values(org_id=None))
    return len(bound)


def remove_member(org_id: str, user_id: str) -> Dict[str, Any]:
    """移除成员。不能移除 owner。

    返回 {"dept_cleared": str, "apps_unbound": int}：被一并清空的部门 id（无则 ""）
    与该成员名下被解绑为个人应用的绑定应用数。
    """
    cur = get_membership(org_id, user_id)
    if cur is None:
        raise NotFound(f"成员不存在: {user_id}")
    if cur["role"] == "owner":
        raise Forbidden("不能移除组织 owner（如需解散请删除组织）")
    db.execute(org_members.delete().where(
        (org_members.c.org_id == org_id) & (org_members.c.user_id == user_id)))
    dept_cleared = _clear_dept_of_member(org_id, user_id)
    apps_unbound = _unbind_owner_apps_in_org(org_id, user_id)
    return {"dept_cleared": dept_cleared, "apps_unbound": apps_unbound}


# ---------------------------------------------------------------------------
# 部门树（departments）：org_id 归属 + parent_id + path 物化路径
#
# 为什么用物化路径（/d_a/d_b/d_c/）而不是递归查询：
#   判定「子树」只需前缀比较（path LIKE '/d_a/%'），一次查询搞定；
#   移动部门时重写子树 path 前缀即可，SQLite/Postgres 通用，不依赖 CTE。
# 权限：读写=组织成员；写=组织 owner/admin；删除要求无子部门且无成员。
# ---------------------------------------------------------------------------
def _dept_in_org(org_id: str, dept_id: str) -> Optional[Dict[str, Any]]:
    return db.fetch_one(departments.select().where(
        (departments.c.org_id == org_id) & (departments.c.id == dept_id)))


def list_departments(org_id: str) -> List[Dict[str, Any]]:
    """组织下全部部门（按 path 排序，天然是树的先序），附带每个部门的成员数。"""
    rows = db.fetch_all(departments.select()
                        .where(departments.c.org_id == org_id)
                        .order_by(departments.c.path))
    out = [dict(r) for r in rows]
    if not out:
        return out
    # 成员数只算仍是本组织成员的用户（内连接 org_members）：已移出组织但 dept_id 未清的
    # 历史脏行不计入（与 list_members / org_member_ids 同口径）。
    counts = db.fetch_all(
        sa.select(users.c.dept_id, sa.func.count(users.c.id).label("n"))
        .select_from(users.join(org_members, org_members.c.user_id == users.c.id))
        .where((users.c.dept_id.is_not(None)) & (org_members.c.org_id == org_id))
        .group_by(users.c.dept_id))
    cmap = {r["dept_id"]: int(r["n"] or 0) for r in counts}
    for d in out:
        d["member_count"] = cmap.get(d["id"], 0)
    return out


def get_department(org_id: str, dept_id: str) -> Optional[Dict[str, Any]]:
    row = _dept_in_org(org_id, dept_id)
    if row is None:
        return None
    d = dict(row)
    d["member_count"] = len(db.fetch_all(
        sa.select(users.c.id)
        .select_from(users.join(org_members, org_members.c.user_id == users.c.id))
        .where((users.c.dept_id == dept_id) & (org_members.c.org_id == org_id))))
    return d


def _clean_dept_name(name: Any) -> str:
    name = str(name or "").strip()
    if not name:
        raise ValueError("部门名称不能为空")
    if len(name) > 128:
        raise ValueError("部门名称不超过 128 字")
    return name


def create_department(org_id: str, name: str, parent_id: Optional[str] = None) -> Dict[str, Any]:
    name = _clean_dept_name(name)
    base_path = "/"
    parent_id = (str(parent_id).strip() or None) if parent_id else None
    if parent_id:
        parent = _dept_in_org(org_id, parent_id)
        if parent is None:
            raise NotFound(f"父部门不存在: {parent_id}")
        base_path = parent["path"]
    did = keys.new_id("dept")
    db.execute(departments.insert().values(
        id=did, org_id=org_id, parent_id=parent_id, name=name,
        path=f"{base_path}{did}/"))
    return get_department(org_id, did)


def update_department(org_id: str, dept_id: str,
                      name: Optional[str] = None,
                      parent_id: Any = "__unset__",
                      budget_cny: Any = "__unset__",
                      budget_tokens: Any = "__unset__",
                      budget_action: Any = "__unset__") -> Dict[str, Any]:
    """改名 / 移动部门。移动时重写自身与所有子孙的物化路径。

    parent_id 语义：传 "__unset__"（默认）=不改；传 None/""=移到顶级；否则=新父部门。
    """
    cur = _dept_in_org(org_id, dept_id)
    if cur is None:
        raise NotFound(f"部门不存在: {dept_id}")
    vals: Dict[str, Any] = {}
    if name is not None:
        vals["name"] = _clean_dept_name(name)
    # D5-6 成本中心：部门月度预算（"__unset__"=不改；None=清除预算）
    if budget_cny != "__unset__":
        vals["budget_cny"] = budget_cny
    if budget_tokens != "__unset__":
        vals["budget_tokens"] = budget_tokens
    if budget_action != "__unset__":
        vals["budget_action"] = budget_action or "alert"
    if parent_id != "__unset__":
        new_parent = (str(parent_id).strip() or None) if parent_id else None
        if new_parent == dept_id:
            raise ValueError("不能把部门挂到自己下面")
        if new_parent is None:
            new_parent_path = "/"
        else:
            parent = _dept_in_org(org_id, new_parent)
            if parent is None:
                raise NotFound(f"父部门不存在: {new_parent}")
            if parent["path"].startswith(cur["path"]):
                raise ValueError("不能把部门移动到自己的子部门下")
            new_parent_path = parent["path"]
        new_path = f"{new_parent_path}{dept_id}/"
        old_path = cur["path"]
        if new_path != old_path:
            vals["parent_id"] = new_parent
            vals["path"] = new_path
            # 先重写子树（不含自身，自身在下面一起更新），避免前缀失配
            descendants = db.fetch_all(departments.select().where(
                (departments.c.org_id == org_id)
                & (departments.c.id != dept_id)
                & departments.c.path.startswith(old_path, autoescape=True)))
            for d in descendants:
                db.execute(departments.update().where(departments.c.id == d["id"]).values(
                    path=new_path + d["path"][len(old_path):]))
    if vals:
        db.execute(departments.update()
                   .where((departments.c.org_id == org_id) & (departments.c.id == dept_id))
                   .values(**vals))
    return get_department(org_id, dept_id)


def delete_department(org_id: str, dept_id: str) -> None:
    cur = _dept_in_org(org_id, dept_id)
    if cur is None:
        raise NotFound(f"部门不存在: {dept_id}")
    kids = db.fetch_all(departments.select().where(
        (departments.c.org_id == org_id) & (departments.c.parent_id == dept_id)))
    if kids:
        raise ValueError("该部门下还有子部门，请先删除子部门")
    # 只统计「仍是本组织成员」的部门归属；不在组织里却残留 dept_id 的历史脏行不阻断删除，
    # 删除前一并清掉（否则部门会被永久卡住，且权限残留）。
    member_ids = set(org_member_ids(org_id))
    all_rows = db.fetch_all(users.select().where(users.c.dept_id == dept_id))
    still = [u for u in all_rows if u["id"] in member_ids]
    if still:
        raise ValueError(f"仍有 {len(still)} 名用户属于该部门，请先调整用户部门")
    if all_rows:
        db.execute(users.update().where(users.c.dept_id == dept_id).values(dept_id=None))
    db.execute(departments.delete().where(
        (departments.c.org_id == org_id) & (departments.c.id == dept_id)))


def assign_user_department(org_id: str, dept_id: str, user_id: str) -> Dict[str, Any]:
    """把组织成员分配到某部门（写 users.dept_id，ABAC 的部门判定直接生效）。

    2026-12-31 审查（第五十七轮）：users.dept_id 是全局单列，一个用户同时属于多个
    组织时，此前直接覆盖 —— B 组织管理员可把已在 A 组织部门的成员分配到 B 的部门，
    静默清掉 A 的部门归属（跨租户互相篡改）。现在先检查：当前部门若属于其他组织则
    抛 Conflict（服务层 409），同组织内换部门仍允许；历史悬空 dept_id（部门已删）放行覆盖。
    """
    dept = _dept_in_org(org_id, dept_id)
    if dept is None:
        raise NotFound(f"部门不存在: {dept_id}")
    if get_membership(org_id, user_id) is None:
        raise Forbidden("该用户不是组织成员，不能分配部门")
    user = get_user_by_id(user_id)
    if user is None:
        raise NotFound(f"用户不存在: {user_id}")
    cur_dept = user.get("dept_id")
    if cur_dept and cur_dept != dept_id:
        cur = get_department_by_id(cur_dept)
        if cur is not None and cur.get("org_id") != org_id:
            raise Conflict("该用户已归属其他组织的部门，请先由原组织移除后再分配")
    db.execute(users.update().where(users.c.id == user_id).values(dept_id=dept_id))
    return get_user_by_id(user_id)


def remove_user_department(org_id: str, dept_id: str, user_id: str) -> Dict[str, Any]:
    dept = _dept_in_org(org_id, dept_id)
    if dept is None:
        raise NotFound(f"部门不存在: {dept_id}")
    user = get_user_by_id(user_id)
    if user is None:
        raise NotFound(f"用户不存在: {user_id}")
    if user.get("dept_id") != dept_id:
        raise ValueError("该用户不属于此部门")
    db.execute(users.update().where(users.c.id == user_id).values(dept_id=None))
    return get_user_by_id(user_id)


def org_member_ids(org_id: str) -> List[str]:
    """组织的所有成员 user_id（用于组织级用量聚合）。

    与 users 做内连接：历史上通过 add_member 漏洞写入的「不存在用户」幽灵成员行
    不计入成员数/用量口径（list_members 同样是 inner join）。
    """
    rows = db.fetch_all(
        sa.select(org_members.c.user_id)
        .join(users, org_members.c.user_id == users.c.id)
        .where(org_members.c.org_id == org_id))
    return [r["user_id"] for r in rows]


def org_token_usage(org_id: str, since_days: int = 30) -> Dict[str, int]:
    """组织级 token 用量聚合：把组织所有成员的 token 记账汇总。

    复用 usage 表的客观记账，只是聚合维度从"单用户"换成"组织成员集合"。
    """
    member_ids = org_member_ids(org_id)
    if not member_ids:
        return {}
    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=since_days)
    rows = db.fetch_all(
        sa.select(usage.c.model, usage.c.kind, sa.func.sum(usage.c.amount).label("total"))
        .where(usage.c.user_id.in_(member_ids))
        .where(usage.c.kind.in_(["token_input", "token_output"]))
        .where(usage.c.created_at >= cutoff)
        .group_by(usage.c.model, usage.c.kind)
    )
    out: Dict[str, Dict[str, int]] = {}
    for r in rows:
        model = r["model"] or "unknown"
        bucket = out.setdefault(model, {"input_tokens": 0, "output_tokens": 0})
        if r["kind"] == "token_input":
            bucket["input_tokens"] = int(r["total"] or 0)
        elif r["kind"] == "token_output":
            bucket["output_tokens"] = int(r["total"] or 0)
    return out


# ---------------------------------------------------------------------------
# 接入方应用（D3-4）：apps + app_keys
#
# 隔离语义（诚实写清）：
#   - 应用凭证以 owner 用户身份访问其工作区（sessions/files/memories 仍按 owner 的
#     user_id 隔离；同一 owner 的多个应用共享 owner 的数据域）；
#   - 应用的独立边界是：凭证（mj_app_ 前缀、可多把/轮换/吊销）、scope 白名单、
#     应用级每日配额、usage/tasks 的 app_id 归属、审计与用量成本结算。
# ---------------------------------------------------------------------------
APP_STATUSES = ("active", "disabled")
APP_KEY_STATUSES = ("active", "revoked")
_APP_KEY_TOUCH: Dict[str, float] = {}      # key_id -> 上次写 last_used_at 的时间戳


def create_app(name: str, owner_id: str, org_id: Optional[str] = None,
               description: str = "", scopes: str = "chat,files,usage",
               quota_messages_per_day: Optional[int] = None,
               quota_searches_per_day: Optional[int] = None,
               budget_cny: Optional[float] = None,
               budget_tokens: Optional[int] = None,
               budget_action: str = "alert") -> Dict[str, Any]:
    aid = keys.new_id("app")
    db.execute(apps.insert().values(
        id=aid,
        name=(name or "").strip() or aid,
        description=(description or "").strip()[:256],
        owner_id=owner_id,
        org_id=(str(org_id).strip() or None) if org_id else None,
        scopes=scopes,
        status="active",
        quota_messages_per_day=quota_messages_per_day,
        quota_searches_per_day=quota_searches_per_day,
        budget_cny=budget_cny,
        budget_tokens=budget_tokens,
        budget_action=budget_action or "alert",
    ))
    return get_app(aid)


def get_app(app_id: str) -> Optional[Dict[str, Any]]:
    return db.fetch_one(apps.select().where(apps.c.id == app_id))


def get_app_or_raise(app_id: str) -> Dict[str, Any]:
    row = get_app(app_id)
    if row is None:
        raise NotFound(f"应用不存在: {app_id}")
    return row


def list_apps() -> List[Dict[str, Any]]:
    return db.fetch_all(apps.select().order_by(apps.c.created_at.desc()))


def list_apps_by_org(org_id: str) -> List[Dict[str, Any]]:
    return db.fetch_all(apps.select().where(apps.c.org_id == org_id)
                        .order_by(apps.c.created_at.desc()))


def update_app(app_id: str, fields: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """按字段更新应用（服务端已做值校验与权限校验）。"""
    allowed = {"name", "description", "org_id", "scopes", "status",
               "quota_messages_per_day", "quota_searches_per_day",
               "budget_cny", "budget_tokens", "budget_action"}
    values = {k: v for k, v in (fields or {}).items() if k in allowed}
    if values:
        values["updated_at"] = dt.datetime.now(dt.timezone.utc)
        db.execute(apps.update().where(apps.c.id == app_id).values(**values))
    return get_app(app_id)


def delete_app(app_id: str) -> Optional[Dict[str, Any]]:
    """删除应用及其全部 Key（usage/tasks 历史保留 app_id 字符串作账本，不级联删除）。"""
    row = get_app(app_id)
    if row is None:
        return None
    db.execute(app_keys.delete().where(app_keys.c.app_id == app_id))
    db.execute(apps.delete().where(apps.c.id == app_id))
    return row


def app_key_counts() -> Dict[str, int]:
    rows = db.fetch_all(sa.select(app_keys.c.app_id, sa.func.count(app_keys.c.id).label("n"))
                        .group_by(app_keys.c.app_id))
    return {r["app_id"]: int(r["n"] or 0) for r in rows}


def _new_app_key_row(app_id: str, label: str = "",
                     expires_in_days: Optional[int] = None) -> tuple:
    plain = keys.new_app_key()
    kid = keys.new_id("app_key")
    db.execute(app_keys.insert().values(
        id=kid, app_id=app_id, label=(label or "").strip()[:64],
        key_hash=keys.hash_key(plain), key_prefix=keys.app_key_prefix(plain),
        status="active", expires_at=_expiry(_resolve_ttl(expires_in_days)),
    ))
    row = db.fetch_one(app_keys.select().where(app_keys.c.id == kid))
    return row, plain


def create_app_key(app_id: str, label: str = "",
                   expires_in_days: Optional[int] = None) -> Dict[str, Any]:
    """为应用签发一把新 Key（明文只返回这一次）。"""
    get_app_or_raise(app_id)
    row, plain = _new_app_key_row(app_id, label, expires_in_days)
    return {"key": row, "api_key": plain}


def list_app_keys(app_id: str) -> List[Dict[str, Any]]:
    return db.fetch_all(app_keys.select().where(app_keys.c.app_id == app_id)
                        .order_by(app_keys.c.created_at.asc()))


def get_app_key_row(app_id: str, key_id: str) -> Optional[Dict[str, Any]]:
    return db.fetch_one(app_keys.select().where(
        (app_keys.c.app_id == app_id) & (app_keys.c.id == key_id)))


def rotate_app_key(app_id: str, key_id: str, expires_in_days: Optional[int] = None,
                   grace_hours: Optional[int] = None) -> str:
    """轮换应用 Key：旧 Key 进入宽限期（prev_key_hash + prev_key_expires_at）。

    与用户 Key 轮换同一套语义：宽限期内新旧 Key 都可用，之后旧 Key 自动失效
    （避免"轮换瞬间接入方全部 401"）；已吊销的 Key 不可轮换。
    """
    row = get_app_key_row(app_id, key_id)
    if row is None:
        raise NotFound(f"应用 Key 不存在: {key_id}")
    if row.get("status") != "active":
        raise ValueError("已吊销的 Key 不能轮换，请新建一把")
    plain = keys.new_app_key()
    now = dt.datetime.now(dt.timezone.utc)
    grace = settings.key_grace_hours if grace_hours is None else grace_hours
    prev_hash = row.get("key_hash")
    prev_expiry = (now + dt.timedelta(hours=grace)) if (grace and prev_hash) else None
    db.execute(app_keys.update().where(app_keys.c.id == key_id).values(
        key_hash=keys.hash_key(plain),
        key_prefix=keys.app_key_prefix(plain),
        expires_at=_expiry(_resolve_ttl(expires_in_days)),
        prev_key_hash=prev_hash,
        prev_key_expires_at=prev_expiry,
    ))
    return plain


def revoke_app_key(app_id: str, key_id: str) -> Dict[str, Any]:
    """吊销应用 Key（立即失效：当前 Key 与宽限期旧 Key 一并失效；记录保留可审计）。"""
    row = get_app_key_row(app_id, key_id)
    if row is None:
        raise NotFound(f"应用 Key 不存在: {key_id}")
    db.execute(app_keys.update().where(app_keys.c.id == key_id).values(
        status="revoked", prev_key_hash=None, prev_key_expires_at=None))
    return get_app_key_row(app_id, key_id) or row


def get_app_by_key(plain: str) -> Optional[Dict[str, Any]]:
    """按明文应用 Key 找到 (key 行, app 行)。只对 active 且未过期 / 宽限期内的 Key 生效。

    返回 {"key": {...}, "app": {...}}（app 必须 status=active 才算有效）。
    """
    if not plain:
        return None
    now = dt.datetime.now(dt.timezone.utc)
    h = keys.hash_key(plain)
    row = db.fetch_one(
        app_keys.select().where(
            (app_keys.c.status == "active")
            & (
                ((app_keys.c.key_hash == h)
                 & ((app_keys.c.expires_at.is_(None)) | (app_keys.c.expires_at > now)))
                | ((app_keys.c.prev_key_hash == h)
                   & (app_keys.c.prev_key_expires_at.is_not(None))
                   & (app_keys.c.prev_key_expires_at > now))
            )
        )
    )
    if row is None:
        return None
    app = get_app(row["app_id"])
    if app is None or app.get("status") != "active":
        return None
    return {"key": row, "app": app}


def touch_app_key(key_id: str) -> None:
    """记录应用 Key 最后使用时间（同进程内 60s 节流，避免每个请求都写库）。"""
    now = time.time()
    if now - _APP_KEY_TOUCH.get(key_id, 0.0) < 60:
        return
    _APP_KEY_TOUCH[key_id] = now
    db.execute(app_keys.update().where(app_keys.c.id == key_id)
               .values(last_used_at=dt.datetime.now(dt.timezone.utc)))


# ---------------------------------------------------------------------------
# 成本中心（D5-6）：部门/应用月度预算聚合
# ---------------------------------------------------------------------------
def get_department_by_id(dept_id: str) -> Optional[Dict[str, Any]]:
    """按 id 取部门（跨组织唯一直查；预算判定用，调用方已持有用户的 dept_id）。"""
    return db.fetch_one(departments.select().where(departments.c.id == dept_id))


def list_all_departments() -> List[Dict[str, Any]]:
    """全部部门的预算视图基础数据（附带所属组织名，供 /v1/budgets 展示）。"""
    rows = db.fetch_all(
        sa.select(departments, orgs.c.name.label("org_name"))
        .select_from(departments.join(orgs, departments.c.org_id == orgs.c.id))
        .order_by(departments.c.org_id, departments.c.path))
    return [dict(r) for r in rows]


def _tokens_pair(rows: List[Dict[str, Any]]) -> tuple:
    ti = to = 0
    for r in rows:
        if r["kind"] == "token_input":
            ti = int(r["total"] or 0)
        elif r["kind"] == "token_output":
            to = int(r["total"] or 0)
    return ti, to


def dept_month_tokens(dept_id: str, since_dt: dt.datetime) -> tuple:
    """部门本月 token 用量（input, output）。

    口径（写清避免歧义）：该部门**当前成员**在 since_dt 之后产生的全部 token 消耗
    （含成员名下应用 Key 的消耗——应用以 owner 身份记账，owner 的 dept_id 即部门）；
    成员后来调离部门时，历史消耗按 users.dept_id 当前归属统计（与「成本中心看当前
    编制」口径一致；如需按发生时刻快照归属需额外记账列，当前不做）。
    """
    rows = db.fetch_all(
        sa.select(usage.c.kind, sa.func.sum(usage.c.amount).label("total"))
        .select_from(usage.join(users, usage.c.user_id == users.c.id))
        .where(users.c.dept_id == dept_id)
        .where(usage.c.kind.in_(["token_input", "token_output"]))
        .where(usage.c.created_at >= since_dt)
        .group_by(usage.c.kind))
    return _tokens_pair(rows)


def app_month_tokens(app_id: str, since_dt: dt.datetime) -> tuple:
    """应用本月 token 用量（input, output），按 usage.app_id 聚合。"""
    rows = db.fetch_all(
        sa.select(usage.c.kind, sa.func.sum(usage.c.amount).label("total"))
        .where(usage.c.app_id == app_id)
        .where(usage.c.kind.in_(["token_input", "token_output"]))
        .where(usage.c.created_at >= since_dt)
        .group_by(usage.c.kind))
    return _tokens_pair(rows)


# ---------------------------------------------------------------------------
# 内部辅助
# ---------------------------------------------------------------------------
def _role_in(org_id: str, user_id: str) -> Optional[str]:
    m = get_membership(org_id, user_id)
    return m["role"] if m else None


def _require_member(org_id: str, user_id: str) -> str:
    """确认 user 是 org 成员，返回其角色；否则 Forbidden。"""
    role = _role_in(org_id, user_id)
    if role is None:
        raise Forbidden(f"无权访问组织: {org_id}")
    return role
