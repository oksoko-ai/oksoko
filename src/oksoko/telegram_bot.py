"""Optional Telegram interface for managing Oksoko jobs from a phone.

The bot is only an interface. Every job is a child ``oksoko --project <p> --json run``
process, so routing, quota, leases, checkpoints and redaction stay in the engine.

Security model (docs/design/TELEGRAM_MULTI_JOB_CONTROL.md section 5):
- outbound long polling only, standard library ``urllib``;
- commands require an allowlisted user in a private chat;
- buttons carry opaque single-use ids that expire;
- outgoing text is redacted and size-capped; no arbitrary shell.
"""

from __future__ import annotations

import difflib
import getpass
import hashlib
import json
import os
import re
import secrets
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import unicodedata
import urllib.error
import urllib.request
from contextlib import ExitStack, closing, contextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Protocol
from urllib.parse import quote, unquote, urlsplit

from oksoko.free_tier import strip_free_tier_credentials
from oksoko.config import DEFAULT_SENSITIVE_EXCLUDES, OksokoPaths, load_global_config
from oksoko.git_utils import DELIVERABLE_MANIFEST_CHANGED, _sensitive_entry
from oksoko.models import QuotaSnapshot
from oksoko.platform import (
    PlatformUnsupportedError, ProcessIdentity, WindowsPlatform, compare_process_identity, get_platform,
)
from oksoko.runner import OUTPUT_TRUNCATION_MARKER
from oksoko.security import contains_private_key_content, redact_secrets

API_ROOT = "https://api.telegram.org"
POLL_TIMEOUT = 10
CALLBACK_TTL_SECONDS = 24 * 3600
JOB_TIMEOUT_SECONDS = 1800
MAX_CONCURRENT_JOBS = 2
MAX_TEXT = 3500
MAX_REQUEST = 2000
MAX_ANSWER = 8000
MAX_MESSAGE_PARTS = 4
MAX_THREAD_CONTEXT = 16000
MAX_THREAD_DEPTH = 4
FOLLOW_UP_WINDOW_SECONDS = 6 * 3600
MAX_READ = 64 * 1024
MAX_DIFF_FILES = 64
MAX_DIFF_LINES = 2000
MAX_LOG = 1024 * 1024
MAX_DOCUMENT_BYTES = 50 * 1024 * 1024
DOCUMENT_UPLOAD_TIMEOUT = 120
MAX_INCOMING_BYTES = 20 * 1024 * 1024
FILE_DOWNLOAD_TIMEOUT = 120
INBOX_TTL_SECONDS = 24 * 3600
INBOX_CLEANUP_BATCH = 20
MAX_ATTACHMENTS = 4
_UNSUPPORTED_MEDIA_KEYS = ("video", "video_note", "voice", "audio", "animation", "sticker")
_MEDIA_KEYS = ("photo", "document", *_UNSUPPORTED_MEDIA_KEYS)
RECONCILE_INTERVAL = 30.0
_TOKEN_RE = re.compile(r"^\d{5,}:[A-Za-z0-9_-]{30,}$")
_SRC_ROOT = Path(__file__).resolve().parents[1]
_LAUNCHER = (
    "import sys; sys.path.insert(0, sys.argv.pop(1)); "
    "from oksoko.cli import main; raise SystemExit(main())"
)
_COORDINATOR_PROMPT = (
    "Review the worker's verified deliverable and summarize the result for the owner. Write in the language "
    "of the owner's request. Say plainly which files changed and what, or that nothing changed. If the request "
    "asked for something the worker could not do, such as starting a server or sending a link, say so and tell "
    "the owner how to do it themselves. Do not edit any files."
)
_WORKER_NOTE = (
    "\n\nWork on the project's files only. Do not install dependencies, start servers, or copy environment "
    "files such as .env.local into the checkout: the run ends when you finish, so nothing stays running for the "
    "owner, and generated or sensitive files block the deliverable."
)
_JOB_NOTE = (
    "\n\n(Sent from Telegram. This is a one-shot job: it ends when you answer, so you cannot keep a server "
    "or any other process running, and you cannot act later on the owner's approval. The owner sees only "
    "your final message; put the full answer there.)"
)
_EXCLUDED_PATHS = re.compile(r"excluded paths: \[([^\]\n]*)\]")
_PROVIDER_ALIASES = {"codex": "openai", "claude": "anthropic"}
_LOCAL_LINK = re.compile(r"""\[[^\]\n]*\]\(<?((?:file://|/)[^)>\n]+)>?\)""")
_ABSOLUTE_PATH = re.compile(r"""(?<![\w/:])(?:file://[^\s`"'<>()[\]]*|/(?!/)[^\s`"'<>()[\]]+)""")
_FILE_MENTION = re.compile(rf"{_LOCAL_LINK.pattern}|`([^`\n]+)`|({_ABSOLUTE_PATH.pattern})")
_LINE_SUFFIX = re.compile(r":\d+(?::\d+)?$")
_RESTORE_CONFLICT = re.compile(
    r"""^(?:oksoko error: )?Restore conflict at (['"])(?!/)([^\r\n]+)\1\r?$""", re.MULTILINE,
)

# Turkish first (owner decision D4). Every user-facing string lives here.
MESSAGES_TR: dict[str, str] = {
    "greeting": (
        "Merhaba, ben Oksoko. Bir iş için düz cümleyle yaz (örneğin: \"oksoko'da README'yi incele\") "
        "ya da açıklamalı fotoğraf veya dosya gönder. İşleri görmek için \"durum\" yaz. "
        "Bir işi durdurmak için \"#3 dur\" yazabilir ya da mesajındaki Durdur düğmesine basabilirsin."
    ),
    "choose_project": "Bu iş hangi proje için?",
    "card": "Yeni iş\nProje: {project}\nİş: {text}",
    "card_attachment": "📎 {name}",
    "card_follow_up": "#{parent} işinin devamı\nProje: {project}\nCevabın: {text}",
    "btn_follow_up": "↩️ #{job} işinin devamı ({project})",
    "follow_up_hint": "↩️ Devam etmek için bu mesajı yanıtla.",
    "btn_start": "Başlat · sadece oku",
    "btn_start_write": "Başlat · değişiklik",
    "btn_cancel": "İptal",
    "btn_stop": "Durdur",
    "btn_miniapp": "İşlerim",
    "queued": "#{job} sırada ({project}). Önündeki iş bitince başlayacak.",
    "started": "#{job} başladı ({project}).",
    "succeeded": "#{job} bitti ✅ ({project})\n\n{output}",
    "needs_review": "#{job} inceleme gerektiriyor ⚠️ ({project})\n\n{output}",
    "failed": "#{job} başarısız ❌ ({project})\n\n{output}",
    "canceled": "#{job} durduruldu ({project}).",
    "stopping": "#{job} durduruluyor…",
    "no_jobs": "Şu an çalışan veya bekleyen iş yok.",
    "status_header": "İşler:",
    "status_line": "#{job} · {project} · {state}",
    "expired": "Bu düğmenin süresi dolmuş ya da zaten kullanılmış.",
    "file_gone": "Dosya artık bulunamıyor.",
    "file_too_large": "Dosya 50 MB sınırını aşıyor.",
    "file_empty": "Dosya boş.",
    "file_not_allowed": "Bu dosyanın gönderilmesine izin verilmiyor.",
    "file_upload_failed": "Dosya Telegram'a gönderilemedi.",
    "dismissed": "Tamam, iptal ettim.",
    "unknown_job": "#{job} diye bir iş bulamadım.",
    "already_done": "#{job} zaten bitmiş.",
    "no_projects": "Kayıtlı proje yok. Önce sunucuda \"oksoko init\" ile bir proje kaydet.",
    "too_long": "Mesaj çok uzun. Lütfen işi daha kısa anlat.",
    "secret_refused": "Mesajında şifre veya anahtar gibi görünen bir şey var. Güvenlik için bu isteği kaydetmedim; gizli bilgiyi çıkarıp tekrar yaz.",
    "forward_ignored": "İletilen mesajları komut olarak işlemiyorum. İsteğini kendin yaz.",
    "media_unsupported": (
        "Ses, video, animasyon ve çıkartma mesajlarını işleyemiyorum. "
        "İsteğini yazıyla ya da açıklamalı fotoğraf veya dosya olarak gönder."
    ),
    "media_caption_required": "Bu dosyayla ne yapmamı istediğini açıklamaya yazıp tekrar gönder.",
    "incoming_file_too_large": "Dosya 20 MB sınırını aşıyor.",
    "incoming_file_size_missing": "Dosya boyutu doğrulanamadığı için indirilemedi.",
    "incoming_file_failed": "Ekli dosya Telegram'dan indirilemedi.",
    "incoming_file_incomplete": "#{job} başlatılmadı. Ekli dosyayı açıklamasıyla birlikte tekrar gönder.",
    "rerun_file_gone": "Bu işin ekli dosyası artık bulunamıyor. Dosyayı açıklamasıyla birlikte tekrar gönder.",
    "no_output": "(çıktı yok)",
    "delivery_missing": "#{job} için doğrulanmış değişiklik paketi bulunamadı.",
    "delivery_none": "#{job}: dosya değişikliği yok.",
    "excluded_files": (
        "Ajan çalışma kopyasında pakete girmemesi gereken dosyalar oluşturdu: {paths}. "
        "Bunlar genelde uygulamayı çalıştırmaya çalışınca oluşur (bağımlılık kurulumu, derleme, .env dosyası). "
        "Güvenlik için hiçbir değişiklik uygulanmadı.\n\n"
        "Oksoko işleri sürekli açık kalan bir local sunucu başlatamaz; iş bitince süreç de kapanır. "
        "İsteği yalnızca kod değişikliği olarak yeniden gönder, uyguladıktan sonra localde kendin aç."
    ),
    "delivery_card": "#{job} bitti: {count} dosya değişti\n{files}",
    "btn_diff": "Değişikliği göster",
    "btn_apply": "Uygula",
    "btn_reject": "Reddet",
    "btn_rerun": "Yeniden çalıştır",
    "delivery_changed": "Değişiklik paketi değişmiş veya doğrulanamadı. Hiçbir değişiklik uygulanmadı.",
    "delivery_applied": "#{job} uygulandı: {count} dosya.",
    "delivery_apply_failed": "#{job} uygulanamadı. Ayrıntılar için sunucuda değişiklik paketini incele.",
    "delivery_conflict": (
        "#{job} uygulanamadı: {path} bu iş bittikten sonra projede değişti. Hiçbir dosya değişmedi. "
        "İsteği projenin güncel hâli üzerinde yeniden çalıştırabilirsin."
    ),
    "delivery_rejected": "#{job} için değişiklik paketi reddedildi.",
    "diff_empty": "Dosya içeriklerinde gösterilecek metin farkı yok.",
    "diff_skipped": "{path}: dosya büyük, ikili veya güvenli olarak okunamadı.",
    "diff_truncated": "… (değişikliğin devamı gösterilmedi)",
    "paused_quota": "#{job} kotanın yenilenmesini bekliyor ({project}).",
    "btn_switch": "Başka hesapla yeni iş seçenekleri",
    "btn_quota_job": "#{job} · kota seçenekleri",
    "btn_fresh": "Onayla · baştan yeni iş",
    "btn_wait": "Reset'i bekle",
    "quota_waiting": "#{job} kota yenilenene kadar beklemede.",
    "quota_no_account": "Aynı sağlayıcıda kullanılabilir kotası doğrulanmış başka bir hesap yok. #{job} beklemede.",
    "quota_cancel_failed": "#{job} durdurulamadı. Yeni iş başlatılmadı.",
    "quota_changed": "#{job} için kota duraklaması veya seçilen hesap doğrulanamadı. Durumdan tekrar kontrol et.",
    "quota_fresh": ("#{job} ve tamamlanan işçileri korunur. Tamamlanan işçiler: {completed}. "
                    "Saklanan çalışma ağaçları ve değişiklik paketleri: {retained}.\n"
                    "İstek, önceki konuşma bağlantısı ve varsa ek dosya yeni işe taşınır. "
                    "Yeni iş, tamamlanan adımlar dahil baştan çalışır. "
                    "Başlangıç profili: {agent} ({role}). Diğer roller için normal profil seçimi geçerlidir. "
                    "Ayarlar izin veriyorsa çalışma sırasında başka bir profile veya sağlayıcıya geçilebilir. "
                    "Aynı profilde CLI’a farklı bir hesapla giriş yapılırsa iş o hesapla çalışabilir."),
    "quota_fresh_queued": "#{original} beklemede kaldı. Baştan çalışacak yeni iş: #{job}.",
    "quota_fresh_exists": "#{original} için onaylanan yeni iş: #{job}.",
    "quota_worker": "işçi",
    "quota_director": "yönetici",
    "orphan_review": "Çalışmanın sonucu doğrulanamadı. Yeniden başlatmadan önce motor kaydını incele.",
    "state_staging_attachment": "ek dosya hazırlanıyor",
    "state_queued": "sırada",
    "state_running": "çalışıyor",
    "state_succeeded": "bitti",
    "state_failed": "başarısız",
    "state_needs_review": "inceleme gerekiyor",
    "state_canceled": "durduruldu",
    "state_paused_quota": "kota bekliyor",
    "setup_token": "BotFather token (yazarken görünmez): ",
    "setup_found": "Bot bulundu: @{username}",
    "setup_wait": "Şimdi Telegram'da bu bota herhangi bir mesaj gönder. Bekliyorum…",
    "setup_confirm": ("Mesaj geldi: {name} (Telegram kimliği {user_id}). "
                      "Bot yalnızca bu hesaba cevap versin mi? [e/H] "),
    "setup_dismissed": "Kurulum iptal edildi; hiçbir şey kaydedilmedi.",
    "setup_saved": "Kaydedildi: {path} (izin 0600). Botu başlatmak için: oksoko bot run",
    "setup_timeout": "Süre doldu, mesaj gelmedi. Kurulumu tekrar çalıştır.",
    "thread_reply": "↩️ Panel sohbetine eklendi.\n\n{output}",
    "thread_status_header": "Panel sohbetindeki işler:",
    "thread_status_line": "{title} · {state}",
    "thread_no_jobs": "Bu panel sohbetinde iş yok.",
    "thread_canceled": "Panel sohbetinde {count} iş durduruldu.",
    "thread_nothing_to_cancel": "Bu panel sohbetinde durdurulacak iş yok.",
    "thread_unavailable": "Bu panel sohbetine şu an ulaşılamadı. Yeni iş başlatılmadı.",
    "thread_text_only": "Panel sohbetine yalnızca yazılı yanıt ekleyebilirim.",
    "btn_thread_status": "Durumu yenile",
    "btn_thread_cancel": "Panel işini durdur",
}

