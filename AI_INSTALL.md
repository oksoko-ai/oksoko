# AI-Assisted Installation · Yapay zekâ destekli kurulum

[English](#english) · [Türkçe](#türkçe)

## English

### Choose the purpose first

Ask where the user wants to use Oksoko. They can combine **their AI client** (Claude Code, Codex, or Antigravity), **the web panel**, and **optional Telegram**. The Skill can run through the local CLI. Treat MCP as a separate choice. Telegram uses the panel for private configuration and pairing. If the user wants to explore or has zero ready agents, offer the offline demo without opening account or project setup.

### Plan, preview, and verify

1. **Inspect locally.** Identify the installed wrapper and version, user, platform, Python, service and listener, Oksoko state paths, the current native client, and any selected target. Inspect executable locations and metadata. Keep provider CLIs, sign-in, credential files and elevation out of discovery. Reuse a healthy installation and its service.
2. **Show the proposed changes before approval.** List each action (create, update, reuse, or remove), exact user-owned destination, source version, client and scope, proposed service or restart, and rollback. Show only the Oksoko-owned edits or entry keys, with credentials, unrelated config values and private details masked in chat. For a new wrapper, name the absolute interpreter and persistent source it will load. For existing files, show an Oksoko-only diff or the supported integration preview. Present external downloads and contact as explicit upcoming actions.
3. **Apply only the approved scope.** Compare the current targets against the preview again before editing. A current version, matching file or healthy service needs no change. Stop on a different owner, conflicting entry, active service failure, or target drift and revise the plan. Back up approved replacements privately before changing them. Keep backups local and retain the previous source.
4. **Verify and record.** Recheck the exact wrapper/version, one intended service if selected, and the chosen client/profile, canonical project and read-only tool scope if applicable. Record each item as `PASS`, `FAIL`, `BLOCKED`, or skipped, with the check and outcome. A proposed, installed, or signed-in item alone does not count as completed. Undo only changes made under this plan. Remove newly added Oksoko entries or restore the prior Oksoko entry/file if still unchanged since the edit. Use the original installer and matching state backup for a version rollback when required. Preserve unrelated config and state.

### Zero-Terminal Rule

**One local installation plan.** You need repository and command access. First inspect the OS, existing install, Python, Git, available clients, occupied ports and service registration without writing files or contacting accounts. Explain the source and permanent directory, wrapper location, state location, shortcuts and any automatic start or restart. Ask once for this specific plan before cloning or installing. For example, “May I keep this checkout in the proposed folder, install your user command without a login service and verify it offline in a temporary project?” Reuse that approval for unchanged steps. Stop on a conflict or changed scope.

Skip account selection until the user wants it. Get separate permission for extra software, sign-in or profile changes, subscription declarations, charges, MCP changes, importing a project and the first real agent task. The user completes personal sign-in. Never ask them to paste credentials into chat.

Apply this rule when a non-developer asks for help or when someone simply shares the repository link and asks you to install Oksoko and guide them. In Claude Code, Codex, or Antigravity, explain the proposed actions in plain language, obtain approval in chat, and run all local commands yourself. Use the conversation language and report brief, plain-language results. The commands and PowerShell blocks below are for you to execute. Never paste commands for the user to run, ask them to open a terminal or run `claude`, `codex login`, `agy`, `oksoko agents profile-add`, or `oksoko agents billing-ack`, or ask them to set `CLAUDE_CONFIG_DIR`, `CODEX_HOME`, or any other environment variable. Never ask them to read a key file or look up a numeric Telegram ID.

- **Sign-in.** `oksoko auth signin start --provider <provider> [--profile NAME] --json` returns `panel_required`. In the paired Panel, open **Agents**, select the account, and choose **Sign in**. Complete any device or return-code step there. `oksoko auth signin status <flow_id> --json` returns `null` for the URL and code. Keep credentials private. Verify billing and routing admission for the intended profile and project before dispatch.
- **Settings conflict (`settings_override`).** Explain that a separate clean profile lets the user keep their existing settings. Ask once for approval and run `oksoko agents profile-create-clean <provider> --confirm` yourself. Select the returned profile in the paired Panel. Use the same clean-profile flow if the user requests a separate account.
- **Unverified subscription (`billing_unverified`).** Explain that Oksoko uses the provider subscription, which is separate from paid API billing. Ask the user to explicitly say “yes” to confirm that the selected account uses a subscription and has overage turned off. Then run `oksoko agents billing-ack <profile> --confirm` yourself. Keep paid API fallback disabled and verify the profile again before using it.
- **Optional Web Panel.** Under the approved plan, supervise `oksoko web --open` on a desktop or `oksoko web --pair` for a headless host or phone. For pairing, relay only the 8-character pairing code in chat. Keep access keys private.
- **Optional Telegram.** Open **Settings → Telegram** in the Panel. Have the user enter the BotFather token in the private field, scan the QR code or open the pairing link, and approve the displayed account in the Panel. Use the Panel service controls to check or start the bot. Keep the token and raw status output out of chat.

Check the installed CLI for support before using these flows. If a command is unavailable, local execution is blocked, or the paired Panel cannot start sign-in, report the affected step in plain language and continue with approved steps that work. Keep the same zero-terminal rule. This guide uses the user-local installer on Linux, macOS, and Windows. Keep `PASS`, `FAIL` or `BLOCKED` and the exit status or reason in your verification notes.

### Starting the panel without blocking installation

Before launching, check the configured port and existing service. The default is `127.0.0.1:8765`. Stop if another application owns the address. Use an independently supervised process for any server command. Poll `GET /` on loopback for HTTP 200 and the Oksoko page with a finite deadline (for example 45 seconds). Report a timeout or early exit. Keep the PID and private output for the user. Never start a second copy on timeout.

- **Installed service.** Reuse the existing service and port. On a desktop, `oksoko web open` can start the registered service. If unavailable, it can fall back to a foreground server.
- **Desktop without a service.** `oksoko web --open` starts a foreground server. Launch it as a separate job and explain how to stop that job. The basic POSIX wrapper installer does not enable login startup.
- **Headless host.** Use `oksoko web pair` for an existing panel or supervise `oksoko web --pair` for a new one. Use an approved private connection to loopback. Share only the short-lived pairing code privately with the owner. Never expose the port or access key.

After reinstalling, verify one service registration and one responding listener. Do not create a second service to recover a stalled launch.

### 1. Confirm the source and check the host

- If given a repository URL and an installation request, use the supplied GitHub HTTPS URL only. Choose a new absolute directory that will stay in place, then use `GIT_TERMINAL_PROMPT=0 git clone -- "$REPOSITORY_URL" "$SOURCE"`. Stop on authentication failure and ask before using an account. Record `git -C "$SOURCE" rev-parse HEAD` and inspect the bundled installer before executing it. If already given an approved local checkout or extracted audit archive, use its absolute path. Confirm the requested commit or archive SHA-256 before using it. Keep this directory in place because the installed wrapper loads its source from there.
- If the user specifies a release tag or supplies a GitHub release page, use the repository URL to clone and check out the requested tag before installing. Confirm that `HEAD` matches the tag's commit and that the installed version matches the release.
- On Linux and macOS, run `uname -s`, `uname -m`, and `python3 --version`. Check that Python is at least 3.11 with `python3 -c 'import sys; raise SystemExit(sys.version_info < (3, 11))'`. On Windows, use the [PowerShell steps](#windows-powershell) for installation and offline verification. Linux uses the user's XDG directories by default. macOS uses the corresponding directories under `~/Library` unless XDG or `OKSOKO_HOME` overrides them. Installation pins the absolute Python interpreter that passed the version check. Run the installer again if that executable moves. Git is needed for Git workspaces and write-worker delivery. The offline CHAT check below can run without Git.
- If Python is missing or older than 3.11, say what you found and pause Oksoko installation. First look for a compatible Python already installed. On Linux and macOS, make it available as `python3` for the installer shell. On Windows, the PowerShell installer checks PATH and registered Python installations. If a compatible version is unavailable, propose the platform's supported Python distribution. On Windows, choose a current-user installation and keep system Python in place. [Official Python downloads](https://www.python.org/downloads/)
- Describe the installer, source, and destination in plain language and get explicit approval before installing Python. Administrator actions and system package changes require explicit approval. The Oksoko installer itself runs as the current user. If device policy or file permissions block a step, explain which step and path are blocked and stop it. Continue with any permitted setup using an existing client. A symlinked HOME or override ancestor is supported. Keep the final Oksoko state and delivery directories as real directories.

### 2. Find command-line clients and offer account choices

1. Detect local clients without launching them. Run `PYTHONPATH="$SOURCE/src" python3 -B -m oksoko --json setup check` before installing, or `oksoko --json setup check` using the installed wrapper. It looks on PATH and in the providers' `~/.local/bin` launcher locations on Linux and macOS. If Python or this command is unavailable, use the shell check below. Report what is present and what would require an installation. An Antigravity IDE installation or IDE sign-in alone leaves managed Antigravity unavailable. For that, Oksoko needs the official `agy` CLI, a permitted profile, a Git project, and passing usage and credit checks.
2. Show four distinct outcomes. **Installed** means the executable was found. **Sign-in required** needs evidence from an already saved check or a separately approved check. Otherwise say **account status unchecked**. **Ready** requires verified sign-in and billing evidence plus eligibility for the requested project and scope. **Completed** requires verification of the specific setup action. If the user wants real work, offer the current client first and connect only profiles they explicitly select. One ready agent is sufficient. Skipping accounts leaves every unchecked account unused, including the current client.
3. For a selected missing client, describe the provider's supported installation method for the OS and architecture and where it will install. Wait for explicit approval before downloading or installing it. If the supported method is unavailable or permissions block it, report the reason, skip that client, and continue with the approved clients that work. After an approved install, repeat detection and check the CLI's `--version`. A successful version check establishes that the CLI starts. Verify its account separately in step 4. [Claude Code setup](https://code.claude.com/docs/en/setup) · [Codex CLI](https://developers.openai.com/codex/cli/) · [Google Antigravity](https://antigravity.google/)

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

Proceed only under the approved local plan. Set `SOURCE` to the approved absolute directory. Run the installer once if installation or repair is needed. If it refuses because `$HOME/.local/bin/oksoko` belongs to another program, report the conflict and stop. Keep using the absolute wrapper path so no shell startup file needs editing.

```bash
SOURCE=/absolute/path/to/approved/oksoko
bash "$SOURCE/scripts/install.sh"
OKSOKO="$HOME/.local/bin/oksoko"
"$OKSOKO" --version
"$OKSOKO" --help
```

Check that the version matches the approved source. A reviewed v0.8.2 checkout reports `oksoko 0.8.2`. Retain its commit or archive digest. To verify the task and deliverable flow with zero agents, run `"$OKSOKO" try --json` with Git available. It uses fake providers and a disposable local sample. The same simulation is available from the panel's **Try demo**. For the optional read-only MCP check below, use a fresh temporary project and state.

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

### 4. Set up the selected client and verify its scope

**Skill first.** In **Settings → Integrations**, select the client and preview **Oksoko Skill** install, update, or removal. Review the target and redacted diff, apply the unchanged preview after approval, and verify the installed state. For an approved terminal-free install without the panel, compare the reviewed `skills/oksoko/SKILL.md` with the intended destination, copy only that file after approval, and verify it matches. Use a fresh client session to verify the client discovers the skill by name. If discovery would dispatch provider work, leave that verification pending until separately approved.

| Originating client | Manual personal Skill destination | Optional local MCP registration |
|---|---|---|
| Claude Code | `~/.claude/skills/oksoko/SKILL.md` | Generated JSON for the selected user or local entry in `~/.claude.json`, or approved project scope in `.mcp.json`. |
| Codex | `~/.codex/skills/oksoko/SKILL.md` is the Panel destination and was discovered by Codex 0.179.0. For a manual install, verify the intended client discovers the selected location, including `~/.agents/skills/oksoko/SKILL.md` if used. | Generated TOML for the intended Codex profile, normally `~/.codex/config.toml`. |
| Antigravity | `~/.gemini/config/skills/oksoko/SKILL.md` | Use the generated stdio entry and the installed client's supported registration surface. Where available, check `agy mcp add --help` before registering in the intended profile. An ACP host can supply the generated entry during session creation. |

Use one Skill location for the intended client. If the panel's proposed destination differs from the intended native scope, confirm which location that installed client actually discovers before applying. Keep personal skills outside Oksoko-managed project copies. Check the installed client for support and mark unsupported steps `BLOCKED`. [Skill destinations and tools](docs/USAGE.md#add-the-oksoko-skill-to-an-originating-client)

The Panel targets the user's default home integrations. For a named client profile, generate the MCP preview with the CLI and review the actual native profile destination separately. [Client integrations and named profiles](docs/INSTALLATION.md#client-integrations-and-named-profiles)

For a noninteractive Codex session, obtain tool approval before launch. Enable only the shell actions or MCP tools approved for the selected project and scope. If the session's sandbox or tool permissions block an approved action, record it as `BLOCKED` and continue with the permitted checks.

**Assisted setup and upgrades.** Run the following steps yourself and explain the scope in chat.

During initial setup and upgrades, run `oksoko integrate --audit` to check the personal Skill and MCP configuration. Preview `oksoko integrate --apply` with explicit `--profiles` and `--mode`. Choose `skill_only` or `multi_project_readonly` as agreed. The default covers all discovered profiles and enables `multi_project_workflows`, which needs separate approval. After approval run `oksoko integrate --apply --confirm` with the same options. Keep the backup ID, reconnect and verify discovery. Preview `oksoko integrate --rollback <id>` before an approved `oksoko integrate --rollback <id> --confirm`. Stop if later edits conflict.

With `oksoko mcp-serve --multi-project`, call `oksoko_projects` when the target is ambiguous and ask the user to choose. Pass the canonical `project_path` on each project call. Never silently switch projects, even if a trace lookup fails.

For a changed directory identity at the registered path (ENV1), preview with `oksoko rebind` in that directory. Verify the project ID and replacement with the user. Run `oksoko rebind --confirm` only with approval and `can_rebind` true.

Codex user sessions may keep active MCP servers. Oksoko checks its own entry and disables MCP for managed Codex workers with `-c mcp_servers={}`.

**Optional single-project MCP.** Obtain approval for the exact client, native scope and registered project. Use the Panel preview or run `"$OKSOKO" --project "$PROJECT" --json integrate --dry-run` using the intended Oksoko state. Preserve the generated absolute command, arguments and environment, including a resolved `OKSOKO_HOME` when present. Confirm the canonical project path and read-only mode before applying. In the selected client, use tool discovery and project-scoped status to verify the same binding. Use the supported preview/remove path for a new entry. If you replaced an existing entry, privately back up and restore its approved prior values if rollback is needed. If an unrelated change intervened, merge only the Oksoko entry or stop.

**Real execution.** For selected profiles only, ask before running `oksoko agents inspect <profile> --json` or **Verify** in the setup panel. Follow the [Zero-Terminal Rule](#zero-terminal-rule) for sign-in or billing. Check the approved project and allowlist before the first run. Keep unverified profiles out. Read-only MCP exposes information. A separate opt-in and project, owner, and worker checks are required for external dispatch or shared workflows. [Local MCP procedure](docs/USAGE.md#5-local-mcp-server-for-native-cli-sessions) · [Oksoko Skill](skills/oksoko/SKILL.md)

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
With Git available, run `& $Oksoko try --json` to verify the offline simulated task. Follow the Windows rollback instructions if the version check fails. [Windows installation and rollback](docs/INSTALLATION.md#user-local-install-on-windows)

### 5. Update, verify, and uninstall

In a native originating chat, use the [Oksoko skill's pre-dispatch update check](skills/oksoko/SKILL.md#check-for-updates-before-forwarding-work) before reserving or starting a job, including shared workflows. If a newer release is known, ask the operator in that chat and apply only with explicit approval. Keep the intended request ID and reconnect to the new Oksoko process before forwarding the job. Continue immediately if the operator declines, update status is unknown, or the client is unattended.

For an older installed executable without update discovery, load the updated Oksoko skill or use the updater helper from a vetted [official release checkout](https://github.com/oksoko-ai/oksoko/releases). Follow the checkout's helper instructions and target the exact installed executable. Existing CLI, MCP, and ACP paths continue to work on older versions.

- **Update.** Use an approved new checkout or archive in a separate directory. Record the old source and keep it available. Close the affected fixture or approved local sessions, then run `bash "$NEW_SOURCE/scripts/install.sh"`. Repeat the offline check against fresh temporary state before using the update on a real project. Reinstall from the previous approved source if the wrapper check fails. When upgrading from v0.3.x or v0.7.5 to v0.7.10, back up the existing state before the first writable open. The main database migrates to schema 9. Restore the matching backup before returning to the earlier release. See [upgrade and rollback](docs/INSTALLATION.md#upgrade-and-rollback-from-v03x).
- **Uninstall.** Run `bash "$SOURCE/scripts/uninstall.sh"` and confirm the managed wrapper at `$HOME/.local/bin/oksoko` is gone. The ordinary uninstall retains Oksoko state, projects and native client configuration. If a native MCP entry was added, show the exact entry to remove and obtain approval before changing that configuration.
- **State removal.** Inspect the resolved directories with `oksoko paths`. Stop sessions, retain any needed backup and run `bash "$SOURCE/scripts/uninstall.sh" --purge-state --dry-run`. Present the plan and obtain explicit approval before running `--purge-state`. Purge accepts only independently verifiable unused state. Existing, mixed or uncertain content stays in place, including database files and populated runtime directories. Keep user projects outside Oksoko's managed state paths. See the [macOS state location and cleanup limitation](KNOWN_LIMITATIONS.md#current-limits).

## Türkçe

### Önce kullanım amacını seçin

Kullanıcı kendi yapay zekâ istemcisini, web panelini ve isteğe bağlı Telegram’ı birlikte seçebilir. Yalnızca yerel keşif yapın. Kurulu istemci, oturum gereksinimi, çalışmaya hazır ajan ve doğrulanmış kurulum adımını ayrı bildirin. Hesap kontrol edilmediyse bunu söyleyin. Tek hazır ajan yeterlidir. Hesap seçilmezse mevcut istemci dahil hiçbir hesabı kullanmayın. Hesapsız çevrimdışı demo gerçek projeye veya sağlayıcıya bağlanmaz.

Onaydan önce kaynak ve sürümü, kullanıcı kapsamını, hedef yolları, değişecek Oksoko girdilerini, servis etkisini ve geri alma adımlarını gösterin. Sohbette gizli değerleri maskeleyin. Mevcut kurulum ve eşleşen girdileri yeniden kullanın. Hedef değiştiyse yeni onay alın. Uygulama sonrasında gerçek sürümü, seçili istemcide beceri keşfini ve varsa MCP’nin salt okunur proje kapsamını doğrulayın. İstemciye özel yollar ve araçlar için [İngilizce kurulum adımına](#4-set-up-the-selected-client-and-verify-its-scope) bakın.

### Sıfır-Terminal Kuralı

**Temel kurulum için tek plan.** Depoya ve komut çalıştırmaya erişiminiz olmalı. Önce dosya yazmadan ve hesaplara bağlanmadan sistemi, mevcut kurulumu, Python ve Git’i, istemcileri, dolu portları ve servis kaydını inceleyin. Kaynağı, kalıcı klasörü, komut ve durum dizinlerini, kısayolları, otomatik başlatma ve yeniden başlatma değişikliklerini açıklayın. Klonlama ve kurulum öncesinde bu plan için bir kez onay alın. Örneğin “Kaynağı önerdiğim klasörde tutup kullanıcı komutunu otomatik başlatma olmadan kurayım ve geçici bir projede çevrimdışı doğrulayayım mı?” Plan değişmedikçe onayı tekrarlatmayın. Çakışma veya kapsam değişikliği olursa durun.

Kullanıcı isterse hesap seçimine geçin. Ek yazılım, giriş veya profil değişikliği, abonelik beyanı, ücret, MCP ayarı, proje aktarımı ve ilk gerçek ajan görevi için ayrı izin alın. Kişisel girişi kullanıcı tamamlar. Sohbette kimlik bilgisi istemeyin.

Teknik deneyimi olmayan biri yardım istediğinde veya kullanıcı yalnızca depo bağlantısını paylaşıp Oksoko’yu kurmanızı ve kendisine yol göstermenizi istediğinde bu kuralı uygulayın. Claude Code, Codex veya Antigravity’de yapacağınız işlemleri sade bir dille açıklayın, sohbetten onay alın ve tüm yerel komutları kendiniz çalıştırın. Sonuçları sohbetin dilinde kısa ve anlaşılır biçimde bildirin. Aşağıdaki komutları ve PowerShell bloklarını siz çalıştırın. Kullanıcının çalıştırması için sohbete komut yapıştırmayın. Kullanıcıdan terminal açmasını, `claude`, `codex login`, `agy`, `oksoko agents profile-add` veya `oksoko agents billing-ack` çalıştırmasını ya da `CLAUDE_CONFIG_DIR`, `CODEX_HOME` veya başka bir ortam değişkeni ayarlamasını asla istemeyin. Kullanıcıdan anahtar dosyası okumasını veya sayısal Telegram kimliği bulmasını istemeyin.

- **Oturum açma.** `oksoko auth signin start --provider <provider> [--profile NAME] --json` komutu `panel_required` döndürür. Eşleştirilmiş panelde **Ajanlar & Kota** bölümünü açın, hesabı seçin ve **Tek Tıkla Oturum Aç ↗** düğmesine basın. Cihaz veya dönüş kodu istenirse işlemi orada tamamlayın. `oksoko auth signin status <flow_id> --json` bağlantıyı ve kodu göstermez. Kimlik bilgilerini gizli tutun. İş göndermeden önce seçilen profil ve proje için ücretlendirme ve yönlendirme uygunluğunu doğrulayın.
- **Ayar çakışması (`settings_override`).** Ayrı bir temiz profilin mevcut ayarları koruyacağını açıklayın. Bir kez onay isteyin ve `oksoko agents profile-create-clean <provider> --confirm` komutunu kendiniz çalıştırın. Eşleştirilmiş panelde komutun döndürdüğü profili seçin. Kullanıcı ayrı bir hesap isterse de aynı temiz profil akışını izleyin.
- **Doğrulanmamış abonelik (`billing_unverified`).** Oksoko’nun ücretli API’den ayrı olan sağlayıcı aboneliğini kullandığını açıklayın. Seçili hesabın abonelik kullandığını ve aşım ücretlerinin kapalı olduğunu açıkça “evet” diyerek onaylamasını isteyin. Ardından `oksoko agents billing-ack <profile> --confirm` komutunu kendiniz çalıştırın. Ücretli API’ye geri dönüşü kapalı tutun ve profili kullanmadan önce yeniden doğrulayın.
- **İsteğe bağlı Web Paneli.** Onaylı planda ayrı süreçte masaüstünde `oksoko web --open`, ekransız sunucu veya telefon için `oksoko web --pair` komutunu kendiniz çalıştırın. Eşleştirme için sohbette yalnızca 8 karakterli eşleştirme kodunu paylaşın. Erişim anahtarlarını gizli tutun.
- **İsteğe bağlı Telegram.** Panel’de **Ayarlar → Telegram** bölümünü açın. Kullanıcı BotFather token’ını gizli alana girer, QR kodunu tarar veya eşleme bağlantısını açar ve görünen hesabı Panel’de onaylar. Botu kontrol etmek veya başlatmak için Panel’deki servis düğmelerini kullanın. Token’ı ve ham durum çıktısını sohbete taşımayın.

Bu işlemlere başlamadan önce kurulu komutun gerekli özellikleri desteklediğini kontrol edin. Bir komut kullanılamıyorsa, yerel çalıştırma engellenmişse veya eşleştirilmiş panelde oturum açma başlatılamıyorsa etkilenen adımı sade bir dille bildirin ve çalışan, onaylı adımlarla devam edin. Sıfır-terminal kuralını uygulamayı sürdürün. Bu kılavuz Linux, macOS ve Windows’ta kullanıcı düzeyinde kurulum yapar. `PASS`, `FAIL` ya da `BLOCKED` durumunu çıkış kodu veya gerekçesiyle doğrulama notlarınıza kaydedin.

### Kurulumu bekletmeden paneli başlatma

Önce ayarlı portu ve mevcut servisi kontrol edin. Varsayılan adres `127.0.0.1:8765`. Adresi başka bir uygulama kullanıyorsa durun. Sunucu komutlarını bağımsız, izlenebilir süreçte başlatın. Yerel adreste `GET /` isteğiyle HTTP 200 ve Oksoko sayfasını sınırlı süre boyunca (örneğin 45 saniye) kontrol edin. Zaman aşımını veya erken kapanmayı bildirin. Süreç kimliğini ve özel çıktıyı kullanıcı için saklayın. Süre dolunca ikinci kopya başlatmayın.

- **Kurulu servis.** Mevcut servisi ve portu kullanın. Masaüstünde `oksoko web open` kayıtlı servisi başlatabilir. Servis bulunmazsa komut ön planda kalabilir.
- **Servissiz masaüstü.** `oksoko web --open` ön planda sunucu başlatır. Ayrı bir iş olarak çalıştırıp nasıl durdurulacağını açıklayın. Temel POSIX komut kurulumu otomatik başlatmayı açmaz.
- **Ekransız sunucu.** Çalışan panel için `oksoko web pair`, yeni panel için ayrı süreçte `oksoko web --pair` kullanın. Yerel adrese onaylı özel bağlantıyla erişin. Yalnızca kısa süreli eşleştirme kodunu sahibine özel olarak iletin. Portu veya erişim anahtarını dışarı açmayın.

Yeniden kurulumda tek servis kaydı ve tek yanıt veren dinleyici olduğunu kontrol edin. Takılan açılışı düzeltmek için ikinci servis oluşturmayın.

### 1. Kaynağı ve ortamı doğrula

- Yalnızca depo adresi ve kurulum isteği verilmişse kullanıcının paylaştığı GitHub HTTPS adresini kullanın. Kalıcı ve yeni bir mutlak dizine `GIT_TERMINAL_PROMPT=0 git clone -- "$REPOSITORY_URL" "$SOURCE"` ile alın. Kimlik doğrulama gerekirse durup onay isteyin. `git -C "$SOURCE" rev-parse HEAD` çıktısını kaydedin ve kurulum betiğini çalıştırmadan önce inceleyin. Onaylı checkout veya açılmış denetim arşivi hazırsa onun mutlak yolunu kullanın. Başlamadan önce istenen commit’i veya arşiv SHA-256 özetini karşılaştırın. Kurulan komut bu konumdaki kaynak dosyalarını kullandığı için dizini yerinde tutun.
- Kullanıcı bir sürüm etiketi veya GitHub sürüm sayfası paylaşırsa depoyu klonlayın ve kurulumdan önce belirtilen etikete geçin. `HEAD` ile etiketin commit’ini ve kurulum sonrası sürüm numarasını doğrulayın.
- Linux ve macOS’ta `uname -s`, `uname -m` ve `python3 --version` ile platformu ve Python’u kontrol edin. Yukarıdaki Python kontrol komutu en az 3.11 gerektirir. Windows kurulumu ve çevrimdışı doğrulama için [PowerShell adımlarını](#windows-powershell-1) izleyin. Linux varsayılan olarak kullanıcının XDG dizinlerini, macOS ise XDG veya `OKSOKO_HOME` ile değiştirilmedikçe `~/Library` altındaki dizinleri kullanır. Kurulum, sürüm denetimini geçen Python yorumlayıcısının mutlak yolunu kaydeder. Yürütülebilir dosya taşınırsa kurulum betiğini yeniden çalıştırın. Git çalışma alanları ve yazma yetkili worker teslimatları için Git gerekir. Çevrimdışı CHAT kontrolü Git olmadan yapılabilir.
- Python yoksa veya sürümü 3.11’den eskiyse ne bulduğunuzu söyleyin ve Oksoko kurulumunu bekletin. Önce cihazda uygun bir Python sürümü arayın. Linux ve macOS’ta kurulum kabuğunda `python3` olarak erişilebilir olmasını sağlayın. Windows’ta PowerShell betiği PATH’i ve kayıtlı Python kurulumlarını denetler. Uygun sürüm yoksa işletim sisteminin desteklediği Python dağıtımını önerin. Windows’ta mevcut sistem Python’unu koruyup yalnızca geçerli kullanıcı için kurulum yapın. [Resmî Python indirmeleri](https://www.python.org/downloads/)
- Python kurmadan önce kurucuyu, kaynağını ve kurulum konumunu sade bir dille açıklayıp açık onay alın. Yönetici işlemleri ve sistem paketi değişiklikleri açık onay gerektirir. Oksoko betiği mevcut kullanıcıyla çalışır. Cihaz politikası veya dosya izinleri engel olursa hangi adımın ve yolun etkilendiğini açıklayıp o adımı durdurun. Mevcut istemciyle izin verilen adımlara devam edin. HOME veya durum yolu için sembolik bağlantılı üst dizinler kullanılabilir. Oksoko durum ve teslimat dizinleri gerçek dizin olarak kalmalıdır.

### 2. Komut satırı istemcilerini bul ve hesap seçeneklerini sun

1. Yerel istemcileri açmadan tespit edin. Oksoko kurulumundan önce `PYTHONPATH="$SOURCE/src" python3 -B -m oksoko --json setup check`, kurulumdan sonra kurulu komutla `oksoko --json setup check` çalıştırın. Komut, Linux ve macOS’ta PATH ve sağlayıcıların `~/.local/bin` konumlarına bakar. Python veya bu komut yoksa yukarıdaki kabuk döngüsünü kullanın. Bulunan ve kurulum gerektiren istemcileri belirtin. Yalnızca Antigravity IDE’nin kurulu olması veya IDE’de oturum açılmış olmasıyla Oksoko görev çalıştıramaz. Bunun için resmî `agy` komut satırı istemcisi, izinli profil, Git projesi ve başarılı kullanım ve kredi kontrolleri gerekir.
2. İsteğe bağlı hesap kurulumu için istemcisi eksik olanlar dahil, kullanıcının hangi hesapları bağlamak istediğini bir kez sorun. Örneğin “Oksoko hangi hesaplarınızı kullansın? Şu an kullandığınız istemciyi kontrol edebiliriz. Hesabınız varsa Claude Code, Codex veya Antigravity ekleyebilir ya da bunları şimdilik atlayabiliriz.” Seçenekleri cihazda bulduklarınıza göre açıklayın. Kullanıcı hesapları atlarsa mevcut istemci dahil hiçbir hesabı kullanmadan çevrimdışı devam edin. Atlanan istemcileri projeye eklemeyin.
3. Seçilen istemci eksikse sağlayıcının işletim sistemi ve işlemci için desteklediği kurulum yolunu ve hedef konumu sade bir dille açıklayın. İndirmeden veya kurmadan önce açık onay bekleyin. Desteklenen yöntem yoksa veya izinler engel olursa gerekçeyi açıklayıp o istemciyi atlayın ve çalışan onaylı istemcilerle devam edin. Onaylı kurulumdan sonra istemciyi yeniden arayın ve `--version` ile açıldığını kontrol edin. Hesabı 4. adımda ayrıca doğrulayın. [Claude Code kurulumu](https://code.claude.com/docs/en/setup) · [Codex CLI](https://developers.openai.com/codex/cli/) · [Google Antigravity](https://antigravity.google/)

### 3. Oksoko’yu kur ve çevrimdışı doğrula

1. Yalnızca onaylı yerel planla ilerleyin. Yukarıdaki kurulum bloğunda `SOURCE` değişkenine onaylı mutlak yolu verin. Kurucu `$HOME/.local/bin/oksoko` üzerinde başka bir programa ait dosya nedeniyle durursa çakışmayı bildirin. Mutlak komut yolunu kullanın ve kabuk başlangıç dosyalarını değiştirmeyin.
2. `--version` ve `--help` sonucunu kontrol edin. v0.8.2 için `oksoko 0.8.2` beklenir. Onaylı kaynak commit’ini veya arşiv özetini kaydedin.
3. Yeni bir kabukta yukarıdaki geçici proje ve izole durum bloğunu çalıştırın. Proje yolunu, boş görev listesini, etkin lease olmamasını ve MCP keşfinde `oksoko_status`, `oksoko_quota`, `oksoko_trace`, `oksoko_route_explain` ve `oksoko_read_memory` araçlarını doğrulayın. Araç keşfi bu araçları çağırmaz. Sağlayıcı CLI’larını başlatabilecek `run`, `doctor`, `agents`, `quota` ve MCP kota çağrılarını çevrimdışı kontrolde kullanmayın. Gerçek projede yalnızca kullanıcının onayladığı sağlayıcıları kaydedin.

### 4. Oturumu doğrula ve yerel MCP yapılandırmasını öner

1. İkinci adımda seçilen hesapları kullanın ve hedef proje ile profili teyit edin. Giriş veya temiz profil gerekiyorsa yukarıdaki [Sıfır-Terminal Kuralı](#sıfır-terminal-kuralı) adımlarını izleyin.
2. Sağlayıcıya bağlanabilecek kontroller için onay alın ve `oksoko agents inspect <profile> --json` ile yalnızca seçilen profilin oturumunu ve faturalama bilgilerini kontrol edin. Kullanıcı paneli seçtiyse ancak sağlayıcı kontrolüne açıkça izin verdikten sonra aynı profil için **Doğrula** düğmesini kullanın. Her seçili profilin sonucunu kontrol edin ve erişilemeyen veya doğrulanamayan profilleri dışarıda bırakın. Panel yeniden açılırsa veya hesap değişirse doğrulamayı tekrarlayın. Ayrıca onaylanan canlı doğrulamada abonelik kullanın, aşım ücretlerini ve ücretli API’ye geri dönüşü kapalı tutun. [Canlı doğrulama planı](docs/RELEASE_V1_CHECKLIST.md)
3. Gerçek proje kaydını oluşturmadan veya değiştirmeden önce onay isteyin. Hedef Oksoko durumuyla `"$OKSOKO" --project "$PROJECT" --json integrate --dry-run` çalıştırın.
4. Önerilen girdiyi açıklayın ve etkilenecek profil ya da dosyayı belirtin. Üretilen mutlak komutu, argüman listesini ve ortamı koruyun. Son argümanlar projenin mutlak yolunu ve salt okunur kipi belirler. `OKSOKO_HOME` ayarlanmışsa teklif, kurulum kabuğunun ortamını devralmayan istemciler için çözümlenmiş değeri taşır.
5. Claude Code için JSON girdisini, seçilen kullanıcı veya yerel kapsamda `~/.claude.json` ya da proje kapsamında `.mcp.json` için önerin. Codex için seçilen profilde TOML girdisini (`~/.codex/config.toml`) kullanın. Antigravity için dry-run yerel stdio komutunu verir (ortam değişkeni varken `=` içeren yolları güvenli biçimde sarar). İlgili proje ve etkin durum için değiştirilmemiş salt okunur Oksoko girdisinin uygulanması yönetilen Claude/Codex çalıştırmalarıyla uyumludur. Codex kullanıcı oturumunda etkin MCP sunucuları kalabilir. Oksoko kendi girdisini doğrular ve yönettiği Codex çalışanlarında `-c mcp_servers={}` ile tüm MCP sunucularını devre dışı bırakır. Salt okunur MCP önizlemesi yönetilen görev yetkisi vermez. Yönetilen `agy` çalıştırmaları proje, izolasyon ve faturalama kontrollerinden geçer. Kurulu istemci sürümünde desteklenen bir kayıt yolu yoksa adımı `BLOCKED` olarak kaydedin.
6. Mevcut yapılandırmayı veya aynı adlı girdiyi değiştirmeden ve istemciyi yeniden başlatmadan önce açık onay bekleyin. Onaydan sonra diğer girdileri ve geri yüklenebilir önceki kopyayı koruyun. Maskelenmiş farkı, araç keşfini ve proje bağını doğrulayın. İstemci bir model veya sağlayıcı çağrısı gerektiriyorsa o işlem için ayrıca onay isteyin.

### İstemci güncellemeleri ve proje kurtarma

Aşağıdaki işlemleri kullanıcı adına yürütün ve kapsamı sohbette açıklayın.

İlk kurulumda ve her yükseltmede `oksoko integrate --audit` ile kişisel Skill ve MCP uyumluluğunu denetleyin. `oksoko integrate --apply` ile önizleme yaparken `--profiles` ve `--mode` seçeneklerini açıkça belirtin. Kullanıcının seçimine göre `skill_only` veya `multi_project_readonly` kullanın. Varsayılan ayarlar bulunan tüm profilleri kapsar ve ayrıca onay gerektiren `multi_project_workflows` kipini açar. Onaydan sonra aynı seçeneklerle `oksoko integrate --apply --confirm` çalıştırın. Yedek kimliğini saklayın, yeniden bağlanın ve istemcinin araçları gördüğünü doğrulayın. Geri alma işlemini `oksoko integrate --rollback <id>` ile inceleyin. Onaydan sonra `oksoko integrate --rollback <id> --confirm` çalıştırın. Sonraki düzenlemelerle çakışma varsa durun.

`oksoko mcp-serve --multi-project` kullanırken hedef belirsizse `oksoko_projects` aracını çağırın ve kullanıcıdan projeyi seçmesini isteyin. Her proje çağrısında kayıtlı tam yolu `project_path` olarak iletin. Görev izi bulunamasa bile kullanıcıya sormadan başka projeye geçmeyin.

Kayıtlı yoldaki dizinin kimliği değiştiyse (ENV1) o dizinde `oksoko rebind` ile salt okunur önizleme yapın. Proje kimliğini ve yeni dizini kullanıcıyla doğrulayın. Yalnızca kullanıcı onay verirse ve `can_rebind` doğruysa `oksoko rebind --confirm` çalıştırın.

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

- **Güncelleme.** Yeni onaylı kaynağı ayrı bir dizine açın. Önceki kaynağı kaydedin ve saklayın. Etkilenen oturumları kapattıktan sonra `bash "$NEW_SOURCE/scripts/install.sh"` çalıştırın. Gerçek projeye geçmeden önce yeni geçici durum diziniyle çevrimdışı doğrulamayı tekrarlayın. Komut doğrulanamazsa önceki onaylı kaynaktan yeniden kurun. v0.3.x veya v0.7.5’ten v0.7.10’e geçerken ilk yazılabilir açılıştan önce durumu yedekleyin. Ana veritabanı şema 9’e geçer. Önceki sürüme dönmeden önce o sürümün yedeğini geri yükleyin. [Güncelleme ve geri alma adımlarına](docs/INSTALLATION.md#upgrade-and-rollback-from-v03x) bakın.
- **Kaldırma.** `bash "$SOURCE/scripts/uninstall.sh"` çalıştırın ve yönetilen `$HOME/.local/bin/oksoko` dosyasının kaldırıldığını doğrulayın. Varsayılan kaldırma durumu, projeleri ve istemci ayarlarını korur. Eklenmiş MCP girdisini kaldırmak için tam girdiyi gösterip ayrıca onay isteyin.
- **Durumu silme.** Önce `oksoko paths` ile çözümlenmiş dizinleri görün. Oturumları durdurup gerekli yedeği saklayın ve `bash "$SOURCE/scripts/uninstall.sh" --purge-state --dry-run` çalıştırın. Silme planını gösterip açık onay aldıktan sonra `--purge-state` kullanın. Purge yalnızca sahipliği kanıtlanan ve kullanılmamış durum dizinlerini kaldırır. Önceden var olan, karma veya belirsiz içerikler, veritabanı ve dolu çalışma dizinleri korunur. Kullanıcı projelerini Oksoko’nun yönettiği durum dizinleri dışında tutun. [macOS durum yolu ve temizleme sınırlamasına](KNOWN_LIMITATIONS.md#current-limits) bakın.
