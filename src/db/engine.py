"""
数据层：引擎 + 表定义 + 建表

为什么用 SQLAlchemy Core 而不是裸 SQL：
    我们要同时支持 Postgres（生产）和 SQLite（本地单测），
    两者在自增主键、JSON 类型、now() 上写法不同。
    用 Core 的 MetaData 让方言差异由 SQLAlchemy 吸收，业务代码零分支。

为什么"会话/消息/文件/用量"要单独建表，而不是全塞进 LangGraph 的 checkpoint：
    checkpoint 是**图的内部状态**（blob），不可查询、不可跨版本演进；
    而"列出我的会话""搜索历史消息""统计用量"是产品功能，必须是可查询的行。
    两者职责不同：checkpoint 管对话图状态，业务表管产品数据。
"""

from __future__ import annotations

import os
import threading
from typing import Any, Dict, List

import sqlalchemy as sa
from sqlalchemy import Engine, create_engine
from sqlalchemy.engine import CursorResult

from src.config import settings

# ---------------------------------------------------------------------------
# 表定义
# ---------------------------------------------------------------------------
metadata = sa.MetaData()

users = sa.Table(
    "users", metadata,
    sa.Column("id", sa.String(64), primary_key=True),           # u_xxxx
    sa.Column("name", sa.String(128), nullable=False, default=""),
    sa.Column("api_key_hash", sa.String(128), nullable=False, unique=True),
    sa.Column("api_key_prefix", sa.String(32), nullable=False),  # 仅用于人眼识别，不可用于登录
    sa.Column("role", sa.String(32), nullable=False, default="user"),
    # 企业权限 P1（2026-11-29）：所属部门 + 密级上限（1 公开 / 2 部门内 / 3 机密）
    sa.Column("dept_id", sa.String(64), nullable=True),
    sa.Column("secret_clearance", sa.Integer, nullable=False, default=1),
    sa.Column("status", sa.String(32), nullable=False, default="active"),
    # 租户配额 P7（2026-12-17）：个人每日配额覆盖（NULL=继承平台默认，0=不限制，>0=上限）
    # 与 orgs 的同名列同语义：只在「用户档」这一层覆盖，租户共享池是另一层。
    sa.Column("quota_messages_per_day", sa.Integer, nullable=True),
    sa.Column("quota_searches_per_day", sa.Integer, nullable=True),
    sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    # API Key 过期时间（NULL = 永久有效）。2026-10-14 补：之前 key 长期有效，
    # 泄露后攻击者永久可用，生产不可接受。
    sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
    # 轮换宽限期：rotate 时旧 key 不立即失效，而是保留到 prev_key_expires_at。
    # 解决"轮换瞬间，正在用旧 key 的客户端全部 401"的问题（2026-10-14 补）。
    sa.Column("prev_key_hash", sa.String(128), nullable=True),
    sa.Column("prev_key_expires_at", sa.DateTime(timezone=True), nullable=True),
)

sessions = sa.Table(
    "sessions", metadata,
    sa.Column("id", sa.String(64), primary_key=True),            # s_xxxx
    sa.Column("user_id", sa.String(64), sa.ForeignKey("users.id"), nullable=False, index=True),
    sa.Column("title", sa.String(256), nullable=False, default="新对话"),
    sa.Column("preferred_tier", sa.String(32), nullable=False, default="auto"),
    sa.Column("status", sa.String(32), nullable=False, default="active"),  # active / archived
    sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
)

messages = sa.Table(
    "messages", metadata,
    sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
    sa.Column("session_id", sa.String(64), sa.ForeignKey("sessions.id"), nullable=False, index=True),
    sa.Column("user_id", sa.String(64), sa.ForeignKey("users.id"), nullable=False, index=True),
    sa.Column("role", sa.String(16), nullable=False),            # user / assistant / system
    sa.Column("content", sa.Text, nullable=False, default=""),
    sa.Column("tier", sa.String(32), nullable=False, default=""),     # 产生这条回复的档位
    sa.Column("meta", sa.JSON, nullable=True),                        # badge / degradation / sources
    sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
)

