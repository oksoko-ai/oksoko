"""Oksoko command-line interface (`oksoko`)."""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import sqlite3
import math
import os
import platform
import re
import shlex
import sys
import threading
import traceback
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from oksoko.client_evidence import client_action_detail
from oksoko import __version__, preferences, workflow_cli
from oksoko.adapters.base import ADAPTER_CONTRACT_VERSION
from oksoko.adapters.registry import AdapterContractError
from oksoko.auth_profiles import AUTH_PROFILE_PROVIDERS
from oksoko.claude_statusline import STALE_SOURCE, read_last_reading, statusline_supported, write_statusline
from oksoko.config import (
    MCP_ROOTS_ENV, OksokoPaths, load_global_config, mcp_roots_fingerprint, resolve_paths, save_global_config,
    update_global_config, set_agy_model,
    set_cross_account_failover, set_route_named_accounts, set_worker_limits,
)
from oksoko.conversation import ConversationError, ConversationService
from oksoko.council import Council, council_outcome
from oksoko.core import OksokoEngine, PolicyViolationError, SubtaskSpec
from oksoko.git_utils import GitError
from oksoko.memory import MemoryConflictError
from oksoko.memory_layers import (
    EDITABLE_MEMORY_LAYERS, MEMORY_CONFLICT_STATUSES, MEMORY_LAYERS, MEMORY_REVIEW_ACTIONS, redact_memory_entries,
)
from oksoko.mcp_server import OksokoMCPServer, load_external_owner_fingerprint, render_integration_dry_run
from oksoko.models import (
    Mode, PermissionScope, RoutingPolicy, TaskPriority, TaskRecord, TaskStatus, WorkspaceType, parse_iso,
)
from oksoko.observability import REPLAY_RISKS, format_timeline
from oksoko.panel_i18n import english_job, translate, translate_service_text
from oksoko.platform import find_executable_on_path, find_posix_cli, find_windows_cli, get_platform
from oksoko.security import SecurityError, redact_data, redact_secrets
from oksoko.state_ownership import runtime_guard
from oksoko.store import (
    WORKER_REPORT_KINDS, CheckpointedReadBusyError, FencingTokenError, LeaseConflictError, ProjectDirectoryChangedError,
    StateStore, StoreError, applied_delivery_digests,
    has_managed_worker_marker, is_managed_worker_readonly, safe_error_detail, sqlite_error_message,
)
from oksoko.work import IMAGE_MEDIA, MAX_ATTACHMENT_TEXT, MAX_IMAGE_BYTES, TEXT_SUFFIXES, WorkService
from oksoko.work_execution import MAX_TOURNAMENT_CANDIDATES, MIN_TOURNAMENT_CANDIDATES, MODES


_SETUP_TOOLS = {
    "git": "Git",
    "claude": "Claude Code",
    "codex": "Codex",
    "agy": "Antigravity",
}
_SETUP_INSTALL_URLS = {
    "claude": "https://code.claude.com/docs/en/setup",
    "codex": "https://developers.openai.com/codex/cli/",
    "agy": "https://antigravity.google/download#antigravity-cli",
}
_MACOS_APPLICATIONS = Path("/Applications")


def _parse_reserves(items: list[str] | None) -> dict[str, float]:
    reserves: dict[str, float] = {}
    for item in items or []:
        if "=" not in item:
            raise ValueError(f"Reserve must be in provider=percent format (got {item!r})")
        prov, val = item.split("=", 1)
        try:
            num = float(val.strip())
        except ValueError:
            raise ValueError(f"Reserve for {prov.strip()!r} must be a number from 0 to 95 (got {val.strip()!r}).") from None
        if not math.isfinite(num) or not 0 <= num <= 95:
            raise ValueError(f"Reserve for {prov.strip()!r} must be a number from 0 to 95 (got {val.strip()!r}).")
        reserves[prov.strip()] = num
    return reserves


def _account_binding(engine: OksokoEngine, name: str) -> str | None:
    """Identify the configured account without reading its credential files."""
    profile = engine.registry.get_profile(name)
    adapter = engine.registry.get(name)
    if profile is None or adapter is None:
        return None
    root = adapter.config_root
    identity = None
    if root is not None:
        try:
            stat_result = root.stat()
        except OSError:
            return None
        identity = (str(root), stat_result.st_dev, stat_result.st_ino)
    data = (profile.provider, profile.auth_profile, profile.effective_quota_pool, identity)
    return hashlib.sha256(json.dumps(data).encode()).hexdigest()


def _parse_bool_flag(val: str) -> bool:
    low = val.strip().lower()
    if low in ("1", "true", "on", "yes"):
        return True
    if low in ("0", "false", "off", "no"):
        return False
    raise ValueError(f"Expected on/off or true/false, got {val!r}")


def _print_output(data: Any, as_json: bool, human_fn=None) -> None:
    safe_data = redact_data(data)
    if as_json or human_fn is None:
        print(json.dumps(safe_data, indent=2, sort_keys=True, default=str))
    else:
        human_fn(safe_data)


class _RedactingArgumentParser(argparse.ArgumentParser):
    json_failure = False

    def error(self, message: str) -> None:
        if self.prog == "oksoko logs" and "invalid choice" in message:
            message = "Use 'oksoko trace <task>' to inspect a task timeline."
        message = redact_secrets(message)
        if self.json_failure:
            print(json.dumps({"status": "failed", "error": safe_error_detail(None, message) or ""}))
        super().error(message)


def _council_text(key: str, **values: str) -> str:
    return translate(_council_language(), "council." + key, **values)


def _council_language() -> str:
    locale = os.environ.get("LC_ALL") or os.environ.get("LC_MESSAGES") or os.environ.get("LANG", "")
    return "tr" if locale.lower().split(".")[0].split("_")[0] == "tr" else "en"


