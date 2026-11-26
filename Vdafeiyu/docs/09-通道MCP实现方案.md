# 09 · 通道 MCP 实现方案（主大肥鱼 ↔ DeepSeek harness 会话）

> 对应 `需求.md`：让本容器下的大肥鱼（主大肥鱼）与 harness 的会话（小肥鱼）通信；大肥鱼的记忆要长久化；
> 大肥鱼要知道有哪些小肥鱼、能查阅它们的记忆、能报告状态、能和它们沟通、能通过通道派任务（间接使用 harness 的能力）。
>
> 日期：2026-11-25 · 状态：服务端与通道 MCP 双栈落地并实测；DSH 插件独立仓库落地、离线自检通过，**尚未装进 DSH 实机验证**

## 1. 结论速览

| 项 | 状态 |
|---|---|
| 通道 MCP server（项目对外唯一接口） | ✅ 双栈落地，两栈 `scripts/feiyu_channel_mcp.py` 各一份且逐字一致（按脚本所在栈自动判面板端口/server 名，2026-11-26） |
| 通道服务 + REST + 大肥鱼侧 `harness_*` 工具 | ✅ 双栈落地，21 条单测/栈；真实 LLM 实测两轮对话通过 |
| DSH 兼容插件 `dsh-feiyu-channel` | ✅ 独立仓库 `D:\code\Git_Local\dsh-feiyu-channel`，自检 13/13（含真实 MCP 端到端）；**未安装进 DSH** |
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
| 通道 REST | `server/app/api/rest_channel.py` | 10 个端点，全部挂 `verify_token` |
| 大肥鱼侧工具 | `server/app/tools/channel.py` | 5 个 `harness_*` 工具进 tool-loop（QQ 侧与通道侧都可见） |
| 通道角色 | `server/app/persona/channel_default.py` | 通道独立角色的模板文案 + 克隆函数 |
| 通道 MCP | `scripts/feiyu_channel_mcp.py` | 小肥鱼一侧 5 工具 + 调度一侧 4 工具 |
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
`harness_dispatch` 的 `allow_write` 默认 `false`。任务提示词写明「本次只读：不要修改文件、不要执行有副作用的命令，除非正文明确写了已授权写入」；只有传 `true` 才改写成「已授权写入」。
这是提示词层面的约束，不是沙箱——DSH 是否提供按回合限制工具权限的接口没有核实到。

**防递归。**
通道回合里（对象是某只小肥鱼）禁止再调 `harness_send` / `harness_dispatch`，否则两个 AI 能互相转发停不下来。真实 LLM 实测里这条护栏确实被触发并正确拦下。

**DSH 端口每次启动会变。**
插件启动后把自己的端口与路由口令经 MCP 上报（`feiyu_report_sessions` 的 `endpoint`），大肥鱼存 `mychat:channel:dsh`；`CHANNEL_DSH_ENDPOINT` 只是静态兜底。口令默认每次启动随机，不落盘。

**任务台账与收尾幂等。**
`mychat:channel:tasks` 记每个任务的状态与回话。同一个任务可能被两条路径收尾（小肥鱼带任务号回话 / 插件在回合结束时补报），`report_task_result` 对已完成任务直接返回；派发收尾前重读台账，不用本地副本覆盖等待期间已到的回话。

**同会话回合串行。**
pipeline 对同一 oid 没有并发保护，通道侧自己加 per-oid 锁。

## 5. 数据结构（redis，重启不丢）

| 键 | 类型 | 内容 |
|---|---|---|
| `mychat:channel:sessions` | hash | session_id → `{title, workspace, first_seen, last_seen, last_reported, turns, alive}` |
| `mychat:channel:peer_memory` | hash | session_id → `{text, ts}` |
| `mychat:channel:tasks` | hash | task_id → `{session_id, text, allow_write, wait, status, result, reply, created_ts, done_ts, error}` |
| `mychat:channel:dsh` | hash | `{base, token, reported_at}` |
| 其余 | — | 伪 oid 下的聊天历史、四级记忆、心情、评分样本、人设绑定，走既有键规则 |

清单里不再上报的会话只标 `alive=false`，记录保留——登记表就是大肥鱼「认识哪些小肥鱼」的长期记忆。

