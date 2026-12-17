# CD 部署（手动触发）与 CI 闸门说明

## CI（`.github/workflows/ci.yml`）
每次 push / PR 到 master/main 自动跑：
1. `compileall` 语法自检
2. `pytest tests/ -q`（当前 **352** 项，A 类用例）
3. **安全离线评测** `python scripts/security_eval.py --offline`
   - danger 走 `capability_gate.preflight`，authz 走 `authz.gateway.check_tool_permission`
   - 零 LLM、秒级；失败即红
4. `python -m tests.run_scripts`（13 个脚本式自检 B 类：权限 / 密钥过期 / 熔断 / 平台加固 / Agentic RAG 桥等）
5. 密钥形态扫描（禁止 `sk-...` 真 Key 进仓）
6. 上传 `junit-pytest.xml` + `security-eval-report` artifact

## CD（`.github/workflows/deploy.yml`，仅手动触发）
不自动在 push 时部署（生产变更需人确认，且先保证 CI 绿）。流程：
1. Settings → Secrets 配 `DEPLOY_HOST`、`DEPLOY_USER`、`DEPLOY_SSH_KEY`、可选 `DEPLOY_DIR`
2. Actions → `CD Deploy (manual)` → Run workflow
3. 脚本动作：
   - 打包含 `src tests scripts deploy docs requirements*.txt Dockerfile ...`
     （**排除 `.env`、`docker-compose.yml`、`.data`、`.venv`** —— 服务端路径/密钥不能被覆盖）
   - 服务端备份：`mingjian-platform_code_backup_<ts>.tar.gz` + `pg_dump` 到 `mingjian_db_backup_<ts>.sql.gz`
   - 解压覆盖代码 → `docker compose build`（除非勾 skip_build）→ `up -d`
   - `curl /health` 断言 `"status":"ok"`

## 服务端环境变量要点（部署前核对）

> 完整模板见仓库根目录 `.env.example`；以下是最容易踩坑的几项，必须在服务器 `.env` 显式确认（`.env`/`docker-compose.yml` 不随 CD tar 覆盖）。

1. **`LOCAL_INDEX_DIR=/opt/agentic-rag/.index/local_norefine`**（api / worker / rag 三个容器统一）
   - MCP RAG 子进程会加载 agentic-rag 的 `.env`，若里面写的是宿主机路径（如 `/home/ubuntu/agentic_rag/.index/...`），容器内不存在 → `/health` 看起来正常但 `doc_count=0`（2026-12-16 实测踩过，修复后 5734 条）。
   - 同时确认 `MJ_MCP_RAG_CMD` / `MJ_MCP_RAG_CWD` 指向**容器内**路径（本地开发才用 Windows 路径）。
2. **百炼 / 多模型目录变量**
   - `MJ_BAILIAN_BASE_URL=https://dashscope.aliyuncs.com/compatible-mode/v1`、`MJ_BAILIAN_API_KEY=<百炼 Key>`；
   - `MJ_LLM_BASE_URL/KEY/MODEL` 走 DeepSeek 主链路；`MJ_LLM_FALLBACK_*` 用于跨供应商降级（端点+密钥+型号三件套一起配，缺 Key 时 `/health` 如实显示 `fallback_ready=false`）；
   - `MJ_JUDGE_*` 评测 Judge 建议独立于业务供应商；`/v1/models` 会按 Key 是否配置标 `ready`，前端管理后台可直接看到「Key 已配置/未配置」。
3. **异步调研自动路由**：生产需 `MJ_ASYNC_AUTO_RESEARCH=1`（本地为省钱可设 0，此时「深度调研」走同步流式）。
4. **管理后台**：`MJ_ADMIN_TOKEN` 必配（否则 `/v1/users` 等管理接口 403）；管理员角色用户登录后侧栏才显示「管理后台」。
5. **两层配额**：`MJ_QUOTA_MESSAGES_PER_DAY` / `MJ_QUOTA_SEARCHES_PER_DAY` 是个人默认上限（可在管理后台按用户覆盖）；`MJ_ORG_QUOTA_MESSAGES_PER_DAY` / `MJ_ORG_QUOTA_SEARCHES_PER_DAY` 是租户（组织）共享池默认上限（可由组织 owner/admin 在组织页覆盖）。0 = 不限制；成员带请求头 `X-Org-Id: <org_id>` 的请求同时消耗个人配额与组织共享池，个人工作区不计入组织池。旧库启动时自动 `ALTER TABLE` 补 `orgs/users` 配额列、`usage.org_id`、`tasks.org_id`，无需手工迁移。
5. **知识库 MCP**：`MJ_MCP_SERVERS=…,rag` 且 `kb_lookup/kb_search/kb_stats` 可见；当前 MCP 仅只读检索工具，文档上传/删除/重建索引需在 Agentic RAG 服务侧维护。

