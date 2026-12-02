# Oksoko Project Instructions (`AGENTS.md`)

This repository is the source code of **Oksoko**, a self-hosted, provider-independent, quota-aware multi-agent orchestration platform.

## Working Rules
- **Language:** Source code, CLI output, tests, commit messages, and technical documentation are written in **English**.
- **Core Independence:** Never introduce a mandatory dependency on any AI provider SDK, paid API key, or third-party orchestrator (such as Hermes Agent) inside `src/oksoko/`.
- **Zero Runtime Dependencies (v0.1):** Keep `src/oksoko/` runnable with Python 3.11+ standard library only.
- **Safety First:**
  - Never use `shell=True` for executing agent CLIs or user-provided prompts.
  - Never silently modify, stash, or reset a user's dirty Git working tree.
  - Never scrape cookies, extract OAuth tokens from other tools, or bypass provider usage limits.
  - Never print or commit credentials, API keys, `.env` values, or personal tokens.
- **Memory Discipline:** Read `devam.md` before starting substantial work and update it after completed milestones without erasing manual user notes.
  - Exception: when you run as an Oksoko-managed worker in an isolated worktree, do not create or modify `devam.md`. It is ignored by Git, so a worker change makes the deliverable wait for review. Put notes in your final summary instead; the director or the owner updates `devam.md`.
- **Testing:** Run `PYTHONPATH=src python3 -B -W default -m unittest discover -s tests -v` after every change. Keep fake-adapter tests deterministic and separate from real CLI smoke tests.

Use a separate checkout for the running Oksoko installation. Apply deliveries, run write directors and verify changes in a development checkout. Update the installed source from a reviewed commit.
