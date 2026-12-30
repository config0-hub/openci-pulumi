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
  const risks=[]
  if(plan&&changes.delete)risks.push(changes.delete+' delete'+(changes.delete>1?'s':''))
  if(plan&&Object.keys(changes).some(op=>changes[op]&&op.includes('replace')))risks.push('Replacement')
  const risk=risks.length>0
  const expired=plan&&run.pr&&run.review_published&&snapshot>=run.created*1000+3600000
  const attention=failed||risk||expired||run.notification_failed||(drift&&finding!=='Clean')||(!running&&!complete&&!run.intent)
  return {...run,key,folders,target,drift,plan,failed,running,finding,changes,risks,risk,expired,attention,complete,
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
  checks=[...historyByTarget.values()].map(history=>history.find(r=>r.drift)).filter(Boolean)
    .sort((a,b)=>b.time-a.time)
}
const targetRuns=r=>historyByTarget.get(r.identity)||[]
const latestDrift=r=>targetRuns(r).find(t=>t.drift)
function historicalCheck(r){
  if(!r.drift)return false
  if(r.identity)return r!==latestDrift(r)
  return r.folders.some(f=>historicalCheck(records.get(folderKey(r.id,f))))
}
