import hashlib
import io
from datetime import timedelta
from typing import Any
from typing import Iterator
from uuid import uuid4

import httpx
import pytest
import respx
import starlette
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

import activitypub.models
from activitypub import activitypub as ap
from activitypub.actor import LOCAL_ACTOR
from activitypub.ap_object import RemoteObject
from activitypub.tests import factories
from app import admin
from app import config
from app import models
from app.config import generate_csrf_token
from app.main import app
from app.templates import is_current_user_admin
from app.utils.datetime import now
from tests.utils import generate_admin_session_cookies
from tests.utils import setup_outbox_note
from tests.utils import setup_remote_actor
from tests.utils import setup_remote_actor_as_follower


def _iter_endpoint_routes(
    routes: list, prefix: str = ""
) -> Iterator[tuple[str, set[str]]]:
    """Yield (full_path, methods) for every concrete endpoint route.

    FastAPI >=0.139 no longer flattens ``include_router`` calls into
    ``app.routes``; instead it inserts lazy ``_IncludedRouter`` wrappers that
    reference the original router and its prefix. Recurse through those so
    included (e.g. /admin) routes are still discoverable.
    """
    for route in routes:
        if isinstance(route, starlette.routing.Route):
            yield prefix + route.path, route.methods or set()
            continue

        include_context = getattr(route, "include_context", None)
        original_router = getattr(route, "original_router", None)
        if include_context is not None and original_router is not None:
            sub_prefix = prefix + getattr(include_context, "prefix", "")
            yield from _iter_endpoint_routes(original_router.routes, sub_prefix)


def test_admin_endpoints_are_authenticated(client: TestClient) -> None:
    routes_tested = []

    for path, methods in _iter_endpoint_routes(app.routes):
        if not path.startswith("/admin") or path == "/admin/login":
            continue

        for method in methods:
            resp = client.request(method, path, follow_redirects=False)

            # Admin routes should redirect to the login page
            assert resp.status_code == 302, f"{method} {path} is unauthenticated"
            assert resp.headers.get("Location", "").startswith(
                "http://testserver/admin/login"
            )
            routes_tested.append((method, path))

    assert len(routes_tested) > 0


def test_public_works_authenticated(client: TestClient) -> None:
    response = client.post(
        "/admin/actions/new",
        data={
            "content": "hello",
            "redirect_url": "http://testserver/",
            "visibility": ap.VisibilityEnum.PUBLIC.name,
            "csrf_token": generate_csrf_token(),
        },
        cookies=generate_admin_session_cookies(),
        follow_redirects=False,
    )
    assert response.status_code == 302
    resp = client.get("/", cookies=generate_admin_session_cookies())
    assert resp.status_code == 200


def test_admin_new__renders_markdown_bar(client: TestClient) -> None:
    response = client.get("/admin/new", cookies=generate_admin_session_cookies())

    assert response.status_code == 200
    # The bar ships hidden and is revealed by new.js, so it never renders as a
    # row of dead buttons when the script is unavailable.
    assert 'class="md-bar" hidden' in response.text
    # A wrapping construct, a line-prefix construct and a shortcut hook -- new.js
    # reads all three straight off these attributes.
    assert 'data-md-tpl="**$1**"' in response.text
    assert 'data-md-line="&gt; "' in response.text
    assert 'data-md-key="b"' in response.text
    # The cheatsheet is server-rendered, so it works without JS.
    assert 'class="md-help"' in response.text


def test_admin_lookup_rejects_non_url_query(client: TestClient) -> None:
    """A bare word (not a URL, not an `@user@domain.tld` handle) is invalid
    input, not a lookup failure -- `check_url` rejects it before any network
    call is made, and this used to surface as an opaque "Internal Error"."""
    response = client.get(
        "/admin/lookup",
        params={"query": "micro"},
        cookies=generate_admin_session_cookies(),
    )
    assert response.status_code == 200
    assert "This is not a URL or a fediverse handle" in response.text


def test_admin_actions_new_rejects_oversized_upload(
    client: TestClient, monkeypatch
) -> None:
    monkeypatch.setattr("app.uploads.config.MAX_IMAGE_UPLOAD_SIZE", 10)

    response = client.post(
        "/admin/actions/new",
        data={
            "content": "hello",
            "redirect_url": "http://testserver/",
            "visibility": ap.VisibilityEnum.PUBLIC.name,
            "csrf_token": generate_csrf_token(),
        },
        files={"files": ("photo.png", b"\x89PNG" + b"x" * 100, "image/png")},
        cookies=generate_admin_session_cookies(),
        follow_redirects=False,
    )
    assert response.status_code == 422
    assert "too large" in response.text.lower()
    # The submitted content is preserved in the re-rendered form.
    assert "hello" in response.text


def test_admin_actions_new_rejects_batch_and_cleans_up_created_uploads(
    db: Session, client: TestClient, monkeypatch
) -> None:
    """A mid-batch failure must not leave the first file's Upload row/file
    behind -- the post as a whole was rejected."""
    from PIL import Image

    from app.uploads import UPLOAD_DIR

    buf = io.BytesIO()
    Image.new("RGB", (10, 8), color=(1, 2, 3)).save(buf, format="PNG")
    small_png = buf.getvalue()
    content_hash = hashlib.blake2b(small_png, digest_size=32).hexdigest()

    monkeypatch.setattr("app.uploads.config.MAX_IMAGE_UPLOAD_SIZE", len(small_png) + 10)

    response = client.post(
        "/admin/actions/new",
        data={
            "content": "hello",
            "redirect_url": "http://testserver/",
            "visibility": ap.VisibilityEnum.PUBLIC.name,
            "csrf_token": generate_csrf_token(),
        },
        files=[
            ("files", ("first.png", small_png, "image/png")),
            ("files", ("second.png", b"\x89PNG" + b"x" * 1000, "image/png")),
        ],
        cookies=generate_admin_session_cookies(),
        follow_redirects=False,
    )
    assert response.status_code == 422
    assert "hello" in response.text

    assert db.query(activitypub.models.Upload).count() == 0
    assert not (UPLOAD_DIR / content_hash).exists()


def test_admin_actions_new_rejected_batch_does_not_touch_a_dedup_reused_upload(
    db: Session, client: TestClient, monkeypatch
) -> None:
    """Dedup can hand a rejected request an existing, already-attached Upload
    row -- the cleanup must never delete that one."""
    from PIL import Image

    from app.uploads import UPLOAD_DIR

    buf = io.BytesIO()
    Image.new("RGB", (10, 8), color=(4, 5, 6)).save(buf, format="PNG")
    shared_png = buf.getvalue()
    content_hash = hashlib.blake2b(shared_png, digest_size=32).hexdigest()

    first_response = client.post(
        "/admin/actions/new",
        data={
            "content": "first post",
            "redirect_url": "http://testserver/",
            "visibility": ap.VisibilityEnum.PUBLIC.name,
            "csrf_token": generate_csrf_token(),
        },
        files=[("files", ("shared.png", shared_png, "image/png"))],
        cookies=generate_admin_session_cookies(),
        follow_redirects=False,
    )
    assert first_response.status_code == 302
    assert db.query(activitypub.models.Upload).count() == 1
    assert db.query(activitypub.models.OutboxObjectAttachment).count() == 1

    monkeypatch.setattr("app.uploads.config.MAX_IMAGE_UPLOAD_SIZE", 10)

    second_response = client.post(
        "/admin/actions/new",
        data={
            "content": "second post",
            "redirect_url": "http://testserver/",
            "visibility": ap.VisibilityEnum.PUBLIC.name,
            "csrf_token": generate_csrf_token(),
        },
        files=[
            ("files", ("shared.png", shared_png, "image/png")),
            ("files", ("oversized.png", b"\x89PNG" + b"x" * 1000, "image/png")),
        ],
        cookies=generate_admin_session_cookies(),
        follow_redirects=False,
    )
    assert second_response.status_code == 422

    # The row from the first, successful post -- and its file -- survive.
    assert db.query(activitypub.models.Upload).count() == 1
    assert db.query(activitypub.models.OutboxObjectAttachment).count() == 1
    assert (UPLOAD_DIR / content_hash).exists()


