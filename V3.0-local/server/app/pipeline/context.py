"""
消息处理管道上下文 MessageContext
贯穿管道各阶段,承载用户消息、对话历史、人设 prompt、LLM 配置、mood、产出回复等共享状态。

日期: 2026-06-27

2026-06-27
变更说明：
  1. M2 从 V1.0 移植 MessageContext 到 V2.0;新增 mood_value 字段(stage_mood 填充)

2026-06-28
变更说明：
  1. M3 新增 reply_mid 字段(stage_save 填 ai 消息 mid,stage_score 评分定位用)

2026-07-07
变更说明：
  1. 记忆优化阶段2:新增 last_score 字段。2026-12-31 起记忆只接受独立的逐条归因。
  2. continuous_send 插件:新增 qq_msg_id(webhook 填)+ reply_sent(插件分段发后置 True,webhook 跳过默认单条下发)

2026-10-26
变更说明：
  1. 世界书注入:新增 worldbook_sections 字段({position: 文本},MEMORY_MODE=worldbook 时
     worldbook_runtime.inject 填充;legacy 恒空 dict,stage_build_messages 行为不变)

2026-11-26
变更说明：
  1. 双栈同步:worldbook_sections 字段两栈都带(本文件逐字一致)——由栈专属扩展登记的注入
     策略填充(memory/hooks);没有该扩展的栈恒空 dict,stage_build_messages 输出逐字不变
"""
from dataclasses import dataclass, field
from uuid import uuid4

from core.config import settings
from llm.base import Message
from pipeline.delivery import DeliveryPlan, DeliveryResult


@dataclass
class MessageContext:
    """管道上下文:各阶段读写共享"""
    object_id: str                                      # 聊天对象 ID(QQ 私聊场景 = user_openid)
    user_text: str = ""                                 # 用户本次消息文本
    history: list[Message] = field(default_factory=list)  # 对话历史(load_history 填充)
    system_prompt: str = ""                             # 人设 system prompt(persona_inject 填充)
    provider_name: str = ""                             # 空→兜底 settings.chat_provider(post_init 解析)
    model: str = ""                                     # 模型名(空则用 provider 默认模型)
    # 产出
    reply_text: str = ""                                # 最终回复文本(llm_stream 累积填充)
    reply_mid: str = ""                                 # ai 回复消息 mid(stage_save 填,stage_score 评分定位)
    # 人设/记忆
    user_id: str = ""                                   # 单人场景与 object_id 同
    persona_id: str = ""                                # 空则按 object_id 解析默认人设
    persona_card: object = None                         # PersonaCard,人设注入阶段填充
    memory_block: str = ""                              # 记忆协调器 render 输出,拼进 system_prompt 尾部
    recall_result: object = None                        # RecallResult,记忆检索阶段填充
    memory_meta: dict = field(default_factory=dict)     # hit_mids 等,供 save/编码使用
    # 世界书注入(2026-10-26,MEMORY_MODE=worldbook 时由 worldbook 注入策略填充——栈专属扩展,
    # 无该扩展的栈恒空 dict):{position: 文本},stage_build_messages 按锚点插 system prompt
    worldbook_sections: dict = field(default_factory=dict)
    turn_index: int = 0
    memory_span: list[Message] | None = None             # 后台编码只用本轮及之前的消息
    created_ts: int = 0                                 # 消息时间戳(webhook 注入)
    # mood(stage_mood_inject 填充)
    mood_value: float = 0.5                             # 当前 mood 值[0,1],0.5 中性
    last_score: float = -1.0                            # 兼容原评分展示，未评分为 -1
    memory_evidence: dict[str, str] = field(default_factory=dict, repr=False)  # 本轮注入正文，仅供同源评审
    memory_votes: dict[str, int] = field(default_factory=dict)                 # 逐条贡献，缺失时不更新
    qq_msg_id: str = ""                                 # QQ 被动回复 msg_id(webhook 填,continuous_send 插件分段发送用;2026-07-07)
    reply_sent: bool = False                            # DSH 预置以屏蔽 QQ，QQ 有确认后才置位
    turn_id: str = field(default_factory=lambda: uuid4().hex)
    deliver_qq: bool = False                            # 即使入站缺 msg_id，OneBot 仍可发送
    delivery_plan: DeliveryPlan = field(default_factory=DeliveryPlan)
    delivery: DeliveryResult | None = None
    # 富内容/插件协调
    rich: dict = field(default_factory=dict)            # 富内容收集(M6 多模态插件写入)
    plugin_meta: dict = field(default_factory=dict)     # 插件/stage 间协调状态(mood label/kaomoji 等)

    def __post_init__(self):
        # provider_name 留空时走统一 resolver(chat 任务→chat_provider;与 score/reverse_infer/memory 同源)
        if not self.provider_name:
            from llm.resolver import resolve_provider_name
            self.provider_name = resolve_provider_name("chat")
