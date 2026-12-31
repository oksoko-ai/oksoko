"""Discover, audit and reversibly update native client integrations.

Public results contain paths and classifications only. Configuration text and
key material stay in the private change set and owner-only backup files.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import sqlite3
import stat
import sys
import tempfile
import tomllib
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import __version__, integrations
from .adapters.context import SOURCE_MCP_LAUNCHER, WORKFLOW_ROOT_ENV, workflow_root_environment
from .auth_profiles import DEFAULT_CONFIG_ROOT_NAMES
from .config import MCP_ROOTS_ENV, OksokoPaths, load_global_config, validated_macos_mcp_environment
from .git_utils import _restore_move
from .platform import get_platform
from .state_ownership import StateOwnershipError, ensure_roots, preflight, runtime_guard
from .store import StateStore, StoreError, is_managed_worker_readonly

READONLY = "multi_project_readonly"
WORKFLOWS = "multi_project_workflows"
SKILL_ONLY = "skill_only"


@dataclass(frozen=True)
class ClientProfile:
    profile_id: str
    provider: str
    config_root: Path
    skill_paths: tuple[Path, ...]
    mcp_path: Path


def discover_client_profiles(paths: OksokoPaths, home: Path | None = None) -> list[ClientProfile]:
    """Use only default locations and explicit registrations, without enumeration."""
    home = (home or Path.home()).absolute()
    roots = [(name, name, home / folder) for name, folder in DEFAULT_CONFIG_ROOT_NAMES.items()]
    for name, spec in sorted(load_global_config(paths).auth_profiles.items()):
        root = Path(spec["config_root"])
        provider = spec["provider"]
        roots.append((name, provider, root / ".gemini" if provider == "agy" else root))

    profiles = []
    for name, provider, root in roots:
        base = root / "config" if provider == "agy" else root
        skills = [base / "skills/oksoko/SKILL.md"]
        if name == "codex":
            skills.append(home / ".agents/skills/oksoko/SKILL.md")
        if provider == "claude":
            mcp = (home if name == "claude" else root) / ".claude.json"
        else:
            mcp = base / ("config.toml" if provider == "codex" else "mcp_config.json")
        profiles.append(ClientProfile(name, provider, root, tuple(skills), mcp))
    return profiles


def _read_failure(exc):
    """Describe a refused client file without its contents."""
    if isinstance(exc, OSError):
        return exc.strerror or type(exc).__name__
    return str(exc)


def _digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


_XDG_ROOTS = ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME")


def _environment(paths):
    directories = (paths.config_dir, paths.data_dir, paths.state_dir)
    root = paths.config_dir.parent
    if get_platform().os_family == "macos":
        return validated_macos_mcp_environment(paths)
    if directories == (root / "config", root / "data", root / "state"):
        return {"OKSOKO_HOME": str(root)}
    return {name: str(directory.parent) for name, directory in zip(_XDG_ROOTS, directories, strict=True)}


def _is_legacy_macos_entry(paths, entry, expected):
    if MCP_ROOTS_ENV not in expected["env"]:
        return False
    if home := expected["env"]["OKSOKO_HOME"]:
        return entry == dict(expected, env={"OKSOKO_HOME": home})
    roots = (paths.config_dir, paths.data_dir, paths.state_dir)
    legacy = {name: str(root.parent) for name, root in zip(_XDG_ROOTS, roots, strict=True)}
    return entry == dict(expected, env=legacy)


def _launcher(oksoko_bin: str | None) -> tuple[str, list[str]]:
    command = oksoko_bin or shutil.which("oksoko")
    if command:
        return str(Path(command).expanduser().absolute()), []
    local = Path.home() / ".local" / "bin" / "oksoko"
    if os.name != "nt" and local.is_file() and os.access(local, os.X_OK):
        return str(local.absolute()), []
    source = str(Path(__file__).resolve().parents[1])
    return str(Path(sys.executable).absolute()), ["-I", "-B", "-c", SOURCE_MCP_LAUNCHER, source]


def _command(oksoko_bin):
    return _launcher(oksoko_bin)[0]


def _entry(paths, mode, oksoko_bin, key):
    command, prefix = _launcher(oksoko_bin)
    args = [*prefix, "mcp-serve", "--multi-project"]
    if mode == READONLY:
        args.append("--read-only")
    else:
        args.extend(["--external-workflows", "--external-owner-key-file", str(key)])
    env = _environment(paths)
    if mode == WORKFLOWS:
        env.update(workflow_root_environment())
    return {"command": command, "args": args, "env": env}


def _parse(text, toml):
    if text is None:
        return "missing", None
    try:
        if not text.strip():
            return "corrupt", None
        doc = tomllib.loads(text) if toml else integrations._JSON.decode(text)
        servers = doc.get("mcp_servers" if toml else "mcpServers", {})
        if not isinstance(servers, dict):
            return "corrupt", None
        if "oksoko" not in servers:
            return "missing", None
        entry = servers["oksoko"]
        return ("present", entry) if isinstance(entry, dict) else ("incompatible", None)
    except (ValueError, AttributeError, RecursionError):
        return "corrupt", None


def _valid_project(paths, binding):
    if not binding or not Path(binding).is_absolute():
        return False
    try:
        with StateStore.checkpointed_read(paths.db_file, client="Integration audit") as store:
            return store.get_project_by_path(Path(binding)) is not None
    except (OSError, StoreError, sqlite3.Error, ValueError):
        return False


def _validate_owner(value, info):
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or not re.fullmatch(r"[0-9a-f]{64}\n?", value)
            or (os.name != "nt" and (info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600))):
        raise ValueError("Invalid or insecure external owner key")


def _owner_digest(key):
    value = integrations._load(key)
    if value is None:
        return None
    _validate_owner(value, key.lstat())
    return _digest(value)


def panel_workflow_owner(paths, entry, oksoko_bin=None, *, allow_legacy=False):
    """Accept only this installation's workflow registration and its existing private key."""
    args = (entry or {}).get("args")
    if not isinstance(args, list) or not args or not all(isinstance(a, str) for a in args):
        raise ValueError("Invalid workflow arguments")
    original = entry
    option = "--external-owner-key-file="
    if args[-1].startswith(option):
        entry = dict(entry, args=[*args[:-1], option[:-1], args[-1][len(option):]])
    key = Path(entry["args"][-1])
    expected = _entry(paths, WORKFLOWS, oksoko_bin, key)
    if not key.is_absolute():
        raise ValueError("Unrecognized workflow connection")
    # Explicit homes already accepted the joined owner-key option before fingerprinting.
    legacy_entry = entry if expected["env"].get("OKSOKO_HOME") else original
    if allow_legacy and isinstance(entry.get("env"), dict) and WORKFLOW_ROOT_ENV not in entry["env"]:
        # Pre-upgrade registrations can be migrated or restored with the same owner.
        expected["env"].pop(WORKFLOW_ROOT_ENV, None)
    if entry != expected and not (allow_legacy and _is_legacy_macos_entry(paths, legacy_entry, expected)):
        raise ValueError("Unrecognized workflow connection")
    digest = _owner_digest(key)
    if digest is None:
        raise ValueError("Missing external owner key")
    return key, digest


