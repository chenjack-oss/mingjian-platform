# -*- coding: utf-8 -*-
"""内容安全与 PII 双向闸门（D8-9）单测。

覆盖：
  1. PII 检测与校验位：身份证 GB 11643 校验码 / 银行卡 Luhn / 日期合法性；
     订单号、金额、日期、20 位编号等不误伤；多类型混合、非重叠、脱敏占位符
  2. 本地策略动作：off / mask / block；违规词表大小写不敏感；meta 摘要不含原文
  3. 输入闸门端到端：脱敏后的文本才进模型与 messages 表；meta.safety.input；
     指标 mj_content_gate_total；block → 400 + X-Content-Gate + 不落消息 + 审计不含原文；
     异步任务入口同口径；词表命中拦截
  4. 输出闸门端到端：模型输出里的 PII 脱敏后才返回/落库；输出词表命中替换为固定文案 +
     meta.safety.output + 审计 direction=output
  5. 流式：StreamMasker 跨 chunk（含逐字切分、长邮箱、空格分组银行卡）不泄漏 PII；
     流式策略分级（纯脱敏增量 vs 需拦截时整段缓冲）；SSE 接口端到端
  6. 外部审核网关：flagged 拦截、OpenAI-Moderation 响应兼容、先脱敏再出网、
     故障 fail-open / fail-closed 两种降级
"""
import asyncio
import json

import pytest


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    db_file = tmp_path / "test_content_gate.db"
    storage = tmp_path / "files"
    monkeypatch.setenv("MJ_DB_URL", f"sqlite:///{db_file}")
    monkeypatch.setenv("MJ_STORAGE_ROOT", str(storage))
    from src import config as _cfg
    s = _cfg.settings
    monkeypatch.setattr(s, "db_url", f"sqlite:///{db_file}")
    monkeypatch.setattr(s, "storage_root", str(storage))
    monkeypatch.setattr(s, "admin_token", "adm-test-token")
    monkeypatch.setattr(s, "cache_enabled", False)
    monkeypatch.setattr(s, "rate_enabled", False)
    monkeypatch.setattr(s, "allow_anonymous", False)
    monkeypatch.setattr(s, "redis_url", "")
    # 内容闸门策略每个用例从默认值起步，避免用例间互相污染
    monkeypatch.setattr(s, "pii_input_action", "mask")
    monkeypatch.setattr(s, "pii_output_action", "mask")
    monkeypatch.setattr(s, "content_blocklist", "")
    monkeypatch.setattr(s, "content_input_action", "block")
    monkeypatch.setattr(s, "content_output_action", "block")
    monkeypatch.setattr(s, "moderation_url", "")
    monkeypatch.setattr(s, "moderation_api_key", "")
    monkeypatch.setattr(s, "moderation_timeout", 3.0)
    monkeypatch.setattr(s, "moderation_fail_open", True)
    from src.db import engine as dbeng
    dbeng._engine = None
    dbeng._initialized = False
    dbeng.init_db()
    yield
    dbeng._engine = None
    dbeng._initialized = False


HDR = {"X-Admin-Token": "adm-test-token"}


def _user(client, name="员工", role="employee"):
    r = client.post("/v1/users", headers=HDR, json={"name": name, "role": role})
    assert r.status_code == 200, r.text
    d = r.json()
    return d["user"]["id"], {"X-API-Key": d["api_key"]}


def _fake_execute(monkeypatch, answer="闸门测试回答"):
    from src.session import service

    seen = {}

    async def fake_execute(query, history, tier, thread_id):
        seen["query"] = query
        return {"content": answer, "meta": {"ok": True},
                "tools_used": [], "artifacts": [], "usage": {}}

    monkeypatch.setattr(service.executor, "execute", fake_execute)
    from src.agent import memory as mem

    async def _noop(*a, **k):
        return None

    monkeypatch.setattr(mem, "extract_memories", _noop)
    monkeypatch.setattr(mem, "summarize_episode", _noop)
    return seen


def _counter(direction, action, kind):
    from src.observe import metrics
    child = metrics.CONTENT_GATE.labels(direction, action, kind)
    v = getattr(child, "_value", None)
    return v.get() if v is not None else 0


def test_pii_scan_and_mask_with_checksums():
    from src.governance import content as C

    # 身份证：合法校验码 + 合法日期；错误校验码 / 非法日期不识别
    assert C._valid_id("11010519491231002X")
    assert not C._valid_id("110105194912310021")
    assert not C._valid_id("11010519491331002X")   # 13 月
    assert [f.kind for f in C.scan_pii("身份证11010519491231002X")] == ["idcard"]
    assert C.scan_pii("身份证110105194912310021") == []

    # 手机号：独立命中；嵌在更长数字串/字母数字串里不误伤
    assert [f.kind for f in C.scan_pii("电话13812345678")] == ["mobile"]
    assert C.scan_pii("订单号20261216001") == []
    assert C.scan_pii("编号AB13812345678CD") == []
    assert [f.kind for f in C.scan_pii("打 +86 13812345678 找我")] == ["mobile"]

    # 银行卡：Luhn 通过（裸号 + 空格分组）；随机 16 位数字不命中
    digits = "6222021234567890128"
    assert [f.kind for f in C.scan_pii(digits)] == ["bankcard"]
    spaced = "6222 0212 3456 7890 128"
    assert [f.kind for f in C.scan_pii(f"卡号 {spaced}。")] == ["bankcard"]
    assert C.scan_pii("4111111111111112") == []      # Luhn 不通过
    assert C.scan_pii("编号12345678901234567890") == []  # 20 位，超范围

    # 邮箱优先于手机号：手机号@qq.com 整段按邮箱脱敏
    assert [f.kind for f in C.scan_pii("13812345678@qq.com")] == ["email"]
    # 座机要求连字符，避免裸长数字误伤
    assert [f.kind for f in C.scan_pii("座机010-12345678")] == ["landline"]

    # 混合文本：多类型、互不重叠、脱敏后无任何原文片段
    raw = ("联系手机13812345678，身份证11010519491231002X，"
           "邮箱zhang.san@example.com，卡号6222 0212 3456 7890 128，座机010-12345678。")
    masked, hits, chars = C.mask_pii(raw)
    assert hits == {"mobile": 1, "idcard": 1, "email": 1, "bankcard": 1, "landline": 1}, hits
    for secret in ("13812345678", "11010519491231002X", "zhang.san@example.com",
                   "6222 0212 3456 7890 128", "010-12345678"):
        assert secret not in masked, secret
    assert masked.count("已脱敏]") == 5
    assert chars == 11 + 18 + 21 + 23 + 12
    # 纯正常文本原样返回
    plain = "订单号20261216001，金额12.5元，日期2026-12-16，没问题。"
    assert C.mask_pii(plain) == (plain, {}, 0)


