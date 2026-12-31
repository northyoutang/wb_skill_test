"""One foreground editor. Start another verified task as soon as a slot opens."""
from _ctypes import COMError
import ctypes
from datetime import datetime
from decimal import Decimal
import re
import time

import uiautomation as u

from scheduler import CreditsExhausted, check_paid, info, quota_refusal
from wb_window import (WindowReader, clean_editor, credit_notice, home_shortcut, is_hy,
                       model_button, model_text, visible)

NO_FREE = re.compile(r"暂时用尽|免费(?:额度|次数)(?:已经|已)?(?:用尽|用完|耗尽|不足|超出频率限制|达到上限)|已达免费上限")
INVISIBLE = str.maketrans("", "", "\ufeff\u200b\u2060\n\r")
SEND_TIMEOUT = 12
SEND_LABEL = re.compile(
    r"(?:发送(?:消息)?|send(?: message)?)"
    r"(?:\s*(?:[(（\[]\s*)?(?:ctrl\s*\+\s*)?(?:enter|回车)(?:\s*[)）\]])?)?", re.I)


def display_text(value):
    # Chromium can expose NBSP instead of regular spaces in a rich editor.
    return (value or "").translate(INVISIBLE).replace("\xa0", " ").replace("\u202f", " ")


def prompt_body(value, name):
    # The selected skill is independently verified as an actual UI chip.
    # Its accessible representation can be its name, an object, or nothing.
    text = display_text(value).strip(" \u3000\ufffc")
    if text.startswith(name):
        text = text[len(name):]
    return text.strip(" \u3000\ufffc")


def draft_value(edit, name, *, include_body):
    pattern = edit.GetValuePattern()
    if not pattern or pattern.IsReadOnly:
        raise LookupError("输入框尚不可读写")
    value = display_text(pattern.Value)
    # Some rich editors expose only the chip in ValuePattern. Never use
    # TextPattern to override a nonempty, conflicting question.
    if include_body and not prompt_body(value, name):
        get_text = getattr(edit, "GetTextPattern", None)
        text = get_text() if get_text else None
        if text:
            value = display_text(text.DocumentRange.GetText(-1))
    return value


def skill_chip(page, name, window):
    return next((obj for label, obj in page["ButtonControl"]
                 if display_text(label).strip() == name and visible(obj, window)), None)


def send_label(label, control):
    label = display_text(label).strip()
    if not label:  # Some Chromium builds put the icon's tooltip in HelpText.
        label = display_text(getattr(control, "HelpText", "")).strip()
    return bool(SEND_LABEL.fullmatch(label))


def send_button(page, window):
    candidates = [obj for label, obj in page["ButtonControl"] if label and send_label(label, obj)]
    if not candidates:
        candidates = [obj for label, obj in page["ButtonControl"] if not label and send_label(label, obj)]
    if not candidates:
        return None, "未识别"
    shown = [obj for obj in candidates if visible(obj, window)]
    if not shown:
        return None, "不可见"
    enabled = [obj for obj in shown if obj.IsEnabled]
    if not enabled:
        return None, "未启用"
    if len(enabled) != 1:
        return None, "存在多个可用按钮"
    return enabled[0], "可用"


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


def new_task_page(page, window):
    # After a skill is picked, 5.14.2 replaces the shortcut row with
    # recommendations. The "新建任务" sidebar item exists in conversations too.
    shortcut = find(page, "ButtonControl", "创作文档")
    if shortcut and visible(shortcut, window):
        return True
    tab = find(page, "TabItemControl", "新建任务")
    if not tab:
        return False
    labels = [label for label, obj in page["TextControl"] + page["ButtonControl"]
              if ("为你推荐" in label or "我帮你" in label) and visible(obj, window)]
    if any(re.fullmatch(r"为你推荐|WorkBuddy[,，]?我帮你", "".join(label.split())) for label in labels):
        return True
    get_selection = getattr(tab, "GetSelectionItemPattern", None)
    selection = get_selection() if get_selection else None
    return bool(selection and selection.IsSelected)


RATE = re.compile(r"(\d+(?:\.\d+)?)x", re.I)


def model_rate(label, *, missing=True):
    # True reserves for possible credits. A plain button may omit its price
    # even when the menu already confirmed a free rate for this model.
    text = model_text(label)
    rates = RATE.findall(text)
    if len(rates) > 1 or NO_FREE.search(text) or any(t in text for t in ("已用尽", "已用完", "消耗积分")):
        return True
    return Decimal(rates[0]) if rates else missing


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
    return any((NO_FREE.search(model_text(label)) or model_text(label) == "消耗积分") and not obj.IsOffscreen
               for kind in ("TextControl", "ButtonControl")
               for label, obj in page[kind])


