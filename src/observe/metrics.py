# -*- coding: utf-8 -*-
"""Prometheus 监控指标（P5）：把「系统运行状态」变成 Prometheus 可抓取的数字。

## 指标设计原则

**label 不能高基数**——绝不把 user_id / query / 文档 ID 放进 label，
否则时间序列爆炸（Prometheus 最经典的坑）。只放「可枚举」维度（method/path/status/tool）。

## 降级

未安装 prometheus-client 时全部降级为 no-op，不影响主链路（监控是旁路）。
"""
from __future__ import annotations

try:
    from prometheus_client import Counter, Histogram
    ENABLED = True
except Exception:      # noqa: BLE001 未装则不采集，不影响业务
    ENABLED = False

    class _Noop:
        def labels(self, *a, **k):
            return self

        def inc(self, *a, **k):
            pass

        def observe(self, *a, **k):
            pass

    def Counter(*a, **k):       # type: ignore[misc]
        return _Noop()

    def Histogram(*a, **k):     # type: ignore[misc]
        return _Noop()


# ---- 指标定义（label 全部可枚举，低基数）----
HTTP_REQUESTS = Counter("mj_http_requests_total", "HTTP 请求数",
                        ["method", "path", "status"])
HTTP_DURATION = Histogram("mj_http_request_duration_seconds", "HTTP 请求延迟(秒)",
                          ["path"],
                          buckets=(0.01, 0.05, 0.1, 0.3, 1, 3, 10, 30, 60))
TOOL_CALLS = Counter("mj_tool_calls_total", "工具调用数", ["tool", "decision"])
AUTHZ_DENIED = Counter("mj_authz_denied_total", "权限拒绝数", ["level"])
MEMORY_INJECT = Counter("mj_memory_inject_total", "记忆注入次数", ["mode"])
LLM_CALLS = Counter("mj_llm_calls_total", "LLM 调用数", ["model", "status"])


def record_tool_call(tool: str, allowed: bool) -> None:
    """工具调用埋点（allow/deny）。鉴权拒绝同时计入权限拒绝。"""
    try:
        TOOL_CALLS.labels(tool or "unknown", "allow" if allowed else "deny").inc()
        if not allowed:
            AUTHZ_DENIED.labels("tool").inc()
    except Exception:      # noqa: BLE001 埋点失败不影响主链路
        pass


def record_authz_denied(level: str) -> None:
    """权限拒绝埋点（level: tool / resource / param）。"""
    try:
        AUTHZ_DENIED.labels(level or "unknown").inc()
    except Exception:      # noqa: BLE001
        pass


def record_memory_inject(mode: str) -> None:
    """记忆注入埋点（mode: semantic / full）。"""
    try:
        MEMORY_INJECT.labels(mode or "unknown").inc()
    except Exception:      # noqa: BLE001
        pass
