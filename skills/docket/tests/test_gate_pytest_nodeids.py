"""B1/B6: pytest identity comes from an injected plugin that records pytest's own node IDs."""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import textwrap
import unittest
from unittest import mock

from _gate_support import GitProjectCase, report
from docket_cli.gates import compute_baseline_verify, parse_pytest_report, run_verify_commands

F = "tests/test_a.py"


def parse_text(text: str) -> tuple[dict | None, str | None]:
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "r.jsonl"
        path.write_text(text, encoding="utf-8")
        return parse_pytest_report(path)


class ReportParsingTests(unittest.TestCase):
    def test_phase_outcomes_and_collect_reports(self) -> None:
        lines = [
            {"kind": "session", "maxfail": 0},
            {"kind": "test", "nodeid": "a.py::ok", "when": "setup", "outcome": "passed"},
            {"kind": "test", "nodeid": "a.py::ok", "when": "call", "outcome": "passed"},
            {"kind": "test", "nodeid": "a.py::ok", "when": "teardown", "outcome": "passed"},
            {"kind": "test", "nodeid": "a.py::td", "when": "call", "outcome": "passed"},
            {"kind": "test", "nodeid": "a.py::td", "when": "teardown", "outcome": "failed"},
            {"kind": "test", "nodeid": "a.py::su", "when": "setup", "outcome": "failed"},
            {"kind": "test", "nodeid": "a.py::sk", "when": "setup", "outcome": "skipped"},
            {"kind": "test", "nodeid": "a.py::sk", "when": "teardown", "outcome": "passed"},
            {"kind": "test", "nodeid": "a.py::f[x::y]", "when": "call", "outcome": "failed"},
            {"kind": "collect", "nodeid": "b.py"},
            {"kind": "finish", "exitstatus": 1},
        ]
        parsed, problem = parse_text("\n".join(json.dumps(r) for r in lines) + "\n")
        self.assertIsNone(problem)
        self.assertEqual(
            parsed["tests"],
            {
                "a.py::f[x::y]": ["failed"],
                "a.py::ok": ["passed"],
                "a.py::sk": ["skipped"],
                "a.py::su": ["error"],
                "a.py::td": ["error", "passed"],
            },
        )
        self.assertEqual(parsed["collection_errors"], ["collection:b.py"])

    def test_unusable_reports(self) -> None:
        cases = {
            "no session": ("", "missing_results"),
            "malformed line": (report((f"{F}::t", "passed")) + "{not json\n", "missing_results"),
            "early stop configured": (report((f"{F}::t", "passed"), maxfail=1), "early_stop_configured"),
            "no finish record": (report((f"{F}::t", "passed"), finished=False), "incomplete_report"),
            "second session unfinished": (report((f"{F}::t", "passed")) + report(finished=False), "incomplete_report"),
        }
        for label, (text, problem) in cases.items():
            with self.subTest(label):
                self.assertEqual(parse_text(text), (None, problem))
        self.assertEqual(parse_pytest_report(Path("/nonexistent/report.jsonl")), (None, "missing_results"))


class InjectionTests(GitProjectCase):
    def test_plugin_injection_preserves_user_environment(self) -> None:
        self.write("results.jsonl", report((f"{F}::t", "passed")))
        with mock.patch.dict(os.environ, {"PYTEST_ADDOPTS": "-q --tb=short", "PYTHONPATH": "/opt/user/lib"}):
            res = run_verify_commands([{"cmd": self.pytest_cmd(), "compare": "pytest", "timeout_s": 30}], self.repo)
        self.assertEqual(res["status"], "passed")
        opts, pythonpath = self.calls.read_text().splitlines()[0].split("\t")[1:3]
        self.assertTrue(opts.startswith("-q --tb=short"))
        self.assertIn("-p _docket_pytest_report", opts)
        first, rest = pythonpath.split(os.pathsep, 1)
        self.assertIn("docket-pytest-", first)
        self.assertEqual(rest, "/opt/user/lib")
        self.assertFalse(Path(first).exists())

    def test_plugin_load_failure_fails_closed(self) -> None:
        res = run_verify_commands([{"cmd": "true", "compare": "pytest", "timeout_s": 30}], self.repo)
        self.assertEqual(res["results"][0]["reasons"], ["missing_results"])
        self.write("results.jsonl", report((f"{F}::t", "passed")))
        self.write("exit_code.txt", "4")
        res = run_verify_commands([{"cmd": self.pytest_cmd(), "compare": "pytest", "timeout_s": 30}], self.repo)
        self.assertIn("pytest_exit_4", res["results"][0]["reasons"])


