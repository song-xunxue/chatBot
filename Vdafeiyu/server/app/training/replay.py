"""离线回放与快照验收。2026-12-31 新增仅用标准库的命令行，支持按样本编号比对候选回复。"""
import argparse
import hashlib
import json
from collections import Counter
from pathlib import Path
from unicodedata import normalize

FILES = ("train/sft.jsonl", "train/dpo.jsonl", "test/sft.jsonl", "test/dpo.jsonl", "test/inputs.jsonl")


def normalized(text: str) -> str:
    return " ".join(normalize("NFKC", text).casefold().split())


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _rows(path):
    with path.open(encoding="utf-8-sig") as stream:
        for line in stream:
            yield json.loads(line)


def _check_split(directory, split, index):
    samples = list(_rows(directory / split / "sft.jsonl"))
    pairs = list(_rows(directory / split / "dpo.jsonl"))
    keys, cases = set(), {}
    number = 0
    for row, (meta, sample) in enumerate(zip(index, samples, strict=True), 1):
        uid = meta["id"]
        if uid in cases or meta["sft_row"] != row:
            raise ValueError("样本编号重复或索引错位")
        keys.update({("block", meta["block_id"]), ("turn", meta["turn_id"]), ("id", uid),
                     ("input", normalized(sample["instruction"]))})
        keys.update(("input", normalized(pair[0])) for pair in sample["history"])
        rejected = None
        if meta["source"] == "correction":
            number += 1
            if meta["dpo_row"] != number or number > len(pairs):
                raise ValueError("偏好对索引错位")
            pair = pairs[number - 1]
            rejected = pair["rejected"]["value"]
            if (normalized(rejected) == normalized(sample["output"])
                    or pair["chosen"]["value"] != sample["output"]
                    or pair["conversations"][-1]["value"] != sample["instruction"]):
                raise ValueError("偏好对与对应样本不一致")
        cases[uid] = (sample, rejected)
    if number != len(pairs):
        raise ValueError("存在未关联的偏好对")
    return keys, cases


def _reference_metrics(index):
    """指标只描述原始回复的已知评价，缺失分不计入均值。"""
    values = {k: [] for k in ("persona", "relevance", "factuality", "naturalness", "human")}
    votes = Counter()
    for row in index:
        for item in row["evaluation"]:
            for field in values:
                value = item["human"]["score"] if field == "human" else item[field]
                if value is not None:
                    values[field].append(value)
            votes.update(item["memory"].values())
    return {"scores": {name: {"count": len(nums), "mean": round(sum(nums) / len(nums), 2) if nums else None}
                       for name, nums in values.items()},
            "memory": {"helpful": votes[1], "unused": votes[0], "misused": votes[-1]}}


def replay(manifest: Path, predictions: Path | None = None) -> dict:
    """校验完整快照，候选仅允许来自留出集。输出汇总，不打印私聊或模型回复。"""
    directory = manifest.parent
    data = json.loads(manifest.read_text(encoding="utf-8"))
    if data.get("schema") != 1 or any(digest(directory / f) != data["sha256"][f] for f in FILES):
        raise ValueError("快照版本或文件校验失败")
    train_keys, _ = _check_split(directory, "train", data["train"])
    test_keys, cases = _check_split(directory, "test", data["test"])
    if train_keys & test_keys:
        raise ValueError("训练集与测试集存在交叉")
    for entry, (uid, (sample, _)) in zip(_rows(directory / "test/inputs.jsonl"), cases.items(), strict=True):
        if entry != {"id": uid, "system": sample["system"], "history": sample["history"],
                     "instruction": sample["instruction"]}:
            raise ValueError("回放输入与测试集不一致")
    report = {"train": len(data["train"]), "test": len(cases), "proactive": len(data["proactive"]),
              "by_source": dict(Counter(row["source"] for row in data["test"])),
              "original_replies": _reference_metrics(data["test"])}
    if predictions is not None:
        seen = set()
        exact = rejected = compared_pairs = 0
        for entry in _rows(predictions):
            uid, text = entry["id"], entry["output"]
            if uid not in cases or uid in seen or not isinstance(text, str) or not text.strip():
                raise ValueError("候选编号不属于测试集、重复或回答为空")
            seen.add(uid)
            sample, negative = cases[uid]
            exact += normalized(text) == normalized(sample["output"])
            if negative is not None:
                compared_pairs += 1
                rejected += normalized(text) == normalized(negative)
        report["predictions"] = {"count": len(seen), "missing": len(cases) - len(seen), "exact_match": exact,
                                 "compared_pairs": compared_pairs, "rejected_match": rejected}
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--predictions", type=Path)
    args = parser.parse_args()
    try:
        print(json.dumps(replay(args.manifest, args.predictions), ensure_ascii=False, indent=2))
    except (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError) as error:
        parser.error(str(error) if type(error) is ValueError else "文件或字段无效，请核对快照和候选格式")
