# Oksoko mimarisi

> Bu sayfa [İngilizce aslının](../../ARCHITECTURE.md) çevirisidir. Fark olursa İngilizcesi geçerlidir.

> **Çok zihin. Tek irade.**

## 1. Tasarım anlayışı

Oksoko Core, kişisel bir yapay zekâ işletim platformu için **aynı girdiye aynı sonucu veren, sağlayıcıdan ve iş türünden bağımsız bir çalışma zamanıdır** ([PRODUCT_VISION.md](PRODUCT_VISION.md)). Kendi başına büyük dil modeli çağrısı yapmaz. Akıl yürütme ve planlama etkin `DIRECTOR` ajanına aittir. Zamanlama, rol kurallarını uygulama, sayaçla korunan süreli kullanım hakları, kotaya göre yönlendirme, denetim noktaları, süreç gözetimi ve başka ajana geçiş (failover) belirlenimci Python koduyla yürütülür.

**Hermes'ten bağımsızlık ve kodlama dışı işler:** Hermes Agent veya başka bir asistan zorunlu bağımlılık, merkezî yönetici veya arızası tüm sistemi durduracak tek bileşen olamaz. Git depoları ve `devam.md` de `development` çalışma alanlarına özgü özelliklerdir. Core genel sohbet, araştırma, sosyal medya veya otomasyon çalışma alanlarını yönetmek için Git gerektirmez.

## 2. Katmanlı mimari

Claude Code (`claude`), OpenAI Codex (`codex`) ve Google Antigravity (`agy`) yerleşik yönetilen sağlayıcılardır. Uygun her sağlayıcı yönetici veya çalışan ajan olabilir. Kabul ve kota kontrollerinden geçerek görevi bir diğerinden devralabilir. Antigravity, TEAM yöneticiliği dahil salt okunur işleri yalnızca `os_readonly_sandbox` açıkken alır. Açıkça seçilen, “emin değilse engelle” (fail-closed) kuralını uygulayan bağdaştırıcılar (`opencode`, `grok`) ve geri döngü adresi kullanan `local-*` / Ollama bağdaştırıcıları, varsayılan olarak ücretli hizmete geçmeden yürütme seçeneklerini genişletir. Tek bir salt okunur MCP bağlantısı birden fazla kayıtlı projeye hizmet verebilir. Her istekte proje açıkça seçilir. Görev göndermek için ayrıca izin gerekir. [Bağdaştırıcı tablosu](ADAPTERS.md)

```text
 Yerel CLI'ler   Oksoko CLI   Yerel web arayüzü (Basit/Uzman)   Telegram botu ve Mini App   [Öneri: Hermes]
       \            |                         |                              |                    /
        +---------- Ortak arayüz katmanı (Yerel MCP / ACP / Eşzamanlılık denetimi) --------------+
                                          |
  ====================================== OKSOKO CORE =======================================
  - Çalışma alanı kaydı ve ilkeleri (development, general_chat, research, social_media, custom)
  - Çok katmanlı bellek sınırları (Kişisel | Çalışma alanı | Konuşma | İşletim durumu)
  - Evrensel ajan kaydı (Ajan / Sağlayıcı / Model / Kimlik doğrulama profili / Kota havuzu)
  - Oturum ve yönetim (dinamik DIRECTOR/WORKER, tek yazarlı kullanım hakkı ve yetki sayacı)
  - Görev durum makinesi ve kuyruk (idempotency, deneme/derinlik/eşzamanlılık sınırları, auto_resume)
  - Kota yönlendirici (MAX_QUOTA, ayrılmış kota, ortak havuzlar, önleyici devir, yetenekler)
  - Başka ajana geçiş ve devir motoru (düzenli iptal -> kullanım hakkının devri -> devir paketi)
  - Süreç çalıştırıcı (shell=False, akış, süreç grupları, sınırlı günlükler, sırların maskelenmesi)
  - İşletim durumunun belirleyici kaydı (SQLite WAL + yalnızca ekleme yapılan olay günlüğü)
  ==========================================================================================
                         /                                           \
      Evrensel AgentAdapter SDK (v1.0)                    Araç bağlayıcısı SDK (v1.0)
           ("Görevi kim yapar?")                       ("Hangi dış araçlar çalışabilir?")
   Claude | Codex | Agy | Grok | OpenCode | Yerel             GitHub | GitLab | Web Research | API
```

