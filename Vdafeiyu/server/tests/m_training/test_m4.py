"""双栈训练回合回归。2026-12-31 新增连续输入、来源与投递边界。"""
import json
from pathlib import Path

import pytest

from storage import chat_store as cs
from training import export


def rows(path):
    return [json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines()]


@pytest.fixture
def dataset(fake_redis, tmp_path, monkeypatch):
    monkeypatch.setattr(export, "_training_dir", lambda: tmp_path)
    tick = 1700000000000

    async def add(sender, text, turn="", source="live", status="", score=None, **extra):
        nonlocal tick
        tick += 1
        mid = await cs.append_message(fake_redis, "case", sender=sender, content=text, turn_id=turn,
                                      source=source, delivery_status=status, ts=tick)
        if score is not None:
            await cs.set_score(fake_redis, mid, score_base=score, mood_value=0.5, mood_bias=0)
        if extra:
            await fake_redis.hset(f"mychat:msg:{mid}", mapping=extra)
        return mid

    return add


async def test_preserve_inputs_and_separate_opener(dataset, fake_redis):
    await dataset("user", "第一句")
    await dataset("user", "第二句", "t", status="sent")
    await dataset("ai", "完整回答", "t", status="sent", score=93)
    await dataset("proxy", "主动问候", "open", "proxy", "sent", 99, corrected="改写问候")
    result = await export.export_training_data(fake_redis, "case")
    sample, = rows(result["files"][0])
    assert sample["instruction"] == "第一句\n第二句"
    assert sample["output"] == "完整回答"
    assert result["dpo"] == 0
    assert result["proactive"] == 1


async def test_legacy_opener_does_not_extend_ai(dataset, fake_redis):
    await dataset("user", "在吗")
    await dataset("ai", "在呀", score=90)
    await dataset("proxy", "新话题", source="proxy")
    result = await export.export_training_data(fake_redis, "case")
    assert rows(result["files"][0])[0]["output"] == "在呀"


async def test_undelivered_and_orphan_turns(dataset, fake_redis):
    await dataset("user", "被打断", "a", status="partial")
    await dataset("ai", "半句", "a", status="partial", score=95, corrected="改写")
    await dataset("user", "未送达", "b", status="unknown")
    await dataset("user", "错位", "c", status="sent")
    await dataset("ai", "别的回合", "d", status="sent", score=98)
    result = await export.export_training_data(fake_redis, "case")
    assert result["sft"] == result["dpo"] == 0


async def close(fake_redis):
    block = (await cs.list_blocks(fake_redis, "case"))[0]
    await cs.close_block(fake_redis, block["block_id"])


async def test_filters_and_context_reset(dataset, fake_redis):
    await dataset("user", "旧问题")
    await dataset("proxy", "按时到", "manual1", "manual", "sent")
    await dataset("proxy", "别担心", "manual2", "manual", "sent")
    await dataset("proxy", "主动私聊", source="proxy")
    await dataset("user", "分数高但事实错误")
    await dataset("ai", "不可信", score=99, score_dimensions='{"factuality":10}')
    await dataset("user", "两条回复")
    await dataset("ai", "第一条", score=99)
    await dataset("ai", "第二条", score=50)
    await dataset("user", "不完整")
    await dataset("ai", "损坏", score=98, corrected="HTTPStatusError")
    await dataset("user", "撤回前")
    await dataset("ai", "撤回了", score=90)
    mid = await dataset("user", "撤回问题")
    await fake_redis.hset(f"mychat:msg:{mid}", "status", "recalled")
    await dataset("ai", "不能错配", score=95)
    await dataset("user", "修正仅空白")
    await dataset("ai", "一样", score=92, corrected=" 一样 ")
    result = await export.export_training_data(fake_redis, "case")
    records = rows(result["files"][0])
    assert [m["output"] for m in records] == ["按时到\n别担心", "撤回了", "一样"]
    assert all(not m["history"] for m in records)
    assert result["dpo"] == 0
    assert result["skipped"]["low_dimension"] == result["skipped"]["low_score"] == 1
    assert result["skipped"]["error"] == 1
    assert result["test"]["sft"] == 0


async def test_grouping_replay_and_no_leakage(dataset, fake_redis, tmp_path):
    from training.replay import replay

    for i in range(5):
        await dataset("user", f"第{i}题", f"t{i}")
        await dataset("ai", f"原答{i}", f"t{i}", score=20, corrected=f"修订{i}", score_manual="1")
        await dataset("user", f"第{i}题追问")
        await dataset("proxy", "人工回答", source="manual")
        await close(fake_redis)
    first = await export.export_training_data(fake_redis, "case")
    second = await export.export_training_data(fake_redis, "case")
    assert first["manifest"] != second["manifest"]
    manifest = Path(first["manifest"])
    assert manifest.read_bytes() == Path(second["manifest"]).read_bytes()
    index = json.loads(manifest.read_text("utf-8"))
    assert len(index["train"]) == 8
    assert len(index["test"]) == 2
    assert {x["block_id"] for x in index["train"]}.isdisjoint(x["block_id"] for x in index["test"])
    assert first["dpo"] == 4 and first["test"]["dpo"] == 1
    a, b = rows(first["test_files"][2])
    assert "output" not in a and "output" not in b
    pair, = rows(first["test_files"][1])
    assert pair["conversations"][-1]["value"] == a["instruction"]
    assert b["history"] == [[a["instruction"], pair["chosen"]["value"]]]
    candidates = tmp_path / "predictions.jsonl"
    export._write_jsonl(candidates, [{"id": b["id"], "output": "人工回答"},
                                     {"id": a["id"], "output": pair["rejected"]["value"]}])
    report = replay(manifest, candidates)
    assert report["predictions"] == {"count": 2, "missing": 0, "exact_match": 1,
                                     "compared_pairs": 1, "rejected_match": 1}
    assert report["original_replies"]["scores"]["human"] == {"count": 1, "mean": 20}
    assert report["original_replies"]["scores"]["factuality"]["mean"] is None
    assert "原答" not in json.dumps(report, ensure_ascii=False)
    candidates.write_text(json.dumps({"id": index["train"][0]["id"], "output": "bad"}), encoding="utf-8")
    with pytest.raises(ValueError, match="候选编号"):
        replay(manifest, candidates)
    index["test"][0]["block_id"] = index["train"][0]["block_id"]
    manifest.write_text(json.dumps(index), encoding="utf-8")
    with pytest.raises(ValueError, match="交叉"):
        replay(manifest)
    Path(first["test_files"][0]).write_text("", encoding="utf-8")
    with pytest.raises(ValueError, match="校验"):
        replay(manifest)


