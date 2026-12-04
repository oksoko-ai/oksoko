"""Guided provider onboarding for the local panel.

Status and plan requests are read-only: they never write configuration, project
records, events, or native provider settings. A plan carries a digest over the
normalized request and the current local state, and completion applies only an
explicitly approved plan whose digest still matches.

Oksoko never collects raw credentials or OAuth tokens. Provider sign-in happens
in each provider's own official CLI or app; onboarding only shows how.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from typing import Any

from oksoko.config import load_global_config, save_global_config
from oksoko.conversation import is_conversation_project
from oksoko.core import OksokoEngine
from oksoko.mcp_server import render_integration_dry_run
from oksoko.models import RoutingPolicy, WorkspaceType
from oksoko.security import sanitize_persisted_text
from oksoko.work_folders import FolderError, WorkFolders

PLAN_VERSION = 1
MAX_PROVIDERS = 16
PROVIDER_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}")
DIGEST = re.compile(r"[0-9a-f]{64}")
PLAN_FIELDS = {"providers", "routing_policy", "workspace", "integration_preview"}
WORKSPACE_FIELDS = {"folder", "workspace_type"}

# Official native sign-in flows. Oksoko only shows these; the operator runs
# them in a terminal or app, and the provider stores its own credentials.
SIGN_IN = {
    "claude": {"command": "claude", "key": "onboarding.signin_claude"},
    "codex": {"command": "codex login", "key": "onboarding.signin_codex"},
    "gemini": {"command": "gemini", "key": "onboarding.signin_gemini"},
    "agy": {"command": "agy", "key": "onboarding.signin_agy"},
}
GENERIC_SIGN_IN = {"command": None, "key": "onboarding.signin_other"}


class OnboardingError(Exception):
    """A request that the panel reports with a catalog key and HTTP status."""

    def __init__(self, status: int, key: str) -> None:
        super().__init__(key)
        self.status = status


def _text(value: Any, limit: int = 240) -> str:
    return sanitize_persisted_text(value if isinstance(value, str) else None, limit) or ""


def _canonical(data: Any) -> bytes:
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


class OnboardingService:
    def __init__(self, engine: OksokoEngine, folders: WorkFolders | None) -> None:
        self.engine = engine
        self.folders = folders

    # -- read-only views -------------------------------------------------

    def _workspaces(self) -> list[dict[str, Any]]:
        return [
            {"id": project.project_id, "name": _text(project.name), "workspace_type": project.workspace_type.value}
            for project in self.engine.store.list_projects()
            if not is_conversation_project(project.canonical_path, self.engine.paths)
        ]

    def _admission(self, provider: str, policy: RoutingPolicy, acks: dict[str, dict[str, str]]) -> dict[str, Any]:
        engine = self.engine
        registry = engine.registry
        profile = registry.get_profile(provider)
        if profile is None:
            return {"admitted": False, "reason": "unknown_profile"}
        if provider not in registry.names(only_enabled=True):
            return {"admitted": False, "reason": "disabled"}
        if registry.managed_execution_block(provider):
            return {"admitted": False, "reason": "discovery_only"}
        # Use saved observations only: onboarding never launches provider CLIs.
        denial = engine._billing_denial(provider, acks)
        if denial is not None:
            return {"admitted": False, "reason": denial[0]}
        if not policy.allows_billing_class(engine._provider_billing_class(provider, None)):
            return {"admitted": False, "reason": "routing_policy"}
        return {"admitted": True, "reason": None}

    def _provider(self, name: str, policy: RoutingPolicy, acks: dict[str, dict[str, str]],
                  allowed: list[str]) -> dict[str, Any]:
        profile = self.engine.registry.get_profile(name)
        agent = profile.agent if profile is not None else None
        sign_in = SIGN_IN.get(agent or "", GENERIC_SIGN_IN)
        return {
            "name": _text(name),
            "agent": _text(agent),
            "allowed": name in allowed,
            "sign_in": dict(sign_in),
            **self._admission(name, policy, acks),
        }

    def status(self) -> dict[str, Any]:
        from oksoko.cli import _setup_check

        config = load_global_config(self.engine.paths)
        policy = RoutingPolicy(config.routing_policy)
        names = list(dict.fromkeys([*self.engine.registry.names(), *config.allowed_providers]))
        providers = [self._provider(name, policy, config.billing_acks, config.allowed_providers)
                     for name in names if PROVIDER_NAME.fullmatch(name)]
        workspaces = self._workspaces()
        return {
            "setup_check": _setup_check(),
            "providers": providers,
            "allowed_providers": [_text(name) for name in config.allowed_providers],
            "routing_policy": policy.value,
            "routing_policies": [item.value for item in RoutingPolicy],
            "workspace_types": [item.value for item in WorkspaceType],
            "workspaces": workspaces,
            "workspace_ready": bool(workspaces),
            "folder_picker": self.folders is not None,
            "credentials": "native_sign_in_only",
        }

    # -- plans -----------------------------------------------------------

    def _request(self, data: Any) -> dict[str, Any]:
        if not isinstance(data, dict) or not data.keys() <= PLAN_FIELDS or "providers" not in data:
            raise OnboardingError(400, "error.onboarding_request")
        providers = data["providers"]
        if (not isinstance(providers, list) or not 1 <= len(providers) <= MAX_PROVIDERS
                or not all(isinstance(item, str) and PROVIDER_NAME.fullmatch(item) for item in providers)
                or len(set(providers)) != len(providers)):
            raise OnboardingError(400, "error.onboarding_request")
        policy = data.get("routing_policy")
        if policy is None:
            policy = load_global_config(self.engine.paths).routing_policy
        if not isinstance(policy, str) or policy not in RoutingPolicy.__members__:
            raise OnboardingError(400, "error.onboarding_policy")
        preview = data.get("integration_preview", False)
        if not isinstance(preview, bool):
            raise OnboardingError(400, "error.onboarding_request")
        workspace = data.get("workspace")
        if workspace is not None:
            if (not isinstance(workspace, dict) or not workspace.keys() <= WORKSPACE_FIELDS
                    or not isinstance(workspace.get("folder"), str)):
                raise OnboardingError(400, "error.onboarding_request")
            kind = workspace.get("workspace_type", WorkspaceType.DEVELOPMENT.value)
            if not isinstance(kind, str) or kind not in {item.value for item in WorkspaceType}:
                raise OnboardingError(400, "error.onboarding_request")
            workspace = {"folder": workspace["folder"], "workspace_type": kind}
        return {"providers": list(providers), "routing_policy": policy,
                "workspace": workspace, "integration_preview": preview}

    def _build(self, data: Any) -> dict[str, Any]:
        request = self._request(data)
        engine = self.engine
        config = load_global_config(engine.paths)
        policy = RoutingPolicy(request["routing_policy"])
        for name in request["providers"]:
            if engine.registry.get_profile(name) is None:
                raise OnboardingError(400, "error.onboarding_provider")
        providers = [self._provider(name, policy, config.billing_acks, request["providers"])
                     for name in request["providers"]]
        blockers = [{"provider": item["name"], "reason": item["reason"]} for item in providers if not item["admitted"]]

        workspace = None
        project_state = None
        if request["workspace"] is not None:
            if self.folders is None:
                raise OnboardingError(503, "error.work_history")
            binding = self.folders.bind(request["workspace"]["folder"])
            path = (self.folders.root / binding["path"]).resolve()
            existing = engine.store.get_project_by_path(path)
            if existing is not None and is_conversation_project(existing.canonical_path, engine.paths):
                raise OnboardingError(400, "error.onboarding_request")
            workspace = {
                "folder": binding["path"],
                "workspace_type": request["workspace"]["workspace_type"],
                "action": "update" if existing else "register",
                "project_id": existing.project_id if existing else None,
                "protected_source": bool(engine.project_overlaps_installed_source(path)),
            }
            if existing is not None:
                project_state = {
                    "project_id": existing.project_id,
                    "allowed_providers": list(existing.allowed_providers),
                    "routing_policy": existing.routing_policy,
                    "workspace_type": existing.workspace_type.value,
                }
            if workspace["protected_source"]:
                blockers.append({"provider": None, "reason": "protected_source"})
            folder_identity = binding["identity"]
        else:
            folder_identity = None

        changes: dict[str, Any] = {
            "target": "workspace" if workspace else "global",
            "allowed_providers": {
                "before": project_state["allowed_providers"] if project_state else list(config.allowed_providers),
                "after": list(request["providers"]),
            },
            "routing_policy": {
                "before": project_state["routing_policy"] if project_state else config.routing_policy,
                "after": policy.value,
            },
            # Native CLI configuration is never written by onboarding.
            "native_provider_configs": "unchanged",
        }
        plan: dict[str, Any] = {
            "version": PLAN_VERSION,
            "request": request,
            "providers": providers,
            "blockers": blockers,
            "workspace": workspace,
            "changes": changes,
            "writes": "none",
        }
        if request["integration_preview"]:
            target = str(self.folders.root / workspace["folder"]) if workspace else "/path/to/your/project"
            plan["integration_preview"] = {"dry_run": True, **render_integration_dry_run(project_path=target)}
        state = {
            "global_allowed": list(config.allowed_providers),
            "global_policy": config.routing_policy,
            "acks": {name: config.billing_acks.get(name) for name in request["providers"]},
            "project": project_state,
            "folder_identity": folder_identity,
        }
        material = {"plan": {key: plan[key] for key in ("version", "request", "providers", "blockers",
                                                          "workspace", "changes")}, "state": state}
        plan["digest"] = hashlib.sha256(_canonical(material)).hexdigest()
        return plan

    def plan(self, data: Any) -> dict[str, Any]:
        try:
            return self._build(data)
        except FolderError as exc:
            raise OnboardingFolderError(str(exc)) from None

    def complete(self, data: Any) -> dict[str, Any]:
        if (not isinstance(data, dict) or data.keys() != {"plan", "digest", "approved"}
                or data["approved"] is not True or not isinstance(data["digest"], str)
                or not DIGEST.fullmatch(data["digest"])):
            raise OnboardingError(400, "error.onboarding_approval")
        self.engine.require_control_context()
        plan = self.plan(data["plan"])
        if plan["blockers"]:
            raise OnboardingError(409, "error.onboarding_blocked")
        if not hmac.compare_digest(plan["digest"], data["digest"]):
            raise OnboardingError(409, "error.onboarding_stale")
        request = plan["request"]
        engine = self.engine
        result: dict[str, Any] = {"digest": plan["digest"], "native_provider_configs": "unchanged"}
        if plan["workspace"] is not None:
            assert self.folders is not None
            path = self.folders.root / plan["workspace"]["folder"]
            project = engine.init_project(
                path, allowed_providers=list(request["providers"]),
                workspace_type=WorkspaceType(plan["workspace"]["workspace_type"]),
            )
            if project.routing_policy != request["routing_policy"]:
                project = engine.update_project_config(path, routing_policy=request["routing_policy"])
            result["workspace"] = {"project_id": project.project_id, "name": _text(project.name),
                                   "workspace_type": project.workspace_type.value}
            project_id = project.project_id
        else:
            config = load_global_config(engine.paths)
            config.allowed_providers = list(request["providers"])
            config.routing_policy = request["routing_policy"]
            save_global_config(engine.paths, config)
            engine.config.allowed_providers = list(request["providers"])
            engine.config.routing_policy = request["routing_policy"]
            project_id = None
        engine.store.append_event(
            "onboarding.completed", "oksoko.web",
            {"digest": plan["digest"], "target": plan["changes"]["target"],
             "allowed_providers": list(request["providers"]), "routing_policy": request["routing_policy"]},
            project_id=project_id,
        )
        result.update({"allowed_providers": list(request["providers"]),
                       "routing_policy": request["routing_policy"]})
        return result


class OnboardingFolderError(Exception):
    """The selected workspace folder cannot be used; message is service text."""
