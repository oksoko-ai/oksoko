# Oksoko ürün vizyonu

> Bu sayfa [İngilizce aslının](../../PRODUCT_VISION.md) çevirisidir. Fark olursa İngilizcesi geçerlidir.

## 1. Ürün tanımı ve hedef kitle

Oksoko, yapay zekâ ajanlarını koordine etmek için kendi sunucunuzda barındırabileceğiniz açık kaynaklı bir sistemdir. Yazılım projelerini, genel sohbeti, araştırmayı ve başka çalışma alanı türlerini destekler. Amaç, kurulumu ve günlük işleri terminale ve sağlayıcı ayarlarına aşina olmayan kişilerin de yapabilmesidir.

## 2. Temel ilkeler ve ticari olmayan yaklaşım

- **Elastic License 2.0 (ELv2) ve ticari olmayan amaç:** Oksoko, Elastic License 2.0 (`Elastic-2.0`) ile lisanslanmıştır; gerçek kullanıcı sorunlarını çözmek, tek bir satıcıya bağımlılığı azaltmak ve sürdürülebilir bir kendi sunucunuzda barındırılabilir altyapı kurmak için vardır. Özellikleri ödeme duvarı arkasına koymak, kullanımı kısmak, bulut hesabını zorunlu tutmak, reklam ve zorunlu telemetri kapsam dışıdır.
- **Kendi sunucunda barındırma ve önce yerel çalışma:** Yerel bilgisayarda veya kendi sunucunuzda çalışır. Çekirdek için Oksoko bulut hesabı gerekmez.
- **Bağımlılıksız çekirdek:** Core, Python 3.11+ standart kütüphanesini kullanır. İsteğe bağlı bağdaştırıcılar, bağlayıcılar, arayüzler ve entegrasyonlar kendi yalıtılmış, isteğe bağlı bağımlılıklarını yönetir.
- **Sağlayıcı bağımsızlığı:** Yönetilen yönlendirme, uygun Claude Code, Codex ve Antigravity profillerini destekler. Diğer bağdaştırıcıların kendi kabul koşulları vardır. Hermes isteğe bağlı bir entegrasyon önerisidir. [Bağdaştırıcı matrisi](ADAPTERS.md)
- **Kotayı gözetme ve kullanıcı denetimi:** `MAX_QUOTA`, `SMART_ROUTING`, `Quota Reserve`, `Shared Quota Pools`, `Proactive Handover` ve `Automatic Failover` hem kodlama görevlerinde hem genel konuşmalarda çalışır. Ücretli API'ye sessizce geçilmez.

## 3. Mimarinin temel bileşenleri (v0.1 → v1.0)

### A. Genel çalışma alanı modeli

`Development` depoları, `WorkspaceType` türlerinden yalnızca biridir. Desteklenen türler `development`, `general_chat`, `personal_assistant`, `research`, `social_media`, `marketing`, `business` ve `custom`'dır.

