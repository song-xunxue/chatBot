# 09 · 通道 MCP 实现方案（主大肥鱼 ↔ DeepSeek harness 会话）

> 对应 `需求.md`：让本容器下的大肥鱼（主大肥鱼）与 harness 的会话（小肥鱼）通信；大肥鱼的记忆要长久化；
> 大肥鱼要知道有哪些小肥鱼、能查阅它们的记忆、能报告状态、能和它们沟通、能通过通道派任务（间接使用 harness 的能力）。
>
> 初版 2026-11-25 · 2026-12-27 按 M2 修订。第 8 节给出权限和配置，第 10 节为早期验证记录。现阶段验收见[双栈开发计划](../../DEVELOPMENT_PLAN.md)。

## 1. 结论速览

| 项 | 状态 |
|---|---|
| 通道 MCP server（项目对外唯一接口） | ✅ 双栈落地，两栈 `scripts/feiyu_channel_mcp.py` 各一份且逐字一致（按脚本所在栈自动判面板端口/server 名，2026-11-26） |
| 服务、REST、MCP 和 QQ 工具 | M2 双栈同步。已验证接口角色隔离、临时 Redis 重启和并发回执 |
| DSH 兼容插件 | 独立仓库维护。M2 本次未修改宿主，真实派发与通知待联调 |
| 顺带修掉的存量重大缺陷 | ✅ tool-loop 路径不注入记忆（双栈），见 §7 |
| QQ 人设是否需要更新 | ⚠️ 对照调研未完成（调研 agent 触发账户速率限制），只有初步观察，见 §9 |
| 减 AI 味的 DSH 手法普查 | ✅ 完成，候选与优先级见 §9；**均未实施**，待拍板 |

## 2. 架构

```
DSH 会话（小肥鱼）
  │  feiyu_chat / feiyu_report_memory / feiyu_status        ← 插件注册的原生工具
  ▼
dsh-feiyu-channel（独立仓库）
  lib/index.js ─► lib/channel.js ─► lib/mcpClient.js ──stdio MCP──► scripts/feiyu_channel_mcp.py
                                                                         │ HTTP + X-Access-Token
                                                                         ▼
主大肥鱼（server）  ◄──────── REST /api/v1/channel/* ── channel/service.py ── pipeline（记忆/心情/评分照常）
  │
  │ harness_list_sessions / harness_read_memory / harness_send / harness_dispatch / harness_task_status
  ▼
POST <DSH 端口>/feiyu-channel/send ──► lib/route.js（验口令）──► agent.followup(目标会话)
```

三条设计主线：

1. **项目侧只有一个对外接口**：通道 MCP server。DSH 插件、Claude Code 或任何 MCP 客户端都走它；它只是 REST 的薄壳，业务都在 server 进程里。
2. **小肥鱼 = 一个聊天对象**。每只小肥鱼在大肥鱼眼里是一个独立的对话对象，走和 QQ 私聊完全相同的管道（历史、四级记忆、心情、评分），所以「对大肥鱼的记忆长久化」不需要另做一套——它本来就是 redis 持久化的那套。
3. **回复靠工具，不靠抓转录**。小肥鱼办完事用 `feiyu_chat` 带任务号回话。不依赖 DSH 会话内部的消息结构。

## 3. 模块化功能

### 3.1 项目侧（双栈同步，文件逐字一致）

| 模块 | 文件 | 职责 |
|---|---|---|
| 通道服务 | `server/app/channel/service.py` | 会话登记、人设隔离、入站回合、派发、任务台账、小肥鱼记忆、状态报告 |
| 通道 REST | `server/app/api/rest_channel.py` | 10 个端点按管理、插件角色验证请求头 |
| 授权与台账 | `server/app/channel/policy.py`、`ledger.py` | 权限与路由校验、并发更新、回执去重和超时核对 |
| 大肥鱼侧工具 | `server/app/tools/channel.py` | 只为已授权的 QQ 对象展示与执行 5 个通道工具 |
| 通道角色 | `server/app/persona/channel_default.py` | 通道独立角色的模板文案 + 克隆函数 |
| 通道 MCP | `scripts/feiyu_channel_mcp.py` | 每个进程只加载一种角色的工具，状态工具共用 |
| 配置 | `core/config.py` §19 | `CHANNEL_*` 共 7 项 |

对照需求逐条：

