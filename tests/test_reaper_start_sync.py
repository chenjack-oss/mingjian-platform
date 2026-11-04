# -*- coding: utf-8 -*-
"""防回归：reaper.start() 必须是同步函数，绝不能 await。

2026-11-03 服务器端到端部署实测踩到的真 bug：
server.py 的 on_startup 里写 `await _reaper.start()`，而 reaper.start() 是
**同步函数**（def 不是 async def），内部 ensure_future 启动一个无限循环 _loop
后立即返回 Task。await 它 = await 一个永不完结的循环 Task → on_startup 永久
阻塞 → uvicorn 永远不监听 8000，表现为「日志停在 reaper 启动、health 一直
starting、端口连不上」。

本地没发现是因为本地验证用了 MJ_REAPER_ENABLED=0，恰好绕开了这条分支。
"""
import inspect

import pytest


def test_reaper_start是同步函数():
    """reaper.start() 是 def（同步），返回 asyncio.Task，调用方不能 await。"""
    from src.resume import reaper
    assert not inspect.iscoroutinefunction(reaper.start), \
        "reaper.start() 是同步函数，若被改成 async 会破坏 on_startup 的调用方式"
    # start 返回 Optional[asyncio.Task]，而不是协程
    # （ensure_future 已经把循环注册到事件循环，调用方只需拿到 task 引用，不能 await 它）


def test_reaper_stop是async():
    """stop() 是 async，可以 await（它要等已派发的续跑收尾）。"""
    from src.resume import reaper
    assert inspect.iscoroutinefunction(reaper.stop), \
        "reaper.stop() 是 async 协程，on_shutdown 里 await 它是对的"


def test_server_on_startup不await_reaper_start():
    """源码级断言：server.py 的 on_startup 里不能出现 await _reaper.start()。"""
    import re
    from pathlib import Path
    server_path = Path(__file__).resolve().parents[1] / "src" / "api" / "server.py"
    code = server_path.read_text(encoding="utf-8")
    # 允许注释里出现解释文字，但不允许实际代码 `await _reaper.start()` 或 `await reaper.start()`
    # 简单粗暴：去掉注释行后再断言没有 await ...start()
    lines = [ln for ln in code.splitlines()
             if not ln.strip().startswith("#")]
    body = "\n".join(lines)
    assert not re.search(r"await\s+\S*reaper\s*\.\s*start\s*\(\s*\)", body), \
        "server.py on_startup 里不能 await reaper.start()（同步函数，await 会永久阻塞）"
