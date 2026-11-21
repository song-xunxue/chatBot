"""
continuous_send 插件(消息分段发送,2026-07-07)
on_message_out:拆 reply_text 成多段,逐段 adapter.send_text 下发(多个气泡,像真人微信连发)。
不改 reply_text(save 仍存完整对话历史),发完设 ctx.reply_sent=True 让入口跳过默认单条下发。
拆分/间隔/最大段数面板可配(config_schema)。失败兜底:某段下发失败则剩余写回 reply_text 交入口单条发。

日期: 2026-07-07

2026-07-07
变更说明：
  1. 新建 continuous_send:被动回复分段发送(按换行拆,逐段带随机间隔,多气泡)
  2. 修分段:msg_seq 递增(QQ 同 msg_id 必须不同 msg_seq,否则第2段起返400)+ 加 on_before_llm 思考延迟(可配 reply_delay_min/max_ms)

2026-11-12
变更说明：
  1. 策略升级(三路调研 DSH qq-link / AstrBot / 本项目对照,用户拍板全量实施):
     ①句级拆分——原版只按换行拆,模型输出单行时整条单发(聊天场景最常见形态直接漏掉,
       DSH 同款痛点"按空行拆等于没拆");现 split_mode=sentence(默认)在行内再按句末标点切,
       规则对齐 DSH v1.4.3 按句拆:括号深度>0不切/连续标点一口吃/右引号右括号跟随/切不出退整行
     ②间隔模式 interval_mode 三档——typing(新默认,AstrBot 对数公式:log_2.6(字数+1)+0~0.5s
       抖动,按段长模拟打字,夹 [typing_min_ms, typing_max_ms])/random(旧行为 uniform 区间,
       兼容)/fixed(DSH 式固定值 interval_fixed_ms)
     ③表情包 token 行先抠出恒为独立段排尾部,句拆不切进 token 内部
     ④config_schema 全部数值参数补 min/max(REST 服务端校验,修负数 interval 炸 random.uniform)
"""
import asyncio
import logging
import math
import random
import re

from plugins.base import Plugin, HookResult

logger = logging.getLogger(__name__)

# 句级拆分字符集(规则对齐 DSH qq-link 按句拆)
_SENT_END = set("。！？；…!?;~～")            # 句末切点(~为聊天气声,按句尾算)
_MUNCH = _SENT_END | set("，,、")             # 切点后连续标点一口吃(？！、……不重复切)
_RIGHT_FOLLOW = set("”’\"」』）)】]")         # 右引号/右括号跟随,留在本句尾
_OPEN_BRACKET = set("（(【[")                 # 括号深度 +1
_CLOSE_BRACKET = set("）)]】")                # 括号深度 -1(右引号不参与深度)
_STICKER_LINE = re.compile(r"^\[表情包[:：].*\]$")   # sticker_plus 追加的表情包 token 行


def _split_sentences(line: str) -> list[str]:
    """行内句级拆(纯函数):句末标点切点;括号深度>0 不切(防一句话被切成两半);
    切点后连续标点/右引号右括号跟随本句尾;一句都切不出返整行,宁可少切不切坏。"""
    out: list[str] = []
    buf: list[str] = []
    depth = 0
    i, n = 0, len(line)
    while i < n:
        ch = line[i]
        buf.append(ch)
        if ch in _OPEN_BRACKET:
            depth += 1
        elif ch in _CLOSE_BRACKET:
            depth = max(0, depth - 1)
        elif ch in _SENT_END and depth == 0:
            j = i + 1
            while j < n and line[j] in _MUNCH:          # 连续标点算一处(？！/……不重复切)
                buf.append(line[j])
                j += 1
            while j < n and line[j] in _RIGHT_FOLLOW:   # 右引号/右括号跟本句尾
                buf.append(line[j])
                j += 1
            seg = "".join(buf).strip()
            if seg:
                out.append(seg)
            buf = []
            i = j
            continue
        i += 1
    tail = "".join(buf).strip()
    if tail:
        out.append(tail)
    return out


def split_reply(text: str, max_segments: int = 3, min_segments: int = 2,
                split_mode: str = "sentence") -> list[str]:
    """拆分回复为多段(纯函数,可单测)。
    ①表情包 token 行先抠出,恒为独立段排尾部(不参与句拆,经 adapter 翻译层发图)
    ②按行拆(保留原行为:每行一个气泡,空行过滤)
    ③split_mode=sentence(默认)行内再句级拆——补"单行回复整条单发"缺口;
      line 仅按行拆(升级前行为,回退用)
    ④段数 < min_segments 返空(不拆,交单条发);> max_segments 尾部合并(内容不丢)"""
    if not text:
        return []
    lines = [ln.strip() for ln in text.split("\n")]
    sticker_lines = [ln for ln in lines if _STICKER_LINE.match(ln)]
    body_lines = [ln for ln in lines if ln and not _STICKER_LINE.match(ln)]
    if split_mode == "sentence":
        segs: list[str] = []
        for ln in body_lines:
            segs.extend(_split_sentences(ln))
    else:
        segs = body_lines
    segs = segs + sticker_lines
    if len(segs) < min_segments:
        return []                                 # 段数不足,不拆(调用方单条发)
    if len(segs) <= max_segments:
        return segs
    # 超过 max:前 max-1 段独立,尾部合并到第 max 段(保留换行,内容不丢)
    head = segs[: max_segments - 1]
    tail = "\n".join(segs[max_segments - 1:])
    return head + [tail]


