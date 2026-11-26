"""A parent agent hands tasks to independent agents and collects their answers."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


BIN = Path(os.environ.get("DOCKET_BIN") or Path(__file__).parents[1] / "bin/docket")
HOOK = BIN.parent.parent / "hooks/wake.sh"


class Spawns(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / ".docket").mkdir()
        self.env = {k: v for k, v in os.environ.items()
                    if not k.startswith(("DOCKET_", "CLAUDE_", "CODEX_", "OPENCODE"))}
        self.env["DOCKET_FEEDBACK_LOG"] = "off"
        self.env["XDG_STATE_HOME"] = str(self.root / "state")

    def cli(self, *args, ok=True, cmd="spawn"):
        result = subprocess.run([sys.executable, str(BIN), cmd, *args], cwd=self.root, env=self.env,
                                capture_output=True, text=True, timeout=15)
        if ok:
            self.assertEqual(0, result.returncode, result.stderr)
        return result

    def file(self, name, text):
        path = self.root / name
        path.write_text(text)
        return str(path)

    def start(self, *extra, agents=("alpha:codex:gpt-x", "beta:claude:sonnet")):
        args = ["S01", "--start", "--session", "parent", "--topic", "label data"]
        for spec in agents:
            args += ["--agent", spec]
        if not any(a.startswith("--brief") for a in extra):
            args += ["--message-file", self.file("brief.md", "Label rows 1-3 of data.csv.\n")]
        self.cli(*args, *extra)
        for spec in agents:
            name = spec.split(":")[0]
            if "--max-parallel" not in extra:
                self.cli("S01", "--join", "--as", name, "--session", f"S01-{name}")

    def answer(self, who, text, kind="--result", ok=True):
        return self.cli("S01", kind, "--as", who, "--session", f"S01-{who}", "--message", text, ok=ok)

    def parent_wakes(self):
        watched = self.cli("S01", "--watch", "--session", "parent", "--timeout", "0", ok=False)
        self.assertIn(watched.returncode, (0, 2), watched.stderr)
        return watched.returncode == 2, watched.stderr

    def test_agents_see_only_their_own_brief_and_messages(self):
        """Blindness: an agent's pickup and prompt never carry another agent's brief or answer."""
        self.start("--brief", "alpha=" + self.file("a.md", "Review the metrics proposal.\n"),
                   "--brief", "beta=" + self.file("b.md", "Annotate the sample data.\n"))
        prompt = self.cli("S01", "--prompt", "--as", "alpha").stdout
        self.assertIn("Review the metrics proposal.", prompt)
        self.assertNotIn("Annotate the sample data.", prompt)
        self.assertIn("docket spawn S01 --result --as alpha --session S01-alpha", prompt)
        self.answer("beta", "beta's private annotation")
        pickup = self.cli("S01", "--pickup", "--as", "alpha", "--session", "S01-alpha").stdout
        self.assertIn("Review the metrics proposal.", pickup)
        self.assertNotIn("Annotate the sample data.", pickup)
        self.assertNotIn("beta's private annotation", pickup)
        self.assertNotIn("beta:", pickup)

    def test_wake_each_wakes_the_parent_on_every_answer(self):
        self.start()
        self.assertFalse(self.parent_wakes()[0])
        self.answer("alpha", "1 spam 2 ham 3 ham")
        woke, notice = self.parent_wakes()
        self.assertTrue(woke)
        self.assertIn("alpha result; 1/2 agents answered", notice)
        self.assertIn("docket spawn S01 --pickup --as invoker --session parent", notice)
        self.assertNotIn("1 spam", notice, "a wake names the answer, never carries its text")
        picked = self.cli("S01", "--pickup", "--session", "parent").stdout
        self.assertIn("1 spam 2 ham 3 ham", picked)
        self.assertFalse(self.parent_wakes()[0], "a picked-up answer does not wake again")

    def test_wake_all_waits_for_every_answer_but_a_block_wakes_at_once(self):
        self.start("--wake", "all")
        self.answer("alpha", "1 spam 2 ham 3 ham")
        self.assertFalse(self.parent_wakes()[0])
        self.answer("beta", "data.csv is missing", kind="--blocked")
        woke, notice = self.parent_wakes()
        self.assertTrue(woke)
        self.assertIn("alpha result, beta blocked; 2/2 agents answered", notice)

        results = self.cli("S01", "--results").stdout
        self.assertIn("alpha: done", results)
        self.assertIn("beta: blocked", results)
        self.assertIn("1 spam 2 ham 3 ham", results)
        self.assertIn("data.csv is missing", results)

    def test_a_block_alone_wakes_the_parent_under_wake_all(self):
        self.start("--wake", "all")
        self.answer("beta", "data.csv is missing", kind="--blocked")
        woke, notice = self.parent_wakes()
        self.assertTrue(woke)
        self.assertIn("beta blocked; 1/2 agents answered", notice)

    def test_max_parallel_queues_agents_and_wakes_the_parent_to_launch_the_next(self):
        self.start("--wake", "all", "--max-parallel", "1",
                   agents=("alpha:codex:gpt-x", "beta:claude:sonnet", "gamma:agy:gemini"))
        view = json.loads(self.cli("S01", "--read", "--json").stdout)
        self.assertEqual(["alpha"], view["launchable"])
        self.cli("S01", "--join", "--as", "alpha", "--session", "S01-alpha")
        self.assertEqual([], json.loads(self.cli("S01", "--read", "--json").stdout)["launchable"])
        self.answer("alpha", "done")
        woke, notice = self.parent_wakes()
        self.assertTrue(woke, "a freed slot wakes the parent even under wake all")
        self.assertIn("launch next: beta", notice)

    def test_a_follow_up_reopens_one_agent_and_wakes_only_it(self):
        self.start()
        self.answer("alpha", "first answer")
        self.cli("S01", "--pickup", "--session", "parent")
        refused = self.answer("alpha", "second unprompted answer", ok=False)
        self.assertIn("already answered", refused.stderr)
        self.cli("S01", "--send", "--to", "alpha", "--session", "parent", "--message", "Row 2 looks wrong.")
        alpha = self.cli("S01", "--watch", "--as", "alpha", "--session", "S01-alpha", "--timeout", "0", ok=False)
        self.assertEqual(2, alpha.returncode, alpha.stderr)
        self.assertIn("follow-up 2 for alpha", alpha.stderr)
        beta = self.cli("S01", "--watch", "--as", "beta", "--session", "S01-beta", "--timeout", "0", ok=False)
        self.assertEqual(0, beta.returncode, beta.stderr)
        self.assertIn("Row 2 looks wrong.",
                      self.cli("S01", "--pickup", "--as", "alpha", "--session", "S01-alpha").stdout)
        self.answer("alpha", "corrected answer")
        refused = self.cli("S01", "--send", "--as", "alpha", "--to", "beta", "--session", "S01-alpha",
                           "--message", "hi", ok=False)
        self.assertIn("only the invoker", refused.stderr)

    def test_close_refuses_later_answers(self):
        self.start()
        self.cli("S01", "--close", "--session", "parent", "--message", "No longer needed.")
        refused = self.answer("alpha", "late", ok=False)
        self.assertIn("closed", refused.stderr)
        self.assertIn("S01  closed  0/2 answered  label data", self.cli("--list").stdout)

    def test_a_changed_brief_is_damaged_evidence(self):
        self.start()
        (self.root / ".docket/conversations/S01/briefs/alpha.md").write_text("Something else.\n")
        damaged = self.cli("S01", "--read", ok=False)
        self.assertIn("DAMAGED spawn brief", damaged.stderr)

    def test_spawns_and_discussions_stay_in_their_own_commands(self):
        self.start()
        refused = self.cli("S01", "--read", ok=False, cmd="discuss")
        self.assertIn("is a spawn; use `docket spawn S01`", refused.stderr)
        self.assertNotIn("S01", self.cli("--list", cmd="discuss").stdout)
        self.cli("C01", "--start", "--topic", "Topic", "--message", "Context", cmd="discuss")
        refused = self.cli("C01", "--read", ok=False)
        self.assertIn("is a discussion", refused.stderr)

    def test_start_refuses_an_agent_without_a_brief(self):
        refused = self.cli("S01", "--start", "--agent", "alpha:codex", "--agent", "beta:claude",
                           "--brief", "alpha=" + self.file("a.md", "Task.\n"), ok=False)
        self.assertIn("no brief for beta", refused.stderr)
        self.assertFalse((self.root / ".docket/conversations/S01/discussion.mdx").exists())

    def test_join_guidance_names_the_spawn_watch(self):
        self.start()
        joined = self.cli("S01", "--join", "--as", "alpha", "--session", "S01-alpha2", "--replace").stdout
        self.assertIn("docket spawn S01 --watch --as alpha --session S01-alpha2", joined)

    @unittest.skipUnless(Path("/proc/self/stat").is_file(), "native start identity requires Linux procfs")
    def test_native_parent_is_woken_by_the_stop_hook(self):
        """The parent starts the spawn inside its harness; the hook wakes it for an answer."""
        wrapper = self.root / "codex"
        wrapper.symlink_to(sys.executable)
        brief = self.file("brief.md", "Review the proposal.\n")
        script = '''
import os, subprocess, sys
binary, hook, brief = sys.argv[1:]
native = dict(os.environ)
clean = {k: v for k, v in native.items() if not k.startswith("CODEX_")}
def cli(args, env=native):
    p = subprocess.run([sys.executable, binary, 'spawn', 'S01', *args], env=env, capture_output=True, text=True)
    assert p.returncode == 0, p.stderr
cli(['--start', '--agent', 'alpha:claude:opus', '--message-file', brief])
cli(['--join', '--as', 'alpha', '--session', 'S01-alpha'], clean)
idle = subprocess.run(['bash', hook], env={**native, 'DOCKET_WATCH_TIMEOUT': '0'}, capture_output=True, text=True)
assert idle.returncode == 0, idle.stderr
cli(['--result', '--as', 'alpha', '--session', 'S01-alpha', '--message', 'Looks sound.'], clean)
wake = subprocess.run(['bash', hook], env={**native, 'DOCKET_WATCH_TIMEOUT': '0'}, capture_output=True, text=True)
assert wake.returncode == 2, (wake.returncode, wake.stderr)
assert 'alpha result; 1/1 agents answered' in wake.stderr, wake.stderr
print('parent woken')
'''
        result = subprocess.run([str(wrapper), "-c", script, str(BIN), str(HOOK), brief],
                                cwd=self.root, env={**self.env, "CODEX_THREAD_ID": "parent-session"},
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertIn("parent woken", result.stdout)


if __name__ == "__main__":
    unittest.main()
