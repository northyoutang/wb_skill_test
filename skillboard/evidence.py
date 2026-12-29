"""Read one WorkBuddy turn, prepare a minimal report locally. No network calls."""
import json, hashlib, re, math
from pathlib import Path
from datetime import datetime,timezone

ROOT=Path(__file__).resolve().parents[1]
def check(ok,reason):
    if not ok: raise ValueError(reason)
def sha(v):return hashlib.sha256(v.encode('utf8')).hexdigest()
def stamp(v):return datetime.fromtimestamp(v/1000,timezone.utc).isoformat(timespec='milliseconds')
def message(e):return ''.join(c.get('text','') for c in e.get('content',[]) if isinstance(c,dict))
def find_log(folder,ident,specified):
    if specified:
        f=Path(specified).resolve()
        check(f.is_relative_to(folder) and f.suffix=='.jsonl','仅接受当前用户 WorkBuddy 项目目录中的 JSONL')
        return f
    candidates=sorted(folder.glob('*/*.jsonl'),key=lambda f:f.stat().st_mtime,reverse=True)[:80]
    found=[f for f in candidates if ident.encode() in f.read_bytes()]
    check(len(found)==1,'最近日志里无法唯一定位编号，请核对后用 --log 指定原始日志')
    return found[0]
def extract(events,ident,skill):
    users=[e for e in events if e.get('role')=='user']
    check(len(users)==1,'需要独立的单条用户任务')
    user=users[0];session=user.get('sessionId')
    q=re.findall(r'<user_query>(.*?)</user_query>',message(user),re.S)
    check(session and len(q)==1 and q[0].count('【'+ident+'】')==1,'会话或用户输入中的编号不符')
    later=events[events.index(user)+1:]
    terminal=[e for e in later if e.get('type')=='acp-terminal-state']
    check(len(terminal)==1 and terminal[0].get('stopReason')=='end_turn','没有正常完成的终态')
    end=terminal[0];later=later[:later.index(end)]
    check(not end.get('sessionId') or end['sessionId']==session,'终态会话不符')
    for kind in ('function_call','function_call_result'):
        hits=[e for e in later if e.get('type')==kind and e.get('name')=='Skill']
        check(len(hits)==1 and hits[0].get('sessionId')==session,'需要同一会话且只有一次 Skill 调用和回执')
    calls={};pairs=[]
    for i,e in enumerate(later):
        if e.get('sessionId')!=session or e.get('name')!='Skill':continue
        cid=e.get('callId')
        if not cid:continue
        if e.get('type')=='function_call':
            args=e.get('arguments',{})
            if isinstance(args,str):args=json.loads(args)
            if args.get('skill')==skill['key']:calls[cid]=e
        if e.get('type')=='function_call_result' and cid in calls and e.get('status')=='completed' and e.get('id'):
            line=e.get('output',{}).get('text','').split('\n')[0].strip().replace(chr(92),'/')
            if line.startswith('Base directory for this skill: ') and line.endswith('/'+skill['key']):
                pairs.append((i,calls.pop(cid),e))
    check(len(pairs)==1 and not calls,'未找到唯一成功的目标 Skill 调用与回执，请人工核验')
    i,call,receipt=pairs[0]
    replies=[e for e in later[i+1:] if e.get('type')=='message' and e.get('role')=='assistant' and e.get('sessionId')==session and e.get('status')=='completed' and message(e).strip()]
    check(replies,'未找到回执之后的最终回复')
    answer=replies[-1]
    times=[x['timestamp'] for x in (user,call,receipt,answer,end)]
    check(times==sorted(times) and times[-1]>times[0],'事件时间次序异常')
    evidence=dict(session=session,callId=call['callId'],receiptId=receipt['id'],start=stamp(times[0]),end=stamp(times[-1]),inputHash=sha(q[0]),outputHash=sha(message(answer)))
    data=dict(id=ident,account=skill['author'],skill=skill['name'],seconds=round((times[-1]-times[0])/1000,3))
    bills=[e.get('providerData') or {} for e in events]
    bills=[x for x in bills if (x.get('rawUsage') or {}).get('credit') is not None]
    if bills:
        data['credits']=round(sum(float(x['rawUsage']['credit']) for x in bills),6)
        check(math.isfinite(data['credits']) and data['credits']>=0,'计费信息异常')
        if bills[0].get('model'):data['model']=bills[0]['model']
    return data,evidence


