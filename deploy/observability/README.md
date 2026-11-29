# 可观测性（Prometheus + Grafana）

把 `/metrics` 上暴露的指标变成**能看的图**。这里只做一件事：让「系统现在好不好」有据可查，
而不是靠 `docker logs` 猜。

## 一条命令起来

```bash
docker compose -f docker-compose.yml -f docker-compose.observability.yml up -d
```

| 入口 | 地址 | 说明 |
|---|---|---|
| Grafana | http://localhost:3000 | 面板已自动装配，进去直接在「明辨中台」目录里 |
| Prometheus | http://localhost:9090 | 查原始序列（Graph / Alerts 页） |
| 指标原文 | http://localhost:8080/metrics | API 直接吐的 exposition 格式 |

Grafana 口令由 `GRAFANA_ADMIN_PASSWORD` 给，没给时是占位值（`change-me-before-exposing`），
**对外暴露前必须改**。也可写进 `.env` 一劳永逸。

## 目录结构

```
deploy/observability/
├── prometheus.yml                               抓取配置（api:8000/metrics，15s 一次）
└── grafana/
    ├── provisioning/
    │   ├── datasources/prometheus.yml          数据源自动装配（uid 固定为 mj-prom）
    │   └── dashboards/provider.yml             面板自动装载（每 30s 扫目录）
    └── dashboards/
        └── mingjian-overview.json              唯一面板：明辨 AI 中台 · 总览
```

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
| `mj_llm_calls_total` | Counter | model, status | 模型调用与主备切换 |

**label 铁律**：只放可枚举维度。`user_id`、`query`、`doc_id` 一律不进 label——
它们会让时间序列数按用户数×查询数爆炸，Prometheus 内存先垮，然后整个监控一起失效。

## 已知边界（别当它能干这些）

- **只采 API 进程**。Celery worker 没有 HTTP 端点，它的任务成功率/续跑次数现在还躺在
  `tasks` 表里；要做成指标得单独起一个 exporter，这一版没做。
- **Prometheus 是单机**，数据在 `promdata` 卷里，容器没了数据还在；但没做远端存储与高可用。
  真要长期留存应该接 Thanos / VictoriaMetrics，那是另一个量级的工程。
- **没有告警**。这一版只解决「看得见」，`alerting` 规则与 Alertmanager 未接——
  看得见和叫得醒是两件事，后者下一步再做。

## 排障

| 现象 | 先看哪 | 常见原因 |
|---|---|---|
| Grafana 面板全空、无数据源 | Grafana → Connections → Data sources | 容器没和 Prometheus 同网络（应都在 `mjnet`） |
| Prometheus Targets 里 api 是 DOWN | http://localhost:9090/targets | api 没起，或 `/metrics` 500（未装 prometheus-client 时不该 500，只是指标少） |
| 有 `mj_http_*` 没有 `mj_authz_*` | `/metrics` 原文 grep | 权限链路没跑到（没发生工具调用/拒绝），不是埋点坏了 |
| 全部指标只有 `python_*` | `pip show prometheus-client` | 依赖没装 → `metrics.py` 走 no-op 降级（主链路不受影响） |
| 面板里 `{{path}}` 显示成字面量 | 面板 JSON 的 `legendFormat` | 图例模板写错，改成 `{{path}}` 单花括号不带空格 |
