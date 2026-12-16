# -*- coding: utf-8 -*-
"""运营看板聚合（数据总览升级）。

数据来源全部是平台已有的客观记录，不造数：
  - messages.meta（assistant 消息）：ok/degradation/elapsed_sec/tools_used/sources/tier/model
  - usage：token_input / token_output / cache_hit 等记账
  - feedback：👍/👎 评价

口径说明（写清楚避免以后自己都说不清）：
  - success = 未标 ok=false 且 degradation 为空；其余都算 degraded（含 client_aborted）
  - P50/P95 用最近秩法（nearest-rank），样本 < 2 时 P95 直接取最大值
  - 来源覆盖率 = 有结构化 sources（或 evidence.citations>0）的回复 / 总回复
  - 日趋势按北京时间自然日分桶（UTC+8），窗口仍是「最近 N×24h」滚动
"""
from __future__ import annotations

import datetime as dt
import json
from collections import Counter
from typing import Any, Dict, List, Optional

from src.db import repo

_BEIJING = dt.timezone(dt.timedelta(hours=8))


def _parse_ts(v: Any) -> Optional[dt.datetime]:
    if isinstance(v, dt.datetime):
        return v if v.tzinfo else v.replace(tzinfo=dt.timezone.utc)
    if isinstance(v, str):
        try:
            d = dt.datetime.fromisoformat(v.replace("Z", "+00:00"))
            return d if d.tzinfo else d.replace(tzinfo=dt.timezone.utc)
        except ValueError:
            return None
    return None


def _meta_dict(raw: Any) -> Dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            d = json.loads(raw)
            return d if isinstance(d, dict) else {}
        except Exception:  # noqa: BLE001
            return {}
    return {}


def _pct(vals: List[float], p: float) -> Optional[float]:
    if not vals:
        return None
    s = sorted(vals)
    import math
    idx = max(0, min(len(s) - 1, int(math.ceil(p / 100.0 * len(s))) - 1))
    return round(float(s[idx]), 3)


def _has_sources(m: Dict[str, Any]) -> bool:
    if m.get("sources"):
        return True
    ev = m.get("evidence") or {}
    if isinstance(ev, dict):
        if ev.get("sources"):
            return True
        try:
            if int(ev.get("citations") or 0) > 0:
                return True
        except (TypeError, ValueError):
            pass
    return False


