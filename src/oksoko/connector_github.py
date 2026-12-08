"""GitHub connector backed by the operator's authenticated gh CLI."""

from __future__ import annotations

import json
import math
import os
import re
import subprocess
import tempfile
import threading
from collections.abc import Callable
from contextlib import ExitStack
from typing import Any

from oksoko.connectors import ConnectorError, ToolConnector, _consume_verified_approval
from oksoko.platform import find_executable_on_path
from oksoko.security import redact_data

_REPO = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?/[A-Za-z0-9_.-]{1,100}")
_READ_COMMANDS = {
    "list_issues": ("issue", "list"),
    "get_issue": ("issue", "view"),
    "list_pull_requests": ("pr", "list"),
    "get_pull_request": ("pr", "view"),
    "repo_info": ("repo", "view"),
}
_LIST_ACTIONS = frozenset({"list_issues", "list_pull_requests"})
_NUMBER_ACTIONS = frozenset({"get_issue", "get_pull_request", "comment_issue"})
_WRITE_ACTIONS = frozenset({"comment_issue", "create_issue"})
_SUMMARY_FIELDS = "number,title,state,url"
_REPO_FIELDS = "nameWithOwner,description,url,isPrivate,defaultBranchRef"
_TOKEN_ENV = ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN")


def _run_gh(
    argv: list[str], payload: bytes | None, *, timeout: float, max_output_bytes: int,
) -> bytes:
    env = os.environ.copy()
    for key in ("GH_DEBUG", "GH_FORCE_TTY", "DEBUG"):
        env.pop(key, None)
    env.update(GH_PROMPT_DISABLED="1", GH_NO_UPDATE_NOTIFIER="1", GH_NO_EXTENSION_UPDATE_NOTIFIER="1")
    with ExitStack() as stack:
        stdin = subprocess.DEVNULL
        if payload is not None:
            stdin = stack.enter_context(tempfile.TemporaryFile())
            stdin.write(payload)
            stdin.seek(0)
        process = stack.enter_context(subprocess.Popen(
            argv, shell=False, stdin=stdin, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env,
        ))
        assert process.stdout is not None
        expired = threading.Event()

        def expire() -> None:
            expired.set()
            process.kill()

        timer = threading.Timer(timeout, expire)
        timer.daemon = True
        timer.start()
        try:
            output = process.stdout.read(max_output_bytes + 1)
            if expired.is_set():
                raise ConnectorError("GitHub CLI timed out")
            if len(output) > max_output_bytes:
                raise ConnectorError("GitHub CLI output exceeded its byte limit")
            returncode = process.wait()
            if expired.is_set():
                raise ConnectorError("GitHub CLI timed out")
            if returncode != 0:
                raise ConnectorError("GitHub CLI request failed")
            return output
        finally:
            timer.cancel()
            if process.poll() is None:
                process.kill()


def _mask_known_tokens(value: Any, tokens: tuple[str, ...]) -> Any:
    if isinstance(value, str):
        for token in tokens:
            value = value.replace(token, "[REDACTED]")
    elif isinstance(value, list):
        value = [_mask_known_tokens(item, tokens) for item in value]
    elif isinstance(value, dict):
        value = {_mask_known_tokens(key, tokens): _mask_known_tokens(item, tokens) for key, item in value.items()}
    return value


def _redact(value: Any) -> Any:
    tokens = tuple(sorted(filter(None, (os.environ.get(key) for key in _TOKEN_ENV)), key=len, reverse=True))
    return redact_data(_mask_known_tokens(value, tokens) if tokens else value)


