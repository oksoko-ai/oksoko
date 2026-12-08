"""Offline checks for the unified panel's packaged assets and design tokens."""

import re
import shutil
import subprocess
import unittest
from pathlib import Path

if __package__:
    from . import test_v057_auth_flow_and_api as panel_fixture
else:
    import test_v057_auth_flow_and_api as panel_fixture
from oksoko.ui.assets import ASSET_PATHS, detect_default_language, load_asset, render_index_html
from oksoko.web import PanelServer
from oksoko.web_theme import THEME_CSS

STATIC = Path(__file__).resolve().parents[1] / "src" / "oksoko" / "ui" / "static"
MIME_BY_SUFFIX = {".html": "text/html", ".css": "text/css", ".js": "text/javascript"}

UNSAFE_STATIC_CODE = re.compile(
    r"\b(?:innerHTML|outerHTML|insertAdjacentHTML)\b|\beval\s*\(|\bnew\s+Function\b"
    r"|<script\b[^>]*\bsrc\s*=\s*['\"]?\s*(?:https?:)?//"
    r"|<link\b[^>]*\bhref\s*=\s*['\"]?\s*(?:https?:)?//"
    r"|\burl\s*\(\s*['\"]?\s*(?:https?:)?//",
    re.IGNORECASE,
)


def relative_luminance(color):
    if not re.fullmatch(r"#[0-9a-fA-F]{6}", color):
        raise ValueError(f"Expected an opaque hex color, got {color!r}")
    rgb = [int(color[index:index + 2], 16) / 255 for index in (1, 3, 5)]
    linear = [value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4 for value in rgb]
    return sum(value * weight for value, weight in zip(linear, (0.2126, 0.7152, 0.0722)))


def contrast_ratio(first, second):
    dark, light = sorted((relative_luminance(first), relative_luminance(second)))
    return (light + 0.05) / (dark + 0.05)


def token_values(css):
    return dict(re.findall(r"--([\w-]+)\s*:\s*([^;]+);", css))


def resolve_color(tokens, name):
    value = tokens[name].strip()
    alias = re.fullmatch(r"var\(--([\w-]+)\)", value)
    return resolve_color(tokens, alias[1]) if alias else value


class UnifiedPanelAssetsTests(panel_fixture.LocalStateCase):
    def test_all_static_files_are_allowlisted_and_served(self):
        expected = {"/app": "index.html", "/app/": "index.html"}
        expected.update({
            f"/app/{relative}": relative
            for file in STATIC.rglob("*")
            if file.is_file() and (relative := file.relative_to(STATIC).as_posix()) != "index.html"
        })
        self.assertEqual({url: relative for url, (relative, _) in ASSET_PATHS.items()}, expected)
        self.assertIn("/app/js/app.js", expected)

        server = self.run_server(PanelServer)
        connection = self.connection(*server.server_address, timeout=5)
        self.addCleanup(connection.close)
        for url, relative in expected.items():
            with self.subTest(url=url):
                data = (STATIC / relative).read_bytes()
                media = MIME_BY_SUFFIX[Path(relative).suffix] + "; charset=utf-8"
                self.assertTrue(data)
                self.assertEqual(load_asset(url), (data, media))
                connection.request("GET", url)
                response = connection.getresponse()
                self.assertEqual(response.status, 200)
                self.assertEqual(response.getheader("Content-Type"), media)
                self.assertEqual(response.read(), data)
                directives = response.getheader("Content-Security-Policy").split("; ")
                for directive in ("default-src 'none'", "script-src 'self'", "style-src 'self'"):
                    self.assertIn(directive, directives)