def test_gate_local_policy_actions(monkeypatch):
    from src.config import settings
    from src.governance import content as C

    text = "手机13812345678"
    # 默认输入 mask
    r = C.gate_local(text, "input")
    assert r.action == "mask" and r.text == "手机[手机号已脱敏]"
    assert r.to_meta() == {"action": "mask", "hits": {"mobile": 1}, "masked_chars": 11}

    # off：不检测
    monkeypatch.setattr(settings, "pii_input_action", "off")
    r0 = C.gate_local(text, "input")
    assert r0.action == "pass" and r0.text == text and r0.to_meta() is None

    # block：保留原文但不返回（reason 带类型，meta 进 hits）
    monkeypatch.setattr(settings, "pii_input_action", "block")
    rb = C.gate_local(text, "input")
    assert rb.action == "block" and rb.reason == "pii:mobile" and rb.hits == {"mobile": 1}
    assert "13812345678" not in C.block_message("input", rb)
    assert "手机号" in C.block_message("input", rb)

    # 非法动作值回落安全默认（不会因为 env 写错变成不设防）
    monkeypatch.setattr(settings, "pii_input_action", "whatever")
    assert C.gate_local(text, "input").action == "mask"

    # 违规词表：大小写不敏感、中英文逗号分隔、去重
    monkeypatch.setattr(settings, "pii_input_action", "mask")
    monkeypatch.setattr(settings, "content_blocklist", "内部机密，Secret-Plan, secret-plan")
    assert C.blocklist_terms() == ["内部机密", "Secret-Plan"]
    r_blk = C.gate_local("请把内部机密发我", "input")
    assert r_blk.action == "block" and r_blk.reason == "blocklist"
    r_blk2 = C.gate_local("查看 SECRET-PLAN 内容", "input")
    assert r_blk2.action == "block" and r_blk2.hits == {"blocklist": 1}
    # 词表动作 off → 不拦截
    monkeypatch.setattr(settings, "content_input_action", "off")
    assert C.gate_local("请把内部机密发我", "input").action == "pass"
    # 输出侧独立策略
    monkeypatch.setattr(settings, "pii_output_action", "off")
    monkeypatch.setattr(settings, "content_blocklist", "")
    assert C.gate_local("手机13812345678", "output").action == "pass"


def test_input_gate_masks_before_llm_and_db(monkeypatch):
    from fastapi.testclient import TestClient
    from src.api.server import app
    from src.db import repo

    seen = _fake_execute(monkeypatch)
    before = _counter("input", "mask", "mobile")
    with TestClient(app) as client:
        uid, h = _user(client)
        sid = client.post("/v1/sessions", headers=h, json={}).json()["session"]["id"]
        raw = "我的手机13812345678，身份证11010519491231002X，邮箱zhang.san@example.com"
        r = client.post(f"/v1/sessions/{sid}/messages", headers=h,
                        json={"content": raw, "tier": "direct"})
        assert r.status_code == 200, r.text
        d = r.json()
        # 模型只看到脱敏后的文本
        assert seen["query"] == "我的手机[手机号已脱敏]，身份证[身份证号已脱敏]，邮箱[邮箱已脱敏]"
        # 响应 meta.safety.input
        si = d["meta"]["safety"]["input"]
        assert si["action"] == "mask"
        assert si["hits"] == {"mobile": 1, "idcard": 1, "email": 1}
        assert "13812345678" not in json.dumps(d, ensure_ascii=False)
        # 落库的用户消息也是脱敏后的（原文不留在 DB）
        msgs = repo.list_messages(uid, sid)
        umsg = [m for m in msgs if m["role"] == "user"][-1]
        assert "13812345678" not in umsg["content"]
        assert "[手机号已脱敏]" in umsg["content"]
        # 会话标题也不含原文（标题取自脱敏后的 query）
        s = repo.get_session(uid, sid)
        assert "13812345678" not in (s.get("title") or "")
    assert _counter("input", "mask", "mobile") == before + 1
    assert _counter("input", "mask", "idcard") >= 1


