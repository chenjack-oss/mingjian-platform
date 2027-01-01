# -*- coding: utf-8 -*-
"""接入方应用服务（D3-4 域，从 `src/api/server.py` 抽取）。

中台的接入单位是「应用」：财务系统 / 工单机器人 / 报表服务各自一把 `mj_app_` 前缀
独立 Key，以 owner 身份访问工作区，但凭证 / scope / 应用级配额 / 用量成本独立记账。
这里承载该域的全部业务规则与审计；HTTP 层只做参数 Schema 与响应透传。
"""
from __future__ import annotations

from typing import Any, Dict, Optional

from src.config import settings
from src.db import repo
from src.governance import budget as budget_mod
from src.identity import app_scope
from src.identity.keys import APP_KEY_PREFIX  # noqa: F401  （保留导出，说明 Key 形态）
from src.services import validation
from src.services.audit import admin_audit
from src.services.common import app_key_public, serialize_row
from src.services.errors import BadRequestError, NotFoundError
from src.services.quota_service import KINDS as _KINDS, app_quota_state

_DEFAULT_SCOPES = app_scope.DEFAULT_SCOPES


def _get_app_or_404(app_id: str) -> Dict[str, Any]:
    try:
        return repo.get_app_or_raise(app_id)
    except repo.NotFound:
        raise NotFoundError("应用不存在")


def _quota_field(field: str, val: Any) -> Optional[int]:
    try:
        return validation.app_quota_field(field, val)
    except ValueError as e:
        raise BadRequestError(str(e))


def _ttl_field(field: str, val: Optional[int]) -> Optional[int]:
    try:
        return validation.app_ttl_field(field, val)
    except ValueError as e:
        raise BadRequestError(str(e))


def cost_view(app_id: str, since_days: int = 30) -> Dict[str, Any]:
    """应用用量与成本视图：调用次数（按 kind）+ token 按模型 + 估算成本（同 /v1/cost 口径）。"""
    since_days = max(1, min(int(since_days), 365))
    by_kind = repo.app_usage_by_kind(app_id, since_days)
    per_model = repo.app_token_usage(app_id, since_days)
    ip = settings.llm_price_input_per_million
    op = settings.llm_price_output_per_million
    has_price = ip > 0 or op > 0
    total_input = total_output = 0
    by_model = []
    for model, bucket in per_model.items():
        it, ot = bucket["input_tokens"], bucket["output_tokens"]
        total_input += it
        total_output += ot
        entry = {"model": model, "input_tokens": it, "output_tokens": ot}
        if has_price:
            entry["cost"] = round((it * ip + ot * op) / 1_000_000, 6)
        by_model.append(entry)
    total_cost = (round((total_input * ip + total_output * op) / 1_000_000, 6)
                  if has_price else None)
    return {
        "since_days": since_days,
        "calls": {"messages": int(by_kind.get("message", 0)),
                  "searches": int(by_kind.get("tool:internet_search", 0)),
                  "uploads": int(by_kind.get("upload", 0))},
        "by_kind": by_kind,
        "totals": {"input_tokens": total_input, "output_tokens": total_output,
                   "cost": total_cost},
        "by_model": by_model,
    }


def _list_item(row: Dict[str, Any], counts: Dict[str, int],
                kinds: Optional[tuple] = None) -> Dict[str, Any]:
    app = serialize_row(row) or {}
    today = repo.usage_today_app(row["id"], kinds or _KINDS)
    app["keys_count"] = counts.get(row["id"], 0)
    app["today"] = {"messages": int(today["message"]),
                    "searches": int(today["tool:internet_search"])}
    return app


def list_apps() -> Dict[str, Any]:
    """全部接入应用（含 Key 数量与今日调用量）。"""
    rows = repo.list_apps()
    counts = repo.app_key_counts()
    items = [_list_item(r, counts) for r in rows]
    return {"count": len(items), "apps": items,
            "scope_catalog": app_scope.SCOPE_CATALOG}


APP_NAME_MAX_LEN = 128


def _normalize_app_name(val: Any) -> str:
    """应用名称：裁剪空白、非空、≤128 字（创建与 PATCH 共用同一口径）。"""
    nm = str(val or "").strip()
    if not nm or len(nm) > APP_NAME_MAX_LEN:
        raise BadRequestError(f"name 不能为空且不超过 {APP_NAME_MAX_LEN} 字")
    return nm


