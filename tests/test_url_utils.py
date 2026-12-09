import pytest

from app.utils import url as url_utils


@pytest.mark.parametrize(
    "ip",
    [
        "127.0.0.1",
        "10.0.0.1",
        "192.168.1.1",
        "100.64.0.1",  # CGNAT: not `is_private`, but not global either
        "169.254.169.254",
        "0.0.0.0",
        "224.0.0.1",
        "::1",
        "fd00::1",
        "fe80::1",
        "::ffff:127.0.0.1",  # IPv4-mapped
        "::ffff:10.0.0.1",
        "not-an-ip",
    ],
)
def test_is_ip_allowed__rejects(ip: str) -> None:
    assert url_utils.is_ip_allowed(ip) is False


@pytest.mark.parametrize("ip", ["93.184.216.34", "2606:2800:220:1:248:1893:25c8:1946"])
def test_is_ip_allowed__accepts_global_addresses(ip: str) -> None:
    assert url_utils.is_ip_allowed(ip) is True


def test_is_url_valid__rejects_if_any_resolved_address_is_internal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # tests.toml runs in debug mode, which disables the guard
    monkeypatch.setattr(url_utils, "DEBUG", False)
    monkeypatch.setattr(
        url_utils, "_resolve", lambda host, port: ("93.184.216.34", "10.0.0.1")
    )
    assert url_utils.is_url_valid("https://mixed.example/") is False

    monkeypatch.setattr(url_utils, "_resolve", lambda host, port: ("93.184.216.34",))
    assert url_utils.is_url_valid("https://public.example/") is True


@pytest.mark.parametrize(
    "url,expected",
    [
        (url_utils.BASE_URL, True),
        (url_utils.BASE_URL + "/o/123", True),
        (url_utils.BASE_URL + ".attacker.net/o/123", False),
        (url_utils.BASE_URL + "evil.example/o/123", False),
        ("https://remote.example/o/123", False),
    ],
)
def test_is_local_url(url: str, expected: bool) -> None:
    assert url_utils.is_local_url(url) is expected
