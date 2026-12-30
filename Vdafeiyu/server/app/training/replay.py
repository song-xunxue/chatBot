"""训练快照文件清单与校验。2026-12-31 新增输入规范化和摘要。"""
import hashlib
from pathlib import Path
from unicodedata import normalize

FILES = ("train/sft.jsonl", "train/dpo.jsonl", "test/sft.jsonl", "test/dpo.jsonl", "test/inputs.jsonl")


def normalized(text: str) -> str:
    return " ".join(normalize("NFKC", text).casefold().split())


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()