def test_admin_actions_new_rejects_poll_with_one_answer(client: TestClient) -> None:
    response = client.post(
        "/admin/actions/new",
        data={
            "content": "a poll",
            "redirect_url": "http://testserver/",
            "visibility": ap.VisibilityEnum.PUBLIC.name,
            "csrf_token": generate_csrf_token(),
            "type": "Question",
            "poll_type": "oneOf",
            "poll_answer_1": "only one",
        },
        cookies=generate_admin_session_cookies(),
        follow_redirects=False,
    )
    assert response.status_code == 422
    assert "a poll" in response.text


def test_admin_inbox__poll_option_ids_survive_option_names_with_spaces(
    db: Session, client: TestClient, respx_mock: respx.MockRouter
) -> None:
    """Regression test: the poll option `id`/`for` pair used to interpolate
    the (remote, free-text) option name verbatim, so an option containing a
    space produced a broken id/for association."""
    ra = setup_remote_actor(respx_mock)
    remote_actor = factories.ActorFactory.from_remote_actor(ra)

    published = now().replace(microsecond=0).isoformat().replace("+00:00", "Z")
    end_time = (
        (now() + timedelta(hours=1))
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )
    question_id = ra.ap_id + "/poll/" + uuid4().hex
    raw_question = {
        "@context": ap.AS_EXTENDED_CTX,
        "type": "Question",
        "id": question_id,
        "attributedTo": ra.ap_id,
        "content": "Pick one",
        "to": [ap.AS_PUBLIC],
        "cc": [],
        "published": published,
        "url": question_id,
        "oneOf": [
            {
                "type": "Note",
                "name": "option one",
                "replies": {"type": "Collection", "totalItems": 0},
            },
            {
                "type": "Note",
                "name": "option two",
                "replies": {"type": "Collection", "totalItems": 0},
            },
        ],
        "endTime": end_time,
    }
    question = RemoteObject(raw_question, remote_actor)
    factories.InboxObjectFactory.from_remote_object(question, remote_actor)
    db.commit()

    response = client.get("/admin/inbox", cookies=generate_admin_session_cookies())
    assert response.status_code == 200
    html = response.text

    permalink_id = (
        "permalink-"
        + hashlib.md5(question_id.encode(), usedforsecurity=False).hexdigest()
    )
    for i in [1, 2]:
        option_id = f"{permalink_id}-poll-{i}"
        assert f'id="{option_id}"' in html
        assert f'for="{option_id}"' in html
    # The old bug: the option name leaked straight into the id/for value.
    assert f"{permalink_id}-option two" not in html


def test_admin_actions_new_rejects_unknown_in_reply_to(client: TestClient) -> None:
    """Regression test: an unresolvable `in_reply_to` used to reach
    `send_create` and raise an uncaught `ValueError` (500)."""
    response = client.post(
        "/admin/actions/new",
        data={
            "content": "a reply",
            "redirect_url": "http://testserver/",
            "visibility": ap.VisibilityEnum.PUBLIC.name,
            "csrf_token": generate_csrf_token(),
            "in_reply_to": "https://example.com/unknown-object",
        },
        cookies=generate_admin_session_cookies(),
        follow_redirects=False,
    )
    assert response.status_code == 422
    assert "a reply" in response.text


def test_admin_actions_new_rejects_invalid_visibility(client: TestClient) -> None:
    """Regression test: `ap.VisibilityEnum[visibility]` used to be evaluated
    as a `send_create` argument expression, so a bogus value raised an
    uncaught `KeyError` (500) instead of a form error."""
    response = client.post(
        "/admin/actions/new",
        data={
            "content": "hello",
            "redirect_url": "http://testserver/",
            "visibility": "not-a-real-visibility",
            "csrf_token": generate_csrf_token(),
        },
        cookies=generate_admin_session_cookies(),
        follow_redirects=False,
    )
    assert response.status_code == 422
    assert "hello" in response.text


def test_admin_blocks_lists_blocked_actors(
    db: Session, client: TestClient, respx_mock: respx.MockRouter
) -> None:
    ra = setup_remote_actor(respx_mock, base_url="https://example.com")
    blocked = factories.ActorFactory.from_remote_actor(ra)
    blocked.is_blocked = True
    db.commit()

    other_ra = setup_remote_actor(respx_mock, base_url="https://example.org")
    not_blocked = factories.ActorFactory.from_remote_actor(other_ra)

    response = client.get("/admin/blocks", cookies=generate_admin_session_cookies())

    assert response.status_code == 200
    assert blocked.ap_id in response.text
    assert not_blocked.ap_id not in response.text
    # display_actor() offers the unblock action for every listed actor
    assert "/admin/actions/unblock" in response.text


def test_admin_blocks__paginates_without_count(db: Session, client: TestClient) -> None:
    import re
    from datetime import timedelta

    from app.utils.datetime import now

    base = now()
    for i in range(21):
        ra = factories.RemoteActorFactory(
            base_url=f"https://b{i}.example", username="u", public_key="pk"
        )
        actor = factories.ActorFactory.from_remote_actor(ra)
        actor.is_blocked = True
        actor.created_at = base - timedelta(minutes=i)
    db.commit()

    first = client.get("/admin/blocks", cookies=generate_admin_session_cookies())
    assert first.status_code == 200
    assert first.text.count("/admin/actions/unblock") == 20
    next_link = r'<a href="[^"]*/admin/blocks\?cursor=([^"&]+)"'
    cursor = re.search(next_link, first.text)
    assert cursor

    last = client.get(
        f"/admin/blocks?cursor={cursor.group(1)}",
        cookies=generate_admin_session_cookies(),
    )
    assert last.text.count("/admin/actions/unblock") == 1
    assert "https://b20.example" in last.text
    assert not re.search(next_link, last.text)


def test_admin_blocks_with_no_blocked_actor(client: TestClient) -> None:
    response = client.get("/admin/blocks", cookies=generate_admin_session_cookies())

    assert response.status_code == 200
    assert "No blocked accounts." in response.text


def test_admin_mutes_lists_muted_actors(
    db: Session, client: TestClient, respx_mock: respx.MockRouter
) -> None:
    ra = setup_remote_actor(respx_mock, base_url="https://example.com")
    muted = factories.ActorFactory.from_remote_actor(ra)
    muted.is_muted = True
    db.commit()

    other_ra = setup_remote_actor(respx_mock, base_url="https://example.org")
    not_muted = factories.ActorFactory.from_remote_actor(other_ra)

    response = client.get("/admin/mutes", cookies=generate_admin_session_cookies())

    assert response.status_code == 200
    assert muted.ap_id in response.text
    assert not_muted.ap_id not in response.text
    # display_actor() offers the unmute action for every listed actor
    assert "/admin/actions/unmute" in response.text


def test_admin_mutes_skips_expired_mute(
    db: Session, client: TestClient, respx_mock: respx.MockRouter
) -> None:
    ra = setup_remote_actor(respx_mock, base_url="https://example.com")
    actor = factories.ActorFactory.from_remote_actor(ra)
    actor.is_muted = True
    actor.muted_until = now() - timedelta(seconds=1)
    db.commit()

    response = client.get("/admin/mutes", cookies=generate_admin_session_cookies())

    assert response.status_code == 200
    assert actor.ap_id not in response.text
    assert "No muted accounts." in response.text


def test_admin_mutes_with_no_muted_actor(client: TestClient) -> None:
    response = client.get("/admin/mutes", cookies=generate_admin_session_cookies())

    assert response.status_code == 200
    assert "No muted accounts." in response.text


