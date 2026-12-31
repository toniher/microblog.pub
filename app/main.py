import asyncio
import base64
import contextlib
import hashlib
import mimetypes
import os
import sys
import time
from datetime import datetime
from datetime import timezone
from io import BytesIO
from typing import Any
from typing import AsyncGenerator
from typing import MutableMapping
from typing import Type
from typing import TypeVar
from urllib.parse import quote

import fastapi
import httpx
import starlette
from asgiref.typing import ASGI3Application
from asgiref.typing import ASGIReceiveCallable
from asgiref.typing import ASGISendCallable
from asgiref.typing import Scope
from cachetools import LRUCache
from fastapi import BackgroundTasks
from fastapi import Depends
from fastapi import FastAPI
from fastapi import Form
from fastapi import Request
from fastapi import Response
from fastapi.exception_handlers import http_exception_handler
from fastapi.exceptions import HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.responses import PlainTextResponse
from fastapi.responses import RedirectResponse
from fastapi.responses import StreamingResponse
from fastapi.staticfiles import StaticFiles
from feedgen.feed import FeedGenerator  # type: ignore
from loguru import logger
from PIL import Image
from sqlalchemy import func
from sqlalchemy import select
from sqlalchemy.orm import joinedload
from starlette.background import BackgroundTask
from starlette.datastructures import Headers
from starlette.datastructures import MutableHeaders
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.requests import HTTPConnection
from starlette.responses import JSONResponse
from starlette.types import Message
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware  # type: ignore

import activitypub.models
from activitypub import activitypub as ap
from activitypub import boxes
from activitypub.activitypub import ActivityPubResponse
from activitypub.actor import LOCAL_ACTOR
from activitypub.actor import get_actors_metadata
from activitypub.actor import resolve_handle
from activitypub.actor import save_actor
from activitypub.boxes import public_outbox_objects_count
from activitypub.incoming_activities import new_ap_incoming_activity
from app import admin
from app import config
from app import http_client
from app import httpsig
from app import indieauth
from app import media
from app import micropub
from app import models
from app import templates
from app import webmentions
from app.config import ALIAS_URL_PREFIX
from app.config import BASE_URL
from app.config import DEBUG
from app.config import DOMAIN
from app.config import ID
from app.config import USER_AGENT
from app.config import USERNAME
from app.config import WEBFINGER_DOMAIN
from app.config import is_activitypub_requested
from app.config import verify_csrf_token
from app.customization import get_custom_router
from app.database import AsyncSession
from app.database import async_session
from app.database import get_db_session
from app.i18n import get_translations
from app.i18n import resolve_locale
from app.mastodon.errors import MastodonError
from app.mastodon.errors import mastodon_error_handler
from app.mastodon.oauth import router as mastodon_oauth_router
from app.mastodon.router import router as mastodon_router
from app.mastodon.scopes import has_scope
from app.mastodon.streaming import hub as mastodon_streaming_hub
from app.mastodon.streaming import router as mastodon_streaming_router
from app.redirect import redirect
from app.templates import is_current_user_admin
from app.uploads import UPLOAD_DIR
from app.utils import pagination
from app.utils.emoji import EMOJIS_BY_NAME
from app.utils.facepile import Face
from app.utils.facepile import WebmentionReply
from app.utils.facepile import merge_faces
from app.utils.highlight import HIGHLIGHT_CSS_HASH
from app.utils.url import InvalidURLError
from app.utils.url import check_url_async
from app.utils.url import is_local_url
from app.webfinger import get_remote_follow_template

# Sized in bytes (32 MiB per process; only images <1MB are cached), LRU so a
# newly popular image isn't evicted ahead of old hot ones. Keyed on
# (url, size, is_webp) rather than (url, size) so a non-webp client's entry
# can be served, and can no longer poison the slot a webp client would hit.
_RESIZED_CACHE: MutableMapping[tuple[str, int, bool], tuple[bytes, str, Any]] = (
    LRUCache(maxsize=32 * 1024 * 1024, getsizeof=lambda v: len(v[0]))
)


# TODO(ts):
# Next:
# - CustomMiddleware??? Check is issues with Starlette were resolved!!!
# - self-destruct + move support and actions/tasks for
# - doc for prune/move/delete
# - fix issue with followers from a blocked server (skip it?)
# - allow to share old notes
# - only show 10 most recent threads in DMs
# - prevent double accept/double follow
# - indieauth tweaks
# - support update post with history?


class CustomMiddleware:
    """Raw ASGI middleware as using starlette base middleware causes issues
    with both:
     - Jinja2: https://github.com/encode/starlette/issues/472
     - async SQLAlchemy: https://github.com/tiangolo/fastapi/issues/4719
    """

    def __init__(
        self,
        app: ASGI3Application,
    ) -> None:
        self.app = app

    async def __call__(
        self, scope: Scope, receive: ASGIReceiveCallable, send: ASGISendCallable
    ) -> None:
        # We only care about HTTP requests
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        response_details = {"status_code": None}
        start_time = time.perf_counter()
        request_id = os.urandom(8).hex()

        async def send_wrapper(message: Message) -> None:
            if message["type"] == "http.response.start":

                # Extract the HTTP response status code
                response_details["status_code"] = message["status"]

                # And add the security headers
                headers = MutableHeaders(scope=message)
                headers["X-Request-ID"] = request_id
                headers["x-powered-by"] = "microblogpub"
                headers["referrer-policy"] = (
                    "no-referrer, strict-origin-when-cross-origin"
                )
                headers["x-content-type-options"] = "nosniff"
                headers["x-xss-protection"] = "1; mode=block"
                headers["x-frame-options"] = "DENY"
                headers["permissions-policy"] = "interest-cohort=()"
                if scope["path"].startswith(("/proxy/media/", "/attachments/")):
                    # Remote/uploaded bytes: never run anything, even under a
                    # custom CSP (see media.safe_media_headers).
                    headers["content-security-policy"] = media.UNTRUSTED_MEDIA_CSP
                else:
                    headers["content-security-policy"] = (
                        (
                            f"default-src 'self'; "
                            f"style-src 'self' 'sha256-{HIGHLIGHT_CSS_HASH}'; "
                            f"frame-ancestors 'none'; base-uri 'self'; form-action 'self';"
                        )
                        if not config.CUSTOM_CONTENT_SECURITY_POLICY
                        else config.CUSTOM_CONTENT_SECURITY_POLICY.format(
                            HIGHLIGHT_CSS_HASH=HIGHLIGHT_CSS_HASH
                        )
                    )
                if not DEBUG:
                    headers["strict-transport-security"] = "max-age=63072000;"

            await send(message)  # type: ignore

        # Make loguru ouput the request ID on every log statement within
        # the request
        with logger.contextualize(request_id=request_id):
            client_host, client_port = scope["client"]  # type: ignore
            scheme = scope["scheme"]
            server_host, server_port = scope["server"]  # type: ignore
            request_method = scope["method"]
            request_path = scope["path"]
            headers = Headers(raw=scope["headers"])  # type: ignore
            user_agent = headers.get("user-agent")
            try:
                await self.app(scope, receive, send_wrapper)  # type: ignore
            finally:
                # One line per request (uvicorn's access log is disabled).
                elapsed_time = time.perf_counter() - start_time
                logger.info(
                    f"{client_host}:{client_port} - "
                    f"{request_method} "
                    f"{scheme}://{server_host}:{server_port}{request_path} - "
                    f'"{user_agent}" '
                    f"status_code={response_details['status_code']} "
                    f"{elapsed_time=:.2f}s"
                )

        return None


def _check_0rtt_early_data(conn: HTTPConnection) -> None:
    """Disable TLS1.3 0-RTT requests for non-GET.

    HTTPConnection, not Request: this is an app-level dependency (see the
    FastAPI(...) call below), so it also runs for WebSocket routes, where a
    Request-typed parameter cannot be resolved. WebSocket handshakes are GETs
    and carry no method worth guarding, so only http scopes are checked.
    """
    if conn.scope["type"] != "http":
        return
    if conn.headers.get("Early-Data", None) == "1" and conn.scope["method"] != "GET":
        raise fastapi.HTTPException(status_code=425, detail="Too early")


@contextlib.asynccontextmanager
async def _lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    yield
    # Before closing the HTTP client pool: the streaming pump may be mid-tick
    # inside a short-lived db session, and cancelling it first keeps shutdown
    # ordered.
    await mastodon_streaming_hub.aclose()
    await http_client.aclose_all()


app = FastAPI(
    docs_url=None,
    redoc_url=None,
    dependencies=[Depends(_check_0rtt_early_data)],
    lifespan=_lifespan,
)
app.mount(
    "/custom_emoji",
    StaticFiles(directory="data/custom_emoji"),
    name="custom_emoji",
)


