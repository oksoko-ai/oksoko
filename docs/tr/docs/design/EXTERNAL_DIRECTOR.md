# Dış yönetici

> Bu sayfa [İngilizce aslının](../../../design/EXTERNAL_DIRECTOR.md) çevirisidir. Fark olursa İngilizcesi geçerlidir.

> Durum (2026-12-11). İsteğe bağlı yerel iş gönderimi kullanılabilir. Aşağıdaki Linux pilotu geçmişteki denemelerin kanıtlarını kayda geçirir.

## İlk geliştirme aşaması

Yerel MCP üzerinden Claude Code, kayıtlı bir Git projesi, bir Codex abonelik profili ve tek bir salt okunur istekle başlayın. Aynı zamanda Antigravity'nin desteklediği yerel MCP istemci kurulumunu doğrulayın. İlk pilot ortak iş akışını oluşturur. İstemciden çalışan ajana giden altı yönün tamamı v0.4 kabul ölçütlerine dahildir.

## Yetkilendirme ve teslimat

- İlk pilotta yerel MCP sunucusunu tek bir projeye ve operatörün seçtiği çalışan ajan profiline bağlayın. İstemci isteği ve istek kimliğini sağlar. Operatörün yaptığı bağlama, çalışan ajanı, salt okunur kapsamı ve normal önceliği sabitler.
- Oksoko'dan iş isteme iznini proje dosyalarını okuma izninden ayırın. Başlatan istemciyi yetkili istek sahibi olarak değerlendirin. Abonelik ve kota kabulünde kullanılacak sağlayıcı kimliği, yönetilen çalışan ajan profilinden gelir.
- Proje kullanım haklarını, yetki sayaçlarını, iptali, çalışan ajan yalıtımını ve ücretlendirme kabulünü Oksoko'da tutun. Sağlayıcıyı başlatmak için ikinci bir yol eklemeden mevcut yönetilen yürütmeyi kullanın. Mevcut MCP yönetici kayıt kurallarını koruyun.
- İş gönderilmeden önce sahibi, projeyi, çalışan ajan profilini, standart biçime dönüştürülmüş isteği ve iş kimliğini kalıcı olarak kaydedin. Sözleşmeyi karşıladıkları yerlerde mevcut SQLite görev kimliğini ve iptal mekanizmalarını kullanın. Yalnızca proje ve genel bir yönetici etiketi, başka bir istemcinin işine erişmek için yeterli yetki sağlamaz.
- Yetkili sahip aynı isteği yinelerse aynı iş kimliği döner. Aynı istek kimliğiyle değişik içerik gönderilirse istek reddedilir. Kesilen istekte gönderim kanıtı belirsizse istek inceleme için saklanır. Yönetilen çalışan ajan etkinken MCP aktarımı isteklere yanıt verebilmelidir.
- Stdio oturumu değişse bile istemci yeniden bağlanıp kendi işini alabilir veya iptal edebilir. Bu erişimi kalıcı sahiplik bağıyla doğrulayın. Her işlemi asıl proje ve işle sınırlayın. İptali ancak sürecin çıktığı doğrulandıktan sonra tamamlanmış gösterin.

## Yerel bağlantı ve iş sahipliği

İsteğe bağlı `mcp-serve --external-worker <profile>` ön kontrolü, sağlayıcı süreci başlatmadan projeyi ve profili birbirine bağlar. Yerel kota gözleminin mevcut ve güncel olup olmadığını gösterir. Bu seçenek kullanılmasa da varsayılan MCP araç listesi kullanılabilir. Yönetilen gönderim, başlatmadan önce son kimlik doğrulama, kota, kapsam ve ücretlendirme kontrollerini yapar.

Deneysel bir yerel bağlantı, `--external-worker <profile>` yanında `--external-owner-key-file <path>` ayarlayarak kalıcı bir alındı için yer ayırabilir ve alındıyı tekrar alabilir. Operatör bu işe özel, rastgele üretilmiş 32 baytlık anahtarı küçük harfli 64 onaltılık karakter olarak kodlar ve proje dışında özel bir dosyaya koyar. İstemci aynı operatör anahtar dosyasıyla yeniden bağlanır. SQLite yalnızca anahtarın parmak izini ve standart biçime dönüştürülen açıklamanın özetini saklar. Alındı ayırmak hiçbir sağlayıcıyı başlatmaz ve eski MCP yazma araçlarını açmaz.

Operatör, ilgili proje ve profil için yürütmeyi yetkilendirmek üzere yerel MCP sunucusuna `--external-dispatch` ekler. İstemci bir iş ayırır, ardından iş kimliği ve eşleşen açıklamayla `oksoko_external_job_start` çağırır. İşi yalnızca bir gözetmen üstlenebilir. Mevcut kabul ve başlatma denetimlerinden geçirerek normal öncelikte tek bir yönetilen salt okunur çalışan ajan başlatır. Bu pilotta çalışan ajan için otomatik başka ajana geçiş (failover) yoktur. Yerel gözetmen ayrı bir süreçte çalışır, gönderimden önce işi üstlendiğini teyit eder ve istemci stdio'yu kapatsa da çalışmayı sürdürür. Üstlenme kesintiye uğramış ve yürütme belirsiz kalmışsa yeniden başlatılmadan incelemeye açık tutulur.

