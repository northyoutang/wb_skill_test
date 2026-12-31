"""Interactive SkillBoard review. Nothing is uploaded by scan or review."""
import argparse
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
from collections import Counter

from skillboard.auto import submit_completed
from skillboard.evidence import check, make_report
from skillboard.integration import Monitor, read, write, review_data, catalog, validate_skills
from skillboard.reporter import Client, Rejected, ServiceError

ROOT=Path(__file__).resolve().parent


def snapshot_of(root, *, recover=False):
    check((root/'batch.json').exists(),'尚未开始测试。')
    args=['node','WB700.cjs','--snapshot']
    if recover:
        args.append('--recover-logs')
    response=subprocess.run(args,cwd=root,stdout=subprocess.PIPE)
    check(response.returncode==0,'未能刷新日志。')
    return json.loads(response.stdout)


def scan(root,config):
    snapshot=snapshot_of(root)
    if not read(root/'batch.json').get('board'):
        print('旧批次或本地测试模式，仅刷新本机报表。')
        return []
    monitor=Monitor(root,config)
    try:
        entries=monitor.collect(snapshot)
        print('本轮证据统计',dict(Counter(e['status'] for e in entries)))
        return entries
    finally:
        monitor.close()


def choose(items,question):
    if not items:
        print('暂无可选记录。')
        return None
    index=input(question+'（输入序号，回车返回） ').strip()
    if not index:
        return None
    check(index.isdecimal() and 1<=int(index)<=len(items),'序号无效')
    return items[int(index)-1]


def review(client,config,root):
    pending=[item for item in scan(root,config) if item['status']=='待验收']
    book=catalog()
    for i,item in enumerate(pending,1):
        print(i,item['id'],book[item['skill']]['name'],item['hint'])
    item=choose(pending,'请选择待验收记录')
    if not item:
        return
    row=next(r for r in read(root/'records.json') if r['id']==item['id'] and r['attempt']==item['n'])
    job=next(j for j in read(root/'jobs.json') if j['id']==item['id'])
    data,ev,case=review_data(root,config,Path.home(),row,job,book)
    check(ev==item['evidence'],'核验期间原始记录发生变化')
    print('执行端',client.agent,'技能',job['name'],'版本',book[job['skill']]['version'])
    print('问题',job['prompt'],'\n预期',job['expected'] or '请按原任务验收')
    print('实际回复（仅本机显示）\n',row['answer'].replace('\x1b',''))
    result=choose(['初检符合','初检异常'],'1 初检符合，2 初检异常')
    if not result:
        return
    summary=input('用 1 到 120 字概括预期与实测差异，请勿包含原文、密钥或身份信息：')
    payload=make_report(data,ev,book[job['skill']],result,summary,client.key)
    print('以下为准备保存的脱敏报告，尚未提交。')
    print(json.dumps(payload,ensure_ascii=False,indent=2))
    if input('确认保存请输入 Y，其他输入取消：').strip().upper()=='Y':
        client.save(payload,case,ev)
        folder=root/'reports'
        check(folder.resolve()==folder and not folder.is_symlink(),'报告目录不能为链接')
        folder.mkdir(exist_ok=True)
        target=folder/(payload['id']+'-'+str(payload['n'])+'.json')
        write(target,payload)
        print('已保存到本机数据库和 reports/'+target.name+'，尚未发送。')


def show(status):
    if 'added' in status:
        print('本次新增',status['added'],'次，平台重复回执',status['duplicates'],'条')
    print('已制表',status['prepared'],'已确认',status['confirmed'],'待补报',status['pending'],
          '其中被拒收',status['errors'])
    if status['errors']:
        print('请核实身份、编号和拒收原因后再选择重试。')
    return 2 if status['pending'] else 0


def submit(client):
    items=[r for r in client.reports() if not r[3]]
    for i,(ident,n,raw,_) in enumerate(items,1):
        d=json.loads(raw)
        print(i,ident,n,d['account'],d['skill'],d['result'])
    selection=choose(items,'请选择单条本机报告')
    if not selection:
        return 0
    ident,n,raw,_=selection
    print('执行端',client.agent,'平台',client.url)
    print(json.dumps(json.loads(raw),ensure_ascii=False,indent=2))
    if input('确认向 SkillBoard 发送这条报告请输入 SEND，其他输入取消：').strip()!='SEND':
        return 0
    return show(client.report(ident,n))