# 在线闭环（2026-12-16）：用户对单条 assistant 消息的反馈（+1/-1）。
# 同一用户对同一消息只留一条（重复提交走 upsert），供 collect_badcases 回流回归集。
feedback = sa.Table(
    "feedback", metadata,
    sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
    sa.Column("message_id", sa.Integer, sa.ForeignKey("messages.id"), nullable=False, index=True),
    sa.Column("session_id", sa.String(64), nullable=False, index=True),
    sa.Column("user_id", sa.String(64), sa.ForeignKey("users.id"), nullable=False, index=True),
    sa.Column("rating", sa.SmallInteger, nullable=False),            # +1 有用 / -1 无用
    sa.Column("comment", sa.Text, nullable=True),
    sa.Column("reason_tag", sa.String(64), nullable=True),
    sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
)

files = sa.Table(
    "files", metadata,
    sa.Column("id", sa.String(64), primary_key=True),            # f_xxxx
    sa.Column("user_id", sa.String(64), sa.ForeignKey("users.id"), nullable=False, index=True),
    sa.Column("session_id", sa.String(64), sa.ForeignKey("sessions.id"), nullable=False, index=True),
    sa.Column("filename", sa.String(256), nullable=False),
    sa.Column("storage_path", sa.String(512), nullable=False),
    sa.Column("size", sa.Integer, nullable=False, default=0),
    sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
)

usage = sa.Table(
    "usage", metadata,
    sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
    sa.Column("user_id", sa.String(64), sa.ForeignKey("users.id"), nullable=False, index=True),
    sa.Column("session_id", sa.String(64), nullable=True),
    sa.Column("kind", sa.String(32), nullable=False),            # message / search / upload / token_input / token_output
    sa.Column("amount", sa.Integer, nullable=False, default=1),
    # P-4：成本核算用。token 记账时记下模型名，成本换算才能按模型区分单价。
    # 非 token 记账（message/search 等）留空。
    sa.Column("model", sa.String(64), nullable=True),
    # 租户配额 P7（2026-12-17）：这笔消耗归属哪个租户（组织）。
    # NULL = 个人工作区消耗（只计个人配额，不进任何组织共享池）。
    # 为什么在写入时记 org_id，而不是查询时按「当前组织成员」反推：
    #   ① 成员进出组织会改写历史归属（今天用爆的成员被移出组织，组织用量就凭空少了）；
    #   ② 同一人同时在多个组织，反推无法区分这笔调用是在哪个租户上下文里花的。
    #   写入时定性 = 账本不可篡改，租户池的消耗口径才有唯一解。
    sa.Column("org_id", sa.String(64), nullable=True),
    # D3-4：应用归属（应用 Key 发起的消耗记下 app_id；NULL=个人/租户非应用调用）
    sa.Column("app_id", sa.String(64), nullable=True),
    sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
)

