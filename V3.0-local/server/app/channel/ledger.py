"""
通道任务台账。复用旧 Redis 哈希，所有条件写入共用一次乐观事务。
日期: 2026-12-27
2026-12-27 M2 新增派发幂等、入站认领、终态保护、超时核对与通知状态。
"""
import asyncio
import json
from collections.abc import Callable

from redis.exceptions import WatchError

from channel.policy import ChannelError
from core.config import settings

TASKS = "mychat:channel:tasks"
FINAL = frozenset({"done", "failed", "busy", "not_found", "rejected"})
CLAIM_MS = 300_000


def encode(rec: dict) -> str:
    return json.dumps(rec, ensure_ascii=False)


def decode(raw) -> dict:
    if raw is None:
        return {}
    try:
        rec = json.loads(raw)
    except (ValueError, TypeError):
        raise ChannelError("通道记录损坏，请核对台账", 409) from None
    if not isinstance(rec, dict) or not rec:
        raise ChannelError("通道记录格式异常，请核对台账", 409)
    return rec


async def change(redis, key: str, field: str, apply: Callable[[dict], bool]) -> tuple[dict, bool]:
    """WATCH 在多个进程间检测并发写。回调只能修改内存副本，任何外部副作用放在成功提交后。"""
    for attempt in range(12):
        async with redis.pipeline(transaction=True) as pipe:
            try:
                await pipe.watch(key)
                rec = decode(await pipe.hget(key, field))
                if not apply(rec):
                    return rec, False
                pipe.multi()
                pipe.hset(key, field, encode(rec))
                await pipe.execute()
                return rec, True
            except WatchError:
                pass
        await asyncio.sleep(min(0.001 * 2 ** attempt, 0.05))
    raise ChannelError("通道记录正在更新，请稍后核对", 409)


def view(rec: dict, now: int) -> dict:
    """按持久化时间推算待核对状态。即使进程重启，读旧记录也不会自动重发。"""
    rec = dict(rec)
    rec.pop("_claim", None)
    rec.pop("_claim_until", None)
    if rec.get("status") in {"queued", "running"}:
        created = rec.get("created_ts", 0)
        deadline = rec.get("deadline_ts") or (created + settings.channel_task_timeout * 1000)
        if not created or now >= deadline:
            rec.update(status="unknown", error="等待回执超时，需核对，未自动重发")
    return rec


def verify_session(rec: dict, sid: str) -> None:
    if sid and sid != rec.get("session_id"):
        raise ChannelError("任务与回执会话不匹配", 403)


async def reserve(redis, rec: dict) -> tuple[dict, bool]:
    """同一请求标识只允许一个发送者，重试返回原记录，载荷冲突明确拒绝。"""
    if await redis.hsetnx(TASKS, rec["id"], encode(rec)):
        return rec, True
    current = decode(await redis.hget(TASKS, rec["id"]))
    check_request(current, rec)
    return current, False


def check_request(current: dict, rec: dict) -> None:
    for field in ("session_id", "text", "allow_write", "wait", "timeout"):
        if current.get(field) != rec[field]:
            raise ChannelError("请求标识已用于不同的派发内容", 409)


async def acknowledge(redis, tid: str, status: str, error: str, now: int) -> dict:
    """网络返回只更新排队任务。模型回话可能比派发确认更早到达。"""
    def update(rec):
        if rec.get("status") != "queued":
            return False
        rec.update(status=status, error=error, ack_ts=now)
        if status in FINAL:
            rec["done_ts"] = now
        if status == "running":
            rec["deadline_ts"] = now + settings.channel_task_timeout * 1000
        return True

    rec, _ = await change(redis, TASKS, tid, update)
    if not rec:
        raise ChannelError("派发后任务记录缺失，请核对", 409)
    return view(rec, now)


async def claim(redis, tid: str, sid: str, nonce: str, now: int) -> tuple[dict, bool]:
    """生成回复前认领。已终结的任务复用原回复，不再调用模型或累加轮次。"""
    def update(rec):
        if not rec:
            raise ChannelError("任务不存在", 404)
        verify_session(rec, sid)
        if rec.get("status") in FINAL:
            return False
        if rec.get("_claim_until", 0) > now:
            raise ChannelError("此任务正在处理回话", 409)
        rec.update(_claim=nonce, _claim_until=now + CLAIM_MS)
        return True

    return await change(redis, TASKS, tid, update)


async def release(redis, tid: str, nonce: str) -> None:
    def update(rec):
        if rec.get("_claim") != nonce:
            return False
        rec.pop("_claim", None)
        rec.pop("_claim_until", None)
        return True

    await change(redis, TASKS, tid, update)


async def finish(redis, tid: str, sid: str, ok: bool, text: str, reply: str, now: int,
                 notify: bool, nonce: str = "", turns: int = 0) -> tuple[dict, bool]:
    """首个有效终态固定结果与通知资格。提交异常或进程崩溃时保留待核对状态。"""
    def update(rec):
        if not rec:
            return False
        verify_session(rec, sid)
        if rec.get("status") in FINAL:
            return False
        if nonce and rec.get("_claim") != nonce:
            raise ChannelError("回话认领已过期", 409)
        rec.pop("_claim", None)
        rec.pop("_claim_until", None)
        rec.update(status="done" if ok else "failed", done_ts=now, error="",
                   result=text, reply=reply, turns=turns, notification="pending" if notify else "disabled")
        return True

    return await change(redis, TASKS, tid, update)


async def note_notification(redis, tid: str, status: str) -> dict:
    def update(rec):
        if rec.get("notification") != "pending":
            return False
        rec["notification"] = status
        return True

    rec, _ = await change(redis, TASKS, tid, update)
    return rec
