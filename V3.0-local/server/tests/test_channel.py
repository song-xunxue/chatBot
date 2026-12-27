"""
通道单测(2026-11-25 大肥鱼↔DSH 通道):channel/service(会话登记/人设隔离/入站回合/派发/任务台账/
小肥鱼记忆/状态)+ 大肥鱼侧 harness_* 工具(含防递归护栏与注册门控)+ REST 端点函数 +
通道 MCP server 脚本(转发形制)。LLM 用 mock provider,HTTP 用替身,不真调外部。

日期: 2026-11-25

2026-11-25
变更说明：
  1. 新增:通道全路径单测

2026-11-26
变更说明：
  1. 双栈同步(本文件两栈逐字一致):MCP 脚本测试改读本栈 scripts/ 下那一份,新增「默认值跟栈走」
     断言(面板端口/server 名/.env/redis 端口由脚本位置决定)、PANEL_BASE 覆盖、非栈目录报错
  2. 派发请求带 timeout(同步等待的秒数)断言——DSH 侧 followup 只入队,插件据此自己盯回合收尾
"""
import importlib.util
import json
from pathlib import Path

import pytest

import storage.redis_client as redis_client
from core.config import settings
from llm.base import Delta
from tools.base import ToolContext, ToolRegistry


class _MockProvider:
    """流式 mock:固定回一句,并记录收到的 messages"""
    name = "mock"

    def __init__(self, reply="好呀,收到"):
        self.reply = reply
        self.calls = []

    async def stream_chat(self, messages, model="", **opts):
        self.calls.append(messages)
        yield Delta(text=self.reply)


@pytest.fixture
async def env(fake_redis, monkeypatch, tmp_path):
    """通道测试前置:fake redis 注入 + 人设卡落盘指到临时目录(不污染真实 server/data/persona)"""
    from persona import store as persona_store
    from mood import service as mood_service
    from memory.coordinator import reset_coordinator
    monkeypatch.setattr(redis_client, "_redis", fake_redis)
    monkeypatch.setattr(persona_store, "_PERSONA_DIR", tmp_path / "persona")
    reset_coordinator()
    await persona_store.init_default_if_absent(fake_redis)
    await mood_service.seed_default_kinds(fake_redis)
    monkeypatch.setattr(settings, "channel_enable", True)
    monkeypatch.setattr(settings, "channel_owner_qq", "")
    monkeypatch.setattr(settings, "channel_allowed_qq", "10001")
    return fake_redis


def _use_provider(monkeypatch, reply="好呀,收到"):
    from pipeline.context import MessageContext  # noqa: F401  (确保 pipeline 包已导入)
    p = _MockProvider(reply)
    monkeypatch.setattr("pipeline.stages.get_provider", lambda n: p)
    return p


# ================ 基础:伪 oid / 会话登记 / 定位 ================

def test_session_oid_stable():
    from channel.service import is_channel_oid, session_oid
    a = session_oid("session-abc")
    assert a.startswith("dsh-") and len(a) == len("dsh-") + 12
    assert a == session_oid("session-abc") and a != session_oid("session-xyz")
    assert is_channel_oid(a) and not is_channel_oid("10001") and not is_channel_oid("")


async def test_register_and_list_sessions(env):
    from channel import service
    n = await service.register_sessions(env, [
        {"id": "s1", "title": "写周报", "workspace": "D:/w", "alive": True},
        {"id": "s2", "title": "修 bug", "alive": True},
        "bad", {"id": ""}],
        endpoint={"base": "http://127.0.0.1:56274/", "token": "tok"})
    assert n == 2
    sessions = await service.list_sessions(env)
    assert [s["id"] for s in sessions] == ["s1", "s2"]
    assert sessions[0]["title"] == "写周报" and sessions[0]["workspace"] == "D:/w"
    assert sessions[0]["alive"] is True and sessions[0]["oid"].startswith("dsh-")
    ep = await service.get_dsh_endpoint(env)
    assert ep == {"base": "http://127.0.0.1:56274", "token": "tok"}


