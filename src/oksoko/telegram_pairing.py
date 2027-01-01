"""Private Telegram pairing and lifecycle control for an Oksoko home."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import socket
import stat
import subprocess
import sys
import threading
import time
import unicodedata
from dataclasses import dataclass, field, replace
from typing import Any, Callable

from oksoko.config import OksokoPaths, resolve_paths
from oksoko.platform import WindowsPlatform, get_platform
from oksoko.setup_wizard import (
    BOT_TOKEN, TELEGRAM_TIMEOUT, TelegramRequestError, telegram_get_me, telegram_request,
)
from oksoko.telegram_bot import (
    BotConfig, BotError, _state_dir, _telegram_lock, _write_lock_owner,
    config_path, load_config, oksoko_argv, safe_text, save_config,
)

PAIRING_PROMPT = "Oksoko'da onay bekleniyor. Bilgisayardaki panelden onaylayın."
_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_COMMAND = re.compile(r"/start\s+([a-z0-9]{4})-?([a-z0-9]{4})", re.IGNORECASE | re.ASCII)
_USERNAME = re.compile(r"[A-Za-z0-9_]{1,32}")
_CONFLICT = "Another Telegram client is receiving updates for this bot."
_CLOCK_TOLERANCE_SECONDS = 120  # The clock of this computer can run ahead of the time in a message.
_ACTIVE = {"waiting", "candidate"}
_BRIDGE_LOCK = "pairing.lock"
_BRIDGE_MAX = 8192


def is_pairing_command(text: str) -> bool:
    return _COMMAND.fullmatch(text.strip()) is not None


def _digest(code: str) -> bytes:
    return hashlib.sha256(code.replace("-", "").upper().encode("ascii")).digest()


def _user_id(value: Any) -> bool:
    return type(value) is int and 0 < value < 2**52


def _name(value: Any, token: str) -> str:
    if not isinstance(value, str):
        return ""
    clean = "".join(char for char in value if not unicodedata.category(char).startswith("C")
                    or char.isspace())
    return safe_text(" ".join(clean.split()), 128, scrub=(token,))


def _username(value: Any) -> str:
    return value if isinstance(value, str) and _USERNAME.fullmatch(value) else ""


def _error(message: str) -> dict:
    return {"ok": False, "message": message}


def _read_lock_record(paths: OksokoPaths, name: str) -> bytes:
    platform = get_platform()
    path = _state_dir(paths) / name
    fd = platform.open_nofollow(path, os.O_RDONLY, nonblocking=True)
    with os.fdopen(fd, "rb", buffering=0) as handle:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or not platform.verify_private_path(path, info, 0, mode_mask=0o077)):
            raise BotError("Unsafe Telegram lock file")
        handle.seek(1)
        return handle.read(256).strip()


def _lock_owner(paths: OksokoPaths) -> tuple[bool, int | None, str]:
    """Treat a held lock as authoritative, including locks from older bots."""
    try:
        with _telegram_lock(paths, create=False):
            return False, None, "process"
    except FileNotFoundError:
        return False, None, "process"
    except BlockingIOError:
        try:
            raw_pid, manager = _read_lock_record(paths, "bot.lock").decode("ascii").split()
            pid = int(raw_pid)
            if pid > 0 and get_platform().is_pid_alive(pid):
                return True, pid, manager
        except (BotError, OSError, ValueError):
            pass
        return True, None, "process"


def telegram_process_manager() -> str:
    if os.environ.get("OKSOKO_TELEGRAM_CONTROLLER") == "1":
        return "process"
    platform = get_platform()
    if platform.service_manager == "systemd" and os.environ.get("INVOCATION_ID"):
        return "systemd"
    if platform.service_manager == "launchd" and (
        os.environ.get("LAUNCH_JOBKEY_LABEL") or os.environ.get("XPC_SERVICE_NAME", "0") != "0"
    ):
        return "launchd"
    if isinstance(platform, WindowsPlatform):
        from oksoko.windows_services import WindowsServiceError, service_status

        try:
            if service_status("bot") == "running":
                return "schtasks"
        except (OSError, ValueError, WindowsServiceError):
            pass
    return "process"


def _signature(token: str, label: bytes, payload: bytes) -> bytes:
    return hmac.digest(token.encode(), label + payload, "sha256").hex().encode("ascii")


def _frame(connection: socket.socket) -> bytes:
    """Read one bounded line with a deadline even for a peer sending slowly."""
    deadline = time.monotonic() + 0.5
    data = bytearray()
    while len(data) < _BRIDGE_MAX:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        connection.settimeout(remaining)
        chunk = connection.recv(min(4096, _BRIDGE_MAX - len(data)))
        if not chunk:
            break
        line, end, _ = chunk.partition(b"\n")
        data.extend(line)
        if end:
            return bytes(data)
    return b""


def forward_pairing(paths: OksokoPaths, token: str, chat_type: str, chat_id: int,
                    from_id: int, text: str, display_name: str, username: str | None,
                    message_date: int | None = None) -> dict | None:
    """Forward a pairing attempt from a separate bot process over authenticated loopback."""
    if chat_type != "private" or not _user_id(from_id) or type(chat_id) is not int or chat_id != from_id:
        return None
    if not is_pairing_command(text):
        return None
    try:
        port, pairing_id = _read_lock_record(paths, _BRIDGE_LOCK).decode("ascii").split()
        fields = [pairing_id, _digest(text.strip().split()[1]).hex(),
                  from_id, _name(display_name, token), _username(username)]
        if message_date is not None:
            fields.append(message_date)
        payload = json.dumps(fields).encode()
        request = _signature(token, b"pairing request ", payload) + b" " + payload
        with socket.create_connection(("127.0.0.1", int(port)), timeout=0.5) as connection:
            connection.sendall(request + b"\n")
            if hmac.compare_digest(_frame(connection), _signature(token, b"pairing accepted ", payload)):
                return {"message": PAIRING_PROMPT}
    except (BotError, OSError, OverflowError, ValueError):
        pass
    return None


@dataclass
class _Session:
    id: str
    token: str = field(repr=False)
    code_hash: bytes = field(repr=False)
    started_at: float
    expires_at: float
    deadline: float
    state: str = "waiting"
    attempts: int = 0
    candidate: dict | None = None
    message: str | None = None
    stop_waiting: threading.Event = field(default_factory=threading.Event, repr=False)
    expiry: threading.Timer | None = field(default=None, repr=False)


class TelegramPairingManager:
    """Manage one active pairing, bound to a Telegram bot and an Oksoko home."""

    def __init__(
        self, paths: OksokoPaths | None = None, *,
        get_me: Callable[[str, float], Any] | None = None,
        request: Callable[..., Any] | None = None,
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
        poll: bool = True,
    ) -> None:
        self.paths = paths or resolve_paths()
        self._get_me = get_me if get_me is not None else (
            lambda token, timeout: telegram_get_me(token, timeout, include_identity=True)
        )
        self._request = request if request is not None else telegram_request
        self._clock = clock
        self._monotonic = monotonic
        self._poll = poll
        self._lock = threading.RLock()
        self._session: _Session | None = None
        self._receivers: set[threading.Thread] = set()
        self._closed = False
        self._slot_key = secrets.token_bytes(32)
        self._next_test = float("-inf")

    def verify_token(self, token: str) -> dict:
        if not isinstance(token, str) or not BOT_TOKEN.fullmatch(token):
            return _error("Invalid Telegram bot token.")
        try:
            identity = self._get_me(token, TELEGRAM_TIMEOUT)
        except Exception:
            return _error("Could not verify the Telegram bot token.")
        if not isinstance(identity, dict) or not (username := _username(identity.get("username"))):
            return _error("Could not verify the Telegram bot token.")
        return {"ok": True, "bot_username": username, "bot_name": _name(identity.get("first_name"), token)}

    def start_pairing(self, token: str | None = None, *, bot_username: str | None = None,
                      ttl_seconds: int = 300) -> dict:
        if type(ttl_seconds) is not int or not 0 < ttl_seconds <= threading.TIMEOUT_MAX:
            return _error("Invalid Telegram pairing lifetime.")
        if token is None:
            try:
                token = load_config(self.paths).token
            except (BotError, OSError, ValueError):
                return _error("A Telegram bot token is required.")
        if not isinstance(token, str) or not BOT_TOKEN.fullmatch(token):
            return _error("Invalid Telegram bot token.")
        if bot_username is None:
            identity = self.verify_token(token)
            if not identity["ok"]:
                return identity
            bot_username = identity["bot_username"]
        if not _username(bot_username):
            return _error("Invalid Telegram bot username.")

        bits = secrets.randbits(40)
        raw_code = "".join(_ALPHABET[(bits >> shift) & 31] for shift in range(35, -1, -5))
        code = raw_code[:4] + "-" + raw_code[4:]
        with self._lock:
            if self._closed:
                return _error("Telegram pairing is closed.")
            if self._session is not None and self._session.state in _ACTIVE:
                self._finish(self._session, "cancelled")
            now = self._clock()
            session = _Session(secrets.token_urlsafe(18), token, _digest(code), now,
                               now + ttl_seconds, self._monotonic() + ttl_seconds)
            self._session = session
            session.expiry = threading.Timer(ttl_seconds, self._expire, args=(session,))
            session.expiry.daemon = True
            session.expiry.start()
            if self._poll:
                # The worker acquires the same lock as bot run before calling getUpdates.
                receiver = threading.Thread(target=self._receive, args=(session,),
                                            name="oksoko-telegram-pairing", daemon=True)
                self._receivers = {thread for thread in self._receivers if thread.is_alive()}
                self._receivers.add(receiver)
                receiver.start()
            return {**self._view(session), "code": code, "deep_link": f"https://t.me/{bot_username}?start={code}"}

    def shutdown(self) -> None:
        with self._lock:
            self._closed = True
            session = self._session
            if session is not None and session.state in _ACTIVE:
                self._finish(session, "cancelled")
            receivers = tuple(self._receivers)
            self._receivers.clear()
        for receiver in receivers:
            receiver.join()
        if session is not None and session.expiry is not None:
            session.expiry.join()

    def _finish(self, session: _Session, state: str, message: str | None = None) -> None:
        session.state = state
        session.message = message
        session.token = ""
        session.code_hash = b""
        session.candidate = None
        session.stop_waiting.set()
        if session.expiry is not None:
            session.expiry.cancel()

    def _expire(self, session: _Session) -> None:
        with self._lock:
            if session.state in _ACTIVE:
                self._finish(session, "expired")

    def _refresh(self, session: _Session) -> None:
        if (self._clock() >= session.expires_at or self._monotonic() >= session.deadline):
            self._expire(session)

    def _view(self, session: _Session, *, include_expert: bool = False) -> dict:
        payload = {"id": session.id, "state": session.state, "expires_at": session.expires_at}
        if session.candidate is not None:
            payload["candidate"] = {key: value for key, value in session.candidate.items()
                                    if key != "user_id" or include_expert is True}
        if session.message is not None:
            payload["message"] = session.message
        return payload

    def _find(self, pairing_id: str) -> _Session | None:
        session = self._session
        if session is not None and session.id == pairing_id:
            self._refresh(session)
            return session
        return None

    def _match(self, session: _Session, digest: bytes, user_id: int,
               display_name: str, username: str | None, message_date: int | None = None) -> dict | None:
        with self._lock:
            self._refresh(session)
            if session.state != "waiting":
                return None
            if type(message_date) is int and message_date < int(session.started_at) - _CLOCK_TOLERANCE_SECONDS:
                return None
            if not hmac.compare_digest(session.code_hash, digest):
                session.attempts += 1
                if session.attempts >= 5:
                    self._finish(session, "expired", "Too many incorrect pairing attempts.")
                return None
            session.candidate = {"user_id": user_id, "display_name": _name(display_name, session.token),
                                 "username": _username(username)}
            session.code_hash = b""
            session.state = "candidate"
            session.stop_waiting.set()
            return {"message": PAIRING_PROMPT}

    def handle_incoming_message(self, chat_type: str, chat_id: int, from_id: int,
                                text: str, display_name: str, username: str | None,
                                message_date: int | None = None) -> dict | None:
        if chat_type != "private" or not _user_id(from_id) or type(chat_id) is not int or chat_id != from_id:
            return None
        match = _COMMAND.fullmatch(text.strip()) if isinstance(text, str) else None
        with self._lock:
            if match and self._session is not None:
                return self._match(self._session, _digest("".join(match.groups())), from_id,
                                   display_name, username, message_date)
        return None

    def get_pairing(self, pairing_id: str, *, include_expert: bool = False) -> dict:
        with self._lock:
            session = self._find(pairing_id)
            return self._view(session, include_expert=include_expert) if session else {"state": "not_found"}

    def cancel_pairing(self, pairing_id: str) -> dict:
        return self.confirm_pairing(pairing_id, approve=False)

    def confirm_pairing(self, pairing_id: str, *, approve: bool, acknowledged: bool = True,
                        paths: OksokoPaths | None = None) -> dict:
        with self._lock:
            session = self._find(pairing_id)
            if session is None:
                return {"state": "not_found"}
            if not approve and session.state in _ACTIVE:
                self._finish(session, "cancelled")
            if not approve or session.state != "candidate":
                return self._view(session)
            if acknowledged is not True:
                return {**self._view(session), **_error("Acknowledge the Telegram encryption notice to continue.")}

            paths = paths or self.paths
            user_id = session.candidate["user_id"]
            try:
                with _telegram_lock(paths, name="telegram-config.lock"):
                    if os.path.lexists(config_path(paths)):
                        previous = load_config(paths)
                        if previous.token != session.token:
                            busy, _, manager = _lock_owner(paths)
                            if busy and manager != "pairing":
                                return {**self._view(session),
                                        **_error("Stop the running Telegram bot to change its token.")}
                        users = tuple(dict.fromkeys((*previous.allowed_user_ids, user_id)))
                        config = replace(previous, token=session.token, allowed_user_id=users[0],
                                         additional_user_ids=users[1:])
                    else:
                        config = BotConfig(session.token, user_id)
                    save_config(paths, config)
            except (BotError, OSError, ValueError, AttributeError):
                return {**self._view(session), **_error("Could not save the Telegram configuration.")}
            self._finish(session, "configured")
            return self._view(session)

    def _slot(self, paths: OksokoPaths, user_id: int) -> str:
        return hmac.digest(self._slot_key, f"{paths.config_dir}\0{user_id}".encode(), "sha256").hex()

    def list_members(self, paths: OksokoPaths | None = None, *, include_expert: bool = False) -> list[dict]:
        paths = paths or self.paths
        try:
            config = load_config(paths)
        except (BotError, OSError, ValueError, AttributeError):
            return []
        members = [{"slot_id": self._slot(paths, user_id)} for user_id in config.allowed_user_ids]
        if include_expert is True:
            for member, user_id in zip(members, config.allowed_user_ids):
                member["user_id"] = user_id
        return members

    def remove_member(self, slot_id: str, paths: OksokoPaths | None = None) -> dict:
        paths = paths or self.paths
        try:
            with _telegram_lock(paths, name="telegram-config.lock"):
                config = load_config(paths)
                remaining = tuple(uid for uid in config.allowed_user_ids if self._slot(paths, uid) != slot_id)
                if remaining == config.allowed_user_ids:
                    return _error("Telegram member was not found.")
                owner = remaining[0] if remaining else None
                save_config(paths, replace(config, allowed_user_id=owner, additional_user_ids=remaining[1:]))
        except (BotError, OSError, ValueError, AttributeError):
            return _error("Could not update the Telegram configuration.")
        return {"ok": True}

    def send_test_message(self, paths: OksokoPaths | None = None, *,
                          token: str | None = None, user_id: int | None = None) -> dict:
        paths = paths or self.paths
        if token is None or user_id is None:
            try:
                config = load_config(paths)
            except (BotError, OSError, ValueError, AttributeError):
                return _error("A Telegram bot token and recipient are required.")
            if token is None and user_id is not None and user_id not in config.allowed_user_ids:
                return _error("Telegram recipient is not an approved member.")
            token = config.token if token is None else token
            user_id = config.allowed_user_id if user_id is None else user_id
        if not isinstance(token, str) or not BOT_TOKEN.fullmatch(token) or not _user_id(user_id):
            return _error("A valid Telegram bot token and recipient are required.")
        with self._lock:
            now = self._monotonic()
            if now < self._next_test:
                return _error("Wait a few seconds before sending another Telegram test message.")
            self._next_test = now + 5
        try:
            result = self._request(token, "sendMessage", TELEGRAM_TIMEOUT,
                                   chat_id=user_id, text="✅ Oksoko bağlandı!")
        except Exception:
            return _error("Could not send the Telegram test message.")
        return {"ok": True} if isinstance(result, dict) else _error("Could not send the Telegram test message.")

    def _receive(self, session: _Session) -> None:
        try:
            while not session.stop_waiting.is_set():
                try:
                    with _telegram_lock(self.paths) as lock:
                        _write_lock_owner(lock, "pairing")
                        candidate = self._poll_updates(session)
                    if candidate is not None:
                        token, user_id = candidate
                        try:
                            self._request(token, "sendMessage", TELEGRAM_TIMEOUT, chat_id=user_id,
                                          text=PAIRING_PROMPT)
                        except Exception:
                            pass  # The candidate can still be reviewed in Oksoko.
                    return
                except BlockingIOError:
                    if self._use_live_bot(session):
                        return
                    session.stop_waiting.wait(0.25)
        except Exception:
            with self._lock:
                if session.state == "waiting":
                    self._finish(session, "error", "Could not receive Telegram pairing updates.")

    def _use_live_bot(self, session: _Session) -> bool:
        with self._lock:
            if session.state != "waiting":
                return True
            token = session.token
        busy, _, manager = _lock_owner(self.paths)
        if not busy or manager == "pairing":
            return False
        try:
            config = load_config(self.paths)
        except BotError:
            return False  # The bot may still be starting.
        if config.token != token:
            with self._lock:
                if session.state == "waiting":
                    self._finish(session, "conflict", _CONFLICT)
            return True
        try:
            with _telegram_lock(self.paths, name=_BRIDGE_LOCK) as record, socket.socket() as listener:
                listener.bind(("127.0.0.1", 0))
                listener.listen(1)
                listener.settimeout(0.25)
                record.seek(1)
                record.write(f"{listener.getsockname()[1]} {session.id}".ljust(128).encode("ascii"))
                try:
                    while not session.stop_waiting.is_set():
                        try:
                            connection, _ = listener.accept()
                        except TimeoutError:
                            if not _lock_owner(self.paths)[0]:
                                return False
                            continue
                        with connection:
                            self._bridge_attempt(session, token, connection)
                finally:
                    record.seek(1)
                    record.write(b" " * 128)
        except BlockingIOError:
            with self._lock:
                if session.state == "waiting":
                    self._finish(session, "conflict", "Another Telegram pairing is already active.")
        return True

    def _bridge_attempt(self, session: _Session, token: str, connection: socket.socket) -> None:
        try:
            signature, _, payload = _frame(connection).partition(b" ")
            if not hmac.compare_digest(signature, _signature(token, b"pairing request ", payload)):
                return
            pairing_id, raw_digest, user_id, display_name, username, *dates = json.loads(payload)
            if pairing_id != session.id or not _user_id(user_id):
                return
            digest = bytes.fromhex(raw_digest)
            if self._match(session, digest, user_id, display_name, username, *dates):
                connection.sendall(_signature(token, b"pairing accepted ", payload) + b"\n")
        except (OSError, TypeError, ValueError):
            pass

    def _poll_updates(self, session: _Session) -> tuple[str, int] | None:
        seen_through = None
        while not session.stop_waiting.is_set():
            with self._lock:
                self._refresh(session)
                if session.state != "waiting":
                    return
                token = session.token
                remaining = session.deadline - self._monotonic()
            if remaining <= 0:
                return
            try:
                # Sending an offset would confirm every earlier update, including ordinary bot messages.
                updates = self._request(token, "getUpdates", min(TELEGRAM_TIMEOUT, remaining), timeout=1)
            except TelegramRequestError as exc:
                if exc.status == 409:
                    with self._lock:
                        self._refresh(session)
                        if session.state == "waiting":
                            self._finish(session, "conflict", _CONFLICT)
                    return
            else:
                for update in updates if isinstance(updates, list) else ():
                    if not isinstance(update, dict) or type(update.get("update_id")) is not int:
                        continue
                    update_id = update["update_id"]
                    if seen_through is not None and update_id <= seen_through:
                        continue
                    seen_through = update_id
                    user_id = self._poll_message(session, update.get("message"))
                    if user_id is not None:
                        return token, user_id
            session.stop_waiting.wait(0.5)
        return None

    def _poll_message(self, session: _Session, message: Any) -> int | None:
        if not isinstance(message, dict) or any(key in message for key in
                ("forward_origin", "forward_from", "forward_from_chat", "forward_date")):
            return None
        chat, user, text = message.get("chat"), message.get("from"), message.get("text")
        if not isinstance(chat, dict) or not isinstance(user, dict) or not isinstance(text, str):
            return None
        user_id = user.get("id")
        if chat.get("type") != "private" or not _user_id(user_id) or type(chat.get("id")) is not int or chat["id"] != user_id:
            return None
        if not is_pairing_command(text):
            return None
        name = " ".join(value for key in ("first_name", "last_name")
                        if isinstance(value := user.get(key), str))
        if self._match(session, _digest(text.strip().split()[1]), user_id, name,
                       user.get("username"), message.get("date")):
            return user_id
        return None


def _launch_process(*args, **kwargs) -> subprocess.Popen:
    return subprocess.Popen(*args, **kwargs)


class TelegramServiceController:
    """Start and stop only bot processes owned by this controller."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._children: dict[OksokoPaths, subprocess.Popen] = {}

    @staticmethod
    def _status(state: str, detail: str, manager: str = "process") -> dict:
        return {"state": state, "active": state != "stopped", "manager": manager, "detail": detail}

    def status(self, paths: OksokoPaths) -> dict:
        with self._lock:
            try:
                busy, pid, manager = _lock_owner(paths)
            except (BotError, OSError, ValueError):
                return self._status("external", "The Telegram bot lock could not be safely checked.")
            proc = self._children.get(paths)
            if proc is not None and proc.poll() is not None:
                self._release(paths, proc)
                proc = None
            if proc is not None and pid == proc.pid:
                return self._status("running", "The Oksoko Telegram bot is running.")
            if busy:
                if manager == "pairing":
                    return self._status("external", "Telegram pairing is receiving updates.")
                if manager not in {"systemd", "launchd", "schtasks"}:
                    manager = "process"
                return self._status("external", "Another process holds the Telegram bot lock.", manager)
            if proc is not None:
                return self._status("running", "The Oksoko Telegram bot is starting.")
            return self._status("stopped", "The Telegram bot is stopped.")

    def start(self, paths: OksokoPaths) -> dict:
        with self._lock:
            status = self.status(paths)
            if status["active"]:
                return status
            try:
                with _telegram_lock(paths, name="telegram-service.lock"):
                    status = self.status(paths)
                    if status["active"]:
                        return status
                    load_config(paths)
                    argv = [sys.executable, "-I", "-B", "-m", "oksoko", "bot", "run"]
                    status = self._start_locked(paths, argv)
                    if not status["active"] and self._needs_source_launcher():
                        # Repository installs use a wrapper, so their source is absent from -I's sys.path.
                        return self._start_locked(paths, oksoko_argv("bot", "run"))
                    return status
            except BlockingIOError:
                return self._status("external", "Another controller is starting the Telegram bot.")
            except (BotError, OSError, ValueError, AttributeError, subprocess.TimeoutExpired):
                return self._status("stopped", "Could not start the Oksoko Telegram bot.")

    @staticmethod
    def _needs_source_launcher() -> bool:
        result = subprocess.run(
            [sys.executable, "-I", "-B", "-c",
             "import importlib.util, sys; sys.exit(importlib.util.find_spec('oksoko') is None)"],
            shell=False, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=3,
        )
        return result.returncode == 1

    def _start_locked(self, paths: OksokoPaths, argv: list[str]) -> dict:
        platform = get_platform()
        env = self._environment(paths)
        windows = isinstance(platform, WindowsPlatform)
        if windows:
            platform.require_managed_process_groups()
        proc = _launch_process(
            argv,
            shell=False, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            env=env, **({"creationflags": platform.creation_flags} if windows else {"start_new_session": True}),
        )
        if windows:
            try:
                platform.attach_process(proc)
            except (OSError, ValueError):
                proc.kill()
                proc.wait(timeout=3)
                raise
        self._children[paths] = proc
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and proc.poll() is None:
            try:
                busy, pid, manager = _lock_owner(paths)
            except (BotError, OSError, ValueError):
                break
            if busy and pid == proc.pid and manager == "process":
                return self._status("running", "The Oksoko Telegram bot is running.")
            time.sleep(0.05)
        self.stop(paths)
        status = self.status(paths)
        if status["active"]:
            return status
        return self._status("stopped", "The Telegram bot exited or could not acquire its lock.")

    @staticmethod
    def _environment(paths: OksokoPaths) -> dict[str, str]:
        env = {**os.environ, "OKSOKO_TELEGRAM_CONTROLLER": "1"}
        if paths == resolve_paths():
            return env
        root = paths.config_dir.parent
        if (paths.config_dir, paths.data_dir, paths.state_dir) == (root / "config", root / "data", root / "state"):
            env["OKSOKO_HOME"] = str(root)
        elif all(path.name == "oksoko" for path in (paths.config_dir, paths.data_dir, paths.state_dir)):
            if isinstance(get_platform(), WindowsPlatform):
                raise ValueError("Unsupported Telegram service home")
            env.pop("OKSOKO_HOME", None)
            env.update(XDG_CONFIG_HOME=str(paths.config_dir.parent),
                       XDG_DATA_HOME=str(paths.data_dir.parent), XDG_STATE_HOME=str(paths.state_dir.parent))
        else:
            raise ValueError("Unsupported Telegram service home")
        return env

    def _release(self, paths: OksokoPaths, proc: subprocess.Popen) -> None:
        platform = get_platform()
        if isinstance(platform, WindowsPlatform):
            platform.close_process_group(proc.pid)
        self._children.pop(paths, None)

    def stop(self, paths: OksokoPaths) -> dict:
        with self._lock:
            proc = self._children.get(paths)
            if proc is not None:
                try:
                    if proc.poll() is None:
                        if not get_platform().terminate_process_group(proc.pid):
                            return self._status("running", "Could not stop the Oksoko Telegram bot.")
                        proc.wait(timeout=3)
                except (OSError, ValueError, subprocess.TimeoutExpired):
                    return self._status("running", "Could not stop the Oksoko Telegram bot.")
                self._release(paths, proc)
            return self.status(paths)

    def restart(self, paths: OksokoPaths) -> dict:
        with self._lock:
            status = self.stop(paths)
            return status if status["active"] else self.start(paths)

    def shutdown(self) -> None:
        with self._lock:
            for paths in tuple(self._children):
                self.stop(paths)
