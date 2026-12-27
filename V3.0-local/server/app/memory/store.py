"""
四级记忆存储(Redis 原语)
按层(Core/Episodic/Reflect/Long-term/State)封装 Redis 读写,纯存储不含算法。

V2.0 适配(M2):Working 层委托 V2.0 chat_store(block 三层)。
  - get_turn_count: 调 chat_store.count_messages(跨 block 统计) // 2
  - get_working_span: 调 chat_store.get_history(max_messages=turns*2)
  (V1.0 用扁平 List llen/lrange,V2.0 改 block 三层后这两处适配)

日期: 2026-06-27

2026-06-27
变更说明：
  1. M2 从 V1.0 移植四级记忆存储到 V2.0;get_turn_count/get_working_span 适配 block 三层 chat_store

2026-07-07
变更说明：
  1. 记忆优化阶段1:新增记忆向量读写(set_vec/get_vec/get_vecs_bulk,独立 key 不污染 long Hash)
     + delete_long_term 一并清向量防脏

2026-10-26
变更说明：
  1. 世界书同步(docs/09 §3):mark_forgotten 尾部挂钩 sync_forget(所有遗忘/恢复路径
     ——手动遗忘/批量遗忘/forget_tick 软遗忘/上限淘汰/restore——全收口在此),遗忘置条目
     enabled=false 不物理删

2026-11-26
变更说明：
  1. 双栈同步+模块化:遗忘/恢复的世界书同步由内联调用改为记忆事件 fact_forgotten
     (memory/hooks,有世界书的栈订阅;Vdafeiyu 栈无监听 = 空操作),行为不变

2026-12-27
  1. 编辑时同步关联核心事实，发送核心变更和物理删除事件，兼容一次性迭代器。
"""
import json
import logging
import time
from dataclasses import replace
from typing import Iterable

from redis.asyncio import Redis

from memory import hooks
from memory.models import MemoryItem, EpisodicEntry, CoreFact
from storage import chat_store

logger = logging.getLogger(__name__)

# 键模板(统一 mychat: 前缀)
_K_CORE = "mychat:mem:{oid}:core"
_K_EPISODIC = "mychat:mem:{oid}:episodic"
_K_REFLECT = "mychat:mem:{oid}:reflect"
_K_LONG = "mychat:mem:{oid}:long"
_K_VEC = "mychat:mem:{oid}:vec:{mid}"   # 记忆向量(独立存,不污染 long Hash;2026-07-07 向量检索)


# ===== Core 核心记忆(常驻,String JSON)=====
async def get_core(redis: Redis, oid: str) -> list[CoreFact]:
    raw = await redis.get(_K_CORE.format(oid=oid))
    if not raw:
        return []
    return [CoreFact.from_dict(d) for d in json.loads(raw)]


async def set_core(redis: Redis, oid: str, facts: list[CoreFact], *,
                   previous: list[CoreFact] | None = None) -> None:
    """传入变更前的快照以通知扩展。无快照的原始导入仍仅写主存。"""
    payload = json.dumps([f.to_dict() for f in facts], ensure_ascii=False)
    await redis.set(_K_CORE.format(oid=oid), payload)
    if previous is not None:
        old = {f.key: f for f in previous}
        new = {f.key: f for f in facts}
        await hooks.emit("core_changed", redis, oid, {
            "updated": [f for k, f in new.items() if old.get(k) != f],
            "removed": list(old.keys() - new.keys()),
        })


# ===== Episodic 情景记忆摘要(ZSet, score=ts)=====
async def append_episodic(redis: Redis, oid: str, entry: EpisodicEntry) -> None:
    member = json.dumps(entry.to_dict(), ensure_ascii=False)
    await redis.zadd(_K_EPISODIC.format(oid=oid), {member: entry.created_ts})