async def test_reregister_keeps_history_and_marks_offline(env):
    """清单里不再上报的会话只标不在线,登记与轮数保留(=大肥鱼长期记得有哪些小肥鱼)"""
    from channel import service
    await service.register_sessions(env, [{"id": "s1"}, {"id": "s2"}])
    await env.hset(service._K_SESSIONS, "s1",
                      json.dumps({"turns": 7, "first_seen": 1, "alive": True}))
    await service.register_sessions(env, [{"id": "s2", "alive": True}])
    sessions = {s["id"]: s for s in await service.list_sessions(env)}
    assert sessions["s1"]["alive"] is False and sessions["s1"]["turns"] == 7
    assert sessions["s2"]["alive"] is True


async def test_resolve_session(env):
    from channel import service
    from channel.service import ChannelError
    await service.register_sessions(env, [{"id": "s-1", "title": "写周报"}, {"id": "s-2", "title": "修 bug"},
                                          {"id": "s-3", "title": "写周报v2"}])
    assert await service.resolve_session(env, "s-1") == "s-1"                      # 精确 id
    assert await service.resolve_session(env, service.session_oid("s-2")) == "s-2"  # 伪 oid
    assert await service.resolve_session(env, "修") == "s-2"                       # 标题唯一包含
    with pytest.raises(ChannelError, match="多个"):
        await service.resolve_session(env, "写周报")
    with pytest.raises(ChannelError, match="没认出"):
        await service.resolve_session(env, "不存在")


def test_channel_card_keeps_voice_but_not_private_backstory():
    """通道角色卡只沿用 QQ 侧人设的「声音」(名字/性格/喜好/口癖),
    不克隆 description(那是角色对 QQ 一侧的私人背景故事,不带进工作通道)"""
    from persona.channel_default import CHANNEL_DESCRIPTION, build_channel_card
    from persona.models import PersonaCard, Preferences, Profile
    base = PersonaCard(id="default", name="某角色", description="QQ 侧的私人背景故事XYZ",
                       personality="活泼", user_alias="某称呼",
                       profile=Profile(speech_style="短句", catchphrase="某口癖"),
                       preferences=Preferences(likes=["白米饭"]))
    card = build_channel_card(base, "channel_template", peer_alias="写周报")
    assert card.description == CHANNEL_DESCRIPTION and "XYZ" not in str(card.to_dict())
    assert card.name == "某角色" and card.personality == "活泼"      # 声音沿用
    assert card.profile.catchphrase == "某口癖" and card.preferences.likes == ["白米饭"]
    assert card.user_alias == "写周报" and "工作通道" in card.creator_notes
    assert "某称呼" not in card.creator_notes + card.user_description   # QQ 侧称呼不带进通道
    # 基础卡缺失字段也不炸
    bare = build_channel_card(PersonaCard(id="default", name=""), "ct")
    assert bare.profile is not None and bare.preferences is not None

# ================ 入站回合:跑完整一轮 + 人设隔离 ================

async def test_inbound_turn_persists_and_isolates_persona(env, monkeypatch):
    """小肥鱼来话 → 大肥鱼回话;历史/轮数按伪 oid 落库;绑独立通道卡,默认(QQ)卡不被改写"""
    from persona import store as persona_store
    from channel import service
    p = _use_provider(monkeypatch, "行,你先把复现步骤发我\n我看看")
    default_before = (await persona_store.get_default_persona(env)).to_dict()

    out = await service.handle_inbound(env, "session-a", "帮我看看这个崩溃", title="修崩溃")

    assert out["reply"] == "行,你先把复现步骤发我\n我看看"
    oid = out["oid"]
    assert oid == service.session_oid("session-a") and out["turns"] == 1
    # 人设:通道对象绑了自己的卡(非默认卡);默认卡逐字段不变
    pid = await persona_store.get_object_persona_id(env, oid)
    assert pid.startswith("dshch-")
    card = await persona_store.get_persona(env, pid)
    assert card.user_alias == "修崩溃" and "工作通道" in card.creator_notes
    assert (await persona_store.get_default_persona(env)).to_dict() == default_before
    # 模板卡已建立,身份沿用默认卡
    template = await persona_store.get_persona(env, settings.channel_persona_template_id)
    assert template.name == (await persona_store.get_default_persona(env)).name
    # system prompt:通道角色 + 通道备忘(对方是谁);history 落在伪 oid 下
    sysc = p.calls[0][0].content
    assert "工作通道" in sysc and "通道备忘" in sysc and "修崩溃" in sysc
    assert await env.exists("mychat:chat:" + oid + ":blocks")
    # 再来一句:轮数累加,复用同一张卡
    await service.handle_inbound(env, "session-a", "在吗", title="修崩溃")
    assert (await service.list_sessions(env))[0]["turns"] == 2
    assert await persona_store.get_object_persona_id(env, oid) == pid


