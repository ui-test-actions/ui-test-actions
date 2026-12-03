#!/usr/bin/env python3
"""Ephemeral, zero-maintained-server IKEv2 + WireGuard gateway for Tailscale-free physical iOS CI.

Architecture (no third-party iOS app, no long-lived user server):
  1. One-time iPhone setup: install the generated Apple `.mobileconfig` VPN profile
     (uses Apple's built-in IKEv2 VPN client with `OnDemandEnabled` + `OnDemandRules`
     placed inside the `IKEv2` dictionary per Apple's `com.apple.vpn.managed` schema).
  2. Per-CI-run ephemeral compute: spin up a short-lived Ubuntu 24.04 VM with strongSwan
     (UDP 500 + 4500) + WireGuard (UDP 51820) via `cloud-init`, auto-destroying via both
     a `systemd-run` TTL watchdog on the VM AND `destroy` in the workflow `if: always()` step.
  3. Routing: CI connects outbound to the ephemeral gateway over WireGuard (`10.240.0.2/32`),
     the iPhone's built-in IKEv2 VPN connects to the gateway and receives fixed VIP
     `10.241.0.10/32`, and nftables strictly allows only the CI WireGuard peer to reach
     the iPhone VIP on the required RemotePairing/Lockdown/XCTest TCP ports.
"""

from __future__ import annotations

import argparse
import base64
import datetime as _dt
import ipaddress
import json
import os
from pathlib import Path
import plistlib
import re
import secrets
import shutil
import subprocess
import sys
import time
from typing import Any
import urllib.error
import urllib.request
import uuid

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ios_remote import generate_ios_ikev2_mobileconfig


DEFAULT_WG_CIDR = "10.240.0.0/24"
DEFAULT_WG_GW_IP = "10.240.0.1"
DEFAULT_WG_CI_IP = "10.240.0.2"
DEFAULT_WG_PORT = 51820
DEFAULT_IPHONE_VIP = "10.241.0.10"
DEFAULT_IKEV2_POOL = "10.241.0.10/32"
MIN_TTL_MINUTES = 10
MAX_TTL_MINUTES = 240

_HOST_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?$")


def _validate_host(host: str) -> str:
    clean = (host or "").strip()
    if not clean:
        raise ValueError("Gateway hostname or IP is required.")
    try:
        ipaddress.ip_address(clean)
        return clean
    except ValueError:
        pass
    if not _HOST_RE.match(clean):
        raise ValueError(f"Invalid gateway hostname: {clean!r}")
    return clean


def _validate_private_ipv4(addr: str, label: str) -> str:
    ip = ipaddress.ip_address((addr or "").strip())
    if ip.version != 4 or not ip.is_private:
        raise ValueError(f"{label} must be a private IPv4 address (got {addr!r}).")
    return str(ip)


def _validate_ttl(ttl_minutes: int) -> int:
    ttl = int(ttl_minutes)
    if ttl < MIN_TTL_MINUTES or ttl > MAX_TTL_MINUTES:
        raise ValueError(f"ttl_minutes must be between {MIN_TTL_MINUTES} and {MAX_TTL_MINUTES} (got {ttl}).")
    return ttl


def _write_secret_file(path: Path, content: str | bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, str):
        path.write_text(content, encoding="utf-8")
    else:
        path.write_bytes(content)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _generate_wg_keypair() -> tuple[str, str]:
    """Generate a Curve25519 WireGuard keypair using `cryptography` (or `wg` CLI fallback)."""
    try:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import x25519

        priv = x25519.X25519PrivateKey.generate()
        priv_raw = priv.private_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PrivateFormat.Raw,
            encryption_algorithm=serialization.NoEncryption(),
        )
        pub_raw = priv.public_key().public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )
        return base64.b64encode(priv_raw).decode("ascii"), base64.b64encode(pub_raw).decode("ascii")
    except Exception:
        wg = shutil.which("wg")
        if not wg:
            raise RuntimeError("Neither `cryptography` X25519 nor `wg` CLI is available to generate WireGuard keys.")
        priv = subprocess.check_output([wg, "genkey"], text=True).strip()
        pub = subprocess.check_output([wg, "pubkey"], input=priv + "\n", text=True).strip()
        return priv, pub


