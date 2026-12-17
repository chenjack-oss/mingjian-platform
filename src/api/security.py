# -*- coding: utf-8 -*-
"""HTTP 安全响应头（企业级安全基线，2026-12-16 第二十二轮加固）。

## 为什么放在应用层而不是只靠 nginx

线上实测（nginx 反代 / 裸 uvicorn 两种形态都存在）响应只有 `Server` 与 `vary`，
一个安全头都没有 —— 安全头不该依赖「运维记得在 nginx 里 add_header」。
应用层中间件统一注入，纯函数 `build_security_headers()` 可离线单测，
策略不靠「起服务看一眼」验证。

## 覆盖的头与理由

| 头 | 值 | 挡什么 |
|----|----|--------|
| X-Content-Type-Options | nosniff | 浏览器把 JSON/文本嗅探成脚本执行（MIME 混淆 XSS） |
| X-Frame-Options | DENY | 被第三方页面 iframe 内嵌（点击劫持） |
| Content-Security-Policy | 见下 | 资源加载面收紧 + frame-ancestors 'none'（纵深防御） |
| Referrer-Policy | no-referrer | 跳转/外链时泄漏站内路径与参数 |
| Permissions-Policy | 关闭传感器/支付 | 页面被注入脚本后滥用浏览器能力 |
| Cross-Origin-Opener-Policy | same-origin | 隔离 window.opener 引用 |
| Cache-Control: no-store | 仅 /v1/* | 业务数据/配额/会话内容被中间缓存或浏览器缓存 |
| Strict-Transport-Security | 仅 HTTPS | 一年内强制 HTTPS（防 SSL 剥离） |

## 已知边界（诚实写清，不假装 CSP 是铁桶）

- 前端在 2026-12-17（三笔债之三）已把脚本/样式拆成同源静态文件 `/app.js`、`/app.css`、
  `js/*.js`，所以 `script-src` 收紧为 `'self'`（不再允许内联脚本/事件处理器；HTML 壳里也无内联
  `<script>`，并由测试守卫）。随后行内样式也已全部迁移：静态与 JS 生成的 `style="..."` 属性
  改成 `app.css` 里的工具类/组件类，显隐统一用 `hidden` 属性与 `[hidden]{display:none !important}`，
  动态宽高（运营看板柱状图）改为 `data-w`/`data-h` + CSSOM 赋值 —— 故 `style-src` 同步收紧为
  `'self'`（无 `'unsafe-inline'`，CSSOM 逐属性赋值不受 CSP style-src 限制）。
- **不设** `Cross-Origin-Resource-Policy: same-origin`：显式配置 CORS 白名单时
  CORP 会把白名单来源的跨源读取也挡掉，与 CORS 策略冲突（有意的取舍）。
- HSTS 只在请求为 HTTPS 时下发：HTTP 明文部署下没有意义（浏览器忽略），
  反向代理终止 TLS 时需传 `X-Forwarded-Proto: https`（nginx 默认会传）。
"""
from __future__ import annotations

from typing import Dict

# CSP：前端资源全部同源（无外链 CDN/字体），所以默认只允许 'self'；
# data: 只给 img/font（favicon 是 data:image/svg+xml 内联）。
CSP_VALUE = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self'; "
    "img-src 'self' data:; "
    "font-src 'self' data:; "
    "connect-src 'self'; "
    "object-src 'none'; "
    "base-uri 'self'; "
    "form-action 'self'; "
    "frame-ancestors 'none'"
)

HSTS_VALUE = "max-age=31536000; includeSubDomains"

# 所有响应都带的头（与路径无关）
BASE_HEADERS: Dict[str, str] = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": CSP_VALUE,
    "Referrer-Policy": "no-referrer",
    "Permissions-Policy": ("geolocation=(), microphone=(), camera=(), "
                           "payment=(), usb=()"),
    "Cross-Origin-Opener-Policy": "same-origin",
}


def is_https_request(scheme: str = "", forwarded_proto: str = "") -> bool:
    """判断请求是否 HTTPS：直连看 scheme，反代看 X-Forwarded-Proto（取第一个值）。

    为什么取第一个：多级代理链是逗号分隔的 `https, http`，最左是原始客户端协议。
    """
    if (scheme or "").strip().lower() == "https":
        return True
    proto = (forwarded_proto or "").split(",")[0].strip().lower()
    return proto == "https"


def build_security_headers(path: str = "", *, https: bool = False) -> Dict[str, str]:
    """按路径与协议生成安全响应头（纯函数，直接可测）。

    - /v1/* 接口响应额外加 `Cache-Control: no-store`（不缓存业务数据；SSE 自己已设
      no-cache，中间件用 setdefault 不会覆盖它）。
    - HTTPS 请求才下发 HSTS。
    """
    headers = dict(BASE_HEADERS)
    if (path or "").startswith("/v1/"):
        headers["Cache-Control"] = "no-store"
    if https:
        headers["Strict-Transport-Security"] = HSTS_VALUE
    return headers
