"""Small bilingual vocabulary for offline project memory retrieval.

Match known phrases as units. Every other term still has to match. Never
rewrite an identifier, a path, a query with operators, or the indexed text.
"""

from __future__ import annotations

import re

_GROUPS = (
    "deploy|deploying|deployed|deployment|deployments|release|rollout|ship|publish|publication|"
    "yayın|yayına al|yayına alma|yayına almak|yayınlama|yayınlamak|yayınlandı|yayımla|canlıya al|"
    "canlıya alma|canlıya çıkış|dağıtım",
    "rollback|roll back|revert|undo|geri al|geri alma|geri dön|geri dönüş",
    "login|log in|signin|sign in|authentication|authenticate|auth|giriş|giriş yap|giriş yapma|oturum aç|"
    "oturum açma|kimlik doğrulama",
    "authorization|permission|permissions|access control|yetkilendirme|yetki|izin|izinler|erişim izni",
    "password|passwords|parola|şifre|parolayı|şifreyi",
    "reset|resetting|sıfırla|sıfırlama|sıfırlamak|yenileme",
    "failure|error|bug|defect|issue|problem|problems|fault|crash|failed|fails|failing|hata|hatası|sorun|sorunu|"
    "arıza|başarısız|başarısızlık|çökme",
    "fix|repair|resolve|solution|resolved|çözüm|çözümü|düzelt|düzeltme|giderme|onarım",
    "slow|slowdown|latency|delay|performance|yavaş|yavaşlık|gecikme|performans",
    "timeout|time out|timed out|zaman aşımı|zaman aşımına uğradı",
    "database|db|veritabanı|veri tabanı",
    "backup|back up|backups|yedek|yedekleme|yedekle",
    "restore|recovery|recover|geri yükleme|geri yükle|kurtarma",
    "migration|migrate|geçiş|taşıma|göç",
    "delete|deletion|remove|removal|sil|silme|kaldır|kaldırma",
    "search|find|lookup|arama|ara|bul",
    "memory|hafıza|bellek",
    "decision|decisions|choice|karar|kararı|kararlar",
    "approved|accepted|onaylı|onaylanan|onaylandı",
    "risk|risks|hazard|danger|riskler|tehlike",
    "urgent|critical|kritik|acil",
    "open|outstanding|pending|unfinished|unresolved|todo|açık|bekleyen|kalan|tamamlanmamış",
    "work|task|tasks|job|iş|işler|görev|görevler",
    "quota|limit|rate limit|capacity|kota|sınır|kapasite",
    "exhaustion|exhausted|depleted|exceeded|ran out|bitti|tükendi|aşıldı|aşımı|tükenmesi",
    "cost|price|expense|maliyet|fiyat|ücret",
    "notification|notifications|alert|alerts|bildirim|bildirimler|uyarı",
    "handoff|handover|hand over|devir|devretme|devralma",
    "test|tests|testing|verification|validation|testler|testleri|doğrulama|sınama",
    "security|safety|güvenlik",
    "payment|payments|ödeme|ödemeler",
    "customer|client|müşteri",
    "user|users|kullanıcı|kullanıcılar",
    "connection|connectivity|network|bağlantı|ağ",
    "configuration|config|settings|ayar|ayarlar|yapılandırma",
    "cache|caching|önbellek|ön bellek",
    "document|documentation|docs|belge|belgeler|dokümantasyon",
    "update|upgrade|güncelle|güncelleme|yükseltme",
    "offline|çevrim dışı|çevrimdışı",
    "online|çevrim içi|çevrimiçi",
)
_CONCEPTS = {
    tuple(phrase.split()): index
    for index, group in enumerate(_GROUPS) for phrase in group.split("|")
}
_MAX_PHRASE = max(map(len, _CONCEPTS))
_IDENTIFIER = re.compile(r"[\w./:\\-]*[./:\\_-][\w./:\\-]+$")


def is_identifier(query: str) -> bool:
    return bool(_IDENTIFIER.fullmatch(query))


def concepts(groups: list[tuple[str, ...]]) -> dict[int | str, set[str]]:
    """Return concepts and original spellings for snippet placement."""
    result: dict[int | str, set[str]] = {}
    i = 0
    while i < len(groups):
        for length in range(min(_MAX_PHRASE, len(groups) - i), 0, -1):
            words = groups[i:i + length]
            concept = _CONCEPTS.get(tuple(word[0] for word in words))
            if concept is None and any(len(word) > 1 for word in words):
                concept = _CONCEPTS.get(tuple(word[-1] for word in words))
            if concept is not None:
                result.setdefault(concept, set()).update(words[0])
                i += length
                break
        else:
            for word in groups[i]:
                result.setdefault(word, set()).add(word)
            i += 1
    return result
