"""One foreground editor. Start another verified task as soon as a slot opens."""
from _ctypes import COMError
import ctypes
from decimal import Decimal
import re
import time

import uiautomation as u

from scheduler import CreditsExhausted, check_paid, info
from wb_window import WindowReader, clean_editor, credit_notice

MODEL_PREFIX = "Select model:"
AUTO_MODES = {"快速", "均衡", "极致", "自动", "Auto"}
NO_FREE = re.compile(r"免费(?:额度|次数)(?:已经|已)?(?:用尽|用完|耗尽|不足)|已达免费上限")
INVISIBLE = str.maketrans("", "", "\ufeff\u200b\u2060\n\r")


def literal_input(text, send_input=None):
    """Send literal UTF-16, including braces and surrogate pairs, without the clipboard."""
    if not text:
        return
    if re.search(r"[\x00-\x1f\x7f]", text):
        raise ValueError("不支持控制字符")
    data = text.encode("utf-16-le")
    units = (ctypes.c_ushort * (len(data) // 2)).from_buffer_copy(data)
    flags = u.KeyboardEventFlag
    events = (u.INPUT * (2 * len(units)))()
    for i, unit in enumerate(units):
        events[2*i] = u.KeyboardInput(0, unit, flags.KeyUnicode)
        events[2*i+1] = u.KeyboardInput(0, unit, flags.KeyUnicode | flags.KeyUp)
    insert = send_input or ctypes.windll.user32.SendInput
    if insert(len(events), events, ctypes.sizeof(u.INPUT)) != len(events):
        raise RuntimeError("文本输入不完整，已保留草稿，未发送。")


def find(page, kind, name):
    return next((obj for label, obj in page[kind] if label == name), None)


def model_button(page):
    return next(((label, obj) for label, obj in page["ButtonControl"]
                 if label.startswith(MODEL_PREFIX) and label[len(MODEL_PREFIX):].strip()), None)


def blocked(page):
    return any(NO_FREE.search(label) and not obj.IsOffscreen
               for kind in ("TextControl", "ButtonControl", "ListItemControl")
               for label, obj in page[kind])


def options(page):
    choices = []
    for label, item in page["ListItemControl"]:
        match = re.search(r"(\d+(?:\.\d+)?)x$", label)
        if not match:
            continue
        rate = Decimal(match[1])
        if rate or ("免费" in label and not NO_FREE.search(label)):
            choices.append((rate, label, item))
    return choices


class TaskUI:
    def __init__(self, window, config, guard):
        self.window = window
        self.config = config
        self.guard = guard
        self.reader = WindowReader(window)
        self.free_button = None
        self.selected = None
        self.editor = None
        self.next_check = 0

    def page(self, trusted=False):
        self.guard()
        page = self.reader.read()
        self.next_check = time.monotonic() + 1.5
        if credit_notice(self.window, trusted_surface=trusted, page=page):
            raise CreditsExhausted("客户端提示")
        return page

    def poll_guard(self):
        self.guard()
        if time.monotonic() >= self.next_check:
            self.page()

    def click(self, control):
        self.guard()
        control.Click(simulateMove=False, waitTime=.06)

    def key(self, keys):
        self.guard()
        u.SendKeys(keys, interval=.001, waitTime=.04)

    def type_text(self, text):
        self.guard()
        literal_input(text)

    def value(self):
        return self.editor.GetValuePattern().Value.translate(INVISIBLE)

    def wait(self, probe, timeout, reason):
        end = time.monotonic() + timeout
        while True:
            self.guard()
            try:
                result = probe()
                if result:
                    return result
            except (LookupError, COMError, OSError):
                pass  # stale element while Chromium replaces a panel
            if time.monotonic() >= end:
                raise RuntimeError(reason)
            time.sleep(.06)

    def blank_page(self):
        diagnostic = {}
        def probe():
            page = self.page()
            edit = clean_editor(self.window, diagnostic, page=page)
            if edit is not None and model_button(page):
                self.editor = edit
                return page
        try:
            return self.wait(probe, 12, "未确认空白任务页或模型按钮。")
        except CreditsExhausted:
            raise
        except RuntimeError as exc:
            raise SystemExit(str(exc) + diagnostic.get("reason", "") + " 已停止，未发送本条任务。")

    def choose(self, page, rows):
        current, button = model_button(page)
        if current == self.free_button and not blocked(page):
            info("复用免费模型", current)
            self.selected = current
            return Decimal(0)

        self.free_button = None
        self.selected = None
        self.click(button)
        opened_at = time.monotonic()

        def menu():
            opened = self.page(trusted=True)
            choices = options(opened)
            # Slow clients may render the paid rows slightly earlier.
            if choices and (any(rate == 0 for rate, _, _ in choices) or time.monotonic() - opened_at >= .6):
                return opened, choices
        opened, choices = self.wait(menu, 4, "未识别到模型列表，未发送。")
        if blocked(page) or blocked(opened):
            choices = [x for x in choices if x[0] > 0]
        if not choices:
            self.key("{Esc}")
            raise RuntimeError("免费模型额度不足，未发送。")
        rate, label, item = min(choices, key=lambda x: (
            x[0], 0 if "Hy4.1 flash" in x[1] or "MiniMax-M3.1-Flash" in x[1] else 1))
        if rate:
            if self.config.get("allowPaid") is not True:
                self.key("{Esc}")
                raise RuntimeError("没有可用的免费模型，已禁止付费发送。")
            if any(not r["done"] for r in rows):
                self.key("{Esc}")
                return None
            check_paid(rows, self.config["budget"])
        shown = current[len(MODEL_PREFIX):].strip()
        if shown not in AUTO_MODES and re.fullmatch(
                re.escape(shown) + r"(?: new)?(?: 限时免费| 免费)? \d+(?:\.\d+)?x", label):
            self.key("{Esc}")
        else:
            if item.BoundingRectangle.width() == 0:
                item.GetScrollItemPattern().ScrollIntoView()
            if item.Name != label:
                raise RuntimeError("模型列表发生变化，未发送。")
            self.click(item)

        def chosen():
            refreshed = self.page(trusted=True)
            if options(refreshed):
                return None
            candidate = model_button(refreshed)
            if not candidate:
                return None
            name = candidate[0][len(MODEL_PREFIX):].strip()
            if name in AUTO_MODES or not (label == name or label.startswith(name + " ")):
                return None
            if not rate and blocked(refreshed):
                return None
            return candidate[0]
        self.selected = self.wait(chosen, 4, "无法确认已选模型，未发送。")
        if not rate:
            self.free_button = self.selected
        info("已核对模型", label)
        # Opening the menu may have replaced the edit control.
        self.blank_page()
        return rate

    def select_skill(self, name):
        self.click(self.editor)
        self.key("/")
        self.wait(lambda: self.value().strip() == "/", 3, "技能菜单未就绪，未发送。")
        self.type_text(name)
        pattern = re.compile("^" + re.escape(name) + r"(?:\s|$)")

        def matching_item():
            page = self.page()
            if self.value().strip() not in ("/", "/" + name):
                return None
            for label, item in page["ListItemControl"]:
                if pattern.match(label) and item.BoundingRectangle.width() > 0 and pattern.match(item.Name):
                    return item
        item = self.wait(matching_item, 6, "未找到技能「" + name + "」，未发送。")
        self.click(item)

        def selected():
            return (self.value().strip() == name and
                    find(self.page(), "ButtonControl", name) is not None)
        self.wait(selected, 4, "未确认选中技能「" + name + "」，未发送。")

    def prepare(self, job, rows):
        info("start", job["id"], "attempt", job["attempt"])
        start = time.monotonic()
        tab = self.wait(lambda: find(self.page(), "TabItemControl", "新建任务"), 4, "找不到新建任务。")
        self.click(tab)
        page = self.blank_page()
        ready = time.monotonic()
        rate = self.choose(page, rows)
        chosen = time.monotonic()
        if rate is not None:
            self.select_skill(job["name"])
            self.click(self.editor)
            self.key("{Ctrl}{End}")
            self.type_text(job["prompt"])
            info(job["id"], f"新建 {ready-start:.2f}s 模型 {chosen-ready:.2f}s 技能和输入 {time.monotonic()-chosen:.2f}s")
        return rate

    def send(self, job, reserve):
        expected = job["name"] + job["prompt"]
        def ready():
            if self.value() != expected:
                return None
            page = self.page()
            current = model_button(page)
            if not current or current[0] != self.selected:
                raise RuntimeError("模型在编辑期间发生变化，保留草稿，未发送。")
            if self.free_button and blocked(page):
                raise RuntimeError("免费额度不足，保留草稿，未发送。")
            if find(page, "ButtonControl", job["name"]) is None:
                return None
            button = find(page, "ButtonControl", "发送")
            return button if button and button.IsEnabled and not button.IsOffscreen else None
        button = self.wait(ready, 4, "任务文本、技能或发送按钮未确认，未发送。")
        self.guard()
        if self.value() != expected or button.Name != "发送":
            raise RuntimeError("发送前控件发生变化，保留草稿，未发送。")
        reserve()
        button.Click(simulateMove=False, waitTime=.06)
        info(job["id"], "submitted")
