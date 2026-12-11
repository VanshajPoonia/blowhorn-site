# SPDX-License-Identifier: Apache-2.0
"""The internal-site deploy checks out every blowhorn folder the internal build mounts.

internal-site.yml checks blowhorn-ai/blowhorn out sparse, and internal-poll.sh
polls the same list. A mount source left out of it leaves the deployed build
without those files: catalog thumbnails under marketing/scenes and others
404ed (#704), and later the catalog check failed every deploy on screenshots
under marketing/website.
"""

import re
import tomllib
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github" / "workflows" / "internal-site.yml"
POLL = ROOT / ".github" / "scripts" / "internal-poll.sh"
HUGO = ROOT / "config" / "internal" / "hugo.toml"
BLOWHORN_MODULE = "github.com/blowhorn-ai/blowhorn"
MARKETING_ASSETS = "static/internal/marketing-assets"

# blowhorn's marketing/assets.publish-roots.txt: its catalog generator fails
# when a cataloged image lives outside these roots, and writes each image's URL
# as /internal/marketing-assets/ plus its path, with marketing/ dropped.
PUBLISH_ROOT_TARGETS = {
    "marketing": MARKETING_ASSETS,
    "desktop/assets": f"{MARKETING_ASSETS}/desktop/assets",
    "desktop/src/renderer/assets": f"{MARKETING_ASSETS}/desktop/src/renderer/assets",
    "extension": f"{MARKETING_ASSETS}/extension",
}


def workflow_paths(text: str) -> list[str]:
    steps = yaml.safe_load(text)["jobs"]["deploy"]["steps"]
    checkouts = [
        step["with"]
        for step in steps
        if step.get("with", {}).get("repository") == "blowhorn-ai/blowhorn"
    ]
    if len(checkouts) != 1:
        raise AssertionError(f"internal-site.yml has {len(checkouts)} blowhorn checkouts, expected 1")
    sparse = checkouts[0].get("sparse-checkout")
    if not sparse:
        raise AssertionError("internal-site.yml's blowhorn checkout has no sparse-checkout list")
    return [line.strip() for line in sparse.splitlines() if line.strip()]


def poll_paths(text: str) -> list[str]:
    match = re.search(r"paths=\(\n(.*?)\)", text, flags=re.S)
    if not match:
        raise AssertionError("internal-poll.sh has no paths=(...) list")
    return [
        line.strip()
        for line in match.group(1).splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]


def blowhorn_mounts(text: str) -> list[dict]:
    imports = tomllib.loads(text)["module"]["imports"]
    blowhorn = [imp for imp in imports if imp.get("path") == BLOWHORN_MODULE]
    if len(blowhorn) != 1:
        raise AssertionError(f"config/internal/hugo.toml imports {BLOWHORN_MODULE} {len(blowhorn)} times, expected 1")
    return blowhorn[0].get("mounts", [])


def covered(source: str, sparse: list[str]) -> bool:
    return any(source == entry or source.startswith(entry + "/") for entry in sparse)


class TestInternalCatalogMounts(unittest.TestCase):
    def test_the_sparse_checkout_and_the_poll_list_are_the_same(self):
        wf = workflow_paths(WORKFLOW.read_text(encoding="utf-8"))
        poll = poll_paths(POLL.read_text(encoding="utf-8"))
        self.assertEqual(
            wf,
            poll,
            "internal-site.yml sparse-checkout and internal-poll.sh paths drifted:\n"
            f"  only in workflow: {sorted(set(wf) - set(poll))}\n"
            f"  only in poll: {sorted(set(poll) - set(wf))}",
        )

    def test_the_sparse_checkout_holds_every_blowhorn_mount(self):
        """A mount the sparse checkout leaves out builds from a full local clone but
        finds no files in the deploy, as the per-run browser quality records
        (internal/quality/browser-results) would have. Listing some subfolders of a
        mounted folder does not cover it: that is how marketing/website went missing."""
        sparse = workflow_paths(WORKFLOW.read_text(encoding="utf-8"))
        sources = [mount["source"] for mount in blowhorn_mounts(HUGO.read_text(encoding="utf-8"))]
        self.assertTrue(sources, "config/internal/hugo.toml mounts nothing from blowhorn")
        uncovered = sorted({source for source in sources if not covered(source, sparse)})
        self.assertFalse(
            uncovered,
            "config/internal/hugo.toml mounts blowhorn paths that internal-site.yml's sparse checkout "
            f"leaves out (add the folder to it and to internal-poll.sh): {uncovered}",
        )

    def test_every_blowhorn_publish_root_is_mounted_at_its_catalog_url(self):
        targets = {}
        for mount in blowhorn_mounts(HUGO.read_text(encoding="utf-8")):
            targets.setdefault(mount["source"], []).append(mount["target"])
        for root, target in PUBLISH_ROOT_TARGETS.items():
            with self.subTest(root=root):
                self.assertIn(
                    target,
                    targets.get(root, []),
                    f"config/internal/hugo.toml no longer mounts blowhorn {root} at {target}",
                )


if __name__ == "__main__":
    unittest.main()
