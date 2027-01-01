"""Optional Telegram interface for managing Oksoko jobs from a phone.

The bot is only an interface. Every job is a child ``oksoko --project <p> --json run``
process, so routing, quota, leases, checkpoints and redaction stay in the engine.

Security model (docs/archive/TELEGRAM_MULTI_JOB_CONTROL.md section 5):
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
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path, PureWindowsPath
from typing import Any, Callable, Iterable, Iterator, Protocol
from urllib.parse import quote, unquote, urlsplit

from oksoko.client_evidence import client_action_detail
from oksoko.free_tier import strip_free_tier_credentials
from oksoko.config import DEFAULT_SENSITIVE_EXCLUDES, OksokoPaths, load_global_config
from oksoko.git_utils import DELIVERABLE_MANIFEST_CHANGED, _sensitive_entry
from oksoko.models import ErrorKind, QuotaSnapshot
from oksoko.panel_i18n import translate
from oksoko.platform import (
    PlatformUnsupportedError, ProcessIdentity, WindowsPlatform, compare_process_identity, get_platform,
)
from oksoko.runner import OUTPUT_TRUNCATION_MARKER
from oksoko.security import contains_private_key_content, redact_secrets

API_ROOT = "https://api.telegram.org"
POLL_TIMEOUT = 10
CALLBACK_TTL_SECONDS = 24 * 3600
JOB_TIMEOUT_SECONDS = 1800
# A job may legitimately run a director and a worker, each up to the time limit, plus failovers.
STUCK_AFTER_SECONDS = 2 * JOB_TIMEOUT_SECONDS + 300
PROGRESS_FIRST_SECONDS = 600
PROGRESS_EVERY_SECONDS = 1200
PAUSED_CHECK_SECONDS = 60.0
MAX_NOTIFY_ATTEMPTS = 5
MAX_REASON = 300
MAX_CONCURRENT_JOBS = 2
MAX_TEXT = 3500
MAX_REQUEST = 2000
# Preserve the complete bounded engine output for notification retries and Mini App readers.
MAX_ANSWER = 262_144
MAX_MESSAGE_PARTS = 4
MAX_THREAD_CONTEXT = 16000
MAX_THREAD_DEPTH = 4
FOLLOW_UP_WINDOW_SECONDS = 6 * 3600
MAX_READ = 64 * 1024
MAX_RESULT_READ = 2 * 1024 * 1024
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
    "In the language of the owner's request, report only what changed in the worker's verified deliverable. "
    "Use the supplied file list and diff summary to name the files and describe their changes. "
    "If the delivery records no changes, say so. Compare the verified result with the original request below "
    "and report any unmet parts, even if the worker did not mention them. If the worker could not start a server "
    "or send a link, explain how the owner can do it. Omit remarks about your own access, sandbox, or ability "
    "to verify the files. Do not edit any files."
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
_WINDOWS_PATH = re.compile(r"""(?<![\w/\\])(?:[A-Za-z]:[\\/]|\\\\[^\s\\/]+\\)[^\s`"'<>()[\]|?*]+""")
_QUOTED_WINDOWS_PATH = re.compile("|".join(
    rf"""(?<={quote})(?:[A-Za-z]:[\\/]|\\\\[^\s\\/]+\\)[^{quote}<>|?*\n]+(?={quote})""" for quote in "\"'`"
))
_FILE_MENTION = re.compile(rf"{_LOCAL_LINK.pattern}|`([^`\n]+)`|({_ABSOLUTE_PATH.pattern})")
_LINE_SUFFIX = re.compile(r":\d+(?::\d+)?$")
_RESTORE_CONFLICT = re.compile(
    r"""^(?:oksoko error: )?Restore conflict at (['"])(?!/)([^\r\n]+)\1\r?$""", re.MULTILINE,
)

