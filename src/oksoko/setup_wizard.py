"""First-run status, workspace registration and private Telegram setup."""

from __future__ import annotations

import http.client
import json
import os
import platform
import re
import ssl
import subprocess
import sys
import threading
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable

from oksoko.conversation import is_conversation_project
from oksoko.models import WorkspaceType
from oksoko.onboarding import OnboardingService
from oksoko.platform import find_executable_on_path
from oksoko.telegram_bot import BotConfig, BotError, _telegram_lock, config_path, load_config, save_config
from oksoko.work_folders import FolderError

WORKSPACE_TYPES = (
    WorkspaceType.DEVELOPMENT, WorkspaceType.RESEARCH, WorkspaceType.SOCIAL_MEDIA, WorkspaceType.GENERAL_CHAT,
    WorkspaceType.PERSONAL_ASSISTANT, WorkspaceType.MARKETING, WorkspaceType.BUSINESS, WorkspaceType.CUSTOM,
)
NATIVE_PROVIDERS = ("claude", "codex", "agy")
OPTIONAL_PROVIDERS = (*NATIVE_PROVIDERS, "opencode", "gemini", "qwen", "aider", "openrouter")
BOT_TOKEN = re.compile(r"[0-9]{5,20}:[A-Za-z0-9_-]{30,64}")
MASKED_TOKEN = "********"
TELEGRAM_HOST = "api.telegram.org"
TELEGRAM_TIMEOUT = 15.0
MAX_TELEGRAM_RESPONSE = 8192
E2EE_NOTICE = "Telegram bot chats are not end-to-end encrypted. Avoid sending sensitive information."


class SetupError(Exception):
    def __init__(self, status: int, key: str) -> None:
        super().__init__(key)
        self.status = status


def evaluate_setup(
    python_version: tuple[int, ...], providers: list[dict[str, Any]], workspace_ready: bool,
) -> dict[str, Any]:
    steps = {
        "system": python_version >= (3, 11),
        "providers": any(provider["ready"] for provider in providers),
        "workspace": workspace_ready,
    }
    pending = [step for step, ready in steps.items() if not ready]
    return {"steps": steps, "ready": not pending, "pending": pending, "next_step": next(iter(pending), None)}


