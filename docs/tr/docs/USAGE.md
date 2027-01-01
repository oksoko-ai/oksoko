# Oksoko kullanım kılavuzu

> Bu sayfa [İngilizce aslının](../../../docs/USAGE.md) çevirisidir. Fark olursa İngilizcesi geçerlidir.

## İlk görev ve sonuç takibi

Onaylı hesabı ve README.md içeren kayıtlı projeyi seçin. **Çalış** ekranında “Dosyaları değiştirmeden README.md içindeki ilk başlığı aktar” deyin. Göndermeden önce kapsamı ve olası çağrıları inceleyin. Yanıtı dosyayla karşılaştırın. Analiz tek profille bile planlama, adım başına bir işçi çağrısı, sentez ve uygun incelemeler içerebilir. Otomatik kipte basit bir özeti tek ajan yazabilir. Kesin tüketim önceden bilinmez.

Düzenlemede doğrudan SOLO yazımı çalışma klasörünü hemen değiştirir. TEAM yazımı incelemeye ayrı bir kopya sunar. Uygulamayı onaylamadan önce farkı ve testleri kontrol edin. Telefonda aynı işi açıp teslimatı inceleyin ve gerekirse uygulamadan önce düzeltme isteyin.

Doğrudan CLI görevinde istek anahtarını saklayın. Görevin başlatıldığı projede `oksoko task-status TASK_ID_OR_KEY --receipt` ile görev ve alt görevlerin başlatma kayıtlarını, denetim sonuçlarını ve teslimat durumunu inceleyin. Doğrudan yazmada `observed_in_project` başkalarının eşzamanlı değişikliklerini de içerebilir.

Saklanan çalışma kopyalarını ve teslimatları `oksoko status --json` ile inceleyin. Uygulama veya ret sonrasında kalan kopyalar da hesaba katılır. Paylaşılan işin durumunda saklanan kopyaların boyutları `private_copy_bytes` ve `older_copy_bytes` alanlarında gösterilir. Boyut `null` ise bilinmiyor demektir.

Panel görevinde İşler bölümündeki kaydı açın. Aşağıdaki paylaşılan iş akışı komutları ortak kuyruğa gönderilen işler için geçerlidir.

Paylaşılan iş akışlarında tek istek kimliğini ve dönen iş kimliğini saklayın. Planı ve seçim gerekçesini gösterin. Bağlıyken `oksoko_work_status` (`follow_seconds: 20`) veya `oksoko work status JOB_ID --follow 20 --attribution` ile izleyin. Yeniden bağlanınca aynı arayüzde ilk projeyi ve iş sahibini doğrulayın. Bekleyen kimlikleri yeniden sorgulayın ve `oksoko_work_missed` ya da `oksoko work missed` çıktısını inceleyin. `jobs` içindeki ilgili sonuçları, başarısızlıkları ve iptalleri bir kez gösterin. Yalnızca sonucu kullanıcıya iletilen bitmiş işler için `oksoko_work_ack` veya `oksoko work ack JOB_ID` ile alındı onayı verin. `attention` içindeki işleri (`paused_quota`, `blocked`, `needs_review`, `interrupted`) ayrı bildirin ve bunlara alındı onayı vermeyin. Listeleri okumak işlerin durumunu değiştirmez. Telegram bildirimini yinelemeyin. Kapalı istemci sonucu göstermek için yeniden bağlantı bekleyebilir.

Kota duraklamasında kayıtlı kanıtı kontrol edin. Yalnızca güvenli ve bitmemiş bir adımı izinli, uygun bir hesaba devredin. Tamamlanan işi veya gerçekleşip gerçekleşmediği belirsiz bir yazmayı ya da dış işlemi tekrarlamayın. Bağlantı koparsa durumu sorgulayın. Yetki reddinde izin bekleyin. İptalde durun.

Yanıtı, değişen dosyaları, kontrolleri ve uygulama durumunu ayrı bildirin. Her rol için istenen, önerilen, adaptöre iletilen ve sağlayıcının bildirdiği profil, model ve eforu ayırın. Geçen süreyi ve kayıtlı devirleri gösterin. Sağlayıcının bildirdiği giriş, çıkış ve önbellek tokenlarını ayrı verin. Önbelleği iki kez saymayın. Eksik değerleri bilinmiyor olarak işaretleyin. Hesap kotasının gözlem zamanını, dönemini ve sıfırlanma anını belirtin. Ortak havuzdaki değişimi tek işe yüklemeyin.

### Kontroller neyi gösterir

Sürecin sorunsuz kapanmasını, yanıtı, eksiksiz teslimatı, doğrulamayı ve uygulamayı ayrı değerlendirin. Eksik klasörü, reddedilen okumayı, kesik yanıtı ve dayanağı olmayan sayımı belirtin. Dosya listesini istenen klasörle karşılaştırın. Ajanın “testler geçti” demesi komut kaydı sayılmaz. Kanıt eksik veya çelişkiliyse belirsizliği ve doğrulanmış başarısızlıkları gösterin.

Oksoko Python ve Node testlerinin yanında `php artisan test`, `vendor/bin/phpunit` ve `composer test` komutlarını tanır. Sınıflandırma komut çalıştırmaz. PHP için tamamlanmış komut kaydı, çıkış kodu ve `OK (2 tests, 3 assertions)` gibi en az bir testin çalıştığını gösteren çıktı gerekir. Yardım, kuru çalışma, listeleme, boş paket veya yalnızca sıfırla çıkan Composer betiği yeterli değildir. Bilinmeyen komutu tanımak için çalıştırmayın. Sabit kontrolleri aynı işe, denemeye ve teslimat manifestinin özet değerine bağlayın. **Yama karşılaştırmasında kabul denetimleri kapalıdır.** Bir komutun tanınması çalıştırma izni vermez.

### Seçim geçmişten nasıl yararlanır

Oksoko Türkçe ve İngilizce ana isteği yerel olarak sınıflandırır. “Giriş hatasını incele ve düzelt” bir düzeltmedir. Yalnız inceleme salt okunur kalır. İstek metni yetki vermez. “Fix README typo” ile “Migrate DB data” aynı uzunluktadır. Veri riski, belirsizlik, bağımlılıklar, kapsam ve etkilenen alanlar eforu artırabilir.

`SMART_ROUTING` önce proje, rol, yetki, araç, desteklenen model, hesap havuzu ve kota uygunluğunu denetler. Son 60 günde üç karşılaştırılabilir doğrulanmış iş yoksa kota ve desteklendiğinde zorluğa uygun efor kullanılır. Başarı oranı uydurmayın. Açık tercihler, kayıtlı ayarlar ve `MAX_QUOTA` korunur. Uygun sabit kontroller veya doğrulanmış bağımsız incelemeler sonraki benzer seçimleri kendiliğinden etkileyebilir. Sahibin kararı ve güçlü kanıtlar önceliklidir. Aynı ailedeki ikinci profil bağımsız doğrulama yapamaz. Yeniden deneme ve bağlantı örnek sayısını artırmaz. Kota ve oturum kesintileri tek başına kaliteyi göstermez.

## Sonuç denetimi

```bash
oksoko task-status TASK_ID
oksoko council status COUNCIL_ID --strict --json
oksoko council show COUNCIL_ID
oksoko council retry COUNCIL_ID
oksoko quota history COUNCIL_ID
oksoko verify-readonly --check-tempdir --provider codex --json
oksoko verify-readonly --path . --pythonpath src:tests --receipt /tmp/verify.json -- python3 -B -m unittest discover -s tests -v
```

Kayıtlı projede gerçek `tsk-…` kimliğini veya ilk isteğin tekrarsızlık anahtarını kullanın. Konsülde `outcome` alanı çalışmayı, istenen ve rapor veren üyeleri, kanıt teslimini, kararları ve denetimi ayrı gösterir. Varsayılan çıkış kodları komutun çalışmasını bildirir. Örneğin çözülmemiş kararlarla tamamlanan koşu 0, duran koşu 1 döner. `--strict` diğer koşullarda başarılı sayılan eksik sonuç için 3 döner. İncelemedeki düzeltme hâlâ sahibinin onayını gerektirir. Tekrar denemesi sentezi geçersiz kılabilir.

Büyük raporlar dondurulup dizin ve içerik özetiyle parçalara ayrılır. İncelemeci kendisine verilen parçayı değerlendirmelidir. Eksik değerlendirme, değişen girdi veya belirsiz başlatma elle inceleme gerektirebilir. İtirazlar ve görüş değişiklikleri inceleme kayıtlarıdır. Önerilen düzeltmeye dahil etmek için kaynağa bağlı geçerli bir başkan kararı gerekir. Dizin kimliği değişirse özgün yolu doğrulayıp beklenen klasörü geri getirin veya incelenmiş yeni kopyayı ayrı kaydedin. Global tanılama kaydı yeniden bağlamaz.

Varsayılan `oksoko council retry ID` komutu yeniden denenmeye uygun başarısız veya atlanmış üyeleri ve ikinci turda planlanmış işleri ele alır. Bir 1. tur inceleyicisinin profili bu arada değiştiyse başkan raporları kullanamayacağı için 2. tur isteği gönderilmez. Oksoko bunu her 2. tur isteğinden ve başkana giden her istekten önce denetler. Bu yüzden sonradan yapılan bir değişiklik kalan istekleri durdurur. Bekletilen üyenin eksik değerlendirmesini `round_members` ve `round_2_parts` alanlarında bulun. Özgün çalışma kopyası değişmediyse `oksoko council retry ID --retry-held MEMBER --part PART_ID` yalnızca seçilen uygun değerlendirmeyi ister. `--part` verilmezse üyenin bekleyen parçaları da kapsama girer. `Source files:` satırı olan bir konsülde `--part` olmadan verilen `--retry-held MEMBER`, 2. tur planlanmadıysa ve okuması kalan diğer inceleyiciler kullanılabilir durumdaysa kaynak okuması doğrulanamayan 1. tur inceleyicisinin yeniden okumasını da sağlar. İncelemede yeni rapor kullanılır, ilk rapor `replaced_reports` altında kayıtlı kalır. Teslimi doğrulanmamış parçanın kayıtları yeniden denemeden önce uzlaştırılmalıdır. Bir 1. tur inceleyicisi çalışmaya başlamış olabilirken Oksoko durdurulursa bu inceleyici `interrupted_result` koduyla bekletilir ve ona yeniden sorulmaz, çünkü isteği yanıtlanmış olabilir. `Source files:` bildiren bir konsül her inceleyiciye gerek duyar. Bu durumda yeni bir konsül başlatın. Üye tekrarları kota tüketebilir ve önceki sentezi geçersiz kılabilir. Aynı çalışmada en fazla bir yeni salt okunur başkan görevi göndermek için `oksoko council retry ID --resume-chair` ile ayrı yetki verin. Üye veya parça tekrarına verilen yetki bu adımı kapsamaz. Devam adımı önce kayıtlı makbuzları uzlaştırır. Tüm üye değerlendirmelerinin tamamlanmış olması, kayıtlı başkan kaydı ve seçimi, çalışma kopyasıyla sentez girdisinin değişmemiş olması ve güncel iş kabulü gerekir. Başlatılmış olabilecek ancak makbuzu doğrulanamayan görev inceleme bekler. Sonucu `chair_continuation` alanında inceleyin. Bu adımda yazar ve denetçi görevi başlatılmaz.

### Kaynak inceleme kanıtı

K01 için önce `source_preflight` kaydındaki eksik dosyalara ve geçerli bayt sınırına bakın. Seçilen inceleyicinin sınırı daha düşük olabilir. Eksik yolları düzeltin veya daha küçük ayrı incelemeler üzerinde anlaşın. Yalnızca sahibinin onayıyla makbuzsuz normal incelemeye geçin. Raporda kesilme işaretinin alıntılanması tek başına kesilme kanıtı sayılmaz. Araç ve çıktı kayıtlarını kontrol edin.

İnceleme Git’te izlenen kaynakları gerektiriyorsa operatörün görev açıklamasına `Source files: src/example.py, docs/guide.md` gibi bir satır ekleyin. Temiz bir çalışma kopyasının sabitlenmiş commit’inde, projeye göreli yollarla en fazla 24 farklı normal dosyayı tek bir bildirimde belirtin. Her dosya en fazla 36.864 baytlık (36 KB), boş olmayan bir UTF-8 metni olmalıdır. Oksoko daha büyük dosyaları hiçbir çağrı yapmadan reddeder. Etiketin ve iki nokta işaretinin çevresinde boşluk ve sekme kullanılabilir. Biçimi hatalı, yinelenen veya boş bildirimler iş gönderilmeden önce durdurulur. Seçilen her incelemeci kaynak okuma makbuzlarını desteklemeli ve kullanılabilir olmalıdır. Aksi hâlde hiçbir üye başlamadan ekip beklemeye alınır. Linux ve macOS'ta Codex 0.172.0 veya sonrası ile Claude Code 2.1.332 veya sonrası bunu destekler. Kimlik bilgisine benzeyen bir değer içeren dosya reddedilir, çünkü inceleyicilere metnin aynısı gider. Git dosyaları satır sonlarını dönüştürmeden, değiştirmeden çalışma kopyasına çıkarmalıdır. Claude inceleyicisi varsa LF satır sonlu ve BOM içermeyen dosyalar kullanın. Okuma kanıtı, boyut sınırına uyan dosyanın tamamını gösteren tamamlanmış araç olayları (Codex’te `cat -- PATH`, Claude Code’da Read aracı) ile bu yolu bir gözleme bağlayan bir `SOURCE_REVIEW` JSON satırından oluşur. Claude uzun bir dosyayı birkaç parçada okuyabilir. Alt ajan okumaları sayılmaz. Yalnızca `type`, `path` ve `observation` anahtarlarını kullanın. Sayımları veya diğer ayrıntıları `observation` metnine ekleyin. Oksoko içeriği sabitlenmiş Git blob’uyla karşılaştırır ve projeyi, görevi, denemeyi ve kapsamı kaydeder. Süreç geçerli biçimde sonlansa bile eksik araç kanıtı `source_review` alanında görünür. Rapor saklanır. Yalnızca metin içeren görev açıklamalarında dosya okumak gerekmez.

#### Makbuz neyi kanıtlar?

`verified` durumundaki bir kaynak incelemesi, bildirilen her dosya için şu anlama gelir:

- Sağlayıcı CLI'ının bu denemeye ait kendi kaydında, dosyanın tamamını sabitlenmiş Git blob'uyla bayt bayt aynı gösteren tamamlanmış araç sonuçları vardır.
- Model bu metni inceleyicinin kendi konuşmasında almış ve sonrasında yanıt vermiştir.
- Rapor, dosyayı bir `SOURCE_REVIEW` satırında bir gözlemle birlikte anar.

Makbuz, modelin dosyayı anladığını, raporu yazarken hâlâ hatırladığını veya bulgularının doğru ya da eksiksiz olduğunu kanıtlamaz. Diğer dosyalar hakkında bir şey söylemez. Bilgisayarınızdaki sağlayıcı CLI'ının kayıtlarına dayanır. Bu yüzden değiştirilmiş bir CLI'a veya aynı kullanıcı hesabında çalışıp bu kayıtları taklit eden bir programa karşı koruma sağlamaz. Bulguları başka bir inceleyicininkiler gibi okuyun ve kodla karşılaştırın.

Konsül iki sağlayıcı ailesi gerektirir ve yalnızca Codex ile Claude Code makbuz verebilir. Boyut sınırını Codex’in dosya başına aktarabildiği metin miktarı belirler. Daha büyük dosyaları inceletmek için `Source files:` satırını yazmayın ve dosyaları görev açıklamasında anın. Böyle bir konsülde bu tür bir boyut sınırı yoktur ve makbuz verilmez.

### Çözülmemiş konsül bulgularını kapatma

`council status COUNCIL_ID --json` çıktısında `missing_findings.unresolved` listesini ve `finding_tracking` içindeki `decision_issue` alanını inceleyin. Raporları ve başkan sentezini okumak için `council show COUNCIL_ID` komutunu kullanın.

```bash
oksoko council resolve COUNCIL_ID r1-4:F-06 --action accept --json
oksoko council resolve COUNCIL_ID r1-5:F-05 --action reject --rationale "Outside the agreed scope"
oksoko council resolve COUNCIL_ID r1-6:F-03 --action merge --target r1-4:F-06
```

Konsülün çalışması bittikten sonra teslim edilmiş ve ele alınmış her bulguyu bir kez kapatabilirsiniz. Bir operatörün birleştirme hedefi, aynı konsülde kabul edilmiş veya geçerli biçimde birleştirilmiş bir kaynak bulgu olmalıdır. Başkan ayrıca `- **R2-F-07 · Finding title**` gibi benzersiz bir üst düzey sentez etiketi kullanabilir. Operatör kararları `operator_resolutions` ve `finding_decision_history` alanlarına kaydedilir. Düzeltme konsülü için geçerli bir denetim hâlâ gereklidir.

### 2. Tur `DISSENT` ve `CHANGED` JSON biçimi

2. tur çapraz incelemesinde itirazlarınızı veya değişen görüşlerinizi tek satırlık JSON nesneleri olarak yazın. `sources` listesinde iç bulgu kimliği (`"r1-2:F-01"`) değil, dondurulmuş 1. tur dizinindeki **rapor kimliğini** (`"r1-2"`) kullanın:

```json
{"type":"DISSENT","sources":["r1-2"],"rationale":"--retry-held verilmediğinde tamamlanmış 2. tur değerlendirmeleri zaten korunuyor."}
{"type":"CHANGED","sources":["r1-1","r1-3"],"rationale":"runner.py yarış koşulu doğrulandı; başlangıç önceliğimi P2'den P1'e yükseltiyorum."}
```

Sürüm 7 veya 8 planında tek bir `ROUND_2_EVALUATION` JSON satırı döndürün. Verilen `part` değerini, kaynaklardan aynen alıntı yapan `evidence` eşlemesini ve aynı kaynak kimliklerini anahtar olarak kullanan `assessments` eşlemesini ekleyin. Oksoko kayıtlı paketi ve görev gönderimiyle bağını doğrular. İncelemecinin SHA-256 özetini kopyalaması gerekmez.