# ---------------------------------------------------------------------------
# 异步任务（P3）
#
# 为什么单独建表而不是用 Celery 的 result backend：
#   backend 要么不配（查不到状态），要么配 Redis（查得到但不可查询、不持久）。
#   而"我上周跑的那份调研报告呢"是**产品需求**，必须是可查询的行。
#   状态机与结果都在这张表里，Celery 只负责"把活派出去"。
# ---------------------------------------------------------------------------
tasks = sa.Table(
    "tasks", metadata,
    sa.Column("id", sa.String(64), primary_key=True),            # t_xxxx
    sa.Column("user_id", sa.String(64), sa.ForeignKey("users.id"), nullable=False, index=True),
    sa.Column("session_id", sa.String(64), sa.ForeignKey("sessions.id"), nullable=False, index=True),
    sa.Column("celery_id", sa.String(64), nullable=False, default=""),
    sa.Column("status", sa.String(16), nullable=False, default="pending", index=True),
    # pending / running / success / failure / revoked / stalled
    sa.Column("tier", sa.String(32), nullable=False, default=""),
    sa.Column("model", sa.String(64), nullable=True),   # 任务选择的模型 id（空=按档位默认）
    # 租户配额 P7：任务派发时所在的租户（组织）。异步任务跨进程/跨线程执行，
    # ContextVar 不会跟着 Celery 消息走，必须把租户落在任务行上，worker 取出来重新绑定，
    # 否则 research 等长任务的消耗会漏出租户共享池。
    sa.Column("org_id", sa.String(64), nullable=True),
    # D3-4：应用归属（应用 Key 发起的异步任务跨进程保留 app_id，worker 里重绑上下文）
    sa.Column("app_id", sa.String(64), nullable=True),
    sa.Column("query", sa.Text, nullable=False, default=""),
    # 幂等键 = sha256(user|session|tier|归一化提问)。
    # 用户狂点按钮、前端断线重连都会重复提交，靠它把重复请求收敛到同一个任务。
    sa.Column("dedupe_key", sa.String(64), nullable=False, default="", index=True),
    sa.Column("result", sa.JSON, nullable=True),
    sa.Column("error", sa.Text, nullable=True),
    # P-1 预留：任务级 interrupt/resume 升级位。
    # 现在（会话恢复阶段）置空；P-3 落地 LangGraph interrupt() 时，
    # 把图当前 checkpoint_id 写进来，resume 时从它续跑 —— 不用改表、不用迁移。
    # 为什么放在 tasks 而不是 sessions：中断续跑是"任务"级概念，
    # 一个会话可能有多个任务（多次 research），各自的中断点独立。
    sa.Column("checkpoint_id", sa.String(64), nullable=True, default=None),
    # P-1 预留：中断时前端要展示"卡在哪、需要用户补什么"，把 interrupt payload
    # 存这里（JSON），resume 时原样回传。现在置空。
    sa.Column("interrupt_payload", sa.JSON, nullable=True),
    # ---- 任务级埋点（中台网关层 + 治理层的原始信号，2026-10-22 补）----
    # 为什么加这批字段：把「任务」从运行时概念升级为中台可治理对象——
    # 将来做配额、计费、路由、评估面板时，这些是任务维度的唯一数据源，不用回头补模型。
    # 与 usage 表分工：usage 按 user+维度聚合（"谁累计用了多少"），
    #                  tasks.token_* 按任务归集（"这一次任务花了多少"）。粒度不同，不冲突。
    sa.Column("token_input", sa.Integer, nullable=True),        # 本任务输入 token（成本换算分子）
    sa.Column("token_output", sa.Integer, nullable=True),       # 本任务输出 token
    sa.Column("token_cost", sa.Numeric(12, 6), nullable=True),  # 本任务成本：token 数 × 配置单价（API 层换算）
    sa.Column("tool_call_count", sa.Integer, nullable=False, default=0),  # 触发了几次工具调用
    sa.Column("phase_timings", sa.JSON, nullable=True),         # 各阶段耗时（秒）：{"orchestrate":..,"plan":..,"execute":..}
    sa.Column("interrupt_count", sa.Integer, nullable=False, default=0),  # 被 interrupt 了几次（人工介入）
    sa.Column("retry_count", sa.Integer, nullable=False, default=0),      # 重试/降级触发了几次
    sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
)

# 长期记忆（P-1 记忆底座）：用户级 + 组织级共享
# scope：user（跨会话的用户事实/偏好/情节）/ org（组织内共享事实）
# 设计要点：提取是异步的（复用 Celery），不阻塞主链路；注入时"无关请忽略"。
memories = sa.Table(
    "memories", metadata,
    sa.Column("id", sa.String(64), primary_key=True),           # m_xxxx
    sa.Column("scope", sa.String(16), nullable=False, default="user", index=True),  # user / org
    sa.Column("owner_id", sa.String(64), nullable=False, index=True),  # user_id 或 org_id
    sa.Column("kind", sa.String(32), nullable=False),            # fact / preference / episode
    sa.Column("content", sa.Text, nullable=False),               # 提炼后的原子事实
    sa.Column("source_session", sa.String(64), nullable=True),   # 溯源
    sa.Column("importance", sa.Integer, nullable=False, default=1),  # 1~5
    sa.Column("vec", sa.Text, nullable=True),                    # dense 向量（JSON 序列化，语义检索用）
    sa.Column("sparse_vec", sa.Text, nullable=True),             # sparse 词项权重（JSON 序列化，关键词检索用，M3）
    sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=True),  # 事件发生时间（M3 时间推理用，≠created_at）
    sa.Column("reflected_at", sa.DateTime(timezone=True), nullable=True),  # episode 被 reflection 提炼的时间（NULL=未反思，M2 用）
    # 企业权限 P2：org 级记忆的「所属部门」（NULL=全组织可见；非空=仅该部门可见）
    sa.Column("dept_id", sa.String(64), nullable=True),
    sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
)

# 记忆提取的幂等键：记录每个会话已提炼到哪条消息，避免重复/并发重复提炼
memory_extracts = sa.Table(
    "memory_extracts", metadata,
    sa.Column("session_id", sa.String(64), primary_key=True),
    sa.Column("last_message_id", sa.Integer, nullable=False, default=0),
    sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
)

