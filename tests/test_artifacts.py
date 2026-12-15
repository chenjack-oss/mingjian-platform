# -*- coding: utf-8 -*-
"""文件交付链路单测：写文档提示词 / 产物收集 / 下载接口 / 流式通道产物透传。

修的就是「auto 模式用户要 md 文件，却只拿到 md 文本」这一组问题：
  1. 提示词和 write_document 描述都没把「md 文件」列为触发词 → 模型只在聊天里贴 Markdown；
  2. 流式通道在 ctx.reset() 之后才收集产物 → 目录落到 anonymous/default，artifacts 恒为空；
  3. 前端不渲染 artifacts，也没有产物下载接口 → 就算写了文件用户也拿不到。
"""
import asyncio
import os
import time

import pytest


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    db_file = tmp_path / "test_artifacts.db"
    storage = tmp_path / "files"
    monkeypatch.setenv("MJ_DB_URL", f"sqlite:///{db_file}")
    monkeypatch.setenv("MJ_STORAGE_ROOT", str(storage))
    from src import config as _cfg
    monkeypatch.setattr(_cfg.settings, "db_url", f"sqlite:///{db_file}")
    monkeypatch.setattr(_cfg.settings, "storage_root", str(storage))
    monkeypatch.setattr(_cfg.settings, "cache_enabled", False)
    monkeypatch.setattr(_cfg.settings, "allow_anonymous", False)
    monkeypatch.setattr(_cfg.settings, "admin_token", "adm-token")
    from src.db import engine as dbeng
    dbeng._engine = None
    dbeng._initialized = False
    dbeng.init_db()
    yield
    dbeng._engine = None
    dbeng._initialized = False


def _seed():
    from src.db import repo
    a = repo.create_user("alice")
    b = repo.create_user("bob")
    sid = repo.create_session(a["user"]["id"], "t")["id"]
    return a, b, sid


def _write_artifact(uid, sid, filename="report.md", content="正文"):
    from src import context
    from src.capabilities.files import write_document
    with context.bind(user_id=uid, session_id=sid):
        return write_document.func(filename, "测试标题", content)


# ---------------------------------------------------------------------------
# 1) 提示词 / 工具描述必须把「md 文件」列为文件交付触发条件
# ---------------------------------------------------------------------------
def test_system_prompt_has_file_delivery_rules():
    from src.agent.core import BASE_SYSTEM_PROMPT, TIER_GUIDANCE
    assert "write_document" in BASE_SYSTEM_PROMPT
    assert "md 文件" in BASE_SYSTEM_PROMPT
    assert "只在聊天里贴" in BASE_SYSTEM_PROMPT
    # 要区分「md 文件」和「md 格式回答」—— 后者不该建文件
    assert "格式回答" in BASE_SYSTEM_PROMPT
    assert "write_document" in TIER_GUIDANCE["auto"]
    assert "md 文件" in TIER_GUIDANCE["auto"]


def test_write_document_description_has_file_triggers():
    from src.capabilities.files import write_document
    desc = write_document.description or ""
    assert "md 文件" in desc
    assert "不算交付文件" in desc
    assert "用 Markdown" in desc


# ---------------------------------------------------------------------------
# 2) 产物收集：排除上传文件、不返回服务器绝对路径、忽略过期文件
# ---------------------------------------------------------------------------
def test_collect_artifacts_excludes_uploaded_and_path():
    from src import context
    from src.identity.namespace import storage_dir
    from src.routing import executor
    from src.config import settings

    a, _, sid = _seed()
    uid = a["user"]["id"]
    out = _write_artifact(uid, sid, "产物.md", "正文")
    assert out["filename"] == "产物.md"

    d = storage_dir(settings.storage_root, uid, sid)
    os.makedirs(d, exist_ok=True)
    # 模拟上传文件：f_<16hex>_<name>
    import pathlib
    room = pathlib.Path(d)
    (room / "f_0123456789abcdef_up.md").write_text("上传的", encoding="utf-8")
    old = room / "old.md"
    old.write_text("旧文件", encoding="utf-8")
    past = time.time() - 3600
    os.utime(old, (past, past))

    with context.bind(user_id=uid, session_id=sid):
        arts = executor._collect_artifacts()
    names = [x["name"] for x in arts]
    assert names == ["产物.md"]
    assert "path" not in arts[0], "服务器绝对路径不能进 API/meta/trace"
    assert set(arts[0]) == {"name", "size"}


