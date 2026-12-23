"""Serialized delivery for protected main. Called only from trusted workflow steps."""
import json
import os
import re
import subprocess
import time
import urllib.error
import urllib.request

env = os.environ


def require(condition, reason):
    if not condition:
        raise RuntimeError(reason)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def request(url, headers, body=None, method=None, timeout=20):
    data = None if body is None else json.dumps(body).encode()
    # Identify automated checks to the edge, including requests without credentials.
    headers = {"User-Agent": "Daybreaker-Delivery/1.0 (+https://github.com/daybreaker-labs/workflows)",
               "Content-Type": "application/json", **headers}
    req = urllib.request.Request(url, data, headers, method=method)
    try:
        with urllib.request.build_opener(NoRedirect).open(req, timeout=timeout) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as error:
        return error.code, error.read(8192) if error.code == 401 else b""


def api(path, token, body=None, method=None):
    require(token, "Missing API credential")
    code, raw = request("https://api.github.com/repos/" + path,
                        {"Authorization": "Bearer " + token}, body, method)
    require(200 <= code < 300, f"GitHub request failed ({code}) for {path}")
    return json.loads(raw) if raw else {}


def variable(name, value=None):
    path = env["GITHUB_REPOSITORY"] + "/actions/variables/" + name
    token = env["STATE_TOKEN"]
    if value is None:
        return api(path, token)["value"]
    api(path, token, {"name": name, "value": json.dumps(value)}, "PATCH")


def state():
    return json.loads(variable("DELIVERY_STATE"))


def save(record):
    variable("DELIVERY_STATE", record)


def note(text):
    print(text)
    with open(env["GITHUB_STEP_SUMMARY"], "a") as summary:
        print(text, file=summary)


def output(**values):
    with open(env["GITHUB_OUTPUT"], "a") as dest:
        for name, value in values.items():
            require("\n" not in str(value), "Unsafe output")
            print(f"{name}={value}", file=dest)


def git(*args):
    return subprocess.check_output(["git", *args], text=True).strip()


def revision(sha):
    require(re.fullmatch("[a-f0-9]{40}", sha), "Expected full commit SHA")
    git("merge-base", "--is-ancestor", sha, "origin/main")
    return sha


def mode():
    value = variable("DELIVERY_MODE")
    require(value in ("auto", "hold"), "Delivery disabled")
    return value


def review(target):
    """Match the protected squash to its reviewed tree, even on dispatch."""
    repo = env["GITHUB_REPOSITORY"]
    token = env["GH_TOKEN"]
    pulls = api(repo + "/commits/" + target + "/pulls", token)
    matching = [p for p in pulls if p["merge_commit_sha"] == target and p["merged_at"]
                and p["base"]["ref"] == "main" and p["base"]["repo"]["full_name"] == repo]
    require(len(matching) == 1, "Expected one reviewed squash into main")
    pull = matching[0]
    head = api(repo + "/git/commits/" + pull["head"]["sha"], token)
    require(git("rev-parse", target + "^{tree}") == head["tree"]["sha"], "Squash tree differs from reviewed source")
    note(pull["html_url"])


def select(commits):
    """Never collapse a requested boundary into either adjacent batch."""
    for i, (sha, subject) in enumerate(commits):
        if "[separate]" in subject:
            return commits[i-1][0] if i else sha
        if "[hold]" in subject:
            return sha
    return commits[-1][0]


def scope(files):
    runtime = [p for p in files if not p.startswith("docs/") and
               p not in ("README.md", "AGENTS.md", "CLAUDE.md")]
    return {
        "ship": bool(runtime),
        "full": any(re.search(r"auth|consultation|draft|editor|provider|proxy|router|middleware|login|session|contract|worker/|^migrations/", p, re.I) for p in runtime),
        "schema": any(p.startswith("migrations/") for p in runtime),
    }


def authorize(action):
    if action != "deliver":
        require(action in ("release", "resume", "restore") and
                env["GITHUB_EVENT_NAME"] == "workflow_dispatch" and
                env["GITHUB_ACTOR"] == env["OWNER"] == env["GITHUB_TRIGGERING_ACTOR"],
                "Only the owner can release, resume or restore")