_PANEL_STATES = {
    "awaiting_approval": "onay bekliyor", "scheduled": "zamanlandı", "queued": "sırada",
    "running": "çalışıyor", "canceling": "durduruluyor", "succeeded": "bitti", "failed": "başarısız",
    "canceled": "durduruldu", "interrupted": "yarıda kaldı", "paused_quota": "kota bekliyor",
}

_STATUS_WORDS = ("durum", "isler", "ne durumda", "/status")
_HELP_WORDS = ("/start", "/help", "yardim")
_STOP_RE = re.compile(r"^#?(\d+)\s+(dur|durdur|iptal)$")
_THREAD_CANCEL_WORDS = ("dur", "durdur", "iptal", "/cancel", "/stop")
_ACTIVE = ("staging_attachment", "queued", "running")


def msg(key: str, **values: Any) -> str:
    return MESSAGES_TR[key].format(**values)


class BotError(RuntimeError):
    pass


class _BotConfigurationChanged(RuntimeError):
    pass


class _IncomingFileTooLarge(BotError):
    pass


def _sanitize_filename(raw: str | None, *, kind: str) -> str:
    fallback = "photo.jpg" if kind == "photo" else "file"
    if not isinstance(raw, str) or not raw.strip():
        return fallback
    base = re.split(r"[/\\]", raw)[-1]
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", base)
    cleaned = re.sub(r"\.{2,}", ".", cleaned).strip("._-")
    if not cleaned or not any(ch.isalnum() for ch in cleaned):
        return fallback
    if len(cleaned) > 120:
        stem, dot, ext = cleaned.rpartition(".")
        if dot and stem and len(ext) <= 16:
            cleaned = stem[: 120 - len(ext) - 1] + "." + ext
        else:
            cleaned = cleaned[:120]
    return cleaned


def _extract_attachment(message: dict[str, Any]) -> dict[str, str] | None:
    photo = message.get("photo")
    if isinstance(photo, list):
        candidates = [
            (
                item["file_size"] if type(item.get("file_size")) is int else 0,
                (item["width"] if type(item.get("width")) is int else 0)
                * (item["height"] if type(item.get("height")) is int else 0),
                index,
                item,
            )
            for index, item in enumerate(photo)
            if isinstance(item, dict) and isinstance(item.get("file_id"), str) and item["file_id"].strip()
        ]
        if candidates:
            best = max(candidates, key=lambda entry: entry[:3])[3]
            return {
                "file_id": best["file_id"],
                "name": _sanitize_filename(best.get("file_name"), kind="photo"),
                "kind": "photo",
            }
    document = message.get("document")
    if isinstance(document, dict) and isinstance(document.get("file_id"), str) and document["file_id"].strip():
        return {
            "file_id": document["file_id"],
            "name": _sanitize_filename(document.get("file_name"), kind="document"),
            "kind": "document",
        }
    return None


def _parse_attachment(raw: str | None) -> dict[str, Any] | None:
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return None
    return data if isinstance(data, dict) else None


def normalize(text: str) -> str:
    """Case- and accent-insensitive form for matching names in Turkish sentences."""
    text = text.replace("ı", "i").replace("İ", "i")
    text = unicodedata.normalize("NFKD", text)
    text = "".join(ch for ch in text if not unicodedata.combining(ch)).casefold()
    return " ".join(re.sub(r"[^\w#]+", " ", text).split())


_SUFFIX = r"(?:[a-z]{1,5})?"


def name_in_text(name: str, norm_text: str) -> bool:
    """Whole-word match that also accepts short Turkish suffixes ("oksokoda", "oksoko'da")."""
    key = normalize(name)
    if not key:
        return False
    return re.search(rf"(?:^| ){re.escape(key)}{_SUFFIX}(?: |$)", norm_text) is not None


def safe_text(text: str, limit: int = MAX_TEXT, *, scrub: Iterable[str] = ()) -> str:
    text = text or ""
    for secret in scrub:
        if secret:
            text = text.replace(secret, "<token>")
    text = redact_secrets(text)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def read_bounded(path: Path, limit: int = MAX_READ, *, tail: bool = False) -> str:
    try:
        with open(path, "rb") as handle:
            if tail:
                handle.seek(0, os.SEEK_END)
                handle.seek(max(0, handle.tell() - limit))
            return handle.read(limit).decode("utf-8", errors="replace")
    except OSError:
        return ""


def _shorten_paths(text: str, project_path: str) -> str:
    root = Path(project_path)

    def short(path: str) -> str:
        if path.startswith("file://"):
            path = unquote(path.removeprefix("file://").removeprefix("localhost"))
        path = Path(os.path.normpath(path))
        return str(path.relative_to(root)) if path.is_relative_to(root) else path.name

    text = _LOCAL_LINK.sub(lambda match: short(match[1]), text)

    def replace(match: re.Match[str]) -> str:
        path = match[0].rstrip(".,;:!?")
        return short(path) + match[0][len(path):]

    return _ABSOLUTE_PATH.sub(replace, text)


def _split_message(text: str, limit: int = MAX_TEXT, max_parts: int = MAX_MESSAGE_PARTS) -> list[str]:
    """Split a long answer at paragraph or line breaks so Telegram shows all of it."""
    parts: list[str] = []
    rest = text
    while len(rest) > limit and len(parts) < max_parts - 1:
        cut = rest.rfind("\n\n", 0, limit)
        if cut < limit // 2:
            cut = rest.rfind("\n", 0, limit)
        if cut < limit // 2:
            cut = limit
        parts.append(rest[:cut].rstrip())
        rest = rest[cut:].lstrip("\n")
    parts.append(rest)
    return parts


def _final_answer(outcome: dict[str, Any]) -> str:
    final = outcome.get("final_message")
    if isinstance(final, str) and final.strip():
        return final.strip()
    output = outcome.get("output")
    if not isinstance(output, str):
        return ""
    output = output.strip().removesuffix(OUTPUT_TRUNCATION_MARKER.strip()).rstrip()
    return re.split(r"\n[^\S\n]*\n", output)[-1].strip()


def _mentioned_paths(text: str) -> Iterable[Path]:
    for match in _FILE_MENTION.finditer(text):
        path = match[1] or match[2] or match[3].rstrip(".,;:!?")
        if path.startswith("file://"):
            try:
                link = urlsplit(path)
            except ValueError:
                continue
            if link.netloc not in ("", "localhost") or not link.path.startswith("/"):
                continue
            path = unquote(link.path)
        yield Path(_LINE_SUFFIX.sub("", path))


# --------------------------------------------------------------------------- Telegram API

class ThreadRouter(Protocol):
    """Shared panel services for replies to an explicitly shared panel report (see oksoko.work)."""

    def telegram_thread(self, *, user_id: int, chat_id: int, message_id: int,
                        bot_binding: str) -> dict[str, Any] | None: ...
    def telegram_follow_up(self, *, user_id: int, update_id: int, chat_id: int, message_id: int, text: str,
                           bot_binding: str) -> dict[str, Any]: ...
    def telegram_status(self, *, user_id: int, update_id: int | None, chat_id: int, message_id: int,
                        bot_binding: str) -> dict[str, Any]: ...
    def telegram_cancel(self, *, user_id: int, update_id: int | None, chat_id: int, message_id: int,
                        bot_binding: str) -> dict[str, Any]: ...
    def link_telegram_reply(self, *, user_id: int, chat_id: int, source_message_id: int, reply_message_id: int,
                            text: str, bot_binding: str) -> None: ...


def bot_binding(token: str) -> str:
    """A non-secret identifier of the bot token that panel share links are bound to."""
    return hashlib.sha256(token.encode()).hexdigest()


class Api(Protocol):
    def call(self, method: str, **params: Any) -> Any: ...
    def download_file(self, file_path: str, *, limit: int = MAX_INCOMING_BYTES) -> bytes: ...


def _multipart(params: dict[str, Any], files: dict[str, tuple[str, bytes]]) -> tuple[bytes, str]:
    boundary = secrets.token_hex(24)
    parts = []
    for name, value in params.items():
        if value is not None:
            parts.extend([f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n'.encode(),
                          str(value).encode(), b"\r\n"])
    for name, (filename, data) in files.items():
        # Escape characters that could break out of the quoted header parameter.
        filename = re.sub(r'[\x00-\x1f\x7f"\\]', lambda match: f"%{ord(match[0]):02X}", filename)
        parts.extend([
            (f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"; filename="{filename}"\r\n'
             "Content-Type: application/octet-stream\r\n\r\n").encode(errors="replace"),
            data, b"\r\n",
        ])
    parts.append(f"--{boundary}--\r\n".encode())
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


class TelegramAPI:
    """Minimal Bot API client. The token never appears in errors or logs."""

    def __init__(self, token: str, *, root: str = API_ROOT) -> None:
        self._token = token
        self._root = root

    def call(self, method: str, *, files: dict[str, tuple[str, bytes]] | None = None, **params: Any) -> Any:
        url = f"{self._root}/bot{self._token}/{method}"
        if files:
            body, content_type = _multipart(params, files)
        else:
            body = json.dumps({k: v for k, v in params.items() if v is not None}).encode()
            content_type = "application/json"
        request = urllib.request.Request(url, data=body, headers={"Content-Type": content_type})
        timeout = DOCUMENT_UPLOAD_TIMEOUT if files else int(params.get("timeout") or 0) + 15
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                payload = json.loads(response.read(2_000_000))
        except urllib.error.HTTPError as exc:
            try:
                payload = json.loads(exc.read(100_000))
            except (ValueError, OSError):
                raise BotError(f"Telegram {method} failed with HTTP {exc.code}") from None
        except (urllib.error.URLError, OSError, ValueError) as exc:
            raise BotError(self._scrub(f"Telegram {method} failed: {exc}")) from None
        if not isinstance(payload, dict) or not payload.get("ok"):
            description = payload.get("description") if isinstance(payload, dict) else None
            raise BotError(self._scrub(f"Telegram {method} rejected: {description or 'unknown error'}"))
        return payload.get("result")

    def download_file(self, file_path: str, *, limit: int = MAX_INCOMING_BYTES) -> bytes:
        if (not isinstance(file_path, str) or not file_path.strip() or file_path.startswith("/")
                or "\\" in file_path or "?" in file_path or "#" in file_path
                or any(ord(ch) < 32 or ord(ch) == 127 for ch in file_path)
                or ".." in file_path.split("/")):
            raise BotError("Telegram file download rejected: invalid file_path")
        bound = max(0, min(int(limit), MAX_INCOMING_BYTES))
        url = f"{self._root}/file/bot{self._token}/{quote(file_path, safe='/-_.~')}"
        request = urllib.request.Request(url)
        try:
            with urllib.request.urlopen(request, timeout=FILE_DOWNLOAD_TIMEOUT) as response:
                chunks: list[bytes] = []
                total = 0
                while total <= bound:
                    chunk = response.read(min(65536, bound + 1 - total))
                    if not chunk:
                        break
                    chunks.append(chunk)
                    total += len(chunk)
        except urllib.error.HTTPError as exc:
            raise BotError(f"Telegram file download failed with HTTP {exc.code}") from None
        except (urllib.error.URLError, OSError, ValueError) as exc:
            raise BotError(self._scrub(f"Telegram file download failed: {exc}")) from None
        data = b"".join(chunks)
        if len(data) > bound:
            raise _IncomingFileTooLarge("Telegram file download exceeded size limit")
        return data

    def _scrub(self, text: str) -> str:
        text = text.replace(f"{self._root}/file/bot{self._token}", "<file-url>")
        text = text.replace(f"{self._root}/bot{self._token}", "<bot-url>")
        return redact_secrets(text.replace(self._token, "<token>"))


# --------------------------------------------------------------------------- configuration

@dataclass
class BotConfig:
    token: str = field(repr=False)
    allowed_user_id: int | None
    aliases: dict[str, str] = field(default_factory=dict)
    miniapp_port: int | None = None
    miniapp_url: str | None = None
    additional_user_ids: tuple[int, ...] = ()

    @property
    def allowed_user_ids(self) -> tuple[int, ...]:
        if self.allowed_user_id is None:
            return ()
        return (self.allowed_user_id, *self.additional_user_ids)


def config_path(paths: OksokoPaths) -> Path:
    return paths.config_dir / "telegram.json"


def load_config(paths: OksokoPaths) -> BotConfig:
    from oksoko.telegram_miniapp import validate_miniapp_url

    path = config_path(paths)
    platform = get_platform()
    try:
        fd = platform.open_nofollow(path, os.O_RDONLY, nonblocking=True)
    except FileNotFoundError:
        raise BotError("Telegram bot is not set up. Run: oksoko bot setup") from None
    except (OSError, ValueError):
        raise BotError(f"Cannot safely open Telegram bot configuration at {path}") from None
    with os.fdopen(fd, encoding="utf-8") as source:
        info = os.fstat(source.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or not platform.verify_private_path(path, info, 0, mode_mask=0o077)):
            if isinstance(platform, WindowsPlatform):
                raise BotError(f"Refusing {path}: it must be a private regular file owned by you")
            raise BotError(f"Refusing {path}: it must be a regular file owned by you with mode 0600")
        try:
            data = json.load(source)
        except ValueError:
            raise BotError(f"{path} is not a valid Telegram bot configuration") from None
    try:
        token = str(data["token"])
        raw_owner = data["allowed_user_id"]
        user_id = int(raw_owner) if raw_owner is not None else None
        additional = data.get("additional_user_ids", [])
        if not isinstance(additional, list) or not all(
            type(item) is int and 0 < item < 2**52 for item in additional
        ):
            raise ValueError("Invalid Telegram user IDs")
        aliases = {str(k): str(v) for k, v in (data.get("aliases") or {}).items()}
        raw_port = data.get("miniapp_port")
        raw_url = data.get("miniapp_url")
    except (ValueError, KeyError, TypeError, AttributeError):
        raise BotError(f"{path} is not a valid Telegram bot configuration") from None
    if not _TOKEN_RE.fullmatch(token) or (user_id is None and additional) or (user_id is not None and user_id <= 0):
        raise BotError(f"{path} is not a valid Telegram bot configuration")
    miniapp_port: int | None = None
    if raw_port is not None:
        if type(raw_port) is not int or not (1 <= raw_port <= 65535):
            raise BotError(f"{path} is not a valid Telegram bot configuration")
        miniapp_port = raw_port
    miniapp_url: str | None = None
    if raw_url is not None:
        try:
            validate_miniapp_url(raw_url)
        except ValueError:
            raise BotError(f"{path} is not a valid Telegram bot configuration") from None
        miniapp_url = raw_url
    return BotConfig(
        token=token,
        allowed_user_id=user_id,
        aliases=aliases,
        miniapp_port=miniapp_port,
        miniapp_url=miniapp_url,
        additional_user_ids=tuple(item for item in dict.fromkeys(additional) if item != user_id),
    )


