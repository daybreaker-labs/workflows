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
        self.old = {"sha": "a"}
        self.new = {"sha": "b"}
        self.data = {"current": self.old, "pending": self.new, "run": "1", "qualified": "b", "held": False}
        self.driver = Mock()
        self.saved = []
        for obj in [patch.dict(os.environ, TARGET="b", GITHUB_RUN_ID="1", COMMAND="deliver"),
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
        with patch.object(d, "access", return_value={}), patch.object(d, "request", return_value=(401, b"")) as req:
            d.staging_contract("https://example.test", "https://example.test", False)
            req.assert_called_once()
