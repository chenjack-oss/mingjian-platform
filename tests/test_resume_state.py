# -*- coding: utf-8 -*-
"""状态探测的分支覆盖（纯逻辑，不连数据库、不连模型）。

这四条分支每一条都对应一个真实故障：
    1. END         → 续了会得到空回答
    2. 无 checkpoint → astream(None) 直接抛错
    3. interrupt   → astream(None) 重跑 interrupt 节点，死循环
    4. wrong_graph → 拿主图去续编排图的 checkpoint，行为不可预期
"""
import asyncio
from types import SimpleNamespace

import src.resume.state as S


class AIMessage:
    """名字必须是 AIMessage —— state 里靠 type(...).__name__ 判别。"""

    def __init__(self, content="", tool_calls=None):
        self.content = content
        self.tool_calls = tool_calls or []


class ToolMessage:
    def __init__(self, content=""):
        self.content = content


def _snap(values=None, next_=("agent",), tasks=None, ck="ck_1"):
    return SimpleNamespace(
        values=values if values is not None else {"messages": [AIMessage("答案")]},
        next=next_,
        config={"configurable": {"checkpoint_id": ck}},
        tasks=tasks or (),
        created_at=None,
    )


def _patch(monkeypatch, snap):
    async def fake(tier, thread_id, effort="", provider=None):
        return object(), snap

    monkeypatch.setattr(S, "_snapshot", fake)


def _run(coro):
    # 用 asyncio.run 而不是 get_event_loop().run_until_complete：
    # 后者在 3.10+ 已弃用，3.12 在没有当前 loop 时会直接报错
    return asyncio.run(coro)


def test_正常可续(monkeypatch):
    _patch(monkeypatch, _snap())
    st = _run(S.describe_state("auto", "u:1:s:2"))
    assert st.resumable and st.next_nodes == ["agent"]
    assert st.checkpoint_id == "ck_1"
    assert st.generated_text == "答案"


def test_图已到END不可续(monkeypatch):
    """next 为空 = 已经跑完了，只是任务表没写 success。续了只会拿到空结果。"""
    _patch(monkeypatch, _snap(next_=()))
    st = _run(S.describe_state("auto", "u:1:s:2"))
    assert not st.resumable and "END" in st.reason


def test_无checkpoint不可续(monkeypatch):
    _patch(monkeypatch, None)
    st = _run(S.describe_state("auto", "u:1:s:2"))
    assert not st.resumable and "checkpoint" in st.reason


def test_停在interrupt必须拒绝(monkeypatch):
    """最危险的一条：astream(None) 会重跑 interrupt 节点 → 再次中断 → 死循环。"""
    it = SimpleNamespace(value={"type": "plan_confirm", "plan": ["a"]})
    snap = _snap(tasks=(SimpleNamespace(interrupts=(it,)),))
    _patch(monkeypatch, snap)
    st = _run(S.describe_state("auto", "u:1:s:2"))
    assert not st.resumable
    assert st.pending_interrupt is True
    assert st.interrupt_payload == {"type": "plan_confirm", "plan": ["a"]}
    assert "Command(resume" in st.reason


def test_编排图checkpoint必须拒绝(monkeypatch):
    """state 里没有 messages 说明这个 thread 被编排图占过，不能拿主图去续。"""
    snap = _snap(values={"query": "q", "plan": ["a"], "complexity": {}})
    _patch(monkeypatch, snap)
    st = _run(S.describe_state("research", "plan:t_1"))
    assert not st.resumable and st.wrong_graph is True


def test_只取无工具调用的AI消息(monkeypatch):
    """带 tool_calls 的是中间自白（"我将：1. 检索…"），不能当答案。"""
    msgs = [AIMessage("我将检索"), AIMessage("", tool_calls=[{"name": "search"}]),
            AIMessage("最终答案")]
    _patch(monkeypatch, _snap(values={"messages": msgs}))
    st = _run(S.describe_state("auto", "u:1:s:2"))
    assert st.generated_text == "最终答案"


def test_全是工具调用时正文为空(monkeypatch):
    msgs = [AIMessage("", tool_calls=[{"name": "search"}])]
    _patch(monkeypatch, _snap(values={"messages": msgs}))
    st = _run(S.describe_state("auto", "u:1:s:2"))
    assert st.generated_text == ""


def test_识别轨迹里的写工具(monkeypatch):
    msgs = [AIMessage("", tool_calls=[{"name": "create_ticket"}]),
            AIMessage("已建单")]
    _patch(monkeypatch, _snap(values={"messages": msgs}))
    st = _run(S.describe_state("auto", "u:1:s:2"))
    assert st.write_tools == ["create_ticket"]
    assert st.resumable      # 状态本身可续，是 guard 决定"不该自动续"


def test_多模态内容块拼接():
    m = AIMessage([{"type": "text", "text": "前"},
                   {"type": "image_url", "image_url": {"url": "x"}},
                   {"type": "text", "text": "后"}])
    assert S._content_of(m) == "前后"
