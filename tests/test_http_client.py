import asyncio
import importlib
from typing import Any
from typing import Iterator

import httpcore
import httpx
import pytest
from respx import MockRouter

from app import config
from app import http_client
from app.utils import url as url_utils


@pytest.fixture
def reloaded_http_client(monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    """Reload `app.http_client` so it picks up patched config values.

    The module reads its settings once at import time, like the rest of the app
    does with `profile.toml`, so exercising them means re-importing it. The
    teardown reload restores the defaults for every other test.
    """

    def _reload(**overrides: Any) -> Any:
        for name, value in overrides.items():
            monkeypatch.setattr(config, name, value)
        return importlib.reload(http_client)

    yield _reload

    monkeypatch.undo()
    importlib.reload(http_client)


def test_http_client__pooling_enabled_by_default() -> None:
    # Absent from data/tests.toml, so this is what an unconfigured instance gets
    assert http_client._HTTP2 is True
    assert http_client._LIMITS.max_keepalive_connections == 20
    assert http_client._LIMITS.max_connections == 100


def test_http_client__pooling_can_be_disabled(reloaded_http_client: Any) -> None:
    mod = reloaded_http_client(HTTP_CLIENT_POOLING=False)

    # No connection outlives the response that used it, and HTTP/2 goes with it
    assert mod._LIMITS.max_keepalive_connections == 0
    assert mod._HTTP2 is False


def test_http_client__http2_can_be_disabled_while_pooling(
    reloaded_http_client: Any,
) -> None:
    mod = reloaded_http_client(HTTP_CLIENT_HTTP2=False)

    assert mod._HTTP2 is False
    assert mod._LIMITS.max_keepalive_connections == 20


def test_http_client__limits_are_configurable(reloaded_http_client: Any) -> None:
    mod = reloaded_http_client(
        HTTP_CLIENT_MAX_CONNECTIONS=5,
        HTTP_CLIENT_MAX_KEEPALIVE_CONNECTIONS=2,
    )

    assert mod._LIMITS.max_connections == 5
    assert mod._LIMITS.max_keepalive_connections == 2


@pytest.fixture
def ssrf_guard_on(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    # tests.toml runs in debug mode, which disables the SSRF guard
    monkeypatch.setattr(url_utils, "DEBUG", False)
    monkeypatch.setattr(
        url_utils,
        "_resolve",
        lambda host, port: (
            ("127.0.0.1",) if host == "internal.example" else ("93.184.216.34",)
        ),
    )
    url_utils.check_url.cache_clear()
    yield
    url_utils.check_url.cache_clear()


@pytest.mark.asyncio
async def test_http_client__redirect_to_internal_address_is_refused(
    ssrf_guard_on: None, respx_mock: MockRouter
) -> None:
    respx_mock.get("https://public.example/x").mock(
        return_value=httpx.Response(
            302, headers={"Location": "http://internal.example/secret"}
        )
    )
    internal = respx_mock.get("http://internal.example/secret").mock(
        return_value=httpx.Response(200)
    )

    with pytest.raises(url_utils.InvalidURLError):
        await http_client.get_client().get(
            "https://public.example/x", follow_redirects=True
        )

    assert not internal.called


@pytest.mark.asyncio
async def test_http_client__redirect_to_public_address_is_followed(
    ssrf_guard_on: None, respx_mock: MockRouter
) -> None:
    respx_mock.get("https://public.example/x").mock(
        return_value=httpx.Response(
            302, headers={"Location": "https://other.example/y"}
        )
    )
    respx_mock.get("https://other.example/y").mock(return_value=httpx.Response(200))

    resp = await http_client.get_client().get(
        "https://public.example/x", follow_redirects=True
    )

    assert resp.status_code == 200


@pytest.mark.asyncio
async def test_http_client__clients_are_still_shared_without_pooling(
    reloaded_http_client: Any,
) -> None:
    # Disabling pooling turns off connection reuse, not the per-loop client cache
    mod = reloaded_http_client(HTTP_CLIENT_POOLING=False)

    assert mod.get_client() is mod.get_client()
    assert mod.get_proxy_client() is mod.get_proxy_client()

    await mod.aclose_all()


@pytest.mark.parametrize(
    "make_client", [http_client.get_client, http_client.get_proxy_client]
)
@pytest.mark.asyncio
async def test_http_client__connections_go_through_the_guarded_backend(
    make_client: Any,
) -> None:
    # httpx has no public hook for the network backend, so this pins the
    # private attribute we override: an httpx/httpcore upgrade that moves it
    # must fail here rather than silently drop the connect-time check.
    pool = make_client()._transport._pool
    assert isinstance(pool._network_backend, http_client._GuardedBackend)


@pytest.mark.asyncio
async def test_http_client__connect_refuses_dns_rebinding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The URL check passed (public address) but by the time we connect the
    name resolves to an internal one: nothing must be connected to."""
    monkeypatch.setattr(url_utils, "DEBUG", False)
    connected: list[str] = []

    async def _fake_connect(self: Any, host: str, *args: Any, **kwargs: Any) -> Any:
        connected.append(host)
        return object()

    monkeypatch.setattr(httpcore.AnyIOBackend, "connect_tcp", _fake_connect)

    async def _rebound(host: str, port: int, **kwargs: Any) -> Any:
        return [
            (0, 0, 0, "", ("93.184.216.34", port)),
            (0, 0, 0, "", ("10.0.0.5", port)),
        ]

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", _rebound)

    with pytest.raises(url_utils.InvalidURLError):
        await http_client._GuardedBackend().connect_tcp("rebind.example", 443)

    assert connected == []


@pytest.mark.asyncio
async def test_http_client__connect_uses_the_validated_address(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(url_utils, "DEBUG", False)
    connected: list[str] = []

    async def _fake_connect(self: Any, host: str, *args: Any, **kwargs: Any) -> Any:
        connected.append(host)
        if host == "2606:2800::1":
            raise httpcore.ConnectError("no route")
        return object()

    monkeypatch.setattr(httpcore.AnyIOBackend, "connect_tcp", _fake_connect)

    async def _two_addrs(host: str, port: int, **kwargs: Any) -> Any:
        return [
            (0, 0, 0, "", ("2606:2800::1", port)),
            (0, 0, 0, "", ("93.184.216.34", port)),
        ]

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", _two_addrs)

    await http_client._GuardedBackend().connect_tcp("public.example", 443)

    # connected by IP (never the hostname), falling back to the next address
    assert connected == ["2606:2800::1", "93.184.216.34"]


@pytest.mark.asyncio
async def test_request_bounded_returns_a_usable_response(
    respx_mock: MockRouter,
) -> None:
    import gzip

    url = "https://example.com/obj"
    respx_mock.get(url).mock(
        return_value=httpx.Response(
            200,
            content=gzip.compress(b'{"a": 1}'),
            headers={"content-encoding": "gzip", "content-type": "application/json"},
        )
    )
    resp = await http_client.request_bounded(
        http_client.get_client(), "GET", url, max_bytes=1024
    )
    resp.raise_for_status()
    assert resp.json() == {"a": 1}


@pytest.mark.asyncio
@pytest.mark.parametrize("compressed", [False, True])
async def test_request_bounded_rejects_oversized_bodies(
    respx_mock: MockRouter, compressed: bool
) -> None:
    import gzip

    url = "https://example.com/big"
    body = b"\0" * (1024 * 1024)
    respx_mock.get(url).mock(
        return_value=httpx.Response(
            200,
            content=gzip.compress(body) if compressed else body,
            headers={"content-encoding": "gzip"} if compressed else {},
        )
    )
    with pytest.raises(http_client.ResponseTooLarge):
        await http_client.request_bounded(
            http_client.get_client(), "GET", url, max_bytes=64 * 1024
        )
    resp = await http_client.request_bounded(
        http_client.get_client(), "GET", url, max_bytes=100, truncate=True
    )
    assert resp.content == b"\0" * 100


@pytest.mark.asyncio
async def test_ap_fetch_is_size_bounded(
    respx_mock: MockRouter, monkeypatch: pytest.MonkeyPatch
) -> None:
    from activitypub import activitypub as ap

    monkeypatch.setattr(ap, "_MAX_FETCH_BYTES", 1024)
    url = "https://example.com/actor"
    respx_mock.get(url).mock(
        return_value=httpx.Response(200, json={"id": url, "pad": "x" * 4096})
    )
    with pytest.raises(http_client.ResponseTooLarge):
        await ap.fetch(url, disable_httpsig=True)
