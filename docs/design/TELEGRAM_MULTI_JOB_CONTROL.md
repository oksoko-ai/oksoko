# Design note — v0.2 Work Package 3: Telegram multi-job control

**Status:** Phase 3a is implemented. Phase 3b adds quota decisions, result cleanup, and digest-bound deliverable review for TEAM write jobs. The engine uses a read-only coordinator for these jobs, including on resume. Free-text intent uses deterministic project matching. The model reader (D1) is deferred.
**Owner decisions so far:** Oksoko itself runs the jobs (option A, not T3). No commands to memorize: plain sentences plus buttons, with a Telegram Mini App panel later.

## 1. Problem

The owner wants to manage several AI jobs at once from the phone. Jobs span projects (Kırmızı Kalem, Oksoko), agents (Claude, Codex) and accounts (Codex Account 1/2). Today:

- Oksoko runs one blocking `oksoko run` per terminal. There is no service, notification channel or phone approval.
- Hermes (Telegram + Kanban) and T3 (threads, phone approvals) cover parts of this, but neither enforces Oksoko's guarantees:
  - quota pools, reserves and no silent paid fallback,
  - single director per project with fencing,
  - `needs_review` on uncertain side effects,
  - SHA-256 verified deliverables applied only on confirmation.

  The point of this package is to bring those guarantees to the phone.