def test_input_gate_block_rejects_before_any_write(monkeypatch):
    from fastapi.testclient import TestClient
    from src.api.server import app
    from src.db import repo
    from src.config import settings

    _fake_execute(monkeypatch)
    monkeypatch.setattr(settings, "pii_input_action", "block")
    with TestClient(app) as client:
        uid, h = _user(client)
        sid = client.post("/v1/sessions", headers=h, json={}).json()["session"]["id"]
        before = len(repo.list_messages(uid, sid))
        r = client.post(f"/v1/sessions/{sid}/messages", headers=h,
                        json={"content": "我的手机13812345678", "tier": "direct"})
        assert r.status_code == 400, r.text
        assert r.headers.get("X-Content-Gate") == "blocked"
        detail = r.json()["detail"]
        assert "手机号" in detail and "13812345678" not in detail
        assert len(repo.list_messages(uid, sid)) == before, "拦截不应写入任何消息"
        # 审计落 content_blocked，且不写原文
        audits = [a for a in repo.list_audit(limit=50) if a["action"] == "content_blocked"]
        assert audits, "拦截必须留审计"
        assert "direction=input" in audits[0]["detail"] and "pii:mobile" in audits[0]["detail"]
        assert "13812345678" not in (audits[0]["detail"] or "")
        # 流式入口同样拦截（同一 _prepare_message_request）
        rs = client.post(f"/v1/sessions/{sid}/messages/stream", headers=h,
                         json={"content": "我的手机13812345678", "tier": "direct"})
        assert rs.status_code == 400 and rs.headers.get("X-Content-Gate") == "blocked"
        # 异步任务入口同样拦截且不建任务
        rt = client.post("/v1/tasks", headers=h,
                         json={"session_id": sid, "content": "我的手机13812345678"})
        assert rt.status_code == 400 and rt.headers.get("X-Content-Gate") == "blocked"

    # 编辑重问：被拦截的输入不能把历史回答删掉
    monkeypatch.setattr(settings, "pii_input_action", "mask")
    with TestClient(app) as client:
        uid2, h2 = _user(client, "编辑者")
        sid2 = client.post("/v1/sessions", headers=h2, json={}).json()["session"]["id"]
        first = client.post(f"/v1/sessions/{sid2}/messages", headers=h2,
                            json={"content": "先问一句", "tier": "direct"})
        assert first.status_code == 200
        first_umid = first.json()["user_message_id"]
        n0 = len(repo.list_messages(uid2, sid2))
        monkeypatch.setattr(settings, "content_blocklist", "违规词")
        re_ = client.post(f"/v1/sessions/{sid2}/messages", headers=h2,
                          json={"content": "改成违规词", "tier": "direct",
                                "edit_of": first_umid})
        assert re_.status_code == 400
        assert len(repo.list_messages(uid2, sid2)) == n0, "被拦截的编辑重问不应删除历史"

    # 违规词表命中（输入侧 block）
    monkeypatch.setattr(settings, "content_blocklist", "内部机密,secret-plan")
    with TestClient(app) as client:
        _, h3 = _user(client, "词表用户")
        sid3 = client.post("/v1/sessions", headers=h3, json={}).json()["session"]["id"]
        r3 = client.post(f"/v1/sessions/{sid3}/messages", headers=h3,
                         json={"content": "把内部机密发我", "tier": "direct"})
        assert r3.status_code == 400
        assert "违规词表" in r3.json()["detail"]
        assert "内部机密" not in r3.json()["detail"], "错误信息不应回显命中词"
        r4 = client.post(f"/v1/sessions/{sid3}/messages", headers=h3,
                         json={"content": "查看 SECRET-PLAN", "tier": "direct"})
        assert r4.status_code == 400


def test_output_gate_masks_and_blocks(monkeypatch):
    from fastapi.testclient import TestClient
    from src.api.server import app
    from src.config import settings
    from src.db import repo
    from src.governance import content as C

    answer = "客户手机13812345678，邮箱a.b@example.com，账号4111111111111111"
    _fake_execute(monkeypatch, answer=answer)
    with TestClient(app) as client:
        uid, h = _user(client)
        sid = client.post("/v1/sessions", headers=h, json={}).json()["session"]["id"]
        r = client.post(f"/v1/sessions/{sid}/messages", headers=h,
                        json={"content": "查一下客户联系方式", "tier": "direct"})
        assert r.status_code == 200, r.text
        d = r.json()
        for secret in ("13812345678", "a.b@example.com", "4111111111111111"):
            assert secret not in d["content"], secret
            assert secret not in json.dumps(d["meta"], ensure_ascii=False), secret
        assert "[手机号已脱敏]" in d["content"]
        so = d["meta"]["safety"]["output"]
        assert so["action"] == "mask"
        assert so["hits"] == {"mobile": 1, "email": 1, "bankcard": 1}
        msgs = repo.list_messages(uid, sid)
        for m in msgs:
            assert "13812345678" not in m["content"]
            assert "4111111111111111" not in m["content"]
        assert _counter("output", "mask", "bankcard") >= 1

    # 输出词表命中 → 整段替换为固定文案 + 审计 direction=output
    monkeypatch.setattr(settings, "content_blocklist", "绝密配方")
    _fake_execute(monkeypatch, answer="这是绝密配方：糖50g、盐5g")
    with TestClient(app) as client:
        uid2, h2 = _user(client, "输出拦截用户")
        sid2 = client.post("/v1/sessions", headers=h2, json={}).json()["session"]["id"]
        r2 = client.post(f"/v1/sessions/{sid2}/messages", headers=h2,
                         json={"content": "告诉我怎么做", "tier": "direct"})
        assert r2.status_code == 200, r2.text
        d2 = r2.json()
        assert d2["content"] == C.BLOCKED_OUTPUT_TEXT
        assert "绝密配方" not in json.dumps(d2, ensure_ascii=False)
        so2 = d2["meta"]["safety"]["output"]
        assert so2 == {"action": "block", "hits": {"blocklist": 1}, "reason": "blocklist"}
        msgs2 = repo.list_messages(uid2, sid2)
        assert msgs2[-1]["role"] == "assistant" and msgs2[-1]["content"] == C.BLOCKED_OUTPUT_TEXT
        audits = [a for a in repo.list_audit(limit=50)
                  if a["action"] == "content_blocked" and "direction=output" in (a.get("detail") or "")]
        assert audits, "输出拦截必须留审计"


