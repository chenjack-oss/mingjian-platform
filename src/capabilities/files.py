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
from typing import Any, Dict, List, Optional, Tuple

from langchain_core.tools import tool

from src import context
from src.capabilities import citation_guard
from src.config import settings
from src.identity.namespace import storage_dir

# 单次读取上限（字符）：超过会截断并明确告知模型/用户，而不是静默丢内容
MAX_READ_CHARS = int(os.getenv("MJ_FILE_READ_CHARS", "20000"))
# 解析大 Excel/PDF 时的保护上限，避免一个超大文件拖死进程
_MAX_EXTRACT_CHARS = 400_000

_TEXT_EXTS = {
    ".txt", ".md", ".markdown", ".csv", ".tsv", ".json", ".log",
    ".yaml", ".yml", ".xml", ".html", ".htm", ".ini", ".conf",
    ".py", ".js", ".ts", ".java", ".sql", ".sh",
}

# 上传入口白名单：与 extract_text 支持的文本/办公文档类型对齐（.xls 旧格式本身不支持解析，
# 但允许上传后在 read_uploaded_file 得到「请另存为 .xlsx」的明确提示，故单列）。
# 上传 API 在入口用它做 400 校验，避免任意二进制/可执行文件进存储、下载时按后缀猜 Content-Type。
SUPPORTED_UPLOAD_EXTS = frozenset(_TEXT_EXTS | {".pdf", ".docx", ".xlsx", ".xlsm", ".xls"})

_SAFE_NAME = re.compile(r"[^0-9A-Za-z\u4e00-\u9fff._-]+")
# 上传文件名里文件系统不允许的字符（含控制字符）：统一替换为 `_`，跨 Linux/Windows 一致。
# 注意与 `_safe_filename` 不同：上传保留用户原文件名（含空格/日文等），只清不可用字符。
_BAD_UPLOAD_CHARS = re.compile(r'[\x00-\x1f\x7f\\/:*?"<>|]+')
# 上传文件落盘名 = f_<16位hex>_<原文件名>（见 api/server.py upload_file）。
# 产物扫描/下载接口必须用它把「用户上传的 .md」排除掉，否则会被当成系统生成的文档。
_UPLOAD_NAME_RE = re.compile(r"^f_[0-9a-f]{16}_")
# 单个路径分量在 Linux ext4/XFS 与 Windows NTFS 上的上限都是 255（字节/字符）。
# 落盘名还带 `f_<16hex>_` 前缀（19 字节），故用户文件名控制 180 字节以内留足余量。
MAX_UPLOAD_NAME_BYTES = 180
# 产物文件名（_safe_filename）：120 字节 + 追加 `.md` / `_v2.md` 后缀仍远小于 255。
MAX_ARTIFACT_NAME_BYTES = 120


def is_uploaded_name(name: str) -> bool:
    """判断一个落盘文件名是不是用户上传的文件（而非 write_document 产物）。"""
    return bool(_UPLOAD_NAME_RE.match(name or ""))


def _cut_utf8(text: str, max_bytes: int) -> str:
    """按 UTF-8 字节数截断（不劈开多字节字符）。

    为什么必须按字节：Linux ext4 文件名上限是 **255 字节** 而非 255 字符 ——
    120 个汉字 = 360 字节，按字符截断在 Windows 本地看着没事（NTFS 按字符），
    到服务器上 write_bytes 直接 OSError ENAMETOOLONG → 500。
    """
    raw = (text or "").encode("utf-8")
    if len(raw) <= max_bytes:
        return text or ""
    return raw[:max(0, max_bytes)].decode("utf-8", errors="ignore")


def sanitize_upload_name(filename: str = "") -> str:
    """上传文件名规范化：basename → 非法/控制字符替换 → 保留扩展名并限制 UTF-8 字节数。

    2026-12-22 审查：此前只做 basename，长中文文件名（如 240 个汉字）落盘名超过
    Linux ext4 255 字节上限 → path.write_bytes 抛 OSError 未捕获 → 上传接口 500。
    """
    base = os.path.basename((filename or "").replace("\\", "/")).strip()
    base = _BAD_UPLOAD_CHARS.sub("_", base).strip()
    if base in ("", ".", ".."):
        base = "unnamed"
    stem, ext = os.path.splitext(base)
    # 扩展名超过 16 字节视为异常（不是正常后缀），丢弃以免截断后白名单误判
    if len(ext.encode("utf-8")) > 16:
        stem, ext = base, ""
    if len(base.encode("utf-8")) <= MAX_UPLOAD_NAME_BYTES:
        return base
    budget = MAX_UPLOAD_NAME_BYTES - len(ext.encode("utf-8"))
    stem = _cut_utf8(stem, budget).rstrip() or "file"
    return stem + ext


