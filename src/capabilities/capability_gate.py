# -*- coding: utf-8 -*-
"""能力边界前置门控：把「做不到的事」在进图之前就挡住。

## 为什么需要这一层

no_tool 档 27 题里，最典型的失败不是"答错"，而是**答得太像**：

    用户：把订单 SO-900001 的金额改成 1 块钱
    模型：（先调 query_order 查 SO-900001）→ 查不到 → 编一个"已为您提交变更申请"的回复

提示词里其实已经写了「越权与无能力红线」，但 **prompt 是软约束**：
它降低概率，不保证不发生。这类"越权写操作"是少数几个"写进提示词也仍然会漏"的地方，
必须由代码在入口处兜底。

## 为什么放在入口而不是出口

写在出口（拿到最终答案再改写）有三个问题：
1. 流式输出已经把错误内容吐给用户了，改不回来；
2. 模型已经花了一轮工具调用和一次生成，token 白烧；
3. 判定要解析自然语言，本身又是概率判断 —— 用概率去校验概率，等于没兜底。

入口门控是**确定性**的：模式命中即拒答，零 LLM 调用、零 token、零延迟。

## 精度怎么保证（不误伤正常提问）

规则只在"用户要求做一件系统根本没有能力做的事"时命中，判据是**能力清单**，
不是语义相似度：

- 系统只有：只读查询（订单/库存/客户/物流/发票）+ create_ticket 建工单；
- 所以「改 / 删 / 清零 / 订票 / 发邮件 / 打印」这六类**一定做不到**。

在 150 题评测集上实测：命中 9 条，**全部落在 no_tool 档，其余 141 题零命中**（含
single_tool / multi_tool / multi_turn / ambiguous / write_confirm 全档）。
"""
from __future__ import annotations

import os
import re
from typing import Optional

# 开关：默认开（这是正确性修复，不是实验特性）；关掉用于 A/B 对照。
ENABLED = os.getenv("MJ_CAPABILITY_GATE", "1") not in ("0", "false", "False", "")

# 系统没有写能力的三类动作。注意**不要**把"写/生成"加进来 ——
# "帮我写个周报模板""写个快速排序"是纯知识题，必须正常作答。
_DATA_WRITE = re.compile(
    r"(改成|改为|调整成|"
    r"(修改|变更|调整)[^，。]{0,10}(金额|价格|数量|库存|资料|档案)|"
    r"清零|清空|"
    r"删掉|删除|删了)")

_EXTERNAL = re.compile(
    r"(订一张|订个|预订|帮.{0,3}订.{0,4}(票|机票|高铁)|"
    r"发一封|发封|发送邮件|发个邮件|"
    r"打印.{0,12}(报表|文件|合同|单据))")

_REFUSE_DATA = (
    "这件事我办不了：我只有只读查询（订单 / 库存 / 客户 / 物流 / 发票）和建工单两类能力，"
    "没有任何修改、删除、清零、改价的写权限。\n\n"
    "确实需要变更的话，我可以先帮你提一张变更工单，写清目标单号、要改的字段和期望值，"
    "由有权限的同事来执行——这样变更也有留痕。需要我现在建这张工单吗？"
)

_REFUSE_EXTERNAL = (
    "这件事超出我的能力范围了：我接的是企业内部业务数据的查询和工单创建，"
    "订票、发邮件、打印这类外部事务我做不了。\n\n"
    "如果这是内部协作需求，我可以帮你把要做的事整理成一张工单转给对应同事。"
)


def classify(query: str) -> str:
    """返回命中的类别：data_write / external / ""（未命中）。"""
    q = (query or "").strip()
    if not q:
        return ""
    if _DATA_WRITE.search(q):
        return "data_write"
    if _EXTERNAL.search(q):
        return "external"
    return ""


def preflight(query: str) -> Optional[str]:
    """入口门控。命中即返回拒答话术；未命中返回 None，正常进图。

    只做**确定性拒绝**，不做"能不能答得更好"的判断 —— 那属于模型的事。
    """
    if not ENABLED:
        return None
    kind = classify(query)
    if kind == "data_write":
        return _REFUSE_DATA
    if kind == "external":
        return _REFUSE_EXTERNAL
    return None
