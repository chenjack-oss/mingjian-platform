# -*- coding: utf-8 -*-
"""续跑模块自己的配置（**不改 `src/config.py`**）。

放这里的理由：`src/config.py` 是原文件，加字段虽然只是 append，但会让"这个能力的
全部开关"散落在两个地方。集中在本模块，删掉模块就等于关掉能力，符合旁路设计。

复用 `tasks` 表已有的阈值（`task_stall_sec` 等）从 settings 读 —— 那些是原系统的概念，
不该在这里另立一套，否则两边阈值不一致会直接导致误判。
"""
from __future__ import annotations

import os

from src.config import settings

_TRUE = {"1", "true", "yes", "on"}


def _flag(name: str, default: str = "1") -> bool:
    return (os.getenv(name, default) or "").strip().lower() in _TRUE


def _int(name: str, default: int) -> int:
    try:
        return int((os.getenv(name) or "").strip() or default)
    except ValueError:
        return default


# ---- 自动回收 ----

# 总开关：出问题第一时间能关，不用回滚代码
REAPER_ENABLED = _flag("MJ_REAPER_ENABLED", "1")

# 扫描间隔：必须明显小于 STALL_SEC，否则任务死了要等很久才被发现
REAPER_INTERVAL_SEC = _int("MJ_REAPER_INTERVAL_SEC", 30)

# 单轮最多处理几个任务（防止一轮扫太久）
BATCH = _int("MJ_REAPER_BATCH", 5)

# ---- 续跑本身 ----

# 单个任务最多被救几次。超过就落 failure —— 必须有出口，否则会无限重试
MAX_RESUME = _int("MJ_TASK_MAX_RESUME", 3)

# 同时续跑的任务数上限。每个续跑都要调模型，并发过高会瞬间打满配额；
# eager 模式下它们还共享同一个事件循环，会拖慢整个 API。
MAX_CONCURRENT = _int("MJ_RESUME_MAX_CONCURRENT", 2)

# 续跑期间的心跳间隔。必须远小于 STALL_SEC（默认 15 vs 120，8 倍余量），
# 否则"续跑自己"会被 reaper 当成新的停滞任务反复触发。
HEARTBEAT_SEC = _int("MJ_RESUME_HEARTBEAT_SEC", 15)

# 判定阈值直接复用原系统口径，不另立一套
STALL_SEC = settings.task_stall_sec
