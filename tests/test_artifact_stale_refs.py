# -*- coding: utf-8 -*-
"""产物历史引用清理回归（2026-12-25 审查，第五十一轮）。

实测复现的真实缺口：
  - 第五十轮允许单独删除产物后，历史消息 `meta.artifacts` 里的旧引用仍原样保留 ——
    用户再点那张旧卡片必然 404「产物不存在」，也看不出该文档已删除；
    更早删除/丢失的产物引用同样永远停留在「可点」状态。
  - 本次补：删除产物时把本会话历史消息里指向该文件的条目标记 `deleted=True`
    （不改正文/不删条目），产物列表接口对缺失引用做幂等对账补标；
    前端 `renderArtifacts` 对 `deleted` 条目渲染为不可点的「已删除」占位。
"""
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    db_file = tmp_path / "test_artifact_refs.db"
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
    a = repo.create_user("引用甲")
    b = repo.create_user("引用乙")
    sid = repo.create_session(a["user"]["id"], "t")["id"]
    sid_b = repo.create_session(b["user"]["id"], "t")["id"]
    return a, b, sid, sid_b


def _write(uid, sid, filename, content="正文"):
    from src import context
    from src.capabilities.files import write_document
    with context.bind(user_id=uid, session_id=sid):
        return write_document.func(filename, "标题", content)


def _meta(msg):
    import json
    meta = msg.get("meta") or {}
    if isinstance(meta, str):
        meta = json.loads(meta)
    return meta


def _artifacts_of(client, headers, sid):
    r = client.get(f"/v1/sessions/{sid}", headers=headers)
    assert r.status_code == 200
    out = []
    for m in r.json()["messages"]:
        meta = _meta(m)
        out.append((m["role"], m["content"], meta.get("artifacts") or []))
    return out


def test_delete_artifact_marks_history_references_deleted():
    """删除产物：只给本会话匹配的历史引用加 deleted=True，正文/他人/其他产物不变。"""
    from fastapi.testclient import TestClient
    from src.api.server import app
    from src.db import repo

    a, b, sid, sid_b = _seed()
    uid = a["user"]["id"]
    _write(uid, sid, "report.md", "第一份")
    _write(uid, sid, "小结.md", "第二份")
    repo.add_message(sid, uid, "assistant", "已生成两份文档",
                     meta={"artifacts": [{"name": "report.md", "size": 12},
                                         {"name": "小结.md", "size": 10}]})
    repo.add_message(sid, uid, "assistant", "再提一次报告",
                     meta={"artifacts": [{"name": "report.md", "size": 12}]})
    repo.add_message(sid, uid, "assistant", "无产物消息", meta={"model": "x"})
    # 同一用户另一会话也引用了同名文件（不同目录）：不应被本会话删除标记影响
    sid_a2 = repo.create_session(uid, "另一会话")["id"]
    _write(uid, sid_a2, "report.md", "别的会话")
    repo.add_message(sid_a2, uid, "assistant", "另一会话报告",
                     meta={"artifacts": [{"name": "report.md", "size": 15}]})
    # 另一用户会话引用同名文件：同样不受影响
    repo.add_message(sid_b, b["user"]["id"], "assistant", "乙的报告",
                     meta={"artifacts": [{"name": "report.md", "size": 9}]})

    with TestClient(app) as client:
        h_a = {"X-API-Key": a["api_key"]}
        r = client.delete(f"/v1/sessions/{sid}/artifacts/report.md", headers=h_a)
        assert r.status_code == 200
        res = r.json()
        assert res["messages_marked"] == 2

        msgs = _artifacts_of(client, h_a, sid)
        assert msgs[0][1] == "已生成两份文档"           # 正文不改
        arts0 = {x["name"]: x for x in msgs[0][2]}
        assert arts0["report.md"]["deleted"] is True
        assert "deleted" not in arts0["小结.md"]         # 未删产物的引用不标
        assert msgs[1][2][0]["deleted"] is True          # 同一产物在多条消息都标
        assert msgs[2][1] == "无产物消息" and msgs[2][2] == []

        # 同用户另一会话 / 另一用户会话的同名引用保持原样（跨会话隔离）
        other = _artifacts_of(client, h_a, sid_a2)
        assert "deleted" not in other[0][2][0]
        h_b = {"X-API-Key": b["api_key"]}
        b_msgs = _artifacts_of(client, h_b, sid_b)
        assert "deleted" not in b_msgs[0][2][0]

    # 审计记录带上 messages_marked（只一条）
    audits = repo.list_audit(user_id=uid, action="artifact_delete")
    rows = audits["items"] if isinstance(audits, dict) else audits
    assert len(rows) == 1
    assert '"messages_marked": 2' in (rows[0].get("detail") or "")
    # 再删已不存在的产物 → 404 且不重复标/不重复记审计
    with TestClient(app) as client:
        h_a = {"X-API-Key": a["api_key"]}
        assert client.delete(f"/v1/sessions/{sid}/artifacts/report.md",
                             headers=h_a).status_code == 404
    audits = repo.list_audit(user_id=uid, action="artifact_delete")
    rows = audits["items"] if isinstance(audits, dict) else audits
    assert len(rows) == 1


