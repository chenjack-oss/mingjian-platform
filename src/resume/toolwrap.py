# -*- coding: utf-8 -*-
"""工具幂等包装器：给工具包一层 exactly-once，不改 deepagents 源码。

## 为什么包在「工具对象」这一层

工具执行发生在 deepagents 的 tool 节点内部，而我们不碰 deepagents 源码。
唯一能稳定拦截「工具即将执行、知道工具名和参数」的时机，就是工具对象本身。
给每个 StructuredTool 包一层幂等 coroutine，图在哪一层重放、重跑哪个节点，
工具层的副作用都天然幂等。

## 覆盖范围与边界

- 内置工具（@tool 装饰的 StructuredTool）：全部可包。
- MCP 工具（StructuredTool.from_function）：全部可包。
- 子智能体（subagent）持有的工具：**不在本包装范围**。子智能体是 deepagents
  内部创建的嵌套图，其工具由 deepagents 装配，我们拿不到那个工具对象。
  子智能体的副作用幂等需要另一条路径（子智能体层或下游层），当前不覆盖，
  但要**如实标注**，不能假装全覆盖。

## 与 guard.WRITE_TOOLS 黑名单的关系

幂等层与黑名单是**两层配合**：
- 幂等层消除「图重放导致的重复执行」（确定性场景，占绝大多数）；
- 黑名单兜底「进程在副作用与落表之间的极端 kill」（不确定场景，只有写工具才有）。
两者不冲突：写工具既进幂等层（防 superstep 重放重复建单），又进黑名单
（防「执行了但没落表」的极端窗口），双保险。

## 环境变量开关

MJ_TOOL_IDEMPOTENCY：0=关闭（**默认**），1=启用。
🔴 为什么默认关闭：2026-11-03 服务器端到端实测发现——`StructuredTool.from_function(func=...)`
重建的包装工具，在 celery fork 子进程里会被 langchain 一次 `ainvoke` 触发**两次** `_idem_sync`
（「双重执行」），导致 claim 竞争 + `_wait_then_read` 超时 + 任务失败。本地（无 fork）不复现，
只有 celery worker 复现。根因未修复前**默认关**，避免所有 worker 工具调用被误伤。
修复方向见 README「已知边界」。
"""
from __future__ import annotations

import os
from typing import Any, Dict, List

from langchain_core.tools import StructuredTool

from src import context
from src.observe.logging_setup import get_logger
from src.resume import idempotency

logger = get_logger(__name__)


def enabled() -> bool:
    return os.getenv("MJ_TOOL_IDEMPOTENCY", "0") != "0"


def _thread_id() -> str:
    # 工具执行时，ContextVar 已在 send_message / resume._execute 的 bind() 作用域内，
    # 能读到正确 thread_id。读不到时退回 session_id，再退回空串（幂等层退化为全局限流，
    # 不会误判跨用户重复）。
    return (context.get_thread_id() or context.get_session_id() or "")


def _is_coroutine(fn) -> bool:
    import inspect
    return inspect.iscoroutinefunction(fn)


# ---------------------------------------------------------------------------
# 测试钩子（仅端到端验证用，生产默认关闭）
#
# exactly-once 最难端到端验证的点：要制造「工具已执行、节点未返回」的亚秒级 kill 窗口。
# 这个窗口本质是「commit 落 done 之后、工具节点 return 之前」的空档——随机 kill 几乎
# 不可能命中。解法：加一个环境变量控制的「commit 后延迟」，把窗口从亚秒级放大到
# 可控的 N 秒，验证脚本在窗口内 kill worker，就能确定性命中。
#
# 为什么放 commit 之后而不是之前：
#   - commit 后 = 幂等键已是 done，恢复时 lookup_done 命中 → 返回缓存 → 副作用不重复
#     （这是 exactly-once 的「自动去重」主路径，最值得验证）；
#   - commit 前 = 幂等键还是 running，恢复时写工具转人工、只读工具重跑
#     （这是「兜底」路径，语义不同，单测已覆盖）。
# ---------------------------------------------------------------------------
def _window_sec() -> float:
    try:
        return float((os.getenv("MJ_IDEM_TEST_WINDOW_SEC", "") or "").strip() or 0)
    except ValueError:
        return 0.0


async def _delay_async() -> None:
    sec = _window_sec()
    if sec > 0:
        import asyncio
        logger.info(f"[idempotency] 测试钩子：commit 后延迟 {sec}s（制造「已执行未返回」窗口）")
        await asyncio.sleep(sec)


def _delay_sync() -> None:
    sec = _window_sec()
    if sec > 0:
        import time
        logger.info(f"[idempotency] 测试钩子：commit 后延迟 {sec}s（制造「已执行未返回」窗口）")
        time.sleep(sec)


