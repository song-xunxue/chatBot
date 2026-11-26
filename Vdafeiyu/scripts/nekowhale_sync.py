"""
nekowhale 表情库同步(2026-11-24 能力工具化第二批·方案三 A 变体):
把 DSH 侧的「大肥鱼哈基米表情包」知识库(322 张,逐张带 情绪/标签/使用场景 描述)一次性
镜像进本栈表情包库——下载 GIF 到 server/data/stickers/ + 描述注册进 redis
mychat:sticker:lib。注册后原生吃现有全链路:sticker_plus 自动配图(picker 心情过滤/
bigram 打分)、SendStickerTool、出站 token 翻译层,零运行时依赖(不依赖 DSH/62666 服务)。

数据源(只读):
  - 知识: C:/Users/26904/.dsh/nekowhale-stickers/cache/meme/kit/nekowhale.json
          (插件从 kiriyuki.com/meme/kit/nekowhale.json 同步的缓存;字段 id/emotion/tags/use/desc)
  - 媒体: https://kiriyuki.com/media/gif/{pack}/{file}?h={sha1前12} (manifest.gif_base)
          下載后校验 SHA-1 前 12 位(与插件 sync.js 同口径),防半截文件入库
幂等:文件已存在且 SHA-1 校验通过则跳过下载;注册用 hset 覆盖(描述更新无损)。

用法(栈目录下,redis 须已启动;两栈 scripts/ 下各一份,内容逐字一致,自动判栈):
  python scripts/nekowhale_sync.py [--dry-run] [--limit N] [--redis-port N]
  (默认 redis 端口按脚本所在栈取:V3.0-local 栈 6390 / 大肥鱼栈 6380)

日期: 2026-11-24

2026-11-24
变更说明:
  1. 新建:nekowhale 知识库 → 本栈表情包库一次性镜像(下载 GIF + 描述注册,幂等)

2026-11-26
变更说明:
  1. 双栈同步:两份副本改为逐字一致——默认 redis 端口按脚本所在栈取(见 stack_env.py)
"""
import argparse
import hashlib
import json
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

from stack_env import resolve_stack

_STACK = resolve_stack()   # 按本文件所在栈目录判栈(默认 redis 端口)

STICKER_LIB_KEY = "mychat:sticker:lib"
_DEFAULT_SITE = "https://kiriyuki.com"
# 默认知识/manifest 路径(DSH 侧只读缓存;两个栈共用同一份,不复制)
_KNOWLEDGE = Path(r"C:/Users/26904/.dsh/nekowhale-stickers/cache/meme/kit/nekowhale.json")
_MANIFEST = Path(r"C:/Users/26904/.dsh/nekowhale-stickers/manifest.json")
_DESC_MAX = 38   # 出站 token 正则 [表情包: x] 描述上限 40,留 2 字余量
_HEADERS = {"User-Agent": "nekowhale-stickers (+https://kiriyuki.com)"}


def build_desc(item: dict) -> str:
    """知识条目 → 库描述:情绪+标签+使用场景拼一句,≤38 字(token 正则上限内)。
    描述是 picker bigram 打分与 send_sticker 匹配的唯一依据,组合要保留检索面。"""
    parts = []
    if item.get("emotion"):
        parts.append(item["emotion"])
    tags = [t for t in (item.get("tags") or []) if t]
    if tags:
        parts.append("、".join(tags[:3]))
    if item.get("use"):
        parts.append(item["use"])
    desc = "，".join(p for p in parts if p)
    return desc[:_DESC_MAX]


def sha1_prefix(data: bytes) -> str:
    return hashlib.sha1(data).hexdigest()[:12]


def download(site: str, gif_base: str, item: dict, dest: Path) -> tuple[str, int]:
    """下载单张并 SHA-1 校验;返回 (状态, 字节数)。状态: ok/exists/hash_mismatch/http_error。"""
    if dest.exists():
        if sha1_prefix(dest.read_bytes()) == item["hash"]:
            return "exists", dest.stat().st_size
    url = "{}{}/{}?h={}".format(site, gif_base,
                                urllib.parse.quote(f"{item['pack']}/{item['file']}"),
                                item["hash"])
    req = urllib.request.Request(url, headers=_HEADERS)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            data = r.read()
    except Exception as e:
        print(f"  [失败] {item['id']}: {e}")
        return "http_error", 0
    if sha1_prefix(data) != item["hash"]:
        return "hash_mismatch", 0
    dest.write_bytes(data)
    return "ok", len(data)


def main() -> int:
    ap = argparse.ArgumentParser(description="nekowhale 表情库同步进本栈")
    ap.add_argument("--redis-port", type=int, default=_STACK["redis_port"],
                    help="本栈 redis 端口(缺省按脚本所在栈:V3.0-local 栈 6390 / 大肥鱼栈 6380)")
    ap.add_argument("--dry-run", action="store_true", help="只统计不下载不注册")
    ap.add_argument("--limit", type=int, default=0, help="最多处理 N 张(0=全部)")
    args = ap.parse_args()

    # 本栈表情包目录(脚本在 <栈>/scripts/ 下,上一级即栈根)
    stack_root = Path(__file__).resolve().parent.parent
    sticker_dir = stack_root / "server" / "data" / "stickers"

    knowledge = json.loads(_KNOWLEDGE.read_text(encoding="utf-8"))
    manifest = json.loads(_MANIFEST.read_text(encoding="utf-8"))
    items = {it["id"]: it for it in manifest["items"]}
    entries = [k for k in knowledge.get("stickers", []) if k["id"] in items]
    if args.limit:
        entries = entries[: args.limit]
    print(f"知识 {len(knowledge.get('stickers', []))} 条 / manifest {len(items)} 张 → 本次处理 {len(entries)} 张")
    print(f"目标库目录: {sticker_dir}  redis: 127.0.0.1:{args.redis_port}")

    gif_base = manifest.get("gif_base", "/media/gif")
    stats = {"ok": 0, "exists": 0, "hash_mismatch": 0, "http_error": 0}
    t0 = time.time()
    if not args.dry_run:
        import redis as redis_sync   # 同步客户端即可(脚本一次性任务)
        r = redis_sync.Redis(host="127.0.0.1", port=args.redis_port, decode_responses=True)
        r.ping()
        sticker_dir.mkdir(parents=True, exist_ok=True)

    reg = 0
    for i, entry in enumerate(entries, 1):
        it = items[entry["id"]]
        desc = build_desc(entry)
        dest = sticker_dir / f"nk{it['hash']}.gif"
        if args.dry_run:
            state = "dry"
        else:
            state, _ = download(_DEFAULT_SITE, gif_base, it, dest)
            stats[state] = stats.get(state, 0) + 1
            if state in ("ok", "exists"):
                r.hset(STICKER_LIB_KEY, dest.name, desc)
                reg += 1
        if i % 50 == 0 or i == len(entries):
            print(f"  进度 {i}/{len(entries)}  (累计 {stats}  注册 {reg}  {time.time()-t0:.0f}s)")

    if args.dry_run:
        print("dry-run 完成(未下载未注册)。抽样描述前 5 条:")
        for entry in entries[:5]:
            print(f"  {entry['id']}  →  {build_desc(entry)}")
    else:
        total = r.hlen(STICKER_LIB_KEY)
        print(f"完成:新下载 {stats['ok']} / 已存在 {stats['exists']} / 失败 "
              f"{stats['http_error'] + stats['hash_mismatch']} / 本次注册 {reg};库现有 {total} 条")
    return 0 if (args.dry_run or stats["http_error"] + stats["hash_mismatch"] == 0) else 1


if __name__ == "__main__":
    sys.exit(main())
