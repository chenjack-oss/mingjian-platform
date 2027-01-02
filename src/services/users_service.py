# -*- coding: utf-8 -*-
"""用户管理服务（从 `src/api/server.py` 抽取的第一批域之一）。

规则不漏：
  - 创建用户返回的 api_key 明文只出现一次（库里只存 sha256）；
  - role / status / dept_id / secret_clearance 同时是鉴权输入（工具白名单 / ABAC / 401），
    所以集中在服务层校验并写审计；
  - 禁止停用或降级最后一个活跃管理员（否则管理后台无人可用）。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from src.db import repo
from src.services.common import public_user
from src.services.errors import BadRequestError, ConflictError, NotFoundError


# 2026-12-28 审查（第五十四轮）：创建用户接口的输入边界
#  - name 无长度/空白校验：users.name 是 String(128)，SQLite 不拦、Postgres 超长 DataError → 500；
#  - role 无枚举校验：任意字符串都能落库，且与 PATCH 的校验口径不一致（PATCH 只认四档）。
#  - 旧默认角色 "user" 保留为兼容别名（网关/密级判定都按 employee 处理），入库归一成 employee。
USER_NAME_MAX_LEN = 128
_LEGACY_ROLE_ALIASES = {"user": "employee"}


def _normalize_create_name(name: Any) -> str:
    nm = str(name or "").strip()
    if not nm or len(nm) > USER_NAME_MAX_LEN:
        raise BadRequestError(f"name 不能为空且不超过 {USER_NAME_MAX_LEN} 字")
    return nm


def _normalize_create_role(role: Any) -> str:
    r = str(role or "").strip()
    r = _LEGACY_ROLE_ALIASES.get(r, r)
    if r not in repo.USER_ROLES:
        raise BadRequestError("role 必须是 employee / manager / hr / admin 之一")
    return r


def create_user(name: str, role: str) -> Dict[str, Any]:
    """创建用户并写 user_create 审计；明文 Key 只在此响应出现一次。

    写前校验：name 裁剪空白且 1~128 字；role 归一并必须为四档之一（非法值 400 不落库）。
    """
    nm = _normalize_create_name(name)
    rl = _normalize_create_role(role)
    res = repo.create_user(nm, rl)
    repo.add_audit(res["user"]["id"], "user_create", target=res["user"]["id"],
                   detail=f"name={nm}, role={rl}")
    return {"user": public_user(res["user"]), "api_key": res["api_key"],
            "hint": "请立即保存此 Key，系统不再保存明文"}


def list_users() -> List[Dict[str, Any]]:
    return [public_user(u) for u in repo.list_users()]


def rotate_user_key(user_id: str) -> Dict[str, Any]:
    """轮换用户 Key（旧 Key 进入宽限期），写审计后返回一次性明文。"""
    if repo.get_user_by_id(user_id) is None:
        raise NotFoundError("用户不存在")
    plain = repo.rotate_api_key(user_id)
    repo.add_audit(user_id, "user_rotate_key", target=user_id,
                   detail="by=admin；旧 Key 进入宽限期")
    return {"user_id": user_id, "api_key": plain}


def update_user(user_id: str, raw: Dict[str, Any]) -> Dict[str, Any]:
    """部分更新用户字段（PATCH）。

    raw 为「已显式传入」的字段字典（Pydantic exclude_unset 的结果）；空字典报 400。
    返回 {"user": 公开用户, "changed": {字段: [旧, 新]}}；无变化不写库不写审计。
    """
    cur = repo.get_user_by_id(user_id)
    if cur is None:
        raise NotFoundError("用户不存在")
    if not raw:
        raise BadRequestError("没有可更新的字段")

    new: Dict[str, Any] = {}
    if "name" in raw:
        name = str(raw["name"] or "").strip()
        if not name or len(name) > 128:
            raise BadRequestError("name 不能为空且不超过 128 字")
        new["name"] = name
    if "role" in raw:
        role = str(raw["role"] or "").strip()
        if role not in repo.USER_ROLES:
            raise BadRequestError("role 必须是 employee / manager / hr / admin 之一")
        new["role"] = role
    if "status" in raw:
        st = str(raw["status"] or "").strip()
        if st not in repo.USER_STATUSES:
            raise BadRequestError("status 必须是 active / disabled 之一")
        new["status"] = st
    if "dept_id" in raw:
        dept = str(raw["dept_id"] or "").strip()
        if len(dept) > 64:
            raise BadRequestError("dept_id 不超过 64 字")
        new["dept_id"] = dept or None
    if "secret_clearance" in raw:
        try:
            lvl = int(raw["secret_clearance"])
        except (TypeError, ValueError):
            raise BadRequestError("secret_clearance 必须是整数 1~3")
        if lvl < 1 or lvl > 3:
            raise BadRequestError("secret_clearance 必须是 1~3")
        new["secret_clearance"] = lvl
    # 租户配额 P7：个人每日配额覆盖。显式 null = 清除覆盖（继承平台默认）；
    # 0 = 不限制；正整数 = 上限。只影响「个人层」，与组织共享池是两层独立限制。
    for qk in ("quota_messages_per_day", "quota_searches_per_day"):
        if qk not in raw:
            continue
        qv = raw[qk]
        if qv is None:
            new[qk] = None
            continue
        try:
            qv = int(qv)
        except (TypeError, ValueError):
            raise BadRequestError(f"{qk} 必须是整数（0=不限制，null=继承平台默认）")
        if qv < 0 or qv > 1_000_000:
            raise BadRequestError(f"{qk} 必须在 0~1000000 之间（0=不限制，null=继承平台默认）")
        new[qk] = qv

    # 防止锁死：目标是当前唯一活跃管理员，且本操作会撤销其管理员/活跃身份 → 拒绝
    was_active_admin = (cur.get("role") == "admin" and cur.get("status") == "active")
    will_be_active_admin = (
        (new.get("role", cur.get("role")) == "admin")
        and (new.get("status", cur.get("status")) == "active")
    )
    if was_active_admin and not will_be_active_admin and repo.count_active_admins() <= 1:
        raise ConflictError("不能停用或降级最后一个活跃管理员（否则管理后台将无人可用）")

    changed = {}
    for k, v in new.items():
        if cur.get(k) != v:
            changed[k] = [cur.get(k), v]
    if not changed:
        return {"user": public_user(cur), "changed": {}}
    updated = repo.update_user(user_id, new)
    diff = "; ".join(f"{k}:{old}->{val}" for k, (old, val) in changed.items())
    repo.add_audit(user_id, "user_update", target=user_id, detail=f"by=admin; {diff}")
    # 鉴权输入变更（角色/部门/状态/密级）→ 失效 ReBAC 下级集合缓存链路（含其上级）。
    # 失败静默：缓存失效不能阻断管理操作，最坏由 TTL(300s) 兜底。
    if set(changed) & {"dept_id", "role", "status", "secret_clearance"}:
        try:
            from src.authz import rebac_cache
            rebac_cache.invalidate_chain(user_id)
        except Exception:  # noqa: BLE001
            pass
    return {"user": public_user(updated), "changed": changed}
