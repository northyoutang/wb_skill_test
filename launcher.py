"""Exclusive, clean start. Keep WorkBuddy source logs and the delivery queue intact."""
import contextlib
import errno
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

from skillboard.integration import read, write, preflight, machine, Monitor, validate_skills
from skillboard.auto import finalize
from board import scan, snapshot_of
from skillboard.reporter import identity, Rejected, ServiceError

ROOT=Path(__file__).resolve().parent
TEXT_OUTPUTS=('run.log','five-test.log','WB700-live.csv','进度.md','SB.log')
JSON_OUTPUTS={
    'jobs.json':[], 'remaining.json':[], 'records.json':[],
    'WB700-batches.json':[], 'WB700-summary.json':[], 'WB700-reviewed.json':[],
    'WB700-cache.json':{}, 'SB-evidence.json':[], 'SB-auto.json':{},
}


def check_outputs(root):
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
    for path in targets+generated:
        if path.is_file():
            with path.open('r+b'):
                pass
    return generated


def reset(root,agent=None,home=None):
    generated=check_outputs(root)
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


def close_batch(root, config, batch, reason, skills):
    if not batch.get('board') or not reason:
        scan(root,config)
        return ('本次停止未触发自动提交。' if batch.get('board') else '本地测试模式。'), 0
    if (read(root/'config.json')!=config or read(root/'skills.json')!=skills or
            read(root/'batch.json').get('board')!=batch['board']):
        raise ValueError('测试期间配置或批次改变，未自动提交。')
    snapshot=snapshot_of(root)
    monitor=Monitor(root,config)
    try:
        if (root/'WB.stop').exists() and reason!='check':
            monitor.collect(snapshot)
            return '收到停止指令，未自动提交。', 0
        return finalize(monitor,snapshot,reason)
    finally:
        monitor.close()


def io_hint(exc):
    # Avoid echoing request data, proxy credentials or arbitrary local paths.
    code=getattr(exc,'winerror',None)
    name=Path(exc.filename2 or exc.filename or '').name
    allowed=(*TEXT_OUTPUTS,*JSON_OUTPUTS,'WB-active.json','WB.stop','batch.json','config.json','skills.json','.skillboard')
    target='文件 '+name+'。' if name in allowed else ''
    if code in (32,33):
        hint='文件被占用，请关闭相关程序后重试。'
    elif isinstance(exc,PermissionError) or code==5:
        hint='访问被拒绝，请检查写入权限，并关闭可能占用文件的 Excel 等程序。'
    elif exc.errno==errno.ENOSPC or code==112:
        hint='磁盘空间不足，请清理空间后重试。'
    elif isinstance(exc,FileNotFoundError):
        hint='找不到文件或目录，请检查工程是否完整。'
    else:
        hint='请运行 check-start.bat 单独复查启动步骤。'
    detail=f'WinError {code}' if code is not None else f'errno {exc.errno}' if exc.errno else type(exc).__name__
    return target+hint+'（'+detail+'）'