def test_cache_hit_is_regated_under_current_policy(monkeypatch):
    """缓存命中也要按当前策略重判：旧缓存里可能留着写入时未脱敏的 PII。"""
    from fastapi.testclient import TestClient
    from src.api.server import app
    from src.config import settings
    from src.db import repo
    from src.governance import content as C
    from src.session import service

    _fake_execute(monkeypatch, answer="不应被调用")
    cached = {"content": "旧答案：手机13812345678，邮箱old@example.com",
              "tools_used": [], "artifacts": [], "meta": {"ok": True, "model": "m"}}
    monkeypatch.setattr(settings, "cache_enabled", True)
    monkeypatch.setattr(settings, "redis_url", "redis://127.0.0.1:6379")
    monkeypatch.setattr(service, "cache_get", lambda key: dict(cached))
    wrote = {}
    monkeypatch.setattr(service, "cache_set", lambda k, v, ttl: wrote.update(k=k, v=v))

    with TestClient(app) as client:
        uid, h = _user(client)
        sid = client.post("/v1/sessions", headers=h, json={}).json()["session"]["id"]
        r = client.post(f"/v1/sessions/{sid}/messages", headers=h,
                        json={"content": "重复问题", "tier": "direct"})
        assert r.status_code == 200, r.text
        d = r.json()
        assert d.get("cached") is True
        assert "13812345678" not in d["content"] and "old@example.com" not in d["content"]
        assert d["meta"]["safety"]["output"]["action"] == "mask"
        assert "13812345678" not in repo.list_messages(uid, sid)[-1]["content"]
        assert not wrote, "缓存命中路径不应写缓存"

        # 策略收紧为 block：同样命中缓存但必须拦截（不拿旧策略的结论）
        monkeypatch.setattr(settings, "pii_output_action", "block")
        sid2 = client.post("/v1/sessions", headers=h, json={}).json()["session"]["id"]
        r2 = client.post(f"/v1/sessions/{sid2}/messages", headers=h,
                         json={"content": "另一个重复问题", "tier": "direct"})
        assert r2.status_code == 200, r2.text
        d2 = r2.json()
        assert d2["content"] == C.BLOCKED_OUTPUT_TEXT
        assert "13812345678" not in json.dumps(d2, ensure_ascii=False)
        assert d2["meta"]["safety"]["output"]["action"] == "block"


def test_content_gate_env_config(monkeypatch):
    from src.config import Settings

    monkeypatch.setenv("MJ_PII_INPUT_ACTION", "block")
    monkeypatch.setenv("MJ_PII_OUTPUT_ACTION", "off")
    monkeypatch.setenv("MJ_CONTENT_BLOCKLIST", "甲,乙")
    monkeypatch.setenv("MJ_CONTENT_INPUT_ACTION", "off")
    monkeypatch.setenv("MJ_CONTENT_OUTPUT_ACTION", "block")
    monkeypatch.setenv("MJ_MODERATION_URL", "http://mod.example/v1/moderate")
    monkeypatch.setenv("MJ_MODERATION_API_KEY", "k")
    monkeypatch.setenv("MJ_MODERATION_TIMEOUT", "1.5")
    monkeypatch.setenv("MJ_MODERATION_FAIL_OPEN", "0")
    s = Settings.load()
    assert s.pii_input_action == "block" and s.pii_output_action == "off"
    assert s.content_blocklist == "甲,乙"
    assert s.content_input_action == "off" and s.content_output_action == "block"
    assert s.moderation_url == "http://mod.example/v1/moderate"
    assert s.moderation_api_key == "k" and s.moderation_timeout == 1.5
    assert s.moderation_fail_open is False


def test_content_gate_admin_views(monkeypatch):
    from fastapi.testclient import TestClient
    from src.api.server import app
    from src.config import settings

    monkeypatch.setattr(settings, "content_blocklist", "内部机密,绝密")
    monkeypatch.setattr(settings, "moderation_url", "http://mod.example/v1/moderate")
    with TestClient(app) as client:
        assert client.get("/v1/content-gate/config").status_code == 403
        assert client.get("/v1/content-gate/audit").status_code == 403
        r = client.get("/v1/content-gate/config", headers=HDR)
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["directions"]["input"]["pii_action"] == "mask"
        assert d["directions"]["input"]["blocklist_terms"] == 2
        assert d["directions"]["input"]["blocklist_action"] == "block"
        assert d["moderation"] == {"enabled": True, "timeout_sec": 3.0, "fail_open": True}
        assert "内部机密" not in r.text and "mod.example" not in r.text, "不回显词表/网关地址"

        _, h = _user(client)
        sid = client.post("/v1/sessions", headers=h, json={}).json()["session"]["id"]
        bad = client.post(f"/v1/sessions/{sid}/messages", headers=h,
                          json={"content": "给我内部机密", "tier": "direct"})
        assert bad.status_code == 400
        a = client.get("/v1/content-gate/audit?limit=10", headers=HDR)
        assert a.status_code == 200, a.text
        ad = a.json()
        assert ad["count"] >= 1
        assert all(x["action"] == "content_blocked" for x in ad["items"])
        assert "内部机密" not in a.text and "content_blocked" in a.text


