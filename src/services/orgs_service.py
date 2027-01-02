# -*- coding: utf-8 -*-
"""多租户组织服务（第二笔服务层拆分）：组织 / 成员 / 租户配额 / 部门树 / 组织预算视图。

从 `src/api/server.py` 整段迁出（约 360 行）。隔离红线原样保留：
  - 查组织详情/成员/用量/部门必须先确认「当前用户是成员」，否则 403；
  - 越权一律 ForbiddenError（不返回 404），不泄漏组织是否存在；
  - 改成员/配额/部门仅 owner/admin；owner 保护由 repo 层保证（不能改角色/移除/仅 owner 可删组织）。
所有写操作落审计（org_* / org_quota_update / dept_*）。
"""
from __future__ import annotations

from typing import Any, Dict, Optional

from src.config import settings
from src.db import repo
from src.governance import budget as budget_mod
from src.services import validation
from src.services.common import public_user
from src.services.errors import (BadRequestError, ConflictError, ForbiddenError,
                                 NotFoundError)
from src.services.quota_service import KINDS, org_quota_state


def _invalidate_rebac_chain(*user_ids: str) -> None:
    """鉴权归属变更（成员移除/部门调整）后失效 ReBAC 下级集合缓存（失败不影响主流程）。

    只清 `user_id` 本人不够：cache key 是 `mj:rebac:down:{manager}`，
    真正受影响的是其祖先管理者 → 调 invalidate_chain 沿 reports_to 向上清。
    """
    try:
        from src.authz import rebac_cache
        for uid in user_ids:
            if uid:
                rebac_cache.invalidate_chain(str(uid))
    except Exception:  # noqa: BLE001 —— 缓存失效失败不能阻断业务写操作
        pass


def _require_org_admin(org_id: str, user_id: str) -> None:
    """确认 user 在 org 里是 owner 或 admin；成员表里都没有 → 无权访问该组织。"""
    role = repo.get_membership(org_id, user_id)
    if role is None:
        raise ForbiddenError(f"无权访问组织: {org_id}")
    if role["role"] not in ("owner", "admin"):
        raise ForbiddenError("仅 owner/admin 可管理成员")


def _require_member(user_id: str, org_id: str) -> Dict[str, Any]:
    """非成员/不存在 → ForbiddenError（不泄漏组织存在性）；返回组织行。"""
    try:
        return repo.get_org(user_id, org_id)
    except repo.Forbidden:
        raise ForbiddenError("无权访问该组织")
    except repo.NotFound:
        raise NotFoundError("组织不存在")


# ---------------------------------------------------------------------------
# 组织 + 成员
# ---------------------------------------------------------------------------
def list_orgs(user_id: str) -> Dict[str, Any]:
    orgs = repo.list_orgs(user_id)
    return {"count": len(orgs), "orgs": orgs}


ORG_NAME_MAX_LEN = 128


def _normalize_org_name(name: Any) -> str:
    """组织名称：裁剪空白、非空、≤128 字（与 orgs.name String(128) / 部门名同口径）。"""
    nm = str(name or "").strip()
    if not nm:
        raise BadRequestError("组织名称不能为空")
    if len(nm) > ORG_NAME_MAX_LEN:
        raise BadRequestError(f"组织名称不超过 {ORG_NAME_MAX_LEN} 字")
    return nm


def create_org(user_id: str, name: str) -> Dict[str, Any]:
    """创建组织，创建者自动成为 owner。写前校验名称（空白/超长 400 不落库）。"""
    nm = _normalize_org_name(name)
    org = repo.create_org(user_id, nm)
    repo.add_audit(user_id, "org_create", target=org["id"], detail=f"name={nm}")
    return {"org": org}


def get_org_detail(user_id: str, org_id: str) -> Dict[str, Any]:
    """组织详情 + 成员列表。非成员 403。"""
    try:
        org = repo.get_org(user_id, org_id)
        members = repo.list_members(org_id)
    except repo.NotFound:
        raise NotFoundError("组织不存在")
    except repo.Forbidden:
        raise ForbiddenError("无权访问该组织")
    return {"org": org, "members": members}


def delete_org(user_id: str, org_id: str) -> Dict[str, Any]:
    """删除组织（仅 owner）。

    2026-12-31（第五十七轮）：返回体带 apps_unbound / documents_removed，
    审计 detail 同步记录（归属该组织的应用解绑为个人应用、组织文档随组织清理）。
    """
    try:
        res = repo.delete_org(user_id, org_id)
    except repo.Forbidden:
        raise ForbiddenError("仅组织 owner 可删除组织")
    detail = (f"apps_unbound={res['apps_unbound']}, "
              f"documents_removed={res['documents_removed']}")
    repo.add_audit(user_id, "org_delete", target=org_id, detail=detail)
    return {"status": "deleted", "org_id": org_id, **res}


