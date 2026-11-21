"""
向量检索工具单测(2026-07-07 记忆优化阶段1):cosine_similarity + rrf_fuse 纯函数。

日期: 2026-07-07
"""
from memory.retriever import cosine_similarity, rrf_fuse
from memory.models import MemoryItem


def test_cosine_similarity_basic():
    """cosine:相同=1,正交=0,反向=-1,零向量=0"""
    assert cosine_similarity([1.0, 0.0], [1.0, 0.0]) == 1.0
    assert cosine_similarity([1.0, 0.0], [0.0, 1.0]) == 0.0
    assert cosine_similarity([1.0, 0.0], [-1.0, 0.0]) == -1.0
    assert cosine_similarity([0.0, 0.0], [1.0, 0.0]) == 0.0   # 零向量防除零


def test_rrf_fuse_merges_and_ranks_cross_list():
    """RRF:两路 rank 融合;两路都高排名的应排最前(跨路命中加分)"""
    m1, m2, m3 = (MemoryItem(id="m1", content="a"),
                  MemoryItem(id="m2", content="b"),
                  MemoryItem(id="m3", content="c"))
    ranked_a = [(1.0, m1), (0.5, m2)]      # BM25 路:m1 > m2
    ranked_b = [(0.9, m2), (0.3, m3)]      # 向量路:m2 > m3
    fused = rrf_fuse(ranked_a, ranked_b)
    ids = [m.id for _, m in fused]
    assert set(ids) == {"m1", "m2", "m3"}
    # m2 在两路都靠前(rank1 + rank0),融合分最高
    assert fused[0][1].id == "m2"


def test_rrf_fuse_single_list_preserved():
    """RRF:某路为空时,另一路原序保留(单路命中不丢)"""
    m1, m2 = MemoryItem(id="m1", content="a"), MemoryItem(id="m2", content="b")
    ranked_a = [(1.0, m1), (0.5, m2)]
    fused = rrf_fuse(ranked_a, [])
    assert [m.id for _, m in fused] == ["m1", "m2"]


# ================ 2026-11-12 维度防线(为换 embedding provider 铺路) ================

def test_cosine_similarity_dim_mismatch_zero():
    """维度不符返 0:zip 截断是垃圾相似度,防御性挡掉"""
    assert cosine_similarity([1.0, 0.0], [1.0, 0.0, 0.0, 0.0]) == 0.0
    assert cosine_similarity([0.5, 0.5, 0.1], [0.5, 0.5]) == 0.0


class _DimStubProvider:
    """维度可控的 embed 替身:统一输出 2 维;同 content 出同向量(供判重)"""

    def __init__(self):
        self.calls: list[str] = []

    async def embed(self, texts, model=""):
        self.calls.extend(texts)
        return [[0.6, 0.8] if "猫" in t else [0.8, -0.6] for t in texts]


async def test_rerank_reembeds_stale_dim_vec(fake_redis, monkeypatch):
    """重排维度防线:存量 4 维旧向量(GLM 时代遗留)按缺失处理,重嵌入覆盖为当前维度"""
    from core.config import settings
    from memory import store
    from memory.coordinator import MemoryCoordinator
    import llm.embedding as emb_mod
    stub = _DimStubProvider()
    monkeypatch.setattr(settings, "memory_embedding_model", "test-model")
    monkeypatch.setattr(emb_mod, "get_embedding_provider", lambda name="": stub)
    await store.set_vec(fake_redis, "o1", "m1", [1.0, 0.0, 0.0, 0.0])   # 旧 4 维脏向量
    items = [MemoryItem(id="m1", content="我喜欢猫"), MemoryItem(id="m2", content="别的记忆")]
    coord = MemoryCoordinator(fake_redis, llm_provider=None)
    fused = await coord._embedding_rerank("o1", "猫", items, [(1.0, items[1])])
    v = await store.get_vec(fake_redis, "o1", "m1")
    assert v == [0.6, 0.8]              # 旧 4 维已被覆盖为当前 2 维
    assert "我喜欢猫" in stub.calls     # 确为重嵌入而非沿用
    assert fused, "维度修复后向量路应参与融合"


async def test_dedup_dim_guard_no_false_merge(fake_redis, monkeypatch):
    """去重维度防线:存量脏维度向量不得造成误判——内容不同时重嵌入后正常判否"""
    from core.config import settings
    from memory import store
    from memory.coordinator import MemoryCoordinator
    import llm.embedding as emb_mod
    stub = _DimStubProvider()
    monkeypatch.setattr(settings, "memory_embedding_model", "test-model")
    monkeypatch.setattr(emb_mod, "get_embedding_provider", lambda name="": stub)
    m_old = MemoryItem(id="m1", content="我喜欢猫", importance=0.5)
    await store.upsert_long_term(fake_redis, "o1", m_old)
    await store.set_vec(fake_redis, "o1", "m1", [1.0, 0.0, 0.0, 0.0])   # 脏 4 维
    coord = MemoryCoordinator(fake_redis, llm_provider=None)
    await coord.upsert_fact("o1", {"content": " completely different 完全不同", "importance": 0.6})
    v = await store.get_vec(fake_redis, "o1", "m1")
    assert v is not None and len(v) == 2       # 旧脏向量已懒补覆盖为当前维度
    items = await store.get_all_long_term(fake_redis, "o1")
    assert len(items) == 2                     # 未被脏维度假阳性误合并


async def test_dedup_same_content_merges_after_dim_fix(fake_redis, monkeypatch):
    """同义内容:脏维度被重嵌入修复后,语义判重照常生效(合并而非新建)"""
    from core.config import settings
    from memory import store
    from memory.coordinator import MemoryCoordinator
    import llm.embedding as emb_mod
    stub = _DimStubProvider()
    monkeypatch.setattr(settings, "memory_embedding_model", "test-model")
    monkeypatch.setattr(emb_mod, "get_embedding_provider", lambda name="": stub)
    await store.upsert_long_term(fake_redis, "o1", MemoryItem(id="m1", content="我喜欢猫", importance=0.5))
    await store.set_vec(fake_redis, "o1", "m1", [1.0, 0.0, 0.0, 0.0])   # 脏 4 维
    coord = MemoryCoordinator(fake_redis, llm_provider=None)
    await coord.upsert_fact("o1", {"content": "我爱猫", "importance": 0.7})
    items = await store.get_all_long_term(fake_redis, "o1")
    assert len(items) == 1                     # 同判重簇合并(两 content 都含"猫"出同向量)
    assert items[0].importance >= 0.7          # 合并取 importance max
