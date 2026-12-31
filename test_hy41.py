"""Offline UI and scheduling tests for WorkBuddy's Hy4.1 flash limit banner."""
import contextlib
from datetime import datetime
import io
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from scheduler import Scheduler, check_paid, dispatch
from test_dispatch import FakeBuddy, item
from wb_dispatch import (TaskUI, CREDIT_BUTTON, CREDIT_HINT, credit_button, is_hy,
                         model_button, panel_reset)


class LimitBuddy(FakeBuddy):
    def __init__(self):
        super().__init__()
        self.model = "Hy4.1 flash"
        self.offer = True
        self.credits = 0
        self.auto = 0
        self.interrupted = True
        self.deadline = "2099-12-30 21:31:21"
        self.compact = False
        self.job.update(qaId="QA-000", prompt="【QA-000】【CXA-001】batch 仅聊天")
        self.button_name = CREDIT_HINT + " " + CREDIT_BUTTON

    def credit(self):
        self.credits += 1
        self.offer = False

    def switch(self):
        self.auto += 1

    def read(self):
        page = super().read()
        if self.offer:
            if self.compact:
                if self.interrupted:
                    text = "用量已超出频率限制，但不用担心，将于 " + self.deadline + " (UTC+8) 重置"
                    page["TextControl"] += [(text, item(text)), ("任务被中断", item("任务被中断"))]
                text = "Hy4.1 flash 免费额度暂时用尽，将在 18小时17分 后重置"
            else:
                text = "您使用 Hy4.1 flash 模型的免费额度已超出频率限制，可在 " + self.deadline + " 重置后继续使用。"
            page["TextControl"].append((text, item(text)))
            page["ButtonControl"].append((self.button_name, item(self.button_name, self.credit)))
            switch = "切换模型" if self.compact else "切换 Auto"
            page["ButtonControl"].append((switch, item(switch, self.switch)))
        if self.interrupted:
            page["ButtonControl"] = [b for b in page["ButtonControl"] if b[0] != "创作文档"]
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

    def pending_conversation(self):
        self.buddy.model = "Hy4.1 flash 消耗积分"
        def conversation():
            page = self.buddy.read()
            text, _ = page["TextControl"].pop()
            page["TextControl"] += [(part,item(part)) for part in (text[:10],text[10:])]
            return page
        self.ui.reader = Mock(read=conversation)
        return dict(tag="batch",records=[],remaining=[self.job])

    def compact_offer(self):
        self.buddy.compact = True
        self.buddy.button_name = "消耗积分使用"
        self.buddy.model = "Hy4.1 flash 暂时用尽"

    def test_compact_banner_resumes_split_marker_once_after_refusal(self):
        self.pending_conversation()
        self.compact_offer()
        self.failed["quotaResetAt"] = None
        # The QA id, local id and batch may wrap onto separate UIA nodes.
        self.assertIsNotNone(self.ui.pending_offer(self.job))
        reserve = Mock()
        self.assertTrue(self.ui.continue_quota(self.retry, self.failed, [self.failed], reserve))
        reserve.assert_called_once()
        self.assertEqual((self.buddy.credits, self.buddy.sent, self.buddy.auto), (1, 0, 0))

    def test_compact_banner_each_new_turn_and_return_to_free(self):
        self.compact_offer()
        self.buddy.interrupted = False
        for label in ("消耗积分使用", CREDIT_HINT + " 消耗积分使用", "消耗积分\u200b 使用"):
            self.buddy.offer = True
            self.buddy.button_name = label
            self.assertTrue(self.ui.prepare(self.job, []))
            self.ui.send(self.job, lambda: None)
        self.buddy.model = "Hy4.1 flash"
        self.assertFalse(self.ui.prepare(self.job, []))
        self.ui.send(self.job, lambda: None)
        self.assertEqual((self.buddy.credits, self.buddy.sent, self.buddy.auto), (3, 4, 0))

    def test_compact_banner_reset_and_guards(self):
        self.compact_offer()
        self.buddy.deadline = "2027-01-01 09:35:33"
        page = self.buddy.read()
        self.assertEqual(panel_reset(page), 1798767333)
        with patch("wb_dispatch.time.time", return_value=1798767333):
            self.assertIsNone(self.ui._offer(page))
        self.buddy.deadline = "2099-01-01 00:00:00"
        self.ui.hy_credits = False
        with self.assertRaisesRegex(RuntimeError, "未启用"):
            self.ui.choose(self.buddy.read(), [])
        self.ui.hy_credits = True
        with self.assertRaisesRegex(RuntimeError, "budget"):
            self.ui.choose(self.buddy.read(), [dict(done=True, credits=1900)])
        self.buddy.model = "Hy4.1 flash Pro"
        with self.assertRaisesRegex(RuntimeError, "模型"):
            self.ui._offer(self.buddy.read())
        self.assertEqual((self.buddy.credits, self.buddy.sent, self.buddy.auto), (0, 0, 0))

    def test_split_reset_time_and_legacy_local_time(self):
        def reset(*labels):
            return panel_reset({"TextControl": [(t, item(t)) for t in labels]})
        self.assertEqual(reset("用量已超出频率限制，将于", "2027-01-01", "09:35:33",
                               "（UTC+08:00）", "重置"), 1798767333)
        self.assertEqual(reset("可在 2027-01-01 09:35:33 重置后继续使用。"),
                         datetime(2027, 1, 1, 9, 35, 33).timestamp())
        self.assertIsNone(reset("Hy4.1 flash 免费额度暂时用尽，将在 18小时17分 后重置"))

    def test_restart_countdown_cannot_overrule_expired_log_before_click(self):
        self.pending_conversation()
        self.compact_offer()
        self.scheduler().reserve(self.job, True, hy=True)
        s = self.scheduler()
        snap = dict(tag="batch", records=[self.failed], remaining=[self.retry])
        page = self.ui.page()
        page["TextControl"] = [(t, o) for t, o in page["TextControl"] if "UTC" not in t]
        self.ui.reader = Mock(read=lambda: page)
        pending = s.pending_credit(snap)
        self.assertIsNotNone(pending)
        self.assertIsNotNone(self.ui.pending_offer(pending))
        with patch("scheduler.time.time", return_value=self.failed["quotaResetAt"]/1000):
            self.assertIsNone(s.pending_credit(snap))
            with self.assertRaisesRegex(RuntimeError, "未点击"):
                self.ui.continue_pending(pending, lambda: s.reserve_pending_credit(pending, snap))
        self.assertNotIn("uiCredit", s.active[self.job["id"]])
        self.assertEqual((self.buddy.credits, self.buddy.sent, self.buddy.auto), (0, 0, 0))

    def test_compact_offer_never_uses_other_turn_or_ambiguous_action(self):
        self.compact_offer()
        page = self.buddy.read()
        self.ui.last_sent = (self.job["id"], 1)
        wrong = self.job["prompt"].replace("QA-000", "QA-999")
        page["TextControl"][-1] = (wrong, item(wrong))
        self.assertFalse(self.ui._same_turn(page, self.retry, self.failed))
        page["ButtonControl"].append((CREDIT_BUTTON, item(CREDIT_BUTTON)))
        with self.assertRaisesRegex(RuntimeError, "多个"):
            credit_button(page)
        for label in ("消耗积分", "切换模型", "允许消耗积分使用", "消耗积分使用其他模型"):
            self.buddy.button_name = label
            self.assertIsNone(credit_button(self.buddy.read()))
        self.assertEqual((self.buddy.credits, self.buddy.sent, self.buddy.auto), (0, 0, 0))

    def test_quota_before_first_log_recovers_original_reservation_on_resume(self):
        snap = self.pending_conversation()
        self.scheduler().reserve(self.job,True,hy=True)
        success = dict(self.failed,done=True,error="",quotaToken=None,count=1,credits=0.9,answer="ok")
        late = dict(snap,records=[self.failed],remaining=[self.retry])
        done = dict(snap,records=[success],remaining=[])
        refresh = Mock(side_effect=[snap,snap,late,done])
        with patch("scheduler.time.sleep"):
            reason = dispatch(self.scheduler(),1,refresh,lambda:None,self.fail,self.fail,self.fail,snap,self.ui)
        self.assertEqual(reason,"finished")
        self.assertEqual((self.buddy.credits,self.buddy.auto,self.buddy.sent),(1,0,0))
        self.assertFalse(self.scheduler().active)

    def test_pending_credit_rechecks_log_before_click(self):
        snap = self.pending_conversation()
        s = self.scheduler()
        s.reserve(self.job,True,hy=True)
        success = dict(self.failed,done=True,error="",quotaToken=None,count=1,credits=0.8,answer="ok")
        done = dict(snap,records=[success],remaining=[])
        reason = dispatch(s,1,lambda:done,lambda:None,self.fail,self.fail,self.fail,snap,self.ui)
        self.assertEqual(reason,"finished")
        self.assertEqual((self.buddy.credits,self.buddy.sent),(0,0))

    def test_pending_credit_guards_and_restart_after_uncertain_click(self):
        snap = self.pending_conversation()
        s = self.scheduler()
        s.reserve(self.job,False,hy=True)
        over = dict(snap,records=[dict(id="B",attempt=1,done=True,credits=1900)])
        with self.assertRaisesRegex(RuntimeError,"budget"):
            s.reserve_pending_credit(self.job,over)
        self.assertFalse(s.active[self.job["id"]]["paid"])
        for wrong in ("【QA-111】【CXA-001】batch", "【QA-000】【CXA-001】other",
                      "【QA-000】【CXB-001】batch"):
            self.assertIsNone(self.ui.pending_offer(dict(self.job,prompt=wrong+" test")))
        self.buddy.deadline = "2000-01-01 00:00:00"
        self.assertIsNone(self.ui.pending_offer(self.job))
        self.buddy.deadline = "2099-01-01 00:00:00"
        self.buddy.model = "Hy4.1 flash Pro"
        with self.assertRaisesRegex(RuntimeError,"模型"):
            self.ui.pending_offer(self.job)
        self.buddy.model = "Hy4.1 flash 消耗积分"
        def interrupted():
            self.assertTrue(self.scheduler().active[self.job["id"]]["uiCredit"])
            raise OSError("click uncertain")
        self.buddy.credit = interrupted
        with self.assertRaisesRegex(OSError,"uncertain"):
            self.ui.continue_pending(self.job,lambda:s.reserve_pending_credit(self.job,snap))
        reboot = self.scheduler()
        self.assertTrue(reboot.active[self.job["id"]]["paid"])
        self.assertIsNone(reboot.pending_credit(snap))
        self.assertEqual(reboot.plan(snap,1)[0],"wait")
        reboot.started[self.job["id"]] -= 60
        with self.assertRaisesRegex(RuntimeError,"重复扣费"):
            reboot.plan(snap,1)
        self.assertEqual((self.buddy.credits,self.buddy.sent),(0,0))

    def test_user_only_log_can_continue_but_started_work_and_bad_inputs_cannot(self):
        snap = self.pending_conversation()
        s = self.scheduler()
        s.reserve(self.job,True,hy=True)
        row = dict(self.failed,done=False,error="",quotaToken=None,startedWork=False)
        partial = dict(snap,records=[row],remaining=[],pendingJob=self.job)
        self.assertEqual(s.plan(partial,1)[0],"wait")
        self.assertEqual(s.pending_credit(partial),self.job)
        for change in (dict(count=1),dict(startedWork=True),dict(credits=0.1),dict(input="different")):
            self.assertIsNone(s.pending_credit(dict(partial,records=[dict(row,**change)])))
        self.assertIsNone(s.pending_credit(snap))
        s.reserve_pending_credit(self.job,partial)
        new = dict(self.failed,attempt=2,error="",quotaToken=None,credits=2,count=1,answer="ok")
        self.assertEqual(self.scheduler().plan(dict(snap,records=[self.failed,new],remaining=[]),1)[0],"done")

    def test_reply_after_restart_never_resends_identical_recommended_draft(self):
        self.buddy.model = "Hy4.1 flash 消耗积分"
        self.buddy.offer = self.buddy.interrupted = False
        self.buddy.text = self.job["name"] + self.job["prompt"]
        page = self.buddy.read()
        page["ButtonControl"].pop(0)
        page["TextControl"].append(("为你推荐", item("为你推荐")))
        self.ui.reader = Mock(read=lambda: page)
        self.assertTrue(self.ui._same_draft(page, self.job))
        self.assertIsNone(self.ui.pending_offer(self.job))
        self.scheduler().reserve(self.job, True, hy=True)
        missing = dict(tag="batch", records=[], remaining=[self.job])
        success = dict(self.failed, error="", quotaToken=None, count=1, credits=0.8, answer="ok")
        done = dict(missing, records=[success], remaining=[])
        with patch("scheduler.time.sleep"):
            outcome = dispatch(self.scheduler(), 10, lambda:done, lambda:None,
                               self.fail, self.fail, self.fail, missing, self.ui)
        self.assertEqual(outcome, "finished")
        self.assertEqual((self.buddy.sent, self.buddy.credits), (0, 0))
        self.assertFalse(self.scheduler().active)

    def test_recovered_unacknowledged_turn_cannot_be_requeued(self):
        self.scheduler().reserve(self.job, True, hy=True)
        for row in (dict(self.failed, retryIncomplete=True, error="", credits=1, quotaToken=None),
                    dict(self.failed, error="http_connection_failed", quotaToken=None)):
            snap = dict(tag="batch", records=[row], remaining=[self.retry])
            with self.assertRaisesRegex(RuntimeError, "未重新发送"):
                self.scheduler().plan(snap, 5)
            self.assertIn(self.job["id"], self.scheduler().active)

    def test_late_quota_after_restart_only_resumes_original_conversation(self):
        snap = self.pending_conversation()
        self.scheduler().reserve(self.job, True, hy=True)
        refused = dict(snap, records=[self.failed], remaining=[dict(self.job, attempt=2)])
        success = dict(self.failed, error="", quotaToken=None, count=1, credits=1, answer="ok")
        done = dict(snap, records=[success], remaining=[])
        refresh = Mock(side_effect=[refused, done])
        outcome = dispatch(self.scheduler(), 10, refresh, lambda:None,
                           self.fail, self.fail, self.fail, refused, self.ui)
        self.assertEqual(outcome, "finished")
        self.assertEqual((self.buddy.sent, self.buddy.credits), (0, 1))

    def test_credit_badge_is_not_a_credit_button(self):
        self.buddy.interrupted = self.buddy.offer = False
        for name in ("Hy4.1 flash 消耗积分","Hy4.1 flash（消耗积分）"):
            self.buddy.model = name
            self.assertTrue(self.ui.prepare(self.job,[]))
            self.ui.send(self.job,lambda:None)
        self.assertEqual((self.buddy.credits,self.buddy.auto,self.buddy.sent),(0,0,2))
        self.assertFalse(is_hy("Hy4.1 flash 消耗积分使用该模型"))
        self.buddy.model = "Hy4.1 flash"
        page = self.buddy.read()
        page["TextControl"].append(("消耗积分",item("消耗积分")))
        self.assertTrue(self.ui.choose(page,[]))
        self.assertIsNone(credit_button(page))

    def test_5142_badge_keeps_selected_model_without_menu_or_price(self):
        self.buddy.offer = self.buddy.interrupted = False
        for name in ("Hy4.1 flash 暂时用尽", "HY4.1-Flash暂时用尽",
                     "Hy4.1 flash\nnew （暂时用尽）", "Hy4.1 flash 暂时用尽 0.00x"):
            with self.subTest(name=name):
                self.buddy.model = name
                self.assertIs(self.ui.prepare(self.job, []), True)
                self.assertTrue(self.ui.using_hy())
                self.assertIsNone(self.ui.free_button)
                self.buddy.model = "Hy4.1 flash"  # only the badge went away
                reserve = Mock()
                self.ui.send(self.job, reserve)
                reserve.assert_called_once()
        self.assertEqual((self.buddy.menus,self.buddy.sent,self.buddy.auto,self.buddy.credits),(0,4,0,0))
        self.assertFalse(self.ui.prepare(self.job, []))
        self.assertEqual(self.buddy.menus,1)

    def test_5142_separate_badge_and_credit_guards(self):
        self.buddy.offer = self.buddy.interrupted = False
        page = self.buddy.read()
        page["TextControl"].append(("暂时用尽",item("暂时用尽")))
        self.assertIs(self.ui.choose(page, []), True)
        self.assertIsNone(self.ui.choose(page, [dict(done=False)]))
        with self.assertRaisesRegex(RuntimeError, "budget"):
            self.ui.choose(page, [dict(done=True,credits=1900)])
        self.ui.hy_credits = False
        with self.assertRaisesRegex(RuntimeError, "未启用"):
            self.ui.choose(page, [])
        self.assertEqual((self.buddy.menus,self.buddy.sent,self.buddy.credits),(0,0,0))

    def test_5142_exact_button_and_menu_labels(self):
        for label in ("Hy4.1 flash暂时用尽","选择模型：Hy4.1 flash 暂时用尽",
                      "Select model: Hy4.1\u00a0flash new 限时免费 0.00x 暂时用尽"):
            self.assertTrue(is_hy(label))
            page = {"ButtonControl":[(label,item(label))]}
            self.assertEqual(model_button(page)[0],label)
        for label in ("Hy4.1 flash Pro 暂时用尽","Hy4.1 flash-lite","Hy4.10 flash",
                      "Auto Hy4.1 flash","Hy4.1 flash 切换 Auto","Hy4.1 flash2"):
            self.assertFalse(is_hy(label))
        self.buddy.offer = self.buddy.interrupted = False
        self.buddy.model = "Auto"
        self.buddy.label = "Hy4.1 flash new 暂时用尽"
        self.assertIs(self.ui.prepare(self.job, []), True)
        self.assertEqual(self.buddy.selected,1)
        self.buddy.model = "Hy4.1 flash Pro 暂时用尽"
        with self.assertRaisesRegex(RuntimeError, "模型"):
            self.ui.send(self.job,self.fail)
        self.assertEqual(self.buddy.sent,0)

    def test_5142_unpriced_hy_only_and_no_fallback_to_other_free_model(self):
        self.buddy.offer = self.buddy.interrupted = False
        self.buddy.model = "Auto"
        self.buddy.label = "Hy4.1 flash"
        self.assertTrue(self.ui.prepare(self.job, []))
        self.ui.send(self.job, lambda:None)
        self.buddy.model = "Auto"
        self.buddy.label = "MiniMax-M3.1-Flash 限时免费 0.00x"
        with self.assertRaisesRegex(RuntimeError, "Hy4.1 flash"):
            self.ui.prepare(self.job, [])
        self.assertEqual(self.buddy.sent,1)
        self.assertEqual(self.buddy.model,"Auto")

    def test_5142_late_credit_offer_on_badged_draft(self):
        self.buddy.offer = self.buddy.interrupted = False
        self.buddy.model = "Hy4.1 flash 暂时用尽"
        def type_and_offer(text):
            self.buddy.type(text)
            if self.buddy.text.endswith(self.job["prompt"]):
                self.buddy.offer = True
        self.ui.type_text = type_and_offer
        self.assertTrue(self.ui.prepare(self.job, []))
        self.ui.send(self.job, lambda:None)
        self.assertEqual((self.buddy.sent,self.buddy.credits,self.buddy.auto),(1,1,0))

    def test_5142_late_badge_rechecks_before_only_reservation(self):
        self.buddy.offer = self.buddy.interrupted = False
        scheduler = self.scheduler()
        snap = dict(tag="batch",records=[],remaining=[self.job])
        completed = dict(self.failed,done=True,error="",quotaToken=None,
                         answer="ok",count=1,credits=1)
        def send(job,reserve):
            self.buddy.model = "Hy4.1 flash 暂时用尽"
            return self.ui.send(job,reserve)
        with patch("scheduler.time.sleep"), patch.object(scheduler,"reserve",wraps=scheduler.reserve) as record:
            refresh = Mock(side_effect=[snap,dict(tag="batch",records=[completed],remaining=[])])
            self.assertEqual(dispatch(scheduler,1,refresh,lambda:None,lambda:True,
                                      self.ui.prepare,send,snap,self.ui),"finished")
            record.assert_called_once_with(self.job,True,hy=True)
        self.assertEqual((self.buddy.sent,self.buddy.menus),(1,1))
        self.assertFalse(scheduler.active)

    def test_5142_interrupted_task_can_still_click_credit_once(self):
        self.buddy.model = "Hy4.1 flash 暂时用尽"
        reserve = Mock()
        self.assertTrue(self.ui.continue_quota(self.retry,self.failed,[self.failed],reserve))
        reserve.assert_called_once()
        self.assertEqual((self.buddy.credits,self.buddy.sent,self.buddy.auto),(1,0,0))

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
