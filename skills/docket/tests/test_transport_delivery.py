"""D1/D2/D5: 2-role never launches builders, receipts gate pickup, and the planner hears about silent panes once."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import unittest

from _gate_support import GitProjectCase, add_frozen
from docket_cli.conductor import Conductor
from docket_cli.errors import NotFoundError
from docket_cli.herdr import HerdrClient, deliver_to_session
from docket_cli.wakes import ack_pickup, register_session_hook


class FakeHerdr:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.status: dict[str, str] = {}
        self.default = "idle"
        self.alias_pane: dict[str, str] = {}
        self.missing: set[str] = set()
        self.panes = 10

    def __call__(self, argv: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(argv))
        args = argv[1:]
        out: dict = {"ok": True}
        if args[:2] == ["agent", "get"]:
            if args[2] in self.missing:
                err = json.dumps({"error": {"code": "agent_not_found", "message": "gone"}})
                return subprocess.CompletedProcess(argv, 1, "", err)
            out = {"agent": {"agent": args[2], "agent_status": self.status.get(args[2], self.default)}}
            if ":" in args[2] or args[2] in self.alias_pane:
                out["agent"]["pane_id"] = self.alias_pane.get(args[2], args[2])
        elif args[:2] == ["pane", "split"]:
            self.panes += 1
            out = {"pane": {"pane_id": f"w1:p{self.panes}"}}
        elif args[:2] == ["tab", "list"]:
            out = {"tabs": []}
        elif args[:2] == ["tab", "create"]:
            out = {"tab": {"tab_id": "t1"}, "root_pane": {"pane_id": "w1:p0"}}
        return subprocess.CompletedProcess(argv, 0, json.dumps({"result": out}), "")

    def launches(self) -> list[list[str]]:
        return [c for c in self.calls if c[1:3] in (["agent", "start"], ["pane", "split"])]

    def prompts(self) -> list[tuple[str, str]]:
        return [(c[3], c[4]) for c in self.calls if c[1:3] == ["agent", "prompt"]]


class TransportTests(GitProjectCase):
    def setUp(self) -> None:
        super().setUp()
        self.fake = FakeHerdr()
        self.hooks = Path(self._tmp.name) / "hooks"

    def _conductor(self, **kw: object) -> Conductor:
        return Conductor(self.store, HerdrClient(self.repo, runner=self.fake), state_dir=self.hooks, **kw)

    def _events(self, event_type: str) -> list[dict]:
        with self.store.read_tx() as conn:
            return [json.loads(r[0]) for r in conn.execute("SELECT payload_json FROM events WHERE event_type = ?", (event_type,))]

    def _session(self, rid: str, role: str) -> dict:
        with self.store.read_tx() as conn:
            return dict(conn.execute(
                "SELECT * FROM sessions WHERE workflow_id = ? AND role = ? ORDER BY created_at DESC LIMIT 1", (rid, role)
            ).fetchone())

    def test_two_role_builder_is_never_launched_and_routes_to_a_late_planner(self) -> None:
        rid = self.engine.create_run("planner", title="t", goal="g", planner_harness="claude")["run_id"]
        add_frozen(self.engine, rid, "M1")
        cond = self._conductor()
        first = cond.step(after_event_id=0)
        unbound = [b for b in first["blocked"] if b.get("code") == "PLANNER_PANE_UNBOUND"]
        self.assertEqual(len(unbound), 1)
        second = cond.step(after_event_id=first["cursor"])
        self.assertEqual([b for b in second["blocked"] if b.get("code") == "PLANNER_PANE_UNBOUND"], [])
        self.assertEqual(self.fake.launches(), [])

        register_session_hook(self.store, role="planner", run_id=rid, pane_id="w1:p5", state_dir=self.hooks)
        cond.step(after_event_id=second["cursor"])
        self.assertEqual(self._session(rid, "builder")["pane_id"], "w1:p5")
        self.assertTrue(any("# Builder Task: M1" in text for _, text in self.fake.prompts()))
        self.assertEqual(self.fake.launches(), [])

    def test_receipts_by_event_and_receipt_line(self) -> None:
        rid = self.engine.create_run("planner", title="t", goal="g")["run_id"]
        ses = register_session_hook(self.store, role="planner", run_id=rid, pane_id="w1:p1", state_dir=self.hooks)
        ev = self.engine.add_milestone("planner", rid, code="M1", title="m", depends_on=[])["event_id"]
        self.fake.default = "working"
        dlv = deliver_to_session(self.store, HerdrClient(self.repo, runner=self.fake), event_id=ev,
                                 session_id=ses["session_id"], payload_text="hi")
        self.assertEqual(dlv["status"], "sent")
        with self.assertRaises(NotFoundError):
            ack_pickup(self.store, event_id=ev, session_id=ses["session_id"], generation=2)
        with self.store.read_tx() as conn:
            self.assertEqual(conn.execute("SELECT status FROM deliveries").fetchone()[0], "sent")
        ack = ack_pickup(self.store, event_id=ev, session_id=ses["session_id"], generation=1)
        self.assertEqual((ack["delivery_id"], ack["status"]), (dlv["delivery_id"], "picked_up"))
        self.assertEqual(ack_pickup(self.store, delivery_id=dlv["delivery_id"], session_id=ses["session_id"],
                                    generation=1)["status"], "picked_up")

        cond = self._conductor()
        with self.store.read_tx() as conn:
            ev_row = dict(conn.execute("SELECT * FROM events WHERE event_id = ?", (ev,)).fetchone())
            ses_row = conn.execute("SELECT * FROM sessions WHERE session_id = ?", (ses["session_id"],)).fetchone()
        ev_row["payload"] = json.loads(ev_row["payload_json"])
        text = cond._build_event_prompt(ev_row, ses_row).rstrip()
        self.assertTrue(text.endswith(f"ack-pickup --event {ev} --session {ses['session_id']} --generation 1`"))

    def test_unacknowledged_delivery_wakes_the_planner_once(self) -> None:
        rid = self.engine.create_run("planner", title="t", goal="g", role_mode="3-role")["run_id"]
        add_frozen(self.engine, rid, "M1", builder_harness="opencode")
        builder = self._session(rid, "builder")
        with self.store.write_tx() as conn:
            conn.execute("UPDATE sessions SET pane_id = 'w1:p7', status = 'active' WHERE session_id = ?", (builder["session_id"],))
        cond = self._conductor(nudge_backoff_s=0.0, max_nudge_attempts=1)
        self.fake.default = "working"
        cond.step(after_event_id=0)
        self.assertEqual(len(self._events("delivery.unconfirmed")), 1)
        alert = self._events("delivery.unconfirmed")[0]
        self.assertEqual((alert["subject_session"], alert["pane_id"]), (builder["session_id"], "w1:p7"))
        self.assertNotIn("session_id", alert)
        cond.step(after_event_id=0)
        self.assertEqual(len(self._events("delivery.unconfirmed")), 1)

    def test_receipt_prevents_the_unconfirmed_alert(self) -> None:
        rid = self.engine.create_run("planner", title="t", goal="g", role_mode="3-role")["run_id"]
        add_frozen(self.engine, rid, "M1", builder_harness="opencode")
        builder = self._session(rid, "builder")
        with self.store.write_tx() as conn:
            conn.execute("UPDATE sessions SET pane_id = 'w1:p7', status = 'active' WHERE session_id = ?", (builder["session_id"],))
        cond = self._conductor(nudge_backoff_s=3600.0, max_nudge_attempts=1)
        cond.step(after_event_id=0)
        with self.store.read_tx() as conn:
            ev = conn.execute("SELECT event_id FROM deliveries").fetchone()[0]
        ack_pickup(self.store, event_id=ev, session_id=builder["session_id"], generation=1)
        cond.nudge_backoff_s = 0.0
        cond.step(after_event_id=0)
        self.assertEqual(self._events("delivery.unconfirmed"), [])

    def _three_role_builder(self) -> tuple[str, dict, Conductor]:
        rid = self.engine.create_run("planner", title="t", goal="g", role_mode="3-role")["run_id"]
        add_frozen(self.engine, rid, "M1", builder_harness="opencode")
        builder = self._session(rid, "builder")
        with self.store.write_tx() as conn:
            conn.execute("UPDATE sessions SET pane_id = 'w1:p7', status = 'active' WHERE session_id = ?", (builder["session_id"],))
        cond = self._conductor(idle_alert_s=0.0, nudge_backoff_s=3600.0)
        self.fake.default = "working"
        cond.step(after_event_id=0)
        with self.store.read_tx() as conn:
            ev = conn.execute("SELECT event_id FROM deliveries").fetchone()[0]
        ack_pickup(self.store, event_id=ev, session_id=builder["session_id"], generation=1)
        return rid, builder, cond

    def test_idle_builder_alert_once_and_never_while_busy(self) -> None:
        rid, builder, cond = self._three_role_builder()
        cond.step(after_event_id=0)
        self.assertEqual(self._events("builder.idle"), [])
        self.fake.default = "idle"
        cond.step(after_event_id=0)
        cond.step(after_event_id=0)
        alerts = self._events("builder.idle")
        self.assertEqual(len(alerts), 1)
        self.assertEqual((alerts[0]["subject_session"], alerts[0]["work_round"]), (builder["session_id"], 1))

    def test_idle_alert_skips_questions_submissions_and_two_role(self) -> None:
        rid, builder, cond = self._three_role_builder()
        res = self.engine.submit_round("builder", rid, "M1", summary="stuck", blocked=True)
        self.fake.default = "idle"
        cond.step(after_event_id=0)
        self.assertEqual(self._events("builder.idle"), [])
        self.engine.answer_question("human", rid, res["question_code"], choice="resume")
        self.engine.submit_round("builder", rid, "M1", summary="done")
        cond.step(after_event_id=0)
        self.assertEqual(self._events("builder.idle"), [])

        two = self.engine.create_run("planner", title="t", goal="g")["run_id"]
        register_session_hook(self.store, role="planner", run_id=two, pane_id="w1:p9", state_dir=self.hooks)
        add_frozen(self.engine, two, "M1")
        cond.step(after_event_id=0)
        self.assertEqual(self._events("builder.idle"), [])

    def test_correction_round_alerts_only_after_its_pickup(self) -> None:
        rid, builder, cond = self._three_role_builder()
        self.fake.default = "idle"
        cond.step(after_event_id=0)
        sub = self.engine.submit_round("builder", rid, "M1", summary="s")
        dec = self.engine.decide_round("reviewer", rid, "M1", verdict="changes_requested", summary="s", probe_note="p",
                                       expected_revision=sub["revision"],
                                       findings=[{"bucket": "in_scope_defect", "criterion_id": "A1", "title": "t",
                                                  "observation": "o", "scenario": "s", "impact": "i"}])
        cond.step(after_event_id=0)
        self.assertEqual([a["work_round"] for a in self._events("builder.idle")], [1])
        ack_pickup(self.store, event_id=dec["event_id"], session_id=builder["session_id"], generation=1)
        cond.step(after_event_id=0)
        self.assertEqual([a["work_round"] for a in self._events("builder.idle")], [1, 2])

    def test_bound_two_role_alias_follows_a_rebound_planner(self) -> None:
        rid = self.engine.create_run("planner", title="t", goal="g", planner_harness="claude")["run_id"]
        register_session_hook(self.store, role="planner", run_id=rid, pane_id="w1:p5", state_dir=self.hooks)
        add_frozen(self.engine, rid, "M1")
        self.assertEqual(self._session(rid, "builder")["pane_id"], "w1:p5")
        register_session_hook(self.store, role="planner", run_id=rid, pane_id="w1:p6", state_dir=self.hooks)
        self._conductor().step(after_event_id=0)
        self.assertEqual(self._session(rid, "builder")["pane_id"], "w1:p6")
        self.assertEqual(self.fake.launches(), [])

    def test_finished_work_and_planner_deliveries(self) -> None:
        rid = self.engine.create_run("planner", title="t", goal="g", role_mode="3-role")["run_id"]
        add_frozen(self.engine, rid, "M1", builder_harness="opencode")
        builder = self._session(rid, "builder")
        with self.store.write_tx() as conn:
            conn.execute("UPDATE sessions SET pane_id = 'w1:p7', status = 'active' WHERE session_id = ?", (builder["session_id"],))
        cond = self._conductor(nudge_backoff_s=3600.0, max_nudge_attempts=1)
        self.fake.default = "working"
        cond.step(after_event_id=0)
        with self.store.write_tx() as conn:
            conn.execute("UPDATE milestones SET status = 'cancelled' WHERE run_id = ?", (rid,))
        cond.nudge_backoff_s = 0.0
        cond.step(after_event_id=0)
        self.assertEqual(self._events("delivery.unconfirmed"), [])

        planner_run = self.engine.create_run("planner", title="t", goal="g")["run_id"]
        ses = register_session_hook(self.store, role="planner", run_id=planner_run, pane_id="w1:p8", state_dir=self.hooks)
        ev = self.engine.add_milestone("planner", planner_run, code="M1", title="m", depends_on=[])["event_id"]
        deliver_to_session(self.store, HerdrClient(self.repo, runner=self.fake), event_id=ev,
                           session_id=ses["session_id"], payload_text="hi", max_attempts=1)
        with self.store.write_tx() as conn:
            conn.execute("UPDATE deliveries SET last_nudge_at = '2000-01-01T00:00:00Z' WHERE event_id = ?", (ev,))
        cond.step(after_event_id=10**6)
        self.assertEqual([a["subject_session"] for a in self._events("delivery.unconfirmed")], [ses["session_id"]])

    def test_critique_is_its_own_receipt(self) -> None:
        from _gate_support import rows

        rid = self.engine.create_run("planner", title="t", goal="g", role_mode="3-role")["run_id"]
        self.engine.add_milestone("planner", rid, code="M1", title="m")
        risky = rows()
        risky[0]["trigger_facts"]["shared_durable_state"] = {"answer": "yes", "citation": "c"}
        self.engine.draft_contract("planner", rid, "M1", summary="s", boundary_rows=risky,
                                   criteria=[{"criterion_id": "A1", "kind": "feature", "description": "d", "boundary_check": "b"}])
        reviewer = self._session(rid, "reviewer")
        with self.store.write_tx() as conn:
            conn.execute("UPDATE sessions SET pane_id = 'w1:p9', status = 'active' WHERE session_id = ?", (reviewer["session_id"],))
        cond = self._conductor(nudge_backoff_s=3600.0, max_nudge_attempts=1)
        self.fake.default = "working"
        cond.step(after_event_id=0)
        self.engine.record_critique("reviewer", rid, "M1", notes="fine")
        cond.nudge_backoff_s = 0.0
        with self.store.read_tx() as conn:
            self.assertEqual({r[0] for r in conn.execute("SELECT status FROM deliveries")}, {"picked_up"})
        cond.step(after_event_id=0)
        self.assertEqual(self._events("delivery.unconfirmed"), [])

    def test_stop_hook_respects_the_attempt_cap_and_old_payloads_get_receipts(self) -> None:
        from docket_cli.wakes import DELIVERY_ATTEMPT_CAP, watch_for_wake

        rid = self.engine.create_run("planner", title="t", goal="g", role_mode="3-role")["run_id"]
        add_frozen(self.engine, rid, "M1", builder_harness="opencode")
        builder = self._session(rid, "builder")
        with self.store.write_tx() as conn:
            conn.execute("UPDATE sessions SET pane_id = 'w1:p7', status = 'active' WHERE session_id = ?", (builder["session_id"],))
        self.fake.default = "working"
        self._conductor(nudge_backoff_s=3600.0).step(after_event_id=0)
        with self.store.write_tx() as conn:
            conn.execute("UPDATE deliveries SET attempt = ?", (DELIVERY_ATTEMPT_CAP,))
        code, _ = watch_for_wake(self.store, session_id=builder["session_id"], after_event_id=0, timeout=0.05)
        self.assertEqual(code, 0)
        with self.store.read_tx() as conn:
            self.assertEqual(conn.execute("SELECT method, attempt FROM deliveries").fetchone()[:], ("herdr_prompt", DELIVERY_ATTEMPT_CAP))

        old_sha = self.store.put_blob("pre-D prompt without a receipt")
        with self.store.write_tx() as conn:
            conn.execute("UPDATE deliveries SET attempt = 1, payload_blob_sha256 = ?, last_nudge_at = '2000-01-01T00:00:00Z'",
                         (old_sha,))
        self.fake.default = "idle"
        self.fake.calls.clear()
        self._conductor(nudge_backoff_s=1.0).step(after_event_id=10**6)
        self.assertTrue(any("pre-D prompt" in text and "ack-pickup --event" in text for _, text in self.fake.prompts()))

    def test_replayed_create_never_registers_on_a_cancelled_run(self) -> None:
        import os
        import sys

        from _gate_support import SKILL_DIR
        from docket_cli.errors import ConflictError

        base = [sys.executable, str(SKILL_DIR / "bin" / "docket"), "--project", str(self.repo), "--json", "run", "create",
                "--title", "t", "--goal", "g", "--request-id", "req_create_once"]
        env = {k: v for k, v in os.environ.items() if k != "HERDR_PANE_ID"}
        rid = json.loads(subprocess.run(base, env=env, capture_output=True, text=True, check=True).stdout)["run_id"]
        self.engine.cancel_run("human", rid, user_instruction="stop")
        replay = subprocess.run(base, env={**env, "HERDR_PANE_ID": "w1:p3"}, capture_output=True, text=True, check=True)
        self.assertEqual(json.loads(replay.stdout)["run_id"], rid)
        with self.store.read_tx() as conn:
            self.assertIsNone(conn.execute("SELECT 1 FROM sessions WHERE workflow_id = ? AND role = 'planner'", (rid,)).fetchone())
        with self.assertRaises(ConflictError):
            register_session_hook(self.store, role="planner", run_id=rid, pane_id="w1:p3", state_dir=self.hooks)

    def test_resumed_work_needs_its_own_pickup_and_the_builder_pane(self) -> None:
        rid, builder, cond = self._three_role_builder()
        res = self.engine.submit_round("builder", rid, "M1", summary="stuck", blocked=True)
        ans = self.engine.answer_question("human", rid, res["question_code"], choice="resume")
        self.fake.default = "idle"
        cond.step(after_event_id=0)
        self.assertEqual(self._events("builder.idle"), [])
        ack_pickup(self.store, event_id=ans["event_id"], session_id=builder["session_id"], generation=1)
        alias = self._session(rid, "builder")["herdr_name"]
        self.fake.alias_pane[alias] = "w1:p99"
        self.fake.status["w1:p7"] = "working"
        cond.step(after_event_id=0)
        self.assertEqual(self._events("builder.idle"), [])
        self.fake.status["w1:p7"] = "idle"
        cond.step(after_event_id=0)
        self.assertEqual(len(self._events("builder.idle")), 1)

    def test_vanished_planner_pane_is_reported_once(self) -> None:
        rid = self.engine.create_run("planner", title="t", goal="g", planner_harness="claude")["run_id"]
        planner = register_session_hook(self.store, role="planner", run_id=rid, pane_id="w1:p5", state_dir=self.hooks)
        add_frozen(self.engine, rid, "M1")
        with self.store.read_tx() as conn:
            alias = conn.execute("SELECT herdr_name FROM sessions WHERE session_id = ?", (planner["session_id"],)).fetchone()[0]
        self.fake.missing |= {"w1:p5", alias}
        cond = self._conductor(nudge_backoff_s=0.0)
        reports = []
        for _ in range(3):
            res = cond.step(after_event_id=0)
            reports += [b for b in res["blocked"] if b.get("code") == "PLANNER_PANE_UNBOUND"]
        self.assertEqual(len(reports), 1)
        self.assertEqual(self.fake.launches(), [])

    def test_stop_hook_uses_the_published_cap_and_records_its_send(self) -> None:
        from docket_cli.wakes import watch_for_wake

        rid = self.engine.create_run("planner", title="t", goal="g", role_mode="3-role")["run_id"]
        add_frozen(self.engine, rid, "M1", builder_harness="opencode")
        builder = self._session(rid, "builder")
        with self.store.write_tx() as conn:
            conn.execute("UPDATE sessions SET pane_id = 'w1:p7', status = 'active' WHERE session_id = ?", (builder["session_id"],))
        self.fake.default = "working"
        self._conductor(nudge_backoff_s=3600.0, max_nudge_attempts=5).step(after_event_id=0)
        with self.store.write_tx() as conn:
            conn.execute("UPDATE deliveries SET attempt = 3, last_nudge_at = '2000-01-01T00:00:00Z'")
        code, _ = watch_for_wake(self.store, session_id=builder["session_id"], after_event_id=0, timeout=0.05)
        self.assertNotEqual(code, 0)
        with self.store.read_tx() as conn:
            attempt, last = conn.execute("SELECT attempt, last_nudge_at FROM deliveries").fetchone()
        self.assertEqual(attempt, 4)
        self.assertNotEqual(last, "2000-01-01T00:00:00Z")

    def test_receipt_is_matched_as_the_footer(self) -> None:
        rid = self.engine.create_run("planner", title="t", goal="g")["run_id"]
        ses = register_session_hook(self.store, role="planner", run_id=rid, pane_id="w1:p1", state_dir=self.hooks)
        with self.store.read_tx() as conn:
            ses_row = conn.execute("SELECT * FROM sessions WHERE session_id = ?", (ses["session_id"],)).fetchone()
        cond = self._conductor()
        body = "Earlier output mentioned ack-pickup --event 9 somewhere."
        once = cond._with_receipt(body, 12, ses_row)
        self.assertTrue(once.rstrip().endswith(f"--event 12 --session {ses['session_id']} --generation 1`"))
        self.assertEqual(cond._with_receipt(once, 12, ses_row), once)

    def test_create_replay_returns_the_recorded_result(self) -> None:
        import os
        import sys

        from _gate_support import SKILL_DIR

        base = [sys.executable, str(SKILL_DIR / "bin" / "docket"), "--project", str(self.repo), "--json", "run", "create",
                "--title", "t", "--goal", "g", "--request-id", "req_create_pane"]
        env = {**os.environ, "HERDR_PANE_ID": "w1:p4"}
        first = json.loads(subprocess.run(base, env=env, capture_output=True, text=True, check=True).stdout)
        register_session_hook(self.store, role="planner", run_id=first["run_id"], pane_id="w1:p8", state_dir=self.hooks)
        again = json.loads(subprocess.run(base, env=env, capture_output=True, text=True, check=True).stdout)
        self.assertEqual(first, again)
        self.assertNotIn("planner_session", first)
        self.assertEqual(self._session(first["run_id"], "planner")["pane_id"], "w1:p8")

    def test_amendment_in_the_same_round_restarts_the_idle_clock(self) -> None:
        from _gate_support import rows

        rid, builder, cond = self._three_role_builder()
        cond.idle_alert_s = 3600.0
        self.fake.default = "idle"
        cond.step(after_event_id=0)
        with self.store.write_tx() as conn:
            conn.execute("UPDATE schema_meta SET value = '0' WHERE key LIKE 'builder_idle_since:%'")
        amended = self.engine.amend_contract(
            "human", rid, "M1", summary="s2", reason="scope", boundary_rows=rows(),
            criteria=[{"criterion_id": "A1", "kind": "feature", "description": "d2", "boundary_check": "b"}],
            user_instruction="amend",
        )
        cond.step(after_event_id=0)
        ack_pickup(self.store, event_id=amended["event_id"], session_id=builder["session_id"], generation=1)
        cond.step(after_event_id=0)
        self.assertEqual(self._events("builder.idle"), [])
        with self.store.write_tx() as conn:
            conn.execute("UPDATE schema_meta SET value = '0' WHERE key LIKE 'builder_idle_since:%'")
        cond.step(after_event_id=0)
        self.assertEqual(len(self._events("builder.idle")), 1)

    def test_capped_delivery_does_not_mask_newer_work(self) -> None:
        from _gate_support import rows
        from docket_cli.wakes import watch_for_wake

        rid = self.engine.create_run("planner", title="t", goal="g", role_mode="3-role")["run_id"]
        add_frozen(self.engine, rid, "M1", builder_harness="opencode")
        builder = self._session(rid, "builder")
        with self.store.write_tx() as conn:
            conn.execute("UPDATE sessions SET pane_id = 'w1:p7', status = 'active' WHERE session_id = ?", (builder["session_id"],))
        self.fake.default = "working"
        self._conductor(nudge_backoff_s=3600.0, max_nudge_attempts=2).step(after_event_id=0)
        with self.store.write_tx() as conn:
            conn.execute("UPDATE deliveries SET attempt = 2")
        amended = self.engine.amend_contract(
            "human", rid, "M1", summary="s2", reason="scope", boundary_rows=rows(),
            criteria=[{"criterion_id": "A1", "kind": "feature", "description": "d2", "boundary_check": "b"}],
            user_instruction="amend",
        )
        code, info = watch_for_wake(self.store, session_id=builder["session_id"], after_event_id=0, timeout=0.05)
        self.assertNotEqual(code, 0)
        self.assertIn(f"event={amended['event_id']}", json.dumps(info))

    def test_builder_prompt_names_the_question_command(self) -> None:
        from docket_cli.prompts import render_builder_prompt

        rid = self.engine.create_run("planner", title="t", goal="g")["run_id"]
        add_frozen(self.engine, rid, "M1")
        self.assertIn("opens a blocked escalation for the planner", render_builder_prompt(self.engine, rid, "M1"))


if __name__ == "__main__":
    unittest.main()
