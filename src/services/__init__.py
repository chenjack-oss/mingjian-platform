# -*- coding: utf-8 -*-
"""服务层（application layer，三笔债之一：API 不再直连仓储）。

分层约定（`tests/test_service_layer.py` 用 AST/守卫钉住）：
  - **API 层** `src/api/server.py`：只做 HTTP 关心的事 —— 鉴权依赖、Pydantic 出入参、
    状态码/响应序列化；**不再直接写业务规则，也不再直连 repo**（存量 repo 调用只降不升）。
  - **服务层** `src/services/`：业务规则 / 校验 / 审计 / 事务边界，抛 `ServiceError`
    子类（`NotFoundError` / `BadRequestError` / `ForbiddenError` / `ConflictError`），
    由 API 层注册的异常处理器统一映射成 HTTP 响应；**不 import fastapi**（可脱离 HTTP 单测）。
  - **仓储层** `src/db/repo.py`：唯一数据访问入口。

已迁移域：
  - `users_service`：用户创建 / 列表 / Key 轮换 / 字段更新（含最后管理员保护 + 审计）
  - `apps_service`：接入方应用 CRUD / Key 生命周期（签发·轮换·吊销）/ 用量成本视图 / 配额与预算字段
  - `orgs_service`：组织 CRUD / 成员与角色（owner 保护）/ 租户配额读写 / 部门树（物化路径 CRUD + 成员归部门）/ 组织预算视图（含审计）
  - `sessions_service`：会话 CRUD 与归属校验 / 消息重放（重新生成·编辑重问，先校验后截断）/ 反馈 submit·list
  - `files_service`：上传文件（会话归属 / 大小上限 413 / basename 防穿越 / 落盘 / upload 用量）/ 列表 / 下载定位（越权统一 404、磁盘丢失 410）
  - `usage_service`：用量摘要（/v1/me）/ 用量+配额快照（/v1/usage）/ 按模型成本核算（/v1/cost，未配单价 cost=null）
  - `memories_service`：长期记忆列表（scope/limit 收敛）与删除（仅 owner + 审计）
  - `audit_service`：审计日志查询（管理员 all=1 才可查全量）/ 内容闸门拦截审计（只读）
  - `tasks_service`：任务异常映射（不存在/越权统一 404）/ 重跑·续跑·取消状态冲突 409 / task_cancel·task_resume 审计
  - `data_service`：会话/文件删除联动清理（库内级联 + 磁盘 + 审计）/ 个人数据导出 / 一键清空
公共层：
  - `errors`（领域异常）、`audit`（管理员/用户审计统一出口）、`common`（序列化 + 脱敏视图）、
    `validation`（预算与配额字段校验，API 与服务共用）
"""
