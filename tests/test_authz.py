# -*- coding: utf-8 -*-
"""越权（授权）离线自测：水平越权 / 垂直越权 / 路径穿越 / thread_id 归属。

这一批是安全卖点里"设计有、但没测试锁死"的部分，2026-10-14 补齐。
全部离线，不依赖 Redis / MCP / LLM。

跑法：
    .venv/Scripts/python.exe tests/test_authz.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from typing import List

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.config import settings  # noqa: E402

_PASSED: List[str] = []
_FAILED: List[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    if cond:
        _PASSED.append(name)
        print(f"  [ok] {name}")
    else:
        _FAILED.append(f"{name} {detail}")
        print(f"  [FAIL] {name} {detail}")


# =========================================================================
# 1. 路径穿越：_safe_filename 绝不能放行 ../ 或绝对路径
# =========================================================================
def case_path_traversal() -> None:
    print("\n[1] 路径穿越：文件名清洗")

    from src.capabilities.files import _safe_filename

    check("剥离 ../ 穿越", _safe_filename("../../etc/passwd") == "passwd",
          _safe_filename("../../etc/passwd"))
    check("剥离绝对路径前缀", _safe_filename("C:\\Windows\\System32\\x") == "x",
          _safe_filename("C:\\Windows\\System32\\x"))
    check("剥离 / 分隔的目录", _safe_filename("a/b/c.md") == "c.md",
          _safe_filename("a/b/c.md"))
    check("非法字符替换为下划线", _safe_filename("a<b>c:d.md") == "a_b_c_d.md",
          _safe_filename("a<b>c:d.md"))
    check("中文与 . _ - 保留", _safe_filename("调研报告_v1.md") == "调研报告_v1.md",
          _safe_filename("调研报告_v1.md"))
    check("空/非法输入回落 untitled", _safe_filename("") == "untitled.md",
          _safe_filename(""))


# =========================================================================
# 2. 水平越权：不同 user 的 storage_dir 物理隔离
# =========================================================================
def case_storage_isolation() -> None:
    print("\n[2] 文件存储：不同 user / session 落到不同目录")

    from src.identity.namespace import storage_dir

    a = storage_dir("/data", "u_A", "s_1")
    b = storage_dir("/data", "u_B", "s_1")
    c = storage_dir("/data", "u_A", "s_2")
    check("不同 user → 不同目录", a != b, f"{a} vs {b}")
    check("同 user 不同 session → 不同目录", a != c, f"{a} vs {c}")
    check("目录确实包含 user_id 段", "u_A" in a and "s_1" in a, a)
    check("目录不包含非法 .. 段", ".." not in a, a)

    # read_uploaded_file 只读当前会话目录：A 不能读到 B 的文件
    from src.capabilities import files as F
    import src.context as ctx
    old_root = settings.storage_root
    tmp = tempfile.mkdtemp(prefix="mj-authz-")
    settings.storage_root = tmp
    try:
        # 用户 A 写一个文件
        tok_a = ctx.bind(user_id="u_A", session_id="s_1")
        F.write_document.func("secret.md", "秘密", "只有 A 能看。")
        tok_a.reset()
        # 用户 B 尝试读同名文件
        tok_b = ctx.bind(user_id="u_B", session_id="s_1")
        out = F.read_uploaded_file.func("secret.md")
        tok_b.reset()
    finally:
        settings.storage_root = old_root
    check("B 读不到 A 的文件（返回不存在）", "不存在" in out, out[:60])


# =========================================================================
# 3. thread_id 归属：assert_owned 越权必须抛异常
# =========================================================================
def case_thread_ownership() -> None:
    print("\n[3] thread_id 归属：不匹配即抛，不能静默")

    from src.identity.namespace import make_thread_id, parse_thread_id, assert_owned

    tid = make_thread_id("u_A", "s_9")
    check("三段式可正确解析", parse_thread_id(tid) == ("u_A", "s_9"),
          str(parse_thread_id(tid)))

    # 归属匹配：正常返回
    check("归属匹配通过", assert_owned(tid, "u_A") == tid)

    # 归属不匹配：必须抛 PermissionError（不是返回 False 被忽略）
    raised = False
    try:
        assert_owned(tid, "u_B")
    except PermissionError:
        raised = True
    check("归属不匹配抛 PermissionError", raised)

    # 非法 thread_id：parse 返回 (None,None)，不能当原值用
    check("非法 thread_id 解析为 None", parse_thread_id("evil-input") == (None, None),
          str(parse_thread_id("evil-input")))


# =========================================================================
# 4. 垂直越权：require_admin 未配 token / token 错误一律 403
# =========================================================================
def case_admin_guard() -> None:
    print("\n[4] 垂直越权：管理员令牌守卫")

    from src.identity.auth import require_admin
    from fastapi import HTTPException

    old_token = settings.admin_token

    # 未配置 admin_token：一律 403（不是放行）
    settings.admin_token = ""
    try:
        code = None
        try:
            require_admin(x_admin_token="whatever")
        except HTTPException as e:
            code = e.status_code
    finally:
        settings.admin_token = old_token
    check("未配置 admin_token → 403 拒绝（fail-closed）", code == 403, str(code))

    # 配置了但 token 错误：403
    settings.admin_token = "correct-secret"
    try:
        code = None
        try:
            require_admin(x_admin_token="wrong")
        except HTTPException as e:
            code = e.status_code
    finally:
        settings.admin_token = old_token
    check("token 错误 → 403", code == 403, str(code))

    # token 正确：不抛
    settings.admin_token = "correct-secret"
    try:
        ok = True
        try:
            require_admin(x_admin_token="correct-secret")
        except HTTPException:
            ok = False
    finally:
        settings.admin_token = old_token
    check("token 正确 → 放行", ok)


# =========================================================================
def main() -> int:
    print("=" * 62)
    print("明辨平台 越权自测（离线）")
    print("=" * 62)

    case_path_traversal()
    case_storage_isolation()
    case_thread_ownership()
    case_admin_guard()

    print("\n" + "=" * 62)
    print(f"通过 {len(_PASSED)} / {len(_PASSED) + len(_FAILED)}")
    for f in _FAILED:
        print(f"  [FAIL] {f}")
    print("=" * 62)
    return 0 if not _FAILED else 1


if __name__ == "__main__":
    raise SystemExit(main())
