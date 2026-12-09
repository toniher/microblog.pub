from pathlib import Path
from typing import Generator

import pytest
from babel.messages.catalog import Catalog
from babel.messages.mofile import write_mo
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app import i18n as app_i18n


@pytest.fixture
def fr_catalog(tmp_path: Path) -> Generator[None, None, None]:
    mo_dir = tmp_path / "fr" / "LC_MESSAGES"
    mo_dir.mkdir(parents=True)

    catalog = Catalog(locale="fr")
    catalog.add("Skip to content", "Passer au contenu")
    with open(mo_dir / "messages.mo", "wb") as f:
        write_mo(f, catalog)

    original_dirs = app_i18n.TRANSLATIONS_DIRS
    original_locales = app_i18n.AVAILABLE_LOCALES
    app_i18n.TRANSLATIONS_DIRS = [tmp_path]
    app_i18n.AVAILABLE_LOCALES = {"en", "fr"}
    app_i18n.get_translations.cache_clear()
    try:
        yield
    finally:
        app_i18n.TRANSLATIONS_DIRS = original_dirs
        app_i18n.AVAILABLE_LOCALES = original_locales
        app_i18n.get_translations.cache_clear()


def test_public_page_negotiates_accept_language(
    client: TestClient, db: Session, fr_catalog: None
) -> None:
    response = client.get("/", headers={"Accept-Language": "fr"})
    assert response.status_code == 200
    assert 'lang="fr"' in response.text
    assert "Passer au contenu" in response.text


def test_public_page_falls_back_to_english_by_default(
    client: TestClient, db: Session, fr_catalog: None
) -> None:
    response = client.get("/")
    assert response.status_code == 200
    assert 'lang="en"' in response.text
    assert "Skip to content" in response.text


def test_public_page_falls_back_for_unavailable_locale(
    client: TestClient, db: Session, fr_catalog: None
) -> None:
    response = client.get("/", headers={"Accept-Language": "de"})
    assert response.status_code == 200
    assert 'lang="en"' in response.text
    assert "Skip to content" in response.text


def test_admin_route_negotiates_accept_language(
    client: TestClient, db: Session, fr_catalog: None
) -> None:
    # The admin UI negotiates `Accept-Language` the same way public pages do.
    response = client.get("/admin/login", headers={"Accept-Language": "fr"})
    assert response.status_code == 200
    assert 'lang="fr"' in response.text
    assert "Passer au contenu" in response.text


def test_admin_route_falls_back_to_language_code_by_default(
    client: TestClient, db: Session, fr_catalog: None
) -> None:
    response = client.get("/admin/login")
    assert response.status_code == 200
    assert 'lang="en"' in response.text
    assert "Skip to content" in response.text


@pytest.mark.parametrize(
    "header,expected",
    [
        ("ca-ES-valencia", "ca@valencia"),
        ("ca-valencia,ca;q=0.9", "ca@valencia"),
        ("fr, ca-ES-valencia;q=0.5", "fr"),
        ("ca", "ca"),
    ],
)
def test_negotiate_valencian(header: str, expected: str) -> None:
    assert app_i18n.negotiate_locale(header) == expected


def test_parse_accept_language() -> None:
    assert app_i18n._parse_accept_language("fr-CH, fr;q=0.9 , en ; q=0.8, *") == [
        "fr_CH",
        "fr",
        "en",
    ]


def test_parse_accept_language_is_linear_on_adversarial_input() -> None:
    import time

    started = time.monotonic()
    app_i18n._parse_accept_language("a" + " " * 20000 + "!")
    app_i18n._parse_accept_language(("a" + " " * 500 + ";") * 40)
    assert time.monotonic() - started < 0.1
