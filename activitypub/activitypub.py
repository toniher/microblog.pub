import enum
import json
import mimetypes
from typing import TYPE_CHECKING
from typing import Any

import httpx
from fastapi import APIRouter
from loguru import logger
from starlette.responses import JSONResponse

# TODO: What can we refactor in the library from these imports and config?
from app import config
from app import http_client
from app.config import ALSO_KNOWN_AS
from app.config import AP_CONTENT_TYPE  # noqa: F401
from app.config import MOVED_TO
from app.httpsig import auth
from app.key import get_pubkey_as_pem
from app.source import dedup_tags
from app.source import hashtagify
from app.utils.url import check_url_async

# TODO: MOVE the AP API currently fully implemented in the app.main file!!!
# TODO: MOVE all that is core AP operations / not HTTP related to 'boxes'
router = APIRouter()

if TYPE_CHECKING:
    from activitypub.actor import Actor

RawObject = dict[str, Any]


class ActivityPubResponse(JSONResponse):
    media_type = "application/activity+json"


AS_CTX = "https://www.w3.org/ns/activitystreams"
AS_PUBLIC = "https://www.w3.org/ns/activitystreams#Public"

# FEP-e232 `tag` Link rel used by Misskey/Akkoma/Fedibird to advertise a quote
# to servers that don't understand `quote`/`quoteUri`/`quoteUrl`.
MISSKEY_QUOTE_TAG_REL = "https://misskey-hub.net/ns#_misskey_quote"

ACTOR_TYPES = ["Application", "Group", "Organization", "Person", "Service"]

AS_EXTENDED_CTX = [
    "https://www.w3.org/ns/activitystreams",
    "https://w3id.org/security/v1",
    {
        # AS ext
        "Hashtag": "as:Hashtag",
        "sensitive": "as:sensitive",
        "manuallyApprovesFollowers": "as:manuallyApprovesFollowers",
        "alsoKnownAs": {"@id": "as:alsoKnownAs", "@type": "@id"},
        "movedTo": {"@id": "as:movedTo", "@type": "@id"},
        # toot
        "toot": "http://joinmastodon.org/ns#",
        "featured": {"@id": "toot:featured", "@type": "@id"},
        "featuredTags": {"@id": "toot:featuredTags", "@type": "@id"},
        "discoverable": "toot:discoverable",
        "indexable": "toot:indexable",
        "Emoji": "toot:Emoji",
        "blurhash": "toot:blurhash",
        # Pleroma-style attachment focal point, published under the same term
        # Mastodon uses; the `@list` container keeps the [x, y] pair ordered
        # for strict JSON-LD processors.
        "focalPoint": {"@container": "@list", "@id": "toot:focalPoint"},
        "votersCount": "toot:votersCount",
        # schema
        "schema": "http://schema.org#",
        "PropertyValue": "schema:PropertyValue",
        "value": "schema:value",
        # ostatus
        "ostatus": "http://ostatus.org#",
        "conversation": "ostatus:conversation",
        # FEP-044f: consent-respecting quote posts
        "QuoteRequest": "https://w3id.org/fep/044f#QuoteRequest",
        "QuoteAuthorization": "https://w3id.org/fep/044f#QuoteAuthorization",
        "quote": {"@id": "https://w3id.org/fep/044f#quote", "@type": "@id"},
        "quoteAuthorization": {
            "@id": "https://w3id.org/fep/044f#quoteAuthorization",
            "@type": "@id",
        },
        # GoToSocial interaction policies, used here only to advertise
        # `canQuote.automaticApproval`
        "gts": "https://gotosocial.org/ns#",
        "interactingObject": {"@id": "gts:interactingObject", "@type": "@id"},
        "interactionTarget": {"@id": "gts:interactionTarget", "@type": "@id"},
        "interactionPolicy": {"@id": "gts:interactionPolicy", "@type": "@id"},
        "canQuote": {"@id": "gts:canQuote", "@type": "@id"},
        "automaticApproval": {"@id": "gts:automaticApproval", "@type": "@id"},
        # Legacy quote aliases, emitted for Misskey/Akkoma/Fedibird compat
        "quoteUrl": "as:quoteUrl",
        "quoteUri": "http://fedibird.com/ns#quoteUri",
        "_misskey_quote": "https://misskey-hub.net/ns/#_misskey_quote",
        # FEP-2c59: the actor's canonical WebFinger handle. Defined inline
        # rather than via the FEP's context URL, which pyld would fetch over
        # HTTP when LD-signing.
        "webfinger": "https://purl.archive.org/socialweb/webfinger#webfinger",
    },
]


