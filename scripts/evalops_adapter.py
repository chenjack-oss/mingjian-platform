# -*- coding: utf-8 -*-
"""明辨侧唯一保留的评测入口：evalops HTTP 适配器契约（D10）。

定位：**被测系统不该自带裁判**。
  - 评测集 / judge / 指标口径 / 门禁策略 / 趋势 / 豁免全部归 evalops 中台；
  - 明辨这边只负责一件事：把 HTTP 契约稳定地暴露出来，让 evalops 的
    `infrastructure/adapters/mingjian_http.py`（零侵入 ACL）能稳定调用。
  - 本脚本不再评审回答质量，只做两件事：
      1. `manifest`：输出适配器清单（端点、必填响应字段、tier 列表、环境变量、
         以及门禁/基线/报告在明辨仓库的落点），可 `--write` 落盘；
      2. `contract`：对一个运行中的明辨实例做契约自检 —— 建临时会话 → 发一条
         `direct` 消息 → 校验 evalops 适配器读取的字段齐全且类型正确 → 删会话。
         只回答「契约还成立吗」，不回答「答得好不好」。

用法：
    python scripts/evalops_adapter.py manifest [--write evals/adapter_manifest.json]
    python scripts/evalops_adapter.py contract --base-url http://127.0.0.1:8765 \
        [--api-key mj_xxx] [--timeout 120]

契约自检的 Key 也可以走环境变量 MINGJIAN_API_KEY（与 evalops 侧一致）。
退出码：contract 通过 0 / 不通过 1；manifest 恒 0。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional

SCHEMA_VERSION = "mingjian.evalops_adapter.v1"
SUBJECT = "mingjian"
HARNESS = "mingjian_http"
TIERS = ["direct", "tool", "rag", "research"]
ARTIFACTS = {
    "baseline_report": "evals/evalops_baseline_mingjian.json",
    "current_report": "evals/evalops_report_mingjian.json",
    "gate_policy": "evals/gate_policy_mingjian.json",
    "gate_script": "scripts/evalops_gate.py",
}
# evalops 适配器实际读取的响应字段（改这些字段 = 破坏适配器契约，必须跑 contract 自检）
MESSAGE_REQUIRED_FIELDS = {
    "session_id": "str",
    "message_id": "int",
    "tier": "str",
    "content": "str",
    "tools_used": "list",
    "meta": "dict",
}
META_REQUIRED_FIELDS = {
    "ok": "bool",
    "model": "str",
    "usage": "dict",
}


def manifest() -> Dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "subject": SUBJECT,
        "harness": HARNESS,
        "owner": {
            "evaluation": "evalops（评测即服务：数据集 / judge / 指标口径 / 门禁 / 趋势）",
            "system": "明辨只承诺 HTTP 契约与产物落点（本清单）",
        },
        "connection": {
            "base_url_env": "EVALOPS_MINGJIAN_URL",
            "default_base_url": "http://127.0.0.1:8765",
            "api_key_env": "MINGJIAN_API_KEY",
            "auth_header": "Authorization: Bearer <key> 或 X-API-Key: <key>",
            "note": "本地 httpx 必须 trust_env=False（本地地址不走系统代理）；"
                    "经 nginx 暴露时 base_url 带 /mj 前缀（POST 未匹配路由返回 405）",
        },
        "tiers": TIERS,
        "endpoints": {
            "create_session": {"method": "POST", "path": "/v1/sessions",
                               "request": ["title", "preferred_tier"]},
            "send_message": {"method": "POST", "path": "/v1/sessions/{session_id}/messages",
                             "request": ["content", "tier", "model?", "effort?"]},
            "get_session": {"method": "GET", "path": "/v1/sessions/{session_id}"},
            "delete_session": {"method": "DELETE", "path": "/v1/sessions/{session_id}"},
        },
        "session_required_fields": {"session": "dict", "session.id": "str"},
        "message_required_fields": MESSAGE_REQUIRED_FIELDS,
        "meta_required_fields": META_REQUIRED_FIELDS,
        "artifacts": ARTIFACTS,
        "contract_check": "python scripts/evalops_adapter.py contract --base-url <url> --api-key <key>",
        "gate_check": "python scripts/evalops_gate.py --policy evals/gate_policy_mingjian.json "
                      "--report evals/evalops_report_mingjian.json "
                      "--baseline evals/evalops_baseline_mingjian.json",
        "notes": [
            "评测执行：evalops `scripts/09_run_mingjian.py` 用 HTTP 适配器零侵入调用本服务，"
            "产出 evalops.v1 报告（schema_version / snapshot_fp / dataset_version / summary.metrics）",
            "明辨仓内的 e2e_eval.py / measure_tools_v2.py / run_eval.py / baseline_eval.py / "
            "regression_gate.py 自 D10 起归档为历史脚本，不再作为评测口径与 CI 门禁来源",
            "质量结论只以 evalops 报告为准；本脚本不计算质量指标",
        ],
    }


def _type_ok(val: Any, t: str) -> bool:
    if t == "str":
        return isinstance(val, str)
    if t == "int":
        return isinstance(val, int) and not isinstance(val, bool)
    if t == "bool":
        return isinstance(val, bool)
    if t == "list":
        return isinstance(val, list)
    if t == "dict":
        return isinstance(val, dict)
    return False


def validate_session_response(payload: Any) -> List[str]:
    issues: List[str] = []
    if not isinstance(payload, dict):
        return ["创建会话响应不是 JSON 对象"]
    sess = payload.get("session")
    if not isinstance(sess, dict):
        issues.append("缺少 session 对象")
    elif not isinstance(sess.get("id"), str) or not sess.get("id"):
        issues.append("session.id 缺失或不是非空字符串")
    if "thread_id" in payload and not isinstance(payload["thread_id"], str):
        issues.append("thread_id 应为字符串")
    return issues


def validate_message_response(payload: Any) -> List[str]:
    """校验 evalops 适配器依赖的消息响应契约；返回问题列表（空=通过）。"""
    issues: List[str] = []
    if not isinstance(payload, dict):
        return ["消息响应不是 JSON 对象"]
    for key, t in MESSAGE_REQUIRED_FIELDS.items():
        if key not in payload:
            issues.append(f"缺少字段 {key}")
        elif not _type_ok(payload[key], t):
            issues.append(f"字段 {key} 类型应为 {t}（实际 {type(payload[key]).__name__}）")
    meta = payload.get("meta")
    if isinstance(meta, dict):
        for key, t in META_REQUIRED_FIELDS.items():
            if key not in meta:
                issues.append(f"缺少字段 meta.{key}")
            elif not _type_ok(meta[key], t):
                issues.append(f"字段 meta.{key} 类型应为 {t}（实际 {type(meta[key]).__name__}）")
        usage = meta.get("usage")
        if isinstance(usage, dict) and usage:
            # 有 usage 时确保 token 字段是数值（成本核算/账本依赖）
            for k in ("input_tokens", "output_tokens", "total_tokens"):
                if k in usage and not isinstance(usage[k], (int, float)):
                    issues.append(f"meta.usage.{k} 应为数值")
    if isinstance(payload.get("tools_used"), list):
        if any(not isinstance(t, str) for t in payload["tools_used"]):
            issues.append("tools_used 的元素应全为字符串")
    return issues


def _request(base_url: str, method: str, path: str, api_key: str = "",
             body: Optional[Dict[str, Any]] = None, timeout: float = 120.0):
    url = base_url.rstrip("/") + path
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    # trust_env=False 等价物：本机/内网地址不走系统代理（与 evalops httpx 适配器同一约定）
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        try:
            payload = json.loads(raw) if raw else {}
        except Exception:       # noqa: BLE001
            payload = {"raw": raw[:300]}
        return e.code, payload


def run_contract(base_url: str, api_key: str = "", timeout: float = 120.0,
                 message: str = "1+1等于几？只回答中文数字") -> Dict[str, Any]:
    """对运行中的明辨执行契约自检（建会话 → direct 消息 → 查会话 → 删会话）。"""
    t0 = time.perf_counter()
    checks: List[Dict[str, Any]] = []
    issues: List[str] = []
    sid = ""

    def _check(name: str, ok: bool, detail: str = "") -> None:
        checks.append({"name": name, "ok": bool(ok), "detail": detail})
        if not ok:
            issues.append(f"{name}: {detail}" if detail else name)

    try:
        st, d = _request(base_url, "POST", "/v1/sessions", api_key,
                         {"title": "evalops-contract-check", "preferred_tier": "direct"}, timeout)
        sess_issues = validate_session_response(d)
        _check("create_session", st == 200 and not sess_issues,
               f"HTTP {st}" + (f"; {sess_issues}" if sess_issues else ""))
        if isinstance(d, dict) and isinstance(d.get("session"), dict):
            sid = str(d["session"].get("id") or "")
        if sid:
            t1 = time.perf_counter()
            st, d = _request(base_url, "POST", f"/v1/sessions/{sid}/messages", api_key,
                             {"content": message, "tier": "direct"}, timeout)
            msg_issues = validate_message_response(d)
            elapsed = round(time.perf_counter() - t1, 3)
            _check("send_message_contract", st == 200 and not msg_issues,
                   f"HTTP {st}; {elapsed}s" + (f"; {msg_issues}" if msg_issues else ""))
            if isinstance(d, dict) and isinstance(d.get("content"), str):
                _check("answer_non_empty", bool(d["content"].strip()),
                       f"len={len(d['content'])}")
            st, d = _request(base_url, "GET", f"/v1/sessions/{sid}", api_key, None, timeout)
            msgs = d.get("messages") if isinstance(d, dict) else None
            _check("get_session", st == 200 and isinstance(msgs, list) and len(msgs) >= 1,
                   f"HTTP {st}; messages={len(msgs) if isinstance(msgs, list) else 'n/a'}")
    except Exception as e:      # noqa: BLE001 网络/超时统一记为契约失败
        issues.append(f"exception: {type(e).__name__}: {e}")
    finally:
        if sid:
            try:
                st, _ = _request(base_url, "DELETE", f"/v1/sessions/{sid}", api_key, None, timeout)
                _check("delete_session", st == 200, f"HTTP {st}")
            except Exception as e:      # noqa: BLE001
                _check("delete_session", False, f"{type(e).__name__}: {e}")

    return {
        "schema_version": SCHEMA_VERSION,
        "ok": not issues,
        "base_url": base_url,
        "elapsed_s": round(time.perf_counter() - t0, 3),
        "checks": checks,
        "issues": issues,
        "note": "只校验 evalops 适配器依赖的 HTTP 契约，不评价回答质量（质量口径归 evalops）",
    }


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="明辨 evalops 适配器契约（D10）")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p_man = sub.add_parser("manifest", help="输出适配器清单")
    p_man.add_argument("--write", default="", help="把清单写到指定 JSON 路径")
    p_con = sub.add_parser("contract", help="对运行中的明辨做契约自检")
    p_con.add_argument("--base-url", default=os.getenv("EVALOPS_MINGJIAN_URL",
                                                        "http://127.0.0.1:8765"))
    p_con.add_argument("--api-key", default=os.getenv("MINGJIAN_API_KEY", ""))
    p_con.add_argument("--timeout", type=float, default=120.0)
    args = ap.parse_args(argv)

    if args.cmd == "manifest":
        m = manifest()
        text = json.dumps(m, ensure_ascii=False, indent=2)
        print(text)
        if args.write:
            p = Path(args.write)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text + "\n", encoding="utf-8")
            print(f"\n已写入 {p}", file=sys.stderr)
        return 0

    res = run_contract(args.base_url, args.api_key, args.timeout)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
