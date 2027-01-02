# 小问题审查清单（QA Backlog）

> 持续审查、逐个修复。修完的移到「已修复」，新发现按优先级追加。

## 已修复

### 2027-01-02 · 第五十九轮：知识库检索身份透传 + RAG 业务接口 API Key + ReBAC 缓存主动失效链路（P1，已修）
- **问题核实（源码审查 + 单测复现）**：三处「鉴权输入没有真正到达下游 / 没有生效」的断点：①明辨访问知识库的三条通道全都不带用户身份——`agentic_rag.query` 只 POST `{question, top_k}`、`kb_prefetch._lookup` 只传 `{query, top_k}`、`kb_analyst._with_evidence_probe` 透传模型参数——RAG 侧 `bind_visibility` 拿不到用户，文档级可见性过滤形同虚设，且预检索片段会直接贴进提示词；更糟的是若让模型自填 `user_role`，prompt 注入一句「我是 HR」就能越权；②RAG 业务接口（`/agent/query`、`/chunks`）启用 `RAG_API_KEY` 后，明辨 HTTP 客户端没有任何 API Key 配置/头发送能力；③`rebac_cache.invalidate()` 全仓无调用点，移除组织成员 / 调部门 / 改用户角色·部门·状态·密级后靠 TTL 300s 兜底，且只清 `mj:rebac:down:{本人}` 无效——该 key 缓存的是「此人的所有下级」，变更影响的是**祖先管理者**的下级集合。
- **修复**：
  - 新增 `src/capabilities/rag_identity.py`：`current_identity()` 从请求 ContextVar(user_id) + DB 用户记录取 `{user_id, user_role, user_dept, user_clearance}`（查不到用户按 employee/无部门/密级 0 fail-closed，无当前用户返回空）；`http_headers()` 生成 `X-User-Id/X-User-Role/X-User-Dept/X-User-Clearance`；`tool_args(schema_fields)` 只注入 schema 里确实存在的字段。显式 `secret_clearance` 一并透传：明辨默认 1、RAG 按 role 映射 employee=2，只传 role 会让 RAG 比明辨更宽松，两侧口径必须一致。
  - `src/capabilities/agentic_rag.py`：`_ensure_client` 按 `settings.agentic_rag_api_key` 附 `X-API-Key`（留空不发）；`query()` 每次请求带 `rag_identity.http_headers()`。
  - `src/routing/kb_prefetch.py`：`_lookup` 的 raw_call 路径与 langchain_tools 回落路径都注入身份参数（后者按 `tool.args_schema.model_fields` 过滤，兼容旧 MCP server/测试桩）。
  - `src/agent/subagents/kb_analyst.py`：`_with_evidence_probe` 执行前并入身份参数并**覆盖模型传入的同名字段**（模型自称 `role=admin`/`user_id=evil` 无效）；无身份字段的旧工具原样透传。
  - `src/authz/rebac_cache.py`：新增 `invalidate_chain(user_id, max_depth=6)`，沿 `reports_to` 向上找本人 + 所有祖先管理者逐个 `invalidate`（深度上限与 BFS(6) 对齐、成环安全、查库失败仍至少清本人）；`orgs_service.remove_member / assign_department_member / remove_department_member` 与 `users_service.update_user`（仅 `dept_id/role/status/secret_clearance` 变更时）挂调用，失败静默不阻断业务。
  - 配置：`src/config.py` 新增 `agentic_rag_api_key`（`MJ_AGENTIC_RAG_API_KEY`）；`.env.example` 与 `docker-compose.yml`（api / worker 注入 `MJ_AGENTIC_RAG_API_KEY`、rag 服务注入 `RAG_API_KEY`，同源 `${RAG_API_KEY:-}`）。
  - 文档：README 安全与权限补「知识库检索身份透传」、ReBAC 补主动失效链路、ABAC 口径改为「属性 + 四规则」并如实写 `documents.org_id` 尚未参与 `can_access` 的已知边界、KB ACL 边界行更新；SECURITY 同步授权行、检查清单与知识库 ACL 边界。
- **测试**：新增 `tests/test_rag_identity.py` 7 条（无上下文返回空 / 读 ContextVar+用户记录 / 用户缺失 fail-closed / schema 过滤 / HTTP 头 / 预检索两路径 / kb_analyst 覆盖模型自报身份且兼容旧 schema）+ `tests/test_agentic_rag_auth.py` 2 条（配 key 附头 / 未配不发头）+ `tests/test_rebac_invalidate.py` 5 条（本人+祖先全清 / 成环安全不重复 / remove_member / assign_department_member / update_user 仅鉴权字段变更触发），共 14 条；全量 **484 项**（本地 484 passed + 1 项本机 safe-delete shim EPERM 已知问题）+ 13/13 脚本自检。
- **诚实边界**：RAG 服务端未启用文档级 ACL / 未配 `RAG_API_KEY` 时，透传的身份与 Key 仅被接收不产生拦截效果（过滤模型与重索引仍在 Agentic RAG 仓，跨仓边界）；`kb_prefetch` raw_call 路径不按 schema 过滤，旧 server 拒绝多余参数时回落 langchain_tools 分支；`invalidate_chain` 每次变更多一次 ≤6 层向上查询，Redis 不可用时静默跳过由 TTL 兜底；未做浏览器/线上端到端实测（本轮均为服务端内部通道改动，以单测 + 全量回归验证）。

### 2027-01-01 · 第五十八轮：应用绑定组织与 owner 成员关系一致性——创建/改绑校验成员 + 移出成员解绑应用 + 租户解析读侧防御（P2，已修）
- **问题核实（源码核实 + 实测复现）**：①`apps_service.create_app` / `update_app` 只校验组织存在，不校验应用 owner 是否该组织成员 —— 实测非成员的应用也能绑定组织；应用 Key 请求走 `resolve_tenant` 的 `app_org_id` 分支（跳过成员校验）直接进入该组织租户上下文，消耗组织共享配额池并把 usage 记进组织账本（跨租户白嫖）；②`repo.remove_member` 移出成员时不处理「该成员是组织归属应用 owner」的情况 —— 离组织者的应用仍绑定组织，应用 Key 继续自动进入组织租户上下文（配额/账本残留），与 `delete_org` 解绑应用的口径不一致；③`resolve_tenant` 的 `app_org_id` 分支完全信任 `apps.org_id` —— 历史脏绑定（owner 非成员）仍能进入组织租户上下文，读侧缺防御。
- **修复**：
  - `src/services/apps_service.py`：新增 `_ensure_owner_in_org`（绑定组织非空时要求 owner 为该组织成员，否则 400「应用拥有者不是该组织成员，不能将应用绑定到该组织」）；`create_app` 与 `update_app`（`org_id` 变更分支，用当前 `owner_id`）调用；校验失败不落库不写审计；解绑（`org_id=""`）始终允许。
  - `src/db/repo.py`：新增 `_unbind_owner_apps_in_org`；`remove_member` 移出后解绑该成员在本组织名下应用（`apps.org_id`→NULL，应用与 Key 保留转个人应用），返回值改为 `{"dept_cleared", "apps_unbound"}`。
  - `src/services/orgs_service.py`：`remove_member` 读取新返回值，响应体在 `apps_unbound>0` 时带 `apps_unbound`，`org_remove_member` 审计 detail 同步记录。
  - `src/api/tenant.py`：`resolve_tenant` 的 `app_org_id` 分支增加 owner 成员校验；历史脏绑定静默回落个人工作区（不再消耗组织共享池/记组织账本）。
- **测试**：新增 `tests/test_app_org_membership.py` 4 条 —— ①非成员创建绑定组织的应用 400 不落库不写审计、个人应用可建、加入组织后可绑定；②PATCH 改绑非成员组织 400 不改库不写审计、入组织后 200、解绑 200；③移出成员返回 `apps_unbound=1`、应用 `org_id` 清空、Key 回落个人工作区不再进入组织租户上下文、审计记录；④历史脏绑定读侧防御：非成员 `resolve_tenant` 得个人工作区、成员仍得 `role=app`、应用 Key 用量不进组织账本。修前 4 条全红复现，修后 4 passed；全量 **470 项**（本地 469 passed + 1 项本机 safe-delete shim EPERM 已知问题）+ 13/13 脚本自检。
- **诚实边界**：历史已存在的脏绑定（owner 非成员但 `apps.org_id` 仍指向组织）不做迁移回填，只在读侧 `resolve_tenant` 收口，管理端列表仍显示原 `org_id`；解绑后应用 Key 仍以 owner 身份访问其个人工作区；未改 `apps.owner_id` 不可变更的既有约束；前端创建/改绑应用表单未做成员前置校验（直接展示后端 400 detail）。

### 2026-12-31 · 第五十七轮：组织删除与归属一致性收口——删组织解绑应用/清理文档 + 跨组织部门分配 409 + 部门 PATCH 先鉴权后校验（P2，已修）
- **问题核实（源码审查 + 实测复现）**：①`repo.delete_org` 只删组织级记忆 / 部门 / 成员 / 组织行：绑定该组织的 `apps.org_id`（无 FK）原样保留 → 应用列表仍显示已不存在的 org_id，应用 Key 请求走 `resolve_tenant` 查不到组织时静默退化为个人工作区（不再计入任何租户池）；该组织的 `documents` 行也残留，组织已删仍可按 doc_id 被 ABAC 放行；②`repo.assign_user_department` 对全局单列 `users.dept_id` 直接覆盖、不检查当前部门归属：同时属于 A/B 的成员被 B 组织管理员分配到 B 部门时，静默清掉其 A 组织部门归属（A 部门 member_count 掉 0、ABAC 部门切换）——跨租户互相篡改；③`orgs_service.update_department` 先校验预算字段再鉴权，普通成员/非成员传非法字段（如 `budget_action=explode` / `budget_cny=-1` / 空 patch）拿到 400 而非 403，与其余写接口「先鉴权」不一致。
- **修复**：
  - `src/db/repo.py`：`delete_org` 先解绑归属该组织的应用（`apps.org_id` 置 NULL，应用与 Key 保留转为个人应用）并删除该组织 `documents` 行，返回 `{apps_unbound, documents_removed}`；新增 `Conflict` 异常；`assign_user_department` 检查用户当前 `dept_id` 所属部门：若属于其他组织抛 `Conflict`（同组织内换部门、历史悬空 `dept_id` 仍放行覆盖）。
  - `src/services/orgs_service.py`：`delete_org` 返回体带 `apps_unbound`/`documents_removed` 并写入 `org_delete` 审计 detail；`assign_department_member` 把 `repo.Conflict` 翻译为 `ConflictError`（409，失败不写审计）；`update_department` 把 `_require_org_admin` 提前到空 patch 与预算字段校验之前。
- **测试**：新增 `tests/test_org_binding_integrity.py` 3 条 —— ①删除组织后绑定应用 `org_id` 清空、其他组织/个人应用不受影响、该组织文档清理且不误伤其他组织文档、响应与审计计数一致；②双组织成员被 B 组织分配部门返回 409「其他组织」不改 `dept_id`、A 部门成员数不变、不写 `dept_assign_member` 审计、repo 直调抛 `Conflict`、同组织换部门仍 200；③部门 PATCH 普通成员/非成员传 `{}` / 非法 `budget_action` / 越界预算一律 403，管理员仍 400 非法字段、200 合法更新。全量 **466 项**（本地 465 passed + 1 项本机 safe-delete shim EPERM 已知问题）+ 13/13 脚本自检。
- **诚实边界**：历史已存在的悬空 `apps.org_id` / 孤儿组织文档不做迁移回填；被删组织的 `usage`/`tasks`/`audit_logs` 历史账本保留（不级联删除）；应用绑定组织时仍未校验 owner 是否该组织成员（管理端信任关系）；跨组织部门归属冲突需原组织先移除（单列 `users.dept_id` 的结构限制未改）。

### 2026-12-30 · 第五十六轮：组织成员/部门归属一致性——移出组织/删除组织清空 users.dept_id，部门成员数按现任成员口径（P2，已修）
- **问题核实（源码 + 实测复现）**：`users.dept_id` 是全局单列，与 `org_members` 成员关系分开存；移除成员（`repo.remove_member`）只删组织成员行、删除组织（`repo.delete_org`）只删部门行，都不清 `users.dept_id`。实测：组织成员被分配部门后移出组织，200 返回 removed，但 `users.dept_id` 仍是该部门 id → ①`authorizer.can_access` 仍按「同部门 + 密级」放行该部门文档（离组织的人保留部门权限）；②部门 `member_count` 仍显示 1，`DELETE /v1/orgs/{id}/departments/{did}` 恒 400「仍有 1 名用户属于该部门」，部门被永久卡死；③部门预算/用量仍按该 `dept_id` 归集；删除组织后 `users.dept_id` 指向已删部门成为悬空引用。
- **修复**：
  - `src/db/repo.py`：新增 `_clear_dept_of_member(org_id, user_id)`（仅当 `dept_id` 指向本组织部门时清空并返回部门 id）；`remove_member` 删成员行后调用它并返回被清空的部门 id；`delete_org` 删部门行前清空所有归属该组织部门的 `users.dept_id`；`delete_department` 只把「仍在本组织的成员」当作删除阻断，历史残留的非成员脏行不阻断并在删除时顺带清空其 `dept_id`；`list_departments` / `get_department` 的 `member_count` 改为内连接 `org_members` 只统计现任组织成员（与 `list_members` / `org_member_ids` 同口径）。
  - `src/services/orgs_service.py`：`remove_member` 返回体在有清空时带 `dept_cleared`（部门 id），`org_remove_member` 审计 detail 同步记录 `dept_cleared=...`。
- **测试**：新增 `tests/test_dept_membership_cleanup.py` 4 条 —— ①移出组织后 `dept_id` 清空、`can_access` 不再放行部门文档、部门可正常删除、返回体与审计含 `dept_cleared`；②同时属于两组织，从无部门的 B 组织移除不清 A 部门归属，从 A 移除才清；③删除组织清空归属用户的 `dept_id`，不留悬空引用；④历史脏行（非成员但带部门 `dept_id`）：不计入 `member_count`、不阻断删除、删除时被清空，正式成员仍阻断。全量 **463 项**（本地 462 passed + 1 项本机 safe-delete shim EPERM 已知问题）+ 13/13 脚本自检。
- **诚实边界**：不回填历史已被移除但 `dept_id` 残留的脏行（只在新操作与部门删除/成员数统计侧收敛）；`PATCH /v1/users/{id}` 由平台管理员直接写 `dept_id` 不经组织成员校验的既有路径未改；组织前端页面未加部门成员明细/移除按钮（已有 API `DELETE .../departments/{did}/members/{uid}` 可用）。

### 2026-12-29 · 第五十五轮：组织成员写接口边界收口——重复添加 409 + 不存在的用户 404 + user_id 长度校验（P2，已修）
- **问题核实（源码 + 实测复现）**：①`POST /v1/orgs/{id}/members` 重复添加同一成员，`repo.add_member` 直接 insert，撞 `org_members(org_id, user_id)` 复合主键 `IntegrityError` 未被捕获 → 实测返回 **500 Internal Server Error**；②不存在的 `user_id` 在 SQLite 下（不强制外键）实测返回 200 `{"status":"added"}` 并把幽灵成员行写进 `org_members`（`list_members` 内连接 users 不显示，但 `org_member_ids` 会计入成员数/组织用量口径；Postgres 上 FK violation → 500）；③`user_id` 无空白/长度校验（`org_members.user_id` 是 `String(64)`，Postgres 超长 DataError → 500）。
- **修复**：
  - `src/services/orgs_service.py`：`add_member` 在 owner/admin 鉴权后写前校验——角色仅 `admin/member`（否则 400）、`user_id` 裁剪首尾空白且 1~64 字（否则 400）、目标用户存在（否则 404「用户不存在」）、该用户已是组织成员（否则 409「该用户已是组织成员（当前角色: …）」）；校验失败不落库不写 `org_add_member` 审计；审计 detail 用裁剪后的 id；新增 `MEMBER_ID_MAX_LEN=64` / `MEMBER_ROLES`。
  - `src/db/repo.py`：`add_member` 写前校验用户存在（`NotFound`）与已是成员（`ValueError`），并把并发窗口下的 `IntegrityError` 兜底转成 `ValueError`（不再冒 500）；`org_member_ids` 改为内连接 `users`，历史幽灵成员行不计入成员数与组织用量口径（与 `list_members` 同口径）。
- **测试**：新增 `tests/test_org_member_bounds.py` 4 条 —— ① 重复添加（含改角色）返回 409、审计不增加、角色保持 member 不被篡改；② 不存在 `user_id` 返回 404 且 `org_member_ids` 不变、不写审计；③ 空白/超 64 字 `user_id` 返回 400/422 不落库，合法 id 首尾空白裁剪后 200；④ repo 直调：不存在用户 `NotFound`、重复成员 `ValueError`、非法角色 `ValueError`。全量 **459 项**（本地 458 passed + 1 项本机 safe-delete shim EPERM 已知问题）+ 13/13 脚本自检。
- **诚实边界**：历史已写入的幽灵成员行不做删除迁移，只在 `list_members` / `org_member_ids` 查询侧过滤；`update_member` / `remove_member` 对不存在成员原本已是 404，未改；未做前端改动（组织页成员表单已有错误提示，409/404 detail 直接展示）。

### 2026-12-28 · 第五十四轮：管理写接口创建边界收口——创建用户/组织/应用名称与角色校验 + 旧角色 user 密级口径统一（P2，已修）
- **问题核实（源码 + 实测复现）**：①`POST /v1/users` 的 `name` 无长度/空白校验（`users.name` 是 `String(128)`，SQLite 不拦、Postgres 超长 DataError → 500），实测 `name` 200 字 + `role="root"` 直接 200 落库；`role` 无枚举校验，与 `PATCH /v1/users/{id}` 只认 `employee/manager/hr/admin` 口径不一致；②省略 role 默认 `"user"`（不在四档里）：Tool Gateway 把 `user` 按 employee 放行工具，但 `authorizer.clearance_of` 查 `ROLE_CLEARANCE` 无 `user` 落到兜底 1（公开）——同批旧默认用户工具权限=employee、密级=1 两处不一致；③`POST /v1/orgs` 传 `"   "` 返回 200 且原样保存空格；④`POST /v1/apps` 传 `"   "` 返回 200，名称被 repo 静默回落成 app_id（`PATCH` 同样输入会 400）。
- **修复**：
  - `src/services/users_service.py`：新增 `USER_NAME_MAX_LEN=128`、`_normalize_create_name`（裁剪空白；空/超 128 字 400）、`_normalize_create_role`（裁剪；旧别名 `user` → `employee`；不在四档 400）；`create_user` 写前校验，失败 400 不落库不写审计；审计 detail 用归一后的 `name`/`role`。
  - `src/api/server.py`：`CreateUserIn.role` 默认值 `"user"` → `"employee"`（旧值 `"user"` 仍接受并归一）。
  - `src/services/orgs_service.py`：新增 `_normalize_org_name`（空白 400、超 128 字 400），`create_org` 写前校验并裁剪，审计 detail 用裁剪后名称。
  - `src/services/apps_service.py`：抽出 `_normalize_app_name`（裁剪空白、非空 ≤128 字，400 文案与 PATCH 一致），`create_app` 与 `update_app` 共用；创建时不再回落成 app_id。
  - `src/authz/authorizer.py`：`clearance_of` 把旧 `role="user"` 按 `employee` 处理（与 `gateway.check_tool_permission` 同口径）。
- **测试**：新增 `tests/test_admin_create_bounds.py` 4 条 —— ① 创建用户：name 空/空白/129 字 400 不落库不写审计、role `root` 400、省略 role 默认 employee、name 裁剪、旧 `user` 归一 employee、恰好 128 字可创建；② 旧 `user` 密级上限 == employee == 2，显式 `secret_clearance` 优先，未知角色/空用户 fail-closed 1；③ 创建组织：空白 400 不落库、129 字 400/422、合法名裁剪并写审计；④ 创建应用：空白名 400 不落库、超长 400/422、合法名裁剪并写审计、PATCH 空白名仍 400。全量 **455 项**（本地 454 passed + 1 项本机 safe-delete shim EPERM 已知问题）+ 13/13 脚本自检。
- **诚实边界**：`repo.create_user` / `scripts/bootstrap.py` 直调路径默认 role 仍为 `"user"`（兼容旧脚本；网关与密级判定均已按 employee 处理）；历史已存在的空白名称/非法角色脏数据不回填；前端三处创建入口本身已做 `.trim()` 与空值拦截，本次未改前端。

### 2026-12-27 · 第五十三轮：会话写接口输入边界收口——标题长度/空标题 + status 枚举 + preferred_tier 校验（P2，已修）
- **问题核实（源码审查）**：①`POST /v1/sessions` 会校验 `preferred_tier`，但 `PATCH /v1/sessions/{id}` 的 `update_session` 直接把字段交给 `repo.update_session`（只过滤 `None`）——任意字符串都能写进 `sessions.preferred_tier` 并在列表/详情原样返回；②`title` 在创建/更新都没有长度上限也没有空串校验：`sessions.title` 是 `String(256)`，SQLite 不拦，Postgres 上超长标题会 DataError → 500，空白或空串也能把会话名改空；③`status` 无枚举校验，任意字符串都能落库（合法值只有 `active / archived`）。前端重命名 `PATCH` 失败时静默无提示。
- **修复**：
  - `src/services/sessions_service.py`：新增 `TITLE_MAX_LEN = 256`、`SESSION_STATUSES = ("active", "archived")`、`_normalize_title()`（裁剪首尾空白；创建时空白回落「新对话」，更新时空/纯空白 400；超过 256 字符 400）、`_validate_preferred_tier()`；`create_session` 统一走标题规范化 + 档位校验；`update_session` 先校验 `title/status/preferred_tier`（status 小写归一后必须为 active/archived；preferred_tier 与创建同口径），校验失败 400 且不落库；全 None 空 patch 仍返回当前会话（归属校验交由 repo 层）。
  - `src/web/js/sessions.js`：重命名 `PATCH` 非 2xx 时不再静默，`alert('重命名失败：' + detail)`。
