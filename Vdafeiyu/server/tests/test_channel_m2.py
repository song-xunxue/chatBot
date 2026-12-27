"""
M2 通道权限、路由租期和任务状态机的离线回归。
日期: 2026-12-27
2026-12-27 使用独立 Redis 客户端模拟并发回执、端点过期及服务重启。
"""
import asyncio
import json
from unittest.mock import AsyncMock

import fakeredis
import httpx
import pytest
from fastapi import FastAPI

from api import rest_channel
from channel import service
from core.config import settings
from tools import channel as tools
from tools.base import ToolContext


@pytest.fixture(autouse=True)
def policy(monkeypatch):
    monkeypatch.setattr(settings, "channel_enable", True)
    monkeypatch.setattr(settings, "access_token", "test-panel")
    monkeypatch.setattr(settings, "channel_owner_qq", "")
    monkeypatch.setattr(settings, "channel_dsh_endpoint", "")
    for key, value in (("channel_token", "test-peer"), ("channel_allowed_qq", "10001"),
                       ("channel_allow_write", False), ("channel_heartbeat_ttl", 180)):
        if hasattr(settings, key):
            monkeypatch.setattr(settings, key, value)


@pytest.fixture
async def api(fake_redis):
    app = FastAPI()
    app.include_router(rest_channel.router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="http://test/api/v1/channel/") as client:
        yield client


def _auth(peer=False):
    return {"X-Access-Token": "test-peer" if peer else "test-panel"}


async def _register(r):
    await service.register_sessions(r, [{"id": "s", "alive": True}],
                                    {"base": "http://127.0.0.1:50001", "token": "tmp"})


async def _task(r, status="running"):
    rec = {"id": "t1", "session_id": "s", "status": status, "text": "测试任务", "created_ts": service._now()}
    await r.hset(service._K_TASKS, "t1", json.dumps(rec))


async def test_header_only_and_separate_roles(api, fake_redis, monkeypatch):
    assert (await api.get("status?token=test-panel")).status_code == 401
    assert (await api.get("sessions", headers=_auth(True))).status_code == 401
    assert (await api.post("sessions", headers=_auth(), json={"sessions": []})).status_code == 401
    assert (await api.post("sessions", headers=_auth(True), json={"sessions": []})).status_code == 200
    assert (await api.get("status", headers=_auth(True))).status_code == 200
    assert (await api.get("tasks", headers=_auth())).status_code == 200
    assert (await api.post("dispatch", headers=_auth(True), json={})).status_code == 401
    monkeypatch.setattr(settings, "channel_token", settings.access_token)
    assert (await api.post("sessions", headers=_auth(), json={"sessions": []})).status_code == 401
    assert not await fake_redis.hlen(service._K_TASKS)


@pytest.mark.parametrize("key,value", [("allow_write", "false"), ("wait", "true"), ("wait", 1),
                                       ("allow_write", None), ("timeout", True), ("timeout", -1), ("timeout", 99999)])
async def test_dispatch_validates_types_before_io(api, fake_redis, monkeypatch, key, value):
    post = AsyncMock(return_value={})
    monkeypatch.setattr(service, "dispatch", post)
    resp = await api.post("dispatch", headers=_auth(), json={"session_id": "s", "text": "检查", key: value})
    assert resp.status_code in (400, 422)
    post.assert_not_awaited()


async def test_write_denied_without_explicit_enable(api, fake_redis):
    response = await api.post("dispatch", headers=_auth(), json={"session_id": "s", "text": "检查", "allow_write": True})
    assert response.status_code == 403
    assert not await fake_redis.hlen(service._K_TASKS)


async def test_result_and_heartbeat_strict_boolean(api, fake_redis):
    await _task(fake_redis)
    res = await api.post("task/t1/result", headers=_auth(True), json={"ok": "false"})
    assert res.status_code in (400, 422)
    assert (await service.get_task(fake_redis, "t1"))["status"] == "running"
    res = await api.post("sessions", headers=_auth(True), json={"sessions": [{"id": "s", "alive": "false"}]})
    assert res.status_code in (400, 422)
    assert await service.list_sessions(fake_redis) == []


