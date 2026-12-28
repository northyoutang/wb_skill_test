module.exports=({fs,path,keys,readLog})=>{
const assert=require('node:assert/strict'),os=require('os')
const tmp=fs.mkdtempSync(path.join(os.tmpdir(),'WB700-'))
const file=path.join(tmp,'case.jsonl')
const user={type:'message',role:'user',timestamp:Date.now(),content:[{text:'【CXA-002】模拟'}]}
const call={type:'function_call',name:'Skill',arguments:{skill:keys[0]},callId:'one'}
const result={type:'function_call_result',status:'completed',callId:'one',id:'r1',output:{text:'Base directory for this skill: C:/skills/'+keys[0]}}
function test(n,...events){
 fs.writeFileSync(file,[user,call,...events].map(e=>JSON.stringify(e)).join('\n'))
 assert.equal(readLog(file).count,n)
}
try{
 test(0)
 test(0,{...result,status:'failed'})
 test(0,{...result,callId:'other'})
 test(0,{...result,output:{text:'Base directory for this skill: C:/skills/'+keys[0]+'-wrong'}})
 test(1,result,result)
 test(2,result,{...call,callId:'two'},{...result,id:'r2',callId:'two'})
 test(0,user,result)
 console.log('7 checks passed')
}finally{fs.unlinkSync(file);fs.rmdirSync(tmp)}
}
