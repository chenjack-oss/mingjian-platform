# -*- coding: utf-8 -*-
"""S0 探测器：动手改任何东西之前，先确认"图状态到底还剩什么"。

## 为什么必须先跑这个

方案里的每一个决策都依赖同一个前提：**kill 之后 checkpoint 里还有可执行的节点**。
这个前提如果不成立（比如连接池 autocommit 导致最后一个 superstep 没落盘），
后面所有关于续跑的设计都是空中楼阁。所以先测，再写。

## 用法

    # 列出当前所有停滞任务（含能不能续）
    python scripts/probe_resume.py --list

    # 探测某个任务
    python scripts/probe_resume.py --task t_xxxxxxxx

    # 直接按会话探测（不依赖任务表）
    python scripts/probe_resume.py --user u_xxx --session s_xxx --tier research

## 判读

    resumable=True  → checkpoint 停在某个待执行节点，可以续。记下 next_nodes。
    resumable=False + reason="END"        → 任务其实跑完了，只是没写回 success。
    resumable=False + reason="无 checkpoint" → 图状态没落盘（看 checkpointer kind）。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


async def _prepare():
    from src.db import engine as dbeng
    from src.session import checkpointer

    dbeng.init_db()
    saver, kind = await checkpointer.get_checkpointer()
    print(f"[probe] checkpointer = {kind}")
    if "memory" in kind:
        print("[probe] ⚠️ 当前是内存 checkpointer：进程一重启状态就没了，续跑无从谈起。"
              "先把库切到 Postgres 再测。")
    return kind


async def _probe_task(task_id: str) -> None:
    import sqlalchemy as sa

    from src.db import engine as db
    from src.db.engine import tasks
    from src.identity.namespace import make_thread_id
    from src.resume.state import describe_state

    rows = [dict(r._mapping) for r in db.execute(
        sa.select(tasks).where(tasks.c.id == task_id)).mappings()]
    if not rows:
        print(f"[probe] 任务不存在: {task_id}")
        return
    row = rows[0]
    thread_id = make_thread_id(row["user_id"], row["session_id"])
    print(f"[probe] task={task_id} status={row['status']} tier={row['tier']}")
    print(f"[probe] thread_id={thread_id}")
    st = await describe_state(row["tier"] or "auto", thread_id)
    print(json.dumps(st.to_dict(), ensure_ascii=False, indent=2))
    _verdict(st)


async def _probe_session(user_id: str, session_id: str, tier: str) -> None:
    from src.identity.namespace import make_thread_id
    from src.resume.state import describe_state

    thread_id = make_thread_id(user_id, session_id)
    print(f"[probe] thread_id={thread_id}")
    st = await describe_state(tier, thread_id)
    print(json.dumps(st.to_dict(), ensure_ascii=False, indent=2))
    _verdict(st)


def _verdict(st) -> None:
    print("-" * 60)
    if st.resumable:
        print(f"结论：**可续**。停在 {st.next_nodes}，"
              f"checkpoint={st.checkpoint_id[:16]}…")
        print(f"      已生成正文 {len(st.generated_text)} 字（续跑时要接上）")
        if st.write_tools:
            print(f"      🔴 轨迹含写工具 {st.write_tools}：自动续跑会重放副作用，只能人工")
    else:
        print(f"结论：**不可续**。原因：{st.reason}")
        if "END" in st.reason:
            print("      说明任务其实跑完了，只是没写回 success —— 该修的是收尾，不是续跑")


async def _list_stalled() -> None:
    import sqlalchemy as sa

    from src.db import engine as db
    from src.db.engine import tasks
    from src.identity.namespace import make_thread_id
    from src.resume.state import describe_state

    rows = [dict(r._mapping) for r in db.execute(
        sa.select(tasks).where(tasks.c.status.in_(("stalled", "running")))
        .order_by(tasks.c.updated_at.desc()).limit(20)).mappings()]
    if not rows:
        print("[probe] 没有 stalled / running 的任务")
        return
    for row in rows:
        tid = make_thread_id(row["user_id"], row["session_id"])
        st = await describe_state(row["tier"] or "auto", tid)
        flag = "可续" if st.resumable else f"不可续({st.reason[:20]})"
        print(f"{row['id']}  {row['status']:<9} {row['tier']:<9} "
              f"attempts_len={len(st.generated_text):<6} {flag}")


async def _main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--task")
    ap.add_argument("--user")
    ap.add_argument("--session")
    ap.add_argument("--tier", default="auto")
    ap.add_argument("--list", action="store_true")
    args = ap.parse_args()

    await _prepare()
    if args.list:
        await _list_stalled()
    elif args.task:
        await _probe_task(args.task)
    elif args.user and args.session:
        await _probe_session(args.user, args.session, args.tier)
    else:
        ap.print_help()


if __name__ == "__main__":
    asyncio.run(_main())
