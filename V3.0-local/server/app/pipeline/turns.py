"""
按聊天对象串行处理回合，互不占用其他对象的执行时间。
2026-12-30 新增单进程异步互斥，覆盖媒体处理、生成、投递与历史提交。
"""
import asyncio
import logging
from contextlib import asynccontextmanager
from weakref import WeakValueDictionary


class _Turn:
    def __init__(self):
        self.lock = asyncio.Lock()
        self.owner = None


# 持有者和排队者各自保留强引用，结束或取消后自动释放空闲对象。
_turns: WeakValueDictionary[str, _Turn] = WeakValueDictionary()


def busy(oid: str) -> bool:
    return oid in _turns  # 包括锁交接给排队任务的间隙


@asynccontextmanager
async def serial_turn(oid: str):
    """同一任务可从入口进入管道，子任务仍须按对象排队。"""
    turn = _turns.setdefault(oid, _Turn())
    task = asyncio.current_task()
    if turn.owner is task:
        yield
        return
    async with turn.lock:
        turn.owner = task
        try:
            yield
        finally:
            turn.owner = None


# 后台回合处理和待下发的通道通知都保留强引用，关闭时统一等待。
_BG_TASKS: set[asyncio.Task] = set()


def run_background(job, name: str) -> None:
    task = asyncio.create_task(job, name=name)
    _BG_TASKS.add(task)
    task.add_done_callback(_finished)


def _finished(task: asyncio.Task) -> None:
    _BG_TASKS.discard(task)
    if not task.cancelled() and task.exception():
        logging.getLogger(__name__).error("回合后台处理失败", exc_info=task.exception())


async def drain_background(timeout: float = 5.0) -> None:
    """停服时限时等待评分、记忆及通道通知，超时则取消并回收。"""
    if _BG_TASKS:
        _, pending = await asyncio.wait(list(_BG_TASKS), timeout=timeout)
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
