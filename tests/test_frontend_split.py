# -*- coding: utf-8 -*-
"""前端单文件拆分（三笔债之三）：HTML 壳 + app.css + app.js 静态资源与 CSP 收紧测试。

背景：index_v2.html 曾是 3,780 行单文件（CSS 320 行 + JS 2,930 行 + HTML 530 行全内联），
加页面=全文插入、改样式/脚本无法独立缓存与灰度；CSP 的 script-src 也只能带 'unsafe-inline'。
本轮抽出 `src/web/app.css` / `src/web/app.js`，HTML 只留壳与相对路径引用，
CSP `script-src` 收紧为 `'self'`（style-src 因 100+ 行内 style 属性仍保留 'unsafe-inline'）。
"""
import re

from tests.frontend_utils import css_bundle, frontend_source, html_shell, js_bundle


def test_index_shell_has_no_inline_code_and_references_assets():
    shell = html_shell()
    js, css = js_bundle(), css_bundle()

    # 壳只引用同源相对路径（挂在 / 与 nginx /mj/ 前缀下都能解析到）
    assert '<link rel="stylesheet" href="app.css">' in shell
    assert '<script src="app.js"></script>' in shell
    # 不再有内联 <style> / <script> 块（唯一 <script 是外链标签）
    assert "<style" not in shell
    assert shell.count("<script") == 1 and shell.count("</script>") == 1
    assert "<script>" not in shell
    # 无内联事件处理器 / javascript: 伪协议（否则 script-src 'self' 会被绕过/阻断）
    assert not re.search(r"\son[a-z]+\s*=\s*['\"]", shell, re.I)
    assert "javascript:" not in shell.lower()

    # 静态资源内容真实存在且各自独立
    assert len(js.splitlines()) > 2000 and "function send" in js and "const K = 'mj_api_key'" in js
    assert len(css.splitlines()) > 250 and ":root{" in css and ".taskbar{" in css
    assert "<style" not in js and "<script" not in js
    # HTML 壳显著变小（原 3,780 行 → 530 行左右）
    assert len(shell.splitlines()) < 800, len(shell.splitlines())

    # 统一读取入口覆盖三份产物
    merged = frontend_source()
    for part in (shell, css, js[:200]):
        assert part[:120] in merged


def test_static_assets_served_with_security_headers():
    from fastapi.testclient import TestClient
    from src.api.server import app

    with TestClient(app) as client:
        r_html = client.get("/")
        assert r_html.status_code == 200
        assert '<script src="app.js"></script>' in r_html.text
        assert '<link rel="stylesheet" href="app.css">' in r_html.text
        assert "<style" not in r_html.text

        r_css = client.get("/app.css")
        assert r_css.status_code == 200, r_css.text
        assert r_css.headers["content-type"].startswith("text/css")
        assert ":root{" in r_css.text and ".taskbar{" in r_css.text
        assert r_css.headers.get("x-content-type-options") == "nosniff"
        csp = r_css.headers.get("content-security-policy", "")
        assert "script-src 'self';" in csp
        assert "script-src 'self' 'unsafe-inline'" not in csp

        r_js = client.get("/app.js")
        assert r_js.status_code == 200, r_js.text
        assert "javascript" in r_js.headers["content-type"]
        assert "const K = 'mj_api_key'" in r_js.text and "function send" in r_js.text
        assert r_js.headers.get("x-content-type-options") == "nosniff"
        assert r_js.headers.get("referrer-policy") == "no-referrer"

        # 不在白名单的静态路径一律 404（只服务 app.css / app.js，不拼用户路径）
        assert client.get("/app.map").status_code == 404
        assert client.get("/server.py").status_code == 404
        assert client.get("/app.css/../server.py").status_code == 404


def test_csp_script_src_strict_style_boundary_documented():
    from src.api import security as S

    csp = S.CSP_VALUE
    assert "script-src 'self';" in csp
    assert "script-src 'self' 'unsafe-inline'" not in csp
    # 诚实边界：HTML 仍有行内 style 属性 → style-src 仍允许 unsafe-inline（写在源码注释里）
    assert "style-src 'self' 'unsafe-inline';" in csp
    assert "行内样式" in (S.__doc__ or "")
    h = S.build_security_headers("/app.js")
    assert h["Content-Security-Policy"] == csp
    # 静态资源不是 /v1/*，不强制 no-store（可缓存）
    assert "Cache-Control" not in h
