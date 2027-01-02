# 安全说明（Security）

明辨平台是一个「个人工作区 + 组织租户」叠加式的多用户 AI 中台。本文档说明**已实现的安全控制、生产部署检查清单、以及仍然存在的已知边界** —— 只写代码里真的有的东西，不把规划当现状。

## 1. 漏洞报告

- 请通过 GitHub 仓库的 **Security Advisory（私密上报）** 或私信维护者提交，不要在公开 Issue 里贴真实 Key、管理员令牌、服务器 IP 或复现用的业务数据。
- 报告请包含：受影响接口/版本、复现步骤、影响判断。确认后会在修复并合并后再公开细节。

## 2. 安全模型（信任边界）

- **身份**：一切业务接口默认要求 API Key（`Authorization: Bearer` 或 `X-API-Key`），缺 Key 401；匿名访问只能靠 `MJ_ALLOW_ANONYMOUS=1` 显式打开（默认关，生产禁止开）。
- **权限判定不信 Agent 自称**：ABAC + ReBAC 只用「服务端凭据解出的 user 记录 + 目标资源记录」判定，不采信模型输出的身份声明（防 prompt 注入越权）。
- **租户上下文（`X-Org-Id`）**：服务端校验当前用户是该组织成员后才生效，非成员/不存在统一 403（不泄漏组织是否存在）。**真实多租户生产环境应由网关注入并剥离客户端同名头**，不要在公网直连时信任客户端自带的 `X-Org-Id` 作为数据隔离依据（当前它约束的是配额与用量归属，不承担全量数据隔离）。
- **管理接口**：需要 `X-Admin-Token`（`MJ_ADMIN_TOKEN`，常量时间比较）；未配置即整体关闭（fail-closed），不是放行。

## 3. 已实现的控制