class _CachedStaticFiles(StaticFiles):
    # CSS/JS are cache-busted via `?v={{ CSS_HASH }}`/`?v={{ JS_HASH }}`
    # (app/config.py), so a long max-age is safe: a content change gets a new
    # URL rather than invalidating this one.
    def file_response(
        self,
        full_path: str | os.PathLike[str],
        stat_result: os.stat_result,
        scope: MutableMapping[str, Any],
        status_code: int = 200,
    ) -> Response:
        response = super().file_response(full_path, stat_result, scope, status_code)
        response.headers.update(_add_cache_control(dict(response.headers), status_code))
        return response


app.mount("/static", _CachedStaticFiles(directory="app/static"), name="static")


@app.get("/img/{filename}")
def local_actor_image(filename: str) -> FileResponse:
    """Serve the local actor's avatar/header image and the favicon.

    A user-provided `data/<filename>` overrides the packaged
    `app/static/<filename>` default. Restricted to the known filenames so this
    can't be used to read arbitrary files. For the avatar/header, `profile.toml`
    (`icon_url` / `image_url`) takes priority upstream in `app/config.py` and,
    when set, points elsewhere so this route isn't used.
    """
    if filename not in (
        config.AVATAR_FILENAME,
        config.PROFILE_IMAGE_FILENAME,
        config.FAVICON_FILENAME,
    ):
        raise HTTPException(status_code=404)

    for path in (
        config.ROOT_DIR / "data" / filename,
        config.ROOT_DIR / "app" / "static" / filename,
    ):
        if path.is_file():
            return FileResponse(
                path,
                media_type=mimetypes.guess_type(filename)[0],
                headers={"Cache-Control": "max-age=31536000"},
            )

    raise HTTPException(status_code=404)


app.include_router(admin.router, prefix="/admin")
app.include_router(admin.unauthenticated_router, prefix="/admin")

# TODO: [REFACTOR] Most of this file's code is implementing the ActivityPub API. Move to its own router!!!
app.include_router(indieauth.router)
app.include_router(micropub.router)
app.include_router(webmentions.router)
app.include_router(mastodon_oauth_router)
app.include_router(mastodon_router)
app.include_router(mastodon_streaming_router)
config.load_custom_routes()
if custom_router := get_custom_router():
    app.include_router(custom_router)

# XXX: order matters, the proxy middleware needs to be last
# Typechecks disabled due to https://github.com/encode/starlette/discussions/2451
app.add_middleware(CustomMiddleware)  # type: ignore
# Mastodon client apps (Elk, Phanpy…) run in the browser and need CORS; tokens
# are sent as `Authorization: Bearer`, never cookies, so credentials stay off.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=[
        "Authorization",
        "Content-Type",
        "Idempotency-Key",
        "X-Requested-With",
    ],
    expose_headers=[
        "Link",
        "X-RateLimit-Limit",
        "X-RateLimit-Remaining",
        "X-RateLimit-Reset",
    ],
)
if "*" in config.CONFIG.trusted_hosts:
    logger.warning(
        'trusted_hosts contains "*": X-Forwarded-For can be spoofed by clients, '
        "which bypasses the login throttle. List your reverse proxy's address instead."
    )
app.add_middleware(ProxyHeadersMiddleware, trusted_hosts=config.CONFIG.trusted_hosts)  # type: ignore

app.add_exception_handler(MastodonError, mastodon_error_handler)  # type: ignore

logger.configure(extra={"request_id": "no_req_id"})
logger.remove()
logger_format = (
    "<green>{time:YYYY-MM-DD HH:mm:ss.SSS}</green> | "
    "<level>{level: <8}</level> | "
    "<cyan>{name}</cyan>:<cyan>{function}</cyan>:<cyan>{line}</cyan> | "
    "{extra[request_id]} - <level>{message}</level>"
)
logger.add(sys.stdout, format=logger_format, level="DEBUG" if DEBUG else "INFO")


@app.exception_handler(StarletteHTTPException)
async def custom_http_exception_handler(
    request: Request,
    exc: StarletteHTTPException,
) -> templates.TemplateResponse | JSONResponse | Response:
    accept_value = request.headers.get("accept")
    if (
        accept_value
        and accept_value.startswith("text/html")
        and 400 <= exc.status_code < 600
    ):
        async with async_session() as db_session:
            # Translated against the visitor's negotiated locale, like the
            # page it's rendered into -- not `gettext_default`, which is
            # pinned to the instance locale. `exc.detail` is passed through
            # untouched: it already arrives translated from its raiser.
            translations = get_translations(resolve_locale(request))
            title = (
                {
                    404: translations.gettext("Oops, nothing to see here"),
                    500: translations.gettext("Oops, something went wrong"),
                }
            ).get(exc.status_code, exc.detail)
            try:
                return await templates.render_template(
                    db_session,
                    request,
                    "error.html",
                    {"title": title},
                    status_code=exc.status_code,
                )
            finally:
                await db_session.close()
    return await http_exception_handler(request, exc)


async def _render_outbox_object_list(
    request: Request,
    db_session: AsyncSession,
    page: int | None,
    ap_type_filter: Any,
    template: str,
    pinned_first: bool = False,
) -> templates.TemplateResponse:
    """Paginated public outbox listing (the homepage and /articles)."""
    page = page or 1
    q = select(activitypub.models.OutboxObject).where(
        activitypub.models.OutboxObject.visibility == ap.VisibilityEnum.PUBLIC,
        activitypub.models.OutboxObject.is_deleted.is_(False),
        activitypub.models.OutboxObject.is_hidden_from_homepage.is_(False),
        ap_type_filter,
    )
    page_size = 20
    page_offset = (page - 1) * page_size

    if pinned_first:
        q = q.order_by(activitypub.models.OutboxObject.is_pinned.desc())

    # Fetch one extra row instead of a separate `COUNT(*)` to know whether a
    # next page exists -- avoids a second full-table scan of the same
    # `WHERE` on every page load.
    outbox_objects_result = await db_session.scalars(
        q.options(
            joinedload(
                activitypub.models.OutboxObject.outbox_object_attachments
            ).options(joinedload(activitypub.models.OutboxObjectAttachment.upload)),
            joinedload(activitypub.models.OutboxObject.relates_to_inbox_object).options(
                joinedload(activitypub.models.InboxObject.actor),
            ),
            joinedload(
                activitypub.models.OutboxObject.relates_to_outbox_object
            ).options(
                joinedload(
                    activitypub.models.OutboxObject.outbox_object_attachments
                ).options(joinedload(activitypub.models.OutboxObjectAttachment.upload)),
            ),
        )
        .order_by(activitypub.models.OutboxObject.ap_published_at.desc())
        .offset(page_offset)
        .limit(page_size + 1)
    )
    outbox_objects = outbox_objects_result.unique().all()
    has_next_page = len(outbox_objects) > page_size
    outbox_objects = outbox_objects[:page_size]

    return await templates.render_template(
        db_session,
        request,
        template,
        {
            "request": request,
            "objects": outbox_objects,
            "current_page": page,
            "has_next_page": has_next_page,
            "has_previous_page": page > 1,
        },
    )


@app.get(config.NavBarItems.NOTES_PATH, response_model=None)
async def index(
    request: Request,
    db_session: AsyncSession = Depends(get_db_session),
    page: int | None = None,
) -> templates.TemplateResponse | ActivityPubResponse:
    if is_activitypub_requested(request):

        return ActivityPubResponse(LOCAL_ACTOR.ap_actor)

    return await _render_outbox_object_list(
        request,
        db_session,
        page,
        activitypub.models.OutboxObject.ap_type.in_(
            ["Announce", "Note", "Video", "Question"]
        ),
        "index.html",
        pinned_first=True,
    )


@app.get("/articles", response_model=None)
async def articles(
    request: Request,
    db_session: AsyncSession = Depends(get_db_session),
    _: httpsig.HTTPSigInfo = Depends(httpsig.httpsig_checker),
    page: int | None = None,
) -> templates.TemplateResponse | ActivityPubResponse:
    # TODO: special ActivityPub collection for Article

    return await _render_outbox_object_list(
        request,
        db_session,
        page,
        activitypub.models.OutboxObject.ap_type == "Article",
        "articles.html",
    )


@app.get("/about")
async def about(
    request: Request,
    db_session: AsyncSession = Depends(get_db_session),
) -> templates.TemplateResponse:
    posts_count = await public_outbox_objects_count(db_session)
    articles_count = await db_session.scalar(
        select(func.count(activitypub.models.OutboxObject.id)).where(
            activitypub.models.OutboxObject.visibility == ap.VisibilityEnum.PUBLIC,
            activitypub.models.OutboxObject.is_deleted.is_(False),
            activitypub.models.OutboxObject.ap_type == "Article",
        )
    )
    followers_count = await db_session.scalar(
        select(func.count(activitypub.models.Follower.id))
    )
    following_count = await db_session.scalar(
        select(func.count(activitypub.models.Following.id))
    )
    return await templates.render_template(
        db_session,
        request,
        "about.html",
        {
            "request": request,
            "about_html": config.ABOUT_HTML,
            "posts_count": posts_count,
            "articles_count": articles_count,
            "followers_count": followers_count,
            "following_count": following_count,
            "contact_email": config.CONTACT_EMAIL,
        },
    )