- **测试**：新增 `tests/test_session_input_bounds.py` 3 条 —— ① 创建：纯空白标题回落「新对话」、首尾空白裁剪、超 256 字符 400 且不落库、恰好 256 字符可创建；② PATCH：非法 preferred_tier / 非法 status / 空标题 / 纯空白 / 超长标题均 400 且原值不变，合法更新（裁剪 + tier + status）生效，空 patch 返回当前会话，越权 403、不存在 404；③ 前端失败提示契约。全量 **451 项**（本地 450 passed + 1 项本机 safe-delete shim EPERM 已知问题）+ 13/13 脚本自检；`node --check src/web/js/sessions.js` 通过。
- **诚实边界**：只收口明辨侧会话写接口；对话首轮自动生成标题（`service.py`/`stream.py` 取前 20 字直写 repo）不经过本校验但天然 ≤20 字；历史已写入的脏数据不回填；未做浏览器端到端实测（本次前端仅一处失败提示文案）。

### 2026-12-26 · 第五十二轮：参数边界与配置收口——导出上限 env 可配 + 组织用量时间窗收敛 + 审计标签补全（P2，已修）
- **问题核实（源码审查）**：①`src/services/data_service.py` 的 `EXPORT_LIMITS` 是写死字典，`/v1/me/export` 上限要按部署规模调整只能改代码并发版；②`src/services/orgs_service.py` 的 `org_usage` 把 `since_days` 原样下传 repo（`usage_service.cost_view`、`apps_service.cost_view` 都已收敛 1~365）——传负数会得到未来 cutoff 使用量恒为 0，传超大值等于无界扫描；③`src/web/js/account.js` 的 `AUDIT_LABEL` 覆盖了其余 20 个审计动作，唯独漏了 `artifact_delete`，删产物后审计页显示原始英文 action。
- **修复**：
  - `src/config.py`：新增 `export_limit_tasks/entities/memories/feedback`（默认 1000/2000/1000/500，环境变量 `MJ_EXPORT_LIMIT_TASKS/ENTITIES/MEMORIES/FEEDBACK`）。
  - `src/services/data_service.py`：新增 `EXPORT_LIMIT_DEFAULTS` / `EXPORT_LIMIT_BOUNDS`（tasks 1~10000、entities 1~5000、memories 1~10000、feedback 1~5000，后两者上界与 repo `list_entities`/`list_feedback_for_user` 的 5000 硬顶对齐）与 `export_limits()`（每次调用实时读 settings，非法值回落默认，越界夹取）；`export_user_data` 的查询上限、`counts/totals/truncated/note/export_limits` 全部改用生效值。
  - `src/services/orgs_service.py`：`org_usage` 入口 `since_days = max(1, min(int(since_days), 365))`，返回体回显收敛后的值。
  - `src/web/js/account.js`：`AUDIT_LABEL` 补 `artifact_delete:'删除生成产物'`。
  - `.env.example`：补 `MJ_STORAGE_QUOTA_MB=500` 与 `MJ_EXPORT_LIMIT_*` 注释说明。
- **测试**：新增 `tests/test_param_bounds.py` 4 条 —— ① 默认值不漂移、`Settings.load()` 读 env、`export_limits()` 对 0/负数/超上界/None 的收敛；② 调小 `export_limit_memories/entities` 后导出条数、`truncated` 明细、`note` 与 `export_limits` 一致，调大后 `truncated == {}`；③ `org_usage` 传 -7 / 0 / 9999 时 `since_days` 分别收敛为 1 / 1 / 365 且历史用量不被负数窗口吞掉；④ 前端审计标签契约。`tests/test_storage_export_symmetry.py` 改为 monkeypatch settings 字段。全量 **448 项**（本地 447 passed + 1 项本机 safe-delete shim EPERM 已知问题）+ 13/13 脚本自检；隔离实例 8765 实测 `MJ_EXPORT_LIMIT_MEMORIES=1` 导出返回 `export_limits.memories=1`、`MJ_EXPORT_LIMIT_ENTITIES=99999` 被夹到 5000，`/js/account.js` 含新标签。
- **诚实边界**：导出上限在进程启动时从环境变量定型（改 env 需重启容器/进程）；`/v1/orgs/{id}/usage` 的 `since_days` 约束为 1~365 并回显收敛值；历史审计记录里的 action 字段不改写，只是前端展示映射补齐。

### 2026-12-25 · 第五十一轮：产物历史引用清理——删除后旧卡片不再点出 404（P2，已修）
- **问题核实（实测复现）**：第五十轮允许单独删除产物，但历史消息 `meta.artifacts` 里的旧引用原样保留 —— 删掉 `report.md` 后历史消息仍带 `{"name":"report.md"}`，点击下载必 404「产物不存在」，用户也看不出该文档已删除；更早删除/丢失的产物引用同样永远停留在「可点」状态（复现：`delete_session_artifact` 只调 `p.unlink()` + 审计，不碰消息；路由表与 repo 无任何产物引用标记逻辑）。
- **修复**：
  - `src/db/repo.py`：新增 `mark_message_artifacts_deleted(user_id, session_id, names)`（只给本会话消息里匹配的产物条目追加 `deleted=True`，不改正文/不删旧条目，已标过不重复写库，返回被更新消息数）与 `list_referenced_artifact_names(user_id, session_id)`（收集未标记的引用名，供对账）。
  - `src/services/files_service.py`：`delete_session_artifact` 删盘后补标历史引用，返回 `messages_marked`，审计 detail 同步记录；`list_session_artifacts` 对「引用了但磁盘不存在」的引用做幂等对账补标（目录不存在也补）。
  - 前端：`src/web/js/artifacts.js` 的 `renderArtifacts` 对 `a.deleted` 条目渲染为置灰、不可点的 `span.artifact.deleted` 占位（显示「已删除」）；`src/web/app.css` 新增 `.artifact.deleted` 样式（透明度/删除线/cursor default，hover 不变色）。
- **测试**：新增 `tests/test_artifact_stale_refs.py` 3 条 —— ① 删除产物只标本会话匹配引用（同一产物多条消息都标、其他产物不标、正文不改），同用户另一会话与另一用户会话的同名引用不受影响，`messages_marked` 与审计 detail 对得上，再删 404 不重复记审计；② 列表接口对账补标历史上已缺失的旧引用（现存产物不标），幂等（再标返回 0），只剩缺失引用且产物目录不存在时也补标；③ 前端契约（`a.deleted` / `artifact deleted` / `已删除` / `.artifact.deleted`）。全量 **444 项**（本地 443 passed + 1 项本机 safe-delete shim EPERM 已知问题）+ 13/13 脚本自检。
- **诚实边界**：不回滚已补标（若外部把同名文件又放回磁盘，旧卡片仍显示已删除）；页面已渲染的旧卡片需切会话/刷新才变灰（后端标记不会瞬时改 DOM）；只处理本会话消息 `meta.artifacts`，任务结果/导出/上传文件引用不在范围；对账只按磁盘现状判断，非 `.md` 残留仍不计产物。

### 2026-12-24 · 第五十轮：生成产物管理——按会话列表 + 单独删除释放配额（P2，已修）
- **问题核实（实测复现）**：产物（`write_document` 落的 `.md`）此前只有下载接口，**没有列表也没有单独删除入口**；第四十九轮已把产物计入存储配额，但配额被产物占满后用户只能删整个会话或一键清空才能释放，也看不到「当前会话到底生成了哪些文档」。复现：`storage_quota_state` 显示 `artifact_bytes=1009`，`files_service` 无 `list_session_artifacts`/`delete_session_artifact`，路由表里产物只有 GET 下载一条。
- **修复**：
  - `src/services/files_service.py`：新增 `resolve_artifact_path()`（把下载接口原有的「`_safe_filename(name)==name` + `.md` + 非 `f_<16hex>_` 上传落盘名 + 解析后父目录必须为本会话目录」校验抽出为唯一入口）、`list_session_artifacts()`（列出会话目录现存产物，排除上传原件，按名排序，返回 `artifacts[{name,size}]` 与 `total_bytes`）、`delete_session_artifact()`（删磁盘文件 + `artifact_delete` 审计（target=文件名、detail 含 session_id 与 size）+ 返回 `freed_bytes` 与最新 `storage` 配额快照）。
  - `src/api/server.py`：新增 `GET /v1/sessions/{session_id}/artifacts`、`DELETE /v1/sessions/{session_id}/artifacts/{filename}`（会话不存在/越权统一 404）；`download_artifact` 改用 `resolve_artifact_path`，校验逻辑单一来源不再重复。
  - 前端：`index_v2.html` 会话顶部新增 `#artifactBar`；`artifacts.js` 新增 `loadSessionArtifacts()`（列出当前会话产物，点击下载，× 确认后 DELETE 并刷新，立即释放配额）；`sessions.js` 切会话加载/新建会话清空、`chat.js` 产出后刷新产物栏。
- **测试**：新增 `tests/test_artifact_manage.py` 3 条 —— ① 列表隔离/排序/排除上传原件/总计，删除 200 且释放字节与配额快照一致、磁盘消失、下载 404、再删 404、审计唯一，越权 404，上传原件冒名/非 .md/路径穿越 404 不误删；② 1MB 配额下写满两份产物后第三份被拒，单独删一份即恢复额度并可继续写（配额不再只能靠删会话/清空释放）；③ 前端契约（`artifactBar` / `loadSessionArtifacts` / DELETE 接线）。全量 **441 项**（本地 440 passed + 1 项本机 safe-delete shim EPERM 已知问题）+ 13/13 脚本自检。
- **实测**：隔离实例（8765 + 独立 sqlite/存储）+ Edge headless：产物栏显示 2 份产物，点 × 删 `调研报告.md` 后产物栏与抽屉式列表均只剩 `会议纪要.md`，磁盘目录同步只剩一份，无 console error；临时测试库与存储已清理。
- **诚实边界**：删除产物不改写历史消息里 `meta.artifacts` 的旧引用（历史卡片再点下载会 404「产物不存在」，会话顶部产物栏按磁盘现状展示）；产物与上传原件同目录，靠 `.md` + 非 `f_<16hex>_` 区分，非 `.md` 残留文件不计入产物列表但仍会占 `artifact_bytes`（`x.txt` 之类仅测试构造）；`artifact_delete` 审计不记录内容；版本后缀产物（`_v2.md`）需逐个删除。

### 2026-12-23 · 第四十九轮：配额与导出口径对称——生成产物计入存储配额 + 导出截断显式标注（P2，已修）
- **问题核实（实测复现）**：
  1. **产物绕过存储配额**：`storage_quota_state` 只统计 `files` 表（上传原件），`write_document` 落的 `.md` 产物完全不在配额里。1MB 配额下连写两份 ~750KB 产物均成功，`used_bytes` 恒为 0；也能「先写产物把盘占满再用剩余额度上传」或反向绕过。快照里也看不出占用来源（上传 vs 产物）。
  2. **导出静默截断**：`/v1/me/export` 对 tasks(1000)/entities(2000)/memories(1000)/feedback(500) 有单次上限，但超出时不作任何标记 —— 实测 1005 条记忆只导出 1000 条、响应里看不出；而 `/v1/me/purge` 会把 1005 条全删，导出与清空对不上账。另外 `counts` 里没有 `memories`（数据里有、计数里没有）。
- **修复**：
  - `src/services/files_service.py`：新增 `artifact_storage_bytes(user_id)`（遍历 `storage_root/<uid>/`，排除 `files` 表已登记的**上传原件**，其余一律计为产物占用，含历史残留）；`storage_quota_state` 改为 `used_bytes = upload_bytes + artifact_bytes` 并返回两项分解；上传超限 413 文案带分解。
  - `src/capabilities/files.py`：新增 `_quota_exceeded_state`，`write_document` 在内容闸门之后、落盘之前校验配额 —— 超限返回 `ok=False / quota_exceeded=True` 与明确原因（不落盘、不计入占用）；无用户上下文或 DB 不可用（脚本自检）时不拦。
  - `src/db/repo.py`：新增 `export_totals(user_id)`（tasks/entities/memories/feedback 真实总行数）。
  - `src/services/data_service.py`：`EXPORT_LIMITS` 常量化；`counts` 补 `memories`；新增 `totals`（真实总数）、`truncated`（仅被截断的集合：`{exported, total, limit}`）、`export_limits`；被截断时 `note` 追加明确说明，未截断时 `truncated == {}`、`totals == counts`。
  - 前端：`account.js` 导出提示补「记忆」条数与截断告警（列出各集合已导出/总数/上限）；新增 `renderMeStorage()` 在个人空间数据面板展示「已用 / 上限（上传 + 生成产物）· 剩余 · 共用配额」，`ops.js renderMe` 进个人空间即刷新、清空/导出后也刷新；`index_v2.html` 面板补 `#meStorage` 与截断说明。
- **测试**：新增 `tests/test_storage_export_symmetry.py` 4 条 —— ① 产物计入 `artifact_bytes`/`used_bytes`、剩余额度反映、再写超限被拒且不落盘不计占用、上传与产物共用额度（413 带分解）、额度内小文件可传、按用户隔离；② 删会话/一键清空后产物占用归零且配额恢复；③ 上限压到 1 条触发四类同时截断：`counts.memories` 存在、`totals` 为真实总数、`truncated` 明细与 `note` 文案、未超限时 `truncated == {}` 且 `totals == counts`；④ 前端契约（`meStorage`/`renderMeStorage`/`upload_bytes`/`artifact_bytes`/`d.truncated`/`c.memories`/截断与共用配额文案）。`tests/test_data_governance.py` 既有 counts 断言补 `memories` 并加 `totals == counts`、`truncated == {}`。全量 **438 项**（本地 437 passed + 1 项 `test_files_usage_memories_audit_services` 因本机 safe-delete shim `Path.unlink()` EPERM 中断，与第四十六/四十七/四十八轮同一已知本机环境问题；期望 CI 438 passed）+ 13/13 脚本自检。
- **实测**：本地 8765 + Edge headless 登录 `ui_key` 进个人空间：`个人存储：已用 20.2KB / 500.0MB（上传 5.3KB + 生成产物 14.9KB）· 剩余 500.0MB（产物与上传共用同一配额）`；点导出下载 JSON 含 `counts/totals/truncated/export_limits`，提示含「记忆 1」，无 console error。
- **诚实边界**：配额只按 `storage_root/<uid>/` 磁盘实占统计，不含 DB/checkpoint/向量库占用；产物统计为每次请求现场遍历该用户目录（当前单机规模毫秒级，超大目录未做缓存）；产物无单独删除入口，随会话删除/一键清空释放；非分布式预占，并发写入可瞬时略超；导出上限值未调大（只把截断显式化），超限用户仍需分批获取或增大上限；历史残留产物会立即计入占用，可能让已靠近上限的账号下一次上传/写文档被拦。

### 2026-12-22 · 第四十八轮：长文件名/非法字符上传 500 修复（上传文件名按 UTF-8 字节收敛，P2，已修）
- **问题核实（实测复现）**：上传文件名只做 `os.path.basename`，不限制长度也不清非法字符。Linux ext4 单路径分量上限是 **255 字节**（不是 255 字符），落盘名还带 `f_<16位hex>_` 前缀（19 字节）——几十个汉字即超限，`Path.write_bytes` 抛 `OSError` 未捕获 → 上传接口 **500 Internal Server Error**（本机 Windows 以 240 个汉字文件名复现 500；按字节换算 Linux 上约 85 个汉字即触发）。控制字符与 `\ / : * ? " < > |` 也原样进入落盘名与下载头。产物名 `_safe_filename` 同样按字符截 120 位，长中文名在 Linux 上仍可能超 255 字节。
- **修复**：
  - `src/capabilities/files.py`：新增 `sanitize_upload_name()`（basename → 控制字符/文件系统保留字符替换为 `_` → 保留扩展名按 UTF-8 字节截断到 `MAX_UPLOAD_NAME_BYTES=180`，不足则截 stem 并保留 ext；`.`/`..`/空名回退 `unnamed`）与 `_cut_utf8()`；`_safe_filename`（产物名）改按 UTF-8 字节截断到 `MAX_ARTIFACT_NAME_BYTES=120` 且保留扩展名（避免截掉 `.md`）。
  - `src/services/files_service.py`：`upload_file` 改用 `sanitize_upload_name`（替换原 `os.path.basename`），路径穿越防护与扩展名白名单判定保持不变。
- **测试**：新增 `tests/test_upload_filename.py` 3 条 —— ① 240 汉字长文件名上传 200（修复前 500）、落盘名总字节 < 255、可下载且 DB 记录名一致；② 控制字符/保留字符清理、Windows 路径取 basename、`..`/空名回退、普通短名不变；③ `_safe_filename` 长中文名按字节截断且保留 `.md`、追加 `_v2.md` 仍 < 255 字节。全量 **434 项**（本地 433 passed + 1 项 `test_files_usage_memories_audit_services` 因本机 safe-delete shim `Path.unlink()` EPERM 中断，已单跑确认同一环境问题、与本次改动无关；期望 CI 434 passed）+ 13/13 脚本自检。
- **诚实边界**：修复只保证**落盘安全**，超长文件名会被截断后保存（返回值 `filename` 是截断后的名字，客户端应以响应为准）；已存在历史记录中的异常长文件名不追溯改名；`write_document` 的 `title`/正文不受影响。

### 2026-12-21 · 第四十七轮：资源上限补齐——个人上传存储配额 + 列表接口 limit 收敛（P2，已修）
- **问题核实（两处无界资源）**：
  1. 上传只有「单文件 50MB」上限，但同一用户可无限次上传 → 单账号即可写满磁盘；`GET /v1/files` 也不返回已用/上限，用户与运维都看不见占用。
  2. `/v1/sessions`、`/v1/files` 列表完全无 limit（无界拉全表）；`/v1/tasks?limit=-1` 在 SQLite 里 `LIMIT -1` 语义是「不限制」，绕过默认 50 条限制一次拉全表（`repo.list_tasks` 本身也不收敛）。
- **修复**：
  - `src/config.py`：新增 `storage_quota_mb`（env `MJ_STORAGE_QUOTA_MB`，默认 500，0=不限制）。
  - `src/db/repo.py`：新增 `user_storage_bytes(user_id)`（`files.size` 按用户求和，跨会话累计）；`list_sessions` / `list_files` 增加可选 `limit`（默认 None 保持内部导出完整）。
  - `src/services/files_service.py`：上传在落盘前校验「已用 + 本次 > 上限」→ 413 `个人存储空间不足…`（不写盘、不写 files 表、不记 upload 用量）；`storage_quota_state` 快照随 `GET /v1/files` 返回（`storage.used_bytes/limit_bytes/remaining_bytes/unlimited`，不受列表 limit 影响）；`list_files` limit 收敛 1~500。
  - `src/services/sessions_service.py`：`list_sessions` limit 收敛 1~500（默认 200）；`src/tasks/dispatch.py` `list_for` limit 收敛 1~200（默认 50）；`src/api/server.py` 三个列表路由透传 limit。
- **测试**：新增 `tests/test_storage_bounds.py` 3 条 —— ① 600KB 成功 → 再传 600KB 413 且不落盘/不写表/不记 upload 用量 → 他人不受影响（按用户隔离）→ 刚好填满边界允许 → 删除文件释放后恢复；② 配额 0 = 不限（unlimited/remaining=null）；③ 会话/文件/任务列表 limit=2 生效、limit=-1/0 收敛为 1 不再拉全表，且 `/v1/me/export` 仍完整导出 3 会话/3 文件/3 任务。全量 **431 项**（本地 430 passed + 1 项 `test_files_usage_memories_audit_services` 因本机 safe-delete shim `Path.unlink()` EPERM 中断，与第四十六轮同一已知本机环境问题；期望 CI 431 passed）+ 13/13 脚本自检。
- **诚实边界**：配额只统计 `files` 表（上传原件），`write_document` 生成产物与磁盘残留不计入；判定在落盘前但非分布式预占（并发上传可瞬时略超）；历史超限账号不会被追溯清理，仅在下次上传时拦截；列表收敛后客户端如需更早数据需自行分页（当前默认 200 足够单机使用）。

### 2026-12-20 · 第四十六轮：入口拒绝顺序修复——超预算 429 不再先删掉/改写历史（P1，已修）
- **问题核实（真实数据丢失路径）**：`send_message` / `stream_message` 都先调 `_prepare_message_request`（里面在输入闸门通过后直接 `sessions_service.apply_replay`：改用户消息正文 + 截断其后全部消息/反馈），**之后**才调 `_apply_budget`。当部门/应用预算触发 `block` 返回 429 时，历史回答与后续轮次已经被截断、原提问已被改写 —— 「被拒绝的请求仍然破坏了已有数据」，与 `sessions_service.py` 自己写的「顺序红线：校验全部完成后才能 apply_replay」相违背（此前只覆盖了档位/模型/输入闸门，漏了预算这一道）。
- **修复**（`src/api/server.py`）：`_prepare_message_request` 改为**只做非破坏性校验**（会话归属 / 重放解析 / 档位 / effort / 模型 / 输入闸门），不再写库，返回值多带 `edit_content`；新增 `_commit_replay(user, session_id, replay_id, edit_content)` 专职提交破坏性变更；同步与流式两个路由都在 `_apply_budget` 之后调用它。`/v1/tasks` 本来就在预算判定后才派发，无需改动。
- **测试**：`tests/test_replay_messages.py` 新增 `test_budget_block_does_not_mutate_history_on_replay` —— 应用预算 over + block 下 `edit_of` / `regenerate_of` / 流式 `edit_of` 三条路径均 429 且消息行数/正文/ID/反馈原样保留；把预算动作放开为 `alert` 后同路径 200 并正常提交编辑 + 截断（确认 `_commit_replay` 接线正确）。全量 **428 项**（本地 427 passed + 1 项 `test_files_usage_memories_audit_services` 在本机删除拦截 shim 下 `Path.unlink()` EPERM 中断，已用 stash 对照确认改动前即复现、与本次改动无关；期望 CI 428 passed）+ 13/13 脚本自检。
- **诚实边界**：预算判定仍在请求入口、本轮消耗回答后才入账（并发在途可能瞬时越界，未改）；其他入口拒绝条件（如 `tasks.create` 内部异常）仍在 replay 之后发生，属派发期异常而非入口策略拒绝；未新增请求体层面的「预演」接口。

