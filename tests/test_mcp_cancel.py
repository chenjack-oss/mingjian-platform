# -*- coding: utf-8 -*-
"""MCP 调用方取消不得破坏共享会话（shield 行为单测）。"""
import asyncio
import threading
import time


def test_runner_submit_inner_call_survives_caller_cancel():
    from src.mcp_client.client import _Runner

    r = _Runner.__new__(_Runner)
    r.name = "fake"
    r._args = []
    r._cwd = ""
    r._call_lock = None
    r._error = None
    r._ready = threading.Event()
    r._ready.set()
    r._thread = object()   # 绕过 _spawn_thread（避免起真实子进程）
    loop = asyncio.new_event_loop()
    th = threading.Thread(target=loop.run_forever, daemon=True)
    th.start()
    r._loop = loop

    finished = {"v": False}

    async def slow():
        await asyncio.sleep(0.3)
        finished["v"] = True
        return {"ok": True}

    async def caller():
        task = asyncio.create_task(r._submit(lambda: slow()))
        await asyncio.sleep(0.05)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    asyncio.run(caller())
    assert finished["v"] is False, "调用方应立即拿到取消"
    # 底层调用必须继续在 runner loop 跑完（而不是被取消造成 stdio 会话错位）
    time.sleep(0.7)
    assert finished["v"] is True, "底层 MCP 调用必须被 shield 保护并自然完成"
    loop.call_soon_threadsafe(loop.stop)
    th.join(timeout=1)
    loop.close()


def test_runner_submit_timeout_does_not_return_error_object():
    # 防止 _submit 把 CancelledError 误当成结果吞掉：取消应向上传播
    import pytest
    from src.mcp_client.client import _Runner

    r = _Runner.__new__(_Runner)
    r.name = "fake2"; r._args = []; r._cwd = ""; r._call_lock = None
    r._error = None; r._ready = threading.Event(); r._ready.set(); r._thread = object()
    loop = asyncio.new_event_loop()
    th = threading.Thread(target=loop.run_forever, daemon=True); th.start()
    r._loop = loop

    async def hang():
        await asyncio.sleep(2)

    async def caller():
        task = asyncio.create_task(r._submit(lambda: hang()))
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(caller())
    loop.call_soon_threadsafe(loop.stop); th.join(timeout=1); loop.close()
