# -*- coding: utf-8 -*-
"""长期记忆服务（服务层拆分第四刀）：用户可见、可删 —— 隐私合规底线。

从 `src/api/server.py` 迁出：列表（scope 过滤，limit 收敛 1~200）与删除
（仅 owner 可删；删到写 `memory_delete` 审计；删不到统一 404「记忆不存在或无权删除」）。
"""
from __future__ import annotations

from typing import Any, Dict

from src.db import repo
from src.governance import content as content_gate
from src.services.errors import NotFoundError


def list_memories(user_id: str, scope: str = "user", limit: int = 50) -> Dict[str, Any]:
    """列出当前用户的长期记忆（scope=user；组织级 scope=org 供多租户场景使用）。

    D8-9 补口：返回值过输出闸门（本地确定性规则）—— 脱敏（mask）改写返回文本；
    拦截（block）不删库、只以固定占位文案替代原文，并在单条上标 `safety` 摘要（不含原文）。
    """
    mems = repo.list_memories(user_id, scope=scope, limit=max(1, min(limit, 200)))
    out = []
    for m in mems:
        item = dict(m)
        res = content_gate.gate_sync(str(item.get("content") or ""), "output",
                                     user_id=user_id, session_id=str(item.get("id") or ""))
        if res.action == "block":
            item["content"] = content_gate.BLOCKED_MEMORY_TEXT
            item["safety"] = res.to_meta()
        elif res.action == "mask":
            item["content"] = res.text
            item["safety"] = res.to_meta()
        out.append(item)
    return {
        "user_id": user_id,
        "scope": scope,
        "count": len(out),
        "memories": out,
    }


def delete_memory(user_id: str, memory_id: str) -> Dict[str, Any]:
    """删除一条记忆（仅 owner）。删不到（不存在/非本人）统一 404，写 memory_delete 审计。"""
    ok = repo.delete_memory(user_id, memory_id)
    if not ok:
        raise NotFoundError("记忆不存在或无权删除")
    repo.add_audit(user_id, "memory_delete", target=memory_id)
    return {"status": "deleted", "memory_id": memory_id}
