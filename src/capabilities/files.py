"""
文件能力：读取用户上传文件 / 写文档（带引用溯源校验）

相比旧项目的两点改动：
1. **路径从"客户端可控"改成"服务端派生"**：
   旧项目是把文件名直接拼进路径，这里一律走 namespace.storage_dir(user, session)，
   工具层没有任何办法访问到别人的目录。
2. **写文档前强制做引用校验**：
   调用 citation_guard 比对正文 URL 与本次检索登记的真实 URL，
   覆盖率与可疑链接会以「引用溯源校验」章节追加进文档 —— 不静默删改。

注意：**模型自己决定要不要调 write_document**。
旧项目是 prompt 强制"正文不少于 1000 字 + 必须生成文件"，
这就是"永远在出调研报告"的直接原因；本平台把开关交回模型。
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Dict, List

from langchain_core.tools import tool

from src import context
from src.capabilities import citation_guard
from src.config import settings
from src.identity.namespace import storage_dir

_SAFE_NAME = re.compile(r"[^0-9A-Za-z\u4e00-\u9fff._-]+")
# 上传文件落盘名 = f_<16位hex>_<原文件名>（见 api/server.py upload_file）。
# 产物扫描/下载接口必须用它把「用户上传的 .md」排除掉，否则会被当成系统生成的文档。
_UPLOAD_NAME_RE = re.compile(r"^f_[0-9a-f]{16}_")


def is_uploaded_name(name: str) -> bool:
    """判断一个落盘文件名是不是用户上传的文件（而非 write_document 产物）。"""
    return bool(_UPLOAD_NAME_RE.match(name or ""))


def _safe_filename(name: str) -> str:
    """只保留中英文数字与 . _ -，杜绝 ../ 这类路径穿越。"""
    base = os.path.basename(name or "").strip()
    base = _SAFE_NAME.sub("_", base)
    return base[:120] or "untitled.md"


def _session_dir() -> Path:
    uid = context.get_user_id() or "anonymous"
    sid = context.get_session_id() or "default"
    p = Path(storage_dir(settings.storage_root, uid, sid))
    p.mkdir(parents=True, exist_ok=True)
    return p


@tool
def list_my_files() -> Dict[str, Any]:
    """列出当前会话里已上传的文件（只有本用户本会话的）。"""
    d = _session_dir()
    files: List[Dict[str, Any]] = []
    for p in sorted(d.iterdir()):
        if p.is_file():
            files.append({"name": p.name, "size": p.stat().st_size})
    return {"count": len(files), "files": files}


@tool
def read_uploaded_file(filename: str) -> str:
    """读取当前会话中已上传的文件内容。传入文件名即可（不要带路径）。"""
    p = _session_dir() / _safe_filename(filename)
    if not p.exists():
        return f"文件不存在：{filename}。可用文件请先用 list_my_files 查看。"
    try:
        return p.read_text(encoding="utf-8", errors="ignore")[:20000]
    except Exception as e:
        return f"读取失败：{type(e).__name__} {e}"


@tool
def write_document(filename: str, title: str, content: str) -> Dict[str, Any]:
    """
    把内容写成 Markdown 文件并落盘，返回给用户下载。

    **什么时候必须调用**：用户明确要文件时 —— 「给我 md 文件」「导出 md」
    「下载 / 保存成文件」「整理成文档」「写一份报告」「生成文档」等。
    只在回复里贴一段 Markdown **不算交付文件**，必须调用本工具落盘。
    如果用户只是说「用 Markdown / md 格式回答」，那是排版要求，
    直接在回复里输出 Markdown，不要调用本工具。

    落盘前会自动做引用溯源校验，并在文末追加「引用溯源校验」章节。
    返回 filename / chars / coverage 等；回复时告诉用户文件名并给摘要即可，
    不要把全文再贴一遍。

    :param filename: 文件名，例如 调研报告.md（缺 .md 后缀会自动补上）
    :param title:   文档标题
    :param content: 正文（Markdown）
    """
    name = _safe_filename(filename)
    if not name.endswith(".md"):
        name += ".md"

    result = citation_guard.verify_citations(content, context.citation_key())
    body = content or ""
    # 无条件追加，不是笔误：total == 0 恰恰是最危险的盲区 —— 模型用「来源名 + 日期」
    # 代替完整 URL 时，看着有引用但点不开，等同不可溯源。build_audit_section 对
    # 0 条会输出专门的盲区提示，所以这里不能写成 `if total > 0`。
    audit = citation_guard.build_audit_section(result)
    if body.lstrip().startswith("# "):
        # 模型写正文时已经带了 H1 —— 再拼一个 "# title" 会出现双标题（实测踩到）
        full = body + audit
    else:
        full = f"# {title}\n\n{body}" + audit
    p = _session_dir() / name
    p.write_text(full, encoding="utf-8")

    return {
        "ok": True,
        "path": str(p),
        "filename": name,
        "chars": len(full),
        "citation_total": result["total"],
        "citation_verified": result["verified"],
        "coverage": result["coverage"],
        "unverified": result["unverified"],
    }