def _is_owner_key_option(option: str, args: list[str]) -> bool:
    """Match owner-key CLI options and their unambiguous argparse prefixes."""
    if option.startswith("--external-o") and "--external-owner-key-file".startswith(option):
        return True
    if option == "--owner-key-file":
        return True
    return "acp-serve" in args and option.startswith("--o") and "--owner-key-file".startswith(option)


def _iter_mcp_server_entries(doc: Any):
    """Yield every MCP server entry from server maps at any depth, failing closed if malformed."""
    if not isinstance(doc, dict):
        raise ValueError("Invalid client configuration")
    stack: list[Any] = [doc]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            for key, value in node.items():
                if key in ("mcpServers", "mcp_servers"):
                    if not isinstance(value, dict):
                        raise ValueError("Invalid server map")
                    for entry in value.values():
                        if not isinstance(entry, dict):
                            raise ValueError("Invalid server entry")
                        yield entry
                        stack.append(entry)
                elif isinstance(value, (dict, list)):
                    stack.append(value)
        elif isinstance(node, list):
            for item in node:
                if isinstance(item, (dict, list)):
                    stack.append(item)


def require_unreferenced_keys(paths, keys, restored, home=None, *, extra_paths=()):
    """Inspect every server, including nested aliases left in a restored client file."""
    files = {profile.mcp_path for profile in discover_client_profiles(paths, home)} | restored.keys() | set(extra_paths)
    protected = {Path(key).resolve() for key in keys}
    for path in files:
        content = restored[path] if path in restored else integrations._load(path)
        if not content or not content.strip():
            continue
        try:
            toml = path.suffix == ".toml"
            doc = tomllib.loads(content) if toml else integrations._JSON.decode(content)
            for entry in _iter_mcp_server_entries(doc):
                args = entry.get("args", [])
                if not isinstance(args, list) or not all(isinstance(arg, str) for arg in args):
                    raise ValueError("Invalid server arguments")
                for index, arg in enumerate(args):
                    option, sep, option_value = arg.partition("=")
                    if _is_owner_key_option(option, args):
                        if sep:
                            if not option_value or not Path(option_value).is_absolute():
                                raise ValueError("Ambiguous owner key path")
                            value = option_value
                        else:
                            if index + 1 >= len(args):
                                raise ValueError("Ambiguous owner key path")
                            next_arg = args[index + 1]
                            if not next_arg or not Path(next_arg).is_absolute():
                                raise ValueError("Ambiguous owner key path")
                            value = next_arg
                    elif index and "=" not in args[index - 1] and _is_owner_key_option(args[index - 1], args):
                        value = arg
                    else:
                        value = option_value if (sep and arg.startswith("-")) else arg
                    if value and Path(value).is_absolute() and Path(value).resolve() in protected:
                        raise ValueError("Owner key still in use")
        except (AttributeError, OSError, RecursionError, RuntimeError, TypeError, ValueError) as exc:
            raise ValueError("Cannot verify exclusive owner key use") from exc


