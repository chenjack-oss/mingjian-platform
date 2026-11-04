# -*- coding: utf-8 -*-
"""兼容别名：断点恢复能力已**正式集成**进 `src.api.server`。

原旁路设计靠这个独立入口启用续跑：
    uvicorn src.resume.app:app        # 带续跑
    uvicorn src.api.server:app        # 不带续跑

P-4 正式集成后，`src.api.server` 的 startup 已经默认挂载 /v1/resume/* 并启动回收器，
两个入口**行为完全一致**。保留本文件仅为兼容旧启动命令，直接透传 server.app。

回滚断点恢复 = 删掉 `src/api/server.py` 里 `on_startup` 末尾的 `_install_resume(app)`
那一段（有注释标记），不是换入口。
"""
from __future__ import annotations

from src.api.server import app

__all__ = ["app"]
