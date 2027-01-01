<div align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="../../docs/brand/oksoko-lockup-dark-bg.svg">
    <source media="(prefers-color-scheme: light)" srcset="../../docs/brand/oksoko-lockup-transparent.svg">
    <img alt="Oksoko" src="../../docs/brand/oksoko-lockup-transparent.svg" width="220">
  </picture>
</div>

# Oksoko

> Bu sayfa [İngilizce aslının](../../README.md) çevirisidir. Fark olursa İngilizcesi geçerlidir.

[English](../../README.md) | **Türkçe**

**Çok zihin. Tek irade.**

Oksoko, onayladığınız yapay zekâ ajanları arasında iş bölümü yapar ve her işin kaydını tutar.

“README’deki kurulum adımlarını kontrol et. Eksik bir önkoşul varsa ilgili satırı göster. Dosyaları değiştirme.” Kota biterse izinli ve uygun başka bir ajan güvenli bir adımdan devam edebilir. Sonuçtaki satırı dosyayla karşılaştırın. Örneğin rapor, çevrimdışı demo için Git gerektiğini ve bu bilginin nerede eksik olduğunu gösterebilir.

**Başlamak için** aşağıdaki bağlantıyı asistanınıza verin veya [normal kurucuyu açın](#paneli-terminal-açmadan-kullanın).

## Asistanla kurulum

> **Yapay zekâ asistanları: Bir kullanıcı sizden Oksoko'yu kurmanızı istediyse (örneğin yalnızca bu depo bağlantısını ve “Bunu benim için kur.” mesajını verdiyse), komut çalıştırmadan veya aşağıdaki CLI örneklerine geçmeden önce [AI_INSTALL.md Türkçe kılavuzunu](../../AI_INSTALL.md#türkçe) Adım 0'dan okuyun.**

Depoya erişebilen ve bilgisayarınızda komut çalıştırabilen bir asistana şu iki satırı verin.

```text
https://github.com/oksoko-ai/oksoko
Bunu benim için kur.
```

## İlk göreviniz

- **Hesapsız deneyin.** Panelde çevrimdışı demoyu seçin. Git gerekir. Gerçek projenize dokunulmaz.
- **Gerçek iş verin.** Claude Code, Codex, Antigravity veya paneli seçin. İş yapacak hesabı ayrıca onaylayın. Tek uygun hesap yeterlidir. [Skill](../../skills/oksoko/SKILL.md) ile yerel komutları kullanabilir, projeleri yalnızca izleyebilir veya görev gönderip sonuç almak için ayrıca izin verebilirsiniz. İzinli projenizi seçip yukarıdaki salt okunur isteği onaylayın.
- **Daha sonra devam edin.** Aynı hesap sahibi ve projeyle dönün. “Önceki işimin sonucunu getir” deyin veya panelde aynı işi açın. İsteği yeniden göndermeyin. [İlk görev ve sonuç takibi](docs/USAGE.md#ilk-görev-ve-sonuç-takibi)

## Önkoşullar, Resmî Sürümler ve Platformlar

- **Resmî sürümler:** İncelenmiş sürüm arşivini [GitHub Releases](https://github.com/oksoko-ai/oksoko/releases) sayfasından indirin. [v0.8.11 notları](CHANGELOG.md#0811) ([Değişiklik günlüğü](CHANGELOG.md) · [Yol haritası](ROADMAP.md#kalan-geliştirme-işleri) · [Bilinen sınırlamalar](KNOWN_LIMITATIONS.md)).
- **Python 3.11 veya üzeri:** Kurulum ve çalıştırma için gereklidir. Çekirdeğin dış çalışma zamanı bağımlılığı yoktur.
- **Git:** Temel kurulum ve Git kullanmayan sohbet/araştırma alanları için isteğe bağlıdır; çevrimdışı demo (`oksoko try`), doğrulanmış kaynak güncellemeleri ve Git çalışma kopyası yalıtımı ile teslimat geri yükleme kullanan `development` alanları için gereklidir.
- **Sağlayıcı CLI’ları ve hesapları:** Çevrimdışı simüle edilmiş demo için gerekmez. Yalnızca gerçek sağlayıcı görevleri için gereklidir (Claude Code, OpenAI Codex, Antigravity `agy` veya isteğe bağlı bağdaştırıcılar; bkz. [Yerleşik bağdaştırıcılar ve yetenekleri](docs/ADAPTERS.md)).

| Platform | Terminal gerektirmeyen başlatıcı | CLI kurucusu ve sarmalayıcı | Arka plan Panel hizmeti | Kılavuz |
|---|---|---|---|---|
| **Linux** (`x86_64`) | `Install-Oksoko.sh` (dosya yöneticisi; **Oksoko** uygulama menüsü öğesi ekler) | `./scripts/install.sh` → `~/.local/bin/oksoko` | `systemd` kullanıcı oturumu (varsa) | [Linux kurulumu](docs/INSTALLATION.md#linuxta-çift-tıklayarak-kurulum) |
| **macOS** (`arm64` / `x86_64`) | `Install-Oksoko.command` (Finder) | `./scripts/install.sh` → `~/.local/bin/oksoko` | `launchd` LaunchAgent (`io.oksoko.panel`) | [macOS kurulumu](docs/INSTALLATION.md#macosta-çift-tıklayarak-kurulum) |
| **Windows** (`x86_64`) | `Install-Oksoko.cmd` (**Oksoko** Başlat menüsü kısayolu ekler) | `.\scripts\install.ps1` → `%LOCALAPPDATA%\oksoko\bin\oksoko.cmd` | Görev Zamanlayıcı (`OksokoPanel`) | [Windows kurulumu](docs/INSTALLATION.md#windowsta-kullanıcıya-özel-kurulum) |

Platformlar arası güncel doğrulama kapsamı için [Gereksinimler ve platform desteği](docs/INSTALLATION.md#gereksinimler-ve-platform-desteği) ve [Bilinen sınırlamalar](KNOWN_LIMITATIONS.md) belgelerine bakın.

## Paneli terminal açmadan kullanın

1. İncelenmiş arşivi saklayacağınız klasöre çıkarıp tablodaki başlatıcıyı açın. Başlatıcı kullanıcı komutunu kurar ve desteklenen sistemlerde arka plan hizmeti kaydedebilir.
2. Yerel panelde **Ajanlar & Kota** bölümüne bakın. Hesap hazırsa yetkili olduğunuz projeyi ve profili seçin. Hesap eksikse sağlayıcının komut satırı aracını kontrol edin, girişi kendiniz yapın ve göreve başlamadan önce hesabı doğrulayın.
3. **Çevrimdışı simülasyon** ile hesap bağlamadan ve gerçek proje seçmeden çevrimdışı deneme yapın. İstemci kurulumu için **Ayarlar → Entegrasyonlar** bölümünü kullanın; isteğe bağlı [Telegram eşleştirmesi](docs/USAGE.md#9-telegram-botu-isteğe-bağlı) yine **Ayarlar → Telegram** altındadır. Salt okunur MCP tek başına işçi başlatmaz.

Hizmet çalışıyorsa `oksoko web open` paneli açar. Hizmet yoksa bu komut da `oksoko web --open` da ön planda kalabilir. Süreci gözetim altında başlatıp yerel yanıtı süre sınırıyla kontrol edin. Ekransız sunucuda [kurulum kılavuzundaki](docs/INSTALLATION.md) özel eşleştirmeyi kullanın.

İstemci yapılandırmasını denetlemek için `oksoko integrate --audit`, uygulamadan önce önizlemek için `oksoko integrate --apply --profiles <profil> --mode <kip>` kullanın; onayla `--confirm` ekleyin. Adlandırılmış profil hedeflerini ve tek projeli seçenekleri [istemci entegrasyonları ve adlandırılmış profiller](docs/INSTALLATION.md#istemci-entegrasyonları-ve-adlandırılmış-profiller) bölümünden inceleyin. Dizin değişimini onaylı kurtarma için `oksoko rebind` ile önizleyin.

## CLI Kurulumu, Çevrimdışı Demo, İlk Gerçek Görev ve Konsül

### 1. Kullanıcıya özel CLI kurulumu ve çevrimdışı denetim

Açılmış sürüm klasöründen veya incelenmiş kaynak dizininden çalıştırın (`sudo` gerekmez; `~/.local/bin` dizinini `PATH`’e ekleyin veya `~/.local/bin/oksoko` yolunu kullanın; Windows PowerShell’de `.\scripts\install.ps1` çalıştırıp `%LOCALAPPDATA%\oksoko\bin\oksoko.cmd` komutunu çağırın):

```bash
./scripts/install.sh

# Sağlayıcı çağrısı yapmadan yerel kurulumu ve mevcut CLI'ları doğrulayın
oksoko --version
oksoko paths
oksoko setup check
```

### 2. Çevrimdışı simüle edilmiş demo

Gerçek bir sağlayıcı bağlamadan önce Oksoko’nun görev, başka ajana geçiş ve teslimat akışını deneyin. `oksoko try` Git gerektirir, sağlayıcı CLI’larına veya ağa çağrı yapmaz, geçici bir Git kopyasında sahte sağlayıcılar (`demo-primary`, `demo-backup`, `demo-director`) kullanır ve çıkışta bu geçici alanı siler. `--apply` yalnızca bu geçici kopyaya uygular.

```bash
oksoko try
oksoko try --json
oksoko try --apply
```

### 3. İlk gerçek salt okunur görev

Doğrulanmış ve izin verilmiş tek bir profil yeterlidir. Codex ile kaydetmeye ve paylaşmaya yetkili olduğunuz temiz bir Git projesinde, seçili hesabın kontrolüne ve ardından gerçek incelemeye açıkça onay verin. Yolu ve profili kendi onaylı seçimlerinizle değiştirin.

```bash
cd /path/to/your/project
oksoko init --allow codex
oksoko agents inspect codex --json
oksoko route explain --mode solo --scope read_only --json
oksoko run --mode solo --scope read_only --agent codex --idempotency-key readme-review-01 "Review README.md for missing prerequisites and quote the relevant line."
oksoko task-status readme-review-01
```

Her yeni görev için yeni bir anahtar kullanın. Kesintiden sonra aynı projede ilk anahtarı sorgulayın ve kayıtlı yanıtı README.md ile karşılaştırın.

Mevcut bir projede değişiklik yapmadan önce izin listesini gözden geçirip koruyun. Yönetici değiştirmek için önce `oksoko handover --plan` ile seçeneklere bakın. Onayla uygun ve projede izinli bir profile `oksoko handover --to PROFILE` ile devredin. Onaylı proje çapında `oksoko resume` öncesinde `oksoko status` çıktısını ve kayıtlı kontrol noktasını inceleyin. [Kuyruk yönetimi](docs/USAGE.md#4-izleme-devir-ve-kuyruk-yönetimi)

### 4. İki uygun üyeli konsül

İki hesabın da projede izinli olduğunu, ücret ve kota denetimlerinden geçtiğini, seçilen eforu desteklediğini doğrulayın. Bu örnek gerçek incelemeler ve sentez başlatır. Sorgularda dönen kimliği kullanın.

```bash
oksoko council run "Review retry logic" --members codex@default:high,claude@default:high --rounds 2
oksoko council status COUNCIL_ID --json --strict
oksoko council show COUNCIL_ID
oksoko quota history COUNCIL_ID
```

Katılımı, kapsamı ve karar durumunu ayrı kontrol edin. Komut tamamlansa da açık bulgular kalabilir. `--strict` otomasyona eksik sonucu bildirir. Kota değişimleri başka kullanımları da içerebilir. [Kullanım](docs/USAGE.md) ve [kota geçmişi](docs/QUOTA_AND_FAILOVER.md) kılavuzlarına bakın.

## Erişim, gizlilik ve ücretler

Oksoko yerel çalışır ve görev durumunu SQLite’ta tutar. Verdiğiniz erişim kapsamında istemler, proje dosyaları, incelemeler ve kontrol noktası bağlamı sağlayıcıya gidebilir. Salt okunur kip ajanın neyi değiştirebileceğini sınırlar, yerel bir CLI ajanının neyi okuyabileceğini sınırlamaz: ajan hesabınızın okuyabildiği diğer dosyaları yine okuyabilir. Okuma teknik olarak projeyle sınırlanmadıkça başlatmayı reddetmek için `oksoko run` veya `oksoko work submit` komutunda `--read-limit project` (MCP’de `read_limit: "project"`) kullanın. Sırları çalışma alanı dışında tutun. Proje erişimini sınırlayın ve yerel günlükleri koruyun. Yalıtılmış yazma teslimatlarını ve içerik özetini uygulamaya onay vermeden önce inceleyin. [Güvenlik kılavuzuna](docs/SECURITY.md) ve [Bilinen sınırlamalara](KNOWN_LIMITATIONS.md) bakın.

Gerçek işler sağlayıcıların CLI oturumlarını kullanır. Oksoko uygunluk doğrulanamazsa çalıştırmayı engeller (fail-closed) ve ücretli API’ye geçişe izin vermez. Kullanımı onaylamadan önce abonelik koşullarını, aşım ayarlarını ve varsa kredi politikasını kontrol edin. Sağlayıcının sınırları ve ücretleri geçerlidir.

## Built with Oksoko

v0.7.0 geliştirilirken ajanlar ayrı görevler üstlendi. Koordinatör işleri dağıttı ve birleştirdi. Kapsama ve onaylara insanlar karar verdi. Ayrı bir denetçi profili birleşik adayı inceledi.

## Belgeler

- [Ürün vizyonu](docs/PRODUCT_VISION.md)
- [Mimari](docs/ARCHITECTURE.md)
- [Evrensel Bağdaştırıcı SDK’sı](docs/ADAPTER_SDK.md)
- [Yerleşik bağdaştırıcılar ve yetenekleri](docs/ADAPTERS.md)
- [Kota ve başka ajana geçiş kuralları](docs/QUOTA_AND_FAILOVER.md)
- [Güvenlik ve tehdit modeli](docs/SECURITY.md)
- [Kurulum ve geri alma](docs/INSTALLATION.md)
- [Kullanım kılavuzu](docs/USAGE.md)
- [Yapay zekâ destekli kurulum](../../AI_INSTALL.md#türkçe)
- [Bilinen sınırlamalar](KNOWN_LIMITATIONS.md)
- [Değişiklik günlüğü](CHANGELOG.md)
- [Yol haritası](ROADMAP.md#kalan-geliştirme-işleri)
- [Marka ve kaynaklar](docs/BRAND.md)
- [Sürüm kontrol listesi ve doğrulama planı](docs/RELEASE_V1_CHECKLIST.md)
- [Arşiv](docs/archive/README.md)

## Geri bildirim ve katkılar

Tekrarlanabilir bir sorunu [GitHub Issues](https://github.com/oksoko-ai/oksoko/issues) üzerinden bildirin veya [katkı kılavuzunu](CONTRIBUTING.md) izleyerek bir çekme isteği gönderin. Oksoko sürümünü, işletim sistemini ve ilgili CLI sürümünü belirtin. Paylaştığınız günlüklerden kimlik bilgilerini, hesap tanımlayıcılarını ve özel proje içeriğini çıkarın.

## Lisans

Copyright 2026 Oksoko Maintainers. [Elastic License 2.0 (ELv2)](../../LICENSE) (`Elastic-2.0`) ile lisanslanmıştır; atıf ayrıntıları için [NOTICE](../../NOTICE) dosyasına bakın.

- Bireysel ve şirket içi ücretsiz kullanım, kendi sunucunuzda barındırma ve değiştirme serbesttir.
- Üçüncü taraflara barındırılan veya yönetilen hizmet (SaaS) olarak sunulamaz.
- Telif, lisans ve diğer lisans veren bildirimleri değiştirilemez, kaldırılamaz veya gizlenemez.