async def get_episodic(redis: Redis, oid: str, limit: int = 3) -> list[EpisodicEntry]:
    # ZREVRANGE 按 score 倒序取最近 limit 条
    raw = await redis.zrevrange(_K_EPISODIC.format(oid=oid), 0, limit - 1)
    return [EpisodicEntry.from_dict(json.loads(m)) for m in raw]


async def count_episodic(redis: Redis, oid: str) -> int:
    return await redis.zcard(_K_EPISODIC.format(oid=oid))


async def prune_oldest_episodic(redis: Redis, oid: str, keep: int) -> int:
    """保留最近 keep 条 episodic(score=ts,ZSet 倒序最近),删更旧的。返回删除数(M4 睡眠巩固用)。"""
    key = _K_EPISODIC.format(oid=oid)
    total = await redis.zcard(key)
    if keep <= 0 or total <= keep:
        return 0
    rem = total - keep
    # ZSet 按 score 升序,rank 0..rem-1 为最旧;zremrangebyrank 删之
    await redis.zremrangebyrank(key, 0, rem - 1)
    return rem


# ===== Reflect 反思(List)=====
async def append_reflection(redis: Redis, oid: str, reflection: str,
                            span: tuple = (0, 0)) -> None:
    item = json.dumps({"reflection": reflection, "ts": int(time.time() * 1000),
                       "span": list(span)}, ensure_ascii=False)
    await redis.rpush(_K_REFLECT.format(oid=oid), item)


async def get_reflections(redis: Redis, oid: str, limit: int = 3) -> list[dict]:
    raw = await redis.lrange(_K_REFLECT.format(oid=oid), -limit, -1)
    return [json.loads(m) for m in raw]


# ===== Long-term 长期记忆(Hash, field=mid)=====
async def upsert_long_term(redis: Redis, oid: str, item: MemoryItem) -> None:
    await redis.hset(_K_LONG.format(oid=oid), item.id,
                     json.dumps(item.to_dict(), ensure_ascii=False))


async def get_long_term(redis: Redis, oid: str, mid: str) -> MemoryItem | None:
    raw = await redis.hget(_K_LONG.format(oid=oid), mid)
    return MemoryItem.from_dict(json.loads(raw)) if raw else None


async def get_all_long_term(redis: Redis, oid: str,
                            include_forgotten: bool = False) -> list[MemoryItem]:
    items = []
    for mid, raw in (await redis.hgetall(_K_LONG.format(oid=oid))).items():
        m = MemoryItem.from_dict(json.loads(raw))
        if include_forgotten or not m.forgotten:
            items.append(m)
    return items


async def touch_long_term(redis: Redis, oid: str, mids: Iterable[str]) -> None:
    """召回即访问:更新 last_access_ts + access_count(间隔重复效应)"""
    now = int(time.time() * 1000)
    for mid in mids:
        m = await get_long_term(redis, oid, mid)
        if m and not m.forgotten:
            m.last_access_ts = now
            m.access_count += 1
            await upsert_long_term(redis, oid, m)


def resolve_core_sources(core: list[CoreFact], items: list[MemoryItem]) -> list[CoreFact]:
    """老条目仅在同一对象内正文完全一致、来源唯一时补关联。独立锁定条目保持原样。"""
    if not any(not f.source_mid and not f.locked for f in core):
        return core
    by_content = {}
    for item in items:
        by_content[item.content] = item.id if item.content not in by_content else ""
    return [replace(f, source_mid=by_content[f.content])
            if not f.source_mid and not f.locked and f.content and by_content.get(f.content) else f
            for f in core]


async def _core_for_change(redis: Redis, oid: str) -> list[CoreFact]:
    core = await get_core(redis, oid)
    if any(not f.source_mid and not f.locked for f in core):
        items = await get_all_long_term(redis, oid, include_forgotten=True)
        return resolve_core_sources(core, items)
    return core


async def _prune_core_by_mids(redis: Redis, oid: str, mids: set, core: list[CoreFact]) -> None:
    """移除 source_mid 命中 mids 的 core 条目(P0-3 联动清理,2026-11-08)"""
    kept = [c for c in core if c.source_mid not in mids]
    if len(kept) != len(core):
        await set_core(redis, oid, kept, previous=core)


