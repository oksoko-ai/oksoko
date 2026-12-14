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

Oksoko, yapay zekâ ajanlarını çalıştırmak ve birlikte yönetmek için kendi sunucunuza kurabileceğiniz, sağlayıcıdan bağımsız bir sistemdir. Python çekirdeği standart kütüphaneyi kullanır ve görev durumunu SQLite’ta saklar.

## Mevcut özellikler

- Yerel web panelinden sohbet edebilir, projeler üzerinde çalışabilir, sağlayıcıları kurabilir ve teslimatları inceleyebilirsiniz. İsteğe bağlı Telegram botu proje işlerini ve onayları destekler. CLI, yerel MCP sunucusu ve yerel ACP köprüsü de operatörler ve istemciler için ek iş akışları sunar. [Kullanım kılavuzu](docs/USAGE.md)
- Yönetilen işlerde izin listeleri, ücretlendirme kontrolleri ve kota rezervleri kullanılır. Desteklendiğinde, kontrol noktasından başka ajana geçiş (failover) yapılabilir. Yazma yetkili çalışan ajanlar yalıtılmış Git çalışma kopyaları (worktree) kullanır. Değişikliklerini uygulamak için teslimatın özet değerini onaylamanız gerekir. [Kota ve başka ajana geçiş](docs/QUOTA_AND_FAILOVER.md)
- Claude Code, OpenAI Codex ve Antigravity (`agy`) kabul koşullarını sağladığında yönetilen yönlendirmeye katılabilir. Antigravity kullanım ve krediyi denetlerken “emin değilse engelle” (fail-closed) ilkesini uygular. Diğer bağdaştırıcıların kurulum ve iş gönderme sınırları sağlayıcıya göre değişir. Yönetilen çalıştırmada ücretli API’ye geçiş kapalıdır. [Bağdaştırıcı tablosu](docs/ADAPTERS.md)
- Oksoko, Linux, macOS ve Windows’ta kullanıcıya özel kurulumu destekler. İsterseniz paneli arka planda hizmet olarak çalıştırabilirsiniz. [Kurulum kılavuzu](docs/INSTALLATION.md)

