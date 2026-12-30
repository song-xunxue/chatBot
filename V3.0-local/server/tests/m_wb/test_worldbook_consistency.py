"""
从模型入参和持久化状态验证世界书的归属、生命周期、预算与计账。

日期: 2026-12-27
2026-12-27 新增 M1 回归场景，全部使用合成数据和内存 Redis。
"""
import fakeredis
import pytest

from channel.service import session_oid
from core.config import settings
from memory import store, worldbook_store as wb
from memory.coordinator import get_memory_coordinator
from memory.models import CoreFact, EpisodicEntry, MemoryItem
from memory.worldbook import WbEntry
from pipeline.context import MessageContext
from pipeline.stages import stage_build_messages, stage_memory_retrieve


@pytest.fixture(autouse=True)
def deterministic_worldbook(monkeypatch):
    """禁用外部嵌入与随机抽样，各场景自行决定是否需要兜底。"""
    monkeypatch.setattr(settings, "memory_mode", "worldbook")
    monkeypatch.setattr(settings, "memory_embedding_provider", "")
    monkeypatch.setattr(settings, "memory_weighted_sample", False)
    monkeypatch.setattr(settings, "worldbook_recall_topup", 0)


async def _prompt(redis, oid="101", query="蓝莓"):
    ctx = MessageContext(object_id=oid, user_text=query, system_prompt="测试人设")
    await stage_memory_retrieve(ctx, redis)
    return (await stage_build_messages(ctx))[0].content, ctx.memory_meta


async def _seed(redis, oid="101", mid="m1", content="蓝莓果冻", **kw):
    item = MemoryItem(id=mid, content=content, tags=["蓝莓"], **kw)
    await store.upsert_long_term(redis, oid, item)
    entry = await wb.sync_from_memory(redis, oid, item)
    return await wb.update_entry(redis, entry.id, {"probability": 1.0})


@pytest.mark.parametrize("owner,other", [("101", "1010"), ("101", session_oid("alpha")),
                                         (session_oid("alpha"), session_oid("beta")), ("room:101", "room")])
async def test_isolate_before_matching_and_accounting(fake_redis, owner, other):
    r = fake_redis
    await wb.upsert_entry(r, WbEntry(id="global", content="公共设定", mode="always"))
    await _seed(r, owner)
    await _seed(r, owner, "m2", "私人日记", source="diary")
    await _seed(r, owner, "m3", "私人剧本", source="roleplay")
    await store.set_core(r, owner, [CoreFact(key="偏好:口味", content="私人核心")])
    await store.append_episodic(r, owner, EpisodicEntry("ep1", "私人摘要", 1, 2))
    await wb.rebuild_auto(r, [owner])
    await wb.sync_reflection(r, owner, "私人反思")
    for e in await wb.list_entries(r):
        await wb.update_entry(r, e.id, {"mode": "always"})
    foreign, meta = await _prompt(r, other)
    assert "公共设定" in foreign and "私人" not in foreign and "蓝莓果冻" not in foreign
    assert meta["hit_mids"] == []
    assert all(e.last_hit_at == 0 for e in await wb.list_entries(r) if e.source != "manual")
    own, meta = await _prompt(r, owner)
    assert all(s in own for s in ("私人核心", "私人摘要", "私人反思", "蓝莓果冻", "私人日记", "私人剧本"))
    assert set(meta["hit_mids"]) == {"m1", "m2", "m3"}


async def test_judge_receives_only_visible_attributable_facts(fake_redis):
    await _seed(fake_redis, "101", "own", "蓝莓果冻")
    await _seed(fake_redis, "102", "other", "蓝莓蛋糕")
    await wb.upsert_entry(fake_redis, WbEntry(id="global", content="公共设定", mode="always"))
    ctx = MessageContext(object_id="101", user_text="蓝莓", system_prompt="测试人设")
    await stage_memory_retrieve(ctx, fake_redis)
    assert ctx.memory_evidence == {"own": "蓝莓果冻"}


