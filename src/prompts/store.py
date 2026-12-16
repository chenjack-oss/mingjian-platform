# -*- coding: utf-8 -*-
"""Prompt 资产版本库与灰度解析（D1-2，2026-12-16）。

## 数据模型（`prompt_versions` 表）

- 每个 `key` 是一份 Prompt 资产：`system.base` / `tier.{tool,rag,auto,research}` /
  `tier_prefetch.{auto,rag}`（目录与内置默认见 `src/prompts/builtin.py`）。
- 版本行**内容不可变**（只新增版本，不改旧内容）；状态机：
    draft      草稿：线上不可见，可灰度 / 可发布
    canary     灰度：按 `rollout_pct`（1~99）对确定性分桶的用户生效，每 key 至多 1 条
    production 生产：全量生效，每 key 至多 1 条（发布 / 回滚只改这一行的归属）
    archived   历史：被替换下来的版本，仍可查、可重新 promote 实现回滚
- 每 key 的「唯一 production / 唯一 canary」约束集中在下面的状态迁移函数里，
  用单事务保证一致性（SQLite 与 Postgres 的部分唯一索引语法不同，不依赖 DDL）。

## 灰度分桶（按人，不按请求）

`sha256(f"{bucket}:{key}")` 前 8 位十六进制 % 100 < rollout_pct 即命中。
- bucket = `user_id`：同一用户对同一 key 始终落在同一侧 —— 不会同一个会话里
  一会儿新 prompt 一会儿旧 prompt（体验与评测都不可接受）；
- 无用户上下文（脚本 / 启动预热 / 匿名）= 只看生产版本，不参与灰度。

## 解析与缓存

`resolve_prompt(key, bucket)` 走进程内 TTL 缓存（默认 5s，`MJ_PROMPT_CACHE_TTL` 可调）；
任何写操作（新建 / 发布 / 灰度 / 回滚）立刻清本进程缓存，**单进程即时生效、多 worker
≤TTL**（与语义缓存的失效口径一致）。

## 兜底（fail-open）

读库失败（表还没建 / DB 抖动 / 未知 key）一律回落 `builtin.py` 的内置默认并记
warning —— 提示词版本服务不可用不能把聊天主链路拖死；线上原始行为（内置 prompt）就是
最保守的安全退路。
"""
from __future__ import annotations

import datetime as dt
import hashlib
import os
import time
from typing import Any, Dict, List, Optional, Tuple

import sqlalchemy as sa

from src.db import engine as db
from src.db.engine import prompt_versions
from src.observe.logging_setup import get_logger
from src.prompts.builtin import BUILTIN_PROMPTS, PROMPT_KEYS

logger = get_logger(__name__)

_MAX_CONTENT = 20000
_MAX_NOTE = 256

# (db_url, key) -> (写入时刻 monotonic, 版本行列表)
# 缓存键含 db_url：测试会在同一进程里反复切换临时库，不带库标识会把上一个库的
# 版本行串到下一个用例里（生产只有单一库，这条只是隔离保险）。
_CACHE: Dict[Tuple[str, str], Tuple[float, List[Dict[str, Any]]]] = {}
_WARNED: set = set()


# ---------------------------------------------------------------------------
# 缓存 / 桶 / 基础工具
# ---------------------------------------------------------------------------
def _ttl() -> float:
    try:
        return max(0.0, float(os.getenv("MJ_PROMPT_CACHE_TTL", "5")))
    except (TypeError, ValueError):
        return 5.0


def clear_cache() -> None:
    """清进程内解析缓存（写操作与测试用）。"""
    _CACHE.clear()


def _now() -> float:
    return time.monotonic()


def _iso(v: Any) -> Any:
    return v.isoformat() if isinstance(v, dt.datetime) else v


def current_bucket() -> str:
    """请求级分桶键 = user_id（无用户上下文返回空串 → 只走生产版本）。"""
    try:
        from src import context
        return context.get_user_id() or ""
    except Exception:      # noqa: BLE001 上下文异常按无用户处理（走生产）
        return ""


def bucket_hit(key: str, bucket: str, rollout_pct: int) -> bool:
    """确定性分桶：同一 (bucket, key) 永远得到同一结果。"""
    pct = int(rollout_pct or 0)
    if pct <= 0 or not bucket:
        return False
    if pct >= 100:
        return True
    h = hashlib.sha256(f"{bucket}:{key}".encode("utf-8")).hexdigest()
    return int(h[:8], 16) % 100 < pct


# ---------------------------------------------------------------------------
# 解析（运行时热路径）
# ---------------------------------------------------------------------------
def _builtin_result(key: str, reason: str = "") -> Dict[str, Any]:
    meta = BUILTIN_PROMPTS.get(key) or {}
    return {"key": key, "version": 0, "content": meta.get("content", ""),
            "channel": "builtin", "rollout_pct": 100, "fallback": True,
            "reason": reason}


