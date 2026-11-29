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


def _denied(level):
    """读 AUTHZ_DENIED 某个 level 的累计值（未出现过的标签返回 None）。"""
    from prometheus_client import REGISTRY
    return REGISTRY.get_sample_value("mj_authz_denied_total", {"level": level})


def test_拒绝按层级分别计数():
    """越权卡在哪一层必须能分开看——否则面板只会有一条 'tool' 曲线。

    这条用例锁的就是那个 bug：早先 record_tool_call 里顺手记 level="tool"，
    导致 resource/param 层的拒绝全被算成工具层，分层信号被抹平。
    """
    from src.authz import check_tool_permission
    from src.db import engine as db
    from src.db.engine import documents as docs

    db.execute(docs.insert().values(id="m_doc_hr", org_id="o1", dept_id="d_hr",
                                    secret_level=3, owner_id="h1"))

    def _u(uid, role, dept):
        return {"id": uid, "role": role, "dept_id": dept, "org_id": "o1",
                "secret_clearance": {"employee": 2, "manager": 3, "hr": 3}.get(role, 1)}

    cases = [
        # (level, 工具, 参数, 用户)
        ("auth", "kb_search", {}, None),                                    # 未认证
        ("tool", "hr_query", {}, _u("u1", "employee", "d_ai")),              # 角色无权
        ("resource", "read_uploaded_file", {"doc_id": "m_doc_hr"},
         _u("u1", "employee", "d_ai")),                                      # 跨部门机密
        ("param", "hr_query", {"user_id": "u999"}, _u("u2", "hr", "d_hr")),  # 查他人数据
    ]
    for level, tool, args, user in cases:
        before = _denied(level) or 0.0
        ok, reason = check_tool_permission(tool, args, user)
        assert not ok, f"{level} 层应拒绝，实际放行"
        assert reason, f"{level} 层拒绝必须带原因"
        after = _denied(level) or 0.0
        assert after == before + 1, f"{level} 层拒绝未计入指标（{before} → {after}）"


def test_放行不产生拒绝指标():
    from src.authz import check_tool_permission
    before = _denied("tool") or 0.0
    ok, _ = check_tool_permission("kb_search", {},
                                 {"id": "u3", "role": "employee",
                                  "dept_id": "d_ai", "org_id": "o1",
                                  "secret_clearance": 2})
    assert ok
    assert (_denied("tool") or 0.0) == before, "放行不应计入拒绝"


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
