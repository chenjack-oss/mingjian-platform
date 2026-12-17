# -*- coding: utf-8 -*-
"""Prompt 资产化 + 版本 + 灰度 + 回滚（D1-2）单测。

覆盖：
  1. 种子幂等 + 内置默认兜底（无生产版本 / 未知 key / DB 不可用）
  2. 版本生命周期：草稿 → 生产 → 灰度 → 停灰度 → 回滚到上一历史版本
  3. 灰度确定性分桶（按 user_id，同一用户稳定命中/不命中；空 bucket 不灰度）
  4. core 接线：compose_input 按当前生效版本拼装；prompt_signature 进缓存键
  5. 管理 API：ACL（仅管理员令牌）、CRUD、参数校验、审计留痕
  6. meta.prompt_versions 留痕（executor.attach_run_summary）
  7. 前端管理后台 Prompt 面板契约
"""
from tests.frontend_utils import frontend_source
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    db_file = tmp_path / "test_prompts.db"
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
    from src.prompts import store as prompt_store
    prompt_store.clear_cache()
    from src.db import engine as dbeng
    dbeng._engine = None
    dbeng._initialized = False
    dbeng.init_db()
    yield
    prompt_store.clear_cache()
    dbeng._engine = None
    dbeng._initialized = False


HDR = {"X-Admin-Token": "adm-test-token"}


def _find_buckets(key, pct, want_hit, n=400):
    from src.prompts import store
    out = []
    for i in range(n):
        b = f"u_bucket_{i}"
        if store.bucket_hit(key, b, pct) == want_hit:
            out.append(b)
            if len(out) >= 5:
                break
    return out


def test_seed_and_builtin_fallback():
    from src.db import engine as db
    from src.prompts import store
    from src.prompts.builtin import BUILTIN_PROMPTS, PROMPT_KEYS
    from src.db.engine import prompt_versions

    assets = store.list_assets()
    assert len(assets) == len(PROMPT_KEYS) == 7
    assert {a["key"] for a in assets} == set(PROMPT_KEYS)
    for a in assets:
        assert a["production"] and a["production"]["version"] == 1
        assert a["canary"] is None
        assert a["production"]["chars"] == len(BUILTIN_PROMPTS[a["key"]]["content"])
        assert a["name"] and a["description"]

    # 幂等：再种子一次不插入任何行
    assert store.seed_builtin_prompts() == 0

    # 默认解析 = 内置默认 v1 production
    r = store.resolve_prompt("system.base")
    assert r["version"] == 1 and r["channel"] == "production" and not r["fallback"]
    assert r["content"] == BUILTIN_PROMPTS["system.base"]["content"]

    # 未知 key → 内置兜底（空内容）
    unk = store.resolve_prompt("no.such.key")
    assert unk["fallback"] is True and unk["version"] == 0

    # 某 key 没有任何版本 → 内置默认兜底（fail-open）
    db.execute(prompt_versions.delete().where(prompt_versions.c.key == "tier.tool"))
    store.clear_cache()
    fb = store.resolve_prompt("tier.tool")
    assert fb["fallback"] is True and fb["channel"] == "builtin"
    assert fb["content"] == BUILTIN_PROMPTS["tier.tool"]["content"]
    # 再种子恢复 v1
    assert store.seed_builtin_prompts() == 1


def test_version_lifecycle_promote_and_rollback():
    from src.prompts import store

    # 新建草稿：不影响线上
    v2 = store.create_version("tier.auto", "【v2】这是新的 auto 引导语", note="改写更简洁")
    assert v2["version"] == 2 and v2["state"] == "draft"
    assert store.resolve_prompt("tier.auto")["version"] == 1

    # 发布 v2 → 生产；v1 归档
    out = store.promote_version("tier.auto", 2)
    assert out["changed"] is True and out["from_version"] == 1
    r = store.resolve_prompt("tier.auto")
    assert r["version"] == 2 and r["channel"] == "production"
    assert r["content"] == "【v2】这是新的 auto 引导语"
    # 重复 promote 当前生产版本 → 幂等 no-op
    assert store.promote_version("tier.auto", 2)["changed"] is False

    # v3 发布 → 回滚应恢复到 v2
    store.create_version("tier.auto", "【v3】第三版", note="v3")
    store.promote_version("tier.auto", 3)
    rb = store.rollback("tier.auto")
    assert rb["action"] == "rollback" and rb["from_version"] == 3 and rb["version"] == 2
    assert store.resolve_prompt("tier.auto")["version"] == 2
    # 再回滚一次 → v1
    rb2 = store.rollback("tier.auto")
    assert rb2["action"] == "rollback" and rb2["version"] == 1
    assert store.resolve_prompt("tier.auto")["version"] == 1
    # 没有更早历史版本 → 报错
    with pytest.raises(ValueError):
        store.rollback("tier.auto")

    # 校验
    with pytest.raises(ValueError):
        store.create_version("tier.auto", "   ", note="空内容")
    with pytest.raises(ValueError):
        store.create_version("tier.auto", "x" * 20001)
    with pytest.raises(KeyError):
        store.create_version("no.such.key", "内容")
    with pytest.raises(KeyError):
        store.promote_version("tier.auto", 99)


