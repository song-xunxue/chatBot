"""
M3 回归。使用内存 Redis、可控回执和事件屏障验证真实 QQ 入口。
2026-12-30 新增并发、历史一致性和评分时序测试。
"""
import asyncio
from unittest.mock import AsyncMock

import pytest

from core.config import settings
from onebot import ws_client
from pipeline import runner, stages, turns
from storage import chat_store
from takeover import service as takeover


@pytest.fixture
def live(monkeypatch, fake_redis, fake_adapter):
    monkeypatch.setattr(settings, "input_debounce_sec", 0)
    monkeypatch.setattr(settings, "memory_enabled", False)
    monkeypatch.setattr(settings, "score_enabled", True)
    monkeypatch.setattr(runner, "get_event_bus", lambda: None)
    monkeypatch.setattr(runner, "stage_tool_loop", AsyncMock(return_value="答复"))
    monkeypatch.setattr(stages, "stage_score", AsyncMock(return_value=None))
    return fake_adapter


async def start(oid, text):
    await ws_client._schedule_debounce(oid, text, [], "mid")
    return ws_client._debounce[oid]["task"]


async def test_same_object_waits_others_run(live, fake_redis, monkeypatch):
    sending, release = asyncio.Event(), asyncio.Event()
    reads = {}

    async def generate(ctx, redis):
        reads[ctx.user_text] = [m.content for m in ctx.history]
        return ctx.user_text + "答"

    async def send(oid, text, **kwargs):
        if text == "一答":
            sending.set()
            await release.wait()
        return {"delivered": True}

    monkeypatch.setattr(runner, "stage_tool_loop", generate)
    live.send_text = send
    first = await start("1", "一")
    await asyncio.wait_for(sending.wait(), 2)
    second = await start("1", "二")
    try:
        await asyncio.wait_for(await start("2", "另"), 2)
        assert set(reads) == {"一", "另"}
    finally:
        release.set()
        await asyncio.gather(first, second)
    assert reads["二"] == ["一", "一答"]


async def test_channel_notification_queued_while_owner_waits(live, fake_redis, monkeypatch):
    import json
    from channel import service

    monkeypatch.setattr(settings, "channel_owner_qq", "1")
    rec = {"id": "t1", "session_id": "s", "status": "running", "created_ts": service._now()}
    await fake_redis.hset(service._K_TASKS, "t1", json.dumps(rec))
    async with turns.serial_turn("1"):
        result = await asyncio.wait_for(service.report_task_result(fake_redis, "t1", "完成"), 2)
        assert result["status"] == "done" and result["notification"] == "pending"
        await service.report_task_result(fake_redis, "t1", "重放")
        assert not live.sent
    await turns.drain_background()
    assert len(live.sent) == 1
    assert (await service.get_task(fake_redis, "t1"))["notification"] == "sent"


@pytest.mark.parametrize("kind", ["text", "record", "image"])
async def test_timeout_self_report_never_becomes_manual(fake_redis, monkeypatch, kind):
    from types import SimpleNamespace

    monkeypatch.setattr(ws_client, "_ws", SimpleNamespace(send_text=AsyncMock()))
    monkeypatch.setattr(ws_client, "_send_tags", {})
    monkeypatch.setattr(ws_client, "_unmatched_sends", {})
    monkeypatch.setattr(ws_client, "_sent_msg_ids", {})
    monkeypatch.setattr(takeover, "record_manual_reply", AsyncMock(return_value={}))
    await chat_store.append_message(fake_redis, "1", sender="user", content="问题")
    segments = [{"type": kind, "data": {"text": "答复"} if kind == "text" else {"file": "mock"}}]
    params = {"user_id": 1, "message": segments}
    assert await ws_client.call_action("send_private_msg", params, timeout=0.001) is None
    report = {"self_id": "9", "target_id": "1", "message_id": "501", "message": segments}
    await ws_client._handle_manual_sent(report)
    takeover.record_manual_reply.assert_not_awaited()
    await ws_client._handle_manual_sent({**report, "message_id": "502",
                                         "message": [{"type": "text", "data": {"text": "手动补充"}}]})
    takeover.record_manual_reply.assert_awaited_once()


async def test_held_message_enters_merged_turn_once(live, fake_redis, monkeypatch):
    from types import SimpleNamespace
    from plugins.reply_enhance.plugin import ReplyEnhancePlugin

    plugin = ReplyEnhancePlugin()
    plugin.pctx = SimpleNamespace(redis=fake_redis)
    monkeypatch.setattr(plugin, "get_params", AsyncMock(return_value={"accumulate": True, "flush_count": 2}))

    class Bus:
        async def fire(self, event, ctx):
            if event == runner.ON_MESSAGE_IN:
                return await plugin.on_message_in(ctx)
            if event == runner.ON_BEFORE_LLM:
                return await plugin.on_before_llm(ctx)

    monkeypatch.setattr(runner, "get_event_bus", lambda: Bus())
    await (await start("1", "先说"))
    assert not live.sent and not await chat_store.list_messages(fake_redis, "1")
    await (await start("1", "说完"))
    await turns.drain_background()
    rows = await chat_store.list_messages(fake_redis, "1")
    assert [r["content"] for r in rows] == ["先说\n说完", "答复"]
    assert len(live.sent) == 1
