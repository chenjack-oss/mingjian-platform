# -*- coding: utf-8 -*-
"""续跑守卫：**什么情况下不允许自动续跑。**

## 为什么需要一层独立守卫

"能续"（`state.can_resume`）和"该续"是两件事：

- 能续 = 图状态还在某个待执行节点上；
- 该续 = 续跑不会造成比"不续"更糟的后果。

后者才是生产上真正会咬人的地方。最典型的是写操作：`create_ticket` 如果已经执行成功、
节点还没返回时进程被 kill，恢复会重跑该节点 —— 同一张工单建两次。

## 为什么用黑名单而不是幂等键

幂等键（`call_id = hash(thread, superstep, tool, args)` + 落表去重）是正解，
但成本高：要改每个工具、要保证 args 哈希稳定、要处理"执行成功但结果没落库"的窗口。

当前阶段（单机、写工具频率极低）选择**安全侧**：命中写工具就不自动续，转人工。
多等一个人点一下，比多建一张工单便宜一个数量级。

🔴 这条取舍要能讲清楚：不是不会做幂等键，是判断当前阶段不值得。
将来有真实写业务（下单、退款）时，必须升级成幂等键，黑名单不够。
"""
from __future__ import annotations

from typing import Any, Dict, List, Tuple

# 写工具清单：单一事实来源是 `src/registry/tools.json` 的 `non_idempotent=true`
# （写操作且不幂等 → 自动续跑命中即转人工）；不要在这里再手写第二份集合。
from src.registry import tool_registry as _toolreg  # noqa: E402

WRITE_TOOLS = _toolreg.non_idempotent_tool_names()

# 只读工具即使重跑也只是多查一次，不产生副作用，可以放行
READ_ONLY_REPLAY_OK = True


def should_auto_resume(st: Any, resume_count: int, max_resume: int) -> Tuple[bool, str]:
    """自动续跑的准入判定。返回 (是否续, 原因)。

    顺序有讲究：先判次数上限（成本最低），再判副作用（最重要），最后才看状态。
    提前返回能省掉后面的开销，也让日志里的 reason 更接近第一因。
    """
    if resume_count >= max_resume:
        return False, f"已达续跑上限 {max_resume} 次"

    if not getattr(st, "resumable", False):
        return False, f"状态不可续: {st.reason}"

    hits: List[str] = list(getattr(st, "write_tools", []) or [])
    if hits:
        return False, (f"轨迹含写工具 {hits}，自动续跑可能重复执行副作用，"
                       f"需人工确认")

    return True, "可自动续跑"


def should_manual_resume(st: Any) -> Tuple[bool, str]:
    """人工触发续跑时的判定。比自动宽松：写工具也允许，但要把风险说清楚。

    为什么人工可以放行：人在回路里，能看到"这张工单上次是不是建过了"，
    系统的职责是**把风险显式呈现**，而不是替人做决定。
    """
    if not getattr(st, "resumable", False):
        return False, st.reason
    hits = list(getattr(st, "write_tools", []) or [])
    if hits:
        return True, f"允许续跑，但轨迹含写工具 {hits}，请确认是否已产生副作用"
    return True, "可续跑"


def risk_note(st: Any, resume_count: int) -> Dict[str, Any]:
    """给 API 响应用的"风险说明"。续跑不是无风险操作，响应里必须带出来。"""
    return {
        "resume_count": resume_count,
        "write_tools_in_trace": list(getattr(st, "write_tools", []) or []),
        "generated_chars": len(getattr(st, "generated_text", "") or ""),
        "next_nodes": list(getattr(st, "next_nodes", []) or []),
        "checkpoint_id": getattr(st, "checkpoint_id", ""),
    }
