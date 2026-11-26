"""
媒体动作 REST(2026-11-24 能力工具化第二批·方案一+方案二):
把「生图/唱歌/发表情包」暴露成 REST 动作端点,供反向 MCP(bot_mcp_server)与面板程序化
调用——与 server 内 tool-loop 工具(tools/generative.py)共用同一 provider/护栏层。

- POST /media/image   {oid, prompt}      生成并发图(文生图,每日上限同工具)
- POST /media/sticker {oid, description} 库内匹配并发表情包(独立成条,复用 token 路径)
- POST /media/sing    {oid, lyrics, style?} 歌声合成并发语音(降级念白同工具口径)

日期: 2026-11-24

2026-11-24
变更说明：
  1. 新建:media 三端点(反向 MCP v2 的 send_sticker/generate_image/sing_song 转发目标)

2026-11-26
变更说明：
  1. 功能开关门控:image/sing 端点与 tool-loop 侧的工具注册同口径(tools/builtin)——
     image_gen_enable / sing_enable 关着时端点返 404,关着的功能不对外暴露,也不占每日额度
"""
import logging

from fastapi import APIRouter, Body, Depends, HTTPException

from api._auth import verify_token
from storage.redis_client import get_redis

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1", tags=["media"])

# 每日护栏键命名空间与工具层(tools/generative._daily_limit_hit)一致,REST 与 tool-loop 共享额度
_NS = {"image": "imagegen", "sing": "sing"}


async def _require_enabled(enabled: bool, name: str) -> None:
    """功能开关门控:与 tools/builtin 的工具注册同口径,关着的功能 REST 也不开放(404)"""
    if not enabled:
        raise HTTPException(status_code=404, detail=f"{name}未启用(功能开关关闭)")


async def _require_oid(oid: str) -> None:
    if not (oid or "").strip().isdigit():
        raise HTTPException(status_code=400, detail="oid 须为 QQ 号(纯数字)")


async def _limit_guard(redis, ns: str, limit: int) -> None:
    """与 tools.generative._daily_limit_hit 同键位(incr 不落额外计数,读-判-增分离会差 1,
    故这里直接复用 incr 语义:预检时已计入本次调用)。"""
    import datetime
    if limit <= 0:
        return
    day = datetime.date.today().strftime("%Y%m%d")
    key = f"mychat:{ns}:cnt:{day}"
    n = await redis.incr(key)
    if n == 1:
        await redis.expire(key, 48 * 3600)
    if n > limit:
        raise HTTPException(status_code=429, detail="今日次数已达上限")


@router.post("/media/image", dependencies=[Depends(verify_token)])
async def media_image(oid: str, body: dict = Body(default={})):
    """文生图并发送。body: {prompt}。返回 {delivered, bytes, model}。
    image_gen_enable 关 → 404(与 generate_image 工具的注册门控同口径)"""
    from core.config import settings
    from modality.image_gen import get_image_gen
    await _require_enabled(settings.image_gen_enable, "文生图")
    await _require_oid(oid)
    prompt = (body.get("prompt") or "").strip()
    if not prompt:
        raise HTTPException(status_code=400, detail="prompt required")
    redis = await get_redis()
    await _limit_guard(redis, _NS["image"], settings.image_gen_daily_limit)
    try:
        img = await get_image_gen().generate(prompt[: settings.image_gen_max_chars])
    except Exception as e:
        logger.warning("media/image 生成失败 oid=%s: %s", oid, e)
        raise HTTPException(status_code=502, detail=f"生成失败: {e}")
    if not img:
        raise HTTPException(status_code=503, detail="文生图未配置(provider 降级 stub)")
    from adapter import get_current_adapter
    adapter = await get_current_adapter()
    await adapter.send_image(oid, img)
    return {"delivered": True, "bytes": len(img), "model": settings.image_gen_model}


@router.post("/media/sticker", dependencies=[Depends(verify_token)])
async def media_sticker(oid: str, body: dict = Body(default={})):
    """发库内表情包。body: {description}。走 send_text 的 token 翻译路径(独立成条)。
    未命中库时返回 matched=false 且不发送(调用方决定下一步,不静默乱发)。"""
    await _require_oid(oid)
    desc = (body.get("description") or "").strip()
    if not desc:
        raise HTTPException(status_code=400, detail="description required")
    from storage import sticker_store
    redis = await get_redis()
    path = await sticker_store.find_sticker(redis, desc)
    if path is None:
        return {"delivered": False, "matched": False, "description": desc}
    from adapter import get_current_adapter
    adapter = await get_current_adapter()
    await adapter.send_text(oid, f"[表情包: {desc}]")
    return {"delivered": True, "matched": True, "description": desc, "file": path.name}


@router.post("/media/sing", dependencies=[Depends(verify_token)])
async def media_sing(oid: str, body: dict = Body(default={})):
    """歌声合成并发送。body: {lyrics, style?}。歌声不可用时自动降级念白(sang=false 如实标注)。
    sing_enable 关 → 404(与 sing_song 工具的注册门控同口径)"""
    from core.config import settings
    from modality.sing import get_singing
    await _require_enabled(settings.sing_enable, "唱歌")
    await _require_oid(oid)
    lyrics = (body.get("lyrics") or "").strip()
    style = (body.get("style") or "").strip()
    if not lyrics:
        raise HTTPException(status_code=400, detail="lyrics required")
    redis = await get_redis()
    await _limit_guard(redis, _NS["sing"], settings.sing_daily_limit)
    try:
        audio = await get_singing().synthesize_song(lyrics[:500], style)
    except Exception as e:
        logger.warning("media/sing 歌声失败 oid=%s: %s", oid, e)
        audio = b""
    sang = bool(audio)
    if not audio:
        # 降级念白(与 SingTool 同口径:如实标注 sang=false)
        from modality.tts import get_tts, resolve_voice
        tts = get_tts()
        voice = await resolve_voice(redis, oid, "")
        audio = await tts.synthesize(lyrics[:100], voice or "")
        if not audio:
            raise HTTPException(status_code=503, detail="歌声与念白语音均不可用")
    from adapter import get_current_adapter
    adapter = await get_current_adapter()
    await adapter.send_voice(oid, audio)
    return {"delivered": True, "sang": sang, "bytes": len(audio)}