`oksoko_external_job_receipt` durumu, iş kimliğini, varsa bağlantılı görevi ve yetkili başlatma sayısını, tamamlandığında da boyutu sınırlanmış sonucu döndürür. `oksoko_external_job_cancel`, çalışan ajan oluşturulmadan önce ayrılan işi iptal eder. Görev bağlandıktan sonra ise yönetilen iptali kullanır. Bu durumda iptali bildirmeden önce süreç grubunun çıktığını doğrular. Aynı sahip, sonucu almak veya işi iptal etmek için yeni bir bağlantı açabilir.

Güncel veritabanı şema 7 kullanır. Provayı geçici durumla veya mevcut durumun bir kopyasıyla yapın. [Yükseltme ve geri alma kılavuzunu](../INSTALLATION.md#v03x-sürümünden-yükseltme-ve-geri-alma) izleyin.

## Linux pilotunun sonuçları

Pilot, 2026-12-04 tarihinde v0.3.1'in şema 5 veritabanıyla kaydedildi. Gözlemler o kuruluma aittir.

İlk canlı denemede Claude Code 2.1.334 üzerinden alındı araçlarına erişildi. Çalışan ajan başlatılmadan stdio süreci sona erdi. Bekleyen alındı sıfır yetkili başlatmayla inceleme gerektirdi. Bu durum süreç ömrüne bağımlılığı ortaya çıkardı. Yalıtılmış projenin eskimiş kullanım hakkı uzlaştırıldı.

Gözetmen ayrıldıktan sonra Claude Code 2.1.334, Codex CLI 0.172.0 ve onaylı bir Codex abonelik profiliyle salt okunur bir iş başlattı. Ön kontrol, %20 ayrılmış kotaya karşılık %99 kalan Codex kotası gözlemledi. İş beklerken istemci ilk turunu kapattı. Sürdürülen Claude konuşması, tamamlanan sonucu README başvurusu, kullanılan profil ve kota havuzuyla birlikte aldı. Açıkça istenen yeniden yürütmeden sonra tam bir yetkili çalışan ajan başlatması kayıtlı kaldı. Herkese açık README test verisi, Git indeksi ve HEAD değişmedi. Etkin proje kullanım hakkı kalmadı.

Linux test makinesinde altı yön de yerel istemcileri kullanarak salt okunur bir isteği tamamladı. Sonuç başlatan konuşmaya ulaştı. Test projesinin izlenen içeriği, Git indeksi, HEAD ve temiz durumu korundu. Farklı MCP bağlantılarından yapılan her tekrar, tek bir yetkili çalışan ajan başlatmasıyla asıl alındıyı döndürdü.

| Başlatan istemci | Yönetilen çalışan ajan | Tamamlanma | İptal |
|---|---|---|---|
| Claude Code | Codex profili | Tamamlandı | İptal edildi |
| Claude Code | Antigravity profili | Tamamlandı | İptal edildi |
| Codex | Claude Code profili | Tamamlandı | İptal edildi |
| Codex | Antigravity profili | Tamamlandı | İptal edildi |
| Antigravity ACP | Claude Code profili | Tamamlandı | İptal edildi |
| Antigravity ACP | Codex profili | Tamamlandı | İptal edildi |

Her iptalde yetkili bağlantı, çalışan ajanın süreç grubunu çalışır durumda gördükten sonra iptal istedi. Bağlantı `canceled` döndürmeden önce grup kapandı. Başlatan konuşma son durumu aldı. Gönderim tekrarlanınca yetkili başlatma sayısı birde kaldı. Her test projesinin ilk içeriği korundu ve projenin kullanım hakkı bırakıldı.

Çalışmalarda, mevcut yerel abonelik oturumlarına bağlı yeni Oksoko durumu kullanıldı. Bu test düzeneklerinde Claude çalışan ajanının kota ölçümü yoktu ve kota bilinmiyor olarak bildirildi. Pilot mevcut kabul ilkesini korudu ve normal öncelik kullandı. İlk Codex istemci testlerinde aracın onay ilkesi çağrıları yer ayırmadan önce durdurdu. Başarılı çalışmalarda yalnızca gereken Oksoko MCP araçlarına ilgili istemci oturumunda onay verildi.

## Antigravity istemci kontrolü

Antigravity CLI 1.5.24, üretilen yerel stdio girdisini geçici bir profilde `agy mcp add` ile kaydetti. `agy mcp list` girdiyi o profilin `.gemini/config/mcp_config.json` dosyasında buldu. Önceki çalışma alanı dosyası yoklamasında girdi listelenmemişti. Antigravity'den başlatılan canlı çağrılar yerel `agy acp` aktarımını kullandı. Oksoko'nun stdio sunucusu `session/new` ile geçirildi ve onay pilotta kullanılan üç iş aracıyla sınırlandı. Etkileşimli oturumda çalışma alanı dosyasından keşif henüz doğrulanmadı.

[Antigravity MCP yapılandırması](https://antigravity.google/docs/cli/mcp/) ·
[Antigravity ACP aktarımı](https://antigravity.google/docs/cli/acp/)

## Ortak iş akışlarının giriş noktaları

CLI ve yerel MCP, Analiz, Otomatik, Ortak yanıt, Eleştirel inceleme, Yanıtları karşılaştır, Arka planda inceleme ve Zamanlanmış iş kiplerinde panelin iş hizmetini çağırır. Kip doğrulaması, proje ve hesap izinleri, kota kontrolleri, iptal ve sonuç işleme ortaktır. Zamanlanmış her iş için içerik özetine açık onay gerekir. Uçtan uca test düzeneği her kipi panel, CLI ve MCP üzerinden gönderip tamamladı. Her kipte üç arayüz de aynı girdiler ve test sağlayıcılarıyla aynı sonucu ve yürütme aşamalarını döndürdü.
