"""Offline coverage for the Tool Connector SDK and local artifact intake."""

import hashlib
import io
import json
import os
import stat
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from oksoko.adapters.registry import AdapterRegistry
from oksoko.artifacts import MAX_ARTIFACT_BYTES, ArtifactError
from oksoko.cli import main as cli_main
from oksoko.config import resolve_paths
from oksoko.connectors import ConnectorError, ConnectorRegistry, LocalEchoConnector, ToolConnector
from oksoko.core import OksokoEngine, PolicyViolationError


class RecordingConnector(ToolConnector):
    connector_id = "recording"
    allowed_actions = frozenset({"record", "other"})

    def __init__(self):
        self.executions = []

    def dry_run(self, action, parameters):
        return {"action": action, "parameters": parameters}

    def execute(self, action, parameters):
        self.executions.append((action, parameters))
        if parameters.get("fail"):
            raise RuntimeError("Fixture execution failed")
        return parameters


class ConnectorTests(unittest.TestCase):
    def setUp(self):
        self.connector = RecordingConnector()
        self.registry = ConnectorRegistry([self.connector, LocalEchoConnector()], approval_ttl_seconds=10)
        self.scope = ("workspace", "project")
        self.action = (*self.scope, self.connector.connector_id, "record")
        self.parameters = {"message": "hello", "options": {"a": 1, "b": [True]}}

    def grant(self):
        self.registry.allow(*self.action)

    def approve(self, parameters=None):
        return self.registry.prepare_approval(*self.action, self.parameters if parameters is None else parameters)

    def confirm(self, approval, parameters=None):
        return self.registry.execute(
            *self.action, self.parameters if parameters is None else parameters,
            approval_token=approval.token, approval_digest=approval.digest,
        )

    def test_default_deny_and_exact_scope_for_fixture(self):
        action = (*self.scope, "local-echo", "echo")
        for operation in (self.registry.dry_run, self.registry.prepare_approval, self.registry.execute):
            with self.subTest(operation=operation.__name__), self.assertRaises(ConnectorError):
                operation(*action, self.parameters)
        self.registry.allow(*action)
        self.assertEqual(self.registry.execute(*action, self.parameters), self.registry.dry_run(*action, self.parameters))
        for scope in (("another-workspace", "project"), ("workspace", "another-project")):
            with self.subTest(scope=scope), self.assertRaises(ConnectorError):
                self.registry.execute(*scope, "local-echo", "echo", self.parameters)
        with self.assertRaises(ConnectorError):
            self.registry.allow(*self.scope, "local-echo", "undeclared")

    def test_operator_confirmation_tamper_and_replay(self):
        self.grant()
        approval = self.approve()
        self.assertEqual(approval.preview["parameters"], self.parameters)
        self.assertEqual(self.connector.executions, [])
        with self.assertRaises(ConnectorError):
            self.registry.execute(*self.action, self.parameters)
        with self.assertRaises(ConnectorError):
            self.confirm(approval, {**self.parameters, "message": "changed"})
        with self.assertRaises(ConnectorError):
            changed = {**self.parameters, "message": "changed"}
            other_approval = self.approve(changed)
            self.registry.execute(*self.action, changed, approval_token=approval.token, approval_digest=other_approval.digest)
        with self.assertRaises(ConnectorError):
            self.registry.execute(*self.action, self.parameters, approval_token="0" * 64, approval_digest=approval.digest)
        reordered = {"options": {"b": [True], "a": 1}, "message": "hello"}
        self.assertEqual(self.confirm(approval, reordered), self.parameters)
        with self.assertRaises(ConnectorError):
            self.confirm(approval)
        self.assertEqual(self.connector.executions, [("record", self.parameters)])

    def test_approval_binds_action_workspace_and_project_even_when_allowed(self):
        self.grant()
        approval = self.approve()
        for action in (
            ("other-workspace", "project", self.connector.connector_id, "record"),
            ("workspace", "other-project", self.connector.connector_id, "record"),
            (*self.scope, self.connector.connector_id, "other"),
        ):
            self.registry.allow(*action)
            other = self.registry.prepare_approval(*action, self.parameters)
            with self.subTest(action=action), self.assertRaises(ConnectorError):
                self.registry.execute(*action, self.parameters, approval_token=approval.token, approval_digest=other.digest)
        self.assertEqual(self.connector.executions, [])

    def test_expired_approval_and_non_json_parameters(self):
        self.grant()
        with patch("oksoko.connectors.time.monotonic", return_value=10):
            approval = self.approve()
        with patch("oksoko.connectors.time.monotonic", return_value=20):
            with self.assertRaisesRegex(ConnectorError, "expired"):
                self.confirm(approval)
        for parameters in ({1: "coerced key"}, {"value": float("nan")}, {"items": (1, 2)}):
            with self.subTest(parameters=parameters), self.assertRaises(ConnectorError):
                self.approve(parameters)
        self.assertEqual(self.connector.executions, [])

    def test_concurrent_confirmation_and_failure_are_single_use(self):
        self.grant()
        approval = self.approve()

        def try_confirm():
            try:
                self.confirm(approval)
            except ConnectorError:
                return False
            return True

        with ThreadPoolExecutor(max_workers=2) as workers:
            results = list(workers.map(lambda _: try_confirm(), range(2)))
        self.assertCountEqual(results, [True, False])
        failed_parameters = {"fail": True}
        failed = self.approve(failed_parameters)
        with self.assertRaises(RuntimeError):
            self.confirm(failed, failed_parameters)
        with self.assertRaises(ConnectorError):
            self.confirm(failed, failed_parameters)
        self.assertEqual(len(self.connector.executions), 2)