def build_parser(*, json_run_errors: bool = False) -> _RedactingArgumentParser:
    parser = _RedactingArgumentParser(
        prog="oksoko",
        description="Oksoko — Self-hosted, provider-independent, quota-aware multi-agent orchestration.",
    )
    parser.add_argument("--version", action="version", version=f"oksoko {__version__}")
    parser.add_argument("--json", action="store_true", help="Emit machine-readable JSON output")
    parser.add_argument(
        "--project",
        type=Path,
        default=None,
        help="Target project directory (defaults to current working directory)",
    )

    sub = parser.add_subparsers(dest="command", required=True)
    preferences.add_parser(sub)
    workflow_cli.add_parsers(sub, json_errors=json_run_errors)
    demo = sub.add_parser("try", help="Run a simulated offline job in a disposable Git workspace")
    demo.add_argument("--json", action="store_true", default=argparse.SUPPRESS,
                      help="Print the simulated result as JSON")
    demo.add_argument("--apply", action="store_true", help="Approve applying the patch in the disposable workspace")

    update = sub.add_parser("update", help="Check for or apply an official Oksoko release")
    update_commands = update.add_subparsers(dest="update_action", required=True)
    update_check = update_commands.add_parser("check", help="Read the cached release status")
    update_check.add_argument("--refresh", action="store_true", help="Refresh release status from GitHub")
    update_apply = update_commands.add_parser("apply", help="Update an owned user-local source wrapper")
    update_apply.add_argument("version", metavar="VERSION", help="Stable release version (MAJOR.MINOR.PATCH)")
    update_apply.add_argument("--confirm", action="store_true", help="Confirm the requested update")

    memory = sub.add_parser(
        "memory", help="Manage private memory and inspect workspace state",
        description="Use --project before memory to select a workspace. Conversation memory without --project "
                    "selects project-free chats. Workspace and operational memory default to the current directory.",
    )
    memory_commands = memory.add_subparsers(dest="memory_action", required=True)
    for action, help_text in (
        ("view", "View one entry or the selected layer"), ("list", "List entries in the selected layer"),
        ("set", "Explicitly save a personal fact or workspace entry"), ("export", "Export redacted JSON"),
        ("delete", "Delete an entry or clear a chat's history"),
    ):
        command = memory_commands.add_parser(action, help=help_text)
        command.add_argument("layer", choices=EDITABLE_MEMORY_LAYERS if action == "set" else MEMORY_LAYERS)
        if action == "view":
            command.add_argument("entry_id", nargs="?")
        if action in ("set", "delete"):
            command.add_argument("entry_id")
        if action == "set":
            command.add_argument("value")
            command.add_argument("--expected-version", help="Current version from view. Omit only to create an entry.")
        if action == "delete":
            command.add_argument("--confirm", action="store_true")
    search = memory_commands.add_parser("search", help="Search the selected workspace's memory")
    search.add_argument("query")
    conflicts = memory_commands.add_parser("conflicts", help="List potential conflicts in editable workspace memory")
    conflicts.add_argument("--status", choices=MEMORY_CONFLICT_STATUSES, default="pending")
    resolve = memory_commands.add_parser("resolve", help="Review a queued workspace memory conflict")
    resolve.add_argument("conflict_id")
    resolve.add_argument("--action", required=True, choices=MEMORY_REVIEW_ACTIONS,
                         help="Keep one side, keep both, or dismiss the conflict without deleting either entry")
    history = memory_commands.add_parser("history", help="View workspace decision lifecycle history")
    history.add_argument("entry_id", nargs="?")
    supersede = memory_commands.add_parser("supersede", help="Record that a newer decision supersedes an older one")
    supersede.add_argument("old_entry_id")
    supersede.add_argument("new_entry_id")
    supersede.add_argument("--rationale", required=True)
    supersede.add_argument("--expected-old-version", required=True)
    supersede.add_argument("--expected-new-version", required=True)
    reject = memory_commands.add_parser("reject", help="Record an owner rejection without deleting the decision")
    reject.add_argument("entry_id")
    reject.add_argument("--rationale", required=True)
    reject.add_argument("--expected-version", required=True)
    for command in (search, conflicts, resolve, history, supersede, reject):
        command.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Emit JSON output")

    # init
    p_forget = sub.add_parser(
        "forget", help="Archive an idle project registration",
        epilog="The first writable open migrates state from schema 8 to 9. Stop older Oksoko services before "
               "upgrading. Older versions refuse schema 9. To roll back, restore a pre-upgrade state backup.",
    )
    p_forget.add_argument("project_id_or_path")
    p_forget.add_argument("--confirm", action="store_true", help="Confirm removal of the registration")
    p_forget.add_argument("--discard-deliverables", action="store_true",
                          help="Discard pending delivery records, including those without a verified digest")
    p_forget.add_argument("--abandon-restore", action="store_true", help="Give up an interrupted restore whose checkout no longer exists")
    p_forget.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Emit JSON output")

    p_init = sub.add_parser("init", help="Register the current project safely with Oksoko")
    p_init.add_argument("--allow", help="Comma-separated provider allowlist (e.g. claude,codex)")
    p_init.add_argument("--auto-failover", choices=["on", "off"], default=None)
    p_init.add_argument("--auto-resume", choices=["on", "off"], default=None)
    p_init.add_argument(
        "--workspace-type",
        choices=[wt.value for wt in WorkspaceType],
        default=None,
        help="Workspace category (default: development, or preserved on re-init)",
    )
    p_init.add_argument(
        "--reserve",
        action="append",
        help="Quota reserve percentage for critical tasks (repeatable, e.g. --reserve claude=20)",
    )

    # config
    p_cfg = sub.add_parser("config", help="Update project or global settings")
    p_cfg.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    p_cfg.add_argument("--show", action="store_true", help="Show global settings and the current project routing policy")
    p_cfg.add_argument("--hard-quota-threshold", metavar="PCT|off",
                       help="Stop using an account when remaining quota falls to PCT%% (0–100); off disables the check")
    p_cfg.add_argument("--default-agents", metavar="LIST", help="Default provider list for new projects")
    p_cfg.add_argument("--provider-priority", metavar="LIST", help="Global provider routing priority")
    p_cfg.add_argument("--timeout", type=int, metavar="SECONDS", help="Global default task timeout")
    p_cfg.add_argument("--retries", type=int, metavar="N", help="Global retry count")
    p_cfg.add_argument("--proactive-warn", type=float, metavar="PCT")
    p_cfg.add_argument("--proactive-soft-stop", type=float, metavar="PCT")
    p_cfg.add_argument("--proactive-handover", type=float, metavar="PCT")
    p_cfg.add_argument("--allow", help="Comma-separated project provider allowlist")
    p_cfg.add_argument("--auto-failover", choices=["on", "off"])
    p_cfg.add_argument("--auto-resume", choices=["on", "off"])
    p_cfg.add_argument("--guardian", choices=["on", "off"], help="Enable or disable local Guardian checks")
    p_cfg.add_argument("--global-routing-policy", type=RoutingPolicy, choices=list(RoutingPolicy),
                       metavar="POLICY", help="Set the global routing policy for new projects and unbound work")
    p_cfg.add_argument("--routing-policy", type=RoutingPolicy, choices=list(RoutingPolicy),
                       metavar="POLICY", help="Set the current project's routing policy")
    p_cfg.add_argument("--reserve", action="append", help="Set quota reserve (e.g. --reserve claude=20)")
    p_cfg.add_argument("--agy-model", metavar="NAME|default", help="Set the global Antigravity model")
    p_cfg.add_argument("--max-parallel-workers", type=int, metavar="N", help="Set the global worker cap (1–8)")
    p_cfg.add_argument(
        "--max-parallel-workers-per-pool", type=int, metavar="N", help="Set the worker cap per quota pool (1–8)",
    )
    p_cfg.add_argument(
        "--project-max-parallel-workers", metavar="N|default", help="Set the current project's worker cap (1–8)",
    )
    p_cfg.add_argument(
        "--route-named-accounts", choices=["on", "off"],
        help="Set global named-account eligibility for initial automatic routing",
    )
    p_cfg.add_argument(
        "--cross-account-failover", choices=["on", "off"],
        help="Set global automatic account switching on quota failover",
    )

    p_guardian = sub.add_parser("guardian", help="Inspect opted-in project health offline")
    p_guardian_check = p_guardian.add_subparsers(dest="guardian_action", required=True).add_parser(
        "check", help="Report local project health findings",
    )
    p_guardian_check.add_argument("--json", action="store_true", default=argparse.SUPPRESS,
                                  help="Emit machine-readable findings")

    p_artifacts = sub.add_parser("artifacts", help="Manage the current project's local artifact registry")
    artifact_actions = p_artifacts.add_subparsers(dest="artifact_action", required=True)
    p_artifact_add = artifact_actions.add_parser("add", help="Validate and register a local artifact")
    p_artifact_add.add_argument("path", type=Path, help="File path relative to or inside the registered project root")
    artifact_actions.add_parser("list", help="List the project's registered artifacts")
    p_artifact_remove = artifact_actions.add_parser("remove", help="Remove an artifact registration")
    p_artifact_remove.add_argument("artifact_id")

    p_connectors = sub.add_parser("connectors", help="Inspect tool connectors for the current project")
    p_connectors.add_subparsers(dest="connector_action", required=True).add_parser(
        "list", help="List registered tool connectors and actions authorized in this project",
    )

    # doctor / agents / adapters / quota / status
    sub.add_parser("paths", help="Describe Oksoko state directories without creating them")
    p_restore_backups = sub.add_parser("restore-backups", help="List or remove restore backups and set-aside journals")
    p_restore_backups.add_argument("--root", type=Path, required=True, help="Git checkout root")
    p_restore_backups.add_argument("--remove", action="append", default=[], metavar="NAME",
                                   help="Remove a listed backup or journal (repeatable; requires --confirm)")
    p_restore_backups.add_argument("--confirm", action="store_true", help="Confirm removal of backups or journals")
    p_restore_backups.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    p_doctor = sub.add_parser("doctor", help="Check environment, store, CLI versions, and auth status")
    p_doctor.add_argument("--json", action="store_true", default=argparse.SUPPRESS)

    p_verify_ro = sub.add_parser(
        "verify-readonly",
        help="Run an offline verification command read-only with an isolated 0700 temp dir and JSON receipt",
    )
    p_verify_ro.add_argument("--path", type=Path, default=Path("."), help="Target repository directory (default: .)")
    p_verify_ro.add_argument("--timeout", type=float, default=600.0, help="Command timeout in seconds (default: 600)")
    p_verify_ro.add_argument("--receipt", type=Path, default=None, help="Optional path to save the tamper-evident JSON receipt")
    p_verify_ro.add_argument("--allow-network", action="store_true", default=False, help="Disable --unshare-net on Linux bwrap")
    p_verify_ro.add_argument("--pythonpath", default=None, help="Optional PYTHONPATH value (e.g. src:tests) to pass into the sanitized test environment")
    p_verify_ro.add_argument("--check-tempdir", action="store_true", default=False, help="Run the representative tempfile.TemporaryDirectory() auditor capability pre-check")
    p_verify_ro.add_argument("--provider", default=None, help="Optional provider profile name to include sandbox policy guidance in --check-tempdir")
    p_verify_ro.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    p_verify_ro.add_argument("verify_argv", nargs=argparse.REMAINDER, help="Command to run after '--'")
    p_setup = sub.add_parser("setup", help="Inspect local setup")
    setup = p_setup.add_subparsers(dest="setup_action", required=True)
    setup.add_parser("check", help="Check the host and discover local provider clients offline")
    setup_verify = setup.add_parser("verify", help="Refresh sign-in and billing evidence for selected profiles")
    setup_verify.add_argument("profiles", nargs="+")
    setup_verify.add_argument("--request-id", help="Correlate the result with this verification request")

    p_auth = sub.add_parser("auth", help="Manage official CLI sign-in flows")
    p_auth.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    auth = p_auth.add_subparsers(dest="auth_action", required=True)
    signin = auth.add_parser("signin", help="Start or inspect an official account sign-in")
    signin.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    actions = signin.add_subparsers(dest="signin_action", required=True)
    for name in ("start", "status", "cancel"):
        operation = actions.add_parser(name)
        operation.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
        if name == "start":
            operation.add_argument("--provider", choices=AUTH_PROFILE_PROVIDERS, required=True)
            operation.add_argument("--profile")
        else:
            operation.add_argument("flow_id")

    p_statusline = sub.add_parser("claude-statusline", help="Save Claude Code status-line quota telemetry")
    p_statusline.add_argument("--profile", required=True, help="Claude auth profile ID")
    p_statusline.add_argument("--passthrough", action="store_true", help="Pass the status-line JSON through unchanged")

    p_agents = sub.add_parser(
        "agents",
        help="Manage and inspect registered agents, billing acknowledgements, and named auth profiles",
        epilog="Auth profiles use profile-list, profile-add NAME --provider PROVIDER --config-root DIR "
               "[--label TEXT] --confirm, and profile-remove NAME --confirm. "
               "Save a fleet with fleet-save NAME --member SPEC [--member SPEC ...]. "
               "To turn an agent off for everyone: oksoko agents disable NAME.",
    )
    p_agents.add_argument(
        "action",
        nargs="?",
        default="list",
        choices=[
            "list", "inspect", "capabilities", "enable", "disable", "doctor", "billing-ack",
            "profile-list", "profile-add", "profile-remove", "profile-create-clean",
            "fleet-save", "fleet-list", "fleet-preview", "fleet-remove",
        ],
        help="Sub-action (default: list). Use enable NAME / disable NAME to change global agent availability.",
    )
    p_agents.add_argument("target", nargs="?", default=None, help="Target agent, profile, or fleet name")
    confirmation = p_agents.add_mutually_exclusive_group()
    confirmation.add_argument(
        "--confirm", action="store_true",
        help="Confirm adding or removing an auth profile, or confirm subscription use and disabled overage",
    )
    confirmation.add_argument("--revoke", action="store_true", help="Revoke this provider's billing acknowledgement")
    p_agents.add_argument("--provider", choices=AUTH_PROFILE_PROVIDERS, help="Provider for profile-add")
    p_agents.add_argument(
        "--config-root", metavar="DIR",
        help="Absolute CLI configuration directory for profile-add (for agy, the HOME the CLI runs with)",
    )
    p_agents.add_argument("--label", metavar="TEXT", help="Optional account label for profile-add")
    p_agents.add_argument("--name", help="Optional name for profile-create-clean")
    p_agents.add_argument("--member", action="append", metavar="SPEC",
                          help="Fleet member as profile[@model[:effort]], repeat for fleet-save")
    p_agents.add_argument("--probe", action="store_true",
                          help="Probe quotas for eligible profiles during fleet-preview without saving observations")
    p_agents.add_argument("--json", action="store_true", default=argparse.SUPPRESS)


    p_adapters = sub.add_parser(
        "adapters", help="Manage Universal Agent Adapter SDK registrations"
    )
    p_adapters.add_argument(
        "action",
        nargs="?",
        default="list",
        choices=["list", "validate", "register", "unregister"],
        help="Sub-action (default: list)",
    )
    p_adapters.add_argument("target", nargs="?", default=None, help="Optional adapter name")
    p_adapters.add_argument("--executable", type=Path, help="Absolute path to the local executable")
    p_adapters.add_argument("--contract-version", help="Adapter contract version (default: 1.0)")
    p_adapters.add_argument("--permission", action="append", help="Declare an adapter permission (repeatable)")
    p_adapters.add_argument("--confirm", action="store_true", help="Confirm external adapter registration or removal")
    p_adapters.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Emit JSON output")

    p_quota = sub.add_parser(
        "quota", help="Show quota, set reserves, recover exhausted providers, or run a Claude capacity check"
    )
    p_quota.add_argument(
        "action",
        nargs="?",
        default="show",
        choices=["show", "reserve", "recover", "history", "check-claude"],
        help="Sub-action (default: show)",
    )
    p_quota.add_argument(
        "spec",
        nargs="*",
        help="For reserve: provider=percent specs; for recover/check-claude: provider name; for history: optional task or council ID "
        "(lists the newest 100 rows; up to 10,000 completed rows are stored, running rows are never pruned)",
    )
    p_quota.add_argument(
        "--confirm",
        action="store_true",
        default=False,
        help="Explicitly confirm manual quota recovery for a runtime-exhausted provider",
    )
    p_quota.add_argument(
        "--reason",
        default="manual_user_confirmation",
        help="Audit reason recorded for manual quota recovery",
    )
    p_quota.add_argument("--json", action="store_true", default=argparse.SUPPRESS)

    p_status = sub.add_parser("status", help="Show registered project, active director lease, tasks, and checkpoint")
    p_status.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    p_tui = sub.add_parser("tui", help="View a read-only terminal dashboard")
    p_tui.add_argument("--once", action="store_true", help="Print one snapshot and exit")
    p_tui.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Print one JSON snapshot")
    selection = p_tui.add_mutually_exclusive_group()
    selection.add_argument("--job", metavar="ID", help="Show detail for a shared workflow job")
    selection.add_argument("--task", metavar="ID", help="Show detail for a task in this project")
    p_task_status = sub.add_parser("task-status", help="Look up a project task by task ID or idempotency key")
    p_task_status.add_argument("idempotency_key", metavar="TASK_ID_OR_KEY", nargs="?")
    p_task_status.add_argument("--task-id", help="Look up this task ID, or require a supplied key to match it")
    p_task_status.add_argument("--receipt", action="store_true", help="Include launch, check and delivery evidence")
    p_task_status.add_argument("--reconcile", action="store_true", help="Reconcile stale execution without dispatch")

    p_report = sub.add_parser("report", help="Submit or list advisory updates from an active worker attempt")
    p_report.add_argument("--task", help="Task ID (defaults to OKSOKO_TASK_ID)")
    p_report.add_argument("--attempt", help="Attempt ID (defaults to OKSOKO_ATTEMPT_ID)")
    p_report.add_argument("--kind", choices=WORKER_REPORT_KINDS)
    p_report.add_argument("--message")
    p_report.add_argument("--list", action="store_true", help="List the latest report of each kind per attempt")
    p_report.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Emit JSON output")

    p_trace = sub.add_parser("trace", help="Show a task's redacted run timeline")
    p_trace.add_argument("task_id", help="Task ID to trace")
    p_trace.add_argument("--json", action="store_true", default=argparse.SUPPRESS,
                         help="Emit machine-readable JSON output")

    p_route = sub.add_parser("route", help="Inspect routing decisions")
    p_explain = p_route.add_subparsers(dest="route_action", required=True).add_parser(
        "explain", help="Explain selection and admission from cached evidence",
    )
    p_explain.add_argument("--mode", choices=[mode.value for mode in Mode], default=Mode.SOLO.value)
    p_explain.add_argument("--scope", choices=[scope.value for scope in PermissionScope],
                           default=PermissionScope.READ_ONLY.value)
    p_explain.add_argument("--policy", choices=[policy.value for policy in RoutingPolicy])
    p_explain.add_argument("--model")
    p_explain.add_argument("--effort")
    p_explain.add_argument("--prompt", default="", help="Include prompt-dependent admission and outcome matching")
    p_explain.add_argument("--probe", action="store_true",
                           help="Run read-only provider billing/sign-in discovery before explaining routing")
    p_explain.add_argument("--read-limit", choices=("project",), default=None,
                           help="Require technical enforcement limiting file reads to the project")
    p_explain.add_argument("--json", action="store_true", default=argparse.SUPPRESS,
                           help="Emit machine-readable JSON output")

    council_examples = (
        '  oksoko council run "Review retry behavior" --members codex@gpt-5.4:highest,claude@sonnet:high --rounds 2\n'
        "  oksoko council retry COUNCIL_ID\n"
        "  oksoko council resolve COUNCIL_ID FINDING_ID --action accept\n"
        "  oksoko council clarify COUNCIL_ID FINDING_ID\n"
        "  oksoko council split COUNCIL_ID FINDING_ID --span 0:120 --span 121:240\n"
        "\nUse profile@model:highest to request the highest supported effort."
        "\nOther effort values request an exact match."
    )
    council = sub.add_parser("council", help=_council_text("help"), epilog=council_examples,
                             formatter_class=argparse.RawDescriptionHelpFormatter)
    council.json_failure = json_run_errors
    council_actions = council.add_subparsers(dest="action", required=True)
    action_help = {"retry": "Retry failed or skipped reviewers", "resolve": "Close an unresolved finding",
                   "clarify": "Ask the original member once, read-only, to clarify an unresolved finding",
                   "split": "Split an unresolved finding into child claims with exact source spans"}
    for action in ("run", "status", "show", "retry", "resolve", "clarify", "split"):
        command = council_actions.add_parser(
            action, help=action_help[action] if action in action_help else _council_text(action),
            description=("Retry failed or skipped reviews using the original brief, Git commit and round. "
                         "Completed reports and held deliveries are preserved.") if action == "retry" else None,
            epilog=council_examples if action == "run" else None,
            formatter_class=argparse.RawDescriptionHelpFormatter,
        )
        command.add_argument("--strict", action="store_true",
                             help="Exit 3 on incomplete review when the command otherwise succeeds")
        command.json_failure = json_run_errors
        command.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help=_council_text("json_help"))
        command.add_argument("--project", type=Path, default=argparse.SUPPRESS, help=_council_text("project_help"))
        if action == "run":
            command.add_argument("brief")
            selection_help = "Use profile, profile@model, or profile@model:effort."
            command.add_argument("--members", help=f"{_council_text('members_help')} {selection_help}")
            command.add_argument("--chair", help=f"{_council_text('chair_help')} {selection_help}")
            command.add_argument("--auditor", help=f"{_council_text('auditor_help')} {selection_help}")
            command.add_argument("--fix", action="store_true", help=_council_text("fix_help"))
            command.add_argument("--timeout", type=int, help=_council_text("timeout_help"))
            command.add_argument("--rounds", type=int, choices=(1, 2), default=1,
                                 help="Review independently in one round, or add a second round with frozen reports")
        else:
            command.add_argument("id")
            if action == "retry":
                command.add_argument("--retry-held", metavar="MEMBER",
                                     help="Retry only a held Round 2 reviewer, or a Round 1 reviewer with "
                                          "unverified source readings, by provider or report ID")
                command.add_argument("--part", metavar="PART_ID",
                                     help="Limit --retry-held to one missing Round 2 evaluation")
                command.add_argument("--resume-chair", action="store_true",
                                     help="Authorize at most one missing read-only chair dispatch for this run")
            elif action == "resolve":
                command.add_argument("finding_id", metavar="FINDING_ID")
                command.add_argument("--action", dest="resolution_action", required=True,
                                     choices=("accept", "reject", "merge"))
                command.add_argument("--target", metavar="FINDING_ID", help="Target finding in the same council")
                command.add_argument("--rationale", help="Reason for the decision (required for rejection)")
            elif action == "clarify":
                command.add_argument("finding_id", metavar="FINDING_ID")
            elif action == "split":
                command.add_argument("finding_id", metavar="FINDING_ID")
                command.add_argument("--span", dest="spans", action="append", required=True, metavar="START:END",
                                     help="Child claim character span in the source report; repeat for each claim")
                command.add_argument("--rationale", help="Reason for the split")

    verdict = sub.add_parser("verdict", help="Record the local owner's review of a completed task for routing")
    verdict.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    verdict.add_argument("task_id")
    verdict.add_argument("result", choices=("pass", "fail"))
    verdict.add_argument("--confirm", required=True, action="store_true", help="Confirm independent owner review")

    p_run = sub.add_parser("run", help="Run a managed agent task with guaranteed failover & checkpoints")
    p_run.json_failure = json_run_errors
    p_run.add_argument("--json", action="store_true", default=argparse.SUPPRESS,
                       help="Emit machine-readable JSON output")
    p_run.add_argument("--result-envelope", action="store_true", help=argparse.SUPPRESS)
    p_run.add_argument("prompt", help="Task prompt (may start with SOLO: or TEAM:)")
    p_run.add_argument("--agent", help="Explicit starting director provider (e.g. claude, codex, agy)")
    p_run.add_argument("--reporting", choices=("brief", "full"), help="Human-readable result detail")
    p_run.add_argument("--mode", choices=["chat", "solo", "team"], help="Execution mode")
    p_run.add_argument("--include-personal-memory", action="store_true",
                       help="Consent to include owner-approved personal facts in this run's director prompts")
    p_run.add_argument("--priority", choices=["low", "normal", "critical"], default="normal")
    p_run.add_argument(
        "--scope",
        choices=["chat_only", "read_only", "workspace_write"],
        default=None,
        help="chat_only/read_only: cannot change files, but local CLI agents can still read other files your account can read; workspace_write: may edit files (--delegate workers edit an isolated copy, SOLO can edit the project directly; default: read_only)",
    )
    p_run.add_argument(
        "--read-limit",
        choices=("project",),
        default=None,
        help="Refuse to start unless reading is technically limited to the project",
    )
    p_run.add_argument("--allow-no-changes", action="store_true",
                       help="Allow a write task and its workers to succeed without changing files")
    p_run.add_argument(
        "--delegate",
        action="append",
        help="Optional worker subtask in `[provider:]description` format (implies TEAM mode)",
    )
    p_run.add_argument("--delegate-agent", help="Explicit starting provider for a single --delegate subtask")
    p_run.add_argument("--first-task", action="store_true",
                       help="Pin a read-only SOLO setup task to --agent across retries and resume")
    p_run.add_argument("--first-registration", help="Require the profile registration selected during setup")
    p_run.add_argument("--first-account-binding", help="Require the verified account binding selected during setup")
    p_run.add_argument("--account-binding", help="Require a matching account binding for the explicit provider")
    p_run.add_argument("--timeout", type=int, default=None, help="Timeout in seconds for the director and for each --delegate subtask")
    p_run.add_argument("--model", default=None, help="Optional director model override")
    p_run.add_argument("--delegate-model", help="Model override for --delegate subtasks only")
    p_run.add_argument("--effort", default=None,
                       help="Reasoning effort for the director and each --delegate subtask (default: routing policy)")
    p_run.add_argument("--delegate-effort", default=None,
                       help="Reasoning effort for --delegate subtasks only. Use default for the provider default")
    p_run.add_argument("--subdir", default=None, help="Optional subdirectory within the project")
    p_run.add_argument("--idempotency-key", default=None, help="Idempotency key to prevent duplicate execution")
    p_run.add_argument(
        "--has-external-side-effects",
        action="store_true",
        default=False,
        help="Mark task as having external side effects (blocks blind automatic replay on failover)",
    )
    p_run.add_argument(
        "--idempotent",
        action="store_true",
        default=False,
        help="Explicitly declare a workspace_write task safe for automatic failover replay",
    )

    # handover / resume / pause / cancel / logs
    from oksoko.campaign_cli import add_campaign_parser

    add_campaign_parser(sub)
    p_ho = sub.add_parser("handover", help="Safely transfer director leadership to another agent")
    p_ho.add_argument("--to", help="Target provider (required for transfer)")
    p_ho.add_argument("--plan", action="store_true", help="List eligible handover targets without writing state")
    p_ho.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Emit JSON output")
    p_ho.add_argument("--reason", default="manual_handover", help="Reason recorded in checkpoint/journal")

    p_res = sub.add_parser("resume", help="Resume queued or paused tasks from durable checkpoint")
    p_res.add_argument("--agent", default=None, help="Optional preferred provider")
    p_res.add_argument("--auto", action="store_true", help="Respect project auto_resume opt-in flag")
    p_res.add_argument("--force", action="store_true", help="Resume immediately ignoring next_retry_at backoff")

    sub.add_parser("pause", help="Disable auto-resume for this project")

    p_can = sub.add_parser("cancel", help="Cancel a pending, paused, or running task")
    p_can.add_argument("task_id", help="Task ID to cancel")

    p_rerun = sub.add_parser("rerun", help="Plan or submit a new run from a stored task recipe")
    p_rerun.add_argument("task_id")
    p_rerun.add_argument("--from-checkpoint", metavar="ID")
    p_rerun.add_argument("--confirm", action="store_true", help="Submit the planned run")
    p_rerun.add_argument("--ack-replay-risk", action="append", choices=REPLAY_RISKS, default=[])
    p_rerun.add_argument("--json", action="store_true", default=argparse.SUPPRESS)

    p_logs = sub.add_parser("logs", help="Show filtered, secret-redacted event journal")
    p_logs.add_argument("--limit", type=int, default=30, help="Maximum events to show (1–500, default 30)")
    p_logs.add_argument("--type", dest="event_type", help="Filter by exact event type")
    p_logs.add_argument("--task", dest="task_id", metavar="ID", help="Filter by exact task ID")
    p_logs.add_argument("--session", dest="session_id", metavar="ID", help="Filter by exact session ID")
    p_logs.add_argument("--after-id", type=int, metavar="ID", help="Read events after this ID, oldest first (0 to start)")
    p_logs.add_argument(
        "--all-projects",
        action="store_true",
        default=False,
        help="Explicitly list events across all registered projects",
    )
    log_actions = p_logs.add_subparsers(dest="logs_action")
    p_export = log_actions.add_parser("export", help="Write a redacted JSONL journal")
    p_export.add_argument("--task", dest="task_id", metavar="ID", default=argparse.SUPPRESS)
    p_export.add_argument("--since", metavar="ISO")
    p_export.add_argument("--out", type=Path, required=True, metavar="FILE")
    p_prune = log_actions.add_parser("prune", help="Count or delete old terminal journal entries")
    p_prune.add_argument("--before", required=True, metavar="ISO")
    p_prune.add_argument("--confirm", action="store_true", help="Delete eligible journal entries")
    for action in (p_export, p_prune):
        action.add_argument("--all-projects", action="store_true", default=argparse.SUPPRESS)
        action.add_argument("--json", action="store_true", default=argparse.SUPPRESS)

    # deliverables (list / inspect / compare / user-confirmed apply)
    p_deliv = sub.add_parser(
        "deliverables", help="Compare, inspect, or explicitly apply or discard verified worker deliverables"
    )
    p_deliv.add_argument(
        "action",
        nargs="?",
        default="list",
        choices=["list", "inspect", "preview", "apply", "discard", "compare"],
        help="Sub-action (default: list)",
    )
    p_deliv.add_argument("task_id", nargs="?", default=None, help="Deliverable task ID (for inspect/preview/apply/discard)")
    p_deliv.add_argument(
        "--confirm",
        action="store_true",
        default=False,
        help="Explicitly confirm applying a verified deliverable to the project working tree, or rejecting it with discard",
    )
    p_deliv.add_argument(
        "--expect-manifest-sha256", metavar="HEX",
        help="Required for apply and discard. Use the reviewed manifest SHA-256 (64 lowercase hexadecimal characters)",
    )

    p_deliv.add_argument("--include-excluded", action="append", metavar="PATH",
                         help="Select a Git-ignored file for preview or apply (repeat per path)")
    p_deliv.add_argument("--expect-include-sha256", metavar="HEX",
                         help="Confirm the inclusion approval SHA-256 returned by preview")
    roster = p_deliv.add_mutually_exclusive_group()
    roster.add_argument("--fleet", help="Saved fleet for compare")
    roster.add_argument("--candidate", action="append", metavar="SPEC",
                        help="Candidate as profile[@model[:effort]], repeat for compare")
    p_deliv.add_argument("--prompt", help="Shared coding task for compare")
    p_deliv.add_argument("--checks", type=Path, metavar="JSON_FILE",
                         help="Acceptance checks for compare (switched off in this version)")
    p_deliv.add_argument("--timeout", type=int, metavar="SECONDS", help="Per-candidate timeout for compare")
    p_deliv.add_argument("--json", action="store_true", default=argparse.SUPPRESS)

    # mcp-serve & integrate
    p_mcp = sub.add_parser("mcp-serve", help="Run the local JSON-RPC 2.0 MCP server over stdio (read-only by default)")
    p_mcp.add_argument(
        "--read-only",
        action="store_true",
        default=False,
        help="Expose only read-only MCP tools (default unless --allow-write is passed)",
    )
    p_mcp.add_argument(
        "--allow-write",
        action="store_true",
        default=False,
        help="Enable write MCP tools (session registration, checkpoints, read-only worker delegation)",
    )
    p_mcp.add_argument(
        "--allow-workspace-write",
        action="store_true",
        default=False,
        help="Authorize workspace_write sessions/delegation over MCP (requires --allow-write)",
    )
    _add_external_mcp_options(p_mcp)

    p_acp = sub.add_parser("acp-serve", help="Run the project-bound local ACP server over stdio")
    p_acp.add_argument("--project", type=Path, default=argparse.SUPPRESS, help="Registered project directory")
    p_acp.add_argument("--read-only", action="store_true", help="Use read-only workers (always enforced)")
    p_acp.add_argument("--worker", help="Pin an allowlisted worker profile")
    p_acp.add_argument("--owner-key-file", type=Path, help="Use a private owner key for reconnect and replay")

    p_bot = sub.add_parser(
        "bot", help="Optional Telegram bot for managing jobs from a phone (setup, run, status)"
    )
    bot_commands = p_bot.add_subparsers(dest="action", required=True)
    bot_commands.add_parser("setup", help="Configure the Telegram bot")
    bot_commands.add_parser("run", help="Run the Telegram bot")
    p_bot_status = bot_commands.add_parser("status", help="Show Telegram bot status")
    p_bot_status.add_argument("--json", action="store_true", default=argparse.SUPPRESS,
                              help="Emit JSON output")
    bot_members = bot_commands.add_parser("member", help="Manage Telegram members")
    member_commands = bot_members.add_subparsers(dest="member_action", required=True)
    member_commands.add_parser("list", help="List Telegram members")
    member_remove = member_commands.add_parser("remove", help="Remove a Telegram member")
    member_remove.add_argument("slot_id", help="Opaque member slot ID")
    bot_miniapp = bot_commands.add_parser("miniapp", help="Configure the Telegram Mini App")
    bot_miniapp.add_argument("field", choices=["port", "url"])
    bot_miniapp.add_argument("value", help="Port number or HTTPS URL; use 'off' to clear")

    p_web = sub.add_parser("web", help="Open the local Oksoko conversation and project panel")
    p_web.add_argument("--port", type=int, default=8765, help="Local port (default: 8765, 0: choose a free port)")
    p_web.add_argument("--open", action="store_true", help="Open the local panel in the default desktop browser")
    p_web.add_argument("--pair", action="store_true", help="Print a single-use pairing code for the panel")
    p_web.add_argument(
        "--remote-origin", metavar="https://HOST[:PORT]",
        help="Also allow one exact private HTTPS gateway origin (tailnet or LAN reverse proxy on this host); "
             "the panel stays bound to 127.0.0.1 and still requires the access key",
    )
    web_commands = p_web.add_subparsers(dest="web_action")
    p_web_pair = web_commands.add_parser("pair", help="Print a pairing code for the running local panel")
    p_web_pair.add_argument("--port", type=int, default=argparse.SUPPRESS, help="Panel port (default: 8765)")
    p_web_pair.add_argument("--json", action="store_true", default=argparse.SUPPRESS,
                            help="Emit the pairing code and its expiry as JSON")
    p_web_open = web_commands.add_parser(
        "open", help="Open the local panel signed in, starting the panel service or a foreground panel if needed")
    p_web_open.add_argument("--port", type=int, default=argparse.SUPPRESS, help="Panel port (default: 8765)")

    p_work = sub.add_parser("work", help="Use the shared Oksoko job service without opening the web panel")
    work = p_work.add_subparsers(dest="action", required=True)
    work.add_parser("serve", help="Run the shared queue and Autopilot scheduler in the foreground")
    work.add_parser("list", help="List local workflows")
    work.add_parser("missed", help="Read undelivered results and jobs needing attention in the local queue")
    work.add_parser("ack", help="Acknowledge a delivered local result").add_argument("job_id")
    p_submit = work.add_parser("submit", help="Queue a workflow or prepare an Autopilot approval")
    p_submit.add_argument("--mode", choices=sorted(MODES), required=True)
    p_submit.add_argument(
        "--candidate-count", type=int, choices=range(MIN_TOURNAMENT_CANDIDATES, MAX_TOURNAMENT_CANDIDATES + 1),
        help="Tournament only. Number of candidates (default: 2).",
    )
    p_submit.add_argument("--request-id", help="Reuse this identifier when retrying the same request")
    p_submit.add_argument("--folder", help="Optional folder relative to the configured workflow root")
    p_submit.add_argument("--attach", type=Path, help="Optional text or image attachment")
    p_submit.add_argument("--run-at", help="ISO 8601 time with offset for Autopilot")
    p_submit.add_argument("--model", help="Require this model for the shared workflow")
    p_submit.add_argument("--effort", help="Require this reasoning effort for the shared workflow")
    p_submit.add_argument(
        "--read-limit", choices=("project",), default=None,
        help="Refuse to start unless reading is technically limited to the project",
    )
    p_submit.add_argument("--max-steps", type=int, help="Autopilot only. Maximum bounded steps (1-10)")
    p_submit.add_argument("--max-duration", type=float, help="Autopilot only. Maximum total duration in seconds")
    p_submit.add_argument("--max-tokens", type=int, help="Autopilot only. Cumulative token cost cap")
    p_submit.add_argument("--max-quota-points", type=float, help="Autopilot only. Cumulative quota points cap")
    p_submit.add_argument("--max-repairs", type=int, help="Autopilot only. Maximum bounded repair attempts (0-3)")
    p_submit.add_argument(
        "--verification", choices=("deterministic", "independent_agent", "both"),
        help="Autopilot only. Approved read-only verification mode",
    )
    p_submit.add_argument("text", help="What the workflow should do")
    for action in ("status", "cancel", "resume", "approve"):
        command = work.add_parser(action, help=f"{action.capitalize()} an existing workflow")
        command.add_argument("job_id")
        if action == "approve":
            command.add_argument("--digest", required=True, help="Schedule approval digest shown by status")
        if action == "resume":
            command.add_argument("--confirm", action="store_true",
                                 help="Confirm resuming an interrupted chat-only/read-only step after preview")
        if action == "status":
            command.add_argument("--follow", type=int, nargs="?", const=20, default=0, metavar="SECONDS",
                                 help="Wait with backoff for up to 30 seconds (default 20)")
            command.add_argument("--quota-history", action="store_true", help="Include observed account quota history")
            command.add_argument("--attribution", action="store_true", help="Include detailed stage evidence, TEAM attempts and cached account quota")

    p_int = sub.add_parser(
        "integrate", help="Inspect, audit, or reversibly update Skill and MCP integrations for native CLIs"
    )
    p_int.add_argument(
        "--dry-run",
        action="store_true",
        default=True,
        help="Print snippets without modifying any existing CLI configuration (default)",
    )
    modes = p_int.add_mutually_exclusive_group()
    modes.add_argument("--audit", action="store_true", help="Audit registered client Skill and MCP compatibility")
    modes.add_argument("--apply", action="store_true", help="Preview or apply reversible Skill and MCP updates")
    modes.add_argument("--rollback", metavar="BACKUP_ID", help="Preview or roll back an integration backup (retains shared owner keys)")
    p_int.add_argument(
        "--mode",
        choices=("skill_only", "multi_project_readonly", "multi_project_workflows"),
        default="multi_project_workflows",
        help="Integration mode for --apply (default: multi_project_workflows)",
    )
    p_int.add_argument("--profiles", nargs="+", default=None, help="Limit --apply to selected profile IDs")
    p_int.add_argument(
        "--skip-blocked", action="store_true",
        help="Skip client profiles with blocked files during --apply; never skips a blocked owner key",
    )
    p_int.add_argument("--confirm", action="store_true", help="Confirm writing changes for --apply or --rollback")
    _add_external_mcp_options(p_int)

    p_rebind = sub.add_parser(
        "rebind", help="Inspect or safely rebind a project whose directory identity changed (ENV1)"
    )
    p_rebind.add_argument("--confirm", action="store_true", help="Confirm updating the stored directory identity")
    p_rebind.add_argument("--json", action="store_true", default=argparse.SUPPRESS)

    return parser