_FollowX = TypeVar(
    "_FollowX", activitypub.models.Following, activitypub.models.Follower
)


async def _build_followx_collection(
    db_session: AsyncSession,
    model_cls: Type[_FollowX],
    path: str,
    page: bool | None,
    next_cursor: str | None,
) -> ap.RawObject:
    if not page and not next_cursor:
        # `totalItems` belongs to the OrderedCollection only — the
        # OrderedCollectionPage built below never carries it, so the COUNT
        # stays inside this branch.
        total_items = await db_session.scalar(select(func.count(model_cls.id)))
        return {
            "@context": ap.AS_CTX,
            "id": ID + path,
            "first": ID + path + "?page=true",
            "type": "OrderedCollection",
            "totalItems": total_items,
        }

    q = select(model_cls).order_by(model_cls.created_at.desc())
    if next_cursor:
        q = q.where(model_cls.created_at < pagination.decode_cursor(next_cursor))
    q = q.limit(20)

    items = [followx for followx in (await db_session.scalars(q)).all()]
    next_cursor = None
    if (
        items
        and (
            # Existence probe, not a tally: a `limit(1)` stops at the first older
            # row where a COUNT would walk every one of them.
            await db_session.scalar(
                select(model_cls.id)
                .where(model_cls.created_at < items[-1].created_at)
                .limit(1)
            )
        )
        is not None
    ):
        next_cursor = pagination.encode_cursor(items[-1].created_at)

    collection_page = {
        "@context": ap.AS_CTX,
        "id": (
            ID + path + "?page=true"
            if not next_cursor
            else ID + path + f"?next_cursor={next_cursor}"
        ),
        "partOf": ID + path,
        "type": "OrderedCollectionPage",
        "orderedItems": [item.ap_actor_id for item in items],
    }
    if next_cursor:
        collection_page["next"] = ID + path + f"?next_cursor={next_cursor}"

    return collection_page


async def _empty_followx_collection(
    db_session: AsyncSession,
    model_cls: Type[activitypub.models.Following | activitypub.models.Follower],
    path: str,
) -> ap.RawObject:
    total_items = await db_session.scalar(select(func.count(model_cls.id)))
    return {
        "@context": ap.AS_CTX,
        "id": ID + path,
        "type": "OrderedCollection",
        "totalItems": total_items,
    }


@app.get("/followers", response_model=None)
async def followers(
    request: Request,
    page: bool | None = None,
    next_cursor: str | None = None,
    prev_cursor: str | None = None,
    db_session: AsyncSession = Depends(get_db_session),
    _: httpsig.HTTPSigInfo = Depends(httpsig.httpsig_checker),
) -> ActivityPubResponse | templates.TemplateResponse:
    if is_activitypub_requested(request):
        maybe_access_token_info = await indieauth.check_access_token(
            request,
            db_session,
        )

        if config.HIDES_FOLLOWERS and not maybe_access_token_info:
            return ActivityPubResponse(
                await _empty_followx_collection(
                    db_session=db_session,
                    model_cls=activitypub.models.Follower,
                    path="/followers",
                )
            )
        else:
            return ActivityPubResponse(
                await _build_followx_collection(
                    db_session=db_session,
                    model_cls=activitypub.models.Follower,
                    path="/followers",
                    page=page,
                    next_cursor=next_cursor,
                )
            )

    if config.HIDES_FOLLOWERS and not is_current_user_admin(request):
        raise HTTPException(status_code=404)

    # We only show the most recent 100 followers on the public website
    followers_result = await db_session.scalars(
        select(activitypub.models.Follower)
        .options(joinedload(activitypub.models.Follower.actor))
        .order_by(activitypub.models.Follower.created_at.desc())
        .limit(100)
    )
    followers = followers_result.unique().all()

    actors_metadata = {}
    if is_current_user_admin(request):
        actors_metadata = await get_actors_metadata(
            db_session,
            [f.actor for f in followers],
        )

    return await templates.render_template(
        db_session,
        request,
        "followers.html",
        {"followers": followers, "actors_metadata": actors_metadata},
    )


@app.get("/following", response_model=None)
async def following(
    request: Request,
    page: bool | None = None,
    next_cursor: str | None = None,
    prev_cursor: str | None = None,
    db_session: AsyncSession = Depends(get_db_session),
    _: httpsig.HTTPSigInfo = Depends(httpsig.httpsig_checker),
) -> ActivityPubResponse | templates.TemplateResponse:
    if is_activitypub_requested(request):
        maybe_access_token_info = await indieauth.check_access_token(
            request,
            db_session,
        )

        if config.HIDES_FOLLOWING and not maybe_access_token_info:
            return ActivityPubResponse(
                await _empty_followx_collection(
                    db_session=db_session,
                    model_cls=activitypub.models.Following,
                    path="/following",
                )
            )
        else:
            return ActivityPubResponse(
                await _build_followx_collection(
                    db_session=db_session,
                    model_cls=activitypub.models.Following,
                    path="/following",
                    page=page,
                    next_cursor=next_cursor,
                )
            )

    if config.HIDES_FOLLOWING and not is_current_user_admin(request):
        raise HTTPException(status_code=404)

    # We only show the most recent 100 follows on the public website
    following = (
        (
            await db_session.scalars(
                select(activitypub.models.Following)
                .options(joinedload(activitypub.models.Following.actor))
                .order_by(activitypub.models.Following.created_at.desc())
                .limit(100)
            )
        )
        .unique()
        .all()
    )

    actors_metadata = {}
    if is_current_user_admin(request):
        actors_metadata = await get_actors_metadata(
            db_session,
            [f.actor for f in following],
        )

    return await templates.render_template(
        db_session,
        request,
        "following.html",
        {
            "following": following,
            "actors_metadata": actors_metadata,
        },
    )


@app.get("/outbox")
async def outbox(
    request: Request,
    db_session: AsyncSession = Depends(get_db_session),
    _: httpsig.HTTPSigInfo = Depends(httpsig.httpsig_checker),
) -> ActivityPubResponse:
    maybe_access_token_info = await indieauth.check_access_token(
        request,
        db_session,
    )
    post_types = ["Create", "Note", "Article", "Announce"]
    public_only = not (
        maybe_access_token_info and has_scope(maybe_access_token_info, "read:statuses")
    )
    outbox_objects = await boxes.fetch_outbox(
        db_session, post_types, public_only=public_only
    )
    return ActivityPubResponse(
        {
            "@context": ap.AS_EXTENDED_CTX,
            "id": f"{ID}/outbox",
            "type": "OrderedCollection",
            "totalItems": len(outbox_objects),
            "orderedItems": [
                ap.remove_context(
                    ap.wrap_object_if_needed(boxes.with_interaction_collections(a))
                )
                for a in outbox_objects
            ],
        }
    )


@app.post("/outbox")
async def post_outbox(
    request: Request,
    db_session: AsyncSession = Depends(get_db_session),
    access_token_info: indieauth.AccessTokenInfo = Depends(
        indieauth.enforce_access_token
    ),
) -> ActivityPubResponse:
    # Micropub's `create` or Mastodon's `write:statuses`: a token granted for
    # e.g. media uploads or push must not publish as the owner.
    if "create" not in access_token_info.scopes and not has_scope(
        access_token_info, "write:statuses"
    ):
        raise HTTPException(status_code=403, detail="Insufficient scope")
    payload = await request.json()
    logger.info(f"{payload=}")

    if payload.get("type") == "Create":
        if payload.get("actor") != ID:
            raise HTTPException(status_code=403, detail="Actor mismatch")
        obj = payload["object"]

        to_and_cc = obj.get("to", []) + obj.get("cc", [])
        if ap.AS_PUBLIC in obj.get("to", []) and ID + "/followers" in to_and_cc:
            visibility = ap.VisibilityEnum.PUBLIC
        elif ap.AS_PUBLIC in to_and_cc and ID + "/followers" in to_and_cc:
            visibility = ap.VisibilityEnum.UNLISTED
        else:
            visibility = ap.VisibilityEnum.DIRECT

        object_id, outbox_object = await boxes.send_create(
            db_session,
            ap_type=obj["type"],
            source=obj["content"],
            uploads=[],
            in_reply_to=obj.get("inReplyTo"),
            visibility=visibility,
            content_warning=obj.get("summary"),
            is_sensitive=obj.get("sensitive", False),
            quote_of=obj.get("quote"),
        )
    else:
        raise ValueError("TODO")

    return ActivityPubResponse(
        outbox_object.ap_object,
        status_code=201,
        headers={"Location": boxes.outbox_object_id(object_id)},
    )