def test_admin_mute_and_unmute_actions(
    db: Session, client: TestClient, respx_mock: respx.MockRouter
) -> None:
    ra = setup_remote_actor(respx_mock, base_url="https://example.com")
    actor = factories.ActorFactory.from_remote_actor(ra)
    db.commit()

    response = client.post(
        "/admin/actions/mute",
        data={
            "ap_actor_id": actor.ap_id,
            "redirect_url": "http://testserver/admin/mutes",
            "csrf_token": generate_csrf_token(),
        },
        cookies=generate_admin_session_cookies(),
        follow_redirects=False,
    )
    assert response.status_code == 302
    db.refresh(actor)
    assert actor.is_muted is True
    # The admin button matches a Mastodon client's defaults.
    assert actor.are_notifications_muted is True
    assert actor.muted_until is None

    response = client.post(
        "/admin/actions/unmute",
        data={
            "ap_actor_id": actor.ap_id,
            "redirect_url": "http://testserver/admin/mutes",
            "csrf_token": generate_csrf_token(),
        },
        cookies=generate_admin_session_cookies(),
        follow_redirects=False,
    )
    assert response.status_code == 302
    db.refresh(actor)
    assert actor.is_muted is False


def test_admin_revoke_quote_action(
    db: Session, client: TestClient, respx_mock: respx.MockRouter
) -> None:
    ra = setup_remote_actor(respx_mock, base_url="https://example.com")
    actor = factories.ActorFactory.from_remote_actor(ra)
    quoted_object = setup_outbox_note()

    stamp = factories.OutboxObjectFactory.from_remote_object(
        uuid4().hex,
        RemoteObject(
            factories.build_quote_authorization(
                from_remote_actor=LOCAL_ACTOR,
                quoting_object_ap_id=ra.ap_id + "/note/quoting",
                quoted_object_ap_id=quoted_object.ap_id,
            ),
            LOCAL_ACTOR,
        ),
    )

    quoting_note = factories.InboxObjectFactory.from_remote_object(
        RemoteObject(
            factories.build_note_object(
                from_remote_actor=ra,
                outbox_public_id="quoting",
                content="RE: ...",
                quote=quoted_object.ap_id,
                quote_authorization=stamp.ap_id,
            ),
            ra,
        ),
        actor,
    )
    quoting_note.quote_ap_id = quoted_object.ap_id
    quoting_note.quote_authorization_ap_id = stamp.ap_id
    quoting_note.quote_is_verified = True
    db.commit()

    response = client.post(
        "/admin/actions/revoke_quote",
        data={
            "ap_object_id": quoting_note.ap_id,
            "redirect_url": "http://testserver/admin/notifications",
            "csrf_token": generate_csrf_token(),
        },
        cookies=generate_admin_session_cookies(),
        follow_redirects=False,
    )
    assert response.status_code == 302

    db.refresh(quoting_note)
    assert quoting_note.quote_is_verified is False

    db.refresh(stamp)
    assert stamp.is_deleted is True


def test_admin_stream_hides_muted_actor(
    db: Session, client: TestClient, respx_mock: respx.MockRouter
) -> None:
    ra = setup_remote_actor(respx_mock, base_url="https://example.com")
    follower = setup_remote_actor_as_follower(ra)
    assert follower.actor is not None
    factories.InboxObjectFactory.from_remote_object(
        RemoteObject(
            factories.build_note_object(from_remote_actor=ra, content="Noisy note"),
            ra,
        ),
        follower.actor,
    )

    response = client.get("/admin/stream", cookies=generate_admin_session_cookies())
    assert "Noisy note" in response.text

    follower.actor.is_muted = True
    db.commit()

    response = client.get("/admin/stream", cookies=generate_admin_session_cookies())
    assert response.status_code == 200
    assert "Noisy note" not in response.text


def test_admin_pin_enforces_max_pinned_limit(db: Session, client: TestClient) -> None:
    for i in range(activitypub.models.MAX_PINNED_OBJECTS + 1):
        response = client.post(
            "/admin/actions/new",
            data={
                "content": f"note {i}",
                "redirect_url": "http://testserver/",
                "visibility": ap.VisibilityEnum.PUBLIC.name,
                "csrf_token": generate_csrf_token(),
            },
            cookies=generate_admin_session_cookies(),
            follow_redirects=False,
        )
        assert response.status_code == 302

    outbox_objects = (
        db.query(activitypub.models.OutboxObject)
        .order_by(activitypub.models.OutboxObject.id)
        .all()
    )
    assert len(outbox_objects) == activitypub.models.MAX_PINNED_OBJECTS + 1

    for outbox_object in outbox_objects[: activitypub.models.MAX_PINNED_OBJECTS]:
        response = client.post(
            "/admin/actions/pin",
            data={
                "ap_object_id": outbox_object.ap_id,
                "redirect_url": "http://testserver/",
                "csrf_token": generate_csrf_token(),
            },
            cookies=generate_admin_session_cookies(),
            follow_redirects=False,
        )
        assert response.status_code == 302

    one_too_many = outbox_objects[activitypub.models.MAX_PINNED_OBJECTS]
    response = client.post(
        "/admin/actions/pin",
        data={
            "ap_object_id": one_too_many.ap_id,
            "redirect_url": "http://testserver/",
            "csrf_token": generate_csrf_token(),
        },
        cookies=generate_admin_session_cookies(),
        follow_redirects=False,
    )
    assert response.status_code == 400


def test_admin_edit_history(db: Session, client: TestClient) -> None:
    response = client.post(
        "/admin/actions/new",
        data={
            "content": "hello world",
            "redirect_url": "http://testserver/",
            "visibility": ap.VisibilityEnum.PUBLIC.name,
            "csrf_token": generate_csrf_token(),
        },
        cookies=generate_admin_session_cookies(),
        follow_redirects=False,
    )
    assert response.status_code == 302

    outbox_object = db.query(activitypub.models.OutboxObject).one()

    response = client.post(
        f"/admin/actions/edit_text/{outbox_object.public_id}",
        data={
            "content": "hello world, edited",
            "csrf_token": generate_csrf_token(),
        },
        cookies=generate_admin_session_cookies(),
        follow_redirects=False,
    )
    assert response.status_code == 302

    response = client.get(
        f"/admin/edit_history/{outbox_object.public_id}",
        cookies=generate_admin_session_cookies(),
    )
    assert response.status_code == 200
    assert "hello world" in response.text
    assert "hello world, edited" in response.text


def test_admin_edit_history__no_revisions(db: Session, client: TestClient) -> None:
    public_id = _create_note_via_admin(client, content="hello world")

    response = client.get(
        f"/admin/edit_history/{public_id}",
        cookies=generate_admin_session_cookies(),
    )
    assert response.status_code == 200
    assert "never been edited" in response.text
    assert 'name="rev_from"' not in response.text


def test_admin_edit_history__lists_revisions_with_picker(
    db: Session, client: TestClient
) -> None:
    public_id = _create_note_via_admin(client, content="hello world")
    client.post(
        f"/admin/actions/edit_text/{public_id}",
        data={"content": "hello world, edited", "csrf_token": generate_csrf_token()},
        cookies=generate_admin_session_cookies(),
        follow_redirects=False,
    )
    client.post(
        f"/admin/actions/edit_text/{public_id}",
        data={
            "content": "hello world, edited again",
            "csrf_token": generate_csrf_token(),
        },
        cookies=generate_admin_session_cookies(),
        follow_redirects=False,
    )

    response = client.get(
        f"/admin/edit_history/{public_id}",
        cookies=generate_admin_session_cookies(),
    )
    assert response.status_code == 200
    assert 'name="rev_from"' in response.text
    assert 'name="rev_to"' in response.text


def test_admin_edit_history__diff_between_revisions(
    db: Session, client: TestClient
) -> None:
    public_id = _create_note_via_admin(client, content="hello wrold")
    client.post(
        f"/admin/actions/edit_text/{public_id}",
        data={"content": "hello world", "csrf_token": generate_csrf_token()},
        cookies=generate_admin_session_cookies(),
        follow_redirects=False,
    )

    response = client.get(
        f"/admin/edit_history/{public_id}",
        params={"rev_from": 0, "rev_to": 1},
        cookies=generate_admin_session_cookies(),
    )
    assert response.status_code == 200
    assert "<del>" in response.text
    assert "<ins>" in response.text
    assert "<del>wrold</del>" in response.text


