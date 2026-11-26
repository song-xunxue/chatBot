"""
pipeline tool-loop 集成单测:有注册工具走 tool-loop(产最终回复)/ 无工具降级 stream。
用 fresh ToolRegistry(monkeypatch get_tool_registry,不污染全局)+ mock provider(chat_with_tools)。

日期: 2026-06-28
"""
import json

import storage.redis_client as redis_client
from core.config import settings
from llm.base import LLMResponse
from tools.base import Tool, ToolRegistry
from pipeline.context import MessageContext
from pipeline.runner import run_stream
from mood import service as mood_service


class _NoteTool(Tool):
    name = "note"
    description = "记录一条信息"
    parameters = {"type": "object", "properties": {"text": {"type": "string"}}}

    async def execute(self, args, ctx):
        return f"已记录{args.get('text', '')}"


async def test_pipeline_uses_tool_loop_when_tools_registered(fake_redis, make_provider, monkeypatch):
    """有工具 + tool_loop 开 → run_stream 走 tool-loop,ctx.reply_text 为最终回复"""
    monkeypatch.setattr(redis_client, "_redis", fake_redis)
    await mood_service.seed_default_kinds(fake_redis)
    monkeypatch.setattr(settings, "tool_loop_enable", True)    # 覆盖 autouse 的 _disable_tool_loop
    fresh = ToolRegistry()
    fresh.register(_NoteTool())
    monkeypatch.setattr("tools.get_tool_registry", lambda: fresh)
    p = make_provider([
        LLMResponse(text="", tool_calls=[{
            "id": "c1", "name": "note",
            "arguments": json.dumps({"text": "猫"}, ensure_ascii=False),
        }]),
        LLMResponse(text="好的我记下了"),
    ])
    monkeypatch.setattr("pipeline.stages.get_provider", lambda n: p)

    ctx = MessageContext(object_id="u1", user_text="记一下我喜欢猫")
    tokens = [t async for t in run_stream(ctx)]
    assert ctx.reply_text == "好的我记下了"
    assert "好的我记下了" in tokens    # tool-loop 一次性 yield 完整回复


async def test_pipeline_falls_back_to_stream_when_no_tools(fake_redis, make_provider, monkeypatch):
    """无工具(空 registry)→ stage_tool_loop 返 None → 降级 stream_chat"""
    monkeypatch.setattr(redis_client, "_redis", fake_redis)
    await mood_service.seed_default_kinds(fake_redis)
    monkeypatch.setattr(settings, "tool_loop_enable", True)
    monkeypatch.setattr("tools.get_tool_registry", lambda: ToolRegistry())   # 空
    p = make_provider([LLMResponse(text="stream-reply")])
    monkeypatch.setattr("pipeline.stages.get_provider", lambda n: p)

    ctx = MessageContext(object_id="u1", user_text="嗨")
    async for _ in run_stream(ctx):
        pass
    assert ctx.reply_text == "stream-reply"


async def test_pipeline_tool_loop_disabled_falls_back(fake_redis, make_provider, monkeypatch):
    """tool_loop_enable=False(autouse 默认)→ 即使有工具也走 stream"""
    monkeypatch.setattr(redis_client, "_redis", fake_redis)
    await mood_service.seed_default_kinds(fake_redis)
    # tool_loop_enable 保持 autouse 的 False,不覆盖
    fresh = ToolRegistry()
    fresh.register(_NoteTool())
    monkeypatch.setattr("tools.get_tool_registry", lambda: fresh)
    p = make_provider([LLMResponse(text="stream-reply")])
    monkeypatch.setattr("pipeline.stages.get_provider", lambda n: p)

    ctx = MessageContext(object_id="u1", user_text="嗨")
    async for _ in run_stream(ctx):
        pass
    assert ctx.reply_text == "stream-reply"


async def test_tool_loop_path_injects_memory_block(fake_redis, make_provider, monkeypatch):
    """回归锁定(2026-11-25 重大修复):tool-loop 路径(线上恒走)的 system 消息必须带 memory_block。
    事故:stage_tool_loop 只传 ctx.system_prompt,长期/核心/情景记忆被检索、计访问、参与评分回流,
    却从未进 prompt——流式路径 stage_build_messages 才拼 memory_block,而流式路径只在无工具时走。"""
    from memory.coordinator import get_memory_coordinator, reset_coordinator
    monkeypatch.setattr(redis_client, "_redis", fake_redis)
    await mood_service.seed_default_kinds(fake_redis)
    # 协调器是进程级单例(绑定首次见到的那只 redis):重置后经管线同款入口取,事实与检索同源
    reset_coordinator()
    coord = await get_memory_coordinator()
    await coord.upsert_fact("u1", {"content": "对方养了一只叫团子的橘猫", "category": "fact",
                                   "importance": 0.9, "emotion": 0.0})
    monkeypatch.setattr(settings, "tool_loop_enable", True)
    monkeypatch.setattr(settings, "memory_enabled", True)
    monkeypatch.setattr(settings, "memory_mode", "legacy")   # 本测钉 legacy 的 memory_block 路径(栈 .env 可能是 worldbook)
    fresh = ToolRegistry()
    fresh.register(_NoteTool())
    monkeypatch.setattr("tools.get_tool_registry", lambda: fresh)
    p = make_provider([LLMResponse(text="记着呢")])
    monkeypatch.setattr("pipeline.stages.get_provider", lambda n: p)

    ctx = MessageContext(object_id="u1", user_text="我家猫今天干嘛了")
    async for _ in run_stream(ctx):
        pass
    # 事实须被召回并进入 tool-loop 的 system 消息(与流式路径同一组装口径;provider 收到的是序列化 dict)
    assert "团子" in ctx.memory_block, "记忆未被召回(前置条件不成立,测试无效)"
    system_msgs = [m for m in p.calls[0]["messages"] if m.get("role") == "system"]
    assert system_msgs, "tool-loop 路径没有 system 消息"
    assert "团子" in system_msgs[0]["content"], "tool-loop 路径漏注入 memory_block"
    # 输出契约仍置于 system 末尾(与流式路径一致,压制记忆/心情里的风格诱导)
    from persona.renderer import OUTPUT_CONTRACT
    assert system_msgs[0]["content"].endswith(OUTPUT_CONTRACT)


async def test_tool_loop_omits_empty_system_message():
    """2026-11-26:system_prompt 为空时不发空 system 消息(与 stage_build_messages 同口径;
    部分 provider 拒收空 content)。非空时照常排在最前"""
    from pipeline.tool_loop import run_tool_loop
    from tools.base import ToolContext

    seen = []

    class _P:
        async def chat_with_tools(self, msgs, model="", tools=None):
            seen.append(msgs)
            return LLMResponse(text="嗯嗯")

    registry = ToolRegistry()
    registry.register(_NoteTool())
    ctx = MessageContext(object_id="u1", user_text="嗨")
    tctx = ToolContext(None, object_id="u1")

    assert await run_tool_loop(_P(), "", "嗨", ctx.history, registry, tctx) == "嗯嗯"
    assert [m["role"] for m in seen[0]] == ["user"]            # 无 system 消息
    await run_tool_loop(_P(), "人设A", "嗨", ctx.history, registry, tctx)
    assert seen[1][0] == {"role": "system", "content": "人设A"}
    assert [m["role"] for m in seen[1]] == ["system", "user"]
