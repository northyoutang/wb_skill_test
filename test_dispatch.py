"""Deterministic offline tests. No clicks, keyboard input, real logs or API requests."""
from contextlib import redirect_stdout
from decimal import Decimal
import io
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import Mock, patch

from scheduler import Scheduler, dispatch, run
from wb_dispatch import TaskUI, literal_input
from wb_window import WindowReader, u


def item(name, action=lambda: None):
    return SimpleNamespace(Name=name, BoundingRectangle=u.Rect(1, 1, 120, 28),
                           IsOffscreen=False, IsEnabled=True, Click=lambda **kw: action())


class FakeBuddy:
    """WorkBuddy UI states. The fake model button intentionally omits its price."""
    def __init__(self):
        self.model = "自动"
        self.label = "Hy4.1 flash new 限时免费 0.00x"
        self.menus = self.sent = self.selected = 0
        self.blocked = False
        self.job = dict(id="CXA-001", attempt=1, name="学术论文撰写与逐稿修订", prompt="【CXA-001】测试{Ctrl}😀")
        self.clear()

    def clear(self):
        self.open = False
        self.text = ""

    def menu(self):
        self.menus += 1
        self.open = True

    def choose(self):
        self.selected += 1
        self.open = False
        self.model = "Hy4.1 flash"

    def press(self, key):
        if key == "/":
            self.text += "/"
        if key == "{Esc}":
            self.open = False

    def type(self, text):
        self.text += text

    def pick_skill(self):
        self.text = self.job["name"]

    def send(self):
        self.sent += 1

    def read(self):
        name = self.job["name"]
        editor = item("")
        editor.GetValuePattern = lambda: SimpleNamespace(Value=self.text, IsReadOnly=False)
        buttons = [item("创作文档"), item("Select model: " + self.model, self.menu)]
        labels = [item("今天帮你做些什么？")] if not self.text else []
        if self.blocked:
            labels.append(item("免费额度已用完"))
        items = [item(self.label, self.choose)] if self.open else []
        if self.text == "/" + name:
            items += [item(name + "附加", lambda: self.clear()), item(name, self.pick_skill)]
        if self.text.startswith(name):
            buttons += [item(name), item("发送", self.send)]
        groups = dict(ButtonControl=buttons, EditControl=[editor],
                      TabItemControl=[item("新建任务", self.clear)],
                      ListItemControl=items, TextControl=labels)
        return {k: [(c.Name, c) for c in vals] for k, vals in groups.items()}


