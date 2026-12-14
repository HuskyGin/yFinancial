"""Allow deadline-bound async stages to stop waiting for synchronous work."""

import asyncio
from concurrent.futures import Future
from threading import Thread
from typing import Callable, TypeVar

_Result = TypeVar("_Result")


async def run_sync(call: Callable[[], _Result]) -> _Result:
    result: Future[_Result] = Future()
    result.set_running_or_notify_cancel()

    def run() -> None:
        try:
            result.set_result(call())
        except BaseException as exc:
            result.set_exception(exc)

    # asyncio.run waits for its default executor on shutdown. A daemon can
    # finish independently if a synchronous provider outlives the caller.
    Thread(target=run, daemon=True).start()
    return await asyncio.wrap_future(result)