async def test_duplicate_inputs_roleplay_and_equal_timestamps(dataset, fake_redis, monkeypatch):
    from training.replay import replay

    monkeypatch.setattr(cs, "_now_ms", lambda: 1700000000000)
    await dataset("user", "Ａ")
    await dataset("user", "B")
    await dataset("ai", "回答", score=97)
    await close(fake_redis)
    await dataset("user", "a b")
    await dataset("ai", "回答", score=97)
    await close(fake_redis)
    await dataset("user", "孤立问题")
    await close(fake_redis)
    await dataset("ai", "孤立回答", score=95)
    for role, content in [("user", "A"), ("system", "舞台说明"), ("user", "b"), ("assistant", "剧本回答")]:
        await cs.append_roleplay_message(fake_redis, "case", role=role, content=content,
                                         score_base=99 if role == "assistant" else None)
    result = await export.export_training_data(fake_redis, "case")
    assert result["skipped"]["duplicate"] == 1
    assert result["test"]["sft"] == 0
    assert [s["instruction"] for s in rows(result["files"][0])] == ["Ａ\nB", "A\nb"]
    assert replay(Path(result["manifest"]))["test"] == 0


async def test_zero_threshold_and_unscored(dataset, fake_redis, monkeypatch):
    from api import rest_training
    from unittest.mock import AsyncMock

    monkeypatch.setattr(rest_training, "get_redis", AsyncMock(return_value=fake_redis))
    await dataset("user", "零分")
    await dataset("ai", "经过打分", score=0)
    await dataset("user", "未评分")
    await dataset("ai", "没有评分")
    result = await rest_training.export_data("case", {"min_score": 0})
    assert result["sft"] == 1 and result["min_score"] == 0
    assert rows(result["files"][0])[0]["output"] == "经过打分"


async def test_failure_publishes_no_partial_snapshot(dataset, tmp_path, fake_redis, monkeypatch):
    def fail(*args):
        raise OSError("写入失败")

    monkeypatch.setattr(export, "_write_jsonl", fail)
    with pytest.raises(OSError):
        await export.export_training_data(fake_redis, "case")
    assert not list(tmp_path.iterdir())


async def test_benchmark_uses_same_boundaries(dataset, fake_redis):
    from training.benchmark import _collect_contexts

    await dataset("user", "前半句")
    await dataset("user", "后半句")
    await dataset("ai", "完整回答")
    await dataset("proxy", "主动消息", source="proxy")
    await dataset("user", "新问题")
    assert await _collect_contexts(fake_redis, "case", 5) == [
        {"history": [], "user_text": "前半句\n后半句"}, {"history": [], "user_text": "新问题"},
    ]


async def test_missing_answer_and_batch_metadata(dataset, fake_redis, monkeypatch):
    monkeypatch.setattr(cs, "_now_ms", lambda: 1700000000000)
    ids = await cs.append_message_batch(fake_redis, "case", items=[
        {"sender": "user", "content": "回答已删", "turn_id": "lost", "delivery_status": "sent"},
        {"sender": "user", "content": "新问题", "turn_id": "new", "delivery_status": "sent"},
        {"sender": "ai", "content": "新回答", "turn_id": "new", "delivery_status": "sent"},
        {"sender": "user", "content": "未完成", "turn_id": "part", "delivery_status": "partial"},
        {"sender": "ai", "content": "半句", "turn_id": "part", "delivery_status": "partial"},
    ])
    for index in (2, 4):
        await cs.set_score(fake_redis, ids[index], score_base=90, mood_value=0.5, mood_bias=0)
    result = await export.export_training_data(fake_redis, "case")
    sample, = rows(result["files"][0])
    assert sample["instruction"] == "新问题" and not sample["history"]
    manifest = json.loads(Path(result["manifest"]).read_text("utf-8"))
    assert manifest["train"][0]["turn_id"] == "new"
    assert manifest["train"][0]["inputs"] == [ids[1]]


def test_holdout_does_not_select_oversized_conversation():
    records = []
    for source, sizes in (("pos", [1000]), ("correction", [1] * 10), ("roleplay", [1] * 10)):
        for i, size in enumerate(sizes):
            for j in range(size):
                key = f"{source}-{i}-{j}"
                meta = {"block_id": f"{source}-{i}", "turn_id": key, "source": source}
                records.append((meta, {"instruction": key}, ""))
    held = export._holdout(records)
    assert held == {"correction-0", "correction-1", "roleplay-0", "roleplay-1"}
    assert held == export._holdout(list(reversed(records)))