# ---------------------------------------------------------------------------
# 3) 下载接口：会话归属 + 防路径穿越 + 禁止上传文件冒名
# ---------------------------------------------------------------------------
def test_artifact_download_flow_and_acl():
    from fastapi.testclient import TestClient
    from src.api.server import app

    from src.db import repo
    a, b, sid = _seed()
    uid = a["user"]["id"]
    _write_artifact(uid, sid, "report.md", "正文内容")
    sid_b = repo.create_session(b["user"]["id"], "t")["id"]
    _write_artifact(b["user"]["id"], sid_b, "other.md", "别人的")

    from src.config import settings
    from src.identity.namespace import storage_dir
    import pathlib
    d = pathlib.Path(storage_dir(settings.storage_root, uid, sid))
    (d / "f_0123456789abcdef_up.md").write_text("上传的", encoding="utf-8")

    with TestClient(app) as client:
        h_a = {"X-API-Key": a["api_key"]}
        h_b = {"X-API-Key": b["api_key"]}

        # 未登录
        assert client.get(f"/v1/sessions/{sid}/artifacts/report.md").status_code == 401
        # 本人下载成功
        r = client.get(f"/v1/sessions/{sid}/artifacts/report.md", headers=h_a)
        assert r.status_code == 200
        assert "测试标题" in r.text and "正文内容" in r.text
        assert "text/markdown" in r.headers.get("content-type", "")
        # 别人拿不到
        assert client.get(f"/v1/sessions/{sid}/artifacts/report.md",
                          headers=h_b).status_code == 404
        # 不存在
        assert client.get(f"/v1/sessions/{sid}/artifacts/nope.md",
                          headers=h_a).status_code == 404
        # 上传文件不能走产物接口冒名下载
        assert client.get(f"/v1/sessions/{sid}/artifacts/f_0123456789abcdef_up.md",
                          headers=h_a).status_code == 404
        # 非 .md 拒绝
        (d / "x.txt").write_text("x", encoding="utf-8")
        assert client.get(f"/v1/sessions/{sid}/artifacts/x.txt",
                          headers=h_a).status_code == 404
        # 路径穿越尝试
        r = client.get(f"/v1/sessions/{sid}/artifacts/..%2F..%2Fsecret.md", headers=h_a)
        assert r.status_code in (400, 404)


# ---------------------------------------------------------------------------
# 4) 流式通道：产物必须在 ctx.reset() 之前收集，done 事件里能带出
# ---------------------------------------------------------------------------
def test_stream_done_carries_artifacts_before_ctx_reset(monkeypatch):
    from src.agent import core
    from src.config import settings
    from src.session import stream
    from src.capabilities.files import write_document

    a, _, sid = _seed()
    uid = a["user"]["id"]

    async def fake_run_agent(query, history, tier, thread_id, provider=None):
        # 在请求上下文有效期间写产物（真实链路里是工具调用）
        write_document.func("stream_report.md", "流式产物", "正文")
        yield {"type": "token", "text": "已生成"}
        yield {"type": "done", "content": "已生成 stream_report.md", "usage": {}}

    monkeypatch.setattr(core, "run_agent", fake_run_agent)

    async def _go():
        user = {"id": uid, "role": "employee"}
        evs = []
        async for ev in stream.send_message_stream(user, sid, "把结果给我 md 文件", "auto"):
            evs.append(ev)
        return evs

    evs = asyncio.run(_go())
    done = [e for e in evs if e.get("type") == "done"]
    assert done, "流必须正常收尾"
    arts = done[-1].get("artifacts") or []
    names = [x["name"] for x in arts]
    assert "stream_report.md" in names, f"流式 done 应带出产物，实际: {arts}"
    assert done[-1]["meta"]["artifacts"] == arts
    assert all("path" not in x for x in arts)

def test_auto_tools_write_document_executes_real_writer():
    """经幂等+鉴权两层包装后，auto 档的 write_document 仍必须落盘（抓闭包晚绑定回归）。"""
    from src.agent import core
    from src import context
    a, _, sid = _seed()
    uid = a["user"]["id"]
    with context.bind(user_id=uid, session_id=sid, thread_id="t_wd"):
        tools = asyncio.run(core.tools_for_tier("auto"))
        wd = [t for t in tools if t.name == "write_document"][0]
        res = wd.func(filename="wrap_check.md", title="包装回归", content="正文")
    assert isinstance(res, dict), f"工具应返回 dict，实际: {type(res)} {res!r}"
    assert res.get("ok") is True, res
    assert res.get("filename") == "wrap_check.md"
    disk = _collect_for(uid, sid)
    assert "wrap_check.md" in disk


def _collect_for(uid, sid):
    from src import context
    from src.routing import executor
    with context.bind(user_id=uid, session_id=sid):
        return [x["name"] for x in executor._collect_artifacts()]

def test_write_document_does_not_duplicate_h1():
    a, _, sid = _seed()
    uid = a["user"]["id"]
    out = _write_artifact(uid, sid, "dup.md", "# 已有标题\n\n正文")
    assert out["ok"] is True
    from pathlib import Path
    from src.config import settings
    from src.identity.namespace import storage_dir
    text = (Path(storage_dir(settings.storage_root, uid, sid)) / "dup.md").read_text(encoding="utf-8")
    assert text.count("# 已有标题") == 1
    assert "# 测试标题" not in text
    assert "# 测试标题" not in text
