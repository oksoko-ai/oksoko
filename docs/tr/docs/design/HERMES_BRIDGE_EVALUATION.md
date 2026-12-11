# Hermes Agent MCP köprüsünün değerlendirmesi

> Bu sayfa [İngilizce aslının](../../../design/HERMES_BRIDGE_EVALUATION.md) çevirisidir. Fark olursa İngilizcesi geçerlidir.

> Durum (2026-12-11). Yalnızca değerlendirme yapıldı. Önerilen Hermes köprüsünün geliştirilmesi ertelendi.

## Amaç

Hermes Agent üçüncü taraf bir düzenleme aracıdır. Bazı operatörler Hermes'in Oksoko proje durumunu (işler, kota, inceleme durumu) MCP üzerinden okumasını isteyebilir. Bu belge, Oksoko'nun işleyişini değiştirmeden Hermes'in Oksoko için bir MCP *istemcisi* olmasını sağlayacak köprüyü değerlendirir.

## Kesin koşullar

Bu koşullar `AGENTS.md` dosyasından gelir ve esnetilemez:

1. **Tam çekirdek bağımsızlığı.** `src/oksoko/` içine Hermes Agent'a, herhangi bir sağlayıcı SDK'sına, ücretli API anahtarına veya başka bir üçüncü taraf düzenleme aracına zorunlu bağımlılık eklenmez. Oksoko Hermes olmadan başlar, yönlendirme yapar ve testlerini geçer.
2. **Sıfır çalışma zamanı bağımlılığı.** Bu depodaki köprü kodu yalnızca Python 3.11+ standart kütüphanesini kullanır. Hermes'e özel istemci kodu gerekirse depo dışında veya operatörün kurduğu ve Oksoko'nun hiçbir zaman içe aktarmadığı bir pakette bulunur.
3. **İsteğe bağlı ve başlangıçta kapalı.** Operatör açıkça etkinleştirmedikçe köprü kapalıdır. Köprünün eksik olması, yanlış yapılandırılması veya çökmesi Oksoko'nun geri kalanını etkilemez.
4. **Kimlik bilgileri işlenmez.** Oksoko çerezleri, OAuth belirteçlerini veya API anahtarlarını kazımaz, kopyalamaz ve Hermes ile iki yönde de iletmez. Bunları yazdırmaz veya saklamaz.
5. **`shell=True` kullanılmaz.** Kaydedilmemiş değişiklikler içeren çalışma ağacı sessizce değiştirilmez.

## Önerilen yapı

```
Hermes Agent  --(MCP, stdio)-->  Oksoko köprüsünün giriş noktası  -->  salt okunur proje görünümü
 (operatör kurar)                 (yalnızca standart kütüphane,          (bağlı tek proje)
                                   isteğe bağlı)
```

- Köprü ikinci bir protokol uygulaması eklemeden Oksoko'nun mevcut MCP sunucu arayüzünü kullanır.
- Hermes, operatörün başlattığı yerel stdio bağlantısı üzerinden bağlanır. Köprü ağda dinleme noktası açmaz.

## Kapsam: projeye bağlı ve salt okunur

- **Projeye bağlı.** Köprü oturumu başlangıçta tam olarak bir proje köküne bağlanır. Hedefi değiştirilemez. Başka proje belirten veya kök dışında bir yol isteyen istekler reddedilir.
- **Salt okunur.** İlk sürüm yalnızca proje durumu, iş listesi ve ayrıntıları, inceleme durumu ve kota özetleri için okuma araçları sunar.
- **Değişiklik yapılamaz.** İş başlatma, teslimat uygulama, inceleme onaylama, yapılandırma değiştirme, bağdaştırıcı etkinleştirme, dosya yazma ve yayımlama işlevleri sunulmaz. Bu yetkiler operatör ve Oksoko yöneticisinde kalır.
- **Maskelenmiş çıktı.** Döndürülen her şey Oksoko'nun diğer çıktılarıyla aynı sır maskeleme işleminden (`redact_secrets`) geçer. Hassas dosyalar için dışlama listesiyle eşleşen yollar (`.env`, `*.pem`, `credentials.json` ve benzerleri) hiçbir zaman döndürülmez.
- **Sınırlı kullanım.** Yanıt boyutları, liste uzunlukları ve istek sıklığı sınırlanır.

## Emin değilse engelle (fail-closed) davranışı

