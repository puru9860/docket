"""A9: the baseline verify result is computed once per frozen contract and results persist per round."""

from __future__ import annotations

import json
import unittest

from _gate_support import GitProjectCase, report, rows
from docket_cli.errors import ValidationError

F = "tests/test_a.py"


class BaselineVerifyTests(GitProjectCase):
    def setUp(self) -> None:
        super().setUp()
        self.write("results.jsonl", report((f"{F}::t_old", "failed"), (f"{F}::t_ok", "passed")))
        self.write("exit_code.txt", "1")
        self.git("add", "results.jsonl", "exit_code.txt")
        self.git("commit", "-qm", "baseline")
        self.entry = {"cmd": self.pytest_cmd(), "compare": "pytest"}
        self.rid = self.frozen_run(verify=[self.entry, "true"])

    def _baseline_runs(self) -> int:
        return sum(1 for cwd, _ in self.call_log() if "/docket-vbase-" in cwd)

    def _submit(self) -> dict:
        return self.engine.submit_round("planner", self.rid, "M1", summary="s", capture_git=True, run_verify=True)

    def _ref(self) -> dict:
        with self.store.read_tx() as conn:
            row = conn.execute("SELECT baseline_verify_json FROM milestones WHERE run_id = ?", (self.rid,)).fetchone()
        return json.loads(row[0])

    def test_reused_after_failure_and_across_rounds(self) -> None:
        self.write("results.jsonl", report((f"{F}::t_old", "failed"), (f"{F}::t_new", "failed")))
        with self.assertRaises(ValidationError):
            self._submit()
        self.assertEqual(self._baseline_runs(), 1)

        self.write("results.jsonl", report((f"{F}::t_old", "failed"), (f"{F}::t_ok", "passed")))
        self._submit()
        self.assertEqual(self._baseline_runs(), 1)
        ref = self._ref()
        self.assertEqual(ref["contract_id"], self.milestone(self.rid)["frozen_contract_id"])

        ms = self.milestone(self.rid)
        self.engine.decide_round(
            "reviewer", self.rid, "M1", verdict="changes_requested", summary="again", probe_note="p",
            expected_revision=ms["revision"],
            findings=[{"bucket": "in_scope_defect", "scenario": "fixture scenario", "impact": "fixture impact", "criterion_id": "A1", "title": "t", "observation": "o"}],
        )
        self._submit()
        self.assertEqual(self._baseline_runs(), 1)

    def test_amend_and_corrupt_blob_recompute(self) -> None:
        self._submit()
        first = self._ref()
        blob = self.store._blob_path(first["blob_sha256"])
        blob.chmod(0o600)
        blob.write_text("not json", encoding="utf-8")
        ms = self.milestone(self.rid)
        self.engine.decide_round(
            "reviewer", self.rid, "M1", verdict="changes_requested", summary="again", probe_note="p",
            expected_revision=ms["revision"],
            findings=[{"bucket": "in_scope_defect", "scenario": "fixture scenario", "impact": "fixture impact", "criterion_id": "A1", "title": "t", "observation": "o"}],
        )
        self._submit()
        self.assertEqual(self._baseline_runs(), 2)
        second = self._ref()
        self.assertNotEqual(second["blob_sha256"], first["blob_sha256"])

        ms = self.milestone(self.rid)
        self.engine.decide_round(
            "reviewer", self.rid, "M1", verdict="changes_requested", summary="again", probe_note="p",
            expected_revision=ms["revision"],
            findings=[{"carries": "K1", "bucket": "in_scope_defect", "scenario": "fixture scenario", "impact": "fixture impact", "criterion_id": "A1", "title": "t", "observation": "o"}],
        )
        self.engine.amend_contract(
            "planner", self.rid, "M1", summary="s2", reason="r", user_instruction="ok", boundary_rows=rows(),
            criteria=[{"criterion_id": "A1", "kind": "feature", "description": "d", "boundary_check": "b"}],
            verify_cmds=[self.entry],
            expects_edits=False,
        )
        self._submit()
        self.assertEqual(self._baseline_runs(), 3)
        self.assertEqual(self._ref()["contract_id"], self.milestone(self.rid)["frozen_contract_id"])

    def test_malformed_reference_or_record_recomputes(self) -> None:
        def drop_record_field(ref: dict, field: str, replacement: object = None) -> str:
            data = json.loads(self.store.get_blob_text(ref["blob_sha256"]))
            data["entries"][0].pop(field)
            if replacement is not None:
                data["entries"][0][field] = replacement
            return json.dumps({**ref, "blob_sha256": self.store.put_blob(json.dumps(data))})

        def old_format(ref: dict) -> str:
            data = json.loads(self.store.get_blob_text(ref["blob_sha256"]))
            data["format"] = 1
            return json.dumps({**ref, "blob_sha256": self.store.put_blob(json.dumps(data))})

        def set_outcome(ref: dict, outcome: object) -> str:
            data = json.loads(self.store.get_blob_text(ref["blob_sha256"]))
            tests = data["entries"][0]["parsed"]["tests"]
            tests[next(iter(tests))] = [outcome]
            return json.dumps({**ref, "blob_sha256": self.store.put_blob(json.dumps(data))})

        def nested_missing_tests(ref: dict) -> str:
            data = json.loads(self.store.get_blob_text(ref["blob_sha256"]))
            del data["entries"][0]["parsed"]["tests"]
            return json.dumps({**ref, "blob_sha256": self.store.put_blob(json.dumps(data))})

        for label, corrupt in (
            ("nested record missing tests", nested_missing_tests),
            ("reference not json", lambda ref: "{not json"),
            ("reference without digest", lambda ref: json.dumps({k: v for k, v in ref.items() if k != "blob_sha256"})),
            ("record without parsed field", lambda ref: drop_record_field(ref, "parsed")),
            ("record with a boolean exit code", lambda ref: drop_record_field(ref, "exit_code", True)),
            ("record with an unknown outcome", lambda ref: set_outcome(ref, "invalid-outcome")),
            ("record with an unhashable outcome", lambda ref: set_outcome(ref, {"x": 1})),
            ("record in the JUnit-era format", old_format),
        ):
            with self.subTest(label):
                self.rid = self.frozen_run(verify=[self.entry, "true"])
                self._submit()
                before = self._baseline_runs()
                with self.store.write_tx() as conn:
                    conn.execute(
                        "UPDATE milestones SET baseline_verify_json = ? WHERE run_id = ?", (corrupt(self._ref()), self.rid)
                    )
                ms = self.milestone(self.rid)
                self.engine.decide_round(
                    "reviewer", self.rid, "M1", verdict="changes_requested", summary="again", probe_note="p",
                    expected_revision=ms["revision"],
                    findings=[{"bucket": "in_scope_defect", "scenario": "fixture scenario", "impact": "fixture impact", "criterion_id": "A1", "title": "t", "observation": "o"}],
                )
                self._submit()
                self.assertEqual(self._baseline_runs(), before + 1)
                self.assertIn("blob_sha256", self._ref())

    def test_exports_live_outside_the_project(self) -> None:
        self._submit()
        cwds = [cwd for cwd, _ in self.call_log()]
        self.assertTrue(any("/docket-vbase-" in c for c in cwds) and any("/docket-verify-" in c for c in cwds))
        for cwd in cwds:
            self.assertFalse(cwd.startswith(str(self.repo)), cwd)

    def test_results_read_back_and_legacy_rounds(self) -> None:
        sub = self._submit()
        ev = self.engine.get_round_evidence(self.rid, "M1")
        self.assertEqual([r["command"] for r in ev["verify_results"]], [self.entry["cmd"], "true"])
        rnd = self.milestone(self.rid)["rounds"][-1]
        self.assertEqual(rnd["verify_results"], ev["verify_results"])
        self.assertTrue(rnd["verify_results_sha256"])
        self.assertEqual(rnd["evidence_sha256"], sub["evidence_sha256"])

        with self.store.write_tx() as conn:
            conn.execute("UPDATE rounds SET verify_results_sha256 = NULL")
        self.assertIsNone(self.engine.get_round_evidence(self.rid, "M1")["verify_results"])
        self.assertIsNone(self.milestone(self.rid)["rounds"][-1]["verify_results"])


if __name__ == "__main__":
    unittest.main()
