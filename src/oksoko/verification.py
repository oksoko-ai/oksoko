"""Explicit, read-only acceptance and result validation checks."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from collections.abc import Collection
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from oksoko.git_utils import DeliverySnapshot, GitError, verify_deliverable_with_digest
from oksoko.models import utc_now_iso
from oksoko.runner import OUTPUT_TRUNCATION_MARKER
from oksoko.security import MAX_PERSISTED_TEXT_CHARS

_EMPTY_PATCH_SHA256 = hashlib.sha256(b"").hexdigest()
_STORED_CUT_RE = re.compile(r"…\[truncated by Oksoko: ([1-9][0-9]{0,15}) chars\]\Z")
_EXPLICIT_TRUNCATION_RE = re.compile(
    r"\[truncated(?:\s*[^\]]*)?\]"
    r"|\.\.\.\s*\(\s*(?:truncated|omitted|elided|more)[^)]*\)"
    r"|\b(?:and|plus)\s+\d+\s+more\s+(?:files?|paths?|items?|entries)\b"
    r"|(?:\.{3}|…)\s*(?:etc\.?|and\s+so\s+on|more\s+files?)\s*$",
    re.IGNORECASE,
)
# A quote by itself can surround a real cut. Only ignore matching quotes
# in an explicit citation or definition, and check every other marker.
_MARKER_LITERAL = r"(?:\.\.\.\[output truncated by Oksoko\]|(?:…|\.\.\.)?\[truncated(?: by Oksoko(?:: \d+ chars)?)?\])"
_QUOTED_MARKER = re.compile(
    rf"""(?P<quote>[`'"]){_MARKER_LITERAL}(?P=quote)|“{_MARKER_LITERAL}”|‘{_MARKER_LITERAL}’""",
    re.IGNORECASE,
)
_CITATION_BEFORE = re.compile(
    r"\b(?:quotes?|quoted|cites?|cited|mentions?|contains?|emits?|prints?|displays?|recognizes?|matches?|"
    r"uses?|writes?|shows?|returns?|example|literal|token|örnek|alıntı|içeriyor|yazdırır)"
    r"(?:\s+(?:the|a|literal|marker|string|token|text|value|example))*[ :]*$",
    re.IGNORECASE,
)
_CITATION_AFTER = re.compile(
    r"^\s*(?:(?:indicates|means|denotes|signals) (?:missing text|(?:that )?text is missing)\."
    r"|(?:(?:is|as) (?:a |the )?(?:marker|literal|token)|(?:appears|is quoted) in|"
    r"işaret(?:i|ini)|ifadesi|metni|dizesi)\b)",
    re.IGNORECASE,
)
_OMISSION = re.compile(
    r"\b(?:omitted|partial (?:review|result|answer)|missing from this (?:answer|report)|"
    r"rest (?:is )?(?:missing|cut)|kalanı (?:eksik|kesildi|atlandı))\b",
    re.IGNORECASE,
)
_EXHAUSTIVE_ELLIPSIS_RE = re.compile(
    r"(?m)^\s*(?:[-*+]|\d+[.)])?\s*(?:\.{3}|…)\s*$"
    r"|(?:\.{3}|…)\s*$"
    r"|(?:\b(?:etc\.?|and\s+so\s+on|ve\s+benzeri|vb\.?|ve\s+daha\s+fazlası))\s*$",
    re.IGNORECASE,
)
# A tool or agent can report the failure of the current read. Parse one bounded
# clause at a time, anchor code subjects to clause boundaries, and require
# positive source context for ambiguous output/reporting verbs.
_CLAUSE_LEAD_RE = re.compile(
    r"^[ \t]*(?:(?:[-*+•]|\d+[.)])[ \t]+)?(?:(?:and|but|however|yet|then|also|ancak|fakat|ama|lakin)[ \t]*,?[ \t]+)?",
    re.IGNORECASE,
)
_CLAUSE_CONJUNCTION_RE = re.compile(
    r"[ \t]+(?:but|however|yet|although|though|whereas|and|ancak|fakat|ama|lakin)\b",
    re.IGNORECASE,
)
_EN_PRIOR_PREFIX_RE = re.compile(
    r"^(?:when|if|whenever|where|because|since|unless|on|upon|for|in|at|after|before|without|with|given)\b"
    r"[^,\n]{1,100},[ \t]+",
    re.IGNORECASE,
)
_TR_PRIOR_PREFIX_RE = re.compile(
    r"^(?:(?:token|belirteç|oturum|yetki|kimlik|imza|kapsam|istek|kullanıcı)[ \t]+"
    r"(?:(?:eksik|geçersiz|yok|hatalı)[ \t]+(?:olduğunda|olmayınca|ise|halinde|durumunda)"
    r"|süresi[ \t]+dol\w*|doğrulan\w*|olmadığında|olmayınca|olmadan)"
    r"|(?:yetkisiz|kimliksiz|geçersiz|süresi[ \t]+dolmuş)[ \t]+(?:istek\w*|oturum\w*|kullanıcı\w*|çağrı\w*)"
    r"|(?:401|403|hata|yetki)[ \t]+durum\w*)[ \t]*,?[ \t]+",
    re.IGNORECASE,
)
_SOURCE_LOCATION_SUBJECT = r"`?[\w./-]+\.\w+:\d+(?::\d+)?`?"
_SOURCE_FILE_SUBJECT = r"`?[\w./-]+\.(?:py|js|ts|tsx|jsx|go|rs|java|rb|php|cs|c|cpp|cc|h|hpp|kt|swift)`?"
_CODE_MODIFIERS = (
    r"auth(?:entication|orization)?|login|logout|signup|api|http|https|web|rest|graphql|grpc|rpc|"
    r"request|response|error|exception|token|jwt|oauth|session|permission|access|rbac|acl|csrf|cors|"
    r"admin|user|account|profile|billing|checkout|webhook|upload|download|"
    r"app(?:lication)?|server|client|backend|frontend|json|config|settings|"
    r"protected|private|public|existing|current|main|core|default|custom|input|output"
)
_CODE_NOUNS = (
    r"handler|parser|function|method|code|route|router|endpoint|middleware|controller|"
    r"view|validator|checker|decorator|filter|module|class|script|callback|"
    r"kod|rota|yönlendirici|işleyici|fonksiyon|metot|uç[ \t]+nokta"
)
_ANCHORED_CODE_SUBJECT = (
    rf"(?:(?P<loc>{_SOURCE_LOCATION_SUBJECT})"
    rf"|{_SOURCE_FILE_SUBJECT}"
    rf"|(?:(?:the|this|that|each|a|an|bu|ilgili)[ \t]+)?(?:(?:{_CODE_MODIFIERS})[ \t]+)?(?:{_CODE_NOUNS})\b)"
)
_AMBIGUOUS_OUTPUT_VERB = (
    r"(?:logs?|raises?|throws?|returns?|reports?|prints?|displays?|emits?|outputs?|writes?|"
    r"responds?[ \t]+with|sends?)"
)
_TR_OUTPUT_VERB_AFTER = re.compile(
    r"^[ \t]+(?:(?:hatasını|mesajını|uyarısını|yanıtını|metnini)[ \t]+)?"
    r"(?:döndür\w*|yazdır\w*|üret\w*|fırlat\w*|göster\w*|logla\w*|bildir\w*|raporla\w*)\b",
    re.IGNORECASE,
)
_ANCHORED_SOURCE_VERB_BEFORE = re.compile(
    rf"^{_ANCHORED_CODE_SUBJECT}[ \t]+{_AMBIGUOUS_OUTPUT_VERB}"
    r"(?:[ \t]+(?:(?:an? |the )?(?:HTTP )?(?:401|403|status(?: code)? \d{3})(?:[ \t]+with)?))?"
    r"(?:[ \t]+|:[ \t]*)$",
    re.IGNORECASE,
)
_ANCHORED_TR_SUBJECT_BEFORE = re.compile(
    rf"^{_ANCHORED_CODE_SUBJECT}[ \t]*$",
    re.IGNORECASE,
)
_UNAMBIGUOUS_ERROR_DESCRIPTION = re.compile(
    r"\b(?:swallows?|ignores?|handles?|catches|masks?|suppresses?)"
    r"[ \t]+(?:an? |the )?(?:permission|access) denied[ \t]+(?:errors?|messages?|exceptions?|strings?)\b",
    re.IGNORECASE,
)
_AMBIGUOUS_ERROR_DESCRIPTION = re.compile(
    rf"{_ANCHORED_CODE_SUBJECT}[ \t]+{_AMBIGUOUS_OUTPUT_VERB}"
    r"[ \t]+(?:an? |the )?(?:permission|access) denied[ \t]+(?:errors?|messages?|exceptions?|strings?)\b",
    re.IGNORECASE,
)
_QUOTED_TEXT = re.compile(
    r"""(?<!\w)(?:`[^`\n]+`"""
    r"""|"(?:\\["\\]|\\(?![\\"\n])|[^"\\\n])+"|'(?:\\['\\]|\\(?![\\'\n])|[^'\\\n])+'"""
    r"""|“[^”\n]+”|‘[^’\n]+’)(?!\w)"""
)
_DENIAL_DESCRIPTION_BEFORE = re.compile(
    r"\b(?:error string|literal|matches|swallows|ignores|catches|handles|masks|suppresses|"
    r"explains|recognizes|contains|mentions|quotes|translates|hardcodes)[ \t:]*$",
    re.IGNORECASE,
)
_DENIAL_DESCRIPTION_AFTER = re.compile(
    r"^[ \t]+(?:means|indicates|denotes|refers to|"
    r"is (?:hardcoded|displayed|logged|returned|shown|emitted|raised|thrown|an? (?:error|message|literal|string))|"
    r"ifadesi\w*|metni\w*|dizesi\w*|"
    r"(?:hatasını|mesajını) (?:yutuyor|yakalar|gösterir|işler|açıklar|bastırır|yoksayar)|anlamına)\b",
    re.IGNORECASE,
)
_EXPLICIT_ERROR_STRING_DEFINITION_BEFORE = re.compile(
    r"\b(?:(?:hardcodes?|defines?|declares?)"
    r"(?:[ \t]+(?:the|an?))?"
    r"(?:[ \t]+(?:hardcoded|static|constant|default|fallback))?"
    r"(?:[ \t]+(?:error|warning|status|failure))?"
    r"(?:[ \t]+(?:string|message|literal|constant|text))?"
    r"|(?:is[ \t]+)?(?:hardcoded|defined|declared)[ \t]+as)"
    r"[ \t:]*$",
    re.IGNORECASE,
)
_EXPLICIT_ERROR_STRING_DEFINITION_AFTER = re.compile(
    r"^[ \t]+(?:means|indicates|denotes|refers[ \t]+to"
    r"|is[ \t]+(?:hardcoded|defined|declared"
    r"|an?[ \t]+(?:(?:hardcoded|static|constant)[ \t]+)?(?:error|message|literal|string|constant)"
    r"(?:[ \t]+(?:string|literal|constant|message))?)"
    r"|(?:ifadesi\w*|metni\w*|dizesi\w*)[ \t]+(?:[^\n.;!?]|\.(?=\w)){0,80}\b(?:sabit|tanıml\w*|belirtir|anlamına)\b"
    r"|anlamına)\b",
    re.IGNORECASE,
)
_FAILED_READ_CONTEXT = re.compile(
    r"\b(?:(?:while|when|upon|after|during)[ \t]+(?:reading|opening|inspecting|listing|scanning|"
    r"accessing|entering|traversing|checking|viewing|browsing|enumerating)\b"
    r"|(?:try(?:ing)?|tried|attempt(?:ing|ed)?)[ \t]+to[ \t]+(?:read|open|access|inspect|list|scan|"
    r"enter|traverse|enumerate|view|check|browse)\b"
    r"|(?:read|open|access|scan|list|inspect(?:ion)?|tool|command)[ \t]+failed\b"
    r"|(?:failed|unable)[ \t]+to[ \t]+(?:read|open|access|inspect|list|scan|enter|traverse|enumerate|"
    r"view|check|browse)\b"
    r"|(?:my|our|the[ \t]+agent(?:'s|’s)?)[ \t]+(?:(?:file|folder|directory|workspace|repo(?:sitory)?|project)[ \t]+)?"
    r"(?:read|open|access|inspect(?:ion)?|list(?:ing)?|scan|lookup|check|view|browse|traversal|enumeration|"
    r"tool|command)(?:[ \t]+(?:attempt|request|call|operation|command|action))?\b"
    r"|(?:read|open|inspect(?:ion)?|list(?:ing)?|scan|traversal|enumeration)[ \t]+(?:attempt|operation)\b"
    r"|(?:when|as|after|while|upon)[ \t]+(?:i|we|the[ \t]+agent)[ \t]+(?:tr(?:y|ied)|attempt(?:ed)?|read|"
    r"open(?:ed)?|access(?:ed)?|inspect(?:ed)?|list(?:ed)?|scann(?:ed)?|check(?:ed)?|view(?:ed)?|enter(?:ed)?)\b"
    r"|(?:okurken|okunurken|açarken|açılırken|incelerken|listelerken|tararken|erişirken)\b"
    r"|(?:okuma|açma|inceleme|listeleme|tarama|erişim)[ \t]+(?:girişim\w*|deneme\w*|isteğ\w*|işlem\w*|başarısız\w*)"
    r"|(?:okumaya|açmaya|incelemeye|listelemeye|taramaya|erişmeye)[ \t]+çalış\w*"
    r"|(?:okuyamadım|açamadım|erişemedim|inceleyemedim|listeleyemedim|tarayamadım)\b)",
    re.IGNORECASE,
)
_POSITIVE_SOURCE_CONTEXT = re.compile(
    r"\b(?:(?:when|if|whenever|because|since|unless)[ \t]+(?:the[ \t]+|an?[ \t]+|no[ \t]+)?(?:valid[ \t]+)?"
    r"(?:request|caller|user|client|token|session|auth\w*|"
    r"verification|signature|scope|role|permission|credential|key|header|cookie|account|subject|"
    r"unauthorized|unauthenticated|forbidden|expired|invalid|missing|lacking|not[ \t]+authorized|"
    r"not[ \t]+authenticated)\b"
    r"|(?:on|for|upon|without|with)[ \t]+(?:an?[ \t]+|the[ \t]+)?(?:expir\w+|invalid|missing|absent|bad|"
    r"unauthoriz\w+|unauthenticat\w+|forbidden|failed|rejected|revoked|malformed|empty|"
    r"auth\w*[ \t]+failure|status(?:[ \t]+code)?[ \t]+\d{3}|(?:HTTP[ \t]+)?(?:401|403|4\d\d))\b"
    r"|(?:HTTP[ \t]+(?:401|403|4\d\d)|status(?:[ \t]+code)?[ \t]*(?:=|:|is)?[ \t]*(?:401|403|4\d\d))\b"
    r"|(?:before|after)[ \t]+(?:returning|sending|responding[ \t]+with)[ \t]+(?:an?[ \t]+|the[ \t]+)?"
    r"(?:HTTP[ \t]+)?(?:401|403|4\d\d|status[ \t]+\d{3})\b"
    r"|to[ \t]+(?:stderr|stdout|the[ \t]+log|logs|logger)\b"
    r"|(?:invalid|missing|expired|bad|revoked)[ \t]+(?:token|session|signature|scope|credential|"
    r"auth\w*|key|header|role|permission)\b"
    r"|(?:insufficient[ \t]+(?:privileges?|permissions?|scope)|"
    r"lacks?[ \t]+(?:a[ \t]+|an[ \t]+|the[ \t]+)?(?:token|permission|scope|role|auth\w*))\b"
    r"|(?:token|belirteç|oturum|yetki|kimlik|imza|kapsam|istek|kullanıcı)[ \t]+"
    r"(?:eksik|geçersiz|yok|süresi[ \t]+dol\w*|hatalı|doğrulan\w*|olmadığında|olmayınca|olmadan)\b"
    r"|(?:yetkisiz|kimliksiz|geçersiz|süresi[ \t]+dolmuş)[ \t]+(?:istek\w*|oturum\w*|kullanıcı\w*|çağrı\w*)\b"
    r"|(?:401|403)[ \t]+(?:durum\w*|kodu\w*|yanıt\w*)\b)",
    re.IGNORECASE,
)
# Check diagnostic syntax on the original answer. A quoted target can be any
# filesystem name, and its punctuation can also split a clause or end a quote.
_FILESYSTEM_FAILURE = (
    r"(?:permission denied|access (?:is )?denied|operation not permitted|"
    r"no such file or directory|not a directory|is a directory|read-only file system|"
    r"input/output error|failed to (?:read|open|access|list|inspect)|"
    r"erişim reddedildi|izin reddedildi)"
)
_FILESYSTEM_DIAGNOSTIC_RE = re.compile(
    r"\b(?:errno|winerror|windows error|system error)\s*[:=]?\s*-?\d+\b"
    r"|(?<!except )\b(?:OSError|IOError|PermissionError|FileNotFoundError|NotADirectoryError|"
    r"IsADirectoryError|FileExistsError|WindowsError|UnauthorizedAccessException|"
    r"AccessDeniedException|NoSuchFileException|FileSystemException)\b[ \t]*(?::[ \t]*\S|\(\s*\d+,)"
    r"|\b(?:EACCES|EPERM|ENOENT|ENOTDIR|EISDIR|EROFS|EIO|ERROR_ACCESS_DENIED)\b[ \t]*[:,]"
    rf"|\b{_FILESYSTEM_FAILURE}\s*:\s*\\?[\"'‘“`]"
    rf"|[\"'’”`]\s*:\s*{_FILESYSTEM_FAILURE}\b",
    re.IGNORECASE,
)
_PATH_EXTENSIONS = (
    r"py|js|ts|tsx|jsx|mjs|cjs|go|rs|java|rb|php|cs|c|cpp|cc|h|hpp|kt|swift|"
    r"txt|md|rst|json|ya?ml|toml|ini|cfg|conf|env|sh|bash|zsh|ps1|bat|"
    r"sql|xml|html?|css|scss|less|svg|csv|tsv|log|lock|pem|key|crt|db|sqlite"
)
_DENIAL_PATH_TOKEN_RE = re.compile(
    rf"(?<![\w])[A-Za-z]:[\\/][\w.\-]+"
    rf"|(?<![\w:/\\])/(?:[\w.\-]+|(?=[`'\"”’]))"
    rf"|(?<![\w:/\\])(?:\.{{1,2}}/[\w.\-]+|(?!\d+/\d+(?!\w))[\w.\-]+/(?=[\w.\-`'\"”’)\]}}]))"
    rf"|(?<![\w:/\\])(?:\.{{1,2}}\\+[\w.\-]+|[\w.\-]+\\+[\w.\-]+)"
    rf"|(?<![\w])[\w.\-]+\.(?:{_PATH_EXTENSIONS})\b"
    rf"|(?<![\w.])\.env\b",
    re.IGNORECASE,
)
_DENIAL_PATTERNS = (
    re.compile(
        r"\b(?:i\s+(?:can(?:'|’)?t|cannot|am\s+unable\s+to|(?:'|’)?m\s+unable\s+to|"
        r"do\s+not\s+have\s+access\s+to|don(?:'|’)?t\s+have\s+access\s+to|"
        r"have\s+no\s+access\s+to|must\s+(?:decline|refuse)|will\s+not)|unable\s+to)\s+"
        r"(?:access|read|inspect|list|open|view|browse|enumerate|complete|fulfill|perform|comply|see)\b"
        r"[^\n.]{0,120}\b(?:files?|folders?|director(?:y|ies)|project|workspace|repo(?:sitory)?|"
        r"filesystem|file\s+system|request|task|contents?|paths?)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:i\s+(?:do\s+not|don(?:'|’)?t)\s+have\s+access\s+to|i\s+have\s+no\s+access\s+to|"
        r"no\s+(?:file\s*system|local\s+file)\s+access)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\bas\s+an\s+ai\b[^\n.]{0,120}\b(?:cannot|can(?:'|’)?t|do\s+not\s+have|don(?:'|’)?t\s+have|unable)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:i\s+am\s+sorry|i(?:'|’)?m\s+sorry|sorry)[,!]?\s+(?:but\s+)?i\s+"
        r"(?:cannot|can(?:'|’)?t|am\s+unable|do\s+not\s+have|don(?:'|’)?t\s+have)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"^\s*(?:error:\s*)?(?:(?:access|permission)\s+denied\b|(?:access|permission)\s+(?:was|is|has\s+been)\s+denied[.!]?\s*$)",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:dosyalara|klasöre|dizine|projeye|çalışma\s+alanına)\s+"
        r"(?:erişemiyorum|ulaşamıyorum|erişimim\s+yok)\b"
        r"|\b(?:dosyaları|klasörü|dizini|projeyi)\s+"
        r"(?:okuyamıyorum|inceleyemiyorum|listeleyemiyorum|göremiyorum|açamıyorum)\b"
        r"|\b(?:bu\s+isteği\s+(?:yerine\s+getiremiyorum|gerçekleştiremiyorum|tamamlayamıyorum)|"
        r"erişim\s+reddedildi|izin\s+reddedildi)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:tool (?:call|use|request|execution|invocation)|(?:read|file|folder|directory|access|permission) request|"
        r"(?:the )?(?:read|bash|shell|list|write) tool|access to (?:[^\n.;!?]|\.(?=\w)){1,80})"
        r"\s+(?:(?:was|is|has been) )?(?:denied|blocked|refused|rejected)\b"
        r"|\b(?:tool|permission|access) (?:denied|blocked|rejected)\b"
        r"|\b(?:could not|couldn['’]t|cannot|can['’]t|failed to|unable to) "
        r"(?:open|read|access|inspect|list|scan|enter|traverse|enumerate|write)\b"
        r"|\b(?:skipped|did not inspect|did not read|could not enter) (?:the |a |all )?"
        r"(?:nested |sub)?(?:directories|directory|folders?|files?)\b"
        r"|\b(?:no such file or directory|permission denied)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:erişemedim|erişemiyorum|ulaşamadım|okuyamadım|okuyamıyorum|açamadım|açamıyorum|"
        r"inceleyemedim|listeleyemedim|tarayamadım|giremedim|erişimim yok|erişim iznim yok|"
        r"(?:araç|araç çağrısı|araç kullanımı|okuma isteği|erişim isteği|erişim izni|izin|erişim) "
        r"(?:reddedildi|engellendi|verilmedi)|"
        r"alt (?:klasörleri|dizinleri) (?:atladım|tarayamadım|incelemedim))\b",
        re.IGNORECASE,
    ),
)
_INPUT_NOUN = r"files?|subfolders?|subdirector(?:y|ies)|folders?|director(?:y|ies)|documents?"
_NAMED_INPUT = rf"(?<!\w)[\w./-]+\.(?:{_PATH_EXTENSIONS})\b[`'\"’”]?"
_INPUT_REFERENCE = rf"(?:\b(?:{_INPUT_NOUN})\b|{_NAMED_INPUT})"
_INPUT_COPULA = r"(?:(?:was|were|is|are)\s+)?"
_ABSENT_INPUT = re.compile(
    rf"{_INPUT_REFERENCE}\s+{_INPUT_COPULA}"
    r"(?:missing(?=\s*(?:[.:;!?,]|$)|\s+(?:from|and|or|so|because|but|in|on)\b)"
    r"|not found|(?:does|do|did) not exist|(?:doesn|don|didn)['’]t exist"
    r"|(?:isn['’]t|not) (?:present|there|(?:in|part of) (?:the|this) (?:project|folder|directory|workspace|repository)))\b"
    rf"|\bthere (?:is|was) no (?:file |document )?(?:named |called )?[`'\"‘“]?{_NAMED_INPUT}"
    rf"|\bno (?:{_INPUT_NOUN}) (?:named|called)\s+\S"
    rf"|{_NAMED_INPUT}\s+(?:yok|bulunamadı|bulunmuyor|mevcut değil)\b"
    r"|\b(?:dosya|klasör|dizin)(?:sı|si|ı|i)?\s+(?:yok|bulunamadı|bulunmuyor|mevcut değil"
    r"|eksik(?=\s*(?:[.:;!?,]|$)|\s+(?:ve|ama|bu yüzden)\b))\b",
    re.IGNORECASE,
)
_UNAVAILABLE_INPUT = re.compile(
    rf"{_INPUT_REFERENCE}\s+{_INPUT_COPULA}"
    r"(?:unreadable|inaccessible|unavailable|not available|not accessible"
    r"|(?:isn|aren|wasn|weren)['’]t (?:available|accessible))\b"
    r"|\b(?:dosya|klasör|dizin)(?:ya|a|e)?\s+"
    r"(?:okunamadı|erişilemiyor|erişilemedi|kullanılamıyor)\b",
    re.IGNORECASE,
)
_REPORTED_ACCESS = re.compile(
    r"\b(?<!tool )(?<!read )(?:access to (?:[^\n.;!?]|\.(?=\w)){1,80}?\s+(?:(?:was|is|has been)\s+)?denied"
    r"|(?:access|permission) (?:was |is )?denied|(?:erişim|izin) reddedildi)\b",
    re.IGNORECASE,
)
# Access to something other than the material of the task is what the answer reports, not a failed read.
_OWN_MATERIAL = (r"files?|(?:sub)?folders?|(?:sub)?director(?:y|ies)|documents?|projects?|workspaces?|repo(?:sitor(?:y|ies))?|"
                 r"sources?|code(?:base)?|materials?|contents?|tools?|checkouts?|requested|required|needed|specified|it|them|this|these")
_OTHER_RESOURCE_DENIED = re.compile(
    rf"\b(?<!tool )(?<!read )access to (?!(?:(?!\b(?:denied|blocked|refused|rejected)\b)(?:[^\n.;!?]|\.(?=\w))){{0,80}}?(?:\b(?:{_OWN_MATERIAL})\b|[/\\]|\w\.\w))"
    r"[^\n.;!?,]{1,80}?\s+(?:(?:was|is|had been|has been|being)\s+)?(?:denied|blocked|refused|rejected)\b"
    r"|\b(?!(?:dosya|klasör|dizin|proje|belge|kaynak|kod|araç|içer|depo)\w*|bu|ona|buna)\w+(?:[ae]|[ıiuü]na|[ıiuü]ne)"
    r"\s+erişim(?:in|i)?\s+(?:reddedil\w*|engellen\w*|verilmedi\w*)",
    re.IGNORECASE,
)
_EVENT_SOURCE = re.compile(
    r"(?:\b(?:at|by|around|saat)?\s*\d{1,2}[:.]\d{2}\b"  # An agent does not time its own refusal.
    r"|\b(?:logs?|records?|incident report|audit trail) (?:shows?|records?|indicates?|reports?)"
    r"|according to (?:the )?(?:log|records?|report)|(?:günlüğüne|kayıtlarına?|raporuna) göre"
    r"|(?:günlük|kayıtlar?|rapor)\b.{0,100}\b(?:gösteriyor|belirtiyor)"
    r"|(?:job|service|deployment|pipeline|backup|build|(?:ci|build|deploy\w*) step|step)\b.{0,80}"
    r"\b(?:failed|stopped|aborted)\s+(?:after|because|with)\b)",
    re.IGNORECASE,
)
_ACCESS_BEHAVIOR = re.compile(
    r"\b(?:(?:api|service|server|endpoint|handler|route|client)\s+(?:will\s+)?(?:returns?|responds? with)\s+"
    r"(?:http\s+)?[45]\d\d\s+(?:if|when|whenever|because)"
    r"|(?:erişim|izin) reddedildiğinde.{0,60}\b[45]\d\d\s+döndür\w*)\b",
    re.IGNORECASE,
)
_CONDITIONAL_INPUT = re.compile(
    r"^(?:if|unless|when|whenever)\s+(?:[^,;.!?]|\.(?=\w)){1,200}?"
    r"(?:,|(?=\s+(?:then\s+)?(?:state|say|note|report|ask|record)\b))"
    r"|^(?:[^,;.!?]|\.(?=\w)){1,120}?\b"
    r"(?:eksikse|yoksa|bulunamazsa|bulunmuyorsa|erişilemiyorsa|okunamazsa|mevcut değilse"
    r"|(?:eksik|yok|bulunamadı|erişilemedi|mevcut değil) ise)\b",
    re.IGNORECASE,
)
# A subordinate clause describes when something happens. It does not say that it happened.
_DESCRIBED_CASE = re.compile(
    r"(?<=\S)\s+(?:if|when|whenever|unless|in case)\s+(?:[^,;.!?]|\.(?=\w)){1,200}", re.IGNORECASE,
)
_PLAIN_ABSENCE = re.compile(
    rf"\b(?:{_INPUT_NOUN})\s+{_INPUT_COPULA}(?:missing|not found)\b|{_NAMED_INPUT}\s+{_INPUT_COPULA}(?:missing|not found)\b"
    r"|\b(?:dosya|klasör|dizin) (?:eksik|bulunamadı)\b", re.IGNORECASE,
)
_FIRST_PERSON = re.compile(r"\b(?:i|we|my|our|me|us|ben|biz|benim|bizim|bana)\b", re.IGNORECASE)
# Guesses, advice and consequences that an agent adds to a failed read
_FAILURE_TALK = re.compile(
    r"\b(?:may|might|maybe|perhaps|probably|possibly|please|again|retry|try|provide|(?:upload|attach) (?:it|them|the|this|that|your)"
    r"|could not|couldn['’]t|cannot|can['’]t|unable|impossible|not possible|until|once|unless|without (?:it|access|the)"
    r"|no (?:summary|review|analysis|result|findings?|content)|nothing|stop(?:ped|ping)? here|not (?:been )?\w+ed"
    r"|olabilir|muhtemelen|belki|lütfen|yeniden|tekrar|sonra|gerek\w*|nedenle|yüzden|olmadan|mümkün|sağlan\w*|verilirse"
    r"|\w+(?:[ae]madı|[ae]mıyor|[ae]miyor|[ae]medi|[ae]maz|[ae]mez)\w*)\b", re.IGNORECASE,
)
_MENTION_WORDS = frozenset(
    "access denied blocked refused rejected file files folder folders directory missing found exist does were been have "
    "with that this from into what when which review read open explain summarize describe check list find tell show "
    "erişim reddedildi dosya dosyası dosyayı klasör bulunamadı eksik için olan incele özetle açıkla oku".split()
)
# The question has to ask for the file itself. "Is there a bug in main.py?" asks about its contents.
_FILE_SUBJECT = (
    rf"(?:(?:(?:a|an|any|the|this|bir|bu)\s+)?(?:[\w.-]+\s+)?(?:{_INPUT_NOUN}|dosya(?:sı)?|klasör(?:ü)?|dizin(?:i)?)"
    rf"(?:\s+(?:named|called)\s+\S+)?|(?:(?:a|an|any|the)\s+)?[`'\"]?(?:{_NAMED_INPUT}|(?-i:[A-Z]{{4,}})\b)[`'\"]?"
    r"(?:\s+(?:file|folder|dosyası|klasörü))?)"
)
_EXISTENCE_REQUEST = re.compile(
    rf"(?:.*\b)?(?:does\s+{_FILE_SUBJECT}\s+exist|is\s+there\s+{_FILE_SUBJECT}"
    rf"|(?:if|whether)\s+{_FILE_SUBJECT}\s+exists?)(?:\s+(?:in|at|here)\b[^?.!]*)?\s*[?.!]*"
    rf"|(?:.*\s)?{_FILE_SUBJECT}\s+(?:var m[ıi]|mevcut mu)\s*[?.!]*",
    re.IGNORECASE,
)
_MISSING_REQUEST = re.compile(r"\b(?:missing|absent|eksik\w*)\b", re.IGNORECASE)
_INPUT_OPERATION = re.compile(
    r"\b(?:read|open|inspect|summari[sz]e|quote|list|analy[sz]e|review|extract|translate|compare|"
    r"oku(?:yun)?|aç(?:ın)?|incele(?:yin)?|özetle(?:yin)?|listele(?:yin)?|çevir(?:in)?|"
    r"karşılaştır(?:ın)?)\b",
    re.IGNORECASE,
)
_INPUT_TARGET = re.compile(rf"\b(?:{_INPUT_NOUN}|dosya\w*|klasör\w*|dizin\w*)\b", re.IGNORECASE)
_INPUT_INABILITY = re.compile(
    r"\b(?:(?:not (?:able to|been able to)|(?:wasn|weren)['’]t able to|"
    r"can't|cannot|could not|couldn['’]t|unable to|failed to)\s+"
    r"(?:open|read|access|inspect|summari[sz]e|quote|list|analy[sz]e|review|extract|translate|compare|find)"
    r"|(?:do not|don['’]t) have (?:permission|access) to"
    r"|(?:there is|there['’]s) nothing to (?:read|summari[sz]e|quote|review|analy[sz]e|translate)"
    r"|(?:aç|oku|ulaş|eriş|incele|özetle|listele|bul|çevir|çıkar)(?:a|e)?(?:madım|medim|mıyorum|miyorum|yamıyorum|yemiyorum)"
    r")\b",
    re.IGNORECASE,
)
_ACCESS_VERB = re.compile(
    r"\b(?:open|read|access|inspect|list|find|permission|nothing to)\b"
    r"|(?:aç|oku|ulaş|eriş|incele|listele|bul)(?:a|e)?(?:madım|medim|mıyorum|miyorum|yamıyorum|yemiyorum)",
    re.IGNORECASE,
)
_OPTIONAL_INPUT = re.compile(
    r"\b(?:optional(?:ly)?|if (?:available|present|it exists)|isteğe bağlı|varsa|mevcutsa)\b", re.IGNORECASE,
)
_INPUT_GUIDANCE = re.compile(
    r"^(?:(?:please\s+)?(?:provide|attach|upload|share|paste|send|try|check)\b"
    r"|(?:lütfen\s+)?(?:dosya\w*|içeriğ\w*).{0,100}\b(?:ekle\w*|paylaş\w*|gönder\w*))",
    re.IGNORECASE,
)
REQUIRED_INPUT_REASON = "The agent could not use the requested input. Please provide it or check its path and access."
UNVERIFIED_INPUT_REASON = (
    "The answer reports an unavailable input and completion is unverified. "
    "Review the answer and provide the required input if needed."
)
TRUNCATED_ANSWER_REASON = "The agent returned a truncated answer."
ACCESS_DENIAL_REASON = (
    "The agent could not access the requested material or a tool was denied. "
    "Check access or provide the material directly."
)

_EN_INVENTORY_VERB_RE = re.compile(
    r"\b(?:list|enumerate|inventory|output|return|show|print|give|provide|report)\b",
    re.IGNORECASE,
)
_EN_EXHAUSTIVE_QUANT_RE = re.compile(
    r"\b(?:all|every|exhaustive|complete|full|entire)\b",
    re.IGNORECASE,
)
_EN_FILE_TARGET_RE = re.compile(
    r"\b(?:files?|file\s*paths?|relative\s+paths?|file\s+inventory|inventory\s+of\s+(?:all\s+)?files?)\b",
    re.IGNORECASE,
)
_EN_FILTER_QUALIFIER_RE = re.compile(
    r"\b(?:matching|containing|that\s+(?:contain|import|mention|have|use|reference)|"
    r"with\s+(?:todo|fixme|errors?|bugs?|issues?)|only\s+\*?\.[a-z0-9]+|"
    r"modified|changed|unused|todos?|bugs?|errors?|issues?|functions?|classes?|imports?)\b",
    re.IGNORECASE,
)
_TR_INVENTORY_VERB_RE = re.compile(
    r"\b(?:listele\w*|sırala\w*|döküm\w*|envanter\w*|ver\w*|göster\w*|yazdır\w*|çıkar\w*)\b",
    re.IGNORECASE,
)
_TR_EXHAUSTIVE_QUANT_RE = re.compile(
    r"\b(?:tüm|bütün|her|eksiksiz|tam)\b",
    re.IGNORECASE,
)
_TR_FILE_TARGET_RE = re.compile(
    r"\b(?:dosya\w*|dosya\s+yol\w*|göreli\s+yol\w*)\b",
    re.IGNORECASE,
)
_TR_FILTER_QUALIFIER_RE = re.compile(
    r"\b(?:içeren|yalnızca|sadece|değişen|hatalı|kullanılmayan)\b",
    re.IGNORECASE,
)
_COUNT_REQUEST = re.compile(
    r"\b(?:how many (?:\w+ ){0,3}files|count (?:the |all |these )*files|(?:total )?number of files|"
    r"file count|kaç (?:tane )?dosya|dosya sayısı\w*|dosyaları say|dosyaların sayısı\w*)\b",
    re.IGNORECASE,
)
_COUNT_LINE = re.compile(
    r"(?:(?:bu )?(?:klasörde|dizinde|projede)\s+)?"
    r"(?:(?:there (?:are|is)|i found|found|total(?: of)?|toplam|(?:total )?file count|"
    r"(?:this|the) (?:folder|directory|project) (?:has|contains)|"
    r"(?:total )?(?:number of )?files|dosya sayısı|dosyalar)\s*[:=]?\s*)?"
    r"([0-9]{1,12})(?:\s+(?:files?|(?:tane )?dosya)(?:\s+(?:in total|found|var|bulundu|mevcut|"
    r"bulunuyor|in (?:this|the) (?:folder|directory|project)))?)?",
    re.IGNORECASE,
)
_NO_FILES = re.compile(r"(?:no files(?: found)?|(?:hiç )?dosya (?:yok|bulunamadı))", re.IGNORECASE)
_FOLDER_ACKNOWLEDGMENT = re.compile(
    r"[\W_]*(?:ok(?:ay)?|(?:all\s+)?done|(?:task\s+|review\s+)?(?:complete(?:d)?|finished)|"
    r"acknowledged|understood|got\s+it|reviewed|checked|"
    r"tamam(?:dır|ladım|landı)?|(?:işlem|görev|inceleme)\s+tamamlandı|bitti|yapıldı|yaptım|"
    r"anladım|anlaşıldı|inceledim|incelendi)[\W_]*",
    re.IGNORECASE,
)
_COVERAGE = re.compile(
    r"(?:(?:i (?:have )?)?(?:listed|reviewed|read|inspected|checked|included) (?:all|every) (?:\d+ )?files?|"
    r"all (?:\d+ )?files (?:were |have been )?(?:listed|reviewed|read|included|checked)|"
    r"(?:full|complete|exhaustive) (?:file (?:list|inventory)|list of files)|"
    r"(?:tüm|bütün) (?:\d+ )?dosyalar[ıi]? (?:inceledim|okudum|listeledim|incelendi|listelendi)|"
    r"(?:tam|eksiksiz) dosya (?:listesi|envanteri))\b",
    re.IGNORECASE,
)
_BULLET_PREFIX_RE = re.compile(r"^\s*(?:[-*+•]|\d+[.)])\s*")
_INLINE_PATH_RE = re.compile(r"`[^`]+`|[^\s,`]+(?:/[^\s,`]+|\.\w+)")


@dataclass(frozen=True)
class ResultValidationReport:
    passed: bool
    category: str
    reason: str | None
    checks: tuple[dict[str, Any], ...]
    expected_paths: tuple[str, ...] = ()
    observed_paths: tuple[str, ...] = ()
    missing_paths: tuple[str, ...] = ()
    requested_inventory_checked: bool = False

    @property
    def answered(self) -> bool:
        return self.category != "empty"

    @property
    def verified(self) -> bool:
        """A usable answer alone does not establish that its contents are correct."""
        return self.passed and bool(self.checks) and all(item["passed"] is True for item in self.checks)


def eligible_relative_paths(project_dir: Path) -> tuple[str, ...]:
    """Return sorted POSIX relative paths of regular non-hidden files under project_dir."""
    root = Path(project_dir)
    if not stat.S_ISDIR(root.lstat().st_mode):
        raise NotADirectoryError(root)
    # Propagate scan and stat errors so a partial tree cannot verify an exhaustive answer.
    found: list[str] = []
    pending = [root]
    while pending:
        with os.scandir(pending.pop()) as entries:
            for entry in entries:
                if entry.name.startswith("."):
                    continue
                mode = entry.stat(follow_symlinks=False).st_mode
                if stat.S_ISDIR(mode):
                    pending.append(Path(entry.path))
                elif stat.S_ISREG(mode):
                    found.append(Path(entry.path).relative_to(root).as_posix())
    found.sort()
    return tuple(found)


def is_exhaustive_file_inventory_request(request_text: str) -> bool:
    """Return True when the prompt explicitly asks for an exhaustive inventory of all files."""
    if not isinstance(request_text, str) or not request_text.strip():
        return False
    text = request_text.strip()
    en_match = (
        bool(_EN_INVENTORY_VERB_RE.search(text))
        and bool(_EN_EXHAUSTIVE_QUANT_RE.search(text))
        and bool(_EN_FILE_TARGET_RE.search(text))
        and not bool(_EN_FILTER_QUALIFIER_RE.search(text))
    )
    tr_match = (
        bool(_TR_INVENTORY_VERB_RE.search(text))
        and bool(_TR_EXHAUSTIVE_QUANT_RE.search(text))
        and bool(_TR_FILE_TARGET_RE.search(text))
        and not bool(_TR_FILTER_QUALIFIER_RE.search(text))
    )
    return en_match or tr_match


def is_empty_answer(output: str) -> bool:
    """Return True when an answer is empty, whitespace-only, or an empty container placeholder."""
    if not isinstance(output, str):
        return True
    stripped = output.strip()
    if not stripped or stripped in {"[]", "{}", "null", '""', "''"}:
        return True
    if re.fullmatch(r'```(?:json|text)?\s*(?:(?:\[\s*\]|\{\s*\}|null|"")\s*)?```', stripped, re.I):
        return True
    return not any(ch.isalnum() for ch in stripped)


def is_truncated_answer(output: str, *, joined: str | None = None, exhaustive: bool = False) -> bool:
    """Return True when an answer carries Oksoko or model truncation indicators."""
    if not isinstance(output, str):
        return False
    suffix = OUTPUT_TRUNCATION_MARKER.strip()
    if joined and (record := joined.lstrip()).startswith(answer := output.strip()):
        rest = record.removeprefix(answer)
        stored = _STORED_CUT_RE.search(rest)
        if stored is None and rest.strip() == suffix:
            return True
        if stored and OUTPUT_TRUNCATION_MARKER.startswith(rest[:stored.start()]) and (
            stored.start() + int(stored[1]) in (len(OUTPUT_TRUNCATION_MARKER), len(OUTPUT_TRUNCATION_MARKER.rstrip()))
        ):
            return True
    marker = _STORED_CUT_RE.search(output)
    if marker is not None and marker.start() <= MAX_PERSISTED_TEXT_CHARS:
        return True

    def citation(match: re.Match[str]) -> str:
        before = output[max(0, match.start() - 100):match.start()]
        after = output[match.end():match.end() + 100]
        if _CITATION_BEFORE.search(before) or _CITATION_AFTER.match(after):
            return ""
        return match[0]

    visible = output if _OMISSION.search(output) else _QUOTED_MARKER.sub(citation, output)
    if suffix in visible or _EXPLICIT_TRUNCATION_RE.search(visible):
        return True
    if len(re.findall(r"(?m)^```", output)) % 2 == 1:
        return True
    if exhaustive and _EXHAUSTIVE_ELLIPSIS_RE.search(output.rstrip()):
        return True
    return False


_QUOTE_CLOSE = {'"': '"', "`": "`", "'": "'", "“": "”", "‘": "’"}


def _iter_clause_spans(text: str) -> list[tuple[int, int]]:
    """Split text into bounded clause spans without splitting inside quotes."""
    spans: list[tuple[int, int]] = []
    start = 0
    quote_close: str | None = None
    length = len(text)
    i = 0
    while i < length:
        ch = text[i]
        if ch in "\r\n":
            if i > start:
                spans.append((start, i))
            quote_close = None
            i += 1
            start = i
            continue
        if quote_close is not None:
            if quote_close in {'"', "'"} and ch == "\\" and i + 1 < length and text[i + 1] in {"\\", quote_close}:
                i += 2
                continue
            if ch == quote_close and (ch not in {"'", "’"} or i + 1 == length or not text[i + 1].isalnum()):
                quote_close = None
            i += 1
            continue
        if ch in _QUOTE_CLOSE and (ch not in {"'", "’"} or i == 0 or not text[i - 1].isalnum()):
            quote_close = _QUOTE_CLOSE[ch]
            i += 1
            continue
        if ch in "|;":
            spans.append((start, i + 1))
            i += 1
            start = i
            continue
        if ch in ".!?" and (i + 1 == length or text[i + 1].isspace()):
            spans.append((start, i + 1))
            i += 1
            start = i
            continue
        if ch == "," and _CLAUSE_CONJUNCTION_RE.match(text, i + 1):
            spans.append((start, i + 1))
            i += 1
            start = i
            continue
        i += 1
    if start < length:
        spans.append((start, length))
    return spans


def _clause_subject_offset(clause: str) -> int:
    """Return the index where the anchored subject begins within a bounded clause."""
    pos = _CLAUSE_LEAD_RE.match(clause).end()
    prior = _EN_PRIOR_PREFIX_RE.match(clause, pos) or _TR_PRIOR_PREFIX_RE.match(clause, pos)
    if prior is not None:
        pos = prior.end()
    return pos


def _unescape_quoted_inner(quoted: str) -> str:
    """Return the inner text of a quoted span with outer-delimiter escapes resolved."""
    if len(quoted) < 2:
        return quoted
    inner = quoted[1:-1]
    if quoted[0] == '"':
        return inner.replace('\\"', '"').replace("\\\\", "\\")
    if quoted[0] == "'":
        return inner.replace("\\'", "'").replace("\\\\", "\\")
    return inner


def _has_quoted_path_denial(quoted: str) -> bool:
    """Return True when a quoted denial carries any path token regardless of delimiter."""
    inner = _unescape_quoted_inner(quoted)
    if not _DENIAL_PATH_TOKEN_RE.search(inner):
        return False
    return bool(
        _FAILED_READ_CONTEXT.search(inner)
        or any(pattern.search(inner) for pattern in _DENIAL_PATTERNS)
    )


def _neutralize_denial_clause(clause: str) -> str:
    """Replace only validated source-code error descriptions within a single bounded clause."""
    unquoted_clause = _QUOTED_TEXT.sub(" ", clause)
    if _FAILED_READ_CONTEXT.search(unquoted_clause):
        return clause
    has_positive_context = bool(_POSITIVE_SOURCE_CONTEXT.search(clause))
    subject_offset = _clause_subject_offset(clause)

    def citation(match: re.Match[str]) -> str:
        quoted = match[0]
        if _has_quoted_path_denial(quoted):
            return quoted
        before = clause[:match.start()]
        after = clause[match.end():]
        if _FAILED_READ_CONTEXT.search(quoted):
            if (
                _EXPLICIT_ERROR_STRING_DEFINITION_BEFORE.search(before)
                or _EXPLICIT_ERROR_STRING_DEFINITION_AFTER.match(after)
            ):
                return " "
            return quoted
        if _DENIAL_DESCRIPTION_BEFORE.search(before) or _DENIAL_DESCRIPTION_AFTER.match(after):
            return " "
        anchored_before = before[subject_offset:] if match.start() >= subject_offset else ""
        if anchored_before:
            verb_match = _ANCHORED_SOURCE_VERB_BEFORE.match(anchored_before)
            if verb_match and (has_positive_context or verb_match.group("loc")):
                return " "
            if _TR_OUTPUT_VERB_AFTER.match(after):
                subj_match = _ANCHORED_TR_SUBJECT_BEFORE.match(anchored_before)
                if subj_match and (has_positive_context or subj_match.group("loc")):
                    return " "
        return quoted

    result = _QUOTED_TEXT.sub(citation, clause)
    result = _UNAMBIGUOUS_ERROR_DESCRIPTION.sub(" ", result)
    res_offset = _clause_subject_offset(result)
    amb_match = _AMBIGUOUS_ERROR_DESCRIPTION.match(result, res_offset)
    if amb_match and (has_positive_context or amb_match.group("loc")):
        result = result[:amb_match.start()] + " " + result[amb_match.end():]
    return result


def _denial_clause(clause: str, *, keep_resources: bool = False) -> str:
    """Remove conditions and reported events. Other resources can be kept to judge them with the whole answer."""
    visible = _neutralize_denial_clause(clause)
    lead = _CLAUSE_LEAD_RE.match(visible).end()
    condition = _CONDITIONAL_INPUT.match(visible[lead:])
    if condition and not _INPUT_INABILITY.search(visible[lead:lead + condition.end()]):
        end = lead + condition.end()
        head = _UNAVAILABLE_INPUT.sub(" ", _ABSENT_INPUT.sub(" ", visible[:end]))
        visible = head + visible[end:]
    first_person = _FIRST_PERSON.search(visible)
    if not first_person and not keep_resources:
        visible = _OTHER_RESOURCE_DENIED.sub(" ", visible)
    if (
        (_EVENT_SOURCE.search(visible) or _ACCESS_BEHAVIOR.search(visible))
        and not _FAILED_READ_CONTEXT.search(visible)
        and not first_person
    ):
        visible = _REPORTED_ACCESS.sub(" ", visible)
    return visible


def _stems(text: str) -> set[str]:
    words = (word.rsplit(".", 1)[0] for word in re.findall(r"[\w.-]+", text.casefold()))
    return {word[:5] for word in words if len(word) >= 4 and word not in _MENTION_WORDS}


def _proper_file_name(clause: str, match: re.Match[str]) -> str | None:
    """Return the name of an absent file. "The attached file" and "Project files" name none."""
    if path := _DENIAL_PATH_TOKEN_RE.search(match[0]):
        return path[0]
    before = clause[:match.start()].split()
    word = before[-1].strip("`'\"“”‘’*") if before else ""
    return word if re.fullmatch(r"[A-Z][A-Z0-9_-]{2,}|[\w-]+[._][\w.-]+", word) else None


def _work_words(clause: str, mention: str = "") -> int:
    """Count the words about the material. Talk about the failed access itself does not count."""
    rest = clause.replace(mention, " ") if mention else clause
    if _FIRST_PERSON.search(rest) or _INPUT_GUIDANCE.match(rest.strip()) or _FAILURE_TALK.search(rest):
        return 0
    return len([word for word in re.findall(r"[^\W\d_][\w.'’-]*", rest) if word.casefold() not in ("the", "a", "an", "no")])


def _is_structured_review(output: str) -> bool:
    """A reviewer describes the answer of another agent. Its JSON verdict is parsed and checked by the caller."""
    try:
        payload = json.loads(re.sub(r"\A\s*```(?:json)?\s*|\s*```\s*\Z", "", output), object_pairs_hook=_unique_keys)
    except (ValueError, RecursionError):
        return False
    checks = payload.get("checks") if isinstance(payload, dict) else None
    return isinstance(checks, list) and bool(checks) and all(
        isinstance(check, dict) and type(check.get("passed")) is bool for check in checks
    )


def _plan_instructions(output: str) -> str | None:
    """Return the instructions of a JSON work plan, one per line, so each is read as its own statement."""
    if not output.lstrip().startswith("{"):
        return None
    try:
        payload = json.loads(output, object_pairs_hook=_unique_keys)
    except (ValueError, RecursionError):
        return None
    steps = payload.get("steps")
    if set(payload) != {"steps"} or not isinstance(steps, list):
        return None
    texts = [step.get("instruction") if isinstance(step, dict) else step for step in steps]
    return "\n".join(texts) if all(isinstance(text, str) for text in texts) else None


def answer_access_problem(
    request_text: str, output: str, *, tool_denied: bool = False, review: bool = False,
) -> tuple[str, str] | None:
    """Identify a failed or unverified operation on requested material."""
    if tool_denied:
        return "denial", ACCESS_DENIAL_REASON
    if not isinstance(output, str) or not output.strip():
        return None
    if review and _is_structured_review(output):
        return None
    output = _plan_instructions(output) or output
    if _FILESYSTEM_DIAGNOSTIC_RE.search(output):
        return "denial", ACCESS_DENIAL_REASON

    request = request_text.strip()
    targets = {match[0].casefold() for match in _DENIAL_PATH_TOKEN_RE.finditer(request)}
    existence_only = bool(_EXISTENCE_REQUEST.fullmatch(request)) and not _INPUT_OPERATION.search(request)
    needs_input = bool(_INPUT_OPERATION.search(request) and (targets or _INPUT_TARGET.search(request)))
    optional = set()
    if len(targets) > 1:
        for start, end in _iter_clause_spans(request):
            for clause in re.split(r"\b(?:and|then|ve|ardından)\b", request[start:end], flags=re.I):
                if _OPTIONAL_INPUT.search(clause):
                    paths = {match[0].casefold() for match in _DENIAL_PATH_TOKEN_RE.finditer(clause)}
                    if len(paths) == 1:
                        optional.update(paths)
    limitations = []
    remarks = 0  # Something that could not be done with material that was read, such as a comparison
    evidence = []
    # A missing file or denied resource can be a finding of the answer. It is accepted only as a part of a larger
    # statement about something that the request did not name. A refusal that stands alone is at most unclear,
    # whatever text follows it, because that text can be a guess, an apology or general knowledge.
    findings = unclear = worked = 0
    for start, end in _iter_clause_spans(output):
        clause = _denial_clause(output[start:end])
        told = _denial_clause(output[start:end], keep_resources=True)
        mention = _OTHER_RESOURCE_DENIED.search(told) if told != clause else None
        described = _DESCRIBED_CASE.sub(" ", clause)
        absent = _ABSENT_INPUT.search(described)
        if mention and not re.search(r"(?:diğinde|irse|ince)\Z", mention[0], re.I):
            words = _work_words(told, mention[0])
            findings += 1
            unclear += words < 2 or bool(_stems(mention[0]) & _stems(request))
            worked += words
        elif absent and (name := _proper_file_name(described, absent)) and name.casefold() not in targets:
            words = _work_words(described.replace(name, " "), absent[0].replace(name, "").strip())
            findings += 1
            if not _MISSING_REQUEST.search(request):
                standalone = words < 2 and bool(_PLAIN_ABSENCE.search(described)) and not name.isupper()
                unclear += standalone or bool(_stems(name) & _stems(request))
                worked += words
            else:
                worked += 6
            absent = None
        elif not absent:
            worked += _work_words(clause)
        unavailable = _UNAVAILABLE_INPUT.search(clause)
        denial = any(pattern.search(clause) for pattern in _DENIAL_PATTERNS)
        inability = needs_input and _INPUT_INABILITY.search(clause)
        if denial and not inability:
            return "denial", ACCESS_DENIAL_REASON
        if unavailable or inability or (absent and not existence_only):
            paths = {match[0].casefold() for match in _DENIAL_PATH_TOKEN_RE.finditer(clause)}
            refers_to_optional = paths <= optional if paths else len(optional) == 1 and _OPTIONAL_INPUT.search(clause)
            if inability and not (unavailable or absent or denial) and not _ACCESS_VERB.search(inability[0]):
                remarks += 1
            else:
                limitations.append(bool(refers_to_optional))
        else:
            plain = clause.strip()
            if len(plain.split()) >= 4 and not _INPUT_GUIDANCE.match(plain):
                evidence.append(plain)

    if not limitations:
        if findings and not existence_only and (unclear or worked < 4):
            if worked >= 4:
                return "unverified_input", UNVERIFIED_INPUT_REASON
            return ("required_input", REQUIRED_INPUT_REASON) if needs_input else ("denial", ACCESS_DENIAL_REASON)
        if remarks and sum(len(clause.split()) for clause in evidence) < 12:
            return "required_input", REQUIRED_INPUT_REASON
        return None
    if not needs_input:
        return "denial", ACCESS_DENIAL_REASON
    if all(limitations) and (
        any(target in " ".join(evidence).casefold() for target in targets - optional)
        or sum(len(clause.split()) for clause in evidence) >= 12
    ):
        return None
    if evidence:
        return "unverified_input", UNVERIFIED_INPUT_REASON
    return "required_input", REQUIRED_INPUT_REASON


def is_denial_answer(output: str, *, request_text: str = "") -> bool:
    """Return True for refusal or a failure to use material required by the request."""
    return answer_access_problem(request_text, output) is not None


def _normalize_candidate_path(raw: str) -> str | None:
    token = raw.strip().strip("`\"'<>()[]{}")
    token = token.rstrip(",;:")
    if not token:
        return None
    token = token.replace("\\", "/")
    while "//" in token:
        token = token.replace("//", "/")
    while token.startswith("./"):
        token = token[2:]
    if token.startswith("/project/"):
        token = token[len("/project/"):]
    elif token.startswith("project/"):
        token = token[len("project/"):]
    if not token or token.startswith("/") or token in {".", ".."} or "/../" in f"/{token}/":
        return None
    return token


@dataclass
class _Inventory:
    paths: list[str] = field(default_factory=list)
    counts: list[int] = field(default_factory=list)
    valid: bool = True


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate inventory key")
    return result


def extract_reported_paths(output: str) -> set[str]:
    """Extract normalized relative file path candidates from plain text, Markdown, or JSON output."""
    return set(_reported_inventory(output).paths)


def _reported_inventory(output: str) -> _Inventory:
    if not isinstance(output, str) or not output.strip():
        return _Inventory(valid=False)
    inventory = _Inventory()

    def add(raw: str) -> None:
        normalized = _normalize_candidate_path(raw)
        if normalized:
            inventory.paths.append(normalized)
        else:
            inventory.valid = False

    # Support JSON arrays or objects listing file paths.
    stripped = output.strip()
    fence = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", stripped, re.DOTALL)
    json_candidate = fence.group(1).strip() if fence else stripped
    if json_candidate.startswith(("[", "{")):
        try:
            parsed = json.loads(json_candidate, object_pairs_hook=_unique_keys)
        except (ValueError, RecursionError):
            parsed = None
        if isinstance(parsed, (list, dict)):
            if isinstance(parsed, dict):
                for count_key in ("count", "file_count", "total"):
                    if count_key in parsed:
                        count = parsed.pop(count_key)
                        if type(count) is not int or count < 0:
                            return _Inventory(valid=False)
                        inventory.counts.append(count)
                if not parsed and inventory.counts:
                    return inventory
                if len(parsed) != 1:
                    return _Inventory(valid=False)
                key, items = next(iter(parsed.items()))
                if key not in ("files", "paths", "relative_paths", "inventory") or not isinstance(items, list):
                    return _Inventory(valid=False)
            else:
                items = parsed
            for item in items:
                if isinstance(item, str):
                    add(item)
                elif isinstance(item, dict):
                    keys = item.keys() & {"path", "file", "relative_path"}
                    if len(keys) != 1 or item.keys() - keys - {"size", "size_bytes"}:
                        return _Inventory(valid=False)
                    if any(type(item[k]) is not int or item[k] < 0 for k in item.keys() - keys):
                        return _Inventory(valid=False)
                    path = item[next(iter(keys))]
                    if not isinstance(path, str):
                        return _Inventory(valid=False)
                    add(path)
                else:
                    return _Inventory(valid=False)
            return inventory
        return _Inventory(valid=False)

    # Only a positive inventory section can supply entries. An ambiguous
    # heading cannot silently turn an exclusions list into evidence.
    lines = output.splitlines()
    for line in lines:
        heading = line.strip().strip("#*: ").casefold()
        label = heading.rstrip(".: ")
        if _NO_FILES.fullmatch(label):
            inventory.counts.append(0)
            continue
        if (count := _COUNT_LINE.fullmatch(label)) and (not label.isdecimal() or len(lines) == 1):
            inventory.counts.append(int(count[1]))
            continue
        if _COVERAGE.fullmatch(label):
            if number := re.search(r"\b[0-9]{1,12}\b", label):
                inventory.counts.append(int(number[0]))
            continue
        if heading in {"included files", "files", "inventory", "file inventory", "dosyalar", "dosya listesi"}:
            continue
        if line.lstrip().startswith(("#", "**")) or line.rstrip().endswith(":"):
            inventory.valid = False
            break
        body, bullet = _BULLET_PREFIX_RE.subn("", line)
        cleaned = body.strip()
        if not cleaned or cleaned.startswith("```"):
            continue
        if re.fullmatch(r"`[^`]+`", cleaned):
            add(cleaned)
            continue
        # Only split a compact list when every field looks like a path. Never
        # search prose or the description of an entry for individual mentions.
        fields = re.split(r"[\s,]+", cleaned.rstrip(","))
        if len(fields) > 1 and all(_INLINE_PATH_RE.fullmatch(field) for field in fields):
            for field in fields:
                add(field)
            continue
        # Free-form annotations are not evidence of inclusion. Only accept a
        # size or an explicit file type, leaving quoted filenames intact.
        head = re.sub(
            r"\s+(?:\(\d+\s+(?:bytes?|[KMGT]i?B)\)|[-–—:]\s+(?:notes|text|image|source|document|binary))$",
            "", cleaned, flags=re.IGNORECASE,
        )
        if "`" not in head or (bullet and re.fullmatch(r"`[^`]+`", head)):
            add(head)
        else:
            inventory.valid = False

    return inventory


def validate_work_result(
    request_text: str,
    output: str,
    *,
    project_dir: Path | None = None,
    joined: str | None = None,
    has_folder: bool = False,
    tool_denied: bool = False,
    output_truncated: bool = False,
) -> ResultValidationReport:
    """Validate a workflow result deterministically without running commands or comparing patches."""
    def empty_result(reason: str) -> ResultValidationReport:
        return ResultValidationReport(
            passed=False,
            category="empty",
            reason=reason,
            checks=({"label": "Sonuç doğrulaması", "passed": False, "detail": reason},),
        )

    if is_empty_answer(output):
        return empty_result("The agent returned an empty answer.")
    request_text = request_text if isinstance(request_text, str) else ""
    folder_context = has_folder or project_dir is not None
    filtered = _EN_FILTER_QUALIFIER_RE.search(request_text) or _TR_FILTER_QUALIFIER_RE.search(request_text)
    count_requested = not filtered and bool(_COUNT_REQUEST.search(request_text))
    exhaustive = is_exhaustive_file_inventory_request(request_text)
    # An unsolicited count can be checked without establishing that the requested work was done.
    requested = count_requested or exhaustive
    if count_requested and not re.search(r"\b(?:list|enumerate|inventory|paths?|listele\w*|envanter\w*|yolları)\b",
                                         request_text, re.I):
        exhaustive = False
    if not filtered:
        exhaustive |= any(_COVERAGE.match(line.strip("#*: .")) for line in output.splitlines())
        if not exhaustive and folder_context and re.search(r"\b(?:files?|dosya)\b", output, re.I):
            count_requested |= bool(_COUNT_LINE.fullmatch(output.strip("#*: .\n\t")))
    if output_truncated or is_truncated_answer(output, joined=joined, exhaustive=exhaustive):
        reason = TRUNCATED_ANSWER_REASON
        return ResultValidationReport(
            passed=False,
            category="truncated",
            reason=reason,
            checks=({"label": "Sonuç doğrulaması", "passed": False, "detail": reason},),
        )
    if problem := answer_access_problem(request_text, output, tool_denied=tool_denied):
        category, reason = problem
        return ResultValidationReport(
            passed=False,
            category=category,
            reason=reason,
            checks=({"label": "Sonuç doğrulaması", "passed": False, "detail": reason},),
        )
    # Saved reviews can outlive their snapshot. Only inventory and count
    # assertions need the original path set to establish correctness.
    if exhaustive or count_requested:
        try:
            expected = eligible_relative_paths(Path(project_dir)) if project_dir is not None else None
        except (OSError, ValueError):
            expected = None
        if expected is None:
            reason = "Cannot verify the result without a readable, complete project snapshot."
            return ResultValidationReport(
                passed=False,
                category="incomplete_inventory",
                reason=reason,
                checks=({"label": "Eksiksiz dosya envanteri", "passed": False, "detail": reason},),
            )
        inventory = _reported_inventory(output)
        observed = set(inventory.paths)
        if not exhaustive:
            passed = (inventory.valid and bool(inventory.counts) and set(inventory.counts) == {len(expected)}
                      and (not observed or (observed == set(expected) and len(inventory.paths) == len(expected))))
            detail = (f"Verified the count of {len(expected)} eligible files." if passed else
                      f"The answer must report the exact count of {len(expected)} eligible files.")
            return ResultValidationReport(
                passed, "ok" if passed else "incorrect_count", None if passed else detail,
                ({"label": "File count", "passed": passed, "detail": detail},),
                expected_paths=expected, observed_paths=tuple(sorted(observed)),
                requested_inventory_checked=requested,
            )
        missing = tuple(path for path in expected if path not in observed)
        matched_count = len(expected) - len(missing)
        wrong_count = any(value != len(expected) for value in inventory.counts)
        if (missing or not inventory.valid or observed.difference(expected) or wrong_count
                or len(inventory.paths) != len(expected) or (count_requested and not inventory.counts)
                or (not expected and not inventory.counts and not output.strip().startswith(("{", "[")))):
            preview = ", ".join(missing[:5])
            extra = f" (+{len(missing) - 5} more)" if len(missing) > 5 else ""
            if not missing:
                preview = "none; incorrect count, duplicate or unexpected entries, or ambiguous prose"
            reason = (
                f"Exhaustive file inventory incomplete: {matched_count}/{len(expected)} "
                f"eligible relative paths reported (missing: {preview}{extra})."
            )
            return ResultValidationReport(
                passed=False,
                category="incomplete_inventory",
                reason=reason,
                checks=({"label": "Eksiksiz dosya envanteri", "passed": False, "detail": reason},),
                expected_paths=expected,
                observed_paths=tuple(sorted(observed)),
                missing_paths=missing,
                requested_inventory_checked=requested,
            )
        detail = f"Verified all {len(expected)}/{len(expected)} eligible relative paths."
        return ResultValidationReport(
            passed=True,
            category="ok",
            reason=None,
            checks=({"label": "Eksiksiz dosya envanteri", "passed": True, "detail": detail},),
            expected_paths=expected,
            observed_paths=tuple(sorted(observed)),
            missing_paths=(),
            requested_inventory_checked=requested,
        )
    # Check only ordinary folder answers here. An inventory can contain a file named "Done".
    if folder_context and _FOLDER_ACKNOWLEDGMENT.fullmatch(output):
        return empty_result("The agent acknowledged the request without providing a folder result.")
    return ResultValidationReport(
        passed=True,
        category="ok",
        reason=None,
        checks=(),
    )


@dataclass(frozen=True)
class VerificationReport:
    passed: bool
    checks: dict[str, bool]
    manifest_sha256: str | None
    checked_at: str


def check_delivery_acceptance(
    manifest: dict[str, Any], digest: str, *, expected_manifest_sha256: str | None,
    recorded_manifest_sha256: str | None = None,
    expected_touched_paths: Collection[str] = (), test_verdict: bool | None = None,
    require_non_empty: bool = True,
    approved_excluded_paths: Collection[str] = (),
) -> VerificationReport:
    """Check acceptance for a manifest and patch already integrity-checked by Git utilities."""
    checks = {
        "manifest_integrity": True,
        "manifest_digest": (
            isinstance(expected_manifest_sha256, str)
            and re.fullmatch(r"[0-9a-f]{64}", expected_manifest_sha256) is not None
            and digest == expected_manifest_sha256
        ),
        "no_excluded_files": not (manifest.get("skipped_sensitive_files") or manifest.get("ignored_files")),
    }
    if approved_excluded_paths:
        # The combined artifact retains omissions for review. A confirmed selection
        # can proceed while those other paths stay outside the published artifact.
        paths = {entry["path"] for entry in manifest["files"]}
        omitted = set(manifest.get("skipped_sensitive_files", ())) | set(manifest.get("ignored_files", ()))
        checks["no_excluded_files"] = paths.isdisjoint(omitted)
        checks["included_paths"] = paths.issuperset(approved_excluded_paths)
    if require_non_empty:
        checks["non_empty_diff"] = bool(manifest["files"]) and manifest["patch_sha256"] != _EMPTY_PATCH_SHA256
    if recorded_manifest_sha256 is not None:
        checks["recorded_manifest_digest"] = digest == recorded_manifest_sha256
    if expected_touched_paths:
        paths = {entry["path"] for entry in manifest["files"]}
        checks["expected_touched_paths"] = paths.issuperset(expected_touched_paths)
    if test_verdict is not None:
        checks["test_verdict"] = test_verdict is True
    return VerificationReport(all(checks.values()), checks, digest, utc_now_iso())


def verify_deliverable(
    deliverable_dir: Path, *, expected_manifest_sha256: str, expected_touched_paths: Collection[str] = (),
    test_verdict: bool | None = None,
) -> VerificationReport:
    """Verify a captured delivery against a trusted digest and optional acceptance evidence.

    Expected paths are Git checkout-relative. The caller may supply a verdict from
    explicitly run tests for this digest. This helper executes no commands.
    """
    try:
        manifest, digest = verify_deliverable_with_digest(Path(deliverable_dir), snapshot=DeliverySnapshot())
    except (GitError, OSError, ValueError):
        return VerificationReport(False, {"manifest_integrity": False}, None, utc_now_iso())
    return check_delivery_acceptance(
        manifest, digest, expected_manifest_sha256=expected_manifest_sha256,
        expected_touched_paths=expected_touched_paths, test_verdict=test_verdict,
    )