Herhangi bir belirsizlikte köprü isteği reddeder:

| Koşul | Sonuç |
| --- | --- |
| Köprü açıkça etkinleştirilmemiş | Başlatılmaz ve araç kaydedilmez |
| Proje kökü eksik, belirsiz veya bir Git/Oksoko projesi değil | Başlatma reddedilir |
| Bilinmeyen araç, bilinmeyen argüman veya hatalı biçimlendirilmiş istek | Hata yanıtı verilir, yan etki oluşmaz |
| İstek başka proje belirtiyor veya kök dışına çıkıyor | İstek reddedilir |
| Maskeleme veya boyut sınırı adımı başarısız | Ham veriler saklı kalır, hata döndürülür |
| Hermes bağlantıyı kesiyor veya geçersiz çerçeveler gönderiyor | Oturum kapanır, Oksoko çalışmayı sürdürür |
| Protokol sürümü uyuşmuyor | Oturum reddedilir |
| Herhangi bir iç istisna | Maskelenmiş ileti içeren hata yanıtı döner |

Yedek yol olarak yazma yetkili araç açılmaz. Gelecekte böyle bir araç eklenirse ayrı bir tasarım, her eylem için açık operatör onayı ve diğer Oksoko bağlayıcılarıyla aynı onay ve denetim yolu gerekir.

## Bağdaştırıcı ve bağlayıcı SDK'larıyla ilişkisi

- Köprü bir bağdaştırıcı **değildir**. Oksoko işleri *Hermes'e* yönlendirmediği için `AgentAdapter` gerekmez. Hermes, kota yönlendirmesinde sağlayıcı sayılmaz.
- Operatör Oksoko'nun Hermes'i çalışan ajan olarak *çağırmasını* isterse mevcut üçüncü taraf yolu kullanılır: Süreç düzeyinde yalıtılmış bir bağdaştırıcı `verify_adapter_compliance()` kontrolünden (Bağdaştırıcı SDK 1.0) geçer ve açık onayla kaydedilir. Çekirdekte değişiklik gerekmez.
- Gelecekte Hermes'e sunulacak bir yazma eylemi, o işe özel bir MCP aracı şeklinde değil, eylem sınırları ve onayı olan bir araç bağlayıcısı (Bağlayıcı SDK 1.0) olarak modellenir.

## Geliştirme kararının ölçütleri

Ancak aşağıdaki koşulların tümü sağlanırsa uygulamaya geçin:

1. Köprü standart kütüphane ve mevcut MCP sunucu koduyla kurulabilmeli, `pyproject` içine yeni bağımlılık eklenmemelidir.
2. Hermes kurulu değilken test takımı değişiklik gerektirmeden geçmeli, köprü testleri ağı kullanmadan sahte MCP istemcisiyle çalışmalıdır.
3. Salt okunurluk ve projeye bağlılık kuralları kodda uygulanmalı ve test edilmelidir. Testler, kök dışına çıkan yolları, bilinmeyen araçları, aşırı boyutu ve bağlantı kesilmesini kapsamalıdır.
4. Çekirdeğin davranışı için yönlendirmede, kotada veya bağdaştırıcı kaydında değişiklik gerekmemelidir.
5. Operatör köprüyü tek ayarla kapatabilmeli ve bu işlemden sonra geride durum kaydı kalmamalıdır.

Ölçütlerden biri karşılanmazsa öneri, köprüyü bu depoda dağıtmamak ve operatörün elle yapabileceği entegrasyonu belgelemektir.

## Açık sorular

- Mevcut MCP araçlarının hangileri salt okunur gereksinimleri şimdiden karşılıyor, hangileri için daha dar kapsamlı bir salt okunur sürüm gerekiyor?
- Etkinleştirme bayrağı, yalnızca operatörün yerel yapılandırması denetleyebilecek ve depodaki bir dosya açamayacak şekilde nerede tutulmalı?
- Hermes'in aboneliklere veya bildirimlere ihtiyacı var mı, yoksa düzenli okuma sorguları yeterli mi? Uzun ömürlü durum gerektirmediği için düzenli sorgulama tercih edilir.

## Karar

Uygulamayı erteleyin. Bu belgeyi başvuru sözleşmesi olarak koruyun. Dış geliştiriciler Bağdaştırıcı SDK 1.0 ve Bağlayıcı SDK 1.0'ı kullandıktan sonra yeniden değerlendirin.
