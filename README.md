<div align="center">

# 明辨 · Mingjian Platform

**多租户 Agentic AI 中台**：四档路由 · 多智能体编排 · RAG 检索 · 工具网关 · 内容安全 · 预算配额 · 可观测与评测闭环

[![Python](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white&style=flat-square)](#)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.115+-009688?logo=fastapi&logoColor=white&style=flat-square)](#)
[![LangGraph](https://img.shields.io/badge/LangGraph-1.x-1C3C3C?style=flat-square)](#)
[![PostgreSQL](https://img.shields.io/badge/PostgreSQL-16-4169E1?logo=postgresql&logoColor=white&style=flat-square)](#)
[![Tests](https://img.shields.io/badge/tests-484%20passed-2ea44f?style=flat-square)](#质量与评测)
[![License](https://img.shields.io/badge/license-MIT-blue?style=flat-square)](LICENSE)

[快速开始](#快速开始) · [架构](#架构) · [核心特性](#核心特性) · [可观测性与告警](#可观测性与告警) · [质量与评测](#质量与评测) · [已知边界与决策](#已知边界与决策) · [交付记录](docs/DELIVERY_LOG.md)

</div>

---

明辨是一个**可运营、可治理、可审计**的企业级 AI 智能体中台：既能把「问一句、调工具、跑调研」跑顺，也把多租户权限、月度预算、内容安全、告警 Runbook、评测门禁与数据治理放在同一个仓里。后端为 FastAPI + LangGraph + Celery + PostgreSQL + Redis，前端是零构建的单页控制台。

## 核心特性

| 模块 | 能力 |
|---|---|
| **四档路由** | `direct` / `tool` / `rag` / `research` 四档 + `auto` 自动判断；可手动指定；简单问题走快模型快路径 |
| **智能体与工具** | LangGraph 执行核、子智能体编排（kb-analyst 等）、30 个工具的单一注册表；MCP 接入业务库（16 工具）与 Agentic RAG（HTTP 主通道 + MCP 兜底） |
| **模型与容错** | 10 个模型按请求切换；跨供应商主备降级、熔断、重试；`/health` 如实上报各依赖状态 |
| **异步与续跑** | Celery 长任务、SSE 流式、断点续跑（checkpoint + 心跳 + reaper）、工具副作用幂等保护 |
| **四层记忆** | 语义 / 情节 / 反思 / 实体图；BGE-M3 稀疏 + 稠密检索；写入前过闸门 |
| **租户与权限** | 组织 / 部门 / 成员 / 角色；ABAC（部门·角色·密级 + owner/公开 四规则）+ ReBAC（上级看下级）+ Tool Gateway 三级鉴权（工具 / 资源 / 参数）；三层配额（用户 / 组织 / 应用）；部门与应用月度预算 + 超预算动作（alert / downgrade / block） |
| **Prompt 资产化** | 7 个 prompt 资产生命周期管理：草稿 → 灰度（按用户分桶）→ 生产 → 回滚，`meta.prompt_versions` 逐轮留痕 |
| **内容安全** | 手机号 / 身份证 / 银行卡 / 邮箱 / 座机 + 词表双向闸门（mask / block），覆盖对话输入输出、上传文件文本、记忆读写、反馈备注、异步任务结果重放、生成产物写入与下载 |
| **可观测性** | Prometheus 指标 + Grafana 面板 + 8 条告警规则 + Alertmanager + 4 条 SLO + 逐条 Runbook |
| **评测闭环** | evalops 中台 HTTP 适配器零侵入接入；22 题分层子集；确定性指标门禁进入 CI |
| **数据治理** | 会话 / 文件 / 记忆删除级联清理（库 + 盘 + 记忆 + 实体图谱 + 审计）、个人数据导出 `/v1/me/export`（含会话/消息/文件/反馈/记忆/异步任务/实体；超出单次上限显式标注 `totals`/`truncated`，不静默截断）、一键清空 `/v1/me/purge`（孤实体一并回收） |
| **前端控制台** | 零构建 SPA：HTML 壳 + 1 个 CSS + 15 个 JS 模块；CSP `script-src 'self'; style-src 'self'` |

## 架构

```mermaid
flowchart LR
    subgraph Client["客户端"]
        UI["Web 控制台<br/>零构建 SPA"]
        SDK["API 调用方<br/>用户 Key / 应用 Key"]
    end

    NGINX["nginx<br/>/mj/ 反向代理"]
    API["FastAPI 路由层<br/>鉴权 · Pydantic · 异常映射"]
    SVC["services 服务层<br/>10 个域 · 0 repo 直连"]
    GATE["内容安全闸门<br/>PII · 词表 · 外部审核"]
    AG["LangGraph 执行核<br/>四档路由 · 子智能体 · 工具编排"]
    WK["Celery Worker<br/>异步长任务 · 断点续跑"]
    PG[("PostgreSQL<br/>业务 · 审计 · 记忆")]
    RD[("Redis<br/>语义缓存 · 限流 · Broker")]
    LLM["DeepSeek 主链路<br/>百炼备用 · 10 模型目录"]
    MCP["MCP 工具网关<br/>业务库 · 外部系统"]
    RAG["Agentic RAG<br/>KB 检索 · 深度调研"]
    OBS["Prometheus · Alertmanager · Grafana"]

    UI --> NGINX --> API
    SDK --> NGINX
    API --> SVC
    API -.-> GATE
    SVC --> PG
    SVC --> RD
    SVC --> WK
    SVC --> AG
    WK --> AG
    AG --> LLM
    AG --> MCP
    AG --> RAG
    API -.-> OBS
```

## 快速开始

### Docker Compose

```bash
cp .env.example .env      # 至少填 MJ_LLM_API_KEY、MJ_ADMIN_TOKEN
docker compose up -d --build
docker compose exec api python scripts/bootstrap.py admin   # 打印一次性 API Key（只显示一次）
# 打开控制台：http://localhost:8080/    （线上由 nginx 挂在 /mj/）
```

### 本地运行

```bash
python -m venv .venv
.venv/Scripts/python -m pip install -r requirements.txt   # Linux / macOS 用 .venv/bin/python
cp .env.example .env                                     # 本地默认 SQLite，只需填模型 Key
python scripts/bootstrap.py admin
python scripts/smoke.py
python -m uvicorn src.api.server:app --port 8000
```

可选依赖：`requirements-observe.txt`（Prometheus 指标）、`requirements-rag.txt`（BGE-M3 / FlagEmbedding）。

### 一次对话

```bash
KEY=mj_xxx
BASE=http://127.0.0.1:8000

curl -s -H "X-API-Key: $KEY" $BASE/v1/me

SID=$(curl -s -X POST -H "X-API-Key: $KEY" -H "Content-Type: application/json" \
      -d '{"title":"我的第一个会话"}' $BASE/v1/sessions \
      | python -c "import sys,json; print(json.load(sys.stdin)['session']['id'])")

curl -s -X POST -H "X-API-Key: $KEY" -H "Content-Type: application/json" \
     -d '{"content":"用三句话解释什么是 RAG","tier":"auto"}' \
     $BASE/v1/sessions/$SID/messages
```

## 接口一览

| 分组 | 端点（节选） |
|---|---|
| 健康与元信息 | `GET /health` · `GET /v1/me` · `GET /v1/tiers` · `GET /v1/models` · `GET /v1/meta` · `GET /metrics` |
| 会话与对话 | `POST /v1/sessions` · `POST /v1/sessions/{id}/messages` · `.../messages/stream` · `GET /v1/sessions/{id}/resume` · `POST /v1/messages/{id}/feedback` |
| 异步任务 | `POST /v1/tasks` · `GET /v1/tasks/{id}` · `POST /v1/tasks/{id}/retry` · `POST /v1/tasks/{id}/resume` · `DELETE /v1/tasks/{id}` |
| 文件与产物 | `POST /v1/sessions/{id}/files` · `GET /v1/files/{id}/download` · `DELETE /v1/files/{id}` · `GET /v1/sessions/{id}/artifacts` · `GET/DELETE /v1/sessions/{id}/artifacts/{name}` |
| 权限与配额 | `POST/GET /v1/users` · `POST /v1/users/rotate-key` · `GET/POST /v1/orgs` · `GET/PATCH /v1/orgs/{id}/quota` · 部门 CRUD |
| 应用与预算 | `GET/POST /v1/apps` · `POST /v1/apps/{id}/keys` · `GET /v1/apps/{id}/usage` · `GET /v1/budgets` · `GET /v1/orgs/{id}/budgets` |
| 内容安全 | `GET /v1/content-gate/config` · `GET /v1/content-gate/audit` |
| Prompt 资产 | `GET /v1/prompts` · `POST /v1/prompts/{key}/versions` · `.../promote` · `.../canary` · `POST /v1/prompts/{key}/rollback` |
| 数据治理 | `GET /v1/me/export` · `POST /v1/me/purge` · `GET /v1/usage` · `GET /v1/cost` · `GET /v1/stats/overview` · `GET /v1/audit` |
| 静态控制台 | `GET /` · `GET /app.css` · `GET /app.js` · `GET /js/{module}` |

> 鉴权：用户接口用 `X-API-Key: mj_...`；管理接口用 `X-Admin-Token`；应用接口用 `mj_app_...`。生产环境（`MJ_ENV=production`）关闭 `/docs`、`/redoc`、`/openapi.json`。

## 安全与权限

- **信任边界**：鉴权入参永远是服务端从 DB 解出的用户与资源记录，不接受 Agent 自称的角色
- **知识库检索身份透传**：`capabilities/rag_identity.py` 从请求 ContextVar(user_id) + DB 用户记录取身份，三处通道统一注入——HTTP 主通道 `/agent/query` 发 `X-User-Id/Role/Dept/Clearance` 头、MCP 预检索 `kb_lookup` 传 `user_id/user_role/user_dept/user_clearance`、`kb_*` 工具调用前**覆盖模型传入的同名字段**（防 prompt 注入自称 `role=hr`）；只注入工具 `args_schema` 里存在的字段以兼容旧 server；显式 `secret_clearance` 一并透传，避免「明辨密级 1 的员工在 RAG 被按角色推成 2」两边口径倒挂；无当前用户（离线/单测）不携带，行为与改造前一致；`MJ_AGENTIC_RAG_API_KEY` 配了就以 `X-API-Key` 调 RAG 业务接口
- **应用绑定组织一致性**：创建/改绑应用要求 owner 是该组织成员（非成员 400 不落库）；成员被移出组织时其名下绑定该组织的应用自动解绑为个人应用（返回 `apps_unbound` 并写审计）；`resolve_tenant` 对历史脏绑定（owner 非成员）读侧回落个人工作区，不进入组织租户上下文、不消耗组织共享池
- **ABAC 属性 + 四规则**：部门 `dept_id` · 角色 `employee / manager / hr / admin` · 密级（`secret_level` vs `secret_clearance` 1/2/3）· 文档 `owner_id`；`can_access` 四条规则（owner / 公开 / 同部门且密级达标 / hr·admin 跨部门且密级达标）；未知角色密级上限兜底 1（fail-closed）。⚠️ 已知边界：`documents.org_id` 字段已存但 `can_access` 暂未比较文档所属组织与用户当前租户——跨租户隔离目前靠入口 `X-Org-Id` 成员校验、配额/预算按组织记账、审计 org_id 与缓存 key 带 uid
- **ReBAC**：上级看下级（`is_manager_of`），下级集合缓存 TTL 300s，BFS 深度上限 6；Redis 挂掉回退实时遍历不降级；`invalidate_chain(uid)` 沿 `reports_to` 向上清「本人 + 所有祖先管理者」的 `mj:rebac:down:*` 缓存（深度上限 6、成环安全），移除组织成员 / 调整部门 / 管理员改用户 `role·dept_id·status·secret_clearance` 时触发，不再只靠 TTL 兜底
- **Tool Gateway 三级**：工具白名单 → 资源级 `doc_id` 校验 → 参数级（只能查自己的数据）；拒绝不抛异常，返回 `denied` 让模型收敛；分层拒绝指标 `mj_authz_denied_total{level}`
- **Web 安全**：CSP（`script-src 'self'; style-src 'self'`，无 `unsafe-inline`）、nosniff、X-Frame-Options、Referrer-Policy、Permissions-Policy、COOP；CORS 生产 fail-closed；密钥形态扫描进 CI
- **指标端点**：生产环境 `/metrics` 仅放行容器内直连抓取（私网/回环且无反向代理转发头）或正确管理员令牌（`X-Admin-Token` / `Bearer`）；经 nginx 的 `/mj/metrics` 匿名访问返回 403
- **内容闸门**：输入 / 输出双向，PII 与违规词命中按动作 mask / block，外部审核网关失败可配 fail-open / fail-closed，审计不含原文；生成产物 `write_document` 写入前过同步闸门、历史产物下载按当前策略重判（block 返回 451）
- **文件与产物**：上传类型白名单（只收解析支持的文本/办公文档）+ 单文件分块读超限即 413 + 个人存储总量配额（`MJ_STORAGE_QUOTA_MB` 默认 500MB；**上传原件与生成产物共用同一份额度**，超额时上传 413 不落盘、`write_document` 拒写不落盘；`GET /v1/files` 返回 `storage` 已用/上限/剩余及 `upload_bytes`/`artifact_bytes` 分解；删会话/清空即释放；**产物可单独删除**：`GET /v1/sessions/{id}/artifacts` 列出当前会话产出（排除上传原件），`DELETE /v1/sessions/{id}/artifacts/{name}` 删文件 + `artifact_delete` 审计并立即释放配额；控制台会话顶部产物栏可逐个下载/删除）；上传原件下载固定 `application/octet-stream` 附件；产物下载强制 attachment
- **列表边界**：`/v1/sessions`、`/v1/files`、`/v1/tasks` 的 `limit` 统一收敛到 1~500/1~500/1~200（默认 200/200/50），负数/超大值不再无界拉全表；`/v1/me/export` 走 repo 层不受列表上限影响

完整安全模型、加固清单与披露边界见 [SECURITY.md](SECURITY.md)。

## 可观测性与告警

观测栈为可选 overlay（默认不随主 compose 启动）：

```bash
docker compose -f docker-compose.yml -f docker-compose.observability.yml up -d
# Prometheus http://localhost:9090/alerts · Alertmanager http://localhost:9093 · Grafana http://localhost:3300
# 端口只绑 127.0.0.1；远程看走 SSH 隧道：
#   ssh -L 3300:127.0.0.1:3300 -L 9090:127.0.0.1:9090 -L 9093:127.0.0.1:9093 ubuntu@<host>
```

### SLO

| SLO | SLI 口径 | 目标 | 对应告警 |
|---|---|---|---|
| API 可用性 | `1 − 5xx / 全部请求`（30 天滚动，4xx / 429 不计） | **≥ 99.5% / 月**（错误预算 ≈ 3.6h / 30d） | `Http5xxRateHigh` |
| 对话延迟 | 非流式消息接口 P95（10 分钟窗口） | **≤ 30s** | `ChatLatencyP95High` |
| 模型调用可靠性 | `1 − error / total`（`mj_llm_calls_total`） | ≥ 99% / 5min 稳态 | `LlmCallErrorRateHigh` |
| 成本预算达成 | 已配月度预算的部门 / 应用月末使用率 | **0 个主体击穿预算**（80% 预警） | `BudgetWarn80` / `BudgetExceeded100` |

### 告警规则（5 类 8 条）

| 类别 | 告警 | 级别 | 触发条件 |
|---|---|---|---|
| 预算 | `BudgetWarn80` | warning | 使用率 ∈ [80%, 100%) 持续 10m |
| 预算 | `BudgetExceeded100` | critical | 使用率 ≥ 100% 持续 5m |
| 配额 | `QuotaDeniedSpike` | warning | 10 分钟配额拒绝 > 5 且持续 5m（`scope=user / org / app`） |
| 可用性 | `Http5xxRateHigh` | critical | 5xx 占比 > 2% 持续 5m（流量 > 3 req/min） |
| 可用性 | `LlmCallErrorRateHigh` | warning | LLM 调用错误率 > 10% 持续 5m（调用 > 1.2 req/min） |
| 延迟 | `ChatLatencyP95High` | warning | 非流式消息接口 P95 > 30s 持续 10m（流量 > 1.2 req/min） |
| 安全 | `ContentGateBlockedSpike` | warning | 10 分钟内容闸门 block > 10 且持续 5m |
| 安全 | `ModerationErrorSpike` | warning | 外部审核网关降级 > 3 次 / 10 分钟且持续 5m |

<details>
<summary>展开 8 条 Runbook（看什么 / 处置 / 恢复判据）</summary>

<a id="runbook-budgetwarn80"></a>
#### `BudgetWarn80` · 预算 80% 预警
- **看什么**：`GET /v1/budgets`（管理员）或 `/v1/orgs/{org_id}/budgets`，按 `subject / id / dimension` 定位是应用还是部门、token 还是成本；`GET /v1/apps/{id}/usage` 看用量构成。
- **处置**：增长合理 → 调高 `budget_tokens` / `budget_cny`；增长异常 → 按 usage 的 `app_id` / `key_prefix` 找来源；成本预警而 token 不近上限 → 查 `MJ_LLM_PRICE_*` 单价配置是否漂移。
- **恢复判据**：使用率回落 < 80%，或预算调整后 ratio < 0.8（告警自动 resolve）。

<a id="runbook-budgetexceeded100"></a>
#### `BudgetExceeded100` · 超预算 100%
- **看什么**：该主体 `budget_action`（`alert` 只告警 / `downgrade` 强制走廉价模型并跳过缓存 / `block` 直接 429）、`mj_budget_action_total{subject,action}`。
- **处置**：立即止血 → `PATCH /v1/apps/{id}` 或部门 PATCH 把 `budget_action` 设为 `block`（或先 `downgrade`）；超支合理 → 调整预算；异常流量 → 停用对应 Key / 降配额。
- **恢复判据**：使用率 < 100%，或次月 1 日 00:00 UTC 账期重置。

<a id="runbook-quotadeniedspike"></a>
#### `QuotaDeniedSpike` · 配额拒绝持续发生
- **看什么**：label `scope` 区分 `user`（个人每日配额）/ `org`（组织共享池）/ `app`（应用每日配额）；429 响应头 `X-Quota-Scope`、`X-(App|Org)-Quota-*`、`Retry-After`。
- **处置**：业务增长 → 调额（应用 / 组织 / 用户 PATCH 接口）；接入方脚本重试风暴 → 按 `Retry-After` 退避；异常刷量 → 停用对应 Key。
- **恢复判据**：10 分钟配额拒绝 ≤ 5（次日 UTC 0 点配额自动重置）。

<a id="runbook-http5xxratehigh"></a>
#### `Http5xxRateHigh` · API 5xx 比例高
- **看什么**：按 `path` 拆 5xx、`docker logs mingjian-platform-api --tail 200`、`GET /health`（db / redis / checkpointer / mcp / agentic_rag）。
- **处置**：依赖故障 → 恢复依赖或重启对应容器；发布回归 → 回滚上一版代码备份 tar；磁盘 / 连接数 → 查主机资源。
- **恢复判据**：5 分钟窗口 5xx 占比 < 2% 持续 5m。

<a id="runbook-llmcallerrorratehigh"></a>
#### `LlmCallErrorRateHigh` · LLM 调用错误率高
- **看什么**：`GET /health` 的 `llm_circuit`（每模型 state / fails，`open` = 熔断已开）、错误分类（429 / 5xx / 超时 = transient，401 / 400 = permanent）、`mj_llm_calls_total{status}`。
- **处置**：备用链（百炼）由 resilience 自动接管，观察是否恢复；备链也挂 → 检查主备密钥与余额，必要时切换默认模型。
- **恢复判据**：错误率 < 10% 持续 5m 且 `/health llm_circuit` 各模型回到 `closed`。

<a id="runbook-contentgateblockedspike"></a>
#### `ContentGateBlockedSpike` · 内容闸门拦截激增
- **看什么**：`GET /v1/content-gate/config`（当前 PII 动作 / 词表条数 / 外部审核开关）、`GET /v1/content-gate/audit?limit=50`（`content_blocked` 记录含 direction / reason / hits 计数，不含原文）。
- **处置**：误伤 → 调整词表或把对应方向改为 `mask`；业务确有 PII 需求 → 确认合规后再定 mask / block；异常流 → 定位用户并停用。
- **恢复判据**：10 分钟拦截增量 ≤ 10 且持续 5m。

<a id="runbook-moderationerrorspike"></a>
#### `ModerationErrorSpike` · 外部审核网关故障降级
- **看什么**：`GET /v1/content-gate/config` 的 `moderation`（enabled / timeout / fail_open）、`mj_content_gate_total{action="error",kind="moderation"}`、api 日志 `[content_gate]`。
- **处置**：`fail_open=true` → 请求照常放行但内容审核实际失效，优先恢复网关；`fail_open=false` → 请求被拦，确认风险后可临时切回 fail-open。
- **恢复判据**：10 分钟窗口 `error` 计数为 0 且收到一次正常审核响应。

<a id="runbook-chatlatencyp95high"></a>
#### `ChatLatencyP95High` · 对话 P95 延迟高
- **看什么**：Grafana 延迟分位、回答 `meta.timing{prefetch_ms, first_token_ms, total_ms}` 与 `meta.run_stats{model_rounds, tool_calls, sources}`、`meta.evidence.redundant_task`。
- **处置**：预检索命中率低 → 修查询清洗 / 阈值，不是加机器；供应商慢 → 确认 auto 快路径生效；深度调研自动走异步任务。
- **恢复判据**：10 分钟窗口 P95 < 30s。

</details>

规则与配置校验：

```bash
docker run --rm -v "$PWD/deploy/observability:/etc/prometheus:ro" prom/prometheus:v2.55.1 \
  promtool check rules /etc/prometheus/alerts.yml
docker run --rm -v "$PWD/deploy/observability:/etc/prometheus:ro" prom/prometheus:v2.55.1 \
  promtool check config /etc/prometheus/prometheus.yml
docker run --rm -v "$PWD/deploy/observability/alertmanager.yml:/cfg.yml:ro" prom/alertmanager:v0.27.0 \
  amtool check-config /cfg.yml
```

默认 receiver 不接外部通知通道（接飞书 / 钉钉 / 企微见 `deploy/observability/alertmanager.yml` 注释）。指标口径、面板说明与线上验收清单见 [deploy/observability/README.md](deploy/observability/README.md)。

## 质量与评测

| 维度 | 现状 |
|---|---|
| 自动化测试 | **484 项**（CI 全量通过）+ **13** 个脚本式自检（`python -m tests.run_scripts`） |
| CI | pytest + 脚本自检 + compileall + 密钥形态扫描；PR → CI 绿 → squash 合并 |
| 评测门禁 | evalops 中台 HTTP 适配器接入；22 题分层子集；确定性指标（拒答三档 / 工具使用 / 澄清 / 检索），当前 🟢 pass（avg 4.81s） |
| 故障注入 A/B | 主备降级：仅主供应商 100% 失败时成功率 0/30 → 加入备用链 30/30 |
| 线上验收 | 观测栈 31 项检查全过（抓取 / 规则 / 告警往返 / 面板 / 口令 / CORS） |

评测报告、基线与门禁策略在 `evals/`，执行方式与口径见 [evals/README.md](evals/README.md)。

## 已知边界与决策

| 事项 | 决策 / 边界 |
|---|---|
| KB 检索 chunk 级访问控制 | **明辨侧已透传身份，过滤仍依赖 RAG 侧**：三条检索通道（HTTP `/agent/query` 的 `X-User-*` 头、MCP `kb_lookup` 与 `kb_*` 工具参数）已由服务端从 ContextVar + DB 注入当前用户身份并覆盖模型自报值；但文档级 ACL 模型 / 重索引仍在 Agentic RAG 仓，明辨侧不单独决定可见性；RAG 业务接口支持 `RAG_API_KEY`（明辨以 `X-API-Key` 发送，`MJ_AGENTIC_RAG_API_KEY` 配置，留空不发） |
| 前端 ES Module 化 | **不做**：15 个脚本已按功能拆分；无打包器下改写跨模块引用收益偏形式 |
| API 文档端点 | 生产关闭（`MJ_ENV=production` 时 `/docs` / `/redoc` / `/openapi.json` 不注册），本地 / 测试保留 |
| 告警通知通道 | 默认不接外部通道（告警在 Prometheus / Alertmanager UI 可见），需自行配 webhook 转发器 |
| 审计日志轮转 · 依赖漏洞扫描 · KB 文档管理 | 暂不做；单机自用部署，多租户 / 对外开放前按需处理 |
| LLM judge 评测 | 未校准，不进入 CI 门禁；门禁只用确定性指标 |
| 内容闸门 | 确定性规则 + 可选外部审核网关，非语义审核；`/v1/me/export` 保持原件语义 |
| 导出单次上限 | 默认 tasks 1000 / entities 2000 / memories 1000 / feedback 500，可用 `MJ_EXPORT_LIMIT_TASKS/ENTITIES/MEMORIES/FEEDBACK` 配置（生效值收敛到各自上下界：tasks 1~10000、entities 1~5000、memories 1~10000、feedback 1~5000，entities/feedback 受 repo 层 5000 硬顶约束）；超出时响应 `totals` 给真实总数、`truncated` 标出「导出 / 总数 / 上限」并在 `note` 与前端提示，不再静默截断；sessions/messages/files 无上限 |
| 可观测栈边界 | 单机 Prometheus + 单实例 Alertmanager，只采 API 进程；`promdata` 保留 15 天 |

完整清单见 [SECURITY.md](SECURITY.md) 与 [docs/QA_SMALL_ISSUES.md](docs/QA_SMALL_ISSUES.md)。

## 目录结构

```text
src/
├── api/            # FastAPI 路由层（鉴权依赖 / Pydantic / 异常映射 / 安全头）
├── services/       # 业务服务层（用户·应用·组织·会话·文件·用量·记忆·审计·任务·数据治理）
├── agent/          # LangGraph 执行核、子智能体、四层记忆
├── authz/          # ABAC + ReBAC + Tool Gateway 三级鉴权
├── capabilities/   # 文件 / 业务库 / 检索 / Agentic RAG / 引用守卫 / 运营统计
├── governance/     # 内容安全与 PII 闸门、预算策略
├── prompts/        # Prompt 资产与版本存储（草稿 / 灰度 / 生产 / 回滚）
├── routing/        # 四档路由、预检索、执行器
├── resume/         # 断点续跑（checkpoint / 心跳 / 幂等）
├── registry/       # 工具注册表（单一事实来源）
├── observe/        # 指标、日志、告警规则
├── db/             # 引擎、表结构、repo
└── web/            # 控制台（HTML 壳 + app.css + app.js + 15 个 js 模块）
tests/              # 103 个测试文件：pytest 484 项 + 13 个脚本式自检
scripts/            # bootstrap / smoke / 评测适配与门禁 / 运维探针
deploy/             # 部署文档、nginx 配置、observability（prometheus / alerts / alertmanager / grafana）
evals/              # evalops 报告、基线与门禁策略
docs/               # 历轮交付记录、QA backlog、UX 审查
```

## 文档

| 文档 | 内容 |
|---|---|
| [docs/DELIVERY_LOG.md](docs/DELIVERY_LOG.md) | 历轮交付记录：每轮的问题核实、实现、实测与边界 |
| [SECURITY.md](SECURITY.md) | 安全模型、加固清单、已知边界 |
| [deploy/CD_DEPLOY.md](deploy/CD_DEPLOY.md) | 服务器部署与更新步骤 |
| [deploy/observability/README.md](deploy/observability/README.md) | 观测栈启用、面板、指标口径、线上验收清单 |
| [docs/QA_SMALL_ISSUES.md](docs/QA_SMALL_ISSUES.md) | QA backlog 与决策记录 |
| [evals/README.md](evals/README.md) | 评测报告、基线与门禁说明 |

## License

[MIT](LICENSE) © 2026 chenjack-oss