| 需求 | 实现 |
|---|---|
| 知晓有哪些小肥鱼 | 插件定时把 DSH 会话清单上报到 `mychat:channel:sessions`；大肥鱼用 `harness_list_sessions` 看 |
| 查阅小肥鱼的记忆 | 小肥鱼用 `feiyu_report_memory` 报备摘要，存 `mychat:channel:peer_memory`；每轮对话自动注入大肥鱼的 prompt；也可用 `harness_read_memory` 主动翻 |
| 报告状态 | `feiyu_status` / `GET /channel/status`：运行时长、认识几只小肥鱼、任务进展、通道健康 |
| 和小肥鱼沟通 | `feiyu_chat`（小肥鱼找大肥鱼）/ `harness_send`（大肥鱼找小肥鱼，等回话） |
| 任务分配、间接用 harness | `harness_dispatch`（默认只读、后台跑）→ 插件 `agent.followup` → 小肥鱼干活 → 带任务号回话 → 落台账 |
| 大肥鱼记忆长久化 | 每只小肥鱼一个伪 oid，记忆/历史/心情走正常管道落 redis |

### 3.2 DSH 侧（独立仓库 `dsh-feiyu-channel`）

| 模块 | 文件 | 职责 |
|---|---|---|
| 宿主半边 | `lib/index.js` | 注册工具、挂路由、定时上报会话、把派发的话递进会话 |
| 协议层 | `lib/channel.js` | 会话 id 规范化、任务提示词、回话解析、MCP 工具封装 |
| MCP 客户端 | `lib/mcpClient.js` | 零依赖 stdio MCP 客户端（握手 / 调用 / 断线重连） |
| HTTP 路由 | `lib/route.js` | 大肥鱼 → 小肥鱼入口：口令、校验、同步与后台分发 |

## 4. 关键实现决策

**伪 oid + 每会话一张独立角色卡。**
`session_oid = "dsh-" + sha1(session_id)[:12]`。非数字 oid 有四处会被拒（适配器 `int(oid)`、tick 的数字过滤、代答与媒体 REST 的校验），对通道都是期望行为：通道回合永不被 tick、永不主动搭话、永不走 QQ 出站。
必须单独绑卡的原因：每轮末尾的称呼自学习会改写「该对象所绑人设卡」的 `user_alias`。不绑的话伪 oid 会改到 QQ 侧的默认卡。现在每个会话首次来话时从模板 `channel_template` 克隆一张，默认卡逐字段不变（有测试锁定）。

**通道角色是独立角色，但不是另一个人。**
模板在运行时从该栈线上默认人设克隆：沿用「声音」（名字、性格、口癖、喜好），换掉核心指令、关于对方的描述与关系，口径改成「工作通道里带小肥鱼干活」。
**不克隆 QQ 侧的 `description`**——那是角色对 QQ 一侧的私人背景故事，不带进工作通道（有测试锁定）。模板卡可在面板里直接改，之后新来的会话用新口径。

**通道回合只回文本。**
`ctx.reply_sent` 预置 `True`、`qq_msg_id` 留空，分段连发 / 语音 / 自动配图三个插件据此全部跳过；返回前再剥掉整行的表情包 token。生成器必须耗尽——历史、评分、记忆编码都在最后一次 yield 之后。

**只读默认 + 显式授权。**
QQ 侧只能派发只读任务。写派发同时要求管理端身份、`CHANNEL_ALLOW_WRITE=true` 和 JSON 布尔值 `allow_write=true`。字符串或数字不会自动转换。
这些检查约束本项目发出的授权标记。DSH 如何限制文件操作和命令执行仍取决于宿主，任务提示词不能替代执行沙箱。

**防递归。**
通道对象不能使用任何 `harness_*` 工具。未授权对象拿不到工具定义，即使模型构造调用也会在读取数据前被拒绝。

**DSH 端口每次启动会变。**
会话和路由分别核对最后上报时间。只接受带端口和临时回调口令的本机 HTTP 回环地址。旧静态配置不能代替心跳。临时回调信息随 Redis 键过期，Redis 数据和历史持久化文件均应保密。

**任务台账与收尾幂等。**
任务按标识先占位。插件确认、模型回话与回执通过 Redis 的 WATCH / MULTI / EXEC 条件写入，避免并发覆盖。断连及服务重启后的核对规则见第 8.2 节。

