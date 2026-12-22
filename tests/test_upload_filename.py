# -*- coding: utf-8 -*-
"""上传 / 产物文件名边界回归（2026-12-22 审查）。

问题：上传文件名此前只做 `os.path.basename`，不限制长度——
  - Linux ext4 单个路径分量上限是 **255 字节**（不是 255 字符），落盘名还带
    `f_<16位hex>_` 前缀（19 字节）；几十个汉字（如 85 字 = 255 字节）就超限，
    `path.write_bytes` 抛 OSError 未被捕获 → 上传接口 500；
  - 控制字符 / 文件系统保留字符（`\\ / : * ? " < > |`）原样进文件名与下载头；
  - `_safe_filename`（产物名）同样按字符截 120 位，长中文名在 Linux 上仍可超 255 字节。
"""
import pytest
from pathlib import Path


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    db_file = tmp_path / "test_upload_filename.db"
    storage = tmp_path / "files"
    monkeypatch.setenv("MJ_DB_URL", f"sqlite:///{db_file}")
    monkeypatch.setenv("MJ_STORAGE_ROOT", str(storage))
    from src import config as _cfg
    s = _cfg.settings
    monkeypatch.setattr(s, "db_url", f"sqlite:///{db_file}")
    monkeypatch.setattr(s, "storage_root", str(storage))
    monkeypatch.setattr(s, "admin_token", "adm-test-token")
    monkeypatch.setattr(s, "cache_enabled", False)
    monkeypatch.setattr(s, "rate_enabled", False)
    monkeypatch.setattr(s, "allow_anonymous", False)
    monkeypatch.setattr(s, "storage_quota_mb", 0)
    for _k in ("CODEBUDDY_TOOL_CALL_ID", "CODEBUDDY_SAFE_DELETE_BULK_STATE_DIR"):
        monkeypatch.delenv(_k, raising=False)
    from src.db import engine as dbeng
    dbeng._engine = None
    dbeng._initialized = False
    dbeng.init_db()
    yield
    dbeng._engine = None
    dbeng._initialized = False


HDR = {"X-Admin-Token": "adm-test-token"}


def _user(client, name="甲"):
    r = client.post("/v1/users", headers=HDR, json={"name": name, "role": "employee"})
    assert r.status_code == 200, r.text
    d = r.json()
    return d["user"]["id"], {"X-API-Key": d["api_key"]}


def _session(client, key, title="测试会话"):
    r = client.post("/v1/sessions", headers=key, json={"title": title})
    assert r.status_code == 200, r.text
    return r.json()["session"]["id"]


def _upload(client, key, sid, name, data=b"hello"):
    return client.post(f"/v1/sessions/{sid}/files", headers=key,
                       files={"file": (name, data, "application/octet-stream")})


def test_long_chinese_filename_uploads_without_500_and_fits_fs_limit():
    from fastapi.testclient import TestClient
    from src.api.server import app
    from src.capabilities.files import MAX_UPLOAD_NAME_BYTES
    from src.config import settings
    from src.db import repo
    from src.identity.namespace import storage_dir

    long_name = "客户合同扫描件" * 40 + ".txt"          # 240 个汉字 = 728 字节
    assert len(long_name.encode("utf-8")) > 255
    with TestClient(app, raise_server_exceptions=False) as client:
        uid, key = _user(client)
        sid = _session(client, key)
        r = _upload(client, key, sid, long_name, b"contract-body")
        assert r.status_code == 200, r.text
        saved = r.json()["file"]["filename"]
        assert saved.endswith(".txt")
        assert len(saved.encode("utf-8")) <= MAX_UPLOAD_NAME_BYTES
        # 落盘名 = f_<16hex>_ + saved，总字节数必须严格小于文件系统 255 字节上限
        disk_files = list(Path(storage_dir(settings.storage_root, uid, sid)).glob("f_*"))
        assert len(disk_files) == 1
        assert len(disk_files[0].name.encode("utf-8")) < 255
        # 记录名与落盘名一致，下载仍可正常工作
        rec = repo.list_files(uid, sid)[0]
        assert rec["filename"] == saved
        dl = client.get(f"/v1/files/{rec['id']}/download", headers=key)
        assert dl.status_code == 200 and dl.content == b"contract-body"


def test_upload_filename_sanitizes_reserved_and_control_chars():
    from fastapi.testclient import TestClient
    from src.api.server import app
    from src.capabilities.files import sanitize_upload_name

    # 纯函数：控制字符 / 保留字符替换为 `_`；正常中英文与空格保留；路径只取 basename
    assert sanitize_upload_name("a\x00b\nc.txt") == "a_b_c.txt"
    assert sanitize_upload_name('bad:name?*"<>|.txt') == "bad_name_.txt"
    assert sanitize_upload_name("C:\\dir\\季度 报告.txt") == "季度 报告.txt"
    assert sanitize_upload_name("..") == "unnamed"
    assert sanitize_upload_name("") == "unnamed"

    with TestClient(app) as client:
        _uid, key = _user(client, "乙")
        sid = _session(client, key)
        r = _upload(client, key, sid, "合同:v2?副本.TXT", b"x")
        # 扩展名大小写不影响白名单判定（.TXT → .txt 检查通过），文件名被清成安全字符
        assert r.status_code == 200, r.text
        name = r.json()["file"]["filename"]
        assert name == "合同_v2_副本.TXT"
        assert "\n" not in name and "\r" not in name
        r2 = _upload(client, key, sid, "notes.txt", b"y")
        # 普通短文件名保持原样，不被误改
        assert r2.json()["file"]["filename"] == "notes.txt"


def test_artifact_safe_filename_caps_utf8_bytes():
    from src.capabilities.files import MAX_ARTIFACT_NAME_BYTES, _safe_filename

    long_cn = "调研报告" * 40 + ".md"
    assert len(long_cn.encode("utf-8")) > 255
    out = _safe_filename(long_cn)
    assert len(out.encode("utf-8")) <= MAX_ARTIFACT_NAME_BYTES
    assert out.endswith(".md")
    # 追加 `.md` / `_v2.md` 后仍在 255 字节内
    assert len((out + "_v2.md").encode("utf-8")) < 255
    # 短名与路径穿越防护行为不变
    assert _safe_filename("wrap_check.md") == "wrap_check.md"
    assert _safe_filename("../../etc/passwd") == "passwd"
