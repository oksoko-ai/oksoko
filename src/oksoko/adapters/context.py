"""Pin native CLI configuration and executable identity through billing admission."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import shlex
import stat
import sys
import tomllib
from collections.abc import Collection
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path
from threading import Lock
from typing import Any

from oksoko.claude_statusline import statusline_supported, valid_statusline_profile
from oksoko.config import linux_state_dirs, macos_mcp_environment
from oksoko.platform import configured_xdg_path, get_platform
from oksoko.security import redact_secrets
from oksoko.adapters.install_layout import InstallLayout, describe_install, executable_chain, is_npm_vendor
from oksoko.adapters.install_fingerprint import (
    InstalledFiles, InstallFingerprint, InstallCompatibilityCache, capture_install_fingerprint,
)


SOURCE_MCP_LAUNCHER = (
    "import sys;sys.path.insert(0,sys.argv.pop(1));from oksoko.cli import main;raise SystemExit(main())"
)
_WRAPPER_MCP_LAUNCHER = (
    "import sys; "
    "sys.version_info >= (3, 11) or sys.exit('Pinned Python is unsupported. Run install.sh again.'); "
    "sys.path.insert(0, sys.argv.pop(1)); sys.argv[0] = sys.argv.pop(1); "
    "from oksoko.cli import main; raise SystemExit(main())"
)
_RUNNING_SOURCE_ROOT = Path(__file__).resolve().parents[2]


class ProviderContextError(ValueError):
    """The provider cannot be probed or started in the requested context."""

    def __init__(self, message: str, *, project_scoped: bool = False) -> None:
        super().__init__(message)
        self.project_scoped = project_scoped


class ProviderSettingsOverrideError(ProviderContextError):
    """Provider settings contain an override that managed execution blocks.

    `settings` holds only names from the fixed block lists below, never values or other keys from the file.
    """

    def __init__(
        self, message: str = "Provider settings contain an active billing or command override", *,
        settings: Collection[str] = (),
    ) -> None:
        self.settings = tuple(sorted(name for name in set(settings) if name in _REPORTABLE_OVERRIDES))
        super().__init__(f"{message}: {', '.join(self.settings)}" if self.settings else message)


_CLAUDE_FORBIDDEN_SETTINGS = frozenset({
    "env", "apiKey", "primaryApiKey", "apiKeyHelper", "awsAuthRefresh", "awsCredentialExport", "gcpAuthRefresh",
    "hooks", "enabledPlugins", "appendPlugins", "prependPlugins", "extraKnownMarketplaces",
    "enableAllProjectMcpServers", "enabledMcpjsonServers", "allowedMcpServers", "managedMcpServers",
    "otelHeadersHelper", "fileSuggestion",
    "forceLoginGatewayUrl", "allowedProviders", "modelOverrides",
})
_CLAUDE_ACTIVE_SETTINGS = _CLAUDE_FORBIDDEN_SETTINGS | frozenset({"mcpServers"})
_CLAUDE_SEMANTIC_KEYS = _CLAUDE_ACTIVE_SETTINGS | frozenset({
    "forceLoginMethod", "oauthAccount", "accountId", "accountUuid", "userId", "userID",
    "organizationUuid", "emailAddress", "authMethod", "billingType", "billingMode",
    "billingMethod", "billing", "apiProvider", "provider", "billingProvider",
    "apiKeySource", "planTier", "subscriptionType", "customApiKeyResponses",
    "useBedrock", "useVertex", "useFoundry", "use_bedrock", "use_vertex", "use_foundry",
})

# Managed Claude starts with `--setting-sources user --strict-mcp-config` (see adapters/claude.py),
# so project and local settings.json and project .mcp.json are not loaded at launch. The discovery
# probes (`claude --version`, `claude auth status`) run from a neutral directory. Keep rejecting
# project settings that override credentials or billing as part of managed context verification.
_CLAUDE_PROJECT_BILLING_SETTINGS = frozenset({
    "env", "apiKey", "primaryApiKey", "apiKeyHelper", "awsAuthRefresh", "awsCredentialExport", "gcpAuthRefresh",
    "otelHeadersHelper", "forceLoginGatewayUrl", "allowedProviders", "modelOverrides",
})
_CLAUDE_PROJECT_SETTINGS_FILES = frozenset({"settings.json", "settings.local.json"})
# Plain text that Claude reads as instructions, or that the managed CLI does not read.
_CLAUDE_PROJECT_TEXT_FILES = frozenset({"CLAUDE.md", "launch.json"})
# Hook scripts run only when a settings file wires them up; project settings are not loaded.
_CLAUDE_PROJECT_INERT_DIRS = frozenset({"hooks"})
# Markdown prompts whose frontmatter and body are checked for tool, model, hook and shell overrides.
_CLAUDE_PROJECT_PROMPT_DIRS = frozenset({"skills", "commands", "rules"})
_CLAUDE_PROMPT_FRONTMATTER_KEYS = frozenset({
    "name", "description", "when_to_use", "argument-hint", "disable-model-invocation", "user-invocable",
    "version", "license", "metadata", "paths", "compatibility",
})
_CLAUDE_PROJECT_ENTRY_LIMIT = 4096
_CLAUDE_PROJECT_DEPTH_LIMIT = 16

_CODEX_FORBIDDEN_SETTINGS = frozenset({
    "model_providers", "profiles", "hooks", "openai_base_url", "chatgpt_base_url",
    "notify", "shell_environment_policy", "profile", "oss_provider",
    "experimental_realtime_ws_base_url", "otel", "model_catalog_json",
})
_CODEX_ACTIVE_SETTINGS = _CODEX_FORBIDDEN_SETTINGS | frozenset({"mcp_servers", "preferred_auth_method"})
_REPORTABLE_OVERRIDES = _CLAUDE_FORBIDDEN_SETTINGS | _CODEX_FORBIDDEN_SETTINGS | frozenset({"statusLine"})

_VOLATILE_OAUTH_KEYS = frozenset({
    "access_token", "accessToken",
    "refresh_token", "refreshToken",
    "id_token", "idToken",
    "expires_at", "expiresAt",
    "expires_in", "expiresIn",
    "last_refresh", "lastRefresh",
    "refreshed_at", "refreshedAt",
    "updated_at", "updatedAt",
})
_ACCOUNT_IDENTITY_KEYS = frozenset({
    "account_id", "accountId", "account_uuid", "accountUuid",
    "user_id", "userId", "user_uuid", "userUuid",
    "email", "emailAddress", "sub",
    "organization_id", "organizationId", "organization_uuid", "organizationUuid", "org_id", "orgId",
})
_MCP_ALLOWED_ENTRY_KEYS = frozenset({"command", "args", "env", "type"})
_MCP_ALLOWED_ENV_KEYS = frozenset({"OKSOKO_HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME"})

_CONFIG_LIMIT = 1024 * 1024
_WRAPPER_LIMIT = 16 * 1024
_WRAPPER_DESKTOP_DATA = "# OKSOKO-DESKTOP-DATA="
_IDENTITY_HOME_PATHS = ("HOME", "CLAUDE_CONFIG_DIR", "CODEX_HOME")
_XDG_PATHS = ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME", "XDG_RUNTIME_DIR")

# SHA-256 pins for the official x86_64-unknown-linux-musl release archives.
_CODEX_PACKAGE_HASHES = {
    "0.172.0": {
        "bin/codex": "ad83b94c093f0cdd8176a6bc8005a461bdf23a759863e157d40f562b8a9d664d",
        "bin/codex-code-mode-host": "1800682c85429ff546b23a1aa96b5c1405fe74ac6743690d89d6dc5cfaf3b4f1",
        "bin/codex-exec-server": "383f0c64d40aabc88868e11e67c1d09f65234a47aea019bd3043c1b0bda868a3",
        "codex-path/rg": "e62198eb19b136b88c330af83647b5a962cb99b6b1f066758568f12de1974849",
        "codex-resources/bwrap": "512b7d47b27de10e13e86525a03d43c1a85422021b013bb15dc6384ae51f6425",
    },
    "0.179.0": {
        "bin/codex": "edfc602904a8b44824d8741ee1c38574ba880734157e17181de72aa56deac316",
        "bin/codex-code-mode-host": "f7d8d2508f4c757b712ba736579b95d3249b602245136760cd95770cd21d9fec",
        "bin/codex-exec-server": "6f982d8be9d5d8b5a41901f3ffdd071582d707bc0ceecbf60da73791dce6fb51",
        "codex-path/rg": "a60f4ad2206cb0234c077d9789231fd8a0f9895ff2e2dbbb3d2c944dc14b2613",
        "codex-resources/bwrap": "91a245ea678a7ae642f383a22576c3c476d0d6d3e2321a553f3ed8d4d487ed74",
    },
    "0.180.0": {
        "bin/codex": "046cfe6da4cb02263537141873d63f8a7b457062aabc4a47d99a08c37ccec51b",
        "bin/codex-code-mode-host": "9bfdaf2e6b076332cef23bc463e7546688400a5cb2ea9ccce45d31c0be907012",
        "bin/codex-exec-server": "75b4aa670ea729f73730eb7f81950d937322c9b8a97b234e0b22326410aa23d6",
        "codex-path/rg": "a60f4ad2206cb0234c077d9789231fd8a0f9895ff2e2dbbb3d2c944dc14b2613",
        "codex-resources/bwrap": "91a245ea678a7ae642f383a22576c3c476d0d6d3e2321a553f3ed8d4d487ed74",
    },
}
# The same for aarch64-unknown-linux-musl. The npm packages carry the same executables.
_CODEX_ARM64_PACKAGE_HASHES = {
    "0.180.0": {
        "bin/codex": "d18547f82cd1c96d6610efd397cf313a64da3803bc2ee037fe20002ff65d624e",
        "bin/codex-code-mode-host": "5b04ca9d454276596cfe9eae0b86122f6ce48cf999162dd72de374df59745773",
        "bin/codex-exec-server": "9206ac922e543eddea56d119810aa6d31d6a49182c7366eda9a54d647f9046e4",
        "codex-path/rg": "f2d163ba909715818890c754b4faef6cff0d67025b503577a4700f8177b8dc12",
        "codex-resources/bwrap": "57eb29cd8959f47ebf021e5fce49f1a154f60e8a8470f6f17a7226d32d044115",
    },
}
_CODEX_PACKAGE_SIZE_LIMITS = {
    "bin/codex": 512 << 20,
    "bin/codex-code-mode-host": 128 << 20,
    "bin/codex-exec-server": 128 << 20,
    "codex-path/rg": 16 << 20,
    "codex-resources/bwrap": 4 << 20,
}
_CODEX_PACKAGE_CACHE: dict[tuple[int, ...], str] = {}
_CODEX_PACKAGE_CACHE_LOCK = Lock()
_CODEX_PACKAGE_CACHE_LIMIT = 32


def has_git_marker(marker: Path, *, ignore_empty: bool) -> bool:
    if not marker.exists():
        return False
    if not ignore_empty or marker.is_symlink() or not marker.is_dir():
        return True
    try:
        # Managed runtimes can expose empty mount placeholders in an ancestor.
        return next(marker.iterdir(), None) is not None
    except OSError:
        return True


def _stamp(path: Path, *, identity_only: bool = False) -> tuple[int, ...] | None:
    try:
        info = path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return None
    return _stat_stamp(info, identity_only=identity_only)


def _stat_stamp(info: os.stat_result, *, identity_only: bool = False) -> tuple[int, ...]:
    identity = (info.st_dev, info.st_ino, info.st_mode)
    return identity if identity_only else (*identity, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _is_inert_empty_dir(path: Path) -> bool:
    """Return whether a provider directory is empty and can only be changed by this user.

    Such a directory carries no settings. Its stamp includes the mtime, so adding
    an entry before launch changes the stamp and fails verification.
    """
    try:
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode):
            return False
        if os.name == "nt":
            if not get_platform().verify_owned_path(path, info):
                return False
        elif info.st_uid != os.geteuid() or info.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            return False
        with os.scandir(path) as entries:
            return next(entries, None) is None
    except OSError:
        return False


def unique_provider_json(pairs: list[tuple[str, object]]) -> dict[str, object]:
    settings: dict[str, object] = {}
    for name, value in pairs:
        if name in settings:
            raise ValueError("Duplicate provider JSON key")
        settings[name] = value
    return settings


def _read_regular_bytes(path: Path, *, limit: int = _CONFIG_LIMIT, dir_fd: int | None = None) -> bytes:
    if os.name == "nt":
        private = path.name.casefold() not in {"config.toml", "settings.json", ".mcp.json"}
        fd = get_platform().open_nofollow(path, os.O_RDONLY, nonblocking=True, private=private)
    else:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("Provider settings are not a regular file")
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError("Provider settings exceed the inspection limit")
    return data


def _read_settings(path: Path, *, dir_fd: int | None = None) -> dict[str, Any]:
    data = _read_regular_bytes(path, limit=_CONFIG_LIMIT, dir_fd=dir_fd)
    if path.suffix == ".toml":
        return tomllib.loads(data.decode("utf-8"))
    value = json.loads(data, object_pairs_hook=unique_provider_json)
    if not isinstance(value, dict):
        raise ValueError("Provider settings are not an object")
    return value


def _open_package_directory(stack: ExitStack, name: str, *, dir_fd: int | None = None) -> int:
    fd = os.open(name, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd)
    stack.callback(os.close, fd)
    return fd


def _open_real_directory(stack: ExitStack, path: Path) -> int:
    """Open an absolute directory from the file system root without following a link on the way."""
    fd = _open_package_directory(stack, path.anchor)
    for component in path.parts[1:]:
        fd = _open_package_directory(stack, component, dir_fd=fd)
    return fd


def _verify_codex_package_member(dir_fd: int, name: str, member: str, expected: str) -> tuple[int, ...]:
    def current_stamp() -> tuple[int, ...]:
        return _stat_stamp(os.stat(name, dir_fd=dir_fd, follow_symlinks=False))

    try:
        tag = current_stamp()
        if (not stat.S_ISREG(tag[2]) or tag[3] > _CODEX_PACKAGE_SIZE_LIMITS[member]
                or not os.access(name, os.X_OK, dir_fd=dir_fd, follow_symlinks=False)):
            raise ValueError("Invalid executable")
        with _CODEX_PACKAGE_CACHE_LOCK:
            digest = _CODEX_PACKAGE_CACHE.get(tag)
        if digest is None:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
            with os.fdopen(fd, "rb") as stream:
                if _stat_stamp(os.fstat(fd)) != tag:
                    raise ValueError("Executable changed before reading")
                hasher = hashlib.sha256()
                remaining = tag[3]
                while remaining:
                    chunk = stream.read(min(remaining, 1 << 20))
                    if not chunk:
                        raise ValueError("Executable truncated while reading")
                    hasher.update(chunk)
                    remaining -= len(chunk)
                if _stat_stamp(os.fstat(fd)) != tag:
                    raise ValueError("Executable changed while reading")
                digest = hasher.hexdigest()
        if current_stamp() != tag or digest != expected:
            raise ValueError("Executable identity mismatch")
        with _CODEX_PACKAGE_CACHE_LOCK:
            if tag not in _CODEX_PACKAGE_CACHE:
                if len(_CODEX_PACKAGE_CACHE) >= _CODEX_PACKAGE_CACHE_LIMIT:
                    del _CODEX_PACKAGE_CACHE[next(iter(_CODEX_PACKAGE_CACHE))]
                _CODEX_PACKAGE_CACHE[tag] = digest
        return tag
    except (OSError, ValueError) as exc:
        raise ProviderContextError(f"Codex standalone package cannot verify {member}") from exc


def _inspect_codex_package(
    entry: Path, resolved: Path, files, directories, account_files, *, npm: bool = False,
) -> None:
    root = entry.parent.parent
    marker = root / "codex-package.json"
    marker_tag = _stamp(marker)
    if marker_tag is None or not stat.S_ISREG(marker_tag[2]):
        return

    with ExitStack() as stack:
        # Walk from the filesystem root with no-follow opens, including package subdirectories.
        root_fd = _open_real_directory(stack, root)
        try:
            manifest = _read_settings(Path(marker.name), dir_fd=root_fd)
        except (OSError, ValueError, RecursionError):
            manifest = {}
        if _stamp(marker) != marker_tag:
            raise ProviderContextError("Codex standalone package manifest changed before launch")
        layout = manifest.get("layoutVersion")
        version = manifest.get("version")
        if (type(layout) is not int or layout != 1 or manifest.get("variant") != "codex"
                or not isinstance(version, str)):
            return
        pins = {
            "x86_64-unknown-linux-musl": _CODEX_PACKAGE_HASHES, "aarch64-unknown-linux-musl": _CODEX_ARM64_PACKAGE_HASHES,
        }.get(str(manifest.get("target")), {}).get(version)
        if pins is None and version not in _CODEX_PACKAGE_HASHES:
            return  # The generic layout check applies.

        # The npm packages ship and declare no exec server. A standalone package needs it, declared or not.
        has_exec_server = "execServer" in manifest or not (npm or is_npm_vendor(root))
        expected_paths = (manifest.get("entrypoint") == "bin/codex"
                          and manifest.get("execServer", "bin/codex-exec-server") == "bin/codex-exec-server")
        if pins is not None:
            if (not expected_paths or manifest.get("resourcesDir") != "codex-resources"
                    or manifest.get("pathDir") != "codex-path"):
                raise ProviderContextError("Codex standalone package has unexpected manifest paths")
            if entry != resolved:
                raise ProviderContextError("Codex standalone package requires a regular bin/codex")
            subdirs: dict[str, int] = {}
            for member, expected in pins.items():
                if member == "bin/codex-exec-server" and not has_exec_server and _stamp(root / member) is None:
                    continue
                parent, name = member.split("/")
                if parent not in subdirs:
                    directory = root / parent
                    try:
                        link = _stamp(directory)
                        if link is not None and stat.S_ISLNK(link[2]):
                            # The link and the directory behind it both belong to the package.
                            if files.setdefault(directory, link) != link:
                                raise ProviderContextError(
                                    f"Codex standalone package directory changed before launch: {parent}")
                            directory = directory.resolve(strict=True)
                            fd = _open_real_directory(stack, directory)
                        else:
                            fd = _open_package_directory(stack, parent, dir_fd=root_fd)
                    except (OSError, RuntimeError) as exc:
                        raise ProviderContextError(f"Codex standalone package cannot verify {member}") from exc
                    subdirs[parent] = fd
                    tag = _stat_stamp(os.fstat(fd), identity_only=True)
                    if directories.setdefault(directory, tag) != tag:
                        raise ProviderContextError(f"Codex standalone package directory changed before launch: {parent}")
                tag = _verify_codex_package_member(subdirs[parent], name, member, expected)
                if files.setdefault(root / member, tag) != tag:
                    raise ProviderContextError(f"Codex standalone package member changed before launch: {member}")
                account_files[str(root / member)] = tag
        elif entry == resolved and expected_paths:
            helper = entry.with_name("codex-code-mode-host")
            try:
                chain = executable_chain(helper)
            except (OSError, ValueError) as exc:
                raise ProviderContextError(
                    "Codex standalone package requires an executable regular bin/codex-code-mode-host. "
                    "Reinstall or update this CLI"
                ) from exc
            for path, info in chain.entries.items():
                directory = stat.S_ISDIR(info.st_mode)
                watched = directories if directory else files
                tag = _stat_stamp(info, identity_only=directory)
                if watched.setdefault(path, tag) != tag:
                    raise ProviderContextError("Codex standalone package helper changed before launch")
                if not directory:
                    account_files[str(path)] = tag
        else:
            return
        files[marker] = account_files[str(marker)] = marker_tag


def _pin_install_layout(provider: str, resolved: Path, files, directories) -> InstallLayout:
    """Require declared helpers and bind the installation files until launch, on every platform.

    The caller already binds the entry executable. These files stay out of the account context, so
    an existing billing acknowledgement keeps its meaning.
    """
    layout = describe_install(provider, resolved)
    if get_platform().os_family == "linux":
        for native in layout.natives:
            _inspect_codex_package(native, native, files, directories, {}, npm=True)
    for path in layout.directories:
        tag = _stamp(path, identity_only=True)
        if tag is None or not stat.S_ISDIR(tag[2]):
            raise ProviderContextError(f"Provider package directory cannot be verified: {path.name}")
        if directories.setdefault(path, tag) != tag:
            raise ProviderContextError(f"Provider package directory changed before launch: {path.name}")
    for path in (*layout.required, *layout.watched):
        tag = _stamp(path)
        if path in layout.required and (
            tag is None or not stat.S_ISREG(tag[2]) or not os.access(path, os.X_OK)
        ):
            raise ProviderContextError(f"Provider package requires an executable regular {path.name}. "
                                       "Reinstall or update this CLI")
        if files.setdefault(path, tag) != tag:
            raise ProviderContextError(f"Provider package file changed before launch: {path.name}")
    # The stamps are taken after the manifests were read. verify() compares both with the installation again.
    return layout


def _valid_claude_statusline(value: object, watch_wrapper=None) -> bool:
    if not statusline_supported():
        return False  # The approved POSIX shell hook has no verified Windows equivalent.
    if not isinstance(value, dict) or value.keys() - {"type", "command", "padding"}:
        return False
    padding = value.get("padding", 0)
    command = value.get("command")
    if (value.get("type") != "command" or type(padding) is not int or not 0 <= padding < 100
            or not isinstance(command, str) or any(c in command for c in ";|&$`<>()\n\r\0'\"*?[]{}")):
        return False
    try:
        args = shlex.split(command, posix=True)
        if (len(args) not in (4, 5) or args[1:3] != ["claude-statusline", "--profile"]
                or not valid_statusline_profile(args[3]) or args[4:] not in ([], ["--passthrough"])):
            return False
        path = Path(args[0])
        if not path.is_absolute() or os.path.basename(args[0]) != "oksoko":
            return False
        resolved = watch_wrapper(path)[1] if watch_wrapper is not None else path.resolve(strict=True)
        info = resolved.stat()
        return stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o022
    except (OSError, ValueError, RuntimeError):
        return False


def _blocked_claude_statusline(settings: dict[str, Any], watch_wrapper=None) -> bool:
    return "statusLine" in settings and not _valid_claude_statusline(settings["statusLine"], watch_wrapper)


def _reject_overrides(settings: dict[str, Any], forbidden: frozenset[str], *, statusline: bool, watch_wrapper=None) -> None:
    names = [name for name in forbidden if settings.get(name)]
    if not names and statusline and _blocked_claude_statusline(settings, watch_wrapper):
        names = ["statusLine"]
    if names:
        raise ProviderSettingsOverrideError(settings=names)


def _blocked_project_path(path: Path) -> ProviderContextError:
    return ProviderContextError(
        f"Provider project settings or MCP configuration are blocked: {redact_secrets(str(path))}",
        project_scoped=True,
    )


def _claude_prompt_is_plain(text: str) -> bool:
    """Return whether a skill, command or rule file only carries instructions."""
    if "!`" in text or "```!" in text:
        return False  # dynamic context injection runs shell commands when the prompt is expanded
    lines = text.removeprefix(chr(0xFEFF)).splitlines()
    if not lines or lines[0].strip() != "---":
        return True
    for line in lines[1:]:
        if line.strip() == "---":
            return True
        if not line.strip() or line.lstrip().startswith("#") or line[0] in " \t-":
            continue
        key, colon, _ = line.partition(":")
        if not colon or key.strip() not in _CLAUDE_PROMPT_FRONTMATTER_KEYS or key != key.rstrip():
            return False
    return False  # unterminated frontmatter


def _inspect_claude_project_dir(root: Path, record) -> None:
    """Allow a project `.claude` directory that holds only entries the managed launch ignores or reads as text.

    `record(path, stamp)` pins every inspected path so a later change refuses the launch.
    Anything else, including symlinks and unknown entries, refuses and names the path.
    """
    tag = _stamp(root)
    record(root, tag)
    if tag is None:
        return
    if not stat.S_ISDIR(tag[2]):
        raise _blocked_project_path(root)
    budget = [_CLAUDE_PROJECT_ENTRY_LIMIT]

    def entries(directory: Path) -> list[tuple[Path, int]]:
        found = []
        for child in sorted(directory.iterdir()):
            budget[0] -= 1
            if budget[0] < 0:
                raise _blocked_project_path(root)
            child_tag = _stamp(child)
            if child_tag is None:
                raise _blocked_project_path(child)
            record(child, child_tag)
            found.append((child, child_tag[2]))
        return found

    def check_prompt(path: Path) -> None:
        try:
            text = _read_regular_bytes(path).decode("utf-8")
        except (OSError, ValueError) as exc:
            raise _blocked_project_path(path) from exc
        if not _claude_prompt_is_plain(text):
            raise _blocked_project_path(path)

    def walk_prompts(directory: Path, kind: str, depth: int) -> None:
        if depth > _CLAUDE_PROJECT_DEPTH_LIMIT:
            raise _blocked_project_path(directory)
        for child, mode in entries(directory):
            if stat.S_ISDIR(mode):
                walk_prompts(child, kind, depth + 1)
            elif not stat.S_ISREG(mode):
                raise _blocked_project_path(child)
            elif kind == "skills":
                if child.name == "SKILL.md":
                    check_prompt(child)
            elif child.suffix == ".md":
                check_prompt(child)
            else:
                raise _blocked_project_path(child)

    for child, mode in entries(root):
        name = child.name
        if name in _CLAUDE_PROJECT_SETTINGS_FILES and stat.S_ISREG(mode):
            try:
                values = _read_settings(child)
            except (OSError, ValueError, RecursionError) as exc:
                raise _blocked_project_path(child) from exc
            if any(values.get(key) for key in _CLAUDE_PROJECT_BILLING_SETTINGS) or values.get(
                "forceLoginMethod", "claudeai"
            ) not in ("claudeai", "claude.ai"):
                raise _blocked_project_path(child)
        elif name in _CLAUDE_PROJECT_TEXT_FILES and stat.S_ISREG(mode):
            continue
        elif name in _CLAUDE_PROJECT_INERT_DIRS and stat.S_ISDIR(mode):
            continue
        elif name in _CLAUDE_PROJECT_PROMPT_DIRS and stat.S_ISDIR(mode):
            walk_prompts(child, name, 1)
        else:
            raise _blocked_project_path(child)


def inspect_provider_project_paths(
    provider: str,
    cwd: Path,
    *,
    home: Path,
    user_root: Path | None = None,
    project_root: Path | None = None,
    isolated_user_root: bool = False,
    record=lambda path, tag: None,
    watch_file=None,
) -> None:
    """Apply native project-path refusals without opening account files or running a provider."""
    roots = (cwd, *cwd.parents)
    if provider == "agy":
        all_roots = set(roots)
        if project_root is not None:
            all_roots.update((project_root, *project_root.parents))
        user_homes = {home, Path.home().resolve()}
        for path in sorted(all_roots):
            at_project = path == cwd or (project_root is not None and path.is_relative_to(project_root))
            if path in user_homes and not at_project:
                continue
            for name in (".agent", ".agents", ".gemini", ".agy", ".antigravity", ".mcp.json"):
                candidate = path / name
                tag = _stamp(candidate)
                if tag is not None and (at_project or name == ".mcp.json" or not _is_inert_empty_dir(candidate)):
                    raise _blocked_project_path(candidate)
                record(candidate, tag)
        return

    if provider not in ("claude", "codex"):
        return
    name = f".{provider}"
    if user_root is None:
        default_root = (home / name).resolve()
        configured = Path(os.environ.get("CLAUDE_CONFIG_DIR", default_root)) if provider == "claude" else default_root
        if not configured.is_absolute():
            raise ProviderContextError("Relative provider configuration root")
        user_root = configured.resolve()
        isolated_user_root = user_root != default_root
        if isolated_user_root and user_root.is_relative_to(cwd):
            raise _blocked_project_path(user_root)
    for path in roots:
        candidate = path / name
        skip_home = isolated_user_root and path == home and path != cwd and path != project_root
        if not skip_home and candidate != user_root:
            if provider == "claude":
                try:
                    _inspect_claude_project_dir(candidate, record)
                except ProviderContextError:
                    raise
                except (OSError, ValueError, RecursionError, RuntimeError) as exc:
                    raise _blocked_project_path(candidate) from exc
            else:
                tag = _stamp(candidate)
                if tag is not None and not _is_inert_empty_dir(candidate):
                    raise _blocked_project_path(candidate)
                record(candidate, tag)
        if provider == "claude":
            # Project MCP files are pinned but unread because managed Claude uses strict MCP config.
            mcp_path = path / ".mcp.json"
            try:
                if watch_file is not None:
                    watch_file(mcp_path)
                else:
                    tag = _stamp(mcp_path)
                    if tag is not None and not stat.S_ISREG(tag[2]):
                        raise ValueError("Untrusted provider configuration file")
            except (OSError, ValueError) as exc:
                raise _blocked_project_path(mcp_path) from exc


def _normalize_roots(roots: tuple[Path, Path, Path]) -> tuple[Path, Path, Path]:
    return (roots[0].resolve(strict=False), roots[1].resolve(strict=False), roots[2].resolve(strict=False))


def _effective_oksoko_roots(env: dict[str, str], *, wrapper: Path | None = None) -> tuple[Path, Path, Path]:
    override = env.get("OKSOKO_HOME")
    if override and (os.name == "nt" or Path(override).is_absolute()):
        root = Path(override).expanduser().resolve(strict=False)
        return (root / "config", root / "data", root / "state")
    if wrapper is not None and get_platform().os_family == "linux":
        return _normalize_roots(linux_state_dirs(get_platform(), str(wrapper), env=env))
    home = Path(env.get("HOME") or str(Path.home())).resolve(strict=False)
    config_dir, data_dir, state_dir = get_platform().resolve_dirs(home, env)
    return _normalize_roots((config_dir, data_dir, state_dir))


def _resolve_claude_project_key(raw_key: str, home: Path) -> tuple[Path | None, Path | None]:
    """Return (unresolved_candidate, resolved_path) for a Claude projects map key."""
    if not isinstance(raw_key, str) or not raw_key or "\x00" in raw_key:
        return None, None
    if raw_key == "~":
        candidate = home
    elif raw_key.startswith("~/"):
        candidate = home / raw_key[2:]
    elif raw_key.startswith("~"):
        candidate = Path(os.path.expanduser(raw_key))
    else:
        candidate = Path(raw_key)
    if not candidate.is_absolute():
        return None, None
    try:
        return candidate, candidate.resolve(strict=False)
    except (OSError, RuntimeError):
        return None, None


def _verify_oksoko_wrapper_paths(cmd_path: Path, running_src: Path, running_python: Path) -> tuple[Path, Path]:
    """Verify an installed Oksoko wrapper matches scripts/install.sh line-for-line."""
    fd = os.open(cmd_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("Wrapper is not a regular file")
        if (info.st_mode & 0o022) != 0:
            raise ValueError("Wrapper has unsafe write permissions")
        if info.st_uid not in (os.getuid(), 0):
            raise ValueError("Wrapper has untrusted owner")
        if not os.access(cmd_path, os.X_OK):
            raise ValueError("Wrapper is not executable")
        raw = stream.read(_WRAPPER_LIMIT + 1)
    if len(raw) > _WRAPPER_LIMIT:
        raise ValueError("Wrapper exceeds size limit")
    content = raw.decode("utf-8")
    if not content.endswith("\n"):
        raise ValueError("Wrapper format mismatch")
    lines = content[:-1].split("\n")
    if len(lines) == 8 and lines[2].startswith(_WRAPPER_DESKTOP_DATA):
        # An installation without a service manager notes the data directory of its panel here.
        data = json.loads(lines[2][len(_WRAPPER_DESKTOP_DATA):])
        if not isinstance(data, str) or not Path(data).is_absolute():
            raise ValueError("Wrapper data directory mismatch")
        del lines[2]
    if len(lines) != 7 or lines[0] != "#!/bin/sh" or lines[1] != "# OKSOKO-MANAGED-WRAPPER":
        raise ValueError("Wrapper header mismatch")
    exec_tokens = shlex.split(lines[6], posix=True)
    if len(exec_tokens) != 9 or exec_tokens[0] != "exec":
        raise ValueError("Wrapper exec line mismatch")
    _, interp_str, flag_i, flag_b, flag_c, launcher_str, src_str, arg0, arg_rest = exec_tokens
    if (flag_i, flag_b, flag_c, launcher_str, arg0, arg_rest) != (
        "-I", "-B", "-c", _WRAPPER_MCP_LAUNCHER, "$0", "$@"
    ):
        raise ValueError("Wrapper launcher mismatch")
    interp_path = Path(interp_str)
    src_path = Path(src_str)
    if not interp_path.is_absolute() or not src_path.is_absolute():
        raise ValueError("Wrapper paths must be absolute")
    resolved_interp = interp_path.resolve(strict=True)
    if resolved_interp != running_python or src_path.resolve(strict=True) != running_src:
        raise ValueError("Wrapper does not match running Oksoko installation")
    quoted_interp = shlex.quote(interp_str)
    expected_lines = [
        "#!/bin/sh",
        "# OKSOKO-MANAGED-WRAPPER",
        f"if [ ! -x {quoted_interp} ]; then",
        "  printf '%s\\n' 'Pinned Python is unavailable. Run install.sh again.' >&2",
        "  exit 127",
        "fi",
        f'exec {quoted_interp} -I -B -c {shlex.quote(_WRAPPER_MCP_LAUNCHER)} {shlex.quote(src_str)} "$0" "$@"',
    ]
    if lines != expected_lines:
        raise ValueError("Wrapper content does not match managed template")
    return interp_path, resolved_interp


def _verify_oksoko_wrapper_file(cmd_path: Path, running_src: Path, running_python: Path) -> Path:
    _, resolved_interp = _verify_oksoko_wrapper_paths(cmd_path, running_src, running_python)
    return resolved_interp


def is_managed_mcp_wrapper(path: Path) -> bool:
    """Return whether the current installation can securely use this wrapper."""
    if os.name == "nt":
        return False  # An arbitrary console-script .exe cannot prove its embedded entry point.
    try:
        _verify_oksoko_wrapper_file(path, _RUNNING_SOURCE_ROOT, Path(sys.executable).resolve(strict=True))
    except (OSError, ValueError, RuntimeError):
        return False
    return True


WORKFLOW_ROOT_ENV = "OKSOKO_WEB_PROJECT_ROOT"


def workflow_root_environment() -> dict[str, str]:
    """Read the operator's setting independently of client and provider environments."""
    raw = os.environ.get(WORKFLOW_ROOT_ENV)
    if raw is None:
        return {}
    path = Path(raw)
    if not path.is_absolute() or ".." in path.parts or path == Path(path.anchor):
        raise ValueError(f"{WORKFLOW_ROOT_ENV} must be an absolute project directory")
    try:
        # Windows checks reparse points before expanding short names.
        checked = get_platform().resolve_long_path(path)
        if checked.resolve(strict=True) != checked or not checked.is_dir():
            raise ValueError
    except (OSError, RuntimeError, ValueError) as exc:
        raise ValueError(f"{WORKFLOW_ROOT_ENV} must be an existing directory without links") from exc
    return {WORKFLOW_ROOT_ENV: raw}


