# 断点恢复能力

> **P-4 已正式集成**进 `src.api.server`（原入口默认带续跑，不再需要换启动入口）。
> 早期是「旁路模块」，现已逐步并入主干：续跑事件解析走 `core._stream_graph`，
> 工具加 exactly-once 幂等，规划确认中断（S2）也已接线。

## 1. 它到底解决什么

**图状态每一步都落在 Postgres，但原来的恢复路径不读它** —— 这就是"存了≠能续"。

`core.run_agent` 无论图停在哪，都 `astream({"messages": messages})`，等于当新一轮处理。
续跑做的事只有一件：

```python
astream(None, config)      # 从最后一个 checkpoint 继续
```

传 `None` = 续跑，传 `{"messages": ...}` = 新一轮。**这个字之差就是全部区别。**

## 2. 文件清单

| 文件 | 职责 | 关键防线 |
|---|---|---|
| `state.py` | 探测图状态 | 四条拒绝分支：END / 无 checkpoint / **停在 interrupt** / **不是主图** |
| `guard.py` | 该不该续 | 写工具黑名单；自动遇写工具直接放弃 |
| `runner.py` | 执行续跑 | 探测→守卫→租约→**复检**→**心跳**→执行→落结果；全局并发闸门 |
| `store.py` | 计数与租约 | `retry_count` 原子自增，一条 UPDATE 完成抢占 |
| `reaper.py` | 自动回收 | 两段式扫描；**派发即返回**不阻塞；在途去重；三种不可续分流 |
| `api.py` | HTTP 端点 | 五个端点；续跑默认异步派发（202） |
| `idempotency.py` | 工具幂等（阶段2） | `tool_invocations` 表 + 两阶段 running→done + 写工具拦截 |
| `toolwrap.py` | 工具包装（阶段2） | 给 StructuredTool 包幂等，对 deepagents 透明 |
| `install.py` / `app.py` / `config.py` | 接入 | `install(app)` 挂路由（幂等）；配置环境变量全可调 |

## 3. 六条防线（每条都对应一个真实故障）

| # | 防线 | 不加会怎样 |
|---|---|---|
| 1 | `next` 为空即不可续 | 续了得到空回答，用户看到空白 |
| 2 | 无 checkpoint 不可续 | `astream(None)` 直接抛错 |
| 3 | **停在 `interrupt` 不可续** | `astream(None)` 重跑 interrupt 节点 → 再次中断 → **死循环** |
| 4 | **checkpoint 无 `messages` 键即判非主图** | 拿主图续编排图的 checkpoint，线程被污染 |
| 5 | **续跑期间心跳 15s** | 125s 的续跑被 reaper 判死，反复自我触发 |
| 6 | **reaper 派发即返回 + 在途去重** | 一个 125s 续跑阻塞整个回收循环，其余任务全等 |

第 3、5、6 条是本次补充的重点：前两条防的是"续错"，后一条防的是"续跑把自己拖死"。

## 4. 启用 / 回滚

