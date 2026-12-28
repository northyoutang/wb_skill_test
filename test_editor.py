"""Offline editor checks. Mock UI controls only, no desktop interactions."""
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from wb_window import clean_editor, is_blank, u

PROMPT = "今天帮你做些什么？@ 添加上下文，/调用技能"


def control(kind, rect, text="", value="", readonly=False):
    return SimpleNamespace(ControlTypeName=kind, BoundingRectangle=u.Rect(*rect),
                           Name=text, GetValuePattern=lambda: SimpleNamespace(
                               Value=value, IsReadOnly=readonly))


class EditorTests(unittest.TestCase):
    def locate(self, *items, new_page=True):
        window = Mock()
        window.ButtonControl.return_value.Exists.return_value = new_page
        with patch.object(u, "WalkControl", return_value=[(x, 1) for x in items]):
            return clean_editor(window)

    def test_invisible_characters(self):
        for value in ("", "\ufeff\n", "\ufeff"+PROMPT+"\n", "\u200b"+PROMPT+"\u2060"):
            self.assertTrue(is_blank(value, PROMPT))

    def test_draft_is_preserved(self):
        for draft in ("我的草稿", "今天帮你做些什么？测试", PROMPT+"\n草稿", "【CXA-001】"):
            self.assertFalse(is_blank("\ufeff"+draft, PROMPT))

    def test_search_is_not_the_editor(self):
        search = control("EditControl", (0,0,200,30))
        edit = control("EditControl", (400,200,900,300), value="\ufeff"+PROMPT+"\n")
        hint = control("TextControl", (410,205,790,240), text=PROMPT)
        self.assertIs(self.locate(search, edit, hint), edit)
        self.assertIsNone(self.locate(search, hint))
        self.assertIsNone(self.locate(edit, hint, new_page=False))

    def test_hidden_or_readonly(self):
        hint = control("TextControl", (410,205,790,240), text=PROMPT)
        self.assertIsNone(self.locate(control("EditControl", (0,0,0,0)), hint))
        self.assertIsNone(self.locate(control("EditControl", (400,200,900,300), readonly=True), hint))


if __name__ == "__main__":
    unittest.main()