## 2.1 Uzun vadede genişletilebilirliği sağlayan mimari sınırlar

- **Genel çalışma alanları:** `WorkspaceType`, `development` türünü (Git incelemesi, çalışma kopyası (worktree) yalıtımı, `devam.md`) `general_chat`, `personal_assistant`, `research`, `social_media`, `marketing`, `business` ve `custom` çalışma alanlarından ayırır. Geliştirme dışındaki çalışma alanları Git veya `devam.md` gerektirmez.
- **Yalıtılmış çalışma kopyaları.** Oksoko projelerdeki yalıtılmış çalışmaların kopyalarını, Git kayıtlarını ve dallarını yerinde bırakır. Yeni denemelerde boşta olan bir ad seçilir. `oksoko status` kullanımda olanlar dahil diskteki kopyaları listeler.
- **Ajan bağdaştırıcısı ve araç bağlayıcısı:** Ajan bağdaştırıcıları akıl yürütür ve görevleri yerine getirir. Kotaya göre yönlendirmeye ve başka ajana geçişe (failover) katılır. Araç bağlayıcıları (onay gerektiren GitHub ve SSRF korumalı Web Research dahil SDK `1.0`), dış hizmetlerin yeteneklerini çalışma alanı ve eylem kapsamındaki izinlerle sunar. Dışarıda yan etki doğuran işlemler için açık onay ister.
- **Çok katmanlı belleğin belirleyici kaynakları:**
  - *İşletim durumu* (kullanım hakları, görevler, kotalar, onaylar) → belirleyici kaynak SQLite.
  - *Çalışma alanı belleği* → SQLite'ta yapılandırılmış kayıtlar ve `development` alanlarında isteğe bağlı, elle düzenlenebilir `devam.md`.
  - *Konuşma belleği* → SQLite'ta sağlayıcıdan bağımsız, esas alınan ileti günlüğü (sağlayıcının kendi oturum kimlikleri yalnızca isteğe bağlı başvuru bilgisi olarak saklanır).
  - *Kişisel bellek* → kullanıcının düzenleyebildiği yalıtılmış depo. İlkeler izin vermeden çalışma alanları arasında bilgi sızmaz.