En son sürüm v0.7.0’dur. Sürüm geçmişi için [değişiklik günlüğüne](CHANGELOG.md), kalan işler için [yol haritasına](ROADMAP.md#kalan-geliştirme-işleri) bakın.

## Hızlı başlangıç

Kurulum için Python 3.11 veya üzeri gerekir. Doğrulanmış kaynak güncellemeleri ve Git çalışma kopyası yalıtımı kullanan geliştirme alanları için Git gerekir. Kabuk sarmalayıcısını çalıştırmak için `~/.local/bin` dizinini `PATH` değişkenine ekleyin veya tam yolunu kullanın. Kurucuyu sürüm arşivini açtığınız klasörden ya da kaynak çalışma dizininden çalıştırın. Windows PowerShell’de `.\scripts\install.ps1` betiğini, ardından `%LOCALAPPDATA%\oksoko\bin\oksoko.cmd` komutunu çalıştırın ([Windows kurulumu](docs/INSTALLATION.md#windowsta-kullanıcıya-özel-kurulum)). Windows’ta terminal kullanmadan kurmak için arşivi açıp `Install-Oksoko.cmd` dosyasına çift tıklayın. Oksoko hesabınıza kurulur, panel oturum açıldığında başlatılır ve Başlat menüsüne **Oksoko** kısayolu eklenir. Açılan panelden eksik sağlayıcı CLI’larını ve ek hesapları ekleyebilirsiniz.

macOS’ta sürüm arşivini kalıcı olarak kullanacağınız bir klasöre açın ve Finder’da `Install-Oksoko.command` dosyasına çift tıklayın. Oksoko hesabınıza kurulur, panel oturum açıldığında başlatılmak üzere ayarlanır ve oturumunuz açık olarak karşınıza gelir. Tekrar açmak için `~/.local/bin/oksoko web open` komutunu kullanın. Komutu onayladığınızda panel eksik Claude Code ve Codex CLI’larını Homebrew ile kurabilir. [macOS kurulumu](docs/INSTALLATION.md#macosta-çift-tıklayarak-kurulum)

Linux’ta sürüm arşivini kalıcı olarak kullanacağınız bir klasöre açın ve dosya yöneticisinden `Install-Oksoko.sh` dosyasını çalıştırın. Kurucu Python 3.11 veya üzerini denetler, Oksoko’yu hesabınıza kurar ve paneli oturumunuz açık olarak açar. Tekrar açmak için uygulama menüsündeki **Oksoko** öğesini kullanın. systemd kullanıcı oturumu varsa panel oturum açıldığında başlar. [Linux kurulumu](docs/INSTALLATION.md#linuxta-çift-tıklayarak-kurulum)

### İlk beş dakika

Gerçek bir sağlayıcı bağlamadan önce çevrimdışı simüle edilmiş demoyu deneyebilir, ardından ilk salt okunur gerçek görevinizi çalıştırabilirsiniz:

```bash
# [SİMÜLE EDİLMİŞ ÇEVRİMDIŞI DEMO] Sağlayıcı CLI veya ağ çağrısı yapmaz; Git gerekir.
# Geçici dizinde sahte sağlayıcılar (demo-primary, demo-backup, demo-director) kullanır;
# `--apply` yalnızca geçici çalışma kopyasına uygular.
oksoko try
oksoko try --json

# [GERÇEK SAĞLAYICI] Projeyi kaydedip ilk salt okunur SOLO incelemeyi çalıştırın
cd /path/to/your/project
oksoko init
oksoko run --agent codex "Summarize architecture risks in src/"

# [GERÇEK SAĞLAYICI] Devir ve konsül komutları
oksoko handover --to claude
oksoko council run "Review retry logic" --members codex@default:highest,claude@sonnet:high --rounds 2
oksoko council status COUNCIL_ID --json
oksoko council retry COUNCIL_ID
```

```bash
# CLI sarmalayıcısını hesabınıza kurun (sudo gerekmez)
./scripts/install.sh

# Sağlayıcılara çağrı yapmadan yerel kurulumu doğrulayın
oksoko --version
oksoko paths

# Hedef proje dizinine geçip projeyi kaydedin
cd /path/to/your/project
oksoko init

# Kullanılabilir ajanları ve kota durumunu inceleyin (sağlayıcı denetimleri çalışır)
oksoko agents
oksoko quota

# Bir veya daha fazla --delegate seçeneğiyle otomatik başka ajana geçişi destekleyen yönetilen bir TEAM görevi çalıştırın
oksoko run --agent codex --mode team \
  --delegate "claude:Review the authentication module's input validation" \
  "Review the authentication module and summarize risks"

# Durumu kontrol edin, kontrol noktasından sürdürün veya yönetimi elle devredin
oksoko status
oksoko handover --to claude
oksoko resume
```

## Yapay zekâ destekli kurulum

Terminal erişimi olan bir asistana (Claude Code, Codex veya Antigravity gibi) bu deponun adresini verin. Oksoko’yu kurmasını ve size yol göstermesini kendi sözcüklerinizle isteyin. Asistan Linux, macOS veya Windows’ta Oksoko’yu kurmak, güncellemek, doğrulamak veya kaldırmak için iki dilli [yapay zekâ ile kurulum kılavuzunu](../../AI_INSTALL.md) izler. Kılavuz kullanıcıya özel kurulum betiklerini (`scripts/install.sh` / `scripts/install.ps1`) kullanır, desteklenen CLI’ları yerelde bulur ve salt okunur MCP yapılandırmasını onayınıza sunar. Ev dizini ve yapılandırılmış durum dizinlerinin üst dizinleri sembolik bağlantı olabilir.

Linux, macOS veya Windows’ta kurulum, güncelleme, doğrulama ve kaldırma için terminal erişimli bir yapay zekâ ajanına (Claude Code, Codex veya Antigravity) bu depo adresini verip sade Türkçe ile kurmasını ve sizi yönlendirmesini isteyebilirsiniz. Ajan [Türkçe kurulum kılavuzunu](../../AI_INSTALL.md#türkçe) izler, mevcut istemcileri yerel olarak saptar ve salt okunur MCP yapılandırmasını onayınıza sunar. Ev ve durum dizinlerine sembolik bağlantı içeren üst yollardan erişilebilir.

## Yerelde güvenli çalışma

Kaldırmadan önce `oksoko paths` ve `scripts/uninstall.sh --purge-state --dry-run` ile durumu inceleyin. İncelenmiş bir commit’i ayrı bir çalışma dizininden kurun. Doğrudan yazma, teslimatları uygulama ve testler için geliştirme dizinini kullanın. Çalışan kaynak kodunu güncellerken incelenmiş bir commit’ten yeniden kurun.

Ücretli olduğu bilinen oturumlar engellenir. `oksoko agents billing-ack <provider> --confirm` için doğrulanmış bir hesap gerekir. Aboneliği kullandığınızı ve kota aşımına bağlı ücretlendirmenin kapalı olduğunu açıkça onaylamanız gerekir. Kayıtlı metin özgün isteği doğrulamaya yetmiyorsa durum ve sürdürme komutları, istem incelemesinin engellendiğini bildirir.

## Belgeler

- [Ürün vizyonu](docs/PRODUCT_VISION.md)
- [Mimari](docs/ARCHITECTURE.md)
- [Evrensel Bağdaştırıcı SDK’sı](docs/ADAPTER_SDK.md)
- [Yerleşik bağdaştırıcılar ve yetenekleri](docs/ADAPTERS.md)
- [Kota ve başka ajana geçiş kuralları](docs/QUOTA_AND_FAILOVER.md)
- [Güvenlik ve tehdit modeli](docs/SECURITY.md)
- [Kurulum ve geri alma](docs/INSTALLATION.md)
- [Kullanım kılavuzu](docs/USAGE.md)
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
