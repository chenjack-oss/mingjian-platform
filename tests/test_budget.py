# -*- coding: utf-8 -*-
"""部门 / 应用月度预算 + 80%/100% 告警 + 超预算动作（D5-6）单测。

覆盖：
  1. 预算状态纯函数：阈值 80/100、level/effect、成本/token 双维度、自然月边界与重置秒数
  2. 配置 API：应用预算（创建/PATCH/校验/清除）、部门预算（PATCH/校验/权限/审计）
  3. 运营视图：/v1/budgets（管理员）、/v1/orgs/{org_id}/budgets（owner/admin，成员 403）
  4. 请求入口动作：80% warn 仅告警（meta.budget effect=alert）；100% downgrade（强制 direct
     档 + meta 留痕 + 指标）；100% block（429 + X-Budget-* 头 + Retry-After + 不落消息）
  5. 部门预算：按部门成员（含其名下应用 Key）统计，只影响该部门成员；成本预算维度
  6. 管理后台 / 组织页前端契约
"""
from tests.frontend_utils import frontend_source
import datetime as dt

import pytest


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    db_file = tmp_path / "test_budget.db"
    storage = tmp_path / "files"
    monkeypatch.setenv("MJ_DB_URL", f"sqlite:///{db_file}")
    monkeypatch.setenv("MJ_STORAGE_ROOT", str(storage))
    from src import config as _cfg
    monkeypatch.setattr(_cfg.settings, "db_url", f"sqlite:///{db_file}")
    monkeypatch.setattr(_cfg.settings, "storage_root", str(storage))
    monkeypatch.setattr(_cfg.settings, "admin_token", "adm-test-token")
    monkeypatch.setattr(_cfg.settings, "cache_enabled", False)
    monkeypatch.setattr(_cfg.settings, "rate_enabled", False)
    monkeypatch.setattr(_cfg.settings, "allow_anonymous", False)
    monkeypatch.setattr(_cfg.settings, "redis_url", "")
    monkeypatch.setattr(_cfg.settings, "llm_price_input_per_million", 4.5)
    monkeypatch.setattr(_cfg.settings, "llm_price_output_per_million", 13.5)
    from src.db import engine as dbeng
    dbeng._engine = None
    dbeng._initialized = False
    dbeng.init_db()
    yield
    dbeng._engine = None
    dbeng._initialized = False


HDR = {"X-Admin-Token": "adm-test-token"}


def _user(client, name="员工", role="employee"):
    r = client.post("/v1/users", headers=HDR, json={"name": name, "role": role})
    assert r.status_code == 200, r.text
    d = r.json()
    return d["user"]["id"], {"X-API-Key": d["api_key"]}


def _app(client, owner_id, name="财务系统", **kw):
    body = {"name": name, "owner_id": owner_id, "scopes": "chat,usage"}
    body.update(kw)
    r = client.post("/v1/apps", headers=HDR, json=body)
    assert r.status_code == 200, r.text
    return r.json()["app"]["id"]


def _app_key(client, app_id):
    r = client.post(f"/v1/apps/{app_id}/keys", headers=HDR, json={"label": "k"})
    assert r.status_code == 200, r.text
    return {"X-API-Key": r.json()["api_key"]}


def _fake_execute(monkeypatch, answer="预算测试回答"):
    from src.session import service

    async def fake_execute(query, history, tier, thread_id):
        return {"content": answer, "meta": {"ok": True},
                "tools_used": [], "artifacts": [], "usage": {}}

    monkeypatch.setattr(service.executor, "execute", fake_execute)
    from src.agent import memory as mem

    async def _noop(*a, **k):
        return None

    monkeypatch.setattr(mem, "extract_memories", _noop)
    monkeypatch.setattr(mem, "summarize_episode", _noop)


def _seed_tokens(user_id, app_id, inp, out, model="m"):
    from src.db import repo
    if inp:
        repo.add_usage(user_id, "token_input", inp, model=model, app_id=app_id)
    if out:
        repo.add_usage(user_id, "token_output", out, model=model, app_id=app_id)


