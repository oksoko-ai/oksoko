"""Linux candidate checkout, simulated client files, no services or real accounts."""

import json
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(sys.platform == "linux" and shutil.which("git"), "Linux shell installer with Git")
class OfflineFirstInstall(unittest.TestCase):
    def test_install_demo_and_simulated_codex_access(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        home, tmp, tools = root / "new user", root / "tmp", root / "bin"
        for directory in (home, tmp, tools):
            directory.mkdir(mode=0o700)
        for name in "bash uname dirname mkdir mktemp chmod rm sed mv git".split():
            (tools / name).symlink_to(shutil.which(name))
        env = {"HOME": str(home), "TMPDIR": str(tmp), "PATH": str(tools),
               "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0"}

        def run(*args):
            result = subprocess.run(args, cwd=home, env=env, text=True, capture_output=True,
                                    stdin=subprocess.DEVNULL, timeout=90)
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout

        # Copies keep the installer's realpath-pinned interpreter inside the empty venv.
        run(sys.executable, "-I", "-B", "-m", "venv", "--without-pip", "--copies", root / "python")
        (tools / "python3").symlink_to(root / "python/bin/python3")
        source = home / "oksoko"
        wrapper = home / ".local/bin/oksoko"
        # Only the fixture's files and executable namespace are inspected here.
        before = {
            "home_entries": list(home.iterdir()),
            "source": source.exists(),
            "wrapper": wrapper.exists(),
            "package": run("python3", "-I", "-B", "-c",
                           "import importlib.util; print(importlib.util.find_spec('oksoko'))").strip(),
            "commands": [name for name in ("oksoko", "codex", "claude", "agy", "systemctl")
                         if shutil.which(name, path=env["PATH"])],
            "state": [name for name in (".config/oksoko", ".local/share/oksoko", ".local/state/oksoko",
                                        ".codex", ".agents", ".claude", ".claude.json", ".gemini",
                                        ".config/systemd/user", ".local/share/applications/oksoko.desktop")
                      if (home / name).exists()],
        }
        self.assertEqual(before, dict(home_entries=[], source=False, wrapper=False,
                                      package="None", commands=[], state=[]))

        (source / "scripts").mkdir(parents=True)
        shutil.copyfile(ROOT / "scripts/install.sh", source / "scripts/install.sh")
        for folder in ("src/oksoko", "skills/oksoko"):
            shutil.copytree(ROOT / folder, source / folder, ignore=shutil.ignore_patterns("__pycache__"))
        output = run("bash", source / "scripts/install.sh")
        self.assertIsNone(shutil.which("oksoko", path=env["PATH"]))
        hint = '"$HOME"/.local/bin/oksoko integrate --audit'
        self.assertIn(f"Run '{hint}'", output)
        audit = json.loads(run("bash", "-c", hint + " --json"))
        self.assertTrue(audit["profiles"])
        for profile in audit["profiles"]:
            self.assertEqual(profile["mcp"]["status"], "missing")
            self.assertTrue(all(skill["status"] == "missing" for skill in profile["skills"]))
        setup = json.loads(run(wrapper, "--json", "setup", "check"))
        self.assertEqual(setup["provider_checks"]["authentication"], "unchecked")
        demo = json.loads(run(wrapper, "try", "--json"))
        self.assertIs(demo["simulated"], True)
        self.assertEqual(demo["task"]["status"], "succeeded")
        self.assertFalse((home / ".codex").exists())

        config = home / ".codex/config.toml"
        for mode in ("skill_only", "multi_project_readonly", "multi_project_workflows"):
            with self.subTest(mode=mode):
                args = (wrapper, "integrate", "--apply", "--profiles", "codex", "--mode", mode, "--json")
                previous = config.read_bytes() if config.exists() else None
                self.assertFalse(json.loads(run(*args))["applied"])
                self.assertEqual(config.read_bytes() if config.exists() else None, previous)
                self.assertTrue(json.loads(run(*args, "--confirm"))["applied"])
                self.assertTrue((home / ".codex/skills/oksoko/SKILL.md").is_file())
                if mode == "skill_only":
                    self.assertFalse(config.exists())
                    continue
                server = tomllib.loads(config.read_text())["mcp_servers"]["oksoko"]
                self.assertEqual(server["command"], str(wrapper))
                self.assertIn("--multi-project", server["args"])
                self.assertEqual("--read-only" in server["args"], mode == "multi_project_readonly")
                self.assertEqual("--external-workflows" in server["args"], mode == "multi_project_workflows")
        self.assertFalse((home / ".config/systemd/user/oksoko-panel.service").exists())
