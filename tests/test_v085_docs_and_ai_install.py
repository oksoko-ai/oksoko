"""Regression checks for v0.8.5 documentation integrity and AI-assisted setup."""

from __future__ import annotations

import re
import subprocess
import unittest
from pathlib import Path

from oksoko import __version__


ROOT = Path(__file__).resolve().parents[1]
_FENCE_RE = re.compile(r"```[\s\S]*?```")
_LINK_RE = re.compile(r"\[[^\]]+\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
_HEADING_RE = re.compile(r"^#{1,6}\s+(.*)$")


def _github_slug(heading: str) -> str:
    """Approximate GitHub Flavored Markdown anchor generation accurately."""
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", heading.strip())
    text = text.replace("`", "")
    text = text.lower()
    text = re.sub(r"[^\w\s-]", "", text, flags=re.UNICODE)
    text = text.strip().replace(" ", "-")
    return text


def _headings_for(path: Path) -> set[str]:
    seen: dict[str, int] = {}
    slugs: set[str] = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        match = _HEADING_RE.match(line)
        if not match:
            continue
        base = _github_slug(match.group(1))
        if base in seen:
            seen[base] += 1
            slugs.add(f"{base}-{seen[base]}")
        else:
            seen[base] = 0
            slugs.add(base)
    return slugs


def _tracked_markdown_files() -> list[Path]:
    output = subprocess.check_output(
        ["git", "-C", str(ROOT), "ls-files", "*.md"],
        text=True,
    )
    return [ROOT / rel for rel in output.splitlines() if rel.strip()]


class V085DocsAndAiInstallTests(unittest.TestCase):
    def test_all_relative_markdown_links_and_active_anchors_resolve(self) -> None:
        md_files = _tracked_markdown_files()
        heading_cache: dict[Path, set[str]] = {p.resolve(): _headings_for(p) for p in md_files}
        broken_files: list[str] = []
        broken_anchors: list[str] = []

        for path in md_files:
            rel_src = path.relative_to(ROOT).as_posix()
            is_archive = "/archive/" in f"/{rel_src}"
            content = _FENCE_RE.sub("", path.read_text(encoding="utf-8"))
            for match in _LINK_RE.finditer(content):
                target = match.group(1)
                if target.startswith(("http://", "https://", "mailto:")):
                    continue
                if target.startswith("#"):
                    if not is_archive and target[1:] not in heading_cache[path.resolve()]:
                        broken_anchors.append(f"{rel_src} -> {target}")
                    continue
                path_part, *fragment = target.split("#", 1)
                resolved = (path.parent / path_part).resolve()
                if not resolved.exists():
                    broken_files.append(f"{rel_src} -> {target}")
                elif fragment and not is_archive and resolved in heading_cache:
                    if fragment[0] not in heading_cache[resolved]:
                        rel_dst = resolved.relative_to(ROOT).as_posix()
                        broken_anchors.append(f"{rel_src} -> {rel_dst}#{fragment[0]}")

        self.assertEqual(broken_files, [], f"Missing relative link targets: {broken_files}")
        self.assertEqual(broken_anchors, [], f"Broken active Markdown anchors: {broken_anchors}")

    def test_readme_places_ai_install_callout_before_cli_blocks(self) -> None:
        readme_en = (ROOT / "README.md").read_text(encoding="utf-8")
        readme_tr = (ROOT / "docs/tr/README.md").read_text(encoding="utf-8")

        self.assertIn("AI_INSTALL.md", readme_en)
        self.assertLess(
            readme_en.index("AI assistants:"),
            readme_en.index("./scripts/install.sh"),
        )
        self.assertIn("../../AI_INSTALL.md#türkçe", readme_tr)
        self.assertLess(
            readme_tr.index("Yapay zekâ asistanları:"),
            readme_tr.index("./scripts/install.sh"),
        )

    def test_ai_install_playbook_is_symmetric_and_complete(self) -> None:
        text = (ROOT / "AI_INSTALL.md").read_text(encoding="utf-8")
        english, sep, turkish = text.partition("\n## Türkçe\n")
        self.assertTrue(sep, "AI_INSTALL.md must contain an explicit '## Türkçe' section")

        required_both = (
            "--linux-panel",
            "--macos-panel",
            "-OpenPanel",
            "oksoko integrate --audit",
            "--skip-blocked",
            "oksoko try --json",
            "~/oksoko",
            "%USERPROFILE%\\oksoko",
            "oksoko_projects",
            "restore_entry",
        )
        for label, section in (("English", english), ("Türkçe", turkish)):
            for token in required_both:
                with self.subTest(section=label, token=token):
                    self.assertIn(token, section)

        self.assertRegex(english, r"restart or open a fresh session")
        self.assertRegex(turkish, r"yeniden başlatın ya da yeni bir oturum açın")

    def test_skill_copies_match_and_turkish_mirror_has_no_duplicate_english_heading(self) -> None:
        skill_root = (ROOT / "skills/oksoko/SKILL.md").read_bytes()
        skill_pkg = (ROOT / "src/oksoko/assets/skills/oksoko/SKILL.md").read_bytes()
        self.assertEqual(skill_root, skill_pkg)

        skill_text = skill_root.decode("utf-8")
        en_section, sep, tr_section = skill_text.partition("\n### Türkçe\n")
        self.assertTrue(sep, "skills/oksoko/SKILL.md must contain an explicit '### Türkçe' section")
        for label, section, sign_in in (
            ("English", en_section, "One-click Sign In ↗"),
            ("Türkçe", tr_section, "Tek Tıkla Oturum Aç ↗"),
        ):
            for token in ("--skip-blocked", "restore_entry", "oksoko web --open", "oksoko web --pair", sign_in):
                with self.subTest(section=label, token=token):
                    self.assertIn(token, section)

        skill_tr = (ROOT / "docs/tr/skills/oksoko/SKILL.tr.md").read_text(encoding="utf-8")
        self.assertNotIn("### İngilizce", skill_tr)
        self.assertNotIn("**English**", skill_tr)
        self.assertIn("--skip-blocked", skill_tr)
        self.assertIn("restore_entry", skill_tr)
        self.assertIn("Tek Tıkla Oturum Aç ↗", skill_tr)

        for rel in ("AI_INSTALL.md", "skills/oksoko/SKILL.md", "docs/tr/skills/oksoko/SKILL.tr.md"):
            content = (ROOT / rel).read_text(encoding="utf-8")
            with self.subTest(doc=rel):
                self.assertNotIn("entry-only `restore_entry` option", content)
                self.assertNotIn("`restore_entry` kullanın", content)
                self.assertNotIn("`restore_entry` ile geri", content)

    def test_turkish_docs_match_current_version(self) -> None:
        for rel in ("docs/tr/README.md", "docs/tr/docs/SECURITY.md", "docs/tr/KNOWN_LIMITATIONS.md"):
            with self.subTest(doc=rel):
                self.assertIn(__version__, (ROOT / rel).read_text(encoding="utf-8"))

    def test_first_use_and_recovery_in_both_languages(self) -> None:
        playbook = (ROOT / "AI_INSTALL.md").read_text(encoding="utf-8")
        skill = (ROOT / "skills/oksoko/SKILL.md").read_text(encoding="utf-8")
        for section in playbook.split("\n## Türkçe\n"):
            for token in ("skill_only", "multi_project_readonly", "multi_project_workflows",
                          "client_session_verified: false", "oksoko work serve", "oksoko_work_submit"):
                self.assertIn(token, section)
        sections = skill.split("\n### Türkçe\n")
        for path in ("docs/tr/skills/oksoko/SKILL.tr.md", "docs/USAGE.md", "docs/tr/docs/USAGE.md"):
            sections.append((ROOT / path).read_text(encoding="utf-8"))
        for index, section in enumerate(sections):
            for token in ('{"mode":"auto"}', "context_retained: true", "reset: true", "K01",
                          "oksoko_work_missed", "oksoko_work_ack", "php artisan test",
                          "vendor/bin/phpunit", "composer test"):
                with self.subTest(section=index, token=token):
                    self.assertIn(token, section)


if __name__ == "__main__":
    unittest.main()
