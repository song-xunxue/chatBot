"""
代答 TTS 单测(M-tts-6,2026-08-04)
覆盖:_deliver TTS 分支(启用→语音且透传 msg_seq/human_authored;失败→降级文本;禁用→纯文本;
send_text_also 透传)+ _read_tts_voice_params(插件 config / 插件未加载默认)+ tts_config 端点。

日期: 2026-08-04
"""
import pytest

import modality.tts as tts_mod
import plugins as plugins_mod
import storage.takeover_store as tstore
import takeover.service as svc

async def _deliver(monkeypatch, *, enable=True, both=False, audio=b"audio"):
    async def fake_cfg(redis, oid):
        return {"enable": enable, "send_text_also": both}

    async def fake_reader(oid):
        return ("claire", 1.0, 0.0, True)

    async def synthesize(text, **kwargs):
        assert enable and kwargs["voice"] == "claire"
        return audio

    monkeypatch.setattr(tstore, "get_tts_config", fake_cfg)
    monkeypatch.setattr(svc, "_read_tts_voice_params", fake_reader)
    monkeypatch.setattr(tts_mod, "synthesize_reply", synthesize)
    return await svc._deliver(None, "oid1", "代答", msg_id="MID", msg_seq=5)


async def test_deliver_tts_enabled_uses_voice(monkeypatch, fake_adapter):
    r = await _deliver(monkeypatch)
    assert r.status == "sent" and r.mode == "voice"
    assert fake_adapter.sent == [("voice", "oid1", b"audio", "MID", 5, "")]


async def test_deliver_tts_send_text_also_passthrough(monkeypatch, fake_adapter):
    r = await _deliver(monkeypatch, both=True)
    assert r.text == "代答" and r.mode == "text+voice"
    assert fake_adapter.sent == [("text", "oid1", "代答", "MID", 5, True),
                                 ("voice", "oid1", b"audio", "MID", 6, "")]


async def test_deliver_tts_fail_fallback_text(monkeypatch, fake_adapter):
    r = await _deliver(monkeypatch, audio=b"")
    assert r.status == "partial" and r.text == "代答"
    assert fake_adapter.sent == [("text", "oid1", "代答", "MID", 5, True)]


async def test_deliver_tts_disabled_text_only(monkeypatch, fake_adapter):
    r = await _deliver(monkeypatch, enable=False)
    assert r.status == "sent" and r.mode == "passive"
    assert fake_adapter.sent == [("text", "oid1", "代答", "MID", 5, True)]


async def test_read_voice_params_from_plugin(monkeypatch):
    """tts_reply 插件已加载 → 读其 config 的 voice/speed/gain/emotion"""
    class FakeMgr:
        def list_loaded(self):
            return ["tts_reply"]

        async def get_params(self, name, oid):
            return {"voice": "anna", "speed": 1.5, "gain": 2.0, "emotion_enable": False}
    monkeypatch.setattr(plugins_mod, "get_plugin_manager", lambda: FakeMgr())
    assert await svc._read_tts_voice_params("oid1") == ("anna", 1.5, 2.0, False)


async def test_read_voice_params_defaults_no_plugin(monkeypatch):
    """插件未加载/manager None → 默认(claire/1.0/0.0/True)"""
    monkeypatch.setattr(plugins_mod, "get_plugin_manager", lambda: None)
    assert await svc._read_tts_voice_params("oid1") == ("claire", 1.0, 0.0, True)


# —— tts_config 端点 ——
async def test_endpoint_get_set_tts_config(monkeypatch):
    """GET 回显(未设全 False);PUT 调 set_tts_config 存。
    2026-08-18:REST 层 oid 校验须为 QQ 号(纯数字),测试 oid 用数字"""
    import api.rest_takeover as rt

    class FakeRedis:
        stored = None

        async def get(self, key):
            return FakeRedis.stored

        async def set(self, key, val):
            FakeRedis.stored = val

    fake = FakeRedis()
    monkeypatch.setattr(rt, "get_redis", lambda: _async_return(fake))

    got = await rt.get_tts_config("10001")
    assert got == {"object_id": "10001", "enable": False, "send_text_also": False}
    await rt.set_tts_config("10001", body={"enable": True, "send_text_also": False})
    got2 = await rt.get_tts_config("10001")
    assert got2 == {"object_id": "10001", "enable": True, "send_text_also": False}


async def _async_return(val):
    return val