async def test_inbound_strips_sticker_token(env, monkeypatch):
    """通道只回文本:整行表情包 token 剥掉(对端渲染不了图)"""
    from channel import service
    _use_provider(monkeypatch, "好呀\n[表情包: 猫猫开心点头]")
    out = await service.handle_inbound(env, "session-a", "来嘛")
    assert out["reply"] == "好呀"


async def test_inbound_task_marks_done_and_notifies_owner(env, monkeypatch):
    """带任务号的回话:任务落账为完成;配了主人 QQ 则推送「它说 + 我回了」"""
    from channel import service
    _use_provider(monkeypatch, "可以,就这样合")
    await service.register_sessions(env, [{"id": "session-a", "title": "写周报"}])
    await env.hset(service._K_TASKS, "tabc", json.dumps({"id": "tabc", "session_id": "session-a",
                                                        "text": "写周报", "status": "running"}))
    sent = []

    async def _fake_send(redis, oid, content, use_tts=None):
        sent.append((oid, content))

    monkeypatch.setattr("takeover.service.send_proactive", _fake_send)
    out = await service.handle_inbound(env, "session-a", "周报写完了", task_id="tabc")
    assert out["task_id"] == "tabc" and sent == []            # 未配主人 QQ:不推送
    monkeypatch.setattr(settings, "channel_owner_qq", "10001")
    await env.hset(service._K_TASKS, "tdef", json.dumps({"id": "tdef", "session_id": "session-a",
                                                        "text": "改标题", "status": "running"}))
    await service.handle_inbound(env, "session-a", "标题改好了", task_id="tdef")
    task = await service.get_task(env, "tdef")
    assert task["status"] == "done" and task["result"] == "标题改好了" and task["reply"] == "可以,就这样合"
    assert len(sent) == 1 and sent[0][0] == "10001" and "标题改好了" in sent[0][1]


async def test_inbound_rejects_empty(env):
    from channel import service
    from channel.service import ChannelError
    with pytest.raises(ChannelError):
        await service.handle_inbound(env, "session-a", "   ")
    with pytest.raises(ChannelError):
        await service.handle_inbound(env, "", "hi")


# ================ 派发(大肥鱼 → 小肥鱼) ================

class _FakeHttp:
    """httpx.AsyncClient 替身:记录请求,按预设回包/抛错"""
    last = None
    reply = {"status": "accepted"}
    raise_err = None

    def __init__(self, **kw):
        self.kw = kw

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def post(self, url, json=None, headers=None):
        _FakeHttp.last = {"url": url, "json": json, "headers": headers}
        if _FakeHttp.raise_err:
            raise _FakeHttp.raise_err
        return type("_R", (), {"status_code": 200, "json": lambda self: _FakeHttp.reply})()


@pytest.fixture
def fake_http(monkeypatch):
    import channel.service as svc
    monkeypatch.setattr(svc.httpx, "AsyncClient", _FakeHttp)
    _FakeHttp.last, _FakeHttp.reply, _FakeHttp.raise_err = None, {"status": "accepted"}, None
    return _FakeHttp


