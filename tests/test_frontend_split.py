# -*- coding: utf-8 -*-
"""前端拆分（三笔债之三）：HTML 壳 + app.css + 入口 app.js + js/*.js 功能模块与 CSP 收紧测试。

拆分历程：
  1. 2026-12-17 第一刀：index_v2.html 3,780 行单文件（CSS 320 + JS 2,930 + HTML 530 全内联）
     → HTML 壳 + `app.css` + `app.js`，CSP `script-src` 收紧为 `'self'`；
  2. 2026-12-17 第二刀（JS 模块化）：`app.js` 2,972 行单文件 → 15 个按功能划分的
     `js/*.js`（core / sessions / messages / artifacts / chat / tasks / files / ops / account /
     task-history / orgs / admin / prompts / apps / budget）+ 120 行入口 `app.js`（事件绑定与启动）。
     仍是无构建步骤的经典脚本（同序加载、共享全局作用域）；
  3. 2026-12-17 第三刀（行内样式清零）：HTML/JS 里的 `style="..."` 全部迁成 `app.css` 工具类/组件类，
     显隐统一 `hidden` 属性（`[hidden]{display:none !important}`），动态宽高改 `data-w`/`data-h` + CSSOM；
     CSP `style-src` 同步收紧为 `'self'`（与 `script-src` 一样不再有 `'unsafe-inline'`）。
"""
import re

from tests.frontend_utils import css_bundle, frontend_source, html_shell, js_bundle, js_files, script_sources


def test_index_shell_has_no_inline_code_and_references_assets():
    shell = html_shell()
    js, css = js_bundle(), css_bundle()
    refs = script_sources()

    # 壳只引用同源相对路径（挂在 / 与 nginx /mj/ 前缀下都能解析到）
    assert '<link rel="stylesheet" href="app.css">' in shell
    assert refs, "壳里没有 <script src> 引用"
    assert refs[-1] == "app.js", "入口 app.js 必须最后加载（共享全局作用域，依赖前面模块）"
    assert len(refs) >= 16, refs
    for rel in refs:
        assert not rel.startswith(("/", "http://", "https://", "//")), rel
        assert (js_files()[refs.index(rel)]).exists(), rel

    # 不再有内联 <style> / 内联 <script> 块（所有 <script> 都是外链标签）
    assert "<style" not in shell
    assert not re.search(r"<script(?![^>]*\bsrc=)[^>]*>", shell), "存在内联脚本块"
    assert len(re.findall(r"<script\b", shell)) == len(refs)
    assert shell.count("</script>") == len(refs)
    # 无内联事件处理器 / javascript: 伪协议（否则 script-src 'self' 会被绕过/阻断）
    assert not re.search(r"\son[a-z]+\s*=\s*['\"]", shell, re.I)
    assert "javascript:" not in shell.lower()
    # 无行内 style 属性（第三刀：全部迁 class / hidden 属性，style-src 'self' 才成立）
    assert not re.search(r"\sstyle\s*=", shell, re.I)
    assert 'style="' not in js and "style='" not in js

    # 静态资源内容真实存在且各自独立
    assert len(js.splitlines()) > 2000 and "function send" in js and "const K = 'mj_api_key'" in js
    assert len(css.splitlines()) > 250 and ":root{" in css and ".taskbar{" in css
    assert "<style" not in js and "<script" not in js
    # HTML 壳显著变小（原 3,780 行 → 540 行左右）
    assert len(shell.splitlines()) < 800, len(shell.splitlines())

    # 统一读取入口覆盖全部产物
    merged = frontend_source()
    for part in (shell, css, js[:200]):
        assert part[:120] in merged


def test_js_modules_split_and_load_order():
    """JS 模块化的结构守卫：文件集合 / 加载顺序 / 单文件规模 / 服务端白名单四处一致。"""
    from src.api import server as S

    refs = script_sources()
    disk = sorted(p.name for p in (S.WEB_DIR / "js").glob("*.js"))

    # 1) 磁盘上的 js/*.js 集合 == 服务端白名单 _JS_MODULES == 壳里引用的 js 模块集合
    assert disk == sorted(f"{m}.js" for m in S._JS_MODULES), (disk, S._JS_MODULES)
    assert refs == [f"js/{m}.js" for m in S._JS_MODULES] + ["app.js"], refs
    assert set(S._WEB_ASSETS) == {"app.css", "app.js"} | {f"js/{m}.js" for m in S._JS_MODULES}
    for rel in refs:
        assert S._WEB_ASSETS[rel].startswith("application/javascript"), rel

    # 2) 入口 app.js 只做事件绑定与启动；业务函数在模块里
    entry = (S.WEB_DIR / "app.js").read_text(encoding="utf-8")
    assert "事件绑定" in entry and "if(key) boot();" in entry
    assert len(entry.splitlines()) < 200, len(entry.splitlines())
    assert "function send" not in entry and "function boot" not in entry
    # 核心模块承载共享状态与 infra
    core = (S.WEB_DIR / "js" / "core.js").read_text(encoding="utf-8")
    for token in ("const K = 'mj_api_key'", "const $ = id =>", "const api = async", "async function boot()"):
        assert token in core, token

    # 3) 每个模块都带拆分头注释（序号连续 1..N），且单文件不过大（防又长回单文件）
    for i, m in enumerate(S._JS_MODULES, 1):
        text = (S.WEB_DIR / "js" / f"{m}.js").read_text(encoding="utf-8")
        assert f"app.js 拆分模块 {i}/{len(S._JS_MODULES)}" in text, m
        assert len(text.splitlines()) < 450, (m, len(text.splitlines()))
    sizes = [(S.WEB_DIR / "js" / f"{m}.js").stat().st_size for m in S._JS_MODULES]
    assert sum(sizes) > 100_000, sum(sizes)

    # 4) 合并文本保持原始行为 token 不缺（关键字覆盖各主要功能域）
    js = js_bundle()
    for token in ("function streamSend", "async function send(", "async function trackTask",
                  "function renderMarkdown", "async function renderOpsOverview",
                  "async function orgCreate", "async function admLoadUsers",
                  "async function admLoadPrompts", "async function admLoadApps",
                  "async function admLoadBudgets", "async function upload"):
        assert token in js, token


