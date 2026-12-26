# -*- coding: utf-8 -*-
"""数据治理服务：会话/文件删除联动清理 + 个人数据导出/一键清空（P2 自助数据治理）。

## 解决的真实缺口（2026-12-17 审查）

1. `DELETE /v1/sessions/{sid}` 只删了 messages/files/sessions 三张表的行：
   - 残留 feedback 行（Postgres 上 feedback.message_id 有外键，删 messages 直接 FK violation）；
   - 残留 tasks 行（tasks.session_id 有外键，删 sessions 直接 FK violation）→ 带任务/反馈的
     会话在生产 Postgres 上**删不掉**；
   - 磁盘上的上传文件与生成产物目录不删（孤儿文件永久占盘）；
   - 从该会话提炼的长期记忆（`memories.source_session`）不删 → 会话删了事实仍被召回注入；
   - 没有审计留痕。
2. `DELETE /v1/files/{id}` 只删库与文件，不写审计。
3. 没有用户自助的数据导出/清空入口（隐私合规基本能力）。

## 边界（诚实）

- 清空/删除只处理**个人工作区**数据；账号与 API Key、用量账本（计费）、审计日志、
  组织/应用配置**保留**（账本与合规留痕不可篡改）。实体图谱（entities）归个人工作区，
  随派生记忆清理：记忆删除/会话删除/清空后，不再被任何记忆引用的实体一并回收。
- 语义缓存（Redis）按 user_id 隔离、按 query 键控，不随会话删除逐条失效（TTL 到期自动过期）。
- 运行中的异步任务若所属会话被删，任务行一并删除，worker 后续落库会失败（日志可见）。
"""
from __future__ import annotations

import datetime as dt
import json
import shutil
from pathlib import Path
from typing import Any, Dict

from src.config import settings
from src.db import repo
from src.identity.namespace import make_thread_id, storage_dir
from src.services.audit import user_audit
from src.services.common import (public_user, serialize_row, serialize_rows)
from src.services.errors import (BadRequestError, ForbiddenError, NotFoundError)


def _inside(root: Path, target: Path) -> bool:
    """target 必须严格位于 root 之下（防止误删整个存储根/越界路径）。"""
    try:
        rp, tp = root.resolve(), target.resolve()
    except OSError:
        return False
    return tp != rp and rp in tp.parents


def _rmtree_within(root: str, target: Path) -> bool:
    """在 root 之内递归删除目录；越界/不存在返回 False（不抛）。"""
    root_p = Path(root)
    if not _inside(root_p, target):
        return False
    if not target.exists():
        return False
    shutil.rmtree(target, ignore_errors=True)
    return not target.exists()


def _unlink_within(root: str, file_path: str) -> bool:
    """只删除 storage_root 之内的文件（防御性：库里路径异常也删不到系统文件）。"""
    if not file_path:
        return False
    p = Path(file_path)
    if not _inside(Path(root), p):
        return False
    try:
        p.unlink(missing_ok=True)
    except OSError:
        return False
    return True


def delete_session(user_id: str, session_id: str) -> Dict[str, Any]:
    """删除会话：库内级联（含反馈/任务/派生记忆）+ 磁盘目录 + 引用注册表 + 审计。"""
    try:
        repo.get_session(user_id, session_id)
    except repo.NotFound:
        raise NotFoundError("会话不存在")
    except repo.Forbidden:
        raise ForbiddenError("无权访问该会话")

    counts = repo.delete_session(user_id, session_id)
    disk_removed = _rmtree_within(
        settings.storage_root,
        Path(storage_dir(settings.storage_root, user_id, session_id)))
    try:
        from src.capabilities import citation_guard
        citation_guard.clear(make_thread_id(user_id, session_id))
    except Exception:               # noqa: BLE001 清理失败不影响删除主流程
        pass
    user_audit(user_id, "session_delete", target=session_id,
               detail=json.dumps({**counts, "disk_removed": disk_removed},
                                 ensure_ascii=False))
    return {"status": "deleted", "session_id": session_id, "deleted": counts}


def delete_file(user_id: str, file_id: str) -> Dict[str, Any]:
    """删除上传文件记录 + 磁盘文件 + `file_delete` 审计（不存在/越权统一 404）。"""
    try:
        rec = repo.get_file(user_id, file_id)
    except (repo.NotFound, repo.Forbidden):
        raise NotFoundError("文件不存在")
    disk_removed = _unlink_within(settings.storage_root, rec.get("storage_path") or "")
    repo.delete_file(user_id, file_id)
    user_audit(user_id, "file_delete", target=file_id,
               detail=f"size={rec.get('size', 0)}; disk_removed={disk_removed}")
    return {"status": "deleted", "file_id": file_id}


# 导出单次条数上限（避免一次导出把响应/内存打爆）。超出时不再静默截断：
# 导出结果里用 totals / truncated 显式标出「导出了多少 / 实际共有多少 / 上限多少」。
# 2026-12-26：上限不再写死，改由 settings.export_limit_*（环境变量 MJ_EXPORT_LIMIT_*）
# 配置；export_limits() 每次调用实时读 settings 并收敛到 EXPORT_LIMIT_BOUNDS。
EXPORT_LIMIT_DEFAULTS = {"tasks": 1000, "entities": 2000, "memories": 1000, "feedback": 500}
# 上界与 repo 层硬顶对齐：list_entities / list_feedback_for_user 内部最多返回 5000 行，
# 配置超过 5000 只会让「声明上限」与「实际执行上限」不一致，所以这里直接夹住。
EXPORT_LIMIT_BOUNDS = {"tasks": (1, 10000), "entities": (1, 5000),
                       "memories": (1, 10000), "feedback": (1, 5000)}