def _safe_filename(name: str) -> str:
    """只保留中英文数字与 . _ -，杜绝 ../ 这类路径穿越。

    先统一把反斜杠换成 `/` 再取 basename：os.path.basename 在 Linux 上**不认**
    Windows 分隔符，`C:\\Windows\\System32\\x` 会整串留下（CI Linux 实测踩到，
    本地 Windows 跑同一断言却是绿的）—— 跨平台行为必须一致。
    截断按 UTF-8 字节（`MAX_ARTIFACT_NAME_BYTES`）而不是字符，避免长中文名在
    Linux 上超过 255 字节上限导致写盘 OSError。
    """
    base = os.path.basename((name or "").replace("\\", "/")).strip()
    base = _SAFE_NAME.sub("_", base)
    if len(base.encode("utf-8")) > MAX_ARTIFACT_NAME_BYTES:
        stem, ext = os.path.splitext(base)
        if len(ext.encode("utf-8")) > 16:
            stem, ext = base, ""
        stem = _cut_utf8(stem, MAX_ARTIFACT_NAME_BYTES - len(ext.encode("utf-8")))
        base = stem + ext
    return base or "untitled.md"


def _session_dir() -> Path:
    uid = context.get_user_id() or "anonymous"
    sid = context.get_session_id() or "default"
    p = Path(storage_dir(settings.storage_root, uid, sid))
    p.mkdir(parents=True, exist_ok=True)
    return p


def _mb(n: int) -> str:
    return f"{n / (1024 * 1024):.1f}MB"


def _quota_exceeded_state(incoming_bytes: int) -> Optional[Dict[str, Any]]:
    """产物落盘前的个人存储配额判定；返回 None = 放行。

    配额口径与上传一致（上传原件 + 生成产物合计不超 `MJ_STORAGE_QUOTA_MB`）。
    没有请求用户上下文、或 DB 不可用（脚本自检直接调 write_document）时不拦 ——
    配额是资源治理，不是安全边界，宁可放行也不让脚本/工具因统计失败不可用。
    """
    uid = context.get_user_id() or ""
    if not uid:
        return None
    try:
        from src.services import files_service
        state = files_service.storage_quota_state(uid)
    except Exception:               # noqa: BLE001 无 DB 上下文不拦
        return None
    if state["unlimited"] or state["used_bytes"] + incoming_bytes <= state["limit_bytes"]:
        return None
    return state


def _decode_bytes(data: bytes) -> str:
    """文本解码：UTF-8（含 BOM）优先，失败回退 GB18030（Windows 中文文本常见）。"""
    for enc in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def extract_text(path: Path) -> str:
    """按扩展名抽取文件文本。解析失败抛异常，由调用方转成明确错误信息。"""
    suffix = path.suffix.lower()
    if suffix in _TEXT_EXTS:
        return _decode_bytes(path.read_bytes())

    if suffix == ".pdf":
        from pypdf import PdfReader
        reader = PdfReader(str(path))
        out: List[str] = []
        total = 0
        for i, page in enumerate(reader.pages):
            txt = (page.extract_text() or "").strip()
            if not txt:
                continue
            block = f"--- 第 {i + 1} 页 ---\n{txt}"
            out.append(block)
            total += len(block)
            if total >= _MAX_EXTRACT_CHARS:
                break
        return "\n\n".join(out)

    if suffix == ".docx":
        from docx import Document
        doc = Document(str(path))
        out: List[str] = []
        for para in doc.paragraphs:
            t = (para.text or "").strip()
            if t:
                out.append(t)
        for ti, table in enumerate(doc.tables):
            out.append(f"--- 表格 {ti + 1} ---")
            for row in table.rows:
                cells = [(c.text or "").strip().replace("\n", " ") for c in row.cells]
                if any(cells):
                    out.append(" | ".join(cells))
            if sum(len(x) for x in out) >= _MAX_EXTRACT_CHARS:
                break
        return "\n".join(out)

    if suffix in (".xlsx", ".xlsm"):
        from openpyxl import load_workbook
        wb = load_workbook(filename=str(path), read_only=True, data_only=True)
        out: List[str] = []
        total = 0
        try:
            for ws in wb.worksheets:
                out.append(f"--- 工作表：{ws.title} ---")
                for row in ws.iter_rows(values_only=True):
                    vals = ["" if v is None else str(v) for v in row]
                    while vals and vals[-1] == "":
                        vals.pop()
                    if not vals:
                        continue
                    line = " | ".join(vals)
                    out.append(line)
                    total += len(line) + 1
                    if total >= _MAX_EXTRACT_CHARS:
                        break
                if total >= _MAX_EXTRACT_CHARS:
                    break
        finally:
            try:
                wb.close()
            except Exception:  # noqa: BLE001
                pass
        return "\n".join(out)

    if suffix == ".xls":
        raise ValueError("旧版 .xls 暂不支持，请另存为 .xlsx 后重新上传")

    # 未知后缀：能当文本读就给文本，二进制明确报错，不返回乱码
    data = path.read_bytes()
    if b"\x00" in data[:4096]:
        raise ValueError(f"暂不支持解析 {suffix or '该'} 格式的文件（支持 txt/md/csv/json/pdf/docx/xlsx）")
    return _decode_bytes(data)