def test_list_reconciles_preexisting_stale_references_idempotently():
    """列表接口对账：历史上已缺失但未标的旧引用补标 deleted=True，幂等且不动现存产物。"""
    from fastapi.testclient import TestClient
    from src.api.server import app
    from src.db import repo
    from src.services import files_service

    a, _b, sid, _sid_b = _seed()
    uid = a["user"]["id"]
    _write(uid, sid, "现存.md", "还在")
    repo.add_message(sid, uid, "assistant", "旧回答",
                     meta={"artifacts": [{"name": "旧报告.md", "size": 100},
                                         {"name": "现存.md", "size": 6}]})

    # 直接调服务层：列表一次即补标缺失引用
    listed = files_service.list_session_artifacts(uid, sid)
    assert [x["name"] for x in listed["artifacts"]] == ["现存.md"]
    arts = _meta(repo.list_messages(uid, sid)[0])["artifacts"]
    by_name = {x["name"]: x for x in arts}
    assert by_name["旧报告.md"]["deleted"] is True
    assert "deleted" not in by_name["现存.md"]

    # 幂等：已标过的名再标一次返回 0（不重复写库）
    assert repo.mark_message_artifacts_deleted(
        uid, sid, ["旧报告.md"]) == 0
    assert files_service.list_session_artifacts(uid, sid)["artifacts"][0]["name"] == "现存.md"

    # 只剩缺失引用的会话（产物目录不存在）也会补标
    sid2 = repo.create_session(uid, "t2")["id"]
    repo.add_message(sid2, uid, "assistant", "更早的回答",
                     meta={"artifacts": [{"name": "丢了.md", "size": 5}]})
    with TestClient(app) as client:
        r = client.get(f"/v1/sessions/{sid2}/artifacts",
                       headers={"X-API-Key": a["api_key"]})
        assert r.status_code == 200 and r.json()["artifacts"] == []
    m2 = _meta(repo.list_messages(uid, sid2)[0])["artifacts"][0]
    assert m2["deleted"] is True and m2["size"] == 5


def test_frontend_deleted_artifact_placeholder_contract():
    """前端契约：deleted 产物渲染为不可点占位（含「已删除」与置灰样式）。"""
    web = Path(__file__).resolve().parent.parent / "src" / "web"
    js = (web / "js" / "artifacts.js").read_text(encoding="utf-8")
    css = (web / "app.css").read_text(encoding="utf-8")
    assert "a.deleted" in js
    assert "artifact deleted" in js
    assert "已删除" in js
    assert ".artifact.deleted" in css
