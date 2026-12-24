# -*- coding: utf-8 -*-
"""生成产物管理回归（2026-12-24 审查，第五十轮）。

实测复现的真实缺口：
  - 产物（write_document 落的 .md）此前只有下载接口，没有列表也没有单独删除入口；
    `storage_quota_state` 已把产物计入配额（第四十九轮），但配额被产物占满后用户只能
    删整个会话或一键清空才能释放，看不到「当前会话到底生成了哪些文档」。
  - 本次补：GET /v1/sessions/{id}/artifacts 列表 + DELETE /v1/sessions/{id}/artifacts/{name}
    单独删除（磁盘 + artifact_delete 审计 + 立即释放配额），并保持与下载一致的归属与
    防冒名校验（上传文件 f_<16hex>_ 前缀不可走产物接口，路径穿越统一 404）。
"""
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    db_file = tmp_path / "test_artifact_manage.db"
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
    for _k in ("CODEBUDDY_TOOL_CALL_ID", "CODEBUDDY_SAFE_DELETE_BULK_STATE_DIR"):
        monkeypatch.delenv(_k, raising=False)
    from src.db import engine as dbeng
    dbeng._engine = None
    dbeng._initialized = False
    dbeng.init_db()
    yield
    dbeng._engine = None
    dbeng._initialized = False


def _seed():
    from src.db import repo
    a = repo.create_user("产物甲")
    b = repo.create_user("产物乙")
    sid = repo.create_session(a["user"]["id"], "t")["id"]
    return a, b, sid


def _write(uid, sid, filename, content="正文"):
    from src import context
    from src.capabilities.files import write_document
    with context.bind(user_id=uid, session_id=sid):
        return write_document.func(filename, "标题", content)


def test_list_and_delete_artifact_flow_and_acl():
    """列表按会话归属隔离、排除上传原件；删除只删目标产物并释放配额、写审计。"""
    from fastapi.testclient import TestClient
    from src.api.server import app
    from src.config import settings
    from src.db import repo
    from src.identity.namespace import storage_dir
    from src.services import files_service

    a, b, sid = _seed()
    uid = a["user"]["id"]
    _write(uid, sid, "report.md", "第一份")
    _write(uid, sid, "小结.md", "第二份")
    # 同会话上传一个 .md：落盘名 f_<16hex>_，不能出现在产物列表 / 不能被产物接口删除
    up = files_service.upload_file(uid, sid, "up.md", b"uploaded")
    d = Path(storage_dir(settings.storage_root, uid, sid))
    uploaded_name = next(p.name for p in d.iterdir() if p.name.endswith("up.md"))
    assert uploaded_name == Path(up["file"]["storage_path"]).name

    with TestClient(app) as client:
        h_a = {"X-API-Key": a["api_key"]}
        h_b = {"X-API-Key": b["api_key"]}

        assert client.get(f"/v1/sessions/{sid}/artifacts").status_code == 401
        assert client.delete(f"/v1/sessions/{sid}/artifacts/report.md").status_code == 401

        # 列表：本人可见、按名排序、排除上传原件、大小与合计正确
        r = client.get(f"/v1/sessions/{sid}/artifacts", headers=h_a)
        assert r.status_code == 200
        body = r.json()
        names = [x["name"] for x in body["artifacts"]]
        assert names == sorted(names) and "report.md" in names and "小结.md" in names
        assert uploaded_name not in names
        assert body["total_bytes"] == sum(x["size"] for x in body["artifacts"])
        assert all(x["size"] > 0 for x in body["artifacts"])

        # 他人看不到也删不掉（会话越权统一 404）
        assert client.get(f"/v1/sessions/{sid}/artifacts", headers=h_b).status_code == 404
        assert client.delete(f"/v1/sessions/{sid}/artifacts/report.md",
                             headers=h_b).status_code == 404

        # 上传原件冒名 / 非 .md / 路径穿越都 404，且不误删
        assert client.delete(f"/v1/sessions/{sid}/artifacts/{uploaded_name}",
                             headers=h_a).status_code == 404
        assert (d / uploaded_name).is_file()
        (d / "x.txt").write_text("x", encoding="utf-8")
        assert client.delete(f"/v1/sessions/{sid}/artifacts/x.txt",
                             headers=h_a).status_code == 404
        assert (d / "x.txt").is_file()
        r = client.delete(f"/v1/sessions/{sid}/artifacts/..%2F..%2Fsecret.md",
                          headers=h_a)
        assert r.status_code in (400, 404)

        # 删除目标产物：200 + 返回释放字节与配额快照；磁盘消失、下载 404、列表更新
        before_art = files_service.storage_quota_state(uid)["artifact_bytes"]
        size_report = next(x["size"] for x in body["artifacts"] if x["name"] == "report.md")
        r = client.delete(f"/v1/sessions/{sid}/artifacts/report.md", headers=h_a)
        assert r.status_code == 200
        res = r.json()
        assert res["status"] == "deleted" and res["artifact"] == "report.md"
        assert res["freed_bytes"] == size_report
        assert not (d / "report.md").exists()
        assert (d / "小结.md").is_file()
        assert client.get(f"/v1/sessions/{sid}/artifacts/report.md",
                          headers=h_a).status_code == 404
        after = client.get(f"/v1/sessions/{sid}/artifacts", headers=h_a).json()
        assert [x["name"] for x in after["artifacts"]] == ["小结.md"]
        assert res["storage"]["artifact_bytes"] == before_art - size_report

        # 再删一次 404（不重复记审计）
        assert client.delete(f"/v1/sessions/{sid}/artifacts/report.md",
                             headers=h_a).status_code == 404

    audits = repo.list_audit(user_id=uid, action="artifact_delete")
    rows = audits["items"] if isinstance(audits, dict) else audits
    assert len(rows) == 1
    assert rows[0]["target"] == "report.md"
    assert sid in (rows[0].get("detail") or "")


