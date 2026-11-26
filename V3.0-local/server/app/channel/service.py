"""
大肥鱼↔DSH 通道服务(2026-11-25):主大肥鱼与 DeepSeek harness 会话(小肥鱼)双向通信的核心逻辑。
REST(api/rest_channel.py)、大肥鱼侧工具(tools/channel.py)、通道 MCP(scripts/feiyu_channel_mcp.py)
三条入口都收敛到本模块,共用同一份状态与护栏。

链路与状态(Redis 持久化,重启不丢——「对大肥鱼的记忆需要长久化」):
  - 会话登记   mychat:channel:sessions   session_id → {title, workspace, first_seen, last_seen, turns}
  - 小肥鱼记忆 mychat:channel:peer_memory session_id → {text, ts}(小肥鱼自己上报的记忆摘要)
  - 任务台账   mychat:channel:tasks      task_id → {session_id, text, allow_write, status, result, ...}
  - 插件路由   mychat:channel:dsh        {base, token, reported_at}(DSH 插件经 MCP 上报;端口每次启动会变)
  - 大肥鱼对每个小肥鱼的记忆/历史/心情:走正常 pipeline,按伪 oid(dsh-<hash>)隔离落库
人设隔离:每个小肥鱼会话绑定一张从「通道角色模板卡」克隆的独立卡——未绑定的对象每轮会被
称呼自学习改写所绑人设卡的 user_alias,不隔离就会污染 QQ 侧默认卡。

设计约定:
  - 通道回合只回文本不发 QQ:ctx.reply_sent 预置 True(分段/语音/配图插件据此全部跳过),
    qq_msg_id 留空;最终回复取 ctx.reply_text 并剥掉表情包 token。
  - 同一会话的回合串行(pipeline 对同一 oid 无并发保护)。
  - 反向(大肥鱼→小肥鱼)的回复「靠工具不靠抓转录」:小肥鱼用 feiyu_chat 带任务号回话,
    不依赖 DSH 未公开的会话内部结构。

日期: 2026-11-25

2026-11-25
变更说明：
  1. 新建:会话登记/人设隔离/入站回合/派发/任务台账/小肥鱼记忆/状态报告
"""
import asyncio
import hashlib
import json
import logging
import re
import time
import uuid

import httpx

from core.config import settings

logger = logging.getLogger(__name__)

_K_SESSIONS = "mychat:channel:sessions"
_K_PEER_MEM = "mychat:channel:peer_memory"
_K_TASKS = "mychat:channel:tasks"
_K_DSH = "mychat:channel:dsh"
OID_PREFIX = "dsh-"
_SID_MAX = 200
_START_TS = time.time()
_sticker_line = re.compile(r"^[ \t]*\[表情包[:：][^\]]{1,40}\][ \t]*\r?\n?", re.M)
_locks: dict[str, asyncio.Lock] = {}


class ChannelError(Exception):
    """通道业务错误(入参不合法/对端不在线等);REST 层转 4xx,工具层转提示文本"""


def _now() -> int:
    return int(time.time() * 1000)


def _dumps(obj) -> str:
    return json.dumps(obj, ensure_ascii=False)


def _loads(raw, default):
    try:
        v = json.loads(raw) if isinstance(raw, str) else (raw or default)
        return v if isinstance(v, type(default)) else default
    except (TypeError, ValueError):
        return default


def session_oid(session_id: str) -> str:
    """DSH 会话 id → 大肥鱼侧伪 oid(稳定、不含原始 id 的可读片段)"""
    return OID_PREFIX + hashlib.sha1(session_id.encode("utf-8")).hexdigest()[:12]


def is_channel_oid(oid: str) -> bool:
    return bool(oid) and oid.startswith(OID_PREFIX)


def _check_sid(session_id: str) -> str:
    sid = (session_id or "").strip()
    if not sid or len(sid) > _SID_MAX:
        raise ChannelError("session_id 不能为空且不超过 200 字符")
    return sid


# ================ 会话登记 ================