def test_admin_edit_history__diff_from_greater_than_to_is_normalized(
    db: Session, client: TestClient
) -> None:
    public_id = _create_note_via_admin(client, content="hello wrold")
    client.post(
        f"/admin/actions/edit_text/{public_id}",
        data={"content": "hello world", "csrf_token": generate_csrf_token()},
        cookies=generate_admin_session_cookies(),
        follow_redirects=False,
    )

    forward = client.get(
        f"/admin/edit_history/{public_id}",
        params={"rev_from": 0, "rev_to": 1},
        cookies=generate_admin_session_cookies(),
    )
    backward = client.get(
        f"/admin/edit_history/{public_id}",
        params={"rev_from": 1, "rev_to": 0},
        cookies=generate_admin_session_cookies(),
    )
    assert forward.status_code == backward.status_code == 200

    def _diff_panel(text: str) -> str:
        return text.split('class="diff-panel"')[1].split("edit-history-compare")[0]

    assert _diff_panel(forward.text) == _diff_panel(backward.text)


def test_admin_edit_history__diff_same_revision(
    db: Session, client: TestClient
) -> None:
    public_id = _create_note_via_admin(client, content="hello world")
    client.post(
        f"/admin/actions/edit_text/{public_id}",
        data={"content": "hello world, edited", "csrf_token": generate_csrf_token()},
        cookies=generate_admin_session_cookies(),
        follow_redirects=False,
    )

    response = client.get(
        f"/admin/edit_history/{public_id}",
        params={"rev_from": 0, "rev_to": 0},
        cookies=generate_admin_session_cookies(),
    )
    assert response.status_code == 200
    assert "Select two different revisions" in response.text


def test_admin_edit_history__diff_out_of_range(db: Session, client: TestClient) -> None:
    public_id = _create_note_via_admin(client, content="hello world")
    client.post(
        f"/admin/actions/edit_text/{public_id}",
        data={"content": "hello world, edited", "csrf_token": generate_csrf_token()},
        cookies=generate_admin_session_cookies(),
        follow_redirects=False,
    )

    too_large = client.get(
        f"/admin/edit_history/{public_id}",
        params={"rev_from": 0, "rev_to": 99},
        cookies=generate_admin_session_cookies(),
    )
    assert too_large.status_code == 400

    negative = client.get(
        f"/admin/edit_history/{public_id}",
        params={"rev_from": -1, "rev_to": 1},
        cookies=generate_admin_session_cookies(),
    )
    assert negative.status_code == 400


def test_admin_edit_history__diff_requires_both_params(
    db: Session, client: TestClient
) -> None:
    public_id = _create_note_via_admin(client, content="hello world")
    client.post(
        f"/admin/actions/edit_text/{public_id}",
        data={"content": "hello world, edited", "csrf_token": generate_csrf_token()},
        cookies=generate_admin_session_cookies(),
        follow_redirects=False,
    )

    response = client.get(
        f"/admin/edit_history/{public_id}",
        params={"rev_from": 0},
        cookies=generate_admin_session_cookies(),
    )
    assert response.status_code == 400


def test_admin_edit_history__diff_non_integer(db: Session, client: TestClient) -> None:
    public_id = _create_note_via_admin(client, content="hello world")
    client.post(
        f"/admin/actions/edit_text/{public_id}",
        data={"content": "hello world, edited", "csrf_token": generate_csrf_token()},
        cookies=generate_admin_session_cookies(),
        follow_redirects=False,
    )

    response = client.get(
        f"/admin/edit_history/{public_id}",
        params={"rev_from": "a", "rev_to": "b"},
        cookies=generate_admin_session_cookies(),
    )
    assert response.status_code == 422


def test_admin_edit_history__unknown_public_id(client: TestClient) -> None:
    response = client.get(
        "/admin/edit_history/unknown",
        cookies=generate_admin_session_cookies(),
    )
    assert response.status_code == 404


def test_admin_edit_history__content_warning_change_is_shown(
    db: Session, client: TestClient
) -> None:
    public_id = _create_note_via_admin(client, content="hello world")
    client.post(
        f"/admin/actions/edit_text/{public_id}",
        data={
            "content": "hello world",
            "content_warning": "spoilers",
            "csrf_token": generate_csrf_token(),
        },
        cookies=generate_admin_session_cookies(),
        follow_redirects=False,
    )

    response = client.get(
        f"/admin/edit_history/{public_id}",
        params={"rev_from": 0, "rev_to": 1},
        cookies=generate_admin_session_cookies(),
    )
    assert response.status_code == 200
    assert "Content warning" in response.text
    assert "spoilers" in response.text


def test_admin_edit_history__revision_without_source(
    db: Session, client: TestClient
) -> None:
    public_id = _create_note_via_admin(client, content="hello world")
    client.post(
        f"/admin/actions/edit_text/{public_id}",
        data={"content": "hello world, edited", "csrf_token": generate_csrf_token()},
        cookies=generate_admin_session_cookies(),
        follow_redirects=False,
    )
    outbox_object = db.query(activitypub.models.OutboxObject).one()
    assert outbox_object.revisions
    # revisions is a plain JSON column (no mutation tracking), so the whole
    # list must be reassigned for the change to persist.
    outbox_object.revisions = [
        {**rev, "source": None} for rev in outbox_object.revisions
    ]
    db.commit()

    response = client.get(
        f"/admin/edit_history/{public_id}",
        params={"rev_from": 0, "rev_to": 1},
        cookies=generate_admin_session_cookies(),
    )
    assert response.status_code == 200
    assert "approximated from the rendered HTML" in response.text


def _create_note_via_admin(
    client: TestClient, content: str = "hello world", alias: str | None = None
) -> str:
    data = {
        "content": content,
        "redirect_url": "http://testserver/",
        "visibility": ap.VisibilityEnum.PUBLIC.name,
        "csrf_token": generate_csrf_token(),
    }
    if alias is not None:
        data["alias"] = alias
    response = client.post(
        "/admin/actions/new",
        data=data,
        cookies=generate_admin_session_cookies(),
        follow_redirects=False,
    )
    assert response.status_code == 302
    location = response.headers["location"]
    return location.rsplit("/", 1)[-1]


def test_admin_edit_text__renders_markdown_bar(
    client: TestClient,
) -> None:
    public_id = _create_note_via_admin(client, content="hello world")

    response = client.get(
        f"/admin/edit_text/{public_id}",
        cookies=generate_admin_session_cookies(),
    )

    assert response.status_code == 200
    assert 'class="md-bar" hidden' in response.text
    assert 'data-md-tpl="**$1**"' in response.text
    # The edit form is still prefilled with the original source.
    assert "hello world" in response.text


def test_horizontal_rule_survives_sanitization(client: TestClient) -> None:
    """`---` parses to <hr /> like any other mistletoe construct, but it used
    to be silently dropped by bleach because "hr" was missing from
    ALLOWED_TAGS -- unlike every other unsupported construct, this one has no
    visible trace once stripped, so it's worth its own regression test."""
    public_id = _create_note_via_admin(client, content="before\n\n---\n\nafter")

    response = client.get(f"/o/{public_id}", cookies=generate_admin_session_cookies())

    assert response.status_code == 200
    assert "<hr" in response.text


def test_admin_edit_text__alias_only_change_is_local_only(
    db: Session, client: TestClient
) -> None:
    public_id = _create_note_via_admin(client, content="hello world")
    outbox_object = db.query(activitypub.models.OutboxObject).one()
    assert outbox_object.public_id == public_id
    assert outbox_object.revisions is None

    response = client.post(
        f"/admin/actions/edit_text/{public_id}",
        data={
            "content": "hello world",
            "alias": "hello-world",
            "csrf_token": generate_csrf_token(),
        },
        cookies=generate_admin_session_cookies(),
        follow_redirects=False,
    )

    assert response.status_code == 302
    assert response.headers["location"] == (
        f"http://localhost:8000/{config.ALIAS_URL_PREFIX}/hello-world"
    )

    db.refresh(outbox_object)
    assert outbox_object.alias == "hello-world"
    assert outbox_object.ap_object["url"] == (
        f"http://localhost:8000/{config.ALIAS_URL_PREFIX}/hello-world"
    )
    # Local-only: no Update federated, no revision recorded, nothing queued.
    assert outbox_object.revisions is None
    assert db.query(activitypub.models.OutgoingActivity).count() == 0