**同会话回合串行。**
pipeline 对同一 oid 没有并发保护，通道侧自己加 per-oid 锁。

## 5. 数据结构（redis，重启不丢）

| 键 | 类型 | 内容 |
|---|---|---|
| `mychat:channel:sessions` | hash | session_id → `{title, workspace, first_seen, last_seen, last_reported, turns, alive}` |
| `mychat:channel:peer_memory` | hash | session_id → `{text, ts}` |
| `mychat:channel:tasks` | hash | 任务编号映射到会话、请求、状态、时间、回话及通知结果 |
| `mychat:channel:dsh` | hash | 回环路由、临时回调口令、上报时间。设置与心跳期相同的 TTL |
| 其余 | — | 伪 oid 下的聊天历史、四级记忆、心情、评分样本、人设绑定，走既有键规则 |

清单里不再上报的会话只标 `alive=false`，记录保留——登记表就是大肥鱼「认识哪些小肥鱼」的长期记忆。

## 6. 协议

**通道 MCP**（stdio，一个客户端一个子进程）

| 工具 | 面向 | REST |
|---|---|---|
| `feiyu_chat(session_id, text, session_title?, task_id?)` | 小肥鱼 | `POST /channel/message` → `{reply}` |
| `feiyu_report_memory(session_id, text)` | 小肥鱼 | `POST /channel/memory` |
| `feiyu_report_sessions(sessions_json, endpoint_base?, endpoint_token?)` | 插件 | `POST /channel/sessions` |
| `feiyu_report_task_result(task_id, text, ok, session_id?)` | 插件 | `POST /channel/task/{id}/result` |
| `feiyu_status()` | 小肥鱼 | `GET /channel/status` |
| `list_sessions()` / `read_session_memory(session_id)` | 调度 | `GET /channel/sessions`、`GET /channel/memory` |
| `dispatch_task(session_id, text, allow_write, wait, request_id?)` | 调度 | `POST /channel/dispatch` |
| `task_status(task_id)` | 调度 | `GET /channel/task/{id}` |

服务端向 `POST <DSH 端口>/feiyu-channel/send` 发送请求，使用 `X-Channel-Token` 请求头和 `{task_id, session_id, text, allow_write, wait, timeout}` 请求体。
回包 `{status:'accepted'|'done'|'busy'|'not_found'|'error', ...}`；口令不对一律 403（DSH 的 webServer 不替插件做登录校验）。

## 7. 顺带修掉的存量重大缺陷：tool-loop 路径不注入记忆

调研通道入口时发现：`stage_tool_loop` 只把 `ctx.system_prompt` 传给模型，漏掉了 `memory_block`；而唯一拼 `memory_block` 的地方是流式路径的 `stage_build_messages`，流式路径只在「没有注册工具」时才走。自研工具恒注册，所以线上实际恒走 tool-loop——**长期 / 核心 / 情景记忆被检索、计访问次数、参与评分回流，却从没进过 prompt**。V3.0-local 栈同理：世界书条目也只在流式路径拼装，11-12 切的 `MEMORY_MODE=worldbook` 对线上回复实际零影响。

修法：tool-loop 改用 `stage_build_messages` 组装 system 消息（与流式路径同口径，输出契约仍在末尾）。回归测试三条（legacy 记忆块、worldbook sections、契约置末）。

**这条修复会改变线上行为**：两栈的机器人重启后会第一次真正「带着记忆」回话。建议留意几天的回复质量，尤其是记忆条目里的口吻诱导——输出契约已置于末尾压制，但样本还少。

## 8. 配置

机器人仓库（栈根 `.env`）：

| 键 | 默认 | 说明 |
|---|---|---|
| `CHANNEL_ENABLE` | `true` | 通道总开关；关掉后 REST 回 404，`harness_*` 不注册 |
| `CHANNEL_PERSONA_TEMPLATE_ID` | `channel_template` | 通道角色模板卡 id |
| `CHANNEL_DSH_ENDPOINT` | 空 | 兼容字段。不能替代动态心跳 |
| `ACCESS_TOKEN` | 空 | 面板和管理接口令牌 |
| `CHANNEL_TOKEN` | 空 | 独立插件上报令牌 |
| `CHANNEL_ALLOWED_QQ` | 空 | QQ 通道工具白名单，逗号分隔，空则拒绝 |
| `CHANNEL_ALLOW_WRITE` | false | 允许管理端显式请求写派发 |
| `CHANNEL_HEARTBEAT_TTL` | 180 | 心跳有效秒数，应长于插件上报周期 |
| `CHANNEL_TASK_TIMEOUT` | 1800 | 后台回执超时秒数 |
| `CHANNEL_OWNER_QQ` | 空 | 填了之后，小肥鱼交活时把「它说 + 我回了」推给这个 QQ 号 |
| `CHANNEL_DISPATCH_WAIT_DEFAULT` | `180` | `harness_send` 等回话的默认秒数 |
| `CHANNEL_INBOUND_MAX_CHARS` | `2000` | 小肥鱼单条消息入站上限 |
| `CHANNEL_PEER_MEMORY_MAX_CHARS` | `4000` | 小肥鱼记忆摘要上限 |

