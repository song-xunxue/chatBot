"""
双栈 QQ 回合投递。插件只提供计划，执行器统一判定回执、降级和有效正文。
2026-12-30 新增分段、表情包、语音及主动发送共用的投递逻辑。
"""
import asyncio
import json
import logging
from dataclasses import dataclass, field
from typing import Literal

logger = logging.getLogger(__name__)
Status = Literal["sent", "partial", "failed", "unknown"]


@dataclass
class DeliveryPlan:
    segments: list[tuple[str, float]] = field(default_factory=list)  # 正文、发前间隔（秒）
    voice: dict | None = None
    send_text_also: bool = False


@dataclass
class DeliveryResult:
    # 不持久化未确认文本、原始响应、二进制或异常详情。
    parts: list[tuple[str, Status]] = field(default_factory=list)
    confirmed: list[str] = field(default_factory=list)
    mode: str = ""

    @property
    def status(self) -> Status:
        states = {state for _, state in self.parts}
        if "sent" in states:
            return "sent" if len(states) == 1 else "partial"
        return "unknown" if "unknown" in states else "failed"

    @property
    def text(self) -> str:
        return "\n".join(self.confirmed)

    def metadata(self) -> dict[str, str]:
        return {"delivery_status": self.status, "delivery_parts": json.dumps(self.parts, separators=(",", ":"))}


async def _attempt(result: DeliveryResult, kind: str, content: str | None, action) -> Status:
    """每个物理气泡独立确认。未知回执不能作为补发依据。"""
    from adapter import SendError
    try:
        ack = await action
    except SendError as exc:
        for part_kind, text in exc.confirmed:
            result.parts.append((part_kind, "sent"))
            result.confirmed.append(text)
        status = exc.status
        kind = exc.kind
    except (TimeoutError, ConnectionError):
        status = "unknown"
    except RuntimeError:
        status = "failed"
    except Exception as exc:
        logger.warning("投递回执异常 kind=%s error=%s", kind, type(exc).__name__)
        status = "unknown"
    else:
        delivered = ack.get("delivered") if isinstance(ack, dict) else ack
        if delivered is True:
            confirmed = ack.get("confirmed") if isinstance(ack, dict) else None
            for part_kind, text in confirmed or [(kind, content)]:
                result.parts.append((part_kind, "sent"))
                if text is not None:
                    result.confirmed.append(text)
            return "sent"
        uncertain = isinstance(ack, dict) and ack.get("status") == "unknown"
        status = "failed" if delivered is False and not uncertain else "unknown"
    result.parts.append((kind, status))
    return status


async def execute(plan: DeliveryPlan, oid: str, content: str, *, msg_id: str = "", msg_seq: int = 1,
                  human_authored: bool = False) -> DeliveryResult:
    """执行一次。分段中断后保留已确认前缀。仅纯语音明确失败时允许文本兜底。"""
    from adapter import get_current_adapter
    from adapter.reply_guard import sanitize_reply

    result = DeliveryResult()
    if not content.strip():
        return result
    adapter = await get_current_adapter()
    result.mode = "passive" if msg_id else "active"

    async def text_part(text: str) -> Status:
        nonlocal msg_seq
        action = adapter.send_text(oid, text, msg_id=msg_id, msg_seq=msg_seq, human_authored=human_authored)
        msg_seq += 1
        return await _attempt(result, "text", text, action)

    if plan.voice is None:
        for text, delay in plan.segments or [(content, 0)]:
            if delay > 0:
                await asyncio.sleep(delay)
            if await text_part(text) != "sent":
                break
        return result

    from modality.tts import synthesize_reply
    from storage.sticker_store import split_reply_with_tokens
    # 表情包单独投递，避免朗读 token。先过同一出站守卫再合成。
    parts = split_reply_with_tokens(content if human_authored else sanitize_reply(content))
    stickers = "".join(f"[表情包: {v}]" for k, v in parts if k == "sticker")
    plain = "".join(v for k, v in parts if k == "text")
    if stickers:
        if await text_part(stickers) != "sent":
            return result
        if not plain.strip():
            result.mode = "sticker+text"
            return result
    if not plain.strip():
        return result
    if plan.send_text_also and await text_part(plain) != "sent":
        return result
    try:
        audio = await synthesize_reply(plain, **plan.voice)
    except Exception as exc:
        logger.warning("回复合成失败 error=%s", type(exc).__name__)
        audio = None
    if audio:
        # 已发同文时只记录语音回执，正文只保存一次。
        action = adapter.send_voice(oid, audio, msg_id=msg_id, msg_seq=msg_seq)
        state = await _attempt(result, "voice", None if plan.send_text_also else plain, action)
        msg_seq += 1
    else:
        state = "failed"
        result.parts.append(("voice", state))
    if state == "sent":
        result.mode = "text+voice" if plan.send_text_also else "voice"
    elif state == "failed" and not plan.send_text_also:
        await text_part(plain)
    return result


async def deliver_reply(ctx) -> None:
    """生成器收尾时执行一次，后续链路只读确认的正文。"""
    if ctx.delivery is not None or ctx.reply_sent or not (ctx.deliver_qq or ctx.qq_msg_id):
        return
    ctx.delivery = await execute(ctx.delivery_plan, ctx.object_id, ctx.reply_text, msg_id=ctx.qq_msg_id)
    ctx.reply_text = ctx.delivery.text
    ctx.reply_sent = bool(ctx.reply_text)
