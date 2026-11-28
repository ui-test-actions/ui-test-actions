#!/usr/bin/env python3
"""Profile end-to-end remote transport overhead (DNS, TCP, TLS, HTTP TTFB, read, parse, server extract).

Separates remote Cloudflare Tunnel latency from runner-local and native driver extraction
so remote sessions are never compared apples-to-oranges against local-only tools.
"""

from __future__ import annotations

import argparse
import http.client
import json
from pathlib import Path
import socket
import ssl
import sys
import time
from urllib.parse import urlsplit
import uuid

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from agent import Client
from stats_util import count_tokens, percentiles


def profile_single_request(url: str, path: str, headers: dict[str, str], body: dict, *,
                           reuse_conn: http.client.HTTPSConnection | None = None) -> tuple[dict, dict, http.client.HTTPSConnection | None]:
    parsed = urlsplit(url)
    host = parsed.hostname
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req_headers = dict(headers)
    req_headers["Content-Length"] = str(len(payload))
    req_headers["Connection"] = "keep-alive" if reuse_conn is not None else "close"

    timings: dict[str, float] = {}
    t_start = time.perf_counter()

    if reuse_conn is not None and reuse_conn.sock is not None:
        conn = reuse_conn
        timings["dns_ms"] = 0.0
        timings["tcp_ms"] = 0.0
        timings["tls_ms"] = 0.0
    else:
        t0 = time.perf_counter()
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        timings["dns_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)
        af, socktype, proto, _, sa = infos[0]
        t1 = time.perf_counter()
        raw_sock = socket.socket(af, socktype, proto)
        raw_sock.settimeout(30)
        raw_sock.connect(sa)
        timings["tcp_ms"] = round((time.perf_counter() - t1) * 1000.0, 2)
        if parsed.scheme == "https":
            t2 = time.perf_counter()
            ctx = ssl.create_default_context()
            sock = ctx.wrap_socket(raw_sock, server_hostname=host)
            timings["tls_ms"] = round((time.perf_counter() - t2) * 1000.0, 2)
            conn = http.client.HTTPSConnection(host, port, timeout=30)
            conn.sock = sock
        else:
            timings["tls_ms"] = 0.0
            conn = http.client.HTTPConnection(host, port, timeout=30)
            conn.sock = raw_sock

    t_send = time.perf_counter()
    conn.request("POST", path, body=payload, headers=req_headers)
    resp = conn.getresponse()
    timings["ttfb_ms"] = round((time.perf_counter() - t_send) * 1000.0, 2)
    t_read = time.perf_counter()
    raw = resp.read()
    timings["read_ms"] = round((time.perf_counter() - t_read) * 1000.0, 2)
    t_parse = time.perf_counter()
    data = json.loads(raw)
    timings["parse_ms"] = round((time.perf_counter() - t_parse) * 1000.0, 2)
    timings["total_ms"] = round((time.perf_counter() - t_start) * 1000.0, 2)
    timings["rx_bytes"] = len(raw)
    timings["tx_bytes"] = len(payload)
    timings["status"] = resp.status
    timings["content_encoding"] = resp.getheader("Content-Encoding") or "identity"
    perf = (data.get("result") or {}).get("performance") or {}
    if isinstance(perf.get("extract_ms"), (int, float)):
        timings["server_extract_ms"] = float(perf["extract_ms"])
    if isinstance(perf.get("total_ms"), (int, float)):
        timings["server_total_ms"] = float(perf["total_ms"])
    if reuse_conn is None:
        conn.close()
        return timings, data, None
    return timings, data, conn


def run_profile(connection_path: str, token_path: str, n: int = 12) -> dict:
    conn_data = json.loads(Path(connection_path).read_text(encoding="utf-8"))
    client = Client(conn_data, token_path, timeout=45, retries=1)
    ident = client.identify()

    def run_series(label: str, params: dict, *, keep_alive: bool) -> dict:
        rows = []
        persistent = None
        for i in range(n):
            body = {"request_id": uuid.uuid4().hex, "command": "tree.snapshot", "params": params}
            if keep_alive and persistent is None:
                # Establish on first request, reuse on subsequent requests
                t, _, persistent = profile_single_request(client.origin, "/v2/action", client.headers, body, reuse_conn=None)
                # Actually open persistent connection for reuse measurement
                parsed = urlsplit(client.origin)
                persistent = http.client.HTTPSConnection(parsed.hostname, parsed.port or 443, timeout=30)
                persistent.connect()
                continue
            try:
                t, _, persistent = profile_single_request(
                    client.origin, "/v2/action", client.headers, body, reuse_conn=persistent if keep_alive else None,
                )
                rows.append(t)
            except Exception as exc:
                if persistent:
                    try:
                        persistent.close()
                    except Exception:
                        pass
                    persistent = None
                rows.append({"error": str(exc)})
        if persistent:
            try:
                persistent.close()
            except Exception:
                pass
        valid = [r for r in rows if "total_ms" in r]
        return {
            "label": label,
            "keep_alive": keep_alive,
            "n": len(valid),
            "total_ms": percentiles([r["total_ms"] for r in valid]),
            "dns_ms": percentiles([r["dns_ms"] for r in valid]),
            "tcp_ms": percentiles([r["tcp_ms"] for r in valid]),
            "tls_ms": percentiles([r["tls_ms"] for r in valid]),
            "ttfb_ms": percentiles([r["ttfb_ms"] for r in valid]),
            "read_ms": percentiles([r["read_ms"] for r in valid]),
            "parse_ms": percentiles([r["parse_ms"] for r in valid]),
            "server_extract_ms": percentiles([r["server_extract_ms"] for r in valid if "server_extract_ms" in r]),
            "rx_bytes_p50": percentiles([r["rx_bytes"] for r in valid]).get("p50"),
        }

    # Also measure client.command directly (exact current Client behavior)
    def run_client_direct(params: dict) -> dict:
        times = []
        for _ in range(n):
            t0 = time.perf_counter()
            client.command("tree.snapshot", params)
            times.append((time.perf_counter() - t0) * 1000.0)
        return percentiles(times)

    return {
        "target": ident.get("target"),
        "transport": conn_data.get("transport"),
        "harness_revision": ident.get("harness_revision"),
        "client_direct_compact_warm_ms": run_client_direct({"format": "compact"}),
        "client_direct_compact_fresh_ms": run_client_direct({"format": "compact", "force_refresh": True}),
        "client_direct_full_fresh_ms": run_client_direct({"format": "full", "force_refresh": True}),
        "per_request_new_conn_compact_warm": run_series("new_conn_compact_warm", {"format": "compact"}, keep_alive=False),
        "per_request_new_conn_compact_fresh": run_series("new_conn_compact_fresh", {"format": "compact", "force_refresh": True}, keep_alive=False),
        "keep_alive_compact_warm": run_series("keep_alive_compact_warm", {"format": "compact"}, keep_alive=True),
        "keep_alive_compact_fresh": run_series("keep_alive_compact_fresh", {"format": "compact", "force_refresh": True}, keep_alive=True),
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--connection", required=True)
    parser.add_argument("--token-file", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("-n", type=int, default=12)
    args = parser.parse_args()
    res = run_profile(args.connection, args.token_file, n=args.n)
    Path(args.out).write_text(json.dumps(res, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(res, indent=2))


if __name__ == "__main__":
    main()
