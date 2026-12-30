"""Offline editor checks. Mock UI controls only, no desktop interactions."""
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from wb_window import CREDIT_NOTICE, credit_notice, clean_editor, is_blank, u

PROMPT = "今天帮你做些什么？@ 添加上下文，/调用技能"
PROMPT_5142 = "今天帮你做些什么？ @ 添加上下文，/调用技能与指令"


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
            self.assertFalse(is_blank(draft, draft))

    def test_placeholder_sources_in_5142(self):
        for source in ("Name", "HelpText", "AriaProperties", "Value", "TextPattern"):
            with self.subTest(source=source):
                edit = control("EditControl", (400,200,900,300),
                               value=PROMPT_5142 if source=="Value" else "")
                if source == "AriaProperties":
                    edit.AriaProperties = "multiline=true;placeholder="+PROMPT_5142
                elif source == "TextPattern":
                    edit.GetTextPattern = lambda: SimpleNamespace(
                        DocumentRange=SimpleNamespace(GetText=lambda n:PROMPT_5142))
                elif source != "Value":
                    setattr(edit,source,PROMPT_5142)
                self.assertIs(self.locate(edit),edit)

    def test_editor_bound_to_toolbar_without_placeholder_at_multiple_scales(self):
        for scale in (.75,1,1.5):
            def at(kind,rect,*args):
                return control(kind,[int(scale*x) for x in rect],*args)
            shortcut = at("ButtonControl",(620,496,750,550),"创作文档")
            model = at("ButtonControl",(1205,792,1490,835),"Hy4.1 flash 暂时用尽")
            edit = at("EditControl",(627,612,1650,755))
            search = at("EditControl",(32,270,480,305),"搜索")
            unrelated = at("TextControl",(30,340,300,390),PROMPT_5142)
            self.assertIs(self.locate(search,shortcut,edit,model,unrelated),edit)
            self.assertIsNone(self.locate(search,shortcut,model))
            self.assertIsNone(self.locate(edit,shortcut))
            self.assertIsNone(self.locate(edit,model))
            self.assertIsNone(self.locate(edit,shortcut,model,new_page=False))
            other = at("EditControl",(624,615,1655,747))
            self.assertIsNone(self.locate(edit,other,shortcut,model))
            other.Name = "搜索"
            self.assertIsNone(self.locate(other,shortcut,model))
            edit.IsOffscreen = True
            self.assertIsNone(self.locate(edit,shortcut,model))

    def test_accessible_text_overrides_empty_value_and_layout(self):
        edit = control("EditControl",(400,200,900,300),PROMPT_5142)
        edit.GetTextPattern = lambda: SimpleNamespace(
            DocumentRange=SimpleNamespace(GetText=lambda n:"尚未保存的内容"))
        shortcut = control("ButtonControl",(403,135,550,180),"创作文档")
        model = control("ButtonControl",(640,320,810,368),"Select model: Hy4.1 flash")
        self.assertIsNone(self.locate(edit,shortcut,model))
        edit.Name = ""
        self.assertIsNone(self.locate(edit,shortcut,model))
        edit = control("EditControl",(400,200,900,300),PROMPT_5142,value="不能覆盖")
        self.assertIsNone(self.locate(edit,shortcut,model))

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