def _add_external_mcp_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--multi-project", action="store_true", help="Require an explicit registered project per call")
    parser.add_argument("--external-worker", metavar="PROFILE", help="Bind the External Director worker profile")
    parser.add_argument("--external-owner-key-file", type=Path, metavar="PATH", help="Bind the private local owner key")
    parser.add_argument("--external-dispatch", action="store_true", help="Enable one-shot read-only worker dispatch")
    parser.add_argument("--external-workflows", action="store_true", help="Enable owner-bound shared workflows")


def _external_mcp_arguments(args: argparse.Namespace) -> list[str]:
    worker, key_file = args.external_worker, args.external_owner_key_file
    if args.multi_project and (worker is not None or args.external_dispatch
                               or getattr(args, "allow_write", False) or getattr(args, "allow_workspace_write", False)):
        raise ValueError("--multi-project only supports read-only MCP or owner-bound --external-workflows")
    if worker is not None and not worker.strip():
        raise ValueError("--external-worker requires a profile")
    if args.external_dispatch and (key_file is None or worker is None):
        raise ValueError("--external-dispatch requires --external-worker and --external-owner-key-file")
    if args.external_workflows and key_file is None:
        raise ValueError("--external-workflows requires --external-owner-key-file")
    if key_file is not None and worker is None and not args.external_workflows:
        raise ValueError("--external-owner-key-file requires an external worker or external workflows")
    flags = ["--external-worker", worker] if worker is not None else []
    if key_file is not None:
        flags.extend(["--external-owner-key-file", str(key_file.expanduser().absolute())])
    if args.external_dispatch:
        flags.append("--external-dispatch")
    if args.external_workflows:
        flags.append("--external-workflows")
    return flags


def _work_attachment(path: Path) -> dict[str, str]:
    suffix = path.suffix.lower()
    if suffix not in TEXT_SUFFIXES and suffix not in IMAGE_MEDIA:
        raise ValueError("Unsupported workflow attachment type")
    maximum = MAX_IMAGE_BYTES if suffix in IMAGE_MEDIA else MAX_ATTACHMENT_TEXT
    try:
        with path.open("rb") as file:
            contents = file.read(maximum + 1)
    except OSError as exc:
        raise ValueError("Could not read the workflow attachment") from exc
    if len(contents) > maximum:
        raise ValueError("Workflow attachment exceeds its size limit")
    if suffix in IMAGE_MEDIA:
        return {"name": path.name, "media_type": IMAGE_MEDIA[suffix], "data": base64.b64encode(contents).decode("ascii")}
    return {"name": path.name, "text": contents.decode("utf-8")}


def _run_work_command(engine: OksokoEngine, args: argparse.Namespace) -> int:
    service = WorkService(ConversationService(engine), start=args.action == "serve")
    try:
        project_id = engine.require_project(args.project.resolve()).project_id if args.project is not None and (
            args.action in ("list", "status", "missed", "ack", "resume", "approve", "cancel")
        ) else None
        if args.action in ("resume", "approve", "cancel"):
            service.require_bound_job(args.job_id, project_id)
        if args.action == "serve":
            print("Oksoko workflow queue is running.", file=sys.stderr, flush=True)
            try:
                threading.Event().wait()
            except KeyboardInterrupt:
                return 0
        elif args.action == "list":
            jobs = service.list(project_id=project_id, exact_project=True, local_only=True)
            for job in jobs:
                for metric in job["metrics"]:
                    metric.pop("quota_points", None)
                    metric.pop("tokens", None)
            _print_output({"jobs": [english_job(job) for job in jobs]}, args.json)
        elif args.action == "missed":
            batch = service.reconnect(project_id=project_id)
            batch["jobs"] = [english_job(job) for job in batch["jobs"]]
            _print_output(batch, args.json)
        elif args.action == "ack":
            _print_output(service.acknowledge(args.job_id, project_id=project_id), args.json)
        elif args.action == "submit":
            request_id = args.request_id if args.request_id is not None else uuid4().hex
            data: dict[str, Any] = {"text": args.text, "mode": args.mode, "request_id": request_id}
            if args.folder is not None:
                if args.project is not None:
                    raise ValueError("Select either --project or --folder for a workflow")
                data["folder"] = args.folder
            elif args.project is not None:
                project = engine.require_project(args.project.resolve())
                data["folder"] = service.folder_for_project(Path(project.canonical_path))
            if args.attach is not None:
                data["attachment"] = _work_attachment(args.attach)
            if args.run_at is not None:
                data["run_at"] = args.run_at
            for option in ("model", "effort"):
                if (value := getattr(args, option)) is not None:
                    data[option] = value
            autopilot_opts = {
                key: value for key, value in (
                    ("max_steps", args.max_steps),
                    ("max_duration_seconds", args.max_duration),
                    ("max_tokens", args.max_tokens),
                    ("max_quota_points", args.max_quota_points),
                    ("max_repairs", args.max_repairs),
                    ("verification", args.verification),
                ) if value is not None
            }
            if autopilot_opts:
                data["autopilot"] = autopilot_opts
            if args.candidate_count is not None:
                data["candidate_count"] = args.candidate_count
            if args.read_limit is not None:
                data["read_limit"] = args.read_limit
            _print_output(english_job(service.present(service.submit(None, data))), args.json)
        elif args.action == "status":
            job = service.feedback(args.job_id, project_id=project_id, include_attribution=args.attribution,
                                   follow_seconds=args.follow, require_binding=True)
            if args.quota_history:
                from oksoko.quota_reporting import work_history

                job["quota_history"] = work_history(service, args.job_id)
            _print_output(english_job(job), args.json)
        elif args.action == "resume":
            resumed = service.resume(args.job_id, confirm=bool(getattr(args, "confirm", False)))
            if resumed.get("preview"):
                _print_output(english_job(resumed), args.json)
            else:
                _print_output(english_job(service.present(resumed, project_id=project_id)), args.json)
        else:
            job = (service.approve(args.job_id, args.digest) if args.action == "approve"
                   else getattr(service, args.action)(args.job_id))
            _print_output(english_job(service.present(job, project_id=project_id)), args.json)
        return 0
    finally:
        service.close()


