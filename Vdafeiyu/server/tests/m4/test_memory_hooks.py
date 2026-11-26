"""
记忆事件总线单测(memory/hooks,双栈同一份):无监听空操作 / 监听者按序收到载荷 / 单个监听者
失败不阻塞其它 / 订阅幂等 / redis 为 None 直接返回 / 注入策略登记与查找 / 扩展登记模块的
加载契约(按名加载一次并调 register()、reset 后重新登记、模块不存在静默跳过、缺 register 告警)。
每测前后 reset_for_tests,不污染进程内其它测试的监听者。

日期: 2026-11-26

2026-11-26
变更说明:
  1. 新建:事件总线全路径单测(世界书从共用核心解耦的接缝,双栈逐字一致)
"""
import importlib.machinery
import sys
import types

import pytest

from memory import hooks


class _Redis:
    """占位 redis(事件总线只做 None 判断与透传,不调用任何方法)"""


@pytest.fixture(autouse=True)
def _isolate():
    """每测前后清空监听者/策略;reset 后扩展登记模块会在下次取策略时重新 register()"""
    hooks.reset_for_tests()
    yield
    hooks.reset_for_tests()


async def test_no_listener_is_noop():
    """无监听者:emit 空操作,不抛异常"""
    await hooks.emit("fact_upserted", _Redis(), "10001", {"x": 1})


async def test_listeners_receive_payload_in_order():
    """监听者按订阅顺序收到 (redis, oid, payload) 原样透传"""
    got = []

    async def l1(redis, oid, payload):
        got.append(("l1", oid, payload))

    async def l2(redis, oid, payload):
        got.append(("l2", oid, payload))

    hooks.subscribe("fact_upserted", l1)
    hooks.subscribe("fact_upserted", l2)
    await hooks.emit("fact_upserted", _Redis(), "10001", "m1")
    assert got == [("l1", "10001", "m1"), ("l2", "10001", "m1")]


async def test_listener_failure_does_not_block_others(caplog):
    """单个监听者抛异常:只告警,后续监听者照常执行(与原内联 try/except 等价)"""
    calls = []

    async def bad(redis, oid, payload):
        raise RuntimeError("boom")

    async def good(redis, oid, payload):
        calls.append(oid)

    hooks.subscribe("fact_forgotten", bad)
    hooks.subscribe("fact_forgotten", good)
    with caplog.at_level("WARNING"):
        await hooks.emit("fact_forgotten", _Redis(), "10001", None)
    assert calls == ["10001"]
    assert any("fact_forgotten" in rec.getMessage() for rec in caplog.records)


async def test_subscribe_is_idempotent():
    """同一函数重复订阅只记一次(register() 重复调用不放大事件)"""
    n = []

    async def listener(redis, oid, payload):
        n.append(1)

    hooks.subscribe("evt", listener)
    hooks.subscribe("evt", listener)
    await hooks.emit("evt", _Redis(), "1", None)
    assert len(n) == 1


async def test_none_redis_skips_listeners():
    """redis 为 None(记忆降级态):不发事件(原 _sync_worldbook 的 redis None 守卫)"""
    n = []

    async def listener(redis, oid, payload):
        n.append(1)

    hooks.subscribe("evt", listener)
    await hooks.emit("evt", None, "1", None)
    assert n == []


async def test_events_are_isolated():
    """事件名互不串台:只通知对应事件的监听者"""
    got = []

    async def listener(redis, oid, payload):
        got.append(payload)

    hooks.subscribe("episodic_appended", listener)
    await hooks.emit("reflection_appended", _Redis(), "1", "r")
    assert got == []
    await hooks.emit("episodic_appended", _Redis(), "1", "e")
    assert got == ["e"]


def test_unregistered_injector_returns_none():
    """未登记的模式名返回 None(调用方据此回落 legacy)"""
    assert hooks.get_memory_injector("no-such-mode") is None


def test_injector_register_and_lookup():
    """登记后按模式名取回同一函数"""
    async def injector(ctx, redis):
        pass

    hooks.register_memory_injector("mymode", injector)
    assert hooks.get_memory_injector("mymode") is injector


def _fake_extension(monkeypatch, name="memory._fake_ext_for_test", with_register=True):
    """造一个假的扩展登记模块放进 sys.modules(带 __spec__,find_spec 才认)"""
    calls = []
    mod = types.ModuleType(name)
    mod.__spec__ = importlib.machinery.ModuleSpec(name, loader=None)

    def register():
        calls.append(1)

    if with_register:
        mod.register = register
    monkeypatch.setitem(sys.modules, name, mod)
    monkeypatch.setattr(hooks, "_EXTENSION_MODULES", (name,))
    return calls


def test_extension_loaded_once_and_reregistered_after_reset(monkeypatch):
    """加载契约:扩展登记模块只加载一次并调 register();reset_for_tests 后重新 register()
    (模块已进 sys.modules 不会重执行顶层,所以登记动作必须显式调 register)"""
    calls = _fake_extension(monkeypatch)
    hooks.get_memory_injector("any")     # 首次取策略 → 触发加载
    hooks.get_memory_injector("any")     # 再取 → 不重复
    assert len(calls) == 1
    hooks.reset_for_tests()
    hooks.get_memory_injector("any")     # reset 后 → 重新登记
    assert len(calls) == 2


def test_missing_extension_module_is_silently_skipped(monkeypatch):
    """模块不存在 = 本栈无此扩展:静默跳过,不抛"""
    monkeypatch.setattr(hooks, "_EXTENSION_MODULES", ("memory._no_such_ext_module",))
    assert hooks.get_memory_injector("any") is None


def test_extension_without_register_warns(monkeypatch, caplog):
    """扩展模块没导出 register():告警,按无此扩展继续"""
    _fake_extension(monkeypatch, with_register=False)
    with caplog.at_level("WARNING"):
        assert hooks.get_memory_injector("any") is None
    assert any("register()" in rec.getMessage() for rec in caplog.records)


async def test_broken_extension_does_not_break_emit(monkeypatch, caplog):
    """register() 自身抛异常:只告警,emit 照常返回(扩展坏了不能拖垮记忆主链路)"""
    name = "memory._broken_ext_for_test"
    mod = types.ModuleType(name)
    mod.__spec__ = importlib.machinery.ModuleSpec(name, loader=None)

    def register():
        raise RuntimeError("broken extension")

    mod.register = register
    monkeypatch.setitem(sys.modules, name, mod)
    monkeypatch.setattr(hooks, "_EXTENSION_MODULES", (name,))
    with caplog.at_level("WARNING"):
        await hooks.emit("fact_upserted", _Redis(), "1", None)
    assert any("加载失败" in rec.getMessage() for rec in caplog.records)
