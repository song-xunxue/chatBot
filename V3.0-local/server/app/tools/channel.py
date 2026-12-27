"""
通道工具(2026-11-25 大肥鱼↔DSH 通道,大肥鱼侧):
把「认识哪些小肥鱼 / 翻它的记忆 / 跟它说话 / 派活 / 查进度」做成 tool-loop 里模型可自主调用的工具。
进程级注册，实际展示及执行均按 QQ 对象授权。

护栏:
  - 所有工具在读取会话和台账前校验 QQ 对象白名单。通道对象无权查看或转派。
  - 此处仅允许只读任务。授权写入由管理端单独确认，DSH 侧只读约定仍非沙箱。
  - 当面问话(harness_send)会等对方跑完一轮,可能要一两分钟;能用派活(harness_dispatch)就别用问话。
  - 失败一律返回原因文本给模型(既有约定),不阻塞主流程。

日期: 2026-11-25

2026-11-25
变更说明：
  1. 新建:harness_list_sessions / harness_read_memory / harness_send / harness_dispatch / harness_task_status

2026-12-27 M2 工具执行前校验调用者，模型不能自行授予写权限。
"""
import logging

from tools.base import Tool

logger = logging.getLogger(__name__)


async def _guard(ctx) -> str:
    """通道回合内禁止再转话给别的会话(防 AI 互转死循环)"""
    from channel.policy import can_use_tools
    from channel.service import is_channel_oid
    if is_channel_oid(ctx.object_id):
        return "(你现在就在通道里和一个小肥鱼说话,不能把话再转给别的会话;有需要直接跟它说)"
    return "" if can_use_tools(ctx.object_id) else "(无权访问通道)"


async def _catch(coro, what: str) -> str:
    from channel.service import ChannelError
    try:
        return await coro
    except ChannelError as e:
        return f"({what}失败:{e})"
    except Exception as e:                     # 兜底:任何异常都转文本,绝不打断对话
        logger.warning("通道工具 %s 异常: %s", what, type(e).__name__)
        return f"({what}失败，请稍后核对)"


class HarnessListSessions(Tool):
    """看现在认识哪些小肥鱼(DeepSeek harness 会话)"""
    name = "harness_list_sessions"
    description = (
        "列出你认识的「小肥鱼」——DeepSeek harness 里的会话(能读写文件/跑命令/查资料/写代码的伙伴)。"
        "当对方提到让小肥鱼干活、想知道有哪些会话、或你打算派活但不确定找谁时调用。"
        "返回每个会话的 session_id、标题、是否在线、聊过几轮;派活和问话都用 session_id(也可用标题)。"
    )
    parameters = {"type": "object", "properties": {}}

    async def execute(self, args: dict, ctx) -> str:
        if msg := await _guard(ctx):
            return msg
        from channel import service

        async def _go():
            sessions = await service.list_sessions(ctx.redis)
            if not sessions:
                return "(还没认识任何小肥鱼:DSH 通道插件还没上报过会话,或 DSH 没启动)"
            out = []
            for s in sessions[:20]:
                mark = "在线" if s.get("alive") else ("不在线" if s.get("alive") is False else "未知")
                out.append(f"session_id={s['id']} | {s.get('title') or '(无标题)'} | {mark} | "
                           f"聊过 {int(s.get('turns', 0))} 轮"
                           + (f" | 工作区 {s['workspace']}" if s.get("workspace") else ""))
            return "\n".join(out)
        return await _catch(_go(), "查看小肥鱼列表")


class HarnessReadMemory(Tool):
    """翻某个小肥鱼报备过的记忆"""
    name = "harness_read_memory"
    description = (
        "查阅某个小肥鱼的记忆:它上次向你报备的记忆摘要(它在忙什么、记得哪些事)。"
        "当需要了解它的近况、它之前说过什么、或派活前想确认它熟悉哪些东西时调用。"
    )
    parameters = {
        "type": "object",
        "properties": {"session": {"type": "string", "description": "小肥鱼的 session_id 或标题"}},
        "required": ["session"],
    }

    async def execute(self, args: dict, ctx) -> str:
        if msg := await _guard(ctx):
            return msg
        from channel import service

        async def _go():
            sid = await service.resolve_session(ctx.redis, str(args.get("session", "")))
            mem = await service.get_peer_memory(ctx.redis, sid)
            if not mem.get("text"):
                return "(这只小肥鱼还没向你报备过记忆;可以在对话里让它用 feiyu_report_memory 报一份)"
            return mem["text"]
        return await _catch(_go(), "查阅记忆")


