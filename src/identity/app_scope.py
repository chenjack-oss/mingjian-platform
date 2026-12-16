# -*- coding: utf-8 -*-
"""应用（接入方）凭证的 scope 目录与「路径 → scope」判定（D3-4，2026-12-16）。

## 为什么应用要有 scope

接入方（财务系统 / 工单机器人 / 报表服务）通常只需要「对话 / 文件 / 用量」能力里的
一部分；一把应用 Key 若与用户 Key 等权，等于把账号能做的事全给了第三方系统。
scope 是应用 Key 的**最小权限边界**：

  - 不配的 scope → 403（不是静默降级）；
  - 管理类接口（用户 / 组织 / 部门 / Prompt / 审计 / 运营看板）**永远不对应用凭证开放**
    （默认拒：未命中业务域的 /v1/* 一律 `__deny__`）；
  - 只豁免少量只读元信息接口（/v1/me、/v1/meta、/v1/tiers、/v1/models、/v1/kb/status）。

## scope 目录（4 个，可组合）

| scope | 覆盖 |
|-------|------|
| `chat` | 会话 CRUD、发消息（同步/流式）、重新生成/编辑重问、异步任务、反馈 |
| `files` | 上传文件、文件列表/下载/删除、产物下载 |
| `usage` | `/v1/usage`、`/v1/cost` 用量与成本查询 |
| `memory` | `/v1/memories` 长期记忆读取与删除 |

默认值 `chat,files,usage`（`memory` 默认不给——记忆里是用户个人长期偏好，属更敏感域）。
"""
from __future__ import annotations

from typing import Dict, Optional

SCOPE_CATALOG: Dict[str, str] = {
    "chat": "会话、发消息（同步/流式）、异步任务、反馈",
    "files": "文件上传/列表/下载/删除与产物下载",
    "usage": "用量与成本查询（/v1/usage、/v1/cost）",
    "memory": "长期记忆读取与删除（/v1/memories）",
}
ALL_SCOPES = tuple(SCOPE_CATALOG.keys())
DEFAULT_SCOPES = "chat,files,usage"

# 只读元信息：应用凭证可访问（用于自检身份 / 能力发现），不需要 scope
EXEMPT_PATHS = ("/v1/me", "/v1/meta", "/v1/tiers", "/v1/models", "/v1/kb/status")
DENY = "__deny__"


def required_scope(method: str, path: str) -> Optional[str]:
    """判定一次请求需要的 scope。

    返回：scope 名（chat/files/usage/memory）、None（豁免）、DENY（应用凭证不允许）。
    method 当前不参与判定（这些接口的读写都需要同一 scope）；保留参数是为了
    后续若需要拆分只读/写入 scope 时不必改调用方。
    """
    p = path or ""
    if p in EXEMPT_PATHS:
        return None
    if p.startswith("/v1/sessions"):
        # 会话下的文件上传/产物下载归 files，其余（会话 CRUD、消息、重生成）归 chat
        if "/files" in p or "/artifacts" in p:
            return "files"
        return "chat"
    if p.startswith("/v1/files"):
        return "files"
    if p.startswith("/v1/tasks") or p.startswith("/v1/messages"):
        return "chat"
    if p.startswith("/v1/usage") or p.startswith("/v1/cost"):
        return "usage"
    if p.startswith("/v1/memories"):
        return "memory"
    return DENY


def parse_scopes(scopes: str) -> set:
    return {s.strip() for s in (scopes or "").split(",") if s.strip()}


def normalize_scopes(scopes) -> str:
    """校验并规范化 scope 集合（字符串或列表；去重、按目录顺序；未知 scope 抛 ValueError）。"""
    if isinstance(scopes, str):
        raw = [s.strip() for s in scopes.split(",") if s.strip()]
    else:
        raw = [str(s).strip() for s in (scopes or []) if str(s).strip()]
    unknown = [s for s in raw if s not in SCOPE_CATALOG]
    if unknown:
        raise ValueError(
            f"未知 scope: {', '.join(unknown)}（可选: {', '.join(ALL_SCOPES)}）")
    picked = set(raw)
    return ",".join(s for s in ALL_SCOPES if s in picked)


def has_scope(scopes: str, need: Optional[str]) -> bool:
    if need is None or need == "":
        return True
    if need == DENY:
        return False
    return need in parse_scopes(scopes)
