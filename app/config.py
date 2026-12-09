import hashlib
import hmac
import os
import secrets
import tomllib
from pathlib import Path

import bcrypt
import itsdangerous
import pydantic
from fastapi import Form
from fastapi import HTTPException
from fastapi import Request
from itsdangerous import URLSafeTimedSerializer
from loguru import logger
from mistletoe import markdown  # type: ignore

from app._version import VERSION
from app.customization import _CUSTOM_ROUTES
from app.customization import _StreamVisibilityCallback
from app.customization import default_stream_visibility_callback
from app.utils.emoji import _load_emojis

ROOT_DIR = Path().parent.resolve()

_CONFIG_FILE = os.getenv("MICROBLOGPUB_CONFIG_FILE", "profile.toml")


# Force reloading cache when the CSS is updated
CSS_HASH = "none"
try:
    css_data = (ROOT_DIR / "app" / "static" / "css" / "main.css").read_bytes()
    CSS_HASH = hashlib.md5(css_data, usedforsecurity=False).hexdigest()
except FileNotFoundError:
    pass

# Force reloading cache when the JS is changed
JS_HASH = "none"
try:
    # To keep things simple, we keep a single hash for the 2 files
    dat = b""
    for j in [
        ROOT_DIR / "app" / "static" / "common.js",
        ROOT_DIR / "app" / "static" / "common-admin.js",
        ROOT_DIR / "app" / "static" / "new.js",
        ROOT_DIR / "app" / "static" / "htmx-config.js",
        ROOT_DIR / "app" / "static" / "media_preflight.js",
    ]:
        dat += j.read_bytes()
    JS_HASH = hashlib.md5(dat, usedforsecurity=False).hexdigest()
except FileNotFoundError:
    pass

MOVED_TO_FILE = ROOT_DIR / "data" / "moved_to.dat"


def _get_moved_to() -> str | None:
    if not MOVED_TO_FILE.exists():
        return None

    return MOVED_TO_FILE.read_text()


def set_moved_to(moved_to: str) -> None:
    MOVED_TO_FILE.write_text(moved_to)


USER_AGENT = f"microblogpub/{VERSION}"
AP_CONTENT_TYPE = "application/activity+json"


class _PrivacyReplace(pydantic.BaseModel):
    domain: str
    replace_by: str


class _ProfileMetadata(pydantic.BaseModel):
    key: str
    value: str


class _BlockedServer(pydantic.BaseModel):
    hostname: str
    reason: str | None = None


