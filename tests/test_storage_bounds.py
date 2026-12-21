# -*- coding: utf-8 -*-
"""资源上限回归：个人上传存储配额 + 列表接口 limit 收敛（2026-12-21 审查）。

审查发现：
  1. 单文件有 50MB 上限，但每个用户可无限次上传 → 一个账号能把磁盘写满，
     `/v1/files` 也不返回已用/上限，用户与运维都看不见用了多少；
  2. `/v1/sessions`、`/v1/files` 列表无 limit（无界拉全表）；`/v1/tasks?limit=-1`
     在 SQLite 里 LIMIT -1 等于「不限制」，绕过默认 50 条的限制。
"""
import pytest
from pathlib import Path


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    db_file = tmp_path / "test_storage_bounds.db"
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


HDR = {"X-Admin-Token": "adm-test-token"}
KB = 1024
MB = 1024 * 1024


def _user(client, name):
    r = client.post("/v1/users", headers=HDR, json={"name": name, "role": "employee"})
    assert r.status_code == 200, r.text
    d = r.json()
    return d["user"]["id"], {"X-API-Key": d["api_key"]}


def _session(client, key, title="测试会话"):
    r = client.post("/v1/sessions", headers=key, json={"title": title})
    assert r.status_code == 200, r.text
    return r.json()["session"]["id"]


def _upload(client, key, sid, name, data):
    return client.post(f"/v1/sessions/{sid}/files", headers=key,
                       files={"file": (name, data, "application/octet-stream")})


def test_storage_quota_blocks_over_limit_and_recovers_after_delete(monkeypatch):
    from fastapi.testclient import TestClient
    from src.api.server import app
    from src.config import settings
    from src.db import repo
    from src.identity.namespace import storage_dir

    monkeypatch.setattr(settings, "storage_quota_mb", 1)      # 1MB 配额
    with TestClient(app) as client:
        uid, key = _user(client, "甲")
        uid_b, key_b = _user(client, "乙")
        sid = _session(client, key)
        sid_b = _session(client, key_b)

        # 600KB 第一次成功；响应列出存储快照
        r1 = _upload(client, key, sid, "a.txt", b"a" * (600 * KB))
        assert r1.status_code == 200, r1.text
        assert r1.json()["file"]["size"] == 600 * KB

        lst = client.get("/v1/files", headers=key).json()
        assert len(lst["files"]) == 1
        st = lst["storage"]
        assert st["used_bytes"] == 600 * KB
        assert st["limit_bytes"] == 1 * MB
        assert st["remaining_bytes"] == 1 * MB - 600 * KB
        assert st["unlimited"] is False

        # 再传 600KB → 超出剩余 424KB，413 且不落盘 / 不写表 / 不记 upload 用量
        r2 = _upload(client, key, sid, "b.txt", b"b" * (600 * KB))
        assert r2.status_code == 413, r2.text
        assert "个人存储空间不足" in r2.json()["detail"]
        files_on_disk = list(Path(storage_dir(settings.storage_root, uid, sid)).glob("f_*"))
        assert len(files_on_disk) == 1, "被配额拒绝的上传不得先写盘"
        assert len(repo.list_files(uid)) == 1
        assert repo.usage_summary(uid).get("upload", 0) == 1

        # 配额按用户隔离：乙仍可传 600KB
        rb = _upload(client, key_b, sid_b, "c.txt", b"c" * (600 * KB))
        assert rb.status_code == 200, rb.text

        # 刚好填满剩余额度是允许的（边界 == 上限）
        r3 = _upload(client, key, sid, "fill.txt", b"d" * (1 * MB - 600 * KB))
        assert r3.status_code == 200, r3.text
        st2 = client.get("/v1/files", headers=key).json()["storage"]
        assert st2["remaining_bytes"] == 0
        # 已满后再传 1 字节 → 413
        r4 = _upload(client, key, sid, "one.txt", b"x")
        assert r4.status_code == 413, r4.text

        # 删除旧文件释放配额 → 重新可传
        fid = r1.json()["file"]["id"]
        assert client.delete(f"/v1/files/{fid}", headers=key).status_code == 200
        st3 = client.get("/v1/files", headers=key).json()["storage"]
        assert st3["used_bytes"] == 1 * MB - 600 * KB
        r5 = _upload(client, key, sid, "again.txt", b"e" * (600 * KB))
        assert r5.status_code == 200, r5.text


def test_storage_quota_zero_means_unlimited(monkeypatch):
    from fastapi.testclient import TestClient
    from src.api.server import app
    from src.config import settings

    monkeypatch.setattr(settings, "storage_quota_mb", 0)
    with TestClient(app) as client:
        _uid, key = _user(client, "丙")
        sid = _session(client, key)
        for i in range(2):
            r = _upload(client, key, sid, f"u{i}.txt", b"z" * (600 * KB))
            assert r.status_code == 200, r.text
        st = client.get("/v1/files", headers=key).json()["storage"]
        assert st["unlimited"] is True
        assert st["limit_bytes"] == 0
        assert st["remaining_bytes"] is None
        assert st["used_bytes"] == 1200 * KB


def test_list_endpoints_cap_limit_and_export_stays_complete(monkeypatch):
    from fastapi.testclient import TestClient
    from src.api.server import app
    from src.config import settings
    from src.db import repo
    from src.tasks import dispatch as tasks_mod

    monkeypatch.setattr(settings, "storage_quota_mb", 0)
    with TestClient(app) as client:
        uid, key = _user(client, "丁")
        sids = [_session(client, key, f"会话{i}") for i in range(3)]
        for i, sid in enumerate(sids):
            assert _upload(client, key, sid, f"f{i}.txt", b"hi").status_code == 200
            repo.create_task(uid, sid, "research", f"任务{i}")

        # 会话列表：默认全给（3 条）；limit 生效；负数/0 收敛到 1 而不是无界
        assert len(client.get("/v1/sessions", headers=key).json()["sessions"]) == 3
        assert len(client.get("/v1/sessions?limit=2", headers=key).json()["sessions"]) == 2
        assert len(client.get("/v1/sessions?limit=-1", headers=key).json()["sessions"]) == 1
        assert len(client.get("/v1/sessions?limit=0", headers=key).json()["sessions"]) == 1
        assert len(client.get("/v1/sessions?limit=99999", headers=key).json()["sessions"]) == 3

        # 文件列表：同样收敛，且 storage 快照不受 limit 影响
        assert len(client.get("/v1/files?limit=2", headers=key).json()["files"]) == 2
        neg = client.get("/v1/files?limit=-1", headers=key).json()
        assert len(neg["files"]) == 1
        assert neg["storage"]["used_bytes"] == 6

        # 任务列表：limit=-1 不再拉全表（此前 SQLite LIMIT -1 = 不限制）
        assert len(client.get("/v1/tasks?limit=-1", headers=key).json()["tasks"]) == 1
        assert len(client.get("/v1/tasks?limit=2", headers=key).json()["tasks"]) == 2
        assert len(tasks_mod.list_for(uid, -5)) == 1
        assert len(tasks_mod.list_for(uid, 9999)) == 3

        # 数据导出仍必须完整（repo 层不设默认上限，不受列表收敛影响）
        exp = client.get("/v1/me/export", headers=key).json()
        assert exp["counts"]["sessions"] == 3
        assert exp["counts"]["messages"] == 0
        assert exp["counts"]["tasks"] == 3
        assert exp["counts"]["files"] == 3
