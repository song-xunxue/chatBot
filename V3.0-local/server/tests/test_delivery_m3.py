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


@pytest.mark.parametrize("response,status", [
    ({"delivered": False}, "failed"), (None, "unknown"), (TimeoutError(), "unknown"),
])
async def test_unconfirmed_never_enters_history(live, fake_redis, response, status):
    live.send_text = AsyncMock(side_effect=[response])
    await (await start("1", "问题"))
    rows = await chat_store.list_messages(fake_redis, "1")
    assert [r["content"] for r in rows] == ["问题"]
    assert rows[0]["turn_id"] and rows[0]["delivery_status"] == status
    assert live.send_text.await_count == 1
    stages.stage_score.assert_not_called()


async def test_proactive_rejection_has_no_proxy(live, fake_redis):
    live.fail_on = "text"
    result = await takeover.send_proactive(fake_redis, "1", "开场")
    assert await chat_store.count_messages(fake_redis, "1") == 0
    assert not result["delivered"] and not result["proxy_mid"] and result["status"] == "failed"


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


@pytest.mark.parametrize("acks,status,confirmed", [
    ([True, True, True], "sent", "甲\n乙\n丙"),
    ([True, False], "partial", "甲"),
    ([True, None], "partial", "甲"),
    ([False], "failed", ""),
    ([TimeoutError()], "unknown", ""),
])
async def test_segment_plan_only_scores_confirmed(live, fake_redis, monkeypatch, acks, status, confirmed):
    from plugins.continuous_send.plugin import ContinuousSendPlugin
    from pipeline.context import MessageContext

    ctx = MessageContext(object_id="1", user_text="问题", qq_msg_id="mid")
    plugin = ContinuousSendPlugin()
    params = {"interval_mode": "fixed", "interval_fixed_ms": 0}
    monkeypatch.setattr(plugin, "get_params", AsyncMock(return_value=params))
    monkeypatch.setattr(runner, "stage_tool_loop", AsyncMock(return_value="甲\n乙\n丙"))
    live.send_text = AsyncMock(side_effect=acks)

    class Bus:
        async def fire(self, event, obj):
            if event == runner.ON_MESSAGE_OUT:
                await plugin.on_message_out(obj)
                live.send_text.assert_not_called()

    monkeypatch.setattr(runner, "get_event_bus", lambda: Bus())
    async for _ in runner.run_stream(ctx):
        pass
    await turns.drain_background()
    assert ctx.delivery.status == status and ctx.reply_text == confirmed
    assert live.send_text.await_count == len(acks)
    history = await chat_store.get_history(fake_redis, "1")
    assert [m.content for m in history] == (["问题", confirmed] if confirmed else ["问题"])
    assert stages.stage_score.await_count == int(bool(confirmed))
    if confirmed:
        assert stages.stage_score.await_args.args[0].reply_text == confirmed


@pytest.mark.parametrize("both,voice_ack,text_ack,status,attempts", [
    (False, True, None, "sent", ["voice"]),
    (True, True, True, "sent", ["text", "voice"]),
    (True, False, True, "partial", ["text", "voice"]),
    (True, TimeoutError(), True, "partial", ["text", "voice"]),
    (False, False, True, "partial", ["voice", "text"]),
    (False, False, False, "failed", ["voice", "text"]),
    (False, None, None, "unknown", ["voice"]),
    (False, {"delivered": False, "status": "unknown"}, None, "unknown", ["voice"]),
    (False, TimeoutError(), None, "unknown", ["voice"]),
    (True, True, None, "unknown", ["text"]),
])
async def test_voice_receipt_matrix(live, fake_redis, monkeypatch, both, voice_ack, text_ack, status, attempts):
    from storage import takeover_store

    await takeover_store.set_tts_config(fake_redis, "1", enable=True, send_text_also=both)
    monkeypatch.setattr("modality.tts.synthesize_reply", AsyncMock(return_value=b"audio"))
    live.send_text = AsyncMock(side_effect=[text_ack])
    live.send_voice = AsyncMock(side_effect=[voice_ack])
    result = await takeover.send_proactive(fake_redis, "1", "正文")
    assert result["status"] == status
    assert [kind for kind, _ in result["parts"]] == attempts
    assert live.send_text.await_count == attempts.count("text")
    assert live.send_voice.await_count == attempts.count("voice")
    rows = await chat_store.list_messages(fake_redis, "1")
    if status in ("sent", "partial"):
        assert [m["content"] for m in rows] == ["正文"]
        assert rows[0]["delivery_status"] == status and rows[0]["turn_id"] == result["turn_id"]
    else:
        assert not rows and not result["proxy_mid"]


@pytest.mark.parametrize("response,status", [
    ({"status": "ok", "retcode": 0}, "sent"),
    ({"status": "ok", "retcode": 1200}, "failed"),
    ({"status": "failed", "retcode": 100}, "failed"),
    ({"status": "async", "retcode": 1}, "unknown"),
    (ConnectionError(), "unknown"), (None, "unknown"),
])
async def test_onebot_real_adapter_ack(live, fake_redis, monkeypatch, response, status):
    import adapter
    monkeypatch.setattr(adapter, "_current", adapter.OnebotAdapter())
    action = AsyncMock(side_effect=[response])
    monkeypatch.setattr(ws_client, "call_action", action)
    monkeypatch.setattr(runner, "stage_tool_loop", AsyncMock(return_value="你好。"))
    await (await start("1", "问"))
    await turns.drain_background()
    action.assert_awaited_once()
    rows = await chat_store.list_messages(fake_redis, "1")
    assert rows[0]["delivery_status"] == status
    assert [r["content"] for r in rows] == (["问", "你好"] if status == "sent" else ["问"])


async def test_sticker_inside_text_partial(live, fake_redis, monkeypatch, tmp_path):
    import adapter
    from storage import sticker_store

    monkeypatch.setattr(adapter, "_current", adapter.OnebotAdapter())
    monkeypatch.setattr("adapter.onebot.STICKER_SEND_DELAY", (0, 0))
    monkeypatch.setattr(sticker_store, "find_sticker", AsyncMock(return_value=tmp_path / "mock.gif"))
    monkeypatch.setattr(sticker_store, "read_bytes", lambda path: b"GIF")
    action = AsyncMock(side_effect=[{"status": "ok"}, {"status": "ok"}, None])
    monkeypatch.setattr(ws_client, "call_action", action)
    monkeypatch.setattr(runner, "stage_tool_loop", AsyncMock(return_value="先发[表情包: 开心]尾句"))
    await (await start("1", "问"))
    await turns.drain_background()
    rows = await chat_store.list_messages(fake_redis, "1")
    assert rows[1]["content"] == "先发\n[表情包: 开心]" and rows[1]["delivery_status"] == "partial"
    assert rows[1]["delivery_parts"] == '[["text","sent"],["sticker","sent"],["text","unknown"]]'
    assert action.await_count == 3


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
