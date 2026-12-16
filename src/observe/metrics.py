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
    from prometheus_client import Counter, Gauge, Histogram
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

        def set(self, *a, **k):
            pass

    def Counter(*a, **k):       # type: ignore[misc]
        return _Noop()

    def Histogram(*a, **k):     # type: ignore[misc]
        return _Noop()

    def Gauge(*a, **k):         # type: ignore[misc]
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
# 预检索已经给出证据、模型仍派发了 kb-analyst（慢路径）的冗余任务数。
# 用于验证「KB-first 预检索 + 强约束引导语」是否真的省掉了慢工具调用。
KB_PREFETCH_REDUNDANT = Counter(
    "mj_kb_prefetch_redundant_task_total",
    "预检索已提供证据但仍派发 kb-analyst 的轮次数", ["channel"])
# 配额拒绝数（P7 两层配额）：scope=user|org（哪一层拦截），dimension=messages|searches。
# 用途：告警「组织共享池被打满」「个人配额频繁触发」——之前只有 429 响应与日志，
# 面板上看不到趋势。label 只有 2×2 可枚举组合，低基数安全。
QUOTA_EXCEEDED = Counter(
    "mj_quota_exceeded_total",
    "每日配额拒绝次数（按拦截层与配额维度）", ["scope", "dimension"])
# 预算使用率（D5-6 成本中心）：subject=app|department，id=应用/部门 id，dimension=cny|tokens。
# 说明：label 含实体 id（预算对象数量=应用数+部门数，有界且通常很小）；每次请求入口
# 评估或运营面板查询时刷新。D7 的 80%/100% 告警规则直接基于它写。
BUDGET_USED_RATIO = Gauge(
    "mj_budget_used_ratio",
    "部门/应用月度预算使用率（已用/上限；按 subject×id×dimension）",
    ["subject", "id", "dimension"])
# 超预算动作触发次数（downgrade 降级 / block 拒绝；按 subject）
BUDGET_ACTION = Counter(
    "mj_budget_action_total",
    "超预算动作触发次数", ["subject", "action"])
# 内容安全 / PII 闸门动作次数（D8-9）：
#   direction=input|output（哪一侧）、action=mask|block|error（脱敏/拦截/外部审核降级）、
#   kind=mobile|idcard|bankcard|email|landline|blocklist|moderation（命中类型）。
# label 全部可枚举（3×3×7），低基数安全；不记录任何原文。
CONTENT_GATE = Counter(
    "mj_content_gate_total",
    "内容安全与 PII 双向闸门动作次数（输入/输出 × 动作 × 命中类型）",
    ["direction", "action", "kind"])


def record_tool_call(tool: str, allowed: bool) -> None:
    """工具调用埋点（allow/deny）。

    🔴 这里**只**记调用量，不记权限拒绝：拒绝的分层信息由调用方在确切的拒绝点
    用 `record_authz_denied(level)` 上报。早先在这里顺手记一次 `level="tool"`，
    结果是 resource/param 层拒绝的 level 永远是 "tool"、面板上只有一条曲线，
    而真正的分层信号（越权卡在哪一层）被抹平了。
    """
    try:
        TOOL_CALLS.labels(tool or "unknown", "allow" if allowed else "deny").inc()
    except Exception:      # noqa: BLE001 埋点失败不影响主链路
        pass


def record_quota_exceeded(scope: str, dimension: str) -> None:
    """配额拒绝埋点（scope: user / org；dimension: messages / searches）。"""
    try:
        QUOTA_EXCEEDED.labels(scope or "unknown", dimension or "unknown").inc()
    except Exception:      # noqa: BLE001 埋点失败不影响 429 主流程
        pass


def record_authz_denied(level: str) -> None:
    """权限拒绝埋点。

    level 取值必须是**拒绝发生的那一层**，这样面板才能回答
    「越权到底卡在工具层、资源层还是参数层」：
      - auth     ：未认证（没有用户身份，一切工具拒绝）
      - tool     ：角色无权调用该工具
      - resource ：有权调工具，但无权访问目标文档（doc_id）
      - param    ：参数越界（只能查自己的数据）
    """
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


def record_kb_prefetch_redundant(channel: str) -> None:
    """预检索已提供证据却仍派发 kb-analyst 的浪费埋点（channel: kb_prefetch / kb_inherited）。"""
    try:
        KB_PREFETCH_REDUNDANT.labels(channel or "kb_prefetch").inc()
    except Exception:      # noqa: BLE001
        pass


def record_content_gate(direction: str, action: str, kind: str, count: int = 1) -> None:
    """内容闸门埋点（D8-9）：direction=input/output；action=mask/block/error；kind=命中类型。"""
    try:
        CONTENT_GATE.labels(direction or "unknown", action or "unknown",
                            kind or "unknown").inc(max(1, int(count or 1)))
    except Exception:      # noqa: BLE001 埋点失败不影响主链路
        pass


def record_llm_call(model: str, ok: bool) -> None:
    """LLM 调用结果埋点（status: ok / error）。

    D7 发现：`mj_llm_calls_total` 指标定义了很久但**从未打点**（模型面板/告警
    恒为 0）。现在打点位置在 resilience 的 HTTP 客户端 `send`：每次模型 HTTP
    调用的最终结果记一次 —— 成功 ok；重试耗尽 / 熔断短路（CircuitOpen）记 error。
    """
    try:
        LLM_CALLS.labels(model or "unknown", "ok" if ok else "error").inc()
    except Exception:      # noqa: BLE001
        pass
