# -*- coding: utf-8 -*-
"""上传文件能力单测：原始文件名映射 + PDF/DOCX/XLSX/CSV/GBK 解析 + 截断提示。"""
import io
import os
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    db_file = tmp_path / "test_files.db"
    storage = tmp_path / "files"
    monkeypatch.setenv("MJ_DB_URL", f"sqlite:///{db_file}")
    monkeypatch.setenv("MJ_STORAGE_ROOT", str(storage))
    from src import config as _cfg
    monkeypatch.setattr(_cfg.settings, "db_url", f"sqlite:///{db_file}")
    monkeypatch.setattr(_cfg.settings, "storage_root", str(storage))
    from src.db import engine as dbeng
    dbeng._engine = None
    dbeng._initialized = False
    dbeng.init_db()
    yield
    dbeng._engine = None
    dbeng._initialized = False


def _seed():
    from src.db import repo
    from src.identity.namespace import storage_dir
    from src.config import settings
    u = repo.create_user("alice")["user"]
    sid = repo.create_session(u["id"], "t")["id"]
    d = Path(storage_dir(settings.storage_root, u["id"], sid))
    d.mkdir(parents=True, exist_ok=True)
    return u, sid, d


def _register(u, sid, d, filename, data: bytes):
    """模拟 /v1/sessions/{sid}/files：存储名 f_<16hex>_<原名>，files 表存原名。"""
    from src.db import repo
    stored = d / f"f_0123456789abcdef_{filename}"
    stored.write_bytes(data)
    repo.add_file(u["id"], sid, filename, str(stored), len(data))
    return stored


def _call_with_ctx(uid, sid, fn, *args, **kwargs):
    from src import context
    with context.bind(user_id=uid, session_id=sid):
        return fn(*args, **kwargs)


def test_list_my_files_returns_original_name_and_read_by_original():
    from src.capabilities import files as F
    u, sid, d = _seed()
    _register(u, sid, d, "会议纪要.txt", "第一行\n第二行".encode("utf-8"))
    out = _call_with_ctx(u["id"], sid, F.list_my_files.func)
    assert out["count"] == 1
    assert out["files"][0]["name"] == "会议纪要.txt"
    txt = _call_with_ctx(u["id"], sid, F.read_uploaded_file.func, "会议纪要.txt")
    assert "第一行" in txt and "第二行" in txt
    # 兼容旧行为：传存储名也能读到
    txt2 = _call_with_ctx(u["id"], sid, F.read_uploaded_file.func,
                          "f_0123456789abcdef_会议纪要.txt")
    assert "第一行" in txt2


def test_gbk_text_decoding():
    from src.capabilities import files as F
    u, sid, d = _seed()
    _register(u, sid, d, "gbk.csv", "姓名,部门\n张三,财务部\n".encode("gb18030"))
    txt = _call_with_ctx(u["id"], sid, F.read_uploaded_file.func, "gbk.csv")
    assert "张三" in txt and "财务部" in txt


def test_binary_unknown_format_gives_clear_error():
    from src.capabilities import files as F
    u, sid, d = _seed()
    _register(u, sid, d, "scan.png", b"\x89PNG\r\n\x1a\n" + b"\x00" * 64)
    txt = _call_with_ctx(u["id"], sid, F.read_uploaded_file.func, "scan.png")
    assert "读取失败" in txt and "暂不支持解析" in txt


def test_truncation_notice(monkeypatch):
    from src.capabilities import files as F
    monkeypatch.setattr(F, "MAX_READ_CHARS", 10)
    u, sid, d = _seed()
    _register(u, sid, d, "long.txt", ("一二三四五六七八九十" * 3).encode("utf-8"))
    txt = _call_with_ctx(u["id"], sid, F.read_uploaded_file.func, "long.txt")
    assert "已截断" in txt
    assert len(txt.split("\n\n", 1)[1]) == 10


def test_docx_extraction():
    docx = pytest.importorskip("docx")
    from src.capabilities import files as F
    u, sid, d = _seed()
    doc = docx.Document()
    doc.add_paragraph("季度复盘报告")
    table = doc.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "指标"
    table.cell(0, 1).text = "数值"
    table.cell(1, 0).text = "销售额"
    table.cell(1, 1).text = "1280 万"
    buf = io.BytesIO()
    doc.save(buf)
    _register(u, sid, d, "report.docx", buf.getvalue())
    txt = _call_with_ctx(u["id"], sid, F.read_uploaded_file.func, "report.docx")
    assert "季度复盘报告" in txt and "销售额" in txt and "1280 万" in txt


