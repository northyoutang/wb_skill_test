const fs=require('fs'),path=require('path')
module.exports=(records,summary,remaining,{times,concurrency})=>{
 const running=records.filter(r=>!r.done)
 const moved=records.filter(r=>r.imported).length
 const current='当前日志中有 '+running.length+' 条任务执行中，并发上限为 '+concurrency+'。从原机迁移 '+moved+' 条完成记录，原始回复和回执保留在原机。'+(running.length?'\n\n执行中的编号为 '+running.map(r=>r.id).join('、')+'。':'')
 const put=(name,body)=>{
 const file=path.join(__dirname,name),tmp=file+'.'+process.pid+'.tmp'
 try{fs.writeFileSync(tmp,'\ufeff'+body);fs.renameSync(tmp,file)}catch(e){if(fs.existsSync(tmp))fs.unlinkSync(tmp)}
 }
 const csv=a=>a.map(v=>'"'+String(v??'').replace(/^[=+@-]/,"'$&").replaceAll('"','""')+'"').join(',')
 put('WB700-live.csv',['编号,证据编号,尝试,技能,输入,预期,时间UTC,模型,积分,已核验调用,结果,回复,回执,日志',...records.map(r=>csv([r.id,r.qaId,r.attempt,r.skill,r.input,r.expected,r.time,r.model,r.credits,r.count,r.result,r.answer,r.receipt,r.log]))].join('\r\n'))
 put('进度.md',['# WorkBuddy 测试进度（每项 '+times+' 次，共 '+times*summary.length+' 次）','',current,'','日志累计扣分 '+records.reduce((a,r)=>a+(r.credits||0),0).toFixed(2)+' （仅统计日志），缺少计费数据 '+records.filter(r=>r.credits==null).length+' 条。'+new Date().toLocaleString('zh-CN')+' 更新。已提交 '+records.length+' 个任务（含重试），本机有效回复 '+new Set(records.filter(r=>r.count&&r.answer&&r.done&&!r.error).map(r=>r.id)).size+' 条，已核验 '+records.reduce((s,x)=>s+x.count,0)+' 次调用，剩余 '+remaining.length+' 条待提交（含重试）。','', '|技能|提交|调用|复核通过|初检符合待复核|待提交|','|---|---:|---:|---:|---:|---:|',...summary.map(s=>'|'+[s.name.replaceAll('|','\\|'),s.submitted,s.calls,s.passed,records.filter(r=>r.skill===s.skill&&r.result.startsWith('初检符合')).length,s.left].join('|')+'|'),'','初检仅匹配文本，需结合原始回复复核。点击 [明细](WB700-live.csv) 查看证据。'].join('\n'))
}