| 领域 | 实现 |
|---|---|
| 认证与密钥 | API Key 仅存 sha256、明文只显示一次；Key 过期（`MJ_KEY_TTL_DAYS`）；轮换宽限期（旧 Key 进 `prev_key_hash` 并限时失效）；停用用户立即 401 |
| 接入方应用 | `apps` + `app_keys`：应用凭证独立前缀 `mj_app_`，可多把/带 label/过期/宽限期轮换/吊销/最后使用时间；scope 最小权限（`chat/files/usage/memory`），缺 scope 403，**管理类接口对应用凭证一律 403**（仅 `/v1/me` 等只读元信息豁免）；应用级每日配额独立记账；停用应用或其 owner 立即 401 |
| 授权 | `src/authz/`：ABAC（属性：部门 `dept_id` / 角色 / 密级 1~3 / 文档 `owner_id`，`can_access` 四规则：owner / 公开 / 同部门且密级达标 / hr·admin 跨部门且密级达标，未知角色密级兜底 1 fail-closed）+ ReBAC（`reports_to` 上级看下级，BFS 深度 6，Redis 缓存 TTL 300s，挂了回退实时遍历；`invalidate_chain` 在成员移除/调部门/改鉴权字段时主动清本人及祖先管理者缓存）；Tool Gateway 三级鉴权（工具白名单默认拒 / 文档密级 / 参数归属）；写操作二次确认 token 绑参数指纹（sha256 前 16 位，TTL 300s，单次消费）；**知识库检索身份透传**（`capabilities/rag_identity.py`：HTTP `X-User-*` 头 / MCP `user_*` 参数由服务端从 ContextVar+DB 注入并覆盖模型自报值，只注入 schema 存在的字段；`MJ_AGENTIC_RAG_API_KEY` 以 `X-API-Key` 调 RAG 业务接口） |
| 配额与限流 | 令牌桶速率限流（按 user，Redis 缺席时有界本地桶兜底）；两层每日配额硬限流（个人配额 + 组织共享池，UTC 日界，429 带 `Retry-After` 与分层 `X-Quota-*` / `X-Org-Quota-*` 头）；拒绝按 `scope × dimension` 记 Prometheus `mj_quota_exceeded_total` |
| 传输与浏览器侧 | CORS 可配置（`MJ_ENV=production` 且未配 `MJ_CORS_ORIGINS` 时 fail-closed；跨源方法与请求头白名单收敛）；安全响应头：`X-Content-Type-Options: nosniff`、`X-Frame-Options: DENY`、CSP（`script-src 'self'` + `style-src 'self'`，均无 unsafe-inline、无行内 style 属性 / `frame-ancestors 'none'` / `object-src 'none'` / `base-uri 'self'` / `connect-src 'self'`）、`Referrer-Policy: no-referrer`、`Permissions-Policy` 关闭传感器/支付、`Cross-Origin-Opener-Policy: same-origin`；前端拆为 HTML 壳 + 白名单静态资源 `/app.css` `/app.js` `/js/{name}`（15 个功能模块，不拼用户路径，无路径穿越）；`/v1/*` 响应 `Cache-Control: no-store`；HTTPS 请求（含反代 `X-Forwarded-Proto: https`）下发 HSTS |
| 输入与文件 | 上传单文件上限（`MJ_MAX_UPLOAD_MB`，API 层**分块读、超限立刻 413**，不再先整包读进内存） + 单用户存储总量配额（`MJ_STORAGE_QUOTA_MB`，默认 500MB，**上传原件与 `write_document` 生成产物共用同一额度**：上传超额 413 不落盘不记账、产物超额拒写不落盘；`GET /v1/files` 返回 `storage` 已用/上限/剩余及 `upload_bytes`/`artifact_bytes` 分解；0=不限）；产物列表 `GET /v1/sessions/{id}/artifacts` 只列本会话 `.md` 产物并排除上传原件，`DELETE /v1/sessions/{id}/artifacts/{name}` 单删文件 + 写 `artifact_delete` 审计并立即释放配额（校验复用下载的 `resolve_artifact_path`，上传原件冒名/路径穿越统一 404，删会话/一键清空仍整体释放）；列表接口 limit 统一收敛（会话/文件 1~500、任务 1~200，负数不再等价无限制）；**上传类型白名单**（只收解析链路支持的文本/办公文档，其余 400 不落盘）；文件名净化（basename、控制/文件系统保留字符替换、按 UTF-8 字节上限 180 截断防超 255 字节路径上限）+ 产物下载路径穿越校验 + 会话归属校验；上传原件下载固定 `application/octet-stream` + `Content-Disposition: attachment`（防 .html/.svg 同源内联渲染）；生成产物写入前过同步输出闸门、下载时按当前策略重判（见下）；下载/产物不返回服务器绝对路径；Markdown 渲染前端转义（防 XSS） |
| 数据治理与隐私 | 会话删除级联清理消息/反馈/上传文件/异步任务/派生长期记忆/记忆提取进度 + 磁盘会话目录 + 引用注册表，写 `session_delete` 审计；文件删除限存储根内并写 `file_delete` 审计；用户自助导出 `GET /v1/me/export`（不含 Key 哈希与服务器路径、只含本人数据；tasks/entities/memories/feedback 有单次上限，超出时用 `totals`/`truncated` 显式标注、不静默截断）与一键清空 `POST /v1/me/purge`（必须 `confirm=DELETE`，清个人工作区，保留账号/Key/用量账本/审计日志），写 `data_purge` 审计；两接口仅用户 Key 可用，应用凭证 403 |
| 内容安全与 PII（D8-9） | 输入/输出双向闸门：PII（手机号/身份证/银行卡/邮箱/座机）规则检测 + 校验位（GB 11643 / Luhn / 日期合法性），默认 `mask` 占位符脱敏（原文不进模型、不进 messages、不进 trace/标题；输出侧同步/流式/缓存命中/续跑全通道脱敏）；`block` 时输入 400 不落库不删历史、输出替换固定文案且不写缓存；违规词表（`MJ_CONTENT_BLOCKLIST`）与可选外部审核网关（`MJ_MODERATION_URL`，**送审前先本地脱敏**，原始 PII 不出网；故障 fail-open/fail-closed 可配）；流式输出用 `StreamMasker` 跨 chunk 脱敏防拆分泄漏；拦截审计 `content_blocked` 只记 direction/reason/hits 计数，绝不写原文或命中词；指标 `mj_content_gate_total{direction,action,kind}`；管理只读视图 `/v1/content-gate/config`、`/v1/content-gate/audit` |
| 审计与留痕 | `audit`（业务操作：建用户/改用户/轮换 Key/任务/组织/部门/配额等）+ `audit_logs`（权限决策 allow/deny 含原因）；管理员审计需显式 `all=1`，普通用户传 `all=1` 返回 403 不静默降级 |
| 可观测 | Prometheus `/metrics`（HTTP、工具 allow/deny、四层权限拒绝、配额拒绝、预算使用率、内容闸门动作、记忆注入、LLM、预检索冗余）；Langfuse 全链路 trace（缺 Key 自动 no-op + 本地 JSONL 兜底）；`/health` 如实上报各组件 on/off/down。**`/metrics` 生产访问控制（2026-12-18）**：`MJ_ENV=production/prod` 时仅放行「容器内直连抓取（私网/回环来源且无 `X-Forwarded-For`/`X-Real-IP`/`X-Forwarded-Proto` 转发头）」或「正确管理员令牌（`X-Admin-Token` / `Authorization: Bearer`，常量时间比较）」，经 nginx 的 `/mj/metrics` 匿名访问 403，非生产保持开放 | |
| CI 保障 | `pytest tests/` + `python -m tests.run_scripts`（13 个脚本式自检，含权限/熔断/密钥过期/平台加固/Agentic RAG 桥）+ `scripts/security_eval.py --offline`（危险能力门控 + 权限白名单回归）+ 密钥形态扫描（`sk-...` / `AKIA...` 不得进仓 ） |