6. **安全响应头与 TLS**：安全响应头由应用层注入（CSP / `X-Frame-Options` / `X-Content-Type-Options` / `Referrer-Policy` / `Permissions-Policy` / COOP；`/v1/*` 带 `Cache-Control: no-store`），无需在 nginx 重复配置；HSTS 仅在请求为 HTTPS 时下发，TLS 在 nginx 终止时确认已传 `X-Forwarded-Proto: https`。另见根目录 [`SECURITY.md`](../SECURITY.md) 的部署检查清单与已知边界。
7. **Prompt 资产**：`prompt_versions` 表由 `init_db()` 自动建表并幂等种子 7 个内置默认（`system.base` / `tier.*` / `tier_prefetch.*`），无需手工迁移；发布/灰度/回滚走管理后台「Prompt 资产与发布」或 `/v1/prompts`（`X-Admin-Token`）。`MJ_PROMPT_CACHE_TTL`（默认 5s）控制多 worker 下版本生效延迟，写操作在接收请求的进程即时生效。
8. **接入方应用**：`apps` / `app_keys` 表自动建；`usage.app_id`、`tasks.app_id` 由启动迁移自动补列。应用与 Key 由管理后台「应用管理（接入方）」或 `/v1/apps`（`X-Admin-Token`）管理；应用 Key 为 `mj_app_` 前缀，独立 scope（chat/files/usage/memory）与第三层每日配额（`MJ_APP_QUOTA_*` 默认 500 消息/100 检索）。应用绑定 `org_id` 后不传 `X-Org-Id` 也会计入该组织共享池。
9. **成本中心预算**：`departments` / `apps` 的 `budget_cny` / `budget_tokens` / `budget_action` 由启动迁移自动补列；预算配置走 `/v1/apps` 或 PATCH 部门（组织页部门行「预算」），总览看 `/v1/budgets`（管理员）或管理后台「预算与成本中心」。≥80% 告警、≥100% 按动作（alert/downgrade/block）；成本估算复用 `MJ_LLM_PRICE_INPUT/OUTPUT_PER_MILLION`。
10. **可观测与告警（可选 overlay，默认不随主 compose 起）**：`docker compose -f docker-compose.yml -f docker-compose.observability.yml up -d` 会起 Prometheus(9090)+Grafana(宿主机 3300→容器 3000，避开同机 Langfuse web 的 3000)+Alertmanager(9093)；告警规则在 `deploy/observability/alerts.yml`（5 类 8 条：D7 预算/配额/可用性/延迟 6 条 + D8-9 安全类 2 条），默认 receiver 不接外部通道（接飞书/钉钉见 `alertmanager.yml` 注释）。变更规则后先跑 `promtool check rules deploy/observability/alerts.yml`（容器命令见 README D7 章节）与 `pytest tests/test_alerts.py`；生产上 9090/9093/3300 端口只绑 127.0.0.1（不裸露公网，远程看走 SSH 隧道）。**线上已启用（2026-12-17）**：Grafana 口令走容器变量 `GF_SECURITY_ADMIN_PASSWORD`（`.env` 键名仍是 `GRAFANA_ADMIN_PASSWORD`，镜像不认无 `GF_` 前缀的名字）；Alertmanager 不要加 `--web.enable-lifecycle`（不认，会 crash-loop）；`external_labels.env` 由 overlay 的 `OBS_ENV`（取 `.env` 的 `MJ_ENV`）注入，线上应为 `production`。验收清单见 `deploy/observability/README.md`。
11. **内容安全与 PII 双向闸门（D8-9）**：纯环境变量配置，无需迁移。默认 `MJ_PII_INPUT_ACTION=mask` / `MJ_PII_OUTPUT_ACTION=mask`（手机号/身份证/银行卡/邮箱/座机自动脱敏后再进模型/落库/返回）；`MJ_CONTENT_BLOCKLIST` 默认空（逗号分隔词表，命中输入 400 / 输出固定拒答）；可选 `MJ_MODERATION_URL` + `MJ_MODERATION_API_KEY`（外部审核网关，送审前先本地脱敏；`MJ_MODERATION_TIMEOUT` 默认 3s，`MJ_MODERATION_FAIL_OPEN` 默认 1）。接线：输入闸门在 `_prepare_message_request` 与 `create_task`，输出闸门在 service/stream/缓存命中/resume；流式默认增量脱敏，需要拦截时整段缓冲。运维只读视图：`GET /v1/content-gate/config`、`GET /v1/content-gate/audit`（`X-Admin-Token`）；指标 `mj_content_gate_total{direction,action,kind}`；拦截审计 `content_blocked`（不含原文）。修改 env 后 `docker compose up -d api worker` 重建生效并确认 `/v1/content-gate/config` 快照。

12. **评测口径统一（D10）**：评测由独立 evalops 中台执行（HTTP 适配器零侵入接入，`MINGJIAN_API_KEY` + 经 nginx 的 `base_url` 带 `/mj` 前缀）；明辨仓只保留 `scripts/evalops_adapter.py`（契约清单/自检）与 `scripts/evalops_gate.py`（读 evalops.v1 报告 + `evals/gate_policy_mingjian.json` 的 GatePolicy）。报告/基线/策略三份真实快照在 `evals/`，CI 离线执行 `python scripts/evalops_gate.py --policy evals/gate_policy_mingjian.json --report evals/evalops_report_mingjian.json --baseline evals/evalops_baseline_mingjian.json`（不跑 LLM、不依赖 evalops 包，退出码 0=pass/warn 1=block）。旧 `scripts/regression_gate.py`（`.data/baseline_locked`）已归档，不再作为口径/门禁来源。

## 回滚
```bash
cd /home/ubuntu
# 代码
sudo rm -rf mingjian-platform/src mingjian-platform/scripts ...
sudo tar -xzf mingjian-platform_code_backup_<ts>.tar.gz --strip-components=1 -C mingjian-platform \
     mingjian-platform/src mingjian-platform/tests mingjian-platform/scripts
# DB（危险，确认后）
gunzip -c mingjian_db_backup_<ts>.sql.gz | sudo docker exec -i mingjian-platform-postgres psql -U mingjian -d mingjian
cd mingjian-platform && sudo docker compose up -d --build
```
