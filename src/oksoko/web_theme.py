"""Shared semantic design tokens for the local browser screens."""

from pathlib import Path


THEME_CSS = (Path(__file__).with_name("ui") / "static" / "css" / "tokens.css").read_bytes()
