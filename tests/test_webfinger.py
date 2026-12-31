import pytest
from respx import MockRouter

from app import webfinger

_HOST_META = """<?xml version="1.0"?>{doctype}
<XRD xmlns="http://docs.oasis-open.org/ns/xri/xrd-1.0">
  <Link rel="lrdd" template="https://example.com/wf?resource={{uri}}{entity}"/>
</XRD>"""


async def _resolve(respx_mock: MockRouter, body: str) -> str | None:
    for proto in ("http", "https"):
        respx_mock.get(f"{proto}://example.com/.well-known/host-meta").respond(
            200, text=body
        )
    return await webfinger.get_webfinger_via_host_meta("example.com")


@pytest.mark.asyncio
async def test_host_meta__returns_lrdd_template(respx_mock: MockRouter) -> None:
    body = _HOST_META.format(doctype="", entity="")
    assert await _resolve(respx_mock, body) == "https://example.com/wf?resource={uri}"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        _HOST_META.format(doctype='<!DOCTYPE x [<!ENTITY a "b">]>', entity="&a;"),
        "<html><p>not xml",
    ],
    ids=["entity-declaration", "malformed"],
)
async def test_host_meta__rejects_unsafe_or_invalid_xml(
    respx_mock: MockRouter, body: str
) -> None:
    assert await _resolve(respx_mock, body) is None