def test_static_assets_served_with_security_headers():
    from fastapi.testclient import TestClient
    from src.api.server import app

    with TestClient(app) as client:
        r_html = client.get("/")
        assert r_html.status_code == 200
        assert '<script src="js/core.js"></script>' in r_html.text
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
        assert "style-src 'self';" in csp and "unsafe-inline" not in csp

        # 入口 + 全部功能模块脚本：200 / JS 类型 / 安全头齐全
        for rel in script_sources():
            r_js = client.get("/" + rel)
            assert r_js.status_code == 200, (rel, r_js.status_code)
            assert "javascript" in r_js.headers["content-type"], rel
            assert r_js.headers.get("x-content-type-options") == "nosniff", rel
            assert r_js.headers.get("referrer-policy") == "no-referrer", rel
            assert r_js.headers.get("x-frame-options") == "DENY", rel
            csp_js = r_js.headers.get("content-security-policy", "")
            assert "script-src 'self';" in csp_js, rel
        r_core = client.get("/js/core.js")
        assert "const K = 'mj_api_key'" in r_core.text
        r_entry = client.get("/app.js")
        assert "if(key) boot();" in r_entry.text

        # 不在白名单的静态路径一律 404（只服务白名单，不拼用户路径）
        assert client.get("/app.map").status_code == 404
        assert client.get("/server.py").status_code == 404
        assert client.get("/js/nope.js").status_code == 404
        assert client.get("/js/core.css").status_code == 404
        assert client.get("/app.css/../server.py").status_code == 404


def test_csp_script_and_style_src_strict():
    from src.api import security as S

    csp = S.CSP_VALUE
    assert "script-src 'self';" in csp
    assert "style-src 'self';" in csp
    # 第三刀后 script-src 与 style-src 都不再需要 unsafe-inline
    assert "unsafe-inline" not in csp
    assert "行内样式" in (S.__doc__ or "") and "style-src" in (S.__doc__ or "")
    h = S.build_security_headers("/app.js")
    assert h["Content-Security-Policy"] == csp
    h2 = S.build_security_headers("/js/core.js")
    assert h2["Content-Security-Policy"] == csp
    h3 = S.build_security_headers("/")
    assert h3["Content-Security-Policy"] == csp
    # 静态资源不是 /v1/*，不强制 no-store（可缓存）
    assert "Cache-Control" not in h


def test_no_inline_style_attributes_and_utility_classes_defined():
    """第三刀守卫：HTML/JS 零 style 属性；显隐走 hidden 属性；CSS 提供对应工具类与 [hidden] 规则。"""
    shell = html_shell()
    js = js_bundle()
    css = css_bundle()

    # 1) 静态 HTML 与 JS 生成的 HTML 字符串里都没有 style 属性
    assert not re.search(r"\sstyle\s*=\s*[\"']", shell, re.I)
    assert not re.search(r"\sstyle\s*=\s*[\"']", js, re.I)
    # 也不用 setAttribute('style') / cssText 这类等价写法；显隐不再靠 .style.display
    assert "setAttribute('style'" not in js and 'setAttribute("style"' not in js
    assert "cssText" not in js and ".style.display" not in js

    # 2) 显隐统一 hidden 属性：HTML 初始隐藏用 hidden，JS 用 .hidden 切换
    assert shell.count(" hidden>") >= 12, shell.count(" hidden>")
    for el in ("app", "navAdmin", "orgDetailPanel", "admUserEdit", "admAppDetail", "admPromptDetail"):
        assert re.search(rf'id="{el}"[^>]*\bhidden\b', shell), el
    assert "$('app').hidden = false;" in js and "$('navAdmin').hidden" in js
    assert "panel.hidden = false" in js or "panel.hidden = " in js

    # 3) CSS 规则：隐藏规则 + 迁移后的工具类/组件类真实存在
    assert "[hidden]{display:none !important}" in css
    for cls in (".text-warn{", ".text-ok{", ".nowrap{", ".subpanel{", ".hero-bottom{",
                ".audit-all{", ".plan-editor{", ".fb-textarea{", ".fb-row{", ".plan-list{",
                ".task-detail-body{", ".mono-sm{", ".note-soft{"):
        assert cls in css, cls

    # 4) 动态宽高不再写 style 属性，改 data-w / data-h + applyDataDims（CSSOM）
    assert "applyDataDims" in js and "querySelectorAll('[data-w]')" in js
    assert 'data-h="' in js and 'data-w="' in js
    # 5) CSP 输出头同步收紧
    from src.api import security as S
    assert "style-src 'self';" in S.build_security_headers("/")["Content-Security-Policy"]
    assert "unsafe-inline" not in S.build_security_headers("/")["Content-Security-Policy"]
