"""
Singing Provider —— 歌声合成 SVS(2026-11-24 能力工具化第二批,方案一)。
TTS 只会念白不会唱歌(DSH 生态同结论:「唱歌需要专门的唱歌模型,否则没有调子」);
本模块接专门的歌声合成模型。首版对接 ACE-Step(开源 SVS,Apache-2.0,本地部署形态):
POST {api_base}/generate {lyrics, prompt(风格 tags)} → audio url/b64/bytes。

期望管理(用户已知晓):RTX 4060 Laptop 8GB 跑 ACE-Step 3.5B 属边际配置(offload 后慢),
效果须实测再定去留;未部署/失败时 SingTool 自动降级 TTS 念白(不会唱就念,告知用户)。

日期: 2026-11-24

2026-11-24
变更说明：
  1. 新建:SingingProvider ABC + AceStepSingingProvider(本地 HTTP 服务形态) + StubSingingProvider
     + get_singing() 工厂(读 settings.sing_provider;sing_enable 总开关在工具注册层)
"""
import base64
import logging
from abc import ABC, abstractmethod

import httpx

from core.config import settings

logger = logging.getLogger(__name__)


class SingingProvider(ABC):
    """歌声合成 provider 抽象:synthesize_song 返回音频 bytes(wav/mp3);
    失败抛异常(调用方降级念白)。"""

    name: str = ""

    @abstractmethod
    async def synthesize_song(self, lyrics: str, style: str = "") -> bytes:
        ...


class AceStepSingingProvider(SingingProvider):
    """ACE-Step 本地推理服务(用户单独部署,HTTP API 形态)。
    请求体 {lyrics, prompt}:lyrics=歌词(可含 [verse]/[chorus] 结构标记),prompt=风格描述
    (如 "pop, female vocal, upbeat")。响应兼容三种形态:audio bytes 直返 /
    JSON {audio: url} / JSON {audio_base64: ...}——部署侧用哪种都能吃。"""

    name = "acestep"

    def __init__(self, api_base: str = "", model: str = ""):
        self.api_base = (api_base or settings.sing_api_base).rstrip("/")
        self.model = model or settings.sing_model

    async def synthesize_song(self, lyrics: str, style: str = "") -> bytes:
        payload = {"lyrics": lyrics, "prompt": style or "pop"}
        if self.model:
            payload["model"] = self.model
        async with httpx.AsyncClient(timeout=600.0) as client:   # 本地推理慢,长超时
            resp = await client.post(f"{self.api_base}/generate", json=payload)
            resp.raise_for_status()
            ctype = resp.headers.get("content-type", "")
            if "application/json" in ctype:
                data = resp.json()
                if data.get("audio_base64"):
                    return base64.b64decode(data["audio_base64"])
                if data.get("audio"):
                    audio = await client.get(data["audio"])
                    audio.raise_for_status()
                    return audio.content
                raise RuntimeError(f"歌声响应无 audio 字段: {str(data)[:200]}")
            return resp.content   # 二进制直返


class StubSingingProvider(SingingProvider):
    """占位 provider(未部署/未配置降级):synthesize_song 返空 bytes,调用方走念白降级。"""

    name = "stub"

    async def synthesize_song(self, lyrics: str, style: str = "") -> bytes:
        return b""


def get_singing() -> SingingProvider:
    """按 settings.sing_provider 实例化;未知名/空降级 stub。"""
    name = (settings.sing_provider or "").lower()
    if name == "acestep":
        return AceStepSingingProvider()
    return StubSingingProvider()
