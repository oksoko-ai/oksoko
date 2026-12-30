# Kotaya göre yönlendirme, kota rezervi ve otomatik başka ajana geçiş (failover)

> Bu sayfa [İngilizce aslının](../../../docs/QUOTA_AND_FAILOVER.md) çevirisidir. Fark olursa İngilizcesi geçerlidir.

Claude Code, OpenAI Codex ve izin listesindeki Antigravity profilleri, yönetilen işlerde başka ajana geçişe katılabilir. Bunun için projenin izni, ücretlendirme kanıtı, kullanılabilir kapasite, geçerli kullanım hakkı ve işlemin güvenle tekrarlanabilmesi gerekir. Antigravity ayrıca kullanım ve kredi denetimlerinin geçmesini ve yalıtılmış bir Git çalışma kopyası (worktree) ister.

## Kota geçmişi

Komutları kayıtlı bir projede çalıştırın. Kimliklerin yerine Oksoko’nun verdiği değerleri yazın. İş akışı komutu yerel iş kimliğini kullanır.

```bash
oksoko quota history
oksoko --json quota history TASK_ID
oksoko --json quota history COUNCIL_ID
oksoko --json work status JOB_ID --quota-history
```

İlk komut projenin son 100 denemesini gösterir. Her adaptör çağrısı yerel SQLite veritabanında ayrı izlenir. Tekrarlar, konsül aşamaları ve turnuva değerlendirmeleri buna dahildir. Ölçüm için hesap limitleri, pasif durum satırı veya kullanım bilgisi okunur. Desteklenmeyen adaptörlerde yüzde bulunmaz. Geçmiş sorgusu ajan çalıştırmaz. Ölçüm hatası engellenen bir çağrıya izin vermez. Sert kesinti, son ölçümü eksik bir kayıt bırakabilir.

`attempts` alanında görev, ana görev, profil, sağlayıcı, havuz, UTC zamanları, kaynak, tazelik sınırları ve yenilenme anları bulunur. `pools` ilişkili denemelerin ilk ve son gözlemlerini karşılaştırır. Çakışan farkları toplamaz. 5 saat, 7 gün ve 30 gün ayrı gösterilir. %90’dan %85’e düşüş `delta_pp=-5` ve `decrease_pp=5` anlamına gelir. Eşzamanlı kullanım etkili olabilir. Maliyet veya tasarruf tahmini yapılmaz. Eksik, bayat, belirsiz ya da yenilenmiş ölçümlerde ve hesap veya havuz değiştiğinde fark gösterilmeyebilir. Nedenler `signals` alanındadır. Geçmiş, ölçüm yapan sürümle başlar.

## 1. Kota verilerini karşılaştırılabilir hâle getirme

Sağlayıcıların kullanım modelleri farklıdır (`QuotaModelType`: `subscription`, `short_window`, `weekly_monthly`, `model_based`, `shared_pool`, `api_budget`, `token_based`, `local_capacity`, `unknown`). Oksoko gözlemlenen zaman pencerelerini şu alanları içeren `QuotaSnapshot` kayıtlarına dönüştürür:
- `provider`, `account_scope`, `model_scope`, `quota_pool`, `quota_model`
- `windows`: `{name, remaining_pct, used, limit, unit, reset_at}` kayıtlarının listesi
- `observed_at`, `ttl_seconds`, `source`, `confidence`
- `availability`: `available | limited | exhausted | unknown | auth_required | offline`
- `retry_after_seconds`, `error_message`

