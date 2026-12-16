# -*- coding: utf-8 -*-
"""运营看板聚合单测：成功率/降级分布/P50-P95/来源覆盖率/反馈好评率/scope ACL。"""
from tests.frontend_utils import frontend_source
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    db_file = tmp_path / "test_ops.db"
    storage = tmp_path / "files"
    monkeypatch.setenv("MJ_DB_URL", f"sqlite:///{db_file}")
    monkeypatch.setenv("MJ_STORAGE_ROOT", str(storage))
    from src import config as _cfg
    monkeypatch.setattr(_cfg.settings, "db_url", f"sqlite:///{db_file}")
    monkeypatch.setattr(_cfg.settings, "storage_root", str(storage))
    monkeypatch.setattr(_cfg.settings, "admin_token", "adm-test-token")
    monkeypatch.setattr(_cfg.settings, "cache_enabled", False)
    monkeypatch.setattr(_cfg.settings, "rate_enabled", False)
    from src.db import engine as dbeng
    dbeng._engine = None
    dbeng._initialized = False
    dbeng.init_db()
    yield
    dbeng._engine = None
    dbeng._initialized = False


def _seed():
    from src.db import repo
    u1 = repo.create_user("ops_emp1", "employee")
    u2 = repo.create_user("ops_emp2", "employee")
    uid1, uid2 = u1["user"]["id"], u2["user"]["id"]
    s1 = repo.create_session(uid1, "s1")["id"]
    s2 = repo.create_session(uid2, "s2")["id"]
    # user 消息不计入请求数
    repo.add_message(s1, uid1, "user", "问一下电池", tier="auto")

    # emp1: ok/sources/task (2s), ok/rag 无来源 (4s), 降级 llm_unavailable (6s), 中断 client_aborted
    repo.add_message(s1, uid1, "assistant", "答1", tier="auto", meta={
        "ok": True, "degradation": "", "elapsed_sec": 2.0, "tools_used": ["task"],
        "sources": [{"source": "手册.pdf"}], "model": "deepseek-v4-pro",
        "decision": {"tier": "auto"}})
    repo.add_message(s1, uid1, "assistant", "答2", tier="rag", meta={
        "ok": True, "degradation": "", "elapsed_sec": 4.0, "tools_used": [],
        "model": "deepseek-v4.1-flash-1214"})
    repo.add_message(s1, uid1, "assistant", "答3", tier="auto", meta={
        "ok": False, "degradation": "llm_unavailable", "elapsed_sec": 6.0,
        "tools_used": [], "model": "deepseek-v4-pro"})
    repo.add_message(s1, uid1, "assistant", "答4（中断）", tier="rag", meta={
        "ok": True, "degradation": "client_aborted"})
    # emp2: ok direct (3s)
    repo.add_message(s2, uid2, "assistant", "答5", tier="direct", meta={
        "ok": True, "degradation": "", "elapsed_sec": 3.0,
        "evidence": {"citations": 0}, "model": "deepseek-flash"})

    msgs = repo.list_messages(uid1, s1)
    assistant_ids = [m["id"] for m in msgs if m["role"] == "assistant"]
    repo.add_feedback(uid1, assistant_ids[0], 1)
    repo.add_feedback(uid1, assistant_ids[1], -1)
    repo.add_usage(uid1, "token_input", 100, session_id=s1, model="deepseek-v4-pro")
    repo.add_usage(uid1, "token_output", 50, session_id=s1, model="deepseek-v4-pro")
    repo.add_usage(uid1, "cache_hit", 2, session_id=s1)
    return uid1, uid2, s1, s2


