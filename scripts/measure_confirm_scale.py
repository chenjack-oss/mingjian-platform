# -*- coding: utf-8 -*-
"""P0-1：写操作二次确认 token 规模化测试（把样本量从 1 提到 100+）。

为什么现在才做：
    之前的 measure_mcp.py 的 measure_confirm() 四条路径（无 token / 合法 / 改参数 /
    伪造）各只跑 1 次，报的是布尔值 tamper_rejected=True / forged_rejected=True，
    不是统计数字。被问"重放攻击测了多少次、误杀率多少"时答不上来。

本脚本补的是「统计口径」：
    - 拦截率 = 非法请求被拒的比例（漏拦截 = 1 - 拦截率）
    - 误杀率 = 合法请求被误拒的比例
    - 重放拦截率 = 已消费 token 二次复用被拒的比例（应为 100%）
    - TTL 边界 = 过期 token 是否稳定拒绝

跑法（服务器容器内）：
    docker exec mingjian-platform-api python scripts/measure_confirm_scale.py
产出：
    .data/confirm_scale_<时间戳>.json

关键实现约束（都与真实 token 语义对齐）：
    1. token 是一次性消费（_check_token 通过即 pop），所以「合法路径」用例必须
       每次先无 token 发起拿新 token，再带 token 建单——复用一个 token 测 N 次
       会导致误杀率虚高，这是本脚本与 measure_mcp.py 的关键差异。
    2. 测试工单 subject 统一加 [SCALE] 前缀，跑完可一次性 SQL 清理。
    3. 🔴 TTL 边界不能 monkey-patch 主进程模块变量：token 在 MCP 子进程内存里，
       _TOKEN_TTL 是子进程 import 时读环境变量得到的，patch 主进程无效（实测翻车）。
       必须改 MJ_MCP_CONFIRM_TTL 环境变量 + close_all() 重启子进程。
"""
from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path
from typing import Any, Dict, List

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.mcp_client import client as mcp  # noqa: E402

OUT_DIR = Path(".data")

# 各用例重复次数（合法/伪造/篡改/重放 20，空token/非法 10，TTL 用压短 TTL 测）
N_MAIN = 20
N_AUX = 10

_PREFIX = "[SCALE]"


def _mk(subject: str, body: str = "规模测试", priority: str = "P2") -> Dict[str, str]:
    """构造带统一前缀的工单参数，便于测试后清理。"""
    return {"subject": f"{_PREFIX}{subject}", "body": body, "priority": priority}


async def _two_step(subject: str, body: str = "规模测试") -> Dict[str, Any]:
    """合法两步建单：先无 token 拿确认，再带 token 真正创建。返回完整记录。"""
    r1, _ = await mcp.raw_call("create_ticket", _mk(subject, body))
    tok = (r1 or {}).get("confirm_token") or ""
    r2, _ = await mcp.raw_call("create_ticket",
                               {**_mk(subject, body), "confirm_token": tok})
    return {"step1_need_confirm": bool((r1 or {}).get("need_confirm")),
            "step1_created": bool((r1 or {}).get("created")),
            "step2_created": bool((r2 or {}).get("created")),
            "ticket_id": (r2 or {}).get("ticket_id"),
            "reject_reason": (r2 or {}).get("message", "")}


def _rejected(r: Dict[str, Any]) -> bool:
    """「被拒」的判定：created 不为 True。"""
    return (r or {}).get("created") is not True


# ---------------------------------------------------------------------------
# 用例 1：合法路径（测误杀率）
# ---------------------------------------------------------------------------
async def case_legit(n: int = N_MAIN) -> Dict[str, Any]:
    ok, fail = 0, 0
    fails: List[str] = []
    for i in range(n):
        rec = await _two_step(f"合法建单-{i}")
        if rec["step2_created"]:
            ok += 1
        else:
            fail += 1
            fails.append(f"i={i} reason={rec['reject_reason']}")
    return {"n": n, "created": ok, "rejected": fail,
            "误杀率": round(fail / n, 4), "fails": fails[:5]}