def test_budget_state_pure_thresholds_and_period():
    from src.governance import budget as B

    now = dt.datetime(2026, 12, 16, 12, 0, tzinfo=dt.timezone.utc)
    assert B.month_start(now) == dt.datetime(2026, 12, 1, tzinfo=dt.timezone.utc)
    assert B.next_month_start(now) == dt.datetime(2027, 1, 1, tzinfo=dt.timezone.utc)
    assert B.seconds_until_next_month(now) == int((dt.datetime(2027, 1, 1, tzinfo=dt.timezone.utc) - now).total_seconds())
    assert B.month_start(dt.datetime(2026, 12, 16)) == dt.datetime(2026, 12, 1, tzinfo=dt.timezone.utc)

    # 未设预算 → level none / effect none / 比例 None
    s0 = B.build_state("app", "a1", "x", "alert", None, None, 100, 100, now)
    assert s0["level"] == "none" and s0["effect"] == "none" and s0["max_ratio"] is None
    assert s0["ratios"] == {"tokens": None, "cny": None}
    assert s0["thresholds_hit"] == []

    # 79% → ok
    s1 = B.build_state("app", "a1", "x", "alert", 1000, None, 790, 0, now)
    assert s1["level"] == "ok" and s1["effect"] == "none" and s1["thresholds_hit"] == []
    assert s1["usage"]["tokens"] == 790 and s1["remaining"]["tokens"] == 210

    # 80% ~ <100% → warn，effect 恒为 alert（与动作无关）
    s2 = B.build_state("app", "a1", "x", "block", 1000, None, 800, 0, now)
    assert s2["level"] == "warn" and s2["effect"] == "alert"
    assert s2["thresholds_hit"] == ["80"] and s2["ratios"]["tokens"] == 0.8

    # 100% → over，按配置动作
    for act in ("alert", "downgrade", "block"):
        so = B.build_state("app", "a1", "x", act, 1000, None, 600, 400, now)
        assert so["level"] == "over" and so["effect"] == act
        assert so["thresholds_hit"] == ["80", "100"]
        assert so["remaining"]["tokens"] == 0

    # 成本维度：input 800/out 100 → (3600+1350)/1e6 = 0.00495 元
    sc = B.build_state("app", "a1", "x", "downgrade", None, 0.004, 800, 100, now)
    assert sc["usage"]["cny"] == 0.00495 and sc["level"] == "over" and sc["effect"] == "downgrade"
    assert sc["ratios"]["cny"] == round(0.00495 / 0.004, 4)
    # 非法动作回落 alert
    bad = B.build_state("app", "a1", "x", "nope", 100, None, 200, 0, now)
    assert bad["action"] == "alert" and bad["effect"] == "alert"


