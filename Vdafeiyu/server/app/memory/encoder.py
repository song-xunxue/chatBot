"""
记忆编码管线
summarize(对话摘要) + reflect(反思归纳) + extract_facts(事实抽取带 importance/emotion/category)。
调用 LLMProvider;无 LLM 或调用失败时降级(摘要用启发式,事实抽取返回空)。

日期: 2026-06-27

2026-06-27
变更说明：
  1. M2 从 V1.0 移植编码管线到 V2.0(零业务改动;summarize/reflect/extract_facts + JSON 解析降级)

2026-07-06
变更说明：
  1. B-3 记忆幻觉防护:extract_facts + summarize prompt 加防幻觉铁律
     (只信用户陈述,角色回复里未确认的承诺/虚构不抽,防"椰子鸡变记忆"类幻觉固化)

2026-07-07
变更说明：
  1. 记忆优化阶段2:新增 extract_facts_batch(多轮批量提取,替每轮单条降 LLM 成本,带防幻觉)

2026-11-12
变更说明：
  1. 称呼防御 _alias_label:多行称呼截断取首个非空行——11-03 人设卡 user_alias 被写入三行
     变体列表("君\\n阿君\\n夫君"),多行原样进提取/摘要/巩固 prompt,LLM 粘行产出「君阿君夫君」
     污染 core/long 事实(26 条)并经 rebuild 带入世界书。根修在 PersonaCard 清洗,此处兜底
     非卡片来源的调用(summarize/extract_facts_batch/consolidate_facts 三处消费点)
"""
import logging
import re

from llm.base import LLMProvider, Message

logger = logging.getLogger(__name__)

_VALID_CATEGORIES = ("fact", "preference", "relationship", "event", "personality")


def _alias_label(user_alias: str, fallback: str) -> str:
    """称呼防御(2026-11-12):多行/含换行称呼截断取首个非空行,空则回退 fallback。
    详见头部变更日志——多行称呼原样进 prompt 会让 LLM 粘行输出错误称呼污染记忆"""
    for seg in str(user_alias or "").splitlines():
        seg = seg.strip()
        if seg:
            return seg
    return fallback


async def summarize(messages: list, llm: LLMProvider | None, model: str = "",
                    user_alias: str = "") -> str:
    """把若干轮对话摘要为一句/段(写入 Episodic 层)。
    user_alias(2026-07-07 拟人化):非空时用具体称呼代"用户"。"""
    if not llm:
        return _heuristic_summary(messages)
    label = _alias_label(user_alias, "用户")
    # 2026-11-08 P0-2(摘要覆盖率 25%→100%):去掉 messages[-6:] 硬截——24 条 span 全量入摘要
    # (每条 200 字限长控 token,总量 ~5KB 在 LLM 上下文内;原截断致 75% 对话永远进不了情景记忆)
    dialog = "\n".join(
        f"{label if m.role == 'user' else '角色(我)'}: {str(m.content or '')[:200]}"
        for m in messages)
    prompt = (f"请用一两句中文概括以下对话的关键信息(事实/偏好/事件),只输出概括,不要寒暄。\n"
              f"注意:只概括 {label}(user 一方)明确陈述的事实;角色(我)一方的承诺/虚构/假设若 {label} 未确认,"
              f"不要当成事实写进概括(防幻觉固化进情景记忆):\n" + dialog)
    try:
        resp = await llm.chat([Message(role="user", content=prompt)], model=model)
        return resp.text.strip()
    except Exception as e:
        logger.warning("summarize 调用失败,降级启发式: %s", e)
        return _heuristic_summary(messages)


async def reflect(episodic_summaries: list[str], llm: LLMProvider | None,
                  model: str = "") -> str:
    """把若干条 Episodic 摘要归纳为更高层反思(跨对话规律)"""
    if not llm or not episodic_summaries:
        return ""
    joined = "\n".join(f"- {s}" for s in episodic_summaries)
    prompt = "请根据以下近期对话摘要,提炼一两句关于用户的高层规律/偏好/关系结论:\n" + joined
    try:
        resp = await llm.chat([Message(role="user", content=prompt)], model=model)
        return resp.text.strip()
    except Exception as e:
        logger.warning("reflect 调用失败: %s", e)
        return ""


