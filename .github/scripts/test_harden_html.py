"""Tests for harden_html.py and check_security_headers.py."""

import importlib.util
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

import check_security_headers as check
import harden_html as harden

ROOT = Path(__file__).resolve().parents[2]
PAGE = (
    '<!DOCTYPE html><html><head><meta charset="utf-8"><title>t</title>'
    '<link rel="stylesheet" href="/css/a.css">'
    "<script>window.a=1</script>"
    '<script type="application/ld+json">{"a":1}</script>'
    '<script src="/js/a.js" defer></script></head><body></body></html>'
)


def load_third_party():
    spec = importlib.util.spec_from_file_location("third_party", ROOT / ".github/scripts/check-third-party.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Site:
    """A throwaway build tree, removed when the test ends."""

    def __init__(self, test, page=PAGE):
        tmp = tempfile.TemporaryDirectory()
        test.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "css").mkdir()
        (self.root / "js").mkdir()
        (self.root / "css/a.css").write_text("body{}")
        (self.root / "js/a.js").write_text("1")
        (self.root / "index.html").write_text(page)

    def harden(self):
        return harden.harden_page(
            self.root / "index.html", self.root, {"blowhorn.ai"}, "https://cloud.blowhorn.ai", ["https://pbs.twimg.com"]
        )

    def html(self):
        return (self.root / "index.html").read_text()


class HardenTests(unittest.TestCase):
    def test_adds_integrity_and_policy_after_charset(self):
        s = Site(self)
        s.harden()
        html = s.html()
        self.assertIn('<link rel="stylesheet" href="/css/a.css" integrity="sha384-', html)
        self.assertIn('<script src="/js/a.js" defer integrity="sha384-', html)
        self.assertLess(html.index("Content-Security-Policy"), html.index("<script"))
        self.assertIn(harden.csp_hash("window.a=1"), html)
        self.assertEqual(check.check_page(s.root / "index.html", s.root), [])

    def test_is_idempotent(self):
        s = Site(self)
        s.harden()
        once = s.html()
        s.harden()
        self.assertEqual(once, s.html())

    def test_script_src_never_allows_unsafe_inline(self):
        policy = harden.build_policy({"'sha256-x'"}, "https://cloud.blowhorn.ai", [])
        self.assertNotIn("'unsafe-inline'", check.directive(policy, "script-src"))
        self.assertIn("'unsafe-inline'", check.directive(policy, "style-src"))
        self.assertEqual(check.directive(policy, "object-src"), ["'none'"])

    def test_refuses_inline_handler_and_external_script(self):
        with self.assertRaises(harden.HardenError):
            Site(self, PAGE.replace("<body>", '<body><a onclick="x()">').replace("</body>", "</a></body>")).harden()
        with self.assertRaises(harden.HardenError):
            Site(self, PAGE.replace('src="/js/a.js"', 'src="https://evil.example/a.js"')).harden()

    def test_refuses_reference_to_missing_file(self):
        with self.assertRaises(harden.HardenError):
            Site(self, PAGE.replace("/js/a.js", "/js/missing.js")).harden()

    def test_checker_catches_tampering(self):
        s = Site(self)
        s.harden()
        (s.root / "js/a.js").write_text("2")
        self.assertTrue(any("does not match" in p for p in check.check_page(s.root / "index.html", s.root)))
        s2 = Site(self)
        s2.harden()
        (s2.root / "index.html").write_text(s2.html().replace("<script>window.a=1</script>", "<script>window.a=2</script>"))
        self.assertTrue(any("not in script-src" in p for p in check.check_page(s2.root / "index.html", s2.root)))

    def test_policy_covers_every_host_the_third_party_check_allows(self):
        tp = load_third_party()
        policy = harden.build_policy(set(), "https://cloud.blowhorn.ai", harden.avatar_hosts(ROOT))
        for host in tp.SCRIPT_HOSTS - {"github.com"}:  # github.com is a link target, never fetched
            self.assertIn(host, policy)
        for host in tp.ANALYTICS_SCRIPT_HOSTS | set(tp.AVATAR_HOSTS):
            self.assertIn(host, policy)
        # list-manage is allowed by check-third-party but no form uses it; the policy rightly omits it.
        for host in tp.FORM_ACTION_HOSTS - {"calcotestudios.us15.list-manage.com"}:
            self.assertIn("https://" + host, check.directive(policy, "form-action"))


class SecurityTxtTests(unittest.TestCase):
    NOW = datetime(2026, 12, 11, tzinfo=timezone.utc)

    def run_txt(self, body):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / ".well-known").mkdir()
            (Path(d) / ".well-known/security.txt").write_text(body)
            return check.check_security_txt(Path(d), self.NOW)

    def good(self, expires=None):
        expires = expires or (self.NOW + timedelta(days=180)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        return (
            "Contact: mailto:security@blowhorn.ai\n"
            f"Expires: {expires}\n"
            "Canonical: https://blowhorn.ai/.well-known/security.txt\n"
            "Policy: https://example.com/p\n"
        )

    def test_valid(self):
        self.assertEqual(self.run_txt(self.good()), [])

    def test_expired_and_too_far(self):
        self.assertTrue(any("past" in p for p in self.run_txt(self.good("2026-01-01T00:00:00.000Z"))))
        self.assertTrue(any("year" in p for p in self.run_txt(self.good("2028-01-01T00:00:00.000Z"))))

    def test_missing_file_and_contact(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertTrue(check.check_security_txt(Path(d), self.NOW))
        self.assertTrue(self.run_txt(self.good().replace("Contact: mailto:", "Contact: ")))


if __name__ == "__main__":
    unittest.main()
