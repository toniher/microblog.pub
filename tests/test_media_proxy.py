import base64
import time

import pytest
from fastapi.testclient import TestClient

from app import config
from app import media


def _encode(url: str) -> str:
    return base64.urlsafe_b64encode(url.encode()).decode()


def test_proxy_media_expired_signature_returns_404_not_500(client: TestClient) -> None:
    # A signature computed for a long-past `expires` day-index (e.g. a proxy
    # link embedded in a status/notification months ago and only fetched by
    # a client now) must fail cleanly, not crash the endpoint.
    url = "https://example.com/pic.png"
    expired_exp = 0
    sig = media.proxied_media_sig(expired_exp, url)

    response = client.get(f"/proxy/media/{expired_exp}/{sig}/{_encode(url)}")

    assert response.status_code == 404


def test_proxy_media_tampered_signature_returns_404_not_500(
    client: TestClient,
) -> None:
    url = "https://example.com/pic.png"
    exp = int(time.time() / media.EXPIRY_PERIOD) + media.EXPIRY_LENGTH

    response = client.get(f"/proxy/media/{exp}/not-the-real-signature/{_encode(url)}")

    assert response.status_code == 404


def test_proxy_media_resized_expired_signature_returns_404_not_500(
    client: TestClient,
) -> None:
    url = "https://example.com/pic.png"
    expired_exp = 0
    sig = media.proxied_media_sig(expired_exp, url)

    response = client.get(f"/proxy/media/{expired_exp}/{sig}/{_encode(url)}/50")

    assert response.status_code == 404