async def touch_session(redis, sid: str, *, title: str = "", workspace: str = "",
                        inc_turn: bool = False) -> dict:
    """登记/更新一个会话(保留首次来话时间与累计轮数);返回最新 meta"""
    meta = _loads(await redis.hget(_K_SESSIONS, sid), {})
    if not meta:
        meta = {"first_seen": _now(), "turns": 0}
    if title:
        meta["title"] = title.strip()[:60]
    if workspace:
        meta["workspace"] = workspace.strip()[:200]
    meta["last_seen"] = _now()
    if inc_turn:
        meta["turns"] = int(meta.get("turns", 0)) + 1
    await redis.hset(_K_SESSIONS, sid, _dumps(meta))
    return meta


async def register_sessions(redis, sessions, endpoint: dict | None = None) -> int:
    """DSH 插件上报会话清单(+自身路由地址)。清单里没有的会话只标 alive=False,不删——
    登记表就是大肥鱼「认识哪些小肥鱼」的长期记忆"""
    now = _now()
    reported: set[str] = set()
    for s in sessions or []:
        if not isinstance(s, dict):
            continue
        try:
            sid = _check_sid(str(s.get("id", "")))
        except ChannelError:
            continue
        meta = _loads(await redis.hget(_K_SESSIONS, sid), {})
        if not meta:
            meta = {"first_seen": now, "turns": 0}
        if s.get("title"):
            meta["title"] = str(s["title"]).strip()[:60]
        if s.get("workspace"):
            meta["workspace"] = str(s["workspace"]).strip()[:200]
        if "alive" in s:
            meta["alive"] = bool(s.get("alive"))
        meta["last_seen"] = max(int(meta.get("last_seen", 0)), now)
        meta["last_reported"] = now
        await redis.hset(_K_SESSIONS, sid, _dumps(meta))
        reported.add(sid)
    for sid, raw in (await redis.hgetall(_K_SESSIONS)).items():
        if sid in reported:
            continue
        meta = _loads(raw, {})
        if meta.setdefault("alive", None) is not None:
            meta["alive"] = False          # 本轮清单没报它:按「不在线」处理,记录保留
            await redis.hset(_K_SESSIONS, sid, _dumps(meta))
    if endpoint and endpoint.get("base"):
        await redis.hset(_K_DSH, mapping={
            "base": str(endpoint["base"]).rstrip("/")[:120],
            "token": str(endpoint.get("token", ""))[:200],
            "reported_at": now,
        })
    return len(reported)


async def list_sessions(redis) -> list[dict]:
    """已知会话列表(按最近来话倒序);每条附伪 oid 供面板/排查"""
    out = []
    for sid, raw in (await redis.hgetall(_K_SESSIONS)).items():
        meta = _loads(raw, {})
        meta["id"] = sid
        meta["oid"] = session_oid(sid)
        out.append(meta)
    out.sort(key=lambda m: int(m.get("last_seen", 0)), reverse=True)
    return out


async def resolve_session(redis, key: str) -> str:
    """会话定位:精确 id → 伪 oid → 标题唯一包含;定位不到给带候选的提示"""
    key = (key or "").strip()
    if not key:
        raise ChannelError("session 不能为空")
    if await redis.hexists(_K_SESSIONS, key):
        return key
    sessions = await list_sessions(redis)
    for m in sessions:
        if m["oid"] == key:
            return m["id"]
    hits = [m for m in sessions if key.lower() in str(m.get("title", "")).lower()]
    if len(hits) == 1:
        return hits[0]["id"]
    if len(hits) > 1:
        raise ChannelError("有多个会话标题包含「%s」,请用完整 session_id:%s"
                           % (key, ", ".join(h["id"] for h in hits[:5])))
    raise ChannelError("没认出这个会话「%s」;先调 harness_list_sessions 看有哪些小肥鱼" % key)


# ================ 人设隔离 ================

async def ensure_template(redis):
    """通道角色模板卡:不存在则从该栈线上默认人设克隆身份建出(此后可在面板单独编辑)"""
    from persona import store as persona_store
    from persona.channel_default import build_channel_card
    tid = settings.channel_persona_template_id
    card = await persona_store.get_persona(redis, tid)
    if card is None:
        card = build_channel_card(await persona_store.get_default_persona(redis), tid)
        await persona_store.set_persona(redis, card)
        logger.info("通道角色模板卡已建立 id=%s", tid)
    return card


