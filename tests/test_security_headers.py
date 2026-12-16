# -*- coding: utf-8 -*-
"""安全加固单测：HTTP 安全响应头 + CORS 最小权限 + 管理令牌比较（第二十二轮）。

覆盖：
  1. 纯函数 build_security_headers：必需头齐全 / HSTS 仅 HTTPS / /v1/* 带 no-store
  2. 中间件真实生效：/health、/（HTML）、401 的 /v1/usage 都带安全头
  3. X-Forwarded-Proto: https（反代终止 TLS）时下发 HSTS
  4. CORS 方法与请求头白名单收敛（不含 "*"）
  5. 管理令牌：缺失/错误/非 ASCII 一律 403（非 500），正确令牌放行
"""
import pytest


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    db_file = tmp_path / "test_security_headers.db"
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
    from src.db import engine as dbeng
    dbeng._engine = None
    dbeng._initialized = False
    dbeng.init_db()
    yield
    dbeng._engine = None
    dbeng._initialized = False


def test_build_security_headers_pure():
    from src.api import security as S

    h = S.build_security_headers("/mj/")
    assert h["X-Content-Type-Options"] == "nosniff"
    assert h["X-Frame-Options"] == "DENY"
    assert h["Referrer-Policy"] == "no-referrer"
    assert "geolocation=()" in h["Permissions-Policy"]
    assert "camera=()" in h["Permissions-Policy"]
    assert h["Cross-Origin-Opener-Policy"] == "same-origin"
    csp = h["Content-Security-Policy"]
    for needle in ("default-src 'self'", "object-src 'none'",
                   "base-uri 'self'", "form-action 'self'",
                   "frame-ancestors 'none'", "connect-src 'self'"):
        assert needle in csp, csp
    # HTTP 下不下发 HSTS；非 API 路径不强制 no-store（静态页可缓存）
    assert "Strict-Transport-Security" not in h
    assert "Cache-Control" not in h

    # /v1/* API 响应禁止缓存
    hv = S.build_security_headers("/v1/usage")
    assert hv["Cache-Control"] == "no-store"

    # HTTPS 才下发 HSTS
    hh = S.build_security_headers("/health", https=True)
    assert hh["Strict-Transport-Security"] == "max-age=31536000; includeSubDomains"

    # 协议判定：直连 scheme / 反代头（取链上第一个）
    assert S.is_https_request("https", "") is True
    assert S.is_https_request("http", "https") is True
    assert S.is_https_request("http", "https, http") is True
    assert S.is_https_request("http", "http") is False
    assert S.is_https_request("http", "") is False


def test_responses_carry_security_headers():
    from fastapi.testclient import TestClient
    from src.api.server import app

    with TestClient(app) as client:
        for path in ("/health", "/"):
            r = client.get(path)
            assert r.status_code == 200, path
            h = r.headers
            assert h.get("x-content-type-options") == "nosniff", path
            assert h.get("x-frame-options") == "DENY", path
            assert h.get("referrer-policy") == "no-referrer", path
            assert "frame-ancestors 'none'" in h.get("content-security-policy", ""), path
            assert h.get("cross-origin-opener-policy") == "same-origin", path
            assert h.get("strict-transport-security") is None, path

        # 401 响应同样带安全头；/v1/* 带 no-store
        r401 = client.get("/v1/usage")
        assert r401.status_code == 401
        assert r401.headers.get("x-content-type-options") == "nosniff"
        assert r401.headers.get("cache-control") == "no-store"

        # 反代终止 TLS（X-Forwarded-Proto: https）→ 下发 HSTS
        r_https = client.get("/health", headers={"X-Forwarded-Proto": "https"})
        assert r_https.headers.get("strict-transport-security") == \
            "max-age=31536000; includeSubDomains"
        # 明文 http 的转发头不下发
        r_plain = client.get("/health", headers={"X-Forwarded-Proto": "http"})
        assert r_plain.headers.get("strict-transport-security") is None


def test_cors_least_privilege_constants():
    from src.api import server

    assert "*" not in server.CORS_ALLOW_METHODS
    assert set(server.CORS_ALLOW_METHODS) >= {"GET", "POST", "PATCH", "DELETE", "OPTIONS"}
    assert "*" not in server.CORS_ALLOW_HEADERS
    for h in ("Authorization", "Content-Type", "X-API-Key", "X-Admin-Token", "X-Org-Id"):
        assert h in server.CORS_ALLOW_HEADERS


def test_admin_token_validation_is_safe(monkeypatch):
    from fastapi.testclient import TestClient
    from src.api.server import app
    from src import config as _cfg

    from fastapi import HTTPException
    from src.identity import auth as auth_mod

    with TestClient(app) as client:
        # 缺失 / 错误令牌 → 403
        assert client.get("/v1/users").status_code == 403
        assert client.get("/v1/users", headers={"X-Admin-Token": "wrong"}).status_code == 403
        # 正确令牌放行
        ok = client.get("/v1/users", headers={"X-Admin-Token": "adm-test-token"})
        assert ok.status_code == 200

        # 未配置管理员令牌 → 一律关闭（fail-closed），不是放行
        monkeypatch.setattr(_cfg.settings, "admin_token", "")
        r_off = client.get("/v1/users", headers={"X-Admin-Token": ""})
        assert r_off.status_code == 403
        assert "未配置" in r_off.json()["detail"]

    # 恢复令牌后直接调守卫：非 ASCII / 长度不同都不应抛 TypeError（必须 403）
    monkeypatch.setattr(_cfg.settings, "admin_token", "adm-test-token")
    with pytest.raises(HTTPException) as ei:
        auth_mod.require_admin(x_admin_token="令牌非ascii")
    assert ei.value.status_code == 403
    with pytest.raises(HTTPException) as ei2:
        auth_mod.require_admin(x_admin_token="x")
    assert ei2.value.status_code == 403
