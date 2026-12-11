#!/usr/bin/env python3
"""build-windows/signatures.py: what counts as signed by the preview certificate, and what must be.

Get-AuthenticodeSignature runs only on the Windows runner; these tests stand in for it with the
rows it answers, keyed by path, and never run PowerShell."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "build-windows"))
import signatures  # noqa: E402

PREVIEW = signatures.preview_thumbprint()
INSTALLER = "Blowhorn-3.0.5-x64-setup.exe"
PACKED = (
    "win-unpacked/Blowhorn.exe",
    "win-unpacked/ffmpeg.dll",
    "win-unpacked/resources/engine/bin/blowhorn.exe",
    "win-unpacked/resources/app.asar.unpacked/node_modules/x/x.node",
)


class SignaturesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.release = Path(self.tmp.name) / "release"
        for name in (INSTALLER, *PACKED, "win-unpacked/resources/app.asar", "Blowhorn-3.0.5-x64-setup.exe.blockmap"):
            path = self.release / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"x")

    def query(self, overrides=None):
        overrides = overrides or {}

        def answer(paths):
            rows = []
            for path in paths:
                name = path.relative_to(self.release).as_posix()
                row = {"path": str(path), "status": "UnknownError", "thumbprint": PREVIEW}
                if name.endswith(".dll") or name.endswith(".node"):
                    row = {"path": str(path), "status": "NotSigned", "thumbprint": ""}
                row.update(overrides.get(name, {}))
                rows.append(row)
            return rows

        return answer

    def test_the_thumbprint_is_the_pinned_certificate_s_sha1(self):
        self.assertEqual(PREVIEW, "C091DC07169C7980306937B72E21F261E7B07080")

    def test_every_exe_and_the_installer_preview_signed_passes_and_each_file_is_reported(self):
        lines = signatures.check(self.release, self.query())
        self.assertIn(f"UnknownError preview {INSTALLER}", lines)
        self.assertIn("UnknownError preview win-unpacked/resources/engine/bin/blowhorn.exe", lines)
        self.assertIn("NotSigned none win-unpacked/ffmpeg.dll", lines)
        self.assertIn("signatures: 3 .exe preview-signed", lines)
        self.assertIn("signatures: 1 .dll not preview-signed", lines)
        self.assertEqual(lines[-1], "signatures: the installer and every .exe in it are signed by the preview certificate")
        self.assertFalse(any("app.asar" in line and line.endswith("app.asar") for line in lines))

    def test_a_valid_status_counts_too(self):
        signatures.check(self.release, self.query({INSTALLER: {"status": "Valid"}}))

    def test_an_unsigned_tampered_or_foreign_exe_fails(self):
        for change in ({"status": "NotSigned", "thumbprint": ""}, {"status": "HashMismatch"}, {"thumbprint": "AB" * 20}):
            for name in (INSTALLER, "win-unpacked/Blowhorn.exe", "win-unpacked/resources/engine/bin/blowhorn.exe"):
                with self.subTest(change=change, name=name), self.assertRaises(signatures.SignatureError) as caught:
                    signatures.check(self.release, self.query({name: change}))
                self.assertIn(f"signatures: not signed by the preview certificate: {name}", str(caught.exception))

    def test_a_file_powershell_did_not_answer_for_fails(self):
        def short(paths):
            return self.query()(paths)[1:]

        with self.assertRaises(signatures.SignatureError) as caught:
            signatures.check(self.release, short)
        self.assertIn(f"Missing none {INSTALLER}", str(caught.exception))

    def test_no_installer_or_no_unpacked_app_is_refused(self):
        (self.release / INSTALLER).unlink()
        with self.assertRaisesRegex(signatures.SignatureError, "expected one installer"):
            signatures.check(self.release, self.query())
        (self.release / INSTALLER).write_bytes(b"x")
        (self.release / "other-setup.exe").write_bytes(b"x")
        with self.assertRaisesRegex(signatures.SignatureError, "found 2"):
            signatures.check(self.release, self.query())

    def test_paths_reach_powershell_on_stdin_never_on_its_command_line(self):
        self.assertIn("[Console]::In.ReadToEnd()", signatures.QUERY)
        self.assertIn("-LiteralPath $path", signatures.QUERY)


if __name__ == "__main__":
    unittest.main()
