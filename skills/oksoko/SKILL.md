---
name: oksoko
description: Use Oksoko with official provider CLI profiles, preview local client configuration, and submit and verify bounded work through the CLI or an operator-enabled experimental MCP server.
---

# Oksoko

Use the current conversation language for setup questions and results. For existing installations, check `oksoko --version`, the relevant `--help`, and MCP tool discovery before using experimental capabilities.

## Setup · Kurulum

[English](#english) · [Türkçe](#türkçe)

### English

1. If Oksoko is missing, use `AI_INSTALL.md` in the approved Oksoko source. Check for Python 3.11 or newer. If Python is missing or too old, report what you found and look for a compatible version already installed. Otherwise propose a supported Linux distribution package or the official macOS or Windows Python installer. Show the command or installer, source, and destination and get explicit approval before installing Python, changing system packages, or taking administrator action. If permissions or device policy block the step, explain the blocker and continue with any permitted setup. [Official Python downloads](https://www.python.org/downloads/)
2. Find `claude`, `codex`, and `agy` without launching them. Use `oksoko --json setup check`, or check PATH and the executable launchers under `~/.local/bin` on Linux and macOS if Oksoko or a compatible Python is unavailable. Tell the user which command-line clients you found. If only the Antigravity IDE is present, say that managed tasks need the official `agy` CLI and its own verified session.
3. Ask once which accounts to connect, including accounts whose clients are missing. Offer the current client and let the user skip any or all additions. For a selected missing client, show the provider-supported installation method for the device, the command or installer, and the destination. Get explicit approval before downloading or installing it. If the official method is unavailable or blocked, leave that client out and continue with an approved client that works, or finish offline setup. After installation, check that the executable is found and that `--version` succeeds. [Claude Code setup](https://code.claude.com/docs/en/setup) · [Codex CLI](https://developers.openai.com/codex/cli/) · [Google Antigravity](https://antigravity.google/)

#### Native sign-in and profiles

Ask for approval if sign-in is needed. The operator signs in personally through the official Claude Code (`claude`), Codex (`codex login`), or Antigravity (`agy` in a system terminal) flow. Use a subscription with overage disabled and keep paid API fallback disabled. Leave passwords, tokens, and OAuth material in the native login flow. Keep credential files out of prompts, logs, and project checkouts. Provider diagnostics such as `oksoko agents` and `oksoko quota` can contact the provider. Obtain approval before live checks and submit work within the operator's authorization.

- Use `claude`, `codex`, or `agy` as the profile ID for the provider's default native login.
- For a named profile, use a separate absolute, user-owned directory with mode `0700`. Keep it clear of the provider's default configuration, other profile roots, registered projects, and Oksoko state. The root must not contain the user's home directory. Use `oksoko --json paths` to locate Oksoko state without creating it.
- For a named profile, have the operator sign in with `CLAUDE_CONFIG_DIR` for `claude`, `CODEX_HOME` for `codex`, or `HOME` for `agy` set to that profile's root. Antigravity keeps its account state under `.gemini` inside that root. With approval, register the root with `oksoko agents profile-add NAME --provider PROVIDER --config-root ABSOLUTE_DIR --confirm` and check the profile ID with `oksoko agents profile-list`. Use a provider-prefixed name such as `codex-2`.
- Check sign-in in the same profile and have the operator confirm the active account in the native client. With approval for provider checks, use `claude auth status` or `codex login status` in that profile and keep raw account details private. In Panel setup, select the intended profile and choose **Verify selected profiles** to check the session Oksoko will use, including for Antigravity. If verification fails, report the reason and leave the profile out until it verifies. Repeat after switching accounts or restarting the Panel.
- Register or update the intended project allowlist with operator approval using `oksoko init --allow` or `oksoko config --allow`. Preserve existing approved entries when updating it. Antigravity requires a Git checkout with a commit and passing usage and credit checks. If Oksoko requires `oksoko agents billing-ack PROFILE --confirm`, have the operator confirm the applicable billing conditions for that profile first.

### Türkçe

1. Oksoko kurulu değilse onaylı Oksoko kaynağındaki `AI_INSTALL.md` dosyasını izleyin. Python 3.11 veya daha yeni bir sürüm arayın. Python eksik veya eskiyse bulduğunuzu söyleyin ve önce cihazda kurulu uygun bir sürüm arayın. Yoksa Linux dağıtımının desteklediği paketi ya da macOS veya Windows için resmî Python kurucusunu önerin. Komutu veya kurucuyu, kaynağını ve hedef konumu gösterin. Python kurmadan, sistem paketlerini değiştirmeden veya yönetici yetkisi kullanmadan önce açık onay alın. Cihaz politikası veya izinler bir adımı engellerse gerekçeyi açıklayın ve izin verilen adımlara devam edin. [Resmî Python indirmeleri](https://www.python.org/downloads/)
2. `claude`, `codex` ve `agy` komutlarını açmadan arayın. `oksoko --json setup check` kullanın. Oksoko veya uygun Python yoksa Linux ve macOS’ta PATH’e ve `~/.local/bin` altındaki çalıştırılabilir dosyalara bakın. Bulduğunuz komut satırı istemcilerini kullanıcıya söyleyin. Yalnızca Antigravity IDE varsa, yönetilen görevler için resmî `agy` istemcisinin ve o istemcide doğrulanmış bir oturumun gerektiğini belirtin.
3. İstemcisi kurulu olmayanlar dahil, hangi hesapların bağlanacağını bir kez sorun. Mevcut istemciyi önerin ve kullanıcının istediği eklemeleri veya tümünü atlamasına izin verin. Seçilen istemci eksikse sağlayıcının cihaz için desteklediği kurulum yolunu, komutu veya kurucuyu ve hedef konumu gösterin. İndirmeden veya kurmadan önce açık onay alın. Resmî yöntem kullanılamıyorsa veya engelliyse o istemciyi dışarıda bırakın. Çalışan ve onaylı bir istemciyle devam edin veya çevrimdışı kurulumu tamamlayın. Kurulumdan sonra komutun bulunduğunu ve `--version` kontrolünün başarılı olduğunu doğrulayın. [Claude Code kurulumu](https://code.claude.com/docs/en/setup) · [Codex CLI](https://developers.openai.com/codex/cli/) · [Google Antigravity](https://antigravity.google/)

#### Oturum açma ve profiller

Giriş gerekiyorsa onay isteyin. Kullanıcı resmî Claude Code (`claude`), Codex (`codex login`) veya Antigravity (`agy`, sistem terminalinde) akışında bizzat giriş yapar. Abonelik kullanın, aşım ücretlerini ve ücretli API’ye geri dönüşü kapalı tutun. Parola, token ve OAuth bilgileri resmî giriş akışında kalmalıdır. Kimlik bilgisi dosyalarını istemlere, günlüklere veya proje kopyalarına taşımayın. `oksoko agents` ve `oksoko quota` gibi komutlar sağlayıcıya bağlanabilir. Canlı kontroller için onay alın ve görevleri kullanıcının verdiği yetki kapsamında gönderin.

- Varsayılan oturum için profil kimliği olarak `claude`, `codex` veya `agy` kullanın.
- Adlandırılmış profil için kullanıcıya ait, mutlak yola sahip ve izinleri `0700` olan ayrı bir dizin kullanın. Bu dizini varsayılan sağlayıcı ayarlarından, diğer profillerden, kayıtlı projelerden ve Oksoko durumundan ayrı tutun. Profil dizini kullanıcının ev dizinini kapsamamalıdır. Durum yolunu oluşturmadan görmek için `oksoko --json paths` kullanın.
- Kullanıcı giriş yaparken `claude` için `CLAUDE_CONFIG_DIR`, `codex` için `CODEX_HOME`, `agy` için `HOME` değişkenini profil dizinine ayarlayın. Antigravity hesap durumunu bu dizindeki `.gemini` altında tutar. Onayla birlikte `oksoko agents profile-add NAME --provider PROVIDER --config-root ABSOLUTE_DIR --confirm` ile profili kaydedin ve `oksoko agents profile-list` ile profil kimliğini kontrol edin. `codex-2` gibi sağlayıcı adıyla başlayan bir isim kullanın.
- Aynı profilde oturumun açık olduğunu kontrol edin ve kullanıcıdan istemcide etkin hesabı teyit etmesini isteyin. Sağlayıcı kontrolleri için onay aldıktan sonra aynı profilde `claude auth status` veya `codex login status` kullanın ve ham hesap bilgilerini paylaşmayın. Panelin kurulum ekranında hedef profili seçip **Seçili profilleri doğrula** düğmesini kullanın. Bu adım Antigravity dahil Oksoko’nun kullanacağı oturumu kontrol eder. Doğrulama başarısızsa nedenini açıklayın ve profil doğrulanana kadar onu dışarıda bırakın. Hesap değişince veya Panel yeniden açılınca kontrolü tekrarlayın.
- Projenin izinli profil listesini kullanıcı onayıyla `oksoko init --allow` veya `oksoko config --allow` ile düzenleyin. Mevcut onaylı profilleri koruyun. Antigravity için commit içeren bir Git projesi ve başarılı kullanım ve kredi kontrolleri gerekir. Oksoko `oksoko agents billing-ack PROFILE --confirm` isterse önce kullanıcının o profilin faturalama koşullarını onaylamasını sağlayın.

## Preview client configuration

Run `oksoko --project "$PROJECT" --json integrate --dry-run` with the absolute project path and intended Oksoko state. Review the proposed read-only stdio entry and the selected client profile or file. Preserve the generated absolute command, arguments, and environment. The preview provides Claude Code JSON, Codex TOML, and the Antigravity server entry. Antigravity CLI can register the entry with `agy mcp add` in the intended native profile. An ACP host can pass the entry as a stdio server when creating a session. Apply client configuration and restart the session when authorized. After setup, discover tools and confirm the project binding.

## Check for updates before forwarding work

The native agent that receives the user's request checks Oksoko before reserving a job, submitting shared work, or starting execution. Pick the intended stable request ID first. Read `update` from `oksoko_external_worker_preflight`, or `_meta.oksokoUpdate` from the ACP `initialize` result. If cached status is unknown for an interactive request, refresh once using `oksoko_update_check` on an operator-enabled external MCP connection, including a workflow-only connection. A local operator can also run `oksoko --json update check --refresh` with the installed CLI. Keep unattended requests moving without a prompt.

When a newer release is known in an interactive session, show the installed version, available version and official release link. Ask the operator in the same chat whether to update before forwarding their request. Apply an update only with explicit approval and use the documented apply path if `apply_supported` is true. Continue immediately on the current installation if the operator declines, release status is unknown, or the request is unattended. After an approved update, reconnect to a newly started Oksoko process, verify its version and the same project and owner binding, then forward the original request with its original ID. For ACP use `_meta.idempotencyKey` and keep the same owner and worker binding across reconnects. If work was already sent, look up its existing receipt before retrying.

If an older binary has no updater or update capability, use this updated skill to guide discovery. Use `python3 -I -B /path/to/reviewed-release/scripts/update_from_legacy.py check` from a vetted
[official stable release checkout](https://github.com/oksoko-ai/oksoko/releases), with the old executable
on PATH. Use the helper's `apply VERSION --confirm` action only after the operator accepts the version and the
check reports `apply_supported`. For service-managed or packaged installs, use the installation owner's
deployment method and keep the request undispatched until the owner decides to continue. Apply still requires explicit approval. Older binaries keep their normal behavior when the update capability or helper is unavailable.

## Submit and verify bounded work

Agree on the project, profile, requested output, allowed paths and effects, permission scope, and timeout. Use `chat_only` for conversation, `read_only` for inspection, or `workspace_write` for explicitly approved edits. Keep the same idempotency key for the same request. This example uses an approved `codex-2` profile.

```bash
oksoko --project "$PROJECT" --json run --agent codex-2 --mode solo \
  --scope read_only --timeout 120 --idempotency-key "$REQUEST_KEY" \
  "Summarize README.md in five bullets and cite the relevant sections."
oksoko --project "$PROJECT" --json task-status "$REQUEST_KEY"
```

Record the task ID, check the final status and any required human action, and verify the output against the requested scope and source files. If the result is missing or interrupted, look up the existing request before starting another run. Use `--has-external-side-effects` when applicable so failover cannot blindly replay the task. For write-worker output, use `oksoko --project "$PROJECT" deliverables inspect TASK_ID`, review the changes, and run the relevant checks on the delivered changes. Apply only after approval with `deliverables apply TASK_ID --confirm --expect-manifest-sha256 APPROVED_DIGEST` against the same project.

## Experimental v0.4 local MCP

For a build that supports External Director, add `--external-worker PROFILE --external-owner-key-file ABSOLUTE_PATH --external-dispatch` to the integration dry run to preview a project-bound local stdio server. The owner key is 64 lowercase hexadecimal characters from a random generator in a private operator-owned file outside the project. Keep its contents out of requests and client responses. The single-worker path is read-only and uses the selected worker profile.

Use `oksoko_external_worker_preflight` to inspect the binding and cached quota. Use `oksoko_external_job_reserve` with a stable request ID, then `oksoko_external_job_start` with the returned job ID and the same description. Read the result with `oksoko_external_job_receipt`. Reconnect and look up the same receipt after interruption. Use `oksoko_external_job_cancel` for an authorized cancellation and check the returned state. Final provider admission happens at launch.

## Analysis and collaboration modes

When the installed build offers `oksoko work`, start the local queue with `oksoko work serve` if the web service is closed and the user requested a runner. Use `work submit --mode MODE --request-id ID`, `work status JOB_ID`, and `work cancel JOB_ID`. MCP exposes matching `oksoko_work_*` tools on an operator-enabled `--external-workflows` connection with an owner key and registered project. Both entry points share the panel job service. Use one request ID per intended job.

For Autopilot, collect a time with an explicit UTC offset, show the exact schedule to the user, and apply its displayed digest only after explicit approval with `work approve JOB_ID --digest DIGEST` or `oksoko_work_approve`. An approval applies to one proposed schedule.