def test_admin_edit_text__content_and_alias_change_federates_update(
    db: Session, client: TestClient
) -> None:
    public_id = _create_note_via_admin(client, content="hello world")
    outbox_object = db.query(activitypub.models.OutboxObject).one()
    old_url = outbox_object.url

    response = client.post(
        f"/admin/actions/edit_text/{public_id}",
        data={
            "content": "hello world, edited",
            "alias": "hello-world",
            "csrf_token": generate_csrf_token(),
        },
        cookies=generate_admin_session_cookies(),
        follow_redirects=False,
    )

    assert response.status_code == 302

    db.refresh(outbox_object)
    assert outbox_object.alias == "hello-world"
    assert outbox_object.ap_object["url"] == (
        f"http://localhost:8000/{config.ALIAS_URL_PREFIX}/hello-world"
    )
    # An Update was federated: a revision was recorded, and it snapshots the
    # *old* URL (before the alias took effect).
    assert outbox_object.revisions and len(outbox_object.revisions) == 1
    assert outbox_object.revisions[0]["ap_object"]["url"] == old_url


def test_admin_edit_text__clearing_alias_restores_permalink(
    db: Session, client: TestClient
) -> None:
    public_id = _create_note_via_admin(
        client, content="hello world", alias="hello-world"
    )
    outbox_object = db.query(activitypub.models.OutboxObject).one()
    assert outbox_object.alias == "hello-world"

    response = client.post(
        f"/admin/actions/edit_text/{public_id}",
        data={
            "content": "hello world",
            "alias": "",
            "csrf_token": generate_csrf_token(),
        },
        cookies=generate_admin_session_cookies(),
        follow_redirects=False,
    )

    assert response.status_code == 302
    assert response.headers["location"] == f"http://localhost:8000/o/{public_id}"

    db.refresh(outbox_object)
    assert outbox_object.alias is None
    assert outbox_object.ap_object["url"] == f"http://localhost:8000/o/{public_id}"


def test_admin_edit_text__shows_raw_permalink_when_aliased(
    client: TestClient,
) -> None:
    public_id = _create_note_via_admin(
        client, content="hello world", alias="hello-world"
    )

    response = client.get(
        f"/admin/edit_text/{public_id}",
        cookies=generate_admin_session_cookies(),
    )

    assert response.status_code == 200
    assert f"http://localhost:8000/o/{public_id}" in response.text


def test_admin_edit_text__hides_raw_permalink_when_not_aliased(
    client: TestClient,
) -> None:
    public_id = _create_note_via_admin(client, content="hello world")

    response = client.get(
        f"/admin/edit_text/{public_id}",
        cookies=generate_admin_session_cookies(),
    )

    assert response.status_code == 200
    assert f"http://localhost:8000/o/{public_id}" not in response.text


def test_admin_edit_text__rejects_duplicate_alias_but_allows_resubmitting_own(
    db: Session, client: TestClient
) -> None:
    _create_note_via_admin(client, content="first", alias="one")
    second_public_id = _create_note_via_admin(client, content="second", alias="two")

    # Trying to steal another post's alias is rejected.
    response = client.post(
        f"/admin/actions/edit_text/{second_public_id}",
        data={
            "content": "second",
            "alias": "one",
            "csrf_token": generate_csrf_token(),
        },
        cookies=generate_admin_session_cookies(),
        follow_redirects=False,
    )
    assert response.status_code == 422

    # Re-submitting the post's own unchanged alias is not a conflict.
    response = client.post(
        f"/admin/actions/edit_text/{second_public_id}",
        data={
            "content": "second",
            "alias": "two",
            "csrf_token": generate_csrf_token(),
        },
        cookies=generate_admin_session_cookies(),
        follow_redirects=False,
    )
    assert response.status_code == 302


def test_admin_edit_text__alias_is_slugified(db: Session, client: TestClient) -> None:
    public_id = _create_note_via_admin(client, content="hello world")

    response = client.post(
        f"/admin/actions/edit_text/{public_id}",
        data={
            "content": "hello world",
            "alias": "Hello World!",
            "csrf_token": generate_csrf_token(),
        },
        cookies=generate_admin_session_cookies(),
        follow_redirects=False,
    )

    assert response.status_code == 302
    outbox_object = db.query(activitypub.models.OutboxObject).one()
    assert outbox_object.alias == "hello-world"


def test_admin_edit_text__alias_only_change_preserves_question_poll_answers(
    db: Session, client: TestClient
) -> None:
    response = client.post(
        "/admin/actions/new",
        data={
            "redirect_url": "http://testserver/",
            "content": "what do you think",
            "visibility": ap.VisibilityEnum.PUBLIC.name,
            "csrf_token": generate_csrf_token(),
            "poll_type": "oneOf",
            "poll_duration": "5",
            "poll_answer_1": "A",
            "poll_answer_2": "B",
        },
        cookies=generate_admin_session_cookies(),
        follow_redirects=False,
    )
    assert response.status_code == 302

    outbox_object = db.query(activitypub.models.OutboxObject).one()
    assert outbox_object.ap_type == "Question"
    assert outbox_object.poll_items is not None
    assert len(outbox_object.poll_items) == 2

    response = client.post(
        f"/admin/actions/edit_text/{outbox_object.public_id}",
        data={
            "content": "what do you think",
            "alias": "poll-1",
            "csrf_token": generate_csrf_token(),
        },
        cookies=generate_admin_session_cookies(),
        follow_redirects=False,
    )
    assert response.status_code == 302

    db.refresh(outbox_object)
    assert outbox_object.alias == "poll-1"
    # Alias-only edits skip `send_update`, which would otherwise rebuild the
    # note from scratch and silently drop the poll answers.
    assert outbox_object.poll_items is not None
    assert len(outbox_object.poll_items) == 2
    assert {pi["name"] for pi in outbox_object.poll_items} == {"A", "B"}


def test_admin_edit_text__updates_content_warning_and_sensitive(
    db: Session, client: TestClient
) -> None:
    public_id = _create_note_via_admin(client, content="hello world")
    outbox_object = db.query(activitypub.models.OutboxObject).one()
    assert outbox_object.summary is None
    assert outbox_object.sensitive is False

    response = client.post(
        f"/admin/actions/edit_text/{public_id}",
        data={
            "content": "hello world",
            "content_warning": "spoilers",
            "csrf_token": generate_csrf_token(),
        },
        cookies=generate_admin_session_cookies(),
        follow_redirects=False,
    )
    assert response.status_code == 302

    db.refresh(outbox_object)
    assert outbox_object.summary == "spoilers"
    # A content warning implies sensitive, same rule as the compose form.
    assert outbox_object.sensitive is True
    assert outbox_object.revisions and len(outbox_object.revisions) == 1


def test_admin_edit_text__clearing_content_warning_federates_update(
    db: Session, client: TestClient
) -> None:
    public_id = _create_note_via_admin(client, content="hello world")
    outbox_object = db.query(activitypub.models.OutboxObject).one()

    response = client.post(
        f"/admin/actions/edit_text/{public_id}",
        data={
            "content": "hello world",
            "content_warning": "spoilers",
            "csrf_token": generate_csrf_token(),
        },
        cookies=generate_admin_session_cookies(),
        follow_redirects=False,
    )
    assert response.status_code == 302
    db.refresh(outbox_object)
    assert outbox_object.summary == "spoilers"

    response = client.post(
        f"/admin/actions/edit_text/{public_id}",
        data={
            "content": "hello world",
            "content_warning": "",
            "csrf_token": generate_csrf_token(),
        },
        cookies=generate_admin_session_cookies(),
        follow_redirects=False,
    )
    assert response.status_code == 302
    db.refresh(outbox_object)
    assert outbox_object.summary is None
    assert outbox_object.sensitive is False
    assert outbox_object.revisions and len(outbox_object.revisions) == 2


