# -*- coding: utf-8 -*-
"""断点恢复能力（P-4 已正式集成进 `src.api.server`）。

## 演进：旁路 → 正式集成

早期版本是「旁路模块」：不改 `core.run_agent` / `tasks.jobs`，靠 `src.resume/app.py`
这个独立启动入口挂载（原 `src/api/server.py` 不动），理由是「已有函数一行实现都不改」。

P-4 起改为**正式集成**：
1. 续跑事件解析统一走 `core._stream_graph`（不再复制一份 stream 逻辑）；
2. 工具加 exactly-once 幂等（`idempotency.py` + `toolwrap.py`）；
3. `src/api/server.py` 的 startup 直接挂载 /v1/resume/* 并启动回收器，
   原入口**默认**就带断点恢复，不再需要换启动入口。

## 回滚

删掉 `src/api/server.py` 里 `on_startup` 末尾的 `_install_resume(app)` 一段
（有注释标记）即可，不影响其他功能。`MJ_REAPER_ENABLED=0` 可只关自动回收器。
"""
from src.resume.state import (ResumeState, already_generated_text, can_resume,
                              describe_state, write_tools_in_trace)

__all__ = ["ResumeState", "can_resume", "describe_state",
           "already_generated_text", "write_tools_in_trace"]
