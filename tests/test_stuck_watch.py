"""Two deploy watches sat still for days. Their fixes had reached the target hours before, but:
- a retry resumed a session Claude never wrote ("No conversation found"), the agent stayed in error, and its card sat in
  the backlog with nothing to pick it up;
- a hung process ("has not read its input") left its agent in error with no retry and no alert;
- the deploy card waited on a pipeline fix run whose next card nobody would start, so its own watch never ran again;
- its watch pattern named "status" before "result", but az prints a --query object's keys alphabetically, so the
  pattern could never match and the watch used up all its checks."""
import time
from unittest import mock

import agents
import workflows
from tests.helpers import TempCrewCase


class LostSessionAndFailures(TempCrewCase):
    def setUp(self):
        super().setUp()
        self.crew._kill_proc = lambda key, wait=False: None
        self.a = next(iter(self.crew.agents.values()))
        self.t = {"id": 5, "title": "Ship it", "col": "doing", "created": 1, "who": self.a["name"],
                  "sessions": {self.a["name"]: "gone-1234"}}
        self.crew.tasks.append(self.t)
        self.a.update(status="running", task=5, session="gone-1234")

    def fail(self, **d):
        with self.crew.lock:
            self.crew._on_event(self.a, {"type": "result", "subtype": "error_during_execution", "is_error": True,
                                         "total_cost_usd": 0, **d})

    def test_a_session_that_cannot_be_resumed_starts_again_fresh(self):
        self.crew.log(self.a, "sys", "No conversation found with session ID: gone-1234")
        self.fail()
        self.assertEqual((self.t["col"], self.t["who"]), ("backlog", self.a["name"]))
        self.assertNotIn(self.a["name"], self.t["sessions"])
        self.assertIsNone(self.a["session"])
        self.assertEqual(self.a["status"], "idle")
        self.assertFalse(self.t.get("hold"))
        self.assertTrue(self.crew._ready(self.t, self.a))  # picked up again at once, on a fresh session

    def test_the_lost_session_text_can_come_in_the_result(self):
        self.fail(errors=["No conversation found with session ID: gone-1234"])
        self.assertEqual(self.a["status"], "idle")
        self.assertTrue(self.crew._ready(self.t, self.a))

    def test_a_failure_with_no_retry_parks_the_card_and_frees_the_agent(self):
        self.fail(result="permission denied writing the worktree")
        self.assertEqual(self.t["col"], "backlog")
        self.assertTrue(self.t["hold"])
        self.assertEqual(self.a["status"], "idle")
        self.assertTrue(any(al["key"] == "retry:5" for al in self.crew.alerts if al.get("open", True)))
        self.assertFalse(self.crew._ready(self.t, self.a))  # waits for Resume, so it can't fail in a loop
        self.crew.act("resume", {"task": 5})
        self.assertTrue(self.crew._ready(self.t, self.a))

    def test_a_hung_process_is_retried(self):
        with self.crew.lock:
            self.crew._fail(self.a, "claude has not read its input for 15 s and was ended; its session is kept")
        self.assertEqual((self.t["col"], self.t["retries"]), ("backlog", 1))
        self.assertFalse(self.t.get("hold"))
        self.a["retry"]["at"] = 0
        with self.crew.lock:
            agents.health.tick_retries(self.crew)
        self.assertEqual(self.a["status"], "idle")


