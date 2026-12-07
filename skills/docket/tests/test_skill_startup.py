"""E7: SKILL.md carries one start-up sequence that parses, and planner help points to it."""

from __future__ import annotations

import re
import shlex
import unittest

from _gate_support import SKILL_DIR
from docket_cli.cli import build_parser
from docket_cli.prompts import get_help_text

SKILL = (SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")


def docket_lines(text: str) -> list[str]:
    blocks = re.findall(r"```bash\n(.*?)```", text, re.S)
    return [line.split("  #")[0].strip() for block in blocks for line in block.splitlines() if line.strip().startswith("docket ")]


class SkillStartupTests(unittest.TestCase):
    def test_single_sequence_parses(self) -> None:
        self.assertEqual(SKILL.count("## Start-up Sequence"), 1)
        section = SKILL.split("## Start-up Sequence", 1)[1].split("\n## ", 1)[0]
        steps = docket_lines(section)
        self.assertEqual([s.split()[1] for s in steps[:3]], ["init", "doctor", "run"])
        self.assertEqual(steps[-1].split()[1:3], ["run", "finish"])
        parser = build_parser()
        for line in docket_lines(SKILL):
            with self.subTest(line=line):
                self.assertTrue(parser.parse_args(shlex.split(line)[1:]).cmd)

    def test_read_examples_are_plain_and_planner_help_points_to_the_sequence(self) -> None:
        for line in docket_lines(SKILL):
            if line.split()[1] in {"status", "evidence", "diff", "limitation"}:
                with self.subTest(line=line):
                    self.assertNotIn("--json", line)
        self.assertIn("Start-up Sequence in `SKILL.md`", get_help_text("planner"))


if __name__ == "__main__":
    unittest.main()