def save_config(paths: OksokoPaths, config: BotConfig) -> Path:
    path = config_path(paths)
    platform = get_platform()
    if isinstance(platform, WindowsPlatform):
        platform.ensure_private_directory(path.parent, parents=True)
    else:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    fd = platform.open_nofollow(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
    payload: dict[str, Any] = {
        "token": config.token,
        "allowed_user_id": config.allowed_user_id,
        "aliases": config.aliases,
    }
    if config.miniapp_port is not None:
        payload["miniapp_port"] = config.miniapp_port
    if config.miniapp_url is not None:
        payload["miniapp_url"] = config.miniapp_url
    if config.additional_user_ids:
        payload["additional_user_ids"] = config.additional_user_ids
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()
    return path


# --------------------------------------------------------------------------- durable bot state

class BotStore:
    """Jobs, single-use callbacks and the update offset. Owned by one bot process."""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.conn = sqlite3.connect(path, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        try:
            os.chmod(path, 0o600)
            self._init_schema()
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        self.conn.close()

    def _init_schema(self) -> None:
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS jobs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER NOT NULL, project_path TEXT NOT NULL, project_name TEXT NOT NULL,
                text TEXT NOT NULL, idempotency_key TEXT NOT NULL, status TEXT NOT NULL,
                pid INTEGER, task_id TEXT, created_at REAL NOT NULL, started_at REAL,
                finished_at REAL, stop_requested INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE IF NOT EXISTS callbacks (
                id TEXT PRIMARY KEY, card TEXT NOT NULL, action TEXT NOT NULL, payload TEXT NOT NULL,
                chat_id INTEGER NOT NULL, expires_at REAL NOT NULL, used INTEGER NOT NULL DEFAULT 0);
            CREATE INDEX IF NOT EXISTS callbacks_card ON callbacks(card);
            CREATE TABLE IF NOT EXISTS job_messages (
                chat_id INTEGER NOT NULL, message_id INTEGER NOT NULL, job_id INTEGER NOT NULL,
                PRIMARY KEY (chat_id, message_id));
            CREATE TABLE IF NOT EXISTS rejected_deliverables (
                job_id INTEGER NOT NULL, task_id TEXT NOT NULL, PRIMARY KEY (job_id, task_id));
            """
        )
        columns = {row["name"] for row in self.conn.execute("PRAGMA table_info(jobs)")}
        if "scope" not in columns:
            self.conn.execute("ALTER TABLE jobs ADD COLUMN scope TEXT NOT NULL DEFAULT 'read_only'")
        if "agent" not in columns:
            self.conn.execute("ALTER TABLE jobs ADD COLUMN agent TEXT")
        if "attachment" not in columns:
            self.conn.execute("ALTER TABLE jobs ADD COLUMN attachment TEXT")
        # Follow-up threads: the answer the owner saw, the message that carried it, and the job it continues.
        if "answer" not in columns:
            self.conn.execute("ALTER TABLE jobs ADD COLUMN answer TEXT")
        if "result_message_id" not in columns:
            self.conn.execute("ALTER TABLE jobs ADD COLUMN result_message_id INTEGER")
        if "parent_job" not in columns:
            self.conn.execute("ALTER TABLE jobs ADD COLUMN parent_job INTEGER")
        if "pid_start_id" not in columns:
            self.conn.execute("ALTER TABLE jobs ADD COLUMN pid_start_id TEXT")
        if "fresh_from_job" not in columns:
            self.conn.execute("ALTER TABLE jobs ADD COLUMN fresh_from_job INTEGER")
        if "quota_binding" not in columns:
            self.conn.execute("ALTER TABLE jobs ADD COLUMN quota_binding TEXT")
        self.conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS jobs_fresh_from ON jobs(fresh_from_job)")

    def get(self, key: str) -> str | None:
        row = self.conn.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return row["value"] if row else None

    def put(self, key: str, value: str) -> None:
        self.conn.execute("INSERT INTO kv(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                          (key, value))

    def new_callback(self, card: str, action: str, payload: dict[str, Any], chat_id: int, now: float) -> str:
        callback_id = secrets.token_hex(16)
        self.conn.execute(
            "INSERT INTO callbacks(id, card, action, payload, chat_id, expires_at) VALUES(?, ?, ?, ?, ?, ?)",
            (callback_id, card, action, json.dumps(payload), chat_id, now + CALLBACK_TTL_SECONDS))
        return callback_id

    def consume_callback(
        self, callback_id: str, chat_id: int, now: float,
        on_claim: Callable[[str, dict[str, Any]], None] | None = None,
    ) -> tuple[str, dict[str, Any]] | None:
        """Claim one button and close its card atomically, except for previews and attachments."""
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            row = self.conn.execute("SELECT * FROM callbacks WHERE id=?", (callback_id,)).fetchone()
            if row is None or row["used"] or row["expires_at"] < now or row["chat_id"] != chat_id:
                self.conn.execute("ROLLBACK")
                return None
            if row["action"] in ("diff", "send_file"):
                self.conn.execute("UPDATE callbacks SET used=1 WHERE id=?", (callback_id,))
            else:
                self.conn.execute("UPDATE callbacks SET used=1 WHERE card=?", (row["card"],))
            claimed = (row["action"], json.loads(row["payload"]))
            if on_claim is not None:
                on_claim(*claimed)
            self.conn.execute("COMMIT")
            return claimed
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise

    def purge(self, now: float) -> None:
        self.conn.execute("DELETE FROM callbacks WHERE expires_at < ?", (now - CALLBACK_TTL_SECONDS,))

    def add_job(self, chat_id: int, project_path: str, project_name: str, text: str, now: float,
                *, scope: str = "read_only", agent: str | None = None,
                attachment: str | None = None, parent_job: int | None = None,
                status: str = "queued", fresh_from_job: int | None = None,
                quota_binding: str | None = None) -> int:
        key = f"telegram-{secrets.token_hex(8)}"
        cur = self.conn.execute(
            "INSERT INTO jobs(chat_id, project_path, project_name, text, idempotency_key, status, "
            "created_at, scope, agent, attachment, parent_job, fresh_from_job, quota_binding) "
            "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (chat_id, project_path, project_name, text, key, status, now, scope, agent, attachment, parent_job,
             fresh_from_job, quota_binding))
        return int(cur.lastrowid)

    def fresh_job(self, original_id: int) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM jobs WHERE fresh_from_job=?", (original_id,)).fetchone()

    def link_message(self, chat_id: int, message_id: int, job_id: int) -> None:
        self.conn.execute("INSERT OR REPLACE INTO job_messages VALUES (?, ?, ?)", (chat_id, message_id, job_id))

    def job_for_message(self, chat_id: int, message_id: int) -> sqlite3.Row | None:
        row = self.conn.execute(
            "SELECT jobs.* FROM job_messages JOIN jobs ON jobs.id = job_messages.job_id "
            "WHERE job_messages.chat_id=? AND job_messages.message_id=?", (chat_id, message_id)).fetchone()
        if row is not None:
            return row
        return self.conn.execute(
            "SELECT * FROM jobs WHERE chat_id=? AND result_message_id=? ORDER BY id DESC LIMIT 1",
            (chat_id, message_id)).fetchone()

    def last_answered_job(self, chat_id: int, since: float) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM jobs WHERE chat_id=? AND answer IS NOT NULL AND finished_at >= ? "
            "ORDER BY finished_at DESC, id DESC LIMIT 1", (chat_id, since)).fetchone()

    def active_or_recent_attachments(self, cutoff: float) -> list[str]:
        rows = self.conn.execute(
            "SELECT attachment FROM jobs WHERE attachment IS NOT NULL "
            "AND (status IN ('queued', 'running', 'paused_quota') OR finished_at IS NULL OR finished_at > ?)",
            (cutoff,),
        ).fetchall()
        return [row["attachment"] for row in rows]

    def reject_delivery(self, job_id: int, task_id: str) -> None:
        self.conn.execute("INSERT OR IGNORE INTO rejected_deliverables VALUES (?, ?)", (job_id, task_id))

    def delivery_rejected(self, job_id: int, task_id: str) -> bool:
        return self.conn.execute(
            "SELECT 1 FROM rejected_deliverables WHERE job_id=? AND task_id=?", (job_id, task_id)
        ).fetchone() is not None

    def job(self, job_id: int) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()

    def jobs(self, statuses: Iterable[str] | None = None, limit: int = 20, *,
             chat_id: int | None = None) -> list[sqlite3.Row]:
        if statuses is None:
            if chat_id is not None:
                return self.conn.execute(
                    "SELECT * FROM jobs WHERE chat_id=? ORDER BY id DESC LIMIT ?", (chat_id, limit),
                ).fetchall()
            return self.conn.execute("SELECT * FROM jobs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        wanted = tuple(statuses)
        marks = ",".join("?" * len(wanted))
        return self.conn.execute(f"SELECT * FROM jobs WHERE status IN ({marks}) ORDER BY id LIMIT ?",
                                 (*wanted, max(limit, 50))).fetchall()

    def cancel_jobs_not_owned_by(self, owner_id: int, now: float) -> int:
        return self.cancel_jobs_outside_allowlist((owner_id,), now)

    def cancel_jobs_outside_allowlist(self, user_ids: tuple[int, ...], now: float) -> int:
        marks = ",".join("?" * len(user_ids))
        return self.conn.execute(
            "UPDATE jobs SET status='canceled', finished_at=? "
            f"WHERE status IN ('queued', 'staging_attachment') AND chat_id NOT IN ({marks})",
            (now, *user_ids)).rowcount

    def update_job(self, job_id: int, **values: Any) -> None:
        columns = ", ".join(f"{name}=?" for name in values)
        self.conn.execute(f"UPDATE jobs SET {columns} WHERE id=?", (*values.values(), job_id))


# --------------------------------------------------------------------------- job processes

class JobProcess(Protocol):
    pid: int

    def poll(self) -> int | None: ...


Launcher = Callable[[list[str], Path, Path], JobProcess]
CliRunner = Callable[[list[str]], subprocess.CompletedProcess]


def oksoko_argv(*args: str) -> list[str]:
    """argv for this Oksoko installation's CLI, independent of PATH (never a shell string)."""
    return [sys.executable, "-I", "-B", "-c", _LAUNCHER, str(_SRC_ROOT), *args]


def _private_file(path: Path) -> int:
    return os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)


def default_launcher(argv: list[str], out_path: Path, err_path: Path) -> JobProcess:
    out_fd, err_fd = _private_file(out_path), _private_file(err_path)
    try:
        return subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=out_fd, stderr=err_fd,
                                start_new_session=True, close_fds=True, env=strip_free_tier_credentials())
    finally:
        os.close(out_fd)
        os.close(err_fd)


def default_cli(argv: list[str]) -> subprocess.CompletedProcess:
    command = oksoko_argv(*argv)
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        try:
            result = subprocess.run(command, stdout=out, stderr=err, timeout=120, check=False,
                                    env=strip_free_tier_credentials())
        except (OSError, subprocess.TimeoutExpired):
            return subprocess.CompletedProcess(argv, 1, "", "")
        out.seek(0)
        err.seek(0)
        raw = out.read(MAX_READ + 1)
        return subprocess.CompletedProcess(argv, result.returncode,
                                           raw.decode(errors="replace") if len(raw) <= MAX_READ else "",
                                           err.read(MAX_READ).decode(errors="replace"))


@contextmanager
def _open_project_file(root: Path, relative: Path, *, directory_identity: str | None = None):
    """Open a validated relative path without following any links below the root."""
    platform = get_platform()
    with ExitStack() as directories:
        if isinstance(platform, WindowsPlatform):
            info = directories.enter_context(platform.pin_directory(root, private=False))
            path, fd = root / relative, None
        else:
            fd = platform.open_directory(root)
            directories.callback(os.close, fd)
            info = os.fstat(fd)
            path = relative.name
        if directory_identity is not None and directory_identity != f"{info.st_dev}:{info.st_ino}":
            raise BotError("file_not_allowed")
        if fd is not None:
            for part in relative.parts[:-1]:
                fd = platform.open_directory(part, dir_fd=fd)
                directories.callback(os.close, fd)
        file_fd = platform.open_nofollow(path, os.O_RDONLY, dir_fd=fd, nonblocking=True)
        with os.fdopen(file_fd, "rb") as handle:
            yield handle


def _read_regular(root: Path, relative: Path) -> bytes | None:
    """Read a bounded regular file without following links inside the supplied root."""
    if relative.is_absolute() or not relative.parts or ".." in relative.parts:
        return None
    try:
        platform = get_platform()
        if isinstance(platform, WindowsPlatform):
            long_root = platform.resolve_long_path(root)
            resolved = platform.resolve_long_path(root / relative).relative_to(long_root)
            if (any(part.lower() == ".git" for part in long_root.parts)
                    or any(_excluded_project_file(path, DEFAULT_SENSITIVE_EXCLUDES) for path in (relative, resolved))):
                return None
            root, relative = long_root, resolved
        with _open_project_file(root, relative) as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                return None
            data = handle.read(MAX_READ + 1)
            return data if len(data) <= MAX_READ else None
    except FileNotFoundError:
        return b""
    except (OSError, ValueError):
        return None


