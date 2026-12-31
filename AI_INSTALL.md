# AI-Assisted Installation · Yapay zekâ destekli kurulum

## English

### Choose the purpose first

Choose **AI client**, **Web Panel**, **optional Telegram**, or an offline demo (any combination). Keep Telegram optional. Use the latest verified stable release tag, unless the user specifically requests `main` or a commit.

### Step 0: Read-only local inspection & single local plan

Read `README.md` and `AI_INSTALL.md` directly on GitHub or via raw URLs. Remove any temporary read-only clone you created in `/tmp` for this inspection.

Inspect OS and architecture, Python 3.11+, Git, the existing `oksoko` wrapper and version, port `127.0.0.1:8765`, installed services, and `oksoko --json setup check`. Do not launch provider CLIs, contact providers, change accounts, or write configuration during discovery. Reuse a healthy installation. If cloning is needed, propose `~/oksoko` on Linux/macOS or `%USERPROFILE%\oksoko` on Windows. Never use `/tmp` or clone inside an active user repository. Check out the latest stable release tag by default.

Show one concrete local plan covering these four points:

1. **Plan:** purpose, source/tag, persistent source directory, wrapper and state paths, services and startup behavior.
2. **Preview:** exact files, settings, profiles, commands, and scope that will change, with secrets masked.
3. **Verify:** offline checks and any separate provider, project, or account checks.
4. **Rollback:** backup identifier and exact restore or uninstall route.

Get one approval for this local plan before writes. Ask separately before installing Python or clients, personal sign-in, billing acknowledgement, enabling services, MCP/workflow access, project registration, or a real task.

### Zero-Terminal Rule

Explain actions in plain language, get approval in chat, and run local commands yourself. Never ask the user to open a terminal or run commands, share credentials or codes, or expose private config. Keep provider sign-in personal. Do not launch a provider CLI as part of discovery.

- **Sign-in.** `oksoko auth signin start --provider <provider> [--profile NAME] --json` may return `panel_required`. If the user chose the Web Panel, open **Agents & Quotas**, select the account, and click **One-click Sign In ↗** so the user signs in personally. If the user chose AI-client-only and skipped the Panel service, offer a supervised temporary `oksoko web --open` (or `oksoko web --pair` on a headless host) for personal sign-in, then stop it; enabling the Panel service requires separate approval. `oksoko auth signin status <flow_id> --json` does not reveal the URL or code. Keep credentials private.
- **Settings conflict (`settings_override`).** Explain the clean-profile option and, after approval, run `oksoko agents profile-create-clean <provider> --confirm` yourself.
- **Unverified subscription (`billing_unverified`).** Explain subscription and overage checks. Only after the user explicitly confirms subscription use and disabled overage, run `oksoko agents billing-ack <profile> --confirm`.
- **Panel.** With approval, run `oksoko web --open` on desktop or `oksoko web --pair` on a headless host. Share only the short pairing code; keep access keys private.
- **Telegram.** In **Settings → Telegram**, the user enters the BotFather token privately and approves pairing. Never put the token in chat.

### Starting the panel without blocking installation

Check `127.0.0.1:8765` and existing services first. Do not start a second copy if the port is occupied. Start the panel as a supervised process and poll `GET /` for HTTP 200 for up to 45 seconds while continuing independent setup. On timeout, report the failure and do not launch another copy.

### Step 1: Install Oksoko for the chosen purpose & verify offline

Use the approved persistent source directory and release tag (`GIT_TERMINAL_PROMPT=0 git clone -- "$REPOSITORY_URL" "$SOURCE"` followed by `git -C "$SOURCE" checkout --detach <latest-stable-tag>`). Choose one installer for the requested purpose:

| Purpose | Linux | macOS | Windows |
|---|---|---|---|
| CLI / AI client only | `bash "$SOURCE/scripts/install.sh"` | `bash "$SOURCE/scripts/install.sh"` | `.\scripts\install.ps1` |
| Desktop Web Panel (login service + launcher shortcut) | `bash "$SOURCE/scripts/install.sh" --linux-panel` | `bash "$SOURCE/scripts/install.sh" --macos-panel` | `.\scripts\install.ps1 -OpenPanel` (`-InstallServices` installs Panel + Telegram tasks) |
| Headless server | Wrapper install, then supervised `oksoko web --pair` (or `oksoko web pair` if service already runs) | Wrapper install, then supervised `oksoko web --pair` (or `oksoko web pair` if service already runs) | Wrapper install, then supervised `oksoko web --pair` (or `oksoko web pair` if service already runs) |

