# Oksoko evrensel ajan bağdaştırıcısı SDK'sı (`v1.0` sözleşmesi)

> Bu sayfa [İngilizce aslının](../../ADAPTER_SDK.md) çevirisidir. Fark olursa İngilizcesi geçerlidir.

Oksoko Core, Claude Code, OpenAI Codex ve Antigravity'yi her sağlayıcıya özgü kabul kurallarıyla yönetir. [Yerel dış yönetici](design/EXTERNAL_DIRECTOR.md), onaylı bir profile kapsamı belirli, salt okunur bir iş gönderebilir. Üçüncü taraf kaydı, yetenek bildirimleri ve ücretlendirme kabulü ayrı ayrı denetlenir.

## 1. Çekirdekte kavramların ayrımı

Oksoko, uygulamayı sağlayıcı veya kotayla karıştırmamak için altı bağımsız kavram kullanır:

| Kavram | Anlamı | Örnek |
|---|---|---|
| **Ajan** | İşi yürüten CLI veya ajan çalışma zamanı | `opencode`, `claude`, `codex`, `agy`, `kimi`, `aider` |
| **Sağlayıcı** | Modeli sunan kuruluş veya hizmet | `anthropic`, `openai`, `google`, `deepseek`, `moonshot`, `ollama` |
| **Model** | Belirli bir modelin tanımlayıcısı | `deepseek-r1`, `kimi-k2`, `qwen3-coder` |
| **Kimlik doğrulama profili** | Hesap veya kimlik bilgileri için ayrılmış yer | `personal`, `work`, `default` |
| **Kota havuzu** | Ortak abonelik veya ücretlendirme havuzu | `opencode:sub-1`, `anthropic:default` |
| **Yetenekler** | Bildirilen davranış sözleşmesi | `director_capable`, `file_editing`, `streaming`, `acp_support` vb. |

**Ortak kota havuzu kuralı:** Aynı `quota_pool` değerini paylaşan profiller (örneğin `opencode-deepseek` ve `opencode-kimi`) kota raporunda bir kez sayılır ve kota tükenme durumunu paylaşır. Bir profilin kotası tükendiğinde başka ajana geçiş (failover) mekanizması aynı havuzdaki diğer profili bağımsız bir ücretsiz kota kaynağı saymaz.

## 2. Sürümlü bağdaştırıcı sözleşmesi (`contract_version = "1.0"`)

`AgentAdapter` arayüzünü uygulayın (`oksoko.adapters.base.AgentAdapter`, `BaseAdapter` için tanımlanmış diğer addır):

