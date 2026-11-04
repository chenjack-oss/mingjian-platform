# -*- coding: utf-8 -*-
"""QPS / 并发延迟探测 v2 —— 升级版（多档位 + 拐点标注 + 吞吐 + 报告）

在 probe_qps.py 基础上的升级，补齐四个缺口：
1. **多档位**：一次跑多个档位（direct 快模型 vs auto 推理模型），横向对比。
2. **拐点自动标注**：QPS 随并发增长到某点「不再涨 / 成功率跌破阈值」即拐点。
   拐点比峰值更有工程价值 —— 它告诉你"并发加到多少开始白烧钱"。
3. **吞吐**：从响应的 meta.usage 提取 output_tokens，算 token/s（模型吞吐）。
4. **报告**：除 JSON 外，自动生成 markdown 报告（含拐点结论、延迟分布）。

⚠️ 线上压测烧钱提醒：auto 档是 deepseek-v4-pro（推理模型，贵），
   建议小请求量（并发 5、请求 10）拿量级即可，别扫满档。
   direct 档是 deepseek-flash（便宜），可以放心扫并发档 10/20/50/100。

用法：
    # direct 档扫满（便宜，放心压）
    python scripts/probe_qps_v2.py --base http://127.0.0.1:8080 --key mj_xxx \
        --tiers direct --concurrency 10,20,50,100 --requests 20 --out report.json

    # direct + auto 对比（auto 小压）
    python scripts/probe_qps_v2.py --base http://127.0.0.1:8080 --key mj_xxx \
        --tiers direct,auto --concurrency 10,20 --requests 10 --out report.json
"""
import argparse
import asyncio
import json
import statistics
import time
from collections import Counter

import httpx

PROMPT = "用一句话解释什么是向量检索（第{i}次）"


def pct(vals, q):
    if not vals:
        return 0.0
    vals = sorted(vals)
    k = int(round((len(vals) - 1) * q))
    return vals[k]


async def one(client, base, key, sid, tier, i, sem, timeout):
    payload = {"content": PROMPT.format(i=i), "tier": tier}
    headers = {} if key in ("", "anonymous") else {"X-API-Key": key}
    async with sem:
        t0 = time.perf_counter()
        try:
            r = await client.post(
                f"{base}/v1/sessions/{sid}/messages",
                json=payload,
                headers=headers,
                timeout=timeout,
            )
            dt = (time.perf_counter() - t0) * 1000
            if r.status_code == 200:
                d = r.json()
                meta = d.get("meta") or {}
                usage = meta.get("usage") or {}
                out_tok = int(usage.get("output_tokens", 0))
                return ("ok", dt, float(meta.get("elapsed_sec", 0)) * 1000, out_tok)
            return (f"http_{r.status_code}", dt, 0, 0)
        except httpx.TimeoutException:
            return ("timeout", (time.perf_counter() - t0) * 1000, 0, 0)
        except Exception as e:
            return (f"err_{type(e).__name__}", (time.perf_counter() - t0) * 1000, 0, 0)


async def run_level(base, key, sid, tier, conc, n, timeout):
    sem = asyncio.Semaphore(conc)
    async with httpx.AsyncClient(trust_env=False) as client:
        # 预热：冷启动的图装配 / MCP 首连不计入
        await asyncio.gather(*[one(client, base, key, sid, tier, -1, sem, timeout)
                               for _ in range(min(2, conc))])
        t0 = time.perf_counter()
        results = await asyncio.gather(
            *[one(client, base, key, sid, tier, i, sem, timeout) for i in range(n)])
        wall = time.perf_counter() - t0

    kinds = Counter(r[0] for r in results)
    lat = [r[1] for r in results if r[0] == "ok"]
    srv = [r[2] for r in results if r[0] == "ok" and r[2] > 0]
    toks = [r[3] for r in results if r[0] == "ok" and r[3] > 0]
    ok = kinds.get("ok", 0)
    # 吞吐：output tokens / wall（模型生成吞吐，不是 QPS）
    tok_per_s = round(sum(toks) / wall, 1) if wall > 0 else 0
    return {
        "concurrency": conc,
        "requests": n,
        "success": ok,
        "failed": n - ok,
        "success_rate": round(ok / n, 3) if n else 0,
        "failure_breakdown": dict(kinds),
        "wall_sec": round(wall, 2),
        "qps": round(ok / wall, 3) if wall > 0 else 0,
        "output_tokens_total": sum(toks),
        "throughput_tok_s": tok_per_s,
        "latency_ms": {
            "p50": round(pct(lat, 0.5), 1),
            "p95": round(pct(lat, 0.95), 1),
            "p99": round(pct(lat, 0.99), 1),
            "max": round(max(lat), 1) if lat else 0,
            "mean": round(statistics.mean(lat), 1) if lat else 0,
        },
        "server_reported_ms": {
            "p50": round(pct(srv, 0.5), 1) if srv else 0,
            "p95": round(pct(srv, 0.95), 1) if srv else 0,
        },
    }