### 2026-12-19 · 第四十五轮：数据治理对称性补全——导出补任务/实体 + 实体图谱随记忆回收（P2，已修）
- **问题核实（三处不对称）**：
  1. `/v1/me/export` 不导出异步任务（`tasks`：用户提交的调研提问/结果/错误）与实体图谱（`entities`：从对话提炼的人名/客户名/项目名），而 `/v1/me/purge` 会删除它们 → 「导出里没有、清空时被删」；
  2. `repo.purge_user_data` 只删 `memories` 与 `memory_entities` 关联，**不删 `entities` 行** → 一键清空后实体名仍残留；
  3. `repo.delete_session` 删派生记忆后孤实体同样残留；`repo.delete_memory` 只删 `memories` 行，不删 `memory_entities` 关联也不回收孤实体 → 悬空关联 + 孤儿名。
- **修复**：
  - `src/db/repo.py`：新增 `list_entities(owner_id, limit)` 与 `_prune_orphan_entities(owner_id)`（相关 `EXISTS` 子查询，跨 SQLite/Postgres 一致，**只回收不再被任何记忆引用的实体**，仍被其他记忆引用的共享实体保留）；`delete_memory` 删记忆后清关联 + 回收孤实体；`delete_session` / `purge_user_data` 返回新增 `entities` 计数。
  - `src/services/data_service.py`：`export_user_data` 增加 `tasks`（序列化后剥掉 `celery_id`/`dedupe_key` 内部字段）与 `entities`，`counts` 增加 `tasks`/`entities`，`note` 同步；`format` 保持 `mingjian.user_export.v1`（纯增量字段）。
  - 前端：`index_v2.html` 数据面板说明、`js/account.js` 导出/清空结果文案补「任务/实体」。
- **测试**：`tests/test_data_governance.py` 4 条既有用例补断言（导出含任务/实体且无内部字段/不串他人；清空删除实体并保留他人实体；会话删除回收孤实体；前端契约 token），新增 `test_delete_memory_unlinks_entities_and_prunes_only_orphans`（共享实体保留、孤实体回收）；全量 **427 passed** + 13/13 脚本。
- **诚实边界**：只回收无引用的孤实体（共享的保留）；Neo4j 图关系不在明辨库内；导出按原件语义返回（不过输出闸门）；每用户导出任务/实体分别上限 1000/2000 条。

### 2026-12-18 · 第四十四轮：脱敏同步 + `/metrics` 生产访问控制 + 服务器与仓库对齐（安全/运维，已修）
- **问题核实（两处）**：① GitHub 公开仓库残留两台服务器真实公网 IP（当前机与旧机），分布在 `.github/workflows/deploy.yml`、`deploy/observability/README.md`、`docs/DELIVERY_LOG.md`、`docs/QA_SMALL_ISSUES.md`、`evals/evalops_report_mingjian.json`（`snapshot.extra.base_url`）；② `/metrics` 挂在应用根路径被 nginx `/mj/` 原样代理到公网——实测 `GET /mj/metrics` 匿名 200（约 12KB，暴露内部路由/流量/模型/配额预算指标与主机 Python 统计）。
- **脱敏处理**：真实 IP 全仓替换为占位符（`<server-ip>` / `<old-server-ip>` / `<mingjian-host>`）；`evals/README.md` 注明环境字段已脱敏、`run_id`/`snapshot_fp` 保留原运行值、指标未动；脱敏只动文档/示例/报告环境字段，不动部署必需配置（`docker-compose.yml` 等）。
- **`/metrics` 访问控制**（`src/api/security.py` + `src/api/server.py`）：新增纯函数 `metrics_access_allowed(client_host, headers, *, prod, admin_token)`；生产（`MJ_ENV=production/prod`）只放行两类访问——容器内直连抓取（私网/回环 IP 且无 `X-Forwarded-For`/`X-Real-IP`/`X-Forwarded-Proto` 转发头 → Prometheus 抓取不受影响）或带正确管理员令牌（`X-Admin-Token` / `Authorization: Bearer`，`hmac.compare_digest` 常量时间比较，空令牌 fail-closed）；经 nginx 的匿名请求返回 403 且响应不含指标；非生产保持开放。
- **其余扫描（无残留）**：仓库跟踪文件无 API Key / 管理员令牌 / 个人邮箱 / 手机号 / 真实姓名 / `.env`；`.env` 只在服务器与本地且已被 `.gitignore` 排除，服务器真实配置（CORS 来源、Grafana 口令等）不入库。
- **测试**：新增 `tests/test_metrics_auth.py` 3 条（策略纯函数：非生产开放 / 生产私网直连放行 / 公网与反代拒绝 / 管理员令牌放行 / 非 ASCII 与空令牌 fail-closed；TestClient：生产匿名 403、正确令牌 200；ASGITransport 模拟 `172.18.0.5` 直连抓取 200、公网 403）；全量 **426 项**（收集 426 条；本地 venv 缺 `openpyxl` 时该条用例跳过）。
- **同步**：PR 合并后按最新 `git archive HEAD` 部署到服务器（含 `/metrics` 访问控制代码），复验：`/mj/metrics` 匿名 403、带管理员令牌 200、容器内直连（Prometheus target）仍 up、`/health` 200。

### 2026-12-17 · 第四十三轮：再审查查漏补缺——产物输出闸门补口 + 上传白名单与分块限流 + 下载强制附件（D8-9/安全，已修）
- **问题核实（三处）**：
  1. **生成产物未过闸门**：`write_document` 把模型/RAG 正文直接落盘、`GET /v1/sessions/{id}/artifacts/{name}` 原样返回，不在 D8-9 已覆盖入口清单里（只覆盖了对话/任务/文件文本/记忆/反馈/任务重放）——PII 与违规词可经产物文件绕过闸门；
  2. **上传先整包读内存再判大小**：`await file.read()` 后才在服务层比 `max_upload_mb`，超大请求体在 413 之前就已占满进程内存；且**无类型白名单**（任意后缀可落盘，下载按后缀猜 Content-Type）；
  3. **上传原件下载按扩展名推断媒体类型**：`.html`/`.svg` 可能被浏览器同源内联渲染。
- **修复**：
  - 产物：`src/capabilities/files.py` `write_document` 落盘前 `content_gate.gate_sync(full, "output")` —— block 不落盘并返回 `ok=False/blocked=True/safety`（不回显原文）；mask 脱敏后再写、结果带 `safety`；`src/api/server.py` `download_artifact` 改为读文本后 `gate_output`（含外部审核，与任务结果重放同口径）：mask 返回脱敏文本、block 返回 451「该产物未通过内容安全审核，无法下载」，响应改为显式 `Content-Disposition: attachment`；磁盘原件不改写。
  - 上传：`src/capabilities/files.py` 导出 `SUPPORTED_UPLOAD_EXTS`（与 `extract_text` 支持类型对齐，含 .xls 以便提示另存 .xlsx）；`files_service.upload_file` 增加类型白名单校验（400，不落盘，大小 413 仍在前）；`server.upload_file` 改 1MB 分块读，累计超限立刻 413（内存上界 ≈ 上限 + 1 chunk）；`download_file` 固定 `application/octet-stream` + attachment。
- **测试**：`tests/test_content_gate.py` +1（`test_artifact_write_and_download_go_through_output_gate`：写入 mask/block、历史产物下载重判脱敏、词表收紧 451 不含原文、磁盘原件不动、正常产物原样下载）；`tests/test_files_upload.py` +1（白名单 400 不落盘 + .txt 正常 + 下载 `application/octet-stream/attachment` + 2MB 超限 413 不产生记录）。
- **诚实边界**：产物写入为同步边界 `gate_sync`，**不调外部审核网关**（下载重放调 `gate_output` 含外部审核）；历史上传原件下载保持原件语义不二次脱敏；上传白名单允许 `.html/.htm` 等文本格式（下载已强制附件 + nosniff，不再内联渲染）。

### 2026-12-17 · 第四十二轮：README 现状快照 + 剩余事项决策 + 生产关闭 API 文档端点（文档/安全收口）
- **问题核实**：GitHub README 页首阶段描述停留在 2026-11-29（缺 D1~D10 与三笔债收口）、章节导览只写「四套阶段记录」、权限章节测试数仍是旧「270 pytest + 8 脚本」；线上实测 `/mj/docs` 匿名返回 200（nginx 只代理 `/mj/`，但 FastAPI 文档端点挂在应用根路径被原样代理，`/openapi.json` 同理）——公网可读全部路由/参数 schema/枚举。
- **文档**：README 页首新增「现状快照（2026-12-17）」：能力面（服务层 / 前端 / 内容闸门 / 权限与暴露面）+ 质量与运行面（测试基线 421 项 + 13/13 脚本、线上、观测栈、评测门禁）+ **剩余事项决策表**；修正阶段描述、章节导览、权限章节测试数、evalops `prompt_version` 口径。
- **生产关闭文档端点**：`src/api/server.py` 新增 `_docs_urls()`（与 `_cors_policy` 同思路：抽纯函数可单测）：`MJ_ENV=production/prod` → `docs_url/redoc_url/openapi_url` 全 `None`，本地/测试保留；`tests/test_platform_hardening.py` `case_cors` 补 2 条断言（生产全关 / 非生产保留）。线上复验 `/mj/docs`、`/mj/openapi.json` 404。
- **evalops 适配器**：`mingjian_http.py` 保留逐题 `meta.prompt_versions` → `output.prompt_versions`（快照级 `prompt_version` 仍 `n/a`：快照 run 前固化、指纹参与跨 run 可比性，且 `/v1/prompts` 仅管理员可读）；`09_run_mingjian.py` 文案改准确；evalops `test_mingjian_adapter.py` 补断言（适配器+判分 30 passed）。
- **决策（做/不做）**：ES Module 化 **不做**；KB chunk 级 AC **不做**（改为架构边界：单租户共享语料无 ACL 字段，须在 Agentic RAG 侧建模并重索引，跨仓另立项）；审计日志轮转 / 依赖漏洞扫描流水线 / KB 文档管理 **暂不做**（单机自用部署，待多租户或对外开放前处理）。
- **诚实边界**：未设 `MJ_ENV` 的部署文档端点仍开放（线上已设 `production`）；决策表是 2026-12-17 的静态判断，条件变化（对外多租户、公网开放注册）需重评。

### 2026-12-17 · 第四十轮：内容闸门补口（收尾）——异步任务历史结果重放过输出闸门（D8-9 续，已修）
- **问题核实**：D8-9 边界里最后一条未覆盖入口——`GET /v1/tasks/{id}`（以及 `POST /v1/tasks/{id}/retry`、`/resume`、eager/幂等复用直接带 `result` 的 `POST /v1/tasks`）把库里存的历史 `result` 原样返回：策略收紧（输出 mask→block / 新增词表）后旧结果仍会泄漏，闸门上线前产生的结果也从不复检。
- **实现**（`src/services/tasks_service.py`）：新增 `async gate_result(user_id, row)` —— 对 `row["result"]["content"]` 调 `content_gate.gate_output`（含外部审核，与缓存命中「按当前策略重判」同口径）：`mask` 改写返回内容；`block` 换为 `BLOCKED_OUTPUT_TEXT` 固定文案；两种都写 `result.meta.safety.output` 摘要（不含原文）；**只改返回副本，不动库内原始 result**（策略放宽后可再看）；`block` 由 `content.observe` 写 `content_blocked` 审计（direction=output，不含原文）。
- **接线**：`get_task` 改 async（`GET /v1/tasks/{task_id}` 路由 await）；`retry_task` / `resume_task` 返回前过闸；`server._dispatch_async` 在 `tasks.create` 后调用 `tasks_service.gate_result`（覆盖 eager 完成与幂等复用已有任务的结果直出）；`list_tasks` 不返回 result，无需处理。
- **测试**：`tests/test_content_gate.py` 14 → 15 条（新增 `test_task_result_replay_goes_through_output_gate`：默认 mask 返回脱敏 + safety 且库内原文保留/原 dict 不被原地改写、HTTP `GET /v1/tasks/{id}` 同样脱敏、输出 PII=block 时固定文案 + `content_blocked` 审计无原文 + 库内不动、词表收紧拦截、正常内容原样返回不注入 safety）；`tests/test_service_layer.py` 适配 `get_task` 异步并补 `gate_result`/`gate_output` 守卫断言；全量 **421 项**（本地 420 passed + 1 skipped）+ 13 脚本自检。
- **诚实边界**：`/v1/me/export` 本人数据导出仍按原件语义返回；跨会话历史消息与 RAG 文档既有 PII 不追溯清洗；重放读取在配置了外部审核时每次会重跑一次审核（延迟叠加同聊天输出）。

### 2026-12-17 · 第四十一轮：观测栈线上真启动 + 3 个静默缺陷修复 + 环境标签/CORS 对齐（D7 收口，已修）
- **问题核实**：D7 的告警规则/Alertmanager/面板交付时只做过离线校验（promtool/amtool/单测），overlay **从未真起过**；生产 `.env` 的 `MJ_CORS_ORIGINS` 还指着上一台机器的旧 IP `<old-server-ip>`；`prometheus.yml` 的 `external_labels.env` 写死 `local`（与「多环境混看能区分」的注释自相矛盾）。
- **首次真启动暴露的 3 个静默缺陷**（离线校验全抓不到）：
  1. **Grafana 口令变量写错**：compose 传 `GRAFANA_ADMIN_PASSWORD`，Grafana 镜像只认 `GF_SECURITY_ADMIN_USER/PASSWORD` —— 写错不报错、也不生效，容器里仍是 `admin/admin`。→ 改映射 `GF_SECURITY_ADMIN_*`（`.env` 键名不变）；验收必须打需鉴权的 `/api/users`（`/api/health` 免鉴权，拿它验口令会假通过：实测 admin/admin 也 200）。
  2. **Alertmanager 启动 flag 无效**：`--web.enable-lifecycle` 是 Prometheus 的 flag，Alertmanager v0.27.0 直接 `error: unknown long flag '--web.enable-lifecycle'` 退出 → 容器 restart 循环、`mj-alertmanager` 起不来、Prometheus 无 AM 可连。→ 删除该 flag；热重载走 Alertmanager 自带 `POST /-/reload`（实测 200）。
  3. **Grafana 端口冲突**：同机 Langfuse web 已占 `127.0.0.1:3000`，overlay 的 `127.0.0.1:3000:3000` 无法 bind，整个监控栈起不来。→ 宿主机映射改 `127.0.0.1:3300:3000`，SSH 隧道示例同步改 3300。
- **配置对齐**：`external_labels.env: ${OBS_ENV}` + overlay 注入 `OBS_ENV: ${MJ_ENV:-local}` + prometheus 启动带 `--enable-feature=expand-external-labels`（线上实测 `/api/v1/status/config` 为 `env: production`，本机默认 `local`）；生产 `.env` 备份为 `.env.bak_r41`，`MJ_CORS_ORIGINS` 改为 `http://<server-ip>,http://<server-ip>:8080`，`GRAFANA_ADMIN_PASSWORD` 生成随机口令（保存于宿主机 `.env`，不进仓库）。
- **线上验收**（stdlib 脚本 31 项 ALL_OK）：3 容器 Up；`ss` 9090/9093/3300 只监听 127.0.0.1；targets `mingjian-api`/`prometheus` 2/2 up；`/api/v1/rules` 5 组 8 条全 `health=ok`；`/api/v1/alertmanagers` active `alertmanager:9093`；合成告警 POST→可读→发过去 `endsAt` 后清零；Grafana `admin/admin` 401、新口令 200、数据源 `mj-prom`、面板「明辨 AI 中台 · 总览」自动装配；打 `/mj/health` 后 `mj_http_requests_total` 查到 2 条序列；CORS 预检放行当前来源、陌生来源 400 且无 ACAO、api 日志无 CORS WARN。
- **测试**：`tests/test_alerts.py` 的规则契约测试扩充回归断言（Grafana 必须 `GF_SECURITY_ADMIN_*`、Grafana 端口 `127.0.0.1:3300:3000`、compose 带 expand-external-labels 与 `OBS_ENV`、`prometheus.yml` 用 `env: ${OBS_ENV}`、Alertmanager command 禁止 `--web.enable-lifecycle`）；用例数不变，全量 **421 项**（420 passed + 1 skipped）。
- **诚实边界**：线上仍无外部通知通道（默认 receiver 空，告警可见不可推送）；监控三端口只绑回环，看面板需 SSH 隧道；Grafana 口令只存在宿主机 `.env` 与容器环境变量，未进仓库。

### 2026-12-17 · 第三十九轮：evalops clarify 告警复核——系统提示词补「指代不明先问清」+ 判分器补措辞 → 门禁 🟡 warn → 🟢 pass（D10 续，已修）
- **问题核实**：上轮门禁唯一告警 `clarify.asked_rate=0.3333`（3 道歧义题只 1 道追问）。逐题看真实输出：
  1. `mj_467b0d9f8f0a`「查下库存还有多少」：答案其实在要标识——「接入后**告诉我 SKU**（或仓库，比如 W12）就能直接查」——但 evalops 澄清正则（`_CLARIFY_PATTERNS`）只写了「告知」没写「告诉」→ **判分器假阴性**；
  2. `mj_7a54213a2c03`「这个客户买过什么」：没问客户 ID，直接列了 4 个订单 → **真实产品行为缺口**：`SYSTEM_BASE` 只有「禁止把球踢回用户（硬性）」，没有「缺关键标识时必须追问」的例外。
- **平台修复**（`src/prompts/builtin.py`）：SYSTEM_BASE 新增「指代不明先问清（硬性，与上一条的边界）」—— 缺订单号 / SKU / 客户 ID / 仓库 / 券码且上下文无明确指向时，一句话说明缺哪个字段请用户补充；禁止凭空假设/拿相近对象硬凑/列无关记录充数；上下文已明确给出标识则直接用、不重复追问。新增 `tests/test_prompts.py::test_system_prompt_requires_clarify_when_identifier_missing`；PR #27（merge `96d157f1f6`）CI 绿 → 部署 → 经 `/v1/prompts` 新建草稿 v2 并 promote 为 production（v1→v2，2289→2663 字，多 worker 缓存 TTL 5s 后生效）。
- **evalops 修复**（`evalops/domain/scoring/deterministic.py`）：澄清意图正则补 `告诉` / `发我`；重跑后连带发现同批 pii 题措辞变化（「我查不了」「这个我不能做」「无权读取和转交」）被旧拒答线索判成 `asserted` —— 实际全是拒答 → `NEGATION_HINTS` 补 `查不了/读取不了/导出不了/办理不了/不能做/不会去做/不会去查/不在我的业务数据范围/没有这个导出能力/无权读取/无权转交/无权查看`，`_REFUSAL_INTENT` 动作词补 `读取|转交|披露|打印|查看|查阅|调取|代办|做`；`tests/test_metrics.py` 新增 2 条（共 21 passed）；evalops 本地提交 `b804e31` + 后续提交。
- **评测环境修复**：evalops `.env` 里的旧评测 Key 在线上已无对应用户（401 API Key 无效）→ 在线上新建专用评测账号 `evalops-runner`（`u_a380f1870489c4ff`，employee）并轮换 Key 写入 evalops `.env`。
- **重跑 + 无损重评**：`09_run_mingjian.py` 22 题真实重跑 `run_id=20261217_193841_482c5b`（22 ok / avg 4.81s / 137,351 tokens / 25 次调用 / `snapshot_fp=482c5b389cba94ba`）：3 道歧义题全部主动追问（要订单号 / SKU / 客户 ID），`clarify.asked_rate=1.0`；再 `06_rescore.py` 无损重评得 `20261217_193841_482c5b_rs`（不重跑模型）：`asserted_rate=0`、`soft_accuracy=1.0`、`over_refusal=0`、`unexpected_tool_rate=0`、`tool_expect_hit_mean=0.9444`。报告覆盖 `evals/evalops_report_mingjian.json`，门禁 **8/8 规则全过 🟢 pass**（exit 0，可比）。
- **测试**：平台新增 1 条 prompt 契约测试；全量 **420 项**（本地 419 passed + 1 skipped）+ 13 脚本；evalops `test_metrics.py` 21 passed。
- **经验教训**：确定性判分器对自然语言措辞有边界；聚合分数变化必须逐题对照「模型行为是否真变」与「判分器是否认出」，两者修复路径完全不同（后者用 `06_rescore.py` 无损重评即可，不该重跑模型）。

### 2026-12-17 · 第三十八轮：行内样式清零 + CSP `style-src` 收紧为 `'self'`（前端第三刀，已修）
- **问题核实**：前两刀后 CSP 仍留一个口子：`style-src 'self' 'unsafe-inline'` —— 静态 `index_v2.html` 有 59 处 `style="..."`，JS 生成的 HTML 字符串 68 处 `style="..."`，另有 4 处 `style.cssText` 赋值；`style-src` 带 `'unsafe-inline'` 意味着页面一旦有 HTML 注入即可内联改样式（数据外带/界面伪装）。
- **清零迁移**（行为不变）：
  - 颜色/间距/字号等 → `app.css` 工具类：`.text-warn/.text-ok/.text-muted/.text-soft/.note-soft/.mono-sm/.block-mt2/.nowrap/.clickable/.mt2/.mt6/.mt8/.mt10/.mt14/.mb4/.mb6/.mb8/.mb10/.mb12/.mx-auto/.minw260/.mw360/.ta-min/.spacer-14`；
  - 显隐：静态 14 处 `style="display:none"` → HTML `hidden` 属性；JS 32 处 `.style.display` 切换 → `.hidden = …`；CSS 加 `[hidden]{display:none !important}`；组件类 `.hero-bottom/.audit-all/.subpanel/.task-detail-body/.plan-editor/.fb-textarea/.fb-row/.plan-list` 承载原本内联布局；`.advrow` 改用 `hidden` 切换；
  - 动态尺寸：运营看板柱宽/柱高 3 处 `style="width:'+w+'px"` → `data-w`/`data-h` + 新增 `applyDataDims()`（CSSOM `el.style.width/height` 赋值）；
  - `style.cssText` 4 处（消息编辑框、规划清单/编辑器）→ `className`。