def options(page):
    return [(model_rate(label), label, item) for label, item in page["ListItemControl"]
            if is_hy(label)]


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
        self.credit_confirmed = False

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
        pattern = self.editor.GetValuePattern()
        if not pattern or pattern.IsReadOnly:
            raise LookupError("输入框尚不可读写")
        return display_text(pattern.Value)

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
                raise RuntimeError(reason() if callable(reason) else reason)
            time.sleep(.06)

    def blank_page(self):
        diagnostic = {}
        def probe():
            page = self.page()
            edit = clean_editor(self.window, diagnostic, page=page)
            if not model_button(page):
                diagnostic["reason"] = diagnostic.get("reason", "") + "未能唯一识别模型选择按钮。"
                return None
            if edit is None:
                return None
            self.editor = edit
            return page
        try:
            return self.wait(probe, 12, "未确认空白任务页或模型按钮。")
        except CreditsExhausted:
            raise
        except RuntimeError as exc:
            raise SystemExit(str(exc) + diagnostic.get("reason", "") + " 已停止，未发送本条任务。")

    def using_hy(self):
        return is_hy(self.selected)

    def _offer(self, page):
        button = credit_button(page)
        if button is None:
            return None
        current = model_button(page)
        if not current or not is_hy(current[0]) or not is_hy(current[1].Name):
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

    def pending_offer(self, job):
        """Without a refusal log, require the original task marker in the open
        conversation. Never infer identity from a title or a previous click."""
        if not self.hy_credits or self.credit_confirmed:
            return None
        page = self.page()
        if credit_button(page) is None or new_task_page(page, self.window):
            return None
        # WorkBuddy may split the marker across several accessible text nodes.
        prefix = job["prompt"].split(" ", 1)[0]
        text = "".join(display_text(label) for label, obj in page["TextControl"]
                       if not obj.IsOffscreen and obj.BoundingRectangle.width() > 0)
        text = "".join(text.split())
        if (text.count(prefix) != 1 or len(re.findall(r"【CX[A-Z]+-\d+】", text)) != 1
                or text.count("【QA-") != prefix.count("【QA-")):
            return None
        if not any(s in text for s in ("免费额度", "频率限制", "usage_limit_exceeded", "任务被中断")):
            return None
        return self._offer(page)

    def continue_pending(self, job, reserve):
        button = self.pending_offer(job)
        if button is None:
            return False
        self.free_button = None
        self._click_credit(button, reserve)
        self.credit_confirmed = True
        info(job["id"], "原会话先出现限额提示，已点击积分续用，等待真实日志，不重发问题")
        return True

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
            if model and is_hy(model[0]) and credit_button(after) is None:
                return model[0]
        self.selected = self.wait(confirmed, 5, "未确认本条积分续用，未发送。")
        self.credit_confirmed = True
        if not draft:
            self.blank_page()
        return True  # paid reservation, not an estimated price

    def _credit_ready(self, rows):
        if not self.hy_credits:
            raise RuntimeError("Hy4.1 flash 未确认免费，积分续用未启用，已禁止付费发送。")
        if any(not r["done"] for r in rows):
            return False
        check_paid(rows, self.config["budget"])
        return True

    def _use_model(self, name, rate, rows):
        self.free_button = None
        self.selected = None
        if not is_hy(name):
            raise RuntimeError("未确认 Hy4.1 flash，未发送。")
        if rate and not self._credit_ready(rows):
            return None
        self.selected = name
        if not rate:
            self.free_button = name
        info("已核对模型", name, "按可能消耗积分处理" if rate else "免费")
        return rate

    def choose(self, page, rows, *, draft=False):
        self.credit_confirmed = False
        offered = credit_button(page) is not None
        reset = (panel_reset(page) if offered else None) or self.quota_until
        if reset and time.time() >= reset:
            self.free_button = None
            info("免费额度已到重置时间，恢复免费模型检查")
            if offered:
                # A newly opened editor can briefly retain the previous turn's banner.
                def refreshed_editor():
                    fresh = self.page(trusted=True)
                    if model_button(fresh) and credit_button(fresh) is None:
                        return fresh
                page = self.wait(refreshed_editor, 4, "已到重置时间，旧积分面板仍未消失，未点击。")
                if not draft:
                    page = self.blank_page()
            self.quota_until = None
        current_model = model_button(page)
        if not current_model:
            raise RuntimeError("无法唯一确认当前模型，未发送。")
        current, button = current_model
        if credit_button(page) is not None:
            return self._enable_new_turn(page, rows, draft=draft)
        already_hy = is_hy(current)
        if already_hy:
            # 5.14.2 may keep Hy selected with a 暂时用尽 badge but expose
            # neither a rate nor a credit button until after the first send.
            if blocked(page) or self.quota_until:
                return self._use_model(current, True, rows)
            displayed = model_rate(current, missing=None)
            if displayed is not None:
                return self._use_model(current, displayed, rows)
            if current == self.free_button:
                self.selected = current
                info("复用免费模型", current)
                return Decimal(0)

        self.free_button = self.selected = None
        self.click(button)
        opened_at = time.monotonic()

        def menu():
            opened = self.page(trusted=True)
            choices = options(opened)
            if choices or (opened["ListItemControl"] and time.monotonic() - opened_at >= .6):
                return opened, choices
        try:
            opened, choices = self.wait(menu, 4, "未识别到模型列表，未发送。")
        except CreditsExhausted:
            raise
        except RuntimeError:
            # Some builds expose the selected model but no accessible menu rows.
            if not already_hy or not self.hy_credits:
                raise
            self.key("{Esc}")
            fresh = self.page(trusted=True)
            selected = model_button(fresh)
            if not selected or not is_hy(selected[0]) or options(fresh):
                raise
            if credit_button(fresh) is not None:
                return self._enable_new_turn(fresh, rows, draft=draft)
            return self._use_model(selected[0], True, rows)
        if len(choices) != 1:
            self.key("{Esc}")
            raise RuntimeError("没有唯一的 Hy4.1 flash 选项，禁止付费或切换其他模型，未发送。")
        rate, label, item = choices[0]
        if already_hy:
            self.key("{Esc}")
        else:
            if not item.IsEnabled:
                self.key("{Esc}")
                raise RuntimeError("Hy4.1 flash 选项不可用，未切换到其他模型。")
            if rate and not self._credit_ready(rows):
                self.key("{Esc}")
                return None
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
            if candidate and is_hy(candidate[0]):
                return refreshed, candidate[0]
        fresh, selected = self.wait(chosen, 4, "无法确认已选 Hy4.1 flash，未发送。")
        if not draft:
            fresh = self.blank_page()
            selected = model_button(fresh)[0]
        if credit_button(fresh) is not None:
            return self._enable_new_turn(fresh, rows, draft=draft)
        if blocked(fresh) or (already_hy and blocked(opened)):
            rate = True
        else:
            rate = model_rate(selected, missing=rate)
        return self._use_model(selected, rate, rows)

    def select_skill(self, name):
        # A model change can replace the editor or restore a draft. Rebind
        # to the current empty composer before sending any keystrokes.
        page = self.blank_page()
        if not is_hy(model_button(page)[0]):
            raise RuntimeError("选择技能前模型已改变，未输入。")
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
            page = self.page()
            if skill_chip(page, name, self.window) is None:
                return False
            return self._match_editor(page, name, "")[0] is not None
        self.wait(selected, 8, "未确认选中技能「" + name + "」，未发送。")

    def _match_editor(self, page, name, prompt):
        """Bind only the unique editor containing the expected draft, never a search field."""
        expected = display_text(prompt)
        matches = []
        observed = []
        for _, edit in page["EditControl"]:
            try:
                if not visible(edit, self.window):
                    continue
                value = draft_value(edit, name, include_body=bool(prompt))
                if not prompt and value.strip() != name:
                    continue
                body = prompt_body(value, name)
                if body == expected:
                    matches.append(edit)
                else:
                    diff = next((i for i, pair in enumerate(zip(body, expected))
                                 if pair[0] != pair[1]), min(len(body), len(expected)))
                    observed.append((diff, len(body)))
            except (LookupError, COMError, OSError):
                continue  # Chromium can replace individual controls during layout.
        if len(matches) == 1:
            self.editor = matches[0]
            return self.editor, "完整"
        if matches:
            return None, "存在多个相同草稿"
        if observed:
            common, size = max(observed)
            return None, f"不符(实读{size}字/预期{len(expected)}字，首处差异第{common+1}字)"
        return None, "输入框不可读或不可见"

    def _same_draft(self, page, job):
        return (new_task_page(page, self.window) and
                skill_chip(page, job["name"], self.window) is not None and
                self._match_editor(page, job["name"], job["prompt"])[0] is not None)

    def prepare_recovery(self, job, rows):
        # Never create a new conversation or type into a different draft here.
        page = self.page()
        current = model_button(page)
        if (not current or not is_hy(current[0]) or credit_button(page) is not None
                or home_shortcut(page) is None or not self._same_draft(page, job)):
            raise RuntimeError("未确认原任务的完整草稿、技能和模型，未补发。")
        return self.choose(page, rows, draft=True)

    def prepare(self, job, rows):
        info("start", job["id"], "attempt", job["attempt"])
        start = time.monotonic()
        # A pre-send failure leaves no reservation. On resume a matching
        # draft can be reused, but still requires model and send validation.
        if self.last_sent is None:
            page = self.page()
            if model_button(page) and self._same_draft(page, job):
                info(job["id"], "已核对本批次完整草稿，复用并重新检查模型")
                return self.choose(page, rows, draft=True)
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
            # Allow the editor to process longer Unicode input on slower PCs.
            for offset in range(0, len(job["prompt"]), 48):
                if offset:
                    time.sleep(.04)
                self.type_text(job["prompt"][offset:offset+48])
            if self.hy_credits and not self.credit_confirmed and self.using_hy():
                draft = self.page()
                model = model_button(draft)
                if credit_button(draft) is not None:
                    def confirmed_draft():
                        fresh = self.page()
                        return fresh if self._same_draft(fresh, job) else None
                    fresh = self.wait(confirmed_draft, SEND_TIMEOUT, "积分续用前无法核对问题和技能，未发送。")
                    if credit_button(fresh) is not None:
                        rate = self._enable_new_turn(fresh, rows, draft=True)
                elif not rate and model and (blocked(draft) or model_rate(model[0], missing=False)):
                    rate = self._use_model(model[0], True, rows)
            info(job["id"], f"新建 {ready-start:.2f}s 模型 {chosen-ready:.2f}s 技能和输入 {time.monotonic()-chosen:.2f}s")
        return rate

    def send(self, job, reserve, *, recovery=False):
        status = "界面控件读取中断"
        def ready():
            nonlocal status
            page = self.page()
            if recovery and home_shortcut(page) is None:
                raise RuntimeError("原草稿页已改变，未补发。")
            current = model_button(page)
            if not current:
                status = "模型按钮尚未出现"
                return None
            if not self.using_hy() or not is_hy(current[0]):
                raise RuntimeError("模型在编辑期间发生变化，保留草稿，未发送。")
            if credit_button(page) is not None or (self.free_button and
                    (blocked(page) or model_rate(current[0], missing=False))):
                if self.hy_credits and not self.credit_confirmed:
                    return recheck
                raise RuntimeError("免费额度或积分确认状态发生变化，保留草稿，未发送。")
            chip = skill_chip(page, job["name"], self.window)
            edit, text_state = self._match_editor(page, job["name"], job["prompt"])
            button, button_state = send_button(page, self.window)
            status = (f"问题文本={text_state}，技能标签={'已确认' if chip else '未识别'}，"
                      f"发送按钮={button_state}")
            if edit is None or chip is None or button is None:
                return None
            self.guard()
            actual = draft_value(edit, job["name"], include_body=True)
            if (prompt_body(actual, job["name"]) != display_text(job["prompt"])
                    or display_text(chip.Name).strip() != job["name"] or not visible(chip, self.window)
                    or current[1].Name != current[0]
                    or not send_label(button.Name, button) or not visible(button, self.window) or not button.IsEnabled):
                status = "点击前控件状态改变，重新核对"
                return None
            # Calling the UIA action directly avoids a cursor move to a stale
            # screen coordinate when the composer changes height in VMware.
            get_invoke = getattr(button, "GetInvokePattern", None)
            invoke = get_invoke() if get_invoke else None
            if invoke is None and not visible(button, self.window, require_hit=True):
                status = "发送按钮中心未命中，检查遮挡或缩放"
                return None
            return button, invoke
        recheck = object()
        button = self.wait(ready, SEND_TIMEOUT, lambda:
            f"{job['id']} 发送前检查超时（{SEND_TIMEOUT}秒），{status}。已保留草稿，未发送。")
        if button is recheck:
            self.free_button = None
            info(job["id"], "Hy4.1 flash 额度状态改变，保留草稿重新核对，尚未发送")
            return False
        button, invoke = button
        # Persist before the one action. Even an unsuccessful Invoke can
        # have reached the client, so never follow it with a second click.
        self.guard()
        reserve()
        if invoke is not None:
            if not invoke.Invoke(waitTime=.06):
                info(job["id"], "发送控件未返回成功，不重复点击")
        else:
            button.Click(simulateMove=False, waitTime=.06)
        self.last_sent = (job["id"], job["attempt"])
        info(job["id"], "已尝试发送，等待 WorkBuddy 日志确认", "UIA" if invoke is not None else "鼠标")
        return True