def generate_ikev2_pki(
    server_host: str,
    *,
    organization: str = "ui-test-actions Ephemeral iOS Gateway",
    validity_days: int = 365,
) -> dict[str, str]:
    """Generate a self-signed CA + IKEv2 server cert/key with proper EKU & SANs for Apple iOS."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

    host = _validate_host(server_host)
    now = _dt.datetime.now(_dt.timezone.utc)
    not_before = now - _dt.timedelta(minutes=5)
    not_after = now + _dt.timedelta(days=max(7, int(validity_days)))

    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca_subject = x509.Name(
        [
            x509.NameAttribute(NameOID.ORGANIZATION_NAME, organization),
            x509.NameAttribute(NameOID.COMMON_NAME, f"{organization} Root CA"),
        ]
    )
    ca_cert = (
        x509.CertificateBuilder()
        .subject_name(ca_subject)
        .issuer_name(ca_subject)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(not_before)
        .not_valid_after(not_after)
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=True,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), critical=False)
        .sign(ca_key, hashes.SHA256())
    )

    srv_key = ec.generate_private_key(ec.SECP256R1())
    srv_subject = x509.Name(
        [
            x509.NameAttribute(NameOID.ORGANIZATION_NAME, organization),
            x509.NameAttribute(NameOID.COMMON_NAME, host),
        ]
    )
    san_entries: list[x509.GeneralName] = []
    try:
        san_entries.append(x509.IPAddress(ipaddress.ip_address(host)))
    except ValueError:
        san_entries.append(x509.DNSName(host))

    srv_cert = (
        x509.CertificateBuilder()
        .subject_name(srv_subject)
        .issuer_name(ca_subject)
        .public_key(srv_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(not_before)
        .not_valid_after(not_after)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.SubjectAlternativeName(san_entries), critical=False)
        .add_extension(
            x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH, x509.ObjectIdentifier("1.3.6.1.5.5.8.2.2")]),
            critical=False,
        )
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=False,
                crl_sign=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False)
        .sign(ca_key, hashes.SHA256())
    )

    return {
        "ca_cert_pem": ca_cert.public_bytes(serialization.Encoding.PEM).decode("ascii"),
        "ca_cert_der_b64": base64.b64encode(ca_cert.public_bytes(serialization.Encoding.DER)).decode("ascii"),
        "ca_key_pem": ca_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ).decode("ascii"),
        "server_cert_pem": srv_cert.public_bytes(serialization.Encoding.PEM).decode("ascii"),
        "server_key_pem": srv_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ).decode("ascii"),
    }


def render_mobileconfig_with_ca(
    *,
    server_address: str,
    remote_identifier: str,
    local_identifier: str,
    eap_username: str = "",
    eap_password: str = "",
    shared_secret: str = "",
    ca_cert_der_b64: str = "",
    on_demand: bool = True,
    display_name: str = "UI Test Actions Ephemeral IKEv2",
) -> bytes:
    """Build an Apple `.mobileconfig` with IKEv2 payload (+ optional trusted CA payload)."""
    ca_bytes = base64.b64decode(ca_cert_der_b64) if ca_cert_der_b64 else None
    base_bytes = generate_ios_ikev2_mobileconfig(
        remote_address=server_address,
        remote_identifier=remote_identifier,
        local_identifier=local_identifier,
        display_name=display_name,
        auth_method="EAP",
        ca_cert_der_bytes=ca_bytes,
        eap_username=eap_username,
        eap_password=eap_password,
        embed_password=bool(eap_password),
        enable_on_demand=on_demand,
    )
    if shared_secret and not eap_username:
        doc = plistlib.loads(base_bytes)
        vpn_payload = next(p for p in doc["PayloadContent"] if p.get("PayloadType") == "com.apple.vpn.managed")
        ikev2 = vpn_payload["IKEv2"]
        ikev2["AuthenticationMethod"] = "SharedSecret"
        ikev2["SharedSecret"] = shared_secret
        ikev2.pop("ExtendedAuthEnabled", None)
        ikev2.pop("AuthName", None)
        ikev2.pop("AuthPassword", None)
        return plistlib.dumps(doc, fmt=plistlib.FMT_XML)
    return base_bytes


def render_cloud_init_user_data(
    *,
    server_host: str,
    iphone_vip: str,
    wg_gw_ip: str,
    wg_ci_ip: str,
    wg_port: int,
    wg_gw_private_key: str,
    wg_ci_public_key: str,
    ikev2_eap_user: str = "",
    ikev2_eap_password: str = "",
    ikev2_psk: str = "",
    server_cert_pem: str = "",
    server_key_pem: str = "",
    ca_cert_pem: str = "",
    ttl_minutes: int = 90,
) -> str:
    """Render an Ubuntu 24.04 cloud-init config for strongSwan IKEv2 + WireGuard + auto-TTL."""
    host = _validate_host(server_host)
    vip = _validate_private_ipv4(iphone_vip, "iphone_vip")
    gw_ip = _validate_private_ipv4(wg_gw_ip, "wg_gw_ip")
    ci_ip = _validate_private_ipv4(wg_ci_ip, "wg_ci_ip")
    ttl = _validate_ttl(ttl_minutes)
    port = int(wg_port)
    if not (1 <= port <= 65535):
        raise ValueError(f"Invalid WireGuard port: {port}")

    wg_conf = f"""[Interface]