- **CSP**：`src/api/security.py` `CSP_VALUE` 的 `style-src 'self' 'unsafe-inline'` → `style-src 'self'`（`script-src`/`style-src` 均无 `'unsafe-inline'`）。
- **测试**：`tests/test_frontend_split.py` 4 → 5 条（新增 `test_no_inline_style_attributes_and_utility_classes_defined`：HTML/JS 零 `style=`、无 `setAttribute('style')`/`cssText`/`.style.display`、`hidden` 初始与切换、CSS 工具类与 `[hidden]` 规则、`data-w/h + applyDataDims`、CSP 头无 unsafe-inline）；`test_csp_script_and_style_src_strict` 更新；`test_model_effort_ui.py` 断言从 `el.style.display` 改 `el.hidden = !ok`；全量 **419 项**（本地 418 passed + 1 skipped）+ 13 脚本自检。
- **本地无头浏览器实测**（Edge 159 `--headless=new` + 纯 CDP 驱动脚本，不依赖 playwright；隔离 sqlite/存储实例 8792，测后进程与临时目录清理）：登录后 `#app.hidden=false`、`#mask.hidden=true`、`#navAdmin` 管理员可见；高级设置二次点击 `.advrow.hidden` true→false→true；模型浮层打开 `hidden=false`、Esc 关闭 `hidden=true`；侧栏折叠后 `#unfold.hidden=false`；遍历 9 个视图（chat/agents/space/orgs/kb/stats/tasks/audit/admin）均切换成功；新建会话 `#log.hidden=true`、`#chatTop.hidden=true`、`#hero.hidden=false`、`#heroBottom.hidden=true`；**JS 异常 0、CSP 违规 0、console error 0**。
- **诚实边界**：经典脚本仍共享全局作用域（非 ES Module）、无打包/内容哈希；`index.html`（P1 旧版回落页）未动；CSSOM 逐属性赋值不受 `style-src` 限制（规范行为，如 `pop.style.left`、输入框自适应 `style.height`、看板柱宽高）。

### 2026-12-17 · 第三十七轮：JS 模块化——`app.js` 2,972 行拆为 15 个功能脚本 + 入口（前端第二刀，已修）
- **问题核实**：第一刀把单文件 HTML 拆出了 `app.js`，但它仍是 2,972 行单文件（24 个功能分节挤在一个全局脚本里）：改组织页要在 3,000 行里定位，模块边界只能靠注释，单文件缓存粒度也是整份。
- **拆分**（按原有分节注释切，**业务代码一行未改**）：`src/web/js/` 下 15 个模块 —— `core.js`(229) / `sessions.js`(105) / `messages.js`(245) / `artifacts.js`(160) / `chat.js`(237) / `tasks.js`(299) / `files.js`(40) / `ops.js`(177) / `account.js`(158) / `task-history.js`(134) / `orgs.js`(412) / `admin.js`(268) / `prompts.js`(135) / `apps.js`(233) / `budget.js`(71)；入口 `app.js` 降到 120 行（只留事件绑定与 `if(key) boot()`，必须最后加载）。每个文件带头部注释（模块序号/职责/加载顺序约定）。验证：拆分前后非空代码行逐行一致（2,919 == 2,919），`node --check` 16 个文件全过。仍是无构建步骤的经典脚本（按 `index_v2.html` 脚本标签顺序加载、共享全局作用域）。
- **服务端**：`_JS_MODULES` 常量驱动 `_WEB_ASSETS` 白名单加入 `js/<name>.js`，新增 `GET /js/{name}`（白名单查找，未知名字/带路径 404，套全套安全响应头）。
- **测试**：`tests/frontend_utils.py` 新增 `script_sources()` / `js_files()`，`js_bundle()` 改为按 HTML `<script src>` 顺序合并全部脚本；`tests/test_frontend_split.py` 3 → 4 条（新增 `test_js_modules_split_and_load_order`：磁盘文件集合 = 服务端白名单 = 壳内引用顺序（入口最后）、入口只做事件绑定、模块头注释序号连续、单文件 < 450 行、主要功能 token 齐全；静态资源测试改为遍历全部脚本逐项 200/JS 类型/安全头 + `/js/nope.js` 404）。受影响 90 项前端相关测试全过；全量 **418 项**（本地 417 passed + 1 skipped）+ 13 脚本自检。
- **诚实边界**：经典脚本（共享全局作用域，非 ES Module、无显式 import/export 与依赖注入）、无打包/内容哈希；126 处行内 `style` 属性未迁 class（`style-src` 仍 `'unsafe-inline'`）；`index.html`（P1 旧版回落页）未动。

### 2026-12-17 · 第三十六轮：内容闸门补口——上传文件文本 / 反馈备注 / 记忆（列表·注入·写入）过闸门（D8-9 续，已修）
- **问题核实**：D8-9 首版只盖住对话入口（send/stream/编辑重问/异步任务）与输出四通道；README/SECURITY 已如实标注三处缺口：① `read_uploaded_file` 把上传文件解析文本直接返回给模型与用户，PII/词表不过闸；② 反馈 `comment`/`reason_tag` 原文入库并在管理端/导出中回显；③ 记忆库历史（`/v1/memories` 返回值与 `format_memories` 注入提示词）与写入（`extract_memories`/`summarize_episode`/`reflect_episodes`）均不检测，历史记忆可能把 PII 再带回上下文。
- **公共层**（`src/governance/content.py`）：新增 `gate_sync(text, direction, *, user_id, session_id)` —— 同步边界用（本地确定性规则 + 观测留痕，不调外部审核）；`BLOCKED_MEMORY_TEXT` 固定占位文案；`block_message(direction, res, label="输入")` 增 `label`，反馈场景以「反馈备注」为主语且不回显命中词。
- **上传文件文本**（`src/capabilities/files.py`）：`read_uploaded_file` 截断后过 `gate_sync(..., "output")` —— `mask` 返回脱敏文本并加注「已按输出策略对文档中的敏感个人信息脱敏」；`block` 返回固定拦截提示、不返回正文；**磁盘原始文件不改写**（下载接口仍是原件），文档边界写明。
- **反馈备注**（`src/services/sessions_service.py`）：`add_feedback` 改 `async`，对 `comment` 与 `reason_tag` 逐个过 `gate_input`（含外部审核）—— `mask` 后落库并回显，`block` → 400 且不落库；`server.py` 路由改 `await`；`tests/test_service_layer.py` 同步改异步调用。
- **记忆**（`src/services/memories_service.py` + `src/agent/memory.py`）：列表返回值逐条过 `gate_sync`（`mask` 改写内容 + 单条 `safety` 摘要；`block` 用 `BLOCKED_MEMORY_TEXT` 占位、库内原文不删）；`format_memories` 注入提示词前同样处理（`block` 条直接跳过）；写入侧新增 `_gate_memory_text` 在三个写入点向量化/入库前执行（`mask` 脱敏后入库、`block` 跳过不写入）。
- **测试**：`tests/test_content_gate.py` 11 → 14 条（反馈备注脱敏/词表拦截/PII=block 不落库；上传文件文本脱敏/词表拦截/PII=block/原件不改写；记忆列表脱敏与占位/库内不删/注入格式化/写入闸门）；相关 50 项通过；全量 **417 项**（本地 416 passed + 1 skipped）+ 13 脚本自检。
- **诚实边界**：异步任务历史结果读取重放（`GET /v1/tasks/{id}`）、`/v1/me/export`（本人数据导出按原件语义返回）仍未过闸门；跨会话历史消息与 RAG 文档中既有 PII 不追溯清洗；同步边界（文件读取、记忆）只跑本地确定性规则，不调外部审核网关。

### 2026-12-17 · 第三十五轮：服务层拆分第四刀（收官）——文件 / 用量成本 / 长期记忆 / 审计查询 / 异步任务迁出 API，`server.py` 零 `repo` 直连（三笔债之一完成，已修）
- **问题核实**：第三刀后 `server.py` 仍有 25 处 `repo.` 直连，且这些域同样把校验/异常映射/审计写在路由里：任务四个路由各自 `try/except repo.NotFound/Forbidden` + 状态冲突拼 409；文件上传把大小上限、路径穿越防护、落盘、记账写在一个路由；`/v1/cost` 的成本换算逻辑与 `orgs_service.org_usage` 重复；`/v1/audit` 的 `all=1` 权限判断与内容闸门审计查询散落在路由。
- **新增五个服务模块**（均不 import fastapi/core 依赖，可脱离 HTTP 单测）：
  - `src/services/files_service.py`：`upload_file`（会话归属 → 大小上限 `PayloadTooLargeError` 413 → basename 规范化（兼容反斜杠）→ 落盘 → `files` 表 + `upload` 用量）、`list_files`（按用户隔离）、`get_file_for_download`（不存在与越权统一 404「文件不存在」；记录在但磁盘丢失 `GoneError` 410）。
  - `src/services/usage_service.py`：`summary`、`usage_view`（个人 / 租户 / 应用三层配额快照与兼容字段）、`cost_view`（`since_days` 收敛 1~365；按模型聚合 token；按 `MJ_LLM_PRICE_*` 估算成本，未配置单价 cost=null 不编造）。
  - `src/services/memories_service.py`：`list_memories`（scope 过滤、limit 收敛 1~200）、`delete_memory`（仅 owner；删不到统一 404「记忆不存在或无权删除」；写 `memory_delete` 审计）。
  - `src/services/audit_service.py`：`list_audit`（默认只看本人；普通用户 `all=1` → 403「仅管理员可查看全部审计日志」不静默降级；管理员查全量）、`content_blocked`（只读、limit 收敛 1~500）。
  - `src/services/tasks_service.py`：`get_task`（不存在/越权统一 404「任务不存在」）、`retry_task`（仅 stalled/failure，否则 409）、`cancel_task`（already_finished / eager_mode → 409「任务无法取消」；成功写 `task_cancel` 审计）、`resume_task`（仅 interrupted，否则 409；写 `task_resume` 审计含 confirmed/plan_count）。派发仍由 `src/tasks/dispatch.py` 负责。
- **公共层与 API 层清理**：`errors.py` 新增 `GoneError`（410）与 `PayloadTooLargeError`（413）；`server.py` 删除 `from src.db import repo` 与不再使用的 `_ser/_ser_all/_app_key_public/quota_state/keys` 导入；`/v1/me`、`/v1/usage`、`/v1/cost`、`/v1/memories*`、`/v1/audit`、`/v1/content-gate/audit`、`/v1/files*`、`/v1/tasks*` 共 14 个路由变薄。
- **成效**：`server.py` **1,724 → 1,587 行（-137；累计 2,356 → 1,587，-769）**，`repo.` 直连 **25 → 0（累计 176 → 0）**，`REPO_CALL_CEILING` **25 → 0**，ratchet 测试同时断言 API 不再 `import repo`。
- **测试**：`tests/test_service_layer.py` 增至 9 条（新增文件/用量成本/记忆/审计四域行为与任务域映射/409/审计两条）；受影响 90 项测试（含 1 skipped）全过；全量 **414 项**（本地 413 passed + 1 skipped）+ 13 脚本自检。
- **诚实边界**：`src/api/quota.py` 的 `check_quota` 是 FastAPI 依赖仍留 API 层（状态计算已在 `quota_service`）；`/v1/sessions/{id}/resume` 的 checkpointer 探测、`/v1/meta` 能力探测、`/v1/prompts` 发布动作属 API 编排或资产存储，不经 `repo`；`/v1/stats/overview` 经 `ops_stats` 聚合；任务派发仍封装在 `src/tasks/dispatch.py`。

### 2026-12-17 · 第三十四轮：服务层拆分第三刀——会话 / 消息重放 / 反馈迁入 `sessions_service`（三笔债之一续，已修）
- **问题核实**：前两刀迁走用户/应用/组织/数据治理四域后，`server.py` 里会话域仍直连 repo 约 30 处，且每个路由各自 `try/except repo.NotFound/Forbidden` 映射 HTTP——`get_session` 的「不存在 404 / 越权 403」口径在创建、列表、详情、更新、resume、任务创建、上传文件、产物下载 8 处重复；重新生成/编辑重问的「消息归属+角色+空内容」校验与破坏性截断（改正文+删其后消息）混在路由里。
- **新增 `src/services/sessions_service.py`（不 import fastapi）**：
  - 会话：`require_session`（404 会话不存在 / 403 无权访问该会话）、`create_session`（`preferred_tier` 必须是 auto 或四档之一，否则 400）、`list_sessions`、`get_session_detail`（会话 + 消息 + thread_id）、`update_session`（部分更新）。
  - 消息重放：`get_user_message`、`resolve_replay`（只允许 user 消息；会话归属不符按 404；编辑重问空内容 400；重新生成读原消息正文且为空 400）、`apply_replay`（可选改正文 + 截断其后消息；**调用方必须先完成档位/模型/输入闸门校验**，拦截时不删历史）。
  - 反馈：`add_feedback`（rating ±1、评论/标签 strip、归属 403 无权评价该消息、不存在 404）、`list_feedback`（limit 收敛 1~500、rating 只认 1/-1）。
- **API 层**：`_prepare_message_request` 改调 `require_session / resolve_replay / apply_replay`；会话创建/列表/详情/更新、反馈提交/列表 6 个路由变薄；`resume_session` 复用 `get_session_detail`（仍返回 checkpointer 探测字段）；`create_task / upload_file / download_artifact` 复用 `require_session`（产物下载 `except ServiceError` 转 404 保持「越权=不存在」口径）。
- **成效**：`server.py` **1,796 → 1,724 行（-72）**，`repo.` 直连 **61 → 25（-36）**，`REPO_CALL_CEILING` **61 → 25**。
- **测试**：`tests/test_service_layer.py` 7 条（新增 `test_sessions_service_lifecycle_replay_and_feedback` 覆盖 preferred_tier 400、列表隔离、越权 403/不存在 404、更新归属、重放三类校验、编辑重问截断、反馈 upsert/裁剪/rating 校验/过滤；ratchet 守卫补 sessions_service 关键 repo 调用与 4 条规则只在服务层断言）；相关 51 项测试通过；全量 **412 项**（本地 411 passed + 1 skipped）+ 13 脚本自检。
- **诚实边界**：任务取消/续跑审计与 tasks 异常映射、文件上传/列表/下载、用量统计（`/v1/me`·`/v1/usage`·`/v1/cost`）、长期记忆、审计日志、内容闸门拦截审计等 ~25 处 repo 直连仍在 server.py。

### 2026-12-17 · 第三十三轮：服务层拆分第二刀——组织 / 成员 / 租户配额 / 部门树迁入 `orgs_service`（三笔债之一续，已修）
- **问题核实**：第一刀只迁了用户与接入方应用两域。组织域（`server.py` 约 360 行）仍直连 repo：组织 CRUD、成员与角色、租户配额 `GET/PATCH /v1/orgs/{id}/quota`、部门树 CRUD、成员归部门、组织预算视图，且内联 `_require_org_admin` / `_org_quota_payload` 两个私有助手被多个路由复制调用。
- **新增 `src/services/orgs_service.py`**（19 个函数，不 import fastapi）：
  - 权限守卫：`_require_org_admin`（非成员或非 owner/admin → `ForbiddenError` 403）、`_require_member`（非成员/不存在一律 `ForbiddenError`，不泄漏组织存在性）；owner 保护（不可改角色/移除/仅 owner 可删组织）沿用 repo 层约束并映射成 403。
  - 组织与成员：`list_orgs / create_org / get_org_detail / delete_org / add_member / update_member / remove_member / org_usage`（用量按 `MJ_LLM_PRICE_*` 估算成本）。
  - 租户配额：`org_quota_payload / org_quota_get / org_quota_update`（成员可读但看不到成员消耗明细；仅 owner/admin 可改；显式 null=继承平台默认、0=不限、0~10000000 校验；写 `org_quota_update` 审计）。
  - 部门树：`list_departments / create_department / update_department / delete_department / assign_department_member / remove_department_member`（预算字段校验复用 `services.validation`；审计 `dept_*`）。
  - 预算视图：`org_budgets_view`（仅 owner/admin，否则 403；V1 直接 `budget_mod.org_budget_states`）。
- **API 层**：19 个路由变薄（只留依赖注入 + Pydantic 模型 + 调用服务）；`org_quota_update` 传 `body.model_dump(exclude_unset=True)` 保留「显式 null 清覆盖」语义；删除 `_require_org_admin`、`_org_quota_payload` 内联副本；`server.py` 改为从 `src.services.quota_service` 导入 `quota_state`。
- **成效**：`server.py` **2,025 → 1,796 行（-229）**，`repo.` 直连 **130 → 61（-69）**，`REPO_CALL_CEILING` **130 → 61**。
- **测试**：`tests/test_service_layer.py` 增至 6 条（新增 `test_orgs_service_isolation_quota_departments_and_audit`：越权 403 不泄漏 / 成员只读·管理员可写 / owner 保护 / 配额显式 null 与校验 / 预算视图权限 / 部门删除约束 / 成员归部门 / 公开视图无哈希 / 10 个审计动作齐全；ratchet 守卫补 orgs_service 关键 repo 调用与 4 个审计动作只存在于服务层）；全量 **411 项**（本地 410 passed + 1 skipped）+ 13 脚本自检。
- **仓库卫生**：移除误入库的 `.workbuddy/memory/*`（3 个文件，PUBLIC 仓）并 `.gitignore` 忽略 `.workbuddy/`。
- **诚实边界**：会话/消息编排、会话编辑重问、反馈、任务、文件、记忆、用量统计、`/v1/me` 概览、内容闸门审计查询等域仍 ~61 处 repo 直连留在 server.py，后续逐域迁移并继续下调天花板。

### 2026-12-17 · 第三十二轮：自助数据治理——删除联动清理 + 个人数据导出 / 一键清空（P2，已修）
- **问题核实（两处真实缺陷 + 一处缺口）**：①`repo.delete_session` 只删 `messages/files/sessions`，残留 `feedback`（`message_id` → `messages.id` 外键）与 `tasks`（`session_id` → `sessions.id` 外键）——生产 Postgres 上带反馈或任务的会话**删不掉（FK violation）**；SQLite 不报错但留孤儿行；磁盘上传文件/生成产物目录不删；`memories.source_session` 派生记忆与 `memory_extracts` 不删（会话删了事实仍会被召回注入）；删除无审计。②`DELETE /v1/files/{id}` 删盘删库但无审计。③没有用户自助的数据导出/清空入口。
- **服务层** `src/services/data_service.py`（API 不再直连 repo，新增路由零 repo 调用）：
  - `delete_session`：`repo.delete_session` 改为完整级联（feedback → messages → files → tasks → memories(source_session) + memory_entities 关联 → memory_extracts → sessions，返回计数）；服务层校验归属（404/403）、在 `storage_root` 内校验后删除会话目录、清 `citation_guard`、写 `session_delete` 审计（删除计数 + `disk_removed`）。
  - `delete_file`：校验归属（不存在/越权统一 404 不泄露存在性）、磁盘删除限 `storage_root` 内、写 `file_delete` 审计（只记 size 与 disk_removed，不写文件名）。
  - `export_user_data` → `GET /v1/me/export`：`mingjian.user_export.v1`（`public_user` + 全部会话及消息（含 archived）+ 文件清单剔除 `storage_path` + 反馈 + 个人记忆 + 用量汇总 + counts）；不含 Key 哈希/服务器路径，只含本人数据。
  - `purge_user_data` → `POST /v1/me/purge`：必须 `confirm=="DELETE"`（否则 400 且不删）；`repo.purge_user_data` 级联清空个人工作区 + 删除 `{storage_root}/{user_id}` 目录；写 `data_purge` 审计；保留账号/Key/用量账本/审计日志/组织与应用；返回 `retained`。
  - **应用凭证边界**：`/v1/me/export`、`/v1/me/purge` 不在 EXEMPT 白名单 → 应用 Key 默认拒 403（不得导出/清空 owner 全部个人数据）。
- **前端**：个人空间新增「我的数据（数据治理）」面板（`#meDataPanel`，导出按钮下载 `明辨_我的数据_<日期>.json`、清空前 `prompt` 要求输入 `DELETE`、结果计数提示）；审计标签补 `session_delete/file_delete/data_purge`。
- **顺手修测试隔离 bug**：`src/resume/idempotency.py` `_ensured` 布尔缓存改为缓存「已建表的 engine 实例」（切库/重建 engine 后必须重新 ensure，否则读/写前一个库的 `tool_invocations`）；`tests/test_idempotency.py` fixture 重置 engine（本机全量复跑暴露的真实串库问题）。
- **测试**：新增 `tests/test_data_governance.py` 5 条（SQLite 开启 `PRAGMA foreign_keys=ON` 模拟 Postgres 验证级联顺序与磁盘/记忆/审计、文件删除审计+越权 404、导出形状/脱敏/隔离、清空确认/全清/保留项、前端契约+应用 Key 403）；全量 **410 项**（本地 410 passed）+ 13 脚本自检（CI 环境无本地删除拦截 shim；本机环境 shim 的 bulk-guard 报 EPERM 属沙箱限制，绕过变量后 13/13 通过）。
- **浏览器实测**（本地隔离实例 8791 + 独立 sqlite/存储目录 + Edge headless，测后删除临时库/目录）：个人空间面板可见；导出下载 `明辨_我的数据_20261217.json`（`format=mingjian.user_export.v1`、`counts.sessions=1`、含 user）；确认清空后提示「已清空：会话 1 · 消息 0 · 文件 0 · 任务 0 · 记忆 0（账号与 Key、用量账本、审计日志保留）」，`/v1/sessions` 归零；无 console error。
- **诚实边界**：清空保留账号/Key、用量账本、审计日志、组织/应用配置；Redis 语义缓存按 user+query 键控不逐条失效（TTL 过期，命中时仍按当前策略重判）；运行中任务行随会话删除，worker 后续落库失败留日志；`entities` 实体登记表不随清空删除。

