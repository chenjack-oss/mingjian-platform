# -*- coding: utf-8 -*-
"""租户（组织）上下文解析 —— 多租户配额 P7。

多租户在本项目里是「叠加式」的：个人工作区与组织（租户）工作区并存。
一次请求属于哪个租户，不由客户端自称，而是由请求头 `X-Org-Id` 声明 +
服务端校验「当前用户是该组织成员」后确定：

  - 不带 `X-Org-Id`：个人工作区。只受个人每日配额约束，消耗不进任何组织共享池。
  - 带 `X-Org-Id` 且是成员：租户上下文。同时受「个人配额 + 组织共享池」两层约束，
    本次请求的 usage 记账自动归属该组织（org_id）。
  - 带 `X-Org-Id` 但不是成员 / 组织不存在：403。与组织接口口径一致 ——
    不区分「不存在」和「无权」，避免被拿来枚举组织 id。

为什么用请求头而不是在 users 表挂一个 org_id：
  一个人可以同时在多个组织（雇主 + 外部顾问），"此刻在哪个租户下干活"是请求级
  选择，不是用户属性；写死一个 org_id 等于假设一人只能属于一个组织。

为什么 `tenant_scope` 必须是 async generator 依赖：
  同步依赖会被 FastAPI 丢到线程池执行，ContextVar 在线程池 worker 里 set 不会
  回流到请求所在的事件循环上下文，后续 repo.add_usage 就读不到租户；
  async 依赖与端点共享同一上下文，且 yield 之后 finally 能复位，不串请求。
"""
from __future__ import annotations

from typing import Any, Dict, Optional

from fastapi import Depends, Header, HTTPException, status

from src import context
from src.db import repo
from src.identity import auth


def resolve_tenant(user_id: str, org_header: Optional[str],
                   app_org_id: str = "") -> Dict[str, Any]:
    """解析并校验租户上下文（纯函数，便于单测）。

    返回 {"org_id": ""|str, "role": ""|str, "org": None|dict}。
    非成员/组织不存在统一抛 HTTPException 403（不区分，避免枚举组织 id）。

    优先级（D3-4）：显式 X-Org-Id 头（校验成员）> 应用绑定的归属组织（admin 配置
    的信任关系，自动进入该租户上下文，usage.org_id 计组织共享池）> 个人工作区。
    """
    org_id = (org_header or "").strip()
    if not org_id and (app_org_id or "").strip():
        app_org = repo.get_org_row(app_org_id.strip())
        # 2027-01-01（第五十八轮）读侧防御：绑定组织的应用只有 owner 仍是组织成员
        # 才自动进入该租户上下文；历史脏绑定（owner 已离组织）静默回落个人工作区，
        # 不再消耗组织共享池/记组织账本。
        if app_org is not None and repo.get_membership(
                app_org["id"], user_id) is not None:
            return {"org_id": app_org["id"], "role": "app", "org": app_org}
    if not org_id:
        return {"org_id": "", "role": "", "org": None}
    if len(org_id) > 64:
        # 合法组织 id 形如 o_xxx；超长直接拒，不必查库
        raise HTTPException(status.HTTP_403_FORBIDDEN,
                            "无权使用该组织租户上下文（非组织成员）")
    membership = repo.get_membership(org_id, user_id)
    if membership is None:
        raise HTTPException(status.HTTP_403_FORBIDDEN,
                            "无权使用该组织租户上下文（非组织成员）")
    org = repo.get_org_row(org_id)
    if org is None:       # 有成员行却无组织行（理论上 FK 保证不会发生），同样按无权处理
        raise HTTPException(status.HTTP_403_FORBIDDEN,
                            "无权使用该组织租户上下文（非组织成员）")
    return {"org_id": org_id,
            "role": membership.get("role") or "member",
            "org": org}


async def tenant_scope(
    user: Dict[str, Any] = Depends(auth.current_user),
    x_org_id: Optional[str] = Header(default=None, alias="X-Org-Id"),
):
    """FastAPI 依赖：解析租户 + 把 org_id / app_id 绑到请求级 ContextVar（响应结束复位）。

    端点里拿到的是 `{"org_id", "role", "org"}`；下游（service/stream）不需要
    改签名 —— repo.add_usage 会从 ContextVar 读取 org_id / app_id 完成归属记账。
    应用 Key 请求（user["_app"]）：绑定 app_id（用量归属应用账本），若应用绑定了
    归属组织且未显式传 X-Org-Id，则自动进入该组织租户上下文（计组织共享池）。
    """
    app = user.get("_app") if isinstance(user, dict) else None
    app_org = (app or {}).get("org_id") or ""
    tenant = resolve_tenant(user["id"], x_org_id, app_org)
    app_id = (app or {}).get("id") or ""
    with context.bind(org_id=tenant["org_id"], app_id=app_id):
        yield tenant