def main():
    os.chdir(ROOT)
    args=set(sys.argv[1:])
    exclusive={'--check-config','--check-start','--finish','--enable-hy41'}
    if (args - exclusive - {'--resume','--retry-draft','--test-one','--test-two'}
            or (args & exclusive and len(args)>1) or {'--test-one','--test-two'} <= args):
        print('启动参数有误，未创建或清空批次。')
        return 1
    check_only='--check-config' in sys.argv
    check_start='--check-start' in sys.argv
    if not check_only:
        import win32event,win32api
        lock=win32event.CreateMutex(None,False,r'Local\WB700Runner')
        if win32api.GetLastError()==183:
            print("已有任务正在运行，未清空任何文件。请先停止旧进程。")
            return 1
    finish_only='--finish' in sys.argv
    retry_draft='--retry-draft' in sys.argv
    test_limit=2 if '--test-two' in args else 1 if retry_draft or '--test-one' in args else None
    resume='--resume' in sys.argv or finish_only or retry_draft or test_limit is not None
    stage='读取本机配置'
    try:
        config=read(ROOT/'config.json')
        if not isinstance(config,dict):
            raise ValueError('config.json 最外层必须是 JSON 对象 { ... }。')
        if not check_only and '--enable-hy41' in sys.argv:
            path=ROOT/'config.json'
            if path.is_symlink() or path.stat().st_nlink!=1:
                raise ValueError('配置文件不是独立的本机文件。')
            config['hy41UseCreditsOnLimit']=True
            write(path,config)
            print('已启用 Hy4.1 flash 限额后逐条消耗积分。未启动任务。关闭时将 hy41UseCreditsOnLimit 改为 false。')
            return 0
        if type(config.get('times')) is not int or not 1 <= config['times'] <= 1000:
            raise ValueError('config.json 中的 times 必须是 1 到 1000 之间的整数')
        if type(config.get('hy41UseCreditsOnLimit', False)) is not bool:
            raise ValueError('hy41UseCreditsOnLimit 只能是 true 或 false')
        if not finish_only and (type(config.get('budget')) is not int or not 1 <= config['budget'] <= 2000):
            raise ValueError('config.json 中的 budget 必须是 1 到 2000 之间的整数')
        if type(config.get('concurrency',1)) is not int or config.get('concurrency',1)<1:
            raise ValueError('config.json 中的 concurrency 必须是正整数')
        if config.get('hy41UseCreditsOnLimit') and not finish_only and not check_only:
            print('已启用 Hy4.1 flash 限额后逐条消耗积分，批次预算',config['budget'],'，预留 100 积分。')
        auth=identity(config,optional=True)
        use_board=bool(auth)
        if resume:
            stage='读取原批次'
            if not (ROOT/'batch.json').is_file():
                raise ValueError('没有旧批次，请运行 start.bat')
            batch=read(ROOT/'batch.json')
            if not isinstance(batch,dict) or not batch.get('tag'):
                raise ValueError('batch.json 缺少有效的批次编号，请核对本机进度。')
            board=batch.get('board')
            if board and (not auth or board['agent']!=auth[0] or board['machine']!=machine(Path.home())):
                raise ValueError('此批次与当前设备身份不同。不要切换身份续跑。')
            use_board=bool(board)
        # Parse here first so syntax errors include a location without printing input.
        stage='读取技能配置'
        skills=read(ROOT/'skills.json')
        preview=['node','WB700.cjs','--check-skills']
        if not resume:
            preview.append('--fresh')
        stage='启动 Node.js 技能检查'
        if subprocess.run(preview,cwd=ROOT).returncode:
            return 1
        if check_only:
            stage='离线核对已安装技能'
            if use_board:
                if config.get('allowPaid') is not False:
                    raise ValueError('使用 SkillBoard 时请设置 allowPaid 为 false')
                validate_skills(ROOT,Path.home())
            print('配置离线检查通过。未联网、未清空记录、未发送任务。')
            return 0
        if finish_only:
            if not use_board:
                raise ValueError('本批次仅限本地测试，不可填报。')
            print('只核对当前批次。达到条件时提交有效证据，不创建 WorkBuddy 任务。')
        elif use_board:
            stage='检查 SkillBoard 和本机填报队列'
            print('正在核对已安装技能、SkillBoard 身份及本机队列。',flush=True)
            preflight(ROOT,config,Path.home())
        else:
            print('此批次仅用于本地测试，无 SkillBoard 填报。')
        if not resume:
            stage='复查配置'
            if read(ROOT/'config.json')!=config or read(ROOT/'skills.json')!=skills:
                raise ValueError('检查期间配置已改变，未清空旧批次，请重新启动。')
            stage='检查报表、日志及批次文件'
            if check_start:
                check_outputs(ROOT)
                print('启动自检通过。未清空记录、未新建批次、未发送任务或提交报告。')
                return 0
            stage='清理旧输出并创建批次'
            batch=reset(ROOT,auth[0] if auth else None)
            print('已清空本工程上轮结果和日志，创建新批次 '+batch['tag']+'。')
        if resume and not finish_only:
            stage='清除原批次停止标记'
            (ROOT/'WB.stop').unlink(missing_ok=True)
        stage='打开运行日志'
        log_file=(ROOT/'run.log').open('a',encoding='utf8',buffering=1)
    except (ValueError,OSError,Rejected,sqlite3.Error,KeyError,TypeError) as exc:
        prefix='检查失败，' if check_only or check_start else '未启动，'
        if isinstance(exc,ServiceError):
            print(prefix+'SkillBoard 身份检查失败。'+str(exc)+' 原批次未清空。可运行 check-skillboard.bat 复查。')
        elif type(exc) in (ValueError,Rejected):
            print(prefix+str(exc))
        elif isinstance(exc,FileNotFoundError) and stage=='启动 Node.js 技能检查':
            print(prefix+'未找到 node 命令，请检查 Node.js 是否已安装并加入 PATH。')
        elif isinstance(exc,sqlite3.Error):
            print(prefix+stage+'失败，请检查用户目录下 .skillboard 的权限和数据库占用情况。',
                  getattr(exc,'sqlite_errorname','SQLite'))
        elif isinstance(exc,OSError):
            print(prefix+stage+'失败。'+io_hint(exc))
        else:
            print(prefix+stage+'失败，请核对本机文件格式。',type(exc).__name__)
        return 1
    if not finish_only:
        print('请保持 WorkBuddy 在前台。执行详情见 run.log。',flush=True)
        if test_limit:
            print('本次最多发送',test_limit,'条问题，保留原批次，不自动填报。',flush=True)
    result=0
    reason=None
    summary=''
    with log_file as log:
        with contextlib.redirect_stdout(log),contextlib.redirect_stderr(log):
            try:
                if finish_only:
                    reason='check'
                else:
                    print('批次',batch['tag'],'续跑' if resume else '从第 1 条开始')
                    sys.argv=['wb.py']
                    options={'_launcher_lock':lock, '_retry_draft':retry_draft,
                             '_limit':test_limit or sys.maxsize}
                    outcome=runpy.run_path(str(ROOT/'wb.py'),init_globals=options,run_name='__main__')
                    if not test_limit:
                        reason=outcome.get('finish_reason')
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
                try:
                    summary,status=close_batch(ROOT,config,batch,reason,skills)
                    print(summary)
                    result=result or status
                except Exception as exc:
                    summary='结束处理未完成。请用 skillboard.bat 检查队列，再运行 finish.bat 核对本批次。'
                    print(summary,str(exc) if type(exc)==ValueError else type(exc).__name__)
                    result=1
    if result:
        print('\n'.join((ROOT/'run.log').read_text(encoding='utf8').splitlines()[-5:]))
    elif summary:
        print(summary)
    if reason=='credits':
        print('WorkBuddy 账户积分耗尽，停止本批测试。')
    elif reason=='finished':
        print('已完成本批指定测试次数。')
    elif not finish_only:
        print('本批测试已暂停，保留进度，可使用 resume.bat 继续。')
    print('查看 WB700-live.csv、进度.md 和 SB-evidence.json。')
    return result


if __name__=='__main__':
    sys.exit(main())