def _excluded_project_file(path: Path, excludes: list[str]) -> bool:
    return (not path.parts or any(part.lower() == ".git" for part in path.parts)
            or _sensitive_entry(str(path), excludes))


def _check_attachment(
    project: Path, candidate: Path, excludes: list[str], *, directory_identity: str,
) -> tuple[Path, Path, bytes]:
    """Return the mentioned path, its resolved path, and the checked file bytes."""
    try:
        platform = get_platform()
        if isinstance(platform, WindowsPlatform):
            root = platform.resolve_long_path(platform.canonical_state_path(project))
        else:
            root = project.resolve(strict=True)
        if any(part.lower() == ".git" for part in root.parts):
            raise BotError("file_not_allowed")
        relative = candidate
        if candidate.is_absolute():
            relative = candidate.relative_to(project if candidate.is_relative_to(project) else root)
        if ".." in relative.parts or relative.anchor:
            raise BotError("file_not_allowed")
        if isinstance(platform, WindowsPlatform):
            resolved = platform.resolve_long_path(root / relative).relative_to(root)
        else:
            resolved = (root / relative).resolve(strict=True).relative_to(root)
        if any(_excluded_project_file(path, excludes) for path in (relative, resolved)):
            raise BotError("file_not_allowed")
        with _open_project_file(root, resolved, directory_identity=directory_identity) as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise BotError("file_not_allowed")
            if info.st_size > MAX_DOCUMENT_BYTES:
                raise BotError("file_too_large")
            if info.st_size == 0:
                raise BotError("file_empty")
            data = handle.read(MAX_DOCUMENT_BYTES + 1)
            after = os.fstat(handle.fileno())
            if len(data) > MAX_DOCUMENT_BYTES:
                raise BotError("file_too_large")
            if not data:
                raise BotError("file_empty")
            if (len(data) != info.st_size or after.st_nlink != 1
                    or after.st_mtime_ns != info.st_mtime_ns or after.st_ctime_ns != info.st_ctime_ns
                    or contains_private_key_content(data)):
                raise BotError("file_not_allowed")
    except FileNotFoundError:
        raise BotError("file_gone") from None
    except BotError:
        raise
    except (OSError, ValueError, RuntimeError):
        raise BotError("file_not_allowed") from None
    return relative, resolved, data


def _delivery_paths(manifest: dict[str, Any]) -> Iterable[tuple[dict[str, Any], Path]]:
    project = Path(manifest.get("project_rel_path", "."))
    for entry in manifest["files"]:
        yield entry, Path(entry["path"]).relative_to(project)


def _pid_alive(pid: int | None) -> bool:
    try:
        return get_platform().is_pid_alive(pid)
    except (OSError, PlatformUnsupportedError):
        return False


@dataclass
class Project:
    name: str
    path: str


def registered_projects(paths: OksokoPaths) -> list[Project]:
    from oksoko.conversation import is_conversation_project
    from oksoko.store import StateStore

    if not paths.db_file.exists():
        return []
    store = StateStore(paths.db_file, create=False, read_only=True)
    return [
        Project(name=project.name, path=project.canonical_path)
        for project in store.list_projects()
        if not is_conversation_project(project.canonical_path, paths)
    ]


def registered_project_identity(paths: OksokoPaths, project: Path) -> str | None:
    from oksoko.conversation import is_conversation_project
    from oksoko.store import StateStore, StoreError

    try:
        if is_conversation_project(project.resolve(), paths):
            return None
        store = StateStore(paths.db_file, create=False, read_only=True)
        return store.registered_directory_identity(project)
    except (StoreError, OSError, sqlite3.Error):
        return None


# --------------------------------------------------------------------------- the bot

