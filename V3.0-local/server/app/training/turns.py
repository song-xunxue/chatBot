"""训练与回放使用的回合边界。2026-12-31 新增投递筛选、连续输入和来源判定。"""
from collections import Counter
from dataclasses import dataclass, field

from adapter.reply_guard import looks_like_error
from score.evaluation import PLACEHOLDER_TEXTS, evaluation, points, poor_quality
from training.replay import normalized


def clean(text: str) -> str:
    """移除纯媒体行，保留多气泡的分行。"""
    lines = [line.strip() for line in text.splitlines() if line.strip() not in PLACEHOLDER_TEXTS]
    return "\n".join(lines).strip()


@dataclass
class Turn:
    users: list[dict] = field(default_factory=list)
    answers: list[dict] = field(default_factory=list)
    reset: bool = False

    @property
    def question(self) -> str:
        return clean("\n".join(m["content"] for m in self.users))

    @property
    def original(self) -> str:
        return clean("\n".join(m["content"] for m in self.answers))

    @property
    def chosen(self) -> str:
        return clean("\n".join((m.get("corrected") or "").strip() or m["content"] for m in self.answers))

    @property
    def turn_id(self) -> str:
        return self.users[-1].get("turn_id") or self.answers[0].get("turn_id") or self.users[0]["mid"]

    def classify(self, threshold: int, roleplay: bool) -> str:
        """每条未纠正的 AI 气泡均须过线，纠正与手动示范保留人工权威。"""
        if not (self.question and self.original and self.chosen):
            return "empty"
        if any(looks_like_error(s) for s in (self.question, self.original, self.chosen)):
            return "error"
        corrected = normalized(self.chosen) != normalized(self.original)
        for msg in self.answers:
            if not clean(msg["content"]):
                continue
            if corrected and (msg.get("corrected") or "").strip():
                if not clean(msg["corrected"]):
                    return "empty"
                continue
            if msg.get("source") == "manual":
                continue
            score = points(msg.get("score"))
            if score is None or score < threshold:
                return "low_score"
            if poor_quality(evaluation(msg)):
                return "low_dimension"
        if roleplay:
            return "roleplay"
        if corrected:
            return "correction"
        return "manual" if all(m.get("source") == "manual" for m in self.answers) else "pos"


def iter_turns(messages: list[dict], *, roleplay: bool = False, skipped: Counter | None = None,
               proactive: list | None = None):
    """按单个会话段的写入顺序归并。边界以空回合通知调用方清空历史窗口。"""
    counts = skipped if skipped is not None else Counter()
    turn = Turn()
    for msg in messages:
        sender = msg.get("role" if roleplay else "sender")
        if roleplay and sender == "system":
            continue
        source = msg.get("source", "live")
        manual = sender == "proxy" and source == "manual"
        opener = sender == "proxy" and not manual
        boundary = ""
        if msg.get("status", "active") != "active":
            boundary = "inactive"
        elif msg.get("delivery_status", "") not in ("", "sent"):
            boundary = "delivery"
        elif opener:
            boundary = "proactive"
            if proactive is not None:
                proactive.append({"mid": msg["mid"], "turn_id": msg.get("turn_id") or msg["mid"]})
        elif not (msg.get("content") or "").strip():
            boundary = "empty"
        elif roleplay and sender not in ("user", "assistant"):
            boundary = "unsupported"
        elif not roleplay and not manual and (sender not in ("user", "ai") or source != "live"):
            boundary = "unsupported"

        if boundary or sender == "user":
            if turn.answers:
                yield turn
                turn = Turn()
            if boundary:
                counts[boundary] += 1
                if turn.users:
                    counts["unanswered"] += 1
                turn = Turn()
                yield Turn(reset=True)
            else:
                # 已有明确回合编号的输入缺少对应回答时，不能把它配给下一轮。
                previous = turn.users[-1].get("turn_id") if turn.users else None
                if previous and previous != msg.get("turn_id"):
                    counts["unanswered"] += 1
                    turn = Turn()
                    yield Turn(reset=True)
                turn.users.append(msg)
            continue

        # 面板人工连发每条有独立发送编号。旧记录没有编号时仅允许块内相邻配对。
        expected = turn.users[-1].get("turn_id", "") if turn.users else ""
        if not turn.users or ((expected or not manual) and expected != msg.get("turn_id", "")):
            if turn.answers:
                yield turn
            counts["unmatched"] += 1
            turn = Turn()
            yield Turn(reset=True)
            continue
        turn.answers.append(msg)

    if turn.users:
        yield turn