class Config(pydantic.BaseModel):
    domain: str
    username: str
    admin_password: bytes
    name: str
    summary: str
    # Optional long-form Markdown intro shown on /about (and mirrored into the
    # Mastodon client API's extended_description); falls back to `summary`.
    about: str | None = None
    https: bool
    icon_url: str | None = None
    image_url: str | None = None
    secret: str
    debug: bool = False
    trusted_hosts: list[str] = ["127.0.0.1"]
    manually_approves_followers: bool = False
    privacy_replace: list[_PrivacyReplace] | None = None
    metadata: list[_ProfileMetadata] | None = None
    code_highlighting_theme: str = "friendly_grayscale"
    blocked_servers: list[_BlockedServer] = []
    custom_footer: str | None = None
    analytics_html: str | None = None
    emoji: str | None = None
    also_known_as: str | None = None

    # BCP 47 language tag used for the <html lang="…"> attribute
    language_code: str = "en"

    hides_followers: bool = False
    hides_following: bool = False

    # Federated discovery hints, published on the actor as Mastodon's
    # `toot:discoverable` / `toot:indexable` (and mirrored in the Mastodon
    # client API's Account entity). Both default to true, matching what the
    # public web profile and the shipped robots.txt already allow. Set
    # `discoverable = false` to ask remote servers not to list the profile in
    # directories/suggestions, `indexable = false` to ask them not to include
    # posts in full-text search. Both are requests, not enforcement.
    discoverable: bool = True
    indexable: bool = True

    # Emit schema.org microdata (itemscope/itemtype/itemprop) in the public HTML
    enable_microdata: bool = False

    inbox_retention_days: int = 15

    custom_content_security_policy: str | None = None

    webfinger_domain: str | None = None

    # Config items to make tests easier
    sqlalchemy_database: str | None = None
    key_path: str | None = None
    vapid_key_path: str | None = None

    session_timeout: int = 3600 * 24 * 3  # in seconds, 3 days by default
    csrf_token_exp: int = 3600

    disabled_notifications: list[str] = []

    # FEP-044f quote posts: how an inbound `QuoteRequest` targeting one of the
    # owner's posts is handled. "public" (default) auto-accepts requests
    # targeting a public/unlisted post and rejects the rest; "followers" also
    # requires the requester to follow the owner; "manual" surfaces a
    # notification to accept/reject, like a follow request; "nobody" always
    # rejects.
    quote_policy: str = pydantic.Field(
        default="public",
        pattern="^(public|followers|manual|nobody)$",
    )

    # Top-level path segment under which post URL aliases are served, e.g.
    # "post" -> https://example.com/post/my-first-note. Instances used mainly
    # for long-form writing may prefer "blog". Treat this as set-once: it's
    # read at import time, so changing it after posts have been aliased and
    # federated invalidates the `url` already sent to remote servers (local
    # rendering and `/o/{public_id}` keep working either way).
    alias_url_prefix: str = pydantic.Field(
        default="post", pattern="^[a-z0-9][a-z0-9_-]*$"
    )

    @pydantic.field_validator("alias_url_prefix")
    @classmethod
    def _validate_alias_url_prefix(cls, v: str) -> str:
        reserved = {
            "o",
            "t",
            "e",
            "articles",
            "about",
            "admin",
            "inbox",
            "outbox",
            "followers",
            "following",
            "featured",
            "featured_tags",
            "img",
            "proxy",
            "attachments",
            "static",
            "nodeinfo",
            "remote_follow",
            "remote_interaction",
            "feed.json",
            "feed.rss",
            "feed.atom",
            "robots.txt",
            ".well-known",
            "custom_emoji",
            "openapi.json",
            # Routers mounted without a prefix (IndieAuth, Micropub,
            # Webmentions, the Mastodon API and its OAuth endpoints).
            "api",
            "auth",
            "oauth",
            "token",
            "revoke_token",
            "token_introspection",
            "micropub",
            "webmentions",
        }
        if v in reserved:
            raise ValueError(
                f"alias_url_prefix {v!r} collides with an existing top-level route"
            )
        return v

    # Hashtags pinned to the profile (Mastodon's "featured tags"), shown as-is
    # without the leading "#".
    featured_tags: list[str] = []

    # Only set when the app is served on a non-root path
    id: str | None = None

    # Used by the Mastodon client API's /api/v1/instance and /api/v2/instance
    contact_email: str | None = None

    # Outgoing HTTP connection pooling, see `app/http_client.py`. The defaults
    # are the built-in behaviour; only set these to depart from it.
    #
    # `http_client_pooling = false` stops connections from being reused between
    # requests (and, with them, HTTP/2 negotiation), which restores the
    # one-connection-per-request behaviour used before pooling was introduced.
    http_client_pooling: bool = True
    http_client_http2: bool = True
    http_client_max_connections: int = 100
    http_client_max_keepalive_connections: int = 20

    # Batched, concurrent federation delivery, see `activitypub/outgoing_activities.py`.
    # Per-recipient delivery ordering always holds, regardless of these values:
    # activities queued for the same inbox are delivered strictly in order.
    outgoing_delivery_batch_size: int = pydantic.Field(default=20, ge=1)
    outgoing_delivery_concurrency: int = pydantic.Field(default=10, ge=1)
    outgoing_delivery_per_host_concurrency: int = pydantic.Field(default=2, ge=1)

    # Enforced in app/uploads.py's save_upload, before any byte is written to
    # disk. Defaults match what `_INSTANCE_CONFIGURATION` in
    # app/mastodon/router.py has always advertised. Audio shares the video
    # limit (matching Mastodon) rather than adding a third knob.
    max_image_upload_size: int = pydantic.Field(default=10_485_760, ge=1)  # 10 MiB
    max_video_upload_size: int = pydantic.Field(default=41_943_040, ge=1)  # 40 MiB

    # A separate cap from the byte limit above, and not derivable from it: a
    # 7 MB JPEG decodes to a 12 MP bitmap, and EXIF-stripping/thumbnailing
    # cost is linear in pixels, not in file size. Matches the
    # `image_matrix_limit` that _INSTANCE_CONFIGURATION advertises.
    max_image_pixels: int = pydantic.Field(default=16_777_216, ge=1)  # 16 MP

    # Batch size for the Web Push delivery worker, see `app/push_notifications.py`.
    push_delivery_batch_size: int = pydantic.Field(default=10, ge=1)

    # Mastodon streaming API (see `app/mastodon/streaming.py`). Disabling this
    # also removes the `streaming_api`/`urls.streaming` instance advertisement,
    # so a client never attempts a connection that would otherwise fail.
    streaming_enabled: bool = True
    streaming_poll_interval: float = pydantic.Field(default=1.0, ge=0.1, le=60.0)
    streaming_max_connections: int = pydantic.Field(default=32, ge=1)

    @pydantic.model_validator(mode="after")
    def _validate_outgoing_delivery_concurrency(self) -> "Config":
        if (
            self.outgoing_delivery_per_host_concurrency
            > self.outgoing_delivery_concurrency
        ):
            raise ValueError(
                "outgoing_delivery_per_host_concurrency must be <= "
                "outgoing_delivery_concurrency"
            )
        if self.outgoing_delivery_concurrency > self.http_client_max_connections:
            raise ValueError(
                "outgoing_delivery_concurrency must be <= http_client_max_connections"
            )
        return self


