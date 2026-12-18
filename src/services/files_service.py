# -*- coding: utf-8 -*-
"""上传文件服务（服务层拆分第四刀）：会话归属校验 → 落盘 → 记账 → 列表 / 下载定位。

从 `src/api/server.py` 迁出：
  - 上传：校验会话归属（复用 sessions_service.require_session）→ 大小上限 413 →
    basename 规范化（防路径穿越，兼容 Windows 反斜杠）→ 写盘 → files 表 + upload 用量；
  - 列表：按用户隔离（可选按会话过滤）；
  - 下载定位：不存在与越权统一 404「文件不存在」（不泄露存在性），磁盘丢失 410。
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Dict, Optional

from src.capabilities.files import SUPPORTED_UPLOAD_EXTS
from src.config import settings
from src.db import repo
from src.identity import keys
from src.identity.namespace import storage_dir
from src.services import sessions_service
from src.services.common import serialize_row, serialize_rows
from src.services.errors import (BadRequestError, GoneError, NotFoundError,
                                 PayloadTooLargeError)


def upload_file(user_id: str, session_id: str, filename: Optional[str],
                data: bytes) -> Dict[str, Any]:
    """保存上传文件：会话归属 → 大小上限 → 安全文件名 + 类型白名单 → 落盘 → 记录 + upload 用量。"""
    sessions_service.require_session(user_id, session_id)

    max_bytes = settings.max_upload_mb * 1024 * 1024
    if len(data) > max_bytes:
        raise PayloadTooLargeError(f"文件超过 {settings.max_upload_mb}MB 上限")

    # 文件名只取 basename，防止 ../../ 这类路径穿越写进存储路径。
    # 统一把反斜杠换成 `/`：Linux 上 os.path.basename 不认 Windows 分隔符
    # （浏览器/客户端传 `C:\dir\a.pdf` 时整串会被当作文件名留下）。
    safe_name = os.path.basename((filename or "unnamed").replace("\\", "/")) or "unnamed"
    # 类型白名单：只收解析链路支持的类型（文本/办公文档）。不在白名单 → 400（不落盘），
    # 避免 png/exe/zip 这类「存得进、读不了」的文件占存储，也避免下载时按后缀猜 Content-Type。
    # 大小检查放在类型检查之前：超大文件优先按 413 处理（与既有行为/测试口径一致）。
    ext = os.path.splitext(safe_name)[1].lower()
    if ext not in SUPPORTED_UPLOAD_EXTS:
        raise BadRequestError(
            "不支持的文件类型" + (f"（{ext}）" if ext else "（缺少后缀）")
            + "：支持 txt / md / csv / json / pdf / docx / xlsx 等文档格式"
        )

    directory = Path(storage_dir(settings.storage_root, user_id, session_id))
    directory.mkdir(parents=True, exist_ok=True)
    fid = keys.new_id("file")
    path = directory / f"{fid}_{safe_name}"
    path.write_bytes(data)

    rec = repo.add_file(user_id, session_id, safe_name, str(path), len(data))
    repo.add_usage(user_id, "upload", 1, session_id=session_id)
    return {"file": serialize_row(rec)}


def list_files(user_id: str, session_id: Optional[str] = None) -> Dict[str, Any]:
    """当前用户的上传文件（新→旧）；传 session_id 则只看该会话。"""
    return {"files": serialize_rows(repo.list_files(user_id, session_id))}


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
