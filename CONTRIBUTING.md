# Contributing to `ui-test-actions`

Thank you for contributing to `ui-test-actions`. This project aims to keep its automation runtime, protocol contracts, native platform drivers, and documentation deterministic, secure, and evidence-backed.

---

## Development Setup

- **Python:** 3.12+ (core runtime uses the Python standard library; install `Pillow==12.2.0` for image/screenshot tests)
- **Node.js:** 24+ (for TypeScript SDK syntax checks and `examples/sdk.ts`)
- **Optional (Mobile LAN tests):** `websockets==15.0.1` and a C compiler (`cc`)

```bash
git clone https://github.com/ui-test-actions/ui-test-actions.git
cd ui-test-actions
python3 -m pip install Pillow==12.2.0
```

---

## Running Tests Locally

Run the full regression suite before opening a pull request:

```bash
# Python unit & contract tests (runs across ubuntu-24.04, windows-2025, macos-15 in CI)
python3 -m unittest discover -s tests -v

# Browser controller & TypeScript SDK syntax checks (Node 24+)
node --check dashboard_assets/dashboard.js
node --check sdk/typescript/index.ts

# Mobile LAN relay & C frame-filter syntax check (optional)
python3 -m unittest discover -s verification/mobile-lan -v
cc -Wall -Wextra -Werror -fsyntax-only verification/mobile-lan/frame-port.c
```

---

## Code, Protocol & Documentation Standards

1. **Contract-first changes:** Any new command or parameter in `contract.py` or driver `capabilities()` must regenerate [`docs/capabilities-matrix.md`](docs/capabilities-matrix.md) via:
   ```bash
   python3 scripts/generate_capabilities_doc.py
   ```
2. **Fail-closed safety:** Never silently swallow authentication, device-selection, selector-ambiguity, or lease errors. Return structured HTTP error codes (`400`/`401`/`404`/`409`/`410`/`422`/`423`/`503`/`504`) with machine-readable `code` and `details`.
3. **Zero leaked secrets:** Never log, serialize, or commit session tokens, `connection.json` artifacts from live runs, Cloudflare tunnel tokens, or signing credentials.
4. **Honest verification claims:**
   - Distinguish **unit-tested**, **live hosted-runner qualified**, and **physical hardware** coverage explicitly.
   - Reproducible benchmark changes should use the scripts in [`benchmarks/`](benchmarks/) and separate runner-local execution from remote tunnel latency.
5. **License hygiene:** Do not copy GPL-licensed code into this repository. All platform integrations (such as `ios_sim_bridge` and `UitaXCTestRunner`) must be clean-room implementations or use compatible permissive interfaces.

---

## Submitting a Pull Request

1. Fork or create a focused feature/fix/docs branch from `main`.
2. Add or update unit tests covering the changed behavior (and any cross-platform sibling drivers where applicable).
3. Update affected documentation under [`docs/`](docs/README.md) and [`README.md`](README.md) so examples and version references remain accurate.
4. Fill out the pull request template with clear reproduction/verification evidence.
5. Ensure all CI matrix checks (`ubuntu-24.04`, `windows-2025`, `macos-15`) pass before requesting review.
