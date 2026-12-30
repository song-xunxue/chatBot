"""
continuous_send 插件单测(2026-07-07):
1. split_reply 纯函数(单行/多行/超 max 合并尾部/空行过滤)
2. on_message_out 分段发 + msg_seq 递增(QQ 同 msg_id 必须不同 msg_seq)+ reply_sent 标记 + 不改 reply_text
3. on_before_llm 思考延迟(LLM 前随机等待)

日期: 2026-07-07
"""
import asyncio

from plugins.continuous_send.plugin import split_reply, ContinuousSendPlugin
from plugins.base import PluginContext
from plugins.manifest import PluginManifest
from pipeline.context import MessageContext
from pipeline.delivery import deliver_reply


class _FakeManager:
    """轻量 mock:get_params 返空(插件用代码默认值)"""
    async def get_params(self, name, oid):
        return {}


def _make_plugin():
    p = ContinuousSendPlugin()
    p.manifest = PluginManifest(name="continuous_send")
    p.pctx = PluginContext(manager=_FakeManager(), redis=None, settings=None, manifest=p.manifest)
    return p


# ================ split_reply 纯函数 ================

def test_split_reply_single_line_no_split():
    """单行 < min_segments(2) → 不拆返空(交单条发)"""
    assert split_reply("就一句", 3, 2) == []


def test_split_reply_three_lines_user_example():
    """用户例子:3 行 → 3 段"""
    text = "嗯？\n夫君这么晚还在撒娇呀\n是不是又熬夜了"
    assert split_reply(text, 3, 2) == ["嗯？", "夫君这么晚还在撒娇呀", "是不是又熬夜了"]


def test_split_reply_filters_blank_lines():
    """空行/纯空白行过滤掉"""
    assert split_reply("甲\n\n乙\n  \n丙", 3, 2) == ["甲", "乙", "丙"]


def test_split_reply_over_max_merges_tail():
    """超 max_segments:前 max-1 段独立,尾部合并到第 max 段(内容不丢)"""
    out = split_reply("a\nb\nc\nd\ne", 3, 2)
    assert len(out) == 3
    assert out[0] == "a" and out[1] == "b"
    assert "c" in out[2] and "d" in out[2] and "e" in out[2]


def test_split_reply_empty_text():
    """空文本 → 空"""
    assert split_reply("", 3, 2) == []


# ================ on_message_out 分段(msg_seq 递增)================

async def test_on_message_out_splits_with_incrementing_msg_seq(fake_adapter):
    """3 行 → 逐段发 3 次 + msg_seq 递增[1,2,3](official 同 msg_id 必须不同 msg_seq)+ reply_sent=True + reply_text 完整"""
    p = _make_plugin()
    ctx = MessageContext(object_id="u1",
                         reply_text="嗯？\n夫君这么晚还在撒娇呀\n是不是又熬夜了")
    ctx.qq_msg_id = "msgX"
    await p.on_message_out(ctx)
    assert not fake_adapter.sent
    if ctx.delivery_plan.segments:
        await deliver_reply(ctx)
    sent = fake_adapter.sent
    assert len(sent) == 3
    assert [s[2] for s in sent] == ["嗯？", "夫君这么晚还在撒娇呀", "是不是又熬夜了"]
    assert [s[4] for s in sent] == [1, 2, 3]   # msg_seq 递增(official 拒同 msg_id 重复;onebot 忽略)
    assert all(s[3] == "msgX" for s in sent)
    assert ctx.reply_sent is True
    assert "\n" in ctx.reply_text   # reply_text 未改(save 存完整)


async def test_on_message_out_single_line_no_send(fake_adapter):
    """单行回复不拆 → 不调 send"""
    p = _make_plugin()
    ctx = MessageContext(object_id="u1", reply_text="就一句")
    ctx.qq_msg_id = "msgX"
    await p.on_message_out(ctx)
    assert not fake_adapter.sent
    if ctx.delivery_plan.segments:
        await deliver_reply(ctx)
    assert fake_adapter.sent == []
    assert ctx.reply_sent is False


async def test_on_message_out_no_msg_id_skip(fake_adapter):
    """无 qq_msg_id(代答主动发等场景)→ 不处理"""
    p = _make_plugin()
    ctx = MessageContext(object_id="u1", reply_text="甲\n乙\n丙")
    await p.on_message_out(ctx)
    assert not fake_adapter.sent
    if ctx.delivery_plan.segments:
        await deliver_reply(ctx)
    assert fake_adapter.sent == []


# ================ on_before_llm 思考延迟 ================