def submit_current(root,config):
    import win32event,win32api
    # Same mutex as start/resume/finish. Hold the handle through the last
    # receipt so the current batch cannot be cleared halfway through.
    lock=win32event.CreateMutex(None,False,r'Local\WB700Runner')
    check(win32api.GetLastError()!=183,'测试或提交仍在运行，请等脚本退出后再运行 submit.bat。')
    check((root/'batch.json').is_file(),'没有当前批次，请在原测试电脑的工程目录中运行。')
    check(read(root/'batch.json').get('board'),'本批次未绑定 SkillBoard 执行端，不能填报。')
    monitor=Monitor(root,config)
    try:
        print('正在核对本机原始日志和平台回执。不会新建 WorkBuddy 任务或清空批次。',flush=True)
        snapshot=snapshot_of(root,recover=True)
        def confirm():
            try:
                return input('核对执行端和数量后，输入 SEND 并回车提交，直接回车取消。 ').strip()=='SEND'
            except EOFError:
                return False
        message,rc=submit_completed(monitor,snapshot,confirm)
        print(message)
        return rc
    except KeyboardInterrupt:
        print('已中断，原批次已保留。请用 skillboard.bat 选 5 查看状态，若有待补报请运行 flush.bat。')
        return 130
    finally:
        monitor.close()


def cli():
    p=argparse.ArgumentParser()
    p.add_argument('action',nargs='?',default='menu',
                   choices=['menu','scan','review','report','ping','status','flush','submit-completed'])
    p.add_argument('--watch',action='store_true')
    p.add_argument('--retry',action='store_true')
    args=p.parse_args()
    config=read(ROOT/'config.json')
    if args.action=='submit-completed':
        return submit_current(ROOT,config)
    if args.action=='scan':
        scan(ROOT,config)
        return 0
    client=Client(config)
    try:
        while True:
            op=args.action
            if op=='menu':
                print('\nSkillBoard · '+client.agent)
                show(client.status())
                print('1 检查连接和身份    2 验收并保存一条    3 核对并上报一条')
                print('4 补报待发队列      5 查询状态          6 重试已拒收项')
                print('7 每30秒补报        8 刷新本机证据      0 退出')
                selected=input('请输入序号：').strip()
                if selected in ('0',''):
                    return 0
                op={'1':'ping','2':'review','3':'report','4':'flush','5':'status',
                    '6':'flush','7':'flush','8':'scan'}.get(selected)
                args.retry=selected=='6'
                args.watch=selected=='7'
            rc=0
            if op=='ping':
                print('身份匹配',client.ping())
                validate_skills(ROOT,Path.home())
                print('已启用技能的名称、ID 和版本匹配。')
                rc=show(client.status())
            elif op=='scan':
                scan(ROOT,config)
            elif op=='review':
                review(client,config,ROOT)
            elif op=='report':
                rc=submit(client)
            elif op=='status':
                rc=show(client.status())
                for ident,n,raw,confirmed in client.reports():
                    print(ident,n,json.loads(raw)['skill'],'已确认' if confirmed else '未确认')
                for (err,) in client.db.execute("SELECT err FROM queue WHERE err IS NOT NULL"):
                    print(err if err.startswith('HTTP ') and err[5:].isdigit() else '有拒收记录')
            elif op=='flush':
                if args.retry and input('确认已解决拒收原因，重发全部拒收项请输入 RETRY：').strip()!='RETRY':
                    return 0
                while True:
                    try:
                        result=client.flush(args.retry)
                        args.retry=False
                        rc=show(result)
                        if not args.watch or result['errors'] or not result['pending']:
                            break
                    except OSError:
                        if not args.watch:
                            raise
                        print('网络不可用，等待恢复。')
                    time.sleep(30)
            if args.action!='menu':
                return rc
    finally:
        client.db.close()


if __name__=='__main__':
    try:
        sys.exit(cli())
    except KeyboardInterrupt:
        sys.exit(130)
    except (ValueError,Rejected,KeyError,TypeError,OSError,sqlite3.Error,StopIteration) as exc:
        print(str(exc) if type(exc) in (ValueError,Rejected,ServiceError) else
              '未完成。请检查配置、网络或本地队列。错误类型 '+type(exc).__name__)
        sys.exit(1)
