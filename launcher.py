"""Exclusive, clean start. Keep WorkBuddy source logs and the delivery queue intact."""
import contextlib
import json
from pathlib import Path
import os
import re
import runpy
import sqlite3
import subprocess
import sys
import time
import traceback
import uuid

from skillboard.integration import read, write, preflight, machine
from skillboard.reporter import identity, Rejected

ROOT=Path(__file__).resolve().parent
TEXT_OUTPUTS=('run.log','five-test.log','WB700-live.csv','进度.md','SB.log')
JSON_OUTPUTS={
    'jobs.json':[], 'remaining.json':[], 'records.json':[],
    'WB700-batches.json':[], 'WB700-summary.json':[], 'WB700-reviewed.json':[],
    'WB700-cache.json':{}, 'SB-evidence.json':[],
}


def reset(root,agent=None,home=None):
    # Only explicit project files. Reject links and directories before touching any file.
    root=root.resolve()
    targets=[root/n for n in (*TEXT_OUTPUTS,*JSON_OUTPUTS,'WB-active.json','WB.stop','batch.json')]
    reports=root/'reports'
    if reports.is_symlink() or reports.resolve()!=reports:
        raise ValueError('拒绝清理链接目录 reports')
    generated=[p for p in reports.glob('QA-*.json') if re.fullmatch(r'QA-[0-9a-f]{32}-\d+\.json',p.name)]
    for path in generated:
        if path.is_symlink() or not path.is_file() or path.stat().st_nlink!=1:
            raise ValueError('证据文件为链接，未清理')
    for path in targets:
        if (path.is_symlink() or path.resolve().parent!=root or
                (path.exists() and (not path.is_file() or path.stat().st_nlink!=1))):
            raise ValueError('拒绝清理链接或非普通文件 '+path.name)
    for path in targets:
        if path.is_file():
            with path.open('r+b'):
                pass
    for report in generated:
        report.unlink()
    for name in TEXT_OUTPUTS:
        (root/name).write_bytes(b'')
    for name,value in JSON_OUTPUTS.items():
        write(root/name,value)
    (root/'WB.stop').unlink(missing_ok=True)
    batch={'tag':uuid.uuid4().hex[:16],'start':int(time.time()*1000)-60000}
    if agent:
        batch['board']={'run':uuid.uuid4().hex,'agent':agent,'machine':machine(home or Path.home())}
    write(root/'WB-active.json',dict(tag=batch['tag'],active={},retry_at={}))
    write(root/'batch.json',batch)
    return batch


def main():
    import win32event,win32api
    os.chdir(ROOT)
    lock=win32event.CreateMutex(None,False,r'Local\WB700Runner')
    if win32api.GetLastError()==183:
        print("已有任务正在运行，未清空任何文件。请先停止旧进程。")
        return 1
    resume='--resume' in sys.argv
    try:
        config=read(ROOT/'config.json')
        auth=identity(config,optional=True)
        if resume:
            if not (ROOT/'batch.json').is_file():
                raise ValueError('没有旧批次，请运行 start.bat')
            batch=read(ROOT/'batch.json')
            board=batch.get('board')
            if board and (not auth or board['agent']!=auth[0] or board['machine']!=machine(Path.home())):
                raise ValueError('此批次与当前设备身份不同。不要切换身份续跑。')
        else:
            batch=reset(ROOT,auth[0] if auth else None)
            print('已清空本工程上轮结果和日志，创建新批次 '+batch['tag']+'。')
        if subprocess.run(['node','WB700.cjs','--check-skills']).returncode:
            return 1
        if batch.get('board'):
            preflight(ROOT,config,Path.home())
        else:
            print('此批次仅用于本地测试，无 SkillBoard 填报。')
    except (ValueError,OSError,Rejected,sqlite3.Error,KeyError,TypeError) as exc:
        if type(exc) in (ValueError,Rejected):
            print('未启动：'+str(exc))
        else:
            print('未启动，请检查配置格式、网络、日志目录或关闭占用报表的程序。',type(exc).__name__)
        return 1
    print('请保持 WorkBuddy 在前台。执行详情见 run.log。',flush=True)
    result=0
    with (ROOT/'run.log').open('a',encoding='utf8',buffering=1) as log:
        with contextlib.redirect_stdout(log),contextlib.redirect_stderr(log):
            try:
                print('批次',batch['tag'],'续跑' if resume else '从第 1 条开始')
                sys.argv=['wb.py']
                runpy.run_path(str(ROOT/'wb.py'),init_globals={'_launcher_lock':lock},run_name='__main__')
            except SystemExit as exc:
                if exc.code:
                    result=1
                    print(str(exc))
            except KeyboardInterrupt:
                print('用户中止。')
                result=130
            except Exception:
                result=1
                traceback.print_exc()
            finally:
                from board import scan
                try:
                    scan(ROOT,config)
                except Exception as exc:
                    print('结束时刷新未完成，使用 report.bat 重新检查。',type(exc).__name__)
                    result=1
    if result:
        print('\n'.join((ROOT/'run.log').read_text(encoding='utf8').splitlines()[-5:]))
    print('测试已停止。查看 WB700-live.csv 和进度.md。使用 skillboard.bat 验收和填报。')
    return result


if __name__=='__main__':
    sys.exit(main())
