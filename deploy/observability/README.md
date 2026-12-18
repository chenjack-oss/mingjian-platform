# 可观测性（Prometheus + Grafana）

把 `/metrics` 上暴露的指标变成**能看的图**。这里只做一件事：让「系统现在好不好」有据可查，
而不是靠 `docker logs` 猜。

## 一条命令起来

```bash
docker compose -f docker-compose.yml -f docker-compose.observability.yml up -d
```

| 入口 | 地址 | 说明 |
|---|---|---|
| Grafana | http://localhost:3300 | 面板已自动装配，进去直接在「明辨中台」目录里（宿主机 3300 → 容器 3000） |
| Prometheus | http://localhost:9090 | 查原始序列（Graph / Alerts 页） |
| Alertmanager | http://localhost:9093 | 告警分组 / 静默 / 抑制（默认不接外部通知） |
| 指标原文 | http://localhost:8080/metrics | API 直接吐的 exposition 格式 |

> 9090 / 9093 / 3300 默认只绑 `127.0.0.1`（D7 收紧，不默认暴露公网）；远程访问用 SSH 隧道，例如 `ssh -L 3300:127.0.0.1:3300 -L 9090:127.0.0.1:9090 -L 9093:127.0.0.1:9093 ubuntu@<host>`。

Grafana 口令由 `.env` 的 `GRAFANA_ADMIN_PASSWORD` 给，没给时是占位值（`change-me-before-exposing`），
**对外暴露前必须改**。容器里必须用 `GF_SECURITY_ADMIN_PASSWORD` 这个键名（compose 已映射）——
Grafana 镜像**只认 `GF_` 前缀**，写成 `GRAFANA_ADMIN_*` 不会报错也不会生效，仍是 `admin/admin`。

**为什么宿主机是 3300**：3000 在共享宿主机上很抢手，同机 Langfuse web 已占 `127.0.0.1:3000`；
`host:3000` 被占时 overlay 直接 bind 失败、三个监控容器一个都起不来。映射 3300 → 3000 规避冲突，
Grafana 自身监听端口不变。

**环境标签**：`prometheus.yml` 的 `external_labels.env` 写的是 `${OBS_ENV}`，由 overlay 用
`.env` 的 `MJ_ENV` 注入（缺省 `local`）；需要 prometheus 带 `--enable-feature=expand-external-labels`
启动（overlay 已带该 flag）。线上 `MJ_ENV=production` → 带出去的外部标签就是 `env=production`，
本机开发默认 `env=local`，多台机器混看告警时分得清。

## 目录结构

```
deploy/observability/
├── prometheus.yml                               抓取配置（api:8000/metrics，15s 一次）+ rule_files + alerting
├── alerts.yml                                   告警规则：5 类 8 条（D7 预算/配额/可用性/延迟 6 条 + D8-9 安全类 2 条）
├── alertmanager.yml                             D7 Alertmanager：分组 / 重复间隔 / 抑制 / webhook 接入注释
└── grafana/
    ├── provisioning/
    │   ├── datasources/prometheus.yml          数据源自动装配（uid 固定为 mj-prom）
    │   └── dashboards/provider.yml             面板自动装载（每 30s 扫目录）
    └── dashboards/
        └── mingjian-overview.json              唯一面板：明辨 AI 中台 · 总览
```

## 告警（D7，2026-12-16）

| 类别 | 告警 | 级别 | 触发 | Runbook（仓库根 README） |
|---|---|---|---|---|
| 预算 | `BudgetWarn80` | warning | 预算使用率 ∈[80%,100%) 10m | `#runbook-budgetwarn80` |
| 预算 | `BudgetExceeded100` | critical | 预算使用率 ≥100% 5m | `#runbook-budgetexceeded100` |
| 配额 | `QuotaDeniedSpike` | warning | 10m 配额拒绝 >5 且持续 5m | `#runbook-quotadeniedspike` |
| 可用性 | `Http5xxRateHigh` | critical | 5xx >2% 5m（流量 >3 req/min） | `#runbook-http5xxratehigh` |
| 可用性 | `LlmCallErrorRateHigh` | warning | LLM 调用错误率 >10% 5m（流量条件） | `#runbook-llmcallerrorratehigh` |
| 延迟 | `ChatLatencyP95High` | warning | 非流式消息 P95 >30s 10m（流量条件） | `#runbook-chatlatencyp95high` |
| 安全（D8-9） | `ContentGateBlockedSpike` | warning | 10 分钟内容闸门拦截 (`action="block"`) >10 且持续 5m（按 direction） | `#runbook-contentgateblockedspike` |
| 安全（D8-9） | `ModerationErrorSpike` | warning | 外部审核网关故障降级 (`action="error",kind="moderation"`) 10 分钟 >3 且持续 5m | `#runbook-moderationerrorspike` |

