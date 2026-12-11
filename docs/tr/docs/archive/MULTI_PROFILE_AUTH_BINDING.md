# Tasarım notu — v0.2 iş paketi 2a: Birden çok profilde kimlik doğrulamayı hesaba bağlama

> Bu sayfa [İngilizce aslının](../../../archive/MULTI_PROFILE_AUTH_BINDING.md) çevirisidir. Fark olursa İngilizcesi geçerlidir.

> Durum (2026-12-11). Adlandırılmış profiller kullanılabilir. Bu not tasarım kararlarını kayda geçirir. Kurulum için [profil kılavuzunu](../USAGE.md#ayrı-ajan-profilleri) kullanın.

## 1. Sorun (canlı ortam kanıtı, 2026-11-29 yaklaşık 22:00 UTC)

- Varsayılan bir Codex hesabı ortak veritabanında belirleyici bir `codex_app_server` kota kısıtlaması bıraktı.
- İkinci bir hesabın kullanılabilir kotası vardı. Yoklaması farklı bir `account_scope` döndürdüğü için `merge_quota_observation` mevcut kısıtlamayı korudu. Elle kurtarma yalnızca `runtime_error_signal` kaynaklı kısıtlamaları kabul ediyordu.
- İkinci hesap ayrı bir durum köküyle çalıştı.

v0.1 veritabanında aynı sağlayıcıdan iki yetkili hesabı temsil etmenin bir yolu gerekiyordu.

## 2. Tasarım sırasındaki durum

| Bulgu | Kaynak |
| --- | --- |
| `AgentProfile` zaten `profile_id`, `auth_profile`, `model` ve `quota_pool` alanlarına sahip. Varsayılan havuz `provider:auth_profile`. | `src/oksoko/models.py:223-251` |
| `QuotaSnapshot` için varsayılan havuz `provider:account_scope`. Bu anahtar profilin varsayılanından **farklı**. | `src/oksoko/models.py:322-323` |
| Kayıt adı `profile.profile_id` (yoksa `adapter.name`). Yerleşik bağdaştırıcılar `claude` ve `codex` olarak birer kez kaydedilir. | `src/oksoko/adapters/registry.py:84`, `src/oksoko/core.py:258` |
| `quota_snapshots` kayıtlı adı anahtar olarak kullanır (`provider TEXT PRIMARY KEY`). Her ad için tek satır vardır. | `src/oksoko/store.py:209-213` |
| `bind_quota_observation`, `provider`, `quota_pool` ve `auth_profile` değerlerini profilinkilerle değiştirir. Uyuşmazlık sonucu `scope_mismatch`/`unknown` yapar. | `src/oksoko/adapters/registry.py:285-304` |
| Hesap kimliği CLI'nin kendi ortamından gelir (Oksoko sürecine devredilen `CODEX_HOME`/`CLAUDE_CONFIG_DIR`/`HOME`). `request.env_overrides` bu değerleri **değiştiremez**. | `src/oksoko/runner.py:46-48`, `src/oksoko/adapters/base.py:661-666` |
| `NativeContext` kimlik dizinlerinin ve hesap dosyalarının özetini `account_context` içine alır. Yalıtılmış `CODEX_HOME` ile projenin örtüşmediğini de doğrular. | `src/oksoko/adapters/context.py:86,601-606,845-856,879-889` |
| Profiller yalnızca süreç belleğinde tutulur. CLI çağrıları arasında kalıcı değildir. | `P2-09` denetimleri, PARTIAL |

## 3. Hedefler ve kapsam dışında kalanlar

**Hedefler**

1. Sağlayıcı başına adlandırılmış kimlik doğrulama profillerini Oksoko yapılandırmasında kalıcı tutmak (örneğin `codex` → `~/.codex`, `codex-2` → `~/.codex-2`).
2. Her profili, güvenilen bağdaştırıcı kodunun belirlediği kendi yapılandırma köküyle başlatmak. Çağıran bu kökü ayarlayamaz.
3. Kota kısıtlamalarını, kurtarmayı ve kimliği profil/hesap düzeyinde tutmak. Bir hesabın kısıtlaması başka hesabı engellemez ve başka hesabın yoklamasıyla kalkmaz.
4. Profilleri `doctor`, `quota`, `status`, `agents` ve salt okunur MCP araçlarında göstermek.

**Kapsam dışı (kesin sınırlar)**

- Kimlik bilgileri, belirteçler veya çerezler kopyalanmaz, çıkarılmaz ya da üretilmez. Oksoko resmî CLI'yi yalnızca kullanıcının aynı CLI'nin kendi oturum açma akışıyla giriş yaptığı yapılandırma köküne yöneltir.
- Sağlayıcının kullanım sınırlarını genişletmek için hesaplar arasında sessizce geçilmez. İkinci hesabı kullanmak, ilk kurulumda bir kez alınan açık bir operatör kararıdır (bkz. bölüm 6, D1).
- Bu pakette model/çaba seçimi (tam `SMART_ROUTING`) yoktur. Bu, mevcut paket üzerine kurulacak WP2b'nin konusudur.
- Antigravity, 2a'nın kapsamı dışındaydı. Adlandırılmış `agy` profilleri daha sonra eklendi (bölüm 4.7).

## 4. Önerilen tasarım

### 4.1 Yapılandırma: `auth_profiles`

Yeni `GlobalConfig.auth_profiles: dict[str, dict]` alanı sıkı biçimde doğrulanır:

```json
{"codex-review": {"provider": "codex", "config_root": "/home/example/.codex-review", "label": "Review profile"}}
```

- `config_root` mevcut, mutlak yollu, geçerli kullanıcıya ait bir dizin olmalıdır. Gruba veya herkese yazma izni vermemelidir. Çözümlenmiş yolu (`realpath`) tüm kayıtlı projelerin ve Oksoko durum köklerinin dışında kalmalıdır. Profiller arasında benzersiz olmalı ve profilin *kendisi* varsayılan değilse sağlayıcının varsayılan kökünden farklı olmalıdır.
- Yerleşik `codex` profili, devralınan `CODEX_HOME` ne olursa olsun platformun normal kullanıcı ana dizini altındaki `.codex` dizinini kullanır.
- CLI: `oksoko agents profile-add <id> --provider codex --config-root <dir> --confirm` ile `profile-list` ve `profile-remove <id> --confirm` kullanılır. Profil eklenmesi veya kaldırılması bir denetim olayı olarak kaydedilir.

### 4.2 Kayıt

`core`, yapılandırılan her profil için bir `AgentProfile` kaydeder: `profile_id=<id>`, `agent=provider`, `auth_profile=<id>` ve `config_root` taşıyan, paketle gelen bir bağdaştırıcı örneği. Böylece `--agent codex-2` ve `allow=[...]` mevcut kayıt adı mekanizmasıyla çalışır.

### 4.3 Başlatmanın kimliğe güvenle bağlanması

- Yerleşik Codex profili, `NativeContext` yakalanmadan önce devralınan `CODEX_HOME` değerini kaldırır ve kullanıcının yerel ana dizinini kullanır. Adlandırılmış Codex ve Claude profilleri kayıtlı yapılandırma köklerini ayarlar. Mevcut başlangıç/bitiş parmak izi kontrolleri için `account_context` seçilen kökü kapsar.
- `request.env_overrides`, kimlik dizinlerini reddetmeyi sürdürür. Bağlama bilgisi hiçbir zaman çağırandan gelmez.
- Kota yoklaması (`codex app-server`, `account/rateLimits/read`) aynı bağlı ortamla çalışır. Böylece yoklama ve yürütme aynı kimliği kullanır.

### 4.4 Kota kimliği ve havuzlar

- Anlık görüntüler kayıtlı adı anahtar olarak kullanmaya devam eder. Her profilin kendi satırı olur. Anahtar için şema değişikliği gerekmez. Profil tablosunu kayda geçirmek için yine de şema sürümünü artırmak önerilir.
- **Hesabı sabitleme:** Bir profilin güven düzeyi yüksek ilk yoklaması `account_scope` değerini kaydeder. Aynı profilin sonraki yoklamasında farklı `account_scope` gelirse kimlik çakışması sayılır. “Emin değilse engelle” (fail-closed) kısıtlaması konur ve `doctor` hata bildirir. Kurtarma yapılmaz. Bu, aynı kökte başka hesapla yeniden oturum açılmasını da kapsar.
- **Havuz anahtarı:** Hesap bilindiğinde geçerli havuzu hesaba göre belirleyin (`codex:<account_scope>`). Aynı hesaba ait olduğu anlaşılan iki profil tek havuzda birleştirilir. Hesap öğrenilene kadar `provider:<auth_profile>` ve `confidence=unknown` kullanın. Böylece bölüm 2'deki profil ve anlık görüntü arasındaki varsayılan anahtar uyuşmazlığı giderilir.
- `merge_quota_observation` ve `recover_runtime_quota_pool` kurallarını gevşetmek gerekmez. Zaten `auth_profile` ve `account_scope` karşılaştırılır. Her profilin ayrı satırı ve kendisine bağlı yoklaması olunca bu kontroller profil düzeyinde doğru çalışır.

### 4.5 Claude (2a kapsamında, ürün sahibinin 2026-11-30 tarihli kararı)

- Bağlama: Bölüm 4.3'teki gibi bağdaştırıcı `CLAUDE_CONFIG_DIR=<config_root>` ayarlar. `NativeContext` yalıtılmış bir `CLAUDE_CONFIG_DIR` değerini zaten işler (`src/oksoko/adapters/context.py:764-765`).
- Bağlama kontrolü: `claude auth status` (JSON), `configDirectory` bildirir. Çözümlenmiş yolu profilin `config_root` değeriyle aynı olmalıdır. Aksi hâlde profil `auth_required` durumuna geçer ve emin değilse engelle (fail-closed) kuralı uygulanır.
- Hesap kimliği: `claude auth status` hesap UUID'si içermez ancak `orgId` ve `email` bildirir. Öneri: `account_scope = "claude:" + sha256(orgId + "\0" + email)`. Yalnızca özet saklanır. E-posta `state.db` dosyasına, olaylara veya çıktılara yazılmaz. Kaynak CLI'nin kendi durum çıktısıdır. Belirteç veya kimlik bilgisi dosyası okunmaz.
- Kota: Hâlâ `cli_no_official_quota_api` olduğundan kullanılabilirlik `unknown` kalır ve pencere gösterilmez. Bilinen bir `account_scope` hesabı sabitlemeyi (bölüm 4.4) ve aynı hesabın tek sayılmasını sağlar. Kısıtlamanın otomatik kaldırılmasını **sağlamaz**. Claude kısıtlamaları yalnızca `runtime_error_signal` kaynağından gelir ve mevcut elle `quota recover` yoluyla kaldırılır.

### 4.6 Ücretlendirme ve ücret onayları

`billing.py` zaten `profile_id`/`auth_profile` parmak izini çıkarır. Ücret onayları profil bazında verilir. Yeni bir profil yönetilen yürütmeden önce kendi ücret onayını gerektirir.

### 4.7 Antigravity (`agy-<suffix>`, 2026-12-02'de eklendi)

- `agy` yapılandırma dizini değişkeni kullanmaz. Başka hesaba yöneltmenin desteklenen tek yolu farklı bir `HOME` ile çalıştırmaktır. Bu yüzden `agy` profilinin `config_root` değeri o `HOME` dizinidir ve hesap durumu `<config_root>/.gemini` içinde tutulur. `AgyAdapter._config_root_env_key = "HOME"`.
- Ayrılmış varsayılan kök `~/.gemini`'dir. `validate_config_root` olağan kuralları uygular. `/home/example/agy-review` gibi bir kök geçerlidir. `~`, `~/.gemini`, proje veya Oksoko durum dizini reddedilir.
- Kayıt: Codex'te olduğu gibi `AgyAdapter(config_root=root, auth_profile=<id>)` ile `AgentProfile(<id>, agent="agy", provider="agy", auth_profile=<id>)` kullanılır (`provider` ajan adıdır, varsayılan `agy` profilinde ise üretici `google` kayıtlıdır). Bağdaştırıcının kendi `default_profile()` yöntemi aynı biçimi döndürür. Böylece başlatmadaki `/usage` anlık görüntüsü `auth_profile=<id>` ve `agy:<id>:<group>` havuzlarını içerir. Çekirdek kaydetmeden önce görüntüyü kayıtlı ada da bağlar. Görüntü varsayılan `agy` satırına yazılmaz.
- Ortam: Keşif, `/usage` ve `/credits` yoklamaları, model kataloğu ve yönetilen turlar aynı `NativeContext` içinde `HOME=<config_root>` ile çalışır. Bağdaştırıcı, CLI'nin varsayılan hesabın XDG durumuna dönmesini önlemek için açıkça tanımlı `XDG_CONFIG_HOME`, `XDG_DATA_HOME`, `XDG_STATE_HOME` ve `XDG_CACHE_HOME` değerlerini kaldırır (`XDG_RUNTIME_DIR` korunur). `PATH` ve yürütülebilir dosya keşfi gerçek ana dizini (`~/.local/bin`) kullanmaya devam eder. `build_sanitized_env` diğer yönleriyle değişmez. Alt süreç gerçek ana dizindeki `~/.gitconfig` veya diğer noktayla başlayan dosyaları görmez.
- Bağlam kontrolleri: Projede ve üst dizinlerde `.agent`, `.agents`, `.gemini`, `.agy`, `.antigravity` ve `.mcp.json` aranırken profilin `HOME` dizini ve gerçek ana dizin yalnızca üst dizin konumundaysa tarama dışı bırakılır. Böylece varsayılan hesabın `~/.gemini` dizini ikinci hesabı engellemez. İki dizin de çalışma dizini veya proje kökü olduğunda denetlenir. Çalışma dizini veya proje profil kökünün içindeyse emin değilse engelle (fail-closed) kuralı uygulanır ("Antigravity profile root overlaps project settings").
- Yönlendirme, kayıtlı tüm Antigravity bağdaştırıcılarına aynı davranır. Eğik çizgiyle başlayan salt okunur istemler hepsini dışlar. Yönlendirme, izinli her bağdaştırıcının modele özgü anlık görüntüsünü yeniler. İş bitince kaldırılan salt okunur çalışma kopyası (worktree) akışı `agy-<suffix>` atamalarını kabul eder. MCP yönetici kaydı hepsi için reddedilmeye devam eder.

## 5. Test planı (belirlenimci, sahte bağdaştırıcılar)

1. Yapılandırma doğrulaması göreli yolu, sembolik bağlantıyla sınır dışına çıkmayı, proje içindeki yolu, herkese yazılabilir dizini, yinelenen kökü ve eksik dizini reddeder.
2. A profilinde kısıtlama varken B profilinin yoklaması kullanılabilir kota bildirirse A kısıtlı kalır, işler B'ye yönlendirilebilir. Temel canlı senaryo çevrimdışı olarak yeniden üretilir.
3. Bir profilin hesabı değişirse çakışma kısıtlaması konur, kurtarma yapılmaz.
4. Aynı hesaba bağlı iki profil tek havuz sayılır. Birine gelen kısıtlama ikisini de engeller.
5. `CODEX_HOME` içeren `env_overrides` yine reddedilir. Profile bağlanan kök ise alt sürecin ortamına ve `account_context` özetine girer.
6. Varsayılan tek profilin davranışı baytı baytına aynı kalır (mevcut 395 test geçer).
7. `cross_account_failover=false` iken kotası tükenen `codex` otomatik olarak `codex-2` profiline yönlenmez. `true` iken ancak havuzlar tekilleştirildiğinde ayrı bir hesap olduğu görülürse yönlenir.
8. Claude: `configDirectory` uyuşmazlığında emin değilse engelle (fail-closed) kuralı uygulanır. E-posta `state.db`, olaylar veya CLI/MCP çıktısında görünmez. İki profilde aynı `account_scope` tek sayılır.
9. Profil adı doğrulaması (D2) `codex`, `codex@x`, `Codex-2`, `../x` değerlerini reddeder.
10. Canlı duman testi (elle, sahibin onayıyla): Varsayılan hesap kısıtlıyken ortak durum üzerinde `--agent codex-2` ile SOLO READ_ONLY çalıştırılır. İkinci bir Claude oturumu varsa `--agent claude-2` de denenir.

## 6. Ürün sahibinin kararları (2026-11-30) ve açık sorular

- **D1 — Hesaplar arasında başka ajana geçiş (failover) ilk kurulumda seçilir.** `AGENTS.md` sağlayıcı kullanım sınırlarının aşılmasını yasaklar. Kotası tükenen bir hesaptan *aynı sağlayıcının* başka hesabına otomatik geçiş hiçbir zaman sessizce etkinleştirilmez.
  - Ayar: `GlobalConfig.cross_account_failover: bool = false`.
  - İlk kurulumda her hesabın bu kullanım için bağımsız olarak yetkilendirilmesi gerektiği açıklanır ve soru bir kez sorulur. Bu, yeni durum üzerinde `oksoko init`, bir sağlayıcı için ikinci profili oluşturan ilk `agents profile-add` ve [`AI_INSTALL.md`](../../../../AI_INSTALL.md) için geçerlidir. Yanıt ve denetim olayı kaydedilir.
  - Etkileşimsiz kurulumda yanıt yoksa değer `false` kalır. Sonradan değiştirmek için `oksoko config --cross-account-failover on|off` gerekir.
  - `false` iken ikinci hesap yalnızca açık `--agent <profile>` seçimi veya projenin `allow` listesiyle kullanılır. Aynı hesaptaki modeller arası geçiş (WP2b) etkilenmez.
- **D2 — Profil adları `<provider>-<suffix>` biçimindedir, örneğin `codex-2`, `claude-2`** (ürün sahibinin isteği üzerine Claude seçti).
  - Gerekçe: Kabukta tırnak gerektirmeden güvenle kullanılabilir, dosya adlarında geçerlidir, mevcut `~/.codex-2` düzeniyle uyumludur ve görev kayıtlarında kolay okunur.
  - `@` e-posta adresini çağrıştırdığı için kullanılmaz. Hesap bilgilerinin yanında bu yanlış anlaşılabilir.
  - Doğrulama: `^(claude|codex|agy)-[a-z0-9][a-z0-9-]{0,23}$` (`agy` bölüm 4.7 ile eklendi). Tek başına sağlayıcı adı, örtük varsayılan profile ayrılmıştır.
  - Okunabilir hesap adı `label` alanına yazılır ve `doctor`/`quota` içinde gösterilir.
- **D3 — Claude 2a kapsamındadır** (bölüm 4.5).
- **D4 — Ayrı çalışma dizinleri kullanın.** Değişiklikleri bir geliştirme çalışma dizininde uygulayıp doğrulayın. Kurulu çalışma zamanını incelemeden geçmiş bir commit'ten güncelleyin. [Proje talimatları](../../AGENTS.tr.md)

## 7. Aşamalar

- **2a** (bu not): Yapılandırma, kayıt, başlatmayı profile bağlama, profil bazında kota kimliği ve görünürlük.
- **2b:** 2a'daki kimlikleri kullanarak aynı sağlayıcıda modeller arası geçiş ve havuzu gözeten yönlendirme (`SMART_ROUTING` temelleri).
- **2c:** Gerekçesi görünür biçimde otomatik model ve çaba seçimi.
