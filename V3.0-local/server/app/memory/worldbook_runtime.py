"""
世界书注入运行时。限定对象与有效事实，优先选择正式条目，按剩余预算补足并统一记账。

日期: 2026-10-26
2026-10-26 新增世界书注入、兜底召回与评分反馈。
2026-12-27 自动条目按对象隔离，读取时核对主存，最终采用的事实只计访一次。
"""
import logging
import time

from core.config import settings
from memory import store, worldbook, worldbook_store
from memory.coordinator import MemoryCoordinator, get_memory_coordinator
from memory.models import CoreFact, MemoryItem
from memory.worldbook import WbEntry

logger = logging.getLogger(__name__)


def _recent_texts(ctx, turns: int = 2) -> list[str]:
    """匹配用户当前消息和最近两轮对话。"""
    return [ctx.user_text or ""] + [m.content for m in (ctx.history or [])[-turns * 2:] if m.content]


def _visible_entries(entries: list[WbEntry], oid: str, core: list[CoreFact],
                     active: dict[str, MemoryItem]) -> tuple[list[WbEntry], dict[str, str]]:
    """先按对象过滤，再做关键词匹配。索引同步失败时，旧副本不能使已遗忘的事实复活。"""
    core_by_key = {fact.key: fact for fact in core}
    visible = []
    fact_mids = {}
    for entry in entries:
        if entry.source == "manual" and not entry.source_ref and not entry.owner_oid:
            visible.append(entry)
            continue
        ref = worldbook.parse_ref(entry)
        if ref is None or ref.owner != oid:
            continue
        if ref.kind == "core":
            fact = core_by_key.get(ref.key)
            if not fact or (fact.source_mid and fact.source_mid not in active):
                continue
            if fact.source_mid:
                fact_mids[entry.id] = fact.source_mid
        elif ref.kind == "fact":
            if ref.key not in active:
                continue
            fact_mids[entry.id] = ref.key
        visible.append(entry)
    return visible, fact_mids


def _topup_candidates(entries: list[WbEntry], fact_mids: dict[str, str], hit_ids: set[str],
                      active: dict[str, MemoryItem], now: int, budget: int) -> list[MemoryItem]:
    """已走过直接匹配的候选不重复抽签。兜底也不得绕过禁用、冷却或附加匹配条件。"""
    excluded = set()
    for e in entries:
        mid = fact_mids.get(e.id)
        if not mid:
            continue
        cooling = e.last_injected_at > 0 and now - e.last_injected_at < e.cooldown_minutes * 60_000
        if (e.id in hit_ids or not e.enabled or cooling or e.probability <= 0
                or e.secondary_keys or e.source != "memory"):
            excluded.add(mid)
    return [m for m in active.values()
            if m.id not in excluded and m.source not in ("diary", "roleplay", "dream")
            and worldbook.estimate_tokens(worldbook_store.normalize_viewpoint(m.content)) <= budget]


async def _topup_from_retriever(coord: MemoryCoordinator, oid: str, query: str,
                                candidates: list[MemoryItem], slots: int, budget: int) -> list[WbEntry]:
    """只消费正式条目剩下的预算。临时条目不写回世界书，也不享受触发条目保底。"""
    if not candidates:
        return []
    try:
        selected = await coord.select_long_term(oid, query, candidates, slots)
    except Exception as exc:
        logger.warning("世界书兜底召回失败，保留直接命中: %s", exc)
        return []
    kept = []
    for m in selected:
        entry = WbEntry(id=f"topup_{m.id}", content=worldbook_store.normalize_viewpoint(m.content),
                        source="memory", source_ref=f"{oid}:{m.id}", created_ts=m.created_ts)
        if entry.token_estimate <= budget:
            kept.append(entry)
            budget -= entry.token_estimate
    return kept


async def inject(ctx, redis) -> None:
    """在同一个对象的事实集合上筛选、去重并裁剪，只有最终渲染的条目进入反馈。"""
    oid = ctx.object_id
    try:
        entries = await worldbook_store.list_entries(redis)
        items = await store.get_all_long_term(redis, oid, include_forgotten=True)
        active = {m.id: m for m in items if not m.forgotten}
        core = store.resolve_core_sources(await store.get_core(redis, oid), items)
        visible, fact_mids = _visible_entries(entries, oid, core, active)
        now = int(time.time() * 1000)
        result = worldbook.select_for_injection(
            visible, _recent_texts(ctx), now, budget=settings.worldbook_budget,
            max_entries=settings.worldbook_max_entries, fact_mids=fact_mids,
        )
        kept = result["kept"]
        injected_ids = [e.id for e in kept]
        hit_ids = set(result["hit_ids"])
        slots = settings.worldbook_recall_topup - sum(e.source == "memory" and e.mode == "trigger" for e in kept)
        if settings.worldbook_max_entries > 0:
            slots = min(slots, settings.worldbook_max_entries - len(kept))
        budget = settings.worldbook_budget - result["tokens"]
        # 线上复用对象锁。单独传入其他 Redis 时，向量与计数均留在该库，不替换进程单例。
        coord = await get_memory_coordinator()
        if coord.redis is not redis:
            coord = MemoryCoordinator(redis)
        extra = []
        if slots > 0 and budget > 0:
            candidates = _topup_candidates(visible, fact_mids, hit_ids, active, now, budget)
            extra = await _topup_from_retriever(coord, oid, ctx.user_text, candidates, slots, budget)

        mids = [fact_mids[e.id] for e in kept if e.id in fact_mids]
        mids.extend(e.source_ref.rsplit(":", 1)[1] for e in extra)
        tokens = result["tokens"] + sum(e.token_estimate for e in extra)
        ctx.worldbook_sections = worldbook.render_sections(kept + extra, now) if extra else result["sections"]
        ctx.memory_meta = {"worldbook_injected": injected_ids, "worldbook_tokens": tokens, "hit_mids": mids}
        ctx.memory_evidence = {fact_mids[e.id]: e.content for e in kept if e.id in fact_mids}
        ctx.memory_evidence.update({e.source_ref.rsplit(":", 1)[1]: e.content for e in extra})
    except Exception as exc:
        logger.warning("世界书注入失败，本轮跳过: %s", exc)
        ctx.worldbook_sections = {}
        ctx.memory_meta = {}
        ctx.memory_evidence = {}
        return

    # 统计异常不撤销已经选好的提示词。仅兜底命中时也累计全局注入次数和 token。
    if mids:
        try:
            await coord.record_recall(oid, mids)
        except Exception as exc:
            logger.warning("世界书记忆访问计数失败: %s", exc)
    if kept or extra:
        await worldbook_store.record_injection(redis, injected_ids, tokens)
    await worldbook_store.record_hit(redis, list(hit_ids.difference(injected_ids)))
    logger.debug("worldbook 注入 oid=%s 正式=%d 兜底=%d tokens=%d", oid, len(kept), len(extra), tokens)
