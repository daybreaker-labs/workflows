import os
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import delivery as d


class Delivery(unittest.TestCase):
    def test_batch(self):
        self.assertEqual(d.select([("1", "fix"), ("2", "feature")]), "2")
        self.assertEqual(d.select([("1", "fix"), ("2", "[separate]")]), "1")
        self.assertEqual(d.select([("1", "[separate]"), ("2", "next")]), "1")
        self.assertEqual(d.select([("1", "[hold]"), ("2", "next")]), "1")
        self.assertFalse(d.scope(["README.md", "docs/note"])["ship"])
        self.assertTrue(d.scope(["internal/auth.go", "logo"])["full"])
        self.assertTrue(d.scope(["migrations/new.sql", "typo"])["schema"])

    def test_uncertain_signal(self):
        self.assertEqual(d.probe(Mock(side_effect=[False, TimeoutError(), False, False]), delay=0), "unknown")
        self.assertEqual(d.probe(Mock(side_effect=[False, True]), delay=0), "healthy")

    def setUp(self):
        self.old = {"sha": "a", "version": "old"}
        self.new = {"sha": "b", "version": "new"}
        self.data = {"current": self.old, "pending": self.new, "run": "1", "qualified": "b", "held": False}
        self.driver = Mock()
        self.saved = []
        for obj in [patch.dict(os.environ, TARGET="b", GITHUB_RUN_ID="1", COMMAND="deliver",
                                    OWNER="owner", GITHUB_ACTOR="owner", GITHUB_TRIGGERING_ACTOR="owner",
                                    GITHUB_EVENT_NAME="workflow_dispatch"),
                    patch.object(d, "state", side_effect=lambda: self.data.copy()),
                    patch.object(d, "mode", return_value="auto"), patch.object(d, "note"),
                    patch.object(d, "save", side_effect=lambda x: self.saved.append(x.copy())),
                    patch.object(d.time, "sleep")]:
            obj.start()
            self.addCleanup(obj.stop)

    def test_restore_once(self):
        self.driver.healthy.side_effect = [True, False, False, False, False, True]
        with self.assertRaisesRegex(RuntimeError, "Regression reverted"):
            d.activate(self.driver)
        self.assertEqual(self.driver.switch.call_count, 2)
        self.assertEqual(self.saved[-1], {"current": self.old, "paused": True, "failed": "b"})

    def test_migrations_block_restore(self):
        self.new["schema"] = True
        self.driver.healthy.side_effect = [True] + [False] * 4
        with self.assertRaisesRegex(RuntimeError, "unsafe"):
            d.activate(self.driver)
        self.assertEqual(self.driver.switch.call_count, 1)
        self.assertTrue(self.saved[-1]["paused"])

    def test_no_rollback_marker_blocks_restore(self):
        self.new["incompatible"] = True
        self.driver.healthy.side_effect = [True] + [False] * 4
        with self.assertRaisesRegex(RuntimeError, "unsafe"):
            d.activate(self.driver)
        self.driver.switch.assert_called_once()
        self.assertTrue(self.saved[-1]["paused"] and self.saved[-1]["switching"])

    def test_failed_restore_stays_paused_without_a_loop(self):
        self.driver.healthy.side_effect = [True] + [False] * 8
        with self.assertRaisesRegex(RuntimeError, "Recovery unverified"):
            d.activate(self.driver)
        self.assertEqual(self.driver.switch.call_count, 2)
        self.assertTrue(self.saved[-1]["paused"] and self.saved[-1]["switching"])

    def test_unknown_live_version_is_not_restored(self):
        self.driver.live.side_effect = [True, True, False]
        with self.assertRaisesRegex(RuntimeError, "Activation uncertain"):
            d.activate(self.driver)
        self.driver.switch.assert_called_once()
        self.assertTrue(self.saved[-1]["paused"] and self.saved[-1]["switching"])

    def test_monitoring_outage_before_activation_keeps_production(self):
        self.driver.healthy.side_effect = TimeoutError()
        with self.assertRaisesRegex(RuntimeError, "Unhealthy baseline"):
            d.activate(self.driver)
        self.driver.switch.assert_not_called()

    def plan(self, **command):
        with patch.dict(os.environ, {"GITHUB_REF": "refs/heads/main", "GITHUB_SHA": "c", **command}), \
             patch.object(d, "revision", side_effect=lambda sha: sha), \
             patch.object(d, "git", return_value="c"), patch.object(d, "output") as output:
            try:
                d.plan()
            finally:
                output.assert_not_called()

    def test_queued_merge_cannot_bypass_a_pause_or_interrupted_switch(self):
        self.data = {"current": self.old, "paused": True, "failed": "b"}
        self.plan(COMMAND="deliver")
        self.data["switching"] = True
        for command in ("deliver", "release", "restore", "resume"):
            with self.assertRaisesRegex(RuntimeError, "Interrupted activation"):
                self.plan(COMMAND=command, EXPECTED="a")
        self.assertEqual(self.saved, [])

    def test_commands_reject_stale_revisions_and_other_accounts(self):
        self.data.update(held=True, previous=self.new, safe=True)
        with self.assertRaisesRegex(RuntimeError, "Hold or revision changed"):
            self.plan(COMMAND="release", EXPECTED="stale")
        with self.assertRaisesRegex(RuntimeError, "Stale or incompatible"):
            self.plan(COMMAND="restore", EXPECTED="stale")
        for command in ("release", "restore", "resume"):
            with self.assertRaisesRegex(RuntimeError, "Only the owner"):
                self.plan(COMMAND=command, EXPECTED="b", GITHUB_ACTOR="someone")
        self.assertEqual(self.saved, [])

    def test_hold_and_stale(self):
        self.data["held"] = True
        with self.assertRaisesRegex(RuntimeError, "Hold changed"):
            d.activate(self.driver)
        self.data.update(held=False, qualified="older")
        with self.assertRaisesRegex(RuntimeError, "Unqualified"):
            d.activate(self.driver)
        self.driver.switch.assert_not_called()

    def test_failed_stage(self):
        self.driver.staged.return_value = False
        with self.assertRaisesRegex(RuntimeError, "Staging"):
            d.qualify(self.driver)
        self.assertEqual(self.saved, [])

    def test_manual_restore(self):
        os.environ.update(COMMAND="restore", TARGET="a")
        self.data.update(previous=self.new, safe=True)
        d.activate(self.driver)
        self.driver.switch.assert_called_once_with(self.new, self.old, True)
        self.assertTrue(self.saved[-1]["paused"])

    def test_no_paid_call_on_quick_path(self):
        with patch.object(d, "access", return_value={}), patch.object(d, "request", return_value=(401, b'{"type":"https://explicavet.com.br/errors/authentication-required","status":401,"instance":"/api/v1/users/me"}')) as req:
            d.staging_contract("https://example.test", "https://example.test", False)
            req.assert_called_once()

    def test_manual_rerun_actor(self):
        os.environ.update(COMMAND="restore", GITHUB_TRIGGERING_ACTOR="someone")
        with self.assertRaisesRegex(RuntimeError, "Only the owner"):
            d.activate(self.driver)
        self.driver.switch.assert_not_called()

    def test_requests_identify_delivery(self):
        with patch.object(d.urllib.request, "build_opener") as opener:
            d.request("https://example.test/", {})
            req = opener.return_value.open.call_args.args[0]
            self.assertTrue(req.get_header("User-agent").startswith("Daybreaker-Delivery/"))

    def test_proxy_challenge_cannot_qualify(self):
        self.assertFalse(d.auth_challenge(401, b'{"status":401}'))

    def test_release_held_exact_version(self):
        self.data["held"] = True
        os.environ["COMMAND"] = "release"
        self.driver.matches_stage.return_value = False
        with self.assertRaisesRegex(RuntimeError, "Staged version changed"):
            d.activate(self.driver)
        self.driver.switch.assert_not_called()
        self.driver.matches_stage.return_value = True
        d.activate(self.driver)
        self.assertEqual(self.saved[-1]["current"], self.new)
        self.assertEqual(self.saved[-1]["previous"], self.old)

    def test_late_restore(self):
        os.environ.update(COMMAND="restore", TARGET="stale")
        self.data.update(previous=self.new, safe=True)
        with self.assertRaisesRegex(RuntimeError, "Restore target"):
            d.activate(self.driver)
        self.driver.switch.assert_not_called()

    @patch.dict(os.environ, GITHUB_REPOSITORY="org/repo", GH_TOKEN="test")
    def test_unreviewed_or_changed_tree(self):
        pr = {"merge_commit_sha": "b", "merged_at": "today", "base": {"ref": "main", "repo": {"full_name":"org/repo"}},
              "head": {"sha":"pr"}, "html_url":"fixture"}
        with patch.object(d, "api", side_effect=[[], [pr], {"tree":{"sha":"different"}}]), patch.object(d, "git", return_value="tree"):
            with self.assertRaisesRegex(RuntimeError, "reviewed squash"):
                d.review("b")
            with self.assertRaisesRegex(RuntimeError, "tree differs"):
                d.review("b")

    def test_mixed_signals_pause_without_reverting(self):
        self.driver.healthy.side_effect = [True, False, TimeoutError(), False, False]
        with self.assertRaisesRegex(RuntimeError, "uncertain"):
            d.activate(self.driver)
        self.driver.switch.assert_called_once()
        self.assertTrue(self.saved[-1]["switching"])


