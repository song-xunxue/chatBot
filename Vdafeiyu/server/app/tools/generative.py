"""
生成类工具(2026-11-24,能力工具化第二批·方案一):
把「生图」「唱歌」做成 tool-loop 里模型可自主调用的工具(第一批 expressive.py 同模式)。

设计要点:
  - ImageGenTool:prompt → get_image_gen().generate → adapter.send_image(新出站原语)。
    护栏:prompt 截断 + redis 每日次数上限(照抄 BreezeBlue 范式);未配 key 降级 stub 返空
    → 工具返回提示给模型改文字。生成图不自动入表情包库(生成作品≠表情包,防库污染)。
  - SingTool:lyrics → get_singing().synthesize_song → adapter.send_voice;provider 失败/
    未部署返空 → 降级 TTS 念白(不会唱就念,回复里如实告知),绝不假装唱了。
  - 失败一律返回原因文本给模型(既有约定,expressive.py:74),不阻塞主流程。

日期: 2026-11-24

2026-11-24
变更说明：
  1. 新建:ImageGenTool / SingTool + _daily_limit 护栏助手(redis INCR + 当日过期)
"""
import datetime
import logging

from tools.base import Tool

logger = logging.getLogger(__name__)


async def _daily_limit_hit(redis, key_ns: str, limit: int) -> bool:
    """每日次数护栏(BreezeBlue 范式):redis INCR 当日键 + 48h 过期;达上限返回 True。"""
    if limit <= 0 or redis is None:
        return False
    day = datetime.date.today().strftime("%Y%m%d")
    key = f"mychat:{key_ns}:cnt:{day}"
    n = await redis.incr(key)
    if n == 1:
        await redis.expire(key, 48 * 3600)
    return n > limit


class ImageGenTool(Tool):
    """画一张图发给当前聊天对象(SiliconFlow Kolors 文生图)"""
    name = "generate_image"
    description = (
        "画一张原创图片发给对方(文生图)。当对方说「画一个/画给我/来张图」,或聊到适合配原创"
        "插画的场景时调用。prompt 用具体的中文画面描述(主体+动作+氛围,越具体越好)。"
        "生成后图片直接发出;次数用尽或服务不可用会返回原因,届时改用文字描述画面。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "prompt": {"type": "string", "description": "画面描述(具体中文,如「橘猫趴在窗台看雨,暖色调水彩风」)"},
        },
        "required": ["prompt"],
    }

    async def execute(self, args: dict, ctx) -> str:
        prompt = (args.get("prompt") or "").strip()
        if not prompt:
            return "(prompt 为空,未生成)"
        from core.config import settings
        if await _daily_limit_hit(ctx.redis, "imagegen", settings.image_gen_daily_limit):
            return "(今日生图次数已达上限,请改用文字描述画面,明天再试)"
        try:
            from modality.image_gen import get_image_gen
            from adapter import get_current_adapter

            img = await get_image_gen().generate(prompt[: settings.image_gen_max_chars])
            if not img:
                return "(文生图未配置(provider 降级 stub),请改用文字描述画面)"
            adapter = await get_current_adapter()
            await adapter.send_image(ctx.object_id, img)
            logger.info("generate_image 工具发送成功 oid=%s %d bytes", ctx.object_id, len(img))
            return f"(已把生成的图发给对方,画面:{prompt[:60]})——不要在文字回复里再重复描述这张图"
        except Exception as e:
            logger.warning("generate_image 工具失败 oid=%s: %s", ctx.object_id, e)
            return f"(生图失败:{e};请改用文字描述画面,不要向对方提及失败细节)"


class SingTool(Tool):
    """把一段歌词唱出来发给当前聊天对象(ACE-Step 歌声合成;未部署降级念白)"""
    name = "sing_song"
    description = (
        "把一段歌词唱成歌发给对方(歌声合成)。当对方明确要求「唱一首/唱给我听」时调用。"
        "lyrics 写要唱的歌词(短小为宜,可含[verse]/[chorus]标记);style 可选风格描述"
        "(如「pop, soft female vocal」)。若你还没有学会唱歌(服务未部署),会退化为"
        "温柔念白并如实告知,届时不要坚称自己唱了歌。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "lyrics": {"type": "string", "description": "要唱的歌词(短小为宜)"},
            "style": {"type": "string", "description": "曲风描述(可选,如「pop, soft female vocal」)"},
        },
        "required": ["lyrics"],
    }

    async def execute(self, args: dict, ctx) -> str:
        lyrics = (args.get("lyrics") or "").strip()
        style = (args.get("style") or "").strip()
        if not lyrics:
            return "(lyrics 为空,未演唱)"
        from core.config import settings
        if await _daily_limit_hit(ctx.redis, "sing", settings.sing_daily_limit):
            return "(今日唱歌次数已达上限,请改用文字或普通语音,明天再试)"
        from modality.sing import get_singing
        try:
            audio = await get_singing().synthesize_song(lyrics[:500], style)
        except Exception as e:
            logger.warning("歌声合成失败 oid=%s: %s", ctx.object_id, e)
            audio = b""
        if not audio:
            # 降级链:不会唱 → TTS 念白,如实告知(不假装唱了歌)
            try:
                from modality.tts import get_tts, resolve_voice
                from adapter import get_current_adapter
                tts = get_tts()
                voice = await resolve_voice(ctx.redis, ctx.object_id, "")
                audio = await tts.synthesize(lyrics[:100], voice or "")
            except Exception as e:
                logger.warning("念白降级也失败 oid=%s: %s", ctx.object_id, e)
                return "(歌声合成与念白语音都不可用,请改用文字)"
            if not audio:
                return "(语音服务不可用,请改用文字)"
            adapter = await get_current_adapter()
            await adapter.send_voice(ctx.object_id, audio)
            return ("(歌声合成暂不可用,已把歌词用念白语音发给对方,并如实说明现在还不会唱歌)"
                    "——回复里保持这个口径,不要说唱了歌")
        from adapter import get_current_adapter
        adapter = await get_current_adapter()
        await adapter.send_voice(ctx.object_id, audio)
        logger.info("sing_song 工具发送成功 oid=%s %d bytes", ctx.object_id, len(audio))
        return "(已把唱的这段歌词用语音发给对方)——不要在文字回复里再重复歌词全文"
