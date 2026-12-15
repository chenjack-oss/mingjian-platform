# -*- coding: utf-8 -*-
"""知识库证据探针：把 kb 工具返回的来源/置信度带回到请求边界。

⚠️ 为什么用「ContextVar 里放一个可变 dict」而不是直接 set 整个值：
    LangGraph / deepagents 执行工具与子智能体时会创建子任务（Task），子任务
    拿到的是 contextvars 的快照 —— 在子任务里 `set()` 一个新值**不会**传回父任务
    （这也是为什么早期 agentic_rag.set_probe 在 rag 档拿不到 evidence 的原因）。
    而快照里的可变 dict 仍然是同一个对象引用：父任务 begin() 建好 dict，
    子任务里 update 它，父任务读到的就是最新内容。天然协程隔离、无跨请求串台。
"""
from __future__ import annotations

from contextvars import ContextVar
from typing import Any, Dict, Optional

_STATE: ContextVar[Optional[Dict[str, Any]]] = ContextVar("mj_kb_evidence", default=None)


def begin() -> None:
    """请求边界调用：为本轮请求建一个空的证据容器。"""
    _STATE.set({})


def set_evidence(data: Dict[str, Any]) -> None:
    st = _STATE.get()
    if st is None:
        # 没有 begin（脚本/测试直接调工具）时也尽量不丢：建一个
        _STATE.set(dict(data))
        return
    st.clear()
    st.update(data)


def last() -> Optional[Dict[str, Any]]:
    st = _STATE.get()
    return st if st else None


def reset() -> None:
    _STATE.set(None)
