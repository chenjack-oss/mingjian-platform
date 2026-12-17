# -*- coding: utf-8 -*-
"""D7 告警规则 / Alertmanager / Runbook / SLO 契约测试 + LLM 调用指标打点测试。

设计意图：告警规则最容易「写完就腐」——指标改名、runbook 锚点被删、compose 忘了挂载，
平时一点报错都没有，直到真出事才发现告警根本是哑的。所以把「规则引用的指标必须真实
注册」「每条规则都有可达的 runbook 锚点」「接线文件齐全」都变成 CI 中的断言。
"""
import asyncio
import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


def _load_yaml(rel: str):
    return yaml.safe_load((ROOT / rel).read_text(encoding="utf-8"))


def test_alert_rules_contract():
    doc = _load_yaml("deploy/observability/alerts.yml")
    rules = [r for g in doc.get("groups", []) for r in g.get("rules", [])]
    names = {r["alert"] for r in rules}
    assert names == {
        "BudgetWarn80", "BudgetExceeded100", "QuotaDeniedSpike",
        "Http5xxRateHigh", "LlmCallErrorRateHigh", "ChatLatencyP95High",
        # D8-9 内容闸门新增安全类 2 条
        "ContentGateBlockedSpike", "ModerationErrorSpike",
    }, names
    cats = {r["labels"]["category"] for r in rules}
    assert cats == {"budget", "quota", "availability", "latency", "safety"}, cats

    # 已注册指标名集合（以 prometheus_client registry 为准：样本名 + 指标名）
    from src.observe import metrics as M
    registered = set()
    try:
        from prometheus_client import REGISTRY
        for metric in REGISTRY.collect():
            registered.add(metric.name)
            for s in (getattr(metric, "samples", []) or []):
                registered.add(s.name)
    except Exception:      # noqa: BLE001 未装 prometheus-client 时退回模块属性
        pass
    for attr in dir(M):
        nm = getattr(getattr(M, attr), "_name", None)
        if isinstance(nm, str):
            for suffix in ("", "_total", "_bucket", "_count"):
                registered.add(nm + suffix)

    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    for r in rules:
        assert r.get("for"), r["alert"]
        assert r["labels"].get("severity") in ("warning", "critical"), r["alert"]
        ann = r.get("annotations") or {}
        assert ann.get("summary") and ann.get("description"), r["alert"]
        rb = ann.get("runbook") or ""
        assert "README.md#runbook-" in rb, (r["alert"], rb)
        anchor = rb.split("#", 1)[1]
        assert f'id="{anchor}"' in readme, f"runbook 锚点缺失: {anchor}"
        assert r["alert"] in readme, f"README 未提及告警: {r['alert']}"
        used = set(re.findall(r"\bmj_[a-z0-9_]+", r["expr"]))
        assert used, f"{r['alert']} 没有引用任何 mj_* 指标"
        missing = {m for m in used if m not in registered}
        assert not missing, f"{r['alert']} 引用了未注册指标: {missing}"
    # 比率/分位类告警必须带最小流量条件（防 0/0 和单请求误报）
    by_name = {r["alert"]: r for r in rules}
    for nm in ("Http5xxRateHigh", "LlmCallErrorRateHigh", "ChatLatencyP95High"):
        expr = by_name[nm]["expr"]
        assert re.search(r"and\s+sum\(rate\(", expr), f"{nm} 缺少最小流量条件"

    # SLO 承诺写进 README
    for needle in ("99.5%", "≤ 30s", "错误预算", "promtool check rules", "amtool check-config"):
        assert needle in readme, needle

    # prometheus.yml 接线：rule_files + alertmanager
    prom = _load_yaml("deploy/observability/prometheus.yml")
    assert "/etc/prometheus/alerts.yml" in (prom.get("rule_files") or [])
    targets = [t for grp in prom.get("alerting", {}).get("alertmanagers", [])
               for sc in grp.get("static_configs", []) for t in sc.get("targets", [])]
    assert "alertmanager:9093" in targets, targets

    # Alertmanager 配置：默认 receiver / 抑制规则（100% 抑制同主体 80% 预警）
    am = _load_yaml("deploy/observability/alertmanager.yml")
    assert am["route"]["receiver"] == "default"
    assert any(r["name"] == "default" for r in am["receivers"])
    inhib = am.get("inhibit_rules") or []
    assert any("BudgetExceeded100" in str(x.get("source_matchers"))
               and "BudgetWarn80" in str(x.get("target_matchers")) for x in inhib)

    # compose overlay：挂载 rules + alertmanager 服务
    comp = (ROOT / "docker-compose.observability.yml").read_text(encoding="utf-8")
    for needle in ("alerts.yml:/etc/prometheus/alerts.yml", "alertmanager:",
                   "prom/alertmanager:v0.27.0", "alertmanager.yml:/etc/alertmanager/alertmanager.yml",
                   "alertdata:"):
        assert needle in comp, needle
    # D7 端口收紧：三个观测端口只能绑本机回环，不允许裸露 0.0.0.0 / 无前缀
    # Grafana 宿主机映射 3300 → 容器 3000（同机 Langfuse web 已占 127.0.0.1:3000）
    for host_port, container_port in (("9090", "9090"), ("9093", "9093"), ("3300", "3000")):
        assert f'"127.0.0.1:{host_port}:{container_port}"' in comp, f"{host_port} 未绑定 127.0.0.1"
        assert f'"{host_port}:{container_port}"' not in comp, f"{host_port} 仍裸露绑定"
    # 2026-12-17 线上启用踩到的两处静默失效回归：
    # ① Grafana 只认 GF_SECURITY_ADMIN_*，此前写 GRAFANA_ADMIN_PASSWORD 静默不生效
    assert "GF_SECURITY_ADMIN_PASSWORD" in comp and "GF_SECURITY_ADMIN_USER" in comp
    # ② external_labels.env 必须走 ${OBS_ENV} 展开（否则线上仍标 local）+ overlay 带 expand flag
    assert "--enable-feature=expand-external-labels" in comp
    assert "OBS_ENV" in comp
    prom_txt = (ROOT / "deploy" / "observability" / "prometheus.yml").read_text(encoding="utf-8")
    assert "env: ${OBS_ENV}" in prom_txt
    # ③ Alertmanager 不认 --web.enable-lifecycle（Prometheus 的 flag）：写了会 crash-loop 起不来
    comp_obj = yaml.safe_load(comp)
    am_cmd = comp_obj["services"]["alertmanager"].get("command") or []
    assert "--web.enable-lifecycle" not in am_cmd, "Alertmanager 不支持 --web.enable-lifecycle"
    assert "--web.enable-lifecycle" in (comp_obj["services"]["prometheus"].get("command") or [])

    # observability README 不能保留「没有告警」的过时说法，且列出规则文件
    obs_readme = (ROOT / "deploy" / "observability" / "README.md").read_text(encoding="utf-8")
    assert "没有告警" not in obs_readme
    assert "alerts.yml" in obs_readme and "BudgetWarn80" in obs_readme


