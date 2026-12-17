# Oksoko yol haritası

> Bu sayfa [İngilizce aslının](../../ROADMAP.md) çevirisidir. Fark olursa İngilizcesi geçerlidir.

## Kalan geliştirme işleri

### Yönlendirmeli kurulum ve platform doğrulaması

- Claude Code, Codex ve Antigravity’nin kendi istemcilerinden ilk proje işinin çalıştığını doğrulayın. Python’un bulunmadığı veya eski olduğu ortamları, kısıtlı bir cihazı, isteğe bağlı sağlayıcı kurulumunu ve CLI olmadan kurulmuş Antigravity IDE’yi kapsayın.
- Fiziksel bir macOS cihazında uykuya alma ve uyandırma sonrasında profil ön kontrollerinin süre sınırlarını doğrulayın. Barındırılan macOS ortamında gizli bilgi maskelemesine yönelik regresyon testlerini genişletin.
- Panelden bir yazma işi gönderip farkları inceleyin, özet değerini onaylayın ve değişiklikleri uygulayın. Telefonda Telegram kurulumunu, ilk işi ve devri doğrulayın.
- Ertelenen fiziksel Windows denemesini ve güncel macOS denemesini tamamlayın. Sağlayıcı ücretlendirmesine, telefondan erişime ve kurtarmaya ilişkin kanıtları kaydedin.

### İşlerin yürütülmesi ve sürekliliği

- Kota nedeniyle başka ajana geçişi canlı sağlayıcılarla sınayın. Kota pencerelerini, model havuzlarını, rezervleri ve tamamlanan işlerin korunduğunu kontrol edin. Bilgilendirme amaçlı uyarıları ve isteğe bağlı kesin kabul eşiğini doğrulayın.
- CLI’da, panelde ve yerel MCP istemcilerinde yeniden bağlanmayı, iptali, kesinti sonrası kurtarmayı ve yinelenen isteklerin önlenmesini doğrulayın. Bağlantı hatalarında Codex’in kısmi çıktıyı, sağlayıcının işi tamamlamasını ve sürecin sonlanmasını nasıl bildirdiğini denetleyin.
- İşi başlatan istemcilerde her denemenin doğru ajana bağlandığını doğrulayın. Tekrarlanabilir bir Arena ölçümüyle bağımsız değerlendirmeyi aynı koşullardaki tek ajanlı çalıştırmayla karşılaştırın.
- Sohbetlerin masaüstü, terminal ve Telegram arasında sürdürülmesini geliştirin. Paylaşılan geçmişin ve iş devrinin kapsamını doğrulayın.

### Sağlayıcılar ve istemciler

- Grok Build ve Kimi Code’u kendi hesaplarında doğrulayın. Hesap eşleşmesini, planın tanıdığı kullanım hakkını, varsa kota ve sıfırlama verilerini, izinleri, iptali ve aşım ücretlerinin kapalı olduğunu denetleyin. Grok’un daha geniş TEAM kullanımı, otomatik yönlendirme ve External Director pilotu için uygunluğunu değerlendirin.
- Mevcut isteğe bağlı bağdaştırıcıları desteklenen makinelerde doğrulayın. Resmî hesap, ücretlendirme ve kota verilerinin elverdiği ölçüde sağlayıcı desteğini genişletin.
- Yerel geri döngü adresindeki model uç noktalarını daha fazla donanımda sınayın. Bellek ve eşzamanlılık sınırlarını kontrol edin.
- Başka yerel istemcilerde ACP ve MCP üzerinden iş gönderme, sonuç alma ve iptal işlemlerini doğrulayın. Antigravity’nin etkileşimli çalışma alanında MCP keşfini kontrol edin. İsteğe bağlı bir Hermes köprüsünü değerlendirin.

### Bağlayıcılar ve dosyalar

- Bağlayıcıları e-posta, takvimler, sosyal ağlar ve özel MCP araçlarını kapsayacak şekilde genişletin. Harici işlemler için izinleri ve onayları doğrulayın.
- Çalışma alanında PDF, Office belgeleri, görsel, ses ve video işleme akışlarını genişletip doğrulayın. Kaynak sınırlarını ve isteğe bağlı yerel araçların onayını denetleyin.
- SDK uyumluluk kitlerini üçüncü taraf bağdaştırıcı ve bağlayıcı geliştiricileriyle doğrulayın.

## Yayımlanan özellikler

- Herkese açık ilk sürüm v0.2’ydi. Yönetilen çalıştırma kotaya duyarlı yönlendirmeyi, kontrol noktalarını, adlandırılmış profilleri ve yalıtılmış yazma işlemlerinden teslimat almayı kapsar.
- Panel, Telegram botu, CLI, yerel MCP ve yerel ACP kendi iş akışlarını destekler. Linux, macOS ve Windows’ta kullanıcıya özel kurulum ve yapılandırma kullanılabilir.
- Bağdaştırıcı kataloğu, SDK uyumluluk kitleri, kapsamı belirlenmiş bağlayıcılar ve medyadan içerik çıkarma, platform ve kabul sınırları çerçevesinde kullanılabilir.
- Panelde kota devir kartları, Yapılan kontroller bölümü ve teslimat incelemesi, çalışan ajan raporları, bellekte arama ve çakışma incelemesi, kayıtlı filolar ve yama karşılaştırması bulunur. Çevrimdışı tanıtım ve salt okunur, hazır oturumlu Codex pilotu da kullanılabilir.
- v0.7.6 kampanya devri, sınırlı kurtarma, konsül iddia takibi, kota kırılımları ve Linux üzerinde yalıtılmış OpenCode 2.5.1 işçileri ekledi.
- v0.7.5 konsül operatör çözümü, SQLite çekişme yeniden denemeleri, yönetilen sarmalayıcı sahibi `HOME` çözümü, esnek Claude durum satırı kota ayrıştırması ve pasif `rate_limit_event` pilotu, TD-07 bilgilendirme kota sinyalleri ile yerleşik OpenCode canlı ücretsiz model yönlendirmesi, sabitleme ve panel durumunu ekledi.

Sürüm ayrıntıları için [değişiklik günlüğüne](CHANGELOG.md) bakın.

## v1.0 sürüm kararı

- Kullanılabilirlik, paketleme, veri denetimleri, kurtarma ve güvenlik doğrulamasını tamamlayın. Korumalı alan (sandbox) ve topluluk eklentisi desteğini [sürüm kontrol listesine](docs/RELEASE_V1_CHECKLIST.md) göre değerlendirin.
- Bağımsız teknik doğrulamayı ve canlı doğrulamayı bir arada tamamlayın. v1.0 kararından önce bulguları ve platformlara ilişkin kanıtları inceleyin.