class HarnessSend(Tool):
    """跟某个小肥鱼当面说一句话并等它回"""
    name = "harness_send"
    description = (
        "跟某个小肥鱼当面说一句话,等它这一轮跑完把回话带回来(可能要一两分钟)。"
        "适合需要对个主意、问它一个具体问题、或催一下进度。"
        "它跑完后会用带任务号的消息回你,届时你会收到;调用本工具不代表它已经回话。"
        "只是派活的话优先用 harness_dispatch。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "session": {"type": "string", "description": "小肥鱼的 session_id 或标题"},
            "text": {"type": "string", "description": "要对它说的话"},
            "wait_seconds": {"type": "integer", "description": "最多等它多少秒(默认 180)"},
        },
        "required": ["session", "text"],
    }

    async def execute(self, args: dict, ctx) -> str:
        if msg := await _guard(ctx):
            return msg
        from channel import service

        async def _go():
            sid = await service.resolve_session(ctx.redis, str(args.get("session", "")))
            rec = await service.dispatch(ctx.redis, sid, str(args.get("text", "")), wait=True,
                                         timeout=args.get("wait_seconds", 0))
            return _fmt_sent(rec, waiting=True)
        return await _catch(_go(), "向小肥鱼问话")


class HarnessDispatch(Tool):
    """给小肥鱼派一个活(默认只读、后台跑)"""
    name = "harness_dispatch"
    description = (
        "给某个小肥鱼派一个活,它会自己在会话里干,干完带任务号回你(届时你会收到,不用一直等)。"
        "task 里讲清:要什么结果、有哪些约束、交回来什么形式。"
        "默认按「只读」派(它只做阅读/分析/检索,不改文件、不执行有副作用的命令);"
        "需要写入时请用户从管理端单独授权。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "session": {"type": "string", "description": "小肥鱼的 session_id 或标题"},
            "task": {"type": "string", "description": "任务说明(结果/约束/交付形式)"},
        },
        "required": ["session", "task"],
    }

    async def execute(self, args: dict, ctx) -> str:
        if msg := await _guard(ctx):
            return msg
        from channel import service

        if args.get("allow_write", False) is not False:
            return "(QQ 仅支持只读任务，写入须由管理端授权)"

        async def _go():
            sid = await service.resolve_session(ctx.redis, str(args.get("session", "")))
            rec = await service.dispatch(ctx.redis, sid, args.get("task", ""), wait=False)
            return _fmt_sent(rec, waiting=False)
        return await _catch(_go(), "派活")


class HarnessTaskStatus(Tool):
    """查一次派活的进度和结果"""
    name = "harness_task_status"
    description = (
        "查你派给小肥鱼的某个活的进度和它交回来的结果(task_id 形如 t 开头)。"
        "当对方问起「那件事怎么样了」,或你回来想确认结果时调用。"
    )
    parameters = {
        "type": "object",
        "properties": {"task_id": {"type": "string", "description": "派活时返回的任务号"}},
        "required": ["task_id"],
    }

    async def execute(self, args: dict, ctx) -> str:
        if msg := await _guard(ctx):
            return msg
        from channel import service

        async def _go():
            rec = await service.get_task(ctx.redis, str(args.get("task_id", "")))
            if not rec:
                return "(没有这个任务号)"
            name = _LABEL.get(rec.get("status", ""), rec.get("status", ""))
            out = f"任务 {rec['id']}:{name}\n派的是:{rec.get('text', '')[:200]}"
            if rec.get("result"):
                out += f"\n它回的:{rec['result'][:800]}"
            if rec.get("reply"):
                out += f"\n你回了:{rec['reply'][:300]}"
            if rec.get("error"):
                out += f"\n出错:{rec['error'][:200]}"
            return out
        return await _catch(_go(), "查询任务")


_LABEL = {"queued": "已排出还没送到", "running": "它正在干", "done": "已完成",
          "failed": "没成", "busy": "它正忙没接", "not_found": "找不到这个会话", "error": "送达失败",
          "unknown": "待核对，请勿重复派发", "rejected": "派发被拒绝"}


def _fmt_sent(rec: dict, *, waiting: bool) -> str:
    st = rec.get("status", "")
    if st == "done":                  # 当面问话且对方这一轮已回话:把回话带回来
        out = f"(它回话了:{rec.get('result', '')[:800]})"
        if rec.get("reply"):
            out += f"\n(你在通道里回了它:{rec['reply'][:300]})"
        return out
    if st == "failed":
        return f"(它这一轮跑完了,但没有专门回话:{rec.get('result', '')[:200]})"
    if st == "unknown":
        return f"(任务 {rec['id']} 送达或回执状态待核对，请勿自动重发)"
    if st in ("queued", "running"):
        tail = (f"任务号 {rec['id']};它这一轮跑完后会带任务号回你"
                if waiting else f"任务号 {rec['id']};它干完会带任务号回你,到时再告诉对方结果")
        return f"(已送到:{tail}。现在还没回话,别替它编结果)"
    return f"(没送出去:{_LABEL.get(st, st)}{(';' + rec['error']) if rec.get('error') else ''})"
