"""LLaMA-Factory 数据导出。2026-12-31 按完整回合清洗、隔离训练和回放，保留来源索引。"""
import asyncio
import json
import time
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from core.config import PROJECT_ROOT
from score.evaluation import evaluation
from storage import chat_store
from training.replay import FILES, digest, normalized
from training.turns import iter_turns

SOURCES = ("pos", "manual", "correction", "roleplay")


def _training_dir() -> Path:
    path = PROJECT_ROOT / "server" / "data" / "training"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _write_jsonl(path: Path, items) -> None:
    with path.open("x", encoding="utf-8") as stream:
        for item in items:
            stream.write(json.dumps(item, ensure_ascii=False) + "\n")


def _preference(sample: dict, rejected: str) -> dict:
    conversations = [{"from": "system", "value": sample["system"]}]
    for question, answer in sample["history"]:
        conversations.extend([{"from": "human", "value": question}, {"from": "gpt", "value": answer}])
    conversations.append({"from": "human", "value": sample["instruction"]})
    return {"conversations": conversations,
            "chosen": {"from": "gpt", "value": sample["output"]},
            "rejected": {"from": "gpt", "value": rejected}}


async def _collect(redis, oid, prompt, threshold, skipped, proactive):
    """逐段读取完整索引。不可用的段读取失败时中止，避免发布缺失剧本的快照。"""
    seen = set()
    records = []
    for roleplay in (False, True):
        list_blocks = chat_store.list_roleplay_blocks if roleplay else chat_store.list_blocks
        list_messages = chat_store.list_roleplay if roleplay else chat_store.list_messages
        for block in reversed(await list_blocks(redis, oid, limit=0)):
            bid = block["block_id"]
            if block["object_id"] != oid:
                raise ValueError("会话段与导出对象不匹配")
            messages = await list_messages(redis, oid, block_id=bid, limit=0)
            if any(m["object_id"] != oid or m["block_id"] != bid for m in messages):
                raise ValueError("消息与导出对象或会话段不匹配")
            history = []
            for turn in iter_turns(messages, roleplay=roleplay, skipped=skipped, proactive=proactive):
                if turn.reset:
                    history = []
                    continue
                kind = turn.classify(threshold, roleplay) if turn.answers else "unanswered"
                if kind not in SOURCES:
                    skipped[kind] += 1
                    history = []
                    continue
                question, chosen = turn.question, turn.chosen
                rejected = turn.original if kind == "correction" else ""
                key = (kind, normalized(question), normalized(chosen), normalized(rejected))
                if key in seen:
                    skipped["duplicate"] += 1
                    history = []
                    continue
                seen.add(key)
                sample = {"instruction": question, "input": "", "output": chosen, "system": prompt,
                          "history": history}
                meta = {"id": turn.answers[0]["mid"], "block_id": bid, "turn_id": turn.turn_id, "source": kind,
                        "inputs": [m["mid"] for m in turn.users], "replies": [m["mid"] for m in turn.answers],
                        "delivery": [m.get("delivery_status") or None for m in turn.answers],
                        "evaluation": [evaluation(m) for m in turn.answers]}
                records.append((meta, sample, rejected))
                history = (history + [[question, chosen]])[-10:]
    return records


