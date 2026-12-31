"""Shared httpx clients, reused across requests instead of one-per-call.

A fresh ``httpx.AsyncClient()`` per call means a fresh connection pool, so no
TCP/TLS connection ever survives long enough to be reused. Clients are cached
per running event loop rather than as a single module-level instance: an httpx
connection pool is bound to the loop it was created on, and pytest-asyncio
gives each test its own loop, so a single shared instance would break (or
silently stop pooling) across tests.

The registries are weak-keyed so a finished loop (and with it its client and
pool) can be collected instead of pinned for the life of the process —
``aclose_all()`` only runs at app/worker shutdown, which never fires under
pytest.

All of this is tunable from ``data/profile.toml`` (see "Outgoing HTTP
connections" in the user guide); the defaults below are what the app does when
none of those settings are present.
"""

import asyncio
import weakref
from collections.abc import Iterable
from typing import Any

import httpcore
import httpx
from httpcore._backends.base import SOCKET_OPTION

from app.config import HTTP_CLIENT_HTTP2
from app.config import HTTP_CLIENT_MAX_CONNECTIONS
from app.config import HTTP_CLIENT_MAX_KEEPALIVE_CONNECTIONS
from app.config import HTTP_CLIENT_POOLING
from app.utils.url import check_url_async
from app.utils.url import resolve_allowed

# With pooling disabled, no connection is held open past the response that used
# it, which is the one-connection-per-request behaviour from before these
# clients were shared. HTTP/2 goes with it rather than being left on: running
# several requests over a single multiplexed connection is connection sharing
# too, so honouring `http_client_pooling = false` means dropping back to
# HTTP/1.1. The *client* stays shared either way — it is the connection reuse
# that the setting turns off, not the object caching.
_HTTP2 = HTTP_CLIENT_HTTP2 and HTTP_CLIENT_POOLING

# ALPN-negotiated with automatic HTTP/1.1 fallback, so enabling this is safe
# against servers that don't speak it. Only worth doing now that connections
# are actually reused — the `http2` extra was inert before.
_LIMITS = httpx.Limits(
    max_keepalive_connections=(
        HTTP_CLIENT_MAX_KEEPALIVE_CONNECTIONS if HTTP_CLIENT_POOLING else 0
    ),
    max_connections=HTTP_CLIENT_MAX_CONNECTIONS,
)

_clients: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, httpx.AsyncClient]" = (
    weakref.WeakKeyDictionary()
)
_proxy_clients: (
    "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, httpx.AsyncClient]"
) = weakref.WeakKeyDictionary()


