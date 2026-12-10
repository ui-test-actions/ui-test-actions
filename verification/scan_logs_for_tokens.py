"""Fail when a session token, an encoding of it, or an unknown 64-hex digest appears in logs or artifacts.

    python verification/scan_logs_for_tokens.py PATH... --token-file TOKEN [--digest-ok]

Every PATH may be a file or a directory (searched recursively). Plain files, zip archives and zip members are
searched as bytes. The report prints only counts and file names: the token itself is never echoed, so the scanner
can run in CI and its output can be uploaded safely.

Without --digest-ok any 64-hex string is a leak, including the token's SHA-256 digest. With --digest-ok the digest
of this token is allowed, because the workflow passes only `token-sha256` to the session.

Exit status is 0 when clean, 1 when a leak is found, and 2 for usage errors.
"""

import argparse
import base64
import hashlib
import os
from pathlib import Path
import re
import sys
import zipfile
from urllib.parse import quote


MAX_FILE_BYTES = 64 * 1024 * 1024
MAX_MEMBER_BYTES = 32 * 1024 * 1024
SKIP_DIRECTORIES = {".git", "node_modules", "__pycache__", ".venv", "venv"}
HEX64 = re.compile(rb"(?<![0-9a-fA-F])[0-9a-fA-F]{64}(?![0-9a-fA-F])")


def token_forms(token):
    """Every spelling of the token that must never reach a log, longest first."""
    raw = token.encode("ascii")
    percent = quote(token, safe="").encode("ascii")
    standard = base64.b64encode(raw)
    urlsafe = base64.urlsafe_b64encode(raw)
    # Some loggers strip the trailing padding, and a token can be logged after an upper-casing layer.
    variants = {raw, raw.upper(), percent, percent.upper(), standard, standard.rstrip(b"="),
                urlsafe, urlsafe.rstrip(b"=")}
    return sorted((form for form in variants if form), key=len, reverse=True)


def token_digest(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest().encode("ascii")


def scan_bytes(data, forms, digest, digest_ok):
    """Return (literal forms found, unknown 64-hex strings found). Digests are counted separately."""
    literal = sum(1 for form in forms if form in data)
    unknown = 0
    for match in HEX64.finditer(data):
        value = match.group(0).lower()
        if digest_ok and value == digest:
            continue
        # A raw token hit is already counted above; do not count the same bytes twice.
        if any(form in match.group(0) for form in forms):
            continue
        unknown += 1
    return literal, unknown


def scan_zip(path, forms, digest, digest_ok):
    literal = unknown = 0
    scanned = 0
    with zipfile.ZipFile(path) as archive:
        for info in archive.infolist():
            if info.is_dir():
                continue
            scanned += 1
            if info.file_size > MAX_MEMBER_BYTES:
                continue
            try:
                with archive.open(info) as member:
                    data = member.read(MAX_MEMBER_BYTES + 1)
            except (OSError, RuntimeError, zipfile.BadZipFile):
                continue
            found_literal, found_unknown = scan_bytes(data, forms, digest, digest_ok)
            literal += found_literal
            unknown += found_unknown
    return literal, unknown, scanned


def candidate_files(paths, token_file):
    for entry in paths:
        path = Path(entry)
        if path.is_dir():
            for root, directories, names in os.walk(path):
                directories[:] = [name for name in directories if name not in SKIP_DIRECTORIES]
                for name in names:
                    candidate = Path(root, name)
                    if candidate.resolve() == token_file:
                        continue
                    yield candidate
        elif path.is_file():
            if path.resolve() != token_file:
                yield path


def scan_paths(paths, token_file, digest_ok):
    token = Path(token_file).read_text(encoding="utf-8").strip()
    if not re.fullmatch(r"[0-9a-f]{64}", token):
        print("The token file must contain one 64-character lowercase hexadecimal token.", file=sys.stderr)
        return 2
    forms = token_forms(token)
    digest = token_digest(token)
    files = 0
    archives = 0
    skipped = 0
    leaks = []
    for path in candidate_files(paths, token_file):
        # A token in a path name is a leak too: artifact names are published.
        name_literal, name_unknown = scan_bytes(str(path).encode("utf-8", "surrogateescape"), forms, digest,
                                                digest_ok)
        files += 1
        try:
            too_large = path.stat().st_size > MAX_FILE_BYTES
        except OSError:
            too_large = False
        if too_large:
            skipped += 1
            if name_literal or name_unknown:
                leaks.append((path, name_literal, name_unknown, "path name"))
            continue
        try:
            data = path.read_bytes()
        except OSError as error:
            skipped += 1
            print(f"skipped {path} ({type(error).__name__})")
            if name_literal or name_unknown:
                leaks.append((path, name_literal, name_unknown, "path name"))
            continue
        literal, unknown = scan_bytes(data, forms, digest, digest_ok)
        if zipfile.is_zipfile(path):
            archives += 1
            try:
                zip_literal, zip_unknown, _ = scan_zip(path, forms, digest, digest_ok)
                literal += zip_literal
                unknown += zip_unknown
            except (OSError, zipfile.BadZipFile):
                pass
        if name_literal or name_unknown or literal or unknown:
            leaks.append((path, name_literal + literal, name_unknown + unknown, "contents"))
    for path, literal, unknown, where in leaks:
        print(f"LEAK {path} ({where}: {literal} literal form(s), {unknown} hex string(s))")
    if leaks:
        print(f"FAIL: {len(leaks)} of {files} file(s) contain the token or an encoding of it "
              f"({archives} zip archive(s) inspected, {skipped} skipped)")
        return 1
    print(f"clean: {files} file(s) inspected ({archives} zip archive(s), {skipped} skipped)")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("paths", nargs="+", help="Files or directories to scan.")
    parser.add_argument("--token-file", required=True, help="A file containing the 64-hex session token.")
    parser.add_argument("--digest-ok", action="store_true",
                        help="Allow this token's SHA-256 digest, which a session legitimately receives.")
    args = parser.parse_args(argv)
    return scan_paths(args.paths, Path(args.token_file).resolve(), args.digest_ok)


if __name__ == "__main__":
    sys.exit(main())
