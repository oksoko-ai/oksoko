"""Regressions for GitHub Issues #19 (Grok banner / UPG ~/.grok) and #20 (explicit workers vs hard quota)."""

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from oksoko.adapters.fake import FakeAdapter
from oksoko.adapters.grok import GrokAdapter
from oksoko.adapters.registry import AdapterRegistry
from oksoko.config import GlobalConfig, resolve_paths, save_global_config
from oksoko.core import OksokoEngine, SubtaskSpec, WorkerUnavailable
from oksoko.models import Mode, QuotaModelType, TaskPriority, TaskStatus


class GrokVersionBannerTests(unittest.TestCase):
    def probe(self, banner):
        # Exercise the module-level pattern directly so no binary is needed.
        from oksoko.adapters import grok
        match = grok._GROK_VERSION.fullmatch(banner.strip())
        return match.group(1) if match else None

    def test_channel_tag_and_plain_hash_banners_parse(self):
        self.assertEqual(self.probe("grok 1.0.106 (f5c6f2a85b5a) [stable]"), "1.0.106")
        self.assertEqual(self.probe("grok 1.0.106 (f5c6f2a85b5a)"), "1.0.106")
        self.assertIsNone(self.probe("grok 1.0.106 [bad tag!]"))


@unittest.skipIf(os.name == "nt", "POSIX mode/ownership checks")
class GrokDirectoryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.grok_dir = self.root / ".grok"
        self.grok_dir.mkdir(mode=0o700)
        auth = self.grok_dir / "auth.json"
        auth.write_text(json.dumps({
            "https://auth.x.ai::u1": {
                "auth_mode": "oauth", "refresh_token": "rt",
                "expires_at": "2099-01-01T00:00:00Z", "user_id": "u1",
            }
        }), encoding="utf-8")
        auth.chmod(0o600)

    def access(self):
        with patch.object(GrokAdapter, "_probe_version", return_value="1.0.106"):
            return GrokAdapter()._default_access_probe("/usr/bin/grok", self.root, {"HOME": str(self.root)})

    def test_owner_private_dir_permits_native_authentication(self):
        self.grok_dir.chmod(0o700)
        self.assertTrue(self.access().authenticated)

    def test_user_private_group_dir_permits_native_authentication(self):
        self.grok_dir.chmod(0o775)
        st = self.grok_dir.lstat()
        if st.st_gid != os.getegid():
            self.skipTest("directory group is not the effective primary group")
        with patch("grp.getgrgid") as lookup:
            lookup.return_value.gr_mem = []
            self.assertTrue(self.access().authenticated)

    def test_shared_group_775_is_rejected(self):
        self.grok_dir.chmod(0o775)
        with patch("grp.getgrgid") as lookup:
            lookup.return_value.gr_mem = ["someone-else"]
            self.assertIsNone(self.access().authenticated)

    def test_world_writable_dir_is_rejected(self):
        self.grok_dir.chmod(0o777)
        self.assertIsNone(self.access().authenticated)

    def test_symlinked_dir_is_rejected(self):
        real = self.root / "real"
        self.grok_dir.rename(real)
        self.grok_dir.symlink_to(real, target_is_directory=True)
        self.assertIsNone(self.access().authenticated)

    def test_group_readable_auth_json_stays_rejected(self):
        self.grok_dir.chmod(0o700)
        (self.grok_dir / "auth.json").chmod(0o640)
        self.assertIsNone(self.access().authenticated)


def init_git_repo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    (path / "README.md").write_text("fixture\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=path, check=True)
    subprocess.run(["git", "add", "README.md"], cwd=path, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=path, check=True)


class ExplicitWorkerHardQuotaTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.paths = resolve_paths(self.root / "state")
        save_global_config(self.paths, GlobalConfig(hard_quota_threshold_pct=20))
        self.project = self.root / "project"
        init_git_repo(self.project)

    def engine(self, *adapters):
        engine = OksokoEngine(paths=self.paths, registry=AdapterRegistry(list(adapters)))
        record = engine.init_project(self.project, allowed_providers=[a.name for a in adapters])
        return engine, record

    def opencode_like(self):
        adapter = FakeAdapter("ocfree")
        adapter.explicit_dispatch_only = True
        adapter.quota_model = QuotaModelType.UNKNOWN
        return adapter

    def test_no_telemetry_explicit_adapter_is_admitted_under_hard_threshold(self):
        adapter = self.opencode_like()
        engine, record = self.engine(adapter)
        engine._enforce_explicit_reserve_admission("ocfree", record, {}, TaskPriority.NORMAL)
        engine._admit_launch("ocfree", record, TaskPriority.NORMAL, {})

    def test_exhausted_hold_still_blocks_no_telemetry_adapter(self):
        adapter = self.opencode_like()
        engine, record = self.engine(adapter)
        engine._mark_provider_exhausted("ocfree", 600, "rate_limit")
        from oksoko.core import QuotaAdmissionDenied
        with self.assertRaises(QuotaAdmissionDenied):
            engine._enforce_explicit_reserve_admission(
                "ocfree", record, engine.store.list_quota_snapshots(), TaskPriority.NORMAL,
            )

    def test_subscription_adapter_without_telemetry_still_fails_closed(self):
        adapter = FakeAdapter("sub")
        adapter.explicit_dispatch_only = True
        engine, record = self.engine(adapter)
        with self.assertRaisesRegex(WorkerUnavailable, "requires fresh quota telemetry"):
            engine._enforce_explicit_reserve_admission("sub", record, {}, TaskPriority.NORMAL)

    def test_blocked_team_worker_surfaces_its_error_message(self):
        director = FakeAdapter("director")
        worker = FakeAdapter("brokenw")
        worker.explicit_dispatch_only = True
        engine, _ = self.engine(director, worker)
        engine.config.hard_quota_threshold_pct = None
        with patch.object(engine, "delegate_subtask", side_effect=WorkerUnavailable("explicit worker failure reason")):
            outcome = engine.run_managed_task(
                project_path=self.project, prompt="Coordinate", director_provider="director", mode=Mode.TEAM,
                subtasks=[SubtaskSpec("Do work", "brokenw")],
            )
        self.assertEqual(outcome.task.status, TaskStatus.BLOCKED)
        self.assertIn("brokenw=blocked", outcome.task.error_message or "")
        self.assertIn("explicit worker failure reason", outcome.task.error_message or "")


if __name__ == "__main__":
    unittest.main()
