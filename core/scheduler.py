"""Простой async-планировщик periodic-задач без логики предметной области."""
from __future__ import annotations

import asyncio
import logging
import math
from pathlib import Path
from traceback import extract_tb

from core.logsafe import redact
from dataclasses import dataclass
from typing import Awaitable, Callable

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class ScheduledJob:
    name: str
    interval_seconds: float
    callback: Callable[[], Awaitable[None]]
    run_immediately: bool = False


class PeriodicScheduler:
    def __init__(self):
        self._jobs: dict[str, ScheduledJob] = {}
        self._tasks: list[asyncio.Task] = []
        self._stopping = asyncio.Event()

    def add(self, name: str, interval_seconds: float, callback: Callable[[], Awaitable[None]],
            *, run_immediately: bool = False) -> None:
        if not name or name in self._jobs:
            raise ValueError("Имя задачи пустое или уже зарегистрировано.")
        interval = float(interval_seconds)
        if not math.isfinite(interval) or interval <= 0:
            raise ValueError("Интервал должен быть конечным числом больше нуля.")
        self._jobs[name] = ScheduledJob(name, interval, callback, run_immediately)

    async def _run(self, job: ScheduledJob) -> None:
        if not job.run_immediately:
            try:
                await asyncio.wait_for(self._stopping.wait(), timeout=job.interval_seconds)
                return  # выключение во время начальной задержки не должно ждать полный interval
            except TimeoutError:
                pass
        while not self._stopping.is_set():
            try:
                await job.callback()
            except asyncio.CancelledError:
                raise
            except Exception as error:  # noqa: BLE001 — остальные job не должны останавливаться
                # Не выводим locals и repr объектов: там могут быть пользовательские данные.
                # Имя файла/строка/функция + безопасный текст достаточно, чтобы найти причину.
                detail = getattr(error, "code", None) or type(error).__name__
                message = redact(str(error).strip())[:240]
                frames = extract_tb(error.__traceback__)[-4:]
                location = " -> ".join(
                    f"{Path(frame.filename).name}:{frame.lineno}:{frame.name}"
                    for frame in frames
                )
                if message and message != detail:
                    detail = f"{detail}: {message}"
                if location:
                    log.error("scheduler job %s: %s [at %s]", job.name, detail, location)
                else:
                    log.error("scheduler job %s: %s", job.name, detail)
            try:
                await asyncio.wait_for(self._stopping.wait(), timeout=job.interval_seconds)
            except TimeoutError:
                pass

    def start(self) -> None:
        if self._tasks:
            return
        self._stopping.clear()
        self._tasks = [asyncio.create_task(self._run(job), name=f"scheduler:{job.name}")
                       for job in self._jobs.values()]

    async def stop(self, grace_seconds: float = 30.0) -> None:
        """Останавливает новые циклы, давая активным операциям закончиться.

        По истечении grace_seconds оставшиеся задачи отменяются: это ограничивает
        время завершения процесса, но снижает риск оборвать торговую мутацию посередине.
        Незавершённые доменные операции остаются в своих persisted state для сверки при старте.
        """
        self._stopping.set()
        tasks, self._tasks = self._tasks, []
        if not tasks:
            return
        grace_value = float(grace_seconds)
        grace = max(0.0, grace_value) if math.isfinite(grace_value) else 0.0
        _done, pending = await asyncio.wait(tasks, timeout=grace)
        for task in pending:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def wait(self) -> None:
        if self._tasks:
            await asyncio.gather(*self._tasks)