class GitHubConnector(ToolConnector):
    """Read GitHub data and perform explicitly approved issue writes.

    Actions take a repo slug, views and comments take a positive integer
    number, and lists accept an optional limit (default 30, maximum 100).
    Comments take body. Issue creation takes title and an optional body.
    An injected runner receives argv, optional JSON stdin, and the timeout and
    output cap as keyword arguments. It returns stdout bytes on success.
    """

    connector_id = "github"
    allowed_actions = frozenset(_READ_COMMANDS) | _WRITE_ACTIONS

    def __init__(
        self, *, runner: Callable[..., bytes] = _run_gh,
        timeout: float = 15, max_output_bytes: int = 256 * 1024,
    ) -> None:
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("GitHub CLI timeout must be positive and finite")
        if type(max_output_bytes) is not int or max_output_bytes <= 0:
            raise ValueError("GitHub CLI output limit must be a positive integer")
        self._runner = runner
        self._timeout = timeout
        self._max_output_bytes = max_output_bytes

    def requires_approval(self, action: str) -> bool:
        return action not in _READ_COMMANDS

    def status(self) -> dict[str, bool]:
        """Probe GitHub.com auth without returning account details or CLI output."""
        executable = find_executable_on_path("gh")
        if executable is None:
            return {"available": False, "authenticated": False}
        authenticated = True
        try:
            self._runner([executable, "auth", "status", "--hostname", "github.com"], None,
                         timeout=min(self._timeout, 5), max_output_bytes=16 * 1024)
        except ConnectorError:
            authenticated = False
        except (OSError, subprocess.SubprocessError):
            authenticated = False
        return {"available": True, "authenticated": authenticated}

    def _command(self, action: str, parameters: dict[str, Any]) -> tuple[list[str], bytes | None]:
        if action not in self.allowed_actions:
            raise ConnectorError("Unknown GitHub action")
        repo = parameters.get("repo")
        if (type(repo) is not str or not _REPO.fullmatch(repo)
                or "--" in repo.split("/", 1)[0] or repo.endswith(("/.", "/.."))):
            raise ConnectorError("GitHub repository must be a valid owner/name slug")
        keys = {"repo"}
        number = parameters.get("number")
        if action in _NUMBER_ACTIONS:
            keys.add("number")
            if type(number) is not int or not 1 <= number <= 2**31 - 1:
                raise ConnectorError("GitHub issue or pull request number must be a positive integer")

        if action in _WRITE_ACTIONS:
            keys.add("body")
            body = parameters.get("body", "" if action == "create_issue" else None)
            if (type(body) is not str or len(body) > 65536
                    or (action == "comment_issue" and not body.strip())):
                raise ConnectorError("GitHub issue body is missing or invalid")
            payload = {"body": body}
            endpoint = f"repos/{repo}/issues"
            if action == "comment_issue":
                endpoint += f"/{number}/comments"
            else:
                keys.add("title")
                title = parameters.get("title")
                if type(title) is not str or not title.strip() or len(title) > 256:
                    raise ConnectorError("GitHub issue title is missing or invalid")
                payload["title"] = title
            argv = ["gh", "api", endpoint, "--hostname", "github.com", "--method", "POST", "--input", "-"]
            stdin = json.dumps(payload).encode("ascii")
        else:
            argv = ["gh", *_READ_COMMANDS[action]]
            stdin = None
            if action == "repo_info":
                argv.extend([f"github.com/{repo}", "--json", _REPO_FIELDS])
            else:
                if action in _NUMBER_ACTIONS:
                    argv.append(str(number))
                fields = _SUMMARY_FIELDS
                if action in _LIST_ACTIONS:
                    keys.add("limit")
                    limit = parameters.get("limit", 30)
                    if type(limit) is not int or not 1 <= limit <= 100:
                        raise ConnectorError("GitHub list limit must be an integer from 1 to 100")
                    argv.extend(["--limit", str(limit)])
                else:
                    fields += ",body"
                argv.extend(["--repo", f"github.com/{repo}", "--json", fields])
        if parameters.keys() - keys:
            raise ConnectorError("Unexpected GitHub action parameters")
        return argv, stdin

    def dry_run(self, action: str, parameters: dict[str, Any]) -> Any:
        self._command(action, parameters)
        return {"action": action, "parameters": _redact(parameters)}

    def execute(self, action: str, parameters: dict[str, Any]) -> Any:
        if action in _WRITE_ACTIONS:
            _consume_verified_approval(self, action, parameters)
        argv, payload = self._command(action, parameters)
        try:
            output = self._runner(argv, payload, timeout=self._timeout, max_output_bytes=self._max_output_bytes)
        except Exception:
            # Runner exceptions can contain raw CLI arguments, output, or credentials.
            raise ConnectorError("GitHub CLI execution failed") from None
        if type(output) is not bytes or len(output) > self._max_output_bytes:
            raise ConnectorError("Invalid or oversized GitHub CLI output")
        try:
            result = json.loads(output)
            if type(result) is not (list if action in _LIST_ACTIONS else dict):
                raise ValueError
            return _redact(result)
        except (ValueError, RecursionError):
            raise ConnectorError("Invalid GitHub CLI response") from None
