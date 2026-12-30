const fact=(name,value)=>`<div><dt>${name}</dt><dd>${value}</dd></div>`
const coded=(name,value)=>value?fact(name,`<code>${esc(value)}</code>${copy(value,name)}`):''
const pair=r=>(findingLabel(r)?finding(r):'')+status(r.execution)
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
  const selection=r.selection?pipeline+'Selected folders: '+r.selection.join(', ')+'. The run does not identify the busy target. ':''
  const guidance=confirmation||(busy?
    selection+'Check the owning run and engine job with an operator. Do not resubmit or clear locks while the outcome is uncertain.':
    'Do not resubmit or clear locks. Ask an operator to check the owning run and engine job and reconcile the outcome before continuing.')
  const target=r.folders.length||r.pipeline?r.target:''
  const summary=[r.repo+' '+sourceLabel(r),r.verb+(target?' · '+target+stackLabel(r):'')+' · '+runDate(r),
    historical?'Historical check':'',r.finding,r.key!==r.id?'Folder: '+r.execution:'','Run: '+r.status,
    r.risk?warningLabel(r):'',r.expired?'Preview expired':'',warning,warning?guidance:'',r.sha,r.id].filter(Boolean).join('\n')
  $('#content').innerHTML=`<article class="frame detail">
   <div class="crumb"><a class="link" href="${url()}" id="back">${ico('arrow-left',16)}Back to ${isDrift()?'Drift':'Runs'}</a>
    <span class="runid">Run ID <code title="${r.id}">${r.id.slice(0,8)}…${r.id.slice(-6)}</code>${copy(r.id,'run ID')}</span></div>
   <div class="detailtitle">
    ${rowIcon(r)}<h1>${r.verb}${target?`<span class="divide">/</span>${esc(target)}`:''}</h1>
    <div class="verdict${historical?' past-result':''}">${historical?'<span class="selection-age">Historical check</span>':''}${pair(r)}</div>
    <div class="runwhen">${ico('clock-3')}${runDate(r)}</div>
   </div>
   ${warning?`<div class="banner warn">${ico('triangle-alert',20)}<div><h2>${warning}</h2><p>${esc(guidance)}</p></div></div>`:''}
   ${newerLinks(r)}
   <dl class="facts panel">
    ${fact('Repository',ico('github')+esc(r.repo))}
    ${fact('Source',sourceLink(r)+' '+esc(r.actor||''))}
    ${fact('Commit',`<code title="${r.sha}">${r.sha.slice(0,8)}</code>${copy(r.sha,'commit SHA')}`)}
    ${account?fact('AWS account',esc(account)):''}
    ${r.stack?fact('Stack',esc(r.stack)):''}
    ${r.region?fact('Region',esc(r.region)):''}
   </dl>
   <div class="detailgrid">
    <section class="panel review"><div class="panes" role="group" aria-label="Run information">
      <button data-pane="evidence">${r.drift?'Drift evidence':r.plan?'Preview':'Evidence'}</button>
      <button data-pane="record">Run details</button>
      ${r.identity?'<button data-pane="history">Target history</button>':''}
    </div><div id="pane"></div></section>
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
function evidence(r){
  const message=r.key!==r.id&&records.get(r.id).failed?`<a class="link" href="${url(r.id)}">Overall run failed</a>`:
    r.notification_failed?'GitHub notification failed':r.failed?esc(r.key===r.id?r.status:r.folders[0].status):
    r.running?'In progress':r.intent?'Request recorded. No mutation was run.':
    r.expired?'Preview expired':r.risk?'Review deletions and replacements':!r.complete?'Incomplete evidence':''
  const banner=message?`<div class="banner ${r.failed?'bad':r.risk||r.expired?'warn':'neutral'}">${ico(r.risk?'triangle-alert':'info',20)}<h2>${message}</h2></div>`:''
  return `<div class="evidence">${banner}${r.folders.map(f=>{
    const child=r.folders.length===1?r:records.get(folderKey(r.id,f))
    const totals=Object.entries(f.changes||{}).map(([op,n])=>`<span>${esc(op)} <b class="op">${n}</b></span>`).join('')
    const review=(f.review||[]).map(item=>`<div><span class="opname ${item.op==='create'?'o0':/delete|replace/.test(item.op)?'o2':'o1'}">${esc(item.op)}</span><code>${esc(item.type)}</code><span>× ${item.count}</span></div>`).join('')
    return `<div class="summary"><h2>${child===r?esc(f.name):`<a class="link" href="${url(child.key)}">${esc(f.name)} ${ico('arrow-right')}</a>`}</h2><div>${totals}</div></div>
      ${review?`<div class="operations">${review}</div>`:''}
      <dl class="nativefacts">
      ${!r.intent?fact('Folder status',esc(f.status||'No result recorded')):''}
      ${f.reason?fact('Failure',esc(f.reason)):''}
      ${r.drift?fact('Refresh preview',result(child)):f.outcome?fact('Outcome',esc(f.outcome)):''}
      ${f.project&&f.stack?coded('Project / stack',f.project+'/'+f.stack):''}
      ${f.managed!=null?fact('Managed resources',f.managed):''}</dl>`
  }).join('')}${r.complete?'<p class="explanation">Native totals can include stack and provider operations. Replacement phases can describe the same resource. Public types are grouped.</p>':''}</div>`
}
function openHelp(showShortcuts=false){
  const opener=document.activeElement
  if(loading)dialog.addEventListener('close',()=>restoreFocus(opener),{once:true})
  dialog.innerHTML=`<div class="sectionhead"><h2 id="dialogTitle">GitHub PR guide</h2>${action('close','x','Close','iconbtn')}</div>
  <div class="help">
    <p>Use a separate comment on the open GitHub pull request for each step. Check the commit and target before requesting any work.</p>
    <h3>Inspect the target</h3><code class="snippet">pulumi plan &lt;folder&gt;</code><code class="snippet">pulumi drift &lt;folder&gt;</code>
    <p>Preview runs Python. Drift compares recorded state with AWS. A failed check leaves drift unknown.</p>
    <h3>Changes stay on GitHub</h3><p>Review a fresh preview and obtain required approvals. Apply and destroy each require an intent and separate confirmation within ten minutes. Destroy needs a destroy preview. The console cannot authorize or execute changes.</p>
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
