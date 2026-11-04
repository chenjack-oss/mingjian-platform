# -*- coding: utf-8 -*-
"""续跑记录与租约（旁路新增表，**不动原有 tasks 表结构**）。

## 为什么不给 tasks 加 resume_count 字段

加列要改 `src/db/engine.py` 的表定义 —— 那是原文件。而且 `_migrate_add_column_if_missing`
那套迁移是为业务字段设计的，不该为了一个旁路能力再插一条。

这里用**独立表** `resume_attempts` 记每一次尝试：
- 不改原表，零迁移风险；
- 尝试历史可查（"这个任务被救了几次、每次结果如何"），比一个计数字段信息量大；
- 将来要做"续跑成功率"统计，数据天然存在。

## 为什么单机也要 CAS

看起来一把 `threading.Lock` 就够，实际上不够：
本平台的 eager 路径用 `asyncio.to_thread` 换线程换事件循环，Celery 路径是独立进程 ——
进程内锁跨不了这两者。而 `UPDATE ... WHERE status='stalled'` 看影响行数，
在 SQLite 和 Postgres 上语义一致，将来上多实例不用重写。
"""
from __future__ import annotations

import datetime as dt
import uuid
from typing import Any, Dict, List, Optional

import sqlalchemy as sa

from src.db import engine as db
from src.db.engine import tasks
from src.observe.logging_setup import get_logger

logger = get_logger(__name__)

# 独立 MetaData：与原库命名空间分开，避免误伤 create_all 的既有表
_meta = sa.MetaData()

resume_attempts = sa.Table(
    "resume_attempts", _meta,
    sa.Column("id", sa.String(64), primary_key=True),
    sa.Column("task_id", sa.String(64), nullable=False, index=True),
    sa.Column("attempt", sa.Integer, nullable=False, default=1),
    sa.Column("outcome", sa.String(32), nullable=False, default="started"),
    # started / success / failed / skipped
    sa.Column("detail", sa.Text, nullable=True),
    sa.Column("created_at", sa.DateTime(timezone=True),
              server_default=sa.func.now(), nullable=False),
)

_ensured = False


def ensure() -> None:
    """建表（幂等）。必须在用之前调一次 —— worker 与 API 进程都要各自调。"""
    global _ensured
    if _ensured:
        return
    resume_attempts.create(db.get_engine(), checkfirst=True)
    _ensured = True


def count(task_id: str) -> int:
    """当前已续跑次数。

    🔴 权威来源是 `tasks.retry_count`，不是 `resume_attempts` 的行数。
    原因：抢租约时 `retry_count` 是**原子自增**的（见 try_lease），
    而 attempts 表是事后记录 —— 两者在"刚抢到租约、还没落记录"的窗口里会差 1，
    拿它做上限判定会让上限偶尔多放行一次。
    """
    stmt = sa.select(tasks.c.retry_count).where(tasks.c.id == task_id)
    with db.get_engine().connect() as conn:
        v = conn.execute(stmt).scalar()
    return int(v or 0)


def history(task_id: str) -> List[Dict[str, Any]]:
    ensure()
    stmt = (sa.select(resume_attempts)
            .where(resume_attempts.c.task_id == task_id)
            .order_by(resume_attempts.c.created_at.asc()))
    with db.get_engine().connect() as conn:
        return [dict(r._mapping) for r in conn.execute(stmt)]


def record(task_id: str, attempt: int, outcome: str, detail: str = "") -> str:
    ensure()
    rid = "ra_" + uuid.uuid4().hex[:20]
    db.execute(resume_attempts.insert().values(
        id=rid, task_id=task_id, attempt=attempt,
        outcome=outcome, detail=detail or None,
        created_at=dt.datetime.now(dt.timezone.utc)))
    return rid


def try_lease(task_id: str, max_resume: int = 3) -> bool:
    """抢租约：把任务从 stalled 原子地推回 running。

    🔴 返回 False 有三种可能，日志里要能区分（调用方负责写）：
    - 别的进程先抢到了；
    - 任务状态已经不是 stalled（比如 worker 其实还活着，刚写了 success）；
    - 任务不存在。

    只有 `rowcount == 1` 才代表"这一次归我执行"。
    """
    stmt = (tasks.update()
            .where(sa.and_(tasks.c.id == task_id,
                           tasks.c.status == "stalled",
                           tasks.c.retry_count < max_resume))
            .values(status="running",
                    retry_count=tasks.c.retry_count + 1,
                    updated_at=sa.func.now()))
    res = db.execute(stmt)
    got = int(getattr(res, "rowcount", 0) or 0) == 1
    if not got:
        logger.info(f"[resume] 租约未获取 task={task_id}（状态已变或被抢占）")
    return got


def release(task_id: str, status: str, error: Optional[str] = None) -> None:
    """失败时把任务落回一个有出路的终态，不能让它继续停在 running。

    🔴 为什么必须显式收尾：running 且心跳已断的任务会被下一轮 reaper 再次捡起来，
    如果每次都失败而不落终态，就会形成"无限重试"——比不续跑更糟。
    """
    values: Dict[str, Any] = {"status": status, "updated_at": sa.func.now()}
    if error is not None:
        values["error"] = error
    db.execute(tasks.update().where(tasks.c.id == task_id).values(**values))

def force_lease(task_id: str, max_resume: int = 3) -> bool:
    """人工续跑用的租约：允许从 `running` 也抢。

    为什么人工要放开 running：`running` 可能是"worker 其实还活着，只是心跳慢了一拍"
    被误判后的残留状态，也可能是"上一次续跑又崩了但状态没落回去"。
    这两种都该允许人工纠正，否则任务永久卡死。

    🔴 但上限仍然生效 —— 人工也不能无限重试，否则一个人在界面上连点几下
    就会打出 N 个并发续跑，把配额和预算一起烧光。这是"人工"与"无限制"的区别。
    """
    stmt = (tasks.update()
            .where(sa.and_(tasks.c.id == task_id,
                           tasks.c.status.in_(("stalled", "running")),
                           tasks.c.retry_count < max_resume))
            .values(status="running",
                    retry_count=tasks.c.retry_count + 1,
                    updated_at=sa.func.now()))
    res = db.execute(stmt)
    got = int(getattr(res, "rowcount", 0) or 0) == 1
    if not got:
        logger.info(f"[resume] 人工租约未获取 task={task_id}（终态/已达上限/被抢占）")
    return got


def snapshot_counters(task_id: str) -> Dict[str, Any]:
    """取任务的计数与时间，供 API 与日志使用（只读，不含业务字段）。"""
    stmt = sa.select(tasks.c.status, tasks.c.retry_count, tasks.c.updated_at,
                     tasks.c.error).where(tasks.c.id == task_id)
    with db.get_engine().connect() as conn:
        row = conn.execute(stmt).mappings().first()
    return dict(row) if row else {}


def mark_interrupted(task_id: str, payload: Any = None) -> None:
    """把"停在 interrupt 等人工输入"的任务落成 interrupted。

    🔴 为什么必须落：这类任务的状态一直是 stalled，而 reaper 每轮都会扫 stalled。
    不落的话每 30 秒就重复处理一次、重复写一条 skipped 记录 —— 无限循环。
    interrupted 不在 pick_stalled 的查询条件里，落成它就自然退出扫描。
    """
    values: Dict[str, Any] = {"status": "interrupted", "updated_at": sa.func.now()}
    if payload is not None:
        values["interrupt_payload"] = payload
    db.execute(tasks.update().where(tasks.c.id == task_id).values(**values))