@pytest.mark.parametrize("oid", ["", "100010", "dsh-test", "group:10001"])
async def test_all_qq_tools_block_before_lookup(fake_redis, oid):
    ctx = ToolContext(redis=None, object_id=oid)
    for cls in (tools.HarnessListSessions, tools.HarnessReadMemory, tools.HarnessSend,
                tools.HarnessDispatch, tools.HarnessTaskStatus):
        result = await cls().execute({"session": "s", "task_id": "t"}, ctx)
        assert "无权" in result or "不能把话再转" in result


async def test_owner_notification_is_not_authorization(fake_redis, monkeypatch):
    monkeypatch.setattr(settings, "channel_owner_qq", "20002")
    who = ToolContext(redis=fake_redis, object_id="20002")
    assert "无权" in await tools.HarnessListSessions().execute({}, who)
    who.object_id = "10001"
    for val in ("false", True, 1):
        args = {"session": "s", "task": "检查", "allow_write": val}
        assert "只读" in await tools.HarnessDispatch().execute(args, who)
    monkeypatch.setattr(settings, "channel_enable", False)
    assert "无权" in await tools.HarnessListSessions().execute({}, who)


@pytest.mark.parametrize("base,token", [("https://example.invalid:5010", "k"), ("http://127.0.0.1:12/path", "k"),
                                        ("http://127.0.0.1:70000", "k"), ("http://localhost:42", ""),
                                        ("http://127.0.0.1:22", "bad\r\nvalue")])
async def test_invalid_route_rejected_without_mutation(fake_redis, base, token):
    with pytest.raises(service.ChannelError):
        await service.register_sessions(fake_redis, [{"id": "s"}], {"base": base, "token": token})
    assert not await service.list_sessions(fake_redis)
    assert not await fake_redis.exists(service._K_DSH)


async def test_stale_route_cannot_dispatch_or_be_revived_by_chat(fake_redis, monkeypatch):
    await _register(fake_redis)
    now = service._now()
    monkeypatch.setattr(service, "_now", lambda: now + 181_000)
    await service.touch_session(fake_redis, "s", inc_turn=True)
    status = await service.status(fake_redis)
    assert status["sessions_online"] == 0 and not status["dsh_plugin_online"]
    assert not (await service.list_sessions(fake_redis))[0]["alive"]
    with pytest.raises(service.ChannelError, match="不在线"):
        await service.dispatch(fake_redis, "s", "测试")
    assert not await fake_redis.hlen(service._K_TASKS)


async def test_wrong_session_rejected_before_pipeline(fake_redis, monkeypatch):
    await _task(fake_redis)
    touch = AsyncMock(side_effect=AssertionError("不应进入生成或创建人设"))
    monkeypatch.setattr(service, "touch_session", touch)
    for tid in ("t1", "missing"):
        with pytest.raises(service.ChannelError):
            await service.handle_inbound(fake_redis, "other", "冒领", task_id=tid)
    with pytest.raises(service.ChannelError):
        await service.report_task_result(fake_redis, "t1", "冒领", session_id="other")
    assert (await service.get_task(fake_redis, "t1"))["session_id"] == "s"
    touch.assert_not_awaited()


async def test_failed_receipt_replay_notifies_once_across_connections(monkeypatch):
    server = fakeredis.FakeServer()
    monkeypatch.setattr(settings, "channel_owner_qq", "10001")
    notify = AsyncMock()
    monkeypatch.setattr(service, "_notify_owner", notify)
    async with fakeredis.FakeAsyncRedis(server=server, decode_responses=True) as r:
        await _task(r)
        async with fakeredis.FakeAsyncRedis(server=server, decode_responses=True) as other:
            await asyncio.gather(*(service.report_task_result(c, "t1", "失败", ok=False) for c in [r, other] * 5))
            rec = await service.report_task_result(other, "t1", "迟到成功", ok=True)
        assert rec["status"] == "failed" and rec["result"] == "失败"
        assert notify.await_count == 1