@unittest.skipUnless(importlib.util.find_spec("pytest"), "pytest not installed")
class RealPytestTests(unittest.TestCase):
    def _run(self, b_files: dict[str, str], c_files: dict[str, str], cmd_tail: str = "", targets: list[str] | None = None,
             env: dict[str, str] | None = None) -> dict:
        with tempfile.TemporaryDirectory() as tmp:
            dirs = {}
            for name, files in (("b", b_files), ("c", c_files)):
                root = Path(tmp) / name
                for rel, text in files.items():
                    (root / rel).parent.mkdir(parents=True, exist_ok=True)
                    (root / rel).write_text(textwrap.dedent(text), encoding="utf-8")
                root.mkdir(exist_ok=True)
                dirs[name] = root
            entry = {"cmd": f"{sys.executable} -m pytest -q -p no:cacheprovider {cmd_tail}".strip(), "timeout_s": 60,
                     "compare": "pytest", "targets": targets or []}
            with mock.patch.dict(os.environ, env or {}):
                baseline = compute_baseline_verify([entry], dirs["b"])
                return run_verify_commands([entry], dirs["c"], baseline=baseline)["results"][0]

    def test_prefix_dotted_dirs_and_inherited_targets(self) -> None:
        base = {
            "pytest.ini": "[pytest]\naddopts = --junit-prefix=ci\n",
            "suite/section/test_sample.py": "def test_x():\n    assert False\n",
            "basecase/__init__.py": "class Base:\n    def test_ok(self):\n        assert True\n",
            "basecase/test_suite.py": "from basecase import Base\n\nclass TestDerived(Base):\n    pass\n",
            "tests/test_p.py": """
                import pytest

                @pytest.mark.parametrize("v", ["a::b"])
                def test_param(v):
                    assert v
                """,
        }
        cand = {**base, "suite.section/test_sample.py": "def test_x():\n    assert False\n"}
        r = self._run(base, cand, "--import-mode=importlib .",
                      targets=["basecase/test_suite.py::TestDerived::test_ok", "tests/test_p.py::test_param[a::b]"])
        self.assertEqual(r["new_failures"], ["suite.section/test_sample.py::test_x"])
        self.assertEqual(r["preexisting_failures"], ["suite/section/test_sample.py::test_x"])
        self.assertEqual(r["unmet_targets"], [])

    def test_teardown_error_collection_skip_and_error(self) -> None:
        base = {
            "test_a.py": textwrap.dedent(
                """
                import pytest

                @pytest.fixture
                def broken():
                    yield
                    raise RuntimeError("teardown")

                def test_ok():
                    assert True
                """
            ),
            "test_skipmod.py": 'import pytest\npytest.importorskip("nonexistent_mod_zz")\n',
        }
        cand = {
            **base,
            "test_a.py": base["test_a.py"] + "\ndef test_td(broken):\n    assert True\n",
            "test_bad.py": "import nonexistent_mod_qq\n",
        }
        r = self._run(base, cand, "--continue-on-collection-errors .")
        self.assertEqual(r["new_failures"], ["test_a.py::test_td"])
        self.assertEqual(r["new_collection_errors"], ["collection:test_bad.py"])

    def test_early_stop_from_env_or_ini_fails(self) -> None:
        files = {"test_a.py": "def test_one():\n    assert False\n\ndef test_two():\n    assert False\n"}
        r = self._run(files, files, ".", env={"PYTEST_ADDOPTS": "-x"})
        self.assertIn("early_stop_configured", r["reasons"])
        ini = {**files, "pytest.ini": "[pytest]\naddopts = --maxfail=1\n"}
        r = self._run(ini, ini, ".")
        self.assertIn("early_stop_configured", r["reasons"])

    def test_user_pythonpath_still_importable(self) -> None:
        with tempfile.TemporaryDirectory() as lib:
            Path(lib, "userlib_zz.py").write_text("VALUE = 7\n", encoding="utf-8")
            files = {"test_a.py": "import userlib_zz\n\ndef test_v():\n    assert userlib_zz.VALUE == 7\n"}
            r = self._run(files, files, ".", targets=["test_a.py::test_v"], env={"PYTHONPATH": lib})
        self.assertEqual(r["reasons"], [])


if __name__ == "__main__":
    unittest.main()