async def test_invalid_and_stale_references_do_not_leak(fake_redis):
    for i, ref in enumerate(("", "bad", "101:", "core:101:old", "101:deleted", "reflect:101")):
        await wb.upsert_entry(fake_redis, WbEntry(id=f"bad{i}", content="过期", source="memory",
                                                 source_ref=ref, mode="always"))
    text, meta = await _prompt(fake_redis)
    assert "过期" not in text and meta["hit_mids"] == []


async def test_rebuild_restores_latest_reflection_only_for_owner(fake_redis):
    for text in ("最初反思", "最新反思"):
        await store.append_reflection(fake_redis, "101", text)
    other = await wb.sync_reflection(fake_redis, "102", "其他反思")
    await wb.rebuild_auto(fake_redis, ["101"])
    e = await wb.find_by_ref(fake_redis, "summary", "reflect:101")
    assert e and e.content == "最新反思"
    assert (await wb.find_by_ref(fake_redis, "summary", "reflect:102")).id == other.id


async def test_forget_restore_and_physical_delete(fake_redis):
    r = fake_redis
    await _seed(r)
    await store.set_core(r, "101", [CoreFact("口味:甜品", "蓝莓果冻", source_mid="m1")])
    await wb.rebuild_auto(r, ["101"])
    await store.mark_forgotten(r, "101", ["m1"])
    assert "蓝莓果冻" not in (await _prompt(r))[0]
    assert not any(e.enabled for e in await wb.list_entries(r))
    await store.restore_long_term(r, "101", ["m1"])
    e = await wb.find_by_ref(r, "memory", "101:m1")
    await wb.update_entry(r, e.id, {"probability": 1.0})
    assert (await _prompt(r))[0].count("蓝莓果冻") == 1
    assert not await store.get_core(r, "101")
    await store.set_vec(r, "101", "m1", [1.0])
    await store.delete_long_term(r, "101", iter(["m1"]))
    assert not await store.get_vec(r, "101", "m1")
    assert not await wb.find_by_ref(r, "memory", "101:m1")
    assert "蓝莓果冻" not in (await _prompt(r))[0]


async def test_promotion_edit_and_eviction_without_rebuild(fake_redis, monkeypatch):
    monkeypatch.setattr(settings, "memory_max_core", 1)
    r = fake_redis
    coord = await get_memory_coordinator()
    await _seed(r)
    await coord._upsert_core_fact("101", {"content": "蓝莓果冻"})
    text, meta = await _prompt(r, query="无关")
    assert "蓝莓果冻" in text and meta["hit_mids"] == ["m1"]
    await store.update_long_term(r, "101", "m1", content="香草布丁")
    text, _ = await _prompt(r)
    assert "香草布丁" in text and "蓝莓果冻" not in text
    await _seed(r, "101", "m2", "芒果慕斯")
    await coord._upsert_core_fact("101", {"content": "芒果慕斯"})
    text, _ = await _prompt(r, query="无关")
    assert "芒果慕斯" in text and "香草布丁" not in text
    assert await store.get_long_term(r, "101", "m1")
    assert len([e for e in await wb.list_entries(r) if e.mode == "always" and e.enabled]) == 1


@pytest.mark.parametrize("cap", [1, 12])
async def test_same_fact_counted_once_and_remaining_slot_filled(fake_redis, monkeypatch, cap):
    monkeypatch.setattr(settings, "worldbook_recall_topup", 2)
    monkeypatch.setattr(settings, "worldbook_max_entries", cap)
    r = fake_redis
    await _seed(r)
    await store.upsert_long_term(r, "101", MemoryItem(id="m2", content="蓝莓树"))
    text, meta = await _prompt(r)
    assert text.count("蓝莓果冻") == 1
    assert ("蓝莓树" in text) == (cap > 1)
    assert meta["hit_mids"] == (["m1", "m2"] if cap > 1 else ["m1"])
    assert (await store.get_long_term(r, "101", "m1")).access_count == 1
    assert (await store.get_long_term(r, "101", "m2")).access_count == int(cap > 1)


