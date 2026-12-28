import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import opensourceradar as o

API = "https://staging-api.example"
CALLBACK = "https%3A%2F%2Fstaging-api.example%2Fapi%2Fv1%2Foauth%2Fgithub%2Fcallback"
GITHUB = f"https://github.com/login/oauth/authorize?client_id=x&redirect_uri={CALLBACK}&state={'s' * 32}"
DENIED = {"status": 401, "type": o.PROBLEM, "instance": "/api/v1/users/me"}


def ok(**data):
    return 200, json.dumps({"data": data}).encode()


def issue(difficulty="easy", **values):
    return {"state": "open", "issue_number": 7, "difficulty": difficulty, "summary": "text", **values}


class Journeys(unittest.TestCase):
    def setUp(self):
        self.location = GITHUB
        self.replies = {
            "/feature-flags/": ok(flags={}),
            "/users/me": (401, json.dumps(DENIED).encode()),
            "type=repository": ok(repositories=[{"name": "web", "owner": {"login": "org"}}]),
            "/issues/org/web": ok(issues=[]),
            "type=invalid": (400, b""),
            "difficulty=easy": ok(issues=[issue()]),
            "difficulty=": ok(type="issue"),
            "type=issue": ok(issues=[issue()]),
        }
        for patcher in (patch.object(o.d, "request", self.request), patch.object(o.d.time, "sleep"),
                        patch.object(o, "location", lambda *_: self.location),
                        patch.object(o.d, "note")):
            self.note = patcher.start()
            self.addCleanup(patcher.stop)

    def request(self, url, headers):
        return next(reply for part, reply in self.replies.items() if part in url)

    def run_all(self):
        o.journeys(API, {}, API, ["go.mod"])

    def stops(self, name):
        with self.assertRaisesRegex(RuntimeError, name):
            self.run_all()

    def test_healthy_staging_passes(self):
        self.assertTrue(o.contract(API, {}))
        self.run_all()
        self.note.assert_called_once_with("Staging journeys passed: login, discovery, search, classification")

    def test_affected_paths(self):
        for path, names in (("internal/handlers/githuboauth/login.go", ["login"]),
                            ("internal/handlers/search/handle_search.go", ["search"]),
                            ("internal/repositories/openai_repository.go", ["discovery", "classification"]),
                            ("src/components/issue-card.tsx", ["discovery", "search", "classification"]),
                            ("migrations/000010_x.up.sql", list(o.CHECKS)), ("wrangler.toml", list(o.CHECKS))):
            self.assertEqual(o.affected([path]), names, path)
        self.assertEqual(o.affected([]), [])
        self.assertFalse(o.d.scope(["docs/a.md", "README.md"])["ship"])

    def test_broken_contract(self):
        for part, reply in (("/users/me", ok()), ("/users/me", (401, b'{"status":401}')),
                            ("/feature-flags/", (500, b"")), ("/feature-flags/", ok(flags=None))):
            with patch.dict(self.replies, {part: reply}):
                self.assertFalse(o.contract(API, {}))
        self.replies["/feature-flags/"] = (503, b"")
        with self.assertRaisesRegex(RuntimeError, "Ambiguous"):
            o.contract(API, {})

    def test_failed_login_stops_promotion(self):
        for self.location in ("", "https://evil.example/login/oauth/authorize",
                              GITHUB.replace("staging-api", "api"), GITHUB.replace("client_id=x", "client_id="),
                              GITHUB.split("&state")[0]):
            self.stops("login")

    def test_unavailable_dependency_names_the_journey(self):
        self.replies["type=repository"] = (503, b"")
        self.stops("discovery journey: unknown")

    def test_missing_or_wrong_data_stops_promotion(self):
        for part, reply, name in (
                ("type=repository", ok(repositories=[]), "discovery"),
                ("/issues/org/web", (404, b""), "discovery"),
                ("type=invalid", ok(), "search"),
                ("type=issue", ok(issues=[issue(state="closed")]), "search"),
                ("difficulty=easy", ok(issues=[issue("hard")]), "classification"),
                ("difficulty=easy", ok(issues=[issue(summary=" ")]), "classification"),
                ("difficulty=easy", ok(type="issue"), "classification")):
            with patch.dict(self.replies, {part: reply}):
                self.stops(name)


if __name__ == "__main__":
    unittest.main()