async def test_on_before_llm_sleeps_random_delay(monkeypatch):
    """on_before_llm:LLM 前 sleep 随机思考延迟(默认 3-5s)"""
    slept = []

    async def _fake_sleep(d):
        slept.append(d)

    monkeypatch.setattr(asyncio, "sleep", _fake_sleep)
    p = _make_plugin()
    ctx = MessageContext(object_id="u1")
    await p.on_before_llm(ctx)
    assert len(slept) == 1                # 思考延迟 sleep 一次
    assert 3.0 <= slept[0] <= 5.0         # 默认 reply_delay 3000-5000ms


async def test_on_message_out_segment_failure_keeps_prefix(fake_adapter):
    """第 2 段拒发，只保留已确认的第 1 段。"""
    calls = [0]
    _orig = fake_adapter.send_text

    async def _send2(oid, content, *, msg_id="", msg_seq=1, human_authored=False):
        calls[0] += 1
        if calls[0] >= 2:
            fake_adapter.fail_on = "text"   # 第 2 段起抛(模拟平台拒发)
        return await _orig(oid, content, msg_id=msg_id, msg_seq=msg_seq, human_authored=human_authored)

    fake_adapter.send_text = _send2
    p = _make_plugin()
    ctx = MessageContext(object_id="u1", reply_text="甲\n乙\n丙")
    ctx.qq_msg_id = "msgX"
    await p.on_message_out(ctx)
    assert not fake_adapter.sent
    if ctx.delivery_plan.segments:
        await deliver_reply(ctx)
    assert calls[0] == 2                  # 第 2 段失败中止
    assert len(fake_adapter.sent) == 1 and fake_adapter.sent[0][4] == 1   # 仅第 1 段成功
    assert ctx.reply_sent and ctx.delivery.status == "partial"
    assert ctx.reply_text == "甲"


# ================ 2026-11-12 策略升级:句级拆分 ================

def test_split_sentences_basic_cut_points():
    """行内句级拆:句末标点切句,标点留句尾"""
    from plugins.continuous_send.plugin import _split_sentences
    assert _split_sentences("真的吗？我想你了。早些休息") == ["真的吗？", "我想你了。", "早些休息"]


def test_split_sentences_consecutive_punct_munched():
    """连续标点一口吃:？！……算一处切点(不重复切/不切出空段),之后各自成句"""
    from plugins.continuous_send.plugin import _split_sentences
    assert _split_sentences("真的吗？！好吧……嗯") == ["真的吗？！", "好吧……", "嗯"]
    assert _split_sentences("好。，那我先去忙") == ["好。，", "那我先去忙"]
    assert _split_sentences("哇！！！真的假的？？") == ["哇！！！", "真的假的？？"]   # 标点串=一处切点,后接新句


def test_split_sentences_bracket_depth_guard():
    """括号深度>0 不切:括号内句末标点不算断句,防一句话腰斩"""
    from plugins.continuous_send.plugin import _split_sentences
    assert _split_sentences("我等你（写完。再叫我）晚安呀") == ["我等你（写完。再叫我）晚安呀"]
    assert _split_sentences("先吃饭（粥好了）。然后叫你") == ["先吃饭（粥好了）。", "然后叫你"]


def test_split_sentences_right_follow_and_tilde():
    """右引号/右括号跟本句尾;~ 按句尾算(聊天气声)"""
    from plugins.continuous_send.plugin import _split_sentences
    assert _split_sentences("她说「晚安」。我也想说") == ["她说「晚安」。", "我也想说"]
    assert _split_sentences("好呀~那走吧") == ["好呀~", "那走吧"]


def test_split_sentences_no_punct_returns_whole():
    """整行无句末标点 → 返整行(宁可少切不切坏)"""
    from plugins.continuous_send.plugin import _split_sentences
    assert _split_sentences("哈哈笑死我了") == ["哈哈笑死我了"]


def test_split_reply_single_line_multi_sentence():
    """策略升级核心场景:单行多句 → 按句拆多条(原版整条单发的缺口)"""
    out = split_reply("真的吗？夫君你今天过得好吗。我想你了", 3, 2)
    assert out == ["真的吗？", "夫君你今天过得好吗。", "我想你了"]


def test_split_reply_single_line_single_sentence_no_split():
    """单行单句 < min_segments → 不拆"""
    assert split_reply("嗯", 3, 2) == []
    assert split_reply("好。", 3, 2) == []


def test_split_reply_sticker_token_last_segment():
    """表情包 token 行恒独立成段排尾部,句拆不切进 token"""
    out = split_reply("嗯？你回来啦。\n[表情包: 开心跳跃]", 3, 2)
    assert out == ["嗯？", "你回来啦。", "[表情包: 开心跳跃]"]
    out2 = split_reply("就这些了[表情包: 害羞]", 3, 2)   # token 在同一行也不切进句拆
    assert out2 == ["就这些了[表情包: 害羞]"] or out2 == []