def test_admin_edit_text__sets_and_updates_language(
    db: Session, client: TestClient
) -> None:
    public_id = _create_note_via_admin(client, content="hello world")
    outbox_object = db.query(activitypub.models.OutboxObject).one()
    assert "contentMap" not in outbox_object.ap_object

    response = client.post(
        f"/admin/actions/edit_text/{public_id}",
        data={
            "content": "hello world",
            "language": "en",
            "csrf_token": generate_csrf_token(),
        },
        cookies=generate_admin_session_cookies(),
        follow_redirects=False,
    )
    assert response.status_code == 302

    db.refresh(outbox_object)
    assert outbox_object.ap_object["contentMap"] == {"en": "<p>hello world</p>\n"}
    assert outbox_object.revisions and len(outbox_object.revisions) == 1

    # Re-editing without touching the language field must keep it set.
    response = client.post(
        f"/admin/actions/edit_text/{public_id}",
        data={
            "content": "hello world, edited",
            "language": "en",
            "csrf_token": generate_csrf_token(),
        },
        cookies=generate_admin_session_cookies(),
        follow_redirects=False,
    )
    assert response.status_code == 302
    db.refresh(outbox_object)
    assert outbox_object.ap_object["contentMap"] == {
        "en": "<p>hello world, edited</p>\n"
    }

    # Clearing the field drops the language map.
    response = client.post(
        f"/admin/actions/edit_text/{public_id}",
        data={
            "content": "hello world, edited",
            "language": "",
            "csrf_token": generate_csrf_token(),
        },
        cookies=generate_admin_session_cookies(),
        follow_redirects=False,
    )
    assert response.status_code == 302
    db.refresh(outbox_object)
    assert "contentMap" not in outbox_object.ap_object


def test_admin_edit_text__invalid_language_rerenders_form_with_content(
    client: TestClient,
) -> None:
    public_id = _create_note_via_admin(client, content="hello world")

    response = client.post(
        f"/admin/actions/edit_text/{public_id}",
        data={
            "content": "a post I don't want to lose",
            "language": "not a code",
            "csrf_token": generate_csrf_token(),
        },
        cookies=generate_admin_session_cookies(),
        follow_redirects=False,
    )

    assert response.status_code == 422
    assert "a post I don&#39;t want to lose" in response.text


def test_admin_edit_text__can_add_and_remove_attachments(
    db: Session, client: TestClient
) -> None:
    from PIL import Image

    def _make_png(color: tuple[int, int, int]) -> bytes:
        buf = io.BytesIO()
        Image.new("RGB", (10, 8), color=color).save(buf, format="PNG")
        return buf.getvalue()

    public_id = _create_note_via_admin(client, content="hello world")
    outbox_object = db.query(activitypub.models.OutboxObject).one()
    assert outbox_object.outbox_object_attachments == []

    first_png = _make_png((1, 2, 3))
    response = client.post(
        f"/admin/actions/edit_text/{public_id}",
        data={
            "content": "hello world",
            "csrf_token": generate_csrf_token(),
        },
        files=[("files", ("first.png", first_png, "image/png"))],
        cookies=generate_admin_session_cookies(),
        follow_redirects=False,
    )
    assert response.status_code == 302

    db.refresh(outbox_object)
    assert len(outbox_object.outbox_object_attachments) == 1
    first_attachment_id = outbox_object.outbox_object_attachments[0].id
    assert outbox_object.revisions and len(outbox_object.revisions) == 1

    # Keep the first attachment and add a second one.
    second_png = _make_png((4, 5, 6))
    response = client.post(
        f"/admin/actions/edit_text/{public_id}",
        data={
            "content": "hello world",
            "keep_attachment_ids": [str(first_attachment_id)],
            "csrf_token": generate_csrf_token(),
        },
        files=[("files", ("second.png", second_png, "image/png"))],
        cookies=generate_admin_session_cookies(),
        follow_redirects=False,
    )
    assert response.status_code == 302

    db.refresh(outbox_object)
    assert len(outbox_object.outbox_object_attachments) == 2
    assert len(outbox_object.ap_object["attachment"]) == 2

    # Unchecking every existing attachment (and adding no new files) clears
    # the attachment list entirely.
    response = client.post(
        f"/admin/actions/edit_text/{public_id}",
        data={
            "content": "hello world",
            "csrf_token": generate_csrf_token(),
        },
        cookies=generate_admin_session_cookies(),
        follow_redirects=False,
    )
    assert response.status_code == 302

    db.refresh(outbox_object)
    assert outbox_object.outbox_object_attachments == []
    assert outbox_object.ap_object["attachment"] == []


def _png(color: tuple[int, int, int]) -> bytes:
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (10, 8), color=color).save(buf, format="PNG")
    return buf.getvalue()


def _edit_note(client: TestClient, public_id: str, **kwargs: Any) -> httpx.Response:
    return client.post(
        f"/admin/actions/edit_text/{public_id}",
        data={
            "content": "hello world",
            "csrf_token": generate_csrf_token(),
            **kwargs.pop("data", {}),
        },
        cookies=generate_admin_session_cookies(),
        follow_redirects=False,
        **kwargs,
    )


def _create_note_with_attachment(
    db: Session, client: TestClient, alt: str
) -> tuple[activitypub.models.OutboxObject, int]:
    """A note with a single `first.png`, and that attachment's row id."""
    public_id = _create_note_via_admin(client, content="hello world")
    response = _edit_note(
        client,
        public_id,
        data={"alt_0": alt},
        files=[("files", ("first.png", _png((1, 2, 3)), "image/png"))],
    )
    assert response.status_code == 302
    outbox_object = db.query(activitypub.models.OutboxObject).one()
    return outbox_object, outbox_object.outbox_object_attachments[0].id


def test_admin_edit_text__updates_alt_text(
    db: Session, client: TestClient, respx_mock: respx.MockRouter
) -> None:
    ra = setup_remote_actor(respx_mock)
    setup_remote_actor_as_follower(ra)
    outbox_object, row_id = _create_note_with_attachment(db, client, "old alt")
    revisions_count = len(outbox_object.revisions or [])
    outgoing_count = db.query(activitypub.models.OutgoingActivity).count()

    response = _edit_note(
        client,
        outbox_object.public_id,
        data={
            "keep_attachment_ids": [str(row_id)],
            f"attachment_alt_{row_id}": " new alt ",
        },
    )
    assert response.status_code == 302

    db.expire_all()
    (row,) = outbox_object.outbox_object_attachments
    assert (row.alt, row.filename) == ("new alt", "first.png")
    assert outbox_object.ap_object["attachment"][0]["name"] == "new alt"
    assert outbox_object.revisions
    assert len(outbox_object.revisions) == revisions_count + 1
    assert db.query(activitypub.models.OutgoingActivity).count() == outgoing_count + 1


def test_admin_edit_text__clears_alt_text(db: Session, client: TestClient) -> None:
    outbox_object, row_id = _create_note_with_attachment(db, client, "old alt")

    _edit_note(
        client,
        outbox_object.public_id,
        data={"keep_attachment_ids": [str(row_id)], f"attachment_alt_{row_id}": ""},
    )

    db.expire_all()
    (row,) = outbox_object.outbox_object_attachments
    assert row.alt is None

    # The form shows an empty field, not the filename federated as a fallback.
    response = client.get(
        f"/admin/edit_text/{outbox_object.public_id}",
        cookies=generate_admin_session_cookies(),
    )
    assert "Alt text for first.png</label>" in response.text
    assert f'name="attachment_alt_{row.id}" rows="2"></textarea>' in response.text


