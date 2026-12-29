"""Explicit local defaults for ordinary CLI runs, keyed by project registration."""

from __future__ import annotations

import argparse
import os
import re

from oksoko.models import Mode

CHOICES = {
    "agent": (),
    "effort": ("low", "medium", "high", "xhigh", "max"),
    "quota": (),
    "reporting": ("brief", "full"),
    "work-mode": tuple(mode.value for mode in Mode),
}


def add_parser(commands):
    parser = commands.add_parser("preferences", help="Manage saved defaults for this project's runs")
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("show")
    for action in ("set", "change", "forget"):
        command = actions.add_parser(action)
        command.add_argument("key", choices=(*CHOICES, "all") if action == "forget" else tuple(CHOICES))
        if action != "forget":
            command.add_argument("value", help="Allowed profile, effort, reserve percent (0-95), brief/full or chat/solo/team")


def validate(key, value):
    if not isinstance(value, str) or key not in CHOICES:
        raise ValueError("Invalid project preference")
    if key == "agent":
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}", value):
            raise ValueError("Invalid agent name")
    elif key == "quota":
        if not re.fullmatch(r"[0-9]|[1-8][0-9]|9[0-5]", value):
            raise ValueError("Quota reserve must be an integer from 0 to 95")
    elif value not in CHOICES[key]:
        raise ValueError(f"Expected {key} in {', '.join(CHOICES[key])}")


def load(tx, project_id):
    if not tx.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='project_preferences'").fetchone():
        return {}
    return dict(tx.execute("SELECT name, value FROM project_preferences WHERE project_id=?", (project_id,)))


def command(engine, path, args):
    if os.environ.get("OKSOKO_MANAGED_ROLE"):
        raise ValueError("Preferences require a local owner command")
    project = engine.require_project(path)
    store = engine.store
    pid = project.project_id
    write = args.action != "show"
    with store.transaction() if write else store.read_transaction() as tx:
        store._verify_project_identity_tx(tx, pid, record=write)
        values = load(tx, pid)
        if write:
            key = args.key
            if args.action == "forget":
                if key == "all":
                    values.clear()
                else:
                    values.pop(key, None)
            else:
                validate(key, args.value)
                if key == "agent" and args.value not in store._row_to_project(
                    store._require_active_project_tx(tx, pid)
                ).allowed_providers:
                    raise ValueError("Agent must already be allowed for this project")
                if args.action == "set" and key in values:
                    raise ValueError("Preference already exists. Use change")
                if args.action == "change" and key not in values:
                    raise ValueError("Preference is missing. Use set")
                values[key] = args.value
            tx.execute("""CREATE TABLE IF NOT EXISTS project_preferences (
                project_id TEXT NOT NULL REFERENCES projects(project_id), name TEXT NOT NULL,
                value TEXT NOT NULL, PRIMARY KEY(project_id, name))""")
            tx.execute("DELETE FROM project_preferences WHERE project_id=?", (pid,))
            tx.executemany("INSERT INTO project_preferences VALUES (?, ?, ?)",
                           [(pid, name, value) for name, value in values.items()])
        for name, value in values.items():
            validate(name, value)
    return {"project_id": pid, "preferences": values}


def apply_run_defaults(engine, path, args: argparse.Namespace):
    """Restore only previously implicit choices on retry. Keep explicit flags explicit."""
    engine.require_control_context()
    store = getattr(engine, "store", None)
    project = store.get_project_by_path(path) if store is not None else None
    if project is None:
        # Registration and its diagnostics belong to managed task admission.
        return {}
    pid = project.project_id
    task = (engine.store.find_task_by_idempotency_key(pid, args.idempotency_key)
            if args.idempotency_key else None)
    if task:
        values = (task.execution_spec or {}).get("cli_preferences", {})
    else:
        with engine.store.read_transaction() as tx:
            values = load(tx, pid)
    if not isinstance(values, dict):
        raise ValueError("Invalid saved run preferences")
    for key, value in values.items():
        validate(key, value)
    applied = {}
    if args.mode is None and not args.delegate and not args.prompt.lstrip().upper().startswith(("TEAM:", "SOLO:")):
        mode = values.get("work-mode")
        if mode and (mode != "chat" or args.scope in (None, "chat_only")):
            args.mode = applied["work-mode"] = mode
    if args.effort is None and "effort" in values:
        args.effort = applied["effort"] = values["effort"]
    if args.agent is None:
        for key in ("agent", "quota"):
            if key in values:
                applied[key] = values[key]
    if args.reporting is None and "reporting" in values:
        args.reporting = applied["reporting"] = values["reporting"]
    return {"expected_project_id": pid, "_cli_preferences": applied}
