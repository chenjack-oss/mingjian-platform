# -*- coding: utf-8 -*-
"""部门 / 应用月度预算与超预算动作（D5-6，2026-12-16）。

## 为什么配额之外还要预算

- **每日配额是限流**：按 message / search 次数、按天，管的是「别刷爆」；
- **月度预算是结算**：按 **token / 成本（元）**、按自然月，管的是「这个部门/应用
  这个月就这么多钱」。计费口径不同、周期不同、责任主体不同，所以是独立一层。

## 主体与口径

| 主体 | 预算配置位置 | 用量口径（UTC 自然月，每月 1 日 00:00 重置） |
|---|---|---|
| 应用 `app` | `apps.budget_cny / budget_tokens / budget_action` | `usage.app_id = app_id` 的 token_input/token_output 之和（含成本估算） |
| 部门 `department` | `departments.budget_*` | 部门**当前成员**（`users.dept_id`）产生的全部 token 消耗（含成员名下应用 Key 的消耗） |

- 两个维度可单独或同时设置：`budget_tokens`（token 总量上限）与 `budget_cny`（成本上限，
  按 `MJ_LLM_PRICE_INPUT/OUTPUT_PER_MILLION` 估算，与 `/v1/cost` 同一单价口径）。
- 都没有设置（均为 NULL）= 不设预算（不参与判定、不产生指标）。
- 同一请求同时命中应用与部门预算时，动作取**最严**：`block > downgrade > alert`。

## 阈值与动作

| 使用率 | 级别 | 行为 |
|---|---|---|
| < 80% | ok | 无 |
| 80% ~ <100% | warn | **告警**（日志 + Prometheus gauge + 回答 meta.budget），**不改变请求行为** |
| >= 100% | over | 按该主体的 `budget_action` 执行：`alert`（仅告警）/ `downgrade`（降级）/ `block`（拒绝 429） |

- **downgrade（降级动作）**：本次请求被强制降级为 `direct` 档（零工具、不检索）+
  清空用户所选模型/推理强度（走 direct 默认廉价快模型），并跳过语义缓存读写
  （降级答案不污染正常缓存）；回答 `meta.budget` 注明 `effect=downgrade` 与命中主体。
- **block（拒绝动作）**：返回 429（`Retry-After` = 距下一个 UTC 自然月的秒数、
  `X-Budget-Status: exceeded`、`X-Budget-Scope: app|department|...`），不落用户消息、不调模型。
- 默认 `budget_action = "alert"`（只告警不拦、不改行为）：安全默认值——
  预算策略是「承诺」，不该在管理员没显式选择前擅自阻断业务。

## 诚实边界

- 预算判定在**请求入口**，本轮消耗在回答完成后才入账 → 到 100% 的那一条请求仍会
  正常执行，下一次请求才触发动作；并发在途请求可能让超额幅度略高于单条消耗。
- 成本是**按配置单价估算**（不是云厂商真实账单）；单价未配（0）时 cny 用量恒为 0，
  成本预算不会触发——请配置 `MJ_LLM_PRICE_*` 或只用 token 预算。
- 部门口径按 `users.dept_id` **当前归属**统计（成员调岗后历史消耗随之迁移到新部门）；
  每请求一次聚合查询，当前使用量级下可接受，未做汇总表/缓存。
- 预算动作触发指标/日志按进程内节流（同一主体同一阈值 1 小时一条 warning），指标
  `mj_budget_action_total` 每次 block/downgrade 均计数（未节流，便于观察频率）。
"""
from __future__ import annotations

import contextlib
import contextvars
import datetime as dt
from typing import Any, Dict, List, Optional

from src.config import settings
from src.db import repo
from src.observe import metrics as _metrics
from src.observe.logging_setup import get_logger

logger = get_logger(__name__)

ACTIONS = ("alert", "downgrade", "block")
WARN_RATIO = 0.8
OVER_RATIO = 1.0

# 仅用于把「本轮预算判定摘要」带进 service/stream 写 meta（请求级，协程隔离）
_DECISION_CTX: contextvars.ContextVar[Optional[Dict[str, Any]]] = \
    contextvars.ContextVar("mj_budget_decision", default=None)

# 告警日志节流：(subject, id, threshold) -> 上次打印时间戳
_LOG_LAST: Dict[tuple, float] = {}
_LOG_INTERVAL_SEC = 3600.0