def export_limits() -> Dict[str, int]:
    """当前生效的导出单次上限（每次调用读 settings；非法值回落默认值，越界夹到上/下界）。"""
    configured = {
        "tasks": settings.export_limit_tasks,
        "entities": settings.export_limit_entities,
        "memories": settings.export_limit_memories,
        "feedback": settings.export_limit_feedback,
    }
    out: Dict[str, int] = {}
    for key, (lo, hi) in EXPORT_LIMIT_BOUNDS.items():
        try:
            val = int(configured[key])
        except (TypeError, ValueError):
            val = EXPORT_LIMIT_DEFAULTS[key]
        out[key] = max(lo, min(val, hi))
    return out


def export_user_data(user_id: str) -> Dict[str, Any]:
    """导出当前用户全部个人工作区数据（JSON 可序列化；不含任何密钥/哈希/服务器路径）。

    2026-12-19 补对称性：此前漏了异步任务（tasks：用户提交的调研提问/结果/错误）与
    实体图谱（entities：从对话提炼的人名/项目名等），而 purge 会删它们 ——
    「导出里没有、清空时被删」对不上账。内部字段（celery_id / dedupe_key）不外泄。

    2026-12-23 补口径：memories 此前在数据里但不在 counts 里；tasks/entities/memories/
    feedback 超出单次上限时静默截断（1005 条记忆只导出 1000 条，响应里看不出）。
    现在 counts 补 memories，新增 totals（真实总数）与 truncated（被截断集合的
    导出数/总数/上限），前端导出提示同步告警。
    """
    user = repo.get_user_by_id(user_id)
    if user is None:
        raise NotFoundError("用户不存在")

    sessions_out = []
    for s in repo.list_sessions(user_id, status=None):
        msgs = repo.list_messages(user_id, s["id"], limit=0)
        sessions_out.append({
            "session": serialize_row(s),
            "messages": serialize_rows(msgs),
        })

    files_out = []
    for f in repo.list_files(user_id):
        row = serialize_row(f) or {}
        row.pop("storage_path", None)       # 不外泄服务器路径
        files_out.append(row)

    limits = export_limits()
    tasks_out = []
    for t in repo.list_tasks(user_id, limit=limits["tasks"]):
        row = serialize_row(t) or {}
        row.pop("celery_id", None)          # 内部执行句柄
        row.pop("dedupe_key", None)         # 内部幂等键
        tasks_out.append(row)

    entities_out = serialize_rows(
        repo.list_entities(user_id, limit=limits["entities"]))
    feedback_out = serialize_rows(
        repo.list_feedback_for_user(user_id, limit=limits["feedback"]))
    memories_out = serialize_rows(
        repo.list_memories(user_id, scope="user", limit=limits["memories"]))

    counts = {
        "sessions": len(sessions_out),
        "messages": sum(len(x["messages"]) for x in sessions_out),
        "files": len(files_out),
        "feedback": len(feedback_out),
        "memories": len(memories_out),
        "tasks": len(tasks_out),
        "entities": len(entities_out),
    }
    # 有上限的集合：真实总数取 DB count（sessions/messages/files 无上限，与 counts 恒等）
    true_totals = repo.export_totals(user_id)
    totals = {**counts, **true_totals}
    truncated = {
        key: {"exported": counts[key], "total": totals[key], "limit": limit}
        for key, limit in limits.items()
        if totals[key] > counts[key]
    }
    note = ("仅含当前用户个人工作区数据；不含 API Key（系统只存哈希）、"
            "不含服务器存储路径、不含内部任务句柄/幂等键、不含组织/应用共享配置")
    if truncated:
        parts = "、".join(
            f"{k} 已导出 {v['exported']} / 共 {v['total']}（上限 {v['limit']}）"
            for k, v in truncated.items())
        note += f"。注意：部分集合超出单次导出上限被截断 —— {parts}；完整条数见 totals"
    return {
        "format": "mingjian.user_export.v1",
        "exported_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "user": public_user(user),
        "sessions": sessions_out,
        "files": files_out,
        "feedback": feedback_out,
        "memories": memories_out,
        "tasks": tasks_out,
        "entities": entities_out,
        "usage": repo.usage_summary(user_id),
        "counts": counts,
        "totals": totals,
        "truncated": truncated,
        "export_limits": limits,
        "note": note,
    }


def purge_user_data(user_id: str, confirm: str) -> Dict[str, Any]:
    """一键清空个人工作区数据（需 confirm == "DELETE" 防误触）。

    删除：会话/消息/反馈/上传文件（记录+磁盘目录）/异步任务/个人长期记忆与
    记忆提取进度/不再被引用的实体；保留账号与 Key、用量账本、审计日志、组织与应用配置。
    """
    if (confirm or "").strip() != "DELETE":
        raise BadRequestError('清空操作不可恢复：请在请求体传 {"confirm": "DELETE"} 确认')
    if repo.get_user_by_id(user_id) is None:
        raise NotFoundError("用户不存在")

    counts = repo.purge_user_data(user_id)
    disk_removed = _rmtree_within(
        settings.storage_root, Path(settings.storage_root) / user_id)
    user_audit(user_id, "data_purge", target=user_id,
               detail=json.dumps({**counts, "disk_removed": disk_removed},
                                 ensure_ascii=False))
    return {
        "status": "purged",
        "deleted": counts,
        "disk_removed": disk_removed,
        "retained": ["account", "api_key", "usage", "audit", "orgs", "apps"],
        "note": "已清空个人工作区数据；账号/Key、用量账本、审计日志、组织与应用配置保留",
    }