If `oksoko` is not on the non-interactive shell `PATH`, invoke the absolute wrapper path (`"$HOME/.local/bin/oksoko"` on Linux/macOS, or `Join-Path $env:LOCALAPPDATA 'oksoko\bin\oksoko.cmd'` on Windows). Verify `oksoko --version` matches the chosen source (`oksoko 0.8.11` for this tree), then `oksoko --help`, `oksoko paths`, `oksoko --json setup check`, and `oksoko try --json`. `try` is offline but requires Git. Keep Python 3.11+ and setup-check client discovery instructions in view; do not launch discovered provider CLIs. Antigravity IDE presence is not the same as the `agy` CLI.

For an isolated offline read-only MCP tool check, verify that single-project `oksoko mcp-serve --read-only` lists **5 tools** including `oksoko_status`, `oksoko_quota`, `oksoko_trace`, `oksoko_route_explain`, and `oksoko_read_memory`. Multi-project `oksoko mcp-serve --multi-project --read-only` lists **6 tools** and starts even on a fresh installation with verified state ownership. The sixth tool, `oksoko_projects`, returns `{"projects": []}` until you register a project with `oksoko init`. Discovery does not call providers.

### Step 2: Set up the selected AI client (one canonical path)

The single primary integration flow is:

1. Inspect with `oksoko integrate --audit`.
2. Preview with `oksoko integrate --apply --profiles <selected> --mode <mode>`.
3. Review the masked diff and destination. After approval, apply with the same arguments plus `--confirm`.

Modes: `skill_only` installs the Skill without MCP; `multi_project_readonly` adds read-only MCP and is the recommended default when MCP is wanted; `multi_project_workflows` enables workflow tools and requires explicit workflow approval. Default behavior is fail-closed. `--skip-blocked` (v0.8.4) can atomically skip an unrelated profile whose file is symlinked, unreadable, or corrupt; it never skips a blocked `owner_key`.

Keep the backup ID. Preview rollback with `oksoko integrate --rollback <id>` and, after approval, run `oksoko integrate --rollback <id> --confirm`. If the client wrote its own settings afterward, rollback automatically restores only Oksoko's entry (shown as `restore_entry` in the preview) while preserving later client settings, and stops if Oksoko's entry, a Skill, or the owner key changed.

For multi-project MCP, use `oksoko mcp-serve --multi-project`, ask the user to choose through `oksoko_projects` when needed, and pass the canonical `project_path` on each call. After applying, restart or open a fresh session in Claude Code, Codex, or Antigravity, then confirm the new Skill and selected tools are discovered.

**Alternative / named-profile paths.** Manual Skill destinations: `~/.claude/skills/oksoko/SKILL.md`, `~/.codex/skills/oksoko/SKILL.md` or `~/.agents/skills/oksoko/SKILL.md`, and `~/.gemini/config/skills/oksoko/SKILL.md`. The Panel also offers **Settings → Integrations**. For one project only, use `oksoko --project "$PROJECT" --json integrate --dry-run` and review the generated entry before applying it.

### Step 3: Optional account verification, project registration & first task

Keep these outcomes distinct: **Installed** (local files and wrapper exist), **Sign-in required / account status unchecked**, **Ready** (the selected profile passed checks), and **Completed** (the approved task has a verified result). Account checks may contact providers and need approval. Use `oksoko agents inspect <profile> --json`. Register a project only with approval using `oksoko init --allow`. For directory identity recovery (ENV1), preview and confirm `oksoko rebind`. Ask separately before the first real task.

Make three choices separately. Where will the user work? Which detected accounts may run tasks? What access may this client use? Offer existing options automatically, enable only approved ones and keep prior choices through sign-in, Settings and restart. One eligible account suffices. Preserve unrelated entries, blocked profiles and stronger existing connections unless the owner explicitly approves a change.