class FetchError(Exception):
    def __init__(self, url: str, resp: httpx.Response | None = None) -> None:
        resp_part = ""
        if resp:
            resp_part = f", got HTTP {resp.status_code}: {resp.text}"
        message = f"Failed to fetch {url}{resp_part}"
        super().__init__(message)
        self.resp = resp
        self.url = url


class ObjectIsGoneError(FetchError):
    pass


class ObjectNotFoundError(FetchError):
    pass


class ObjectUnavailableError(FetchError):
    pass


class FetchErrorTypeEnum(str, enum.Enum):
    TIMEOUT = "TIMEOUT"
    NOT_FOUND = "NOT_FOUND"
    UNAUHTORIZED = "UNAUTHORIZED"
    INVALID_INPUT = "INVALID_INPUT"

    INTERNAL_ERROR = "INTERNAL_ERROR"


class VisibilityEnum(str, enum.Enum):
    PUBLIC = "public"
    UNLISTED = "unlisted"
    FOLLOWERS_ONLY = "followers-only"
    DIRECT = "direct"

    @staticmethod
    def get_display_name(key: "VisibilityEnum") -> str:
        return {
            VisibilityEnum.PUBLIC: "Public - sent to followers and visible on the homepage",  # noqa: E501
            VisibilityEnum.UNLISTED: "Unlisted - like public, but hidden from the homepage",  # noqa: E501,
            VisibilityEnum.FOLLOWERS_ONLY: "Followers only",
            VisibilityEnum.DIRECT: "Direct - only visible for mentioned actors",
        }[key]


_LOCAL_ACTOR_SUMMARY, _LOCAL_ACTOR_TAGS = hashtagify(config.CONFIG.summary)
_LOCAL_ACTOR_METADATA = []
if config.CONFIG.metadata:
    for kv in config.CONFIG.metadata:
        kv_value, kv_tags = hashtagify(kv.value)
        _LOCAL_ACTOR_METADATA.append(
            {
                "name": kv.key,
                "type": "PropertyValue",
                "value": kv_value,
            }
        )
        _LOCAL_ACTOR_TAGS.extend(kv_tags)


ME: RawObject = {
    "@context": AS_EXTENDED_CTX,
    "type": "Person",
    "id": config.ID,
    "following": config.BASE_URL + "/following",
    "followers": config.BASE_URL + "/followers",
    "featured": config.BASE_URL + "/featured",
    "featuredTags": config.BASE_URL + "/featured_tags",
    "inbox": config.BASE_URL + "/inbox",
    "outbox": config.BASE_URL + "/outbox",
    "preferredUsername": config.USERNAME,
    # FEP-2c59: state the handle instead of letting servers derive it from
    # preferredUsername + the actor's host, which is wrong when
    # `webfinger_domain` differs from the domain this instance runs on.
    # Mastodon 4.6+ prefers it; it must match the WebFinger `subject`.
    "webfinger": f"{config.USERNAME}@{config.WEBFINGER_DOMAIN}",
    "name": config.CONFIG.name,
    "summary": _LOCAL_ACTOR_SUMMARY,
    "endpoints": {
        # For compat with servers expecting a sharedInbox...
        "sharedInbox": config.BASE_URL
        + "/inbox",
    },
    "url": config.ID + "/",  # XXX: the path is important for Mastodon compat
    "manuallyApprovesFollowers": config.CONFIG.manually_approves_followers,
    # Discovery hints from `data/profile.toml`: whether remote servers may
    # list this profile in directories/suggestions, and whether they may
    # include its posts in full-text search.
    "discoverable": config.DISCOVERABLE,
    "indexable": config.INDEXABLE,
    "attachment": _LOCAL_ACTOR_METADATA,
    "publicKey": {
        "id": f"{config.ID}#main-key",
        "owner": config.ID,
        "publicKeyPem": get_pubkey_as_pem(config.KEY_PATH),
    },
    "tag": dedup_tags(_LOCAL_ACTOR_TAGS),
}