- `contract_version = "1.0"` (ana sürümü `AdapterRegistry` denetler)
- `adapter_version`: bağdaştırıcının SemVer sürüm dizesi
- `default_profile() -> AgentProfile`
- `manifest() -> AdapterManifest` (`source`, `trusted`, `declared_permissions` ve `requires_process_isolation` alanlarını bildirir)
- `capabilities() -> AdapterCapabilities`
- `discover() -> AdapterDiscovery` (kurulum, sürüm ve resmî kimlik doğrulama durumu; belirteçleri asla yazdırmayın)
- `health_check() -> dict`
- `probe_quota() -> QuotaSnapshot` (resmî kota API'si yoksa gerçek durumu `Availability.UNKNOWN` olarak bildirmelidir)
- `build_command(request: RunRequest) -> list[str]` (yalnızca `shell=False` ile kullanılacak argüman dizisi)
- `parse_output(proc: ProcessResult) -> RunResult` (çıktıyı ve `ErrorKind` değerini ortak biçime dönüştürür)
- `execute(request, runner, on_start=..., cancel_event=..., on_output_chunk=...) -> RunResult`

## 3. Yetenek keşif matrisi

Her bağdaştırıcı aşağıdaki yetenekler için açıkça `supported`, `partial` veya `unsupported` bildirir:

- `headless_exec`, `interactive_exec`, `streaming`, `structured_json`
- `readonly_sandbox`, `workspace_isolation`, `session_resume`
- `quota_telemetry`, `reset_time_reporting`
- `mcp_client`, `acp_support`, `lifecycle_hooks`
- `file_editing`, `tool_execution`
- `director_capable`, `worker_capable`

Core yetenek sınırlarını otomatik olarak uygular:

- `director_capable=unsupported` olan bağdaştırıcı `DIRECTOR` rolünü üstlenemez ve başka ajana geçiş (failover) sırasında yönetimi devralamaz.
- Salt metin modeli (`file_editing=unsupported`) `workspace_write` görevleri alamaz.
- Desteklenmeyen yetenekler Core'un çökmesine yol açmaz.

## 4. Güvenlik, hata yalıtımı ve bağımlılık ilkesi

- **Bağımlılıksız çekirdek, isteğe bağlı bağdaştırıcı bağımlılıkları:** Oksoko Core harici çalışma zamanı bağımlılığı kullanmaz (Python 3.11+ standart kütüphanesi). İsteğe bağlı üçüncü taraf bağdaştırıcılar, MCP/ACP köprüleri, Hermes entegrasyonları ve paneller kendi yalıtılmış bağımlılıklarını kullanabilir. Açıkça seçilmedikçe bunlar kurulmaz veya yüklenmez.
- **Otomatik indirme yoktur:** Oksoko üçüncü taraf bağdaştırıcılarını internetten otomatik olarak indirmez.
- **Açık onay:** Dış bağdaştırıcılar, Oksoko'yu kendi içinde kullanan çağıranın `register(..., opt_in_approved=True)` ile onay vermesini gerektirir. Kayıt sistemi yerleşik güveni yalnızca dağıtılan sınıfın kimliği tam olarak eşleştiğinde verir. Yerleşik köken bildiren üçüncü taraf alt sınıflar ve bildirimler de onay gerektirir.
- **Süreç yalıtımı:** Kayıt sistemi `requires_process_isolation=True` bildiren bağdaştırıcıları ana süreç içinde kabul etmez. Paketle gelen çevrimdışı pilotun uyumlu bir ana süreç vekili vardır. Pilotu etkinleştirmek yalnızca paketle gelen karşı ucu açar. Diğer bağdaştırıcılar açık onayla kaydedildiğinde de mevcut yönetilen ücretlendirme ilkesi uygulanır.
- **Hata yalıtımı:** `AdapterRegistry.safe_discover()`, `safe_probe_quota()`, `safe_capabilities()` ve `OksokoEngine._safe_execute_adapter()` bağdaştırıcı istisnalarını yalıtır. Böylece hata veren bir bağdaştırıcı Core'u çökertemez veya sağlıklı bağdaştırıcıları engelleyemez.

### Yerel dış bağdaştırıcı kayıtları

```sh
oksoko adapters register my-adapter --executable /absolute/path/to/my-adapter --permission workspace_read --confirm
oksoko adapters list --json
oksoko adapters unregister my-adapter --confirm
```

Kaydetme ve kaldırma işlemleri operatör bağlamı ve `--confirm` gerektirir. Yolu mutlak olan, sembolik bağlantı içermeyen, okunabilir bir normal dosya kullanın. Varsayılan sözleşme sürümü `1.0`'dır. `subprocess`, `workspace_read`, `workspace_write` ve `network` izinlerinden birden fazlasını bildirmek için `--permission` seçeneğini yineleyin.

Kayıtlı bir süreç bağdaştırıcısının çalışması için `memfd_create` ve `/proc/self/fd` yoluyla mühürlü yürütülebilir dosya kopyalarını destekleyen Linux gerekir.

Oksoko tanımlayıcıyı ve onaylı SHA-256 özetini genel yapılandırmaya kaydeder. Kayıt ve listeleme sırasında yürütülebilir dosya bayt olarak okunur. Desteklenen Linux sistemlerinde bağdaştırıcıyı projenin izin listesine ekleyin ve salt okunur bir SOLO çalışması için açıkça seçin:

```sh
oksoko run --agent my-adapter --mode solo --scope read_only "Summarize this project"
```

İzin bildirimleri üst veridir. Süreç sınırında protokol doğrulanır ve yürütülebilir dosya onaylanmış baytlara sabitlenir. Dosya, ana sistem kullanıcısının işletim sistemi izinleriyle çalışır. Dosya değişmiş veya erişilemezse `digest_verified: false` bildirilir. Yeni içeriği onaylamak için kaydı kaldırıp yürütülebilir dosyayı yeniden kaydedin.

## 5. Yerleşik bağdaştırıcılar

Desteklenen sağlayıcılar, yetenekler ve kabul gereksinimleri için [güncel bağdaştırıcı matrisine](ADAPTERS.md) bakın.

## 6. Bağımsız bağdaştırıcı uygunluk testleri

Her bağdaştırıcıyı aşağıdaki ölçütlere göre bağımsız olarak doğrulayın:

1. Sözleşme doğrulaması (`oksoko adapters validate <name>`)
2. Core kodunda değişiklik yapmadan kayıt ve dinamik yönlendirme
3. Yönetici ve çalışan ajan yetenek sınırlarının uygulanması
4. Kota tükendiğinde başka ajana geçiş (failover) ve ortak kota havuzunun bir kez sayılması
5. Ayrılmış kotanın uygulanması (normal ve kritik öncelik)
6. Hata yalıtımı ve devre dışı bırakma/etkinleştirme döngüsü

### Çevrimdışı uyumluluk kiti

`oksoko.adapter_kit` Oksoko ile birlikte gelir. Standart kütüphanedeki `unittest` ile bağdaştırıcınızın test örneğini gerçek `AdapterRegistry` üzerinden sınar. Kontroller şunları doğrular:

- Açıkça onaylanan bağdaştırıcı güvenilmeyen olarak kaydedilir ve etkin kalır.
- Kayıt sistemi, keşif veya yürütme yöntemlerinden herhangi biri çalışmadan önce hem onaysız bağdaştırıcıyı hem de ana sürümü uyumsuz sözleşmeyi reddeder.
- Bildirilen sözleşme sürümleri ve yetenek değerleri geçerlidir.
- Keşif sonucu `validate_adapter()` kontrolünden geçer.
- Keşfi hep başarısız olan başka bir test örneği bağdaştırıcınızı devre dışı bırakmaz veya gizlemez.

`discover()` ve `capabilities()` için sabit test verileri kullanın. Bu kod test süreci içinde çalışır. Kit, kayıt ve keşif yöntemlerini çağırır. Komut oluşturmayı ve yürütmeyi ayrı testlere bırakır.

Paketle gelen sahte bağdaştırıcı örneğini kurulu Oksoko'dan veya kaynak çalışma dizininden (`PYTHONPATH=src`) çalıştırın:

```sh
python3 -m unittest -v oksoko.adapter_kit.example
```

Kendi bağdaştırıcınız için projenize bir test modülü ekleyin:

```python
import unittest
from oksoko.adapter_kit import AdapterContractChecks
from my_adapter import MyAdapter

class MyAdapterContract(AdapterContractChecks, unittest.TestCase):
    def make_adapter(self):
        return MyAdapter()  # her çağrıda yeni bir çevrimdışı örnek
```

Ardından projenizde `python3 -m unittest discover -s tests -v` çalıştırın. Örneği şablon olarak kullanmak için `python3 -c "import oksoko.adapter_kit.example as m; print(m.__file__)"` ile konumunu yazdırın ve dosyayı kopyalayın.

Keşif çıktısı `billing_mode`, `billing_evidence` ve `billing_provenance` alanlarını içerir. Ücretli kullanım kanıtı varsa iş gönderimi her zaman engellenir. Ana uygulama, dış bağdaştırıcı kodunun abonelik beyanını doğrulanmamış sayar. Kayıt güveni ve ücret onayı ayrı kontrollerdir.

## 7. Çevrimdışı süreç pilotu

Süreçler arası iletişim protokolünün kendi sürümü vardır. Her çalışmada ana uygulama yeni bir karşı süreç başlatır, stdin üzerinden UTF-8 kodlu tek bir JSON nesnesi gönderir ve girdiyi EOF ile bitirir. Karşı süreç UTF-8 kodlu tek bir JSON yanıtı yazdıktan sonra stdout'u kapatır ve sıfır durum koduyla çıkar. Stderr boş olmalıdır.

| Yön | Tam şema |
| --- | --- |
| Ana uygulamadan karşı sürece | `{"version":1,"prompt":"the managed prompt"}` |
| Karşı süreçten ana uygulamaya | `{"version":1,"output":"the result text"}` |

Her çerçeve, JSON kaçışları ve JSON'u çevreleyen boşluklar dahil en çok 65.536 bayt olabilir. Sürüm, `1` tamsayısıdır. Yük bir Unicode dizesi olmalıdır. Çözücü geçersiz UTF-8'i, tek kalan vekil kod birimlerini, yinelenen, eksik veya bilinmeyen anahtarları ve fazladan belgeleri reddeder. Çıktıda ayrıca sekme ve satır sonu dışında ASCII ve C1 denetim karakterleri reddedilir. Yanıt geçersiz veya eksikse, stderr boş değilse veya süreç başarısız çıkarsa deneme başarısız olur. Karşı sürecin metni operatöre iletilmez. Ana uygulama, yapılandırılan görüntüleme sınırını uygulamadan önce tüm çerçeveyi doğrular.

Paketle gelen komut ana uygulama kodunda sabittir. Python ve karşı süreç için mutlak yollar, yalıtılmış Python başlangıcı, boş bir devralınan ortam ve tarafsız bir çalışma dizini kullanır. Ana uygulama yönetilen istemi stdin üzerinden verir. Görev alanları ve karşı sürecin yanıtları argv'yi, ortamı, izinleri, ücretlendirmeyi veya yönlendirme üst verilerini ayarlayamaz. Pilot, sohbet ve salt okunur istekleri sabit bir sonuçla yanıtlar. Sağlayıcı, dosya sistemi, araç veya oturum işlemi yapmaz. ProcessRunner, görev zaman aşımını ve iptali karşı süreç ile süreç grubunun üyelerine uygular. Ayrı süreçler protokol sınırı sağlar. Karşı süreç yine ana sistem kullanıcısının işletim sistemi yetkileriyle çalışır.

Pilotu tek kullanımlık durum ve ayrı bir sohbet çalışma alanıyla kaynak çalışma dizininden denemek için:

```sh
export PYTHONPATH="$PWD/src"
export OKSOKO_HOME="$(mktemp -d)"
pilot_project="$(mktemp -d)"
mkdir -m 700 "$OKSOKO_HOME/config"
printf '%s\n' '{"enable_offline_process_adapter":true,"max_retries":0}' > "$OKSOKO_HOME/config/config.json"
python3 -B -m oksoko --project "$pilot_project" init \
  --workspace-type general_chat --allow offline-process --auto-failover off
python3 -B -m oksoko --project "$pilot_project" run \
  --agent offline-process --mode chat --timeout 5 "Check the offline adapter"
```

Başarılı çalışmada görev kimliği ve `Offline process adapter pilot completed.` iletisi yazdırılır. Etkin çalışmayı aynı durumu ve projeyi kullanan başka bir terminalden durdurmak için `python3 -B -m oksoko --project "$pilot_project" cancel <task-id>` kullanın. Pilot normalde hemen döner. Gecikmeyi yalnızca testteki karşı süreçler oluşturur. Mevcut yapılandırmayı kullanmak için genel yapılandırmaya `"enable_offline_process_adapter": true` ekleyin ve projenin izin listesine `offline-process` yazın. Çalıştırırken pilotu açıkça seçin. Otomatik yönlendirme, başka ajana geçiş (failover) seçimi ve otomatik sürdürme bu bağdaştırıcıyı atlar.

## SDK 1.0 uygunluk raporu

Yeni bir çevrimdışı test örneğinde `oksoko.sdk_compliance.verify_adapter_compliance(adapter)` çağırın. `report.ok` değerini inceleyin veya CI için `report.to_dict()` sonucunu serileştirin. Doğrulayıcı, sözleşme sürümünün tam eşleşmesini, bildirim izinlerini ve yetenek beyanlarını denetler. Ücret onayı yokken ücretlendirmesi bilinmeyen veya ücretli kullanım gösteren kanıtların yönetilen yürütmede reddini sınar. Ana uygulamanın yalıtımını ve maskelemeyi kontrol etmek için yapay bir kimlik bilgisi içeren keşif hatası üretir. Ana süreçteki dış test örnekleri ayrıca bağdaştırıcı sözleşme kitinden geçer ve çevrimdışı keşifte aynı girdiye aynı sonucu vermelidir. Kontroller görev göndermez. Sağlayıcıya özgü ücretlendirme yoklamalarını ve aktarım davranışını çevrimdışı test verileriyle ayrıca sınayın.
