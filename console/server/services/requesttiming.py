"""Record the first nonempty wire chunk without pre-reading or buffering the body."""
from __future__ import annotations

from time import time as _now
from contextlib import contextmanager
from contextvars import ContextVar

import httpx

_active = ContextVar('measure_inference_body', default=False)
_TIMESTAMP = 'wb_first_body_at'


@contextmanager
def measure():
    token = _active.set(True)
    try:
        yield
    finally:
        _active.reset(token)


class _TimedStream(httpx.AsyncByteStream):
    def __init__(self, stream, extensions):
        self._stream = stream
        self._extensions = extensions

    async def __aiter__(self):
        async for chunk in self._stream:
            if chunk and _TIMESTAMP not in self._extensions:
                self._extensions[_TIMESTAMP] = _now()
            yield chunk

    async def aclose(self):
        await self._stream.aclose()


async def response_hook(response: httpx.Response) -> None:
    # httpx 在读取响应体前调用钩子，涵盖一次性 post() 和 stream=True。
    # 只在本次推理调用栈生效。每次尝试和并发请求的时间戳各自随响应传递。
    if _active.get() and not response.is_stream_consumed and isinstance(response.stream, httpx.AsyncByteStream):
        response.stream = _TimedStream(response.stream, response.extensions)


def first_byte_ms(response, started: float) -> int | None:
    extensions = getattr(response, 'extensions', None)
    stamp = extensions.get(_TIMESTAMP) if isinstance(extensions, dict) else None
    if not isinstance(stamp, (int, float)) or stamp < started:
        return None
    return int((stamp - started) * 1000)