def plan():
    require(env["GITHUB_REF"] == "refs/heads/main", "Run on main only")
    mode()
    data = state()
    action = env.get("COMMAND") or "deliver"
    base = revision(data["current"]["sha"])
    pending = data.get("pending", {})
    require(not data.get("switching"), "Interrupted activation. Reconcile live versions first")
    authorize(action)
    if action == "restore":
        require(env["EXPECTED"] == base and data.get("previous") and data["safe"],
                "Stale or incompatible recovery")
        output(target=base, phase="restore")
        return
    if data.get("held") and action != "resume":
        if action != "release":
            note("Staging is reserved for " + pending["sha"])
            return
        require(env["EXPECTED"] == pending["sha"] and mode() == "auto", "Hold or revision changed")
        output(target=revision(pending["sha"]), phase="release")
        return
    require(action in ("deliver", "resume"), "No staged candidate")
    if data.get("paused") and action != "resume":
        note("Production paused. Resume only with a reviewed fix.")
        return
    head = revision(env["GITHUB_SHA"])
    if head != git("rev-parse", "origin/main"):
        note("Superseded before staging")
        return
    git("merge-base", "--is-ancestor", base, head)
    if base == head:
        return
    log = git("log", "--reverse", "--first-parent", "--format=%H %s", base + ".." + head)
    commits = [line.split(" ", 1) for line in log.splitlines()]
    # Ignore empty groups before a boundary without consuming a later change.
    rest = commits
    while rest:
        target = select(rest)
        files = git("diff", "--no-renames", "--name-only", "-z", base, target).split("\0")
        if scope([p for p in files if p])["ship"]:
            break
        rest = rest[1 + next(i for i, pair in enumerate(rest) if pair[0] == target):]
    if action == "resume":
        failed = data.get("failed") or pending.get("sha")
        require((data.get("paused") or (pending and (data.get("held") or not data.get("qualified")))) and
                env["EXPECTED"] == head and head != failed, "Resume requires the exact corrected revision")
        require(scope(git("diff", "--name-only", revision(failed), head).splitlines())["ship"],
                "No correction since failure")
        target = head
    for sha, _ in commits:
        review(sha)
        if sha == target:
            break
    files = git("diff", "--no-renames", "--name-only", "-z", base, target).split("\0")
    checks = scope([p for p in files if p])
    if not checks["ship"]:
        if action == "resume":
            save({"current": data["current"]})
        note("No runtime changes")
        return
    candidate = {"sha": target, **checks,
                 "incompatible": "[no-rollback]" in git("log", "--format=%s", base + ".." + target),
                 "hold": "[hold]" in git("log", "--format=%s", base + ".." + target) or mode() != "auto"}
    if pending.get("sha") == target and pending.get("digest"):
        candidate["digest"] = pending["digest"]
    data.pop("qualified", None)
    data.pop("held", None)
    data.update(pending=candidate, run=env["GITHUB_RUN_ID"])
    save(data)
    note(f"Candidate [{target}](https://github.com/{env['GITHUB_REPOSITORY']}/compare/{base}...{target})")
    output(target=target, phase="stage", digest=candidate.get("digest", ""))


def probe(check, attempts=4, delay=10):
    # Only explicit repeatable application failures warrant unattended recovery.
    failed = 0
    for attempt in range(attempts):
        if attempt:
            time.sleep(delay)
        try:
            if check():
                return "healthy"
            failed += 1
        except (OSError, ValueError):
            pass
    return "regression" if failed == attempts else "unknown"


def qualify(driver):
    data = state()
    item = data["pending"]
    require(data["run"] == env["GITHUB_RUN_ID"] and item["sha"] == env["TARGET"], "Stale staging run")
    mode()
    driver.stage(item, data)
    require(driver.staged(item), "Staging did not pass")
    data["held"] = item["hold"] or mode() != "auto"
    data["qualified"] = item["sha"]
    save(data)
    note("Staging passed " + item["sha"])
    if data["held"]:
        note("Waiting for owner release of this SHA")
    else:
        output(promote="yes")