- Git özellikleri (çalışma kopyaları (worktree), farklar, dallar, commit'ler) ve `devam.md`, `development` alanlarında kullanılır. Geliştirme dışındaki alanlar Git deposu gerektirmez.
- Her çalışma alanı belleğini, ajan ve kota ilkelerini, araç izinlerini ve güvenlik sınırlarını bağımsız uygular.

### B. Konuşma geçmişi

Panel, konuşma geçmişini sağlayıcıdan bağımsız saklar. Projesiz sohbetlerde ileti gönderilebilir ve konuşmaya devam edilebilir. Çalışma alanı seçimi, sohbet geçmişinin kapsamını belirler ve sohbetlerin kayıtlı proje dosyalarının filtrelenmiş bir kopyasını okumasını sağlar. Seçilmiş bağlamı koruyarak ajan değiştirme ve konuşmayı farklı arayüzlerde sürdürme hedefleri henüz geliştirme aşamasındadır. [Sohbetin bugünkü işleyişi](USAGE.md#yerel-konuşma-ve-projeler)

### C. Çok katmanlı bellek (kesin yalıtım)

1. **Kişisel bellek:** Kullanıcı tercihleri, iletişim tarzı ve açıkça onaylanmış kişisel bilgiler. Görüntülenebilir, düzenlenebilir, dışa aktarılabilir ve silinebilir.
2. **Çalışma alanı belleği:** Alana özgü kararlar, tamamlanan ve bekleyen işler, kurallar ve hata belleği. `development` alanlarında `devam.md` korunur. Yapılandırılmış durum için belirleyici kaynak SQLite'tır.
3. **Konuşma belleği:** Esas alınan konuşma geçmişi, özetler ve ilgili ileti bağlamı.
4. **İşletim durumu (belirleyici kaynak SQLite):** Etkin yönetici kullanım hakları, yetki sayaçları, görev kuyruğu, denetim noktaları, kota havuzları ve bekleyen onaylar.

Bellek çalışma alanları arasında kendiliğinden aktarılmaz. Kişisel sohbetler yazılım projelerinden yalıtılmış kalır.

### D. Ajan bağdaştırıcıları ve araç bağlayıcıları

Ajan bağdaştırıcısı SDK'sı ajanların nasıl çalıştığını açıklar. Araç bağlayıcısı SDK'sı dış araçların yapabileceği işlemlerin kapsamını ve onay koşullarını tanımlar. GitHub, GitLab, Web Research ve kapsamı sınırlı özel API'ler kullanılabilir. E-posta, takvim, bulut sürücüsü, sosyal kanal, WordPress, tarayıcı, SSH ve daha geniş MCP bağlayıcısı desteği hedefler arasındadır. [Bağdaştırıcı SDK'sı](ADAPTER_SDK.md) · [Bağlayıcı SDK'sı](CONNECTOR_SDK.md)

### E. Arayüzler

- Geri döngü adresindeki web paneli sohbet, çalışma alanı geçmişi, işler, onaylı yazma teslimatı, kota, bellek ve ayarları destekler. İngilizce ve Türkçe Basit ve Uzman görünümleri sunar.
- İsteğe bağlı Telegram botu dışarıya doğru yoklama yapar. İzin listesindeki özel sohbetlerde işleri, durum sorgulamayı, teslimat incelemesini ve onayı destekler. İsteğe bağlı Mini App, sahibine iş ve kota durumunu gösterir.
- CLI, salt okunur TUI, yerel API, MCP ve yerel ACP köprüsü, iş veya durum işlemlerinin destekledikleri alt kümesini sunar. Panel, CLI ve yerel MCP aynı iş akışı hizmetini kullanır. Telegram üzerinden iş sonuçlarına yanıt verilebilir ve paylaşılan panel raporları alınabilir.

### F. Kurulum ve dağıtım

Linux, macOS ve Windows'ta kullanıcıya özel kurulum ve panel üzerinden yapılandırma kullanılabilir. Kurulum akışı yerel sağlayıcıları algılayabilir, desteklenen oturum açma ve doğrulama adımlarında yol gösterebilir ve Telegram'ı eşleştirebilir. Destek kapsamı platforma ve sağlayıcıya göre değişir. Hedef, ön koşulları eksik cihazlarda bile kurulumu ve ilk işi terminal açmadan tamamlamaktır. Kendi sunucunuzdaki kurulumlara kimlik doğrulamalı uzaktan erişim mümkündür. [Kurulum ve platform kanıtları](INSTALLATION.md)

### G. Genel amaçlı dosya ve çıktı yönetimi

Oksoko metin ve kaynak koduyla sınırlı değildir. Gelecekte çalışma alanları **PDF, Word, Excel, görsel, ses ve video** gibi genel amaçlı çıktıları şu şekilde yönetecektir:

- Çalışma alanına özel çıktı depolama, kesin yükleme boyutu sınırları, yol ve sembolik bağlantı yalıtımı, kaynak üst sınırları.
- Yetkili ajanların isteğe bağlı dış araçları (örneğin **FFmpeg, Whisper, ImageMagick, Python**) çağırması. Böylece Oksoko Core içine özel medya veya belge düzenleyicileri gömülmez.

### H. Çalışma kipleri ve izin sınırları

- `CHAT` (varsayılan olarak yalnızca sohbet, terminal, dosyaya yazma veya sistem işlemi yok), `SOLO`, `TEAM`, `COUNCIL`, `COURT`, `TOURNAMENT`, `AUTOPILOT` (kapsamı sınırlı, önceden yetkilendirilmiş görevler) ve `AUTO` (basit istemler için fazladan dil modeli çağrısını zorunlu tutmadan varsayılan olarak belirlenimci yönlendirme).
- `AUTO` ve `AUTOPILOT` izinleri sessizce yükseltemez. İzin kategorileri (`chat_only`, `read_workspace`, `write_workspace`, `execute_commands`, `network_access`, `external_api`, `publish_content`, `send_messages`, `deploy`, `access_personal_memory`, `manage_scheduled_tasks`) çalışma zamanı kodunda uygulanır. İstem metni tek başına yeterli değildir.

## 4. Uzun vadeli kullanılabilirlik kabul ölçütleri (gerçek kullanıcılarla doğrulama)

Sürümleri aşağıdaki son kullanıcı senaryolarıyla doğrulayın:

1. Teknik bilgisi olmayan bir kullanıcı, terminal açmadan kurulum sihirbazıyla kurulumu tamamlar.
2. Gündelik doğal konuşma Basit görünümde sorunsuz çalışır.
3. Ajan elle değiştirildiğinde veya kota nedeniyle başka ajana geçiş (failover) olduğunda konuşma bağlamı kullanıcı müdahalesi olmadan korunur.
4. Kullanıcı video yükler ve yetkilendirilmiş bir araç iş akışıyla işlenmiş bir MP4 dosyası alır.
5. Kullanıcı bir PDF veya Excel dosyası yükler ve yapılandırılmış bir analiz alır.
6. Masaüstünde veya web arayüzünde başlayan konuşma, yerel Telegram botunda kaldığı yerden sürer.
7. Bir ajan kota sınırına ulaştığında uygun başka bir ajan güvenle devralır.
8. Hassas veya dışarıdan görülebilen eylemler her zaman kullanıcının açık onayını gerektirir.
