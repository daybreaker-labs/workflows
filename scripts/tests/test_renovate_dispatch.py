"""Execute renovate-dispatch.yml's github-script programs against isolated GitHub APIs."""

import json
import subprocess
import unittest
from pathlib import Path
from typing import override

ROOT = Path(__file__).resolve().parents[2]

DASHBOARD_CHECKBOX = " - [ ] <!-- unpend-branch=renovate/terraform-providers -->chore(deps): update terraform providers (`aws`, `datadog`, `oci`)"
PR_CHECKBOX = " - [ ] <!-- rebase-check -->If you want to rebase/retry this PR, check this box"


def scripts(path):
    programs = []
    lines = path.read_text().splitlines()
    for index, line in enumerate(lines):
        if line.strip() != "script: |":
            continue
        indent = len(line) - len(line.lstrip()) + 2
        body = []
        for following in lines[index + 1 :]:
            if following.strip() and len(following) - len(following.lstrip()) < indent:
                break
            body.append(following[indent:])
        programs.append("\n".join(body))
    return programs


HARNESS = r"""
const fs = require('node:fs');
const input = JSON.parse(fs.readFileSync(0, 'utf8'));
Object.assign(process.env, input.env);
const outputs = {}, calls = [], summary = [];
const core = {setOutput: (k,v) => outputs[k]=v};
core.summary = Object.fromEntries(['addHeading','addRaw','addLink','write'].map(k => [k, (...args) => {summary.push([k,args]);return core.summary}]));
const response = (name, data) => async args => {
  calls.push([name,args]);
  if(input.fail === name) throw new Error('API unavailable');
  return {data};
};
const github = {rest: {
  repos: {getCollaboratorPermissionLevel: response('permission', {permission: input.permission || 'write'}),
          getContent: async args => {
            calls.push(['content',args]);
            if(input.fail === 'content') throw new Error('API unavailable');
            return {data: input.roots?.[args.repo] ?? [{name:'renovate.json',type:'file'}]};
          }},
  pulls: {get: response('pull', input.pull)},
  actions: {createWorkflowDispatch: response('dispatch', undefined)}
}, paginate: async (...args) => {calls.push(['paginate',args]);if(input.fail === 'paginate') throw new Error('API unavailable');return String(args[0]).endsWith('/pulls') ? (input.open ?? []) : input.installed;}};
(async () => {
  try {await new (Object.getPrototypeOf(async function(){}).constructor)('context','github','core',input.program)(input.context,github,core);
    console.log(JSON.stringify({outputs,calls,summary}));
  } catch(error) {console.log(JSON.stringify({outputs,calls,summary,error:error.message}));}
})();
"""


def run(program, **arguments):
    result = subprocess.run(
        ["node", "-e", HARNESS],
        input=json.dumps({"program": program, **arguments}),
        text=True,
        capture_output=True,
        check=True,
    )
    return json.loads(result.stdout)


def context(event="push", repo="example", base="main"):
    return {
        "eventName": event,
        "repo": {"owner": "daybreaker-labs", "repo": repo},
        "payload": {
            "repository": {"full_name": f"daybreaker-labs/{repo}", "default_branch": base},
            "sender": {"login": "operator", "type": "User"},
            "ref": f"refs/heads/{base}",
            "deleted": False,
        },
    }


def dashboard():
    return {
        "state": "open",
        "title": "Dependency Dashboard",
        "user": {"login": "renovate[bot]"},
        "number": 12,
        "body": DASHBOARD_CHECKBOX.replace("[ ]", "[x]"),
    }


def pull(repo="example", base="main"):
    return {
        "state": "open",
        "user": {"login": "daybreaker-renovate[bot]"},
        "body": PR_CHECKBOX.replace("[ ]", "[X]"),
        "head": {
            "ref": "renovate/patches-and-digests",
            "repo": {"full_name": f"daybreaker-labs/{repo}", "fork": False},
        },
        "base": {"ref": base, "repo": {"full_name": f"daybreaker-labs/{repo}"}},
    }