async def test_unknown_after_restart_accepts_late_result(fake_redis, monkeypatch):
    await _task(fake_redis, "queued")
    now = service._now()
    monkeypatch.setattr(service, "_now", lambda: now + 86400_000)
    assert (await service.get_task(fake_redis, "t1"))["status"] == "unknown"
    assert (await service.status(fake_redis))["tasks"] == {"unknown": 1}
    assert (await service.list_tasks(fake_redis, "unknown"))[0]["id"] == "t1"
    rec = await service.report_task_result(fake_redis, "t1", "晚到", session_id="s")
    assert rec["status"] == "done"


async def test_concurrent_request_id_and_replay_after_disconnect(fake_redis, monkeypatch):
    """客户端重复提交只投递一次，重试不需要目标会话仍在线。"""
    await _register(fake_redis)
    posts = []

    async def receive(self, url, json, headers):
        posts.append(json)
        await asyncio.sleep(0)
        return httpx.Response(200, json={"status": "accepted"})

    monkeypatch.setattr(httpx.AsyncClient, "post", receive)
    results = await asyncio.gather(*(service.dispatch(fake_redis, "s", "测试", request_id="job1") for _ in range(20)))
    assert len({rec["id"] for rec in results}) == len(posts) == 1
    await fake_redis.delete(service._K_DSH)
    retry = await service.dispatch(fake_redis, "s", "测试", request_id="job1")
    assert retry["id"] == posts[0]["task_id"] and retry["status"] == "running"
    with pytest.raises(service.ChannelError, match="不同"):
        await service.dispatch(fake_redis, "s", "新内容", request_id="job1")
    assert len(posts) == 1


async def test_disconnect_retains_id_and_late_receipt(fake_redis, monkeypatch):
    await _register(fake_redis)
    post = AsyncMock(side_effect=httpx.ReadTimeout("连接中断"))
    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    rec = await service.dispatch(fake_redis, "s", "查询", request_id="job")
    assert rec["status"] == "unknown"
    await service.report_task_result(fake_redis, rec["id"], "补报成功", session_id="s")
    retry = await service.dispatch(fake_redis, "s", "查询", request_id="job")
    assert retry["status"] == "done" and retry["result"] == "补报成功"
    assert post.await_count == 1


async def test_callback_beats_late_ack_and_notification_uncertain(fake_redis, monkeypatch):
    await _register(fake_redis)
    monkeypatch.setattr(settings, "channel_owner_qq", "10001")
    send = AsyncMock(return_value={"delivered": False})
    monkeypatch.setattr("takeover.service.send_proactive", send)

    async def receive(self, url, json, headers):
        await service.report_task_result(fake_redis, json["task_id"], "失败", ok=False, session_id="s")
        return httpx.Response(200, json={"status": "accepted"})

    monkeypatch.setattr(httpx.AsyncClient, "post", receive)
    task = await service.dispatch(fake_redis, "s", "测试", wait=True)
    assert task["status"] == "failed" and task["notification"] == "unknown"
    await service.report_task_result(fake_redis, task["id"], "重放")
    send.assert_awaited_once()


async def test_inbound_replay_skips_model_and_chat_effects(fake_redis, monkeypatch):
    await _task(fake_redis)
    run = AsyncMock(return_value={"session_id": "s", "turns": 4, "task_id": "t1", "reply": "收到"})
    monkeypatch.setattr(service, "_run_turn", run)
    replies = await asyncio.gather(*(service.handle_inbound(fake_redis, "s", "完成", task_id="t1") for _ in range(8)))
    assert all(row["reply"] == "收到" and row["turns"] == 4 for row in replies)
    assert sum(row.get("replayed", False) for row in replies) == 7
    run.assert_awaited_once()
    assert "_claim" not in await service.get_task(fake_redis, "t1")