def _quota_result(lookup, *args):
    # Reporting is advisory. Never turn a completed dispatch into a retryable failure.
    try:
        return lookup(*args)
    except Exception:
        return {"unavailable": True}


def _run_efforts(engine: OksokoEngine, task: TaskRecord) -> list[dict[str, str | None]]:
    from oksoko.work import effort_evidence

    return [
        {"task_id": item.task_id, "role": item.role.value, "provider": item.assigned_provider,
         **effort_evidence(item, engine.store.list_attributed_attempts(item.task_id), engine.store)}
        for item in (task, *engine.store.list_child_tasks(task.task_id))
    ]


def _delivery_receipt(engine: OksokoEngine, task: TaskRecord) -> dict[str, Any]:
    if not task.deliverable_path:
        if task.permission_scope != PermissionScope.WORKSPACE_WRITE:
            return {"state": "not_applicable", "changed_files": []}
        if task.mode == Mode.SOLO and (task.status == TaskStatus.SUCCEEDED or client_action_detail(task.error_message)):
            events = engine.store.list_events(project_id=task.project_id, task_id=task.task_id,
                                              event_type="task.transitioned", limit=1)
            payload = events[0]["payload"] if events else {}
            observed = payload.get("observed_changes") if isinstance(payload, dict) else None
            if isinstance(observed, dict) and isinstance(observed.get("changed_files"), list):
                return {"state": "observed_in_project", "file_count": observed.get("file_count"),
                        "changed_files": observed["changed_files"][:100]}
        return {"state": "unknown", "changed_files": None}
    project = engine.store.get_project(task.project_id)
    if project is None:
        return {"state": "unknown", "changed_files": None}
    engine.require_project(Path(project.canonical_path), expected_project_id=task.project_id)
    _, manifest, digest = engine._verify_project_delivery(project, task.task_id, recorded=Path(task.deliverable_path))
    if digest != engine.store.recorded_delivery_digest(task.project_id, task.task_id):
        return {"state": "unknown", "changed_files": None}
    applied = any(digest in applied_delivery_digests(event["payload"]) for event in engine.store.list_events(
        project_id=task.project_id, task_id=task.task_id, event_type="deliverable.applied", limit=500,
    ))
    discarded = engine.store.delivery_discarded(task.project_id, task.task_id, digest)
    proof = engine._delivery_proof(task.project_id, task.task_id, digest)
    files = manifest["files"]
    return {
        "state": "applied" if applied else "discarded" if discarded else "pending",
        "changed_files": [item["path"] for item in files[:100]], "file_count": len(files),
        "checks": proof["check_outcomes"], "claims": [
            {key: claim[key] for key in ("kind", "claimed", "status")} for claim in proof["claims"]
        ],
    }


def _run_receipt(engine: OksokoEngine, task: TaskRecord) -> list[dict[str, Any]]:
    from oksoko.mcp_attribution import task_evidence

    rows = []
    for item in (task, *engine.store.list_child_tasks(task.task_id, project_id=task.project_id)):
        evidence = task_evidence(engine.store, item)
        delivery = _quota_result(_delivery_receipt, engine, item)
        if isinstance(delivery, dict) and delivery.get("state") != "not_applicable":
            issue = next((attempt["error_message"] for attempt in reversed(evidence["attempts"])
                          if attempt["error_message"]), None)
            if issue:
                delivery.update(error_message=issue)
        rows.append({**evidence, "delivery": delivery, "access_scope": engine.describe_task_access(item)})
    return rows


def _delivery_lines(receipt: object, shown_reason: str | None = None) -> str:
    if not isinstance(receipt, list):
        return ""
    lines = []
    for row in receipt:
        delivery = row["delivery"]
        state = delivery.get("state", "unknown")
        if state == "not_applicable":
            continue
        files = delivery.get("changed_files") or []
        names = ", ".join(ascii(name) for name in files[:5])
        checks = delivery.get("checks", {})
        reason = delivery.get("error_message")
        lines.append(f"Delivery {row['task_id']}: {state}, tests {checks.get('test', 'unknown')}"
                     + (f", {delivery['file_count']} files ({names})" if files else "")
                     + (f"\n{reason}" if reason and reason != shown_reason else ""))
    return "".join(f"\n{line}" for line in lines)


def _effort_text(row: dict[str, str | None]) -> str:
    selected = row["planned"] or row["requested"] or "provider default"
    reported = f" (reported {row['reported']})" if row["reported"] not in (None, selected) else ""
    return f"{row['role']} {row['provider']}={selected}{reported}"


def _run_council_command(engine: OksokoEngine, project_path: Path, args: argparse.Namespace) -> int:
    council = Council(engine, project_path, language=_council_language())
    if args.action == "run":
        data = council.run(
            args.brief, members=[n.strip() for n in args.members.split(",")] if args.members is not None else None,
            chair=args.chair, auditor=args.auditor, fix=args.fix, timeout=args.timeout, rounds=args.rounds,
            on_start=None if args.json else lambda id: print(_council_text("started", id=id), file=sys.stderr, flush=True),
        )
    elif args.action == "retry":
        data = council.retry(args.id, retry_held=args.retry_held, retry_part=args.part, resume_chair=args.resume_chair)
    elif args.action == "resolve":
        data = council.resolve(args.id, args.finding_id, args.resolution_action,
                               target=args.target, rationale=args.rationale)
    elif args.action == "clarify":
        data = council.clarify(args.id, args.finding_id)
    elif args.action == "split":
        data = council.split(args.id, args.finding_id, args.spans, rationale=args.rationale)
    else:
        data = council.read(args.id, show=args.action == "show")

    from oksoko.quota_reporting import council_history

    data["outcome"] = outcome = council_outcome(data)
    if data.get("project_id") == council.project.project_id:
        data["quota_history"] = _quota_result(council_history, engine.store, data)

    def display(summary):
        def display_member(label, member):
            selection = " ".join(
                f"{key}(requested={values['requested'] or '—'}, sent={values['sent'] or '—'}, "
                f"verified={values['verified']})"
                for key in ("model", "effort") for values in (member[key],)
            )
            code = f" [{member['code']}]" if member.get("code") else ""
            print(label, member["provider"], member["status"] + code,
                  f"({member['agent']}, {member['effective_quota_pool']})", selection)
            if review := member.get("source_review"):
                older = " (older evidence)" if review.get("observed_read") and "evidence_version" not in review else ""
                for source, state in review["sources"].items():
                    print(f"  Source {source}: {state}{older}")

        print(_council_text("started", id=summary["id"]), summary["status"], f"({summary['phase']})")
        if continuation := summary.get("chair_continuation"):
            print("Chair continuation:", continuation)
        if args.action == "resolve":
            resolution = summary["operator_resolutions"][-1]
            print("Finding", resolution["id"], resolution["disposition"], f"(complete={outcome['complete']})")
        elif args.action == "split":
            item = summary["finding_tracking"][args.finding_id]
            print("Finding", args.finding_id, "split into", ", ".join(item["children"]),
                  f"(complete={outcome['complete']})")
        elif args.action == "clarify":
            record = summary["clarifications"][args.finding_id]
            print("Clarification", args.finding_id, record["status"], record["provider"], record.get("task_id") or "—")
        for finding_id, record in summary.get("clarifications", {}).items():
            if args.action != "clarify":
                print("Clarification", finding_id, record.get("status"), record.get("provider"))
        if not outcome["complete"]:
            print("INCOMPLETE", " ".join(f"{key}={value}" for key, value in outcome.items()
                                         if key.endswith("_complete")))
            for reason, ids in summary.get("missing_findings", {}).items():
                if ids:
                    print(reason, len(ids), ", ".join(ids[:10]))
        print(summary["directory"])
        print(f"Quota: oksoko quota history {summary['id']}")
        print(_council_text("roles"), " / ".join(summary[key] or "—" for key in ("chair", "writer", "auditor")))
        if summary.get("retry_status"):
            print("Retry", summary["retry_status"])
        if summary.get("synthesis_status") == "stale":
            print("Synthesis is stale. The saved review inputs have changed.")
        if summary.get("stop_code"):
            print("Stop code", summary["stop_code"])
        for role, member in summary.get("roles", {}).items():
            if member is not None:
                display_member(role.capitalize(), member)
        for number, members in summary.get("round_members", {}).items():
            for member in members:
                display_member(f"Round {number}", member)
        for item in summary["skipped"]:
            code = f" [{item['code']}]" if "code" in item else ""
            print(_council_text("skipped"), item["provider"] + code, item["reason"])
            if path := item.get("kept_checkout"):
                print(f"Kept checkout: {path}")
        if summary.get("reason"):
            print(summary["reason"])
        for item in summary["reviewers"]:
            print(_council_text("review"), item["provider"], item["task_id"])
        for item in (*summary.get("reports", []), *summary.get("second_round_reports", [])):
            print(f"\n{item['provider']}\n{item['report']}")
        for item in summary.get("clarification_reports", []):
            print(f"\nClarification {item['id']} ({item['provider']})")
            print("Saved clarification has changed." if item["stale"] else item["report"])
        for key in ("findings", "audit"):
            if key in summary:
                print(f"\n{_council_text(key)}\n{summary[key]}")
        for task_id in summary["deliverable_task_ids"]:
            print(shlex.join(["oksoko", "--project", str(project_path), "deliverables", "inspect", task_id]))

    _print_output(data, args.json, display)
    if ((args.action == "retry" and data["retry_status"] not in ("completed", "noop"))
            or (args.action == "run" and data["status"] == "stopped")
            or (args.action == "clarify" and data["clarifications"][args.finding_id]["status"] != "answered")):
        return 1
    return 3 if args.strict and not outcome["complete"] else 0


def _worker_report_command(args: argparse.Namespace, paths: OksokoPaths) -> int:
    managed = has_managed_worker_marker()
    env_task = os.environ.get("OKSOKO_TASK_ID")
    env_attempt = os.environ.get("OKSOKO_ATTEMPT_ID")
    task_id = args.task if args.task is not None else env_task
    attempt_id = args.attempt if args.attempt is not None else env_attempt
    project_id = os.environ.get("OKSOKO_MANAGED_PROJECT_ID") if managed else None
    session_id = os.environ.get("OKSOKO_MANAGED_SESSION_ID") if managed else None
    if managed and (args.list or not project_id or not session_id or not env_task or not env_attempt
                    or task_id != env_task or attempt_id != env_attempt):
        raise PolicyViolationError("Managed workers may only submit reports for their own attempt")
    if not task_id:
        raise ValueError("A report requires --task or OKSOKO_TASK_ID")
    if args.list:
        if any(value is not None for value in (args.attempt, args.kind, args.message)):
            raise ValueError("--list cannot be combined with --attempt, --kind, or --message")
    elif not attempt_id or args.kind is None or args.message is None:
        raise ValueError("Submitting a report requires an attempt ID, --kind, and --message")

    with runtime_guard(paths, create_base=False):
        store = StateStore(paths.db_file, create=False, read_only=args.list)
        project_path = args.project or Path.cwd()
        if managed and args.project is None:
            # A worker can be running in an isolated worktree or a project subdirectory.
            registered = store.get_project(project_id)
            if registered is None:
                raise StoreError("Managed worker project is not registered")
            project_path = Path(registered.canonical_path)
        project = store.get_project_by_path(project_path)
        if project is None or (managed and project.project_id != project_id):
            raise StoreError("Report requires the registered project for this task")
        if args.list:
            data = {"reports": store.list_worker_reports(project.project_id, task_id)}
        else:
            data = store.record_worker_report(project.project_id, task_id, attempt_id, args.kind, args.message,
                                              expected_session_id=session_id)
    _print_output(data, args.json)
    return 0


_TASK_ID = re.compile(r"tsk-[0-9a-f]{12}")
_OTHER_ID = re.compile(r"(?:tsk|ses|wrk|att|council|ext|rpt|warm)-.*|[0-9a-f]{32}")


def _run_task_status(engine: OksokoEngine, project_path: Path, args: argparse.Namespace) -> int:
    def failure(code: str, message: str) -> int:
        if args.json:
            _print_output({"task": None, "code": code, "error": message}, True)
        else:
            print(f"oksoko error: {message}", file=sys.stderr)
        return 1

    key, task_id = args.idempotency_key, args.task_id
    try:
        # With both arguments the ID is always a guard on the exact request key.
        if key is None and not _TASK_ID.fullmatch(task_id or ""):
            return failure("wrong_id_type", "Expected a task ID (tsk-...) or an idempotency key")
        if task_id is None:
            # A request key names its task also if the project directory is gone. The task ID finds it again then.
            project = engine.store.get_stranded_project(project_path, request_key=key)
            if project is None and _OTHER_ID.fullmatch(key):
                project = engine.store.get_stranded_project(project_path, key) or engine.require_project(project_path)
            named = engine.store.find_task_by_idempotency_key(project.project_id, key) if project is not None else None
            if named is not None:
                task_id = named.task_id
            elif _TASK_ID.fullmatch(key):
                task_id, key = key, None
            elif _OTHER_ID.fullmatch(key):
                # Preserve literal request keys that look like IDs. Do not reconcile unknown IDs.
                return failure("wrong_id_type", "Expected a task ID (tsk-...) or an idempotency key")
        data = engine.get_task_status(project_path, key, reconcile=args.reconcile, task_id=task_id)
    except (StoreError, OSError, RuntimeError, sqlite3.DatabaseError):
        return failure("task_unavailable", "Task or project unavailable, or request key does not match")
    if key is None and data["task"] is None:
        return failure("task_not_found", "Task not found in the requested project")
    if args.receipt and data["task"]:
        from oksoko.mcp_attribution import evidence_warnings

        record = engine.store.get_task(data["task"]["task_id"])
        data["receipt"] = _quota_result(_run_receipt, engine, record)
        if isinstance(data["receipt"], list) and (warnings := evidence_warnings(data["receipt"])):
            data["warnings"] = warnings
    _print_output(data, args.json)
    return 0


def _warn_global_only(data: dict[str, Any], as_json: bool) -> None:
    warning = ("Registered project directory identity has changed. Showing global information only. "
               "Verify and restore the original directory or register a reviewed copy at a separate path.")
    data.update(scope="global", warnings=[warning])
    if not as_json:
        print(f"oksoko warning: {warning}", file=sys.stderr)


