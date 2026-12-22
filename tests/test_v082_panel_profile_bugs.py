"""Offline regressions for Panel profile removal and routing approval."""

import gc
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from oksoko.adapters.fake import FakeAdapter
from oksoko.adapters.registry import AdapterRegistry
from oksoko.config import GlobalConfig, load_global_config, resolve_paths, save_global_config
from oksoko.core import OksokoEngine
from oksoko.onboarding import OnboardingError, OnboardingService
from oksoko.platform import get_platform
from oksoko.work_folders import WorkFolders


class PanelProfileTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.projects = root / "projects"
        self.project_path = self.projects / "example"
        self.project_path.mkdir(parents=True)
        self.home = root / "home"
        self.home.mkdir()
        self.enterContext(patch.object(Path, "home", return_value=self.home))
        self.enterContext(patch.dict(os.environ, {
            "OKSOKO_WEB_PROJECT_ROOT": str(self.projects),
            "OKSOKO_MANAGED": "",
            "OKSOKO_MANAGED_ROLE": "",
        }))
        self.paths = resolve_paths(root / "state")
        self.engine = OksokoEngine(
            paths=self.paths, registry=AdapterRegistry([FakeAdapter("fixture"), FakeAdapter("second")]),
        )
        folders = WorkFolders([], (self.paths.config_dir, self.paths.data_dir, self.paths.state_dir))
        self.service = OnboardingService(self.engine, folders)
        self.addCleanup(self.release_engine)

    def release_engine(self):
        # Release the engine's runtime lock before removing the temporary directory on Windows.
        del self.service, self.engine
        gc.collect()

    def apply_routing(self, body):
        plan = self.service.plan(body)
        self.assertEqual(plan["blockers"], [])
        result = self.service.complete({"plan": plan["request"], "digest": plan["digest"], "approved": True})
        return plan["changes"]["allowed_providers"], result["allowed_providers"]

    def test_delete_profile_cleans_global_and_registered_project_allowlists(self):
        name = "codex-old"
        account = self.home / "account"
        if os.name == "nt":
            get_platform().ensure_private_directory(account)
        else:
            account.mkdir(mode=0o700)
        save_global_config(self.paths, GlobalConfig(allowed_providers=["fixture", name, "second"]))
        self.engine.add_auth_profile(name, provider="codex", config_root=account, confirm=True)
        self.engine.registry.register(FakeAdapter(name))
        first = self.engine.init_project(self.project_path, allowed_providers=["second", name, "fixture"])
        other_path = self.projects / "other"
        other_path.mkdir()
        other = self.engine.init_project(other_path, allowed_providers=[name])

        self.assertEqual(self.engine.remove_auth_profile(name, confirm=True), {"name": name, "removed": True})

        config = load_global_config(self.paths)
        self.assertNotIn(name, config.auth_profiles)
        self.assertEqual(config.allowed_providers, ["fixture", "second"])
        self.assertEqual(self.engine.config.allowed_providers, config.allowed_providers)
        self.assertIsNone(self.engine.registry.get_profile(name))
        # Removing a named profile preserves existing registered project rows until
        # routing is explicitly updated (which prunes unknown saved profile IDs).
        self.assertEqual(self.engine.store.get_project(first.project_id).allowed_providers, ["second", name, "fixture"])
        self.assertEqual(self.engine.store.get_project(other.project_id).allowed_providers, [name])
        self.assertTrue(account.is_dir())

    def test_global_routing_prunes_unknown_ids_from_the_saved_allowlist(self):
        old = ["fixture", "codex-old"]
        save_global_config(self.paths, GlobalConfig(allowed_providers=old))
        self.service.verify({"providers": ["fixture", "second"]})

        changes, applied = self.apply_routing({"providers": [*old, "second"]})

        expected = ["fixture", "second"]
        self.assertEqual(changes, {"before": old, "after": expected})
        self.assertEqual(applied, expected)
        self.assertEqual(load_global_config(self.paths).allowed_providers, expected)

    def test_project_routing_prunes_unknown_ids_from_the_saved_allowlist(self):
        old = ["codex-old", "fixture"]
        project = self.engine.init_project(self.project_path, allowed_providers=old)
        self.service.verify({"providers": ["second"]})

        changes, applied = self.apply_routing({"project_id": project.project_id, "add_provider": "second"})

        expected = ["fixture", "second"]
        self.assertEqual(changes, {"before": old, "after": expected})
        self.assertEqual(applied, expected)
        self.assertEqual(self.engine.store.get_project(project.project_id).allowed_providers, expected)

    def test_routing_rejects_explicitly_adding_unknown_ids(self):
        project = self.engine.init_project(self.project_path, allowed_providers=["fixture", "codex-old"])
        save_global_config(self.paths, GlobalConfig(allowed_providers=["fixture", "codex-old"]))

        for request in (
            {"providers": ["fixture", "codex-old", "codex-typo"]},
            {"project_id": project.project_id, "add_provider": "codex-typo"},
            {"project_id": project.project_id, "add_provider": "codex-old"},
        ):
            with self.subTest(request=request), self.assertRaises(OnboardingError) as error:
                self.service.plan(request)
            self.assertEqual((error.exception.status, str(error.exception)), (400, "error.onboarding_provider"))
