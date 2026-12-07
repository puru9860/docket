"""Shared fixtures for the gate tests: a temp Git project, a contract builder, and a fake pytest."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest

SKILL_DIR = Path(__file__).resolve().parents[1]
if str(SKILL_DIR) not in sys.path:
    sys.path.insert(0, str(SKILL_DIR))

from docket_cli.engine import DocketEngine
from docket_cli.storage import DocketStore

# Appends the tracked results.jsonl of the checkout it runs in to the plugin report path, logs each call
# (cwd, PYTEST_ADDOPTS, PYTHONPATH) to argv[1], and exits with the code in exit_code.txt.
FAKE_PYTEST = textwrap.dedent(
    """
    import os, sys, time
    with open(sys.argv[1], "a") as fh:
        fh.write(os.getcwd() + "\\t" + os.environ.get("PYTEST_ADDOPTS", "") + "\\t" + os.environ.get("PYTHONPATH", "") + "\\n")
    if os.path.exists("sleep.txt"):
        time.sleep(float(open("sleep.txt").read()))
    if os.path.exists("results.jsonl") and os.environ.get("DOCKET_PYTEST_REPORT"):
        with open(os.environ["DOCKET_PYTEST_REPORT"], "a") as out:
            out.write(open("results.jsonl").read())
    sys.exit(int(open("exit_code.txt").read()) if os.path.exists("exit_code.txt") else 0)
    """
)


def report(*cases: tuple[str, str], maxfail: int = 0, finished: bool = True) -> str:
    """Build plugin JSON lines from (nodeid, outcome); outcome may join phases, e.g. 'failed+error'."""
    phase = {
        "passed": ("call", "passed"),
        "failed": ("call", "failed"),
        "error": ("teardown", "failed"),
        "setup_error": ("setup", "failed"),
        "skipped": ("setup", "skipped"),
    }
    lines = [json.dumps({"kind": "session", "maxfail": maxfail})]
    for nodeid, outcome in cases:
        for part in outcome.split("+"):
            if part == "collection":
                lines.append(json.dumps({"kind": "collect", "nodeid": nodeid}))
            else:
                when, out = phase[part]
                lines.append(json.dumps({"kind": "test", "nodeid": nodeid, "when": when, "outcome": out}))
    if finished:
        lines.append(json.dumps({"kind": "finish", "exitstatus": 0}))
    return "\n".join(lines) + "\n"


def rows(path: str = "app.py") -> list[dict]:
    no = {"answer": "no", "citation": "test fixture"}
    return [
        {
            "entry_point": "app",
            "state_read": "input",
            "write_side_effect": "none",
            "overlapping_actor": "none",
            "distinguishing_check": "unit test",
            "paths": [path],
            "trigger_facts": {
                "shared_durable_state": no,
                "retry_across_commit_and_io": no,
                "unproven_native_integration": no,
                "unclear_boundaries": no,
            },
        }
    ]


class GitProjectCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.repo = root / "repo"
        self.repo.mkdir()
        self.git("init", "-q")
        self.git("config", "user.email", "test@example.com")
        self.git("config", "user.name", "Docket Test")
        (self.repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
        self.git("add", "app.py")
        self.git("commit", "-qm", "init")
        self.fake_pytest = root / "fake_pytest.py"
        self.fake_pytest.write_text(FAKE_PYTEST, encoding="utf-8")
        self.calls = root / "calls.log"
        self.store = DocketStore(self.repo)
        self.store.init_db()
        self.engine = DocketEngine(self.store)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def git(self, *args: str) -> str:
        return subprocess.run(["git", *args], cwd=self.repo, capture_output=True, text=True, check=True).stdout

    def pytest_cmd(self) -> str:
        return f"{sys.executable} {self.fake_pytest} {self.calls}"

    def call_log(self) -> list[tuple[str, str]]:
        if not self.calls.exists():
            return []
        return [tuple(line.split("\t")[:2]) for line in self.calls.read_text().splitlines()]  # type: ignore[misc]

    def write(self, rel: str, text: str) -> None:
        path = self.repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def frozen_run(
        self, *, criteria: list[dict] | None = None, verify: list | None = None, expects_edits: bool = False
    ) -> str:
        rid = self.engine.create_run("planner", title="t", goal="g", repo_root=str(self.repo))["run_id"]
        self.engine.add_milestone("planner", rid, code="M1", title="m")
        self.engine.draft_contract(
            "planner",
            rid,
            "M1",
            summary="s",
            criteria=criteria or [{"criterion_id": "A1", "kind": "feature", "description": "d", "boundary_check": "b"}],
            boundary_rows=rows(),
            verify_cmds=verify or [],
            expects_edits=expects_edits,
        )
        self.engine.freeze_contract("planner", rid, "M1", user_instruction="freeze")
        return rid

    def milestone(self, rid: str) -> dict:
        return self.engine.get_snapshot(run_id=rid)["runs"][0]["milestones"][0]


def add_frozen(engine, rid: str, code: str, *, criteria: list[dict] | None = None, verify: list | None = None, **add_kwargs) -> dict:
    """Add, draft and freeze a milestone with a feature criterion; return the freeze result."""
    engine.add_milestone("planner", rid, code=code, title=code, **add_kwargs)
    engine.draft_contract(
        "planner",
        rid,
        code,
        summary="s",
        criteria=criteria or [{"criterion_id": "A1", "kind": "feature", "description": "d", "boundary_check": "b"}],
        boundary_rows=rows(),
        verify_cmds=verify or [],
    )
    return engine.freeze_contract("planner", rid, code, user_instruction="freeze")


def approve(engine, rid: str, code: str, **submit_kwargs) -> dict:
    """Submit the current tree for a milestone and approve it; return the submit result."""
    sub = engine.submit_round("builder", rid, code, summary="s", capture_git=True, run_verify=True, **submit_kwargs)
    engine.decide_round(
        "reviewer", rid, code, verdict="approve", summary="ok", probe_note="p", expected_revision=sub["revision"]
    )
    return sub


def open_keys(engine, rid: str, code: str) -> list[str]:
    """Keys of blocking findings still open on a milestone (each key's latest occurrence)."""
    ms = next(m for m in engine.get_snapshot(run_id=rid)["runs"][0]["milestones"] if m["code"] == code)
    latest: dict[str, dict] = {}
    for rnd in ms["rounds"]:
        for f in rnd["findings"]:
            if f.get("key"):
                latest[f["key"]] = f
    return [k for k, f in latest.items() if f["bucket"] == "in_scope_defect" and f["status"] in {"open", "carried_regression"}]
