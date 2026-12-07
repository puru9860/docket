"""E1/E3/E5: plain status and evidence are concise; --json stays the engine result."""

from __future__ import annotations

import json
import shlex
import subprocess
import sys
import unittest

from _gate_support import SKILL_DIR, GitProjectCase, add_frozen, rows

DEFECT = {"bucket": "in_scope_defect", "criterion_id": "A1", "title": "first bug", "observation": "o",
          "scenario": "call twice", "impact": "data loss"}


class CliOutputTests(GitProjectCase):
    def cli(self, *args: str) -> str:
        out = subprocess.run([sys.executable, str(SKILL_DIR / "bin" / "docket"), "--project", str(self.repo), *args],
                             capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stderr)
        return out.stdout

    def _reviewed_run(self) -> str:
        rid = self.engine.create_run("planner", title="t", goal="g", repo_root=str(self.repo))["run_id"]
        add_frozen(self.engine, rid, "M1", verify=["seq 1 400"])
        self.write("app.py", "VALUE = 2\n")
        self.write("extra.py", "X = 1\n")
        sub = self.engine.submit_round("builder", rid, "M1", summary="s", capture_git=True, run_verify=True)
        self.engine.decide_round("reviewer", rid, "M1", verdict="changes_requested", summary="s", probe_note="p",
                                 findings=[DEFECT], expected_revision=sub["revision"])
        self.engine.add_milestone("planner", rid, code="M2", title="m2")
        self.engine.draft_contract("planner", rid, "M2", summary="s", criteria=[
            {"criterion_id": "A1", "kind": "feature", "description": "d", "boundary_check": "b"}], boundary_rows=rows(),
            questions=[{"prompt": "Use a lock for the cache refresh?", "options": ["yes", "no"]}])
        return rid

    def test_plain_status_is_concise_and_json_is_the_snapshot(self) -> None:
        rid = self._reviewed_run()
        snap = self.engine.get_snapshot()
        plain = self.cli("status")
        ms = snap["runs"][0]["milestones"][0]
        for expected in (
            f"run {rid} [2-role] active rev {snap['runs'][0]['revision']}",
            f"  M1 changes_requested rev {ms['revision']} | round 1, corrections {ms['correction_rounds']}/{ms['max_correction_rounds']}",
            f"evidence: docket evidence --project={self.repo} --run-id={rid} --milestone=M1",
            "  open Q1 (plan_decision, M2): Use a lock for the cache refresh?",
            f"  {snap['recent_operations'][0]['request_id']} contract.draft (planner)",
        ):
            self.assertIn(expected, plain)
        self.assertTrue(plain.rstrip().endswith(f"details: docket status --project={self.repo} --json"))
        self.assertIn(f"details: docket status --project={self.repo} --run-id={rid} --json", self.cli("status", "--run-id", rid))
        for raw in ("trigger_facts", "entry_point", "boundary_check", "seq 1 400"):
            self.assertNotIn(raw, plain)
        self.assertEqual(json.loads(self.cli("status", "--json")), snap)
        self.assertEqual(json.loads(self.cli("status", "--run-id", rid, "--json")), self.engine.get_snapshot(run_id=rid))

    def test_plain_evidence_keeps_handles_and_skips_passing_logs(self) -> None:
        rid = self._reviewed_run()
        ev = self.engine.get_round_evidence(rid, "M1")
        plain = self.cli("evidence", "--run-id", rid, "--milestone", "M1")
        for expected in (
            f"evidence_sha256: {ev['evidence_sha256']}",
            "verify: passed",
            "  - [passed] exit=0",
            "`seq 1 400`",
            "  - K1/F1 [open] in_scope_defect (A1): first bug",
            "scope (advisory): outside boundary paths: extra.py",
            f"full evidence: docket evidence --project={self.repo} --run-id={rid} --milestone=M1 --round=1 --json",
        ):
            self.assertIn(expected, plain)
        self.assertFalse([line for line in plain.splitlines() if line.strip().isdigit()])
        self.assertEqual(json.loads(self.cli("evidence", "--run-id", rid, "--milestone", "M1", "--json")), ev)

    def test_failed_verify_shows_comparator_summary_then_a_bounded_tail(self) -> None:
        rid = self.engine.create_run("planner", title="t", goal="g")["run_id"]
        self.engine.add_milestone("planner", rid, code="M1", title="m")
        no_paths = rows()
        no_paths[0]["paths"] = []
        self.engine.draft_contract("planner", rid, "M1", summary="s", boundary_rows=no_paths, criteria=[
            {"criterion_id": "A1", "kind": "feature", "description": "d", "boundary_check": "b"}])
        self.engine.freeze_contract("planner", rid, "M1", user_instruction="freeze")
        log = "\n".join(f"log line {i}" for i in range(100))
        self.engine.submit_round("builder", rid, "M1", summary="s", verify_status="failed", verify_log_text=log,
                                 fix_gate={"overall": "passed", "checks": [{"criterion_id": "A1", "reasons": "x"}, "legacy", 7]})
        legacy = self.cli("evidence", "--run-id", rid, "--milestone", "M1")
        self.assertIn("verify: failed\nverify log (last 20 of 100 lines):", legacy)
        self.assertIn("  log line 99", legacy)
        self.assertNotIn("log line 79", legacy)
        self.assertIn("scope (advisory): no boundary paths declared", legacy)
        self.assertIn("fix gate: passed\n  - A1 None baseline exit None, candidate exit None\n"
                      "  - unrecognized check: \"legacy\"\n  - unrecognized check: 7", legacy)

        results = [{"command": "pytest -q", "compare": "pytest", "passed": False, "exit_code": 1, "duration_ms": 12,
                    "reasons": ["new_failures"], "new_failures": ["tests/t.py::t_new"], "missing_tests": ["tests/t.py::t_gone"],
                    "new_collection_errors": [], "unmet_targets": []},
                   {"command": "make lint", "passed": True, "exit_code": 0, "duration_ms": 5}]
        digest = self.store.put_blob(json.dumps(results))
        with self.store.write_tx() as conn:
            conn.execute("UPDATE rounds SET verify_results_sha256 = ?", (digest,))
        plain = self.cli("evidence", "--run-id", rid, "--milestone", "M1")
        summary = plain.index("      new_failures: tests/t.py::t_new")
        self.assertLess(plain.index("  - [failed] exit=1 12ms `pytest -q`"), summary)
        self.assertLess(summary, plain.index("verify log (last 20 of 100 lines):"))
        self.assertIn("      missing_tests: tests/t.py::t_gone", plain)
        self.assertNotIn("new_collection_errors", plain)
        self.assertIn("  - [passed] exit=0 5ms `make lint`", plain)

    def test_pointers_run_from_anywhere_for_awkward_references(self) -> None:
        rid = self.engine.create_run("planner", title="t", goal="g")["run_id"]
        for code in ("M one's", "-M1"):
            add_frozen(self.engine, rid, code)
            self.engine.submit_round("builder", rid, code, summary="s")
            pointers = [line.split("evidence: ", 1)[1] for line in self.cli("status").splitlines() if f"rev " in line and "evidence: " in line]
            plain = self.cli("evidence", "--run-id", rid, f"--milestone={code}")
            pointers += [line.split(": ", 1)[1] for line in plain.splitlines() if line.startswith(("diff: ", "full evidence: "))]
            for cmd in pointers[-3:]:
                with self.subTest(code=code, cmd=cmd):
                    runnable = cmd.replace("docket ", f"{shlex.quote(sys.executable)} {shlex.quote(str(SKILL_DIR / 'bin' / 'docket'))} ", 1)
                    out = subprocess.run(runnable, shell=True, cwd=self._tmp.name, capture_output=True, text=True)
                    self.assertEqual(out.returncode, 0, out.stderr)
                    self.assertTrue(f"{rid}:{code}" in out.stdout or f"round 1 of {code}:" in out.stdout, out.stdout)

    def test_multiline_titles_and_codes_stay_on_one_row(self) -> None:
        rid = self.engine.create_run("planner", title="first line\nsecond line", goal="g")["run_id"]
        add_frozen(self.engine, rid, "M\n2")
        plain = self.cli("status")
        self.assertIn(f"run {rid} [2-role] active rev 1 | integration: none | first line ...", plain)
        self.assertIn('  "M\\n2" building', plain)
        self.assertNotIn("second line", plain)

    def test_other_commands_keep_their_plain_output(self) -> None:
        rid = self.engine.create_run("planner", title="t", goal="g")["run_id"]
        out = self.cli("milestone", "add", "--run-id", rid, "--code", "M9", "--title", "m")
        self.assertIn("code: M9\n", out)
        self.assertIn("status: planning\n", out)


if __name__ == "__main__":
    unittest.main()
