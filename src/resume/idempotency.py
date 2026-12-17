# -*- coding: utf-8 -*-
"""工具调用幂等层（exactly-once 的落点）。

## 它解决什么（对应 README「已知限制」第 1 条）

LangGraph 的 checkpoint 只在 **superstep 边界**落盘。工具执行发生在 superstep
**内部**。若 kill 发生在「工具已执行、tool 节点还没返回、superstep 还没落盘」之间，
恢复时 checkpoint 里**没有**这条 tool_call 的记录，图会从上一个 superstep 重跑，
同一个工具被再次执行 —— 副作用翻倍。

幂等键：``call_id = hash(thread_id, tool_name, 归一化 args)`` 落表。
工具执行前查表，命中则返回**第一次的结果**，不重复执行；未命中则执行后落表。

## 为什么幂等键不包含 superstep

README 里写的 `hash(thread, superstep, tool, args)` 含 superstep，看似更精确，
实则**错误**：superstep 号在「工具已执行但 superstep 没落盘」的窗口里，恢复后
**会重算成同一个值**（图从上一个 checkpoint 重跑，superstep 从那里继续编号），
所以含 superstep 的幂等键和「不含 superstep」在重复场景下**行为一致**，却额外
引入一个拿不到的值（工具执行时读不到当前 superstep 号）。

真正的区分维度是 **args**：同一轮对话里模型对同一个工具、用不同 args 调两次是
合法需求（先查订单 A 再查订单 B），必须放行；只有「同工具 + 同 args」才是重复。
含 superstep 反而会把「跨 superstep 的合法重复调用」误判成重复。

## 为什么用两阶段（running → done）

直接「执行完再 INSERT」有个窗口：kill 发生在「执行了副作用、还没 INSERT」之间，
下次恢复查不到记录，仍会重跑。所以改成：

    1. 执行前先 INSERT 占位（status=running）—— 抢到才算「这一次归我执行」；
    2. 执行成功后 UPDATE 成 done 并写 result。

这样「执行了但没写 result」的窗口里，下次看到的是 running 而非无记录。

## running 残留怎么处理

工具执行失败（抛异常）时，把占位 DELETE 掉（回滚），下次恢复可以重试。
工具执行成功但进程在「UPDATE done」之前被 kill 时，残留一条 running ——
这是**无法消除**的极端窗口（副作用已经发生，但我们不知道它发生了）。
对只读工具：running 视为「未完成」，放行重跑（重查一次无害）。
对写工具：running 视为「可能已执行」，**不放行**，交给 guard 层转人工。

## 为什么只对「可重放判定」负责，不对「副作用本身」负责

exactly-once 的完整语义需要下游也支持幂等（例如 create_ticket 带幂等键传给
工单系统）。下游不支持时，工具级幂等键能做的是**收敛**重复的窗口（把「图重放
导致的重复」消除掉），而「进程在副作用与落表之间的亚毫秒级 kill」这种极端窗口，
只能靠写工具的人工确认兜底（guard.WRITE_TOOLS 黑名单）。两层配合，缺一不可。
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import uuid
from typing import Any, Dict, Optional, Tuple

import sqlalchemy as sa

from src.db import engine as db
from src.observe.logging_setup import get_logger
from src.resume.guard import WRITE_TOOLS

logger = get_logger(__name__)

# 独立 MetaData：与主库命名空间分开，create_all 时不会和既有表混在一起
_meta = sa.MetaData()

tool_invocations = sa.Table(
    "tool_invocations", _meta,
    sa.Column("call_id", sa.String(64), primary_key=True),
    sa.Column("thread_id", sa.String(64), nullable=False, index=True),
    sa.Column("tool_name", sa.String(128), nullable=False, index=True),
    sa.Column("args_json", sa.Text, nullable=False, default=""),
    # status：running（占位，尚未写结果）/ done（已执行并落结果）
    sa.Column("status", sa.String(16), nullable=False, default="running"),
    sa.Column("result_json", sa.Text, nullable=True),
    sa.Column("created_at", sa.DateTime(timezone=True),
              server_default=sa.func.now(), nullable=False),
    sa.Column("updated_at", sa.DateTime(timezone=True),
              server_default=sa.func.now(), nullable=False),
)

_ensured_engine = None


def ensure() -> None:
    """建表（幂等）。worker 与 API 进程都要各自调一次。

    缓存的是「已建表的 engine 实例」而不是一个布尔值：测试/重载会切换 DB URL
    并重建 engine，布尔缓存会让新库漏建表（跨测试幂等表不存在/串库，2026-12-17 实测踩到）。
    """
    global _ensured_engine
    eng = db.get_engine()
    if _ensured_engine is eng:
        return
    tool_invocations.create(eng, checkfirst=True)
    _ensured_engine = eng


def _canonical_args(args: Dict[str, Any]) -> str:
    """把工具参数归一化成稳定字符串，用于幂等键。

    必须排序 + 默认 JSON：dict 键顺序、浮点表示、嵌套结构都要收敛成唯一形式，
    否则「同一个调用」因为 args 的键序不同就被算成两个不同幂等键。
    """
    def _norm(v: Any) -> Any:
        if isinstance(v, dict):
            return {k: _norm(val) for k, val in sorted(v.items())}
        if isinstance(v, (list, tuple)):
            return [_norm(x) for x in v]
        return v

    return json.dumps(_norm(args or {}), ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"))


def make_call_id(thread_id: str, tool_name: str, args: Dict[str, Any]) -> str:
    """幂等键 = sha256(thread_id | tool_name | 归一化 args) 前 32 位。"""
    raw = f"{thread_id}|{tool_name}|{_canonical_args(args)}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def _serialize(result: Any) -> str:
    """工具返回值可能是 dict / str / list / pydantic 对象，统一转成可落库的 JSON 字符串。"""
    try:
        return json.dumps(result, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return json.dumps({"__unserializable__": str(result)}, ensure_ascii=False)


def _deserialize(s: Optional[str]) -> Any:
    if not s:
        return None
    try:
        return json.loads(s)
    except (TypeError, ValueError):
        return s


def is_write_tool(tool_name: str) -> bool:
    return tool_name in WRITE_TOOLS


def lookup_done(call_id: str) -> Optional[Any]:
    """查已完成的调用。命中返回第一次的结果，未命中返回 None。"""
    ensure()
    stmt = (sa.select(tool_invocations.c.result_json)
            .where(sa.and_(tool_invocations.c.call_id == call_id,
                           tool_invocations.c.status == "done")))
    with db.get_engine().connect() as conn:
        v = conn.execute(stmt).scalar()
    return _deserialize(v) if v is not None else None


def lookup_status(call_id: str) -> Optional[str]:
    """查某调用当前状态（None=无记录 / running / done）。"""
    ensure()
    stmt = (sa.select(tool_invocations.c.status)
            .where(tool_invocations.c.call_id == call_id))
    with db.get_engine().connect() as conn:
        return conn.execute(stmt).scalar()


def claim(call_id: str, thread_id: str, tool_name: str,
          args: Dict[str, Any]) -> bool:
    """执行前占位。返回 True 表示「这一次归我执行」，False 表示已被别人抢占。

    🔴 为什么是「抢到才执行」而不是「查无则执行」：
    若两个并发恢复同时跑同一个 call_id，都「查无记录 → 都执行 → 都 INSERT」，
    第二次 INSERT 会因主键冲突报错，但副作用已经发生了两次。改成占位抢占，
    只有一个 INSERT 能成功（rowcount==1），另一个拿 False 直接放弃执行。
    """
    ensure()
    ins = tool_invocations.insert().values(
        call_id=call_id, thread_id=thread_id, tool_name=tool_name,
        args_json=_canonical_args(args), status="running",
        created_at=dt.datetime.now(dt.timezone.utc),
        updated_at=dt.datetime.now(dt.timezone.utc),
    )
    try:
        res = db.execute(ins)
        got = int(getattr(res, "rowcount", 0) or 0) == 1
    except Exception as _e:        # noqa: BLE001 主键冲突 = 已被抢占，属正常竞争
        got = False
    return got


def commit(call_id: str, result: Any) -> None:
    """执行成功后写结果，状态 running → done。"""
    ensure()
    stmt = (tool_invocations.update()
            .where(tool_invocations.c.call_id == call_id)
            .values(status="done", result_json=_serialize(result),
                    updated_at=dt.datetime.now(dt.timezone.utc)))
    db.execute(stmt)


def rollback(call_id: str) -> None:
    """执行失败时删除占位，下次恢复可重试。"""
    ensure()
    db.execute(tool_invocations.delete()
               .where(sa.and_(tool_invocations.c.call_id == call_id,
                              tool_invocations.c.status == "running")))


def stats(thread_id: str = "") -> Dict[str, int]:
    """幂等层命中统计（只读，供观测「重复被拦截了几次」）。"""
    ensure()
    out: Dict[str, int] = {"done": 0, "running": 0}
    stmt = sa.select(tool_invocations.c.status)
    if thread_id:
        stmt = stmt.where(tool_invocations.c.thread_id == thread_id)
    with db.get_engine().connect() as conn:
        for row in conn.execute(stmt):
            s = row[0]
            out[s] = out.get(s, 0) + 1
    return out
