#!/usr/bin/env python3
"""Report and check the Authenticode signatures of a built Windows preview, where it was signed.

build-windows.yml runs this on its GitHub-hosted "Windows build" job right after the installer
step, on both build paths, so every run shows what electron-builder signed: each .exe, .dll and
.node file under release/win-unpacked and the installer itself, with Get-AuthenticodeSignature's
status and whether the signer is the preview certificate. On the win11 path the engine and the app
were built on win11 and signed here; this is the record that the two paths sign the same files.

It fails unless the installer and every .exe in the unpacked app are signed by the preview
certificate (publish-dmg/Blowhorn-Preview.cer, whose sha256 publish-dmg/windows.py pins) with an
intact signature. electron-builder signs every .exe it packs, its default, which
electron-builder.win.yml leaves alone, so an unsigned one means the signing broke. DLLs and native
modules are reported, never required.

A self-signed certificate is not trusted on the runner, so an intact signature reads `UnknownError`
(the chain ends in an untrusted root) and only `Valid` or `UnknownError` with the preview signer
counts. A changed file reads `HashMismatch`, an unsigned one `NotSigned`.

Output: one line per file, `<status> <signer> <path under release/>` (signer: preview, other or
none), then counts. Names of files the installer ships are public; no product output is printed.

Usage: signatures.py <release dir>
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path
from typing import Callable

HERE = Path(__file__).resolve().parent
CERT = HERE.parent / "publish-dmg" / "Blowhorn-Preview.cer"
UNPACKED = "win-unpacked"
REPORTED = (".exe", ".dll", ".node")
INTACT = ("Valid", "UnknownError")
# One Get-AuthenticodeSignature call for every path: the paths arrive as JSON on stdin and leave
# as JSON, so no path is ever quoted into a command line.
QUERY = (
    "$paths = [Console]::In.ReadToEnd() | ConvertFrom-Json; "
    "$rows = foreach ($path in $paths) { $s = Get-AuthenticodeSignature -LiteralPath $path; "
    "[pscustomobject]@{ path = $path; status = [string]$s.Status; "
    "thumbprint = $(if ($s.SignerCertificate) { $s.SignerCertificate.Thumbprint } else { '' }) } }; "
    "ConvertTo-Json -InputObject @($rows) -Compress"
)


class SignatureError(ValueError):
    pass


def preview_thumbprint(cert: Path = CERT) -> str:
    """The certificate's thumbprint as Windows prints it: the SHA-1 of its DER bytes, upper case."""
    return hashlib.sha1(cert.read_bytes()).hexdigest().upper()


def files_to_check(release: Path) -> tuple[Path, list[Path]]:
    """The one NSIS installer directly in release/, and every reported file under win-unpacked."""
    installers = sorted(release.glob("*.exe"))
    if len(installers) != 1:
        raise SignatureError(f"expected one installer in {release.name}/, found {len(installers)}")
    unpacked = release / UNPACKED
    if not unpacked.is_dir():
        raise SignatureError(f"{release.name}/{UNPACKED} is missing")
    packed = sorted(path for path in unpacked.rglob("*") if path.is_file() and path.suffix.lower() in REPORTED)
    return installers[0], packed


def powershell_query(paths: list[Path]) -> list[dict]:
    done = subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", QUERY],
        input=json.dumps([str(path) for path in paths]),
        capture_output=True,
        text=True,
    )
    if done.returncode != 0:
        raise SignatureError(f"Get-AuthenticodeSignature failed (exit {done.returncode})")
    try:
        rows = json.loads(done.stdout)
    except json.JSONDecodeError:
        raise SignatureError("Get-AuthenticodeSignature did not answer JSON") from None
    return rows if isinstance(rows, list) else [rows]


def check(release: Path, query: Callable[[list[Path]], list[dict]] = powershell_query, thumbprint: str | None = None) -> list[str]:
    """The report's lines. Raises SignatureError, after building them, when a required file is not preview-signed."""
    thumbprint = thumbprint or preview_thumbprint()
    installer, packed = files_to_check(release)
    paths = [installer, *packed]
    rows = {Path(row.get("path", "")): row for row in query(paths)}
    lines, unsigned = [], []
    counts: dict[str, int] = {}
    for path in paths:
        row = rows.get(path, {})
        status = str(row.get("status") or "Missing")
        signed_by = str(row.get("thumbprint") or "").upper()
        signer = "preview" if signed_by == thumbprint else ("other" if signed_by else "none")
        ok = signer == "preview" and status in INTACT
        relative = path.relative_to(release).as_posix()
        lines.append(f"{status} {signer} {relative}")
        kind = path.suffix.lower()
        key = f"{kind} {'preview-signed' if ok else 'not preview-signed'}"
        counts[key] = counts.get(key, 0) + 1
        if (path == installer or kind == ".exe") and not ok:
            unsigned.append(relative)
    lines.extend(f"signatures: {count} {key}" for key, count in sorted(counts.items()))
    if unsigned:
        lines.append(f"signatures: not signed by the preview certificate: {', '.join(unsigned)}")
        raise SignatureError("\n".join(lines))
    lines.append("signatures: the installer and every .exe in it are signed by the preview certificate")
    return lines


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: signatures.py <release dir>", file=sys.stderr)
        return 2
    try:
        lines = check(Path(argv[1]).resolve())
    except SignatureError as error:
        print(str(error))
        return 1
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
