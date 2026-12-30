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

2026-11-26
变更说明：
  1. 派发请求带上 timeout(同步等待的秒数):DSH 侧 followup 只入队不等回合跑完,
     插件要自己盯到回合收尾,得知道本侧还能等多久

2026-12-27 M2 增加心跳过期、会话校验、任务原子更新和回执去重。
"""
import asyncio
import hashlib
import json
import logging
import re
import time
import uuid

import httpx
from redis.exceptions import WatchError

from channel import ledger, policy
from channel.policy import ChannelError
from pipeline.turns import busy, run_background, serial_turn

from core.config import settings

logger = logging.getLogger(__name__)

_K_SESSIONS = "mychat:channel:sessions"
_K_PEER_MEM = "mychat:channel:peer_memory"
_K_TASKS = ledger.TASKS
_K_DSH = "mychat:channel:dsh"
OID_PREFIX = "dsh-"
_SID_MAX = 200
_START_TS = time.time()
_sticker_line = re.compile(r"^[ \t]*\[表情包[:：][^\]]{1,40}\][ \t]*\r?\n?", re.M)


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
    if not isinstance(session_id, str):
        raise ChannelError("session_id 必须为字符串")
    sid = session_id.strip()
    if not sid or len(sid) > _SID_MAX:
        raise ChannelError("session_id 不能为空且不超过 200 字符")
    return sid


# ================ 会话登记 ================

async def touch_session(redis, sid: str, *, title: str = "", workspace: str = "",
                        inc_turn: bool = False) -> dict:
    """聊天可更新轮次与来话时间，不能代替插件心跳。"""
    now = _now()

    def update(meta):
        meta.setdefault("first_seen", now)
        meta.setdefault("turns", 0)
        if title:
            meta["title"] = title.strip()[:60]
        if workspace:
            meta["workspace"] = workspace.strip()[:200]
        meta["last_seen"] = now
        if inc_turn:
            meta["turns"] += 1
        return True

    meta, _ = await ledger.change(redis, _K_SESSIONS, sid, update)
    return meta


async def register_sessions(redis, sessions, endpoint: dict | None = None) -> int:
    """整份校验后原子更新会话清单与路由，避免上报覆盖并发聊天轮次。"""
    if not isinstance(sessions, list):
        raise ChannelError("sessions 须为数组")
    ep = policy.route(endpoint) if endpoint is not None else None
    updates = {}
    for s in sessions:
        if not isinstance(s, dict) or not s.get("id"):
            continue
        sid = _check_sid(s["id"])
        patch = {"alive": policy.check_bool(s.get("alive", True), "alive")}
        for field, limit in (("title", 60), ("workspace", 200)):
            if s.get(field):
                patch[field] = str(s[field]).strip()[:limit]
        updates[sid] = patch
    for attempt in range(12):
        async with redis.pipeline(transaction=True) as pipe:
            try:
                await pipe.watch(_K_SESSIONS)
                old = await pipe.hgetall(_K_SESSIONS)
                now = _now()
                changes = {}
                for sid in dict.fromkeys([*updates, *old]):
                    meta = ledger.decode(old.get(sid)) or {"first_seen": now, "turns": 0}
                    if sid in updates:
                        meta.update(updates[sid], last_seen=now, last_reported=now)
                    elif meta.get("alive"):
                        meta["alive"] = False
                    else:
                        continue
                    changes[sid] = _dumps(meta)
                pipe.multi()
                if changes:
                    pipe.hset(_K_SESSIONS, mapping=changes)
                if ep:
                    pipe.hset(_K_DSH, mapping={**ep, "reported_at": now})
                    pipe.expire(_K_DSH, settings.channel_heartbeat_ttl)
                await pipe.execute()
                return len(updates)
            except WatchError:
                pass
        await asyncio.sleep(min(0.001 * 2 ** attempt, 0.05))
    raise ChannelError("会话清单正在更新，请稍后重试", 409)


def _online(meta: dict) -> bool:
    return meta.get("alive") is True and policy.fresh(_now(), meta.get("last_reported"))


async def list_sessions(redis) -> list[dict]:
    """已知会话保留历史。路由与会话各自按最后一次上报时间检查。"""
    out = []
    for sid, raw in (await redis.hgetall(_K_SESSIONS)).items():
        meta = _loads(raw, {})
        out.append(dict(meta, id=sid, oid=session_oid(sid), alive=_online(meta)))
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
    rec = ledger.decode(await redis.hget(_K_TASKS, (task_id or "").strip()))
    return ledger.view(rec, _now()) if rec else None


async def _tasks(redis) -> list[dict]:
    now = _now()
    return [ledger.view(dict(_loads(raw, {}), id=tid), now)
            for tid, raw in (await redis.hgetall(_K_TASKS)).items()]


async def list_tasks(redis, status: str = "", limit: int = 30) -> list[dict]:
    out = [rec for rec in await _tasks(redis) if not status or rec.get("status") == status]
    out.sort(key=lambda t: int(t.get("created_ts", 0)), reverse=True)
    return out[:max(1, min(int(limit), 200))]


async def get_dsh_endpoint(redis) -> dict:
    """旧版无过期时间的路由也要核对时间和地址，静态地址不代表在线。"""
    raw = await redis.hgetall(_K_DSH)
    if not policy.fresh(_now(), raw.get("reported_at")):
        return {}
    try:
        return policy.route(raw)
    except ChannelError:
        return {}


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
    text = _text(text)
    if not isinstance(task_id, str):
        raise ChannelError("task_id 必须为字符串")
    tid = task_id.strip()
    if task_id and not tid:
        raise ChannelError("任务号不能为空白")
    oid = session_oid(sid)
    async with serial_turn(oid):
        nonce = uuid.uuid4().hex
        if tid:
            rec, claimed = await ledger.claim(redis, tid, sid, nonce, _now())
            if not claimed:
                return {"session_id": sid, "oid": oid, "reply": rec.get("reply", ""),
                        "turns": rec.get("turns", 0), "task_id": tid, "status": rec["status"], "replayed": True}
        try:
            result = await _run_turn(redis, sid, oid, text, title, workspace, tid, kind)
            if tid:
                await report_task_result(redis, tid, text, session_id=sid, reply=result["reply"],
                                         nonce=nonce, turns=result["turns"])
            return result
        except (Exception, asyncio.CancelledError):
            if tid:
                await ledger.release(redis, tid, nonce)
            raise


def _text(text: str) -> str:
    if not isinstance(text, str) or not text.strip():
        raise ChannelError("text 为空")
    return text.strip()[:settings.channel_inbound_max_chars]


async def _run_turn(redis, sid: str, oid: str, text: str, title: str, workspace: str, task_id: str, kind: str) -> dict:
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
        raise ChannelError("通道回合未完成", 503) from e
    reply = _clean_reply(ctx.reply_text) or "……(我这边没想好说什么)"
    return {"session_id": sid, "oid": oid, "reply": reply, "turns": meta.get("turns", 0),
            "task_id": task_id}


# ================ 派发(大肥鱼 → 小肥鱼) ================

def _acknowledgement(data: dict) -> tuple[str, str]:
    if not isinstance(data, dict):
        return "unknown", "插件响应格式异常，请核对"
    status = data.get("status")
    if status in ("accepted", "done", "running"):
        # DSH 回合结束不等同于任务成功。只由带任务号的回话或结果回执确认终态。
        return "running", ""
    if status in ("busy", "not_found", "rejected", "error"):
        return status, str(data.get("error", ""))[:300]
    return "unknown", "未获得明确的派发确认，请核对"


async def dispatch(redis, session_id: str, text: str, *, allow_write: bool = False,
                   wait: bool = False, timeout: int = 0, request_id: str = "") -> dict:
    """先落账，再请求插件。显式 request_id 可用于安全重试，返回相同任务而不重复派发。"""
    policy.check_dispatch(allow_write, wait, timeout)
    sid = _check_sid(session_id)
    text = _text(text)
    if not isinstance(request_id, str) or (request_id and not re.fullmatch(r"[a-zA-Z0-9_.:-]{1,128}", request_id)):
        raise ChannelError("request_id 格式不正确")
    task_id = "t" + (uuid.uuid5(uuid.NAMESPACE_URL, "mychat:dispatch:" + request_id).hex
                     if request_id else uuid.uuid4().hex)
    seconds = (timeout or settings.channel_dispatch_wait_default) if wait else 0
    limit = seconds + 30 if wait else 20
    now = _now()
    rec = {"id": task_id, "session_id": sid, "text": text, "allow_write": allow_write,
           "wait": wait, "timeout": seconds, "status": "queued", "result": "", "reply": "",
           "created_ts": now, "deadline_ts": now + limit * 1000, "done_ts": 0, "error": ""}
    if request_id:
        existing = await get_task(redis, task_id)
        if existing:
            ledger.check_request(existing, rec)
            return existing
    ep = await get_dsh_endpoint(redis)
    if not ep:
        raise ChannelError("DSH 插件不在线，请检查最近一次路由上报", 503)
    if not _online(_loads(await redis.hget(_K_SESSIONS, sid), {})):
        raise ChannelError("目标会话不在线，请刷新会话清单", 503)
    stored, created = await ledger.reserve(redis, rec)
    if not created:
        return ledger.view(stored, _now())
    headers = {"X-Channel-Token": ep["token"]}
    body = {"task_id": task_id, "session_id": sid, "text": text,
            "allow_write": allow_write, "wait": wait, "timeout": seconds}
    try:
        # 限定本机直连，不读取系统代理，不跟随重定向。同步等待时告知插件等待上限。
        async with httpx.AsyncClient(timeout=limit, trust_env=False, follow_redirects=False) as client:
            r = await client.post(f"{ep['base']}/feiyu-channel/send", json=body, headers=headers)
            if r.status_code == 200:
                state, error = _acknowledgement(r.json())
            elif r.status_code in (400, 401, 403, 404, 422):
                state, error = "rejected", f"HTTP {r.status_code}"
            else:
                state, error = "unknown", f"HTTP {r.status_code}，请核对"
    except (httpx.HTTPError, OSError, ValueError):
        state, error = "unknown", "连接中断或响应异常，送达状态待核对"
    except Exception as exc:
        state, error = "unknown", f"派发异常({type(exc).__name__})，请核对"
    cur = await ledger.acknowledge(redis, task_id, state, error.replace(ep["token"], "***"), _now())
    logger.info("通道派发 task=%s wait=%s 状态=%s", task_id, wait, cur["status"])
    return cur


async def report_task_result(redis, task_id: str, text: str, *, ok: bool = True,
                             session_id: str = "", reply: str = "", nonce: str = "", turns: int = 0) -> dict | None:
    """只有成功提交终态的调用方能尝试通知。投递失败或不确定时保留台账，禁止重放补发。"""
    policy.check_bool(ok, "ok")
    tid = task_id.strip()
    limit = settings.channel_inbound_max_chars
    if not isinstance(text, str) or not isinstance(session_id, str):
        raise ChannelError("回执字段须为字符串")
    sid = _check_sid(session_id) if session_id else ""
    notify = settings.channel_owner_qq.strip().isdigit()
    rec, won = await ledger.finish(redis, tid, sid, ok, text.strip()[:limit], reply[:limit], _now(),
                                   notify, nonce, turns)
    if won and notify:
        owner = settings.channel_owner_qq.strip()
        if busy(owner):
            # QQ 工具可能仍在等待本次回执。先结束回调，再排队通知，避免双向等待。
            run_background(_finish_notification(redis, rec, owner), f"channel-notify-{tid}")
        else:
            rec = await _finish_notification(redis, rec, owner)
    return ledger.view(rec, _now()) if rec else None


async def _finish_notification(redis, rec: dict, owner: str) -> dict:
    async with serial_turn(owner):
        sent = await _notify_owner(redis, rec)
        return await ledger.note_notification(redis, rec["id"], "sent" if sent else "unknown")


async def _notify_owner(redis, rec: dict) -> bool:
    """任务完成后把「小肥鱼交的活 + 我的回复」推给 QQ 主人(软失败:QQ 不在线只记日志)"""
    try:
        from takeover import service as takeover_svc
        sessions = {s["id"]: s for s in await list_sessions(redis)}
        name = sessions.get(rec.get("session_id", ""), {}).get("title", "小肥鱼") or "小肥鱼"
        label = "已完成" if rec["status"] == "done" else "执行失败"
        msg = (f"[小肥鱼「{name}」{label} · 任务 {rec.get('id')}]\n"
               f"它说:{rec.get('result', '')[:300]}\n\n我回了:{rec.get('reply', '')[:300]}")
        result = await takeover_svc.send_proactive(redis, settings.channel_owner_qq.strip(), msg, use_tts=False)
        return bool(result and result.get("delivered") is True)
    except Exception as e:
        logger.warning("通道任务通知未确认: %s", type(e).__name__)
        return False


# ================ 状态报告 ================

async def status(redis) -> dict:
    """大肥鱼向小肥鱼/面板报告自身状态:运行时长、认识几个小肥鱼、任务进展、通道健康"""
    sessions = await list_sessions(redis)
    tasks = await _tasks(redis)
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
                                        if str(raw.get("reported_at", "")).isdigit() else None),
        "owner_notify": bool(settings.channel_owner_qq.strip().isdigit()),
    }