# 实体（M4 图检索起步）：从记忆里抽出的实体（人名/项目/工具/技术名词）。
# 同 owner 同 name 唯一（upsert 去重），用于「实体查询 + 检索加分」。
entities = sa.Table(
    "entities", metadata,
    sa.Column("id", sa.String(64), primary_key=True),           # e_xxxx
    sa.Column("owner_id", sa.String(64), nullable=False, index=True),
    sa.Column("name", sa.String(128), nullable=False),           # 实体名
    sa.Column("etype", sa.String(32), nullable=False, default="tech"),  # person/project/tool/tech/company
    sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    sa.UniqueConstraint("owner_id", "name", name="uq_entity_owner_name"),
)

# 记忆 ↔ 实体 多对多关联（M4 实体链接）。
memory_entities = sa.Table(
    "memory_entities", metadata,
    sa.Column("memory_id", sa.String(64), nullable=False, index=True),
    sa.Column("entity_id", sa.String(64), nullable=False),
    sa.PrimaryKeyConstraint("memory_id", "entity_id", name="pk_memory_entity"),
)

# 审计日志（P-4）：关键操作留痕，中台"可运营"的合规底线。
# 记录谁在什么时候做了什么（动作 + 对象 + 结果），支持事后追查。
audit = sa.Table(
    "audit", metadata,
    sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
    sa.Column("user_id", sa.String(64), sa.ForeignKey("users.id"), nullable=False, index=True),
    sa.Column("action", sa.String(64), nullable=False),           # user_create / task_cancel / memory_delete ...
    sa.Column("target", sa.String(128), nullable=True),           # 操作对象 id（session_id/task_id/memory_id）
    sa.Column("detail", sa.Text, nullable=True),                  # 补充上下文（JSON 字符串）
    sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
)

# ---------------------------------------------------------------------------
# 多租户（P-6）：组织 + 成员。
#
# 设计决策（叠加式，而非全量 org_id 隔离）：
#   现有 7 张业务表（sessions/messages/files/usage/tasks/memories/audit）都按
#   user_id 做个人私有隔离，这是**正确且测试覆盖**的。多租户不推倒它们，
#   而是在其上叠加"组织 = 成员的集合"这一层关系：
#     - 个人数据保持私有（一个用户换个组织不改变他私有的会话）
#     - 组织能力靠"显式共享"叠加（组织级记忆 scope=org、组织级用量聚合）
#   为什么不做"所有表加 org_id 全量隔离"：那是"团队空间"产品形态，
#   会和"个人私有"混用，既破坏现有语义，又牵动 46 处 user_id 改动、回归风险极高。
#   叠加式是很多现代 SaaS 的真实做法（个人空间 + 团队空间并存）。
# ---------------------------------------------------------------------------
orgs = sa.Table(
    "orgs", metadata,
    sa.Column("id", sa.String(64), primary_key=True),             # o_xxxx
    sa.Column("name", sa.String(128), nullable=False),
    sa.Column("owner_id", sa.String(64), sa.ForeignKey("users.id"), nullable=False, index=True),
    # 租户配额 P7（2026-12-17）：组织级每日共享池上限。
    # NULL = 继承平台默认（settings.org_quota_*_per_day）；0 = 不限制；>0 = 上限。
    # 与「个人每日配额」是两层独立限制（都命中才算超）：成员在租户上下文里的
    # 每次调用同时消耗「自己的个人额度」和「组织的共享池」。
    sa.Column("quota_messages_per_day", sa.Integer, nullable=True),
    sa.Column("quota_searches_per_day", sa.Integer, nullable=True),
    sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
)

org_members = sa.Table(
    "org_members", metadata,
    sa.Column("org_id", sa.String(64), sa.ForeignKey("orgs.id"), primary_key=True),
    sa.Column("user_id", sa.String(64), sa.ForeignKey("users.id"), primary_key=True),
    # owner（创建者，唯一）/ admin（可管成员）/ member（普通成员）
    sa.Column("role", sa.String(16), nullable=False, default="member"),
    sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
)