class Bot:
    def __init__(
        self,
        api: Api,
        config: BotConfig,
        store: BotStore,
        work_dir: Path,
        *,
        projects: Callable[[], list[Project]],
        project_identity: Callable[[Path], str | None] = lambda project: None,
        sensitive_excludes: Callable[[], Iterable[str]] = tuple,
        launcher: Launcher = default_launcher,
        cli: CliRunner | None = None,
        clock: Callable[[], float] = time.time,
        log: Callable[[str], None] = lambda line: None,
        max_concurrent: int = MAX_CONCURRENT_JOBS,
        inbox_dir: Path | None = None,
        threads: ThreadRouter | None = None,
        pairing_hook: Callable[..., dict | None] | None = None,
        refresh_config: Callable[[], BotConfig] | None = None,
    ) -> None:
        self.api, self.config, self.store, self.work_dir = api, config, store, work_dir
        self.threads = threads
        self.pairing_hook = pairing_hook
        self.refresh_config = refresh_config
        self.projects, self.launcher, self.clock, self.log = projects, launcher, clock, log
        self.project_identity = project_identity
        self.sensitive_excludes = sensitive_excludes
        self.cli = cli or default_cli
        self.max_concurrent = max(1, int(max_concurrent))
        self.inbox_dir = inbox_dir if inbox_dir is not None else work_dir.parent / "inbox"
        self.procs: dict[int, JobProcess] = {}
        self._last_reconcile: dict[int, float] = {}
        self._inbox_sweep_after = ""
        work_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.cleanup_inbox(self.clock(), remove_unknown=True)

    # ---- Telegram output (only ever to the configured owner)
    def send(
        self,
        chat_id: int,
        text: str,
        buttons: list[list[tuple[str, str]]] | None = None,
        *,
        web_app: tuple[str, str] | None = None,
    ) -> int | None:
        """Send one message to the owner and return its Telegram message id when known."""
        if type(chat_id) is not int or chat_id not in self.config.allowed_user_ids:
            self.log("suppressed a message to a chat that is not the current owner")
            return None
        params: dict[str, Any] = {"chat_id": chat_id, "text": safe_text(text, scrub=(self.config.token,))}
        rows: list[list[dict[str, Any]]] = []
        if buttons:
            rows.extend(
                [{"text": safe_text(label, 64, scrub=(self.config.token,)), "callback_data": data}
                 for label, data in row]
                for row in buttons
            )
        if web_app is not None:
            label, url = web_app
            rows.append([{"text": safe_text(label, 64, scrub=(self.config.token,)), "web_app": {"url": url}}])
        if rows:
            params["reply_markup"] = {"inline_keyboard": rows}
        sent = self.api.call("sendMessage", **params)
        message_id = sent.get("message_id") if isinstance(sent, dict) else None
        return message_id if type(message_id) is int else None

    def _miniapp_button(self, chat_id: int) -> tuple[str, str] | None:
        if chat_id == self.config.allowed_user_id and self.config.miniapp_url:
            return msg("btn_miniapp"), self.config.miniapp_url
        return None

    def _new_card(self) -> str:
        return secrets.token_hex(8)

    def _button(self, card: str, label: str, action: str, payload: dict[str, Any], chat_id: int) -> tuple[str, str]:
        return label, self.store.new_callback(card, action, payload, chat_id, self.clock())

    def _attachment_excludes(self) -> list[str]:
        try:
            return [*DEFAULT_SENSITIVE_EXCLUDES, *self.sensitive_excludes()]
        except ValueError:
            raise BotError("file_not_allowed") from None

    def _file_buttons(self, job: sqlite3.Row, text: str) -> list[list[tuple[str, str]]]:
        try:
            excludes = self._attachment_excludes()
        except BotError:
            return []
        project = Path(job["project_path"])
        identity = self.project_identity(project)
        if identity is None:
            return []
        card = self._new_card()
        seen: set[Path] = set()
        buttons = []
        for candidate in _mentioned_paths(text):
            try:
                relative, resolved, data = _check_attachment(project, candidate, excludes, directory_identity=identity)
            except BotError:
                continue
            if resolved in seen:
                continue
            seen.add(resolved)
            payload = {"job_id": job["id"], "rel_path": str(relative), "resolved_path": str(resolved),
                       "directory_identity": identity,
                       "sha256": hashlib.sha256(data).hexdigest()}
            buttons.append([self._button(card, f"📎 {relative}", "send_file", payload, job["chat_id"])])
            if len(buttons) == MAX_ATTACHMENTS:
                break
        return buttons

    # ---- update handling
    def handle_update(self, update: dict[str, Any]) -> None:
        if self.refresh_config is not None:
            self.config = self.refresh_config()
        if "callback_query" in update:
            self._on_callback(update["callback_query"])
            return
        message = update.get("message")
        if not isinstance(message, dict):
            return  # edited messages, channel posts and other update types are ignored
        user = message.get("from")
        chat = message.get("chat")
        if not isinstance(user, dict) or not isinstance(chat, dict):
            return
        sender = user.get("id")
        private = (type(sender) is int and type(chat.get("id")) is int
                   and chat.get("type") == "private" and chat["id"] == sender)
        forwarded = any(key in message for key in
                        ("forward_origin", "forward_from", "forward_from_chat", "forward_date"))
        text = message.get("text")
        if private and not forwarded and isinstance(text, str) and self.pairing_hook is not None:
            from oksoko.telegram_pairing import PAIRING_PROMPT, is_pairing_command

            if is_pairing_command(text):
                name = " ".join(value for key in ("first_name", "last_name")
                                if isinstance(value := user.get(key), str))
                if self.pairing_hook("private", sender, sender, text, name, user.get("username")):
                    # This single fixed reply may go to an unapproved pairing candidate.
                    self.api.call("sendMessage", chat_id=sender, text=PAIRING_PROMPT)
                return
        if not private or sender not in self.config.allowed_user_ids:
            self.log("ignored message from unauthorized user or non-private chat")
            return
        if forwarded:
            self.send(int(chat["id"]), msg("forward_ignored"))
            return
        if self._on_thread_reply(int(chat["id"]), message, update.get("update_id")):
            return
        parent = self._replied_job(int(chat["id"]), message)
        if isinstance(text, str) and text.strip():
            self._on_text(int(chat["id"]), text.strip(), parent=parent)
        elif any(key in message for key in _UNSUPPORTED_MEDIA_KEYS):
            self.send(int(chat["id"]), msg("media_unsupported"))
        elif "photo" in message or "document" in message:
            self._on_media(int(chat["id"]), message, parent=parent)

    # ---- continuity with explicitly shared panel reports
    def _thread_call(self, method: str, **params: Any) -> Any:
        """Call the shared panel services. Any failure is reported, never misrouted to a new job."""
        assert self.threads is not None
        try:
            return getattr(self.threads, method)(bot_binding=bot_binding(self.config.token), **params)
        except Exception as exc:  # noqa: BLE001 - storage, provider and validation errors all fail closed
            self.log(f"panel thread {method} failed: {type(exc).__name__}")
            return None

    def _on_thread_reply(self, chat_id: int, message: dict[str, Any], update_id: Any) -> bool:
        """Route a reply to a shared panel report through the shared services. True when handled."""
        replied = message.get("reply_to_message")
        if self.threads is None or not isinstance(replied, dict) or type(replied.get("message_id")) is not int:
            return False
        source = replied["message_id"]
        try:
            link = self.threads.telegram_thread(user_id=chat_id, chat_id=chat_id, message_id=source,
                                                bot_binding=bot_binding(self.config.token))
        except Exception as exc:  # noqa: BLE001
            self.log(f"panel thread lookup failed: {type(exc).__name__}")
            self.send(chat_id, msg("thread_unavailable"))
            return True
        if link is None:
            return False
        if type(update_id) is not int:
            self.log("ignored a panel thread reply without an update id")
            return True
        text = message.get("text")
        if not isinstance(text, str) or not text.strip():
            self.send(chat_id, msg("thread_text_only"))
            return True
        text = text.strip()
        if len(text) > MAX_REQUEST:
            self.send(chat_id, msg("too_long"))
            return True
        if redact_secrets(text) != text or self.config.token in text:
            self.send(chat_id, msg("secret_refused"))
            return True
        norm = normalize(text)
        common = {"user_id": chat_id, "update_id": update_id, "chat_id": chat_id, "message_id": source}
        if norm in _STATUS_WORDS or text in _STATUS_WORDS:
            self._send_thread_status(chat_id, source, self._thread_call("telegram_status", **common))
        elif norm in _THREAD_CANCEL_WORDS or text in _THREAD_CANCEL_WORDS:
            self._send_thread_cancel(chat_id, self._thread_call("telegram_cancel", **common))
        else:
            result = self._thread_call("telegram_follow_up", text=text, **common)
            if result is None:
                self.send(chat_id, msg("thread_unavailable"))
            elif not result.get("duplicate"):
                output = safe_text(str(result.get("reply") or msg("no_output")), scrub=(self.config.token,))
                reply_id = self.send(chat_id, msg("thread_reply", output=output))
                if reply_id is not None:
                    self._thread_call("link_telegram_reply", user_id=chat_id, chat_id=chat_id,
                                      source_message_id=source, reply_message_id=reply_id, text=output)
        return True

    def _send_thread_status(self, chat_id: int, source: int, status: dict[str, Any] | None) -> None:
        if status is None:
            self.send(chat_id, msg("thread_unavailable"))
            return
        if status.get("duplicate"):
            return
        jobs = status.get("jobs") or []
        lines = [msg("thread_status_header")] + [
            msg("thread_status_line", title=job["title"], state=_PANEL_STATES.get(job["status"], job["status"]))
            for job in jobs
        ] if jobs else [msg("thread_no_jobs")]
        card = self._new_card()
        payload = {"message": source}
        row = [self._button(card, msg("btn_thread_status"), "thread_status", payload, chat_id)]
        if status.get("cancelable"):
            row.append(self._button(card, msg("btn_thread_cancel"), "thread_cancel", payload, chat_id))
        self.send(chat_id, "\n".join(lines), [row])

    def _send_thread_cancel(self, chat_id: int, result: dict[str, Any] | None) -> None:
        if result is None:
            self.send(chat_id, msg("thread_unavailable"))
        elif not result.get("duplicate"):
            count = len(result.get("canceled") or [])
            self.send(chat_id, msg("thread_canceled", count=count) if count else msg("thread_nothing_to_cancel"))

    def _on_thread_button(self, chat_id: int, action: str, payload: dict[str, Any]) -> None:
        # The button was already claimed once, for this owner chat, before it expired.
        source = payload.get("message")
        if self.threads is None or type(source) is not int:
            self.send(chat_id, msg("thread_unavailable"))
            return
        common = {"user_id": chat_id, "update_id": None, "chat_id": chat_id, "message_id": source}
        if action == "thread_status":
            self._send_thread_status(chat_id, source, self._thread_call("telegram_status", **common))
        else:
            self._send_thread_cancel(chat_id, self._thread_call("telegram_cancel", **common))

    def _replied_job(self, chat_id: int, message: dict[str, Any]) -> sqlite3.Row | None:
        """The job whose result message the owner answered with Telegram's reply, if any."""
        replied = message.get("reply_to_message")
        if not isinstance(replied, dict) or type(replied.get("message_id")) is not int:
            return None
        return self.store.job_for_message(chat_id, replied["message_id"])

    def _on_text(self, chat_id: int, text: str, *, parent: sqlite3.Row | None = None) -> None:
        norm = normalize(text)
        if norm in _HELP_WORDS or text in _HELP_WORDS:
            self.send(chat_id, msg("greeting"), web_app=self._miniapp_button(chat_id))
            return
        if norm in _STATUS_WORDS or text in _STATUS_WORDS:
            self._send_status(chat_id)
            return
        stop = _STOP_RE.match(norm)
        if stop:
            self._stop_job(chat_id, int(stop.group(1)))
            return
        self._on_request(chat_id, text, norm=norm, parent=parent)

    def _on_media(self, chat_id: int, message: dict[str, Any], *, parent: sqlite3.Row | None = None) -> None:
        attachment = _extract_attachment(message)
        if attachment is None:
            self.send(chat_id, msg("media_unsupported"))
            return
        caption = message.get("caption")
        if not isinstance(caption, str) or not caption.strip():
            self.send(chat_id, msg("media_caption_required"))
            return
        self._on_request(chat_id, caption.strip(), attachment=attachment, parent=parent)

    def _on_request(
        self, chat_id: int, text: str, *, norm: str | None = None,
        attachment: dict[str, str] | None = None, parent: sqlite3.Row | None = None,
    ) -> None:
        if len(text) > MAX_REQUEST:
            self.send(chat_id, msg("too_long"))
            return
        if redact_secrets(text) != text or self.config.token in text:
            self.send(chat_id, msg("secret_refused"))
            return
        if parent is not None:
            self._send_card(chat_id, Project(parent["project_name"], parent["project_path"]), text,
                            attachment=attachment, parent=int(parent["id"]))
            return
        projects = self.projects()
        if not projects:
            self.send(chat_id, msg("no_projects"))
            return
        matches = self._match_projects(norm if norm is not None else normalize(text), projects)
        if len(matches) == 1:
            self._send_card(chat_id, matches[0], text, attachment=attachment)
            return
        card = self._new_card()
        rows = []
        recent = self.store.last_answered_job(chat_id, self.clock() - FOLLOW_UP_WINDOW_SECONDS)
        if recent is not None:
            payload = {"name": recent["project_name"], "path": recent["project_path"], "text": text,
                       "parent": int(recent["id"])}
            if attachment is not None:
                payload["attachment"] = attachment
            label = msg("btn_follow_up", job=recent["id"], project=recent["project_name"])
            rows.append([self._button(card, label, "pick", payload, chat_id)])
        for p in (matches or projects)[:8]:
            payload: dict[str, Any] = {"name": p.name, "path": p.path, "text": text}
            if attachment is not None:
                payload["attachment"] = attachment
            rows.append([self._button(card, p.name, "pick", payload, chat_id)])
        rows.append([self._button(card, msg("btn_cancel"), "dismiss", {}, chat_id)])
        self.send(chat_id, msg("choose_project"), rows)

    def _match_projects(self, norm_text: str, projects: list[Project]) -> list[Project]:
        found: dict[str, Project] = {}
        for project in projects:
            names = {project.name, Path(project.path).name}
            names.update(alias for alias, target in self.config.aliases.items() if target == project.path)
            if any(name_in_text(n, norm_text) for n in names):
                found[project.path] = project
        return list(found.values())

    def _send_card(
        self, chat_id: int, project: Project, text: str,
        *, attachment: dict[str, str] | None = None, parent: int | None = None,
    ) -> None:
        card = self._new_card()
        payload: dict[str, Any] = {"name": project.name, "path": project.path, "text": text}
        body = msg("card", project=project.name, text=text)
        if parent is not None:
            payload["parent"] = parent
            body = msg("card_follow_up", parent=parent, project=project.name, text=text)
        if attachment is not None:
            payload["attachment"] = attachment
            body = f"{body}\n{msg('card_attachment', name=attachment['name'])}"
        self.send(chat_id, body, [[
            self._button(card, msg("btn_start"), "start", payload, chat_id),
            self._button(card, msg("btn_start_write"), "start_write", payload, chat_id),
            self._button(card, msg("btn_cancel"), "dismiss", {}, chat_id),
        ]])

    def _on_callback(self, query: dict[str, Any]) -> None:
        query_id = query.get("id")
        sender = (query.get("from") or {}).get("id")
        message = query.get("message") or {}
        chat = message.get("chat") or {}
        chat_id = chat.get("id")
        if (type(sender) is not int or sender not in self.config.allowed_user_ids
                or chat_id != sender or chat.get("type") != "private"):
            self.log("ignored button press from unauthorized user or non-private chat")
            return
        created: list[int] = []
        missing_attachment = False

        def on_claim(action: str, payload: dict[str, Any]) -> None:
            nonlocal missing_attachment
            # The approval and the job row commit together: no window where one exists without the other.
            if action in ("start", "start_write"):
                attachment = payload.get("attachment")
                created.append(self.store.add_job(
                    chat_id, payload["path"], payload["name"], payload["text"], self.clock(),
                    scope="workspace_write" if action == "start_write" else "read_only",
                    parent_job=self._parent_id(payload, chat_id),
                    status="staging_attachment" if attachment is not None else "queued",
                    attachment=json.dumps(attachment) if attachment is not None else None,
                ))
            elif action == "rerun":
                job = self.store.job(payload["job"])
                if job is not None and job["chat_id"] == chat_id:
                    attachment = _parse_attachment(job["attachment"])
                    if job["attachment"] is not None and not self._attachment_file_present(attachment):
                        missing_attachment = True
                        return
                    created.append(self.store.add_job(chat_id, job["project_path"], job["project_name"],
                                                      job["text"], self.clock(), scope=job["scope"],
                                                      attachment=job["attachment"], parent_job=job["parent_job"]))
            elif action == "reject":
                self.store.reject_delivery(payload["job"], payload["task"])
            elif action == "quota_fresh":
                job = self.store.job(payload["job"])
                if (job is not None and job["chat_id"] == chat_id and job["status"] == "paused_quota"
                        and job["task_id"] == payload["task"] and self.store.fresh_job(job["id"]) is None):
                    attachment = _parse_attachment(job["attachment"])
                    if job["attachment"] is not None and not self._attachment_file_present(attachment):
                        missing_attachment = True
                        return
                    created.append(self.store.add_job(
                        chat_id, job["project_path"], job["project_name"], job["text"], self.clock(),
                        scope=job["scope"], agent=payload["agent"], attachment=job["attachment"],
                        parent_job=job["parent_job"], fresh_from_job=job["id"], quota_binding=json.dumps(payload),
                    ))

        claimed = self.store.consume_callback(str(query.get("data") or ""), chat_id, self.clock(), on_claim)
        if claimed is not None and claimed[0] == "send_file":
            self._on_send_file(chat_id, query_id, claimed[1])
            return
        self._quietly("answerCallbackQuery", callback_query_id=query_id,
                      text=None if claimed else msg("expired"))
        if claimed is None:
            return
        action, payload = claimed
        if action != "diff" and message.get("message_id"):
            self._quietly("editMessageReplyMarkup", chat_id=chat_id, message_id=message["message_id"],
                          reply_markup={"inline_keyboard": []})
        if action == "dismiss":
            self.send(chat_id, msg("dismissed"))
        elif action == "pick":
            self._send_card(chat_id, Project(payload["name"], payload["path"]), payload["text"],
                            attachment=payload.get("attachment"), parent=self._parent_id(payload, chat_id))
        elif action == "quota_fresh":
            fresh = self.store.fresh_job(payload["job"])
            if fresh is not None:
                notification = "quota_fresh_queued" if created else "quota_fresh_exists"
                self.send(chat_id, msg(notification, original=payload["job"], job=fresh["id"]))
            else:
                self.send(chat_id, msg("rerun_file_gone") if missing_attachment
                          else msg("quota_changed", job=payload["job"]))
        elif created:
            job_id = created[0]
            self.tick()
            job = self.store.job(job_id)
            if job is not None and job["status"] == "queued":
                self.send(chat_id, msg("queued", job=job_id, project=job["project_name"]))
        elif action == "rerun":
            self.send(chat_id, msg("rerun_file_gone") if missing_attachment else msg("unknown_job", job=payload["job"]))
        elif action == "stop":
            self._stop_job(chat_id, int(payload["job"]))
        elif action in ("diff", "apply", "reject"):
            self._on_delivery(chat_id, action, payload)
        elif action in ("switch", "wait"):
            self._on_quota(chat_id, action, payload)
        elif action in ("thread_status", "thread_cancel"):
            self._on_thread_button(chat_id, action, payload)

    def _parent_id(self, payload: dict[str, Any], chat_id: int) -> int | None:
        """A follow-up's parent job, only when it still exists in this chat and project."""
        parent = payload.get("parent")
        if type(parent) is not int:
            return None
        job = self.store.job(parent)
        if job is None or job["chat_id"] != chat_id or job["project_path"] != payload.get("path"):
            return None
        return parent

    def _thread_context(self, job: sqlite3.Row) -> str:
        """The earlier requests and answers this job continues, oldest first and bounded."""
        exchanges: list[tuple[int, str, str]] = []
        seen = {int(job["id"])}
        parent_id = job["parent_job"]
        while type(parent_id) is int and parent_id not in seen and len(exchanges) < MAX_THREAD_DEPTH:
            parent = self.store.job(parent_id)
            if parent is None or parent["project_path"] != job["project_path"]:
                break
            seen.add(parent_id)
            exchanges.append((parent_id, parent["text"], parent["answer"] or "(no answer was recorded)"))
            parent_id = parent["parent_job"]
        if not exchanges:
            return ""
        parts: list[str] = []
        budget = MAX_THREAD_CONTEXT
        for job_id, request, answer in exchanges:  # newest first, so the closest exchange survives the budget
            block = f"Earlier request (#{job_id}):\n{request}\n\nYour answer (#{job_id}):\n{answer}"
            if len(block) > budget:
                break
            parts.insert(0, block)
            budget -= len(block)
        if not parts:
            return ""
        return ("This message continues an earlier conversation with the owner in this project. "
                "Use it as context; the owner's new message comes last.\n\n"
                + "\n\n".join(parts) + "\n\nThe owner's new message:\n")

    def _download_attachment(self, attachment: dict[str, Any] | None) -> tuple[str, bytes, str]:
        if not isinstance(attachment, dict) or not isinstance(attachment.get("file_id"), str):
            raise BotError("incoming_file_failed")
        kind = "photo" if attachment.get("kind") == "photo" else "document"
        name = _sanitize_filename(attachment.get("name"), kind=kind)
        try:
            info = self.api.call("getFile", file_id=attachment["file_id"])
        except BotError as exc:
            self.log(safe_text(f"incoming attachment getFile failed: {exc}", scrub=(self.config.token,)))
            raise BotError("incoming_file_failed")
        if not isinstance(info, dict):
            self.log("incoming attachment getFile returned invalid response")
            raise BotError("incoming_file_failed")
        file_size = info.get("file_size")
        if type(file_size) is not int or file_size < 0:
            self.log("incoming attachment refused: missing file_size")
            raise BotError("incoming_file_size_missing")
        if file_size > MAX_INCOMING_BYTES:
            self.log(f"incoming attachment refused: file_size={file_size} exceeds limit")
            raise BotError("incoming_file_too_large")
        file_path = info.get("file_path")
        if not isinstance(file_path, str) or not file_path.strip():
            self.log("incoming attachment refused: missing file_path")
            raise BotError("incoming_file_failed")
        limit = min(file_size, MAX_INCOMING_BYTES)
        try:
            data = self.api.download_file(file_path, limit=limit)
        except _IncomingFileTooLarge:
            self.log("incoming attachment refused: download exceeded declared size limit")
            raise BotError("incoming_file_too_large")
        except BotError as exc:
            self.log(safe_text(f"incoming attachment download failed: {exc}", scrub=(self.config.token,)))
            raise BotError("incoming_file_failed")
        if len(data) > limit:
            self.log("incoming attachment refused: download exceeded declared size limit")
            raise BotError("incoming_file_too_large")
        if len(data) != file_size:
            self.log("incoming attachment refused: incomplete download")
            raise BotError("incoming_file_failed")
        return name, data, kind

    def _prepare_attachment(self, job: sqlite3.Row) -> None:
        job_id = job["id"]
        directory = self.inbox_dir / str(job_id)
        try:
            name, data, kind = self._download_attachment(_parse_attachment(job["attachment"]))
            # An interrupted write is never reused as evidence of a complete download.
            self._remove_inbox_dir(directory)
            dest = self._store_inbox_file(job_id, name, data, kind=kind)
        except (BotError, OSError, ValueError) as exc:
            self._remove_inbox_dir(directory)
            if isinstance(exc, OSError):
                self.log(safe_text(f"incoming attachment save failed (job={job_id}): {exc}",
                                   scrub=(self.config.token,)))
            message = str(exc) if isinstance(exc, BotError) else "incoming_file_failed"
            self.store.update_job(job_id, status="failed", finished_at=self.clock())
            self.send(job["chat_id"], msg(message))
            return
        meta = {"name": dest.name, "path": str(dest), "size": len(data), "kind": kind}
        self.store.update_job(job_id, status="queued", attachment=json.dumps(meta, ensure_ascii=False))

    def _store_inbox_file(self, job_id: int, name: str, data: bytes, *, kind: str) -> Path:
        safe_name = _sanitize_filename(name, kind=kind)
        platform = get_platform()
        if isinstance(platform, WindowsPlatform):
            platform.ensure_private_directory(self.inbox_dir, parents=True)
        else:
            self.inbox_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        job_dir = self.inbox_dir / str(job_id)
        dest = job_dir / safe_name
        with ExitStack() as directories:
            if isinstance(platform, WindowsPlatform):
                directories.enter_context(platform.pin_directory(self.inbox_dir))
            else:
                if self.inbox_dir.is_symlink():
                    raise OSError("inbox directory must not be a symlink")
                os.chmod(self.inbox_dir, 0o700)
            job_dir.mkdir(mode=0o700)
            if isinstance(platform, WindowsPlatform):
                directories.enter_context(platform.pin_directory(job_dir))
            else:
                os.chmod(job_dir, 0o700)
            fd = platform.open_nofollow(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
            with os.fdopen(fd, "wb") as handle:
                if not isinstance(platform, WindowsPlatform):
                    os.fchmod(handle.fileno(), 0o600)
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            if not isinstance(platform, WindowsPlatform):
                for directory in (job_dir, self.inbox_dir, self.inbox_dir.parent):
                    dir_fd = platform.open_directory(directory)
                    try:
                        os.fsync(dir_fd)
                    finally:
                        os.close(dir_fd)
            return dest.resolve()

    def _attachment_file_present(self, attachment: dict[str, Any] | None) -> bool:
        if attachment is None:
            return False
        raw_path, size = attachment.get("path"), attachment.get("size")
        if not isinstance(raw_path, str) or not raw_path or type(size) is not int:
            return False
        path = Path(raw_path)
        try:
            relative = path.relative_to(self.inbox_dir.resolve())
            if (self.inbox_dir.is_symlink() or len(relative.parts) != 2 or ".." in relative.parts
                    or not relative.parts[0].isdigit() or attachment.get("name") != relative.name):
                return False
            with _open_project_file(self.inbox_dir, relative) as handle:
                info = os.fstat(handle.fileno())
                return stat.S_ISREG(info.st_mode) and info.st_size == size
        except (OSError, ValueError):
            return False

    def _on_send_file(self, chat_id: int, query_id: str, payload: dict[str, Any]) -> None:
        job_id = payload["job_id"]
        job = self.store.job(job_id)
        try:
            if job is None or job["chat_id"] != chat_id:
                raise BotError("file_not_allowed")
            project = Path(job["project_path"])
            identity = self.project_identity(project)
            if identity is None or identity != payload.get("directory_identity") or not payload.get("sha256"):
                raise BotError("file_not_allowed")
            relative, resolved, data = _check_attachment(project, Path(payload["rel_path"]),
                                                         self._attachment_excludes(), directory_identity=identity)
            if str(resolved) != payload.get("resolved_path") or hashlib.sha256(data).hexdigest() != payload["sha256"]:
                raise BotError("file_not_allowed")
        except BotError as exc:
            self.log(safe_text(f"attachment refused (job={job_id}, reason={exc})", scrub=(self.config.token,)))
            self._quietly("answerCallbackQuery", callback_query_id=query_id, text=msg(str(exc)))
            return
        self._quietly("answerCallbackQuery", callback_query_id=query_id)
        filename = safe_text(relative.name, scrub=(self.config.token,))
        try:
            self.api.call("sendDocument", chat_id=chat_id, files={"document": (filename, data)})
        except BotError:
            self.log(safe_text(f"attachment upload failed (job={job_id})", scrub=(self.config.token,)))
            self._quietly("sendMessage", chat_id=chat_id, text=msg("file_upload_failed"))
            return
        self.log(safe_text(f"attachment sent (job={job_id})", scrub=(self.config.token,)))

    def _quietly(self, method: str, **params: Any) -> None:
        try:
            if isinstance(params.get("text"), str):
                params["text"] = safe_text(params["text"], scrub=(self.config.token,))
            self.api.call(method, **params)
        except BotError as exc:
            self.log(f"{method} failed: {exc}")

    def _send_status(self, chat_id: int) -> None:
        jobs = [j for j in self.store.jobs(chat_id=chat_id) if (
            j["status"] in (*_ACTIVE, "paused_quota") or (j["finished_at"] or 0) > self.clock() - 24 * 3600)][:10]
        if not jobs:
            self.send(chat_id, msg("no_jobs"), web_app=self._miniapp_button(chat_id))
            return
        lines = [msg("status_header")] + [
            msg("status_line", job=j["id"], project=j["project_name"], state=msg(f"state_{j['status']}"))
            for j in jobs]
        buttons = [[self._button(self._new_card(), msg("btn_quota_job", job=j["id"]), "switch",
                                 {"job": j["id"]}, chat_id)]
                   for j in jobs if j["status"] == "paused_quota"]
        self.send(chat_id, "\n".join(lines), buttons, web_app=self._miniapp_button(chat_id))

    # ---- job lifecycle
    def _stop_job(self, chat_id: int, job_id: int) -> None:
        job = self.store.job(job_id)
        if job is None or job["chat_id"] != chat_id:
            self.send(chat_id, msg("unknown_job", job=job_id))
            return
        if job["status"] in ("queued", "staging_attachment"):
            self.store.update_job(job_id, status="canceled", finished_at=self.clock())
            self.send(chat_id, msg("canceled", job=job_id, project=job["project_name"]))
            return
        if job["status"] == "paused_quota":
            if self._cancel_paused(job):
                self.send(chat_id, msg("canceled", job=job_id, project=job["project_name"]))
            else:
                self.send(chat_id, msg("quota_cancel_failed", job=job_id))
            return
        if job["status"] != "running":
            self.send(chat_id, msg("already_done", job=job_id))
            return
        self.store.update_job(job_id, stop_requested=1)
        self.send(chat_id, msg("stopping", job=job_id))
        self._try_cancel(self.store.job(job_id))

    def _try_cancel(self, job: sqlite3.Row) -> None:
        task = self._task_lookup(job).get("task")
        if task is None:
            return  # not registered by the engine yet; tick() retries
        result = self.cli(["--project", job["project_path"], "--json", "cancel", str(task["task_id"])])
        if result.returncode == 0:
            self.store.update_job(job["id"], task_id=str(task["task_id"]), stop_requested=2)
        else:
            self.log(f"cancel of job {job['id']} failed; will retry")

    def _task_lookup(self, job: sqlite3.Row, *, reconcile: bool = False) -> dict[str, Any]:
        flags = ["--reconcile"] if reconcile else []
        result = self._cli_json(job, "task-status", job["idempotency_key"], *flags)
        task = result.get("task")
        if task is not None and (task.get("role") != "director"
                                 or (job["task_id"] and task.get("task_id") != job["task_id"])):
            return {}
        return result

    def _cli_json(self, job: sqlite3.Row, *args: str) -> dict[str, Any]:
        result = self.cli(["--project", job["project_path"], "--json", *args])
        if result.returncode != 0:
            return {}
        try:
            data = json.loads(result.stdout)
        except (ValueError, TypeError, RecursionError):
            return {}
        return data if isinstance(data, dict) else {}

    def _inspect_delivery(self, job: sqlite3.Row, task_id: str) -> tuple[Path, dict[str, Any], str] | None:
        info = self._cli_json(job, "deliverables", "inspect", task_id)
        manifest = info.get("manifest")
        directory = info.get("deliverable_dir")
        digest = info.get("manifest_sha256")
        if (info.get("verified") is not True or info.get("task_id") != task_id
                or not isinstance(manifest, dict) or not isinstance(directory, str)
                or not isinstance(digest, str) or re.fullmatch(r"[0-9a-f]{64}", digest) is None):
            return None
        return Path(directory), manifest, digest

    def _send_deliveries(self, job: sqlite3.Row, outcome: dict[str, Any], *, answered: bool = False) -> None:
        parent = job["task_id"]
        chat_id = job["chat_id"]
        task = self._task_lookup(job).get("task") if parent else None
        workers = {child["task_id"] for child in (task or {}).get("children", [])
                   if child.get("role") == "worker" and child.get("status") == "succeeded"}
        if parent and outcome.get("task_id") == parent:
            workers.update(worker["task_id"] for worker in outcome.get("worker_results", [])
                           if worker.get("task_id") and worker.get("status") == "succeeded")
        sent = False
        for task_id in sorted(workers):
            info = self._inspect_delivery(job, task_id)
            if not info or self.store.delivery_rejected(job["id"], task_id):
                continue
            _, manifest, digest = info
            files = [str(relative) for _, relative in _delivery_paths(manifest)]
            card = self._new_card()
            payload = {"job": job["id"], "task": task_id, "digest": digest}
            card_id = self.send(chat_id, msg("delivery_card", job=job["id"], count=len(files), files="\n".join(files)), [[
                self._button(card, msg("btn_diff"), "diff", payload, chat_id),
                self._button(card, msg("btn_apply"), "apply", payload, chat_id),
                self._button(card, msg("btn_reject"), "reject", payload, chat_id),
            ]])
            if card_id is not None and job["answer"]:
                self.store.link_message(chat_id, card_id, job["id"])
            sent = True
        if not sent:
            self.send(chat_id, msg("delivery_none" if answered else "delivery_missing", job=job["id"]))

    def _on_delivery(self, chat_id: int, action: str, payload: dict[str, Any]) -> None:
        job_id, task_id = payload["job"], payload["task"]
        job = self.store.job(job_id)
        if not job or job["chat_id"] != chat_id:
            return
        if action == "reject":
            self.send(chat_id, msg("delivery_rejected", job=job_id))
            return
        if self.store.delivery_rejected(job_id, task_id):
            self.send(chat_id, msg("delivery_rejected", job=job_id))
            return
        info = self._inspect_delivery(job, task_id)
        if not info or info[2] != payload["digest"]:
            self.send(chat_id, msg("delivery_changed"))
            return
        directory, manifest, digest = info
        if action == "diff":
            self.send(chat_id, self._preview_diff(Path(job["project_path"]), directory, manifest))
            return
        result = self.cli(["--project", job["project_path"], "--json", "deliverables", "apply",
                           task_id, "--confirm", "--expect-manifest-sha256", digest])
        if result.returncode != 0:
            stderr = result.stderr or ""
            lines = stderr.splitlines()
            first_line = lines[0] if lines else ""
            self.log(safe_text(f"delivery apply failed (job={job_id}, task={task_id!r}, rc={result.returncode}): "
                               f"{first_line}", 300, scrub=(self.config.token,)))
            conflict = _RESTORE_CONFLICT.search(stderr)
            if DELIVERABLE_MANIFEST_CHANGED in stderr:
                self.send(chat_id, msg("delivery_changed"))
            elif conflict:
                # Restore errors already name a checkout-relative path using repr().
                path = safe_text(conflict[2], scrub=(self.config.token,))
                card = self._new_card()
                self.send(chat_id, msg("delivery_conflict", job=job_id, path=path), [[
                    self._button(card, msg("btn_rerun"), "rerun", {"job": job_id}, chat_id),
                ]])
            else:
                self.send(chat_id, msg("delivery_apply_failed", job=job_id))
            return
        try:
            count = json.loads(result.stdout)["applied_count"]
        except (ValueError, KeyError, TypeError):
            count = len(manifest["files"])
        self.send(chat_id, msg("delivery_applied", job=job_id, count=count))

    def _preview_diff(self, project: Path, directory: Path, manifest: dict[str, Any]) -> str:
        chunks = []
        remaining = MAX_TEXT - len(msg("diff_truncated")) - 1
        for index, (entry, relative) in enumerate(_delivery_paths(manifest)):
            if index >= MAX_DIFF_FILES:
                return "".join(chunks) + "\n" + msg("diff_truncated")
            current = _read_regular(project, relative)
            proposed = (b"" if entry["status"] == "D"
                        else _read_regular(directory / "files", Path(entry["path"])))
            if (current is None or proposed is None or b"\0" in current or b"\0" in proposed
                    or entry.get("mode") == "120000"
                    or (entry["status"] != "D" and hashlib.sha256(proposed).hexdigest() != entry["sha256"])):
                lines = [msg("diff_skipped", path=relative) + "\n"]
            else:
                # Redact complete files before selecting diff context. A redaction
                # can span lines that would otherwise land outside a diff hunk.
                before, after = (safe_text(data.decode(errors="replace"), MAX_READ * 4,
                                           scrub=(self.config.token,)).splitlines(keepends=True)
                                 for data in (current, proposed))
                if max(len(before), len(after)) > MAX_DIFF_LINES:
                    lines = [msg("diff_skipped", path=relative)]
                else:
                    lines = difflib.unified_diff(before, after, fromfile=f"a/{relative}", tofile=f"b/{relative}")
            for line in lines:
                line = line.rstrip("\n")
                if len(line) + 1 > remaining:
                    chunks.append(line[:remaining])
                    return "".join(chunks) + "\n" + msg("diff_truncated")
                chunks.extend((line, "\n"))
                remaining -= len(line) + 1
        return "".join(chunks).rstrip() or msg("diff_empty")

    def _send_quota_card(self, job: sqlite3.Row) -> None:
        card = self._new_card()
        chat_id = job["chat_id"]
        payload = {"job": job["id"]}
        self.send(chat_id, msg("paused_quota", job=job["id"], project=job["project_name"]), [[
            self._button(card, msg("btn_switch"), "switch", payload, chat_id),
            self._button(card, msg("btn_wait"), "wait", payload, chat_id),
        ]])

    def _cancel_paused(self, job: sqlite3.Row) -> bool:
        task = self._task_lookup(job).get("task") or {}
        if not job["task_id"] or task.get("status") != "paused_quota":
            return False
        result = self._cli_json(job, "cancel", job["task_id"])
        if result.get("status") != "canceled":
            return False
        self.store.update_job(job["id"], status="canceled", finished_at=self.clock())
        return True

    def _on_quota(self, chat_id: int, action: str, payload: dict[str, Any]) -> None:
        job_id = payload["job"]
        job = self.store.job(job_id)
        if not job or job["chat_id"] != chat_id or job["status"] != "paused_quota":
            self.send(chat_id, msg("already_done", job=job_id))
            return
        if action == "wait":
            self.send(chat_id, msg("quota_waiting", job=job_id))
            return
        existing = self.store.fresh_job(job_id)
        if existing is not None:
            self.send(chat_id, msg("quota_fresh_exists", original=job_id, job=existing["id"]))
            return
        lookup = self._task_lookup(job)
        task, target = self._quota_target(job, lookup)
        if target is None:
            self.send(chat_id, msg("quota_changed", job=job_id))
            return
        alternate = self._alternate_agent(job, target, lookup.get("allowed_providers", []))
        if alternate is None:
            self.send(chat_id, msg("quota_no_account", job=job_id))
            return
        agent, account = alternate
        attachment = _parse_attachment(job["attachment"])
        if job["attachment"] is not None and not self._attachment_file_present(attachment):
            self.send(chat_id, msg("rerun_file_gone"))
            return
        children = task.get("children", [])
        completed = [item["task_id"] for item in children if item["status"] == "succeeded"]
        retained = [item["task_id"] for item in [task, *children]
                    if item.get("retained_worktree") or item.get("retained_delivery")]
        role = target["role"]
        approval = {"job": job_id, "task": task["task_id"], "target": target["task_id"],
                    "source": target["assigned"], "role": role, "agent": agent, "account": account}
        card = self._new_card()
        self.send(chat_id, msg("quota_fresh", job=job_id, completed=", ".join(completed) or "—",
                               retained=", ".join(retained) or "—", agent=agent, role=msg(f"quota_{role}")), [[
            self._button(card, msg("btn_fresh"), "quota_fresh", approval, chat_id),
            self._button(card, msg("btn_cancel"), "dismiss", {}, chat_id),
        ]])

    @staticmethod
    def _quota_target(job: sqlite3.Row, lookup: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any] | None]:
        task = lookup.get("task") or {}
        if task.get("task_id") != job["task_id"] or task.get("status") != "paused_quota" or task.get("active"):
            return task, None
        workers = [child for child in task.get("children", [])
                   if child.get("role") == "worker" and child.get("status") == "paused_quota"]
        if workers:
            # A Telegram write job has exactly one worker in its recipe.
            return task, workers[0] if job["scope"] == "workspace_write" and len(workers) == 1 else None
        return task, task

    def _quota_profiles(self, job: sqlite3.Row) -> dict[str, dict[str, Any]]:
        return {entry["provider"]: entry for entry in self._cli_json(job, "agents", "list").get("adapters", [])
                if entry.get("profile")}

    def _alternate_agent(
        self, job: sqlite3.Row, target: dict[str, Any], allowed: list[str], *, selected: str | None = None,
    ) -> tuple[str, str] | None:
        profiles = self._quota_profiles(job)
        source = target.get("assigned")
        original = profiles.get(source, {}).get("profile", {})
        provider = original.get("provider")
        if not provider:
            return None
        provider = "agy" if original.get("agent") == "agy" else _PROVIDER_ALIASES.get(provider, provider)
        quota = self._cli_json(job, "quota")
        if quota.get("clock_skew_suspected"):
            return None
        now = datetime.fromtimestamp(self.clock(), tz=timezone.utc)
        candidates = []
        # Antigravity's configured pool names the account. Its usage snapshot also names the model group.
        source_quota = quota.get("quotas", {}).get(source, {}) if provider == "agy" else {}
        source_pool = source_quota.get("quota_pool") if isinstance(source_quota, dict) else None
        # The Telegram write recipe delegates edits and leaves its coordinator read-only.
        required = ("headless_exec", f"{target['role']}_capable",
                    "file_editing" if target["role"] == "worker" else "readonly_sandbox")
        for name in allowed:
            if selected is not None and name != selected:
                continue
            entry = profiles.get(name, {})
            profile = entry.get("profile", {})
            candidate_provider = profile.get("provider")
            candidate_provider = ("agy" if profile.get("agent") == "agy"
                                  else _PROVIDER_ALIASES.get(candidate_provider, candidate_provider))
            pool_id = profile.get("quota_pool")
            capabilities = entry.get("capabilities", {})
            if (name == source or candidate_provider != provider
                    or any(capabilities.get(cap) not in ("supported", "partial") for cap in required)
                    or not entry.get("account_binding")
                    or profile.get("auth_profile") == original.get("auth_profile")
                    or not pool_id or pool_id == original.get("quota_pool")
                    or not (entry.get("enabled") and entry.get("installed") and entry.get("healthy"))
                    or entry.get("authenticated") is False or entry.get("managed_execution_block")
                    or (entry.get("billing_mode") != "subscription" and not entry.get("billing_ack"))):
                continue
            try:
                snapshot = QuotaSnapshot.from_dict(quota["quotas"][name])
            except (KeyError, ValueError, TypeError):
                continue
            if provider == "agy":
                account_pool = pool_id
                pool_id = snapshot.effective_quota_pool
                model = profile.get("model", "default")
                if (snapshot.provider != name or not snapshot.auth_profile
                        or snapshot.auth_profile != profile.get("auth_profile")
                        or snapshot.confidence != "high" or snapshot.model_scope in ("default", "unknown")
                        or (model != "default" and snapshot.model_scope != model)
                        or not pool_id.startswith(f"{account_pool}:")
                        or pool_id not in snapshot.model_pools
                        or pool_id in (original.get("quota_pool"), source_pool)):
                    continue
            pool = quota.get("quota_pools", {}).get(pool_id, {})
            if provider == "agy" and (pool.get("auth_profile") != snapshot.auth_profile
                                      or name not in pool.get("members", [])):
                continue
            capacity = pool.get("bottleneck_remaining_pct")
            reserve = quota.get("reserves", {}).get(name, 0)
            if (pool.get("fresh") is not True or pool.get("availability") not in ("available", "limited")
                    or type(capacity) not in (int, float) or type(reserve) not in (int, float)
                    or not 0 <= reserve < capacity <= 100):
                continue
            own_capacity = snapshot.bottleneck_remaining_pct()
            if (snapshot.is_fresh(now) and not snapshot.has_provider_denial
                    and snapshot.availability.value in ("available", "limited")
                    and snapshot.effective_quota_pool == pool_id and own_capacity is not None
                    and own_capacity > reserve):
                candidates.append((min(capacity, own_capacity) - reserve, name))
        if not candidates:
            return None
        agent = max(candidates)[1]
        return agent, profiles[agent]["account_binding"]

    def _quota_binding_valid(self, original: sqlite3.Row | None, binding: dict[str, Any]) -> bool:
        if original is None or original["status"] != "paused_quota":
            return False
        lookup = self._task_lookup(original, reconcile=True)
        task, target = self._quota_target(original, lookup)
        if (target is None or task["task_id"] != binding["task"]
                or (target["task_id"], target["role"], target["assigned"])
                != (binding["target"], binding["role"], binding["source"])):
            return False
        alternate = self._alternate_agent(original, target, lookup["allowed_providers"], selected=binding["agent"])
        return alternate == (binding["agent"], binding["account"])

    def tick(self) -> None:
        """Reap finished jobs, retry pending stops and start queued jobs within the caps."""
        now = self.clock()
        self.store.cancel_jobs_outside_allowlist(self.config.allowed_user_ids, now)
        for job in self.store.jobs(["staging_attachment"]):
            self._prepare_attachment(job)
        for job in self.store.jobs(["running"]):
            proc = self.procs.get(job["id"])
            if proc is not None:
                if proc.poll() is None:
                    if job["stop_requested"] == 1:
                        self._try_cancel(job)
                    continue
                self.procs.pop(job["id"], None)
                outcome = self._read_outcome(job["id"])
                if outcome.get("status") in ("canceled", "succeeded", "paused_quota", "needs_review", "blocked", "failed"):
                    self._finish(job, outcome)
                else:
                    self._reconcile_orphan(job, now, process_exited=True)
            else:
                self._reconcile_orphan(job, now)
        running = self.store.jobs(["running"])
        busy = {j["project_path"] for j in running}
        slots = self.max_concurrent - len(running)
        for job in self.store.jobs(["queued"]):
            if slots <= 0:
                break
            if job["project_path"] in busy:
                continue
            if self._launch(job):
                busy.add(job["project_path"])
                slots -= 1
        self.cleanup_inbox(now, limit=INBOX_CLEANUP_BATCH)

    def _active_inbox_dirs(self, cutoff: float) -> set[Path]:
        active: set[Path] = set()
        for raw in self.store.active_or_recent_attachments(cutoff):
            attachment = _parse_attachment(raw)
            if not attachment or not isinstance(attachment.get("path"), str):
                continue
            try:
                active.add(Path(attachment["path"]).parent.resolve())
            except OSError:
                continue
        return active

    def _remove_inbox_dir(self, path: Path) -> bool:
        try:
            if path.is_symlink() or not path.exists():
                return False
            shutil.rmtree(path)
            return True
        except OSError as exc:
            self.log(safe_text(f"inbox cleanup failed ({path.name}): {exc}", scrub=(self.config.token,)))
            return False

    def cleanup_inbox(self, now: float, *, limit: int | None = None, remove_unknown: bool = False) -> int:
        if not self.inbox_dir.exists() or self.inbox_dir.is_symlink():
            return 0
        try:
            names = sorted(os.listdir(self.inbox_dir))
        except OSError:
            return 0
        if not names:
            self._inbox_sweep_after = ""
            return 0
        if limit is not None:
            batch = [name for name in names if name > self._inbox_sweep_after][:limit]
            if not batch and self._inbox_sweep_after:
                batch = names[:limit]
            self._inbox_sweep_after = batch[-1] if len(batch) == limit and batch[-1] != names[-1] else ""
        else:
            batch = names
        cutoff = now - INBOX_TTL_SECONDS
        keep_dirs = self._active_inbox_dirs(cutoff)
        removed = 0
        for name in batch:
            entry = self.inbox_dir / name
            try:
                if entry.is_symlink() or not entry.is_dir():
                    continue
                resolved = entry.resolve()
            except OSError:
                continue
            if resolved in keep_dirs:
                continue
            job = self.store.job(int(name)) if name.isdigit() else None
            if job is None:
                if not remove_unknown:
                    continue
            elif job["status"] in _ACTIVE or job["finished_at"] is None or job["finished_at"] > cutoff:
                continue
            if self._remove_inbox_dir(entry):
                removed += 1
        return removed

    def _reconcile_orphan(self, job: sqlite3.Row, now: float, *, process_exited: bool = False) -> None:
        """Recover the exact task and leave uncertain launch outcomes for review."""
        if now - self._last_reconcile.get(job["id"], float("-inf")) < RECONCILE_INTERVAL:
            return
        self._last_reconcile[job["id"]] = now
        task = self._task_lookup(job, reconcile=True).get("task") or {}
        engine_status = task.get("status")
        if task.get("active"):
            if job["stop_requested"] == 1 and engine_status in ("running", "leased", "pending"):
                self._try_cancel(job)
            return
        terminal = engine_status in ("succeeded", "failed", "canceled", "paused_quota", "blocked", "needs_review")
        if not terminal and not process_exited:
            elapsed = now - (job["started_at"] if job["started_at"] is not None else now)
            pid = job["pid"]
            if pid and _pid_alive(pid):
                identity = compare_process_identity(job["pid_start_id"], get_platform().process_start_id(pid))
                if identity is ProcessIdentity.MATCH and elapsed < JOB_TIMEOUT_SECONDS:
                    return
                if identity is ProcessIdentity.UNKNOWN and elapsed < RECONCILE_INTERVAL:
                    return
            elif pid is None and elapsed < RECONCILE_INTERVAL:
                return  # The earlier bot may have spawned its child before saving the PID.
        outcome = self._read_outcome(job["id"])
        task_id = task.get("task_id")
        if outcome.get("task_id") != task_id:
            outcome = {}
        if not terminal:
            outcome = {"needs_human_action": msg("orphan_review")}
        self._finish(job, outcome, engine_status=engine_status if terminal else "needs_review", task_id=task_id)

    def _paths_for(self, job_id: int) -> tuple[Path, Path]:
        return self.work_dir / f"job-{job_id}.json", self.work_dir / f"job-{job_id}.err"

    def _launch(self, job: sqlite3.Row) -> bool:
        project_path = Path(job["project_path"])
        try:
            # Queued jobs refer to the original canonical path, even if it now redirects elsewhere.
            project_current = project_path.resolve() == project_path
        except (OSError, RuntimeError, ValueError):
            project_current = False
        if not project_current:
            self.store.update_job(job["id"], status="failed", finished_at=self.clock())
            self.send(job["chat_id"], msg("failed", job=job["id"], project=job["project_name"],
                                          output="Proje klasörü değişti."))
            return False
        out_path, err_path = self._paths_for(job["id"])
        request_text = self._thread_context(job) + job["text"]
        attachment = _parse_attachment(job["attachment"])
        if ((job["attachment"] is not None and not self._attachment_file_present(attachment))
                or (job["attachment"] is None and (self.inbox_dir / str(job["id"])).exists())):
            self.store.update_job(job["id"], status="failed", finished_at=self.clock())
            self.send(job["chat_id"], msg("incoming_file_incomplete", job=job["id"]))
            return False
        if attachment:
            request_text = (
                f"{request_text}\n\n"
                f"Attached file from the owner (read-only, outside the project): {attachment['path']}"
            )
        prompt = ["--", request_text + _JOB_NOTE]
        director = job["agent"]
        worker = None
        account = []
        if job["quota_binding"]:
            binding = json.loads(job["quota_binding"])
            original = self.store.job(job["fresh_from_job"])
            if not self._quota_binding_valid(original, binding):
                self.store.update_job(job["id"], status="failed", finished_at=self.clock())
                self.send(job["chat_id"], msg("quota_changed", job=job["id"]))
                return False
            if binding["role"] == "worker":
                worker, director = director, None
            account = ["--account-binding", binding["account"]]
        if job["scope"] == "workspace_write":
            request_text += _WORKER_NOTE
            # Use the attached form for leading hyphens so argparse treats the text as a value.
            delegate = (["--delegate=" + request_text] if request_text.startswith("-")
                        else ["--delegate", request_text])
            worker_agent = ["--delegate-agent", worker] if worker else []
            prompt = [*worker_agent, *delegate, "--", _COORDINATOR_PROMPT]
        agent = ["--agent", director] if director else []
        argv = oksoko_argv(
            "--project", job["project_path"], "--json", "run",
            "--scope", job["scope"], "--timeout", str(JOB_TIMEOUT_SECONDS),
            "--idempotency-key", job["idempotency_key"], *agent, *account, *prompt,
        )
        # Record the launch intent first: a crash after spawning must never start a second child.
        self.store.update_job(job["id"], status="running", started_at=self.clock())
        try:
            proc = self.launcher(argv, out_path, err_path)
        except OSError as exc:
            self.store.update_job(job["id"], status="failed", finished_at=self.clock())
            self.send(job["chat_id"], msg("failed", job=job["id"], project=job["project_name"], output=str(exc)))
            return False
        self.procs[job["id"]] = proc
        self.store.update_job(job["id"], pid=proc.pid, pid_start_id=get_platform().process_start_id(proc.pid))
        card = self._new_card()
        self.send(job["chat_id"], msg("started", job=job["id"], project=job["project_name"]),
                  [[self._button(card, msg("btn_stop"), "stop", {"job": job["id"]}, job["chat_id"])]])
        return True

    def _read_outcome(self, job_id: int) -> dict[str, Any]:
        out_path, _ = self._paths_for(job_id)
        try:
            outcome = json.loads(read_bounded(out_path) or "{}")
        except (ValueError, RecursionError):
            outcome = {}
        return outcome if isinstance(outcome, dict) else {}

    def _finish(
        self, job: sqlite3.Row, outcome: dict[str, Any], *, engine_status: str = "", task_id: str | None = None,
    ) -> None:
        out_path, err_path = self._paths_for(job["id"])
        status = engine_status or outcome.get("status")
        if status == "canceled":
            state = "canceled"
        elif status == "succeeded":
            state = "succeeded"
        elif status == "paused_quota":
            state = "paused_quota"
        elif status in ("needs_review", "blocked"):
            state = "needs_review"
        else:
            state = "failed"
        text = _final_answer(outcome) or str(outcome.get("needs_human_action") or outcome.get("error") or "")
        excluded = _EXCLUDED_PATHS.search(text) if state == "needs_review" else None
        if excluded:
            paths = ", ".join(part.strip().strip("'\"") for part in excluded.group(1).split(",") if part.strip())
            text = msg("excluded_files", paths=paths or "?")
        if not text and state == "failed":
            text = _final_answer({"output": read_bounded(err_path, 1500, tail=True)})
        self.store.update_job(job["id"], status=state, finished_at=self.clock(),
                              task_id=task_id or outcome.get("task_id") or job["task_id"],
                              answer=redact_secrets(text)[:MAX_ANSWER] if text and state != "canceled" else None)
        self._last_reconcile.pop(job["id"], None)
        for path in (out_path, err_path):
            try:
                path.unlink()
            except OSError:
                pass
        job = self.store.job(job["id"])
        if job["chat_id"] not in self.config.allowed_user_ids:
            return
        if state == "paused_quota":
            self._send_quota_card(job)
        elif state == "succeeded" and job["scope"] == "workspace_write":
            # The director's summary first, so the owner can read it and reply to it; then the approval card.
            if text:
                self._send_result(job, state, text)
            self._send_deliveries(job, outcome, answered=bool(text))
        else:
            self._send_result(job, state, text)

    def _send_result(self, job: sqlite3.Row, state: str, text: str) -> None:
        buttons = self._file_buttons(job, text) if text and state != "canceled" else None
        body = msg(state, job=job["id"], project=job["project_name"],
                   output=_shorten_paths(text, job["project_path"]) or msg("no_output"))
        chunks = [body]
        if text and state != "canceled":
            chunks = _split_message(f"{body}\n\n{msg('follow_up_hint')}")
        replyable = bool(text) and state != "canceled"
        for chunk in chunks[:-1]:
            part_id = self.send(job["chat_id"], chunk)
            if part_id is not None and replyable:
                self.store.link_message(job["chat_id"], part_id, job["id"])
        message_id = self.send(job["chat_id"], chunks[-1], buttons)
        if message_id is not None and replyable:
            self.store.update_job(job["id"], result_message_id=message_id)
            self.store.link_message(job["chat_id"], message_id, job["id"])

    # ---- polling loop
    def poll_once(self) -> None:
        offset = self.store.get("offset")
        updates = self.api.call("getUpdates", offset=int(offset) if offset else None,
                                timeout=POLL_TIMEOUT, allowed_updates=["message", "callback_query"]) or []
        self.store.purge(self.clock())
        for update in updates:
            offset = str(int(update["update_id"]) + 1)
            # Confirmation callbacks are replay-safe after their durable claim.
            if "callback_query" not in update:
                self.store.put("offset", offset)
            try:
                self.handle_update(update)
            except BotError as exc:
                self.log(safe_text(f"update failed: {exc}", scrub=(self.config.token,)))
            if "callback_query" in update:
                self.store.put("offset", offset)
        if self.refresh_config is not None:
            self.config = self.refresh_config()
        self.tick()