@app.get("/featured")
async def featured(
    db_session: AsyncSession = Depends(get_db_session),
    _: httpsig.HTTPSigInfo = Depends(httpsig.httpsig_checker),
) -> ActivityPubResponse:
    outbox_objects = (
        await db_session.scalars(
            select(activitypub.models.OutboxObject)
            .filter(
                activitypub.models.OutboxObject.visibility == ap.VisibilityEnum.PUBLIC,
                activitypub.models.OutboxObject.is_deleted.is_(False),
                activitypub.models.OutboxObject.is_pinned.is_(True),
            )
            .order_by(activitypub.models.OutboxObject.ap_published_at.desc())
            .limit(activitypub.models.MAX_PINNED_OBJECTS)
        )
    ).all()
    return ActivityPubResponse(
        {
            "@context": ap.AS_EXTENDED_CTX,
            "id": f"{ID}/featured",
            "type": "OrderedCollection",
            "totalItems": len(outbox_objects),
            "orderedItems": [
                ap.remove_context(boxes.with_interaction_collections(a))
                for a in outbox_objects
            ],
        }
    )


@app.get("/featured_tags")
async def featured_tags(
    _: httpsig.HTTPSigInfo = Depends(httpsig.httpsig_checker),
) -> ActivityPubResponse:
    """The hashtags pinned to the profile, as Mastodon's `toot:featuredTags`
    collection (a flat `Collection` of `Hashtag` objects, not an ordered one).

    Same source as the client API's `GET /api/v1/featured_tags`: the
    `featured_tags` list in `data/profile.toml`, read at request time and
    normalized the same way `serialize_featured_tags` does it.
    """
    items = [
        {
            "type": "Hashtag",
            "href": f"{BASE_URL}/t/{tag}",
            "name": f"#{tag}",
        }
        for tag in (raw_tag.lstrip("#").lower() for raw_tag in config.FEATURED_TAGS)
    ]
    return ActivityPubResponse(
        {
            "@context": ap.AS_EXTENDED_CTX,
            "id": f"{ID}/featured_tags",
            "type": "Collection",
            "totalItems": len(items),
            "items": items,
        }
    )


async def _check_outbox_object_acl(
    request: Request,
    db_session: AsyncSession,
    ap_object: activitypub.models.OutboxObject,
    httpsig_info: httpsig.HTTPSigInfo,
) -> None:
    if templates.is_current_user_admin(request):
        return None

    maybe_access_token_info = await indieauth.check_access_token(
        request,
        db_session,
    )
    if maybe_access_token_info and has_scope(maybe_access_token_info, "read:statuses"):
        return None

    if ap_object.visibility in [
        ap.VisibilityEnum.PUBLIC,
        ap.VisibilityEnum.UNLISTED,
    ]:
        return None

    elif ap_object.visibility == ap.VisibilityEnum.FOLLOWERS_ONLY:
        # Is the signing actor a follower?
        followers = await boxes.fetch_actor_collection(
            db_session, BASE_URL + "/followers"
        )
        if httpsig_info.signed_by_ap_actor_id in [actor.ap_id for actor in followers]:
            return None

    elif ap_object.visibility == ap.VisibilityEnum.DIRECT:
        # Is the signing actor targeted in the object audience?
        audience = ap_object.ap_object.get("to", []) + ap_object.ap_object.get("cc", [])
        if httpsig_info.signed_by_ap_actor_id in audience:
            return None

    raise HTTPException(status_code=404)


async def _fetch_likes(
    db_session: AsyncSession,
    outbox_object: activitypub.models.OutboxObject,
) -> list[activitypub.models.InboxObject]:
    return list(
        (
            await db_session.scalars(
                select(activitypub.models.InboxObject)
                .where(
                    activitypub.models.InboxObject.ap_type == "Like",
                    activitypub.models.InboxObject.activity_object_ap_id
                    == outbox_object.ap_id,
                    activitypub.models.InboxObject.is_deleted.is_(False),
                )
                .options(joinedload(activitypub.models.InboxObject.actor))
                .order_by(activitypub.models.InboxObject.ap_published_at.desc())
                .limit(10)
            )
        )
        .unique()
        .all()
    )


async def _fetch_shares(
    db_session: AsyncSession,
    outbox_object: activitypub.models.OutboxObject,
) -> list[activitypub.models.InboxObject]:
    return list(
        (
            await db_session.scalars(
                select(activitypub.models.InboxObject)
                .filter(
                    activitypub.models.InboxObject.ap_type == "Announce",
                    activitypub.models.InboxObject.activity_object_ap_id
                    == outbox_object.ap_id,
                    activitypub.models.InboxObject.is_deleted.is_(False),
                )
                .options(joinedload(activitypub.models.InboxObject.actor))
                .order_by(activitypub.models.InboxObject.ap_published_at.desc())
                .limit(10)
            )
        )
        .unique()
        .all()
    )


async def _fetch_webmentions(
    db_session: AsyncSession,
    outbox_object: activitypub.models.OutboxObject,
) -> list[models.Webmention]:
    return list(
        (
            await db_session.scalars(
                select(models.Webmention)
                .filter(
                    models.Webmention.outbox_object_id == outbox_object.id,
                    models.Webmention.is_deleted.is_(False),
                )
                .limit(50)
            )
        ).all()
    )


@app.get("/o/{public_id}", response_model=None)
async def outbox_by_public_id(
    public_id: str,
    request: Request,
    db_session: AsyncSession = Depends(get_db_session),
    httpsig_info: httpsig.HTTPSigInfo = Depends(httpsig.httpsig_checker),
) -> ActivityPubResponse | templates.TemplateResponse | RedirectResponse:
    maybe_object = (
        (
            await db_session.execute(
                select(activitypub.models.OutboxObject)
                .options(
                    joinedload(
                        activitypub.models.OutboxObject.outbox_object_attachments
                    ).options(
                        joinedload(activitypub.models.OutboxObjectAttachment.upload)
                    )
                )
                .where(
                    activitypub.models.OutboxObject.public_id == public_id,
                    activitypub.models.OutboxObject.is_deleted.is_(False),
                )
            )
        )
        .unique()
        .scalar_one_or_none()
    )
    if not maybe_object:
        raise HTTPException(status_code=404)

    await _check_outbox_object_acl(request, db_session, maybe_object, httpsig_info)

    if is_activitypub_requested(request):
        return ActivityPubResponse(
            await boxes.fetch_ap_object_with_collections(db_session, maybe_object)
        )

    # A QuoteAuthorization "stamp" has no HTML rendering --
    # `utils.display_object`'s type guard doesn't know it -- so a browser
    # hitting its permalink gets a 404 rather than a blank page.
    if maybe_object.ap_type == "QuoteAuthorization":
        raise HTTPException(status_code=404)

    # Only redirect when a canonical URL other than this one exists -- a
    # plain note's `url` *is* `/o/{public_id}`, so an unconditional redirect
    # here would loop.
    if maybe_object.alias:
        return RedirectResponse(maybe_object.url, status_code=301)  # type: ignore

    if maybe_object.ap_type == "Article":
        return RedirectResponse(
            f"{BASE_URL}/articles/{public_id[:7]}/{maybe_object.slug}",
            status_code=301,
        )

    return await _render_outbox_object_page(request, db_session, maybe_object)


def _filter_webmentions(
    webmentions: list[models.Webmention],
) -> list[models.Webmention]:
    return [
        wm
        for wm in webmentions
        if wm.webmention_type
        not in [
            models.WebmentionType.LIKE,
            models.WebmentionType.REPOST,
            models.WebmentionType.REPLY,
        ]
    ]


def _merge_faces_from_inbox_object_and_webmentions(
    inbox_objects: list[activitypub.models.InboxObject],
    webmentions: list[models.Webmention],
    webmention_type: models.WebmentionType,
) -> list[Face]:
    wm_faces = []
    for wm in webmentions:
        if wm.webmention_type != webmention_type:
            continue
        if face := Face.from_webmention(wm):
            wm_faces.append(face)

    return merge_faces(
        [Face.from_inbox_object(obj) for obj in inbox_objects] + wm_faces
    )


def _merge_replies(
    reply_tree_node: boxes.ReplyTreeNode,
    webmentions: list[models.Webmention],
) -> boxes.ReplyTreeNode:
    # TODO: return None as we update the object in place
    webmention_replies = []
    for wm in [
        wm for wm in webmentions if wm.webmention_type == models.WebmentionType.REPLY
    ]:
        if rep := WebmentionReply.from_webmention(wm):
            webmention_replies.append(
                boxes.ReplyTreeNode(
                    ap_object=None,
                    wm_reply=rep,
                    is_requested=False,
                    children=[],
                )
            )

    reply_tree_node.children = sorted(
        reply_tree_node.children + webmention_replies,
        key=lambda node: node.published_at,
        reverse=True,
    )
    return reply_tree_node


