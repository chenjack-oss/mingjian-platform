# -*- coding: utf-8 -*-
"""脚本式自检批量执行：`python -m tests.run_scripts`（也可 `python tests/run_scripts.py`）。

## 与 pytest 的分工

- pytest 跑 A 类（`def test_xxx()`）用例，见 `tests/conftest.py` 顶部说明。
- 本 runner 跑 B 类「脚本式自检」：13 个文件在 import 阶段就执行断言并 `sys.exit()`，
  不能进 pytest 收集。
  🔴 2026-12-16 排查发现：其中 5 个文件（agentic_rag_bridge / authz / key_expiry /
  llm_resilience / platform_hardening）既没有 `def test_xxx()` 可被 pytest 收集，
  也不在本清单里 —— 等于 147 条断言长期**从未在 CI 执行**（绿灯但没跑）。
  已全部补入清单；以后新增脚本式自检必须同时改 `tests/conftest.py` 与本清单。

## 为什么用子进程而不是 import

这些脚本会 `sys.exit()`、会改全局环境变量、会建/删 sqlite 文件。同进程内串行
执行时，前一个脚本的 `sys.exit()` 会把 runner 一起带走，环境变量与全局状态也会
互相串味。子进程隔离是唯一稳的做法，且单个脚本超时/崩栈不影响其余脚本。

退出码：全部通过 0，任一失败 1。CI 直接看退出码。
"""
import os
import subprocess
import sys
import time
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]

# 与 tests/conftest.py 的 SCRIPT_STYLE_TESTS 保持一致
SCRIPTS = [
    "test_agentic_rag_bridge.py",
    "test_authz.py",
    "test_cache_write_rule.py",
    "test_db_readonly_guard.py",
    "test_interrupt.py",
    "test_key_expiry.py",
    "test_llm_resilience.py",
    "test_memory.py",
    "test_orchestrator.py",
    "test_orgs.py",
    "test_platform_hardening.py",
    "test_quota.py",
    "test_subagent_registry.py",
]

# 单个脚本上限：正常都在 10s 内，给足余量防 CI 卡死
_TIMEOUT = 300


def _run_one(name: str) -> tuple[bool, float, str]:
    """跑单个脚本，返回 (是否通过, 耗时秒, 尾部输出)。"""
    path = _ROOT / "tests" / name
    started = time.time()
    try:
        proc = subprocess.run(
            [sys.executable, str(path)],
            cwd=str(_ROOT),  # 脚本里 sys.path.insert(0, ".") 依赖仓库根为 cwd
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_TIMEOUT,
            env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        )
    except subprocess.TimeoutExpired:
        return False, time.time() - started, f"TIMEOUT >{_TIMEOUT}s"

    elapsed = time.time() - started
    out = (proc.stdout or "") + (proc.stderr or "")
    tail = "\n".join(out.strip().splitlines()[-3:])
    return proc.returncode == 0, elapsed, tail


def main() -> int:
    print(f"脚本式自检：{len(SCRIPTS)} 个文件\n")
    failed = []
    for name in SCRIPTS:
        ok, elapsed, tail = _run_one(name)
        mark = "PASS" if ok else "FAIL"
        print(f"  {mark}  {name:<32} {elapsed:5.1f}s")
        if not ok:
            failed.append(name)
            for line in tail.splitlines():
                print(f"        {line}")

    total = len(SCRIPTS)
    print(f"\n结果: {total - len(failed)} passed, {len(failed)} failed")
    if failed:
        print("失败文件：" + ", ".join(failed))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