async def test_dispatch_requires_plugin_online(env):
    """插件没上报路由地址 → 明确报「不在线」,不留下任务记录"""
    from channel import service
    from channel.service import ChannelError
    with pytest.raises(ChannelError, match="不在线"):
        await service.dispatch(env, "s1", "去查个东西")
    assert await env.hlen(service._K_TASKS) == 0


async def test_dispatch_posts_to_plugin_and_logs_task(env, fake_http):
    from channel import service
    await service.register_sessions(env, [{"id": "s1"}],
                                    endpoint={"base": "http://127.0.0.1:56274", "token": "ktok"})
    rec = await service.dispatch(env, "s1", "帮我查一下 x 的用法", allow_write=False)
    assert rec["status"] == "running" and rec["id"].startswith("t")
    assert fake_http.last["url"] == "http://127.0.0.1:56274/feiyu-channel/send"
    assert fake_http.last["headers"] == {"X-Channel-Token": "ktok"}
    assert fake_http.last["json"] == {"task_id": rec["id"], "session_id": "s1",
                                      "text": "帮我查一下 x 的用法", "allow_write": False,
                                      "wait": False, "timeout": 0}
    assert (await service.get_task(env, rec["id"]))["status"] == "running"
    # 插件回 busy / 出异常:如实落账,不抛
    fake_http.reply = {"status": "busy", "error": "正忙"}
    rec2 = await service.dispatch(env, "s1", "再查个", wait=True)
    assert rec2["status"] == "busy" and rec2["wait"] is True
    # 同步等待要把「本侧还能等多久」告诉插件(它得自己盯到小肥鱼这一轮收尾)
    assert fake_http.last["json"]["wait"] is True
    assert fake_http.last["json"]["timeout"] == settings.channel_dispatch_wait_default
    rec_short = await service.dispatch(env, "s1", "再查个", wait=True, timeout=45)
    assert rec_short["status"] == "busy" and fake_http.last["json"]["timeout"] == 45
    fake_http.raise_err = RuntimeError("connection refused")
    rec3 = await service.dispatch(env, "s1", "x")
    assert rec3["status"] == "unknown" and "核对" in rec3["error"]


async def test_static_address_cannot_replace_authenticated_heartbeat(env, monkeypatch):
    from channel import service
    monkeypatch.setattr(settings, "channel_dsh_endpoint", "http://127.0.0.1:60000/")
    assert await service.get_dsh_endpoint(env) == {}
    await service.register_sessions(env, [], endpoint={"base": "http://127.0.0.1:1", "token": "a"})
    assert (await service.get_dsh_endpoint(env))["base"] == "http://127.0.0.1:1"   # 上报值优先


async def test_dispatch_wait_keeps_reply_arrived_during_turn(env, fake_http):
    """同步等回话:等待期间对方已回话并收尾(回合内 feiyu_chat),派发收尾不得用本地副本覆盖它"""
    from channel import service

    class _Http(_FakeHttp):
        async def post(self, url, json=None, headers=None):
            # 模拟「回合内对方已带任务号回话」:台账先被收尾,插件随后才回 done
            await service.report_task_result(env, json["task_id"], "查到了:x 要传字符串",
                                             session_id="s1", reply="行,谢啦")
            _FakeHttp.reply = {"status": "done"}
            return await super().post(url, json=json, headers=headers)

    import channel.service as svc
    monkey = svc.httpx.AsyncClient
    svc.httpx.AsyncClient = _Http
    try:
        await service.register_sessions(env, [{"id": "s1"}],
                                        endpoint={"base": "http://127.0.0.1:56274", "token": "k"})
        rec = await service.dispatch(env, "s1", "帮我查下 x", wait=True)
    finally:
        svc.httpx.AsyncClient = monkey
    assert rec["status"] == "done" and rec["result"] == "查到了:x 要传字符串" and rec["reply"] == "行,谢啦"
    # 幂等:插件「回合结束」再报一次不覆盖、不改状态
    await service.report_task_result(env, rec["id"], "(这一轮跑完了,但没有专门回话)", ok=False)
    assert (await service.get_task(env, rec["id"]))["status"] == "done"