def main(argv: list[str] | None = None, engine: OksokoEngine | None = None) -> int:
    # argparse accepts root options only before the command. Normalize the
    # global JSON switch so it works at any depth without duplicating it.
    argv = list(sys.argv[1:] if argv is None else argv)
    option_end = argv.index("--") if "--" in argv else len(argv)
    json_positions = [i for i, value in enumerate(argv[:option_end]) if value == "--json"]
    if json_positions:
        argv.pop(json_positions[-1])
        argv.insert(0, "--json")
    parser = build_parser(json_run_errors=bool(json_positions))
    args, extras = parser.parse_known_args(argv)
    json_run = args.command in ("run", "council", "campaign", "forget", "preferences", *workflow_cli.COMMANDS) and args.json
    if extras:
        parser.json_failure = json_run
        parser.error("unrecognized arguments: " + " ".join(extras))
    if args.command == "handover" and not (args.plan or args.to):
        parser.error("handover requires --to or --plan")
    if args.command == "acp-serve" and args.project is None:
        parser.error("acp-serve requires --project")
    if args.command == "claude-statusline":
        stdout = sys.stdout.buffer
        # Avoid a second flush at interpreter shutdown if a downstream pipe closes.
        return write_statusline(args.profile, args.passthrough, sys.stdin.buffer, getattr(stdout, "raw", stdout))
    try:
        if args.command == "report":
            return _worker_report_command(args, engine.paths if engine is not None else resolve_paths())
        if has_managed_worker_marker():
            raise PolicyViolationError("Managed workers cannot invoke Oksoko control operations")
        if args.command == "campaign":
            from oksoko.campaign_cli import run_campaign_command

            paths = engine.paths if engine is not None else resolve_paths()
            config = engine.config if engine is not None else None
            _print_output(run_campaign_command(args, paths, config), args.json)
            return 0
        if args.command == "verify-readonly":
            from oksoko.verify_readonly import check_auditor_tempdir_capability, run_readonly_verification

            paths = engine.paths if engine is not None else resolve_paths()
            if args.check_tempdir:
                probe = check_auditor_tempdir_capability(
                    cwd=args.path,
                    logs_dir=paths.logs_dir,
                    allow_network=args.allow_network,
                    timeout_seconds=min(args.timeout, 60.0),
                    provider=args.provider,
                )
                if args.json:
                    print(json.dumps(probe, indent=2, ensure_ascii=False))
                else:
                    print(f"direct_tempdir_tests={probe['direct_tempdir_tests']} isolation={probe['isolation_mode']} tmp_parent_mode={probe['tmp_parent_mode']}")
                    print(probe["detail"])
                    if "provider_policy" in probe:
                        pp = probe["provider_policy"]
                        print(f"provider={pp['provider']} policy={pp['direct_tempdir_tests']} recommended={pp['recommended_mechanism']}")
                return 0 if probe["ok"] else 1
            cmd_argv = list(args.verify_argv or [])
            if cmd_argv and cmd_argv[0] == "--":
                cmd_argv = cmd_argv[1:]
            if not cmd_argv:
                parser.error("verify-readonly requires --check-tempdir or a command after '--'")
            env_overrides = {"PYTHONPATH": args.pythonpath} if args.pythonpath else None
            receipt = run_readonly_verification(
                repo_path=args.path,
                argv=cmd_argv,
                logs_dir=paths.logs_dir,
                timeout_seconds=args.timeout,
                allow_network=args.allow_network,
                receipt_path=args.receipt,
                env_overrides=env_overrides,
            )
            if args.json:
                print(json.dumps(receipt, indent=2, ensure_ascii=False))
            else:
                print(
                    f"verify-readonly ok={receipt['ok']} exit={receipt['exit_code']} "
                    f"isolation={receipt['isolation_mode']} integrity={receipt['source_integrity_ok']} "
                    f"receipt_sha256={receipt['receipt_sha256']}"
                )
            if not receipt["source_integrity_ok"]:
                return 2
            return 0 if receipt["ok"] else (receipt["exit_code"] or 1)
        if args.command == "try":
            from oksoko.demo import DEMO_NOTICE, DemoError, demo_error, run_demo

            def progress(event: dict[str, Any]) -> None:
                print(f"[Simulated] {event['message']}", flush=True)

            if not args.json:
                print(DEMO_NOTICE, flush=True)
            try:
                result = run_demo(apply=args.apply, on_progress=None if args.json else progress)
            except DemoError:
                payload = demo_error()
                if args.json:
                    print(json.dumps(payload))
                else:
                    print(payload["error"], file=sys.stderr)
                return 1
            if args.json:
                print(json.dumps(result))
            else:
                print(f"[Simulated] Manifest SHA-256 {result['deliverable']['manifest_sha256']}")
            return 0
        if args.command == "web" and args.web_action == "pair":
            from oksoko.web import mint_running_panel_pair_code

            paths = engine.paths if engine is not None else resolve_paths()
            if is_managed_worker_readonly(paths.db_file):
                raise PolicyViolationError("Managed workers cannot invoke Oksoko control operations")
            result = mint_running_panel_pair_code(args.port, state_dir=paths.state_dir)
            print(json.dumps(result) if args.json else result["code"])
            return 0
        if args.command == "web" and args.web_action == "open":
            from oksoko.config import explicit_path_env as has_explicit_state_env
            from oksoko.web import open_running_panel, pinned_panel_state_env

            if engine is None and not has_explicit_state_env(os.environ):
                if pinned := pinned_panel_state_env(args.port):
                    os.environ.update(pinned)
            paths = engine.paths if engine is not None else resolve_paths()
            if is_managed_worker_readonly(paths.db_file):
                raise PolicyViolationError("Managed workers cannot invoke Oksoko control operations")
            if open_running_panel(args.port, start_panel=_panel_task_starter(args.port),
                                  fallback_on_timeout=sys.platform == "darwin" or sys.platform.startswith("linux"),
                                  state_dir=paths.state_dir):
                return 0
            args.open, args.pair, args.web_action = True, False, None  # Serve one here instead.
        if args.command == "update":
            from oksoko.updates import apply_update, get_update_status

            paths = engine.paths if engine is not None else resolve_paths()
            if args.update_action == "check":
                from oksoko.update_install import apply_blocker

                data = get_update_status(paths, refresh=args.refresh)
                blocked = not data["apply_supported"] and not has_managed_worker_marker()
                _print_output({**data, "apply_blocker": apply_blocker() if blocked else None}, args.json,
                              _print_update_status)
            else:
                _print_output(apply_update(paths, args.version, confirm=args.confirm), args.json, _print_update_applied)
            return 0
        submits_job = args.command == "run" or (args.command == "work" and args.action == "submit")
        if engine is None and submits_job and not args.json and sys.stdin.isatty() and sys.stderr.isatty():
            from oksoko.interactive_update import offer_job_update

            paths = resolve_paths()
            if not is_managed_worker_readonly(paths.db_file):
                result = offer_job_update(
                    paths, sys.argv[1:] if argv is None else argv,
                    lambda version: main(["update", "apply", version, "--confirm"]),
                    apply_reports_integrations=True,
                )
                if result is not None:
                    return result
        if args.command == "adapters":
            _validate_adapter_arguments(args)
        if args.command == "setup":
            paths = engine.paths if engine is not None else resolve_paths()
            if is_managed_worker_readonly(paths.db_file, no_state_writes=args.setup_action == "check"):
                raise PolicyViolationError("Managed workers cannot invoke Oksoko control operations")
            if args.setup_action == "check":
                _print_output(_setup_check(), args.json, _print_setup_check)
                return 0
            from oksoko.onboarding import OnboardingError, OnboardingService
            from oksoko.panel_i18n import translate

            verifier = OnboardingService(engine or OksokoEngine(paths=paths), None)
            try:
                report = verifier.verify({
                    "providers": args.profiles,
                    "request_id": args.request_id if args.request_id is not None else uuid4().hex,
                })
            except OnboardingError as exc:
                print(f"oksoko error: {translate('en', str(exc))}", file=sys.stderr)
                return 1
            _print_output(report, args.json, _print_setup_verification)
            return int(not all(profile["admitted"] for profile in report["providers"]))
        project = args.project or Path.cwd()
        try:
            # Non-strict resolution suppresses symlink loops on Python 3.13+.
            project_path = project.resolve(strict=args.command == "rebind")
        except (FileNotFoundError, NotADirectoryError):
            # Rebind reports missing targets itself.
            project_path = project.absolute()
        except (RuntimeError, OSError) as exc:
            if args.command not in ("cancel", "task-status"):
                raise ValueError("Cannot resolve project path. Check for a symlink loop.") from exc
            project_path = project.absolute()
        if args.command == "acp-serve":
            from oksoko.acp_bridge import OksokoACPBridge

            paths = engine.paths if engine is not None else resolve_paths()
            if is_managed_worker_readonly(paths.db_file):
                raise PolicyViolationError("Managed workers cannot invoke Oksoko control operations")
            owner = (load_external_owner_fingerprint(args.owner_key_file, project_path)
                     if args.owner_key_file is not None else None)
            eng = engine or OksokoEngine(paths=paths, require_existing=True, state_client="ACP")
            eng.require_control_context()
            OksokoACPBridge(
                eng, bound_project_path=project_path, worker_profile=args.worker, owner_fingerprint=owner,
            ).serve_stdio()
            return 0
        if args.command == "tui":
            from oksoko.tui import run_tui

            return run_tui(
                project_path, engine=engine, once=args.once, as_json=args.json, job_id=args.job, task_id=args.task,
            )
        if args.command == "guardian":
            eng = engine or OksokoEngine(immutable=True)
            report = eng.guardian_check(project_path)
            _print_output(report, args.json, _print_guardian)
            return int(report["status"] == "disabled")
        if args.command == "restore-backups":
            if args.remove and not args.confirm:
                raise ValueError("Removing restore backups requires --confirm")
            from oksoko.git_utils import restore_backups

            def pending_ids() -> set[str] | None:
                if engine is not None:
                    return engine.store.pending_restore_ids()
                db_path = resolve_paths().db_file
                if not os.path.lexists(db_path):
                    return None
                return StateStore(db_path, read_only=True).pending_restore_ids()

            backups = restore_backups(args.root, remove=args.remove, pending_ids=pending_ids)
            _print_output({"backups": [{"name": name, "size_bytes": size}
                                        for name, size in backups.items()]}, args.json)
            return 0
        if args.command == "route":
            def explain(reader: OksokoEngine) -> dict[str, Any]:
                return reader.explain_route(
                    project_path, mode=Mode(args.mode), scope=PermissionScope(args.scope), routing_policy=args.policy,
                    model=args.model, effort=args.effort, prompt=args.prompt, probe=bool(getattr(args, "probe", False)),
                    read_limit=getattr(args, "read_limit", None),
                )

            if engine is not None:
                report = explain(engine)
            else:
                paths = resolve_paths()
                try:
                    with StateStore.checkpointed_read(paths.db_file, client="Route explanation"):
                        reader = OksokoEngine(paths=paths, immutable=True)
                        reader._register_auth_profiles(
                            reader.config.auth_profiles, read_only=True,
                            registration_ids=reader.config.auth_profile_registration_ids,
                        )
                        report = explain(reader)
                except CheckpointedReadBusyError:
                    report = explain(OksokoEngine(paths=paths, read_only=True))
            _print_output(report, args.json, _print_route_explanation)
            return 0
        external_owner_fingerprint = None
        if args.command in ("paths", "integrate"):
            if engine is not None:
                engine.require_control_context()
            elif is_managed_worker_readonly(resolve_paths().db_file):
                raise PolicyViolationError("Managed workers cannot invoke Oksoko control operations")
            if args.command == "paths":
                _print_output({"paths": (engine.paths if engine is not None else resolve_paths()).describe()}, args.json)
                return 0
            if args.skip_blocked and not args.apply:
                raise ValueError("--skip-blocked requires --apply")
            if args.audit or args.apply or args.rollback:
                from oksoko import client_integrations
                integ_paths = engine.paths if engine is not None else resolve_paths()
                if args.rollback:
                    data = client_integrations.rollback_integration_updates(
                        integ_paths, args.rollback, confirm=args.confirm,
                    )
                elif args.apply:
                    data = client_integrations.apply_integration_updates(
                        integ_paths, profiles=args.profiles, mode=args.mode,
                        owner_key_file=args.external_owner_key_file, confirm=args.confirm,
                        skip_blocked=args.skip_blocked,
                    )
                else:
                    data = client_integrations.audit_client_integrations(integ_paths)
                _print_output(data, args.json)
                if args.apply and args.confirm and (data["blocked"] or not data["profiles"]):
                    return 1
                return 0
            flags = _external_mcp_arguments(args)
            _print_output(render_integration_dry_run(
                project_path=str(project_path), external_args=flags, multi_project=args.multi_project,
            ), args.json)
            return 0
        if args.command == "bot":
            bot_paths = engine.paths if engine is not None else resolve_paths()
            if os.environ.get("OKSOKO_MANAGED_ROLE") or is_managed_worker_readonly(bot_paths.db_file):
                raise PolicyViolationError("Managed workers cannot invoke Oksoko control operations")
            from oksoko import telegram_bot

            try:
                if args.action == "member":
                    if args.member_action == "list":
                        config = telegram_bot.load_config(bot_paths)
                        report = [{"user_id": user_id} for user_id in config.allowed_user_ids]
                        _print_output({"members": report}, args.json, lambda data: [
                            print(member["user_id"]) for member in data["members"]
                        ])
                        return 0
                    target = int(args.slot_id)
                    with telegram_bot._telegram_lock(bot_paths, name="telegram-config.lock"):
                        config = telegram_bot.load_config(bot_paths)
                        remaining = tuple(uid for uid in config.allowed_user_ids if uid != target)
                        if len(remaining) == len(config.allowed_user_ids):
                            raise ValueError("Telegram member was not found")
                        telegram_bot.save_config(bot_paths, replace(config, allowed_user_id=remaining[0] if remaining else None,
                                                                      additional_user_ids=remaining[1:]))
                    _print_output({"ok": True}, args.json)
                    return 0
                if args.action == "miniapp":
                    with telegram_bot._telegram_lock(bot_paths, name="telegram-config.lock"):
                        config = telegram_bot.load_config(bot_paths)
                        value = args.value
                        if args.field == "port":
                            port = None if value.lower() == "off" else int(value)
                            if port is not None and not 1 <= port <= 65535:
                                raise ValueError("Mini App port must be from 1 to 65535 or 'off'")
                            config = replace(config, miniapp_port=port)
                        else:
                            config = replace(config, miniapp_url=None if value.lower() == "off" else value)
                            if config.miniapp_url is not None:
                                from oksoko.telegram_miniapp import validate_miniapp_url
                                validate_miniapp_url(config.miniapp_url)
                        telegram_bot.save_config(bot_paths, config)
                    _print_output({"field": args.field, "value": getattr(config, "miniapp_" + args.field)}, args.json)
                    return 0
                if args.action == "setup":
                    return telegram_bot.setup(bot_paths)
                if args.action == "run":
                    return telegram_bot.run(bot_paths)
                report = telegram_bot.status(bot_paths)
                _print_output(report, args.json, lambda d: print(
                    f"{'Bot çalışıyor' if d['running'] else 'Bot çalışmıyor'}, "
                    f"kullanıcı: {int(d.get('configured', False)) + len(d.get('additional_user_ids', []))}, "
                    f"Mini App: {'açık' if d.get('miniapp_port') else 'kapalı'}"
                    + (f", PID: {d['pid']}" if d.get("pid") else "")
                ))
                return 0
            except telegram_bot.BotError as exc:
                print(f"oksoko error: {redact_secrets(str(exc))}", file=sys.stderr)
                return 1
        mcp_paths = None
        if args.command == "mcp-serve":
            if MCP_ROOTS_ENV in os.environ and get_platform().os_family == "macos":
                mcp_paths = engine.paths if engine is not None else resolve_paths()
                roots = (mcp_paths.config_dir, mcp_paths.data_dir, mcp_paths.state_dir)
                if mcp_roots_fingerprint(roots) != os.environ[MCP_ROOTS_ENV]:
                    raise ValueError("MCP application roots do not match the registered installation")
            if args.allow_workspace_write and not args.allow_write:
                raise PolicyViolationError("--allow-workspace-write requires --allow-write")
            if args.read_only and args.allow_write:
                raise ValueError("Cannot combine --read-only with --allow-write")
            external_args = _external_mcp_arguments(args)
            if external_args and args.read_only:
                raise ValueError("External MCP options cannot be combined with --read-only")
            if external_args and args.allow_write:
                raise ValueError("External MCP options require disabled legacy MCP write tools")
            if args.external_owner_key_file is not None:
                paths = mcp_paths or (engine.paths if engine is not None else resolve_paths())
                if is_managed_worker_readonly(paths.db_file):
                    raise PolicyViolationError("Managed workers cannot reserve external jobs")
                external_owner_fingerprint = load_external_owner_fingerprint(
                    args.external_owner_key_file, None if args.multi_project else project_path,
                )
        if args.command == "forget" and not args.confirm:
            raise PolicyViolationError("Forgetting a project requires explicit confirmation (--confirm).")
        read_only_observability = (
            args.command == "trace"
            or (args.command == "preferences" and args.action == "show")
            or (args.command == "quota" and args.action == "history")
            or (args.command == "council" and args.action in ("show", "status"))
            or (args.command == "deliverables" and args.action == "preview")
            or (args.command == "agents" and args.action == "fleet-preview")
            or (args.command == "handover" and args.plan)
            or (args.command == "rebind" and not args.confirm)
            or (args.command == "rerun" and not args.confirm)
            or (args.command == "logs" and (
                args.logs_action == "export" or (args.logs_action == "prune" and not args.confirm)
            ))
        )
        mcp_read_only = (args.command == "mcp-serve" and not args.allow_write and external_owner_fingerprint is None)
        eng = engine or OksokoEngine(
            require_existing=args.command == "mcp-serve",
            read_only=read_only_observability or mcp_read_only,
            allow_missing_db=(mcp_read_only and bool(args.multi_project)),
            **({"paths": mcp_paths} if mcp_paths is not None else {}),
        )
        eng.require_control_context()
        if args.command in workflow_cli.COMMANDS:
            data, status = workflow_cli.command(eng, project_path, args)
            _print_output(data, args.json)
            return status
        if args.command == "verdict":
            data = eng.record_routing_verdict(project_path, args.task_id, args.result == "pass")
            _print_output(data, args.json)
            return 0
        if args.command == "preferences":
            _print_output(preferences.command(eng, project_path, args), args.json)
            return 0
        if args.command == "council":
            return _run_council_command(eng, project_path, args)
        if args.command == "rebind":
            data = eng.rebind_project((args.project or Path.cwd()).expanduser().absolute(), confirm=args.confirm)
            _print_output(data, args.json)
            return 0
        if args.command == "artifacts":
            if args.artifact_action == "add":
                data = eng.register_artifact(project_path, args.path)
            elif args.artifact_action == "list":
                data = {"artifacts": eng.list_artifacts(project_path)}
            else:
                if not eng.remove_artifact(project_path, args.artifact_id):
                    raise ValueError("Artifact not found in this project")
                data = {"removed": args.artifact_id}
            _print_output(data, args.json)
            return 0
        if args.command == "connectors":
            _print_output({"connectors": eng.list_connectors(project_path)}, args.json)
            return 0
        if args.command == "memory":
            if args.memory_action == "search":
                _print_output({"results": eng.search_memory(args.query, project_path=project_path)}, args.json)
                return 0
            if args.memory_action == "history":
                _print_output({"entries": eng.decision_history(project_path=project_path, entry_id=args.entry_id)}, args.json)
                return 0
            if args.memory_action == "supersede":
                result = eng.supersede_memory_decision(
                    args.old_entry_id, args.new_entry_id, args.rationale, project_path=project_path,
                    expected_old_version=args.expected_old_version, expected_new_version=args.expected_new_version,
                )
                _print_output(result, args.json)
                return 0
            if args.memory_action == "reject":
                result = eng.reject_memory_decision(
                    args.entry_id, args.rationale, project_path=project_path,
                    expected_version=args.expected_version,
                )
                _print_output(result, args.json)
                return 0
            if args.memory_action == "conflicts":
                _print_output({"conflicts": eng.list_memory_conflicts(project_path=project_path, status=args.status)},
                              args.json)
                return 0
            if args.memory_action == "resolve":
                result = eng.resolve_memory_conflict(args.conflict_id, args.action, project_path=project_path)
                _print_output(result, args.json)
                return 0
            scope = project_path if args.layer in ("workspace", "operational") or args.project is not None else None
            if args.memory_action == "set":
                entry = eng.set_memory(args.layer, args.entry_id, args.value, project_path=scope,
                                       expected_version=args.expected_version)
                _print_output({"id": entry["id"], "version": entry["version"]}, args.json)
            elif args.memory_action == "delete":
                eng.delete_memory(args.layer, args.entry_id, project_path=scope, confirm=args.confirm)
                _print_output({"deleted": args.entry_id}, args.json)
            elif args.memory_action == "export":
                _print_output({"entries": eng.export_memory(args.layer, project_path=scope)}, args.json)
            elif args.memory_action == "view" and args.entry_id is not None:
                entry = eng.get_memory(args.layer, args.entry_id, project_path=scope)
                _print_output(redact_memory_entries([entry])[0], args.json)
            else:
                _print_output({"entries": redact_memory_entries(eng.list_memory(args.layer, project_path=scope))}, args.json)
            return 0
        if args.command == "web":
            from oksoko.web import serve_panel

            return serve_panel(eng, args.port, open_browser=args.open, remote_origin=args.remote_origin, pair=args.pair)
        if args.command == "auth":
            from oksoko.auth_broker import run_signin_command
            from oksoko.panel_i18n import translate

            if args.signin_action == "start":
                print(json.dumps({"state": "panel_required", "message":
                                  " ".join(translate(lang, "signin.panel_required") for lang in ("tr", "en"))}))
                return 0
            result = run_signin_command(
                eng, args.signin_action, provider=getattr(args, "provider", None),
                profile=getattr(args, "profile", None), flow_id=getattr(args, "flow_id", None),
            )
            # Device challenges belong in the paired panel.
            result = {**result, "url": None, "code": None}
            print(json.dumps(result, indent=2, sort_keys=True))
            return 0
        if args.command == "work":
            return _run_work_command(eng, args)

        if args.command == "doctor":
            try:
                eng.store.get_project_by_path(project_path)
            except ProjectDirectoryChangedError:
                data = eng.doctor(reconcile=False)
                _warn_global_only(data, args.json)
            else:
                data = eng.doctor()
            _print_output(
                data,
                args.json,
                lambda d: _print_doctor(d),
            )
            return 0

        if args.command == "agents":
            action = args.action
            if args.revoke and action != "billing-ack":
                raise ValueError("--revoke requires agents billing-ack")
            if action == "profile-create-clean":
                from oksoko.auth_flow import create_clean_profile

                if not args.confirm or args.provider is not None or args.config_root is not None:
                    raise ValueError("agents profile-create-clean requires PROVIDER and --confirm")
                _print_output(create_clean_profile(eng, args.target, name=args.name, label=args.label), args.json)
                return 0
            if args.name is not None:
                raise ValueError("--name requires agents profile-create-clean")
            if args.confirm and action not in ("billing-ack", "profile-add", "profile-remove"):
                raise ValueError("--confirm requires agents billing-ack, profile-add, profile-remove, or profile-create-clean")
            if action != "profile-add" and any(
                value is not None for value in (args.provider, args.config_root, args.label)
            ):
                raise ValueError("--provider, --config-root, and --label require agents profile-add")
            if args.probe and action != "fleet-preview":
                raise ValueError("--probe requires agents fleet-preview")
            if args.member is not None and action != "fleet-save":
                raise ValueError("--member requires agents fleet-save")
            if action == "fleet-list":
                if args.target is not None:
                    raise ValueError("agents fleet-list takes no fleet name")
                _print_output({"fleets": eng.list_fleets()}, args.json)
                return 0
            if action in ("fleet-save", "fleet-preview", "fleet-remove"):
                if args.target is None:
                    raise ValueError(f"agents {action} requires a fleet name")
                if action == "fleet-save":
                    eng.save_fleet(args.target, args.member or [])
                    data = {"fleet": args.target, "members": args.member}
                elif action == "fleet-preview":
                    data = eng.preview_fleet_eligibility(project_path, args.target, probe=args.probe)
                else:
                    eng.remove_fleet(args.target)
                    data = {"removed": args.target}
                _print_output(data, args.json)
                return 0
            if action == "profile-list":
                _print_output({"auth_profiles": eng.list_auth_profiles()}, args.json, _print_auth_profiles)
                return 0
            if action == "doctor":
                data = eng.doctor()
                _print_output(data, args.json, lambda d: _print_doctor(d))
                return 0
            if action == "list":
                adapters = []
                for name in eng.registry.names():
                    discovery = eng.registry.safe_discover(name)
                    info = discovery.to_dict()
                    if eng.registry.is_native_agy(name):
                        info["capabilities"] = eng._effective_capabilities(name).to_dict()
                    info["billing_ack"] = eng.billing_acknowledged(name, discovery)
                    info["enabled"] = eng.registry.is_enabled(name)
                    info["account_binding"] = _account_binding(eng, name)
                    adapters.append(info)
                _print_output({"adapters": adapters}, args.json, lambda d: _print_agents(d["adapters"]))
                return 0
            if not args.target:
                raise ValueError(f"`oksoko agents {action}` requires a target agent/profile name")
            if action == "profile-add":
                if args.provider is None or args.config_root is None:
                    raise ValueError("agents profile-add requires --provider and --config-root")
                data = eng.add_auth_profile(
                    args.target, provider=args.provider, config_root=args.config_root,
                    label=args.label or "", confirm=args.confirm,
                )
                _print_output(data, args.json)
                return 0
            if action == "profile-remove":
                _print_output(eng.remove_auth_profile(args.target, confirm=args.confirm), args.json)
                return 0
            if action == "billing-ack":
                _print_output(eng.acknowledge_billing(args.target, confirm=args.confirm, revoke=args.revoke), args.json)
                return 0
            if action == "inspect":
                data = eng.inspect_adapter(args.target)
                _print_output(data, args.json)
                return 0
            if action == "capabilities":
                if eng.registry.get(args.target) is None:
                    raise KeyError(f"Unknown agent/adapter: {args.target}")
                caps = eng._effective_capabilities(args.target).to_dict()
                _print_output({"agent": args.target, "capabilities": caps}, args.json)
                return 0
            if action == "enable":
                eng.enable_adapter(args.target)
                _print_output({"agent": args.target, "enabled": True}, args.json)
                return 0
            if action == "disable":
                eng.disable_adapter(args.target)
                _print_output({"agent": args.target, "enabled": False}, args.json)
                return 0

        if args.command == "adapters":
            if args.action == "register":
                result = eng.register_external_plugin(
                    args.target, executable=args.executable, confirm=args.confirm,
                    contract_version=(
                        ADAPTER_CONTRACT_VERSION if args.contract_version is None else args.contract_version
                    ),
                    declared_permissions=args.permission,
                )
                _print_output(result, args.json)
                return 0
            if args.action == "unregister":
                _print_output(eng.unregister_external_plugin(args.target, confirm=args.confirm), args.json)
                return 0
            if args.action == "list":
                plugins = eng.list_external_plugins(args.target)
                if args.target:
                    items = plugins or [eng.registry.describe_adapter(args.target)]
                else:
                    items = [eng.registry.describe_adapter(name) for name in eng.registry.names()] + plugins
                _print_output({"adapters": items}, args.json)
                return 0 if all(item.get("valid", True) for item in items) else 1
            if args.target:
                items = [eng.registry.validate_adapter(args.target)]
            else:
                items = eng.validate_adapters()
            _print_output({"adapters": items}, args.json)
            return 0 if all(i["valid"] for i in items) else 1

        if args.command == "quota":
            if args.action == "check-claude":
                if len(args.spec) > 1:
                    raise ValueError("Usage: oksoko quota check-claude [profile] [--json]")
                result = eng.check_claude_capacity(*args.spec)
                _print_output(result, args.json)
                return int(result["status"] != "accepted")
            if args.action == "history":
                from oksoko.quota_reporting import display_history, global_history, project_history

                if len(args.spec) > 1:
                    raise ValueError("Usage: oksoko quota history [TASK_ID|COUNCIL_ID]")
                run_id = args.spec[0] if args.spec else None
                try:
                    history = project_history(eng, project_path, run_id)
                except ProjectDirectoryChangedError:
                    history = global_history(eng.store, run_id)
                    _warn_global_only(history, args.json)
                _print_output(history, args.json, display_history)
                return 0
            if args.action == "reserve":
                reserves = _parse_reserves(args.spec)
                if not reserves:
                    raise ValueError("Provide at least one provider=percent reserve (e.g. claude=20)")
                proj = eng.update_project_config(project_path, quota_reserves=reserves)
                _print_output(
                    {"project_id": proj.project_id, "quota_reserves": proj.quota_reserves},
                    args.json,
                )
                return 0
            if args.action == "recover":
                if len(args.spec) != 1:
                    raise ValueError("Usage: oksoko quota recover <provider> --confirm")
                eng.store.get_project_by_path(project_path)
                data = eng.recover_quota(args.spec[0], confirmed=args.confirm, reason=args.reason)
                _print_output(data, args.json)
                return 0
            try:
                data = eng.quota_summary(project_path, include_probe_diagnostics=True)
            except ProjectDirectoryChangedError:
                data = eng.quota_summary(persist=False, include_probe_diagnostics=True)
                _warn_global_only(data, args.json)
            _add_stale_quota_readings(data["quotas"], eng.paths.state_dir)
            _print_output(data, args.json, lambda d: _print_quota(d))
            return 0

        if args.command == "forget":
            result = eng.forget_project(args.project_id_or_path, confirm=args.confirm,
                                        discard_deliverables=args.discard_deliverables,
                                        abandon_restore=args.abandon_restore)
            status = result["status"]
            if args.json:
                _print_output(result, True)
            elif status == "forgotten":
                print(f"Forgot project {result['project_id']}."
                      + (" Its interrupted restore was given up." if result.get("abandoned_restore") else ""))
                for item in result.get("discarded_deliverables", ()):
                    if item["manifest_sha256"] is None:
                        print(f"Set aside the unverified delivery for task {item['task_id']}.")
                if directory := result.get("kept_checkouts_dir"):
                    print(f"Checkouts remain in {directory}. Inspect each one before deleting it.")
            elif status == "blocked":
                print("Project removal blocked by " + ", ".join(result["blockers"]) + ".")
                for item in result.get("unresolved_deliverables", ()):
                    if item["manifest_sha256"] is None:
                        print(f"Task {item['task_id']} has a delivery without a verified digest. "
                              "Use --discard-deliverables to set it aside when forgetting the project.")
                if waiting := result.get("waiting_tasks"):
                    print("Cancel the listed tasks first" + _cancel_hint(result["canonical_path"], windows=os.name == "nt"))
                    print("Tasks: " + ", ".join(f"{task['task_id']} ({task['status']})" for task in waiting))
                for item in result.get("retained_checkouts", ()):
                    print(f"Task {item['task_id']} left a checkout without a delivery: {item['worktree_path']}")
            else:
                print("Project is not registered.")
            return int(status != "forgotten")
        if args.command == "init":
            allowed = [x.strip() for x in args.allow.split(",") if x.strip()] if args.allow else None
            proj = eng.init_project(
                project_path,
                allowed_providers=allowed,
                auto_failover=_parse_bool_flag(args.auto_failover) if args.auto_failover else None,
                auto_resume=_parse_bool_flag(args.auto_resume) if args.auto_resume else None,
                quota_reserves=_parse_reserves(args.reserve) if args.reserve else None,
                workspace_type=WorkspaceType(args.workspace_type) if args.workspace_type else None,
            )
            protected_source = eng.project_overlaps_installed_source(Path(proj.canonical_path))
            if protected_source and not args.json:
                print("Running Oksoko source is protected. Use a separate development checkout for writes.",
                      file=sys.stderr)
            data = {
                "installed_source_overlap": protected_source,
                "project_id": proj.project_id,
                "canonical_path": proj.canonical_path,
                "allowed_providers": proj.allowed_providers,
                "auto_failover": proj.auto_failover,
                "auto_resume": proj.auto_resume,
                "quota_reserves": proj.quota_reserves,
            }
            _print_output(
                data,
                args.json,
                lambda d: print(
                    f"Registered project {d['project_id']} ({d['canonical_path']})\n"
                    f"  allowed={','.join(d['allowed_providers'])} auto_failover={d['auto_failover']} "
                    f"auto_resume={d['auto_resume']} reserves={d['quota_reserves']}"
                ),
            )
            return 0

        if args.command == "config":
            if args.show:
                if args.global_routing_policy is not None or args.routing_policy is not None:
                    raise ValueError("Show and set routing policies separately")
                values = load_global_config(eng.paths).to_dict()
                try:
                    project = eng.store.get_project_by_path(project_path)
                except ProjectDirectoryChangedError:
                    project = None
                    _warn_global_only(values, args.json)
                values["global_routing_policy"] = values["routing_policy"]
                values["project_routing_policy"] = project.routing_policy if project else None
                values["allowed_providers_note"] = "Default for new projects only; existing projects keep their own allowlist."
                _print_output(values, args.json, lambda d: _print_global_config(d))
                return 0
            if args.hard_quota_threshold is not None:
                if any((args.allow, args.auto_failover, args.auto_resume, args.reserve, args.project_max_parallel_workers,
                        args.guardian, args.routing_policy, args.global_routing_policy, args.agy_model, args.route_named_accounts,
                        args.cross_account_failover, args.max_parallel_workers,
                        args.max_parallel_workers_per_pool, args.default_agents, args.provider_priority,
                        args.timeout, args.retries, args.proactive_warn, args.proactive_soft_stop,
                        args.proactive_handover)):
                    raise ValueError("Use --hard-quota-threshold separately from other settings")
                raw = args.hard_quota_threshold.strip().lower()
                if raw == "off":
                    threshold = None
                else:
                    try:
                        threshold = float(raw)
                    except ValueError:
                        raise ValueError("--hard-quota-threshold must be PCT from 0 to 100, or 'off'.") from None
                    if not math.isfinite(threshold) or not 0 <= threshold <= 100:
                        raise ValueError("--hard-quota-threshold must be PCT from 0 to 100, or 'off'.")
                update_global_config(
                    eng.paths,
                    lambda current: current.__class__.from_dict(
                        {**current.to_dict(), "hard_quota_threshold_pct": threshold}
                    ),
                )
                _print_output({"hard_quota_threshold_pct": threshold}, args.json)
                return 0
            global_values = {
                "routing_policy": args.global_routing_policy.value if args.global_routing_policy else None,
                "allowed_providers": args.default_agents,
                "provider_priority": args.provider_priority,
                "default_timeout_seconds": args.timeout,
                "max_retries": args.retries,
                "proactive_warn_pct": args.proactive_warn,
                "proactive_soft_stop_pct": args.proactive_soft_stop,
                "proactive_handover_pct": args.proactive_handover,
            }
            selected_global = {key: value for key, value in global_values.items() if value is not None}
            if selected_global:
                if any(value is not None for value in (
                        args.allow, args.auto_failover, args.auto_resume, args.reserve, args.project_max_parallel_workers,
                        args.guardian, args.routing_policy, args.agy_model, args.route_named_accounts,
                        args.cross_account_failover, args.max_parallel_workers,
                        args.max_parallel_workers_per_pool, args.hard_quota_threshold)):
                    raise ValueError("Set global policy fields separately from project settings")
                updated_values = dict(selected_global)
                for field_name in ("allowed_providers", "provider_priority"):
                    if field_name in updated_values:
                        updated_values[field_name] = [part.strip() for part in updated_values[field_name].split(",")
                                                      if part.strip()]
                saved = update_global_config(eng.paths, lambda current: current.__class__.from_dict(
                    {**current.to_dict(), **updated_values}))
                eng.refresh_config()
                _print_output({key: getattr(saved, key) for key in selected_global}, args.json)
                return 0
            worker_limits = {
                name: value for name in ("max_parallel_workers", "max_parallel_workers_per_pool")
                if (value := getattr(args, name)) is not None
            }
            project_settings = (
                args.allow, args.auto_failover, args.auto_resume, args.reserve, args.project_max_parallel_workers,
                args.guardian, args.routing_policy,
            )
            if worker_limits:
                if any((*project_settings, args.agy_model, args.route_named_accounts,
                         args.cross_account_failover)):
                    raise ValueError("Set global worker limits separately from other settings")
                _print_output(set_worker_limits(eng.paths, **worker_limits), args.json)
                for name, value in worker_limits.items():
                    setattr(eng.config, name, value)
                return 0
            if args.agy_model is not None:
                if any((*project_settings, args.route_named_accounts, args.cross_account_failover)):
                    raise ValueError("Use --agy-model separately from other settings")
                set_agy_model(eng.paths, args.agy_model)
                eng.config.agy_model = args.agy_model
                _print_output({"agy_model": args.agy_model}, args.json)
                return 0
            if args.route_named_accounts is not None:
                if any((*project_settings, args.cross_account_failover)):
                    raise ValueError("Use --route-named-accounts separately from other settings")
                enabled = _parse_bool_flag(args.route_named_accounts)
                set_route_named_accounts(eng.paths, enabled)
                eng.config.route_named_accounts = enabled
                _print_output({"route_named_accounts": enabled}, args.json)
                return 0
            if args.cross_account_failover is not None:
                if any(project_settings):
                    raise ValueError("Use --cross-account-failover separately from project settings")
                enabled = _parse_bool_flag(args.cross_account_failover)
                set_cross_account_failover(eng.paths, enabled)
                eng.config.cross_account_failover = enabled
                _print_output({"cross_account_failover": enabled}, args.json)
                return 0
            allowed = [x.strip() for x in args.allow.split(",") if x.strip()] if args.allow else None
            project_cap = args.project_max_parallel_workers
            if project_cap is not None and project_cap != "default":
                project_cap = int(project_cap)
            proj = eng.update_project_config(
                project_path,
                allowed_providers=allowed,
                auto_failover=_parse_bool_flag(args.auto_failover) if args.auto_failover else None,
                auto_resume=_parse_bool_flag(args.auto_resume) if args.auto_resume else None,
                quota_reserves=_parse_reserves(args.reserve) if args.reserve else None,
                max_parallel_workers=project_cap,
                guardian_enabled=_parse_bool_flag(args.guardian) if args.guardian else None,
                routing_policy=args.routing_policy,
            )
            data = {
                "project_id": proj.project_id,
                "allowed_providers": proj.allowed_providers,
                "auto_failover": proj.auto_failover,
                "auto_resume": proj.auto_resume,
                "quota_reserves": proj.quota_reserves,
                "max_parallel_workers": proj.max_parallel_workers,
                "guardian_enabled": proj.guardian_enabled,
                "routing_policy": proj.routing_policy,
            }
            _print_output(data, args.json)
            return 0

        if args.command == "status":
            data = eng.get_status(project_path, include_kept_checkouts=True)
            _print_output(data, args.json, lambda d: _print_status(d))
            return 0

        if args.command == "task-status":
            # As for cancel, a link that now stands at the registered path must not hide the task.
            return _run_task_status(eng, project.absolute(), args)

        if args.command == "run":
            if args.result_envelope and args.idempotency_key:
                # The bot recovers jobs through this lookup, so a job it cannot look up must not start.
                try:
                    eng.get_task_status(project_path, args.idempotency_key)
                except StoreError as exc:
                    print(f"oksoko error: {redact_secrets(str(exc))}", file=sys.stderr)
                    print(json.dumps({"status": "failed", "code": "not_admitted",
                                      "error": safe_error_detail(None, redact_secrets(str(exc))) or ""}))
                    return 1
            subtasks: list[SubtaskSpec] = []
            if args.delegate_agent and len(args.delegate or []) != 1:
                raise ValueError("--delegate-agent requires exactly one --delegate subtask")
            if args.account_binding is not None:
                if bool(args.agent) == bool(args.delegate_agent):
                    raise ValueError("--account-binding requires exactly one explicit director or worker provider")
                if args.account_binding != _account_binding(eng, args.agent or args.delegate_agent):
                    raise PolicyViolationError("The confirmed provider account binding changed")
            if args.delegate_model is not None and not args.delegate:
                raise ValueError("--delegate-model requires a --delegate subtask")
            if args.delegate_effort is not None and not args.delegate:
                raise ValueError("--delegate-effort requires a --delegate subtask")
            run_defaults = {}
            if not args.result_envelope:
                run_defaults = preferences.apply_run_defaults(eng, project_path, args)
            if args.first_registration is not None and not args.first_task:
                raise ValueError("--first-registration requires --first-task")
            if args.first_account_binding is not None and not args.first_task:
                raise ValueError("--first-account-binding requires --first-task")
            if args.first_task:
                if (not args.agent or not args.idempotency_key
                        or not args.first_registration or not args.first_account_binding):
                    raise ValueError(
                        "--first-task requires --agent, --idempotency-key, "
                        "--first-registration, and --first-account-binding"
                    )
                run_defaults["first_registration"] = args.first_registration
                run_defaults["first_account_binding"] = args.first_account_binding
            args.scope = args.scope or "read_only"
            worker_effort = args.effort if args.delegate_effort is None else args.delegate_effort
            if worker_effort == "default":
                worker_effort = None
            for raw in args.delegate or []:
                provider, description = args.delegate_agent, raw
                if provider is None and ":" in raw and raw.split(":", 1)[0].strip() in eng.registry.names():
                    provider, description = raw.split(":", 1)
                subtasks.append(SubtaskSpec(
                    description=description.strip(), provider=provider.strip() if provider else None,
                    permission_scope=PermissionScope(args.scope), idempotent=args.idempotent,
                    has_external_side_effects=args.has_external_side_effects,
                    timeout_seconds=args.timeout, model=args.delegate_model, effort=worker_effort,
                    default_effort=args.delegate_effort == "default",
                    read_limit=args.read_limit,
                ))

            from oksoko.runner import capture_process_evidence

            with capture_process_evidence() as processes:
                outcome = eng.run_managed_task(
                    project_path=project_path,
                    prompt=args.prompt,
                    director_provider=args.agent,
                    mode=Mode(args.mode) if args.mode else None,
                    priority=TaskPriority(args.priority),
                    permission_scope=PermissionScope(args.scope),
                    subtasks=subtasks or None,
                    timeout_seconds=args.timeout,
                    model=args.model,
                    effort=args.effort,
                    read_limit=args.read_limit,
                    working_subdir=args.subdir,
                    idempotency_key=args.idempotency_key,
                    has_external_side_effects=args.has_external_side_effects,
                    idempotent=args.idempotent,
                    allow_no_changes=args.allow_no_changes,
                    include_personal_memory=args.include_personal_memory,
                    **run_defaults,
                )
            if args.result_envelope:
                from oksoko.telegram_bot import MAX_ANSWER, _final_answer

                answer = None
                if outcome.task.status == TaskStatus.SUCCEEDED:
                    answer = redact_secrets(_final_answer({
                        "final_message": outcome.final_message, "output": outcome.final_output,
                    }))[:MAX_ANSWER].encode("utf-8", "replace").decode("utf-8") or None
                error_kind = outcome.task.error_kind.value
                print(json.dumps({
                    "task_id": outcome.task.task_id,
                    "status": outcome.task.status.value,
                    "final_message": answer,
                    "reason": safe_error_detail(error_kind, outcome.task.error_message)
                    or (None if error_kind == "none" else error_kind),
                }, ensure_ascii=False, separators=(",", ":")))
                return 0 if outcome.task.status == TaskStatus.SUCCEEDED else 2
            access_scope = outcome.access_scope or eng.describe_task_access(outcome.task)
            needs_human_action = outcome.needs_human_action
            if (outcome.task.status == TaskStatus.NEEDS_REVIEW
                    and outcome.task.execution_spec is not None
                    and "oksoko rerun" not in (needs_human_action or "")):
                rerun_hint = (
                    f"Preview a rerun with `oksoko rerun {outcome.task.task_id}` "
                    "(add `--confirm` to submit)."
                )
                needs_human_action = f"{needs_human_action} {rerun_hint}" if needs_human_action else rerun_hint
            data = {
                "task_id": outcome.task.task_id,
                "status": outcome.task.status.value,
                "director": outcome.director_provider,
                "fencing_token": outcome.session.fencing_token,
                "checkpoint_id": outcome.checkpoint_id,
                "access_scope": access_scope,
                "failovers": outcome.failovers,
                "worker_results": outcome.worker_results,
                **({"kept_checkout": outcome.kept_checkout} if outcome.kept_checkout else {}),
                "output": outcome.final_output,
                **({"final_message": outcome.final_message} if outcome.final_message else {}),
                "needs_human_action": needs_human_action,
                **({"error_kind": outcome.task.error_kind.value} if outcome.task.error_message else {}),
                **({"deliverable_path": outcome.task.deliverable_path} if outcome.task.deliverable_path else {}),
            }
            from oksoko.mcp_attribution import evidence_warnings
            from oksoko.quota_reporting import project_history

            receipt = data["receipt"] = _quota_result(_run_receipt, eng, outcome.task)
            data["selection"] = [
                f"{row['role']} {attempt['selection']}" for row in receipt for attempt in row["attempts"]
                if attempt["launch_acknowledged"] and attempt["selection"]
            ] if isinstance(receipt, list) else receipt
            data["warnings"] = evidence_warnings(receipt) if isinstance(receipt, list) else []
            data["effort"] = _quota_result(_run_efforts, eng, outcome.task)
            data["quota_history"] = _quota_result(project_history, eng, project_path, outcome.task.task_id)
            diagnostics = [proc.diagnostics for proc in processes if (proc.timed_out or proc.canceled)
                           and proc.diagnostics]
            if diagnostics:
                data["process_diagnostics"] = [item.to_dict() for item in diagnostics]
                if not args.json:
                    for item in diagnostics:
                        print(item.message(), file=sys.stderr)
            routing_reason = (
                outcome.routing_decision.reason
                if outcome.routing_decision is not None
                else f"Explicitly requested director {outcome.director_provider!r}"
            )
            _print_output(
                data,
                args.json,
                lambda d: print(
                    f"[{d['status']}] task={d['task_id']} director={d['director']} "
                    f"failovers={len(d['failovers'])}\n"
                    + f"Access: {d['access_scope']['summary']}\n"
                    + "".join(f"Warning: {warning}\n" for warning in d["warnings"])
                    + ("".join(f"Route: {line}\n" for line in d["selection"]) if isinstance(d["selection"], list) else "")
                    + ("" if args.reporting == "brief" else (
                        f"Quota: oksoko quota history {outcome.task.task_id}\n"
                        f"Selection: {redact_secrets(routing_reason)}\n"
                        + (f"Effort: {'; '.join(map(_effort_text, d['effort']))}\n" if isinstance(d["effort"], list) else "")
                    ))
                    + (f"{d['needs_human_action']}\nAnswer: " if d.get("final_message") and d["needs_human_action"] else "")
                    + f"{d.get('final_message') or d['output'] or d['needs_human_action'] or ''}"
                    + (f"\nDeliverable: {d['deliverable_path']}" if d.get("deliverable_path") else "")
                    + _delivery_lines(d["receipt"], d["needs_human_action"])
                    + _kept_checkout_lines([d, *d["worker_results"], *d["failovers"],
                                            *(entry for worker in d["worker_results"]
                                              for entry in worker.get("failovers", ()))])
                ),
            )
            return 0 if outcome.task.status == TaskStatus.SUCCEEDED else 2

        if args.command == "handover":
            if args.plan:
                data = eng.plan_handover(project_path, args.to)
                _print_output(data, args.json, lambda d: print(
                    f"Handover targets from {d['from_provider'] or 'no current director'}: "
                    f"{', '.join(d['eligible_targets']) or 'none'}"
                ))
                return 0
            data = eng.handover(project_path, args.to, reason=args.reason)
            _print_output(
                data,
                args.json,
                lambda d: print(
                    f"Handover complete: {d['from_provider']} -> {d['to_provider']} "
                    f"(fencing_token={d['fencing_token']}, checkpoint={d['checkpoint_id']})"
                ),
            )
            return 0

        if args.command == "resume":
            outcomes = eng.resume_project(
                project_path,
                preferred_provider=args.agent,
                triggered_by_auto=args.auto,
                force=args.force,
            )
            reviews = eng.prompt_review_tasks(project_path)
            data = {
                "requires_original_prompt": reviews,
                "resumed_count": len(outcomes),
                "results": [
                    {
                        "task_id": o.task.task_id,
                        "status": o.task.status.value,
                        "director": o.director_provider,
                    }
                    for o in outcomes
                ],
            }
            _print_output(data, args.json)
            if not args.json:
                for task in reviews:
                    print(redact_secrets(f"[blocked] {task['task_id']}: {task['message']}"), file=sys.stderr)
            return 0 if not reviews and all(o.task.status == TaskStatus.SUCCEEDED for o in outcomes) else 2

        if args.command == "pause":
            proj = eng.pause_project(project_path)
            _print_output({"project_id": proj.project_id, "auto_resume": proj.auto_resume}, args.json)
            return 0

        if args.command == "cancel":
            # The registered path can now be a link to another place, and the task still belongs to the path itself.
            task = eng.cancel_task(args.task_id, project_path=project.absolute())
            _print_output({"task_id": task.task_id, "status": task.status.value}, args.json)
            return 0

        if args.command == "logs":
            journal_project = None if args.all_projects else project_path
            if args.logs_action == "export":
                try:
                    data = eng.export_logs(
                        project_path=journal_project, task_id=args.task_id, since=args.since, out=args.out,
                    )
                except OSError as exc:
                    raise StoreError(f"Could not write journal export: {exc}") from exc
                _print_output(data, args.json)
                return 0
            if args.logs_action == "prune":
                _print_output(
                    eng.prune_logs(project_path=journal_project, before=args.before, confirm=args.confirm), args.json,
                )
                return 0
            events = eng.list_events(
                project_path=journal_project,
                event_type=args.event_type,
                task_id=args.task_id,
                session_id=args.session_id,
                after_id=args.after_id,
                limit=args.limit,
            )
            _print_output({"events": events}, args.json)
            return 0

        if args.command == "rerun":
            result = eng.rerun_task(
                args.task_id, project_path=project_path, from_checkpoint=args.from_checkpoint,
                confirm=args.confirm, ack_replay_risk=args.ack_replay_risk,
            )
            if isinstance(result, dict):
                _print_output(result, args.json)
                return 0
            _print_output({
                "task_id": result.task.task_id, "rerun_of": args.task_id, "status": result.task.status.value,
                "director": result.director_provider, "checkpoint_id": result.checkpoint_id,
                "output": result.final_output, "worker_results": result.worker_results,
                "needs_human_action": result.needs_human_action, "deliverable_path": result.task.deliverable_path,
            }, args.json)
            return 0 if result.task.status == TaskStatus.SUCCEEDED else 2

        if args.command == "trace":
            project = eng.require_project(project_path)
            timeline = eng.get_task_timeline(project.project_id, args.task_id)
            _print_output(timeline, args.json, lambda data: print(format_timeline(data)))
            return 0

        if args.command == "deliverables":
            selected = args.include_excluded or ()
            if selected and args.action not in {"preview", "apply"}:
                raise ValueError("--include-excluded requires deliverables preview or apply")
            if args.expect_include_sha256 is not None and (args.action != "apply" or not selected):
                raise ValueError("--expect-include-sha256 requires deliverables apply with --include-excluded")
            if selected and args.action == "apply" and not args.expect_include_sha256:
                raise ValueError("Preview the selected files and approve their --expect-include-sha256 before applying")
            if args.action == "compare":
                if args.task_id or args.confirm or args.expect_manifest_sha256 is not None:
                    raise ValueError("deliverables compare takes no task ID or apply arguments")
                if args.prompt is None:
                    raise ValueError("deliverables compare requires --prompt")
                checks = json.loads(args.checks.read_text(encoding="utf-8")) if args.checks else ()
                if args.checks and not isinstance(checks, list):
                    raise ValueError("Expected a JSON array of acceptance checks")
                comparison = eng.compare_worktree_patches(
                    project_path, args.prompt, candidates=args.candidate, fleet=args.fleet,
                    timeout_seconds=args.timeout, acceptance_criteria=checks,
                )
                _print_output(comparison, args.json)
                return int(sum(item["manifest_sha256"] is not None for item in comparison["candidates"]) < 2)
            if any(value is not None for value in (args.fleet, args.candidate, args.prompt, args.checks, args.timeout)):
                raise ValueError("--fleet, --candidate, --prompt, --checks, and --timeout require deliverables compare")
            if args.action == "list":
                items = eng.list_deliverables(project_path)
                _print_output({"deliverables": items}, args.json)
                return 0
            if not args.task_id:
                raise ValueError(f"`oksoko deliverables {args.action}` requires a task_id")
            if args.action == "discard":
                data = eng.discard_deliverable(
                    project_path, args.task_id, confirm=args.confirm,
                    expected_manifest_sha256=args.expect_manifest_sha256,
                )
                _print_output(data, args.json)
                return 0
            if args.action == "inspect":
                data = eng.inspect_deliverable(project_path, args.task_id)
                _print_output(data, args.json)
                return 0
            if args.action == "preview":
                from oksoko.web import PREVIEW_BYTES, deliverable_preview_payload

                item = eng.read_deliverable_patch(
                    project_path, args.task_id, limit=PREVIEW_BYTES, include_checkout_changes=True,
                    **({"include_excluded": selected, "expected_manifest_sha256": args.expect_manifest_sha256}
                       if selected else {}),
                )
                _print_output(deliverable_preview_payload(item), args.json)
                return 0
            if args.action == "apply":
                data = eng.apply_deliverable(
                    project_path, args.task_id, confirm=args.confirm,
                    expected_manifest_sha256=args.expect_manifest_sha256,
                    **({"include_excluded": selected, "expected_include_sha256": args.expect_include_sha256}
                       if selected else {}),
                )
                _print_output(data, args.json)
                return 0

        if args.command == "mcp-serve":
            effective_read_only = not args.allow_write
            if not args.multi_project:
                eng.require_project(project_path)
            server = OksokoMCPServer(
                eng,
                bound_project_path=None if args.multi_project else project_path,
                multi_project=args.multi_project,
                read_only=effective_read_only,
                allow_workspace_write=args.allow_workspace_write,
                external_worker=args.external_worker,
                external_owner_fingerprint=external_owner_fingerprint,
                external_dispatch=args.external_dispatch,
                external_workflows=args.external_workflows,
            )
            server.serve_stdio()
            return 0

        return 1
    except sqlite3.DatabaseError as exc:
        message = sqlite_error_message(exc)
        print(f"oksoko error: {message}", file=sys.stderr)
        if json_run:
            print(json.dumps({"status": "failed", "error": safe_error_detail(None, message) or ""}))
        return 1
    except (
        StoreError,
        LeaseConflictError,
        FencingTokenError,
        PolicyViolationError,
        ConversationError,
        SecurityError,
        GitError,
        AdapterContractError,
        MemoryConflictError,
        KeyError,
        ValueError,
    ) as exc:
        # Shared work reports in Turkish for the panel. The CLI speaks English.
        message = redact_secrets(translate_service_text("en", str(exc)) if isinstance(exc, ConversationError)
                                 else str(exc))
        print(f"oksoko error: {message}", file=sys.stderr)
        if json_run:
            print(json.dumps({"status": "failed", "error": safe_error_detail(None, message) or ""}))
        return 1
    except Exception:
        print("oksoko error: Unexpected error; details: oksoko logs", file=sys.stderr)
        if os.environ.get("OKSOKO_DEBUG"):
            print(redact_secrets(traceback.format_exc().rstrip()), file=sys.stderr)
        if json_run:
            print(json.dumps({"status": "failed", "code": "unexpected_error",
                              "error": "Unexpected error. See oksoko logs for details."}))
        return 1