def _ensure_owner_in_org(org_id: Optional[str], owner_id: str) -> None:
    """应用绑定组织时校验 owner 是该组织成员（2027-01-01 第五十八轮）。

    应用 Key 请求走 `resolve_tenant` 的 `app_org_id` 分支会自动进入绑定组织的租户
    上下文（计组织共享配额池/组织账本）。若 owner 非该组织成员，等于把外部人的应用
    塞进租户池白嫖配额——绑定关系必须建立在真实成员关系上。
    """
    if org_id and repo.get_membership(org_id, owner_id) is None:
        raise BadRequestError("应用拥有者不是该组织成员，不能将应用绑定到该组织")


def create_app(data: Dict[str, Any]) -> Dict[str, Any]:
    """创建接入应用（校验 owner 活跃、组织存在且 owner 为组织成员、名称/scope/配额/预算字段）。"""
    name = _normalize_app_name(data.get("name"))
    owner = repo.get_user_by_id(data["owner_id"])
    if owner is None:
        raise NotFoundError("拥有者用户不存在")
    if owner.get("status") != "active":
        raise BadRequestError("拥有者用户已停用，不能作为应用 owner")
    org_id = (data.get("org_id") or "").strip() or None
    if org_id and repo.get_org_row(org_id) is None:
        raise NotFoundError("组织不存在")
    _ensure_owner_in_org(org_id, data["owner_id"])
    try:
        scopes = app_scope.normalize_scopes(data.get("scopes", _DEFAULT_SCOPES))
    except ValueError as e:
        raise BadRequestError(str(e))
    qm = _quota_field("quota_messages_per_day", data.get("quota_messages_per_day"))
    qs = _quota_field("quota_searches_per_day", data.get("quota_searches_per_day"))
    try:
        b_cny = validation.budget_cny(data.get("budget_cny"))
        b_tok = validation.budget_tokens(data.get("budget_tokens"))
        b_act = (validation.budget_action(data.get("budget_action"))
                 if data.get("budget_action") is not None else "alert")
    except ValueError as e:
        raise BadRequestError(str(e))
    app = repo.create_app(name, data["owner_id"], org_id=org_id,
                          description=data.get("description", ""), scopes=scopes,
                          quota_messages_per_day=qm, quota_searches_per_day=qs,
                          budget_cny=b_cny, budget_tokens=b_tok, budget_action=b_act)
    admin_audit("app_create", app["id"],
                f"name={app['name']} owner={data['owner_id']} org={org_id or '-'} scopes={scopes}")
    return {"app": serialize_row(app), "quota": app_quota_state(app),
            "budget": budget_mod.app_state(app)}


def get_app_detail(app_id: str) -> Dict[str, Any]:
    """应用详情：信息 + Key 列表（无哈希）+ 配额快照 + 近 30 天用量/成本。"""
    app = _get_app_or_404(app_id)
    keys = [app_key_public(k) for k in repo.list_app_keys(app_id)]
    return {"app": serialize_row(app), "keys": keys, "quota": app_quota_state(app),
            "budget": budget_mod.app_state(app),
            "usage": cost_view(app_id, 30)}


def update_app(app_id: str, raw: Dict[str, Any]) -> Dict[str, Any]:
    """部分更新应用（名称/描述/归属组织/scope/启停/配额/预算），有变化才写审计。"""
    cur = _get_app_or_404(app_id)
    if not raw:
        raise BadRequestError("没有可更新的字段")
    new: Dict[str, Any] = {}
    if "name" in raw:
        new["name"] = _normalize_app_name(raw["name"])
    if "description" in raw:
        new["description"] = str(raw["description"] or "").strip()[:256]
    if "org_id" in raw:
        org_id = str(raw["org_id"] or "").strip() or None
        if org_id and repo.get_org_row(org_id) is None:
            raise NotFoundError("组织不存在")
        _ensure_owner_in_org(org_id, cur.get("owner_id") or "")
        new["org_id"] = org_id
    if "scopes" in raw:
        try:
            new["scopes"] = app_scope.normalize_scopes(raw["scopes"] or "")
        except ValueError as e:
            raise BadRequestError(str(e))
    if "status" in raw:
        st = str(raw["status"] or "").strip()
        if st not in repo.APP_STATUSES:
            raise BadRequestError("status 必须是 active / disabled 之一")
        new["status"] = st
    for qk in ("quota_messages_per_day", "quota_searches_per_day"):
        if qk in raw:
            new[qk] = _quota_field(qk, raw[qk])
    # D5-6 成本中心：月度预算（显式 null 清除预算）
    budget_parsers = {"budget_cny": validation.budget_cny,
                      "budget_tokens": validation.budget_tokens,
                      "budget_action": validation.budget_action}
    for bk, parser in budget_parsers.items():
        if bk in raw:
            try:
                new[bk] = parser(raw[bk])
            except ValueError as e:
                raise BadRequestError(str(e))
    changed = {k: [cur.get(k), v] for k, v in new.items() if cur.get(k) != v}
    updated = repo.update_app(app_id, new) if new else cur
    if changed:
        diff = "; ".join(f"{k}:{old}->{val}" for k, (old, val) in changed.items())
        admin_audit("app_update", app_id, diff)
    return {"app": serialize_row(updated), "changed": changed,
            "quota": app_quota_state(updated), "budget": budget_mod.app_state(updated)}