class ArtifactTests(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(temp).resolve()
        self.project_a = self.root / "project-a"
        self.project_b = self.root / "project-b"
        self.project_a.mkdir()
        self.project_b.mkdir()
        self.paths = resolve_paths(self.root / "home")
        self.engine = OksokoEngine(paths=self.paths, registry=AdapterRegistry())
        self.id_a = self.engine.init_project(self.project_a).project_id
        self.id_b = self.engine.init_project(self.project_b).project_id

    def write(self, filename, content, project=None):
        path = (project or self.project_a) / filename
        path.write_bytes(content)
        return path

    def cli(self, project, *args):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            status = cli_main(["--json", "--project", str(project), *args], engine=self.engine)
        return status, json.loads(out.getvalue()) if out.getvalue() else None, err.getvalue()

    def test_supported_signatures_and_private_persistent_metadata(self):
        fixtures = (
            ("image.png", b"\x89PNG\r\n\x1a\nfixture", "image/png"),
            ("image.JPEG", b"\xff\xd8\xff\xe0fixture", "image/jpeg"),
            ("document.pdf", b"%PDF-1.7\nfixture\n", "application/pdf"),
            ("no-extension", b"\xff\xd8\xff\xe0fixture", "image/jpeg"),
            ("text.txt", "Fixture with UTF-8 characters: ş, ü\n".encode(), "text/plain"),
        )
        records = []
        (self.project_a / "nested").mkdir()
        for filename, content, mime in fixtures:
            with self.subTest(filename=filename):
                path = self.write(f"nested/{filename}", content)
                record = self.engine.register_artifact(self.project_a, path)
                self.assertEqual(record["project_id"], self.id_a)
                self.assertEqual(record["relative_path"], f"nested/{filename}")
                self.assertEqual(record["size_bytes"], len(content))
                self.assertEqual(record["mime_type"], mime)
                self.assertEqual(record["sha256"], hashlib.sha256(content).hexdigest())
                records.append(record)
        db_path = self.paths.data_dir / "artifacts.db"
        self.assertEqual(stat.S_IMODE(db_path.stat().st_mode), 0o600)
        reopened = OksokoEngine(paths=self.paths, registry=AdapterRegistry())
        self.assertCountEqual(reopened.list_artifacts(self.project_a), records)
        for record in records:
            self.assertEqual(reopened.get_artifact(self.project_a, record["artifact_id"]), record)

    def test_mismatched_signatures_binary_and_oversize_are_rejected(self):
        for filename, content in (
            ("fake.png", b"ordinary text"),
            ("fake.jpg", b"\xff\xd8\x00"),
            ("fake.pdf", b"\x89PNG\r\n\x1a\n"),
            ("fake.txt", b"text\x00with binary"),
            ("binary", b"\xf0\x90"),
        ):
            with self.subTest(filename=filename), self.assertRaises(ArtifactError):
                self.engine.register_artifact(self.project_a, self.write(filename, content))
        oversized = self.project_a / "large.txt"
        with oversized.open("wb") as file:
            file.truncate(MAX_ARTIFACT_BYTES + 1)
        with self.assertRaisesRegex(ArtifactError, "size limit"):
            self.engine.register_artifact(self.project_a, oversized)
        self.assertEqual(self.engine.list_artifacts(self.project_a), [])

    def test_project_directory_replacement_during_intake_is_rejected(self):
        self.write("file.txt", b"original")
        registered_directory_identity = self.engine.store.registered_directory_identity

        def replace_after_verification(root):
            identity = registered_directory_identity(root)
            root.rename(self.root / "original-project-a")
            root.mkdir()
            (root / "file.txt").write_bytes(b"replacement")
            return identity

        with patch.object(self.engine.store, "registered_directory_identity", side_effect=replace_after_verification):
            with self.assertRaisesRegex(ArtifactError, "directory changed"):
                self.engine.register_artifact(self.project_a, Path("file.txt"))

    def test_traversal_symlinks_and_hardlinks_are_rejected(self):
        external = self.write("outside.txt", b"outside", self.project_b)
        internal = self.write("inside.txt", b"inside")
        (self.project_a / "file-link.txt").symlink_to(external)
        (self.project_a / "directory-link").symlink_to(self.project_b, target_is_directory=True)
        (self.project_a / "internal-link.txt").symlink_to(internal)
        (self.project_a / "nested").mkdir()
        os.link(external, self.project_a / "hardlink.txt")
        for path in (
            external, Path("../project-b/outside.txt"), Path("nested/../inside.txt"),
            Path("file-link.txt"), Path("directory-link/outside.txt"), Path("internal-link.txt"),
            Path("hardlink.txt"), Path("nested"), Path("."),
        ):
            with self.subTest(path=path), self.assertRaises(ArtifactError):
                self.engine.register_artifact(self.project_a, path)
        self.assertEqual(self.engine.list_artifacts(self.project_a), [])

    def test_cli_project_isolation_events_and_connector_inventory(self):
        path = self.write("shared-name.txt", b"project A")
        self.write("shared-name.txt", b"project B", self.project_b)
        status, artifact_a, err = self.cli(self.project_a, "artifacts", "add", "shared-name.txt")
        self.assertEqual((status, err), (0, ""))
        artifact_id = artifact_a["artifact_id"]
        artifact_b = self.engine.register_artifact(self.project_b, Path("shared-name.txt"))
        self.assertEqual(self.cli(self.project_b, "artifacts", "list"), (0, {"artifacts": [artifact_b]}, ""))
        self.assertIsNone(self.engine.get_artifact(self.project_b, artifact_id))
        self.assertIsNone(self.engine.get_artifact(self.project_a, artifact_b["artifact_id"]))
        status, _, err = self.cli(self.project_b, "artifacts", "remove", artifact_id)
        self.assertEqual(status, 1)
        self.assertIn("Artifact not found", err)
        self.assertEqual(self.engine.get_artifact(self.project_a, artifact_id), artifact_a)
        self.assertEqual(
            self.cli(self.project_a, "artifacts", "remove", artifact_id), (0, {"removed": artifact_id}, ""),
        )
        self.assertEqual(self.engine.list_artifacts(self.project_a), [])
        self.assertEqual(path.read_bytes(), b"project A")
        self.assertEqual(
            [event["event_type"] for event in self.engine.list_events(project_path=self.project_a) if
             event["event_type"].startswith("artifact.")],
            ["artifact.removed", "artifact.registered"],
        )
        expected = {
            "connector_id": "local-echo", "contract_version": "1.0",
            "allowed_actions": ["echo"], "authorized_actions": [],
        }
        self.assertEqual(self.cli(self.project_a, "connectors", "list"), (0, {"connectors": [expected]}, ""))

    def test_engine_and_cli_require_operator_context(self):
        path = self.write("file.txt", b"fixture")
        with patch.dict(os.environ, {"OKSOKO_MANAGED_ROLE": "worker"}):
            for operation, args in (
                (self.engine.register_artifact, (self.project_a, path)),
                (self.engine.list_artifacts, (self.project_a,)),
                (self.engine.get_artifact, (self.project_a, "id")),
                (self.engine.remove_artifact, (self.project_a, "id")),
                (self.engine.list_connectors, (self.project_a,)),
            ):
                with self.subTest(operation=operation.__name__), self.assertRaises(PolicyViolationError):
                    operation(*args)
            self.assertEqual(self.cli(self.project_a, "artifacts", "list")[0], 1)
            self.assertEqual(self.cli(self.project_a, "connectors", "list")[0], 1)
