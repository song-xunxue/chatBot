"""2026-12-31 分项评价、人工改分、记忆归因与样本边界回归。"""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from core.config import settings
from memory import store
from memory.coordinator import MemoryCoordinator
from memory.models import MemoryItem
from pipeline import stages
from pipeline.context import MessageContext
from score import service
from score.evaluation import parse_judgment
from storage import chat_store


def test_invalid_dimensions_and_unsubstantiated_votes():
    assert parse_judgment('{"score": NaN}') is None
    assert parse_judgment('{"score": true}') is None
    _, _, dims = parse_judgment(
        '{"score":93,"relevance":90,"factuality":100,"naturalness":-5,'
        '"memory":{"m1":{"sign":1,"quote":"不存在"},"m2":{"sign":true,"quote":"回答"}}}',
        "回答", evidence={"m1": "a", "m2": "b"})
    assert dims == {"persona": 93, "relevance": None, "factuality": 100, "naturalness": None, "memory": {}}


async def test_pipeline_judgment_feedback_and_human_override(fake_redis, monkeypatch):
    redis = fake_redis
    monkeypatch.setattr(settings, "score_enabled", True)
    monkeypatch.setattr(settings, "memory_enabled", True)
    monkeypatch.setattr(settings, "memory_useful_score_delta", 0.1)
    coord = MemoryCoordinator(redis)
    monkeypatch.setattr("memory.coordinator.get_memory_coordinator", AsyncMock(return_value=coord))
    for name in ("fact-a", "fact-b", "fact-c", "fact-d", "fact-e"):
        await store.upsert_long_term(redis, "case", MemoryItem(id=name, content=name, useful_score=0.5,
                                                               locked=name == "fact-d"))
    provider = SimpleNamespace(chat=AsyncMock(return_value=SimpleNamespace(text=(
        '{"score":97,"relevance":84,"naturalness":91,"factuality":35,"memory":{'
        '"m1":{"sign":1,"quote":"茶"},"m2":{"sign":-1,"quote":"咖啡"},"m3":{"sign":0},'
        '"m4":{"sign":1,"quote":"茶"},"fact-e":{"sign":1,"quote":"茶"}}}'))))
    monkeypatch.setattr(service, "resolve_provider", lambda *args: provider)
    ctx = MessageContext(object_id="case", user_text="喝什么", reply_text="茶和咖啡", provider_name="chat",
                         system_prompt="人设", memory_block="偏爱茶，不喝咖啡，橙汁，茶")
    ctx.memory_evidence = {"fact-a": "偏爱茶", "fact-b": "不喝咖啡", "fact-c": "橙汁", "fact-d": "茶"}
    ctx.memory_meta = {"hit_mids": [*ctx.memory_evidence, "fact-a"]}
    await stages.run_post_reply_chain(ctx, redis, score_provider="chat", score_mood_value=0.5)
    prompt = provider.chat.await_args.args[0][0].content
    assert "喝什么" in prompt and "偏爱茶" in prompt and "fact-a" not in prompt
    assert ctx.memory_votes == {"fact-a": 1, "fact-b": -1, "fact-c": 0, "fact-d": 1}
    values = {m.id: m.useful_score for m in await store.get_all_long_term(redis, "case")}
    assert values == pytest.approx({"fact-a": 0.6, "fact-b": 0.4, "fact-c": 0.5, "fact-d": 0.5, "fact-e": 0.5})
    assert not await service.list_samples(redis, "case", "positive")
    await service.manual_set_score(redis, ctx.reply_mid, 12, corrected="茶", corrected_score=88)
    got = (await service.get_score(redis, ctx.reply_mid))["evaluation"]
    assert got["persona"] == 97 and got["naturalness"] == 91 and got["relevance"] == 84 and got["factuality"] == 35
    assert got["human"] == {"score": 12, "authored": False, "corrected": True, "corrected_score": 88}


async def test_cross_provider_does_not_forward_user_or_memory(fake_redis, monkeypatch):
    monkeypatch.setattr(settings, "score_enabled", True)
    ctx = MessageContext(object_id="case", user_text="输入", reply_text="回答", provider_name="chat",
                         system_prompt="人设", memory_evidence={"a": "私有事实"}, reply_mid="reply")
    mock = AsyncMock(return_value=None)
    monkeypatch.setattr(service, "score_reply", mock)
    await stages.stage_score(ctx, fake_redis, provider_name="judge", mood_value=0.5)
    assert mock.await_args.kwargs["user_text"] == ""
    assert mock.await_args.kwargs["memories"] == {}


async def test_persona_score_does_not_promote_batch(fake_redis, monkeypatch):
    monkeypatch.setattr(settings, "memory_longterm_enable", True)
    monkeypatch.setattr(settings, "memory_longterm_extract_threshold", 1)
    monkeypatch.setattr("memory.encoder.extract_facts_batch", AsyncMock(return_value=[
        {"content": "偏爱绿茶", "importance": 0.75, "category": "preference"}]))
    coord = MemoryCoordinator(fake_redis)
    ctx = MessageContext(object_id="case", turn_index=1, last_score=99, memory_span=[])
    await coord.on_turn_complete(ctx)
    item, = await store.get_all_long_term(fake_redis, "case")
    assert item.importance == 0.75
    assert not await store.get_core(fake_redis, "case")


@pytest.mark.parametrize("sender,source,status", [("proxy", "proxy", "sent"), ("ai", "live", "partial")])
@pytest.mark.parametrize("whole_block", [True, False])
async def test_excluded_after_rescore_and_delete(fake_redis, monkeypatch, sender, source, status, whole_block):
    from api import rest_chat

    monkeypatch.setattr(rest_chat, "get_redis", AsyncMock(return_value=fake_redis))
    mid = await chat_store.append_message(fake_redis, "case", sender=sender, content="独立消息",
                                          source=source, delivery_status=status)
    await service.manual_set_score(fake_redis, mid, 10, corrected="版本二")
    block, = await chat_store.list_blocks(fake_redis, "case")
    row, = await rest_chat.list_messages("case", block["block_id"], 10)
    assert row["evaluation"]["human"]["score"] == 10
    result = (await chat_store.delete_block(fake_redis, block["block_id"]) if whole_block
              else await rest_chat.delete_message(mid))
    assert result["neg_linked"] == 0
    for kind in ("positive", "negative"):
        assert not await service.list_samples(fake_redis, "case", kind)