@contextlib.contextmanager
def bind_decision(meta: Optional[Dict[str, Any]]):
    """把预算判定摘要绑定到当前请求上下文（service/stream 据此写 meta.budget）。"""
    tok = _DECISION_CTX.set(meta)
    try:
        yield
    finally:
        _DECISION_CTX.reset(tok)


def current_decision() -> Optional[Dict[str, Any]]:
    return _DECISION_CTX.get()


# ---------------------------------------------------------------------------
# 时间窗（UTC 自然月）
# ---------------------------------------------------------------------------
def _utcnow(now: Optional[dt.datetime] = None) -> dt.datetime:
    now = now or dt.datetime.now(dt.timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=dt.timezone.utc)
    return now.astimezone(dt.timezone.utc)


def month_start(now: Optional[dt.datetime] = None) -> dt.datetime:
    """UTC 自然月起点（每月 1 日 00:00:00Z）。预算与配额共用 UTC 边界。"""
    n = _utcnow(now)
    return n.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def next_month_start(now: Optional[dt.datetime] = None) -> dt.datetime:
    s = month_start(now)
    if s.month == 12:
        return s.replace(year=s.year + 1, month=1)
    return s.replace(month=s.month + 1)


def seconds_until_next_month(now: Optional[dt.datetime] = None) -> int:
    return max(0, int((next_month_start(now) - _utcnow(now)).total_seconds()))


# ---------------------------------------------------------------------------
# 状态构建（纯函数 + 两个 repo 查询）
# ---------------------------------------------------------------------------
def _calc_cost(input_tokens: int, output_tokens: int) -> float:
    """估算成本（元），口径与 /v1/cost 一致：按配置单价（元/百万 token）。"""
    ip = float(settings.llm_price_input_per_million or 0)
    op = float(settings.llm_price_output_per_million or 0)
    return round((int(input_tokens) * ip + int(output_tokens) * op) / 1_000_000, 6)


def _ratio(used: Optional[float], limit: Optional[float]) -> Optional[float]:
    if limit is None:
        return None
    try:
        lim = float(limit)
        used_f = float(used or 0)
    except (TypeError, ValueError):
        return None
    if lim <= 0:
        return None
    return round(used_f / lim, 4)


def _has_budget(row: Dict[str, Any]) -> bool:
    return (row.get("budget_cny") is not None) or (row.get("budget_tokens") is not None)


def build_state(subject: str, subject_id: str, name: str,
                action: Optional[str], budget_tokens: Optional[int],
                budget_cny: Optional[float], input_tokens: int, output_tokens: int,
                now: Optional[dt.datetime] = None) -> Dict[str, Any]:
    """把「用量 + 预算配置」算成统一状态对象（纯函数，可离线单测）。"""
    now = _utcnow(now)
    start = month_start(now)
    tokens = int(input_tokens) + int(output_tokens)
    cny = _calc_cost(input_tokens, output_tokens)
    action = action if action in ACTIONS else "alert"
    lim_tokens = int(budget_tokens) if budget_tokens is not None else None
    lim_cny = float(budget_cny) if budget_cny is not None else None
    ratios = {"tokens": _ratio(tokens, lim_tokens), "cny": _ratio(cny, lim_cny)}
    vals = [v for v in ratios.values() if v is not None]
    if not vals:
        level, max_ratio = "none", None
    else:
        max_ratio = max(vals)
        if max_ratio >= OVER_RATIO:
            level = "over"
        elif max_ratio >= WARN_RATIO:
            level = "warn"
        else:
            level = "ok"
    thresholds = [t for t, th in (("80", WARN_RATIO), ("100", OVER_RATIO))
                  if max_ratio is not None and max_ratio >= th]
    effect = "none"
    if level == "over":
        effect = action          # alert / downgrade / block
    elif level == "warn":
        effect = "alert"
    return {
        "subject": subject, "id": subject_id, "name": name or "",
        "period": start.strftime("%Y-%m"),
        "period_start": start.isoformat(),
        "action": action,
        "usage": {"input_tokens": int(input_tokens), "output_tokens": int(output_tokens),
                  "tokens": tokens, "cny": cny},
        "limits": {"tokens": lim_tokens, "cny": lim_cny},
        "ratios": ratios,
        "max_ratio": max_ratio,
        "level": level,
        "thresholds_hit": thresholds,
        "effect": effect,
        "remaining": {
            "tokens": (None if lim_tokens is None else max(0, lim_tokens - tokens)),
            "cny": (None if lim_cny is None else round(max(0.0, lim_cny - cny), 6)),
        },
    }


