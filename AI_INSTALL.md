# AI-Assisted Installation · Yapay zekâ destekli kurulum

[English](#english) · [Türkçe](#türkçe)

## English

Use the language of the current conversation for questions, explanations, and results. Run the local checks yourself and tell the user what you found in plain language. This guide uses the user-local Oksoko installer on Linux, macOS, and Windows. Report attempted steps as `PASS`, `FAIL` or `BLOCKED`, with the exit status or reason. Stop the affected step on an unexpected result. A skipped or blocked optional client can be left out while setup continues with an approved client that works.

### 1. Confirm the source and check the host

- If given a repository URL and an installation request, use the supplied GitHub HTTPS URL only. Choose a new absolute directory that will stay in place, then use `GIT_TERMINAL_PROMPT=0 git clone -- "$REPOSITORY_URL" "$SOURCE"`. Stop on authentication failure and ask before using an account. Record `git -C "$SOURCE" rev-parse HEAD` and inspect the bundled installer before executing it. If already given an approved local checkout or extracted audit archive, use its absolute path. Confirm the requested commit or archive SHA-256 before using it. Keep this directory in place because the installed wrapper loads its source from there.
- If the user specifies a release tag or supplies a GitHub release page, use the repository URL to clone and check out the requested tag before installing. Confirm that `HEAD` matches the tag's commit and that the installed version matches the release.
- On Linux and macOS, run `uname -s`, `uname -m`, and `python3 --version`. Check that Python is at least 3.11 with `python3 -c 'import sys; raise SystemExit(sys.version_info < (3, 11))'`. On Windows, use the [PowerShell steps](#windows-powershell) for installation and offline verification. Linux uses the user's XDG directories by default. macOS uses the corresponding directories under `~/Library` unless XDG or `OKSOKO_HOME` overrides them. Installation pins the absolute Python interpreter that passed the version check. Run the installer again if that executable moves. Git is needed for Git workspaces and write-worker delivery. The offline CHAT check below can run without Git.
- If Python is missing or older than 3.11, say what you found and pause Oksoko installation. First look for a compatible Python already installed. On Linux and macOS, make it available as `python3` for the installer shell. On Windows, the PowerShell installer checks PATH and registered Python installations. If a compatible version is unavailable, propose the platform's supported Python distribution. On Windows, choose a current-user installation and keep system Python in place. [Official Python downloads](https://www.python.org/downloads/)
- Show the proposed install command or installer, source, and destination, and get explicit approval before installing Python. Administrator actions and system package changes require explicit approval. The Oksoko installer itself runs as the current user. If device policy or file permissions block a step, explain which step and path are blocked and stop it. Continue with any permitted setup using an existing client. A symlinked HOME or override ancestor is supported. Keep the final Oksoko state and delivery directories as real directories.

### 2. Find command-line clients and offer account choices

1. Detect local clients without launching them. Run `PYTHONPATH="$SOURCE/src" python3 -B -m oksoko --json setup check` before installing, or `oksoko --json setup check` using the installed wrapper. It looks on PATH and in the providers' `~/.local/bin` launcher locations on Linux and macOS. If Python or this command is unavailable, use the shell check below. Report what is present and what would require an installation. An Antigravity IDE installation or IDE sign-in alone leaves managed Antigravity unavailable. For that, Oksoko needs the official `agy` CLI, a permitted profile, a Git project, and passing usage and credit checks.
2. Ask once which accounts the user wants to connect, including accounts for clients that are missing. For example, “Which accounts would you like Oksoko to use? We can check the client you're using now, add Claude Code, Codex, or Antigravity if you have an account, or skip any of these for now.” Use the actual detection results to describe those choices. If the user skips, continue with the approved current client if available, or do the offline Oksoko setup. Leave skipped clients out of the project.
3. For a selected missing client, show the provider's supported installation method for the OS and architecture, the command or installer, and where it will install. Wait for explicit approval before downloading or installing it. If the supported method is unavailable or permissions block it, report the reason, skip that client, and continue with the approved clients that work. After an approved install, repeat detection and check the CLI's `--version`. A successful version check establishes that the CLI starts. Verify its account separately in step 4. [Claude Code setup](https://code.claude.com/docs/en/setup) · [Codex CLI](https://developers.openai.com/codex/cli/) · [Google Antigravity](https://antigravity.google/)

```bash
for agent in claude codex agy; do
  if path=$(command -v "$agent") && [ -f "$path" ] && [ -x "$path" ]; then
    printf '%s %s\n' "$agent" "$path"
  elif [ -f "$HOME/.local/bin/$agent" ] && [ -x "$HOME/.local/bin/$agent" ]; then
    printf '%s %s\n' "$agent" "$HOME/.local/bin/$agent"
  else
    printf '%s not found on PATH or in ~/.local/bin\n' "$agent"
  fi
done
```

### 3. Install Oksoko and verify offline

Set `SOURCE` to the approved absolute directory. Run the installer once. If it refuses because `$HOME/.local/bin/oksoko` belongs to another program, report the conflict and stop. Keep using the absolute wrapper path so no shell startup file needs editing.

```bash
SOURCE=/absolute/path/to/approved/oksoko
bash "$SOURCE/scripts/install.sh"
OKSOKO="$HOME/.local/bin/oksoko"
"$OKSOKO" --version
"$OKSOKO" --help
```

The version should match the approved source. For the v0.5.3 source, expect `oksoko 0.5.3`. Retain the approved source commit or archive digest. Use a fresh temporary project and Oksoko state for verification.

```bash
CHECK=$(mktemp -d "${TMPDIR:-/tmp}/oksoko-check.XXXXXXXX")
PROJECT="$CHECK/project"
mkdir "$PROJECT"
export OKSOKO_HOME="$CHECK/state"
"$OKSOKO" --project "$PROJECT" --json init --workspace-type general_chat \
  --allow claude,codex --auto-failover off --auto-resume off
"$OKSOKO" --project "$PROJECT" --json status
"$OKSOKO" --project "$PROJECT" --json integrate --dry-run
printf '%s\n' '{"jsonrpc":"2.0","id":1,"method":"initialize"}' \
  '{"jsonrpc":"2.0","id":2,"method":"tools/list"}' |
  "$OKSOKO" --project "$PROJECT" mcp-serve --read-only
```

Run this block in a dedicated shell to keep its state override scoped to verification. Confirm the canonical project, zero tasks, inactive lease, and exactly `oksoko_status`, `oksoko_quota`, `oksoko_trace`, `oksoko_route_explain`, and `oksoko_read_memory` in MCP discovery. Discovery lists tools without calling them. During this offline check use no `run`, `doctor`, `agents`, `quota` or MCP quota calls because those paths may launch provider CLIs or probe accounts. The allowlist above exercises local registration only. For a real project use only provider names explicitly approved by the user.

### 4. Verify sign-in and propose native MCP configuration

1. Use the account choices from step 2 and confirm the intended project and profile. If sign-in is needed, ask for approval and have the user complete it personally through `claude`, `codex login`, or `agy` in a system terminal. Keep passwords, tokens, and OAuth material out of output and chat. For separate accounts, follow the named-profile steps in the [Oksoko skill](skills/oksoko/SKILL.md).
2. Check that the intended profile is signed in and ask the user to confirm the active account in the native client. With approval for checks that may contact the provider, select the same profile in the Panel and use **Verify selected profiles** before approving the setup plan. Check each selected profile's result and leave any unavailable or unverified profile out. Repeat verification after a Panel restart or account change. For separately approved live verification, use the subscription with overage disabled and keep paid API fallback disabled. [Live smoke plan](LIVE_SMOKE_TEST_PLAN.md)
3. Ask before creating or changing a real project's Oksoko registration. Use the intended Oksoko state and generate the proposal with `"$OKSOKO" --project "$PROJECT" --json integrate --dry-run`.
4. Show the proposed entry and the exact client profile or file it would affect. Keep the generated absolute command, argument list and environment. The last arguments bind the full project path and read-only mode. When `OKSOKO_HOME` is set, the proposal carries its resolved value for clients that do not inherit the install shell's environment.
5. For Claude Code, propose the generated JSON entry for the selected user or local scope in `~/.claude.json`, or project scope in `.mcp.json`. For Codex, use the generated TOML entry in the selected Codex profile (`~/.codex/config.toml`). For Antigravity, the dry run provides the command for a client with local stdio MCP support (safely wrapping commands containing `=` when environment variables are exported). Applying the exact unmodified read-only Oksoko entry for that project and active state remains compatible with managed Claude/Codex runs. Foreign, writable, tampered, or cross-project MCP entries stay blocked. The read-only MCP preview conveys no managed execution authority. Managed `agy` uses separate project, isolation and billing gates. If the installed client has no supported registration surface, mark that client's step `BLOCKED`.
6. Wait for explicit approval before editing any existing configuration, changing a matching entry, or restarting a client. After approval preserve unrelated entries and a recoverable copy of the original. Show a redacted diff, then verify discovery and project binding. If a reload or native discovery invokes a model or a provider operation, stop and obtain approval for that action first.

For an explicitly approved read-only external delegation or shared workflow, follow the [opt-in local MCP procedure](docs/USAGE.md#5-local-mcp-server-for-native-cli-sessions) and the [Oksoko skill](skills/oksoko/SKILL.md). Check project, owner and worker scope before enabling dispatch.

### Windows PowerShell

Run these commands from the approved source directory. Use the same absolute
wrapper path for offline CLI checks.

```powershell
.\scripts\install.ps1
$Oksoko = Join-Path $env:LOCALAPPDATA 'oksoko\bin\oksoko.cmd'
& $Oksoko --version
& $Oksoko paths
& $Oksoko --json setup check
```

For an approved update, use Git for Windows on PATH and run
`& $Oksoko update check --refresh`, then
`& $Oksoko update apply VERSION --confirm` with the selected version.
Verify with `& $Oksoko --version` and record the rollback path. To install from
a separate approved checkout, run its `scripts\install.ps1`.

Run `.\scripts\uninstall.ps1` for wrapper-only removal. For state removal, stop
sessions, run `.\scripts\uninstall.ps1 -PurgeState -DryRun`, and show the
plan. After explicit approval, run `.\scripts\uninstall.ps1 -PurgeState`.
Follow the Windows rollback instructions if the version check fails. [Windows installation and rollback](docs/INSTALLATION.md#user-local-install-on-windows)

### 5. Update, verify, and uninstall

In a native originating chat, use the [Oksoko skill's pre-dispatch update check](skills/oksoko/SKILL.md#check-for-updates-before-forwarding-work) before reserving or starting a job, including shared workflows. If a newer release is known, ask the operator in that chat and apply only with explicit approval. Keep the intended request ID and reconnect to the new Oksoko process before forwarding the job. Continue immediately if the operator declines, update status is unknown, or the client is unattended.

For an older installed executable without update discovery, load the updated Oksoko skill or use the updater helper from a vetted [official release checkout](https://github.com/oksoko-ai/oksoko/releases). Follow the checkout's helper instructions and target the exact installed executable. Existing CLI, MCP, and ACP paths continue to work on older versions.

- **Update.** Use an approved new checkout or archive in a separate directory. Record the old source and keep it available. Close the affected fixture or approved local sessions, then run `bash "$NEW_SOURCE/scripts/install.sh"`. Repeat the offline check against fresh temporary state before using the update on a real project. Reinstall from the previous approved source if the wrapper check fails. When upgrading from v0.3.x to v0.5.3, back up the existing state before the first writable open. The main database migrates to schema 7. Restore the matching backup before returning to v0.3.x. See [upgrade and rollback](docs/INSTALLATION.md#upgrade-and-rollback-from-v03x).
- **Uninstall.** Run `bash "$SOURCE/scripts/uninstall.sh"` and confirm the managed wrapper at `$HOME/.local/bin/oksoko` is gone. The ordinary uninstall retains Oksoko state, projects and native client configuration. If a native MCP entry was added, show the exact entry to remove and obtain approval before changing that configuration.
- **State removal.** Inspect the resolved directories with `oksoko paths`. Stop sessions, retain any needed backup and run `bash "$SOURCE/scripts/uninstall.sh" --purge-state --dry-run`. Present the plan and obtain explicit approval before running `--purge-state`. Purge accepts only independently verifiable unused state. Existing, mixed or uncertain content stays in place, including database files and populated runtime directories. Keep user projects outside Oksoko's managed state paths. See the [macOS state location and cleanup limitation](KNOWN_LIMITATIONS.md#10-rc9-operating-boundaries).

## Türkçe

Soruları, açıklamaları ve sonuçları sohbetin dilinde yazın. Yerel kontrolleri kendiniz yapın ve bulduklarınızı anlaşılır bir dille anlatın. Bu kılavuz Linux, macOS ve Windows’ta Oksoko’nun kullanıcı düzeyinde çalışan kurulum betiğini kullanır. Denediğiniz her adımı çıkış kodu veya gerekçesiyle `PASS`, `FAIL` ya da `BLOCKED` olarak kaydedin. Beklenmedik bir sonuçta ilgili adımı durdurun. Atlanan veya engellenen isteğe bağlı istemcileri dışarıda bırakıp çalışan ve onaylanmış istemciyle devam edebilirsiniz.

### 1. Kaynağı ve ortamı doğrula

- Yalnızca depo adresi ve kurulum isteği verilmişse kullanıcının paylaştığı GitHub HTTPS adresini kullanın. Kalıcı ve yeni bir mutlak dizine `GIT_TERMINAL_PROMPT=0 git clone -- "$REPOSITORY_URL" "$SOURCE"` ile alın. Kimlik doğrulama gerekirse durup onay isteyin. `git -C "$SOURCE" rev-parse HEAD` çıktısını kaydedin ve kurulum betiğini çalıştırmadan önce inceleyin. Onaylı checkout veya açılmış denetim arşivi hazırsa onun mutlak yolunu kullanın. Başlamadan önce istenen commit’i veya arşiv SHA-256 özetini karşılaştırın. Kurulan komut bu konumdaki kaynak dosyalarını kullandığı için dizini yerinde tutun.
- Kullanıcı bir sürüm etiketi veya GitHub sürüm sayfası paylaşırsa depoyu klonlayın ve kurulumdan önce belirtilen etikete geçin. `HEAD` ile etiketin commit’ini ve kurulum sonrası sürüm numarasını doğrulayın.
- Linux ve macOS’ta `uname -s`, `uname -m` ve `python3 --version` ile platformu ve Python’u kontrol edin. Yukarıdaki Python kontrol komutu en az 3.11 gerektirir. Windows kurulumu ve çevrimdışı doğrulama için [PowerShell adımlarını](#windows-powershell-1) izleyin. Linux varsayılan olarak kullanıcının XDG dizinlerini, macOS ise XDG veya `OKSOKO_HOME` ile değiştirilmedikçe `~/Library` altındaki dizinleri kullanır. Kurulum, sürüm denetimini geçen Python yorumlayıcısının mutlak yolunu kaydeder. Yürütülebilir dosya taşınırsa kurulum betiğini yeniden çalıştırın. Git çalışma alanları ve yazma yetkili worker teslimatları için Git gerekir. Çevrimdışı CHAT kontrolü Git olmadan yapılabilir.
- Python yoksa veya sürümü 3.11’den eskiyse ne bulduğunuzu söyleyin ve Oksoko kurulumunu bekletin. Önce cihazda uygun bir Python sürümü arayın. Linux ve macOS’ta kurulum kabuğunda `python3` olarak erişilebilir olmasını sağlayın. Windows’ta PowerShell betiği PATH’i ve kayıtlı Python kurulumlarını denetler. Uygun sürüm yoksa işletim sisteminin desteklediği Python dağıtımını önerin. Windows’ta mevcut sistem Python’unu koruyup yalnızca geçerli kullanıcı için kurulum yapın. [Resmî Python indirmeleri](https://www.python.org/downloads/)
- Python kurmadan önce önerilen komutu veya kurucuyu, kaynağını ve kurulum konumunu gösterip açık onay alın. Yönetici işlemleri ve sistem paketi değişiklikleri açık onay gerektirir. Oksoko betiği mevcut kullanıcıyla çalışır. Cihaz politikası veya dosya izinleri engel olursa hangi adımın ve yolun etkilendiğini açıklayıp o adımı durdurun. Mevcut istemciyle izin verilen adımlara devam edin. HOME veya durum yolu için sembolik bağlantılı üst dizinler kullanılabilir. Oksoko durum ve teslimat dizinleri gerçek dizin olarak kalmalıdır.

### 2. Komut satırı istemcilerini bul ve hesap seçeneklerini sun

1. Yerel istemcileri açmadan tespit edin. Oksoko kurulumundan önce `PYTHONPATH="$SOURCE/src" python3 -B -m oksoko --json setup check`, kurulumdan sonra kurulu komutla `oksoko --json setup check` çalıştırın. Komut, Linux ve macOS’ta PATH ve sağlayıcıların `~/.local/bin` konumlarına bakar. Python veya bu komut yoksa yukarıdaki kabuk döngüsünü kullanın. Bulunan ve kurulum gerektiren istemcileri belirtin. Yalnızca Antigravity IDE’nin kurulu olması veya IDE’de oturum açılmış olmasıyla Oksoko görev çalıştıramaz. Bunun için resmî `agy` komut satırı istemcisi, izinli profil, Git projesi ve başarılı kullanım ve kredi kontrolleri gerekir.
2. İstemcisi eksik olanlar dahil, kullanıcının hangi hesapları bağlamak istediğini bir kez sorun. Örneğin “Oksoko hangi hesaplarınızı kullansın? Şu an kullandığınız istemciyi kontrol edebiliriz. Hesabınız varsa Claude Code, Codex veya Antigravity ekleyebilir ya da bunları şimdilik atlayabiliriz.” Seçenekleri cihazda bulduklarınıza göre açıklayın. Kullanıcı atlarsa, varsa onaylı mevcut istemciyle devam edin veya Oksoko’yu çevrimdışı kurun. Atlanan istemcileri projeye eklemeyin.
3. Seçilen istemci eksikse sağlayıcının işletim sistemi ve işlemci için desteklediği kurulum yolunu, komutu veya kurucuyu ve hedef konumu gösterin. İndirmeden veya kurmadan önce açık onay bekleyin. Desteklenen yöntem yoksa veya izinler engel olursa gerekçeyi açıklayıp o istemciyi atlayın ve çalışan onaylı istemcilerle devam edin. Onaylı kurulumdan sonra istemciyi yeniden arayın ve `--version` ile açıldığını kontrol edin. Hesabı 4. adımda ayrıca doğrulayın. [Claude Code kurulumu](https://code.claude.com/docs/en/setup) · [Codex CLI](https://developers.openai.com/codex/cli/) · [Google Antigravity](https://antigravity.google/)

### 3. Oksoko’yu kur ve çevrimdışı doğrula

1. Yukarıdaki kurulum bloğunda `SOURCE` değişkenine onaylı mutlak yolu verin. Kurucu `$HOME/.local/bin/oksoko` üzerinde başka bir programa ait dosya nedeniyle durursa çakışmayı bildirin. Mutlak komut yolunu kullanın ve kabuk başlangıç dosyalarını değiştirmeyin.
2. `--version` ve `--help` sonucunu kontrol edin. v0.5.3 kaynağı için `oksoko 0.5.3` beklenir. Onaylı kaynak commit’ini veya arşiv özetini kaydedin.
3. Yeni bir kabukta yukarıdaki geçici proje ve izole durum bloğunu çalıştırın. Proje yolunu, boş görev listesini, etkin lease olmamasını ve MCP keşfinde `oksoko_status`, `oksoko_quota`, `oksoko_trace`, `oksoko_route_explain` ve `oksoko_read_memory` araçlarını doğrulayın. Araç keşfi bu araçları çağırmaz. Sağlayıcı CLI’larını başlatabilecek `run`, `doctor`, `agents`, `quota` ve MCP kota çağrılarını çevrimdışı kontrolde kullanmayın. Gerçek projede yalnızca kullanıcının onayladığı sağlayıcıları kaydedin.

### 4. Oturumu doğrula ve yerel MCP yapılandırmasını öner

1. İkinci adımda seçilen hesapları kullanın ve hedef proje ile profili teyit edin. Oturum açmak gerekiyorsa onay isteyin. Kullanıcının sistem terminalinde `claude`, `codex login` veya `agy` ile bizzat giriş yapmasını sağlayın. Parola, token ve OAuth verilerini çıktıya veya sohbete taşımayın. Ayrı hesaplar için [Oksoko skill’indeki](skills/oksoko/SKILL.md) adlandırılmış profil adımlarını izleyin.
2. Hedef profilde oturumun açık olduğunu kontrol edin ve kullanıcıdan etkin hesabı istemcide teyit etmesini isteyin. Sağlayıcıya bağlanabilecek kontroller için onay aldıktan sonra Panelde aynı profili seçip kurulum planını onaylamadan önce **Seçili profilleri doğrula** düğmesini kullanın. Her seçili profilin sonucunu kontrol edin ve erişilemeyen veya doğrulanamayan profilleri dışarıda bırakın. Panel yeniden açılırsa veya hesap değişirse doğrulamayı tekrarlayın. Ayrıca onaylanan canlı doğrulamada abonelik kullanın, aşım ücretlerini ve ücretli API’ye geri dönüşü kapalı tutun. [Canlı doğrulama planı](LIVE_SMOKE_TEST_PLAN.md)
3. Gerçek proje kaydını oluşturmadan veya değiştirmeden önce onay isteyin. Hedef Oksoko durumuyla `"$OKSOKO" --project "$PROJECT" --json integrate --dry-run` çalıştırın.
4. Önerilen girdiyi ve etkilenecek kesin profil ya da dosyayı gösterin. Üretilen mutlak komutu, argüman listesini ve ortamı koruyun. Son argümanlar projenin mutlak yolunu ve salt okunur kipi belirler. `OKSOKO_HOME` ayarlanmışsa teklif, kurulum kabuğunun ortamını devralmayan istemciler için çözümlenmiş değeri taşır.
5. Claude Code için JSON girdisini, seçilen kullanıcı veya yerel kapsamda `~/.claude.json` ya da proje kapsamında `.mcp.json` için önerin. Codex için seçilen profilde TOML girdisini (`~/.codex/config.toml`) kullanın. Antigravity için dry-run yerel stdio komutunu verir (ortam değişkeni varken `=` içeren yolları güvenli biçimde sarar). İlgili proje ve etkin durum için değiştirilmemiş salt okunur Oksoko girdisinin uygulanması yönetilen Claude/Codex çalıştırmalarıyla uyumludur. Yabancı, yazılabilir, kurcalanmış veya çapraz proje MCP girdileri engellenmeye devam eder. Salt okunur MCP önizlemesi yönetilen görev yetkisi vermez. Yönetilen `agy` çalıştırmaları proje, izolasyon ve faturalama kontrollerinden geçer. Kurulu istemci sürümünde desteklenen bir kayıt yolu yoksa adımı `BLOCKED` olarak kaydedin.
6. Mevcut yapılandırmayı veya aynı adlı girdiyi değiştirmeden ve istemciyi yeniden başlatmadan önce açık onay bekleyin. Onaydan sonra diğer girdileri ve geri yüklenebilir önceki kopyayı koruyun. Maskelenmiş farkı, araç keşfini ve proje bağını doğrulayın. İstemci bir model veya sağlayıcı çağrısı gerektiriyorsa o işlem için ayrıca onay isteyin.

Salt okunur görev devri veya ortak çalışma modları açıkça onaylandığında [yerel MCP kurulumunu](docs/USAGE.md#5-local-mcp-server-for-native-cli-sessions) ve [Oksoko skill’ini](skills/oksoko/SKILL.md) izleyin. Gönderimi açmadan önce proje, iş sahibi ve çalışacak profilin kapsamını doğrulayın.

### Windows PowerShell

Onaylı kaynak dizininde `.\scripts\install.ps1` çalıştırın.
`$Oksoko = Join-Path $env:LOCALAPPDATA 'oksoko\bin\oksoko.cmd'` ile tam yolu
belirleyip `& $Oksoko --version`, `& $Oksoko paths` ve
`& $Oksoko --json setup check` komutlarını çalıştırın.

Onaylı güncelleme için Git for Windows PATH’teyken
`& $Oksoko update check --refresh` çalıştırın. Seçilen sürümü
`& $Oksoko update apply VERSION --confirm` ile kurun.
`& $Oksoko --version` ile sürümü doğrulayın ve geri alma yolunu kaydedin.
Ayrı bir onaylı kaynaktan kurmak için o dizindeki `scripts\install.ps1`
betiğini çalıştırın.

Komutu kaldırmak için `.\scripts\uninstall.ps1` çalıştırın. Durumu
kaldırmak için oturumları durdurun ve `.\scripts\uninstall.ps1 -PurgeState -DryRun`
ile planı gösterin. Açık onaydan sonra `.\scripts\uninstall.ps1 -PurgeState`
çalıştırın. Sürüm kontrolü başarısız olursa Windows geri alma adımlarını izleyin. [Windows kurulumu ve geri alma](docs/INSTALLATION.md#user-local-install-on-windows)

### 5. Güncelle, doğrula ve kaldır

Yerel istemcide bir işi ayırmadan veya başlatmadan önce, ortak çalışma işleri dahil, [Oksoko skill’indeki güncelleme kontrolünü](skills/oksoko/SKILL.md#check-for-updates-before-forwarding-work) kullanın. Yeni bir sürüm biliniyorsa aynı sohbette operatöre sorun ve yalnızca açık onayla uygulayın. İstek kimliğini koruyun ve işi iletmeden önce yeni Oksoko sürecine bağlanın. Operatör reddederse, sürüm durumu bilinmiyorsa veya istemci gözetimsiz çalışıyorsa hemen devam edin.

Eski kurulu komut güncelleme keşfi sunmuyorsa güncel Oksoko skill’ini yükleyin veya doğrulanmış [resmî sürüm kaynağındaki](https://github.com/oksoko-ai/oksoko/releases) yardımcıyı kendi yönergelerine göre tam kurulu komut yolunu hedefleyerek kullanın. Eski sürümlerde mevcut CLI, MCP ve ACP işleyişi devam eder.

- **Güncelleme.** Yeni onaylı kaynağı ayrı bir dizine açın. Önceki kaynağı kaydedin ve saklayın. Etkilenen oturumları kapattıktan sonra `bash "$NEW_SOURCE/scripts/install.sh"` çalıştırın. Gerçek projeye geçmeden önce yeni geçici durum diziniyle çevrimdışı doğrulamayı tekrarlayın. Komut doğrulanamazsa önceki onaylı kaynaktan yeniden kurun. v0.3.x’ten v0.5.3’ye geçerken ilk yazılabilir açılıştan önce durumu yedekleyin. Ana veritabanı şema 7’ye geçer. v0.3.x’e dönmeden önce o sürümün yedeğini geri yükleyin. [Güncelleme ve geri alma adımlarına](docs/INSTALLATION.md#upgrade-and-rollback-from-v03x) bakın.
- **Kaldırma.** `bash "$SOURCE/scripts/uninstall.sh"` çalıştırın ve yönetilen `$HOME/.local/bin/oksoko` dosyasının kaldırıldığını doğrulayın. Varsayılan kaldırma durumu, projeleri ve istemci ayarlarını korur. Eklenmiş MCP girdisini kaldırmak için tam girdiyi gösterip ayrıca onay isteyin.
- **Durumu silme.** Önce `oksoko paths` ile çözümlenmiş dizinleri görün. Oturumları durdurup gerekli yedeği saklayın ve `bash "$SOURCE/scripts/uninstall.sh" --purge-state --dry-run` çalıştırın. Silme planını gösterip açık onay aldıktan sonra `--purge-state` kullanın. Purge yalnızca sahipliği kanıtlanan ve kullanılmamış durum dizinlerini kaldırır. Önceden var olan, karma veya belirsiz içerikler, veritabanı ve dolu çalışma dizinleri korunur. Kullanıcı projelerini Oksoko’nun yönettiği durum dizinleri dışında tutun. [macOS durum yolu ve temizleme sınırlamasına](KNOWN_LIMITATIONS.md#10-rc9-operating-boundaries) bakın.
