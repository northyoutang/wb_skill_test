"""Batch ownership, strict local evidence checks and review status."""
import json
import os
from pathlib import Path

from .evidence import check, inspect_row, validate_install, sha
from .jsonio import read
from .reporter import Client, identity


def write(path, value):
    tmp=path.with_suffix('.'+str(os.getpid())+'.tmp')
    tmp.write_text(json.dumps(value,ensure_ascii=False,indent=2),encoding='utf-8')
    tmp.replace(path)


def catalog():
    entries=read(Path(__file__).with_name('catalog.json'))
    if not isinstance(entries,list) or not all(isinstance(s,dict) and
            all(isinstance(s.get(k),str) and s[k] for k in ('key','name','version','skillId','author'))
            for s in entries):
        raise ValueError('skillboard/catalog.json 的技能映射不完整，请检查工程文件。')
    return {s['key']:s for s in entries}


def validate_skills(root,home):
    book=catalog()
    for s in read(root/'skills.json'):
        if s.get('enabled',True):
            entry=book.get(s['id'])
            check(entry and entry['name']==s['name'],s['name']+' 不匹配 SkillBoard 清单')
            try:
                validate_install(entry,home)
            except ValueError as exc:
                raise ValueError(s['name']+' '+str(exc)) from None


def preflight(root,config,home):
    auth=identity(config,optional=True)
    if not auth:
        print('未配置 SkillBoard，使用本地测试模式，未连接平台。')
        return None
    check(config.get('allowPaid') is False,'使用 SkillBoard 时请设置 allowPaid 为 false')
    validate_skills(root,home)
    client=Client(config,home)
    try:
        agent=client.ping()
        check(not client.status()['pending'],'存在未确认的填报，请先运行 skillboard.bat 处理补报队列')
        print('SkillBoard 已连接，执行端 '+agent+'，无积压。完成计划或 WorkBuddy 积分耗尽时自动提交有效证据。')
        return agent
    finally:
        client.db.close()


def local_context(root, config, home):
    batch=read(root/'batch.json')
    board=batch.get('board')
    check(board and board.get('agent')==identity(config)[0],
          '本批次不属于当前执行端，历史批次或迁移进度不可填报')
    check(board.get('machine')==machine(home),'仅可填报在本机、本用户下执行的任务')
    return batch


def machine(home):
    import socket
    return sha(socket.gethostname()+'|'+str(home.resolve()))


def review_data(root, config, home, row, job, book, log=None):
    batch=local_context(root,config,home)
    check(job and job.get('qaId') and job['qaId']==row.get('qaId'),'编号与当前任务不符')
    key=sha(batch['board']['run']+'|'+job['id'])[:32]
    check(job['qaId']=='QA-'+key and job['prompt'].startswith('【QA-'+key+'】【'+job['id']+'】'+batch['tag']+' '),
          '任务不属于当前批次')
    return inspect_row(row,job,book,home,log)


class Monitor:
    """Incrementally check the just-completed turns. No network or old-log backfill."""
    def __init__(self,root,config,home=None):
        self.root,self.config,self.home=root,config,home or Path.home()
        self.batch=local_context(root,config,self.home)
        self.book=catalog()
        self.client=Client(config,self.home)
        self.path=root/'SB-evidence.json'
        self.jobs=None
        self.entries={}
        self.cases=set()
        self.receipts=set()
        self.calls=set()

    def collect(self,snapshot,*,verbose=True):
        check(snapshot['tag']==self.batch['tag'],'批次已经改变')
        if self.jobs is None:
            self.jobs={j['id']:j for j in read(self.root/'jobs.json')}
        changed=False
        for row in snapshot['records']:
            if not row['done']:
                continue
            rid=row['id']
            ref=rid+'-'+str(row['attempt'])
            if ref in self.entries:
                # WorkBuddy may finish the very same turn after credit consent.
                if self.entries[ref]['status']!='免费限额中断' or row.get('quotaToken'):
                    continue
            item=dict(id=rid,n=row['attempt'],skill=row['skill'],qaId=row.get('qaId'))
            if row.get('quotaToken'):
                item.update(status='免费限额中断',reason='未产生有效调用，等待续用或重试')
            elif row.get('error'):
                item.update(status='调用失败',reason=str(row['error'])[:60])
            else:
                try:
                    data,ev,case=review_data(self.root,self.config,self.home,row,self.jobs.get(rid),self.book)
                    state=self.client.delivery_state(data['id'],data['n'],case,ev)
                    item.update(evidence=ev,seconds=data['seconds'],credits=data['credits'],model=data['model'])
                    if state:
                        item.update(status=state)
                        if state=='已提交':
                            item['ack']=self.client.acknowledgement(data['id'],data['n'])
                    elif (ev['receiptId'] in self.receipts or ev['callId'] in self.calls or
                          case in self.cases or self.client.duplicate(case,ev,data['id'],data['n'])):
                        item.update(status='待核验',reason='会话、编号、调用或回执已使用')
                    else:
                        item.update(status='待验收',hint=row.get('result',''))
                    self.cases.add(case)
                    self.receipts.add(ev['receiptId'])
                    self.calls.add(ev['callId'])
                except (ValueError,KeyError,TypeError,AttributeError,OSError,IndexError) as exc:
                    item.update(status='待核验',reason=str(exc) if type(exc)==ValueError else '原始日志或元数据无法核验')
            self.entries[ref]=item
            changed=True
            if verbose:
                print('SkillBoard',rid,item['status'],item.get('reason',''),flush=True)
        if changed:
            write(self.path,list(self.entries.values()))
        return list(self.entries.values())

    def close(self):
        self.client.db.close()
