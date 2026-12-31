"""Locate the desktop client. Running this file alone never submits a task."""
import ctypes
from _ctypes import COMError
import re
from pathlib import Path
import time

import uiautomation as u
import win32api as api
import win32gui as g
import win32process


def app_name(hwnd):
    pid = win32process.GetWindowThreadProcessId(hwnd)[1]
    process = api.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    try:
        buf = ctypes.create_unicode_buffer(32768)
        size = ctypes.c_ulong(len(buf))
        if not ctypes.windll.kernel32.QueryFullProcessImageNameW(
                ctypes.c_void_p(int(process)), 0, buf, ctypes.byref(size)):
            raise ctypes.WinError()
        return Path(buf.value).name.lower()
    finally:
        process.Close()


def candidates():
    windows = []
    denied = False

    def collect(hwnd, _):
        nonlocal denied
        try:
            if not g.IsWindowVisible(hwnd) or not g.GetClassName(hwnd).startswith("Chrome_WidgetWin"):
                return
            if "workbuddy" not in g.GetWindowText(hwnd).casefold():
                return
            if app_name(hwnd) not in {"workbuddy-app.exe", "workbuddy.exe"}:
                return
            a, b, c, d = g.GetWindowRect(hwnd)
            windows.append(((c-a)*(d-b), hwnd))
        except (api.error, OSError) as exc:
            if exc.winerror == 5:
                denied = True

    g.EnumWindows(collect, None)
    return [hwnd for _, hwnd in sorted(windows, reverse=True)], denied


def wait_for_window(timeout=60, *, check_only=False):
    end = time.monotonic() + timeout
    last = None
    activated = set()
    while True:
        if not check_only and Path("WB.stop").exists():
            raise SystemExit("已停止等待 WorkBuddy。")
        handles, denied = candidates()
        message = "未找到 WorkBuddy 桌面窗口。请从开始菜单打开 WorkBuddy，或从托盘恢复主窗口。浏览器中的开放平台不能用于此脚本。"
        if denied and not handles:
            message = "无法读取窗口进程。请确认已打开 WorkBuddy 桌面端，并让客户端和脚本以同一用户、相同权限运行。"
        for hwnd in handles:
            message = "已找到 WorkBuddy 桌面端，尚未找到“新建任务”。请登录、展开主窗口并确认使用中文界面。"
            try:
                if g.IsIconic(hwnd):
                    if check_only:
                        message = "已找到 WorkBuddy 桌面端，但窗口已最小化。请展开窗口后重新自检，start.bat 运行时会自动还原窗口。"
                        continue
                    g.ShowWindow(hwnd, 9)
                if not check_only and hwnd not in activated:
                    activated.add(hwnd)
                    try:
                        g.SetForegroundWindow(hwnd)
                    except api.error:
                        print("请手动将 WorkBuddy 主窗口切换到前台。", flush=True)
                window = u.ControlFromHandle(hwnd)
                if window.TabItemControl(Name="新建任务").Exists(1.5, 0.15):
                    print("已识别 WorkBuddy 桌面端和“新建任务”控件。", flush=True)
                    return window
            except (api.error, OSError, LookupError):
                continue
        if time.monotonic() >= end:
            raise SystemExit("窗口检查未通过，未提交任务。" if message == last else message)
        if message != last:
            print(message, flush=True)
            last = message
        time.sleep(1)


HINT = "今天帮你做些什么"
_INVISIBLE = str.maketrans("", "", "\ufeff\u200b\u2060")


def editor_text(value):
    # Chromium may put a BOM before the placeholder after the tab gets focus.
    return " ".join((value or "").translate(_INVISIBLE).split())


