# -*- coding: utf-8 -*-
"""产物卫生单测：同名产物自动版本后缀 + 历史 meta.artifacts 旧 path 清洗。"""
import json

import pytest


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    db_file = tmp_path / "test_hygiene.db"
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
    a = repo.create_user("alice")
    return a["user"]["id"], repo.create_session(a["user"]["id"], "t")["id"]


def _write(uid, sid, filename, content):
    from src import context
    from src.capabilities.files import write_document
    with context.bind(user_id=uid, session_id=sid):
        return write_document.func(filename, "标题", content)


def test_same_name_artifact_gets_version_suffix_and_keeps_old():
    uid, sid = _seed()
    r1 = _write(uid, sid, "report.md", "第一版正文")
    r2 = _write(uid, sid, "report.md", "第二版正文")
    r3 = _write(uid, sid, "report.md", "第三版正文")
    assert r1["filename"] == "report.md" and r1["versioned"] is False
    assert r2["filename"] == "report_v2.md" and r2["versioned"] is True
    assert r3["filename"] == "report_v3.md" and r3["versioned"] is True
    assert r2["overwritten"] is False and r3["overwritten"] is False
    for r in (r1, r2, r3):
        assert "path" not in r, "工具结果不应泄露服务器绝对路径"

    from pathlib import Path
    from src.config import settings
    from src.identity.namespace import storage_dir
    d = Path(storage_dir(settings.storage_root, uid, sid))
    assert "第一版正文" in (d / "report.md").read_text(encoding="utf-8")
    assert "第二版正文" in (d / "report_v2.md").read_text(encoding="utf-8")
    assert "第三版正文" in (d / "report_v3.md").read_text(encoding="utf-8")


def test_artifact_probe_returns_only_current_turn_files():
    from src import context
    from src.capabilities import artifact_probe
    from src.routing import executor

    uid, sid = _seed()
    with context.bind(user_id=uid, session_id=sid):
        # 第一轮：写 report.md，产物列表只有它
        artifact_probe.begin()
        _write(uid, sid, "report.md", "第一版")
        res1 = executor._collect_artifacts()
        assert [a["name"] for a in res1] == ["report.md"]
        assert res1[0]["size"] > 0
        artifact_probe.reset()

        # 第二轮：同名再写得到 report_v2.md，本轮产物只应有 v2，不带出上一轮的旧版
        artifact_probe.begin()
        r2 = _write(uid, sid, "report.md", "第二版")
        assert r2["filename"] == "report_v2.md"
        names2 = [a["name"] for a in executor._collect_artifacts()]
        assert names2 == ["report_v2.md"], f"旧版本串进本轮交付: {names2}"
        # 同一轮写两份不同文档都要带出
        _write(uid, sid, "summary.md", "总结")
        names3 = [a["name"] for a in executor._collect_artifacts()]
        assert names3 == ["report_v2.md", "summary.md"]
        artifact_probe.reset()

        # 探针未启用（未 begin）时回退目录扫描，仍能看到近期文件
        names4 = [a["name"] for a in executor._collect_artifacts()]
        assert "report_v2.md" in names4 and "summary.md" in names4


def test_different_names_do_not_version():
    uid, sid = _seed()
    r1 = _write(uid, sid, "a.md", "A")
    r2 = _write(uid, sid, "b.md", "B")
    assert r1["filename"] == "a.md" and r2["filename"] == "b.md"
    assert r2["versioned"] is False


def test_sanitize_meta_strips_path_only():
    from scripts.clean_artifact_paths import sanitize_meta

    meta = {"ok": True, "artifacts": [
        {"name": "a.md", "size": 10, "path": "/home/ubuntu/secret/a.md"},
        {"name": "b.md", "size": 20},
    ]}
    new_meta, changed = sanitize_meta(meta)
    assert changed is True
    assert new_meta["artifacts"] == [{"name": "a.md", "size": 10},
                                     {"name": "b.md", "size": 20}]
    assert new_meta["ok"] is True
    assert "path" in meta["artifacts"][0], "纯函数不能原地修改入参"
    # 没有 path 时 unchanged
    _, changed2 = sanitize_meta(new_meta)
    assert changed2 is False
    # 非 dict / 无 artifacts 不炸
    assert sanitize_meta({"x": 1})[1] is False
    assert sanitize_meta(None)[1] is False


def test_clean_artifact_paths_dry_run_apply_idempotent():
    from scripts import clean_artifact_paths as C
    from src.db import repo

    uid, sid = _seed()
    dirty = {"ok": True, "elapsed_sec": 1.2,
             "artifacts": [{"name": "r.md", "size": 9, "path": "/srv/x/r.md"}]}
    clean_meta = {"ok": True, "artifacts": [{"name": "ok.md", "size": 3}]}
    m1 = repo.add_message(sid, uid, "assistant", "a", tier="auto", meta=dirty)
    m2 = repo.add_message(sid, uid, "assistant", "b", tier="auto", meta=clean_meta)
    m3 = repo.add_message(sid, uid, "user", "q", tier="auto", meta=None)

    dry = C.clean(dry_run=True)
    assert dry == {"scanned": 3, "changed": 1, "applied": False}
    got = [m for m in repo.list_messages(uid, sid) if m["id"] == m1][0]
    raw = got["meta"]
    if isinstance(raw, str):
        raw = json.loads(raw)
    assert "path" in raw["artifacts"][0], "dry-run 不能改库"

    applied = C.clean(dry_run=False)
    assert applied["changed"] == 1 and applied["applied"] is True
    got = [m for m in repo.list_messages(uid, sid) if m["id"] == m1][0]
    raw = got["meta"]
    if isinstance(raw, str):
        raw = json.loads(raw)
    assert raw["artifacts"] == [{"name": "r.md", "size": 9}]
    assert raw["ok"] is True and raw["elapsed_sec"] == 1.2
    # 其他消息原样保留
    got2 = [m for m in repo.list_messages(uid, sid) if m["id"] == m2][0]
    raw2 = got2["meta"]
    if isinstance(raw2, str):
        raw2 = json.loads(raw2)
    assert raw2["artifacts"] == [{"name": "ok.md", "size": 3}]

    again = C.clean(dry_run=False)
    assert again["changed"] == 0, "重复执行必须幂等"