if config.ICON_URL:
    ME["icon"] = {
        "mediaType": mimetypes.guess_type(config.ICON_URL)[0],
        "type": "Image",
        "url": config.ICON_URL,
    }

if ALSO_KNOWN_AS:
    ME["alsoKnownAs"] = [ALSO_KNOWN_AS]

if MOVED_TO:
    ME["movedTo"] = MOVED_TO

if config.IMAGE_URL:
    ME["image"] = {
        "mediaType": mimetypes.guess_type(config.IMAGE_URL)[0],
        "type": "Image",
        "url": config.IMAGE_URL,
    }


class NotAnObjectError(Exception):
    def __init__(self, url: str, resp: httpx.Response | None = None) -> None:
        message = f"{url} is not an AP activity"
        super().__init__(message)
        self.url = url
        self.resp = resp


# Reachable before any signature check (the signer's key is fetched first), so
# the remote side must not choose how much we buffer.
_MAX_FETCH_BYTES = 5 * 1024 * 1024
# Only kept for `OutgoingActivity.last_response`.
_MAX_POST_RESPONSE_BYTES = 4096


async def fetch(
    url: str,
    params: dict[str, Any] | None = None,
    disable_httpsig: bool = False,
) -> RawObject:
    logger.info(f"Fetching {url} ({params=})")
    await check_url_async(url)

    resp = await http_client.request_bounded(
        http_client.get_client(),
        "GET",
        url,
        max_bytes=_MAX_FETCH_BYTES,
        headers={
            "User-Agent": config.USER_AGENT,
            "Accept": config.AP_CONTENT_TYPE,
        },
        params=params,
        follow_redirects=True,
        auth=None if disable_httpsig else auth,
    )

    # Special handling for deleted object
    if resp.status_code == 410:
        raise ObjectIsGoneError(url, resp)
    elif resp.status_code in [401, 403]:
        raise ObjectUnavailableError(url, resp)
    elif resp.status_code == 404:
        raise ObjectNotFoundError(url, resp)

    try:
        resp.raise_for_status()
    except httpx.HTTPError as http_error:
        raise FetchError(url, resp) from http_error

    try:
        return resp.json()
    except json.JSONDecodeError:
        raise NotAnObjectError(url, resp)


# Pages followed per collection. Empty pages with a `next` link would otherwise
# loop forever, since the item `limit` is never reached.
_MAX_COLLECTION_PAGES = 10


async def parse_collection(  # noqa: C901
    url: str | None = None,
    payload: RawObject | None = None,
    level: int = 0,
    limit: int = 0,
) -> list[RawObject]:
    """Resolve/fetch a `Collection`/`OrderedCollection`."""
    if level > 3:
        raise ValueError("recursion limit exceeded")

    # Go through all the pages
    out: list[RawObject] = []
    if url:
        payload = await fetch(url)
    if not payload:
        raise ValueError("must at least prove a payload or an URL")

    ap_type = payload.get("type")
    if not ap_type:
        raise ValueError(f"Missing type: {payload=}")

    if level == 0 and ap_type not in ["Collection", "OrderedCollection"]:
        raise ValueError(f"Unexpected type {ap_type}")

    if payload["type"] in ["Collection", "OrderedCollection"]:
        if "orderedItems" in payload:
            return payload["orderedItems"]
        if "items" in payload:
            return payload["items"]
        if "first" in payload:
            if isinstance(payload["first"], str):
                out.extend(
                    await parse_collection(
                        url=payload["first"], level=level + 1, limit=limit
                    )
                )
            else:
                if "orderedItems" in payload["first"]:
                    out.extend(payload["first"]["orderedItems"])
                if "items" in payload["first"]:
                    out.extend(payload["first"]["items"])
                n = payload["first"].get("next")
                if n:
                    out.extend(
                        await parse_collection(url=n, level=level + 1, limit=limit)
                    )
        return out

    seen_pages = {url}
    while payload:
        if ap_type in ["CollectionPage", "OrderedCollectionPage"]:
            if "orderedItems" in payload:
                out.extend(payload["orderedItems"])
            if "items" in payload:
                out.extend(payload["items"])
            n = payload.get("next")
            if n is None or (limit > 0 and len(out) >= limit):
                break
            if n in seen_pages or len(seen_pages) >= _MAX_COLLECTION_PAGES:
                logger.warning(f"Stopped paging {url}: page limit or loop")
                break
            seen_pages.add(n)
            payload = await fetch(n)
        else:
            raise ValueError("unexpected activity type {}".format(payload["type"]))

    return out


