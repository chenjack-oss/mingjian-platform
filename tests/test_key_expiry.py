# -*- coding: utf-8 -*-
"""API Key 过期（TTL）离线自测：补上"key 永久有效"的缺口。

2026-10-14 补：之前 users 表无 expires_at，key 泄露后攻击者永久可用。
现在 get_user_by_key 对过期 key 返回 None（等同失效）。

跑法：
    .venv/Scripts/python.exe tests/test_key_expiry.py
"""
from __future__ import annotations

import datetime as dt
import os
import sys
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


def _with_patched_now(conn, fake_now):
    """临时把 fetch_one 里的 now 换成固定值，模拟时间流逝（避免真等几小时）。"""
    import src.db.repo as repo
    orig = repo.dt.datetime

    class _Fixed:
        @staticmethod
        def now(tz=None):
            return fake_now

    repo.dt.datetime = _Fixed
    try:
        yield
    finally:
        repo.dt.datetime = orig


def main() -> int:
    print("=" * 62)
    print("明辨平台 API Key 过期自测（离线）")
    print("=" * 62)

    from src.db import engine, repo
    from src.identity import keys

    # 用独立 SQLite 文件，不碰默认库
    tmp = os.path.join(".data", f"test_key_expiry_{int(dt.datetime.now().timestamp())}.db")
    settings.db_url = f"sqlite:///{tmp}"
    engine._engine = None
    engine._initialized = False
    engine.init_db()

    try:
        # 0. _resolve_ttl 三态：None→默认180、0→永久、正数→指定
        check("resolve_ttl: None → 默认 TTL(180)",
              repo._resolve_ttl(None) == settings.key_ttl_days == 180)
        check("resolve_ttl: 0 → 永久(None)", repo._resolve_ttl(0) is None)
        check("resolve_ttl: 30 → 30", repo._resolve_ttl(30) == 30)

        # 1. 默认 key（不传 expires）→ 按 key_ttl_days=180 自动设过期
        r = repo.create_user("default-ttl-user")
        uid = r["user"]["id"]
        plain = r["api_key"]
        u0 = repo.get_user_by_id(uid)
        check("默认 key 自动带 180 天过期", u0.get("expires_at") is not None)
        check("默认 key 未过期可用", repo.get_user_by_key(plain) is not None)

        # 1b. 显式 0 → 永久有效（expires_at=NULL）
        rp = repo.create_user("permanent-user", expires_in_days=0)
        uidp = rp["user"]["id"]
        plainp = rp["api_key"]
        up = repo.get_user_by_id(uidp)
        check("显式 0 → 永久 key（expires_at=NULL）", up.get("expires_at") is None)
        check("永久 key 可查到用户", repo.get_user_by_key(plainp) is not None)

        # 2. 设了过期且未过期 → 放行
        r2 = repo.create_user("expiring-user", expires_in_days=30)
        uid2 = r2["user"]["id"]
        plain2 = r2["api_key"]
        u2 = repo.get_user_by_id(uid2)
        check("带过期 key 的 expires_at 已写入", u2.get("expires_at") is not None)
        check("未过期的带过期 key 可查到", repo.get_user_by_key(plain2) is not None)

        # 3. 把时间拨到 31 天后 → 过期 key 失效，永久 key 仍有效
        future = dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=31)
        for _ in _with_patched_now(None, future):
            check("过期 key 失效（返回 None）",
                  repo.get_user_by_key(plain2) is None)
            check("永久 key 不受影响", repo.get_user_by_key(plainp) is not None)

        # 4. rotate 支持设过期（显式 7 天）+ 宽限期
        plain3 = repo.rotate_api_key(uid, expires_in_days=7, grace_hours=24)
        check("rotate 返回新 key", plain3 != plain and plain3.startswith("mj_"))
        u = repo.get_user_by_id(uid)
        check("rotate 后 expires_at 已更新", u.get("expires_at") is not None)
        check("rotate 后 prev_key_hash 记录了旧 key", u.get("prev_key_hash") is not None)
        check("rotate 后 prev_key_expires_at 已写入",
              u.get("prev_key_expires_at") is not None)
        # 新 key 未过期可用；旧 key 在宽限期内仍可用（不 401）
        check("rotate 后新 key 可用", repo.get_user_by_key(plain3) is not None)
        check("宽限期内旧 key 仍可用", repo.get_user_by_key(plain) is not None)

        # 4b. 宽限期过后（25h），旧 key 失效，新 key 仍可用
        after_grace = dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=25)
        for _ in _with_patched_now(None, after_grace):
            check("宽限期过后旧 key 失效", repo.get_user_by_key(plain) is None)
            check("宽限期过后新 key 仍可用", repo.get_user_by_key(plain3) is not None)

        # 4c. grace_hours=0 → 旧 key 立即失效
        plain4 = repo.rotate_api_key(uid, grace_hours=0)
        check("grace=0 时旧 key 立即失效", repo.get_user_by_key(plain3) is None)
        check("grace=0 时新 key 可用", repo.get_user_by_key(plain4) is not None)

        # 5. get_user_by_key 对空 key 返回 None（不抛）
        check("空 key 返回 None", repo.get_user_by_key("") is None)
        check("错误 key 返回 None", repo.get_user_by_key("mj_wrong") is None)
    finally:
        engine._engine = None
        engine._initialized = False
        # 临时库文件留给系统清理，不在这里 remove（避免触发沙盒的安全删除拦截）

    print("\n" + "=" * 62)
    print(f"通过 {len(_PASSED)} / {len(_PASSED) + len(_FAILED)}")
    for f in _FAILED:
        print(f"  [FAIL] {f}")
    print("=" * 62)
    return 0 if not _FAILED else 1


if __name__ == "__main__":
    raise SystemExit(main())
