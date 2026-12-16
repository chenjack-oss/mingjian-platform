# -*- coding: utf-8 -*-
"""组织与协作页单测：后端组织/成员/用量 API 契约 + 前端页面契约。"""
from tests.frontend_utils import frontend_source
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    db_file = tmp_path / "test_orgs_ui.db"
    storage = tmp_path / "files"
    monkeypatch.setenv("MJ_DB_URL", f"sqlite:///{db_file}")
    monkeypatch.setenv("MJ_STORAGE_ROOT", str(storage))
    from src import config as _cfg
    monkeypatch.setattr(_cfg.settings, "db_url", f"sqlite:///{db_file}")
    monkeypatch.setattr(_cfg.settings, "storage_root", str(storage))
    monkeypatch.setattr(_cfg.settings, "cache_enabled", False)
    monkeypatch.setattr(_cfg.settings, "rate_enabled", False)
    from src.db import engine as dbeng
    dbeng._engine = None
    dbeng._initialized = False
    dbeng.init_db()
    yield
    dbeng._engine = None
    dbeng._initialized = False


def test_org_api_flow_matches_frontend_contract():
    from fastapi.testclient import TestClient
    from src.api.server import app
    from src.db import repo

    owner = repo.create_user("org_owner", "employee")
    member = repo.create_user("org_member", "employee")
    outsider = repo.create_user("org_out", "employee")
    ho = {"X-API-Key": owner["api_key"]}
    hm = {"X-API-Key": member["api_key"]}
    hx = {"X-API-Key": outsider["api_key"]}

    with TestClient(app) as client:
        # 创建组织：创建者自动成为 owner
        r = client.post("/v1/orgs", headers=ho, json={"name": "研发一组"})
        assert r.status_code == 200, r.text
        org = r.json()["org"]
        oid = org["id"]
        assert org["name"] == "研发一组"

        # 列表含 role 字段（前端显示「我的角色」）
        lst = client.get("/v1/orgs", headers=ho).json()
        assert lst["count"] == 1 and lst["orgs"][0]["role"] == "owner"
        assert client.get("/v1/orgs", headers=hx).json()["count"] == 0

        # 加成员：非成员不能加
        bad = client.post(f"/v1/orgs/{oid}/members", headers=hx,
                          json={"user_id": member["user"]["id"], "role": "member"})
        assert bad.status_code == 403
        ok = client.post(f"/v1/orgs/{oid}/members", headers=ho,
                         json={"user_id": member["user"]["id"], "role": "member"})
        assert ok.status_code == 200, ok.text

        # 成员可见详情与成员表（含 name 字段供前端渲染）
        det = client.get(f"/v1/orgs/{oid}", headers=hm)
        assert det.status_code == 200
        members = det.json()["members"]
        assert {m["user_id"] for m in members} == {owner["user"]["id"], member["user"]["id"]}
        assert all("name" in m and "role" in m for m in members)

        # 改角色 member -> admin
        up = client.patch(f"/v1/orgs/{oid}/members/{member['user']['id']}",
                          headers=ho, json={"role": "admin"})
        assert up.status_code == 200
        det2 = client.get(f"/v1/orgs/{oid}", headers=ho).json()
        roles = {m["user_id"]: m["role"] for m in det2["members"]}
        assert roles[member["user"]["id"]] == "admin"
        assert roles[owner["user"]["id"]] == "owner"

        # owner 不可被改/移除
        assert client.patch(f"/v1/orgs/{oid}/members/{owner['user']['id']}",
                            headers=ho, json={"role": "member"}).status_code == 403
        assert client.delete(f"/v1/orgs/{oid}/members/{owner['user']['id']}",
                             headers=ho).status_code == 403

        # 用量聚合返回前端所需字段
        usage = client.get(f"/v1/orgs/{oid}/usage", headers=ho)
        assert usage.status_code == 200
        u = usage.json()
        assert u["member_count"] == 2
        assert set(u["totals"]) >= {"input_tokens", "output_tokens", "cost"}
        assert isinstance(u["by_model"], list)

        # 移除成员
        rm = client.delete(f"/v1/orgs/{oid}/members/{member['user']['id']}", headers=ho)
        assert rm.status_code == 200
        assert client.get(f"/v1/orgs/{oid}", headers=hm).status_code == 403

        # 非 owner 不可删组织
        client.post(f"/v1/orgs/{oid}/members", headers=ho,
                    json={"user_id": member["user"]["id"], "role": "member"})
        assert client.delete(f"/v1/orgs/{oid}", headers=hm).status_code == 403
        assert client.delete(f"/v1/orgs/{oid}", headers=ho).status_code == 200


def test_orgs_frontend_contract():
    html = frontend_source()
    assert 'data-view="orgs"' in html and 'id="view-orgs"' in html
    assert "if(v==='orgs') renderOrgs();" in html
    assert "async function renderOrgs()" in html and "async function orgCreate()" in html
    assert "async function openOrg(" in html and "async function orgLoadDetail()" in html
    assert "/v1/orgs" in html and "/usage" in html and "/members/" in html
    # owner 行不给改/移除按钮；由服务端强制
    assert "owner 不可改/移除" in html
    # 所有用户输入/名称渲染都经过 esc
    assert "esc(o.name || '-')" in html and "esc(m.name || '-')" in html
    assert "esc(m.name || m.user_id || '')" in html
    # 租户配额（P7）：组织页配额卡片 + 编辑/保存契约
    assert 'id="orgQuotaInfo"' in html and 'id="orgQuotaSave"' in html
    assert "async function orgLoadQuota()" in html and "async function orgSaveQuota()" in html
    assert "'/quota'" in html and "await orgLoadQuota();" in html
    # 个人配额覆盖：管理后台编辑表单两个字段 + 提交 payload
    assert 'id="admEditQMsg"' in html and 'id="admEditQSearch"' in html
    assert "quota_messages_per_day" in html and "quota_searches_per_day" in html
    # 审计动作中文标签
    assert "org_quota_update:'修改组织配额'" in html
