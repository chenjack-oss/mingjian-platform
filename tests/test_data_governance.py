# -*- coding: utf-8 -*-
"""自助数据治理单测：会话/文件删除联动清理 + 个人数据导出 / 一键清空 + 审计。

重点回归（2026-12-17 审查发现）：
  - 会话删除在开启外键约束（模拟 Postgres）时不能因 feedback/tasks 子表 FK 失败；
  - 会话删除必须级联清掉派生记忆（source_session）、记忆提取进度、磁盘目录并写审计；
  - 导出不得泄露 API Key 哈希/服务器存储路径，且不得混入他人数据；
  - 一键清空必须显式确认，且保留账号/Key/用量账本/审计。
"""
import json
from pathlib import Path

import pytest
import sqlalchemy as sa
from tests.frontend_utils import frontend_source


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    db_file = tmp_path / "test_data_gov.db"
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
    # 本地运行环境的删除拦截 shim 在 bulk-guard 缺 node 时会 SystemExit（与业务无关）；
    # 去掉触发变量让它走正常删除路径（CI 无此 shim，不受影响）。
    for _k in ("CODEBUDDY_TOOL_CALL_ID", "CODEBUDDY_SAFE_DELETE_BULK_STATE_DIR"):
        monkeypatch.delenv(_k, raising=False)
    from src.db import engine as dbeng
    dbeng._engine = None
    dbeng._initialized = False
    dbeng.init_db()
    # 开启 SQLite 外键约束（模拟生产 Postgres）：能抓出删除顺序/漏删子表问题
    eng = dbeng.get_engine()

    @sa.event.listens_for(eng, "connect")
    def _fk_on(dbapi_conn, _rec):       # pragma: no cover - 连接回调
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()

    eng.dispose()
    yield
    dbeng._engine = None
    dbeng._initialized = False


HDR = {"X-Admin-Token": "adm-test-token"}


def _user(client, name):
    r = client.post("/v1/users", headers=HDR, json={"name": name, "role": "employee"})
    assert r.status_code == 200, r.text
    d = r.json()
    return d["user"]["id"], {"X-API-Key": d["api_key"]}


def _count(table, **where):
    from src.db import engine as dbeng
    conds = [table.c[k] == v for k, v in where.items()]
    row = dbeng.fetch_one(sa.select(sa.func.count()).select_from(table).where(*conds))
    return int(list(row.values())[0] or 0)


def _seed_session(client, key, uid, title="会话"):
    r = client.post("/v1/sessions", headers=key, json={"title": title})
    assert r.status_code == 200, r.text
    sid = r.json()["session"]["id"]
    return sid


def test_delete_session_cascades_fk_safe_disk_memories_and_audit():
    from fastapi.testclient import TestClient
    from src.api.server import app
    from src.config import settings
    from src.db import repo
    from src.db.engine import (entities, files, memories, memory_entities,
                               memory_extracts, messages, feedback, sessions, tasks)
    from src.identity.namespace import storage_dir

    with TestClient(app) as client:
        uid, key = _user(client, "甲")
        uid_b, key_b = _user(client, "乙")
        sid = _seed_session(client, key, uid)
        sid_b = _seed_session(client, key_b, uid_b)

        m1 = repo.add_message(sid, uid, "user", "问一句")
        m2 = repo.add_message(sid, uid, "assistant", "答一句", tier="direct")
        repo.add_feedback(uid, m2, 1, "有用", "ok")
        d = Path(storage_dir(settings.storage_root, uid, sid))
        d.mkdir(parents=True, exist_ok=True)
        up = d / "f_0123456789abcdef_a.txt"
        up.write_text("上传内容", encoding="utf-8")
        (d / "report.md").write_text("# 产物", encoding="utf-8")
        repo.add_file(uid, sid, "a.txt", str(up), 12)
        t = repo.create_task(uid, sid, "research", "做个调研", dedupe_key="k1")
        mem_id = repo.upsert_memory(uid, "user", "fact", "甲的事实", source_session=sid)
        ent_id = repo.upsert_entity(uid, "实体X")
        repo.link_memory_entity(mem_id, ent_id)
        repo.set_memory_extract(sid, 2)
        # 乙的会话数据（不应被误删）
        mb = repo.add_message(sid_b, uid_b, "user", "乙的问题")
        ent_b = repo.upsert_entity(uid_b, "乙的实体")
        db_dir_b = Path(storage_dir(settings.storage_root, uid_b, sid_b))
        db_dir_b.mkdir(parents=True, exist_ok=True)
        (db_dir_b / "keep.txt").write_text("keep", encoding="utf-8")

        # 越权 403 / 不存在 404
        assert client.delete(f"/v1/sessions/{sid}", headers=key_b).status_code == 403
        assert client.delete("/v1/sessions/s_missing", headers=key).status_code == 404

        r = client.delete(f"/v1/sessions/{sid}", headers=key)
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["status"] == "deleted"
        assert body["deleted"]["messages"] == 2
        assert body["deleted"]["feedback"] == 1
        assert body["deleted"]["files"] == 1
        assert body["deleted"]["tasks"] == 1
        assert body["deleted"]["memories"] == 1
        assert body["deleted"]["memory_extracts"] == 1
        assert body["deleted"]["entities"] == 1, "派生记忆删掉后孤实体一并回收"

        assert _count(sessions, id=sid) == 0
        assert _count(messages, session_id=sid) == 0
        assert _count(feedback, session_id=sid) == 0
        assert _count(files, session_id=sid) == 0
        assert _count(tasks, id=t["id"]) == 0
        assert _count(memories, id=mem_id) == 0
        assert _count(memory_entities, memory_id=mem_id) == 0
        assert _count(memory_extracts, session_id=sid) == 0
        assert _count(entities, id=ent_id) == 0, "孤儿实体名（人名/项目名）不得残留"
        assert not d.exists(), "会话磁盘目录（上传文件+产物）必须一并清理"

        # 乙的数据原样保留
        assert _count(sessions, id=sid_b) == 1
        assert _count(messages, id=mb) == 1
        assert _count(entities, id=ent_b) == 1
        assert db_dir_b.exists()

        acts = repo.list_audit(user_id=uid, action="session_delete")
        assert len(acts) == 1 and acts[0]["target"] == sid
        detail = json.loads(acts[0]["detail"])
        assert detail["messages"] == 2 and detail["disk_removed"] is True


