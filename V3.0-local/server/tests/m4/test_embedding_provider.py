"""
Embedding Provider 单测(2026-11-12 Ollama 接入):
工厂 ollama 分支(端点归一化/缺省兜底) + OpenAICompatEmbedding 分批 POST 与顺序对齐。

日期: 2026-11-12

2026-11-12
变更说明:
  1. 新增:embedding provider 工厂与泛化实现单测
"""
import llm.embedding as emb
from llm.embedding import OpenAICompatEmbedding, get_embedding_provider


# ================ 工厂:ollama 分支 ================

def test_factory_ollama_normalizes_base_url(monkeypatch):
    """local_llm_api_base 三种形态归一化:无 /v1 补 /v1;已带 /v1 尾斜杠清理;空串缺省本机"""
    from core.config import settings
    monkeypatch.setattr(settings, "local_llm_api_base", "http://127.0.0.1:11434")
    p = get_embedding_provider("ollama")
    assert isinstance(p, OpenAICompatEmbedding)
    assert p.base_url == "http://127.0.0.1:11434/v1"
    assert p.default_model == "bge-m3" and p.name == "ollama"

    monkeypatch.setattr(settings, "local_llm_api_base", "http://127.0.0.1:11434/v1/")
    assert get_embedding_provider("ollama").base_url == "http://127.0.0.1:11434/v1"

    monkeypatch.setattr(settings, "local_llm_api_base", "")
    assert get_embedding_provider("ollama").base_url == "http://127.0.0.1:11434/v1"


def test_factory_unknown_and_empty_return_none(monkeypatch):
    """未知 provider 名/空配置返 None(调用方降级 BM25)"""
    monkeypatch.setattr(emb.settings, "memory_embedding_provider", "")
    assert get_embedding_provider("") is None
    assert get_embedding_provider("nope") is None


def test_factory_glm_without_key_returns_none(monkeypatch):
    """glm 分支:无 key 返 None 不抛(兼容路径)"""
    monkeypatch.setattr(emb.settings, "glm_api_key", "")
    assert get_embedding_provider("glm") is None


# ================ OpenAICompatEmbedding:分批与顺序 ================

class _FakeResp:
    def __init__(self, n):
        self._n = n

    def raise_for_status(self):
        pass

    def json(self):
        return {"data": [{"index": i, "embedding": [float(i)] * 3} for i in range(self._n)]}


class _FakeClient:
    def __init__(self, **kw):
        self.posts = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def post(self, url, headers=None, json=None):
        self.posts.append((url, json))
        return _FakeResp(len(json["input"]))


async def test_embed_batches_and_aligns_order(monkeypatch):
    """70 条文本 → 32/32/6 三批 POST;输出顺序与输入对齐(批内 index 重排不影响全局序)"""
    fake = _FakeClient()
    monkeypatch.setattr(emb.httpx, "AsyncClient", lambda timeout=60: fake)
    p = OpenAICompatEmbedding(name="ollama", base_url="http://127.0.0.1:11434/v1",
                              default_model="bge-m3")
    texts = [f"t{i}" for i in range(70)]
    out = await p.embed(texts, "bge-m3")
    assert len(out) == 70
    assert [len(j["input"]) for _, j in fake.posts] == [32, 32, 6]
    assert all(j["model"] == "bge-m3" for _, j in fake.posts)
    assert all(b == "http://127.0.0.1:11434/v1/embeddings" for b, _ in fake.posts)
    # 顺序对齐:第 i 条输出 = 其所在批内位置(i % 32)的向量
    assert out[0] == [0.0] * 3 and out[31] == [31.0] * 3 and out[32] == [0.0] * 3


async def test_embed_empty_returns_empty(monkeypatch):
    """空输入直接返回空,不发起 POST"""
    fake = _FakeClient()
    monkeypatch.setattr(emb.httpx, "AsyncClient", lambda timeout=60: fake)
    p = OpenAICompatEmbedding(name="ollama", base_url="http://x/v1", default_model="m")
    assert await p.embed([]) == []
    assert fake.posts == []


def test_glm_embedding_compat_subclass():
    """GLM 兼容子类:行为不变(base_url/model 与原实现一致)"""
    g = emb.GLMEmbedding(api_key="k")
    assert g.base_url == "https://open.bigmodel.cn/api/paas/v4"
    assert g.default_model == "embedding-3" and g.name == "glm"