# ================ 大肥鱼侧工具 ================

async def test_tools_list_read_and_guard(env):
    from channel import service
    from tools.channel import HarnessDispatch, HarnessListSessions, HarnessReadMemory, HarnessSend, HarnessTaskStatus
    await service.register_sessions(env, [{"id": "s1", "title": "写周报", "alive": True}])
    await service.save_peer_memory(env, "s1", "在写第 3 版周报,数据源已核对")
    qq = ToolContext(redis=env, object_id="10001")            # QQ 侧(真人)
    listed = await HarnessListSessions().execute({}, qq)
    assert "session_id=s1" in listed and "写周报" in listed and "在线" in listed
    mem = await HarnessReadMemory().execute({"session": "写周报"}, qq)
    assert "第 3 版周报" in mem
    assert "失败" in await HarnessReadMemory().execute({"session": "nope"}, qq)   # 定位不到→提示文本
    assert "没有这个任务号" in await HarnessTaskStatus().execute({"task_id": "tnope"}, qq)


async def test_tools_block_relay_inside_channel(env, fake_http):
    """防递归:通道回合(对象是小肥鱼)里不能再把话转给别的会话,也不发任何请求"""
    from channel import service
    from tools.channel import HarnessDispatch, HarnessSend
    peer = ToolContext(redis=env, object_id=service.session_oid("s1"))
    assert "不能把话再转给别的会话" in await HarnessSend().execute({"session": "s2", "text": "hi"}, peer)
    assert "不能把话再转给别的会话" in await HarnessDispatch().execute({"session": "s2", "task": "hi"}, peer)
    assert fake_http.last is None


async def test_tools_send_and_dispatch_from_qq_side(env, fake_http):
    from channel import service
    from tools.channel import HarnessDispatch, HarnessSend, HarnessTaskStatus
    await service.register_sessions(env, [{"id": "s1", "title": "写周报"}],
                                    endpoint={"base": "http://127.0.0.1:56274", "token": "k"})
    qq = ToolContext(redis=env, object_id="10001")
    out = await HarnessDispatch().execute({"session": "写周报", "task": "查 x"}, qq)
    assert "已送到" in out and "别替它编结果" in out
    assert fake_http.last["json"]["wait"] is False and fake_http.last["json"]["allow_write"] is False
    out2 = await HarnessSend().execute({"session": "s1", "text": "在吗", "wait_seconds": 30}, qq)
    assert "已送到" in out2
    assert fake_http.last["json"]["wait"] is True
    tid = fake_http.last["json"]["task_id"]
    assert "它正在干" in await HarnessTaskStatus().execute({"task_id": tid}, qq)
    # 当面问话等到回话:对方在回合内回话(台账被收尾)后插件才回 done → 工具把回话带回来
    async def _post_done(self, url, json=None, headers=None):
        await service.report_task_result(env, json["task_id"], "在,啥事", session_id="s1", reply="没事")
        return type("_R", (), {"status_code": 200, "json": lambda s: {"status": "done"}})()

    orig_post = _FakeHttp.post
    _FakeHttp.post = _post_done
    try:
        got = await HarnessSend().execute({"session": "s1", "text": "在吗"}, qq)
    finally:
        _FakeHttp.post = orig_post
    assert "它回话了:在,啥事" in got and "你在通道里回了它:没事" in got
    assert "失败" in await HarnessDispatch().execute({"session": "不存在"}, qq)   # 定位失败→提示文本
    assert "没送出去" not in out


def test_register_builtin_tools_channel_gating(monkeypatch):
    from tools.builtin import register_builtin_tools
    monkeypatch.setattr(settings, "web_search_enable", False)
    monkeypatch.setattr(settings, "channel_enable", True)
    reg = ToolRegistry()
    register_builtin_tools(reg)
    assert {n for n in ("harness_list_sessions", "harness_read_memory", "harness_send",
                        "harness_dispatch", "harness_task_status") if reg.get(n)}.__len__() == 5
    monkeypatch.setattr(settings, "channel_enable", False)
    reg2 = ToolRegistry()
    register_builtin_tools(reg2)
    assert not [t for t in reg2.all() if t.name.startswith("harness_")]


