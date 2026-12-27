"""
记忆候选选择、来源关联和生命周期事件回归测试。

日期: 2026-12-27
2026-12-27 验证两栈共用的记忆行为，全部使用内存 Redis。
"""
from unittest.mock import AsyncMock

import pytest

from core.config import settings
from memory import encoder, hooks, store
from memory.coordinator import MemoryCoordinator
from memory.models import MemoryItem
from pipeline.context import MessageContext


@pytest.fixture(autouse=True)
def local_retriever(monkeypatch):
    monkeypatch.setattr(settings, "memory_embedding_provider", "")


async def test_selection_has_no_access_side_effects_and_legacy_still_touches(fake_redis):
    coord = MemoryCoordinator(fake_redis)
    item = MemoryItem(id="m1", content="蓝莓果冻")
    await store.upsert_long_term(fake_redis, "101", item)
    assert await coord.select_long_term("101", "蓝莓", [item], 1) == [item]
    assert (await store.get_long_term(fake_redis, "101", item.id)).access_count == 0
    await coord.record_recall("101", [item.id, item.id])
    result = await coord.retrieve("101", "蓝莓")
    assert result.hit_mids == [item.id]
    assert (await store.get_long_term(fake_redis, "101", item.id)).access_count == 2


async def test_promote_merged_fact_tracks_original_and_forgets_it(fake_redis, monkeypatch):
    """本轮抽取与已存文本相似但非逐字一致，晋升仍需指回已存事实。"""
    r = fake_redis
    coord = MemoryCoordinator(r)
    await store.upsert_long_term(r, "101", MemoryItem(id="m1", content="喜欢蓝莓果冻"))
    monkeypatch.setattr(settings, "memory_longterm_extract_threshold", 1)
    monkeypatch.setattr(settings, "memory_episodic_enable", False)
    monkeypatch.setattr(store, "get_turn_count", AsyncMock(return_value=1))
    monkeypatch.setattr(encoder, "extract_facts_batch",
                        AsyncMock(return_value=[{"content": "喜欢吃蓝莓果冻", "importance": 0.9}]))
    await coord.on_turn_complete(MessageContext(object_id="101"))
    assert len(await store.get_all_long_term(r, "101")) == 1
    assert [f.source_mid for f in await store.get_core(r, "101")] == ["m1"]
    await store.mark_forgotten(r, "101", ["m1"])
    assert await store.get_core(r, "101") == []


async def test_edit_and_delete_notify_once_and_invalidate_vectors(fake_redis, monkeypatch):
    r = fake_redis
    await store.upsert_long_term(r, "101", MemoryItem(id="m1", content="旧内容"))
    await store.set_vec(r, "101", "m1", [0.2])
    emit = AsyncMock()
    monkeypatch.setattr(hooks, "emit", emit)
    await store.update_long_term(r, "101", "m1", content="新内容")
    assert await store.get_vec(r, "101", "m1") is None
    assert emit.await_count == 1 and emit.await_args.args[0] == "fact_upserted"
    await store.set_vec(r, "101", "m1", [0.4])
    await store.delete_long_term(r, "101", iter(["m1"]))
    assert await store.get_vec(r, "101", "m1") is None
    emit.assert_awaited_with("fact_deleted", r, "101", ["m1"])