**Kesin kurallar**
- **Ortak kota havuzunu bir kez sayma.** Aynı `quota_pool` değerini kullanan profiller bağımsız kapasite olarak sayılmaz. Örneğin aynı abonelikten erişilen iki model tek havuzu paylaşabilir. Bir profil ortak havuzun kotasını tükettiğinde aynı havuzdaki diğer profiller de kotası tükenmiş olarak işaretlenir ve başka ajana geçiş için değerlendirilmez.
- Oksoko, A sağlayıcısındaki %1 ile B sağlayıcısındaki %1’i mutlak token sayısı bakımından eşit saymaz. Bunlar ortak ölçeğe getirilmiş kullanılabilirlik tahminleridir. Yönlendirme gerekçesi bunu açıkça belirtir.
- `unknown` veya `stale` durumundaki kota **asla** sınırsız (`100%`) ya da tükenmiş (`0%`) sayılmaz.
- Birden fazla etkin pencere varsa kullanılabilir kapasiteyi **en düşük kalan oran** (`min(remaining_pct)`) belirler. Örneğin beş saatlik pencerede %80, yedi günlük pencerede %12 kalmışsa %12 esas alınır.
- **Yetenek ve etkinlik denetimi.** Devre dışı bağdaştırıcılar ve gerekli yeteneği bulunmayanlar otomatik olarak elenir. Örneğin yöneticiler için `director_capable`, `workspace_write` için `file_editing` gerekir.

## 2. `SMART_ROUTING`, `MAX_QUOTA` ve kota rezervi

Yeni kurulumlar ve yeni projeler için temiz fabrika varsayılanı `SMART_ROUTING`’tir (mevcut kurulumlar ve projeler açık politikalarını korur). Yeni projelerin varsayılanı için `oksoko config --global-routing-policy POLICY`, geçerli proje için `oksoko config --routing-policy POLICY` ve her ikisini (`global_routing_policy` ile `project_routing_policy`) görmek için `oksoko config --show` kullanın.

`SMART_ROUTING` altında doğrudan CLI ve TEAM çalıştırmaları, rol başına uyumlu model ve eforlar için `AUTO` ile aynı doğrulanmış geçmiş kuralını kullanır; açık seçenekler ve kayıtlı proje tercihleri önceliklidir. Son 60 günde 3'ten az karşılaştırılabilir doğrulanmış sonuç varsa yönlendirme kotaya dayalı seçime (`MAX_QUOTA`) ve varsayılanlara döner. Planlanan ve bildirilen seçimler ayrı tutulur.

`MAX_QUOTA` altında (veya kota yedeği olarak):
1. Yalnızca şu koşulları sağlayan ajanlar değerlendirilir:
   - projenin sağlayıcı izin listesinde yer alması,
   - kurulu olması ve `auth_required`, `offline` veya `exhausted` durumunda olmaması,
   - görevin izin kapsamında çalışabilmesi.
2. **Kota rezervi** uygulanır (ajan başına `reserve_pct`, varsayılan `0%`):
   - `normal` veya `low` öncelikli görevlerde `usable_pct = max(0.0, bottleneck_remaining_pct - reserve_pct)` kullanılır. `usable_pct <= 0` olduğunda ajanın kalan bütçesi rezervde tutulur ve kritik olmayan görevlerde kullanılmaz.
   - `critical` öncelikli görevlerde rezerv kullanıma açılır (`usable_pct = bottleneck_remaining_pct`).
3. Kotası **güncel ve bilinen** ajanlardan `usable_pct` değeri en yüksek olan tercih edilir. Eşitlikler şu sırayla çözülür:
   1. Daha yüksek `usable_pct`
   2. Daha erken `reset_at` (süresi dolmak üzere olan kapasite yeni pencerelerden önce kullanılır)
   3. Daha az etkin görev yükü
   4. Yapılandırılmış sağlayıcı öncelik sırası
4. **Bilinmeyen veya eski kotayla seçim.** Hiçbir ajanın güncel, bilinen kotası yoksa Oksoko, uygun `unknown`/`stale` ajanları arasından sabit öncelik sırası ve en düşük yüke göre seçim yapar. Yönlendirme gerekçesine `confidence=unknown_fallback` kaydını ekler.

## 3. Kota tükenmeden devir