class SetupWizard:
    def __init__(self, onboarding: OnboardingService) -> None:
        self.onboarding = onboarding
        self.engine = onboarding.engine
        self._workspace_lock = threading.Lock()

    def _workspaces(self):
        return [project for project in self.engine.store.list_projects()
                if not is_conversation_project(project.canonical_path, self.engine.paths)
                and getattr(project, "internal_workspace", False) is not True
                and Path(project.canonical_path).is_dir()]

    def _profiles(self) -> dict[str, str]:
        groups = dict.fromkeys(NATIVE_PROVIDERS)
        for name in self.engine.registry.names():
            if BOT_TOKEN.search(name):
                continue
            profile = self.engine.registry.get_profile(name)
            if name.startswith("local-") or name in {"local", "ollama"}:
                groups[name] = "local"
            elif profile is not None and profile.agent in NATIVE_PROVIDERS:
                groups[name] = profile.agent
        return {name: group or name for name, group in groups.items()}

    @staticmethod
    def _optional_providers(checks: list[dict[str, Any]], discovery: dict[str, Any]) -> list[dict[str, Any]]:
        from oksoko.provider_install import INSTALL_PAGES, install_plan

        providers = []
        for name in OPTIONAL_PROVIDERS:
            accounts = [check for check in checks if (check.get("agent") or check["name"]) == name]
            client_status = discovery.get(name, {}).get("client_status")
            installed = client_status == "cli_found" or any(check.get("installed") is True for check in accounts)
            # The OpenRouter adapter connects over HTTPS and has no local executable.
            if not installed and name not in NATIVE_PROVIDERS and name != "openrouter":
                installed = bool(find_executable_on_path(name))
            auth = [check.get("authenticated") for check in accounts]
            providers.append({
                "id": name,
                "installed": installed,
                "ide_only": not installed and client_status == "ide_only",
                "authenticated": True if True in auth else False if False in auth else None,
                "install_plan": install_plan(name) if name in INSTALL_PAGES else None,
            })
        return providers

    def status(self, *, onboarding_status: dict[str, Any] | None = None) -> dict[str, Any]:
        workspaces = self._workspaces()
        status = onboarding_status if onboarding_status is not None else self.onboarding.status(include_discovery=True)
        checks = {item["name"]: item for item in status["providers"]}
        optional = status["optional_provider_discovery"]["providers"]
        ollama = bool(find_executable_on_path("ollama"))
        providers = []
        for name, group in self._profiles().items():
            check = checks.get(name, {})
            reason = check.get("reason")
            admitted = check.get("admitted", False)
            auth = check.get("authenticated")
            detected = (admitted or check.get("installed") is True or
                        (group == "local" and (ollama or name in checks)) or
                        optional.get(group, {}).get("client_status") == "cli_found")
            allowed = (any(name in workspace.allowed_providers for workspace in workspaces) if workspaces
                       else name in self.engine.config.allowed_providers)
            state = (
                "missing" if not detected else
                "sign_in" if auth is False and group != "local" else
                "blocked" if reason not in {None, "billing_unverified", "verification_stale"}
                or (admitted and not allowed) else
                "ready" if admitted else "unchecked"
            )
            providers.append({"id": name, "kind": group, "detected": detected, "authenticated": auth,
                              "ready": admitted and allowed, "state": state,
                              "checkable": name in checks and reason not in {
                                  "unknown_profile", "disabled", "discovery_only",
                              }})
        if not any(item["kind"] == "local" for item in providers):
            providers.append({"id": "ollama", "kind": "local", "detected": ollama, "authenticated": None,
                              "ready": False, "state": "unconfigured" if ollama else "missing", "checkable": False})
        python = tuple(sys.version_info[:3])
        return {
            "system": {"platform": platform.system(), "python_version": ".".join(map(str, python))},
            "providers": providers,
            "optional_providers": self._optional_providers(status["providers"], optional),
            "workspace_types": [kind.value for kind in WORKSPACE_TYPES],
            "workspace_available": self.onboarding.folders is not None,
            **evaluate_setup(python, providers, bool(workspaces)),
        }

    def verify_providers(self, data: dict[str, Any]) -> dict[str, Any]:
        names = data.get("providers")
        if (data.keys() != {"providers"} or not isinstance(names, list)
                or not all(isinstance(name, str) and name in self._profiles() for name in names)):
            raise SetupError(400, "error.setup_request")
        result = self.onboarding.verify(data)
        return {**self.status(), "verification_timed_out": any(
            item["reason"] == "verification_timeout" for item in result["providers"]
        ), "verification": result["providers"]}

    def create_workspace(self, data: dict[str, Any]) -> dict[str, Any]:
        folder, kind = data.get("folder"), data.get("workspace_type")
        if (data.keys() != {"folder", "workspace_type"} or not isinstance(folder, str)
                or BOT_TOKEN.search(folder) or not isinstance(kind, str)
                or kind not in {item.value for item in WORKSPACE_TYPES}):
            raise SetupError(400, "error.setup_request")
        self.engine.require_control_context()
        folders = self.onboarding.folders
        if folders is None:
            raise SetupError(503, "error.work_history")
        with self._workspace_lock:
            try:
                binding = folders.bind(folder)
                path = (folders.root / binding["path"]).resolve()
                if self.engine.project_overlaps_installed_source(path):
                    raise SetupError(400, "error.setup_folder")
                folders.check(binding)
            except (FolderError, OSError, ValueError):
                raise SetupError(400, "error.setup_folder") from None
            existing = self.engine.store.get_project_by_path(path)
            if existing is not None and existing.workspace_type.value == kind:
                return {"id": existing.project_id, "workspace_type": kind, "created": False}
            if existing is not None or self._workspaces():
                raise SetupError(409, "error.setup_workspace_exists")
            project = self.engine.init_project(path, workspace_type=WorkspaceType(kind))
            return {"id": project.project_id, "workspace_type": kind, "created": True}


def telegram_get_me(token: str, timeout: float, *, include_identity: bool = False) -> bool | dict:
    if BOT_TOKEN.fullmatch(token) is None:
        return False
    if include_identity:
        result = telegram_request(token, "getMe", timeout)
        return result if _is_bot_identity(result) else False
    # A process deadline also covers DNS and peers that send bytes slowly enough
    # to keep each individual read within its socket timeout.
    try:
        result = subprocess.run(
            [sys.executable, "-I", "-B", "-c",
             "import sys; sys.path.insert(0, sys.argv[1]); "
             "from oksoko.setup_wizard import _telegram_get_me; "
             "sys.exit(0 if _telegram_get_me(sys.stdin.read(), float(sys.argv[2])) else 1)",
             str(Path(__file__).resolve().parents[1]), str(timeout)],
            input=token.encode("ascii"), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=timeout,
            shell=False,
        )
    except subprocess.TimeoutExpired:
        raise TimeoutError("Telegram setup probe deadline expired") from None
    return result.returncode == 0


def _telegram_get_me(token: str, timeout: float) -> bool:
    return _is_bot_identity(_telegram_request(token, "getMe", timeout, {})[1])


def _is_bot_identity(result: Any) -> bool:
    return (isinstance(result, dict) and result.get("is_bot") is True
            and type(result.get("id")) is int and result["id"] > 0)


class TelegramRequestError(RuntimeError):
    def __init__(self, status: int) -> None:
        super().__init__("Telegram request failed")
        self.status = status