@pytest.mark.parametrize("submit_alt", [True, False])
def test_admin_edit_text__unchanged_alt_text_is_not_an_edit(
    db: Session, client: TestClient, submit_alt: bool
) -> None:
    outbox_object, row_id = _create_note_with_attachment(db, client, "old alt")
    revisions_count = len(outbox_object.revisions or [])

    data: dict[str, Any] = {"keep_attachment_ids": [str(row_id)]}
    if submit_alt:
        data[f"attachment_alt_{row_id}"] = "old alt"
    _edit_note(client, outbox_object.public_id, data=data)

    db.expire_all()
    (row,) = outbox_object.outbox_object_attachments
    assert (row.id, row.alt) == (row_id, "old alt")
    assert len(outbox_object.revisions or []) == revisions_count


def test_admin_edit_text__alt_text_of_kept_and_new_attachments(
    db: Session, client: TestClient
) -> None:
    outbox_object, row_id = _create_note_with_attachment(db, client, "old alt")

    _edit_note(
        client,
        outbox_object.public_id,
        data={
            "keep_attachment_ids": [str(row_id)],
            f"attachment_alt_{row_id}": "first alt",
            "alt_0": "second alt",
        },
        files=[("files", ("second.png", _png((4, 5, 6)), "image/png"))],
    )

    db.expire_all()
    assert [
        (row.filename, row.alt) for row in outbox_object.outbox_object_attachments
    ] == [("first.png", "first alt"), ("second.png", "second alt")]


def test_admin_edit_text__rejected_edit_keeps_submitted_attachment_fields(
    db: Session, client: TestClient
) -> None:
    outbox_object, row_id = _create_note_with_attachment(db, client, "old alt")
    keep = f'name="keep_attachment_ids" value="{row_id}"'

    response = client.get(
        f"/admin/edit_text/{outbox_object.public_id}",
        cookies=generate_admin_session_cookies(),
    )
    assert ">old alt</textarea>" in response.text
    assert f"{keep} checked>" in response.text

    response = _edit_note(
        client,
        outbox_object.public_id,
        data={"language": "not a language", f"attachment_alt_{row_id}": "new alt"},
    )
    assert response.status_code == 422
    assert ">new alt</textarea>" in response.text
    assert keep in response.text
    assert f"{keep} checked>" not in response.text


def test_admin_actions_new__invalid_language_rerenders_form_with_content(
    client: TestClient,
) -> None:
    response = client.post(
        "/admin/actions/new",
        data={
            "content": "a post I don't want to lose",
            "visibility": ap.VisibilityEnum.PUBLIC.name,
            "language": "not a code",
            "csrf_token": generate_csrf_token(),
        },
        cookies=generate_admin_session_cookies(),
        follow_redirects=False,
    )
    assert response.status_code == 422
    assert "a post I don&#39;t want to lose" in response.text


def test_admin_actions_new__duplicate_alias_rerenders_form_with_content(
    client: TestClient,
) -> None:
    _create_note_via_admin(client, content="first", alias="taken")

    response = client.post(
        "/admin/actions/new",
        data={
            "content": "a second post",
            "visibility": ap.VisibilityEnum.PUBLIC.name,
            "alias": "taken",
            "csrf_token": generate_csrf_token(),
        },
        cookies=generate_admin_session_cookies(),
        follow_redirects=False,
    )
    assert response.status_code == 422
    assert "a second post" in response.text


def test_admin_actions_new__article_without_title_rerenders_form(
    client: TestClient,
) -> None:
    response = client.post(
        "/admin/actions/new",
        data={
            "content": "body text",
            "visibility": ap.VisibilityEnum.PUBLIC.name,
            "type": "Article",
            "csrf_token": generate_csrf_token(),
        },
        cookies=generate_admin_session_cookies(),
        follow_redirects=False,
    )
    assert response.status_code == 422
    assert "body text" in response.text


def test_admin_actions_new__alias_sets_ap_url_from_the_start(
    db: Session, client: TestClient
) -> None:
    _create_note_via_admin(client, content="hello world", alias="hello-world")

    outbox_object = db.query(activitypub.models.OutboxObject).one()
    assert outbox_object.alias == "hello-world"
    assert outbox_object.ap_object["url"] == (
        f"http://localhost:8000/{config.ALIAS_URL_PREFIX}/hello-world"
    )


def test_admin_notifications__renders_an_inbound_report(
    db: Session,
    client: TestClient,
    respx_mock: respx.MockRouter,
) -> None:
    # Given a report about a local post
    ra = setup_remote_actor(respx_mock)
    remote_actor = factories.ActorFactory.from_remote_actor(ra)
    outbox_object = setup_outbox_note()
    flag = RemoteObject(
        {
            **factories.build_flag_activity(
                from_remote_actor=ra,
                reported_ap_ids=[LOCAL_ACTOR.ap_id, outbox_object.ap_id],
                content="this is spam",
            ),
            "id": ra.ap_id + "#flag/1",
        },
        ra,
    )
    inbox_object = factories.InboxObjectFactory.from_remote_object(flag, remote_actor)
    db.add(
        models.Notification(
            notification_type=models.NotificationType.REPORTED,
            actor_id=remote_actor.id,
            inbox_object_id=inbox_object.id,
            outbox_object_id=outbox_object.id,
        )
    )
    db.commit()

    response = client.get(
        "/admin/notifications", cookies=generate_admin_session_cookies()
    )

    assert response.status_code == 200
    assert "sent a report" in response.text
    assert "this is spam" in response.text


def test_admin_profile__pagination_cursor(
    db: Session, client: TestClient, respx_mock: respx.MockRouter
) -> None:
    ra = setup_remote_actor(respx_mock, base_url="https://example.com")
    follower = setup_remote_actor_as_follower(ra)
    assert follower.actor is not None
    # Published well before they were received (`created_at`), so a cursor
    # built from the wrong column would make page 2 repeat page 1.
    for i in range(21):
        inbox_object = factories.InboxObjectFactory.from_remote_object(
            RemoteObject(
                factories.build_note_object(
                    from_remote_actor=ra, content=f"Paged note {i:02d}."
                ),
                ra,
            ),
            follower.actor,
        )
        inbox_object.ap_published_at = now() - timedelta(days=30, minutes=i)
    db.commit()

    cookies = generate_admin_session_cookies()
    page1 = client.get(
        "/admin/profile", params={"actor_id": ra.ap_id}, cookies=cookies
    ).text
    assert "Paged note 00." in page1
    assert "Paged note 19." in page1
    assert "Paged note 20." not in page1
    cursor = page1.split("&cursor=", 1)[1].split('"', 1)[0]

    page2 = client.get(
        "/admin/profile",
        params={"actor_id": ra.ap_id, "cursor": cursor},
        cookies=cookies,
    ).text
    assert "Paged note 20." in page2
    assert "Paged note 19." not in page2


def _stream_with_tied_notes(db: Session, respx_mock: respx.MockRouter, count: int):
    from sqlalchemy import update

    from tests.utils import setup_inbox_note
    from tests.utils import setup_remote_actor

    actor = factories.ActorFactory.from_remote_actor(setup_remote_actor(respx_mock))
    for i in range(count):
        setup_inbox_note(actor, content=f"tie-{i:02d}-note")
    tie = now().replace(microsecond=0) - timedelta(hours=1)
    db.execute(update(activitypub.models.InboxObject).values(ap_published_at=tie))
    db.commit()
    return tie


def test_admin_stream__paginates_through_timestamp_ties(
    db: Session, client: TestClient, respx_mock: respx.MockRouter
) -> None:
    import re

    # Remote `published` values have second precision: many rows share one.
    _stream_with_tied_notes(db, respx_mock, 22)

    first = client.get("/admin/stream", cookies=generate_admin_session_cookies())
    page1 = set(re.findall(r"tie-\d\d-note", first.text))
    cursor = re.search(r'href="[^"]*\?cursor=([^"&]+)">', first.text)
    assert len(page1) == 20
    assert cursor

    second = client.get(
        f"/admin/stream?cursor={cursor.group(1)}",
        cookies=generate_admin_session_cookies(),
    )
    page2 = set(re.findall(r"tie-\d\d-note", second.text))
    assert len(page2) == 2
    assert page1.isdisjoint(page2)


