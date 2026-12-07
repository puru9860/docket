"""A3/A8: the fix gate counts only the intended failure on the baseline."""

from __future__ import annotations

from pathlib import Path
import sys
import textwrap
import unittest

from _gate_support import GitProjectCase
from docket_cli.errors import ValidationError
from docket_cli.evidence import capture_tree, inspect_repo
from docket_cli.gates import normalize_check_spec, run_fix_fail_before_gate

# Emits one plugin record per whitespace-separated name in tests/test_*.py of its checkout.
# Names starting with t_fix fail unless app.py says FIXED; t_reg fails when app.py says BROKEN;
# the token collect_error makes the file a collection error. Logs cwd and the test files it saw.
FILE_PYTEST = textwrap.dedent(
    """
    import glob, json, os, sys
    app = open("app.py").read()
    files = sorted(glob.glob("tests/test_*.py"))
    with open(sys.argv[1], "a") as fh:
        fh.write(os.getcwd() + "\\t" + ",".join(files) + "\\n")
    recs, bad = [{"kind": "session", "maxfail": 0}], False
    for f in files:
        names = open(f).read().split()
        if "collect_error" in names:
            recs.append({"kind": "collect", "nodeid": f})
            bad = True
            continue
        for n in names:
            fail = (n.startswith("t_fix") and "FIXED" not in app) or (n == "t_reg" and "BROKEN" in app)
            bad = bad or fail
            recs.append({"kind": "test", "nodeid": f + "::" + n, "when": "call", "outcome": "failed" if fail else "passed"})
    recs.append({"kind": "finish", "exitstatus": 1 if bad else 0})
    with open(os.environ["DOCKET_PYTEST_REPORT"], "a") as out:
        out.write("".join(json.dumps(r) + "\\n" for r in recs))
    print("SIGOUT")
    sys.exit(1 if bad else 0)
    """
)