def activate(driver):
    data = state()
    old = data["current"]
    action = env.get("COMMAND") or "deliver"
    authorize(action)
    restore = action == "restore"
    require(not data.get("switching"), "Unresolved switch")
    if restore:
        require(old["sha"] == env["TARGET"] and data["safe"], "Restore target changed")
        item = data["previous"]
    else:
        item = data["pending"]
        require(item["sha"] == data["qualified"] == env["TARGET"], "Unqualified candidate")
        require((data["held"] and action == "release") or
                (not data["held"] and data["run"] == env["GITHUB_RUN_ID"]), "Hold changed")
        require(driver.matches_stage(item), "Staged version changed")
        require(driver.live(old) and probe(lambda: driver.healthy(old)) == "healthy", "Unhealthy baseline")
    require(mode() == "auto", "Production held")
    require(driver.live(old) and state() == data, "Production changed or held")
    safe = not item.get("schema") and not restore and not item.get("incompatible")
    if not restore:
        driver.prepare(item)
    data.update(switching=True, paused=True)
    save(data)
    note(f"Activating {item['sha']} from {old['sha']}")
    driver.switch(item, old, restore)
    require(driver.live(item), "Activation uncertain. Delivery paused")
    result = probe(lambda: driver.healthy(item))
    if result == "regression" and safe and driver.live(item) and mode() == "auto":
        driver.switch(old, item, True)
        require(driver.live(old) and probe(lambda: driver.healthy(old)) == "healthy",
                "Recovery unverified. Delivery paused")
        save({"current": old, "paused": True, "failed": item["sha"]})
        note("Restored " + old["sha"] + " after regression. Delivery paused.")
        raise RuntimeError("Regression reverted")
    require(result == "healthy", "Recovery unsafe or uncertain. Delivery paused")
    save({"current": item, "previous": old, "safe": safe, "paused": restore,
          "failed": old["sha"] if restore else ""})
    note(f"Verified {item['sha']} ({item['version']}) replacing {old['sha']} ({old['version']}). " +
         ("Delivery paused." if restore else "Restore with the restore action against this SHA."))


def access(prefix):
    headers = {"CF-Access-Client-Id": env[prefix + "_ID"],
               "CF-Access-Client-Secret": env[prefix + "_SECRET"]}
    require(all(headers.values()), "Missing scoped Access credentials")
    return headers


def auth_challenge(status, raw):
    if status != 401:
        return False
    problem = json.loads(raw)
    return (problem.get("status") == 401 and problem.get("instance") == "/api/v1/users/me" and
            problem.get("type") == "https://explicavet.com.br/errors/authentication-required")


def staging_contract(url, origin, full):
    """Use only the caller's fixed staging URL. Never follow redirects or print data."""
    headers = {**access("STAGING"), "Origin": origin}
    status, raw = request(url + "/api/v1/users/me", headers)
    require(auth_challenge(status, raw), "Expected authentication challenge in staging")
    if not full:
        return
    require(env.get("ENABLE_SYNTHETIC") == "true", "Synthetic check requires an authorized budget")
    require(env.get("TEST_EMAIL") and env.get("TEST_PASSWORD"), "Missing synthetic identity")
    status, raw = request(url + "/api/v1/auth/login", headers, {
        "email": env["TEST_EMAIL"], "password": env["TEST_PASSWORD"]})
    require(status == 200, "Synthetic sign-in failed")
    token = json.loads(raw)["access_token"]
    require(token, "Empty test session")
    headers["Authorization"] = "Bearer " + token
    status, raw = request(url + "/api/v1/consultation-drafts", headers, {
        "notes": "Teste fictício. Cão de brinquedo em consulta simulada de rotina. Sem queixas."
    }, timeout=65)
    require(status == 200, "Synthetic draft failed")
    result = json.loads(raw)
    require(result.get("draft") and result.get("disclaimer") and result.get("requires_review") is True,
            "Incomplete synthetic draft")


if __name__ == "__main__":
    plan()
