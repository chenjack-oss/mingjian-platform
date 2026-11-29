# -*- coding: utf-8 -*-
"""企业权限（P1）：ABAC 判定 + ReBAC 判定原语。"""
from src.authz import audit
from src.authz.authorizer import (ROLE_CLEARANCE, can_access, can_view_with_rebac,
                                  clearance_of, is_manager_of)
from src.authz.gateway import (TOOL_ROLE_ALLOW, check_tool_permission,
                               wrap_tools_with_authz)

__all__ = ["ROLE_CLEARANCE", "TOOL_ROLE_ALLOW", "audit", "can_access",
           "can_view_with_rebac", "check_tool_permission", "clearance_of",
           "is_manager_of", "wrap_tools_with_authz"]