# Chromium may combine status badges with the accessible model name.
# Keep the model match exact, including when a legacy price is absent.
MODEL_PREFIX = re.compile(r"^\s*(?:Select\s+model|选择模型)\s*[:：]\s*\S", re.I)
HY_MODEL = re.compile(
    r"(?:(?:Selectmodel|选择模型)[:：])?Hy4\.1-?flash"
    r"(?:new|限时免费|免费|消耗积分|(?:免费(?:额度|次数))?(?:暂时用尽|已用尽|已用完)|\d+(?:\.\d+)?x)*", re.I)


def model_text(label):
    return re.sub(r"[\s()（）【】\[\]]", "", editor_text(label))


def is_hy(label):
    return bool(HY_MODEL.fullmatch(model_text(label)))


def model_button(page):
    buttons = page["ButtonControl"]
    candidates = [(name, obj) for name, obj in buttons if MODEL_PREFIX.match(name)]
    if not candidates:
        candidates = [(name, obj) for name, obj in buttons if is_hy(name)]
    return candidates[0] if len(candidates) == 1 else None


_PLACEHOLDER = re.compile(HINT + r"[？?]?(?:[@＠]添加上下文[，,]?[/／]调用技能(?:与指令)?)?")


def is_placeholder(value):
    return bool(_PLACEHOLDER.fullmatch(editor_text(value).replace(" ", "")))


def is_blank(value, placeholder):
    text = editor_text(value)
    return is_placeholder(text) if text else is_placeholder(placeholder)


def visible(control, window=None, *, require_hit=False):
    box = control.BoundingRectangle
    if box.width() <= 0 or box.height() <= 0:
        return False
    if window is None:
        return not getattr(control, "IsOffscreen", False)
    x, y = (box.left + box.right) // 2, (box.top + box.bottom) // 2
    frame = window.BoundingRectangle
    if not (frame.left <= x < frame.right and frame.top <= y < frame.bottom):
        return False
    if not require_hit and not getattr(control, "IsOffscreen", False):
        return True
    # A virtual display can have stale accessibility visibility information.
    # Resolve the center to the same element or its child. Never click by
    # screen position or accept a different window sitting over the editor.
    hit = u.ControlFromPoint(x, y)
    for _ in range(4):
        if hit is None:
            break
        if u.ControlsAreSame(hit, control):
            return True
        hit = hit.GetParentControl()
    return False


CREDIT_NOTICE = (
    r"(?i)^\s*(?:您的?|你(?:的)?|当前|本月|WorkBuddy\s*)*"
    r"(?:(?:账户|帐户|可用|剩余|账号|个人|总)*积分(?:余额|余量)?\s*"
    r"(?:已经|已全部|已)?(?:用完|用尽|耗尽|不足|为零|消耗完)"
    r"|已(?:用完|用尽|耗尽)(?:全部|所有|账户)?积分"
    r"|(?:(?:账户|帐户|可用|剩余|当前)+积分(?:余额)?|积分余额)\s*(?:为|[:：])?\s*0(?:\.0+)?(?![\d.])"
    r"|(?:insufficient|not enough) credits?\b|(?:you are )?out of credits\b)"
    r"(?:\s*|[，,。.!！：:\s].{0,120})$"
)


_CONTROL_KINDS = ("EditControl", "TextControl", "ButtonControl", "ListItemControl", "TabItemControl")
_CONTROL_NAMES = {getattr(u.ControlType, kind): kind for kind in _CONTROL_KINDS}