# --------------------------------------------------------------------------- CLI entry points

def _state_dir(paths: OksokoPaths) -> Path:
    return paths.state_dir / "telegram"


@contextmanager
def _telegram_lock(paths: OksokoPaths, *, name: str = "bot.lock", create: bool = True):
    state = _state_dir(paths)
    platform = get_platform()
    windows = isinstance(platform, WindowsPlatform)
    if create:
        if windows:
            platform.ensure_private_directory(state, parents=True)
        else:
            state.mkdir(parents=True, exist_ok=True, mode=0o700)
    with platform.pin_directory(state) if windows else nullcontext():
        lock_path = state / name
        fd = platform.open_nofollow(lock_path, os.O_RDWR | (os.O_CREAT if create else 0), nonblocking=True)
        with os.fdopen(fd, "r+b", buffering=0) as lock:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or not platform.verify_private_path(lock_path, info, 0, mode_mask=0o077)):
                raise BotError("Unsafe Telegram lock file")
            if windows:
                platform.lock_file(lock, blocking=False)
            else:
                platform.lock_directory(fd, exclusive=True, blocking=False)
            try:
                yield lock
            finally:
                if windows:
                    platform.unlock_file(lock)


def _write_lock_owner(lock, manager: str) -> None:
    lock.seek(1)  # Windows reserves byte zero for the advisory lock.
    lock.write(f"{os.getpid()} {manager}".ljust(64).encode("ascii"))


