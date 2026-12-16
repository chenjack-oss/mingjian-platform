# -*- coding: utf-8 -*-
"""异步任务历史页单测：/v1/tasks 契约 + 前端页面契约。"""
from tests.frontend_utils import frontend_source
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    db_file = tmp_path / "test_tasks_ui.db"
    storage = tmp_path / "files"
    monkeypatch.setenv("MJ_DB_URL", f"sqlite:///{db_file}")
    monkeypatch.setenv("MJ_STORAGE_ROOT", str(storage))
    from src import config as _cfg
    monkeypatch.setattr(_cfg.settings, "db_url", f"sqlite:///{db_file}")
    monkeypatch.setattr(_cfg.settings, "storage_root", str(storage))
    monkeypatch.setattr(_cfg.settings, "cache_enabled", False)
    monkeypatch.setattr(_cfg.settings, "rate_enabled", False)
    monkeypatch.setattr(_cfg.settings, "allow_anonymous", False)
    from src.db import engine as dbeng
    dbeng._engine = None
    dbeng._initialized = False
    dbeng.init_db()
    yield
    dbeng._engine = None
    dbeng._initialized = False


def test_tasks_list_and_detail_contract():
    from fastapi.testclient import TestClient
    from src.api.server import app
    from src.db import repo

    a = repo.create_user("task_a", "employee")
    b = repo.create_user("task_b", "employee")
    sid = repo.create_session(a["user"]["id"], "调研会话")["id"]
    ha = {"X-API-Key": a["api_key"]}
    hb = {"X-API-Key": b["api_key"]}

    t_ok = repo.create_task(a["user"]["id"], sid, "research", "深度调研一下 RAG 落地", "dk1")
    repo.update_task(t_ok["id"], status="success", result={
        "content": "# 调研报告\n\n正文", "tier": "research", "message_id": 1,
        "artifacts": [{"name": "report.md", "size": 12}],
        "meta": {"elapsed_sec": 12.3,
                 "timing": {"total_ms": 12300, "first_token_ms": 2100, "prefetch_ms": 0},
                 "run_stats": {"model_rounds": 2, "tool_calls": 1, "sources": 2, "chars": 99}},
    })
    t_fail = repo.create_task(a["user"]["id"], sid, "research", "失败的任务", "dk2")
    repo.update_task(t_fail["id"], status="failure", error="RuntimeError: boom")

    with TestClient(app) as client:
        # 列表：含排序/字段，且不带大 result 体
        r = client.get("/v1/tasks?limit=10", headers=ha)
        assert r.status_code == 200, r.text
        rows = r.json()["tasks"]
        assert len(rows) == 2
        assert all("result" not in x for x in rows)
        by_id = {x["id"]: x for x in rows}
        assert by_id[t_ok["id"]]["status"] == "success"
        assert by_id[t_ok["id"]]["session_id"] == sid
        assert by_id[t_fail["id"]]["error"] == "RuntimeError: boom"
        assert by_id[t_ok["id"]]["query"] == "深度调研一下 RAG 落地"

        # 详情：带 result（正文/产物/meta 供前端渲染与下载）
        det = client.get(f"/v1/tasks/{t_ok['id']}", headers=ha).json()["task"]
        assert det["result"]["content"].startswith("# 调研报告")
        assert det["result"]["artifacts"] == [{"name": "report.md", "size": 12}]
        assert det["result"]["meta"]["timing"]["first_token_ms"] == 2100

        # 越权拿别人的任务当不存在
        assert client.get(f"/v1/tasks/{t_ok['id']}", headers=hb).status_code == 404
        assert client.get("/v1/tasks", headers=hb).json()["tasks"] == []
        assert client.get("/v1/tasks").status_code == 401


def test_tasks_frontend_contract():
    html = frontend_source()
    assert 'data-view="tasks"' in html and 'id="view-tasks"' in html
    assert "if(v==='tasks') renderTasks();" in html
    assert "async function renderTasks()" in html and "async function viewTask(tid)" in html
    assert "/v1/tasks?limit=50" in html and "/retry" in html
    assert "下载报告 (.md)" in html and "打开所在会话" in html
    # 任务状态标签/用户提问/错误详情都要转义或用 textContent
    assert "taskStatusTag(t.status)" in html
    assert "esc((t.query || '').slice(0, 80))" in html
    assert "det.textContent = t.error;" in html
    assert "obsTags(res.meta)" in html
