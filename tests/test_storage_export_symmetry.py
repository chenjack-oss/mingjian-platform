# -*- coding: utf-8 -*-
"""存储配额与导出截断口径回归（2026-12-23 审查，第四十九轮）。

两个实测复现的真实缺口：
  1. 生成产物（write_document 落的 .md）完全不在存储配额里：
     `storage_quota_state` 只统计 files 表（上传原件），1MB 配额下连写两份 ~750KB
     产物都成功且 `used_bytes` 仍是 0 —— 单账号可无限落盘写满磁盘；
     配额快照也看不出占用来源（上传 vs 产物）。
  2. `/v1/me/export` 对 tasks(1000)/entities(2000)/memories(1000)/feedback(500)
     有单次上限但**静默截断**：1005 条记忆只导出 1000 条，响应里没有任何标记，
     而「清空」会把 1005 条全删 —— 导出与清空对不上账；且 counts 里根本没有 memories。
"""
from pathlib import Path

import pytest

KB = 1024
MB = 1024 * 1024


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    db_file = tmp_path / "test_storage_sym.db"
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


def _user(name, role="employee"):
    from src.db import repo
    created = repo.create_user(name, role)
    return created["user"]["id"]


def _write(uid, sid, filename, title, content):
    from src import context
    from src.capabilities.files import write_document
    with context.bind(user_id=uid, session_id=sid):
        return write_document.func(filename, title, content)


def test_write_document_shares_storage_quota_with_uploads(monkeypatch):
    """产物与上传原件共用同一份个人配额：写产物计入 used、超限拒写不落盘、按用户隔离。"""
    from src.config import settings
    from src.db import repo
    from src.identity.namespace import storage_dir
    from src.services import files_service
    from src.services.errors import PayloadTooLargeError

    monkeypatch.setattr(settings, "storage_quota_mb", 1)          # 1MB 配额
    uid = _user("配额甲")
    uid_b = _user("配额乙")
    sid = repo.create_session(uid, "t")["id"]
    sid_b = repo.create_session(uid_b, "t")["id"]
    room = Path(storage_dir(settings.storage_root, uid, sid))

    st0 = files_service.storage_quota_state(uid)
    assert st0["used_bytes"] == 0 and st0["upload_bytes"] == 0 and st0["artifact_bytes"] == 0
    assert st0["limit_bytes"] == 1 * MB and st0["unlimited"] is False

    # 写一份 ~400KB 产物（130K 汉字 ≈ 390KB UTF-8 + 审计章节）
    out = _write(uid, sid, "report.md", "大文档", "正" * (130 * KB))
    assert out["ok"] is True, out
    assert (room / out["filename"]).is_file()
    st1 = files_service.storage_quota_state(uid)
    art = st1["artifact_bytes"]
    assert art >= 380 * KB, "产物必须计入 artifact_bytes"
    assert st1["upload_bytes"] == 0
    assert st1["used_bytes"] == art
    assert st1["remaining_bytes"] == 1 * MB - art
    # /v1/files 的 storage 快照走同一份口径（HTTP 层直接调用服务函数）
    listed = files_service.list_files(uid)["storage"]
    assert listed["used_bytes"] == art and listed["artifact_bytes"] == art

    # 再写一份 ~750KB 产物 → 超出 1MB 配额：拒写、不落盘、返回明确原因与快照
    out2 = _write(uid, sid, "report2.md", "超大", "字" * (250 * KB))
    assert out2["ok"] is False and out2.get("quota_exceeded") is True
    assert "个人存储空间不足" in out2["error"] and "生成产物" in out2["error"]
    assert not (room / "report2.md").exists()
    assert out2["storage"]["limit_bytes"] == 1 * MB
    assert files_service.storage_quota_state(uid)["used_bytes"] == art, "被拒写的产物不得计入占用"

    # 上传与产物共用额度：剩余额度之外的 blob 413（含分解说明）
    remain = 1 * MB - art
    with pytest.raises(PayloadTooLargeError) as ei:
        files_service.upload_file(uid, sid, "u.txt", b"x" * (remain + KB))
    detail = str(ei.value)
    assert "个人存储空间不足" in detail and "生成产物" in detail

    # 额度内的小文件可上传，used = 产物 + 上传
    files_service.upload_file(uid, sid, "small.txt", b"y" * 1024)
    st2 = files_service.storage_quota_state(uid)
    assert st2["upload_bytes"] == 1024
    assert st2["used_bytes"] == art + 1024
    assert st2["remaining_bytes"] == 1 * MB - art - 1024

    # 配额按用户隔离：乙仍可写产物
    out_b = _write(uid_b, sid_b, "b.md", "乙的文档", "乙的内容")
    assert out_b["ok"] is True
    assert files_service.storage_quota_state(uid_b)["artifact_bytes"] > 0


