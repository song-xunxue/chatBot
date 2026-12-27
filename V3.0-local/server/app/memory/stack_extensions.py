"""
栈专属记忆扩展登记(本文件仅 V3.0-local 栈有:世界书)
memory/hooks 首次发事件或取注入策略时按名加载本模块并调 register(),在这里完成两件事:
  1. 订阅记忆事件 → 同步世界书条目(写入时机见 docs/09 §3):
       fact_upserted        → worldbook_store.sync_from_memory(source=memory 条目,幂等 upsert)
       episodic_appended    → worldbook_store.sync_episodic(source=summary)
       reflection_appended  → worldbook_store.sync_reflection(source=summary/tail,稳定 ref 只留最新)
       fact_forgotten       → worldbook_store.sync_forget(遗忘置 enabled=false 不物理删;恢复回 true)
       core_changed         → 同步晋升、编辑或移除的常驻副本
       fact_deleted         → 清理长期记忆的派生条目
  2. 登记 worldbook 注入策略 → worldbook_runtime.inject(填 ctx.worldbook_sections)
legacy 模式下事件照发、条目照同步——切 MEMORY_MODE 时数据已就绪。
Vdafeiyu 栈没有这个文件:无监听、无 worldbook 策略(配了 MEMORY_MODE=worldbook 会告警并回落 legacy)。
共用核心因此不含任何世界书代码,双栈逐字一致。

日期: 2026-11-26

2026-11-26
变更说明：
  1. 新建:世界书的同步(原 coordinator._sync_worldbook / store.mark_forgotten / rest_memory
     手动新增里的内联调用)与注入(原 stages 里的内联分支)改为经 memory/hooks 解耦

2026-12-27
  1. 监听核心变更和长期记忆物理删除。
"""
from memory import hooks, worldbook_runtime, worldbook_store


async def _sync_fact(redis, oid, item) -> None:
    await worldbook_store.sync_from_memory(redis, oid, item)


async def _sync_episodic(redis, oid, epi) -> None:
    await worldbook_store.sync_episodic(redis, oid, epi)


async def _sync_reflection(redis, oid, reflection) -> None:
    await worldbook_store.sync_reflection(redis, oid, reflection)


async def _sync_forget(redis, oid, payload) -> None:
    await worldbook_store.sync_forget(redis, oid, payload["mids"], payload["forgotten"])


async def _sync_core(redis, oid, payload) -> None:
    for key in payload["removed"]:
        await worldbook_store.delete_by_ref(redis, "memory", f"core:{oid}:{key}")
    for fact in payload["updated"]:
        await worldbook_store.sync_core_fact(redis, oid, fact)


async def _sync_delete(redis, oid, mids) -> None:
    for mid in mids:
        for source in ("memory", "diary", "dream", "roleplay"):
            await worldbook_store.delete_by_ref(redis, source, f"{oid}:{mid}")


def register() -> None:
    """向 memory/hooks 登记(hooks 负责调用;subscribe 幂等,重复调用无副作用)"""
    hooks.subscribe("fact_upserted", _sync_fact)
    hooks.subscribe("episodic_appended", _sync_episodic)
    hooks.subscribe("reflection_appended", _sync_reflection)
    hooks.subscribe("fact_forgotten", _sync_forget)
    hooks.subscribe("core_changed", _sync_core)
    hooks.subscribe("fact_deleted", _sync_delete)
    hooks.register_memory_injector("worldbook", worldbook_runtime.inject)