- 告警状态看 Prometheus `http://localhost:9090/alerts`；分组/静默/抑制看 Alertmanager `http://localhost:9093`。
- 规则校验：`promtool check rules deploy/observability/alerts.yml`（容器命令见根 README）；改完规则务必跑 `pytest tests/test_alerts.py`（校验规则引用的指标真实存在 + runbook 锚点存在）。
- 默认 receiver 不接外部通知通道：接飞书/钉钉/企微请取消 `alertmanager.yml` 的 `webhook_configs` 注释换成转发器 URL。

面板和投放配置都在版本库里，容器重建不丢；改 JSON 后 30 秒内 Grafana 自动刷新，
不用重启、也不用手点导入。

## 四组面板在回答什么问题

| 组 | 面板 | 回答的问题 | 典型误读 |
|---|---|---|---|
| ① 总览 | QPS / P95 / 5xx 占比 / 工具拒绝率 | 现在好不好 | P95 掉到 0 是**没流量**，不是变快了；拒绝率归零是网关**没接上**，不是权限变宽松了 |
| ② 延迟 | 延迟分位（按路由模板）、请求量（按路由+状态码） | 慢在哪条路径 | `path` 是路由模板不是真实 URL，别拿它查具体某次请求 |
| ③ 权限 | 拒绝分布（按鉴权层级）、工具 allow/deny、记忆注入模式 | 越权卡在哪一层 | 见下节 |
| ④ 模型 | LLM 调用（按模型/状态）、抓取健康 | 主备切了吗、指标还采得到吗 | 抓取挂了和业务没量在别的图上一模一样，所以必须有这张 |

### 第③组为什么是重点

`mj_authz_denied_total{level}` 的四个取值，正好对应 Tool Gateway 的判定顺序：

```
auth      未认证（没有用户身份，一切工具拒绝）
  ↓
tool      角色无权调用该工具（TOOL_ROLE_ALLOW 白名单，未列出默认拒）
  ↓
resource  有权调工具，但无权看这个 doc_id（ABAC + ReBAC）
  ↓
param     只能查自己的数据（hr_query / team_report / order*）
```

被拒时看这一层的 level，就知道该调哪一处的配置：

- 大量 `tool` → 角色白名单配漏了（改 `gateway.py` 的 `TOOL_ROLE_ALLOW`）
- 大量 `resource` → 文档的 `dept_id` / `secret_level` 给错了，或 ReBAC 关系没同步
- 大量 `param` → 前端把别人的 `user_id` 传上来了（这是真问题，不是配置问题）
- 大量 `auth` → 会话/令牌失效链路有问题

## 指标口径（来自 `src/observe/metrics.py`）

| 指标 | 类型 | label | 用法 |
|---|---|---|---|
| `mj_http_requests_total` | Counter | method, path, status | 流量与错误率。`path` 用 FastAPI 路由模板 |
| `mj_http_request_duration_seconds` | Histogram | path | 延迟分位。桶 0.01/0.05/0.1/0.3/1/3/10/30/60 |
| `mj_tool_calls_total` | Counter | tool, decision | 工具 allow/deny |
| `mj_authz_denied_total` | Counter | level | 分层拒绝（auth/tool/resource/param） |
| `mj_memory_inject_total` | Counter | mode | semantic（装了 BGE-M3）/ full（降级） |
| `mj_llm_calls_total` | Counter | model, status | 模型调用结果（D7 修复：此前定义但未打点；resilience HTTP 客户端 send 成功=ok / 重试耗尽或熔断短路=error） |
| `mj_quota_exceeded_total` | Counter | scope, dimension | 每日配额拒绝（scope=user/org/app × messages/searches） |
| `mj_budget_used_ratio` | Gauge | subject, id, dimension | 部门/应用月度预算使用率（subject=app/department × tokens/cny；请求入口评估或运营查询刷新） |
| `mj_budget_action_total` | Counter | subject, action | 超预算动作触发（action=downgrade/block） |
| `mj_content_gate_total` | Counter | direction, action, kind | 内容安全/PII 闸门（D8-9）：direction=input/output × action=mask/block/error × kind=mobile/idcard/bankcard/email/landline/blocklist/moderation |

**label 铁律**：只放可枚举维度。`user_id`、`query`、`doc_id` 一律不进 label——
它们会让时间序列数按用户数×查询数爆炸，Prometheus 内存先垮，然后整个监控一起失效。

## 线上启用与验收（2026-12-17，生产宿主机实测）

D7 交付时只做了离线校验（`promtool` / `amtool` / 单测），overlay 从没真起过。2026-12-17 在生产宿主机按 overlay 常驻后，
**第一次真启动就暴露 3 个离线校验抓不到的缺陷**，已修复并固化成断言：