# ---------------------------------------------------------------------------
# 接入方 · 应用（D3-4，2026-12-16）
#
# 为什么要有 apps：中台的接入单位是**应用**（财务系统 / 工单机器人 / 报表服务），
# 不是"某个人"。只有 user 没有 app 时，答不了「财务系统用的哪个 Key、这个月调了
# 多少、花了多少」。app 凭证是独立的 Key（mj_app_ 前缀），解析后以 owner 用户身份
# 访问其工作区，但归属 / scope / 配额 / 用量 / 成本都额外按 app 维度记账。
#   apps     应用（名称、owner、可选归属组织、scope 白名单、启停、应用级每日配额）
#   app_keys 应用凭证（可多把，带 label / 过期 / 宽限期轮换 / 吊销 / 最后使用时间）
# 配额语义：应用 Key 请求只看「应用配额」（+ 所属组织共享池，若绑定组织），
# 不再受 owner 个人配额限制；个人配额只统计个人 Key 的消耗（usage.app_id IS NULL）。
# ---------------------------------------------------------------------------
apps = sa.Table(
    "apps", metadata,
    sa.Column("id", sa.String(64), primary_key=True),              # a_xxxx
    sa.Column("name", sa.String(128), nullable=False),
    sa.Column("description", sa.String(256), nullable=False, default=""),
    sa.Column("owner_id", sa.String(64), sa.ForeignKey("users.id"), nullable=False, index=True),
    # 所属组织（可选）：为空 = 个人应用；非空 = 租户应用（请求自动带该租户上下文，计组织共享池）
    sa.Column("org_id", sa.String(64), nullable=True, index=True),
    # scope 白名单（逗号分隔，目录见 src/identity/app_scope.py），最小权限默认 chat,files,usage
    sa.Column("scopes", sa.String(128), nullable=False, default="chat,files,usage"),
    sa.Column("status", sa.String(16), nullable=False, default="active"),  # active / disabled
    # 应用级每日配额（NULL=继承平台默认 MJ_APP_QUOTA_*；0=不限制；>0=上限）
    sa.Column("quota_messages_per_day", sa.Integer, nullable=True),
    sa.Column("quota_searches_per_day", sa.Integer, nullable=True),
    # D5-6 成本中心：月度预算（UTC 自然月；NULL=不设预算；budget_action: alert/downgrade/block）
    sa.Column("budget_cny", sa.Float, nullable=True),
    sa.Column("budget_tokens", sa.Integer, nullable=True),
    sa.Column("budget_action", sa.String(16), nullable=False, default="alert"),
    sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
)

app_keys = sa.Table(
    "app_keys", metadata,
    sa.Column("id", sa.String(64), primary_key=True),              # ak_xxxx
    sa.Column("app_id", sa.String(64), sa.ForeignKey("apps.id"), nullable=False, index=True),
    sa.Column("label", sa.String(64), nullable=False, default=""),  # 人眼标识：生产环境 / 财务系统主 Key
    sa.Column("key_hash", sa.String(128), nullable=False, unique=True),
    sa.Column("key_prefix", sa.String(32), nullable=False),         # 仅展示用（mj_app_ + 6 位）
    sa.Column("status", sa.String(16), nullable=False, default="active"),  # active / revoked
    sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
    # 轮换宽限期（与用户 Key 同一套语义：旧 Key 挪到 prev_key_hash 限时失效）
    sa.Column("prev_key_hash", sa.String(128), nullable=True),
    sa.Column("prev_key_expires_at", sa.DateTime(timezone=True), nullable=True),
    sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
    sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
)


# ---------------------------------------------------------------------------
# 企业权限 P1：组织树 + 用户关系 + 文档元数据（2026-11-29）
#
# 为什么不用「角色字符串」判权限：企业里「同角色不同部门」权限不同，必须把
# 租户/部门/角色/密级四维落到数据里，检索和工具层才能「每次请求独立证明」，
# 而不是「信 Agent 自称是经理」。
#   departments     组织树（parent_id + path 物化路径，子树判定用前缀比较）
#   user_relations  ReBAC 关系（reports_to，支撑「上级看下级」）
#   documents       文档元数据（dept_id/secret_level/owner_id，AC 前置过滤依据）
# ---------------------------------------------------------------------------
departments = sa.Table(
    "departments", metadata,
    sa.Column("id", sa.String(64), primary_key=True),             # d_xxxx
    sa.Column("org_id", sa.String(64), sa.ForeignKey("orgs.id"), nullable=False, index=True),
    sa.Column("parent_id", sa.String(64), nullable=True),          # NULL = 根部门
    sa.Column("name", sa.String(128), nullable=False, default=""),
    # 物化路径 /d_root/d_dev/d_ai/ ：判断「是否子树」只需前缀比较，避免递归查询
    sa.Column("path", sa.String(512), nullable=False, default=""),
    # D5-6 成本中心：部门月度预算（UTC 自然月；NULL=不设预算；budget_action: alert/downgrade/block）
    sa.Column("budget_cny", sa.Float, nullable=True),
    sa.Column("budget_tokens", sa.Integer, nullable=True),
    sa.Column("budget_action", sa.String(16), nullable=False, default="alert"),
    sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
)

