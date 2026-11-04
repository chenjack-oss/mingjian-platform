# -*- coding: utf-8 -*-
"""M2 reflection（episode → fact/preference）核心逻辑验证。

不碰真实 LLM，monkeypatch _llm_reflect 验证：
1. 未反思 episode 的筛选 + 标记幂等；
2. 阈值判断（< threshold 不反思，>= threshold 反思）；
3. 反思出的 fact/preference 落库 + episode 标记已反思。
"""
import json

import pytest


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    db_file = tmp_path / "test_mem.db"
    monkeypatch.setenv("MJ_DB_URL", f"sqlite:///{db_file}")
    monkeypatch.setenv("MJ_EMBEDDING_BACKEND", "mock")
    from src import config as _cfg
    monkeypatch.setattr(_cfg.settings, "db_url", f"sqlite:///{db_file}")
    from src.db import engine as dbeng
    dbeng._engine = None
    dbeng._initialized = False
    dbeng.init_db()
    yield
    dbeng._engine = None
    dbeng._initialized = False


def _seed_episodes(n, owner="u1"):
    from src.db import repo
    ids = []
    for i in range(n):
        mid = repo.upsert_memory(owner, "user", "episode", f"episode-{i}",
                                 vec=json.dumps([1.0, 0.0]))
        ids.append(mid)
    return ids


def test_list_unreflected筛选():
    from src.db import repo
    ids = _seed_episodes(3)
    repo.mark_episodes_reflected("u1", [ids[0]])  # 标记第 0 条已反思
    left = repo.list_unreflected_episodes("u1")
    assert len(left) == 2
    assert all(r["id"] != ids[0] for r in left)


def test_mark_episodes幂等():
    from src.db import repo
    ids = _seed_episodes(2)
    assert repo.mark_episodes_reflected("u1", ids) == 2
    assert repo.list_unreflected_episodes("u1") == []


def test_reflect_阈值不足跳过():
    import asyncio
    from src.agent import memory
    from src.db import repo
    _seed_episodes(5)  # < _REFLECT_THRESHOLD(10)
    called = {"n": 0}

    async def fake_reflect(text):
        called["n"] += 1
        return []

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(memory, "_llm_reflect", fake_reflect)
    asyncio.run(memory.reflect_episodes("u1"))
    assert called["n"] == 0                    # 没触发反思
    assert len(repo.list_unreflected_episodes("u1")) == 5  # 未标记
    monkeypatch.undo()


def test_reflect_阈值达到反思落库标记():
    import asyncio
    from src.agent import memory
    from src.db import repo
    _seed_episodes(10)  # >= _REFLECT_THRESHOLD

    async def fake_reflect(text):
        return [
            {"content": "用户是大模型应用开发方向", "kind": "fact", "importance": 4},
            {"content": "用户喜欢表格化输出", "kind": "preference", "importance": 5},
        ]

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(memory, "_llm_reflect", fake_reflect)
    asyncio.run(memory.reflect_episodes("u1"))
    monkeypatch.undo()

    # 反思出的 fact/preference 落库
    mems = repo.list_memories("u1", "user", limit=100)
    kinds = [m["kind"] for m in mems]
    assert kinds.count("fact") == 1
    assert kinds.count("preference") == 1
    # episode 全部标记已反思
    assert repo.list_unreflected_episodes("u1") == []
