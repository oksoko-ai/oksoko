# Oksoko’nun yerleşik bağdaştırıcıları ve yetenek tablosu

> Bu sayfa [İngilizce aslının](../../../docs/ADAPTERS.md) çevirisidir. Fark olursa İngilizcesi geçerlidir.

Oksoko tüm yapay zekâ ajanlarıyla sürümlü, evrensel `AgentAdapter` SDK’sı (`contract_version = "1.0"`) üzerinden iletişim kurar. Yeni veya üçüncü taraf bağdaştırıcılar geliştirmek için [ADAPTER_SDK.md](ADAPTER_SDK.md) belgesine bakın.

## Yönetilen yerleşik bağdaştırıcıların kapsamı

Claude Code, OpenAI Codex ve Antigravity, kabul politikası izin verdiğinde yönetilen çalıştırmayı destekler. FakeAdapter çevrimdışı test bağdaştırıcısıdır.

`oksoko auth signin start` komutu eşleştirilmiş panele yönlendirir. Desteklenen bir hesap için **Ajanlar & Kota** bölümünü açın, hesabı seçin ve **Tek Tıkla Oturum Aç ↗** düğmesine basın.

| Yetenek | Claude Code (`claude`) | OpenAI Codex (`codex`) | Antigravity (`agy`) | Fake (`fake`) |
|---|---|---|---|---|
| `headless_exec` | `supported` (`-p`) | `supported` (`exec`) | `supported` (`-p=`) | `supported` |
| `interactive_exec` | `supported` | `supported` | `unsupported` | `unsupported` |
| `streaming` | `supported` | `supported` | `unsupported` | `supported` |
| `structured_json` | `supported` (`--output-format json`) | `supported` (`--json`) | `supported` (`--output-format json`) | `supported` |
| `session_resume` | `supported` (`--resume`) | `supported` (`exec resume`) | `unsupported` | `supported` |
| `readonly_sandbox` | `partial` (`--permission-mode plan`) | `supported` (`-s read-only`) | `partial` (yalıtılmış çalışma kopyasında plan kipi, yalnızca `os_readonly_sandbox` açıkken iş verilir) | `supported` |
| `workspace_isolation` | `partial` | `supported` | `supported` | `supported` |
| `mcp_client` | `supported` | `supported` | `partial` (salt okunur MCP önizlemesi) | `unsupported` |
| `acp_support` | `unsupported` | `unsupported` | `unsupported` | `unsupported` |
| `lifecycle_hooks` | `supported` | `unsupported` | `unsupported` | `unsupported` |
| `quota_telemetry` | `partial` (isteğe bağlı durum satırı) | `partial` (`codex app-server`) | `supported` (`/usage`) | `supported` (benzetim) |
| `reset_time_reporting` | `partial` (isteğe bağlı durum satırı) | `partial` (`codex app-server`) | `supported` | `supported` (benzetim) |
| `file_editing` | `supported` | `supported` | `supported` | `supported` |
| `tool_execution` | `supported` | `supported` | `unsupported` | `supported` |
| `director_capable` | `supported` | `supported` | `supported` (yönetilen çalıştırmalar) | `supported` |
| `worker_capable` | `supported` | `supported` | `supported` | `supported` |
| Ücretlendirme açısından kabul | `claude auth status` (doğrudan sağlayıcıdan abonelik veya hesaba özel ücret onayı gerekir. Console/Bedrock/Vertex/Foundry engellenir.) | `codex login status` (ChatGPT aboneliği gerekir. API anahtarı ve Console engellenir.) | Arayüzsüz kullanım ve kredi denetimlerinde “emin değilse engelle” (fail-closed) ilkesi uygulanır. Gerektiğinde profile özel ücret onayı alınır. | Çevrimdışı test düzeneği |

