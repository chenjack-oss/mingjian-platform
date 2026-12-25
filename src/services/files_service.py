# -*- coding: utf-8 -*-
"""上传文件服务（服务层拆分第四刀）：会话归属校验 → 落盘 → 记账 → 列表 / 下载定位。

从 `src/api/server.py` 迁出：
  - 上传：校验会话归属（复用 sessions_service.require_session）→ 大小上限 413 →
    basename 规范化（防路径穿越，兼容 Windows 反斜杠）→ 写盘 → files 表 + upload 用量；
  - 列表：按用户隔离（可选按会话过滤）；
  - 下载定位：不存在与越权统一 404「文件不存在」（不泄露存在性），磁盘丢失 410。
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Dict, Optional

from src.capabilities.files import (SUPPORTED_UPLOAD_EXTS, _safe_filename,
                                   is_uploaded_name, sanitize_upload_name)
from src.config import settings
from src.db import repo
from src.identity import keys
from src.identity.namespace import storage_dir
from src.services import sessions_service
from src.services.audit import user_audit
from src.services.common import serialize_row, serialize_rows
from src.services.errors import (BadRequestError, GoneError, NotFoundError,
                                 PayloadTooLargeError)

LIST_LIMIT_DEFAULT = 200
LIST_LIMIT_MAX = 500


def _mb(n: int) -> str:
    return f"{n / (1024 * 1024):.1f}MB"


def artifact_storage_bytes(user_id: str) -> int:
    """用户目录下**非上传原件**的磁盘占用（write_document 生成的 .md 产物等）。

    2026-12-23 审查：存储配额此前只统计 files 表（上传原件），产物不在任何配额里 ——
    `write_document` 可无限次落盘，`used_bytes` 恒为 0，单账号同样能把磁盘写满。
    口径：遍历 storage_root/<user_id>/ 下全部文件，排除 files 表已登记的上传原件
    （按解析后的绝对路径比对），其余一律算作产物占用（含磁盘残留的旧产物）。
    目录不存在 / 无权限读取时返回 0（不因统计失败阻断业务）。
    """
    root = Path(settings.storage_root) / user_id
    if not user_id or not root.is_dir():
        return 0
    recorded = set()
    try:
        for rec in repo.list_files(user_id):
            sp = rec.get("storage_path")
            if sp:
                try:
                    recorded.add(str(Path(sp).resolve()))
                except OSError:
                    pass
    except Exception:               # noqa: BLE001 无 DB 上下文（脚本自检）按无上传原件处理
        recorded = set()
    total = 0
    try:
        for p in root.rglob("*"):
            if not p.is_file():
                continue
            try:
                rp = str(p.resolve())
                if rp in recorded:
                    continue
                total += p.stat().st_size
            except OSError:
                continue
    except OSError:
        return total
    return total


def storage_quota_state(user_id: str) -> Dict[str, Any]:
    """个人存储配额快照：used = 上传原件（files 表）+ 生成产物（磁盘，排除上传原件）。

    返回里同时给出 upload_bytes / artifact_bytes 分解，便于用户看清占用来源；
    used_bytes 是两者之和（配额判定用这个数）。0 表示不限制。
    """
    limit_mb = max(0, int(settings.storage_quota_mb))
    limit_bytes = limit_mb * 1024 * 1024
    upload = int(repo.user_storage_bytes(user_id))
    artifact = artifact_storage_bytes(user_id)
    used = upload + artifact
    unlimited = limit_bytes <= 0
    return {
        "used_bytes": used,
        "upload_bytes": upload,
        "artifact_bytes": artifact,
        "limit_bytes": limit_bytes,
        "remaining_bytes": None if unlimited else max(0, limit_bytes - used),
        "unlimited": unlimited,
    }


def upload_file(user_id: str, session_id: str, filename: Optional[str],
                data: bytes) -> Dict[str, Any]:
    """保存上传文件：会话归属 → 大小上限 → 类型白名单 → 个人存储配额 → 落盘 → 记录 + upload 用量。"""
    sessions_service.require_session(user_id, session_id)

    max_bytes = settings.max_upload_mb * 1024 * 1024
    if len(data) > max_bytes:
        raise PayloadTooLargeError(f"文件超过 {settings.max_upload_mb}MB 上限")

    # 文件名规范化统一在 capabilities.files.sanitize_upload_name：
    # 取 basename（防 ../../ 路径穿越，统一反斜杠以兼容 Windows 客户端路径）、
    # 替换控制字符与文件系统保留字符、并按 UTF-8 字节限制长度（避免长中文名在
    # Linux ext4 255 字节上限处写盘 OSError → 500）。
    safe_name = sanitize_upload_name(filename or "unnamed")
    # 类型白名单：只收解析链路支持的类型（文本/办公文档）。不在白名单 → 400（不落盘），
    # 避免 png/exe/zip 这类「存得进、读不了」的文件占存储，也避免下载时按后缀猜 Content-Type。
    # 大小检查放在类型检查之前：超大文件优先按 413 处理（与既有行为/测试口径一致）。
    ext = os.path.splitext(safe_name)[1].lower()
    if ext not in SUPPORTED_UPLOAD_EXTS:
        raise BadRequestError(
            "不支持的文件类型" + (f"（{ext}）" if ext else "（缺少后缀）")
            + "：支持 txt / md / csv / json / pdf / docx / xlsx 等文档格式"
        )

    # 个人存储总量配额：单文件有 50MB 上限，但此前可无限次上传 → 磁盘可被单个账号写满。
    # 在落盘之前判断，超额直接 413，不写盘、不写 files 表、不记 upload 用量。
    quota = storage_quota_state(user_id)
    if not quota["unlimited"] and quota["used_bytes"] + len(data) > quota["limit_bytes"]:
        remaining = max(0, quota["limit_bytes"] - quota["used_bytes"])
        raise PayloadTooLargeError(
            f"个人存储空间不足：已用 {_mb(quota['used_bytes'])}"
            f"（上传 {_mb(quota['upload_bytes'])} + 生成产物 {_mb(quota['artifact_bytes'])}），"
            f"剩余 {_mb(remaining)}，本次 {_mb(len(data))}，上限 {settings.storage_quota_mb}MB；"
            "请删除不再需要的文件或会话后重试"
        )

    directory = Path(storage_dir(settings.storage_root, user_id, session_id))
    directory.mkdir(parents=True, exist_ok=True)
    fid = keys.new_id("file")
    path = directory / f"{fid}_{safe_name}"
    path.write_bytes(data)

    rec = repo.add_file(user_id, session_id, safe_name, str(path), len(data))
    repo.add_usage(user_id, "upload", 1, session_id=session_id)
    return {"file": serialize_row(rec)}


def list_files(user_id: str, session_id: Optional[str] = None,
               limit: int = LIST_LIMIT_DEFAULT) -> Dict[str, Any]:
    """当前用户的上传文件（新→旧，limit 收敛 1~500）；传 session_id 则只看该会话。

    同时返回个人存储配额快照 `storage`（used/limit/remaining/unlimited）。
    """
    safe = max(1, min(int(limit), LIST_LIMIT_MAX))
    return {
        "files": serialize_rows(repo.list_files(user_id, session_id, limit=safe)),
        "storage": storage_quota_state(user_id),
    }


def get_file_for_download(user_id: str, file_id: str) -> Dict[str, Any]:
    """定位待下载文件记录。

    不存在与越权统一 NotFoundError 404「文件不存在」（不泄露「它确实存在」）；
    记录在但磁盘文件丢失 → GoneError 410。
    """
    try:
        rec = repo.get_file(user_id, file_id)
    except (repo.NotFound, repo.Forbidden):
        raise NotFoundError("文件不存在")
    p = Path(rec["storage_path"])
    if not p.exists():
        raise GoneError("文件记录存在但磁盘上已丢失")
    return rec


# ---------------------------------------------------------------------------
# 生成产物（write_document 落盘的 .md）管理：列表 / 定位 / 单独删除
# 2026-12-24 审查：产物此前没有列表接口、也不能单独删 —— 配额被产物占满后只能删整个
# 会话或一键清空才能释放，用户看不到「当前会话到底生成了哪些文档」。
# 产物与上传原件同目录，靠「.md 后缀 + 非 f_<16hex>_ 上传落盘名」区分；
# 不能按上传落盘名下载/删除产物（否则绕过 files 表归属），统一走 resolve_artifact_path。
# ---------------------------------------------------------------------------
def resolve_artifact_path(user_id: str, session_id: str, filename: str) -> Path:
    """把「会话 + 产物文件名」解析为磁盘路径；非法名/上传文件冒名/不存在统一 404。

    规则与下载接口完全一致：`_safe_filename(name) == name`（拒绝路径穿越与非法字符）、
    必须是 `.md`、不能是上传文件落盘名（f_<16hex>_ 前缀）、解析后父目录必须是本会话目录。
    """
    name = _safe_filename(filename)
    if name != filename or not name.endswith(".md") or is_uploaded_name(name):
        raise NotFoundError("产物不存在")
    directory = Path(storage_dir(settings.storage_root, user_id, session_id)).resolve()
    p = (directory / name).resolve()
    if p.parent != directory or not p.is_file():
        raise NotFoundError("产物不存在")
    return p


def list_session_artifacts(user_id: str, session_id: str) -> Dict[str, Any]:
    """列出某会话磁盘上现存的生成产物（排除用户上传原件；按文件名排序）。

    2026-12-25 补对账：历史消息里引用了但磁盘已不存在的产物（例如本次改动前删除、
    缺失文件等），在此顺手补标 `deleted=True`（幂等，只写有变化的行），
    避免旧卡片一直可点、点了 404。
    """
    directory = Path(storage_dir(settings.storage_root, user_id, session_id))
    items = []
    total = 0
    if directory.is_dir():
        try:
            for p in directory.iterdir():
                if not p.is_file():
                    continue
                name = p.name
                if not name.endswith(".md") or is_uploaded_name(name):
                    continue
                try:
                    size = p.stat().st_size
                except OSError:
                    continue
                items.append({"name": name, "size": size})
                total += size
        except OSError:
            pass
    items.sort(key=lambda it: it["name"])
    present = {it["name"] for it in items}
    try:
        referenced = repo.list_referenced_artifact_names(user_id, session_id)
        missing = [n for n in referenced if n not in present]
        if missing:
            repo.mark_message_artifacts_deleted(user_id, session_id, missing)
    except Exception:               # noqa: BLE001 对账失败不影响产物列表返回
        pass
    return {"artifacts": items, "total_bytes": total}


def delete_session_artifact(user_id: str, session_id: str,
                            filename: str) -> Dict[str, Any]:
    """单独删除一个生成产物：删磁盘文件 + 标记历史消息引用 + 审计，立即释放配额。

    2026-12-25 补引用清理：删除后把本会话历史消息 `meta.artifacts` 里指向该文件的
    条目标记为 `deleted=True`（不改正文/不删条目），旧卡片不再可点出 404；
    返回 `messages_marked` 为被补标的消息条数。
    """
    p = resolve_artifact_path(user_id, session_id, filename)
    name = p.name
    try:
        size = p.stat().st_size
        p.unlink()
    except OSError:
        raise NotFoundError("产物不存在或无法删除")
    marked = 0
    try:
        marked = repo.mark_message_artifacts_deleted(user_id, session_id, [name])
    except Exception:               # noqa: BLE001 引用标记失败不阻断删除与配额释放
        marked = 0
    user_audit(user_id, "artifact_delete", target=name,
               detail=json.dumps({"session_id": session_id, "size": size,
                                  "messages_marked": marked}, ensure_ascii=False))
    return {"status": "deleted", "session_id": session_id, "artifact": name,
            "freed_bytes": size, "messages_marked": marked,
            "storage": storage_quota_state(user_id)}
