"""
记忆扩展钩子:事件总线 + 注入策略登记
共用核心(coordinator/store/stages/rest_memory)只在这里「发事件 / 取策略」,不认识任何栈专属功能;
栈专属扩展各自写在一个「扩展登记模块」里订阅——于是共用核心双栈逐字一致,
某个栈有没有某功能 = 那个栈有没有那个文件。

机制:
  1. 事件:记忆内容变化处调用 emit(事件名, redis, oid, 载荷)。无监听者 = 空操作(零开销);
     单个监听者抛异常只记 warning,不影响其它监听者,绝不阻塞记忆主链路(与原内联 try/except 等价)。
     现有事件:
       fact_upserted        长期记忆新建或去重合并                     载荷 MemoryItem
       fact_deleted         物理删除事实                               载荷 mid 列表
       core_changed         核心条目变动                               载荷 updated 条目及 removed 键
       episodic_appended    情景摘要落库                                 载荷 EpisodicEntry
       reflection_appended  反思落库                                     载荷 str
       fact_forgotten       遗忘/恢复(所有路径收口于 store.mark_forgotten)
                                                                     载荷 {"mids": [...], "forgotten": bool}
  2. 扩展登记模块按名惰性加载:首次 emit / 取策略时,对 _EXTENSION_MODULES 里的模块名逐个
     「文件存在才 import」(importlib.util.find_spec 探测),再调它的 register() 完成订阅与登记。
  3. 注入策略:stage_memory_retrieve 在 MEMORY_MODE 非 legacy 时按模式名取策略
     (get_memory_injector(settings.memory_mode));没登记 → 调用方告警并回落 legacy。

扩展登记模块的约定:导出 register(),内部用 subscribe / register_memory_injector 登记;
register() 须幂等(重复调用不重复订阅),加载失败或文件不存在都按「本栈无此扩展」处理。

日期: 2026-11-26

2026-11-26
变更说明：
  1. 新建:记忆事件总线(4 事件)+ 记忆注入策略登记;世界书的同步/注入由共用核心的
     内联调用改为经本模块解耦(V3.0-local 栈的扩展登记模块订阅;Vdafeiyu 栈无该文件)

2026-12-27
  1. 增加核心条目变动、长期记忆物理删除两种事件。
"""
import importlib
import importlib.util
import logging
from typing import Awaitable, Callable

logger = logging.getLogger(__name__)

# 扩展登记模块名:这些模块「文件存在才加载」,加载后调其 register()(双栈都列在此,缺文件即无扩展)
_EXTENSION_MODULES: tuple[str, ...] = ("memory.stack_extensions",)

# 监听者:事件名 → [async def fn(redis, oid, payload) -> None, ...]
_listeners: dict[str, list[Callable[..., Awaitable]]] = {}
# 注入策略:MEMORY_MODE 模式名 → async def fn(ctx, redis) -> None
_injectors: dict[str, Callable[..., Awaitable]] = {}
_loaded = False     # 扩展登记模块是否已探测/加载过(进程内只做一次)


def _ensure_extensions_loaded() -> None:
    """按名探测并加载扩展登记模块(进程内一次)。文件不存在 = 该栈没有这个扩展,静默跳过;
    模块自身出错只告警——扩展坏了不能拖垮记忆主链路"""
    global _loaded
    if _loaded:
        return
    _loaded = True
    for name in _EXTENSION_MODULES:
        try:
            # find_spec:只探测模块文件是否存在,不执行模块代码(父包已导入,无副作用)
            if importlib.util.find_spec(name) is not None:
                # import_module:首次导入会执行模块顶层;之后取缓存,所以登记动作显式调 register()
                mod = importlib.import_module(name)
                register = getattr(mod, "register", None)
                if callable(register):
                    register()
                else:
                    logger.warning("记忆扩展模块 %s 未导出 register(),按无此扩展继续", name)
        except Exception:
            logger.warning("记忆扩展模块 %s 加载失败(按无此扩展继续)", name, exc_info=True)


def subscribe(event: str, fn: Callable[..., Awaitable]) -> None:
    """订阅记忆事件(幂等:同一函数重复订阅只记一次)。fn 签名:async def fn(redis, oid, payload) -> None"""
    bucket = _listeners.setdefault(event, [])
    if fn not in bucket:
        bucket.append(fn)


def register_memory_injector(mode: str, fn: Callable[..., Awaitable]) -> None:
    """登记某 MEMORY_MODE 的记忆注入策略。fn 签名:async def fn(ctx, redis) -> None
    (负责填 ctx 的注入内容,如 ctx.worldbook_sections / ctx.memory_block)"""
    _injectors[mode] = fn


def get_memory_injector(mode: str) -> Callable[..., Awaitable] | None:
    """取注入策略:返回 async fn(ctx, redis);未登记返回 None(调用方自行回落 legacy)"""
    _ensure_extensions_loaded()
    return _injectors.get(mode)


async def emit(event: str, redis, oid: str, payload=None) -> None:
    """发记忆事件:逐个监听者 await,单个失败只告警不中断。redis 为 None(记忆降级态)时直接返回"""
    if redis is None:
        return
    _ensure_extensions_loaded()
    for fn in tuple(_listeners.get(event, ())):
        try:
            await fn(redis, oid, payload)
        except Exception:
            logger.warning("记忆事件 %s 的监听者 %s 失败(不阻塞记忆主链路)",
                           event, getattr(fn, "__name__", fn), exc_info=True)


def reset_for_tests() -> None:
    """测试用:清空监听者/策略,并让扩展登记模块下次重新 register()"""
    global _loaded
    _listeners.clear()
    _injectors.clear()
    _loaded = False


__all__ = ["subscribe", "register_memory_injector", "get_memory_injector", "emit", "reset_for_tests"]
