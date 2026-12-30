"""Offline diagnostics only. The session index is never a test receipt."""
import json
from pathlib import Path
import sqlite3


def describe(home, start):
    database = home / ".workbuddy" / "workbuddy.db"
    if not database.is_file():
        return "当前用户未找到 WorkBuddy 会话索引，请核对运行脚本和客户端的 Windows 用户及数据目录。"
    try:
        conn = sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=1)
        try:
            fields = {row[1] for row in conn.execute("PRAGMA table_info(sessions)")}
            transport = "transport" if "transport" in fields else "NULL"
            rows = conn.execute(
                f"SELECT {transport}, status, COUNT(*) FROM sessions "
                "WHERE created_at >= ? GROUP BY 1, 2", (start,)
            ).fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        return "无法只读检查会话索引，可能正在占用或客户端版本不同。未修改客户端数据。"
    total = sum(n for _, _, n in rows)
    local = sum(n for kind, _, n in rows if kind == "local")
    cloud = sum(n for kind, _, n in rows if kind == "cloud")
    completed = sum(n for _, status, n in rows if status == "completed")
    summary = (f"索引中本批开始后新建会话 {total} 个（本地 {local}，云端 {cloud}，"
               f"类型未知 {total-local-cloud}），其中显示完成 {completed} 个。")
    if not total:
        hint = "请检查 Windows 用户、虚拟机日期时间及客户端实际数据目录。"
    elif cloud and not local:
        hint = "仅检测到云端或类型未知的会话，请检查原会话是否在本机保存了日志。"
    else:
        hint = "请在原客户端打开已回复会话，待日志同步后再检查，不要重复发送。"
    return summary + "索引包含其他会话，不能据此计次或填报。" + hint


if __name__ == "__main__":
    try:
        batch = json.loads(Path(__file__).with_name("batch.json").read_bytes())
        print(describe(Path.home(), int(batch["start"])))
    except (OSError, ValueError, TypeError, KeyError):
        print("未读取到当前批次时间或会话索引。")