def panel_connection_state(paths, profile_id, mode):
    """Include unchanged configuration and owner identity in the private Panel revision."""
    profile = next((p for p in discover_client_profiles(paths) if p.profile_id == profile_id), None)
    if profile is None:
        raise ValueError("Unknown client profile")
    content = integrations._load(profile.mcp_path)
    status, entry = _parse(content, profile.provider == "codex")
    if status == "incompatible" or (status == "corrupt" and content.strip()):
        raise ValueError("Invalid client configuration")
    key = paths.config_dir / "external-owner.key"
    digest = None
    readonly = _entry(paths, READONLY, None, key)
    if entry is not None and entry != readonly and not _is_legacy_macos_entry(paths, entry, readonly):
        if mode != WORKFLOWS:
            raise ValueError("Existing connection requires explicit review")
        key, digest = panel_workflow_owner(paths, entry, allow_legacy=True)
    elif mode == WORKFLOWS:
        digest = _owner_digest(key)
        if digest is None:
            require_unreferenced_keys(paths, {key}, {})
    return key, [str(profile.mcp_path), content, str(key), digest]


def _audit_mcp(paths, profile, oksoko_bin):
    path = profile.mcp_path
    try:
        status, entry = _parse(integrations._load(path), profile.provider == "codex")
    except UnicodeDecodeError:
        status, entry = "corrupt", None
    except (OSError, ValueError) as exc:
        return {"path": str(path), "status": "blocked", "mode": None, "reason": _read_failure(exc)}
    result = {"path": str(path), "status": status, "mode": None}
    if entry is None:
        return result
    args = entry.get("args", [])
    if not isinstance(args, list) or not all(isinstance(x, str) for x in args):
        return dict(result, status="incompatible")
    for i, arg in enumerate(args):
        if arg == "--project" or arg.startswith("--project="):
            binding = arg.partition("=")[2] if "=" in arg else (args[i + 1] if i + 1 < len(args) else "")
            status = "outdated" if _valid_project(paths, binding) else "incompatible"
            return dict(result, status=status, mode="project_bound")
    flags = set(args)
    if "--multi-project" in flags:
        if "--external-workflows" in flags and "--read-only" not in flags:
            result["mode"] = WORKFLOWS
        elif "--read-only" in flags and "--external-workflows" not in flags:
            result["mode"] = READONLY
    env = entry.get("env", {})
    pins = _environment(paths)
    if result["mode"] == WORKFLOWS:
        try:
            pins.update(workflow_root_environment())
        except ValueError as exc:
            return dict(result, status="incompatible", reason=str(exc))
    elif isinstance(env, dict) and WORKFLOW_ROOT_ENV in env:
        return dict(result, status="incompatible")
    command, prefix = _launcher(oksoko_bin)
    current = (result["mode"] and "mcp-serve" in flags and entry.get("command") == command
               and args[:len(prefix)] == prefix
               and isinstance(env, dict) and "HOME" not in env
               and all(env.get(k) == v for k, v in pins.items())
               and ("OKSOKO_HOME" in pins or not (env.keys() - pins.keys()).intersection(_XDG_ROOTS))
               and env.get("OKSOKO_HOME") == pins.get("OKSOKO_HOME"))
    if result["mode"] == WORKFLOWS:
        try:
            panel_workflow_owner(paths, entry, oksoko_bin, allow_legacy=True)
        except (ValueError, OSError):
            return dict(result, status="incompatible")
    return dict(result, status="current" if current else "outdated")