Etkin yöneticinin kota ölçümleri güncel ve güvenilirse Oksoko yapılandırılabilen eşikleri değerlendirir. Varsayılan değerler şöyledir:
- **Uyarı (kullanılabilir kota `20%` kaldığında).** Bir uyarı olayı yayımlanır.
- **Bilgilendirme (kullanılabilir kota `10%` kaldığında).** `quota.proactive_soft_stop` olayı yayımlanır. Ayrı bir [kesin kota eşiği](USAGE.md#8-durum-incelemesi-ücretlendirme-ve-istem-kurtarma) iş kabulünü engelleyebilir.
- **Devir hazırlığı (kullanılabilir kota `5%` kaldığında).** Kalıcı bir kontrol noktası yazılır ve kota tamamen tükenmeden en yüksek kapasiteli uygun ajana devir başlatılır.

Ölçüm durumu `unknown` olduğunda Oksoko düzenli kontrol noktalarına ve ortaya çıkan hataların sınıflandırılmasına dayanır.

## 4. Otomatik ve güvenli biçimde başka ajana geçiş

1. **Hatayı sınıflandır.** `quota_exhausted` (istek sıklığı veya plan sınırı), `auth_required`, `network_error` ve `tool_error` durumlarından ayırt edilir. Politika izin vermedikçe hatalı kimlik doğrulama ayarı nedeniyle kotaya bağlı geçiş başlatılmaz.
2. **Yeni iş göndermeyi durdur.** Hata veren oturum altında yeni alt görev başlatılması engellenir.
3. **Süreci sonlandır ve durduğunu doğrula.** Etkin süreç grubu kontrollü biçimde durdurulur (`SIGTERM` → bekleme süresi → `SIGKILL`). Başka bir sürece yazma izni verilmeden önce çıkış doğrulanır.
4. **Kullanım hakkını tek işlemde devret.** SQLite’ta projenin sürekli artan `fencing_token` değeri artırılır ve yazma hakkı devredilir. Yetkisi eskimiş yöneticilerin yazma veya görev devretme girişimleri reddedilir.
5. **Durumu ve kodu koru.** Kullanıcının değişikliklerine dokunmadan Git `HEAD` değeri, dal ve değiştirilmiş dosyalar kaydedilir. Yetki belirteciyle korunan kontrol noktası SQLite’a yazılır. Oksoko `devam.md` dosyasını yalnızca okumak için açar ve hiçbir zaman değiştirmez.
6. **Tekrarlandığında aynı sonucu veren devir paketi.** Özgün hedef, tamamlanan ve bekleyen adımlar, Git durumunun anlık görüntüsü ve kontrol noktası yeni yöneticiye iletilir. Önceki denemenin dış sistemdeki etkisi belirsizse işlem körlemesine tekrarlanmaz, `needs_review` olarak işaretlenir.
7. **Kalıcı kuyruk (`paused_quota`).** Uygun ajanların tamamı kotasını tüketmişse veya rezerv nedeniyle engelleniyorsa görev kalıcı kuyruğa alınır. `next_retry_at` değeri `reset_at` / `retry_after` bilgilerinden türetilir. Yalnızca projede `auto_resume` açıksa otomatik sürdürülür. Elle sürdürmek için `oksoko resume` kullanılır.
8. **Ücretli API’ye geçiş kapalıdır.** Yönetilen çalıştırma `allow_paid_api_fallback: false` gerektirir ve alt CLI süreçlerinin ortamından sağlayıcı API anahtarlarını çıkarır.
9. **Kotanın elle kurtarılması açık onay gerektirir.** Canlı kota ölçümü olmayan bir sağlayıcının çalışırken kotasını tükettiğine dair kayıtlar, sırf TTL veya sıfırlama zamanı doldu diye temizlenmez. Operatör kurtarmayı `oksoko quota recover <provider> --confirm` ile onaylar. Canlı ölçüm hâlâ tükenme bildiriyorsa komut isteği reddeder. Kurtarma başarılı olursa ortak kota havuzları ve rezervler korunur ve kesin değeri bilinmeyen kota `unknown` olarak kaydedilir.

Bir iş adımı veya TEAM çalışanı sonuç döndürmeden kota sınırına ulaşırsa otomatik ajan geçişi o adımı veya alt görevi uygun bir ajana devredebilir. Her alternatif, yapılandırılan yeniden deneme bütçesi içinde, çalıştırma başına en fazla bir kez denenir. Yönlendirme sağlayıcı izinlerini, hesap ayarlarını, kota rezervlerini ve eşiklerini, ayrıca ücretlendirme kurallarını uygular. Otomatik geçiş açıldığında başka bir uygun ajan devralabilecekse duraklatma nedeni bunu belirtir. Deneme geçmişi her ajanı ve durma nedenini kaydeder.
