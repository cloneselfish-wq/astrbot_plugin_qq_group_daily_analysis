"""延时补渲染调度器的单元测试。"""

from __future__ import annotations

import asyncio

from src.infrastructure.reporting.deferred_render import (
    DEFAULT_RETRY_DELAYS,
    DeferredRenderScheduler,
    parse_retry_delays,
)


def test_parse_delays_from_config_string() -> None:
    """逗号分隔的配置串应解析为秒数列表。"""
    assert parse_retry_delays("180,300") == [180.0, 300.0]
    assert parse_retry_delays(" 60 , 120 ") == [60.0, 120.0]
    assert parse_retry_delays("90") == [90.0]


def test_parse_delays_falls_back_on_garbage() -> None:
    """非法或空值应回退到默认间隔。"""
    assert parse_retry_delays("") == list(DEFAULT_RETRY_DELAYS)
    assert parse_retry_delays(None) == list(DEFAULT_RETRY_DELAYS)
    assert parse_retry_delays("abc") == list(DEFAULT_RETRY_DELAYS)
    assert parse_retry_delays("0,-5") == list(DEFAULT_RETRY_DELAYS)


def test_parse_delays_clamps_count_and_value() -> None:
    """最多取 4 项，单项不超过 1800 秒。"""
    assert parse_retry_delays("10,20,30,40,50,60") == [10.0, 20.0, 30.0, 40.0]
    assert parse_retry_delays("9999") == [1800.0]


def test_scheduler_delivers_image_on_first_success() -> None:
    """首轮重试成功即补发并结束。"""
    calls: list[str] = []

    async def render() -> str | None:
        return "/tmp/report.png"

    async def on_image(path: str) -> None:
        calls.append(path)

    async def run() -> None:
        scheduler = DeferredRenderScheduler()
        assert scheduler.schedule(
            job_key="job-1",
            delays=[0.01],
            render_factory=render,
            on_image=on_image,
        )
        for _ in range(50):
            if calls:
                break
            await asyncio.sleep(0.01)
        await scheduler.close()

    asyncio.run(run())
    assert calls == ["/tmp/report.png"]


def test_scheduler_retries_until_success() -> None:
    """前几轮失败应继续等待，直到某一轮成功。"""
    attempts: list[int] = []
    delivered: list[str] = []

    async def render() -> str | None:
        attempts.append(1)
        if len(attempts) < 3:
            return None
        return "/tmp/late.png"

    async def on_image(path: str) -> None:
        delivered.append(path)

    async def run() -> None:
        scheduler = DeferredRenderScheduler()
        scheduler.schedule(
            job_key="job-2",
            delays=[0.01, 0.01, 0.01],
            render_factory=render,
            on_image=on_image,
        )
        for _ in range(80):
            if delivered or len(attempts) >= 3:
                break
            await asyncio.sleep(0.01)
        await scheduler.close()

    asyncio.run(run())
    assert len(attempts) == 3
    assert delivered == ["/tmp/late.png"]


def test_scheduler_survives_render_exception() -> None:
    """渲染协程抛异常应视为一次失败，不中断后续尝试。"""
    attempts: list[int] = []
    delivered: list[str] = []

    async def render() -> str | None:
        attempts.append(1)
        if len(attempts) == 1:
            raise RuntimeError("All endpoints failed: HTTP 503")
        return "/tmp/after-error.png"

    async def on_image(path: str) -> None:
        delivered.append(path)

    async def run() -> None:
        scheduler = DeferredRenderScheduler()
        scheduler.schedule(
            job_key="job-3",
            delays=[0.01, 0.01],
            render_factory=render,
            on_image=on_image,
        )
        for _ in range(80):
            if delivered:
                break
            await asyncio.sleep(0.01)
        await scheduler.close()

    asyncio.run(run())
    assert len(attempts) == 2
    assert delivered == ["/tmp/after-error.png"]


def test_scheduler_gives_up_silently_when_all_attempts_fail() -> None:
    """全部失败时不补发、不抛异常。"""

    async def render() -> str | None:
        return None

    async def on_image(_path: str) -> None:  # pragma: no cover - 不应被调用
        raise AssertionError("全部失败时不应补发图片")

    async def run() -> int:
        scheduler = DeferredRenderScheduler()
        scheduler.schedule(
            job_key="job-4",
            delays=[0.01, 0.01],
            render_factory=render,
            on_image=on_image,
        )
        for _ in range(60):
            if scheduler.pending_count == 0:
                break
            await asyncio.sleep(0.01)
        await scheduler.close()
        return scheduler.pending_count

    assert asyncio.run(run()) == 0


def test_scheduler_deduplicates_same_job_key() -> None:
    """同一任务键在运行期间不应重复登记。"""

    async def render() -> str | None:
        return None

    async def on_image(_path: str) -> None:  # pragma: no cover
        return None

    async def run() -> tuple[bool, bool, int]:
        scheduler = DeferredRenderScheduler()
        first = scheduler.schedule(
            job_key="dup",
            delays=[0.05],
            render_factory=render,
            on_image=on_image,
        )
        second = scheduler.schedule(
            job_key="dup",
            delays=[0.05],
            render_factory=render,
            on_image=on_image,
        )
        pending = scheduler.pending_count
        await scheduler.close()
        return first, second, pending

    first, second, pending = asyncio.run(run())
    assert first is True
    assert second is False
    assert pending == 1


def test_scheduler_close_cancels_pending_tasks() -> None:
    """关闭调度器应取消所有排队任务。"""
    attempts: list[int] = []

    async def render() -> str | None:
        attempts.append(1)
        return "/tmp/should-not-happen.png"

    async def on_image(_path: str) -> None:  # pragma: no cover
        raise AssertionError("任务已被取消，不应补发")

    async def run() -> int:
        scheduler = DeferredRenderScheduler()
        scheduler.schedule(
            job_key="job-close",
            delays=[5.0],
            render_factory=render,
            on_image=on_image,
        )
        await scheduler.close()
        await asyncio.sleep(0.05)
        return scheduler.pending_count

    assert asyncio.run(run()) == 0
    assert attempts == []


def test_scheduler_rejects_empty_delays() -> None:
    """没有配置任何间隔时不登记任务。"""

    async def render() -> str | None:  # pragma: no cover
        return None

    async def on_image(_path: str) -> None:  # pragma: no cover
        return None

    scheduler = DeferredRenderScheduler()
    assert (
        scheduler.schedule(
            job_key="no-delay",
            delays=[],
            render_factory=render,
            on_image=on_image,
        )
        is False
    )
