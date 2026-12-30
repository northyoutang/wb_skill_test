"""Offline tests. No WorkBuddy UI, network or real conversation logs."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

from scheduler import CreditsExhausted, Scheduler, check_paid, concurrency_of, dispatch, run, NETWORK_ERROR

SOURCE = Path(__file__).resolve().parent
CONFIG = {"budget": 2000, "concurrency": 2, "times": 1, "allowPaid": False}


def job(key, attempt=1):
    return dict(id=key, attempt=attempt)


def row(key, done=False, error="", credits=0, attempt=1):
    return dict(id=key, attempt=attempt, done=done, error=error, credits=credits,
                count=int(done and not error), answer="ok" if done and not error else "")


def snapshot(rows, queue):
    return dict(tag="test", records=rows, remaining=queue)


class OfflineTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.state = self.root / "WB-active.json"

    def scheduler(self, n=2):
        return Scheduler(dict(CONFIG, concurrency=n), "test", self.state)

    def test_config(self):
        self.assertEqual(concurrency_of({}), 1)
        for value in (True, 0, -1, 2.1, "3", None):
            with self.assertRaises(ValueError):
                concurrency_of({"concurrency": value})
        self.assertEqual(concurrency_of({"concurrency": 3}), 3)

    def test_no_duplicate_before_ack_and_after_restart(self):
        self.scheduler().reserve(job("A"), False)
        s = self.scheduler()
        missing = snapshot([], [job("A"), job("B")])
        self.assertEqual(s.plan(missing, 5)[0], "wait")
        s.started["A"] -= 60
        with self.assertRaisesRegex(RuntimeError, "missing log"):
            s.plan(missing, 5)
        self.assertEqual(s.plan(snapshot([row("A")], [job("B")]), 5), ("send", job("B")))
        with self.assertRaisesRegex(RuntimeError, "missing log"):
            self.scheduler().plan(missing, 5)

    def test_timeout_search_once_recovers_without_a_new_send(self):
        s = self.scheduler()
        s.reserve(job("A"), True)
        s.started["A"] -= 60
        calls = []
        def recover():
            calls.append(True)
            return snapshot([row("A", True, credits=1)], [])
        reason = dispatch(s, 2, self.fail, lambda: None, self.fail, self.fail, self.fail,
                          snapshot([], [job("A")]), recover=recover)
        self.assertEqual(reason, "finished")
        self.assertEqual(calls, [True])
        self.assertFalse(self.scheduler().active)

    def test_empty_extended_search_preserves_reservation(self):
        s = self.scheduler()
        s.reserve(job("A"), True)
        s.started["A"] -= 60
        missing = snapshot([], [job("A")])
        before = self.state.read_bytes()
        with self.assertRaisesRegex(RuntimeError, "未重发"):
            dispatch(s, 2, self.fail, lambda: None, self.fail, self.fail, self.fail,
                     missing, recover=lambda: missing)
        self.assertEqual(before, self.state.read_bytes())

    def test_resize_and_drain(self):
        a, b, c = row("A"), row("B"), job("C")
        self.assertEqual(self.scheduler(2).plan(snapshot([a, b], [c]), 1)[0], "wait")
        self.assertEqual(self.scheduler(3).plan(snapshot([a, b], [c]), 1)[0], "send")
        s = self.scheduler(1)
        self.assertEqual(s.plan(snapshot([a, row("B", True)], [c]), 1)[0], "wait")
        finished = snapshot([row("A", True), row("B", True)], [c])
        self.assertEqual(s.plan(finished, 1), ("send", c))
        s.reserve(c, False)
        self.assertEqual(s.plan(snapshot(finished["records"]+[row("C")], []), 0)[0], "wait")
        self.assertEqual(s.plan(snapshot(finished["records"]+[row("C", True)], []), 0)[0], "done")

    def test_retry_does_not_block_other_jobs(self):
        s = self.scheduler()
        s.reserve(job("A"), False)
        failed = row("A", True, NETWORK_ERROR, None)
        retry = job("A", 2)
        failed_state = snapshot([failed], [retry, job("B")])
        self.assertEqual(s.plan(failed_state, 3), ("send", job("B")))
        s = self.scheduler()
        self.assertEqual(s.plan(snapshot([failed], [retry]), 2)[0], "wait")
        s.retry_at["A"] -= 31
        self.assertEqual(s.plan(failed_state, 3), ("send", retry))
        s.reserve(retry, False)
        self.assertEqual(s.plan(failed_state, 2)[0], "wait")
        self.assertEqual(s.plan(snapshot([failed,row("A", attempt=2)], [job("B")]), 1)[0], "send")

    def test_error_timeout_and_batch_checks(self):
        s = self.scheduler()
        s.reserve(job("A"), False)
        s.started["A"] -= 301
        with self.assertRaisesRegex(RuntimeError, "pending"):
            s.plan(snapshot([row("A")], [job("B")]), 3)
        with self.assertRaisesRegex(RuntimeError, "Batch changed"):
            Scheduler(CONFIG, "other", self.state)
        with self.assertRaisesRegex(RuntimeError, "A failed.*未自动重发"):
            s.plan(snapshot([row("A", True, "failed")], [job("B")]), 3)
        with self.assertRaisesRegex(RuntimeError, "repeated failure"):
            self.scheduler().plan(snapshot([], [job("B",5)]), 2)

    def test_settled_missing_call_is_retried_without_false_completion(self):
        s = self.scheduler()
        s.reserve(job("A"), True)
        missed = dict(row("A", True, credits=0.7), count=0, answer="", retryIncomplete=True)
        retry, other = job("A", 2), job("B")
        self.assertEqual(s.plan(snapshot([missed], [retry, other]), 3), ("send", other))
        s.retry_at["A"] -= 3
        self.assertEqual(s.plan(snapshot([missed], [retry]), 3), ("send", retry))
        unresolved = dict(snapshot([missed], []), incomplete=["A"])
        with self.assertRaisesRegex(RuntimeError, "尚未完成"):
            s.plan(unresolved, 3)
        self.assertEqual(s.plan(snapshot([missed], [job("A", 5), other]), 2), ("send", other))

    def test_paid_menu_can_still_require_a_credit_button(self):
        s = Scheduler(dict(CONFIG, hy41UseCreditsOnLimit=True),"test",self.state)
        s.reserve(job("A"), True, hy=True)
        refused = dict(row("A", True, "usage_limit_exceeded", None), quotaToken="cap")
        self.assertEqual(s.plan(snapshot([refused], [job("A", 2)]), 3), ("send", job("A", 2)))

    def test_budget_and_paid_settlement(self):
        check_paid([row("A", True, NETWORK_ERROR, None)], 2000)
        for bad in (row("A"), row("A", True, credits=None), row("A", True, credits=1900)):
            with self.assertRaises(RuntimeError):
                check_paid([bad], 2000)
        s = self.scheduler()
        with self.assertRaisesRegex(RuntimeError, "budget"):
            s.plan(snapshot([row("A", True, credits=2000)], [job("B")]), 1)
        s.reserve(job("A"), True)
        self.assertEqual(self.scheduler().plan(snapshot([row("A")], [job("B")]), 1)[0], "wait")
        with self.assertRaisesRegex(RuntimeError, "unsettled paid"):
            s.plan(snapshot([row("A", True, NETWORK_ERROR, None)], [job("B")]), 1)

    def test_credit_refusal_drains_late_completion_without_more_sends(self):
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(self.root)
        s = self.scheduler()
        s.reserve(job('A'), False)
        s.reserve(job('B'), False)
        refusal = dict(row('B',True,'credit_not_enough'),creditsExhausted=True)
        busy = snapshot([row('A'),refusal],[job('B',2),job('C')])
        settled = snapshot([row('A',True),refusal],busy['remaining'])
        responses = iter([busy,busy,settled])
        with patch('scheduler.time.sleep') as sleep:
            self.assertEqual(run(CONFIG, 3, lambda: next(responses), lambda: None,
                                 self.fail, self.fail, self.fail), 'credits')
            sleep.assert_called_once()
        self.assertFalse(self.scheduler().active)
        self.assertEqual(self.scheduler().plan(settled,1)[0],'send')

    def test_credit_dialog_and_manual_stop(self):
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(self.root)
        def dialog():
            raise CreditsExhausted('dialog')
        def manual():
            raise SystemExit()
        def refresh():
            return snapshot([], [job('A')])
        self.assertEqual(run(CONFIG, 2, refresh, dialog, self.fail, self.fail, self.fail), 'credits')
        with self.assertRaises(SystemExit):
            run(CONFIG, 2, refresh, manual, self.fail, self.fail, self.fail)

    def test_real_parser_serial(self):
        self.run_batch(1)

    def test_real_parser_two_slots(self):
        self.run_batch(2)

    def test_real_parser_three_slots(self):
        self.run_batch(3)

    def run_batch(self, slots):
        # Point the child process at a synthetic home and isolated script copies.
        for name in ("WB700.cjs", "WB-report.cjs", "skill-config.cjs"):
            shutil.copy(SOURCE / name, self.root / name)
        fixtures = [dict(name=f"Skill {i}", id=f"demo-{i}", input="Test") for i in range(7)]
        (self.root / "skills.json").write_text(json.dumps(fixtures), encoding="utf-8")
        config = dict(CONFIG, concurrency=slots)
        (self.root / "config.json").write_text(json.dumps(config), encoding="utf-8")
        (self.root / "WB700-reviewed.json").write_text("[]", encoding="utf-8")
        logs = self.root / time.strftime(".workbuddy/projects/demo-WorkBuddy-%Y-%m-%d-test")
        logs.mkdir(parents=True)
        env = dict(os.environ, USERPROFILE=str(self.root), HOME=str(self.root))
        home = subprocess.check_output(["node", "-p", "require('os').homedir()"], env=env)
        self.assertEqual(Path(home.decode().strip()), self.root)
        pending, sent, finished = {}, [], []
        busy_at_send = []
        delayed = set()

        def append(key, events):
            with (logs / (key+".jsonl")).open("a", encoding="utf-8") as f:
                for event in events:
                    f.write(json.dumps(event, ensure_ascii=False)+"\n")

        def refresh():
            output = subprocess.check_output(["node", "WB700.cjs", "--snapshot"],
                                             cwd=self.root, env=env)
            return json.loads(output)

        def send(task, reserve):
            reserve()
            key = task["id"]
            self.assertNotIn(key, sent)
            busy_at_send.append(list(pending))
            pending[key] = task
            sent.append(key)
            event = dict(type="message", role="user", timestamp=int(time.time()*1000),
                         content=[dict(text=task["prompt"])])
            append(key, [event])
            if len(sent) == 1:
                with (logs / (key+".jsonl")).open("a", encoding="utf-8") as f:
                    f.write('{"type":')
                delayed.add(key)

        polls = 0
        def tick(delay):
            nonlocal polls
            polls += 1
            self.assertLess(polls, 40, "scheduler stalled")
            if delay == 1 or (len(pending) < slots and len(sent) < 7):
                return
            key = list(pending)[-1]
            task = pending.pop(key)
            if key in delayed:
                with (logs / (key+".jsonl")).open("a", encoding="utf-8") as f:
                    f.write('"note"}\n')
            append(key, [
                dict(type="function_call", name="Skill", arguments=dict(skill=task["skill"]), callId="call"),
                dict(type="function_call_result", status="completed", id="receipt", callId="call",
                     output=dict(text="Base directory for this skill: C:/skills/"+task["skill"])),
                dict(type="message", role="assistant", content=[dict(text="ok")],
                     providerData=dict(rawUsage=dict(credit=0), model="test")),
                dict(type="acp-terminal-state", stopReason="end_turn")])
            finished.append(key)

        previous = Path.cwd()
        self.addCleanup(os.chdir, previous)
        os.chdir(self.root)
        with patch("scheduler.time.sleep", side_effect=tick):
            run(config, 7, refresh, lambda: None, lambda: True, lambda j, rows: 0, send)
        self.assertEqual(len(sent), 7)
        self.assertEqual(busy_at_send[slots-1], sent[:slots-1])
        self.assertEqual(max(map(len, busy_at_send)), slots-1)
        if slots == 1:
            self.assertEqual(finished, sent)
        else:
            self.assertEqual(finished[-1], sent[0])
        self.assertEqual(json.loads(self.state.read_text())["active"], {})
        report = (self.root / "进度.md").read_text(encoding="utf-8-sig")
        self.assertIn("0 条任务执行中", report)
        self.assertIn("已核验 7 次调用", report)


if __name__ == "__main__":
    unittest.main()