user_relations = sa.Table(
    "user_relations", metadata,
    sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
    sa.Column("subject_id", sa.String(64), nullable=False, index=True),   # 主体（用户）
    sa.Column("relation", sa.String(32), nullable=False),                  # reports_to / member_of
    sa.Column("object_id", sa.String(64), nullable=False, index=True),     # 客体（上级/部门）
    sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
)

documents = sa.Table(
    "documents", metadata,
    sa.Column("id", sa.String(64), primary_key=True),              # doc_xxxx
    sa.Column("org_id", sa.String(64), nullable=False, index=True),
    sa.Column("dept_id", sa.String(64), nullable=True, index=True),
    # 密级 1-3：1=公开 2=部门内 3=机密（员工/经理/HR 可见上限不同）
    sa.Column("secret_level", sa.Integer, nullable=False, default=1),
    sa.Column("owner_id", sa.String(64), nullable=True, index=True),
    sa.Column("title", sa.String(256), nullable=False, default=""),
    sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
)

# 权限审计（P3）：每次鉴权决策落一条，回答「谁、对什么资源、什么动作、允许还是拒绝、依据」。
# 出事能查、合规能举证——这是「企业级」和「demo」的关键区别之一。
audit_logs = sa.Table(
    "audit_logs", metadata,
    sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
    sa.Column("org_id", sa.String(64), nullable=True, index=True),
    sa.Column("user_id", sa.String(64), nullable=False, index=True),
    sa.Column("role", sa.String(32), nullable=False, default=""),
    sa.Column("action", sa.String(32), nullable=False),                    # tool_call / view_doc / search
    sa.Column("resource_type", sa.String(32), nullable=False, default=""),  # tool / document / memory
    sa.Column("resource_id", sa.String(128), nullable=False, default=""),
    sa.Column("decision", sa.String(8), nullable=False),                    # allow / deny
    sa.Column("reason", sa.String(256), nullable=False, default=""),
    sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
)

# ---------------------------------------------------------------------------
# Prompt 资产与发布（D1-2，2026-12-16）
#
# 为什么单独建表而不是继续当模块常量：
#   Prompt 改一个词就影响全量回答 —— 配置化 + 版本化 + 灰度 + 回滚，才让「改提示词」
#   从「发版冒险」变成可灰度、可回滚、可审计的发布动作。
# 版本内容**不可变**（只增不改）；状态机（应用层校验，SQLite/PG 语法一致）：
#   draft      草稿：线上不可见，可灰度 / 可发布
#   canary     灰度：按 rollout_pct（1~99）对确定性分桶（按 user_id）的用户生效，每 key 至多 1 条
#   production 生产：全量生效，每 key 至多 1 条（发布/回滚只改这一行的归属）
#   archived   历史：被替换下来的版本，仍可查、可重新 promote 实现回滚
# ---------------------------------------------------------------------------
prompt_versions = sa.Table(
    "prompt_versions", metadata,
    sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
    sa.Column("key", sa.String(64), nullable=False, index=True),          # system.base / tier.auto ...
    sa.Column("version", sa.Integer, nullable=False),                     # 每 key 从 1 递增
    sa.Column("content", sa.Text, nullable=False),
    sa.Column("note", sa.String(256), nullable=False, default=""),        # 变更说明（changelog）
    sa.Column("state", sa.String(16), nullable=False, default="draft", index=True),
    sa.Column("rollout_pct", sa.Integer, nullable=False, default=0),      # canary 流量百分比 1~99；production=100
    sa.Column("created_by", sa.String(64), nullable=True),
    sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    sa.UniqueConstraint("key", "version", name="uq_prompt_key_version"),
)