class WindowReader:
    """Read labels together instead of walking Chromium once for each lookup."""
    def __init__(self, window):
        self.window = window
        self.cache = None
        self.fast = True

    def _read_native(self):
        if self.cache is None:
            # uiautomation 2.0.29 exposes its COM client through this module.
            from uiautomation.uiautomation import _AutomationClient
            client = _AutomationClient.instance().IUIAutomation
            cache = client.CreateCacheRequest()
            cache.AddProperty(u.PropertyId.ControlTypeProperty)
            cache.AddProperty(u.PropertyId.NameProperty)
            self.condition = client.CreateTrueCondition()
            self.cache = cache
        # TreeScope_Descendants. The cache is rebuilt for every UI state.
        items = self.window.Element.FindAllBuildCache(4, self.condition, self.cache)
        page = {kind: [] for kind in _CONTROL_KINDS}
        for i in range(items.Length):
            element = items.GetElement(i)
            kind = _CONTROL_NAMES.get(element.CachedControlType)
            if kind:
                control = getattr(u, kind)(element=element)
                page[kind].append((element.CachedName or "", control))
        return page

    def read(self):
        if self.fast:
            try:
                page = self._read_native()
                if page["TabItemControl"] or page["ButtonControl"]:
                    return page
            except (AttributeError, ImportError, TypeError, NotImplementedError):
                self.fast = False
                print("当前 UIA 不支持批量读取，改用逐项查找。", flush=True)
            except (COMError, OSError):
                pass  # Chromium may have replaced the view mid-read.
        page = {kind: [] for kind in _CONTROL_KINDS}
        for item, _ in u.WalkControl(self.window, maxDepth=40):
            kind = item.ControlTypeName
            if kind in page:
                page[kind].append((item.Name or "", item))
        return page


def credit_notice(window, *, trusted_surface=False, page=None):
    """Only count visible WorkBuddy notices, never a line in a conversation."""
    if page is not None:
        return any(_credit_visible(window, item, trusted_surface)
                   for name, item in page["TextControl"] if re.match(CREDIT_NOTICE, name))
    item = window.TextControl(RegexName=CREDIT_NOTICE)
    return item.Exists(0.12, 0.06) and _credit_visible(window, item, trusted_surface)


def _credit_visible(window, item, trusted_surface):
    try:
        if item.IsOffscreen or item.BoundingRectangle.width() <= 0:
            return False
        if trusted_surface:  # Owned modal or the blank new-task model selector.
            return True
        for _ in range(8):
            if item is None:
                break
            if item.AriaRole in ("alert", "alertdialog", "dialog", "status") or item.ControlTypeName in (
                    "StatusBarControl", "ToolTipControl"):
                return True
            if item.ControlTypeName == "WindowControl":
                return item.NativeWindowHandle != window.NativeWindowHandle
            if item.AriaRole in ("article", "log", "textbox", "document"):
                break
            item = item.GetParentControl()
    except (LookupError, OSError, COMError):
        return False
    return False


def home_shortcut(page):
    # 5.14.2 replaces the document shortcuts with recommendations after a
    # skill is selected. Neither a chat mentioning "为你推荐" nor a tab alone
    # identifies the new-task page.
    buttons = page["ButtonControl"]
    docs = [obj for name, obj in buttons if name == "创作文档"]
    if len(docs) == 1:
        return docs[0]
    if any(name == "当前对话不再推荐" for name, _ in buttons):
        labels = [obj for name, obj in page["TextControl"] if name == "为你推荐"]
        if len(labels) == 1:
            return labels[0]
    return None


def _composer_layout(editor, page):
    """5.14.2 can draw the placeholder without a UIA text node. Require
    the new-task shortcut above and the model selector under this editor."""
    model = model_button(page)
    shortcut = home_shortcut(page)
    if not model or shortcut is None:
        return False
    doc, button = shortcut.BoundingRectangle, model[1].BoundingRectangle
    if any(box.width() <= 0 or box.height() <= 0 for box in (doc, button)):
        return False
    # Relative to the toolbar height, so scaled displays need no pixel offsets.
    unit = max(doc.height(), button.height())
    return (editor.width() >= 2 * doc.width()
            and all(editor.left <= (b.left+b.right)/2 <= editor.right for b in (doc, button))
            and doc.top < editor.top <= doc.bottom + 4*unit
            and editor.top < button.top <= editor.bottom + 5*unit)


