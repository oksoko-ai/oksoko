# Security Policy

## Core Security Guarantees
- **No Credential Extraction:** Oksoko never scrapes browser cookies, copies OAuth tokens from other applications, or calls undocumented internal billing endpoints.
- **No Silent Paid Fallbacks:** Managed execution requires `allow_paid_api_fallback: false`.
- **Local-Only by Default:** Oksoko exposes no network ports by default. MCP runs over local `stdio` only and defaults to `--read-only`.
- **Process & Workspace Isolation:** All CLI executions use argument arrays (`shell=False`), isolated `stdin`, validated paths (blocking path traversal, symlink escapes, and active external Git checkout filters), bounded log capture (`0700` private state directories), and secret redaction. Read-only mode limits what an agent can change, not what a local CLI agent can read (it can still read other files your account can read); pass `--read-limit project` (or `read_limit: "project"` in MCP) to refuse launch unless reading is technically limited to the project.
- **Role & Lease Enforcement:** Workers cannot self-delegate, cannot spoof `DIRECTOR` privileges, and stale directors are fenced out via monotonic generation tokens.

## Reporting a Vulnerability
Please report security issues privately through GitHub Security Advisories on `oksoko-ai/oksoko` rather than opening public issues. Include reproduction steps and impact assessment.

For the detailed threat model and data retention policy, see [docs/SECURITY.md](docs/SECURITY.md).