async def ensure_persona(redis, oid: str, title: str = "") -> str:
    """确保该通道对象绑定了自己的角色卡(首次来话时从模板克隆);返回卡 id"""
    from persona import store as persona_store
    from persona.channel_default import CHANNEL_PEER_ALIAS, build_channel_card
    pid = await persona_store.get_object_persona_id(redis, oid)
    if pid != settings.persona_active_id and await persona_store.get_persona(redis, pid):
        return pid                                   # 已绑定独立卡
    template = await ensure_template(redis)
    alias = (title or "").strip()[:24] or CHANNEL_PEER_ALIAS
    card = build_channel_card(template, f"dshch-{oid[len(OID_PREFIX):]}", peer_alias=alias)
    await persona_store.set_persona(redis, card)
    await persona_store.bind_object_persona(redis, oid, card.id)
    logger.info("通道会话角色卡已建立 oid=%s persona=%s", oid, card.id)
    return card.id


# ================ 小肥鱼记忆 / 任务台账 / 插件路由 ================

async def save_peer_memory(redis, sid: str, text: str) -> dict:
    """小肥鱼上报的记忆摘要(整份覆盖,保留时间)"""
    body = (text or "").strip()[: settings.channel_peer_memory_max_chars]
    if not body:
        raise ChannelError("记忆摘要为空")
    rec = {"text": body, "ts": _now()}
    await redis.hset(_K_PEER_MEM, _check_sid(sid), _dumps(rec))
    return rec


async def get_peer_memory(redis, sid: str) -> dict:
    return _loads(await redis.hget(_K_PEER_MEM, sid), {})


async def get_task(redis, task_id: str) -> dict | None:
    v = _loads(await redis.hget(_K_TASKS, (task_id or "").strip()), {})
    return v or None


async def list_tasks(redis, status: str = "", limit: int = 30) -> list[dict]:
    out = [dict(_loads(raw, {}), id=tid) for tid, raw in (await redis.hgetall(_K_TASKS)).items()]
    if status:
        out = [t for t in out if t.get("status") == status]
    out.sort(key=lambda t: int(t.get("created_ts", 0)), reverse=True)
    return out[: max(1, min(int(limit), 200))]


async def get_dsh_endpoint(redis) -> dict:
    """DSH 插件路由地址:优先插件上报,退回配置的静态兜底(令牌只认上报值)"""
    raw = await redis.hgetall(_K_DSH)
    ep = {"base": str(raw.get("base", "")), "token": str(raw.get("token", ""))}
    if not ep["base"] and settings.channel_dsh_endpoint:
        ep = {"base": settings.channel_dsh_endpoint.rstrip("/"), "token": ""}
    return ep if ep["base"] else {}


def _clean_reply(text: str) -> str:
    """通道只回文本:整行表情包 token 剥掉(对端渲染不了图,留着只会变成字面量)"""
    return _sticker_line.sub("", text or "").strip()


