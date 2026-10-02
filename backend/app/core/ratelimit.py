"""In-process sliding-window rate limiter guarding the auth endpoints.

Keyed by client IP taken from the RIGHTMOST X-Forwarded-For entry: every hop
of our proxy chain (nginx, optionally caddy in front) appends the address it
received the request from, so the rightmost entry was added by our own edge
and cannot be spoofed by the client — leading entries can be. Direct
no-proxy requests fall back to request.client.host. With an extra proxy
layer in front of nginx the key degrades to the proxy's IP, i.e. several
users share one bucket — over-strict, never under-strict, which is the safe
direction for a brute-force guard.

Single-process by design (the cloud compose pins uvicorn to 1 worker). With
more workers each process keeps its own window and the effective limit
multiplies by the worker count — acceptable for a single-household app.
"""

import time
from collections import defaultdict, deque

from fastapi import HTTPException, Request, status


class SlidingWindowLimiter:
    def __init__(self, max_requests: int, window_seconds: float = 60.0) -> None:
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self._hits: dict[str, deque[float]] = defaultdict(deque)

    def check(self, key: str) -> None:
        """Record one hit for `key`; raise 429 when the window is full."""
        now = time.monotonic()
        window = self._hits[key]
        while window and now - window[0] >= self.window_seconds:
            window.popleft()
        if len(window) >= self.max_requests:
            retry_after = int(self.window_seconds - (now - window[0])) + 1
            raise HTTPException(
                status.HTTP_429_TOO_MANY_REQUESTS,
                "尝试过于频繁，请稍后再试",
                headers={"Retry-After": str(retry_after)},
            )
        window.append(now)

    def clear(self) -> None:
        """Forget all recorded hits (used by tests to isolate windows)."""
        self._hits.clear()


def client_ip(request: Request) -> str:
    xff = request.headers.get("x-forwarded-for", "")
    if xff:
        return xff.split(",")[-1].strip()
    return request.client.host if request.client else "unknown"