def audit_client_integrations(paths: OksokoPaths, *, home: Path | None = None,
                              skill_source: Path | None = None, oksoko_bin: str | None = None):
    canonical = hashlib.sha256((skill_source or integrations.SKILL).read_bytes()).hexdigest()
    profiles = []
    for profile in discover_client_profiles(paths, home):
        skills = []
        for path in profile.skill_paths:
            try:
                text = integrations._load(path)
                status = "missing" if text is None else "current" if _digest(text) == canonical else "outdated"
            except UnicodeDecodeError:
                status = "outdated"
            except (OSError, ValueError) as exc:
                skills.append({"path": str(path), "status": "blocked", "reason": _read_failure(exc)})
                continue
            skills.append({"path": str(path), "status": status})
        mcp = _audit_mcp(paths, profile, oksoko_bin)
        attention = any(item["status"] != "current" for item in [*skills, mcp])
        profiles.append({"profile_id": profile.profile_id, "provider": profile.provider,
                         "skills": skills, "mcp": mcp, "needs_attention": attention})
    return {"oksoko_version": __version__, "canonical_skill_sha256": canonical, "profiles": profiles,
            "needs_attention_count": sum(p["needs_attention"] for p in profiles),
            "summary": {"skills": dict(Counter(s["status"] for p in profiles for s in p["skills"])),
                        "mcp": dict(Counter(p["mcp"]["status"] for p in profiles))}}


def unavailable_upgrade_integrations() -> dict[str, Any]:
    return {"status": "unavailable", "profile_count": 0, "needs_attention_count": 0,
            "blocked_count": 0, "summary": {"skills": {}, "mcp": {}},
            "recommended_command": "oksoko integrate --audit"}


def summarize_upgrade_integrations(paths: OksokoPaths, *, home: Path | None = None,
                                   skill_source: Path | None = None,
                                   oksoko_bin: str | None = None) -> dict[str, Any]:
    """Report affected profiles and blocked files without exposing client details."""
    try:
        audit = audit_client_integrations(paths, home=home, skill_source=skill_source, oksoko_bin=oksoko_bin)
        count = audit["needs_attention_count"]
        summary = audit["summary"]
        return {"status": "needs_attention" if count else "current",
                "profile_count": len(audit["profiles"]), "needs_attention_count": count,
                "blocked_count": sum(summary[kind].get("blocked", 0) for kind in ("skills", "mcp")),
                "summary": summary, "recommended_command": "oksoko integrate --audit"}
    except Exception:
        # Diagnostics are advisory. Even exception messages can contain private paths.
        return unavailable_upgrade_integrations()