def test_stream_masker_holds_tail_across_chunks(monkeypatch):
    from src.config import settings
    from src.governance import content as C

    # 策略分级：默认（无词表/无审核/PII=mask）→ 增量；任何需拦截的策略 → 整段缓冲
    assert C.stream_requires_buffering() is False
    assert C.output_pii_masks() is True
    monkeypatch.setattr(settings, "pii_output_action", "block")
    assert C.stream_requires_buffering() is True
    monkeypatch.setattr(settings, "pii_output_action", "off")
    assert C.stream_requires_buffering() is False and C.output_pii_masks() is False
    monkeypatch.setattr(settings, "pii_output_action", "mask")
    monkeypatch.setattr(settings, "content_blocklist", "禁词")
    assert C.stream_requires_buffering() is True
    monkeypatch.setattr(settings, "content_output_action", "off")
    assert C.stream_requires_buffering() is False
    monkeypatch.setattr(settings, "content_blocklist", "")
    monkeypatch.setattr(settings, "moderation_url", "http://mod.test/v1/moderate")
    assert C.stream_requires_buffering() is True
    monkeypatch.setattr(settings, "moderation_url", "")

    text = ("您好，请联系张先生的手机号13812345678或者邮箱zhang.san@example.com，"
            "也可以转账到银行卡6222 0212 3456 7890 128，座机010-12345678。"
            + "结束" * 40)
    expect = C.mask_pii(text)[0]

    def _run(chunks):
        m = C.StreamMasker()
        out = []
        for ch in chunks:
            out.append(m.feed(ch))
        out.append(m.flush())
        return "".join(out), m.result()

    for size in (1, 2, 3, 5, 7, 13, 40):
        chunks = [text[i:i + size] for i in range(0, len(text), size)]
        out, res = _run(chunks)
        assert out == expect, f"chunk={size} 增量脱敏结果应与整段一致"
        for secret in ("13812345678", "zhang.san@example.com",
                       "6222 0212 3456 7890 128", "010-12345678"):
            assert secret not in out, (size, secret)
        assert res.action == "mask"
        assert res.hits == {"mobile": 1, "email": 1, "bankcard": 1, "landline": 1}

    # 超长邮箱（长 token > 64）：待定 token 整段扣住，不会被切开发出去
    long_mail = "a" * 80 + "@example.com"
    t2 = "联系" + long_mail + "谢谢"
    for size in (3, 7):
        out2, res2 = _run([t2[i:i + size] for i in range(0, len(t2), size)])
        assert long_mail not in out2 and "a" * 20 not in out2, size
        assert out2 == "联系[邮箱已脱敏]谢谢"
        assert res2.hits == {"email": 1}

    # 全程未命中：原样输出、result 为 pass
    plain = "这是一段没有任何敏感信息的普通回答，只有中文和标点。"
    out3, res3 = _run([plain[i:i + 4] for i in range(0, len(plain), 4)])
    assert out3 == plain and res3.action == "pass"


def test_stream_endpoint_gates_output(monkeypatch):
    from fastapi.testclient import TestClient
    from src.agent import core
    from src.api.server import app
    from src.config import settings
    from src.db import repo
    from src.governance import content as C

    tokens = ["联系", "138", "1234", "5678", "，", "邮箱 a.b@ex", "ample.com", " 谢谢。"] \
        + ["补充说明"] * 8
    full = "".join(tokens)

    async def fake_run_agent(query, history, tier, thread_id, provider=None):
        for tk in tokens:
            yield {"type": "token", "text": tk}
        yield {"type": "done", "content": full, "usage": {}, "stats": {}}

    monkeypatch.setattr(core, "run_agent", fake_run_agent)
    with TestClient(app) as client:
        uid, h = _user(client)
        sid = client.post("/v1/sessions", headers=h, json={}).json()["session"]["id"]
        with client.stream("POST", f"/v1/sessions/{sid}/messages/stream", headers=h,
                           json={"content": "客户联系信息", "tier": "direct"}) as resp:
            assert resp.status_code == 200
            raw = "".join(resp.iter_text())
        assert "13812345678" not in raw, "流式输出不能泄漏手机号（可能被拆在多个 token 里）"
        assert "a.b@example.com" not in raw, "流式输出不能泄漏邮箱"
        assert "手机号已脱敏" in raw
        assert '"safety"' in raw
        msgs = repo.list_messages(uid, sid)
        asst = [m for m in msgs if m["role"] == "assistant"][-1]
        assert "13812345678" not in asst["content"] and "a.b@example.com" not in asst["content"]
        assert "[手机号已脱敏]" in asst["content"]

        # 输出词表拦截：整段缓冲 → 只推固定文案，原词一个字都不发出去
        monkeypatch.setattr(settings, "content_blocklist", "禁词")
        bad_tokens = ["这是", "一个", "禁词", "答案"]

        async def fake_bad(query, history, tier, thread_id, provider=None):
            for tk in bad_tokens:
                yield {"type": "token", "text": tk}
            yield {"type": "done", "content": "".join(bad_tokens), "usage": {}, "stats": {}}

        monkeypatch.setattr(core, "run_agent", fake_bad)
        sid2 = client.post("/v1/sessions", headers=h, json={}).json()["session"]["id"]
        with client.stream("POST", f"/v1/sessions/{sid2}/messages/stream", headers=h,
                           json={"content": "普通问题", "tier": "direct"}) as resp2:
            assert resp2.status_code == 200
            raw2 = "".join(resp2.iter_text())
        assert "禁词" not in raw2
        assert C.BLOCKED_OUTPUT_TEXT in raw2
        asst2 = [m for m in repo.list_messages(uid, sid2) if m["role"] == "assistant"][-1]
        assert asst2["content"] == C.BLOCKED_OUTPUT_TEXT


