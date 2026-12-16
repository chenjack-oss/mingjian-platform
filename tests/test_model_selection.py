# -*- coding: utf-8 -*-
"""请求级模型选择（10 模型目录 + 上下文 + 接口 + 异步任务透传）独立单测。

覆盖链路：
  /v1/models → 前端选 id → API 校验 → ContextVar → build_model 选供应商端点 →
  缓存键 / 记账模型标签 → 异步任务 tasks.model 列 + 幂等键含模型。
"""
import pytest


# ---------------------------------------------------------------------------
# 目录本身
# ---------------------------------------------------------------------------
def test_catalog_has_ten_unique_models_including_flash():
    from src.llm import model_catalog as mc
    ids = [m.id for m in mc.MODELS]
    assert len(ids) == 10, "产品要求扩到 10 个模型"
    assert len(set(ids)) == len(ids), "模型 id 不能重复"
    assert "deepseek-v4.1-flash-1214" in ids
    assert mc.DEFAULT_ID in ids
    for m in mc.MODELS:
        assert m.label and m.provider in ("deepseek", "bailian") and m.model
        assert m.description


def test_valid_id_accepts_empty_auto_and_known():
    from src.llm import model_catalog as mc
    for ok in (None, "", "auto", "qwen-plus", "deepseek-v4-pro"):
        assert mc.valid_id(ok) is True, ok
    assert mc.valid_id("no-such-model") is False
    assert mc.valid_id("  ") is False


def test_list_models_never_leaks_secret(monkeypatch):
    from src.config import settings
    from src.llm import model_catalog as mc
    monkeypatch.setattr(settings, "bailian_api_key", "sk-secret-bailian")
    monkeypatch.setattr(settings, "llm_api_key", "sk-secret-deepseek")
    rows = mc.list_models()
    assert len(rows) == 10
    blob = str(rows)
    assert "sk-secret-bailian" not in blob and "sk-secret-deepseek" not in blob
    assert "api_key" not in blob
    assert all(r["ready"] for r in rows)


def test_list_models_ready_false_when_key_missing(monkeypatch):
    from src.config import settings
    from src.llm import model_catalog as mc
    monkeypatch.setattr(settings, "bailian_api_key", "")
    monkeypatch.setattr(settings, "llm_api_key", "sk-ds")
    by_id = {r["id"]: r for r in mc.list_models()}
    assert by_id["deepseek-v4-pro"]["ready"] is True
    assert by_id["qwen-plus"]["ready"] is False


def test_resolve_picks_vendor_endpoint_and_key(monkeypatch):
    from src.config import settings
    from src.llm import model_catalog as mc
    monkeypatch.setattr(settings, "bailian_api_key", "bk")
    monkeypatch.setattr(settings, "bailian_base_url", "https://bl.example/v1")
    monkeypatch.setattr(settings, "llm_api_key", "dk")
    monkeypatch.setattr(settings, "llm_base_url", "https://ds.example")
    monkeypatch.setattr(settings, "llm_model", "deepseek-v4-pro")
    monkeypatch.setattr(settings, "llm_model_fast", "deepseek-flash")

    r = mc.resolve("qwen-plus", "auto")
    assert (r["provider"], r["model"], r["base_url"], r["api_key"]) == \
           ("bailian", "qwen-plus", "https://bl.example/v1", "bk")

    r = mc.resolve("deepseek-v4.1-flash-1214", "direct")
    assert r["provider"] == "bailian" and r["base_url"] == "https://bl.example/v1"
    assert r["model"] == "deepseek-v4.1-flash-1214"

    r = mc.resolve("deepseek-v4-pro", "direct")
    assert (r["provider"], r["base_url"], r["api_key"]) == \
           ("deepseek", "https://ds.example", "dk")

    # 未选模型：保留既有行为，direct 档走快模型
    assert mc.resolve("", "direct")["model"] == "deepseek-flash"
    assert mc.resolve("auto", "auto")["model"] == "deepseek-v4-pro"
    assert mc.label_for("qwen-plus") == "qwen-plus"
    assert mc.label_for("", "direct") == "deepseek-flash"
    with pytest.raises(ValueError):
        mc.resolve("nope")