def find_knee(rows, success_threshold=0.95, qps_growth_threshold=0.10):
    """自动标拐点。

    拐点定义：从这一档开始，满足任一条件：
    1. 成功率跌破 threshold（开始大量失败/超时/限流）
    2. QPS 相比上一档的增长 < qps_growth_threshold（并发加了但 QPS 涨不动了，
       说明已到吞吐上限，再加并发只是让每个请求更慢）

    返回 (拐点并发, 原因) 或 (None, 原因)。
    """
    if len(rows) < 2:
        return None, "样本不足，无法判拐点"
    for i in range(1, len(rows)):
        prev, cur = rows[i - 1], rows[i]
        if cur["success_rate"] < success_threshold:
            return cur["concurrency"], (
                f"成功率跌破 {success_threshold*100:.0f}%（{cur['success_rate']*100:.1f}%）"
                f"，失败 {cur['failure_breakdown']}")
        if prev["qps"] > 0:
            growth = (cur["qps"] - prev["qps"]) / prev["qps"]
            if growth < qps_growth_threshold:
                return cur["concurrency"], (
                    f"QPS 增长放缓（{prev['qps']}→{cur['qps']}，仅 +{growth*100:.1f}%）"
                    f"，接近吞吐上限")
    return None, "未出现拐点（并发加到最大仍线性增长）"


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:8080")
    ap.add_argument("--key", required=True)
    ap.add_argument("--tiers", default="direct", help="逗号分隔，如 direct,auto")
    ap.add_argument("--concurrency", default="10,20,50,100")
    ap.add_argument("--requests", type=int, default=20)
    ap.add_argument("--timeout", type=float, default=180)
    ap.add_argument("--prompt", default="用一句话解释什么是向量检索（第{i}次）")
    ap.add_argument("--out", default="")
    a = ap.parse_args()
    global PROMPT
    PROMPT = a.prompt

    hdrs = {} if a.key in ("", "anonymous") else {"X-API-Key": a.key}
    async with httpx.AsyncClient(trust_env=False) as c:
        r = await c.post(f"{a.base}/v1/sessions", json={"title": "qps"},
                         headers=hdrs, timeout=30)
        r.raise_for_status()
        sid = r.json()["session"]["id"]
        health = (await c.get(f"{a.base}/health", timeout=30)).json()

    print(f"会话={sid}")
    print("health:", json.dumps(health, ensure_ascii=False)[:300])

    all_tiers = {}
    for tier in [x.strip() for x in a.tiers.split(",") if x.strip()]:
        print(f"\n===== 档位 {tier} =====")
        rows = []
        for conc in [int(x) for x in a.concurrency.split(",")]:
            row = await run_level(a.base, a.key, sid, tier, conc, a.requests, a.timeout)
            rows.append(row)
            print(f"  并发 {conc:>3}: QPS={row['qps']:<7} 成功{row['success']}/{row['requests']} "
                  f"p50={row['latency_ms']['p50']}ms p95={row['latency_ms']['p95']}ms "
                  f"p99={row['latency_ms']['p99']}ms 吞吐={row['throughput_tok_s']}tok/s "
                  f"失败={row['failure_breakdown']}")
        knee_conc, knee_reason = find_knee(rows)
        print(f"  → 拐点: {knee_conc if knee_conc else '无'}（{knee_reason}）")
        all_tiers[tier] = {
            "levels": rows,
            "knee_concurrency": knee_conc,
            "knee_reason": knee_reason,
        }

    out = {
        "base": a.base,
        "prompt": PROMPT,
        "health": health,
        "tiers": all_tiers,
        "measured_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    txt = json.dumps(out, ensure_ascii=False, indent=2)
    if a.out:
        open(a.out, "w", encoding="utf-8").write(txt)
        print(f"\nsaved {a.out}")
        # 生成 markdown 报告
        md_path = a.out.rsplit(".", 1)[0] + ".md"
        _write_report(out, md_path)
        print(f"saved {md_path}")
    print("\n--- JSON ---\n" + txt)


def _write_report(out, md_path):
    lines = ["# 明辨平台 QPS 压测报告",
             "",
             f"- 压测时间：{out['measured_at']}",
             f"- 环境：{out['base']}",
             f"- 提示词：{out['prompt']}",
             ""]
    for tier, t in out["tiers"].items():
        lines.append(f"## 档位 {tier}")
        lines.append("")
        lines.append("| 并发 | QPS | 成功率 | p50 | p95 | p99 | max | 吞吐 tok/s | 失败 |")
        lines.append("|---|---|---|---|---|---|---|---|---|")
        for r in t["levels"]:
            lines.append(
                f"| {r['concurrency']} | {r['qps']} | {r['success_rate']*100:.0f}% "
                f"| {r['latency_ms']['p50']}ms | {r['latency_ms']['p95']}ms "
                f"| {r['latency_ms']['p99']}ms | {r['latency_ms']['max']}ms "
                f"| {r['throughput_tok_s']} | {r['failure_breakdown']} |")
        lines.append("")
        lines.append(f"**拐点**：并发 {t['knee_concurrency'] if t['knee_concurrency'] else '无'} —— {t['knee_reason']}")
        lines.append("")
    open(md_path, "w", encoding="utf-8").write("\n".join(lines))


if __name__ == "__main__":
    asyncio.run(main())