async def extract_facts(user_text: str, reply_text: str, llm: LLMProvider | None,
                        model: str = "", user_alias: str = "") -> list[dict]:
    """从一轮对话抽取值得长期记住的事实,带 importance/emotion/category。
    user_alias(2026-07-07):角色对用户的称呼,非空时用它代"用户"。
    返回 [{content, importance, emotion, category}, ...];无 LLM 或失败返回空"""
    if not llm:
        return []
    label = (user_alias or "").strip() or "用户"
    prompt = (
        f"你在为【角色本人】整理长期记忆。请以角色第一人称('我'指角色自己)视角,"
        f"从以下对话中抽取角色值得长期记住的认知——关于【{label}】(对方)的特点/偏好/事件、"
        f"角色与{label}的关系、以及角色自身的事(如角色的名字/身份/喜好)。\n"
        "【防幻觉铁律——必须遵守】\n"
        f"1. 只把'{label}说的话'(user 那行)当作事实来源。角色(我)的回复(reply 那行)里提到的事"
        f"——尤其承诺、计划、假设、虚构(例如角色说'下周带你去吃椰子鸡'但{label}从没提过椰子鸡)——"
        f"若{label}没有明确确认,绝对不要抽成记忆:那很可能只是角色随口编的,不是真的事实。\n"
        f"2. 区分谁说的:{label}亲口陈述的偏好/事件才记;角色回复里的话只在{label}本轮或之前确认过时才记。\n"
        f"3. 严格区分'我'(角色)与'{label}'(对方),切勿把角色名字/特征记成{label}的。\n"
        f"content 必须像角色本人回忆心上人那样自然记下——绝不用'用户'这种疏离称呼,用你对TA的称呼;\n"
        f"多记带'我'的关系视角(如'{label}喜欢我''我和{label}是恋人'),客观事实也用角色口吻(如'我叫(角色)')。\n"
        f"{label}: {user_text}\n角色(我): {reply_text}\n"
        "每条记忆还需给出:reason(为什么这条值得长期记,含金量,没有则空串)、"
        "tags(1-3 个简短分类标签,如['喜好','日常'])。\n"
        "严格只输出一个 JSON 数组,每个元素形如 "
        '{"content": str, "importance": 0-1, "emotion": 0-1, '
        '"category": "fact|preference|relationship|event|personality", '
        '"reason": str, "tags": [str]},没有则返回 []。'
    )
    try:
        resp = await llm.chat([Message(role="user", content=prompt)], model=model)
        return _parse_facts(resp.text)
    except Exception as e:
        logger.warning("extract_facts 调用失败: %s", e)
        return []


async def extract_facts_batch(messages: list, llm: LLMProvider | None,
                              model: str = "", user_alias: str = "") -> list[dict]:
    """从最近 N 轮对话批量提取事实(2026-07-07 优化3:替每轮单条 extract_facts,降 LLM 成本)。
    带防幻觉铁律(只信用户陈述,角色虚构承诺不抽)。返回 [{content, importance, emotion, category}]。
    user_alias(2026-07-07 拟人化):角色对用户的称呼,非空时 prompt/示例用它代"用户",
    让抽出的事实用具体称呼(如"主人喜欢动漫"而非"用户喜欢动漫");
    2026-11-03:alias 为空时内容称呼兜底"他"并加称呼铁律(禁「用户」「TA」系统腔——
    实测旧版产出过"用户提示自己一直熬夜"类记忆,世界书条目直搬连带污染)。无 LLM/无消息/失败返回空。"""
    if not llm or not messages:
        return []
    # label 只用于对话行的行前缀;2026-11-03:记录内容里的称呼走 addr——人设卡 user_alias
    # 为空时旧版兜底"用户",LLM 照着 prompt 里的"用户"示例输出了一堆"用户/TA"系统腔记忆
    # (世界书条目直搬记忆原文,连带污染;实测条目含"用户提示自己一直熬夜"等)。现改为
    # 兜底"他"并在称呼铁律里明确禁「用户」「TA」,防复发
    label = _alias_label(user_alias, "对方")
    addr = _alias_label(user_alias, "他")   # 记录内容里对对方的称呼(alias 有值用专属称呼)
    # 格式化多轮对话(span 全量入抽取,每条 200 字限长控 token;user→label,assistant→角色)
    # 2026-11-08 P0-2(review #4):去掉 [-12:] 硬截——P1-8 改真实轮计数后 span 可能超 12 条,
    # 硬截会重演 A2 覆盖率漏洞;窗口大小由调用方(extract_n)决定,编码层不再二次截断
    dialog = "\n".join(
        f"{label if m.role == 'user' else '角色(我)'}: {str(m.content or '')[:200]}"
        for m in messages if getattr(m, "content", "")
    )
    if not dialog.strip():
        return []
    prompt = (
        f"你在为【角色本人】整理长期记忆。以下是角色与{label}最近的若干轮对话。"
        f"请以角色第一人称('我'指角色自己)视角,从中抽取角色值得长期记住的认知"
        f"——关于{label}的特点/偏好/事件、角色与{label}的关系、角色自身的事。\n"
        "【称呼铁律——先读这条】\n"
        f"content 里提到对方一律写「{addr}」,严禁出现「用户」「TA」「对方」这类系统词或含混代词;"
        f"要像角色本人回忆时自然开口那样称呼(如「{addr}最近在赶论文」「我和{addr}聊到很晚」)。\n"
        "【防幻觉铁律——必须遵守】\n"
        f"1. 只把'{label}说的话'(user 那行)当作事实来源。角色(我)的回复里提到的事——尤其承诺、计划、假设、虚构"
        f"(例如角色说'下周带你去吃椰子鸡'但{label}从没提过)——若{label}没有明确确认,绝对不要抽成记忆。\n"
        f"2. {label}亲口陈述的偏好/事件才记;角色回复里的话只在{label}本轮或之前确认过时才记。\n"
        f"3. 严格区分'我'(角色)与'{label}'(对方),切勿把角色名字/特征记成{label}的。\n"
        f"content 必须像角色本人回忆心上人那样自然记下,多记带'我'的关系视角"
        f"(如「{addr}喜欢我」「我和{addr}是恋人」),客观事实也用角色口吻(如'我叫(角色)')。\n\n"
        f"{dialog}\n\n"
        "每条记忆还需给出:reason(为什么这条值得长期记,含金量,没有则空串)、"
        "tags(1-3 个简短分类标签,如['喜好','日常'])。\n"
        "严格只输出一个 JSON 数组,每个元素形如 "
        '{"content": str, "importance": 0-1, "emotion": 0-1, '
        '"category": "fact|preference|relationship|event|personality", '
        '"reason": str, "tags": [str]},没有则返回 []。'
    )
    try:
        resp = await llm.chat([Message(role="user", content=prompt)], model=model)
        return _parse_facts(resp.text)
    except Exception as e:
        logger.warning("extract_facts_batch 调用失败: %s", e)
        return []