def _file_logger(path: Path) -> Callable[[str], None]:
    def log(line: str) -> None:
        stamp = time.strftime("%Y-%m-%dT%H:%M:%S")
        try:
            if path.stat().st_size > MAX_LOG:
                os.replace(path, path.with_name(path.name + ".1"))
        except OSError:
            pass
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as handle:
            handle.write(f"{stamp} {redact_secrets(line)}\n")
    return log


def setup(
    paths: OksokoPaths,
    *,
    ask_token: Callable[[str], str] = getpass.getpass,
    ask: Callable[[str], str] = input,
    out: Callable[[str], None] = print,
    api_factory: Callable[[str], Api] = TelegramAPI,
    wait_seconds: int = 180,
    clock: Callable[[], float] = time.time,
) -> int:
    if ask_token is getpass.getpass and not sys.stdin.isatty():
        raise BotError("Run 'oksoko bot setup' in an interactive terminal so the token stays hidden")
    token = ask_token(msg("setup_token")).strip()
    if not _TOKEN_RE.match(token):
        raise BotError("That does not look like a BotFather token")
    api = api_factory(token)
    me = api.call("getMe") or {}
    out(safe_text(msg("setup_found", username=me.get("username", "?")), scrub=(token,)))
    out(msg("setup_wait"))
    deadline, offset = clock() + wait_seconds, None
    while clock() < deadline:
        for update in api.call("getUpdates", offset=offset, timeout=POLL_TIMEOUT) or []:
            offset = int(update["update_id"]) + 1
            message = update.get("message") or {}
            sender = message.get("from") or {}
            chat = message.get("chat") or {}
            if chat.get("type") != "private" or not sender.get("id") or chat.get("id") != sender["id"]:
                continue
            name = " ".join(filter(None, (sender.get("first_name"), sender.get("last_name")))) or "?"
            answer = ask(safe_text(msg("setup_confirm", name=name, user_id=sender["id"]),
                                   scrub=(token,))).strip().lower()
            if answer not in ("e", "evet", "y", "yes"):
                out(msg("setup_dismissed"))
                return 1
            existing: BotConfig | None = None
            try:
                existing = load_config(paths)
            except BotError:
                pass
            path = save_config(
                paths,
                BotConfig(
                    token=token,
                    allowed_user_id=int(sender["id"]),
                    aliases=existing.aliases if existing else {},
                    miniapp_port=existing.miniapp_port if existing else None,
                    miniapp_url=existing.miniapp_url if existing else None,
                ),
            )
            with closing(BotStore(_state_dir(paths) / "bot.db")) as store:
                store.put("offset", str(offset))
                store.cancel_jobs_not_owned_by(int(sender["id"]), clock())
            greeting_params: dict[str, Any] = {
                "chat_id": int(chat["id"]),
                "text": safe_text(msg("greeting"), scrub=(token,)),
            }
            if existing and existing.miniapp_url:
                greeting_params["reply_markup"] = {
                    "inline_keyboard": [[{"text": msg("btn_miniapp"), "web_app": {"url": existing.miniapp_url}}]]
                }
            api.call("sendMessage", **greeting_params)
            out(msg("setup_saved", path=path))
            return 0
    out(msg("setup_timeout"))
    return 1