class Queue(unittest.TestCase):
    def test_batch_hold_release_and_restore(self):
        import copy
        import tempfile
        import subprocess
        with tempfile.TemporaryDirectory() as work:
            before = os.getcwd()
            self.addCleanup(os.chdir, before)
            os.chdir(work)
            def commit(path, message):
                Path(path).write_text(message)
                d.git("add", path)
                d.git("-c", "user.name=Test", "-c", "user.email=t@example.org",
                      "-c", "commit.gpgsign=false", "commit", "-m", message)
                d.git("update-ref", "refs/remotes/origin/main", "HEAD")
                return d.git("rev-parse", "HEAD")
            subprocess.check_call(["git", "init", "-q", "-b", "main"])
            base = commit("main", "baseline")
            commit("README.md", "docs [separate]")
            commit("auth.go", "first")
            head = commit("logo", "second [hold]")
            current = {"current": {"sha": base, "version": "initial"}}
            def save(data):
                current.clear()
                current.update(copy.deepcopy(data))
            driver = Mock()
            env = dict(GITHUB_REF="refs/heads/main", GITHUB_SHA=head, COMMAND="deliver", GITHUB_RUN_ID="11",
                       GITHUB_REPOSITORY="fixture/example", TARGET=head, OWNER="owner", GITHUB_TRIGGERING_ACTOR="owner",
                       GITHUB_ACTOR="owner", GITHUB_EVENT_NAME="workflow_dispatch", EXPECTED=head)
            with patch.dict(os.environ, env), patch.object(d, "state", side_effect=lambda: copy.deepcopy(current)), \
                 patch.object(d, "save", side_effect=save), patch.object(d, "mode", return_value="auto"), \
                 patch.object(d, "review") as review, patch.object(d, "output") as output, patch.object(d, "note"):
                d.plan()
                self.assertEqual(review.call_count, 3)
                self.assertTrue(current["pending"]["full"])
                current["pending"]["version"] = "qualified"
                d.qualify(driver)
                self.assertTrue(current["held"])
                output.reset_mock()
                os.environ["GITHUB_SHA"] = commit("other", "queued")
                d.plan()
                output.assert_not_called()
                os.environ["COMMAND"] = "release"
                d.plan()
                output.assert_called_once_with(target=head, phase="release")
                d.activate(driver)
                self.assertEqual(current["current"]["sha"], head)
                os.environ["COMMAND"] = "restore"
                d.plan()
                d.activate(driver)
                self.assertEqual(current["current"]["sha"], base)
                self.assertTrue(current["paused"])
                os.environ.update(COMMAND="resume", EXPECTED=os.environ["GITHUB_SHA"])
                d.plan()
                self.assertTrue(current["pending"]["hold"])
                self.assertTrue(current["pending"]["full"])