# ================ REST 端点函数 ================

async def test_rest_endpoints(env, monkeypatch):
    from api import rest_channel
    from fastapi import HTTPException
    _use_provider(monkeypatch, "在呢")
    with pytest.raises(HTTPException) as e0:
        await rest_channel.channel_dispatch({"session_id": "s1", "text": "x"})
    assert e0.value.status_code == 503                       # 插件还没上报地址 → 不在线 503
    assert (await rest_channel.channel_register_sessions(
        {"sessions": [{"id": "s1", "title": "写周报"}], "endpoint": {"base": "http://127.0.0.1:5", "token": "t"}}
    )) == {"registered": 1}
    out = await rest_channel.channel_message({"session_id": "s1", "text": "周报好了吗"})
    assert out["reply"] == "在呢"
    assert (await rest_channel.channel_sessions())["sessions"][0]["title"] == "写周报"
    with pytest.raises(HTTPException) as e:
        await rest_channel.channel_dispatch({"session_id": "s1", "text": "x", "timeout": "abc"})
    assert e.value.status_code == 400                            # 入参类型错 → 400
    st = await rest_channel.channel_status()
    assert st["sessions_total"] == 1 and st["dsh_plugin_online"] is True
    monkeypatch.setattr(settings, "channel_enable", False)
    with pytest.raises(HTTPException) as e3:
        await rest_channel.channel_status()
    assert e3.value.status_code == 404


# ================ 通道 MCP server 脚本(两栈 scripts/ 下各一份,逐字一致,按位置判栈) ================

# 本栈 scripts/:<栈>/server/tests/test_channel.py → 上两级即栈目录。据此推出该栈面板端口,
# 用来验证「同一份脚本放进哪个栈目录就连哪个栈」
_SCRIPTS_DIR = Path(__file__).resolve().parents[2] / "scripts"
_STACK_IS_DAFEIYU = _SCRIPTS_DIR.parent.name.lower() == "vdafeiyu"
_STACK_PORT = 8081 if _STACK_IS_DAFEIYU else 8091