Address = {gw_ip}/24
ListenPort = {port}
PrivateKey = {wg_gw_private_key}

[Peer]
PublicKey = {wg_ci_public_key}
AllowedIPs = {ci_ip}/32
"""

    if ikev2_psk:
        swanctl_conf = f"""connections {{
  ios-uita {{
    version = 2
    proposals = aes256gcm16-prfsha256-ecp256,aes256-sha256-modp2048
    rekey_time = 0s
    pools = ios-vip
    dpd_delay = 30s
    local {{
      auth = psk
      id = {host}
    }}
    remote {{
      auth = psk
    }}
    children {{
      ios-uita {{
        local_ts = {gw_ip}/24
        esp_proposals = aes256gcm16-ecp256,aes256-sha256-modp2048
        dpd_action = clear
      }}
    }}
  }}
}}

pools {{
  ios-vip {{
    addrs = {vip}/32
  }}
}}

secrets {{
  ike-uita {{
    secret = "{ikev2_psk}"
  }}
}}
"""
    else:
        swanctl_conf = f"""connections {{
  ios-uita {{
    version = 2
    proposals = aes256gcm16-prfsha256-ecp256,aes256-sha256-modp2048
    rekey_time = 0s
    pools = ios-vip
    dpd_delay = 30s
    send_cert = always
    local {{
      auth = pubkey
      certs = server.pem
      id = {host}
    }}
    remote {{
      auth = eap-mschapv2
      eap_id = %any
    }}
    children {{
      ios-uita {{
        local_ts = {gw_ip}/24
        esp_proposals = aes256gcm16-ecp256,aes256-sha256-modp2048
        dpd_action = clear
      }}
    }}
  }}
}}

pools {{
  ios-vip {{
    addrs = {vip}/32
  }}
}}

secrets {{
  eap-uita {{
    id = {ikev2_eap_user}
    secret = "{ikev2_eap_password}"
  }}
}}
"""

    nft_conf = f"""#!/usr/sbin/nft -f
flush ruleset
table inet uita_gw {{
  chain input {{
    type filter hook input priority 0; policy drop;
    iif "lo" accept
    ct state established,related accept
    udp dport {{ 500, 4500, {port} }} accept
    ip protocol esp accept
  }}
  chain forward {{
    type filter hook forward priority 0; policy drop;
    ct state established,related accept
    iifname "wg0" ip saddr {ci_ip} ip daddr {vip} accept
    ip saddr {vip} oifname "wg0" ip daddr {ci_ip} accept
  }}
  chain output {{
    type filter hook output priority 0; policy accept;
  }}
}}
"""

    def _b64(text: str) -> str:
        return base64.b64encode(text.encode("utf-8")).decode("ascii")

    write_files = [
        f"""  - path: /etc/sysctl.d/99-uita-forward.conf
    permissions: '0644'
    encoding: b64
    content: {_b64("net.ipv4.ip_forward=1\nnet.ipv4.conf.all.accept_redirects=0\nnet.ipv4.conf.all.send_redirects=0\n")}""",
        f"""  - path: /etc/wireguard/wg0.conf
    permissions: '0600'
    encoding: b64
    content: {_b64(wg_conf)}""",
        f"""  - path: /etc/swanctl/conf.d/uita.conf
    permissions: '0600'
    encoding: b64
    content: {_b64(swanctl_conf)}""",
        f"""  - path: /etc/nftables.conf
    permissions: '0600'
    encoding: b64
    content: {_b64(nft_conf)}""",
    ]
    if server_cert_pem and server_key_pem:
        write_files.append(
            f"""  - path: /etc/swanctl/x509/server.pem
    permissions: '0644'
    encoding: b64
    content: {_b64(server_cert_pem)}"""
        )
        write_files.append(
            f"""  - path: /etc/swanctl/private/server.key
    permissions: '0600'
    encoding: b64
    content: {_b64(server_key_pem)}"""
        )
    if ca_cert_pem:
        write_files.append(
            f"""  - path: /etc/swanctl/x509ca/ca.pem
    permissions: '0644'
    encoding: b64
    content: {_b64(ca_cert_pem)}"""
        )

    files_block = "\n".join(write_files)
    return f"""#cloud-config
