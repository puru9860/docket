"""A2/A5: absolute paths to tracked repo content are rejected in check and verify commands."""

from __future__ import annotations

import os
from pathlib import Path
import shlex
import subprocess
import unittest

from _gate_support import GitProjectCase, rows
from docket_cli.errors import DocketError, ValidationError
from docket_cli.evidence import find_tracked_abs_paths


class AbsPathTests(GitProjectCase):
    def setUp(self) -> None:
        super().setUp()
        self.write("pkg dir/mod.py", "X = 1\n")
        self.write("report #v1.txt", "r\n")
        self.write("sub/tracked.txt", "t\n")
        self.write("sub/.venv/bin/python", "#!/bin/sh\n")
        self.write(".gitignore", ".venv/\nscratch/\n")
        self.git("add", "pkg dir/mod.py", "sub/tracked.txt", ".gitignore", "report #v1.txt")
        self.git("commit", "-qm", "more")
        self.outside = Path(self._tmp.name) / "outside"
        self.outside.mkdir()
        (self.outside / "link").symlink_to(self.repo / "app.py")

    def _hits(self, cmd: str) -> list[str]:
        return [h["path"] for h in find_tracked_abs_paths(self.repo, [cmd])]

    def test_rejected_forms(self) -> None:
        r = str(self.repo)
        home = Path.home()
        cases = {
            "tracked file": f"cat {r}/app.py",
            "repo root via cd": f"cd {r} && make test",
            "tracked dir": f"ls {r}/sub",
            "quoted path with space": f"python3 {shlex.quote(r + '/pkg dir/mod.py')}",
            "option value": f"pytest --rootdir={r}",
            "redirect target": f"echo x >{r}/app.py",
            "symlink into repo": f"cat {self.outside}/link",
            "path before a comment": f"cat {r}/app.py # read it",
            "escaped space before hash": f"cat {r}/report\\ #v1.txt",
            "line continuation inside path": f"cat {r}/a\\\npp.py",
        }
        if self.repo.is_relative_to(home):
            cases["tilde"] = f"cat ~/{self.repo.relative_to(home)}/app.py"
        for label, cmd in cases.items():
            with self.subTest(label):
                self.assertTrue(self._hits(cmd), cmd)

    def test_allowed_forms(self) -> None:
        r = str(self.repo)
        for cmd in (
            f"{r}/sub/.venv/bin/python -m pytest",
            f"cat {r}/untracked_new.txt",
            f"ls {r}/scratch/out",
            f"cat {self.outside}/x",
            "uv run pytest tests",
            f"true # cat {r}/app.py",
            f"echo done  # see {r}/sub",
            "python3 app.py",
        ):
            with self.subTest(cmd):
                self.assertEqual(self._hits(cmd), [])

    def test_root_without_tracked_files_and_hash_in_word(self) -> None:
        self.write("report#v1.txt", "r\n")
        self.git("add", "report#v1.txt")
        self.assertTrue(self._hits(f"cat {self.repo}/report#v1.txt"))
        empty = Path(self._tmp.name) / "empty"
        empty.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=empty, check=True)
        self.assertEqual([h["path"] for h in find_tracked_abs_paths(empty, [f"cd {empty} && pwd"])], [str(empty)])

    def test_git_inventory_failure_surfaces(self) -> None:
        with self.assertRaises(DocketError):
            find_tracked_abs_paths(self.outside, ["cat /x"])

    def test_draft_amend_and_submit_recheck(self) -> None:
        r = str(self.repo)
        rid = self.engine.create_run("planner", title="t", goal="g", repo_root=r)["run_id"]
        self.engine.add_milestone("planner", rid, code="M1", title="m")
        crit = [{"criterion_id": "A1", "kind": "feature", "description": "d", "boundary_check": "b",
                 "check_cmd": f"cat {r}/app.py"}]
        for kwargs in ({"criteria": crit}, {"verify_cmds": [{"cmd": f"cat {r}/app.py"}]}):
            args = {"criteria": [{"criterion_id": "A1", "kind": "feature", "description": "d", "boundary_check": "b"}],
                    "verify_cmds": [], **kwargs}
            with self.subTest(list(kwargs)), self.assertRaises(ValidationError) as ctx:
                self.engine.draft_contract("planner", rid, "M1", summary="s", boundary_rows=rows(), **args)
            self.assertEqual(ctx.exception.code, "ABSOLUTE_REPO_PATH")
            self.assertIn("uv run", ctx.exception.message)

        marker = Path(self._tmp.name) / "ran.log"
        verify = f"echo ran >> {marker} && cat {r}/later.txt"
        self.engine.draft_contract(
            "planner", rid, "M1", summary="s", boundary_rows=rows(), verify_cmds=[verify],
            criteria=[{"criterion_id": "A1", "kind": "feature", "description": "d", "boundary_check": "b"}],
        )
        self.engine.freeze_contract("planner", rid, "M1", user_instruction="freeze")
        with self.assertRaises(ValidationError) as ctx:
            self.engine.amend_contract(
                "planner", rid, "M1", summary="s", reason="r", user_instruction="ok", boundary_rows=rows(),
                criteria=crit,
            )
        self.assertEqual(ctx.exception.code, "ABSOLUTE_REPO_PATH")

        self.write("later.txt", "now tracked\n")
        self.git("add", "later.txt")
        with self.assertRaises(ValidationError) as ctx:
            self.engine.submit_round("planner", rid, "M1", summary="s", capture_git=True, run_verify=True)
        self.assertEqual(ctx.exception.code, "ABSOLUTE_REPO_PATH")
        self.assertFalse(marker.exists())

    def test_non_git_run_skips_guard(self) -> None:
        rid = self.engine.create_run("planner", title="t", goal="g")["run_id"]
        self.engine.add_milestone("planner", rid, code="M1", title="m")
        res = self.engine.draft_contract(
            "planner", rid, "M1", summary="s", boundary_rows=rows(), verify_cmds=[f"cat {self.repo}/app.py"],
            criteria=[{"criterion_id": "A1", "kind": "feature", "description": "d", "boundary_check": "b"}],
        )
        self.assertTrue(res["contract_id"])
        self.assertTrue(os.path.exists(self.repo / "app.py"))


if __name__ == "__main__":
    unittest.main()