def _load_script(monkeypatch, filename, *, panel_base="http://127.0.0.1:9999", token=""):
    """从本栈 scripts/ 加载脚本模块(脚本 import 同目录的 stack_env,须先把该目录加进 sys.path)。
    panel_base=None 表示不设 PANEL_BASE,用来验证脚本的默认值"""
    path = _SCRIPTS_DIR / filename
    monkeypatch.syspath_prepend(str(path.parent))
    monkeypatch.setenv("PANEL_TOKEN", token)
    monkeypatch.delenv("CHANNEL_TOKEN", raising=False)
    if panel_base is None:
        monkeypatch.delenv("PANEL_BASE", raising=False)
    else:
        monkeypatch.setenv("PANEL_BASE", panel_base)
    spec = importlib.util.spec_from_file_location(Path(filename).stem + "_under_test", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _load_mcp(monkeypatch, tmp_path):
    mod = _load_script(monkeypatch, "feiyu_channel_mcp.py",
                       panel_base="http://127.0.0.1:%d" % _STACK_PORT)
    env_file = tmp_path / ".env"
    env_file.write_text("ACCESS_TOKEN=tok-from-env\nCHANNEL_TOKEN=peer-fixture\n", encoding="utf-8")
    monkeypatch.setattr(mod, "_ENV_FILE", env_file)         # 令牌默认值改指临时 .env(不读真栈配置)
    calls = []

    def _fake_request(method, url, params=None, json=None, headers=None, timeout=None, trust_env=True):
        calls.append({"method": method, "url": url, "params": params, "json": json, "headers": headers})
        return type("_R", (), {"status_code": 200, "text": '{"ok": true}'})()

    monkeypatch.setattr(mod.httpx, "request", _fake_request)
    return mod, calls


def test_mcp_token_default_from_env_file(monkeypatch, tmp_path):
    mod, _ = _load_mcp(monkeypatch, tmp_path)
    assert mod._default_token() == "peer-fixture"
    monkeypatch.setattr(mod, "_ADMIN", True)
    assert mod._default_token() == "tok-from-env"
    assert mod.PANEL == "http://127.0.0.1:%d" % _STACK_PORT


def test_mcp_defaults_follow_stack(monkeypatch, tmp_path):
    """不给 PANEL_BASE/PANEL_TOKEN:默认面板端口、server 名、.env 路径全跟脚本所在栈走
    (两栈 scripts/ 下是同一份文件,放进哪个栈就连哪个栈)"""
    mod = _load_script(monkeypatch, "feiyu_channel_mcp.py", panel_base=None)
    assert mod.PANEL == "http://127.0.0.1:%d" % _STACK_PORT
    suffix = "dafeiyu" if _STACK_IS_DAFEIYU else "local"
    assert mod.mcp.name == "feiyu-channel-" + suffix
    assert mod._STACK["env_file"] == _SCRIPTS_DIR.parent / ".env"


def test_mcp_panel_base_overrides_default(monkeypatch, tmp_path):
    """显式给了 PANEL_BASE:以环境变量为准(去尾斜杠)"""
    mod = _load_script(monkeypatch, "feiyu_channel_mcp.py", panel_base="http://10.0.0.5:9999/")
    assert mod.PANEL == "http://10.0.0.5:9999"


def test_bot_mcp_defaults_follow_stack(monkeypatch, tmp_path):
    """反向 MCP 薄壳同样按位置判栈:默认面板端口 + server 名 chatbot-<后缀>"""
    mod = _load_script(monkeypatch, "bot_mcp_server.py", panel_base=None)
    assert mod.PANEL == "http://127.0.0.1:%d" % _STACK_PORT
    assert mod.mcp.name == "chatbot-" + ("dafeiyu" if _STACK_IS_DAFEIYU else "local")


def test_stack_env_rejects_unknown_location(monkeypatch, tmp_path):
    """脚本不在任何栈目录下:明确报错,而不是悄悄连到别的栈"""
    mod = _load_script(monkeypatch, "nekowhale_sync.py", panel_base=None)
    with pytest.raises(RuntimeError):
        mod.resolve_stack(str(tmp_path / "scripts" / "x.py"))


def test_sync_scripts_redis_port_follows_stack(monkeypatch, tmp_path):
    """nekowhale 同步脚本默认 redis 端口跟栈(6390 / 6380)"""
    mod = _load_script(monkeypatch, "nekowhale_sync.py", panel_base=None)
    assert mod._STACK["redis_port"] == (6380 if _STACK_IS_DAFEIYU else 6390)


def test_mcp_tools_forward_to_rest(monkeypatch, tmp_path):
    mod, calls = _load_mcp(monkeypatch, tmp_path)

    def fn(name):
        return getattr(getattr(mod, name), "fn", getattr(mod, name))   # 兼容装饰器返函数/返工具对象

    sessions = json.dumps([{"id": "s1", "title": "写周报", "alive": True}])
    fn("feiyu_report_sessions")(sessions, "http://127.0.0.1:56274", "ktok")
    assert calls[-1]["url"].endswith("/api/v1/channel/sessions")
    assert calls[-1]["json"]["endpoint"] == {"base": "http://127.0.0.1:56274", "token": "ktok"}
    assert "不是合法 JSON" in fn("feiyu_report_sessions")("{bad")
    fn("feiyu_chat")("", "在吗")
    assert calls[-1]["json"]["session_id"] == "dsh:unknown" and calls[-1]["headers"]["X-Access-Token"]
    fn("feiyu_report_memory")("s1", "摘要")
    assert calls[-1]["url"].endswith("/api/v1/channel/memory")
    fn("feiyu_report_task_result")("tabc", "办好了", True)
    assert calls[-1]["url"].endswith("/api/v1/channel/task/tabc/result")
    fn("feiyu_status")()
    assert calls[-1]["headers"]["X-Access-Token"] == "peer-fixture"
    assert "无权" in fn("list_sessions")()
    monkeypatch.setattr(mod, "_ADMIN", True)
    fn("list_sessions")()
    assert calls[-1]["headers"]["X-Access-Token"] == "tok-from-env"
    fn("read_session_memory")("s1")
    assert calls[-1]["params"] == {"session_id": "s1"}
    fn("dispatch_task")("s1", "查 x", False, True)
    assert calls[-1]["json"] == {"session_id": "s1", "text": "查 x", "allow_write": False, "wait": True}
    fn("task_status")("tabc")
    assert calls[-1]["url"].endswith("/api/v1/channel/task/tabc")
    assert all(c["method"] == "GET" or c["method"] == "POST" for c in calls)


def test_mcp_error_text(monkeypatch, tmp_path):
    mod, _ = _load_mcp(monkeypatch, tmp_path)

    class _R:
        status_code = 503
        text = '{"detail":"DSH 插件不在线"}'

        @staticmethod
        def json():
            return {"detail": "DSH 插件不在线"}

    monkeypatch.setattr(mod.httpx, "request", lambda *a, **k: _R())
    monkeypatch.setattr(mod, "_ADMIN", True)
    fn = getattr(mod.dispatch_task, "fn", mod.dispatch_task)
    assert "失败 HTTP 503" in fn("s1", "x") and "不在线" in fn("s1", "x")

    def _boom(*a, **k):
        raise RuntimeError("连不上")

    monkeypatch.setattr(mod.httpx, "request", _boom)
    assert "连不上大肥鱼服务" in fn("s1", "x")


@pytest.mark.parametrize("admin", [False, True])
async def test_mcp_roles_and_strict_bools(monkeypatch, tmp_path, admin):
    """核对 FastMCP 实际注册表与参数校验，不连接真实客户端。"""
    monkeypatch.setenv("CHANNEL_MCP_ADMIN", "1" if admin else "0")
    mod = _load_script(monkeypatch, "feiyu_channel_mcp.py")
    names = {t.name for t in await mod.mcp.list_tools()}
    common = {"feiyu_status"}
    if admin:
        assert names == common | {"list_sessions", "read_session_memory", "dispatch_task", "task_status"}
    else:
        assert names == common | {"feiyu_chat", "feiyu_report_sessions", "feiyu_report_memory",
                                  "feiyu_report_task_result"}
    name = "dispatch_task" if admin else "feiyu_report_task_result"
    payload = {"session_id": "s", "text": "测试", "allow_write": "false"} if admin else {
        "task_id": "t", "text": "测试", "ok": "false"}
    calls = []
    monkeypatch.setattr(mod, "_call", lambda *a, **kw: calls.append(kw))
    from mcp.server.fastmcp.exceptions import ToolError
    with pytest.raises(ToolError):
        await mod.mcp.call_tool(name, payload)
    assert not calls


def test_missing_peer_token_never_uses_panel_token(monkeypatch, tmp_path):
    mod = _load_script(monkeypatch, "feiyu_channel_mcp.py", token="admin-fixture")
    monkeypatch.setattr(mod, "_ENV_FILE", tmp_path / "absent")
    assert mod._default_token() == ""
    assert "未配置" in mod._call("GET", "/api/v1/channel/status")


def test_panel_mcp_reads_updated_token_without_restart(monkeypatch, tmp_path):
    mod = _load_script(monkeypatch, "bot_mcp_server.py")
    target = tmp_path / "fixture"
    monkeypatch.setitem(mod._STACK, "env_file", target)
    for value in ("test-before", "test-after"):
        target.write_text(f"ACCESS_TOKEN={value}\n", encoding="utf-8")
        assert mod._headers() == {"X-Access-Token": value}