class DispatchTests(unittest.TestCase):
    def setUp(self):
        self.buddy = FakeBuddy()
        self.ui = TaskUI(None, dict(allowPaid=False, budget=2000), lambda: None)
        self.ui.reader = self.buddy
        self.ui.key = self.buddy.press
        self.ui.type_text = self.buddy.type

    def task(self):
        self.assertEqual(self.ui.prepare(self.buddy.job, []), Decimal(0))
        reserve = Mock()
        self.ui.send(self.buddy.job, reserve)
        reserve.assert_called_once()

    def test_one_selection_per_run_with_revalidation_after_change(self):
        with redirect_stdout(io.StringIO()):
            for _ in range(10):
                self.task()
            self.assertEqual((self.buddy.menus, self.buddy.selected, self.buddy.sent), (1, 1, 10))
            self.buddy.model = "自动"
            self.task()
            self.task()
        self.assertEqual((self.buddy.menus, self.buddy.selected, self.buddy.sent), (2, 2, 12))

    def test_free_model_already_selected(self):
        self.buddy.model = "Hy4.1 flash"
        with redirect_stdout(io.StringIO()):
            self.task()
            self.task()
        self.assertEqual((self.buddy.menus, self.buddy.selected, self.buddy.sent), (1,0,2))

    def test_5142_without_placeholder_submits_only_the_intended_job(self):
        self.ui.hy_credits = True
        self.buddy.model = "Hy4.1 flash 暂时用尽"
        def read_page():
            page = self.buddy.read()
            page["TextControl"] = []
            page["ButtonControl"][0][1].BoundingRectangle = u.Rect(620,496,750,550)
            page["ButtonControl"][1][1].BoundingRectangle = u.Rect(1205,792,1490,835)
            page["EditControl"][0][1].BoundingRectangle = u.Rect(627,612,1650,755)
            search = item("搜索", self.fail)
            search.GetValuePattern = lambda:SimpleNamespace(IsReadOnly=False,Value="")
            page["EditControl"].insert(0,("搜索",search))
            return page
        self.ui.reader = SimpleNamespace(read=read_page)
        job = self.buddy.job
        reserve = Mock()
        self.assertIs(self.ui.prepare(job,[]),True)
        self.assertEqual(self.buddy.text,job["name"]+job["prompt"])
        self.ui.send(job,reserve)
        reserve.assert_called_once()
        self.assertEqual((self.buddy.sent,self.buddy.menus),(1,0))

    def test_restored_draft_before_slash_and_missing_model_stop_separately(self):
        self.buddy.model = "Hy4.1 flash 暂时用尽"
        self.ui.blank_page()
        self.buddy.text = "private restored text"
        self.ui.key = self.ui.click = self.fail
        with patch("wb_dispatch.time.monotonic",side_effect=[0,0,13]):
            with self.assertRaisesRegex(SystemExit,"草稿") as caught:
                self.ui.select_skill(self.buddy.job["name"])
            self.assertNotIn(self.buddy.text,str(caught.exception))
        self.buddy.clear()
        page = self.buddy.read()
        page["ButtonControl"].pop(1)
        self.ui.reader = SimpleNamespace(read=lambda:page)
        with patch("wb_dispatch.time.monotonic",side_effect=[0,0,13]):
            with self.assertRaisesRegex(SystemExit,"未能唯一识别模型选择按钮") as caught:
                self.ui.blank_page()
            self.assertNotIn("草稿",str(caught.exception))

    def test_resume_existing_draft_preserves_text_and_checks_model(self):
        job = dict(self.buddy.job, prompt="【QA-" + "a"*32 + "】【CXA-001】0123456789abcdef 问题正文")
        self.buddy.model = "Hy4.1 flash"
        original = job["name"] + "\u200b\xa0\ufffc " + job["prompt"].replace(" ", "\xa0")
        self.buddy.text = original
        self.ui.type_text = self.fail
        self.assertFalse(self.ui.prepare(job, []))
        reserve = Mock()
        self.ui.send(job, reserve)
        reserve.assert_called_once()
        self.assertEqual((self.buddy.text, self.buddy.menus, self.buddy.sent), (original, 1, 1))

    def test_resume_rejects_a_different_batch_or_question(self):
        job = self.buddy.job
        for other in (job["prompt"] + "extra", job["prompt"].replace("001", "002")):
            self.buddy.text = job["name"] + " " + other
            self.assertFalse(self.ui._same_draft(self.buddy.read(), job))

    def recommended_draft(self):
        job = dict(self.buddy.job, qaId="QA-001", prompt="【QA-001】【CXA-001】batch 问题")
        self.buddy.model = "Hy4.1 flash 消耗积分"
        self.ui.hy_credits = True
        self.buddy.text = job["name"] + " " + job["prompt"]
        page = self.buddy.read()
        page["ButtonControl"][0] = ("当前对话不再推荐", item("当前对话不再推荐"))
        page["TextControl"].append(("为你推荐", item("为你推荐")))
        self.ui.reader = SimpleNamespace(read=lambda: page)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        s = Scheduler(dict(self.ui.config, hy41UseCreditsOnLimit=True), "batch", Path(temp.name)/"state")
        s.reserve(job, True, hy=True)
        return job, s, dict(tag="batch", records=[], remaining=[job],
                            recovery=dict(traces=[], unreadable=0)), page

    def test_recommended_draft_invokes_once_even_on_uncertain_result(self):
        job, s, snap, page = self.recommended_draft()
        button = page["ButtonControl"][-1][1]
        def invoke(**kwargs):
            self.assertTrue(Scheduler(self.ui.config, "batch", s.path).active[job["id"]]["draftRetry"])
            return False
        action = Mock(side_effect=invoke)
        button.GetInvokePattern = lambda: SimpleNamespace(Invoke=action)
        s.recover_draft(snap, lambda: snap, self.ui)
        action.assert_called_once()
        self.assertEqual(self.buddy.sent, 0)
        with self.assertRaisesRegex(RuntimeError, "补发登记"):
            Scheduler(self.ui.config, "batch", s.path).recover_draft(snap, self.fail, self.ui)

    def test_recovery_rejects_late_log_wrong_draft_credit_and_expired_budget(self):
        job, s, snap, page = self.recommended_draft()
        for scan in (None, dict(traces=[job["id"]], unreadable=0), dict(traces=[], unreadable=1)):
            with self.assertRaisesRegex(RuntimeError, "核对原会话"):
                s.recover_draft(snap, lambda: dict(snap, recovery=scan), self.ui)
        for row in (dict(id=job["id"], done=True, credits=0), dict(id="B", done=True, credits=1900)):
            with self.assertRaises(RuntimeError):
                s.recover_draft(snap, lambda: dict(snap, records=[row]), self.ui)
        for flag in ("ack", "uiCredit", "continuing"):
            with patch.dict(s.active[job["id"]], {flag: True}), self.assertRaises(RuntimeError):
                s.recover_draft(snap, self.fail, self.ui)
        self.buddy.text += "有修改"
        with self.assertRaisesRegex(RuntimeError, "完整草稿"):
            s.recover_draft(snap, self.fail, self.ui)
        self.buddy.text = job["name"] + " " + job["prompt"]
        page["ButtonControl"].pop(0)
        with self.assertRaisesRegex(RuntimeError, "完整草稿"):
            s.recover_draft(snap, self.fail, self.ui)
        self.assertEqual(self.buddy.sent, 0)

    def test_recovered_draft_counts_towards_two_send_limit(self):
        job, s, snap, _ = self.recommended_draft()
        other = dict(job, id="CXB-001")
        tail = dict(job, id="CXC-001")
        def completed(j):
            return dict(id=j["id"], attempt=1, credits=1, done=True, count=1, error="", answer="ok")
        first = dict(snap, records=[completed(job)], remaining=[other, tail])
        second = dict(snap, records=[completed(job), completed(other)], remaining=[tail])
        refresh = Mock(side_effect=[snap, snap, first, second])
        def send(j, reserve):
            self.assertEqual(j, other)
            reserve()
            self.buddy.send()
        with patch("scheduler.Scheduler", return_value=s), patch("scheduler.time.sleep"):
            result = run(self.ui.config, 2, refresh, lambda:None, lambda:True, lambda *_:True,
                         send, credit_ui=self.ui, retry_draft=True)
        self.assertIsNone(result)
        self.assertEqual(self.buddy.sent, 2)
        self.assertFalse(s.active)

    def test_stale_editor_and_button_delayed_more_than_four_seconds(self):
        job = self.buddy.job
        self.ui.prepare(job, [])
        self.ui.editor.GetValuePattern = Mock(side_effect=OSError("replaced"))
        now = [0.0]
        def refreshed():
            page = self.buddy.read()
            page["ButtonControl"].remove(page["ButtonControl"][-1])
            hidden = item("发送", self.fail)
            hidden.IsOffscreen = True
            active = item("发送消息 (Enter)", self.buddy.send)
            active.IsEnabled = now[0] >= 5
            page["ButtonControl"] += [(hidden.Name, hidden), (active.Name, active)]
            return page
        self.ui.reader = SimpleNamespace(read=refreshed)
        reserve = Mock()
        with patch("wb_dispatch.time.monotonic", side_effect=lambda: now[0]), \
                patch("wb_dispatch.time.sleep", side_effect=lambda t: now.__setitem__(0, now[0]+t)):
            self.ui.send(job, reserve)
        self.assertGreaterEqual(now[0], 5)
        reserve.assert_called_once()
        self.assertEqual(self.buddy.sent, 1)

    def test_rich_editor_body_and_send_tooltip(self):
        job = self.buddy.job
        self.ui.prepare(job, [])
        page = self.buddy.read()
        editor = page["EditControl"][0][1]
        editor.GetValuePattern = lambda: SimpleNamespace(Value=job["name"], IsReadOnly=False)
        editor.GetTextPattern = lambda: SimpleNamespace(
            DocumentRange=SimpleNamespace(GetText=lambda n: "\ufffc " + job["prompt"]))
        icon = item("", self.buddy.send)
        icon.HelpText = "发送（Enter）"
        page["ButtonControl"][-1] = ("", icon)
        self.ui.reader = SimpleNamespace(read=lambda: page)
        self.ui.send(job, lambda: None)
        self.assertEqual(self.buddy.sent, 1)

    def test_specific_send_diagnostics_never_click_or_disclose_draft(self):
        job = self.buddy.job
        self.ui.prepare(job, [])
        for failure, reason in (("text", "首处差异"), ("chip", "技能标签=未识别"),
                                ("hidden", "发送按钮=不可见"), ("disabled", "发送按钮=未启用"),
                                ("duplicate", "多个可用按钮"), ("unrelated", "发送按钮=未识别")):
            with self.subTest(failure=failure), patch("wb_dispatch.SEND_TIMEOUT", 0):
                page = self.buddy.read()
                buttons = page["ButtonControl"]
                if failure == "text":
                    editor = page["EditControl"][0][1]
                    editor.GetValuePattern = lambda: SimpleNamespace(
                        Value=job["name"] + "private-content", IsReadOnly=False)
                    editor.GetTextPattern = self.fail
                if failure == "chip":
                    buttons[:] = [p for p in buttons if p[0] != job["name"]]
                if failure == "hidden":
                    buttons[-1][1].IsOffscreen = True
                if failure == "disabled":
                    buttons[-1][1].IsEnabled = False
                if failure == "duplicate":
                    buttons.append(("发送", item("发送", self.fail)))
                if failure == "unrelated":
                    buttons[-1] = ("发送反馈", item("发送反馈", self.fail))
                self.ui.reader = SimpleNamespace(read=lambda: page)
                with self.assertRaisesRegex(RuntimeError, reason) as caught:
                    self.ui.send(job, self.fail)
                self.assertNotIn("private-content", str(caught.exception))
                self.assertNotIn(job["prompt"], str(caught.exception))
        self.assertEqual(self.buddy.sent, 0)

    def test_send_click_failure_never_retries_after_reserving(self):
        job = self.buddy.job
        self.ui.prepare(job, [])
        page = self.buddy.read()
        click = Mock(side_effect=OSError("unknown click outcome"))
        page["ButtonControl"][-1][1].Click = click
        self.ui.reader = SimpleNamespace(read=lambda: page)
        reserve = Mock()
        with self.assertRaises(OSError):
            self.ui.send(job, reserve)
        reserve.assert_called_once()
        click.assert_called_once()

    def test_invoke_is_a_single_attempt_even_if_outcome_is_unknown(self):
        job = self.buddy.job
        self.ui.prepare(job, [])
        page = self.buddy.read()
        self.ui.reader = SimpleNamespace(read=lambda: page)
        button = page["ButtonControl"][-1][1]
        for result in (True, False, OSError("lost response")):
            with self.subTest(result=result):
                calls = []
                def invoke(**kwargs):
                    calls.append("invoke")
                    if isinstance(result, OSError):
                        raise result
                    return result
                button.GetInvokePattern = lambda: SimpleNamespace(Invoke=invoke)
                output = io.StringIO()
                with redirect_stdout(output):
                    try:
                        self.ui.send(job, lambda: calls.append("reserve"))
                    except OSError as exc:
                        self.assertIs(exc, result)
                self.assertEqual(calls, ["reserve", "invoke"])
                self.assertNotIn("submitted", output.getvalue())
                self.assertEqual(self.buddy.sent, 0)

    def test_visible_button_behind_overlay_never_receives_coordinate_click(self):
        job = self.buddy.job
        self.ui.prepare(job, [])
        self.ui.window = item("WorkBuddy")
        overlay = SimpleNamespace(GetParentControl=lambda: None)
        with patch("wb_dispatch.SEND_TIMEOUT", 0), \
                patch.object(u, "ControlsAreSame", return_value=False), \
                patch.object(u, "ControlFromPoint", return_value=overlay):
            with self.assertRaisesRegex(RuntimeError, "中心未命中"):
                self.ui.send(job, self.fail)
        self.assertEqual(self.buddy.sent, 0)

    def test_virtual_display_requires_same_control_at_button_center(self):
        job = self.buddy.job
        self.ui.prepare(job, [])
        self.ui.window = item("WorkBuddy")
        page = self.buddy.read()
        button = page["ButtonControl"][-1][1]
        button.IsOffscreen = True
        self.ui.reader = SimpleNamespace(read=lambda: page)
        icon = SimpleNamespace(GetParentControl=lambda: button)
        overlay = SimpleNamespace(GetParentControl=lambda: None)
        with patch("wb_dispatch.SEND_TIMEOUT", 0), \
                patch.object(u, "ControlsAreSame", side_effect=lambda a, b: a is b), \
                patch.object(u, "ControlFromPoint", return_value=overlay) as hit:
            with self.assertRaisesRegex(RuntimeError, "不可见"):
                self.ui.send(job, self.fail)
            self.assertEqual(self.buddy.sent, 0)
            hit.return_value = icon
            self.ui.send(job, lambda: None)
            self.assertEqual(self.buddy.sent, 1)

    def test_outside_window_is_rejected_even_if_reported_visible(self):
        job = self.buddy.job
        self.ui.prepare(job, [])
        self.ui.window = item("WorkBuddy")
        page = self.buddy.read()
        page["ButtonControl"][-1][1].BoundingRectangle = u.Rect(500, 500, 520, 520)
        self.ui.reader = SimpleNamespace(read=lambda: page)
        with patch("wb_dispatch.SEND_TIMEOUT", 0):
            with self.assertRaisesRegex(RuntimeError, "不可见"):
                self.ui.send(job, self.fail)
        self.assertEqual(self.buddy.sent, 0)

    def test_never_send_changed_model_or_exhausted_free_quota(self):
        self.task()
        self.ui.prepare(self.buddy.job, [])
        self.buddy.model = "其他模型"
        with self.assertRaisesRegex(RuntimeError, "模型"):
            self.ui.send(self.buddy.job, self.fail)
        self.buddy.model = "Hy4.1 flash"
        self.buddy.blocked = True
        with self.assertRaisesRegex(RuntimeError, "免费"):
            self.ui.prepare(self.buddy.job, [])
        self.buddy.blocked = False
        self.buddy.label = "Hy4.1 flash 1.00x"
        with self.assertRaisesRegex(RuntimeError, "禁止付费"):
            self.ui.prepare(self.buddy.job, [])
        self.assertEqual(self.buddy.sent, 1)

    def test_cached_read_and_fallback(self):
        instance = Mock()
        instance.Element.FindAllBuildCache.return_value = SimpleNamespace(
            Length=1, GetElement=lambda i: SimpleNamespace(CachedName="发送",
                                                          CachedControlType=u.ControlType.ButtonControl))
        reader = WindowReader(instance)
        reader.cache = reader.condition = object()
        self.assertEqual(reader.read()["ButtonControl"][0][0], "发送")
        instance.Element.FindAllBuildCache.side_effect = NotImplementedError()
        button = SimpleNamespace(ControlTypeName="ButtonControl",Name="发送")
        with patch.object(u, "WalkControl", return_value=[(button,1)]):
            self.assertEqual(reader.read()["ButtonControl"], [("发送", button)])

    def test_literal_keyboard_events_and_short_write(self):
        value = "中文{Ctrl}{Enter}😀+%()"
        def capture(count, data, size):
            self.assertEqual(count, len(value.encode("utf-16-le")))
            self.assertTrue(all(event.union.ki.wVk == 0 for event in data))
            self.assertEqual([event.union.ki.dwFlags for event in data], [4, 6]*(count//2))
            raw = b"".join(data[i].union.ki.wScan.to_bytes(2, "little") for i in range(0, count, 2))
            self.assertEqual(raw.decode("utf-16-le"), value)
            return count
        literal_input(value, capture)
        with self.assertRaises(RuntimeError):
            literal_input(value, lambda n, data, size: n-1)
        with self.assertRaises(ValueError):
            literal_input("test\n", self.fail)

    def test_unexpected_charge_stops_dispatch(self):
        with tempfile.TemporaryDirectory() as temp:
            scheduler = Scheduler(self.ui.config, "test", Path(temp)/"active.json")
            scheduler.reserve(dict(id="A",attempt=1), False)
            with self.assertRaisesRegex(RuntimeError, "扣费"):
                scheduler.observe(dict(tag="test",records=[
                    dict(id="A", attempt=1, done=False, credits=0.1)]))

    def test_ten_slots_with_delayed_acknowledgements(self):
        now = [0.0]
        tasks = [dict(self.buddy.job, id=f"CXA-{n:03}", attempt=1) for n in range(1, 14)]
        submits = {}
        peak = []
        online = Mock(return_value=True)
        def tick(delta):
            now[0] += delta
            self.assertLess(now[0], 35)
        def refresh():
            records = [dict(id=key, attempt=1, done=now[0]-started >= 9, credits=0,
                            answer="ok", count=1, error="")
                       for key, started in submits.items() if now[0]-started >= .35]
            return dict(tag="test", records=records,
                        remaining=[j for j in tasks if not any(r["id"]==j["id"] for r in records)])
        def send(job, reserve):
            self.assertNotIn(job["id"], submits)
            self.assertTrue(all(now[0]-t >= .35 for t in submits.values()))
            self.ui.send(job, reserve)
            submits[job["id"]] = now[0]
            peak.append(sum(now[0]-t < 9 for t in submits.values()))
        with tempfile.TemporaryDirectory() as tmp, redirect_stdout(io.StringIO()), \
                patch("scheduler.time.sleep", side_effect=tick), \
                patch("scheduler.time.monotonic", side_effect=lambda: now[0]):
            scheduler = Scheduler(dict(self.ui.config, concurrency=10), "test", Path(tmp)/"active.json")
            self.assertEqual(dispatch(scheduler, 13, refresh, self.ui.poll_guard, online,
                                      self.ui.prepare, send, refresh()), "finished")
        self.assertEqual((len(submits),max(peak),self.buddy.menus), (13,10,1))
        self.assertFalse(scheduler.active)
        online.assert_called_once()


if __name__ == "__main__":
    unittest.main()