def _print_update_status(data: dict[str, Any]) -> None:
    print(f"Installed Oksoko {data['current_version']}")
    if data["status"] == "available":
        print(f"Oksoko {data['latest_version']} is available at {data['release_url']}")
    elif data["status"] == "current":
        print("The installed version is current.")
    else:
        print("The latest release is unknown. Use 'oksoko update check --refresh' to check GitHub.")
    if not data["apply_supported"]:
        print(data["apply_blocker"]
              or "Use your package manager or original deployment method to apply updates for this installation.")


def _print_global_config(data: dict[str, Any]) -> None:
    for key, value in data.items():
        print(f"{key}: {value}")


def _print_update_applied(data: dict[str, Any]) -> None:
    from oksoko.interactive_update import print_integration_notice

    print(f"Updated {data['wrapper_path']} to Oksoko {data['version']} ({data['commit']})")
    print(f"Previous wrapper saved at {data['rollback_path']}")
    print("To roll back, atomically replace the active wrapper with a copy of the saved wrapper.")
    print_integration_notice(data.get("client_integrations", {}), file=sys.stdout)


def _validate_adapter_arguments(args: argparse.Namespace) -> None:
    if args.action in ("register", "unregister"):
        if not args.confirm:
            operation = "Registering" if args.action == "register" else "Unregistering"
            raise PolicyViolationError(f"{operation} an external adapter requires --confirm")
        if not args.target:
            raise ValueError(f"adapters {args.action} requires an adapter name")
    elif args.confirm:
        raise ValueError("--confirm requires adapters register or unregister")
    if args.action == "register":
        if args.executable is None:
            raise ValueError("adapters register requires --executable")
    elif any(value is not None for value in (args.executable, args.contract_version, args.permission)):
        raise ValueError("--executable, --contract-version, and --permission require adapters register")