def test_delete_file_unlinks_disk_and_audits_and_rejects_other_user():
    from fastapi.testclient import TestClient
    from src.api.server import app
    from src.config import settings
    from src.db import repo
    from src.db.engine import files
    from src.identity.namespace import storage_dir

    with TestClient(app) as client:
        uid, key = _user(client, "文件甲")
        uid_b, key_b = _user(client, "文件乙")
        sid = _seed_session(client, key, uid)
        d = Path(storage_dir(settings.storage_root, uid, sid))
        d.mkdir(parents=True, exist_ok=True)
        fp = d / "f_0123456789abcdef_x.txt"
        fp.write_text("hello", encoding="utf-8")
        rec = repo.add_file(uid, sid, "x.txt", str(fp), 5)

        # 他人删除 → 统一 404（不泄露存在性），且不删
        assert client.delete(f"/v1/files/{rec['id']}", headers=key_b).status_code == 404
        assert fp.exists() and _count(files, id=rec["id"]) == 1

        r = client.delete(f"/v1/files/{rec['id']}", headers=key)
        assert r.status_code == 200 and r.json()["status"] == "deleted"
        assert not fp.exists() and _count(files, id=rec["id"]) == 0
        acts = repo.list_audit(user_id=uid, action="file_delete")
        assert len(acts) == 1 and acts[0]["target"] == rec["id"]
        assert "disk_removed=True" in (acts[0]["detail"] or "")