Example day (owner's words, Turkish UI):

> **Owner:** "Kırmızı Kalem'de kayıt hatasını düzelt, bir de Oksoko'nun macOS testine bak."
> **Oksoko:** "2 iş başladı: #12 Kırmızı Kalem · Codex Hesap 2 · çalışıyor, #13 Oksoko · Claude · sırada." [Ayrıntı] [Durdur]
> **Oksoko:** "#12 bitti: 3 dosya değişti, testler geçti." [Değişikliği göster] [Uygula] [Reddet]
> **Oksoko:** "#13'te Claude'un kotası bitti. Codex Hesap 2 ile devam edeyim mi?" [Evet] [Bekle]

## 2. Principles

1. **No commands to memorize.** The owner writes plain sentences. Every message that needs a decision carries inline buttons. Slash commands may exist as hidden shortcuts but are never required.
2. **Oksoko executes.** Jobs go through `run_managed_task` (existing adapters, routing, quota, leases, checkpoints). Telegram is only an interface. It never gets a separate execution path.
3. **Safe by default.**
   - Write work from Telegram runs as an isolated worker (worktree + verified deliverable). It changes the owner's tree only after an explicit [Uygula].
   - SOLO `workspace_write` (direct edits to the main tree) is not offered from Telegram in this package.
4. **Human gates stay human.** Commit, push, merge, deploy and publishing are out of scope for Telegram. They remain terminal actions by the owner.
5. **Core stays stdlib-only.** Use the Telegram Bot API over `urllib` long polling: no webhook, no open port, no new dependency.

## 3. Components

| Component | Role |
|---|---|
| `oksoko bot` service (new) | Long-running process (systemd user unit, optional). Polls Telegram, keeps the job table, launches and watches jobs, sends messages. One instance per Oksoko home, guarded by a lock. |
| Job launcher | Starts each job as a child `oksoko --project <p> --json run …` process (argv list, never `shell=True`). Reuses all CLI guarantees and isolates crashes. Records pid/start-id like today's attempts. |
| Scheduler | Global cap (`max_concurrent_tasks`, already in config, default 2 on this 8 GB server). **Per project, one job runs at a time** (single-director lease), so the others queue with a visible "sırada" state. Different projects run in parallel. |
| Watcher | Polls the store (`tasks`, `events`, `deliverables`, quota pools) and turns state changes into messages: started, finished, `needs_review`, `paused_quota`, failed, deliverable ready. |
| Intent reader | Turns a sentence into a job request: project, task text, optional agent/account, read vs write. See §4. |
| Approvals | Button callbacks map to existing engine calls: `apply_deliverable`, `cancel_task`, `resume_project`, handover/fallback choices. |
| Mini App (phase 3) | Small read-mostly panel ("İşlerim") served by stdlib `http.server` on `127.0.0.1`, exposed tailnet-only via `tailscale serve`. Shows jobs, accounts and quotas. Actions still need button confirmation in chat. |

## 4. Understanding plain sentences

- **Deterministic first.** Button presses and replies to a job message ("#12 dur", or replying "dur" to it) need no model.
- **Project resolution.** Match names and aliases from registered projects ("Kırmızı Kalem" → `~/projects/kalem`). If ambiguous, ask with project buttons.
- **Model fallback for free text.** One cheap `chat_only` run returns a small JSON object `{project, task, agent?, write: bool}`. The bot then shows a confirmation card: "Kırmızı Kalem · Codex Hesap 2 · değişiklik yapabilir" [Başlat] [Düzenle] [İptal]. Nothing starts without [Başlat].
  - Cost: one short model turn per new request.
  - Model and account: decided in §8 (D1).
- Status questions ("işler ne durumda?") are answered from the store without a model.

## 5. Security

- **Bot token:** The owner enters it in a terminal (`oksoko bot setup`). It is stored in a `0600` file under the Oksoko config root, never in chat, logs or the repo. It is redacted like other secrets.
- **Who may talk:** Allowlist of the owner's Telegram user id. Private chats only, groups ignored. Unknown senders get no reply and an audit event.
- **Buttons:**
  - Callback data is an opaque id that points to a server-side record (action, job, expiry, used flag) in SQLite.
  - Each callback is single-use and expires (e.g. 24 h).
  - An approval applies only the exact deliverable SHA-256 that was shown. If the deliverable changed, the old button is dead.
- **What is sent:** Summaries, file names and test results, all redacted. Diffs are opt-in per message ([Değişikliği göster]) and size-capped. Telegram chats are not end-to-end encrypted; the docs and setup must say so.
- **Lifecycle:**
  - No arbitrary shell, no new providers or profiles, no account log-in from Telegram.
  - A [Durdur] maps to `cancel_task`: process-group termination, as today.
  - Restarting the service reconciles stale attempts with the existing reboot logic.
- **Separate bot:** Hermes already polls its own bot token. Telegram allows one poller per token, so Oksoko needs its **own bot** (a second BotFather bot).

## 6. Accounts and quota in messages

- Routing uses existing MAX_QUOTA and auth profiles (`codex`, `codex-2`, `claude`). Each job card names the agent and account.
- On exhaustion the existing `paused_quota` path holds the job. The bot then asks with buttons: [Diğer hesapla devam] [Reset'i bekle].
  - No automatic same-provider account switch from the bot: the owner chooses with the buttons (§8 D2). `cross_account_failover` stays `false`.
- Cross-provider failover follows the current project policy and the `needs_review` rules for side effects.

## 7. Phasing and acceptance

| Phase | Scope | Acceptance |
|---|---|---|
| **3a** | `oksoko bot setup|run`, allowlist, plain-sentence → confirmation card → job start, finish/fail notifications, [Durdur], status questions. One project at a time. | Fake Telegram API tests (no network): unknown sender ignored, replayed or expired callback rejected, job lifecycle messages, crash/restart reconcile. Live: one read-only job on a fixture from the phone. |
| **3b** | Parallel jobs across projects with queueing, deliverable cards with [Uygula]/[Reddet] bound to the SHA-256, quota and account prompts. | Two projects in parallel, a same-project job queues, apply only matching digest, `paused_quota` prompt. |
| **3c** (implemented) | Mini App "İşlerim" panel over tailnet. | Panel lists jobs/quotas. Actions still require a chat confirmation. Offline tests pass; live tailnet check pending. |

Each phase: full test suite after every change (`AGENTS.md`), local commits only with the owner's approval, no push without "pushla".

Offline tests cover Phase 3b write launch arguments and deliverable review using a fake launcher. Live write acceptance is pending.

## 8. Owner decisions (2026-11-30)

1. **D1 — Intent model:** Deterministic handling first (buttons, replies to a job, status questions need no model). For a new free-text request, one `chat_only` turn on the fastest, cheapest available model of the account with the most remaining quota at that moment, at low reasoning effort. The result is only a proposal: nothing starts without [Başlat] on the confirmation card.
2. **D2 — Account switch on exhausted quota:** Ask with buttons ([Diğer hesapla devam] [Reset'i bekle]); no automatic same-provider switch. `cross_account_failover` stays `false`, so terminal runs are unchanged. An opt-in "switch without asking" setting may be added later. (Hermes and T3 keep their own automatic switching; this decision does not affect them.)
3. **D3 — Concurrency:** Global limit 2, configurable (`max_concurrent_tasks`). Per project, one job at a time; the others queue.
4. **D4 — Language:** Turkish first, then English, then general multi-language support. All bot strings live in one message catalogue from the start; code, logs and technical docs stay English (`AGENTS.md`).
