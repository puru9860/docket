"""Phase 3 tests: compact/delta prompts, role isolation, catalog, and V2 feedback/profiles."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

SKILL_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = SKILL_DIR.parents[1]
BIN_DOCKET = SKILL_DIR / "bin" / "docket"
if str(SKILL_DIR) not in sys.path:
    sys.path.insert(0, str(SKILL_DIR))

from docket_cli.catalog import (
    detect_environment,
    load_catalog,
    remove_entry,
    render_catalog_summary,
    set_harness,
    set_model,
)
from docket_cli.engine import DocketEngine
from docket_cli.feedback import (
    adopt_profile,
    append_feedback,
    load_feedback,
    load_role_profile,
    model_scorecards,
    profile_path,
    review_profile_candidates,
)
from docket_cli.prompts import (
    get_help_text,
    render_builder_prompt,
    render_critique_prompt,
    render_reviewer_prompt,
)
from docket_cli.storage import DocketStore


def _clear_rows() -> list[dict]:
    return [
        {
            "entry_point": "engine.submit",
            "state_read": "milestones",
            "write_side_effect": "insert round",
            "overlapping_actor": "reviewer",
            "distinguishing_check": "BEGIN IMMEDIATE",
            "paths": ["skills/docket/docket_cli/engine.py"],
            "trigger_facts": {
                "shared_durable_state": {"answer": "no", "citation": "single sqlite tx"},
                "retry_across_commit_and_io": {"answer": "no", "citation": "blobs before tx"},
                "unproven_native_integration": {"answer": "no", "citation": "unit test"},
                "unclear_boundaries": {"answer": "no", "citation": "fixed schema"},
            },
        }
    ]


class Phase3QualityTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.project = self.root / "proj"
        self.project.mkdir()
        self.cfg_dir = self.root / "cfg"
        self.st_dir = self.root / "state"
        self.store = DocketStore(self.project)
        self.store.init_db()
        self.engine = DocketEngine(self.store, feedback_state_dir=self.st_dir)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_prompts_size_delta_amendment_and_strict_role_isolation(self) -> None:
        # Legacy V1 unsectioned profile for sol -> must NEVER leak into reviewer prompt!
        sol_profile = profile_path("gpt-6.2-sol", config_dir=self.cfg_dir)
        sol_profile.parent.mkdir(parents=True, exist_ok=True)
        sol_profile.write_text(
            "---\nprofile: model-gpt-6.2-sol\n---\n\n# gpt-6.2-sol\n\n"
            "- LEGACY_BUILDER_RULE: Keep edits inside scope before editing.\n",
            encoding="utf-8",
        )
        # Role-scoped profile for opus
        adopt_profile(
            "claude-opus-5-5",
            "builder",
            ["[tag:scope] List every modified file in summary."],
            config_dir=self.cfg_dir,
        )
        adopt_profile(
            "claude-opus-5-5",
            "reviewer",
            ["[tag:probe] Probe persisted read-back explicitly."],
            config_dir=self.cfg_dir,
        )

        self.engine.add_limitation(
            "planner",
            statement="Transient busy retry is acceptable once",
            paths=["skills/docket/docket_cli/engine.py"],
            failure_signature="transient busy",
            rationale="Handled by retry loop",
            user_instruction="Accept L1",
        )
        run = self.engine.create_run(
            "planner",
            title="Prompts",
            goal="Verify compact prompts",
            planner_harness="claude",
            planner_model="claude-opus-5-5",
            reviewer_harness="codex",
            reviewer_model="gpt-6.2-sol",
        )
        rid = run["run_id"]
        self.engine.add_milestone("planner", rid, code="M01", title="Compact prompts")
        self.engine.draft_contract(
            "planner",
            rid,
            "M01",
            summary="Build compact prompt engine",
            criteria=[
                {
                    "criterion_id": "A1",
                    "kind": "feature",
                    "description": "Builder prompt stays <= 4 KB",
                    "boundary_check": "len(utf8) <= 4096",
                }
            ],
            boundary_rows=_clear_rows(),
            verify_cmds=["tests/test.sh"],
        )
        self.engine.freeze_contract("planner", rid, "M01", user_instruction="Freeze M01")

        # Initial builder prompt <= 4096 bytes, includes L1 and builder bullet ONLY
        p_init = render_builder_prompt(
            self.engine, rid, "M01", config_dir=self.cfg_dir, state_dir=self.st_dir
        )
        self.assertLessEqual(len(p_init.encode("utf-8")), 4096)
        self.assertIn("L1", p_init)
        self.assertIn("List every modified file in summary", p_init)
        self.assertNotIn("Probe persisted read-back", p_init)

        # Post-freeze amendment banner surfaces in both builder and reviewer prompts
        self.engine.amend_contract(
            "planner",
            rid,
            "M01",
            summary="Amended contract",
            criteria=[
                {
                    "criterion_id": "A1",
                    "kind": "feature",
                    "description": "Builder prompt stays <= 4 KB",
                    "boundary_check": "len(utf8) <= 4096",
                }
            ],
            boundary_rows=_clear_rows(),
            reason="Clarified verify command",
            user_instruction="User approved amendment",
        )
        self.engine.submit_round(
            "planner",
            rid,
            "M01",
            summary="Attempt 1",
            changed_paths=["skills/docket/docket_cli/engine.py"],
        )

        # Reviewer prompt for gpt-6.2-sol <= 2560 bytes, zero builder rule leakage!
        p_rev = render_reviewer_prompt(
            self.engine, rid, "M01", config_dir=self.cfg_dir, state_dir=self.st_dir
        )
        self.assertLessEqual(len(p_rev.encode("utf-8")), 2560)
        self.assertIn("[POST-FREEZE AMENDMENT]", p_rev)
        self.assertIn("L1", p_rev)
        self.assertNotIn("LEGACY_BUILDER_RULE", p_rev)

        # Now request changes and check delta builder prompt <= 1536 bytes with zero duplication
        self.engine.decide_round(
            "reviewer",
            rid,
            "M01",
            verdict="changes_requested",
            summary="Fix A1 wording",
            probe_note="Checked byte count",
            findings=[
                {
                    "code": "F1",
                    "bucket": "in_scope_defect", "scenario": "fixture scenario", "impact": "fixture impact",
                    "criterion_id": "A1",
                    "title": "UNIQUE_MARKER_F1",
                    "observation": "Exact size exceeded edge threshold",
                }
            ],
        )
        p_delta = render_builder_prompt(
            self.engine, rid, "M01", delta=True, config_dir=self.cfg_dir, state_dir=self.st_dir
        )
        self.assertLessEqual(len(p_delta.encode("utf-8")), 1536)
        self.assertEqual(p_delta.count("UNIQUE_MARKER_F1"), 1)
        self.assertNotIn("Boundary Trace:", p_delta)

        # Also check critique prompt renders cleanly when critique triggers fire
        bad_rows = _clear_rows()
        bad_rows[0]["trigger_facts"].pop("shared_durable_state")
        self.engine.add_milestone("planner", rid, code="M02", title="Trigger critique")
        self.engine.draft_contract(
            "planner", rid, "M02", summary="Crit", criteria=[{"criterion_id": "A1", "kind": "feature", "description": "x", "boundary_check": "y"}], boundary_rows=bad_rows
        )
        p_crit = render_critique_prompt(self.engine, rid, "M02")
        self.assertIn("shared_durable_state", p_crit)

        # Help playbooks
        for topic in ("planner", "builder", "reviewer", "discuss", "spawn", "recovery"):
            self.assertTrue(get_help_text(topic).strip())

    def test_catalog_crud_summary_and_readonly_detect(self) -> None:
        rc = self.root / ".zshrc"
        rc.write_text(
            "alias codex=\"systemd-run --user --scope codex --yolo\"\n",
            encoding="utf-8",
        )
        rc_before = rc.read_text(encoding="utf-8")
        det = detect_environment(rc_files=[rc], config_dir=self.cfg_dir)
        self.assertTrue(det["detected_quirks"]["codex"]["already_passes_yolo"])
        self.assertEqual(rc.read_text(encoding="utf-8"), rc_before)
        self.assertFalse((self.cfg_dir / "catalog.json").exists())

        set_harness(
            "codex",
            alias_quirks={"already_passes_yolo": True},
            stop_hook_behavior="exits_early_use_conductor",
            config_dir=self.cfg_dir,
        )
        set_model(
            "gpt-6.2-sol",
            harness="codex",
            tier="heavy",
            capabilities=["review", "debugging"],
            when_to_use="Cross-family final review and tricky race analysis",
            config_dir=self.cfg_dir,
        )
        cat = load_catalog(self.cfg_dir)
        self.assertIn("codex", cat["harnesses"])
        self.assertIn("gpt-6.2-sol", cat["models"])
        summary = render_catalog_summary(self.cfg_dir)
        self.assertNotIn("--yolo", summary)
        self.assertIn("codex", summary)
        self.assertIn("gpt-6.2-sol", summary)
        self.assertLessEqual(len(summary.splitlines()), 12)

        remove_entry("model", "gpt-6.2-sol", config_dir=self.cfg_dir)
        self.assertEqual(load_catalog(self.cfg_dir)["models"], {})

    def test_feedback_v1_v2_mix_clean_signal_and_staleness_decay(self) -> None:
        # Seed a realistic V1 usage line (no version key)
        fb_file = self.st_dir / "feedback.jsonl"
        fb_file.parent.mkdir(parents=True, exist_ok=True)
        fb_file.write_text(
            json.dumps(
                {
                    "origin": "usage",
                    "run": "R19",
                    "by_model": {"claude-opus-5-5": {"total": 12000}},
                }
            )
            + "\n",
            encoding="utf-8",
        )

        # Adopt 2 rules: [tag:stale] and [tag:active]
        adopt_profile(
            "claude-opus-5-5",
            "builder",
            [
                "[tag:stale] Old habit now fixed.",
                "[tag:active] Still relevant habit.",
            ],
            config_dir=self.cfg_dir,
        )

        # Log 1 model-gap on [tag:stale], then 10 clean passes, then 1 model-gap on [tag:active]
        append_feedback(
            {
                "origin": "review_finding",
                "run": "R20",
                "model": "claude-opus-5-5",
                "role": "builder",
                "classification": "model-gap",
                "tag": "stale",
                "summary": "Hit old habit",
            },
            state_dir=self.st_dir,
        )
        for i in range(10):
            append_feedback(
                {
                    "origin": "review_outcome",
                    "run": f"R2{i}",
                    "model": "claude-opus-5-5",
                    "role": "builder",
                    "classification": "clean_pass",
                },
                state_dir=self.st_dir,
            )
        # Also hit [tag:active] cleanly after the streak, plus log a plan-gap note
        append_feedback(
            {
                "origin": "review_finding",
                "run": "R28",
                "model": "claude-opus-5-5",
                "role": "builder",
                "classification": "model-gap",
                "tag": "active",
                "summary": "Hit active habit recently",
            },
            state_dir=self.st_dir,
        )
        append_feedback(
            {
                "origin": "review_finding",
                "run": "R29",
                "model": "claude-opus-5-5",
                "role": "builder",
                "classification": "plan-gap",
                "tag": "plan",
                "summary": "Baseline flaw / question",
            },
            state_dir=self.st_dir,
        )

        # Loaded profile decays [tag:stale] after 10 clean runs while keeping [tag:active]
        active_bullets = load_role_profile(
            "claude-opus-5-5",
            "builder",
            decay_clean_runs=10,
            config_dir=self.cfg_dir,
            state_dir=self.st_dir,
        )
        self.assertEqual(active_bullets, ["[tag:active] Still relevant habit."])

        cards = model_scorecards(state_dir=self.st_dir)
        opus = cards["claude-opus-5-5"]
        self.assertEqual(opus["v1_records"], 1)
        self.assertEqual(opus["v2_records"], 13)
        self.assertEqual(opus["total_tokens"], 12000)
        self.assertEqual(opus["model_gap_defects"], 2)
        self.assertEqual(opus["plan_gap_notes"], 1)
        self.assertEqual(opus["clean_passes"], 10)

        cands = review_profile_candidates("claude-opus-5-5", "builder", state_dir=self.st_dir)
        self.assertEqual(len(cands["candidates"]), 2)
        self.assertTrue(any("Hit old habit" in c["bullet"] for c in cands["candidates"]))
        self.assertTrue(all(r.get("version") in (None, "v2") for r in load_feedback(state_dir=self.st_dir)))

    def test_cli_catalog_feedback_models_and_help(self) -> None:
        env = dict(os.environ)
        env["PYTHONPYCACHEPREFIX"] = str(self.root / ".pycache_cli")
        env["DOCKET_CONFIG_DIR"] = str(self.cfg_dir)
        env["DOCKET_STATE_DIR"] = str(self.st_dir)

        def run_cli(*args: str) -> dict:
            res = subprocess.run(
                [str(BIN_DOCKET), "--project", str(self.project), "--json", *args],
                cwd=str(REPO_ROOT),
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            return json.loads(res.stdout)

        run_cli(
            "catalog",
            "set-harness",
            "--name",
            "codex",
            "--alias-quirks-json",
            '{"already_passes_yolo":true}',
        )
        run_cli(
            "catalog",
            "set-model",
            "--model",
            "gpt-6.2-sol",
            "--harness",
            "codex",
            "--tier",
            "heavy",
            "--when-to-use",
            "Review",
        )
        shown = run_cli("catalog", "show", "--summary")
        self.assertIn("gpt-6.2-sol", shown["summary"])

        run_cli(
            "feedback",
            "log",
            "--model",
            "gpt-6.2-sol",
            "--role",
            "builder",
            "--classification",
            "model-gap",
            "--tag",
            "diff",
            "--summary",
            "Check diff paths",
        )
        dig = run_cli("feedback", "digest")
        self.assertEqual(dig["scorecards"]["gpt-6.2-sol"]["model_gap_defects"], 1)

        rev = run_cli("models", "--review", "--model", "gpt-6.2-sol", "--role", "builder")
        self.assertEqual(len(rev["candidates"]), 1)

        hlp = run_cli("help", "reviewer")
        self.assertIn("Accepted Limitations", hlp["text"])


if __name__ == "__main__":
    unittest.main()