# Skip complete TOML strings so a '#' in a command or argument never becomes
# a comment when the owned table is replaced.
_TOML_TOKENS = re.compile(
    r'"""(?:\\.|"(?!"")|[^"\\])*"{3,5}'
    r"|'''(?:'(?!'')|[^'])*'{3,5}"
    r'|"(?:\\.|[^"\\])*"|\'[^\']*\'|(?P<comment>#[^\r\n]*)',
    re.DOTALL,
)


def _comments(text):
    return Counter(m["comment"] for m in _TOML_TOKENS.finditer(text) if m["comment"])


def _merge(text, toml, entry):
    if not toml:
        return integrations._json_merge(text, entry)[1]
    def quote(value):
        return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")

    args = ", ".join(map(quote, entry["args"]))
    env = ", ".join(f"{k} = {quote(v)}" for k, v in entry["env"].items())
    block = (f'[mcp_servers.oksoko]\ncommand = {quote(entry["command"])}\n'
             f'args = [{args}]\nenv = {{ {env} }}\n')
    merged = integrations._toml_merge(text, entry, block)[1]
    if merged == text:
        return text
    # Keep comments inside the replaced table as standalone lines above it.
    removed = _comments(text) - _comments(merged)
    return merged[:-len(block)] + "".join(c + "\n" for c in removed.elements()) + block


@dataclass
class _Change:
    path: Path
    kind: str
    before: str | None
    after: str | None
    action: str

    def preview(self):
        result = {"path": str(self.path), "kind": self.kind, "action": self.action}
        if self.action == "blocked" and self.before is None:
            result["reason"] = "Cannot safely read this file"
        elif self.action == "retain" and self.kind == "owner_key":
            result["reason"] = "Shared external owner key is retained at its private path"
        return result


