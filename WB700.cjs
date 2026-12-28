const fs=require('fs'),path=require('path'),root=path.join(require('os').homedir(),'.workbuddy','projects')
const {loadSkills,letterCode,buildJobs}=require('./skill-config.cjs')
const test=process.argv.includes('--test')
const preview=process.argv.includes('--check-skills')
const batchFile=path.join(__dirname,'batch.json')
const {times,concurrency=1}=require('./config.json')
const MAX_TIMES=500
if(!Number.isInteger(times)||times<1||times>MAX_TIMES){
 console.error(`config.json 中的 times 必须是 1 到 ${MAX_TIMES} 之间的整数，当前值为 ${JSON.stringify(times)}。`)
 process.exit(1)
}
if(!Number.isSafeInteger(concurrency)||concurrency<1)throw Error('concurrency must be a positive integer')

function plan(){
 const skills=loadSkills()
 const keys=skills.map(s=>s.id)
 const existing=!test&&fs.existsSync(batchFile)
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
function readLog(log){
 const raw=fs.readFileSync(log,'utf8')
 if(!raw.includes('【CX'))return null
 // A running task can be appending its final line during this read.
 const lines=raw.trimEnd().split(/\r?\n/)
 const events=[]
 for(const [index,line] of lines.entries()){
  try{events.push(JSON.parse(line))}
  catch(err){
   if(index===lines.length-1&&!raw.endsWith('\n'))break
   throw err
  }
 }
 const user=events.find(e=>e.type==='message'&&e.role==='user')
 const input=user?.content.map(c=>c.text).join('\n').match(/【(CX([A-Z]+)-\d{3})】[^\n]*/)
 if(!input||(!test&&!input[0].includes('】'+batch.tag+' ')))return null
 const id=input[1],skill=skillByCode.get(input[2])
 if(!skill)return null
 const reads=new Set(),calls=new Set(),ok=new Map()
 let answer=''
 for(const e of events.slice(events.indexOf(user)+1)){
  if(e.role==='user'&&!e.content?.some(c=>/请继续执行任务|data-role=.error-recovery/.test(c.text)))break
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
 const done=!!terminal&&events.indexOf(terminal)>events.findLastIndex(e=>e.role==='user')
 const error=done&&terminal.stopReason!=='end_turn'?(terminal.error?.code||terminal.stopReason):''
 if(error||!done||/^Connection interrupted/i.test(answer))answer=''
 return {error,id,skill,model,credits,done,input:input[0],time:new Date(user.timestamp).toISOString(),count:ok.size,receipt:[...ok.values()].join('|'),answer,log}
}
if(process.argv.includes('--test')){require('./WB700-check.cjs')({fs,path,keys,readLog});process.exit(0)}
let reads=0
// Each new task creates a date-stamped project. Always retain previously matched paths.
const cachedDirs=new Set(Object.entries(cache).filter(([,entry])=>entry.row).map(([file])=>path.basename(path.dirname(file))))
const firstDay=new Date(batch.start-86400000).toISOString().slice(0,10)
for(const dir of fs.readdirSync(root)){
 const date=/-WorkBuddy-(\d{4}-\d\d-\d\d)-/.exec(dir)
 if(!date || (process.argv.includes('--snapshot') && date[1]<firstDay && !cachedDirs.has(dir)))continue
 for(const file of fs.readdirSync(path.join(root,dir)).filter(f=>f.endsWith('.jsonl'))){
 const log=path.join(root,dir,file),stat=fs.statSync(log),stamp='skills-v1-'+batch.tag+'-'+stat.size+'-'+stat.mtimeMs
 if(stat.mtimeMs<batch.start)continue
 if(cache[log]?.stamp!==stamp){reads++;cache[log]={stamp,row:readLog(log)}}
 const row=cache[log].row
 if(!row)continue
 const j=byId.get(row.id),verified=reviewed.find(x=>x.id===row.id&&x.receipt===row.receipt&&x.answer===row.answer)
 let result=row.done?'待核验':'执行中'
 if(row.error)result=row.error;else if(verified)result='通过'
 else if(row.count&&row.answer&&j&&row.input.includes(j.prompt)){
 result=!j.re?'待人工复核':new RegExp(j.re,'i').test(row.answer.replace(/[\s*]/g,''))?'初检符合，待复核':'初检异常，待复核'
 }
 records.push({...row,expected:verified?.expected||j?.expected,model:row.model||verified?.model||'待核验',result})
 }}
if(reviewed.some(x=>!records.some(r=>r.id===x.id)))throw Error('历史记录不完整，保留上次队列')
records.sort((a,b)=>a.time.localeCompare(b.time))
const tries=new Map(),seen=new Set()
for(const r of records){
 r.attempt=(tries.get(r.id)||0)+1;tries.set(r.id,r.attempt)
 if(r.error!=='http_connection_failed')seen.add(r.id)
}

const remaining=jobs.filter(j=>!seen.has(j.id)).map(j=>({...j,attempt:(tries.get(j.id)||0)+1})).sort((a,b)=>b.attempt-a.attempt)
const summary=skills.map(({name,id:skill})=>{
 const rows=records.filter(r=>r.skill===skill),pending=remaining.filter(j=>j.skill===skill)
 return {name,skill,submitted:rows.length,calls:rows.reduce((s,r)=>s+r.count,0),passed:new Set(rows.filter(r=>r.result==='通过').map(r=>r.id)).size,left:pending.length,next:pending[0]?.id}
})
save('WB700-cache',cache)
save('records',records)
save('jobs',jobs)
save('remaining',remaining)
save('WB700-summary',summary)
save('WB700-batches',skills.flatMap(({id})=>{
 const group=remaining.filter(j=>j.skill===id)
 return Array.from({length:Math.ceil(group.length/5)},(_,i)=>group.slice(i*5,i*5+5).map(j=>j.id))
}))
require('./WB-report.cjs')(records,summary,remaining)
// Use a single snapshot so a manual report refresh can't mix two generations.
if(process.argv.includes('--snapshot')){
 process.stdout.write(JSON.stringify({tag:batch.tag,records,remaining}))
}else{
 console.log({reads,submitted:records.length,running:records.filter(r=>!r.done).length,
  remaining:remaining.length,passed:summary.reduce((s,r)=>s+r.passed,0)})
}
