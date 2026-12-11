# Resmî durum satırından Claude kotasını okuma (ROADMAP v0.2, madde 2)

> Bu sayfa [İngilizce aslının](../../../archive/CLAUDE_QUOTA_FROM_STATUS_LINE.md) çevirisidir. Fark olursa İngilizcesi geçerlidir.

> Durum (2026-12-11). Linux ve macOS'ta uygulandı. Bu not, 2026-11-30 tarihli tasarımı kayda geçirir. [Güncel kurulum ve verinin geçerlilik süresi](../USAGE.md#isteğe-bağlı-claude-abonelik-kotası)

Amaç, Oksoko yönlendirme yaparken Claude için `unknown` yerine gerçek `5h` ve `7d` yüzdelerini kullanmaktır. Veriler yalnızca Claude Code belgelerinde tanımlanan durum satırı girdisinden gelir.

## 1. Resmî belgeler ne söylüyor?

Kaynak: <https://code.claude.com/docs/en/statusline>, okuma tarihi 2026-11-30.

Doğrulananlar:

- `settings.json` içindeki `statusLine` (`type: "command"`, `command`, isteğe bağlı `padding` ve `refreshInterval`) yerel bir komut çalıştırır. Komut stdin üzerinden bir JSON nesnesi alır. Belgelere göre durum satırı “API belirteci tüketmez”.
- `rate_limits.five_hour.used_percentage` ve `rate_limits.seven_day.used_percentage` değerleri “0 ile 100 arasında” sayılardır.
- `rate_limits.five_hour.resets_at` ve `rate_limits.seven_day.resets_at`, “Unix zaman başlangıcından itibaren saniye” cinsindendir (ISO dizesi değil, tamsayı).
- Planlar: `rate_limits` “yalnızca claude.ai Pro, Max ve Ultra aboneleri için görünür” ve “ancak oturumdaki ilk API yanıtından sonra görünür”.
- Her pencere “diğerinden bağımsız olarak eksik olabilir”. Claude Code “`resets_at` zamanı geçince pencereyi kaldırır”.
- `rate_limits.spend_limit` ayrı bir nesnedir (`used_percentage`, `resets_at`, `used_usd`, `limit_usd`, `period`). Yalnızca “Claude uygulamaları ağ geçidi arkasında” görünür (v2.1.251+, bazı alanlar v2.1.284+). Bu tasarımın kapsamı dışındadır.
- Betik oturum başlatıldığında veya sürdürüldüğünde, yeni asistan iletisinde, `/compact` sonrasında, izin veya vim kipi değiştiğinde, `refreshInterval` süresi dolduğunda ve bir pencere `resets_at` zamanına ulaştığında çalışır. Art arda güncellemeler 300 ms beklenerek birleştirilir. Yeni güncelleme, hâlâ çalışan önceki betiği iptal eder.
- Girdide hesap e-postası, OAuth belirteci veya API anahtarı alanları yoktur. `cwd`, `transcript_path`, `workspace.repo`, `session_id` ve `cost` alanları vardır. Bunları eleriz (bkz. bölüm 2).

Doğrulanmayanlar (gerçek bir kurulumda doğrulanana kadar bilinmiyor sayın):

- Team, Enterprise ve API anahtarlı planlar. Belgelerde sayılmadıkları için `rate_limits` alanının bulunmadığını varsayıyoruz.
- `rate_limits` üreten en düşük Claude Code sürümü. Yalnızca `spend_limit` için sürüm belirtilmiştir.
- Durum satırının, Oksoko'nun yönetilen işleri çalıştırdığı arayüzsüz `claude -p` kipinde çalışıp çalışmadığı. **Çalışmadığını** varsaydığımız için anlık görüntüler yalnızca sahibin etkileşimli oturumlarından gelir.
- Komutun devraldığı ortam değişkenleri (örneğin `CLAUDE_CONFIG_DIR`) ve betiğin zaman aşımı.
- Yüzdelerin hesaba mı kuruluşa mı ait olduğu. Bunları, bağlı kimlik doğrulama profilinin hesap düzeyindeki tek havuzu olarak ele alıyoruz.

## 2. Anlık görüntüyü yazan durum satırı yardımcısı

Yardımcı yalnızca standart kütüphaneyi kullanan şu giriş noktasıdır: `python3 -m oksoko claude-statusline --profile <auth_profile> [--passthrough]`.

- Oksoko, `~/.claude/settings.json` dosyasını veya profilin `CLAUDE_CONFIG_DIR` dizinini **asla düzenlemez**. `oksoko doctor` yapılandırma parçasını yazdırır. Hesap sahibi bunu eşleşen profilin ayarlarına yapıştırır. Profil kimliği açıkça geçirildiği için doğrulanmamış ortam değişkenlerine bağımlılık yoktur.
- Yardımcı, stdin'den en çok 64 KiB okuyup JSON'u ayrıştırır. Herhangi bir hatada dosyaya bir şey yazmaz, kısa bir satır gösterir ve 0 koduyla çıkar. Böylece arayüzün çalışmasını bozmaz.
- Yalnızca izin listesindeki alanları tutar. E-posta, cwd, yollar, depo, konuşma dökümü, oturum kimliği, maliyet ve `spend_limit` dahil diğer her şeyi eler:
  ```json
  {"schema": 1, "source": "claude_statusline", "auth_profile": "default",
   "written_at": "2026-11-30T12:00:00Z", "claude_version": "2.x.y",
   "windows": {"five_hour": {"used_percentage": 23.5, "resets_at": 1738425600},
               "seven_day": {"used_percentage": 41.2, "resets_at": 1738857600}}}
  ```
  `windows` boş olabilir. Boş nesne de oturumun açık olduğunu, ancak veri bulunmadığını kaydeder.