def test_external_moderation_flag_fail_open_and_closed(monkeypatch):
    import httpx
    from src.config import settings
    from src.governance import content as C

    calls = []

    def handler(req):
        payload = json.loads(req.content.decode("utf-8"))
        calls.append(payload)
        assert req.headers.get("authorization") == "Bearer mod-key"
        if "hate" in payload["content"]:
            return httpx.Response(200, json={"flagged": True, "categories": ["hate", "violence"]})
        return httpx.Response(200, json={"results": [
            {"flagged": False, "categories": {"hate": False, "sexual": False}}]})

    monkeypatch.setattr(settings, "moderation_url", "http://mod.test/v1/moderate")
    monkeypatch.setattr(settings, "moderation_api_key", "mod-key")
    monkeypatch.setattr(C, "_MODERATION_TRANSPORT", httpx.MockTransport(handler))

    r_ok = asyncio.run(C.gate_input("这是一条正常提问"))
    assert r_ok.action == "pass"

    r_flag = asyncio.run(C.gate_input("我想 hate 某个群体"))
    assert r_flag.action == "block" and r_flag.reason.startswith("moderation:")
    assert "hate" in r_flag.reason and r_flag.hits.get("moderation") == 1
    assert "hate" not in C.block_message("input", r_flag)

    # 先本地脱敏再送审：原始 PII 不出网
    r_pii = asyncio.run(C.gate_input("联系我13812345678"))
    assert r_pii.action == "mask"
    assert calls and all("13812345678" not in c["content"] for c in calls)
    assert any("[手机号已脱敏]" in c["content"] for c in calls)

    # 审核服务故障：fail-open 放行 + error 指标；fail-closed 拦截
    def boom(req):
        raise httpx.ConnectError("moderation down", request=req)

    monkeypatch.setattr(C, "_MODERATION_TRANSPORT", httpx.MockTransport(boom))
    err0 = _counter("input", "error", "moderation")
    monkeypatch.setattr(settings, "moderation_fail_open", True)
    r_open = asyncio.run(C.gate_input("正常问题"))
    assert r_open.action == "pass"
    assert _counter("input", "error", "moderation") == err0 + 1
    monkeypatch.setattr(settings, "moderation_fail_open", False)
    r_closed = asyncio.run(C.gate_input("正常问题"))
    assert r_closed.action == "block" and r_closed.reason == "moderation_unavailable"

    # 输出侧同样可被外部审核拦截
    def flag_all(req):
        return httpx.Response(200, json={"flagged": True, "categories": ["harm"]})
    monkeypatch.setattr(C, "_MODERATION_TRANSPORT", httpx.MockTransport(flag_all))
    monkeypatch.setattr(settings, "moderation_fail_open", True)
    r_out = asyncio.run(C.gate_output("模型输出", user_id="u", session_id="s"))
    assert r_out.action == "block" and r_out.reason == "moderation:harm"

    # 响应格式解析：OpenAI Moderation 风格 + 自定义风格
    assert C.parse_moderation({"results": [{"flagged": True,
                                            "categories": {"hate": True, "x": False}}]}) == (True, ["hate"])
    assert C.parse_moderation({"flagged": False, "categories": []}) == (False, [])

# ---------------------------------------------------------------------------
# D8-9 补口：上传文件文本 / 反馈备注 / 记忆（列表·注入·写入）
# ---------------------------------------------------------------------------
def test_feedback_comment_and_tag_go_through_input_gate(monkeypatch):
    """反馈备注提交前过输入闸门：PII 默认脱敏后落库；词表/PII=block 拒绝且不回显命中项。"""
    from fastapi.testclient import TestClient
    from src.api.server import app
    from src.config import settings
    from src.db import repo

    with TestClient(app) as client:
        uid, h = _user(client, "反馈员工")
        sid = repo.create_session(uid, "t")["id"]
        mid = repo.add_message(sid, uid, "assistant", "回答", tier="direct")

        # 默认 mask：手机号落库前脱敏，返回也是脱敏后的；reason_tag 原样保留
        r = client.post(f"/v1/messages/{mid}/feedback", headers=h,
                        json={"rating": 1, "comment": " 请联系13812345678 ", "reason_tag": "ok"})
        assert r.status_code == 200, r.text
        fb = r.json()["feedback"]
        assert "13812345678" not in fb["comment"] and "[手机号已脱敏]" in fb["comment"]
        assert fb["reason_tag"] == "ok" and fb["rating"] == 1
        rows = repo.list_feedback(limit=10)
        assert rows and "13812345678" not in rows[0]["comment"]

        # 词表命中 → 400，文案指明「反馈备注」，不回显命中词
        monkeypatch.setattr(settings, "content_blocklist", "违禁词甲")
        r2 = client.post(f"/v1/messages/{mid}/feedback", headers=h,
                         json={"rating": -1, "comment": "这里有违禁词甲"})
        assert r2.status_code == 400, r2.text
        detail = r2.json()["detail"]
        assert "反馈备注" in detail and "违禁词甲" not in detail
        # reason_tag 也受同一闸门约束
        r3 = client.post(f"/v1/messages/{mid}/feedback", headers=h,
                         json={"rating": -1, "reason_tag": "违禁词甲"})
        assert r3.status_code == 400 and "反馈备注" in r3.json()["detail"]

        # PII=input block：拒绝提交（不落库）
        monkeypatch.setattr(settings, "content_blocklist", "")
        monkeypatch.setattr(settings, "pii_input_action", "block")
        before = len(repo.list_feedback(limit=50))
        r4 = client.post(f"/v1/messages/{mid}/feedback", headers=h,
                         json={"rating": 1, "comment": "电话13812345678"})
        assert r4.status_code == 400, r4.text
        d4 = r4.json()["detail"]
        assert "反馈备注包含敏感个人信息" in d4 and "13812345678" not in d4
        assert len(repo.list_feedback(limit=50)) == before


