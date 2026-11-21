"""
Embedding Provider —— 向量语义检索用(2026-07-07 记忆优化:激活向量检索 + 语义去重)。
OpenAI 兼容 /embeddings 形制(GLM/Ollama/SiliconFlow 等同形制端点共用一套实现);
失败/无配置时调用方降级(纯 BM25,不影响现有)。

日期: 2026-07-07

2026-07-07
变更说明：
  1. 记忆优化阶段1:新建 embedding provider(GLM embedding-3,OpenAI 兼容),
     供记忆向量检索(BM25+向量 RRF 融合)与语义去重(cosine 替 Jaccard)

2026-11-12
变更说明：
  1. 接入本地 Ollama embedding(用户拍板 D:\Ollama 重装):bge-m3 1024 维中文友好,
     OpenAI 兼容 /v1/embeddings 与 LOCAL_LLM 同服务(11434),本地推理零成本零出网。
     GLM 具体类泛化为 OpenAICompatEmbedding(base_url/api_key 参数化,分批 POST 逻辑不变),
     GLMEmbedding 保留为兼容子类;工厂新增 "ollama" 分支(端点取 local_llm_api_base,
     缺省 http://127.0.0.1:11434/v1,免鉴权;模型由 memory_embedding_model 指定)
"""
import logging
from abc import ABC, abstractmethod

import httpx  # 异步 HTTP 客户端(复用 openai_compat 的调用模式)

from core.config import settings

logger = logging.getLogger(__name__)

# 单批 input 条数上限(智谱文档限制 64,保守取 32 避超限;超出分批 POST)
_BATCH = 32


class EmbeddingProvider(ABC):
    """Embedding 抽象:批量文本 → 向量列表(顺序对齐输入)。子类对接具体厂商。"""

    name: str = ""

    @abstractmethod
    async def embed(self, texts: list[str], model: str = "") -> list[list[float]]:
        """批量嵌入;返回与 texts 等长、顺序对齐的向量列表"""
        ...


class OpenAICompatEmbedding(EmbeddingProvider):
    """OpenAI 兼容 /embeddings 通用实现(GLM/Ollama/SiliconFlow 等同形制端点)。
    分批 POST {"model", "input"} → data[].embedding 按 index 排序对齐输入。"""

    def __init__(self, name: str, base_url: str, default_model: str, api_key: str = ""):
        self.name = name
        self.base_url = base_url.rstrip("/")
        self.default_model = default_model
        self.api_key = api_key

    @property
    def _headers(self) -> dict:
        # OpenAI 兼容鉴权:Bearer token(Ollama 免鉴权,带 dummy 无害)
        return {"Authorization": f"Bearer {self.api_key or 'none'}", "Content-Type": "application/json"}

    async def embed(self, texts: list[str], model: str = "") -> list[list[float]]:
        """批量嵌入:分批 POST /embeddings,返回顺序对齐的向量列表。失败抛异常(调用方降级)"""
        model = model or self.default_model
        if not texts:
            return []
        out: list[list[float]] = []
        async with httpx.AsyncClient(timeout=60) as client:
            # 分批(input 数组上限),逐批 POST 累积结果
            for i in range(0, len(texts), _BATCH):
                batch = texts[i:i + _BATCH]
                resp = await client.post(
                    f"{self.base_url}/embeddings",
                    headers=self._headers,
                    json={"model": model, "input": batch},
                )
                resp.raise_for_status()
                data = resp.json().get("data", [])
                # 按 index 排序确保顺序与输入对齐(厂商一般已有序,防御性排序)
                data.sort(key=lambda d: d.get("index", 0))
                out.extend(d["embedding"] for d in data)
        return out


class GLMEmbedding(OpenAICompatEmbedding):
    """GLM(智谱)embedding —— OpenAI 兼容端点(与 GLMProvider 同 base_url)。
    embedding-3 默认 2048 维(可 dimensions 参数调 512/1024/2048)。
    2026-11-12 改为泛化类子类(行为不变,兼容既有引用;GLM key 已弃用)。"""

    def __init__(self, api_key: str = ""):
        super().__init__(name="glm", base_url="https://open.bigmodel.cn/api/paas/v4",
                         default_model="embedding-3", api_key=api_key)


def get_embedding_provider(name: str = "") -> EmbeddingProvider | None:
    """按 name 实例化 embedding provider;未配置/无 key 返回 None(调用方降级纯 BM25)。
    默认从 settings.memory_embedding_provider 读。支持 glm / ollama;后续可扩展 siliconflow。"""
    name = (name or getattr(settings, "memory_embedding_provider", "") or "").lower()
    if name == "glm":
        if not settings.glm_api_key:
            logger.warning("memory_embedding_provider=glm 但 glm_api_key 未配置,降级纯 BM25")
            return None
        return GLMEmbedding(api_key=settings.glm_api_key)
    if name == "ollama":
        # 本地 Ollama(2026-11-12):免鉴权;端点复用 LOCAL_LLM_API_BASE(与本地 LLM 同服务),
        # 空/不带 /v1 时补默认本机 11434;模型由 memory_embedding_model 指定(.env 配 bge-m3)
        base = (getattr(settings, "local_llm_api_base", "") or "").strip().rstrip("/")
        if not base:
            base = "http://127.0.0.1:11434/v1"
        elif not base.endswith("/v1"):
            base = f"{base}/v1"
        return OpenAICompatEmbedding(name="ollama", base_url=base,
                                     default_model="bge-m3", api_key="ollama")
    return None
