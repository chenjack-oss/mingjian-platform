# -*- coding: utf-8 -*-
"""会话导出 Markdown 前端契约单测。"""
from pathlib import Path

_HTML = (Path(__file__).resolve().parents[1] / "src" / "web" / "index_v2.html").read_text(
    encoding="utf-8")


def test_session_export_entry_and_filename_sanitize():
    assert 'id="exportBtn"' in _HTML and "导出当前会话为 Markdown 文件" in _HTML
    assert "$('exportBtn').onclick = exportSession" in _HTML
    assert "async function exportSession()" in _HTML
    assert "/v1/sessions/' + sid" in _HTML
    # 文件名去掉非法字符，避免下载失败
    assert '''replace(/[\\\\/:*?"<>|\\s]+/g, '_')''' in _HTML


def test_session_export_markdown_builder_contract():
    assert "function buildSessionMarkdown(data, fallbackTitle)" in _HTML
    assert "导出自明辨平台" in _HTML and "共 ' + msgs.length + ' 条消息" in _HTML
    assert "## " in _HTML and "'我'" in _HTML and "'明辨'" in _HTML
    assert "**参考来源（" in _HTML and "相关度 " in _HTML
    assert "**生成文件**：" in _HTML
    assert "out.join('\\n')" in _HTML
    assert "downloadText('明辨_" in _HTML
