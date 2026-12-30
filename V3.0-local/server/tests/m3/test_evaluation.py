"""2026-12-31 分项评价、人工改分、记忆归因与样本边界回归。"""
from unittest.mock import AsyncMock

import pytest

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
