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

[External Director pilotu](design/EXTERNAL_DIRECTOR.md#linux-pilotunun-sonuçları) önceki doğrulama sonuçlarını belgeler. v0.7.10 doğrulama kapsamı [bilinen sınırlamalar](../KNOWN_LIMITATIONS.md#v0710-doğrulama-kapsamı) belgesinde açıklanır. Yerel v0.7.11 adayı SQLite şema 9 kullanır. Doğrulama kapsamı [bilinen sınırlamalar](../KNOWN_LIMITATIONS.md#v0711-doğrulama-kapsamı) belgesinde yer alır. Özellik geliştirme ve kararlılık çalışmaları bittikten sonra toplu ve bağımsız doğrulama planlanıyor.

Aynı adımları izleyen iki dilli kurulum süreci için [yapay zekâ destekli kurulum kılavuzuna](../../../AI_INSTALL.md) bakın.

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

Kurulum sırasında diğer sağlayıcıları inceleyebilir, Oksoko’nun CLI’ı mı yoksa yalnızca Antigravity masaüstü uygulamasını mı bulduğunu görebilirsiniz. İsteğe bağlı sağlayıcıları atlayıp doğruladığınız sağlayıcıyla başlayabilirsiniz.

## macOS’ta çift tıklayarak kurulum

İncelenmiş bir sürümü veya kaynak çalışma dizinini kalıcı olarak kullanacağınız bir klasöre çıkarın. Apple Silicon ve Intel cihazlarda Finder’dan `Install-Oksoko.command` dosyasına çift tıklayın. Arşivde dosyanın çalıştırma izni kaybolmuşsa o klasörde `chmod +x Install-Oksoko.command` çalıştırıp yeniden çift tıklayın.

Kurucu PATH üzerinde, standart Homebrew konumlarında ve Python.org çatısında Python 3.11 veya üzerini arar. Python gerekiyorsa ve Homebrew varsa `brew install python@3.12` komutunu çalıştırmadan önce onay ister. Python hâlâ eksikse indirip kurucuyu yeniden çalıştırın. [macOS için Python](https://www.python.org/downloads/macos/)

Başlatıcı, yönetici ayrıcalığı gerektirmeden `~/.local/bin/oksoko` dosyasını kurar ve oturumunuz için `~/Library/LaunchAgents/io.oksoko.panel.plist` kaydını oluşturur. Hizmet paneli `127.0.0.1:8765` adresinde çalışır tutar. Kurucu paneli tarayıcınızda oturumunuz açık olarak açar. Tekrar açmak için `~/.local/bin/oksoko web open` kullanın. Bu komut gerektiğinde LaunchAgent’ı başlatır. Hizmet kullanılamıyorsa paneli ön planda sunabilir.

**Ajanlar & Kota** bölümünde eksik Claude Code veya Codex kartından **Kur** seçeneğini seçin. Onaylamadan önce Homebrew cask paketini, yayımcıyı ve komutu inceleyebilirsiniz. Homebrew yoksa veya Antigravity CLI gerekiyorsa panel, sağlayıcının kurulum sayfasına bağlantı verir. [Claude Code cask paketi](https://formulae.brew.sh/cask/claude-code) · [Codex cask paketi](https://formulae.brew.sh/cask/codex) · [Antigravity CLI](https://antigravity.google/download#antigravity-cli)

## Linux ve macOS’ta kullanıcıya özel kurulum (`sudo` gerekmez)

```bash
cd /path/to/oksoko
./scripts/install.sh
```

`install.sh` tekrar çalıştırıldığında aynı sonucu verir. Şu işlemleri yapar:
- `~/.local/bin/oksoko` konumunda `src/oksoko` dizinine yönlendiren hafif bir sarmalayıcı oluşturur. Python 3.11+ yorumlayıcısının mutlak yolunu sabitler.
- `PlatformAdapter` ile işletim sistemine uygun dizinleri oluşturur (Linux’ta XDG, macOS’ta `~/Library/Application Support/oksoko` ve `~/Library/Logs/oksoko`). Oksoko’nun oluşturduğu dizinlerde izin `0700` olur. Mevcut dizin izinleri korunur.
- `~/.claude`, `~/.codex`, `~/.gemini`, systemd/launchd hizmetleri, Tailscale veya başka herhangi bir projede değişiklik **yapmaz**.

Kurulumu doğrulayın:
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

Windows’ta Git for Windows’u PATH üzerinden erişilebilir kılın ve kurulu sarmalayıcıyla çalıştırın:

```powershell
$Oksoko = Join-Path $env:LOCALAPPDATA 'oksoko\bin\oksoko.cmd'
& $Oksoko update check --refresh
& $Oksoko update apply VERSION --confirm
& $Oksoko --version
```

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

CLI dosyalarını değiştirmeden kullanılacak yapılandırma parçasını inceleyin:
```bash
oksoko integrate --dry-run
```

## v0.7.5 sürümünden yükseltme

Etkin görevlerin bitmesini bekleyip hizmetleri durdurun. `oksoko paths` ile gösterilen dizinleri ve önceki sürümü saklayın. Durum ve bellek veritabanlarının tutarlı SQLite yedeklerini alın. İlk yazılabilir açılışta kampanya kayıtları için şema 7’den şema 9’e geçilir. Veritabanı bütünlüğünü, proje ve görev sayılarını ve hizmetleri kontrol edin. Geri dönüş için hizmetleri durdurun, yeni durumu ayrı saklayın, şema 7 yedeğini geri yükleyin ve v0.7.5’i yeniden kurun. Eski sürüm şema 9’i reddeder.

## v0.3.x sürümünden yükseltme ve geri alma

1. Paneli, botu, kuyruk, MCP ve ACP süreçlerini durdurun. Yönetilen işlerin bitmesini bekleyin. `oksoko paths` ile yapılandırma, veri ve durum dizinlerini bulun. Ana SQLite veritabanının tutarlı bir yedeğini alın. Panel geçmişini, özel belleği ve saklanan teslimatları yedekle birlikte tutun. Önceki kaynağın veya paketin tam olarak aynı sürümünü erişilebilir tutun.
2. v0.7.8’i ayrı ve incelenmiş bir çalışma dizininden veya paketten kurun. `oksoko --version` çıktısında `0.7.8` yazdığını doğrulayın. Durum ilk kez yazılabilir açıldığında ana veritabanı şema 2’den (v0.3.0) veya şema 5’ten (v0.3.1) şema 9’e geçirilir. Hizmetleri yeniden başlatmadan önce kayıtlı projeleri, son görevleri ve saklanan teslimatları doğrulayın.
3. Geri almak için v0.7.8’i durdurun ve durumunun ayrı bir kopyasını saklayın. Yükseltme öncesi anlık görüntüyü özgün durum dizinlerine geri yükleyin. Kök dizinleri ve sahiplik işaretlerini koruyun. Tam olarak eski v0.3.x sürümünü yeniden kurup sürümü, proje durumunu ve görev geçmişini doğrulayın. Eski sürüm şema 9’i reddettiği için yükseltme öncesinden eşleşen durum verilerine ihtiyaç duyar.

## v0.3.0’dan yükseltme ve geri alma

Oksoko hizmetlerini, kuyruk çalıştırıcılarını ve MCP süreçlerini durdurun. `oksoko paths` ile yapılandırma, veri ve durum dizinlerini bulun. Bu dizinleri, panel geçmişini ve saklanan teslimatları yedekleyin. Ana veritabanı için tutarlı bir SQLite yedeği kullanın. v0.3.0 kurulumunun aynı kopyasını erişilebilir tutun.

v0.3.1’i ayrı bir çalışma dizininden kurun. Ana veritabanını şema 2’den şema 5’e geçirir. Çalışmaya dönmeden önce sürümü doğrulayın, projelerinizi ve son görevleri inceleyin. Yerel geçiş denemesinde bir kayıtlı proje ve tamamlanmış iki yapay görev, yükseltme ve geri alma boyunca korundu.

Geri almak için v0.3.1’i durdurun, durumunu ayrı bir yerde saklayın ve v0.3.0 yedeğini özgün durum dizinlerine geri yükleyin. v0.3.0’ı yeniden kurup proje ve görev kayıtlarını denetleyin. v0.3.0 şema 5’i algılayıp açmayı reddeder. Bu yüzden yedeği geri yüklemek geri alma işleminin parçasıdır.

## v0.2.0’dan yükseltme ve geri alma

Çalışan Oksoko hizmetlerini durdurun. Saklanan teslimatlar dahil mevcut yapılandırma, veri ve durum dizinlerini yedekleyin. Ana veritabanı için tutarlı bir SQLite yedeği kullanın. v0.2.0 kurulumunun aynı kopyasını erişilebilir tutun.

v0.3.0’ı ayrı bir çalışma dizininden veya wheel paketinden kurup `oksoko --version` çıktısını denetleyin. Projelerinizin, son görevlerin ve saklanan teslimatların hâlâ erişilebilir olduğunu doğrulayın. Ana veritabanı her iki sürümde de şema 2’yi kullanır. v0.3 paneli sohbet ve iş geçmişini ayrı tutar.

Geri almak için v0.3.0’ı durdurup durumunu ayrı bir yere kaydedin. Ardından yükseltme öncesi yedeği özgün yollara geri yükleyin. v0.2.0’ı yeniden kurup geri yüklenen proje durumunu doğrulayın. Önceki yedeği yüklemek verilerin o zamanki görünümünü de geri getirir.

## v0.1.0’dan yükseltme ve geri alma

Yükseltmeden veya durumu geri yüklemeden önce botu, yönetilen oturumları ve yerel MCP sunucularını durdurun. `oksoko paths` ile yapılandırma, veri ve durum dizinlerini bulun. Saklanan teslimatlar dahil bu dizinleri yedekleyin ve v0.1.0’ın aynı çalışma dizinini erişilebilir tutun. SQLite yedekleme API’siyle `state.db` dosyasının tutarlı bir yedeğini alın veya Oksoko dururken veritabanıyla tüm yardımcı dosyalarını birlikte kopyalayın.

v0.2.0’ı ayrı ve incelenmiş bir çalışma dizininden kurun. Ana veritabanını şema 1’den şema 2’ye yükseltir. `oksoko --version` çıktısını doğrulayın. Mevcut projelerin, görevlerin ve teslimatların listelendiğini denetleyin.

Geri almak için v0.2.0’ı durdurun ve durumunu ayrı bir yedekte saklayın. Böylece yükseltmeden sonra oluşturulan işleri ileride inceleyebilirsiniz. Yükseltme öncesi yedeği özgün yollara geri yüklerken özgün durum dizinlerini yerinde bırakın. Sahiplik işaretleri bu dizinlerin kimliklerine bağlıdır. Veritabanını tutarlı bir anlık görüntü olarak geri yükleyin. v0.1.0’ın aynı çalışma dizininden yeniden kurup sürümü ve kayıtlı bir projenin durumunu doğrulayın. v0.1.0 şema 2 veritabanını reddettiği için yalnızca sarmalayıcıyı yeniden kurmak geçişi geri almaz.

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
