"""Private local transport for sign-in across independent CLI invocations."""

from __future__ import annotations

import http.client
import http.server
import json
import os
import re
import secrets
import stat
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from oksoko.auth_flow import AuthFlowError, AuthFlowService, FLOW_ID, _control, _private_directory
from oksoko.config import OksokoPaths, global_config_lock
from oksoko.core import OksokoEngine
from oksoko.platform import get_platform
from oksoko.web import LOOPBACK, SIGNIN_PATH, RequestError, _PanelHandler, _PanelSessions

_IDLE_SECONDS = 600


class _SigninHandler(_PanelHandler):
    def do_GET(self) -> None:
        self._api()

    def _api(self) -> None:
        try:
            self._authenticate()
            _control(self.server.engine)
            if self.path != SIGNIN_PATH and not self.path.startswith(SIGNIN_PATH + "/"):
                raise RequestError(404, "error.page_missing")
            status, payload = self._signin_api(self.path, include_outcome=False)
        except AuthFlowError as exc:
            status, payload = exc.status, {"error": str(exc)}
        except RequestError as exc:
            status, payload = exc.status, {"error": "Sign-in request was rejected"}
        except Exception:
            status, payload = 400, {"error": "Sign-in request was rejected"}
        else:
            self.server.last_request = time.monotonic()
        self._json(status, payload)


class _SigninBroker(http.server.HTTPServer):
    timeout = 0.5

    def __init__(self, engine: OksokoEngine) -> None:
        super().__init__((LOOPBACK, 0), _SigninHandler)
        self.host = f"{LOOPBACK}:{self.server_port}"
        self.origin = f"http://{self.host}"
        self.token = secrets.token_hex(32)
        self.sessions = _PanelSessions()
        self.engine = engine
        self.auth_flows = AuthFlowService(engine)
        self.last_request = time.monotonic()

    def handle_error(self, request, client_address) -> None:
        pass


def _descriptor(paths: OksokoPaths) -> Path:
    return paths.locks_dir / "signin" / "broker" / "endpoint.json"


def _endpoint(path: Path) -> tuple[int, str] | None:
    platform = get_platform()
    try:
        fd = platform.open_nofollow(path, os.O_RDONLY, nonblocking=True)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as file:
        info = os.fstat(file.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or not platform.verify_private_path(path, info, mode=0o600)):
            raise AuthFlowError("The local sign-in endpoint is not private")
        try:
            descriptor = json.loads(file.read(256))
            port, token = descriptor["port"], descriptor["key"]
        except (ValueError, TypeError, KeyError):
            raise AuthFlowError("The local sign-in endpoint is invalid") from None
        if type(port) is not int or not 1 <= port <= 65535 or not isinstance(token, str) or not re.fullmatch(
            r"[0-9a-f]{64}", token
        ):
            raise AuthFlowError("The local sign-in endpoint is invalid")
        return port, token


def _call(endpoint: tuple[int, str], method: str, path: str, data: dict | None = None) -> tuple[int, dict]:
    port, token = endpoint
    connection = http.client.HTTPConnection(LOOPBACK, port, timeout=6)
    headers = {"Authorization": f"Bearer {token}", "Origin": f"http://{LOOPBACK}:{port}"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    try:
        connection.request(method, path, body=json.dumps(data) if data is not None else None, headers=headers)
        response = connection.getresponse()
        return response.status, json.loads(response.read(8192))
    finally:
        connection.close()


def _live_endpoint(path: Path) -> tuple[int, str] | None:
    endpoint = _endpoint(path)
    if endpoint is not None:
        try:
            # An authenticated, unknown ID provides a read-only liveness check.
            status, _ = _call(endpoint, "GET", f"{SIGNIN_PATH}/{'0' * 32}")
            if status == 404:
                return endpoint
        except (OSError, ValueError, http.client.HTTPException):
            pass
    return None


def run_signin_command(
    engine: OksokoEngine, action: str, *, provider: str | None = None, profile: str | None = None,
    flow_id: str | None = None,
) -> dict:
    _control(engine)
    path = _descriptor(engine.paths)
    if action == "start":
        with global_config_lock(engine.paths):
            _private_directory(path.parent.parent)
            _private_directory(path.parent)
            endpoint = _live_endpoint(path)
            if endpoint is None:
                paths = engine.paths
                options = ({"creationflags": subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP}
                           if os.name == "nt" else {"start_new_session": True})
                env = dict(os.environ)
                package_root = str(Path(__file__).resolve().parent.parent)
                existing_pp = env.get("PYTHONPATH")
                env["PYTHONPATH"] = package_root if not existing_pp else f"{package_root}{os.pathsep}{existing_pp}"
                try:
                    child = subprocess.Popen(
                        [sys.executable, "-m", "oksoko.auth_broker", str(paths.config_dir), str(paths.data_dir),
                         str(paths.state_dir)],
                        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                        shell=False, env=env, **options,
                    )
                except OSError:
                    raise AuthFlowError("Could not launch the local sign-in service", 503) from None
                threading.Thread(target=child.wait, daemon=True).start()
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    endpoint = _live_endpoint(path)
                    if endpoint is not None or child.poll() is not None:
                        break
                    time.sleep(0.025)
            if endpoint is None:
                raise AuthFlowError("Local sign-in service did not start", 503)
        method, target = "POST", SIGNIN_PATH
        data = {"provider": provider, **({"profile": profile} if profile is not None else {})}
    else:
        if flow_id is None or not FLOW_ID.fullmatch(flow_id):
            raise AuthFlowError("Unknown sign-in flow", 404)
        _private_directory(path.parent.parent) if path.parent.parent.exists() else None
        _private_directory(path.parent) if path.parent.exists() else None
        endpoint = _endpoint(path)
        if endpoint is None:
            raise AuthFlowError("Local sign-in service is unavailable", 404)
        method = "GET" if action == "status" else "DELETE"
        target, data = f"{SIGNIN_PATH}/{flow_id}", None
    try:
        status, payload = _call(endpoint, method, target, data)
    except (OSError, ValueError, http.client.HTTPException):
        raise AuthFlowError("Local sign-in service is unavailable", 503) from None
    if status >= 400:
        raise AuthFlowError("Local sign-in request was rejected", status)
    if not isinstance(payload, dict) or payload.keys() != {"flow_id", "state", "url", "code", "expires_at"}:
        raise AuthFlowError("Local sign-in response was invalid", 503)
    return payload


def _serve(paths: OksokoPaths) -> None:
    path = _descriptor(paths)
    platform = get_platform()
    _private_directory(path.parent)
    with platform.directory_lock(path.parent), _SigninBroker(OksokoEngine(paths=paths)) as server:
        fd, temp = tempfile.mkstemp(dir=path.parent, prefix=".endpoint-")
        try:
            with os.fdopen(fd, "w", encoding="ascii") as out:
                json.dump({"port": server.server_port, "key": server.token}, out)
            if platform.os_family == "windows":
                platform.verified_acl(Path(temp))
            os.replace(temp, path)
            while time.monotonic() < server.last_request + _IDLE_SECONDS:
                server.handle_request()
        finally:
            server.auth_flows.shutdown()
            path.unlink(missing_ok=True)
            Path(temp).unlink(missing_ok=True)


if __name__ == "__main__":
    try:
        config_dir, data_dir, state_dir = map(Path, sys.argv[1:])
        _serve(OksokoPaths(config_dir, data_dir, state_dir))
    except Exception:
        raise SystemExit(1) from None