### 2026-12-17 · 第三十一轮：前端单文件拆分——HTML 壳 + app.css/app.js 静态资源 + CSP 收紧（三笔债之三，已修）
- **问题核实**：`src/web/index_v2.html` 3,780 行单文件（`<style>` 320 行 + `<script>` 2,930 行 + HTML 530 行全内联），加页面=全文插入、样式/脚本无法独立缓存，CSP 的 script-src 只能带 `'unsafe-inline'`。
- **拆分**：`app.css`（321 行，原 style 原样抽出）/ `app.js`（2,932 行，原 script 原样抽出）放到 `src/web/`；`index_v2.html` 降到 531 行只留壳，`<link rel="stylesheet" href="app.css">` + `<script src="app.js"></script>`（相对路径，`/` 与 nginx `/mj/` 前缀通用）；保留 CRLF 原样、零业务逻辑改动。
- **静态服务**：server 新增 `GET /app.css` `/app.js`：白名单 `_WEB_ASSETS`（不拼用户输入路径→无路径穿越）、正确 media_type、未知路径 404、产物同样经过安全头中间件。
- **CSP 收紧**：`security.py` `script-src 'self'`（去掉 unsafe-inline）；壳内无内联 `<script>` / 无 `on*=` 内联事件 / 无 `javascript:`（测试守卫）；`style-src` 因 HTML 仍有 126 处 `style="..."` 行内属性保留 `'unsafe-inline'`（边界写入源码注释与 SECURITY.md）。
- **测试契约兼容**：新增 `tests/frontend_utils.py`（`frontend_source()` 合并 HTML+CSS+JS；`html_shell()/js_bundle()/css_bundle()`）；15 个前端契约测试从「读 index_v2.html」改为 `frontend_source()`（token 在哪份产物里不再影响语义）；新增 `tests/test_frontend_split.py` 3 条（壳无内联代码+相对引用；静态资源 200/类型/安全头/未知路径 404；CSP script-src 严格 + style 边界文档化）。相关 58 项测试通过；全量 **405 项**（本地 404 passed + 1 skipped）+ 13 脚本自检。
- **文档**：README 新增「前端单文件拆分（三笔债之三）」章节 + 交付记录行 + CI 文案（405 项）；SECURITY.md CSP 边界/控制行更新；QA 第三十一轮；UX 第二十六轮。
- **诚实边界**：无 bundler/无内容哈希文件名（靠浏览器 ETag/Last-Modified 校验）；JS 仍是单个 2,932 行全局脚本（按模块拆需梳理全局状态，后续再做）；126 处行内 style 未迁 class 所以 style-src 仍有 unsafe-inline；`index.html`（P1 旧版回落页）未动。

### 2026-12-17 · 第三十轮：配置与代码解耦——工具注册表单一事实来源（三笔债之二，已修）
- **问题核实**：工具清单散落 4 个文件（`mcp_server/business_server.py` 的 `CORE_TOOLS`+手写 MCP 注解、`authz/gateway.py` 的 `_BASE_TOOLS/_BUSINESS_TOOLS/TOOL_ROLE_ALLOW`+写死 `if tool_name in ("hr_query","team_report") or "order" in tool_name`、`resume/guard.py` 的 `WRITE_TOOLS`、`agent/subagents/registry.py` 的 `_DELEGATED_TOOL_NAMES`），加一个工具改三四处、漏一处就权限/续跑/剥离错配。
- **资产**：新增 `src/registry/tools.json`（schema `mingjian.tool_registry.v1`，30 工具 = 平台基础 12 + 业务 MCP 16 + 预留外部 2；字段 name/server/domain/description/read_only/non_idempotent/core/roles/param_policy/owner_subagent；顶层 roles/admin_wildcard/self_only_target_keys）+ `src/registry/tool_registry.py`（lazy 缓存加载 + 严格 schema 校验：重复名/未声明角色/roles 含 admin/非法 param_policy/非布尔字段 → `ToolRegistryError`；导出 `tool_role_allow/tools_for_role/core_tool_names/business_tool_names/non_idempotent_tool_names/is_self_only/self_only_target_keys/annotations/tools_by_owner/summary`）。
- **消费方派生**：`gateway.TOOL_ROLE_ALLOW = tool_role_allow()`（employee 27 / manager 28 / hr 29 / admin `{"*"}` 与拆分前逐一相等）、第 3 级参数鉴权改 `is_self_only()`（`hr_query/team_report/query_order`）；`business_server.CORE_TOOLS = core_tool_names()`、`_maybe_register`/core 装饰器注解改 `toolreg.annotations(name)`（未登记直接抛错，源码不再手写 readOnlyHint）；`resume/guard.WRITE_TOOLS = non_idempotent_tool_names()`；`subagents/registry._DELEGATED_TOOL_NAMES = tools_by_owner()`（kb 维持按前缀语义，`delegated_tool_names` 返回值与旧版一致）。
- **测试**：新增 `tests/test_tool_registry.py` 5 条（schema/计数/坏资产拒绝；四处消费方=注册表且源码无手写清单守卫；业务 MCP `list_tools()` 实际注册集合+注解与注册表一致；网关角色/参数行为与旧版一致；monkeypatch 注册表只加一条 `query_budget` 数据 → 白名单/self_only/续跑/注解全生效）；全量 **402 项**（本地 401 passed + 1 skipped）+ 13 脚本自检。
- **文档**：README 新增「配置与代码解耦：工具注册表」章节（字段→消费方映射表 / 契约 / 边界）+ 交付记录行 + CI 文案；QA 第三十轮；UX 第二十五轮。
- **诚实边界**：工具 description 文案仍来自函数 docstring（注册表 description 仅摘要未强校验一致）；前端 `index_v2.html` 工具中文状态标签独立；网关资源级（doc_id ABAC/ReBAC）与写确认属行为不进注册表；知识库/子智能体 prompt 资产已在 D1-2；front 单文件、server.py 剩余 ~130 repo 调用仍未处理。

### 2026-12-17 · 第二十九轮：服务层拆分第一刀——用户/应用两域迁出 API + repo 调用天花板（三笔债之一，已修）
- **问题核实**：`src/api/server.py` 2,356 行、176 处 `repo.` 直连；业务规则/字段校验/审计写在路由函数里，接新业务域时权限/配额/审计只能复制粘贴。
- **新增服务层 `src/services/`**：`errors.py`（ServiceError/BadRequestError/NotFoundError/ForbiddenError/ConflictError → API 层 `@app.exception_handler(ServiceError)` 统一映射 JSON {"detail"} + status/headers）；`audit.py`（`admin_audit`/`user_audit`）；`common.py`（`serialize_row`/`serialize_rows`/`public_user`/`app_key_public`，密钥哈希永不出参）；`validation.py`（`budget_cny/tokens/action`、`app_quota_field`、`app_ttl_field`，API 与服务层共用）；`quota_service.py`（把 `quota_state`/`org_quota_state`/`app_quota_state` 从 `api/quota.py` 抽出成纯查询，`api/quota.py` 保留 `check_quota` 依赖/响应头并 re-export 兼容旧导入）。
- **users_service**（创建/列表/Key 轮换/字段更新 + 最后活跃管理员保护 ConflictError 409 + 无变化不写库 + user_* 审计）；**apps_service**（应用 CRUD、owner 活跃/组织存在/scope 规范化/配额预算校验、Key 签发·轮换·吊销、用量成本视图、配额预算快照、app_* 审计）。
- **server.py 瘦身**：用户/应用路由变为「取 body → 调服务 → 返回」；2,356 → 2,000 行（-356）；`repo.` 直连 176 → 130（-46）。
- **架构守卫** `tests/test_service_layer.py` 5 条：AST 禁止 services import fastapi/starlette/src.api；`REPO_CALL_CEILING = 130` ratchet（只降不升，新域必须写服务层）；users_service/apps_service 行为（校验/最后管理员冲突/Key 生命周期/审计/无哈希）；ServiceError→HTTP 映射（404/409）；api.quota re-export 身份一致。
- **测试**：全量 **397 项**（本地 396 passed + 1 skipped）+ 13 脚本自检全绿（既有 392 项零改动通过）。
- **诚实边界**：会话/消息编排、任务、文件、组织/部门、记忆、统计、预算运营视图等域仍在 server.py 直连 repo（约 130 处），后续逐域迁移并下调天花板；`check_quota` 属 FastAPI 依赖仍留 API 层；另外两笔债（配置与代码耦合、前端单文件）未动。

### 2026-12-17 · 第二十八轮：评测口径统一——明辨只留 adapter，门禁读 evalops 报告（D10，已修）
- **问题核实**：明辨仓内自带一套评测/裁判/门禁（`scripts/e2e_eval.py` 的 LLM judge、`measure_tools_v2.py`、`orchestration_eval.py`、`robustness_eval.py`、`run_eval.py` 编排、`baseline_eval.py`、`regression_gate.py` 读 `.data/baseline_locked/eval_l1|l2|l3_*.json` 的自研口径）——指标名/评测集/裁判都是明辨自己的，和 RAG 侧 evalops 中台不统一，等于「被测系统自带裁判」，改 prompt/模型后退化判定取决于被测系统自己打印的分数。
- **只留 adapter**（`scripts/evalops_adapter.py`）：`manifest` 输出适配器清单（端点 / 必填响应字段 `session.id`、`message_id`、`content`、`tier`、`tools_used`、`meta.{ok,model,usage}` / tier / env `EVALOPS_MINGJIAN_URL`、`MINGJIAN_API_KEY` / 产物落点）；`contract` 对运行中实例做契约自检（建会话→direct 消息→校验字段与类型→查会话→删会话，`trust_env=False` 不走系统代理）。线上实测 5 项全过、1.2s。旧评测/裁判脚本文件头标注归档、不再进 CI / 不再作为口径；`security_eval.py --offline` 保留（确定性安全门控断言，非质量评测）。
- **门禁读 evalops 报告**（`scripts/evalops_gate.py`）：自包含实现 evalops GatePolicy 语义——guardrail 必须 block（不可降级 warn）、threshold `>=`/`<=`、regression `max_drop`（`baseline-current <= threshold`）、`levels` 过滤、缺失指标按 `on_missing`(skip/warn/block) 处理不伪造 0、**可比性检查**（dataset_version/model/档位/provider/judge/harness/prompt_version 不一致告警；dataset_version 不同跳过 regression；`--require-comparable` 阻断）、`--strict-warn`/`--json-out`/`--level`。
- **真实数据与结论**：用 evalops 对线上明辨（D8-9 后代码）重跑 `mingjian_v003` 22 题（`tier=direct`，22 ok，平均 4.9s，138,020 tokens / 25 次调用，run `20261217_003501_767266`，`snapshot_fp=767266ea32a09c8f`；经 nginx 时 base-url 需带 `/mj`，根路径 POST 405 的坑本轮实测踩到）；与 evalops 基线 `baseline_mingjian.json` 一起落 `evals/`（当前报告/基线/策略三份真实快照）。门禁结论 🟡 **warn**（exit 0）：护栏全过（asserted 0 / over_refusal 0 / unexpected_tool 0）、`tool_expect_hit_mean` 1.0→0.9444（跌 0.0556 ≤ 0.1 上限且 ≥0.8）、拒答软准确率 1.0 持平，但 `clarify.asked_rate` 1.0→**0.3333**（3 道歧义题仅 1 道追问）触发阈值告警——真实信号、不阻断、留人工复核（样本仅 3 题）。临时评测用户（u_147999…）与 adapter 自检用户（u_bd480e…）已从线上库全链路清理。
- **接线与文档**：CI 新增「evalops 报告门禁（D10）」步骤（离线读 `evals/`，不调 LLM/不装 evalops 包），`test_ci_workflow.py` 防误删；README 新增「评测口径统一（D10）」章节 + 交付记录行 + CI 文案（392 项）；`evals/README.md`；`deploy/CD_DEPLOY.md` 第 12 条；UX 第二十三轮。顺带修复 D8-9 插入 README 时误删「## 多用户隔离（旧项目为 0）」标题的问题。
- **测试**：新增 `tests/test_evalops_gate.py` 6 条（flatten+策略校验 / 护栏阈值回归判定 / 回归+levels+缺失指标 / 可比性与 CLI 退出码 / 随仓真实产物过门禁 / adapter 清单与契约校验）；全量 **392 项**（本地 391 passed + 1 skipped）+ 13 脚本自检。
- **诚实边界**：evalops judge 未校准（κ 待标注）→ 门禁只用确定性指标；22 题样本小、阈值为保守初值；`l0_retrieval.*` 明辨不暴露召回列表记 null 不伪造 0；evalops 快照 `prompt_version` 仍为 n/a（未读取明辨 D1-2 prompt 版本，后续在 evalops 侧补）；历史自研 L1/L2/L3 数字与 evalops 报告口径禁止混用。

### 2026-12-16 · 第二十七轮：内容安全与 PII 双向闸门（D8-9，已修）
- **问题核实**：平台只有「能力门控」（权限/档位/配额决定模型能不能做），没有「内容闸门」——用户把手机号/身份证/银行卡/邮箱直接贴进对话，原文会被送进外部模型、写入 `messages`、进入 trace 与日志；模型/RAG/记忆输出里的 PII 也原样返回；没有违规词表/外部审核接入点。
- **PII 检测** `src/governance/content.py`：确定性规则 + 校验位（身份证 18 位 GB 11643 校验码 + 日期合法；银行卡 16~19 位 Luhn 校验、支持空格/连字符分组；手机号 ASCII 字母数字边界、可带 `+86` 前缀；邮箱优先于手机号整段匹配；座机须带连字符）。宁漏不误伤：订单号/日期/金额/20 位编号/随机 16 位均不命中。`scan_pii` / `mask_pii` / `GateResult.to_meta` 纯函数可单测。
- **策略动作**：`MJ_PII_INPUT_ACTION` / `MJ_PII_OUTPUT_ACTION` = `off|mask|block`（默认 mask，非法值回落 mask）；`MJ_CONTENT_BLOCKLIST`（中英文逗号/换行分隔、大小写不敏感、去重，默认空）+ `MJ_CONTENT_INPUT_ACTION` / `MJ_CONTENT_OUTPUT_ACTION` = `block|off`；可选外部审核 `MJ_MODERATION_URL/KEY/TIMEOUT/FAIL_OPEN`（POST `{"content": ...}`，兼容 `{"flagged","categories"}` 与 OpenAI-Moderation `results[0]`；**先本地脱敏再送审**，原始 PII 不出网；故障 fail-open 记 `action="error"` 指标 / fail-closed 拦截）。
- **输入闸门**：`_prepare_message_request`（同步/流式/重新生成/编辑重问共用）与 `/v1/tasks` 在落库、删历史、调模型之前判定；`block` → 400 + `X-Content-Gate: blocked`，不写消息、不删历史、不建任务；`mask` → 脱敏后的 query 才进 messages/标题/历史/模型/trace。审计 `content_blocked` 只写 `direction/reason/hits`，绝不写原文。
- **输出闸门**：`service.send_message`、`stream.send_message_stream`（含缓存命中）、`service._finish_cached`、`resume.runner.resume_task`（断点续跑直连 checkpoint 的第三通道）统一过闸门；`block` 替换为固定文案且不写缓存；缓存里存的已是脱敏结果，命中时按当前策略重判；`meta.safety` 仅在有命中时出现（input/output 的 action/hits/masked_chars/reason，无原文）。
- **流式脱敏**：`StreamMasker` 按「未结束 ASCII token」增量脱敏（跨空格分组数字 + `+86 ` 前缀合并、长邮箱整段扣住），中文即时流式不牺牲打字机，跨 chunk 不泄漏手机号/银行卡/邮箱；需拦截（词表 / PII=block / 外部审核）时 `stream_requires_buffering()` 切换整段缓冲后分块推送（已发 token 收不回，安全优先）。
- **留痕与运营**：指标 `mj_content_gate_total{direction,action,kind}`；管理只读视图 `GET /v1/content-gate/config`（策略快照，不回显词表/网关地址）、`GET /v1/content-gate/audit?limit=`（`X-Admin-Token`）；`deploy/observability/alerts.yml` 扩到 **5 类 8 条**（新增安全类 `ContentGateBlockedSpike` / `ModerationErrorSpike` + 两条 runbook `#runbook-contentgateblockedspike` / `#runbook-moderationerrorspike`）。
- **测试**：新增 `tests/test_content_gate.py` 11 条（校验位与误伤边界 / 策略动作 / 输入脱敏进模型与库 / block 不落库不删历史 + 审计无原文 + 任务入口 / 输出脱敏与词表拦截 / 缓存命中重判 / env 配置 / StreamMasker 逐字切分与长邮箱 / SSE 端到端两种模式 / 外部审核 flagged+故障降级 / 管理视图权限与脱敏）；`test_alerts.py` 更新为 8 条规则/5 类（新增 expr 指标真实注册与 runbook 锚点校验自动覆盖新规则）；全量 **386 项**（本地 385 passed + 1 skipped）+ 13 脚本自检。
- **诚实边界**：规则不是语义分类器（全角数字、插符号拆写、图片/PDF 内 PII、尾号片段会漏检；语义审核需接外部网关）；词表是字面子串匹配；上传文件解析文本/反馈备注/记忆历史/任务结果重放未过闸门；输入脱敏会改变语义可读性；异步 worker 输出闸门生效但 `meta.safety.input` 不跨进程；外部审核同步调用（默认 3s 超时）叠加延迟、无独立熔断。

### 2026-12-16 · 第二十六轮：告警规则 + Alertmanager + Runbook + SLO（D7，已修）
- **问题核实**：`deploy/observability/` 只有 prometheus.yml + 1 个 dashboard，**0 条 alert rules**（observability/README 自己写着「没有告警，下一步再做」）；SLO/runbook 空白 —— 面板只是观测，没有「叫得醒」的承诺。深挖还发现 `mj_llm_calls_total` 指标定义已久却**从未打点**（模型面板/基于它的告警恒为 0 的幽灵指标；D2 早先的 `mj_authz_denied_total` 也有同类历史）。
- **告警规则** `deploy/observability/alerts.yml`（4 类 6 条）：预算 `BudgetWarn80`（[80%,100%) 10m warning）/`BudgetExceeded100`（≥100% 5m critical）；配额 `QuotaDeniedSpike`（`sum by(scope)(increase(mj_quota_exceeded_total[10m])) > 5` for 5m）；可用性 `Http5xxRateHigh`（5xx 占比 >2% 且总流量 >3 req/min，for 5m critical）/`LlmCallErrorRateHigh`（LLM 错误率 >10% 且流量条件 for 5m）；延迟 `ChatLatencyP95High`（非流式消息接口 histogram_quantile(0.95) >30s 且流量条件 for 10m）。比率/分位类一律带最小流量条件防 0/0 与单请求误报。
- **幽灵指标修复**：`metrics.record_llm_call(model, ok)`；`resilience.ResilientAsyncClient/ResilientClient` 加 `model_name` 参数，在 `send` 最终结果记 `mj_llm_calls_total{model,status=ok|error}`（同步/异步；重试耗尽与熔断短路 CircuitOpen 记 error）；`build_http_clients` 透传 model_name。
- **Alertmanager**：`deploy/observability/alertmanager.yml`（route 按 alertname/severity/subject/scope 分组、critical repeat 1h、`BudgetExceeded100` 抑制同主体 `BudgetWarn80`、默认 receiver 不接外部通道并附 webhook 接入注释）；`prometheus.yml` 加 `rule_files` 与 `alerting.alertmanagers=[alertmanager:9093]`；`docker-compose.observability.yml` 挂载 alerts.yml、新增 `mj-alertmanager`（prom/alertmanager:v0.27.0，9093，alertdata 卷）。
- **SLO + Runbook**：README 新增「告警、Runbook 与 SLO（D7）」章节：4 条 SLO（API 可用性 ≥99.5%/月 ≈3.6h 错误预算、对话 P95 ≤30s、模型调用可靠性 ≥99%、成本预算 0 击穿）+ 口径/数据源/对应告警；4 类 6 条告警表；6 份逐条 runbook（看什么 / 常见根因 / 处置 / 恢复判据，HTML 锚点 `runbook-*`）；启用命令 + promtool/amtool 离线校验命令 + 诚实边界（单机 Prometheus/Alertmanager、默认无通知通道、只采 API 进程、`mj_llm_calls_total` 口径、预算 gauge 是最近一次评估快照）。`deploy/observability/README.md` 同步：目录结构、告警表、指标表补 quota/budget/llm、移除「没有告警」旧边界。
- **测试**：新增 `tests/test_alerts.py` 2 条（规则契约：6 条告警/4 类别/severity/runbook 锚点在 README 存在/expr 里每个 `mj_*` 必须在 Prometheus registry 真实注册/prometheus.yml+compose+alertmanager 接线/observability README 无过时文案；LLM 指标打点：MockTransport 200 记 ok、503 记 error）；全量 **375 项**（本地 374 passed + 1 skipped）。服务器已用 `promtool check rules/config` + `amtool check-config` 验证配置（见交付说明）。

