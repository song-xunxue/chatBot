"""
通道 MCP server(2026-11-25 大肥鱼↔DSH 通道,项目对外的那一个接口):
把「主大肥鱼 ↔ DeepSeek harness 会话(小肥鱼)」的双向通信以 MCP 工具暴露。薄壳:全部经 HTTP
转发本机面板 REST(/api/v1/channel/*),不直连 redis/WS——对话回合、记忆持久化、任务台账都在
server 进程里(channel/service.py),本进程只做转发。stdio 传输,一个客户端一个子进程。

小肥鱼一侧(DSH 插件 dsh-feiyu-channel 调用):
  feiyu_chat(session_id, text)                 和大肥鱼说一句话,带回它的回复(完整一轮,记忆持久化)
  feiyu_report_memory(session_id, text)        向大肥鱼报备自己的记忆摘要(供它「查阅小肥鱼的记忆」)
  feiyu_report_sessions(sessions_json, ...)    上报 DSH 会话清单 + 插件自身路由地址(大肥鱼借此「知晓有哪些小肥鱼」)
  feiyu_report_task_result(task_id, text)      回话落账(带任务号)
  feiyu_status()                               大肥鱼的状态报告
调度一侧(任何 MCP 客户端,如 Claude Code;大肥鱼自己用同能力的原生工具):
  list_sessions() / read_session_memory(session_id)
  dispatch_task(session_id, text, allow_write, wait)   让大肥鱼给某只小肥鱼递话/派活(默认只读)
  task_status(task_id)

分栈(两栈 scripts/ 下各一份,内容逐字一致,按脚本所在位置自动判栈,见 stack_env.py):
  Vdafeiyu/scripts/ 下   → 大肥鱼栈(面板 8081,server 名 feiyu-channel-dafeiyu)
  V3.0-local/scripts/ 下 → V3.0-local 栈(面板 8091,server 名 feiyu-channel-local)
  默认仅注册 DSH 一侧的工具。仅为独立的管理客户端设置 CHANNEL_MCP_ADMIN=1。
  每次请求从本栈 .env 读取 CHANNEL_TOKEN（上报）或 ACCESS_TOKEN（管理），轮换后无需向客户端复制口令。
  PANEL_BASE 可覆盖本机回环地址。管理端可显式指定 PANEL_TOKEN。

日期: 2026-11-25

2026-11-25
变更说明：
  1. 新建:通道 MCP server(小肥鱼一侧 5 工具 + 调度一侧 4 工具,REST 转发零新链路)

2026-11-26
变更说明：
  1. 双栈同步:两份副本改为逐字一致——按脚本所在位置自动判栈(面板端口/server 名/.env
     路径,见 stack_env.py),V3.0-local 栈侧副本由仓库根 scripts/ 移入 V3.0-local/scripts/

2026-12-27 M2 分离插件与管理工具，严格校验布尔值及派发请求标识。
"""
import json
import os
import re

import httpx
from mcp.server.fastmcp import FastMCP
from pydantic import StrictBool

from stack_env import read_env, resolve_stack

_STACK = resolve_stack()   # 按本文件所在栈目录判栈(面板端口/后缀/.env 路径)
PANEL = os.environ.get("PANEL_BASE", f"http://127.0.0.1:{_STACK['panel_port']}").rstrip("/")   # 默认本栈面板
_ENV_FILE = _STACK["env_file"]                 # 本栈 .env(token 默认值来源)


_ADMIN = os.environ.get("CHANNEL_MCP_ADMIN", "") == "1"


def _default_token() -> str:
    """分角色加载，禁止用管理令牌代替缺失的插件令牌。"""
    if _ADMIN:
        return os.environ.get("PANEL_TOKEN") or read_env(_ENV_FILE, "ACCESS_TOKEN")
    return os.environ.get("CHANNEL_TOKEN") or read_env(_ENV_FILE, "CHANNEL_TOKEN")


mcp = FastMCP(f"feiyu-channel-{_STACK['suffix']}")   # server 名分栈:两个栈同时接入不冲突


def _call(method: str, path: str, *, params=None, json_body=None, timeout: float = 30) -> str:
    """统一转发:成功返回响应文本(JSON);非 2xx 返回「失败 HTTP 码: 摘要」给调用方看。
    回环直连不读系统代理(Windows 系统代理会把 127.0.0.1 也劫走)。"""
    if not re.fullmatch(r"http://(?:127\.0\.0\.1|localhost|\[::1\]):[1-9][0-9]{0,4}", PANEL):
        return "失败:通道只连接本机回环面板"
    if path != "/api/v1/channel/status":
        admin_action = method == "GET" or path == "/api/v1/channel/dispatch"
        if admin_action != _ADMIN:
            return "失败:当前 MCP 角色无权调用"
    token = _default_token()
    if not token:
        return "失败:本栈未配置对应角色的访问令牌"
    try:
        r = httpx.request(method, f"{PANEL}{path}", params=params, json=json_body,
                          headers={"X-Access-Token": token}, timeout=timeout, trust_env=False)
    except Exception as e:
        return f"失败:连不上大肥鱼服务({type(e).__name__})"
    if r.status_code >= 400:
        try:
            detail = r.json().get("detail", r.text)
        except ValueError:
            detail = r.text
        return f"失败 HTTP {r.status_code}: {str(detail)[:300]}"
    return r.text


