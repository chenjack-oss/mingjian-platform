# -*- coding: utf-8 -*-
"""产物探针：记录本轮请求里 write_document 真正落盘的文件名。

为什么不用「扫目录 + mtime 10 分钟窗口」作为唯一依据：
  1. 同名产物加了 _v2 版本后缀后，上一轮的 report.md 仍在 600s 窗口内，
     第二轮会把新旧两版一起当成本轮产物返回，前端出现多余文件卡片；
  2. 同一会话 10 分钟内先后生成的不同文档会互相串轮，用户分不清哪份是本轮交付。

与 evidence_probe 同一套机制：ContextVar 里放**可变 list**，LangGraph/deepagents
子任务拿到的是 contextvars 快照，但 list 是同一个对象引用 —— 子任务 append，
父任务能读到。天然协程隔离，不会跨请求串台。

未 begin（脚本/单测直接调 write_document）时 add 静默跳过，_collect_artifacts
回退到原来的 mtime 扫描逻辑。
"""
from __future__ import annotations

from contextvars import ContextVar
from typing import Any, Dict, List, Optional

_STATE: ContextVar[Optional[List[Dict[str, Any]]]] = ContextVar("mj_artifact_probe", default=None)


def begin() -> None:
    """请求边界调用：为本轮请求建一个空的产物列表。"""
    _STATE.set([])


def add(name: str, size: int) -> None:
    st = _STATE.get()
    if st is None or not name:
        return
    for it in st:
        if it.get("name") == name:
            it["size"] = int(size or 0)
            return
    st.append({"name": str(name), "size": int(size or 0)})


def last() -> Optional[List[Dict[str, Any]]]:
    return _STATE.get()


def reset() -> None:
    _STATE.set(None)
