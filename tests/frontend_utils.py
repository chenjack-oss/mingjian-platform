# -*- coding: utf-8 -*-
"""前端契约测试的统一读取入口（三笔债之三：单文件拆为 HTML 壳 + app.css + app.js）。

前端拆成多个同源静态文件后，契约测试仍按「整个前端产物」grep token：
`frontend_source()` 返回 index_v2.html + app.css + app.js 合并文本，
这样 token 在哪个文件里不再影响测试语义（避免「拆文件即改 15 个测试断言」的脆弱）。
"""
from __future__ import annotations

from pathlib import Path

WEB_DIR = Path(__file__).resolve().parents[1] / "src" / "web"


def frontend_source() -> str:
    parts = []
    for name in ("index_v2.html", "app.css", "app.js"):
        p = WEB_DIR / name
        if p.exists():
            parts.append(p.read_text(encoding="utf-8"))
    return "\n".join(parts)


def html_shell() -> str:
    return (WEB_DIR / "index_v2.html").read_text(encoding="utf-8")


def js_bundle() -> str:
    return (WEB_DIR / "app.js").read_text(encoding="utf-8")


def css_bundle() -> str:
    return (WEB_DIR / "app.css").read_text(encoding="utf-8")
