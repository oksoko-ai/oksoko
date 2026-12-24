# Değişiklik günlüğü

> Bu sayfa [İngilizce aslının](../../CHANGELOG.md) çevirisidir. Fark olursa İngilizcesi geçerlidir.

Oksoko'daki önemli değişiklikler burada kaydedilir.

## [0.8.6]

- Yeni başlatılmış ve sahipliği doğrulanmış durum dizinlerinde `oksoko mcp-serve --multi-project --read-only` artık `state.db` oluşmadan başlayabilir. `oksoko_projects` diske yazmadan `{"projects": []}` döndürür. Proje kaydından sonra sunucu gerektiğinde `lstat` ile sembolik ve sabit bağlantıları reddeder ve veritabanını salt okunur açar. Dizin yoksa veya kullanıcıya ait değilse erişim reddedilir. Tek projeli MCP, yazma ve iş akışı kipleri ile `acp-serve` geçerli durum olmadan çalışmaz.
- Önceki oturumları hatırlamayan bir yapay zekâyla yapılan temiz kurulum testinin ardından `AI_INSTALL.md` her iki dilde güncellendi. `README.md` ve `AI_INSTALL.md` doğrudan okunur, `/tmp` altında klon bırakılmaz ve salt okunur MCP'de tek proje için 5, çoklu proje için 6 araç (`oksoko_projects` dahil) doğrulanır.
- `tests/test_v086_multiproject_mcp_empty_state.py` regresyon testlerine ve Windows CI kapsamına eklendi.

## [0.8.5]

- `README.md`, `docs/tr/README.md` ve `AI_INSTALL.md` belgeleri deterministik ve simetrik EN/TR yapay zekâ destekli kurulum kılavuzuna dönüştürüldü: CLI bloklarının üstünde asistana doğrudan yönlendirme notu, Adım 0 salt okunur inceleme ve varsayılan kalıcı klasör (`~/oksoko` / `%USERPROFILE%\oksoko`), son kararlı sürüm etiketi kılavuzu, amaca göre kurucu tablosu (`--linux-panel`, `--macos-panel`, `-OpenPanel` / `-InstallServices`), tek varsayılan `oksoko integrate --audit` / `--apply --skip-blocked` / `--confirm` akışı, yalnızca AI istemcisi seçildiğinde geçici Panel oturum açma akışı, mutlak sarmalayıcı yolu notu ve yeni oturum/yeniden başlatma doğrulaması eklendi.
- `skills/oksoko/SKILL.md`, paket içi kopyası ve `docs/tr/skills/oksoko/SKILL.tr.md` (temiz, tek dilli Türkçe karşılık); `--skip-blocked`, yalnızca Oksoko girdisini geri alan MCP rollback (`restore_entry`), yeni oturum doğrulaması ve gerçek arayüz oturum açma düğmesi adlarıyla (`One-click Sign In ↗` / `Tek Tıkla Oturum Aç ↗`) eşitlendi.
- `docs/tr/docs/USAGE.md`, `docs/tr/docs/INSTALLATION.md`, `docs/tr/KNOWN_LIMITATIONS.md`, `docs/tr/docs/ADAPTERS.md`, `docs/tr/ROADMAP.md` ve `docs/tr/docs/SECURITY.md` İngilizce asıllarıyla eşitlendi; `docs/INSTALLATION.md` içindeki eski şema geçiş bölümleri ve `KNOWN_LIMITATIONS.md` içindeki sürüm bazlı bölümler sadeleştirilip birleştirildi.
- Etkin Markdown belgelerindeki eski sürüm niteleyicileri ve kırık çapalar temizlendi (`AGENTS.md`, `CONTRIBUTING.md`, `docs/BRAND.md`, `docs/PRODUCT_VISION.md`, `docs/QUOTA_AND_FAILOVER.md`, `docs/RELEASE_V1_CHECKLIST.md`, `docs/CLAUDE_DIAGNOSTICS.md`, `docs/PANEL_API_V076.md`, `docs/ARCHITECTURE.md`, `docs/design/EXTERNAL_DIRECTOR.md` ve Türkçe karşılıkları).
- Etkin Markdown görece bağlantılarını, GitHub uyumlu çapaları, yapay zekâ destekli kurulum kılavuzu bütünlüğünü, Skill eşliğini ve EN/TR sürüm uyumunu doğrulayan `tests/test_v085_docs_and_ai_install.py` eklendi.

## [0.8.4]

- Panel aynı anda kayıt yaparken yönetilen çalışan denetimi, komutu `Cannot verify managed worker status` hatasıyla reddetmek yerine yeniden denenir. Bir saniye içinde durulmayan veritabanı yine reddedilir. `state.db` regular dosya değilse, `st_nlink != 1` ise veya `lstat` başarısız olursa beklemeden fail-closed reddedilir.
- Claude Code'un Opus, Sonnet, Fable, kullanım kredisi, aylık ve kuruluş limitleri `quota_exhausted` olarak tanınır. İpucu veya `progress saved` ile biten bildirimler de buna dahildir. `api_error_status` 429 değeri de okunur.
- İstemci aynı dosyaya kendi ayarlarını kaydettikten sonra da MCP güncellemesi geri alınabilir. `oksoko integrate --rollback` yalnızca Oksoko girdisini geri yükler; bu girdi değiştiyse yine reddeder.
- Engellenen dosyaları olan istemci profillerini atomik olarak atlamak için isteğe bağlı `oksoko integrate --apply --skip-blocked` eklendi. Varsayılan fail-closed davranış korunur ve engellenen sahip anahtarı asla atlanmaz. Varsayılan `apply` profil nedeniyle engellendiğinde `blocked_profiles`, `eligible_profiles` ve yönlendirme ipucu döner.
- `GET /api/update` yanıtına salt okunur ve yalnızca sayım içeren `client_integrations` özeti eklendi. Panel Ayarları ekranı, güncel ve servis yönetimli kurulumlar dahil güncelleme öncesinde Skill/MCP inceleme ve engellenen dosya uyarılarını (EN/TR) gösterir.
- Linux foreground fallback (`oksoko.desktop`) ve macOS LaunchAgent yeniden kurulumlarında açık `OKSOKO_HOME` ve `XDG_*` durum yolları korunur; `oksoko web open` kabukta belirtilmemişse sabitlenmiş panel ortamını okur ve `update_install.py` isteğe bağlı `# OKSOKO-DESKTOP-DATA=` sarmalayıcı üst verisiyle uyumlu kalır.
- Çalışma alanı bellek çakışma algılaması ve geçmiş saklaması (`DB2`), giriş/proje başı deterministik sınırlar, önce eski (stale) bekleyen satırların temizlenmesi, eski taramalarda öncelik sırasının korunması ve etkin `keep_left`/`keep_right` bastırma kayıtlarının asla silinmemesiyle sınırlandı.

## [0.8.3]

- **Panel ve kota tanıları.** `seat_scope_unverified` kota çelişkisi nedeniyle uygun aday kalmadığında `explain_route` üst düzey `reason` alanı senkronlanır; `/api/agents/status` önbellekteki `codex_quota_conflict` ve `codex_quota_seat_scope_unverified` bayraklarını döner ve v0.8 Ajanlar görünümü çelişki uyarısını gösterir.
- **`v0.8.2` denetim takip maddeleri.** Yapısal JSON `Retry-After` içermeyen Claude kota retlerinde `stderr` `Retry-After` ipucuna düşülür (`P2-1`); `agents.js` içinde `signInAllowRouting` yalnızca `flow.code === "not_allowed"` durumuna daraltılır (`P2-2`); `_windows.py` paylaşılan dizin sahiplik listesinde `OWNER_RIGHTS_SID` hariç tutulur (`Low-3`); kullanılmayan `remove_provider_from_project_allowlists()` kaldırılır (`Low-4`); `test_v076_campaign*` geçici dizinleri `umask 0002` uyumu için `0o700` ile oluşturulur.
- **Güvenli istemci entegrasyonu ve yükseltme denetimi.** `client_integrations._prepare()` okunamayan veya sembolik bağ olan Skill, MCP ve sahip anahtarı dosyalarını fail-closed `blocked` olarak raporlar. Salt okunur `summarize_upgrade_integrations()` eklendi; `update_install`, CLI `update apply`, `interactive_update`, `scripts/install.sh` ve Ayarlar güncelleme ekranı yükseltme sonrasında `oksoko integrate --audit` önerisi gösterir.
- **Sahip süreç kapanış tanıları (`HANDOVER-07`).** SQLite şema 9 korunarak sınırlı ve maskelenmiş `recovery.owner_termination_diagnostic` olayları eklenir; sahip süreç canlılık/çıkış kanıtı adaptör makbuzundan ayrı tutulur ve `StateStore.get_task_owner_diagnostics()` ile `OksokoEngine.get_task_status()` üzerinden sunulur.
- **Profil bazlı CLI ve yardımcı uyumluluğu (`Q08`).** `src/oksoko/adapters/install_fingerprint.py` ile durum tabanlı ikili/yardımcı kimlik doğrulaması (`O_NOFOLLOW`/`O_NONBLOCK`/`O_BINARY`), maskelenmiş tanılar ve sınırlı LRU `InstallCompatibilityCache` eklendi. `AdapterRegistry` keşfi profil bazlı parmak izine bağlanır; eksik/çalıştırılamaz zorunlu Codex yardımcılarında gönderim engellenir ve aynı sürümlü ikili/yardımcı değişikliklerinde yalnızca etkilenen profil geçersiz kılınır.

## [0.8.2]

- Windows’ta ev dizininin sahibi `SYSTEM` veya `Administrators` olduğunda `oksoko integrate --audit` tamamlanır. Başka bir kullanıcıya ait dosyalar yine reddedilir. Denetim, reddedilen istemci dosyasını kendi satırında nedeniyle bildirir.
- Windows panel erişim anahtarı özel Oksoko durum dizininde tutulur. `oksoko web pair`, atladığı anahtar dosyasının nedenini açıklar ve canlı panel `state.db` veritabanını WAL modunda açık tutarken de sorunsuz çalışır (yönetilen işçiler hâlâ reddedilir).
- Kullanılabilir yanıt vermeyen çalıştırmalar başarılı görünmez. Salt okunur işler hata, doğrulanmış değişikliği olmayan yazma işleri inceleme durumuna geçer.
- Seçilen efor çalışanlara iletilir. `run --delegate-effort` eklendi. İstenen, planlanan ve bildirilen efor, sağlayıcı varsayılanı dahil ayrı gösterilir.
- Çakışan sağlayıcı ayarlarının yalnızca adı (örneğin `notify`) gösterilir, değeri gösterilmez. Panel, CLI yardımı ve Skill; ayrı kopya için TEAM çalışanlarının kullanıldığını, SOLO kipinin kayıtlı klasöre yazdığını ve ajanların kendiliğinden commit oluşturmadığını açıklar.
- Bekleyen bir teslimat `oksoko deliverables discard` veya panel önizlemesindeki **Reddet** düğmesiyle reddedilebilir. Proje dosyaları ve hazırlanan dosyalar değişmez.
- Ana menüdeki bölümün adı **Tüm işler**, proje sekmesinin adı **Proje işleri** oldu.
- Silinen kimlik profilleri genel `allowed_providers` listesinden temizlenir ve yönlendirme güncellemelerinde kayıtlı eski/yetim kimlikler geçerli ajan onayını engellemeden ayıklanır. Oturumu yeni açılan ancak yönlendirmeye kapalı profillerde diyalog yanıltıcı hata yerine açık yönlendirme izni rehberi gösterir.
- Claude’un yerel `rate_limit` / harcama limiti terminal retleri (yapısal hata kodu olsun ya da olmasın) `quota_exhausted` olarak sınıflandırılır; kimlik/politika önceliği, başlamış yazmalar için inceleme zorunluluğu ve bilinmeyen sayısal kota korunur (`TD-07`).
- `oksoko integrate` ve `oksoko rebind` sertleştirildi: birbirini dışlayan kip bayrakları, `PATH`’te `oksoko` yoksa mutlak sabit başlatıcı, `0o600` sahip anahtarı izin hizalaması ve sembolik bağ döngülerinde temiz hata raporlaması eklendi.

## [0.8.1]

- Çok projeli güvenli MCP (`oksoko mcp-serve --multi-project`, `oksoko_projects` keşfi, açık proje seçimi, proje bazlı İz izolasyonu ve uydurma olmadan görev atıfı).
- `ENV1` proje dizini kimliği uyuşmazlığı için salt okunur önizlemeli ve atomik `oksoko rebind [--confirm]` kurtarması (`project_id`, görevler, kontrol noktaları ve kirli çalışma ağacı korunur).
- Codex kullanıcı oturumlarında aktif MCP desteği (`NativeContext`), yönetilen Codex işçilerinde `-c mcp_servers={}` izolasyonu korunarak.
- Kayıtlı istemcilerde Skill ve MCP uyumluluk denetimi, yedekli güncelleme ve geri alma (`oksoko integrate --audit`, `--apply --confirm`, `--rollback <id> --confirm`).
- Panelde görev kabulü öncesinde başarısız olan geçici `web-...` kimlikleri için kırık İz bağlantıları gizlendi.

## [0.8.0]

- Panelde Çalış, İşler, Projeler, Ajanlar ve Ayarlar görünümleri. Proje incelemesi ve değişiklik hazırlığı ayrı yetkilerle gönderilir.
- İşler görünümünde proje filtreleri, teslimat ve konsül kararları. Konsül kararı güncel sürüme, teslimat onayı incelenen pakete bağlıdır.
- Amaca göre kurulum, yerel Skill ve izinli MCP bağlantısı. Görev kayıtlarında istenen, planlanan ve raporlanan değerler ayrı gösterilir.

## [0.7.12]

