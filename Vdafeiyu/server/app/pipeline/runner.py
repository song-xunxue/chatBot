"""
管道 runner:编排各阶段顺序执行
流式入口 run_stream:
  on_message_in → load_history → persona_inject → memory_retrieve → mood_inject
  → on_before_llm → llm_stream(边产边推) → on_after_llm → on_message_out
  → 投递并确认 QQ 正文 → save → 提交后台评分与记忆 → mood_update

V2.0 适配(M2):mood 融入架构后 stage_mood_inject/stage_mood_update 作为独立阶段
(非插件钩子)。bus 未初始化时跳过插件钩子,保持降级兼容。

日期: 2026-06-27

2026-06-27
变更说明：
  1. M2 从 V1.0 移植 runner 到 V2.0;编排插入 stage_mood_inject(memory_retrieve 后)/
     stage_mood_update(on_after_llm 后)
"""
from typing import AsyncIterator

from pipeline.context import MessageContext
from pipeline.delivery import deliver_reply
from pipeline.turns import serial_turn
from pipeline.stages import (
    stage_load_history, stage_persona_inject, stage_memory_retrieve,
    stage_mood_inject, stage_llm_stream, stage_tool_loop, stage_mood_update,
    run_post_reply_chain,
)
from storage.redis_client import get_redis
from plugins import get_event_bus
from plugins.base import (
    ON_MESSAGE_IN, ON_BEFORE_LLM, ON_AFTER_LLM, ON_MESSAGE_OUT, HookResult,
)


async def run_stream(ctx: MessageContext) -> AsyncIterator[str]:
    """同一对象下一轮读历史前，上一轮必须完成投递和写入。"""
    async with serial_turn(ctx.object_id):
        async for token in _run_turn(ctx):
            yield token


async def _run_turn(ctx: MessageContext) -> AsyncIterator[str]:
    """流式执行管道:产出 token 异步生成器。

    顺序:
      on_message_in → ①取历史 → ②人设注入 → ②.5记忆检索 → ②.6心情注入
      → on_before_llm → ③流式调 LLM(边产边推) → on_after_llm
      → on_message_out → QQ 计划执行 → ④存历史 → 后台评分和记忆编码
    QQ 和 DSH 调用方均须耗尽生成器，QQ 不得在外层补发。
    插件钩子(M6 加载插件后才生效):on_message_in(STOP 丢弃)/on_before_llm(STOP 跳过 LLM)/
      on_after_llm(仅 LLM 真实产出时触发;STOP 跳过回复增强)/on_message_out(置于 save 前)。
    """
    redis = await get_redis()
    bus = get_event_bus()
    # on_message_in:用户消息到达;STOP 则丢弃整条消息(不进后续阶段)
    if bus is not None and await bus.fire(ON_MESSAGE_IN, ctx) == HookResult.STOP:
        return
    # ①取历史
    await stage_load_history(ctx, redis)
    # ②人设注入
    await stage_persona_inject(ctx, redis)
    # ②.5记忆检索
    await stage_memory_retrieve(ctx, redis)
    # ②.6心情注入(prompt_hint 追加到 system_prompt)
    await stage_mood_inject(ctx, redis)
    # on_before_llm:prompt 拼装后、调 LLM 前;STOP 则跳过 LLM(插件可自产 ctx.reply_text)
    skip_llm = bus is not None and await bus.fire(ON_BEFORE_LLM, ctx) == HookResult.STOP
    if skip_llm:
        # 插件直接回复时没有实际调用对话模型，不能把候选记忆当作生成依据。
        ctx.memory_evidence = {}
    if skip_llm and ctx.plugin_meta.get("held") and not ctx.reply_text:
        # reply_enhance 已将输入放入 Redis 缓冲，等凑齐后随合并回合记录一次。
        return
    # ③调 LLM:有注册工具走 tool-loop(M5,function calling 调工具→再推理),否则流式 stream
    full_reply: list[str] = []
    if not skip_llm:
        tool_text = await stage_tool_loop(ctx, redis)
        if tool_text is not None:
            ctx.reply_text = tool_text          # tool-loop 产出完整回复
            yield tool_text                      # 一次性 yield 完整回复(webhook 累积兼容)
        else:
            async for token in stage_llm_stream(ctx):
                full_reply.append(token)
                yield token  # 推给调用方(QQ 场景 webhook 累积)
            ctx.reply_text = "".join(full_reply)
    # on_after_llm:LLM 真实产出后触发(skip_llm 时不触发);STOP 则跳过回复增强(on_message_out)
    skip_out = skip_llm
    if bus is not None and not skip_llm:
        if await bus.fire(ON_AFTER_LLM, ctx) == HookResult.STOP:
            skip_out = True
    # on_message_out:回复增强/多段合并;置于 stage_save 之前,使其对 reply_text 的改写入历史
    if bus is not None and not skip_out:
        await bus.fire(ON_MESSAGE_OUT, ctx)
    await deliver_reply(ctx)
    await run_post_reply_chain(ctx, redis,
                               reply_sender="ai", reply_source="live",
                               score_mood_value=ctx.mood_value,
                               score_provider=ctx.provider_name,
                               background=True)
    if ctx.reply_text:
        await stage_mood_update(ctx, redis)
