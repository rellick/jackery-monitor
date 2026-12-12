"""
Shared per-event-loop httpx.AsyncClient connection pool.

Reuses persistent HTTP/1.1 keep-alive connection pools across requests instead of
opening a cold TCP + TLS socket on every cloud or LAN API call.

Test safety: if a unit test monkeypatches `httpx.AsyncClient` on a caller's
imported `httpx` module (so `httpx_mod.AsyncClient is not _ORIG_ASYNC_CLIENT`),
`shared_async_client` falls back to `async with httpx_mod.AsyncClient(...)`
directly so mocked clients work without modification.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import threading
from typing import AsyncIterator

import httpx

_ORIG_ASYNC_CLIENT = httpx.AsyncClient
_POOL: dict[tuple[str, int, float, bool, bool], httpx.AsyncClient] = {}
_POOL_LOCK = threading.Lock()


@asynccontextmanager
async def shared_async_client(
    *,
    scope: str = "default",
    timeout: float = 15.0,
    follow_redirects: bool = False,
    verify: bool = True,
    httpx_mod=httpx,
) -> AsyncIterator[httpx.AsyncClient]:
    """Yield a pooled httpx.AsyncClient for the active asyncio event loop."""
    if getattr(httpx_mod, "AsyncClient", None) is not _ORIG_ASYNC_CLIENT:
        async with httpx_mod.AsyncClient(
            timeout=timeout,
            follow_redirects=follow_redirects,
            verify=verify,
        ) as client:
            yield client
        return

    loop = asyncio.get_running_loop()
    key = (scope, id(loop), float(timeout), bool(follow_redirects), bool(verify))
    with _POOL_LOCK:
        client = _POOL.get(key)
        if client is None or client.is_closed:
            client = _ORIG_ASYNC_CLIENT(
                timeout=timeout,
                follow_redirects=follow_redirects,
                verify=verify,
                limits=httpx.Limits(
                    max_keepalive_connections=20,
                    max_connections=40,
                    keepalive_expiry=60.0,
                ),
            )
            _POOL[key] = client
    yield client