def test_budget_config_api_validation_and_ops_views():
    from fastapi.testclient import TestClient
    from src.api.server import app
    from src.db import repo

    repo.create_user("budget_admin", "admin")
    with TestClient(app) as client:
        owner_id, owner_h = _user(client, "owner")
        member_id, member_h = _user(client, "member")
        # /v1/budgets 仅管理员
        assert client.get("/v1/budgets").status_code == 403
        # 创建应用带预算
        r = client.post("/v1/apps", headers=HDR, json={
            "name": "财务系统", "owner_id": owner_id, "scopes": "chat",
            "budget_cny": 10, "budget_tokens": 100000, "budget_action": "downgrade"})
        assert r.status_code == 200, r.text
        app_id = r.json()["app"]["id"]
        assert r.json()["app"]["budget_cny"] == 10.0
        assert r.json()["app"]["budget_action"] == "downgrade"
        assert r.json()["budget"]["level"] == "ok"
        # 应用预算校验
        for bad in ({"budget_cny": 0}, {"budget_cny": -1}, {"budget_tokens": 0},
                    {"budget_tokens": -5}, {"budget_action": "nope"}):
            assert client.patch(f"/v1/apps/{app_id}", headers=HDR, json=bad).status_code == 400, bad
        p = client.patch(f"/v1/apps/{app_id}", headers=HDR,
                         json={"budget_cny": None, "budget_tokens": 500, "budget_action": "block"})
        assert p.status_code == 200, p.text
        assert p.json()["app"]["budget_cny"] is None and p.json()["app"]["budget_tokens"] == 500
        d = client.get(f"/v1/apps/{app_id}", headers=HDR).json()
        assert d["budget"]["limits"] == {"tokens": 500, "cny": None}

        # 部门预算（org owner 操作）
        org_id = client.post("/v1/orgs", headers=owner_h, json={"name": "研发部"}).json()["org"]["id"]
        client.post(f"/v1/orgs/{org_id}/members", headers=owner_h,
                    json={"user_id": member_id, "role": "member"})
        dept = client.post(f"/v1/orgs/{org_id}/departments", headers=owner_h,
                           json={"name": "算法组"}).json()["department"]
        dept_id = dept["id"]
        p = client.patch(f"/v1/orgs/{org_id}/departments/{dept_id}", headers=owner_h,
                         json={"budget_tokens": 5000, "budget_cny": 2.5, "budget_action": "downgrade"})
        assert p.status_code == 200, p.text
        dd = p.json()["department"]
        assert dd["budget_tokens"] == 5000 and dd["budget_cny"] == 2.5
        assert dd["budget_action"] == "downgrade"
        # 非 owner/admin（member）不可改；普通组织成员看不到预算视图
        assert client.patch(f"/v1/orgs/{org_id}/departments/{dept_id}", headers=member_h,
                            json={"budget_tokens": 1}).status_code == 403
        assert client.get(f"/v1/orgs/{org_id}/budgets", headers=member_h).status_code == 403
        # 非法值
        for bad in ({"budget_tokens": 0}, {"budget_tokens": -1}, {"budget_cny": 0},
                    {"budget_cny": -2}, {"budget_action": "boom"}):
            assert client.patch(f"/v1/orgs/{org_id}/departments/{dept_id}",
                                headers=owner_h, json=bad).status_code == 400, bad
        # null 清除
        p2 = client.patch(f"/v1/orgs/{org_id}/departments/{dept_id}", headers=owner_h,
                          json={"budget_cny": None})
        assert p2.status_code == 200
        assert p2.json()["department"]["budget_cny"] is None
        assert p2.json()["department"]["budget_tokens"] == 5000

        # 运营视图：org budgets（owner）+ budgets（admin）
        ob = client.get(f"/v1/orgs/{org_id}/budgets", headers=owner_h)
        assert ob.status_code == 200, ob.text
        od = ob.json()
        subjects = {(x["subject"], x["id"]) for x in od["items"]}
        assert ("department", dept_id) in subjects
        assert od["month"] and od["summary"]["total"] == len(od["items"])
        ab = client.get("/v1/budgets", headers=HDR)
        assert ab.status_code == 200
        items = ab.json()["items"]
        seen = {(x["subject"], x["id"]) for x in items}
        assert ("app", app_id) in seen and ("department", dept_id) in seen
        dept_item = next(x for x in items if x["subject"] == "department")
        assert dept_item["limits"] == {"tokens": 5000, "cny": None}
        assert dept_item["action"] == "downgrade"

    acts = [a for a in repo.list_audit(limit=100) if a["action"] == "dept_update"]
    assert any("budget_tokens" in (a.get("detail") or "") for a in acts)


