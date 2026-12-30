"""
onebot 适配器(V3.0 M-V3-1):经 NapCat 反向 WS 发 OneBot v11 Action。
出站通道由 onebot/ws_client 维护(NapCat 主动连入的 WS 连接);本适配器只发 Action + 等响应。

- 文本:send_private_msg;出站守卫与 official 同构(human_authored=False 过 sanitize_reply,架构 #3)。
- 语音:record 段 + base64(通用音频 wav/mp3;NapCat 内置 ffmpeg 自转 silk,勿自转——见 2026-10-01 变更)。
- msg_id/msg_seq 忽略(OneBot 个人号无被动回复窗口/月配额概念,主动直发)。
- 失败抛 RuntimeError(未连接/retcode 非 0),调用方(webhook 式降级/插件兜底)逻辑同 official。
- 表情包(2026-09-15):文本中 [表情包: 描述] token → sticker_store.find_sticker 库匹配 →
  image 段(base64)发真实表情包;未匹配 token 保留字面文本(透明可排查,不静默丢)。
  覆盖所有 send_text 路径(pipeline 下发/分段插件每段/面板代答主动发送),管理员在面板
  发 token 亦可发真实表情包。
- 表情包独立成条(2026-09-15 #2,用户习惯反馈):表情包不与文本混发同一条消息——
  文本(若有)一条、每个表情包各一条,分开 send_private_msg,条间随机 0.4~0.9s 拟人间隔。

日期: 2026-08-16

2026-09-15
变更说明：
    1. send_text 表情包 token 翻译(收发功能;segment array 天然支持 image 段)
    2. 表情包独立成条:文本与表情包拆成多次独立 send(聊天习惯),条间随机小延迟

2026-10-01
变更说明：
    1. 修语音 1s 截断:send_voice 收通用音频 bytes(wav/mp3)直发 record 段,由 NapCat
       内置 ffmpeg 自转 silk。此前自编 silk(pysilk tencent=True)NapCat 算出时长 0s,
       QQ 侧只显 1s(线上对照实验:NapCat 自转 12.7s 完整,自编 silk 0s)。
"""
import asyncio
import base64
import logging
import random

from adapter.reply_guard import sanitize_reply
from onebot import ws_client

logger = logging.getLogger(__name__)

# 表情包独立成条后的条间延迟区间(秒):拟人连发节奏,同 continuous_send 分段间隔同量级
STICKER_SEND_DELAY = (0.4, 0.9)


class SendError(RuntimeError):
    """保留本次文本中已经确认的气泡，兼容原有 RuntimeError 调用方。"""

    def __init__(self, status: str, kind: str, confirmed: list[tuple[str, str]]):
        super().__init__(f"OneBot {kind} {status}")
        self.status = status
        self.kind = kind
        self.confirmed = confirmed


async def _send(oid: str, segments: list[dict], kind: str, confirmed: list[tuple[str, str]]) -> dict:
    try:
        response = await ws_client.call_action("send_private_msg", {"user_id": int(oid), "message": segments})
    except ws_client.NotConnected as exc:
        raise SendError("failed", kind, confirmed) from exc
    except Exception as exc:
        # 写帧中途断连时无法证明对端没收到。
        raise SendError("unknown", kind, confirmed) from exc
    if isinstance(response, dict):
        if response.get("status") == "ok" and response.get("retcode", 0) in (0, "0"):
            return response
        if response.get("status") in ("failed", "ok"):
            raise SendError("failed", kind, confirmed)
    raise SendError("unknown", kind, confirmed)