class EventTests(unittest.TestCase):
    @classmethod
    @override
    def setUpClass(cls):
        cls.authorize, cls.dispatch = scripts(ROOT / ".github/workflows/renovate-dispatch.yml")

    def execute(self, ctx, enabled="true", **kwargs):
        return run(self.authorize, context=ctx, env={"RENOVATE_EVENTS_ENABLED": enabled}, **kwargs)

    def assert_allowed(self, ctx, target="daybreaker-labs/example", **kwargs):
        result = self.execute(ctx, **kwargs)
        self.assertNotIn("error", result)
        self.assertEqual(result["outputs"], {"allowed": "true", "repository": target})
        dispatched = run(self.dispatch, context=ctx, env={"TARGET_REPOSITORY": result["outputs"]["repository"]})
        self.assertEqual(
            dispatched["calls"][0][1]["inputs"], {"repository": target, "logLevel": "info", "dryRun": "false"}
        )
        return result

    def assert_skipped(self, ctx, **kwargs):
        result = self.execute(ctx, **kwargs)
        self.assertNotIn("error", result)
        self.assertEqual(result["outputs"], {"allowed": "false"})
        self.assertTrue(any(row[0] == "write" for row in result["summary"]))
        return result

    def test_switch_skips_without_api_or_authorization(self):
        for enabled in ("", "false", "TRUE", "1"):
            for event in ("push", "workflow_dispatch", "issue_comment", "workflow_run"):
                with self.subTest(enabled=enabled, event=event):
                    result = self.assert_skipped(context(event), enabled=enabled, fail="permission")
                    self.assertEqual(result["calls"], [])

    def test_push_allows_bots_and_default_main_or_develop(self):
        for base in ("main", "develop"):
            ctx = context(base=base)
            ctx["payload"]["sender"] = {"login": "atlantis[bot]", "type": "Bot"}
            ctx["payload"]["commits"] = [{"modified": ["renovate.json"]}]
            result = self.assert_allowed(ctx)
            self.assertFalse(any(call[0] == "paginate" for call in result["calls"]))
        waiting = {**pull("daybreaker-stack"), "auto_merge": {"merge_method": "squash"}}
        self.assert_allowed(context(repo="daybreaker-stack"), target="daybreaker-labs/daybreaker-stack", open=[waiting])

    def test_consumer_push_uses_the_same_gate_as_stack(self):
        self.assert_skipped(context(), open=[{**pull(), "auto_merge": None}])
        waiting = {**pull(), "auto_merge": {"merge_method": "squash"}}
        self.assert_allowed(context(), open=[waiting])

    def test_stack_push_without_waiting_automerge_skips_before_token(self):
        manual = {**pull("daybreaker-stack"), "auto_merge": None}
        human = {**pull("daybreaker-stack"), "user": {"login": "operator"}, "auto_merge": {"merge_method": "squash"}}
        other_base = {**pull("daybreaker-stack", base="develop"), "auto_merge": {"merge_method": "squash"}}
        for open_pulls in ([], [manual], [human], [other_base]):
            with self.subTest(open=open_pulls):
                result = self.assert_skipped(context(repo="daybreaker-stack"), open=open_pulls)
                route, params = result["calls"][0][1]
                self.assertEqual(route, "GET /repos/{owner}/{repo}/pulls")
                self.assertEqual(params["state"], "open")
                self.assertEqual(params["base"], "main")

    def test_stack_push_changing_renovate_config_dispatches_without_pull_lookup(self):
        for files in (
            {"modified": ["renovate.json"]},
            {"added": ["renovate-default.json"]},
            {"removed": ["renovate.json"]},
        ):
            with self.subTest(files=files):
                ctx = context(repo="daybreaker-stack")
                ctx["payload"]["commits"] = [{"modified": ["README.md"]}, files]
                result = self.assert_allowed(ctx, target="daybreaker-labs/daybreaker-stack")
                self.assertFalse(any(call[0] == "paginate" for call in result["calls"]))
        ctx = context(repo="daybreaker-stack")
        ctx["payload"]["commits"] = [{"modified": ["docs/renovate.json", "renovate.json5"]}]
        self.assert_skipped(ctx)

    def test_stack_push_gate_reads_recorded_pull_list(self):
        fixtures = ROOT / "scripts/tests/fixtures"
        recorded = json.loads((fixtures / "renovate-open-pulls.json").read_text())["pulls"]
        auto_merge = json.loads((fixtures / "renovate-auto-merge.json").read_text())["auto_merge"]
        self.assert_skipped(context(repo="daybreaker-stack"), open=recorded)
        waiting = [{**recorded[0], "auto_merge": auto_merge}]
        self.assert_allowed(context(repo="daybreaker-stack"), target="daybreaker-labs/daybreaker-stack", open=waiting)

    def test_stack_push_pull_lookup_failure_does_not_dispatch(self):
        result = self.execute(context(repo="daybreaker-stack"), fail="paginate")
        self.assertEqual(result["error"], "API unavailable")
        self.assertNotIn("allowed", result["outputs"])

    def test_every_event_targets_its_own_repository(self):
        ctx = context("workflow_dispatch", repo="daybreaker-stack")
        self.assert_allowed(ctx, target="daybreaker-labs/daybreaker-stack")
        ctx = context("issues", repo="daybreaker-stack")
        ctx["payload"].update(action="edited", issue=dashboard(), changes={"body": {"from": DASHBOARD_CHECKBOX}})
        self.assert_allowed(ctx, target="daybreaker-labs/daybreaker-stack")

    def test_push_rejects_nondefault_and_deletion(self):
        for change in ({"ref": "refs/heads/feature"}, {"deleted": True}, {"deleted": None}):
            ctx = context()
            ctx["payload"].update(change)
            self.assert_skipped(ctx)

    def test_positive_human_trigger_table(self):
        cases = []
        ctx = context("issues")
        ctx["payload"].update(action="edited", issue=dashboard(), changes={"body": {"from": DASHBOARD_CHECKBOX}})
        cases.append(ctx)
        for before in (
            " - [ ] <!-- approve-branch=renovate/typescript-7.x -->chore(deps): update dependency typescript to v7",
            "- [ ] <!-- manual job -->Check this box to trigger a request for Renovate to run again",
        ):
            ctx = context("issues")
            issue = dashboard()
            issue["body"] = before.replace("[ ]", "[x]")
            ctx["payload"].update(action="edited", issue=issue, changes={"body": {"from": before}})
            cases.append(ctx)
        ctx = context("pull_request_target")
        ctx["payload"].update(action="edited", pull_request=pull(), changes={"body": {"from": PR_CHECKBOX}})
        cases.append(ctx)
        for on_pull in (False, True):
            ctx = context("issue_comment")
            issue = dashboard()
            if on_pull:
                issue["pull_request"] = {"url": "https://api.github.com/pulls/12"}
            ctx["payload"].update(action="created", issue=issue, comment={"body": "  /renovate\n"})
            cases.append(ctx)
        cases.append(context("workflow_dispatch"))
        for permission in ("write", "maintain", "admin"):
            for ctx in cases:
                with self.subTest(event=ctx["eventName"], permission=permission):
                    self.assert_allowed(ctx, permission=permission, pull=pull())

    def test_authorization_is_current_and_fail_closed(self):
        ctx = context("workflow_dispatch")
        ctx["payload"]["sender"]["author_association"] = "OWNER"
        for permission in ("read", "triage", "none"):
            self.assert_skipped(ctx, permission=permission)
        result = self.execute(ctx, fail="permission")
        self.assertEqual(result["error"], "API unavailable")
        self.assertNotEqual(result["outputs"].get("allowed"), "true")
        ctx["payload"]["sender"]["type"] = "Bot"
        self.assertEqual(self.assert_skipped(ctx)["calls"], [])

    def test_checkbox_crlf_and_markdown_code_or_comment(self):
        ctx = context("issues")
        issue = dashboard()
        issue["body"] = "- [x] Update dependency\r\n- [ ] Other\r\n"
        ctx["payload"].update(
            action="edited", issue=issue, changes={"body": {"from": "- [ ] Update dependency\r\n- [ ] Other\r\n"}}
        )
        self.assert_allowed(ctx)
        for prefix, suffix in (("```markdown\n", "\n```"), ("~~~\n", "\n~~~"), ("    ", ""), ("<!--\n", "\n-->")):
            issue["body"] = prefix + "- [x] Update dependency" + suffix
            ctx["payload"]["changes"]["body"]["from"] = prefix + "- [ ] Update dependency" + suffix
            self.assert_skipped(ctx)

    def test_inline_backtick_release_note_does_not_hide_rebase_checkbox(self):
        ctx = context("pull_request_target")
        pr = pull()
        notes = "Release notes\n```npm i foo```\n\n"
        pr["body"] = notes + pr["body"]
        ctx["payload"].update(action="edited", pull_request=pr, changes={"body": {"from": notes + PR_CHECKBOX}})
        self.assert_allowed(ctx)

    def test_checkbox_rejects_text_uncheck_missing_before_and_bot(self):
        for before, after in (
            (None, "- [x] update"),
            ("- [x] update", "- [ ] update"),
            ("- [ ] old", "- [x] new"),
            ("text", "changed text"),
            ("- [ ] update", "text\n- [x] update"),
        ):
            ctx = context("issues")
            issue = dashboard()
            issue["body"] = after
            ctx["payload"].update(action="edited", issue=issue, changes={"body": {"from": before}})
            self.assert_skipped(ctx)
        ctx["payload"].update(changes={"body": {"from": "- [ ] update"}})
        ctx["payload"]["issue"]["body"] = "- [x] update"
        ctx["payload"]["sender"]["type"] = "Bot"
        self.assert_skipped(ctx)

    def test_dashboard_and_pull_must_be_valid(self):
        for mutation in ({"state": "closed"}, {"title": "Other"}, {"user": {"login": "operator"}}):
            ctx = context("issues")
            issue = dashboard()
            issue.update(mutation)
            ctx["payload"].update(action="edited", issue=issue, changes={"body": {"from": DASHBOARD_CHECKBOX}})
            self.assert_skipped(ctx)
        for mutate in (
            lambda p: p.update(state="closed"),
            lambda p: p["head"]["repo"].update(fork=True),
            lambda p: p["head"]["repo"].update(full_name="outside/example"),
            lambda p: p["head"].update(ref="feature"),
            lambda p: p["base"].update(ref="other"),
            lambda p: p["user"].update(login="operator"),
        ):
            pr = pull()
            mutate(pr)
            ctx = context("pull_request_target")
            ctx["payload"].update(action="edited", pull_request=pr, changes={"body": {"from": PR_CHECKBOX}})
            self.assert_skipped(ctx)
            ctx = context("issue_comment")
            issue = dashboard()
            issue["pull_request"] = {}
            ctx["payload"].update(action="created", issue=issue, comment={"body": "/renovate"})
            self.assert_skipped(ctx, pull=pr)

    def test_comment_exact_command_and_pull_api_failure(self):
        for body in ("/renovate now", "prefix /renovate", "/renovate\n/renovate", ""):
            ctx = context("issue_comment")
            ctx["payload"].update(action="created", issue=dashboard(), comment={"body": body})
            self.assert_skipped(ctx)
        ctx["payload"]["comment"]["body"] = "/renovate"
        ctx["payload"]["issue"]["pull_request"] = {}
        self.assertEqual(self.execute(ctx, fail="pull")["error"], "API unavailable")

    def test_workflow_run_only_agents_successful_pinfix_push(self):
        ctx = context("workflow_run", "agents")
        ctx["payload"].update(
            action="completed",
            workflow_run={
                "name": "renovate-pin-fix",
                "event": "push",
                "head_branch": "main",
                "conclusion": "success",
                "head_repository": {"full_name": "daybreaker-labs/agents"},
            },
        )
        self.assert_allowed(ctx, target="daybreaker-labs/agents")
        for key, value in (
            ("name", "image"),
            ("event", "pull_request"),
            ("head_branch", "feature"),
            ("conclusion", "failure"),
            ("head_repository", {"full_name": "outside/agents"}),
        ):
            changed = json.loads(json.dumps(ctx))
            changed["payload"]["workflow_run"][key] = value
            self.assert_skipped(changed)
        ctx["repo"]["repo"] = "example"
        ctx["payload"]["repository"]["full_name"] = "daybreaker-labs/example"
        self.assert_skipped(ctx)

    def test_unlisted_events_and_actions_skip(self):
        for event in ("pull_request", "release", "unknown"):
            self.assert_skipped(context(event))
        for action in ("opened", "synchronize", "closed"):
            ctx = context("pull_request_target")
            ctx["payload"].update(action=action, pull_request=pull())
            self.assert_skipped(ctx)
        ctx = context()
        ctx["repo"]["owner"] = "outside"
        self.assertIn("error", self.execute(ctx))

    def test_dispatch_http_failure_is_not_reported_as_success(self):
        result = run(
            self.dispatch, context=context(), env={"TARGET_REPOSITORY": "daybreaker-labs/example"}, fail="dispatch"
        )
        self.assertEqual(result["error"], "API unavailable")
        self.assertEqual(result["summary"], [])


if __name__ == "__main__":
    unittest.main()