- Yol: `<state_dir>/telemetry/claude/<auth_profile>.json`. `state_dir`, `resolve_paths()` üzerinden gelir ve `OKSOKO_HOME` ayarını dikkate alır. Dizin izni `0700`, dosya izni `0600` olur. Yol sınırının aşılmasını önlemek için profil kimliği `[A-Za-z0-9_-]{1,64}` kalıbıyla doğrulanır.
- Yazma atomiktir. Aynı dizinde `tempfile.mkstemp` kullanılır, veri yazılır, `fsync` ve `os.replace` çağrılır, ardından dizine `fsync` uygulanır. Eşzamanlı oturumlarda son yazan kazanır. Her yazma eksiksiz bir anlık görüntü olduğu için bu sorun oluşturmaz.
- `--passthrough`, özgün stdin girdisini stdout'a kopyalar. Böylece kullanıcının mevcut durum satırı betiği bir boru hattında bu komuttan sonra veri kaybetmeden çalışabilir. Bayrak kullanılmazsa `5h 23% · 7d 41%` gibi kısa bir satır yazılır.
- Performans: Ağ çağrısı veya alt süreç yoktur. Tek bir küçük yazma yapılır. Python'un başlatılma süresi (yaklaşık 50 ms), 300 ms'lik bekleme süresinin oldukça altındadır.

## 3. Okuyucu: `ClaudeAdapter.probe_quota_for`

Okuyucu temel sınıfın `probe_quota_for` yöntemini geçersiz kılar. Keşif önceliğini korur: Yürütülebilir dosya yoksa `OFFLINE`, oturum açılmamışsa `AUTH_REQUIRED`, ücretlendirme `paid_api` ise abonelik ölçümü yoktur. Sonraki adımlar:

1. `<state_dir>/telemetry/claude/<auth_profile>.json` dosyasını boyut sınırıyla okuyun. Sembolik bağlantıları, sahibi kullanıcı olmayan veya gruba ya da herkese yazma izni veren dosyaları reddedin. Dosya eksikse veya ayrıştırılamıyorsa `claude_statusline:missing` kaynağıyla `UNKNOWN` döndürün.
2. Şemayı doğrulayın. Sayılar sonlu olmalı ve `0 <= used <= 100` koşulunu sağlamalıdır. `resets_at` tamsayı olmalı, `auth_profile` yoklanan profille eşleşmelidir. Her ihlal `UNKNOWN` (`claude_statusline:invalid`) verir. Aralık dışı değerler en yakın sınıra yuvarlanmaz.
3. Güncellik: `age = now - written_at`. `age < -60 s` ise saat kaymasını bildirin ve `UNKNOWN` döndürün. `age > ttl` ise `UNKNOWN` (`claude_statusline:stale`) döndürün. İlk tasarımda 300 saniye kullanılıyordu. Güncel varsayılan 1800 saniyedir ve 60–1800 saniye arasında ayarlanabilir. Eski veri **asla** kullanılabilir kota sayılmaz. Aynı havuz claude.ai üzerinden, diğer makinelerden ve durum satırının görmediği arayüzsüz çalışmalardan da tüketilebilir.
4. Pencere kuralları: `resets_at <= now` ise Claude Code gibi pencereyi kaldırın. Sıfırlama sonrası kullanım bilinmez, sıfır kabul edilmez. Aksi hâlde `QuotaWindow(name="5h"|"7d", remaining_pct=100-used, used=used, unit="percent", reset_at=<ISO from epoch>)` oluşturun.
5. `QuotaSnapshot` oluştururken `observed_at=written_at` (okuma zamanı değil, gözlem zamanı), `ttl_seconds = ttl - age` ve `source="claude_statusline"` kullanın. `quota_model=SUBSCRIPTION` olsun. `quota_pool` değerini profilden alın, `auth_profile` ve `account_scope` alanlarını profile ayarlayın.
6. Güven düzeyi:
   - `medium`: Her iki pencere de mevcut ve güncel. Veri resmî ancak pasif toplandığı için diğer kanallardaki kullanımın gerisinde kalabilir.
   - `low`: Yalnızca bir pencere mevcut. Eksik pencere bilinmeyen sayılır. Darboğaz eldeki pencereden hesaplanır, yönlendirici ayrılmış kota konusunda temkinli davranır.
   - `unknown` / `Availability.UNKNOWN`: Pencere yok veya veri eski, geçersiz ya da eksik.
   - `high` hiç kullanılmaz. Böylece `merge_quota_observation` bu verinin güven düzeyini Codex app-server verisinde olduğu gibi yükseltemez.
