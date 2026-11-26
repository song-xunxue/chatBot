"""
栈环境识别(两栈 scripts/ 下各一份,内容逐字一致):
按脚本文件所在位置判断自己在哪个栈,给出该栈的固定参数(面板端口 / redis 端口 / .env 路径 /
MCP server 名后缀),并提供读 .env 指定键的小工具。有了它,同一份脚本放进两个栈目录就能
各自连对服务,不必维护两份只差几个常量的副本。

判栈规则(由近及远找祖先目录名,不区分大小写):
  祖先里有 Vdafeiyu/   → 大肥鱼栈(面板 8081 / redis 6380 / 后缀 dafeiyu)
  祖先里有 V3.0-local/ → V3.0-local 栈(面板 8091 / redis 6390 / 后缀 local)
  都没有 → 抛 RuntimeError(脚本应在 <栈目录>/scripts/ 下运行)

用法(同目录脚本):
  from stack_env import resolve_stack, read_env
  stack = resolve_stack()                         # dict:name/root/panel_port/redis_port/suffix/env_file
  token = read_env(stack["env_file"], "ACCESS_TOKEN")

日期: 2026-11-26

2026-11-26
变更说明：
  1. 新建:resolve_stack / read_env——供同目录的 MCP 薄壳与同步脚本共用
"""
from pathlib import Path

# 栈名 → (栈目录名, 面板端口, redis 端口, MCP server 名后缀)
STACKS: dict[str, tuple[str, int, int, str]] = {
    "dafeiyu": ("Vdafeiyu", 8081, 6380, "dafeiyu"),    # 大肥鱼栈
    "local": ("V3.0-local", 8091, 6390, "local"),      # V3.0-local 栈
}


def resolve_stack(script_file: str = __file__) -> dict:
    """按脚本所在位置判栈,返回 {name, root, panel_port, redis_port, suffix, env_file}。
    script_file 传调用方自己的 __file__(本模块与调用方同目录,缺省值也成立)"""
    here = Path(script_file).resolve()
    for anc in here.parents:                     # 由近及远:scripts/ 的上一级通常就是栈目录
        for name, (dirname, panel_port, redis_port, suffix) in STACKS.items():
            # lower():Windows 目录名大小写不敏感,按不区分大小写比较
            if anc.name.lower() == dirname.lower():
                return {"name": name, "root": anc, "panel_port": panel_port,
                        "redis_port": redis_port, "suffix": suffix, "env_file": anc / ".env"}
    raise RuntimeError(f"无法判栈:脚本不在任何栈目录内({here});应在 V3.0-local/scripts/ "
                       f"或 Vdafeiyu/scripts/ 下运行")


def read_env(env_file, key: str, default: str = "") -> str:
    """读 .env 文本里的某个键(不依赖 pydantic/dotenv,脚本可直接运行)。
    文件不存在或没有该键返回 default;值两端的引号与空白去掉"""
    try:
        for line in Path(env_file).read_text(encoding="utf-8").splitlines():
            k, _, v = line.partition("=")
            if k.strip() == key:
                return v.strip().strip('"').strip("'")
    except OSError:
        pass
    return default


__all__ = ["STACKS", "resolve_stack", "read_env"]