def app_state(app: Dict[str, Any], now: Optional[dt.datetime] = None) -> Dict[str, Any]:
    """应用的月度预算状态（无论是否配置预算都返回；未配时 level=none）。"""
    ti, to = repo.app_month_tokens(app["id"], month_start(now))
    return build_state("app", app["id"], app.get("name") or "",
                       app.get("budget_action"), app.get("budget_tokens"),
                       app.get("budget_cny"), ti, to, now)


def department_state(dept: Dict[str, Any], now: Optional[dt.datetime] = None) -> Dict[str, Any]:
    """部门的月度预算状态。"""
    ti, to = repo.dept_month_tokens(dept["id"], month_start(now))
    name = dept.get("name") or ""
    if dept.get("org_name"):
        name = f"{name}（{dept['org_name']}）"
    return build_state("department", dept["id"], name,
                       dept.get("budget_action"), dept.get("budget_tokens"),
                       dept.get("budget_cny"), ti, to, now)


# ---------------------------------------------------------------------------
# 可观测：gauge / counter / 节流告警日志
# ---------------------------------------------------------------------------
def _observe_state(state: Dict[str, Any], *, count_actions: bool = False) -> None:
    try:
        for dim, ratio in (state.get("ratios") or {}).items():
            if ratio is not None:
                _metrics.BUDGET_USED_RATIO.labels(
                    state["subject"], state["id"], dim).set(float(ratio))
    except Exception:      # noqa: BLE001 指标失败不影响主流程
        pass
    if count_actions and state.get("level") == "over" \
            and state.get("effect") in ("downgrade", "block"):
        try:
            _metrics.BUDGET_ACTION.labels(state["subject"], state["effect"]).inc()
        except Exception:  # noqa: BLE001
            pass


def _warn_throttled(state: Dict[str, Any]) -> None:
    """80% / 100% 阈值告警日志（同一主体同一阈值 1 小时内只打一条，避免刷屏）。"""
    level = state.get("level")
    if level not in ("warn", "over"):
        return
    import time as _time
    now_ts = _time.time()
    for th in state.get("thresholds_hit") or []:
        key = (state["subject"], state["id"], th)
        if now_ts - _LOG_LAST.get(key, 0.0) < _LOG_INTERVAL_SEC:
            continue
        _LOG_LAST[key] = now_ts
        logger.warning(
            f"[budget] {state['subject']} {state['name']}({state['id']}) "
            f"本月预算使用率 {state['max_ratio']:.1%} 达到 {th}% 阈值 "
            f"（level={level}, action={state['action']}）")


# ---------------------------------------------------------------------------
# 请求入口判定
# ---------------------------------------------------------------------------
def _fmt_trigger_detail(state: Dict[str, Any]) -> str:
    parts = []
    lim_t, lim_c = state["limits"]["tokens"], state["limits"]["cny"]
    if lim_t is not None and state["ratios"]["tokens"] is not None \
            and state["ratios"]["tokens"] >= OVER_RATIO:
        parts.append(f"tokens {state['usage']['tokens']}/{lim_t}"
                     f"（{state['ratios']['tokens']:.1%}）")
    if lim_c is not None and state["ratios"]["cny"] is not None \
            and state["ratios"]["cny"] >= OVER_RATIO:
        parts.append(f"成本 ¥{state['usage']['cny']:.4f}/¥{lim_c:.4f}"
                     f"（{state['ratios']['cny']:.1%}）")
    return "、".join(parts) or "已超预算"


def _block_detail(states: List[Dict[str, Any]], now: Optional[dt.datetime]) -> str:
    parts = []
    for s in states:
        if s["level"] == "over" and s["action"] == "block":
            label = "部门" if s["subject"] == "department" else "应用"
            parts.append(f"{label} {s['name']}（{s['id']}）本月预算已用尽："
                         f"{_fmt_trigger_detail(s)}")
    if not parts:
        return "本月预算已用尽"
    secs = seconds_until_next_month(now)
    return ("；".join(parts) + "；按预算策略 block 拒绝本次请求"
            f"（UTC 次月 1 日重置，约 {secs // 86400}d{(secs % 86400) // 3600}h 后恢复）")


