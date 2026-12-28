"""Read-only OpenSourceRadar checks for the API and web delivery drivers.

They use anonymous requests to routes that read the database, so they cost nothing
and change no user data. The login check only leaves an OAuth state that expires.
"""
import json
import re
import urllib.error
import urllib.request
from urllib.parse import parse_qs, urlsplit

import delivery as d
from delivery import require

PROBLEM = "https://opensourceradar.dev/errors/authentication-required"
LEVELS = ("easy", "medium", "hard")
# A path that matches no pattern runs every journey.
AFFECTED = {
    "login": r"oauth|auth|user|session|sign.?in|login",
    "discovery": r"repositor|issue|sync|discover|jobs",
    "search": r"search|issue",
    "classification": r"classif|difficult|openai|jev|evalsample|issue",
}


def read(url, headers):
    status, raw = d.request(url, headers)
    require(status not in (403, 429, 502, 503, 504), "Ambiguous edge or dependency failure")
    return status, raw


def data(url, headers):
    status, raw = read(url, headers)
    if status != 200:
        raise LookupError(status)
    return json.loads(raw)["data"]


def contract(url, headers):
    """Read the database through a public route, then check that a protected one refuses."""
    try:
        flags = data(url + "/api/v1/feature-flags/", headers)["flags"]
    except LookupError:
        return False
    status, raw = read(url + "/api/v1/users/me", headers)
    if status != 401 or not isinstance(flags, dict):
        return False
    problem = json.loads(raw)
    return (problem.get("status") == 401 and problem.get("type") == PROBLEM and
            problem.get("instance") == "/api/v1/users/me")


def location(url, headers):
    # A bot User-Agent keeps this out of the count of started sign-ins.
    request = urllib.request.Request(url, headers={**headers, "User-Agent": "Daybreaker-Delivery-Bot/1.0"})
    try:
        with urllib.request.build_opener(d.NoRedirect).open(request, timeout=20):
            return ""
    except urllib.error.HTTPError as error:
        return error.headers.get("Location", "") if error.code in (302, 307) else ""


def login(url, headers, api):
    target = urlsplit(location(url + "/api/v1/oauth/github/login", headers))
    query = parse_qs(target.query)
    return (target[:3] == ("https", "github.com", "/login/oauth/authorize") and
            query["redirect_uri"] == [api + "/api/v1/oauth/github/callback"] and
            bool(query["client_id"][0]) and len(query["state"][0]) >= 16)


def discovery(url, headers, api):
    found = data(url + "/api/v1/search?type=repository&action=recently-scanned&page_size=1", headers)
    repository = found["repositories"][0]
    name = repository["owner"]["login"] + "/" + repository["name"]
    require(re.fullmatch(r"[\w.-]+/[\w.-]+", name), "Unexpected repository name")
    return isinstance(data(url + "/api/v1/issues/" + name + "?page_size=1", headers), (dict, list))


def search(url, headers, api):
    issue = data(url + "/api/v1/search?type=issue&page_size=1", headers)["issues"][0]
    status, _ = read(url + "/api/v1/search?type=invalid", headers)
    return issue["state"] == "open" and issue["issue_number"] > 0 and status == 400


def classification(url, headers, api):
    """Stored results only. The API tests cover the classifier with fixtures."""
    seen = 0
    for level in LEVELS:
        issues = data(url + f"/api/v1/search?type=issue&difficulty={level}&page_size=5", headers)
        # The API leaves the list out when nothing matches.
        issues = issues.get("issues", [])
        if any(i["difficulty"] != level or not i["summary"].strip() for i in issues):
            return False
        seen += len(issues)
    return seen > 0


CHECKS = {"login": login, "discovery": discovery, "search": search, "classification": classification}


def affected(files):
    names = set()
    for path in files:
        matched = {name for name, pattern in AFFECTED.items() if re.search(pattern, path, re.I)}
        names |= matched or CHECKS.keys()
    return [name for name in CHECKS if name in names]


def changed(base, target):
    files = d.git("diff", "--no-renames", "--name-only", "-z", d.revision(base), d.revision(target))
    return [path for path in files.split("\0") if path]


def journeys(url, headers, api, files):
    """Run the journeys that the changed files affect. Name the one that stops promotion."""
    names = affected(files)
    for name in names:
        def check():
            try:
                return CHECKS[name](url, headers, api)
            except (LookupError, TypeError, AttributeError):
                return False
            except RuntimeError as error:
                raise OSError(error) from error
        result = d.probe(check)
        require(result == "healthy", f"Staging {name} journey: {result}")
    d.note("Staging journeys passed: " + (", ".join(names) or "none affected"))
