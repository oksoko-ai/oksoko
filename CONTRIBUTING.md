# Contributing to Oksoko

Thank you for your interest in contributing to **Oksoko**!

## Development Setup

Oksoko Core uses Python 3.11+ standard library with zero runtime dependencies.

```bash
git clone https://github.com/oksoko-ai/oksoko.git
cd oksoko
PYTHONPATH=src python3 -B -W default -m unittest discover -s tests -v
```

## Contribution Guidelines

1. **Preserve Core Independence:** Core modules in `src/oksoko/` must never depend on a specific AI provider SDK or external orchestrator.
2. **Adapter Changes:** Every new adapter must implement `BaseAdapter` in `src/oksoko/adapters/base.py`, declare explicit capabilities (marking unsupported features as `unsupported`), and ship deterministic unit tests without requiring live credentials.
3. **Security Hygiene:** Never commit API keys, session tokens, `.env` files, or private logs. Keep all subprocess invocations argument-array based (`shell=False`).
4. **Documentation & Tests:** Update docs and add deterministic tests for all new behavior. Separate simulated tests from real CLI verification reports.
5. **License:** All contributions are licensed under the Elastic License 2.0 (ELv2) (`Elastic-2.0`).

Install from checkout A and keep it separate while developing in checkout B. Run write-capable directors and apply deliveries only in B. Update A by reinstalling from a reviewed commit.