def collect(user_id: Optional[str] = None, days: int = 7) -> Dict[str, Any]:
    """汇总最近 days 天的运营指标。user_id 为 None 表示全平台（调用方负责校权）。"""
    days = max(1, min(int(days or 7), 90))
    now = dt.datetime.now(dt.timezone.utc)
    cutoff = now - dt.timedelta(days=days)

    rows = repo.ops_assistant_rows(cutoff, user_id=user_id)
    usage_rows = repo.ops_usage_rows(cutoff, user_id=user_id)
    fb = repo.ops_feedback_summary(cutoff, user_id=user_id)

    requests = len(rows)
    ok_count = 0
    degraded = 0
    degr_counter: Counter = Counter()
    latencies: List[float] = []          # 仅「成功且非深度调研」的对话延迟（P50/P95 口径）
    research_lat: List[float] = []       # 深度调研单独统计（异步长任务，不混进对话延迟）
    research_requests = 0
    research_ok = 0
    source_hits = 0
    tool_counter: Counter = Counter()
    tier_acc: Dict[str, Dict[str, Any]] = {}
    model_counter: Counter = Counter()
    active_users = set()

    # 北京时间日桶（覆盖最近 days 天，含今天）
    day_keys: List[str] = []
    today_bj = now.astimezone(_BEIJING).date()
    for i in range(days - 1, -1, -1):
        day_keys.append((today_bj - dt.timedelta(days=i)).strftime("%m-%d"))
    day_acc: Dict[str, Dict[str, Any]] = {
        k: {"date": k, "requests": 0, "degraded": 0, "_lat": [], "sources": 0}
        for k in day_keys
    }

    for r in rows:
        m = _meta_dict(r.get("meta"))
        active_users.add(r.get("user_id"))
        degr = str(m.get("degradation") or "").strip()
        is_ok = (m.get("ok") is not False) and not degr
        if is_ok:
            ok_count += 1
        else:
            degraded += 1
            degr_counter[degr or "unknown"] += 1

        try:
            sec = float(m.get("elapsed_sec") or 0)
        except (TypeError, ValueError):
            sec = 0.0

        has_src = _has_sources(m)
        if has_src:
            source_hits += 1

        tools = m.get("tools_used") or []
        if isinstance(tools, list):
            for t in tools:
                if t:
                    tool_counter[str(t)] += 1

        tier = str(r.get("tier") or ((m.get("decision") or {}) if isinstance(m.get("decision"), dict) else {}).get("tier") or "unknown")
        if tier == "research":
            research_requests += 1
            if is_ok:
                research_ok += 1
                if sec > 0:
                    research_lat.append(sec)
        elif is_ok and sec > 0:
            # 只把「成功且非研究」的回复计入对话延迟：中断/出错/研究任务不是「慢」，
            # 是「失败」或「另一种产品形态」，混进来会把 P95 拉成 70~200s 误导决策。
            latencies.append(sec)

        ta = tier_acc.setdefault(tier, {"requests": 0, "degraded": 0, "sources": 0, "_lat": []})
        ta["requests"] += 1
        if not is_ok:
            ta["degraded"] += 1
        if has_src:
            ta["sources"] += 1
        if is_ok and sec > 0:
            ta["_lat"].append(sec)

        model = str(m.get("model") or "").strip()
        if model:
            model_counter[model] += 1

        ts = _parse_ts(r.get("created_at"))
        if ts is not None:
            dk = ts.astimezone(_BEIJING).strftime("%m-%d")
            if dk in day_acc:
                day_acc[dk]["requests"] += 1
                if not is_ok:
                    day_acc[dk]["degraded"] += 1
                if has_src:
                    day_acc[dk]["sources"] += 1
                if is_ok and tier != "research" and sec > 0:
                    day_acc[dk]["_lat"].append(sec)

    usage = {str(r["kind"]): int(r["total"] or 0) for r in usage_rows}
    up, down = int(fb.get(1, 0)), int(fb.get(-1, 0))
    fb_total = up + down

    def _rate(n: int, d: int) -> Optional[float]:
        return round(n / d, 4) if d else None

    by_tier: Dict[str, Dict[str, Any]] = {}
    for t, a in tier_acc.items():
        lat = a.pop("_lat")
        by_tier[t] = {
            "requests": a["requests"],
            "success_rate": _rate(a["requests"] - a["degraded"], a["requests"]),
            "degraded": a["degraded"],
            "source_coverage": _rate(a["sources"], a["requests"]),
            "avg_sec": round(sum(lat) / len(lat), 2) if lat else None,
        }

    by_day: List[Dict[str, Any]] = []
    for k in day_keys:
        a = day_acc[k]
        lat = a["_lat"]
        by_day.append({
            "date": a["date"],
            "requests": a["requests"],
            "degraded": a["degraded"],
            "sources": a["sources"],
            "avg_sec": round(sum(lat) / len(lat), 2) if lat else None,
        })

    return {
        "scope": "self" if user_id else "all",
        "days": days,
        "generated_at": now.isoformat(),
        "overview": {
            "requests": requests,
            "active_users": len(active_users),
            "ok": ok_count,
            "degraded": degraded,
            "success_rate": _rate(ok_count, requests),
            "degraded_rate": _rate(degraded, requests),
            "avg_sec": round(sum(latencies) / len(latencies), 2) if latencies else None,
            "p50_sec": _pct(latencies, 50),
            "p95_sec": _pct(latencies, 95),
            "source_coverage": _rate(source_hits, requests),
            "cache_hits": usage.get("cache_hit", 0),
            "tokens_input": usage.get("token_input", 0),
            "tokens_output": usage.get("token_output", 0),
            # 透明口径：耗时只统计成功且非深度调研的回复（失败/中断/异步研究不混入分位）
            "latency_sample_n": len(latencies),
            "latency_basis": "successful_chat_excluding_research",
        },
        "research": {
            "requests": research_requests,
            "ok": research_ok,
            "degraded": research_requests - research_ok,
            "avg_sec": round(sum(research_lat) / len(research_lat), 2) if research_lat else None,
            "p50_sec": _pct(research_lat, 50),
            "p95_sec": _pct(research_lat, 95),
        },
        "feedback": {
            "up": up, "down": down, "total": fb_total,
            "positive_rate": _rate(up, fb_total),
        },
        "degradation_reasons": [
            {"code": c, "count": n} for c, n in degr_counter.most_common()
        ],
        "tools_top": [
            {"name": n, "count": c} for n, c in tool_counter.most_common(8)
        ],
        "models": [
            {"model": n, "count": c} for n, c in model_counter.most_common(10)
        ],
        "by_tier": by_tier,
        "by_day": by_day,
    }
