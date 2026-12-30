"""
记忆协调器 MemoryCoordinator
串联检索→组装→编码→遗忘,服务端常驻单例,对外唯一记忆入口。
retrieve/render(检索组装);on_turn_complete(编码);forget_tick/手动遗忘。
per-oid 锁(RMW 一致性)、上限淘汰+物理清理、单例双检锁+初始化降级、事实去重归一化。

日期: 2026-06-27

2026-06-27
变更说明：
  1. M2 从 V1.0 移植 coordinator 到 V2.0(零业务改动;on_turn_complete 经 store 适配 block chat_store)

2026-07-07
变更说明：
  1. 记忆优化阶段1/2/3:retrieve 加向量重排(BM25+embedding RRF)+ _upsert_fact_dedup 语义去重
     (cosine 替 Jaccard)+ extract 批量化(每 N 轮)+ 评分联动 importance + 激活 core 层(渲染+升级)

2026-10-26
变更说明：
  1. 世界书同步(docs/09 §3):_upsert_fact_dedup 新建/合并分支后同步世界书条目(幂等
     upsert source=memory|diary|dream|roleplay 条目);on_turn_complete 的 episodic 摘要
     落库后同步 source=summary 条目。legacy 模式也同步——切 MEMORY_MODE 时数据已就绪
     (2026-11-26 起改经记忆事件总线,见末条)

2026-11-08
变更说明：
  1. 批次1止血(P0-1/P0-2/P0-3/P0-4,双栈同步):评分回流移出双重门控每轮必调;
     episodic span ts 取窗口首尾真实 ts;core 写入 source_mid+上限淘汰;
     useful_score 初始与 importance 解耦(默认 0.5)

2026-11-12
变更说明：
  1. 向量维度防线(双栈同步,为换 embedding provider 铺路):_embedding_rerank 与
     _upsert_fact_dedup 对 redis 存量向量做维度校验——维度不符(换 provider 后旧向量)
     按缺失处理懒补覆盖,防新旧维度 zip 截断出垃圾相似度(重排乱序/去重假阳性误合并记忆)

2026-11-26
变更说明：
  1. 双栈同步+模块化:世界书同步代码移出共用核心——改为记忆事件总线(memory/hooks.emit:
     fact_upserted/episodic_appended/reflection_appended),由各栈扩展登记模块按需订阅
     (V3.0-local 栈 memory/stack_extensions.py 订阅 → 世界书同步;Vdafeiyu 栈无该文件 = 无监听);
     删 _sync_worldbook。行为不变:无监听 = 空操作,监听异常照旧吞并告警

2026-12-27
  1. 分开候选排序与最终访问计数。核心事实晋升、淘汰时通知扩展。
"""
import asyncio
import logging
import re
import time
import uuid

from redis.asyncio import Redis

from memory import store, encoder, hooks
from memory.models import RecallResult, ForgetConfig, EpisodicEntry, MemoryItem, Category
from memory.retriever import KeywordRetriever, BM25Retriever, sample_weighted, _tokenize
from memory.forgetting import should_forget, retain_score

logger = logging.getLogger(__name__)

# 去重相似度阈值(关键词 Jaccard),超过则视为重复事实做合并
_DEDUP_THRESHOLD = 0.3


def _normalize(s: str) -> str:
    """归一化:去标点与空白,便于精确相等判定"""
    return re.sub(r"\s+|[^一-龥a-zA-Z0-9]", "", (s or "").lower())


def _similar(a: str, b: str, threshold: float = _DEDUP_THRESHOLD) -> bool:
    """事实去重:先精确归一化相等判定,否则关键词 Jaccard(首版,零依赖)"""
    if _normalize(a) == _normalize(b):
        return True
    ta, tb = set(_tokenize(a)), set(_tokenize(b))
    if not ta or not tb:
        return False
    return len(ta & tb) / len(ta | tb) >= threshold


def _merge_meta_fields(m: MemoryItem, fact: dict) -> None:
    """2026-08-13 去重命中时合并三要素+useful_score(就地改 m):
    - reason:新非空覆盖旧空,旧非空保留(取首个非空)
    - tags:并集去重,上限 5
    - useful_score:取 max(语义去重命中=巩固,不重置)"""
    new_reason = str(fact.get("reason", "")).strip()
    if new_reason and not m.reason:
        m.reason = new_reason
    new_tags = fact.get("tags") or []
    if isinstance(new_tags, list):
        merged = list(m.tags) + [str(t).strip() for t in new_tags if str(t).strip()]
        # 去重保序,上限 5
        seen, out = set(), []
        for t in merged:
            if t not in seen:
                seen.add(t)
                out.append(t)
        m.tags = out[:5]
    fact_us = fact.get("useful_score")
    if fact_us is not None:
        m.useful_score = max(m.useful_score, float(fact_us))


