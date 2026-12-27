# -*- coding: utf-8 -*-
"""会话写接口输入边界回归（2026-12-27 审查，第五十三轮）。

审查发现（`sessions_service` / `repo.update_session` 源码核实）：
  1. `PATCH /v1/sessions/{id}` 的 `preferred_tier` 完全没校验 —— `POST /v1/sessions`
     会 400，但 PATCH 能把任意字符串写进 `sessions.preferred_tier`（列表/详情原样返回）。
  2. `title` 既没有长度上限也没有空串校验：`sessions.title` 是 `String(256)`，SQLite 不拦，
     Postgres 上超长标题会 DataError → 500；空白标题 / 空串也能把会话名改成空。
  3. `status` 没有枚举校验，任意字符串都能落库（合法值只有 active / archived）。
"""
import pytest


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    db_file = tmp_path / "test_session_bounds.db"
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


HDR = {"X-Admin-Token": "adm-test-token"}


def _user(client, name):
    r = client.post("/v1/users", headers=HDR, json={"name": name, "role": "employee"})
    assert r.status_code == 200, r.text
    d = r.json()
    return d["user"]["id"], {"X-API-Key": d["api_key"]}


def test_create_session_title_trim_default_and_length_bound():
    """创建会话：空白标题回落默认；超长标题 400 不落库；恰好上限可创建。"""
    from fastapi.testclient import TestClient
    from src.api.server import app
    from src.services.sessions_service import TITLE_MAX_LEN

    with TestClient(app) as client:
        _uid, key = _user(client, "边界甲")

        # 纯空白标题 → 回落默认，不落空标题
        r = client.post("/v1/sessions", headers=key, json={"title": "   "})
        assert r.status_code == 200, r.text
        assert r.json()["session"]["title"] == "新对话"

        # 首尾空白裁剪
        r = client.post("/v1/sessions", headers=key, json={"title": "  带空格的标题  "})
        assert r.status_code == 200, r.text
        assert r.json()["session"]["title"] == "带空格的标题"

        # 超过上限（DB 列 String(256)）→ 400，且不落库
        before = len(client.get("/v1/sessions?limit=500", headers=key).json()["sessions"])
        r = client.post("/v1/sessions", headers=key, json={"title": "长" * (TITLE_MAX_LEN + 1)})
        assert r.status_code == 400, r.text
        assert "标题" in r.json()["detail"]
        after = len(client.get("/v1/sessions?limit=500", headers=key).json()["sessions"])
        assert after == before

        # 恰好上限 ok
        r = client.post("/v1/sessions", headers=key, json={"title": "长" * TITLE_MAX_LEN})
        assert r.status_code == 200, r.text
        assert len(r.json()["session"]["title"]) == TITLE_MAX_LEN


def test_patch_session_validates_title_status_tier_and_ownership():
    """PATCH 会话：非法 tier / status / 空标题 / 超长标题 400 且不改库；合法更新生效；越权仍 403。"""
    from fastapi.testclient import TestClient
    from src.api.server import app
    from src.services.sessions_service import TITLE_MAX_LEN

    with TestClient(app) as client:
        _uid, key = _user(client, "边界乙")
        _uid2, key2 = _user(client, "边界丙")
        r = client.post("/v1/sessions", headers=key, json={"title": "原标题"})
        assert r.status_code == 200, r.text
        sid = r.json()["session"]["id"]

        # 非法 preferred_tier（POST 创建会被拒，PATCH 此前能写进去）
        r = client.patch(f"/v1/sessions/{sid}", headers=key,
                         json={"preferred_tier": "turbo"})
        assert r.status_code == 400, r.text
        assert "preferred_tier" in r.json()["detail"]

        # 非法 status
        r = client.patch(f"/v1/sessions/{sid}", headers=key, json={"status": "paused"})
        assert r.status_code == 400, r.text
        assert "status" in r.json()["detail"]

        # 空标题 / 纯空白 / 超长标题
        for bad in ("", "   ", "长" * (TITLE_MAX_LEN + 1)):
            r = client.patch(f"/v1/sessions/{sid}", headers=key, json={"title": bad})
            assert r.status_code == 400, (bad[:10], r.text)
        cur = client.get(f"/v1/sessions/{sid}", headers=key).json()["session"]
        assert cur["title"] == "原标题"
        assert cur["preferred_tier"] == "auto"
        assert cur["status"] == "active"

        # 合法更新：标题裁剪、tier 与 status 枚举生效
        r = client.patch(f"/v1/sessions/{sid}", headers=key,
                         json={"title": "  新标题  ", "preferred_tier": "rag",
                               "status": "archived"})
        assert r.status_code == 200, r.text
        s = r.json()["session"]
        assert (s["title"], s["preferred_tier"], s["status"]) == ("新标题", "rag", "archived")

        # 全 None（空 patch）不报错、返回当前会话
        r = client.patch(f"/v1/sessions/{sid}", headers=key, json={})
        assert r.status_code == 200, r.text
        assert r.json()["session"]["title"] == "新标题"

        # 越权/不存在口径不变（403 / 404 由 ServiceError 映射）
        r = client.patch(f"/v1/sessions/{sid}", headers=key2, json={"title": "别人的"})
        assert r.status_code == 403, r.text
        r = client.patch("/v1/sessions/s_missing", headers=key, json={"title": "x"})
        assert r.status_code == 404, r.text


def test_frontend_rename_surfaces_failure_detail():
    """前端重命名失败（400）时不再静默：提示后端 detail。"""
    from tests.frontend_utils import frontend_source

    src = frontend_source()
    assert "重命名失败" in src
    assert "/v1/sessions/'+s.id" in src
