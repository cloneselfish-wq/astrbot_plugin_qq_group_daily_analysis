"""远端 T2I 延时补渲染调度器。

远端公共渲染端点在晚高峰会出现整段不可用（实测单次故障可持续 5-15 分钟），
单次分发内的多轮即时重试跨不过这种故障。本模块把彻底失败的渲染任务按间隔
排队，到期后重新渲染，成功则回调补发图片，全部失败则静默放弃。
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from ...utils.logger import logger

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

DEFAULT_RETRY_DELAYS: tuple[float, ...] = (180.0, 300.0)
"""默认补渲染间隔：先等 3 分钟，再等 5 分钟。"""

_MAX_PARSED_DELAYS = 4
_MAX_SINGLE_DELAY = 1800.0


def parse_retry_delays(
    raw: object, default: Sequence[float] = DEFAULT_RETRY_DELAYS
) -> list[float]:
    """把配置里的间隔串解析为秒数列表。

    Args:
        raw: 原始配置值，预期为逗号分隔的数字串（如 ``"180,300"``）。
        default: 解析失败或结果为空时使用的回退值。

    Returns:
        正数秒数列表，最多 4 项，单项不超过 1800 秒。
    """
    text = str(raw or "").replace("，", ",").replace(" ", ",")
    parsed: list[float] = []
    for chunk in text.split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        try:
            value = float(chunk)
        except (TypeError, ValueError):
            continue
        if value <= 0:
            continue
        parsed.append(min(value, _MAX_SINGLE_DELAY))
        if len(parsed) >= _MAX_PARSED_DELAYS:
            break
    return parsed or list(default)


class DeferredRenderScheduler:
    """延时补渲染任务调度器（进程内单实例，按任务键去重）。"""

    def __init__(self) -> None:
        """初始化调度器。"""
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._closed = False

    @property
    def pending_count(self) -> int:
        """当前排队中的补渲染任务数量。"""
        return len(self._tasks)

    def schedule(
        self,
        *,
        job_key: str,
        delays: Sequence[float],
        render_factory: Callable[[], Awaitable[str | None]],
        on_image: Callable[[str], Awaitable[None]],
    ) -> bool:
        """登记一次延时补渲染任务。

        Args:
            job_key: 任务唯一键，用于去重（通常取 trace_id）。
            delays: 各次重试前的等待秒数，按顺序执行。
            render_factory: 重新渲染协程，返回图片路径或 Base64 URI，失败返回 None。
            on_image: 渲染成功后的补发回调，入参为图片路径或 Base64 URI。

        Returns:
            是否成功登记；重复键或调度器已关闭时返回 False。
        """
        if self._closed or not delays:
            return False

        running = self._tasks.get(job_key)
        if running is not None and not running.done():
            logger.debug(f"[T2I] 补渲染任务已存在，跳过登记: {job_key}")
            return False

        task = asyncio.create_task(
            self._run(job_key, tuple(delays), render_factory, on_image),
            name=f"deferred-render:{job_key}",
        )
        self._tasks[job_key] = task
        task.add_done_callback(
            lambda _finished, key=job_key: self._tasks.pop(key, None)
        )
        logger.info(
            f"[T2I] 已登记延时补渲染: {job_key}，"
            f"{int(delays[0])}s 后首次重试（共 {len(delays)} 次机会）"
        )
        return True

    async def _run(
        self,
        job_key: str,
        delays: tuple[float, ...],
        render_factory: Callable[[], Awaitable[str | None]],
        on_image: Callable[[str], Awaitable[None]],
    ) -> None:
        """按间隔依次重试渲染，成功即补发并结束。

        Args:
            job_key: 任务唯一键。
            delays: 各次重试前的等待秒数。
            render_factory: 重新渲染协程。
            on_image: 补发回调。

        Raises:
            asyncio.CancelledError: 插件停止时任务被取消，不再继续补渲染。
        """
        total = len(delays)
        for attempt, delay in enumerate(delays, 1):
            await asyncio.sleep(delay)
            try:
                image_path = await render_factory()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(f"[T2I] 补渲染第 {attempt}/{total} 次异常: {exc}")
                continue

            if not image_path:
                logger.info(
                    f"[T2I] 补渲染第 {attempt}/{total} 次仍未成功，继续等待下一轮"
                )
                continue

            try:
                await on_image(image_path)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.error(f"[T2I] 补渲染成功但补发失败: {exc}")
                return

            logger.info(f"[T2I] 补渲染成功并已补发图片: {job_key}")
            return

        logger.warning(f"[T2I] 补渲染全部失败，放弃补发: {job_key}")

    async def close(self) -> None:
        """取消所有排队任务并释放资源。"""
        self._closed = True
        tasks = list(self._tasks.values())
        self._tasks.clear()
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