def _init_useful_score(importance: float) -> float:
    """2026-08-13 新记忆 useful_score 初始值:默认=importance(可配 0.5 固定)。"""
    from core.config import settings
    if getattr(settings, "memory_useful_score_init", "importance") == "0.5":
        return 0.5
    return max(0.0, min(1.0, float(importance)))


class MemoryCoordinator:
    """记忆协调器:检索→组装→编码→遗忘的唯一入口,服务端常驻"""

    def __init__(self, redis: Redis | None, llm_provider=None, cfg: ForgetConfig | None = None):
        self.redis = redis
        self.llm = llm_provider  # 编码用 LLM,None 时降级
        self.cfg = cfg or ForgetConfig()
        self.retriever = self._make_retriever()
        self._locks: dict[str, asyncio.Lock] = {}

    @staticmethod
    def _make_retriever():
        """按 config 选检索器(M4):bm25(默认 BM25 评分)/ keyword(交集计数)"""
        from core.config import settings
        return KeywordRetriever() if settings.memory_retriever == "keyword" else BM25Retriever()

    def _lock(self, oid: str) -> asyncio.Lock:
        """per-object 锁:串行化同一对象的读-改-写,避免 access_count/去重并发覆盖"""
        return self._locks.setdefault(oid, asyncio.Lock())

    async def select_long_term(self, object_id: str, query: str, candidates: list[MemoryItem],
                               top_k: int) -> list[MemoryItem]:
        """只从给定的有效候选中选取，不计访问。调用方完成最终裁剪后再记账。"""
        from core.config import settings
        if not candidates or top_k <= 0:
            return []
        ranked = self.retriever.rank(candidates, query)
        ranked = await self._embedding_rerank(object_id, query, candidates, ranked)
        if settings.memory_weighted_sample and ranked:
            return sample_weighted(ranked, top_k)
        return [m for _, m in ranked[:top_k]]

    async def record_recall(self, object_id: str, mids: list[str]) -> None:
        """只为本轮最终采用的事实记一次访问，沿用对象锁。"""
        if mids and self.redis is not None:
            async with self._lock(object_id):
                await store.touch_long_term(self.redis, object_id, dict.fromkeys(mids))

    async def retrieve(self, object_id: str, query: str, top_k: int = 5,
                       working_messages: list | None = None) -> RecallResult:
        """检索四层记忆(首个 token 前完成);召回即访问更新统计(持 per-oid 锁)"""
        working = working_messages or []
        if self.redis is None:
            return RecallResult(working=working)
        try:
            core = await store.get_core(self.redis, object_id)
            episodic = await store.get_episodic(self.redis, object_id, limit=3)
            long_all = await store.get_all_long_term(self.redis, object_id)
            long_hits = await self.select_long_term(object_id, query, long_all, top_k)
            hit_mids = [m.id for m in long_hits]
            await self.record_recall(object_id, hit_mids)
            return RecallResult(core=core, working=working, episodic=episodic,
                                long_term=long_hits, hit_mids=hit_mids)
        except Exception as e:
            logger.warning("memory retrieve 失败,返回空结果(降级不阻塞): %s", e)
            return RecallResult(working=working)

    async def _embedding_rerank(self, oid: str, query: str, long_all: list,
                                ranked_bm25: list) -> list:
        """向量语义重排(2026-07-07 优化1):BM25 + embedding RRF 融合。
        provider 未配置/失败/无候选 → 返回原 BM25(降级,不影响现有)。
        懒 embed:候选无 vec 的现场 embed + 存(首次检索补全,后续命中)。"""
        from core.config import settings
        from llm.embedding import get_embedding_provider
        from memory.retriever import cosine_similarity, rrf_fuse
        if not long_all:
            return ranked_bm25
        provider = get_embedding_provider()
        if provider is None:
            return ranked_bm25   # 未配置 embedding,纯 BM25
        try:
            query_vec = (await provider.embed([query], settings.memory_embedding_model))[0]
            if not query_vec:
                return ranked_bm25
            mids = [m.id for m in long_all]
            vec_map = await store.get_vecs_bulk(self.redis, oid, mids)
            # 懒 embed:无 vec 或维度不符的候选现场补并覆盖写存(后续命中)。
            # 2026-11-12 维度防线:维度不符=换 embedding provider 后的旧存量向量,
            # 与新模型向量混算 cosine 会被 zip 截断出垃圾相似度——按缺失处理重嵌入覆盖
            missing = [m for m in long_all
                       if m.id not in vec_map or len(vec_map[m.id]) != len(query_vec)]
            if missing:
                new_vecs = await provider.embed([m.content for m in missing],
                                                settings.memory_embedding_model)
                for m, v in zip(missing, new_vecs):
                    if v:
                        await store.set_vec(self.redis, oid, m.id, v)
                        vec_map[m.id] = v
            # cosine rank(仅对有 vec 的候选;sim>0 才计入)
            ranked_emb = []
            for m in long_all:
                v = vec_map.get(m.id)
                if v:
                    sim = cosine_similarity(query_vec, v)
                    if sim > 0:
                        ranked_emb.append((sim, m))
            if not ranked_emb:
                return ranked_bm25
            ranked_emb.sort(key=lambda x: x[0], reverse=True)
            return rrf_fuse(ranked_bm25, ranked_emb)
        except Exception as e:
            logger.warning("embedding 重排失败,降级 BM25: %s", e)
            return ranked_bm25

    async def _embed_fact(self, content: str) -> list[float] | None:
        """单条文本 embed(供语义去重用);provider 未配置/失败返 None(调用方降级 Jaccard)"""
        from core.config import settings
        from llm.embedding import get_embedding_provider
        provider = get_embedding_provider()
        if provider is None or not content:
            return None
        try:
            vecs = await provider.embed([content], settings.memory_embedding_model)
            return vecs[0] if vecs else None
        except Exception as e:
            logger.warning("embed_fact 失败,降级: %s", e)
            return None

    async def _upsert_core_fact(self, oid: str, fact: dict, *, source_mid: str = "") -> None:
        """高重要度事实升级到 core 层(常驻注入,2026-07-07 优化4)。
        按 content 归一化 + Jaccard 去重(避免核心记忆重复堆积)。
        core 层在 retrieve 取全量 + render 常驻注入,不靠检索运气。
        2026-11-08 P0-3(core 治理):
          ①写入 source_mid(来源 long_term 的 mid)——遗忘/删除据此联动清理 core;
          ②上限淘汰 settings.memory_max_core(默认 20):超出移除最旧的非 locked 条目,
            修「core 只进不出单调膨胀+底层被遗忘 core 仍常驻(记忆鬼影)」。
            被移除的 core 不动对应 long 条目(仍留在检索层,只是不再常驻注入)。"""
        from core.config import settings
        core_list = await store.get_core(self.redis, oid)
        content = fact.get("content", "")
        for cf in core_list:
            if _normalize(cf.content) == _normalize(content) or _similar(cf.content, content):
                return   # 已存在(去重)
        # 实时晋升传入合并后的事实编号。仅独立调用者需要按正文反查。
        if not source_mid:
            for m in await store.get_all_long_term(self.redis, oid):
                if _normalize(m.content) == _normalize(content):
                    source_mid = m.id
                    break
        from memory.models import CoreFact
        previous = core_list.copy()
        core_list.append(CoreFact(
            key=f"{fact.get('category', 'fact')}:{_normalize(content)[:32]}",
            content=content,
            source_mid=source_mid,
        ))
        # 上限淘汰:超出 max_core 移除最旧的非 locked(列表 append 顺序=时间序)
        max_core = max(1, int(getattr(settings, "memory_max_core", 20)))
        removed = 0
        while len(core_list) > max_core:
            idx = next((i for i, c in enumerate(core_list) if not c.locked), None)
            if idx is None:
                break   # 全部 locked,不淘汰
            core_list.pop(idx)
            removed += 1
        await store.set_core(self.redis, oid, core_list, previous=previous)
        if removed:
            logger.info("core 上限淘汰 %d 条(max=%d,余 %d)", removed, max_core, len(core_list))

    async def _apply_score_to_recalled(self, oid: str, ctx, sign: int) -> None:
        """2026-08-13 useful_score RL credit assignment:本轮被召回的记忆(ctx.memory_meta.hit_mids)
        随本轮评分集体增减 useful_score(sign=+1 强化/-1 衰减)。调用方须持 _lock(oid)。
        手动档 tier>=0 与 locked 跳过(不动用户显式设定);步长 settings.memory_useful_score_delta。"""
        from core.config import settings
        mids = []
        meta = getattr(ctx, "memory_meta", None) or {}
        if isinstance(meta, dict):
            hm = meta.get("hit_mids") or []
            if isinstance(hm, list):
                mids = [str(x) for x in hm if x]
        if not mids:
            return
        delta = float(settings.memory_useful_score_delta) * sign
        for mid in mids:
            m = await store.get_long_term(self.redis, oid, mid)
            if not m or m.locked or m.tier >= 0:
                continue   # 锁定 / 手动档不动
            m.useful_score = max(0.0, min(1.0, m.useful_score + delta))
            await store.upsert_long_term(self.redis, oid, m)

    def render(self, result: RecallResult) -> str:
        """组装 memory_block:核心记忆(常驻) + 长期记忆(召回) + 情景摘要。
        2026-07-07 优化4:激活 core 层渲染(原 retrieve 取了 core 但 render 不用,是死代码)。
        2026-11-12 P0-5 时间感知(B1):长期记忆按 created_ts、情景摘要按 span 首尾追加
        相对时间标注（3天前）——模型可自然说"你上次说…那天";core 不标注(常驻事实无时态);
        created_ts=0 的老数据不标注(免迁移)。"""
        from memory.models import relative_time_label
        blocks = []
        if result.core:
            core_facts = "\n".join(f"- {f.content}" for f in result.core)
            blocks.append(f"【核心记忆】\n{core_facts}")
        if result.long_term:
            now_ms = int(time.time() * 1000)
            lines = []
            for m in result.long_term:
                lab = relative_time_label(m.created_ts, now_ms)
                lines.append(f"- {m.content}（{lab}）" if lab else f"- {m.content}")
            blocks.append("【相关长期记忆】\n" + "\n".join(lines))
        if result.episodic:
            now_ms = int(time.time() * 1000)
            lines = []
            for e in result.episodic:
                l1 = relative_time_label(e.span_start_ts, now_ms)
                l2 = relative_time_label(e.span_end_ts, now_ms)
                if l1 and l2:
                    tag = f"（{l1}）" if l1 == l2 else f"（{l1}~{l2}）"
                else:
                    tag = f"（{l1 or l2}）" if (l1 or l2) else ""
                lines.append(f"- {e.summary}{tag}")
            blocks.append("【近期对话摘要】\n" + "\n".join(lines))
        return "\n\n".join(blocks)

    def _summary_model(self) -> str:
        from core.config import settings
        return settings.memory_summary_model or ""

    async def on_turn_complete(self, ctx) -> None:
        """对话后编码:Episodic 摘要(阈值触发)+ 反思 + Long-term 事实抽取(去重合并 + 上限淘汰)。
        内部 try/except 吞异常,绝不阻塞主回复"""
        from core.config import settings
        try:
            if self.redis is None:
                return
            oid = ctx.object_id
            model = self._summary_model()
            # 2026-11-08 P0-1(RL 回流解锁):评分回流移出「if facts + 每 6 轮节拍」双重门控——
            # 原版只在抽出 facts 的那一轮回流,5/6 轮的评分信号丢失,用进废退闭环名存实亡。
            # 每轮只要有评分就对召回记忆集体增减(锁与原用法一致)。
            score_final = getattr(ctx, "last_score", -1.0)
            if score_final >= 0:
                sign = 1 if score_final >= 85 else (-1 if score_final < 60 else 0)
                if sign:
                    async with self._lock(oid):
                        await self._apply_score_to_recalled(oid, ctx, sign)
            # 2026-07-07 拟人化:取角色对用户的称呼,传给 encoder 让记忆用具体称呼(如"主人喜欢动漫")
            _pc = getattr(ctx, "persona_card", None)
            user_alias = (_pc.user_alias if _pc else "") or ""
            threshold = settings.memory_episodic_summarize_threshold
            span = getattr(ctx, "memory_span", None)
            turn_count = ctx.turn_index if span is not None else await store.get_turn_count(self.redis, oid)
            if (settings.memory_episodic_enable and threshold > 0 and turn_count > 0
                    and turn_count % threshold == 0):
                recent = (span[-2 * threshold:] if span is not None
                          else await store.get_working_span(self.redis, oid, threshold))
                summary = await encoder.summarize(recent, self.llm, model, user_alias=user_alias)
                if summary:
                    # 2026-11-08 P0-2 修正 B2:span ts 用窗口首尾消息的真实 ts(原版两端都填
                    # created_ts,字段失真,时间检索/标注的零成本修正窗口)
                    _first_ts = getattr(recent[0], "ts", 0) if recent else 0
                    _last_ts = getattr(recent[-1], "ts", 0) if recent else 0
                    _epi = EpisodicEntry(
                        id=f"epi_{turn_count}",
                        summary=summary,
                        span_start_ts=_first_ts or (ctx.created_ts or 0),
                        span_end_ts=_last_ts or (ctx.created_ts or 0),
                        turn_range=(max(0, turn_count - threshold), turn_count),
                    )
                    await store.append_episodic(self.redis, oid, _epi)
                    # 2026-10-26 世界书同步:情景摘要 → source=summary 条目(docs/09 §3)
                    # (2026-11-26 起经记忆事件总线:有世界书的栈订阅本事件,监听失败由 emit 吞并告警)
                    await hooks.emit("episodic_appended", self.redis, oid, _epi)
                epi_count = await store.count_episodic(self.redis, oid)
                if (epi_count > 0
                        and epi_count % settings.memory_episodic_reflect_interval == 0):
                    epis = await store.get_episodic(self.redis, oid, limit=10)
                    reflection = await encoder.reflect([e.summary for e in epis], self.llm, model)
                    if reflection:
                        await store.append_reflection(self.redis, oid, reflection)
                        # 2026-11-12 P0-7(反思接线):reflect 原只写 List 零消费方(死层纯烧 LLM),
                        # 现发记忆事件——有世界书的栈同步为 source=summary 条目(tail/0.5,
                        # 稳定 ref 只留最新,复用 sync 通道零新键)——"跨对话规律"首次真正进注入
                        await hooks.emit("reflection_appended", self.redis, oid, reflection)
            # 2026-07-07 优化3:长期事实批量提取(每 N 轮一次,替每轮单条,降 LLM 成本)
            extract_n = settings.memory_longterm_extract_threshold
            if (settings.memory_longterm_enable and extract_n > 0
                    and turn_count > 0 and turn_count % extract_n == 0):
                recent = (span[-2 * extract_n:] if span is not None
                          else await store.get_working_span(self.redis, oid, extract_n))
                facts = await encoder.extract_facts_batch(recent, self.llm, model, user_alias=user_alias)
                if facts:
                    # 2026-07-07 优化3:评分联动 importance(本轮高分 +0.1 强化/低分 -0.1 弱化新 facts)
                    # 2026-11-08 P0-1:RL 回流已上移至 on_turn_complete 顶部(每轮必调,不再依赖本节拍)
                    score_final = getattr(ctx, "last_score", -1.0)
                    if score_final >= 0:
                        delta = 0.1 if score_final >= 85 else (-0.1 if score_final < 60 else 0.0)
                        if delta:
                            for f in facts:
                                f["importance"] = max(0.0, min(1.0, float(f.get("importance", 0.5)) + delta))
                    async with self._lock(oid):
                        existing = await store.get_all_long_term(self.redis, oid)
                        for f in facts:
                            item, _ = await self._write_fact(oid, f, existing)
                            # 合并后的正文可能与抽取结果不同，沿用真实存储的内容和编号。
                            if (float(f.get("importance", 0)) >= 0.8
                                    or f.get("category") == "relationship"):
                                if not item.forgotten:
                                    await self._upsert_core_fact(oid, {**f, "content": item.content}, source_mid=item.id)
            # 2026-07-07 拟人化:自动学用户称呼(每轮扫 working span,用户自报"叫我X"则更新 persona.user_alias)
            try:
                await self._learn_user_alias(oid, span)
            except Exception as e:
                logger.warning("learn_user_alias failed: %s", e)
        except Exception as e:
            logger.exception("memory on_turn_complete failed: %s", e)

    async def _learn_user_alias(self, oid: str, span=None) -> None:
        """2026-07-07 拟人化:扫描最近 working 消息,若用户自报称呼则更新 persona.user_alias(最新覆盖)。
        正则免 LLM(memory/user_alias.py);无命中不更新。误匹配由面板手动编辑兜底。"""
        from memory.user_alias import learn_user_alias_from_messages
        from persona import store as persona_store
        recent = span[-12:] if span is not None else await store.get_working_span(self.redis, oid, 6)
        alias = learn_user_alias_from_messages(recent)
        if not alias:
            return
        pid = await persona_store.get_object_persona_id(self.redis, oid)
        card = await persona_store.get_persona(self.redis, pid)
        if not card or card.user_alias == alias:
            return   # 无卡或无变化
        card.user_alias = alias
        await persona_store.set_persona(self.redis, card)
        logger.info("学到用户称呼 oid=%s alias=%s", oid, alias)

    async def upsert_fact(self, oid: str, fact: dict) -> bool:
        """公开:写入一条长期事实(去重合并 + 上限淘汰)。供外部单条写入(如 write_memory 工具)——
        不再让外部深入私有 _upsert_fact_dedup/_lock(架构 #6 收口)。
        内部持 _lock(oid) 串行化 + 拉 existing,委托 _upsert_fact_dedup(批量内部用,调用方持锁)。
        fact 可含 source(默认 dialog);_upsert_fact_dedup 新建时从 fact 读 source。
        redis 不可用返 False。"""
        if self.redis is None:
            return False
        async with self._lock(oid):
            existing = await store.get_all_long_term(self.redis, oid)
            await self._upsert_fact_dedup(oid, fact, existing)
        return True

    async def upsert_facts_batch(self, oid: str, facts: list[dict]) -> dict:
        """公开:批量写入长期事实(2026-07-07 roleplay→long_term 用)。
        持 _lock(oid) 一次 + 拉 existing 一次 + 循环 _write_fact,对齐 on_turn_complete
        批量模式,让同批 facts 互相去重(避免逐条 upsert_fact 的 N 次锁竞争 + 同批不去重堆积)。
        每条 fact 可含 source(默认 dialog);走公开入口不调 _upsert_core_fact → roleplay fact
        不升级 core(天然防 core 污染)。返回 {written, skipped_dup, written_mids}。
        facts 为空 / redis 不可用返全 0。"""
        if self.redis is None or not facts:
            return {"written": 0, "skipped_dup": 0, "written_mids": []}
        written = 0
        skipped_dup = 0
        written_mids: list[str] = []
        async with self._lock(oid):
            existing = await store.get_all_long_term(self.redis, oid)
            for f in facts:
                item, created = await self._write_fact(oid, f, existing)
                if created:
                    written += 1
                    written_mids.append(item.id)
                else:
                    skipped_dup += 1
        return {"written": written, "skipped_dup": skipped_dup, "written_mids": written_mids}

    async def _upsert_fact_dedup(self, oid: str, fact: dict,
                                 existing: list | None = None) -> bool:
        """保留批量导入的布尔返回约定，是否新增与实际写入的事实分开处理。"""
        _, created = await self._write_fact(oid, fact, existing)
        return created

    async def _write_fact(self, oid: str, fact: dict,
                          existing: list | None = None) -> tuple[MemoryItem, bool]:
        """事实去重合并 + 写向量(2026-07-07 优化2:语义去重 cosine 优先,降级 Jaccard);
        existing 复用避免重复 HGETALL;新增后调 _enforce_max_facts 上限淘汰。
        内部原语:调用方须持 _lock(oid)(on_turn_complete 批量 / consolidate_sleep 巩固 /
        upsert_facts_batch 批量);外部单条写入走公开 upsert_fact(自管锁,架构 #6)。
        source 从 fact.get('source','dialog') 读(2026-07-07,roleplay 抽取打 source='roleplay')。
        返回最终事实和是否新写入，合并时返回原来的事实编号。"""
        from core.config import settings
        from memory.retriever import cosine_similarity
        if existing is None:
            existing = await store.get_all_long_term(self.redis, oid)
        # 先 embed 新 fact(供语义去重 + 新建时存)
        new_vec = await self._embed_fact(fact["content"])
        dup_found = False
        if new_vec:
            # cosine 语义去重:对比已有记忆向量(懒 embed 补老数据缺失的 vec)
            existing_vecs = await store.get_vecs_bulk(self.redis, oid, [m.id for m in existing])
            for m in existing:
                v = existing_vecs.get(m.id)
                if v is None or len(v) != len(new_vec):
                    # 2026-11-12 维度防线:维度不符(换 provider 后旧存量)与缺失同样懒补覆盖,
                    # 防新旧维度混算 zip 截断出假阳性误合并记忆
                    v = await self._embed_fact(m.content)   # 老数据懒补
                    if v:
                        await store.set_vec(self.redis, oid, m.id, v)
                if v and cosine_similarity(new_vec, v) >= settings.memory_embedding_sim_threshold:
                    m.access_count += 1
                    m.importance = max(m.importance, float(fact.get("importance", 0.5)))
                    if fact.get("emotion"):
                        m.emotion = max(m.emotion, float(fact.get("emotion", 0.0)))
                    _merge_meta_fields(m, fact)   # 2026-08-13 合并 reason/tags/useful_score
                    await store.upsert_long_term(self.redis, oid, m)
                    dup_found = True
                    break
        else:
            # 降级 Jaccard(无 embedding provider)
            for m in existing:
                if _similar(m.content, fact["content"]):
                    m.access_count += 1
                    m.importance = max(m.importance, float(fact.get("importance", 0.5)))
                    if fact.get("emotion"):
                        m.emotion = max(m.emotion, float(fact.get("emotion", 0.0)))
                    _merge_meta_fields(m, fact)   # 2026-08-13 合并 reason/tags/useful_score
                    await store.upsert_long_term(self.redis, oid, m)
                    dup_found = True
                    break
        if dup_found:
            # 2026-10-26 世界书同步:去重合并也是记忆内容变化,刷新对应条目(content/weight)
            await hooks.emit("fact_upserted", self.redis, oid, m)
            return m, False
        new = MemoryItem(
            id=f"mem_{uuid.uuid4().hex[:12]}",
            content=fact["content"],
            category=Category(fact.get("category", "fact")),
            importance=float(fact.get("importance", 0.5)),
            emotion=float(fact.get("emotion", 0.0)),
            source=fact.get("source", "dialog"),
            reason=str(fact.get("reason", "")),
            tags=list(fact.get("tags", []))[:5],
            useful_score=_init_useful_score(float(fact.get("importance", 0.5))),   # 2026-08-13 用进废退初始分
        )
        await store.upsert_long_term(self.redis, oid, new)
        if new_vec:
            await store.set_vec(self.redis, oid, new.id, new_vec)   # 新建记忆同步存 vec
        existing.append(new)
        await self._enforce_max_facts(oid, existing)
        # 2026-10-26 世界书同步:记忆写入成功后 upsert 对应条目(幂等 by source_ref,
        # docs/09 §3;legacy 模式也同步——切模式时数据已就绪)
        await hooks.emit("fact_upserted", self.redis, oid, new)
        return new, True

    async def _enforce_max_facts(self, oid: str, items: list) -> None:
        """长期记忆超上限淘汰:按 importance 升序软遗忘最低分条目(locked 豁免)"""
        from core.config import settings
        limit = settings.memory_longterm_max_facts
        if limit <= 0 or len(items) <= limit:
            return
        candidates = [m for m in items if not getattr(m, "locked", False)]
        candidates.sort(key=lambda m: getattr(m, "importance", 0.5))
        evict = [m.id for m in candidates[: len(items) - limit]]
        if evict:
            await store.mark_forgotten(self.redis, oid, evict)
            # 本批继续使用同一批对象，不能重新合并或晋升刚淘汰的事实。
            for item in candidates[:len(evict)]:
                item.forgotten = True
            items[:] = [m for m in items if not m.forgotten]
            logger.info("long_term 超限淘汰 oid=%s count=%d", oid, len(evict))

    async def forget_tick(self) -> int:
        """遗忘批处理(独立定时任务):软遗忘 + 上限淘汰 + forgotten 保留期物理清理。
        返回本次标记遗忘的条数"""
        from core.config import settings
        if self.redis is None:
            return 0
        cfg = ForgetConfig(
            w_importance=settings.memory_forget_w_importance,
            w_recency=settings.memory_forget_w_recency,
            w_access=settings.memory_forget_w_access,
            w_emotion=settings.memory_forget_w_emotion,
            retain_threshold=settings.memory_forget_threshold,
            decay_half_life_hours=settings.memory_forget_halflife_hours,
            tier0_threshold=settings.memory_tier0_threshold,
            tier1_threshold=settings.memory_tier1_threshold,
        )
        now = int(time.time() * 1000)
        marked = 0
        for oid in await store.list_objects(self.redis):
            async with self._lock(oid):
                items = await store.get_all_long_term(self.redis, oid, include_forgotten=False)
                # 1) 软遗忘(跌破 retain 阈值)
                to_forget = [m.id for m in items if should_forget(m, cfg, now)]
                if to_forget:
                    await store.mark_forgotten(self.redis, oid, to_forget)
                    marked += len(to_forget)
                # 2) 上限淘汰(按 retain_score 升序,locked 豁免)
                max_facts = settings.memory_longterm_max_facts
                if max_facts > 0 and len(items) > max_facts:
                    ranked = sorted(items, key=lambda m: retain_score(m, cfg, now))
                    evict = [m.id for m in ranked[: len(items) - max_facts]
                             if not getattr(m, "locked", False)]
                    if evict:
                        await store.mark_forgotten(self.redis, oid, evict)
                        marked += len(evict)
                # 3) forgotten 保留期物理清理(超 decay 半衰期 10 倍)
                retain_ms = int(cfg.decay_half_life_hours * 3600 * 1000 * 10)
                allm = await store.get_all_long_term(self.redis, oid, include_forgotten=True)
                purge = [m.id for m in allm
                         if m.forgotten and not getattr(m, "locked", False)
                         and m.created_ts and (now - m.created_ts) > retain_ms]
                if purge:
                    await store.delete_long_term(self.redis, oid, purge)
                # 4) M4 睡眠巩固(episodic 摘要→long-term fact + 冗余 episodic 清理;调用方持锁)
                if settings.memory_consolidate_enable:
                    from memory.consolidation import consolidate_sleep
                    await consolidate_sleep(self.redis, oid, self.llm,
                                            self._summary_model(), coordinator=self)
        return marked

    async def manual_forget(self, oid: str, mid: str) -> bool:
        """手动遗忘单条,返回是否存在"""
        if self.redis is None or not await store.get_long_term(self.redis, oid, mid):
            return False
        async with self._lock(oid):
            await store.mark_forgotten(self.redis, oid, [mid])
        return True

    async def restore(self, oid: str, mid: str) -> bool:
        """恢复已遗忘单条,返回是否存在"""
        if self.redis is None or not await store.get_long_term(self.redis, oid, mid):
            return False
        async with self._lock(oid):
            await store.restore_long_term(self.redis, oid, [mid])
        return True

    async def batch_forget(self, oid: str, category: str = "", keyword: str = "") -> int:
        """按 category/keyword 批量遗忘,返回遗忘条数"""
        if self.redis is None:
            return 0
        async with self._lock(oid):
            items = await store.get_all_long_term(self.redis, oid, include_forgotten=True)
            mids = []
            for m in items:
                if category and m.category.value != category:
                    continue
                if keyword and keyword not in m.content:
                    continue
                mids.append(m.id)
            if mids:
                await store.mark_forgotten(self.redis, oid, mids)
            return len(mids)

    async def record_negative_feedback(self, object_id: str, payload: dict) -> None:
        """记录负样本到 pending 队列(persona_evolve 反推回路,M3/M4 消费)。失败不阻塞"""
        if self.redis is None:
            return
        try:
            from persona.store import get_object_persona_id
            pid = await get_object_persona_id(self.redis, object_id)
            await store.append_pending(self.redis, pid, {
                "type": "fact",
                "payload": payload,
                "source": object_id,
                "ts": int(time.time() * 1000),
                "status": "pending",
            })
        except Exception as e:
            logger.exception("record_negative_feedback failed: %s", e)


