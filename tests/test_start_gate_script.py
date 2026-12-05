"""Code strings that run as their own interpreter (`python -I -c`) must be self-contained."""

from __future__ import annotations

import builtins
import os
import subprocess
import sys
import symtable
import unittest
from pathlib import Path

from oksoko.adapters.context import SOURCE_MCP_LAUNCHER, _WRAPPER_MCP_LAUNCHER
from oksoko.platform import _START_GATE
from oksoko.runner import _WINDOWS_START_GATE
from oksoko.telegram_bot import _LAUNCHER as TELEGRAM_LAUNCHER

SEPARATE_INTERPRETER_SOURCES = {
    "platform._START_GATE": _START_GATE,
    "runner._WINDOWS_START_GATE": _WINDOWS_START_GATE,
    "adapters.context.SOURCE_MCP_LAUNCHER": SOURCE_MCP_LAUNCHER,
    "adapters.context._WRAPPER_MCP_LAUNCHER": _WRAPPER_MCP_LAUNCHER,
    "telegram_bot._LAUNCHER": TELEGRAM_LAUNCHER,
}


def undefined_globals(source: str) -> set[str]:
    """Names a script reads as globals but never defines, imports or gets from builtins."""
    top = symtable.symtable(source, "<script>", "exec")
    defined = {symbol.get_name() for symbol in top.get_symbols() if symbol.is_assigned() or symbol.is_imported()}
    defined |= set(dir(builtins))
    missing: set[str] = set()

    def walk(table: symtable.SymbolTable) -> None:
        for symbol in table.get_symbols():
            if (table is top or symbol.is_global()) and symbol.is_referenced() and symbol.get_name() not in defined:
                missing.add(symbol.get_name())
        for child in table.get_children():
            walk(child)

    walk(top)
    return missing


class SeparateInterpreterSourceTests(unittest.TestCase):
    def test_scripts_reference_no_outer_module_names(self) -> None:
        for name, source in SEPARATE_INTERPRETER_SOURCES.items():
            with self.subTest(script=name):
                self.assertEqual(undefined_globals(source), set())

    def test_checker_reports_an_outer_module_name(self) -> None:
        self.assertEqual(undefined_globals("def f():\n    return strip_free_tier_credentials({})\n"),
                         {"strip_free_tier_credentials"})


@unittest.skipUnless(os.name == "posix" and Path("/bin/ps").exists(), "needs POSIX pipes and /bin/ps")
class StartGateDarwinPathTests(unittest.TestCase):
    def test_non_linux_branch_waits_for_the_group_and_returns_the_agent_status(self) -> None:
        # Linux normally takes the /proc branch; force the macOS branch that lists the group with /bin/ps.
        gate_script = "import sys\nsys.platform = 'darwin'\n" + _START_GATE
        gate_read, gate_write = os.pipe()
        ack_read, ack_write = os.pipe()
        try:
            proc = subprocess.Popen(
                [sys.executable, "-I", "-c", gate_script, str(gate_read), str(ack_write), "", "inherit",
                 sys.executable, "-c", "raise SystemExit(7)"],
                pass_fds=(gate_read, ack_write), start_new_session=True,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            os.close(gate_read)
            os.close(ack_write)
            gate_read = ack_write = -1
            os.write(gate_write, b"1")
            self.assertEqual(os.read(ack_read, 1), b"1")
            _, stderr = proc.communicate(timeout=20)
        finally:
            for fd in (gate_read, gate_write, ack_read, ack_write):
                if fd >= 0:
                    os.close(fd)
        self.assertNotIn("NameError", stderr)
        self.assertEqual(proc.returncode, 7, stderr)


if __name__ == "__main__":
    unittest.main()