async def test_topup_cannot_exceed_remaining_budget(fake_redis, monkeypatch):
    monkeypatch.setattr(settings, "worldbook_recall_topup", 3)
    monkeypatch.setattr(settings, "worldbook_budget", 3)
    await store.upsert_long_term(fake_redis, "101", MemoryItem(id="m1", content="蓝莓果冻"))
    text, meta = await _prompt(fake_redis)
    assert "蓝莓果冻" not in text and meta["worldbook_tokens"] == 0
    assert meta["hit_mids"] == []
    assert (await store.get_long_term(fake_redis, "101", "m1")).access_count == 0


@pytest.mark.parametrize("patch", [{"enabled": False}, {"probability": 0.0}, {"cooldown_minutes": 10}])
async def test_topup_respects_entry_gates(fake_redis, monkeypatch, patch):
    monkeypatch.setattr(settings, "worldbook_recall_topup", 3)
    e = await _seed(fake_redis)
    await wb.update_entry(fake_redis, e.id, patch)
    if "cooldown_minutes" in patch:
        assert "蓝莓果冻" in (await _prompt(fake_redis))[0]
    text, meta = await _prompt(fake_redis)
    assert "蓝莓果冻" not in text and meta["hit_mids"] == []


async def test_core_and_trigger_share_identity(fake_redis, monkeypatch):
    monkeypatch.setattr(settings, "worldbook_recall_topup", 3)
    r = fake_redis
    e = await _seed(r)
    fact = CoreFact("偏好:口味", "蓝莓果冻", source_mid="m1")
    await store.set_core(r, "101", [fact])
    core = await wb.sync_core_fact(r, "101", fact)
    text, meta = await _prompt(r)
    assert text.count("蓝莓果冻") == 1
    assert meta["worldbook_injected"] == [core.id] and meta["hit_mids"] == ["m1"]
    assert (await wb.get_entry(r, e.id)).hits == 0
    assert (await store.get_long_term(r, "101", "m1")).access_count == 1


async def test_legacy_core_without_mid_is_not_double_counted_or_revived(fake_redis):
    """旧数据无来源编号时，完全相同的正文足以识别同一条事实。"""
    r = fake_redis
    await _seed(r)
    fact = CoreFact("甜品", "蓝莓果冻")
    await store.set_core(r, "101", [fact])
    await wb.sync_core_fact(r, "101", fact)
    text, meta = await _prompt(r)
    assert text.count("蓝莓果冻") == 1 and meta["hit_mids"] == ["m1"]
    await store.mark_forgotten(r, "101", ["m1"])
    assert "蓝莓果冻" not in (await _prompt(r))[0]


async def test_only_topup_counts_once_and_uses_actual_mid(fake_redis, monkeypatch):
    monkeypatch.setattr(settings, "worldbook_recall_topup", 3)
    await store.upsert_long_term(fake_redis, "room:101", MemoryItem(id="m2", content="蓝莓树"))
    text, meta = await _prompt(fake_redis, "room:101")
    assert text.count("蓝莓树") == 1 and meta["hit_mids"] == ["m2"]
    assert not meta["worldbook_injected"]
    assert (await wb.get_stats(fake_redis))["today_injections"] == 1
    assert (await store.get_long_term(fake_redis, "room:101", "m2")).access_count == 1


async def test_recall_uses_injected_store_without_rebinding_singleton(fake_redis, monkeypatch):
    """同名事实分属两个 Redis，直接命中和兜底的访问计数都只能写入本轮数据源。"""
    monkeypatch.setattr(settings, "worldbook_recall_topup", 2)
    default = await get_memory_coordinator()
    async with fakeredis.FakeAsyncRedis(decode_responses=True) as other:
        for r in (fake_redis, other):
            await _seed(r)
            await store.upsert_long_term(r, "101", MemoryItem(id="m2", content="蓝莓树"))
        _, meta = await _prompt(other)
        assert meta["hit_mids"] == ["m1", "m2"]
        for mid in meta["hit_mids"]:
            assert (await store.get_long_term(other, "101", mid)).access_count == 1
            assert (await store.get_long_term(fake_redis, "101", mid)).access_count == 0
    assert await get_memory_coordinator() is default and default.redis is fake_redis