MEMBER_ID_MAX_LEN = 64
MEMBER_ROLES = ("admin", "member")


def add_member(org_id: str, user_id: str, member_id: str, role: str) -> Dict[str, Any]:
    """邀请成员加入（仅 owner/admin）。

    2026-12-29 审查（第五十五轮）：写前校验补齐 ——
      - 重复加同一成员此前直撞 org_members 复合主键 IntegrityError → 500；
      - 不存在的 user_id 在 SQLite 下 200 落幽灵成员行（Postgres 上 FK violation → 500）；
      - 角色与 user_id 长度在落库前显式校验（400 / 404 / 409），失败不写库不写审计。
    """
    try:
        _require_org_admin(org_id, user_id)
    except (ForbiddenError, repo.Forbidden):
        raise ForbiddenError("仅 owner/admin 可管理成员")
    if role not in MEMBER_ROLES:
        raise BadRequestError("成员角色只能是 admin 或 member（owner 只能由创建产生）")
    mid = str(member_id or "").strip()
    if not mid or len(mid) > MEMBER_ID_MAX_LEN:
        raise BadRequestError(f"user_id 不能为空且不超过 {MEMBER_ID_MAX_LEN} 字")
    if repo.get_user_by_id(mid) is None:
        raise NotFoundError("用户不存在")
    cur = repo.get_membership(org_id, mid)
    if cur is not None:
        raise ConflictError(
            f"该用户已是组织成员（当前角色: {cur.get('role') or 'member'}）")
    try:
        repo.add_member(org_id, mid, role)
    except repo.Forbidden:
        raise ForbiddenError("仅 owner/admin 可管理成员")
    except repo.NotFound as e:
        raise NotFoundError(str(e))
    except ValueError as e:
        raise BadRequestError(str(e))
    repo.add_audit(user_id, "org_add_member", target=org_id,
                   detail=f"member={mid}, role={role}")
    return {"status": "added", "org_id": org_id, "user_id": mid}


def update_member(org_id: str, member_id: str, user_id: str, role: str) -> Dict[str, Any]:
    """改成员角色（admin/member）；owner 不可被改。"""
    _require_org_admin(org_id, user_id)
    try:
        repo.update_member_role(org_id, member_id, role)
    except repo.Forbidden as e:
        raise ForbiddenError(str(e))
    except repo.NotFound:
        raise NotFoundError("成员不存在")
    except ValueError as e:
        raise BadRequestError(str(e))
    repo.add_audit(user_id, "org_update_member", target=org_id,
                   detail=f"member={member_id}, role={role}")
    return {"status": "updated", "org_id": org_id, "user_id": member_id, "role": role}


def remove_member(org_id: str, member_id: str, user_id: str) -> Dict[str, Any]:
    """移除成员；owner 不可被移除。

    2026-12-30（第五十六轮）：移除成员时一并清空其在本组织部门下的 users.dept_id
    （repo.remove_member 负责），避免离组织的人继续享有 ABAC 同部门权限 / 卡住部门删除。
    返回体带 dept_cleared（被清空的部门 id，无则省略），审计 detail 同步记录。
    2027-01-01（第五十八轮）：返回体补 apps_unbound（该成员名下绑定本组织的应用
    被解绑为个人应用的个数，无则省略），审计 detail 同步记录。
    """
    _require_org_admin(org_id, user_id)
    try:
        res = repo.remove_member(org_id, member_id)
    except repo.Forbidden as e:
        raise ForbiddenError(str(e))
    except repo.NotFound:
        raise NotFoundError("成员不存在")
    dept_cleared = res.get("dept_cleared") or ""
    apps_unbound = int(res.get("apps_unbound") or 0)
    detail = f"member={member_id}"
    out: Dict[str, Any] = {"status": "removed", "org_id": org_id, "user_id": member_id}
    if dept_cleared:
        detail += f", dept_cleared={dept_cleared}"
        out["dept_cleared"] = dept_cleared
    if apps_unbound:
        detail += f", apps_unbound={apps_unbound}"
        out["apps_unbound"] = apps_unbound
    repo.add_audit(user_id, "org_remove_member", target=org_id, detail=detail)
    _invalidate_rebac_chain(member_id)
    return out


