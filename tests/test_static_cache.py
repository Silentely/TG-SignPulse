from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import Response
from fastapi.testclient import TestClient

from backend.core.static_cache import (
    HASHED_ASSET_CACHE,
    SPA_NO_CACHE,
    ImmutableStaticFiles,
    apply_static_cache_headers,
    should_skip_spa_fallback,
)


def test_apply_static_cache_headers_rules():
    html = apply_static_cache_headers(Response("ok"), "index.html")
    assert html.headers["cache-control"] == SPA_NO_CACHE

    nested_html = apply_static_cache_headers(Response("ok"), "pages/about.html")
    assert nested_html.headers["cache-control"] == SPA_NO_CACHE

    for name in ("sw.js", "registerSW.js", "theme-init.js", "manifest.webmanifest"):
        resp = apply_static_cache_headers(Response("ok"), name)
        assert resp.headers["cache-control"] == SPA_NO_CACHE, name

    asset = apply_static_cache_headers(Response("ok"), "assets/app-abc123.js")
    assert asset.headers["cache-control"] == HASHED_ASSET_CACHE

    explicit = Response("ok", headers={"Cache-Control": "private, max-age=1"})
    apply_static_cache_headers(explicit, "assets/app-abc123.js")
    assert explicit.headers["cache-control"] == "private, max-age=1"

    icon = apply_static_cache_headers(Response("ok"), "favicon.svg")
    assert "cache-control" not in icon.headers


def test_should_skip_spa_fallback_for_missing_static_and_pwa_paths():
    for path in (
        "sw.js",
        "/sw.js",
        "registerSW.js",
        "workbox-abcd1234.js",
        "assets/app-abc.js",
        "assets/missing",
        "missing.png",
        "nested/style.css",
    ):
        assert should_skip_spa_fallback(path) is True, path

    for path in ("", "/", "tasks", "settings/profile", "dashboard"):
        assert should_skip_spa_fallback(path) is False, path


def test_immutable_static_files_sets_cache_header(tmp_path: Path):
    assets = tmp_path / "assets"
    assets.mkdir()
    (assets / "app-abc123.js").write_text("console.log(1)", encoding="utf-8")

    test_app = FastAPI()
    test_app.mount(
        "/assets",
        ImmutableStaticFiles(directory=str(assets)),
        name="assets",
    )

    client = TestClient(test_app)
    resp = client.get("/assets/app-abc123.js")
    assert resp.status_code == 200
    assert resp.headers["cache-control"] == HASHED_ASSET_CACHE
    assert client.get("/assets/missing.js").status_code == 404


def test_spa_serving_cache_headers_and_missing_pwa_404(tmp_path: Path, monkeypatch):
    from backend import main as main_mod

    web_dir = tmp_path / "web"
    web_dir.mkdir()
    (web_dir / "index.html").write_text("<!doctype html><html><body>spa</body></html>")
    (web_dir / "theme-init.js").write_text("/* theme */")
    (web_dir / "about.html").write_text("<html>about</html>")
    (web_dir / "favicon.svg").write_text("<svg/>")

    monkeypatch.setattr(main_mod, "web_dir", web_dir)
    client = TestClient(main_mod.app)

    index = client.get("/")
    assert index.status_code == 200
    assert index.headers["cache-control"] == SPA_NO_CACHE
    assert index.headers["content-security-policy"].startswith("default-src 'self'")
    assert "x-request-id" in index.headers

    spa_route = client.get("/tasks/some-route")
    assert spa_route.status_code == 200
    assert spa_route.text == index.text
    assert spa_route.headers["cache-control"] == SPA_NO_CACHE

    about = client.get("/about")
    assert about.status_code == 200
    assert about.text == "<html>about</html>"
    assert about.headers["cache-control"] == SPA_NO_CACHE

    theme = client.get("/theme-init.js")
    assert theme.status_code == 200
    assert theme.headers["cache-control"] == SPA_NO_CACHE

    for missing in ("/sw.js", "/registerSW.js", "/workbox-abcd1234.js", "/missing.png"):
        resp = client.get(missing)
        assert resp.status_code == 404, missing
        assert "spa" not in resp.text, missing

    api_missing = client.get("/api/nonexistent")
    assert api_missing.status_code == 404
    assert api_missing.headers["cache-control"] == "no-store, private"


def test_index_html_uses_external_theme_script_and_has_no_inline_script():
    repo_root = Path(__file__).resolve().parent.parent
    index_html = (repo_root / "frontend" / "index.html").read_text(encoding="utf-8")
    theme_init = (repo_root / "frontend" / "public" / "theme-init.js").read_text(
        encoding="utf-8"
    )

    assert '<script src="/theme-init.js"></script>' in index_html
    assert "<script>\n" not in index_html
    assert "prefers-color-scheme: dark" not in index_html
    assert "prefers-color-scheme: dark" in theme_init
    assert "tg-signer-locale" in theme_init