**P-4 起已正式集成**：`src/api/server.py` 的 startup 默认挂载 /v1/resume/* 并启动回收器，
**不需要换启动入口**。

```bash
# 正常启动（默认带断点恢复）
uvicorn src.api.server:app --host 0.0.0.0 --port 8000

# 兼容别名（行为与上面完全一致，透传 server.app）
uvicorn src.resume.app:app --host 0.0.0.0 --port 8000
```

**回滚断点恢复**：删掉 `src/api/server.py` 里 `on_startup` 末尾的
`_install_resume(app)` 一段（有注释标记）即可。

| 环境变量 | 默认 | 说明 |
|---|---|---|
| `MJ_REAPER_ENABLED` | `1` | 自动回收总开关，出问题先关它 |
| `MJ_REAPER_INTERVAL_SEC` | `30` | 扫描间隔，必须 < `MJ_TASK_STALL_SEC` |
| `MJ_REAPER_BATCH` | `5` | 单轮最多派发几个 |
| `MJ_TASK_MAX_RESUME` | `3` | 单任务最多被救几次（人工也受此限制） |
| `MJ_RESUME_MAX_CONCURRENT` | `2` | 同时续跑数上限（防打满模型配额） |
| `MJ_RESUME_HEARTBEAT_SEC` | `15` | 续跑心跳间隔，必须远小于 `MJ_TASK_STALL_SEC` |

## 5. 状态机（新增的两个去向）

```
pending → running → success
             │
             ├→ failure      （不可续 / 超上限 / 执行异常）
             ├→ revoked      （用户取消）
             ├→ stalled      （心跳中断）──→ [reaper] ──→ running（续跑）
             │                                   ├──→ interrupted（等人工确认）
             │                                   ├──→ failure（非主图 / 超上限）
             │                                   └──→ pending（改重跑）
             └→ interrupted  （停在 interrupt，不再被 reaper 扫到）
```

🔴 `interrupted` 必须落：否则任务一直是 `stalled`，reaper 每 30 秒重复处理一次。

## 6. 验收（五个场景，缺一个都不算完成）

### A 手动续跑

```bash
python scripts/probe_resume.py --list          # 先看能不能续
curl -X POST 'localhost:8000/v1/resume/tasks/<id>' \
     -H "Authorization: Bearer <key>" -H "Content-Type: application/json" \
     -d '{"confirm": true}'
curl 'localhost:8000/v1/resume/attempts/<id>' -H "Authorization: Bearer <key>"
```

**通过标准**：`attempts` 出现 `outcome=success`，且 `result.tools_used` **无重复项**。
工具调用翻倍 = 没在续，是在重跑。

### B 自动自愈

kill -9 worker 后什么都不做，等 30~60s，看 `[reaper]` 日志。
期望：`stalled → resumed`，`retry_count=1`，最终 `success`。

### C 五种不该续的情况

| 情形 | 期望 |
|---|---|
| 图已 END | 走**重跑**，日志明确写"不可续→重跑" |
| 轨迹含 `create_ticket` | 自动模式放弃，`error` 写"需人工" |
| 停在 interrupt | 落 `interrupted`，**不再被扫到**，提示走原 `/v1/tasks/resume` |
| checkpoint 非主图 | 判 `failure`，不续不重跑 |
| 超过 `MAX_RESUME` | 落 `failure`，不再尝试 |

### D 不双跑

同时起两个 reaper（或连点两次 `/resume`）→ 只有一个 `rowcount=1`，另一个返回"租约未获取"。
**这一条过不了，整个自动续跑就是负资产。**

### E 续跑不会饿死自己

kill -9 一个正在续跑的任务（`retry_count=1` 时再杀），确认它会被再次救起（`retry_count=2`），
而不是卡在 `running`。这条验证的是心跳 —— 没有心跳时，续跑一定会被自己判死。

## 7. 测试

```bash
pytest tests/test_resume_state.py -v      # 状态探测八条分支（纯逻辑，无依赖）
pytest tests/test_resume_guard.py -v      # 守卫八条（纯逻辑，无依赖）
pytest tests/test_resume_parity.py -v     # 事件协议对齐（需要 langchain_core）
```

`parity` 是**防腐测试**不是覆盖率测试：`stream.py` 复制了 `core.run_agent` 的解析逻辑，
哪天原文件加了新事件类型，这里会 FAIL 而不是悄悄不一致。

## 8. 已知限制（面试要能讲清楚）

| 限制 | 原因 | 升级路径 |
|---|---|---|
| 🟡 **exactly-once 已实现但默认关闭** | 工具幂等键 + 包装已实现（`tool_invocations` 表 + `call_id=hash(thread,tool,args)`），但 🔴 2026-11-03 服务器实测发现「双重执行」bug：`from_function(func=...)` 重建的包装工具在 celery fork 子进程被一次 `ainvoke` 触发两次 `_idem_sync`，导致 claim 竞争 + 超时 + 任务失败（本地无 fork 不复现） | 根因修复：改 `wrap_tool` 返回方式（保留原 StructuredTool 的 invoke/ainvoke，仅替换 func）；修前 `MJ_TOOL_IDEMPOTENCY=1` 显式开启（默认 0 关） |
| **子智能体工具的副作用幂等未覆盖** | 子智能体由 deepagents 内部装配，拿不到其工具对象；幂等包装只覆盖主智能体手里的工具 | 子智能体若含写工具，需在子智能体层或下游层再做幂等 |
| 写工具一律转人工 | 同上，用保守策略替代幂等键 | 有真实写业务（下单/退款）时必须升级 |
| effort 丢失 | `tasks` 表没有 effort 字段，续跑用默认值 | 加列或复用 `phase_timings` 存；已在 `meta.effort_lost` 标注 |
| `stream.py` 与 `core.run_agent` 重复 | 旁路不改原文件 | **已解决（阶段1）**：续跑统一走 `core._stream_graph`，原旁路 stream 已删 |
| 续跑因 interrupt 中断时无法自动继续 | 需要 `Command(resume=...)` 和一个人的决定 | 接线 `orchestrator.orchestrate_with_interrupt`（另一条链路） |
| `/resume/sweep` 可处理所有用户的任务 | 单机自用 | 多租户前限制为管理员 |
| ~~续跑在 API 主进程内执行~~ ✅ **已解决（阶段3）** | 旁路设计不改 `jobs._arun` 签名，无法把 resume 标志传给 Celery worker | 新增 `jobs.run_resume` Celery 任务 + `runner.schedule_resume` 派发层：非 eager 走 worker，eager 内联（见「阶段3」） |
| `reaper.stats()` 计数是进程内的 | 重启归零 | 要持久化就写 `resume_attempts`（已有数据，只是没做聚合查询） |

## 阶段2：工具级 exactly-once（幂等键）

**解决的问题**：README 原「已知限制」第 1 条 —— 图在 superstep 边界落盘，工具执行
发生在 superstep 内部，kill 落在「工具已执行、节点未返回」窗口时，checkpoint 里
没有这条 tool_call 记录，恢复会重跑该节点，副作用翻倍。

**实现**（三个新文件，原文件只改 `agent/core.py` 的 `tools_for_tier` 一个函数）：

| 文件 | 职责 |
|---|---|
| `idempotency.py` | `tool_invocations` 表 + 幂等键生成 + 两阶段（running→done）生命周期 |
| `toolwrap.py` | 工具包装器：给每个 StructuredTool 包一层幂等，对 deepagents 透明 |
| `tests/test_idempotency.py` | 11 条验收（幂等键稳定性 / 生命周期 / 重复调用只执行一次 / 写工具拦截） |

**关键设计决策**（面试要能讲）：

1. **幂等键不含 superstep**：`call_id = sha256(thread_id | tool_name | 归一化 args)`。
   superstep 号在「工具已执行但没落盘」窗口里恢复后会重算成同一个值，含它不增加
   区分度，反而把「跨 superstep 的合法重复调用」误判成重复。真正的区分维度是 args。
2. **两阶段写入**：执行前 INSERT 占位（status=running，抢到才算），成功后 UPDATE done。
   消除「执行了副作用但没落表」的窗口。
3. **写工具 running 残留拦截**：写工具（create_ticket）若残留 running，不放行，
   抛给 guard 层转人工 —— 因为「副作用已发生但没落表」的极端窗口无法自动判定。
4. **与 guard 黑名单是两层配合**：幂等层消除「superstep 重放的确定性重复」，
   黑名单兜底「副作用与落表之间亚毫秒级 kill 的不确定窗口」。

**开关**：`MJ_TOOL_IDEMPOTENCY=1` 显式开启（🔴 默认 0 关，因「双重执行」bug，见第 8 节已知限制）。

**验收标准**：`pytest tests/test_idempotency.py -v` 11 条全过；
重复调用同一工具同一参数，第二次返回第一次的缓存结果，副作用只发生一次。

## 阶段3：续跑 worker 化（不在 API 主进程执行）

**解决的问题**：README 原「已知限制」—— 续跑原来在 API 主进程内联执行，
CPU 密集工具会占用主事件循环。

**实现**：

| 文件 | 改动 |
|---|---|
| `jobs.py` | 新增 `mingjian.resume` Celery 任务（`run_resume`）+ `_resume_arun`（worker 侧初始化依赖后调 runner.resume_task） |
| `runner.py` | 新增 `schedule_resume(row, manual)`：非 eager 派发到 worker，eager 返回 inline 信号 |
| `reaper.py` / `api.py` | 续跑入口改调 `schedule_resume`，worker 派发失败退回 inline |

**关键设计（面试要能讲）**：

1. **eager 不能走 Celery**：eager 下 `delay()` 会同步内联执行，125s 续跑会把
   reaper 循环 / API 请求整个堵死。所以 eager 保持「后台协程」执行方式，
   只有真 worker（配了 Redis）才派发。
2. **派发失败退回 inline**：broker 不可用时不能丢续跑，退回内联执行兜底。
3. **resume_task 自带心跳**：`run_resume` 外层不再包心跳（避免双重心跳）；
   resume_task 内部 15s 心跳已覆盖。

**验收**：`pytest tests/test_resume_worker.py -v` 3 条全过（eager→inline /
非 eager→worker / 派发失败→inline）。🔴 Celery worker 端到端需配 Redis 真实验证。

## 9. 为什么不做「任意点人工暂停」

`deepagents` 的 `interrupt_on` 是**工具调用前审批**，不是任务级暂停。
把它和崩溃恢复混在一起，任务状态机会从 5 个状态膨胀到 8 个以上，
且两者的"谁能恢复、恢复后干什么"完全不同。

当前模块解决**崩溃恢复**这个语义；**规划确认中断**（审批语义）已在 S2 接线
（`orchestrator.orchestrate_with_interrupt` + `PlanInterrupted`，见实施方案文档），
两者分开，不混。
