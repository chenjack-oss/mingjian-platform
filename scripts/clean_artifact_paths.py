# -*- coding: utf-8 -*-
"""历史消息 meta.artifacts 旧 path 字段清洗（一次性，可 dry-run）。

背景：早期 `_collect_artifacts` 会把服务器绝对路径写进 `meta.artifacts[].path`，
后续已改为只返回 `{name, size}` 且下载走 `/v1/sessions/{sid}/artifacts/{name}`，
但旧库里的历史消息仍可能带 `path`。本脚本扫描 messages 表，去掉 artifacts
条目里的 `path` 字段（保留 name / size 等其他字段），不修改其他内容。

用法：
    python -m scripts.clean_artifact_paths            # 只统计，不落库（默认 dry-run）
    python -m scripts.clean_artifact_paths --apply    # 实际更新
输出一行 JSON：{"scanned": N, "changed": M, "applied": false}
"""
from __future__ import annotations

import argparse
import json
import sys
from typing import Any, Dict, Tuple


def sanitize_meta(meta: Any) -> Tuple[Any, bool]:
    """去掉 meta.artifacts[*].path，返回 (新 meta, 是否改动)。不修改入参。"""
    if not isinstance(meta, dict):
        return meta, False
    if isinstance(meta, str):
        try:
            meta = json.loads(meta)
        except Exception:  # noqa: BLE001
            return meta, False
        if not isinstance(meta, dict):
            return meta, False
    arts = meta.get("artifacts")
    if not isinstance(arts, list):
        return meta, False
    changed = False
    new_arts = []
    for item in arts:
        if isinstance(item, dict) and "path" in item:
            new_arts.append({k: v for k, v in item.items() if k != "path"})
            changed = True
        else:
            new_arts.append(item)
    if not changed:
        return meta, False
    new_meta = dict(meta)
    new_meta["artifacts"] = new_arts
    return new_meta, True


def clean(dry_run: bool = True) -> Dict[str, Any]:
    """扫描全部消息，清理 artifacts 里的 path（dry_run=True 时只统计）。"""
    import sqlalchemy as sa
    from src.db import engine as db

    db.init_db()
    rows = db.fetch_all(
        sa.select(db.messages.c.id, db.messages.c.meta).where(
            db.messages.c.meta.isnot(None))
    )
    scanned = 0
    changed = 0
    for r in rows:
        scanned += 1
        raw = r.get("meta")
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except Exception:  # noqa: BLE001
                continue
        new_meta, did = sanitize_meta(raw)
        if not did:
            continue
        changed += 1
        if not dry_run:
            db.execute(db.messages.update().where(db.messages.c.id == r["id"])
                       .values(meta=new_meta))
    return {"scanned": scanned, "changed": changed, "applied": not dry_run}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="实际写库（默认只统计）")
    args = ap.parse_args()
    out = clean(dry_run=not args.apply)
    print(json.dumps(out, ensure_ascii=False))
    sys.exit(0)


if __name__ == "__main__":
    main()
