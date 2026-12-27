"""
通道 REST(2026-11-25 大肥鱼↔DSH 通道):
通道 MCP(scripts/feiyu_channel_mcp.py)与 DSH 插件经这组端点驱动 channel/service。
只接受 X-Access-Token 请求头，管理端与插件上报分权。通道端点会跑完整对话回合、读写会话登记与任务台账,
而 server 监听 0.0.0.0(面板手机可访问),所以鉴权不能省。

  GET  /channel/status                         大肥鱼状态报告
  GET  /channel/sessions                       已知小肥鱼会话
  POST /channel/sessions                       {sessions:[{id,title,workspace,alive}], endpoint:{base,token}}
  POST /channel/message                        {session_id, text, title?, workspace?, task_id?, kind?} → {reply}
  GET  /channel/memory?session_id=             小肥鱼上报的记忆摘要
  POST /channel/memory                         {session_id, text}
  POST /channel/dispatch                       {session_id, text, allow_write?, wait?, timeout?}
  GET  /channel/tasks?status=&limit=           任务台账
  GET  /channel/task/{task_id}                 单个任务
  POST /channel/task/{task_id}/result          {text, ok?}

日期: 2026-11-25

2026-11-25
变更说明：
  1. 新建:通道十端点(状态/会话登记/入站回合/记忆/派发/任务台账)

2026-12-27 M2 拆分请求头权限，严格校验布尔值及回执。
"""
from fastapi import APIRouter, Body, Depends, Header, HTTPException, Query

from channel import policy, service
from channel.service import ChannelError
from storage.redis_client import get_redis

router = APIRouter(prefix="/api/v1", tags=["channel"])


def _enabled() -> None:
    from core.config import settings
    if not settings.channel_enable:
        raise HTTPException(status_code=404, detail="通道未启用(CHANNEL_ENABLE=false)")


def _auth(role: str):
    def check(token: str = Header(default="", alias="X-Access-Token")):
        if not policy.authenticated(token, role):
            raise HTTPException(status_code=401, detail="通道鉴权失败")

    return Depends(check)


def _err(e: ChannelError) -> HTTPException:
    return HTTPException(status_code=e.status_code, detail=str(e))


def _string(body: dict, key: str, default: str = "") -> str:
    value = body.get(key, default)
    if not isinstance(value, str):
        raise ChannelError(f"{key} 必须为字符串")
    return value


@router.get("/channel/status", dependencies=[_auth("status")])
async def channel_status():
    """大肥鱼状态报告(运行时长/认识几个小肥鱼/任务进展/通道健康)"""
    _enabled()
    return await service.status(await get_redis())


@router.get("/channel/sessions", dependencies=[_auth("admin")])
async def channel_sessions():
    """已知小肥鱼会话列表(按最近来话倒序)"""
    _enabled()
    return {"sessions": await service.list_sessions(await get_redis())}


@router.post("/channel/sessions", dependencies=[_auth("peer")])
async def channel_register_sessions(body: dict = Body(default={})):
    """DSH 插件上报会话清单与自身路由地址(端口每次启动会变,靠这里带过来)"""
    _enabled()
    try:
        sessions = body.get("sessions")
        if not isinstance(sessions, list) or any(not isinstance(row, dict) or not row.get("id") for row in sessions):
            raise ChannelError("清单必须是包含有效会话编号的数组")
        n = await service.register_sessions(await get_redis(), sessions, body.get("endpoint"))
    except ChannelError as e:
        raise _err(e)
    return {"registered": n}


@router.post("/channel/message", dependencies=[_auth("peer")])
async def channel_message(body: dict = Body(default={})):
    """小肥鱼发来一句话 → 大肥鱼回一句(完整一轮,记忆持久化)。task_id 非空=回某次派发"""
    _enabled()
    try:
        return await service.handle_inbound(
            await get_redis(), _string(body, "session_id"), _string(body, "text"),
            title=_string(body, "title"), workspace=_string(body, "workspace"),
            task_id=_string(body, "task_id"), kind=_string(body, "kind", "chat"))
    except ChannelError as e:
        raise _err(e)


@router.get("/channel/memory", dependencies=[_auth("admin")])
async def channel_get_memory(session_id: str = Query(default="")):
    """小肥鱼上报的记忆摘要"""
    _enabled()
    try:
        sid = service._check_sid(session_id)
    except ChannelError as e:
        raise _err(e)
    mem = await service.get_peer_memory(await get_redis(), sid)
    return {"session_id": sid, **mem}


@router.post("/channel/memory", dependencies=[_auth("peer")])
async def channel_post_memory(body: dict = Body(default={})):
    """小肥鱼上报自己的记忆摘要(整份覆盖)"""
    _enabled()
    try:
        rec = await service.save_peer_memory(await get_redis(),
                                             _string(body, "session_id"), _string(body, "text"))
    except ChannelError as e:
        raise _err(e)
    return {"saved": True, **rec}


@router.post("/channel/dispatch", dependencies=[_auth("admin")])
async def channel_dispatch(body: dict = Body(default={})):
    """给小肥鱼递话/派任务。wait=true 等对方这一轮跑完;默认立即返回,完成后对方带任务号回话"""
    _enabled()
    try:
        write = body.get("allow_write", False)
        wait = body.get("wait", False)
        timeout = body.get("timeout", 0)
        policy.check_dispatch(write, wait, timeout)
        return await service.dispatch(
            await get_redis(), _string(body, "session_id"), _string(body, "text"),
            allow_write=write, wait=wait, timeout=timeout, request_id=_string(body, "request_id"))
    except ChannelError as e:
        raise _err(e) from None


@router.get("/channel/tasks", dependencies=[_auth("admin")])
async def channel_tasks(status: str = Query(default=""), limit: int = Query(default=30, ge=1, le=200)):
    """任务台账(按创建时间倒序)"""
    _enabled()
    return {"tasks": await service.list_tasks(await get_redis(), status, limit)}


@router.get("/channel/task/{task_id}", dependencies=[_auth("admin")])
async def channel_task(task_id: str):
    """单个任务"""
    _enabled()
    try:
        rec = await service.get_task(await get_redis(), task_id)
    except ChannelError as e:
        raise _err(e) from None
    if not rec:
        raise HTTPException(status_code=404, detail="任务不存在")
    return rec


@router.post("/channel/task/{task_id}/result", dependencies=[_auth("peer")])
async def channel_task_result(task_id: str, body: dict = Body(default={})):
    """任务回话落账(小肥鱼回话/插件上报回合结束)"""
    _enabled()
    try:
        rec = await service.report_task_result(
            await get_redis(), task_id, _string(body, "text"),
            ok=policy.check_bool(body.get("ok", True), "ok"), session_id=_string(body, "session_id"))
    except ChannelError as e:
        raise _err(e) from None
    if not rec:
        raise HTTPException(status_code=404, detail="任务不存在")
    return rec