class _GuardedBackend(httpcore.AnyIOBackend):
    """Connects to the addresses `resolve_allowed()` just validated instead of
    letting the OS resolve the hostname again. The URL hook below runs before
    the connection exists, so on its own a name that flips from a public to an
    internal address in between (DNS rebinding), or that returns both, would
    get through. TLS still verifies the certificate against the hostname:
    httpcore passes it to `start_tls` separately from the address."""

    async def connect_tcp(  # type: ignore[override]
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[SOCKET_OPTION] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        last_exc: Exception | None = None
        for ip in await resolve_allowed(host, port):
            try:
                return await super().connect_tcp(
                    ip,
                    port,
                    timeout=timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except httpcore.ConnectError as exc:
                last_exc = exc
        if last_exc is None:  # no address to try; not an assert, `-O` strips those
            raise httpcore.ConnectError(f"No address to connect to for {host}")
        raise last_exc


class _GuardedTransport(httpx.AsyncHTTPTransport):
    """`AsyncHTTPTransport` whose connection pool uses `_GuardedBackend`
    (httpx has no public hook for it). Passing an explicit transport also means
    httpx no longer mounts `HTTP(S)_PROXY` environment proxies for these
    clients: a proxy would resolve the target itself, bypassing the address
    check."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        pool = self._pool
        # Fail loudly, not open, if a httpcore/httpx upgrade changes this.
        if not isinstance(pool, httpcore.AsyncConnectionPool):
            raise RuntimeError(f"Unexpected httpx connection pool: {type(pool)!r}")
        pool._network_backend = _GuardedBackend()


async def _check_request_url(request: httpx.Request) -> None:
    """Request hook: httpx runs it before the first request *and* before every
    redirect hop, so a `Location:` pointing at an internal address is refused
    (`InvalidURLError`) even for callers using ``follow_redirects=True``."""
    await check_url_async(str(request.url))


def get_client() -> httpx.AsyncClient:
    """Shared client for AP fetch/post, webfinger, OG/microformats scraping,
    and webmentions. Every request and every redirect hop is checked against
    the SSRF guard (``check_url``). Per-call kwargs (``follow_redirects``,
    ``auth``, ``timeout``) are left to the caller."""
    loop = asyncio.get_running_loop()
    client = _clients.get(loop)
    if client is None or client.is_closed:
        client = httpx.AsyncClient(
            # `limits`/`http2` have to be set on the transport, not the client:
            # httpx returns an explicitly-passed `transport` as-is and drops
            # the client-level values on the floor.
            transport=_GuardedTransport(limits=_LIMITS, http2=_HTTP2),
            event_hooks={"request": [_check_request_url]},
        )
        _clients[loop] = client
    return client


def get_proxy_client() -> httpx.AsyncClient:
    """Shared client for the media proxy. ``follow_redirects=False`` is a
    security requirement, not a performance knob: main.py's ``_proxy_get``
    re-validates every redirect hop against the SSRF guard (``check_url``)
    itself, so httpx must never follow one on its own."""
    loop = asyncio.get_running_loop()
    client = _proxy_clients.get(loop)
    if client is None or client.is_closed:
        client = httpx.AsyncClient(
            follow_redirects=False,
            timeout=httpx.Timeout(timeout=10.0),
            # `limits`/`http2` have to be set on the transport, not the client:
            # httpx returns an explicitly-passed `transport` as-is and drops
            # the client-level values on the floor.
            transport=_GuardedTransport(retries=1, limits=_LIMITS, http2=_HTTP2),
        )
        _proxy_clients[loop] = client
    return client


async def aclose_all() -> None:
    for registry in (_clients, _proxy_clients):
        for client in list(registry.values()):
            # A client bound to an already-closed loop can't be awaited; it has
            # nothing left to release anyway, so don't let it abort shutdown.
            try:
                await client.aclose()
            except Exception:  # noqa: BLE001  # nosec B110
                pass
        registry.clear()


class ResponseTooLarge(httpx.HTTPError):
    """A remote response body went over the caller's byte limit."""


# Headers that describe the wire encoding of a body we have already decoded.
_WIRE_HEADERS = {"content-encoding", "content-length", "transfer-encoding"}


async def read_bounded(
    resp: httpx.Response, max_bytes: int, truncate: bool = False
) -> bytes:
    """Read a streamed response, counting *decoded* bytes so a small gzip bomb
    is stopped too. Over the limit: raise, or keep the first `max_bytes`."""
    declared = resp.headers.get("content-length", "")
    if not truncate and declared.isdigit() and int(declared) > max_bytes:
        raise ResponseTooLarge(f"{resp.url} declares {declared} bytes")
    body = bytearray()
    async for chunk in resp.aiter_bytes():
        body += chunk
        if len(body) > max_bytes:
            if not truncate:
                raise ResponseTooLarge(f"{resp.url} is over {max_bytes} bytes")
            del body[max_bytes:]
            break
    return bytes(body)


async def request_bounded(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    max_bytes: int,
    truncate: bool = False,
    total_timeout: float = 60.0,
    **kwargs: Any,
) -> httpx.Response:
    """`client.request()` with a cap on the body size and on the total time
    (httpx timeouts are per read, so a slow trickle never trips them).

    Returns a fully read response usable like a normal one (`.json()`,
    `.text`, `raise_for_status()`)."""
    try:
        async with asyncio.timeout(total_timeout):
            async with client.stream(method, url, **kwargs) as resp:
                body = await read_bounded(resp, max_bytes, truncate)
    except TimeoutError as exc:
        raise httpx.ReadTimeout(f"{url} took over {total_timeout}s") from exc

    buffered = httpx.Response(
        resp.status_code,
        headers=[
            (k, v) for k, v in resp.headers.multi_items() if k not in _WIRE_HEADERS
        ],
        content=body,
        request=resp.request,
    )
    buffered.history = resp.history
    return buffered