def delete_app(app_id: str) -> Dict[str, Any]:
    """删除应用（同时删除其全部 Key；usage/tasks 历史账本保留 app_id 不删）。"""
    row = repo.delete_app(app_id)
    if row is None:
        raise NotFoundError("应用不存在")
    admin_audit("app_delete", app_id, f"name={row.get('name')} owner={row.get('owner_id')}")
    return {"status": "deleted", "app_id": app_id}


def create_app_key(app_id: str, label: str = "",
                   expires_in_days: Optional[int] = None) -> Dict[str, Any]:
    """为应用签发新 Key（mj_app_ 前缀）。明文只返回这一次，库里只存哈希。"""
    app = _get_app_or_404(app_id)
    if app.get("status") != "active":
        raise BadRequestError("应用已停用，不能签发 Key")
    ttl = _ttl_field("expires_in_days", expires_in_days)
    res = repo.create_app_key(app_id, label, ttl)
    kid = res["key"]["id"]
    admin_audit("app_key_create", app_id,
                f"key={kid} label={label or '-'} "
                f"expires_in_days={ttl if ttl is not None else '默认'}")
    return {"api_key": res["api_key"], "key": app_key_public(res["key"]),
            "note": "明文只显示这一次（服务端只存哈希）"}


def list_app_keys(app_id: str) -> Dict[str, Any]:
    _get_app_or_404(app_id)
    keys = [app_key_public(k) for k in repo.list_app_keys(app_id)]
    return {"count": len(keys), "keys": keys}


def rotate_app_key(app_id: str, key_id: str,
                   expires_in_days: Optional[int] = None,
                   grace_hours: Optional[int] = None) -> Dict[str, Any]:
    """轮换应用 Key：旧 Key 进入宽限期（默认 MJ_KEY_GRACE_HOURS），宽限期后可切流。"""
    _get_app_or_404(app_id)
    ttl = _ttl_field("expires_in_days", expires_in_days)
    grace = grace_hours
    if grace is not None:
        try:
            grace = int(grace)
        except (TypeError, ValueError):
            raise BadRequestError("grace_hours 必须是整数")
        if grace < 0 or grace > 8760:
            raise BadRequestError("grace_hours 必须在 0~8760 之间")
    try:
        plain = repo.rotate_app_key(app_id, key_id, ttl, grace)
    except repo.NotFound:
        raise NotFoundError("应用 Key 不存在")
    except ValueError as e:
        raise BadRequestError(str(e))
    admin_audit("app_key_rotate", app_id,
                f"key={key_id} grace_hours={grace if grace is not None else '默认'}")
    return {"api_key": plain,
            "key": app_key_public(repo.get_app_key_row(app_id, key_id) or {}),
            "note": "明文只显示这一次；旧 Key 在宽限期内仍可用，之后自动失效"}


def revoke_app_key(app_id: str, key_id: str) -> Dict[str, Any]:
    """吊销应用 Key（立即失效，含宽限期旧 Key；记录保留可审计）。"""
    _get_app_or_404(app_id)
    try:
        row = repo.revoke_app_key(app_id, key_id)
    except repo.NotFound as e:
        raise NotFoundError(str(e))
    admin_audit("app_key_revoke", app_id, f"key={key_id}")
    return {"status": "revoked", "key": app_key_public(row)}


def app_usage(app_id: str, since_days: int = 30) -> Dict[str, Any]:
    """应用用量与成本：调用次数（按 kind）、token 按模型、估算成本、配额快照。"""
    app = _get_app_or_404(app_id)
    return {"app_id": app_id, "name": app.get("name") or "",
            "quota": app_quota_state(app),
            "budget": budget_mod.app_state(app),
            "usage": cost_view(app_id, since_days)}
