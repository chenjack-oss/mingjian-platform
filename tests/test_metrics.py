# -*- coding: utf-8 -*-
"""P5 监控指标验证：埋点不抛 + /metrics 端点 + HTTP middleware。"""
import pytest


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    db_file = tmp_path / "test_metrics.db"
    monkeypatch.setenv("MJ_DB_URL", f"sqlite:///{db_file}")
    from src import config as _cfg
    monkeypatch.setattr(_cfg.settings, "db_url", f"sqlite:///{db_file}")
    from src.db import engine as dbeng
    dbeng._engine = None
    dbeng._initialized = False
    dbeng.init_db()
    yield
    dbeng._engine = None
    dbeng._initialized = False


def test_埋点函数不抛异常():
    from src.observe import metrics
    metrics.record_tool_call("kb_search", True)
    metrics.record_tool_call("hr_query", False)   # deny 分支
    metrics.record_authz_denied("tool")
    metrics.record_memory_inject("semantic")
    metrics.record_memory_inject("full")


def test_metrics模块降级标志():
    from src.observe import metrics
    # 装了 prometheus-client 应为 True
    assert metrics.ENABLED is True


def test_metrics端点返回prometheus格式():
    from fastapi.testclient import TestClient

    from src.api.server import app

    with TestClient(app) as client:
        r = client.get("/metrics")
    assert r.status_code == 200
    body = r.text
    # 触发过埋点后，应有对应指标名
    assert "mj_tool_calls_total" in body
    assert "mj_authz_denied_total" in body


def test_http请求被middleware记录():
    from fastapi.testclient import TestClient

    from src.api.server import app

    with TestClient(app) as client:
        client.get("/health")                     # 触发 middleware
        r = client.get("/metrics")
    assert "mj_http_requests_total" in r.text