def test_canary_bucketing_signature_and_stop():
    from src.prompts import store
    from src.agent.core import compose_input

    key = "tier.auto"
    store.create_version(key, "【灰度V2】只给命中分桶的用户", note="canary v2")
    out = store.set_canary(key, 2, 30)
    assert out["changed"] is True and out["rollout_pct"] == 30

    hits = _find_buckets(key, 30, True)
    misses = _find_buckets(key, 30, False)
    assert hits and misses

    hit = store.resolve_prompt(key, hits[0])
    miss = store.resolve_prompt(key, misses[0])
    assert hit["version"] == 2 and hit["channel"] == "canary"
    assert "灰度V2" in hit["content"]
    assert miss["version"] == 1 and miss["channel"] == "production"
    # 空 bucket（脚本 / 匿名 / 预热）不参与灰度
    assert store.resolve_prompt(key, "")["channel"] == "production"

    # 分桶是确定性的：同一 bucket 多次解析结果一致
    assert store.resolve_prompt(key, hits[0])["version"] == 2
    assert store.resolve_prompt(key, hits[0])["version"] == 2

    # compose_input 按 bucket 取对应版本引导语
    assert "灰度V2" in compose_input("你好", "auto", bucket=hits[0])
    assert "灰度V2" not in compose_input("你好", "auto", bucket=misses[0])
    # 未知档位（direct）无引导语，行为与资产化前一致
    assert compose_input("你好", "direct", bucket=hits[0]) == "你好"

    # 签名：命中灰度带 c 后缀，未命中不带；换版本签名变化
    sig_hit = store.prompt_signature("auto", hits[0])
    sig_miss = store.prompt_signature("auto", misses[0])
    assert sig_hit == "b1-t2c-p1", sig_hit
    assert sig_miss == "b1-t1-p1", sig_miss
    info = store.prompt_info("auto", hits[0])
    assert info["system.base"] == {"version": 1, "channel": "production"}
    assert info["tier.auto"] == {"version": 2, "channel": "canary"}

    # 非法灰度参数
    with pytest.raises(ValueError):
        store.set_canary(key, 1, 10)      # 生产版本不能设灰度
    with pytest.raises(ValueError):
        store.set_canary(key, 2, 0)
    with pytest.raises(ValueError):
        store.set_canary(key, 2, 100)
    with pytest.raises(KeyError):
        store.set_canary(key, 99, 10)

    # 回滚（有灰度时）= 先停灰度，生产版本不变；停完所有 bucket 回到 v1
    rb = store.rollback(key)
    assert rb["action"] == "stop_canary" and rb["removed_canary_version"] == 2
    assert rb["version"] == 1
    assert store.resolve_prompt(key, hits[0])["version"] == 1
    assert store.prompt_signature("auto", hits[0]) == "b1-t1-p1"

    # 灰度版本可直接 promote 转正（同时归档旧生产）
    store.set_canary(key, 2, 20)
    out = store.promote_version(key, 2)
    assert out["changed"] is True and out["version"] == 2
    # 再次 rollback（无灰度）→ 回到 v1
    rb2 = store.rollback(key)
    assert rb2["action"] == "rollback" and rb2["version"] == 1


