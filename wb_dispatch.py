"""One foreground editor. Start another verified task as soon as a slot opens."""
from _ctypes import COMError
import ctypes
from datetime import datetime
from decimal import Decimal
import re
import time

import uiautomation as u

from scheduler import CreditsExhausted, check_paid, info, quota_refusal
from wb_window import WindowReader, clean_editor, credit_notice

MODEL_PREFIX = "Select model:"
AUTO_MODES = {"快速", "均衡", "极致", "自动", "Auto"}
NO_FREE = re.compile(r"免费(?:额度|次数)(?:已经|已)?(?:用尽|用完|耗尽|不足|超出频率限制|达到上限)|已达免费上限")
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


HY_MODEL = re.compile(r"^Select model:\s*Hy4\.1[\s-]*flash(?:\s+new)?$", re.I)
HY_RATE = re.compile(r"^Hy4\.1[\s-]*flash(?: new)?(?: 限时免费| 免费)? \d+(?:\.\d+)?x$", re.I)
CREDIT_BUTTON = "消耗积分使用该模型"
# WorkBuddy 5.13.2 prepends the help tooltip to the accessible button name.
CREDIT_HINT = "当前已达到免费频控限制，继续使用将消耗积分。频控解除后可继续免费使用。"


def credit_label(name):
    label = "".join(name.split())
    return label in (CREDIT_BUTTON, CREDIT_HINT + CREDIT_BUTTON)


def credit_button(page):
    """Accept only a visible, enabled button, never the adjacent Auto action."""
    candidates = []
    for label, obj in page["ButtonControl"]:
        if credit_label(label) and obj.IsEnabled and not obj.IsOffscreen:
            if obj.BoundingRectangle.width() > 0:
                candidates.append(obj)
    if len(candidates) > 1:
        raise RuntimeError("出现多个积分续用按钮，未点击。")
    return candidates[0] if candidates else None


