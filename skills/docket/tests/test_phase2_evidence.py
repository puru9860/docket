"""Phase 2 tests: private-index Git capture, isolated export, verify gate, fix fail-before gate."""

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

from docket_cli.engine import DocketEngine
from docket_cli.errors import ValidationError
from docket_cli.evidence import capture_tree, diff_trees, export_checkout, inspect_repo
from docket_cli.gates import run_fix_fail_before_gate
from docket_cli.storage import DocketStore


def _clear_rows(path_hint: str) -> list[dict]:
    return [
        {
            "entry_point": "app.parse",
            "state_read": "input",
            "write_side_effect": "none",
            "overlapping_actor": "none",
            "distinguishing_check": "isolated checkout test",
            "paths": [path_hint],
            "trigger_facts": {
                "shared_durable_state": {"answer": "no", "citation": "pure function"},
                "retry_across_commit_and_io": {"answer": "no", "citation": "pure function"},
                "unproven_native_integration": {"answer": "no", "citation": "stdlib unittest"},
                "unclear_boundaries": {"answer": "no", "citation": "single entrypoint"},
            },
        }
    ]


class Phase2EvidenceTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self._tmp.name) / "repo"
        self.repo.mkdir()
        self._git("init")
        self._git("config", "user.email", "test@example.com")
        self._git("config", "user.name", "Docket Test")
        (self.repo / "app.py").write_text(
            "def divide(a, b):\n    return a / b\n", encoding="utf-8"
        )
        (self.repo / "test_app.py").write_text(
            "import app\nassert app.divide(6, 2) == 3\n", encoding="utf-8"
        )
        self._git("add", "app.py", "test_app.py")
        self._git("commit", "-m", "initial commit")

        self.store = DocketStore(self.repo)
        self.store.init_db()
        self.engine = DocketEngine(self.store)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _git(self, *args: str) -> str:
        res = subprocess.run(
            ["git", *args],
            cwd=str(self.repo),
            capture_output=True,
            text=True,
            check=True,
        )
        return res.stdout

    def _git_object_files(self) -> set[str]:
        obj_dir = self.repo / ".git" / "objects"
        return sorted_set(
            str(p.relative_to(obj_dir))
            for p in obj_dir.rglob("*")
            if p.is_file()
        )

    def test_private_index_capture_preserves_repo_and_handles_dirty_modes(self) -> None:
        objs_before = self._git_object_files()
        idx_before = (self.repo / ".git" / "index").read_bytes()
        status_before = self._git("status", "--porcelain=v1", "-uall", "--", ".", ":!.docket")

        base_cap = capture_tree(self.store, self.repo)

        # Zero writes into user's .git/objects, .git/index, or working tree
        self.assertEqual(self._git_object_files(), objs_before)
        self.assertEqual((self.repo / ".git" / "index").read_bytes(), idx_before)
        self.assertEqual(self._git("status", "--porcelain=v1", "-uall", "--", ".", ":!.docket"), status_before)

        # Mix committed, staged, unstaged, untracked, and mode-only (+x) edits + node_modules
        (self.repo / "node_modules").mkdir()
        (self.repo / "node_modules" / "pkg.js").write_text("module.exports = 1;\n", encoding="utf-8")
        (self.repo / "committed.py").write_text("x = 1\n", encoding="utf-8")
        self._git("add", "committed.py")
        self._git("commit", "-m", "committed file")

        (self.repo / "staged.txt").write_text("staged\n", encoding="utf-8")
        self._git("add", "staged.txt")

        (self.repo / "app.py").write_text("def divide(a, b):\n    return 0 if b == 0 else a / b\n", encoding="utf-8")
        (self.repo / "untracked.py").write_text("u = 2\n", encoding="utf-8")
        os.chmod(self.repo / "test_app.py", 0o755)

        objs_mid = self._git_object_files()
        idx_mid = (self.repo / ".git" / "index").read_bytes()
        status_mid = self._git("status", "--porcelain=v1", "-uall", "--", ".", ":!.docket")

        cand_cap = capture_tree(self.store, self.repo)
        repo_info = inspect_repo(self.repo)
        diff = diff_trees(self.store, repo_info, base_cap["tree_sha"], cand_cap["tree_sha"])

        # User checkout untouched by capture & diff
        self.assertEqual(self._git_object_files(), objs_mid)
        self.assertEqual((self.repo / ".git" / "index").read_bytes(), idx_mid)
        self.assertEqual(self._git("status", "--porcelain=v1", "-uall", "--", ".", ":!.docket"), status_mid)

        for expected in ("app.py", "committed.py", "staged.txt", "test_app.py", "untracked.py"):
            self.assertIn(expected, diff["changed_paths"])
        self.assertFalse(any(p.startswith(".docket") for p in diff["changed_paths"]))

        # Isolated checkout exports exact tree and symlinks node_modules
        out_dir = Path(self._tmp.name) / "isolated-export"
        # Hide node_modules in baseline by exporting baseline tree (didn't have node_modules)
        export_checkout(self.store, repo_info, base_cap["tree_sha"], out_dir, symlink_deps=True)
        self.assertTrue((out_dir / "app.py").is_file())
        self.assertFalse((out_dir / "untracked.py").exists())
        self.assertTrue((out_dir / "node_modules").is_symlink())
        self.assertEqual(
            (out_dir / "node_modules" / "pkg.js").read_text(encoding="utf-8"),
            "module.exports = 1;\n",
        )

    def test_verify_gate_fix_fail_before_gate_and_probe_baseline(self) -> None:
        run = self.engine.create_run(
            "planner",
            title="Fix divide by zero",
            goal="Handle b == 0",
            repo_root=str(self.repo),
        )
        rid = run["run_id"]
        self.engine.add_milestone("planner", rid, code="M01", title="Fix divide")
        self.engine.draft_contract(
            "planner",
            rid,
            "M01",
            summary="Return None when divisor is 0",
            criteria=[
                {
                    "criterion_id": "A1",
                    "kind": "fix",
                    "description": "divide(1, 0) returns None cleanly",
                    "boundary_check": "python3 -c 'import app; assert app.divide(1, 0) is None'",
                    "check_cmd": "python3 -c 'import app; assert app.divide(1, 0) is None'",
                    "fail_signature": "ZeroDivisionError|AssertionError",
                }
            ],
            boundary_rows=_clear_rows("app.py"),
            verify_cmds=["python3 test_app.py"],
        )
        frz = self.engine.freeze_contract("planner", rid, "M01", user_instruction="Freeze M01")
        baseline_tree = frz["baseline_tree"]
        self.assertTrue(baseline_tree)

        # Break test_app.py on working tree and confirm submit --run-verify fails closed
        (self.repo / "test_app.py").write_text("assert False, 'broken test'\n", encoding="utf-8")
        with self.assertRaises(ValidationError) as ctx_vfail:
            self.engine.submit_round(
                "planner",
                rid,
                "M01",
                summary="Broken submit",
                capture_git=True, empty_delta_note="unchanged legacy fixture",
                run_verify=True,
            )
        self.assertEqual(ctx_vfail.exception.code, "VERIFY_GATE_FAILED")
        # Round counter unchanged
        self.assertEqual(self.engine.get_snapshot(run_id=rid)["runs"][0]["milestones"][0]["current_round"], 0)

        # Fix app.py and test_app.py cleanly
        (self.repo / "app.py").write_text(
            "def divide(a, b):\n    return None if b == 0 else a / b\n", encoding="utf-8"
        )
        (self.repo / "test_app.py").write_text(
            "import app\nassert app.divide(6, 2) == 3\nassert app.divide(1, 0) is None\n",
            encoding="utf-8",
        )
        cand = capture_tree(self.store, self.repo)["tree_sha"]
        repo_info = inspect_repo(self.repo)

        # 1. Baseline ImportError -> 'not_applicable' (never counts as a pass)
        fg_na = run_fix_fail_before_gate(
            self.store,
            repo_info,
            baseline_tree,
            cand,
            {"A1": "python3 -c 'import nonexistent_mod_xyz'"},
        )
        self.assertEqual(fg_na["overall"], "not_applicable")
        self.assertEqual(fg_na["checks"][0]["status"], "not_applicable")

        # Overriding the frozen fix check via --fix-cmds-json is forbidden
        with self.assertRaises(ValidationError) as ctx_override:
            self.engine.submit_round(
                "planner",
                rid,
                "M01",
                summary="Try overriding frozen check",
                capture_git=True, empty_delta_note="unchanged legacy fixture",
                run_verify=True,
                fix_check_cmds={"A1": "python3 -c 'import nonexistent_mod_xyz'"},
            )
        self.assertEqual(ctx_override.exception.code, "FIX_CMD_OVERRIDE_FORBIDDEN")

        # When the frozen fix criterion itself hits ImportError on baseline, submit fails closed with FIX_GATE_FAILED
        self.engine.add_milestone("planner", rid, code="M02", title="NA freeze gate", depends_on=[])
        self.engine.draft_contract(
            "planner",
            rid,
            "M02",
            summary="Import check criterion",
            criteria=[
                {
                    "criterion_id": "A1",
                    "kind": "fix",
                    "description": "Imports nonexistent_mod_xyz",
                    "boundary_check": "python3 -c 'import nonexistent_mod_xyz'",
                    "check_cmd": "python3 -c 'import nonexistent_mod_xyz'",
                    "fail_signature": "AssertionError",
                }
            ],
            boundary_rows=_clear_rows("app.py"),
            verify_cmds=["python3 test_app.py"],
        )
        self.engine.freeze_contract("planner", rid, "M02", user_instruction="Freeze M02")
        with self.assertRaises(ValidationError) as ctx_fix_na:
            self.engine.submit_round(
                "planner",
                rid,
                "M02",
                summary="Try NA gate on frozen criterion",
                capture_git=True, empty_delta_note="unchanged legacy fixture",
                run_verify=True,
            )
        self.assertEqual(ctx_fix_na.exception.code, "FIX_GATE_FAILED")

        # 2. Baseline already passing -> 'failed_baseline_passed'
        fg_already = run_fix_fail_before_gate(
            self.store,
            repo_info,
            baseline_tree,
            cand,
            {"A1": "python3 -c 'import app; assert app.divide(6, 2) == 3'"},
        )
        self.assertEqual(fg_already["overall"], "failed")
        self.assertEqual(fg_already["checks"][0]["status"], "failed_baseline_passed")

        # 3. Genuine fail-before / pass-after succeeds end-to-end via CLI
        env = dict(os.environ)
        env["PYTHONPYCACHEPREFIX"] = str(Path(self._tmp.name) / "pycache_cli")

        def run_cli(*args: str, caller: str = "planner") -> dict:
            res = subprocess.run(
                [str(BIN_DOCKET), "--project", str(self.repo), "--caller", caller, "--json", *args],
                cwd=str(REPO_ROOT),
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            return json.loads(res.stdout)

        sub = run_cli(
            "submit",
            "--run-id",
            rid,
            "--milestone",
            "M01",
            "--summary",
            "Fixed zero division",
            "--capture-git",
            "--run-verify",
            "--fix-cmds-json",
            json.dumps({"A1": "python3 -c 'import app; assert app.divide(1, 0) is None'"}),
        )
        self.assertEqual(sub["milestone_status"], "submitted")

        diff_out = run_cli("diff", "--run-id", rid, "--milestone", "M01")
        self.assertIn("app.py", diff_out["changed_paths"])
        self.assertIn("return None if b == 0", diff_out["diff_text"])

        chk_out = run_cli("checkout", "--run-id", rid, "--milestone", "M01", "--which", "baseline")
        self.assertIn("return a / b", (Path(chk_out["checkout_path"]) / "app.py").read_text(encoding="utf-8"))

        probe = run_cli(
            "probe-baseline",
            "--run-id",
            rid,
            "--milestone",
            "M01",
            "--cmd",
            "python3 -c 'import app; app.divide(1, 0)'",
        )
        self.assertTrue(probe["baseline_reproduced"])


def sorted_set(items) -> set[str]:
    return set(items)


if __name__ == "__main__":
    unittest.main()
