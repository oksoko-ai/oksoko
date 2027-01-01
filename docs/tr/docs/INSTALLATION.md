# Kurulum ve geri alma

> Bu sayfa [İngilizce aslının](../../../docs/INSTALLATION.md) çevirisidir. Fark olursa İngilizcesi geçerlidir.

## Gereksinimler ve platform desteği

- **Python 3.11 veya üzeri** gerekir. Çalışma zamanında harici bağımlılık yoktur.
- `git` kurulum için isteğe bağlıdır. Doğrulanmış kaynak güncellemeleri ve Git çalışma kopyası (worktree) yalıtımı kullanan `development` çalışma alanları için gerekir.
- Yönetilen çalıştırma, resmî oturum açma ve ücretlendirme denetimlerinden geçen Claude Code (`claude`), OpenAI Codex (`codex`) ve Google Antigravity’yi (`agy`) destekler. Antigravity için izin listesinde bir profil, Git projesi ve yerel kullanım ve kredi denetimlerinde “emin değilse engelle” (fail-closed) ilkesi gerekir. Ücretli API’ye geçiş kapalıdır.

| Platform | Mimari | Doğrulama bulguları ve bekleyen kontroller | Yerel yollar ve hizmet yöneticisi |
|---|---|---|---|
| **Linux** (Ubuntu 24.04) | `x86_64` | Kaynak kodu, sarmalayıcı ve paketleme çevrimdışı denetlendi. Önceki External Director pilotunda bir Linux test makinesinde altı yönlendirme yolu denendi. | XDG (`~/.config`, `~/.local/share`, `~/.local/state`) / `systemd` |
| **macOS** (Apple Silicon) | `arm64` | Gerçek cihazda daha önce yapılan ön denetimlerin kayıtları bulunuyor. Güncel sürümün gerçek cihazda doğrulanması bekleniyor. | `~/Library/Application Support/oksoko`, `~/Library/Logs/oksoko` (veya açıkça belirtilen `XDG_*`), `/opt/homebrew/bin` / `launchd` |
| **macOS** (Intel) | `x86_64` | Platform davranışı test düzeneklerinde benzetimle sınandı. Gerçek cihazda doğrulama bekleniyor. | `~/Library/Application Support/oksoko`, `~/Library/Logs/oksoko` (veya açıkça belirtilen `XDG_*`), `/usr/local/bin` / `launchd` |
| **Windows** | `x86_64` | Windows üzerinde çalışan CI testleri kullanıcıya özel kurma/kaldırmayı (`-InstallDir` ve Görev Zamanlayıcı hizmetleri dahil), sarmalayıcıyı, yapılandırmayı, durum sahipliğini ve ACL’leri, yönetilen süreç gözetimini, çökme sonrası kurtarmayı, WAL yardımcı dosyalarını, panel/iş/bellek/Telegram işlevlerini ve Git teslimatını kapsar. Fiziksel Windows cihazındaki uçtan uca deneme ertelendi. | Yapılandırma için `%APPDATA%\oksoko\config`, veri ve durum için `%LOCALAPPDATA%\oksoko` veya `OKSOKO_HOME` / Görev Zamanlayıcı |