# ===== 常驻单例(双检锁 + 初始化降级)=====
_coordinator: MemoryCoordinator | None = None
_coord_lock = asyncio.Lock()


async def get_memory_coordinator() -> MemoryCoordinator:
    """获取记忆协调器单例(双检锁防并发重复初始化;初始化失败降级为空记忆单例)"""
    global _coordinator
    if _coordinator is None:
        async with _coord_lock:
            if _coordinator is None:
                try:
                    from storage.redis_client import get_redis
                    from llm.resolver import resolve_provider
                    redis = await get_redis()
                    llm = resolve_provider("memory")   # key 未配返 None→编码降级;统一解析链免散落 or 兜底
                    _coordinator = MemoryCoordinator(redis, llm_provider=llm)
                except Exception as e:
                    logger.warning("memory coordinator 初始化失败(redis 不可用?),降级空记忆: %s", e)
                    _coordinator = MemoryCoordinator(None, llm_provider=None)
    return _coordinator


def reset_coordinator() -> None:
    """重置单例(测试用)"""
    global _coordinator
    _coordinator = None


async def _forget_loop(interval_hours: float) -> None:
    """2026-08-13 记忆衰减后台主循环:每 interval_hours 小时跑一次 forget_tick
    (软遗忘 + 上限淘汰 + 物理清理 + 睡眠巩固 + useful_score 三档判定)。"""
    while True:
        await asyncio.sleep(interval_hours * 3600)
        try:
            coord = await get_memory_coordinator()
            if coord.redis is not None:
                n = await coord.forget_tick()
                if n:
                    logger.info("forget_tick 标记遗忘 %d 条长期记忆", n)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("forget loop iteration failed")


def start_forget_loop(interval_hours: float | None = None) -> asyncio.Task:
    """启动记忆衰减后台循环(返回 Task,供 main.py lifespan 关闭时 cancel)。
    间隔默认 settings.memory_forget_loop_interval_hours。仿 mood/decay.start_decay_loop。"""
    from core.config import settings
    if interval_hours is None:
        interval_hours = settings.memory_forget_loop_interval_hours
    return asyncio.create_task(_forget_loop(interval_hours))