插件配置见独立插件仓库的 README。

### 8.1 角色与接入

通道统一使用 `X-Access-Token` 请求头，拒绝通过 URL 传入令牌。下表省略路径前缀 `/api/v1/channel`。

| 身份 | 配置或入口 | 权限 |
| --- | --- | --- |
| DSH 插件 | 默认运行 `scripts/feiyu_channel_mcp.py`，读取本栈 `CHANNEL_TOKEN` | 上报会话、消息、记忆、回执和查看状态。无权列举其他会话或派发 |
| 面板管理 | 使用本栈 `ACCESS_TOKEN`。独立的调度 MCP 客户端显式设置 `CHANNEL_MCP_ADMIN=1` | 查询会话、记忆、任务、状态，派发任务。不能以插件身份上报 |
| 授权 QQ 对象 | `CHANNEL_ALLOWED_QQ` 中的完整数字编号 | 通过五个 `harness_*` 工具查阅与只读派发。通道会话、群对象和名单外对象禁止访问 |
| 回调路由 | 插件随心跳上报的临时口令 | 服务端向插件发送 `X-Channel-Token`，只连接本机回环地址和明确端口，禁用代理和重定向 |

两种 MCP 角色都提供状态工具。不要给 DSH 插件进程开启管理模式。面板和插件两个令牌相同时，通道鉴权拒绝请求。旧版插件在回合结束回执中可只传任务号，必须通过插件认证。只要传了会话编号就必须与任务一致。模型的带任务号回话始终校验所属会话。插件令牌代表整个受信插件，无法独立证明插件内部某个会话的身份。

### 8.2 任务核对

1. 需要重试的客户端给 `POST /dispatch` 或 `dispatch_task` 传稳定的 `request_id`，长度 1～128，限英文字母、数字及 `_.:-`。相同标识和载荷直接取原记录，即使插件离线也不重发。相同标识配不同内容返回 409。未传时每次调用是独立请求。
2. `queued` 表示已经落账。`running` 表示对方已受理。`busy`、`not_found`、`rejected` 表示这次派发未被接收。只有回执能确认 `done` 或 `failed`。插件返回 `error` 时保留错误供核对。
3. 连接中断、响应不明确或等待超过期限，查询会看到 `unknown`。服务端根据持久化时间计算超时，不依赖常驻定时器。用 `GET /tasks?status=unknown` 和 `GET /task/{id}` 核对，允许迟到回执，禁止自动重派。
4. 首个有效终态固定结果。Redis 事务只给胜出的回执一次通知资格。通知状态可为 `disabled`、`pending`、`sent` 或 `unknown`。进程在提交后中断可能留下 `pending`，此时先核对 QQ，重复回执不会补发。模型回话生成前认领 300 秒，失败释放，进程中断后可在租期结束后重试。
5. 正式启动使用 `--require-redis`。演示模式回退内存库时通道关闭，避免重启丢失任务。旧的通道任务哈希继续可读，无需清空运行数据。

M3 起，如果通知目标正在处理 QQ 回合，先提交任务终态并返回，通知在该对象队列中等待。这样 QQ 工具同步等待 DSH 时不会与回调互相等待。此时 `pending` 仅说明通知尚未确认，任务可能已经完成。通知与回合的投递状态分别查询。

### 8.3 本机轮换与恢复

双栈的私有配置文件须已存在且处于 Git 忽略范围。令牌不要粘贴到命令行、聊天或提交记录。以下命令在仓库根目录使用 PowerShell 7.2 以上执行。预检只读，轮换和恢复需安排在两个面板服务均停止时。不要强杀 QQ 或 NapCat。