def wrap_tool(tool: StructuredTool) -> StructuredTool:
    """给单个 StructuredTool 包一层幂等，返回**新的**同名工具。

    包装只改变「执行」这一步（执行前查表去重、执行后落表），
    不改 name / description / args_schema，对 deepagents 完全透明。
    """
    if not enabled():
        return tool

    name = getattr(tool, "name", "")
    if not name:
        return tool

    # 取原工具的执行体：优先 coroutine（MCP/async 工具），否则 func（同步 @tool）。
    original = getattr(tool, "coroutine", None) or getattr(tool, "func", None)
    if original is None:
        # 拿不到执行体的工具（罕见：返回 tool 对象的 function 已内联），原样返回
        logger.warning(f"[idempotency] 工具 {name} 无 coroutine/func，跳过幂等包装")
        return tool

    is_async = _is_coroutine(original)

    async def _idem_async(**kwargs) -> Any:
        tid = _thread_id()
        call_id = idempotency.make_call_id(tid, name, kwargs)
        cached = idempotency.lookup_done(call_id)
        if cached is not None:
            logger.info(f"[idempotency] 命中已执行调用 tool={name} thread={tid}")
            return cached

        # 写工具若残留 running（上次「执行了但没落表」），不放行，抛给 guard 层
        if idempotency.is_write_tool(name):
            st = idempotency.lookup_status(call_id)
            if st == "running":
                raise RuntimeError(
                    f"写工具 {name} 存在未完成的重复调用（可能已产生副作用），"
                    f"已中止自动续跑，请人工确认")
            if not idempotency.claim(call_id, tid, name, kwargs):
                # 被别人抢占：等对方落结果（小概率并发竞争，直接读回）
                logger.info(f"[idempotency] 写工具 {name} 被并发抢占，等待其完成")
                return await _wait_then_read(call_id)
            try:
                result = await original(**kwargs)
                idempotency.commit(call_id, result)
                await _delay_async()
                return result
            except Exception:
                idempotency.rollback(call_id)
                raise

        # 只读工具：先占位（抢到才执行），失败回滚
        if not idempotency.claim(call_id, tid, name, kwargs):
            return await _wait_then_read(call_id)
        try:
            result = await original(**kwargs)
            idempotency.commit(call_id, result)
            await _delay_async()
            return result
        except Exception:
            idempotency.rollback(call_id)
            raise

    def _idem_sync(**kwargs) -> Any:
        # 同步工具：逻辑与 async 版完全一致，只是同步执行 + 同步落表。
        # 🔴 不能 asyncio.run(_idem_async)：original 是同步函数，await 会 TypeError。
        tid = _thread_id()
        call_id = idempotency.make_call_id(tid, name, kwargs)
        cached = idempotency.lookup_done(call_id)
        if cached is not None:
            logger.info(f"[idempotency] 命中已执行调用 tool={name} thread={tid}")
            return cached

        if idempotency.is_write_tool(name):
            st = idempotency.lookup_status(call_id)
            if st == "running":
                raise RuntimeError(
                    f"写工具 {name} 存在未完成的重复调用（可能已产生副作用），"
                    f"已中止自动续跑，请人工确认")
            if not idempotency.claim(call_id, tid, name, kwargs):
                return _wait_then_read_sync(call_id)
            try:
                result = original(**kwargs)
                idempotency.commit(call_id, result)
                _delay_sync()
                return result
            except Exception:
                idempotency.rollback(call_id)
                raise

        if not idempotency.claim(call_id, tid, name, kwargs):
            return _wait_then_read_sync(call_id)
        try:
            result = original(**kwargs)
            idempotency.commit(call_id, result)
            _delay_sync()
            return result
        except Exception:
            idempotency.rollback(call_id)
            raise

    # 重建同名工具：args_schema 沿用原工具，deepagents 看到的签名不变
    args_schema = getattr(tool, "args_schema", None)
    description = getattr(tool, "description", "") or ""

    if is_async:
        return StructuredTool.from_function(
            coroutine=_idem_async, name=name, description=description,
            args_schema=args_schema,
        )
    return StructuredTool.from_function(
        func=_idem_sync, name=name, description=description,
        args_schema=args_schema,
    )


async def _wait_then_read(call_id: str, timeout: float = 120.0) -> Any:
    """并发竞争里没抢到占位的一方：轮询等对方落 done 结果，超时则如实报错。

    🔴 超时为什么是 120s 而不是 10s：
    2026-11-03 服务器端到端验证实测踩到——模型对「检索新闻」会**并发发两个相同
    args 的 internet_search**，call_id 相同：第一个 claim 成功进入执行（豆包 HTTP
    约 15s），第二个 claim 主键冲突 → 走这里等第一个完成。原超时 10s < 工具实际
    执行时间 15s，第二个 10s 超时抛 RuntimeError → **整个任务失败**（本来应是
    「复用第一个结果」）。所以超时必须大于工具最长执行时间（检索 15s + MCP 20s
    + 钩子窗口 20s），取 120s 留足余量。
    """
    import asyncio
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        r = idempotency.lookup_done(call_id)
        if r is not None:
            return r
        await asyncio.sleep(0.1)
    raise RuntimeError(
        f"并发调用未在 {timeout}s 内完成（幂等键 {call_id}），请重试")


def _wait_then_read_sync(call_id: str, timeout: float = 120.0) -> Any:
    """同步版等待（供同步工具路径使用，避免在可能已有事件循环的线程里跑 asyncio）。

    超时理由同 _wait_then_read（120s 覆盖工具执行 + 钩子窗口，防误杀并发相同调用）。
    """
    import time
    deadline = time.time() + timeout
    while time.time() < deadline:
        r = idempotency.lookup_done(call_id)
        if r is not None:
            return r
        time.sleep(0.1)
    raise RuntimeError(
        f"并发调用未在 {timeout}s 内完成（幂等键 {call_id}），请重试")


def wrap_tools(tools: List[Any]) -> List[Any]:
    """批量包装。非 StructuredTool 的对象原样透传（不误伤、不静默丢工具）。"""
    out: List[Any] = []
    for t in tools:
        if isinstance(t, StructuredTool):
            out.append(wrap_tool(t))
        else:
            out.append(t)
    return out