- **Ortak arayüzler, Basit/Uzman kullanımı ve eşzamanlılık:** Yerel web arayüzü (İngilizce/Türkçe, varsayılan Basit ve isteğe bağlı Uzman), uzun yoklamalı yerel Telegram botu ve Mini App, salt okunur TUI ve yerel MCP/ACP isteğe bağlı arayüz bağdaştırıcılarıdır. Hepsi aynı Core'u ve sayaçla korunan tek yazarlı kullanım hakkını kullanır. Bu, arayüzler arası yarış durumlarını önler. Web arayüzü varsayılan yerel kipte yalnızca `localhost` üzerinden çalışır. Kimlik doğrulamalı uzak kip açıkça etkinleştirilir.
- **Çıktı ve dosya yönetiminin sınırı:** Kod dışı çıktılar (PDF, Word, Excel, görsel, ses, video) her çalışma alanında ayrı yönetilir. Yükleme boyutu kesin biçimde sınırlanır, yollar güvenli biçimde doğrulanır ve kaynak sınırları uygulanır. İşleme için Oksoko Core'a ağır medya motorları eklenmez. Her çalışma alanında yalıtılmış olarak `shell=False` ile yerel araçlar (`pdftotext`, `ffprobe`, `ffmpeg`, `whisper`, `magick`) çalıştırılır.
- **Altı bağımsız ajan kavramı ve hata yalıtımı:** `Agent`, `Provider`, `Model`, `Auth Profile`, `Quota Pool` ve `Capabilities` ayrı modellenir (`src/oksoko/models.py` içindeki `AgentProfile`). Aynı `Quota Pool` değerini paylaşan profiller kapasiteyi iki kez saymaz. Bağdaştırıcı çökmeleri Core'dan yalıtılır.
- **Platformlar arası taşınabilirlik (`PlatformAdapter`):** İşletim sistemine özgü dosya yolları (Linux XDG, macOS `~/Library`, Windows `%APPDATA%`/`%LOCALAPPDATA%`), yürütülebilir dosya arama yolları (Apple Silicon `/opt/homebrew/bin`, Intel `/usr/local/bin` ve Windows WinGet Links dahil), danışmalı dosya kilitleme, Win32 ACL / 8.3 kısa yol kontrolleri, süreç grubu / Job Object sonlandırma, PID kontrolleri ve hizmet yöneticisi üst verileri (`systemd`, `launchd`, Windows Task Scheduler) `src/oksoko/platform.py` ve `src/oksoko/_windows.py` içinde yalıtılmıştır. Core'da bu katmanı atlayan işletim sistemine özgü sistem çağrısı yoktur.
- **Bağımlılık ilkesi:** Core harici çalışma zamanı bağımlılığı kullanmaz (Python 3.11+ standart kütüphanesi). İsteğe bağlı bağdaştırıcılar, araç bağlayıcıları, Telegram/web arayüzleri ve Hermes köprüleri kendi yalıtılmış, isteğe bağlı bağımlılıklarını kullanabilir. [ADAPTER_SDK.md](ADAPTER_SDK.md)

## 3. Yönetilen oturumlar ve yerel CLI oturumları

Yönetilen kodlama CLI'leri (`claude`, `codex`, `agy`), harici bir düzenleme aracının zaten çalışan etkileşimli TUI oturumuna araya girerek müdahale etmesi veya oturumu dondurması için desteklenen bir API sunmaz. Oksoko bu sınırı açıkça belirtir:

- **Yönetilen oturum (`oksoko run --agent <provider> ...`):** Oksoko alt süreç grubunun sahibidir. Sınırlı günlükleri akışla iletir, kota, kimlik doğrulama ve ağ hatalarını sınıflandırır, zaman aşımını uygular. Sayaçla korunan kullanım hakkını devretmeden önce süreci durdurur. Denetim noktasından kurtarmayı ve uygun bir profile otomatik geçişi destekler.
- **Yerel CLI entegrasyonu (`oksoko mcp-serve`):** Etkileşimli yerel CLI oturumları, proje bağlamını (`devam.md`) okumak, görev gönderimi etkinse sınırlı `WORKER` alt görevleri vermek için yerel MCP sunucusu olarak Oksoko'ya bağlanır. Oksoko, `oksoko run` dışında yönetilmeyen TUI oturumlarını bir turun ortasında sınıra ulaştıklarında zorla durduramaz. Denetim noktaları, `oksoko resume` veya başka bir CLI ile kaldığı yerden devam etmeyi sağlar.

## 4. Esas alınan durum ve insan eliyle tutulan bellek

- **SQLite (`~/.local/share/oksoko/state.db`):** Projeler, oturumlar, tek yazarlı kullanım hakları, yetki sayaçları, görevler, denemeler, kota anlık görüntüleri, denetim noktaları ve olay günlüğü için belirleyici kaynaktır. WAL kipini ve atomik işlemleri kullanır.
- **Markdown (`<project>/devam.md`):** İnsanların okuyup düzenleyebildiği proje özetidir. Oksoko doğrudan bu normal dosyayı salt okunur açar. Bellek görünümü notları, SQLite'a kalıcı olarak yazılmış son denetim noktasıyla birleştirir. Önceden yönetilen eski bir bloğu yalnızca kullanıcıya gösterilen görünümde değiştirir.