Oksoko v0.8.12, SQLite şema 9 kullanır. Güncel doğrulama durumu için [bilinen sınırlamalara](../KNOWN_LIMITATIONS.md#platform-ve-doğrulama-durumu-v0812), önceki test sonuçları için [External Director pilotuna](design/EXTERNAL_DIRECTOR.md#linux-pilotunun-sonuçları) bakın.

Çok projeli iş akışlarında `OKSOKO_WEB_PROJECT_ROOT` değeri yöneticinin ayarladığı mevcut dizinin mutlak yoluyla tam eşleşmelidir. Yolda bağlantı kullanmayın. İstemci kaydı kendi köküne yetki veremez. Salt izleme ve yönetilen işçiler bu ayarı kabul etmez. Linux’ta çalıştırıcı PATH dışında kaldıysa `"$HOME/.local/bin/oksoko" integrate --audit` komutunu kullanın.

Aynı adımları izleyen iki dilli kurulum süreci için [yapay zekâ destekli kurulum kılavuzuna](../../../AI_INSTALL.md#türkçe) bakın.

## Kurulumu bekletmeden paneli başlatma

Önce ayarlı portu ve mevcut servisi kontrol edin. Varsayılan adres `127.0.0.1:8765`. Adresi başka bir uygulama kullanıyorsa durun. Sunucu komutlarını bağımsız, izlenebilir süreçte başlatın. Yerel adreste `GET /` isteğiyle HTTP 200 ve Oksoko sayfasını sınırlı süre boyunca (örneğin 45 saniye) kontrol edin. Zaman aşımını veya erken kapanmayı bildirin. Süreç kimliğini ve özel çıktıyı kullanıcı için saklayın. Süre dolunca ikinci kopya başlatmayın.

- **Kurulu servis.** Mevcut servisi ve portu kullanın. Masaüstünde `oksoko web open` kayıtlı servisi başlatabilir. Servis bulunmazsa komut ön planda kalabilir.
- **Servissiz masaüstü.** `oksoko web --open` ön planda sunucu başlatır. Ayrı bir iş olarak çalıştırıp nasıl durdurulacağını açıklayın. Temel POSIX komut kurulumu otomatik başlatmayı açmaz.
- **Ekransız sunucu.** Çalışan panel için `oksoko web pair`, yeni panel için ayrı süreçte `oksoko web --pair` kullanın. Yerel adrese onaylı özel bağlantıyla erişin. Yalnızca kısa süreli eşleştirme kodunu sahibine özel olarak iletin. Portu veya erişim anahtarını dışarı açmayın.

Yeniden kurulumda tek servis kaydı ve tek yanıt veren dinleyici olduğunu kontrol edin. Takılan açılışı düzeltmek için ikinci servis oluşturmayın.

## Linux’ta çift tıklayarak kurulum

İncelenmiş bir sürümü veya kaynak çalışma dizinini kalıcı olarak kullanacağınız bir klasöre çıkarın. Dosya yöneticisinde `Install-Oksoko.sh` dosyasına çift tıklayın. Sorulursa **Run** veya **Run in Terminal** seçeneğini seçin. Dosya bir düzenleyicide açılırsa özelliklerinden çalıştırma iznini etkinleştirip dosya yöneticisinin çalıştırma seçeneğini kullanın.

Kurucu PATH üzerinde ve `~/.local/bin` içinde Python 3.11 veya üzerini arar. Python eksik veya eskiyse dağıtımınızın yazılım merkezinden uyumlu bir sürüm kurup tekrar deneyin. Kısıtlı bir makinede ev dizininizde onaylı bir Python kullanın ve çalıştırılabilir dosyasını `~/.local/bin` ya da PATH üzerinden erişilebilir kılın. Yöneticinizden onaylı bir yorumlayıcı da isteyebilirsiniz. Oksoko kurucusu sistem paketlerine dokunmaz.

Oksoko hesabınıza kurulur ve panel tarayıcınızda oturumunuz açık olarak açılır. Yeniden açmak için uygulama menüsündeki **Oksoko** öğesini kullanın. `systemctl --user` kullanılabiliyorsa kurucu panelin oturum açtığınızda başlamasını ve hata sonrasında yeniden çalışmasını sağlar. Panel `127.0.0.1:8765` adresini dinler. Kullanıcı hizmeti yoksa başlatıcı paneli yerelde sunar. Paneli kurucu sunuyorsa kurucu penceresini açık tutun.

v0.8.4’ten itibaren paneli ön planda çalıştıran kurulum, açıkça ayarlanmış `OKSOKO_HOME` ve `XDG_*` durum yollarını `oksoko.desktop` dosyasına `# OKSOKO-STATE-ENV=` üst verisiyle kaydeder. Kurucunun çalıştığı kabukta bu değişkenler ayarlanmamışsa yeniden kurulum başlatıcıdaki veya hizmetteki kayıtlı yolları kullanır. Varsayılan panel portunda `oksoko web open`, çağıran kabuk hiçbir durum yolu belirtmediğinde kayıtlı değerleri kullanır. Kayıtlı bir değeri değiştirmek için mutlak yol belirtin. Kayıtlı `OKSOKO_HOME`, Oksoko verilerinin konumunu belirlerken XDG yollarından önceliklidir. Mevcut bir hizmetin `XDG_CONFIG_HOME` yolunu veya ön plan başlatıcısının kayıtlı `XDG_DATA_HOME` yolunu değiştirmeden önce eski kaydı özgün XDG ayarlarıyla kaldırın. Kullanıcı hizmet yöneticisi özel bir hizmet birimini bulamıyorsa kurucuyu özgün `XDG_CONFIG_HOME` ile tekrar çalıştırın.

Kurulum sırasında diğer sağlayıcıları inceleyebilir, Oksoko’nun CLI’ı mı yoksa yalnızca Antigravity masaüstü uygulamasını mı bulduğunu görebilirsiniz. İsteğe bağlı sağlayıcıları atlayıp doğruladığınız sağlayıcıyla başlayabilirsiniz.

## İstemci entegrasyonları ve adlandırılmış profiller

Üç kararı ayrı alın. Kullanıcı nerede çalışacak? Bulunan hesaplardan hangileri iş yapacak? Bu istemci hangi yetkileri kullanacak? Mevcut seçenekleri kendiliğinden sunun, yalnızca onaylananları açın. Giriş, Ayarlar ve yeniden başlatma sonrasında seçimleri koruyun. Tek uygun hesap yeterlidir. Başka uygulamaların kayıtlarını, engelli profilleri ve daha geniş yetkili eski bağlantıları açık onay olmadan değiştirmeyin.

- **Yalnız Skill** (`skill_only`) mevcut MCP ayarlarına dokunmaz. Yeni oturumda Skill’in yüklendiğini doğrulayın ve yerel CLI üzerinden `oksoko --json setup check` çalıştırın.
- **Projeleri izle** (`multi_project_readonly`) yalnızca bilgi verir. **Görev gönder ve sonuç al** (`multi_project_workflows`) ayrıca onay gerektirir. İkisi de dosya yazma izni vermez. Yönetilen işçilere denetim araçlarını açmayın.
- Çok projeli bağlantı proje kaydından önce kurulabilir. Mevcut tek proje bağlantısı uygunsa koruyun. Projeye özel işlemlerde izinli ve kayıtlı projeyi açıkça seçin. Yeni oturumda Skill’i, canlı MCP bağlantısını ve araç listesini doğrulayın. Çok projeli MCP’de önce `oksoko_projects`, ardından seçilen kanonik `project_path` ile `oksoko_status` çağırın. Yalnızca iş akışlarında `oksoko_work_submit` ve `oksoko_work_status` bekleyin. Yapılandırma denetimi, uzaktan kontrol veya panel sınaması tek başına istemcide keşfi doğrulamaz (`client_session_verified: false`).

Tek bir sonraki adımı gösterin. Çevrimdışı kalana demoyu önerin. Hazır hesap yoksa giriş veya seçilen profili doğrulama adımına dönün. Hesap hazır ama proje yoksa hedef klasörü kaydetmeyi önerin. İş akışlarında izinli panelin veya `oksoko work serve` çalıştırıcısının etkin olduğunu denetleyin. CLI veya iş akışı izni varsa “README.md dosyasındaki ilk başlığı aktar” şeklinde salt okunur bir görev önerin. Onayla bir kez gönderin, başlığı kontrol edip yanıtı aynı sohbete getirin. Kesintiden sonra aynı sahip ve projeyle aynı işi bulun. Sonucu gösterdikten sonra alındı onayı verin.

Kurulumda **İlk salt okunur görevi çalıştır** panelden gönderir. **İstemci için ilk görevi kopyala** yalnızca taslağı kopyalar. Seçili istemcide inceleyip bir kez gönderin. Yalnızca izleme yetkisiyle iş gönderilmez.

Ayarlarda veya CLI’da seçilen profili ve erişimi önizleyin. Maskelenmiş değişiklikleri onaylayın, yedek kimliğini saklayın ve geri almadan önce önizlemeyi kontrol edin.

**Ayarlar → Entegrasyonlar**, varsayılan ve açıkça kayıtlı istemci profillerinde yapılacak değişiklikleri önizler.

| İstemci | Skill dizini | MCP yapılandırması |
|---|---|---|
| Claude Code | `~/.claude/skills/oksoko/` | `~/.claude.json` |
| Codex | `~/.codex/skills/oksoko/` (panel ve CLI), `~/.agents/skills/oksoko/` | `~/.codex/config.toml` |
| Antigravity | `~/.gemini/config/skills/oksoko/` | `~/.gemini/config/mcp_config.json` |

Codex 0.179.0, Skill’i panelin kullandığı konumda buldu. Adlandırılmış bir istemci profili için profilin kullandığı gerçek yapılandırma ve Skill dizinlerini belirleyin.

## macOS’ta çift tıklayarak kurulum

İncelenmiş bir sürümü veya kaynak çalışma dizinini kalıcı olarak kullanacağınız bir klasöre çıkarın. Apple Silicon ve Intel cihazlarda Finder’dan `Install-Oksoko.command` dosyasına çift tıklayın. Arşivde dosyanın çalıştırma izni kaybolmuşsa o klasörde `chmod +x Install-Oksoko.command` çalıştırıp yeniden çift tıklayın.

Kurucu PATH üzerinde, standart Homebrew konumlarında ve Python.org çatısında Python 3.11 veya üzerini arar. Python gerekiyorsa ve Homebrew varsa `brew install python@3.12` komutunu çalıştırmadan önce onay ister. Python hâlâ eksikse indirip kurucuyu yeniden çalıştırın. [macOS için Python](https://www.python.org/downloads/macos/)

Başlatıcı, yönetici ayrıcalığı gerektirmeden `~/.local/bin/oksoko` dosyasını kurar ve oturumunuz için `~/Library/LaunchAgents/io.oksoko.panel.plist` kaydını oluşturur. Hizmet paneli `127.0.0.1:8765` adresinde çalışır tutar. Kurucu paneli tarayıcınızda oturumunuz açık olarak açar. Tekrar açmak için `~/.local/bin/oksoko web open` kullanın. Bu komut gerektiğinde LaunchAgent’ı başlatır. Hizmet kullanılamıyorsa paneli ön planda sunabilir.

LaunchAgent yeniden kurulurken açıkça belirtilmiş `OKSOKO_HOME` ve `XDG_*` değerleri, kurucunun çalıştığı kabukta ayarlanmamışsa korunur. Varsayılan panel portunda `oksoko web open` da çağıran kabuk hiçbir durum yolu belirtmediğinde LaunchAgent’ta kayıtlı değerleri kullanır.

**Ajanlar & Kota** bölümünde eksik Claude Code veya Codex kartından **Kur** seçeneğini seçin. Onaylamadan önce Homebrew cask paketini, yayımcıyı ve komutu inceleyebilirsiniz. Homebrew yoksa veya Antigravity CLI gerekiyorsa panel, sağlayıcının kurulum sayfasına bağlantı verir. [Claude Code cask paketi](https://formulae.brew.sh/cask/claude-code) · [Codex cask paketi](https://formulae.brew.sh/cask/codex) · [Antigravity CLI](https://antigravity.google/download#antigravity-cli)

## Linux ve macOS’ta kullanıcıya özel kurulum (`sudo` gerekmez)

```bash
cd /path/to/oksoko
./scripts/install.sh
```

Temel kurucuyu güvenle tekrar çalıştırabilirsiniz. Kurucu şu işlemleri yapar.

- `~/.local/bin/oksoko` konumunda `src/oksoko` dizinine yönlendiren hafif bir sarmalayıcı oluşturur. Python 3.11+ yorumlayıcısının mutlak yolunu sabitler.
- `PlatformAdapter` ile işletim sistemine uygun dizinleri oluşturur (Linux’ta XDG, macOS’ta `~/Library/Application Support/oksoko` ve `~/Library/Logs/oksoko`). Oksoko’nun oluşturduğu dizinlerde izin `0700` olur. Mevcut dizin izinleri korunur.
- İstemci yapılandırmalarını, oturum hizmetlerini, Tailscale’i ve diğer projeleri olduğu gibi bırakır.

Linux’ta `./scripts/install.sh --linux-panel` uygulama menüsü başlatıcısını ekler ve kullanılabiliyorsa systemd kullanıcı hizmetini kaydeder. macOS’ta `./scripts/install.sh --macos-panel` oturuma ait LaunchAgent’ı kaydeder ve başlatır. Çift tıklanan başlatıcılar bu seçenekleri kullanır ve paneli açar.

Kurulumu doğrulayın.

```bash
oksoko --version
oksoko paths
```

## Windows’ta kullanıcıya özel kurulum

### Terminal kullanmadan

İncelenmiş bir sürümü veya kaynak çalışma dizinini ZIP olarak indirin. Kalıcı bir klasöre çıkarıp `Install-Oksoko.cmd` dosyasına çift tıklayın. Yalnızca Windows hesabınız için `scripts\install.ps1 -InstallPython -OpenPanel` çalışır ve şu işlemleri yapar:

- uygun Python bulunamazsa WinGet üzerinden hesabınıza Python 3.11 veya üzerini kurar,
- `oksoko.cmd` sarmalayıcısını kurar,
- yalnızca `OksokoPanel` görevini kaydeder, böylece panel her oturum açılışında başlar,
- Başlat menüsüne `oksoko web open` çalıştıran bir **Oksoko** kısayolu ekler,
- paneli tarayıcınızda oturumunuz açık olarak açar.

`oksoko web open` çalışan paneli oturumunuz açık olarak açar. Panel yanıt vermiyorsa `OksokoPanel` görevini başlatır. Görev kurulu değilse paneli ön planda sunar. Erişim anahtarı tarayıcıya komut satırı yerine özel bir başlatıcı dosyası üzerinden ulaşır. Panelde **Ajanlar & Kota** bölümünden eksik Claude Code, Codex veya Antigravity CLI’ı kurabilirsiniz. Komutun tamamını onayladıktan sonra ilgili resmî WinGet paketi (`Anthropic.ClaudeCode`, `OpenAI.Codex`, `Google.AntigravityCLI`) hesabınıza kurulur. **Hesap ekle** ile ek hesapları bağlayabilirsiniz. `uninstall.ps1` oluşturulan kısayolu kaldırır.

### PowerShell üzerinden

İncelenmiş bir çalışma dizininin veya arşivden çıkardığınız sürümün kökünde PowerShell ile çalıştırın:

```powershell
.\scripts\install.ps1
$Oksoko = Join-Path $env:LOCALAPPDATA 'oksoko\bin\oksoko.cmd'
& $Oksoko --version
& $Oksoko paths
```

Sarmalayıcı Python’un mutlak yolunu ve sürümün `src` dizinini sabitler. Kaynak kodunu yerinde tutun. Python’un veya çalışma dizininin yeri değişirse kurucuyu yeniden çalıştırın. Betiklerde sarmalayıcının mutlak yolunu kullanın. İsteğe bağlı `-InstallDir <dir>` sarmalayıcıyı seçtiğiniz bir kullanıcı dizinine kurar. `install.ps1`, `uninstall.ps1` ve güncelleyici bu seçeneği destekler. `-InstallServices` / `-RemoveServices` Windows Görev Zamanlayıcı’da kullanıcıya özel arka plan hizmetlerini yönetir. Onaylandığında `scripts\windows-python.ps1 -InstallPython` hesabınıza Python 3.11+ kurmanıza yardımcı olabilir. Kurucu PATH’i veya sistem Python’unu değiştirmez. Python 3.11 veya üzeri bulunamazsa mevcut Python’u koruyarak Windows hesabınıza uyumlu bir sürüm kurun. Yeniden denemeden önce PowerShell’i kapatıp açın. [Windows için resmî Python indirmeleri](https://www.python.org/downloads/windows/)

## Güncelleme bildirimleri ve yerel kaynak güncellemeleri

İş gönderilmeden önce panel ve işi başlatan Claude Code, Codex veya Antigravity istemcisi yeni bir kararlı sürüm olduğunu gösterebilir. Devam etmeyi seçerseniz özgün iş gönderilir. Güncellemeyi seçerseniz kullanıcı desteklenen kurulum yöntemiyle güncelleme yaparken iş bekler. Panel arka planda denetler. Etkileşimli terminal önbelleği boşsa denetim yapar. Sürüm bilgisi yoksa otomatik istemciler devam edebilir.

Linux veya macOS’ta size ait kaynak sarmalayıcısı için:

```bash
oksoko update check --refresh
oksoko update apply VERSION --confirm
oksoko --version
```

`VERSION` yerine seçtiğiniz kararlı sürümü yazın. Güncelleme, resmî Git etiketini doğrulanmış commit’inde ayrı bir yerel depolama alanında hazırlar. Paket sürümünü denetler ve önceki kaynakla sarmalayıcının bir kopyasını saklayarak sarmalayıcıyı tek işlemde değiştirir. Komut yedeğin konumunu gösterir. Geri alırken kaydedilen sarmalayıcıyı tek işlemde geri yükleyin. Yeni sürüm veritabanı şemasını yükselttiyse eşleşen durum yedeğini kullanın.

Başka hesaplar `~`, `~/.local`, `~/.local/bin` veya `~/.local/share` klasörüne yazabiliyorsa güncelleyici işlemi reddeder, çünkü o hesaplar `oksoko` komutunu değiştirebilir. Linux ve macOS kurulum betiği var olan klasörü olduğu gibi kullanır. Kurulum betiği çalıştırmanız gereken `chmod` komutunu gösterir. `oksoko update check` bu komutu yalnızca izinler dışında `update apply` için gereken koşullar sağlanıyorsa gösterir. Panel veya bot hizmeti bulunan kurulumlarda bu komutu göstermez. `--json` ile `apply_blocker` alanı, `update apply` komutunun burada neden çalışamayacağını veya `null` değerini içerir.

Windows’ta Git for Windows’u PATH üzerinden erişilebilir kılın ve kurulu sarmalayıcıyla çalıştırın:

```powershell
$Oksoko = Join-Path $env:LOCALAPPDATA 'oksoko\bin\oksoko.cmd'
& $Oksoko update check --refresh
& $Oksoko update apply VERSION --confirm
& $Oksoko --version
```

Paneli veya botu Görev Zamanlayıcı başlatıyorsa (`Install-Oksoko.cmd`, `-OpenPanel` veya `-InstallServices`) `update apply` güncellemeyi reddeder, çünkü bu görevler eski sürümü çalıştırmaya devam ederdi. Kurulu kaynaktan `scripts\uninstall.ps1 -RemoveServices`, ardından yeni sürümün kurucusunu çalıştırın. Verileriniz korunur.

Güncelleme uygulandığında doğrulanmış kaynak ve `previous-wrapper.cmd` dosyası `%LOCALAPPDATA%\oksoko\updates` altında tutulur. Kaydedilen sarmalayıcıyı geri yüklemek için Oksoko oturumlarını durdurun, önceki kaynağı erişilebilir tutun ve güncelleme sırasında gösterilen yedek yolunu kullanın. Yedeği etkin sarmalayıcının yanına kopyalayıp etkin sarmalayıcıyı tek işlemde değiştirin:

```powershell
$Backup = 'C:\path\from\update-output\previous-wrapper.cmd'
$Staged = Join-Path (Split-Path $Oksoko) ([IO.Path]::GetRandomFileName())
[IO.File]::Copy($Backup, $Staged)
[IO.File]::Replace($Staged, $Oksoko, [NullString]::Value)
& $Oksoko --version
```

Paket kurulumlarında ilgili paket yöneticisini kullanın. Belirli bir sürüm dizinine bağlı süreçlerde operatörün hizmet dağıtım yöntemini izleyin. Etkin işlerin bitmesini bekleyin, tutarlı bir durum yedeği alın ve hizmeti yeniden başlattıktan sonra doğrulayın. Yerel MCP veya ACP oturumlarında aynı istek kimliğiyle özgün isteği göndermeden önce yeniden bağlanıp çalışan sürümü doğrulayın.

### Eski bir CLI’dan ilk güncelleme

Kurulu `oksoko` yerleşik güncelleyiciden daha eskiyse, incelenmiş resmî bir sürümün çalışma dizinindeki yardımcı aracı kullanın. Kurulu çalıştırılabilir dosyayı PATH üzerinde tutun:

```bash
python3 -I -B /path/to/reviewed-release/scripts/update_from_legacy.py check
python3 -I -B /path/to/reviewed-release/scripts/update_from_legacy.py apply VERSION --confirm
```

Denetim, kurulu CLI’ı resmî kararlı sürümle karşılaştırır. Yardımcı aracın çalışma dizinindeki sürümü esas almaz. Kullanıcıya ait yerel kaynak sarmalayıcısına güncelleme uygulanabilir. İşi başlatan istemci, güncellemeyi uygulamadan önce mevcut sohbette onay istemeli ve bekleyen işi devretmeden önce yeniden bağlanmalıdır.

## Yerel CLI’larla dosyaları değiştirmeden MCP entegrasyonu

Seçilen yerel profile kaydetmeden önce projeye bağlı salt okunur MCP kaydını inceleyin. Çıktıdaki etiketler varsayılan konumları gösterir.

```bash
oksoko --project "$PROJECT" --json integrate --dry-run
```

Kurulum veya yükseltme sırasında varsayılan ve kayıtlı profillerin Skill ve MCP kayıtlarını denetleyin. Onaylamadan önce değişiklikleri `--apply` ile önizleyin.

```bash
oksoko integrate --audit
oksoko integrate --apply --profiles codex --mode multi_project_readonly
oksoko integrate --apply --profiles codex --mode multi_project_readonly --confirm
```

İstemci seçmek için `--profiles`, `skill_only`, `multi_project_readonly` veya `multi_project_workflows` kipini seçmek için `--mode` kullanın. Varsayılan ayarlar bulunan tüm profilleri seçer ve sahibine bağlı iş akışı kipini açar. Seçilen bir dosya engellenirse varsayılan uygulama işleminin tamamı durur (fail-closed). Uygun profillerle devam etmek için `oksoko integrate --apply --profiles claude codex --mode multi_project_readonly --skip-blocked` ile önizleyip `oksoko integrate --apply --profiles claude codex --mode multi_project_readonly --skip-blocked --confirm` ile onaylayın. Skill veya MCP dosyası engellenen bir profilin tüm güncellemeleri atlanır. Engellenen bir `owner_key` hiçbir zaman atlanmaz. Yedek kimliğini saklayın. `oksoko integrate --rollback <id>` ile geri almayı önizleyebilir ve `oksoko integrate --rollback <id> --confirm` ile onaylayabilirsiniz. Entegrasyon geri alma işlemi istemci ayarlarını geri yükler ancak değişmeyen başvuruların geçerli kalması için mevcut ortak dış sahip anahtarını özel yolunda bilerek korur; tanınan etkin başvurular ya da eksik/değiştirilmiş sahip anahtarı geri almayı yine engeller. Değişiklikleri uyguladıktan sonra istemciyi yeniden bağlayın ve araçları bulduğunu doğrulayın.

<a name="v075-sürümünden-yükseltme"></a>
<a name="v03x-sürümünden-yükseltme-ve-geri-alma"></a>
<a name="v030dan-yükseltme-ve-geri-alma"></a>
<a name="v020dan-yükseltme-ve-geri-alma"></a>
<a name="v010dan-yükseltme-ve-geri-alma"></a>

## Yükseltme ve geri alma (şema geçişleri)

| Başlangıç sürümü | Ana SQLite şeması | v0.8.12’da ilk yazılabilir açılış |
|---|---|---|
| v0.1.0 | şema 1 | Şema 9’a geçer |
| v0.2.0 ve v0.3.0 | şema 2 | Şema 9’a geçer |
| v0.3.1 | şema 5 | Şema 9’a geçer |
| v0.7.5 | şema 7 | Şema 9’a geçer |
| v0.7.6 | şema 8 | Şema 9’a geçer |
| v0.7.7–v0.8.12 | şema 9 | Şema 9’u korur |

1. **Yedekleyin.** Etkin işlerin bitmesini bekleyin. Paneli, botu, kuyruk çalıştırıcılarını ve MCP ile ACP oturumlarını durdurun. Eski sürümde `oksoko paths` ile yapılandırma, veri ve durum köklerini bulun. Önceki kaynağın veya paketin tam sürümünü saklayın. Panel geçmişi, özel bellek ve saklanan teslimatlar dahil bu dizinleri yedekleyin. Tutarlı SQLite yedekleri alın. SQLite yedekleme API’sini kullanabilir veya Oksoko dururken her veritabanını yardımcı dosyalarıyla birlikte kopyalayabilirsiniz.
2. **Kurun ve doğrulayın.** İncelenmiş ayrı bir çalışma dizininden veya paketten kurun. `oksoko --version` çıktısının `0.8.12` olduğunu doğrulayın. İlk yazılabilir açılıştan sonra veritabanı bütünlüğünü, proje ve görev sayılarını, yakın geçmişi ve saklanan teslimatları kontrol edin. Hizmetleri yeniden başlattıktan sonra çalışmaya dönmeden önce düzgün çalıştıklarını doğrulayın.
3. **Geri alın.** Yeni sürümün süreçlerini durdurun ve sonradan inceleyebilmek için durumunu ayrı saklayın. Özgün kök dizinleri ve sahiplik işaretlerini yerinde tutarak yükseltme öncesi eşleşen yedeği özgün konumlara geri yükleyin. Önceki sürümün aynısını yeniden kurup sürümü, proje durumunu ve görev geçmişini doğrulayın. Eski sürümler daha yeni bir şemayı reddedebilir. Bu yüzden yalnızca sarmalayıcıyı geri yüklemek şema geçişini geri almaz.

## Kaldırma

```bash
./scripts/uninstall.sh
```

Bu işlem `~/.local/bin/oksoko` dosyasını kaldırır. Linux’ta kurulan uygulama menüsü başlatıcısını kaldırır. Kullanıcıya özel panel hizmetini durdurur, devre dışı bırakır ve kaldırır. macOS’ta varsa Oksoko panelinin LaunchAgent kaydını bellekten çıkarır ve kaldırır. Projelerinize, `devam.md` dosyalarınıza ve mevcut yapay zekâ CLI yapılandırmalarına dokunulmaz. Oturumları durdurduktan sonra `oksoko paths` ve `./scripts/uninstall.sh --purge-state --dry-run` ile çözümlenen kaldırma planını inceleyin. Açıkça istenen temizleme işlemi yalnızca sahipliği ve kullanılmadığı doğrulanabilen durum verilerini kaldırır. Önceden var olan veya farklı içerikleri barındıran kökler, dolu durum dizinleri ve saklanan işler korunur.

Windows’ta kullanıcıya özel sarmalayıcıyı kaldırmak için incelenmiş bir çalışma dizininden `.\scripts\uninstall.ps1` çalıştırın. Kullanılmadığı doğrulanan durumu önce incelemek, sonra kaldırmak için oturumları durdurup şunları çalıştırın:

```powershell
.\scripts\uninstall.ps1 -PurgeState -DryRun
.\scripts\uninstall.ps1 -PurgeState
```

Deneme çalıştırmasında sarmalayıcı yerinde kalır. Güncelleme kaynakları ve geri alma kopyaları çalışma zamanı durumundan ayrı saklanır.