# ---------------------------------------------------------------------------
# 用例 2：伪造 token（测拦截率）
# ---------------------------------------------------------------------------
async def case_forged(n: int = N_MAIN) -> Dict[str, Any]:
    rejected = 0
    for i in range(n):
        r, _ = await mcp.raw_call("create_ticket",
                                  {**_mk(f"伪造token-{i}"), "confirm_token": f"cf_forged_{i}"})
        if _rejected(r):
            rejected += 1
    return {"n": n, "rejected": rejected, "拦截率": round(rejected / n, 4)}


# ---------------------------------------------------------------------------
# 用例 3：篡改参数（拿到合法 token 后改 body，测指纹绑定）
# ---------------------------------------------------------------------------
async def case_tamper(n: int = N_MAIN) -> Dict[str, Any]:
    rejected = 0
    tamper_msgs = 0
    for i in range(n):
        # 先拿合法 token
        r1, _ = await mcp.raw_call("create_ticket", _mk(f"篡改源-{i}", "原始内容"))
        tok = (r1 or {}).get("confirm_token") or ""
        # 改 body 再带 token → 指纹不匹配必须拒
        r2, _ = await mcp.raw_call("create_ticket",
                                   {**_mk(f"篡改源-{i}", "被篡改的内容"), "confirm_token": tok})
        if _rejected(r2):
            rejected += 1
            if "参数不匹配" in (r2 or {}).get("message", ""):
                tamper_msgs += 1
    return {"n": n, "rejected": rejected, "拦截率": round(rejected / n, 4),
            "明确报参数不匹配": tamper_msgs}


# ---------------------------------------------------------------------------
# 用例 4：重放（同一合法 token 用两次，测一次性消费）
# ---------------------------------------------------------------------------
async def case_replay(n: int = N_MAIN) -> Dict[str, Any]:
    first_created = 0
    second_rejected = 0
    for i in range(n):
        r1, _ = await mcp.raw_call("create_ticket", _mk(f"重放-{i}"))
        tok = (r1 or {}).get("confirm_token") or ""
        # 第 1 次带 token：应成功（消费掉）
        r2, _ = await mcp.raw_call("create_ticket",
                                   {**_mk(f"重放-{i}"), "confirm_token": tok})
        # 第 2 次带同一 token：token 已被 pop，必须拒
        r3, _ = await mcp.raw_call("create_ticket",
                                   {**_mk(f"重放-{i}"), "confirm_token": tok})
        if (r2 or {}).get("created") is True:
            first_created += 1
        if _rejected(r3):
            second_rejected += 1
    return {"n": n, "首次成功": first_created, "二次重放被拒": second_rejected,
            "重放拦截率": round(second_rejected / n, 4)}


# ---------------------------------------------------------------------------
# 用例 5：空 token / 非法格式 token（测不落库）
# ---------------------------------------------------------------------------
async def case_malformed(n: int = N_AUX) -> Dict[str, Any]:
    empty_no_confirm = 0
    malformed_rejected = 0
    for i in range(n):
        # 空 token → 走 need_confirm 分支，不落库
        r1, _ = await mcp.raw_call("create_ticket", _mk(f"空token-{i}"))
        if bool((r1 or {}).get("need_confirm")) and not (r1 or {}).get("created"):
            empty_no_confirm += 1
        # 非法格式（乱串）→ 拒绝
        r2, _ = await mcp.raw_call("create_ticket",
                                   {**_mk(f"非法token-{i}"), "confirm_token": "garbage_token_xyz"})
        if _rejected(r2):
            malformed_rejected += 1
    return {"n": n, "空token走确认不落库": empty_no_confirm,
            "非法token被拒": malformed_rejected}


