"""Unit tests for cloud-auth-smoke/mount.sh's engine check (gh and hdiutil are stubbed: no network, no DMG)."""

import hashlib
import os
import pathlib
import shutil
import subprocess
import tempfile
import unittest

MOUNT_SH = pathlib.Path(__file__).parent / "cloud-auth-smoke" / "mount.sh"
DMG = "Blowhorn-3.0.18-mac-universal.dmg"
BODY = b"fake dmg"

GH = f"""#!/bin/sh
# gh release download: a fake DMG and its checksum line in the current directory.
printf '%s' '{BODY.decode()}' > {DMG}
printf '%s  %s\\n' '{hashlib.sha256(BODY).hexdigest()}' '{DMG}' > SHA256SUMS.txt
"""

HDIUTIL = """#!/bin/sh
# hdiutil attach ... -mountpoint DIR: lay out the engine FAKE_LAYOUT names.
while [ $# -gt 0 ]; do [ "$1" = -mountpoint ] && mp="$2"; shift; done
e="$mp/Blowhorn.app/Contents/Resources/engine"
mkdir -p "$e/bin"
case "$FAKE_LAYOUT" in
  python) printf '#!/bin/sh\\n' > "$e/bin/python"; chmod +x "$e/bin/python" ;;
  rust) printf '#!/bin/sh\\n' > "$e/bin/blowhorn"; chmod +x "$e/bin/blowhorn"; echo 'A Blowhorn engine with no Python' > "$e/RUST_ENGINE" ;;
  rust-unmarked) printf '#!/bin/sh\\n' > "$e/bin/blowhorn"; chmod +x "$e/bin/blowhorn" ;;
esac
"""


@unittest.skipUnless(shutil.which("bash") and shutil.which("shasum"), "needs bash and shasum")
class MountEngineTest(unittest.TestCase):
    def _mount(self, layout):
        work = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, work, True)
        stubs = work / "stubs"
        stubs.mkdir()
        for name, body in (("gh", GH), ("hdiutil", HDIUTIL)):
            (stubs / name).write_text(body)
            (stubs / name).chmod(0o755)
        exported = work / "github_env"
        exported.write_text("")
        env = {**os.environ, "PATH": f"{stubs}{os.pathsep}{os.environ['PATH']}", "RUNNER_TEMP": str(work),
               "MOUNT": str(work / "mnt"), "RELEASE_TAG": "v3.0.18", "GITHUB_ENV": str(exported),
               "GITHUB_REPOSITORY": "blowhorn-ai/blowhorn-site", "FAKE_LAYOUT": layout}
        done = subprocess.run(["bash", str(MOUNT_SH)], env=env, capture_output=True, text=True, timeout=30, check=False)
        return done, exported.read_text(), work / "mnt" / "Blowhorn.app" / "Contents" / "Resources" / "engine"

    def _assert_mounted(self, layout):
        done, exported, engine = self._mount(layout)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn(f"ENGINE={engine}\n", exported)
        self.assertIn("BLOWHORN_VERSION=3.0.18\n", exported)

    def test_a_python_engine_mounts(self):
        self._assert_mounted("python")

    def test_a_rust_engine_with_its_marker_mounts(self):
        self._assert_mounted("rust")

    def test_a_rust_binary_without_its_marker_is_no_engine(self):
        done, _, _ = self._mount("rust-unmarked")
        self.assertEqual(done.returncode, 1)
        self.assertIn(f"no bundled engine in {DMG}", done.stderr)

    def test_an_empty_image_is_no_engine(self):
        done, _, _ = self._mount("none")
        self.assertEqual(done.returncode, 1)
        self.assertIn(f"no bundled engine in {DMG}", done.stderr)


if __name__ == "__main__":
    unittest.main()