- **Skill only** (`skill_only`) leaves MCP unchanged. In a fresh session verify the Skill loads and run `oksoko --json setup check` through the local CLI.
- **Monitor projects** (`multi_project_readonly`) allows inspection. **Send tasks and receive results** (`multi_project_workflows`) requires separate approval. Neither grants file writes. Never expose control tools to managed workers.
- Multi-project setup works before registration. Keep a single-project connection if it fits. For each project operation select an authorized registered project explicitly. In a fresh session verify the Skill, live MCP connection and tool list. On multi-project MCP call `oksoko_projects`, then `oksoko_status` with the selected canonical `project_path`. Expect `oksoko_work_submit` and `oksoko_work_status` only for workflows. A configuration audit, remote check or panel probe alone leaves client discovery unverified (`client_session_verified: false`).

Give one next action. Offline users can try the demo. Without a ready account, sign in or verify the selected profile. With an account but no project, offer to register the intended folder. For workflows check that the authorized panel or `oksoko work serve` runner is active. With approved CLI or workflow access, offer one read-only task, “Quote the first heading in README.md.” On approval submit once, check the heading and return the answer here. After interruption recover the same job under the original owner and project. Acknowledge only after showing the result.

### Windows PowerShell

Use `-OpenPanel` for the desktop panel, or `-InstallServices` for Panel and Telegram tasks. For updates, run `oksoko update check --refresh`, then after approval `oksoko update apply VERSION --confirm`. Remove the wrapper with `uninstall.ps1`. Review state deletion with `uninstall.ps1 -PurgeState -DryRun` before a separately approved purge.

### Step 4: Update, rollback, uninstall & purge