Tablo, yönetilen bağdaştırıcıların yetenek işaretlerini gösterir. Linux’taki External Director pilotunda Antigravity’nin kendi istemcisi, Oksoko MCP sunucusu üzerinden salt okunur işler göndermek ve iptal etmek için ACP kullandı. Antigravity’nin etkileşimli çalışma alanındaki MCP yapılandırmasından keşif henüz doğrulanmadı. [Pilot bulguları](design/EXTERNAL_DIRECTOR.md#antigravity-istemci-kontrolü)

Yönetilen Antigravity için izin listesinde bir profil, yalıtılmış bir Git çalışma kopyası (worktree) ve kullanım ile krediyi “emin değilse engelle” ilkesine göre denetlemek gerekir. Sürdürme sırasında Oksoko kontrol noktasından yeni bir sağlayıcı turu başlatılır. [Sağlayıcının kullanımı](USAGE.md#antigravity)

Desteklenmeyen yetenekler çekirdeği çökertmez. Bu sınırlar yönlendirmede uygulanır ve `oksoko agents capabilities <name>` ile `oksoko adapters validate` çıktılarında gösterilir.

Codex, denemeyi sonlandıran yapılandırılmış hata iletisi boş değilse onu temel alır. Standart hata akışındaki açık politika ret kodları başka ajana geçişi durdurabilir. Yapılandırılmış hata nedeni boşsa kota, kimlik doğrulama ve ağ hataları standart hata akışından belirlenir.

Claude Code varsayılan olarak `--output-format json` kullanır. `Source files:` bildirimi olan konsül incelemesi, okuma makbuzlarını toplamak için `--output-format stream-json --verbose` kullanır. Akış pilotu açık değilse bu akıştan kota gözlemi kaydetmez. `OKSOKO_CLAUDE_STREAM_JSON_PILOT=1` ayarı yönetilen çalıştırmaları `--output-format stream-json --verbose` kipine geçirir; sınırlı bir gözlemci terminal sonucu çıkarır ve pasif `rate_limit_event` gözlemlerini eşleşen profil için aynı özel durum satırı ölçümüne yazar. OAuth veya Keychain verisini okumaz, kullanım uçlarına çağrı yapmaz ve yalnızca sıfırlama içeren olaylarda tüketim uydurmaz. Tur içi kota uyarıları bilgilendirme amaçlıdır; sert eşik aşımı `stopped: false` ile kaydedilir ve etkin sağlayıcı turunu sonlandırmaz.

### Kurulu CLI paketleri

Codex, Claude Code ve Antigravity için Oksoko, CLI programının çevresindeki dosyalara bakar ve süreç başlamadan önce biri değişirse veya başlatıcı artık başka bir paketi seçecekse başlatmayı durdurur. Her sağlayıcı CLI’ı için `oksoko agents inspect AD --json` kurulumu `installation` altında anlatır:

| Alan | Anlamı |
| --- | --- |
| `layout` | `single_file`, `npm_package`, `codex_package`, `codex_npm_package` veya `unrecognized_package`. Tanınmayan paket yine çalışabilir. Bildirimi bozuk veya kayıpsa ya da başka bir giriş noktası gösteriyorsa bilinen düzenin yardımcıları gerekir. Başka bir düzenin sağlam bildirimi ek koşul getirmez. |
| `evidence` | `none`: bu profil kaydedildiğinden beri doğrulanmış çalıştırma yok. `current`: bu kurulum bir çalıştırmayı tamamladı. `updated`: o zamandan beri sürüm değişti. `changed_same_version`: sürüm aynı, bir dosya değişti. `version_unknown`: bir dosya değişti ve sürüm okunamadı. Her kurulumun kendi kaydı vardır. Kaydı olmayan kurulum, en son kaydedilen kurulumla karşılaştırılır. Node mimarisi bilinmiyorsa (örneğin bir sürüm yöneticisi kullanılıyorsa) ve kurulu birden çok Codex platform paketinden biri çalışamıyorsa Codex başlar ama kanıt bırakmaz. Codex veya npm paketinin bildirimi geçerli değilse, Codex paketi Oksoko'nun bilmediği bir düzen sürümü taşıyorsa ya da bu Node'un gerek duymadığı bir platform paketi veya başlatıcının üstündeki bir `node_modules` dizini okunamıyorsa da aynısı geçerlidir. |
| `proven` | `managed_run`, ayrıca makbuzları bildirilen her kaynakla eşleşen bir çalıştırmadan sonra `source_read_receipt`. `evidence` değeri `current` değilse boştur. |
| `verified_version`, `verified_at` | `evidence` değerinin dayandığı kaydın sürümü ve zamanı. |

Bu kanıt bilgi içindir, işi engellemez. Güncellenen CLI hemen çalışabilir ve sonraki doğrulanmış çalıştırma kanıtı yeniler. Codex’in zorunlu bir yardımcısının eksik olması farklıdır: Başlatma durur ve dosyanın adı bildirilir. Düzeltmek için o CLI’ı yeniden kurun veya güncelleyin.

## OpenCode CLI bağdaştırıcısı

Oksoko, CLI’ı PATH üzerinde veya `~/.opencode/bin` dahil kurulum dizinlerinde bulduğunda yerleşik `opencode` bağdaştırıcısını kaydeder ve keşfedilen dosyayı dizini PATH üzerinde olmasa da doğrudan çalıştırır. Kabuğunuzda başka bir sürümü kullanmaya devam etmek için `oksoko paths` komutunun gösterdiği yapılandırma dizinindeki genel `config.json` dosyasına `"opencode_binary": "/absolute/path/to/opencode"` ekleyin. Proje dışında bulunan, güvendiğiniz bir çalıştırılabilir dosya kullanın. Seçilen dosya yoksa veya çalıştırılamıyorsa Oksoko başlatmayı engeller ve PATH’e geri dönmez. Otomatik keşfi geri getirmek için alanı kaldırın veya değerini `null` yapın. Seçimi `oksoko --json agents inspect opencode` ile denetleyin.

Apple Silicon’da `opencode_binary` değerini OpenCode 2.4.6 veya 2.5.1’in yerel ARM64 çalıştırılabilir dosyasına ayarlayın. Oksoko yetenek denetimlerini, ücretsiz model kataloğu sorgusunu ve özel işçiyi Seatbelt korumalı alanında (`/usr/bin/sandbox-exec`) çalıştırır. Katalog ve işçi ayrı geçici ev dizinleri kullanır. İşçi çalışma alanını okuyabilir. Proje dosyalarına yalnızca yazma için ayrılmış yalıtılmış bir Git çalışma kopyasında yazabilir. Korumalı alan profili, projenin OpenCode ayarlarına, eklentilerine ve Git üst verilerine erişimi engeller. Betikler, Intel derlemeleri ve `--pure` seçeneği bulunmayan, doğrulanmamış diğer 2.x sürümleri desteklenmez. Bu durumlarda `run --help` çıktısında `--pure` bulunan ayrı bir sürüm seçin (1.19.6 ile doğrulandı).

Yerleşik bağdaştırıcı boş bir geçici dizinde `opencode models` çalıştırır ve yalnızca `opencode` sağlayıcısına ait, `-free` ile biten model kimliklerini kabul eder. Ortamda engellenen bir API anahtarı varsa, denetim başarısız olursa veya ücretsiz model bulunmazsa çalıştırma engellenir. Katalog her çalıştırma denemesinde bir kez, denemenin zaman sınırı içinde en fazla 30 saniye sorgulanır. Oksoko başlatmadan önce çalıştırılabilir dosya, yapılandırma ve ücretlendirme kanıtlarının keşiften bu yana değişmediğini doğrular. Kanıt değişirse başlatma reddedilir ve yeni denemede katalog yeniden keşfedilir.

Yerleşik katalog sıfır aşım ücretli olduğundan `opencode` erişimine izin veren projeler onu yönetilen sağlayıcılarla birlikte yönetici, çalışan ajan veya konsül üyesi olarak otomatik yönlendirebilir. Paneldeki **Ajanlar** kartı güncel ücretsiz listeyi keşfeder, kayıtlı sabitlemenin hâlâ kullanılabilir olup olmadığını gösterir ve operatörün listelenen tek bir ücretsiz modeli sabitlemesine veya otomatik seçime dönmesine izin verir (`opencode_model` genel yapılandırma alanı). Otomatik seçim, güncel ücretsiz modelleri görev türü ve role göre doğrulanmış başarı geçmişiyle sıralar (özel durum dizinindeki `opencode-model-history.json`, en fazla 512 bilgilendirme kaydı). Başarılı model kaydı olanlar geçiş oranı ve başarı sayısına göre önce gelir; ardından hiç denenmeyenler ve yalnızca başarısız olanlar sıralanır. Kalan eşitlikler model kimliğine göre çözülür. Kaydedilen sabitleme o anda listelenen ücretsiz bir model olmalıdır. Sabitlenen model sonradan listeden çıkarsa otomatik seçim başka bir doğrulanmış ücretsiz modeli kullanır; sabitleme yapılandırmada korunur.

Otomatik seçim etkinken herhangi bir araç kullanımı veya asistan metni üretilmeden önce gelen erken ve yapılandırılmış bir model bulunamadı, kota, kimlik doğrulama ya da ücretli erişim hatası, doğrulanmış başka bir ücretsiz modelle sınırlı bir yeniden denemeyi tetikleyebilir. Oksoko hiçbir zaman ücretli modele geçmez, açıkça istenen modeli yeniden denemez ve iş başladıktan sonra tekrar denemez. Model denemeleri role ve görev türüne göre geçmişe kaydedilir.

Sohbet ve salt okunur çalıştırmalarda `--agent plan` kullanılır. Yazma işlemleri Oksoko’nun yönettiği yalıtılmış çalışma kopyasında yürütülür. Doğrulanmış 2.x sürümleri işletim sisteminin korumalı alanında `--standalone` kullanır. Eski sürüm yolu `--pure` kullanır. Her iki kip de JSON olay akışını işler, başarıyla tamamlanan bir asistan adımı gerektirir ve son asistan iletisinin tüm metin parçalarını gizli bilgileri maskeleyerek döndürür. Paragraf araları gibi yalnızca boşluk karakterlerinden oluşan parçalar da korunur. Başarılı bir son iletide en az bir boşluk dışı karakter bulunmalıdır. Sonlandırma olayı olmayan akışlar eksik kabul edilerek reddedilir. Bağdaştırıcıyı kullanan güvenilir bir uygulama `access_probe` üzerinden oturuma özgü ücretlendirme kanıtı sunabilir. Bu tür uygulamalarda profil açıkça seçilmelidir ve bu işlev kullanıldığında yazma için listelenmiş ücretsiz bir model gerekir. `-free` soneki olmayan modeller yalnızca mevcut doğrulanmış abonelik ücretlendirme koşulları karşılanırsa kabul edilir.

Tamamlanmış bir asistan sonucunu kota hatası izlerse OpenCode bir sonuç üretildiğini bildirir. Başarısız denemenin yanıt metni ve oturum kimliği paylaşılmaz.

## Grok Build pilotu

Oksoko çalıştırılabilir dosyayı bulduğunda `grok` kaydını oluşturur. Yerleşik denetim sürümü ve tek bir hesaba ait yerel oturum açma kanıtlarını inceler. Hesap eşleştirilebiliyorsa aboneliğin kullanıldığını ve aşım ücretlerinin kapalı olduğunu **Ajanlar & Kota** bölümünde veya `oksoko agents billing-ack grok --confirm` ile onaylayın. Yerel denetim tek başına ücretlendirmeyi doğrulayamaz. Hesap eşleştirilemezse, ücretli erişim saptanırsa veya API anahtarı ayarları bulunursa Oksoko yönetilen çalıştırmayı reddeder. Grok’u açıkça seçin.

Salt okunur çalıştırmalar Grok’un salt okunur korumalı alanını (sandbox) ister ve araçları dosya okuma, arama ve listelemeyle sınırlar. Oksoko, Grok’ta `chat_only` çalıştırmasını reddeder. Grok CLI her oturumda kullanıcının genel kurallarını yükler. Oksoko’nun oturumu koruyarak bunu kapatabileceği doğrulanmış bir yol yoktur. Sohbet için başka bir ajan seçin. [Grok Build korumalı alan kılavuzu](https://github.com/xai-org/grok-build/blob/main/crates/codegen/xai-grok-pager/docs/user-guide/18-sandbox.md)

## Gemini CLI ve Qwen Code

Oksoko çalıştırılabilir dosyaları PATH üzerinde veya platformun kurulum dizinlerinde bulduğunda `gemini` ve `qwen` kayıtlarını oluşturur. Kullanacağınız bağdaştırıcıyı açıkça seçin. Yerleşik keşif, desteklenen yerel OAuth oturum açma kipini, yenilenebilir oturumun üst verilerini ve ücretlendirme güvencelerini denetler. Yenileme belirteci varsa sağlayıcının CLI’ı süresi dolmuş erişim belirtecini yenileyebilir. Çalışma alanının kimlik doğrulama ayarlarını geçersiz kılması veya ortamda API anahtarı ya da bulut kimlik bilgileri bulunması yönetilen çalıştırmayı engeller. Güvenilir bir uygulama iki bağdaştırıcıya da `access_probe(binary, working_dir, env)` verebilir. İşlev, kimlik doğrulamayı etkileyen çalışma alanı ayarlarını da dikkate alarak kullanılan yerel hesabı doğrulamalıdır. `authenticated=True`, `billing_mode="free"` veya `"subscription"` ve `overage_enabled=False` içeren bir `AccountCLIAccess` döndürmelidir. Yerel tanı komutlarını tarafsız bir dizinde süre sınırıyla çalıştırmalıdır. Oksoko kanıtları başlatmadan önce yeniden denetler. Ortamdaki API anahtarları, ücretli hizmete geçiş veya doğrulanmamış erişim çalıştırmayı engeller. Kota bilinmiyor olarak kalır.

Sohbet ve salt okunur isteklerde ilgili CLI’ın plan kipi kullanılır. Çalışma alanına yazmak için Oksoko’nun yönettiği yalıtılmış bir çalışma kopyası gerekir. Gemini’nin `auto_edit` veya Qwen’in `auto-edit` onay kipi kullanılır. Bu denetimler araçlara CLI düzeyinde uygulanır. İki bağdaştırıcı da boyutu sınırlı JSON çıktısını ayrıştırır, göstermeden önce gizli bilgileri maskeler. [Gemini CLI arayüzsüz kip](https://geminicli.com/docs/cli/headless/) · [Gemini CLI onay kipleri](https://geminicli.com/docs/cli/cli-reference/) · [Qwen Code arayüzsüz kip](https://qwenlm.github.io/qwen-code-docs/en/users/features/headless/) · [Qwen Code onay kipleri](https://qwenlm.github.io/qwen-code-docs/en/users/features/approval-mode/)

## OpenRouter

`OPENROUTER_API_KEY` varsa Oksoko `openrouter` kaydını oluşturur. Yalnızca metin içeren sohbet veya salt okunur çalışan ajan istekleri için açıkça seçin. Her ücretsiz istekte adı `:free` ile biten tek bir model sabitlenir, fiyat sınırları sıfıra ayarlanır ve yedek modele geçiş kapatılır. Bağdaştırıcı istekleri doğrulanmış TLS ve sınırlı girdi/çıktı ile doğrudan `https://openrouter.ai/api/v1` adresine gönderir. Model uyuşmazlığında veya beklenmeyen ücretli kullanımda bağdaştırıcı beklemeye alınır. Kota bilinmiyor olarak kalır. Entegrasyonu yapan uygulama, yanıt için bir bağlam yöneticisi döndüren `transport(request, timeout=..., authorize_launch=...)` veya `OpenRouterAccess` döndüren `access_probe(model)` sağlayabilir. Ücretsiz erişim denetimi kimliğin doğrulandığını, kullanımın ücretsiz olduğunu ve aşım ücretlerinin kapalı olduğunu teyit etmelidir. [Ücretsiz modeller](https://openrouter.ai/collections/free-models/) · [Sağlayıcı yönlendirmesi](https://openrouter.ai/docs/guides/routing/provider-selection) · [Tamamlama yanıtları](https://learn.openrouter.ai/courses/first-request/read-the-response)

SDK’yı doğrudan çağıranlar `OpenRouterAdapter(allow_paid_api=True, budget_cap_usd=...)` oluşturup kullanıma göre ücretlendirilen bir modeli açıkça seçebilir. Her ücretli tamamlamadan önce bağdaştırıcı aynı API anahtarının kalan bakiyesinin pozitif olduğunu, sağlayıcı harcama sınırının belirlenen tavanı aşmadığını ve sıfırlanmadığını, BYOK harcamasının da bu sınıra dahil edildiğini denetler. Bildirilen bakiyeye göre girdi ve çıktı token fiyatlarına üst sınır koyar. Token’lara bölme ve istek biçimlendirmesi için pay bırakır. Anahtar sınıra ulaştığında OpenRouter daha önce başlamış istekleri tamamlayabilir. Bu yüzden eşzamanlı çağrılar, üst sağlayıcılara ait BYOK entegrasyonları veya ücretlendirmeyi değiştiren hazır ayarlar içermeyen ayrı bir anahtar kullanın. Oksoko’nun yönettiği işlerde aşım ücreti yasağı sürer. [API anahtarı harcama sınırları](https://learn.openrouter.ai/courses/first-request/create-an-api-key) · [Geçerli anahtar API’si](https://openrouter.ai/docs/api/api-reference/api-keys/get-current-key) · [BYOK ücretlendirmesi](https://openrouter.ai/docs/guides/overview/auth/byok)

## Aider

Oksoko çalıştırılabilir dosyayı bulduğunda `aider` kaydını oluşturur. Yerleşik keşif boş bir dizinde sınırlı bir sürüm denetimi yapar. Arka uç erişimi doğrulanmamış kalır. Açıkça iş göndermek için güvenilir bir uygulama, kullanılacak modeli tam olarak `AiderAdapter(model=..., access_probe=...)` çağrısına verir. Denetim işlevi `(binary, working_dir, env)` alır. Aşım ücretleri kapalıyken kimliği doğrulanmış yerel veya ücretsiz erişimi teyit eden bir `AccountCLIAccess` döndürür. Aider ana, zayıf ve düzenleyici modellerini sabitler ve başlatırken erişimi yeniden denetler. Örtük Aider yapılandırması ve kimlik bilgisi dosyaları başlatmayı engeller. Uygulamalar `credential_env_keys` ile belirli kimlik bilgisi ortam değişkenlerine izin verebilir. Doğrudan SDK çağrılarında ücretli arka uç kullanmak için ayrıca `allow_paid_api=True` ve ücretli erişimi doğrulayan bir denetim gerekir. Yönetilen işlerde Oksoko’nun aşım ücreti yasağı geçerlidir. [Aider seçenekleri](https://aider.chat/docs/config/options) · [Ollama ile yerel Aider modelleri](https://aider.chat/docs/llms/ollama.html)

Salt okunur istekler ve sohbet istekleri `--dry-run --chat-mode ask` kullanır. Yazma istekleri Oksoko’nun yönettiği yalıtılmış çalışma kopyasında `--yes-always` kullanır. Linux’ta yazma işleri sistemdeki Bubblewrap korumalı alanında çalışır. Makinede yazılabilen tek dizin bu çalışma kopyasıdır. Her iki kipte de otomatik commit, kabuk önerileri, otomatik kod denetimi ve test çalıştırma kapalıdır. Bağdaştırıcı düz metin çıktısını sınırlı boyutta alır ve göstermeden önce gizli bilgileri maskeler. [Aider betikleri](https://aider.chat/docs/scripting.html)

## Kimi Code CLI

Oksoko çalıştırılabilir dosyayı bulduğunda `kimi` kaydını oluşturur. Yerleşik denetim sürümü kontrol eder ve desteklenen yerel oturum dosyalarında tek bir hesap kimliği arar. Hesap eşleştirilebiliyorsa aboneliğin kullanıldığını ve aşım ücretlerinin kapalı olduğunu **Ajanlar & Kota** bölümünde veya `oksoko agents billing-ack kimi --confirm` ile onaylayın. Keşif ve başlatma sırasında hesap ayrı ayrı denetlenir. Hesap eşleştirilemezse veya ortamda API anahtarı bulunursa çalıştırma engellenir. [Kimi Code CLI](https://www.kimi.com/code/docs/en/kimi-code-cli/reference/kimi-command.html) · [Ek kullanım](https://www.kimi.com/code/docs/en/kimi-code/membership.html)

Grok veya Kimi gibi açıkça seçilmiş ve kabul edilmiş bir çalışan ajanla tek bir salt okunur tur çalıştırmak için `PROFILE` yerine izin verilen profilini yazın:

```bash
oksoko run --agent PROFILE --mode solo --scope read_only "Summarize the README"
```

Arayüzsüz Kimi araç çağrılarını otomatik onayladığı için üç kapsamda da Linux Bubblewrap kullanılır. Sohbet boş bir geçici dizinde başlar. Salt okunur kapsamda çalışma alanı salt okunur bağlanır. Yazma için ayrı bir Git çalışma kopyası gerekir. Yazılabilen tek proje dizini bu kopyadır. Kimi’nin oturum dosyaları geçici bellekte kalır. Oturum açmaya yarayan yerel hesap dosyaları salt okunur bağlanır. Kimlik bilgilerini eşleştirilmiş panelde yenileyin. Oksoko CLI’ın JSON akışından asistanın son yanıt metnini boyut sınırı içinde saklar. [Kimi Code veri konumları](https://www.kimi.com/code/docs/en/kimi-code-cli/configuration/data-locations.html)

## DeepSeek ve Gemini API

`DEEPSEEK_API_KEY` varsa Oksoko `deepseek`, `GEMINI_API_KEY` varsa `gemini-api` gösterir. Bağdaştırıcılar açıkça seçildiğinde yalnızca metin içeren sohbetleri ve salt okunur istekleri destekler. DeepSeek `https://api.deepseek.com/chat/completions` kullanır. Gemini, `https://generativelanguage.googleapis.com` adresinde `generateContent` kullanır ve anahtarı istek başlığında gönderir. İkisi de doğrulanmış TLS, doğrudan bağlantı, sınırlı girdi/çıktı ve sabitlenmiş bir model kullanır. Çalışma alanına yazma ve ücretli hizmete geçiş engellenir. [DeepSeek sohbet tamamlamaları](https://api-docs.deepseek.com/api/create-chat-completion/) · [Gemini generateContent](https://ai.google.dev/api/generate-content)

Güvenilir bir uygulama kullanılacak kimlik bilgisi, model ve metin uç noktası için `access_probe(model, api_key)` sağlar. Gemini’nin ücretsiz katmanında iş göndermek için `GeminiAPIAccess(authenticated=True, billing_mode="free", overage_enabled=False)` gerekir. Tek başına Gemini anahtarı projenin katmanını doğrulamaz. DeepSeek her zaman ücretli kullanıma açık onay ister. SDK’yı doğrudan kullananlar her iki ücretli API için `allow_paid_api=True` ve pozitif bir `budget_cap_usd` belirleyebilir. Denetim işlevi `DeepSeekAccess` veya `GeminiAPIAccess` döndürmelidir. Sonuçta `authenticated=True`, `billing_mode="paid_api"`, `overage_enabled=False`, yapılandırılmış tavanı aşmayan ve fiilen uygulanan bir `budget_cap_usd` ile bu sınır içinde pozitif `remaining_budget_usd` bulunmalıdır. Tavan devam eden isteklerin harcamasını da kapsamalı ve sınır ötesi ücretleri önlemelidir. Yalnızca tahmin, uyarı veya bakiye denetimi varsa çalıştırma engelli kalır. Oksoko isteği göndermeden önce erişimi yeniden doğrular. Yönetilen işlerde aşım ücreti yasağı sürer. [Gemini API ücretlendirmesi](https://ai.google.dev/gemini-api/docs/billing)

Entegrasyonu yapan uygulamalar çevrimdışı test için `transport(request, timeout=..., authorize_launch=...)` sağlayabilir. Taşıma işlevi yanıt için bir bağlam yöneticisi döndürür. Göndermeden önce `authorize_launch(send)` çağırmalıdır. İki bağdaştırıcı da kotayı bilinmiyor olarak bildirir.

## Genişletilmiş sağlayıcı kataloğu

`AdapterRegistry.extended_provider_catalog()` Kimi Code, DeepSeek, Qwen Code, Gemini CLI, Aider, OpenCode, OpenRouter ve Gemini API’nin ücretsiz katmanını listeler. Her kayıt resmî kurulum veya ücretlendirme belgesine bağlantı verir ve belgelenen erişim yollarını `local`, `free`, `subscription` veya `paid_api` olarak gösterir. Katman, belirtilen koşullardaki erişim yolunu tanımlar. Örneğin aynı OpenRouter anahtarı hem ücretsiz hem ücretli modellere erişebilir. Gemini API’nin ücretsiz kullanımı ise projenin ücretlendirme katmanına bağlıdır. [OpenRouter ücretsiz modelleri](https://openrouter.ai/collections/free-models/) · [Gemini API ücretlendirmesi](https://ai.google.dev/gemini-api/docs/billing)

Keşif, mutlak `PATH` girdilerindeki çalıştırılabilir dosyaların üst verilerini denetler. DeepSeek için isteğe bağlı `dsh` aracı aranır. OpenRouter ve Gemini API için çalıştırılabilir dosya denetimi yoktur. Keşif hiçbir komut başlatmaz, kimlik bilgilerini veya sağlayıcı ayarlarını okumaz ve ağ çağrısı yapmaz. Dosya bulunsa da erişim, kota ve ücretlendirme doğrulanmamış kalır. [DeepSeek Harness](https://github.com/deepseek-ai/deepseek-harness)

Katalog kayıtlarının izin üst sınırı `read_only`’dir. Ücretli hizmete geçiş kapalı olmalı ve aşım ücreti doğmayacağı doğrulanmalıdır. Katalog üzerinden hiçbir kayıt çalıştırılamaz veya otomatik yönlendirmeye katılamaz. Kataloğu sorgulamak bağdaştırıcı veya profil kaydı oluşturmaz.

## Yerel model sınırları

Etkin bir `local-*` bağdaştırıcısına eşzamanlı gönderilen istekleri sınırlamak için `max_concurrent_requests` ayarlayın. Varsayılan değer birdir. Mevcut `max_concurrency` adı da kabul edilir. İkisini de verirseniz değerleri aynı olmalıdır.

`max_model_memory_gb` değerini GiB cinsinden model bellek bütçesine ayarlayın. İsteğe bağlı `model_memory_gb` tahmini varsa Oksoko bu tahminin hem bütçeye hem de makinede algılanan RAM’e sığdığını denetler. Tahmin yoksa bütçenin tamamını algılanan RAM ile karşılaştırır. RAM ölçülemiyorsa da yapılandırılmış tahmini bütçeyle karşılaştırır ve eşzamanlılık sınırını uygular. Ön denetim makinenin belleğini kullanır. Model için ayrılan belleği veya GPU belleğini ölçmez.

Ollama için `http://127.0.0.1:11434/v1` gibi, yalnızca yerel erişime açık bir sunucunun sunduğu OpenAI uyumlu bir geri döngü uç noktası yapılandırın. Oksoko açıkça bulut modeli belirten etiketleri reddeder. Takma adların ve sunucu ayarlarının da yerelde kalmasını sağlamak için Ollama’nın yalnızca yerel çalışma kipini etkinleştirin. [Ollama’nın yalnızca yerel çalışma kipi](https://github.com/ollama/ollama/blob/main/docs/faq.mdx)
