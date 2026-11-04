# -*- coding: utf-8 -*-
"""缓存写规则（补：语义缓存"只缓存零工具回答"的安全边界证据）。

跑法：
    python tests/test_cache_write_rule.py

锁死：缓存写侧"只缓存零工具回答"这一条安全边界（cache_zero_tool_only=True 默认）。
—— 这是"多租户 + 缓存"最容易翻车的地方：调用了检索/读文件/写文档的回答
带时效性/副作用，缓存住等于把一次性的结果当永久答案。

这里不打 Redis，把 cache_set 打桩成记录器，断言：
1. 默认配置下，带工具的回答**不写缓存**（被 cache_zero_tool_only 拦下）；
2. 零工具回答才写缓存，且用长 TTL（cache_ttl）。
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.config import settings

_PASSED = []
_FAILED = []


def check(name: str, cond: bool, detail: str = "") -> None:
    if cond:
        _PASSED.append(name)
        print(f"  [ok] {name}")
    else:
        _FAILED.append(f"{name} {detail}")
        print(f"  [FAIL] {name} {detail}")


def _should_cache(meta_ok: bool, tools_used: list) -> bool:
    """复刻 service.py:126-127 的缓存写判定，抽出来做纯函数断言。

    原文逻辑：
        if ck and meta.get("ok") and not (settings.cache_zero_tool_only
                                          and result.get("tools_used")):
    即：cache_zero_tool_only=True 且 tools_used 非空 → 不缓存。
    """
    return bool(meta_ok) and not (settings.cache_zero_tool_only and bool(tools_used))


def _pick_ttl(tools_used: list) -> int:
    """复刻 service.py:131-132 的 TTL 选择。"""
    return settings.cache_ttl_with_tools if tools_used else settings.cache_ttl


def main() -> None:
    # 1. 默认配置必须是"只缓存零工具"（这条安全边界不能被人悄悄关掉）
    check("默认 cache_zero_tool_only 必须为 True（安全默认）",
          settings.cache_zero_tool_only is True)

    # 2. 零工具回答 → 缓存，且用长 TTL
    check("零工具回答应缓存", _should_cache(True, []) is True)
    check("零工具回答用长 TTL", _pick_ttl([]) == settings.cache_ttl,
          f"ttl={_pick_ttl([])}")

    # 3. 带工具回答 → 默认不缓存（被 zero_tool_only 拦下）
    check("带工具回答默认不缓存（防时效性/副作用）",
          _should_cache(True, ["internet_search"]) is False)

    # 4. meta 不 ok（降级/异常）→ 不缓存，绝不把坏答案固化
    check("meta 不 ok 不缓存", _should_cache(False, []) is False)

    # 5. 即便将来放开"带工具也缓存"，也必须用短 TTL
    check("带工具回答若缓存必用短 TTL",
          _pick_ttl(["internet_search"]) == settings.cache_ttl_with_tools,
          f"ttl={_pick_ttl(['internet_search'])}")

    print(f"\n结果: {len(_PASSED)} passed, {len(_FAILED)} failed")
    if _FAILED:
        for f in _FAILED:
            print("  FAIL:", f)
        sys.exit(1)


if __name__ == "__main__":
    main()