| 缺陷 | 现象 | 修复 |
|---|---|---|
| Grafana 口令变量写错 | compose 写 `GRAFANA_ADMIN_PASSWORD`，Grafana 镜像只认 `GF_SECURITY_ADMIN_*` → **不报错也不生效**，实测仍是 `admin/admin` | 容器变量改 `GF_SECURITY_ADMIN_USER/PASSWORD`（`.env` 键名不变） |
| Alertmanager 无效 flag | `--web.enable-lifecycle` 是 Prometheus 的 flag，Alertmanager v0.27.0 直接 `unknown long flag` 退出 → 容器 restart 循环 | 删除该 flag；热重载走自带的 `POST /-/reload`（实测 200） |
| Grafana 端口冲突 | 同机 Langfuse web 已占 `127.0.0.1:3000` → overlay bind 失败，监控栈起不来 | 宿主机映射改 `127.0.0.1:3300 → 容器 3000`（SSH 隧道同步改 3300） |

同时修正两处「写着和生产不一致」的配置：`external_labels.env` 原来写死 `local`，改为 `${OBS_ENV}`
（overlay 用 `.env` 的 `MJ_ENV` 注入 + `--enable-feature=expand-external-labels`），线上实测
`/api/v1/status/config` 里就是 `env: production`；宿主机 `.env` 的 `MJ_CORS_ORIGINS` 还指着上一台机器的
旧 IP（`<old-server-ip>`），改为当前来源 `http://<server-ip>,http://<server-ip>:8080`。

### 线上验收清单（31 项全过）

| 项 | 实测结果 |
|---|---|
| 容器 | `mj-prometheus` / `mj-alertmanager` / `mj-grafana` 均 Up（`restart: unless-stopped`），与 api 同 `mjnet` |
| 端口暴露 | `ss -lntp`：9090 / 9093 / 3300 只监听 `127.0.0.1`，无 `0.0.0.0`/`[::]` |
| 抓取目标 | `/api/v1/targets`：`mingjian-api` up、`prometheus` up（2/2） |
| 告警规则 | `/api/v1/rules`：5 组 8 条全 `health=ok`、状态 `inactive`（未触发） |
| Prometheus→Alertmanager | `/api/v1/alertmanagers`：active `http://alertmanager:9093/api/v2/alerts` |
| 告警管道往返 | `POST /api/v2/alerts` 注入合成告警 → `GET /api/v2/alerts` 可读 → 发过去 `endsAt` 后归零 |
| 环境标签 | `/api/v1/status/config`：`external_labels: env: production` |
| Grafana 口令 | `/api/users`：`admin/admin` → 401；`.env` 新口令 → 200（`/api/health` 免鉴权，不能用来验口令） |
| Grafana 装配 | `/api/datasources`：`mj-prom` → `http://prometheus:9090`；`/api/search`：「明辨 AI 中台 · 总览」 |
| 指标链路 | 打 `/mj/health` 几次后 `mj_http_requests_total` 在 Prometheus 查到 2 条序列 |
| CORS | 预检 `Origin: http://<server-ip>` → 200 + 回显 ACAO；陌生来源 → 400 且无 ACAO；api 日志无 CORS WARN |

> 线上监控仍只绑回环，访问走 SSH 隧道；仍**没有外部通知通道**（默认 receiver 空，告警可见不可推送）。

## 已知边界（别当它能干这些）

- **只采 API 进程**。Celery worker 没有 HTTP 端点，它的任务成功率/续跑次数现在还躺在
  `tasks` 表里；要做成指标得单独起一个 exporter，这一版没做。
- **Prometheus 是单机**，数据在 `promdata` 卷里，容器没了数据还在；但没做远端存储与高可用。
  真要长期留存应该接 Thanos / VictoriaMetrics，那是另一个量级的工程。
- **告警已接入（D7）但没有默认通知通道**。规则 + Alertmanager 已配置（`alerts.yml` / `alertmanager.yml`），告警在 Prometheus/Alertmanager UI 可见；要推送飞书/钉钉/企微需自行配置 webhook 转发器（默认 receiver 为空通道）。
- **单实例监控**：Prometheus 无 HA/远端存储（保留 15 天）、Alertmanager 单实例；`mj_budget_used_ratio` 是「最近一次请求评估或运营查询」的快照，不是后台定时扫描。

## 排障

| 现象 | 先看哪 | 常见原因 |
|---|---|---|
| Grafana 面板全空、无数据源 | Grafana → Connections → Data sources | 容器没和 Prometheus 同网络（应都在 `mjnet`） |
| Prometheus Targets 里 api 是 DOWN | http://localhost:9090/targets | api 没起，或 `/metrics` 500（未装 prometheus-client 时不该 500，只是指标少） |
| 有 `mj_http_*` 没有 `mj_authz_*` | `/metrics` 原文 grep | 权限链路没跑到（没发生工具调用/拒绝），不是埋点坏了 |
| 全部指标只有 `python_*` | `pip show prometheus-client` | 依赖没装 → `metrics.py` 走 no-op 降级（主链路不受影响） |
| 面板里 `{{path}}` 显示成字面量 | 面板 JSON 的 `legendFormat` | 图例模板写错，改成 `{{path}}` 单花括号不带空格 |
