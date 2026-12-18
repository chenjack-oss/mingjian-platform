# -*- coding: utf-8 -*-
"""指标端点访问控制单测（2026-12-18 第四十四轮）。

背景：`/metrics` 挂在应用根路径，被 nginx `/mj/` 原样代理到公网 —— 线上实测
`GET /mj/metrics` 匿名 200（27KB），暴露内部路由清单/流量/模型调用/配额预算标签。
修复：`MJ_ENV=production/prod` 时只允许「容器内直连抓取（私网/回环且未经反代）」或
「带正确管理员令牌（X-Admin-Token / Bearer）」，其余 403；非生产保持开放。
"""
import asyncio

import pytest


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    db_file = tmp_path / "test_metrics_auth.db"
    storage = tmp_path / "files"
    monkeypatch.setenv("MJ_DB_URL", f"sqlite:///{db_file}")
    monkeypatch.setenv("MJ_STORAGE_ROOT", str(storage))
    from src import config as _cfg
    monkeypatch.setattr(_cfg.settings, "db_url", f"sqlite:///{db_file}")
    monkeypatch.setattr(_cfg.settings, "storage_root", str(storage))
    monkeypatch.setattr(_cfg.settings, "admin_token", "adm-metrics-token")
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


def test_metrics_access_policy_pure():
    from src.api import security as S

    # 非生产：保持开放（本地开发/测试便利）
    assert S.metrics_access_allowed("", {}, prod=False) is True
    assert S.metrics_access_allowed("8.8.8.8", {"X-Forwarded-For": "8.8.8.8"},
                                    prod=False) is True

    tok = "adm-metrics-token"
    # 生产 + 容器内直连（私网 IP、无转发头）→ 放行（Prometheus 抓取路径）
    assert S.metrics_access_allowed("172.18.0.5", {}, prod=True, admin_token=tok) is True
    assert S.metrics_access_allowed("127.0.0.1", {}, prod=True, admin_token=tok) is True
    assert S.metrics_access_allowed("::1", {}, prod=True, admin_token=tok) is True
    assert S.metrics_access_allowed("10.0.0.8", {}, prod=True, admin_token=tok) is True
    # 生产 + 公网来源 → 拒绝
    assert S.metrics_access_allowed("8.8.8.8", {}, prod=True, admin_token=tok) is False
    assert S.metrics_access_allowed("testclient", {}, prod=True, admin_token=tok) is False
    # 生产 + 经 nginx 反代（哪怕来源是本机回环，带转发头）→ 拒绝
    for hdrs in ({"X-Forwarded-For": "8.8.8.8"},
                 {"X-Real-IP": "8.8.8.8"},
                 {"X-Forwarded-Proto": "http"}):
        assert S.metrics_access_allowed("127.0.0.1", hdrs, prod=True, admin_token=tok) is False
    # 生产 + 正确管理员令牌 → 放行（X-Admin-Token 或 Authorization: Bearer）
    assert S.metrics_access_allowed("8.8.8.8", {"X-Admin-Token": tok},
                                    prod=True, admin_token=tok) is True
    assert S.metrics_access_allowed("8.8.8.8", {"X-Forwarded-For": "8.8.8.8",
                                                    "Authorization": f"Bearer {tok}"},
                                    prod=True, admin_token=tok) is True
    # 错误/缺失令牌 + 管理员令牌未配置（fail-closed）→ 拒绝
    assert S.metrics_access_allowed("8.8.8.8", {"X-Admin-Token": "wrong"},
                                    prod=True, admin_token=tok) is False
    assert S.metrics_access_allowed("8.8.8.8", {"X-Admin-Token": tok},
                                    prod=True, admin_token="") is False
    # 非 ASCII 令牌不抛异常（常量时间比较前先编码）
    assert S.metrics_access_allowed("8.8.8.8", {"X-Admin-Token": "令牌非ascii"},
                                    prod=True, admin_token=tok) is False


def test_metrics_endpoint_blocks_public_anonymous_in_production(monkeypatch):
    from fastapi.testclient import TestClient
    from src.api.server import app

    with TestClient(app) as client:
        # 非生产：匿名可读（既有行为不变）
        monkeypatch.delenv("MJ_ENV", raising=False)
        r_dev = client.get("/metrics")
        assert r_dev.status_code == 200
        assert "mj_http_requests_total" in r_dev.text

        # 生产：匿名 403；经反代的匿名 403；错误令牌 403
        monkeypatch.setenv("MJ_ENV", "production")
        r_anon = client.get("/metrics")
        assert r_anon.status_code == 403
        assert "mj_http_requests_total" not in r_anon.text
        assert "仅限内网抓取或管理员令牌" in r_anon.json()["detail"]
        r_proxied = client.get("/metrics", headers={"X-Forwarded-For": "8.8.8.8",
                                                    "X-Real-IP": "8.8.8.8"})
        assert r_proxied.status_code == 403
        assert client.get("/metrics", headers={"X-Admin-Token": "wrong"}).status_code == 403

        # 生产 + 正确管理员令牌 → 放行
        r_ok = client.get("/metrics", headers={"X-Admin-Token": "adm-metrics-token"})
        assert r_ok.status_code == 200
        assert "mj_http_requests_total" in r_ok.text
        r_bearer = client.get("/metrics", headers={"Authorization": "Bearer adm-metrics-token"})
        assert r_bearer.status_code == 200
    monkeypatch.delenv("MJ_ENV", raising=False)


def test_metrics_endpoint_allows_internal_direct_scrape_in_production(monkeypatch):
    """容器内 Prometheus 直连（私网 IP、无转发头）必须继续 200 —— 别把监控抓瞎。"""
    import httpx
    from src.api.server import app

    monkeypatch.setenv("MJ_ENV", "production")

    async def _get(host: str):
        transport = httpx.ASGITransport(app=app, client=(host, 51234))
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            return await ac.get("/metrics")

    r_internal = asyncio.run(_get("172.18.0.5"))
    assert r_internal.status_code == 200
    assert "mj_http_requests_total" in r_internal.text

    r_public = asyncio.run(_get("8.8.8.8"))
    assert r_public.status_code == 403
    monkeypatch.delenv("MJ_ENV", raising=False)