def _resolve_uploaded(filename: str) -> Tuple[Path, str]:
    """把用户/模型给的文件名解析成磁盘路径：优先按 files 表里的**原始文件名**匹配。

    存储名是 f_<hex>_<原文件名>，对模型必须只暴露原始文件名，避免回答里念出内部前缀。
    也兼容直接传存储名（旧行为/排障）。
    """
    raw = (filename or "").strip()
    # 同 _safe_filename：统一分隔符后再取 basename，避免 Linux 下 Windows 路径整串保留
    base = os.path.basename(raw.replace("\\", "/"))
    try:
        from src.db import repo
        uid = context.get_user_id()
        sid = context.get_session_id()
        if uid and sid:
            for rec in repo.list_files(uid, sid):
                sp = Path(rec["storage_path"])
                if rec["filename"] == base or sp.name == base:
                    if sp.exists():
                        return sp, rec["filename"]
    except Exception:  # noqa: BLE001 无 DB 上下文（脚本自检）走目录
        pass
    return _session_dir() / _safe_filename(base), base


@tool
def list_my_files() -> Dict[str, Any]:
    """列出当前会话里已上传的文件（返回原始文件名，可直接传给 read_uploaded_file）。"""
    files: List[Dict[str, Any]] = []
    try:
        from src.db import repo
        uid = context.get_user_id()
        sid = context.get_session_id()
        if uid and sid:
            for rec in repo.list_files(uid, sid):
                sp = Path(rec["storage_path"])
                if sp.exists():
                    files.append({
                        "name": rec["filename"],
                        "size": int(rec["size"] or sp.stat().st_size),
                    })
    except Exception:  # noqa: BLE001
        files = []
    if not files:
        # 无 DB 场景兜底：只列上传文件（f_ 前缀），不把生成产物当上传文件
        d = _session_dir()
        for p in sorted(d.iterdir()):
            if p.is_file() and is_uploaded_name(p.name):
                files.append({"name": p.name, "size": p.stat().st_size})
    return {"count": len(files), "files": files}


