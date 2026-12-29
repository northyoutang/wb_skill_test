"""Deterministic offline tests. No clicks, keyboard input, real logs or API requests."""
from contextlib import redirect_stdout
from decimal import Decimal
import io
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import Mock, patch

from scheduler import Scheduler, dispatch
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
