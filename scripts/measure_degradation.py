# -*- coding: utf-8 -*-
"""降级与熔断的**故障期收益**量化（此前一直标着"未实测"的那一项）。

## 这份脚本回答的问题

    「你写了三态熔断 + 主备切换 + 502 演练，那**故障真的发生时，救回了多少请求**？」

已有的证据只覆盖两半：
- B2 基线（无熔断 87.80% vs 89.78%）证明的是「**平时无感**」；
- L3 11/11 证明的是「**机制断言正确**」。
两半拼起来仍然缺中间那块：故障期到底有没有服务降级能力。

## 怎么测

在 127.0.0.1 起一个 mock OpenAI 端点，让它**稳定返回 500**，冒充"主供应商挂了"。
然后把主链路 base_url 指向它，跑同一批请求，两组对照：

| 组 | 主链路 | 备用链路 | 预期 |
|---|---|---|---|
| A | mock-500 | **关** | 全部失败 → 成功率 0% |
| B | mock-500 | 开（真实百炼 qwen-max） | 备用接管 → 成功率 100% |

同时记录：单次失败耗时（重试 + 退避）、熔断打开后的快速失败耗时。

## 为什么值得测的是"请求级"而不是"端到端任务级"

端到端要把 30 道题整图跑一遍（每题 20~140s），故障注入下还要跑两轮，成本 1.5 小时起，
而**故障期的可用性完全由 LLM 调用层决定** —— 工具层、检索层不依赖供应商。
所以直接压 LLM 调用层，30 次请求 5 分钟内出结论，且归因干净。

用法：
    python scripts/measure_degradation.py --group A --n 30 --out .data/degradation_A.json
    python scripts/measure_degradation.py --group B --n 30 --out .data/degradation_B.json

🔴 必须在两个**独立进程**里跑：供应商链在 import config 时按环境变量固化。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import statistics
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

MOCK_PORT = int(os.getenv("MOCK_PORT", "18765"))
MOCK_HITS = {"n": 0, "by_path": {}}


class _Fail500(BaseHTTPRequestHandler):
    """永远 500 —— 模拟主供应商整体不可用（不是偶发超时，是持续故障）。"""

    def do_POST(self):                       # noqa: N802
        MOCK_HITS["n"] += 1
        MOCK_HITS["by_path"][self.path] = MOCK_HITS["by_path"].get(self.path, 0) + 1
        self.send_response(500)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"error":{"message":"mock upstream 500","type":"server_error"}}')

    def log_message(self, *a):               # 静音 access log
        pass


def _start_mock() -> HTTPServer:
    srv = HTTPServer(("127.0.0.1", MOCK_PORT), _Fail500)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--group", choices=["A", "B"], required=True)
    ap.add_argument("--n", type=int, default=30)
    ap.add_argument("--out", default="")
    args = ap.parse_args()

    _start_mock()
    time.sleep(0.3)

    # 🔴 环境变量必须在 import config 之前设好：供应商链是 import 时固化的。
    os.environ["MJ_LLM_BASE_URL"] = f"http://127.0.0.1:{MOCK_PORT}/v1"
    os.environ["MJ_LLM_API_KEY"] = "sk-mock-fault-injection"
    os.environ["MJ_LLM_MODEL"] = "mock-primary-down"
    os.environ["MJ_LLM_MAX_RETRIES"] = "2"
    os.environ["MJ_LLM_CIRCUIT_ENABLED"] = "1"
    os.environ["MJ_LLM_CIRCUIT_THRESHOLD"] = "3"
    os.environ["MJ_LLM_CIRCUIT_COOLDOWN_SEC"] = "30"
    if args.group == "A":
        os.environ["MJ_LLM_FALLBACK_ENABLED"] = "0"

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from src.config import settings                      # noqa: E402
    from src.llm import chat as C                        # noqa: E402
    from src.llm import providers as P                   # noqa: E402

    chain = P.chain()
    print(f"[group {args.group}] 供应商链: "
          + " → ".join(f"{p.name}/{p.model}@{p.base_url}" for p in chain))
    if not chain:
        print("❌ 供应商链为空"); return 1

    msgs = [{"role": "user", "content": "只回复两个字：收到"}]

    async def run() -> dict:
        rows = []
        # 先打 3 次把熔断器打到 open（threshold=3），再继续采样观察快速失败
        for i in range(args.n):
            t0 = time.perf_counter()
            ok, served, err = False, "", ""
            try:
                text, prov = await C.chat_with_provider(msgs, temperature=0,
                                                        max_tokens=8, timeout=30)
                ok, served = True, f"{prov.name}/{prov.model}"
            except Exception as e:                        # noqa: BLE001
                err = f"{type(e).__name__}: {str(e)[:90]}"
            dt = (time.perf_counter() - t0) * 1000
            rows.append({"i": i, "ok": ok, "served": served,
                         "ms": round(dt, 1), "err": err})
            print(f"  [{i+1:02d}/{args.n}] {'OK ' if ok else 'ERR'} "
                  f"{dt:7.1f}ms  {served or err[:60]}")
        return {"rows": rows}

    res = asyncio.run(run())
    rows = res["rows"]
    ok_rows = [r for r in rows if r["ok"]]
    fail_rows = [r for r in rows if not r["ok"]]

    def pct(rs, p):
        return round(statistics.quantiles([r["ms"] for r in rs], n=100)[p - 1], 1) \
            if len(rs) >= 2 else (round(rs[0]["ms"], 1) if rs else None)

    summary = {
        "group": args.group,
        "n": args.n,
        "chain": [f"{p.name}/{p.model}" for p in chain],
        "mock_hits": MOCK_HITS["n"],
        "success": len(ok_rows),
        "success_rate": round(len(ok_rows) / len(rows) * 100, 2),
        "served_by": sorted({r["served"] for r in ok_rows if r["served"]}),
        # 故障期延迟：失败请求的耗时分布 = 用户真实等待时长
        "fail_p50_ms": pct(fail_rows, 50), "fail_p95_ms": pct(fail_rows, 95),
        "ok_p50_ms": pct(ok_rows, 50), "ok_p95_ms": pct(ok_rows, 95),
        "first3_fail_ms": [r["ms"] for r in rows[:3]],
        "tail_fail_ms": [r["ms"] for r in fail_rows[-5:]],
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    print("\n=== 汇总 ===")
    for k in ("success_rate", "served_by", "fail_p50_ms", "fail_p95_ms",
              "ok_p50_ms", "ok_p95_ms", "mock_hits"):
        print(f"  {k}: {summary[k]}")

    out = args.out or f".data/degradation_{args.group}.json"
    Path(out).parent.mkdir(parents=True, exist_ok=True)
    Path(out).write_text(json.dumps({"summary": summary, "rows": rows},
                                    ensure_ascii=False, indent=2), encoding="utf-8")
    print("报告:", out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