# Turkish first (owner decision D4). Every user-facing string lives here.
MESSAGES_TR: dict[str, str] = {
    "greeting": (
        "Merhaba, ben Oksoko. Bir iş için düz cümleyle yazın (örneğin: \"oksoko'da README'yi incele\") "
        "ya da açıklamalı fotoğraf veya dosya gönderin. İşleri görmek için \"durum\" yazın. "
        "Bir işi durdurmak için \"#3 dur\" yazabilirsiniz ya da mesajınızdaki Durdur düğmesine basabilirsiniz."
    ),
    "choose_project": "Bu iş hangi proje için?",
    "card": (
        "Yeni iş\nProje: {project}\nİş: {text}\n"
        "Salt okunur: bu ajan dosyaları değiştiremez, ancak hesabınızın okuyabildiği diğer dosyaları okuyabilir."
    ),
    "card_attachment": "📎 {name}",
    "card_follow_up": "#{parent} işinin devamı\nProje: {project}\nCevabın: {text}",
    "btn_follow_up": "↩️ #{job} işinin devamı ({project})",
    "follow_up_hint": "↩️ Devam etmek için bu mesajı yanıtlayın.",
    "btn_start": "Başlat · sadece oku",
    "btn_start_write": "Başlat · değişiklik",
    "btn_cancel": "İptal",
    "btn_stop": "Durdur",
    "btn_miniapp": "İşlerim",
    "queued": "#{job} sırada ({project}). Önünüzdeki iş bitince başlayacak.",
    "started": "#{job} başladı ({project}).",
    "succeeded": "#{job} bitti ✅ ({project})\n\n{output}",
    "needs_review": "#{job} inceleme gerektiriyor ⚠️ ({project})\n\nNeden: {output}",
    "review_risk": "Belirsiz sonuç. Önce sunucuda işi inceleyin. Yeniden çalıştırmak aynı değişikliği iki kez yapabilir.",
    "failed": "#{job} başarısız ❌ ({project})\n\n{output}",
    "failed_reason": "#{job} başlayamadı ❌ ({project})\nNeden: {reason}\nNe yapmalı: {next_step}",
    "failed_after_run": "#{job} çalıştı ancak başarısız oldu ❌ ({project})\nNeden: {reason}\nNe yapmalı: {next_step}",
    "failed_next": ("Ne yapmalı: Yeniden dene düğmesine basın. Yine olursa isteği daha basit yazın "
                    "veya sunucuda `oksoko logs` çalıştırın."),
    "failed_next_start": "Yeniden dene düğmesine basın; yine olursa sunucuda `oksoko logs` çalıştırın.",
    "next_step_start": "Yeniden dene düğmesine basın; yine olursa sunucuda `oksoko logs` çalıştırın.",
    "btn_retry": "Yeniden dene",
    "rerun_risk": "Bu isteği yeniden çalıştırmak aynı değişiklikleri veya dış etkileri iki kez oluşturabilir. Önce önceki işin durumunu inceleyin.",
    "rerun_unknown": "Önceki işin durumu şu an okunamadı. Biraz sonra yeniden basın.",
    "btn_confirm_rerun": "Riski anladım · yeniden çalıştır",
    "generic_error": "Bu işlemde beklenmeyen bir hata oldu. Tekrar deneyin.",
    "not_delivered": "#{job} bitti ama sonucu gönderemedim. 'durum' yazın.",
    "still_running": "#{job} hâlâ çalışıyor ({minutes} dk) · ajan: {agent}. Durdurmak için: #{job} dur",
    "stop_which": "Hangisini durdurayım?",
    "stop_none": "Çalışan iş yok.",
    "btn_stop_job": "#{job} · {project} durdur",
    "miniapp_failed": "İşlerim paneli açılamadı (port {port} dolu). Bot çalışmaya devam ediyor.",
    "pairing_invalid": "Eşleştirme kodu geçersiz veya süresi doldu. Panelden yeni kod alın.",
    "project_changed": "Proje klasörü değişti. Projeyi sunucuda yeniden kaydedin (`oksoko init`).",
    "launch_failed": "İş süreci başlatılamadı.",
    "resumed_result": "Kota yenilenince sunucuda tamamlandı. Ayrıntı için sunucuda `oksoko trace {task}`.",
    "answer_truncated": "(Cevabın devamı kısaltıldı. Tamamı için sunucuda `oksoko logs`.)",
    "canceled": "#{job} durduruldu ({project}).",
    "stopping": "#{job} durduruluyor…",
    "no_jobs": "Şu an çalışan veya bekleyen iş yok.",
    "status_header": "İşler:",
    "status_line": "#{job} · {project} · {state}",
    "status_line_timed": "#{job} · {project} · {state} · {minutes} dk · ajan: {agent}",
    "technical_detail": "Teknik ayrıntı: {output}",
    "expired": "Bu düğme geçersiz. İsteğinizi yeniden yazın.",
    "file_gone": "Dosya artık bulunamıyor.",
    "file_too_large": "Dosya 50 MB sınırını aşıyor.",
    "file_empty": "Dosya boş.",
    "file_not_allowed": "Bu dosyanın gönderilmesine izin verilmiyor.",
    "file_upload_failed": "Dosya Telegram'a gönderilemedi.",
    "dismissed": "Tamam, iptal ettim.",
    "unknown_job": "#{job} diye bir iş bulamadım.",
    "already_done": "#{job} zaten bitmiş.",
    "no_projects": "Kayıtlı proje yok. Önce sunucuda \"oksoko init\" ile bir proje kaydedin.",
    "too_long": "Mesaj çok uzun. Lütfen işi daha kısa anlatın.",
    "secret_refused": "Mesajınızda şifre veya anahtar gibi görünen bir şey var. Güvenlik için bu isteği kaydetmedim; gizli bilgiyi çıkarıp tekrar yazın.",
    "forward_ignored": "İletilen mesajları komut olarak işlemiyorum. İsteğinizi kendiniz yazın.",
    "media_unsupported": (
        "Ses, video, animasyon ve çıkartma mesajlarını işleyemiyorum. "
        "İsteğinizi yazıyla ya da açıklamalı fotoğraf veya dosya olarak gönderin."
    ),
    "media_caption_required": "Bu dosyayla ne yapmamı istediğinizi açıklamaya yazıp tekrar gönderin.",
    "incoming_file_too_large": "Dosya 20 MB sınırını aşıyor.",
    "incoming_file_size_missing": "Dosya boyutu doğrulanamadığı için indirilemedi.",
    "incoming_file_failed": "Ekli dosya Telegram'dan indirilemedi.",
    "incoming_file_incomplete": "#{job} başlatılmadı. Ekli dosyayı açıklamasıyla birlikte tekrar gönderin.",
    "rerun_file_gone": "Bu işin ekli dosyası artık bulunamıyor. Dosyayı açıklamasıyla birlikte tekrar gönderin.",
    "no_output": "(çıktı yok)",
    "delivery_missing": "#{job} için doğrulanmış değişiklik paketi bulunamadı.",
    "delivery_none": "#{job}: dosya değişikliği yok.",
    "excluded_files": (
        "Ajan çalışma kopyasında pakete girmemesi gereken dosyalar oluşturdu: {paths}. "
        "Bunlar genelde uygulamayı çalıştırmaya çalışınca oluşur (bağımlılık kurulumu, derleme, .env dosyası). "
        "Güvenlik için hiçbir değişiklik uygulanmadı.\n\n"
        "Oksoko işleri sürekli açık kalan bir local sunucu başlatamaz; iş bitince süreç de kapanır. "
        "İsteği yalnızca kod değişikliği olarak yeniden gönderin, uyguladıktan sonra localde kendiniz açın."
    ),
    "delivery_card": "#{job} bitti: {count} dosya değişti\n{files}",
    "btn_diff": "Değişikliği göster",
    "btn_apply": "Uygula",
    "btn_reject": "Reddet",
    "btn_rerun": "Yeniden çalıştır",
    "delivery_changed": "Değişiklik paketi değişmiş veya doğrulanamadı. Hiçbir değişiklik uygulanmadı.",
    "delivery_applied": "#{job} uygulandı: {count} dosya.",
    "delivery_apply_failed": "#{job} uygulanamadı. Ayrıntılar için sunucuda değişiklik paketini inceleyin.",
    "delivery_conflict": (
        "#{job} uygulanamadı: {path} bu iş bittikten sonra projede değişti. Hiçbir dosya değişmedi. "
        "İsteği projenin güncel hâli üzerinde yeniden çalıştırabilirsiniz."
    ),
    "delivery_discarded": "Bu değişiklik paketi Oksoko’da atıldı.",
    "delivery_reconfirm": "Önceki ret bu pakete doğrulanabilir biçimde bağlı değil. Yeni karttan karar verin.",
    "delivery_rejected": "#{job} için değişiklik paketi Telegram’da reddedildi. Paket Oksoko panelinde ve CLI’da duruyor.",
    "diff_empty": "Dosya içeriklerinde gösterilecek metin farkı yok.",
    "diff_skipped": "{path}: dosya büyük, ikili veya güvenli olarak okunamadı.",
    "diff_truncated": "… (değişikliğin devamı gösterilmedi)",
    "paused_quota": ("#{job} kota doldu, duraklatıldı ({project}) · sıfırlanma: {reset}. Kendiliğinden devam etmez. "
                      "Kota yenilenince isteği tekrar gönderin ya da 'Başka hesapla yeni iş seçenekleri' düğmesine basın."),
    "btn_switch": "Başka hesapla yeni iş seçenekleri",
    "btn_quota_job": "#{job} · kota seçenekleri",
    "btn_fresh": "Onayla · baştan yeni iş",
    "btn_wait": "Reset'i bekle",
    "quota_waiting": ("#{job} beklemede. Kendiliğinden devam etmez: kota yenilenince isteği tekrar gönderin. "
                      "Sunucuda devam ettirilirse sonucu buraya gönderirim."),
    "quota_no_account": "Aynı sağlayıcıda kullanılabilir kotası doğrulanmış başka bir hesap yok. #{job} beklemede.",
    "quota_cancel_failed": "#{job} durdurulamadı. Yeni iş başlatılmadı.",
    "quota_changed": "#{job} için kota duraklaması veya seçilen hesap doğrulanamadı. Durumdan tekrar kontrol edin.",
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
    "orphan_review": "Sonuç doğrulanamadı. Sunucuda `oksoko logs` ile işin durumunu inceleyin.",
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
    "setup_wait": "Şimdi Telegram'da bu bota herhangi bir mesaj gönderin. Bekliyorum…",
    "setup_confirm": ("Mesaj geldi: {name} (Telegram kimliği {user_id}). "
                      "Bot yalnızca bu hesaba cevap versin mi? [e/H] "),
    "setup_dismissed": "Kurulum iptal edildi; hiçbir şey kaydedilmedi.",
    "setup_saved": "Kaydedildi: {path} (izin 0600). Botu başlatmak için: oksoko bot run",
    "setup_timeout": "Süre doldu, mesaj gelmedi. Kurulumu tekrar çalıştırın.",
    "setup_skipped": "Bu mesajı atladım, bekliyorum…",
    "setup_token_rejected": "Token reddedildi. BotFather'dan yeni token alın.",
    "run_no_user": "Onaylı Telegram kullanıcısı yok. `oksoko bot setup` çalıştırın veya panelden eşleştirin.",
    "bot_running": "Bot çalışıyor (pid {pid}), kullanıcı: {users}, Mini App: {miniapp}",
    "bot_not_running": "Bot çalışmıyor, kullanıcı: {users}, Mini App: {miniapp}",
    "bot_not_configured": "Bot kurulu değil: onaylı Telegram kullanıcısı yok. `oksoko bot setup` çalıştırın.",
    "miniapp_off": "kapalı",
    "thread_reply": "↩️ Panel sohbetine eklendi.\n\n{output}",
    "thread_status_header": "Panel sohbetindeki işler:",
    "thread_status_line": "{title} · {state}",
    "thread_no_jobs": "Bu panel sohbetinde iş yok.",
    "thread_canceled": "Panel sohbetinde {count} iş durduruldu.",
    "thread_nothing_to_cancel": "Bu panel sohbetinde durdurulacak iş yok.",
    "thread_forgotten": "Bu rapor unutulmuş bir projeye ait. Yeni bir sohbet başlatın.",
    "thread_unresolved": "Bu raporun proje bağlantısı doğrulanamadı. Yeni bir sohbet başlatın.",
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
_STOP_RE = re.compile(
    r"^#?(\d+)\s+(?:dur|durdur|iptal|stop)$|^/?(?:stop|iptal|dur|durdur|cancel)\s+#?(\d+)$",
)
_STOP_BARE = ("dur", "durdur", "iptal", "stop", "cancel")
_THREAD_CANCEL_WORDS = ("dur", "durdur", "iptal", "/cancel", "/stop")
_ACTIVE = ("staging_attachment", "queued", "running")


def msg(key: str, **values: Any) -> str:
    return MESSAGES_TR[key].format(**values)


_ENGINE_REASON_TR = {
    "quota_exhausted": "Ajanın kotası bitti.",
    "paid_api": "Ajan ücretli faturalandırma kullanacaktı; Oksoko işi durdurdu.",
    "auth_required": "Ajan için yeniden oturum açmanız gerekiyor.",
    "network_error": "Ajan hizmetine ulaşılamadı.",
    "timeout": "Ajan çok uzun sürdü ve durduruldu.",
    "tool_error": "Ajanın araçlarından biri hata verdi.",
    "not_started": "Ajan başlatılamadı.",
    "process_error": "Ajan hatayla durdu.",
}


_ENGINE_NEXT_STEP_TR = {
    "quota_exhausted": "Kotanın yenilenmesini bekleyin veya başka bir ajan seçin.",
    "paid_api": "Panelde bu ajanın ücret ayarını kontrol edin veya başka bir ajan seçin.",
    "network_error": "İnternet bağlantısını kontrol edip yeniden deneyin.",
    "timeout": "İsteği daha küçük parçalara bölüp yeniden deneyin.",
}


def _telegram_engine_reason(reason: str, provider: str | None = None) -> tuple[str, str]:
    """Return Turkish guidance for known engine reasons and bounded detail for unknown ones."""
    value = safe_text(reason, MAX_REASON)
    key = value.strip().lower().removeprefix("err_")
    if key in _ENGINE_REASON_TR:
        detail = _ENGINE_REASON_TR[key]
    elif value == translate("en", "error.no_output"):
        detail = translate("tr", "error.no_output")
    else:
        detail = "Teknik ayrıntı: " + (value or "Bilinmeyen hata")
    next_step = _ENGINE_NEXT_STEP_TR.get(key)
    if key == "auth_required" or next_step is None and "sign in" in value.lower():
        next_step = {
            "codex": "Codex oturumunu yenileyip doğrulamayı tekrar çalıştırın.",
            "claude": "Claude oturumunu yenileyip doğrulamayı tekrar çalıştırın.",
            "agy": "Antigravity oturumunu yenileyip doğrulamayı tekrar çalıştırın.",
            "grok": "X hesabını kontrol edip Grok doğrulamasını tekrar çalıştırın.",
            "kimi": "Kimi hesabını kontrol edip doğrulamayı tekrar çalıştırın.",
        }.get((provider or "").partition("-")[0], "Ajanın hesabında yeniden oturum açıp tekrar deneyin.")
    next_step = next_step or "Yeniden deneyin. Yine olursa isteği daha basit yazın veya başka bir ajan seçin."
    return detail, next_step


def _update_sender(update: Any) -> int | None:
    if not isinstance(update, dict):
        return None
    for key in ("callback_query", "message"):
        item = update.get(key)
        if not isinstance(item, dict):
            continue
        sender = item.get("from")
        if isinstance(sender, dict) and type(sender.get("id")) is int:
            return sender["id"]
    return None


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
    # Keep apostrophes inside words so an invalid suffix cannot look like a separate word.
    return " ".join(re.findall(r"[\w#]+(?:'[\w#]+)*", text.replace("’", "'")))


# Normalization folds ı/i and ü/u. Include the buffer consonants used after vowels.
_SUFFIX = (
    r"(?:'?(?:da|de|ta|te|dan|den|tan|ten|nda|nde|ndan|nden|daki|deki|taki|teki|ndaki|ndeki|"
    r"a|e|ya|ye|na|ne|i|u|yi|yu|ni|nu|in|un|nin|nun|la|le|yla|yle|"
    r"m|im|um|n|si|su|miz|muz|imiz|umuz|niz|nuz|iniz|unuz|lari|leri))?"
)


def _name_spans(key: str, norm_text: str) -> Iterator[tuple[int, int]]:
    if key:
        for match in re.finditer(rf"(?<!\S)(?=({re.escape(key)}){_SUFFIX}(?: |$))", norm_text):
            yield match.span(1)


def name_in_text(name: str, norm_text: str) -> bool:
    """Whole-word match that also accepts Turkish suffixes."""
    return next(_name_spans(normalize(name), norm_text), None) is not None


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


def _shorten_paths(text: str, project_path: str | None) -> str:
    root = Path(project_path) if project_path else None

    def short(path: str) -> str:
        if path.startswith("file://"):
            path = unquote(path.removeprefix("file://").removeprefix("localhost"))
        path = Path(os.path.normpath(path))
        return str(path.relative_to(root)) if root is not None and path.is_relative_to(root) else path.name

    text = _LOCAL_LINK.sub(lambda match: short(match[1]), text)

    def replace_windows(match: re.Match[str]) -> str:
        path = match[0].rstrip(".,;:!?")
        windows = PureWindowsPath(path)
        base = PureWindowsPath(project_path) if project_path else None
        shown = (str(windows.relative_to(base)) if base is not None and windows.is_relative_to(base)
                 else windows.name)
        return shown + match[0][len(path):]

    text = _QUOTED_WINDOWS_PATH.sub(replace_windows, text)
    text = _WINDOWS_PATH.sub(replace_windows, text)

    def replace(match: re.Match[str]) -> str:
        path = match[0].rstrip(".,;:!?")
        return short(path) + match[0][len(path):]

    return _ABSOLUTE_PATH.sub(replace, text)


def _unreviewed_worker(task: dict[str, Any]) -> bool:
    """A worker of a failed job may have made changes that nobody has checked."""
    return any(child.get("status") in ("needs_review", "leased", "running") for child in task.get("children") or [])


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
    if len(rest) > limit:
        notice = "\n\n" + msg("answer_truncated")
        rest = rest[:max(0, limit - len(notice))].rstrip() + notice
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
            BEGIN IMMEDIATE;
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
            CREATE TABLE IF NOT EXISTS rejected_delivery_digests (
                job_id INTEGER NOT NULL, task_id TEXT NOT NULL, manifest_digest TEXT NOT NULL,
                PRIMARY KEY (job_id, task_id, manifest_digest));
            CREATE TABLE IF NOT EXISTS fresh_delivery_cards (
                job_id INTEGER NOT NULL, task_id TEXT NOT NULL, manifest_digest TEXT NOT NULL,
                PRIMARY KEY (job_id, task_id, manifest_digest));
            CREATE TABLE IF NOT EXISTS notified_deliverables (
                job_id INTEGER NOT NULL, task_id TEXT NOT NULL, manifest_digest TEXT NOT NULL,
                PRIMARY KEY (job_id, task_id, manifest_digest));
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
        if "project_id" not in columns:
            self.conn.execute("ALTER TABLE jobs ADD COLUMN project_id TEXT")
        if "quota_binding" not in columns:
            self.conn.execute("ALTER TABLE jobs ADD COLUMN quota_binding TEXT")
        # Failure reason shown to the owner (never an "answer" to continue from) and result delivery retries.
        if "reason" not in columns:
            self.conn.execute("ALTER TABLE jobs ADD COLUMN reason TEXT")
        if "notify_pending" not in columns:
            self.conn.execute("ALTER TABLE jobs ADD COLUMN notify_pending INTEGER NOT NULL DEFAULT 0")
        if "notify_chunk" not in columns:
            self.conn.execute("ALTER TABLE jobs ADD COLUMN notify_chunk INTEGER NOT NULL DEFAULT 0")
        if "notify_attempts" not in columns:
            self.conn.execute("ALTER TABLE jobs ADD COLUMN notify_attempts INTEGER NOT NULL DEFAULT 0")
        if "notify_outcome" in columns:
            self.conn.execute("UPDATE jobs SET notify_outcome=NULL WHERE notify_outcome IS NOT NULL")
        if "notify_after" not in columns:
            self.conn.execute("ALTER TABLE jobs ADD COLUMN notify_after REAL NOT NULL DEFAULT 0")
        if "retry_eligible" not in columns:
            self.conn.execute("ALTER TABLE jobs ADD COLUMN retry_eligible INTEGER NOT NULL DEFAULT 0")
        if "assigned_agent" not in columns:
            self.conn.execute("ALTER TABLE jobs ADD COLUMN assigned_agent TEXT")
        self.conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS jobs_fresh_from ON jobs(fresh_from_job)")
        self.conn.commit()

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

    def peek_callback(self, callback_id: str, chat_id: int, now: float) -> tuple[str, dict[str, Any]] | None:
        """Read a usable button without claiming it."""
        row = self.conn.execute("SELECT * FROM callbacks WHERE id=?", (callback_id,)).fetchone()
        if row is None or row["used"] or row["expires_at"] < now or row["chat_id"] != chat_id:
            return None
        return row["action"], json.loads(row["payload"])

    def purge(self, now: float) -> None:
        self.conn.execute("DELETE FROM callbacks WHERE expires_at < ?", (now - CALLBACK_TTL_SECONDS,))

    def add_job(self, chat_id: int, project_path: str, project_name: str, text: str, now: float,
                *, scope: str = "read_only", agent: str | None = None,
                attachment: str | None = None, parent_job: int | None = None,
                status: str = "queued", fresh_from_job: int | None = None,
                quota_binding: str | None = None, project_id: str | None = None) -> int:
        key = f"telegram-{secrets.token_hex(8)}"
        cur = self.conn.execute(
            "INSERT INTO jobs(chat_id, project_path, project_name, text, idempotency_key, status, "
            "created_at, scope, agent, attachment, parent_job, fresh_from_job, quota_binding, project_id) "
            "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (chat_id, project_path, project_name, text, key, status, now, scope, agent, attachment, parent_job,
             fresh_from_job, quota_binding, project_id))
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

    def reject_delivery(self, job_id: int, task_id: str, digest: str) -> None:
        self.conn.execute("INSERT OR IGNORE INTO rejected_delivery_digests VALUES (?, ?, ?)",
                          (job_id, task_id, digest))

    def legacy_delivery_rejected(self, job_id: int, task_id: str) -> bool:
        return self.conn.execute("SELECT 1 FROM rejected_deliverables WHERE job_id=? AND task_id=?",
                                 (job_id, task_id)).fetchone() is not None

    def delivery_rejected(self, job_id: int, task_id: str, digest: str | None = None) -> bool:
        query = "SELECT 1 FROM rejected_delivery_digests WHERE job_id=? AND task_id=?"
        if digest is None:
            return (self.legacy_delivery_rejected(job_id, task_id)
                    or self.conn.execute(query, (job_id, task_id)).fetchone() is not None)
        return self.conn.execute(query + " AND manifest_digest=?", (job_id, task_id, digest)).fetchone() is not None

    def delivery_notified(self, job_id: int, task_id: str, digest: str) -> bool:
        params = (job_id, task_id, digest)
        if self.conn.execute(
            "SELECT 1 FROM fresh_delivery_cards WHERE job_id=? AND task_id=? AND manifest_digest=?", params,
        ).fetchone() is not None:
            return True
        return not self.legacy_delivery_rejected(job_id, task_id) and self.conn.execute(
            "SELECT 1 FROM notified_deliverables WHERE job_id=? AND task_id=? AND manifest_digest=?", params,
        ).fetchone() is not None

    def mark_delivery_notified(self, job_id: int, task_id: str, digest: str) -> None:
        self.conn.execute("INSERT OR IGNORE INTO fresh_delivery_cards VALUES (?, ?, ?)", (job_id, task_id, digest))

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
                                start_new_session=True, close_fds=True,
                                env={**strip_free_tier_credentials(), "PYTHONIOENCODING": "utf-8:backslashreplace"})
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
    from oksoko.store import StateStore

    if not paths.db_file.exists():
        return []
    store = StateStore(paths.db_file, create=False, read_only=True)
    return [
        Project(name=project.name, path=project.canonical_path)
        for project in store.list_user_projects(paths)
    ]