def validate_install(skill, home):
    directory = home/'.workbuddy'/'skills'/skill['key']
    check((directory/'SKILL.md').is_file(), '本机未安装目标技能')
    meta = directory/'_skillhub_meta.json'
    check(meta.is_file(), '缺少技能版本元数据')
    installed = json.loads(meta.read_text(encoding='utf-8-sig'))
    for field in ('name', 'version', 'skillId'):
        check(installed.get(field) == skill[field], '本机技能与平台目录不一致，检查 '+field)


def inspect_row(row, job, catalog, home, log=None):
    """Validate the scheduler row against the actual on-disk turn, not the CSV."""
    check(not row.get('imported') and row.get('log'), '迁移记录或缺少本机日志')
    check(row.get('done') and not row.get('error'), '会话未正常结束')
    check(job and job.get('qaId') and job['id'] == row['id'], '找不到本批次用例')
    ident=job['qaId']
    check(re.fullmatch(r'QA-[0-9a-f]{32}',ident), '证据编号不合规')
    skill=catalog.get(job['skill'])
    check(skill and skill['name']==job['name'] and row['skill']==skill['key'], '目录与目标技能不匹配')
    validate_install(skill, home)
    source=find_log((home/'.workbuddy'/'projects').resolve(),ident,log or row['log'])
    events=[json.loads(line) for line in source.read_text('utf-8-sig').splitlines() if line.strip()]
    data,ev=extract(events,ident,skill)
    user=next(e for e in events if e.get('role')=='user')
    query=re.search(r'<user_query>(.*?)</user_query>',message(user),re.S)[1].strip()
    check(query.endswith(job['prompt']) and query.count('【QA-')==1,'原始输入与任务不一致')
    check(ev['receiptId']==row['receipt'] and row['count']==1,'原始回执不唯一或与记录不一致')
    final=next(e for e in reversed(events) if e.get('type')=='message' and e.get('role')=='assistant'
               and e.get('sessionId')==ev['session'] and e.get('status')=='completed' and message(e).strip())
    joined='\n'.join(c.get('text','') for c in final['content'] if isinstance(c,dict))
    check(sha(message(final))==ev['outputHash'] and joined==row['answer'],'原始回复与记录不一致')
    check(data.get('credits')==0 and data.get('model'), '模型或免费额度依据不足，留在本地')
    check('free' in data['model'].lower() or row.get('freeSelected') is True, '模型未标明免费')
    n=row['attempt']
    check(type(n)==int and 1<=n<=100000, '尝试序号异常')
    data.update(n=n)
    question=job['prompt'].split('】',2)[-1].partition(' ')[2]
    case=sha(skill['skillId']+'|'+''.join(question.split()))
    return data,ev,case


def make_report(data, ev, skill, result, summary, key):
    check(result in ('初检符合','初检异常'), '只支持初检符合或初检异常')
    text=summary.strip()
    check(1<=len(text)<=120 and not re.search(r'[\x00-\x1f]',text),'摘要应为 1 至 120 字的单行文字')
    check(not (key and key in text) and not re.search(
        r'(?i)SB_KEY|Bearer\s|(?:token|password|api.?key)\s*[:=]|[A-Z]:[\\/]|[0-9a-z_-]{30,}|1[3-9]\d{9}|[\w.-]+@[\w.-]+', text),
        '摘要可能含密钥、路径或个人信息，请脱敏')
    note='本地日志初检 | '+skill['skillId']+' | '+json.dumps(ev,separators=(',',':'),ensure_ascii=False)+' | '+text
    check(len(note)<=800,'证据备注过长')
    return dict(data,result=result,note=note)