def _rows_cached(key: str) -> List[Dict[str, Any]]:
    from src.config import settings
    ck = (settings.db_url, key)
    ttl = _ttl()
    if ttl > 0:
        hit = _CACHE.get(ck)
        if hit and (_now() - hit[0]) < ttl:
            return hit[1]
    rows = db.fetch_all(
        prompt_versions.select().where(prompt_versions.c.key == key)
        .order_by(prompt_versions.c.version.asc()))
    out = [dict(r) for r in rows]
    _CACHE[ck] = (_now(), out)
    return out


def _select(rows: List[Dict[str, Any]], key: str,
            bucket: str) -> Optional[Dict[str, Any]]:
    prod = None
    canary = None
    for r in rows:
        st = r.get("state")
        if st == "production":
            prod = r
        elif st == "canary" and canary is None:
            canary = r
    if prod is None:
        return None
    chosen, channel = prod, "production"
    pct = int(canary.get("rollout_pct") or 0) if canary is not None else 0
    if canary is not None and bucket_hit(key, bucket, pct):
        chosen, channel = canary, "canary"
    return {
        "key": key,
        "version": int(chosen["version"]),
        "content": chosen.get("content") or "",
        "channel": channel,
        "rollout_pct": pct if channel == "canary" else 100,
        "fallback": False,
    }


def resolve_prompt(key: str, bucket: Optional[str] = None) -> Dict[str, Any]:
    """解析某 key 当前应使用的版本（运行时唯一入口，失败回落内置默认）。

    返回 {key, version, content, channel: production|canary|builtin,
          rollout_pct, fallback}；version=0 / channel=builtin 表示走的是代码默认。
    """
    if key not in BUILTIN_PROMPTS:
        return _builtin_result(key, "unknown_key")
    if bucket is None:
        bucket = current_bucket()
    try:
        rows = _rows_cached(key)
    except Exception as e:      # noqa: BLE001 DB 未初始化/抖动 → 内置默认兜底
        if key not in _WARNED:
            _WARNED.add(key)
            logger.warning(
                f"[prompts] 读取版本库失败，回落内置默认 key={key}: {type(e).__name__}: {e}")
        return _builtin_result(key, "db_error")
    sel = _select(rows, key, bucket)
    if sel is None:
        return _builtin_result(key, "no_production")
    return sel


def _keys_for_tier(tier: str) -> List[str]:
    keys = ["system.base"]
    if f"tier.{tier}" in BUILTIN_PROMPTS:
        keys.append(f"tier.{tier}")
    if f"tier_prefetch.{tier}" in BUILTIN_PROMPTS:
        keys.append(f"tier_prefetch.{tier}")
    return keys


def prompt_info(tier: str, bucket: Optional[str] = None) -> Dict[str, Dict[str, Any]]:
    """一次请求会用到哪些 prompt 版本（写 meta.prompt_versions 留痕用）。"""
    if bucket is None:
        bucket = current_bucket()
    out: Dict[str, Dict[str, Any]] = {}
    for k in _keys_for_tier(tier):
        r = resolve_prompt(k, bucket)
        out[k] = {"version": int(r["version"]), "channel": r["channel"]}
    return out


def prompt_signature(tier: str, bucket: Optional[str] = None) -> str:
    """Prompt 版本签名（进语义缓存键）：版本切换后旧缓存自然失效。

    形如 `b1-t2c-p1`（b=system.base, t=tier.<tier>, p=tier_prefetch.<tier>；
    数字是版本号，c 后缀表示该 key 当前命中灰度）。
    """
    info = prompt_info(tier, bucket)

    def tag(x: Dict[str, Any]) -> str:
        return f"{x['version']}{'c' if x['channel'] == 'canary' else ''}"

    parts = [f"b{tag(info['system.base'])}"]
    tk = f"tier.{tier}"
    if tk in info:
        parts.append(f"t{tag(info[tk])}")
    pk = f"tier_prefetch.{tier}"
    if pk in info:
        parts.append(f"p{tag(info[pk])}")
    return "-".join(parts)


