"""
user_alias 称呼清洗单测(2026-11-12 污染事故回归锁定):
PersonaCard 构造/from_dict 单行化 + set_persona 写盘双保险 + encoder 三处 prompt 防御。
事故背景:11-03 user_alias 被写入三行变体列表("君\\n阿君\\n夫君"),encoder 多行原样进
prompt,LLM 粘行产出「君阿君夫君」污染 core/long 事实 26 条并经 rebuild 带入世界书。

日期: 2026-11-12

2026-11-12
变更说明:
  1. 新增:称呼清洗全路径单测(模型层/存储层/编码层)
"""
import json

import pytest

from persona.models import PersonaCard
from persona import store as persona_store
from memory import encoder
from llm.base import Message


# ================ 模型层:PersonaCard ================

def test_card_alias_multiline_takes_first_line():
    """多行变体列表取首个非空行(事故原始值形态)"""
    card = PersonaCard(id="t", user_alias="君\n阿君\n夫君")
    assert card.user_alias == "君"


def test_card_alias_blank_to_empty():
    """全空白/纯换行清洗为空串;None 容错"""
    assert PersonaCard(id="t", user_alias="\n \n").user_alias == ""
    assert PersonaCard(id="t", user_alias=None).user_alias == ""


def test_card_alias_single_line_kept():
    """正常单行称呼原样保留(去首尾空白)"""
    assert PersonaCard(id="t", user_alias="  阿君  ").user_alias == "阿君"


def test_card_from_dict_alias_sanitize():
    """from_dict 路径(读盘/导入)同样清洗"""
    card = PersonaCard.from_dict({"id": "t", "user_alias": "君\n阿君\n夫君"})
    assert card.user_alias == "君"


# ================ 存储层:set_persona 双保险 ================

async def test_set_persona_sanitizes_dirty_alias(fake_redis):
    """卡上直接改属性绕过 __post_init__ 的路径(称呼学习/面板部分更新),写盘时清洗"""
    card = PersonaCard(id="p1", name="测试")
    card.user_alias = "君\n阿君\n夫君"   # 模拟绕过构造的脏写
    await persona_store.set_persona(fake_redis, card)
    raw = json.loads(await fake_redis.get("mychat:persona:p1"))
    assert raw["user_alias"] == "君"


# ================ 编码层:encoder prompt 防御 ================

class _CaptureLLM:
    """捕获 prompt 的最小 LLM 替身(返回空事实数组)"""

    def __init__(self):
        self.prompt = ""

    async def chat(self, messages, model=""):
        self.prompt = messages[0].content

        class _R:
            text = "[]"
        return _R()


# 脏输入取两行形态(首行"阿君"可断言;三行事故形态的"君"首行由模型层测试覆盖)
_DIRTY = "阿君\n夫君"


@pytest.mark.parametrize("kind", ["batch", "summarize", "consolidate"])
async def test_encoder_prompt_multiline_alias_truncated(kind):
    """三处消费点:多行称呼进 prompt 前截断为首行,第二行与换行形态不再出现"""
    llm = _CaptureLLM()
    msgs = [Message(role="user", content="今天很累")]
    if kind == "batch":
        await encoder.extract_facts_batch(msgs, llm, user_alias=_DIRTY)
    elif kind == "summarize":
        await encoder.summarize(msgs, llm, user_alias=_DIRTY)
    else:
        await encoder.consolidate_facts(["今天很累"], llm, user_alias=_DIRTY)
    assert "阿君" in llm.prompt        # 首行称呼正常进 prompt
    assert "夫君" not in llm.prompt    # 后续行被截掉
    assert "阿君\n夫君" not in llm.prompt  # 称呼值不再以多行形态出现(对话行首的换行前缀除外)


async def test_encoder_prompt_alias_fallback():
    """空称呼回退默认称呼(对方/他),prompt 不含空称呼占位"""
    llm = _CaptureLLM()
    msgs = [Message(role="user", content="今天很累")]
    await encoder.extract_facts_batch(msgs, llm, user_alias="")
    assert "对方" in llm.prompt and "他" in llm.prompt