# ---------------------------------------------------------------------------
# 引擎
# ---------------------------------------------------------------------------
_engine: Engine | None = None
# 必须是可重入锁：init_db() 持锁后还会调用 get_engine()，
# 而 get_engine() 内部也要拿同一把锁。用普通 Lock 会直接死锁
# （实测现象：init_db() 永久卡住，进程被杀，无任何报错）。
_init_lock = threading.RLock()
_initialized = False


def _ensure_parent_dir(url: str) -> None:
    """SQLite 路径的父目录要先建出来，否则 connect 会报 unable to open database file。"""
    if not url.startswith("sqlite"):
        return
    # sqlite:///relative/path.db 或 sqlite:////abs/path.db
    path = url.split("///", 1)[-1]
    if not path or path == ":memory:":
        return
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)


def get_engine() -> Engine:
    global _engine
    if _engine is None:
        with _init_lock:
            if _engine is None:
                _ensure_parent_dir(settings.db_url)
                kwargs: Dict[str, Any] = {"echo": settings.db_echo, "future": True}
                if settings.is_postgres:
                    kwargs.update({"pool_pre_ping": True, "pool_size": 5, "max_overflow": 10})
                else:
                    # SQLite 在多线程下需要关闭同线程检查（FastAPI 线程池会跨线程复用连接）
                    kwargs.update({"connect_args": {"check_same_thread": False}})
                _engine = create_engine(settings.db_url, **kwargs)
    return _engine


def init_db() -> None:
    """建表（幂等）。生产建议后续换 Alembic 做版本化迁移。"""
    global _initialized
    with _init_lock:
        if _initialized:
            return
        _ensure_parent_dir(settings.db_url)
        metadata.create_all(get_engine())
        _migrate_add_column_if_missing()
        # Prompt 资产种子（D1-2，幂等）：prompt_versions 为空时把内置默认写入
        # version=1 production（建表已由 create_all 完成）。失败不阻断启动 ——
        # 解析侧对空表/异常有内置默认兜底。
        try:
            from src.prompts import store as _prompt_store
            _prompt_store.seed_builtin_prompts()
        except Exception:          # noqa: BLE001 种子失败不影响建表与启动
            pass
        _initialized = True