async def mark_forgotten(redis: Redis, oid: str, mids: Iterable[str],
                         forgotten: bool = True) -> None:
    mids = list(mids)   # 物化(下方世界书事件与 core 联动清理要二次使用,防生成器二遍为空)
    for mid in mids:
        m = await get_long_term(redis, oid, mid)
        if m:
            m.forgotten = forgotten
            await upsert_long_term(redis, oid, m)
    # 2026-10-26 世界书同步:遗忘/恢复 → 对应条目 enabled 同步(遗忘置 false 不物理删,
    # docs/09 §3)。restore_long_term 走本函数(forgotten=False),恢复自动回 enabled=true。
    # 2026-11-26 改经记忆事件总线(有世界书的栈订阅 fact_forgotten);emit 吞监听异常,
    # 绝不炸记忆遗忘主链路
    await hooks.emit("fact_forgotten", redis, oid, {"mids": mids, "forgotten": forgotten})

    # 2026-11-08 P0-3(core 治理):遗忘联动清理 core 层——底层 long 被遗忘后,
    # 其 source_mid 指向的 core 条目同步移除(修"记忆鬼影":被遗忘的事实仍以核心记忆
    # 身份常驻注入)。恢复(forgotten=False)不回填 core(重新升级走正常路径)。软失败。
    if forgotten:
        try:
            core = await _core_for_change(redis, oid)
            await _prune_core_by_mids(redis, oid, set(mids), core)
        except Exception:
            logger.warning("遗忘后的核心记忆清理失败", exc_info=True)


async def restore_long_term(redis: Redis, oid: str, mids: Iterable[str]) -> None:
    await mark_forgotten(redis, oid, mids, forgotten=False)


async def delete_long_term(redis: Redis, oid: str, mids: Iterable[str]) -> None:
    """物理删除长期记忆条目(HDEL)+ 关联向量(2026-07-07:向量独立 key,一并清防脏)"""
    mids = list(mids)
    if not mids:
        return
    core = await _core_for_change(redis, oid)
    pipe = redis.pipeline()
    pipe.hdel(_K_LONG.format(oid=oid), *mids)
    for mid in mids:
        pipe.delete(_K_VEC.format(oid=oid, mid=mid))
    await pipe.execute()
    await hooks.emit("fact_deleted", redis, oid, mids)

    # 2026-11-08 P0-3(core 治理):物理删除联动清理 core 层(source_mid 命中即移除,防记忆鬼影)
    try:
        await _prune_core_by_mids(redis, oid, set(mids), core)
    except Exception:
        logger.warning("删除后的核心记忆清理失败", exc_info=True)


async def set_locked(redis: Redis, oid: str, mid: str, locked: bool) -> bool:
    """锁定/解锁长期记忆条目(防遗忘),返回是否找到该条目"""
    m = await get_long_term(redis, oid, mid)
    if not m:
        return False
    m.locked = locked
    await upsert_long_term(redis, oid, m)
    return True


