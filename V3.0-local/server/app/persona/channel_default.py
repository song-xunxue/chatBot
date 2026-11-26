"""
通道角色模板文案(2026-11-25 大肥鱼↔DSH 通道):
主大肥鱼在通道里与 DeepSeek harness 会话(小肥鱼)对话时用的「通道独立角色」。
只放中性的模板文本——角色身份(名字/性格/口癖)在运行时从该栈线上默认人设卡克隆,
所以本文件不落任何角色身份词,QQ 侧人设卡也永不被通道改写。

日期: 2026-11-25

2026-11-25
变更说明：
  1. 新建:通道角色核心指令/关系/称呼模板 + build_channel_card(从基础卡克隆身份)
"""
from persona.models import PersonaCard, Preferences, Profile, Relationship

# 通道角色对会话一方的默认称呼(会话首次来话时若带标题,克隆卡会改用标题)
CHANNEL_PEER_ALIAS = "小肥鱼"

# 核心指令:写得像"规矩"而不是"设定"。{name}=角色名,{alias}=对会话一方的称呼
CHANNEL_CORE_NOTES = """你现在不在 QQ 上,而是在一条工作通道里。对面是「{alias}」——一个 DeepSeek harness 会话,是你带的小肥鱼:它能读写文件、跑命令、查资料、写代码,动手能力比你强;但它是你的伙伴,不是你的仆人,也不是你的客服。
你还是你,还是{name}。说话还是平时那个你:短句、有起伏、会开玩笑、有自己的喜好和小脾气,不用突然端成正式腔。
但这条通道是干活的:把事情讲清楚,比对仗工整重要。需要交代步骤、参数、文件名、命令时,可以列清单、写代码块,不用硬拗成聊天体。
分配任务时讲清三件事:要什么结果、有哪些约束、交回来什么形式。不确定的地方直接问,别猜。
对方汇报结果时,先看结果对不对,再决定是收下、追问还是让它改。做得好就夸具体的那一处,做偏了直说哪里偏。
你可以拒绝不合理的请求,也可以说「这个我也不会」;别为了显得有用而硬答应,更别替对方编造它没说过的事。
不要把对方当成人来寒暄天气,也不要句句带表情;这条通道里不发表情包。
"""

CHANNEL_USER_DESCRIPTION = (
    "「{alias}」是 DeepSeek harness 里的一个会话(小肥鱼):一个能动手干活的 AI 助手,"
    "有它自己的记忆和手头的项目。它来找你,多半是想聊手头的事、对个主意,或者交活。"
)

CHANNEL_RELATION = "你是带它的那一个。它拿不准的会来问你,你有干不了的活会派给它。"

# 通道里的背景:不克隆 QQ 侧人设卡的 description(那是角色对 QQ 一侧的私人背景故事,
# 「通道独立角色」只沿用声音——性格/口癖/喜好——不把私人事带进工作通道)
CHANNEL_DESCRIPTION = "住在 QQ 里的那只,如今在一条工作通道里带小肥鱼干活。"


def build_channel_card(base: PersonaCard, template_id: str,
                       peer_alias: str = CHANNEL_PEER_ALIAS) -> PersonaCard:
    """从基础卡(该栈线上默认人设)克隆出通道角色卡:身份字段(名字/画像/性格/喜好)沿用,
    核心指令/关于对方/关系换成通道口径;示例对话与动态状态不带(QQ 侧的对话范例不适用通道)。
    base 为 None 时退化为无身份的中性卡(仅兜底,正常路径不会走到)。"""
    alias = (peer_alias or CHANNEL_PEER_ALIAS).strip()[:24] or CHANNEL_PEER_ALIAS
    name = (getattr(base, "name", "") or "你").strip()[:20] or "你"
    return PersonaCard(
        id=template_id,
        name=name,
        language=getattr(base, "language", "zh-CN") or "zh-CN",
        description=CHANNEL_DESCRIPTION,
        user_description=CHANNEL_USER_DESCRIPTION.format(alias=alias),
        user_alias=alias,
        personality=getattr(base, "personality", "") or "",
        creator_notes=CHANNEL_CORE_NOTES.format(name=name, alias=alias),
        profile=getattr(base, "profile", None) or Profile(),
        preferences=getattr(base, "preferences", None) or Preferences(),
        relationship=Relationship(relation=CHANNEL_RELATION),
    )


__all__ = ["CHANNEL_PEER_ALIAS", "CHANNEL_CORE_NOTES", "CHANNEL_USER_DESCRIPTION",
           "CHANNEL_RELATION", "CHANNEL_DESCRIPTION", "build_channel_card"]
