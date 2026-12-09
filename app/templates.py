from datetime import datetime
from datetime import timezone
from functools import lru_cache
from typing import Any
from typing import Callable
from typing import MutableMapping
from urllib.parse import urlparse

import bleach
import emoji
import html2text
import jinja2
from babel.dates import format_date
from babel.dates import format_datetime
from babel.dates import format_timedelta
from bs4 import BeautifulSoup  # type: ignore
from cachetools import LRUCache
from cachetools import TTLCache
from dateutil.parser import parse
from fastapi import Request
from fastapi.templating import Jinja2Templates
from jinja2.runtime import Context as Jinja2Context
from loguru import logger
from sqlalchemy import func
from sqlalchemy import select
from starlette.templating import _TemplateResponse as TemplateResponse

import activitypub.models
from activitypub import activitypub as ap
from activitypub.actor import LOCAL_ACTOR
from activitypub.ap_object import Attachment
from activitypub.ap_object import Object
from activitypub.ap_object import poll_item_votes
from app import config
from app import i18n
from app import models
from app.config import ANALYTICS_HTML
from app.config import BASE_URL
from app.config import CUSTOM_FOOTER
from app.config import DEBUG
from app.config import SESSION_TIMEOUT
from app.config import VERSION
from app.config import generate_csrf_token
from app.config import session_serializer
from app.database import AsyncSession
from app.media import current_expiry
from app.media import proxied_media_url
from app.utils import privacy_replace
from app.utils.datetime import now
from app.utils.highlight import HIGHLIGHT_CSS
from app.utils.highlight import highlight
from app.utils.url import is_local_url

_templates = Jinja2Templates(
    directory=["data/templates", "app/templates"],  # type: ignore  # bad typing
)
# Starlette >=0.35 no longer accepts Jinja env options as kwargs; set them on the env.
_templates.env.trim_blocks = True
_templates.env.lstrip_blocks = True
# Enables {% trans %}/{% pluralize %} and a `_`/`gettext`/`ngettext` global.
# Real translations are installed per-request in `render_template` (below); this
# only provides safe no-op defaults for anything rendered outside a request
# (there is none today, but it keeps the env usable standalone).
_templates.env.add_extension("jinja2.ext.i18n")
_templates.env.install_null_translations(newstyle=True)  # type: ignore[attr-defined]


H2T = html2text.HTML2Text()
H2T.ignore_links = True
H2T.ignore_images = True


def _filter_domain(text: str) -> str:
    hostname = urlparse(text).hostname
    if not hostname:
        raise ValueError(f"No hostname for {text}")
    return hostname


def _media_proxy_url(url: str | None) -> str:
    if not url:
        return BASE_URL + "/static/nopic.png"
    return proxied_media_url(url)


# These three counts (articles/followers/following) run on every rendered
# page, public or admin, and change only when the owner posts/follows/is
# followed — a short TTL absorbs that cost without event-based invalidation
# wired through every write path that touches them.
_COUNTS_CACHE_TTL = 30
_counts_cache: MutableMapping[str, int] = TTLCache(maxsize=8, ttl=_COUNTS_CACHE_TTL)


async def _cached_count(db_session: AsyncSession, cache_key: str, stmt: Any) -> int:
    if (count := _counts_cache.get(cache_key)) is None:
        count = await db_session.scalar(stmt) or 0
        _counts_cache[cache_key] = count
    return count


def is_current_user_admin(request: Request) -> bool:
    is_admin = False
    session_cookie = request.cookies.get("session")
    if session_cookie:
        try:
            loaded_session = session_serializer.loads(
                session_cookie,
                max_age=SESSION_TIMEOUT,
            )
        except Exception:
            logger.exception("Failed to validate session timeout")
        else:
            is_admin = config.is_admin_session(loaded_session)

    return is_admin


