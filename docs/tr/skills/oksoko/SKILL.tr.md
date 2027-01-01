---
name: oksoko
description: Oksoko’yu amaca göre kurun; durum sorgularını, incelemeleri, yalıtılmış değişiklikleri ve onaylı kurtarmayı desteklenen yerel komutlarla yönetin.
---

# Oksoko

Sohbetin dilini kullanın. Yol seçmeden önce `oksoko --version`, kurulu komutun `--help` çıktısını ve ilan edilen MCP araçlarını kontrol edin. Kullanıcı onayı ve yerel kanıtlara göre tam projeyi, istemciyi, profili ve kapsamı belirleyin. Olmayan seçenek veya araç adı uydurmayın. Kimlik bilgilerini, özel yapılandırmayı ve oturum kodlarını istemlere, sonuçlara veya günlüklere koymayın.

## Kurulum

Önce amaca karar verin: **yapay zekâ istemcisi**, **Web Paneli**, **isteğe bağlı Telegram** veya bunların birleşimi. `AI_INSTALL.md` içindeki yerel plan, maskelenmiş önizleme, onay, doğrulama ve geri alma adımlarını izleyin. Uygun kurulum ve hizmetleri yeniden kullanın. Kuruldu, oturum gerekli/denetlenmedi, hazır ve doğrulanmış tamamlanma durumlarını ayrı bildirin. İlk görev için tek hazır profil yeterlidir. Kullanıcı hesapları atlarsa mevcut istemciyi de kullanmayın. Sıfır bağlı ajanla çevrimdışı demo sunun: `oksoko try --json` Git gerektirir; Panel demosu da kullanılabilir. Hesap denetimi, yapılandırma yazımı, hizmet başlatma, proje kaydı ve ayrıcalıklı işlemleri keşif dışında tutun.

#### Sıfır-Terminal Kuralı

Teknik olmayan biri yardım istediğinde veya kullanıcı yalnızca depo bağlantısını verip Oksoko’yu kurmanızı istediğinde bu kuralı uygulayın. Claude Code, Codex veya Antigravity’de önerilen adımları sade dille açıklayın, sohbetten onay alın ve yerel komutları kendiniz çalıştırın. Kullanıcının dilini kullanın ve kısa, anlaşılır sonuç verin. Komutları kullanıcıya çalıştırması için yapıştırmayın; terminal açmasını veya `claude`, `codex login`, `agy`, `oksoko agents profile-add`, `oksoko agents billing-ack` çalıştırmasını istemeyin. `CLAUDE_CONFIG_DIR`, `CODEX_HOME` veya başka bir ortam değişkeni ayarlatmayın. Anahtar dosyasını okutmayın, Telegram sayısal kimliğini aratmayın.

- **Oturum açma.** `oksoko auth signin start --provider <provider> [--profile NAME] --json` `panel_required` döndürür. Eşleştirilmiş Panel’de **Ajanlar & Kota** bölümünü açın, hesabı seçin ve **Tek Tıkla Oturum Aç ↗** düğmesini kullanın. Cihaz veya dönüş kodu adımını orada tamamlayın. Kullanıcı yalnızca yapay zekâ istemcisini seçip Panel hizmetini atladıysa kişisel oturum açma için gözetimli geçici `oksoko web --open` (ekransız sunucuda `oksoko web --pair`) başlatmayı önerin ve sonra süreci durdurun; Panel hizmetini etkinleştirmek ayrı onay ister. `oksoko auth signin status <flow_id> --json` adresi ve kodu vermez. Kimlik bilgilerini gizli tutun. İş göndermeden önce seçilen profil ve projenin faturalama ve yönlendirme uygunluğunu doğrulayın.
- **Ayar çakışması (`settings_override`).** Ayrı temiz profilin mevcut ayarları koruyacağını açıklayın. Bir kez onay alın ve `oksoko agents profile-create-clean <provider> --confirm` komutunu kendiniz çalıştırın. Eşleştirilmiş Panel’de dönen profili seçin. Ayrı hesap istenirse aynı yolu kullanın.
- **Doğrulanmamış abonelik (`billing_unverified`).** Oksoko’nun ücretli API’den ayrı sağlayıcı aboneliğini kullandığını açıklayın. Kullanıcı hesabın abonelik kullandığını ve aşımın kapalı olduğunu açıkça onaylasın; sonra `oksoko agents billing-ack <profile> --confirm` çalıştırın. Ücretli API’ye geri dönüşü kapalı tutun ve profili yeniden doğrulayın.
- **İsteğe bağlı Web Paneli.** Onayla masaüstünde `oksoko web --open`, ekransız sunucu veya telefonda `oksoko web --pair` çalıştırın. Eşleştirmede yalnızca 8 karakterli kodu iletin. Erişim anahtarlarını gizli tutun.
- **İsteğe bağlı Telegram.** Panel’de **Ayarlar → Telegram** bölümünü açın. Kullanıcı BotFather token’ını özel alana girsin, QR kodunu tarasın veya eşleştirme bağlantısını açsın ve görünen hesabı onaylasın. Botu servis denetimlerinden kontrol edin/başlatın. Token’ı veya ham durum çıktısını sohbete koymayın.

