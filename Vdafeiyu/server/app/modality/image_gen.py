"""
Image Generation Provider —— 文生图(2026-11-24 能力工具化第二批,方案一)。
OpenAI/SiliconFlow 同形制 /v1/images/generations(返回 images[].url 再下载字节);
失败/未配 key 时调用方降级(工具返回原因文本给模型,同 expressive 约定)。

V2.0 时代「aiimg 纯插件」调研结论首次落地:选 SiliconFlow Kolors——复用既有
SILICONFLOW_API_KEY(零新增账务),Kolors 免费额度,中文 prompt 友好。

日期: 2026-11-24

2026-11-24
变更说明：
  1. 新建:ImageGenProvider ABC + SiliconFlowImageGen(Kolors) + StubImageGen(降级占位)
     + get_image_gen() 工厂(读 settings.image_gen_provider)
"""
import logging
from abc import ABC, abstractmethod

import httpx

from core.config import settings

logger = logging.getLogger(__name__)

_BASE = "https://api.siliconflow.cn/v1"
_GEN_URL = f"{_BASE}/images/generations"


class ImageGenProvider(ABC):
    """文生图 provider 抽象:generate(prompt) 返回图片 bytes;失败抛异常(调用方降级)。"""

    name: str = ""

    @abstractmethod
    async def generate(self, prompt: str) -> bytes:
        ...


class SiliconFlowImageGen(ImageGenProvider):
    """SiliconFlow Kolors 文生图。POST /images/generations → images[0].url → 下载 bytes。
    Kolors 不支持 negative_prompt 之外的多图参数场景本端不用;尺寸走 settings 全局值。"""

    name = "siliconflow"

    def __init__(self, api_key: str = "", model: str = "", size: str = ""):
        self.api_key = api_key or settings.siliconflow_api_key
        self.model = model or settings.image_gen_model
        self.size = size or settings.image_gen_size

    async def generate(self, prompt: str) -> bytes:
        # SiliconFlow 文生图:JSON 请求,返回 images[].url(兼容 OpenAI 形制 data[].url)
        payload = {"model": self.model, "prompt": prompt, "image_size": self.size}
        headers = {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}
        async with httpx.AsyncClient(timeout=120.0) as client:
            resp = await client.post(_GEN_URL, headers=headers, json=payload)
            resp.raise_for_status()
            data = resp.json()
            url = ""
            for item in data.get("images") or data.get("data") or []:
                if item.get("url"):
                    url = item["url"]
                    break
            if not url:
                raise RuntimeError(f"文生图响应无 url: {str(data)[:200]}")
            img = await client.get(url, headers={"User-Agent": "Mozilla/5.0"})
            img.raise_for_status()
            return img.content


class PollinationsImageGen(ImageGenProvider):
    """Pollinations 免费文生图(2026-11-24 兜底):无 key 零成本,flux 模型。
    GET image.pollinations.ai/prompt/{prompt}?width&height&nologo=true → 图片 bytes 直返。
    第三方免费服务:无 SLA 可能慢/偶发失败(调用方降级文本),prompt 会出网(同其它云端 API)。"""

    name = "pollinations"

    def __init__(self, size: str = "", model: str = ""):
        w, h = (size or settings.image_gen_size or "1024x1024").lower().split("x")[:2]
        self.w, self.h = w or "1024", h or "1024"
        self.model = model or "flux"

    async def generate(self, prompt: str) -> bytes:
        from urllib.parse import quote
        url = (f"https://image.pollinations.ai/prompt/{quote(prompt)}"
               f"?width={self.w}&height={self.h}&model={self.model}&nologo=true")
        headers = {"User-Agent": "Mozilla/5.0"}
        try:
            async with httpx.AsyncClient(timeout=180.0, follow_redirects=True) as client:
                resp = await client.get(url, headers=headers)
                resp.raise_for_status()
        except (httpx.ConnectTimeout, httpx.ConnectError, httpx.ProxyError):
            # 系统代理链路对 pollinations 可能不通(2026-11-24 实测 7890 代理 TLS 超时,
            # 直连 1.3s 通)→ 绕过一切代理环境配置直连重试一次
            async with httpx.AsyncClient(timeout=180.0, follow_redirects=True,
                                         trust_env=False) as client:
                resp = await client.get(url, headers=headers)
                resp.raise_for_status()
        if len(resp.content) < 1000:
            raise RuntimeError(f"pollinations 响应过小({len(resp.content)}B),疑似错误页")
        return resp.content


class StubImageGen(ImageGenProvider):
    """占位 provider(未配 key 降级):generate 返空 bytes,调用方据此提示模型。"""

    name = "stub"

    async def generate(self, prompt: str) -> bytes:
        return b""


def get_image_gen() -> ImageGenProvider:
    """按 settings.image_gen_provider 实例化(auto=默认链:有硅基 key 走 siliconflow,
    否则免费 pollinations;显式 siliconflow 无 key 降级 stub 不静默换免费源)。"""
    name = (settings.image_gen_provider or "auto").lower()
    if name == "siliconflow":
        if not settings.siliconflow_api_key:
            logger.warning("image_gen_provider=siliconflow 但 siliconflow_api_key 未配置,降级 stub")
            return StubImageGen()
        return SiliconFlowImageGen()
    if name == "pollinations":
        return PollinationsImageGen()
    if name in ("", "auto"):
        if settings.siliconflow_api_key:
            return SiliconFlowImageGen()
        return PollinationsImageGen()
    return StubImageGen()