def test_xlsx_extraction():
    openpyxl = pytest.importorskip("openpyxl")
    from src.capabilities import files as F
    u, sid, d = _seed()
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "销售"
    ws.append(["SKU", "销量"])
    ws.append(["A001", 123])
    buf = io.BytesIO()
    wb.save(buf)
    _register(u, sid, d, "sales.xlsx", buf.getvalue())
    txt = _call_with_ctx(u["id"], sid, F.read_uploaded_file.func, "sales.xlsx")
    assert "工作表：销售" in txt and "SKU | 销量" in txt and "A001 | 123" in txt


def test_pdf_extraction():
    from pypdf import PdfWriter
    from pypdf.generic import (DecodedStreamObject, DictionaryObject,
                               NameObject)
    from src.capabilities import files as F
    u, sid, d = _seed()
    w = PdfWriter()
    page = w.add_blank_page(width=300, height=200)
    font = DictionaryObject({NameObject("/Type"): NameObject("/Font"),
                             NameObject("/Subtype"): NameObject("/Type1"),
                             NameObject("/BaseFont"): NameObject("/Helvetica")})
    font_ref = w._add_object(font)
    page[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font_ref})})
    content = DecodedStreamObject()
    content.set_data(b"BT /F1 12 Tf 20 100 Td (Hello PDF 123) Tj ET")
    page[NameObject("/Contents")] = w._add_object(content)
    buf = io.BytesIO()
    w.write(buf)
    _register(u, sid, d, "manual.pdf", buf.getvalue())
    txt = _call_with_ctx(u["id"], sid, F.read_uploaded_file.func, "manual.pdf")
    assert "Hello PDF 123" in txt
    assert "第 1 页" in txt


def test_upload_rejects_unsupported_extension_and_caps_stream_size(monkeypatch):
    """上传入口两道校验：类型白名单（400、不落盘）+ 分块读上限（超限 413、不留半截文件）。"""
    from fastapi.testclient import TestClient
    from src import config as _cfg
    from src.api.server import app
    from src.db import repo

    for k, v in (("admin_token", "adm-test-token"), ("cache_enabled", False),
                 ("rate_enabled", False), ("allow_anonymous", False),
                 ("redis_url", ""), ("max_upload_mb", 50)):
        monkeypatch.setattr(_cfg.settings, k, v)

    u = repo.create_user("上传校验员工", "employee")
    uid, api_key = u["user"]["id"], u["api_key"]
    sid = repo.create_session(uid, "t")["id"]
    h = {"X-API-Key": api_key}

    with TestClient(app) as client:
        # 白名单外的类型：400、不落盘
        r = client.post(f"/v1/sessions/{sid}/files", headers=h,
                        files={"file": ("evil.exe", b"MZ\x90\x00", "application/octet-stream")})
        assert r.status_code == 400, r.text
        assert "不支持的文件类型" in r.text
        assert repo.list_files(uid, sid) == []

        # 支持的类型正常落盘
        r2 = client.post(f"/v1/sessions/{sid}/files", headers=h,
                         files={"file": ("notes.txt", "你好".encode("utf-8"), "text/plain")})
        assert r2.status_code == 200, r2.text
        assert r2.json()["file"]["filename"] == "notes.txt"

        # 下载原件：固定二进制流 + attachment（不按后缀猜 text/html 内联渲染）
        fid = r2.json()["file"]["id"]
        rd = client.get(f"/v1/files/{fid}/download", headers=h)
        assert rd.status_code == 200
        assert rd.headers.get("content-type", "").startswith("application/octet-stream")
        assert "attachment" in rd.headers.get("content-disposition", "")
        assert rd.content == "你好".encode("utf-8")

        # 上限收到 1MB 后上传 2MB：分块累加超限即 413，且不产生第二条文件记录
        monkeypatch.setattr(_cfg.settings, "max_upload_mb", 1)
        big = b"a" * (2 * 1024 * 1024)
        r3 = client.post(f"/v1/sessions/{sid}/files", headers=h,
                         files={"file": ("big.txt", big, "text/plain")})
        assert r3.status_code == 413, r3.text
        assert "上限" in r3.text
        assert [f["filename"] for f in repo.list_files(uid, sid)] == ["notes.txt"]
