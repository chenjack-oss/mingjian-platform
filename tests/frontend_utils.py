# -*- coding: utf-8 -*-
"""前端契约测试的统一读取入口（HTML 壳 + app.css + app.js 入口 + js/*.js 功能模块）。

前端拆成多个同源静态文件后，契约测试仍按「整个前端产物」grep token：
`frontend_source()` 返回 index_v2.html + app.css + 所有 js/*.js 合并文本（按 HTML 中
<script> 的加载顺序），这样 token 在哪个文件里、模块怎么拆，都不影响测试语义。
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import List

WEB_DIR = Path(__file__).resolve().parents[1] / "src" / "web"


def html_shell() -> str:
    return (WEB_DIR / "index_v2.html").read_text(encoding="utf-8")


def css_bundle() -> str:
    return (WEB_DIR / "app.css").read_text(encoding="utf-8")


def script_sources() -> List[str]:
    """按 index_v2.html 中 <script src="…"> 的出现顺序返回相对路径（如 js/core.js、app.js）。"""
    return re.findall(r'<script\s+src="([^"]+)"\s*></script>', html_shell())


def js_files() -> List[Path]:
    """前端脚本文件列表（严格按 HTML 加载顺序；入口 app.js 在最后）。"""
    return [WEB_DIR / rel for rel in script_sources()]


def js_bundle() -> str:
    return "\n".join(p.read_text(encoding="utf-8") for p in js_files() if p.exists())


def frontend_source() -> str:
    parts = [html_shell(), css_bundle(), js_bundle()]
    return "\n".join(parts)
