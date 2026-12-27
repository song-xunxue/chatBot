"""
Bot 能力 MCP server v2(反向暴露,2026-11-08 第一批 / 2026-11-24 第二批扩容):
把bot面板的能力以 MCP 工具暴露给本机任意 MCP 客户端(如 Claude Code 的 .mcp.json)。
薄壳设计:全部工具经 HTTP 转发本机面板 REST,不直连 redis/WS——
server 进程才持有 NapCat 反向 WS 出站通道,本进程只做 REST 转发。

分栈(两栈 scripts/ 下各一份,内容逐字一致,按脚本所在位置自动判栈,见 stack_env.py):
  Vdafeiyu/scripts/ 下   → 大肥鱼栈(面板 8081,server 名 chatbot-dafeiyu)
  V3.0-local/scripts/ 下 → V3.0-local 栈(面板 8091,server 名 chatbot-local)
  环境变量 PANEL_BASE / PANEL_TOKEN 可覆盖默认面板地址与令牌。

v2 修复(2026-11-24 方案二):
  - 默认 PANEL_BASE 分栈(旧版两份副本字节相同,默认 8091 会跨栈打到 8091 面板)
  - server 名分栈(chatbot-dafeiyu / chatbot-local),同名接入两个栈不再冲突
v2 新增工具(2026-11-24 能力工具化第二批配套,转发 rest_media/rest_memory/rest_sticker):
  send_voice_message(oid, text)       以语音条发送(经 takeover send use_tts=true)
  send_sticker(oid, description)      库内匹配并发表情包(未命中不明发)
  list_stickers()                     表情包库清单(文件名+描述)
  get_memory(oid, limit)              长期记忆检索
  napcat_status()                     NapCat/OneBot 连接态与 QQ 登录态
  generate_image(oid, prompt)         文生图并发送(走 /media/image,与工具共享每日上限)
  sing_song(oid, lyrics, style)       歌声合成并发送(sang=false=降级念白,如实转告)

接入(Claude Code .mcp.json;仓库根 .mcp.json 已配置,不入库):
  {"chatbot-<后缀>": {"command": "C:/Users/26904/anaconda3/envs/mychat/python.exe",
                      "args": ["D:/code/Git_Local/ChatBot/<栈目录>/scripts/bot_mcp_server.py"]}}
令牌默认读所在栈 .env 的 ACCESS_TOKEN;没配时须显式给环境变量 PANEL_TOKEN。

日期: 2026-11-08

2026-11-24
变更说明：
  1. 方案二:默认 PANEL_BASE 分栈+server 名分栈;新增 7 工具
     (语音条/表情包/库清单/长期记忆/NapCat 状态/生图/唱歌),全部 REST 转发零新链路

2026-11-26
变更说明：
  1. 双栈同步:两份副本改为逐字一致——按脚本所在位置自动判栈(面板端口/server 名,见
     stack_env.py),V3.0-local 栈侧副本由仓库根 scripts/ 移入 V3.0-local/scripts/;
     默认令牌不再写死字面量,改为读所在栈 .env 的 ACCESS_TOKEN

2026-12-27 M2 请求时读取本栈令牌，禁用系统代理。
"""
import os

import httpx
from mcp.server.fastmcp import FastMCP

from stack_env import read_env, resolve_stack

_STACK = resolve_stack()   # 按本文件所在栈目录判栈(面板端口/后缀/.env 路径)
PANEL = os.environ.get("PANEL_BASE", f"http://127.0.0.1:{_STACK['panel_port']}")   # 默认本栈面板,环境变量可覆盖
mcp = FastMCP(f"chatbot-{_STACK['suffix']}")   # server 名分栈:两个栈同时接入不冲突


def _headers() -> dict:
    # 每次请求重新读取，避免常驻 MCP 进程持有轮换前的令牌。
    token = os.environ.get("PANEL_TOKEN") or read_env(_STACK["env_file"], "ACCESS_TOKEN")
    if not token:
        raise RuntimeError("本栈面板令牌未配置")
    return {"X-Access-Token": token}


def _forward(method: str, path: str, *, params=None, json=None, timeout: float = 30) -> str:
    """统一转发:非 200 返回错误摘要(给调用方 LLM 看),成功返回响应文本。"""
    r = httpx.request(method, f"{PANEL}{path}", headers=_headers(), trust_env=False,
                      params=params, json=json, timeout=timeout)
    if r.status_code >= 400:
        return f"失败 HTTP {r.status_code}: {r.text[:300]}"
    return r.text


@mcp.tool()
def get_status() -> str:
    """bot 健康状态(服务在线/OneBot 连接/QQ 号)"""
    r = httpx.get(f"{PANEL}/health", timeout=8)
    return r.text


