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

## 待办（按优先级）
- [ ] P1 **auto 档 vs research 档**：深度调研的 orchestrator 规划、4 个子智能体、异步任务只在 `research` 档触发；当前档位已收进「高级」，建议给「深度调研」一个自然语言触发/自动识别入口。
- [ ] P1 **重新生成 / 编辑重问**：目前只有复制与失败重试；重新生成需后端支持（避免重复落用户消息）。
- [ ] P1 **来源卡片**：知识库回答目前引用只在正文文字里；`meta.evidence/citation_check` 未在 kb_lookup 子智能体路径产出结构化证据，需把子智能体 evidence 契约接回主 meta 并在前端渲染来源卡片。
- [ ] P1 **生产知识库数据核对**：线上问电池安全返回无证据（本地有华为手册索引），需确认服务器 `/opt/agentic-rag` 的索引数据/文档集是否完整（数据问题非代码）。
- [ ] P2 **历史数据清洗**：旧消息 `meta.artifacts` 里仍带 `path` 字段（新代码已不返回）；可选一次性清洗。
- [ ] P2 **同名产物覆盖**：`write_document("report.md")` 直接覆盖旧文件；考虑自动加版本后缀或返回 overwritten 标记。
- [ ] P2 **管理后台 / 知识库文档管理**：建用户、发 Key、角色、配额、模型配置、知识库文档上传/删除仍只有 API/外部服务；响应式（窄屏/手机）缺失。
- [ ] P3 **auto 模式简单问题快路径**：`direct` 档的快模型/零工具约束不会自动应用，简单问题延迟偏高（可把 complexity.judge 的 simple 信号用于自动快路径）。