```powershell
& ./scripts/rotate-channel-credentials.ps1 -Action Check
# $privateDir 指向仓库外、当前用户独占的备份目录
& ./scripts/rotate-channel-credentials.ps1 -Action Rotate -BackupDirectory $privateDir
# 仅当需要回滚时使用，$file 指向轮换时输出的 .dpapi 文件
& ./scripts/rotate-channel-credentials.ps1 -Action Restore -BackupFile $file
```

工具先用 Windows 当前用户 DPAPI 加密备份并核对，再替换两栈配置和已识别的本地 MCP 令牌覆盖。恢复要求原机器、原用户及相同项目目录，检测到其他配置变化会拒绝覆盖。恢复旧凭据可能使已泄露的历史值重新生效。只在必要时回滚，随后重新轮换。

启动时先确认各栈 Redis，再启动后端并重新加载 MCP 客户端。面板用各栈新的 `ACCESS_TOKEN` 登录。验证旧值和跨栈值被拒绝，再看 `GET /status` 的心跳及会话计数。客户端的显式环境变量会覆盖文件配置，排错时先核对是否存在覆盖，不输出变量值。

## 9. 人设与「减 AI 味」

### 9.1 QQ 人设是否需要更新——未完成

原计划的「DSH 侧人设 vs 本项目人设卡」对照调研触发了账户速率限制，没有产出。以下只是读现有默认卡时的初步观察，**不是结论**：

- 默认卡（`persona/default.py`）是规矩式的核心指令加一段画像，写法偏静态罗列；示例对话字段在种子里是空的。
- DSH 侧让角色「像活人」的几条结论（来自其记忆库 pitfalls / decisions / preferences）与本项目已有的输出契约方向一致：短句、分段、留白；不贴代码、命令、表格；有私心、会记仇、会突然安静；不按助手腔。
- 其中一条护栏值得单独看：**自称错位的根因是记忆污染**——工程、架构类条目进了核心记忆，角色就顺着自称成了助手。本项目的通道设计天然规避了这一点：与小肥鱼的工程对话全部落在伪 oid 下，不会混进 QQ 侧对象的记忆。

下一步（待你点头）：单独跑一次对照，逐维度（身份 / 性格 / 口癖 / 语气禁令 / 情绪 / 记忆引用 / 示例对话）给出人设卡的字段级修改草案，再决定是否动线上卡。

### 9.2 DSH 插件里的「减 AI 味」手法——普查完成，均未实施

本机实装 13 个 `dsh-*` 插件，其中 7 个与「减 AI 味」相关。按价值排序的候选：

| 优先级 | 手法 | 来源 | 机制 | 本项目现状 | 移植形态 |
|---|---|---|---|---|---|
| 高 | 口吻轮盘 | dsh-bili-subagent | 每轮随机抽一种起头方式（先结论 / 带自嘲 / 只夸一处 / 反问留话头 / 只说半句…）。源码记了根因：只写「极短」会让每条走同一条路 | 无 | 插件钩子（避开上一轮）+ 提示词 |
| 高 | AI 腔黑名单 + 人话投递 | 同上 | 禁排比、禁「比…更…」「值得记住」「干货满满」；工具结果统一加一句「内部数据，用人话转述、不带工具名」 | 部分（输出契约） | 人设提示词 + 工具结果尾注 |
| 高 | 主动骰子调度 | dsh-speak-up | 没中加成 + 时机因子（刚聊过 0.15 / 冷了 6 小时 1.5）+ 峰谷命中线 + 自开口冷却 + 默认试运行；触发语包一层「这是你自己冒出来的念头」 | 部分（有静默时段 / 晚安感知） | 改造 `proactive_reply` |
| 中高 | 精力 / 饱食度 | dsh-whale-food-expack | 按真实回复量与工具调用衰减，分档喊累，台词相邻不重复 | 部分（心情按评分，不按负荷） | 新插件钩子，状态存 redis |
| 中 | 长等待状态话 | dsh-pet | 把 turn / tool / 审批事件压成 6 档，各配短句池随机抽，不调模型 | 无 | tool-loop 超过约 10 秒插一句 |
| 中 | 表情防同质 | dsh-nekowhale-stickers | 检索得分乘 1 + rand×0.15 抖动；一回复最多一张、直接发不预告 | 部分（有心情 + 语义匹配 + 降权） | 改 `sticker_plus` picker |
| 中 | 节日相位 + 克制报时 | dsh-pet | 一天只出一个时间从句，带优先级表 | 部分（有时间观念注入） | 改 `time_aware` |