Yerel bakım adayı. [Sürüm notları](../../CHANGELOG.md#0712).

## [0.7.11]

Yerel bakım adayı. v0.7.10 veritabanları şema 9 kullanır.

- **Konsül incelemesi.** Yeni ikinci tur istekleri, ardışık raporları görev bayt sınırı içinde paketler ve her kaynaktan doğrulanabilir alıntı ister. Eksik değerlendirme başkan sentezinden önce durur. Hedefli kurtarma önceki yanıtı denetler ve özgün donmuş aktarım planını korur.
- **Kota geçmişi.** Havuz raporu ara gözlemlerde kapsam değişikliklerini ve pencere kesintilerini denetler. Geçersiz gözlemler eksik kanıt olarak görünür ve diğer kayıtlar okunabilir.
- **Belgeler.** Hedefli kurtarma ve şema geçişi açıklamaları İngilizce ve Türkçe güncellendi.

## [0.7.10]

Claude aboneliği tanılama sürümü. v0.7.9’dan yükseltmede SQLite şeması 9 olarak kalır.

- **Elle Claude kapasite yoklaması.** `oksoko quota check-claude <profil> --json` boş bir geçici dizinde, süre sınırıyla tek bir abonelik isteği gönderir. İsteğin kabulünü, kota reddini veya sonucun doğrulanamadığını gösterir. Claude yapılandırılmış kota verisi döndürürse bunu rapora ekler. Mevcut kota engellerini uygular ve kota kaydıyla yönlendirmeyi değiştirmez. [Claude tanılama belgesi](../../docs/CLAUDE_DIAGNOSTICS.md#manual-capacity-check)
- **Çevrimdışı doğrulama.** Ortak hesap engelleri, hesap değişikliği, çelişkili terminal çıktısı ve geçici bir çalıştırılabilir dosya ile kimlik bilgisi yalıtımı test edilir.

## [0.7.9]

Çekirdek bakım sürümü. v0.7.8’den yükseltmede SQLite şeması 9 olarak kalır.

- **Claude, Codex ve Antigravity profilleri.** Profil aynı ad ve yapılandırma klasörüyle yeniden oluşturulsa bile önceki doğrulama ve bekleyen görevlerin kayıt bağları geçersiz olur. Panel ve CLI oturum açma doğrulaması güncel kaydı kullanır. Profil silme yerel oturum dosyalarını ve tamamlanan görevlerin geçmişini korur.
- **Panel yazma işleri ve teslimat kurtarma.** Hesap kuralları tüm otomatik ajanları dışlıyorsa Panel yazma isteğini kuyruğa almadan reddeder. Bir regresyon testi ajan işi bitirdikten sonra koordinatörün kotası dolduğunda teslimatın yeniden başlatmada korunduğunu ve ajanın tekrar çalıştırılmadığını doğrular.
- **OpenCode.** Devre dışı bırakılan OpenCode için Panel ücretsiz model kataloğunu sorgulamaz. Windows CI profil akışını ve OpenCode’un çevrimdışı kurulum, seçim ve görev kabulünü sınar.

## [0.7.8]

İsteğe bağlı sağlayıcı kapsamı ve kota doğruluğu için bakım sürümü. v0.7.7’den geçişte SQLite şeması 9 olarak kalır.

- **Apple Silicon üzerinde yerel OpenCode 2.4.6 ve 2.5.1.** Oksoko, Apple Silicon üzerinde yerel ARM64 OpenCode 2.4.6 ve 2.5.1 sürümlerini `/usr/bin/sandbox-exec` (Seatbelt) ve özel bir sunucu (`--standalone`) ile çalıştırır. Yetenek denetimleri, ücretsiz model kataloğu ve her çalışan için ayrı geçici ana dizinler kullanılır; yalnızca yalıtılmış çalışma kopyası içindeki çalışma alanına yazılabilir. Proje OpenCode ayarları, eklentileri ve Git üst verileri engellenmeye devam eder. Betikler, Intel derlemeleri ve doğrulanmamış diğer 2.x sürümleri desteklenmez; `run --help` çıktısında `--pure` listelenen ayrı bir CLI (1.19.6 ile doğrulandı) `opencode_binary` ile seçilebilir. Çevrimdışı denetimler yetenek ve başlatma profili oluşturmayı ve yerel model düzeneğini kapsar; bu sürüm için fiziksel Apple Silicon doğrulaması henüz bekliyor.
- **Farklı Team/Business koltukları için Codex haftalık dahil ödenekler.** Oksoko, aynı çalışma alanındaki farklı Team ve Business koltuklarının haftalık (7 günlük) dahil ödeneklerini; güncel ve eşzamanlı Codex standart dahil kullanım sayacına ait app-server ölçümleri normal kullanıma açıkça izin veriyorsa, sağlayıcı reddi bildirmiyorsa, yüksek güvenilirlikteyse ve haftalık kalan kotada belirgin biçimde (en az 5 yüzde puanı) farklıysa ayrı tutabilir. Haftalık ödenekler, sıfırlama zamanları neredeyse aynı olsa bile ayrı kalır. Eksik, eski, belirsiz, Team/Business dışı veya reddedilen ölçümler, açıkça paylaşılan havuzlar ve diğer pencereler “emin değilse engelle” (fail-closed) kuralıyla birleşmeye devam eder; paylaşılan faturalama ve sağlayıcı bekletmeleri koltuklar arasında geçerlidir. Deterministik çevrimdışı kota ve yönlendirme testleriyle doğrulanmıştır; canlı çalışma alanı faturalama davranışı toplu bağımsız doğrulamayı bekler.

## [0.7.7]

- **Kayıtlı proje temizliği (`oksoko forget`).** Diskteki proje dosyalarına dokunmadan kayıtlı projeyi arşivleyin (`oksoko forget <proje_kimligi_veya_yolu> --confirm`, isteğe bağlı `--discard-deliverables`). Aktif görevler, kiralamalar, rezervasyonlar, doğrulanamayan talepler ve özetsiz paketler işlemi engeller. Yeniden kayıt temiz bağlamla başlar; unutulan veya çözümlenemeyen eski çalışma geçmişi `OKSOKO_WEB_PROJECT_ROOT` değişse bile yeni istemlere sızmaz. Panel temizliği hatalı etkinlik silmelerini yeniden dener ve kapanışta sınırlı süre bekler. Telegram ret ve vazgeçme kararları tam teslimat özetine bağlanır.
- **Onaylı hariç tutulan dosyaları dahil etme.** Son hazırlanmış baytlara ve kiplere bağlı sunucu üretimi onay özeti, tek tip günlük tabanlı geri yükleme makbuzları, her iki çalışma ağacında ortak korumalı blob ve kimlik bilgisi/sağlayıcı yol denetimleri, birleşik teslimat kabul kontrolleri ve Windows güvenli okuyucu desteğiyle CLI ve Panel üzerinden kontrollü dahil etme akışı.
- **TEAM DAG bağımlılıkları (`SubtaskSpec.depends_on`).** TEAM alt görevleri için başlatma öncesi döngü-denetimli bağımlılık grafiği, hazır dalların sınırlı paralel yürütülmesi ve üst görev başarısızlığı, iptali veya `needs_review` durumunda alt görevlerin otomatik engellenmesi.
- **Codex JSONL gözlemci sertleştirmesi.** Olay zarfı ve protokol açısından kritik alt ağaçlar için katı `duplicate_json_key` reddini korurken protokol dışı iç içe yüklerdeki zararsız yinelenen anahtarları değer veya gizli veri sızdırmayan güvenli yol tanılarıyla işler.
- **Yükseltme.** Yükseltmeden önce durumu yedekleyin. İlk yazılabilir açılış şema 8'den şema 9'a geçer. Geri almadan önce eşleşen yedeği geri yükleyin.

## [0.7.6]

- **Kurtarma ve devir.** Koordinatörler birden çok proje için kampanya kapsamını, kararları ve kontrol noktalarını kaydedebilir. Devirde sahiplik denetlenir. Oksoko, bağlantısı kesilen bir görevi yeniden denemeden önce kayıtlı sonuçları ve süreç durumunu kontrol eder. Belirsiz işler incelemeye bırakılır.
- **Konsül.** Bir bulguyu izlenebilir alt iddialara ayırabilir veya ilk inceleyenden tek seferlik ek açıklama isteyebilirsiniz. Karar geçmişi korunur.
- **Kota ve panel.** Eksik ölçümleri, ortak havuzları ve proje, profil, sağlayıcı ve model kırılımlarını inceleyebilirsiniz. [Proje API’leri](../PANEL_API_V076.md) kota geçmişini, konsül kararlarını, kampanya durumunu ve doğrulama kayıtlarını sunar.
- **Claude.** Panel Claude için `kod#durum` biçimini kabul eder ve gönderim hatalarını görünür tutar. [Kota tanılaması](../CLAUDE_DIAGNOSTICS.md) reddedilen ayarlarla eksik ölçümleri ayırır.
- **OpenCode.** Linux işçileri 2.5.1 sürümünde güvenilir Bubblewrap ve özel sunucu kullanır. 1.19.6 sürümünde `--pure` korunur. Ücretsiz yönlendirme için doğrulanmış yalıtım ve katalogda listelenen ücretsiz bir model gerekir.
- **Yükseltme.** [Önce durumu yedekleyin](docs/INSTALLATION.md#yükseltme-ve-geri-alma-şema-geçişleri). İlk yazılabilir açılışta şema 7’den 8’e geçilir. Geri dönüşte önceki sürümle eşleşen yedeği geri yükleyin.

## [0.7.5]

Konsül operatör kapanışı, saha güvenilirlik düzeltmeleri, Claude kota uyumluluğu ve TD-07 sinyalleri ile yerleşik OpenCode ücretsiz model yönlendirmesi.

- **Konsül operatör çözümü (`TD-03` / `RESEARCH-02` P-02).** Başkanın `merged` hedefleri artık kaydedilmiş sentezde bildirilen benzersiz üst düzey etiketleri (sonraki paketler ve yeniden denemeler dahil) kabul eder; bilinmeyen, yinelenen, kendine başvuran ve döngülü hedefler çözümsüz kalır. Teslim edilen bulguları bir kez kapatmak için revizyonlu operatör denetim kayıtlarıyla (`operator_resolutions`, `finding_decision_history`) `oksoko council resolve COUNCIL_ID FINDING --action accept|reject|merge [--target TARGET] [--rationale TEXT]` eklendi; ham raporlar ve geçmiş korunur. Eksik kanıt ve eksik `--fix` denetimi tamamlanmayı hâlâ engeller.
- **SQLite yazma kilidi çekişmesi (`FIELD-V073-01`).** `StateStore.transaction()` artık yalnızca bağlantı kurulumu, `PRAGMA busy_timeout` ve `BEGIN IMMEDIATE` alma aşamasını sınırlı, jitter’lı üstel geri çekilmeyle yeniden dener (varsayılan 30 sn bütçe; açık heartbeat zaman aşımında en az 2 sn taban). İşlem gövdesi hiçbir zaman yinelenmez, geri alma hataları asıl hatayı gizlemez ve bekleme öncesi bağlantılar kapatılır.
- **Kurulum sahibinin `HOME` ve XDG çözümü (`FIELD-V073-02`).** Yönetilen POSIX sarmalayıcısı kurulum sahibini kaydetmeye devam eder; alt kabuk `HOME` değerini değiştirdiğinde veya kaldırdığında `resolve_paths()` kayıtlı sahip ev dizinini tek seferlik bir stderr uyarısıyla geri getirir; açık `OKSOKO_HOME` veya `XDG_*` ayarları her zaman önceliklidir. Linux MCP tümleştirme parçaları artık sahibin mutlak XDG köklerini sabitler.
- **Esnek Claude durum satırı kotası.** `oksoko claude-statusline`, `used_percentage` yoksa `utilization` alanını yedek olarak kabul eder, saat dilimi içeren ISO 8601 `resets_at` değerlerini kabul edip şema 1 dönem biçimine normalize eder, saat dilimsiz veya aşırı zaman damgalarını reddeder ve her pencereyi bağımsız ayrıştırır; geçerli bir pencere bozuk kardeşi yüzünden artık kaybolmaz. İki alan da geçerliyse `used_percentage` kazanır.
- **Pasif Claude `rate_limit_event` pilotu (`RESEARCH-02` R2-F-04).** Claude `stream-json` `rate_limit_event` kayıtları için sıkı bir saf ayrıştırıcı ve sınırlı gözlemci eklendi (`allowed`, `allowed_warning`, `rejected`; bilinen `5h`/`7d` pencereleri; isteğe bağlı açık kullanım ve sıfırlama, asla uydurulmaz). `OKSOKO_CLAUDE_STREAM_JSON_PILOT=1` ayarı yönetilen Claude çalıştırmalarını `--output-format stream-json --verbose` kipine geçirir; gözlemci terminal sonucu çıkarır ve normalize edilmiş gözlemleri eşleşen profil için mevcut özel atomik durum satırı ölçümüne yazar. Varsayılan çağrı `--output-format json` olarak kalır; OAuth/Keychain erişimi veya kullanım ağı çağrısı eklenmez.
- **TD-07 kota kabul tamponu ve tur içi sinyaller.** Yazma ve yüksek eforlu başlatmalar, kullanılabilir kota görünür kabul payı içindeyken bilgilendirme amaçlı `quota.acceptance_buffer_warning` olayı yayar; mevcut sert eşik reddi değişmez. Kalp atışı iş parçacığı artık önbellekteki veya kayıtlı kota ölçümlerini değerlendirir ve her eşik için deneme başına bir kez `quota.mid_turn_warning`, `quota.mid_turn_soft_stop` ve `quota.mid_turn_threshold` olaylarını yayar. Tur içinde sert eşik aşımı `stopped: false` kaydeder ve etkin sağlayıcı turunu sonlandırmaz; sağlayıcı sınırları geçerlidir.
- **OpenCode canlı ücretsiz model kataloğu, yönlendirme, sabitleme ve panel durumu (`FEAT-03`).** Yerleşik `opencode` bağdaştırıcısı canlı ücretsiz model listesini (`opencode models`) keşfeder, proje izin verdiğinde yönetici, çalışan ajan veya konsül üyesi olarak otomatik yönlendirilir ve genel `opencode_model` sabitlemesini destekler (`default` veya listelenen `opencode/*-free` model). Otomatik seçim modelleri görev türü ve role göre özel doğrulanmış geçmişle sıralar (`opencode-model-history.json`, en fazla 512 kayıt) ve araç kullanımı ya da asistan metninden önce doğrulanmış başka ücretsiz modele en fazla bir erken yapılandırılmış geçiş yapar; hiçbir zaman ücretli model seçmez, açıkça istenen modeli yeniden denemez ve iş başladıktan sonra tekrar denemez. Panel `/api/agents/opencode/models` GET/POST uç noktası ile **Ajanlar** kartı durum/sabitleme denetimleri eklendi. README ve ADAPTERS belgeleri güncellendi.

## [0.7.3]

Salt okunur bağımsız denetim izolasyonu (`TD-02`), denetçi geçici dizin ön kontrolü ve 2. tur `DISSENT`/`CHANGED` JSON dokümantasyonu (`DOC-V072-01`).

- **İzole salt-okunur doğrulama (`TD-02`).** `ProcessRunner` (`os_readonly_sandbox=True`) içine isteğe bağlı özel `0700` RAM-tabanlı `--tmpfs /tmp` (`sandbox_writable_tmpfs`), `--unshare-net` (`sandbox_unshare_net`) ve `cwd` `/tmp` altındaysa otomatik salt-okunur yeniden bağlama eklendi. Sağlayıcı CLI kum havuzlarını gevşetmeden çevrimdışı test komutlarını salt-okunur kaynak ağacı üzerinde çalıştırıp tahrifata dayanıklı JSON makbuzu (`head_sha`, `pre_tree_sha256 == post_tree_sha256`, maskelenmiş çıktı, `receipt_sha256`) üreten ve kaynak değişikliğinde fail-closed (`exit 2`) duran `oksoko verify-readonly` (`src/oksoko/verify_readonly.py`) eklendi.
- **Denetçi geçici dizin ön kontrolü.** Denetim öncesinde gerçek `tempfile.TemporaryDirectory()` + dosya yazma yoklaması yapan ve bilinen sağlayıcı kum havuzu kısıtlarını (`claude --permission-mode plan`, `codex -s read-only`) bildiren `oksoko verify-readonly --check-tempdir [--provider AD]` eklendi.
- **Belgeler (`DOC-V072-01`).** `docs/USAGE.md` ve `docs/tr/docs/USAGE.md` içine eksiksiz 2. tur `DISSENT`/`CHANGED` JSON örnekleri (`sources: ["r1-2"]` rapor kimlikleri) ile `oksoko verify-readonly` kullanımı eklendi; `KNOWN_LIMITATIONS.md` (EN/TR) güncellendi.

## [0.7.2]

Canlı saha güvenilirliği, test kararlılığı ve operasyonel dayanıklılık düzeltmeleri.

- **Canlı saha güvenilirliği.** `CodexTurnEvidence` JSONL ayrıştırması sağlamlaştırıldı; gizli bilgi içermeyen güvenli ayrıştırma tanılaması eklendi (`V072-RUNTIME-001`). Başkan sentezi art arda 2 `parse_error` sonrasında durur, kısmi kararları korur ve `--fix` komutunu engeller (`V072-RUNTIME-002`). `FEAT-01` `quota_history` kullanımı bayat eş koltuğa değil bağımsız koltuk havuzlarına atfeder (`V072-QUOTA-001`). Saklama temizliği `outcome='running'` kayıtlarını korur (`V072-QUOTA-002`).
- **Test kararlılığı ve CI.** Doğrusal gizleme testi eşlenmiş medyan ısınmasıyla kararlı hale getirildi (`V072-TEST-001`). Yoklama zaman aşımı testi belirleyici ve atomik pgid yayımı kullanır (`V072-TEST-002`). `_trusted_tool_path` güvenli tanı iletileri verir ve 4 kipli (`0700`/`1777`/`0775`/`0777`) testlerle kapsanır (`V072-SEC-002`). GitHub Actions Node 24’e geçti (`actions/checkout@v7`, `actions/setup-python@v7`); Windows test dilimi kapsam koruması 7/7 CI matrisini korur (`V072-CI-001`).
- **Operasyonel dayanıklılık.** `oksoko council retry --retry-held <üye>`, güvenli salt okunur 2. tur eksik değerlendirmeleri için açık operatör onayıdır; varsayılan `held` koruması değişmedi (`V072-RUNTIME-003`). Kalp atışı çekişmesinde süre dolarsa `lease_lost` ile güvenli şekilde durulur (`V072-RUNTIME-004`). Salt okunur işçi istemlerinden kullanılamayan `oksoko report` ipucu çıkarıldı (`V072-RUNTIME-005`).
- **Belgeler.** TD-02 (salt okunur denetçi kısıtları ve önerilen bağımsız doğrulama kanıtı), `--retry-held` ve `quota history` sınırları belgelendi.

## [0.7.1]

Güvenilirlik ve belgeler için yerel sürüm adayı. Proje kapsamlı kota geçmişi, konsül sonuç denetimi, dizinli ikinci tur, sağlayıcı tanılaması, görev kimliğiyle sorgulama ve iki dilde kurulum rehberi eklendi. Panel tasarımı ve kota görünümü v0.8.0’a bırakıldı.

## [0.7.0]

Görev devrinde kontrol noktaları, konsülde bulgu takibi, denetim kanıtları ve gizlilik kontrolleri geliştirildi. Ayrıntılar için [İngilizce değişiklik günlüğüne](../../CHANGELOG.md#070) bakın.

## [0.6.9]

0.6.8'in ilk canlı Telegram denemesinden çıkan düzeltmeler. Değişiklikleri ajanlar yazdı; hiçbirini yazmamış bir ajan denetledi.

- **Telegram'da proje adları.** Proje adından sonra yalnızca gerçek Türkçe ekler kabul edilir; "DEN" gibi kısa bir ad artık "deneme" kelimesiyle eşleşmez. Daha uzun ad yalnızca eşleşmeler üst üste bindiğinde öne geçer; ayrı ayrı geçen adlar yine proje seçimini açar.
- **Telegram inceleme mesajları.** `no_changes` olarak bildirilen bir yazma işinde "yeniden çalıştırmak değişikliği tekrarlayabilir" uyarısı çıkmaz; görevi daha açık tarifle yeniden göndermeniz önerilir.
- **Telegram özetleri.** Yazma işini özetleyen ajan artık asıl isteği de alır. Ondan doğrulanmış değişiklikleri ve isteğin yapılmayan kısımlarını söylemesi, kendi erişimiyle ilgili notları yazmaması istenir.

## [0.6.8]

Değişiklikleri ajanlar ayrı çalışma kopyalarında yazdı. Hiçbirini yazmamış bir ajan sonucu iki kez denetledi.

- **Proje sohbetleri.** Bir proje seçiliyken sohbet yazma kutusu açık kalır. İlk mesaj sohbeti o projeye kaydeder. Mümkün olduğunda her tur, okuma kilidi altında alınan güncel, filtrelenmiş ve salt okunur bir proje kopyasını okur. Gizli yollar, sağlayıcı ayarları, kimlik bilgileri, bağlantılar ve içindeki ayrıca kayıtlı projeler kopyaya alınmaz; kopya tur bitince silinir. Kopya hazırlanamazsa sohbet onsuz yanıt verir ve bunu belirtir. Proje sohbetleri projenin sağlayıcılarına, yönlendirme politikasına ve otomatik geçiş ayarına uyar. Proje sohbetinden İş Ver projenin politikasına uyar; proje klasörü iş klasörü kökünün altındaysa onu seçili getirir.
- **Konsül komutu.** `oksoko council run BRIEF` uygun ajanlarla salt okunur incelemeler yapar, bulguları bir başkan ajana birleştirtir. `--fix` ile bir ajan yalıtılmış bir düzeltme hazırlar, başka bir ajan onu denetler. Düzeltme onayınızı bekler. Güvenlik reddi ya da sonuçtan sonra biten kota o aşamayı sonlandırır ve hazırlanan düzeltmeyi inceleme için saklar. Sonuçlar `council status` ve `council show` ile okunur.
- **Üye devri.** Kota bir üyeyi sonuç üretmeden durdurursa ve otomatik geçiş açıksa o adımı uygun başka bir ajan devralabilir. Kapalıysa Oksoko başka bir ajanın devralabileceğini söyler. Sağlayıcının güvenlik politikası retleri ayrı tanınır ve hiçbir zaman başka ajana verilmez. Kota sonuç üretildikten sonra biterse iş yeniden çalıştırılmaz, incelemeye gider.
- **Hiçbir şeyi değiştirmeyen yazma işleri.** Hiçbir dosyayı değiştirmeden biten bir yazma işi başarılı sayılmaz; `no_changes` nedeniyle incelemeye gider. Bilerek değişiklik yapmayan çalıştırmalar için `--allow-no-changes` kullanılabilir.
- **OpenCode.** Ücretsiz model denetimi güncel model listesiyle yeniden çalışır, her denemede bir kez yapılır ve yanıt son mesajın tamamıdır.
- **Codex hataları.** Yapılandırılmış son hata asıl neden olarak kalır; ilgisiz hata çıktısı kota geçişine yol açamaz.
- **Proje politikası değişiklikleri.** Projenin izinli sağlayıcıları veya yönlendirme politikası değiştiğinde bu değişiklik başlatma kararıyla sıralanır; izni kaldırılan bir sağlayıcı sonradan sohbet veya iş başlatamaz.
- **Türkçe metinler.** Telegram, Mini App ve panel kullanıcıya "siz" diye hitap eder. Düğmeler ve başlıklar kısa hâlini korur.

## [0.6.7]

- **Eski Codex bekletmeleri.** Bir Codex profilindeki çalışma sırasında konan kota bekletmesi, sıfırlanma saatinden sonra Codex uygulama sunucusu aynı profil ve havuz için kullanılabilir kota bildirip olağan kullanıma açıkça izin verdiğinde kalkar. Önceden, çakışan bir okumayla birleşip hesap bilgisini kaybetmiş bir bekletme elle temizlenene kadar kalıyordu ve `quota recover` onu reddediyordu.

## [0.6.6]

Ajanlardan oluşan bir konsül Oksoko'yu baştan sona inceledi. Değişiklikleri, hiçbirini yazmamış bir ajan denetledi.

- **Açık nedenler ve sonraki adımlar.** Başarısız olan ve engellenen işler neden durduklarını ve ne yapılması gerektiğini panelde, komut satırında, Telegram'da ve Mini App'te gösterir. Ajan kartları iş dağıtımıyla aynı kontrolleri kullanır; "Hazır" yazıyorsa ajan iş alabilir. `status`, `doctor`, `quota`, `config`, `try` ve `bot status` komutlarında `--json` sonda da yazılabilir.
- **Grok ile sohbet (#21).** Oksoko, Grok'un `chat_only` işlerini başlatmadan reddeder ve nedenini açıklar: Grok kullanıcının genel kurallarını her oturuma ekler ve Oksoko'nun bunu kapatmak için doğrulanmış bir yolu yoktur.
- **Telegram.** Bir iş ancak görev kaydı doğrularsa başarısız sayılır. Belirsiz sonuçlar incelemeye gider ve her yeniden çalıştırma ikinci bir onay ister. Sonuçlar ve onay kartları ağ hatalarında kaybolmaz. Çıkarılan üye kurulum sırasında geri dönemez. Mini App cevapların tamamını, bilgisayar yollarını kısaltarak gösterir.
- **Kota ve yönlendirme.** Bir Codex hesabının eski kota bilgisi kardeş hesapları engellemez. Kişisel Codex hesaplarındaki bekletme, sıfırlanma saatinden sonra biter. Durum sayfaları sağlayıcılara istek göndermez. Codex model listesi canlı katalogdan alınır.
- **Teslimatlar.** İlgisiz yerel değişiklikler ve kullanılmayan Git filtreleri uygulamayı engellemez. Dışarıda kalan dosyalar uygulamadan önce bildirilir. Bağlı çalışma kopyaları, eski sürümlerin üzerine yazmayı reddettiği bir kurtarma günlüğü kullanır. Eski sürüme dönmeden önce [bilinen sınırlamalara](KNOWN_LIMITATIONS.md#güncel-sınırlar) bakın.
- **Panel.** İlk kurulum, telefon görünümü, ajan seçimi, oturum açma ve kota sayfaları sadeleşti; Türkçe metinler tutarlı hâle geldi. Bir ajana bir proje için tek adımda izin verilebilir.
- **Belgeler ve CI.** Tüm kullanıcı belgelerinin Türkçesi [`docs/tr`](README.md) altındadır. Tamamlanan tasarım notları ve eski doğrulama kayıtları [arşive](docs/archive/README.md) taşındı, duman testi planı [sürüm kontrol listesine](docs/RELEASE_V1_CHECKLIST.md) eklendi. macOS testleri her gönderimde ve çekme isteğinde çalışır.

## [0.6.5]

- **Grok Build ve OpenCode'da sahada görülen hataların düzeltmeleri (#19, #20):**
  - **Grok sürüm kanalı ve `~/.grok` UPG izinleri (#19, `src/oksoko/adapters/grok.py`):** `_GROK_VERSION` sürümün sonundaki dağıtım kanalı etiketlerini de kabul ediyor (örneğin `grok 1.0.106 (f5c6f2a85b5a) [stable]`). Yalnızca sahibinin üye olduğu özel kullanıcı grubuna (UPG) ait `0775` izinli `~/.grok` dizinleri kabul ediliyor. Herkese yazılabilir, ortak gruba ait veya sembolik bağlantılı dizinler reddediliyor. `~/.grok/auth.json` için yalnızca `0600` kabul ediliyor.
  - **`hard_quota_threshold_pct` altında ölçümsüz çalışan ajana açık gönderim ve engel nedeninin gösterilmesi (#20, `src/oksoko/core.py`):** Yüzde cinsinden kota ölçümü sunmayan (`quota_telemetry == UNSUPPORTED`), `SUBSCRIPTION` dışı bağdaştırıcılar (örneğin `opencode`, `grok`, `kimi`, `ollama`) açıkça seçildiklerinde `hard_quota_unknown` reddinden muaf tutuldu. Tükenme/429 kısıtlamaları uygulanmaya devam ediyor. `hard_quota_threshold_pct` tüm `SUBSCRIPTION` bağdaştırıcılarında kesin olarak “emin değilse engelle” (fail-closed) kuralını uyguluyor. `BLOCKED` durumundaki TEAM çalışan ajan alt görevlerinde `w_res["error_message"]` gösteriliyor (`tests/test_v065_grok_and_opencode_issues.py`).

## [0.6.4]

- **macOS LaunchAgent / Linux `systemd` ile tek tıkla oturum açma ve hizmet tarafından yönetilen kurulumlarda güncelleme yönlendirmesi:**
  - **Oturum açma CLI'sini bulma ve `PATH` değerini genişletme (`src/oksoko/auth_flow.py`):** `AuthFlowService._resolve_binary()` eklendi. Resmî oturum açma CLI'lerini (`kimi`, `grok`, `claude`, `codex`, `agy`) bağdaştırıcının `_find_binary()` yöntemi ve `PlatformAdapter.candidate_bin_dirs()` (örneğin `~/.local/bin` ve `/opt/homebrew/bin`) üzerinden buluyor. Bulunan yürütülebilir dosyanın dizini ile var olan aday dizinler, oturum açma alt sürecinin `PATH` değerinin başına ekleniyor. Böylece sınırlı macOS LaunchAgent ve Linux `systemd --user` ortamlarında tek tıkla oturum açılabiliyor (`tests/test_v064_signin_path_and_update_ui.py`).
  - **Hizmet tarafından yönetilen kurulumlarda güncelleme yönlendirmesi (`src/oksoko/ui/static/js/views/settings.js`, `i18n.js`):** Böyle bir kurulumda (`apply_supported: false`) yeni Oksoko sürümü çıktığında **Ayarlar → Cihazlar ve Güncellemeler** bölümündeki kart, yerelleştirilmiş açıklama (`updateManualHint`) ve doğrulanmış GitHub sürümü için **Sürümü indir** düğmesini (`openRelease`) gösteriyor.

## [0.6.3]

- **İsteğe bağlı CLI'ler için panelden oturum açma, ücret onayı ve yalnızca çalışan ajanla tekli işler:**
  - **Grok Build (`1.0.106+`) ve Kimi Code (`2.9.1+`) için emin değilse engelle (fail-closed) yoklamaları ve panelden oturum açma:** Grok için `~/.grok/auth.json` OIDC anahtarını kullanan ve API anahtarı kipini `paid_api` olarak reddeden varsayılan erişim yoklaması eklendi. Kimi Code yoklaması `~/.kimi-code/credentials/kimi-code-env-<hex>.json` ve `device_id` kullanıyor, `bwrap` ile salt okunur bağlama yapıyor, kısa ömürlü erişim belirtecini ve yenileme belirtecini destekliyor. Her ikisinde belirsizlikte erişim engelleniyor. Cihaz koduyla tek tıkla oturum açma (`grok login --device-auth`, `kimi login --region global`) ve hesaba bağlı `billing-ack`, `auth_flow.py`, `onboarding.py`, `panel_i18n.py` ve `agents.js` içine bağlandı. Adlandırılmış ve temiz profiller yerel bağdaştırıcılarla (`claude`, `codex`, `agy`) sınırlı kaldı.
  - **Gemini CLI `--skip-trust`:** Güvenilmeyen çalışma alanlarının `--approval-mode plan` düzeyini sessizce düşürmesini önlemek için `GeminiCLIAdapter._launch_command` içine `--skip-trust` eklendi.
  - **Yalnızca çalışan ajanla `SOLO` + `READ_ONLY` açık gönderimi:** `core.py` içindeki `solo_read_worker_only` ile çalışan ajan olabilen `explicit_dispatch_only` bağdaştırıcılarına (örneğin `opencode`, `grok`, `kimi`) açıkça tek turlu `Mode.SOLO` + `PermissionScope.READ_ONLY` işleri gönderilebiliyor. `TEAM`, `WORKSPACE_WRITE`, `CHAT_ONLY`, otomatik yönlendirme, başka ajana geçiş (failover) ve sürdürme hâlâ kesin olarak `director_capable` gerektiriyor (`tests/test_v063_optional_auth_and_panel_jobs.py`).
- **Temiz ortamda tarayıcı denetimi düzeltmeleri:**
  - **Ücret onayının yeniden başlatmada korunması:** Grok/Kimi abonelik onaylarının panel yeniden başlatılınca korunması için `account` özeti ve `profile_only`, `panel_verified_agents.json` dosyasında saklanıyor (`onboarding.py`).
  - **DOM temizliği ve mobil/localhost kullanımı:** `settings.js` ve `setup-modal.js` içinde yanlış sayılan değerler DOM'a eklenmeden süzülüyor. Böylece ekranda `"null"`/`"false"` metni çıkmıyor. `< 640px` ekranlarda mobil başlığın çakışması düzeltildi ve üst çubuğun sağ kenarına solma maskesi eklendi (`views.css`). Ollama'ya erişilemiyorsa sonuç oturum boyunca saklanarak tekrarlanan `503` yoklamaları önleniyor (`agents.js`). `127.0.0.1`/`localhost` üzerinde erişim anahtarının `<details>` bölümü varsayılan olarak açık gösteriliyor (`app.js`).
- **Bağımsız denetim (`GO`):** OpenCode (`opencode/deepseek-v4.1-flash-free`, `--agent plan --pure`, `0 Critical / 0 High`) ile denetlendi. Orta önem düzeyindeki Kimi ücret onayı kapsamı düzeltildi. Hesap kimliği, kimlik bilgisindeki `user_id`/JWT `sub` ve `device_id` değerlerine bağlandı. Birden çok kimlik bilgisi dosyası varsa işlem engelleniyor. Düşük önem düzeyindeki iyileştirmeler de uygulandı: `grok.py` içinde `.grok` dizininin `lstat`/`0o022` denetimi ve vekil Unicode kod birimlerine dayanıklı özetleme, `onboarding.py` içinde doğrulama önbelleğine 64 onaltılık karakter kontrolü.

## [0.6.2]

- **Panelden sağlayıcı kurulumu ve ajan arayüzü düzeltmeleri:**
  - **Panelden gerçek paket kurulumu:** `provider_install.py` içinde **OpenCode** (WinGet `Anomaly.OpenCode` / Homebrew formülü `opencode`), **Gemini CLI** (`npm install -g @google/gemini-cli`), **Qwen Code** (`npm install -g @qwen-code/qwen-code`) ve **Aider** (`uv tool install --force aider-chat`, `uv` yoksa elle kurulum) için onaylı paket kurulumu eklendi. Yalnızca elle kurulum sunulan durumlarda (`kimi`, `grok` veya paket yöneticisi eksik) bağlantının iki dildeki etiketi, kullanıcıyı yanıltmamak için **“Install” / “Kur”** yerine **“Install Guide” / “İndirme Sayfası”** olarak gösteriliyor (`tests/test_v062_provider_installs_and_agents_ui.py`).
  - **Üst çubuğun taşması:** Kurulmamış isteğe bağlı sağlayıcılar üstteki sağlık çubuğundan çıkarıldı (`app.js`). Henüz hiçbiri kurulu değilse yalnızca çekirdek sağlayıcılar gösteriliyor.
  - **Ajan ve kota bilgilerinin anlaşılabilirliği:** `Grok` görünen adı eklendi. Yapılandırılmamış API sağlayıcıları (`OpenRouter`, `Gemini API`, `DeepSeek`) için *“Yüklü Değil”* ifadesi **“Not Configured” / “Yapılandırılmadı”** olarak değişti. `Ajanlar & Kota` sayfasında üstte **kurulu/etkin ajanlar**, altta **Diğer ajanlar ve yerel modeller** gösteriliyor.
  - **Antigravity (`agy`) için panelden oturum açma:** `SIGN_IN["agy"]` artık mevcut olmayan `agy auth login` alt komutu yerine `agy --print "Reply OK."` çalıştırıyor. `_INPUT_CODE` ve arayüzdeki `maxlength`, `/` içeren Google OAuth yetkilendirme kodlarını (örneğin `4/0A...`) kabul edecek şekilde güncellendi.
  - **#18 düzeltmeleri (eskimiş olumsuz doğrulama önbelleği ve kaynaktan kurulumda oturum açma aracısı):** Olumsuz doğrulamalar (`authenticated != True` / `installed == False`) artık `panel_verified_agents.json` içinde 24 saat saklanmıyor (`onboarding.py`). Oturum açılması gereken kartlarda **Tek Tıkla Oturum Aç ↗** yanında **Şimdi Doğrula** düğmesi korundu (`agents.js`). `oksoko.auth_broker` başlatılırken `PYTHONPATH` aktarılıyor (`auth_broker.py`). Böylece kaynaktan kurulan sarmalayıcılar ve LaunchAgent'lar yerel oturum açma aracısını başlatabiliyor.

## [0.6.1]

- **Web panelinde tüm çekirdek özelliklerinin terminal açmadan kullanımı:**
  - **Ortak çalışmada yedi kipli arayüz:** Yedi iş akışı kipi (`analysis`, `auto`, `council`, `court`, 2–4 adayla `tournament`, `shadow` ve zamanlama ile özet onayı kullanan `autopilot`), klasör/dosya/görsel ekleri, *“İşi kim yaptı?”* ayrıntıları, iptal, sürdürme, inceleme ve Telegram'da paylaşma işlemleri ile çalışma alanına özel sohbetler sunuldu (`tests/test_v061_panel_shared_work_ui.py`).
  - **Ajanlar, profil kaldırma, tanılama ve kurulum seçenekleri:** Adlandırılmış profil kaldırma (`DELETE /api/agents/profiles/<name>`), Hesap ekle işleminde özel `name`/`label`, `billing-revoke`, salt okunur `doctor` tanılaması, Ollama (WinGet/Homebrew) ve isteğe bağlı sağlayıcılar için kurulum planları eklendi. Yerel Ollama ve API sağlayıcıları için ham sırları saklamayan, kilitli `adapter-config` arayüzü sunuldu (`tests/test_v061_panel_agents_and_installs.py`).
  - **Tek tıkla Oksoko becerisi ve MCP istemci entegrasyonu:** Asıl `SKILL.md` paketlendi (`src/oksoko/assets/skills/oksoko/SKILL.md`). Claude Code, Codex ve Antigravity için sembolik bağlantıları güvenle işleyen beceri ve MCP önizleme, fark gösterme, uygulama ve kaldırma işlemleri `src/oksoko/integrations.py` içine eklendi. **Ayarlar → Entegrasyonlar** bunlara bağlandı (`tests/test_v061_skills_and_mcp_integrations.py`).
  - **Proje işlemleri, filolar, raporlar, Guardian, yeniden çalıştırma, devir, çıktılar ve güncelleme uygulaması:** Sekiz çalışma alanı türü, projeye özel ayarlar ve duraklatma, denetimli iş seçenekleri, `route-explain`, `guardian`, `reports`, `rerun` önizleme/onay, `handover`, `artifacts`, kaydedilmiş `fleets` ile birden çok çalışma kopyasının (worktree) yamalarını karşılaştırma, geçici ortamda demo uygulaması ve korumalı `update apply` sunuldu (`tests/test_v061_panel_projects_ops_and_fleets.py`).
  - **Panelde gerçek bağlayıcılar ve çalışma alanı medyası:** `github`, `gitlab`, `web_research` ve `custom_api` bağlayıcıları, proje kapsamlı ve sürece yerel izinler, HTTPS ana bilgisayar izin listesi, önizleme ve tek kullanımlık onay belirteçleriyle sunuldu. Ayrıca `MediaExtractor` araç keşfi ve çalışma alanıyla sınırlı içerik çıkarma eklendi (`tests/test_v061_panel_connectors_and_media.py`).
  - **Bellek gezgini ve çakışmalar, aranabilir günlük ve sistem bakımı:** Dört katmanlı belleği gezme, arama, düzenleme, silme ve dışa aktarma, sahibin incelediği çakışma kuyruğu (`keep_left`/`keep_right`/`keep_both`/`dismiss`), sohbet bazında belleği temizleme, aranabilir, dışa aktarılabilir ve budanabilir olay günlükleri, salt okunur sistem yolları ve sahiplik raporu sunuldu (`tests/test_v061_panel_memory_logs_and_maintenance.py`).
- **Bağımsız denetim (`GO`):** OpenCode (`subq-savant-1.4-free`, salt okunur) ile denetlendi. Sonuç **GO** (`0 Critical / 0 High / 0 Medium`). Düşük önem düzeyindeki iki bulgu düzeltildi (`L1` günlük akışında bağlantı kesilmesi koruması, `L2` `validate_credential_env` içinde ayrılmış ortam değişkenlerinin reddi).

## [0.6.0]

- **Üç işletim sisteminde terminal açmadan çift tıkla kurulum ve panelden CLI kurulumu:**
  - macOS için çift tıkla kurulum (`Install-Oksoko.command`), kullanıcıya özel LaunchAgent (`io.oksoko.panel.plist`), panelden Homebrew ile CLI kurulumu (`provider_install.py` üzerinden `claude` ve `codex`; `agy` için belirsizlikte engelleme ve elle kurulum) ve `oksoko web open` komutuna macOS LaunchAgent desteği eklendi (`tests/test_v060_macos_panel_install.py`).
  - Linux için çift tıkla kurulum (`Install-Oksoko.sh`), kullanıcıya özel `systemd --user` panel hizmeti, `.desktop` başlatıcı girdisi ve `oksoko web open` için Linux systemd desteği eklendi. Python 3.11+ yoksa veya sürüm eskiyse sistem paketlerine dokunmadan kurulum reddediliyor. Kurulum penceresi isteğe bağlı sağlayıcıları önerirken yalnızca IDE kurulu olmasıyla CLI kurulumunu ayırıyor (`tests/test_v060_zero_terminal_install_parity.py`).
  - Panelde hesap durumu netleştirildi (`Ayar Çakışması` yerine `Kullanıma Kapalı` ve `Çalışma Alanları ve Yönlendirme` bağlantısı). Ajan kartlarından `/api/quota` yenileniyor ve plan onayının ilerleyişi gösteriliyor (`planApplying`).
- **Tam sağlayıcı bağdaştırıcısı matrisi (emin değilse engelle (fail-closed)):**
  - Ortak, sabitlenmiş HTTPS TLS (`_pinned_https.py`) ve doğrulanmış API ücretlendirme denetimleriyle (`_verified_api.py`) **Kimi Code CLI** (`src/oksoko/adapters/kimi.py`), **DeepSeek** (`src/oksoko/adapters/deepseek.py`) ve **Gemini API ücretsiz katmanı** (`src/oksoko/adapters/gemini_api.py`) eklendi. Ücretsiz katmanda ücretli kullanım kısıtlamaları yeteneğe göre kalıcı tutuluyor (`tests/test_v060_remaining_providers.py`).
- **Kapsamı sınırlı bağlayıcılar, Office/medya sınırları ve SDK 1.0 uygunluk kiti:**
  - SSRF korumalı ve onay gerektiren **GitLab** ve **kapsamı sınırlı özel HTTP/MCP-API** bağlayıcıları eklendi (`src/oksoko/connector_scoped_api.py`).
  - `src/oksoko/media_pipeline.py` içinde yalnızca standart kütüphaneyle Office XML içeriği çıkarma (`.docx`, `.pptx`, `.xlsx` için aşırı genişleyen arşiv, XML ve süre sınırlarıyla) ve medya kategorisine göre boyut/kaynak sınırları eklendi.
  - Üçüncü taraf **Bağdaştırıcı SDK 1.0** ve **Bağlayıcı SDK 1.0** uygunluk çalıştırıcısı eklendi (`src/oksoko/sdk_compliance.py`) (`tests/test_v060_connectors_media_sdk.py`).
- **Bağımsız denetim (`GO`):**
  - OpenCode (`opencode/subq-savant-1.4-free`, `--agent plan --pure`) ile denetlendi. Sonuç **GO** (`0 Critical / 0 High / 0 Medium`). Düşük önem düzeyindeki bulgular düzeltildi (`_text` içinde çözmeden önce `max_text_bytes` kontrolü, Kimi yoklamasında Windows'ta `:` içeren dosya adlarının atlanması, yeteneğe dayalı `is_free_tier`).

## [0.5.9]

- **Canlı OpenCode ve emin değilse engelle (fail-closed) kuralını uygulayan yeni sağlayıcı bağdaştırıcıları:**
  - `OpenCodeAdapter` (`src/oksoko/adapters/opencode.py`), güvenli varsayılan ücretsiz model keşfiyle (`opencode models` → doğrulanmış `opencode/*-free` modelleri, `~/.opencode/bin` araması) ve yalıtılmış çalışma kopyasında (worktree) `workspace_write` desteğiyle güncellendi. Ücretli API anahtarları engellenmeye devam ediyor (`tests/test_v059_opencode_live_adapter.py`).
  - Yalnızca standart kütüphaneyi kullanan ve belirsizlikte engelleyen **Gemini CLI** (`src/oksoko/adapters/gemini_cli.py`), **Qwen Code** (`src/oksoko/adapters/qwen.py`), **OpenRouter** (`src/oksoko/adapters/openrouter.py`, `:free` ile açıkça seçilen bütçe sınırlı ücretli kullanım kesin olarak ayrılır, HTTPS TLS sabitlenir) ve **Aider** (`src/oksoko/adapters/aider.py`, yalıtılmış çalışma kopyasında güvenli yazma ve yalnızca geri döngü adresindeki yerel modellerin kontrolü) bağdaştırıcıları eklendi (`tests/test_v059_gemini_and_qwen_adapters.py`, `tests/test_v059_openrouter_and_aider_adapters.py`).
- **Windows'ta panelden CLI kurulumu, hesaplar ve çift tıkla kurulum (PR #17):**
  - Web panelinden eksik CLI'leri onayla kurma (`src/oksoko/provider_install.py`, resmî ve sabitlenmiş WinGet paketleri ve `--scope user` ile `GET/POST /api/agents/<provider>/install`), panelde **Hesap ekle**, çift tıkla `Install-Oksoko.cmd` (`scripts/install.ps1 -InstallPython -OpenPanel`, Başlat menüsü kısayolu ve `uninstall.ps1` ile temizlik) ve `oksoko web open` özel başlatıcısı eklendi (`tests/test_windows_panel_fixes.py`).
  - Windows `doctor` içinde Claude `statusLine` yönergeleri düzeltildi. Başarılı yoklama geldiğinde `adapter_fault_isolated` kota kayıtları temizleniyor. Panel klasör seçicisinde `missing_root` açıklamaları gösteriliyor.
- **Bağımsız denetim iyileştirmeleri (`M1`, `L1`, `L2`, `L3`):**
  - Paneldeki açma/kapatma ve çalışma zamanı ayarları için kilitli oku-değiştir-yaz işlemi `update_global_config()` (`src/oksoko/config.py`) eklendi (`M1`). Bozuk özel panel JSON dosyalarında dosya tanıtıcısının iki kez kapatılması giderildi (`L1`). `AuthFlowService` iş parçacığı başlayamazsa alt süreçler, dosya tanıtıcıları ve kilitler temizleniyor (`L2`). Gemini/Qwen/Aider için varsayılan güvenli, belirsizlikte engelleyen yoklamalar bağlandı (`L3`) (`tests/test_v059_audit_remediation.py`).

## [0.5.8]

- **Koltuk başına ayrı kota havuzları (Codex, Claude, Antigravity):**
  - Aynı kuruluş/çalışma alanı hesap kimliğini paylaşan bağımsız Team/Business koltukları, `seat_scope` özeti ve etkin kota pencerelerinin bağımsız sıfırlanmalarıyla ayırt ediliyor (`_independent_seat_windows()`). Koltuğun kendi penceresi tükendiğinde (`spendControlReached=False`) `workspace_owner_credits_depleted` koltuk kapsamında işleniyor. Koltukların bağımsızlığı kanıtlanamıyorsa emin değilse engelle (fail-closed) kuralıyla havuzları birleştirme sürüyor (`tests/test_v058_per_seat_quota_pools.py`).
- **Zaman çizelgesinde kota devri kartları ve kanıt görünümü (beyan ve kanıt):**
  - Yapılandırılmış SQLite başka ajana geçiş (failover) ve devir kararları (`src/oksoko/timeline.py`) panel zaman çizelgesi API'sinde ve arayüzde gösteriliyor. Duran sağlayıcı, uygunluk gerekçesi, denetim noktası ve `observed`/`estimated`/`unknown` sıfırlama zamanı yer alıyor. Gözlenmeyen kullanım veya maliyet sıfır gösterilmiyor.
  - Teslimat incelemesinin yanına salt okunur beyan/kanıt doğrulaması (`src/oksoko/proof.py`) eklendi. Son iletideki test, derleme ve lint beyanları `verified`, `contradicted` veya `unverified` olarak sınıflandırılıyor. Yeniden çalıştırma içerik özetine bağlı kontrollerle korunuyor (`tests/test_v058_handoff_cards_and_proof.py`).
- **Öncelikle panelden kullanılan çevrimdışı demo (`oksoko try`) ve tur içi çalışan ajan raporları (`oksoko report`):**
  - Tamamen yalıtılmış, tek kullanımlık `FakeAdapter` demosu (`src/oksoko/demo.py`, `oksoko try`, `POST /api/demo/try`) eklendi. Gerçek duruma dokunmadan canlı ilerlemeyi, simüle edilmiş kota kaynaklı başka ajana geçişi ve özete bağlı yama onayını gösteriyor (`tests/test_v058_offline_demo.py`).
  - Denemeye bağlanan, sırları maskelenmiş ve boyutu sınırlı tur içi çalışan ajan raporları eklendi (`checkpoint`, `needs_input`, `stuck` ve yalnızca bilgi veren `done` için `oksoko report`). Yöneticiye giden bildirimler birleştiriliyor (`tests/test_v058_worker_reports.py`).
- **Çalışır durumda tutulan Codex pilotu, incelenen bellek kayıtlarını getirme ve kayıtlı ajan kadroları:**
  - Standart kütüphane ve JSON-RPC kullanan, `codex app-server` sürecini çalışır durumda tutan pilot (`src/oksoko/warm_codex.py`) eklendi. Yalnızca `chat_only`/`read_only` kapsamlarında çalışıyor. Profil/çalışma alanı/hesap bağı, boştaki süreç gruplarını sonlandırma, imleç ve farklardan yeniden oluşturma ve belirsiz yürütmede tekrarı engelleyen SQLite süreklilik alındıları (`prepared -> submitting -> accepted -> outcome_unknown`) kullanılıyor (`tests/test_v058_warm_codex_pilot.py`).
  - Çalışma alanı kapsamında `sqlite3` FTS5 ile (belirlenimci bir alternatifle) kaynak başvurulu bellek araması ve sahibin incelediği çakışma kuyruğu eklendi (`oksoko memory search|conflicts|resolve`, `tests/test_v058_memory_search_and_conflicts.py`).
  - Ajan kadrolarını hazır ayar olarak kaydetme (`src/oksoko/fleets.py`, `oksoko agents fleet-save|fleet-list|fleet-preview|fleet-remove`) ve ortak taban commit'ten oluşturulan birden çok çalışma kopyasının yamalarını onaya bağlı olarak karşılaştırma eklendi (`tests/test_v058_fleets_and_patch_comparison.py`).

## [0.5.7]

- **Birleşik modern web paneli ve terminalsiz kullanım:**
  - Ayrı `/` ve `/projects` arayüzleri yerine sıfır bağımlılıklı, modüler ES modüllerinden oluşan tek sayfalı uygulama geldi (`src/oksoko/ui/static/`). “Oksoko Warm Command” petrol mavisi/krem/bakır tasarım sistemi, açıkça seçilebilir Açık/Koyu tema (WCAG AA >= 4.5:1 doğrulandı), sade tırnaksız yazı tipi, sol menüde Son sohbetler, dairesel SVG kota göstergeli Ajanlar & Kota kartları, üç adımlı ilk kurulum penceresi ve mobil alt gezinme çubuğu eklendi.
  - **Terminalsiz kullanım kuralı** hem yapay zekâ sohbetindeki ilk kuruluma ([`AI_INSTALL.md`](../../AI_INSTALL.md), `skills/oksoko/SKILL.md`) hem web paneline (`src/oksoko/auth_flow.py`, `src/oksoko/auth_broker.py`) uygulandı. Tek tıkla resmî CLI OAuth oturum açma aktarımı (alan adı sabitlenmiş HTTPS URL'si ve cihaz kodu), tek tıkla 24 saatlik ücret onayı (`paid_api` belirsizlikte engellenir), tek tıkla yalıtılmış `0700` temiz profil oluşturma, sekiz karakterli tek kullanımlık cihaz eşleştirme kodları (`oksoko web --pair` ve `oksoko web pair`), özeti saklanan yedi günlük kalıcı panel oturumları ve 24 saatlik kalıcı ajan doğrulaması eklendi.
  - Panel içine **çalışma zamanı ayarları** (`GET/POST /api/settings/runtime`: `auto_failover`, `auto_resume_default`, hesaplar arası başka ajana geçiş (failover), kesin kota denetimi, ayrılmış kotalar, zaman aşımları, paralel çalışan ajanlar, `agy_model`), ajan başına **Duraklat / Etkinleştir**, görevler için **İptal et / Devam ettir** yolları, `PanelServer.allow_reuse_address = True` ve Claude `statusLine` için varsayılan 30 dakikalık güncellik süresi (`1800s`) eklendi.
- **Kolay Telegram eşleştirmesi ve yenilenen Mini App:**
  - Sayısal kimlik gerektiren elle doldurulan Telegram formu yerine `@BotFather` ve QR / `t.me/<bot>?start=<code>` ile yönlendirmeli eşleştirme sihirbazı (`src/oksoko/telegram_pairing.py`), canlı test iletisi, tek yoklayıcı için kilit koordinasyonu ve bot hizmeti denetimleri geldi. Telegram Mini App (`src/oksoko/telegram_miniapp.py`), Oksoko tasarım değerleri, filtre sekmeleri (`Tümü` / `Kotalar` / `İşler`) ve renk kodlu kota çubuklarıyla yenilendi.
- **Windows #16 düzeltmesi:**
  - `auth_profiles.validate_config_root` içindeki POSIX'e özgü `st_mode` yazma biti kontrolü Windows'ta Win32 ACL doğrulamasıyla değiştirildi. Böylece `oksoko agents profile-add` ve panelden temiz profil oluşturma Windows'ta doğal olarak çalışıyor. Makineye yerel `CodexSandboxUsers` grubu için kesin olarak salt okunur ACE'ler kabul ediliyor (`LookupAccountNameW` ve `EqualSid` ile doğrulanıyor). Gizli bilgi içermeyen sağlayıcı yapılandırma dosyaları `private=False` bütünlük kontrolleriyle okunuyor (`tests/test_v057_windows_issue16.py` Windows CI'a eklendi) (#16).

## [0.5.6]

- `model=default` ve sıfır dönemli (`1970-01-01T00:00:00Z`) yer tutucu havuzlar görüldüğünde Antigravity (`agy`) kota yönlendirmesi düzeltildi. `MAX_QUOTA` artık sağlayıcı önceliğine dönmek yerine gerçek `agy` havuz ölçümünü kullanıyor. `oksoko quota` güncelliğini yitirmiş son Claude statusLine okumasını yaşıyla gösteriyor. Yönlendirmede emin değilse engelle (fail-closed) kuralı korunuyor (#15).
- Windows çalışma zamanı güvenliği ve kullanımı iyileştirildi. Windows 11 AppContainer yetenek SID izni, türetilmiş `S-1-15-3-*` SID'leriyle sınırlandı (kısa, bilinen `S-1-15-3-1..16` reddedilir). Durum ve yapılandırma kesinlikle özel kalırken ortak proje dosyalarının okunmasına `private=False` eklendi (`memory.py`, `context_bundle.py`, `work_folders.py`). Hassas dosya filtresinden önce Windows 8.3 kısa yolları genişletiliyor (`GetLongPathNameW`). `telegram_bot.py` içinde `os.kill(pid, 0)` yerine `PlatformAdapter.is_pid_alive` kullanılıyor. `uninstall.ps1`, `windows_install.py`, `update_install.py` ve `interactive_update.py` özel `-InstallDir` değerini destekliyor.
- Açıkça seçilen ve belirsizlikte engelleyen OpenCode CLI bağdaştırıcısı (`src/oksoko/adapters/opencode.py`), `--agent plan --pure` salt okunur bayrakları, gerçek çok satırlı JSONL akışını ayrıştırma ve çıktı kısaltılmadan önce sırları maskeleme ile tamamlandı.

## [0.5.5]

- Windows çalışma zamanı yolları (`memory_layers.py`, `memory.py`, `conversation.py`, `work.py`, `outcomes.py`, `artifacts.py`, `context_bundle.py`, `telegram_bot.py`, `work_folders.py`, `interactive_update.py`) `PlatformAdapter`'a taşındı. Böylece panel, iş, konuşmalar, bellek, çıktılar, sonuçlar, Telegram botu ve etkileşimli güncelleme Windows'ta POSIX'e özgü `os.getuid` / `os.O_DIRECTORY` / `os.O_NOFOLLOW` çağrıları olmadan çalışıyor (#10, #13, #14, denetim H-1, L-2). Windows CI'a işletimsel çalışma zamanı testleri eklendi (denetim M-3).
- Windows'ta çökme/kesinti kurtarması (`WindowsPlatform.verify_or_stop_attempt`) düzeltildi. Sonlandırılmış gözetmenin ölü veya yeniden kullanılmış PID'leri artık `cancel` ve yeni çalışmaları `"Cannot verify shutdown of Windows process group"` hatasıyla engellemeden kurtarılıyor (#11).
- Windows SQLite `-wal`/`-shm`/`-journal` yan dosyalarının doğrulaması geçici Win32 paylaşım/silinmeyi bekleme yarışlarına karşı güçlendirildi. `UnsafePathError` durumunda işlem hemen engelleniyor (#12). SQLite yan dosyalarında sahiplik ve kip kontrolleri POSIX'e de genişletildi (denetim L-4).
- Sahibi doğrulanmış üst dizinlerde ve son yol bileşenlerinde devralınan Windows 11 AppContainer yetenek SID'lerine (`S-1-15-3-*`) izin verildi. Güvenilmeyen kimlikler sorunlu yol ve SID tanısıyla reddedilmeye devam ediyor. `WindowsPlatform.candidate_bin_dirs()` içine `%LOCALAPPDATA%\Microsoft\WinGet\Links`, `scripts/install.ps1` içine `-InstallDir` eklendi. `NativeContext.capture` hatalarına hassas bilgileri maskelenmiş tanı ayrıntıları eklendi.
- Bağımsız güvenlik denetimi iyileştirmeleri uygulandı. Claude keşif yoklamaları (`claude --version`, `claude auth status`) tarafsız bir çalışma dizininde yalıtıldı (denetim M-1). Grup veya herkes tarafından yazılabilir POSIX durum kökleri reddediliyor (`st_mode & 0o022`, denetim M-2). `hard_quota_threshold_pct` yalnızca açık gönderim kabul eden sağlayıcılarda da aynı şekilde uygulanıyor (denetim L-1). Telegram kurulum yoklamalarına toplam süre sınırı ve kilidin bırakılması zorunluluğu getirildi (denetim L-5). `docs/SECURITY.md` ve `KNOWN_LIMITATIONS.md` güncellendi (denetim L-3).
- Açıkça seçilen, emin değilse engelle (fail-closed) kuralını uygulayan OpenCode CLI bağdaştırıcısı (`src/oksoko/adapters/opencode.py`) eklendi. Aşım ücretini önleyen ücretlendirme denetimleri ve Bağdaştırıcı SDK `1.0` doğrulaması içeriyor.

## [0.5.4]

- Windows'ta yönetilen çalışan ajan PID kaydı (`StateStore.update_attempt_pid`, POSIX'e özgü `os.getsid` yerine `PlatformAdapter.is_managed_process_group` kullanıyor) ve SQLite `-wal`/`-shm`/`-journal` yan dosyalarının doğrulaması düzeltildi. `FILE_SHARE_DELETE` yalnızca son yol bileşeninde kullanılıyor. Geçici dosya kaldırma hataları sınırlı sayıda yeniden deneniyor (#9).
- Kullanıcıya özel Windows Task Scheduler arka plan hizmeti yönetimi (`src/oksoko/windows_services.py`, `scripts/install.ps1` ve `scripts/uninstall.ps1` içinde `-InstallServices` / `-RemoveServices`, `scripts/windows-python.ps1` içinde `-InstallPython` ile ilk kurulum) ve PyPI/wheel paketleme üst verisi güncellemeleri eklendi.
- Panel ilk kurulum sihirbazı ve adım adım Telegram kurulum sihirbazı (`src/oksoko/setup_wizard.py`, `src/oksoko/web.py`, `src/oksoko/web_ui.py`, `src/oksoko/panel_i18n.py`) İngilizce ve Türkçe yerelleştirme, belirteç maskeleme ve uçtan uca şifreleme hakkında açık bilgilendirmeyle eklendi.
- Yalnızca geri döngü adresinde Ollama yerel model keşfi (`/api/tags`, `/v1/models`), RAM'e sığma kontrolü ve panelden model seçimi eklendi. Ayrıca `src/oksoko/media_pipeline.py` içine çalışma alanında yalıtılmış yerel medya ve belge çıkarıcıları (`pdftotext`, `ffprobe`, `ffmpeg`, `whisper`, `magick`) eklendi.
- Onay gerektiren GitHub (`src/oksoko/connector_github.py`) ve SSRF/DNS sabitleme korumalı Web Research (`src/oksoko/connector_web_research.py`) bağlayıcıları, sınırları belirlenmiş ve izinleri koruyan `COUNCIL` / `COURT` / `AUTOPILOT` düzenleyicileri (`src/oksoko/modes_advanced.py`) ve karşılaştırma için eşlenmiş tek ajan kontrolüyle sabit tohumlu Arena Benchmark çalıştırıcısı (`src/oksoko/arena_benchmark.py`) eklendi.
- macOS CI testlerinin taşınabilirliği düzeltildi (`test_mcp_and_cli.py` içinde geçici sembolik bağlantıları çözümleme ve `test_v053_windows_codex_quota.py` içinde `/bin/ps` alt sürecini doğrudan geçirme).

## [0.5.3]

- Windows'ta Claude kota yoklamasının `src/oksoko/claude_statusline.py` içinde `AttributeError: module 'os' has no attribute 'O_DIRECTORY'` hatasıyla kesilmesi düzeltildi. Windows'ta sabitlenmiş dizinler, doğrulanmış ACL'ler ve atomik güncellemeler kullanılıyor. POSIX'te dosya tanıtıcısına göre yapılan kontroller korundu (#7).
- Windows'ta Codex kota yoklamasının `src/oksoko/adapters/codex.py` içinde `AttributeError: module 'os' has no attribute 'getpgid'` hatasıyla kesilmesi düzeltildi. Windows süreç oluşturma bayrakları, Windows uyumlu stdout okumaları ve süreç grubunu sonlandırmak için `PlatformAdapter` kullanılıyor (#8).

## [0.5.2]

- `oksoko route explain` içinde yoklamasız çevrimdışı denemeler (`billing_unprobed`, önbellekteki `usable_pct` ve açık `--probe` yönlendirmesi) gerçek ücretlendirme retlerinden ayrıldı. Yönlendirmeyi önizlemeden önce güncel oturum açma ve ücretlendirme kanıtını doğrulamak için isteğe bağlı, salt okunur `--probe` bayrağı eklendi (#4).
- Yeniden denemeye sınırlı bekleme eklendi (`StateStore.checkpointed_read` içinde `wait_seconds`, `oksoko route explain` içinde 2,5 saniyelik sınırlı yeniden deneme döngüsü). Böylece `oksoko web` çalışırken salt okunur yönlendirme açıklamaları geçici WAL etkinliğini bekleyebiliyor (#5).
- `oksoko doctor` ve `oksoko agents list`, reddedilmiş sağlayıcıları `missing` / `installed=False` yerine `refused (settings override)` / `refused (project context)` olarak bildiriyor. JSON çıktısında `settings_override_blocked`, `project_context_blocked` ve `refusal_reason` sunuluyor (#6).

## [0.5.1]

- Windows'ta denetim noktası alınmış SQLite veritabanlarında `mcp-serve --read-only` ve diğer salt okunur durum komutlarının hata vermesi düzeltildi. `-wal` yan dosyası yoksa otomatik olarak `mode=ro&immutable=1` kullanılıyor. Açıkça istenen değişmez görünümler için belirsizlikte engelleyen WAL denetimi korundu (#2).
- Etki alanına katılmış Windows bilgisayarlarında `C:\Users\<user>` dizininin sahibi `NT AUTHORITY\SYSTEM` olduğunda Claude Code doğrulamasının başarısız olması düzeltildi. `open_verified_file()`, `path.parent` yolunu üst dizin olarak doğruluyor. `.claude.json` dosyasının kendisi için katı sahiplik ve özel DACL doğrulaması korunuyor (#3).

## [0.5.0]

- Windows için yerel PowerShell kurulumu ve kaldırması eklendi (`scripts/install.ps1`, `scripts/uninstall.ps1`, `scripts/windows-python.ps1`). Kurulum, kullanıcıya ait `%LOCALAPPDATA%\oksoko\bin\oksoko.cmd` sarmalayıcısını doğrulanmış bir Python 3.11+ yorumlayıcısına sabitler. Yabancı dosyaları ve yeniden ayrıştırma noktalarını reddeder. Mevcut durum sahipliği kontrolleriyle `-PurgeState` / `-DryRun` desteklenir.
- Doğrulanmış kaynak güncellemeleri (`update_install.py`), POSIX sarmalayıcılarının yanında kullanıcıya ait yerel Windows `.cmd` sarmalayıcılarını da tanır. Atomik değiştirme yapılır ve geri alma için `previous-wrapper.cmd` saklanır.
- Doğrulanmış sonuçların başarı oranı, gecikme, belirteç kullanımı ve güncelliğine dayalı, belirlenimci `(provider, model, effort)` seçimi eklendi (`smart_routing.py`). Karşılaştırılabilir kanıt yetersizse otomatik olarak kotaya göre yönlendirmeye dönülür. Mevcut bilgilendirici düşük kota uyarısının yanına isteğe bağlı `hard_quota_threshold_pct` kabul eşiği eklendi. Eşik emin değilse engelle (fail-closed) kuralını uygular.
- Görev sürerken canlı devir eklendi (`handover_exec.py`). Katı kota, ayrılmış kota, izin ve ücretlendirme denetimleri altında tamamlanan aşama ve alt görevlerin kanıtları, işler tekrarlanmadan korunur. Görev sonrası otomatik `acceptance_criteria` çalıştırıcısı da eklendi (`acceptance.py`). Yalnızca `shell=False` kullanır, çalışma alanıyla sınırlıdır, süre ve çıktı sınırları uygular, sırları maskeler ve SHA-256 özetine bağlanabilir.

## [0.4.9]

- Panel (İngilizce/Türkçe), CLI ve MCP iş çıktılarına genişletilebilir “İşi kim yaptı?” alt görev özeti eklendi. Ek yoklama yapmadan her alt görev için profil, kullanılan model, akıl yürütme çabası, belirteç sayıları, yeniden denemeler ve sağlayıcı değişimleri ile önce/sonra etiketli hesap kota penceresi gözlemleri gösteriliyor.
- İsteğe bağlı sağlayıcı keşfi, yalnızca Antigravity IDE kurulu sistemlerle kullanılabilir CLI'leri ayırıyor, işletim sistemine özgü yönlendirme ve ilke engellerinde alternatifler sunuyor. Ayrıca sabit değerlendirme ölçütleriyle puanları birleştiren, aday sayısı 2–4 arasında ayarlanabilen anonim Arena/Turnuva çalışmaları eklendi.
- Emin değilse engelle (fail-closed) kuralını kullanan, önce test verileriyle geliştirilen Grok Build bağdaştırıcısı eklendi (kuruluysa keşfedilir, varsayılanı salt okunurdur, aşım ücretini önler, otomatik yönlendirmeye girmez). Yerel OpenAI uyumlu/Ollama modellerine ana sistem RAM'i ve eşzamanlılık sınırları (`max_concurrent_requests`, `max_model_memory_gb`) ve belirsizlikte engelleyen genişletilmiş sağlayıcı kataloğu eklendi (Kimi Code, DeepSeek, Qwen Code, Gemini CLI, Aider, OpenCode, OpenRouter, Gemini API ücretsiz katmanı).
- Ajan bağdaştırıcısı SDK'sı (`1.0`) ve araç bağlayıcısı SDK'sı (`1.0`) sürümlendirildi. Programdan çağrılabilir çevrimdışı doğrulayıcılar (`verify_adapter_contract`, `verify_connector_contract`), beş çevrimdışı başvuru bağlayıcısı tanımlayıcısı, çalışma alanında yalıtılmış medya/belge doğrulayıcısı (`media_pipeline.py`) ve Hermes Agent MCP köprüsü değerlendirme notu eklendi.

## [0.4.8]

- Etkileşimli panel ve terminal isteklerinden önce en son kararlı güncelleme öneriliyor. Sürüm hizmetine erişilemediğinde istekler yine gönderilebiliyor.
- Yerel MCP ve ACP üzerinden iş gönderilmeden önce sürüm durumu bildiriliyor. Bekleyen istek operatör onayı ve yeniden bağlanma boyunca korunuyor.
- Kullanıcıya özel Linux ve macOS kaynak sarmalayıcıları için açıkça başlatılan, doğrulanmış güncellemeler eklendi. Eski sürümlerden ilk güncellemeyi sağlayan yardımcı ve geri alma için saklanan sarmalayıcı buna dahil.
- Paketle veya hizmet yöneticisiyle yönetilen kurulumlarda kullanıcılar mevcut dağıtım yöntemlerine yönlendiriliyor.

## [0.4.7]

- Proje panelinde, yalıtılmış çalışma kopyasından (worktree) gelen doğrulanmış teslimat için hassas değerleri maskelenmiş, boyutu sınırlı satır farkı önizlemesi sunuluyor. Değişiklikleri uygulamak için bildirim dosyasının özetine bağlı açık onay gerekiyor.
- Profil doğrulaması ortak bir son süreyle sınırlandı. Panel ve CLI'de istek kimliği, geçen süre, aşama ve ret gerekçesi bildiriliyor. Yeniden başlatma sonrasında onay bekleyen profil dahil seçilen profil için oturum açma ve ücretlendirme kanıtı yenilenebiliyor.
- TEAM denemelerini hangi ajanın yaptığı panelde, istek üzerine de CLI ve MCP iş durumunda gösteriliyor. Varsa kayıtlı profil, model, çaba ve belirteç sayıları veriliyor. Yeniden denemeler ve sağlayıcı değişimleri işaretleniyor. Önbellekteki hesap kotası gözlemleri, deneme başına kullanımdan ayrı gösteriliyor.
- Yetenek keşfi, proje ve çalışma alanı izinleri, özete bağlı onay, tekrarın reddi ve gönderim başarısız olduğunda onayın tüketilmesini kapsayan çevrimdışı araç bağlayıcısı SDK 1.0 uyumluluk kiti eklendi.
- Kurulum sırasında desteklenen Python sürümleri bulunuyor. macOS kurulumunda Antigravity IDE ile CLI ayrılıyor. Destekli kurulum kılavuzu isteğe bağlı istemci keşfi, hesap seçimi ve resmî oturum açmayı kapsıyor.
- Yerleşik Codex profili standart kullanıcı ana dizinine bağlı tutuluyor. Aynı hesap için çelişen kota gözlemleri bildiriliyor. Düşük kota uyarıları bilgilendirme amaçlıdır. Kabulü ayrılmış kotalar ve kısıtlamalar belirlemeye devam eder.
- Bazı bağlantı hatalarında sohbet işlerinin kısmi Codex yanıtları korunuyor. Antigravity'nin başlatma öncesi ret gerekçeleri hassas bilgiler maskelenerek kaydediliyor. Turnuva hakemlerinden ajan üst verileri gizleniyor ve hakemlerin değerlendirme ölçütlerine verdikleri yanıtlar adayın yanıtına göre doğrulanıyor.

## [0.4.6]

- Proje paneli yazma işi başlatabiliyor. Yazma işi ayrı bir kuyrukta 30 dakika sınırıyla TEAM olarak çalışır. Yalıtılmış bir Git çalışma kopyasında (worktree) tek çalışan ajan ve salt okunur bir koordinatör kullanır. Yeni “Bekleyen değişiklikler” bölümü panel, Telegram ve CLI yazma işlerinden gelen doğrulanmış teslimatları ve dosyalarını listeler. Seçilen teslimat, bildirim özetine açık onay verildikten sonra uygulanır.

## [0.4.5]

- Komut içeren veya ücretlendirmeyi geçersiz kılan ajan ayarları (örneğin Codex `notify`) reddedildiğinde CLI ve panel, `oksoko agents profile-add` ile kaydedilen ayrı bir yapılandırma köküne yönlendiriyor. Ret kararı aynı kalıyor. Kullanım kılavuzuna Codex (`CODEX_HOME`) ve Claude Code (`CLAUDE_CONFIG_DIR`) için “Ayrı ajan profilleri” bölümü eklendi.
- Antigravity'nin tarayıcı koduyla oturum açma işleminde kodu uygulama terminaline yapıştırmak zor olduğunda, oturumun sistem terminalinde nasıl tamamlanacağı belgelendi.

## [0.4.4]

- Panel kurulumunu onaylamadan önce mevcut izin listesinin dışındakiler dahil seçili sağlayıcı profilleri doğrulanıyor. Doğrulama, yerel oturumun üst verilerini denetliyor ve panel yeniden başlatılınca tekrarlanabiliyor. Onay sırasında seçilen hesaplar ve ücretlendirme uygunluğu yeniden denetleniyor.
- Proje paneli bir işi başlatılmadan reddettiğinde istenen sağlayıcı profili, zaman damgası ve yerelleştirilmiş gerekçe gösteriliyor.
- İngilizce ve Türkçe kurulum kılavuzları beş salt okunur MCP aracıyla uyumlu hâle getirildi.
- Geçici yolların başka adları bulunmadığını varsayan macOS test düzenekleri düzeltildi. Terminal görüntüleyici testinin saat taklidi yalıtıldı. SQLite şema 7'de kaldı.

## [0.4.3]

- Yalnızca macOS'ta, ajan CLI'si çıktıktan sonra tüm yönetilen görevlerin başarısız olmasına yol açan hata düzeltildi. Kendi `python -I -c` yorumlayıcısında çalışan süreç başlatma kapısı, yalnızca `oksoko.platform` içinde bulunan `strip_free_tier_credentials` adını çağırıyordu. Artık `/bin/ps` grup kontrolüne açıkça belirtilmiş asgari bir ortam veriliyor (`PATH=/usr/bin:/bin`, `LC_ALL=C`). Böylece alt sürece kimlik bilgileri ulaşmıyor. Yeni test, ayrı yorumlayıcıda çalışan her kod dizesinde tanımsız adları denetliyor ve kapının macOS dalını Linux'ta çalıştırıyor.
- Hem CLI'de `oksoko run --scope read_only` / `chat_only` hem de MCP dış yönetici salt okunur işleri için aynı projede sınırlı eşzamanlı salt okunur yürütme eklendi (`SHARED_READ_DIRECTOR = "shared_read_pool"`). `workspace_write`, `deliverable-restore` ve özel erişimli yöneticilerle kesin karşılıklı dışlama korunuyor. SQLite şema 7'de kaldı.
- Yerel Antigravity (`agy`) için arayüzsüz salt okunur ve yalnızca sohbet çalışmalarına istem yönlendirmesi eklendi. Böylece `--sandbox --mode plan` etkileşimli kabuk komutları istemeden yerleşik salt okunur dosya ve arama araçlarını kullanıyor. Korumalı alan (sandbox) bayrakları gevşetilmiyor, kayıtlı görev açıklamaları değiştirilmiyor.

## [0.4.2]

- Windows'ta teslimatı geri yüklemeye hazırlarken Python 3.12+ üzerinde depodan devralınan DACL'ler korunuyor.
- Windows ACL doğrulaması (`_windows._private_acl`), nesne sahibi doğrulandıktan sonra son yol bileşenlerinde ve üst dizinlerde `OWNER RIGHTS` (`S-1-3-4`) ACE'lerini kabul edecek şekilde güncellendi. Böylece Windows'ta Python 3.12+ ile `0o700` özel dizinler destekleniyor. Nesne sahibi olarak `S-1-3-4` ve tüm doğrulanmamış kimlikler reddedilmeye devam ediyor.

## [0.4.1]

- Salt okunur `inspect_git(..., local_only=True)` kontrollerinde sistem ve genel Git yapılandırması yalıtıldı (`GIT_CONFIG_NOSYSTEM=1`, `GIT_CONFIG_GLOBAL=os.devnull`). Böylece `git-lfs` gibi genel filtreler Project Guardian'ı engellemiyor. Deponun kendi clean/process filtrelerinde emin değilse engelle (fail-closed) kuralı sürüyor.
- Geçici Git nesne dizinleri ve geri yükleme hazırlık alanları için salt okunur dosyaları da işleyebilen özyinelemeli temizlik eklendi. Böylece Windows'ta salt okunur `.git/objects` dosyalarında teslimatı yakalama ve geri yükleme başarılı oluyor.
- Windows ACL doğrulaması geçerli süreç belirtecinin `TokenOwner` değerini (yükseltilmiş yönetici kabukları dahil) ve yalnızca sistem kökünün üst dizinlerinde `NT SERVICE\TrustedInstaller` kimliğini kabul edecek şekilde güncellendi. Diğer yabancı kimlikler kesin olarak reddediliyor.
- Windows Job Object sonlandırması ve PID canlılık kontrolleri kapanışta `JobObjectBasicProcessIdList` sorgulayacak biçimde güncellendi. `SYNCHRONIZE`, `ERROR_ACCESS_DENIED` döndürdüğünde `PROCESS_QUERY_LIMITED_INFORMATION` ve `GetExitCodeProcess` kullanılıyor.

## [0.4.0]

- Çevrimdışı platform ve sağlayıcı yürütülebilir dosyası keşfi için `oksoko setup check` eklendi.
- Ortak iş akışları inceleme gerektiren sonuçları panelde, CLI'de ve yerel MCP'de görünür biçimde son durumda tutuyor.
- Üçüncü taraf bağdaştırıcılar için çevrimdışı `unittest` uyumluluk kontrolleri ve sahte bağdaştırıcı örneği sunan `oksoko.adapter_kit` eklendi. Bkz. `docs/ADAPTER_SDK.md`.
- Hassas bilgileri maskelenmiş olay günlüğüne görev ve oturum filtreleri ve kaldığı yerden ilerleyen bir imleç eklendi.

- Yönlendirmeli panel kurulumu, uzak kaynaklar için açık HTTPS yapılandırması ve Linux, macOS, Windows platform desteği eklendi. Windows test düzenekleri durumu, süreç gözetimini ve Git teslimatını kapsıyor. Fiziksel Windows denemesi ertelendi.
- Panelde Basit ve Uzman görünümleri, İngilizce ve Türkçe yerelleştirme, salt okunur terminal paneli, Sosyal medya ve Araştırma iş akışları ve açıkça paylaşılan panel raporlarını Telegram'dan takip etme eklendi.
- Konuşma geçmişi çalışma alanıyla sınırlandı. Onay ve veri denetimleriyle sahibine özel Kişisel, Çalışma alanı, Konuşma ve İşletim durumu belleği eklendi. Akıllı bağlam paketleri ve kapsamı sınırlı hata belleği eklendi.
- Model ve çaba katalogları, çalışmada kullanılan model ve çabanın kaydı, yönlendirme ilkesi kipleri, yönlendirmeyi değiştirmeden gösteren açıklamalar, çevrimdışı devir planı ve bağımsız doğrulayıcıya öncelik veren doğrulanmış sonuç kanıtları eklendi.
- Yürütme izinleri giriş noktalarında uyumlu hâle getirildi. Panel çökmesi sonrasında uzlaştırma, saklanan teslimatın önizlemesi ve özete bağlı uygulama, ayrıca işletim sistemi düzeyinde isteğe bağlı salt okunur korumalı alan (sandbox) eklendi.
- CLI, MCP ve panele AI Flight Recorder eklendi. Görevi yeniden çalıştırma önizlemeleri ve tekrar kontrolleri, maskelenmiş günlük dışa aktarma ve budama, isteğe bağlı yerel Project Guardian kontrolleri eklendi.
- Özeti doğrulanan, alt süreçte yalıtılmış bağdaştırıcı kaydı, onaylı araç bağlayıcısı SDK'sı ve proje kapsamlı çıktı kaydı eklendi. Geri döngü üzerinden OpenAI uyumlu bağdaştırıcı ve varsayılan harcama kaydı sıfır olan HTTPS ücretsiz katman yolu eklendi.
- MCP iptal bildirimleri ve metin istemleri için projeye bağlı bir ACP stdio köprüsü eklendi. Köprü, sahibine özel iş alındıları, yinelenen istekleri engelleme ve yönetilen salt okunur iş yaşam döngüsünde iptal sunuyor.
- Paket üst verileri ve çevrimdışı paketleme kontrolleri güncellendi. Ana SQLite veritabanı şema 7 kullanıyor. [Yükseltme ve geri alma](docs/INSTALLATION.md#yükseltme-ve-geri-alma-şema-geçişleri) ve [v1.0 doğrulama kontrolleri](docs/RELEASE_V1_CHECKLIST.md).

## [0.3.1]

- MCP üzerinden isteğe bağlı yerel dış yönetici eklendi. Claude Code, Codex ve Antigravity, onaylanmış çalışan ajan profiline projeye bağlı salt okunur iş gönderebilir. Yeniden bağlandığında alındıyı alabilir veya işi iptal edebilir. İstek tekrarlandığında tek bir yetkili başlatma korunur.
- `oksoko work` CLI'si ve yedi panel iş akışına sahibin kapsamıyla sınırlı MCP erişimi eklendi. Ortak kuyruk izin ve kota kontrollerini koruyor. Zamanlanmış işler için içerik özetinin onaylanmasını gerektiriyor.
- Yeniden kullanılabilir Oksoko becerisi ve Claude Code, Codex ve Antigravity için istemci yapılandırma önizlemeleri eklendi.
- Ana SQLite veritabanı şema 2'den şema 5'e geçiyor. Yükseltmeden önce mevcut durumu yedekleyin. v0.3.0 ile yeniden açmadan önce şema 2 yedeğini geri yükleyin. [Kurulum ve geri alma](docs/INSTALLATION.md#yükseltme-ve-geri-alma-şema-geçişleri)

## [0.3.0]

- Kalıcı sohbet, proje ve kota görünümleri ve salt okunur yönetilen işler sunan localhost konuşma paneli eklendi. Bir işe isteğe bağlı olarak sunucudaki bir klasörün anlık görüntüsü veya desteklenen bir dosya eki verilebilir.
- Analiz, Otomatik, Ortak yanıt, Eleştirel inceleme, Yanıtları karşılaştır, Arka planda inceleme ve tek seferlik Zamanlanmış iş akışları eklendi.
- Panel yönlendirmesi uygun roller ve kategoriler için karşılaştırılabilir doğrulanmış sonuçları ve gecikmeyi kullanabiliyor. Kanıt yetersizse kotaya göre seçime dönülüyor.
- CLI üzerinden TEAM yazma çalışmalarında çalışan ajanın bildirdiği durumu doğrulanmış bir kanaldan iletme eklendi. Yönetici, standart biçime dönüştürülmüş test sonucunu doğrulanmamış olarak alır. Çalışan ajanın alındısının kullanıldığı yeniden başlatma sonrasında da bu geçerlidir.
- Sağlayıcı paneli uyumlu ortak Claude kota gözlemlerini okuyabiliyor, güncelliğini yitirmiş okumaları işaretliyor ve Antigravity model grubu kotalarını gösteriyor.
- İsteğe bağlı çevrimdışı süreç bağdaştırıcısı pilotu eklendi. Platform ve canlı sağlayıcı doğrulamasının kapsamı için kurulum kılavuzuna bakın.

## [0.2.0]

- İlk herkese açık sürüm.
- Telegram'daki kota alternatifleri, seçilen başlangıç rolü için Antigravity model grubunun kapasitesini kullanıyor. Onay iletisi yapılandırılmış başka ajana geçişi (failover) ve profilin kullandığı yerel hesaptaki değişiklikleri açıklıyor. Telegram kurulum ve kapanış sırasında SQLite bağlantılarını kapatıyor.

- Adlandırılmış kimlik doğrulama profilleri Antigravity'yi destekliyor. `oksoko agents profile-add agy-2 --provider agy --config-root ~/agy-2 --confirm` komutu, kök dizini `agy` sürecinin kullandığı `HOME` olan ikinci bir hesap kaydeder. Durum `<root>/.gemini` içinde tutulur, `~/.gemini` ayrılmış kalır. Keşif, `/usage` ve `/credits` yoklamaları ve yönetilen çalışmalar açık XDG veri kökleri olmadan bu `HOME` dizinini kullanır. Kota havuzlarının anahtarı `agy:agy-2:<group>` olur. Başlatma anındaki kota gözlemleri varsayılan `agy` satırı yerine profile kaydedilir. Kullanıcının ana dizinindeki varsayılan hesaba ait `~/.gemini`, profilin bağlam kontrolünü artık engellemez. Eğik çizgili istemlere getirilen kısıtlar ve MCP yönetici kaydının reddi tüm Antigravity profillerini kapsar.
- Telegram yazma işlerinde onay kartından önce yöneticinin özeti, isteğin dilinde gösteriliyor. İki iletiden birini yanıtlamak işi sürdürür. Yazma işi değişiklik üretmediyse eksik teslimat hatası yerine bu bilgi verilir. Telegram iş istemlerinin her biri işin tek seferlik olduğunu belirtir. Böylece ajanlar, sahip onay verince sunucu başlatacaklarını vaat etmez. Çalışan ajanlara bağımlılık kurmamaları, sunucu başlatmamaları ve ortam dosyalarını kopyalamamaları söylenir. Teslimat bu tür dosyalar nedeniyle engellenirse gerekçe Türkçe açıklanır.
- Telegram'da bir işi takip etmek için sonuç iletisini yanıtlamak veya proje seçicisinde [↩️ #N işinin devamı] seçmek, aynı projede önceki istek ve yanıtları istemine ekleyen bir iş başlatır. Önceden “1, 2 ve 4” gibi bir yanıt bağlamsız yeni bir iş oluyordu. Bir Telegram iletisine sığmayan yanıtlar kesilmeden en fazla dört iletiye bölünür.
- `oksoko run --json` son ajan iletisini `final_message` olarak döndürüyor. Codex çalışmaları da artık bunu içeriyor. Codex bağdaştırıcısı iletiyi çıkarıyor ancak iletmiyordu. Telegram botu artık iletinin tamamını gösteriyor. Önceden yalnızca son paragrafı gösterdiği için birden çok paragraflı yanıtlardaki listeler kayboluyordu.
- Projenin üst dizinlerinden birinde bulunan `/tmp/.codex` veya `/tmp/.agents` gibi boş bir sağlayıcı dizini, sahibi geçerli kullanıcıysa ve başka kimsenin yazma izni yoksa yönetilen çalışmaları engellemiyor. Başlatmadan önce içine bir girdi eklenirse doğrulama yine başarısız oluyor.
- Yönlendirme reddedildiğinde genel “No eligible agent available” iletisi yerine izinli her ajan için gerekçe veriliyor. Örnek: `codex: unavailable (auth_required)`.
- Telegram Mini App, son Claude durum satırı okumasının süresi dolduktan sonra değeri güncelliğini yitirmiş olarak işaretleyip gösteriyor. Yönlendirme de bu değeri eski kabul ediyor.
- Yönetilen Claude, kendi Claude yapılandırması olan projelerde çalışıyor. Claude `--setting-sources user --strict-mcp-config --mcp-config '{"mcpServers":{}}'` ile başlıyor. Projedeki `.claude/settings.json` ve `settings.local.json` (kancalar, izinler), `.claude/hooks/`, `launch.json`, `CLAUDE.md` ve `.mcp.json` artık engel oluşturmuyor. Yalnızca düz talimat içeren `skills/`, `commands/` ve `rules/` da kabul ediliyor. Proje ayarlarındaki kimlik bilgisi veya ücretlendirme anahtarları engel olmaya devam ediyor. Araçları, modelleri veya kancaları değiştiren beceri ya da komut üst bilgileri, kabuk komutu ekleme ve diğer tüm `.claude` girdileri de engelleniyor. Ret iletisi yolu belirtir. Codex ve Antigravity'nin proje bağlamına ilişkin retleri değişmedi.
- TEAM çalışmaları genel, proje ve kota havuzu sınırlarına uyan paralel çalışan ajanları destekliyor. Sonuçlar görevlerin verildiği sırada kalır. Üst görev iptal edilirse tüm etkin çalışan ajan süreç grupları durdurulur.

- Antigravity (`agy`), sağlayıcı izin listesine eklendiği projelerde otomatik seçime, kota nedeniyle başka ajana geçişe (failover), devre ve sürdürmeye katılır. Model grubu kotasına göre yönlendirme için `oksoko config --agy-model NAME` ayarlayın. CLI'nin kota bilinmiyorken seçim yapması için `default` kullanın. Yönetilen çalışmalarda belirsizlikte engelleyen ücretlendirme yoklamaları, yalıtılmış Git çalışma kopyaları (worktree) ve doğrulanmış yazma teslimatları korunur. Devir ve sürdürme, Oksoko denetim noktalarından yeni Antigravity turları başlatır. MCP yönetici kaydı hâlâ kullanılamaz.

- `oksoko config --route-named-accounts on`, adlandırılmış kimlik doğrulama profillerini başlangıçtaki `MAX_QUOTA` yönlendirmesine dahil eder.
- `oksoko config --cross-account-failover on`, kota nedeniyle başka ajana geçişte (failover) aynı ajanın uygun hesaplarına öncelik verir. Varsayılanı kapalıdır. Yönlendirme kota pencerelerini, ayrılmış kotaları ve ortak havuzları gözetir. Hesap geçişlerini görev durumuna ve günlüğe kaydeder.
- Claude abonelik kotası, beş saatlik ve yedi günlük pencerelere göre yönlendirme için isteğe bağlı olarak profile özel durum satırı anlık görüntülerini kullanabilir. `oksoko doctor` etkileşimli kurulum parçalarını yazdırır.
- Claude keşfi ve yönetilen çalışmalar, Claude ayarlarındaki Oksoko kota durum satırı komutunu kabul eder. `oksoko doctor` mevcutsa sarmalayıcının mutlak yolunu kullanır.

- **Telegram aşama 3c Mini App (“İşlerim”)**, `tailscale serve` aracılığıyla tailnet üzerinden sunulmak üzere isteğe bağlı, salt okunur bir localhost HTTP paneli ekler (`telegram.json` içindeki `miniapp_port` / `miniapp_url`). Telegram WebApp `initData` verisini doğrular (HMAC-SHA256, 24 saatlik `auth_date`, izin listesindeki kullanıcı kimliği). `Host` üstbilgisini, üstbilgi boyutunu, CSP/güvenlik üstbilgilerini ve yalnızca `GET` kullanımını denetler. İşleri, proje kuyruklarını ve kotaları 10 saniyede bir yenilenen, telefon için tasarlanmış Türkçe arayüzde gösterir. `miniapp_url` ayarlanmışsa botun karşılama ve durum yanıtlarına `[İşlerim]` düğmesi ekler.
- Telegram yeniden başlatma sonrasında tam olarak ilgili işi uzlaştırır. Seçilen profil ve rolde yeni bir iş, duraklatılmış işten ayrı onaylanır. Asıl iş ve saklanmış çalışmaları erişilebilir kalır. Medya işleri, ekleri kaydedildikten sonra kuyruğa girer. Yazma işlerinde teslimat onayı özete bağlıdır.
- Telegram işleri açıklamalı fotoğraf veya belge kabul edebiliyor. İndirme yalnızca başlat düğmesine basıldıktan sonra yapılır. Sınırlı okumalar ve temizlenmiş dosya adlarıyla Bot API'nin 20 MB sınırı uygulanır. Dosyalar `<state>/telegram/inbox/<job_id>/` altında özel olarak saklanır ve 24 saat sonra temizlenir. Sağlam dosyalar yeniden çalıştırmada tekrar kullanılır. Açıklama, kayıtlı iş metni olarak kalır ve salt okunur yol Oksoko'ya iletilir.
- Telegram son yanıtlarında en fazla dört proje dosyası indirilebilir belge olarak sunulabilir. Sahip bir düğmeye dokunduğunda yol ve boyut kontrolleri tekrarlanır.
- Telegram, teslimatın geri yüklenmesinde çakışmaya yol açan dosyayı bildirir, asıl isteğin yeniden çalıştırılmasını önerir ve başarısız uygulama komutlarını maskelenmiş tanı bilgileriyle kaydeder.
- TEAM yazma çalışmalarında yönetici ilk başlatma, başka ajana geçiş (failover) ve sürdürme boyunca salt okunur kalır. Çalışan ajanlar yalıtılmış çalışma kopyalarında değişiklik yapar ve açıkça uygulanmak üzere doğrulanmış teslimatlar döndürür.
- Teslimat incelemesi `manifest_sha256` bildirir. Uygulamak için `--expect-manifest-sha256` ile onaylı özetin verilmesi gerekir.

- **Telegram botu önizlemesi (aşama 3a):** İsteğe bağlı `oksoko bot setup|run|status` eklendi. Normal cümlelerden onay kartı oluşturulur. [Başlat] salt okunur bir `oksoko run` başlatır. Bitiş, inceleme ve hata iletilerindeki hassas bilgiler maskelenir. “durum”, “#n dur” ve [Durdur] çalışır. Her projede bir iş, toplamda aynı anda iki iş yürütülür. Yalnızca izin listesindeki bir kullanıcıyla özel sohbet desteklenir. Karta bağlı düğmeler tek kullanımlıdır ve süreleri dolar. İletilmiş mesajlar yok sayılır. Belirteç `0600` izinle saklanır ve günlüğe yazılmaz. Oksoko üzerinden Codex Hesap 1 tarafından incelendi. Yedi bulgunun tamamı testlerle düzeltildi.
- Üst dizinlerdeki sağlayıcı ayarları ve projenin `.mcp.json` dosyaları için **ret iletileri engelleyen yolu belirtir**.
- **`oksoko run --timeout` yöneticiyle birlikte `--delegate` alt görevlerine de uygulanır.**

## [0.1.0] — 2026-11-30 — Kişisel kullanıma özel sürüm

- Özel bir depoda, sahibinin kişisel kullanımı için `release/0.1` dalından yayımlandı. **Bağımsız denetim yapılmadı:** Son bağımsız denetim RC13'ü kapsıyordu. `0.1.0rc14` ve aşağıdaki değişiklikler tekrar denetlenmedi. Ürün sahibi bir sonraki bağımsız denetimi, depoyu herkese açmayı ve marka adı incelemesini v0.2'ye taşıdı.
- **Yerel dilden bağımsız Git alternatifi:** 2.40'tan eski Git sürümlerinde (`check-attr --source` yok), commit edilmiş özniteliklerin kontrolü artık İngilizce hata metnini aramıyor. Herhangi bir `--source` hatasında özel indeks kontrolüne dönüyor. Git alt süreçleri `LC_ALL=C` ile çalışıyor. Önceden Türkçe yerel ayarlı, Git 2.33.1 kullanan bir Mac'te her yalıtılmış çalışma kopyası başarısız oluyordu.
- **Süreç grubu koruması:** Oksoko kendi süreç grubuna asla sinyal göndermez (`e729eb8`).
- **CI ve macOS taşınabilirliği:** GitHub Actions CI (Linux'ta Python 3.11/3.12/3.13, macOS'ta istek üzerine). Test düzenekleri kanonik geçici yollar, büyük/küçük harfe duyarsız diğer adlar, kurulum testlerinde test takımının yorumlayıcısı ve yalıtılmış ana dizinler kullanır. Yaşam sinyalindeki çekişmeyi sınayan test gerçek yazma kilidi çekişmesiyle eşzamanlanır.
- **Doğrulama:** Linux CI ve macOS CI başarılı (çalıştırma 46479029398). Fiziksel Apple Silicon Mac'te (macOS 27.2.1, Git 2.33.1, Python 3.13.2 ve 3.11.11) her iki yorumlayıcıda 398 test başarılı (beklenen bir atlama). Kurulum, güncelleme, kaldırma ve temiz venv'e wheel kurulumu geçti.

## [0.1.0rc14] — Bağımsız RC13 denetiminin düzeltmeleri

- **Kısmi Git klonları ve eksik nesneleri sonradan sağlayan depolarda koruma (`RC13-01`):** `_run_git()`, `protocol.allow`, `core.sshCommand` ve `credential.helper` seçeneklerini devre dışı bırakır ve `GIT_NO_LAZY_FETCH=1` ayarlar. `create_isolated_worktree()` kısmi/promisor klonlarında emin değilse engelle (fail-closed) kuralını uygular.
- **SQLite çekişmesi ve salt okunur MCP'nin uygulanması (`RC13-02`, `RC13-04`):** `core.py` ve `mcp_server.py` içindeki tüm oturum bırakma işlemleri `_release_session()` yeniden denemelerini kullanır. `StateStore`, `read_only=True` (`?mode=ro` + `PRAGMA query_only = ON`) destekler. `--read-only` MCP'de `oksoko_quota`, SQLite'a yazmadan yoklamaları bellekte birleştirir.
- **Yoklama ve sarmalayıcı güvenliği (`RC13-03`, `RC13-08`):** `run_probe_cmd()` yoklamaları kendi süreç gruplarında yalıtır (`start_new_session=True`), geride kalan süreçleri toplar veya sonlandırır ve çıktıyı sınırlar. `NativeContext`, MCP'nin yönettiği sarmalayıcı yorumlayıcılarının sembolik bağlantı zincirlerini sabitler.
- **Maskeleme, kota sınırları, TEAM'i yeniden bağlama ve MCP sınır durumları (`RC13-05`–`RC13-10`):** AWS `ASIA*`, `passphrase`, `*_cookie`, kısa `Basic`, URL parolalarında `@` ve iç içe JSON `Authorization`/`Cookie` nesneleri maskeleme kapsamına alındı. `next_retry_at_iso()` 24 saatle sınırlandı ve geçmiş pencereler yok sayıldı. TEAM yeniden bağlandığında `director_provider`/`assigned_provider` güncellendi. RFC 8259 JSON sabitleri zorunlu kılındı. Araç dışı RPC hatalarında `-32603`, boş veya NUL içeren `project_path` için `-32602` uygulanıyor. `0.1.0rc14` üst verileri ve belgeleri eşitlendi.

## [0.1.0rc13] — Bağımsız denetim sonrası çalışmalar

- Yürütülebilir dosya ve çalışma dizini doğrulaması, oturum bırakma ve süreç günlükleri güçlendirildi. Wheel kurulumunda doğrulanmış salt okunur MCP kullanılabilir kaldı.
- Fark önizlemelerinin tamamı kısaltılmadan önce maskelendi ve ek kimlik bilgisi biçimleri kapsama alındı.
- Eskimiş devir sırasında terk edilmiş görevler uzlaştırıldı. Desteklenmeyen ücretli alternatife geçiş tariflerinin sonraki kuyruk girdilerini engellemesi önlendi. Eski tariflerin güvenle yeniden yürütülmesi sağlandı ve eksik sağlayıcı çıktısı ele alındı.
- Paket ve CLI aynı PEP 440 ön sürüm gösterimini kullanacak şekilde hizalandı.

## [0.1.0-rc12] — Temel nedenlere yönelik kararlılık düzeltmeleri

- **Sağlayıcı bağlamı, MCP uyumluluğu ve ücretlendirme (`F-01`–`F-05`, `F-07`, `F-10`, `F-11`, `F-14`, `F-17`):** Bağlı proje ve etkin durumla eşleşen doğrulanmış salt okunur Oksoko MCP girdileri (`SOURCE_MCP_LAUNCHER` ve sağlam `# OKSOKO-MANAGED-WRAPPER`) kabul edildi. Yabancı, yazılabilir, değiştirilmiş veya başka projeye ait girdilerde belirsizlikte engelleme uygulandı. `~/.claude.json["projects"]` anahtarları kanonikleştirildi. Açık `CLAUDE_CONFIG_DIR` / `CODEX_HOME` kullanıldığında `$HOME/.claude` / `$HOME/.codex` nedeniyle yanlış engellemeler düzeltildi. `resume_project()` yürütme planının doğrulanması ve uygun başka ajana sorunsuz geçiş düzeltildi. Projeye özgü engellerde genel `billing_acks` korundu ve başlatma öncesi retlerin genel `quota_snapshots` kayıtlarını bozması önlendi. Claude/Codex yapılandırma ve ortam denetimleri genişletildi. Zararsız `numStartups` değişiklikleri ve aynı hesabın OAuth yenilemeleri için anlamsal izdüşüm eklendi. Birden çok satıra yayılan `codex_billing()` sınıflandırması güçlendirildi. Göreli `XDG_STATE_HOME` kaldırıldı ve `argv[0]` korunarak sembolik bağlantı sarmalayıcı zincirleri sabitlendi.
- **Kullanım hakkı, iptal ve başlatmanın atomikliği (`F-06`, `F-12`, `F-18`, `F-19`):** SQLite çekişmesinde sınırlı yeniden denemelerle önbellekteki görev kullanıldığında ve iptal başarısız olduğunda yönetici kullanım hakkının bırakılması güvenceye alındı. Son durumdaki görevlerin sonraki iptal istekleriyle değiştirilmesi engellendi. `launch_authorized = 1` kalıcılaşmadan önce yalnızca dosya sistemini denetleyen `context.verify`, `authorize_attempt_launch(..., pre_commit_check=...)` içine bağlandı.
- **Maskeleme, çalışma kopyasında smudge filtresi koruması ve kabuk ortamının temizliği (`F-08`, `F-13`, `F-19`, `F-20a`):** PEM taraması, birbirinden ayrı pencerelerde O(N) sürede çalışan denetimle değiştirildi. Ham, JSON kaçışlı, satır içi ve kapatılmamış özel anahtarlar yakalanırken yalnızca başlık içeren belgeler korunuyor. `ya29.` ve `1//` belirteçlerinin maskelenmesi ayrıldı, `cookie`/`set_cookie` anahtarları maskelenmeye başladı. Çalışma kopyası oluşturulmadan önce etkin dış Git çalışma dizini filtreleri (`filter.<name>.smudge` / `process`) engellendi ve alt modüllerin özyinelemeli işlenmesi kapatıldı. `scripts/install.sh` ve `scripts/uninstall.sh` içinde `CDPATH` temizlendi.
- **MCP stdin yalıtımı, salt okunur durum ve sınır durumlarının güçlendirilmesi (`F-09`, `F-15`, `F-16`, `F-20b`, `F-20c`, `F-20d`):** Git ve `/bin/ps` alt süreçlerinde `stdin=subprocess.DEVNULL` ile yalıtım sağlandı. `mcp-serve --read-only` komutunun eksik `logs/` veya `locks/` dizinlerini oluşturması engellendi (olağan oluşturmada izin `0700`). MCP doğrulamasında işaretli 64 bit SQLite tamsayı sınırları uygulandı (`-32602`). `render_integration_dry_run()` içinde TOML DEL (`\x7f`) kaçışlı yazılıyor ve `=` içeren komutlar `/usr/bin/env` ile güvenli biçimde sarmalanıyor. `summarize_quota_pools()` / `quota_summary()`, yeniden eşlenen havuzlarda `_pool_capacity` tükenme kısıtlamalarıyla uyumlu hâle getirildi. Codex `app-server` kota IPC'si (`stderr=DEVNULL` + `selectors.DefaultSelector`) ve üst dizinlerde `.git` tespiti güçlendirildi. Belgeler ve sürüm sınırları eşitlendi.

## [0.1.0-rc11] — Kaynak kodun kararlılığı ve kapsamın sabitlenmesi

- v0.1 yönetilen yürütme kapsamı Claude Code ve OpenAI Codex ile sabitlendi. Otomatik başka ajana geçiş (failover) iki yönde de çevrimdışı doğrulandı. Antigravity keşfedilebilir kaldı. İş gönderiminde emin değilse engelle (fail-closed) kuralı, açık yetenek bildirimi ve isteğe bağlı salt okunur MCP önizlemesi korundu. Antigravity ile yönetilen yürütme bu sürümün kabul kontrolleri dışında kaldı.

- Yönetilen Claude ve Codex ücretlendirme yoklamaları kullanılan yürütülebilir dosyaya, kanonik çalışma dizinine ve temizlenmiş ayar bağlamına bağlandı. Güvenli olmayan proje ayarlarında ve kabul sırasında ayarlar değiştiğinde işlem engellenir. Antigravity yalnızca keşif için kullanılabilir kaldı.
- Etkileşimsiz yoklamaların stdin'i MCP isteklerinden yalıtıldı. Codex'e özel kota IPC'si korundu.
- Test alt süreçleri, kopyalanan kaynaklardan oluşan test düzenekleri ve SQLite bağlantıları yalıtılmış tutuldu. Test komutu ve CI şablonu desteklenen tüm Python sürümlerinde uyarıları görünür tutar.
- Ayırt ediciliği yüksek kimlik bilgisi maskelemesi genişletildi ve teslimatlarda kimlik bilgilerine ait tam yollar korundu. Göreli XDG geçersiz kılmaları tutarlı biçimde yok sayıldı. İlk başlatma sahiplik işaretleri desteklenen sistemlerde atomik olarak yayımlandı.
- Claude MCP önerisinin konumu, Codex'in kimliği doğrulanmamış durumu ayrıştırması, devir yönlendirmesi ve ücret onayı belgeleri düzeltildi.

## [0.1.0-rc10] — Belirli sorunlara yönelik kararlılık düzeltmeleri

### Güvenlik ve ilkeler

- **F-02 (Git kancalarında güvenlik):** `git_utils._run_git()` içinde `-c core.fsmonitor=false` yanına `-c core.hooksPath=/dev/null` eklendi. Oksoko'nun yönettiği Git işlemlerinde varsayılan `.git/hooks/`, depoya özel `core.hooksPath` ve genel `core.hooksPath` kancaları hiç çalıştırılmaz. Kullanıcının Git yapılandırması, kanca dosyaları veya `.git/index` değiştirilmez.
- **F-03 / F-10d (Ücretli kullanımın kabulü):** `billing.claude_billing()`, `apiProvider`, `provider`, `billingProvider`, `billing`, `apiKeySource`, iç içe yapılar ve bulutla ilgili mantıksal bayrakları (`useBedrock`, `useVertex`, `useFoundry`) inceleyecek şekilde güçlendirildi. Ücretli kullanım, bulut ve Console göstergeleri abonelik işaretlerinden ve operatörün ücret onaylarından her zaman önceliklidir. Çelişkili veya bilinmeyen sağlayıcı şemalarında emin değilse engelle (fail-closed) kuralıyla `unknown` kullanılır. `billing.codex_billing()`, oturum açma satırlarındaki ücretli API/Console son eklerine karşı güçlendirildi. `runner.build_sanitized_env()` ve bağdaştırıcılarda (`claude`, `codex`, `agy`) `env_overrides` sonrasındaki ortam temizliği Foundry, Bedrock, Vertex, ADC ve temel URL yönlendirme değişkenlerini kapsayacak şekilde genişletildi.
- **F-04 (Sırların maskelenmesi):** `security.py` içindeki doğrusal süreli metin maskelemesi tireli gizli anahtarları (`X-Api-Key:`, `api-key`, `private-key`, `access-key`, `auth-key`), `authorization=` / `PROXY_AUTHORIZATION=` atamalarını ve tırnak içindeki çok sözcüklü gizli üstbilgileri kapsayacak şekilde genişletildi. `authorization_url`, O(N) çalışma süresi ve işlemin tekrarında sonucun değişmemesi özelliği korundu.
- **F-08 (Çalışan ajanın denetim arayüzlerinden yalıtılması):** Kesinlikle salt okunur `store.is_managed_worker_readonly()` eklendi. Böylece `oksoko paths` ve `oksoko integrate --dry-run`, `OKSOKO_MANAGED_ROLE` tanımsızken bile durum dizini veya SQLite veritabanı oluşturmadan yönetilen çalışan ajanları engeller.

### Doğruluk ve yaşam döngüsü

- **F-01 / F-10b (Python 3.11 uyumluluğu):** `scripts/uninstall.sh` içinden yalnızca Python 3.12'de bulunan PEP 701 iç içe f-string kullanımı kaldırıldı. Python sürüm kontrolü `python3 -I -B -c` kullanacak şekilde hizalandı.
- **F-05 (Yapısal çalışma yolları):** `store.sanitize_execution_spec()` eklendi. `working_dir` ve `working_subdir`, TEAM, yeniden yürütme ve sürdürme boyunca serbest metin maskelemesinden ayrı, tutarlı yapısal yürütme yolları olarak kalır. Kayıtlı bozuk veya tutarsız yollar sağlayıcı başlamadan güvenle reddedilir. Kullanıcıya gösterilen çıktılar maskelenir.
- **F-07 (Yan etkisiz deneme):** `oksoko integrate --dry-run`, `OksokoEngine` örneği oluşturulmadan önce işleniyor. Böylece henüz başlatılmamış `OKSOKO_HOME` için dosya sistemi veya veritabanında hiçbir yan etki oluşmaz.
- **F-09 (Ayrı XDG dizinlerinde temizleme ve kilit güvenliği):** `state_ownership.runtime_guard()`, durum köklerinin ilgili tüm üst dizinlerinde belirli bir `(st_dev, st_ino)` sırasıyla kilit alacak şekilde güncellendi. `data_dir.parent` olmadığında ayrı XDG dizinleriyle `purge_state()` başarılı olur. Etkin çalışma zamanları birbirini dışlamayı sürdürür ve kilit yolu üzerinden denetim atlanamaz.
- **F-10c (`ctypes` ABI güvenliği):** `git_utils._restore_move()` içinde `renameat2`/`renameatx_np` için `argtypes` ve `restype` açıkça yapılandırıldı.
- **F-10e (CLI tutarlılığı):** `oksoko agents capabilities <unknown>`, `enable`/`disable`/`inspect` ile tutarlı biçimde `KeyError` yükseltecek şekilde değiştirildi.

### Ürün bütünlüğü ve belgeler

- **F-06 (Antigravity `agy` durumu):** Sağlayıcının `agy` CLI'si, hesap ve ücretlendirme durumunu arayüzsüz olarak veren belgelenmiş bir komut sunmadığından `AgyAdapter` içinde belirsizlikte engelleyen ücretlendirme kabulü korundu. Hesap kimliği uydurulmaz ve denetimler atlanmaz. Keşif ve yetenek kapsamını gerçekten çalıştırılabilen sağlayıcılardan açıkça ayırmak için `README.md`, [`AI_INSTALL.md`](../../AI_INSTALL.md), `docs/ADAPTERS.md`, `docs/USAGE.md`, `docs/INSTALLATION.md`, `docs/ADAPTER_SDK.md`, `KNOWN_LIMITATIONS.md`, `ARCHITECTURAL_INVARIANTS.md` ve `LIVE_SMOKE_TEST_PLAN.md` güncellendi.