async def _render_outbox_object_page(
    request: Request,
    db_session: AsyncSession,
    obj: activitypub.models.OutboxObject,
) -> templates.TemplateResponse:
    replies_tree = await boxes.get_replies_tree(
        db_session,
        obj,
        is_current_user_admin=is_current_user_admin(request),
    )

    webmentions = await _fetch_webmentions(db_session, obj)
    likes = await _fetch_likes(db_session, obj)
    shares = await _fetch_shares(db_session, obj)
    quoted_object = await boxes.get_quoted_object_for_display(db_session, obj)
    return await templates.render_template(
        db_session,
        request,
        "object.html",
        {
            "replies_tree": _merge_replies(replies_tree, webmentions),
            "outbox_object": obj,
            "quoted_object": quoted_object,
            "likes": _merge_faces_from_inbox_object_and_webmentions(
                likes,
                webmentions,
                models.WebmentionType.LIKE,
            ),
            "shares": _merge_faces_from_inbox_object_and_webmentions(
                shares,
                webmentions,
                models.WebmentionType.REPOST,
            ),
            "webmentions": _filter_webmentions(webmentions),
        },
    )


@app.get(f"/{ALIAS_URL_PREFIX}/{{alias}}", response_model=None)
async def outbox_by_alias(
    alias: str,
    request: Request,
    db_session: AsyncSession = Depends(get_db_session),
    httpsig_info: httpsig.HTTPSigInfo = Depends(httpsig.httpsig_checker),
) -> ActivityPubResponse | templates.TemplateResponse:
    maybe_object = await boxes.get_outbox_object_by_alias(db_session, alias)
    if not maybe_object:
        raise HTTPException(status_code=404)

    await _check_outbox_object_acl(request, db_session, maybe_object, httpsig_info)

    if is_activitypub_requested(request):
        return ActivityPubResponse(
            await boxes.fetch_ap_object_with_collections(db_session, maybe_object)
        )

    if maybe_object.ap_type == "QuoteAuthorization":
        raise HTTPException(status_code=404)

    return await _render_outbox_object_page(request, db_session, maybe_object)


@app.get("/articles/{short_id}/{slug}", response_model=None)
async def article_by_slug(
    short_id: str,
    slug: str,
    request: Request,
    db_session: AsyncSession = Depends(get_db_session),
    httpsig_info: httpsig.HTTPSigInfo = Depends(httpsig.httpsig_checker),
) -> ActivityPubResponse | templates.TemplateResponse | RedirectResponse:
    maybe_object = await boxes.get_outbox_object_by_slug_and_short_id(
        db_session, slug, short_id
    )
    if not maybe_object:
        raise HTTPException(status_code=404)

    await _check_outbox_object_acl(request, db_session, maybe_object, httpsig_info)

    if is_activitypub_requested(request):
        return ActivityPubResponse(
            await boxes.fetch_ap_object_with_collections(db_session, maybe_object)
        )

    # An aliased Article's legacy /articles/... URL redirects to the alias.
    if maybe_object.alias:
        return RedirectResponse(maybe_object.url, status_code=301)  # type: ignore

    return await _render_outbox_object_page(request, db_session, maybe_object)


@app.get("/o/{public_id}/activity")
async def outbox_activity_by_public_id(
    public_id: str,
    request: Request,
    db_session: AsyncSession = Depends(get_db_session),
    httpsig_info: httpsig.HTTPSigInfo = Depends(httpsig.httpsig_checker),
) -> ActivityPubResponse:
    maybe_object = (
        await db_session.execute(
            select(activitypub.models.OutboxObject).where(
                activitypub.models.OutboxObject.public_id == public_id,
                activitypub.models.OutboxObject.is_deleted.is_(False),
            )
        )
    ).scalar_one_or_none()
    if not maybe_object:
        raise HTTPException(status_code=404)

    await _check_outbox_object_acl(request, db_session, maybe_object, httpsig_info)

    return ActivityPubResponse(
        ap.wrap_object(
            await boxes.fetch_ap_object_with_collections(db_session, maybe_object)
        )
    )


async def _get_outbox_object_for_ap_collection(
    public_id: str,
    request: Request,
    db_session: AsyncSession,
    httpsig_info: httpsig.HTTPSigInfo,
) -> activitypub.models.OutboxObject:
    """Shared lookup for the per-object `replies`/`likes`/`shares` collections."""
    maybe_object = (
        await db_session.execute(
            select(activitypub.models.OutboxObject).where(
                activitypub.models.OutboxObject.public_id == public_id,
                activitypub.models.OutboxObject.is_deleted.is_(False),
            )
        )
    ).scalar_one_or_none()
    if not maybe_object:
        raise HTTPException(status_code=404)

    await _check_outbox_object_acl(request, db_session, maybe_object, httpsig_info)

    return maybe_object


@app.get("/o/{public_id}/replies")
async def outbox_object_replies(
    public_id: str,
    request: Request,
    db_session: AsyncSession = Depends(get_db_session),
    httpsig_info: httpsig.HTTPSigInfo = Depends(httpsig.httpsig_checker),
) -> ActivityPubResponse:
    """The direct replies to a local object, as the `replies` collection
    advertised on the object itself.

    Mastodon dereferences this when it discovers one of our posts out of context
    (a boost, a search, a link) to rebuild the thread around it. Unpaginated,
    like the other collections here: it holds the most recent
    `REPLIES_COLLECTION_LIMIT` direct replies.
    """
    outbox_object = await _get_outbox_object_for_ap_collection(
        public_id, request, db_session, httpsig_info
    )
    items = await boxes.fetch_direct_replies_ap_ids(db_session, outbox_object)
    return ActivityPubResponse(
        {
            "@context": ap.AS_EXTENDED_CTX,
            "id": f"{outbox_object.ap_id}/replies",
            "type": "Collection",
            "totalItems": outbox_object.replies_count,
            "items": items,
        }
    )


@app.get("/o/{public_id}/likes")
async def outbox_object_likes(
    public_id: str,
    request: Request,
    db_session: AsyncSession = Depends(get_db_session),
    httpsig_info: httpsig.HTTPSigInfo = Depends(httpsig.httpsig_checker),
) -> ActivityPubResponse:
    """The `likes` collection of a local object: the advertised count only, no
    items — same as what Mastodon serves."""
    outbox_object = await _get_outbox_object_for_ap_collection(
        public_id, request, db_session, httpsig_info
    )
    return ActivityPubResponse(
        {
            "@context": ap.AS_EXTENDED_CTX,
            "id": f"{outbox_object.ap_id}/likes",
            "type": "Collection",
            "totalItems": outbox_object.likes_count,
        }
    )


@app.get("/o/{public_id}/shares")
async def outbox_object_shares(
    public_id: str,
    request: Request,
    db_session: AsyncSession = Depends(get_db_session),
    httpsig_info: httpsig.HTTPSigInfo = Depends(httpsig.httpsig_checker),
) -> ActivityPubResponse:
    """The `shares` (boosts) collection of a local object: the advertised count
    only, no items — same as what Mastodon serves."""
    outbox_object = await _get_outbox_object_for_ap_collection(
        public_id, request, db_session, httpsig_info
    )
    return ActivityPubResponse(
        {
            "@context": ap.AS_EXTENDED_CTX,
            "id": f"{outbox_object.ap_id}/shares",
            "type": "Collection",
            "totalItems": outbox_object.announces_count,
        }
    )


@app.get("/t/{tag}", response_model=None)
async def tag_by_name(
    tag: str,
    request: Request,
    db_session: AsyncSession = Depends(get_db_session),
    _: httpsig.HTTPSigInfo = Depends(httpsig.httpsig_checker),
) -> ActivityPubResponse | templates.TemplateResponse:
    where = [
        activitypub.models.TaggedOutboxObject.tag == tag.lower(),
        activitypub.models.OutboxObject.visibility == ap.VisibilityEnum.PUBLIC,
        activitypub.models.OutboxObject.is_deleted.is_(False),
    ]
    if is_activitypub_requested(request):
        # Only the AP collection reports `totalItems`; the HTML branch below
        # derives its 404 from the objects it fetches anyway, so this JOINed
        # COUNT stays inside the branch that needs it.
        tagged_count = await db_session.scalar(
            select(func.count(activitypub.models.OutboxObject.id))
            .join(activitypub.models.TaggedOutboxObject)
            .where(*where)
        )
        if not tagged_count:
            raise HTTPException(status_code=404)

        outbox_object_ids = await db_session.execute(
            select(activitypub.models.OutboxObject.ap_id)
            .join(
                activitypub.models.TaggedOutboxObject,
                activitypub.models.TaggedOutboxObject.outbox_object_id
                == activitypub.models.OutboxObject.id,
            )
            .where(*where)
            .order_by(activitypub.models.OutboxObject.ap_published_at.desc())
            .limit(20)
        )
        return ActivityPubResponse(
            {
                "@context": ap.AS_CTX,
                "id": BASE_URL + f"/t/{tag.lower()}",
                "type": "OrderedCollection",
                "totalItems": tagged_count,
                "orderedItems": [
                    outbox_object.ap_id for outbox_object in outbox_object_ids
                ],
            }
        )

    outbox_objects_result = await db_session.scalars(
        select(activitypub.models.OutboxObject)
        .where(*where)
        .join(
            activitypub.models.TaggedOutboxObject,
            activitypub.models.TaggedOutboxObject.outbox_object_id
            == activitypub.models.OutboxObject.id,
        )
        .options(
            joinedload(
                activitypub.models.OutboxObject.outbox_object_attachments
            ).options(joinedload(activitypub.models.OutboxObjectAttachment.upload))
        )
        .order_by(activitypub.models.OutboxObject.ap_published_at.desc())
        .limit(20)
    )
    outbox_objects = outbox_objects_result.unique().all()

    return await templates.render_template(
        db_session,
        request,
        "index.html",
        {
            "request": request,
            "objects": outbox_objects,
        },
        status_code=200 if len(outbox_objects) else 404,
    )


