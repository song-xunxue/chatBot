# 项目协作指南

先看 README、现有 CLAUDE.md、子目录约定及对应任务说明。用当前代码和测试核实历史记录。跨目录操作前确认本次项目边界。

## 项目入口

- MyChat 是运行在两套独立 Redis 上的 QQ 陪伴机器人。先看 [开发计划](DEVELOPMENT_PLAN.md) 与 [交接指南](AI_MEMORY_GUIDE.md) 的最新条目。V3.0 冻结，当前工作目录是 V3.0-local 和 Vdafeiyu。进入后者先读该目录的 AGENTS.md 和 GUIDE.md。
- 后端由 server/app/main.py 组装。消息入口为 onebot/ws_client.py 与 channel/service.py，二者均经过 pipeline/runner.py。共有代码两边同步，专属功能通过独立文件和 memory/hooks.py 注册。世界书与梦境只在 local 栈实现。
- 使用已核实的项目 Conda 环境 mychat（Python 3.11）。在各栈 server 下用该环境解释器执行 `python -m pytest -q`，双栈守卫在 tests/test_dual_stack_sync.py。local 世界书用 `python -m pytest -q tests/m_wb`。测试时隔离日志、人设、数据和外部连接，避免向运行目录写测试数据。
- 两个 dashboard 均有 Vue 源码。在各自 dashboard 下执行 `npm test` 和 `npm run build`，禁止跨栈拷贝 dist。启动先确认本栈 Redis 就绪，不强杀 QQ 或 NapCat。
- 记录可复用的开发知识。个人资料、机器绝对路径、作业署名和长期记忆仅保存在本机私有位置。
- 本机装有 Codex 记忆工具时，按全局说明定位当前项目索引。没有本机记录也可以按项目文档完成开发。

## 变更与验证

- 动手前明确验收条件，修复问题时先复现。同步检查调用方、配置示例、测试和文档。
- 汇报实际验证结果、仍有限制和下一步。保留用户尚未提交的变更。
