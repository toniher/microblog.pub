from types import SimpleNamespace

from mistletoe import Document

from app.source import CustomRenderer


def _render_mention(actor: SimpleNamespace) -> str:
    with CustomRenderer(mentioned_actors={"@toto@remote.example": actor}) as r:  # type: ignore[dict-item]  # noqa: E501
        return r.render(Document("hi @toto@remote.example"))


def test_mention_escapes_remote_actor_values() -> None:
    # `url` and the handle come from the remote actor document.
    html = _render_mention(
        SimpleNamespace(
            ap_id="https://remote.example/users/toto",
            url='https://remote.example/@toto" hx-get="/admin/x',
            handle="@toto<img src=x onerror=alert(1)>",
        )
    )
    assert 'hx-get="' not in html
    assert "<img" not in html
    assert "&quot; hx-get=&quot;" in html


def test_mention_falls_back_to_ap_id_for_non_http_url() -> None:
    html = _render_mention(
        SimpleNamespace(
            ap_id="https://remote.example/users/toto",
            url="javascript:alert(1)",
            handle="@toto@remote.example",
        )
    )
    assert "javascript:" not in html
    assert 'href="https://remote.example/users/toto"' in html