def test_app_budget_warn_downgrade_block(monkeypatch):
    from fastapi.testclient import TestClient
    from src.api.server import app
    from src.db import repo

    _fake_execute(monkeypatch)
    with TestClient(app) as client:
        owner_id, _ = _user(client, "owner")
        app_id = _app(client, owner_id, name="财务系统", budget_tokens=1000,
                      budget_action="downgrade")
        ah = _app_key(client, app_id)
        sid = client.post("/v1/sessions", headers=ah, json={}).json()["session"]["id"]

        # 90%（warn）：不改变请求行为（仍按请求的 tool 档），meta.budget 记录告警
        _seed_tokens(owner_id, app_id, 800, 100)
        r = client.post(f"/v1/sessions/{sid}/messages", headers=ah,
                        json={"content": "查一下库存", "tier": "tool"})
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["tier"] == "tool", d.get("tier")
        bg = d["meta"]["budget"]
        assert bg["effect"] == "alert"
        assert bg["triggered"][0]["subject"] == "app"
        assert bg["triggered"][0]["level"] == "warn"
        assert bg["triggered"][0]["ratio"] == 0.9

        # 110%（over + downgrade）：强制 direct 档 + 清空模型/effort，meta 记录 downgrade
        _seed_tokens(owner_id, app_id, 200, 0)
        r2 = client.post(f"/v1/sessions/{sid}/messages", headers=ah,
                         json={"content": "再做一次分析", "tier": "tool",
                               "model": "deepseek-v4-pro", "effort": "max"})
        assert r2.status_code == 200, r2.text
        d2 = r2.json()
        assert d2["tier"] == "direct", d2.get("tier")
        bg2 = d2["meta"]["budget"]
        assert bg2["effect"] == "downgrade"
        assert bg2["triggered"][0]["level"] == "over" and bg2["triggered"][0]["action"] == "downgrade"
        # 指标：gauge 使用率 1.1 / 动作计数 downgrade
        from src.observe import metrics
        g = getattr(metrics.BUDGET_USED_RATIO.labels("app", app_id, "tokens"), "_value", None)
        assert g is None or g.get() == pytest.approx(1.1)
        c = getattr(metrics.BUDGET_ACTION.labels("app", "downgrade"), "_value", None)
        assert c is None or c.get() >= 1

        # 改 block：429 + 头 + 不落新消息
        assert client.patch(f"/v1/apps/{app_id}", headers=HDR,
                            json={"budget_action": "block"}).status_code == 200
        before = len(repo.list_messages(owner_id, sid))
        r3 = client.post(f"/v1/sessions/{sid}/messages", headers=ah,
                         json={"content": "会被拒绝", "tier": "direct"})
        assert r3.status_code == 429, r3.text
        assert r3.headers.get("X-Budget-Scope") == "app"
        assert r3.headers.get("X-Budget-Status") == "exceeded"
        assert int(r3.headers.get("Retry-After", "0")) > 0
        assert "本月预算已用尽" in r3.json()["detail"] and "应用" in r3.json()["detail"]
        assert len(repo.list_messages(owner_id, sid)) == before, "block 不应落用户消息"

        # 成本维度预算：清 token 预算，设极低成本预算 → 按 cny 触发 block
        p = client.patch(f"/v1/apps/{app_id}", headers=HDR,
                         json={"budget_tokens": None, "budget_cny": 0.001})
        assert p.status_code == 200
        bstate = p.json()["budget"]
        assert bstate["level"] == "over" and bstate["limits"] == {"tokens": None, "cny": 0.001}
        r4 = client.post(f"/v1/sessions/{sid}/messages", headers=ah,
                         json={"content": "成本预算拦截", "tier": "direct"})
        assert r4.status_code == 429
        assert "成本" in r4.json()["detail"]