def _migrate_add_column_if_missing() -> None:
    """轻量迁移：给旧库的已有表补新增列（create_all 不会 ALTER 已存在的表）。

    只做"列缺失则 ADD COLUMN"这一件事，不引入 Alembic 全套。SQLite / Postgres
    都支持 `ALTER TABLE ... ADD COLUMN`，且新增列为 nullable，无需回填。

    2026-10-22 改造：从"只补 users 表"泛化为"多表各自补缺列"。
    之前写死 `PRAGMA table_info(users)`，给 tasks 表加埋点字段就得复制一份函数。
    现在收敛成一张 `表名 -> {列名: DDL 类型}` 的映射，加新表/新列只改这一张表。
    """
    # 表 -> {缺失列: DDL 类型}。类型与上方 sa.Table 定义保持一致。
    _columns_by_table = {
        "users": {
            "expires_at": "TIMESTAMP",
            "prev_key_hash": "VARCHAR(128)",
            "prev_key_expires_at": "TIMESTAMP",
            # 企业权限 P1（2026-11-29）：所属部门 + 密级上限
            "dept_id": "VARCHAR(64)",
            "secret_clearance": "INTEGER NOT NULL DEFAULT 1",
            # 租户配额 P7（2026-12-17）：个人每日配额覆盖（NULL=继承平台默认）
            "quota_messages_per_day": "INTEGER",
            "quota_searches_per_day": "INTEGER",
        },
        "orgs": {
            # 租户配额 P7：组织级每日共享池上限（NULL=继承平台默认；0=不限制）
            "quota_messages_per_day": "INTEGER",
            "quota_searches_per_day": "INTEGER",
        },
        "tasks": {
            # P-3 断点续跑预留字段（10 月版本新增，旧库升级必须补上，否则 resume 失效）
            "checkpoint_id": "VARCHAR(64)",
            "interrupt_payload": "JSON",
            # 租户配额 P7：任务所属租户（异步任务跨进程执行时重启租户上下文用）
            "org_id": "VARCHAR(64)",
            # D3-4：任务所属应用
            "app_id": "VARCHAR(64)",
            # 模型选择（2026-12-16）：异步任务也需要记住用户选的模型，重试时不能丢
            "model": "VARCHAR(64)",
            # 任务级埋点（2026-10-22 补）。token_* 与 phase_timings 为 nullable，
            # 三个计数列 NOT NULL DEFAULT 0 —— SQLite 的 ADD COLUMN 要求
            # 非空列必须带默认值，否则报错，故显式带 DEFAULT 0。
            "token_input": "INTEGER",
            "token_output": "INTEGER",
            "token_cost": "NUMERIC(12,6)",
            "tool_call_count": "INTEGER NOT NULL DEFAULT 0",
            "phase_timings": "JSON",
            "interrupt_count": "INTEGER NOT NULL DEFAULT 0",
            "retry_count": "INTEGER NOT NULL DEFAULT 0",
        },
        "usage": {
            # P-4 成本核算：token 记账要记模型名，成本换算才能按模型区分单价。
            # 🔴 2026-12-11 修复：代码给 usage 加了 model 列，但本迁移映射漏了这张表 →
            #    旧库升级后 INSERT 报 "table usage has no column named model"（接口 500）。
            "model": "VARCHAR(64)",
            # 租户配额 P7：消耗归属租户（组织）；NULL = 个人工作区消耗
            "org_id": "VARCHAR(64)",
            # D3-4：消耗归属应用（应用 Key 发起）；NULL = 个人/租户非应用调用
            "app_id": "VARCHAR(64)",
        },
        "memories": {
            # 记忆向量化（2026-11-03 补）：dense 向量（JSON）+ sparse 词项权重 + 事件发生时间 + reflection 标记
            "vec": "TEXT",
            "sparse_vec": "TEXT",
            "occurred_at": "TIMESTAMP",
            "reflected_at": "TIMESTAMP",
            # 企业权限 P2（2026-11-29）：org 级记忆的部门归属
            "dept_id": "VARCHAR(64)",
        },
        "departments": {
            # D5-6 成本中心：部门月度预算（NULL=不设预算；action: alert/downgrade/block）
            "budget_cny": "FLOAT",
            "budget_tokens": "INTEGER",
            "budget_action": "VARCHAR(16) NOT NULL DEFAULT 'alert'",
        },
        "apps": {
            # D5-6 成本中心：应用月度预算
            "budget_cny": "FLOAT",
            "budget_tokens": "INTEGER",
            "budget_action": "VARCHAR(16) NOT NULL DEFAULT 'alert'",
        },
    }

    eng = get_engine()

    def _existing_cols(table: str) -> set:
        """读某表当前列名集合；方言不同用不同 SQL。探测失败返回空集（跳过，不阻断）。"""
        try:
            with eng.connect() as conn:
                if eng.dialect.name == "sqlite":
                    rows = conn.execute(sa.text(f"PRAGMA table_info({table})")).fetchall()
                    return {row[1] for row in rows}
                rows = conn.execute(sa.text(
                    "SELECT column_name FROM information_schema.columns "
                    f"WHERE table_name='{table}'")).fetchall()
                return {row[0] for row in rows}
        except Exception:
            return set()  # 探测失败不阻断启动，避免迁移本身成为单点

    for table, columns in _columns_by_table.items():
        existing = _existing_cols(table)
        if not existing:
            continue  # 表不存在（create_all 会建全量），无需补列
        for col, ddl_type in columns.items():
            if col not in existing:
                with eng.begin() as conn:
                    conn.execute(sa.text(f"ALTER TABLE {table} ADD COLUMN {col} {ddl_type}"))


def execute(stmt) -> CursorResult:
    with get_engine().begin() as conn:
        return conn.execute(stmt)


def fetch_all(stmt) -> List[Dict[str, Any]]:
    with get_engine().begin() as conn:
        rows = conn.execute(stmt).mappings().all()
    return [dict(r) for r in rows]


def fetch_one(stmt) -> Dict[str, Any] | None:
    with get_engine().begin() as conn:
        row = conn.execute(stmt).mappings().first()
    return dict(row) if row else None


def in_transaction(fn):
    """
    在一个事务里执行若干写操作。

    为什么需要它：创建会话 + 写入首条系统消息这类"要么都成要么都不成"的操作，
    不能分成两次自动提交，否则中间失败会留下孤儿会话。
    """
    with get_engine().begin() as conn:
        return fn(conn)
