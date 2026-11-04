# -*- coding: utf-8 -*-
"""图状态探测：**能不能续，必须由状态本身回答，不能靠猜。**

## 为什么单独的探测层

"任务停在 running 之后被标成 stalled" 只说明**执行者没了**，
不说明**图状态还能接着跑**。这两件事必须分开判断，否则会出现三种假恢复：

1. 图其实已经跑到 END（`next` 为空），续跑拿到空结果，用户看到一条空回答；
2. 图压根没有 checkpoint（内存兜底重启过 / 首轮就挂了），`astream(None)` 直接抛错；
3. **图停在 `interrupt()` 上** —— 这一条最危险：`astream(None)` 会把 interrupt 节点
   重跑一遍，再次触发中断，形成**无限循环**（每轮都"续跑成功"但零进展）。
   必须能识别"这类 checkpoint 需要 `Command(resume=...)` 而不是 `None`"。

## 为什么不用 tasks.checkpoint_id 判断

`tasks.checkpoint_id` 是"上次中断时记下来的那个点"，可能是几轮之前的；
而 `aget_state()` 读的是**当前线程上最后一个** checkpoint —— 这才是真正能续的位置。
两者不一致时以 `aget_state` 为准，并把差异写进诊断信息（不静默）。
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from src.observe.logging_setup import get_logger

logger = get_logger(__name__)

# 主图（deepagents ReAct）的 state 一定有 messages 这个键；
# 编排图（orchestrator）的 state 是 query/plan/complexity，没有 messages。
# 用它区分"这个 thread 上的 checkpoint 到底属于哪张图"。
_MAIN_GRAPH_KEY = "messages"


@dataclass
class ResumeState:
    """一次状态探测的结果。字段全部可序列化，可直接进 API 响应或日志。"""

    resumable: bool
    reason: str = ""
    next_nodes: List[str] = field(default_factory=list)
    checkpoint_id: str = ""
    message_count: int = 0
    generated_text: str = ""
    write_tools: List[str] = field(default_factory=list)
    created_at: str = ""
    # 卡在 interrupt() 上：需要 Command(resume=...) 而不是 astream(None)
    pending_interrupt: bool = False
    interrupt_payload: Optional[Dict[str, Any]] = None
    # checkpoint 不属于主图（线程被编排图占用过）—— 不能拿主图去续
    wrong_graph: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "resumable": self.resumable,
            "reason": self.reason,
            "next_nodes": self.next_nodes,
            "checkpoint_id": self.checkpoint_id,
            "message_count": self.message_count,
            # 正文可能很长，只给前 200 字，避免日志被打爆
            "generated_preview": self.generated_text[:200],
            "generated_chars": len(self.generated_text or ""),
            "write_tools": self.write_tools,
            "created_at": self.created_at,
            "pending_interrupt": self.pending_interrupt,
            "interrupt_payload": self.interrupt_payload,
            "wrong_graph": self.wrong_graph,
        }


def _config(thread_id: str) -> Dict[str, Any]:
    return {"configurable": {"thread_id": thread_id}}


async def _snapshot(tier: str, thread_id: str, effort: str = "",
                    provider: Any = None):
    """拿到编译后的图并读快照。图对象在 `core._graphs` 里缓存，重复调用无装配成本。"""
    from src.agent import core

    graph = await core.get_graph(tier, effort, provider)
    return graph, await graph.aget_state(_config(thread_id))


def _content_of(m: Any) -> str:
    c = getattr(m, "content", "") or ""
    if isinstance(c, list):
        return "".join(p.get("text", "") for p in c
                       if isinstance(p, dict) and p.get("type") == "text")
    return c


def _extract_text(snap: Any) -> Tuple[str, int]:
    """从快照里取 (已生成的答案正文, 消息总数)。

    🔴 只认**没有 tool_calls 的最后一条 AIMessage**。
    带 tool_calls 的那条是"我将：1. 检索…"这类中间自白，把它当答案会污染前端
    （这正是 `core.run_agent` 里 final_text 只保留最后一条消息的原因）。
    若所有 AI 消息都带工具调用，说明还没进入产出答案的阶段，返回空串。
    """
    msgs = (getattr(snap, "values", None) or {}).get(_MAIN_GRAPH_KEY) or []
    text = ""
    for m in reversed(msgs):
        if type(m).__name__ not in ("AIMessage", "AIMessageChunk"):
            continue
        if getattr(m, "tool_calls", None):
            continue
        text = _content_of(m)
        break
    return text, len(msgs)


def _write_tools_in_trace(snap: Any, write_tools: Optional[set] = None) -> List[str]:
    """扫轨迹里的写工具调用。

    来源是 `messages` 里 AIMessage 的 tool_calls —— 这是唯一能反映"已经执行过什么"的
    持久记录（`tasks.result` 只在任务成功后才写，中断时为空）。
    """
    if write_tools is None:
        from src.resume.guard import WRITE_TOOLS
        write_tools = WRITE_TOOLS
    hits: List[str] = []
    for m in ((getattr(snap, "values", None) or {}).get(_MAIN_GRAPH_KEY) or []):
        for tc in (getattr(m, "tool_calls", None) or []):
            name = tc.get("name") or ""
            if name in write_tools and name not in hits:
                hits.append(name)
    return hits


def _interrupts_of(snap: Any) -> List[Any]:
    """收集 pending interrupts。

    LangGraph 把 Interrupt 挂在 `snapshot.tasks[*].interrupts` 上（新版），
    老版本可能在 `__interrupt__` 里。两种都探，找不到就当没有。
    """
    out: List[Any] = []
    for t in (getattr(snap, "tasks", None) or ()):
        for it in (getattr(t, "interrupts", None) or ()):
            out.append(it)
    if not out:
        for it in ((getattr(snap, "values", None) or {}).get("__interrupt__") or ()):
            out.append(it)
    return out


async def describe_state(tier: str, thread_id: str, effort: str = "",
                         provider: Any = None) -> ResumeState:
    """完整探测：能不能续 + 为什么 + 续到哪 + 已经生成了多少。"""
    try:
        _graph, snap = await _snapshot(tier, thread_id, effort, provider)
    except Exception as e:                        # noqa: BLE001
        return ResumeState(resumable=False,
                           reason=f"读取图状态失败: {type(e).__name__}: {e}")

    if snap is None:
        return ResumeState(resumable=False, reason="该线程没有任何 checkpoint")

    values = getattr(snap, "values", None) or {}
    next_nodes = list(getattr(snap, "next", ()) or ())
    cfg = (getattr(snap, "config", None) or {}).get("configurable") or {}
    text, n_msg = _extract_text(snap)
    created = getattr(snap, "created_at", None)
    created_s = created.isoformat() if isinstance(created, dt.datetime) else str(created or "")

    inters = _interrupts_of(snap)
    payload: Optional[Dict[str, Any]] = None
    if inters:
        v = getattr(inters[0], "value", inters[0])
        payload = v if isinstance(v, dict) else {"raw": str(v)}

    base: Dict[str, Any] = dict(
        checkpoint_id=cfg.get("checkpoint_id", ""),
        message_count=n_msg,
        generated_text=text,
        write_tools=_write_tools_in_trace(snap),
        created_at=created_s,
        next_nodes=next_nodes,
        interrupt_payload=payload,
    )

    # 🔴 防线一：线程上的 checkpoint 不是主图的（state 里没有 messages）。
    # 拿主图去续一个编排图的 checkpoint，行为和结果都不可预期。
    wrong_graph = bool(next_nodes) and (_MAIN_GRAPH_KEY not in values) and not inters
    if wrong_graph:
        return ResumeState(resumable=False, wrong_graph=True,
                           reason="checkpoint 不属于主图（state 无 messages），拒绝续跑",
                           **base)

    if not next_nodes:
        # 图已到 END：不是"失败"，是"已经跑完了但任务表没来得及写 success"
        return ResumeState(resumable=False, reason="图已执行到 END（next 为空）", **base)

    # 🔴 防线二：停在 interrupt 上。astream(None) 会重跑该节点 → 再次中断 → 死循环。
    if inters:
        return ResumeState(resumable=False, pending_interrupt=True,
                           reason=("停在 interrupt 等待人工输入，"
                                   "需 Command(resume=...) 而不是 astream(None)"),
                           **base)

    return ResumeState(resumable=True, reason="存在待执行节点", **base)


async def can_resume(tier: str, thread_id: str, effort: str = "",
                     provider: Any = None) -> Tuple[bool, ResumeState]:
    st = await describe_state(tier, thread_id, effort, provider)
    return st.resumable, st


def already_generated_text(st: ResumeState) -> str:
    """续跑前已经流给用户看过的文本。

    🔴 为什么需要它：续跑时模型只产出**后半段**，不把前半段接上，
    前端拿到的就是半截答案（125s 的调研任务断了之后尤其明显）。
    """
    return st.generated_text or ""


def write_tools_in_trace(snap: Any, write_tools: Optional[set] = None) -> List[str]:
    """对外暴露的别名（`__init__` 导出用）。"""
    return _write_tools_in_trace(snap, write_tools)