def test_me_export_contains_only_own_data_without_secrets_or_paths():
    from fastapi.testclient import TestClient
    from src.api.server import app
    from src.config import settings
    from src.db import repo
    from src.identity.namespace import storage_dir

    with TestClient(app) as client:
        uid, key = _user(client, "导出甲")
        uid_b, key_b = _user(client, "导出乙")
        sid = _seed_session(client, key, uid, "甲会话")
        m = repo.add_message(sid, uid, "user", "甲的问题")
        repo.add_message(sid, uid, "assistant", "甲的回答", tier="direct")
        repo.add_feedback(uid, m + 1, -1, "不准确", "wrong_fact")
        d = Path(storage_dir(settings.storage_root, uid, sid))
        d.mkdir(parents=True, exist_ok=True)
        fp = d / "f_0123456789abcdef_y.txt"
        fp.write_text("x", encoding="utf-8")
        repo.add_file(uid, sid, "y.txt", str(fp), 1)
        mem_id = repo.upsert_memory(uid, "user", "preference", "偏好简洁", source_session=sid)
        ent_id = repo.upsert_entity(uid, "导出实体甲")
        repo.link_memory_entity(mem_id, ent_id)
        repo.create_task(uid, sid, "research", "甲的调研问题", dedupe_key="dk-export-a")
        repo.add_usage(uid, "message", 1, session_id=sid)

        sid_b = _seed_session(client, key_b, uid_b, "乙会话")
        repo.add_message(sid_b, uid_b, "user", "乙的秘密问题")
        repo.upsert_entity(uid_b, "乙的秘密实体")
        repo.create_task(uid_b, sid_b, "research", "乙的调研问题", dedupe_key="dk-export-b")

        # 未认证拒绝
        assert client.get("/v1/me/export").status_code == 401
        r = client.get("/v1/me/export", headers=key)
        assert r.status_code == 200, r.text
        data = r.json()
        assert data["format"] == "mingjian.user_export.v1"
        assert data["user"]["id"] == uid
        assert "api_key_hash" not in data["user"] and "prev_key_hash" not in data["user"]
        assert data["counts"] == {"sessions": 1, "messages": 2, "files": 1,
                                  "feedback": 1, "memories": 1, "tasks": 1, "entities": 1}
        # 2026-12-23 补口径：totals 与 counts 一致、未被截断时 truncated 为空
        assert data["totals"] == data["counts"] and data["truncated"] == {}
        assert len(data["sessions"]) == 1 and data["sessions"][0]["session"]["id"] == sid
        contents = [mm["content"] for mm in data["sessions"][0]["messages"]]
        assert contents == ["甲的问题", "甲的回答"]
        assert data["files"][0]["filename"] == "y.txt"
        assert "storage_path" not in data["files"][0]
        assert str(settings.storage_root) not in json.dumps(data, ensure_ascii=False)
        assert data["feedback"][0]["rating"] == -1
        assert len(data["memories"]) == 1 and data["memories"][0]["content"] == "偏好简洁"
        assert len(data["tasks"]) == 1 and data["tasks"][0]["query"] == "甲的调研问题"
        # 内部字段不外泄：执行句柄 / 幂等键
        assert "celery_id" not in data["tasks"][0] and "dedupe_key" not in data["tasks"][0]
        assert [e["name"] for e in data["entities"]] == ["导出实体甲"]
        assert data["usage"].get("message") == 1
        # 他人数据不得出现
        dumped = json.dumps(data, ensure_ascii=False)
        for secret in ("乙的秘密问题", "乙的调研问题", "乙的秘密实体", sid_b):
            assert secret not in dumped


def test_me_purge_requires_confirm_clears_all_and_keeps_account_ledger_audit():
    from fastapi.testclient import TestClient
    from src.api.server import app
    from src.config import settings
    from src.db import repo
    from src.db.engine import (entities, files, memories, memory_entities, messages,
                               feedback, sessions, tasks, usage, users)
    from src.identity.namespace import storage_dir

    with TestClient(app) as client:
        uid, key = _user(client, "清空甲")
        uid_b, key_b = _user(client, "清空乙")
        sid = _seed_session(client, key, uid)
        m = repo.add_message(sid, uid, "user", "q")
        repo.add_message(sid, uid, "assistant", "a", tier="direct")
        repo.add_feedback(uid, m + 1, 1, "ok", "ok")
        d = Path(storage_dir(settings.storage_root, uid, sid))
        d.mkdir(parents=True, exist_ok=True)
        (d / "a.txt").write_text("a", encoding="utf-8")
        repo.add_file(uid, sid, "a.txt", str(d / "a.txt"), 1)
        repo.create_task(uid, sid, "research", "调研")
        mem_id = repo.upsert_memory(uid, "user", "fact", "会记住的事", source_session=sid)
        ent_id = repo.upsert_entity(uid, "清空实体甲")
        repo.link_memory_entity(mem_id, ent_id)
        repo.set_memory_extract(sid, 2)
        repo.add_usage(uid, "message", 1, session_id=sid)
        user_dir = Path(settings.storage_root) / uid

        sid_b = _seed_session(client, key_b, uid_b)
        repo.add_message(sid_b, uid_b, "user", "乙保留")
        ent_b = repo.upsert_entity(uid_b, "清空保留乙实体")
        repo.add_usage(uid_b, "message", 1, session_id=sid_b)

        # 未确认 → 400 且什么都不删
        assert client.post("/v1/me/purge", headers=key, json={}).status_code == 400
        assert client.post("/v1/me/purge", headers=key,
                           json={"confirm": "yes"}).status_code == 400
        assert _count(sessions, user_id=uid) == 1

        r = client.post("/v1/me/purge", headers=key, json={"confirm": "DELETE"})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["status"] == "purged"
        assert body["deleted"]["sessions"] == 1
        assert body["deleted"]["messages"] == 2
        assert body["deleted"]["files"] == 1
        assert body["deleted"]["tasks"] == 1
        assert body["deleted"]["memories"] == 1
        assert body["deleted"]["feedback"] == 1
        assert body["deleted"]["entities"] == 1
        assert body["disk_removed"] is True
        assert set(body["retained"]) >= {"account", "api_key", "usage", "audit"}

        assert _count(sessions, user_id=uid) == 0
        assert _count(messages, user_id=uid) == 0
        assert _count(files, user_id=uid) == 0
        assert _count(tasks, user_id=uid) == 0
        assert _count(feedback, user_id=uid) == 0
        assert _count(memories, owner_id=uid) == 0
        assert _count(memory_entities, memory_id=mem_id) == 0
        assert _count(entities, owner_id=uid) == 0, "清空后实体名不得残留"
        assert not user_dir.exists(), "用户存储目录应整体删除"

        # 保留：账号/Key 仍可用、用量账本、审计日志
        assert _count(users, id=uid) == 1
        me = client.get("/v1/me", headers=key)
        assert me.status_code == 200 and me.json()["user"]["id"] == uid
        assert _count(usage, user_id=uid) == 1
        acts = repo.list_audit(user_id=uid, action="data_purge")
        assert len(acts) == 1 and acts[0]["target"] == uid
        assert "sessions" in json.loads(acts[0]["detail"])

        # 乙不受影响
        assert _count(sessions, user_id=uid_b) == 1
        assert _count(messages, user_id=uid_b) == 1
        assert _count(usage, user_id=uid_b) == 1
        assert _count(entities, id=ent_b) == 1