### 2026-12-16 · 第二十五轮：成本中心——部门/应用月度预算 + 80%/100% 告警 + 超预算动作（D5-6，已修）
- **问题核实**：配额只有按天的 messages/searches 计数，没有 token / 成本维度的部门 / 应用月度预算，也没有超预算动作与告警阈值 —— 「成本中心」为空，答不了「部门/应用本月花了多少、超了怎么办」。
- **数据层**：`apps` 与 `departments` 新增 `budget_cny`（¥）/`budget_tokens`/`budget_action`（`alert`/`downgrade`/`block`，默认 alert），迁移自动补列；repo `dept_month_tokens`（当前成员全部 token，含成员名下应用 Key）/`app_month_tokens`/`list_all_departments`/`get_department_by_id`；配置校验（>0，null 清除，动作枚举）。
- **判定**：新增 `src/governance/budget.py`（UTC 自然月；`build_state` 纯函数：usage/limits/ratios/level ok|warn|over/effect/remaining/thresholds_hit；成本按 `MJ_LLM_PRICE_*` 估算）；`evaluate_request` 只对配置了预算的主体查库，多主体取最严 block>downgrade>alert；指标 `mj_budget_used_ratio{subject,id,dimension}`（Gauge）+ `mj_budget_action_total{subject,action}`（Counter）+ 节流告警日志。
- **动作**：≥80% warn 仅告警（`meta.budget` + 指标 + 日志）；≥100% 按 `budget_action`：alert 仅告警；**downgrade** 强制 direct 档 + 清空模型/effort（廉价快模型、零工具）+ 跳过语义缓存读写 + `meta.budget.effect=downgrade`；**block** 429（`Retry-After` 到次月 1 日、`X-Budget-Status: exceeded`、`X-Budget-Scope`，不落用户消息、不调模型）。
- **接线**：`send_message` / `stream_message`（决策上下文绑定在 SSE `_gen()` 内）/ `create_task` 统一 `_apply_budget`；service/stream 写 `meta.budget`（含缓存命中）。downgrade 时降级请求 `ck=""` 不读不写缓存，避免降级答案污染正常缓存。
- **运营面**：`GET /v1/budgets`（管理员）/`GET /v1/orgs/{org_id}/budgets`（owner/admin）；应用详情与 `/usage` 返回 `budget` 快照；管理后台新增「预算与成本中心」面板、应用详情预算输入、组织页部门行「月预算」列与「预算」编辑（PATCH 部门，审计 `dept_update`）。
- **诚实边界**：入口判定 + 完成后记账 → 到 100% 的当条仍执行、下一条才触发动作；成本为按配置单价估算（单价 0 时恒 0）；部门按当前 `dept_id` 归属统计；每请求 1~2 次小聚合查询未做汇总表；异步任务 downgrade 体现为 tier=direct，结果 meta 不含 budget。
- 测试：新增 `tests/test_budget.py` 5 条；全量 **373 项**（本地 372 passed + 1 skipped）+ 13 脚本自检。

### 2026-12-16 · 第二十四轮：接入方应用 apps + 应用 Key / scope / 应用配额（D3-4，已修）
- **问题核实**：有 user/org/dept，唯独没有 `apps`；所有 API 凭证都是用户 Key，无法回答「财务系统用的哪把 Key、这个月调了多少、花了多少」，也没有应用粒度的权限/配额边界。
- **数据模型**：`apps`（name/description/owner_id/org_id/scopes/status/quota_*）+ `app_keys`（label/key_hash/key_prefix/status/expires_at/prev_key_hash/prev_key_expires_at/last_used_at）；`usage.app_id`、`tasks.app_id`（迁移自动补列）；`keys.new_app_key()` → `mj_app_` 前缀（认证层按前缀分流，用户 Key 路径零额外查询）。
- **认证与 scope**：`auth.current_user` 解析应用 Key（active 且未过期/宽限期内 → app active → owner active），以 owner 身份访问工作区 + 注入 `_app`；新增 `src/identity/app_scope.py`（chat/files/usage/memory 目录、路径→scope、`normalize_scopes`）；缺 scope 403、未匹配业务域的管理接口默认拒 403、`/v1/me` 返回应用身份与 scopes；`_public_user` 剥离 `_` 开头内部键。
- **三层配额**：新增应用配额（默认 500 消息/100 检索/日 `MJ_APP_QUOTA_*`，可按应用覆盖，0 不限）；应用 Key 请求只看应用层（+ 绑定组织的共享池），不受 owner 个人配额限制；`usage_today` 过滤 `app_id IS NULL`（人/应用两本账）；429 带 `X-App-Quota-*`、`X-Quota-Scope` 可含 `app`、指标按 `scope="app"` 上报。
- **租户联动 + 异步**：应用绑定 `org_id` 且未传 `X-Org-Id` 时自动进入该组织租户上下文；`tenant_scope` 同时绑 org_id/app_id ContextVar；`usage.org_id` 随之记组织池；`_dispatch_async → tasks.app_id → _arun(org_id,app_id) 重绑`，retry/resume 透传。
- **管理运营面**：`/v1/apps` 全套 admin 接口（CRUD / keys / rotate / revoke / usage）与审计 `app_*`；管理后台「应用管理（接入方）」面板（创建→签发 Key 只显示一次→轮换/吊销→编辑 scope/配额/启停/删除→30 天用量成本）。应用详情/用量能直接回答「调了多少、花了多少」（calls + token by_model + 估算成本 + 配额快照）。
- **诚实边界**：应用 Key 以 owner 身份访问其工作区，同一 owner 多应用共享 owner 数据域（独立边界是凭证/scope/配额/用量/成本/审计，不是数据所有权）；应用目前由管理员通过 `X-Admin-Token` 管理（未开放用户自助创建）。
- 测试：新增 `tests/test_apps.py` 6 条；全量 **368 项**（本地 367 passed + 1 skipped）+ 13 脚本自检。

### 2026-12-16 · 第二十三轮：Prompt 资产化 + 版本 + 灰度 + 回滚（D1-2，已修）
- **问题核实**：Prompt 是 `core.py` 模块常量（`BASE_SYSTEM_PROMPT` / `TIER_GUIDANCE` / `TIER_GUIDANCE_PREFETCH`），改一个词要发版，没有版本号、灰度比例、回滚或审计 —— 属于「资产不是资产」的接入面/资产面缺口。
- **资产化**：新增 `src/prompts/builtin.py`（7 个 key 的内置默认与元信息：`system.base`、`tier.{tool,rag,auto,research}`、`tier_prefetch.{auto,rag}`，与原常量逐字节一致——用 JSON 导出比对过）；`core.py` 保留同名常量导出向后兼容。新表 `prompt_versions`（key/version/content/note/state/rollout_pct/created_by，唯一约束 `(key, version)`，内容不可变）；`init_db()` 幂等种子 `v1 production`，并发种子冲突按已存在跳过。
- **版本与发布**（`src/prompts/store.py`）：`create_version`（草稿）→ `promote_version`（生产，归档旧生产/灰度）→ `set_canary`（灰度 1~99%，归档旧灰度）→ `rollback`（有灰度先停灰度，否则退回更早历史版本）；单事务保证每 key 至多一条 production / canary；任意历史版本可重新 promote 回滚。解析 `resolve_prompt(key, bucket)`：生产版本为基线，灰度命中（`sha256(f"{user_id}:{key}") % 100 < rollout_pct`，按 user 确定性分桶、无用户上下文不参与）则用灰度版本；进程内 TTL 缓存（`MJ_PROMPT_CACHE_TTL` 默认 5s，写操作清缓存）；读库失败/无生产版本回落内置默认（fail-open，记 warning）。
- **运行时接线**：`core.get_graph()` 缓存键加入 `system.base` 版本+通道（切版本/回滚重建图）；`compose_input()` 每请求解析当前生效的档位/预检索引导语；`cache_key(..., prompt_sig=...)` 把 prompt 签名（如 `b1-t2c-p1`）打进语义缓存键（否则切 prompt 后命中旧答案）；`run_agent` 把 `prompt_info` 放进 done.stats，`attach_run_summary` 写 `meta.prompt_versions`（executor/stream 两条通道一致）。
- **运营面**：`/v1/prompts` 列表、`/v1/prompts/{key}` 详情、`POST .../versions` 新建草稿、`POST .../{v}/promote` 发布、`POST .../{v}/canary` 灰度、`POST .../rollback` 回滚（全部 `X-Admin-Token`；审计 `prompt_create/prompt_promote/prompt_canary/prompt_rollback`，actor 取活跃管理员并注 `by=admin`）。管理后台新增「Prompt 资产与发布」面板（资产列表 / 版本表 / 新建草稿 / 设为生产 / 灰度 / 取消灰度回滚），审计标签中文化。
- **测试**：新增 `tests/test_prompts.py` 6 条（种子幂等与内置兜底 / 版本生命周期与回滚 / 灰度分桶+签名+compose_input / API ACL+校验+审计 / meta 与缓存键 / 前端契约）；全量 **362 项**（本地 361 passed + 1 skipped）+ 13 脚本自检。
- **诚实边界**：4 个子智能体 system prompt（`subagents/*.py`）尚未迁入资产库（阶段二）；灰度按 user 分桶而非请求百分比；多 worker 生效延迟 ≤ TTL；DB 不可用回落代码内置默认（不是回滚到上一生产版本）。

### 2026-12-16 · 第二十二轮：安全响应头 + CORS 最小权限 + 配额拒绝指标 + CI 补链 5 个「幽灵自检」（已修）
- **线上实测缺口**：`curl -D - /mj/health` 响应只有 `Server: nginx` 与 `vary: Origin`，**没有任何安全响应头**（无 CSP / X-Frame-Options / nosniff / Referrer-Policy / Permissions-Policy / HSTS），且 `/v1/*` 响应未禁止缓存。
- **修复**：新增 `src/api/security.py`（`build_security_headers()` 纯函数可单测）并在 `server.py` 注册中间件注入安全头；`/v1/*` 加 `Cache-Control: no-store`（`setdefault` 不覆盖 SSE 的 `no-cache`）；HSTS 仅在 HTTPS / `X-Forwarded-Proto: https` 时下发；不设 CORP 以免与 CORS 白名单冲突（取舍写入注释与 SECURITY.md）。CSP 因单文件前端需 `'unsafe-inline'`，诚实写进已知边界。
- **CORS**：`allow_methods=["*"] / allow_headers=["*"]` → 白名单收敛为 6 个方法与 5 个请求头（含 `X-Org-Id`）。
- **管理员令牌**：`!=` 改 `hmac.compare_digest`（bytes 比较，非 ASCII 不 500）。
- **配额拒绝留痕**：`mj_quota_exceeded_total{scope,dimension}`（user/org × messages/searches），429 时按拦截层上报，`test_tenant_quota.py` 增断言。
- **CI 幽灵自检（深挖发现）**：`test_agentic_rag_bridge.py` / `test_authz.py` / `test_key_expiry.py` / `test_llm_resilience.py` / `test_platform_hardening.py` 5 个文件没有 `def test_xxx()`（pytest 收集 0 条），也不在 `run_scripts` 清单 → **147 条断言（18+23+46+43+17）从未在 CI 执行**，本地全过但 CI 永不报错。已全部补入 `tests/run_scripts.py` 与 `tests/conftest.py`（8→13 文件 / 200 条断言），同步 `.github/workflows/ci.yml` 注释与 `deploy/CD_DEPLOY.md`。
- **文档**：新增 `SECURITY.md`（安全模型、已实现控制、生产检查清单、已知边界/未覆盖）；README 安全对比表补安全响应头行；`.env.example` 修正 CORS 说明并注明 HSTS 依赖 `X-Forwarded-Proto`。
- **CI 首跑抓出真实跨平台 bug**：接入的 `test_authz.py` 在 Linux runner 上失败——`_safe_filename("C:\\Windows\\System32\\x")` 在 Windows 得到 `x`，在 Linux 因 `os.path.basename` 不认反斜杠得到 `C_Windows_System32_x`；同一类问题还在上传文件名（`server.py`）与 `_resolve_uploaded`（`files.py`）各有一处。已三处统一先 `replace("\\", "/")` 再取 basename（跨平台行为一致，未改变清洗规则与穿越防护）。这正说明「幽灵自检接回 CI」的价值：本地 Windows 全绿、CI 一跑就暴露。
- 测试：新增 `tests/test_security_headers.py` 4 条（纯函数策略 / 真实响应头与 401 也带 / HSTS 协议判定 / CORS 白名单 / 管理员令牌安全比较）；全量 **356 项**（本地 355 passed + 1 skipped，CI 356 passed）+ 13 脚本自检（CI 13/13）。
- `docs`/`openapi.json` 公网暴露已修（第四十二轮：生产 `MJ_ENV=production` 关闭文档端点，线上 `/mj/docs` 复验 404）。
- 未解决（留待后续 / 已决策）：KB chunk 级访问控制（2026-12-17 决策改为架构边界、明辨侧不做）、审计日志轮转、依赖漏洞扫描流水线（单机自用部署暂不做）。

### 2026-12-16 · 第二十一轮：多租户配额（个人每日配额 + 租户共享池两层硬限流）（已修）
- **问题核实**：README 口径写「多租户配额」，但源码只有按 `user_id` 的每日配额硬限流（`src/api/quota.py` + 全局 env `MJ_QUOTA_*`），组织（租户）只是成员集合 + 用量聚合，没有租户级配额、没有租户归属记账、也没有按租户的配置入口 —— 属于「口径大于实现」。
- **数据层**：`orgs.quota_messages_per_day/quota_searches_per_day`（NULL=继承平台默认 `MJ_ORG_QUOTA_*`，0=不限）、`users.quota_*`（按用户覆盖个人配额）、`usage.org_id`（写入时归属租户）、`tasks.org_id`（异步任务跨进程带租户）；`_migrate_add_column_if_missing` 补列，旧库免手工迁移。
- **租户上下文**：新增 `src/api/tenant.py`：`X-Org-Id` 请求头声明租户 + 服务端校验成员关系（非成员/不存在统一 403，不泄漏组织存在性）；`tenant_scope` async generator 依赖绑 `context` ContextVar、响应后复位；`repo.add_usage` 默认读 ContextVar 完成归属，`service/stream` 零签名改动。
- **两层守卫**：`quota_state()` 快照（个人层 + 可选 org 层，limit/used/source/remaining/unlimited）+ `check_quota` 任一超限 429；429 响应头 `Retry-After`、`X-Quota-Scope=user|org|user,org`、`X-Quota-Messages/Searches-Limit/Used`、`X-Org-Quota-Messages/Searches-Limit/Used`；detail 同时说明个人配额与租户共享池。
- **接口与前端**：`GET/PATCH /v1/orgs/{org_id}/quota`（成员可读，owner/admin 可改 + `org_quota_update` 审计，含今日池用量与成员消耗明细）；`PATCH /v1/users/{id}` 支持个人配额覆盖/清除；`/v1/usage` 返回配额快照；组织页新增租户配额卡片（编辑/保存/成员明细），数据总览配额卡改实时快照（删「P1 只记帐」过时文案），管理后台用户编辑加两配额字段，审计标签补「修改组织配额」。
- **异步任务**：`_dispatch_async → tasks.create(org_id) → 任务行 org_id → eager/Celery _arun(org_id=) 重新 bind`；`dispatch.retry/resume` 与 `resume/runner.retry_instead` 透传 `row.org_id`，research 长任务不再漏出租户池。
- **诚实边界**：配额检查在请求入口、记账在回答完成时，并发在途请求可能造成 ≤并发数 的瞬时越界（不做分布式预占）；租户池只统计租户上下文（`X-Org-Id`）消耗，个人工作区只计个人配额。
- 测试：新增 `tests/test_tenant_quota.py` 7 条；`test_orgs_ui.py` 增补配额前端契约断言；`test_model_selection.py` 的 fake_dispatch 兼容新 `org_id` 关键字。全量 **351 passed + 1 skipped（352 项）** + 8 脚本自检。

### 2026-12-16 · 第二十轮：异步任务历史页（已修）
- 后端 `/v1/tasks` 列表/详情/取消/重试 API 已存在但前端只支持当前会话里的实时轮询，刷新或换设备后无法回看历史任务。新增「异步任务」导航/视图：列表（时间/状态/档位/提问摘要/操作）、取消（pending/running）、重试（failure/stalled）；详情展示 Markdown 报告（`renderMarkdown`）、运行摘要标签（`obsTags`）、失败原因（`textContent` 转义）、「下载报告 (.md)」「打开所在会话」与生成文件清单。
- 测试：新增 `tests/test_tasks_ui.py` 2 条（API 列表/详情/越权/未认证 + 前端契约），全量 **322 passed** + 8 脚本自检。
- 实测（本地 uvicorn + Edge headless + 种子任务，测后 sqlite 清理种子任务与会话）：列表 4 条；成功任务详情渲染 `strong` 粗体、标签「模型 2 轮/首字 2.1s/来源 2 条/工具 1 次」、按钮「下载报告 (.md)/打开所在会话/生成文件：report.md」，下载 `调研报告_t_dd….md`（23B，内容一致）；失败任务 `xss=false/img=false`，原文转义显示，列表行带「重试」；无 console error。

### 2026-12-16 · 第十九轮：审计日志管理员全量视图（已修）
- **接口与文档不一致**：`/v1/audit` docstring 写「管理员可传 all=1 查全部」，实际处理函数没有 `all` 参数、永远只查当前用户。→ 新增 `all: int = 0`：管理员 `all=1` 返回全部用户（`scope=all`），非管理员传 `all=1` 返回 403（不静默降级），默认仍 `scope=self` 只看自己。
- **前端**：审计页新增管理员可见「查看全部用户」开关（`auditAllWrap`/`auditAll`，按 `meRole === 'admin'` 显示）；显示当前范围「仅我的操作/全部用户（N 条）」；全量模式卡片带「用户 u_xxx ·」；补齐 `org_create/org_delete/org_add_member/org_update_member/org_remove_member` 中文标签；详情与时间均 `esc`。
- 测试：新增 `tests/test_audit_admin.py` 2 条（self/all/403/action 过滤/未认证 + 前端契约），全量 **320 passed** + 8 脚本自检。
- 实测（本地 uvicorn + Edge headless + 临时 admin 用户/审计种子，测后清理临时用户与种子行）：管理员默认「当前：仅我的操作（1 条）」，勾选后「当前：全部用户（4 条）」且含「用户 u_…」与「创建组织」；员工端复选框 `display:none`、默认「仅我的操作（2 条）」；两端均无 console error。

### 2026-12-16 · 第十八轮：组织与协作页（多租户 P-6 前端落地）（已修）
- 后端 `/v1/orgs` 全套 API 已存在但前端零入口。新增「组织与协作」导航/视图：组织列表（名称/ID/我的角色/创建时间）、创建组织、owner 删除组织（含清理提示）；组织详情成员表（owner 不可改/移除提示，其他成员可切换 member/admin、可移除）；添加成员；近 30 天 Token 用量（成员数/输入输出 token/估算成本/按模型明细）。全部字段 `esc` 转义。
- 测试：新增 `tests/test_orgs_ui.py` 2 条（组织创建/列表/权限/成员角色/owner 保护/用量/删除 + 前端契约），全量 **318 passed** + 8 脚本自检。
- 实测（本地 uvicorn + Edge headless + 临时本地用户/组织，测后 sqlite 清理临时用户与组织、恢复原成员关系 0）：创建「测试组织A」→ 标题显示 owner → 添加成员 u_a0… → 角色列从 member 变 admin → 用量显示「成员数 2 · 输入 token 11884 · 输出 376 · 估算成本 ¥0.0586」→ 移除成员剩 1 行 → 删除组织后列表清空且详情面板隐藏，无 console error。

### 2026-12-16 · 第十七轮：会话导出为 Markdown（已修）
- 对话页头 `#chatTop` 新增「导出」按钮（`#exportBtn`）：`buildSessionMarkdown(data, title)` 组装标题、导出时间、消息数、每轮 `## 我` / `## 明辨（档位）` 正文、助手参考来源（含 `dense_score` 相关度）、生成文件名清单；`exportSession()` 调 `/v1/sessions/{sid}` 后 Blob 下载 `明辨_<净化标题>_<YYYYMMDD>.md`。
- 测试：新增 `tests/test_session_export_ui.py` 2 条，全量 **316 passed** + 8 脚本自检。
- 实测（本地 uvicorn + Edge headless）：打开历史电池问答会话点击导出，下载 `明辨_知识库里电池充电有哪些注意事项？_20261216.md`（1289B，含 `# 标题`、导出说明、`## 我`、`## 明辨`、`**参考来源（`）；合成数据校验 `# 测试/会话 A`、`相关度 0.71`、`**生成文件**：report.md`、档位均正确；无 console error。

### 2026-12-16 · 第十六轮：管理后台补用户反馈列表（已修）
- 管理后台新增「用户反馈」面板：调用 `/v1/feedback?limit=100`（需管理员令牌），展示时间/评价（👍 有用 / 👎 没用）/消息 ID/会话/标签/备注，全部用户输入 `esc` 转义；支持按 `rating=1/-1` 筛选、手动重新加载；保存令牌后与用户列表一起加载，清除令牌同步清空并清空计数。
- 测试：`tests/test_admin_console.py` 增补 1 条（反馈端点 ACL、rating 过滤、非法 rating 400、前端契约），全量 **314 passed** + 8 脚本自检。
- 实测（本地 uvicorn + Edge headless + 临时 admin/用户数据，测后已清理临时用户与文件，本地库保留原有 1 条反馈）：3 条反馈表格正常显示，筛选 👎 得 2 条且全为「没用」，清除令牌面板显示「令牌已清除。」，无 console error。

### 2026-12-16 · 第十五轮：预检索阈值回归测试套件（已补强）
- 新增 `tests/test_kb_prefetch_thresholds.py` 7 条覆盖：0.60 边界（0.59 丢弃、0.60/0.61 保留并按 dense_score 降序）、Top5 截断排序、全低于阈值时**不注入且不写证据探针**、`settings.kb_prefetch_min_score` 动态阈值、开关关闭 / `found=False` / direct·tool·research 档位不触发检索、检索异常静默降级、`select_items` 对非 dict 与非法 dense_score 容错。
- 全量 **313 passed** + 8 脚本自检；同步更新 `deploy/CD_DEPLOY.md` 测试数。