async def render_template(
    db_session: AsyncSession,
    request: Request,
    template: str,
    template_args: dict[str, Any] | None = None,
    status_code: int = 200,
    headers: dict[str, str] | None = None,
) -> TemplateResponse:
    if template_args is None:
        template_args = {}

    is_admin = is_current_user_admin(request)

    locale = i18n.resolve_locale(request)
    jinja_gettext, jinja_ngettext = i18n.get_jinja_i18n_callables(locale)

    return _templates.TemplateResponse(
        request,
        template,
        {
            "request": request,
            "debug": DEBUG,
            "microblogpub_version": VERSION,
            "is_admin": is_admin,
            "csrf_token": generate_csrf_token(),
            "highlight_css": HIGHLIGHT_CSS,
            "visibility_enum": ap.VisibilityEnum,
            # Per-request i18n: these context values shadow the environment
            # globals installed by `install_null_translations` above, which
            # is what makes this race-free across concurrent requests (no
            # mutation of shared env state). Also overrides the module-level
            # `LANGUAGE_CODE` Jinja global so `<html lang>` reflects the
            # locale actually rendered for this request.
            "LANGUAGE_CODE": locale,
            "LOCALE": locale,
            "gettext": jinja_gettext,
            "ngettext": jinja_ngettext,
            "_": jinja_gettext,
            "notifications_count": (
                await db_session.scalar(
                    select(func.count(models.Notification.id)).where(
                        models.Notification.is_new.is_(True),
                        models.notification_not_muted(),
                        models.notification_not_in_muted_conversation(),
                    )
                )
                if is_admin
                else 0
            ),
            "articles_count": await _cached_count(
                db_session,
                "articles_count",
                select(func.count(activitypub.models.OutboxObject.id)).where(
                    activitypub.models.OutboxObject.visibility
                    == ap.VisibilityEnum.PUBLIC,
                    activitypub.models.OutboxObject.is_deleted.is_(False),
                    activitypub.models.OutboxObject.is_hidden_from_homepage.is_(False),
                    activitypub.models.OutboxObject.ap_type == "Article",
                ),
            ),
            "local_actor": LOCAL_ACTOR,
            "followers_count": await _cached_count(
                db_session,
                "followers_count",
                select(func.count(activitypub.models.Follower.id)),
            ),
            "following_count": await _cached_count(
                db_session,
                "following_count",
                select(func.count(activitypub.models.Following.id)),
            ),
            "actor_types": ap.ACTOR_TYPES,
            "custom_footer": CUSTOM_FOOTER,
            "analytics_html": ANALYTICS_HTML,
            **template_args,
        },
        status_code=status_code,
        headers=headers,
    )


# HTML/templates helper
ALLOWED_TAGS = {
    "a",
    "abbr",
    "acronym",
    "b",
    "br",
    "blockquote",
    # mistletoe renders `---` to <hr />; without this it parses fine and is
    # then silently stripped from every post, local and remote.
    "hr",
    "code",
    "pre",
    "em",
    "i",
    "li",
    "ol",
    "strong",
    "sup",
    "sub",
    "del",
    "ul",
    "span",
    "div",
    "p",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "table",
    "th",
    "tr",
    "td",
    "thead",
    "tbody",
    "tfoot",
    "colgroup",
    "caption",
    "img",
    "div",
    "span",
}

ALLOWED_CSS_CLASSES = [
    # microformats
    "h-card",
    "u-url",
    "mention",
    # code highlighting
    "highlight",
    "codehilite",
    "hll",
    "c",
    "err",
    "g",
    "k",
    "l",
    "n",
    "o",
    "x",
    "p",
    "ch",
    "cm",
    "cp",
    "cpf",
    "c1",
    "cs",
    "gd",
    "ge",
    "gr",
    "gh",
    "gi",
    "go",
    "gp",
    "gs",
    "gu",
    "gt",
    "kc",
    "kd",
    "kn",
    "kp",
    "kr",
    "kt",
    "ld",
    "m",
    "s",
    "na",
    "nb",
    "nc",
    "no",
    "nd",
    "ni",
    "ne",
    "nf",
    "nl",
    "nn",
    "nx",
    "py",
    "nt",
    "nv",
    "ow",
    "w",
    "mb",
    "mf",
    "mh",
    "mi",
    "mo",
    "sa",
    "sb",
    "sc",
    "dl",
    "sd",
    "s2",
    "se",
    "sh",
    "si",
    "sx",
    "sr",
    "s1",
    "ss",
    "bp",
    "fm",
    "vc",
    "vg",
    "vi",
    "vm",
    "il",
]


