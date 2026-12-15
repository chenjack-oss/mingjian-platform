# 小问题审查清单（QA Backlog）

> 持续审查、逐个修复。修完的移到「已修复」，新发现按优先级追加。

## 已修复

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

## 待办（按优先级）
- [ ] P1 **auto 档 vs research 档**：深度调研的 orchestrator 规划、4 个子智能体、异步任务只在 `research` 档触发；若 UI 隐藏档位需先补自动识别/轻量入口（见 12-16 档位隐藏可行性分析）。
- [ ] P2 **历史数据清洗**：旧消息 `meta.artifacts` 里仍带 `path` 字段（新代码已不返回）；前端不展示，可选做一次性清洗。
- [ ] P2 **同名产物覆盖**：`write_document("report.md")` 直接覆盖旧文件；考虑自动加时间戳/版本后缀或返回 overwritten 标记。
- [ ] P2 **前端 Markdown 渲染**：assistant 气泡目前用 `textContent`，`**加粗**` 等 Markdown 语法以原文显示（`07_artifact_chat.png` 可见）；需引入安全渲染（防 XSS）。
- [ ] P3 **上传文件与生成产物统一管理**：目前上传走 `/v1/files`（files 表），产物走会话目录 + artifacts 接口，页面没有统一文件列表入口。
- [ ] P3 **auto 模式简单问题快路径**：`direct` 档的快模型/零工具约束不会自动应用，简单问题延迟偏高。
