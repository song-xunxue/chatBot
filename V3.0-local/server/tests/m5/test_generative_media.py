"""
生成类工具与媒体出站单测(2026-11-24 能力工具化第二批·方案一):
ImageGenTool(成功/降级 stub/每日上限)+ SingTool(成功/降级念白)+
SiliconFlowImageGen(请求形制/响应解析)+ get_image_gen 工厂 + send_image 出站 +
register_builtin_tools 开关门控。不真调外部 API(httpx MockTransport / monkeypatch)。

日期: 2026-11-24

2026-11-24
变更说明：
  1. 新建:方案一(生图/唱歌工具化)全路径单测
"""
import datetime

import httpx

from core.config import settings
from tools.base import ToolContext, ToolRegistry


# ================ ImageGenTool ================

async def test_generate_image_success(fake_redis, fake_adapter, monkeypatch):
    """生成成功 → send_image 出站 + 回执文本"""
    import modality.image_gen as ig
    monkeypatch.setattr(settings, "image_gen_daily_limit", 5)

    class _FakeGen:
        async def generate(self, prompt):
            assert "橘猫" in prompt
            return b"PNGDATA"

    monkeypatch.setattr(ig, "get_image_gen", lambda: _FakeGen())
    from tools.generative import ImageGenTool
    out = await ImageGenTool().execute({"prompt": "一只橘猫趴在窗台看雨"},
                                       ToolContext(redis=fake_redis, object_id="u1"))
    assert "已把生成的图发给对方" in out
    assert fake_adapter.sent[0][0] == "image"
    assert fake_adapter.sent[0][1] == "u1"
    assert fake_adapter.sent[0][2] == b"PNGDATA"


async def test_generate_image_stub_returns_hint(fake_redis, fake_adapter, monkeypatch):
    """provider 降级 stub(返空)→ 提示文本,不出站"""
    import modality.image_gen as ig
    monkeypatch.setattr(settings, "image_gen_daily_limit", 5)

    class _Stub:
        async def generate(self, prompt):
            return b""

    monkeypatch.setattr(ig, "get_image_gen", lambda: _Stub())
    from tools.generative import ImageGenTool
    out = await ImageGenTool().execute({"prompt": "画"},
                                       ToolContext(redis=fake_redis, object_id="u1"))
    assert "未配置" in out
    assert fake_adapter.sent == []


async def test_generate_image_daily_limit(fake_redis, fake_adapter, monkeypatch):
    """每日上限:当日计数已达上限 → 拒绝且不外发"""
    monkeypatch.setattr(settings, "image_gen_daily_limit", 2)
    day = datetime.date.today().strftime("%Y%m%d")
    key = f"mychat:imagegen:cnt:{day}"
    await fake_redis.delete(key)
    await fake_redis.incr(key)
    await fake_redis.incr(key)   # =2,已达上限
    from tools.generative import ImageGenTool
    out = await ImageGenTool().execute({"prompt": "x"}, ToolContext(redis=fake_redis, object_id="u1"))
    assert "上限" in out
    assert fake_adapter.sent == []


async def test_generate_image_empty_prompt(fake_redis):
    from tools.generative import ImageGenTool
    out = await ImageGenTool().execute({"prompt": ""}, ToolContext(redis=fake_redis, object_id="u1"))
    assert "为空" in out


# ================ SingTool ================

class _NoSing:
    async def synthesize_song(self, lyrics, style=""):
        return b""


async def _async_val(v):
    return v


async def test_sing_success(fake_redis, fake_adapter, monkeypatch):
    import modality.sing as sg
    monkeypatch.setattr(settings, "sing_daily_limit", 5)

    class _OK:
        async def synthesize_song(self, lyrics, style=""):
            assert "月亮" in lyrics
            return b"MP3DATA"

    monkeypatch.setattr(sg, "get_singing", lambda: _OK())
    from tools.generative import SingTool
    out = await SingTool().execute({"lyrics": "月亮悄悄爬上来", "style": "pop"},
                                   ToolContext(redis=fake_redis, object_id="u1"))
    assert "唱" in out
    assert fake_adapter.sent[0][0] == "voice"
    assert fake_adapter.sent[0][2] == b"MP3DATA"


async def test_sing_fallback_narration(fake_redis, fake_adapter, monkeypatch):
    """歌声 provider 返空 → 降级 TTS 念白,回执如实标注不会唱歌口径"""
    import modality.sing as sg
    import modality.tts as tts_mod
    monkeypatch.setattr(settings, "sing_daily_limit", 5)
    monkeypatch.setattr(sg, "get_singing", lambda: _NoSing())

    class _FakeTTS:
        async def synthesize(self, text, voice, **kw):
            return b"NAV-WAV"

    monkeypatch.setattr(tts_mod, "get_tts", lambda: _FakeTTS())
    monkeypatch.setattr(tts_mod, "resolve_voice",
                        lambda *a, **k: _async_val(""))

    from tools.generative import SingTool
    out = await SingTool().execute({"lyrics": "小星星"},
                                   ToolContext(redis=fake_redis, object_id="u1"))
    assert "念白" in out and "不会唱歌" in out
    assert fake_adapter.sent[0][0] == "voice"
    assert fake_adapter.sent[0][2] == b"NAV-WAV"


# ================ SiliconFlowImageGen(形制钉子) ================

