import asyncio
import functools
import ipaddress
import socket
from urllib.parse import urlparse

from loguru import logger

from app.config import BASE_URL
from app.config import BLOCKED_SERVERS
from app.config import DEBUG


def is_local_url(url: str) -> bool:
    """True for this instance's own URLs. A bare prefix check would also accept
    look-alike hosts such as `https://example.com.attacker.net/`."""
    return url == BASE_URL or url.startswith(BASE_URL + "/")


def make_abs(url: str | None, parent: str) -> str | None:
    if url is None:
        return None

    if url.startswith("http"):
        return url

    return (
        urlparse(parent)._replace(path=url, params="", query="", fragment="").geturl()
    )


def must_make_abs(url: str | None, parent: str) -> str:
    abs_url = make_abs(url, parent)
    if not abs_url:
        raise ValueError("missing URL")
    return abs_url


class InvalidURLError(Exception):
    pass


def is_ip_allowed(ip: str) -> bool:
    """Only globally routable unicast addresses may be fetched. `is_global`
    (unlike `is_private`) also rejects CGNAT (100.64.0.0/10), link-local,
    loopback, reserved and unspecified ranges; IPv4-mapped IPv6 addresses are
    judged as the IPv4 address they wrap."""
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
        addr = addr.ipv4_mapped
    return addr.is_global and not addr.is_multicast


@functools.lru_cache(maxsize=256)
def _resolve(hostname: str, port: int) -> tuple[str, ...]:
    """Every address `hostname` resolves to (not just the first one)."""
    try:
        return (str(ipaddress.ip_address(hostname)),)
    except ValueError:
        pass

    try:
        infos = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    except socket.gaierror:
        logger.exception(f"failed to lookup addr info for {hostname}")
        raise

    ips = tuple(dict.fromkeys(str(info[4][0]) for info in infos))
    logger.debug(f"DNS lookup: {hostname} -> {ips}")
    return ips


async def resolve_allowed(host: str, port: int) -> list[str]:
    """Resolve `host` right now (uncached) and return its addresses, raising
    `InvalidURLError` if *any* of them is not allowed. The HTTP clients connect
    to the returned addresses rather than letting the OS resolve the name a
    second time, which closes the DNS-rebinding window between the URL check
    and the connection."""
    # XXX same debug-mode bypass as is_url_valid(), for local federation tests
    if DEBUG:  # pragma: no cover
        return [host]

    try:
        ips = [str(ipaddress.ip_address(host))]
    except ValueError:
        infos = await asyncio.get_running_loop().getaddrinfo(
            host, port, type=socket.SOCK_STREAM
        )
        ips = list(dict.fromkeys(str(info[4][0]) for info in infos))

    if not ips or not all(is_ip_allowed(ip) for ip in ips):
        logger.info(f"rejecting connection to {host} -> {ips}")
        raise InvalidURLError(f'"{host}" resolves to a disallowed address')
    return ips


def is_url_valid(url: str) -> bool:
    """Implements basic SSRF protection."""
    parsed = urlparse(url)
    if parsed.scheme not in ["http", "https"]:
        return False

    # XXX in debug mode, we want to allow requests to localhost to test the
    # federation with local instances
    if DEBUG:  # pragma: no cover
        return True

    if not parsed.hostname or parsed.hostname.lower() in ["localhost"]:
        return False

    if is_hostname_blocked(parsed.hostname):
        logger.warning(f"{parsed.hostname} is blocked")
        return False

    if parsed.hostname.endswith(".onion"):
        logger.warning(f"{url} is an onion service")
        return False

    ips = _resolve(
        parsed.hostname, parsed.port or (80 if parsed.scheme == "http" else 443)
    )
    logger.debug(f"{ips=}")

    if not ips or not all(is_ip_allowed(ip) for ip in ips):
        logger.info(f"rejecting private URL {url} -> {ips}")
        return False

    return True


@functools.lru_cache(maxsize=512)
def check_url(url: str) -> None:
    logger.debug(f"check_url {url=}")
    if not is_url_valid(url):
        raise InvalidURLError(f'"{url}" is invalid')

    return None


async def check_url_async(url: str) -> None:
    """Offload `check_url` to a worker thread so a DNS cache miss against a slow
    or unreachable host doesn't stall the whole event loop (`numprocs = 1`).
    `functools.lru_cache`'s C implementation is thread-safe, so the offload is
    sound even though most calls just hit the cache."""
    await asyncio.to_thread(check_url, url)


async def is_url_valid_async(url: str) -> bool:
    return await asyncio.to_thread(is_url_valid, url)


@functools.lru_cache(maxsize=256)
def is_hostname_blocked(hostname: str) -> bool:
    for blocked_hostname in BLOCKED_SERVERS:
        if hostname == blocked_hostname or hostname.endswith(f".{blocked_hostname}"):
            return True
    return False