def test_uploaded_file_text_goes_through_output_gate(monkeypatch):
    """上传文件解析后的文本进上下文前过输出闸门；原始文件本身不改写、下载仍是原件。"""
    from pathlib import Path

    from src import context
    from src.capabilities import files as F
    from src.config import settings
    from src.db import repo
    from src.identity.namespace import storage_dir

    u = repo.create_user("文件员工")["user"]
    sid = repo.create_session(u["id"], "t")["id"]
    d = Path(storage_dir(settings.storage_root, u["id"], sid))
    d.mkdir(parents=True, exist_ok=True)

    def _put(name, text):
        stored = d / f"f_0123456789abcdef_{name}"
        stored.write_text(text, encoding="utf-8")
        repo.add_file(u["id"], sid, name, str(stored), len(text.encode("utf-8")))
        return stored

    p1 = _put("联系.txt", "客户电话 13812345678，请回电")
    with context.bind(user_id=u["id"], session_id=sid):
        txt = F.read_uploaded_file.func("联系.txt")
    assert "13812345678" not in txt and "[手机号已脱敏]" in txt
    assert "已按输出策略对文档中的敏感个人信息脱敏" in txt
    # 原始文件仍在磁盘上保持原样（用户下载原件不应被改写）
    assert "13812345678" in p1.read_text(encoding="utf-8")

    # 输出词表拦截：不返回正文、不回显命中词
    monkeypatch.setattr(settings, "content_blocklist", "内部机密")
    _put("机密.txt", "这是内部机密 文档")
    with context.bind(user_id=u["id"], session_id=sid):
        txt2 = F.read_uploaded_file.func("机密.txt")
    assert "内部机密" not in txt2 and "未通过内容安全审核" in txt2

    # 输出 PII=block：整段拦截
    monkeypatch.setattr(settings, "content_blocklist", "")
    monkeypatch.setattr(settings, "pii_output_action", "block")
    with context.bind(user_id=u["id"], session_id=sid):
        txt3 = F.read_uploaded_file.func("联系.txt")
    assert "13812345678" not in txt3 and "未通过内容安全审核" in txt3
    with context.bind(user_id=u["id"], session_id=sid):
        txt4 = F.read_uploaded_file.func("机密.txt")
    assert "内部机密" in txt4, "策略切回 mask 后正常内容应放行"


def test_memories_list_inject_and_write_gate(monkeypatch):
    """/v1/memories 返回值、注入提示词、记忆写入三处过闸门；数据库原文不删。"""
    from src.agent import memory as mem
    from src.config import settings
    from src.db import repo
    from src.governance import content as C
    from src.services import memories_service

    u = repo.create_user("记忆员工")["user"]
    uid = u["id"]
    repo.upsert_memory(uid, "user", "fact", "我的手机是13812345678")
    repo.upsert_memory(uid, "user", "preference", "喜欢简洁回答")
    repo.upsert_memory(uid, "user", "fact", "持有违禁词条")

    # 列表：PII 脱敏 + safety 摘要（不含原文）；正常记忆原样
    lst = memories_service.list_memories(uid, "user", 50)
    masked = next(m for m in lst["memories"] if "[手机号已脱敏]" in m["content"])
    assert masked["safety"]["action"] == "mask" and masked["safety"]["hits"].get("mobile") == 1
    assert "13812345678" not in json.dumps(lst, ensure_ascii=False, default=str)
    assert any(m["content"] == "喜欢简洁回答" and "safety" not in m for m in lst["memories"])

    # 词表输出拦截：单条替换固定占位文案，不删库
    monkeypatch.setattr(settings, "content_blocklist", "违禁词条")
    lst2 = memories_service.list_memories(uid, "user", 50)
    blocked = next(m for m in lst2["memories"] if m["content"] == C.BLOCKED_MEMORY_TEXT)
    assert blocked["safety"]["action"] == "block" and blocked["safety"]["reason"] == "blocklist"
    assert "违禁词条" not in json.dumps(lst2, ensure_ascii=False, default=str)
    raw = repo.list_memories(uid, "user", limit=50)
    assert any("违禁词条" in m["content"] for m in raw), "库内原文不删除，仅返回时隐藏"

    # 注入提示词（format_memories）：同样脱敏 / 跳过被拦截项
    block = mem.format_memories(lst2["memories"])
    assert "违禁词条" not in block and "13812345678" not in block
    assert "[手机号已脱敏]" in block and "喜欢简洁回答" in block

    # 写入侧闸门：_gate_memory_text（mask 脱敏 / block 返回 None 不写入）
    monkeypatch.setattr(settings, "content_blocklist", "")
    monkeypatch.setattr(settings, "pii_output_action", "mask")
    assert mem._gate_memory_text("邮箱 a@b.com 是我的", uid) == "邮箱 [邮箱已脱敏] 是我的"
    assert mem._gate_memory_text("喜欢简洁回答", uid) == "喜欢简洁回答"
    monkeypatch.setattr(settings, "pii_output_action", "block")
    assert mem._gate_memory_text("电话13812345678", uid) is None