async def test_unavailable_topup_does_not_erase_direct_hit(fake_redis, monkeypatch):
    monkeypatch.setattr(settings, "worldbook_recall_topup", 3)
    await _seed(fake_redis)
    await store.upsert_long_term(fake_redis, "101", MemoryItem(id="m2", content="蓝莓树"))

    async def fail(*args):
        raise RuntimeError("模拟召回故障")

    monkeypatch.setattr(await get_memory_coordinator(), "select_long_term", fail)
    text, meta = await _prompt(fake_redis)
    assert "蓝莓果冻" in text and meta["hit_mids"] == ["m1"]


async def test_legacy_refs_and_mismatched_explicit_owner(fake_redis):
    """旧索引缺少 owner_oid 可按 ref 恢复。两份归属不一致时必须跳过。"""
    r = fake_redis
    await store.upsert_long_term(r, "101", MemoryItem(id="m1", content="旧版资料"))
    await wb.upsert_entry(r, WbEntry(id="old", source="memory", source_ref="101:m1",
                                    mode="always", content="旧版资料"))
    await wb.upsert_entry(r, WbEntry(id="conflict", source="summary", source_ref="reflect:101",
                                    owner_oid="102", mode="always", content="冲突资料"))
    await wb.upsert_entry(r, WbEntry(id="unknown", source="unknown", mode="always", content="异常资料"))
    mine, meta = await _prompt(r)
    assert "旧版资料" in mine and meta["worldbook_injected"] == ["old"]
    assert "资料" not in (await _prompt(r, "102"))[0]


async def test_disabled_entry_stays_disabled_after_fact_edit(fake_redis, monkeypatch):
    monkeypatch.setattr(settings, "worldbook_recall_topup", 3)
    e = await _seed(fake_redis)
    await wb.update_entry(fake_redis, e.id, {"enabled": False})
    await store.update_long_term(fake_redis, "101", "m1", content="蓝莓面包")
    assert not (await wb.get_entry(fake_redis, e.id)).enabled
    assert "蓝莓面包" not in (await _prompt(fake_redis))[0]


async def test_no_revival_even_if_extension_missed_forget(fake_redis):
    """模拟派生条目不同步，主存中的遗忘标记优先。"""
    r = fake_redis
    await _seed(r)
    fact = CoreFact("偏好:口味", "蓝莓果冻", source_mid="m1")
    await store.set_core(r, "101", [fact])
    await wb.sync_core_fact(r, "101", fact)
    await store.upsert_long_term(r, "101", MemoryItem(id="m1", content=fact.content, forgotten=True))
    assert "蓝莓果冻" not in (await _prompt(r))[0]
    await wb.rebuild_auto(r, ["101"])
    assert not any(e.enabled for e in await wb.list_entries(r))


async def test_remaining_budget_is_shared_by_all_topups(fake_redis, monkeypatch):
    monkeypatch.setattr(settings, "worldbook_recall_topup", 3)
    monkeypatch.setattr(settings, "worldbook_budget", 6)
    await wb.upsert_entry(fake_redis, WbEntry(id="public", content="公共", mode="always"))
    for i in range(3):
        await store.upsert_long_term(fake_redis, "101", MemoryItem(id=f"m{i}", content=f"蓝莓{i}"))
    _, meta = await _prompt(fake_redis)
    assert len(meta["hit_mids"]) == 1 and meta["worldbook_tokens"] <= 6
    assert sum(m.access_count for m in await store.get_all_long_term(fake_redis, "101")) == 1