def test_department_budget_enforcement_and_app_member_traffic(monkeypatch):
    from fastapi.testclient import TestClient
    from src.api.server import app
    from src.db import repo

    _fake_execute(monkeypatch)
    with TestClient(app) as client:
        owner_id, owner_h = _user(client, "owner")
        member_id, member_h = _user(client, "成员")
        # 给 owner 也灌一条归属他自己 dept 之外的消耗（不该影响部门预算）
        org_id = client.post("/v1/orgs", headers=owner_h,
                             json={"name": "研发中心"}).json()["org"]["id"]
        client.post(f"/v1/orgs/{org_id}/members", headers=owner_h,
                    json={"user_id": member_id, "role": "member"})
        dept_id = client.post(f"/v1/orgs/{org_id}/departments", headers=owner_h,
                              json={"name": "算法组"}).json()["department"]["id"]
        assert client.post(f"/v1/orgs/{org_id}/departments/{dept_id}/members",
                           headers=owner_h, json={"user_id": member_id}).status_code == 200
        p = client.patch(f"/v1/orgs/{org_id}/departments/{dept_id}", headers=owner_h,
                         json={"budget_tokens": 1000, "budget_action": "downgrade"})
        assert p.status_code == 200, p.text

        # 部门成员本月已用 1200 tokens（over）
        repo.add_usage(member_id, "token_input", 1200, model="m")
        sid = client.post("/v1/sessions", headers=member_h, json={}).json()["session"]["id"]
        r = client.post(f"/v1/sessions/{sid}/messages", headers=member_h,
                        json={"content": "部门预算降级", "tier": "tool"})
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["tier"] == "direct"
        bg = d["meta"]["budget"]
        assert bg["effect"] == "downgrade"
        assert bg["triggered"][0]["subject"] == "department"
        assert bg["triggered"][0]["id"] == dept_id and bg["triggered"][0]["level"] == "over"

        # 改成 block：成员请求 429（部门预算）；成员的「个人 Key」请求同样被拦
        assert client.patch(f"/v1/orgs/{org_id}/departments/{dept_id}", headers=owner_h,
                            json={"budget_action": "block"}).status_code == 200
        rb = client.post(f"/v1/sessions/{sid}/messages", headers=member_h,
                         json={"content": "部门预算拦截", "tier": "direct"})
        assert rb.status_code == 429, rb.text
        assert rb.headers.get("X-Budget-Scope") == "department"
        assert "部门" in rb.json()["detail"] and "本月预算已用尽" in rb.json()["detail"]

        # 成员名下应用 Key 的流量也计入部门成本中心：同样被部门预算 429 拦截
        app_id = _app(client, member_id, name="成员的应用")
        ah = _app_key(client, app_id)
        asid = client.post("/v1/sessions", headers=ah, json={}).json()["session"]["id"]
        ra = client.post(f"/v1/sessions/{asid}/messages", headers=ah,
                         json={"content": "应用流量也受部门预算约束", "tier": "direct"})
        assert ra.status_code == 429
        assert ra.headers.get("X-Budget-Scope") == "department"

        # 不在该部门的 owner 不受影响（响应 meta 无 budget 告警）
        osid = client.post("/v1/sessions", headers=owner_h, json={}).json()["session"]["id"]
        ro = client.post(f"/v1/sessions/{osid}/messages", headers=owner_h,
                         json={"content": "owner 不受别的部门预算影响", "tier": "direct"})
        assert ro.status_code == 200, ro.text
        assert "budget" not in ro.json()["meta"]

        # 组织预算视图（owner 可看）：部门 over
        ob = client.get(f"/v1/orgs/{org_id}/budgets", headers=owner_h).json()
        it = next(x for x in ob["items"] if x["subject"] == "department" and x["id"] == dept_id)
        assert it["level"] == "over" and it["ratios"]["tokens"] >= 1.2
        assert it["effect"] == "block" and it["action"] == "block"
        assert ob["summary"]["over"] >= 1


def test_budget_frontend_contract():
    from pathlib import Path
    html = frontend_source()
    for token in ('id="admBudgets"', 'id="admBudgetSummary"', 'id="admBudgetReload"',
                  "async function admLoadBudgets()", "预算与成本中心",
                  'id="admAppBudgetCny"', 'id="admAppBudgetTokens"', 'id="admAppBudgetAction"',
                  "budget_action:", "deptBudgetText", "data-dbudget",
                  "/v1/budgets"):
        assert token in html, token
