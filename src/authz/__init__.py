# -*- coding: utf-8 -*-
"""企业权限（P1）：ABAC 判定 + ReBAC 判定原语。"""
from src.authz.authorizer import (ROLE_CLEARANCE, can_access, can_view_with_rebac,
                                  clearance_of, is_manager_of)

__all__ = ["ROLE_CLEARANCE", "can_access", "can_view_with_rebac",
           "clearance_of", "is_manager_of"]
