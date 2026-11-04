# -*- coding: utf-8 -*-
"""S2 验收：规划确认中断链路的纯逻辑部分。

验证：
1. 编排图 thread_id 与主图命名空间强制隔离（防 checkpoint 互盖）；
2. PlanInterrupted 异常正确携带 checkpoint_id / interrupt_payload；
3. settings.plan_confirm 开关默认关闭（向后兼容）。
"""
import pytest


def test_编排图thread与主图隔离():
    from src.identity.namespace import make_thread_id, make_plan_thread_id
    main = make_thread_id("u1", "s1")
    plan = make_plan_thread_id("u1", "s1")
    assert main != plan
    assert plan.startswith("plan:")
    # 同一 (user, session) 的编排 thread 稳定
    assert make_plan_thread_id("u1", "s1") == plan
    # 不同 user 隔离
    assert make_plan_thread_id("u2", "s1") != plan


def test_PlanInterrupted携带断点信息():
    from src.agent.exceptions import PlanInterrupted
    payload = {
        "interrupted": True,
        "checkpoint_id": "cp_123",
        "interrupt_payload": {"type": "plan_confirmation", "plan": ["a", "b"]},
    }
    e = PlanInterrupted(payload)
    assert e.checkpoint_id == "cp_123"
    assert e.interrupt_payload["type"] == "plan_confirmation"
    assert isinstance(e, Exception)


def test_PlanInterrupted空payload兜底():
    from src.agent.exceptions import PlanInterrupted
    e = PlanInterrupted({})
    assert e.checkpoint_id == ""
    assert e.interrupt_payload == {}


def test_plan_confirm默认关闭():
    # 向后兼容：默认 False，不影响现有 behavior（orchestrate 无中断版）
    from src.config import settings
    assert settings.plan_confirm is False