def _panel_threads(paths: OksokoPaths, log: Callable[[str], None]) -> Any:
    """Shared panel services for shared-report replies. The panel queue runner is not started here."""
    try:
        from oksoko.conversation import ConversationService
        from oksoko.core import OksokoEngine
        from oksoko.work import WorkService

        return WorkService(ConversationService(OksokoEngine(paths=paths)), start=False)
    except Exception as exc:  # noqa: BLE001 - the bot keeps its own job flow without panel continuity
        log(f"panel thread continuity unavailable: {type(exc).__name__}")
        return None


def run(paths: OksokoPaths, *, once: bool = False, pairing_hook: Callable[..., dict | None] | None = None) -> int:
    from oksoko.telegram_pairing import forward_pairing, telegram_process_manager

    state = _state_dir(paths)
    with ExitStack() as resources:
        try:
            lock = resources.enter_context(_telegram_lock(paths))
            _write_lock_owner(lock, "starting")
        except BlockingIOError:
            raise BotError("Another oksoko bot is already running for this Oksoko home") from None
        except (OSError, ValueError):
            raise BotError("Cannot safely acquire the Telegram bot lock") from None
        config = load_config(paths)

        def refresh_config() -> BotConfig:
            try:
                current = load_config(paths)
            except (BotError, OSError, ValueError):
                raise _BotConfigurationChanged from None
            if current.token != config.token:
                raise _BotConfigurationChanged
            return current

        log = _file_logger(state / "bot.log")
        bot_db = state / "bot.db"
        store = resources.enter_context(closing(BotStore(bot_db)))
        threads = _panel_threads(paths, log)
        if threads is not None:
            resources.callback(threads.close)
        bot = Bot(TelegramAPI(config.token), config, store, state / "jobs",
                  projects=lambda: registered_projects(paths),
                  project_identity=lambda project: registered_project_identity(paths, project),
                  sensitive_excludes=lambda: load_global_config(paths).sensitive_excludes, log=log,
                  threads=threads, refresh_config=refresh_config,
                  pairing_hook=pairing_hook or (lambda *args: forward_pairing(paths, config.token, *args)))
        if config.miniapp_port is not None and config.allowed_user_id is not None:
            from oksoko.telegram_miniapp import make_state_provider, start_miniapp_server

            provide_state = make_state_provider(
                paths, bot_db, allowed_user_id=config.allowed_user_id, token=config.token,
                refresh_quotas=lambda: default_cli(["--json", "quota"]),
            )

            def current_owner_state():
                if refresh_config().allowed_user_id != config.allowed_user_id:
                    raise _BotConfigurationChanged
                return provide_state()

            try:
                miniapp_server, _ = start_miniapp_server(
                    config.miniapp_port,
                    bot_token=config.token,
                    allowed_user_id=config.allowed_user_id,
                    miniapp_url=config.miniapp_url,
                    state_provider=current_owner_state,
                    log=log,
                )
            except OSError as exc:
                raise BotError(f"Could not start Mini App server on 127.0.0.1:{config.miniapp_port}: {exc}") from None
            resources.callback(miniapp_server.server_close)
            resources.callback(miniapp_server.shutdown)
            log(f"miniapp listening on 127.0.0.1:{miniapp_server.server_address[1]}")
        _write_lock_owner(lock, telegram_process_manager())
        log("bot started")
        delay = 5.0
        try:
            while True:
                try:
                    bot.poll_once()
                    delay = 5.0
                except BotError as exc:
                    log(str(exc))
                    bot.tick()
                    time.sleep(delay)
                    delay = min(delay * 2, 60.0)
                if once:
                    return 0
        except (KeyboardInterrupt, _BotConfigurationChanged):
            log("bot stopped")
            return 0


def status(paths: OksokoPaths) -> dict[str, Any]:
    info: dict[str, Any] = {"configured": False, "config_file": str(config_path(paths))}
    try:
        config = load_config(paths)
        info.update(configured=bool(config.allowed_user_ids), allowed_user_id=config.allowed_user_id,
                    aliases=config.aliases)
        if config.miniapp_port is not None:
            info["miniapp_port"] = config.miniapp_port
        if config.miniapp_url is not None:
            info["miniapp_url"] = config.miniapp_url
    except BotError as exc:
        info["problem"] = str(exc)
    db = _state_dir(paths) / "bot.db"
    if db.exists():
        with closing(BotStore(db)) as store:
            info["jobs"] = [{"job": j["id"], "project": j["project_name"], "status": j["status"]}
                            for j in store.jobs(limit=10)]
    return info
