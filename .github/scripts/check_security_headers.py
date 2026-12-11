#!/usr/bin/env python3
"""Fail if the built site lost its Content-Security-Policy, SRI or security.txt.

Verifies what harden_html.py promises, from the finished tree rather than from
its own logic:

- every page has one Content-Security-Policy <meta> that precedes its first
  script, allows no 'unsafe-inline' or 'unsafe-eval' in script-src, and
  carries the sha256 of every inline script on the page;
- no page has an inline event-handler attribute or an external <script src>;
- every first-party <script src> and stylesheet has an integrity attribute
  that matches the file's bytes;
- /.well-known/security.txt has a mailto Contact, an https Canonical and
  Policy, and an Expires that is in the future and under a year away (RFC 9116).

Usage: check_security_headers.py BUILD_DIR
"""

import html as htmllib
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from harden_html import SKIP_DIRS, PageScan, csp_hash, resolve, sri

META = re.compile(r'<meta http-equiv="Content-Security-Policy" content="([^"]*)">')


def directive(policy: str, name: str) -> list[str]:
    for part in policy.split(";"):
        words = part.split()
        if words and words[0] == name:
            return words[1:]
    return []


def check_page(page: Path, build: Path) -> list[str]:
    html = page.read_text(encoding="utf-8")
    rel = page.relative_to(build)
    problems = []
    metas = META.findall(html)
    if len(metas) != 1:
        return [f"{rel}: {len(metas)} Content-Security-Policy meta tags, want 1"]
    policy = metas[0]
    first_script = html.find("<script")
    if first_script != -1 and html.find("Content-Security-Policy") > first_script:
        problems.append(f"{rel}: the policy comes after a script, so it does not cover it")
    script_src = directive(policy, "script-src")
    for unsafe in ("'unsafe-inline'", "'unsafe-eval'", "*"):
        if unsafe in script_src:
            problems.append(f"{rel}: script-src allows {unsafe}")
    for must in ("object-src", "base-uri", "form-action", "default-src"):
        if not directive(policy, must):
            problems.append(f"{rel}: policy has no {must}")
    scan = PageScan()
    scan.feed(html)
    problems += [f"{rel}: inline event handler {h}" for h in scan.handlers]
    for kind, text in scan.inline:
        if kind == "script" and csp_hash(text) not in script_src:
            problems.append(f"{rel}: an inline script is not in script-src (hash {csp_hash(text)})")
    for tag, url, _, text in scan.refs:
        try:
            target = resolve(url, page, build, {"blowhorn.ai", "www.blowhorn.ai"})
        except Exception as e:  # HardenError: external or missing
            problems.append(str(e))
            continue
        m = re.search(r'integrity="([^"]+)"', text or "")
        value = htmllib.unescape(m.group(1)) if m else ""  # Hugo writes "+" as &#43;
        if not m:
            problems.append(f"{rel}: <{tag}> {url} has no integrity")
        elif value.split("-", 1)[0] not in ("sha256", "sha384", "sha512"):
            problems.append(f"{rel}: <{tag}> {url} integrity uses an unsupported algorithm")
        elif value != sri(target.read_bytes(), value.split("-", 1)[0]):
            problems.append(f"{rel}: <{tag}> {url} integrity does not match the file")
    return problems


def check_security_txt(build: Path, now: datetime) -> list[str]:
    path = build / ".well-known" / "security.txt"
    if not path.is_file():
        return ["/.well-known/security.txt is missing"]
    fields = {}
    for line in path.read_text().splitlines():
        if line and not line.startswith("#") and ":" in line:
            k, v = line.split(":", 1)
            fields.setdefault(k.strip().lower(), []).append(v.strip())
    problems = []
    if not any(c.startswith("mailto:") or c.startswith("https://") for c in fields.get("contact", [])):
        problems.append("security.txt: no mailto: or https: Contact")
    for key in ("canonical", "policy"):
        if not all(v.startswith("https://") for v in fields.get(key, [])):
            problems.append(f"security.txt: {key} must be an https URL")
    expires = fields.get("expires", [])
    if len(expires) != 1:
        return problems + ["security.txt: need exactly one Expires"]
    try:
        when = datetime.fromisoformat(expires[0].replace("Z", "+00:00"))
    except ValueError:
        return problems + [f"security.txt: Expires {expires[0]!r} is not ISO 8601"]
    if when <= now:
        problems.append("security.txt: Expires is in the past")
    if when > now + timedelta(days=366):
        problems.append("security.txt: Expires is more than a year away (RFC 9116 says under a year)")
    return problems


def main(argv=None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    if len(args) != 1:
        print(__doc__, file=sys.stderr)
        return 2
    build = Path(args[0])
    pages = [p for p in sorted(build.rglob("*.html")) if not SKIP_DIRS.intersection(p.relative_to(build).parts)]
    problems = check_security_txt(build, datetime.now(timezone.utc))
    for page in pages:
        problems += check_page(page, build)
    if problems:
        print(f"check_security_headers: {len(problems)} problem(s)", file=sys.stderr)
        for p in problems[:30]:
            print(f"  {p}", file=sys.stderr)
        return 1
    print(f"check_security_headers: {len(pages)} pages and security.txt ok")
    return 0


if __name__ == "__main__":
    sys.exit(main())