## 4. 生产部署检查清单

- [ ] `MJ_ENV=production`
- [ ] `MJ_ADMIN_TOKEN` 为高强度随机值，且不在仓库/镜像里
- [ ] `MJ_ALLOW_ANONYMOUS=0`
- [ ] `MJ_CORS_ORIGINS` 显式列前端来源（同源部署可留空，此时 fail-closed 拒绝跨源）
- [ ] HTTPS 终止在 nginx 等网关层，并传 `X-Forwarded-Proto: https`（HSTS 才会下发）
- [ ] 网关层注入并剥离 `X-Org-Id`（若对外暴露租户上下文）
- [ ] `.env` 不入库（已 `.gitignore`）；数据库口令非默认值
- [ ] 定期轮换 API Key 与管理员令牌（管理后台可一键轮换，旧 Key 有宽限期）
- [ ] 若 Agentic RAG 服务端配置了 `RAG_API_KEY`，明辨 api / worker 需设同值 `MJ_AGENTIC_RAG_API_KEY`（docker compose 由同一 `RAG_API_KEY` 注入），否则 `/agent/query` 返回 401；未配置时留空即可

## 5. 已知边界与未覆盖（诚实披露）

- **知识库检索的 chunk 级过滤仍取决于 Agentic RAG 侧（架构边界，2026-12-17 决策；2027-01-02 更新）**：明辨侧三条检索通道（HTTP `/agent/query`、MCP 预检索 `kb_lookup`、`kb_*` 工具）已统一由服务端透传当前用户身份（`userId/role/dept/clearance` 四元组，覆盖模型自报值，防 prompt 注入伪造 `role=hr`），并支持用 `X-API-Key`（`MJ_AGENTIC_RAG_API_KEY`）调 RAG 业务接口；但文档/片段的 `owner/dept/secret_level` ACL 字段与过滤逻辑仍在 Agentic RAG 仓（需其建文档级 ACL 模型 + 重索引），明辨侧不单独决定可见性，RAG 未启用 ACL 时身份只记录不拦截（见 `docs/QA_SMALL_ISSUES.md`）。
- **CSP `script-src` / `style-src` 均已收紧为 `'self'`（2026-12-17 前端三刀）**：前端已是 HTML 壳 + `/app.css` + 入口 `/app.js` + 15 个 `js/*.js` 功能模块；静态壳与 JS 生成 HTML 中的 `style="..."` 行内属性全部迁为 `app.css` 工具类/组件类，显隐统一 `hidden` 属性，动态宽高用 `data-w`/`data-h` + CSSOM 赋值，故 `style-src` 不再需要 `'unsafe-inline'`（`img-src`/`font-src` 仍允许 `data:` 给 favicon 内联 SVG）；CSSOM 逐属性赋值（如 `el.style.height`）不受 CSP `style-src` 限制，属浏览器规范行为。
- **配额是「入口检查 + 完成记账」**：并发在途请求可能造成 ≤ 并发数量级的瞬时越界，不做分布式预占/令牌预留。
- **应用 Key 以 owner 用户身份访问其工作区**：同一 owner 的多个应用共享 owner 的会话/文件/记忆数据域（应用级独立边界是凭证/scope/配额/用量/成本/审计，不是数据所有权隔离）；应用管理目前仅平台管理员（`X-Admin-Token`）可操作，未开放用户自助创建。
- **API 文档端点在非生产环境公开，生产环境关闭（2026-12-17）**：此前线上 `/mj/docs` 匿名 200（FastAPI 文档端点挂应用根路径，被 nginx 原样代理）——现在 `MJ_ENV=production/prod` 时 `docs_url`/`redoc_url`/`openapi_url` 全为 `None`（本地/测试保留便于开发）。未设 `MJ_ENV` 的部署仍默认开放，公网部署请确保设置 `MJ_ENV=production`。
- **`/health` 公开组件状态与少量内部地址**（如内部 RAG 地址、模型供应商端点，不含任何密钥）：便于探活，但也暴露了拓扑轮廓；对公网敏感部署建议在网关层限制访问或后续拆分精简/管理员两套视图。
- **审计日志暂无自动轮转/保留策略**：持续增长，生产需按合规要求配置归档与保留期。
- **写操作确认 token 为进程内存储**：多 worker 部署下需 sticky session 或迁到 Redis（当前单机单 worker 形态可用）。
- **内容安全闸门是确定性规则而非语义模型**：PII 检测只认「格式可确认」的号码（校验位/边界），全角数字、中间插符号拆写的号码、图片/PDF 里的 PII、只提片段（如「尾号 1234」）会漏检；违规词表是字面子串匹配，不懂同义改写/谐音/拼音，默认空。需要语义级内容审核时必须配置 `MJ_MODERATION_URL`（外部审核网关，送审文本为本地脱敏后的版本）。
- **闸门覆盖范围（2026-12-17 更新）**：已覆盖对话输入/输出（含流式、缓存命中重判、断点续跑）、异步任务入口、上传文件解析后进上下文的文本（输出侧，原始文件不改写）、反馈备注与标签（提交时输入侧，含外部审核）、记忆列表 `/v1/memories` 返回值、记忆注入提示词与记忆写入（脱敏后入库 / 命中拦截则不写入）、异步任务历史结果重放（`GET /v1/tasks/{id}` / retry / resume / eager 复用，按当前策略重判，不改库内原文）、**生成产物 Markdown**（`write_document` 写入前过同步输出闸门：block 不落盘、mask 脱敏后写；历史产物下载时按当前策略重判，mask 返回脱敏文本、block 返回 451，库内原件不改写）；**仍未覆盖**：`/v1/me/export`（本人数据导出按原件语义返回）、上传原件下载（用户上传的自己的原件保持原样，不做二次脱敏）、跨会话历史消息与 RAG 文档中既有的 PII 不追溯清洗。
- **外部审核网关故障降级**：默认 `MJ_MODERATION_FAIL_OPEN=1`（可用性优先，此时内容审核实际失效但会记 `mj_content_gate_total{action="error",kind="moderation"}` 并配 `ModerationErrorSpike` 告警）；合规严格场景应设为 `0`（fail-closed，故障时拒绝请求）。无独立熔断/半开，只有超时（默认 3s）。
- **异步任务（Celery worker）不携带输入闸门摘要**：输入在派发时已脱敏并写入任务记录，worker 只做输出闸门，`meta.safety.input` 只在同步/流式响应的 `meta` 中出现。
- **数据清除范围边界**：一键清空只删个人工作区（会话/消息/反馈/上传文件/任务/个人记忆/记忆提取进度）及用户存储目录；账号与 API Key、用量账本、审计日志、组织/应用配置、实体登记表保留；Redis 语义缓存靠 TTL 过期不逐条失效；运行中异步任务行随会话删除，worker 后续落库失败留日志。
- **没有独立的安全扫描/依赖漏洞扫描流水线**（除密钥形态扫描外），依赖升级靠人工评审。