def test_admin_stream__legacy_cursor_still_works(
    db: Session, client: TestClient, respx_mock: respx.MockRouter
) -> None:
    import re

    from app.utils import pagination

    tie = _stream_with_tied_notes(db, respx_mock, 3)

    before = client.get(
        f"/admin/stream?cursor={pagination.encode_cursor(tie + timedelta(seconds=1))}",
        cookies=generate_admin_session_cookies(),
    )
    at_tie = client.get(
        f"/admin/stream?cursor={pagination.encode_cursor(tie)}",
        cookies=generate_admin_session_cookies(),
    )
    assert before.status_code == at_tie.status_code == 200
    assert len(set(re.findall(r"tie-\d\d-note", before.text))) == 3
    assert not re.findall(r"tie-\d\d-note", at_tie.text)  # strictly before


@pytest.fixture
def login_throttle_reset() -> Iterator[None]:
    admin._failed_logins_by_ip.clear()
    admin._failed_logins_total.clear()
    yield
    admin._failed_logins_by_ip.clear()
    admin._failed_logins_total.clear()


def _login(client: TestClient, password: str, redirect: str = "") -> Any:
    return client.post(
        "/admin/login",
        data={
            "password": password,
            "redirect": redirect,
            "csrf_token": generate_csrf_token(),
        },
        follow_redirects=False,
    )


def _session_set_cookie(response: Any) -> str:
    (header,) = [
        h for h in response.headers.get_list("set-cookie") if h.startswith("session=")
    ]
    return header.lower()


def test_login__sets_hardened_session_cookie(
    client: TestClient, login_throttle_reset: None
) -> None:
    response = _login(client, "toto")

    assert response.status_code == 302
    cookie = _session_set_cookie(response)
    assert "httponly" in cookie
    assert "samesite=lax" in cookie
    assert f"max-age={config.SESSION_TIMEOUT}" in cookie
    # data/tests.toml has `https = false`
    assert "secure" not in cookie


def test_login__session_cookie_is_secure_on_https_instances(
    client: TestClient, login_throttle_reset: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config.CONFIG, "https", True)

    assert "; secure" in _session_set_cookie(_login(client, "toto"))


def test_logout__deletes_session_cookie(client: TestClient) -> None:
    response = client.get(
        "/admin/logout",
        cookies=generate_admin_session_cookies(),
        follow_redirects=False,
    )

    cookie = _session_set_cookie(response)
    assert "max-age=0" in cookie
    assert "httponly" in cookie


def test_login__throttles_an_ip_after_repeated_failures(
    client: TestClient, login_throttle_reset: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    for _ in range(admin.MAX_FAILED_LOGINS_PER_IP):
        assert _login(client, "wrong").status_code == 403

    calls: list[str] = []

    def _spy(pwd: str) -> bool:
        calls.append(pwd)
        return True

    monkeypatch.setattr(admin, "verify_password", _spy)

    # Even the right password is refused, and bcrypt never runs.
    response = _login(client, "toto")
    assert response.status_code == 429
    assert response.headers["retry-after"] == str(admin.LOGIN_LOCKOUT_SECONDS)
    assert "Too many failed login attempts" in response.text
    assert calls == []


def test_login__success_resets_the_ip_counter(
    client: TestClient, login_throttle_reset: None
) -> None:
    for _ in range(admin.MAX_FAILED_LOGINS_PER_IP - 1):
        _login(client, "wrong")

    assert _login(client, "toto").status_code == 302

    assert _login(client, "wrong").status_code == 403  # not yet throttled


def test_login__global_cap_throttles_distributed_guessing(
    client: TestClient, login_throttle_reset: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(admin, "MAX_FAILED_LOGINS_TOTAL", 3)
    for i in range(3):
        admin._record_failed_login(f"203.0.113.{i}")

    assert _login(client, "toto").status_code == 429


@pytest.mark.parametrize(
    "redirect,expected",
    [
        ("/admin/inbox", "/admin/inbox"),
        ("https://evil.example/", "/admin/stream"),
        ("//evil.example/", "/admin/stream"),
        ("/\\evil.example/", "/admin/stream"),
        ("javascript:alert(1)", "/admin/stream"),
    ],
)
def test_login__redirect_is_local_only(
    client: TestClient, login_throttle_reset: None, redirect: str, expected: str
) -> None:
    response = _login(client, "toto", redirect=redirect)

    assert response.status_code == 302
    assert response.headers["location"].endswith(expected)
    assert "evil.example" not in response.headers["location"]


def test_logout__invalidates_every_existing_session(client: TestClient) -> None:
    stolen = generate_admin_session_cookies()
    assert (
        client.get("/admin/new", cookies=stolen, follow_redirects=False).status_code
        == 200
    )

    client.get("/admin/logout", cookies=stolen, follow_redirects=False)

    # The cookie captured before logout is dead, on any device.
    response = client.get("/admin/new", cookies=stolen, follow_redirects=False)
    assert response.status_code == 302
    assert "/admin/login" in response.headers["location"]
    # ... and so is the public "am I the admin" check.
    assert not is_current_user_admin(_fake_request(stolen))


def test_session_without_generation_is_rejected(client: TestClient) -> None:
    legacy = {"session": config.session_serializer.dumps({"is_logged_in": True})}

    response = client.get("/admin/new", cookies=legacy, follow_redirects=False)

    assert response.status_code == 302


def test_login_after_logout_gets_a_working_session(
    client: TestClient, login_throttle_reset: None
) -> None:
    client.get(
        "/admin/logout",
        cookies=generate_admin_session_cookies(),
        follow_redirects=False,
    )

    response = _login(client, "toto")
    assert response.status_code == 302
    session = response.cookies["session"]

    assert client.get("/admin/new", cookies={"session": session}).status_code == 200


def _fake_request(cookies: dict[str, str]) -> Any:
    class _Request:
        pass

    request = _Request()
    request.cookies = cookies  # type: ignore[attr-defined]
    return request


def test_admin_new_does_not_import_remote_objects_without_csrf_token(
    client: TestClient, respx_mock: respx.MockRouter
) -> None:
    # A cross-site link carries the admin cookie (SameSite=Lax top-level GET)
    # but not the per-page CSRF token: it must not trigger a fetch or a write.
    url = "https://remote.example/o/1"
    route = respx_mock.get(url)
    for param in ("quote_of", "in_reply_to"):
        response = client.get(
            "/admin/new",
            params={param: url},
            cookies=generate_admin_session_cookies(),
        )
        assert response.status_code == 403
    assert not route.called


def test_admin_new_imports_remote_object_with_csrf_token(
    db: Session, client: TestClient, respx_mock: respx.MockRouter
) -> None:
    from activitypub.tests import factories
    from tests.utils import setup_remote_actor

    actor = factories.ActorFactory.from_remote_actor(
        factories.RemoteActorFactory(
            base_url="https://remote.example", username="toto", public_key="pk"
        )
    )
    note = factories.build_note_object(from_remote_actor=actor, content="quote me")
    respx_mock.get(note["id"]).mock(return_value=httpx.Response(200, json=note))
    setup_remote_actor(respx_mock, base_url="https://remote.example")

    response = client.get(
        "/admin/new",
        params={"quote_of": note["id"], "csrf_token": generate_csrf_token()},
        cookies=generate_admin_session_cookies(),
    )

    assert response.status_code == 200


def test_admin_new_refuses_object_served_under_another_id(
    client: TestClient, respx_mock: respx.MockRouter
) -> None:
    from activitypub.tests import factories
    from tests.utils import setup_remote_actor

    actor = factories.ActorFactory.from_remote_actor(setup_remote_actor(respx_mock))
    note = factories.build_note_object(from_remote_actor=actor)
    url = "https://remote.example/other/url"
    respx_mock.get(url).mock(return_value=httpx.Response(200, json=note))

    response = client.get(
        "/admin/new",
        params={"in_reply_to": url, "csrf_token": generate_csrf_token()},
        cookies=generate_admin_session_cookies(),
    )

    assert response.status_code == 400