def _block_headers(states: List[Dict[str, Any]], now: Optional[dt.datetime]) -> Dict[str, str]:
    scopes = []
    for s in states:
        if s["level"] == "over" and s["action"] == "block" and s["subject"] not in scopes:
            scopes.append(s["subject"])
    if not scopes:
        return {}
    return {"Retry-After": str(seconds_until_next_month(now)),
            "X-Budget-Status": "exceeded",
            "X-Budget-Scope": ",".join(scopes)}


def evaluate_request(user: Dict[str, Any],
                     now: Optional[dt.datetime] = None) -> Dict[str, Any]:
    """请求入口预算判定（仅对**配置了预算**的主体查库；没配预算的请求零额外开销）。

    返回 {effect, block, downgrade, triggered, states, meta, headers, detail}。
    """
    states: List[Dict[str, Any]] = []
    if isinstance(user, dict):
        app = user.get("_app")
        if isinstance(app, dict) and app.get("id") and _has_budget(app):
            try:
                states.append(app_state(app, now))
            except Exception as e:      # noqa: BLE001 预算查询失败不拖死聊天
                logger.warning(f"[budget] 应用预算状态计算失败（跳过）: {type(e).__name__}: {e}")
        dept_id = user.get("dept_id") or ""
        if dept_id:
            try:
                dept = repo.get_department_by_id(dept_id)
                if dept is not None and _has_budget(dept):
                    states.append(department_state(dept, now))
            except Exception as e:      # noqa: BLE001
                logger.warning(f"[budget] 部门预算状态计算失败（跳过）: {type(e).__name__}: {e}")

    for s in states:
        _observe_state(s, count_actions=True)
        _warn_throttled(s)

    triggered = [{
        "subject": s["subject"], "id": s["id"], "name": s["name"],
        "level": s["level"], "ratio": s["max_ratio"],
        "action": s["effect"], "thresholds": s["thresholds_hit"],
    } for s in states if s["level"] in ("warn", "over")]

    effects = [t["action"] for t in triggered]
    if "block" in effects:
        effect = "block"
    elif "downgrade" in effects:
        effect = "downgrade"
    elif "alert" in effects:
        effect = "alert"
    else:
        effect = "none"

    meta = None
    if triggered:
        meta = {"effect": effect, "triggered": [
            {k: t[k] for k in ("subject", "id", "name", "level", "ratio", "action")}
            for t in triggered]}
    return {
        "effect": effect,
        "block": effect == "block",
        "downgrade": effect == "downgrade",
        "triggered": triggered,
        "states": states,
        "meta": meta,
        "headers": _block_headers(states, now) if effect == "block" else {},
        "detail": _block_detail(states, now) if effect == "block" else "",
    }


# ---------------------------------------------------------------------------
# 运营视图（/v1/budgets、/v1/orgs/{org_id}/budgets、/v1/apps/{id}）
# ---------------------------------------------------------------------------
def _summary(items: List[Dict[str, Any]]) -> Dict[str, int]:
    return {"total": len(items),
            "ok": sum(1 for x in items if x["level"] == "ok"),
            "warn": sum(1 for x in items if x["level"] == "warn"),
            "over": sum(1 for x in items if x["level"] == "over")}


def _view(items: List[Dict[str, Any]], now: Optional[dt.datetime]) -> Dict[str, Any]:
    now = _utcnow(now)
    for s in items:
        _observe_state(s)
    return {"month": month_start(now).strftime("%Y-%m"),
            "period_start": month_start(now).isoformat(),
            "period_end": next_month_start(now).isoformat(),
            "generated_at": now.isoformat(),
            "summary": _summary(items),
            "items": items}


def all_budget_states(now: Optional[dt.datetime] = None) -> Dict[str, Any]:
    """全部已配置预算的部门 + 应用（管理员运营视图）。"""
    items: List[Dict[str, Any]] = []
    for dept in repo.list_all_departments():
        if _has_budget(dept):
            items.append(department_state(dept, now))
    for app in repo.list_apps():
        if _has_budget(app):
            items.append(app_state(app, now))
    return _view(items, now)


def org_budget_states(org_id: str, now: Optional[dt.datetime] = None) -> Dict[str, Any]:
    """某组织内的部门预算 + 归属该组织的应用预算（owner/admin 视图）。"""
    items: List[Dict[str, Any]] = []
    for dept in repo.list_departments(org_id):
        if _has_budget(dept):
            items.append(department_state(dept, now))
    for app in repo.list_apps_by_org(org_id):
        if _has_budget(app):
            items.append(app_state(app, now))
    return _view(items, now)
