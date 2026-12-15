# -*- coding: utf-8 -*-
"""调研异步任务前端交付契约单测（进度条 / 心跳 / 失败原因转义 / 报告 md 下载）。

前端逻辑由 Edge 浏览器实测覆盖（见 docs/QA_SMALL_ISSUES.md 第十轮），
这里锁住关键 DOM 契约，防止后续重构把入口/转义删掉。
"""
from pathlib import Path

_HTML = (Path(__file__).resolve().parents[1] / "src" / "web" / "index_v2.html").read_text(
    encoding="utf-8")


def test_task_progress_bar_and_heartbeat_contract():
    assert ".taskbar{" in _HTML and "@keyframes taskmove" in _HTML
    assert "bar.className='taskbar'" in _HTML
    assert "心跳 '" in _HTML
    assert "parseServerTime" in _HTML
    # 终态要移除进度条，不能停在半截
    assert "bar.remove();" in _HTML


def test_task_failure_reason_escaped_and_retry():
    # 失败说明必须用 textContent 写入（防错误文本里的 HTML/用户输入注入）
    assert "det.textContent = d.error;" in _HTML
    assert "失败原因" in _HTML and "中断说明" in _HTML and "取消说明" in _HTML
    assert "重试" in _HTML and "从断点继续" in _HTML


def test_task_result_markdown_download_button():
    assert "下载报告 (.md)" in _HTML
    assert "downloadText" in _HTML
    assert "text/markdown;charset=utf-8" in _HTML
    assert "renderArtifacts(w, res.artifacts || (res.meta && res.meta.artifacts) || [], acts);" in _HTML
    assert "addFeedbackUI(w, res.message_id, res.content || '');" in _HTML
