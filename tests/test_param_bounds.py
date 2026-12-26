# -*- coding: utf-8 -*-
"""参数边界与配置收口回归（2026-12-26 审查，第五十二轮）。

三处实测/源码核实的问题：
  1. `/v1/me/export` 单次上限写死在 `data_service.EXPORT_LIMITS`，运维想按部署规模
     调大/调小只能改代码；现改由 `MJ_EXPORT_LIMIT_*`（settings.export_limit_*）配置，
     并收敛上下界（entities/feedback 受 repo 层 5000 硬顶约束）。
  2. `orgs_service.org_usage` 的 `since_days` 原样下传：传负数会算出未来 cutoff →
     用量恒为 0；传超大值等于无界扫全表。与 cost_view（1~365）口径不一致。
  3. 前端审计日志标签表 `AUDIT_LABEL` 漏了 `artifact_delete`，删产物后审计页显示
     原始英文 action 而不是中文动作名。
"""
import pytest


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    db_file = tmp_path / "test_param_bounds.db"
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


def _user(name, role="employee"):
    from src.db import repo
    return repo.create_user(name, role)["user"]["id"]


def test_export_limits_configurable_via_env_and_clamped(monkeypatch):
    """导出上限可由 MJ_EXPORT_LIMIT_* 配置；非法值回落默认，越界夹到上下界。"""
    from src.config import Settings, settings
    from src.services import data_service

    # 默认值不漂移
    defaults = data_service.export_limits()
    assert defaults == {"tasks": 1000, "entities": 2000, "memories": 1000, "feedback": 500}

    # 环境变量 → Settings.load()
    monkeypatch.setenv("MJ_EXPORT_LIMIT_TASKS", "7")
    monkeypatch.setenv("MJ_EXPORT_LIMIT_ENTITIES", "abc")       # 非法值回落默认
    monkeypatch.setenv("MJ_EXPORT_LIMIT_MEMORIES", "200")
    monkeypatch.setenv("MJ_EXPORT_LIMIT_FEEDBACK", "50")
    loaded = Settings.load()
    assert (loaded.export_limit_tasks, loaded.export_limit_entities,
            loaded.export_limit_memories, loaded.export_limit_feedback) == (7, 2000, 200, 50)

    # 越界/非法配置在 export_limits() 里收敛：
    # 0 与负数夹到 1；超过 repo 硬顶（entities/feedback 5000）夹到 5000；None 回落默认
    monkeypatch.setattr(settings, "export_limit_tasks", 0)
    monkeypatch.setattr(settings, "export_limit_entities", 99999)
    monkeypatch.setattr(settings, "export_limit_memories", -5)
    monkeypatch.setattr(settings, "export_limit_feedback", None)
    eff = data_service.export_limits()
    assert eff == {"tasks": 1, "entities": 5000, "memories": 1, "feedback": 500}

    # 超过 tasks 上界也夹住（不能无界放大单次导出）
    monkeypatch.setattr(settings, "export_limit_tasks", 10 ** 9)
    assert data_service.export_limits()["tasks"] == 10000


def test_export_uses_configured_limit_and_marks_truncation(monkeypatch):
    """配置调小后导出按新上限截断并在 truncated / note / export_limits 里如实反映。"""
    from src.config import settings
    from src.db import repo
    from src.services import data_service

    uid = _user("导出上限甲")
    for i in range(3):
        repo.upsert_memory(uid, "user", "fact", f"记忆{i}")
        repo.upsert_entity(uid, f"实体{i}")

    monkeypatch.setattr(settings, "export_limit_memories", 2)
    monkeypatch.setattr(settings, "export_limit_entities", 1)
    exp = data_service.export_user_data(uid)

    assert exp["export_limits"]["memories"] == 2 and exp["export_limits"]["entities"] == 1
    assert exp["counts"]["memories"] == 2 and exp["counts"]["entities"] == 1
    assert exp["totals"]["memories"] == 3 and exp["totals"]["entities"] == 3
    assert exp["truncated"]["memories"] == {"exported": 2, "total": 3, "limit": 2}
    assert exp["truncated"]["entities"] == {"exported": 1, "total": 3, "limit": 1}
    assert set(exp["truncated"]) == {"memories", "entities"}
    assert "memories 已导出 2 / 共 3（上限 2）" in exp["note"]

    # 调大上限后不再截断
    monkeypatch.setattr(settings, "export_limit_memories", 1050)
    monkeypatch.setattr(settings, "export_limit_entities", 2500)
    full = data_service.export_user_data(uid)
    assert full["truncated"] == {}
    assert full["export_limits"]["memories"] == 1050
    assert full["export_limits"]["entities"] == 2500
    assert full["counts"]["memories"] == 3 and full["counts"]["entities"] == 3


def test_org_usage_since_days_clamped():
    """org_usage 的 since_days 收敛 1~365：负数不再把窗口推到未来导致用量恒 0。"""
    from src.db import repo
    from src.services import orgs_service

    uid = _user("组织用量甲")
    org_id = orgs_service.create_org(uid, "用量测试组织")["org"]["id"]
    repo.add_usage(uid, "token_input", 100, model="m-test")
    repo.add_usage(uid, "token_output", 50, model="m-test")

    neg = orgs_service.org_usage(uid, org_id, since_days=-7)
    assert neg["since_days"] == 1, "负数必须收敛到 1，而不是原样下传算出未来 cutoff"
    assert neg["totals"]["input_tokens"] == 100 and neg["totals"]["output_tokens"] == 50

    big = orgs_service.org_usage(uid, org_id, since_days=9999)
    assert big["since_days"] == 365
    assert big["totals"]["input_tokens"] == 100

    zero = orgs_service.org_usage(uid, org_id, since_days=0)
    assert zero["since_days"] == 1 and zero["totals"]["input_tokens"] == 100


def test_audit_label_covers_artifact_delete():
    """前端审计标签表覆盖后端实际写入的 artifact_delete 动作。"""
    from tests.frontend_utils import frontend_source
    src = frontend_source()
    assert "artifact_delete:'删除生成产物'" in src
