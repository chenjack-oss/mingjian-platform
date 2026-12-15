# -*- coding: utf-8 -*-
"""Judge 独立配置单测：默认回落业务模型 / 显式覆盖 / e2e build_judge 使用 judge 配置。"""
from src.config import Settings


def _clear(monkeypatch, *keys):
    for k in keys:
        monkeypatch.delenv(k, raising=False)


def test_judge_defaults_fall_back_to_llm(monkeypatch):
    _clear(monkeypatch, "MJ_JUDGE_MODEL", "MJ_JUDGE_API_KEY", "MJ_JUDGE_BASE_URL")
    monkeypatch.setenv("MJ_LLM_MODEL", "llm-m")
    monkeypatch.setenv("MJ_LLM_API_KEY", "llm-k")
    monkeypatch.setenv("MJ_LLM_BASE_URL", "https://llm.example")
    s = Settings.load()
    assert s.judge_model == "llm-m"
    assert s.judge_api_key == "llm-k"
    assert s.judge_base_url == "https://llm.example"


def test_judge_can_be_configured_independently(monkeypatch):
    monkeypatch.setenv("MJ_LLM_MODEL", "gen-model")
    monkeypatch.setenv("MJ_LLM_API_KEY", "gen-key")
    monkeypatch.setenv("MJ_LLM_BASE_URL", "https://gen.example")
    monkeypatch.setenv("MJ_JUDGE_MODEL", "judge-model")
    monkeypatch.setenv("MJ_JUDGE_API_KEY", "judge-key")
    monkeypatch.setenv("MJ_JUDGE_BASE_URL", "https://judge.example")
    monkeypatch.setenv("MJ_JUDGE_TIMEOUT", "99")
    s = Settings.load()
    assert (s.judge_model, s.judge_api_key, s.judge_base_url, s.judge_timeout) == \
           ("judge-model", "judge-key", "https://judge.example", 99.0)
    assert s.llm_model == "gen-model" and s.llm_base_url == "https://gen.example"


def test_e2e_build_judge_uses_judge_settings(monkeypatch):
    from scripts import e2e_eval
    from src import config as cfg
    monkeypatch.setattr(cfg.settings, "judge_model", "jmodel")
    monkeypatch.setattr(cfg.settings, "judge_base_url", "https://j.example")
    monkeypatch.setattr(cfg.settings, "judge_api_key", "jkey")
    monkeypatch.setattr(cfg.settings, "judge_timeout", 12.0)
    # 屏蔽可能的代理影响：只检查构造出的对象属性
    j = e2e_eval.build_judge()
    assert j.model_name == "jmodel"