def test_split_reply_line_mode_fallback():
    """split_mode=line 回退升级前行为:仅按行拆,行内不句切"""
    out = split_reply("真的吗？我想你了。晚安\n另起一行", 3, 2, split_mode="line")
    assert out == ["真的吗？我想你了。晚安", "另起一行"]


def test_split_reply_over_max_with_sentences():
    """单行 5 句超 max_segments → 尾部合并,内容不丢"""
    out = split_reply("一。二。三。四。五。", 3, 2)
    assert len(out) == 3
    assert out[0] == "一。" and out[1] == "二。"
    assert "三。" in out[2] and "五。" in out[2]


# ================ 2026-11-12 策略升级:间隔模式 ================

def test_seg_delay_typing_by_length_and_clamp():
    """typing(默认):按字数对数间隔并夹取;短段≈下限,超长段夹上限"""
    from plugins.continuous_send.plugin import _seg_delay
    params = {}
    for _ in range(20):                       # 抖动 0~0.5s,多次取样判界
        d_short = _seg_delay("嗯", params)     # 1 字 → log2.6(2)=0.73s +抖动
        assert 0.4 <= d_short <= 0.4 + 0.73 + 0.5 + 1e-6
        d_long = _seg_delay("这是一段特别特别特别特别特别特别特别特别特别长的消息" * 10, params)
        assert d_long <= 3.5 + 1e-6            # 夹 typing_max_ms=3500
        assert d_long >= 3.4                   # 长段贴近上限


def test_seg_delay_random_and_fixed():
    """random=旧行为区间;fixed=固定值;异常配置兜底 0.5s 不炸"""
    from plugins.continuous_send.plugin import _seg_delay
    for _ in range(20):
        assert 0.5 <= _seg_delay("内容", {"interval_mode": "random"}) <= 1.5
    assert _seg_delay("内容", {"interval_mode": "fixed", "interval_fixed_ms": 450}) == 0.45
    assert _seg_delay("内容", {"interval_mode": "random", "interval_min_ms": "x",
                               "interval_max_ms": None}) == 0.5   # 脏配置走异常兜底


async def test_on_message_out_typing_interval_sleeps_per_gap(fake_adapter, monkeypatch):
    """typing 模式:段间 sleep N-1 次,每次在 typing 夹取范围内;首段前不睡(reply_delay 在 on_before_llm)"""
    slept = []

    async def _fake_sleep(d):
        slept.append(d)

    monkeypatch.setattr(asyncio, "sleep", _fake_sleep)
    p = _make_plugin()
    ctx = MessageContext(object_id="u1", reply_text="嗯？你回来啦。\n想你了")
    ctx.qq_msg_id = "msgX"
    await p.on_message_out(ctx)
    assert not fake_adapter.sent
    if ctx.delivery_plan.segments:
        await deliver_reply(ctx)
    assert len(fake_adapter.sent) == 3
    assert len(slept) == 2                  # 3 段间 2 次延迟
    assert all(0.4 <= d <= 3.5 for d in slept)   # typing 夹取范围


async def test_on_message_out_sticker_segment_sent(fake_adapter, monkeypatch):
    """表情包 token 段照常走 send_text(adapter 内翻译成图),分段计数含 token 段"""
    async def _fake_sleep(d):
        pass

    monkeypatch.setattr(asyncio, "sleep", _fake_sleep)
    p = _make_plugin()
    ctx = MessageContext(object_id="u1", reply_text="嗯？你回来啦。\n[表情包: 开心跳跃]")
    ctx.qq_msg_id = "msgX"
    await p.on_message_out(ctx)
    assert not fake_adapter.sent
    if ctx.delivery_plan.segments:
        await deliver_reply(ctx)
    assert [s[2] for s in fake_adapter.sent] == ["嗯？", "你回来啦。", "[表情包: 开心跳跃]"]
    assert [s[4] for s in fake_adapter.sent] == [1, 2, 3]
    assert ctx.reply_sent is True


def test_plugin_yaml_numeric_params_have_min_max():
    """config_schema 全部数值参数声明 min/max(REST 服务端校验依赖,修负数 interval 炸 random.uniform)"""
    import yaml
    from pathlib import Path
    mf = Path(__file__).resolve().parents[2] / "app" / "plugins" / "continuous_send" / "plugin.yaml"
    schema = yaml.safe_load(mf.read_text(encoding="utf-8"))["config_schema"]
    for key, spec in schema.items():
        if spec.get("type") == "number":
            assert "min" in spec and "max" in spec, f"{key} 缺 min/max"
    assert schema["interval_mode"]["default"] == "typing"
    assert schema["split_mode"]["default"] == "sentence"