@tool
def read_uploaded_file(filename: str) -> str:
    """读取当前会话中已上传的文件内容。传入 list_my_files 返回的文件名（不要带路径）。

    支持 txt / md / csv / json / pdf / docx / xlsx 等常见格式；
    超过 20000 字会截断并在开头明确说明。
    """
    p, display = _resolve_uploaded(filename)
    if not p.exists():
        return f"文件不存在：{filename}。可用文件请先用 list_my_files 查看。"
    try:
        text = extract_text(p)
    except Exception as e:  # noqa: BLE001
        return f"读取失败：{display}：{e}"
    if not text.strip():
        return f"文件 {display} 解析后没有可读文本（可能是扫描件或空文档）。"
    note = ""
    if len(text) > MAX_READ_CHARS:
        note = (f"（文档 {display} 共约 {len(text)} 字，以下为前 {MAX_READ_CHARS} 字；"
                f"内容已截断，如需完整内容请拆分文件或分段提问）\n\n")
        text = text[:MAX_READ_CHARS]
    # D8-9 补口：上传文件解析后的文本进模型上下文之前过输出闸门（本地确定性规则）——
    # 原始文件本身保持原样（用户下载自己的原件不改写），只在「进上下文」这一层拦截/脱敏。
    from src.governance import content as content_gate
    res = content_gate.gate_sync(text, "output",
                                 user_id=context.get_user_id() or "",
                                 session_id=context.get_session_id() or "")
    if res.action == "block":
        return f"文件 {display} 未通过内容安全审核（命中禁止内容），已拦截，不返回正文。"
    if res.action == "mask":
        text = res.text
        note = ("（内容安全：已按输出策略对文档中的敏感个人信息脱敏）\n" + note)
    return note + text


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
    同名文件已存在时不会覆盖，会自动追加 _v2 / _v3 版本后缀（返回的 filename
    才是最终文件名，回复时以它为准）。
    返回 filename / chars / coverage / versioned 等；回复时告诉用户文件名并给摘要即可，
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

    # D8-9 补口：生成产物（write_document 落盘的 Markdown）过输出闸门 ——
    # 此前只闸了聊天回答 / 任务结果，产物正文（来自 RAG 文档、记忆、模型生成）原样落盘可下载。
    # 写入是同步边界（工具函数），走 gate_sync：本地确定性规则（PII / 词表）+ 留痕；
    # block 不落盘（返回明确错误给模型），mask 脱敏后再写。历史产物下载时再按当前策略重判。
    from src.governance import content as content_gate
    gate = content_gate.gate_sync(full, "output",
                                  user_id=context.get_user_id() or "",
                                  session_id=context.get_session_id() or "")
    if gate.action == "block":
        return {
            "ok": False,
            "blocked": True,
            "filename": name,
            "error": "内容未通过内容安全审核（命中禁止内容），未写入文件",
            "safety": gate.to_meta(),
        }
    safety = gate.to_meta()
    if gate.action == "mask":
        full = gate.text

    # 个人存储配额：产物与上传原件共用同一份额度（此前产物完全不在配额里 → 可无限落盘）。
    # 放在闸门之后、落盘之前：被内容闸门拦截的文档本就不该消耗额度。
    payload_bytes = len(full.encode("utf-8"))
    quota_state = _quota_exceeded_state(payload_bytes)
    if quota_state is not None:
        remaining = max(0, quota_state["limit_bytes"] - quota_state["used_bytes"])
        return {
            "ok": False,
            "quota_exceeded": True,
            "filename": name,
            "error": (
                f"个人存储空间不足，文件未写入：已用 {_mb(quota_state['used_bytes'])}"
                f"（上传 {_mb(quota_state['upload_bytes'])} + 生成产物 {_mb(quota_state['artifact_bytes'])}），"
                f"剩余 {_mb(remaining)}，本次 {_mb(payload_bytes)}，"
                f"上限 {settings.storage_quota_mb}MB；"
                "请提示用户删除不再需要的文件或会话后重试（可先把正文直接贴在回复里）"
            ),
            "storage": quota_state,
        }

    d = _session_dir()
    # 同名产物不覆盖：同一会话里第二次写 report.md 时改为 report_v2.md，
    # 旧版本保留可下载（否则「重新生成/再写一版」会把上一版悄悄吃掉）。
    final_name = name
    versioned = False
    if (d / name).exists():
        stem = name[:-3] if name.endswith(".md") else name
        i = 2
        while (d / f"{stem}_v{i}.md").exists():
            i += 1
        final_name = f"{stem}_v{i}.md"
        versioned = True
    p = d / final_name
    p.write_text(full, encoding="utf-8")
    try:
        from src.capabilities import artifact_probe
        artifact_probe.add(final_name, p.stat().st_size)
    except Exception:  # noqa: BLE001 探针失败不影响写文档
        pass

    # 不返回服务器绝对路径：工具结果会进模型上下文与 trace，属于内部路径泄露。
    out = {
        "ok": True,
        "filename": final_name,
        "requested_filename": name,
        "versioned": versioned,
        "overwritten": False,
        "chars": len(full),
        "citation_total": result["total"],
        "citation_verified": result["verified"],
        "coverage": result["coverage"],
        "unverified": result["unverified"],
    }
    if safety:
        out["safety"] = safety
    return out