7. Tükenme: Herhangi bir pencerede `used >= 100` ve `resets_at > now` ise `retry_after_seconds = resets_at - now` ile `EXHAUSTED` döndürün. Bu, `paused_quota` ve `next_retry_at_iso` değerlerine kaynak olur.
8. Yetenekler: `quota_telemetry` ve `reset_time_reporting`, `PARTIAL` olur.

Canlı çalışma sinyalleriyle birleştirme: `claude -p` tarafından bildirilen gerçek kullanım sınırı hatası, ilgili pencerenin `resets_at` zamanına kadar durum satırı görüntüsünden önceliklidir.

## 4. Gizlilik ve kullanım koşulları

- Yalnızca belgelenmiş, yerel ve kullanıcının yapılandırdığı bir Claude Code arayüzü kullanılır. Ağ çağrısı, çerez kullanımı, OAuth veya anahtar zinciri okuması, `~/.claude/.credentials*` erişimi veya belgelenmemiş uç nokta (örneğin ağ trafiğinde görülen kullanım URL'leri) yoktur.
- Sırf veri toplamak için gizli etkileşimli oturum açılmaz ve `refreshInterval` zorlanmaz. Açık oturum yoksa doğru yanıt `unknown`'dır.
- Anlık görüntü iki yüzde, iki sıfırlama zamanı, Claude sürümü, profil etiketi ve zaman damgasını içerir. E-posta, belirteç, kuruluş kimliği, yol, depo veya oturum kimliği içermez. CLI, MCP ve olay günlüğü çıktıları yalnızca pencereleri gösterir.
- Kurulum isteğe bağlıdır ve elle yapılır. `statusLine` girdisi kaldırılırsa toplama durur. `oksoko` ölçüm dosyasını silebilir.

## 5. Kabul testleri (belirlenimci, standart kütüphaneden `unittest`, gerçek `claude` kullanılmaz)

Yazıcı:

1. Belgelerdeki örnek girdi tam olarak izin listesindeki anahtarları üretir. `cwd`, `transcript_path`, `session_id`, `workspace`, `cost`, `spend_limit` veya dışarıdan eklenen `email`/`token` anahtarları bulunmaz.
2. `rate_limits` veya tekil pencereler eksikse ya da değerler `null` ise `windows` boş veya kısmi olur. İstisna oluşmaz.
3. 64 KiB'ı aşan girdi, geçersiz JSON veya kökte nesne bulunmaması durumunda dosyaya yazılmaz ve süreç 0 koduyla çıkar.
4. Yazma atomiktir. Yazma ve değiştirme arasında çökme olursa önceki dosya sağlam kalır ve geride geçici dosya bırakılmaz.
5. Dosya izni `0600`, dizin izni `0700` olur. `../x`, boş kimlik ve 64 karakteri aşan profil kimlikleri reddedilir.
6. `--passthrough`, stdin'i baytı baytına döndürür.

Okuyucu:

7. Her iki pencereyi içeren güncel görüntüde `5h`/`7d` kalan yüzdesi 100 − kullanılan yüzdeye eşittir. `reset_at` ISO biçimindedir, güven düzeyi `medium` olur.
8. Tek pencere varsa güven düzeyi `low` olur. Diğer pencere için %100 kaldığı bildirilmez.
9. `written_at` geçerlilik süresinden eskiyse veya gelecekte 60 saniyeden ilerideyse `UNKNOWN` döner. Yönlendirici Claude'u `stale_or_unknown` altında listeler.
10. `resets_at <= now` olan pencere kaldırılır. Kullanım %0 sayılmaz.
11. `used = 100` ve sıfırlama gelecekteyse doğru `retry_after_seconds` değeriyle `EXHAUSTED` döner.
12. Aralık dışı değerler, NaN, sayı yerine mantıksal değer, dize biçiminde `resets_at`, eşleşmeyen profil, sembolik bağlantı veya gruba yazma izni olan dosya `UNKNOWN` verir.
13. Ücretlendirme `paid_api` ise veya kimlik doğrulanmamışsa dosya dikkate alınmaz.
14. İki profil (`default`, `claude-2`) ayrı dosyalar okur. Havuz özeti bunları ayrı tutar.
15. Claude ve Codex ölçümleri güncelse `select_provider` gerçek yüzdelere göre yönlendirir. Kararın güven düzeyi `normalized_known` olur.
16. Bir test modülün kaynak kodunda arama yaparak okuyucunun `~/.claude` altındaki yolları hiç açmadığını ve ağ çağrısı yapmadığını denetler.

Elle duman testi (sistem sahibi yapar, CI dışında): Yapılandırma parçasını bir Pro, Max veya Ultra profiline ekleyip bir ileti gönderin. `oksoko quota` ile gösterilen `5h`/`7d` değerlerinin `/usage` ile eşleştiğini kontrol edin. Ardından geçerlilik süresi dolana kadar bekleyin ve `unknown` gösterildiğini doğrulayın.