@app.get("/e/{name}")
def emoji_by_name(name: str) -> ActivityPubResponse:
    try:
        emoji = EMOJIS_BY_NAME[f":{name}:"]
    except KeyError:
        raise HTTPException(status_code=404)

    return ActivityPubResponse({"@context": ap.AS_EXTENDED_CTX, **emoji})


@app.get("/inbox")
async def get_inbox(
    request: Request,
    db_session: AsyncSession = Depends(get_db_session),
    access_token_info: indieauth.AccessTokenInfo = Depends(
        indieauth.enforce_access_token
    ),
    page: bool | None = None,
    next_cursor: str | None = None,
) -> ActivityPubResponse:
    if not has_scope(access_token_info, "read:statuses"):
        raise HTTPException(status_code=403, detail="Insufficient scope")
    where = [
        activitypub.models.InboxObject.ap_type.in_(
            ["Create", "Follow", "Like", "Announce", "Undo", "Update"]
        )
    ]
    if not page and not next_cursor:
        total_items = await db_session.scalar(
            select(func.count(activitypub.models.InboxObject.id)).where(*where)
        )
        return ActivityPubResponse(
            {
                "@context": ap.AS_CTX,
                "id": ID + "/inbox",
                "first": ID + "/inbox?page=true",
                "type": "OrderedCollection",
                "totalItems": total_items,
            }
        )

    # Paged on the primary key (insertion order, like `created_at`, which has
    # no index); one extra row tells whether there's a next page.
    q = (
        select(activitypub.models.InboxObject)
        .where(*where)
        .order_by(activitypub.models.InboxObject.id.desc())
    )
    if next_cursor:
        try:
            last_id = int(next_cursor)
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid cursor")
        q = q.where(activitypub.models.InboxObject.id < last_id)

    page_size = 20
    items = list((await db_session.scalars(q.limit(page_size + 1))).all())
    next_cursor = str(items[page_size - 1].id) if len(items) > page_size else None
    items = items[:page_size]

    collection_page = {
        "@context": ap.AS_CTX,
        "id": (
            ID + "/inbox?page=true"
            if not next_cursor
            else ID + f"/inbox?next_cursor={next_cursor}"
        ),
        "partOf": ID + "/inbox",
        "type": "OrderedCollectionPage",
        "orderedItems": [item.ap_object for item in items],
    }
    if next_cursor:
        collection_page["next"] = ID + f"/inbox?next_cursor={next_cursor}"

    return ActivityPubResponse(collection_page)


async def _cache_signer_actor(raw_actor: ap.RawObject) -> None:
    """Save the actor document the HTTP sig check just fetched, so the
    incoming worker finds it cached instead of fetching it again. Best effort:
    on failure the worker fetches it as usual."""
    try:
        handle = await resolve_handle(raw_actor)
        async with async_session() as db_session:
            await save_actor(db_session, raw_actor, handle=handle)
            await db_session.commit()
    except Exception:
        logger.exception(f"Failed to cache actor {raw_actor.get('id')}")


@app.post("/inbox")
async def inbox(
    request: Request,
    background_tasks: BackgroundTasks,
    db_session: AsyncSession = Depends(get_db_session),
    httpsig_info: httpsig.HTTPSigInfo = Depends(httpsig.enforce_httpsig),
) -> Response:
    # logger.info(f"headers={request.headers}")
    payload = await request.json()
    logger.info(f"{payload=}")
    await new_ap_incoming_activity(db_session, httpsig_info, payload)
    if (
        raw_actor := httpsig_info.fetched_actor
    ) and httpsig_info.signed_by_ap_actor_id == ap.get_id(raw_actor):
        # Off the request path: webfinger shouldn't delay the sender's POST.
        background_tasks.add_task(_cache_signer_actor, raw_actor)
    return Response(status_code=202)


@app.get("/remote_follow")
async def get_remote_follow(
    request: Request,
    db_session: AsyncSession = Depends(get_db_session),
) -> templates.TemplateResponse:
    return await templates.render_template(
        db_session,
        request,
        "remote_follow.html",
        {},
    )


@app.post("/remote_follow")
async def post_remote_follow(
    request: Request,
    db_session: AsyncSession = Depends(get_db_session),
    csrf_check: None = Depends(verify_csrf_token),
    profile: str = Form(),
) -> templates.TemplateResponse:
    if not profile.startswith("@"):
        profile = f"@{profile}"

    remote_follow_template = await get_remote_follow_template(profile)
    if not remote_follow_template:
        # TODO(ts): error message to user
        raise HTTPException(status_code=404)

    return await redirect(
        request,
        db_session,
        _remote_interaction_url(remote_follow_template, ID),
        template="redirect_to_remote_instance.html",
    )


def _remote_interaction_url(template: str, uri: str) -> str:
    """Fill a remote server's WebFinger `subscribe` template.

    The template is attacker-controlled: str.format would honour format specs
    such as `{uri:>999999999}` (a huge allocation), so substitute literally.
    """
    if (
        len(template) > 2048
        or "{uri}" not in template
        or not template.startswith(("https://", "http://"))
    ):
        raise HTTPException(status_code=404)
    return template.replace("{uri}", quote(uri, safe=""))


@app.get("/remote_interaction")
async def remote_interaction(
    request: Request,
    ap_id: str,
    db_session: AsyncSession = Depends(get_db_session),
) -> templates.TemplateResponse:
    outbox_object = await boxes.get_outbox_object_by_ap_id(
        db_session,
        ap_id,
    )
    # Anonymous page: same exposure as the public object routes, so no deleted
    # (the row keeps its content) or private objects.
    if (
        not outbox_object
        or outbox_object.is_deleted
        or outbox_object.visibility
        not in (ap.VisibilityEnum.PUBLIC, ap.VisibilityEnum.UNLISTED)
    ):
        raise HTTPException(status_code=404)

    return await templates.render_template(
        db_session,
        request,
        "remote_interact.html",
        {"outbox_object": outbox_object},
    )


@app.post("/remote_interaction")
async def post_remote_interaction(
    request: Request,
    db_session: AsyncSession = Depends(get_db_session),
    csrf_check: None = Depends(verify_csrf_token),
    profile: str = Form(),
    ap_id: str = Form(),
) -> templates.TemplateResponse:
    if not profile.startswith("@"):
        profile = f"@{profile}"

    if not is_local_url(ap_id):
        raise HTTPException(status_code=404)
    remote_follow_template = await get_remote_follow_template(profile)
    if not remote_follow_template:
        # TODO(ts): error message to user
        raise HTTPException(status_code=404)

    return await redirect(
        request,
        db_session,
        _remote_interaction_url(remote_follow_template, ap_id),
        template="redirect_to_remote_instance.html",
    )


@app.get("/.well-known/webfinger")
async def wellknown_webfinger(resource: str) -> JSONResponse:
    """Exposes/servers WebFinger data."""
    if resource not in [
        f"acct:{USERNAME}@{WEBFINGER_DOMAIN}",
        ID,
        f"acct:{USERNAME}@{DOMAIN}",
    ]:
        logger.info(f"Got invalid req for {resource}")
        raise HTTPException(status_code=404)

    out = {
        "subject": f"acct:{USERNAME}@{WEBFINGER_DOMAIN}",
        "aliases": [ID],
        "links": [
            {
                "rel": "http://webfinger.net/rel/profile-page",
                "type": "text/html",
                "href": ID + "/",
            },
            {"rel": "self", "type": "application/activity+json", "href": ID},
            {
                "rel": "http://ostatus.org/schema/1.0/subscribe",
                "template": BASE_URL + "/admin/lookup?query={uri}",
            },
        ],
    }

    return JSONResponse(
        out,
        media_type="application/jrd+json; charset=utf-8",
        headers={"Access-Control-Allow-Origin": "*"},
    )


@app.get("/.well-known/nodeinfo", response_model=None)
async def well_known_nodeinfo() -> dict[str, Any]:
    return {
        "links": [
            {
                "rel": "http://nodeinfo.diaspora.software/ns/schema/2.1",
                "href": f"{BASE_URL}/nodeinfo",
            }
        ]
    }


