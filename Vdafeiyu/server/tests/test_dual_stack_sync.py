"""
双栈同步守卫(2026-11-26):把「双栈同步铁律」变成会红的测试。
铁律:V3.0-local 与 Vdafeiyu 共架构处的代码必须双向同步(两栈各一份、逐字一致);
     单栈专属功能(世界书/做梦与日记等)以独立文件存在,共用核心不写按栈分支。

守三条:
  1. 两栈都有的文件必须逐字一致(行尾 CRLF/LF 归一后比较),例外须登记 ALLOWED_DIFF 并写明缘由;
  2. 只在一个栈存在的文件必须命中 STACK_ONLY 的登记(按栈 + glob + 缘由),新冒出来的单栈文件被拦下;
  3. 共用文件(server/app 下两栈都有的 .py)不得 import 单栈专属模块——否则另一栈一跑就炸,
     也等于把专属功能又写回了共用核心(探测器自检见 test_single_stack_import_detector)。

范围:server/app、server/tests、scripts、server/scripts(相对栈目录)。本文件两栈各一份且逐字一致。
失败时先问:这是共用代码的改动吗?是 → 同步到另一栈;确实只属于一个栈 → 登记并写明缘由。

日期: 2026-11-26

2026-11-26
变更说明：
  1. 新建:双栈同步守卫(共有文件一致性 / 单栈文件登记 / 共用核心不得依赖单栈模块)
"""
import fnmatch
import re
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[3]          # <栈>/server/tests/x.py → 上三级 = 仓库根
_STACKS = ("V3.0-local", "Vdafeiyu")
_SCOPES = ("server/app", "server/tests", "scripts", "server/scripts")
_IGNORE_DIRS = {"__pycache__", ".pytest_cache"}
_IGNORE_SUFFIXES = (".pyc", ".pyo")

# 允许两栈不一致的共有文件:相对路径 → 缘由(没写缘由的例外不算数)
ALLOWED_DIFF: dict[str, str] = {
    "server/app/persona/default.py": "两栈各自的线上人设内容,本就该不同",
    "scripts/heal-napcat.ps1": "两栈 NapCat 形态不同(node 反向 WS / QQ.exe HTTP),掉线自愈脚本各自适配",
}

# 只在一个栈存在的文件:栈名 → [(glob, 缘由)]
STACK_ONLY: dict[str, list[tuple[str, str]]] = {
    "V3.0-local": [
        ("server/app/api/rest_diary.py", "做梦与日记 REST(单栈功能)"),
        ("server/app/api/rest_worldbook.py", "世界书 REST(单栈功能)"),
        ("server/app/memory/worldbook*.py", "世界书存储与注入运行时(单栈功能)"),
        ("server/app/memory/stack_extensions.py", "本栈记忆扩展登记:把世界书挂上 memory/hooks 事件总线"),
        ("server/app/plugins/dream/*", "做梦与日记插件(单栈功能)"),
        ("server/tests/m_wb/*", "世界书测试"),
        ("server/tests/m6/test_dream.py", "做梦插件测试"),
        ("server/tests/m7/test_rest_dream.py", "日记 REST 测试"),
        ("server/scripts/*.py", "一次性维护脚本(数据整理/存量清洗/世界书迁移/表情包恢复)"),
        ("scripts/*.ps1", "本栈启动/看护脚本(两栈形态不同,各自维护)"),
        ("scripts/*.cmd", "本栈无窗启动垫片"),
    ],
    "Vdafeiyu": [
        ("scripts/*.ps1", "本栈启动/看护脚本(两栈形态不同,各自维护)"),
    ],
}

# 单栈专属模块名(守卫 3):共用核心不得 import 它们
_SINGLE_STACK_MODULES: tuple[str, ...] = ("worldbook", "worldbook_runtime", "worldbook_store",
                                          "rest_diary", "rest_worldbook", "stack_extensions", "dream")


def _files(stack_root: Path, scope: str) -> dict[str, Path]:
    """栈内某范围的全部文件:相对栈目录的路径 → Path(跳过缓存目录与字节码)"""
    base = stack_root / scope
    if not base.is_dir():
        return {}
    return {p.relative_to(stack_root).as_posix(): p for p in base.rglob("*")
            if p.is_file() and not (_IGNORE_DIRS & set(p.parts)) and p.suffix not in _IGNORE_SUFFIXES}


def _norm(path: Path) -> bytes:
    """行尾归一(CRLF→LF):git autocrlf 下两栈工作区行尾可能不同,不算内容差异"""
    return path.read_bytes().replace(b"\r\n", b"\n")


def _all_scopes(stack: str) -> dict[str, Path]:
    out: dict[str, Path] = {}
    for scope in _SCOPES:
        out.update(_files(_REPO / stack, scope))
    return out


def _registered_reason(stack: str, rel: str) -> str | None:
    """单栈文件是否已登记:命中 glob 返回缘由,否则 None"""
    for pattern, why in STACK_ONLY.get(stack, ()):
        if fnmatch.fnmatchcase(rel, pattern):
            return why
    return None


@pytest.fixture(scope="module")
def layout():
    """两栈文件表;不是双栈布局(某一栈目录不存在)则整组跳过"""
    if not all((_REPO / s).is_dir() for s in _STACKS):
        pytest.skip("非双栈布局(缺 V3.0-local/ 或 Vdafeiyu/),守卫不适用")
    return {s: _all_scopes(s) for s in _STACKS}