## 6. 协议

**通道 MCP**（stdio，一个客户端一个子进程）

| 工具 | 面向 | REST |
|---|---|---|
| `feiyu_chat(session_id, text, session_title?, task_id?)` | 小肥鱼 | `POST /channel/message` → `{reply}` |
| `feiyu_report_memory(session_id, text)` | 小肥鱼 | `POST /channel/memory` |
| `feiyu_report_sessions(sessions_json, endpoint_base?, endpoint_token?)` | 插件 | `POST /channel/sessions` |
| `feiyu_report_task_result(task_id, text, ok)` | 插件 | `POST /channel/task/{id}/result` |
| `feiyu_status()` | 小肥鱼 | `GET /channel/status` |
| `list_sessions()` / `read_session_memory(session_id)` | 调度 | `GET /channel/sessions`、`GET /channel/memory` |
| `dispatch_task(session_id, text, allow_write, wait)` | 调度 | `POST /channel/dispatch` |
| `task_status(task_id)` | 调度 | `GET /channel/task/{id}` |

**大肥鱼 → 小肥鱼**：`POST <DSH 端口>/feiyu-channel/send`，请求头 `X-Channel-Token`，请求体 `{task_id, session_id, text, allow_write, wait}`。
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
| `CHANNEL_DSH_ENDPOINT` | 空 | DSH 插件路由的静态兜底；正常不用配 |
| `CHANNEL_OWNER_QQ` | 空 | 填了之后，小肥鱼交活时把「它说 + 我回了」推给这个 QQ 号 |
| `CHANNEL_DISPATCH_WAIT_DEFAULT` | `180` | `harness_send` 等回话的默认秒数 |
| `CHANNEL_INBOUND_MAX_CHARS` | `2000` | 小肥鱼单条消息入站上限 |
| `CHANNEL_PEER_MEMORY_MAX_CHARS` | `4000` | 小肥鱼记忆摘要上限 |

插件配置见 `dsh-feiyu-channel/README.md`。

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

## 10. 验证记录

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
- 会话得活着才能派；没活着时插件会试 `sessionController.prompt` 唤起，该接口在进程内直接调用的行为未核实，不行则如实回 `not_found`。
- `harness_send` 会占住大肥鱼一轮（默认最多 180 秒）。只是派活请用 `harness_dispatch`。
- 小肥鱼的记忆靠它自己报备（`feiyu_report_memory`），大肥鱼不直接读 DSH 的记忆库。报备得勤不勤取决于 DSH 侧的模型。
- 工具注册表是进程级的，`harness_*` 对 QQ 侧同样可见——这是有意的（在 QQ 上也能让大肥鱼派活）。
- server 监听 `0.0.0.0`，通道端点会跑完整对话回合，令牌不能省；面板令牌在仓库里另有几处明文（启动脚本、旧 MCP 脚本、文档），是既有问题，这次没有处理。

## 12. 可扩展方向

- **流式回话**：派活后小肥鱼边干边用 `feiyu_chat` 汇报进度，而不是只在收尾说一次。
- **自动报备记忆**：每轮结束或每日定时让小肥鱼自己调一次 `feiyu_report_memory`。
- **多 DSH 实例**：按实例配不同的 `routePath`，大肥鱼侧按实例登记。
- **通道面板页**：会话列表、任务台账、小肥鱼记忆摘要、通道角色卡编辑。REST 已齐，只差前端。
- **权限落地**：若 DSH 提供按回合限制工具的接口，把「只读」升级成硬约束。
- **插件网页半边**：在 DSH 设置页显示通道状态与大肥鱼的状态报告。

## 13. 安装与验证步骤

插件安装见 `D:\code\Git_Local\dsh-feiyu-channel\README.md`（打包 → 退出 DSH → `dsh plugin add` → 登记 bundles → 在 profile 的 `cordis.patch.yml` 里覆盖 `python` / `mcpScript` → 启动）。

装好后的验证顺序：插件日志出现「已加载」与「会话清单已上报」→ 在 DSH 会话里让它「找主大肥鱼打个招呼」→ 在 QQ 上让大肥鱼「看看有哪些小肥鱼」「派个活给某某」→ 用 `harness_task_status` 查进度。
