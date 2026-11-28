# Security Policy

## Supported Versions

Security fixes are released on the latest `v4.x` minor release and the floating `v4` major tag.

| Version | Supported |
|---|---|
| `v4.2.x` (`@v4`) | Yes |
| `v4.1.x` | Security fixes via upgrade to `v4.2.x` |
| `< v4.1.0` | No |

---

## Reporting a Vulnerability

Please **do not** open a public GitHub issue for security vulnerabilities, authentication bypasses, credential leaks, or remote code execution findings.

Instead, report vulnerabilities privately through **[GitHub Private Vulnerability Reporting](https://github.com/ui-test-actions/ui-test-actions/security/advisories/new)** on this repository.

Include:
- Affected version or commit SHA (`v4.2.0`, `@v4`, etc.)
- Affected component (`session.py`, `agent.py`, `transports.py`, `mcp_server.py`, `device_isolation.py`, platform driver, or workflow)
- Minimal reproduction steps and expected vs. observed security impact

We aim to acknowledge reports within 72 hours and coordinate a fix and disclosure timeline with the reporter.

---

## Security Model & Operational Boundaries

`ui-test-actions` is designed for **ephemeral, dedicated test environments** with synthetic test data:

- **One-time bearer authentication:** The client generates a fresh 256-bit hex token locally and passes only its lowercase `SHA-256` digest (`token-sha256`) to GitHub Actions. The runner verifies bearer headers in constant time against that digest; the raw token never appears in workflow inputs, environment variables, or job logs.
- **Session ID pinning & redirect refusal:** Clients validate `session_id` against `connection.json` and refuse HTTP redirects so a compromised DNS or tunnel endpoint cannot silently redirect bearer tokens elsewhere.
- **Transport isolation:**
  - `cloudflare-quick`: TLS terminated by Cloudflare with ephemeral hostname verified end-to-end before publishing.
  - `cloudflare-named`: Dedicated hostname with optional Cloudflare Access service-token enforcement.
  - `private`: Direct per-session self-signed TLS over an existing RFC 1918 / CGNAT overlay (WireGuard/Tailscale).
  - `local`: Explicit opt-in loopback (`127.0.0.1`) for same-runner observers.
- **Explicit allowlists:** App lifecycle IDs (`app-ids`), install paths (`app-installs`), deep-link schemes (`deeplink-schemes`), desktop executables (`desktop-apps`), and diagnostic logs (`diagnostic-logs`) are strictly allowlisted by the trusted workflow definition — remote clients cannot execute arbitrary shell commands.
- **Sensitive-data redaction:** Password inputs are redacted from `tree.snapshot` (with children omitted), and `trace.start` replaces typed text with named input parameters by default.
- **Operator responsibilities:**
  - Treat any authenticated UI controller as having full interactive control of the runner's visible display during the session lifetime.
  - Use dedicated test jobs, synthetic test accounts/fixtures, and short `duration-minutes` values.
  - Keep downloaded `connection.json` artifacts and private token files (`chmod 600`) out of public logs, chat transcripts, and committed files.
  - Review captured screenshots and replay evidence before publishing them as build artifacts.
