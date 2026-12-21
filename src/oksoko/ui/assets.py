"""Exact-path registry for the browser panel's packaged assets."""

from functools import lru_cache
from pathlib import Path
import re
from types import MappingProxyType


_STATIC = Path(__file__).with_name("static")
_HTML = "text/html; charset=utf-8"
_CSS = "text/css; charset=utf-8"
_JS = "text/javascript; charset=utf-8"

ASSET_PATHS = MappingProxyType({
    "/app": ("index.html", _HTML),
    "/app/": ("index.html", _HTML),
    "/app/css/tokens.css": ("css/tokens.css", _CSS),
    "/app/css/base.css": ("css/base.css", _CSS),
    "/app/css/components.css": ("css/components.css", _CSS),
    "/app/css/views.css": ("css/views.css", _CSS),
    "/app/js/app.js": ("js/app.js", _JS),
    "/app/js/dom.js": ("js/dom.js", _JS),
    "/app/js/icons.js": ("js/icons.js", _JS),
    "/app/js/i18n.js": ("js/i18n.js", _JS),
    "/app/js/api.js": ("js/api.js", _JS),
    "/app/js/store.js": ("js/store.js", _JS),
    "/app/js/router.js": ("js/router.js", _JS),
    "/app/js/qr.js": ("js/qr.js", _JS),
    "/app/js/views/councils.js": ("js/views/councils.js", _JS),
    "/app/js/views/jobs.js": ("js/views/jobs.js", _JS),
    "/app/js/views/chat.js": ("js/views/chat.js", _JS),
    "/app/js/views/agents.js": ("js/views/agents.js", _JS),
    "/app/js/views/projects.js": ("js/views/projects.js", _JS),
    "/app/js/views/settings.js": ("js/views/settings.js", _JS),
    "/app/js/components/setup-modal.js": ("js/components/setup-modal.js", _JS),
})


@lru_cache(maxsize=len(ASSET_PATHS))
def _read_asset(relative: str) -> bytes:
    return (_STATIC / relative).read_bytes()


def load_asset(path: str) -> tuple[bytes, str] | None:
    entry = ASSET_PATHS.get(path)
    if entry is None:
        return None
    relative, media = entry
    return _read_asset(relative), media


def detect_default_language(accept_language: str | None) -> str:
    """Choose the best supported language by quality, then header order."""
    best = ("en", 0.0)
    for entry in (accept_language or "").split(","):
        tag, *parameters = entry.strip().lower().split(";")
        language = tag.strip().split("-", 1)[0]
        if language not in {"tr", "en", "*"}:
            continue
        quality = 1.0
        if parameters:
            match = re.fullmatch(r"q\s*=\s*(0(?:\.[0-9]{0,3})?|1(?:\.0{0,3})?)",
                                 parameters[0].strip())
            quality = float(match[1]) if match and len(parameters) == 1 else 0.0
        if quality > best[1]:
            best = ("en" if language == "*" else language, quality)
    return best[0]


def render_index_html(accept_language: str | None = None) -> bytes:
    language = detect_default_language(accept_language)
    return _read_asset("index.html").replace(b'<html lang="en">', f'<html lang="{language}">'.encode("ascii"), 1)