class UnifiedPanelDesignTests(unittest.TestCase):
    def test_asset_loader_rejects_paths_outside_exact_allowlist(self):
        for url in (
            "/app/../web.py", "/app/js/../index.html", "/app/%2e%2e/web.py",
            "/app/js/%2e%2e%2findex.html", "/app/js/..\\index.html",
            "/app//js/app.js", "/app/js/app.js?version=1", "/app/index.html",
            "../ui/static/index.html", "/app/js/missing.js",
        ):
            with self.subTest(url=url):
                self.assertIsNone(load_asset(url))

    def test_static_assets_avoid_unsafe_dom_and_external_subresources(self):
        for file in STATIC.rglob("*"):
            if file.is_file():
                with self.subTest(asset=file.relative_to(STATIC)):
                    self.assertNotRegex(file.read_text(encoding="utf-8"), UNSAFE_STATIC_CODE)

    def test_design_token_text_contrast_in_both_color_schemes(self):
        self.assertNotIn(b"prefers-color-scheme", THEME_CSS)
        light_css, dark_css = THEME_CSS.decode("ascii").split(':root[data-theme="dark"]')
        light = token_values(light_css)
        dark = {**light, **token_values(dark_css)}
        self.assertEqual((STATIC / "css/tokens.css").read_text(encoding="utf-8").strip(),
                         THEME_CSS.decode("ascii").strip())
        text_pairs = [
            (foreground, background)
            for foreground in ("ink", "muted")
            for background in ("paper", "sidebar", "surface", "raised", "quiet")
        ] + [
            (foreground, background)
            for foreground in ("accent", "attention")
            for background in ("paper", "surface")
        ] + [
            ("on-accent", "accent"), ("on-copper-soft", "copper-soft"),
            ("on-copper", "brand-copper"), ("rail-active-ink", "rail-active-bg"),
            ("attention", "attention-surface"), ("error", "danger-surface"),
            *((name, f"{name}-surface") for name in ("ok", "warn", "danger", "info")),
        ]
        for scheme, tokens in (("light", light), ("dark", dark)):
            for foreground, background in text_pairs:
                with self.subTest(scheme=scheme, foreground=foreground, background=background):
                    ratio = contrast_ratio(resolve_color(tokens, foreground), resolve_color(tokens, background))
                    self.assertGreaterEqual(ratio, 4.5, f"Contrast ratio: {ratio:.3f}:1")

    def test_javascript_files_pass_node_syntax_check(self):
        node = shutil.which("node")
        if node is None:
            self.skipTest("node is not installed")
        files = sorted((STATIC / "js").rglob("*.js"))
        self.assertTrue(files)
        for file in files:
            with self.subTest(asset=file.relative_to(STATIC)):
                # Pipe as a module: the panel scripts are ES modules, not CommonJS.
                result = subprocess.run(
                    [node, "--input-type=module", "--check"], input=file.read_bytes(),
                    capture_output=True, timeout=30, check=False,
                )
                self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))

    def test_accept_language_quality_order_and_fallback(self):
        for header, expected in (
            (None, "en"), ("", "en"), ("de-DE, fr;q=0.8", "en"), ("*", "en"),
            ("TR-tr", "tr"), ("en-US, tr;q=0.5", "en"), ("en;q=0.3, TR;q=0.9", "tr"),
            ("fr, tr;q=0.5", "tr"), ("en;q=0.8, tr;q=0.8", "en"),
            ("tr;q=0.8, en;q=0.8", "tr"), ("tr;q=0", "en"),
            ("tr;q=bogus, en;q=0.3", "en"), ("tr;q=1.1", "en"),
        ):
            with self.subTest(header=header):
                self.assertEqual(detect_default_language(header), expected)
                self.assertIn(f'<html lang="{expected}">'.encode("ascii"), render_index_html(header))

    def test_localized_copy_stays_free_of_terminal_commands(self):
        copy = (STATIC / "js/i18n.js").read_text(encoding="utf-8").casefold()
        for command in ("claude /login", "codex login", "oksoko agents ", "oksoko web", "bash "):
            with self.subTest(command=command):
                self.assertNotIn(command, copy)
