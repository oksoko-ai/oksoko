# Tasarım notu — v0.2 iş paketi 3: Telegram üzerinden birden çok işi yönetme

> Bu sayfa [İngilizce aslının](../../../archive/TELEGRAM_MULTI_JOB_CONTROL.md) çevirisidir. Fark olursa İngilizcesi geçerlidir.

> Durum (2026-12-11). Birden çok işi yönetme ve Mini App kullanılabilir. Model kullanan niyet çözümleyicisi ertelendi. [Güncel Telegram kurulumu](../USAGE.md#9-telegram-botu-isteğe-bağlı)

## 1. Sorun

İlk tasarım, birden çok proje, sağlayıcı ve hesaptaki işlere telefondan erişmeyi ele alıyordu. O sırada durum şöyleydi:

- Oksoko, terminal başına terminali meşgul eden tek bir `oksoko run` çalıştırıyordu. Hizmet, bildirim kanalı veya telefondan onay yoktu.
- Hermes (Telegram ve Kanban) ve T3 (konuşma dizileri, telefondan onay) bunun bazı bölümlerini karşılıyordu. Ancak ikisi de Oksoko'nun şu güvencelerini uygulamıyordu:
  - Kota havuzları, ayrılmış kota ve ücretli hizmete sessizce geçilmemesi,
  - Proje başına yetki sayacıyla korunan tek yönetici,
  - Yan etkiler belirsizse `needs_review`,
  - Yalnızca onay üzerine uygulanan, SHA-256 ile doğrulanmış teslimatlar.

  Bu paketin amacı bu güvenceleri telefona taşımaktır.

Kurgusal projelerle örnek (Türkçe arayüz):

> **Sahip:** "Proje A'de kayıt hatasını düzelt, bir de Proje B’nin macOS testine bak."
> **Oksoko:** "2 iş başladı: #12 Proje A · Codex Profili B · çalışıyor, #13 Oksoko · Claude · sırada." [Ayrıntı] [Durdur]
> **Oksoko:** "#12 bitti: 3 dosya değişti, testler geçti." [Değişikliği göster] [Uygula] [Reddet]
> **Oksoko:** "#13'te Claude'un kotası bitti. Codex Profili B ile devam edeyim mi?" [Evet] [Bekle]

## 2. İlkeler

1. **Komut ezberlemek gerekmez.** Sahip normal cümlelerle yazar. Karar gerektiren her iletinin üzerinde düğmeler bulunur. Eğik çizgili komutlar gizli kısayollar olarak bulunabilir ancak hiçbir zaman zorunlu değildir.
2. **İşi Oksoko yürütür.** İşler `run_managed_task` üzerinden geçer ve mevcut bağdaştırıcıları, yönlendirmeyi, kotayı, kullanım haklarını ve denetim noktalarını kullanır. Telegram yalnızca arayüzdür. Ayrı bir yürütme yolu kullanmaz.
3. **Varsayılan davranış güvenlidir.**
   - Telegram'dan gelen yazma işi yalıtılmış bir çalışan ajanla yürütülür (çalışma kopyası (worktree) ve doğrulanmış teslimat). Sahibin çalışma ağacını ancak açıkça [Uygula] seçilince değiştirir.
   - Bu pakette Telegram'dan SOLO `workspace_write` (ana çalışma ağacını doğrudan düzenleme) sunulmaz.
4. **İnsan kararı gereken işlemler insanda kalır.** Commit, push, birleştirme, dağıtıma alma ve yayımlama Telegram kapsamı dışındadır. Bunları sistem sahibi terminalden yapar.
5. **Core yalnızca standart kütüphaneyi kullanır.** Telegram Bot API'yi `urllib` ile uzun yoklama üzerinden kullanın. Webhook, açık port veya yeni bağımlılık gerekmez.

## 3. Bileşenler

| Bileşen | Görevi |
|---|---|
| `oksoko bot` hizmeti (yeni) | Uzun süre çalışan süreçtir (isteğe bağlı systemd kullanıcı birimi). Telegram'ı yoklar, iş tablosunu tutar, işleri başlatıp izler ve ileti gönderir. Her Oksoko ana dizini için kilitle korunan tek örnek çalışır. |
| İş başlatıcı | Her işi `oksoko --project <p> --json run …` alt süreci olarak başlatır (argv listesi kullanılır, asla `shell=True` kullanılmaz). CLI'nin tüm güvencelerini kullanır ve çökmeleri yalıtır. Mevcut denemelerdeki gibi PID ve başlangıç kimliğini kaydeder. |
| Zamanlayıcı | Genel sınır `max_concurrent_tasks` (varsayılan 2). **Her projede aynı anda bir iş çalışır** (tek yönetici kullanım hakkı). Diğerleri görünür bir "sırada" durumuyla bekler. Ayrı projeler paralel çalışır. |
| İzleyici | Depoyu (`tasks`, `events`, `deliverables`, kota havuzları) düzenli yoklar. Durum değişikliklerini iletilere dönüştürür: başladı, bitti, `needs_review`, `paused_quota`, başarısız, teslimat hazır. |
| Niyet çözümleyicisi | Cümleyi iş isteğine dönüştürür: proje, görev metni, isteğe bağlı ajan/hesap ve okuma veya yazma. Bkz. bölüm 4. |
| Onaylar | Düğme geri çağrıları mevcut motor işlemlerini çağırır: `apply_deliverable`, `cancel_task`, `resume_project`, devir veya alternatif seçimi. |
| Mini App (aşama 3) | Ağırlıkla okuma amaçlı küçük "İşlerim" panelidir. Standart kütüphanedeki `http.server` ile `127.0.0.1` üzerinde sunulur. `tailscale serve` erişimi yalnızca tailnet'e açar. İşlemler için yine sohbette düğmeyle onay gerekir. |

## 4. Günlük dildeki cümleleri anlama

- **Önce belirlenimci işleme.** Düğmelere basılması veya bir iş iletisine yanıt verilmesi ("#12 dur" veya iletiyi yanıtlayıp "dur" yazmak) model gerektirmez.
- **Projeyi belirleme.** Adları ve diğer adları kayıtlı projelerle eşleştirin ("Proje A" → `/path/to/project-a`). Belirsizlik varsa proje düğmeleriyle sorun.
- **Serbest metinde gerektiğinde modele başvurma.** Düşük maliyetli bir `chat_only` çalışması küçük bir JSON nesnesi döndürür: `{project, task, agent?, write: bool}`. Bot ardından onay kartını gösterir: "Proje A · Codex Profili B · değişiklik yapabilir" [Başlat] [Düzenle] [İptal]. [Başlat] seçilmeden iş başlamaz.
  - Maliyet: Her yeni istek için bir kısa model turu.
  - Model ve hesap: Bölüm 8'de belirlendi (D1).
- Durum soruları ("işler ne durumda?") model kullanmadan kayıt deposundan yanıtlanır.

## 5. İlk güvenlik tasarımı

- **Bot belirteci:** Sahip belirteci terminalden girer (`oksoko bot setup`). Belirteç, Oksoko yapılandırma kökü altında `0600` izinli dosyada saklanır. Sohbete, günlüklere veya depoya yazılmaz. Diğer sırlar gibi maskelenir.
- **Kim yazabilir:** İzin listesinde sahibin Telegram kullanıcı kimliği bulunur. Yalnızca özel sohbetler işlenir, gruplar dikkate alınmaz. Bilinmeyen göndericilere yanıt verilmez ve bir denetim olayı kaydedilir.
- **Düğmeler:**
  - Geri çağrı verisi, SQLite'ta sunucu tarafındaki bir kaydı (eylem, iş, son geçerlilik zamanı, kullanıldı işareti) gösteren opak bir kimliktir.
  - Her geri çağrı tek kullanımlıktır ve süresi dolar (örneğin 24 saat).
  - Onay yalnızca gösterilen SHA-256 özetine sahip teslimatı uygular. Teslimat değişirse eski düğme geçersiz olur.
- **Gönderilen bilgiler:** Özetler, dosya adları ve test sonuçları maskelenerek iletilir. Farklar boyut sınırı içinde, yalnızca ilgili iletide [Değişikliği göster] seçilince gönderilir. Telegram sohbetleri uçtan uca şifrelenmez. Bu, belgelerde ve kurulumda belirtilmelidir.
- **Yaşam döngüsü:**
  - Telegram'dan serbest kabuk komutu çalıştırılamaz, yeni sağlayıcı veya profil eklenemez, hesapta oturum açılamaz.
  - [Durdur], `cancel_task` çağrısına karşılık gelir. Mevcut davranıştaki gibi süreç grubu sonlandırılır.
  - Hizmet yeniden başlatılınca eski denemeler mevcut yeniden başlatma mantığıyla uzlaştırılır.
- **Ayrı bot:** Başka bir hizmet bir botu zaten yokluyorsa bu iş için ayrı bot belirteci kullanın.

## 6. İletilerde hesap ve kota

- Yönlendirme mevcut MAX_QUOTA ve kimlik doğrulama profillerini (`codex`, `codex-2`, `claude`) kullanır. Her iş kartında ajan ve hesap belirtilir.
- Kota tükendiğinde mevcut `paused_quota` yolu işi bekletir. Bot sonra düğmelerle seçim ister: [Diğer hesapla devam] [Reset'i bekle].
  - Bot, aynı sağlayıcı içinde hesabı otomatik değiştirmez. Sahip düğmelerle seçer (bölüm 8, D2). `cross_account_failover` değeri `false` kalır.
- Sağlayıcılar arasında başka ajana geçiş (failover), güncel proje ilkesine ve yan etkiler için `needs_review` kurallarına uyar.

## 7. Aşamalar ve kabul ölçütleri

| Aşama | Kapsam | Kabul ölçütü |
|---|---|---|
| **3a** | `oksoko bot setup\|run`, izin listesi, normal cümle → onay kartı → işin başlaması, tamamlanma/hata bildirimleri, [Durdur], durum soruları. Aynı anda tek proje. | Sahte Telegram API testleri (ağ yok): bilinmeyen göndericinin yok sayılması, yinelenen veya süresi dolmuş geri çağrının reddi, işin yaşam döngüsü iletileri ve çökme/yeniden başlatma sonrası uzlaştırma. Canlı test: telefondan bir test projesinde tek salt okunur iş. |
| **3b** | Projeler arasında kuyruklu paralel işler, SHA-256 özetine bağlı [Uygula]/[Reddet] teslimat kartları, kota ve hesap soruları. | İki proje paralel çalışır, aynı projedeki diğer iş kuyruğa girer, yalnızca eşleşen özet uygulanır, `paused_quota` sorusu gösterilir. |
| **3c** (uygulandı) | Tailnet üzerinden Mini App "İşlerim" paneli. | Panel işleri ve kotaları listeler. Eylemler yine sohbette onay gerektirir. Çevrimdışı testler geçiyor, canlı tailnet kontrolü bekliyor. |

Her aşamada her değişiklikten sonra tam test takımı çalıştırılır (`AGENTS.md`). Yerel commit yalnızca sahibin onayıyla, push yalnızca açık onayla yapılır.

Çevrimdışı testler sahte bir başlatıcıyla 3b aşamasındaki yazma işinin başlatma argümanlarını ve teslimat incelemesini kapsar. Canlı yazma kabul testi bekliyor.

## 8. Ürün sahibinin kararları (2026-11-30)

1. **D1 — Niyet modeli:** Önce belirlenimci işleme kullanılır (düğmeler, bir işe yanıt verme ve durum soruları model gerektirmez). Yeni serbest metin isteği için o anda en fazla kotası kalan hesabın kullanılabilir en hızlı ve en ucuz modeliyle düşük akıl yürütme çabasında bir `chat_only` turu çalıştırılır. Sonuç yalnızca bir öneridir. Onay kartında [Başlat] seçilmeden iş başlamaz.
2. **D2 — Kota tükendiğinde hesap değiştirme:** Düğmelerle sorun ([Diğer hesapla devam] [Reset'i bekle]). Aynı sağlayıcıdaki diğer hesaba otomatik geçilmez. `cross_account_failover` değeri `false` kaldığı için terminal çalışmaları değişmez. İleride isteğe bağlı “sormadan geç” ayarı eklenebilir. (Hermes ve T3 kendi otomatik geçişlerini korur, bu karar onları etkilemez.)
3. **D3 — Eşzamanlılık:** Genel sınır 2'dir, `max_concurrent_tasks` ile ayarlanabilir. Her projede aynı anda tek iş çalışır, diğerleri kuyrukta bekler.
4. **D4 — Dil:** Önce Türkçe, sonra İngilizce, ardından genel çoklu dil desteği. Tüm bot metinleri baştan itibaren tek ileti kataloğunda tutulur. Kod, günlükler ve teknik belgeler İngilizce kalır (`AGENTS.md`).