def _verify_oksoko_mcp_entry(
    entry: object,
    *,
    launch_env: dict[str, str],
    cwd: Path,
    project_root: Path | None,
    expected_state_roots: tuple[Path, Path, Path],
    anchor_root: Path | None,
    watch_file_cb=None,
    watch_symlink_chain_cb=None,
    project_scoped: bool = False,
    allow_user_external_mcp: bool = False,
) -> None:
    """Verify an MCP server entry is strictly a read-only Oksoko server for the active installation."""
    def deny(msg: str) -> None:
        raise ProviderContextError(msg, project_scoped=project_scoped)

    if not isinstance(entry, dict):
        deny("MCP server entry must be an object")
    if not set(entry.keys()).issubset(_MCP_ALLOWED_ENTRY_KEYS):
        deny("MCP server entry contains disallowed fields")
    if "type" in entry and entry["type"] != "stdio":
        deny("MCP server entry must use stdio transport")

    command = entry.get("command")
    args = entry.get("args")
    if not isinstance(command, str) or not command or "\x00" in command:
        deny("MCP server entry has invalid command")
    if not isinstance(args, list) or not all(isinstance(a, str) and "\x00" not in a for a in args):
        deny("MCP server entry has invalid args")

    cmd_path = Path(command)
    if not cmd_path.is_absolute():
        deny("MCP server command must be absolute")

    running_python = Path(sys.executable).resolve(strict=True)
    running_src = _RUNNING_SOURCE_ROOT

    is_wrapper = False
    try:
        if len(args) >= 8 and args[:4] == ["-I", "-B", "-c", SOURCE_MCP_LAUNCHER]:
            src_arg = Path(args[4])
            if not src_arg.is_absolute() or src_arg.resolve(strict=True) != running_src:
                deny("MCP server source tree does not match running Oksoko")
            resolved_cmd = cmd_path.resolve(strict=True)
            if (resolved_cmd != running_python or not os.access(resolved_cmd, os.X_OK)
                    or (os.name == "nt" and cmd_path.suffix.lower() != ".exe")):
                deny("MCP server executable does not match running Python")
            if watch_symlink_chain_cb is not None:
                watch_symlink_chain_cb(cmd_path)
            tail = args[5:]
        elif os.name != "nt" and (len(args) >= 2 if allow_user_external_mcp else len(args) == 4):
            interp_path, resolved_interp = _verify_oksoko_wrapper_paths(cmd_path, running_src, running_python)
            if watch_file_cb is not None:
                watch_file_cb(cmd_path)
                watch_file_cb(resolved_interp)
            if watch_symlink_chain_cb is not None:
                watch_symlink_chain_cb(cmd_path)
                watch_symlink_chain_cb(interp_path)
            tail = args
            is_wrapper = True
        else:
            deny("MCP server entry is not a verified read-only Oksoko server")
    except ProviderContextError:
        raise
    except (OSError, ValueError, RuntimeError) as exc:
        raise ProviderContextError(
            "MCP server entry cannot be verified as a read-only Oksoko server",
            project_scoped=project_scoped,
        ) from exc

    bound_project = None
    flags = list(tail)
    if flags[:1] == ["--project"]:
        if len(flags) < 2:
            deny("MCP server --project requires a path")
        bound_raw = Path(flags[1])
        if not bound_raw.is_absolute():
            deny("MCP server --project path must be absolute")
        try:
            bound_project = bound_raw.resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise ProviderContextError("MCP server --project path cannot be resolved", project_scoped=project_scoped) from exc
        root_path = Path(bound_project.anchor) if os.name == "nt" else Path("/")
        if not bound_project.is_dir() or bound_project == root_path:
            deny("MCP server --project path must be a valid project directory")
        flags = flags[2:]

    user_workflows = False
    if allow_user_external_mcp:
        if not flags or flags.pop(0) != "mcp-serve":
            deny("MCP server entry must invoke Oksoko mcp-serve")
        seen: set[str] = set()
        external_worker = False
        owner_key = None
        while flags:
            flag = flags.pop(0)
            if flag in seen or flag not in {"--read-only", "--multi-project", "--external-workflows",
                                            "--external-dispatch", "--external-worker",
                                            "--external-owner-key-file", "--allow-write",
                                            "--allow-workspace-write"}:
                deny("MCP server entry contains an unknown or duplicate flag")
            seen.add(flag)
            if flag in {"--external-worker", "--external-owner-key-file"}:
                if not flags:
                    deny(f"MCP server {flag} requires a value")
                value = flags.pop(0)
                if flag == "--external-worker":
                    if not value or value.startswith("-"):
                        deny("MCP server external worker profile is invalid")
                    external_worker = True
                else:
                    owner_key = Path(value)
                    if not owner_key.is_absolute():
                        deny("MCP server owner key path must be absolute")
            elif flag in {"--allow-write", "--allow-workspace-write"}:
                deny("MCP server entry cannot enable writes")
        multi = "--multi-project" in seen
        if multi and bound_project is not None:
            deny("Multi-project MCP server cannot bind a project")
        if not multi and bound_project is None:
            deny("Single-project MCP server requires --project")
        if external_worker != ("--external-dispatch" in seen):
            deny("External dispatch requires exactly one external worker profile")
        external = "--external-workflows" in seen or "--external-dispatch" in seen
        if external != (owner_key is not None):
            deny("External MCP flags require an owner key path")
        if "--read-only" in seen and external:
            deny("Read-only and external MCP flags cannot be combined")
        if multi and "--external-dispatch" in seen:
            deny("Multi-project MCP does not support external dispatch")
        user_workflows = multi and "--external-workflows" in seen and not project_scoped and anchor_root is None
    else:
        if len(flags) != 2 or flags[0] != "mcp-serve" or flags[1] != "--read-only" or bound_project is None:
            deny("MCP server entry must invoke `oksoko --project <path> mcp-serve --read-only`")

    entry_env = entry.get("env")
    if entry_env is None:
        entry_env = {}
    if not isinstance(entry_env, dict):
        deny("MCP server env must be an object")
    if WORKFLOW_ROOT_ENV in entry_env:
        from oksoko.store import has_managed_worker_marker

        if not user_workflows or has_managed_worker_marker():
            deny(f"{WORKFLOW_ROOT_ENV} requires a user-level multi-project workflow registration")
        try:
            expected = workflow_root_environment()
        except ValueError as exc:
            raise ProviderContextError(str(exc), project_scoped=project_scoped) from exc
        if not expected or entry_env[WORKFLOW_ROOT_ENV] != expected[WORKFLOW_ROOT_ENV]:
            deny(f"{WORKFLOW_ROOT_ENV} does not match a configured installation workflow root")
        # Check the remaining installation pins unchanged, including the complete macOS set.
        entry_env = {k: v for k, v in entry_env.items() if k != WORKFLOW_ROOT_ENV}
    # Empty overrides and a fingerprint are valid only as the complete generated set.
    if (get_platform().os_family == "macos"
            and entry_env == macos_mcp_environment(expected_state_roots)):
        launch_env = {**launch_env, **entry_env}
        entry_env = {}
    allowed_env = {"OKSOKO_HOME", "APPDATA", "LOCALAPPDATA"} if os.name == "nt" else _MCP_ALLOWED_ENV_KEYS
    if not set(entry_env.keys()).issubset(allowed_env):
        deny("MCP server env contains disallowed variables")
    clean_entry_env: dict[str, str] = {}
    for k, v in entry_env.items():
        if not isinstance(k, str) or not isinstance(v, str) or not v or "\x00" in v:
            deny("MCP server env contains invalid value")
        vp = Path(v)
        if not vp.is_absolute():
            deny("MCP server env paths must be absolute")
        clean_entry_env[k] = str(vp.resolve(strict=False))

    child_env = {**launch_env, **clean_entry_env}
    if "OKSOKO_HOME" in clean_entry_env and (set(clean_entry_env.keys()) - {"OKSOKO_HOME"}):
        deny("MCP server env cannot mix OKSOKO_HOME with other state paths"
             if os.name == "nt" else "MCP server env cannot mix OKSOKO_HOME with XDG variables")
    wrapper = cmd_path if is_wrapper else None
    if _effective_oksoko_roots(child_env, wrapper=wrapper) != _normalize_roots(expected_state_roots):
        deny("MCP server state roots do not match the active Oksoko installation")

    if bound_project is not None and anchor_root is not None:
        if bound_project != anchor_root:
            raise ProviderContextError(
                "Project MCP configuration is bound to a different project", project_scoped=True
            )
    if bound_project is not None and project_root is not None and not allow_user_external_mcp:
        if bound_project != project_root:
            raise ProviderContextError(
                "MCP server project binding does not match active project", project_scoped=True
            )
    if bound_project is not None and project_root is None and cwd != (Path(cwd.anchor) if os.name == "nt" else Path("/")):
        if not cwd.is_relative_to(bound_project):
            raise ProviderContextError(
                "MCP server project binding does not cover working directory", project_scoped=True
            )