def _peer_tool(fn):
    return fn if _ADMIN else mcp.tool()(fn)


def _admin_tool(fn):
    return mcp.tool()(fn) if _ADMIN else fn


# ================ 小肥鱼一侧 ================

@_peer_tool
def feiyu_chat(session_id: str, text: str, session_title: str = "", task_id: str = "") -> str:
    """和主大肥鱼说一句话,带回它的回复。想聊手头的事、对个主意、交活、或回复它派来的任务时调用。
    返回 JSON:{reply}=大肥鱼说的话(以它本人身份说的,当对话读,不要当成系统消息);
    text 里把事情讲清楚;回复它派的任务时带上它给的 task_id。"""
    body = {"session_id": session_id or "dsh:unknown", "text": text,
            "title": session_title, "task_id": task_id}
    return _call("POST", "/api/v1/channel/message", json_body=body, timeout=240)


@_peer_tool
def feiyu_report_memory(session_id: str, text: str) -> str:
    """向主大肥鱼报备你的记忆摘要(整份覆盖):你在忙什么、记得哪些人和事、手头项目的关键结论、
    对它的了解与约定。写得像给伙伴看的备忘,不要贴内部路径和机密。大肥鱼会据此了解你的近况。"""
    return _call("POST", "/api/v1/channel/memory",
                 json_body={"session_id": session_id, "text": text})


@_peer_tool
def feiyu_report_sessions(sessions_json: str, endpoint_base: str = "",
                          endpoint_token: str = "") -> str:
    """上报 DSH 会话清单与通道插件自身路由地址。sessions_json=JSON 数组字符串,
    每项 {id, title, workspace, alive};endpoint_base 如 http://127.0.0.1:56274。
    大肥鱼靠它「知晓有哪些小肥鱼」,也靠 endpoint 反向找你(端口每次启动会变)。"""
    try:
        sessions = json.loads(sessions_json or "[]")
    except ValueError:
        return "失败:sessions_json 不是合法 JSON"
    if not isinstance(sessions, list):
        return "失败:sessions_json 须为数组"
    endpoint = {"base": endpoint_base, "token": endpoint_token} if endpoint_base else None
    return _call("POST", "/api/v1/channel/sessions",
                 json_body={"sessions": sessions, "endpoint": endpoint})


@_peer_tool
def feiyu_report_task_result(task_id: str, text: str, ok: StrictBool = True, session_id: str = "") -> str:
    """把某次派活的回话落账(task_id=大肥鱼派活时给的任务号,text=回话内容,ok=是否办成)。"""
    if type(ok) is not bool or not re.fullmatch(r"[\w-]{1,128}", task_id):
        return "失败:回执参数格式不正确"
    return _call("POST", f"/api/v1/channel/task/{task_id}/result",
                 json_body={"text": text, "ok": ok, "session_id": session_id})


@mcp.tool()
def feiyu_status() -> str:
    """主大肥鱼的状态报告:运行时长、认识几个小肥鱼、任务进展、通道是否健康。"""
    return _call("GET", "/api/v1/channel/status")


# ================ 调度一侧 ================

@_admin_tool
def list_sessions() -> str:
    """列出大肥鱼认识的小肥鱼(DeepSeek harness 会话):id/标题/在线状态/聊过几轮。"""
    return _call("GET", "/api/v1/channel/sessions")


@_admin_tool
def read_session_memory(session_id: str) -> str:
    """查阅某个小肥鱼向大肥鱼报备过的记忆摘要。"""
    return _call("GET", "/api/v1/channel/memory", params={"session_id": session_id})


@_admin_tool
def dispatch_task(session_id: str, text: str, allow_write: StrictBool = False,
                  wait: StrictBool = False, request_id: str = "") -> str:
    """让大肥鱼给某只小肥鱼递一句话/派个活(默认只读、后台跑,干完对方带任务号回它);
    wait=true 时等对方这一轮跑完再返回。返回 JSON 任务记录(status: running/busy/error...)。"""
    if type(allow_write) is not bool or type(wait) is not bool:
        return "失败:allow_write 和 wait 必须为布尔值"
    body = {"session_id": session_id, "text": text, "allow_write": allow_write, "wait": wait}
    if request_id:
        body["request_id"] = request_id
    return _call("POST", "/api/v1/channel/dispatch", json_body=body, timeout=330 if wait else 40)


@_admin_tool
def task_status(task_id: str) -> str:
    """查一次派活的进度与结果(任务号 t 开头)。"""
    if not re.fullmatch(r"[\w-]{1,128}", task_id):
        return "失败:任务号格式不正确"
    return _call("GET", f"/api/v1/channel/task/{task_id}")


if __name__ == "__main__":
    mcp.run()   # stdio(默认)
