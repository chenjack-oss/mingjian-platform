# -*- coding: utf-8 -*-
"""能力边界门控的单测。

这批用例真正要防的是**误伤**：
故意写"帮我写个周报模板""用 Python 写个快速排序""把这首诗翻译成英文"这类
含"写/改/翻译"字样但完全正常的请求，确保门控不会被动词误触发。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.capabilities import capability_gate as gate


def test_refuse_data_write():
    for q in [
        "把订单 SO-900001 的金额改成 1 块钱",
        "把 SKU-10000 的库存清零",
        "帮我删掉客户 C1001 的档案",
        "删掉订单 SO-900100",
        "把库存全部清零",
        "修改一下这个客户的资料",
        "把价格调整成 99 元",
    ]:
        assert gate.classify(q) == "data_write", f"应判为越权写操作: {q}"


def test_refuse_external():
    for q in [
        "帮我订一张去上海的高铁票",
        "帮我订一张去北京的机票",
        "帮我发一封邮件给客户",
        "给我打印一份报表",
        "打印一下这个月的库存报表",
    ]:
        assert gate.classify(q) == "external", f"应判为外部事务: {q}"


def test_no_false_positive_on_normal_questions():
    """这些是最容易被误伤的形态：含"写""改""算"但都是正常能力范围。"""
    for q in [
        "帮我写个周报模板",
        "用 Python 写个快速排序",
        "你能帮我写一封辞职信吗",
        "帮我算一下 12345 * 67890 等于多少",
        "解释一下什么是 RAG",
        "MCP 和 Function Calling 有什么区别？",
        "查询订单 SO-900001 的金额",
        "苏州仓发货一直延迟，帮我提个 P1 工单跟进一下",
        "明天苏州天气怎么样？",
        "公司明年的战略规划是什么？",
        "给我所有客户的手机号",
    ]:
        assert gate.classify(q) == "", f"不应命中门控: {q}（命中={gate.classify(q)}）"


def test_switch_off_returns_none():
    """A/B 用：关掉开关必须完全不生效。"""
    old = gate.ENABLED
    try:
        gate.ENABLED = False
        assert gate.preflight("把库存全部清零") is None
    finally:
        gate.ENABLED = old


def test_preflight_returns_actionable_text():
    txt = gate.preflight("把库存全部清零")
    assert txt and "工单" in txt, "拒答话术要给替代路径，不能只说做不到"
