"""Private macOS launch profile for OpenCode. No unsandboxed fallback."""

from pathlib import Path

# Paths are parameters, never interpolated into Scheme expressions.
_PROFILE = r"""
(version 1)
(deny default)
(allow process-exec process-fork)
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
(allow network-outbound (remote ip))
(allow network-bind network-inbound (local ip "localhost:*"))
"""
_WORK = '(allow file-read* (subpath (param "WORK")))'
_WRITE = '(allow file-write* (subpath (param "WORK")))'
_EXCLUDE = r"""
(deny file-read-data file-write* (require-all (subpath (param "WORK"))
  (regex #"/([.]opencode|opencode[.]jsonc?|[.]git)(/|$)")))
"""


def command(binary: str, args: list[str], private: Path, workspace: Path | None = None,
            write: bool = False) -> list[str]:
    home = str(private.resolve(strict=True))
    executable = str(Path(binary).resolve(strict=True))
    profile = _PROFILE
    params = ["-D", "CLI=" + executable, "-D", "PRIVATE=" + home]
    if workspace is not None:
        root = workspace.resolve(strict=True)
        if len(root.parts) < 4 or root.is_relative_to(home) or Path(home).is_relative_to(root):
            raise ValueError("Unsafe OpenCode workspace")
        params.extend(["-D", "WORK=" + str(root)])
        profile += _WORK + (_WRITE if write else "") + _EXCLUDE
    elif write:
        raise ValueError("Missing OpenCode workspace")
    return ["/usr/bin/env", "-i", "HOME=" + home, "TMPDIR=" + home + "/",
            "PATH=/usr/bin:/bin", "LANG=en_US.UTF-8", "OPENCODE_CONFIG_PROJECT_DISABLE=1",
            "OPENCODE_DISABLE_AUTOUPDATE=1", "OPENCODE_DISABLE_CLAUDE_CODE=1",
            "/usr/bin/sandbox-exec", *params, "-p", profile, executable, *args]