def panel_reset(page):
    # WorkBuddy renders this deadline in the desktop's local time.
    for label, obj in page["TextControl"]:
        if ("重置" not in label or obj.IsOffscreen or
                not any(t in label for t in ("免费额度", "使用量", "频率限制", "重置后继续使用"))):
            continue
        match = re.search(r"(\d{4}-\d\d-\d\d\s+\d\d:\d\d:\d\d)\s*重置", label)
        if match:
            return datetime.strptime(match[1], "%Y-%m-%d %H:%M:%S").timestamp()
    return None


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
        self.last_sent = None
        self.quota_until = None
        self.hy_credits = config.get("hy41UseCreditsOnLimit") is True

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

    def using_hy(self):
        return bool(HY_MODEL.fullmatch(self.selected or ""))

    def _offer(self, page):
        button = credit_button(page)
        if button is None:
            return None
        current = model_button(page)
        if not current or not HY_MODEL.fullmatch(current[0]):
            raise RuntimeError("不是 Hy4.1 flash 或模型不明确，未点击积分按钮。")
        if not self.hy_credits:
            raise RuntimeError("Hy4.1 flash 免费额度用完，积分续用未启用。")
        deadline = panel_reset(page) or self.quota_until
        if deadline and time.time() >= deadline:
            return None
        self.quota_until = deadline
        return button

    def _click_credit(self, button, reserve=None):
        self.guard()
        if (not credit_label(button.Name) or not button.IsEnabled or button.IsOffscreen
                or button.BoundingRectangle.width() <= 0):
            raise RuntimeError("积分按钮已变化，未点击。")
        if self.quota_until and time.time() >= self.quota_until:
            raise RuntimeError("已到免费额度重置时间，未点击积分按钮，请续跑。")
        if reserve:
            reserve()  # Persist before the click, including across a restart.
        button.Click(simulateMove=False, waitTime=.06)

    def _same_turn(self, page, job, row):
        labels = [label for label, _ in page["TextControl"]]
        prefix = job["prompt"].split(" ", 1)[0]
        batch_marker = prefix[prefix.rfind("【"):]
        if any(prefix in label or batch_marker in label for label in labels):
            return True
        # A long input can be split across accessibility text nodes.
        if any(re.search(r"【CX[A-Z]+-\d+】", label) for label in labels):
            return False
        return (self.last_sent == (job["id"], row["attempt"]) and
                any("任务被中断" in label or "使用量已超出频率限制" in label for label in labels))

    def continue_quota(self, job, row, rows, reserve):
        """Resume an interrupted turn once, using its own UI rather than sending twice."""
        if not self.hy_credits or not quota_refusal(row) or row.get("input") != job["prompt"]:
            return False
        self.free_button = None
        self.quota_until = (row.get("quotaResetAt") or 0) / 1000 or None
        if self.quota_until and time.time() >= self.quota_until:
            info(job["id"], "免费额度已到重置时间，重新核对免费模型")
            return False
        # A previous version may already have navigated to the next draft.
        # Only use in-place recovery if the original conversation is still open.
        deadline = time.monotonic() + (3 if self.last_sent else .6)
        while True:
            page = self.page()
            if self._same_turn(page, job, row):
                button = self._offer(page)
                if button is not None:
                    check_paid(rows, self.config["budget"])
                    self._click_credit(button, reserve)
                    info(job["id"], "Hy4.1 flash 免费限额，原会话点击积分续用")
                    return True
            if time.monotonic() >= deadline:
                info(job["id"], "未找到对应的续用面板，按原编号重新建任务")
                return False
            time.sleep(.1)

    def _enable_new_turn(self, page, rows, *, draft=False):
        """On a blank task the same action can be offered before sending."""
        button = self._offer(page)
        if button is None:
            raise RuntimeError("额度重置后仍显示旧积分面板，请刷新 WorkBuddy 再续跑。")
        if any(not r["done"] for r in rows):
            return None
        check_paid(rows, self.config["budget"])
        self.free_button = None
        self.selected = None
        self._click_credit(button)
        info("Hy4.1 flash 新建任务点击积分续用")
        def confirmed():
            after = self.page(trusted=True)
            model = model_button(after)
            if model and HY_MODEL.fullmatch(model[0]) and credit_button(after) is None:
                return model[0]
        self.selected = self.wait(confirmed, 5, "未确认本条积分续用，未发送。")
        if not draft:
            self.blank_page()
        return True  # paid reservation, not an estimated price

    def choose(self, page, rows):
        offered = credit_button(page) is not None
        reset = (panel_reset(page) if offered else None) or self.quota_until
        if reset and time.time() >= reset:
            self.free_button = None
            info("免费额度已到重置时间，恢复免费模型检查")
            if offered:
                # A newly opened editor can briefly retain the previous turn's banner.
                def refreshed_editor():
                    fresh = self.page(trusted=True)
                    if model_button(fresh) and credit_button(fresh) is None and not blocked(fresh):
                        return fresh
                page = self.wait(refreshed_editor, 4, "已到重置时间，旧积分面板仍未消失，未点击。")
                page = self.blank_page()
            self.quota_until = None
        current, button = model_button(page)
        if credit_button(page) is not None:
            return self._enable_new_turn(page, rows)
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
        # After the first credit confirmation WorkBuddy can replace the free
        # row with "Hy4.1 flash new 0.03x" without rendering another button.
        # Restrict the exception to the exact model and the displayed rate.
        hy_rows = [x for x in choices if HY_RATE.fullmatch(x[1])]
        if self.hy_credits and hy_rows and (HY_MODEL.fullmatch(current) or not any(x[0]==0 for x in choices)):
            choices = hy_rows
        rate, label, item = min(choices, key=lambda x: (
            x[0], 0 if "Hy4.1 flash" in x[1] or "MiniMax-M3.1-Flash" in x[1] else 1))
        paid_hy = bool(rate and self.hy_credits and HY_RATE.fullmatch(label))
        if rate:
            if not paid_hy and self.config.get("allowPaid") is not True:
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
        if paid_hy and not self.using_hy():
            raise RuntimeError("积分模型未确认是 Hy4.1 flash，未发送。")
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
        self.last_sent = None
        page = self.blank_page()
        if self.hy_credits and self.quota_until and time.time() < self.quota_until:
            # The banner is sometimes rendered after the input becomes visible.
            until = time.monotonic() + .6
            while credit_button(page) is None and time.monotonic() < until:
                time.sleep(.1)
                page = self.page(trusted=True)
        ready = time.monotonic()
        rate = self.choose(page, rows)
        chosen = time.monotonic()
        if rate is not None:
            self.select_skill(job["name"])
            self.click(self.editor)
            self.key("{Ctrl}{End}")
            self.type_text(job["prompt"])
            if self.hy_credits and rate is not True and self.using_hy():
                draft = self.page()
                if credit_button(draft) is not None:
                    if any(not r["done"] for r in rows):
                        raise RuntimeError("积分面板延迟出现，仍有未结算任务，保留草稿并暂停。")
                    self.wait(lambda: self.value() == job["name"] + job["prompt"], 3, "积分续用前无法核对问题。")
                    rate = self._enable_new_turn(draft, rows, draft=True)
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
            if credit_button(page) is not None:
                raise RuntimeError("积分面板在编辑期间出现，未确认价格，保留草稿，未发送。")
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
        self.last_sent = (job["id"], job["attempt"])
        info(job["id"], "submitted")
