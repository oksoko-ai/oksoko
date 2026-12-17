"""Regressions for OpenCode model discovery and final JSONL output."""

import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from oksoko.adapters import OpenCodeAdapter
from oksoko.adapters.opencode import _MODELS_PROBE_TIMEOUT_SECONDS, OpenCodeRunCapabilities
from oksoko.runner import ProcessResult


MODELS = (
    "opencode/big-pickle",
    "opencode/deepseek-v4.1-flash-free",
    "opencode/flint-v1.1-free",
    "opencode/hy4-flash-free",
    "opencode/iceman-free",
    "opencode/mimo-v2.6-flash-free",
    "opencode/nemotron-3.5-lightning-free",
    "opencode/nemotron-3.5-super-vl-free",
    "opencode/seaglass-alpha-free",
    "opencode/subq-savant-1.4-free",
    "opencode/tidepool-alpha-free",
    "opencode/tinsel-alpha-free",
)


class OpenCodeV068ModelTests(unittest.TestCase):
    def test_discovers_only_provider_free_models_from_home_install_outside_path(self):
        with TemporaryDirectory() as temporary:
            home = Path(temporary)
            binary = home / ".opencode" / "bin" / ("opencode.exe" if os.name == "nt" else "opencode")
            binary.parent.mkdir(parents=True)
            binary.touch(mode=0o700)
            adapter = OpenCodeAdapter()
            output = "\n".join((*MODELS, "other/provider-free", "opencode/paid-model", "noise-opencode/model-free"))
            # The fixture models a 1.x CLI whose `run --help` lists --pure (v0.7.6 isolation preflight).
            with patch.dict(os.environ, {"HOME": str(home), "PATH": ""}, clear=True), \
                    patch("oksoko.adapters.opencode.probe_run_capabilities",
                          return_value=OpenCodeRunCapabilities("compatible", "1.19.6")), \
                    patch("oksoko.adapters.opencode.run_probe_cmd", return_value=(0, output, "")) as probe:
                found = adapter._find_binary()
                self.assertEqual(found, str(binary))
                models = adapter.discover_free_models()

            self.assertEqual(models, tuple(sorted(model for model in MODELS if model.endswith("-free"))))
            self.assertEqual(probe.call_count, 1)
            args, kwargs = probe.call_args
            self.assertEqual(args[0], [str(binary.resolve()), "models"])
            # The preflight and the catalog read share one deadline.
            self.assertLessEqual(kwargs["timeout"], _MODELS_PROBE_TIMEOUT_SECONDS)
            self.assertGreaterEqual(kwargs["timeout"], 20)
            self.assertNotEqual(kwargs["cwd"], home)

    def test_concatenates_all_parts_of_the_final_assistant_message(self):
        events = [
            {"type": "text", "part": {"type": "text", "text": "I will inspect the project."}},
            {"type": "step_finish", "part": {"type": "step-finish", "reason": "tool-calls"}},
            {"type": "tool_use", "part": {"type": "tool"}},
            {"type": "step_start"},
            {"type": "text", "part": {"type": "text", "text": "The result is "}},
            {"type": "text", "part": {"type": "text", "text": "complete."}},
            {"type": "step_finish", "part": {"type": "step-finish", "reason": "stop"}},
        ]
        proc = ProcessResult(0, "\n".join(json.dumps(event) for event in events), "", False, False, 0, 1)

        result = OpenCodeAdapter().parse_output(proc)

        self.assertTrue(result.ok, result.error_message)
        self.assertEqual(result.output_text, "The result is complete.")

    def test_stream_without_terminal_event_is_rejected(self):
        events = [
            {"type": "text", "part": {"type": "text", "text": "Partial answer."}},
        ]
        proc = ProcessResult(0, "\n".join(json.dumps(event) for event in events), "", False, False, 0, 1)

        result = OpenCodeAdapter().parse_output(proc)

        self.assertFalse(result.ok)
        self.assertEqual(result.output_text, "")
        self.assertEqual(result.error_message, "Missing or invalid terminal result")


if __name__ == "__main__":
    unittest.main()