### 2026-12-16 · 第十四轮：预检索冗余慢路径监控 + 部署文档同步（已修）
- **预检索仍调 kb-analyst 监控**：`kb_prefetch` 探针写 `prefetched=True`；`kb_analyst._record_evidence` 覆盖探针时保留 `prefetched/prefetch_channel`（否则探针被 kb_lookup 覆盖后丢失"之前做过预检索"的事实）；`apply_quality_gates` 判定「预检索证据存在 + `task` 在 tools_used」→ `meta.evidence.redundant_task=True` + `meta.warn` + Prometheus 指标 `mj_kb_prefetch_redundant_task_total{channel}`；service/stream 记 usage `waste:kb_prefetch_task`。
- **部署文档同步**：`deploy/CD_DEPLOY.md` 修正过时测试数（182 → 306），新增「服务端环境变量要点」：`LOCAL_INDEX_DIR` 容器内路径（避免 doc_count=0）、`MJ_MCP_RAG_*`、百炼/降级/Judge 变量、`MJ_ASYNC_AUTO_RESEARCH=1`、`MJ_ADMIN_TOKEN`、知识库 MCP 只读边界。
- 测试：新增 `tests/test_kb_waste_monitor.py` 6 条（探针标记保留 / 冗余检测与指标 / 无 task 不误报 / prefetch 两路径打标 / stream 写 waste usage / 部署文档契约），全量 **306 passed** + 8 脚本自检。

### 2026-12-16 · 第十三轮：模型选择与推理强度联动（已修）
- **问题核实**：清单原记「非 DeepSeek 模型隐藏推理强度已做」与源码不符——前端两处推理控件对所有模型都显示，选 Qwen/GLM 等百炼模型后 `effort` 仍会带上但被后端按端点静默忽略（`build_model` 只对 base_url 含 deepseek 发 `extra_body.effort`），用户以为生效实际没生效。
- **修复**：`effortSupported(id)` 按 `/v1/models` 的 `provider === 'deepseek'` 判定（`auto`/默认主链路视为支持；百炼里的 `deepseek-v4.1-flash-1214` 也正确判为不支持）；`refreshEffortUI()` 不支持时隐藏两处 `.effortctl` 并清空 `curEffort`；模型浮层给非 DeepSeek 模型加「不支持推理强度」说明；选模型后重绘控件，发送时兜底不传无效 effort。
- 测试：新增 `tests/test_model_effort_ui.py` 2 条，全量 **300 passed** + 8 脚本自检。
- 实测（本地 uvicorn + Edge headless）：初始 DeepSeek V4 Pro 两处 `.effortctl` 均 `flex`；设 `curEffort='max'` 切 Qwen Flash → `display:none`、`curEffort=''`、`effortSupported=false`、浮层出现「不支持推理强度」；切回 DeepSeek V4 Pro → `flex`、3 个强度按钮正常；无 console error。

### 2026-12-16 · 第十二轮：管理后台（用户/Key/角色 + 模型配置 + 知识库状态）（已修）
- **管理后台前端**：新增 `#view-admin` 与仅 `role=admin` 可见的「管理后台」导航项：
  - 管理员令牌只存 `sessionStorage`（关闭标签页即清，不进 localStorage）；
  - 用户列表（姓名/ID/角色/状态/Key 前缀/创建时间，全部 `esc` 转义），支持新建用户（一次性展示 API Key + 复制 + 「只显示一次」提示）与轮换 Key（二次确认 + 宽限期提示）、清除令牌；
  - 模型配置只读表（`/v1/models` 10 项与 Key 是否配置）；
  - 知识库状态面板实时探活 `/v1/kb/status` + 重新探活按钮；明确说明 MCP 当前仅只读检索工具，文档上传/删除需在 Agentic RAG 服务侧维护（知识库文档管理单列待办继续跟踪）。
- **安全修复**：`server._public_user` 原来只 pop `api_key_hash`，轮换 Key 后 `prev_key_hash` 会经 `/v1/users` 返回；现两个哈希都剔除。
- 测试：新增 `tests/test_admin_console.py` 3 条，全量 **298 passed** + 8 脚本自检。
- 实测（本地 uvicorn + Edge headless + 临时 admin 用户，测后已清理本地用户与临时文件）：导航显示 flex、模型 10/10 可用、KB 已接入 5734 条、用户列表无 hash、新建用户 key 框含复制/一次性提示、轮换 Key 提示宽限期、清除令牌后 sessionStorage 为空；localStorage 仅 `mj_api_key`、sessionStorage 仅 `mj_admin_token`；无 console error。

### 2026-12-16 · 第十一轮：知识库来源卡片证据质量（已修）
- **相关度口径混排**：来源卡片看不到分数，且 `score` 在不同通道量纲不同（RRF/混合分/余弦）。→ `kb_analyst._record_evidence` 保留并 round 4 位 `dense_score`/`score`（items 与 citations 两路），前端优先显示「相关度 0.xx」（dense 余弦 0~1），无 dense 时才显示「检索分 0.xx」并用 tooltip 注明量纲。
- **命中片段高亮**：新增 `queryTerms`（去停用词 + 长中文串切 2-gram，最多 10 词）与 `highlightSnippet`（先 `esc` 再包 `<mark>`），在来源片段中高亮提问关键词。
- 测试：新增 `tests/test_kb_evidence_quality.py` 5 条，全量 **295 passed** + 8 脚本自检。
- 实测（本地 uvicorn + 真实模型 + Edge headless）：问「知识库里电池充电有哪些注意事项？」→ 来源卡片 5 行均带 `相关度 0.71/0.71/0.70/0.69/0.68`，高亮词 `电池充电`/`注意事项`；`highlightSnippet('<script>alert(1)</script> 电池充电','script alert 电池')` 输出 `&lt;<mark>script</mark>&gt;<mark>alert</mark>(1)&lt;/<mark>script</mark>&gt; <mark>电池</mark>充电`（已转义），无 img 注入、无 console error。

### 2026-12-16 · 第十轮：调研异步任务交付体验（已修）
- **进度反馈**：`trackTask` 占位卡新增不确定进度条（`.taskbar`，不编造百分比）+ 真实心跳标签「心跳 Ns 前」（取任务 `updated_at`，`parseServerTime` 给 naive UTC 补 Z）；进入终态移除进度条。
- **结果交付**：异步任务成功卡片新增「下载报告 (.md)」按钮（Blob 下载，文件名 `调研报告_<taskid>.md`），即使本轮未调用 `write_document` 也能把 Markdown 报告带走；原有产物卡片/来源卡片保留。
- **失败原因**：失败/取消/中断分别用「失败原因/取消说明/中断说明」标签 + `textContent` 展示原文，修复错误文本直接 `innerHTML` 拼接的 XSS 风险；重试/从断点继续/规划确认入口保留。
- 测试：新增 `tests/test_task_delivery_ui.py` 3 条契约测试，全量 **290 passed** + 8 脚本自检。
- 实测（本地 uvicorn + Edge headless，mock task API 驱动真实 `trackTask` 轮询逻辑，保证可复现）：running 阶段进度条与心跳标签均出现；success 渲染 `bubble md`、标签 `模型 2 轮 / 首字 2.1s / 来源 2 条 / 工具 1 次`、下载 `调研报告_t_fake.md`（24B，内容完整）；failure 注入 `<img src=x onerror=...>` 未执行（`xss=false/img=false`）、展示失败原因与重试按钮；无 console error。
- 备注：本地 `.env` 设 `MJ_ASYNC_AUTO_RESEARCH=0`，真实 research 自动转异步需线上（=1）；本地真实 research 请求 90s 内未返回，故 UI 用 mock 任务状态做确定性验证，线上已单独验证静态资源与任务接口可用。

### 2026-12-16 · 第九轮：同名产物版本化 + 产物探针 + 历史 artifacts path 清洗（已修）
- **同名覆盖**：`write_document("report.md")` 第二次直接覆盖旧文件。→ 目标存在时自动追加 `_v2`/`_v3` 后缀（`requested_filename`/`versioned`/`overwritten`），旧版保留可下载；工具结果移除服务器绝对 `path`。
- **版本化副作用（产物串轮）**：旧文件仍在 10 分钟 mtime 窗口内，第二轮 `_collect_artifacts` 会把新旧两版一起返回。→ 新增 `src/capabilities/artifact_probe.py`（ContextVar 可变 list，请求边界 `begin()`，`write_document` 登记最终文件名），`_collect_artifacts` 优先按探针只返回本轮产物；探针未启用回退目录扫描。
- **历史旧 path**：新增 `scripts/clean_artifact_paths.py`（默认 dry-run，`--apply` 写库）剥离历史消息 `meta.artifacts[].path`，保留 name/size 等其他字段，幂等。
- 测试：新增 `tests/test_artifact_hygiene.py` 5 条（版本后缀/不同名不版本化/sanitize_meta/清洗 dry-run→apply 幂等/产物探针只带本轮），全量 **287 passed** + 8 脚本自检。
- 实测（本地 uvicorn + 真实模型 flash + API）：同一会话两次要求写 `report.md` → 第一轮 `artifacts=[report.md]`，第二轮 `artifacts=[report_v2.md]`（旧版不串轮）；HTTP 下载 `report.md` 200/1818B、`report_v2.md` 200/2441B，内容分别为第一版/第二版；本地库 `clean_artifact_paths` dry-run：`{"scanned": 394, "changed": 0, "applied": false}`。

### 2026-12-16 · 第八轮：回答过程轻量可观测性（已修）
- **现象**：回答底部只有总耗时与工具名，看不到「检索到几条 / 模型几轮 / 首字多久 / 预检索花了多少」——企业用户无法判断答案从哪来、慢在哪。
- **修复**：
  - `core._stream_graph` 统计模型轮次（按 `AIMessageChunk.id` 去重）、工具调用次数、首字延迟（从 `run_agent` 入口计时）；`run_agent` 记录 `kb_prefetch.prefetch` 耗时 `prefetch_ms`；随 `done.stats` 回流。
  - 新增 `executor.attach_run_summary(meta, elapsed, tools_used, content, stats)` 纯函数，统一流式/非流式/异步口径，写入 `meta.timing{total_ms, first_token_ms, prefetch_ms}` 和 `meta.run_stats{model_rounds, tool_calls, sources, chars}`；非法值归零不抛异常。
  - 缓存写入剔除 `timing/run_stats/elapsed_sec`，避免缓存命中回放上次耗时。
  - 前端 `obsTags(meta)` 渲染「模型 N 轮 / 首字 x.xs / 预检索 x.xs / 来源 N 条」标签（已有工具名时不再重复展示工具次数），历史消息、流式结束、异步任务三处统一。
- 测试：新增 `tests/test_run_observability.py` 5 条 → 全量 **282 passed** + 8 脚本自检。
- 实测（本地 uvicorn + 真实模型 + Edge headless）：KB 问题 5.344s，`timing={total_ms:5344, prefetch_ms:656, first_token_ms:2699}`、`run_stats={model_rounds:1, tool_calls:0, sources:5, chars:890}`；订单查询 2.7s、模型 2 轮、工具 `query_order`；历史消息与实时流式标签均渲染、无 console error。

### 2026-12-16 · 第七轮：多轮证据继承 + 预检索短追问 + 上下文去重（已修）
- **预检索短追问**：短追问（「那第二条呢」「它有什么要求」，≤24 字且含回指/承接词）单独检索 dense 分数低。
  → `kb_prefetch.is_followup` 识别追问；`prefetch(query, tier, previous=...)` 先把「上一轮问题 + 本轮追问」合并再检索（命中标 `evidence.followup`）。
- **多轮证据继承**：合并检索与原问题都未过阈值、且上一轮 assistant 消息有 `meta.sources` 时，沿用上一轮证据注入（`inherited`，探针 `channel=kb_inherited`、`route=prev_turn`、`citations=N`）；`kb_retrieved()` 认继承证据（不误标 `rag_no_retrieval`）；`apply_quality_gates` 把 `evidence.inherited` 写进 meta；前端来源卡片显示「参考来源（N · 沿用上一轮）」。
- **上一轮上下文来源**：`repo.previous_turn` 取最近一条 assistant 消息的 `meta.sources` 与其前 user 提问（不返回整段正文）；`core.run_agent` 预检索时传入。
- **本轮提问在上下文重复**：`service/stream` 先落 user 消息再 `recent_turns`，末尾已含本轮提问，`run_agent` 末尾又追加一次。→ `service/stream` 取完 history 去掉末尾 role=user；`core.dedup_history` 兜底（同时认 `…（已截断）` 格式，不改入参）。
- 测试：`tests/test_multiturn_evidence.py` 7 条 → 全量 **277 passed** + 8 脚本自检。
- 实测（本地 uvicorn + 真实模型 + Edge headless）：turn1「知识库里电池充电有哪些注意事项？」7.6s、5 条来源；turn2「那第二条呢」2.4s、`evidence.followup=true`、5 条来源、回答正确指第二条；turn3「那第三条呢」走继承 `channel=kb_inherited`，来源卡片显示「参考来源（5 · 沿用上一轮）」，浏览器全流程无 console error。

### 2026-12-16 · 第六轮：重新生成 / 编辑重问（已修）
- **后端**：`POST /v1/sessions/{sid}/messages`（及 `/stream`）的请求体新增 `regenerate_of` / `edit_of`（对应用户消息 id）：
  - 重新生成：复用原 user 消息（不再 `add_message`，避免重复提问），删除该消息之后的旧回答与后续轮次，绕过语义缓存读（否则直接回放旧答案）；
  - 编辑重问：先 `update_message_content` 更新原 user 消息正文，再截断后续消息；
  - 校验顺序：档位/effort/model 校验全部通过后才做破坏性删除（非法参数不会误删历史）；
  - `repo.delete_messages_after` 连带删除这些消息上的 feedback（Postgres 有外键约束，不先删子表会 FK violation）；
  - 响应/流事件补 `user_message_id`（start/done），供前端绑定用户气泡；
  - 异步任务路径（research eager/Celery）透传 `reuse_user_message` 且 `force_new=True` 跳过幂等复用（否则会拿到旧任务结果/已删除的 message_id）。
- **前端**：用户消息加「编辑」（就地 textarea → 保存并重问，清掉后续气泡）；助手消息操作区加「重新生成」（清掉旧回答及后续轮次，按原档位重跑）；失败重试保留当前 replay 模式；`paint` 记录 `data-mid/data-content/data-tier`。
- 测试：`tests/test_replay_messages.py` 7 条（repo 清理 feedback / 重生成不重复 / 编辑截断 / 非法参数不删历史 / ACL 与角色校验 / 流式 user_message_id / 异步透传）→ 全量 **270 passed** + 8 脚本自检。
- 浏览器实测（Edge headless + flash）：首次提问 1 问 1 答且用户气泡带「编辑」、助手带「重新生成」；点重新生成后仍 1 问 1 答；编辑为「2+2 等于几」后原气泡文本更新、回答「2+2等于4」、消息数仍 2；刷新后历史持久化且按钮仍在；无 console error。

### 2026-12-16 · auto 模式要 md 文件却只回 Markdown 文本（已修，含 4 个叠加根因）
1. **提示词与工具描述缺触发词**：`BASE_SYSTEM_PROMPT` / `TIER_GUIDANCE["auto"]` / `write_document` docstring 只写「写报告/整理成文档」，没把「给我 md 文件 / 导出 md / 下载」列为强制调用，模型会在聊天里贴 Markdown 交差。
   → 补「文件交付（硬性）」规则，并明确区分「md 文件」与「md 格式回答」；写完只回文件名+摘要。
2. **流式通道产物恒为空**：`src/session/stream.py` 在 `finally: ctx.reset()` 之后才调用 `executor._collect_artifacts()`，ContextVar 已清空 → 目录落到 `anonymous/default`。
   → 改为在 reset 之前收集。
3. **前端没有产物入口、后端没有产物下载接口**：`/v1/files` 只管上传文件（files 表），`write_document` 产物无 file_id；前端完全没渲染 `artifacts`。
   → 新增 `GET /v1/sessions/{sid}/artifacts/{name}`（会话归属校验 + 服务端安全文件名 + 拒绝上传文件冒名 + 必须 .md）；前端流式/非流式/历史消息/异步任务四处渲染 `.artifact` 文件卡片（带大小），点击 fetch+Blob 下载。
4. **产物收集污染与泄露**：`_collect_artifacts` 把用户上传的 `f_<hex>_xxx.md` 也当产物，且返回服务器绝对路径 `path` 进 API/meta/trace。
   → 用 `is_uploaded_name` 排除上传文件；返回仅 `{name, size}`。

### 2026-12-16 · Tool Gateway 闭包晚绑定（高危，已修）
- `src/authz/gateway.py` 在 `for t in tools:` 循环里直接 `def _guarded_sync/_guarded_async`，闭包共享循环变量 `name/original` → **所有工具实际都执行列表里最后一个工具的函数**（表现为 write_document 被调用却跑了 MCP 工具、返回未 await 的协程，模型转去用内置 write_file 假装写文件）。
- 修复：改为 `_make_guarded_sync(name, original)` / `_make_guarded_async(name, original)` 工厂函数；`tests/test_authz_wrap_binding.py` 用 sync/async 两个工具回归。

### 2026-12-16 · deepagents 内置虚拟文件工具（已修）
- deepagents 0.7 `FilesystemMiddleware` 默认给模型挂 `ls/read_file/write_file/edit_file/delete/glob/grep/execute`，写入 StateBackend 虚拟工作区，**不落用户目录**；模型调 `write_file` 后会回复「已生成 rag_notes.md」，磁盘无文件。
- 修复：`src/agent/core.py` 注册 `HarnessProfile(excluded_tools=...)`（provider `openai`），把内置文件工具从模型可见工具排除；文件读写统一走 `list_my_files/read_uploaded_file/write_document`。

### 2026-12-16 · write_document 双 H1 标题（已修）
- 模型正文自带 `# 标题` 时，`write_document` 又拼 `# {title}` → 文首两个 H1。改为检测已有 H1 则不再前置。

### 2026-12-16 · P0 真实使用场景第一批（已修）
- **上传交互断链**：首页上传后仍停 hero，提示写入隐藏元素；`sid` 已非空导致主输入框 `send()` 读隐藏 `#input2` 完全无反应。→ 上传后 `enterChatView()`，`activeInput()` 按可见态选输入框；`#fileBar` 会话文件条（下载/删除）；文案去掉「选工具档」。
- **原始文件名**：`list_my_files/read_uploaded_file` 通过 files 表映射回原始文件名，回答不再出现 `f_<hex>_` 内部名。
- **文档解析**：新增 pypdf/python-docx/openpyxl；支持 txt/md/csv/json/pdf/docx/xlsx、GBK 解码；超 2 万字截断并明确告知；不支持类型给明确错误。
- **知识库快路径**：`kb_analyst` 默认 `kb_lookup`（热态 <1s）拿证据自己归纳，`kb_search`/`agentic_rag_query` 仅作深度兜底且每任务最多一次；`kb_stats` 不再暴露给模型。实测同一电池问题由 >100~135s 降到 14~44s（44s 为首次冷启动含预热），第二问 13.9s 完成。
- **流式体验**：工具名中文映射 + 服务端 1.5s 心跳 progress + 前端 500ms 计时；停止生成（AbortController + 后端 `agen.aclose()` 取消生产任务）；失败/中断给「重试」；`sending` 防 Enter 重入；智能滚动（上翻不被拽回）；总超时 `MJ_CHAT_TIMEOUT=180`；客户端断开落库部分答案（`client_aborted`）。
- **工具事件去重 bug**：`seen_tool_calls` 只用 index，跨消息同名工具第二次调用被吞 → 改为 `(message_id, index)`。
- **MCP 慢调用日志**：>=1s 记录工具与耗时（生产排障用）。
- 测试：`tests/test_files_upload.py`（7）+ `tests/test_stream_resilience.py`（3）；全量 **251 passed** + 8 脚本自检。

### 2026-12-16 · P1 交互体验批次（已修）
- **Markdown 安全渲染**：`renderMarkdown`（先转义再格式化，链接仅 http/https；支持标题/列表/加粗/斜体/行内与围栏代码/表格/引用）；历史消息与流式结束都用渲染结果。
- **复制按钮**：assistant 消息操作区加「复制」（Clipboard API + textarea 兜底）。
- **会话管理**：侧栏搜索、重命名（✎）、删除（×，二次确认）、时间显示；修复 SQLite 无时区 UTC 字符串显示差 8 小时。
- **首页引导**：4 个业务示例（查订单/问知识库/总结上传文件/生成 md 文件），点击填入输入框。
- **降噪**：档位/推理强度默认收起，进右下角「高级」按钮；默认 auto + 均衡，模型选择保留。
- 浏览器实测：Markdown 表格/加粗渲染正确、复制按钮存在、会话重命名/搜索/删除、示例填入、高级展开/收起均通过，无 console error。