Bu akışları kullanmadan önce kurulu CLI’ın desteğini kontrol edin. Komut yoksa, yerel çalıştırma engelliyse veya Panel oturum açmayı başlatamıyorsa etkilenen adımı sade dille bildirin ve çalışan onaylı adımlarla sürdürün. Sıfır-terminal kuralını koruyun.

#### Kurulum ve hesap seçimi

1. Oksoko kurulu değilse onaylı kaynak içindeki `AI_INSTALL.md` dosyasını izleyin. Python 3.11 veya üzerini kontrol edin. Python eksik/eskiyse önce uyumlu kurulu sürümü arayın. Yoksa desteklenen Linux paketini veya macOS/Windows resmî Python kurucusunu önerin. Kurucu, kaynak ve hedefi açıklayıp Python kurma, sistem paketlerini değiştirme veya yönetici işlemi öncesinde açık onay alın. Politika ya da izin engelini açıklayıp izin verilen kurulumla devam edin. [Resmî Python indirmeleri](https://www.python.org/downloads/)
2. `claude`, `codex` ve `agy` komutlarını başlatmadan bulun. `oksoko --json setup check` kullanın; Oksoko veya Python yoksa Linux/macOS’ta PATH ve `~/.local/bin` içindeki çalıştırılabilir dosyaları kontrol edin. Bulunan CLI’ları bildirin. Yalnızca Antigravity IDE varsa yönetilen görev için resmî `agy` CLI ve doğrulanmış oturum gerektiğini söyleyin.
3. Eksik istemciler dahil hangi hesapların bağlanacağını bir kez sorun. Mevcut istemciyi sunun; bazılarını veya hepsini atlama olanağı verin. Seçilen istemci eksikse sağlayıcının desteklenen yükleme yöntemini ve hedefi açıklayın; indirme/kurma öncesi açık onay alın. Yöntem yoksa veya engelliyse istemciyi atlayıp onaylı çalışan istemciyle ya da çevrimdışı devam edin. Kurulumdan sonra komutun bulunup `--version` vermesini doğrulayın. [Claude Code](https://code.claude.com/docs/en/setup) · [Codex CLI](https://developers.openai.com/codex/cli/) · [Google Antigravity](https://antigravity.google/)

#### Profilleri doğrulama ve izin verme

- Varsayılan yerel oturum için `claude`, `codex` veya `agy` profil kimliğini kullanın. Temiz profiller POSIX’te `0700` izinli, kullanıcıya ait mutlak yollar olsun. Varsayılan ayarlardan, diğer profillerden, kayıtlı projelerden ve Oksoko durumundan ayrı tutun; profil kökü ev dizinini kapsamasın. Kimlik dosyalarını istemlere, günlüklere veya proje kopyalarına taşımayın.
- Sağlayıcıya bağlanabilecek denetimler için onay alın ve hedef profilin oturum/faturalama kanıtını `oksoko agents inspect <profile> --json` ile inceleyin. Panel kurulumu seçildiyse aynı profil için **Seçili profilleri doğrula** kullanın. Ham hesap ayrıntılarını gizli tutun. Erişilemeyen/doğrulanamayan profili dışarıda bırakın; hesap değişince veya Panel yeniden başlayınca tekrarlayın.
- Kullanıcı onayıyla hedef projenin izin listesini `oksoko init --allow` veya `oksoko config --allow` ile kaydedin/güncelleyin. Mevcut onaylı girdileri koruyun. Antigravity için commit içeren Git checkout’u ve başarılı kullanım/kredi kontrolleri gerekir. Yalıtılmış `workspace_write` işlerini alır. Salt okunur ve yalnızca sohbet kapsamındaki işleri ancak sahibi `os_readonly_sandbox` ayarını açtıysa alır (Linux). İncelemeler için başka bir ajan seçin.

#### İstemci kurulumu, yükseltme ve kurtarma

İlk kurulumda ve yükseltmede `oksoko integrate --audit` çalıştırın. `oksoko integrate --apply` ile önizlerken `--profiles` ve `--mode` değerlerini açıkça verin. `--skip-blocked`, sembolik bağlantılı, okunamayan veya bozuk dosyası bulunan ilgisiz profili atomik olarak atlar; varsayılan davranış fail-closed kalır ve engellenmiş `owner_key` asla atlanmaz. `skill_only` Skill’i kurar; `multi_project_readonly` MCP de isteniyorsa önerilir; `multi_project_workflows` için ayrıca açık iş akışı onayı gerekir. Önizlemeyi inceledikten sonra aynı seçeneklerle `oksoko integrate --apply --confirm` çalıştırın. Ardından Claude Code, Codex veya Antigravity’yi yeniden başlatın ya da yeni oturum açın; Skill ve seçili araçların bulunduğunu doğrulayın. Yedek kimliğini saklayın. `oksoko integrate --rollback <id>` ile geri almayı önizleyip onaydan sonra `oksoko integrate --rollback <id> --confirm` çalıştırın. İstemci sonradan kendi ayarını yazdıysa geri alma otomatik olarak yalnızca Oksoko girdisini geri yükler (önizlemede `restore_entry` olarak görünür), istemcinin sonraki ayarlarını korur; Oksoko girdisi, bir Skill veya sahip anahtarı değiştiyse durur.

Çok projeli MCP için `oksoko mcp-serve --multi-project` kullanın. Hedef belirsizse `oksoko_projects` çağırıp kullanıcıdan seçim alın. Her proje çağrısında kanonik `project_path` gönderin; iz bulunamadı diye sessizce proje değiştirmeyin. Projeler arasında okuma yalıtımı sözü vermeyin: salt okunur yerel CLI ajanları dosyaları değiştiremez, ancak hesabınızın okuyabildiği diğer dosyaları okuyabilir. Kullanıcı okumanın teknik olarak projeyle sınırlanmasını isterse `oksoko run` veya `oksoko work submit` komutunda `--read-limit project` (`oksoko_work_submit` aracında `read_limit: "project"`) kullanın; Oksoko bunu sağlayamayan yerel CLI ajanlarını başlatmadan reddeder.

Kayıtlı yoldaki dizin kimliği değiştiyse (ENV1) o dizinde `oksoko rebind` ile önizleyin. Proje kimliğini ve yeni dizini doğrulayın. Yalnızca onay ve `can_rebind` doğruysa `oksoko rebind --confirm` çalıştırın.

İstenen, planlanan ve bildirilen profil, model ve eforu ayrı raporlayın. Gözlenen kota/zamanı, kayıtlı devri ve sonucu ekleyin. Eksik kanıtı bilinmiyor olarak belirtin; plandan yürütme sonucu çıkarmayın. Yeni kurulumlar ve projeler varsayılan olarak `SMART_ROUTING` kullanır (mevcut açık politikalar korunur); `oksoko config --show` ile `global_routing_policy` ve `project_routing_policy` değerlerini inceleyin, yeni proje varsayılanı için `--global-routing-policy POLICY`, geçerli proje için `--routing-policy POLICY` kullanın. Doğrudan CLI ve TEAM çalıştırmaları, son 60 günde en az 3 karşılaştırılabilir doğrulanmış sonuç varsa rol başına `AUTO` ile aynı doğrulanmış geçmiş kuralını uygular, yoksa kotaya ve desteklenen zorluk temelli efora döner; açık seçenekler ve kayıtlı tercihler önceliklidir.

Üç kararı ayrı alın. Kullanıcı nerede çalışacak? Bulunan hesaplardan hangileri iş yapacak? Bu istemci hangi yetkileri kullanacak? Mevcut seçenekleri kendiliğinden sunun, yalnızca onaylananları açın. Giriş, Ayarlar ve yeniden başlatma sonrasında seçimleri koruyun. Tek uygun hesap yeterlidir. Başka uygulamaların kayıtlarını, engelli profilleri ve daha geniş yetkili eski bağlantıları açık onay olmadan değiştirmeyin.

- **Yalnız Skill** (`skill_only`) mevcut MCP ayarlarına dokunmaz. Yeni oturumda Skill’in yüklendiğini doğrulayın ve yerel CLI üzerinden `oksoko --json setup check` çalıştırın.
- **Projeleri izle** (`multi_project_readonly`) yalnızca bilgi verir. **Görev gönder ve sonuç al** (`multi_project_workflows`) ayrıca onay gerektirir. İkisi de dosya yazma izni vermez. Yönetilen işçilere denetim araçlarını açmayın.
- Çok projeli bağlantı proje kaydından önce kurulabilir. Mevcut tek proje bağlantısı uygunsa koruyun. Projeye özel işlemlerde izinli ve kayıtlı projeyi açıkça seçin. Yeni oturumda Skill’i, canlı MCP bağlantısını ve araç listesini doğrulayın. Çok projeli MCP’de önce `oksoko_projects`, ardından seçilen kanonik `project_path` ile `oksoko_status` çağırın. Yalnızca iş akışlarında `oksoko_work_submit` ve `oksoko_work_status` bekleyin. Yapılandırma denetimi, uzaktan kontrol veya panel sınaması tek başına istemcide keşfi doğrulamaz (`client_session_verified: false`).

Tek bir sonraki adımı gösterin. Çevrimdışı kalana demoyu önerin. Hazır hesap yoksa giriş veya seçilen profili doğrulama adımına dönün. Hesap hazır ama proje yoksa hedef klasörü kaydetmeyi önerin. İş akışlarında izinli panelin veya `oksoko work serve` çalıştırıcısının etkin olduğunu denetleyin. CLI veya iş akışı izni varsa “README.md dosyasındaki ilk başlığı aktar” şeklinde salt okunur bir görev önerin. Onayla bir kez gönderin, başlığı kontrol edip yanıtı aynı sohbete getirin. Kesintiden sonra aynı sahip ve projeyle aynı işi bulun. Sonucu gösterdikten sonra alındı onayı verin.

Yerel MCP `oksoko_read_memory` kipini kendiniz seçin. Destekleniyorsa yeni bağlamda imleçsiz `{"mode":"auto"}` ile başlayın. Eski `full` (varsayılan), `summary`, `delta` ve `search` kiplerini koruyun. Küçük ve eksiksiz bir `full` yanıtından sonra kısa notu tekrar okumak için imleçsiz eski `full` isteğini kullanabilirsiniz. Büyük bir `summary` sonrasında yalnızca görünümün tamamını aynı oturum ve kapsamda koruyorsanız son `cursor` ve `context_retained: true` ile `auto` isteğini yineleyin. İmleci tüm değişiklikleri işledikten sonra güncelleyin. `reset: true` dönerse görünümü tümüyle değiştirin. Devir, sıkıştırma, yeniden bağlantı, sahip, proje veya yetki değişimi, geçersiz imleç ya da bağlam kaybında eski görünümü ve imleci atın. Yalnızca geçerli izinle baştan başlayın. Eksik veya kesik bağlamda ya da tam metin gerekirse `full` isteyin. Kaynak dosyaları doğrudan okuyun. Bellek yürütme, test veya K01 okuma kanıtı sayılmaz, yazma veya tekrarlama izni vermez.

Oksoko Türkçe ve İngilizce ana isteği yerel olarak sınıflandırır. “Giriş hatasını incele ve düzelt” bir düzeltmedir. Yalnız inceleme salt okunur kalır. İstek metni yetki vermez. “Fix README typo” ile “Migrate DB data” aynı uzunluktadır. Veri riski, belirsizlik, bağımlılıklar, kapsam ve etkilenen alanlar eforu artırabilir.

`SMART_ROUTING` önce proje, rol, yetki, araç, desteklenen model, hesap havuzu ve kota uygunluğunu denetler. Son 60 günde üç karşılaştırılabilir doğrulanmış iş yoksa kota ve desteklendiğinde zorluğa uygun efor kullanılır. Başarı oranı uydurmayın. Açık tercihler, kayıtlı ayarlar ve `MAX_QUOTA` korunur. Uygun sabit kontroller veya doğrulanmış bağımsız incelemeler sonraki benzer seçimleri kendiliğinden etkileyebilir. Sahibin kararı ve güçlü kanıtlar önceliklidir. Aynı ailedeki ikinci profil bağımsız doğrulama yapamaz. Yeniden deneme ve bağlantı örnek sayısını artırmaz. Kota ve oturum kesintileri tek başına kaliteyi göstermez.

Sürecin sorunsuz kapanmasını, yanıtı, eksiksiz teslimatı, doğrulamayı ve uygulamayı ayrı değerlendirin. Eksik klasörü, reddedilen okumayı, kesik yanıtı ve dayanağı olmayan sayımı belirtin. Dosya listesini istenen klasörle karşılaştırın. Ajanın “testler geçti” demesi komut kaydı sayılmaz. Kanıt eksik veya çelişkiliyse belirsizliği ve doğrulanmış başarısızlıkları gösterin.

K01 için gönderimden önce `source_preflight` kaydını kontrol edin. Eksik yolları ve inceleyicinin geçerli sınırını açıklayın (en fazla 24 dosya, dosya başına en çok 36.864 bayt). Düzeltme veya ayrı incelemeler önerin. Makbuz koşulunu kendiliğinizden kaldırmayın. Normal inceleme kaynağın tümünün gösterildiğini kanıtlamaz.

Oksoko Python ve Node testlerinin yanında `php artisan test`, `vendor/bin/phpunit` ve `composer test` komutlarını tanır. Sınıflandırma komut çalıştırmaz. PHP için tamamlanmış komut kaydı, çıkış kodu ve `OK (2 tests, 3 assertions)` gibi en az bir testin çalıştığını gösteren çıktı gerekir. Yardım, kuru çalışma, listeleme, boş paket veya yalnızca sıfırla çıkan Composer betiği yeterli değildir. Bilinmeyen komutu tanımak için çalıştırmayın. Sabit kontrolleri aynı işe, denemeye ve teslimat manifestinin özet değerine bağlayın. **Yama karşılaştırmasında kabul denetimleri kapalıdır.** Bir komutun tanınması çalıştırma izni vermez.

Görevin başlatıldığı projede `oksoko task-status TASK_ID_OR_KEY --receipt` ile görev ve alt görevlerin başlatma kayıtlarını, denetim sonuçlarını ve teslimat durumunu inceleyin. Doğrudan yazmada `observed_in_project` başkalarının eşzamanlı değişikliklerini de içerebilir. Saklanan çalışma kopyalarını ve teslimatları `oksoko status --json` ile inceleyin. Uygulama veya ret sonrasında kalan kopyalar da hesaba katılır. Paylaşılan işin durumunda saklanan kopyaların boyutları `private_copy_bytes` ve `older_copy_bytes` alanlarında gösterilir. Boyut `null` ise bilinmiyor demektir.

Platform engellemesiz boru işlemlerini desteklemiyorsa `warm-codex` sağlayıcıyı sorgulamadan ve tur makbuzu oluşturmadan durur.

Paylaşılan iş akışlarında tek istek kimliğini ve dönen iş kimliğini saklayın. Planı ve seçim gerekçesini gösterin. Bağlıyken `oksoko_work_status` (`follow_seconds: 20`) veya `oksoko work status JOB_ID --follow 20 --attribution` ile izleyin. Yeniden bağlanınca aynı arayüzde ilk projeyi ve iş sahibini doğrulayın. Bekleyen kimlikleri yeniden sorgulayın ve `oksoko_work_missed` ya da `oksoko work missed` çıktısını inceleyin. `jobs` içindeki ilgili sonuçları, başarısızlıkları ve iptalleri bir kez gösterin. Yalnızca sonucu kullanıcıya iletilen bitmiş işler için `oksoko_work_ack` veya `oksoko work ack JOB_ID` ile alındı onayı verin. `attention` içindeki işleri (`paused_quota`, `blocked`, `needs_review`, `interrupted`) ayrı bildirin ve bunlara alındı onayı vermeyin. Listeleri okumak işlerin durumunu değiştirmez. Telegram bildirimini yinelemeyin. Kapalı istemci sonucu göstermek için yeniden bağlantı bekleyebilir.

Kota duraklamasında kayıtlı kanıtı kontrol edin. Yalnızca güvenli ve bitmemiş bir adımı izinli, uygun bir hesaba devredin. Tamamlanan işi veya gerçekleşip gerçekleşmediği belirsiz bir yazmayı ya da dış işlemi tekrarlamayın. Bağlantı koparsa durumu sorgulayın. Yetki reddinde izin bekleyin. İptalde durun.

Yanıtı, değişen dosyaları, kontrolleri ve uygulama durumunu ayrı bildirin. Her rol için istenen, önerilen, adaptöre iletilen ve sağlayıcının bildirdiği profil, model ve eforu ayırın. Geçen süreyi ve kayıtlı devirleri gösterin. Sağlayıcının bildirdiği giriş, çıkış ve önbellek tokenlarını ayrı verin. Önbelleği iki kez saymayın. Eksik değerleri bilinmiyor olarak işaretleyin. Hesap kotasının gözlem zamanını, dönemini ve sıfırlanma anını belirtin. Ortak havuzdaki değişimi tek işe yüklemeyin.

## Kullanıcı isteğini yönlendirme

| İstek | Desteklenen yol |
|---|---|
| Yerel bilgiyi sorgulama veya yönlendirmeyi açıklama | Önbellekli kanıtla `oksoko --project "$PROJECT" --json status` veya `oksoko --project "$PROJECT" --json route explain` kullanın. Salt okunur MCP’de ilan edilen durum/yönlendirme araçlarını kullanın. Dosya gerektirmeyen ve sağlayıcı yanıtı isteyen yeni soru için `run --mode chat --scope chat_only` önerin. |
| Proje dosyalarını inceleme veya ikinci görüş | Paylaşılabilecek içeriği ve hedef profili netleştirin. `run --mode solo --scope read_only --agent PROFILE` kullanın; kanıt ve dosya başvurusu isteyin. |
| Dosyaları ayrı kopyada değiştirme (varsayılan) | Yolları, kontrolleri, profili ve yazma kapsamını teyit edin. `run --mode team --scope workspace_write --delegate-agent PROFILE --delegate "TASK" "BRIEF"` kullanın. Teslimatı inceleyip önizleyin; onayla özeti ayrıca uygulayın. |
| Dosyaları doğrudan değiştirme | Yalnızca kullanıcı asıl klasörde düzenleme istiyorsa `run --mode solo --scope workspace_write --agent PROFILE` kullanın. İncelenecek teslimat olmadan ajanın doğrudan yazacağını önce açıklayın. |
| Model veya efor seçme | `route explain --model MODEL --effort EFFORT` ile profil/model yeteneği ve önbellekli uygunluğu kontrol edin. Bu, yalnızca ön kontrol kanıtıdır. Onayla `run` komutuna değerleri aktarın. `--delegate-effort` değiştirmedikçe efor işçiye de uygulanır; boş efor sağlayıcı varsayılanıdır. Konsülde `profile@model:effort` seçin. Sonuçta fiilî seçimi kanıtla doğrulayın; bilinmiyorsa bildirin. Tek görev tercihinde kalıcı profil değiştirmeyin. |
| Soru/öneri üzerine ortak konsül | Paylaşılan iş akışı ve sentez için `work submit --mode council --request-id ID "BRIEF"` kullanın. Dosyalar gerekiyorsa ve yapılandırılmış kökün altındaysa onaylı `--project` ekleyin. Katılımcı ve çalıştırıcı kapsamını teyit edin; kimliği `work status JOB_ID` ile izleyin. |
| Projeye özel konsül incelemesi | Açıkça onaylanmış uygun üyelerle `oksoko --project "$PROJECT" council run "BRIEF" --members PROFILE_A,PROFILE_B` kullanın. Aynı projede `council status COUNCIL_ID --json --strict` ve `council show COUNCIL_ID` ile kapsam/bulguları inceleyin. `--fix` yalnızca yalıtılmış düzeltme ve denetim onaylıysa kullanılır. |
| Durum veya hata | İlk makbuzu kullanın. Aynı projede `task-status TASK_ID_OR_KEY`, `trace TASK_ID` veya `logs --task TASK_ID` komutlarını `--json` ile çalıştırın. Paylaşılan iş/konsül için `work status JOB_ID` ya da `council status COUNCIL_ID --json` kullanın. Gözlenen durumu, hata kodunu, kayıtlı çıktıyı ve insan eylemini ayrı bildirin. |

Gerçek sağlayıcı çağrısı, dosya paylaşımı, yazma, kuyruk değişikliği ve ücret için çalıştırmadan önce onay alın. İstek kimliğini koruyup yeniden denemeden önce mevcut makbuzları inceleyin. Ayar veya faturalama hatasında kurulum kurallarını izleyin; operatör yeni adıma onay verene kadar asıl isteği bekletin.

### Yalıtılmış işi yalıtılmış tutma

- Kullanıcı ayrı kopya, incelenecek teslimat veya asıl klasöre dokunulmamasını isterse TEAM kipinde işçi devredin. Yalıtım kurulamıyorsa SOLO `workspace_write` kipine geçmeyin. Nedeni bildirin ve sorun.
- Yalıtılmış kopya son commit’ten başlar. Commit edilmemiş değişiklikler kopyada bulunmayacaksa kullanıcıya söyleyin.
- Yalıtım için en az bir commit içeren Git projesi gerekir. Kullanıcı projesinde kendiliğinizden `git init`, commit, stash çalıştırmayın veya dal değiştirmeyin. Önce dosyaları ve commit iletisini belirterek onay alın.
- Oksoko teslimatı çalışma ağacına uygular, commit’i kullanıcıya bırakır. İş sonrasında `git status` çalıştırıp gerçekte değişen klasörü bildirin.

### Yalnızca onaylı işi sürdürme

- Yönetilen proje işinde aynı projedeki `status`, `task-status`, kayıtlı kontrol noktasını ve etkin kilidi inceleyin. `oksoko --project "$PROJECT" --json resume` projedeki birden çok sıradaki/duraklatılmış işi sürdürebilir; bu kuyruk kapsamı için onay alın ve bekleme politikasına uyun. Yalnızca bir işe onay varsa proje çapında komutu kullanmayın. Makbuz özgün istem veya insan incelemesi istiyorsa bekletip sahibinden uzlaştırma isteyin.
- Paylaşılan iş için `work status JOB_ID` ile çıktıyı inceleyin; onaylı `paused_quota` işi için `work resume JOB_ID` kullanın. `needs_review` durumunda aynı komut yarıda kalan salt okunur adımı yalnızca önizler. Önizlemeyi kullanıcıya gösterin, `--confirm` seçeneğini (MCP’de önizlemenin `digest` değeriyle `confirm`) ancak kullanıcı kabul edince ekleyin. Makbuzu yeniden kontrol edin.
- Proje konsülünde mevcut raporları ve durma durumunu inceleyin. Açık yeniden deneme onayıyla asıl checkout’ta `oksoko --project "$PROJECT" council retry COUNCIL_ID` kullanın. Tutulan Round 2 üyesi/bölümü ve `--resume-chair` ayrı ayrı onay ister. Desteklenen seçeneklerle kapsamı ve sentezi yeniden kontrol edin.

## İstemci yapılandırmasını önizleme

Mutlak proje yolunu ve hedef Oksoko durumunu vererek `oksoko --project "$PROJECT" --json integrate --dry-run` çalıştırın. Salt okunur stdio girdisini ve hedef istemci profilini/dosyasını inceleyin. Oluşturulan mutlak komut, argüman ve ortamı koruyun. Önizleme Claude Code JSON, Codex TOML ve Antigravity sunucu girdisini verir. Antigravity CLI, hedef yerel profilde `agy mcp add` ile kaydedebilir. ACP ana makinesi oturum açarken girdiyi stdio sunucusu olarak verebilir. Onaylı yapılandırmayı uygulayıp oturumu yeniden başlatın. Araç keşfini ve proje bağını doğrulayın.

## Güncelleme kontrolü (işi iletmeden önce)

Kullanıcının isteğini alan yerel ajan iş ayırmadan, paylaşılan iş göndermeden veya çalıştırmadan önce Oksoko’yu kontrol eder. Önce kararlı istek kimliğini belirleyin. `oksoko_external_worker_preflight` içindeki `update` veya ACP `initialize` sonucundaki `_meta.oksokoUpdate` bilgisini okuyun. Önbellekli durum bilinmiyorsa ve operatör sürüm sorgusunu açıkça onayladıysa operatörün etkinleştirdiği harici MCP’de, yalnızca iş akışı bağlantısı dahil, bir kez `oksoko_update_check` ile yenileyin. Onaylı sorgu kurulu CLI’da `oksoko --json update check --refresh` ile de yapılabilir. Gözetimsiz istekleri duraklatmayın.

Etkileşimli oturumda yeni sürüm biliniyorsa kurulu sürümü, yenisini ve resmî sürüm bağlantısını gösterin. İstek iletilmeden önce aynı sohbette operatöre güncelleme isteyip istemediğini sorun. Yalnızca açık onay ve `apply_supported` true ise belgelenen uygulama yolunu kullanın. Reddederse, durum bilinmiyorsa veya istek gözetimsizse mevcut kurulumda hemen devam edin. Onaylı güncellemeden sonra yeni Oksoko sürecine bağlanın; sürümü, aynı proje ve sahip bağını doğrulayıp özgün kimlikli isteği iletin. ACP’de aynı `_meta.idempotencyKey`, sahip ve işçi bağını koruyun. İş zaten gönderildiyse yeniden denemeden önce makbuzunu bulun.

Güncelleme özelliği olmayan eski ikili dosyada bu Skill’i keşif için kullanın. Eski komut PATH’teyken incelenmiş [resmî kararlı sürüm checkout’undaki](https://github.com/oksoko-ai/oksoko/releases) yardımcıyı `python3 -I -B /path/to/reviewed-release/scripts/update_from_legacy.py check` ile çalıştırın. Sürüm kabulünden sonra ve `apply_supported` raporlanırsa `apply VERSION --confirm` kullanın. Hizmet yöneticili/paketli kurulumda kurulum sahibinin dağıtım yöntemini kullanın; karar verilene kadar isteği iletmeyin. Güncelleme yeteneği veya yardımcı yoksa eski ikilinin olağan davranışı sürer.

## Sınırları belirlenmiş işi gönderme ve doğrulama

Proje, profil, çıktı, izinli yollar ve etkiler, izin kapsamı ve zaman aşımında anlaşın. Sohbet için `chat_only`, inceleme için `read_only`, yalnızca onaylı düzenleme için `workspace_write` kullanın. Aynı istek için aynı idempotency key’i koruyun. Örnek onaylı `codex-2` profilini kullanır:

```bash
oksoko --project "$PROJECT" --json run --agent codex-2 --mode solo \
  --scope read_only --timeout 120 --idempotency-key "$REQUEST_KEY" \
  "Summarize README.md in five bullets and cite the relevant sections."
oksoko --project "$PROJECT" --json task-status "$REQUEST_KEY" --receipt
```

Görev kimliğini kaydedin, son durumu ve gerekli insan eylemini kontrol edin, çıktıyı istek kapsamı ve kaynaklarla karşılaştırın. Sonuç eksik/kesintiliyse yeni iş başlatmadan önce mevcut isteği bulun. Yan etki olasılığında kör yeniden oynatmayı önlemek için `--has-external-side-effects` kullanın. Yazma işçisi teslimatında `oksoko --project "$PROJECT" deliverables inspect TASK_ID` ve `... preview TASK_ID` ile inceleyip uygun kontrolleri yapın. Yalnızca onaydan sonra aynı projede `deliverables apply TASK_ID --confirm --expect-manifest-sha256 APPROVED_DIGEST` ile uygulayın. Reddedilen teslimatı `deliverables discard TASK_ID --confirm --expect-manifest-sha256 REVIEWED_DIGEST` ile atın. Bekletilmesi istenen teslimatı uygulamayın veya atmayın.

## İsteğe bağlı yerel External Director

External Director destekleyen sürümde proje bağlı stdio sunucusu önizlemek için integrate dry-run’a `--external-worker PROFILE --external-owner-key-file ABSOLUTE_PATH --external-dispatch` ekleyin. Proje dışındaki özel bir owner key dosyası kullanın. Açık yerel onayla yalnızca sahibi okuyabilen dosyada 32 rastgele baytı 64 küçük harfli onaltılık karakter olarak oluşturun. İçeriği isteme, terminal çıktısına veya günlüklere koymayın. Tek işçi yolu salt okunurdur ve seçili profili kullanır.

Bağı ve önbellekli kotayı incelemek için `oksoko_external_worker_preflight` kullanın. Kararlı istek kimliğiyle `oksoko_external_job_reserve`, dönen iş kimliği ve aynı açıklamayla `oksoko_external_job_start` çağırın. Sonucu `oksoko_external_job_receipt` ile okuyun. Kesintide yeniden bağlanıp aynı makbuzu arayın. Onaylı iptal için `oksoko_external_job_cancel` kullanıp durumu kontrol edin. Son sağlayıcı uygunluğu başlatma anında değerlendirilir.

## Analiz ve iş birliği kipleri

Kurulu sürüm `oksoko work` sunuyorsa ve kullanıcı çalıştırıcı istiyorsa web hizmeti kapalıyken `oksoko work serve` ile yerel kuyruğu başlatın. `work submit --mode MODE --request-id ID`, `work status JOB_ID` ve `work cancel JOB_ID` kullanın. MCP, operatörün etkinleştirdiği `--external-workflows` bağlantısında owner key ve kayıtlı projeyle eşleşen `oksoko_work_*` araçlarını sunar. İki giriş de aynı Panel iş hizmetini kullanır. Her amaçlanan işe tek istek kimliği verin.

Autopilot için açık UTC ofsetli bir saat alın, kesin programı kullanıcıya gösterin ve yalnızca açık onaydan sonra görüntülenen özeti `work approve JOB_ID --digest DIGEST` veya `oksoko_work_approve` ile uygulayın. Onay tek bir önerilen program içindir.