```json
{"type":"ROUND_2_EVALUATION","part":"all","evidence":{"r1-1":"The panel shows three buttons."},"assessments":{"r1-1":{"status":"no_findings","criterion":"Control count","observation":"three buttons","reason":"The count matches the brief."},"r1-2":{"status":"unresolved","missing":"The required setup acceptance specification."}}}
```

`findings` değerlendirmesinde `location` (kaynaktaki metin), `observation` ve `finding` alanlarını verin. `no_findings` değerlendirmesinde `criterion`, `observation` ve `reason` alanlarını verin. Gözlemi, ilgili kaynağın doğrulanmış kanıt alıntısından olduğu gibi kopyalayın. Seçilen bölüm yalnızca boşluk karakterlerinden oluşuyorsa alıntının tamamını kullanın. Gerekçeyi veya bulguyu ayrı açıklayın. Yalnızca cümle sonundaki noktalama işareti değişen bir gözlem metni ayrı bir dayanak sağlamaz. Yapısal denetimler hangi metnin alıntılandığını belirler. Açıklamanın doğruluğu ayrıca incelenmelidir. Gereken kanıtı belirtmek için `unresolved` durumuyla birlikte `missing` alanını kullanın. Alıntı elde edilemiyorsa atlanabilir. Alıntı 12–320 karakter olmalıdır. Kaynak daha kısaysa tamamını alın. Diğer kaynaklar alıntılanan metnin tamamını içermediği sürece alıntı o kaynaklarda bulunmamalıdır. Bir kaynak için verilmiş kabul, başka bir kaynağın değerlendirmesi eksik, geçersiz veya çözümsüz olsa da görünür. Tüm zorunlu kaynaklar kabul edilene kadar paket eksik kalır.

Sürüm 7 ve 8 yeniden deneme isteği, hedef ve korunan kaynak kimliklerini `ROUND_2_RETRY` başlığında belirtir. Hedefleri değerlendirin. Açıkça düzeltmediğiniz veya geri çekmediğiniz korunan değerlendirmeleri yinelemeyin. Oksoko makbuzları yeniden doğrular, hedef listesini tekrar deneme görevine bağlar ve isteğin tamamının bayt sınırını denetler. Dondurulmuş paketin ve düzeltme isteğinin özet değerleri ayrıdır. Biçimi hatalı veya eksik değerlendirme, önceden geçerli olan kapsamı görünür bırakır ve `last_source_assessments` alanında ayrıca kaydedilir. Değerlendirmeyi ya da alıntıyı değiştiren, değerlendirmeyi geri çeken veya geçersiz kılan açık bir değiştirme isteği, ilgili kaynağı sahibin incelemesi gereken bir çakışmaya dönüştürür. Özgün ve yeni makbuzlar erişilebilir kalır. Üye tekrarına verilen yetki başkan görevi göndermeyi kapsamaz.

Dondurulmuş v1–v6 istemleri ve kabul edilmiş makbuzlar özgün biçim kurallarını kullanır. Parçalanmamış 2. tur paketlerinde eski `DISSENT r1-2: açıklama` ve `CHANGED r1-2: açıklama` satırları da desteklenir.

### Bağımsız denetimler için izole salt-okunur doğrulama (`TD-02`)

Sağlayıcıların salt-okunur kum havuzları (`claude --permission-mode plan`, `codex -s read-only`) `unittest` sırasında geçici dizin yazımını kendi politikalarıyla engellediği için sağlayıcı izinlerini gevşetmek yerine `oksoko verify-readonly` kullanın. Linux'ta Oksoko komutu `bwrap` içinde `--ro-bind / /`, `--unshare-net` ve özel `0700` RAM-tabanlı `--tmpfs /tmp` ile çalıştırır; diğer platformlarda özel `0700` `TMPDIR` kullanır ve çalışma öncesi/sonrası kaynak ağaç SHA-256 özeti değişirse fail-closed hata verir. Denetim öncesinde geçici dizin yeteneğini sınamak için `--check-tempdir` kullanın.

## 1. Tanılama ve keşif

Sağlayıcılara bağlanmadan veya durum kaydı oluşturmadan platformu, Python sürümünü ve makinedeki sağlayıcı programlarını görmek için `oksoko setup check` çalıştırın.

```bash
oksoko doctor      # Python, Git, XDG deposu, CLI sürümleri ve kimlik doğrulama durumunu denetleyin
oksoko agents      # Kayıtlı bağdaştırıcıları, yeteneklerini ve kullanılabilirliklerini gösterin
oksoko quota       # Ortak ölçeğe getirilmiş kota ölçümlerini, rezervleri ve ölçümlerin güncelliğini gösterin
oksoko setup verify PROFILE --request-id CHECK_ID  # Bir profilin oturum açma ve ücretlendirme kanıtlarını yenileyin
```

**Ajanlar & Kota** bölümünde her profil için engelleri ve önerilen işlemi inceleyin. Oturumu açık bir profilin çalışabilmesi için ücret onayı, projenin izin listesine eklenmesi veya yerel ayarlarının değiştirilmesi gerekebilir.

Genel `--json` seçeneğini alt komuttan önce veya sonra kullanabilirsiniz. `oksoko --json run` komutunda CLI hataları stdout’a ayrıca `{"status":"failed","error":"…"}` biçiminde yazılır. Hata metni stderr’e yazılmaya devam eder. Diğer alt komutlar bu hata biçimini kullanmaz.

### Yerel konuşma ve projeler

Tarayıcılı bir masaüstünde paneli başlatmak veya yeniden açıp oturum açmak için `oksoko web open` kullanın. Paneli ön planda başlatıp tarayıcıda açmak için `oksoko web --open` kullanın. Grafik arayüzü olmayan makinede `oksoko web` çalıştırın. Yerel tarayıcıdan veya güvenilen bir port yönlendirmesiyle geri döngü adresini açın. Komutun gösterdiği özel dosyadaki erişim anahtarını girin. Başka bir port seçmek için `--port` kullanın.

Türkçe ana ekran yeni bir sohbet açar. Bir soru yazın, devam sorusu sorun veya kenar çubuğundan bir sohbeti yeniden açın. Proje kaydı gerekmez. Oksoko yalnızca sohbet içeren istekleri yerel yapılandırmaya ve mevcut sağlayıcı kabul denetimlerine göre yönlendirir. Oturum açmak için eşleştirilmiş panelde **Ajanlar & Kota** bölümünü açın, hesabı seçin ve **Tek Tıkla Oturum Aç ↗** düğmesine basın. `oksoko auth signin start` komutu `panel_required` döndürür. Cihaz veya dönüş kodu istenirse işlemi panelde tamamlayın. **Ayarlar** bölümünde hangi sağlayıcıların yapılandırıldığını kontrol edin. Kurulum değişirse durumu yenileyin. Model çalıştırılmadan önce oturum ve ücretlendirme denetlenir. Antigravity özel, geçici bir Git çalışma alanında projesiz iş yapabilir. Olağan sohbetlerde Git çalışma dizini gerektirmeyen sağlayıcılar kullanılır.

Kayıtlı bir alanda sohbet başlatmak veya önceki bir sohbeti açmak için **Sohbet çalışma alanı** seçicisini kullanın. Her turda projenin uygun metin ve kaynak dosyalarının filtrelenmiş, salt okunur yeni bir kopyası kullanılır. Oksoko kopyalama sırasında projenin paylaşımlı okuma kilidini tutar ve ajan çalışması durduğunda kopyayı siler. Kurtarma sırasında yarım kalan kopyaları, sohbeti temizlediğinizde de eski kopyaları kaldırır. Sağlayıcı izin listesi, yönlendirme ve yedek ajana geçiş ayarları ile kota rezervleri projeden alınır. Oksoko başlatma sırasında kaynak projenin kurallarını yeniden denetler. Son yetki denetimi başlamışsa kural değişikliği, sağlayıcı başlatılana veya başlatma girişimi başarısız olana kadar bekler. Projede yazma kilidi varsa veya kopya başka bir nedenle hazırlanamazsa sohbet geçmişine dayanarak yanıt verebilir ve yanıta kısa bir not ekler. Proje dosyaları olmadan sohbet etmek için **Projesiz sohbetler** seçeneğini seçin.

Proje ağacındaki ayrı kayıtlı projeler kopyalanmaz. Sağlayıcı ayarları ve kimlik bilgisi yolları da kopyaya alınmaz. OpenCode’un XDG dizinleri gibi ortam değişkenleriyle ayarlanan köklerin altındaki yollar da bu kurala tabidir.

Kimlik doğrulamalı yerel API, çalışma alanına özel sohbet geçmişini de destekler. `GET /api/projects` yanıtındaki kayıtlı `id` değerini `workspace_id` olarak kullanın. Bu alanda sohbet oluşturmak için `POST /api/chats` uç noktasına `{"workspace_id":"<id>"}` gönderin. Yanıt kaybolursa isteği güvenle yineleyebilmek için 32 rastgele küçük harfli onaltılık karakterden oluşan bir `chat_id` ekleyin. `GET /api/chats` ve `GET /api/chats/<chat-id>` için URL kodlamasıyla `?workspace_id=<id>` geçin. Alana özel yanıtlar `workspace_id` içerir. Seçilen alan dışındaki sohbet kimliğinde bilinmeyen kimlikte olduğu gibi `404` döner. Boş oluşturma gövdesi `{}` ve seçici içermeyen okumalar projesiz geçmişi kullanır. Yerinde taşınan eski sohbetler de bu geçmiştedir.

Alana özel bir sohbete ileti gönderirken veya bu sohbetten iş verirken istek gövdesine `workspace_id` ekleyin. İlk işleminiz **İş Ver** ise `workspace_id` içeren `POST /api/work` isteği, alana özel sohbeti ve ilk işi birlikte oluşturur. Proje klasörü yapılandırılan kök altında seçilebiliyorsa panel bu klasörü önceden seçer. Klasör seçimini kaldırabilir veya aynı projeden bir klasör seçebilirsiniz. Seçtiğiniz klasör, ayrı kaydedilmiş başka bir proje içermemelidir. Klasör seçmediğinizde de her aşamada sohbet projesinin sağlayıcı kuralları geçerlidir. Projesiz bir sohbette kayıtlı bir projenin klasörünü kullanan iş, o projenin kurallarına uyar. Her iki durumda da ekip üyeleri dahil her sağlayıcı başlatılırken aynı denetim ve kural değişikliği sıralaması geçerlidir. Dosya değişikliği istemek için **Projeler → Proje işleri → İş Ata → Yazma** seçeneğini kullanın.

Sohbet geçmişi özel veri dizininde saklanır. Devam sorularına bağlam olarak sınırlı sayıda son tur ve tamamlanan en son rapor verilebilir.

### İsteğe bağlı sunucu klasörüyle çalışma

Sohbetten **İş Ver** veya **Tüm işler** bölümünden **Yeni iş** seçeneğini seçin. Beklediğiniz sonucu kendi sözlerinizle anlatın. **Analiz ekibi** kapsamı sınırlı iki alt görev planlar, bunları yönetilen `TEAM` kipinde çalıştırır ve sonuçları bir raporda birleştirir. Aşamaları sohbette veya **Tüm işler** bölümünde izleyin. Bu akışlar yalnızca sohbet kapsamını, mevcut kota ve ücretlendirme denetimlerini ve yalıtılmış iç çalışma alanlarını kullanır. Kullanıcı projelerine yazmaz. Eklenen UTF-8 metin dosyası (en fazla 20 KB) katılan ajanlara sunulur. PNG, JPEG veya WebP görseli eklemek (en fazla 2 MB) için görselleri işleyebilen uygun bir sağlayıcı gerekir. Sağlayıcının görsel hakkındaki gözlemleri kalan aşamalara bağlam sağlar.

Her çalışma kipinde **Proje veya klasör** alanından isteğe bağlı klasör seçebilirsiniz. Panel varsayılan olarak sunucunun `~/projects` dizinine göz atar. Başka bir kök seçmek için `OKSOKO_WEB_PROJECT_ROOT` değişkenine mutlak dizin yolu verin. Oksoko, işe uygun metin ve kaynak dosyalarından tek bir özel kopya hazırlar ve tüm aşamalara aynı bağlamı sunar. v0.8.7'de Antigravity, klasör seçilen ortak işlere katılmaz. Kopya ajanlara nereye bakacaklarını söyler, ancak başka yerleri okumalarını engellemez ([Bilinen sınırlamalar](../KNOWN_LIMITATIONS.md)). İş sona erdiğinde Oksoko, işin dizinini doğrulayabilirse özel kopyanın tamamını siler. Doğrulanan kopya silinemezse Oksoko sonraki işte ve yeniden başlatıldığında tekrar dener. Biten bir iş hâlâ özel kopyanın yolunu gösteriyorsa iş ayrıntılarında **Kaldır**’ı seçin. v0.8.6’nın böyle bir iş için başka bir yerde bıraktığı çalışma kopyasını ise silmez. Sona eren, engellenen veya inceleme bekleyen iş, bu kopyanın yolunu gösterir. İş engellenmişse veya inceleme bekliyorsa Oksoko, siz işi iptal edene kadar kopyayı saklar. Sağlayıcı izin listesi ve kota rezervleri, seçilen klasörü içeren en içteki kayıtlı projeden alınır. Kopyalama sırasında klasör farklı bir projenin kurallarına giriyorsa Oksoko seçimi reddeder. Ayrı kayıtlı projelerin alt ağaçları, gizli yollar, bağlantılar, yaygın bağımlılık ve dışa aktarma dizinleri ile tespit edilen sırlar kopyalanmaz. Ortamdan çözümlenenler dahil sağlayıcı ayarları ve kimlik bilgisi yolları da kopyaya alınmaz. Bağlam kopyalama sınırını aşıyorsa daha küçük bir klasör seçin. Gündelik sorular ve analizler için seçiciyi boş bırakabilirsiniz.

Yeni bir işte ajanlardan adını verdiğiniz yerel dosyaları incelemelerini istiyorsanız klasörlerini seçin veya kaynak metnini ekleyin. Klasörle çalışırken, yapılandırılmış görev süresi aşılmadan her denemeye en fazla beş dakika verilir. **Yanıtları karşılaştır** kipinde hiçbir yanıt hem kapsama uymuyor hem de verilen kaynaklara dayanmıyorsa iş, kazanan seçilmeden geri bildirimle bitebilir.

- **Oksoko seçsin** basit özet istekleri için doğrudan özet, diğer istekler için ekip analizi seçer.
- **Ortak yanıt**, farklı görüşler toplamak için iki ayrı ajan ailesi ve kota havuzu kullanır. **Eleştirel inceleme** için yazar, eleştirmen ve hakem ayrı ajanlardır. **Yanıtları karşılaştır** iki ila dört ayrı aday ve bağımsız bir hakem kullanır. Adaylar aynı ölçütlere göre karşılaştırılır. Eleştirel inceleme için üç uygun ajan, karşılaştırma için her adaya bir uygun ajan ve ayrıca bir hakem gerekir. Aynı ajanın farklı profilleri ayrı ajan sayılmaz.
- **Arka planda inceleme** çağrıldığında mevcut bağlamı riskler açısından inceler. **Zamanlanmış iş**, açıkça onaylanmış bir zamanda çalışmak üzere en fazla 30 gün sonrasına tek bir salt okunur iş akışı planlar. Onaylı girdiyi yapılandırılmış kota ve ücretlendirme politikasına göre işler. Planlanan saatte panel kapalıysa sonraki açılışta çalışır. Zamanlanmış, kuyruktaki ve tamamlanmış işler yeniden başlatma sonrasında korunur. Yeniden başlatma sırasında kesilen çalışan ajan “kesintiye uğradı” olarak gösterilir. Kota nedeniyle duraklayan bir iş, tamamlanmış aşamaları yeniden çalıştırılmadan sürdürülebilir.

İş ayrıntıları başlatılan ajanları, geçen süreyi, varsa bildirilen token sayısını ve aşama öncesi ile sonrasında gözlemlenen karşılaştırılabilir hesap kotası değişimlerini gösterir. Bu değişimlere aynı hesaptaki eşzamanlı kullanım da yansıyabilir. Seçimde kullanılabilir kota ve izinler uygunluk koşuludur. Son 60 günde yarışan her uygun profil için en az üç karşılaştırılabilir, doğrulanmış iş varsa Oksoko aynı görev kategorisi ve roldeki doğrulanmış sonuçları karşılaştırır. Rapor incelemesinde mümkünse raporun üretiminde rol almayan bir ajan kullanılır. İncelemeye uygun bir raporu yeterli veya eksik olarak da işaretleyebilirsiniz. Yeterli karşılaştırılabilir kanıt yoksa mevcut kota yönlendirmesi kullanılır.

Tamamlanmış bir sonucu Telegram’da paylaşmak için botu aynı Oksoko kurulumunda yapılandırın. Gönderilecek metnin tamamını ve hedefi önizleyip onaylayın. Paylaşım yalnızca yapılandırılmış bot sahibiyle sınırlıdır. İletilip iletilmediği belirsiz bir gönderi inceleme için saklanır ve otomatik olarak yeniden gönderilmez.