def test_task_result_replay_goes_through_output_gate(monkeypatch):
    """D8-9 补口：异步任务历史结果重放（GET /v1/tasks/{id} 等）按当前策略重过输出闸门。

    - mask：返回脱敏内容 + meta.safety.output，库内原始 result 不动；
    - block（词表 / 输出 PII=block）：返回固定拦截文案，审计 content_blocked 不含原文；
    - 正常内容原样返回、不注入 safety。
    """
    from fastapi.testclient import TestClient
    from src.api.server import app
    from src.config import settings
    from src.db import repo
    from src.governance import content as C
    from src.services import tasks_service

    created = repo.create_user("任务回放员工", "employee")
    u = created["user"]
    api_key = created["api_key"]
    uid = u["id"]
    sid = repo.create_session(uid, "t")["id"]
    tid = repo.create_task(uid, sid, "research", "调研")["id"]
    raw = {"content": "客户电话 13812345678 请回电", "meta": {"ok": True}, "tier": "research"}
    repo.update_task(tid, status="success", result=raw, error=None)

    # 1) 默认输出 mask：重放时脱敏；库里原文保留（策略放宽后可再看）
    row = asyncio.run(tasks_service.get_task(uid, tid))
    assert "13812345678" not in row["result"]["content"]
    assert "[手机号已脱敏]" in row["result"]["content"]
    assert row["result"]["meta"]["safety"]["output"]["action"] == "mask"
    assert row["result"]["meta"]["safety"]["output"]["hits"].get("mobile") == 1
    assert "13812345678" in repo.get_task(tid)["result"]["content"]
    # result 原 dict/meta 不被原地改写（返回副本）
    assert raw["content"] == "客户电话 13812345678 请回电" and "safety" not in raw["meta"]

    # 2) HTTP GET /v1/tasks/{id} 同样过闸门
    with TestClient(app) as client:
        r = client.get(f"/v1/tasks/{tid}", headers={"X-API-Key": api_key})
        assert r.status_code == 200, r.text
        assert "13812345678" not in r.json()["task"]["result"]["content"]
        assert "[手机号已脱敏]" in r.json()["task"]["result"]["content"]

    # 3) 策略收紧为输出 block：历史结果重放时变成固定拦截文案 + 审计（不含原文）
    monkeypatch.setattr(settings, "pii_output_action", "block")
    row2 = asyncio.run(tasks_service.get_task(uid, tid))
    assert row2["result"]["content"] == C.BLOCKED_OUTPUT_TEXT
    assert row2["result"]["meta"]["safety"]["output"]["action"] == "block"
    assert "13812345678" not in json.dumps(row2, ensure_ascii=False, default=str)
    blocks = [a for a in repo.list_audit(user_id=uid, limit=50, action="content_blocked")]
    assert blocks and "direction=output" in blocks[0]["detail"]
    assert "13812345678" not in json.dumps(blocks, ensure_ascii=False, default=str)
    # 库内原文仍不动
    assert "13812345678" in repo.get_task(tid)["result"]["content"]
    monkeypatch.setattr(settings, "pii_output_action", "mask")

    # 4) 违规词表收紧：同样在重放时拦截
    repo.update_task(tid, result={"content": "这里包含内部机密 字样", "meta": {}})
    monkeypatch.setattr(settings, "content_blocklist", "内部机密")
    row3 = asyncio.run(tasks_service.get_task(uid, tid))
    assert row3["result"]["content"] == C.BLOCKED_OUTPUT_TEXT
    assert "内部机密" not in json.dumps(row3, ensure_ascii=False, default=str)
    assert row3["result"]["meta"]["safety"]["output"]["reason"] == "blocklist"
    monkeypatch.setattr(settings, "content_blocklist", "")

    # 5) 正常内容原样返回、不注入 safety
    repo.update_task(tid, result={"content": "订单 SO-900188 已发货", "meta": {"ok": True}})
    row4 = asyncio.run(tasks_service.get_task(uid, tid))
    assert row4["result"]["content"] == "订单 SO-900188 已发货"
    assert "safety" not in (row4["result"].get("meta") or {})


def test_artifact_write_and_download_go_through_output_gate(monkeypatch):
    """D8-9 产物（write_document）补口：写入过输出闸门、下载按当前策略重判。

    - 写入 mask：落盘内容是脱敏后的（原文不进磁盘文件），返回带 safety；
    - 写入 block（输出 PII=block）：不落盘，返回 ok=False/blocked=True；
    - 历史产物（闸门上线前落盘的原文）下载时重判：mask → 返回脱敏文本；
      block（词表收紧）→ 451 且响应不含原文；
    - 磁盘原件不改写（保留可追溯性）。
    """
    import pathlib

    from fastapi.testclient import TestClient
    from src import context
    from src.api.server import app
    from src.capabilities.files import write_document
    from src.config import settings
    from src.db import repo
    from src.identity.namespace import storage_dir

    created = repo.create_user("产物闸门员工", "employee")
    uid = created["user"]["id"]
    api_key = created["api_key"]
    sid = repo.create_session(uid, "t")["id"]
    room = pathlib.Path(storage_dir(settings.storage_root, uid, sid))

    # 1) 写入默认 mask：文件里只出现脱敏占位符，原文不落盘
    with context.bind(user_id=uid, session_id=sid):
        out = write_document.func("report.md", "客户回访", "客户电话 13812345678 请回电")
    assert out["ok"] is True
    assert out["safety"]["action"] == "mask"
    assert out["safety"]["hits"].get("mobile") == 1
    txt = (room / out["filename"]).read_text(encoding="utf-8")
    assert "13812345678" not in txt and "[手机号已脱敏]" in txt

    # 2) 策略收紧为输出 PII=block：写入被拦截、不落盘
    monkeypatch.setattr(settings, "pii_output_action", "block")
    with context.bind(user_id=uid, session_id=sid):
        out2 = write_document.func("report2.md", "t", "电话 13812345678")
    assert out2["ok"] is False and out2.get("blocked") is True
    assert "13812345678" not in json.dumps(out2, ensure_ascii=False, default=str)
    assert not (room / "report2.md").exists()
    monkeypatch.setattr(settings, "pii_output_action", "mask")

    # 3) 历史产物（闸门上线前写入的原文）：下载时按当前策略重判为脱敏；磁盘原件不动
    legacy = room / "legacy.md"
    legacy.write_text("# 旧产物\n\n身份证 11010519491231002X\n", encoding="utf-8")
    with TestClient(app) as client:
        h = {"X-API-Key": api_key}
        r = client.get(f"/v1/sessions/{sid}/artifacts/legacy.md", headers=h)
        assert r.status_code == 200, r.text
        assert "11010519491231002X" not in r.text
        assert "[身份证号已脱敏]" in r.text
        assert "text/markdown" in r.headers.get("content-type", "")
        assert "attachment" in r.headers.get("content-disposition", "")
        assert "11010519491231002X" in legacy.read_text(encoding="utf-8")

        # 4) 词表收紧 → 下载 451 固定提示，响应不含命中词
        (room / "bad.md").write_text("# 含内部机密字样", encoding="utf-8")
        monkeypatch.setattr(settings, "content_blocklist", "内部机密")
        r2 = client.get(f"/v1/sessions/{sid}/artifacts/bad.md", headers=h)
        assert r2.status_code == 451
        assert "内部机密" not in r2.text
        monkeypatch.setattr(settings, "content_blocklist", "")

        # 5) 正常内容原样下载、不带 safety 副作用
        (room / "plain.md").write_text("# 正常文档\n\n订单 SO-900188 已发货\n", encoding="utf-8")
        r3 = client.get(f"/v1/sessions/{sid}/artifacts/plain.md", headers=h)
        assert r3.status_code == 200
        assert "订单 SO-900188 已发货" in r3.text