def _parse_facts(text: str) -> list[dict]:
    """从 LLM 输出解析 JSON 事实数组(首个数组,容忍前后多余文本/嵌套);每元素做结构校验。
    数组提取收口于 llm.json_extract。2026-08-13 加 reason/tags(记忆三要素)。"""
    from llm.json_extract import extract_json_array
    arr = extract_json_array(text)
    if not arr:
        return []
    facts = []
    for f in arr:
        if not isinstance(f, dict) or not f.get("content"):
            continue
        cat = f.get("category", "fact")
        # tags 容错:list/缺失/非list;上限 5 个防滥用
        raw_tags = f.get("tags", [])
        if not isinstance(raw_tags, list):
            raw_tags = []
        tags = [str(t).strip() for t in raw_tags if str(t).strip()][:5]
        facts.append({
            "content": str(f["content"]),
            "importance": _clamp(float(f.get("importance", 0.5))),
            "emotion": _clamp(float(f.get("emotion", 0.0))),
            "category": cat if cat in _VALID_CATEGORIES else "fact",
            "reason": str(f.get("reason", "")).strip(),
            "tags": tags,
        })
    return facts


async def consolidate_facts(episodic_summaries: list[str], llm: LLMProvider | None,
                            model: str = "", user_alias: str = "") -> list[dict]:
    """睡眠巩固(M4,借鉴 angel_memory):从情景记忆摘要提炼长期事实。
    user_alias(2026-07-07):角色对用户的称呼,非空时用它代"用户"。
    返回 [{content, importance, emotion, category}, ...];无 LLM 或失败返回空。"""
    if not llm or not episodic_summaries:
        return []
    label = _alias_label(user_alias, "用户")
    joined = "\n".join(f"- {s}" for s in episodic_summaries[-20:])   # 最近 20 条摘要,控 token
    prompt = (
        f"你在为【角色本人】整理长期记忆。以下是角色与{label}若干段对话的情景摘要。"
        f"请以角色第一人称('我'指角色自己)视角,从中提炼角色值得长期记住的认知——"
        f"关于{label}的特点/偏好、角色与{label}的关系、角色自身的事。\n"
        f"关键:严格区分'我'(角色)与'{label}'(对方),切勿把角色名字/特征记成{label}的。"
        f"content 用角色口吻(如'我叫(角色)''{label}喜欢动漫')。\n" + joined +
        "\n每条记忆还需给出:reason(为什么这条值得长期记,含金量,没有则空串)、"
        "tags(1-3 个简短分类标签,如['喜好','日常'])。\n"
        "严格只输出一个 JSON 数组,每个元素形如 "
        '{"content": str, "importance": 0-1, "emotion": 0-1, '
        '"category": "fact|preference|relationship|event|personality", '
        '"reason": str, "tags": [str]},没有则返回 []。'
    )
    try:
        resp = await llm.chat([Message(role="user", content=prompt)], model=model)
        return _parse_facts(resp.text)
    except Exception as e:
        logger.warning("consolidate_facts 调用失败: %s", e)
        return []


def _clamp(x: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return max(lo, min(hi, x))


def _heuristic_summary(messages: list) -> str:
    """无 LLM 时的降级摘要:拼接最近几条用户消息"""
    user_msgs = [m.content for m in messages if m.role == "user"][-3:]
    return "用户提到:" + ";".join(user_msgs) if user_msgs else ""