async def test_aborted_turn_releases_reservation(fake_redis, monkeypatch):
    await _task(fake_redis)
    turn = AsyncMock(side_effect=[service.ChannelError("生成失败"), {"turns": 1, "reply": "收到"}])
    monkeypatch.setattr(service, "_run_turn", turn)
    with pytest.raises(service.ChannelError):
        await service.handle_inbound(fake_redis, "s", "第一条", task_id="t1")
    await service.handle_inbound(fake_redis, "s", "第二条", task_id="t1")
    assert (await service.get_task(fake_redis, "t1"))["result"] == "第二条"


async def test_expired_or_missing_session_does_not_send(fake_redis, monkeypatch):
    await _register(fake_redis)
    await service.register_sessions(fake_redis, [{"id": "other", "alive": False}])
    post = AsyncMock()
    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    for sid in ("s", "other", "missing"):
        with pytest.raises(service.ChannelError, match="不在线"):
            await service.dispatch(fake_redis, sid, "测试")
    assert await fake_redis.hlen(service._K_TASKS) == 0
    post.assert_not_awaited()


async def test_status_counts_all_tasks_without_exposing_credentials(fake_redis):
    await _register(fake_redis)
    await fake_redis.hset(service._K_TASKS, mapping={f"t{i}": '{"status":"done"}' for i in range(247)})
    result = await service.status(fake_redis)
    assert result["tasks"] == {"done": 247}
    assert "tmp" not in json.dumps(result)
    assert 0 < await fake_redis.ttl(service._K_DSH) <= settings.channel_heartbeat_ttl


async def test_explicit_write_requires_admin_and_switch(fake_redis, monkeypatch, api):
    await _register(fake_redis)
    monkeypatch.setattr(settings, "channel_allow_write", True)
    dispatched = AsyncMock(return_value={"status": "running"})
    monkeypatch.setattr(service, "dispatch", dispatched)
    body = {"session_id": "s", "text": "写入", "allow_write": True}
    assert (await api.post("dispatch", json=body, headers=_auth(True))).status_code == 401
    dispatched.assert_not_awaited()
    assert (await api.post("dispatch", json=body, headers=_auth())).status_code == 200
    assert dispatched.await_args.kwargs["allow_write"] is True
    result = await tools.HarnessDispatch().execute(body, ToolContext(fake_redis, "10001"))
    assert "只读" in result and dispatched.await_count == 1


async def test_disabled_channel_rejects_authenticated_request(api, monkeypatch):
    monkeypatch.setattr(settings, "channel_enable", False)
    assert (await api.get("status", headers=_auth())).status_code == 404
    assert (await api.post("sessions", json={"sessions": []}, headers=_auth(True))).status_code == 404


async def test_malformed_roster_does_not_make_real_sessions_offline(api, fake_redis):
    await _register(fake_redis)
    res = await api.post("sessions", json={"sessions": [{}]}, headers=_auth(True))
    assert res.status_code == 400
    assert (await service.list_sessions(fake_redis))[0]["alive"] is True


async def test_expired_claim_can_be_recovered_after_restart(fake_redis, monkeypatch):
    from channel import ledger
    await _task(fake_redis)
    now = service._now()
    await ledger.claim(fake_redis, "t1", "s", "old-owner", now)
    with pytest.raises(service.ChannelError, match="正在处理"):
        await ledger.claim(fake_redis, "t1", "s", "other", now)
    monkeypatch.setattr(service, "_now", lambda: now + ledger.CLAIM_MS + 1)
    await ledger.claim(fake_redis, "t1", "s", "new-owner", service._now())
    with pytest.raises(service.ChannelError, match="认领已过期"):
        await service.report_task_result(fake_redis, "t1", "迟到的旧生成", session_id="s", nonce="old-owner")
    rec = await service.report_task_result(fake_redis, "t1", "新生成", session_id="s", nonce="new-owner")
    assert rec["result"] == "新生成"
