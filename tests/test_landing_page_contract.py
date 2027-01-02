"""Guard the static, separately authenticated workspace entry page."""
from html.parser import HTMLParser
from pathlib import Path
import unittest

LANDING = Path(__file__).resolve().parents[1] / "deploy/production/landing/index.html"


class Landing(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tags = []
        self.links = []
        self.text = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        self.tags.append((tag, attrs))
        if tag == "a":
            self.links.append(attrs)

    def handle_data(self, data):
        self.text.append(data)


class TestLanding(unittest.TestCase):
    def setUp(self):
        self.page = Landing()
        self.page.feed(LANDING.read_text(encoding="utf-8"))

    def test_workspaces_remain_independent_full_card_links(self):
        self.assertEqual(
            [(a["href"], a["aria-label"]) for a in self.page.links],
            [("https://marketing.teleautomation.online", "Open Marketing"),
             ("https://operations.teleautomation.online", "Open Operations")],
        )
        self.assertTrue(all("app" in a["class"].split() for a in self.page.links))
        self.assertTrue(all("target" not in a for a in self.page.links))

    def test_static_no_session_no_external_resources(self):
        self.assertFalse({"script", "iframe", "form", "input", "object", "embed", "link"} &
                         {tag for tag, _ in self.page.tags})
        self.assertTrue(all("src" not in attrs for tag, attrs in self.page.tags))
        self.assertTrue(any(tag == "meta" and attrs.get("name") == "robots" and
                            attrs.get("content") == "noindex, nofollow"
                            for tag, attrs in self.page.tags))

    def test_all_workspace_capabilities_and_separate_sign_in_remain_visible(self):
        text = " ".join(self.page.text).lower()
        for term in ("telegram accounts", "groups", "forwarding", "campaigns", "inbox", "crm",
                     "candidates", "bookings", "interviews", "payments", "reconciliation", "data room",
                     "separate sign-in"):
            self.assertIn(term, text)

if __name__ == "__main__":
    unittest.main()