def telegram_request(token: str, method: str, deadline: float, **params: Any) -> Any:
    """Use the isolated direct transport with a deadline for the entire request."""
    if not BOT_TOKEN.fullmatch(token) or method not in {"getMe", "getUpdates", "sendMessage"}:
        raise TelegramRequestError(0)
    try:
        child = subprocess.run(
            [sys.executable, "-I", "-B", "-c",
             "import json, sys; sys.path.insert(0, sys.argv[1]); "
             "from oksoko.setup_wizard import _telegram_request; "
             "token, params = json.load(sys.stdin); "
             "json.dump(_telegram_request(token, sys.argv[2], float(sys.argv[3]), params), sys.stdout)",
             str(Path(__file__).resolve().parents[1]), method, str(deadline)],
            input=json.dumps([token, params]).encode(), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=deadline, shell=False,
        )
        if child.returncode:
            raise TelegramRequestError(0)
        status, result = json.loads(child.stdout)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        raise TelegramRequestError(0) from None
    if status != 200:
        raise TelegramRequestError(status)
    return result


def _telegram_request(token: str, method: str, timeout: float, params: dict) -> tuple[int, Any]:
    # A direct HTTPS request does not honor proxy variables or follow redirects.
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    tls.load_default_certs()
    connection = http.client.HTTPSConnection(TELEGRAM_HOST, timeout=timeout, context=tls)
    connection.set_debuglevel(0)
    try:
        if method == "getMe":
            connection.request("GET", f"/bot{token}/getMe")
        else:
            connection.request("POST", f"/bot{token}/{method}", json.dumps(params),
                               {"Content-Type": "application/json"})
        limit = 2_000_000 if method == "getUpdates" else MAX_TELEGRAM_RESPONSE
        with connection.getresponse() as response:
            if response.status != 200:
                return response.status, None
            body = response.read(limit + 1)
        if len(body) > limit:
            return 0, None
        payload = json.loads(body)
        if isinstance(payload, dict):
            if payload.get("ok") is True:
                return 200, payload.get("result")
            if type(payload.get("error_code")) is int:
                return payload["error_code"], None
        return 0, None
    finally:
        connection.close()


class TelegramSetupWizard:
    def __init__(self, paths, *, get_me: Callable[[str, float], bool] = telegram_get_me) -> None:
        self.paths = paths
        self.get_me = get_me
        self._probe = threading.Lock()
        self._save = threading.Lock()

    def status(self) -> dict[str, Any]:
        try:
            configured = bool(load_config(self.paths).allowed_user_ids)
        except (OSError, BotError, ValueError):
            configured = False
        return {"configured": configured, "token": MASKED_TOKEN,
                "end_to_end_encrypted": False, "notice": E2EE_NOTICE}

    @staticmethod
    def _validate(data: dict[str, Any], *, save: bool = False) -> tuple[str, tuple[int, ...]]:
        fields = {"token", "allowed_user_ids", "acknowledged"} if save else {"token", "allowed_user_ids"}
        if data.keys() != fields:
            raise SetupError(400, "error.setup_request")
        token = data["token"]
        if not isinstance(token, str) or BOT_TOKEN.fullmatch(token) is None:
            raise SetupError(400, "error.setup_telegram_token")
        ids = data["allowed_user_ids"]
        if (not isinstance(ids, list) or not ids
                or not all(type(user_id) is int and 0 < user_id < 2**52 for user_id in ids)):
            raise SetupError(400, "error.setup_telegram_users")
        if save and data["acknowledged"] is not True:
            raise SetupError(400, "error.setup_telegram_acknowledge")
        return token, tuple(dict.fromkeys(ids))

    def _check_connection(self, token: str) -> None:
        if not self._probe.acquire(blocking=False):
            raise SetupError(503, "error.setup_telegram_busy")
        try:
            connected = self.get_me(token, TELEGRAM_TIMEOUT) is True
        except TimeoutError:
            error = SetupError(504, "error.setup_telegram_timeout")
        except Exception:
            # Transport exceptions can include the URL, which contains the token.
            error = SetupError(502, "error.setup_telegram_connection")
        else:
            error = None if connected else SetupError(502, "error.setup_telegram_connection")
        finally:
            self._probe.release()
        if error is not None:
            raise error

    def check(self, data: dict[str, Any]) -> dict[str, Any]:
        token, _ = self._validate(data)
        self._check_connection(token)
        return {**self.status(), "connected": True}

    def save(self, data: dict[str, Any]) -> dict[str, Any]:
        token, ids = self._validate(data, save=True)
        path = config_path(self.paths)
        try:
            baseline = load_config(self.paths) if os.path.lexists(path) else None
        except (OSError, BotError, ValueError):
            raise SetupError(409, "error.setup_telegram_save") from None
        self._check_connection(token)
        try:
            with self._save, _telegram_lock(self.paths, name="telegram-config.lock"):
                previous = load_config(self.paths) if os.path.lexists(path) else None
                # The form explicitly replaces membership. Reject a concurrent membership or token edit.
                if (previous is None) != (baseline is None) or (
                    previous is not None and baseline is not None
                    and (previous.token, previous.allowed_user_ids) != (baseline.token, baseline.allowed_user_ids)
                ):
                    raise SetupError(409, "error.setup_telegram_save")
                previous = previous or BotConfig(token, ids[0])
                save_config(self.paths, replace(previous, token=token, allowed_user_id=ids[0],
                                                additional_user_ids=ids[1:]))
        except (OSError, BotError, ValueError):
            raise SetupError(409, "error.setup_telegram_save") from None
        return {**self.status(), "connected": True}
