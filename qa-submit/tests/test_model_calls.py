"""Offline request accounting for qa-submit. No model or server needed."""
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from generate_report import describe_calls
from validate_qa import call_plan, check_calls
sys.path.pop(0)


class TestModelCalls(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.log = Path(temp.name) / "calls.log"
        self.log.touch()
        self.args = SimpleNamespace(call_log=self.log, call_plan=self.log.with_suffix(".json"),
                                    mock_url="http://127.0.0.1:8000")
        self.shared = dict(items=["layout", "color"], baseline=1, expected=1)
        self.models = {"layout", "color"}

    def plan(self, groups):
        self.args.call_plan.write_text(json.dumps(groups))
        return call_plan(self.args, self.models)

    def test_shared_call_report_tracks_only_successful_versions(self):
        groups = self.plan({"deck": self.shared})
        self.log.write_text("deck\n")
        check_calls(self.log, groups)
        log = dict(model="mock", model_calls=groups, records=1,
                   checked={"layout@v1/success/True": 1, "color@v2/skipped/None": 1})
        self.assertEqual(describe_calls([log], []), {"layout@v1"})
        groups["deck"]["actual"] = 2
        with self.assertRaises(ValueError):
            describe_calls([log], [])

    def test_zero_requests_do_not_prove_model_execution(self):
        groups = self.plan({"deck": dict(self.shared, expected=0)})
        check_calls(self.log, groups)
        log = dict(model="mock", model_calls=groups, records=1, checked={"color@v2/success/True": 1})
        self.assertEqual(describe_calls([log], []), set())
        self.assertEqual(describe_calls([{}], []), set())

    def test_unknown_missing_duplicate_and_wrong_distribution(self):
        groups = self.plan({"deck": self.shared, "other": dict(items=["color"], expected=1)})
        for content in ("unknown\ndeck\n", "deck\n", "deck\ndeck\nother\n", "deck\ndeck\n"):
            with self.subTest(content=content), self.assertRaises(ValueError):
                self.log.write_text(content)
                check_calls(self.log, groups)

    def test_invalid_plan(self):
        for entry in (dict(self.shared, expected=2), dict(self.shared, expected=True),
                      dict(self.shared, expected=-1), dict(self.shared, items=["layout"]),
                      dict(self.shared, items=["other"]), dict(self.shared, items=["color", "color"]),
                      dict(self.shared, extra=True)):
            with self.subTest(entry=entry), self.assertRaises(ValueError):
                self.plan({"deck": entry})
        for groups in ({}, {"bad id": self.shared}):
            with self.assertRaises(ValueError):
                self.plan(groups)

    def test_requires_local_mock_and_fresh_log(self):
        self.log.write_text("stale\n")
        with self.assertRaises(ValueError):
            self.plan({"deck": self.shared})
        self.args.mock_url = None
        with self.assertRaises(ValueError):
            self.plan({"deck": self.shared})
        self.args.call_log = self.args.call_plan = None
        self.assertEqual(call_plan(self.args, set()), {})
