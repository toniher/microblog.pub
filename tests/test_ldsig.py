import base64
from copy import deepcopy

import httpx
import pytest
from Crypto.Hash import SHA256
from Crypto.Signature import PKCS1_v1_5
from respx import MockRouter

from activitypub import activitypub as ap
from activitypub.tests import factories
from app import ldsig
from app.database import AsyncSession
from app.key import Key

_SAMPLE_CREATE = {
    "type": "Create",
    "actor": "https://microblog.pub",
    "object": {
        "type": "Note",
        "sensitive": False,
        "cc": ["https://microblog.pub/followers"],
        "to": ["https://www.w3.org/ns/activitystreams#Public"],
        "content": "<p>Hello world!</p>",
        "tag": [],
        "attributedTo": "https://microblog.pub",
        "published": "2018-05-21T15:51:59Z",
        "id": "https://microblog.pub/outbox/988179f13c78b3a7/activity",
        "url": "https://microblog.pub/note/988179f13c78b3a7",
    },
    "@context": ap.AS_EXTENDED_CTX,
    "published": "2018-05-21T15:51:59Z",
    "to": ["https://www.w3.org/ns/activitystreams#Public"],
    "cc": ["https://microblog.pub/followers"],
    "id": "https://microblog.pub/outbox/988179f13c78b3a7",
}


@pytest.mark.asyncio
async def test_linked_data_sig(
    async_db_session: AsyncSession,
    respx_mock: MockRouter,
) -> None:
    privkey, pubkey = factories.generate_key()
    ra = factories.RemoteActorFactory(
        base_url="https://microblog.pub",
        username="dev",
        public_key=pubkey,
    )
    k = Key(ra.ap_id, f"{ra.ap_id}#main-key")
    k.load(privkey)
    respx_mock.get(ra.ap_id).mock(return_value=httpx.Response(200, json=ra.ap_actor))

    doc = deepcopy(_SAMPLE_CREATE)

    ldsig.generate_signature(doc, k)
    assert (await ldsig.verify_signature(async_db_session, doc)) is True


@pytest.mark.asyncio
async def test_linked_data_sig_rejects_actor_impersonation(
    async_db_session: AsyncSession,
    respx_mock: MockRouter,
) -> None:
    # An attacker signs an activity with their own valid key but claims the
    # activity is authored by a different (victim) actor. The signature is
    # cryptographically valid for the attacker's key, but the key owner does
    # not match the claimed actor, so verification must fail.
    privkey, pubkey = factories.generate_key()
    attacker = factories.RemoteActorFactory(
        base_url="https://attacker.example",
        username="attacker",
        public_key=pubkey,
    )
    k = Key(attacker.ap_id, f"{attacker.ap_id}#main-key")
    k.load(privkey)
    respx_mock.get(attacker.ap_id).mock(
        return_value=httpx.Response(200, json=attacker.ap_actor)
    )

    # Build a genuinely valid RsaSignature2017 whose `creator` is the
    # attacker's key while `actor` stays the victim. Signing manually (rather
    # than via generate_signature, which derives creator from actor) so the
    # signature actually validates for the attacker's key — the only remaining
    # defense is the key-owner/actor binding.
    doc = deepcopy(_SAMPLE_CREATE)
    options = {
        "type": "RsaSignature2017",
        "creator": f"{attacker.ap_id}#main-key",
        "created": "2018-05-21T15:51:59Z",
    }
    doc["signature"] = options
    to_be_signed = ldsig._options_hash(doc) + ldsig._doc_hash(doc)
    assert k.privkey is not None
    signer = PKCS1_v1_5.new(k.privkey)
    digest = SHA256.new()
    digest.update(to_be_signed.encode("utf-8"))
    options["signatureValue"] = base64.b64encode(signer.sign(digest)).decode("utf-8")

    assert (await ldsig.verify_signature(async_db_session, doc)) is False


def test_document_loader_has_a_timeout() -> None:
    """pyld dereferences the payload's `@context`, and for an inbox POST that
    URL is attacker-chosen. requests.get() without a timeout waits forever, so
    a host that accepts the connection and stays silent parks the caller for
    good.
    """
    # pyld's RequestsDocumentLoader passes .kwargs to session.get()
    assert "timeout" in ldsig.requests_loader.kwargs, (
        "requests_document_loader() must be built with a timeout= kwarg; it "
        "forwards kwargs straight to requests.get()"
    )


def test_document_loader_refuses_private_addresses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A crafted `@context` must not become a probe of the host's own network."""
    from app.utils import url as url_utils

    # tests.toml sets debug=true, which makes is_url_valid() allow everything
    # so local federation testing works. Turn it off to exercise the guard.
    monkeypatch.setattr(url_utils, "DEBUG", False)
    url_utils.check_url.cache_clear()
    url_utils._resolve.cache_clear()

    with pytest.raises(url_utils.InvalidURLError):
        ldsig._loader("http://127.0.0.1:8080/evil-context", {"headers": {}})

    url_utils.check_url.cache_clear()


@pytest.mark.asyncio
async def test_doc_hash_async_matches_sync() -> None:
    """The async wrapper the inbox handler uses must be a pure offload."""
    doc = deepcopy(_SAMPLE_CREATE)
    assert (await ldsig.doc_hash_async(doc)) == ldsig._doc_hash(doc)


@pytest.mark.asyncio
async def test_jsonld_contexts_are_served_offline(
    async_db_session: AsyncSession,
    respx_mock: MockRouter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The autouse `offline_jsonld_contexts` fixture: signing and verifying
    work with the real (network) loader made to fail."""

    def _no_network(url, options):
        raise AssertionError(f"fetched {url} over the network")

    monkeypatch.setattr(ldsig, "requests_loader", _no_network)
    # Same key id as `test_linked_data_sig`, different keypair.
    from app.httpsig import _KEY_CACHE

    _KEY_CACHE.clear()

    privkey, pubkey = factories.generate_key()
    ra = factories.RemoteActorFactory(
        base_url="https://microblog.pub", username="dev", public_key=pubkey
    )
    k = Key(ra.ap_id, f"{ra.ap_id}#main-key")
    k.load(privkey)
    respx_mock.get(ra.ap_id).mock(return_value=httpx.Response(200, json=ra.ap_actor))

    doc = deepcopy(_SAMPLE_CREATE)
    ldsig.generate_signature(doc, k)
    assert (await ldsig.verify_signature(async_db_session, doc)) is True


def test_document_loader_refuses_redirect_to_private_address(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`requests` follows redirects itself; the response hook must vet them."""
    import requests

    from app.utils import url as url_utils

    monkeypatch.setattr(url_utils, "DEBUG", False)
    url_utils.check_url.cache_clear()

    resp = requests.Response()
    resp.status_code = 302
    resp.url = "https://93.184.216.34/ctx"
    resp.headers["Location"] = "http://169.254.169.254/latest/meta-data"

    with pytest.raises(url_utils.InvalidURLError):
        ldsig._refuse_unsafe_redirect(resp)

    url_utils.check_url.cache_clear()