class OnebotAdapter:
    """OneBot v11(NapCat 真人号)出站。"""

    async def send_text(self, oid: str, content: str, *, msg_id: str = "",
                        msg_seq: int = 1, human_authored: bool = False) -> dict:
        text = content if human_authored else sanitize_reply(content)
        # 审查#2(CQ 注入防护):message 用 array 格式,text 段不做 CQ 码解析——
        # 回复文本中的 [CQ:...] 字面量(用户诱导/引用)不会被 NapCat 解析成媒体/At。
        # [表情包: x] token 翻译成独立 image 消息(表情包单独成条,不与文本混发)
        confirmed = []
        if not text.strip():
            raise SendError("failed", "text", confirmed)
        messages = await self._build_messages(text)
        for i, (segs, body) in enumerate(messages):
            if i:
                await asyncio.sleep(random.uniform(*STICKER_SEND_DELAY))
            kind = "sticker" if segs[0]["type"] == "image" else "text"
            r = await _send(oid, segs, kind, confirmed)
            confirmed.append((kind, body))
        return {"delivered": True, "mode": "onebot_text", "response": r, "confirmed": confirmed}

    @staticmethod
    async def _build_messages(text: str) -> list[tuple[list[dict], str]]:
        """文本 → 独立消息列表(每条 = OneBot 段数组与对应历史文本):文本 run 一条 +
        每个 [表情包: 描述] token 各一条(image 段)。token 未匹配库文件时保留字面文本
        (透明,便于排查描述偏差);软失败不影响文本发送;无 token = 单条纯文本。"""
        from storage import sticker_store
        from storage.redis_client import get_redis
        try:
            redis = await get_redis()
            parts: list[tuple[list[dict], str]] = []           # 独立消息列表
            text_run: list[str] = []               # 文本片段累积(合成一条)

            def _flush_text() -> None:
                joined = "".join(text_run).strip("\n")   # 去条边界的换行(token 分隔的排版产物)
                if joined:
                    parts.append(([{"type": "text", "data": {"text": joined}}], joined))
                text_run.clear()

            for kind, val in sticker_store.split_reply_with_tokens(text):
                if kind == "text":
                    if val:
                        text_run.append(val)
                    continue
                path = await sticker_store.find_sticker(redis, val)
                if path is not None:
                    b64 = base64.b64encode(sticker_store.read_bytes(path)).decode()
                    _flush_text()                  # 表情包前先把累积文本成条
                    image = {"type": "image", "data": {"file": f"base64://{b64}"}}
                    parts.append(([image], f"[表情包: {val}]"))
                    logger.info("表情包下发(独立成条): %s -> %s", val, path.name)
                else:
                    logger.info("表情包未匹配库,保留字面文本: %s", val)
                    text_run.append(f"[表情包: {val}]")
            _flush_text()
            if not parts:
                parts = [([{"type": "text", "data": {"text": text}}], text)]
            return parts
        except Exception:
            logger.exception("表情包消息构建失败(回退纯文本)")
            return [([{"type": "text", "data": {"text": text}}], text)]

    async def send_voice(self, oid: str, audio_bytes: bytes, *, msg_id: str = "",
                         msg_seq: int = 1, content: str = "") -> dict:
        # 音频原样直传(wav/mp3 由 NapCat 自转 silk——自编 silk 其时长解析为 0,见头部 2026-10-01)
        b64 = base64.b64encode(audio_bytes).decode()
        # array 格式:record 段(base64)+ 可选 text 附文段;text 段免 CQ 解析(同上)
        segs = []
        if content:
            segs.append({"type": "text", "data": {"text": content}})
        segs.append({"type": "record", "data": {"file": f"base64://{b64}"}})
        r = await _send(oid, segs, "voice", [])
        return {"delivered": True, "mode": "onebot_voice", "response": r}

    async def send_image(self, oid: str, image_bytes: bytes, *, msg_id: str = "",
                         msg_seq: int = 1, content: str = "") -> dict:
        """发任意图片(2026-11-24 生图/媒体能力新增):image 段(base64)直发,
        可选附文段同条;gif/png/jpg 都由 NapCat 直传。表情包 token 翻译层之外的第一条
        通用图片出站路径(生图工具/REST media 端点共用)。"""
        b64 = base64.b64encode(image_bytes).decode()
        segs = []
        if content:
            segs.append({"type": "text", "data": {"text": content}})
        segs.append({"type": "image", "data": {"file": f"base64://{b64}"}})
        r = await _send(oid, segs, "image", [])
        return {"delivered": True, "mode": "onebot_image", "response": r}

    async def init(self) -> None:
        pass   # WS 通道由 ws_client 路由被动建立(NapCat 连入),无需主动初始化

    async def close(self) -> None:
        await ws_client.shutdown()