Proje panelini açmak için ayarlarda **Projeler** seçeneğini seçin. Etkin ve son görevleri, sonuçları ve son kaydedilen sağlayıcı kotasını görmek için kayıtlı bir proje seçin. Eski ve bilinmeyen ölçümler etiketlenir. Yeni iş için Otomatik’i veya izin verilen bir başlangıç sağlayıcısını seçin. İsteğe bağlı çevrimdışı pilotu denemek için [projede etkinleştirin](ADAPTER_SDK.md#7-çevrimdışı-süreç-pilotu) ve `offline-process` seçeneğini açıkça seçin. Panel bir seferde tek salt okunur SOLO işi gönderir. Her sağlayıcı denemesi iki dakika ile sınırlıdır. Yazma işi için **Değişiklik yapsın** seçeneğini seçin. İş, yalıtılmış bir Git çalışma kopyasında (worktree) tek çalışan ajan ve sonucu özetleyen salt okunur bir koordinatörle TEAM olarak çalışır. Süre sınırı 30 dakikadır. Yazma işleri ayrı kuyrukta bekler, salt okunur işleri geciktirmez. Değişikliği uygulayana kadar proje dosyalarına dokunulmaz. **Bekleyen değişiklikler**, panel, Telegram ve CLI üzerinden başlatılan yazma işlerinin doğrulanmış teslimatlarını dosyalarıyla birlikte listeler. **Projeye uygula** onay ister ve teslimatı bildirim dosyasının özet değeriyle uygular. Çalışma dizininde çakışan yerel değişiklik bulunmamalıdır. Her kuyruk bellekte en fazla sekiz istek tutar. Kabul edilen görevler olağan Oksoko durum kayıtlarında görünür. Ctrl+C bekleyen istekleri bırakır, etkin işlerin bitmesine izin verir.

<a name="isteğe-bağlı-claude-abonelik-kotası"></a>

### İsteğe bağlı Claude abonelik kotası

Bu entegrasyon yalnızca Linux ve macOS’ta kullanılabilir. Windows’ta `oksoko doctor` yapılandırma parçası göstermez ve Claude kotası bilinmiyor olarak kalır. Yönetilen Claude, Windows’ta Claude ayarlarındaki her `statusLine` girdisini reddeder. Böyle bir girdi eklenirse kota gösterilmez ve Claude çevrimdışı kalır.

`oksoko doctor` çalıştırıp Claude kimlik doğrulama profilinizin `statusLine` parçasını kopyalayın (yerleşik profil için `default`). Girdiyi Claude kullanıcı ayarlarınıza ekleyin (varsayılan olarak `~/.claude/settings.json`). İsterseniz parçayı ayrı bir JSON dosyasına kaydedip Claude’u `claude --settings /path/to/statusline.json` ile başlatın. Claude ve `oksoko quota` için aynı Claude profilini ve aynı Oksoko durum ortamını (ayarlanmışsa `OKSOKO_HOME` dahil) kullanın.

Kurulu `oksoko` sarmalayıcısı `PATH` üzerindeyse parçada çözümlenmiş mutlak yolu kullanılır. Parça yalnızca `oksoko` ile başlıyorsa kullanıcı ayarlarına eklemeden önce bunu sarmalayıcının mutlak yoluyla değiştirin. Yönetilen keşif ve çalıştırmalar tam olarak bu komutu kabul eder. Sonuna isteğe bağlı `--passthrough` ekleyebilir ve 0 ile 99 arasında bir tamsayı `padding` belirleyebilirsiniz. Sarmalayıcının sahibi siz olmalısınız. Grubun ve diğer kullanıcıların yazma izinleri kapalı olmalıdır. Özgün girdiyi başka bir durum satırı betiğine aktarmak için `--passthrough` ekleyin. Aktarım hattını yalnızca etkileşimli oturumun kullandığı ayrı ayar dosyasında yapılandırın.

Desteklenen bir Claude aboneliğinde ilk yanıttan sonra `oksoko quota`, etkin 5 saatlik ve 7 günlük pencereleri gösterebilir. Ölçümün varsayılan geçerlilik süresi 30 dakikadır. Değiştirmek için Oksoko’nun çalıştığı ortamda `OKSOKO_CLAUDE_STATUSLINE_TTL_SECONDS` değerini 60 ile 1800 arasında bir tamsayıya ayarlayın.

Oksoko ölçümü `<state_dir>/telemetry/claude/<profile>.json` dosyasında saklar. Veri toplamayı durdurmak için etkinleştirdiğiniz yere göre kullanıcı ayarlarındaki girdiyi kaldırın veya Claude’u etkileşimli ayar dosyasını vermeden başlatın. Yerel ölçümü temizlemek için ölçüm dosyasını kaldırın.

Web paneli ve Telegram botu ayrı Oksoko durum dizinleriyle aynı varsayılan Claude oturumunu kullanıyorsa panel hizmetinde `OKSOKO_CLAUDE_DEFAULT_STATUSLINE_STATE_DIR` değişkenine durum satırı ölçümlerini alan Oksoko durum dizininin mutlak yolunu verin. Panel, varsayılan profilin son kullanılabilir ölçümünü buradan okuyabilir. Süresi dolmuş ve pencereleri henüz sıfırlanmamış ölçümleri eski olarak etiketler. Yönlendirmede yalnızca güncel ölçümleri kullanır. Adlandırılmış profiller ve ayarları ayrıca değiştirilmiş Claude profilleri kendi ölçümlerini kullanır.

## 2. Proje kaydı ve yapılandırma
```bash
cd /path/to/your/project
oksoko init --allow claude,codex --auto-resume off

# Git kullanmayan genel sohbet veya araştırma çalışma alanını kaydedin
oksoko init --workspace-type general_chat --allow claude,codex

# Kota rezervini ayarlayın (örneğin kritik görevler için Claude kotasının %20’sini ayırın)
oksoko config --reserve claude=20 --reserve codex=10

# Proje için kalıcı otomatik sürdürmeyi etkinleştirin (sonraki `oksoko init` çağrılarında korunur)
oksoko config --auto-resume on
```

### Ayrı ajan profilleri

Yerleşik `codex` profili, platformunuzdaki olağan kullanıcı ev dizininin altındaki `.codex` dizinini kullanır. Etkileşimli bir Codex oturumundan devralınan `CODEX_HOME` bu profili etkilemez. Başka kök kullanmak için adlandırılmış bir profil kaydedin. Oksoko kota ölçümlerinde, oturum ve ücretlendirme denetimlerinde ve yönetilen çalıştırmalarda bu kayıtlı kökü kullanır.

Oksoko, kendi ayarlarında komut çalıştıran veya ücretlendirmeyi değiştiren bir seçenek bulunan ajanı başlatmaz. Örnek olarak Codex’in `~/.codex/config.toml` dosyasındaki `notify`, `hooks`, `profiles` veya `shell_environment_policy` ile Claude’un kullanıcı ayarlarındaki `hooks`, `env` veya `apiKeyHelper` verilebilir. Bu ret bilinçlidir ve geçerliliğini korur. Etkileşimli ayarlarınızı saklayın. Oksoko’ya kendi resmî oturumu bulunan ayrı bir yapılandırma kökü verin:

```bash
# Codex için ayrı bir CODEX_HOME
mkdir -m 700 ~/.codex-oksoko
CODEX_HOME=~/.codex-oksoko codex login          # Alternatif komut: codex login --device-auth
oksoko agents profile-add codex-oksoko --provider codex --config-root ~/.codex-oksoko --label "Oksoko" --confirm
oksoko config --allow claude,codex-oksoko

# Claude Code için ayrı bir CLAUDE_CONFIG_DIR
mkdir -m 700 ~/.claude-oksoko
CLAUDE_CONFIG_DIR=~/.claude-oksoko claude       # /login ile oturum açın, ardından çıkın
oksoko agents profile-add claude-oksoko --provider claude --config-root ~/.claude-oksoko --confirm
```

Yeni köke yalnızca Oksoko’nun kullanmasını istediğiniz ayarları kopyalayın. Komut çalıştıran anahtarları dışarıda bırakın. `oksoko agents profile-list` her profilin kök durumunu, `oksoko agents inspect <name>` ise oturum açma ve ücretlendirme kanıtlarını gösterir. CLI ve panelin ret iletileri bu bölüme yönlendirir. Antigravity profilleri kök olarak `HOME` kullanır. Antigravity bölümüne bakın.

Projenin izin verdiği profillerin kotasını yenilemek ve her ölçümü kayıtlı adıyla görmek için `oksoko --project /path/to/your/project quota` çalıştırın. Kayıtlı proje dışında `oksoko quota` etkin tüm profilleri denetler. Örneğin ölçümlerini karşılaştırmak için projede `codex` ve `codex-oksoko` profillerine izin verin. Aynı hesabı bildiren profiller, kökleri veya yüzdeleri farklı olsa da aynı yönlendirme havuzunu paylaşabilir.

Yeni bir göreve ilk yönetici veya önceden seçilmemiş bir çalışan atarken `MAX_QUOTA` politikasının `codex-2` gibi adlandırılmış kimlik doğrulama profillerini değerlendirmesi için `oksoko config --route-named-accounts on` kullanın. Önce profili projenin izin listesine ekleyin. Ayar geneldir ve varsayılan değeri `off`’tur.

Yönetilen başlatma kota nedeniyle reddedildiğinde veya çalışan denemenin kotası tükendiğinde aynı ajanın başka hesabına öncelik vermek için `oksoko config --cross-account-failover on` kullanın. Örneğin `codex` kotası tükenince uygun bir `codex-2`, Claude’dan önce gelir. Proje her iki hesaba da izin vermelidir. Oksoko kota devrine hazırlanırken veya kota nedeniyle duran görevi sürdürecek hesabı seçerken aynı tercih geçerlidir.

Oksoko, tercih edilen hesaplara `MAX_QUOTA` uygularken bilinen en dar 5 saatlik veya 7 günlük pencereyi ve yapılandırılmış rezervleri kullanır. Reddedilen kota havuzunu paylaşan hesap bu ret nedeniyle görevi devralamaz. Aynı ajanın uygun hesabı yoksa diğer ajanlar değerlendirilir. Çalışma sırasında otomatik başka ajana geçiş (failover) için projede `--auto-failover on` gerekir. Yan etkisi olabilecek bir görev başlatıldıysa elle inceleme gerekir. `oksoko status` son hesap değişimini gösterir. Olay günlüğü her geçişi kaynak ve hedef profil kimlikleriyle kaydeder.

Bu genel ayar varsayılan olarak `off`’tur. Kapalıyken otomatik başka ajana geçiş, önleyici devir, yeniden deneme ve sürdürme adlandırılmış profilleri dışarıda bırakır. Görev adlandırılmış bir profilden sağlayıcının varsayılan hesabına geçirilemez. Kuyrukta bekleyen iş için uygun bir yönetici profilini açıkça seçmek üzere `oksoko resume --agent <profile>` kullanın.

### Özel bellek, kayıtlı dosyalar ve uzantılar

- `personal`, `workspace`, `conversation` veya `operational` belleğini incelemek için `oksoko memory list <layer>` ya da `oksoko memory view <layer> [entry-id]` kullanın. Kişisel bellek ve çalışma alanı belleğine açıkça kayıt eklemek için `memory set` kullanın. Düzenlerken `--expected-version` verin. Gizli bilgileri maskelenmiş JSON için `memory export`, onaylı silme bilgileri için `memory delete --help` kullanın. Kayıtlı çalışma alanını genel `--project` seçeneğiyle belirtin.
- Sorgudaki tüm sözcükleri çalışma alanı kayıtlarında, yayımlanmış kontrol noktalarında, çalışma alanı sohbetlerinde ve işletim durumunda aramak için `oksoko --project PATH memory search QUERY --json` kullanın. Geliştirme alanlarında proje notları da aranır. Her sonuçta kaynak başvurusu, gizli bilgileri maskelenmiş bir alıntı ve yol gösterici bir sıralama bulunur.
- Kayıtlı çalışma alanı girdileri arasındaki olası çakışmaları listelemek için `oksoko --project PATH memory conflicts` kullanın. Belirtilen kayıtları `memory view workspace ENTRY_ID` ile inceleyin, ardından aynı kapsamda `memory resolve CONFLICT_ID --action ACTION` çalıştırın. İki sürüm de hâlâ eşleşiyorsa `keep_left` ve `keep_right` seçilen kaydı etkin tutar, diğerini geçmişte koruyarak etkin listelerden gizler (`supersedes` ilişkisi oluşturmaz; açık silme için `memory delete` kullanılır). `keep_both` çakışmayı çözüldü olarak kaydeder. `dismiss` çakışmayı gündemden kaldırır. Bu iki işlemde de her iki kayıt korunur. Bekleyenleri ve kayıtlı incelemeleri görmek için `memory conflicts --status all --json` kullanın.
- Projenin kayıtlı dosyalarını incelemek için `oksoko artifacts list` kullanın. `oksoko artifacts add PATH` yerel bir dosyayı doğrular ve kaydeder. `oksoko artifacts remove ID` o dosyanın kaydını kaldırır.
- Projenin bağlayıcı kayıtlarını ve kullanılabilirliklerini incelemek için `oksoko connectors list` kullanın. Bağlayıcı çağrılarında ilgili onay ve proje kapsamı gerekir.
- Yerel bir alt süreç bağdaştırıcısını kaydedip çalıştırılabilir dosyasının özet değerini sabitlemek için `oksoko adapters register NAME --executable /absolute/path --confirm` kullanın. Kaydı kaldırmak için `oksoko adapters unregister NAME --confirm` kullanın. Bağdaştırıcı izinleri ve uyumluluk için [bağdaştırıcı SDK’sına](ADAPTER_SDK.md) bakın.

## 3. Yönetilen çalıştırma (`oksoko run`)
Yönetilen oturumlar süreçleri gözetir, kontrol noktaları kaydeder ve uygun bir eş ajan varsa işi ona geçirebilir. Kip öneki veya `--mode` verilmediğinde varsayılan kip SOLO’dur. `--delegate` verirseniz TEAM’e geçer. CHAT için açıkça `--mode chat` seçin.
```bash
# Kip veya görev devri belirtilmediyse SOLO kullanılır
oksoko run --agent codex "Summarize architecture risks in src/"
oksoko run --mode chat "Explain the quota pool routing rules"
oksoko run --agent claude --mode team --delegate 'codex:Review security boundaries' "Review the project"

# Kritik öncelikli görev (ayrılmış kota rezervini kullanabilir)
oksoko run --agent claude --priority critical "Review the authentication hotfix"
```

CLI ile görev devredilen çalışan ajanlar çalıştırmanın kapsamını, eforunu, aynı isteğin yinelenmesine ve dış etkilere ilişkin seçeneklerini devralır. Çalışanlara farklı bir efor vermek için `--delegate-effort`, sağlayıcı varsayılanı için `--delegate-effort default` kullanın. Çalıştırma çıktısı, `who_did_the_work` ve MCP kayıtları istenen, planlanan ve bildirilen eforu ayrı gösterir ve sağlayıcı varsayılanı kullanıldığında bunu belirtir. Desteklenmeyen efor, ajan başlatılmadan reddedilir. Görevin kapsamı tüm çalışanları sınırlar. Çalışanları bulunan ve `--scope workspace_write` kullanan bir TEAM işinde yönetici, başka ajana geçiş ve sürdürme sırasında da salt okunur çalışır. Çalışanlar yalıtılmış çalışma kopyalarına yazar. Değişiklikleri kayıtlı çalışma dizinine ancak teslimatın uygulanması onaylandığında ulaşır. Yazma yetkili bir çalışanın paketinde dışlanan yollar varsa iş inceleme için duraklar ve özgün çalışma kopyası korunur.

Ajanın kotası sonuç ürettikten sonra dolarsa görev `needs_review` durumuna geçer. Bu durum bir çalışanda ortaya çıkarsa TEAM görevi de incelemeye alınır. Oksoko başka ajana geçmez ve bu görevleri `oksoko resume` kuyruğuna almaz. Claude ve Antigravity, başarısız bir çalıştırmanın yanıt alanında yalnızca kota hata mesajını bildirebilir. Oksoko, tanıdığı bu tür mesajları sonuç üretilmeden önce gerçekleşen kota duruşu olarak işler. Ayrı olarak bildirilen veya sonuç içerip içermediği belirsiz olan yanıt metni yine inceleme gerektirir.

Sorunsuz kapanan ama kullanılabilir yanıt vermeyen bir çalıştırma başarılı sayılmaz. Codex’in son mesajının eksik olması ve herhangi bir ajanın boş yanıtı buna dahildir. Salt okunur işler ve sohbetler “Ajan kullanılabilir bir yanıt vermeden bitirdi.” nedeniyle `failed` olur. Yazma işi, doğrulanmış dosya değişiklikleri varsa yine başarılı olabilir. Yoksa `needs_review` durumuna geçer. Yanıtı olmayan konsül üyeleri `missing_report` durumunda kalır.

Bir yazma işi veya çalışan ajan, proje dosyalarını değiştirmeden başarıyla çıkarsa `no_changes` neden koduyla `needs_review` durumuna geçer. Panel ve Telegram’da “Ajan hiçbir dosyayı değiştirmeden bitirdi.” mesajını görürsünüz. CLI aynı nedeni İngilizce gösterir. Oksoko, doğrudan yazma işlerinde kayıtlı projenin dosyalarını çalıştırmadan önce ve sonra karşılaştırır. Yalıtılmış çalışma kopyalarını başlangıç commit’iyle karşılaştırır. Oksoko durum dosyaları ve devir notları tamamlanma ölçütüne dahil edilmez. Mevcut teslimat güvenliği denetimleri uygulanmaya devam eder. İstediğiniz işin dosya değişikliği gerektirmeden tamamlanması geçerliyse `oksoko run --allow-no-changes` kullanın. Bu seçenek çalıştırmanın TEAM çalışanlarına da uygulanır. Salt okunur işler ve sohbetler dosya değişikliği olmadan başarıyla tamamlanabilir.

TEAM çalıştırmaları bağımsız çalışan ajanları eşzamanlı çalıştırabilir. Aynı Oksoko durum dizinini paylaşan projelerde genel varsayılan toplam iki çalışandır. Kendi sınırını belirlemeyen proje genel sınırı devralır. İki sınırdan düşük olan uygulanır. Yapılandırılmış her hesap kota havuzunda, başka ajana geçişteki denemeler dahil, varsayılan olarak tek etkin çalışan denemesi olabilir. Üç ayar da 1 ile 8 arasında tamsayı kabul eder.

```bash
oksoko config --max-parallel-workers 2 --max-parallel-workers-per-pool 1
oksoko --project /path/to/project config --project-max-parallel-workers 1
oksoko --project /path/to/project config --project-max-parallel-workers default
```

Yönetici sonuçları görevleri devrettiği sırayla alır. Paralel kipte bir çalışan başarısız olsa da diğerleri işlerini bitirebilir. Yöneticinin çalışması yine zorunlu çalışanların sonuçlarına bağlıdır. Üst görevi iptal etmek etkin çalışan süreç gruplarını durdurur, bekleyen çalışanları atlar. Her denemede başlatmadan önce kota yeniden denetlenir. Eski sıralı gönderim davranışı için genel çalışan sınırını `1` yapın. Bu kip yöneticinin devam etmesini engelleyen ilk çalışan sonucunda durur.

Claude ve Codex yönetici veya çalışan ajan olabilir. Otomatik başka ajana geçiş etkinse uygun bir Codex çalıştırması Claude’dan, uygun bir Claude çalıştırması da Codex’ten görevi devralabilir. Yan etki, kota ve ücretlendirme denetimleri geçerliliğini korur.

İsteğe bağlı `offline-process` pilotu, paketle gelen bir eş ajanı yönetilen gönderimle çalıştırır ve sağlayıcıya bağlanmadan sabit bir sonuç döndürür. [Çevrimdışı süreç pilotunun kurulumu ve komutları](ADAPTER_SDK.md#7-çevrimdışı-süreç-pilotu) bölümüne bakın.

### Antigravity

Yerel `agy` CLI’ını kurun (arayüzsüz çalışma, 1.5.20 arayüzünü temel alır), Antigravity aboneliğinizle oturum açın ve `agy` değerini projenin sağlayıcı izin listesine ekleyin. En az bir commit içeren bir Git çalışma dizini gerekir. İzin listesine ekleme, projenin otomatik seçime katılmasını sağlar. Antigravity projenin mevcut politikalarına göre başka ajana geçiş, devir ve sürdürme için değerlendirilebilir. Bir çalıştırma için ajanı sabitleyebilir veya bir çalışanı adıyla belirtebilirsiniz.

```bash
oksoko config --agy-model gemini-4-neon
oksoko run "Review this project"
oksoko run --agent agy --mode solo --scope workspace_write "Fix the failing test in an isolated worktree"
oksoko run --agent claude --mode team --scope workspace_write --delegate 'agy:Fix the failing test' "Fix it together"
oksoko quota
```

Oksoko API anahtarı, uç nokta ve Google bulut kimlik bilgisi ortam değişkenlerini çıkarır. Her başlatmadan önce yerel CLI’dan başarılı arayüzsüz `/usage` ve `/credits` yanıtları ister, istem için `useG1Credits` değerini false yapar. API anahtarlı ve doğrulanmamış oturumlar engellenir. Kredi bakiyesi pozitifse hesap sahibi `oksoko agents billing-ack agy --confirm` çalıştırmalıdır. Bu ücret onayı en fazla 24 saat boyunca Oksoko kimlik doğrulama profiline ve çalıştırılabilir dosyanın bağlamına bağlıdır. Antigravity aynı hesabın kullanılmaya devam ettiğini doğrulayacak bir hesap kimliği sunmaz. Aynı profilde yerel hesabı değiştirmeden önce `--revoke` ile onayı geri alın. Oksoko Antigravity kimlik bilgilerini okumaz. Otomatik denetimler yapay sağlayıcı çıktısı kullanır ve istenen CLI ayarlarını doğrular. Gerçekte uygulanan ücretlendirme ve aşım davranışı için canlı doğrulama gerekir.

Antigravity, commit edilmiş dosyalardan oluşturulan yalıtılmış bir çalışma kopyasında çalışır. Oksoko salt okunur ve yalnızca sohbet kapsamındaki işleri Antigravity'ye yalnızca `os_readonly_sandbox` açıksa verir, çünkü plan kipi, araçları sormadan çalıştıran bir profilin kopyanın dışına yazmasını güvenilir biçimde engellemez ([Bilinen sınırlamalar](../KNOWN_LIMITATIONS.md)). Ayar kapalıysa otomatik seçim ve geçiş izin verilen başka bir ajanı seçer, `--agent agy` ile başlatılan çalıştırma ise bir iletiyle reddedilir. Salt okunur kapsamda plan kipi kullanılır. Başındaki boşluklar atıldığında eğik çizgiyle başlayan istemler reddedilir. Bu kopyada bir değişiklik olursa görev başarısız olur ve çalışma dizini inceleme için saklanır. Çalışma alanına yazmada düzenlemeleri kabul eden kip kullanılır. Eğik çizgi komutlarının genişletilmesi kapatılır ve açıkça uygulanmak üzere doğrulanmış bir teslimat üretilir. Antigravity, `.agents`, `.gemini`, `.agy` veya `.mcp.json` gibi proje özelleştirme yollarını reddeder. CLI, yol belirtmeden bir proje ayarının engel olduğunu bildirebilir. Projenin üstündeki, sahibinin denetiminde olan boş bir ayar dizinine izin verilir ve dizin başlatmadan önce yeniden denetlenir. `AGENTS.md` ve `GEMINI.md` gibi düz kural dosyalarına izin verilir.

`oksoko config --agy-model NAME`, Oksoko’nun `agy --model` seçeneğine vereceği modeli ayarlar. Bir model tam olarak bir `/usage` grubuyla eşleşiyorsa yönlendirme ve rezervler için o grubun etkin 5 saatlik ve haftalık pencereleri kullanılır. Kotası tükenen grup sıfırlanana kadar uygun sayılmaz. `oksoko config --agy-model default` seçimi CLI’a bırakır. `default` ile Oksoko model seçeneğini geçmez. Bildirilen kullanım gruplarında kalan en düşük kapasiteyi, veri varsa kullanır. Kullanılabilir ölçüm yoksa veya adlandırılmış model tek bir grupla eşleşmiyorsa kapasite bilinmiyor olarak kalır. Çalıştırmaya verilen `--model`, yönetici için genel ayarı geçersiz kılar. `oksoko quota` her Antigravity kimlik doğrulama profilinin her grubunu ayrı kota havuzu olarak bildirir. Örneğin `agy:default:Gemini Models` ve `agy:agy-2:Gemini Models`.

Sürdürülen veya devredilen bir görev, Oksoko kontrol noktasıyla yeni bir Antigravity turuna başlar. Adlandırılmış Antigravity profilleri dahil, MCP üzerinden yönetici kaydı kullanılamaz.

İkinci bir Antigravity hesabı için `agy-2` gibi adlandırılmış bir kimlik doğrulama profili kullanılır. `agy` yapılandırma dizinine özel bir değişken sunmaz. Profilin yapılandırma kökü CLI’ın çalıştığı `HOME` dizinidir. Hesabın durumu `<root>/.gemini` altında saklanır. CLI’ın kendi akışıyla bir kez oturum açın, ardından kökü kaydedin:

```bash
mkdir -m 700 ~/agy-2
HOME=~/agy-2 agy            # İkinci hesap için resmî oturum açma
oksoko agents profile-add agy-2 --provider agy --config-root ~/agy-2 --label "Second Google account" --confirm
oksoko config --allow claude,codex,agy,agy-2
oksoko run --agent agy-2 --mode solo --scope workspace_write "Fix the failing test with the second account"
```

Yukarıdaki örnek doğrudan sağlayıcının `agy` CLI’ında oturum açar. Dönüş kodu istenirse kodu aynı CLI oturumuna girin. Oksoko’ya kayıtlı bir profil için eşleştirilmiş panelde hesabı seçip **Tek Tıkla Oturum Aç ↗** düğmesini de kullanabilirsiniz.

Kök özel bir dizin olmalıdır. Ev dizininizi, kayıtlı bir projeyi veya Oksoko durumunu içermemeli, `~/.gemini` ile örtüşmemelidir. Oksoko keşfi, `/usage` ve `/credits` denetimlerini ve yönetilen turları `HOME` bu köke ayarlı olarak çalıştırır. Açıkça tanımlanmış `XDG_CONFIG_HOME`, `XDG_DATA_HOME`, `XDG_STATE_HOME` ve `XDG_CACHE_HOME` değişkenlerini çıkarır. Böylece CLI bunları profilin ev dizinine göre belirler. Kendi `~/.gitconfig` dosyanız ve diğer noktayla başlayan dosyalar bu çalıştırmada görünmez. Pozitif kredi bakiyesi için profile özel `oksoko agents billing-ack agy-2 --confirm` gerekir.

## 4. İzleme, devir ve kuyruk yönetimi
```bash
oksoko status                    # Etkin proje, yöneticinin kullanım hakkı, görevler ve kuyruk
oksoko handover --plan           # Sahipliği devretmeden devir hedeflerini inceleyin
oksoko handover --to codex       # Bu uygun sağlayıcı için yetki belirteciyle korunan bir kontrol noktası kaydedin
oksoko resume                    # Duraklatılmış veya kuyruktaki görevi en uygun ajanla sürdürün
oksoko pause                     # Otomatik sürdürmeyi kapatın ve bekleyen işleri duraklatın
oksoko cancel <task-id>          # Çalışan veya kuyruktaki görevi kontrollü biçimde iptal edin
oksoko logs --limit 30           # Filtrelenmiş ve gizli bilgileri maskelenmiş olay günlüğü
oksoko trace <task-id> [--json]  # Bir çalıştırmanın salt okunur uçuş kaydı
oksoko rerun <task-id>           # Güncel yönlendirmeyle yeniden çalıştırmayı önizleyin
oksoko logs export --out journal.jsonl
oksoko logs prune --before 2026-01-01T00:00:00Z
```

`oksoko logs`, geçerli kayıtlı projenin olaylarını en yeniden eskiye sıralar. Başka bir kayıtlı projeyi seçmek için `--project`, projelerin tümünü okumak için `logs --all-projects` kullanın. `--type`, `--task` ve `--session` değerleriyle tam eşleşme aranır. Bu filtreler birlikte kullanılabilir. `--limit` varsayılan olarak 30’dur ve sayfa başına 1–500 olayla sınırlanır.

Olayları kaldığınız yerden okumak için `--after-id 0` ile başlayın veya kaydettiğiniz olay kimliğinden devam edin. Örneğin şu komut belirli bir göreve ait olayların ilk sayfasını okur:

```bash
oksoko --json logs --task "$task_id" --after-id 0 --limit 30
```

`--after-id` kullanıldığında `event_id` değeri imleçten büyük olan olaylar artan kimlik sırasıyla döner. Bir sayfayı işledikten sonra aynı proje kapsamını ve filtreleri koruyarak sonraki istekte son `event_id` değerini kullanın. Sayfa boşsa daha sonra yeniden sorgulamak için imleci saklayın. Sabit kapsam ve filtrelerle sıfırdan başlarsanız biriken olaylar sayfa sınırını aşsa bile eşleşen eski olayların tümünü okuyabilirsiniz.

Görevin zaman çizelgesi için `oksoko trace <task-id>` kullanın. Olay günlüğüne erişmek, dışa aktarmak ve eski kayıtları temizlemek için `oksoko logs` kullanın.

İz kaydı yönetici ve TEAM çalışanlarının ayrı işlem sıralarını, denemeleri, kontrol noktalarını ve günlük girdilerini zaman sırasıyla gösterir. Yapılandırılmış çıktı için `--json` ekleyin. Başka bir kayıtlı proje seçmek için `oksoko --project /path/to/project trace <task-id>` kullanın.
İz kaydında yalnızca seçilen projenin görevleri görünür. Kaydedilmişse teslimatların özet değerlerini ve denemelerin üst verilerini bildirir. Günlük dosyalarının yollarını başvuru olarak gösterir. Engellenmiş deneme veya başarısız iş için Oksoko kendi denetiminden ya da sınıflandırılmış bir hatadan kısa, gizli bilgileri maskelenmiş bir neden gösterebilir. Ham sağlayıcı tanı çıktısını hata nedenine eklemez.

`oksoko rerun <task-id> [--from-checkpoint ID]` kayıtlı bir yönetici görevinin geçerli kapsamını, güncel sağlayıcı adaylarını ve tekrar çalıştırma risklerini önizler. İsteğe bağlı kontrol noktası yayımlanmış ve özgün göreve ait olmalıdır. Yeni çalıştırma güncel çalışma dizinini kullanır. Kontrol noktası ona bağlam sağlar. Yeni bir yinelenmezlik anahtarı ve `task.rerun_of` günlük kaydıyla yeni görev göndermek için `--confirm` ekleyin. Gösterilen her risk için `--ack-replay-risk` seçeneğini ayrı verin (`has_external_side_effects`, `non_idempotent`, `prompt_blocked` veya `uncertain_launch`). İstemi maskelenmiş bir görev, özgün istemle yeniden gönderilmelidir. Yazma işini yeniden çalıştırırsanız yeni teslimatlar üretilir. Uygulamak için yeni bildirim dosyasının özet değeri gerekir.

`oksoko logs export [--task ID] [--since ISO] --out FILE`, gizli bilgileri maskelenmiş günlük girdilerini olay kimliği sırasıyla `0600` izinli yeni bir JSONL dosyasına yazar. `oksoko logs prune --before ISO` uygun girdileri sayar, `--confirm` bunları siler. Temizleme, başarılı, başarısız veya iptal edilmiş görevlerin belirtilen tarihten eski olaylarına uygulanır. Uygulama makbuzları, kontrol noktası inceleme olayları ve teslimat özeti kayıtları korunur. İki komut da varsayılan olarak seçilen projede çalışır ve `--all-projects` kabul eder.

Terminalde salt okunur anlık görüntü için `oksoko tui --once`, panel için `oksoko tui` çalıştırın. Yapılandırılmış çıktı için `--json` ekleyin. Belirli bir kaydı seçmek için `--job ID` veya `--task ID` kullanın. Panel kayıtlı projeyi ve yerel durumunu okur.

Elle devirden sonraki otomatik gönderim güncel kota politikasını kullanır. İşi belirli bir uygun sağlayıcıya göndermek istiyorsanız `oksoko run --agent <provider>` ile seçin.

### Çevrimdışı demo ve gerçek sağlayıcı çağrıları

`oksoko try`, geçici bir Git çalışma alanı ve geçici Oksoko durum dizininde sahte sağlayıcılarla (`demo-primary`, `demo-backup`, `demo-director`) **çevrimdışı bir benzetim** çalıştırır. Ağ çağrısı yapmaz, gerçek sağlayıcıların iş kabulünü veya ücretlendirmesini denetlemez ve çıkışta geçici çalışma alanını siler. `oksoko try --apply` örnek yamayı yalnızca bu çalışma kopyasına uygular. Başarılı bir demo, Git ve Oksoko’nun yerel işleyişini doğrular. Gerçek bir sağlayıcı CLI’ında oturum açıldığını veya o sağlayıcıya iş gönderilebildiğini kanıtlamaz.

### Devrin kaydettiği, ilettiği ve açtığı bilgiler

| Aşama | Dahil edilen bilgiler | Sınırlar |
|---|---|---|
| **Kaydedilen kontrol noktası (SQLite)** | `checkpoint_id`, `summary`, `next_step`, `completed_items`, `pending_items`, `decisions`, `test_evidence`, `failed_attempts`, `open_issues`. Başarı üzerine otomatik kaydedilen kontrol noktaları, sahibin `decision` kayıtlarını referans kimliğiyle bağlar veya `"No rationale recorded"` kaydını ekler. | Ham ajan yanıtları kalıcı belleğe kopyalanmaz. |
| **Devralan yöneticinin istemine iletilenler** | İlgili proje, görev ve denemenin kontrol noktası, kaynağını belirten kontrol noktası kimliğiyle iletilir. Her alanın ayrı bir boyut sınırı vardır. Kalan alan insan notlarına ayrılır ve `summary` yinelenmez. Elle çalıştırılan `oksoko handover`, daha kapsamlı bir çalışma kontrol noktasını gölgelemez. | Kısaltılan bölümler açıkça işaretlenir. İlgisiz görevler, başka projeler ve bilerek silinmiş bellek dahil edilmez. |
| **MCP `oksoko_read_memory`** | Varsayılan `full` okuma kısaltılmamış bellek döndürür (geliştirme alanlarında `devam_md` + `sha256`, diğer alanlarda yapılandırılmış `checkpoint` + boş `devam_md`; 262.144 bayt proje notları okuma sınırı). Ayrıca `summary`, imleç tabanlı `delta` ve `search` kiplerini destekler (`full` dışında `include_stale` isteğe bağlıdır). | Varsayılan olarak salt okunurdur. Tüm bellek güvenilmeyen bağlamdır; K01 kaynak okuma makbuzu yerine geçmez, yazma yetkisi vermez, test kanıtı sayılmaz ve yeniden oynatma yetkisi vermez. Yazma yetkili `oksoko_checkpoint`, isteğe bağlı `failed_attempts` ve `open_issues` alanlarını kabul eder; ajanın bildirdiği `test_evidence` alanını kabul etmez. |

### Çok projeli kampanya devri

`oksoko campaign`, ortak çalışma belgesini, koordinatörün süreli yetkisini ve
yalnızca sonuna kayıt eklenen günlüğü Oksoko’nun yerel durumunda tutar. Önce
projeleri kaydedin ve tam proje kimliklerini kullanın. Çalışma belgesi her
kayıtlı dizinin kimliğini sabitler ve ilgili projenin tam Git temel SHA’sını
ve dalını kaydeder. Git referanslarını operatör verir, Oksoko biçimlerini
doğrular. Kampanya işlemleri Git durumunu değiştirmez.

Aşağıdaki yapıda UTF-8 kodlu bir JSON çalışma belgesi kaydedin. Örnek
kimlikleri, profilleri ve Git referanslarını kendi değerlerinizle değiştirin.

```json
{
  "goal": "Prepare the compatible application and documentation release",
  "scope": "Coordinate and review the two projects",
  "acceptance": ["Run the focused offline tests", "Record the independent audit"],
  "authority": {
    "coordinators": ["codex", "claude"],
    "max_scope": "read_only",
    "allow_quota_takeover": false
  },
  "projects": [
    {"project_id": "app-0123456789ab", "base_sha": "1111111111111111111111111111111111111111", "branch": "development"},
    {"project_id": "docs-0123456789ab", "base_sha": "2222222222222222222222222222222222222222", "branch": "development"}
  ]
}
```

Kampanya oluşturulurken her proje belirtilen profillere izin vermelidir. Mevcut
ve devralacak profillerin her biri yazma işleminden önce güncel proje
ayarlarına göre denetlenir. Varsayılan `max_scope` değeri `read_only` olup
kampanyaya bağlanabilecek mevcut görevleri sınırlar. Kampanya sahipliği
yalnızca kampanya kayıtlarına erişim sağlar. İşler için Oksoko’nun mevcut
görev kabul kuralları ve proje süreli yetkileri geçerlidir.

CLI, operatörün kullandığı güvenilir yerel arayüzdür. Kampanya çıktısı
koordinatör kimliklerini ve yetki sıra numaralarını (`fence`) gösterir.
Sahibin yazma işlemleri, geçerli yetki sahibine ait özel kanıt dosyasını da
gerektirir. Kanıt dosyalarını çalışma kopyalarının dışında, özel bir dizinde
tutun ve her yeni yetki sahibine ayrı dosya verin. POSIX üzerinde CLI, dosyaları
geçerli kullanıcıya ait ve grup ya da diğer kullanıcıların erişemediği bir
dizinde `0600` izinleriyle oluşturur. Dosya yolunu `--holder-file` ile verin.
CLI durum veritabanına yalnızca özet değeri yazar ve kanıtı çıktıda göstermez.
Yönetilen işçiler kampanya denetim komutlarını kullanamaz.

```bash
mkdir -m 700 "$HOME/.campaign-holders"
holder_a="$HOME/.campaign-holders/release-a"
holder_b="$HOME/.campaign-holders/release-b"
oksoko campaign create release --charter charter.json --owner director-a --profile codex \
  --holder-file "$holder_a"
oksoko campaign show release
oksoko campaign renew release --owner director-a --fence 1 --holder-file "$holder_a"
oksoko campaign checkpoint release --owner director-a --fence 1 \
  --holder-file "$holder_a" \
  --kind worker --project-id app-0123456789ab --task-id "$task_id" --summary 'Review already assigned'
oksoko campaign checkpoint release --owner director-a --fence 1 --holder-file "$holder_a" \
  --kind test --project-id app-0123456789ab --summary 'Focused offline tests passed'
oksoko campaign reconcile release --owner director-a --fence 1 --holder-file "$holder_a"
```

Karar gerekçelerini, test sonuçlarını ve denetim bulgularını kaydetmek için
sırasıyla `decision`, `test` ve `audit` kontrol noktalarını kullanın.
`candidate` kontrol noktası `--project-id` ve `--candidate-sha` gerektirir.
Aynı çalışma belgesi sürümünün ilgili test veya denetim kayıtlarına başvurmak
için `--evidence SEQUENCE` seçeneğini yineleyin. Aday, incelemeye sunulan bir
öneridir. Günlüğü sayfalar hâlinde okumak için `show --after SEQUENCE`
kullanın. Genel `--project PATH` seçeneği verildiğinde seçilen proje kaydı
kampanyaya dahil olmalıdır.

`reconcile`, açıkça bir `worker` kontrol noktasıyla bağlanan görevleri
inceler. Görev durumunu, işçi raporlarının referanslarını, başlatma ve
tamamlanma işaretlerini ve doğrulanmış çıkış makbuzunun üst verilerini
kaydeder. Tamamlanma, SQLite’ta doğrulanmış görev durumuna bağlıdır. Tek başına
kuyruk dosyasındaki makbuz yalnızca sürecin çıkışını kanıtlar. Eksik, eşleşmeyen
veya göreve bağlanmamış makbuzlar tanılama sonuçlarında görünür. Çalıştırma
durumunu incelemek ve işleme almak için mevcut görev komutlarını kullanın.

Elle devirde, devralacak kişi önce özel kanıt dosyasını oluşturur.
`successor_proof_digest` değerini güvenilir bir kanaldan yetki sahibine
iletir ve devir için dosyayı saklar. Yetki sahibi devralacak kişinin tam
kimliğini, profilini ve özet değerini aday gösterir. Dönen günlük `sequence`
değerini devir teklifi olarak kullanın. Teklifin süresi mevcut yetkiyle
birlikte dolar. Yeni bir aday gösterilmesi, teklifin geri çekilmesi veya
çalışma belgesinin değiştirilmesi de teklifi geçersiz kılar. Devralanın
kanıtına bağlama özelliği eklenmeden önce oluşturulan teklifleri yenileyin.

```bash
oksoko campaign prepare-holder --holder-file "$holder_b"
oksoko campaign nominate release --owner director-a --fence 1 \
  --holder-file "$holder_a" --successor-proof-digest "$digest" \
  --target director-b --profile claude --mode manual --reason 'Shift handover' --confirm
oksoko campaign check-takeover release --owner director-a --fence 1 \
  --target director-b --profile claude --mode manual --offer "$offer"
oksoko campaign takeover release --owner director-a --fence 1 \
  --holder-file "$holder_b" \
  --target director-b --profile claude --mode manual --offer "$offer" --reason 'Accepted' --confirm
```

Kota nedeniyle devir için aynı adımları `--mode quota` ile izleyin. Bu kip,
çalışma belgesinde açık izin, kampanya genelinde kota nedeniyle otomatik
geçişin açık olması, hedef kaydın etkin olması ve her iki güncel profile
bağlı yeni kota ölçümleri gerektirir. Kaynak profil kota baskısı altında
olmalı, ayrı bir hesap ve kanonik kota havuzu kullanan hedef profilin
kapasitesi ise her projenin eşiğini aşmalıdır. Claude ölçümleri sağlayıcı
hesabını doğrulanmış bir hesap kimliğiyle tanımlamalıdır. Durum satırında
bildirilen kota tükenmesi, ilgili dönem sıfırlanana veya kanıtın süresi dolana
kadar geçerlidir. Dosya tabanlı adlandırılmış profillerde önbellekteki
ölçümler kimlik doğrulama kök dizininin kimliğini taşımadığından genel
yapılandırmayı değiştirdikten sonra ölçümleri yenileyin. Oksoko dosya
tabanlı kayıtları ve kota politikasını aynı güncel yapılandırma anlık
görüntüsünden alır ve devir işlemi sırasında önbellekteki kanıtlarla yeniden
denetler. Kaldırılan profil hemen uygunsuz sayılır.

`check-takeover`, kanıt dosyası gerektirmeden uygunluğu önizler. Başarılı
bir devir, hazırlanmış kanıtı doğrular, yetki sıra numarasını artırır, yeni
sahibi bağlar ve görev durumlarını karşılaştıran denetimin kanıtını aynı
işlemde kaydeder. Kuyruk dosyası okunurken görev kanıtı değişirse güncel
kanıtı almak için yeniden deneyin.

Bir çökmeden sonra son kaydedilen sahibi ve sıra numarasını `show` ile
öğrenin. Süreli yetki sona erdiğinde operatör bu değerler ve izin verilen bir
devralan profiliyle `--mode recovery` seçeneğini denetleyip onaylayabilir.
Kurtarma aynı koordinatör kimliğini yeniden kullanabilir ve teklif gerektirmez.
Yetki varsayılan olarak 15 dakika sürer ve süresi dolmadan yenilenebilir.
Kurtarma bekleyen teklifi temizler. Eski kanıt dosyası kaybolmuşsa veya
kampanya sahip kanıtı özelliğinden önce oluşturulmuşsa süre dolduktan sonra
kurtarma yapın. `create`, `prepare-holder` ve `takeover --mode recovery`
komutlarının her biri yeni bir kanıt dosyası yolu gerektirir. Elle veya kota
nedeniyle devirde önceden hazırlanmış dosya kullanılır. Komut dosyayı
oluşturduktan sonra başarısız olursa kullanılmayan dosyayı silmeden veya yeni
bir yolla tekrar denemeden önce `show` ile sahipliği doğrulayın. Sonraki
yazma işlemlerinde yeni sıra numarasını ve sahip dosyasını kullanın.

`revise --charter FILE --confirm`, çalışma belgesinin yeni sürümünü günlüğe
ekler ve mevcut sahibin sıra numarasını artırır. Yeni sürümde projelerin
sabitlenmiş değerleri korunur ve yetki daraltılabilir. Projeleri başka
değerlere sabitlemek veya yetkiyi genişletmek için ayrı kampanya başlatın.

### Proje için Guardian

Geçerli kayıtlı projede yerel gözetimi `oksoko config --guardian on` ile açın, `oksoko config --guardian off` ile kapatın. Okunabilir bir rapor için `oksoko guardian check`, yapılandırılmış bulgular için `oksoko guardian check --json` çalıştırın. Başka bir kayıt seçmek için genel `--project /path/to/project` seçeneğini kullanın.

Guardian süresi geçen kullanım haklarını, sahipsiz süreç gruplarını, kota kuyruğunda geçen süreyi, saklanan çalışma kopyalarını, bekleyen inceleme ve teslimatları, sağlayıcıyı engelleyen proje yollarını ve son Git kontrol noktasından beri değişmiş yolları bildirir. Git karşılaştırması yol adlarını ve değişiklik durumunu kapsar. Bildirim dosyaları listelenirken tanınan dosya adları gösterilir. Dosyalar açılmaz ve güvenlik açığı veritabanı sorgulanmaz. Guardian yerel SQLite durumunun kontrol noktasına yazılmış olmasını gerektirir. Veritabanı meşgulse yeniden deneyin. Git denetimleri alt modül çalışma kopyalarındaki değişiklikleri atlar. Yapılandırılmış harici clean veya process filtreleri güvenli incelemeyi engelliyorsa bunu bildirir.

## 5. Yerel MCP sunucusu (yerel CLI oturumları için)
```bash
oksoko --project /path/to/project mcp-serve --read-only
oksoko integrate --dry-run       # Uyumlu bir istemci için projeye bağlı, salt okunur MCP kaydını önizleyin
```

Yardımlı kurulum için hangi istemcilerin ve projelerin kullanılacağını asistana bildirin. Asistan denetimleri çalıştırabilir ve önerilen değişiklikleri sohbet içinde açıklayabilir.

Birden çok kayıtlı proje için kaydı `oksoko integrate --dry-run --multi-project` ile önizleyin. İstemci varsayılan olarak `oksoko mcp-serve --multi-project` komutunu salt okunur kipte başlatır. Hedef belirsizse `oksoko_projects` aracını çağırın ve kullanıcıdan projenin kanonik yolunu seçmesini isteyin. Kota ve iz kaydı sorguları dahil her proje işleminde bu yolu `project_path` olarak verin. Projeyi haber vermeden değiştirmeyin. Başka projeye ait bir görevin iz kaydı alınamaz. Bu kip yalnızca sahibe bağlı ortak iş akışlarıyla genişletilebilir. Doğrudan yazma seçenekleri ve tek işçiye görev gönderme bu kipte kullanılamaz.

Bir çalıştırmayı raporlarken istenen, planlanan ve bildirilen profil, model ve efor düzeyini ayrı ayrı belirtin. Ölçülen kotayı ve ölçüm zamanını, varsa kaydedilen devri ve son sonucu ekleyin. Eksik bilgileri bilinmiyor olarak işaretleyin.

Yerel MCP `oksoko_read_memory` kipini kendiniz seçin. Destekleniyorsa yeni bağlamda imleçsiz `{"mode":"auto"}` ile başlayın. Eski `full` (varsayılan), `summary`, `delta` ve `search` kiplerini koruyun. Küçük ve eksiksiz bir `full` yanıtından sonra kısa notu tekrar okumak için imleçsiz eski `full` isteğini kullanabilirsiniz. Büyük bir `summary` sonrasında yalnızca görünümün tamamını aynı oturum ve kapsamda koruyorsanız son `cursor` ve `context_retained: true` ile `auto` isteğini yineleyin. İmleci tüm değişiklikleri işledikten sonra güncelleyin. `reset: true` dönerse görünümü tümüyle değiştirin. Devir, sıkıştırma, yeniden bağlantı, sahip, proje veya yetki değişimi, geçersiz imleç ya da bağlam kaybında eski görünümü ve imleci atın. Yalnızca geçerli izinle baştan başlayın. Eksik veya kesik bağlamda ya da tam metin gerekirse `full` isteyin. Kaynak dosyaları doğrudan okuyun. Bellek yürütme, test veya K01 okuma kanıtı sayılmaz, yazma veya tekrarlama izni vermez.

`oksoko_read_memory`, seçili kayıtlı proje için başlatılmış stdio bağlantısında `auto`, `full` (varsayılan), `summary`, `delta` ve `search` kiplerini destekler (`result.content[0].text` içindeki JSON'ı okuyun). Opak `key` ve `cursor` ile yerel bir görünüm oluşturmak için `summary` kullanın; `cursor` (en fazla 128 karakter) ve `context_retained: true` ile `delta` isteğini yalnızca önceki görünümün tamamı aynı oturumda eldeyken gönderin, sıkıştırma, devir veya tek bir öğenin kaybından sonra yeni `summary` isteyin ya da `context_compacted: true` gönderin. `mode: "unchanged"` yanıtında görünümü koruyun; `mode: "delta"` yanıtında yeni imleci benimsemeden önce `deleted`, `added` ve `changed` değişikliklerini uygulayın; `reset: true` ile `mode: "summary"` döndüğünde tüm görünümü değiştirin. `search` için 1–512 boş olmayan karakterlik `query` verin. `include_stale`, `full` dışındaki her kipte isteğe bağlıdır. Geçersiz argümanlar JSON-RPC `-32602` hatası verir; reddedilen proje, çalışan bağlamı veya güvensiz dosya araç hatası döndürür (erişim kaybedildiğinde önceki yerel belleği atın). Tüm bellek güvenilmeyen bağlamdır; K01 kaynak okuma koşulunu karşılamaz, yazma yetkisi vermez, test kanıtı sayılmaz ve yeniden oynatma yetkisi vermez.

### İstemci entegrasyonlarını güncelleme veya geri yükleme

Kurulum ve yükseltme sırasında varsayılan konumlardaki ve kayıtlı profillerdeki beceri ve MCP uyumluluğunu `oksoko integrate --audit` ile denetleyin. Onaylı profilleri ve kipi her zaman belirtin. Bu seçenekleri vermezseniz Oksoko keşfedilen tüm profilleri seçer ve sahibe bağlı iş akışları için yetki gerektiren `multi_project_workflows` kipini kullanır. Yalnızca beceri dosyalarını güncellemek için `skill_only` kipini seçin.

Örneğin varsayılan Codex profili için salt okunur bağlantıyı `oksoko integrate --apply --profiles codex --mode multi_project_readonly` ile önizleyin. Etkilenen dosyaları ve engelleri inceleyin. Onaydan sonra `oksoko integrate --apply --confirm --profiles codex --mode multi_project_readonly` çalıştırın. Dosyalar değiştiğinde dönen `backup_id` değerini saklayın. Etkilenen istemciyi yeniden başlatın veya yeni bir istemci oturumu açın. Ardından denetimi yineleyip araç keşfini ve proje durumunu doğrulayın.

Varsayılan davranış, bir engel varsa uygulamanın tamamını durdurur (fail-closed). Bu durumda plan `blocked_profiles` ve `eligible_profiles` alanlarını gösterir. İki listede de profil varsa `hint`, uygun profilleri açıkça nasıl seçeceğinizi veya `--skip-blocked` seçeneğini nasıl kullanacağınızı gösterir. v0.8.4’ten beri `oksoko integrate --apply --skip-blocked`, herhangi bir dosyası engellenen profili bütünüyle atlar. Böylece o profilin beceri ve MCP dosyalarına dokunulmaz. Onaylı profiller ve kiple önizleyin, ardından uygun değişiklikleri uygulamak için `--confirm` ekleyin. Bu seçenekle plan `skipped_profiles` ve `skipped_changes` alanlarını gösterir. Ortak `owner_key` dosyası engelliyse uygulama yine durur.

Yedek kimliğini kullanarak geri yüklemeyi `oksoko integrate --rollback <id>` ile önizleyin. Onaydan sonra `oksoko integrate --rollback <id> --confirm` çalıştırın. Güncellemeden sonra istemci aynı MCP dosyasına kendi ayarlarını kaydettiyse yalnızca Oksoko kaydı geri yüklenir (önizlemede `restore_entry`). İstemcinin değişiklikleri korunur. Mevcut ortak dış sahip anahtarları özel yollarında bilerek korunur (`changes` içinde `retain` ve `retained_keys` listesinde bildirilir) ve geri alma sırasında asla taşınmaz veya silinmez; böylece değişmeyen ya da eşzamanlı başvurular geçerli kalır. Tanınan etkin başvurular veya eksik ya da değişmiş Oksoko kaydı, beceri dosyası ya da sahip anahtarı geri yüklemeyi yine durdurur. Farkları inceleyin.

Geri alma sırasında beceri veya MCP dosyası kısa süreliğine kendi yolunda görünmeyebilir. Oksoko, açık dosyaya sonradan yazılan verileri de korumak için taşıdığı dosyayı özel `integration-backups/<id>` dizininde `retained-*` adıyla saklar. Yedek başka bir dosya sistemindeyse istemci dosyasının yanındaki `.oksoko-rollback-<id>` dizinini kullanır. Çakışma veya kesinti yüzünden bir `pending-*` dosyası kalırsa komut satırı dosyanın yolunu gösterir ve yeniden denemeyi engeller. İstemciyi durdurun, iki sürümü de koruyun ve istemci dosyasındaki farkları giderin. Ardından bekleyen dosyayı özel bir arşive taşıyıp tekrar önizleyin.

### Değiştirilen proje dizinini kurtarma (ENV1)

Kayıtlı yoldaki çalışma kopyası değiştirildiyse salt okunur önizleme için `oksoko --project /path/to/project rebind` çalıştırın. Proje kimliğini, yolu, eski ve yeni dizin kimliklerini ve geçmiş kayıtlarının sayılarını doğrulayın. `waiting_tasks_count`, `resume` komutunun yeni dizinde çalıştıracağı görev sayısıdır. `running_tasks_count`, çalışıyor görünen görevlerin sayısıdır. Süreçleri kapanmışsa rebind onaylandığında bu görevler sürdürülebilir duruma döner veya incelemeye ayrılır. `reserved_jobs_count`, yeri ayrılmış ama başlatılmamış External Director işlerinin sayısıdır. Rebind onaylandığında bunlar iptal edilir. Önce engelleri giderin. `panel_job`, `work_job` (ortak iş) ve `telegram_job`, projenin böyle bir işinin beklediğini, kota nedeniyle durakladığını veya çalıştığını gösterir. `work_job`, yarıda kesilen veya son adımını Oksoko'nun henüz doğrulamadığı bir ortak işi de gösterir. Paneli başlatın. Panel işi sürdürür veya bitirir. `external_job` bir External Director işinin çalıştığını, `chat_job` ise başka bir projede de olabilen bir sohbetin yanıtlandığını gösterir. Bitmesini bekleyin veya iptal edin. `active_lease`, çalışan bir sürecin projeyi kullandığını gösterir. Kapanmış bir sürecin kullanım hakkı engel sayılmaz ve onayla birlikte bırakılır. Yalnızca `can_rebind` değeri doğruysa ve kullanıcı yeni dizinin bu projeye ait olduğunu onaylarsa `oksoko --project /path/to/project rebind --confirm` çalıştırın. Kimlik değişikliği ve denetim olayı aynı işlemde kaydedilir. Proje kimliği, görevler, kontrol noktaları ve commit edilmemiş değişiklikler korunur. `ok` sonucunu doğrulamak için önizlemeyi yineleyin.

Kayıtlı dizin silindiyse `oksoko forget PROJE_KİMLİĞİ --confirm` kaydı arşivler. Komut önce sahip süreci kapanmış kullanım haklarını bırakır ve yalnızca yeri ayrılmış External Director işlerini iptal eder. Engel olan işlerin adları yukarıdakilerle aynıdır, ama yarıda kalan bir ortak iş engel olmaz. `lease`, çalışan bir sürecin projeyi kullandığını gösterir. `queued_task`, `running_task`, `leased_task`, `paused_quota_task` ve `blocked_task` çalışan veya bekleyen görevleri, `deliverable` bekleyen bir teslimatı, `unverified_deliverable` ise hazırlanan dosyaları doğrulanamayan bir teslimatı belirtir. Sohbet geçmişi taşıyan bir `work_job`, metin o projeye ait olabileceği için her projenin `forget` işlemini engeller. Sırada kalan, kota nedeniyle duraklayan veya engellenen görevleri `oksoko --project /path/to/project cancel TASK_ID` ile iptal edin. Bu komut dizin silinmiş veya değiştirilmiş olsa da çalışır. `retained_checkout`, bir yazma görevinin inceleme beklediğini, başarısız olduğunu veya iptal edildiğini ve varsa değişikliklerinin yalnızca listelenen çalışma kopyasında bulunduğunu gösterir. Gerekenleri kopyadan alıp `git worktree remove` ile kaldırın. İsterseniz `--discard-deliverables` ekleyerek projeyi arşivleyin ve kopyayı yerinde bırakın. Bu seçenek bekleyen teslimatları da reddeder. Diskte kopya kalırsa `forget` bunların bulunduğu dizini gösterir.

Dosyaları değiştirirken yarıda kalan bir uygulama, çalışma kopyasının Git dizininde bir günlük bırakır. Siz işlemi orada `oksoko deliverables apply` ile tamamlayana kadar `forget` ve `rebind` bekler. O çalışma kopyası artık yoksa `oksoko forget PROJE_KİMLİĞİ --confirm --abandon-restore` geri yüklemeden vazgeçer ve projeyi arşivler. Ardından dizini `oksoko init` ile yeniden kaydedin. Seçeneği yalnızca özgün çalışma kopyası artık yoksa kullanın, çünkü başka bir yerde duran günlük sonradan tamamlanamaz. Kayıtlı dizinde bir günlük varken bu seçenek reddedilir. Dosyalar tamamlanmış, yalnızca veritabanı kaydı eksik olsa da böyledir. Bu durumda orada `oksoko deliverables apply` komutunu yineleyin. Dizin kayıtlı yolda duruyor ama günlük bulunamıyorsa, örneğin `.git` dizini başka yere taşındıysa seçenek yine reddedilir. `.git` dizinini yerine koyun. Geri yükleme için dizinde gereken bir şey kalmadıysa proje dizinini taşıyın veya yeniden adlandırın. Proje bir alt dizindiyse ve yalnızca o alt dizin silindiyse günlük hâlâ çalışma kopyasının Git dizinindedir. `forget` o zaman yerini gösterir. Özgün dosyaları içerdiği için önce onu başka bir yere taşıyın. Seçenek diğer engelleri aşmaz.

### Dış yönetici önizlemesi

External Director destekleyen bir sürümde operatör, Claude Code, Codex veya Antigravity oturumundan açıkça seçilen bir çalışana yapılan bağlantıyı önizleyebilir. Oksoko’nun çalıştığı makinede sağlayıcının resmî oturum açma yöntemini kullanın. Adlandırılmış profiller `oksoko agents profile-add` ile kaydedilebilir. Çalıştırmaya izin vermeden önce profili ve projenin izin listesini doğrulayın.

```bash
oksoko --project /path/to/registered/project integrate --dry-run \
  --external-worker codex-4 --external-owner-key-file /private/oksoko-owner.key \
  --external-dispatch
```

Deneme çalıştırması, yapılandırmayı kurmadan istemci ayarlarını gösterir. Operatöre ait özel anahtar dosyası proje dışında tutulur ve 64 küçük harfli onaltılık karakter içerir. İş akışı araçlarını önizlemek için sahip anahtarıyla `--external-workflows` kullanın. Standart deneme çalıştırması projeye ait salt okunur MCP araçlarını sunar.

Harici çalışan ön denetimi, önbelleğe alınmış sürüm üst verilerini `update` altında verir. Bu erişimin etkinleştirildiği bir çalışan veya ortak iş akışı bağlantısı, `oksoko_update_check` aracını boş argüman nesnesiyle çağırarak verileri açıkça yenileyebilir. Her iki sonuçta da `status`, `current_version`, `latest_version`, `release_url` ve `apply_supported` bulunur. İş için yer ayırmadan veya işi göndermeden önce başlatan ajanın güncelleme yöntemini izleyin. [Oksoko becerisi](../skills/oksoko/SKILL.tr.md#güncelleme-kontrolü-işi-iletmeden-önce)

Bağlı projeden bir `task_id` ile `oksoko_trace` çağırarak gizli bilgileri maskelenmiş uçuş kaydı zaman çizelgesini okuyun. Yerel panel, aynı çizelgeyi panelin bearer belirteciyle `GET /api/projects/<project_id>/tasks/<task_id>/trace` adresinde sunar. Telegram Mini App’in `GET /api/state` yanıtındaki `jobs_with_task_ids`, gösterilen işler arasında bir Oksoko görevine bağlı olanların sayısıdır. Biten işlerde maskelenmiş yanıt da bulunur.

Antigravity CLI için önizlemedeki `mcpServers.oksoko` kaydını hedef profilin MCP yapılandırmasında kullanın. Yerel `agy mcp add` komutu da kayıt yapabilir. Ortam seçeneklerini sunucu adından önce verin. Önizlemedeki programı ve argüman sırasını koruyun. `agy mcp list` kaydı denetler. ACP sunucusunu çalıştıran uygulama, oturumu oluştururken yerel stdio sunucusunu da sağlayabilir. [Antigravity MCP yapılandırma kılavuzuna](https://antigravity.google/docs/cli/mcp/) ve [Antigravity ACP başvurusuna](https://antigravity.google/docs/cli/acp/) bakın.

### İşi başlatan istemciye Oksoko becerisini ekleme

Panelde **Ayarlar → Entegrasyonlar** bölümünü açın. Oksoko becerisini veya MCP yapılandırmasını önizlemek, uygulamak ya da kaldırmak için desteklenen bir istemci seçin. Salt okunur MCP kaydı için kayıtlı bir proje seçin ve uygulamadan önce önizlemeyi kontrol edin.

Elle kurulum için [Oksoko beceri dizinini](../../../skills/oksoko) işi başlatacak istemcinin kişisel beceri klasörüne kopyalayın. Dizin adını `oksoko` olarak bırakın. Oksoko’nun yönetilen sağlayıcılarıyla da çalıştırdığı projelerde kişisel klasörü kullanın. Bu bağdaştırıcılar projedeki özelleştirme yollarını denetler.

| İstemci | Kişisel hedef dizin |
|---|---|
| Claude Code | `~/.claude/skills/oksoko/` · [Claude Code becerileri](https://code.claude.com/docs/en/skills) |
| Codex | `~/.codex/skills/oksoko/` (Panelin varsayılanı, Codex 0.179.0 tarafından keşfedilir) veya `~/.agents/skills/oksoko/` · [Codex beceri konumları](https://learn.chatgpt.com/docs/build-skills) |
| Antigravity | `~/.gemini/config/skills/oksoko/` · [Antigravity becerileri](https://antigravity.google/docs/skills) |

Yeni bir oturumda istemciden kurulum veya yönetilen görev devri için Oksoko becerisini kullanmasını isteyin. MCP bağlantısı projenin onaylı kapsamını ve çalışan profilini kullanabilir. Operatör sağlayıcının kendi istemcisinde oturum açmayı tamamlar.

### Terminalden veya MCP üzerinden ortak çalışma kipleri

Analiz, Otomatik, Ortak yanıt, Eleştirel inceleme, Yanıtları karşılaştır, Arka planda inceleme ve Zamanlanmış iş aynı iş hizmetini kullanır. Web hizmeti kapalıyken `oksoko work serve` ile ön planda bir çalıştırıcı başlatın. Çalışan web hizmeti de aynı kalıcı kuyruğu işleyebilir.

Bir üye sonuç döndürmeden kotasını tüketirse otomatik ajan geçişi o adımı başka bir ajana devredebilir. Ortak yanıt çalışanları, Eleştirel inceleme rolleri ve Yanıtları karşılaştır kipindeki adaylar ile hakem ayrı ajan ailelerini ve kota havuzlarını korur. Klasörle yürütülen işler kayıtlı projenin otomatik ajan geçişi ayarına da uyar.

```bash
oksoko work serve
oksoko --project /path/to/registered/project work submit --mode tournament \
  --request-id compare-two-plans "Compare the two proposals and show the evidence."
oksoko work status JOB_ID
oksoko work cancel JOB_ID
```

`work submit --folder` ile yapılandırılmış iş akışı köküne göre bir klasör verin veya bu kök içinde kayıtlı bir `--project` kullanın. İkisi de verilmezse iş proje klasörü olmadan başlar. MCP iş akışı istekleri sunucuya bağlı projeyi ve operatörün sahip anahtarını kullanır. `oksoko_work_*` araçları o sahip ve proje için iş gönderme, durum sorgulama, iptal, kota sonrası sürdürme, listeleme ve zamanlama onayını destekler. Kayıtlı TEAM denemelerini ve önbellekteki hesap kotasını görmek için `oksoko work status JOB_ID --attribution` kullanın veya `oksoko_work_status` aracına `include_attribution: true` verin. Özel bir `OKSOKO_WEB_PROJECT_ROOT` kullanıyorsanız kuyruk çalıştırıcısında projeleri içeren dizinin mutlak yolunu belirtin. Bu değeri yalnızca çok projeli iş akışı kayıtları taşır. Entegrasyon önizlemesinde `--multi-project` kullanın veya istemciyi bu değişken tanımlıyken başlatın.

Zamanlanmış iş için `--run-at` ile UTC farkını içeren bir saat verin. Dönen zamanlamayı ve onay özetini operatöre gösterin. Açık onaydan sonra özet değerini `oksoko work approve JOB_ID --digest DIGEST` komutuna veya karşılık gelen MCP aracına verin. Çalıştırıcı etkin olduğunda zamanlamaya uyar.

### Ortak bir işi takip etme

AUTO, `19 + 32 kaç?` gibi bağımsız bir isteği tek ajana sorup yanıtı yerel olarak denetleyebilir. Boş veya yanlış yanıt başarısız sayılır. Mevcut planlar, dosyalar, önceki bağlam ve açık inceleme istekleri için ilgili iş akışını koruyun.

Başlatıldığı doğrulanan her denemede `reported_tokens` ve `reported_cache` alanlarını okuyun. Codex önbellek okumaları girdiye dahildir. Claude ayrı okuma ve yazma sayaçları bildirir. Bildirilmeyen değerler bilinmiyor olarak kalır. Makbuzu yeniden okumak yeni çağrı başlatmaz. Hesap kotası başka işlerin tüketimini içerebilir.

`work submit --mode auto --effort low "Notları özetle"` ile desteklenen bir efor seçebilirsiniz. Model için `--model` kullanın. MCP alanları `model` ve `effort`. Otomatik seçim için bu alanları boş bırakın. Bağımlı adımlar önceki doğrulanmış sonuçları alır. Geçersiz plan işi durdurur. Claude Code plan kipinde farklı bir model seçebilir.

İlk projeyi ve iş sahibini doğrulayın. `work status JOB_ID --follow 20 --attribution` ile en fazla 20 saniye bekleyin. Yeniden bağlanınca `work missed` ile bitmiş işlerin sonuçlarını (`jobs`) ve işlem bekleyen işleri (`attention`) ayrı inceleyin. Bekleyen işin nedeni `wait_reason`, eksik veya başarısız incelemeler `review_summary` alanındadır. Çalıştırıcı salt okunur bir adımda durduysa `work resume JOB_ID` neyin yarıda kaldığını ve neyin bittiğini gösterir, `--confirm` yalnızca o adımı yeniden başlatır. Yalnızca bitmiş işin sonucunu kullanıcıya gösterdikten sonra `work ack JOB_ID` ile teslimi kaydedin. MCP araçları `oksoko_work_status`, `oksoko_work_missed` ve `oksoko_work_ack`. Hesap kotasındaki değişim eşzamanlı işleri de içerebilir.

Zamanlanmış işe `--max-steps 3 --max-duration 300 --max-repairs 1 --verification both` ekleyerek sınır koyabilirsiniz. Bu seçimde kurallara dayalı doğrulama ve bağımsız inceleme gerekir. `--max-tokens` ve `--max-quota-points` çağrılar arasında gözlenen kullanıma göre işi durdurur. Başlamış çağrının tüketimini sınırlayamaz. Ölçüm eksikse iş durur. Hesap kotasındaki değişim tek göreve bağlanamadığından kota puanı sınırı seçilirse ölçülemeyen ilk denemeden sonra iş durur. Bu ayarlar komut çalıştırma veya yazma izni vermez.

`oksoko preferences show` proje tercihlerini gösterir. Örneğin `oksoko preferences set effort low` ile eforu kaydedebilir, `change` ile değiştirebilir ve `forget effort` ile silebilirsiniz.

### Proje konsülünü çalıştırma

Kayıtlı bir projede salt okunur inceleme başlatın. Onayınıza sunulacak bir düzeltme de istiyorsanız `--fix` ekleyin.

```bash
oksoko council run "Yeniden denemelerde aynı kaydın iki kez yazılıp yazılmadığını inceleyin"
oksoko council run "Çift yazma hatalarını inceleyip düzeltin" --project /projenizin/yolu \
  --members claude@sonnet:high,codex@default:highest,agy --chair claude --auditor codex --fix --timeout 600 --json
oksoko council run "Yeniden deneme davranışını inceleyin" --members codex@default:highest,claude@sonnet:high --rounds 2
oksoko council status ID --project /projenizin/yolu --json
oksoko council show ID --project /projenizin/yolu
oksoko council retry ID --project /projenizin/yolu
```

`--members`, `--chair` ve `--auditor` için `profile`, `profile@model` veya `profile@model:effort` biçimini kullanın. `:highest` desteklenen en yüksek eforu ister. Açıkça belirtilen efor düzeyi desteklenmiyorsa iş başlatılmaz. Çalıştırmaya özel seçimler kalıcı genel ayarları ve profil ayarlarını değiştirmez. `council status ID --json`, istenen, planlanan, gönderilen ve çalışma sırasında doğrulanan model ve efor değerlerini (doğrulanamayanlar için `UNKNOWN`), tekilleştirilmiş kota havuzlarını, kaynak kimliğiyle izlenen bulguları (`finding_tracking`, `missing_findings`, `unresolved_loss`) ve hata kodlarını (`spawn_error`, `timeout`, `nonzero_exit`, `eligibility_denied`, `parse_error`, `missing_report`, `truncated_output`, `quota_wait`, `cancelled`) kaydeder. Uygun başarısız veya atlanmış incelemecileri yeniden denemek ve planlı ikinci tur işlerini sürdürmek için `oksoko council retry ID` kullanın. Tamamlanmış raporlar korunur. Rapor kümesindeki değişiklik önceki sentezi geçersiz kılabilir. `oksoko council retry ID --retry-held <member>`, bekletilen üyenin ikinci turdaki güvenli salt okunur eksik değerlendirmelerini veya kaynak okuması doğrulanamayan 1. tur üyesinin incelemesini yinelemek için operatörün açık iznidir. Bu seçenek verilmezse `held` koruması sürer. `oksoko quota history` yerel geçmişten en fazla 10.000 satır okur ve projenin son 100 denemesini gösterir. Bir profilin neden atlandığını veya başarısız olduğunu anlamak için `oksoko council status ID --json`, `oksoko route explain --json`, `oksoko agents inspect NAME --json`, `oksoko logs --limit 30` ve `oksoko trace TASK_ID --json` komutlarını birlikte kullanın.

Varsayılan olarak, otomatik yönlendirmeye uygun ve güncel kotası ayrılmış payın üzerinde olan tüm proje ajanları incelemeye katılır. İncelemecileri `--members` ile adlandırabilirsiniz. Açık seçim gerektiren ajanları da bu listeye ekleyebilirsiniz. Her ajan projenin izin listesi, kota, ücretlendirme ve sağlayıcı denetimlerinden geçer. Her görevi atandığı ajan yürütür. Özet, atlanan ajanları ve gerekçelerini gösterir. Bulguların birleştirilmesi için ayrı ajan ailelerinden ve ayrı kota havuzlarından en az iki rapor gerekir. İncelemecilerden biri başkan olabilir. `--chair` belirtmezseniz raporları birleştirebilen ilk incelemeci, bulguları önem dereceleriyle birlikte numaralandırır.

`--fix` için temiz bir Git çalışma dizini gerekir. Konsül, proje kilidini aldıktan sonra commit kimliğini özetteki `base_commit` alanına kaydeder. Her incelemeci, başkan, yazar ve denetçi bu commit’ten açılan ayrı bir çalışma kopyasında görev yapar. İncelemecilerden biri düzeltmeleri hazırlar. Konsül, denetimden önce doğrulanmış teslimatın aynı commit’i temel aldığını denetler. Commit kimlikleri farklıysa çalışma durur ve teslimat elle incelemeniz için saklanır.

Farklı bir ajan ailesinden ve kota havuzundan bir denetçi, doğrulanmış değişiklik farkını salt okunur olarak inceler. Denetçi varsayılan olarak raporunu tamamlayan incelemecilerden seçilir. `--auditor` ile izin verilen başka bir ajanı da seçebilirsiniz. Başkan veya denetçi güvenlik politikası gereği isteği reddederse ya da sonuç ürettikten sonra kotası dolarsa konsül o aşamayı başka bir sağlayıcıya atamadan durur. Özetteki `skipped` alanında sağlayıcı ve görev kimliği yer alır. Kota sonuç üretildikten sonra dolduysa bu kayıtta `replay_blocked_reason: quota_after_result` yer alır ve görev `needs_review` durumunda kalır. Yazarın hazırladığı teslimatı inceleyebilirsiniz. Görevler sırayla yürütülür. `--timeout` her ajan görevi için saniye cinsinden süreyi belirler.

Komutun verdiği kimlikle ilerlemeyi görmek için `status`, raporları, bulguları ve denetim sonucunu okumak için `show` kullanın. Üç komut da `--json` seçeneğini destekler. Özet, `state/councils/<proje-kimliği>/<kimlik>/` dizinini ve elle denetim bekleyenler dahil teslimatların `deliverable_task_ids` listesini içerir. Tamamlanan düzeltme `needs_review` durumunda onayınızı bekler. Kayıtlı projede `oksoko deliverables inspect GÖREV_KİMLİĞİ` ile teslimatı, `oksoko deliverables preview GÖREV_KİMLİĞİ` ile farkı inceleyin. Onaylıyorsanız aşağıdaki uygulama komutuna incelediğiniz özet değerini verin.

## 6. Elle kota kurtarma ve teslimatı uygulama
```bash
# Canlı ölçümü olmayan, çalışırken kotası tükenmiş sağlayıcıyı açıkça kurtarın (--confirm gerekir)
oksoko quota recover claude --confirm --reason "Verified plan window reset"

# Yazma yetkili çalışanların doğrulanmış teslimatlarını listeleyin, inceleyin, uygulayın veya reddedin
oksoko deliverables list
oksoko deliverables inspect <task-id>
oksoko deliverables apply <task-id> --confirm --expect-manifest-sha256 <approved-hex>
oksoko deliverables discard <task-id> --confirm --expect-manifest-sha256 <reviewed-hex>
```

Uygulama için `--confirm` ve `deliverables inspect` çıktısındaki onaylanmış `manifest_sha256` gerekir (64 küçük harfli onaltılık karakter). Onaylanmış bir özet değeri her proje ve görev için yalnızca bir kez uygulanabilir. Bu, ilgili dosyalar daha sonra taban içeriklerine geri döndürülse de geçerlidir. Önizleme, Git indeksinde teslimatla ilgisi olmayan değişiklikler varsa uyarır. Bunlar uygulamayı engellemez. Teslimat yollarıyla çakışan değişiklikler uygulamayı engelleyebilir.

Oksoko projelerin yalıtılmış çalışma kopyalarını ve dallarını yerinde bırakır. Salt okunur çalışmaların, `Source files:` satırı olan konsüllerin ve yama karşılaştırmasındaki adayların kopyaları da buna dahildir. `oksoko status` kopyaların bulunduğu dizini, sayısını, boyutunu ve hangilerinin kullanımda olabileceğini gösterir. Eski kopyaları kaldırmak için [bilinen sınırlamalara](../KNOWN_LIMITATIONS.md) bakın.

Yalıtılmış çalışma kopyasındaki bir yazma işinin süresi dolarsa Oksoko, süreç durduktan sonra değişiklikleri kaydeder. Görev `needs_review` durumunda kalır. `list`, `inspect` ve panel bu teslimatı yarım kalmış olarak işaretler (`"unfinished": true`). Dikkatle inceledikten sonra her zamanki gibi uygulayın veya reddedin. `council --fix` ve yama karşılaştırması yazarları bu kapsamda değildir: Değişiklikleri teslimat oluşturulmadan saklanan çalışma kopyasında kalır.

Bekleyen bir teslimatı reddetmek için `--confirm` ve incelediğiniz `manifest_sha256` ile `deliverables discard` komutunu veya panel önizlemesindeki **Reddet** düğmesini kullanın. Reddedilen teslimat bekleyenler listesinden çıkar ve sonradan uygulanamaz. Proje dizini, hazırlanan dosyalar ve görev kaydı değişmez. Uygulanmış, uygulanmakta olan veya incelemeden sonra değişmiş bir teslimat reddedilemez. Panel bunun için `POST /api/projects/<id>/deliverables/<task-id>/discard` adresini `{"confirm": true, "manifest_sha256": "<hex>"}` gövdesiyle kullanır.

Başarılı yazma çalışanları TEAM yöneticisine test sonucunu `passed`, `failed`, `not_run` veya `unknown` olarak bildirir. Oksoko çalışanın bildirdiği durumu çalıştırma tanı bilgileriyle birlikte saklar. Böylece yönetici yeniden başlatmadan sonra okuyabilir. Testleri doğrulamak için kontrolleri teslim edilen değişiklikler üzerinde çalıştırmak gerekir.

### Tamamlanan geri yüklemelerin yedekleri

Teslimat uygulandığında özgün dosyalar özel bir geri yükleme yedeğinde saklanabilir. Kayıtlı proje bir alt dizin olsa da Git çalışma dizininin kökünü kullanın.

```bash
oksoko restore-backups --root /path/to/checkout --json
oksoko restore-backups --root /path/to/checkout --remove BACKUP_NAME --confirm
```

Liste, tamamlanmış yedeklerin ve yarıda kesilen uygulamaların bıraktığı dizinlerin (`cleanup-…`, `retired-…` ve eski `cleanup` dizini) adlarını ve boyutlarını gösterir. Oksoko, yürüttüğü uygulamaya ait olduğunu doğrulayamadığı günlükleri olduğu yerde bırakır. Komut, `retired-…` dizinlerini listeler ama silmez. Aynı kurulumdan bir sonraki teslimatı uyguladığınızda Oksoko geri alma işlemini tamamlar. Diğer yedekleri kalıcı olarak silmek için `--remove AD --confirm` kullanın. Birden fazla ad seçmek için `--remove` seçeneğini tekrarlayın. Etkin kurtarma günlükleri yerinde kalır.

### Kayıtlı filolar ve yama karşılaştırması

```bash
oksoko agents fleet-save review --member codex@MODEL:EFFORT --member claude
oksoko agents fleet-list --json
oksoko agents fleet-preview review --json
oksoko deliverables compare --fleet review --prompt "Implement the issue" --json
oksoko agents fleet-remove review
```

Üyeler için kayıtlı bir bağdaştırıcı veya kimlik doğrulama profilinin adını kullanın. İsterseniz model ve efor da belirtebilirsiniz. Önizleme her üyeyi proje kabul kuralları ve önbellekteki kotaya göre denetler. Sonuçları kaydetmeden canlı kotayı sorgulamak için `fleet-preview --probe` kullanın.

Karşılaştırmaları değişiklik içermeyen bir geliştirme dizininden çalıştırın. Bir filo kullanın veya en az iki aday için `--candidate SPEC` seçeneğini tekrarlayın. Her çalışan aynı commit’ten kendi çalışma kopyasında başlar. Yanıt, yakalanan her yama için görev kimliğini, bildirim dosyasının özetini, fark istatistiklerini ve adayın çalışma kopyasını (`kept_checkout`) listeler. `--checks` seçeneği bu sürümde kapalıdır. Adayı `deliverables inspect` ile inceleyin. Ardından mevcut `deliverables apply` komutunu `--confirm` ve adayın onaylanmış bildirim dosyası özetiyle kullanın.

## 7. MCP sunucusunun izin kipleri
```bash
# Varsayılan salt okunur kip (Codex Remote Control, mobil veya yerel CLI ile inceleme için güvenli)
oksoko --project /path/to/project mcp-serve

# İsteğe bağlı yazma araçları (oturum kaydı, kontrol noktaları, salt okunur çalışan ajana görev devri)
oksoko --project /path/to/project mcp-serve --allow-write

# MCP üzerinden isteğe bağlı workspace_write görev devri (sunucuya açıkça yetki verilmelidir)
oksoko --project /path/to/project mcp-serve --allow-write --allow-workspace-write
```

## 8. Durum incelemesi, ücretlendirme ve istem kurtarma

Yeni kurulumlar ve yeni projeler için `SMART_ROUTING` temiz fabrika varsayılanıdır; mevcut açık politikalar korunur. Yeni projelerin varsayılan politikasını `oksoko config --global-routing-policy POLICY` ile, geçerli projenin politikasını `oksoko config --routing-policy POLICY` ile belirleyin. `SMART_ROUTING` altında doğrudan CLI ve TEAM çalıştırmaları, rol başına uyumlu model ve eforlar için `AUTO` ile aynı doğrulanmış geçmiş kuralını kullanır; açık seçenekler ve kayıtlı proje tercihleri önceliklidir. Son 60 günde 3'ten az karşılaştırılabilir doğrulanmış sonuç varsa yönlendirme kotaya ve desteklenen zorluk temelli efora döner; planlanan ve bildirilen seçimler ayrı tutulur. `MAX_QUOTA` uygun sağlayıcıları kullanılabilir kotaya göre sıralar. `SUBSCRIPTION_ONLY` abonelik sağlayıcılarını, `FREE_ONLY` ücretsiz ve yerel sağlayıcıları, `LOCAL_ONLY` ise yalnızca yerel sağlayıcıları kabul eder. `AUTO` uygun abonelik sağlayıcılarını, ücretsiz ve yerel sağlayıcıları kotaya göre sıralar. `MAX_QUALITY` varsa aynı iş kategorisi, rol, model ve efor için karşılaştırılabilir, doğrulanmış sonuçları kullanır. Yoksa kotaya göre sıralar. Proje izinleri, ücretlendirme denetimleri ve kota rezervleri bütün politikalarda geçerlidir.

Doğrudan bir çalıştırmanın sonucunu inceledikten sonra proje klasöründe `oksoko verdict TASK_ID pass --confirm` çalıştırın. Sonuç yetersizse `pass` yerine `fail` kullanın. Bu komut yalnızca yerel proje sahibi içindir. TEAM çalışmasında yöneticiyi ve her çalışanı ayrı değerlendirin. Kimlikler `oksoko --json run` çıktısında `task_id` ve `worker_results[].task_id` alanlarındadır. Başarılı çıkış tek başına kanıt sayılmaz. Oksoko değerlendirmeyi kaydedilmiş, tamamlanmış denemeye bağlar. Son değerlendirme öncekini değiştirir. Aynı TEAM işi bir seçim için bir kez sayılır.

Yönlendirme yalnızca aynı iş türü, rol ve fiilî izin kapsamındaki sonuçları karşılaştırır. TEAM yazma işinde yönetici `read_only`, dosyaları değiştiren çalışan ise `workspace_write` kapsamındadır. Paylaşılan sohbet sonuçları yalnızca `chat_only` için kullanılır. Son 60 günde en az üç ayrı doğrulanmış iş yoksa kota ve desteklenen zorluk temelli efor kullanılır.

Genel ayarları (`global_routing_policy` ve `project_routing_policy` dahil) `oksoko config --show` ile inceleyin. Yapılandırılmış çıktı için `oksoko config --show --json` kullanın. Genel sağlayıcı izin listesi yeni projelerin varsayılan listesini belirler. Mevcut projeler kendi listelerini korur. Çalışan panel, dosyada saklanan çalışma zamanı ayarlarını değiştiklerinde yeniden yükler. Yeni yönlendirme ve kabul denetimleri, yeniden başlatmaya gerek kalmadan güncel değerleri kullanır.

Genel varsayılanları `--default-agents LIST`, `--provider-priority LIST`, `--timeout SECONDS` ve `--retries N` ile belirleyin. İki listede de öğeleri virgülle ayırın. Kota tükenmeden önce kullanılacak eşik yüzdelerini `--proactive-warn PCT`, `--proactive-soft-stop PCT` ve `--proactive-handover PCT` ile ayarlayın. Bu `oksoko config` seçeneklerini proje ayarlarından ayrı bir komutta verin.

`--timeout` seçeneği `default_timeout_seconds` değerini belirler. Standart bağdaştırıcılar bu değeri doğrudan varsayılan kesin zaman aşımı olarak uygular. Codex gibi ilerlemeyi izleyen bağdaştırıcılar ise hareketsizlik zaman aşımını da uygular ve varsayılan kesin zaman aşımını izin kapsamı ile efor düzeyine göre `default_timeout_seconds` değerini aşmayacak şekilde daha kısa sınırlayabilir. Doğrulanan ilerleme hareketsizlik sayacını sıfırlar ve kesin sınır toplam çalışma süresini sınırlamaya devam eder.

Kota rezervleri kritik görevler için kapasite ayırır. Sağlayıcıdaki engeller ve tükenmiş havuzlar tüm önceliklerde iş kabulünü durdurur. Kullanılabilir kapasite %20 ve %10’a düştüğünde verilen uyarılar varsayılan olarak bilgilendirme amaçlıdır. %10 uyarısı mevcut `quota.proactive_soft_stop` olayını kullanır. Varsayılan %5 devir eşiğinde uygun bir eş ajan varsa Oksoko kontrol noktası kaydederek devri dener.

0 ile 100 arasında genel bir kabul eşiği belirlemek için `oksoko config --hard-quota-threshold PCT` komutunu tek başına kullanın. Kalan kota eşikte veya altındaysa hesap engellenir. Denetimin uygulandığı yerlerde oranın eksik veya eski olması da iş kabulünü engeller. OpenCode veya Ollama gibi yüzde ölçümü sunmayan, abonelik dışı bağdaştırıcılarda açıkça istenen çalıştırmalar bu denetimi geçebilir. Sağlayıcı engelleri ve ücretlendirme denetimleri geçerliliğini korur. Eşiği devre dışı bırakmak için `oksoko config --hard-quota-threshold off` kullanın.

`oksoko route explain --json` geçerli proje için ilk yönetici seçimini önizler. Belirli bir isteği incelemek için `--policy`, `--mode`, `--scope`, `--model`, `--effort` veya `--prompt` kullanın. Salt okunur MCP aracı `oksoko_route_explain` bağlı olduğu proje için aynı seçimi önizler. Varsayılan önizleme önbellekteki kanıtları kullanır ve ücretlendirmenin doğrulanmadığını bildirebilir. Sağlayıcı kanıtlarını yenilemek için `oksoko route explain --probe` çalıştırın. Denetim sağlayıcılara bağlanabilir ancak yönetilen bir iş başlatmaz. CLI, SQLite’ı salt okunur açar. Panel çalışırken mevcut WAL’daki değişiklikler dahil kesinleşmiş durumu okuyabilir.

Durum kaydı oluşturmadan çözümlenmiş konumları görmek için `oksoko --json paths` kullanın. Kaldırma planını `scripts/uninstall.sh --purge-state --dry-run` ile inceleyin.

`oksoko agents --json` ücretlendirme kanıtlarını ve ücret onayının durumunu gösterir. `oksoko agents billing-ack <provider> --confirm` komutunu yalnızca doğrulanmış hesabın abonelik kullandığını ve aşım ücretlerinin kapalı olduğunu teyit ettikten sonra kullanın. Onayı `--revoke` ile geri alın. Ücretli olduğu bilinen oturumlar (API anahtarı, Console, Bedrock, Vertex ve Foundry dahil) ve doğrulanmamış oturumlar engelli kalır. Profile bağlı kredi onayı için Antigravity bölümüne bakın.

Ücret onayı 24 saat sonra sona erer. Yetkili kaynaktan durum denetimi başarısız olursa geçici bir hata bile onayı kaldırabilir. Tek projedeki bağlam engeli ise temiz projeler için genel onayları etkilemez. Yeniden onaylamadan önce hesaba erişilebildiğini ve yalnızca aboneliğin kullanıldığını denetleyin. Hesap, profil, çalıştırılabilir dosya veya incelenen ayarlardaki değişiklikler de yeni onay gerektirebilir.

Codex kullanıcı oturumları kullanıcı profilinin `config.toml` dosyasında etkin MCP sunucularını koruyabilir. `NativeContext` Oksoko kaydını doğrular ve desteklenmeyen yazma seçeneklerini, proje veya sistem MCP geçersiz kılmalarını ve güvensiz ücretlendirme veya kanca ayarlarını hâlâ “emin değilse engelle” (fail-closed) ilkesiyle reddeder. Yönetilen Codex çalışanları tüm kullanıcı MCP sunucularını devre dışı bırakarak `-c mcp_servers={}` ile başlatılır. Claude’un ayrı ayar denetimleri vardır.

Yönetilen Claude, `--setting-sources user --strict-mcp-config --mcp-config '{"mcpServers":{}}'` ile başlar. Bu durumda Claude proje ayarlarını, yerel ayar dosyalarını ve MCP sunucularını yüklemez. Dolayısıyla proje kendi Claude yapılandırmasını içerebilir:

- `.claude/settings.json` ve `.claude/settings.local.json` dosyalarına kancalar, izinler ve durum satırı dahil izin verilir. Kimlik bilgilerini veya ücretlendirmeyi seçen anahtarlar engel olmaya devam eder (`env`, `apiKeyHelper`, `apiKey`, `primaryApiKey`, `awsAuthRefresh`, `awsCredentialExport`, `gcpAuthRefresh`, `otelHeadersHelper`, `forceLoginGatewayUrl`, `allowedProviders`, `modelOverrides` veya abonelik dışı bir `forceLoginMethod`). Keşif denetimleri projede bu seçenekler verilmeden çalışır. Okunamayan ayar dosyası da engel oluşturur.
- `.claude/hooks/`, `.claude/launch.json`, `.claude/CLAUDE.md` ve proje içindeki `.mcp.json` kabul edilir. İçerikleri yüklenmez.
- `.claude/skills/`, `.claude/commands/` ve `.claude/rules/` talimat metni olarak kabul edilir. Her `SKILL.md`, komut ve kural dosyasının ön bilgisinde yalnızca `name`, `description`, `when_to_use`, `argument-hint`, `disable-model-invocation`, `user-invocable`, `version`, `license`, `metadata`, `paths` ve `compatibility` anahtarları kullanılabilir. Kabuk enjeksiyonu (`` !`command` `` veya ```` ```! ```` bloğu) içermemelidir. `allowed-tools`, `model` veya `hooks` gibi anahtarlar engel oluşturur. Komutlar ve kurallar `.md` dosyaları olmalıdır.
- `.claude` altındaki diğer her şey engel oluşturur. Örneğin `agents/`, `output-styles/`, bir sembolik bağlantı veya tanınmayan bir dosya.

Claude’un kullanıcı düzeyindeki ayarları, `~/.claude.json` ve yönetilen ayarlar için mevcut denetimler sürer.

Codex, proje ve üst dizinlerdeki `.codex` dizinlerini denetler. Antigravity yukarıda açıklandığı gibi `.agent`, `.agents`, `.gemini`, `.agy`, `.antigravity` ve `.mcp.json` yollarını denetler.

CLI ve MCP durum çıktılarında `idempotency_key` ve `requires_original_prompt` bulunur. Sürdürme komutu, inceleme bekleyen istemleri JSON’daki `requires_original_prompt` dizisinde listeler. İnceleme gerekiyorsa 2 koduyla çıkar. İlgili kayıtlı ölçümler beş dakikadan fazla ileride görünüyorsa durum ve kota komutları `clock_skew_suspected` bildirir. Saklama sırasında istem değiştiyse otomatik sürdürme ve aynı anahtarla yeniden gönderme engelli kalır. Elle kurtarmadan önce denemeleri, etkileri ve tamamlanmış çalışan görevlerini inceleyin.

Kurulu kaynak ile geliştirme çalışma dizinini ayrı tutun. Onaylı teslimatları geliştirme dizininde uygulayın ve yazma yetkili yöneticileri orada çalıştırın.

## 9. Telegram botu (isteğe bağlı)

İsteğe bağlı botla telefonunuzdan salt okunur işleri ve yazma işlerini yönetebilirsiniz.

1. Telegram’da @BotFather ile `/newbot` kullanarak bu iş için ayrı bir bot oluşturun.
2. Panelde **Ayarlar → Telegram** bölümünü açın. Belirteci özel alana girip doğrulayın. Sohbette paylaşmayın.
3. QR kodu tarayın veya eşleştirme bağlantısını Telegram’da açın. Ardından panelde gösterilen hesabı onaylayın. Gerekirse hizmet denetimlerinden botu başlatın.
4. Başka bir üyeye özel sohbette izin vermek için panelin aynı bölümünde yeni bir eşleştirme başlatın ve üyeyi onaylayın. Mini App’e yalnızca bot sahibi erişebilir.

Terminalden etkileşimli bot sahibi kurulumu için `oksoko bot setup`, botu başlatmak için `oksoko bot run` kullanın. Yapılandırmayı ve son işlerin durumunu `oksoko --json bot status` ile kontrol edin. `oksoko bot status` varsa süreç kimliğini (PID) gösterir. Durum çıktısı belirteci içermez. İzin verilen Telegram kullanıcı kimliklerini `oksoko bot member list` ile listeleyin. Birini kaldırmak için `oksoko bot member remove ID` kullanın.

“oksoko'da README'yi incele” gibi gündelik cümleler yazın. Bot projeyi adından, klasöründen veya `telegram.json` içindeki takma adından (`"aliases": {"Project A": "/path/to/project-a"}`) tanır. Yaygın hâl ve iyelik eklerini kesme işaretiyle veya bitişik yazabilirsiniz. Bot eşleşen en uzun adı seçer. Örneğin `telegram` da kayıtlıysa `telegram-deneme` yazdığınızda bot `telegram-deneme` projesini seçer. En uzun ad birden fazla projeyle eşleşirse hangi projeyi istediğinizi sorar.

Salt okunur bir `oksoko run` başlatmak için [Başlat · sadece oku] düğmesini kullanın. Sonuçlarda gizli bilgiler maskelenir, boyut sınırı uygulanır ve yerel yollar kısaltılır. “durum” işleri listeler. “#3 dur” veya [Durdur] bir işi durdurur. Aynı projenin işleri sıraya alınır. Aynı anda en fazla iki iş çalışır.

Bir işi sürdürmek için sonuç iletisini Telegram’ın yanıtlama özelliğiyle yanıtlayın. Bot aynı proje için bir kart gösterir. Yeni işin istemi bu yazışmadaki önceki istekleri ve yanıtları da içerir (en fazla dört, boyutları sınırlı). Böylece herhangi bir ajan devam edebilir. Yanıtlama kullanmadan gönderdiğiniz iletide proje adı yoksa proje seçici son altı saat içinde en son yanıtlanan işi [↩️ #N işinin devamı] olarak da önerir. Uzun yanıtlar en fazla dört iletiye bölünür.

İsteği açıklayan bir altyazıyla fotoğraf veya belge de gönderebilirsiniz. Altyazısız fotoğraf ve belgeler kuyruğa alınmaz. Sesli ileti, ses dosyası, video, animasyon ve çıkartma desteklenmez. Onay kartında `📎 <filename>` görünür. Bot eki ancak başlatma düğmesine dokunduğunuzda indirir. Boyutu belirtilmeyen veya Bot API’nin 20 MB sınırını aşan dosyaları reddeder. Eki proje çalışma dizininin dışında, `<state>/telegram/inbox/<job_id>/` altında özel olarak saklar ve salt okunur yolunu işe verir. Ek ve üst verileri kalıcı olarak kaydedildiğinde iş başlatılabilir. Gelen kutusu dizinleri iş bittikten 24 saat sonra kaldırılır. Başlangıçta eski veya tanınmayan dizinler de temizlenir.

Son yanıt, projenin çalışma dizininden en fazla dört dosya sunabilir. Dosyayı Telegram belgesi olarak göndermek için [📎 filename] düğmesine dokunun. Bot mutlak yolları, yerel `file://` bağlantılarını ve ters tırnak içindeki projeye göreli yolları tanır. Yalnızca boş olmayan, en fazla 50 MB boyutundaki normal dosyalar uygundur. Git üst verileri, hassas yollar, bilinen özel anahtar içerikleri, sabit bağlantılı dosyalar ve proje dışına çıkan bağlantılar hariç tutulur. Düğme projeye göreli yolu gösterir ve oluşturulduğu andaki dosya içeriğini onaylar. Bot yüklemeden önce kayıtlı dizini, yolu ve dosyanın özet değerini yeniden denetler. Dosya değişirse yeni düğme isteyin.

İş kota nedeniyle durakladığında [Başka hesapla yeni iş seçenekleri] aynı sağlayıcıdan güncel, kullanılabilir kotası olan izinli bir profil arar. Antigravity için aday profilin eşleştiği model grubunun kota havuzu kullanılır. Onay ekranı başlangıç profilini ve rolünü, tamamlanmış çalışan görevlerini ve saklanan işi gösterir. Diğer rollere olağan yönlendirme uygulanır. Yapılandırılmış başka ajana geçiş, çalıştırma sırasında başka profil veya sağlayıcı seçebilir. Aynı profilde yerel CLI oturumu değişirse iş farklı bir hesapla çalışabilir. Onaylarsanız yeni iş isteği baştan yürütür, önceki sohbet bağlamını ve saklanan eki devralır. Özgün iş ve çıktıları duraklatılmış olarak kalır. [Reset'i bekle] seçeneği kotanın yenilenmesini beklemeyi sürdürür.

Yalıtılmış bir çalışan ve salt okunur yöneticiyle TEAM yazma işi başlatmak için [Başlat · değişiklik] düğmesini kullanın. Yönetici, doğrulanmış teslimata göre hangi dosyalarda neyin değiştiğini özetler. Bot önce bu özeti, ardından onay kartını gönderir. Çalışan ajan dosya değiştirmeden bitirirse bot inceleme nedenini belirtir ve istediğiniz değişikliği daha açık tarif ederek görevi yeniden göndermenizi önerir. İş sürekli çalışacak bir sunucu başlatamaz. Kod değişikliklerini isteyin ve uyguladıktan sonra uygulamayı kendiniz açın. Doğrulanmış teslimat hazır olduğunda önizlemek için [Değişikliği göster], onaylı paketi uygulamak için [Uygula], reddetmek için [Reddet] düğmesini kullanın.

Bir dosya işin taban commit’inden sonra değiştiyse bot çakışan dosyanın adını belirtir ve onay kartını kapatır. Önceki iş değişiklik yapmış olabileceği için yeniden çalıştırma düğmesi ikinci bir onay ister. Ardından özgün isteği aynı proje ve kapsamla, güncel çalışma dizinini kullanarak kuyruğa alır. Sonucu belirsiz işlerde bu düğme yoktur; önce işi inceleyin. Her yeni teslimat ayrı onay gerektirir. Başarısız uygulama komutları gizli bilgiler maskelenerek `<state>/telegram/bot.log` dosyasına tanı bilgileriyle kaydedilir.

Bot yalnızca izin listesindeki üyelere özel sohbetlerde yanıt verir. İletilmiş mesajları yok sayar, gizli bilgiye benzeyen istekleri reddeder ve 24 saat sonra geçerliliğini yitiren tek kullanımlık düğmeler kullanır. Telegram sohbetleri uçtan uca şifrelenmez. Gizli bilgi göndermeyin.

### İsteğe bağlı Telegram Mini App paneli (“İşlerim”)

Telefona uygun salt okunur panelde çalışan ve bekleyen işleri, proje kuyruklarını, yakın zamanda biten işleri ve sağlayıcı/profil kotalarını görmek için:

1. Portu (1–65535) ayarlamak için `oksoko bot miniapp port 8766` çalıştırın. Ayarı temizlemek için `oksoko bot miniapp port off` kullanın. Bu komutlar `miniapp_port` ve `miniapp_url` değerlerini `<config>/telegram.json` dosyasına kaydeder (izin `0600`). Port ayarlandığında `oksoko bot run`, arka plandaki bir hizmet iş parçacığında yalnızca `127.0.0.1:<port>` adresini dinleyen yerel bir HTTP sunucusu başlatır.
2. Geri döngü portunu yalnızca özel Tailscale ağınızdan erişilebilecek şekilde açın:
   ```bash
   tailscale serve --bg --https=443 http://127.0.0.1:<port>
   ```
3. Elde ettiğiniz HTTPS URL’siyle `oksoko bot miniapp url https://node.example.ts.net` komutunu çalıştırın ve `oksoko bot run` işlemini yeniden başlatın. Ayarı temizlemek için `oksoko bot miniapp url off` kullanın.

`"miniapp_url"` ayarlandığında bot karşılama (`/start`, `/help`, `yardım`) ve durum (`durum`) yanıtlarına **[İşlerim]** düğmesi ekler. Panel görünürken 10 saniyede bir yenilenir. İşlerle ilgili tüm işlemler sohbette yapılır. Kimliği doğrulanmış bir panel isteği en sık 180 saniyede bir arka planda kota yenilemesi başlatabilir. Bu yenileme sağlayıcıların kendi CLI’larını sorgulayabilir ve yeni ölçümleri saklayabilir. Her `/api/state` isteğinde geçerli Telegram WebApp `initData` gerekir. HMAC-SHA256 imzası bot belirteciyle doğrulanır, `auth_date` son 24 saat içinde olmalı ve `user.id` izin listesindeki bot sahibiyle eşleşmelidir. Çerez kullanılmaz. Beklenmeyen `Host` başlıkları ve `GET` dışındaki yöntemler reddedilir. `initData` ve bot belirteci hiçbir zaman günlüğe yazılmaz.

## 10. Yerel ACP köprüsü

Yerel bir Agent Client Protocol (ACP) istemcisini, kayıtlı ve mevcut tek bir proje için aşağıdaki stdio komutunu başlatacak şekilde yapılandırın.

```bash
oksoko acp-serve --project /absolute/path/to/project --read-only
```

Hem varsayılan kip hem de `--read-only`, çalışan ajanın projeye erişimini okumayla sınırlar. İstem gönderme ve iptal işlemleri iş durumunu mevcut Oksoko veritabanına kaydeder. Köprü operatöre ait bir denetim bağlamı gerektirir ve yönetilen çalışanları reddeder. Bağımsız iş gözetmeni şimdilik Linux veya macOS gerektirir. İzin listesinde bir profili sabitlemek için `--worker PROFILE` kullanın. Profil sabitlenmezse istemin gönderilebilmesi için otomatik seçime uygun, etkin ve izin listesinde yer alan tam olarak bir profil olmalıdır. Olağan kota, ücretlendirme, kullanım hakkı ve çalışan kabul denetimleri uygulanır.

Köprü UTF-8 kodlu JSON-RPC 2.0 iletilerini her satıra bir ileti gelecek şekilde gönderip alır.

1. `protocolVersion: 1` ile `initialize` gönderin. Ardından `cwd` değerini bağlı proje dizininin mutlak yoluna ayarlayıp `mcpServers: []` ile `session/new` gönderin. `initialize` yanıtında, önbellekteki sürüm üst verileri `_meta.oksokoUpdate` içinde bulunur. İşi başlatan etkileşimli ajan bu bilgiyi istemi iletmeden önce kullanabilir. Gözetimsiz istemciler etkileşim olmadan devam eder.
2. Dönen `sessionId` ve `{"type":"text","text":"Summarize the README"}` gibi metin blokları içeren bir `prompt` dizisiyle `session/prompt` gönderin. Her istem bağımsız bir iştir. Son metin istem yanıtından önce bir `session/update` iletisinde gelir. İstem yanıtı `stopReason` ile `_meta.receipt` içinde iş makbuzunu içerir.
3. İstem çalışırken veya yanıt döndükten sonra son makbuzu okumak için `sessionId` ile Oksoko uzantısı `session/status` kullanın. Size ait belirli bir makbuzu bulmak için `jobId` ekleyin. Makbuz iş durumunu ve varsa yönetilen görevin kimliğini, izin verilen başlatma sayısını ve sonucu içerir.
4. Geçerli işi iptal etmek için `sessionId` içeren bir `session/cancel` bildirimi gönderin. Size ait belirli bir işi iptal etmek için `jobId` ekleyin. Son durumu `session/status` ile doğrulayın. Oksoko iptali tamamladığında iptal edilen istem `stopReason: "cancelled"` ile döner.

Varsayılan olarak sahiplik tek ACP oturumu boyunca geçerlidir. Bu oturumda aynı JSON-RPC istek kimliğini yeniden kullanın veya istemde sabit bir `_meta.idempotencyKey` verin. Aynı kimliği farklı metinle kullanmak reddedilir. Yeniden bağlanmak için sunucunun iki başlatılışında da `--owner-key-file /absolute/path/outside/the/project` verin. Sahibine ait özel bir dosyada rastgele 32 baytlık bir anahtarı 64 küçük harfli onaltılık karakter olarak saklayın. Yeni bir ACP oturumu oluşturun ve durum sorgulama veya iptal için önceki `jobId` değerini geçin. İstemi oturumlar arasında tekrar göndermek için aynı açık yinelenmezlik anahtarını, profili ve metni kullanın. Yerel gözetmen, onaylanmış bir işi ACP bağlantısı kapandıktan sonra da bitirebilir.

## Linux’ta OpenCode 2.5.1 işçileri

Oksoko modelleri listelemeden önce CLI’ın tam sürümünü ve çalıştırma seçeneklerini denetler. OpenCode 1.19.6, `run --pure` kullanır. 2.5.1 için sistemin Bubblewrap paketini kurun ve ayrıcalıksız kullanıcı ad alanlarını etkinleştirin. CLI özel bir sunucuyu desteklemeli ve ana makine yerel dinleme soketlerine izin vermelidir. Yalıtımı doğrulanmamış diğer sürümler, desteklenmeyen sistemler ve başarısız katalog denetimleri iş gönderimini engeller.

Her 2.5.1 katalog sorgusu ve işçi, Bubblewrap içinde kendi `--standalone` sunucusunu başlatır. Sunucu geçici bir ev dizini ve sistemin çalışma zamanı dosyalarını görür. Hesap ve proje yapılandırmaları devralınmaz. Yalıtılmış çalışma kopyasını (worktree) yalnızca işçi `/work` altında görür. Çalışma kopyası yoksa burada görev dizini görünür. Alt dizinlere ait görevler ilgili alt dizinde başlar. Salt okunur görevler plan ajanını kullanır ve dizin salt okunur bağlanır. Yazma için yalıtılmış bir çalışma kopyası gerekir. İşçi, geri döngü dahil ana makinenin ağını paylaşır. Yerel hizmetlerde kimlik doğrulamayı zorunlu tutun. Güvenilmeyen görevler için ayrı bir makine veya giden ağ trafiği denetlenen bir sanal makine kullanın. Yalnızca kullanıcının ev dizinine kurulan araçlar ve görev dizini dışındaki Git üst verileri erişilemez.

Yalnızca listelenen `opencode/*-free` modelleri kullanılabilir. Katalog denetiminin başarılı olması kalan kotayı göstermez. Sağlayıcı sınırı görevi yine durdurabilir.

### İsteğe bağlı karşılaştırma ve yerel denemeler

- `oksoko arena "İki öneri ver" --candidate PROFIL_A --baseline PROFIL_B --require "örnek" --confirm --json` her seçeneği bir kez çalıştırır. Aynı metin koşullarını anonim yanıtlara uygular. Doğruluğu ayrıca inceleyin.
- `oksoko warm-codex "Üç risk yaz" "Riskleri sırala" --profile PROFIL --idempotency-key inceleme-01 --confirm --json` desteklenen yapılandırmada iki salt okunur isteği tek oturumda çalıştırır. Platform engellemesiz boru işlemlerini desteklemiyorsa `warm-codex` sağlayıcıyı sorgulamadan ve tur makbuzu oluşturmadan durur. Hesap değişirse veya oturumun süresi dolarsa durur. Belirsiz teslimi yeni anahtarla tekrarlamadan önce kaydı inceleyin.
- `oksoko spend simulate "abc" --task demo --idempotency-key demo-01 --unit-price 0.01 --task-cap 0.03 --day-cap 0.05 --project-cap 1 --json` çevrimdışı maliyet denemesidir. Varsayılan sınırlar sıfırdır. Abonelik kotasını paraya çevirmez.
