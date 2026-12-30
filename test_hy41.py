"""Offline UI and scheduling tests for WorkBuddy's Hy4.1 flash limit banner."""
import contextlib
import io
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from scheduler import Scheduler, check_paid, dispatch
from test_dispatch import FakeBuddy, item
from wb_dispatch import TaskUI, CREDIT_BUTTON, CREDIT_HINT, credit_button


class LimitBuddy(FakeBuddy):
    def __init__(self):
        super().__init__()
        self.model = "Hy4.1 flash"
        self.offer = True
        self.credits = 0
        self.auto = 0
        self.interrupted = True
        self.deadline = "2099-12-30 21:31:21"
        self.job["prompt"] = "【QA-000】【CXA-001】batch 仅聊天"
        self.button_name = CREDIT_HINT + " " + CREDIT_BUTTON

    def credit(self):
        self.credits += 1
        self.offer = False

    def switch(self):
        self.auto += 1

    def read(self):
        page = super().read()
        if self.offer:
            text = "您使用 Hy4.1 flash 模型的免费额度已超出频率限制，可在 " + self.deadline + " 重置后继续使用。"
            page["TextControl"].append((text, item(text)))
            page["ButtonControl"].append((self.button_name, item(self.button_name, self.credit)))
            page["ButtonControl"].append(("切换 Auto", item("切换 Auto", self.switch)))
        if self.interrupted:
            page["TextControl"].append((self.job["prompt"], item(self.job["prompt"])))
        return page


def refusal(job):
    return dict(id=job["id"], attempt=1, input=job["prompt"], done=True, count=0,
                credits=None, error="usage_limit_exceeded", quotaToken="failed-terminal",
                quotaResetAt=int((time.time()+500)*1000), answer="")


class CreditTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name)/"WB-active.json"
        self.buddy = LimitBuddy()
        self.cfg = dict(budget=2000, hy41UseCreditsOnLimit=True, allowPaid=False, concurrency=10)
        self.ui = TaskUI(None, self.cfg, lambda: None)
        self.ui.reader = self.buddy
        self.ui.key = self.buddy.press
        self.ui.type_text = self.buddy.type
        self.job = self.buddy.job
        self.failed = refusal(self.job)
        self.retry = dict(self.job,attempt=2)

    def scheduler(self):
        return Scheduler(self.cfg, "batch", self.path)

    def test_live_label_and_one_click_for_each_new_turn_then_reset(self):
        self.buddy.interrupted = False
        for step in range(3):
            self.buddy.offer = True
            rate = self.ui.prepare(self.job, [])
            self.assertTrue(rate)
            self.ui.send(self.job, lambda: None)
            self.assertEqual(self.buddy.credits, step+1)
            self.buddy.button_name = CREDIT_BUTTON
        self.ui.quota_until = time.time()-1
        self.assertFalse(self.ui.prepare(self.job, []))
        self.ui.send(self.job, lambda: None)
        self.assertEqual((self.buddy.sent,self.buddy.credits,self.buddy.auto),(4,3,0))

    def test_expired_banner_disappears_while_new_task_loads(self):
        self.buddy.interrupted = False
        self.buddy.deadline = "2025-01-01 00:00:00"
        stale = self.buddy.read()
        self.buddy.offer = False
        self.assertFalse(self.ui.choose(stale, []))
        self.assertEqual((self.buddy.menus, self.buddy.credits, self.buddy.auto), (1, 0, 0))

    def test_deadline_during_confirmation_does_not_charge_or_reserve(self):
        button = self.ui._offer(self.buddy.read())
        reserve = Mock()
        self.ui.quota_until = time.time() - 1
        with self.assertRaisesRegex(RuntimeError, "重置时间"):
            self.ui._click_credit(button, reserve)
        reserve.assert_not_called()
        self.assertEqual(self.buddy.credits, 0)

    def test_wrong_model_disabled_unrelated_or_stale(self):
        self.buddy.model = "另一模型"
        with self.assertRaisesRegex(RuntimeError,"模型"):
            self.ui.choose(self.buddy.read(),[])
        self.buddy.model = "Hy4.1 flash"
        self.ui.hy_credits = False
        with self.assertRaisesRegex(RuntimeError,"未启用"):
            self.ui.choose(self.buddy.read(),[])
        self.ui.hy_credits = True
        self.buddy.button_name = "其他操作 " + CREDIT_BUTTON
        self.assertIsNone(credit_button(self.buddy.read()))
        self.buddy.button_name = CREDIT_BUTTON
        self.buddy.deadline = "2025-01-01 00:00:00"
        self.assertIsNone(self.ui._offer(self.buddy.read()))
        self.assertFalse(self.ui._same_turn(self.buddy.read(),dict(self.job,prompt="【CXB-003】abc test"),self.failed))
        self.assertFalse(self.ui.continue_quota(self.retry,dict(self.failed,quotaResetAt=1),[],self.fail))
        self.assertEqual((self.buddy.credits,self.buddy.auto),(0,0))

    def test_hy_paid_menu_after_first_confirmation_and_free_reset(self):
        self.buddy.interrupted = self.buddy.offer = False
        self.buddy.label = "Hy4.1 flash new 0.03x"
        self.assertEqual(str(self.ui.prepare(self.job, [])), "0.03")
        self.ui.send(self.job, lambda: None)
        self.assertEqual((self.buddy.sent,self.buddy.credits,self.buddy.auto),(1,0,0))
        self.assertIsNone(self.ui.prepare(self.job, [dict(done=False)]))
        for label in ("Hy4 0.29x", "Hy4.1 flash Pro 0.01x", "其他 0.01x"):
            self.buddy.label = label
            with self.assertRaisesRegex(RuntimeError, "禁止付费"):
                self.ui.prepare(self.job, [])
        self.buddy.label = "Hy4.1 flash new 限时免费 0.00x"
        self.assertFalse(self.ui.prepare(self.job, []))

    def test_only_no_bill_refusals_are_eligible(self):
        check_paid([self.failed],2000)
        for changes in (dict(credits=1),dict(count=1),dict(error="429"),dict(creditsExhausted=True)):
            row = dict(self.failed,**changes)
            self.assertFalse(self.ui.continue_quota(self.retry,row,[row],self.fail))
        self.assertIsNone(self.ui.choose(self.buddy.read(),[dict(done=False)]))
        with self.assertRaisesRegex(RuntimeError,"budget"):
            self.ui.choose(self.buddy.read(),[dict(done=True,credits=1900)])
        self.assertEqual(self.buddy.credits,0)

    def test_wait_for_acceptance_then_continue_same_log_once(self):
        scheduler = self.scheduler()
        scheduler.reserve(self.job,False,hy=True)
        other = dict(self.job,id="CXB-001")
        first = dict(self.failed, error="",done=False,quotaToken=None,startedWork=False)
        self.assertEqual(scheduler.plan(dict(tag="batch",records=[first],remaining=[other]),3)[0],"wait")
        first["startedWork"]=True
        self.assertEqual(scheduler.plan(dict(tag="batch",records=[first],remaining=[other]),3)[0],"send")
        first["startedWork"]=False
        rejected = dict(tag="batch",records=[self.failed],remaining=[self.retry])
        complete = dict(first,credits=2,answer="ok",count=1,done=True)
        responses = iter([rejected, rejected, dict(tag="batch",records=[complete],remaining=[])])
        with patch("scheduler.time.sleep"), contextlib.redirect_stdout(io.StringIO()):
            reason = dispatch(scheduler, 2, lambda: next(responses), lambda:None, lambda:True,
                              self.fail, self.fail, rejected, self.ui)
        self.assertEqual(reason, "finished")
        self.assertEqual(self.buddy.credits, 1)
        self.assertEqual(self.buddy.sent, 0)
        self.assertFalse(self.scheduler().active)

    def test_restart_after_click_and_new_log(self):
        s = self.scheduler()
        s.reserve(self.failed,True,hy=True,quota_token=self.failed["quotaToken"])
        restarted = self.scheduler()
        snap = dict(tag="batch",records=[self.failed],remaining=[self.retry])
        self.assertEqual(restarted.plan(snap,3)[0],"wait")
        restarted.started[self.job["id"]]-=60
        with self.assertRaisesRegex(RuntimeError,"重复扣费"):
            restarted.plan(snap,3)
        newlog = dict(self.failed,attempt=2,credits=1,answer="ok",count=1,error="",quotaToken=None)
        snap.update(records=[self.failed,newlog],remaining=[])
        self.assertEqual(self.scheduler().plan(snap,3)[0],"done")
        self.assertFalse(self.scheduler().active)
