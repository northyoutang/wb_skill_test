const fs = require('node:fs')
const path = require('node:path')

function loadSkills() {
  let entries
  try {
    const raw = fs.readFileSync(path.join(__dirname, 'skills.json'), 'utf8')
    entries = JSON.parse(raw.replace(/^\uFEFF/, ''))
  } catch (e) {
    throw Error('skills.json 无法读取或 JSON 格式错误，' + e.message)
  }
  if (!Array.isArray(entries)) throw Error('skills.json 最外层必须是数组 [...]')
  const skills = [], ids = new Set(), names = new Set()
  for (const [index, s] of entries.entries()) {
    const fail = msg => { throw Error('skills.json 第 ' + (index+1) + ' 项，' + msg) }
    if (!s || typeof s !== 'object' || Array.isArray(s)) fail('需要技能对象')
    if (s.enabled === false) continue
    if (s.enabled !== undefined && s.enabled !== true) fail('enabled 只能填 true 或 false')
    for (const key of ['name','id','input','expected','re']) {
      if (['expected','re'].includes(key) && s[key] === undefined) continue
      if (typeof s[key] !== 'string') fail(key + ' 必须是字符串')
      if (['name','id','input'].includes(key) && !s[key].trim()) fail(key + ' 不能为空')
      if (/[\x00-\x1f\x7f]/.test(s[key])) fail(key + ' 不支持换行或控制字符')
    }
    s.id = s.id.trim()
    s.name = s.name.trim()
    if (/[\\/:*?"<>|]/.test(s.id) || ['.','..'].includes(s.id)) fail('id 应为技能目录名')
    if (ids.has(s.id.toLowerCase())) fail('重复的技能 ID ' + s.id)
    if (names.has(s.name)) fail('重复的显示名称 ' + s.name)
    if ([s.input, s.expected, s.re].some(text => /\{\{\w+\}\}/.test(text || ''))) {
      fail('请把旧版 {{变量}} 替换为固定内容，每轮使用同一个问题')
    }
    if (s.re) {
      try { new RegExp(s.re,'i') }
      catch (e) { fail(s.name+' 的 re 正则表达式无效，'+e.message) }
    }
    ids.add(s.id.toLowerCase())
    names.add(s.name)
    skills.push(s)
  }
  if (!skills.length) throw Error('skills.json 至少要启用一个技能')
  return skills
}

function letterCode(index) {
  let code = ''
  for (let k = index + 1; k > 0; k = Math.floor((k-1)/26)) {
    code = String.fromCharCode(65+(k-1)%26) + code
  }
  return code
}

function buildJobs(skills, times, tag, skillIds) {
  const codes = new Map(skillIds.map((id, i) => [id, letterCode(i)]))
  const jobs = []
  for (let n=1; n<=times; n++) {
    for (const s of skills) {
      const id='CX'+codes.get(s.id)+'-'+String(n).padStart(3,'0')
      const {input,expected='',re=''}=s
      jobs.push({id,name:s.name,skill:s.id,
        prompt:'【'+id+'】'+tag+' '+input+'仅聊天回复，不写文件、不联网。',expected,re})
    }
  }
  return jobs
}

module.exports = {loadSkills,letterCode,buildJobs}
