#!/usr/bin/env python3
"""Live cross-language interop verifier: Kotlin `WebSocketAdbBridge` <-> Python `RemoteAdbRelayBroker`.

Verifies:
1. RFC 6455 binary WebSocket upgrade + `FRAME_AUTH` (256-bit token + 6-digit approval code).
2. 3 concurrent multiplexed TCP streams (including a 64 KiB ordered payload) bridged end-to-end
   from Python's local `127.0.0.1:<adb_port>` listener through the Kotlin OkHttp client to a
   local loopback server simulating `adbd`.
3. Instant bidirectional revocation (`FRAME_REVOKE`) triggered by Kotlin's kill switch.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from remote_device import RelaySessionPolicy, RemoteAdbRelayBroker


async def verify_interop() -> dict:
    policy = RelaySessionPolicy(require_approval_code=True, ttl_seconds=90.0)
    broker = RemoteAdbRelayBroker(policy)
    started = await broker.start()

    env = dict(os.environ)
    env["UITA_TEST_RELAY_WS_URL"] = started["ws_url"]
    env["UITA_TEST_RELAY_TOKEN"] = policy.token
    env["UITA_TEST_RELAY_CODE"] = policy.approval_code
    env["UITA_TEST_RELAY_HOLD_MS"] = "3000"

    gradle_bin = "./gradlew" if (ROOT / "android_phone_relay" / "gradlew").is_file() else "gradle"
    proc = await asyncio.create_subprocess_exec(
        gradle_bin,
        "--no-daemon",
        ":app:testDebugUnitTest",
        "--tests",
        "*livePythonBrokerInteropWhenEnvProvided",
        "--rerun-tasks",
        cwd=str(ROOT / "android_phone_relay"),
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        peer = await broker.wait_for_peer(timeout=90.0)

        async def roundtrip(payload: bytes) -> None:
            r, w = await asyncio.open_connection("127.0.0.1", broker.adb_port)
            try:
                w.write(payload)
                await w.drain()
                received = await asyncio.wait_for(r.readexactly(len(payload)), timeout=15.0)
                if hashlib.sha256(received).digest() != hashlib.sha256(payload).digest():
                    raise AssertionError(f"Ordered byte mismatch across Kotlin<->Python relay ({len(payload)} bytes)")
            finally:
                w.close()
                await w.wait_closed()

        # Verify strict FIFO ordering across 3 concurrent streams including a 64 KiB sequential ramp.
        ramp = bytes(i & 0xFF for i in range(65536))
        await asyncio.gather(
            roundtrip(b"CNXN-stream-alpha-0123456789"),
            roundtrip(ramp),
            roundtrip(b"TLS-stream-gamma-" + os.urandom(16384)),
        )

        out, err = await asyncio.wait_for(proc.communicate(), timeout=60.0)
        if proc.returncode != 0:
            raise RuntimeError(f"Kotlin interop test failed:\n{out.decode(errors='replace')}\n{err.decode(errors='replace')}")

        # Wait briefly for Kotlin's FRAME_REVOKE to settle on broker.
        for _ in range(20):
            if broker.is_revoked:
                break
            await asyncio.sleep(0.05)
        if not broker.is_revoked:
            raise AssertionError("Expected Kotlin kill-switch to revoke Python RemoteAdbRelayBroker session.")

        return {
            "ok": True,
            "peer": peer,
            "stats": broker.stats,
        }
    finally:
        if proc.returncode is None:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=5.0)
            except TimeoutError:
                proc.kill()
        await broker.stop()


def main() -> int:
    import json
    result = asyncio.run(verify_interop())
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