def test_session_delete_and_purge_release_artifact_quota(monkeypatch):
    """删除会话 / 一键清空后产物占用必须归零（否则配额永远回不来）。"""
    from src.config import settings
    from src.db import repo
    from src.services import data_service, files_service

    monkeypatch.setattr(settings, "storage_quota_mb", 1)
    uid = _user("释放甲")
    sid1 = repo.create_session(uid, "a")["id"]
    sid2 = repo.create_session(uid, "b")["id"]

    out = _write(uid, sid1, "big.md", "大文档", "正" * (200 * KB))   # ~600KB
    assert out["ok"] is True
    used = files_service.storage_quota_state(uid)["used_bytes"]
    assert used >= 580 * KB
    # 同一时间另一会话再写 ~600KB → 超配额被拒
    blocked = _write(uid, sid2, "big2.md", "大文档2", "正" * (200 * KB))
    assert blocked["ok"] is False and blocked.get("quota_exceeded") is True

    # 删除占着产物的会话 → 磁盘目录一并清理 → 配额释放
    data_service.delete_session(uid, sid1)
    assert files_service.storage_quota_state(uid)["used_bytes"] == 0
    ok = _write(uid, sid2, "big2.md", "大文档2", "正" * (200 * KB))
    assert ok["ok"] is True
    assert files_service.storage_quota_state(uid)["used_bytes"] >= 580 * KB

    # 一键清空后归零
    data_service.purge_user_data(uid, "DELETE")
    st = files_service.storage_quota_state(uid)
    assert st["used_bytes"] == 0 and st["artifact_bytes"] == 0 and st["upload_bytes"] == 0


def test_export_reports_totals_and_truncation(monkeypatch):
    """导出被单次上限截断时必须显式标出（counts 补 memories、totals 真实总数、truncated 明细）。"""
    from src.db import repo
    from src.services import data_service

    uid = _user("导出截断甲")
    sid = repo.create_session(uid, "t")["id"]
    for i in range(3):
        mi = repo.add_message(sid, uid, "user", f"问题{i}")
        repo.create_task(uid, sid, "research", f"任务{i}")
        repo.upsert_entity(uid, f"实体{i}")
        repo.upsert_memory(uid, "user", "fact", f"记忆{i}")
        repo.add_feedback(uid, mi, 1 if i % 2 == 0 else -1, f"反馈{i}", "ok")

    # 把单次上限压到 1 条，触发四类集合同时截断（不依赖插 1000+ 行）
    from src.config import settings
    for _k in ("export_limit_tasks", "export_limit_entities",
               "export_limit_memories", "export_limit_feedback"):
        monkeypatch.setattr(settings, _k, 1)
    exp = data_service.export_user_data(uid)
    c, tot, tr = exp["counts"], exp["totals"], exp["truncated"]

    assert c["memories"] == 1 and "memories" in c, "counts 必须包含 memories"
    assert (c["tasks"], c["entities"], c["feedback"]) == (1, 1, 1)
    assert c["sessions"] == 1 and c["messages"] == 3 and c["files"] == 0
    assert tot["tasks"] == 3 and tot["entities"] == 3 and tot["memories"] == 3 and tot["feedback"] == 3
    # 无上限/未截断的集合同样给出真实总数，且与 counts 一致
    assert tot["sessions"] == 1 and tot["messages"] == 3 and tot["files"] == 0
    assert set(tr) == {"tasks", "entities", "memories", "feedback"}
    for k in tr:
        assert tr[k] == {"exported": 1, "total": 3, "limit": 1}
    assert "截断" in exp["note"] and "tasks 已导出 1 / 共 3" in exp["note"]
    assert exp["export_limits"]["memories"] == 1
    assert len(exp["memories"]) == 1 and len(exp["tasks"]) == 1
    assert len(exp["entities"]) == 1 and len(exp["feedback"]) == 1

    # 未超上限（默认上限）时不标截断，totals == counts，note 不带告警
    for _k, _v in (("export_limit_tasks", 1000), ("export_limit_entities", 2000),
                   ("export_limit_memories", 1000), ("export_limit_feedback", 500)):
        monkeypatch.setattr(settings, _k, _v)
    full = data_service.export_user_data(uid)
    assert full["truncated"] == {}
    assert full["totals"] == full["counts"]
    assert full["counts"]["memories"] == 3 and full["counts"]["tasks"] == 3
    assert "截断" not in full["note"]


def test_storage_and_truncation_ui_contract():
    """前端契约：数据面板展示存储占用（含产物/上传分解），导出提示带截断告警。"""
    from tests.frontend_utils import frontend_source

    src = frontend_source()
    for token in ("meStorage", "renderMeStorage", "/v1/files?limit=1",
                  "upload_bytes", "artifact_bytes", "d.truncated", "c.memories",
                  "已被单次导出上限截断", "共用同一配额"):
        assert token in src, f"前端缺少存储/导出契约: {token}"