def test_bailian_config_fallback_chain(monkeypatch):
    from src.config import Settings
    for k in ("MJ_BAILIAN_API_KEY", "MJ_BAILIAN_BASE_URL",
              "MJ_LLM_FALLBACK_API_KEY", "DASHSCOPE_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("MJ_LLM_MODEL", "deepseek-v4-pro")
    monkeypatch.setenv("MJ_LLM_API_KEY", "dk")
    monkeypatch.setenv("MJ_LLM_BASE_URL", "https://ds.example")

    assert Settings.load().bailian_api_key == ""

    monkeypatch.setenv("DASHSCOPE_API_KEY", "ds-key")
    assert Settings.load().bailian_api_key == "ds-key"

    monkeypatch.setenv("MJ_LLM_FALLBACK_API_KEY", "fb-key")
    assert Settings.load().bailian_api_key == "fb-key", "MJ_LLM_FALLBACK 优先于 DASHSCOPE"

    monkeypatch.setenv("MJ_BAILIAN_API_KEY", "bl-key")
    s = Settings.load()
    assert s.bailian_api_key == "bl-key"
    assert s.bailian_base_url.startswith("https://dashscope.aliyuncs.com")

    monkeypatch.setenv("MJ_BAILIAN_BASE_URL", "https://bl.example/v1")
    assert Settings.load().bailian_base_url == "https://bl.example/v1"


# ---------------------------------------------------------------------------
# 上下文 + 模型构造
# ---------------------------------------------------------------------------
def test_context_model_bind_and_reset():
    from src import context
    assert context.get_model() == ""
    with context.bind(model="qwen-plus"):
        assert context.get_model() == "qwen-plus"
    assert context.get_model() == "", "reset 后不能把上一个请求的模型带给下一个请求"
    with context.bind(model="auto"):
        assert context.get_model() == "", "auto 等于不指定，不应写进 ContextVar"


def test_build_model_uses_catalog_vendor_and_caches_per_model(monkeypatch):
    from src.agent import core
    from src.config import settings
    monkeypatch.setattr(settings, "bailian_api_key", "bk")
    monkeypatch.setattr(settings, "bailian_base_url", "https://bl.example/v1")
    monkeypatch.setattr(settings, "llm_api_key", "dk")
    monkeypatch.setattr(settings, "llm_base_url", "https://ds.example")
    monkeypatch.setattr(settings, "llm_circuit_enabled", False)
    core._models.clear()
    try:
        m1 = core.build_model("auto", model_id="qwen-plus")
        m2 = core.build_model("auto", model_id="qwen-plus")
        m3 = core.build_model("auto", model_id="deepseek-v4.1-flash-1214")
        assert m1 is m2, "同 tier/effort/model 应命中缓存"
        assert m1 is not m3, "缓存键必须含 model_id，否则换模型换了空气"
        assert m1.model_name == "qwen-plus"
        assert m1.openai_api_base.rstrip("/") == "https://bl.example/v1"
        key = m1.openai_api_key
        key = key.get_secret_value() if hasattr(key, "get_secret_value") else key
        assert key == "bk"
        assert m3.model_name == "deepseek-v4.1-flash-1214"
    finally:
        core._models.clear()


def test_build_model_treats_auto_as_default(monkeypatch):
    from src.agent import core
    from src.config import settings
    monkeypatch.setattr(settings, "llm_api_key", "dk")
    monkeypatch.setattr(settings, "llm_base_url", "https://ds.example")
    monkeypatch.setattr(settings, "llm_model", "deepseek-v4-pro")
    monkeypatch.setattr(settings, "llm_model_fast", "deepseek-flash")
    monkeypatch.setattr(settings, "llm_circuit_enabled", False)
    core._models.clear()
    try:
        assert core._norm_model_id(" auto ") == ""
        assert core._norm_model_id(None) == ""
        m_auto = core.build_model("auto", model_id="auto")
        m_empty = core.build_model("auto", model_id="")
        assert m_auto is m_empty, "auto 与空串必须命中同一个缓存条目"
        assert m_auto.model_name == "deepseek-v4-pro"
        m_fast = core.build_model("direct", model_id="auto")
        assert m_fast.model_name == "deepseek-flash"
    finally:
        core._models.clear()


def test_build_model_reads_model_from_contextvar(monkeypatch):
    from src import context
    from src.agent import core
    from src.config import settings
    monkeypatch.setattr(settings, "bailian_api_key", "bk")
    monkeypatch.setattr(settings, "bailian_base_url", "https://bl.example/v1")
    monkeypatch.setattr(settings, "llm_circuit_enabled", False)
    core._models.clear()
    try:
        with context.bind(model="glm-5.4"):
            m = core.build_model("auto")
        assert m.model_name == "glm-5.4"
    finally:
        core._models.clear()


def test_effort_only_sent_to_deepseek_endpoint(monkeypatch):
    """effort 是 DeepSeek 私有参数：百炼模型即使选了也不能塞进请求体。"""
    from src.agent import core
    from src.config import settings
    monkeypatch.setattr(settings, "bailian_api_key", "bk")
    monkeypatch.setattr(settings, "bailian_base_url", "https://dashscope.example/v1")
    monkeypatch.setattr(settings, "llm_api_key", "dk")
    monkeypatch.setattr(settings, "llm_base_url", "https://api.deepseek.example")
    monkeypatch.setattr(settings, "llm_circuit_enabled", False)
    core._models.clear()
    try:
        m_bailian = core.build_model("auto", "high", model_id="qwen-plus")
        assert "effort" not in (m_bailian.extra_body or {})
        m_ds = core.build_model("auto", "max", model_id="deepseek-v4-pro")
        assert (m_ds.extra_body or {}).get("effort") == "max"
    finally:
        core._models.clear()


# ---------------------------------------------------------------------------
# 幂等键 / tasks.model 列
# ---------------------------------------------------------------------------
def test_dedupe_key_includes_model():
    from src.tasks.dispatch import dedupe_key_for
    a = dedupe_key_for("u1", "s1", "research", "同一个问题", "qwen-plus")
    b = dedupe_key_for("u1", "s1", "research", "同一个问题", "glm-5.4")
    c = dedupe_key_for("u1", "s1", "research", "同一个问题", "")
    d = dedupe_key_for("u1", "s1", "research", "同一个问题", "qwen-plus")
    assert a != b, "同题换模型不能被幂等吞掉"
    assert a != c
    assert a == d


@pytest.fixture()
def _db(tmp_path, monkeypatch):
    db_file = tmp_path / "test_model_sel.db"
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


def test_tasks_table_persists_model(_db):
    from src.db import repo
    u = repo.create_user("alice")["user"]
    sid = repo.create_session(u["id"], "t")["id"]
    row = repo.create_task(u["id"], sid, "auto", "你好", "dk1", model="qwen-plus")
    assert row["model"] == "qwen-plus"
    got = repo.get_task(row["id"])
    assert got["model"] == "qwen-plus"
    # 不选模型时存 NULL，读回来按空串处理（dispatch 用 row.get("model") or ""）
    row2 = repo.create_task(u["id"], sid, "auto", "你好2", "dk2")
    assert (row2.get("model") or "") == ""


# ---------------------------------------------------------------------------
# API 层
# ---------------------------------------------------------------------------
@pytest.fixture()
def _api(_db, monkeypatch):
    from src import config as _cfg
    from src.db import repo
    monkeypatch.setattr(_cfg.settings, "admin_token", "adm-token")
    monkeypatch.setattr(_cfg.settings, "allow_anonymous", False)
    a = repo.create_user("alice")
    sid = repo.create_session(a["user"]["id"], "t")["id"]
    return a, sid


def test_api_models_endpoint_requires_auth_and_lists_ten(_api):
    from fastapi.testclient import TestClient
    from src.api.server import app
    a, _ = _api
    with TestClient(app) as client:
        assert client.get("/v1/models").status_code == 401
        r = client.get("/v1/models", headers={"X-API-Key": a["api_key"]})
        assert r.status_code == 200
        d = r.json()
        assert len(d["models"]) == 10
        assert d["default"] == "deepseek-v4-pro"
        assert any(m["id"] == "deepseek-v4.1-flash-1214" for m in d["models"])
        assert any(m["default"] for m in d["models"])


def test_api_meta_exposes_model_options(_api):
    from fastapi.testclient import TestClient
    from src.api.server import app
    a, _ = _api
    with TestClient(app) as client:
        r = client.get("/v1/meta", headers={"X-API-Key": a["api_key"]})
        assert r.status_code == 200
        m = r.json()["model"]
        assert m["default"] == "deepseek-v4-pro"
        assert len(m["options"]) == 10


def test_api_rejects_unknown_model_with_400(_api):
    from fastapi.testclient import TestClient
    from src.api.server import app
    a, sid = _api
    h = {"X-API-Key": a["api_key"]}
    with TestClient(app) as client:
        r = client.post(f"/v1/sessions/{sid}/messages", headers=h,
                        json={"content": "hi", "model": "no-such-model"})
        assert r.status_code == 400
        r = client.post(f"/v1/sessions/{sid}/messages/stream", headers=h,
                        json={"content": "hi", "model": "no-such-model"})
        assert r.status_code == 400
        r = client.post("/v1/tasks", headers=h,
                        json={"session_id": sid, "content": "hi", "model": "no-such-model"})
        assert r.status_code == 400


def test_api_passes_model_through_to_service(_api, monkeypatch):
    from fastapi.testclient import TestClient
    from src.api.server import app
    from src.session import service as svc
    a, sid = _api
    seen = {}

    async def fake_send(user, session_id, query, requested_tier=None,
                        effort="", model=""):
        seen.update(tier=requested_tier, effort=effort, model=model, query=query)
        return {"content": "ok", "tier": "direct", "message_id": 1,
                "meta": {"ok": True}, "thread_id": "t"}

    monkeypatch.setattr(svc, "send_message", fake_send)
    with TestClient(app) as client:
        r = client.post(f"/v1/sessions/{sid}/messages",
                        headers={"X-API-Key": a["api_key"]},
                        json={"content": "你好", "model": "qwen-plus",
                              "effort": "low", "tier": "direct"})
        assert r.status_code == 200
        assert seen == {"tier": "direct", "effort": "low",
                        "model": "qwen-plus", "query": "你好"}


def test_api_passes_model_through_to_async_dispatch(_api, monkeypatch):
    from fastapi.testclient import TestClient
    from src.api import server
    from src.api.server import app
    a, sid = _api
    seen = {}

    async def fake_dispatch(user, session_id, content, tier, model="", **kwargs):
        seen.update(tier=tier, model=model, content=content, **kwargs)
        from fastapi.responses import JSONResponse
        return JSONResponse(status_code=202, content={"async": True, "task": {"id": "t1"}})

    monkeypatch.setattr(server, "_dispatch_async", fake_dispatch)
    with TestClient(app) as client:
        r = client.post(f"/v1/sessions/{sid}/messages",
                        headers={"X-API-Key": a["api_key"]},
                        json={"content": "调研", "tier": "research",
                              "model": "kimi-k3.1-pro", "async": True})
        assert r.status_code == 202
        assert seen["model"] == "kimi-k3.1-pro"
        assert seen["tier"] == "research"
