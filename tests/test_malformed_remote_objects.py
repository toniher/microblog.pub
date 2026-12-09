"""A malformed remote object stored in the inbox must not break the pages and
API responses that render it (it would stay broken until the row is deleted).
"""

import secrets
from datetime import datetime
from datetime import timezone
from typing import Any

import pytest
import respx
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from activitypub.tests import factories
from app import models
from app.mastodon import ids
from tests.utils import generate_admin_session_cookies
from tests.utils import setup_inbox_note
from tests.utils import setup_remote_actor

_POLL = {"type": "Question", "content": "?"}

MALFORMED: dict[str, dict[str, Any]] = {
    "poll_without_replies": {**_POLL, "oneOf": [{"type": "Note", "name": "a"}]},
    "poll_non_numeric_counts": {
        **_POLL,
        "votersCount": "many",
        "oneOf": [{"name": "a", "replies": {"totalItems": "x"}}, "not-an-item"],
    },
    "poll_bad_end_time": {
        **_POLL,
        "endTime": "soon",
        "oneOf": [{"name": "a", "replies": {"totalItems": 1}}],
    },
    "poll_list_name": {
        **_POLL,
        "anyOf": [{"name": ["a"], "replies": {"totalItems": 1}}],
    },
    "string_attachment": {"attachment": ["https://remote.example/a.png"]},
    "attachment_without_url": {"attachment": [{"type": "Document"}]},
    "string_tag": {"tag": "not-a-tag"},
    "emoji_with_string_icon": {
        "tag": [{"type": "Emoji", "name": ":x:", "icon": "https://e.example/x"}],
        "content": "hi :x:",
    },
    "string_updated": {"updated": "yesterday"},
    "non_string_summary": {"summary": {"en": "cw"}},
}


@pytest.mark.parametrize("fields", MALFORMED.values(), ids=MALFORMED.keys())
def test_malformed_remote_object_renders(
    db: Session,
    client: TestClient,
    respx_mock: respx.MockRouter,
    fields: dict[str, Any],
) -> None:
    actor = factories.ActorFactory.from_remote_actor(setup_remote_actor(respx_mock))
    inbox_object = setup_inbox_note(actor)
    inbox_object.ap_object = {**inbox_object.ap_object, **fields}
    inbox_object.ap_type = inbox_object.ap_object["type"]
    db.commit()

    _assert_renders(db, client, inbox_object)


def test_out_of_range_published_date_renders(
    db: Session, client: TestClient, respx_mock: respx.MockRouter
) -> None:
    actor = factories.ActorFactory.from_remote_actor(setup_remote_actor(respx_mock))
    inbox_object = setup_inbox_note(actor)
    inbox_object.ap_published_at = datetime(1900, 1, 1, tzinfo=timezone.utc)
    db.commit()

    _assert_renders(db, client, inbox_object)


def _assert_renders(db: Session, client: TestClient, inbox_object: Any) -> None:
    cookies = generate_admin_session_cookies()
    assert client.get("/admin/inbox", cookies=cookies).status_code == 200
    assert client.get("/admin/stream", cookies=cookies).status_code == 200

    token = models.IndieAuthAccessToken(
        access_token=secrets.token_urlsafe(16),
        refresh_token=None,
        expires_in=3600,
        scope="read",
    )
    db.add(token)
    db.commit()
    headers = {"Authorization": f"Bearer {token.access_token}"}
    status_id = ids.encode_inbox_id(inbox_object)
    assert (
        client.get(f"/api/v1/statuses/{status_id}", headers=headers).status_code == 200
    )
    assert client.get("/api/v1/timelines/home", headers=headers).status_code == 200
