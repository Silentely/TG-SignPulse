from __future__ import annotations

from pathlib import Path

from fastapi.staticfiles import StaticFiles
from starlette.responses import Response

SPA_NO_CACHE = "no-cache, no-store, must-revalidate"
HASHED_ASSET_CACHE = "public, max-age=31536000, immutable"

_NO_CACHE_ROOT_FILES = frozenset(
    {
        "index.html",
        "sw.js",
        "registersw.js",
        "theme-init.js",
        "manifest.webmanifest",
    }
)

_STATIC_EXTENSIONS = frozenset(
    {
        ".js",
        ".mjs",
        ".css",
        ".map",
        ".html",
        ".htm",
        ".json",
        ".webmanifest",
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".svg",
        ".ico",
        ".webp",
        ".woff",
        ".woff2",
        ".ttf",
        ".eot",
        ".txt",
        ".xml",
        ".wasm",
        ".pdf",
    }
)


def apply_static_cache_headers(
    response: Response, relative_path: Path | str
) -> Response:
    """按静态资源类型设置缓存头；不覆盖上游显式设置的值。"""
    if "cache-control" in response.headers:
        return response
    rel = Path(str(relative_path).lstrip("/"))
    name = rel.name.lower()
    if name in _NO_CACHE_ROOT_FILES or rel.suffix.lower() in (".html", ".htm"):
        response.headers["cache-control"] = SPA_NO_CACHE
    elif rel.parts and rel.parts[0].lower() == "assets":
        response.headers["cache-control"] = HASHED_ASSET_CACHE
    return response


def should_skip_spa_fallback(full_path: str) -> bool:
    """缺失的 PWA/静态资源路径必须 404，不能回退成 SPA 的 index.html。"""
    rel = full_path.strip("/")
    if not rel:
        return False
    lower = rel.lower()
    if lower in ("sw.js", "registersw.js", "theme-init.js"):
        return True
    if lower.startswith("workbox-"):
        return True
    path = Path(rel)
    if path.parts and path.parts[0].lower() == "assets":
        return True
    return path.suffix.lower() in _STATIC_EXTENSIONS


class ImmutableStaticFiles(StaticFiles):
    """为挂载的 hashed 静态资源补齐 immutable 缓存头。"""

    async def get_response(self, path: str, scope) -> Response:
        response = await super().get_response(path, scope)
        if response.status_code in (200, 304):
            apply_static_cache_headers(response, Path("assets") / path)
        return response