class StalledFixRun(TempCrewCase):
    def setUp(self):
        super().setUp()
        self.crew._save_config = lambda: None
        self.crew.config["workflows"] = [{"id": "w1", "name": "Deliver", "description": "", "output": {"kind": "board"}, "steps": [
            {"agent": "ops", "title": "Deployed: {input}", "details": "", "gate": "until", "every": 30, "checks": 96}]}]
        with self.crew.lock:
            run = self.crew._start_run(self.crew.config["workflows"][0], "Files into tmp", "", None)
        self.card = self.crew._task(run["tasks"][0])
        self.card.update(col="backlog", wait={"checks": 1, "wake": "failed", "next": 0, "probe": {
            "cmd": "az pipelines runs show --id 4402", "done": "succeeded", "fail": "failed", "since": 1.0, "seen": "x"}})
        self.fx = workflows.runs.find_run(self.crew, self.crew.act("pipeline_fix", {"task": self.card["id"]})["run"])
        self.first = self.crew._task(self.fx["tasks"][0])

    def tick(self):
        with self.crew.lock:
            workflows.fixes.tick(self.crew)

    def test_a_moving_fix_run_keeps_the_card_waiting(self):
        self.tick()
        self.assertEqual(self.fx["status"], "running")
        self.assertEqual(self.card["wait"]["fixing"], self.fx["id"])

    def test_a_fix_step_on_hold_stops_the_run_and_wakes_the_card(self):
        self.first.update(col="backlog", hold=True)
        self.tick()
        self.assertEqual(self.fx["status"], "stopped")
        self.assertIn("stalled", self.fx["note"])
        self.assertEqual(self.first["col"], "done")
        self.assertEqual(self.card["wait"]["wake"], "fix stopped")
        self.assertIn("stalled", workflows.runs.recheck_body(self.card, self.crew._until_step(self.card)))

    def test_a_fix_step_whose_agent_is_in_error_stops_the_run(self):
        self.first["col"] = "backlog"
        self.crew.agents[self.first["who"]]["status"] = "error"
        self.tick()
        self.assertEqual(self.fx["status"], "stopped")

    def test_a_fix_step_nobody_started_for_hours_stops_the_run(self):
        self.first.update(col="backlog", created=time.time() - workflows.fixes.STALL - 60)
        self.tick()
        self.assertEqual(self.fx["status"], "stopped")


class WatchPatternOrder(TempCrewCase):
    OUT = '{\n  "commit": "abc",\n  "id": 4470,\n  "result": "partiallySucceeded",\n  "status": "completed"\n}'

    def setUp(self):
        super().setUp()
        self.crew._save_config = lambda: None
        self.crew.config["workflows"] = [{"id": "w1", "name": "Deliver", "description": "", "output": {"kind": "board"}, "steps": [
            {"agent": "ops", "title": "Deployed: {input}", "details": "", "gate": "until", "every": 30, "checks": 96}]}]
        with self.crew.lock:
            run = self.crew._start_run(self.crew.config["workflows"][0], "Files into tmp", "", None)
        self.card = self.crew._task(run["tasks"][0])
        self.card.update(col="backlog", wait={"checks": 1, "probe": {
            "cmd": "az pipelines runs list --top 1", "since": time.time(), "fail": '"result": "failed"',
            "done": '"status": "completed",[\\s\\S]*"result": "(succeeded|partiallySucceeded)"'}})

    def probe(self, out):
        with mock.patch.object(workflows.probe, "run", lambda argv, cwd: (out, True)):
            workflows.probe._probe(self.crew, self.card)

    def test_keys_in_an_order_the_output_never_has_wake_the_agent_once(self):
        self.probe(self.OUT)
        w = self.card["wait"]
        self.assertIn("can never match", w["wake"])
        self.assertIn("status, result", w["wake"])
        self.assertIn("can never match", workflows.runs.recheck_body(self.card, self.crew._until_step(self.card)))
        w.pop("wake")
        self.probe(self.OUT.replace("4470", "4471"))
        self.assertNotIn("wake", w)  # said once

    def test_a_pattern_in_the_output_order_is_fine(self):
        self.card["wait"]["probe"]["done"] = '"result": "(succeeded|partiallySucceeded)",[\\s\\S]*"status": "completed"'
        self.probe(self.OUT)
        self.assertEqual(self.card["wait"]["wake"], "done matched")

    def test_patterns_without_keys_are_left_alone(self):
        self.assertIsNone(workflows.probe.order_clash("completed", self.OUT))
        self.assertIsNone(workflows.probe.order_clash('"result": "failed"', self.OUT))
        self.assertIsNone(workflows.probe.order_clash('"status": "x",[\\s\\S]*"nope": 1', self.OUT))
