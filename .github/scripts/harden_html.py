#!/usr/bin/env python3
"""Harden the built HTML: Subresource Integrity and a Content-Security-Policy.

blowhorn.ai is served by GitHub Pages, which cannot set response headers, so the
policy ships as a <meta http-equiv="Content-Security-Policy"> in every page. This
runs after Hugo and Pagefind (npm run build:production), over the finished tree:

- Every first-party <script src> and <link rel="stylesheet"> that lacks an
  integrity attribute gets an sha384 one, computed from the file in BUILD_DIR
  (PCI DSS 6.4.3). A reference that cannot be resolved to a file fails the run.
- Every other script a page loads must be first-party. An external <script src>
  fails the run: the only third-party script, gtag.js, is added at runtime by
  assets/js/consent.js after consent, and CSP names its host.
- The page's policy is built from the sha256 of each of its inline
  scripts, so `script-src` never needs 'unsafe-inline'. Hashes are computed
  from the built text, so they are always current. Inline event-handler
  attributes (onclick=...) are refused: use addEventListener.

What a <meta> policy cannot do: frame-ancestors, report-uri and sandbox are
ignored there, so clickjacking protection and violation reporting need a real
header (a CDN or Worker in front of the site). docs/security-headers.md.

Every host in the policy is a host the privacy page already discloses; the
test suite checks the lists below against check-third-party.py so they cannot
drift apart.

Usage: harden_html.py BUILD_DIR [--hugo-toml hugo.toml]
"""

import argparse
import base64
import hashlib
import re
import sys
import tomllib
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlparse

GA_HOSTS = [
    "https://www.googletagmanager.com",
    "https://*.google-analytics.com",
    "https://*.analytics.google.com",
]
GITHUB_API = "https://api.github.com"
SIGNUP_API = "https://api.blowhorn.ai"
YOUTUBE_FACADE = "https://www.youtube-nocookie.com"
AVATAR_SOURCE = "assets/js/activity-feed.js"

# Files that are not site pages: Pagefind ships its own HTML fragments in /pagefind/.
SKIP_DIRS = {"pagefind"}

EVENT_HANDLER = re.compile(r"^on[a-z]+$")
META_ANCHOR = re.compile(r"(<meta\s+charset=[^>]*>)", re.I)


class HardenError(Exception):
    """A page the hardening step cannot make safe."""


def sri(data: bytes, algo: str = "sha384") -> str:
    """An integrity value. New ones are sha384; Hugo's fingerprint emits sha256, which stays valid."""
    return f"{algo}-" + base64.b64encode(hashlib.new(algo, data).digest()).decode()


def csp_hash(text: str) -> str:
    return "'sha256-" + base64.b64encode(hashlib.sha256(text.encode()).digest()).decode() + "'"


def avatar_hosts(root: Path) -> list[str]:
    """The reviewed avatar hosts, parsed from the one constant that owns them."""
    src = (root / AVATAR_SOURCE).read_text()
    block = re.search(r"export const AVATAR_HOSTS = Object\.freeze\(\[(.*?)\]\)", src, re.S)
    if not block:
        raise HardenError(f"{AVATAR_SOURCE}: AVATAR_HOSTS not found")
    return ["https://" + h for h in re.findall(r'"([^"]+)"', block.group(1))]


def origin_of(url: str) -> str:
    p = urlparse(url)
    return f"{p.scheme}://{p.netloc}"


def build_policy(script_hashes, cloud_origin, avatars) -> str:
    """The policy for one page. Directive order is for readers; it has no effect."""
    connect = ["'self'", GITHUB_API, cloud_origin, SIGNUP_API, *GA_HOSTS]
    img = ["'self'", "data:", *avatars, *GA_HOSTS]
    directives = [
        ("default-src", ["'self'"]),
        # 'wasm-unsafe-eval' lets Pagefind instantiate its search WebAssembly; it does not allow eval().
        ("script-src", ["'self'", "'wasm-unsafe-eval'", *sorted(script_hashes), GA_HOSTS[0]]),
        # Mermaid and Pagefind set inline style attributes at runtime, which only 'unsafe-inline' allows.
        # No hashes here: a browser ignores 'unsafe-inline' once the same directive lists a hash.
        ("style-src", ["'self'", "'unsafe-inline'"]),
        ("img-src", img),
        ("font-src", ["'self'", "data:"]),
        ("connect-src", connect),
        ("frame-src", [YOUTUBE_FACADE]),
        ("media-src", ["'self'"]),
        ("object-src", ["'none'"]),
        ("base-uri", ["'self'"]),
        ("form-action", ["'self'", SIGNUP_API]),
    ]
    return "; ".join(f"{name} {' '.join(values)}" for name, values in directives)


