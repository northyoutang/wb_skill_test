"""Offline editor checks. Mock UI controls only, no desktop interactions."""
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from wb_window import CREDIT_NOTICE, credit_notice, clean_editor, is_blank, u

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

    def test_credit_dialog_not_chat_or_free_quota(self):
        for notice in ('您的账户积分不足，请充值','积分已耗尽','当前可用积分：0','剩余积分为0.00','剩余积分 0','积分余额：0','您已用完全部积分'):
            self.assertRegex(notice,CREDIT_NOTICE)
        for other in ('免费额度已用完','已达免费上限','当前可用积分：0.5','免费积分不足','积分：0','本次消耗积分：0','如果积分已用完请充值'):
            self.assertNotRegex(other,CREDIT_NOTICE)
        window=Mock()
        text=window.TextControl.return_value
        text.Exists.return_value=True
        text.IsOffscreen=False
        text.BoundingRectangle.width.return_value=10
        text.GetParentControl.return_value.AriaRole='article'
        self.assertFalse(credit_notice(window))
        text.GetParentControl.return_value.AriaRole='alertdialog'
        self.assertTrue(credit_notice(window))
        text.IsOffscreen=True
        self.assertFalse(credit_notice(window))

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