def _prepare(paths, profiles, mode, home, skill_source, oksoko_bin, owner_key_file, *, skip_blocked: bool = False):
    if mode not in (SKILL_ONLY, READONLY, WORKFLOWS):
        raise ValueError("Unknown integration mode")
    available = {p.profile_id: p for p in discover_client_profiles(paths, home)}
    if isinstance(profiles, str):
        profiles = [profiles]
    selected = list(available) if profiles is None else list(dict.fromkeys(profiles))
    if not set(selected) <= available.keys():
        raise ValueError("Unknown client profile")
    skill = (skill_source or integrations.SKILL).read_bytes().decode("utf-8")
    key = Path(owner_key_file or paths.config_dir / "external-owner.key").expanduser().absolute()
    needs_key = set(selected)
    existing_owners = set()
    grouped = {}
    targets = set()
    for name in selected:
        changes = grouped[name] = []
        profile = available[name]
        for path in profile.skill_paths:
            targets.add(path)
            try:
                old = integrations._load(path)
            except (OSError, ValueError):
                changes.append(_Change(path, "skill", None, None, "blocked"))
                continue
            if old != skill:
                changes.append(_Change(path, "skill", old, skill, "create" if old is None else "update"))
        if mode == SKILL_ONLY:
            continue
        path = profile.mcp_path
        targets.add(path)
        try:
            old = integrations._load(path)
        except (OSError, ValueError):
            changes.append(_Change(path, "mcp", None, None, "blocked"))
            continue
        toml = profile.provider == "codex"
        action = "create" if old is None else "repair" if not old.strip() else "update"
        source = old if old and old.strip() else ("" if toml else "{}")
        try:
            _, previous = _parse(source, toml)
            owner = key
            if previous is not None and ("args" in previous or set(previous) != {"command"}):
                if not integrations.can_replace_connection(previous, workflows=mode == WORKFLOWS):
                    raise ValueError("Existing connection requires explicit review")
                previous_env = previous.get("env")
                if (isinstance(previous_env, dict) and WORKFLOW_ROOT_ENV in previous_env
                        and "--external-workflows" not in previous["args"]):
                    raise ValueError("Unexpected workflow root on a non-workflow connection")
                if any(arg.startswith("--external-") for arg in previous["args"]):
                    owner, _ = panel_workflow_owner(paths, previous, oksoko_bin, allow_legacy=True)
                    if owner_key_file is not None and owner != key:
                        raise ValueError("Cannot replace an existing workflow owner")
                    existing_owners.add(owner)
                    if owner != key:
                        needs_key.discard(name)
            new = _merge(source, toml, _entry(paths, mode, oksoko_bin, owner))
        except (OSError, ValueError, RecursionError):
            # Never replace unrelated settings when we cannot isolate the owned entry.
            new, action = None, "blocked"
        if old != new:
            changes.append(_Change(path, "mcp", old, new, action))
    blocked_profiles = []
    eligible_profiles = []
    changes = []
    skipped_changes = []
    for name, batch in grouped.items():
        if any(c.action == "blocked" for c in batch):
            blocked_profiles.append(name)
            if skip_blocked:
                skipped_changes.extend(c.preview() for c in batch)
                continue
        else:
            eligible_profiles.append(name)
        changes.extend(batch)

    effective_profiles = eligible_profiles if skip_blocked else selected
    if existing_owners.intersection(targets):
        raise ValueError("Owner key overlaps a client file")
    if needs_key.intersection(effective_profiles) and mode == WORKFLOWS:
        if key in targets:
            raise ValueError("Owner key overlaps a client file")
        try:
            existing = integrations._load(key)
            if existing is None:
                require_unreferenced_keys(paths, {key}, {}, home)
            else:
                info = key.lstat()
                if not stat.S_ISREG(info.st_mode):
                    raise ValueError("Expected a regular external owner key file")
        except (OSError, ValueError):
            changes.insert(0, _Change(key, "owner_key", None, None, "blocked"))
        else:
            if existing is None:
                changes.insert(0, _Change(key, "owner_key", None, None, "create"))
            else:
                _validate_owner(existing, info)
    plan = {"mode": mode, "profiles": effective_profiles, "changes": [c.preview() for c in changes],
            "change_count": len(changes), "blocked": any(c.action == "blocked" for c in changes),
            "applied": False, "backup_id": None}
    if skip_blocked:
        plan.update(skipped_profiles=blocked_profiles, skipped_changes=skipped_changes)
    elif plan["blocked"]:
        plan.update(blocked_profiles=blocked_profiles, eligible_profiles=eligible_profiles)
        if eligible_profiles and blocked_profiles:
            plan["hint"] = f"Select eligible clients with --profiles {' '.join(eligible_profiles)} or --skip-blocked."
    return plan, changes


def plan_integration_updates(paths, *, profiles=None, mode=WORKFLOWS, home=None,
                             skill_source=None, oksoko_bin=None, owner_key_file=None,
                             skip_blocked: bool = False):
    return _prepare(paths, profiles, mode, home, skill_source, oksoko_bin, owner_key_file,
                    skip_blocked=skip_blocked)[0]


def _require_control(paths):
    if is_managed_worker_readonly(paths.db_file):
        raise ValueError("Managed workers cannot change client integrations")


def _check_roots(paths):
    roots = preflight(paths)
    # Normal startup can adopt legacy or empty directories. Client consent
    # only covers a fresh installation or roots already verified by Oksoko.
    if any(root.classification not in ("absent", "owned") for root in roots):
        raise StateOwnershipError("Cannot install client integrations in unowned Oksoko directories")
    return roots