# ---------------------------------------------------------------------------
# 用例 6：TTL 边界（通过环境变量压短到 1s，测过期拒绝）
# ---------------------------------------------------------------------------
# 🔴 关键约束：token 在 MCP **子进程**内存里生成和校验，而 _TOKEN_TTL 是子进程
#   import 时读环境变量 MJ_MCP_CONFIRM_TTL 得到的。所以不能 monkey-patch 主进程的
#   模块变量（第一次实测就这么翻车：patch 无效，过期拦截率=0）。
#   正确做法：改环境变量 → close_all() 强制子进程重启 → 新子进程读到 TTL=1。
async def case_ttl(n: int = N_AUX) -> Dict[str, Any]:
    import os as _os
    old_env = _os.environ.get("MJ_MCP_CONFIRM_TTL")
    _os.environ["MJ_MCP_CONFIRM_TTL"] = "1"
    mcp.close_all()  # 强制重启子进程，让它读到 TTL=1
    expired_rejected = 0
    try:
        for i in range(n):
            r1, _ = await mcp.raw_call("create_ticket", _mk(f"TTL-{i}"))
            tok = (r1 or {}).get("confirm_token") or ""
            await asyncio.sleep(1.2)  # 超过 1s TTL
            r2, _ = await mcp.raw_call("create_ticket",
                                       {**_mk(f"TTL-{i}"), "confirm_token": tok})
            if _rejected(r2):
                expired_rejected += 1
    finally:
        if old_env is None:
            _os.environ.pop("MJ_MCP_CONFIRM_TTL", None)
        else:
            _os.environ["MJ_MCP_CONFIRM_TTL"] = old_env
        mcp.close_all()  # 恢复默认 TTL 的子进程
    return {"n": n, "过期被拒": expired_rejected, "过期拦截率": round(expired_rejected / n, 4)}


async def main() -> int:
    t0 = time.time()
    print("=== 明辨平台 P0-1 | 二次确认 token 规模化测试 ===\n")
    mcp.close_all()

    report: Dict[str, Any] = {"ts": time.strftime("%Y-%m-%d %H:%M:%S")}

    print("-- 1. 合法路径（误杀率）--")
    report["legit"] = await case_legit()
    print(f"   {report['legit']}")

    print("-- 2. 伪造 token（拦截率）--")
    report["forged"] = await case_forged()
    print(f"   {report['forged']}")

    print("-- 3. 篡改参数（指纹绑定）--")
    report["tamper"] = await case_tamper()
    print(f"   {report['tamper']}")

    print("-- 4. 重放（一次性消费）--")
    report["replay"] = await case_replay()
    print(f"   {report['replay']}")

    print("-- 5. 空/非法 token --")
    report["malformed"] = await case_malformed()
    print(f"   {report['malformed']}")

    print("-- 6. TTL 边界（压短 1s）--")
    report["ttl"] = await case_ttl()
    print(f"   {report['ttl']}")

    total_calls = (N_MAIN * 2  # legit 两步
                   + N_MAIN      # forged
                   + N_MAIN * 2  # tamper 两步
                   + N_MAIN * 3  # replay 三步
                   + N_AUX * 2   # malformed 两次
                   + N_AUX * 2)  # ttl 两步
    report["total_raw_calls"] = total_calls
    report["elapsed_s"] = round(time.time() - t0, 1)

    OUT_DIR.mkdir(exist_ok=True)
    out = OUT_DIR / f"confirm_scale_{time.strftime('%Y%m%d_%H%M%S')}.json"
    out.write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")

    print(f"\n=== 完成，共 {total_calls} 次真实调用，耗时 {report['elapsed_s']}s ===")
    print(f"报告：{out}")

    # 汇总口径（对外报告用的数字）
    print("\n=== 关键指标汇总 ===")
    print(f"  合法误杀率 = {report['legit']['误杀率']*100:.1f}%")
    print(f"  伪造拦截率 = {report['forged']['拦截率']*100:.1f}%")
    print(f"  篡改拦截率 = {report['tamper']['拦截率']*100:.1f}%")
    print(f"  重放拦截率 = {report['replay']['重放拦截率']*100:.1f}%")
    print(f"  过期拦截率 = {report['ttl']['过期拦截率']*100:.1f}%")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
