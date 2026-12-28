"""Locate the desktop client. Running this file alone never submits a task."""
import ctypes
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


def is_blank(value, placeholder):
    text = editor_text(value)
    prompt = editor_text(placeholder)
    if prompt.startswith(HINT):
        return not text or text == prompt
    return text in (HINT, HINT + "？", HINT + "?")


def clean_editor(window, diagnostic=None):
    """Require a new-task page and the placeholder in this specific editor."""
    if not window.ButtonControl(Name="创作文档").Exists(0.4):
        if diagnostic is not None:
            diagnostic["reason"] = "未看到“创作文档”，请切换到新建任务页并关闭弹窗。"
        return None
    controls = [item for item, _ in u.WalkControl(window, maxDepth=40)
                if item.ControlTypeName in ("EditControl", "TextControl")]
    hints = [item for item in controls if item.ControlTypeName == "TextControl"
             and editor_text(item.Name).startswith(HINT)]
    reason = "未找到可编辑的任务输入框。"
    for editor in controls:
        if editor.ControlTypeName != "EditControl":
            continue
        box = editor.BoundingRectangle
        if box.width() <= 0 or box.height() <= 0:
            continue
        pattern = editor.GetValuePattern()
        if not pattern or pattern.IsReadOnly:
            continue
        value = pattern.Value or ""
        placeholder = ""
        for hint in hints:
            rect = hint.BoundingRectangle
            if (min(box.right, rect.right) > max(box.left, rect.left)
                    and min(box.bottom, rect.bottom) > max(box.top, rect.top)):
                placeholder = hint.Name
                break
        if is_blank(value, placeholder):
            return editor
        reason = ("输入框内有草稿或其他内容。请先保存草稿，再打开空白任务页。"
                  if editor_text(value) else "输入框中未显示新建任务提示，请确认页面已加载。")
    if diagnostic is not None:
        diagnostic["reason"] = reason
    return None


if __name__ == "__main__":
    window = wait_for_window(10, check_only=True)
    print("当前页面可见模型选择按钮" if window.ButtonControl(
        RegexName="^Select model:").Exists(0.8) else "当前页面未显示模型选择按钮，可切换到新建任务页检查。")
    print("已找到空白任务输入框。" if clean_editor(window) is not None
          else "当前不是空白任务页，或页面尚未就绪。可切换至“新建任务”后再次检查。")
    print("窗口检查结束，未点击、输入或发送任务。")
