import httpx
import pytest
import respx
from fastapi import HTTPException

from activitypub import activitypub as ap
from app.main import _remote_interaction_url


def test_remote_interaction_url_substitutes_literally() -> None:
    assert (
        _remote_interaction_url(
            "https://remote.example/authorize_interaction?uri={uri}",
            "https://me.example/o/1",
        )
        == "https://remote.example/authorize_interaction"
        "?uri=https%3A%2F%2Fme.example%2Fo%2F1"
    )


@pytest.mark.parametrize(
    "template",
    [
        "https://remote.example/?uri={uri:>999999999}",  # format-spec DoS
        "https://remote.example/?uri={uri.__class__}",
        "javascript:alert(1)//{uri}",
        "https://remote.example/" + "a" * 3000 + "{uri}",
    ],
)
def test_remote_interaction_url_rejects_hostile_templates(template: str) -> None:
    with pytest.raises(HTTPException):
        _remote_interaction_url(template, "https://me.example/o/1")


@pytest.mark.asyncio
async def test_parse_collection_stops_on_endless_empty_pages(
    respx_mock: respx.MockRouter,
) -> None:
    base = "https://remote.example/c"

    def page(request: httpx.Request) -> httpx.Response:
        n = int(request.url.params.get("page", "0"))
        return httpx.Response(
            200,
            json={
                "id": f"{base}?page={n}",
                "type": "OrderedCollectionPage",
                "orderedItems": [],
                "next": f"{base}?page={n + 1}",
            },
        )

    route = respx_mock.get(url__startswith=base + "?page=").mock(side_effect=page)
    respx_mock.get(base).mock(
        return_value=httpx.Response(
            200,
            json={"id": base, "type": "OrderedCollection", "first": f"{base}?page=0"},
        )
    )

    assert await ap.parse_collection(base, limit=20) == []
    assert route.call_count <= 10
