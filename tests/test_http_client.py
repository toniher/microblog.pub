import importlib
from typing import Any
from typing import Iterator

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
        "_getaddrinfo",
        lambda host, port: (
            "127.0.0.1" if host == "internal.example" else "93.184.216.34"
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
