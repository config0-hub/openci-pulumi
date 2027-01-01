'use strict'
let snapshot, rows=[], checks=[], records=new Map(), historyByTarget=new Map()
const formatDay=t=>new Date(t).toLocaleDateString('en-US',{month:'short',day:'numeric',year:'numeric',timeZone:'UTC'})
const clock=t=>new Date(t).toISOString().slice(11,19)
const ago=t=>{
  const m=Math.floor((snapshot-t)/60000)
  return m<0||m>=1440?formatDay(t):m===0?'Just now':m<60?m+' min ago':Math.floor(m/60)+' hr ago'
}
const verbs={plan:'Plan',plan_destroy:'Destroy plan',apply:'Apply',destroy:'Destroy',drift:'Drift',report:'Report'}
const execution=s=>s==='succeeded'?'Completed':['failed','infrastructure_error'].includes(s)?'Failed':'In progress'

const folderKey=(id,f)=>id+'.'+encodeURIComponent(f.name)

// Match the counts in the PR result. Grouped steps leave out the stack and the
// AWS provider. Phases of a replacement never add to the resource count.
const phases=['create-replacement','delete-replaced','import-replacement','read-replacement']
const neutral=['same','read','refresh']
const destructive=op=>/delete|replace/.test(op)
function planned(f){
  const counts={}
  for(const item of f.review||[])counts[item.op]=(counts[item.op]||0)+item.count
  for(const [op,n] of Object.entries(f.changes||{}))if(n&&!counts[op])counts[op]=n
  for(const op of neutral)delete counts[op]
  if(counts.replace)for(const op of phases)delete counts[op]
  return counts
}
// The same words as in the PR. Phases alone never prove how many resources are replaced.
function risksOf(counts){
  const known=['delete','replace'].filter(op=>counts[op])
  const other=Object.keys(counts).filter(op=>destructive(op)&&!known.includes(op)&&counts[op])
  return [...known,...other.filter(op=>!phases.includes(op)).sort()].map(op=>counts[op]+' to '+op)
    .concat(other.some(op=>phases.includes(op))?['Replacements, number unknown']:[])
}
// Worst result first. The sort keeps the order of equal folders.
const severity=(f,plan)=>['failed','infrastructure_error'].includes(f.status)||f.uncertain?0:
  f.drift||plan&&Object.keys(planned(f)).some(destructive)?1:plan&&Object.keys(planned(f)).length?2:3

// One row per run in Runs. Target history includes individual siblings from
// multi-folder runs, independent of sorting, quick filters and pagination.
function describe(run,folders,key){
  const drift=run.action==='drift', plan=['plan','plan_destroy'].includes(run.action)
  const single=folders.length===1?folders[0]:null
  const batch=folders===run.folders
  const outcome=batch?run.status:single.status
  const state=outcome?execution(outcome):'Unknown'
  const failed=state==='Failed', running=state==='In progress'
  const target=single?.name||run.pipeline||(folders.length?folders.length+' folders':verbs[run.action])
  const complete=folders.length>0&&folders.every(f=>f.outcome)
  // A positive sibling makes a batch drifted. Its other checks still have
  // their own evidence. An absent aggregate cannot certify a clean batch.
  const finding=!drift?'':folders.some(f=>f.drift===true)?'Drifted':
    outcome==='succeeded'&&(!batch||run.drift===false)&&complete&&folders.every(f=>f.drift===false)?'Clean':'Unknown'
  const changes={}
  for(const f of folders)for(const [op,n] of Object.entries(f.changes||{}))changes[op]=(changes[op]||0)+n
  const counts=plan?{}:changes
  if(plan)for(const f of folders)for(const [op,n] of Object.entries(planned(f)))counts[op]=(counts[op]||0)+n
  const risks=plan?risksOf(counts):[]
  const risk=risks.length>0
  const expired=plan&&run.pr&&run.review_published&&snapshot>=run.created*1000+3600000
  const unmerged=folders.filter(f=>f.unmerged_apply)
  // A drift row with known targets depends on later checks. See openFinding.
  const attention=run.notification_failed||(drift&&folders.length?false:
    failed||risk||expired||unmerged.length>0||(!running&&!complete&&!run.intent&&!run.skipped))
  return {...run,key,folders,target,drift,plan,failed,running,finding,changes,counts,risks,risk,expired,unmerged,attention,complete,
    verb:verbs[run.action]+(run.intent?' request':''),execution:state,
    uncertain:folders.some(f=>f.uncertain),stack:single?.stack,
    time:run.created*1000,region:folders.find(f=>f.region)?.region,
    identity:single?JSON.stringify([run.repo,single.name]):null}
}
function populate(data){
  snapshot=data.at*1000
  records=new Map()
  historyByTarget=new Map()
  rows=data.runs.map(run=>{
    const row=describe(run,run.folders,run.id)
    records.set(row.key,row)
    run.folders.forEach(f=>{
      const child=run.folders.length===1?row:describe(run,[f],folderKey(run.id,f))
      records.set(child.key,child)
      if(!historyByTarget.has(child.identity))historyByTarget.set(child.identity,[])
      historyByTarget.get(child.identity).push(child)
    })
    return row
  })
  // Count every run first, because findings of one target can sit in different runs.
  for(const r of records.values()){
    if(!r.drift||!r.folders.length)continue
    const parts=r.identity?[r]:r.folders.map(f=>records.get(folderKey(r.id,f)))
    r.attention=!!r.attention||parts.some(openFinding)
  }
  checks=[...historyByTarget.values()].map(history=>history.find(r=>r.drift)).filter(Boolean)
    .sort((a,b)=>b.time-a.time)
}
// A newer conclusive check settles an older finding of the same target only.
// A failed or unfinished check never clears drift that an earlier one found.
function openFinding(check){
  if(check.finding==='Clean'||check.running)return false
  const later=targetRuns(check).slice(0,targetRuns(check).indexOf(check)).filter(t=>t.drift&&!t.running)
  return !later.some(t=>check.finding==='Unknown'||t.finding!=='Unknown')
}
const targetRuns=r=>historyByTarget.get(r.identity)||[]
const latestDrift=r=>targetRuns(r).find(t=>t.drift)
function historicalCheck(r){
  if(!r.drift)return false
  if(r.identity)return r!==latestDrift(r)
  return r.folders.some(f=>historicalCheck(records.get(folderKey(r.id,f))))
}