async def test_siliconflow_payload_and_parse(monkeypatch):
    """请求体形制(model/prompt/image_size)+ images[].url 解析 + 下载字节"""
    import modality.image_gen as ig
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/images/generations"):
            captured["url"] = str(request.url)
            captured["auth"] = request.headers.get("authorization")
            return httpx.Response(200, json={"images": [{"url": "http://img.test/x.png"}]})
        return httpx.Response(200, content=b"IMG-bytes")

    real_cls = httpx.AsyncClient

    def _client(*a, **kw):
        kw.pop("transport", None)
        return real_cls(transport=httpx.MockTransport(handler), **kw)

    monkeypatch.setattr(ig.httpx, "AsyncClient", _client)
    monkeypatch.setattr(settings, "siliconflow_api_key", "sk-test")
    monkeypatch.setattr(settings, "image_gen_model", "Kwai-Kolors/Kolors")
    monkeypatch.setattr(settings, "image_gen_size", "1024x1024")

    provider = ig.SiliconFlowImageGen()
    data = await provider.generate("猫")
    assert data == b"IMG-bytes"
    assert captured["url"].endswith("/images/generations")
    assert captured["auth"] == "Bearer sk-test"


def test_get_image_gen_factory(monkeypatch):
    """工厂:auto+有 key→SiliconFlow;auto 无 key→pollinations(免费兜底);
    显式 siliconflow 无 key→stub(不静默换源);未知名→stub"""
    import modality.image_gen as ig
    monkeypatch.setattr(settings, "image_gen_provider", "auto")
    monkeypatch.setattr(settings, "siliconflow_api_key", "sk-1")
    assert isinstance(ig.get_image_gen(), ig.SiliconFlowImageGen)
    monkeypatch.setattr(settings, "siliconflow_api_key", "")
    assert isinstance(ig.get_image_gen(), ig.PollinationsImageGen)
    monkeypatch.setattr(settings, "image_gen_provider", "siliconflow")
    assert isinstance(ig.get_image_gen(), ig.StubImageGen)
    monkeypatch.setattr(settings, "image_gen_provider", "pollinations")
    assert isinstance(ig.get_image_gen(), ig.PollinationsImageGen)
    monkeypatch.setattr(settings, "image_gen_provider", "unknown")
    assert isinstance(ig.get_image_gen(), ig.StubImageGen)


# ================ send_image 出站 + 注册门控 ================

async def test_onebot_send_image(monkeypatch):
    """send_image:image 段(base64)经 ws_client.call_action 下发"""
    import adapter.onebot as ob
    captured = {}

    async def fake_call(action, payload):
        captured["action"] = action
        captured["payload"] = payload
        return {"status": "ok"}

    monkeypatch.setattr(ob.ws_client, "call_action", fake_call)
    r = await ob.OnebotAdapter().send_image("123", b"GIF89a", content="看")
    assert r["delivered"] is True
    assert captured["action"] == "send_private_msg"
    segs = captured["payload"]["message"]
    assert segs[0]["type"] == "text" and segs[0]["data"]["text"] == "看"
    assert segs[1]["type"] == "image" and segs[1]["data"]["file"].startswith("base64://")


def test_register_builtin_tools_media_gating(monkeypatch):
    """注册门控:image_gen_enable 开→有 generate_image;sing_enable 关→无 sing_song"""
    from tools.builtin import register_builtin_tools
    monkeypatch.setattr(settings, "image_gen_enable", True)
    monkeypatch.setattr(settings, "sing_enable", False)
    monkeypatch.setattr(settings, "web_search_enable", False)
    reg = ToolRegistry()
    register_builtin_tools(reg)
    assert reg.get("generate_image") is not None
    assert reg.get("sing_song") is None

    monkeypatch.setattr(settings, "sing_enable", True)
    reg2 = ToolRegistry()
    register_builtin_tools(reg2)
    assert reg2.get("sing_song") is not None


# ================ 媒体 REST 端点门控(2026-11-26) ================

async def test_media_rest_gated_by_flags(fake_redis, fake_adapter, monkeypatch):
    """REST 端点与工具注册同口径门控:开关关着 → 404,不出站、不占每日额度
    (原版端点不看开关,sing_enable 默认关时 /media/sing 仍可调用)"""
    import pytest
    from fastapi import HTTPException
    import storage.redis_client as redis_client
    from api import rest_media

    monkeypatch.setattr(redis_client, "_redis", fake_redis)
    monkeypatch.setattr(settings, "image_gen_enable", False)
    monkeypatch.setattr(settings, "sing_enable", False)
    with pytest.raises(HTTPException) as e:
        await rest_media.media_image("10001", {"prompt": "一只猫"})
    assert e.value.status_code == 404
    with pytest.raises(HTTPException) as e:
        await rest_media.media_sing("10001", {"lyrics": "啦啦啦"})
    assert e.value.status_code == 404
    day = datetime.date.today().strftime("%Y%m%d")
    assert not await fake_redis.exists(f"mychat:{rest_media._NS['image']}:cnt:{day}")
    assert not await fake_redis.exists(f"mychat:{rest_media._NS['sing']}:cnt:{day}")
    assert fake_adapter.sent == []


async def test_media_rest_open_when_enabled(fake_redis, fake_adapter, monkeypatch):
    """开关打开:端点正常工作(出站 + 计入每日额度)"""
    import storage.redis_client as redis_client
    from api import rest_media

    monkeypatch.setattr(redis_client, "_redis", fake_redis)
    monkeypatch.setattr(settings, "image_gen_enable", True)
    monkeypatch.setattr(settings, "image_gen_daily_limit", 5)

    class _FakeGen:
        async def generate(self, prompt):
            return b"PNGDATA"

    import modality.image_gen as ig
    monkeypatch.setattr(ig, "get_image_gen", lambda: _FakeGen())
    r = await rest_media.media_image("10001", {"prompt": "一只猫"})
    assert r["delivered"] is True and r["bytes"] == 7
    assert fake_adapter.sent[0][0] == "image"