def _validate_mcp_servers_map(
    servers: object,
    *,
    launch_env: dict[str, str],
    cwd: Path,
    project_root: Path | None,
    expected_state_roots: tuple[Path, Path, Path],
    anchor_root: Path | None,
    watch_file_cb=None,
    watch_symlink_chain_cb=None,
    project_scoped: bool = False,
    allow_user_external_mcp: bool = False,
) -> None:
    if servers is None:
        return
    if not isinstance(servers, dict):
        raise ProviderContextError("Provider MCP configuration is invalid", project_scoped=project_scoped)
    for _, entry in servers.items():
        _verify_oksoko_mcp_entry(
            entry,
            launch_env=launch_env,
            cwd=cwd,
            project_root=project_root,
            expected_state_roots=expected_state_roots,
            anchor_root=anchor_root,
            watch_file_cb=watch_file_cb,
            watch_symlink_chain_cb=watch_symlink_chain_cb,
            project_scoped=project_scoped,
            allow_user_external_mcp=allow_user_external_mcp,
        )


def quota_identifier(*values: object, email: bool = False) -> str | None:
    """Return a consistent identifier from provider fields, or no evidence on disagreement."""
    present = [value for value in values if value is not None]
    if not present or any(
        not isinstance(value, str) or not value or len(value) > 320
        or any(char.isspace() or not char.isprintable() for char in value)
        or value.casefold() in {"default", "unknown", "none", "null"}
        or (email and (value.count("@") != 1 or value.startswith("@") or value.endswith("@")))
        for value in present
    ):
        return None
    normalized = {value.casefold() if email else value for value in present}
    return normalized.pop() if len(normalized) == 1 else None


