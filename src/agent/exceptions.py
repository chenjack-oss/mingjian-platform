# -*- coding: utf-8 -*-
"""Agent 层专用异常。

PlanInterrupted：编排层规划出子任务后、等待人工确认时抛出的**控制流信号**，
不是错误。它要穿透 executor → service → jobs 三层，任何一层都不该"知道"这个
中断的细节（checkpoint_id / interrupt_payload），只负责把异常继续往上抛。

为什么用异常而不是返回值：
中断信号若用返回值传递，中间三层的函数签名都要加一个「可能中断」的返回分支，
调用方还得记得判断，漏判就静默变成「任务永远 pending」。
异常是唯一不会污染中间层签名、又不会被漏判的方式。
"""
from __future__ import annotations

from typing import Any, Dict


class PlanInterrupted(Exception):
    """复杂任务的规划等待人工确认。

    携带 orchestrator.orchestrate_with_interrupt 返回的中断载荷：
    - checkpoint_id：编排图的断点，resume_plan 用它续跑；
    - interrupt_payload：要展示给用户的规划清单与提示。
    """

    def __init__(self, payload: Dict[str, Any]):
        self.payload = payload or {}
        super().__init__("plan_confirmation_required")

    @property
    def checkpoint_id(self) -> str:
        return self.payload.get("checkpoint_id", "")

    @property
    def interrupt_payload(self) -> Dict[str, Any]:
        return self.payload.get("interrupt_payload") or {}