Check for updates before forwarding work using [the Skill update procedure](skills/oksoko/SKILL.md#check-for-updates-before-forwarding-work). Back up state before a schema-9 migration and follow [upgrade and rollback guidance](docs/INSTALLATION.md#upgrade-and-rollback-schema-migrations). Keep the previous reviewed release available for rollback. Use `oksoko paths` to inspect resolved directories. Preview deletion with `--purge-state --dry-run`; purge only after explicit approval.

## Türkçe

### Önce kullanım amacını seçin

**Yapay zekâ istemcisi**, **Web Paneli**, **isteğe bağlı Telegram** veya çevrimdışı demo amaçlarından birini ya da birkaçını seçin. Telegram isteğe bağlıdır. Kullanıcı özellikle `main` veya bir commit istemedikçe doğrulanmış en son kararlı sürüm etiketini kullanın.

### Adım 0: Salt okunur yerel inceleme ve tek yerel plan

`README.md` ve `AI_INSTALL.md` dosyalarını doğrudan GitHub üzerinden veya ham dosya bağlantılarından okuyun. Bu inceleme için `/tmp` altında oluşturduğunuz geçici salt okunur klonu kaldırın.

İşletim sistemi ve mimariyi, Python 3.11+ sürümünü, Git'i, mevcut `oksoko` sarmalayıcısını ve sürümünü, `127.0.0.1:8765` portunu, kurulu hizmetleri ve `oksoko --json setup check` sonucunu inceleyin. Keşif sırasında sağlayıcı CLI'larını başlatmayın, sağlayıcılara bağlanmayın, hesapları değiştirmeyin veya yapılandırma yazmayın. Sağlıklı kurulumu kullanın. Klon gerekiyorsa Linux/macOS'ta `~/oksoko`, Windows'ta `%USERPROFILE%\oksoko` önerin. `/tmp` kullanmayın ve etkin bir kullanıcı deposunun içine klonlamayın. Varsayılan olarak en son kararlı sürüm etiketini alın.

Şu dört noktayı kapsayan tek ve somut bir yerel plan gösterin:

1. **Plan:** amaç, kaynak/etiket, kalıcı kaynak klasörü, sarmalayıcı ve durum yolları, hizmetler ve başlangıç davranışı.
2. **Önizleme:** değişecek dosyalar, ayarlar, profiller, komutlar ve kapsam; gizli değerleri maskeleyin.
3. **Doğrulama:** çevrimdışı kontroller ve ayrı sağlayıcı, proje veya hesap kontrolleri.
4. **Geri alma:** yedek kimliği ve kesin geri yükleme veya kaldırma yolu.

Yazma işleminden önce bu yerel plan için bir kez onay alın. Python ya da istemci kurulumu, kişisel oturum açma, faturalama onayı, hizmet etkinleştirme, MCP/iş akışı erişimi, proje kaydı veya gerçek görev için ayrı onay isteyin.

### Sıfır-Terminal Kuralı

İşlemleri sade dille açıklayın, sohbetten onay alın ve yerel komutları kendiniz çalıştırın. Kullanıcıdan terminal açmasını, komut çalıştırmasını, kimlik bilgisi veya kod paylaşmasını ya da özel yapılandırmayı açmasını istemeyin. Sağlayıcı oturum açma işlemi kişisel kalmalıdır. Keşif sırasında sağlayıcı CLI'ı başlatmayın.

- **Oturum açma.** `oksoko auth signin start --provider <provider> [--profile NAME] --json` `panel_required` döndürebilir. Kullanıcı Web Paneli'ni seçtiyse **Ajanlar & Kota** bölümünü açın, hesabı seçin ve kullanıcı **Tek Tıkla Oturum Aç ↗** düğmesiyle oturumu kendisi açsın. Kullanıcı yalnızca yapay zekâ istemcisini seçip Panel hizmetini atladıysa kişisel oturum açma için gözetimli ve geçici `oksoko web --open` (ekransız sunucuda `oksoko web --pair`) başlatmayı önerin, sonra süreci durdurun. Panel hizmetini etkinleştirmek ayrı onay gerektirir. `oksoko auth signin status <flow_id> --json` bağlantıyı veya kodu göstermez. Kimlik bilgilerini gizli tutun.
- **Ayar çakışması (`settings_override`).** Temiz profil seçeneğini açıklayın; onaydan sonra `oksoko agents profile-create-clean <provider> --confirm` komutunu kendiniz çalıştırın.
- **Doğrulanmamış abonelik (`billing_unverified`).** Abonelik ve aşım denetimlerini açıklayın. Kullanıcı abonelik kullanımını ve aşımın kapalı olduğunu açıkça onayladıktan sonra `oksoko agents billing-ack <profile> --confirm` çalıştırın.
- **Panel.** Onayla masaüstünde `oksoko web --open`, ekransız sunucuda `oksoko web --pair` çalıştırın. Yalnızca kısa eşleştirme kodunu paylaşın; erişim anahtarlarını gizli tutun.
- **Telegram.** **Ayarlar → Telegram** bölümünde kullanıcı BotFather token'ını özel alana girer ve eşleştirmeyi onaylar. Token'ı sohbete koymayın.

### Kurulumu bekletmeden paneli başlatma

Önce `127.0.0.1:8765` portunu ve hizmetleri kontrol edin. Port doluysa ikinci kopyayı başlatmayın. Paneli gözetimli bir süreç olarak başlatın ve diğer bağımsız kurulum işleri sürerken `GET /` isteğinden HTTP 200 yanıtını en fazla 45 saniye bekleyin. Süre aşımında durumu bildirin; başka kopya başlatmayın.

### Adım 1: Seçilen amaca göre Oksoko’yu kur ve çevrimdışı doğrula

Onaylı kalıcı kaynak klasörünü ve sürüm etiketini kullanın (`GIT_TERMINAL_PROMPT=0 git clone -- "$REPOSITORY_URL" "$SOURCE"` ve ardından `git -C "$SOURCE" checkout --detach <en-son-kararlı-etiket>`). İstenen amaca uygun tek kurucuyu seçin:

| Amaç | Linux | macOS | Windows |
|---|---|---|---|
| CLI / yalnızca yapay zekâ istemcisi | `bash "$SOURCE/scripts/install.sh"` | `bash "$SOURCE/scripts/install.sh"` | `.\scripts\install.ps1` |
| Masaüstü Web Paneli (oturum hizmeti + başlatıcı kısayolu) | `bash "$SOURCE/scripts/install.sh" --linux-panel` | `bash "$SOURCE/scripts/install.sh" --macos-panel` | `.\scripts\install.ps1 -OpenPanel` (`-InstallServices` Panel + Telegram görevlerini kurar) |
| Ekransız sunucu | Sarmalayıcıyı kurun, ardından gözetimli `oksoko web --pair` (`oksoko web pair` hizmet zaten çalışıyorsa) | Sarmalayıcıyı kurun, ardından gözetimli `oksoko web --pair` (`oksoko web pair` hizmet zaten çalışıyorsa) | Sarmalayıcıyı kurun, ardından gözetimli `oksoko web --pair` (`oksoko web pair` hizmet zaten çalışıyorsa) |

Etkileşimsiz kabukta `oksoko` `PATH` üzerinde değilse mutlak sarmalayıcı yolunu kullanın (Linux/macOS'ta `"$HOME/.local/bin/oksoko"`, Windows'ta `Join-Path $env:LOCALAPPDATA 'oksoko\bin\oksoko.cmd'`). `oksoko --version` çıktısının seçilen kaynakla eşleştiğini (bu ağaç için `oksoko 0.8.11`), ardından `oksoko --help`, `oksoko paths`, `oksoko --json setup check` ve `oksoko try --json` komutlarını doğrulayın. `try` çevrimdışıdır ancak Git ister. Python 3.11+ ve kurulum denetiminin istemci keşfi yönergelerini izleyin; bulunan sağlayıcı CLI'larını başlatmayın. Antigravity IDE, `agy` CLI ile aynı şey değildir.

Yalıtılmış çevrimdışı salt okunur MCP araç denetiminde tek projeli `oksoko mcp-serve --read-only` komutunun `oksoko_status`, `oksoko_quota`, `oksoko_trace`, `oksoko_route_explain` ve `oksoko_read_memory` olmak üzere **5 araç** listelediğini doğrulayın. Çok projeli `oksoko mcp-serve --multi-project --read-only` komutu **6 araç** listeler ve durum dizinlerinin sahipliği doğrulanmış yeni kurulumlarda da başlar. Altıncı araç `oksoko_projects`, `oksoko init` ile bir proje kaydedene kadar `{"projects": []}` döndürür. Keşif sağlayıcı çağrısı yapmaz.

### Adım 2: Seçili yapay zekâ istemcisini kur (tek varsayılan yol)

Tek ana entegrasyon yolu:

1. `oksoko integrate --audit` ile denetleyin.
2. `oksoko integrate --apply --profiles <selected> --mode <mode>` ile önizleyin.
3. Maskelenmiş farkı ve hedefi inceleyin. Onaydan sonra aynı argümanlara `--confirm` ekleyerek uygulayın.

Kipler: `skill_only` MCP olmadan Skill kurar; `multi_project_readonly` salt okunur MCP ekler ve MCP isteniyorsa önerilen varsayılandır; `multi_project_workflows` iş akışı araçlarını açar ve açık iş akışı onayı ister. Varsayılan davranış fail-closed'dur. `--skip-blocked` (v0.8.4), sembolik bağlantı, okunamayan dosya veya bozuk dosya nedeniyle engellenmiş ilgisiz bir profili atomik biçimde atlayabilir; engellenmiş `owner_key` hiçbir zaman atlanmaz.

Yedek kimliğini saklayın. `oksoko integrate --rollback <id>` ile geri almayı önizleyin, onaydan sonra `oksoko integrate --rollback <id> --confirm` çalıştırın. İstemci sonradan kendi ayarlarını yazdıysa geri alma otomatik olarak yalnızca Oksoko girdisini geri yükler (önizlemede `restore_entry` olarak görünür), istemcinin sonraki ayarlarını korur; Oksoko girdisi, bir Skill veya sahip anahtarı değiştiyse durur.

Çok projeli MCP için `oksoko mcp-serve --multi-project` kullanın; gerekirse `oksoko_projects` ile kullanıcıdan seçim alın ve her çağrıda kanonik `project_path` değerini gönderin. Uygulamadan sonra Claude Code, Codex veya Antigravity'yi yeniden başlatın ya da yeni bir oturum açın; yeni Skill ve seçili araçların keşfedildiğini doğrulayın.

**Alternatif / adlandırılmış profil yolları.** Elle Skill hedefleri: `~/.claude/skills/oksoko/SKILL.md`, `~/.codex/skills/oksoko/SKILL.md` veya `~/.agents/skills/oksoko/SKILL.md` ve `~/.gemini/config/skills/oksoko/SKILL.md`. Panelde ayrıca **Ayarlar → Entegrasyonlar** vardır. Yalnızca tek proje için `oksoko --project "$PROJECT" --json integrate --dry-run` kullanıp girdiyi uygulamadan önce inceleyin.

### Adım 3: İsteğe bağlı hesap doğrulama, proje kaydı ve ilk görev

Şu durumları ayrı tutun: **Kuruldu** (yerel dosyalar ve sarmalayıcı var), **Oturum açma gerekli / hesap durumu denetlenmedi**, **Hazır** (seçili profil kontrolleri geçti) ve **Tamamlandı** (onaylı görev sonucu doğrulandı). Hesap kontrolleri sağlayıcıya bağlanabilir ve onay ister. `oksoko agents inspect <profile> --json` kullanın. Yalnızca onayla `oksoko init --allow` ile proje kaydedin. Dizin kimliği kurtarmasında (ENV1) `oksoko rebind` ile önizleyip onaylayın. İlk gerçek görev için ayrıca izin alın.

Üç kararı ayrı alın. Kullanıcı nerede çalışacak? Bulunan hesaplardan hangileri iş yapacak? Bu istemci hangi yetkileri kullanacak? Mevcut seçenekleri kendiliğinden sunun, yalnızca onaylananları açın. Giriş, Ayarlar ve yeniden başlatma sonrasında seçimleri koruyun. Tek uygun hesap yeterlidir. Başka uygulamaların kayıtlarını, engelli profilleri ve daha geniş yetkili eski bağlantıları açık onay olmadan değiştirmeyin.

- **Yalnız Skill** (`skill_only`) mevcut MCP ayarlarına dokunmaz. Yeni oturumda Skill’in yüklendiğini doğrulayın ve yerel CLI üzerinden `oksoko --json setup check` çalıştırın.
- **Projeleri izle** (`multi_project_readonly`) yalnızca bilgi verir. **Görev gönder ve sonuç al** (`multi_project_workflows`) ayrıca onay gerektirir. İkisi de dosya yazma izni vermez. Yönetilen işçilere denetim araçlarını açmayın.
- Çok projeli bağlantı proje kaydından önce kurulabilir. Mevcut tek proje bağlantısı uygunsa koruyun. Projeye özel işlemlerde izinli ve kayıtlı projeyi açıkça seçin. Yeni oturumda Skill’i, canlı MCP bağlantısını ve araç listesini doğrulayın. Çok projeli MCP’de önce `oksoko_projects`, ardından seçilen kanonik `project_path` ile `oksoko_status` çağırın. Yalnızca iş akışlarında `oksoko_work_submit` ve `oksoko_work_status` bekleyin. Yapılandırma denetimi, uzaktan kontrol veya panel sınaması tek başına istemcide keşfi doğrulamaz (`client_session_verified: false`).

Tek bir sonraki adımı gösterin. Çevrimdışı kalana demoyu önerin. Hazır hesap yoksa giriş veya seçilen profili doğrulama adımına dönün. Hesap hazır ama proje yoksa hedef klasörü kaydetmeyi önerin. İş akışlarında izinli panelin veya `oksoko work serve` çalıştırıcısının etkin olduğunu denetleyin. CLI veya iş akışı izni varsa “README.md dosyasındaki ilk başlığı aktar” şeklinde salt okunur bir görev önerin. Onayla bir kez gönderin, başlığı kontrol edip yanıtı aynı sohbete getirin. Kesintiden sonra aynı sahip ve projeyle aynı işi bulun. Sonucu gösterdikten sonra alındı onayı verin.

### Windows PowerShell

Masaüstü Paneli için `-OpenPanel`, Panel ve Telegram görevleri için `-InstallServices` kullanın. Güncellemede `oksoko update check --refresh`, ardından onayla `oksoko update apply VERSION --confirm` çalıştırın. Sarmalayıcıyı `uninstall.ps1` ile kaldırın. Durum silme planını `uninstall.ps1 -PurgeState -DryRun` ile inceleyip purge için ayrıca onay alın.

### Adım 4: Güncelle, geri al, kaldır ve durumu sil

İşi iletmeden önce [Skill güncelleme denetimini](skills/oksoko/SKILL.md#check-for-updates-before-forwarding-work) uygulayın. Şema 9 geçişinden önce durumu yedekleyin ve [yükseltme/geri alma yönergelerini](docs/INSTALLATION.md#upgrade-and-rollback-schema-migrations) izleyin. Geri alma için önceki incelenmiş sürümü erişilebilir tutun. Çözümlenmiş dizinleri `oksoko paths` ile görün. Silmeyi `--purge-state --dry-run` ile önizleyin; yalnızca açık onaydan sonra purge yapın.