def test_single_artifact_delete_frees_quota_immediately(monkeypatch):
    """配额被产物占满时，单独删一个产物即可立即恢复额度继续写文档。"""
    from src.config import settings
    from src.db import repo
    from src.services import files_service
    from src.services.errors import NotFoundError

    monkeypatch.setattr(settings, "storage_quota_mb", 1)
    a, _b, sid = _seed()
    uid = a["user"]["id"]

    big = "正" * (130 * 1024)           # 约 390KB / 份
    r1 = _write(uid, sid, "doc1.md", big)
    r2 = _write(uid, sid, "doc2.md", big)
    assert r1["ok"] and r2["ok"], (r1, r2)
    r3 = _write(uid, sid, "doc3.md", big)
    assert r3["ok"] is False and r3.get("quota_exceeded") is True
    assert not (Path(settings.storage_root) / uid / sid / "doc3.md").exists()

    # 列表里能看到两份产物；删掉一份后配额下降，第三份可写入
    listed = files_service.list_session_artifacts(uid, sid)
    assert sorted(x["name"] for x in listed["artifacts"]) == ["doc1.md", "doc2.md"]
    res = files_service.delete_session_artifact(uid, sid, "doc1.md")
    assert res["freed_bytes"] >= 380 * 1024
    assert res["storage"]["artifact_bytes"] < 1 * 1024 * 1024
    r3b = _write(uid, sid, "doc3.md", big)
    assert r3b["ok"] is True, r3b

    with pytest.raises(NotFoundError):
        files_service.delete_session_artifact(uid, sid, "doc1.md")
    assert repo.get_session(uid, sid) is not None


def test_frontend_artifact_bar_contract():
    """前端契约：会话顶部产物栏（列表/下载/单独删除）接线完整。"""
    from pathlib import Path
    web = Path(__file__).resolve().parent.parent / "src" / "web"
    html = (web / "index_v2.html").read_text(encoding="utf-8")
    artifacts_js = (web / "js" / "artifacts.js").read_text(encoding="utf-8")
    sessions_js = (web / "js" / "sessions.js").read_text(encoding="utf-8")
    chat_js = (web / "js" / "chat.js").read_text(encoding="utf-8")
    assert 'id="artifactBar"' in html
    assert "function loadSessionArtifacts" in artifacts_js
    assert "/artifacts')" in artifacts_js or "+ '/artifacts'" in artifacts_js
    assert "method:'DELETE'" in artifacts_js
    assert "loadSessionArtifacts" in sessions_js
    assert "loadSessionArtifacts" in chat_js
