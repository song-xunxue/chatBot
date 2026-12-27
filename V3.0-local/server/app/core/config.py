"""
服务端配置加载
基于 pydantic-settings 从项目根 .env 读取配置。

V2.0 重点是 QQ 官方机器人(Webhook)接入,凭证只需 2 个:
  - QQ AppID:机器人 ID
  - QQ AppSecret:既换 access_token(调 QQ REST 发消息),又作 Webhook 回调 Ed25519 验签密钥派生源
    (QQ 文档术语「Bot Secret」即此字段;OpenClaw/AstrBot/阿里云接入均只需 2 凭证佐证,用户后台确认无独立 Bot Secret)

日期: 2026-06-25

2026-06-25
变更说明：
  1. M1 创建配置模块:服务端/Redis/QQ 凭证(AppID+AppSecret)统一从项目根 .env 加载
  2. 凭证从「AppSecret+BotSecret 双凭证」修正为「单 AppSecret」(用户后台确认无独立 Bot Secret)

2026-06-27
变更说明：
  1. M2 扩展:搬入 V1.0 的 LLM Providers / 人设 / 四级记忆 / 插件 配置字段(copy 核心模块用)
  2. M2 新增:心情系统参数(docs/03 §4) + 聊天记录 block 参数(docs/02 §6/§7),均为 V2.0 原创
  3. 多模态(TTS/ASR/图像生成/Vision)留 M6,本里程碑不声明

2026-06-30
变更说明：
  1. M7 新增 mood_history_keep(mood 历史曲线保留条数,面板实时监控页用)、
     cors_origins(Web 面板 CORS 允许 origin,逗号分隔,空则用默认 dev origin)

2026-06-30
变更说明：
  1. M8 新增 takeover_pending_ttl_sec(代答 pending 保留秒,默认 86400)、
     takeover_batch_max(批量代答/录入上限)、takeover_queue_orphan_scan_limit(孤儿 pid 扫描上限)

2026-08-04
变更说明：
  1. 新增 log_level(根 logger 级别,默认 INFO;.env 设 LOG_LEVEL=DEBUG 排障免改代码)
     配合 core/logging_config.setup_logging 修应用 logging 盲区(业务 INFO 原被默认配置丢弃)

2026-08-04 #2
变更说明：
  1. M-tts 新增 TTS 语音合成配置(tts_enable/voice/speed/gain/emotion/send_text_also/provider/model)

2026-08-08
变更说明：
  1. 加 GPT-SoVITS(GAG/api_v2 本地服务)作为主力 TTS provider:api_base/gpt_model/sovits_model/ref_audio/prompt_text

2026-10-25
变更说明：
  1. 新增 local_llm_disable_think(默认 True):真正关闭 Qwen3 思考模式——优先 Ollama 原生
     /api/chat(think:false),失败回退 OpenAI 兼容路径 + 末条 user 消息注入 " /no_think"

2026-10-26
变更说明：
  1. 世界书式记忆(docs/09):新增 memory_mode(legacy|worldbook,默认 legacy 行为不变)、
     worldbook_budget(2000)/worldbook_max_entries(12)/worldbook_recall_topup(3)

2026-11-12
变更说明：
  1. memory_embedding_provider 默认 glm→空:GLM key 随 vision 切 DeepSeek 从 .env 移除后,
     代码默认仍是 glm,每次记忆检索刷「glm_api_key 未配置,降级纯 BM25」告警(向量召回实际
     早已降级,行为不变只清告警);要恢复向量召回显式配 provider+key
"""
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

# 项目根目录(本文件位于 server/app/core/,向上三级到项目根 V2.0/)
PROJECT_ROOT = Path(__file__).resolve().parents[3]