def test_prompts_api_acl_crud_and_audit():
    from fastapi.testclient import TestClient
    from src.api.server import app
    from src.db import repo
    from src.prompts import store

    repo.create_user("prompt_admin", "admin")

    with TestClient(app) as client:
        # 未带 / 错误管理员令牌 → 403
        assert client.get("/v1/prompts").status_code == 403
        assert client.get("/v1/prompts", headers={"X-Admin-Token": "bad"}).status_code == 403
        assert client.post("/v1/prompts/tier.auto/versions",
                           json={"content": "x"}).status_code == 403

        # 列表与详情
        r = client.get("/v1/prompts", headers=HDR)
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["count"] == 7
        keys = {p["key"] for p in d["prompts"]}
        assert "system.base" in keys and "tier.auto" in keys
        r2 = client.get("/v1/prompts/tier.auto", headers=HDR)
        assert r2.status_code == 200
        p = r2.json()["prompt"]
        assert p["key"] == "tier.auto" and p["versions"][0]["state"] == "production"
        assert p["versions"][0]["content"]
        assert client.get("/v1/prompts/no.such", headers=HDR).status_code == 404

        # 新建草稿
        r3 = client.post("/v1/prompts/tier.auto/versions", headers=HDR,
                         json={"content": "【API v2】新引导语", "note": "通过 API 创建"})
        assert r3.status_code == 200, r3.text
        assert r3.json()["version"]["version"] == 2
        assert store.resolve_prompt("tier.auto")["version"] == 1   # 草稿不生效

        # 发布
        r4 = client.post("/v1/prompts/tier.auto/versions/2/promote", headers=HDR)
        assert r4.status_code == 200, r4.text
        assert r4.json()["changed"] is True
        assert store.resolve_prompt("tier.auto")["version"] == 2

        # 灰度 + 取消灰度（回滚）
        client.post("/v1/prompts/tier.auto/versions", headers=HDR,
                    json={"content": "【API v3】灰度", "note": "v3"})
        r5 = client.post("/v1/prompts/tier.auto/versions/3/canary", headers=HDR,
                         json={"rollout_pct": 5})
        assert r5.status_code == 200, r5.text
        lst = client.get("/v1/prompts", headers=HDR).json()["prompts"]
        auto = next(x for x in lst if x["key"] == "tier.auto")
        assert auto["canary"]["version"] == 3 and auto["canary"]["rollout_pct"] == 5
        r6 = client.post("/v1/prompts/tier.auto/rollback", headers=HDR)
        assert r6.status_code == 200 and r6.json()["action"] == "stop_canary"
        # 再回滚（无灰度）→ 回到 v1
        r7 = client.post("/v1/prompts/tier.auto/rollback", headers=HDR)
        assert r7.status_code == 200 and r7.json()["version"] == 1

        # 参数校验：pct 越界 422；版本不存在 404；未知 key 404
        assert client.post("/v1/prompts/tier.auto/versions/3/canary", headers=HDR,
                           json={"rollout_pct": 0}).status_code == 422
        assert client.post("/v1/prompts/tier.auto/versions/3/canary", headers=HDR,
                           json={"rollout_pct": 100}).status_code == 422
        assert client.post("/v1/prompts/tier.auto/versions/99/promote",
                           headers=HDR).status_code == 404
        assert client.post("/v1/prompts/no.such/versions", headers=HDR,
                           json={"content": "x"}).status_code == 404
        assert client.post("/v1/prompts/tier.auto/versions", headers=HDR,
                           json={"content": ""}).status_code == 422

    acts = [a["action"] for a in repo.list_audit(limit=100)]
    for want in ("prompt_create", "prompt_promote", "prompt_canary", "prompt_rollback"):
        assert want in acts, acts
    row = next(a for a in repo.list_audit(limit=100) if a["action"] == "prompt_create")
    assert row["target"] == "tier.auto" and "by=admin" in (row["detail"] or "")


def test_meta_prompt_versions_and_cache_key():
    from src.routing import executor
    from src.cache.redis_client import cache_key

    meta = {}
    executor.attach_run_summary(
        meta, 1.2, [], "答",
        {"prompt_versions": {"system.base": {"version": 1, "channel": "production"}}})
    assert meta["prompt_versions"]["system.base"]["version"] == 1
    meta2 = {}
    executor.attach_run_summary(meta2, 1.2, [], "答", {})
    assert "prompt_versions" not in meta2

    # 缓存键：prompt 版本签名不同 → 键不同；不传签名保持旧格式（向后兼容）
    k_old = cache_key("auto", "m", "问题", "", user_id="u1")
    k_same = cache_key("auto", "m", "问题", "", user_id="u1", prompt_sig="b1-t1-p1")
    k_v2 = cache_key("auto", "m", "问题", "", user_id="u1", prompt_sig="b1-t2c-p1")
    assert k_old != k_same and k_same != k_v2
    assert k_old == cache_key("auto", "m", "问题", "", user_id="u1")


def test_prompt_ui_contract():
    html = frontend_source()
    for token in ('id="admPrompts"', 'id="admPromptDetail"', 'id="admPromptVersions"',
                  'id="admPromptNew"', 'id="admPromptCreate"', 'id="admPromptRollback"',
                  "async function admLoadPrompts()", "async function admOpenPrompt(",
                  "async function admCreatePromptVersion()", "async function admPromptRollback()",
                  "/v1/prompts", "meta.prompt_versions",
                  "prompt_create:'新建 Prompt 版本'", "prompt_canary:'设置 Prompt 灰度'"):
        assert token in html, token

def test_system_prompt_requires_clarify_when_identifier_missing():
    """evalops clarify 复核（2026-12-17）：缺关键标识（订单号/SKU/客户ID/仓库/券码）时必须先追问，
    同时明确与「禁止把球踢回用户」的边界（上下文已明确给出标识就直接用）。"""
    from src.prompts.builtin import SYSTEM_BASE

    for token in ("指代不明先问清", "缺订单号 / SKU / 客户 ID / 仓库 / 券码",
                  "请用户补充后再查", "不许猜、不许拿相近对象硬凑",
                  "如果对话上下文里已经明确给出了该标识", "不要重复追问"):
        assert token in SYSTEM_BASE, token
    # 旧规则仍在（不是把「禁止把球踢回用户」删掉）
    assert "禁止把球踢回用户（硬性）" in SYSTEM_BASE
