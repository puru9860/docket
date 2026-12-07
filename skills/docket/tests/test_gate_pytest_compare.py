"""A7: compare=pytest verify entries are judged against the baseline by pytest node ID."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from _gate_support import GitProjectCase, report
from docket_cli.errors import ValidationError
from docket_cli.gates import (
    baseline_state,
    compare_pytest,
    compute_baseline_verify,
    normalize_verify_entry,
    parse_pytest_report,
    run_verify_commands,
)

F = "tests/test_a.py"


def parsed(*cases: tuple[str, str]) -> dict:
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "r.jsonl"
        path.write_text(report(*cases), encoding="utf-8")
        out, problem = parse_pytest_report(path)
    assert out is not None and problem is None
    return out


def base(p: dict | None) -> dict:
    return {"parsed": p, "timed_out": False}


class CompareTests(unittest.TestCase):
    def test_aborted_or_skip_only_baseline_is_incomplete(self) -> None:
        ok = parsed((f"{F}::t", "passed"))
        self.assertEqual(baseline_state({"parsed": ok, "timed_out": False, "exit_code": 1}), "complete")
        self.assertEqual(baseline_state({"parsed": ok, "timed_out": False, "exit_code": 2}), "incomplete")
        skip_only = parsed((f"{F}::t", "skipped"))
        self.assertEqual(baseline_state({"parsed": skip_only, "timed_out": False, "exit_code": 0}), "incomplete")
        cand = parsed((f"{F}::t", "passed"), (f"{F}::u", "failed"))
        out = compare_pytest({"parsed": skip_only, "timed_out": False, "exit_code": 2}, cand, exit_code=1, timed_out=False, targets=[])
        self.assertIn("strict_mode_failure", out["reasons"])

    def test_comparison_matrix(self) -> None:
        b = parsed((f"{F}::t_old", "failed"), (f"{F}::t_ok", "passed"), (f"{F}::t_gone", "passed"), (f"{F}::t_td", "failed"))
        cand = parsed(
            (f"{F}::t_old", "failed"), (f"{F}::t_ok", "passed"), (f"{F}::t_new", "failed"),
            (f"{F}::t_td", "failed+error"), (f"{F}::t_skip", "skipped"), (F, "collection"),
        )
        out = compare_pytest(base(b), cand, exit_code=1, timed_out=False,
                             targets=[f"{F}::t_ok", f"{F}::t_skip", f"{F}::t_absent"])
        self.assertEqual(out["baseline_state"], "complete")
        self.assertEqual(out["new_failures"], [f"{F}::t_new", f"{F}::t_td"])
        self.assertEqual(out["preexisting_failures"], [f"{F}::t_old"])
        self.assertEqual(out["missing_tests"], [f"{F}::t_gone"])
        self.assertEqual(out["new_collection_errors"], [f"collection:{F}"])
        self.assertEqual(out["unmet_targets"], [f"{F}::t_skip", f"{F}::t_absent"])
        self.assertEqual(set(out["reasons"]), {"new_failures", "new_collection_errors", "unmet_targets"})

        only_old = parsed((f"{F}::t_old", "failed"), (f"{F}::t_ok", "passed"))
        clean = compare_pytest(base(b), only_old, exit_code=1, timed_out=False, targets=[f"{F}::t_ok"])
        self.assertEqual(clean["reasons"], [])
        self.assertEqual(clean["missing_tests"], [f"{F}::t_gone", f"{F}::t_td"])

    def test_missing_results_timeout_problems_and_empty_runs(self) -> None:
        b = parsed((f"{F}::t", "passed"))
        self.assertEqual(compare_pytest(base(b), None, exit_code=0, timed_out=False, targets=[])["reasons"], ["missing_results"])
        self.assertEqual(
            compare_pytest(base(b), None, exit_code=0, timed_out=False, targets=[], problem="early_stop_configured")["reasons"],
            ["early_stop_configured"],
        )
        self.assertIn("timeout", compare_pytest(base(b), b, exit_code=124, timed_out=True, targets=[])["reasons"])
        self.assertIn("no_tests", compare_pytest(base(b), parsed(), exit_code=5, timed_out=False, targets=[])["reasons"])
        self.assertIn("pytest_exit_4", compare_pytest(base(b), b, exit_code=4, timed_out=False, targets=[])["reasons"])
        self.assertIn("pytest_exit_5", compare_pytest(base(b), b, exit_code=5, timed_out=False, targets=[])["reasons"])

    def test_strict_mode_without_usable_baseline(self) -> None:
        good = parsed((f"{F}::t", "passed"))
        bad = parsed((f"{F}::t", "passed"), (f"{F}::u", "failed"))
        for label, b in (("unavailable", None), ("incomplete", base(parsed())), ("timed out", {"parsed": good, "timed_out": True})):
            with self.subTest(label):
                self.assertEqual(compare_pytest(b, good, exit_code=0, timed_out=False, targets=[])["reasons"], [])
                self.assertIn("strict_mode_failure", compare_pytest(b, bad, exit_code=1, timed_out=False, targets=[])["reasons"])
                self.assertIn("strict_mode_failure", compare_pytest(b, good, exit_code=2, timed_out=False, targets=[])["reasons"])
                self.assertIn("no_passing_tests", compare_pytest(b, parsed(), exit_code=0, timed_out=False, targets=[])["reasons"])

    def test_early_stop_flags_rejected(self) -> None:
        for cmd in ("pytest -x", "pytest --exitfirst", "pytest --maxfail=2", "pytest -xvs", "pytest -xra", "pytest -xx", "pytest -vx"):
            with self.subTest(cmd), self.assertRaises(ValidationError) as ctx:
                normalize_verify_entry({"cmd": cmd, "compare": "pytest"}, 1)
            self.assertEqual(ctx.exception.code, "PYTEST_FLAG_UNSUPPORTED")
        for ok in ("pytest -rx -k x", "pytest -rxs", "pytest -kx", "pytest -q # stop early with -x",
                   "pytest --junit-prefix=ci", "pytest --junitxml=r.xml"):
            self.assertEqual(normalize_verify_entry({"cmd": ok, "compare": "pytest"}, 1)["compare"], "pytest")
        self.assertEqual(normalize_verify_entry("pytest -x", 1), {"cmd": "pytest -x", "timeout_s": 120})


class PytestVerifyFlowTests(GitProjectCase):
    def _entry(self, **extra: object) -> dict:
        return {"cmd": self.pytest_cmd(), "compare": "pytest", **extra}

    def _with_tempdir(self, path: Path) -> None:
        path.mkdir(parents=True, exist_ok=True)
        old = tempfile.tempdir
        tempfile.tempdir = str(path)
        self.addCleanup(setattr, tempfile, "tempdir", old)

    def test_report_dir_with_spaces(self) -> None:
        self._with_tempdir(Path(self._tmp.name) / "temp with spaces")
        self.write("results.jsonl", report((f"{F}::t", "passed")))
        res = run_verify_commands([self._entry()], self.repo)
        self.assertEqual(res["results"][0]["reasons"], [])

    def test_repo_local_tmpdir_still_exports_outside(self) -> None:
        self._with_tempdir(self.repo / "scratch")
        self.write(".gitignore", "scratch/\n")
        self.git("add", ".gitignore")
        self.git("commit", "-qm", "ignore scratch")
        rid = self.frozen_run(verify=[self._entry(), "true"])
        self.write("results.jsonl", report((f"{F}::t", "passed")))
        self.engine.submit_round("planner", rid, "M1", summary="s", capture_git=True, run_verify=True)
        for cwd, _ in self.call_log():
            self.assertFalse(cwd.startswith(str(self.repo)), cwd)

    def test_no_stale_results(self) -> None:
        self.write("results.jsonl", report((f"{F}::t", "passed")))
        res = run_verify_commands([self._entry()], self.repo)
        self.assertEqual(res["results"][0]["baseline_state"], "unavailable")
        self.assertEqual(res["status"], "passed")
        (self.repo / "results.jsonl").unlink()
        again = run_verify_commands([self._entry()], self.repo)
        self.assertEqual(again["results"][0]["reasons"], ["missing_results"])

    def test_submit_compares_against_baseline(self) -> None:
        self.write("results.jsonl", report((f"{F}::t_old", "failed"), (f"{F}::t_ok", "passed")))
        self.write("exit_code.txt", "1")
        self.git("add", "results.jsonl", "exit_code.txt")
        self.git("commit", "-qm", "baseline with a pre-existing failure")
        rid = self.frozen_run(verify=[self._entry(targets=[f"{F}::t_ok"])])

        self.write("results.jsonl", report((f"{F}::t_old", "failed"), (f"{F}::t_ok", "passed"), (f"{F}::t_new", "failed")))
        with self.assertRaises(ValidationError) as ctx:
            self.engine.submit_round("planner", rid, "M1", summary="s", capture_git=True, run_verify=True)
        self.assertEqual(ctx.exception.code, "VERIFY_GATE_FAILED")
        self.assertEqual(ctx.exception.details["results"][0]["new_failures"], [f"{F}::t_new"])

        self.write("results.jsonl", report((f"{F}::t_old", "failed"), (f"{F}::t_ok", "passed")))
        sub = self.engine.submit_round("planner", rid, "M1", summary="s", capture_git=True, run_verify=True)
        ev = self.engine.get_round_evidence(rid, "M1")
        self.assertEqual(ev["verify_status"], "passed")
        self.assertTrue(ev["verify_log"].startswith("## Comparator summary"))
        self.assertEqual(ev["verify_results"][0]["preexisting_failures"], [f"{F}::t_old"])
        self.assertEqual(sub["round_number"], 1)

    def test_plain_entries_keep_exit_zero_semantics(self) -> None:
        res = run_verify_commands(["true", "exit 3"], self.repo)
        self.assertEqual([r["passed"] for r in res["results"]], [True, False])
        self.assertEqual(compute_baseline_verify([{"cmd": "true", "timeout_s": 5}], self.repo), [None])


if __name__ == "__main__":
    unittest.main()