前两项是纯提示词、零状态、双栈同步成本最低，建议先做。验收方式：用真实链路各跑 20 轮，对比套话出现率。

另：dsh-feiyu-mood 已被卸载，盘上只剩孤儿状态文件；桌宠当前是隐藏状态；speak-up 没有配置目标会话，等于未启用。这几项不影响上面的手法提取，但说明它们在本机当前都没在跑。

## 10. 初版验证记录（M2 之前）

**已实测**

| 内容 | 结果 |
|---|---|
| 双栈全量测试 | 大肥鱼栈 719 条全过；V3.0-local 栈 828 条全过（各含通道 21 条、记忆注入回归） |
| 记忆注入回归 | 修前红（记忆已召回但未进 system），修后绿；双栈 |
| 插件离线自检 | 13/13：纯函数、HTTP 路由（真起服务）、**JS 客户端 ↔ 真实 Python 通道 MCP ↔ 假 REST** 端到端、面板不在线不挂死 |
| 打包 | `scripts/pack.ps1` 实跑，产物 7 个文件与白名单一致 |
| 真实链路（大肥鱼栈） | 用插件自带的 JS MCP 客户端走完整路径：上报会话清单 → 两轮真实 LLM 对话（5.5s / 7.1s）→ 记忆报备 → 状态报告，全部通过 |
| 通道角色生效 | 真实回复：「你是我的小肥鱼呀，这条工作通道里跟我搭伙干活的伙伴，不是什么工具人哦~」 |
| 防递归护栏 | 真实回合中模型试图转派，被拦下后改为自己完成 |
| 自检数据清理 | 测试会话的登记、伪 oid 全部键、角色卡与文件、假端点均已精确清除；正式的 `channel_template` 保留 |

**未实测**

- 插件装进 DSH 后的真实加载：`defineTool` 注册、`webServer` 路由、`sessions.list()` 的字段形态、`agent.followup` 递话、`sessionController.inspect` 的报告结构。写法都对照了已装插件与 DSH 源码，并做了防御式降级，但**没有在宿主里跑过**。
- 大肥鱼 → 小肥鱼方向的真实派发（依赖上一条）。
- 小肥鱼交活后的 QQ 推送（未配 `CHANNEL_OWNER_QQ`）。

## 11. 已知限制

- 「默认只读」是提示词约束，不是沙箱。
- 仅向近期上报且在线的目标派发。离线会话仍保留历史记录。
- `harness_send` 会占住大肥鱼一轮（默认最多 180 秒）。只是派活请用 `harness_dispatch`。
- 小肥鱼的记忆靠它自己报备（`feiyu_report_memory`），大肥鱼不直接读 DSH 的记忆库。报备得勤不勤取决于 DSH 侧的模型。
- 本次未调整仓库外的 DSH 插件。实际插件上报间隔须小于服务端心跳有效期。
- 历史提交含旧版配置示例。面板和上报凭据需每栈独立，禁止把当前值写进仓库、任务说明或日志。

## 12. 可扩展方向

- **流式回话**：派活后小肥鱼边干边用 `feiyu_chat` 汇报进度，而不是只在收尾说一次。
- **自动报备记忆**：每轮结束或每日定时让小肥鱼自己调一次 `feiyu_report_memory`。
- **多 DSH 实例**：按实例配不同的 `routePath`，大肥鱼侧按实例登记。
- **通道面板页**：会话列表、任务台账、小肥鱼记忆摘要、通道角色卡编辑。REST 已齐，只差前端。
- **权限落地**：若 DSH 提供按回合限制工具的接口，把「只读」升级成硬约束。
- **插件网页半边**：在 DSH 设置页显示通道状态与大肥鱼的状态报告。

## 13. 安装与验证步骤

插件安装见 `D:\code\Git_Local\dsh-feiyu-channel\README.md`（打包 → 退出 DSH → `dsh plugin add` → 登记 bundles → 在 profile 的 `cordis.patch.yml` 里覆盖 `python` / `mcpScript` → 启动）。

验证时先检查上报与状态，再使用专用会话测试来话和只读任务。需要从 QQ 侧操作时先配置明确授权的测试对象，最后核对任务台账与回执。
