"""
tts_reply 插件(回复转语音,M-tts 2026-08-04)
2026-12-30 单独规划语音与可选的前置文本。发送、失败和未知回执由 pipeline.delivery 处理。

日期: 2026-08-04

2026-08-04
变更说明：
  1. M-tts-3 新建 tts_reply 插件:on_message_out 整合 TTS+转码+上传+发语音,两开关语义
  2. M-tts-6 重构:链路抽到 modality.tts.send_voice_reply 共享助手(插件+takeover 复用),本插件仅读 config 调用
"""
from plugins.base import Plugin, HookResult


class TTSReplyPlugin(Plugin):
    """回复转语音发送。config_schema 参数(voice/speed/gain/emotion_enable/send_text_also + top_k/top_p/temperature/batch_size/repetition_penalty)面板可配。"""

    async def on_message_out(self, ctx):
        if ctx.reply_sent or not ctx.reply_text or not ctx.qq_msg_id:
            return HookResult.CONTINUE
        params = await self.get_params(ctx.object_id)
        from modality.tts import resolve_voice
        # 当前音色:优先克隆 uri(面板「设为当前」),回退 config 预设
        voice = await resolve_voice(self.pctx.redis, ctx.object_id, params.get("voice") or "claire")
        # 合成参数从 config 透传(面板可调;GPT-SoVITS 用,其他 provider 忽略 kwargs)
        ctx.delivery_plan.voice = dict(
            voice=voice,
            speed=float(params.get("speed", 1.0)),
            gain=float(params.get("gain", 0.0)),
            emotion_enable=bool(params.get("emotion_enable", True)),
            top_k=int(params.get("top_k", 15)),
            top_p=float(params.get("top_p", 1.0)),
            temperature=float(params.get("temperature", 1.0)),
            batch_size=int(params.get("batch_size", 4)),
            repetition_penalty=float(params.get("repetition_penalty", 1.35)),
            fragment_interval=float(params.get("fragment_interval", 0.3)),
            sample_steps=int(params.get("sample_steps", 8)),
        )
        ctx.delivery_plan.send_text_also = bool(params.get("send_text_also", False))
        return HookResult.CONTINUE
