"""
M3 回归。使用内存 Redis、可控回执和事件屏障验证真实 QQ 入口。
2026-12-30 新增并发、历史一致性和评分时序测试。
"""
from unittest.mock import AsyncMock

import pytest

from onebot import ws_client
from storage import chat_store
from takeover import service as takeover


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