def _seg_delay(seg: str, params: dict) -> float:
    """段间延迟秒(按下一段 seg 的字数/模式算——人先打字再发送,延迟归属待发段)。
    typing(默认)=log_2.6(字母数字字符数+1)+0~0.5s 抖动(AstrBot 对数公式,汉字逐字计),
    夹 [typing_min_ms, typing_max_ms];random=uniform(interval_min/max_ms,旧行为);
    fixed=固定 interval_fixed_ms(DSH 式)。异常配置值兜底 0.5s。"""
    mode = str(params.get("interval_mode") or "typing")
    try:
        if mode == "fixed":
            return max(0.0, float(params.get("interval_fixed_ms", 450))) / 1000.0
        if mode == "random":
            lo = float(params.get("interval_min_ms", 500)) / 1000.0
            hi = float(params.get("interval_max_ms", 1500)) / 1000.0
            return random.uniform(lo, max(hi, lo))
        chars = sum(1 for c in seg if c.isalnum())   # 汉字逐字计/英文按字符(本项目中文为主)
        d = math.log(chars + 1, 2.6) + random.uniform(0, 0.5)
        lo = float(params.get("typing_min_ms", 400)) / 1000.0
        hi = float(params.get("typing_max_ms", 3500)) / 1000.0
        return min(max(d, lo), max(hi, lo))
    except (TypeError, ValueError):
        return 0.5


class ContinuousSendPlugin(Plugin):
    """回复节奏控制:on_before_llm 思考延迟(收到后随机等待再回,缓解回复过快)
    + on_message_out 分段多气泡发送。仅分段受 qq_msg_id 门控(被动回复)。"""

    async def on_before_llm(self, ctx):
        """回复前思考延迟:LLM 前随机等待(模拟看完消息再打字,缓解回复过快)。
        delay_max<=0 禁用;范围 [min,max] ms 随机,面板可配。"""
        params = await self.get_params(ctx.object_id)
        dmin = float(params.get("reply_delay_min_ms", 3000)) / 1000.0
        dmax = float(params.get("reply_delay_max_ms", 5000)) / 1000.0
        if dmax > 0:
            await asyncio.sleep(random.uniform(dmin, max(dmax, dmin)))
        return HookResult.CONTINUE

    async def on_message_out(self, ctx):
        if getattr(ctx, "reply_sent", False):
            return HookResult.CONTINUE  # 已由其他插件处理(如 tts_reply 发语音),跳过分段
        params = await self.get_params(ctx.object_id)
        max_seg = int(params.get("max_segments", 3))
        min_seg = int(params.get("min_segments", 2))
        split_mode = str(params.get("split_mode") or "sentence")
        segments = split_reply(ctx.reply_text, max_seg, min_seg, split_mode=split_mode)
        if len(segments) <= 1:
            return HookResult.CONTINUE             # 段数不足,不拆,交 webhook 单条发
        msg_id = getattr(ctx, "qq_msg_id", "")
        if not msg_id:
            return HookResult.CONTINUE             # 无 msg_id(非被动回复),不处理
        from adapter import get_current_adapter   # V3.0:平台适配器(official/onebot 配置驱动)
        adapter = await get_current_adapter()
        for i, seg in enumerate(segments):
            if i > 0:
                # 段间延迟按下一段 seg 字数模拟打字(typing/random/fixed 三档,面板可配)
                await asyncio.sleep(_seg_delay(seg, params))
            try:
                # msg_seq 递增(1,2,3...):official 被动回复同 msg_id 必须用不同 msg_seq(否则 400);
                # onebot 忽略 msg_seq(主动直发无窗口概念)。分段发送的关键在 official 侧。
                await adapter.send_text(ctx.object_id, seg, msg_id=msg_id, msg_seq=i + 1)
            except Exception:
                # 兜底:某段失败 → 剩余段(含当前)写回 reply_text,清 reply_sent,让入口单条兜底发
                logger.exception("continuous_send 第 %d 段下发失败,剩余交入口兜底 oid=%s",
                                 i + 1, ctx.object_id)
                ctx.reply_text = "\n".join(segments[i:])
                ctx.reply_sent = False
                return HookResult.CONTINUE
        ctx.reply_sent = True                      # 全部发完,标记 webhook 跳过默认单条下发
        return HookResult.CONTINUE