def load_config() -> Config:
    try:
        return Config.model_validate(
            tomllib.loads((ROOT_DIR / "data" / _CONFIG_FILE).read_text())
        )
    except FileNotFoundError:
        raise ValueError(
            f"Please run the configuration wizard, {_CONFIG_FILE} is missing"
        )


def is_activitypub_requested(req: Request) -> bool:
    accept_value = req.headers.get("accept")
    if not accept_value:
        return False
    for val in {
        "application/ld+json",
        "application/activity+json",
    }:
        if accept_value.startswith(val):
            return True

    return False


def verify_password(pwd: str) -> bool:
    # bcrypt only uses the first 72 bytes. bcrypt < 5 truncated silently and
    # bcrypt 5 raises instead, so truncate here to keep existing long
    # passwords working and the login form from erroring on long input.
    return bcrypt.checkpw(pwd.encode()[:72], CONFIG.admin_password)


CONFIG = load_config()
DOMAIN = CONFIG.domain
_SCHEME = "https" if CONFIG.https else "http"
ID = f"{_SCHEME}://{DOMAIN}"

# When running the app on a path, the ID maybe set by the config, but in this
# case, a valid webfinger must be served on the root domain
if CONFIG.id:
    ID = CONFIG.id
USERNAME = CONFIG.username

# Allow to use @handle@webfinger-domain.tld while hosting the server at domain.tld
WEBFINGER_DOMAIN = CONFIG.webfinger_domain or DOMAIN

MANUALLY_APPROVES_FOLLOWERS = CONFIG.manually_approves_followers
HIDES_FOLLOWERS = CONFIG.hides_followers
HIDES_FOLLOWING = CONFIG.hides_following
LANGUAGE_CODE = CONFIG.language_code
ENABLE_MICRODATA = CONFIG.enable_microdata
FEATURED_TAGS = CONFIG.featured_tags
DISCOVERABLE = CONFIG.discoverable
INDEXABLE = CONFIG.indexable
ALIAS_URL_PREFIX = CONFIG.alias_url_prefix
PRIVACY_REPLACE = None
if CONFIG.privacy_replace:
    PRIVACY_REPLACE = {pr.domain: pr.replace_by for pr in CONFIG.privacy_replace}

