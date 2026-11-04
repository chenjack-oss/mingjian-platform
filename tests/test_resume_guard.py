# -*- coding: utf-8 -*-
"""续跑守卫的单测（纯函数，不依赖数据库与模型）。

为什么先测这个：续跑最大的风险不是"续不上"，而是"不该续的续了"——
写工具重放、超过上限还在重试。这两条都在 `guard` 里，必须被钉死。
"""
from types import SimpleNamespace

from src.resume.guard import (WRITE_TOOLS, risk_note, should_auto_resume,
                             should_manual_resume)


def _st(resumable=True, reason="存在待执行节点", write_tools=None):
    return SimpleNamespace(resumable=resumable, reason=reason,
                           write_tools=write_tools or [],
                           generated_text="前文", next_nodes=["agent"],
                           checkpoint_id="ck1")


def test_正常可续():
    ok, why = should_auto_resume(_st(), resume_count=0, max_resume=3)
    assert ok and "可自动续跑" in why


def test_达到上限必须拒绝():
    ok, why = should_auto_resume(_st(), resume_count=3, max_resume=3)
    assert not ok and "上限" in why


def test_不可续状态必须拒绝():
    ok, why = should_auto_resume(_st(resumable=False, reason="图已执行到 END"),
                                 resume_count=0, max_resume=3)
    assert not ok and "END" in why


def test_含写工具拒绝自动续跑():
    """核心安全用例：宁可不动，也不能重复建工单。"""
    ok, why = should_auto_resume(_st(write_tools=["create_ticket"]),
                                 resume_count=0, max_resume=3)
    assert not ok and "写工具" in why


def test_写工具集合唯一定义():
    assert "create_ticket" in WRITE_TOOLS


def test_人工续跑允许但必须报风险():
    ok, why = should_manual_resume(_st(write_tools=["create_ticket"]))
    assert ok and "副作用" in why


def test_人工续跑遇到不可续依然拒绝():
    ok, _why = should_manual_resume(_st(resumable=False, reason="无 checkpoint"))
    assert not ok


def test_风险说明字段齐全():
    r = risk_note(_st(write_tools=["create_ticket"]), resume_count=2)
    assert set(r) == {"resume_count", "write_tools_in_trace",
                      "generated_chars", "next_nodes", "checkpoint_id"}
    assert r["resume_count"] == 2 and r["generated_chars"] == 2