def test_ops_stats_collect_aggregates():
    from src.capabilities import ops_stats

    uid1, uid2, _, _ = _seed()
    d = ops_stats.collect(user_id=None, days=7)
    assert d["scope"] == "all" and d["days"] == 7
    o = d["overview"]
    assert o["requests"] == 5
    assert o["active_users"] == 2
    assert o["ok"] == 3 and o["degraded"] == 2
    assert o["success_rate"] == 0.6
    assert o["degraded_rate"] == 0.4
    # 延迟口径：仅成功且非研究（2s auto、4s rag、3s direct）→ 均值 3.0；P50=3.0、P95=4.0
    # 降级 6s 与中断样本不计入分位，但计入成功率/降级分布
    assert o["avg_sec"] == 3.0
    assert o["p50_sec"] == 3.0
    assert o["p95_sec"] == 4.0
    assert o["latency_sample_n"] == 3
    assert o["latency_basis"] == "successful_chat_excluding_research"
    assert d["research"]["requests"] == 0 and d["research"]["avg_sec"] is None
    # 只有第 1 条带 sources
    assert o["source_coverage"] == 0.2
    assert o["tokens_input"] == 100 and o["tokens_output"] == 50
    assert o["cache_hits"] == 2

    fb = d["feedback"]
    assert fb == {"up": 1, "down": 1, "total": 2, "positive_rate": 0.5}

    degr = {x["code"]: x["count"] for x in d["degradation_reasons"]}
    assert degr == {"llm_unavailable": 1, "client_aborted": 1}
    tools = {x["name"]: x["count"] for x in d["tools_top"]}
    assert tools == {"task": 1}
    tiers = d["by_tier"]
    assert tiers["auto"]["requests"] == 2 and tiers["auto"]["degraded"] == 1
    assert tiers["auto"]["avg_sec"] == 2.0          # 只看成功样本
    assert tiers["rag"]["requests"] == 2 and tiers["rag"]["avg_sec"] == 4.0
    assert tiers["direct"]["requests"] == 1
    # 日桶：固定 7 天，今天的桶里有 5 次请求
    assert len(d["by_day"]) == 7
    assert d["by_day"][-1]["requests"] == 5
    assert d["by_day"][-1]["degraded"] == 2
    assert d["by_day"][-1]["avg_sec"] == 3.0

    # 按用户过滤：只看 emp1
    d1 = ops_stats.collect(user_id=uid1, days=7)
    assert d1["scope"] == "self"
    assert d1["overview"]["requests"] == 4
    assert d1["overview"]["active_users"] == 1
    assert d1["overview"]["tokens_input"] == 100
    d2 = ops_stats.collect(user_id=uid2, days=7)
    assert d2["overview"]["requests"] == 1
    assert d2["feedback"]["total"] == 0 and d2["feedback"]["positive_rate"] is None


def test_ops_stats_handles_empty_and_bad_meta():
    from src.capabilities import ops_stats
    from src.db import repo

    uid = repo.create_user("empty", "employee")["user"]["id"]
    d = ops_stats.collect(user_id=uid, days=7)
    assert d["overview"]["requests"] == 0
    assert d["overview"]["success_rate"] is None
    assert d["overview"]["avg_sec"] is None and d["overview"]["p95_sec"] is None
    assert d["degradation_reasons"] == [] and d["tools_top"] == []
    assert len(d["by_day"]) == 7 and all(x["requests"] == 0 for x in d["by_day"])


def test_ops_api_scope_acl_and_ui_contract():
    from fastapi.testclient import TestClient
    from src.api.server import app
    from src.db import repo

    uid1, _, _, _ = _seed()
    emp = repo.create_user("api_emp", "employee")
    adm = repo.create_user("api_admin", "admin")
    eh = {"Authorization": "Bearer " + emp["api_key"]}
    ah = {"Authorization": "Bearer " + adm["api_key"]}
    with TestClient(app) as client:
        r = client.get("/v1/stats/overview?days=7", headers=eh)
        assert r.status_code == 200, r.text
        assert r.json()["scope"] == "self"
        # 非管理员请求全平台 → 403（不静默降级）
        assert client.get("/v1/stats/overview?scope=all", headers=eh).status_code == 403
        # 管理员请求全平台 → 200，包含种子数据
        r2 = client.get("/v1/stats/overview?days=7&scope=all", headers=ah)
        assert r2.status_code == 200
        body = r2.json()
        assert body["scope"] == "all" and body["overview"]["requests"] == 5
        # 非法 scope → 400
        assert client.get("/v1/stats/overview?scope=xxx", headers=ah).status_code == 400

    html = frontend_source()
    for needle in ("opsGrid", "renderOpsOverview", "/v1/stats/overview", "opsDays", "opsScope"):
        assert needle in html, f"运营看板缺少契约 {needle}"

def test_ops_stats_separates_research_from_chat_latency():
    from src.capabilities import ops_stats
    from src.db import repo

    u = repo.create_user("research_user", "employee")
    uid = u["user"]["id"]
    sid = repo.create_session(uid, "rs")["id"]
    repo.add_message(sid, uid, "assistant", "长报告", tier="research", meta={
        "ok": True, "degradation": "", "elapsed_sec": 100.0})
    repo.add_message(sid, uid, "assistant", "短答", tier="auto", meta={
        "ok": True, "degradation": "", "elapsed_sec": 2.0})
    d = ops_stats.collect(user_id=uid, days=7)
    o = d["overview"]
    assert o["requests"] == 2
    # 对话延迟只取 auto 的 2s，不被 100s 调研拉爆
    assert o["avg_sec"] == 2.0 and o["p95_sec"] == 2.0 and o["latency_sample_n"] == 1
    assert d["research"]["requests"] == 1
    assert d["research"]["avg_sec"] == 100.0 and d["research"]["p95_sec"] == 100.0
    assert d["by_tier"]["research"]["avg_sec"] == 100.0