def test_resize_image_rejects_oversized_remote_image(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A proxied image's pixel count is chosen by the remote instance. Pillow
    alone would happily decode ~179 MP (a ~0.5 GB bitmap) before objecting.

    The ValueError is the endpoint's existing "serve the original untouched"
    signal, so an oversized image is passed through rather than decoded.
    """
    import io

    from PIL import Image

    from app.main import _resize_image

    monkeypatch.setattr("app.main.config.MAX_IMAGE_PIXELS", 100)

    buf = io.BytesIO()
    Image.new("RGB", (40, 40)).save(buf, format="PNG")  # 1600 px, over the cap

    with pytest.raises(ValueError, match="megapixels"):
        _resize_image(buf.getvalue(), 50, True)


def test_resize_image_still_resizes_within_the_cap() -> None:
    import io

    from PIL import Image

    from app.main import _resize_image

    buf = io.BytesIO()
    Image.new("RGB", (400, 400), color=(10, 20, 30)).save(buf, format="PNG")

    content, mimetype = _resize_image(buf.getvalue(), 50, True)

    assert mimetype == "image/webp"
    with Image.open(io.BytesIO(content)) as out:
        assert max(out.size) <= 50


def _at_day(monkeypatch: pytest.MonkeyPatch, day: int) -> None:
    # Midday, so float rounding can't push it across a day boundary.
    monkeypatch.setattr(
        "app.media.time.time", lambda: (day + 0.5) * media.EXPIRY_PERIOD
    )


def _expires_of(proxied_url: str) -> int:
    return int(proxied_url.split("/proxy/media/")[1].split("/")[0])


def test_proxied_media_url_is_stable_within_a_bucket(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    url = "https://example.com/pic.png"
    first_day = 7 * 3000  # first day of a bucket
    urls = set()
    for day in range(first_day, first_day + media.EXPIRY_LENGTH):
        _at_day(monkeypatch, day)
        urls.add(media.proxied_media_url(url))
    assert len(urls) == 1

    _at_day(monkeypatch, first_day + media.EXPIRY_LENGTH)
    assert media.proxied_media_url(url) not in urls


def test_proxied_media_url_keeps_at_least_expiry_length_days(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    url = "https://example.com/pic.png"
    first_day = 7 * 3000
    last_day = first_day + media.EXPIRY_LENGTH - 1

    _at_day(monkeypatch, first_day)
    assert _expires_of(media.proxied_media_url(url)) - first_day == 14

    _at_day(monkeypatch, last_day)
    proxied = media.proxied_media_url(url)
    expires = _expires_of(proxied)
    assert expires - last_day == 8
    sig = proxied.split("/proxy/media/")[1].split("/")[1]

    _at_day(monkeypatch, expires)
    media.verify_proxied_media_sig(expires, url, sig)  # last valid day

    _at_day(monkeypatch, expires + 1)
    with pytest.raises(media.InvalidProxySignatureError):
        media.verify_proxied_media_sig(expires, url, sig)


def test_previously_issued_daily_url_still_verifies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Links minted before bucketing (`today + EXPIRY_LENGTH`) keep working.
    url = "https://example.com/pic.png"
    day = 7 * 3000 + 3
    _at_day(monkeypatch, day)
    old_expires = day + media.EXPIRY_LENGTH

    media.verify_proxied_media_sig(
        old_expires, url, media.proxied_media_sig(old_expires, url)
    )


def test_inline_imgs_cache_follows_the_expiry_bucket(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.templates import _update_inline_imgs

    content = '<p><img src="https://example.com/inline.png"></p>'
    first_day = 7 * 3000

    _at_day(monkeypatch, first_day)
    before = _update_inline_imgs(content)
    _at_day(monkeypatch, first_day + 1)
    assert _update_inline_imgs(content) is before  # same bucket: cache hit

    _at_day(monkeypatch, first_day + media.EXPIRY_LENGTH)
    after = _update_inline_imgs(content)
    assert after != before
    assert str(media.current_expiry()) in after


def test_clean_html_is_memoized_per_expiry_bucket_and_inputs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from activitypub.actor import LOCAL_ACTOR
    from activitypub.ap_object import RemoteObject
    from app import templates

    calls = []
    real_clean = templates.bleach.clean

    def _counting_clean(*args, **kwargs):
        calls.append(1)
        return real_clean(*args, **kwargs)

    monkeypatch.setattr(templates.bleach, "clean", _counting_clean)
    templates._CLEAN_HTML_CACHE.clear()

    def _note(ap_id: str, emoji_url: str) -> RemoteObject:
        return RemoteObject(
            {
                "type": "Note",
                "id": ap_id,
                "attributedTo": LOCAL_ACTOR.ap_id,
                "content": "x",
                "tag": [{"type": "Emoji", "name": ":e:", "icon": {"url": emoji_url}}],
            },
            LOCAL_ACTOR,
        )

    html = '<p class="x" title="t">:e: <img src="https://example.com/i.png"></p>'
    remote = _note("https://remote.example/n/1", "https://remote.example/e.png")
    first_day = 7 * 3000

    _at_day(monkeypatch, first_day)
    before = templates._clean_html(html, remote)
    assert templates._clean_html(html, remote) == before
    assert len(calls) == 1  # second call: cache hit

    # Another note with the same html but a different emoji: own entry
    other_emoji = _note("https://remote.example/n/2", "https://remote.example/f.png")
    assert templates._clean_html(html, other_emoji) != before

    # Local notes keep every attribute: own entry
    local = _note(templates.config.ID + "/o/1", "https://remote.example/e.png")
    assert templates._clean_html(html, local) != before

    # New expiry bucket: recomputed, with the new signatures
    _at_day(monkeypatch, first_day + media.EXPIRY_LENGTH)
    after = templates._clean_html(html, remote)
    assert after != before
    assert str(media.current_expiry()) in after


@pytest.mark.parametrize(
    "upstream_type,expected_type,is_download",
    [
        ("text/html; charset=utf-8", "application/octet-stream", True),
        ("application/javascript", "application/octet-stream", True),
        ("image/svg+xml", "application/octet-stream", True),
        ("image/png", "image/png", False),
    ],
)
def test_proxy_media_never_serves_remote_active_content_type(
    client: TestClient,
    respx_mock,
    upstream_type: str,
    expected_type: str,
    is_download: bool,
) -> None:
    # The proxy serves remote bytes from the instance's own origin, so a
    # remote text/html or script type must never be passed through.
    import httpx

    url = f"https://example.com/active-{expected_type.replace('/', '-')}-{is_download}"
    respx_mock.get(url).mock(
        return_value=httpx.Response(
            200,
            content=b"<script>alert(1)</script>",
            headers={"content-type": upstream_type},
        )
    )
    path = media.proxied_media_url(url).removeprefix(config.BASE_URL)

    response = client.get(path)

    assert response.status_code == 200
    assert response.headers["content-type"] == expected_type
    assert ("content-disposition" in response.headers) is is_download
    assert response.headers["content-security-policy"] == media.UNTRUSTED_MEDIA_CSP


def test_proxy_media_resized_fallback_never_serves_remote_html(
    client: TestClient, respx_mock
) -> None:
    # Not an image, so resizing fails and the original bytes are served.
    import httpx

    url = "https://example.com/not-an-image.html"
    respx_mock.get(url).mock(
        return_value=httpx.Response(
            200,
            content=b"<script>alert(1)</script>",
            headers={"content-type": "text/html"},
        )
    )
    path = media.resized_media_url(url, 50).removeprefix(config.BASE_URL)

    response = client.get(path)

    assert response.status_code == 200
    assert response.headers["content-type"] == "application/octet-stream"
    assert response.headers["content-disposition"] == "attachment"
    assert response.headers["content-security-policy"] == media.UNTRUSTED_MEDIA_CSP


def test_regular_pages_keep_the_default_csp(client: TestClient) -> None:
    response = client.get("/")

    assert "sandbox" not in response.headers["content-security-policy"]
    assert "default-src 'self'" in response.headers["content-security-policy"]


@pytest.mark.parametrize("accept", ["image/webp,*/*", "*/*"])
def test_proxy_media_resized_varies_on_accept(
    client: TestClient, respx_mock, accept: str
) -> None:
    # The resized body is webp or not depending on Accept, under a 1-year
    # max-age: shared caches (nginx proxy_cache) must key on Accept. Checked
    # on a fresh resize and on the in-process cache hit that follows.
    import io

    import httpx
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (100, 100)).save(buf, format="PNG")
    url = f"https://example.com/vary-{accept.count('webp')}.png"
    respx_mock.get(url).mock(
        return_value=httpx.Response(
            200, content=buf.getvalue(), headers={"content-type": "image/png"}
        )
    )
    path = media.resized_media_url(url, 50).removeprefix(config.BASE_URL)

    for _ in range(2):
        response = client.get(path, headers={"Accept": accept})
        assert response.status_code == 200
        assert "Accept" in response.headers["vary"].split(", ")


def test_proxy_media_resized_caps_the_buffered_source(
    client: TestClient, respx_mock, monkeypatch
) -> None:
    import gzip

    import httpx

    from app import main

    monkeypatch.setattr(main, "_MAX_RESIZE_SOURCE_BYTES", 64 * 1024)
    url = "https://example.com/bomb.png"
    respx_mock.get(url).mock(
        return_value=httpx.Response(
            200,
            content=gzip.compress(b"\0" * (1024 * 1024)),
            headers={"content-type": "image/png", "content-encoding": "gzip"},
        )
    )
    path = media.resized_media_url(url, 50).removeprefix(config.BASE_URL)

    assert client.get(path).status_code == 413