def _holdout(records) -> set[str]:
    """会话段按相同输入、回合编号连通分组。按来源估算两成留出量。"""
    parent = {}
    owners = {}

    def root(block):
        while parent[block] != block:
            parent[block] = parent[parent[block]]
            block = parent[block]
        return block

    for meta, sample, _ in records:
        bid = meta["block_id"]
        parent.setdefault(bid, bid)
        for key in (("input", normalized(sample["instruction"])), ("turn", meta["turn_id"])):
            other = owners.setdefault(key, bid)
            a, b = root(bid), root(other)
            parent[max(a, b)] = min(a, b)
    groups = {}
    totals = Counter()
    for meta, _, _ in records:
        group = root(meta["block_id"])
        groups.setdefault(group, Counter())[meta["source"]] += 1
        totals[meta["source"]] += 1
    if len(groups) < 2:
        return set()

    # 整组优先。按来源控制样本量，避免少数超长会话占掉大部分训练数据。
    budget = Counter({kind: min(n - 1, max(1, round(n * 0.2))) for kind, n in totals.items()})
    ordered = sorted(groups, key=lambda group: (-groups[group].total(), group))
    chosen = set()
    for group in ordered:
        if groups[group] <= budget:
            chosen.add(group)
            budget.subtract(groups[group])
    if not chosen:
        # 小数据集可能没有任何组落在预算内，选择最接近目标的完整组。
        target = max(1, round(len(records) * 0.2))
        chosen.add(min(groups, key=lambda g: (abs(groups[g].total() - target), groups[g].total(), g)))
    return {bid for bid in parent if root(bid) in chosen}


def _write_split(folder, records):
    folder.mkdir()
    pairs = []
    index = []
    counts = dict.fromkeys(SOURCES, 0)
    for meta, sample, rejected in records:
        counts[meta["source"]] += 1
        if rejected:
            pairs.append(_preference(sample, rejected))
        index.append({**meta, "sft_row": len(index) + 1, "dpo_row": len(pairs) if rejected else None})
    _write_jsonl(folder / "sft.jsonl", (s for _, s, _ in records))
    _write_jsonl(folder / "dpo.jsonl", pairs)
    counts["dpo_pairs"] = len(pairs)
    return index, {"sft": len(index), "dpo": len(pairs), "by_source": counts}


async def export_training_data(redis, oid: str, *, min_score: int = 85) -> dict:
    """导出单对象快照。files 和顶层统计仅包含训练集，测试集单列。"""
    from takeover.service import _resolve_persona
    from persona.renderer import render_system_prompt

    min_score = max(0, min(100, int(min_score)))
    prompt = render_system_prompt(await _resolve_persona(redis, oid))
    skipped, proactive = Counter(), []
    records = await _collect(redis, oid, prompt, min_score, skipped, proactive)
    return await asyncio.to_thread(_publish, _training_dir(), oid, min_score, records, skipped, proactive)


def _publish(base: Path, oid: str, min_score: int, records, skipped, proactive) -> dict:
    """文件编码与校验移出服务事件循环。"""
    held = _holdout(records)
    train = [r for r in records if r[0]["block_id"] not in held]
    test = [r for r in records if r[0]["block_id"] in held]
    output = base / (time.strftime("%Y%m%d_%H%M%S_") + uuid4().hex[:12])
    # 同卷暂存，所有文件写完后一次重命名，避免并发覆盖和半成品。
    with TemporaryDirectory(dir=base, prefix=".export-") as temp:
        work = Path(temp) / "snapshot"
        work.mkdir()
        train_index, stats = _write_split(work / "train", train)
        test_index, test_stats = _write_split(work / "test", test)
        _write_jsonl(work / "test" / "inputs.jsonl",
                     ({"id": meta["id"], "system": s["system"], "history": s["history"],
                       "instruction": s["instruction"]} for meta, s, _ in test))
        manifest = {"schema": 1, "min_score": min_score, "train": train_index, "test": test_index,
                    "proactive": proactive, "skipped": dict(skipped),
                    "sha256": {name: digest(work / name) for name in FILES}}
        (work / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        work.rename(output)
    return {**stats, "test": test_stats, "oid": oid, "min_score": min_score, "proactive": len(proactive),
            "skipped": dict(skipped), "manifest": str(output / "manifest.json"),
            "files": [str(output / "train" / name) for name in ("sft.jsonl", "dpo.jsonl")],
            "test_files": [str(output / "test" / name) for name in ("sft.jsonl", "dpo.jsonl", "inputs.jsonl")]}