def quota_digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8", errors="surrogatepass")).hexdigest()


def _extract_jwt_identity(value: object) -> dict[str, Any] | None:
    """Extract non-secret stable identity claims from a JWT without storing raw tokens."""
    if not isinstance(value, str):
        return None
    parts = value.split(".")
    if len(parts) != 3 or not parts[1]:
        return None
    padded = parts[1] + "=" * (-len(parts[1]) % 4)
    try:
        payload = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"),
                             object_pairs_hook=unique_provider_json)
    except Exception:
        return None
    if not isinstance(payload, dict):
        return None
    claims: dict[str, Any] = {}
    for key in ("iss", "sub", "email"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            claims[key] = val
    auth_ns = payload.get("https://api.openai.com/auth")
    if isinstance(auth_ns, dict):
        ns_claims = {
            k: auth_ns[k]
            for k in ("chatgpt_account_id", "chatgpt_user_id", "chatgpt_plan_type")
            if isinstance(auth_ns.get(k), str) and auth_ns[k].strip()
        }
        if ns_claims:
            claims["openai_auth"] = ns_claims
    return claims or None


def _strip_volatile_oauth(obj: Any, *, depth: int = 0) -> tuple[Any, bool, list[dict[str, Any]]]:
    """Strip volatile OAuth rotation fields while detecting stable account identifiers."""
    if depth > 8:
        return obj, False, []
    if isinstance(obj, dict):
        cleaned: dict[str, Any] = {}
        has_identity = False
        jwt_claims: list[dict[str, Any]] = []
        for k, v in obj.items():
            if k in _VOLATILE_OAUTH_KEYS:
                if k in ("id_token", "idToken"):
                    claims = _extract_jwt_identity(v)
                    if claims:
                        jwt_claims.append(claims)
                        has_identity = True
                continue
            if k in _ACCOUNT_IDENTITY_KEYS and isinstance(v, str) and v.strip():
                has_identity = True
            sub_val, sub_id, sub_jwt = _strip_volatile_oauth(v, depth=depth + 1)
            cleaned[k] = sub_val
            has_identity = has_identity or sub_id
            jwt_claims.extend(sub_jwt)
        return cleaned, has_identity, jwt_claims
    if isinstance(obj, list):
        items = []
        has_identity = False
        jwt_claims = []
        for item in obj:
            sub_val, sub_id, sub_jwt = _strip_volatile_oauth(item, depth=depth + 1)
            items.append(sub_val)
            has_identity = has_identity or sub_id
            jwt_claims.extend(sub_jwt)
        return items, has_identity, jwt_claims
    return obj, False, []


def _auth_file_projection(
    path: Path, *, fallback_account_anchor: bool = False, codex: bool = False,
) -> tuple[str, ...]:
    """Return a non-secret digest of an auth file tolerating only same-account OAuth rotation."""
    try:
        data = _read_regular_bytes(path, limit=_CONFIG_LIMIT)
    except FileNotFoundError:
        return ("absent",)
    try:
        parsed = json.loads(data, object_pairs_hook=unique_provider_json)
    except (ValueError, RecursionError):
        return ("raw", hashlib.sha256(data).hexdigest())
    if not isinstance(parsed, dict):
        return ("raw", hashlib.sha256(data).hexdigest())
    cleaned, has_identity, jwt_claims = _strip_volatile_oauth(parsed)
    if has_identity or fallback_account_anchor:
        encoded = json.dumps({"body": cleaned, "jwt": jwt_claims}, sort_keys=True, separators=(",", ":")).encode()
        projection = ("oauth", hashlib.sha256(encoded).hexdigest())
        tokens = parsed.get("tokens")
        if codex and isinstance(tokens, dict) and parsed.get("auth_mode") in (None, "chatgpt"):
            claims = _extract_jwt_identity(tokens.get("id_token")) or {}
            identity = claims.get("openai_auth", {})
            account = quota_identifier(tokens.get("account_id"))
            workspace = quota_identifier(tokens.get("account_id"), identity.get("chatgpt_account_id"))
            user = quota_identifier(identity.get("chatgpt_user_id"))
            plan = identity.get("chatgpt_plan_type")
            if workspace and identity.get("chatgpt_account_id") and user and plan in {
                "team", "business", "enterprise", "edu",
            }:
                return (*projection, quota_digest(workspace), quota_digest(user))
            if account or workspace:
                return (*projection, quota_digest(account or workspace), "")
        return projection
    return ("raw", hashlib.sha256(data).hexdigest())


def _inspect_and_project_claude_json(
    path: Path,
    *,
    home: Path,
    roots_to_match: set[Path],
    launch_env: dict[str, str],
    cwd: Path,
    project_root: Path | None,
    expected_state_roots: tuple[Path, Path, Path],
    watch_file_cb=None,
    watch_symlink_chain_cb=None,
    watch_alias_cb=None,
    watch_statusline_cb=None,
) -> tuple[tuple[str, ...], bool]:
    """Validate `~/.claude.json` policy and return (semantic_projection, has_oauth_account)."""
    try:
        settings = _read_settings(path)
    except FileNotFoundError:
        return ("absent",), False

    _reject_overrides(settings, _CLAUDE_FORBIDDEN_SETTINGS, statusline=True, watch_wrapper=watch_statusline_cb)
    if settings.get("forceLoginMethod", "claudeai") not in ("claudeai", "claude.ai"):
        raise ProviderContextError("Claude settings require a non-subscription or unknown login")
    # Managed Claude starts with `--strict-mcp-config` and an empty `--mcp-config`, so MCP servers
    # listed here are never loaded; their shape is checked and the file stays pinned.
    if settings.get("mcpServers") is not None and not isinstance(settings["mcpServers"], dict):
        raise ProviderContextError("Provider MCP configuration is invalid")

    projects = settings.get("projects", {})
    if not isinstance(projects, dict):
        raise ValueError("Unverifiable Claude project settings")

    projected_projects: list[list[Any]] = []
    for raw_key, entry in sorted(projects.items(), key=lambda kv: str(kv[0])):
        candidate, resolved_key = _resolve_claude_project_key(raw_key, home)
        matched = resolved_key in roots_to_match if resolved_key is not None else False
        if matched and candidate is not None and candidate != resolved_key and watch_alias_cb is not None:
            watch_alias_cb(candidate)
        # Fail closed on non-absolute/unresolvable keys that carry active overrides or invalid types.
        suspicious_unresolved = (
            resolved_key is None
            and (
                not isinstance(entry, dict)
                or any(entry.get(key) for key in _CLAUDE_ACTIVE_SETTINGS)
                or "statusLine" in entry
                or entry.get("forceLoginMethod", "claudeai") not in ("claudeai", "claude.ai")
            )
        )
        if matched or suspicious_unresolved:
            if not isinstance(entry, dict):
                raise ProviderContextError("Claude account settings activate project commands", project_scoped=True)
            if any(entry.get(key) for key in _CLAUDE_FORBIDDEN_SETTINGS) or _blocked_claude_statusline(
                entry, watch_statusline_cb
            ):
                raise ProviderContextError("Claude account settings activate project commands", project_scoped=True)
            if entry.get("forceLoginMethod", "claudeai") not in ("claudeai", "claude.ai"):
                raise ProviderContextError(
                    "Claude settings require a non-subscription or unknown login", project_scoped=True
                )
            if entry.get("mcpServers") is not None and not isinstance(entry["mcpServers"], dict):
                raise ProviderContextError("Provider MCP configuration is invalid", project_scoped=True)
        if isinstance(entry, dict):
            sec_entry = {k: entry[k] for k in sorted(_CLAUDE_SEMANTIC_KEYS) if k in entry}
            if matched or sec_entry:
                projected_projects.append([raw_key, str(resolved_key) if resolved_key else None, sec_entry])
        else:
            projected_projects.append([raw_key, str(resolved_key) if resolved_key else None, "__non_dict__"])

    top_projection = {k: settings[k] for k in sorted(_CLAUDE_SEMANTIC_KEYS) if k in settings}
    oauth_acct = settings.get("oauthAccount")
    has_oauth_account = isinstance(oauth_acct, dict) and any(
        isinstance(oauth_acct.get(k), str) and oauth_acct[k].strip() for k in _ACCOUNT_IDENTITY_KEYS
    )
    encoded = json.dumps(
        {"top": top_projection, "projects": projected_projects},
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    return ("present", hashlib.sha256(encoded).hexdigest()), has_oauth_account



def capture_profile_install_fingerprint(
    provider_family: str, profile_name: str, binary: str | Path, *, declared_version: str | None = None,
    required_helpers: Collection[str | Path] = (), verified_capabilities: Collection[str] = (),
    hash_helpers: bool = True,
) -> InstallFingerprint:
    """Capture profile-scoped installation identity without including environment values."""
    return capture_install_fingerprint(
        provider_family, profile_name, binary, declared_version=declared_version,
        required_helpers=required_helpers, verified_capabilities=verified_capabilities, hash_helpers=hash_helpers,
    )


def verify_profile_install_fingerprint(fingerprint: InstallFingerprint) -> None:
    """Fail closed when the binary or a required helper is absent or unsafe."""
    if fingerprint.binary_stamp is None:
        raise ProviderContextError("Provider executable is missing")
    for helper in fingerprint.required_helpers:
        if helper.status != "ok" or not helper.executable:
            raise ProviderContextError(f"Required provider helper cannot be verified: {helper.name}")


@dataclass(frozen=True)
class NativeContext:
    cwd: Path
    binary: str
    env: dict[str, str] = field(repr=False)
    files: dict[Path, tuple[int, ...] | None] = field(repr=False)
    directories: dict[Path, tuple[int, ...] | None] = field(repr=False)
    account_context: str = field(repr=False)
    symlinks: dict[Path, str] = field(default_factory=dict, repr=False)
    semantic_files: dict[Path, tuple[str, tuple[str, ...]]] = field(default_factory=dict, repr=False)
    project_root: Path | None = field(default=None, repr=False)
    expected_state_roots: tuple[Path, Path, Path] | None = field(default=None, repr=False)
    claude_oauth_anchor: bool = field(default=False, repr=False)
    # Provider, resolved entry executable, and the installation around it.
    installation: tuple[str, Path, InstallLayout] | None = field(default=None, repr=False)

    @property
    def codex_quota_account(self) -> tuple[str, str | None] | None:
        for kind, projection in self.semantic_files.values():
            if kind == "codex_auth_file" and len(projection) == 4:
                return "codex:" + projection[2], projection[3] or None
        return None

    @classmethod
    def capture(
        cls,
        provider: str,
        cwd: Path,
        binary: str,
        env: dict[str, str],
        *,
        project_root: Path | None = None,
        expected_state_roots: tuple[Path, Path, Path] | None = None,
    ) -> NativeContext:
        try:
            cwd = cwd.resolve(strict=True)
            resolved_project_root = project_root.resolve(strict=True) if project_root is not None else None
            launch_env = dict(env)
            launch_env.setdefault("HOME", str(Path.home()))
            launch_env["PATH"] = os.pathsep.join(
                part for part in launch_env.get("PATH", os.defpath).split(os.pathsep) if os.path.isabs(part)
            )
            for name in _IDENTITY_HOME_PATHS:
                if name in launch_env:
                    path = Path(launch_env[name])
                    if not path.is_absolute():
                        raise ValueError("Relative provider configuration root")
                    launch_env[name] = str(path.resolve())
            for name in _XDG_PATHS:
                if xdg := configured_xdg_path(launch_env, name):
                    launch_env[name] = str(xdg.resolve())
                else:
                    launch_env.pop(name, None)
            home = Path(launch_env["HOME"])
            effective_state_roots = (
                _normalize_roots(expected_state_roots)
                if expected_state_roots is not None
                else _effective_oksoko_roots(launch_env)
            )

            files: dict[Path, tuple[int, ...] | None] = {}
            account_files: dict[str, Any] = {}
            directories: dict[Path, tuple[int, ...] | None] = {}
            symlinks: dict[Path, str] = {}
            semantic_files: dict[Path, tuple[str, tuple[str, ...]]] = {}

            def watch_dir(path: Path) -> None:
                tag = _stamp(path, identity_only=True)
                if tag is not None and not stat.S_ISDIR(tag[2]):
                    raise ValueError("Untrusted provider configuration directory")
                directories[path] = tag

            def watch_file(path: Path, *, pin_account: bool = True) -> bool:
                watch_dir(path.parent)
                tag = _stamp(path)
                if tag is not None and not stat.S_ISREG(tag[2]):
                    raise ValueError("Untrusted provider configuration file")
                files[path] = tag
                if pin_account:
                    account_files[str(path)] = tag
                return tag is not None

            def watch_alias(path: Path) -> None:
                tag = _stamp(path)
                if tag is not None and stat.S_ISLNK(tag[2]):
                    files[path] = tag
                    symlinks[path] = os.readlink(path)

            def watch_executable_chain(
                raw_path: Path, *, pin_account: bool = True, require_executable: bool = True
            ) -> tuple[Path, Path]:
                chain = executable_chain(raw_path, require_executable=require_executable)
                for path, info in chain.entries.items():
                    if stat.S_ISDIR(info.st_mode):
                        directories[path] = _stat_stamp(info, identity_only=True)
                    else:
                        tag = _stat_stamp(info)
                        if files.setdefault(path, tag) != tag:
                            raise ValueError("Provider executable changed before launch")
                        if pin_account:
                            account_files[str(path)] = tag
                symlinks.update(chain.links)
                return chain.invoked, chain.resolved

            invoked_binary, resolved_binary = watch_executable_chain(Path(binary), pin_account=True)
            binary_str = str(invoked_binary)

            def watch_statusline(path: Path) -> tuple[Path, Path]:
                return watch_executable_chain(path, pin_account=False, require_executable=False)

            def require_absent(path: Path) -> None:
                tag = _stamp(path)
                if tag is not None:
                    raise ProviderContextError(
                        "Provider project settings or MCP configuration are blocked: "
                        f"{redact_secrets(str(path))}"
                    )
                files[path] = tag

            def inspect_strict(path: Path, forbidden: frozenset[str], *, allow_codex_mcp: bool = False) -> dict[str, Any]:
                if not watch_file(path):
                    return {}
                values = _read_settings(path)
                _reject_overrides(values, forbidden, statusline=provider == "claude", watch_wrapper=watch_statusline)
                if provider == "claude" and values.get("forceLoginMethod", "claudeai") not in ("claudeai", "claude.ai"):
                    raise ProviderContextError("Claude settings require a non-subscription or unknown login")
                if provider == "codex":
                    if (
                        values.get("model_provider", "openai") != "openai"
                        or values.get("forced_login_method", "chatgpt") != "chatgpt"
                        or values.get("preferred_auth_method", "chatgpt") != "chatgpt"
                    ):
                        raise ProviderContextError("Codex settings require a non-subscription provider or login")
                    features = values.get("features")
                    if features is not None:
                        if not isinstance(features, dict) or features.get("codex_hooks"):
                            raise ProviderContextError("Codex settings enable hooks or invalid features")
                    if "mcp_servers" in values and values["mcp_servers"] is not None:
                        mcp_servers = values["mcp_servers"]
                        if not isinstance(mcp_servers, dict):
                            raise ProviderContextError("Provider settings contain an active billing or command override")
                        if not allow_codex_mcp:
                            if mcp_servers:
                                raise ProviderContextError("Provider settings contain an active billing or command override")
                        elif "oksoko" in mcp_servers:
                            # Only the Oksoko server is validated and honored; other user MCP
                            # servers are isolated at exec time by `-c mcp_servers={}`.
                            _validate_mcp_servers_map(
                                {"oksoko": mcp_servers["oksoko"]},
                                launch_env=launch_env,
                                cwd=cwd,
                                project_root=resolved_project_root,
                                expected_state_roots=effective_state_roots,
                                anchor_root=None,
                                watch_file_cb=lambda p: watch_file(p, pin_account=False),
                                watch_symlink_chain_cb=lambda p: watch_executable_chain(p, pin_account=False),
                                project_scoped=False,
                                allow_user_external_mcp=True,
                            )
                return values

            roots = (cwd, *cwd.parents)
            for path in roots:
                watch_dir(path)
            roots_to_match = set(roots)
            if resolved_project_root is not None:
                roots_to_match.update((resolved_project_root, *resolved_project_root.parents))

            claude_oauth_anchor = False

            if provider == "claude":
                default_root = (home / ".claude").resolve(strict=False)
                user_root = Path(launch_env.get("CLAUDE_CONFIG_DIR", default_root))
                isolated_user_root = "CLAUDE_CONFIG_DIR" in launch_env and user_root != default_root
                non_home_claude_dirs = {path / ".claude" for path in roots if not (isolated_user_root and path == home)}
                if isolated_user_root and (
                    (cwd != Path("/") and user_root.is_relative_to(cwd))
                    or (resolved_project_root is not None and user_root.is_relative_to(resolved_project_root))
                    or user_root in non_home_claude_dirs
                ):
                    raise ValueError("Claude configuration root overlaps project settings")
                inspect_provider_project_paths(
                    provider, cwd, home=home, user_root=user_root, project_root=resolved_project_root,
                    isolated_user_root=isolated_user_root, record=files.__setitem__,
                    watch_file=lambda path: watch_file(path, pin_account=False),
                )
                inspect_strict(user_root / "settings.json", _CLAUDE_ACTIVE_SETTINGS)
                require_absent(user_root / "settings.local.json")
                claude_json_paths = (
                    (user_root / ".claude.json",)
                    if isolated_user_root
                    else tuple(dict.fromkeys((home / ".claude.json", user_root / ".claude.json")))
                )
                for cj_path in claude_json_paths:
                    watch_dir(cj_path.parent)
                    proj, has_oauth = _inspect_and_project_claude_json(
                        cj_path,
                        home=home,
                        roots_to_match=roots_to_match,
                        launch_env=launch_env,
                        cwd=cwd,
                        project_root=resolved_project_root,
                        expected_state_roots=effective_state_roots,
                        watch_file_cb=lambda p: watch_file(p, pin_account=False),
                        watch_symlink_chain_cb=lambda p: watch_executable_chain(p, pin_account=False),
                        watch_alias_cb=watch_alias,
                        watch_statusline_cb=watch_statusline,
                    )
                    semantic_files[cj_path] = ("claude_json", proj)
                    account_files[str(cj_path)] = proj
                    claude_oauth_anchor = claude_oauth_anchor or has_oauth
                cred_path = user_root / ".credentials.json"
                watch_dir(cred_path.parent)
                cred_proj = _auth_file_projection(cred_path, fallback_account_anchor=claude_oauth_anchor)
                semantic_files[cred_path] = ("auth_file", cred_proj)
                account_files[str(cred_path)] = cred_proj
                for system_root in (Path("/etc/claude-code"), Path("/Library/Application Support/ClaudeCode")):
                    inspect_strict(system_root / "managed-settings.json", _CLAUDE_ACTIVE_SETTINGS)
                    require_absent(system_root / "managed-settings.d")
                    require_absent(system_root / "managed-mcp.json")
            elif provider == "agy":
                if home != Path.home().resolve() and any(path.is_relative_to(home) for path in roots_to_match):
                    raise ValueError("Antigravity profile root overlaps project settings")
                for path in sorted(roots_to_match):
                    watch_dir(path)
                inspect_provider_project_paths(
                    provider, cwd, home=home, project_root=resolved_project_root, record=files.__setitem__,
                )
            elif provider == "codex":
                if get_platform().os_family == "linux":
                    # Include package entrypoints replaced by a symlink while allowing external aliases.
                    entries = dict.fromkeys((
                        *symlinks, *(path / "codex" for path in symlinks if path.name == "bin"), resolved_binary,
                    ))
                    for entry in entries:
                        if entry.name == "codex" and entry.parent.name == "bin":
                            _inspect_codex_package(entry, resolved_binary, files, directories, account_files)
                default_root = (home / ".codex").resolve(strict=False)
                user_root = Path(launch_env.get("CODEX_HOME", default_root))
                isolated_user_root = "CODEX_HOME" in launch_env and user_root != default_root
                non_home_codex_dirs = {path / ".codex" for path in roots if not (isolated_user_root and path == home)}
                if isolated_user_root and (
                    (cwd != cwd.parent and user_root.is_relative_to(cwd))
                    or (resolved_project_root is not None and user_root.is_relative_to(resolved_project_root))
                    or user_root in non_home_codex_dirs
                ):
                    raise ValueError("Codex configuration root overlaps project settings")
                inspect_provider_project_paths(
                    provider, cwd, home=home, user_root=user_root, project_root=resolved_project_root,
                    isolated_user_root=isolated_user_root, record=files.__setitem__,
                )
                inspect_strict(user_root / "config.toml", _CODEX_FORBIDDEN_SETTINGS, allow_codex_mcp=True)
                require_absent(user_root / "hooks.json")
                for sys_cfg in (
                    Path("/etc/codex/config.toml"),
                    Path("/etc/codex/managed_config.toml"),
                    Path("/etc/codex/requirements.toml"),
                ):
                    inspect_strict(sys_cfg, _CODEX_FORBIDDEN_SETTINGS, allow_codex_mcp=False)
                require_absent(Path("/etc/codex/hooks.json"))
                auth_path = user_root / "auth.json"
                watch_dir(auth_path.parent)
                auth_proj = _auth_file_projection(auth_path, codex=True)
                semantic_files[auth_path] = ("codex_auth_file", auth_proj)
                account_files[str(auth_path)] = auth_proj

            layout = _pin_install_layout(provider, resolved_binary, files, directories)
            encoded = json.dumps(
                ({name: launch_env.get(name) for name in (*_IDENTITY_HOME_PATHS, *_XDG_PATHS)}, account_files),
                sort_keys=True,
            ).encode()
            context = cls(
                cwd=cwd,
                binary=binary_str,
                env=launch_env,
                files=files,
                directories=directories,
                account_context=hashlib.sha256(encoded).hexdigest(),
                symlinks=symlinks,
                semantic_files=semantic_files,
                project_root=resolved_project_root,
                expected_state_roots=effective_state_roots,
                claude_oauth_anchor=claude_oauth_anchor,
                installation=(provider, resolved_binary, layout),
            )
            context.verify()
            return context
        except ProviderContextError:
            raise
        except (OSError, ValueError, RecursionError, RuntimeError) as exc:
            detail = redact_secrets(str(exc).splitlines()[0].strip())[:200] if str(exc).strip() else type(exc).__name__
            raise ProviderContextError(
                f"Provider configuration or executable identity cannot be verified ({detail})"
            ) from exc

    def installed_files(self) -> InstalledFiles | None:
        """Return the installation as this context captured it. verify() proves that it is still in place."""
        if self.installation is None:
            return None
        provider, entry, layout = self.installation
        paths = layout.members(entry)
        if not layout.complete or not self.files.keys() >= set(paths):
            return None
        return InstalledFiles(provider, layout.kind, tuple((path, self.files[path]) for path in paths))

    def verify_files(self) -> None:
        """Compare the installation and the metadata of its files. verify() also reads the settings, which is slower."""
        try:
            # An update can add a file, or a package that takes precedence, and leave every checked file in place.
            # The metadata comes last, because a file can be replaced during the walk through the package. One can also
            # be added behind the walk, which changes the time of its directory.
            walked = {path: _stamp(path)
                      for path in (self.installation[2].walked_directories if self.installation else ())}
            unchanged = ((self.installation is None or describe_install(*self.installation[:2]) == self.installation[2])
                         and all(_stamp(path, identity_only=True) == tag for path, tag in self.directories.items())
                         and all(_stamp(path) == tag for path, tag in self.files.items())
                         and all(os.readlink(path) == target for path, target in self.symlinks.items())
                         and all(_stamp(path) == tag for path, tag in walked.items()))
        except (OSError, ValueError, RuntimeError) as exc:
            raise ProviderContextError("Provider configuration or executable changed before launch") from exc
        if not unchanged:
            raise ProviderContextError("Provider configuration or executable changed before launch")

    def verify(self) -> None:
        try:
            self.verify_files()
            if self.semantic_files:
                home = Path(self.env["HOME"])
                roots_to_match = set((self.cwd, *self.cwd.parents))
                if self.project_root is not None:
                    roots_to_match.update((self.project_root, *self.project_root.parents))
                state_roots = self.expected_state_roots or _effective_oksoko_roots(self.env)
                for path, (kind, expected_proj) in self.semantic_files.items():
                    if kind == "claude_json":
                        current_proj, _ = _inspect_and_project_claude_json(
                            path,
                            home=home,
                            roots_to_match=roots_to_match,
                            launch_env=self.env,
                            cwd=self.cwd,
                            project_root=self.project_root,
                            expected_state_roots=state_roots,
                        )
                    else:
                        current_proj = _auth_file_projection(
                            path, fallback_account_anchor=self.claude_oauth_anchor, codex=kind == "codex_auth_file",
                        )
                    if current_proj != expected_proj:
                        raise ProviderContextError("Provider configuration or executable changed before launch")
            # Reading the settings takes time, in which a file can be replaced.
            self.verify_files()
        except ProviderContextError as exc:
            if "changed before launch" in str(exc):
                raise
            raise ProviderContextError("Provider configuration or executable changed before launch") from exc
        except (OSError, ValueError, RecursionError, RuntimeError) as exc:
            raise ProviderContextError("Provider configuration or executable changed before launch") from exc
