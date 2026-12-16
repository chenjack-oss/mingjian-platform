"""
FastAPI 认证依赖

改动点（相对旧项目）：
    旧项目所有接口零鉴权，任何人都能 POST /api/task、/api/cancel、/api/download。
    这里把"当前用户"变成所有业务接口的强制依赖 —— 不传 Key 就 401，
    传错就 403（区分不开"不存在"和"无权"时一律 401，避免泄露资源是否存在）。

Key 传递方式（二选一）：
    Authorization: Bearer mj_xxx
    X-API-Key: mj_xxx
"""

from __future__ import annotations

import hmac
from typing import Dict, Optional

from fastapi import Depends, Header, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from src.config import settings
from src.db import repo
from src.identity import app_scope, keys

_bearer = HTTPBearer(auto_error=False, scheme_name="APIKey")

ANON_USER = {"id": "u_anonymous", "name": "anonymous", "role": "user", "status": "active"}


def _extract(cred: Optional[HTTPAuthorizationCredentials],
             x_api_key: Optional[str]) -> Optional[str]:
    if cred and cred.credentials:
        return cred.credentials.strip()
    if x_api_key:
        return x_api_key.strip()
    return None


def _app_principal(plain: str) -> Optional[Dict]:
    """解析应用 Key（mj_app_ 前缀）→ 以 owner 用户身份返回 + 注入 `_app` 上下文。

    无效（Key 不存在 / 过期 / 已吊销 / 应用停用 / owner 停用）返回 None（调用方统一 401）。
    应用 Key 以 owner 用户身份访问业务数据（复用现有 user_id 隔离），但归属 / scope /
    配额 / 用量 / 审计按 app 维度独立记账 —— `_app` 里带齐这些信息。
    """
    hit = repo.get_app_by_key(plain)
    if not hit:
        return None
    app, key_row = hit["app"], hit["key"]
    owner = repo.get_user_by_id(app["owner_id"])
    if owner is None or owner.get("status") != "active":
        return None
    user = dict(owner)
    user["_app"] = {
        "id": app["id"],
        "name": app.get("name") or "",
        "org_id": app.get("org_id") or "",
        "scopes": app.get("scopes") or "",
        "status": app.get("status") or "active",
        "quota_messages_per_day": app.get("quota_messages_per_day"),
        "quota_searches_per_day": app.get("quota_searches_per_day"),
        # D5-6：月度预算配置随 _app 带入请求入口预算判定（免二次查 apps 表）
        "budget_cny": app.get("budget_cny"),
        "budget_tokens": app.get("budget_tokens"),
        "budget_action": app.get("budget_action") or "alert",
        "key_id": key_row["id"],
        "key_label": key_row.get("label") or "",
        "key_prefix": key_row.get("key_prefix") or "",
    }
    user["_app_id"] = app["id"]
    try:
        repo.touch_app_key(key_row["id"])
    except Exception:      # noqa: BLE001 最后使用时间更新失败不影响认证
        pass
    return user


def current_user(
    request: Request,
    cred: Optional[HTTPAuthorizationCredentials] = Depends(_bearer),
    x_api_key: Optional[str] = Header(default=None, alias="X-API-Key"),
) -> Dict:
    """
    业务接口的统一依赖：解析出当前用户（或应用凭证背后的 owner 用户）。

    匿名访问是**显式开关**（MJ_ALLOW_ANONYMOUS=1），默认关闭。
    本地调试可以打开，生产环境绝不能开 —— 一开就等于回到旧项目的裸奔状态。

    凭证分两类（按前缀分流，D3-4）：
      - 用户 Key（mj_…）→ 现有行为，无 scope 限制；
      - 应用 Key（mj_app_…）→ 解析出 owner 用户 + `_app` 上下文，并在这里做
        **路径 → scope** 校验：不配的 scope / 管理类接口一律 403（最小权限边界）。
    """
    plain = _extract(cred, x_api_key)

    if not plain:
        if settings.allow_anonymous:
            return dict(ANON_USER)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="缺少 API Key（Authorization: Bearer mj_xxx 或 X-API-Key）",
        )

    if plain.startswith(keys.APP_KEY_PREFIX):
        user = _app_principal(plain)
        if user is None:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED,
                                detail="API Key 无效或用户已停用")
        app = user.get("_app") or {}
        need = app_scope.required_scope(request.method, request.url.path)
        if need == app_scope.DENY:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="应用凭证不支持该接口（仅可访问已授权 scope 的业务接口）")
        if not app_scope.has_scope(app.get("scopes") or "", need):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"应用凭证缺少 scope: {need}")
        return user

    user = repo.get_user_by_key(plain)
    if user is None:
        # 不区分"Key 不存在"和"用户已停用"，统一 401，避免资源存在性探测
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED,
                            detail="API Key 无效或用户已停用")
    return user


def require_admin(x_admin_token: Optional[str] = Header(default=None,
                                                        alias="X-Admin-Token")) -> None:
    """
    管理接口（创建用户 / 列用户）的守卫。

    未配置 MJ_ADMIN_TOKEN 时**一律拒绝**而不是放行 ——
    "忘了配就放行"是典型的不安全默认值。
    """
    if not settings.admin_token:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail="未配置 MJ_ADMIN_TOKEN，管理接口已关闭")
    # 常量时间比较（防按字符逐位试探的时序侧信道）；用 bytes 比较避免非 ASCII 抛 TypeError。
    if not x_admin_token or not hmac.compare_digest(
            x_admin_token.encode("utf-8"), settings.admin_token.encode("utf-8")):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail="管理员令牌不正确")
