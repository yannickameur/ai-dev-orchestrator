"""Run blocking network probes without delaying event-loop shutdown."""

import asyncio
from collections.abc import Callable
from concurrent.futures import Future
from threading import Thread


async def run_blocking_probe[T](probe: Callable[[], T]) -> T:
    result: Future[T] = Future()

    def run() -> None:
        if not result.set_running_or_notify_cancel():
            return
        try:
            value = probe()
        except Exception as exc:
            result.set_exception(exc)
        else:
            result.set_result(value)

    # asyncio.to_thread makes asyncio.run() wait for the probe on shutdown.
    Thread(target=run, daemon=True).start()
    return await asyncio.wrap_future(result)
