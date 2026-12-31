"""Windows WorkBuddy launcher entry. User credentials stay in config.json."""
import json
import os
from pathlib import Path
import socket
import ssl
import subprocess
import sys
import time

import uiautomation as u
import win32api as api
import win32gui as g

from scheduler import concurrency_of, info, run, CreditsExhausted
from skillboard.integration import Monitor, read
from wb_dispatch import TaskUI
from wb_window import wait_for_window, credit_notice

if not __debug__:
    raise RuntimeError("Python optimization must be off")
if "_launcher_lock" not in globals():
    raise SystemExit("请双击 start.bat 新建批次，或用 resume.bat 续跑。")
os.chdir(Path(__file__).resolve().parent)
config = read(Path("config.json"))
cap = config["budget"]
if type(cap) is not int or not 1 <= cap <= 2000:
    raise ValueError("budget: 1..2000")
concurrency_of(config)
u.SetGlobalSearchTimeout(1)
w = wait_for_window()
h = w.NativeWindowHandle
monitor = Monitor(Path.cwd(), config) if read(Path("batch.json")).get("board") else None
info("窗口就绪，核对 Hy4.1 flash 模型及额度状态。", h)


def check_stop():
    if api.GetAsyncKeyState(27) & 32768 or Path("WB.stop").exists():
        sys.exit()


def guard():
    while g.GetForegroundWindow() != h:
        check_stop()
        foreground = g.GetForegroundWindow()
        try:
            if foreground and g.GetWindow(foreground, 4) == h:  # GW_OWNER
                if credit_notice(u.ControlFromHandle(foreground), trusted_surface=True):
                    raise CreditsExhausted("客户端弹窗")
        except (api.error, LookupError, OSError):
            pass
        if not g.IsWindow(h):
            raise SystemExit("WorkBuddy 主窗口已关闭，请重新打开后再启动脚本。")
        time.sleep(.3)
    check_stop()


next_report = 0


def refresh(*, recover=False):
    global next_report
    full = time.monotonic() >= next_report
    args = ["node", "WB700.cjs", "--snapshot"]
    if next_report == 0 or recover:
        args.append("--recover-logs")
    if not full:
        args.append("--poll")
    result = subprocess.run(args, stdout=subprocess.PIPE)
    if result.returncode:
        raise SystemExit("读取进度失败，已停止。请运行 check-progress.bat 检查日志和批次。")
    snapshot = json.loads(result.stdout)
    if full:
        next_report = time.monotonic() + 10
    if monitor:
        monitor.collect(snapshot)
    return snapshot


def online():
    try:
        with socket.create_connection(("wb.tencentbuddy.com", 443), timeout=6) as sock:
            with ssl.create_default_context().wrap_socket(sock, server_hostname="wb.tencentbuddy.com"):
                return True
    except OSError as exc:
        info("network unavailable", repr(exc))
        return False


if __name__ == "__main__":
    ui = TaskUI(w, config, guard)
    try:
        finish_reason = run(config, _limit, refresh, ui.poll_guard, online,
                            ui.prepare, ui.send, check_stop, credit_ui=ui, retry_draft=_retry_draft,
                            recover=lambda: refresh(recover=True))
    finally:
        if monitor:
            monitor.close()