def org_usage(user_id: str, org_id: str, since_days: int = 30) -> Dict[str, Any]:
    """组织级 token 用量聚合（所有成员汇总）；非成员 403。

    2026-12-26：since_days 收敛 1~365（与 usage_service.cost_view / apps_service.cost_view
    同口径）。此前原样下传：传负数会算出未来 cutoff → 用量恒为 0；传超大值等于无界扫全表。
    """
    _require_member(user_id, org_id)
    since_days = max(1, min(int(since_days), 365))
    per_model = repo.org_token_usage(org_id, since_days=since_days)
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
        "org_id": org_id,
        "since_days": since_days,
        "member_count": len(repo.org_member_ids(org_id)),
        "totals": {"input_tokens": total_input, "output_tokens": total_output,
                   "cost": total_cost},
        "by_model": by_model,
    }


# ---------------------------------------------------------------------------
# 租户配额（P7）：成员可读；仅 owner/admin 可改（写审计）
# ---------------------------------------------------------------------------
def org_quota_payload(org: Dict[str, Any], role: str,
                      include_members: bool = True) -> Dict[str, Any]:
    payload = org_quota_state(org)
    payload["name"] = org.get("name", "")
    payload["my_role"] = role or "member"
    payload["can_edit"] = role in ("owner", "admin")
    if include_members and payload["can_edit"]:
        # 谁在消耗共享池：仅 owner/admin 可见（普通成员只看到池子总量）
        payload["members_today"] = repo.usage_today_org_members(org["id"], KINDS)
    return payload


def org_quota_get(user_id: str, org_id: str) -> Dict[str, Any]:
    try:
        org = repo.get_org(user_id, org_id)
    except repo.Forbidden:
        raise ForbiddenError("无权访问该组织")
    except repo.NotFound:
        raise NotFoundError("组织不存在")
    membership = repo.get_membership(org_id, user_id) or {}
    return org_quota_payload(org, membership.get("role") or "member", include_members=True)


def org_quota_update(user_id: str, org_id: str, raw: Dict[str, Any]) -> Dict[str, Any]:
    """修改组织每日共享池上限（仅 owner/admin）。显式 null=继承默认，0=不限制。"""
    try:
        _require_org_admin(org_id, user_id)
    except ForbiddenError:
        raise ForbiddenError("仅组织 owner/admin 可修改租户配额")
    cur = repo.get_org_row(org_id)
    if cur is None:
        raise NotFoundError("组织不存在")
    if not raw:
        raise BadRequestError("没有可更新的字段")

    new: Dict[str, Any] = {}
    for qk in ("quota_messages_per_day", "quota_searches_per_day"):
        if qk not in raw:
            continue
        qv = raw[qk]
        if qv is None:
            new[qk] = None          # 清除覆盖 → 继承平台默认
            continue
        try:
            qv = int(qv)
        except (TypeError, ValueError):
            raise BadRequestError(f"{qk} 必须是整数（0=不限制，null=继承平台默认）")
        if qv < 0 or qv > 10_000_000:
            raise BadRequestError(f"{qk} 必须在 0~10000000 之间（0=不限制，null=继承平台默认）")
        new[qk] = qv

    changed = {k: [cur.get(k), v] for k, v in new.items() if cur.get(k) != v}
    org = repo.update_org_quota(org_id, new) if new else cur
    if changed:
        diff = "; ".join(f"{k}:{old}->{val}" for k, (old, val) in changed.items())
        repo.add_audit(user_id, "org_quota_update", target=org_id, detail=diff)
    membership = repo.get_membership(org_id, user_id) or {}
    payload = org_quota_payload(org, membership.get("role") or "admin", include_members=True)
    payload["changed"] = changed
    return payload


def org_budgets_view(user_id: str, org_id: str) -> Dict[str, Any]:
    """组织内部门预算 + 归属该组织的应用预算（费用敏感：仅 owner/admin 可看）。"""
    try:
        _require_org_admin(org_id, user_id)
    except ForbiddenError:
        raise ForbiddenError("仅 owner/admin 可查看组织预算")
    return budget_mod.org_budget_states(org_id)


# ---------------------------------------------------------------------------
# 部门树（departments）：组织内部门 CRUD + 成员归部门
# ---------------------------------------------------------------------------
def list_departments(user_id: str, org_id: str) -> Dict[str, Any]:
    _require_member(user_id, org_id)
    depts = repo.list_departments(org_id)
    return {"count": len(depts), "departments": depts}


def create_department(user_id: str, org_id: str, name: str,
                      parent_id: Optional[str] = None) -> Dict[str, Any]:
    try:
        _require_org_admin(org_id, user_id)
    except ForbiddenError:
        raise ForbiddenError("仅 owner/admin 可管理部门")
    try:
        dept = repo.create_department(org_id, name, parent_id)
    except repo.Forbidden:
        raise ForbiddenError("仅 owner/admin 可管理部门")
    except repo.NotFound as e:
        raise NotFoundError(str(e))
    except ValueError as e:
        raise BadRequestError(str(e))
    repo.add_audit(user_id, "dept_create", target=dept["id"],
                   detail=f"org={org_id}, name={dept['name']}, parent={dept.get('parent_id')}")
    return {"department": dept}