package_update: true
packages:
  - strongswan-swanctl
  - charon-systemd
  - libcharon-extra-plugins
  - wireguard-tools
  - nftables
write_files:
{files_block}
runcmd:
  - sysctl --system
  - systemctl enable --now nftables
  - nft -f /etc/nftables.conf
  - systemctl enable --now wg-quick@wg0
  - systemctl enable --now strongswan
  - swanctl --load-all
  - systemd-run --unit=uita-ephemeral-ttl --on-active={ttl}m /sbin/poweroff
"""


def render_ci_wireguard_conf(
    *,
    ci_private_key: str,
    ci_ip: str,
    gw_public_key: str,
    gw_endpoint_host: str,
    gw_port: int,
    iphone_vip: str,
) -> str:
    """Render the CI runner WireGuard config routing ONLY the iPhone VIP through the ephemeral gateway."""
    return f"""[Interface]
Address = {ci_ip}/32
PrivateKey = {ci_private_key}

[Peer]
PublicKey = {gw_public_key}
Endpoint = {gw_endpoint_host}:{int(gw_port)}
AllowedIPs = {iphone_vip}/32
PersistentKeepalive = 20
"""


def generate_gateway_bundle(
    *,
    server_host: str,
    out_dir: Path,
    auth_mode: str = "eap",
    iphone_vip: str = DEFAULT_IPHONE_VIP,
    wg_gw_ip: str = DEFAULT_WG_GW_IP,
    wg_ci_ip: str = DEFAULT_WG_CI_IP,
    wg_port: int = DEFAULT_WG_PORT,
    ttl_minutes: int = 90,
) -> dict[str, Any]:
    """Generate all ephemeral IKEv2 + WireGuard artifacts into `out_dir` (mode 0700)."""
    host = _validate_host(server_host)
    vip = _validate_private_ipv4(iphone_vip, "iphone_vip")
    gw_ip = _validate_private_ipv4(wg_gw_ip, "wg_gw_ip")
    ci_ip = _validate_private_ipv4(wg_ci_ip, "wg_ci_ip")
    ttl = _validate_ttl(ttl_minutes)

    out_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(out_dir, 0o700)
    except OSError:
        pass

    wg_gw_priv, wg_gw_pub = _generate_wg_keypair()
    wg_ci_priv, wg_ci_pub = _generate_wg_keypair()

    pki: dict[str, str] = {}
    eap_user = ""
    eap_pass = ""
    psk = ""
    if auth_mode == "psk":
        psk = secrets.token_urlsafe(32)
    else:
        pki = generate_ikev2_pki(host)
        eap_user = f"uita-{secrets.token_hex(4)}"
        eap_pass = secrets.token_urlsafe(24)

    mobileconfig_bytes = render_mobileconfig_with_ca(
        server_address=host,
        remote_identifier=host,
        local_identifier=eap_user or f"uita-ios-{secrets.token_hex(4)}",
        eap_username=eap_user,
        eap_password=eap_pass,
        shared_secret=psk,
        ca_cert_der_b64=pki.get("ca_cert_der_b64", ""),
        on_demand=True,
    )
    cloud_init = render_cloud_init_user_data(
        server_host=host,
        iphone_vip=vip,
        wg_gw_ip=gw_ip,
        wg_ci_ip=ci_ip,
        wg_port=wg_port,
        wg_gw_private_key=wg_gw_priv,
        wg_ci_public_key=wg_ci_pub,
        ikev2_eap_user=eap_user,
        ikev2_eap_password=eap_pass,
        ikev2_psk=psk,
        server_cert_pem=pki.get("server_cert_pem", ""),
        server_key_pem=pki.get("server_key_pem", ""),
        ca_cert_pem=pki.get("ca_cert_pem", ""),
        ttl_minutes=ttl,
    )
    ci_wg_conf = render_ci_wireguard_conf(
        ci_private_key=wg_ci_priv,
        ci_ip=ci_ip,
        gw_public_key=wg_gw_pub,
        gw_endpoint_host=host,
        gw_port=wg_port,
        iphone_vip=vip,
    )

    mc_path = out_dir / "uita-ios-ikev2.mobileconfig"
    ci_init_path = out_dir / "gateway-cloud-init.yaml"
    wg_ci_path = out_dir / "ci-wg0.conf"
    meta_path = out_dir / "gateway-metadata.json"

    _write_secret_file(mc_path, mobileconfig_bytes)
    _write_secret_file(ci_init_path, cloud_init)
    _write_secret_file(wg_ci_path, ci_wg_conf)

    meta = {
        "schema_version": 1,
        "auth_mode": auth_mode,
        "server_host": host,
        "iphone_vip": vip,
        "wg_gw_ip": gw_ip,
        "wg_ci_ip": ci_ip,
        "wg_port": int(wg_port),
        "ttl_minutes": ttl,
        "files": {
            "mobileconfig": str(mc_path),
            "cloud_init": str(ci_init_path),
            "ci_wg_conf": str(wg_ci_path),
        },
        "ikev2_ports_required_udp": [500, 4500],
        "wireguard_port_udp": int(wg_port),
    }
    meta_path.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    return meta


def _http_json(
    url: str,
    *,
    method: str = "GET",
    token: str,
    payload: dict[str, Any] | None = None,
    timeout_s: float = 30.0,
) -> dict[str, Any]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            raw = resp.read().decode("utf-8", errors="replace").strip()
            return json.loads(raw) if raw else {"ok": True}
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")[:500]
        raise RuntimeError(f"Cloud API {method} {url} failed with HTTP {exc.code}: {body}") from exc


def provision_cloud_gateway(
    *,
    provider: str,
    token: str,
    name: str,
    user_data: str,
    region: str = "",
    server_type: str = "",
    ttl_minutes: int = 90,
) -> dict[str, Any]:
    """Create a short-lived Ubuntu 24.04 gateway VM via Hetzner Cloud or DigitalOcean API."""
    if not token.strip():
        raise ValueError(f"Missing API token for provider={provider!r}.")
    ttl_unix = int(time.time()) + _validate_ttl(ttl_minutes) * 60
    prov = provider.strip().lower()

    if prov == "hetzner":
        body = {
            "name": name,
            "server_type": server_type or "cx22",
            "image": "ubuntu-24.04",
            "location": region or "ash",
            "user_data": user_data,
            "labels": {
                "uita-role": "ephemeral-ios-gw",
                "uita-ttl-unix": str(ttl_unix),
            },
        }
        resp = _http_json("https://api.hetzner.cloud/v1/servers", method="POST", token=token, payload=body)
        srv = resp.get("server") or {}
        pub_ip = ((srv.get("public_net") or {}).get("ipv4") or {}).get("ip")
        return {
            "provider": "hetzner",
            "server_id": str(srv.get("id") or ""),
            "name": srv.get("name"),
            "public_ipv4": pub_ip,
            "ttl_unix": ttl_unix,
        }

    if prov == "digitalocean":
        body = {
            "name": name,
            "region": region or "nyc3",
            "size": server_type or "s-1vcpu-1gb",
            "image": "ubuntu-24-04-x64",
            "user_data": user_data,
            "tags": ["uita-ephemeral-ios-gw", f"uita-ttl-{ttl_unix}"],
        }
        resp = _http_json("https://api.digitalocean.com/v2/droplets", method="POST", token=token, payload=body)
        droplet = resp.get("droplet") or {}
        return {
            "provider": "digitalocean",
            "server_id": str(droplet.get("id") or ""),
            "name": droplet.get("name"),
            "ttl_unix": ttl_unix,
        }

    raise ValueError(f"Unsupported cloud provider {provider!r}; supported: hetzner, digitalocean")


def destroy_cloud_gateway(*, provider: str, token: str, server_id: str) -> dict[str, Any]:
    """Immediately delete an ephemeral gateway VM (call in workflow `if: always()`)."""
    if not token.strip():
        raise ValueError(f"Missing API token for provider={provider!r}.")
    sid = str(server_id or "").strip()
    if not re.fullmatch(r"[0-9]+", sid):
        raise ValueError(f"Invalid numeric server_id: {server_id!r}")
    prov = provider.strip().lower()
    if prov == "hetzner":
        _http_json(f"https://api.hetzner.cloud/v1/servers/{sid}", method="DELETE", token=token)
        return {"ok": True, "provider": "hetzner", "destroyed_server_id": sid}
    if prov == "digitalocean":
        _http_json(f"https://api.digitalocean.com/v2/droplets/{sid}", method="DELETE", token=token)
        return {"ok": True, "provider": "digitalocean", "destroyed_server_id": sid}
    raise ValueError(f"Unsupported cloud provider {provider!r}; supported: hetzner, digitalocean")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Ephemeral strongSwan IKEv2 + WireGuard gateway helper for Tailscale-free physical iOS CI."
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_gen = sub.add_parser("generate", help="Generate Apple .mobileconfig + Ubuntu cloud-init + CI WireGuard config")
    p_gen.add_argument("--server-host", required=True, help="Stable gateway DNS hostname or public IPv4")
    p_gen.add_argument("--output-dir", required=True, help="Output directory (created with 0700 permissions)")
    p_gen.add_argument("--auth-mode", choices=("eap", "psk"), default="eap", help="IKEv2 auth mode (default: eap with CA cert)")
    p_gen.add_argument("--iphone-vip", default=DEFAULT_IPHONE_VIP)
    p_gen.add_argument("--wg-gw-ip", default=DEFAULT_WG_GW_IP)
    p_gen.add_argument("--wg-ci-ip", default=DEFAULT_WG_CI_IP)
    p_gen.add_argument("--wg-port", type=int, default=DEFAULT_WG_PORT)
    p_gen.add_argument("--ttl-minutes", type=int, default=90)

    p_prov = sub.add_parser("provision", help="Create an ephemeral gateway VM from a generated cloud-init file")
    p_prov.add_argument("--provider", choices=("hetzner", "digitalocean"), required=True)
    p_prov.add_argument("--token-env", default="UITA_CLOUD_TOKEN")
    p_prov.add_argument("--name", default=f"uita-ios-gw-{secrets.token_hex(3)}")
    p_prov.add_argument("--cloud-init", required=True)
    p_prov.add_argument("--region", default="")
    p_prov.add_argument("--server-type", default="")
    p_prov.add_argument("--ttl-minutes", type=int, default=90)

    p_del = sub.add_parser("destroy", help="Destroy an ephemeral gateway VM by server ID")
    p_del.add_argument("--provider", choices=("hetzner", "digitalocean"), required=True)
    p_del.add_argument("--token-env", default="UITA_CLOUD_TOKEN")
    p_del.add_argument("--server-id", required=True)

    args = parser.parse_args(argv)
    if args.cmd == "generate":
        meta = generate_gateway_bundle(
            server_host=args.server_host,
            out_dir=Path(args.output_dir),
            auth_mode=args.auth_mode,
            iphone_vip=args.iphone_vip,
            wg_gw_ip=args.wg_gw_ip,
            wg_ci_ip=args.wg_ci_ip,
            wg_port=args.wg_port,
            ttl_minutes=args.ttl_minutes,
        )
        print(json.dumps(meta, indent=2))
        return 0

    token = os.environ.get(args.token_env, "")
    if args.cmd == "provision":
        ud = Path(args.cloud_init).read_text(encoding="utf-8")
        res = provision_cloud_gateway(
            provider=args.provider,
            token=token,
            name=args.name,
            user_data=ud,
            region=args.region,
            server_type=args.server_type,
            ttl_minutes=args.ttl_minutes,
        )
        print(json.dumps(res, indent=2))
        return 0

    if args.cmd == "destroy":
        res = destroy_cloud_gateway(provider=args.provider, token=token, server_id=args.server_id)
        print(json.dumps(res, indent=2))
        return 0

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