# ---------------------------------------------------------------------------
# 种子 / 管理读接口
# ---------------------------------------------------------------------------
def seed_builtin_prompts() -> int:
    """把内置默认写入 `prompt_versions`（幂等）：仅在 key 没有任何版本时插 v1。

    多进程同时启动可能并发插入 → 唯一约束冲突按「别人已种」处理，不报错。
    """
    inserted = 0
    for key, meta in BUILTIN_PROMPTS.items():
        try:
            exists = db.fetch_one(prompt_versions.select()
                                  .where(prompt_versions.c.key == key).limit(1))
            if exists is not None:
                continue
            db.execute(prompt_versions.insert().values(
                key=key, version=1, content=meta["content"],
                note="内置默认（代码种子）", state="production", rollout_pct=100,
                created_by="system"))
            inserted += 1
        except Exception as e:      # noqa: BLE001 并发种子冲突/DB 异常 → 跳过该 key
            logger.debug(f"[prompts] 种子跳过 key={key}: {type(e).__name__}: {e}")
    if inserted:
        clear_cache()
    return inserted


def _require_key(key: str) -> None:
    if key not in BUILTIN_PROMPTS:
        raise KeyError(f"未知 Prompt 资产: {key}")


def _fresh_rows(key: str) -> List[Dict[str, Any]]:
    _require_key(key)
    rows = db.fetch_all(
        prompt_versions.select().where(prompt_versions.c.key == key)
        .order_by(prompt_versions.c.version.asc()))
    return [dict(r) for r in rows]


def _brief(r: Optional[Dict[str, Any]], *, canary: bool = False) -> Optional[Dict[str, Any]]:
    if not r:
        return None
    out = {"version": int(r["version"]), "note": r.get("note") or "",
           "chars": len(r.get("content") or ""),
           "created_at": _iso(r.get("created_at")),
           "updated_at": _iso(r.get("updated_at")),
           "created_by": r.get("created_by") or ""}
    if canary:
        out["rollout_pct"] = int(r.get("rollout_pct") or 0)
    return out


def list_assets() -> List[Dict[str, Any]]:
    """所有 Prompt 资产摘要（管理列表用）：生产版本 / 灰度版本 / 版本数。"""
    out: List[Dict[str, Any]] = []
    for key, meta in BUILTIN_PROMPTS.items():
        try:
            rows = _fresh_rows(key)
        except KeyError:
            continue
        prod = next((r for r in rows if r["state"] == "production"), None)
        canary = next((r for r in rows if r["state"] == "canary"), None)
        out.append({
            "key": key,
            "name": meta["name"],
            "description": meta["description"],
            "production": _brief(prod),
            "canary": _brief(canary, canary=True),
            "versions_count": len(rows),
            "builtin_chars": len(meta["content"]),
        })
    return out


def get_asset(key: str) -> Dict[str, Any]:
    """单个 Prompt 资产详情：全部版本（含正文，供管理员审阅/对比）。"""
    _require_key(key)
    meta = BUILTIN_PROMPTS[key]
    rows = _fresh_rows(key)
    versions = []
    for r in rows:
        versions.append({
            "version": int(r["version"]),
            "state": r.get("state") or "draft",
            "rollout_pct": int(r.get("rollout_pct") or 0),
            "note": r.get("note") or "",
            "created_by": r.get("created_by") or "",
            "created_at": _iso(r.get("created_at")),
            "updated_at": _iso(r.get("updated_at")),
            "chars": len(r.get("content") or ""),
            "content": r.get("content") or "",
        })
    return {"key": key, "name": meta["name"], "description": meta["description"],
            "builtin": {"chars": len(meta["content"]), "content": meta["content"]},
            "versions": versions}


# ---------------------------------------------------------------------------
# 发布动作（状态迁移；单事务 + 清缓存）
# ---------------------------------------------------------------------------
def create_version(key: str, content: str, note: str = "",
                   created_by: str = "") -> Dict[str, Any]:
    """新建草稿版本（内容不可变，版本号自增）。"""
    _require_key(key)
    text = "" if content is None else str(content)
    if not text.strip():
        raise ValueError("Prompt 内容不能为空")
    if len(text) > _MAX_CONTENT:
        raise ValueError(f"Prompt 内容不超过 {_MAX_CONTENT} 字符")
    note = (note or "").strip()[:_MAX_NOTE]

    def _do(conn):
        cur = conn.execute(
            sa.select(sa.func.max(prompt_versions.c.version))
            .where(prompt_versions.c.key == key)).scalar()
        nxt = int(cur or 0) + 1
        conn.execute(prompt_versions.insert().values(
            key=key, version=nxt, content=text, note=note,
            state="draft", rollout_pct=0, created_by=created_by or "admin"))
        return {"key": key, "version": nxt, "state": "draft", "note": note,
                "chars": len(text)}

    out = db.in_transaction(_do)
    clear_cache()
    return out


