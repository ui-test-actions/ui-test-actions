# Security Policy

## Supported Versions

Security fixes ship on the latest `v5.x` minor release (`v5.3.0`) and the floating `v5` tag. Pin the action to a reviewed commit SHA in jobs that handle credentials.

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

- **Per-session bearer authentication:** The client generates a fresh 256-bit hex token locally and passes only its lowercase `SHA-256` digest (`token-sha256`) to GitHub Actions. The runner verifies bearer headers in constant time against that digest. The same token authorizes multiple requests until the session ends. Keep the raw token on the client.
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


## Self-hosted labs and physical devices

Use a dedicated runner account and test devices that can be reset between jobs. Restrict ADB, wireless pairing, iOS developer services, and WebDriver endpoints to the runner or a private lab network. Limit the job to the devices it needs. A device lease coordinates clients that use the isolation mechanism. Host processes with USB, ADB, or pairing access can still control the device directly.

For physical iOS CI (`v5.2.0+`):
- **Private-network-only enforcement:** `RemotePhysicalIosDriver`, `IosRemoteClient`, and `scripts/qualify_physical_ios.py` refuse public internet IPs (only RFC 1918, CGNAT `100.64.0.0/10`, IPv6 ULA `fc00::/7`, and loopback are permitted). Tailscale is the officially supported remote connectivity method; never expose iOS RemotePairing (`:49152`) or Lockdown (`:62078`) on the public internet.
- **In-tunnel encrypted XCTest forwarding:** `RsdLoopbackForwarder` relays XCTest HTTP traffic through Apple's encrypted `UserspaceRsdTunnel` (`127.0.0.1:<ephemeral>` → `rsd.create_service_connection(58199)`).
- **Secure-field & Secure Enclave boundaries:** Native iOS 27 `remoteAXService` (`ios_native_ax.py`) and Linux `x86Sim` (`ios_x86sim.py`) redact secure text fields (`AXTraitSecureTextField`, omitting values and children). Physical iOS drivers intentionally omit and reject `device.biometric` (`HTTP 422 unsupported_command`).
- **Multi-device session group isolation:** `session_group.py` (`group/action.yml`) creates `0o700` per-seat control directories, enforces distinct bearer tokens and `(target, device)` claims, writes `0o600` manifests, and redacts session URLs from workflow logs.
- **Isolated credential staging & zero-overwrite cleanup:** `isolated_pmd3_home_folder()` keeps CI pairing caches isolated from operator home directories, stages secrets with `0o600` (`O_CREAT|O_EXCL`), restricts macOS keychain ACLs (`-T /usr/bin/codesign -T /usr/bin/security`), and overwrites temporary key material with zero bytes before deletion.
- **Public-repo upload guard:** `scripts/ios_setup_wizard.py` and `scripts/setup_ios_signing_creds.py` refuse uploading `UITA_IOS_PAIRING_BUNDLE` or `UITA_IOS_SIGNING_BUNDLE` to public repositories unless explicitly overridden.

Keep ADB private keys, wireless pairing codes, iOS pairing records, signing identities, `.mobileconfig` VPN credentials, tunnel credentials, and the local dashboard access link out of session registries shared with others, workflow outputs, command transcripts, and uploaded evidence. Revoke device trust (**Clear Trusted Computers** / **Revoke USB debugging authorizations**), remove any `.mobileconfig` profile, and rotate exposed credentials after a runner compromise. End a session whose bearer token was exposed.

## Trusted inputs and captured data

Use connection artifacts from a trusted job. A party that controls the initial endpoint can receive credentials on the first request, before the client checks the session identity. The workflow author controls launch and readiness scripts. Keep untrusted pull-request text out of those inputs and use a dedicated runner for untrusted code.

The dashboard binds to loopback, verifies the Host and browser Origin, and requires its bearer token for API access. Keep the history directory private. The MCP subprocess runs with its launching user's filesystem permissions. Restrict access to its registry, planner executable, and output directory.

Screenshots, recordings, clipboard results, accessibility labels, exploration plans, and action results can contain visible or supplied secrets. Review these files before uploading them or forwarding tool results to a model. Diagnostic log sources export configured event names and selected numeric or enumerated metadata. Use synthetic inputs for test flows and keep credentials out of request IDs, selector labels, and event names.