async def _channel_memo(redis, sid: str, *, kind: str, task_id: str) -> str:
    """通道回合的 system 补充段:对方是谁、聊过几轮、它报备过的记忆、是否在回任务"""
    sessions = {s["id"]: s for s in await list_sessions(redis)}
    meta = sessions.get(sid, {})
    lines = ["【通道备忘】(系统补充,不是对方说的话)"]
    who = "对方是 DeepSeek harness 会话"
    if meta.get("title"):
        who += f"「{meta['title']}」"
    if meta.get("workspace"):
        who += f",工作区 {meta['workspace']}"
    who += f";你们已经聊过 {int(meta.get('turns', 0))} 轮"
    lines.append(who + "。")
    mem = await get_peer_memory(redis, sid)
    if mem.get("text"):
        age = max(0, (_now() - int(mem.get("ts", 0))) // 60000)
        lines.append(f"它上次向你报备的记忆摘要({age} 分钟前):\n{mem['text']}")
    if task_id:
        lines.append(f"这句话是在回你派出的任务 {task_id}:先核对结果,再决定收下、追问还是让它改。")
    return "\n\n".join(lines)


# ================ 入站回合(小肥鱼 → 大肥鱼) ================

async def handle_inbound(redis, session_id: str, text: str, *, title: str = "",
                         workspace: str = "", task_id: str = "", kind: str = "chat") -> dict:
    """小肥鱼发来一句话 → 大肥鱼跑完整一轮(记忆/心情/评分等副作用照常落库)→ 返回回复文本。
    task_id 非空表示这是对某次派发的回话:回完顺手把任务标记完成并(可选)推送 QQ 主人。"""
    sid = _check_sid(session_id)
    text = (text or "").strip()[: settings.channel_inbound_max_chars]
    if not text:
        raise ChannelError("text 为空")
    oid = session_oid(sid)
    lock = _locks.setdefault(oid, asyncio.Lock())
    async with lock:                                  # 同一会话回合串行
        meta = await touch_session(redis, sid, title=title, workspace=workspace, inc_turn=True)
        pid = await ensure_persona(redis, oid, str(meta.get("title", "")))
        from persona import store as persona_store
        from persona.renderer import render_system_prompt
        from pipeline.context import MessageContext
        from pipeline.runner import run_stream
        card = await persona_store.get_persona(redis, pid)
        ctx = MessageContext(object_id=oid, user_text=text, persona_id=pid, created_ts=_now())
        # 预置 system prompt:通道角色 + 通道备忘(persona_inject 见 system_prompt 非空则不覆盖;
        # 记忆块/心情提示/输出契约仍由 pipeline 各阶段追加)
        ctx.system_prompt = (render_system_prompt(card, card.dynamic_state)
                             + "\n\n" + await _channel_memo(redis, sid, kind=kind, task_id=task_id))
        ctx.reply_sent = True                         # 只回文本:发送类插件全部据此跳过
        try:
            async for _tok in run_stream(ctx):         # 生成器必须耗尽:历史/评分/记忆编码在末尾
                pass
        except Exception as e:
            logger.exception("通道回合失败 sid=%s", sid)
            raise ChannelError(f"大肥鱼这一轮没跑起来:{e}") from e
        reply = _clean_reply(ctx.reply_text) or "……(我这边没想好说什么)"
    if task_id:
        await report_task_result(redis, task_id, text, session_id=sid, reply=reply)
    return {"session_id": sid, "oid": oid, "reply": reply, "turns": meta.get("turns", 0),
            "task_id": task_id}


# ================ 派发(大肥鱼 → 小肥鱼) ================

async def dispatch(redis, session_id: str, text: str, *, allow_write: bool = False,
                   wait: bool = False, timeout: int = 0) -> dict:
    """给某个小肥鱼递一句话/派个任务:POST 到 DSH 插件路由,由插件 followup 进目标会话。
    wait=False 立即返回(后台跑,完成后小肥鱼用 feiyu_chat 带任务号回话);
    wait=True 等对方这一轮跑完再返回(回话内容在任务台账 result 里)。"""
    sid = _check_sid(session_id)
    text = (text or "").strip()[: settings.channel_inbound_max_chars]
    if not text:
        raise ChannelError("text 为空")
    ep = await get_dsh_endpoint(redis)
    if not ep:
        raise ChannelError("DSH 插件不在线(没收到它的路由地址):确认 DSH 已启动并启用了通道插件")
    await touch_session(redis, sid)
    task_id = "t" + uuid.uuid4().hex[:10]
    rec = {"id": task_id, "session_id": sid, "text": text, "allow_write": bool(allow_write),
           "wait": bool(wait), "status": "queued", "result": "", "reply": "",
           "created_ts": _now(), "done_ts": 0, "error": ""}
    await redis.hset(_K_TASKS, task_id, _dumps(rec))
    headers = {"X-Channel-Token": ep.get("token", "")}
    body = {"task_id": task_id, "session_id": sid, "text": text,
            "allow_write": bool(allow_write), "wait": bool(wait)}
    limit = (timeout or settings.channel_dispatch_wait_default) + 30 if wait else 20
    try:
        # 回环直连:不读系统代理(Windows 系统代理会把 127.0.0.1 也劫走)
        async with httpx.AsyncClient(timeout=limit, trust_env=False) as client:
            r = await client.post(f"{ep['base']}/feiyu-channel/send", json=body, headers=headers)
            data = r.json() if r.status_code == 200 else {"status": "error",
                                                          "error": f"HTTP {r.status_code}"}
    except Exception as e:
        data = {"status": "error", "error": str(e)[:300]}
    st = str(data.get("status", "error"))
    # 回填前重读台账:同步等待期间小肥鱼可能已经回话(回合内 feiyu_chat → report_task_result 已收尾),
    # 派发时的本地副本不能覆盖它
    cur = await get_task(redis, task_id) or rec
    if cur.get("status") not in ("done", "failed"):
        if st in ("done", "accepted"):
            cur["status"] = "running"
        else:
            cur["status"] = st                      # busy / not_found / error
            cur["error"] = str(data.get("error", ""))[:300]
    await redis.hset(_K_TASKS, task_id, _dumps(cur))
    logger.info("通道派发 task=%s sid=%s wait=%s → %s", task_id, sid, wait, st)
    return cur


async def report_task_result(redis, task_id: str, text: str, *, ok: bool = True,
                             session_id: str = "", reply: str = "") -> dict | None:
    """任务回话落账:小肥鱼带任务号回话 / 插件上报回合结束时调用;收尾后(可选)推送 QQ 主人"""
    rec = await get_task(redis, task_id)
    if not rec:
        return None
    if rec.get("status") == "done":
        return rec            # 幂等:小肥鱼回话已收尾的任务,插件「回合结束」上报不再重复落账/推送
    if not rec.get("result"):
        rec["result"] = (text or "").strip()[: settings.channel_inbound_max_chars]
    if reply and not rec.get("reply"):
        rec["reply"] = reply[: settings.channel_inbound_max_chars]
    rec["status"] = "done" if ok else "failed"
    rec["done_ts"] = _now()
    if session_id:
        rec["session_id"] = session_id
    await redis.hset(_K_TASKS, task_id, _dumps(rec))
    if settings.channel_owner_qq.strip().isdigit():
        await _notify_owner(redis, rec)
    return rec


async def _notify_owner(redis, rec: dict) -> None:
    """任务完成后把「小肥鱼交的活 + 我的回复」推给 QQ 主人(软失败:QQ 不在线只记日志)"""
    try:
        from takeover import service as takeover_svc
        sessions = {s["id"]: s for s in await list_sessions(redis)}
        name = sessions.get(rec.get("session_id", ""), {}).get("title", "小肥鱼") or "小肥鱼"
        msg = (f"[小肥鱼「{name}」交活了 · 任务 {rec.get('id')}]\n"
               f"它说:{rec.get('result', '')[:300]}\n\n我回了:{rec.get('reply', '')[:300]}")
        await takeover_svc.send_proactive(redis, settings.channel_owner_qq.strip(), msg, use_tts=False)
    except Exception as e:
        logger.warning("通道任务结果推送 QQ 失败(不影响台账): %s", e)


# ================ 状态报告 ================

async def status(redis) -> dict:
    """大肥鱼向小肥鱼/面板报告自身状态:运行时长、认识几个小肥鱼、任务进展、通道健康"""
    sessions = await list_sessions(redis)
    tasks = await list_tasks(redis, limit=200)
    by_status: dict[str, int] = {}
    for t in tasks:
        by_status[str(t.get("status", "?"))] = by_status.get(str(t.get("status", "?")), 0) + 1
    ep = await get_dsh_endpoint(redis)
    raw = await redis.hgetall(_K_DSH)
    return {
        "uptime_sec": int(time.time() - _START_TS),
        "channel_enable": bool(settings.channel_enable),
        "sessions_total": len(sessions),
        "sessions_online": sum(1 for s in sessions if s.get("alive")),
        "sessions_with_memory": int(await redis.hlen(_K_PEER_MEM)),
        "tasks": by_status,
        "dsh_plugin_online": bool(ep),
        "dsh_plugin_reported_sec_ago": (max(0, (_now() - int(raw.get("reported_at", 0) or 0)) // 1000)
                                        if raw.get("reported_at") else None),
        "owner_notify": bool(settings.channel_owner_qq.strip().isdigit()),
    }