def _allow_class(_tag: str, name: str, value: str) -> bool:
    return name == "class" and value in ALLOWED_CSS_CLASSES


def _allow_img_attrs(_tag: str, name: str, value: str) -> bool:
    if name in ["src", "alt", "title"]:
        return True
    if name == "class" and value == "inline-img":
        return True

    return False


ALLOWED_ATTRIBUTES: dict[str, list[str] | Callable[[str, str, str], bool]] = {
    "a": ["href", "title"],
    "abbr": ["title"],
    "acronym": ["title"],
    "img": _allow_img_attrs,
    "div": _allow_class,
    "span": _allow_class,
    "code": _allow_class,
}


def _allow_all_attributes(tag: Any, name: Any, value: Any) -> bool:
    return True


def _update_inline_imgs(content: str) -> str:
    # The output embeds signed proxy links, so the expiry bucket is part of
    # the cache key: a cached entry must never outlive its signatures.
    return _update_inline_imgs_cached(content, current_expiry())


@lru_cache(maxsize=256)
def _update_inline_imgs_cached(content: str, expiry: int) -> str:
    soup = BeautifulSoup(content, "html5lib")
    imgs = soup.find_all("img")
    if not imgs:
        return content

    for img in imgs:
        src = img.attrs.get("src")
        if not src or not isinstance(src, str):  # `src` is single-valued
            continue

        img.attrs["src"] = _media_proxy_url(src) + "/740"
        img["class"] = "inline-img"

    body = soup.find("body")
    assert body is not None  # html5lib always builds a <body>
    return body.decode_contents()


def _clean_html_entry_size(value: str) -> int:
    # In characters, counting the key's html as about the value's size.
    return 2 * len(value)


# Sized by characters, not entries: a few long articles mustn't blow memory.
_CLEAN_HTML_CACHE: MutableMapping[tuple, str] = LRUCache(
    maxsize=8 * 1024 * 1024, getsizeof=_clean_html_entry_size
)


def _clean_html(html: str, note: Object) -> str:
    """Memoized: the same notes and actors render on every page view, and
    each pass is several html5lib parses (bleach, highlight, ...)."""
    if not isinstance(html, str):  # remote-controlled (poll names, summaries...)
        if html is not None:
            logger.warning(f"Not rendering non-string HTML for {note.ap_id}")
        return ""

    emoji_key = []
    for tag in note.tags:
        if tag.get("type") == "Emoji":
            try:
                emoji_key.append((tag["name"], tag["icon"]["url"]))
            except (KeyError, TypeError):
                continue
    # Everything the output depends on. The expiry bucket because inline
    # images and custom emojis embed signed proxy URLs: a cached entry must
    # never outlive its signatures.
    key = (
        html,
        is_local_url(note.ap_id),
        tuple(emoji_key),
        current_expiry(),
    )
    if (cached := _CLEAN_HTML_CACHE.get(key)) is not None:
        return cached

    cleaned = _clean_html_uncached(html, note)
    try:
        _CLEAN_HTML_CACHE[key] = cleaned
    except ValueError:  # larger than the whole cache
        pass
    return cleaned


def _clean_html_uncached(html: str, note: Object) -> str:
    return _emojify(
        _replace_custom_emojis(
            bleach.clean(
                privacy_replace.replace_content(_update_inline_imgs(highlight(html))),
                tags=ALLOWED_TAGS,
                attributes=(
                    _allow_all_attributes
                    if is_local_url(note.ap_id)
                    else ALLOWED_ATTRIBUTES
                ),
                strip=True,
            ),
            note,
        ),
        is_local=is_local_url(note.ap_id),
    )


def _clean_html_wm(html: str) -> str:
    return bleach.clean(
        html,
        attributes=ALLOWED_ATTRIBUTES,
        strip=True,
    )


@jinja2.pass_context
def _timeago(context: Jinja2Context, original_dt: datetime) -> str:
    dt = original_dt
    if dt.tzinfo:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    # Negative delta (dt before the reference time) formats as "... ago";
    # positive delta (dt after it) formats as "in ...".
    delta = dt - now().replace(tzinfo=None)
    return format_timedelta(
        delta, add_direction=True, locale=context.get("LOCALE", config.LANGUAGE_CODE)
    )


