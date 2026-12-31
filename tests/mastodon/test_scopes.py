import pytest
from fastapi import APIRouter
from fastapi import Depends
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession

from app import config
from app import models
from app.indieauth import AccessTokenInfo
from app.mastodon.errors import MastodonError
from app.mastodon.errors import mastodon_error_handler
from app.mastodon.scopes import has_scope
from app.mastodon.scopes import require_scope


def _token_info(*scopes: str) -> AccessTokenInfo:
    return AccessTokenInfo(
        scopes=list(scopes), client_id="testclient", access_token="tok", exp=0
    )


@pytest.mark.parametrize(
    "granted,required,expected",
    [
        (("write:statuses",), "write:statuses", True),
        (("write",), "write:statuses", True),
        (("read",), "write:statuses", False),
        (("follow",), "write:follows", True),
        (("follow",), "write:blocks", True),
        (("follow",), "write:mutes", True),
        (("follow",), "read:blocks", True),
        (("follow",), "read:follows", True),
        (("follow",), "read:mutes", True),
        (("follow",), "write:statuses", False),
        ((), "read", False),
        (("read",), "read", True),
    ],
)
def test_has_scope(granted: tuple, required: str, expected: bool) -> None:
    assert has_scope(_token_info(*granted), required) is expected


def _build_test_app() -> FastAPI:
    router = APIRouter()

    @router.get("/needs-write-statuses")
    async def _protected(
        token_info: AccessTokenInfo = Depends(require_scope("write:statuses")),
    ) -> dict:
        return {"scopes": token_info.scopes}

    test_app = FastAPI()
    test_app.include_router(router)
    test_app.add_exception_handler(MastodonError, mastodon_error_handler)
    return test_app


def test_require_scope_rejects_missing_token(async_db_session: AsyncSession) -> None:
    with TestClient(_build_test_app()) as client:
        response = client.get("/needs-write-statuses")

    assert response.status_code == 401
    assert response.json()["error"] == "unauthorized"


@pytest.mark.asyncio
async def test_require_scope_rejects_insufficient_scope(
    async_db_session: AsyncSession,
) -> None:
    token = models.IndieAuthAccessToken(
        access_token="tok-read-only",
        refresh_token="refresh-read-only",
        expires_in=3600,
        scope="read",
    )
    async_db_session.add(token)
    await async_db_session.commit()

    with TestClient(_build_test_app()) as client:
        response = client.get(
            "/needs-write-statuses",
            headers={"Authorization": "Bearer tok-read-only"},
        )

    assert response.status_code == 403
    assert response.json()["error"] == "insufficient_scope"


@pytest.mark.asyncio
async def test_require_scope_accepts_matching_scope(
    async_db_session: AsyncSession,
) -> None:
    token = models.IndieAuthAccessToken(
        access_token="tok-write",
        refresh_token="refresh-write",
        expires_in=3600,
        scope="write",
    )
    async_db_session.add(token)
    await async_db_session.commit()

    with TestClient(_build_test_app()) as client:
        response = client.get(
            "/needs-write-statuses",
            headers={"Authorization": "Bearer tok-write"},
        )

    assert response.status_code == 200
    assert response.json() == {"scopes": ["write"]}


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["push", "read write"])
async def test_token_owner_access_follows_scopes(
    client: TestClient, async_db_session: AsyncSession, scope: str
) -> None:
    """Only tokens granted read/write act as the owner on AP and API routes."""
    from activitypub import activitypub as ap
    from activitypub import boxes
    from activitypub.ap_object import ObjectType
    from app.mastodon import ids

    _, dm = await boxes.send_create(
        async_db_session,
        ObjectType.NOTE.value,
        "secret",
        uploads=[],
        in_reply_to=None,
        visibility=ap.VisibilityEnum.DIRECT,
    )
    async_db_session.add(
        models.IndieAuthAccessToken(
            access_token="scoped-token",
            refresh_token=None,
            expires_in=3600,
            scope=scope,
        )
    )
    await async_db_session.commit()
    headers = {"Authorization": "Bearer scoped-token", "Accept": ap.AP_CONTENT_TYPE}
    allowed = scope != "push"
    dm_path = dm.ap_id.removeprefix(config.BASE_URL)

    assert (client.get("/inbox", headers=headers).status_code == 200) is allowed
    assert (client.get(dm_path, headers=headers).status_code == 200) is allowed
    status = client.get(f"/api/v1/statuses/{ids.encode_outbox_id(dm)}", headers=headers)
    assert (status.status_code == 200) is allowed
    outbox = client.get("/outbox", headers=headers).json()
    assert (dm.ap_id in str(outbox)) is allowed
    if not allowed:
        post = client.post("/outbox", headers=headers, json={"type": "Create"})
        assert post.status_code == 403


@pytest.mark.asyncio
async def test_post_outbox__rejects_other_actor(
    client: TestClient,
    async_db_session: AsyncSession,
) -> None:
    async_db_session.add(
        models.IndieAuthAccessToken(
            access_token="create-token",
            refresh_token=None,
            expires_in=3600,
            scope="create",
        )
    )
    await async_db_session.commit()

    resp = client.post(
        "/outbox",
        headers={"Authorization": "Bearer create-token"},
        json={"type": "Create", "actor": "https://example.com/other", "object": {}},
    )
    assert resp.status_code == 403
    assert "Actor mismatch" in resp.text