def _cancel_hint(path: str, *, windows: bool) -> str:
    if windows:
        # PowerShell takes a single-quoted string literally, also with & or $ in the path.
        return " (in PowerShell): oksoko --project '" + path.replace("'", "''") + "' cancel TASK_ID"
    return ": " + shlex.join(["oksoko", "--project", path, "cancel", "TASK_ID"])


def _setup_check() -> dict[str, Any]:
    host = get_platform()
    tools = {}
    provider_options = {}
    for name in _SETUP_TOOLS:
        on_path = path = find_executable_on_path(name)
        if name != "git":
            # Adapters use the same search.
            search = find_windows_cli if sys.platform == "win32" else find_posix_cli
            path = search(name, path, host.candidate_bin_dirs(Path.home()))
        source = None if path is None else "PATH" if path == on_path else "default install"
        tools[name] = {"status": "found" if path else "missing", "path": path, "source": source}
        if name not in _SETUP_INSTALL_URLS:
            continue
        ide_path = _find_antigravity_ide() if name == "agy" and path is None else None
        launcher = bool(path) and sys.platform == "win32" and Path(path).suffix.lower() != ".exe"
        guidance = "If selected, confirm the account and verify the CLI before enabling managed jobs."
        if launcher:
            guidance = ("Managed Windows jobs start only .exe files and cannot use this script launcher. If selected, "
                        "install the official native release and get approval before downloading it.")
        elif path is None:
            guidance = ("If selected, review the official CLI installer for this host "
                        "and get approval before downloading or installing it.")
        provider_options[name] = {
            "label": _SETUP_TOOLS[name],
            "optional": True,
            "client_status": ("launcher_only" if launcher else "cli_found" if path else
                              "ide_only" if ide_path else "cli_missing"),
            "ide_path": ide_path,
            "next_action": "verify_cli_and_account" if path and not launcher else "offer_cli_install",
            "install_url": _SETUP_INSTALL_URLS[name],
            "guidance": guidance,
        }
    return {
        "platform": {
            "os": platform.system() or sys.platform,
            "arch": host.arch,
            "python_version": platform.python_version(),
        },
        "tools": tools,
        "provider_checks": {
            "authentication": "unchecked",
            "billing": "unchecked",
            "managed_readiness": "unchecked",
        },
        "provider_options": provider_options,
    }


