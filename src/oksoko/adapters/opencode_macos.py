"""Private macOS launch profile for OpenCode. No unsandboxed fallback."""

import os
import platform
import sys
from pathlib import Path


def native_arm64(target: Path) -> bool:
    """Only use the verified native CLI format, never a launcher script."""
    if sys.platform != "darwin" or platform.machine() != "arm64" or not target.is_file():
        return False
    with target.open("rb") as source:
        return source.read(8) == bytes.fromhex("cffaedfe0c000001")


# Paths are parameters, never interpolated into Scheme expressions.
_PROFILE = r"""
(version 1)
(deny default)
(allow process-fork)
; Child images also need the file-map-executable grant below.
(allow process-exec (literal (param "CLI")) (subpath "/usr/bin") (subpath "/bin")
  (subpath "/System") (subpath "/usr/lib"))
(allow signal process-info* (target self))
(allow sysctl-read)
(allow file-read-metadata)
; dyld needs the root directory itself. This literal grants nothing beneath it.
(allow file-read-data (literal "/"))
(allow file-read* file-map-executable
  (subpath "/System") (subpath "/usr/lib") (subpath "/usr/bin")
  (subpath "/usr/share") (subpath "/bin") (subpath "/sbin")
  (literal "/private/etc/hosts") (literal "/private/etc/resolv.conf")
  (subpath "/private/etc/ssl") (subpath "/private/var/db/timezone")
  (literal "/dev/random") (literal "/dev/urandom") (literal "/dev/zero")
  (literal (param "CLI")))
(allow file-read* file-write* (literal "/dev/null") (subpath (param "PRIVATE")))
(allow mach-lookup
  (global-name "com.apple.trustd")
  (global-name "com.apple.trustd.agent")
  (global-name "com.apple.SystemConfiguration.configd")
  (global-name "com.apple.system.opendirectoryd.libinfo")
  (global-name "com.apple.dnssd.service"))
; Provider HTTPS and local communication with the private server.
(allow network-outbound (remote tcp "*:443") (remote tcp "127.0.0.1:*") (remote tcp "localhost:*") (remote udp "*:53"))
(allow network-bind network-inbound (local ip "localhost:*"))
"""
_WORK = '(allow file-read* (subpath (param "WORK")))'
_WRITE = '(allow file-write* (subpath (param "WORK")))'
_EXCLUDE = r"""
(deny file-read-data file-write* (require-all (subpath (param "WORK"))
  (regex #"^/.*/([.][Oo][Pp][Ee][Nn][Cc][Oo][Dd][Ee]|[Oo][Pp][Ee][Nn][Cc][Oo][Dd][Ee][.][Jj][Ss][Oo][Nn][Cc]?|[.][Gg][Ii][Tt])(/.*)?$")))
"""


def command(binary: str, args: list[str], private: Path, workspace: Path | None = None,
            write: bool = False) -> list[str]:
    if not os.access("/usr/bin/sandbox-exec", os.X_OK):
        raise OSError("macOS sandbox-exec unavailable")
    home = str(private.resolve(strict=True))
    if not private.is_dir() or private.stat().st_uid != os.getuid() or private.stat().st_mode & 0o077:
        raise ValueError("OpenCode requires a private directory")
    executable = str(Path(binary).resolve(strict=True))
    profile = _PROFILE
    params = ["-D", "CLI=" + executable, "-D", "PRIVATE=" + home]
    if workspace is not None:
        root = workspace.resolve(strict=True)
        if len(root.parts) < 4 or root.is_relative_to(home) or Path(home).is_relative_to(root):
            raise ValueError("Unsafe OpenCode workspace")
        params.extend(["-D", "WORK=" + str(root)])
        user = Path.home().resolve()
        if (user.is_relative_to(root) or Path(executable).is_relative_to(root)
                or any(root.is_relative_to(user / name) for name in (
                    ".opencode", ".config/opencode", ".local/share/opencode",
                ))):
            raise ValueError("OpenCode workspace overlaps private state")
        profile += _WORK + (_WRITE if write else "") + _EXCLUDE
    elif write:
        raise ValueError("Missing OpenCode workspace")
    return ["/usr/bin/env", "-i", "HOME=" + home, "TMPDIR=" + home + "/",
            "PATH=/usr/bin:/bin", "LANG=en_US.UTF-8", "OPENCODE_CONFIG_PROJECT_DISABLE=1",
            "OPENCODE_DISABLE_AUTOUPDATE=1", "OPENCODE_DISABLE_CLAUDE_CODE=1",
            "/usr/bin/sandbox-exec", *params, "-p", profile, executable, *args]