def registered_project_identity(paths: OksokoPaths, project: Path) -> str | None:
    from oksoko.store import StateStore, StoreError, is_user_project

    try:
        if paths.is_conversation_workspace(project.resolve()):
            return None
        store = StateStore(paths.db_file, create=False, read_only=True)
        record = store.get_project_by_path(project)
        if record is None or not is_user_project(record, paths):
            return None
        return store.registered_directory_identity(project)
    except (StoreError, OSError, sqlite3.Error):
        return None


@dataclass(frozen=True)
class _DiscardedDelivery:
    digest: str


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
        project_admission: Callable = nullcontext,
        project_registration: Callable[[Path], str | None] | None = None,
    ) -> None:
        self.api, self.config, self.store, self.work_dir = api, config, store, work_dir
        self.threads = threads
        self.pairing_hook = pairing_hook
        self.refresh_config = refresh_config
        self.projects, self.launcher, self.clock, self.log = projects, launcher, clock, log
        self.project_identity = project_identity
        self.project_admission = project_admission
        self.project_registration = project_registration
        self.sensitive_excludes = sensitive_excludes
        self.cli = cli or default_cli
        self.max_concurrent = max(1, int(max_concurrent))
        self.inbox_dir = inbox_dir if inbox_dir is not None else work_dir.parent / "inbox"
        self.procs: dict[int, JobProcess] = {}
        self._last_reconcile: dict[int, float] = {}
        self._progress_due: dict[int, float] = {}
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
                # These fixed replies may go to an unapproved pairing candidate.
                args = ("private", sender, sender, text, name, user.get("username"))
                date = message.get("date")
                accepted = self.pairing_hook(*args, date) if type(date) is int else self.pairing_hook(*args)
                self.api.call("sendMessage", chat_id=sender, text=PAIRING_PROMPT if accepted else msg("pairing_invalid"))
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
            from oksoko.conversation import ConversationError

            if method == "telegram_follow_up" and isinstance(exc, ConversationError):
                if exc.code == "work_project_forgotten":
                    return {"history_error": "thread_forgotten"}
                if exc.code == "work_binding_unresolved":
                    return {"history_error": "thread_unresolved"}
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
            elif result.get("history_error"):
                self.send(chat_id, msg(result["history_error"]))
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
        lines = [msg("thread_status_header")]
        for job in jobs:
            line = msg("thread_status_line", title=job["title"], state=_PANEL_STATES.get(job["status"], job["status"]))
            detail = (
                (job.get("wait_reason") or {}).get("message")
                or (job.get("recovery") or {}).get("message")
                or (job.get("review_summary") or {}).get("notice")
            )
            if detail:
                line += f" — {detail}"
            lines.append(line)
        if not jobs:
            lines = [msg("thread_no_jobs")]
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
            self._stop_job(chat_id, int(stop.group(1) or stop.group(2)))
            return
        if norm in _STOP_BARE:
            self._stop_bare(chat_id)
            return
        self._on_request(chat_id, text, norm=norm, parent=parent)

    def _stop_bare(self, chat_id: int) -> None:
        """A bare "dur": stop the only active job, or ask which one."""
        active = [job for job in self.store.jobs(_ACTIVE) if job["chat_id"] == chat_id]
        if not active:
            self.send(chat_id, msg("stop_none"))
        elif len(active) == 1:
            self._stop_job(chat_id, int(active[0]["id"]))
        else:
            card = self._new_card()
            self.send(chat_id, msg("stop_which"), [
                [self._button(card, msg("btn_stop_job", job=job["id"], project=job["project_name"]),
                              "stop", {"job": job["id"]}, chat_id)]
                for job in active[:8]
            ])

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
        spans: dict[tuple[int, int], set[str]] = {}
        for project in projects:
            names = {project.name, Path(project.path).name}
            names.update(alias for alias, target in self.config.aliases.items() if target == project.path)
            for name in names:
                for span in _name_spans(normalize(name), norm_text):
                    spans.setdefault(span, set()).add(project.path)

        selected: list[tuple[int, int]] = []
        matched: set[str] = set()
        for start, end in sorted(spans, key=lambda span: span[0] - span[1]):
            if any(left < end and start < right and right - left > end - start for left, right in selected):
                continue
            selected.append((start, end))
            matched.update(spans[start, end])
        return list({project.path: project for project in projects if project.path in matched}.values())

    def _send_card(
        self, chat_id: int, project: Project, text: str,
        *, attachment: dict[str, str] | None = None, parent: int | None = None,
    ) -> None:
        card = self._new_card()
        payload: dict[str, Any] = {"name": project.name, "path": project.path, "text": text}
        body = msg("card", project=project.name, text=text)
        if self.project_registration is not None:
            payload["project_id"] = self.project_registration(Path(project.path))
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
        project_changed = False

        def current(path: str, project_id: str | None) -> bool:
            return self.project_registration is None or (
                project_id is not None and self.project_registration(Path(path)) == project_id
            )

        def on_claim(action: str, payload: dict[str, Any]) -> None:
            nonlocal missing_attachment, project_changed
            # The approval and the job row commit together: no window where one exists without the other.
            if action in ("start", "start_write"):
                if not current(payload["path"], payload.get("project_id")):
                    project_changed = True
                    return
                attachment = payload.get("attachment")
                created.append(self.store.add_job(
                    chat_id, payload["path"], payload["name"], payload["text"], self.clock(),
                    project_id=payload.get("project_id"), scope="workspace_write" if action == "start_write" else "read_only",
                    parent_job=self._parent_id(payload, chat_id),
                    status="staging_attachment" if attachment is not None else "queued",
                    attachment=json.dumps(attachment) if attachment is not None else None,
                ))
            elif action == "rerun_confirm":
                job = self.store.job(payload["job"])
                if job is not None and job["chat_id"] == chat_id and job["retry_eligible"]:
                    if not current(job["project_path"], job["project_id"]):
                        project_changed = True
                        return
                    attachment = _parse_attachment(job["attachment"])
                    if job["attachment"] is not None and not self._attachment_file_present(attachment):
                        missing_attachment = True
                        return
                    created.append(self.store.add_job(chat_id, job["project_path"], job["project_name"],
                                                      job["text"], self.clock(), scope=job["scope"],
                                                      attachment=job["attachment"], parent_job=job["parent_job"],
                                                      project_id=job["project_id"]))
            elif action == "quota_fresh":
                job = self.store.job(payload["job"])
                if (job is not None and job["chat_id"] == chat_id and job["status"] == "paused_quota"
                        and job["task_id"] == payload["task"] and self.store.fresh_job(job["id"]) is None):
                    if not current(job["project_path"], job["project_id"]):
                        project_changed = True
                        return
                    attachment = _parse_attachment(job["attachment"])
                    if job["attachment"] is not None and not self._attachment_file_present(attachment):
                        missing_attachment = True
                        return
                    created.append(self.store.add_job(
                        chat_id, job["project_path"], job["project_name"], job["text"], self.clock(),
                        scope=job["scope"], agent=payload["agent"], attachment=job["attachment"],
                        project_id=job["project_id"],
                        parent_job=job["parent_job"], fresh_from_job=job["id"], quota_binding=json.dumps(payload),
                    ))

        callback_id = str(query.get("data") or "")
        pending = self.store.peek_callback(callback_id, chat_id, self.clock())
        if pending is not None and pending[0] in ("rerun", "rerun_confirm") and not self._recheck_rerun(
                chat_id, pending[1]["job"]):
            # Leave the button usable: nothing is known to be wrong yet.
            self._quietly("answerCallbackQuery", callback_query_id=query_id, text=msg("rerun_unknown"))
            return
        admission = (self.project_admission() if pending and pending[0] in
                     ("start", "start_write", "rerun_confirm", "quota_fresh") else nullcontext())
        with admission:
            claimed = self.store.consume_callback(callback_id, chat_id, self.clock(), on_claim)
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
        if project_changed:
            self.send(chat_id, msg("project_changed"))
        elif action == "dismiss":
            self.send(chat_id, msg("dismissed"))
        elif action == "pick":
            self._send_card(chat_id, Project(payload["name"], payload["path"]), payload["text"],
                            attachment=payload.get("attachment"), parent=self._parent_id(payload, chat_id))
        elif action == "rerun":
            job = self.store.job(payload["job"])
            if job is None or job["chat_id"] != chat_id:
                self.send(chat_id, msg("unknown_job", job=payload["job"]))
            elif not job["retry_eligible"]:
                self.send(chat_id, msg("orphan_review"))
            elif job["attachment"] is not None and not self._attachment_file_present(
                    _parse_attachment(job["attachment"])):
                self.send(chat_id, msg("rerun_file_gone"))
            else:
                card = self._new_card()
                confirm = self._button(card, msg("btn_confirm_rerun"), "rerun_confirm",
                                       {"job": payload["job"]}, chat_id)
                self.send(chat_id, msg("rerun_risk"), [[confirm]])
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
        elif action == "rerun_confirm":
            self.send(chat_id, msg("rerun_file_gone" if missing_attachment else "orphan_review"))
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
        if (job is None or job["chat_id"] != chat_id or job["project_path"] != payload.get("path")
                or (self.project_registration is not None and (
                    job["project_id"] is None or job["project_id"] != payload.get("project_id")))):
            return None
        return parent

    def _thread_context(self, job: sqlite3.Row) -> str:
        """The earlier requests and answers this job continues, oldest first and bounded."""
        exchanges: list[tuple[int, str, str]] = []
        seen = {int(job["id"])}
        parent_id = job["parent_job"]
        while type(parent_id) is int and parent_id not in seen and len(exchanges) < MAX_THREAD_DEPTH:
            parent = self.store.job(parent_id)
            if (parent is None or parent["project_path"] != job["project_path"]
                    or (self.project_registration is not None and (
                        parent["project_id"] is None or parent["project_id"] != job["project_id"]))):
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
        lines = [msg("status_header")] + [self._status_line(j) for j in jobs]
        buttons = [[self._button(self._new_card(), msg("btn_quota_job", job=j["id"]), "switch",
                                 {"job": j["id"]}, chat_id)]
                   for j in jobs if j["status"] == "paused_quota"]
        self.send(chat_id, "\n".join(lines), buttons, web_app=self._miniapp_button(chat_id))

    def _status_line(self, job: sqlite3.Row) -> str:
        state = msg(f"state_{job['status']}")
        if job["status"] == "running" and job["started_at"] is not None:
            minutes = max(0, int((self.clock() - job["started_at"]) // 60))
            return msg("status_line_timed", job=job["id"], project=job["project_name"], state=state,
                       minutes=minutes, agent=self._job_agent(job))
        return msg("status_line", job=job["id"], project=job["project_name"], state=state)

    def _job_agent(self, job: sqlite3.Row) -> str:
        task = self._task_lookup(job).get("task") or {}
        assigned = task.get("assigned") or task.get("director")
        if isinstance(assigned, str) and assigned != job["assigned_agent"]:
            self.store.update_job(job["id"], assigned_agent=assigned)
        return assigned or job["assigned_agent"] or job["agent"] or "otomatik"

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

    def _task_lookup(
        self, job: sqlite3.Row, *, reconcile: bool = False, task_id: str | None = None,
    ) -> dict[str, Any]:
        expected = job["task_id"] or task_id
        flags = ["--reconcile"] if reconcile else []
        if expected:
            flags += ["--task-id", expected]
        result = self._cli_json(job, "task-status", job["idempotency_key"], *flags)
        task = result.get("task")
        if task is None:
            return {} if expected else result
        if (not isinstance(task, dict) or task.get("role") != "director"
                or not isinstance(task.get("task_id"), str) or not task["task_id"]
                or (expected and task["task_id"] != expected)):
            return {}
        return result

    def _cli_json(self, job: sqlite3.Row, *args: str) -> dict[str, Any]:
        try:
            result = self.cli(["--project", job["project_path"], "--json", *args])
        except (OSError, subprocess.SubprocessError):
            return {}
        if result.returncode != 0:
            return {}
        try:
            data = json.loads(result.stdout)
        except (ValueError, TypeError, RecursionError):
            return {}
        return data if isinstance(data, dict) else {}

    def _inspect_delivery(
        self, job: sqlite3.Row, task_id: str,
    ) -> tuple[Path, dict[str, Any], str] | _DiscardedDelivery | None:
        info = self._cli_json(job, "deliverables", "inspect", task_id)
        manifest = info.get("manifest")
        directory = info.get("deliverable_dir")
        digest = info.get("manifest_sha256")
        if (info.get("task_id") != task_id or not isinstance(digest, str)
                or re.fullmatch(r"[0-9a-f]{64}", digest) is None):
            return None
        if info.get("discarded") is True:
            return _DiscardedDelivery(digest)
        if info.get("verified") is not True or not isinstance(manifest, dict) or not isinstance(directory, str):
            return None
        return Path(directory), manifest, digest

    def _send_deliveries(self, job: sqlite3.Row) -> None:
        chat_id = job["chat_id"]
        task = self._task_lookup(job).get("task")
        if task is None:
            raise BotError("Delivery lookup unavailable")
        workers = {child["task_id"] for child in task.get("children", [])
                   if child.get("role") == "worker" and child.get("status") == "succeeded"
                   and child.get("retained_delivery") is not False}
        inspection_failed = False
        for task_id in sorted(workers):
            info = self._inspect_delivery(job, task_id)
            if info is None:
                inspection_failed = True
                continue
            if isinstance(info, _DiscardedDelivery):
                continue
            _, manifest, digest = info
            if (self.store.delivery_rejected(job["id"], task_id, digest)
                    or self.store.delivery_notified(job["id"], task_id, digest)):
                continue
            self._send_delivery_card(job, task_id, manifest, digest)
        if inspection_failed:
            raise BotError("Delivery inspection unavailable")
        if not workers:
            self.send(chat_id, msg("delivery_none" if job["answer"] else "delivery_missing", job=job["id"]))

    def _send_delivery_card(self, job: sqlite3.Row, task_id: str, manifest: dict[str, Any], digest: str) -> None:
        chat_id = job["chat_id"]
        files = [str(relative) for _, relative in _delivery_paths(manifest)]
        card = self._new_card()
        payload = {"job": job["id"], "task": task_id, "digest": digest, "fresh_confirmation": True}
        card_id = self.send(chat_id, msg("delivery_card", job=job["id"], count=len(files), files="\n".join(files)), [[
            self._button(card, msg("btn_diff"), "diff", payload, chat_id),
            self._button(card, msg("btn_apply"), "apply", payload, chat_id),
            self._button(card, msg("btn_reject"), "reject", payload, chat_id),
        ]])
        if card_id is None:
            raise BotError("Delivery message ID unavailable")
        self.store.mark_delivery_notified(job["id"], task_id, digest)
        if job["answer"]:
            self.store.link_message(chat_id, card_id, job["id"])

    def _on_delivery(self, chat_id: int, action: str, payload: dict[str, Any]) -> None:
        job_id, task_id = payload["job"], payload["task"]
        job = self.store.job(job_id)
        if not job or job["chat_id"] != chat_id:
            return
        info = self._inspect_delivery(job, task_id)
        if isinstance(info, _DiscardedDelivery) and info.digest == payload.get("digest"):
            self.send(chat_id, msg("delivery_discarded"))
            return
        if not isinstance(info, tuple) or info[2] != payload.get("digest"):
            self.send(chat_id, msg("delivery_changed"))
            return
        directory, manifest, digest = info
        if self.store.delivery_rejected(job_id, task_id, digest):
            self.send(chat_id, msg("delivery_rejected", job=job_id))
            return
        if (action != "diff" and not payload.get("fresh_confirmation")
                and self.store.legacy_delivery_rejected(job_id, task_id)):
            self.send(chat_id, msg("delivery_reconfirm"))
            self._send_delivery_card(job, task_id, manifest, digest)
            return
        if action == "reject":
            self.store.reject_delivery(job_id, task_id, digest)
            self.send(chat_id, msg("delivery_rejected", job=job_id))
            return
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
                # The job succeeded and apply changed nothing, so a fresh run is safe to offer.
                self.store.update_job(job_id, retry_eligible=1)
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
        task = self._task_lookup(job).get("task") or {}
        reset = task.get("next_retry_at") or "unknown"
        message = msg("paused_quota", job=job["id"], project=job["project_name"], reset=reset)
        hint = "error.member_failover_disabled"
        if task.get("reason") == translate("en", hint):
            message += "\n" + translate("tr", hint)
        self.send(chat_id, message, [[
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
        self._retry_notifications()
        for job in self.store.jobs(["running"]):
            proc = self.procs.get(job["id"])
            if proc is not None:
                if proc.poll() is None:
                    if not self._stop_stuck(job, proc, now):
                        if job["stop_requested"] == 1:
                            self._try_cancel(job)
                        else:
                            self._progress_note(job, now)
                    continue
                self.procs.pop(job["id"], None)
                self._reconcile_job(job, now, process_exited=True)
            else:
                if job["stop_requested"] != 1:
                    self._progress_note(job, now)
                self._reconcile_job(job, now)
        for job in self.store.jobs(["paused_quota"]):
            self._reconcile_job(job, now, process_exited=True)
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

    def _progress_note(self, job: sqlite3.Row, now: float) -> None:
        """One note after 10 minutes, then every 20, so a long job is never silent."""
        started = job["started_at"]
        if started is None:
            return
        due = self._progress_due.setdefault(job["id"], started + PROGRESS_FIRST_SECONDS)
        if now < due:
            return
        self._progress_due[job["id"]] = now + PROGRESS_EVERY_SECONDS
        self._quietly_send(job["chat_id"], msg("still_running", job=job["id"],
                                                minutes=int((now - started) // 60), agent=self._job_agent(job)))

    def _quietly_send(self, chat_id: int, text: str) -> None:
        try:
            self.send(chat_id, text)
        except BotError as exc:
            self.log(safe_text(f"notice failed: {exc}", scrub=(self.config.token,)))

    def _stop_stuck(self, job: sqlite3.Row, proc: JobProcess, now: float) -> bool:
        """Stop a child that outlived twice the job time limit plus a margin. True when it was stopped."""
        started = job["started_at"]
        if started is None or now - started <= STUCK_AFTER_SECONDS:
            return False
        self._try_cancel(job)
        try:
            stopped = get_platform().terminate_process_group(proc.pid)
        except (OSError, PlatformUnsupportedError):
            self.log(f"could not stop the process group of job {job['id']}")
            stopped = False
        if not stopped or proc.poll() is None:
            # Keep the process handle and running slot until termination is verified.
            return False
        self.procs.pop(job["id"], None)
        self._progress_due.pop(job["id"], None)
        self._reconcile_job(job, now, process_exited=True)
        return True

    def _retry_notifications(self) -> None:
        for job in self.store.conn.execute(
                "SELECT * FROM jobs WHERE notify_pending=1 AND status!='running' AND notify_after<=? "
                "ORDER BY id LIMIT 10", (self.clock(),)).fetchall():
            self._notify_result(job)

    def _notify_result(self, job: sqlite3.Row) -> None:
        if job["chat_id"] not in self.config.allowed_user_ids:
            self.store.update_job(job["id"], notify_pending=0)
            return
        state = job["status"]
        write_result = state == "succeeded" and job["scope"] == "workspace_write"
        attempts = job["notify_attempts"] + 1
        try:
            if state == "paused_quota":
                self._send_quota_card(job)
            else:
                if not write_result or job["answer"]:
                    self._send_result(job, state, job["answer"] or job["reason"] or "",
                                      start_chunk=job["notify_chunk"])
                if write_result:
                    self._send_deliveries(job)
        except BotError as exc:
            self.log(safe_text(f"result delivery failed: {exc}", scrub=(self.config.token,)))
            if attempts < MAX_NOTIFY_ATTEMPTS:
                self.store.update_job(job["id"], notify_attempts=attempts)
            elif write_result:
                # Keep the approval card pending, but back off and say so once.
                if attempts == MAX_NOTIFY_ATTEMPTS:
                    self._quietly_send(job["chat_id"], msg("not_delivered", job=job["id"]))
                delay = min(3600.0, PAUSED_CHECK_SECONDS * 2 ** min(attempts - MAX_NOTIFY_ATTEMPTS, 6))
                self.store.update_job(job["id"], notify_attempts=attempts, notify_after=self.clock() + delay)
            else:
                self.store.update_job(job["id"], notify_pending=0)
                self._quietly_send(job["chat_id"], msg("not_delivered", job=job["id"]))
        else:
            self.store.update_job(job["id"], notify_pending=0)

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

    def _reconcile_job(self, job: sqlite3.Row, now: float, *, process_exited: bool = False) -> None:
        """Release a running slot only when the ledger rules out an open attempt."""
        interval = PAUSED_CHECK_SECONDS if job["status"] == "paused_quota" else RECONCILE_INTERVAL
        if now - self._last_reconcile.get(job["id"], float("-inf")) < interval:
            return
        self._last_reconcile[job["id"]] = now
        outcome = self._read_outcome(job["id"])
        reported_id = outcome.get("task_id")
        lookup = self._task_lookup(job, reconcile=True, task_id=reported_id if isinstance(reported_id, str) else None)
        if "task" not in lookup:
            if outcome.get("code") == "not_admitted" and (process_exited or not self._cli_may_be_running(job, now)):
                error = outcome.get("error")
                self._finish(job, "failed", reason=error if isinstance(error, str) and error.strip()
                             else msg("launch_failed"), retry_eligible=True)
                return
            # A failed lookup is compatible with an open native process group. Past every engine
            # deadline, an unreadable ledger must not hold the slot forever.
            if (job["status"] == "running" and job["started_at"] is not None
                    and now - job["started_at"] > 2 * STUCK_AFTER_SECONDS
                    and (process_exited or not self._cli_may_be_running(job, now))):
                self._finish(job, "needs_review", reason=msg("orphan_review"))
            return
        task = lookup["task"]
        if task is None:
            if not process_exited and self._cli_may_be_running(job, now):
                return
            error = job["reason"] if job["reason"] == msg("launch_failed") else None
            if outcome.get("status") == "failed" and outcome.get("code") != "unexpected_error":
                error = error or outcome.get("error")
            if (isinstance(error, str) and error.strip() and not reported_id
                    and outcome.get("code") != "unexpected_error"):
                self._finish(job, "failed", reason=error, retry_eligible=True)
            else:
                self._finish(job, "needs_review", reason=msg("orphan_review"))
            return
        task_id = task["task_id"]
        assigned = task.get("assigned") or task.get("director")
        self.store.update_job(job["id"], task_id=task_id, assigned_agent=assigned or job["assigned_agent"])
        if task.get("active") is not False:
            if task.get("active") is True and job["stop_requested"] == 1:
                self._try_cancel(self.store.job(job["id"]))
            return
        status = task.get("status")
        if job["status"] == "paused_quota" and status in ("paused_quota", "pending", "leased", "running"):
            return
        answer = ""
        reason = task.get("reason") or ""
        policy_refusal = task.get("error_kind") == ErrorKind.POLICY_REFUSAL.value
        if policy_refusal and not client_action_detail(reason):
            reason = ErrorKind.POLICY_REFUSAL.value
        elif task.get("error_kind") == ErrorKind.NO_CHANGES.value:
            reason = translate("tr", "error.no_changes")
        if status == "succeeded":
            if reported_id == task_id and outcome.get("status") == status:
                answer = _final_answer(outcome)
            answer = answer or task.get("final_message") or ""
            if not answer and job["status"] == "paused_quota":
                answer = msg("resumed_result", task=task_id)
        elif status == "blocked":
            status = "needs_review"
        elif status not in ("failed", "canceled", "paused_quota", "needs_review"):
            if not process_exited and self._cli_may_be_running(job, now):
                return
            status, reason = "needs_review", msg("orphan_review")
        if status == "failed" and _unreviewed_worker(task):
            status = "needs_review"
        if status == "needs_review" and not reason:
            reason = msg("orphan_review")
        self._finish(job, status, answer=answer, reason=reason,
                     retry_eligible=status == "failed" and not (policy_refusal or client_action_detail(reason)))

    def _recheck_rerun(self, chat_id: int, job_id: int) -> bool:
        """Revoke a rerun that the ledger no longer supports. False means the ledger gave no answer."""
        job = self.store.job(job_id)
        if job is None or job["chat_id"] != chat_id or job["status"] != "failed" or not job["task_id"]:
            return True
        task = self._task_lookup(job).get("task")
        if task is None:
            return False
        if (task.get("active") is not False or _unreviewed_worker(task)
                or task.get("error_kind") == ErrorKind.POLICY_REFUSAL.value):
            self.store.update_job(job_id, retry_eligible=0)
        return True

    def _cli_may_be_running(self, job: sqlite3.Row, now: float) -> bool:
        pid = job["pid"]
        if pid is None:
            # The earlier bot may have spawned the CLI before saving its PID.
            return job["started_at"] is None or now - job["started_at"] < RECONCILE_INTERVAL
        return _pid_alive(pid) and compare_process_identity(
            job["pid_start_id"], get_platform().process_start_id(pid),
        ) is not ProcessIdentity.REUSED

    def _paths_for(self, job_id: int) -> tuple[Path, Path]:
        return self.work_dir / f"job-{job_id}.json", self.work_dir / f"job-{job_id}.err"

    def _launch(self, job: sqlite3.Row) -> bool:
        project_path = Path(job["project_path"])
        try:
            # Queued jobs refer to the original canonical path, even if it now redirects elsewhere.
            project_current = project_path.resolve() == project_path
        except (OSError, RuntimeError, ValueError):
            project_current = False
        if self.project_registration is not None:
            current_id = self.project_registration(project_path)
            project_current = project_current and current_id is not None and current_id == job["project_id"]
        if not project_current:
            self.store.update_job(job["id"], status="failed", finished_at=self.clock())
            self.send(job["chat_id"], msg("failed", job=job["id"], project=job["project_name"],
                                          output=msg("project_changed")))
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
            original = json.dumps({"original_request": job["text"]}, ensure_ascii=False)
            coordinator = _COORDINATOR_PROMPT + "\n\nOriginal owner request (context only):\n" + original
            prompt = [*worker_agent, *delegate, "--", coordinator]
        agent = ["--agent", director] if director else []
        argv = oksoko_argv(
            "--project", job["project_path"], "--json", "run", "--result-envelope",
            "--scope", job["scope"], "--timeout", str(JOB_TIMEOUT_SECONDS),
            "--idempotency-key", job["idempotency_key"], *agent, *account, *prompt,
        )
        # Record the launch intent first: a crash after spawning must never start a second child.
        self.store.update_job(job["id"], status="running", started_at=self.clock())
        try:
            proc = self.launcher(argv, out_path, err_path)
        except OSError as exc:
            self.store.update_job(job["id"], reason=msg("launch_failed"))
            self.log(safe_text(f"launch of job {job['id']} failed: {exc}", 300, scrub=(self.config.token,)))
            self._reconcile_job(self.store.job(job["id"]), self.clock(), process_exited=True)
            return self.store.job(job["id"])["status"] == "running"
        self.procs[job["id"]] = proc
        self.store.update_job(job["id"], pid=proc.pid, pid_start_id=get_platform().process_start_id(proc.pid))
        card = self._new_card()
        self.send(job["chat_id"], msg("started", job=job["id"], project=job["project_name"]),
                  [[self._button(card, msg("btn_stop"), "stop", {"job": job["id"]}, job["chat_id"])]])
        return True

    def _read_outcome(self, job_id: int) -> dict[str, Any]:
        out_path, _ = self._paths_for(job_id)
        try:
            outcome = json.loads(read_bounded(out_path, MAX_RESULT_READ) or "{}")
        except (ValueError, RecursionError):
            outcome = {}
        return outcome if isinstance(outcome, dict) else {}

    def _finish(self, job: sqlite3.Row, state: str, *, answer: str = "", reason: str = "",
                retry_eligible: bool = False) -> None:
        scrub = (self.config.token,)
        self.store.update_job(job["id"], status=state, finished_at=self.clock(),
                              answer=safe_text(answer, MAX_ANSWER, scrub=scrub) or None,
                              reason=safe_text(" ".join(reason.split()), MAX_REASON, scrub=scrub) or None,
                              retry_eligible=int(retry_eligible), notify_pending=1, notify_attempts=0,
                              notify_chunk=0, notify_after=0)
        if state != "paused_quota":
            self._last_reconcile.pop(job["id"], None)
        self._progress_due.pop(job["id"], None)
        for path in self._paths_for(job["id"]):
            try:
                path.unlink()
            except OSError:
                pass
        self._notify_result(self.store.job(job["id"]))

    def _send_result(self, job: sqlite3.Row, state: str, text: str, *, start_chunk: int = 0) -> None:
        buttons = self._file_buttons(job, text) if text and state != "canceled" else None
        policy_refusal = text == ErrorKind.POLICY_REFUSAL.value
        if state == "failed" and job["retry_eligible"] and not policy_refusal:
            retry = self._button(self._new_card(), msg("btn_retry"), "rerun", {"job": job["id"]}, job["chat_id"])
            buttons = [*(buttons or []), [retry]]
        if state == "failed" and client_action_detail(text):
            body = msg("failed", job=job["id"], project=job["project_name"], output=text)
        elif state == "failed" and policy_refusal:
            body = msg("failed", job=job["id"], project=job["project_name"],
                       output=translate("tr", "error.member_policy_refusal"))
        elif state == "failed":
            reason, next_step = _telegram_engine_reason(_shorten_paths(text, job["project_path"]),
                                                        job["assigned_agent"] or job["agent"])
            template = "failed_reason" if not job["task_id"] else "failed_after_run"
            body = msg(template, job=job["id"], project=job["project_name"],
                       reason=reason or msg("launch_failed"), next_step=next_step)
        else:
            output = _shorten_paths(text, job["project_path"]) or msg("no_output")
            if state == "needs_review":
                next_step = msg("review_risk")
                if client_action_detail(text):
                    next_step = ""
                elif text in (ErrorKind.NO_CHANGES.value, translate("tr", "error.no_changes"),
                            translate("en", "error.no_changes")):
                    output = translate("tr", "error.no_changes")
                    next_step = translate("tr", "telegram.no_changes_next")
                elif text == translate("en", "error.quota_after_result"):
                    output = translate("tr", "error.quota_after_result")
                elif text == translate("en", "error.no_output"):
                    output = translate("tr", "error.no_output")
                elif excluded := _EXCLUDED_PATHS.search(output):
                    paths = ", ".join(part.strip().strip("'\"") for part in excluded[1].split(",") if part.strip())
                    output = msg("excluded_files", paths=paths or "?")
                elif text:
                    known = _ENGINE_REASON_TR.get(text.strip().lower().removeprefix("err_"))
                    output = known or msg("technical_detail", output=output)
                if next_step:
                    output = f"{output}\n\n{next_step}"
            body = msg(state, job=job["id"], project=job["project_name"], output=output)
        chunks = [body]
        if text and state not in ("canceled", "failed", "needs_review"):
            chunks = _split_message(f"{body}\n\n{msg('follow_up_hint')}")
        elif state in ("failed", "needs_review"):
            chunks = _split_message(body)
        replyable = bool(text) and state not in ("canceled", "failed", "needs_review")
        for index, chunk in enumerate(chunks[:-1]):
            if index < start_chunk:
                continue
            part_id = self.send(job["chat_id"], chunk)
            if part_id is not None and replyable:
                self.store.link_message(job["chat_id"], part_id, job["id"])
            self.store.update_job(job["id"], notify_chunk=index + 1)
        if len(chunks) - 1 < start_chunk:
            return
        message_id = self.send(job["chat_id"], chunks[-1], buttons)
        if message_id is not None and replyable:
            self.store.update_job(job["id"], result_message_id=message_id)
            self.store.link_message(job["chat_id"], message_id, job["id"])
        self.store.update_job(job["id"], notify_chunk=len(chunks))

    # ---- polling loop
    def poll_once(self) -> None:
        offset = self.store.get("offset")
        updates = self.api.call("getUpdates", offset=int(offset) if offset else None,
                                timeout=POLL_TIMEOUT, allowed_updates=["message", "callback_query"]) or []
        self.store.purge(self.clock())
        for update in updates:
            try:
                if not isinstance(update, dict) or type(update.get("update_id")) is not int:
                    continue
                offset = str(update["update_id"] + 1)
            except (TypeError, ValueError, OverflowError):
                continue
            # Confirmation callbacks are replay-safe after their durable claim.
            if "callback_query" not in update:
                self.store.put("offset", offset)
            try:
                self.handle_update(update)
            except BotError as exc:
                self.log(safe_text(f"update failed: {exc}", scrub=(self.config.token,)))
                sender = _update_sender(update)
                if type(sender) is int and sender in self.config.allowed_user_ids:
                    self._quietly_send(sender, msg("generic_error"))
            except Exception as exc:  # noqa: BLE001 - malformed update must not stop the bot
                self.log(f"update failed: {type(exc).__name__}")
                sender = _update_sender(update)
                if type(sender) is int and sender in self.config.allowed_user_ids:
                    self._quietly_send(sender, msg("generic_error"))
            finally:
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
        raise BotError(msg("setup_token_rejected"))
    api = api_factory(token)
    try:
        me = api.call("getMe") or {}
    except BotError:
        raise BotError(msg("setup_token_rejected")) from None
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
                out(msg("setup_skipped"))
                continue
            try:
                with _telegram_lock(paths, name="telegram-config.lock"):
                    owner = int(sender["id"])
                    existing = load_config(paths) if os.path.lexists(config_path(paths)) else BotConfig(token, owner)
                    config = replace(existing, token=token, allowed_user_id=owner,
                                     additional_user_ids=tuple(uid for uid in existing.additional_user_ids if uid != owner))
                    path = save_config(paths, config)
                    with closing(BotStore(_state_dir(paths) / "bot.db")) as store:
                        store.put("offset", str(offset))
                        store.cancel_jobs_outside_allowlist(config.allowed_user_ids, clock())
            except BlockingIOError:
                raise BotError(translate("tr", "error.setup_telegram_busy")) from None
            greeting_params: dict[str, Any] = {
                "chat_id": int(chat["id"]),
                "text": safe_text(msg("greeting"), scrub=(token,)),
            }
            if config.miniapp_url:
                greeting_params["reply_markup"] = {
                    "inline_keyboard": [[{"text": msg("btn_miniapp"), "web_app": {"url": config.miniapp_url}}]]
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
            # A status probe can briefly take the same lock while the new bot starts.
            for attempt in range(6):
                try:
                    lock = resources.enter_context(_telegram_lock(paths))
                    break
                except BlockingIOError:
                    if attempt == 5:
                        raise
                    time.sleep(0.05)
            _write_lock_owner(lock, "starting")
        except BlockingIOError:
            raise BotError("Another oksoko bot is already running for this Oksoko home") from None
        except (OSError, ValueError):
            raise BotError("Cannot safely acquire the Telegram bot lock") from None
        config = load_config(paths)
        if not config.allowed_user_ids:
            raise BotError("No approved Telegram user. Run 'oksoko bot setup' or pair from the panel.")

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
        from oksoko.store import StateStore, StoreError

        def project_admission():
            if not paths.db_file.exists():
                return nullcontext()
            return StateStore(paths.db_file, create=False).project_admission()

        def project_registration(path: Path) -> str | None:
            try:
                if not paths.db_file.exists():
                    return None
                state_store = StateStore(paths.db_file, create=False, read_only=True)
                project = state_store.get_project_by_path(path)
                return project.project_id if project and project.canonical_path == str(path) else None
            except (OSError, StoreError, sqlite3.Error):
                return None

        bot = Bot(TelegramAPI(config.token), config, store, state / "jobs",
                  projects=lambda: registered_projects(paths),
                  project_identity=lambda project: registered_project_identity(paths, project),
                  sensitive_excludes=lambda: load_global_config(paths).sensitive_excludes, log=log,
                  threads=threads, refresh_config=refresh_config, project_admission=project_admission,
                  project_registration=project_registration,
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
                log(safe_text(f"Mini App server could not start on port {config.miniapp_port}: {exc}",
                              scrub=(config.token,)))
                try:
                    bot.send(config.allowed_user_id, msg("miniapp_failed", port=config.miniapp_port))
                except BotError:
                    pass
            else:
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
    info: dict[str, Any] = {"configured": False, "config_file": str(config_path(paths)), "running": False}
    try:
        with _telegram_lock(paths, create=False):
            pass
    except BlockingIOError:
        info["running"] = True
        try:
            with (_state_dir(paths) / "bot.lock").open("rb") as lock:
                lock.seek(1)
                owner = lock.read(64).decode("ascii", errors="ignore").strip().split()
            if owner and owner[0].isdigit():
                info["pid"] = int(owner[0])
        except OSError:
            pass
    except (OSError, ValueError, BotError):
        pass
    try:
        config = load_config(paths)
        info.update(configured=bool(config.allowed_user_ids), allowed_user_id=config.allowed_user_id,
                    additional_user_ids=list(config.additional_user_ids), aliases=config.aliases)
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