def _prepare_backup(paths, changes, mode, home):
    roots = _check_roots(paths)
    platform = get_platform()
    backups = paths.data_dir / "integration-backups"
    try:
        parent = platform.lstat(backups)
    except FileNotFoundError:
        pass
    else:
        if not stat.S_ISDIR(parent.st_mode) or not platform.verify_private_path(backups, parent, 0o700):
            raise StateOwnershipError("Unsafe integration backup directory")

    db = paths.db_file
    try:
        info = platform.lstat(db)
    except FileNotFoundError:
        if any(os.path.lexists(str(db) + suffix) for suffix in ("-wal", "-shm", "-journal")):
            raise StateOwnershipError("Refusing to initialize state beside orphaned SQLite files")
        info = None
    else:
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or not platform.verify_private_path(db, info, 0o600)):
            raise StateOwnershipError("Unsafe state database path")

    _require_control(paths)
    if info is not None:
        # Do not initialize or migrate a pre-existing file.
        StateStore(db, read_only=True, immutable=not os.path.lexists(str(db) + "-wal"))

    if platform.os_family == "windows":
        for root in roots:
            if root.classification == "absent":
                platform.ensure_private_directory(root.path.parent, parents=True)
    with runtime_guard(paths):
        if any(root.classification == "absent" for root in _check_roots(paths)):
            if any(root.classification != "owned" for root in ensure_roots(paths)):
                raise StateOwnershipError("Cannot verify Oksoko directories after initialization")
        # Read-only discovery works without a ledger. Workflows require a
        # complete schema, published without replacing a concurrent install.
        if mode == WORKFLOWS and info is None:
            with tempfile.TemporaryDirectory(dir=paths.data_dir) as staging:
                staged = Path(staging) / db.name
                StateStore(staged)
                _restore_move(paths.data_dir, staged, db)
        return _backup(paths, changes, home)


def _backup(paths, changes, home):
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    records = []
    for change in changes:
        record = {**change.preview(), "created": change.before is None,
                  "after_sha256": _digest(change.after)}
        if change.before is not None:
            record["mode"] = stat.S_IMODE(change.path.stat().st_mode) & 0o777
            record["before_sha256"] = _digest(change.before)
        records.append(record)
    manifest = json.dumps({"nonce": secrets.token_hex(16), "files": records,
                           "home": str((home or Path.home()).absolute())}, indent=2)
    backup_id = stamp + "-" + _digest(manifest)[:32]
    directory = paths.data_dir / "integration-backups" / backup_id
    with integrations._directory(directory.parent, create=True) as parent:
        os.mkdir(directory if parent is None else directory.name, 0o700, dir_fd=parent)
    for index, change in enumerate(changes):
        if change.before is not None:
            integrations._save(directory / f"{index}.bak", None, change.before)
    integrations._save(directory / "manifest.json", None, manifest)
    return backup_id


def apply_integration_updates(paths, *, profiles=None, mode=WORKFLOWS, home=None,
                              skill_source=None, oksoko_bin=None, owner_key_file=None, confirm=False,
                              skip_blocked: bool = False, review=None):
    plan, changes = _prepare(paths, profiles, mode, home, skill_source, oksoko_bin, owner_key_file,
                             skip_blocked=skip_blocked)
    if review is not None:
        review(plan, changes)
    if confirm is not True or not changes or plan["blocked"]:
        return plan
    if changes[0].kind == "owner_key":
        changes[0].after = secrets.token_hex(32) + "\n"
    backup_id = _prepare_backup(paths, changes, mode, home)
    try:
        for change in changes:
            integrations._save(change.path, change.before, change.after)
    except (OSError, ValueError):
        raise ValueError(f"Integration update interrupted. Review backup {backup_id}") from None
    return dict(plan, applied=True, backup_id=backup_id)


def _restore_entry(current, original, after_sha256, toml):
    """Undo only the Oksoko entry of a client file that its client rewrote later.

    Return None unless the current entry is exactly the one the update wrote.
    """
    status, applied = _parse(current, toml)
    previous = _parse(original, toml)[1]
    if applied == previous and status in ("missing", "present"):
        return current  # The entry is already restored.
    if applied is None:
        return None
    source = original if original and original.strip() else ("" if toml else "{}")
    try:
        # Rebuild the update from the backup. A matching digest proves who wrote the entry.
        if _digest(_merge(source, toml, applied)) != after_sha256:
            return None
        if previous is None:
            return (integrations._toml_merge(current, None, "")[1] if toml
                    else integrations._json_merge(current, None)[1])
        if toml and previous.keys() != {"command", "args", "env"}:
            return None  # Other keys cannot be written back without loss.
        return _merge(current, toml, previous)
    except (AttributeError, KeyError, TypeError, ValueError, RecursionError):
        return None


