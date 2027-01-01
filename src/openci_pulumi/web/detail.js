const fact=(name,value)=>`<div><dt>${name}</dt><dd>${value}</dd></div>`
const coded=(name,value)=>value?fact(name,`<code>${esc(value)}</code>${copy(value,name)}`):''
const pair=r=>(findingLabel(r)?finding(r):'')+status(r.execution)
const prLink=(r,number)=>`<a class="link" href="https://github.com/${esc(r.repo)}/pull/${number}" target="_blank" rel="noopener noreferrer">PR #${number}</a>`
const moment=t=>formatDay(t*1000)+', '+clock(t*1000).slice(0,5)+' UTC'
const people=r=>r.automatic?[['Started by',(r.automatic==='opened'?'Opened pull request':'Push')+(r.actor?' by '+r.actor:'')]]:
  'confirmed' in r?[['Requested by',r.requested_by],[r.confirmed?'Confirmed by':'Confirmation attempted by',r.actor]]:
  [['Requested by',r.actor]]
const prState={open:'Open, not merged',closed:'Closed without merging',unknown:'Merge status unknown'}
const earlierApplies=r=>r.unmerged.flatMap(f=>[f.unmerged_apply,...f.unmerged_apply.earlier||[]].map(a=>({name:f.name,a})))
function unmergedBanner(r){
  if(!r.unmerged.length)return ''
  const applies=earlierApplies(r)
  const complete=applies.filter(({a})=>a.complete)
  const proven=complete.length>0
  const known=(proven?complete:applies).some(({a})=>a.state!=='unknown')
  const unchanged=r.unmerged.every(f=>!Object.keys(planned(f)).length)
  return `<div class="banner warn unmerged">${ico('git-fork',20)}<div><h2>Another PR ${proven?'last applied':'may have changed resources'} here and ${known?'is':'may'} not ${known?'':'be '}merged</h2>
    <ul>${applies.map(({name,a})=>`<li><code>${esc(name)}</code> ${prLink(r,a.pr_number)}${a.author?' opened by '+esc(a.author):''}, ${a.complete?'applied':'tried to apply'} ${moment(a.applied_at)}.
      ${prState[a.state]} at ${moment(a.checked_at)}.${a.complete?'':' That apply did not report success and may have changed some resources.'}</li>`).join('')}</ul>
    <p>${r.action==='plan_destroy'?'A destroy can remove resources from that PR. Do not confirm if they should stay.':
      unchanged?'These previews show no changes now. A later update from this branch can still remove or revert what the other PR applied.':
      'If this branch lacks those changes, an update can remove or revert them. Merge what should stay, update this branch and preview again.'} This notice blocks nothing.</p></div></div>`
}
const unreadHistory=r=>r.folders.filter(f=>f.apply_history_unknown).map(f=>f.name)
const removedLabel=r=>`${r.removed_count} registered project${r.removed_count===1?'':'s'} removed`
function notices(r){
  const list=[]
  if(r.newer_head)list.push(['history','Older commit',`The pull request moved to <code>${r.newer_head.slice(0,7)}</code>. This result does not apply to it.`])
  if(r.skipped&&!r.removed_folders)list.push(['info','No registered project changed','Nothing ran. A push previews a folder only when its Pulumi.yaml, __main__.py or .openci_pulumi/config.yaml changes.'])
  if(r.removed_folders){
    const more=r.removed_count-r.removed_folders.length
    list.push(['triangle-alert',removedLabel(r),`${r.skipped?'Nothing ran. No other registered project changed. ':''}Not previewed: ${r.removed_folders.map(name=>`<code>${esc(name)}</code>`).join(', ')}${more?` and ${more} more`:''}. Nothing was destroyed. Any stacks and resources they have still exist, and the removal does not require a destroy. Only if you no longer want them, destroy them from a commit that still has the project.`])
  }
  if(r.commit_status_failed)list.push(['info','Commit status not posted','At least one result for the merge box is missing. An earlier one for the same commit can still show there. The result comment, the gates and this run are not affected. Check that the GitHub token can write commit statuses. If it can, the controller log names the kind of error.'])
  const unread=unreadHistory(r)
  if(unread.length)list.push(['triangle-alert','Earlier applies could not be read',`Another PR that is not merged may have applied to ${unread.map(name=>`<code>${esc(name)}</code>`).join(', ')}. A new preview checks again. This notice blocks nothing.`])
  return list.map(([icon,title,text])=>`<div class="banner ${icon==='triangle-alert'?'warn':'neutral'}">${ico(icon,20)}<div><h2>${title}</h2><p>${text}</p></div></div>`).join('')
}
function newerLinks(r){
  const history=targetRuns(r)
  const newer=new Set(history.slice(0,history.indexOf(r)))
  return [...new Set([latestDrift(r),history[0]])].filter(t=>newer.has(t)).map(t=>
    `<div class="newer"><a class="newer-link" href="${url(t.key)}">
      <strong>Latest ${t.drift?'drift check':'run · '+t.verb}${stackLabel(t)}</strong>
      <span class="newer-pr">${sourceLabel(t)}</span>
      <span class="outcomes">${pair(t)}</span><time>${runDate(t)}</time>
      <span class="jump">View ${t.drift?'check':'run'} ${ico('arrow-right',15)}</span>
    </a></div>`).join('')
}
function detail(r){
  const historical=historicalCheck(r)
  const account=r.folders.find(f=>f.account)?.account
  const busy=busyLabel(r)
  const used=r.reason==='Token already used. Do not resubmit. Check the previous run'
  const confirmation=r.reason==='Head moved'?
    'Head moved. Check the previous run. Do not resubmit while its outcome is uncertain.':used?r.reason+'.':''
  const warning=confirmation?'Confirmation failed':busy||(r.uncertain?'Job outcome uncertain':'')
  const pipeline=r.pipeline?'Pipeline '+r.pipeline+(r.step?', step '+r.step:'')+'. ':''
  const holder=r.busy_run?'Held by the '+verbs[r.busy_run.action].toLowerCase()+(r.busy_run.pr?' of PR #'+r.busy_run.pr:'')+'. ':''
  const held=r.busy_folder?'Busy folder: '+r.busy_folder+'. '+holder:r.selection?'The run does not identify the busy target. ':''
  const selection=(['apply','destroy'].includes(r.action)?'':'Skipped, not queued. ')+
    (r.selection?pipeline+'Selected folders: '+r.selection.join(', ')+'. ':'')+held
  const guidance=confirmation||(busy?
    selection+'Check the owning run and engine job with an operator. Do not resubmit or clear locks while the outcome is uncertain.':
    'Do not resubmit or clear locks. Ask an operator to check the owning run and engine job and reconcile the outcome before continuing.')
  const target=r.folders.length||r.pipeline?r.target:''
  const summary=[r.repo+' '+sourceLabel(r),r.verb+(target?' · '+target+stackLabel(r):'')+' · '+runDate(r),
    historical?'Historical check':'',r.finding,r.key!==r.id?'Folder: '+r.execution:'','Run: '+r.status,
    ...people(r).filter(([,who])=>who).map(pair=>pair.join(' ')),
    ...earlierApplies(r).map(({name,a})=>(a.complete?'Unmerged apply':'Possible unmerged apply')+' from PR #'+a.pr_number+' in '+name),
    ...unreadHistory(r).map(name=>'Earlier applies could not be read in '+name),
    r.newer_head?'Older commit. The PR moved to '+r.newer_head:'',r.skipped?'Skipped. '+(r.removed_folders?'Nothing ran':'No registered project changed'):'',r.removed_folders?removedLabel(r)+', not previewed':'',
    ...r.risks,r.expired?'Preview expired':'',warning,warning?guidance:'',r.sha,r.id].filter(Boolean).join('\n')
  $('#content').innerHTML=`<article class="frame detail">
   <div class="crumb"><a class="link" href="${url()}" id="back">${ico('arrow-left',16)}Back to ${isDrift()?'Drift':'Runs'}</a>
    <span class="runid">Run ID <code title="${r.id}">${r.id.slice(0,8)}…${r.id.slice(-6)}</code>${copy(r.id,'run ID')}</span></div>
   <div class="detailtitle">
    ${rowIcon(r)}<h1>${r.verb}${target?`<span class="divide">/</span>${esc(target)}`:''}</h1>
    <div class="verdict${historical?' past-result':''}">${historical?'<span class="selection-age">Historical check</span>':''}${pair(r)}</div>
    <div class="runwhen">${ico('clock-3')}${runDate(r)}</div>
   </div>
   ${warning?`<div class="banner warn">${ico('triangle-alert',20)}<div><h2>${warning}</h2><p>${esc(guidance)}</p></div></div>`:''}
   ${unmergedBanner(r)}${notices(r)}
   ${newerLinks(r)}
   <div class="detailgrid">
    <div class="maincol"><section class="panel review"><div class="panes" role="group" aria-label="Run information">
      <button data-pane="evidence">${r.drift?'Drift evidence':r.plan?'Preview':'Evidence'}</button>
      <button data-pane="record">Run details</button>
      ${r.identity?'<button data-pane="history">Target history</button>':''}
    </div><div id="pane"></div></section>
   <dl class="facts panel">
    ${fact('Repository',ico('github')+esc(r.repo))}
    ${fact('Source',sourceLink(r))}
    ${people(r).filter(([,who])=>who).map(([label,who])=>fact(label,esc(who))).join('')}
    ${fact('Commit',`<code title="${r.sha}">${r.sha.slice(0,8)}</code>${copy(r.sha,'commit SHA')}`)}
    ${account?fact('AWS account',esc(account)):''}
    ${r.stack?fact('Stack',esc(r.stack)):''}
    ${r.region?fact('Region',esc(r.region)):''}
   </dl></div>
    <aside><section class="panel timeline"><div class="sectionhead"><h2>Timeline</h2><span>UTC</span></div>
      <ol><li class="ok">${ico('check')}<div>Accepted</div><time>${clock(r.time)}</time></li>
      <li class="${direction[execution(r.status)]}">${ico('clock-3')}<div>Run status<code>${esc(r.status)}</code></div><time>${clock(r.updated*1000)}</time></li></ol></section>
      <section class="panel next"><h2>Review on GitHub</h2>
      <p>${r.drift?'Refresh previews never repair drift. Investigate unknown or changed results before requesting a change.':
        ['plan_destroy','destroy'].includes(r.action)?'Destroy checks state and runs with no saved plan. Retained resources can remain.':
        'Apply runs Python again without a saved plan. Actual changes can differ.'}</p>
      <p>Review the pinned commit. Approvals and separate confirmations stay on the pull request.</p>
      <button class="link" data-copy="${esc(summary)}">${ico('copy',15)}Copy review summary</button></section>
    </aside>
   </div></article>`
  const pane=history.state?.pane
  showPane(pane==='record'||(pane==='history'&&r.identity)?pane:'evidence')
}
function showPane(key){
  document.querySelectorAll('[data-pane]').forEach(b=>b.setAttribute('aria-pressed',b.dataset.pane===key))
  $('#pane').innerHTML=({evidence,record,history:targetHistory})[key](current)
  filterChanges()
}
// Filter one preview in place. Folder results and failures always stay visible.
let changeFilter={key:'',query:'',risky:false}
function filterChanges(){
  const button=$('[data-risky]')
  if(!button)return
  const terms=changeFilter.query.trim().toLowerCase().split(/\s+/)
  let shown=0,total=0
  for(const group of document.querySelectorAll('.operations')){
    let visible=0
    for(const line of group.querySelectorAll('[data-change]')){
      line.hidden=changeFilter.risky&&!('destructive' in line.dataset)||!terms.every(t=>line.dataset.change.includes(t))
      total++
      if(!line.hidden)visible++
    }
    group.hidden=!visible
    shown+=visible
  }
  button.setAttribute('aria-pressed',String(changeFilter.risky))
  $('#changecount').textContent=shown===total?total+' change groups':shown?shown+' of '+total+' change groups':'No matching change groups'
}
function record(r){
  return `<dl class="record">${coded('Run ID',r.id)}${coded('Pinned commit',r.sha)}
    ${coded('Pipeline',r.pipeline)}${r.step?fact('Step',r.step):''}
    ${fact('Started',runDate(r))}${fact('Last update',formatDay(r.updated*1000)+' · '+clock(r.updated*1000)+' UTC')}
    ${fact('Run status',esc(r.status))}${r.review_published?fact('Review','Published'):''}
    ${r.folders.map(f=>coded('Folder',f.name)+coded('Execution ID',f.execution_id)).join('')}</dl>`
}
function targetHistory(r){
  const history=targetRuns(r),check=latestDrift(r)
  return `<div class="history"><h2>${esc(r.target)}</h2>${history.map(t=>{
    const latest=t===check?'Latest drift check':t===history[0]?'Latest run':''
    const label=[latest,t.stack?'Stack '+esc(t.stack):''].filter(Boolean).join(' · ')
    const content=`<span class="hist-type">${rowIcon(t)}${t.verb}<code>${t.id.slice(0,8)}</code></span>
      <span class="hist-flags${historicalCheck(t)?' past-result':''}">${pair(t)}</span>
      <span class="hist-pr">${sourceLabel(t)}</span><time title="${runDate(t)}">${ago(t.time)}</time>
      ${label?`<small class="hist-latest">${label}</small>`:''}`
    return t===r?`<div class="hist-row" aria-current="true">${content}<b>Viewing</b></div>`:`<a class="hist-row" href="${url(t.key)}">${content}${ico('chevron-right')}</a>`
  }).join('')}</div>`
}
function phrase(counts){
  const first=['delete','replace',...phases,'create','update']
  const ops=[...first,...Object.keys(counts).filter(op=>!first.includes(op)).sort()]
  return ops.filter(op=>counts[op]).map(op=>phases.includes(op)?`${counts[op]} ${esc(op)} steps (number of replaced resources unknown)`:`${counts[op]} to ${esc(op)}`).join(', ')||'No changes'
}
function evidence(r){
  const message=r.key!==r.id&&records.get(r.id).failed?`<a class="link" href="${url(r.id)}">Overall run failed</a>`:
    r.notification_failed?'GitHub notification failed':r.failed?esc(r.key===r.id?r.status:r.folders[0].status):
    r.running?'In progress':r.intent?'Request recorded. No mutation was run.':
    r.risk?phrase(r.counts)+(r.expired?'. Preview expired':''):r.expired?'Preview expired':
    r.skipped?'Nothing ran':!r.complete?'Incomplete evidence':r.plan?phrase(r.counts):''
  const groups=r.folders.reduce((n,f)=>n+(f.review||[]).length,0)
  if(changeFilter.key!==r.key)changeFilter={key:r.key,query:'',risky:false}
  const tools=r.plan&&groups>1?`<div class="changetools"><div class="search">${ico('search',16)}<input type="search" id="changes" aria-label="Search changes" autocomplete="off" spellcheck="false" placeholder="Search operation, type or folder" value="${esc(changeFilter.query)}"><kbd>/</kbd></div>
    <button class="btn" data-risky="1" aria-pressed="false">${ico('triangle-alert',15)}Deletes and replacements</button><span id="changecount" role="status"></span></div>`:''
  const ordered=r.folders.map((f,i)=>({f,step:r.pipeline&&!['apply','destroy'].includes(r.action)&&r.folders.length>1?i+1:0}))
    .sort((a,b)=>severity(a.f,r.plan)-severity(b.f,r.plan))
  const banner=message?`<div class="banner ${r.failed?'bad':r.risk||r.expired?'warn':'neutral'}">${ico(r.risk?'triangle-alert':'info',20)}<h2>${message}</h2></div>`:''
  return `<div class="evidence">${banner}${tools}${ordered.map(({f,step})=>{
    const child=r.folders.length===1?r:records.get(folderKey(r.id,f))
    const native=Object.entries(f.changes||{})
    const totals=(r.plan?Object.entries(planned(f)).sort(([a],[b])=>destructive(b)-destructive(a)):native).map(([op,n])=>`<span>${esc(op)} <b class="op">${n}</b></span>`).join('')
    const review=[...f.review||[]].sort((a,b)=>destructive(b.op)-destructive(a.op)||neutral.includes(a.op)-neutral.includes(b.op)).map(item=>`<div data-change="${esc((item.op+' '+item.type+' '+f.name).toLowerCase())}" ${destructive(item.op)?'data-destructive':''}><span class="opname ${item.op==='create'?'o0':destructive(item.op)?'o2':[...neutral,'managed'].includes(item.op)?'muted':'o1'}">${esc(item.op)}</span><code>${esc(item.type)}</code><span>× ${item.count}</span></div>`).join('')
    return `<div class="summary"><h2>${step?`<span class="step">Step ${step}</span>`:''}${child===r?esc(f.name):`<a class="link" href="${url(child.key)}">${esc(f.name)} ${ico('arrow-right')}</a>`}</h2><div>${totals}</div></div>
      ${review?`<div class="operations">${review}</div>`:''}
      <dl class="nativefacts">
      ${!r.intent?fact('Folder status',esc(f.status||'No result recorded')):''}
      ${f.reason?fact('Failure',esc(f.reason)):''}
      ${r.drift?fact('Refresh preview',result(child)):f.outcome?fact('Outcome',esc(f.outcome)):''}
      ${f.project&&f.stack?coded('Project / stack',f.project+'/'+f.stack):''}
      ${r.plan&&native.length?fact('Native totals',native.map(([op,n])=>esc(op)+' '+n).join(', ')):''}
      ${f.managed!=null?fact('Managed resources',f.managed):''}</dl>`
  }).join('')}${r.complete?'<p class="explanation">Native totals can include stack and provider operations. Replacement phases can describe the same resource. Public types are grouped.'+(r.drift?' Refresh steps list what was read, not what differs.':'')+'</p>':''}</div>`
}
function openHelp(showShortcuts=false){
  const opener=document.activeElement
  if(loading)dialog.addEventListener('close',()=>restoreFocus(opener),{once:true})
  dialog.innerHTML=`<div class="sectionhead"><h2 id="dialogTitle">GitHub PR guide</h2>${action('close','x','Close','iconbtn')}</div>
  <div class="help">
    <p>Use a separate comment on the open GitHub pull request for each step. Check the commit and target before requesting any work.</p>
    <h3>Inspect the target</h3><code class="snippet">pulumi plan &lt;folder&gt;</code><code class="snippet">pulumi drift &lt;folder&gt;</code>
    <p>Preview runs Python. Drift compares recorded state with AWS. A failed check leaves drift unknown.</p>
    <h3>Automatic previews</h3><p>An operator can turn on previews for opened and updated pull requests in the registration. They start only for folders whose project files changed, and they never apply or destroy.</p>
    <h3>Changes stay on GitHub</h3><p>Review a fresh preview and obtain required approvals. Apply and destroy each need a request and then a separate confirmation within ten minutes. Destroy needs a destroy preview. The console cannot authorize or execute changes.</p>
    <details ${showShortcuts?'open':''}>
      <summary>Keyboard shortcuts${ico('chevron-down')}</summary>
      <dl class="record keyslist">${[['Search','/'],['Move between runs','↑ ↓'],['Open focused item','Enter'],['Return to list or dismiss','Esc'],['Keyboard shortcuts','?']].map(([label,key])=>fact(label,`<kbd>${key}</kbd>`)).join('')}</dl>
    </details>
  </div>`
  dialog.showModal()
  dialog.scrollTop=0
  const summary=dialog.querySelector('summary')
  const reveal=()=>summary.scrollIntoView({block:'start'})
  if(showShortcuts){
    summary.focus()
    reveal()
  }
  summary.parentElement.ontoggle=e=>{if(e.target.open)reveal()}
}
