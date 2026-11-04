# -*- coding: utf-8 -*-
"""装配：把续跑路由挂到一个已经建好的 FastAPI app 上。

## P-4 正式集成后的职责边界

断点恢复能力已正式集成进 `src/api/server.py`：
- **路由挂载**：本模块的 `install(app)` 只负责 `include_router`，纯同步、可随时调用；
- **回收器启动/停止**：由 `server.py` 的 `on_startup` / `on_shutdown` **内联**调用
  `reaper.start()` / `reaper.stop()`（见 server.py 里的注释标记）。

为什么不在 install 里注册 startup/shutdown 事件：
FastAPI 新版（0.16x / Starlette 1.x）已移除 `add_event_handler`，改用 lifespan；
而 server.py 已经有自己的 `@app.on_event("startup")`。在 startup 派发中再挂事件
会「错过本次 + reload 时重复启动」。所以把「挂路由」和「启停回收器」拆开：
路由在启动时挂一次（幂等），回收器在 startup 里内联启动（幂等）。
"""
from __future__ import annotations

from typing import Any

from src.observe.logging_setup import get_logger

logger = get_logger(__name__)

_installed: set = set()


def install(app: Any) -> Any:
    """幂等挂载 /v1/resume/* 路由。重复调用不会重复挂（热重载时会发生）。"""
    key = id(app)
    if key in _installed:
        return app
    _installed.add(key)

    from src.resume.api import router

    app.include_router(router, prefix="/v1")
    logger.info("[resume] 断点恢复能力已挂载：/v1/resume/*")
    return app