BLOCKED_SERVERS = {blocked_server.hostname for blocked_server in CONFIG.blocked_servers}
ALSO_KNOWN_AS = CONFIG.also_known_as
CUSTOM_CONTENT_SECURITY_POLICY = CONFIG.custom_content_security_policy
CONTACT_EMAIL = CONFIG.contact_email

INBOX_RETENTION_DAYS = CONFIG.inbox_retention_days

HTTP_CLIENT_POOLING = CONFIG.http_client_pooling
HTTP_CLIENT_HTTP2 = CONFIG.http_client_http2
HTTP_CLIENT_MAX_CONNECTIONS = CONFIG.http_client_max_connections
HTTP_CLIENT_MAX_KEEPALIVE_CONNECTIONS = CONFIG.http_client_max_keepalive_connections

OUTGOING_DELIVERY_BATCH_SIZE = CONFIG.outgoing_delivery_batch_size
OUTGOING_DELIVERY_CONCURRENCY = CONFIG.outgoing_delivery_concurrency
OUTGOING_DELIVERY_PER_HOST_CONCURRENCY = CONFIG.outgoing_delivery_per_host_concurrency

MAX_IMAGE_UPLOAD_SIZE = CONFIG.max_image_upload_size
MAX_VIDEO_UPLOAD_SIZE = CONFIG.max_video_upload_size
MAX_IMAGE_PIXELS = CONFIG.max_image_pixels

PUSH_DELIVERY_BATCH_SIZE = CONFIG.push_delivery_batch_size

STREAMING_ENABLED = CONFIG.streaming_enabled
STREAMING_POLL_INTERVAL = CONFIG.streaming_poll_interval
STREAMING_MAX_CONNECTIONS = CONFIG.streaming_max_connections

SESSION_TIMEOUT = CONFIG.session_timeout
CUSTOM_FOOTER = (
    markdown(CONFIG.custom_footer.replace("{version}", VERSION))
    if CONFIG.custom_footer
    else None
)
ANALYTICS_HTML = CONFIG.analytics_html
ABOUT_HTML = markdown(CONFIG.about) if CONFIG.about else None

BASE_URL = ID
DEBUG = CONFIG.debug
DB_PATH = CONFIG.sqlalchemy_database or ROOT_DIR / "data" / "microblogpub.db"
print(f"=====> Using database at {DB_PATH}")
SQLALCHEMY_DATABASE_URL = f"sqlite:///{DB_PATH}"
KEY_PATH = (
    (ROOT_DIR / CONFIG.key_path) if CONFIG.key_path else ROOT_DIR / "data" / "key.pem"
)
VAPID_KEY_PATH = (
    (ROOT_DIR / CONFIG.vapid_key_path)
    if CONFIG.vapid_key_path
    else ROOT_DIR / "data" / "vapid_key.pem"
)


def _resolve_local_actor_image(config_url: str | None, filename: str) -> str | None:
    """Resolve the URL for a local actor image (avatar/header).

    `profile.toml` (the `icon_url` / `image_url` settings) always wins. Otherwise
    fall back to a file bundled with the instance, preferring a user-provided
    `data/<filename>` over the packaged `app/static/<filename>` default. Either
    file is served through the `/img/<filename>` route (see `app/main.py`), which
    applies the same data-over-static fallback.
    """
    if config_url:
        return config_url
    if (ROOT_DIR / "data" / filename).exists() or (
        ROOT_DIR / "app" / "static" / filename
    ).exists():
        return f"{BASE_URL}/img/{filename}"
    return None


AVATAR_FILENAME = "avatar.jpg"
PROFILE_IMAGE_FILENAME = "profile.image.jpg"
FAVICON_FILENAME = "favicon.ico"
ICON_URL = _resolve_local_actor_image(CONFIG.icon_url, AVATAR_FILENAME)
IMAGE_URL = _resolve_local_actor_image(CONFIG.image_url, PROFILE_IMAGE_FILENAME)
EMOJIS = "😺 😸 😹 😻 😼 😽 🙀 😿 😾"
if CONFIG.emoji:
    EMOJIS = CONFIG.emoji

# Emoji template for the FE
EMOJI_TPL = (
    '<img src="{base_url}/static/twemoji/{filename}.svg" alt="{raw}" class="emoji">'
)