def test_data_governance_ui_contract_and_app_key_denied():
    from fastapi.testclient import TestClient
    from src.api.server import app
    from src.db import repo

    src = frontend_source()
    for token in ("meDataPanel", "meExportBtn", "mePurgeBtn", "meDataMsg",
                  "meExport", "mePurge", "/v1/me/export", "/v1/me/purge",
                  "session_delete", "file_delete", "data_purge",
                  "实体图谱", "c.tasks", "c.entities", "x.entities"):
        assert token in src, f"前端缺少数据治理契约: {token}"

    with TestClient(app) as client:
        uid, user_hdr = _user(client, "应用绑定者")
        # 建一个绑定该用户的应用 + 应用 Key（默认 scope chat,files,usage）
        r = client.post("/v1/apps", headers=HDR,
                        json={"name": "治理测试应用", "owner_id": uid})
        assert r.status_code == 200, r.text
        app_id = r.json()["app"]["id"]
        r = client.post(f"/v1/apps/{app_id}/keys", headers=HDR, json={"label": "k"})
        assert r.status_code == 200, r.text
        app_key = {"X-API-Key": r.json()["api_key"]}
        # 应用凭证不得导出/清空 owner 全部个人数据（默认拒 403）
        assert client.get("/v1/me/export", headers=app_key).status_code == 403
        assert client.post("/v1/me/purge", headers=app_key,
                           json={"confirm": "DELETE"}).status_code == 403
        # 用户 Key 正常
        assert client.get("/v1/me/export", headers=user_hdr).status_code == 200
        assert repo.get_app(app_id) is not None


def test_delete_memory_unlinks_entities_and_prunes_only_orphans():
    """删一条记忆：清掉它的实体关联；仍被其他记忆引用的实体保留，孤实体回收。"""
    from fastapi.testclient import TestClient
    from src.api.server import app
    from src.db import repo
    from src.db.engine import entities, memory_entities

    with TestClient(app) as client:
        uid, key = _user(client, "记忆实体甲")
        m1 = repo.upsert_memory(uid, "user", "fact", "事实一")
        m2 = repo.upsert_memory(uid, "user", "fact", "事实二")
        shared = repo.upsert_entity(uid, "共享实体")
        solo = repo.upsert_entity(uid, "独有实体")
        repo.link_memory_entity(m1, shared)
        repo.link_memory_entity(m2, shared)
        repo.link_memory_entity(m1, solo)
        assert _count(memory_entities, memory_id=m1) == 2

        r = client.delete(f"/v1/memories/{m1}", headers=key)
        assert r.status_code == 200, r.text
        assert _count(memory_entities, memory_id=m1) == 0, "被删记忆的实体关联不得悬空"
        assert _count(entities, id=solo) == 0, "只挂在该记忆上的实体应回收"
        assert _count(entities, id=shared) == 1, "仍被其他记忆引用的实体必须保留"

        assert client.delete(f"/v1/memories/{m2}", headers=key).status_code == 200
        assert _count(entities, id=shared) == 0, "最后一个引用删除后实体也应回收"
        assert _count(memory_entities, memory_id=m2) == 0