class PageScan(HTMLParser):
    """Finds what a page loads and runs. Records spans so references can be rewritten."""

    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.refs = []  # (tag, url, has_integrity, raw start tag)
        self.inline = []  # ("script"|"style", text)
        self.handlers = []
        self._open = None
        self._buf = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        for name in a:
            if EVENT_HANDLER.match(name):
                self.handlers.append(f"<{tag} {name}=...>")
        if tag == "script":
            if a.get("src"):
                self.refs.append(("script", a["src"], "integrity" in a, self.get_starttag_text()))
            elif "json" not in (a.get("type") or ""):
                self._open, self._buf = "script", []
        elif tag == "style":
            self._open, self._buf = "style", []
        elif tag == "link" and "stylesheet" in (a.get("rel") or "").lower().split() and a.get("href"):
            self.refs.append(("link", a["href"], "integrity" in a, self.get_starttag_text()))

    def handle_data(self, data):
        if self._open:
            self._buf.append(data)

    def handle_endtag(self, tag):
        if self._open == tag:
            text = "".join(self._buf)
            if text.strip():
                self.inline.append((tag, text))
            self._open = None


def resolve(url: str, page: Path, build: Path, hosts: set[str]) -> Path:
    p = urlparse(url)
    if p.scheme or p.netloc:
        if p.netloc not in hosts:
            raise HardenError(f"{page}: loads {url} from outside the site")
        path = p.path
    else:
        path = p.path
        if not path.startswith("/"):
            path = "/" + str((page.parent / path).resolve().relative_to(build.resolve()))
    target = build / path.lstrip("/")
    if not target.is_file():
        raise HardenError(f"{page}: {url} is not a file in the build")
    return target


def harden_page(page: Path, build: Path, hosts: set[str], cloud_origin: str, avatars: list[str]) -> bool:
    html = page.read_text(encoding="utf-8")
    scan = PageScan()
    scan.feed(html)
    if scan.handlers:
        raise HardenError(f"{page}: inline event handler {scan.handlers[0]} (CSP blocks it; use addEventListener)")

    for tag, url, has_integrity, text in scan.refs:
        target = resolve(url, page, build, hosts)
        if has_integrity or not text:
            continue
        integrity = sri(target.read_bytes())
        # The tag text is unique enough: replace its first occurrence only.
        closing = "/>" if text.endswith("/>") else ">"
        patched = text[: -len(closing)].rstrip() + f' integrity="{integrity}"' + (" " if closing == "/>" else "") + closing
        html = html.replace(text, patched, 1)

    scripts = {csp_hash(t) for kind, t in scan.inline if kind == "script"}
    policy = build_policy(scripts, cloud_origin, avatars)
    meta = f'<meta http-equiv="Content-Security-Policy" content="{policy}">'
    if "Content-Security-Policy" in html:
        html = re.sub(r'<meta http-equiv="Content-Security-Policy"[^>]*>', lambda _: meta, html, count=1)
    elif META_ANCHOR.search(html):
        html = META_ANCHOR.sub(lambda m: m.group(1) + meta, html, count=1)
    else:
        raise HardenError(f"{page}: no <meta charset> to anchor the policy after")
    page.write_text(html, encoding="utf-8")
    return True


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("build_dir")
    ap.add_argument("--hugo-toml", default="hugo.toml")
    args = ap.parse_args(argv)
    build = Path(args.build_dir)
    root = Path(args.hugo_toml).resolve().parent
    config = tomllib.loads(Path(args.hugo_toml).read_text())
    cloud_origin = origin_of(config["params"]["cloud_url"])
    base_host = urlparse(config.get("baseURL", "")).netloc
    hosts = {h for h in (base_host, "www." + base_host if base_host else "") if h}
    avatars = avatar_hosts(root)
    pages = [p for p in build.rglob("*.html") if not SKIP_DIRS.intersection(p.relative_to(build).parts)]
    if not pages:
        print(f"harden_html: no HTML under {build}", file=sys.stderr)
        return 1
    errors = []
    for page in sorted(pages):
        try:
            harden_page(page, build, hosts, cloud_origin, avatars)
        except HardenError as e:
            errors.append(str(e))
    if errors:
        print(f"harden_html: {len(errors)} page(s) cannot be hardened:", file=sys.stderr)
        for e in errors[:20]:
            print(f"  {e}", file=sys.stderr)
        return 1
    print(f"harden_html: {len(pages)} pages carry a Content-Security-Policy and integrity attributes")
    return 0


if __name__ == "__main__":
    sys.exit(main())