def as_list(val: Any | list[Any]) -> list[Any]:
    if isinstance(val, list):
        return val

    return [val]


def get_id(val: str | dict[str, Any]) -> str:
    if isinstance(val, dict):
        val = val["id"]

    if not isinstance(val, str):
        raise ValueError(f"Invalid ID type: {val}")

    return val


def object_visibility(ap_activity: RawObject, actor: "Actor") -> VisibilityEnum:
    to = as_list(ap_activity.get("to", []))
    cc = as_list(ap_activity.get("cc", []))
    if AS_PUBLIC in to:
        return VisibilityEnum.PUBLIC
    elif AS_PUBLIC in cc:
        return VisibilityEnum.UNLISTED
    elif actor.followers_collection_id and actor.followers_collection_id in to + cc:
        return VisibilityEnum.FOLLOWERS_ONLY
    else:
        return VisibilityEnum.DIRECT


def get_actor_id(activity: RawObject) -> str:
    if "attributedTo" in activity:
        attributed_to = as_list(activity["attributedTo"])
        return get_id(attributed_to[0])
    else:
        return get_id(activity["actor"])


async def get_object(activity: RawObject) -> RawObject:
    if "object" not in activity:
        raise ValueError(f"No object in {activity}")

    raw_activity_object = activity["object"]
    if isinstance(raw_activity_object, dict):
        return raw_activity_object
    elif isinstance(raw_activity_object, str):
        return await fetch(raw_activity_object)
    else:
        raise ValueError(f"Unexpected object {raw_activity_object}")


def get_object_id(activity: RawObject) -> str:
    if "object" not in activity:
        raise ValueError(f"No object in {activity}")

    return get_id(activity["object"])


def wrap_object(activity: RawObject) -> RawObject:
    # TODO(tsileo): improve Create VS Update with a `update=True` flag
    if "updated" in activity:
        return {
            "@context": AS_EXTENDED_CTX,
            "actor": config.ID,
            "to": activity.get("to", []),
            "cc": activity.get("cc", []),
            "id": activity["id"] + "/update_activity/" + activity["updated"],
            "object": remove_context(activity),
            "published": activity["published"],
            "updated": activity["updated"],
            "type": "Update",
        }
    else:
        return {
            "@context": AS_EXTENDED_CTX,
            "actor": config.ID,
            "to": activity.get("to", []),
            "cc": activity.get("cc", []),
            "id": activity["id"] + "/activity",
            "object": remove_context(activity),
            "published": activity["published"],
            "type": "Create",
        }


def wrap_object_if_needed(raw_object: RawObject) -> RawObject:
    if raw_object["type"] in ["Note", "Article", "Question"]:
        return wrap_object(raw_object)

    return raw_object


def unwrap_activity(activity: RawObject) -> RawObject:
    # FIXME(ts): deprecate this
    if activity["type"] in ["Create", "Update"]:
        unwrapped_object = activity["object"]

        # Sanity check, ensure the wrapped object actor matches the activity
        if get_actor_id(unwrapped_object) != get_actor_id(activity):
            raise ValueError(
                f"Unwrapped object actor does not match activity: {activity}"
            )
        return unwrapped_object

    return activity


def remove_context(raw_object: RawObject) -> RawObject:
    if "@context" not in raw_object:
        return raw_object
    a = dict(raw_object)
    del a["@context"]
    return a


async def post(url: str, payload: dict[str, Any]) -> httpx.Response:
    # Not the payload itself: a fan-out posts it to thousands of inboxes.
    logger.info(f"Posting {url} ({payload.get('type')} {payload.get('id')})")
    await check_url_async(url)

    resp = await http_client.request_bounded(
        http_client.get_client(),
        "POST",
        url,
        max_bytes=_MAX_POST_RESPONSE_BYTES,
        truncate=True,
        headers={
            "User-Agent": config.USER_AGENT,
            "Content-Type": config.AP_CONTENT_TYPE,
        },
        json=payload,
        auth=auth,
    )
    resp.raise_for_status()
    return resp
