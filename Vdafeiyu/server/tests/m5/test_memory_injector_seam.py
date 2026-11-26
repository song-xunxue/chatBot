"""
记忆注入策略缝单测(pipeline/stages.stage_memory_retrieve,双栈同一份):
legacy 输出逐字回归 / 未登记模式回落 legacy / 已登记策略接管并按锚点拼装 sections。
用假策略验证缝本身,不依赖任何栈专属功能(世界书自身的行为见各栈自己的测试)。

日期: 2026-11-26

2026-11-26
变更说明:
  1. 新建:注入策略缝单测(世界书分支从共用核心解耦的接缝,双栈逐字一致;legacy 逐字回归
     由 V3.0-local 栈 m_wb 迁到共用位置,两栈都锁)
"""
import pytest

from core.config import settings
from llm.base import Message
from memory import hooks
from memory.coordinator import MemoryCoordinator, reset_coordinator
from memory.models import MemoryItem
from memory import store
from pipeline.context import MessageContext
from pipeline.stages import stage_build_messages, stage_memory_retrieve
from persona.renderer import OUTPUT_CONTRACT


@pytest.fixture(autouse=True)
def _isolate():
    """每测前后清空监听者/策略并重置 coordinator 单例(单例会缓存上一个测试的 redis)"""
    hooks.reset_for_tests()
    reset_coordinator()
    yield
    hooks.reset_for_tests()
    reset_coordinator()


def _ctx(user_text="我最近迷上吃火锅") -> MessageContext:
    ctx = MessageContext(object_id="seam_u1", user_text=user_text)
    ctx.system_prompt = "人设A"
    ctx.history = [Message(role="user", content="在吗"),
                   Message(role="assistant", content="嗯呢")]
    return ctx


async def test_legacy_build_messages_identical(monkeypatch):
    """MEMORY_MODE=legacy:build 输出与旧公式 f"{sp}\\n\\n{mb}"+CONTRACT 逐字一致。
    锚点拼装是两栈都带的通用逻辑,sections 为空时不得改变 legacy 输出"""
    for sp, mb in [("人设A", "记忆B"), ("人设A", "")]:
        ctx = MessageContext(object_id="seam_u1", user_text="hi")
        ctx.system_prompt = sp
        ctx.memory_block = mb
        msgs = await stage_build_messages(ctx)
        expect = (f"{sp}\n\n{mb}" if mb else sp) + OUTPUT_CONTRACT
        assert msgs[0].role == "system"
        assert msgs[0].content == expect       # 逐字一致
        assert msgs[-1].content == "hi"
    # 无 system_prompt:不产 system 消息(memory_block 也不再有挂点)
    ctx = MessageContext(object_id="seam_u1", user_text="hi")
    ctx.memory_block = "记忆B"
    msgs = await stage_build_messages(ctx)
    assert all(m.role != "system" for m in msgs)


async def test_unregistered_mode_falls_back_to_legacy(monkeypatch, fake_redis, caplog):
    """配了非 legacy 模式但本栈没登记该策略:告警并回落 legacy(memory_block 照常产出,
    不会静默丢记忆)"""
    import storage.redis_client as redis_client
    # m5 的 fake_redis 只给假 redis 对象,不注入单例:显式注入,协调器单例才绑到假库
    monkeypatch.setattr(redis_client, "_redis", fake_redis)
    monkeypatch.setattr(settings, "memory_mode", "no-such-mode")
    await store.upsert_long_term(fake_redis, "seam_u1", MemoryItem(
        id="m1", content="主人喜欢吃火锅", category="preference"))
    ctx = _ctx()
    with caplog.at_level("WARNING"):
        await stage_memory_retrieve(ctx, fake_redis)
    assert any("未登记对应注入策略" in rec.getMessage() for rec in caplog.records)
    assert "火锅" in ctx.memory_block                 # 回落 legacy:记忆块照常产出
    assert ctx.worldbook_sections == {}               # 没有策略填 sections


async def test_registered_injector_takes_over(monkeypatch, fake_redis):
    """已登记策略:stage_memory_retrieve 交给策略(不走 coordinator 检索),策略填的
    sections 按 before_persona→after_persona→before_memories→memory_block→after_memories→tail 锚入"""
    seen = []

    async def fake_inject(ctx, redis):
        seen.append((ctx.object_id, redis is fake_redis))
        ctx.worldbook_sections = {"before_persona": "【前】", "after_persona": "【人设后】",
                                  "before_memories": "【忆前】", "after_memories": "【忆后】",
                                  "tail": "【尾】"}
        ctx.memory_block = "记忆B"

    hooks.register_memory_injector("fakemode", fake_inject)
    monkeypatch.setattr(settings, "memory_mode", "fakemode")
    ctx = _ctx()
    await stage_memory_retrieve(ctx, fake_redis)
    assert seen == [("seam_u1", True)]                # 策略被调用,ctx/redis 原样传入
    assert ctx.recall_result is None                  # 没走 coordinator 检索
    msgs = await stage_build_messages(ctx)
    expect = "\n\n".join(["【前】", "人设A", "【人设后】", "【忆前】", "记忆B", "【忆后】", "【尾】"])
    assert msgs[0].content == expect + OUTPUT_CONTRACT


async def test_memory_disabled_skips_everything(monkeypatch, fake_redis):
    """memory_enabled=False:策略也不调(降级无记忆)"""
    monkeypatch.setattr(settings, "memory_enabled", False)
    monkeypatch.setattr(settings, "memory_mode", "fakemode")
    called = []

    async def fake_inject(ctx, redis):
        called.append(1)

    hooks.register_memory_injector("fakemode", fake_inject)
    ctx = _ctx()
    await stage_memory_retrieve(ctx, fake_redis)
    assert called == [] and ctx.memory_block == "" and ctx.worldbook_sections == {}


def test_coordinator_is_importable_with_hooks():
    """共用核心与事件总线可正常导入协作(coordinator 持 fake redis 即可实例化,不触发任何扩展)"""
    coord = MemoryCoordinator(redis=None, llm_provider=None)
    assert coord is not None
