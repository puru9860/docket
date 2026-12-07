"""A6: bounded per-command timeouts for verify entries, fix checks and probes."""

from __future__ import annotations

import time
import unittest

from _gate_support import GitProjectCase
from docket_cli.errors import ConflictError, ValidationError
from docket_cli.evidence import capture_tree, inspect_repo
from docket_cli.gates import normalize_check_spec, normalize_verify_entry, run_fix_fail_before_gate, run_verify_commands


class TimeoutTests(GitProjectCase):
    def test_validation_bounds_and_defaults(self) -> None:
        self.assertEqual(normalize_verify_entry("make test", 1), {"cmd": "make test", "timeout_s": 120})
        self.assertEqual(
            normalize_verify_entry({"cmd": "x", "timeout_s": 30, "max_timeout_s": 90}, 1),
            {"cmd": "x", "timeout_s": 30, "max_timeout_s": 90},
        )
        _, spec = normalize_check_spec({"check_cmd": "x", "fail_signature": "S"}, "A1", "fix")
        self.assertEqual(spec, {"timeout_s": 60, "fail_signature": "S"})
        bad = [
            {"cmd": "x", "timeout_s": 0},
            {"cmd": "x", "timeout_s": 3601},
            {"cmd": "x", "timeout_s": "30"},
            {"cmd": "x", "timeout_s": True},
            {"cmd": "x", "timeout_s": 50, "max_timeout_s": 40},
            {"cmd": "x", "max_timeout_s": 100},
            {"cmd": "x", "timeout_s": None},
            {"cmd": "x", "max_timeout_s": None},
        ]
        for entry in bad:
            with self.subTest(entry), self.assertRaises(ValidationError) as ctx:
                normalize_verify_entry(entry, 1)
            self.assertEqual(ctx.exception.code, "INVALID_TIMEOUT")
        with self.assertRaises(ValidationError):
            normalize_check_spec({"check_cmd": "x", "fail_signature": "S", "max_timeout_s": 30}, "A1", "fix")
        with self.assertRaises(ValidationError):
            normalize_check_spec({"check_cmd": "x", "fail_signature": "S", "timeout_s": None}, "A1", "fix")
        _, spec = normalize_check_spec({"check_cmd": "x", "fail_signature": "S", "max_timeout_s": 90}, "A1", "fix")
        self.assertEqual(spec["max_timeout_s"], 90)
        with self.assertRaises(ValidationError) as ctx:
            normalize_verify_entry({"cmd": "x", "timeot_s": 5}, 1)
        self.assertEqual(ctx.exception.code, "INVALID_VERIFY_ENTRY")

    def test_verify_uses_each_entry_timeout(self) -> None:
        t0 = time.monotonic()
        res = run_verify_commands(
            [{"cmd": "sleep 5", "timeout_s": 1}, "true"], self.repo
        )
        self.assertLess(time.monotonic() - t0, 4)
        slow, fast = res["results"]
        self.assertTrue(slow["timed_out"])
        self.assertEqual((slow["timeout_s"], fast["timeout_s"]), (1, 120))
        self.assertFalse(fast["timed_out"])
        self.assertEqual(res["status"], "failed")

    def test_fix_gate_uses_spec_timeout(self) -> None:
        base = capture_tree(self.store, self.repo)["tree_sha"]
        t0 = time.monotonic()
        fg = run_fix_fail_before_gate(
            self.store, inspect_repo(self.repo), base, base,
            {"A1": {"cmd": "sleep 5", "timeout_s": 1, "fail_signature": "S"}},
        )
        self.assertLess(time.monotonic() - t0, 4)
        self.assertEqual(fg["checks"][0]["status"], "infra_error")
        self.assertTrue(fg["checks"][0]["baseline_timed_out"])

    def test_probe_timeout_signature_and_pinning(self) -> None:
        rid = self.frozen_run()
        self.write("app.py", "VALUE = 2\n")
        self.engine.submit_round("planner", rid, "M1", summary="s", capture_git=True, run_verify=True)

        res = self.engine.probe_milestone_baseline(rid, "M1", cmd="sleep 5", timeout=1)
        self.assertTrue(res["timed_out"])
        res = self.engine.probe_milestone_baseline(rid, "M1", cmd="echo other; exit 1", signature="WANTED")
        self.assertFalse(res["baseline_reproduced"])
        res = self.engine.probe_milestone_baseline(rid, "M1", cmd="echo WANTED; exit 1", signature="WANTED")
        self.assertTrue(res["baseline_reproduced"])
        with self.assertRaises(ValidationError):
            self.engine.probe_milestone_baseline(rid, "M1", cmd="true", timeout=0)

        finding = {"bucket": "in_scope_defect", "criterion_id": "A1", "title": "t", "observation": "o",
                   "scenario": "s", "impact": "i", "probe_cmd": "echo other; exit 1", "probe_signature": "WANTED"}
        with self.assertRaises(ValidationError) as ctx:
            self.engine.decide_round("reviewer", rid, "M1", verdict="changes_requested", summary="s",
                                     probe_note="p", findings=[finding])
        self.assertEqual(ctx.exception.code, "PROBE_PIN_REQUIRED")
        rev = self.milestone(rid)["revision"]
        with self.assertRaises(ConflictError):
            self.engine.decide_round("reviewer", rid, "M1", verdict="changes_requested", summary="s",
                                     probe_note="p", findings=[finding], expected_revision=rev - 1)
        with self.assertRaises(ValidationError) as ctx:
            self.engine.decide_round("reviewer", rid, "M1", verdict="changes_requested", summary="s", probe_note="p",
                                     findings=[{**finding, "probe_timeout_s": 0}], expected_revision=rev)
        self.assertEqual(ctx.exception.code, "INVALID_TIMEOUT")

        dec = self.engine.decide_round("reviewer", rid, "M1", verdict="changes_requested", summary="s",
                                       probe_note="p", findings=[finding], expected_revision=rev)
        self.assertEqual(dec["milestone_status"], "changes_requested")
        f = self.engine.get_snapshot(run_id=rid)["runs"][0]["milestones"][0]["rounds"][-1]["findings"][0]
        self.assertFalse(f["baseline_reproduced"])


if __name__ == "__main__":
    unittest.main()
