# -*- coding: utf-8 -*-
"""企业权限 P1 验证：ABAC（owner/公开/同部门+密级/HR跨部门）+ ReBAC（上级看下级）。

核心断言原则：**越权必须被拒**——不光测「有权能看」，更要测「无权看不到」。
"""
import pytest


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    db_file = tmp_path / "test_authz_p1.db"
    monkeypatch.setenv("MJ_DB_URL", f"sqlite:///{db_file}")
    from src import config as _cfg
    monkeypatch.setattr(_cfg.settings, "db_url", f"sqlite:///{db_file}")
    from src.db import engine as dbeng
    dbeng._engine = None
    dbeng._initialized = False
    dbeng.init_db()
    yield
    dbeng._engine = None
    dbeng._initialized = False


def _user(uid, role="employee", dept="d_ai"):
    return {"id": uid, "role": role, "dept_id": dept, "secret_clearance": None}


def _doc(owner, dept, level):
    return {"owner_id": owner, "dept_id": dept, "secret_level": level}


# ---------------------------------------------------------------------------
# ABAC
# ---------------------------------------------------------------------------

def test_owner可看自己的机密文档():
    from src.authz import can_access
    assert can_access(_user("u1"), _doc("u1", "d_ai", 3))


def test_公开文档任何人可看():
    from src.authz import can_access
    assert can_access(_user("u2", dept="d_hr"), _doc("u1", "d_ai", 1))


def test_同部门密级达标可看_超上限被拒():
    from src.authz import can_access
    emp = _user("u2", "employee", "d_ai")
    assert can_access(emp, _doc("u1", "d_ai", 2))       # 部门内 2 级 OK
    assert not can_access(emp, _doc("u1", "d_ai", 3))   # 机密 3 超员工上限 → 拒


def test_跨部门被拒():
    from src.authz import can_access
    assert not can_access(_user("u2", "employee", "d_hr"), _doc("u1", "d_ai", 2))


def test_经理可看本部门机密():
    from src.authz import can_access
    assert can_access(_user("m1", "manager", "d_ai"), _doc("u1", "d_ai", 3))


def test_HR跨部门可看():
    from src.authz import can_access
    assert can_access(_user("h1", "hr", "d_hr"), _doc("u1", "d_ai", 3))


def test_员工看HR机密被拒():
    from src.authz import can_access
    assert not can_access(_user("u1", "employee", "d_ai"), _doc("h1", "d_hr", 3))


def test_空用户或空文档一律拒():
    from src.authz import can_access
    assert not can_access(None, _doc("u1", "d_ai", 1))
    assert not can_access(_user("u1"), None)


# ---------------------------------------------------------------------------
# ReBAC（上级看下级）
# ---------------------------------------------------------------------------

def test_ReBAC_直接上级():
    from src.db import engine as db
    from src.db.engine import user_relations as ur
    from src.authz import is_manager_of
    db.execute(ur.insert().values(subject_id="lisi", relation="reports_to", object_id="zhangsan"))
    assert is_manager_of("zhangsan", "lisi")
    assert not is_manager_of("lisi", "zhangsan")       # 反向不是


def test_ReBAC_多跳上级():
    from src.db import engine as db
    from src.db.engine import user_relations as ur
    from src.authz import is_manager_of
    db.execute(ur.insert().values(subject_id="emp", relation="reports_to", object_id="mgr"))
    db.execute(ur.insert().values(subject_id="mgr", relation="reports_to", object_id="dir"))
    assert is_manager_of("dir", "emp")                 # 总监 = 员工 2 跳上级
    assert not is_manager_of("mgr", "dir")             # 经理不是总监上级


def test_ReBAC_环不死循环():
    from src.db import engine as db
    from src.db.engine import user_relations as ur
    from src.authz import is_manager_of
    db.execute(ur.insert().values(subject_id="a", relation="reports_to", object_id="b"))
    db.execute(ur.insert().values(subject_id="b", relation="reports_to", object_id="a"))
    assert is_manager_of("x", "a") is False            # depth 上限防死循环


def test_ReBAC_上级看下级文档_无关人被拒():
    from src.db import engine as db
    from src.db.engine import user_relations as ur
    from src.authz import can_view_with_rebac
    db.execute(ur.insert().values(subject_id="lisi", relation="reports_to", object_id="zhangsan"))
    doc = _doc("lisi", "d_ai", 3)
    assert can_view_with_rebac(_user("zhangsan", "manager", "d_ai"), doc)     # 上级可看
    assert not can_view_with_rebac(_user("wangwu", "employee", "d_ai"), doc)  # 无关员工拒


def test_ReBAC_上级密级不够仍拒():
    from src.db import engine as db
    from src.db.engine import user_relations as ur
    from src.authz import can_view_with_rebac
    db.execute(ur.insert().values(subject_id="lisi", relation="reports_to", object_id="zhangsan"))
    # 上级但显式密级只有 2，看不了别的部门的 3 级文档
    boss = {"id": "zhangsan", "role": "manager", "dept_id": "d_ai", "secret_clearance": 2}
    assert not can_view_with_rebac(boss, _doc("lisi", "d_hr", 3))