def update_department(user_id: str, org_id: str, dept_id: str,
                      raw: Dict[str, Any]) -> Dict[str, Any]:
    """改名 / 移动部门（移动会改写整棵子树的物化路径）/ 月度预算。仅 owner/admin。

    2026-12-31（第五十七轮）：先鉴权再校验字段——此前非管理员/非成员传非法字段
    拿到 400（字段校验结果）而不是 403，与其余写接口「先鉴权」不一致。
    """
    try:
        _require_org_admin(org_id, user_id)
    except ForbiddenError:
        raise ForbiddenError("仅 owner/admin 可管理部门")
    if not raw:
        raise BadRequestError("没有可更新的字段")
    # D5-6 预算字段（"__unset__"=未传；None=清除预算）
    try:
        b_cny = validation.budget_cny(raw["budget_cny"]) if "budget_cny" in raw else "__unset__"
        b_tok = (validation.budget_tokens(raw["budget_tokens"])
                 if "budget_tokens" in raw else "__unset__")
        b_act = (validation.budget_action(raw["budget_action"])
                 if "budget_action" in raw else "__unset__")
    except ValueError as e:
        raise BadRequestError(str(e))
    try:
        dept = repo.update_department(
            org_id, dept_id,
            name=raw.get("name") if "name" in raw else None,
            parent_id=(raw["parent_id"] if "parent_id" in raw else "__unset__"),
            budget_cny=b_cny, budget_tokens=b_tok, budget_action=b_act,
        )
    except repo.Forbidden:
        raise ForbiddenError("仅 owner/admin 可管理部门")
    except repo.NotFound as e:
        raise NotFoundError(str(e))
    except ValueError as e:
        raise BadRequestError(str(e))
    detail = "; ".join(f"{k}={raw[k]}" for k in raw)
    repo.add_audit(user_id, "dept_update", target=dept_id,
                   detail=f"org={org_id}; {detail}")
    return {"department": dept}


def delete_department(user_id: str, org_id: str, dept_id: str) -> Dict[str, Any]:
    """删除部门（要求无子部门且无成员）。"""
    try:
        _require_org_admin(org_id, user_id)
    except ForbiddenError:
        raise ForbiddenError("仅 owner/admin 可管理部门")
    try:
        repo.delete_department(org_id, dept_id)
    except repo.Forbidden:
        raise ForbiddenError("仅 owner/admin 可管理部门")
    except repo.NotFound as e:
        raise NotFoundError(str(e))
    except ValueError as e:
        raise BadRequestError(str(e))
    repo.add_audit(user_id, "dept_delete", target=dept_id, detail=f"org={org_id}")
    return {"status": "deleted", "dept_id": dept_id}


def assign_department_member(user_id: str, org_id: str, dept_id: str,
                             member_id: str) -> Dict[str, Any]:
    """把组织成员分配到部门（写 users.dept_id，ABAC 部门判定立即生效）。"""
    _require_org_admin(org_id, user_id)
    try:
        u = repo.assign_user_department(org_id, dept_id, member_id)
    except repo.Forbidden as e:
        raise ForbiddenError(str(e))
    except repo.NotFound as e:
        raise NotFoundError(str(e))
    except repo.Conflict as e:
        raise ConflictError(str(e))
    except ValueError as e:
        raise BadRequestError(str(e))
    repo.add_audit(user_id, "dept_assign_member", target=dept_id,
                   detail=f"org={org_id}, member={member_id}")
    _invalidate_rebac_chain(member_id)
    return {"status": "assigned", "dept_id": dept_id, "user_id": member_id,
            "user": public_user(u)}


def remove_department_member(user_id: str, org_id: str, dept_id: str,
                             member_id: str) -> Dict[str, Any]:
    """把成员从本部门移除（只清 dept_id，不退出组织）。"""
    _require_org_admin(org_id, user_id)
    try:
        u = repo.remove_user_department(org_id, dept_id, member_id)
    except repo.Forbidden as e:
        raise ForbiddenError(str(e))
    except repo.NotFound as e:
        raise NotFoundError(str(e))
    except ValueError as e:
        raise BadRequestError(str(e))
    repo.add_audit(user_id, "dept_remove_member", target=dept_id,
                   detail=f"org={org_id}, member={member_id}")
    _invalidate_rebac_chain(member_id)
    return {"status": "removed", "dept_id": dept_id, "user_id": member_id,
            "user": public_user(u)}