def _find_antigravity_ide() -> str | None:
    if sys.platform != "darwin":
        return None
    from oksoko.onboarding import _macos_antigravity_ide

    return _macos_antigravity_ide(Path.home(), _MACOS_APPLICATIONS)


def _print_guardian(report: dict[str, Any]) -> None:
    if report["status"] == "disabled":
        print("Project Guardian is disabled. Enable it with `oksoko config --guardian on`.")
        return
    print(f"Project Guardian {report['status']} ({report['checked_at']})")
    for finding in report["findings"]:
        details = ", ".join(f"{key}={value}" for key, value in finding.items() if key != "kind")
        print(f"  {finding['kind']}: {details}" if details else f"  {finding['kind']}")
    if report["manifests"]:
        print("Manifests: " + ", ".join(report["manifests"]))


def _print_setup_check(data: dict[str, Any]) -> None:
    host = data["platform"]
    print(f"Host: {host['os']} ({host['arch']}), Python {host['python_version']}")
    for name, label in _SETUP_TOOLS.items():
        tool = data["tools"][name]
        detail = f" at {tool['path']} ({tool['source']})" if tool["path"] else ""
        print(f"{label} ({name}): {tool['status']}{detail}")
    print("Provider authentication, billing, and managed readiness: unchecked")
    print("You can skip any optional provider and continue setup.")
    for name, option in data["provider_options"].items():
        label = option["label"]
        if option["client_status"] == "ide_only":
            print(f"{label} IDE detected at {option['ide_path']}. The {name} CLI is required for managed jobs.")
        print(f"  {label} (optional). {option['guidance']}")
        if option["next_action"] == "offer_cli_install":
            print(f"  Official CLI instructions: {option['install_url']}")


def _print_setup_verification(data: dict[str, Any]) -> None:
    print(f"Verification {data['request_id']} · {data['stage']} · {data['elapsed_ms']} ms")
    for profile in data["providers"]:
        outcome = "admitted" if profile["admitted"] else profile["reason"]
        print(f"  {profile['name']}: {outcome}")


def _panel_task_starter(port: int):
    """Return a callable that starts the installed panel service, if available."""
    if sys.platform.startswith("linux"):
        from oksoko.web import linux_panel_starter

        return linux_panel_starter(port)
    if sys.platform == "darwin":
        from oksoko.web import macos_panel_starter

        return macos_panel_starter(port)
    if os.name != "nt":
        return None
    from oksoko.windows_services import WindowsServiceError, service_status, start_service

    try:
        if service_status("panel") in {"missing", "disabled", "unknown"}:
            return None
    except (OSError, WindowsServiceError):
        return None
    return lambda: start_service("panel")


def _print_doctor(data: dict[str, Any]) -> None:
    plat = data.get("platform") or {}
    print("Oksoko Doctor — Many minds. One will.")
    if plat:
        print(
            f"  Host:   {plat.get('os_family')} ({plat.get('arch')}), "
            f"service_manager={plat.get('service_manager')}"
        )
    print(f"  DB:     {data['paths']['db_file']}")
    print(f"  Policy: {data['policy']['routing_policy']} (paid_api_fallback={data['policy']['allow_paid_api_fallback']})")
    print("  Adapters:")
    for a in data["adapters"]:
        if a.get("settings_override_blocked"):
            status = "refused"
            auth = "(settings override)"
        elif a.get("project_context_blocked"):
            status = "refused"
            auth = "(project context)"
        else:
            status = "installed" if a["installed"] else "missing"
            auth = "authenticated" if a["authenticated"] else ("unauthenticated" if a["authenticated"] is False else "unknown")
        scope = "discovery-only" if a.get("managed_execution_block") else "managed-capable"
        detail = redact_secrets(str(a["auth_method"] or a["notes"] or "-"))
        print(f"    - {a['provider']:8s} {status:10s} {auth:19s} {scope} version={a['version'] or '-'} ({detail})")

    for profile, snippet in data.get("claude_statusline", {}).items():
        print(f"  Claude status line ({profile}, interactive settings)")
        print(f"    {json.dumps(snippet)}")
    if not statusline_supported() and any(a["provider"] == "claude" for a in data["adapters"]):
        print("  Claude status line: unsupported on Windows; Claude quota stays unknown."
              " Do not add a statusLine to Claude settings, managed Claude refuses it.")


def _print_agents(adapters: list[dict[str, Any]]) -> None:
    for a in adapters:
        enabled = a.get("enabled", True)
        prof = a.get("profile") or {}
        pool = prof.get("quota_pool", "-")
        scope = "discovery-only" if a.get("managed_execution_block") else "managed-capable"
        caps = ", ".join(f"{k}={v}" for k, v in a["capabilities"].items())
        if a.get("settings_override_blocked"):
            state = "status=refused (settings override)"
            if a.get("settings_override_names"):
                state += f" conflicting={','.join(a['settings_override_names'])}"
        elif a.get("project_context_blocked"):
            state = "status=refused (project context)"
        else:
            state = f"installed={a['installed']} auth={a['authenticated']}"
        print(
            f"{a['provider']:10s} enabled={enabled} {state} "
            f"scope={scope} pool={pool} | {caps}"
        )


def _print_auth_profiles(data: dict[str, Any]) -> None:
    profiles = data["auth_profiles"]
    if not profiles:
        print("No named auth profiles configured.")
    for profile in profiles:
        label = f" ({profile['label']})" if profile["label"] else ""
        print(f"{profile['name']}{label} [{profile['provider']}] {profile['config_root']} — {profile['root_status']}")


def _print_route_explanation(data: dict[str, Any]) -> None:
    print(f"Routing policy {data['effective_policy']} ({data['mode']}, {data['effective_scope']})")
    if access := data.get("access_scope"):
        print(f"Access: {access['summary']}")
    print(data["reason"])
    if data["selected_provider"]:
        from oksoko.smart_routing import selection_line

        samples = data.get("verified_work_items")
        reason = f"{samples} verified work items" if samples else "quota and eligibility"
        print(selection_line(data["effective_policy"], data["selected_provider"],
                             data.get("planned_model"), data.get("planned_effort"), reason))
    for candidate in data["candidates"]:
        print(f"  {candidate['provider']} ({candidate['billing_class']}, {candidate['quota_pool']}): "
              f"{candidate['admission_status']} — {candidate['note']}")


def _add_stale_quota_readings(quotas: dict[str, Any], state_dir: Path) -> None:
    now = datetime.now(timezone.utc)
    for name, snapshot in quotas.items():
        if snapshot["source"] != STALE_SOURCE or not snapshot.get("auth_profile"):
            continue
        reading = read_last_reading(state_dir, name, snapshot["auth_profile"], snapshot["quota_pool"], now=now)
        observed = parse_iso(reading.observed_at)
        if reading.windows and reading.source == STALE_SOURCE and observed is not None:
            snapshot["last_reading"] = {
                "stale": True,
                "observed_at": reading.observed_at,
                "age_seconds": int((now - observed).total_seconds()),
                "windows": [window.to_dict() for window in reading.windows],
            }


def _print_quota(data: dict[str, Any]) -> None:
    print(f"Routing Policy: {data['routing_policy']} | Reserves: {data['reserves']}")
    for prov, snap in data["quotas"].items():
        last_reading = snap.get("last_reading")
        windows = last_reading["windows"] if last_reading else snap.get("windows") or []
        win_str = ", ".join(
            f"{w['name']}={w['remaining_pct']:g}%" for w in windows if w.get("remaining_pct") is not None
        ) or "unknown"
        if last_reading:
            seconds = last_reading["age_seconds"]
            age = next((f"{seconds // unit}{suffix}" for unit, suffix in ((86400, "d"), (3600, "h"), (60, "m"))
                        if seconds >= unit), f"{seconds}s")
            win_str += f" (stale, {age} ago)"
        print(
            f"  - {prov:10s} pool={snap.get('quota_pool', '-'):18s} "
            f"availability={snap['availability']:13s} confidence={snap['confidence']:8s} "
            f"windows=[{win_str}] source={snap['source']}"
        )
        diagnostic = snap.get("probe_diagnostic")
        if isinstance(diagnostic, dict) and diagnostic.get("state") != "measured":
            # The latest probe result, shown even when a stored hold sets the line above.
            message = diagnostic.get("message")
            print(f"      probe: {diagnostic.get('state', 'other')}" + (f" - {message}" if message else ""))
    pools = data.get("quota_pools") or {}
    if pools:
        print("  Deduplicated Quota Pools:")
        for pool_id, info in pools.items():
            print(
                f"    * {pool_id:18s} members={','.join(info['members'])} "
                f"availability={info['availability']} bottleneck_pct={info['bottleneck_remaining_pct']}"
            )
            for window in info.get("windows", []):
                print(f"      {window['name']}: {window['remaining_pct']}% remaining, "
                      f"reset={window.get('reset_at') or 'unknown'}")
            if conflict := info.get("observation_conflict"):
                print(f"      {conflict['message']}")
                for window in conflict["windows"]:
                    for observation in window["observations"]:
                        print(f"      {observation['profile']} {window['name']}: "
                              f"{observation['remaining_pct']}% remaining, "
                              f"reset={observation['reset_at'] or 'unknown'}")


def _kept_checkout_lines(results: list[dict[str, Any]]) -> str:
    paths = dict.fromkeys(path for item in results for key in ("kept_checkout", "worktree_preserved")
                          if (path := item.get(key)))
    return "".join(f"\nKept checkout: {path}" for path in paths)


def _print_status(data: dict[str, Any]) -> None:
    p = data["project"]
    lease = data["lease"]
    print(f"Project: {p['name']} ({p['project_id']})")
    print(f"  Path:    {p['canonical_path']}")
    print(f"  Policy:  {p['routing_policy']} | allow={p['allowed_providers']} | auto_failover={p['auto_failover']} | auto_resume={p['auto_resume']}")
    print(f"  Reserve: {p['quota_reserves']}")
    if lease:
        print(f"  Lease:   active={lease['active']} director={lease['provider']}")
    else:
        print("  Lease:   none")
    kept = data.get("kept_checkouts")
    if kept and kept["checkouts"]:
        size = kept["total_bytes"]
        display = "size unknown"
        if size is not None:
            for unit in ("B", "KB", "MB", "GB", "TB"):
                if size < 1000 or unit == "TB":
                    display = f"{size} B" if unit == "B" else f"{size:.1f} {unit}"
                    break
                size /= 1000
        print(f"  Kept checkouts: {len(kept['checkouts'])} in {kept['directory']}, {display}")
        print(f"    {sum(item['in_use'] for item in kept['checkouts'])} may be in use. Oksoko does not delete them.")
    deliveries = data.get("kept_deliveries")
    if deliveries and (deliveries["deliveries"] or deliveries["total_bytes"] is None):
        size = deliveries["total_bytes"]
        count = len(deliveries["deliveries"])
        pending = sum(item["pending"] for item in deliveries["deliveries"])
        display = "size unknown" if size is None else f"{size:,} B"
        print(f"  Kept deliveries: {count} in {deliveries['directory']}, {display} ({pending} pending)")
    print(f"  Tasks:   {len(data['tasks'])} recent")
    for t in data["tasks"][:5]:
        print(f"    - {t['task_id']} [{t['status']}] dir={t['director']} assigned={t['assigned']} {t['description']}")
        if switch := t.get("account_switch"):
            print(f"      Account switch {switch['from']} -> {switch['to']}")
