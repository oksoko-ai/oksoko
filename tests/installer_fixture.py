"""Provide a deterministic interpreter lookup for shell installer tests."""

import os
import sys
from pathlib import Path


def installer_path(root: Path) -> str:
    """Expose the suite interpreter under the installer's python3 command name."""
    bin_dir = root / "installer-python"
    bin_dir.mkdir()
    (bin_dir / "python3").symlink_to(Path(sys.executable).resolve(strict=True))
    return os.pathsep.join((str(bin_dir), os.defpath))
