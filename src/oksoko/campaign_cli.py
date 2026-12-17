"""Local CLI commands for inspecting and updating the campaign ledger."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import secrets
import stat
from contextlib import ExitStack
from pathlib import Path
from typing import Any

from oksoko.campaign import CHECKPOINT_KINDS, DEFAULT_LEASE_SECONDS, HOLDER_PROOF_BYTES, TAKEOVER_MODES, CampaignStore
from oksoko.config import GlobalConfig, OksokoPaths
from oksoko.platform import WindowsPlatform, get_platform
from oksoko.state_ownership import runtime_guard
from oksoko.store import StateStore, StoreError, is_managed_worker_readonly

_MAX_CHARTER_BYTES = 256 * 1024


def add_campaign_parser(commands: Any) -> None:
    campaign = commands.add_parser("campaign", help="Coordinate and hand over a durable multi-project campaign")
    actions = campaign.add_subparsers(dest="campaign_action", required=True)

    def action(name: str, help_text: str, *, claimed: bool = True, holder: str | None = None) -> argparse.ArgumentParser:
        parser = actions.add_parser(name, help=help_text)
        parser.add_argument("campaign_id", metavar="ID")
        if claimed:
            parser.add_argument("--owner", required=True, help="Current coordinator ID")
            parser.add_argument("--fence", required=True, type=int, help="Expected current campaign fence")
        if holder is not None:
            parser.add_argument("--holder-file", required=True, type=Path, metavar="FILE", help=holder)
        return parser

    current_holder = "Private proof file for the current coordinator"
    new_holder = "New file in a private directory for the coordinator's proof"
    prepare = actions.add_parser("prepare-holder", help="Create a private successor proof and print its SHA-256 digest")
    prepare.add_argument("--holder-file", required=True, type=Path, metavar="FILE", help=new_holder)
    create = action("create", "Register a charter and its first coordinator", claimed=False, holder=new_holder)
    create.add_argument("--charter", required=True, type=Path, metavar="FILE")
    create.add_argument("--owner", required=True, help="Initial coordinator ID")
    create.add_argument("--profile", required=True, help="Initial coordinator profile")
    create.add_argument("--lease-seconds", type=int, default=DEFAULT_LEASE_SECONDS)
    show = action("show", "Read current ownership, charter history and journal", claimed=False)
    show.add_argument("--after", type=int, default=0, help="Read journal entries after this sequence")
    show.add_argument("--limit", type=int, default=100, help="Maximum journal entries to return")
    revise = action("revise", "Append a charter version within existing authority", holder=current_holder)
    revise.add_argument("--charter", required=True, type=Path, metavar="FILE")
    revise.add_argument("--confirm", action="store_true")
    action("renew", "Extend the live campaign coordinator lease", holder=current_holder)

    checkpoint = action("checkpoint", "Record durable campaign evidence", holder=current_holder)
    checkpoint.add_argument("--kind", required=True, choices=CHECKPOINT_KINDS)
    checkpoint.add_argument("--summary", required=True)
    checkpoint.add_argument("--project-id")
    checkpoint.add_argument("--task-id")
    checkpoint.add_argument("--candidate-sha")
    checkpoint.add_argument("--evidence", type=int, action="append", default=[], metavar="SEQUENCE")
    action("reconcile", "Record current task and exit receipt evidence without replay", holder=current_holder)

    def target_options(parser: argparse.ArgumentParser, modes: tuple[str, ...]) -> None:
        parser.add_argument("--target", required=True, help="Successor coordinator ID")
        parser.add_argument("--profile", required=True, help="Successor coordinator profile")
        parser.add_argument("--mode", required=True, choices=modes)

    nominate = action("nominate", "Authorize a specific handover candidate", holder=current_holder)
    target_options(nominate, ("manual", "quota"))
    nominate.add_argument("--successor-proof-digest", required=True, metavar="SHA256",
                         help="SHA-256 digest supplied by the intended successor")
    nominate.add_argument("--reason", required=True)
    nominate.add_argument("--confirm", action="store_true")
    withdraw = action("withdraw", "Withdraw the current handover offer", holder=current_holder)
    withdraw.add_argument("--offer", required=True, type=int, metavar="SEQUENCE")
    check = action("check-takeover", "Check a takeover using current campaign state and cached quota")
    takeover = action("takeover", "Transfer ownership with manual, quota, or crash recovery checks",
                      holder="Prepared successor proof file for a live offer, or a new file for expired lease recovery")
    for parser in (check, takeover):
        target_options(parser, TAKEOVER_MODES)
        parser.add_argument("--offer", type=int, metavar="SEQUENCE", help="Required for manual and quota takeovers")
    takeover.add_argument("--reason", required=True)
    takeover.add_argument("--confirm", action="store_true")


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Campaign charter has duplicate JSON keys")
    return result


def _read_charter(path: Path) -> object:
    try:
        if not path.is_file():
            raise ValueError("Campaign charter must be a regular file")
        with path.open("rb") as stream:
            data = stream.read(_MAX_CHARTER_BYTES + 1)
    except OSError:
        raise ValueError("Cannot read campaign charter file") from None
    if len(data) > _MAX_CHARTER_BYTES:
        raise ValueError("Campaign charter file is too large")
    try:
        return json.loads(data.decode("utf-8"), object_pairs_hook=_unique_object)
    except (UnicodeError, json.JSONDecodeError, RecursionError):
        raise ValueError("Campaign charter must contain UTF-8 JSON") from None


def _holder_file(path: Path, *, create: bool) -> bytes:
    platform = get_platform()
    try:
        with ExitStack() as stack:
            parent_fd = None
            if isinstance(platform, WindowsPlatform):
                stack.enter_context(platform.pin_directory(path.parent.absolute()))
                file = path.absolute()
            else:
                parent_fd = platform.open_directory(path.parent)
                stack.callback(os.close, parent_fd)
                parent = os.fstat(parent_fd)
                if not platform.is_owned_by_current_user(parent) or parent.st_mode & 0o077:
                    raise ValueError("Unsafe campaign holder directory")
                file = path.name
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL if create else os.O_RDONLY
            fd = platform.open_nofollow(file, flags, dir_fd=parent_fd, nonblocking=True)
            stream = stack.enter_context(os.fdopen(fd, "wb" if create else "rb"))
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or (parent_fd is not None and (not platform.is_owned_by_current_user(info)
                                                   or info.st_mode & 0o7077))):
                raise ValueError("Unsafe campaign holder file")
            if create:
                proof = secrets.token_bytes(HOLDER_PROOF_BYTES)
                stream.write(proof)
                stream.flush()
                os.fsync(fd)
                if parent_fd is not None:
                    os.fsync(parent_fd)
            else:
                proof = stream.read(HOLDER_PROOF_BYTES + 1)
                if len(proof) != HOLDER_PROOF_BYTES:
                    raise ValueError("Invalid campaign holder file")
    except FileExistsError:
        raise StoreError("Campaign holder file already exists. Use a new file for the incoming claim") from None
    except (OSError, ValueError):
        raise StoreError("Cannot securely access the campaign holder file") from None
    return proof


def run_campaign_command(args: argparse.Namespace, paths: OksokoPaths, config: GlobalConfig | None = None) -> dict:
    action = args.campaign_action
    if is_managed_worker_readonly(paths.db_file):
        raise StoreError("Managed workers cannot invoke Oksoko campaign operations")
    if action == "prepare-holder":
        proof = _holder_file(args.holder_file, create=True)
        return {"successor_proof_digest": hashlib.sha256(proof).hexdigest()}
    readonly = action in {"show", "check-takeover"}
    with runtime_guard(paths, create_base=False):
        store = StateStore(paths.db_file, create=False, read_only=readonly)
        context = store.get_project_by_path(args.project) if args.project is not None else None
        if args.project is not None and context is None:
            raise StoreError("Selected project is not registered")
        if action == "takeover" and not args.confirm:
            raise StoreError("Campaign operation requires explicit confirmation")
        charter = _read_charter(args.charter) if action in {"create", "revise"} else None
        create_proof = action == "create" or (action == "takeover" and args.mode == "recovery")
        proof = None if readonly else _holder_file(args.holder_file, create=create_proof)
        campaigns = CampaignStore(store, config=config, context_project_id=context.project_id if context else None,
                                  paths=paths, holder_proof=proof)
        campaign_id = args.campaign_id
        if action == "show":
            return campaigns.show(campaign_id, after=args.after, limit=args.limit)
        if action == "create":
            return campaigns.create(campaign_id, charter, owner=args.owner, profile=args.profile,
                                    lease_seconds=args.lease_seconds)
        claim = {"owner": args.owner, "fence": args.fence}
        if action == "revise":
            return campaigns.revise(campaign_id, charter, **claim, confirm=args.confirm)
        if action == "renew":
            return campaigns.renew(campaign_id, **claim)
        if action == "checkpoint":
            return campaigns.checkpoint(campaign_id, **claim, kind=args.kind, summary=args.summary,
                                        project_id=args.project_id, task_id=args.task_id, candidate_sha=args.candidate_sha,
                                        evidence_sequences=tuple(args.evidence))
        if action == "reconcile":
            return campaigns.reconcile(campaign_id, **claim)
        if action == "withdraw":
            return campaigns.withdraw(campaign_id, **claim, offer=args.offer)
        target = {"target": args.target, "profile": args.profile, "mode": args.mode}
        if action == "nominate":
            return campaigns.nominate(campaign_id, **claim, **target, reason=args.reason,
                                      successor_proof_digest=args.successor_proof_digest, confirm=args.confirm)
        if action == "check-takeover":
            return campaigns.check_takeover(campaign_id, **claim, **target, offer=args.offer)
        return campaigns.takeover(campaign_id, **claim, **target, offer=args.offer, reason=args.reason, confirm=args.confirm)