@app.get("/nodeinfo", response_model=None)
async def nodeinfo(
    db_session: AsyncSession = Depends(get_db_session),
):
    local_posts = await public_outbox_objects_count(db_session)
    return JSONResponse(
        {
            "version": "2.1",
            "software": {
                "name": "microblogpub",
                "version": config.VERSION,
                "repository": "https://sr.ht/~tsileo/microblog.pub",
                "homepage": "https://docs.microblog.pub",
            },
            "protocols": ["activitypub"],
            "services": {"inbound": [], "outbound": []},
            "openRegistrations": False,
            "usage": {"users": {"total": 1}, "localPosts": local_posts},
            "metadata": {
                "nodeName": LOCAL_ACTOR.handle,
            },
        },
        media_type=(
            "application/json; "
            "profile=http://nodeinfo.diaspora.software/ns/schema/2.1#"
        ),
    )


# Follow at most this many redirects when proxying remote media.
_PROXY_MAX_REDIRECTS = 5


async def _proxy_get(
    proxy_client: httpx.AsyncClient,
    request: starlette.requests.Request,
    url: str,
    stream: bool,
) -> httpx.Response:
    proxy_headers = [
        (k, v)
        for (k, v) in request.headers.raw
        if k.lower()
        not in [
            b"host",
            b"cookie",
            b"x-forwarded-for",
            b"x-forwarded-proto",
            b"x-real-ip",
            b"user-agent",
        ]
    ] + [(b"user-agent", USER_AGENT.encode())]

    # Follow redirects manually so that every hop is re-validated by check_url.
    # The client itself is created with follow_redirects=False; otherwise httpx
    # would transparently follow a Location pointing at an internal address
    # (localhost, link-local, private IPs, cloud metadata endpoints), bypassing
    # the SSRF guard that only ran against the initial URL (GHSA-style SSRF).
    for _ in range(_PROXY_MAX_REDIRECTS + 1):
        proxy_req = proxy_client.build_request(
            request.method, url, headers=proxy_headers
        )
        proxy_resp = await proxy_client.send(proxy_req, stream=stream)

        if not proxy_resp.is_redirect:
            return proxy_resp

        location = proxy_resp.headers.get("location")
        if not location:
            return proxy_resp

        # Resolve relative redirects against the current URL, then re-validate.
        next_url = str(httpx.URL(url).join(location))
        await proxy_resp.aclose()
        try:
            await check_url_async(next_url)
        except InvalidURLError:
            logger.warning(f"refusing to follow redirect to {next_url!r}")
            # Return the redirect response so the caller's >= 300 guard bails
            # out without ever streaming an internal response body.
            return proxy_resp
        url = next_url

    logger.warning(f"too many redirects while proxying {url!r}")
    return proxy_resp


def _filter_proxy_resp_headers(
    proxy_resp: httpx.Response,
    allowed_headers: list[str],
) -> dict[str, str]:
    return {
        k: v for (k, v) in proxy_resp.headers.items() if k.lower() in allowed_headers
    }


def _add_cache_control(
    headers: dict[str, str], status_code: int = 200
) -> dict[str, str]:
    # A 206 partial response must never be cached under the full-resource
    # key — a shared cache storing it and replaying it as 200 would serve a
    # truncated file.
    if status_code == 206:
        return {**headers, "Cache-Control": "no-store"}
    return {**headers, "Cache-Control": "max-age=31536000"}


@app.get("/proxy/media/{exp}/{sig}/{encoded_url}", response_model=None)
async def serve_proxy_media(
    request: Request,
    exp: int,
    sig: str,
    encoded_url: str,
) -> StreamingResponse | PlainTextResponse:
    # Decode the base64-encoded URL
    url = base64.urlsafe_b64decode(encoded_url).decode()
    await check_url_async(url)
    try:
        media.verify_proxied_media_sig(exp, url, sig)
    except media.InvalidProxySignatureError:
        # A signed proxy link is only valid for media.EXPIRY_LENGTH days —
        # a client holding onto one for longer (e.g. a cached old status)
        # gets a clean 404 instead of an unhandled 500.
        return PlainTextResponse(status_code=404)

    proxy_resp = await _proxy_get(
        http_client.get_proxy_client(), request, url, stream=True
    )

    if proxy_resp.status_code >= 300:
        logger.info(f"failed to proxy {url}, got {proxy_resp.status_code}")
        await proxy_resp.aclose()
        return PlainTextResponse(
            status_code=proxy_resp.status_code,
        )

    # Never pass the remote Content-Type through: it is served from our origin.
    media_type, safe_headers = media.safe_media_headers(
        proxy_resp.headers.get("content-type")
    )
    return StreamingResponse(
        proxy_resp.aiter_raw(),
        status_code=proxy_resp.status_code,
        media_type=media_type,
        headers=_add_cache_control(
            _filter_proxy_resp_headers(
                proxy_resp,
                [
                    "content-encoding",
                    "content-length",
                    "content-range",
                    "accept-ranges",
                    "etag",
                    "expires",
                    "date",
                    "last-modified",
                ],
            )
            | safe_headers,
            proxy_resp.status_code,
        ),
        background=BackgroundTask(proxy_resp.aclose),
    )


def _resize_image(
    content: bytes, size: int, is_webp_supported: bool
) -> tuple[bytes, str]:
    """Decode/thumbnail/encode a proxied image. Pure CPU work — run via
    `asyncio.to_thread` from the async handler, never called inline."""
    i = Image.open(BytesIO(content))
    if getattr(i, "is_animated", False):
        raise ValueError
    # `content` came from a remote instance, so the pixel count is theirs to
    # choose. Pillow only warns at its own MAX_IMAGE_PIXELS and does not raise
    # until twice that (~179 MP, a ~0.5 GB bitmap), which is far past what a
    # thumbnail source needs. Checked from the header, before decoding.
    width, height = i.size
    if width * height > config.MAX_IMAGE_PIXELS:
        raise ValueError(
            f"proxied image is {width * height / 1_000_000:.1f} megapixels, "
            f"over the {config.MAX_IMAGE_PIXELS / 1_000_000:.1f} limit"
        )
    i.thumbnail((size, size))
    is_webp = False
    try:
        resized_buf = BytesIO()
        i.save(resized_buf, format="webp" if is_webp_supported else i.format)
        is_webp = is_webp_supported
    except Exception:
        logger.exception("Failed to create thumbnail")
        resized_buf = BytesIO()
        i.save(resized_buf, format=i.format)
    resized_buf.seek(0)
    resized_content = resized_buf.read()
    resized_mimetype = "image/webp" if is_webp else i.get_format_mimetype()  # type: ignore
    if resized_mimetype is None:
        resized_mimetype = "application/octet-stream"
    return resized_content, resized_mimetype


_MAX_RESIZE_SOURCE_BYTES = 20 * 1024 * 1024


@app.get("/proxy/media/{exp}/{sig}/{encoded_url}/{size}")
async def serve_proxy_media_resized(
    request: Request,
    exp: int,
    sig: str,
    encoded_url: str,
    size: int,
) -> PlainTextResponse:
    if size not in {50, 740}:
        raise ValueError("Unsupported size")

    is_webp_supported = "image/webp" in str(request.headers.get("accept"))

    # Decode the base64-encoded URL
    url = base64.urlsafe_b64decode(encoded_url).decode()
    await check_url_async(url)
    try:
        media.verify_proxied_media_sig(exp, url, sig)
    except media.InvalidProxySignatureError:
        # A signed proxy link is only valid for media.EXPIRY_LENGTH days —
        # a client holding onto one for longer (e.g. a cached old status)
        # gets a clean 404 instead of an unhandled 500.
        return PlainTextResponse(status_code=404)

    if cached_resp := _RESIZED_CACHE.get((url, size, is_webp_supported)):
        resized_content, resized_mimetype, resp_headers = cached_resp
        return PlainTextResponse(
            resized_content,
            media_type=resized_mimetype,
            headers=resp_headers,
        )

    proxy_resp = await _proxy_get(
        http_client.get_proxy_client(), request, url, stream=True
    )
    try:
        if proxy_resp.status_code >= 300:
            logger.info(f"failed to proxy {url}, got {proxy_resp.status_code}")
            return PlainTextResponse(
                status_code=proxy_resp.status_code,
            )
        # Buffered for Pillow, so capped (decoded bytes, gzip included).
        async with asyncio.timeout(60):
            content = await http_client.read_bounded(
                proxy_resp, _MAX_RESIZE_SOURCE_BYTES
            )
    except (http_client.ResponseTooLarge, TimeoutError):
        logger.info(f"Not resizing {url}: too large or too slow")
        return PlainTextResponse(status_code=413)
    finally:
        await proxy_resp.aclose()

    # Filter the headers
    proxy_resp_headers = _add_cache_control(
        _filter_proxy_resp_headers(
            proxy_resp,
            [
                "etag",
                "expires",
                "last-modified",
            ],
        ),
        proxy_resp.status_code,
    )
    # The body depends on `Accept` (webp or not) under a 1-year max-age; without
    # Vary a shared cache (nginx proxy_cache) would serve whichever format the
    # first client got to everyone.
    proxy_resp_headers["Vary"] = "Accept"

    try:
        resized_content, resized_mimetype = await asyncio.to_thread(
            _resize_image, content, size, is_webp_supported
        )
        # Only cache images < 1MB
        if len(resized_content) < 2**20:
            _RESIZED_CACHE[(url, size, is_webp_supported)] = (
                resized_content,
                resized_mimetype,
                proxy_resp_headers,
            )
        return PlainTextResponse(
            resized_content,
            media_type=resized_mimetype,
            headers=proxy_resp_headers,
        )
    except Exception as exc:
        if not isinstance(exc, ValueError):
            logger.exception(f"Failed to resize {url} on the fly")
        # Not a resizable image: serve the original bytes, but never with the
        # remote Content-Type (it is served from our origin).
        media_type, safe_headers = media.safe_media_headers(
            proxy_resp.headers.get("content-type")
        )
        return PlainTextResponse(
            content,
            media_type=media_type,
            headers=proxy_resp_headers | safe_headers,
        )