_load_emojis(ROOT_DIR, BASE_URL)

CODE_HIGHLIGHTING_THEME = CONFIG.code_highlighting_theme

MOVED_TO = _get_moved_to()


_NavBarItem = tuple[str, str]


class NavBarItems:
    EXTRA_NAVBAR_ITEMS: list[_NavBarItem] = []
    INDEX_NAVBAR_ITEM: _NavBarItem | None = None
    NOTES_PATH = "/"


def load_custom_routes() -> None:
    try:
        from data import custom_routes  # type: ignore  # noqa: F401
    except ImportError:
        pass

    for path, custom_handler in _CUSTOM_ROUTES.items():
        # If a handler wants to replace the root, move the index to /notes
        if path == "/":
            NavBarItems.NOTES_PATH = "/notes"
            NavBarItems.INDEX_NAVBAR_ITEM = (path, custom_handler.title)
        else:
            if custom_handler.show_in_navbar:
                NavBarItems.EXTRA_NAVBAR_ITEMS.append((path, custom_handler.title))


session_serializer = URLSafeTimedSerializer(
    CONFIG.secret,
    salt=f"{ID}.session",
)
csrf_serializer = URLSafeTimedSerializer(
    CONFIG.secret,
    salt=f"{ID}.csrf",
)

# Every session cookie carries the generation it was issued under; logout bumps
# the generation, which invalidates all existing cookies at once (a stolen
# cookie included). Kept in a file next to the other mutable state rather than
# the DB: it only needs a cheap synchronous read on every request. The web
# server is a single process (see CLAUDE.md), so the in-memory copy is
# authoritative; the workers never check sessions.
SESSION_GENERATION_FILE = ROOT_DIR / "data" / "session_generation.dat"
_session_generation: int | None = None


def get_session_generation() -> int:
    global _session_generation
    if _session_generation is None:
        try:
            _session_generation = int(SESSION_GENERATION_FILE.read_text().strip())
        except (FileNotFoundError, ValueError):
            _session_generation = 0
    return _session_generation


def bump_session_generation() -> None:
    global _session_generation
    new_generation = get_session_generation() + 1
    tmp_file = SESSION_GENERATION_FILE.with_suffix(".tmp")
    tmp_file.write_text(str(new_generation))
    os.replace(tmp_file, SESSION_GENERATION_FILE)
    _session_generation = new_generation


def is_admin_session(loaded_session: dict[str, object]) -> bool:
    """Whether an already signature/age-checked session payload is a live admin
    login of the current generation."""
    return bool(loaded_session.get("is_logged_in")) and (
        loaded_session.get("gen") == get_session_generation()
    )


def generate_csrf_token() -> str:
    return csrf_serializer.dumps(secrets.token_hex(16))  # type: ignore


def verify_csrf_token(
    csrf_token: str = Form(),
    redirect_url: str | None = Form(None),
) -> None:
    # Local import: app.i18n imports app.config, so importing at module level
    # here would be circular.
    from app.i18n import gettext_default

    please_try_again = gettext_default("please try again")
    if redirect_url:
        please_try_again = f'<a href="{redirect_url}">{please_try_again}</a>'
    try:
        csrf_serializer.loads(csrf_token, max_age=CONFIG.csrf_token_exp)
    except (itsdangerous.BadData, itsdangerous.SignatureExpired):
        logger.exception("Failed to verify CSRF token")
        raise HTTPException(
            status_code=403,
            detail=gettext_default(
                "The security token has expired, %(please_try_again)s"
            )
            % {"please_try_again": please_try_again},
        )
    return None


def hmac_sha256() -> hmac.HMAC:
    return hmac.new(CONFIG.secret.encode(), digestmod=hashlib.sha256)


stream_visibility_callback: _StreamVisibilityCallback
try:
    from data.stream import (  # type: ignore  # noqa: F401, E501
        custom_stream_visibility_callback,
    )

    stream_visibility_callback = custom_stream_visibility_callback
except ImportError:
    stream_visibility_callback = default_stream_visibility_callback
