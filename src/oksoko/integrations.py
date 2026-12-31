"""Preview and manage the Oksoko-owned portion of native client configuration."""

from __future__ import annotations

import difflib
import errno
import hashlib
import json
import os
import re
import secrets
import stat
import threading
import tomllib
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path

from oksoko.git_utils import GitError, _directory_identity, _restore_move
from oksoko.mcp_server import render_integration_dry_run
from oksoko.platform import UnsafePathError, get_platform
from oksoko.security import redact_data, sanitize_persisted_text

ROOTS = {"claude": ".claude", "codex": ".codex", "agy": ".gemini/config"}
CONFIGS = {"claude": ".claude.json", "codex": ".codex/config.toml", "agy": ".gemini/config/mcp_config.json"}
SKILL = Path(__file__).parent / "assets/skills/oksoko/SKILL.md"
_LIMIT = 4 * 1024 * 1024
_LOCK = threading.RLock()


@contextmanager
def _directory(path, create=False):
    """Yield a pinned directory descriptor (a pinned absolute path on Windows)."""
    platform = get_platform()
    if not path.is_absolute() or ".." in path.parts:
        raise UnsafePathError("Invalid client directory")
    if os.name == "nt":
        if create:
            try:
                platform.lstat(path)
            except FileNotFoundError:
                platform.ensure_private_directory(path, parents=True)
        with platform.pin_directory(path, private=False):
            yield None
        return
    fd = platform.open_directory(path.anchor)
    try:
        for component in path.parts[1:]:
            try:
                child = platform.open_directory(component, dir_fd=fd)
            except FileNotFoundError:
                if not create:
                    raise
                try:
                    os.mkdir(component, 0o700, dir_fd=fd)
                except FileExistsError:
                    pass
                child = platform.open_directory(component, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def _read(path, parent):
    leaf = path if parent is None else path.name
    try:
        info = os.stat(leaf, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise UnsafePathError("Expected a single-link regular client file")
    fd = get_platform().open_nofollow(leaf, os.O_RDONLY, dir_fd=parent, nonblocking=True, private=False)
    with os.fdopen(fd, "rb") as stream:
        if not os.path.samestat(info, os.fstat(fd)):
            raise UnsafePathError("Client file changed during inspection")
        data = stream.read(_LIMIT + 1)
    if len(data) > _LIMIT:
        raise ValueError("Client file exceeds the integration size limit")
    return data.decode("utf-8")


def _load(path):
    try:
        with _directory(path.parent) as parent:
            return _read(path, parent)
    except FileNotFoundError:
        return None


@dataclass(frozen=True)
class _RollbackSource:
    """Bind a rollback to the file inspected for review and its private backup."""

    text: str
    info: os.stat_result
    backup: Path
    index: int
    permissions: int | None


def _entry_stat(path, parent):
    try:
        return os.stat(path if parent is None else path.name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return None


def _directory_stat(path, fd):
    return get_platform().lstat(path) if fd is None else os.fstat(fd)


def _pending_error(path, pending):
    return ValueError(f"Interrupted client rollback for {path}. Review the retained file at {pending}")


def _check_recovery(directory, fd, path, index):
    info = _directory_stat(directory, fd)
    if not get_platform().verify_private_path(directory, info, 0o700):
        raise UnsafePathError(f"Unsafe rollback directory: {directory}")
    for name in os.listdir(directory if fd is None else fd):
        if name.startswith(f"pending-{index}-"):
            raise _pending_error(path, directory / name)
    return info


def _local_recovery(path, backup):
    return path.parent / f".oksoko-rollback-{backup.name}"


def _rollback_source(path, backup, index, permissions):
    with ExitStack() as stack:
        try:
            parent = stack.enter_context(_directory(path.parent))
            info = _entry_stat(path, parent)
        except FileNotFoundError:
            info = None
        # Report a pending capture even if the public file is missing or
        # unreadable. Its absence alone cannot prove a completed removal.
        with _directory(backup) as fd:
            _check_recovery(backup, fd, path, index)
        local = _local_recovery(path, backup)
        try:
            with _directory(local) as fd:
                _check_recovery(local, fd, path, index)
        except FileNotFoundError:
            pass
        if info is None:
            return None
        text = _read(path, parent)
        if text is None:
            raise ValueError("Client file changed during review")
        return _RollbackSource(text, info, backup, index, permissions)


def _stage_rollback(path, parent, text, permissions):
    leaf = path if parent is None else path.name
    fd = get_platform().open_nofollow(leaf, os.O_CREAT | os.O_EXCL | os.O_WRONLY, dir_fd=parent)
    with os.fdopen(fd, "wb") as stream:
        stream.write(text.encode("utf-8"))
        stream.flush()
        if permissions is not None and os.name != "nt":
            # Only change our exclusively created inode, before publication.
            os.fchmod(fd, permissions & 0o777)
        os.fsync(fd)
        return os.fstat(fd)


def _rollback_in(path, parent, source, after, directory):
    """Return False only if the initial move needs a different filesystem."""
    with _directory(directory) as storage:
        private = _check_recovery(directory, storage, path, source.index)
        client = _directory_stat(path.parent, parent)
        if directory == source.backup and private.st_dev != client.st_dev:
            return False
        directories = {
            path.parent: _directory_identity(client),
            directory: _directory_identity(private),
        }
        token = f"{source.index}-{secrets.token_hex(12)}"
        pending = directory / f"pending-{token}"
        proposal = directory / f"proposed-{token}"
        retained = directory / f"retained-{token}"

        def move(old, new):
            # Traverse from the volume root without following any symlink,
            # and bind both ends of every rename to the pinned directories.
            _restore_move(Path(path.anchor), old, new, directories)

        def put_back():
            try:
                move(pending, path)
            except (OSError, ValueError, GitError):
                if _entry_stat(pending, storage) is not None:
                    raise _pending_error(path, pending) from None
                raise  # The return move succeeded but syncing it failed.

        if _read(path, parent) != source.text:
            raise ValueError("Client file changed during review")
        staged = None if after is None else _stage_rollback(proposal, storage, after, source.permissions)
        try:
            move(path, pending)
        except FileExistsError:
            raise  # A pre-existing destination is never ours to move.
        except BaseException as exc:
            # A rename can have succeeded before a directory fsync failed.
            if _entry_stat(pending, storage) is not None:
                put_back()
            elif directory == source.backup and isinstance(exc, OSError) and exc.errno == errno.EXDEV:
                return False  # Includes bind mounts with the same device ID.
            raise
        try:
            moved = _entry_stat(pending, storage)
            if (moved is None or not os.path.samestat(moved, source.info) or moved.st_mode != source.info.st_mode
                    or _read(pending, storage) != source.text):
                raise ValueError("Client file changed during rollback")
            if staged is not None:
                actual = _entry_stat(proposal, storage)
                if actual is None or not os.path.samestat(actual, staged) or _read(proposal, storage) != after:
                    raise ValueError("Staged client file changed during rollback")
                move(proposal, path)
            elif _entry_stat(path, parent) is not None:
                raise ValueError("Client file reappeared during rollback")
        except BaseException:
            current = _entry_stat(path, parent)
            if (staged is not None and current is not None and os.path.samestat(current, staged)
                    and _entry_stat(proposal, storage) is None):
                # Publication took effect before the error. Retry the sync,
                # never replace the public file or change its permissions.
                if parent is not None:
                    os.fsync(parent)
                    os.fsync(storage)
                move(pending, retained)
            else:
                put_back()
            raise
        # An editor may still write through a descriptor to the old inode.
        # Keep it recoverable even after a successful rollback.
        move(pending, retained)
        return True


def _save_rollback(path, source, after):
    with _directory(path.parent) as parent:
        if parent is not None:
            get_platform().lock_directory(parent, exclusive=True)
        try:
            if path.anchor == source.backup.anchor and _rollback_in(path, parent, source, after, source.backup):
                return
            # Cross-device renames cannot provide the required guarantees.
            local = _local_recovery(path, source.backup)
            try:
                os.mkdir(local if parent is None else local.name, 0o700, dir_fd=parent)
            except FileExistsError:
                pass
            if parent is not None:
                os.fsync(parent)
            _rollback_in(path, parent, source, after, local)
        except GitError as exc:
            raise ValueError("Cannot safely move the client file during rollback") from exc


def _save(path, before: str | _RollbackSource | None, after):
    if isinstance(before, _RollbackSource):
        return _save_rollback(path, before, after)
    with _directory(path.parent, create=after is not None) as parent:
        leaf = path if parent is None else path.name
        if parent is not None:
            get_platform().lock_directory(parent, exclusive=True)
        if _read(path, parent) != before:
            raise ValueError("Client file changed during review")
        if after is None:
            os.unlink(leaf, dir_fd=parent)
            return
        name = ".oksoko-" + secrets.token_hex(12)
        temp = path.parent / name if parent is None else name
        fd = get_platform().open_nofollow(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, dir_fd=parent)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(after.encode("utf-8"))
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp, leaf, src_dir_fd=parent, dst_dir_fd=parent)
        finally:
            try:
                os.unlink(temp, dir_fd=parent)
            except FileNotFoundError:
                pass


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate JSON keys")
    return result


def _invalid_constant(value):
    raise ValueError("Invalid JSON number")


_JSON = json.JSONDecoder(object_pairs_hook=_unique, parse_constant=_invalid_constant)


_SPACE = re.compile(r"\s*")
_COLON = re.compile(r"\s*:\s*")


def _json_member(text, start, key):
    """Locate the value and the comma to discard when deleting this member."""
    index = _SPACE.match(text, start + 1).end()
    previous_comma = None
    while text[index] != "}":
        name, end = _JSON.raw_decode(text, index)
        begin = _COLON.match(text, end).end()
        _, end = _JSON.raw_decode(text, begin)
        following = _SPACE.match(text, end).end()
        if name == key:
            if text[following] == ",":
                cut = slice(index, following + 1)
            else:
                cut = slice(previous_comma if previous_comma is not None else index, end)
            return slice(begin, end), cut
        if text[following] == "}":
            break
        previous_comma = following
        index = _SPACE.match(text, following + 1).end()
    return None, None


def _json_merge(text, entry):
    document = _JSON.decode(text)
    if not isinstance(document, dict):
        raise ValueError("Expected a JSON object")
    servers = document.get("mcpServers", {})
    if not isinstance(servers, dict):
        raise ValueError("Expected an MCP server object")
    old = servers.get("oksoko")
    if "oksoko" in servers and not isinstance(old, dict):
        raise ValueError("Invalid Oksoko server")
    if old == entry:
        return old, text

    # Splice only the affected JSON member. Re-encoding the entire document
    # would change foreign number literals, whitespace and Unicode escapes.
    root = len(text) - len(text.lstrip())
    container, _ = _json_member(text, root, "mcpServers")
    if container:
        value, cut = _json_member(text, container.start, "oksoko")
        if value:
            span = value if entry is not None else cut
            inserted = json.dumps(entry) if entry is not None else ""
            return old, text[:span.start] + inserted + text[span.stop:]
        start, key, contents = container.start, "oksoko", servers
    else:
        start, key, contents = root, "mcpServers", document
        entry = {"oksoko": entry}
    member = json.dumps(key) + ": " + json.dumps(entry)
    if contents:
        member += ","
    return old, text[:start + 1] + member + text[start + 1:]


def _foreign_chunk(chunk, owned):
    if not owned:
        return chunk
    # Preserve blank lines and standalone comments preceding the next section.
    lines = chunk.splitlines(keepends=True)
    end = len(lines)
    while end and (not lines[end - 1].strip() or lines[end - 1].lstrip().startswith("#")):
        end -= 1
    return "".join(lines[end:])


def _toml_merge(text, entry, block):
    document = tomllib.loads(text)
    servers = document.get("mcp_servers", {})
    if not isinstance(servers, dict):
        raise ValueError("Expected an MCP server table")
    old = servers.get("oksoko")
    if old is not None and not isinstance(old, dict):
        raise ValueError("Invalid Oksoko server")
    if old == entry:
        return old, text

    # Find actual table boundaries. A candidate inside a multiline value has
    # an incomplete preceding statement, even when it resembles a valid header.
    chunks = []
    start = 0
    owned = False
    if old is not None:
        for match in re.finditer(r"(?m)^[ \t]*\[[^\n]*", text):
            try:
                header = tomllib.loads(match[0])
                tomllib.loads(text[start:match.start()])
            except tomllib.TOMLDecodeError:
                continue
            chunks.append(_foreign_chunk(text[start:match.start()], owned))
            start = match.start()
            owned = isinstance(header.get("mcp_servers"), dict) and "oksoko" in header["mcp_servers"]
    chunks.append(_foreign_chunk(text[start:], owned))
    result = "".join(chunks)
    if entry is not None:
        result += ("" if not result or result.endswith("\n") else "\n") + block
        document.setdefault("mcp_servers", {})["oksoko"] = entry
    else:
        del servers["oksoko"]
    actual = tomllib.loads(result)
    if not servers and "mcp_servers" not in actual:
        document.pop("mcp_servers", None)
    if actual != document:
        raise ValueError("Unable to isolate the Oksoko TOML table")
    return old, result


def can_replace_connection(entry, *, workflows=False, single_project=False):
    """Refuse silent loss of privileges or unrelated client registrations."""
    args = entry.get("args")
    if not isinstance(args, list) or not all(isinstance(arg, str) for arg in args) or "mcp-serve" not in args:
        return False
    protected = {"--allow-write", "--allow-workspace-write", "--external-worker", "--external-dispatch"}
    if not workflows:
        protected.update({"--external-workflows", "--external-owner-key-file"})
    if single_project:
        protected.add("--multi-project")
    # argparse also accepts unambiguous long-option prefixes.
    for arg in args:
        option = arg.split("=", 1)[0]
        if option.startswith("--") and any(flag.startswith(option) for flag in protected):
            return False
    return True


def _plan(client, kind, action, project_path):
    if client not in ROOTS or kind not in ("skill", "mcp") or action not in ("install", "remove"):
        raise ValueError("Invalid integration")
    home = Path.home()
    remove = action == "remove"
    path = home / ROOTS[client] / "skills/oksoko/SKILL.md" if kind == "skill" else home / CONFIGS[client]
    source = _load(path)
    if kind == "skill":
        if source is not None:
            lines = source.splitlines()
            if not lines or lines[0] != "---" or "---" not in lines[1:]:
                raise ValueError("Missing skill front matter")
            if "name: oksoko" not in lines[1:lines.index("---", 1)]:
                raise ValueError("The existing file does not identify itself as the Oksoko skill")
        old, new = source, None if remove else SKILL.read_bytes().decode()
        replacement = new
        lines = difflib.unified_diff((old or "").splitlines(), (new or "").splitlines(), lineterm="")
        diff = sanitize_persisted_text("\n".join(lines), 3000) or ""
    else:
        if not remove and not project_path:
            raise ValueError("Select a registered project")
        proposal = render_integration_dry_run(project_path=str(project_path)) if not remove else {}
        new = None if remove else proposal["claude_code (~/.claude.json or .mcp.json)"]["mcpServers"]["oksoko"]
        if client == "codex":
            old, replacement = _toml_merge(source or "", new, proposal.get("codex_cli (~/.codex/config.toml)", ""))
        else:
            old, replacement = _json_merge("{}\n" if source is None else source, new)
        if old is not None and not remove and not can_replace_connection(old, single_project=True):
            raise ValueError("Existing connection requires explicit review")
        diff = redact_data({"before": old, "after": new})
    if old == new:
        change = "unchanged"
    elif remove:
        change = "remove"
    else:
        change = "install" if old is None else "update"
    # Bind the panel confirmation to the exact input and proposed output.
    revision = hashlib.sha256(json.dumps([str(path), source, replacement]).encode()).hexdigest()
    return {"target": str(path), "action": change, "installed": old is not None,
            "diff": diff, "revision": revision}, source, replacement


def preview(client, kind, action="install", project_path=None):
    return _plan(client, kind, action, project_path)[0]


def _change(client, kind, action, project_path, confirmed, revision):
    if confirmed is not True:
        raise ValueError("Confirmation required")
    with _LOCK:
        plan, before, after = _plan(client, kind, action, project_path)
        if revision is not None and plan["revision"] != revision:
            raise ValueError("Integration changed since preview")
        if plan["action"] != "unchanged":
            path = Path(plan["target"])
            _save(path, before, after)
            if kind == "skill" and action == "remove":
                with _directory(path.parent.parent) as parent:
                    try:
                        os.rmdir(path.parent if parent is None else "oksoko", dir_fd=parent)
                    except OSError as exc:
                        if exc.errno not in (errno.ENOTEMPTY, errno.EEXIST, errno.ENOENT):
                            raise
        return plan


def apply(client, kind, project_path=None, *, confirmed=False, revision=None):
    return _change(client, kind, "install", project_path, confirmed, revision)


def remove(client, kind, project_path=None, *, confirmed=False, revision=None):
    return _change(client, kind, "remove", project_path, confirmed, revision)


def status(project_path=None):
    clients = {}
    for client, relative in ROOTS.items():
        card = clients[client] = {}
        try:
            with _directory(Path.home() / relative):
                card["root_exists"] = True
        except FileNotFoundError:
            card["root_exists"] = False
        except (OSError, ValueError):
            card["root_exists"] = None
        for kind in ("skill", "mcp"):
            compare = kind == "skill" or project_path is not None
            try:
                plan = preview(client, kind, "install" if compare else "remove", project_path)
                card[kind] = {"installed": plan["installed"], "current": plan["action"] == "unchanged" if compare else None}
            except (OSError, ValueError):
                card[kind] = {"installed": None, "current": None, "error": "unavailable"}
    return {"clients": clients}