async def update_long_term(redis: Redis, oid: str, mid: str, *,
                           content: str | None = None,
                           category=None, importance: float | None = None,
                           reason: str | None = None,
                           tags: list | None = None,
                           useful_score: float | None = None,
                           tier: int | None = None) -> bool:
    """编辑长期记忆条目(content/category/importance/reason/tags/useful_score/tier 任一)。
    返回是否找到。其他字段(access_count/locked/forgotten/...)保留不变。
    2026-08-13 加 reason/tags/useful_score/tier(三要素+用进废退手填)。"""
    m = await get_long_term(redis, oid, mid)
    if not m:
        return False
    content_changed = content is not None and content != m.content
    core = await _core_for_change(redis, oid) if content_changed else []
    if content is not None:
        m.content = content
    if category is not None:
        m.category = category
    if importance is not None:
        m.importance = max(0.0, min(1.0, float(importance)))
    if reason is not None:
        m.reason = str(reason)
    if tags is not None:
        # 容错 + 上限 5
        t = tags if isinstance(tags, list) else []
        m.tags = [str(x).strip() for x in t if str(x).strip()][:5]
    if useful_score is not None:
        m.useful_score = max(0.0, min(1.0, float(useful_score)))
    if tier is not None:
        m.tier = int(tier)
    await upsert_long_term(redis, oid, m)
    if content_changed:
        # 内容已变，旧向量不可复用。下次启用嵌入检索时会自动补算。
        await redis.delete(_K_VEC.format(oid=oid, mid=mid))
        if any(f.source_mid == mid for f in core):
            updated = [replace(f, content=m.content) if f.source_mid == mid else f for f in core]
            await set_core(redis, oid, updated, previous=core)
    await hooks.emit("fact_upserted", redis, oid, m)
    return True


# ===== 记忆向量(2026-07-07 向量检索,独立 key 不污染 long Hash)=====
async def set_vec(redis: Redis, oid: str, mid: str, vec: list[float]) -> None:
    """存记忆向量(JSON list[float]);写入时由 coordinator 调 embedding provider 生成"""
    await redis.set(_K_VEC.format(oid=oid, mid=mid), json.dumps(vec))


async def get_vec(redis: Redis, oid: str, mid: str) -> list[float] | None:
    """取单条记忆向量;无返回 None"""
    raw = await redis.get(_K_VEC.format(oid=oid, mid=mid))
    return json.loads(raw) if raw else None


async def get_vecs_bulk(redis: Redis, oid: str, mids: list[str]) -> dict[str, list[float]]:
    """批量取向量(管道 MGET);返回 {mid: vec},无向量的 mid 不在结果里(供检索 cosine rank)"""
    if not mids:
        return {}
    pipe = redis.pipeline()
    for mid in mids:
        pipe.get(_K_VEC.format(oid=oid, mid=mid))
    raws = await pipe.execute()
    return {mid: json.loads(r) for mid, r in zip(mids, raws) if r}


# ===== Working(委托 V2.0 chat_store block 三层,避免键耦合)=====
async def get_turn_count(redis: Redis, oid: str) -> int:
    """对话轮数 = 消息总数 // 2(一轮 = user + assistant);跨 block 统计。
    不等长对话下为近似轮数,episodic 阈值触发够用。"""
    n = await chat_store.count_messages(redis, oid)
    return n // 2


async def get_working_span(redis: Redis, oid: str, turns: int) -> list:
    """取最近 turns 轮原文(Message 列表)"""
    return await chat_store.get_history(redis, oid, max_messages=turns * 2)


# ===== 对象索引(forget_tick 遍历用)=====
async def list_objects(redis: Redis) -> list[str]:
    """扫描所有有长期记忆的对象 id(前/后缀切片,兼容含 ':' 的复合 oid)"""
    objs = set()
    prefix, suffix = "mychat:mem:", ":long"
    async for key in redis.scan_iter(match="mychat:mem:*:long", count=200):
        if key.startswith(prefix) and key.endswith(suffix):
            oid = key[len(prefix):-len(suffix)]
            if oid:
                objs.add(oid)
    return sorted(objs)


# ===== 反推 pending(persona_evolve 负样本,M3/M4 消费)=====
_K_PENDING = "mychat:persona:{pid}:pending"


async def append_pending(redis: Redis, persona_id: str, entry: dict) -> None:
    """追加一条 persona_evolve 待确认记录"""
    await redis.rpush(_K_PENDING.format(pid=persona_id),
                      json.dumps(entry, ensure_ascii=False))


async def list_pending(redis: Redis, persona_id: str) -> list[dict]:
    """列出 persona 的 pending 记录"""
    raw = await redis.lrange(_K_PENDING.format(pid=persona_id), 0, -1)
    return [json.loads(x) for x in raw]