def rollback_integration_updates(paths, backup_id: str, *, confirm: bool = False, review=None):
    if not isinstance(backup_id, str) or not re.fullmatch(r"[0-9]{8}T[0-9]{6}Z-[0-9a-f]{32}", backup_id):
        raise ValueError("Invalid integration backup ID")
    directory = paths.data_dir / "integration-backups" / backup_id
    text = integrations._load(directory / "manifest.json")
    if text is None or _digest(text)[:32] != backup_id.split("-")[1]:
        raise ValueError("Invalid integration backup manifest")
    manifest = integrations._JSON.decode(text)
    changes = []
    retained_keys = set()
    for index, record in enumerate(manifest["files"]):
        path = Path(record["path"])
        original = None
        if not record["created"]:
            original = integrations._load(directory / f"{index}.bak")
            if original is None or _digest(original) != record["before_sha256"]:
                raise ValueError("Damaged integration backup")
        if record["kind"] == "owner_key":
            current = integrations._load(path)
            if current is None:
                raise ValueError("External owner key is missing")
            _validate_owner(current, path.lstat())
            if _digest(current) != record["after_sha256"] and (record["created"] or current != original):
                raise ValueError("External owner key changed since the integration update")
            retained_keys.add(path)
            changes.append((_Change(path, "owner_key", current, current, "retain"), None))
            continue
        if record["kind"] not in ("mcp", "skill"):
            raise ValueError("Unknown integration backup file kind")
        source = integrations._rollback_source(path, directory, index, record.get("mode"))
        if source is None:
            if original is None:
                continue
            raise ValueError("A client file changed since the integration update")
        current = source.text
        if current == original:
            continue
        action = "remove" if original is None else "restore"
        if _digest(current) != record["after_sha256"]:
            # Clients such as Claude Code keep their own state in the MCP file.
            restored = (_restore_entry(current, original, record["after_sha256"], path.suffix == ".toml")
                        if record["kind"] == "mcp" else None)
            if restored is None:
                raise ValueError("A client file changed since the integration update")
            if restored == current:
                continue
            original, action = restored, "restore_entry"
        changes.append((_Change(path, record["kind"], current, original, action), source))
    # Older backups may have replaced one workflow owner with another.
    for change, _ in changes:
        if change.kind != "mcp":
            continue
        toml = change.path.suffix == ".toml"
        previous = _parse(change.after, toml)[1]
        if previous is None:
            continue
        args = previous.get("args", [])
        if not isinstance(args, list) or not all(isinstance(arg, str) for arg in args):
            raise ValueError("Invalid saved connection")
        if any(arg.startswith("--external-") for arg in args):
            current = _parse(change.before, toml)[1]
            launcher = previous.get("command") if args[:1] == ["mcp-serve"] else None
            if launcher is not None and not isinstance(launcher, str):
                raise ValueError("Invalid saved launcher")
            saved_owner = panel_workflow_owner(paths, previous, launcher, allow_legacy=True)
            if saved_owner != panel_workflow_owner(paths, current, launcher, allow_legacy=True):
                raise ValueError("Rollback would replace a workflow owner")
    manifest_home = Path(manifest.get("home", Path.home()))
    if retained_keys:
        restored = {c.path: c.after for c, _ in changes if c.kind == "mcp"}
        require_unreferenced_keys(paths, retained_keys, restored, manifest_home)
    result = {
        "backup_id": backup_id,
        "changes": [c.preview() for c, _ in changes],
        "retained_keys": [str(c.path) for c, _ in changes if c.kind == "owner_key" and c.action == "retain"],
        "rolled_back": False,
    }
    if review is not None:
        review(result, [change for change, _ in changes])
    if confirm is True:
        _require_control(paths)
        for change, source in reversed(changes):
            if change.kind == "owner_key" or change.action == "retain":
                continue
            integrations._save(change.path, source, change.after)
        result["rolled_back"] = True
    return result