class Settings(BaseSettings):
    """服务端配置:字段名小写,自动映射 .env 中的大写键;extra=ignore 忽略未声明键"""

    model_config = SettingsConfigDict(
        env_file=str(PROJECT_ROOT / ".env"),  # 从项目根 .env 读取
        env_file_encoding="utf-8",
        extra="ignore",  # 忽略 .env 中未声明的键
    )

    # 1.服务端
    server_host: str = "0.0.0.0"
    server_port: int = 8000
    access_token: str = ""  # 单人场景访问令牌(Web 面板 REST 鉴权,M7 用)
    cors_origins: str = ""  # Web 面板 CORS 允许的 origin(逗号分隔;空则用默认 dev origin localhost:5173)

    # 2.Redis(云端 Docker)
    redis_url: str = "redis://redis:6379/0"
    redis_password: str = ""

    # 3.QQ 号(OneBot/NapCat)接入配置(V3.0 纯 QQ 号项目,2026-08-17 精简:官方机器人栈已删,
    #    官方机器人方向的演进在 V2.0 项目独立进行;通用优化双向复用)
    onebot_ws_token: str = Field(default="", validation_alias="ONEBOT_WS_TOKEN")  # 反向WS鉴权(NapCat query access_token / Bearer 头;空=拒连 fail-closed)
    onebot_self_id: str = Field(default="", validation_alias="ONEBOT_SELF_ID")  # 接管对话的 QQ 号(其他连入号事件忽略+不占出站)
    onebot_call_timeout: float = 5.0  # OneBot Action 响应等待秒数(超时软降级)
    # 后台维护循环(mood 衰减/记忆遗忘):V3.0 独立 Redis 后自跑(数据隔离改造后默认开)
    background_maintenance_enable: bool = Field(default=True, validation_alias="BACKGROUND_MAINTENANCE")

    # 4.LLM Providers(M2 copy V1.0 llm 模块用;key 缺失时 provider 不注册,pipeline 降级)
    glm_api_key: str = ""
    deepseek_api_key: str = ""
    siliconflow_api_key: str = ""
    chat_provider: str = "glm"  # 默认聊天 provider(MessageContext 兜底;GLM 限流时 .env 设 CHAT_PROVIDER=deepseek 切换,免改代码)
    # 本地模型(2026-09-12 前置工作 A1):OpenAI 兼容端点(Ollama/vLLM),经 frp 隧道访问;
    # CHAT_PROVIDER=local 即切聊天(评分/反推等裁判任务留云端);api_key 占位非空(Ollama 忽略鉴权)
    local_llm_api_base: str = ""   # 空=未启用;云部署填 http://host.docker.internal:11434/v1(frp 隧道)
    local_llm_api_key: str = "ollama"
    local_llm_model: str = "qwen3:8b"
    # 关闭 Qwen3 思考模式(2026-10-25):Ollama 的 OpenAI 兼容端点忽略 payload 里的 think 字段,
    # qwen3 默认思考、max_tokens 小时 token 全花在 <think> 段致 content 为空。
    # 开=True(默认):优先走 Ollama 原生 /api/chat(真正生效的 think:false),
    # 原生端点不可用(如 vLLM)时回退 OpenAI 兼容路径并在末条 user 消息注入 " /no_think" 软关思考;
    # 关=False:纯 OpenAI 兼容路径(思考开,出口 _strip_think 兜底剥除)
    local_llm_disable_think: bool = True

    # 5.人设系统(M2 copy V1.0 persona 模块用)
    persona_active_id: str = "default"  # 未绑定对象时使用的默认人设 id
    persona_dir: str = "server/data/persona"  # 人设 JSON 文件双写目录(相对项目根 V2.0/)

    # 6.四级记忆系统(M2 copy V1.0 memory 模块用)
    memory_enabled: bool = True  # 总开关,False 时降级为无记忆
    memory_working_window: int = 20  # 工作记忆滑窗轮数(get_history 二次裁剪)
    memory_episodic_enable: bool = True
    memory_episodic_summarize_threshold: int = 12  # 每 N 轮触发一次 Episodic 摘要
    memory_episodic_reflect_interval: int = 5  # 每 N 次摘要触发一次反思
    memory_longterm_enable: bool = True
    memory_longterm_max_facts: int = 200  # 长期记忆条目上限,超出触发遗忘淘汰
    memory_longterm_extract_threshold: int = 6  # 每 N 轮批量提取长期事实(2026-07-07 优化3,替每轮单条降成本;0=禁用)
    memory_retrieve_topk: int = 5  # 检索召回 top-K
    memory_summary_provider: str = ""  # 编码用 LLM provider,空则用对话同款
    memory_summary_model: str = ""  # 编码用模型,空则用 provider 默认
    # 遗忘评分权重与阈值(沿用 V1.0 forgetting.py)
    memory_forget_w_importance: float = 0.4
    memory_forget_w_recency: float = 0.3
    memory_forget_w_access: float = 0.15
    memory_forget_w_emotion: float = 0.15
    memory_forget_threshold: float = 0.3
    memory_forget_halflife_hours: float = 72.0
    # 2026-08-13 useful_score 用进废退(三档衰减闭环)
    memory_useful_score_delta: float = 0.1        # 评分驱动增减步长(本轮>=85 +δ / <60 -δ)
    # 2026-11-08 P0-4(A4 解耦):默认改 0.5——importance(写时显著度)与 useful_score(RL 实证效用)
    #    是两种语义,旧默认让 importance>=0.8 的记忆出生即 T2 永不衰减(衰减体系被初始值主导)
    memory_useful_score_init: str = "0.5"  # 新记忆 useful_score 初始(0.5|importance;推荐 0.5)
    memory_max_core: int = 20              # core 层上限(P0-3:超出淘汰最旧非 locked,防记忆鬼影单调膨胀)
    memory_tier0_threshold: float = 0.3           # 自动档:useful_score<此→T0(自然衰减);T1 跌破此值也忘
    memory_tier1_threshold: float = 0.7           # 自动档:useful_score>=此→T2(永不衰减)
    memory_forget_loop_interval_hours: float = 6.0  # forget_tick 后台循环周期(小时)
    # M4 记忆融合增强(借鉴 angel_memory:BM25 检索 / 加权随机召回 / 睡眠巩固)
    memory_retriever: str = "bm25"  # 检索器:bm25(BM25 评分)/ keyword(交集计数)
    memory_weighted_sample: bool = True  # 加权随机召回(避确定性偏见,angel_memory 借鉴)
    memory_consolidate_enable: bool = True  # 睡眠巩固:episodic 摘要→long-term fact + 冗余清理
    memory_consolidate_importance: float = 0.6  # 巩固提炼 fact 的最低 importance(低于则丢弃)
    memory_episodic_keep: int = 20  # episodic 保留条数(超则清理最旧,睡眠巩固触发)
    # 向量语义检索(2026-07-07 记忆优化阶段1:激活向量检索,BM25+向量 RRF 融合)
    memory_embedding_provider: str = ""  # embedding provider(glm/空=禁用,降级纯 BM25);
    # 2026-11-12 默认 glm→空:GLM key 随 vision 切 DeepSeek 已从 .env 移除,默认 glm 致
    # 每次检索刷「glm_api_key 未配置」告警;要恢复向量召回显式配 provider+key(如后续接 Ollama)
    memory_embedding_model: str = "embedding-3"  # GLM embedding-3(2048 维)
    memory_embedding_sim_threshold: float = 0.85  # 语义去重 cosine 阈值(>= 视为重复,替 Jaccard)
    # 世界书式记忆(docs/09,2026-10-26):legacy=现行全量摘要注入(默认,验收后再切) /
    # worldbook=按命中注入+按预算裁剪(stage_memory_retrieve 分支,见 memory/worldbook*.py)
    memory_mode: str = "legacy"
    worldbook_budget: int = 2000         # 每轮注入 token 预算(超限裁剪,always 永不裁)
    worldbook_max_entries: int = 12      # 每轮最多注入条数(硬顶,always 优先占位)
    worldbook_recall_topup: int = 3      # memory 来源候选不足时向量兜底补的条数

    # 7.插件系统(M2 copy V1.0 plugins 基础设施用;M2 不加载业务插件,只保证 EventBus/钩子链路通)
    plugin_enabled: bool = True  # 插件系统总开关,False 时降级(不初始化、不触发任何钩子)
    plugin_dir: str = "server/app/plugins"  # 插件根目录(相对项目根);_ 前缀子目录不被自动加载
    plugin_auto_discover: bool = True  # 启动时自动扫描+加载插件目录(M2 阶段目录内无业务插件)
    plugin_tick_interval: float = 60.0  # on_tick 调度间隔(秒),驱动 mood 衰减/时间/主动消息

    # 8.心情系统(M2 新增,docs/03 §4;从 V1.0 mood_dynamic 融入架构,不再作独立插件)
    mood_step: float = 0.1  # 对话情感关键词触发的 mood ±step
    mood_decay: float = 0.05  # on_tick 向中性回归的衰减幅度
    mood_neutral: float = 0.5  # 中性 mood 值(衰减回归目标)
    mood_kaomoji_prob: float = 0.3  # QQ 回复末尾附颜文字的概率(0-1,docs/03 §7.2)
    mood_history_keep: int = 100  # mood 历史曲线保留条数(M7 面板实时监控页,set_mood 写时 LTRIM)

    # 9.聊天记录 block 结构(M2 新增,docs/02 §6/§7/§10)
    block_silence_min: int = 10  # 静默分组阈值(分钟):超时关闭旧 block 开新 block
    input_debounce_sec: float = 2.0  # 连发防抖窗口(秒):用户连发在此窗口合并为一次 LLM 调用
    chat_history_max_blocks: int = 2  # get_history 取最近 N 个 block 拼 LLM 上下文
    chat_history_max_messages: int = 20  # get_history 二次裁剪的最大消息条数

    # 10.评分系统(M3 新增,docs/01 §4 / docs/02 §5 score 四元组 / docs/03 §5 评分补偿)
    score_enabled: bool = True  # 自动评分总开关:每条 ai 回复发用户后自动 LLM 评分
    score_provider: str = ""  # 评分用 LLM provider,空则用对话同款(默认 glm)
    score_model: str = ""  # 评分用模型,空则用 provider 默认模型
    score_positive_threshold: int = 85  # 正样本阈值:score>=此值归类 positive(驱动反推正样本)
    score_negative_threshold: int = 60  # 负样本阈值:score<此值归类 negative(驱动反推负样本)
    score_health_window: int = 20  # 人设健康度统计窗口:近 N 条 ai/proxy 消息求均分(docs/01 §4)
    score_sample_keep: int = 20  # 每类(正/负)评分样本最多留存条数(防 List 无限增长)
    # 11.反推人设(M3 新增,docs/01 §4 驱动反推 / docs/02 §5.1):评分样本 → 人设字段提炼合并
    reverse_infer_enabled: bool = True  # 反推总开关
    reverse_infer_provider: str = "glm"  # 反推专用 provider(与聊天解耦,无 key 降级空 diff)
    reverse_infer_mode: str = "fill_empty"  # 合并模式:fill_empty(只填空)/ overwrite(覆盖查漂移)
    reverse_infer_max_fields: int = 6  # 单次反推最多改写字段数(整体接受,不拆散语义)
    # 12.MCP / 工具循环(M5,docs/01 §6):tool-loop + 自研工具 + MCP client
    tool_loop_enable: bool = True  # tool-loop 总开关:有注册工具时 LLM 可 function calling 调工具
    tool_loop_max_iterations: int = 5  # tool-loop 最大循环轮数(防死循环)
    web_search_enable: bool = True  # DuckDuckGo 联网兜底工具开关(docs/01 §6 联网兜底)
    mcp_enable: bool = True  # MCP client 总开关(连外部 MCP server)
    mcp_servers: str = ""  # MCP server 列表 JSON([{name,transport:stdio|sse,command,args|url}]),空则不连
    # 13.插件兼容(M6,docs/01 §8 / docs/04 §8):.star 兼容层 + V1.0 原生插件收敛
    star_enable: bool = True  # .star 兼容层总开关(加载 AstrBot 风格 .star 插件)
    star_dir: str = "server/data/star_plugins"  # .star 插件目录(相对项目根,放 *.py)

    # 14.对话控制(2026-09-13 队列删减重构):AI 静默开关 + 手动静默期 + 录入截断
    takeover_batch_max: int = 20  # 批量录入条数上限(roleplay 连发截断沿用,防滥用)
    takeover_manual_silence_min: int = 10  # 手动回复后 AI 静默分钟数(自动模式下;0=禁用)

    # 15.多模态-图像理解(M-vision,2026-07-01):QQ 收图 → GLM vision 解析成文本 → 进 pipeline
    multimodal_vision_enable: bool = True   # 图像理解总开关:收图消息时尝试解析;关则图片消息忽略/纯文本
    multimodal_vision_provider: str = "glm"  # 图像理解 provider(glm 用 glm-4v;stub 占位;无 key 自动降级 stub)
    glm_vision_model: str = "glm-4v-flash"   # GLM 视觉模型(free 轻量;可改 glm-4v / glm-4v-plus)
    deepseek_vision_model: str = "deepseek-chat"  # DeepSeek 视觉模型(deepseek-chat 实测支持图像输入,2026-11-12)
    multimodal_vision_prompt: str = "请用中文简洁描述这张图片的内容(用于对话上下文)。"  # 视觉解析提示词

    # 16.日志(2026-08-04;2026-11-10 增强落盘):应用 logging 级别+滚动落盘+ERROR 归档,
    #    配合 core/logging_config.setup_logging
    log_level: str = "INFO"  # 根 logger 级别(INFO/DEBUG/WARNING;.env LOG_LEVEL 覆盖;排障用 DEBUG)
    log_dir: str = ""  # 日志目录(空=栈根 logs/;.env LOG_DIR 覆盖;server.log 与 error.log 都写这里)
    log_file_max_bytes: int = 10 * 1024 * 1024  # server.log/error.log 单文件滚动阈值(默认 10MB)
    log_file_backups: int = 5  # 滚动备份数(server.log.1~N / error.log.1~N,超出最旧删除)

    # 17.TTS 语音合成(M-tts):QQ 语音条。provider 可选 siliconflow(CosyVoice2,已弃用)/gptsovits(GAG/api_v2 主力)/stub
    #    用户面板开关/音色/语速/gain 在 plugins/tts_reply/plugin.yaml config_schema
    tts_provider: str = "siliconflow"  # TTS provider(siliconflow/gptsovits/stub;切 gptsovits 用本地 GPT-SoVITS)
    tts_model: str = "FunAudioLLM/CosyVoice2-0.5B"  # CosyVoice2 模型(siliconflow 用;gptsovits 忽略)
    tts_emotion_provider: str = ""  # 情感推导 LLM provider(空=用 chat_provider;gptsovits 首版单音色不用)
    # GPT-SoVITS(GAG/api_v2 本地服务,M-tts 2026-08-08 主力 TTS)
    gptsovits_api_base: str = "http://127.0.0.1:9880"  # api_v2 地址(本地直连;云部署改穿透地址)
    gptsovits_gpt_model: str = ""       # GPT 权重(.ckpt;相对 GPT-SoVITS 根 或 绝对路径)
    gptsovits_sovits_model: str = ""    # SoVITS 权重(.pth)
    gptsovits_ref_audio: str = ""       # 参考音频绝对路径(GPT-SoVITS 服务端机器可访问)
    gptsovits_prompt_text: str = ""     # 参考音频对应文本(逐字准确,质量关键)

    # 17.1 BreezeBlue 云端 TTS(2026-11-03 用户接入,key 走 .env 不入库):
    #    POST {api_base}/text-to-speech/{voice_id},header xi-api-key,返回 mp3 二进制。
    #    音色在 BreezeBlue 控制台设计保存(Voice ID),本端只透传;护栏=超长截断+每日次数。
    breezeblue_api_base: str = "https://api.breeze.blue/v1"
    breezeblue_api_key: str = ""        # xi-api-key(空=provider 不可用,降级 stub)
    breezeblue_voice_id: str = ""       # 控制台设计的 Voice ID(如 voc_xxxx)
    breezeblue_max_chars: int = 200     # 单次合成文本截断长度(控费用)
    breezeblue_daily_limit: int = 40    # 每日合成次数上限(Free 套餐 400 credits≈40 条 50 字)
    breezeblue_tail_silence: float = 1.2  # 语音尾部补静音秒数(结尾余韵,0=关;0.5 不够,2026-11-08 用户反馈"结尾还是太快")

    # 17.2 文生图(2026-11-24 能力工具化第二批·方案一):SiliconFlow Kolors,复用
    #    SILICONFLOW_API_KEY(零新增账务,Kolors 免费额度);护栏=单次截断+每日次数。
    #    供 generate_image 工具(tool-loop)与 REST /media/image 共用。
    image_gen_enable: bool = True       # 生图工具注册总开关(无 key 时工具自然降级提示)
    image_gen_provider: str = "auto"    # 生图 provider(auto=有硅基 key 走 siliconflow,否则免费 pollinations;/显式 siliconflow 无 key 降级 stub/显式 pollinations)
    image_gen_model: str = "Kwai-Kolors/Kolors"  # SiliconFlow 文生图模型
    image_gen_size: str = "1024x1024"   # 生成尺寸(Kolors 支持 1024x1024/768x512 等)
    image_gen_max_chars: int = 200      # 单次 prompt 截断长度
    image_gen_daily_limit: int = 20     # 每对象每日生图次数上限(redis 计数;0=不限)

    # 17.3 歌声合成 SVS(2026-11-24 方案一):ACE-Step 本地推理服务(用户单独部署),
    #    8GB 显存属边际配置——默认关,部署实测后再开(sing_enable=true);未开时 SingTool
    #    不注册,已注册形态下 provider 失败自动降级 TTS 念白(不假装唱歌)。
    sing_enable: bool = False           # 唱歌工具注册总开关(默认关:ACE-Step 未部署)
    sing_provider: str = "acestep"      # 歌声 provider(acestep/stub)
    sing_api_base: str = "http://127.0.0.1:9873"  # ACE-Step 服务地址(部署时定)
    sing_model: str = "ACE-Step-v1-3.5B"          # 模型名(透传部署侧)
    sing_daily_limit: int = 10          # 每对象每日唱歌次数上限(0=不限)

    # 19.大肥鱼↔DSH 通道(2026-11-25):主大肥鱼与 DeepSeek harness 会话(小肥鱼)双向通信。
    #    链路:DSH 插件(dsh-feiyu-channel) ──stdio MCP──> scripts/feiyu_channel_mcp.py ──HTTP──> REST /channel/*;
    #    反向(大肥鱼→小肥鱼):harness_* 工具 → 本服务 → DSH 插件的 HTTP 路由(端口每次启动会变,由插件经 MCP 上报)。
    channel_enable: bool = True         # 通道总开关(REST + 大肥鱼侧 harness_* 工具注册)
    channel_persona_template_id: str = "channel_template"  # 通道角色模板卡 id(每个小肥鱼会话克隆一张独立卡)
    channel_token: str = ""             # DSH 上报专用，须与面板令牌不同
    channel_allowed_qq: str = ""        # 可调用只读通道工具的 QQ 对象编号，逗号分隔。空列表拒绝全部
    channel_allow_write: bool = False   # 仅管理端可授权写派发。QQ 模型永远只能发只读任务
    channel_dsh_endpoint: str = ""      # 兼容旧配置。静态地址不能代替带认证的实时上报
    channel_heartbeat_ttl: int = Field(default=180, ge=1, le=86400)  # 上报有效期，秒
    channel_task_timeout: int = Field(default=1800, ge=1, le=604800)  # 后台回执期限，超时可补报
    channel_owner_qq: str = ""          # 任务结果推送的 QQ 号(空=不推送;须为纯数字)
    channel_dispatch_wait_default: int = Field(default=180, ge=1, le=900)  # 等小肥鱼当面回话的默认秒数(harness_send)
    channel_inbound_max_chars: int = 2000     # 小肥鱼单条消息入站上限(字符)
    channel_peer_memory_max_chars: int = 4000  # 小肥鱼上报的记忆摘要上限(字符)

    # 18.NapCat 掉线监控(2026-09-15):09-08~15 QQ 登录态失效静默丢 8 天数据的教训。
    #    两级信号:①反向WS连接态 ②QQ 登录态(NapCat WebUI 探测;WS 活着但 QQ 离线
    #    = 事故形态,隧道在消息不到,最隐蔽)。状态供面板横幅轮询(/system/napcat-status)。
    napcat_watch_enabled: bool = True   # 总开关:周期探活 + 状态记录(关=纯被动,无告警)
    napcat_watch_interval_sec: int = 300  # 探活周期(秒;默认 5min,面板横幅 60s 轮询读缓存)
    napcat_webui_base: str = ""         # NapCat WebUI 地址(如 http://host.docker.internal:6080)
    napcat_webui_token: str = ""        # WebUI token(空=跳过 QQ 登录态探测,仅监控 WS 连接态)

    # 18.1 NapCat 断线自愈(2026-11-01):大肥鱼 10-27 17:52 WS 断线静默 5 天的教训——QQ 进程
    #    活着但 NapCat WS 客户端死亡,外部看护门控误判"待扫码"不动作。server 侧按断线时长
    #    主动治愈:跑自愈脚本(优雅关 QQ→绝不强杀守登录态→幂等启动器拉起→快速登录重连)。
    napcat_heal_enable: bool = True     # 自愈总开关(仅 WS 断线形态;QQ 登录态失效须扫码不归它管)
    napcat_heal_first_delay_sec: int = 300   # 断线持续多久后首次自愈(秒;给 NapCat 自身重连留窗口)
    napcat_heal_retry_interval_sec: int = 600  # 相邻两次自愈尝试的最小间隔(秒,退避防打桩)
    napcat_heal_max_attempts: int = 3   # 单个离线周期最多自愈次数(超过=升级 ERROR 告警等人工)
    napcat_heal_script: str = ""        # 自愈脚本绝对路径(scripts/heal-napcat.ps1;空=禁用自愈)


# 全局配置单例
settings = Settings()
