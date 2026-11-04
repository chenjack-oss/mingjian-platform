# -*- coding: utf-8 -*-
"""实体关系图存储（M5）：Neo4j 图遍历 + 多跳推理。

在 M4 的「实体表（entities + memory_entities）」之上，叠加「实体 ↔ 实体」的关系边，
支持多跳图遍历（「和 X 有关的实体」「X 间接关联的实体」）。

## 可插拔

Neo4j 是可选组件（多一个容器）。无 `neo4j` 驱动或未配 `NEO4J_URI` 时降级：
- merge_entity/merge_relation 静默跳过（关系不落图，不影响主链路）
- related_entities 返回空（图遍历不可用）
M4 的实体表仍是「实体查询」的兜底，M5 是「关系多跳」的增强。

## 与向量检索的分工

向量召回解决「语义相近」，图遍历解决「关系可达」—— 问「和 X 有关的实体」「X 间接
关联到谁」这类多跳问题，向量相似度给不出链路，只有关系边能给。

## 环境变量

NEO4J_URI（默认 bolt://neo4j:7687）/ NEO4J_USER / NEO4J_PASSWORD
"""
from __future__ import annotations

import os
from typing import Any, Dict, List

from src.observe.logging_setup import get_logger

logger = get_logger(__name__)

_driver = None
_checked = False
_available = False


def enabled() -> bool:
    """Neo4j 是否可用（驱动 + URI 已配）。"""
    global _checked, _available
    if _checked:
        return _available
    _checked = True
    if not os.getenv("NEO4J_URI"):
        _available = False
        return False
    try:
        import neo4j  # noqa: F401
        _available = True
    except ImportError:
        _available = False
    return _available


def _get_driver():
    global _driver
    if _driver is None and enabled():
        try:
            from neo4j import GraphDatabase
            uri = os.getenv("NEO4J_URI") or "bolt://neo4j:7687"
            user = os.getenv("NEO4J_USER") or "neo4j"
            pwd = os.getenv("NEO4J_PASSWORD") or "neo4j"
            _driver = GraphDatabase.driver(uri, auth=(user, pwd))
        except Exception as e:      # noqa: BLE001 驱动创建失败降级
            logger.warning(f"[graph] Neo4j 驱动创建失败（降级）: {type(e).__name__}: {e}")
            _driver = None
    return _driver


def merge_entity(name: str, etype: str) -> None:
    """写实体节点（MERGE，幂等）。降级时静默跳过。"""
    driver = _get_driver()
    if driver is None or not name:
        return
    try:
        with driver.session() as sess:
            sess.execute_write(
                lambda tx: tx.run(
                    "MERGE (e:Entity {name: $name}) SET e.type = $etype",
                    name=name, etype=etype))
    except Exception as e:          # noqa: BLE001
        logger.warning(f"[graph] 写实体失败: {type(e).__name__}: {e}")


def merge_relation(a: str, b: str, rel_type: str) -> None:
    """写关系边（MERGE，幂等）。降级时静默跳过。"""
    driver = _get_driver()
    if driver is None or not a or not b or a == b:
        return
    try:
        with driver.session() as sess:
            sess.execute_write(
                lambda tx: tx.run(
                    "MATCH (a:Entity {name: $a}), (b:Entity {name: $b}) "
                    "MERGE (a)-[r:RELATED {type: $rel}]->(b)",
                    a=a, b=b, rel=rel_type))
    except Exception as e:          # noqa: BLE001
        logger.warning(f"[graph] 写关系失败: {type(e).__name__}: {e}")


def related_entities(name: str, depth: int = 2, limit: int = 20) -> List[Dict[str, str]]:
    """多跳图遍历：返回与 name 距离 1..depth 的实体（去重）。降级返回空列表。"""
    driver = _get_driver()
    if driver is None or not name:
        return []
    try:
        with driver.session() as sess:
            # 🔴 Cypher 变长路径 [*1..N] 的 N 必须是字面量，不能用参数（会报 CypherSyntaxError）
            # 所以 depth 用 int() 转成字面量拼接（外部可控，已 int() 收敛，无注入面）
            d = int(depth)

            def _run(tx):
                result = tx.run(
                    f"MATCH (e:Entity {{name: $name}})-[*1..{d}]-(r:Entity) "
                    "RETURN DISTINCT r.name AS name, r.type AS type "
                    "LIMIT $limit",
                    name=name, limit=int(limit))
                # 🔴 Result 对象不能跨事务返回（execute_read 结束事务后 Result 就 out of scope），
                # 必须在事务内消费成 list
                return [{"name": r["name"], "type": r.get("type", "")} for r in result]

            return sess.execute_read(_run)
    except Exception as e:          # noqa: BLE001
        logger.warning(f"[graph] 图遍历失败: {type(e).__name__}: {e}")
        return []


async def extract_relations(content: str) -> List[Dict[str, str]]:
    """LLM 提取实体关系三元组。失败返回空列表。"""
    prompt = (
        "从下面这句话里提取【实体关系三元组】（专有名词实体 A - 关系 - 实体 B）。\n"
        "规则：\n"
        "1. 只提取专有名词实体之间的关系（如「掌柜问数 - 用了 - LangGraph」）；\n"
        "2. 关系用：used（用了）/ built_with（基于）/ part_of（属于）/ related（相关）；\n"
        "3. 输出 JSON 数组，每项 {\"from\":\"...\",\"relation\":\"used\",\"to\":\"...\"}；\n"
        "4. 没有关系就输出 []。\n\n"
        f"记忆：{content}"
    )
    try:
        from src.agent.core import build_model
        model = build_model("direct")
        resp = await model.ainvoke([("human", prompt)])
        text = (getattr(resp, "content", "") or "").strip()
        s = text.strip()
        if s.startswith("```"):
            s = s.strip("`")
            if s.lower().startswith("json"):
                s = s[4:]
            s = s.strip()
        i, j = s.find("["), s.rfind("]")
        if i >= 0 and j > i:
            s = s[i:j + 1]
        import json as _json
        data = _json.loads(s)
        return data if isinstance(data, list) else []
    except Exception as e:          # noqa: BLE001
        logger.warning(f"[graph] 关系提取失败: {type(e).__name__}: {e}")
        return []