@mcp.tool()
def get_chat_history(oid: str, limit: int = 20) -> str:
    """取bot与某个 QQ 号的最近会话消息(默认 20 条,oid=对方 QQ 号)"""
    r = httpx.get(f"{PANEL}/api/v1/chat/{oid}/messages", headers=_headers(), trust_env=False,
                  params={"limit": limit}, timeout=10)
    if r.status_code != 200:
        return f"查询失败 HTTP {r.status_code}: {r.text[:300]}"
    data = r.json()
    if isinstance(data, list):
        items = data
    else:
        items = data.get("messages") or data.get("items") or []
    out = []
    for m in items[-limit:]:
        who = m.get("sender") or m.get("role") or "?"
        out.append(f"[{who}] {str(m.get('content', ''))[:200]}")
    return "\n".join(out) if out else "(无消息)"


@mcp.tool()
def get_mood(oid: str) -> str:
    """取bot对某个 QQ 号的当前心情值(0-1)与档位"""
    r = httpx.get(f"{PANEL}/api/v1/mood/{oid}", headers=_headers(), trust_env=False, timeout=10)
    return r.text[:500]


@mcp.tool()
def send_message(oid: str, content: str) -> str:
    """以bot的人设身份给某个 QQ 号发一条文本消息(写操作;content 为要发的文本)"""
    r = httpx.post(f"{PANEL}/api/v1/takeover/{oid}/send", headers=_headers(), trust_env=False,
                   json={"content": content}, timeout=60)
    if r.status_code != 200:
        return f"发送失败 HTTP {r.status_code}: {r.text[:300]}"
    d = r.json()
    return f"已发送(delivered={d.get('delivered')}, mode={d.get('mode')})"


@mcp.tool()
def send_voice_message(oid: str, text: str) -> str:
    """以bot的人设身份给某个 QQ 号发一条语音消息(写操作;text 转语音条发出)。
    适合「念给我听/发语音说」类请求;合成失败会自动回退文本。"""
    out = _forward("POST", f"/api/v1/takeover/{oid}/send",
                   json={"content": text, "use_tts": True}, timeout=120)
    return f"语音条请求结果: {out[:400]}"


@mcp.tool()
def send_sticker(oid: str, description: str) -> str:
    """从bot的表情包库匹配一张并发给某个 QQ 号(写操作)。description 用简短中文画面描述;
    库里没有接近的图会返回 matched=false(不乱发),届时改用 send_message 文字表达。"""
    out = _forward("POST", f"/api/v1/media/sticker?oid={oid}",
                   json={"description": description}, timeout=30)
    return out[:400]


@mcp.tool()
def list_stickers(limit: int = 50) -> str:
    """列bot的表情包库(文件名+描述,默认前 50 条)——挑表情包前可先看库里有啥"""
    try:
        response = httpx.get(f"{PANEL}/api/v1/sticker/list", headers=_headers(), trust_env=False, timeout=15)
        items = response.json().get("items", [])
    except Exception as e:
        return f"查询失败: {e}"
    out = []
    for it in items[:limit]:
        name = it.get("name") or it.get("file") or "?"
        desc = str(it.get("desc") or it.get("description") or "")[:60]
        out.append(f"{name}: {desc}" if desc else str(name))
    return "\n".join(out) if out else "(库为空)"


@mcp.tool()
def get_memory(oid: str, limit: int = 20) -> str:
    """取bot对某个 QQ 号的长期记忆(事实/偏好/关系等,默认 20 条)"""
    out = _forward("GET", f"/api/v1/memory/{oid}", params={"limit": limit}, timeout=15)
    return out[:3000]


@mcp.tool()
def napcat_status() -> str:
    """NapCat/OneBot 连接态与 QQ 登录态(掉线排查用)"""
    return _forward("GET", "/api/v1/system/napcat-status", timeout=10)[:800]


@mcp.tool()
def generate_image(oid: str, prompt: str) -> str:
    """生成一张原创图片并发给某个 QQ 号(写操作;文生图)。prompt 用具体中文画面描述。
    次数用尽/服务不可用会返回原因;与 bot 自己的生图工具共享每日上限。"""
    out = _forward("POST", f"/api/v1/media/image?oid={oid}",
                   json={"prompt": prompt}, timeout=180)
    return out[:400]


@mcp.tool()
def sing_song(oid: str, lyrics: str, style: str = "") -> str:
    """唱一段歌词并发语音给某个 QQ 号(写操作)。返回 sang 字段:true=真唱歌,
    false=歌声服务不可用已降级念白(转告时要如实说明现在还不会唱歌)。"""
    out = _forward("POST", f"/api/v1/media/sing?oid={oid}",
                   json={"lyrics": lyrics, "style": style}, timeout=660)
    return out[:400]


if __name__ == "__main__":
    mcp.run()   # stdio(默认)