def _has_media_type(attachment: Attachment, media_type_prefix: str) -> bool:
    if attachment.media_type:
        return attachment.media_type.startswith(media_type_prefix)
    return False


@jinja2.pass_context
def _format_date(context: Jinja2Context, dt: datetime) -> str:
    return format_datetime(
        dt, format="medium", locale=context.get("LOCALE", config.LANGUAGE_CODE)
    )


@jinja2.pass_context
def _format_date_only(context: Jinja2Context, dt: datetime) -> str:
    return format_date(
        dt, format="medium", locale=context.get("LOCALE", config.LANGUAGE_CODE)
    )


def _pluralize(count: int, singular: str = "", plural: str = "s") -> str:
    if count > 1:
        return plural
    else:
        return singular


def _replace_custom_emojis(content: str, note: Object) -> str:
    idx = {}
    for tag in note.tags:
        if tag.get("type") == "Emoji":
            try:
                idx[tag["name"]] = proxied_media_url(tag["icon"]["url"])
            except (KeyError, TypeError, AttributeError):
                logger.warning(f"Failed to parse custom emoji {tag=}")
                continue

    for emoji_name, emoji_url in idx.items():
        content = content.replace(
            emoji_name,
            f'<img class="custom-emoji" src="{emoji_url}" title="{emoji_name}" alt="{emoji_name}">',  # noqa: E501
        )

    return content


def _html2text(content: str) -> str:
    return H2T.handle(content)


def _replace_emoji(u: str, _) -> str:
    # Twemoji's own naming convention (twemoji.js's grabTheRightIcon): a
    # variation selector (U+FE0F) is dropped from the filename unless the
    # sequence is a ZWJ (U+200D) combo, in which case it's kept as-is. Get
    # this wrong and standalone emoji like the umbrella (U+26F1 U+FE0F) 404
    # since Twemoji only ships "26f1.svg", not "26f1-fe0f.svg".
    codepoints = u if "‍" in u else u.replace("️", "")
    filename = "-".join(hex(ord(c))[2:] for c in codepoints)
    return config.EMOJI_TPL.format(base_url=BASE_URL, filename=filename, raw=u)


def _emojify(text: str, is_local: bool) -> str:
    if not is_local:
        return text

    return emoji.replace_emoji(
        text,
        replace=_replace_emoji,
    )


def _poll_item_pct(item: ap.RawObject, voters_count: int) -> int:
    if not isinstance(voters_count, int) or voters_count <= 0:
        return 0

    return min(100, int(poll_item_votes(item) * 100 / voters_count))


_templates.env.filters["domain"] = _filter_domain
_templates.env.filters["media_proxy_url"] = _media_proxy_url
_templates.env.filters["clean_html"] = _clean_html
_templates.env.filters["poll_item_votes"] = poll_item_votes
_templates.env.filters["clean_html_wm"] = _clean_html_wm
_templates.env.filters["timeago"] = _timeago
_templates.env.filters["format_date"] = _format_date
_templates.env.filters["format_date_only"] = _format_date_only
_templates.env.filters["has_media_type"] = _has_media_type
_templates.env.filters["html2text"] = _html2text
_templates.env.filters["emojify"] = _emojify
_templates.env.filters["pluralize"] = _pluralize
_templates.env.filters["parse_datetime"] = parse
_templates.env.filters["poll_item_pct"] = _poll_item_pct
_templates.env.filters["privacy_replace_url"] = privacy_replace.replace_url
_templates.env.globals["JS_HASH"] = config.JS_HASH
_templates.env.globals["CSS_HASH"] = config.CSS_HASH
_templates.env.globals["BASE_URL"] = config.BASE_URL
_templates.env.globals["HIDES_FOLLOWERS"] = config.HIDES_FOLLOWERS
_templates.env.globals["HIDES_FOLLOWING"] = config.HIDES_FOLLOWING
_templates.env.globals["LANGUAGE_CODE"] = config.LANGUAGE_CODE
_templates.env.globals["ENABLE_MICRODATA"] = config.ENABLE_MICRODATA
_templates.env.globals["NAVBAR_ITEMS"] = config.NavBarItems
_templates.env.globals["ICON_URL"] = config.ICON_URL
_templates.env.globals["FEATURED_TAGS"] = config.FEATURED_TAGS
