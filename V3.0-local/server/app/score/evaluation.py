"""分项评价与人工反馈。2026-12-31 新增逐条记忆归因和旧消息兼容读取。"""
import json
import math

from llm.json_extract import extract_json_object

PLACEHOLDER_TEXTS = {"[语音]", "[图片]", "[表情]", "[转发]", "[文件]", "[视频]", "[非文本消息]"}


def poor_quality(dimensions: dict) -> bool:
    """兼容缺项的老评分。已知的负向分项与明确误用记忆都要排除。"""
    from core.config import settings
    for field in ("relevance", "factuality", "naturalness"):
        value = dimensions.get(field)
        if value is not None and value < settings.score_negative_threshold:
            return True
    return -1 in dimensions.get("memory", {}).values()


def points(value) -> int | None:
    """缺失、非法分数与真实的零分分开处理。"""
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return round(number) if 0 <= number <= 100 else None


def _valid(obj: dict) -> bool:
    try:
        return not isinstance(obj.get("score"), bool) and math.isfinite(float(obj.get("score")))
    except (TypeError, ValueError, OverflowError):
        return False


def parse_judgment(text: str, reply: str = "", question: str = "", evidence: dict | None = None):
    """兼容仅有 score、reason 的裁判。记忆必须命中临时编号并给出原回复中的引文。"""
    obj = extract_json_object(text, predicate=_valid)
    if obj is None:
        return None
    base = max(0, min(100, round(float(obj["score"]))))
    votes = {}
    memory = obj.get("memory")
    for alias, mid in (evidence or {}).items():
        vote = memory.get(alias) if isinstance(memory, dict) else None
        if not isinstance(vote, dict):
            continue
        sign, quote = vote.get("sign"), vote.get("quote")
        if type(sign) is not int or sign not in (-1, 0, 1):
            continue
        if sign and (not isinstance(quote, str) or not quote.strip() or quote.strip() not in reply):
            continue
        votes[mid] = sign
    dimensions = {
        "persona": base,
        "relevance": points(obj.get("relevance")) if question else None,
        "factuality": points(obj.get("factuality")) if question or evidence else None,
        "naturalness": points(obj.get("naturalness")),
        "memory": votes,
    }
    return base, str(obj.get("reason") or ""), dimensions


def evaluation(msg: dict) -> dict:
    """人工改分会覆盖旧 score_base，独立保留自动评价。剧本打分归人工。"""
    try:
        data = json.loads(msg.get("score_dimensions") or "{}")
    except (TypeError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    manual = msg.get("score_manual") == "1" or msg.get("source") == "roleplay"
    result = {k: points(data.get(k)) for k in ("persona", "relevance", "factuality", "naturalness")}
    if not manual and result["persona"] is None:
        result["persona"] = points(msg.get("score_base"))
    result["effective_score"] = points(msg.get("score"))
    votes = data.get("memory")
    result["memory"] = ({k: v for k, v in votes.items() if type(v) is int and v in (-1, 0, 1)}
                        if isinstance(votes, dict) else {})
    result["human"] = {
        "score": points(msg.get("score_base")) if manual else None,
        "authored": msg.get("source") == "manual",
        "corrected": bool((msg.get("corrected") or "").strip()),
        "corrected_score": points(msg.get("corrected_score")) if msg.get("corrected") else None,
    }
    return result


def eligible_reply(msg: dict, *, force_manual: bool = False) -> bool:
    """主动发送、投递不完整和已撤回消息不参与对话样本反推。"""
    return (msg.get("status", "active") == "active"
            and msg.get("delivery_status", "") in ("", "sent")
            and ((msg.get("sender") == "ai" and msg.get("source") == "live")
                 or (msg.get("sender") == "proxy"
                     and (msg.get("source") == "manual" or (force_manual and msg.get("source") == "live")))))
