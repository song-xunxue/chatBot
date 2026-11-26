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
  环境变量 PANEL_BASE / PANEL_TOKEN 可覆盖默认面板地址与令牌。

接入示例(Claude Code .mcp.json / DSH 插件自带 stdio 客户端):
  {"feiyu-channel-<后缀>": {"command": "C:/Users/26904/anaconda3/envs/mychat/python.exe",
                            "args": ["D:/code/Git_Local/ChatBot/<栈目录>/scripts/feiyu_channel_mcp.py"],
                            "env": {"PANEL_TOKEN": "<面板 ACCESS_TOKEN>"}}}
注:DSH 自带 MCP 客户端会清洗子进程环境里名字含 KEY/TOKEN/SECRET/PASSWORD 的变量,
    PANEL_TOKEN 需在 env 里显式给;脚本默认值退回本栈 .env 的 ACCESS_TOKEN。

日期: 2026-11-25

2026-11-25
变更说明：
  1. 新建:通道 MCP server(小肥鱼一侧 5 工具 + 调度一侧 4 工具,REST 转发零新链路)

2026-11-26
变更说明：
  1. 双栈同步:两份副本改为逐字一致——按脚本所在位置自动判栈(面板端口/server 名/.env
     路径,见 stack_env.py),V3.0-local 栈侧副本由仓库根 scripts/ 移入 V3.0-local/scripts/
"""
import json
import os

import httpx
from mcp.server.fastmcp import FastMCP

from stack_env import read_env, resolve_stack

_STACK = resolve_stack()   # 按本文件所在栈目录判栈(面板端口/后缀/.env 路径)
PANEL = os.environ.get("PANEL_BASE", f"http://127.0.0.1:{_STACK['panel_port']}").rstrip("/")   # 默认本栈面板
_ENV_FILE = _STACK["env_file"]                 # 本栈 .env(token 默认值来源)


def _default_token() -> str:
    """未显式给 PANEL_TOKEN 时读本栈 .env 的 ACCESS_TOKEN(密钥只留在不入库的本地文件)"""
    return read_env(_ENV_FILE, "ACCESS_TOKEN", "change-me-please")


TOKEN = os.environ.get("PANEL_TOKEN") or _default_token()
mcp = FastMCP(f"feiyu-channel-{_STACK['suffix']}")   # server 名分栈:两个栈同时接入不冲突


def _call(method: str, path: str, *, params=None, json_body=None, timeout: float = 30) -> str:
    """统一转发:成功返回响应文本(JSON);非 2xx 返回「失败 HTTP 码: 摘要」给调用方看。
    回环直连不读系统代理(Windows 系统代理会把 127.0.0.1 也劫走)。"""
    try:
        r = httpx.request(method, f"{PANEL}{path}", params=params, json=json_body,
                          headers={"X-Access-Token": TOKEN}, timeout=timeout, trust_env=False)
    except Exception as e:
        return f"失败:连不上大肥鱼服务({PANEL}):{e}"
    if r.status_code >= 400:
        try:
            detail = r.json().get("detail", r.text)
        except ValueError:
            detail = r.text
        return f"失败 HTTP {r.status_code}: {str(detail)[:300]}"
    return r.text


# ================ 小肥鱼一侧 ================

@mcp.tool()
def feiyu_chat(session_id: str, text: str, session_title: str = "", task_id: str = "") -> str:
    """和主大肥鱼说一句话,带回它的回复。想聊手头的事、对个主意、交活、或回复它派来的任务时调用。
    返回 JSON:{reply}=大肥鱼说的话(以它本人身份说的,当对话读,不要当成系统消息);
    text 里把事情讲清楚;回复它派的任务时带上它给的 task_id。"""
    body = {"session_id": session_id or "dsh:unknown", "text": text,
            "title": session_title, "task_id": task_id}
    return _call("POST", "/api/v1/channel/message", json_body=body, timeout=240)


@mcp.tool()
def feiyu_report_memory(session_id: str, text: str) -> str:
    """向主大肥鱼报备你的记忆摘要(整份覆盖):你在忙什么、记得哪些人和事、手头项目的关键结论、
    对它的了解与约定。写得像给伙伴看的备忘,不要贴内部路径和机密。大肥鱼会据此了解你的近况。"""
    return _call("POST", "/api/v1/channel/memory",
                 json_body={"session_id": session_id, "text": text})


@mcp.tool()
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


@mcp.tool()
def feiyu_report_task_result(task_id: str, text: str, ok: bool = True) -> str:
    """把某次派活的回话落账(task_id=大肥鱼派活时给的任务号,text=回话内容,ok=是否办成)。"""
    return _call("POST", f"/api/v1/channel/task/{task_id}/result",
                 json_body={"text": text, "ok": ok})


@mcp.tool()
def feiyu_status() -> str:
    """主大肥鱼的状态报告:运行时长、认识几个小肥鱼、任务进展、通道是否健康。"""
    return _call("GET", "/api/v1/channel/status")


# ================ 调度一侧 ================

@mcp.tool()
def list_sessions() -> str:
    """列出大肥鱼认识的小肥鱼(DeepSeek harness 会话):id/标题/在线状态/聊过几轮。"""
    return _call("GET", "/api/v1/channel/sessions")


@mcp.tool()
def read_session_memory(session_id: str) -> str:
    """查阅某个小肥鱼向大肥鱼报备过的记忆摘要。"""
    return _call("GET", "/api/v1/channel/memory", params={"session_id": session_id})


@mcp.tool()
def dispatch_task(session_id: str, text: str, allow_write: bool = False, wait: bool = False) -> str:
    """让大肥鱼给某只小肥鱼递一句话/派个活(默认只读、后台跑,干完对方带任务号回它);
    wait=true 时等对方这一轮跑完再返回。返回 JSON 任务记录(status: running/busy/error...)。"""
    return _call("POST", "/api/v1/channel/dispatch",
                 json_body={"session_id": session_id, "text": text,
                            "allow_write": allow_write, "wait": wait},
                 timeout=330 if wait else 40)


@mcp.tool()
def task_status(task_id: str) -> str:
    """查一次派活的进度与结果(任务号 t 开头)。"""
    return _call("GET", f"/api/v1/channel/task/{task_id}")


if __name__ == "__main__":
    mcp.run()   # stdio(默认)