@app.get("/attachments/{content_hash}/{filename}", response_model=None)
async def serve_attachment(
    content_hash: str,
    filename: str,
    db_session: AsyncSession = Depends(get_db_session),
):
    upload = (
        await db_session.execute(
            select(activitypub.models.Upload).where(
                activitypub.models.Upload.content_hash == content_hash,
            )
        )
    ).scalar_one_or_none()
    if not upload:
        raise HTTPException(status_code=404)

    # The stored type is whatever the uploading client declared.
    media_type, safe_headers = media.safe_media_headers(upload.content_type)
    return FileResponse(
        UPLOAD_DIR / content_hash,
        media_type=media_type,
        headers={"Cache-Control": "max-age=31536000"} | safe_headers,
    )


@app.get("/attachments/thumbnails/{content_hash}/{filename}", response_model=None)
async def serve_attachment_thumbnail(
    request: Request,
    content_hash: str,
    filename: str,
    db_session: AsyncSession = Depends(get_db_session),
):
    upload = (
        await db_session.execute(
            select(activitypub.models.Upload).where(
                activitypub.models.Upload.content_hash == content_hash,
            )
        )
    ).scalar_one_or_none()
    if not upload or not upload.has_thumbnail:
        raise HTTPException(status_code=404)

    is_webp_supported = "image/webp" in str(request.headers.get("accept"))

    # The original file is only a valid "thumbnail" fallback for an image
    # (a client that doesn't send `Accept: image/webp`). For video/audio the
    # original *is* the full media file — serving it here would hand a
    # remote fetcher (or a client with no webp support) the entire video as
    # a poster image, since `_resized` is always a webp.
    headers = {"Cache-Control": "max-age=31536000"}
    if upload.is_image:
        # Only an image's response depends on `Accept` (see above).
        headers["Vary"] = "Accept"
    if is_webp_supported or not upload.is_image:
        return FileResponse(
            UPLOAD_DIR / (content_hash + "_resized"),
            media_type="image/webp",
            headers=headers,
        )
    else:
        media_type, safe_headers = media.safe_media_headers(upload.content_type)
        return FileResponse(
            UPLOAD_DIR / content_hash,
            media_type=media_type,
            headers=headers | safe_headers,
        )


@app.get("/robots.txt", response_class=PlainTextResponse)
async def robots_file():
    return """User-agent: *
Disallow: /followers
Disallow: /following
Disallow: /admin
Disallow: /remote_interaction
Disallow: /remote_follow"""


async def _get_outbox_for_feed(
    db_session: AsyncSession,
) -> list[activitypub.models.OutboxObject]:
    return list(
        (
            await db_session.scalars(
                select(activitypub.models.OutboxObject)
                .where(
                    activitypub.models.OutboxObject.visibility
                    == ap.VisibilityEnum.PUBLIC,
                    activitypub.models.OutboxObject.is_deleted.is_(False),
                    activitypub.models.OutboxObject.ap_type.in_(
                        ["Note", "Article", "Video"]
                    ),
                )
                .options(
                    joinedload(
                        activitypub.models.OutboxObject.outbox_object_attachments
                    ).options(
                        joinedload(activitypub.models.OutboxObjectAttachment.upload)
                    )
                )
                .order_by(activitypub.models.OutboxObject.ap_published_at.desc())
                .limit(20)
            )
        )
        .unique()
        .all()
    )


def _with_etag(request: Request, response: Response) -> Response:
    """Feed readers poll: answer an unchanged feed with a bodiless 304. The
    ETag hashes the body, so any edit, delete or profile change shows."""
    etag = '"' + hashlib.blake2b(response.body, digest_size=16).hexdigest() + '"'
    if_none_match = request.headers.get("if-none-match", "")
    if etag in {t.strip().removeprefix("W/") for t in if_none_match.split(",")}:
        return Response(status_code=304, headers={"ETag": etag})
    response.headers["ETag"] = etag
    return response


@app.get("/feed.json")
async def json_feed(
    request: Request,
    db_session: AsyncSession = Depends(get_db_session),
) -> Response:
    outbox_objects = await _get_outbox_for_feed(db_session)
    data = []
    for outbox_object in outbox_objects:
        if not outbox_object.ap_published_at:
            raise ValueError(f"{outbox_object} has no published date")
        data.append(
            {
                "id": outbox_object.public_id,
                "url": outbox_object.url,
                "content_html": outbox_object.content,
                "content_text": outbox_object.source,
                "date_published": outbox_object.ap_published_at.isoformat(),
                "attachments": [
                    {"url": a.url, "mime_type": a.media_type}
                    for a in outbox_object.attachments
                ],
            }
        )
    result = {
        "version": "https://jsonfeed.org/version/1.1",
        "title": f"{LOCAL_ACTOR.display_name}'s microblog'",
        "home_page_url": LOCAL_ACTOR.url,
        "feed_url": BASE_URL + "/feed.json",
        "authors": [
            {
                "name": LOCAL_ACTOR.display_name,
                "url": LOCAL_ACTOR.url,
            }
        ],
        "items": data,
    }
    if LOCAL_ACTOR.icon_url:
        result["authors"][0]["avatar"] = LOCAL_ACTOR.icon_url  # type: ignore
    return _with_etag(request, JSONResponse(result))


async def _gen_rss_feed(
    db_session: AsyncSession,
    is_rss: bool,
):
    fg = FeedGenerator()
    fg.id(BASE_URL + "/feed.rss")
    fg.title(f"{LOCAL_ACTOR.display_name}'s microblog")
    fg.description(f"{LOCAL_ACTOR.display_name}'s microblog")
    fg.author({"name": LOCAL_ACTOR.display_name})
    fg.link(href=LOCAL_ACTOR.url, rel="alternate")
    if LOCAL_ACTOR.icon_url:
        fg.logo(LOCAL_ACTOR.icon_url)
    fg.language("en")

    outbox_objects = await _get_outbox_for_feed(db_session)
    for outbox_object in outbox_objects:
        if not outbox_object.ap_published_at:
            raise ValueError(f"{outbox_object} has no published date")

        content = outbox_object.content
        if content is None:
            raise ValueError("Should never happen")

        if outbox_object.attachments:
            for attachment in outbox_object.attachments:
                if attachment.type == "Image" or (
                    attachment.media_type and attachment.media_type.startswith("image")
                ):
                    content += f'<img src="{attachment.url}">'
                # TODO(ts): other attachment types

        fe = fg.add_entry()
        fe.id(outbox_object.url)
        if outbox_object.name is not None:
            fe.title(outbox_object.name)
        elif not is_rss:  # Atom feeds require a title
            fe.title(outbox_object.url)

        fe.link(href=outbox_object.url)
        fe.description(content)
        fe.content(content)
        fe.published(outbox_object.ap_published_at.replace(tzinfo=timezone.utc))

    # feedgen defaults both to "now": pinned to the newest entry, an unchanged
    # feed has an unchanged body (and ETag, see `_with_etag`).
    last_updated = (
        outbox_objects[0].ap_published_at.replace(tzinfo=timezone.utc)  # type: ignore
        if outbox_objects
        else datetime.fromtimestamp(0, timezone.utc)
    )
    fg.updated(last_updated)
    fg.lastBuildDate(last_updated)

    return fg


@app.get("/feed.rss")
async def rss_feed(
    request: Request,
    db_session: AsyncSession = Depends(get_db_session),
) -> Response:
    return _with_etag(
        request,
        PlainTextResponse(
            (await _gen_rss_feed(db_session, is_rss=True)).rss_str(),
            headers={"Content-Type": "application/rss+xml"},
        ),
    )


@app.get("/feed.atom")
async def atom_feed(
    request: Request,
    db_session: AsyncSession = Depends(get_db_session),
) -> Response:
    return _with_etag(
        request,
        PlainTextResponse(
            (await _gen_rss_feed(db_session, is_rss=False)).atom_str(),
            headers={"Content-Type": "application/atom+xml"},
        ),
    )
