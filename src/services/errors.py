# -*- coding: utf-8 -*-
"""服务层领域异常（不依赖 FastAPI/Starlette）。

服务层只管抛业务异常；HTTP 状态码映射由 API 层 `ServiceError` 异常处理器统一完成，
避免「每个路由自己 try/except 再拼一遍 HTTPException」的重复。
"""
from __future__ import annotations

from typing import Dict, Optional


class ServiceError(Exception):
    """业务异常基类（默认 400）。detail 直接作为响应 JSON 的 detail。"""
    status_code: int = 400

    def __init__(self, detail: str, headers: Optional[Dict[str, str]] = None):
        super().__init__(detail)
        self.detail = detail
        self.headers = headers or {}


class BadRequestError(ServiceError):
    status_code = 400


class ForbiddenError(ServiceError):
    status_code = 403


class NotFoundError(ServiceError):
    status_code = 404


class ConflictError(ServiceError):
    status_code = 409


class GoneError(ServiceError):
    """资源记录存在但底层实体已丢失（如文件记录在、磁盘文件没了）。"""
    status_code = 410


class PayloadTooLargeError(ServiceError):
    """请求体 / 上传文件超过大小上限。"""
    status_code = 413