def _editor_hint(editor, label, hints):
    if is_placeholder(label):
        return label
    box = editor.BoundingRectangle
    for name, hint in hints:
        rect = hint.BoundingRectangle
        if (min(box.right, rect.right) > max(box.left, rect.left)
                and min(box.bottom, rect.bottom) > max(box.top, rect.top)):
            return name
    help_text = getattr(editor, "HelpText", "")
    if is_placeholder(help_text):
        return help_text
    for prop in (getattr(editor, "AriaProperties", "") or "").split(";"):
        key, _, value = prop.partition("=")
        if key.strip().lower() in ("placeholder", "aria-placeholder") and is_placeholder(value):
            return value
    return ""


def clean_editor(window, diagnostic=None, *, page=None):
    """Identify one empty composer. A placeholder must never override draft text."""
    if diagnostic is not None:
        diagnostic.clear()
    frame = window
    if page is None:
        ready = window.ButtonControl(Name="创作文档").Exists(0.4)
        frame = None
    else:
        ready = home_shortcut(page) is not None
    if not ready:
        if diagnostic is not None:
            diagnostic["reason"] = "未看到“创作文档”或推荐技能栏，请切换到新建任务页并关闭弹窗。"
        return None
    if page is None:
        controls = [item for item, _ in u.WalkControl(window, maxDepth=40)]
        page = {kind: [(item.Name, item) for item in controls if item.ControlTypeName == kind]
                for kind in ("EditControl", "TextControl", "ButtonControl")}
    hints = [(name, item) for name, item in page["TextControl"] if is_placeholder(name)]
    candidates = []
    drafts = writable = 0
    for label, editor in page["EditControl"]:
        if not visible(editor, frame) or not getattr(editor, "IsEnabled", True):
            continue
        if (re.search(r"搜索|查找|search|find", label, re.I)
                or getattr(editor, "AriaRole", "") == "searchbox"):
            continue
        pattern = editor.GetValuePattern()
        if not pattern or pattern.IsReadOnly:
            continue
        writable += 1
        value = editor_text(pattern.Value)
        if value and not is_placeholder(value):
            drafts += 1
            continue
        # Chromium can leave ValuePattern empty while TextPattern contains a draft.
        get_text = getattr(editor, "GetTextPattern", None)
        text_pattern = get_text() if get_text else None
        text = editor_text(text_pattern.DocumentRange.GetText(-1)) if text_pattern else ""
        if text and not is_placeholder(text):
            drafts += 1
            continue
        if is_blank(text, value or _editor_hint(editor, label, hints)):
            candidates.append((editor, "输入框提示"))
        elif _composer_layout(editor.BoundingRectangle, page):
            candidates.append((editor, "新建任务布局和空白内容"))
    if len(candidates) == 1:
        editor, method = candidates[0]
        if diagnostic is not None:
            diagnostic["method"] = method
        return editor
    if diagnostic is not None:
        if candidates:
            reason = "发现多个可能的任务输入框，请关闭搜索框或多余面板。"
        elif drafts:
            reason = "输入框内有草稿或其他内容，请先保存草稿，再打开空白任务页。"
        elif writable:
            reason = "未能通过提示或模型工具栏定位任务输入框，请展开新建任务页。"
        else:
            reason = "未找到可见且可编辑的任务输入框。"
        diagnostic["reason"] = f"{reason}（可编辑 {writable}，匹配 {len(candidates)}）"
    return None


if __name__ == "__main__":
    window = wait_for_window(10, check_only=True)
    page = WindowReader(window).read()
    selected = model_button(page)
    if selected and is_hy(selected[0]):
        print("当前模型已确认是 Hy4.1 flash。")
    elif selected:
        print("已识别模型选择按钮，当前未选中 Hy4.1 flash。")
    else:
        print("未能唯一识别模型选择按钮，可切换到新建任务页检查。")
    diagnostic = {}
    if clean_editor(window, diagnostic, page=page) is not None:
        print("已找到空白任务输入框，识别依据为" + diagnostic["method"] + "。")
    else:
        print(diagnostic["reason"])
    print("窗口检查结束，未点击、输入或发送任务。")