def promote_version(key: str, version: int, created_by: str = "") -> Dict[str, Any]:
    """把指定版本设为生产（全量生效）。也用于「回滚到任意历史版本」。"""
    _require_key(key)

    def _do(conn):
        rows = [dict(r) for r in conn.execute(
            prompt_versions.select().where(prompt_versions.c.key == key)
            .order_by(prompt_versions.c.version.asc())).mappings().all()]
        target = next((r for r in rows if int(r["version"]) == int(version)), None)
        if target is None:
            raise KeyError(f"版本不存在: {key} v{version}")
        if target["state"] == "production":
            return {"changed": False, "key": key, "version": int(version),
                    "from_version": int(version)}
        prev_prod = next((r for r in rows if r["state"] == "production"), None)
        from_v = int(prev_prod["version"]) if prev_prod else None
        now = dt.datetime.now(dt.timezone.utc)
        for r in rows:
            if r["state"] in ("production", "canary") and r["id"] != target["id"]:
                conn.execute(prompt_versions.update()
                             .where(prompt_versions.c.id == r["id"])
                             .values(state="archived", rollout_pct=0, updated_at=now))
        conn.execute(prompt_versions.update()
                     .where(prompt_versions.c.id == target["id"])
                     .values(state="production", rollout_pct=100, updated_at=now))
        return {"changed": True, "key": key, "version": int(version),
                "from_version": from_v}

    out = db.in_transaction(_do)
    clear_cache()
    return out


def set_canary(key: str, version: int, rollout_pct: int,
               created_by: str = "") -> Dict[str, Any]:
    """把指定版本设为灰度版本（1~99%）。要求已存在生产版本、目标不能是生产版本。"""
    _require_key(key)
    pct = int(rollout_pct)
    if pct < 1 or pct > 99:
        raise ValueError("rollout_pct 必须在 1~99 之间（100 请用 promote 设为生产）")

    def _do(conn):
        rows = [dict(r) for r in conn.execute(
            prompt_versions.select().where(prompt_versions.c.key == key)
            .order_by(prompt_versions.c.version.asc())).mappings().all()]
        target = next((r for r in rows if int(r["version"]) == int(version)), None)
        if target is None:
            raise KeyError(f"版本不存在: {key} v{version}")
        if target["state"] == "production":
            raise ValueError("生产版本不能设为灰度（请对新版本灰度，或 promote 其他版本）")
        if not any(r["state"] == "production" for r in rows):
            raise ValueError("没有生产版本，不能灰度（请先 promote 一个生产版本）")
        now = dt.datetime.now(dt.timezone.utc)
        for r in rows:
            if r["state"] == "canary" and r["id"] != target["id"]:
                conn.execute(prompt_versions.update()
                             .where(prompt_versions.c.id == r["id"])
                             .values(state="archived", rollout_pct=0, updated_at=now))
        conn.execute(prompt_versions.update()
                     .where(prompt_versions.c.id == target["id"])
                     .values(state="canary", rollout_pct=pct, updated_at=now))
        return {"changed": True, "key": key, "version": int(version),
                "rollout_pct": pct}

    out = db.in_transaction(_do)
    clear_cache()
    return out


def rollback(key: str, created_by: str = "") -> Dict[str, Any]:
    """回滚：

    1) 有灰度版本 → **先停灰度**（canary→archived，生产版本不变）；
    2) 没有灰度 → 回到**上一个更早的历史版本**（最高 version 的 archived < 当前生产）。
    """
    _require_key(key)

    def _do(conn):
        rows = [dict(r) for r in conn.execute(
            prompt_versions.select().where(prompt_versions.c.key == key)
            .order_by(prompt_versions.c.version.asc())).mappings().all()]
        now = dt.datetime.now(dt.timezone.utc)
        canary = next((r for r in rows if r["state"] == "canary"), None)
        prod = next((r for r in rows if r["state"] == "production"), None)
        if canary is not None:
            conn.execute(prompt_versions.update()
                         .where(prompt_versions.c.id == canary["id"])
                         .values(state="archived", rollout_pct=0, updated_at=now))
            return {"action": "stop_canary", "key": key,
                    "removed_canary_version": int(canary["version"]),
                    "version": int(prod["version"]) if prod else None}
        if prod is None:
            raise ValueError("没有可回滚的生产版本")
        older = sorted(
            [r for r in rows if r["state"] == "archived"
             and int(r["version"]) < int(prod["version"])],
            key=lambda r: int(r["version"]))
        if not older:
            raise ValueError("没有更早的历史版本可回滚")
        target = older[-1]
        conn.execute(prompt_versions.update()
                     .where(prompt_versions.c.id == prod["id"])
                     .values(state="archived", rollout_pct=0, updated_at=now))
        conn.execute(prompt_versions.update()
                     .where(prompt_versions.c.id == target["id"])
                     .values(state="production", rollout_pct=100, updated_at=now))
        return {"action": "rollback", "key": key, "from_version": int(prod["version"]),
                "version": int(target["version"])}

    out = db.in_transaction(_do)
    clear_cache()
    return out
