import asyncio
import logging
from typing import Coroutine, Optional


class BackgroundTaskRegistry:
    """
    Tracks detached background tasks (such as Netts special-energy dispatches)
    so uncaught exceptions are logged and graceful shutdown can await in-flight work.
    """

    def __init__(self) -> None:
        self._tasks: set[asyncio.Task] = set()

    def create_task(self, coro: Coroutine, *, name: Optional[str] = None) -> asyncio.Task:
        task = asyncio.create_task(coro, name=name)
        self._tasks.add(task)
        task.add_done_callback(self._on_done)
        return task

    def _on_done(self, task: asyncio.Task) -> None:
        self._tasks.discard(task)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            logging.error(
                "❌ [BackgroundTask] 后台任务 %s 发生未捕获异常: %s",
                task.get_name(),
                exc,
                exc_info=exc,
            )

    @property
    def active_count(self) -> int:
        return len(self._tasks)

    async def drain(self, timeout: float = 15.0) -> int:
        if not self._tasks:
            return 0
        pending = list(self._tasks)
        logging.info("⏳ [BackgroundTask] 等待 %d 个在途发货/后台任务收尾 (超时 %.1fs)...", len(pending), timeout)
        done, still_pending = await asyncio.wait(pending, timeout=timeout)
        if still_pending:
            logging.warning(
                "⚠️ [BackgroundTask] %d 个后台任务超出优雅等待时间，将取消（剩余处理中订单由恢复巡检转人工核对）。",
                len(still_pending),
            )
            for t in still_pending:
                t.cancel()
            await asyncio.gather(*still_pending, return_exceptions=True)
        return len(done)


runtime_tasks = BackgroundTaskRegistry()