def test_llm_call_metric_is_really_recorded(monkeypatch):
    """D7 修复的幽灵指标：mj_llm_calls_total 必须真打点（成功 ok / 失败 error）。"""
    import httpx
    from src.config import settings
    from src.llm import resilience as R
    from src.observe import metrics as M

    monkeypatch.setattr(settings, "redis_url", "")
    monkeypatch.setattr(settings, "llm_max_retries", 0)
    monkeypatch.setattr(R.CircuitBreaker, "_redis", lambda self: None)

    def _val(status: str, model: str):
        child = M.LLM_CALLS.labels(model, status)
        v = getattr(child, "_value", None)
        return v.get() if v is not None else None

    model = "metric-test-model"
    ok0, err0 = _val("ok", model), _val("error", model)
    br = R.CircuitBreaker("test-llm-metric", threshold=10, window_sec=60, cooldown_sec=1)

    async def _ok():
        client = R.ResilientAsyncClient(
            transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"ok": True})),
            breaker=br, model_name=model)
        resp = await client.send(client.build_request("POST", "http://llm.test/v1/chat"))
        assert resp.status_code == 200

    asyncio.run(_ok())
    if ok0 is not None:
        assert _val("ok", model) == ok0 + 1

    async def _err():
        client = R.ResilientAsyncClient(
            transport=httpx.MockTransport(lambda req: httpx.Response(503, text="down")),
            breaker=br, model_name=model)
        with pytest.raises(Exception):
            await client.send(client.build_request("POST", "http://llm.test/v1/chat"))

    asyncio.run(_err())
    if err0 is not None:
        assert _val("error", model) == err0 + 1
