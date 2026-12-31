"""Read one WorkBuddy turn, prepare a minimal report locally. No network calls."""
import json, hashlib, re, math
from pathlib import Path
from datetime import datetime,timezone

from .jsonio import read

ROOT=Path(__file__).resolve().parents[1]
def check(ok,reason):
    if not ok: raise ValueError(reason)
def sha(v):return hashlib.sha256(v.encode('utf8')).hexdigest()
def stamp(v):return datetime.fromtimestamp(v/1000,timezone.utc).isoformat(timespec='milliseconds')
def message(e):return ''.join(c.get('text','') for c in e.get('content',[]) if isinstance(c,dict))
def find_log(folder,ident,specified):
    if specified:
        f=Path(specified).resolve()
        # Match the launcher's project roots, never arbitrary user-supplied
        # locations. Resolve first so a linked child cannot escape a profile.
        relative=f.relative_to(folder.parent).parts if f.is_relative_to(folder.parent) else ()
        profile=(len(relative)>=3 and relative[1]=='projects' and
                 re.fullmatch(r'(?:user-)?[0-9a-f-]{36}(?:-personal)?',relative[0],re.I))
        check((f.is_relative_to(folder) or profile) and f.suffix.lower()=='.jsonl',
              '仅接受当前用户 WorkBuddy 项目目录中的 JSONL')
        return f
    candidates=sorted(folder.glob('*/*.jsonl'),key=lambda f:f.stat().st_mtime,reverse=True)[:80]
    found=[f for f in candidates if ident.encode() in f.read_bytes()]
    check(len(found)==1,'最近日志里无法唯一定位编号，请核对后用 --log 指定原始日志')
    return found[0]
def task_events(events,users):
    """Allow only the client's fixed continuation following an unbilled quota refusal."""
    check(len(users) in (1,2),'需要独立的单条用户任务')
    first=users[0]
    later=events[events.index(first)+1:]
    terminals=[e for e in later if e.get('type')=='acp-terminal-state']
    if len(terminals)==1 and len(users)==1:
        return later
    check(len(terminals)==2,'终态数量异常')
    refusal=terminals[0]
    check(refusal.get('stopReason')=='error' and
          (refusal.get('error') or {}).get('code')=='usage_limit_exceeded' and
          refusal.get('sessionId') in (None,first.get('sessionId')),'非免费限额中断')
    cut=later.index(refusal)
    check(first['timestamp']<=refusal['timestamp'],'免费限额终态时间不符')
    if len(users)==2:
        resume=users[1]
        check(resume.get('sessionId')==first.get('sessionId') and
              refusal['timestamp']<=resume['timestamp'] and
              cut<later.index(resume)<later.index(terminals[-1]),'续用会话或顺序不符')
        parts=[c['text'].strip() for c in resume['content']]
        if len(parts)==2 and re.fullmatch(
                r'<system-reminder data-role="additional-data">\s*<current_time>[^<]+</current_time>\s*</system-reminder>',
                parts[0]):
            parts=parts[1:]
        check(len(parts)==1,'不能在续用时追加问题')
        wrapped=re.fullmatch(r'<user_query>([^<>]+)</user_query>',parts[0])
        check(re.fullmatch(r'请继续(?:完成未完成的任务|执行任务)[。.]?',wrapped[1] if wrapped else parts[0]),
              '仅允许客户端原任务续用，不能追加新问题')
        cut=later.index(resume)
    for event in later[:cut+1]:
        credit=((event.get('providerData') or {}).get('rawUsage') or {}).get('credit')
        check(event.get('type') not in ('function_call','function_call_result') and
              not (event.get('role')=='assistant' and event.get('status')=='completed') and
              credit in (None,0),'限额前已有调用、回复或扣费')
    check(all(e['timestamp']>=later[cut]['timestamp'] for e in later[cut+1:]
              if e.get('type') in ('function_call','acp-terminal-state')),'续用事件时间次序异常')
    return later[cut+1:]


def attached_clock(event, parent):
    """Match only WorkBuddy's linked time context, as in WB700.cjs."""
    p=event.get('providerData') or {}
    request=(parent.get('providerData') or {}).get('conversationRequestId')
    content=event.get('content') or []
    return (event.get('type')=='message' and event.get('role')=='user'
            and parent.get('role')=='user' and parent.get('id') and parent.get('sessionId')
            and event.get('sessionId')==parent['sessionId'] and event.get('parentId')==parent['id']
            and request and p.get('conversationRequestId')==request and p.get('isMeta') is True
            and p.get('startsNewUserRequest') is False and p.get('__codebuddyAttachedContext') is True
            and p.get('__codebuddyPromptContextFor')==parent['id']
            and (p.get('rawUsage') or {}).get('credit') is None
            and len(content)==1 and content[0].get('type')=='input_text'
            and re.fullmatch(r'<system-reminder>\s*<additional-data>\s*<current_time>[^<>]+</current_time>'
                             r'\s*</additional-data>\s*</system-reminder>',message(event).strip()))


def extract(events,ident,skill):
    users=[e for i,e in enumerate(events) if e.get('role')=='user'
           and not (i and attached_clock(e,events[i-1]))]
    later=task_events(events,users)
    user=users[0];session=user.get('sessionId')
    q=re.findall(r'<user_query>(.*?)</user_query>',message(user),re.S)
    check(session and len(q)==1 and q[0].count('【'+ident+'】')==1,'会话或用户输入中的编号不符')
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
        charges=[float(x['rawUsage']['credit']) for x in bills]
        check(all(math.isfinite(v) and v>=0 for v in charges),'计费信息异常')
        data['credits']=round(math.fsum(charges),6)
        check(data['credits']<=1e9,'计费信息超限')
        if bills[0].get('model'):data['model']=bills[0]['model']
    return data,evidence


def validate_install(skill, home):
    directory = home/'.workbuddy'/'skills'/skill['key']
    check((directory/'SKILL.md').is_file(), '本机未安装目标技能')
    meta = directory/'_skillhub_meta.json'
    check(meta.is_file(), '缺少技能版本元数据')
    installed = read(meta)
    check(isinstance(installed,dict), '_skillhub_meta.json 须为 JSON 对象，请检查技能安装')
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
    check(data.get('credits') is not None and row.get('credits') is not None and
          math.isclose(data['credits'],float(row['credits']),rel_tol=0,abs_tol=0.000001),
          '计费回执缺失或与记录不符')
    check(data.get('model') and data['model']==row.get('model') and len(data['model'])<=60,
          '实际模型缺失或与记录不符')
    check(0<data['seconds']<=1e9,'实际耗时不合规')
    n=row['attempt']
    check(type(n)==int and 1<=n<=100000, '尝试序号异常')
    data.update(n=n)
    # Each verified execution has its own original session, even for the same prompt.
    case=sha('session|'+ev['session'])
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