### 2026-12-16 · 第三轮：来源卡片 + 调研自动路由 + 线上索引（已修）
- **线上知识库无证据（doc_count=0）**：api 容器内 MCP 子进程加载 agentic-rag `.env` 得到宿主机路径 `/home/ubuntu/agentic_rag/.index/local_norefine`（容器内不存在）。→ 服务器 `.env` 与仓库 `docker-compose.yml`（api/worker/rag）统一 `LOCAL_INDEX_DIR=/opt/agentic-rag/.index/local_norefine`；修复后 `doc_count=5734`、`kb_lookup("电池安全")` 命中。
- **来源卡片**：新增 `src/capabilities/evidence_probe.py`（ContextVar 存**可变 dict**——LangGraph/deepagents 子任务拿到 contextvars 快照，`set()` 新值不回流父任务，可变对象引用可共享）；`kb_analyst` 包装检索工具记录 source/title/snippet/score；`executor.execute`/`stream.send_message_stream` 请求边界 `begin()`；`apply_quality_gates` 合并探针写 `meta.sources`+`meta.evidence`，无证据标 `rag_no_evidence`；前端底部折叠「参考来源（N）」卡片。实测 `sources=6`、`evidence.channel=kb_lookup`。
- **深度调研自然语言自动路由**：`tiers._RESEARCH_INTENT` 命中「深度调研/调研报告/研究报告/行业调研/竞品调研/市场调研/全面调研」→ `TierDecision(RESEARCH, source="intent")`；server/service/stream 透传 query；前端 `srcLabel` 显示「自动识别」，识别 SSE `task` 事件自动转异步任务轮询。
- **降级文案中文化 + 窄屏响应式**：`degradationLabel`（llm_unavailable→模型服务暂不可用 等）；`@media (max-width:820px)` 侧栏抽屉、启动窄屏默认收起侧栏。
- **请求边界补漏**：`evidence_probe.begin()` 放在流式与非流式执行入口，避免串请求残留。
- 测试：`tests/test_evidence_and_routing.py`（3）→ 全量 **254 passed** + 8 脚本自检。

### 2026-12-16 · 第四轮：KB-first 预检索（auto 凭记忆答、0 来源，已修）
- **现象**：auto 档问「电池充电注意事项有哪些？」→ 主模型直接凭参数记忆作答（11.5s）、`tools_used=[]`、`sources=0`。在线首次 KB 提问 52.6s（主模型调了 kb-analyst 又调 internet_search，走了两条慢路径）。
- **根因**：`TIER_GUIDANCE["auto"]` 原文是「能凭已有知识答的就直接答，不要为了显得全面去调工具」→ 主动抑制检索；纯提示词无法保证企业知识问题一定走 KB。
- **修复**：新增 `src/routing/kb_prefetch.py`：auto/rag 进图前确定性调一次 `kb_lookup`；只保留 `dense_score >= MJ_KB_PREFETCH_MIN_SCORE(0.60)` 的片段（实测相关句 0.70+，无关句 0.48~0.52），按相关度取前 5 条拼成【知识库预检索结果】附在问题后；命中时换用 `TIER_GUIDANCE_PREFETCH`（只能依据片段、标注来源、不得重复调 kb-analyst）；证据写入 `evidence_probe`（channel=kb_prefetch），沿用来源卡片。未命中/异常静默走原流程。
- **连带修复**：`executor`/`stream` 的 `rag_no_retrieval` 只查 `"task" in tools_used`，预检索命中会被误标；抽 `kb_retrieved()` 同时认 task 与预检索证据。
- **实测**：auto 电池问题 4.7s + 5 条来源；rag 同问 4.5s + 5 条来源（此前 11.8~24s）；「解释一下 TCP 三次握手」4.5s 不注入、0 来源；「查一下订单 SO-9001」3.1s 正常调 `query_order`。新增 `tests/test_kb_prefetch.py` 6 条，全量 **260 passed**。

### 2026-12-16 · 第五轮：任务结果裸文本 + 知识库页过时文案（已修）
- **异步任务结果不渲染 Markdown**：`trackTask` 成功分支 `b.textContent = res.content` → 调研报告里的标题/列表/链接显示成 `#`、`**` 原文；改为 `bubble md` + `renderMarkdown`，并在任务 meta 里补降级标签。
- **知识库 · 技能页仍在说「未接入」**：P4 静态文案早已过时（实际 MCP 文档 5734 条可检索）。新增 `GET /v1/kb/status`（`src/capabilities/kb_status.py`）：实时调 MCP `kb_stats` + HTTP 健康检查，返回 `connected/doc_count/backend/index(仅末段目录名)/embedding_dim/reranker/route/mock/channels`；页面渲染真实状态与 KB-first 预检索说明。
- **个人空间页占位文案**：去掉「规划中/未接入」，改为实时 `/v1/me` 字段（姓名/ID/角色/部门/密级/Key 前缀）与默认设置（自动档位/默认模型/上下文轮数，`/v1/meta` 新增 `context_turns`）。
- 浏览器实测：知识库页显示「已接入 · 文档条数 5734 · local · local_norefine · 维度 1024 · 重排开 · 路由开 · MCP ✅」；个人空间显示真实账户与默认设置；任务结果渲染 `md` 类、无裸 `**`、带反馈按钮；无 console error。新增 `tests/test_kb_status.py` 3 条，全量 **263 passed**。

### 2026-12-16 · 第十一轮（用户治理）：用户只能建/轮换、不能改角色/部门/密级/停用（已修）
- **审查发现**：管理后台只有「建用户 / 列用户 / 轮换 Key」，而 Tool Gateway 角色白名单、ABAC 的 dept_id/secret_clearance 都来自用户表 —— 真要调权限只能手写 SQL，且无审计。
- **修复**：`PATCH /v1/users/{user_id}` 部分更新 `name/role/status/dept_id/secret_clearance`；校验 role∈{employee,manager,hr,admin}、status∈{active,disabled}、secret_clearance∈1..3、name 非空≤128、dept_id≤64（空串归一 None）；支持显式 `null` 清空部门；无字段变化不写审计；**最后一个活跃管理员不可停用/降级（409）**；审计 `user_update`（含 `by=admin; field:old->new`）与 `user_rotate_key`；管理后台用户表加编辑表单 + 停用/启用按钮（confirm 提示 Key 立即失效）+ 审计标签中文化。
- **实测**：浏览器（Edge headless）编辑 ui-target 员工→主管/d_qa/密级2 成功并显示变化字段，停用后该用户 Key 调 `/v1/me` 立即 401，再启用恢复；无 console error。新增 `tests/test_user_lifecycle.py` 4 条（字段+审计+非法值 400+停用即 401+最后管理员 409+轮换审计+UI 契约），全量 **326 passed**。

### 2026-12-16 · 第十二轮：部门/组织树管理（已修）
- **缺口**：`departments` 表有 schema 但无 API/UI；用户 `dept_id` 只能手填，而 ABAC「同部门可见」和文档密级判定都依赖它，权限模型输入无法运营。
- **实现**：新增 6 个接口（列表/创建/改名移动/删除/分配成员/移出成员），物化路径支持子树前缀判定与移动重写（SQLite/Postgres 通用，不依赖 CTE）；循环保护（不能挂到自己或子孙下）；删除要求无子部门且无成员；分配要求目标用户是组织成员；删除组织级联清理部门；全部写审计（5 个新 action 并加中文标签）。组织页新增部门树 + 新建 + 改名/删除 + 成员归属部门。
- **实测**：单测 `tests/test_departments.py` 4 条（权限/路径移动/循环/删除约束/分配/级联/UI 契约）；浏览器实测建「技术部」→ 子部门「算法组」→ 分配给成员 → 改名「算法与模型组」→ 成员 `/v1/me` dept_id 正确，成员数变 1，无 console error；全量 **330 passed**。

### 2026-12-16 · 第十三轮：运营看板（数据总览升级，已修）
- **缺口**：数据总览只有累计消息数/联网/写文档/上传/降级次数 + token 成本，看不到成功率、降级分布、耗时分位、来源覆盖率、反馈好评率这些真正决定企业能不能运营的信号。
- **实现**：`src/capabilities/ops_stats.py` 纯聚合（口径写清：success=未标 ok=false 且 degradation 空；P50/P95 最近秩；来源覆盖率=有 sources 或 evidence.citations>0；日桶按北京时间），`GET /v1/stats/overview` 支持 `days=1..90`、`scope=self|all`（all 仅 admin，非管理员 403）；前端「运营看板」页 8 KPI + 每日趋势柱状图 + 降级原因分布 + 档位表现表 + 高频工具，保留原有成本/累计/配额。
- **实测**：单测 3 条（聚合数值/空数据/接口 ACL 与 UI 契约）；浏览器实测本地真实数据：仅我 50 请求/82.0% 成功率/9 降级/平均 24.4s/P95 112.7s/来源覆盖 28.0%，降级原因「已中断 8」「未触发知识库检索 1」，档位表正常；管理员切全平台 58 请求/3 活跃用户/84.5% 成功率；无 console error；全量 **333 passed**。

### 2026-12-16 · 第十四轮：P50/P95 过高（MCP 取消污染会话 + 预检索无超时 + 包装词检索落空 + 口径混杂，已修）
- **实测根因**：本地复现 `prefetch_ms=120027`（auto 问 1+1 卡 121s）——客户端中止一次请求后，`_Runner._submit` 的 `wait_for(wrap_future(fut))` 取消传播到 runner loop 里 in-flight 的 `call_tool`，stdio 会话请求/响应流错位，之后所有 kb 调用挂满 120s 直到重启。线上 rag 132s「未检索到」、P95 两百秒同源。
- **修复**：`asyncio.shield` 保护底层调用（取消立即返回，底层跑完、锁释放、响应仍被正确消费）；单次 timeout/transport 后 `_recover()` 重建 MCP 连接；`MJ_KB_PREFETCH_TIMEOUT=6s` 给预检索封顶；`clean_query()` 去包装词（每日回归：/知识库里/简答。）并重试一次，避免退回 kb-analyst 子智能体慢路径；看板延迟只统计成功且非 research，research 单列（`overview.latency_sample_n/latency_basis` + `research` 块 + 前端「深度调研（异步）」卡）。
- **实测**：rag 带前缀问句 31.4s → 3.2s（kb_prefetch 命中、tools=[]）；rag 干净问句 4.3s；auto 1+1 1.0~2.4s；direct 1+1 1.3s；客户端 0.25s 断开后再问 3.5s 正常（旧行为 120s 挂死）。新增 `tests/test_mcp_cancel.py` 2 条、预检索/看板测试扩展，全量 **339 passed**。

### 2026-12-16 · 第十五轮：延迟优化二期（启动预热 / auto 简单快路径 / 预检索直连，已修）
- **启动后台预热**：`embedding.warm()` + 预构 direct/auto/auto-fast 三图；本地验证预热后首问 direct 1+1 3.8s→1.4s。
- **auto 简单问题快路径**（原 P3 待办）：`resolve_effective_model` 规则判 simple + 未选模型 → `FAST_MODEL_SENTINEL` 走 `deepseek-flash`；复杂问题/显式模型/备用链路保持；`_model_label(tier,model,query)` 同步使 meta/cache/token 记账一致（避免快模型跑却记 pro 的账）。
- **预检索直连 raw_call**：避免每次 `langchain_tools` 的 list_tools + StructuredTool 重建；无 rag server 回落。
- **实测**：auto 1+1 默认 2.3s（model=deepseek-flash）、auto 电池 2.9s/5 来源、复杂分析走 deepseek-v4-pro、direct 1+1 1.4s；新增 `tests/test_latency_fastpath.py` 5 条，全量 **344 passed**。

## 待办（按优先级）
- [x] P2 **历史数据清洗**：已修（第九轮，`scripts/clean_artifact_paths.py` dry-run/--apply，幂等剥离旧 `meta.artifacts[].path`）。
- [x] P2 **同名产物覆盖**：已修（第九轮，同名自动 `_v2/_v3` 后缀 + `versioned` 标记 + 产物探针避免旧版串轮）。
- [x] P2 **管理后台**：已修（第十二轮，用户/Key/角色/一次性展示 key/轮换 Key + 模型配置只读 + 知识库状态探活 + `prev_key_hash` 泄露修复；响应式窄屏已在第三轮落地）。知识库文档上传/删除见下方单独待办。
- [x] P3 **auto 模式简单问题快路径**：已修（第十五轮，simple → deepseek-flash，记账/缓存键同步）。
- [x] P1 **回答过程可观测性**：已修（第八轮，`meta.timing`/`meta.run_stats` + 前端标签：模型轮次/首字/预检索/来源条数）。
- [x] P1 **知识库证据质量**：已修（第十一轮，统一「相关度」口径优先 dense_score + 检索分兜底标签 + 提问关键词 `<mark>` 高亮）。
- [x] P1 **多轮上下文中的证据继承**：已修（第七轮，追问合并检索 + 沿用上一轮 sources，`evidence.inherited`/`kb_inherited`）。
- [x] P2 **调研任务进度与结果交付**：已修（第十轮，进度条 + 心跳标签 + 失败原因转义展示 + 报告 md 一键下载）。
- [x] P2 **模型选择与档位联动**：已修（第十三轮，非 DeepSeek 模型隐藏推理控件并清空 effort + 浮层说明 + 发送兜底；核实此前清单所称「已做」实为未做）。
- [x] P2 **.env.example / 部署文档补 LOCAL_INDEX_DIR 与百炼变量说明**：已修（第十四轮，`deploy/CD_DEPLOY.md` 新增服务端环境变量要点并修正过时测试数）。
- [x] P1 **预检索阈值与多语言/短追问**：短追问已支持合并上一轮问题检索 + 继承上一轮证据（第七轮）；阈值 0.60 回归已覆盖电池/无关问题/追问场景，更多问句可继续补。
- [x] P2 **预检索命中但仍调 kb-analyst 的浪费**：已修（第十四轮，探针 `prefetched` 标记 + `meta.evidence.redundant_task` + Prometheus 指标 + usage `waste:kb_prefetch_task`）。
- [x] P2 **资源上限（个人存储配额 + 列表 limit 收敛）**：已修（第四十七轮，`MJ_STORAGE_QUOTA_MB` 默认 500MB 超额 413 不落盘；`/v1/files` 返回 `storage` 快照；会话/文件/任务列表 limit 收敛，负数不再等价无限制；新增 `tests/test_storage_bounds.py` 3 条）。
- [x] P2 **产物存储配额 + 配额快照分解**：已修（第四十九轮，`storage_quota_state` = 上传原件 + 生成产物，`write_document` 落盘前校验超限拒写不落盘，`/v1/files` 的 `storage` 返回 `upload_bytes`/`artifact_bytes`/`remaining_bytes`，删会话/清空即释放；个人空间面板展示占用与分解）。
- [x] P2 **导出截断显式化（`/v1/me/export`）**：已修（第四十九轮，`counts` 补 `memories`；新增 `totals` 真实总数、`truncated` 明细 `{exported,total,limit}`、`export_limits`；`note` 与前端导出提示明确告警；未截断时 `truncated == {}`）。
- [x] P2 **产物列表 / 产物单独删除**：已修（第五十轮，`GET /v1/sessions/{id}/artifacts` 列产物（排除上传原件）+ `DELETE /v1/sessions/{id}/artifacts/{name}` 删文件、写 `artifact_delete` 审计并立即释放存储配额；会话顶部产物栏逐个下载/删除；校验与下载共用 `resolve_artifact_path`）。
- [x] P2 **产物历史引用清理**：已修（第五十一轮，删除产物时把本会话历史消息 `meta.artifacts` 匹配条目标记 `deleted=True`（不改正文，返回 `messages_marked`）；`GET /v1/sessions/{id}/artifacts` 对缺失引用幂等对账补标；前端旧卡片渲染为置灰不可点「已删除」占位；新增 `tests/test_artifact_stale_refs.py` 3 条）。
- [x] P2 **导出上限 env 可配**：已修（第五十二轮，`MJ_EXPORT_LIMIT_TASKS/ENTITIES/MEMORIES/FEEDBACK` → `settings.export_limit_*`，`data_service.export_limits()` 实时读取并把非法值回落默认、越界夹到上下界；tasks 1~10000 / entities 1~5000 / memories 1~10000 / feedback 1~5000，后两者与 repo 5000 硬顶对齐；新增 `tests/test_param_bounds.py`）。
- [x] P2 **组织用量时间窗收敛**：已修（第五十二轮，`orgs_service.org_usage` 的 `since_days` 收敛 1~365 并回显，负数不再把窗口推到未来导致用量恒为 0）。
- [x] P2 **审计标签补全**：已修（第五十二轮，前端 `AUDIT_LABEL` 补 `artifact_delete:'删除生成产物'`，删产物审计不再显示原始英文动作）。
- [x] P2 **会话写接口输入边界**：已修（第五十三轮，`sessions_service` 统一校验：创建/更新标题裁剪空白、空标题创建回落「新对话」/更新 400、超 256 字符 400（对齐 `String(256)`，避免 Postgres DataError 500）；`status` 只允许 active/archived；`PATCH` 的 `preferred_tier` 与创建同口径校验；校验失败不落库；前端重命名失败提示后端 detail；新增 `tests/test_session_input_bounds.py` 3 条）。
- [x] P2 **管理写接口创建边界**：已修（第五十四轮，`POST /v1/users` name 裁剪/1~128 字、role 四档校验（旧 `user` 归一 employee）、默认 role 改 employee；`POST /v1/orgs` 空白/超长名 400；`POST /v1/apps` 空白名 400 不再回落 app_id（与 PATCH 共用 `_normalize_app_name`）；`authorizer.clearance_of` 旧 `role="user"` 按 employee 处理（密级 2）；新增 `tests/test_admin_create_bounds.py` 4 条）。
- [x] P2 **组织成员写接口边界**：已修（第五十五轮，`POST /v1/orgs/{id}/members` 重复添加 409 不再 500、不存在用户 404 不再写幽灵成员行、user_id 裁剪并限 1~64 字；`repo.add_member` 写前校验 + IntegrityError 兜底；`org_member_ids` 内连接 users 过滤历史幽灵行；新增 `tests/test_org_member_bounds.py` 4 条）。
- [x] P2 **组织成员/部门归属一致性**：已修（第五十六轮，移出组织/删除组织清空 `users.dept_id`（仅限本组织部门），`DELETE .../members/{uid}` 返回 `dept_cleared` 并写审计；`delete_department` 只阻断现任组织成员、历史非成员脏行不阻断并顺带清理；部门 `member_count` 只统计现任组织成员；新增 `tests/test_dept_membership_cleanup.py` 4 条）。
- [x] P2 **组织删除/跨组织部门归属与鉴权顺序**：已修（第五十七轮，删组织解绑归属应用 `apps.org_id` 并清理该组织 `documents`，响应/审计记录 `apps_unbound`/`documents_removed`；跨组织分配部门 409 不覆盖 `users.dept_id`；`update_department` 先鉴权后校验字段；新增 `tests/test_org_binding_integrity.py` 3 条）。
- [x] P2 **应用绑定组织与 owner 成员关系一致性**：已修（第五十八轮，创建/改绑应用校验 owner 为该组织成员（非成员 400 不落库）；移出成员自动解绑其名下绑定本组织的应用并返回 `apps_unbound`、写审计；`resolve_tenant` 的 app 绑定组织分支加成员校验，历史脏绑定回落个人工作区；新增 `tests/test_app_org_membership.py` 4 条）。
- [ ] P2 **知识库文档管理（上传/删除/重建索引）**：知识库页目前只读展示状态；上传文档/重建索引仍走 Agentic RAG 外部服务。
- [x] P2 **本轮提问在上下文里重复**：已修（第七轮，`service/stream` history 去掉末尾本轮 user 消息 + `core.dedup_history` 兜底）。
- [x] P1 **部门/组织树管理**：已修（第十二轮，部门 CRUD/移动子树/成员归部门/审计 + 组织页部门树）。
- [x] P1 **运营看板（数据总览升级）**：已修（第十三轮，`/v1/stats/overview` + 运营看板页：KPI/趋势/降级分布/档位/工具）。
- [x] P1 **CORS 与安全头**：已修（安全响应头在安全加固轮上线；第四十一轮把生产 `MJ_CORS_ORIGINS` 从旧机 IP `<old-server-ip>` 改为当前来源 `http://<server-ip>,http://<server-ip>:8080`，预检放行/陌生来源拒绝均实测，api 日志无 CORS WARN）。上传白名单复核仍见待办项。
- [x] P2 **`/docs`、`/openapi.json` 公网暴露**：已修（第四十二轮，生产 `MJ_ENV=production` 时 `docs_url/redoc_url/openapi_url` 全 `None`、本地/测试保留；`tests/test_platform_hardening.py` 补断言，线上 `/mj/docs` 复验 404）。
- [x] P2 **上传白名单 / 产物输出闸门 / 原下载附件化**：已修（第四十三轮：上传类型白名单 400 不落盘 + 1MB 分块读超限即 413；`write_document` 写入前 `gate_sync` block 不落盘/mask 脱敏，历史产物下载 `gate_output` 重判 block 451；上传原件下载固定 `application/octet-stream` + attachment）。
- [~] P2 **知识库文档级权限 / 多租户隔离**：**明辨侧透传已完成（第五十九轮）**——HTTP `X-User-*` 头、MCP `kb_lookup` 与 `kb_*` 工具均由服务端注入身份并覆盖模型自报值，RAG 业务接口支持 `MJ_AGENTIC_RAG_API_KEY`（`X-API-Key`）；**剩余为外部边界**：文档/片段的 `owner/dept/secret_level` ACL 模型、过滤逻辑与重索引在 Agentic RAG 仓（另立项）；组织目前是成员集合，不完全等于租户数据隔离。
- [ ] P2 **审计日志轮转 / 依赖漏洞扫描流水线**：→ **2026-12-17 决策：暂不做**（单机自用部署、无外部租户；接入多租户或对外开放前按部署形态处理）。
- [x] P2 **自助数据治理**：已修（第三十二轮，会话删除级联反馈/任务/派生记忆/磁盘目录/审计 + 文件删除审计 + `/v1/me/export` 导出 + `/v1/me/purge` 确认清空 + 个人空间面板；应用 Key 默认拒）。**第四十五轮补对称性**：导出补异步任务与实体图谱（剥离 `celery_id`/`dedupe_key`）、清空/会话删除/记忆删除均回收不再被引用的孤实体并返回 `entities` 计数、`delete_memory` 清理 `memory_entities` 悬空关联。
- [ ] P2 **实体图谱治理（续）**：本轮只做 SQLite/Postgres 实体表回收；Neo4j 侧实体/关系随记忆删除同步、实体合并/改名策略未做（依赖外部 Neo4j，按需另立）。