class FixSignatureTests(GitProjectCase):
    def setUp(self) -> None:
        super().setUp()
        self.file_pytest = Path(self._tmp.name) / "file_pytest.py"
        self.file_pytest.write_text(FILE_PYTEST, encoding="utf-8")
        self.write("tests/test_base.py", "t_reg t_other\n")
        self.git("add", "tests/test_base.py")
        self.git("commit", "-qm", "base tests")
        self.baseline = capture_tree(self.store, self.repo)["tree_sha"]
        self.info = inspect_repo(self.repo)

    def _cmd(self) -> str:
        return f"{sys.executable} {self.file_pytest} {self.calls}"

    def _gate(self, checks: dict) -> dict:
        cand = capture_tree(self.store, self.repo)["tree_sha"]
        return run_fix_fail_before_gate(self.store, self.info, self.baseline, cand, checks)

    def _pytest_check(self, *targets: str, **extra: object) -> dict:
        return {"cmd": self._cmd(), "timeout_s": 60, "compare": "pytest", "targets": list(targets), **extra}

    def test_signature_mode(self) -> None:
        self.write("app.py", "FIXED\n")
        check = "grep -q FIXED app.py || { echo %s; exit 1; }"
        fg = self._gate({
            "A1": {"cmd": check % "WANTED_SIG", "timeout_s": 60, "fail_signature": "WANTED_SIG"},
            "A2": {"cmd": check % "unrelated", "timeout_s": 60, "fail_signature": "WANTED_SIG"},
            "A3": {"cmd": "python3 -c 'import missing_mod_zz'", "timeout_s": 60, "fail_signature": "WANTED_SIG"},
        })
        self.assertEqual([c["status"] for c in fg["checks"]], ["passed", "baseline_unexpected_failure", "not_applicable"])
        self.assertEqual(fg["overall"], "failed")

    def test_pytest_targets_with_overlay(self) -> None:
        self.write("app.py", "FIXED\n")
        self.write("tests/test_fix.py", "t_fix_one\n")
        self.write("tests/test_two.py", "t_fix_two\n")
        fg = self._gate({
            "A1": self._pytest_check("tests/test_fix.py::t_fix_one"),
            "A2": self._pytest_check("tests/test_two.py::t_fix_two"),
        })
        self.assertEqual([c["status"] for c in fg["checks"]], ["passed", "passed"])
        seen = [files for cwd, files in self.call_log() if "/docket-fixbase-" in cwd]
        self.assertEqual(seen, ["tests/test_base.py,tests/test_fix.py", "tests/test_base.py,tests/test_two.py"])

    def test_pytest_target_classifications(self) -> None:
        self.write("app.py", "FIXED BROKEN\n")
        self.write("tests/test_fix.py", "t_fix_one\n")
        self.write("tests/test_bad.py", "collect_error\n")
        fg = self._gate({
            "A1": self._pytest_check("tests/test_base.py::t_other"),
            "A2": self._pytest_check("tests/test_fix.py::t_fix_one"),
            "A3": self._pytest_check("tests/test_fix.py::t_fix_absent"),
            "A4": self._pytest_check("tests/test_bad.py::t_x"),
            "A5": self._pytest_check("tests/test_fix.py::t_fix_one", fail_signature="NOPE"),
        })
        status = {c["criterion_id"]: c["status"] for c in fg["checks"]}
        self.assertEqual(status, {
            "A1": "failed_baseline_passed",
            "A2": "failed_candidate",
            "A3": "baseline_target_missing",
            "A4": "not_applicable",
            "A5": "baseline_unexpected_failure",
        })

    def test_new_collection_error_fails_and_keeps_reason(self) -> None:
        self.write("app.py", "FIXED\n")
        self.write("tests/test_fix.py", "t_fix_one\n")
        self.write("tests/test_new.py", "collect_error\n")
        fg = self._gate({"A1": self._pytest_check("tests/test_fix.py::t_fix_one")})
        self.assertEqual(fg["checks"][0]["status"], "failed_candidate")
        self.assertIn("new_collection_errors", fg["checks"][0]["reasons"])

    def test_overlay_uses_untouched_candidate_files(self) -> None:
        self.write("app.py", "FIXED\n")
        self.write("tests/test_two.py", "t_fix_two\n")
        rewrite = f"{self._cmd()}; printf 't_other\\n' > tests/test_two.py"
        fg = self._gate({
            "A1": {**self._pytest_check("tests/test_base.py::t_reg"), "cmd": rewrite},
            "A2": self._pytest_check("tests/test_two.py::t_fix_two"),
        })
        self.assertEqual(fg["checks"][1]["status"], "passed")

    def test_pytest_mode_needs_targets(self) -> None:
        with self.assertRaises(ValidationError) as ctx:
            normalize_check_spec({"check_cmd": "pytest", "compare": "pytest", "fail_signature": "S"}, "A1", "fix")
        self.assertEqual(ctx.exception.code, "INTENDED_FAILURE_REQUIRED")
        fg = self._gate({"A1": {"cmd": self._cmd(), "timeout_s": 60, "compare": "pytest", "fail_signature": "SIGOUT"}})
        self.assertEqual(fg["checks"][0]["status"], "baseline_target_missing")

    def test_target_path_validation(self) -> None:
        for target in ("../x.py::t", "/abs/x.py::t", "tests/x::t"):
            with self.subTest(target), self.assertRaises(ValidationError) as ctx:
                normalize_check_spec({"check_cmd": "pytest", "compare": "pytest", "targets": [target]}, "A1", "fix")
            self.assertEqual(ctx.exception.code, "INVALID_CHECK_SPEC")
        (self.repo / "tests" / "link.py").symlink_to(self.repo / "app.py")
        self.write("app.py", "FIXED\n")
        with self.assertRaises(ValidationError) as ctx:
            self._gate({"A1": self._pytest_check("tests/link.py::t_fix")})
        self.assertEqual(ctx.exception.code, "INVALID_TARGET_PATH")

    def test_submit_end_to_end(self) -> None:
        rid = self.frozen_run(criteria=[{
            "criterion_id": "A1", "kind": "fix", "description": "d", "boundary_check": "b",
            "check_cmd": self._cmd(), "compare": "pytest", "targets": ["tests/test_fix.py::t_fix_one"],
        }])
        self.write("app.py", "FIXED\n")
        self.write("tests/test_fix.py", "t_fix_one\n")
        self.engine.submit_round("planner", rid, "M1", summary="s", capture_git=True, run_verify=True)
        gate = self.engine.get_round_evidence(rid, "M1")["fix_gate"]
        self.assertEqual(gate["overall"], "passed")
        self.assertEqual(gate["checks"][0]["spec"]["targets"], ["tests/test_fix.py::t_fix_one"])
        ms = self.milestone(rid)
        dec = self.engine.decide_round("reviewer", rid, "M1", verdict="approve", summary="ok", probe_note="p",
                                       expected_revision=ms["revision"])
        self.assertEqual(dec["milestone_status"], "approved")


if __name__ == "__main__":
    unittest.main()
