# AI-Assisted Installation · Yapay zekâ destekli kurulum

[English](#english) · [Türkçe](#türkçe)

## English

This procedure uses the existing user-local installer on Linux and macOS. Follow the steps in order. Report each step as `PASS`, `FAIL` or `BLOCKED` with its exit status or reason. Stop at the first unexpected result.

### 1. Confirm the source and check the host

- If given a repository URL and an installation request, use the supplied GitHub HTTPS URL only. Choose a new absolute directory that will stay in place, then use `GIT_TERMINAL_PROMPT=0 git clone -- "$REPOSITORY_URL" "$SOURCE"`. Stop on authentication failure and ask before using an account. Record `git -C "$SOURCE" rev-parse HEAD` and inspect the bundled installer before executing it. If already given an approved local checkout or extracted audit archive, use its absolute path. Confirm the requested commit or archive SHA-256 before using it. Keep this directory in place because the installed wrapper loads its source from there.
- If the user specifies a release tag or supplies a GitHub release page, use the repository URL to clone and check out the requested tag before installing. Confirm that `HEAD` matches the tag's commit and that the installed version matches the release.
- Run `uname -s`, `uname -m`, and `python3 --version`. Check that Python is at least 3.11 with `python3 -c 'import sys; raise SystemExit(sys.version_info < (3, 11))'`. Linux uses the user's XDG directories by default. macOS uses the corresponding directories under `~/Library` unless XDG or `OKSOKO_HOME` overrides them. Installation pins the absolute Python interpreter that passed the version check. Run the installer again if that executable moves. Git is needed for Git workspaces and write-worker delivery. The offline CHAT check below can run without Git.
- If a prerequisite is missing, report it. Before any administrator action or system package change, name the proposed command and destination and wait for the user's explicit approval. The Oksoko installer runs as the current user without administrator privileges. A symlinked HOME or override ancestor is supported. Keep the final Oksoko state and its delivery directories as real directories.
- Detect existing CLI executables without starting them. Claude Code, OpenAI Codex, and Antigravity can run managed tasks when admitted. Antigravity needs an allowlisted profile, a Git project, and passing usage and credit checks. Account access, billing and native MCP compatibility require separate checks.

Run `PYTHONPATH="$SOURCE/src" python3 -B -m oksoko --json setup check` before installing, or `oksoko --json setup check` with an installed wrapper. It reports the OS, architecture, Python version, and tools found on PATH or in the providers' `~/.local/bin` launcher locations. Authentication, billing, and managed readiness remain unchecked. For older checkouts, use the executable check below.

```bash
for agent in claude codex agy; do
  if path=$(command -v "$agent") && [ -f "$path" ] && [ -x "$path" ]; then
    printf '%s %s\n' "$agent" "$path"
  else
    printf '%s unavailable on PATH\n' "$agent"
  fi
done
```

### 2. Install and verify offline

Set `SOURCE` to the approved absolute directory. Run the installer once. If it refuses because `$HOME/.local/bin/oksoko` belongs to another program, report the conflict and stop. Keep using the absolute wrapper path so no shell startup file needs editing.

```bash
SOURCE=/absolute/path/to/approved/oksoko
bash "$SOURCE/scripts/install.sh"
OKSOKO="$HOME/.local/bin/oksoko"
"$OKSOKO" --version
"$OKSOKO" --help
```

The version should match the approved source. For the v0.4.5 source, expect `oksoko 0.4.5`. Retain the approved source commit or archive digest. Use a fresh temporary project and Oksoko state for verification.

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

### 3. Propose native MCP configuration

1. Ask which installed client and project the user wants. For a real project, ask before creating or changing its Oksoko registration. Use the intended Oksoko state and generate the proposal with `"$OKSOKO" --project "$PROJECT" --json integrate --dry-run`.
2. Show the proposed entry and the exact client profile or file it would affect. Keep the generated absolute command, argument list and environment. The last arguments bind the full project path and read-only mode. When `OKSOKO_HOME` is set, the proposal carries its resolved value for clients that do not inherit the install shell's environment.
3. For Claude Code, propose the generated JSON entry for the selected user or local scope in `~/.claude.json`, or project scope in `.mcp.json`. For Codex, use the generated TOML entry in the selected Codex profile (`~/.codex/config.toml`). For Antigravity, the dry run provides the command for a client with local stdio MCP support (safely wrapping commands containing `=` when environment variables are exported). Applying the exact unmodified read-only Oksoko entry for that project and active state remains compatible with managed Claude/Codex runs; foreign, writable, tampered, or cross-project MCP entries stay blocked. The read-only MCP preview conveys no managed execution authority. Managed `agy` uses separate project, isolation and billing gates. If the installed client has no supported registration surface, mark that client's step `BLOCKED`.
4. Wait for explicit approval before editing any existing configuration, changing a matching entry, or restarting a client. After approval preserve unrelated entries and a recoverable copy of the original. Show a redacted diff, then verify discovery and project binding. If a reload or native discovery invokes a model or a provider operation, stop and obtain approval for that action first.
5. If sign-in is necessary, stop and ask the user to authorize official sign-in for the selected profile and perform authentication themselves. Keep passwords, tokens and OAuth material out of the terminal output and chat. Use the subscription workflow with overage disabled for any separately approved live verification. Leave paid API fallback disabled. Native provider and device verification follows the [live smoke plan](LIVE_SMOKE_TEST_PLAN.md).

For an explicitly approved read-only external delegation or shared workflow, follow the [opt-in local MCP procedure](docs/USAGE.md#5-local-mcp-server-for-native-cli-sessions) and the [Oksoko skill](skills/oksoko/SKILL.md). Check project, owner and worker scope before enabling dispatch.

In the Panel setup screen, select the profiles you want to use and choose **Verify selected profiles** after signing in to their official apps. This checks their session metadata before you approve the setup plan. You can repeat the check after a Panel restart or a change of account.

### 4. Update, verify, and uninstall

- **Update.** Use an approved new checkout or archive in a separate directory. Record the old source and keep it available. Close the affected fixture or approved local sessions, then run `bash "$NEW_SOURCE/scripts/install.sh"`. Repeat the offline check against fresh temporary state before using the update on a real project. Reinstall from the previous approved source if the wrapper check fails. For v0.4.0, back up the existing state before its first writable open. The main database migrates to schema 7. Restore the matching backup before returning to v0.3.x. See [upgrade and rollback](docs/INSTALLATION.md#upgrade-and-rollback-from-v03x).
- **Uninstall.** Run `bash "$SOURCE/scripts/uninstall.sh"` and confirm the managed wrapper at `$HOME/.local/bin/oksoko` is gone. The ordinary uninstall retains Oksoko state, projects and native client configuration. If a native MCP entry was added, show the exact entry to remove and obtain approval before changing that configuration.
- **State removal.** Inspect the resolved directories with `oksoko paths`. Stop sessions, retain any needed backup and run `bash "$SOURCE/scripts/uninstall.sh" --purge-state --dry-run`. Present the plan and obtain explicit approval before running `--purge-state`. Purge accepts only independently verifiable unused state. Existing, mixed or uncertain content stays in place, including database files and populated runtime directories. Keep user projects outside Oksoko's managed state paths. See the [macOS state location and cleanup limitation](KNOWN_LIMITATIONS.md#10-rc9-operating-boundaries).

## Türkçe

Bu işlem Linux ve macOS’ta mevcut kullanıcı düzeyi kurulum betiğini kullanır. Adımları sırayla izleyin. Her adımı çıkış kodu veya gerekçesiyle `PASS`, `FAIL` ya da `BLOCKED` olarak kaydedin. Beklenmedik ilk sonuçta durun.

### 1. Kaynağı ve ortamı doğrula

- Yalnızca depo adresi ve kurulum isteği verilmişse kullanıcının paylaştığı GitHub HTTPS adresini kullanın. Kalıcı ve yeni bir mutlak dizine `GIT_TERMINAL_PROMPT=0 git clone -- "$REPOSITORY_URL" "$SOURCE"` ile alın. Kimlik doğrulama gerekirse durup onay isteyin. `git -C "$SOURCE" rev-parse HEAD` çıktısını kaydedin ve kurulum betiğini çalıştırmadan önce inceleyin. Onaylı checkout veya açılmış denetim arşivi hazırsa onun mutlak yolunu kullanın. Başlamadan önce istenen commit’i veya arşiv SHA-256 özetini karşılaştırın. Kurulan komut bu konumdaki kaynak dosyalarını kullandığı için dizini yerinde tutun.
- Kullanıcı bir sürüm etiketi veya GitHub sürüm sayfası paylaşırsa depoyu klonlayın ve kurulumdan önce belirtilen etikete geçin. `HEAD` ile etiketin commit’ini ve kurulum sonrası sürüm numarasını doğrulayın.
- `uname -s`, `uname -m` ve `python3 --version` ile platformu ve Python’u kontrol edin. Yukarıdaki Python kontrol komutu en az 3.11 gerektirir. Linux varsayılan olarak kullanıcının XDG dizinlerini, macOS ise XDG veya `OKSOKO_HOME` ile değiştirilmedikçe `~/Library` altındaki dizinleri kullanır. Kurulum, sürüm denetimini geçen Python yorumlayıcısının mutlak yolunu kaydeder. Yürütülebilir dosya taşınırsa kurulum betiğini yeniden çalıştırın. Git çalışma alanları ve yazma yetkili worker teslimatları için Git gerekir. Çevrimdışı CHAT kontrolü Git olmadan yapılabilir.
- Eksik gereksinimi bildirin. Yönetici yetkisi veya sistem paketi değişikliği gerektiren işlemden önce komutu ve hedefi gösterin, kullanıcının açık onayını bekleyin. Oksoko betiği mevcut kullanıcıyla, yönetici yetkisi gerektirmeden çalışır. HOME veya durum yolu için sembolik bağlantılı üst dizinler kullanılabilir. Oksoko durum ve teslimat dizinleri gerçek dizin olarak kalmalıdır.
- Kurulumdan önce `PYTHONPATH="$SOURCE/src" python3 -B -m oksoko --json setup check`, kurulumdan sonra `oksoko --json setup check` çalıştırın. Komut işletim sistemini, mimariyi, Python sürümünü ve araçların konumunu bildirir. Mutlak PATH girdilerine ve sağlayıcıların `~/.local/bin` altındaki varsayılan konumlarına bakar. Eksik araçları çıktıda gösterir. Kimlik doğrulamayı, faturalamayı ve yönetilen görevler için hazır olma durumunu denetlemez ve Oksoko durum dosyaları oluşturmaz. Komut eski bir checkout’ta yoksa yukarıdaki `command -v` döngüsünü kullanın. Antigravity ile yönetilen görevler için izinli profil, Git projesi ve başarılı kullanım ve kredi kontrolleri gerekir.

### 2. Kur ve çevrimdışı doğrula

1. Yukarıdaki kurulum bloğunda `SOURCE` değişkenine onaylı mutlak yolu verin. Kurucu `$HOME/.local/bin/oksoko` üzerinde başka bir programa ait dosya nedeniyle durursa çakışmayı bildirin. Mutlak komut yolunu kullanın ve kabuk başlangıç dosyalarını değiştirmeyin.
2. `--version` ve `--help` sonucunu kontrol edin. v0.4.5 kaynağı için `oksoko 0.4.5` beklenir. Onaylı kaynak commit’ini veya arşiv özetini kaydedin.
3. Yeni bir kabukta yukarıdaki geçici proje ve izole durum bloğunu çalıştırın. Proje yolunu, boş görev listesini, etkin lease olmamasını ve MCP keşfinde `oksoko_status`, `oksoko_quota`, `oksoko_trace`, `oksoko_route_explain` ve `oksoko_read_memory` araçlarını doğrulayın. Araç keşfi bu araçları çağırmaz. Sağlayıcı CLI’larını başlatabilecek `run`, `doctor`, `agents`, `quota` ve MCP kota çağrılarını çevrimdışı kontrolde kullanmayın. Gerçek projede yalnızca kullanıcının onayladığı sağlayıcıları kaydedin.

### 3. Yerel MCP yapılandırmasını öner

1. Kullanıcının istediği istemciyi ve projeyi belirleyin. Gerçek proje kaydını oluşturmadan veya değiştirmeden önce onay isteyin. Hedef Oksoko durumuyla `"$OKSOKO" --project "$PROJECT" --json integrate --dry-run` çalıştırın.
2. Önerilen girdiyi ve etkilenecek kesin profil ya da dosyayı gösterin. Üretilen mutlak komutu, argüman listesini ve ortamı koruyun. Son argümanlar projenin mutlak yolunu ve salt okunur kipi belirler. `OKSOKO_HOME` ayarlanmışsa teklif, kurulum kabuğunun ortamını devralmayan istemciler için çözümlenmiş değeri taşır.
3. Claude Code için JSON girdisini, seçilen kullanıcı veya yerel kapsamda `~/.claude.json` ya da proje kapsamında `.mcp.json` için önerin. Codex için seçilen profilde TOML girdisini (`~/.codex/config.toml`) kullanın. Antigravity için dry-run yerel stdio komutunu verir (ortam değişkeni varken `=` içeren yolları güvenli biçimde sarar). İlgili proje ve etkin durum için değiştirilmemiş salt okunur Oksoko girdisinin uygulanması yönetilen Claude/Codex çalıştırmalarıyla uyumludur; yabancı, yazılabilir, kurcalanmış veya çapraz proje MCP girdileri engellenmeye devam eder. Salt okunur MCP önizlemesi yönetilen görev yetkisi vermez. Yönetilen `agy` çalıştırmaları proje, izolasyon ve faturalama kontrollerinden geçer. Kurulu istemci sürümünde desteklenen bir kayıt yolu yoksa adımı `BLOCKED` olarak kaydedin.
4. Mevcut yapılandırmayı veya aynı adlı girdiyi değiştirmeden ve istemciyi yeniden başlatmadan önce açık onay bekleyin. Onaydan sonra diğer girdileri ve geri yüklenebilir önceki kopyayı koruyun. Maskelenmiş farkı, araç keşfini ve proje bağını doğrulayın. İstemci bir model veya sağlayıcı çağrısı gerektiriyorsa o işlem için ayrıca onay isteyin.
5. Oturum açılması gerekiyorsa durun, profil için resmî girişe onay isteyin ve kimlik doğrulamayı kullanıcıya bırakın. Parola, token veya OAuth verilerini terminale ya da sohbete taşımayın. Ayrı onaylanmış canlı doğrulamada abonelik kullanın ve aşım ücretlerini kapalı tutun. Ücretli API geri dönüşü kapalı kalır. Canlı sağlayıcı ve cihaz kontrolleri [duman testi planını](LIVE_SMOKE_TEST_PLAN.md) izler.

Salt okunur görev devri veya ortak çalışma modları açıkça onaylandığında [yerel MCP kurulumunu](docs/USAGE.md#5-local-mcp-server-for-native-cli-sessions) ve [Oksoko skill’ini](skills/oksoko/SKILL.md) izleyin. Gönderimi açmadan önce proje, iş sahibi ve çalışacak profilin kapsamını doğrulayın.

Panelin kurulum ekranında kullanacağınız profilleri seçin. Ajanların resmî uygulamalarında giriş yaptıktan sonra **Seçili profilleri doğrula** düğmesine basın. Bu adım, kurulum planını onaylamadan önce oturum bilgilerini denetler. Panel yeniden açılırsa veya hesap değişirse denetimi tekrarlayabilirsiniz.

### 4. Güncelle, doğrula ve kaldır

- **Güncelleme.** Yeni onaylı kaynağı ayrı bir dizine açın. Önceki kaynağı kaydedin ve saklayın. Etkilenen oturumları kapattıktan sonra `bash "$NEW_SOURCE/scripts/install.sh"` çalıştırın. Gerçek projeye geçmeden önce yeni geçici durum diziniyle çevrimdışı doğrulamayı tekrarlayın. Komut doğrulanamazsa önceki onaylı kaynaktan yeniden kurun. İlk yazılabilir v0.4.0 açılışından önce durumu yedekleyin. Ana veritabanı şema 7’ye geçer. v0.3.x’e dönmeden önce o sürümün yedeğini geri yükleyin. [Güncelleme ve geri alma adımlarına](docs/INSTALLATION.md#upgrade-and-rollback-from-v03x) bakın.
- **Kaldırma.** `bash "$SOURCE/scripts/uninstall.sh"` çalıştırın ve yönetilen `$HOME/.local/bin/oksoko` dosyasının kaldırıldığını doğrulayın. Varsayılan kaldırma durumu, projeleri ve istemci ayarlarını korur. Eklenmiş MCP girdisini kaldırmak için tam girdiyi gösterip ayrıca onay isteyin.
- **Durumu silme.** Önce `oksoko paths` ile çözümlenmiş dizinleri görün. Oturumları durdurup gerekli yedeği saklayın ve `bash "$SOURCE/scripts/uninstall.sh" --purge-state --dry-run` çalıştırın. Silme planını gösterip açık onay aldıktan sonra `--purge-state` kullanın. Purge yalnızca sahipliği kanıtlanan ve kullanılmamış durum dizinlerini kaldırır. Önceden var olan, karma veya belirsiz içerikler, veritabanı ve dolu çalışma dizinleri korunur. Kullanıcı projelerini Oksoko’nun yönettiği durum dizinleri dışında tutun. [macOS durum yolu ve temizleme sınırlamasına](KNOWN_LIMITATIONS.md#10-rc9-operating-boundaries) bakın.
