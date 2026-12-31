const fs=require('fs'),path=require('path'),root=path.join(require('os').homedir(),'.workbuddy','projects')
const {loadSkills,letterCode,buildJobs}=require('./skill-config.cjs')
const test=process.argv.includes('--test')
const preview=process.argv.includes('--check-skills')
const batchFile=path.join(__dirname,'batch.json')
let settings
try{settings=JSON.parse(fs.readFileSync(path.join(__dirname,'config.json'),'utf8').replace(/^\uFEFF/,''))}
catch{console.error('config.json 无法读取或格式有误，请检查 JSON。');process.exit(1)}
const {times,concurrency=1}=settings
const MAX_TIMES=1000
if(!Number.isInteger(times)||times<1||times>MAX_TIMES){
 console.error(`config.json 中的 times 必须是 1 到 ${MAX_TIMES} 之间的整数，当前值为 ${JSON.stringify(times)}。`)
 process.exit(1)
}
if(!Number.isSafeInteger(concurrency)||concurrency<1)throw Error('concurrency must be a positive integer')

function plan(){
 const skills=loadSkills()
 const keys=skills.map(s=>s.id)
 // A new batch is checked before reset, independently of any old progress.
 const existing=!test&&!(preview&&process.argv.includes('--fresh'))&&fs.existsSync(batchFile)
 const batch=existing ? JSON.parse(fs.readFileSync(batchFile)) :
   {tag:test||preview?'':require('crypto').randomBytes(4).toString('hex'),start:Date.now()-60000}
 // Old versions assigned A..G by position. Keep those IDs even after a reorder
 // or temporary removal, so prior receipts and in-flight jobs stay attached.
 const ids=batch.skillIds ? [...batch.skillIds] : []
 const previous=path.join(__dirname,'jobs.json')
 if(existing&&!batch.skillIds&&fs.existsSync(previous)){
  for(const job of JSON.parse(fs.readFileSync(previous))){
   const match=/^CX([A-Z])-\d+$/.exec(job.id)
   if(match&&job.prompt.startsWith('【'+job.id+'】'+batch.tag+' '))ids[match[1].charCodeAt(0)-65]=job.skill
  }
 }
 for(const key of keys)if(!ids.includes(key))ids.push(key)
 const jobs=buildJobs(skills,times,batch.tag,ids)
 if(batch.board){
  // One WorkBuddy session ID in the input for each test case, stable across restarts.
  // Keep the short local ID for scheduling, retry tracking, and existing CSV consumers.
  const {createHash}=require('node:crypto')
  for(const j of jobs){
   const token=createHash('sha256').update(batch.board.run+'|'+j.id).digest('hex').slice(0,32)
   j.qaId='QA-'+token
   j.prompt='【'+j.qaId+'】'+j.prompt
  }
 }
 if(preview){
  console.log('已启用 '+skills.length+' 个技能，每项 '+times+' 次，共 '+jobs.length+' 条任务。')
  for(const [i,s] of skills.entries()){
   const found=fs.existsSync(path.join(root,'..','skills',s.id,'SKILL.md'))
   console.log((found?'[本地已找到] ':'[默认目录未找到] ')+s.name+' ('+s.id+')')
   console.log('  '+jobs[i].prompt.replace('】'+batch.tag+' ','】 '))
  }
  console.log('仅核对默认目录，是否可用以 WorkBuddy 菜单为准。未发送任务。')
  process.exit(0)
 }
 if(!test&&batch.skillIds?.length!==ids.length){
  batch.skillIds=ids
  if(existing)save('batch',batch)
  else fs.writeFileSync(batchFile,JSON.stringify(batch),{flag:'wx'})
 }
 return {skills,keys,batch,jobs,skillByCode:new Map(ids.map((key,i)=>[letterCode(i),key]))}
}
let planData
try{planData=plan()}catch(e){console.error(e.message);process.exit(1)}
const {skills,keys,batch,jobs,skillByCode}=planData
const records=[]
const byId=new Map(jobs.map(j=>[j.id,j]))
const reviewed=require('./WB700-reviewed.json')
const cachePath=path.join(__dirname,'WB700-cache.json')
const cache=fs.existsSync(cachePath)?JSON.parse(fs.readFileSync(cachePath)):{}
function save(name,data){
 const file=path.join(__dirname,name+'.json'),temp=file+'.'+process.pid+'.tmp'
 fs.writeFileSync(temp,JSON.stringify(data,null,2))
 fs.renameSync(temp,file)
}
// Inspect the failed terminal event only. Chat text, zero task cost, HTTP 429,
// free-model quotas and this runner's spending cap do not identify a zero balance.
function creditFailure(terminal){
 const error=terminal.error
 const codes=[error?.code,error?.businessCode,terminal.stopReason]
 const code=/^(?:(?:insufficient|not_enough|no)_credits?(?:_balance|_left)?|credits?(?:_balance)?_(?:exhausted|insufficient|not_enough|depleted|used_up|run_out))$/i
 if(codes.some(c=>code.test(c)))return true
 const detail=[error?.message,error?.additionalDetails,typeof error==='string'?error:'',terminal.message]
   .filter(t=>typeof t==='string').join(' ').replace(/\s+/g,' ')
 const exhausted=/(?<!免费)(?<!赠送)积分(?:余额|余量)?\s*(?:已全部|已经|已)?(?:不足|耗尽|用尽|用完|消耗完|为零)|已(?:用完|用尽|耗尽)(?:全部|所有|账户)?积分/
 const zero=/(?:(?:账户|帐户|可用|剩余|当前)积分(?:余额)?|积分余额)\s*(?:为|[:：])?\s*0(?:\.0+)?(?![\d.])/
 const english=/(?:insufficient|not enough|no available) (?:account )?credits?\b|\bcredits? (?:balance )?(?:(?:has been|is|are|have been) )?(?:insufficient|exhausted|depleted|used up)\b|\bout of credits\b/i
 return exhausted.test(detail)||zero.test(detail)||english.test(detail)
}
function quotaResetAt(error){
 // Both "UTC+8 重置" and "(UTC+8) 重置" are absolute times, independent of the PC's zone.
 const text=[error?.additionalDetails,error?.message].filter(t=>typeof t==='string').join(' ')
 const match=/(\d{4}-\d\d-\d\d)\s+(\d\d:\d\d:\d\d)\s*UTC\+0?8(?::00)?\s*重置/.exec(text.replace(/[()（）]/g,''))
 return match ? Date.parse(match[1]+'T'+match[2]+'+08:00') || null : null
}
// WorkBuddy 5.13.2 appends a second user event on the credit button.
// Only treat its fixed instruction as a continuation of this session's refusal.
function creditContinuation(e,first,refusal){
 if(!refusal || refusal.error?.code!=='usage_limit_exceeded' || creditFailure(refusal) ||
    !first.sessionId || first.sessionId!==e.sessionId ||
    (refusal.sessionId&&refusal.sessionId!==first.sessionId))return false
 const parts=(e.content||[]).map(c=>(c.text||'').trim()).filter(t=>t &&
   !/^<system-reminder data-role=["']additional-data["']>[\s\S]*<\/system-reminder>$/.test(t))
 if(parts.length!==1)return false
 const query=/^<user_query>([\s\S]*)<\/user_query>$/.exec(parts[0])?.[1]??parts[0]
 return /^请继续完成未完成的任务[。.]?$/.test(query.trim())
}
// 5.14.2 attaches a clock as a separate user event. Only accept the
// client's linked metadata immediately after its parent, never another query.
function attachedClock(e,parent){
 const p=e.providerData, request=parent?.providerData?.conversationRequestId
 if(e.type!=='message'||e.role!=='user'||parent?.role!=='user'||!parent.id||
    !parent.sessionId||e.sessionId!==parent.sessionId||e.parentId!==parent.id||
    !request||p?.conversationRequestId!==request||p.isMeta!==true||
    p.startsNewUserRequest!==false||p.__codebuddyAttachedContext!==true||
    p.__codebuddyPromptContextFor!==parent.id||p.rawUsage?.credit!=null||
    e.content?.length!==1||e.content[0]?.type!=='input_text')return false
 return /^<system-reminder>\s*<additional-data>\s*<current_time>[^<>]+<\/current_time>\s*<\/additional-data>\s*<\/system-reminder>$/.test(e.content[0].text?.trim())
}
function readLog(log){
 const raw=fs.readFileSync(log,'utf8').replace(/^\uFEFF/,'')
 // The brackets can be JSON escapes and a marker may span content blocks.
 if(!raw.includes('【CX')&&!raw.includes('\\u3010CX')&&!raw.includes('QA-')&&
    !(batch.tag&&raw.includes(batch.tag)))return null
 // A running task can be appending its final line during this read.
 const lines=raw.trimEnd().split(/\r?\n/)
 const parsed=[]
 for(const [index,line] of lines.entries()){
  if(!line.trim())continue
  try{parsed.push(JSON.parse(line))}
  catch(err){
   if(index===lines.length-1&&!raw.endsWith('\n'))break
   throw err
  }
 }
 const events=parsed.filter((e,i)=>!attachedClock(e,parsed[i-1]))
 const user=events.find(e=>e.type==='message'&&e.role==='user')
 if(!Array.isArray(user?.content))return null
 const message=user.content.map(c=>c?.text||'').join('')
 const query=/<user_query>([\s\S]*?)<\/user_query>/.exec(message)?.[1]??message
 const markers=query.matchAll(/(?:【QA-[0-9a-f]{32}】)?【(CX([A-Z]+)-(?:\d{3}|1000))】/g)
 const marker=Array.from(markers).find(m=>test||query.startsWith(batch.tag+' ',m.index+m[0].length))
 if(!marker)return null
 const input=query.slice(marker.index).split(/\r?\n|<\/user_query>/,1)[0]
 const id=marker[1],skill=skillByCode.get(marker[2])
 if(!skill)return null
 const job=byId.get(id)
 const reads=new Set(),calls=new Set(),ok=new Map()
 let answer='',lastTerminal,otherQuestion=false
 for(const e of events.slice(events.indexOf(user)+1)){
  if(e.type==='acp-terminal-state')lastTerminal=e
  if(e.role==='user'){
   if(!creditContinuation(e,user,lastTerminal)&&!e.content?.some(c=>/请继续执行任务|data-role=.error-recovery/.test(c.text)||
        (job && c.text?.includes(job.prompt)))){otherQuestion=true;break}
   lastTerminal=undefined
  }
  if(e.type==='function_call'&&e.name==='Skill'&&e.callId){
   const args=typeof e.arguments==='string'?JSON.parse(e.arguments):e.arguments
   if(args?.skill===skill)calls.add(e.callId)
  }
  if(e.type==='function_call'&&e.name==='Read'&&e.callId){
   let a;try{a=typeof e.arguments==='string'?JSON.parse(e.arguments):e.arguments}catch{}
   if((a?.file_path||'').replaceAll('\\','/').endsWith('/.workbuddy/skills/'+skill+'/SKILL.md'))reads.add(e.callId)
  }
  if(reads.has(e.callId)&&e.type==='function_call_result'&&e.status==='completed'&&e.id&&e.output?.text?.includes(skill))ok.set(e.callId,e.id)
  if(e.type==='function_call_result'&&calls.has(e.callId)&&e.status==='completed'&&e.id){
   const dir=e.output?.text?.split(/\r?\n/)[0]||''
   if(dir.startsWith('Base directory for this skill: ')&&path.win32.basename(dir)===skill)ok.set(e.callId,e.id)
  }
  if(e.type==='message'&&e.role==='assistant'&&ok.size)answer=e.content.map(c=>c.text).join('\n')
 }
 const usage=events.filter(e=>e.providerData?.rawUsage?.credit!=null)
 const credits=usage.length?usage.reduce((n,e)=>n+Number(e.providerData.rawUsage.credit),0):null
 const model=usage[0]?.providerData.model
 const terminal=events.findLast(e=>e.type==='acp-terminal-state')
 // Credit consent can resume the original turn without inserting a new
 // user message. Ignore the stale refusal once work on that turn restarts.
 const terminalIndex=events.lastIndexOf(terminal)
 const resuming=terminal?.error?.code==='usage_limit_exceeded' && events.slice(terminalIndex+1).some(e=>
   e.type==='function_call'||e.type==='function_call_result'||(e.type==='message'&&e.role==='assistant'))
 const done=!!terminal&&!resuming&&terminalIndex>events.findLastIndex(e=>e.role==='user')
 const error=done&&terminal.stopReason!=='end_turn'?(terminal.error?.code||terminal.stopReason||'failed'):''
 const creditsExhausted=!!error && (!terminal.sessionId||terminal.sessionId===user.sessionId) &&
   creditFailure(terminal) && (!batch.board||input.startsWith(job?.prompt))
 // Only retry unbilled refusals for the exact task. A plain 429 or an
 // assistant message is never sufficient to authorize spending.
 const startedWork=events.some(e=>e.type==='function_call'||e.type==='function_call_result')||usage.length>0
 const quotaRefused=error==='usage_limit_exceeded' && !creditsExhausted &&
   events.findLast(e=>e.type==='message'&&e.role==='user')===user &&
   !events.some(e=>e.type==='function_call'||e.type==='function_call_result') &&
   (credits===null||credits===0) && (!terminal.sessionId||terminal.sessionId===user.sessionId) &&
   !!job && input.trimEnd()===job.prompt
 const quota=quotaRefused?{
   quotaToken:terminal.id||String(terminal.timestamp||events.indexOf(terminal)),
   quotaResetAt:quotaResetAt(terminal.error)
 }:{}
 if(error||!done||/^Connection interrupted/i.test(answer))answer=''
 // Retry only a settled turn that did not deliver a verifiable result.
 // Keep uncertain charges, unrelated questions and partial writes out of retries.
 const missed=done && !error && !otherQuestion && (!ok.size||!answer.trim()) &&
   Number.isFinite(credits) && credits>=0 && !!job && input.trimEnd()===job.prompt
 return {error,creditsExhausted,startedWork,...(missed?{retryIncomplete:true}:{}),...quota,id,skill,model,credits,done,input,time:new Date(user.timestamp).toISOString(),count:ok.size,receipt:[...ok.values()].join('|'),answer,log}
}
if(process.argv.includes('--test')){require('./WB700-check.cjs')({fs,path,keys,readLog});process.exit(0)}
const handoff=process.argv.includes('--handoff')
const check=process.argv.includes('--check-progress')
function stop(reason){
 console.error('暂停提交。'+reason)
 process.exit(1)
}
const activeFile=path.join(__dirname,'WB-active.json')
const state=fs.existsSync(activeFile)?JSON.parse(fs.readFileSync(activeFile)):null
if(state&&state.tag!==batch.tag)stop('待确认任务与批次不一致，请解压到新目录，勿混用不同批次的文件。')
const pending=Object.keys(state?.active||{}).map(k=>byId.get(k)).filter(Boolean)
const recover=pending.length>0&&(check||process.argv.includes('--recover-logs'))
if(check&&recover)console.log('正在核对待确认任务的原始会话，历史日志较多时可能需要几十秒。不会发送任务。')
const home=path.dirname(root)
const roots=[]
if(fs.existsSync(root))roots.push(root)
// Stay inside the current user's WorkBuddy data. Some profiles have their
// own projects directory. Never follow a junction to another user's data.
if(fs.existsSync(home)){
 for(const entry of fs.readdirSync(home,{withFileTypes:true})){
  if(!entry.isDirectory()||entry.isSymbolicLink()||!/^(?:user-)?[0-9a-f-]{36}(?:-personal)?$/i.test(entry.name))continue
  const folder=path.join(home,entry.name,'projects')
  if(fs.lstatSync(folder,{throwIfNoEntry:false})?.isDirectory())roots.push(folder)
 }
}
if(!roots.length&&!check)stop('找不到 '+root+'。请先用当前 Windows 用户打开并登录 WorkBuddy 桌面客户端，确认日志目录。')
let reads=0,recentLogs=0,totalLogs=0,olderMatches=0,latestTime=0,unreadable=0
const traces=new Set()
// Each new task creates a date-stamped project. Always retain previously matched paths.
const cachedDirs=new Set()
for(const [file,entry] of Object.entries(cache)){
 if(!entry.row)continue
 let parent=path.dirname(file)
 while(parent!==path.dirname(parent)&&parent!==home){
  cachedDirs.add(parent)
  parent=path.dirname(parent)
 }
}
const firstDay=new Date(batch.start-86400000).toISOString().slice(0,10)
// Keep nested sessions in recent projects on the fast path. Revisit older
// projects on explicit recovery and retain directories with known receipts.
function* logFiles(folder,depth=0){
 let entries
 try{entries=fs.readdirSync(folder,{withFileTypes:true})}
 catch(err){
  if(!recover||!['EACCES','EPERM','ENOENT'].includes(err.code))throw err
  unreadable++;return
 }
 for(const entry of entries){
  if(entry.isSymbolicLink())continue
  const file=path.join(folder,entry.name)
  if(entry.isFile()&&/\.jsonl$/i.test(entry.name))yield file
  if(!entry.isDirectory()||depth>=8)continue
  const date=depth===0&&/-WorkBuddy-(\d{4}-\d\d-\d\d)-/.exec(entry.name)
  if(date&&!recover&&date[1]<firstDay&&process.argv.includes('--snapshot')&&!cachedDirs.has(file))continue
  yield* logFiles(file,depth+1)
 }
}
// A VM can restore a file with an old modification time. Probe only the
// beginning of old sessions, then require the full original question in
// the first user event. An ID in a title or assistant response is not proof.
const head=Buffer.alloc(65536)
function probe(log){
 const fd=fs.openSync(log,'r')
 try{
  const text=head.toString('utf8',0,fs.readSync(fd,head,0,head.length,0))
  let found=false
  for(const job of pending){
   if((job.qaId&&text.includes(job.qaId))||(text.includes(batch.tag)&&text.includes(job.id))){
    traces.add(job.id);found=true
   }
  }
  return found
 }finally{fs.closeSync(fd)}
}
for(const folder of roots)for(const log of logFiles(folder)){
 const stat=fs.statSync(log,{throwIfNoEntry:false})
 if(!stat)continue
 const stamp='skills-v10-'+batch.tag+'-'+stat.size+'-'+stat.mtimeMs
 totalLogs++
 latestTime=Math.max(latestTime,stat.mtimeMs)
 const old=stat.mtimeMs<batch.start
 if(!old)recentLogs++
 const prior=cache[log]?.row
 const retained=prior?.input?.includes('【'+prior.id+'】'+batch.tag+' ')
 if(old&&!retained&&!recover)continue
 if(recover&&!retained){
  try{if(!probe(log)&&old)continue}
  catch(err){
   if(!['EACCES','EPERM','ENOENT','EBUSY'].includes(err.code))throw err
   unreadable++;continue
  }
 }
 if(cache[log]?.stamp!==stamp||recover){
  const row=readLog(log)
  if(retained&&(!row||row.id!==prior.id||row.input!==prior.input))stop('原会话日志已变更，请核对 '+prior.id+'，未重新发送。')
  if(old&&!retained&&(!row||!pending.some(j=>j.id===row.id&&row.input.trimEnd()===j.prompt)))continue
  reads++;cache[log]={stamp,row}
 }
 const row=cache[log].row
 if(!row)continue
 if(old)olderMatches++
 const j=byId.get(row.id),verified=reviewed.find(x=>x.id===row.id&&x.receipt===row.receipt&&x.answer===row.answer)
 let result=row.done?'待核验':'执行中'
 if(row.error)result=row.error;else if(verified)result='通过'
 else if(row.count&&row.answer&&j&&row.input.includes(j.prompt)){
 result=!j.re?'待人工复核':new RegExp(j.re,'i').test(row.answer.replace(/[\s*]/g,''))?'初检符合，待复核':'初检异常，待复核'
 }
 records.push({...row,qaId:j?.qaId,expected:verified?.expected||j?.expected,model:row.model||verified?.model||'待核验',result})
}
// A handoff carries confirmed completions only. Never use a pending reservation
// as evidence of success. A local copy of the same event takes precedence.
const local=new Map(records.map(r=>[r.id+'|'+r.time,r]))
const imported=new Set()
for(const saved of batch.completed??[]){
 const {id,skill,time,credits,count,model}=saved
 const code=/^CX([A-Z]+)-(?:\d{3}|1000)$/.exec(id)?.[1]
 if(imported.has(id)||!code||skillByCode.get(code)!==skill||
    !Number.isFinite(Date.parse(time))||!Number.isFinite(credits)||credits<0||
    !Number.isSafeInteger(count)||count<1)stop('批次迁移记录无效，请恢复原始 batch.json。')
 imported.add(id)
 if(local.has(id+'|'+time))continue
 records.push({id,skill,time,credits,count,model,done:true,error:'',imported:true,
   answer:'',receipt:'',log:'',input:'',expected:byId.get(id)?.expected,
   result:'已迁移完成记录，原始回复留在原机'})
}
if(reviewed.some(x=>!records.some(r=>r.id===x.id)))throw Error('历史记录不完整，保留上次队列')
records.sort((a,b)=>a.time.localeCompare(b.time))
const tries=new Map(),seen=new Set(),completed=new Set()
for(const r of records){
 r.attempt=(tries.get(r.id)||0)+1;tries.set(r.id,r.attempt)
 // A rejected request with no invocation or charge can be retried after a top-up.
 const j=byId.get(r.id)
 if(j && r.done && !r.error && r.count && r.skill===j.skill &&
    (r.imported || (r.answer.trim() && r.input.includes(j.prompt))))completed.add(r.id)
 if(!r.retryIncomplete&&!r.quotaToken&&r.error!=='http_connection_failed'&&!(r.creditsExhausted&&!r.count&&!r.credits))seen.add(r.id)
}

const remaining=jobs.filter(j=>!seen.has(j.id)).map(j=>({...j,attempt:(tries.get(j.id)||0)+1})).sort((a,b)=>b.attempt-a.attempt)
const incomplete=jobs.filter(j=>seen.has(j.id)&&!completed.has(j.id)).map(j=>j.id)
if(check&&recover){
 console.log('本批开始时间 '+new Date(batch.start).toLocaleString()+'，检查项目目录 '+roots.length+
   ' 个，JSONL 总数 '+totalLogs+'，最近修改 '+(latestTime?new Date(latestTime).toLocaleString():'无')+
   '，按原始问题找回旧时间日志 '+olderMatches+' 条，不可读 '+unreadable+' 个。')
}
let pendingJob
for(const [key,entry] of Object.entries(state?.active||{})){
 const known=records.find(r=>r.id===key&&r.attempt===entry.attempt)
 const job=byId.get(key)
 if(known&&!known.imported&&job?.qaId&&known.input.trimEnd()!==job.prompt){
  stop(key+' 找到同批次编号，但 QA 编号或问题内容不符，请核对原会话，未重新发送。')
 }
 if(entry.hy && known && !known.done && !known.startedWork && job && known.input===job.prompt){
  pendingJob={...job,attempt:entry.attempt}
 }
 if(!known&&(entry.ack||check||handoff)){
  const status=entry.uiCredit||entry.continuing?'积分续用已登记，勿重复点击。':
    entry.hy&&!entry.ack?'如有续用按钮，请打开原会话，显示任务编号后运行 resume.bat。':'换机请从原电脑导出已核对的进度。'
  const reason=traces.has(key)?'检测到编号痕迹，但无法核对原始用户消息。':
    !totalLogs?'当前用户目录未发现会话日志。':!recentLogs?'已检查旧文件，请核对客户端的 Windows 用户、会话存储位置和虚拟机时间。':''
  stop('找不到 '+key+' 第 '+entry.attempt+' 次的日志。批次 '+batch.tag+'，日志目录 '+root+
    '，批次开始后更新的 JSONL 文件 '+recentLogs+' 个，本批匹配 '+local.size+' 条。'+reason+
    '已有回复时不要补发。'+status+'勿删除 WB-active.json 强行重发。')
 }
 if(check&&known)console.log(key+' 第 '+entry.attempt+' 次已找到日志，'+
   (known.done?'已结束':'执行中')+'，已核验技能调用 '+known.count+' 次，积分 '+(known.credits??'待核对')+'。')
}
// An older copy may have only the cache and no active task. Fail closed
// instead of replacing the old queue with an empty history.
const matched=new Set(records.map(r=>r.id+'|'+r.time))
for(const {row} of Object.values(cache)){
 if(row?.input?.includes('【'+row.id+'】'+batch.tag+' ')&&!matched.has(row.id+'|'+row.time)){
  stop('当前电脑缺少 '+row.id+' 的原始记录。请在原机运行 export-progress.bat 后迁移。')
 }
}
if(check||handoff){
 console.log('批次 '+batch.tag+'，计划 '+jobs.length+' 条，已完成 '+completed.size+
   ' 条，迁移记录 '+records.filter(r=>r.imported).length+' 条，执行中 '+records.filter(r=>!r.done).length+
   ' 条，剩余 '+remaining.length+' 条。下一条 '+(remaining[0]?.id||'无')+'。')
 if(!fs.existsSync(root))console.log('尚未找到 '+root+'，启动前请确认 WorkBuddy 已登录并能生成本地日志。')
 if(handoff){
  const problem=records.find(r=>!r.done||r.error||r.attempt!==1||!r.count||!Number.isFinite(r.credits)||
     (!r.imported&&(!r.answer||!r.receipt)))
  if(problem)stop(problem.id+' 涉及未完成、重试或缺少回执的任务，请先在原电脑核对。未写入迁移文件。')
  if(!records.length)stop('原电脑没有可迁移的已完成任务。')
  const completed=records.map(({id,skill,time,credits,count,model})=>({id,skill,time,credits,count,model}))
  const {board,...portable}=batch
  save('batch-transfer',{...portable,completed})
  console.log('已生成 batch-transfer.json，仅供同一批次换机续跑。')
 }
 process.exit(0)
}
// The launcher polls for acknowledgements frequently. Keep durable log
// identities but leave CSV, Markdown and full JSON regeneration to snapshots.
const polling=process.argv.includes('--snapshot') && process.argv.includes('--poll')
if(!polling||reads)save('WB700-cache',cache)
let summary
if(!polling){
 summary=skills.map(({name,id:skill})=>{
  const rows=records.filter(r=>r.skill===skill),pending=remaining.filter(j=>j.skill===skill)
  return {name,skill,submitted:rows.length,calls:rows.reduce((s,r)=>s+r.count,0),passed:new Set(rows.filter(r=>r.result==='通过').map(r=>r.id)).size,left:pending.length,next:pending[0]?.id}
 })
 save('records',records)
 save('jobs',jobs)
 save('remaining',remaining)
 save('WB700-summary',summary)
 save('WB700-batches',skills.flatMap(({id})=>{
  const group=remaining.filter(j=>j.skill===id)
  return Array.from({length:Math.ceil(group.length/5)},(_,i)=>group.slice(i*5,i*5+5).map(j=>j.id))
 }))
 require('./WB-report.cjs')(records,summary,remaining,{times,concurrency})
}
// Use a single snapshot so a manual report refresh can't mix two generations.
if(process.argv.includes('--snapshot')){
 const recovery=recover?{traces:[...traces],unreadable}:undefined
 process.stdout.write(JSON.stringify({tag:batch.tag,records,remaining,incomplete,pendingJob,recovery}))
}else{
 console.log({reads,submitted:records.length,running:records.filter(r=>!r.done).length,
  remaining:remaining.length,passed:summary.reduce((s,r)=>s+r.passed,0)})
}
