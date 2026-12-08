from urllib.parse import parse_qs
from urllib.parse import urlsplit

import httpx
import pytest
import respx
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import generate_csrf_token
from tests.utils import generate_admin_session_cookies
from tests.utils import setup_auth_application_client
from tests.utils import setup_auth_auth_token


def test_oauth_registration(
    client: TestClient,
):
    # test we can register an application
    register_client_request = {
        "client_name": "testclient",
        "redirect_uris": ["testuri"],
    }

    response = client.post(
        "/oauth/register",
        headers={"Content-Type": "application/json", "charset": "utf-8"},
        json=register_client_request,
    )
    data = response.json()
    assert "client_id" in data
    assert "client_secret" in data


@pytest.mark.asyncio
async def test_oauth_authorize(
    client: TestClient,
    async_db_session: AsyncSession,
):
    # test that when logged in, we can see the authorize app page with all the relevant good bits
    await setup_auth_application_client(async_db_session)

    confirmation = {
        "client_id": "testclientid",
        "scope": "create",
        "redirect_uri": "testuri",
        "csrf_token": generate_csrf_token(),
        "state": "",
        "code_challenge": "",
        "code_challenge_method": "",
    }

    logged_in_cookie = generate_admin_session_cookies()
    pageresponse = client.get(
        "/auth?client_id=testclientid&redirect_uri=testuri&response_type=code&scope=create",
        cookies=logged_in_cookie,
    )
    data = pageresponse.text
    for f in confirmation.keys():
        assert f in data

    # confirm that we can actually authorize the app, and get an auth code back.
    response = client.post(
        "/admin/indieauth",
        headers={"charset": "utf-8"},
        cookies=logged_in_cookie,
        data=confirmation,
    )
    assert response.status_code == 200
    assert "code=" in response.headers.get("refresh")


@pytest.mark.asyncio
async def test_oauth_access_token(
    client: TestClient,
    async_db_session: AsyncSession,
):
    # test that we can get an access token
    await setup_auth_auth_token(async_db_session)

    token_request = {
        "client_id": "testclientid",
        "code": "accesscode",
        "redirect_uri": "testuri",
    }

    response = client.post("/token", data=token_request)

    data = response.json()
    assert response.status_code == 200
    assert "access_token" in data
    assert "refresh_token" in data


# TODO: add refresh token test
# TODO: add indiauth client tests


_CLIENT_ID = "https://app.example/"


def _approve(
    client: TestClient, redirect_uri: str, state: str = "", client_id: str = _CLIENT_ID
):
    return client.post(
        "/admin/indieauth",
        cookies=generate_admin_session_cookies(),
        data={
            "client_id": client_id,
            "scope": "create",
            "redirect_uri": redirect_uri,
            "csrf_token": generate_csrf_token(),
            "state": state,
            "code_challenge": "",
            "code_challenge_method": "",
        },
    )


def _serve_client_page(respx_mock: respx.MockRouter, links: list[str]) -> None:
    html = "".join(f'<link rel="redirect_uri" href="{uri}">' for uri in links)
    respx_mock.get(_CLIENT_ID).mock(
        return_value=httpx.Response(
            200, html=f"<html><head>{html}</head><body></body></html>"
        )
    )


def test_indieauth_unregistered_client__same_origin_redirect_uri_is_accepted(
    client: TestClient,
) -> None:
    response = _approve(client, "https://app.example/callback")

    assert response.status_code == 200
    assert "code=" in response.headers["refresh"]


def test_indieauth_unregistered_client__declared_redirect_uri_is_accepted(
    client: TestClient, respx_mock: respx.MockRouter
) -> None:
    _serve_client_page(respx_mock, ["https://other.example/cb", "/relative"])

    assert _approve(client, "https://other.example/cb").status_code == 200
    assert _approve(client, "https://app.example/relative").status_code == 200
    # the consent page performs the same check
    page = client.get(
        f"/auth?client_id={_CLIENT_ID}&redirect_uri=https://other.example/cb"
        "&response_type=code&scope=create",
        cookies=generate_admin_session_cookies(),
    )
    assert page.status_code == 200


def test_indieauth_unregistered_client__undeclared_redirect_uri_is_refused(
    client: TestClient, respx_mock: respx.MockRouter
) -> None:
    _serve_client_page(respx_mock, ["https://other.example/cb"])

    response = _approve(client, "https://evil.example/steal")

    assert response.status_code == 400
    page = client.get(
        f"/auth?client_id={_CLIENT_ID}&redirect_uri=https://evil.example/steal"
        "&response_type=code&scope=create",
        cookies=generate_admin_session_cookies(),
    )
    assert page.status_code == 400


@pytest.mark.parametrize(
    "redirect_uri",
    ["javascript:alert(1)", "data:text/html,x", "//evil.example/cb", "app.example"],
)
def test_indieauth_unregistered_client__non_http_redirect_uri_is_refused(
    client: TestClient, redirect_uri: str
) -> None:
    assert _approve(client, redirect_uri).status_code == 400


def test_indieauth_callback_url_encodes_state(client: TestClient) -> None:
    response = _approve(client, "https://app.example/cb?x=1", state="a&b#c d")

    query = parse_qs(urlsplit(response.headers["refresh"].split("url=", 1)[1]).query)
    assert query["state"] == ["a&b#c d"]
    assert query["x"] == ["1"]
    assert query["code"] and query["iss"]
