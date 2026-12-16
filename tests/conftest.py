# -*- coding: utf-8 -*-
"""pytest 收集层配置：把「脚本式自检」挡在 pytest 之外，保证 `pytest tests/` 可用。

## 为什么需要这个文件

本仓库有两类测试，历史原因混在同一目录：

A. **pytest 式**：`def test_xxx()` + fixture，pytest 正常收集。
B. **脚本式自检**：模块顶层直接跑断言、末尾 `sys.exit(0/1)`，为 `python tests/xxx.py`
   直接执行而写。它们在 **import 阶段**就执行全部逻辑并抛 `SystemExit`。

B 类被 pytest 收集时会怎样：pytest 在 import 阶段捕获到 `SystemExit`，直接
`INTERNALERROR` —— 整个会话中断，**一个用例都不出结果**。这是长时间存在的
"全量 pytest 必崩"根因，而不是某个用例失败。

## 处理方式

`collect_ignore` 让 pytest 跳过 B 类，B 类由 `python -m tests.run_scripts` 逐个
起子进程执行（各自 exit code 独立，互不污染）。CI 两条命令都跑，见
`.github/workflows/ci.yml`。

新增测试请写成 A 类（`def test_xxx()`）；若确需脚本式，追加到下面的清单里。
"""
import sys
from pathlib import Path

# 项目根入 sys.path：让 `from src...` 在任意工作目录下都可 import
_ROOT = str(Path(__file__).resolve().parents[1])
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

# 脚本式自检清单（模块顶层即执行 + sys.exit）。新增请在此追加。
SCRIPT_STYLE_TESTS = [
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

collect_ignore = list(SCRIPT_STYLE_TESTS)