def test_shared_files_identical(layout):
    """守卫 1:两栈都有的文件逐字一致(ALLOWED_DIFF 登记过的除外)"""
    a, b = (_REPO / s for s in _STACKS)
    shared = sorted(set(layout[_STACKS[0]]) & set(layout[_STACKS[1]]))
    drifted = []
    for rel in shared:
        if rel in ALLOWED_DIFF:
            continue
        if _norm(a / rel) != _norm(b / rel):
            drifted.append(rel)
    assert not drifted, (
        "共用文件两栈不一致(双栈同步铁律:共架构处改动必须双向同步):\n  "
        + "\n  ".join(drifted)
        + "\n→ 同步到另一栈;确属有意分叉才加进 ALLOWED_DIFF 并写明缘由")


def test_allowed_diff_entries_still_exist(layout):
    """ALLOWED_DIFF 不许过期:登记的文件必须仍是两栈共有的文件(防删文件后名单残留)"""
    shared = set(layout[_STACKS[0]]) & set(layout[_STACKS[1]])
    stale = [rel for rel in ALLOWED_DIFF if rel not in shared]
    assert not stale, f"ALLOWED_DIFF 里的文件已不是两栈共有,请删掉登记: {stale}"


def test_single_stack_files_are_registered(layout):
    """守卫 2:只在一个栈存在的文件必须命中 STACK_ONLY 登记"""
    only = {
        _STACKS[0]: sorted(set(layout[_STACKS[0]]) - set(layout[_STACKS[1]])),
        _STACKS[1]: sorted(set(layout[_STACKS[1]]) - set(layout[_STACKS[0]])),
    }
    unregistered = [(s, rel) for s, rels in only.items() for rel in rels
                    if _registered_reason(s, rel) is None]
    assert not unregistered, (
        "单栈独有文件未登记 STACK_ONLY:\n  "
        + "\n  ".join(f"{s}/{rel}" for s, rel in unregistered)
        + "\n→ 共用文件请同步到另一栈;确属单栈专属才登记并写明缘由")


def _imports_single_stack_module(text: str, mod: str) -> bool:
    """源码里是否有对单栈模块 mod 的 import。认三种写法:
    from memory.worldbook_store import x / import memory.worldbook_store / from memory import worldbook_store
    (第三种是历史上共用核心引用世界书的写法,不能漏)。行尾注释先剥掉,免得注释里的词误报"""
    code = re.sub(r"#.*$", "", text, flags=re.M)
    pat = re.compile(
        r"^\s*(?:from\s+[\w.]*\b%s\b[\w.]*\s+import\b"    # from memory.worldbook_store import x
        r"|import\s+[\w.]*\b%s\b"                         # import memory.worldbook_store
        r"|from\s+[\w.]+\s+import\s+[^\n]*\b%s\b)"        # from memory import worldbook_store[, ...] [as 别名]
        % (mod, mod, mod), re.M)
    return pat.search(code) is not None


def test_shared_core_does_not_import_single_stack_modules(layout):
    """守卫 3:共用核心(server/app 下两栈都有的 .py)不得 import 单栈专属模块"""
    shared = sorted(set(layout[_STACKS[0]]) & set(layout[_STACKS[1]]))
    offenders = []
    for rel in shared:
        if not (rel.startswith("server/app/") and rel.endswith(".py")):
            continue
        text = _norm(_REPO / _STACKS[0] / rel).decode("utf-8", "replace")
        for mod in _SINGLE_STACK_MODULES:
            if _imports_single_stack_module(text, mod):
                offenders.append(f"{rel} → import {mod}")
    assert not offenders, (
        "共用核心依赖了单栈专属模块(另一栈没有该模块会直接炸;专属功能应走 memory/hooks、"
        "_OPTIONAL_ROUTES 这类按「文件在不在」发现的接缝):\n  " + "\n  ".join(offenders))


def test_single_stack_import_detector():
    """守卫 3 的探测器自检:三种 import 写法都认,注释/字符串/普通提及不误报"""
    hit = [
        "from memory import worldbook_store\n",
        "from memory import hooks, worldbook_runtime as wr\n",
        "from memory.worldbook_store import sync_forget\n",
        "import memory.worldbook_store\n",
        "    from api.rest_diary import router\n",
        "from api import rest_worldbook\n",
        "from plugins.dream import service\n",
    ]
    miss = [
        "# from memory import worldbook_store\n",
        "x = 1  # import memory.worldbook_store\n",
        'ROUTES = (("api.rest_diary", "日记"), ("memory.stack_extensions",))\n',
        "logger.info('worldbook 同步失败')\n",
        "from memory import hooks, encoder\n",
        "from core.config import settings\n",
    ]
    for mod, src in [("worldbook_store", hit[0]), ("worldbook_runtime", hit[1]), ("worldbook_store", hit[2]),
                     ("worldbook_store", hit[3]), ("rest_diary", hit[4]), ("rest_worldbook", hit[5]),
                     ("dream", hit[6])]:
        assert _imports_single_stack_module(src, mod), src
    for mod, src in [("worldbook_store", miss[0]), ("worldbook_store", miss[1]), ("rest_diary", miss[2]),
                     ("worldbook", miss[3]), ("worldbook_store", miss[4]), ("worldbook_store", miss[5])]:
        assert not _imports_single_stack_module(src, mod), src
