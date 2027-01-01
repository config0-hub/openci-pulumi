const $=s=>document.querySelector(s)
const esc=x=>String(x).replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('"','&quot;').replaceAll('>','&gt;')
const ico=(name,size=16)=>`<svg width="${size}" height="${size}" aria-hidden="true"><use href="#i-${name}"/></svg>`
const logo='<span class="native pulumi">'+ico('pulumi',30)+'</span><span class="product-name">Pulumi<small>openci-pulumi</small></span>'
const brand='<div class="brand">'+$('#bird').innerHTML+'OpenCI</div>'
const rowIcon=r=>`<span class="type-icon ${r.drift?'dr':'pl'}">${ico(r.drift?'radar':'file-diff',19)}</span>`
const direction={Completed:'done',Failed:'bad','In progress':'busy',Unknown:'neutral',Clean:'ok',Drifted:'warn'}
const stackLabel=r=>r.stack?' · Stack '+esc(r.stack):''
const warningLabel=r=>r.uncertain?'Uncertain':r.risks.join(', ')||(r.expired?'Expired':'')
const runDate=r=>formatDay(r.time)+', '+clock(r.time).slice(0,5)+' UTC'
const findingLabel=r=>r.finding||warningLabel(r)
function finding(r){
  return r.drift?status(r.finding):`<span class="status warn"><span class="sig">${ico('triangle-alert',17)}</span>${warningLabel(r)}</span>`
}
function status(label){
  const kind=direction[label]
  const symbol={done:'circle-check',ok:'check',bad:'x',busy:'loader-circle',neutral:'circle-question-mark',warn:'triangle-alert'}[kind]
  return `<span class="status ${kind}"><span class="sig">${ico(symbol,kind==='ok'||kind==='bad'?12:17)}</span>${label}</span>`
}
const action=(cmd,icon,label,cls='btn')=>`<button type="button" class="${cls}" data-act="${cmd}" aria-label="${label}" title="${label}">${ico(icon,17)}<span>${label}</span></button>`
const copy=(val,label)=>`<button class="iconbtn copy" data-copy="${esc(val)}" aria-label="Copy ${label}" title="Copy ${label}">${ico('copy',14)}</button>`
const url=(id='',page=view)=>'#/pulumi/'+page+(id?'/'+id:'')
const sourceLabel=r=>r.pr?'#'+r.pr:r.github?'GitHub':'API'
const automatic=r=>r.automatic?'<span class="auto">Automatic</span>':''
const sourceLink=r=>r.pr?`<a class="link" href="https://github.com/${esc(r.repo)}/pull/${r.pr}" target="_blank" rel="noopener noreferrer">${ico('git-pull-request',15)}#${r.pr}</a>`:sourceLabel(r)
const nav=(to,text,count)=>`<a href="${url('',to)}" ${to===view?'aria-current="page"':''}>${ico(to==='runs'?'circle-play':'radar',18)}${text}<span class="nav-count">${count}</span></a>`
function themeButton(){
  const light=document.documentElement.dataset.theme==='light'
  const label=light?'Switch to dark mode':'Switch to light mode'
  const button=$('[data-act=theme]')
  button.title=label
  button.setAttribute('aria-label',label)
  button.innerHTML=ico(light?'moon':'sun',18)
}
function mast(){
  const title=isDrift()?'Drift':'Runs'
  $('#mast').innerHTML=`<div class="mast">
    <div class="rail">
      ${brand}
      <div class="product">${logo}</div>
      <nav aria-label="Primary">
        ${nav('runs','Runs',rows.length)}${nav('drift','Drift',checks.length)}
      </nav>
      ${action('guide','book-open','Help','guide')}
    </div>
    <div class="tools">
      <div class="path">${current?`<a href="${url()}">${title}</a><span>/</span> ${esc(current.target)}`:title}</div>
      <button type="button" class="quiet refresh" data-act="refresh" aria-label="Refresh registry" title="Read the registry again">
        ${ico('refresh-cw',15)}<span>Refresh<span class="day">${snapshot?' · '+clock(snapshot)+' UTC':''}</span></span>
      </button>
      <button type="button" class="iconbtn theme" data-act="theme"></button>
    </div></div>`
  themeButton()
}
// Requests only ask for a confirmation. They start nothing.
const mutation=r=>['apply','destroy'].includes(r.action)&&!r.intent
const whoLabel=r=>people(r).filter(([,name])=>name).map(([label,name])=>label+' '+esc(name)).join('. ')
const filters={
 runs:[['all','All runs',()=>true],['attention','Needs attention',r=>r.attention],['risk','Risky plans',r=>r.risk],['mutations','Applies and destroys',mutation],['failed','Failed',r=>r.failed],['busy','In progress',r=>r.running]],
 drift:[['all','All targets',()=>true],...['Drifted','Unknown','Clean'].map(key=>[key.toLowerCase(),key,r=>r.finding===key])]
}
const more=()=> (isDrift()?[]:[['verb','Run type',[...new Set(rows.map(r=>r.verb))]]]).concat([
 ['execution','Execution',['Completed','Failed','In progress']],
 ['region','Region',[...new Set(rows.map(r=>r.region).filter(Boolean))]],
 ['when','Started',['Last hour','Last 24 hours','Last 3 days']]]).filter(([, ,opts])=>opts.length)
const filterCount=()=>more().filter(([k])=>state[k]).length
const filtered=()=>!!(state.query||state.repo||filterCount()||state.group!=='all')
function select(field,label,options,first){
  return `<select aria-label="${label}" data-filter="${field}"><option value="">${first||'All'}</option>${options.map(v=>`<option ${state[field]===v?'selected':''}>${esc(v)}</option>`).join('')}</select>`
}
const mapMode=()=>!isDrift()&&state.layout==='map'
const orderOptions='<option value="time-desc">Newest first</option><option value="time-asc">Oldest first</option><option value="target-asc">Target A–Z</option><option value="target-desc">Target Z–A</option>'
function list(){
  const drift=isDrift()
  // A selected option can disappear when its last run expires.
  const choices=new Map(more().map(([key,,values])=>[key,values]))
  for(const key of ['verb','region'])if(!choices.get(key)?.includes(state[key]))delete state[key]
  if(!rows.some(r=>r.repo===state.repo))state.repo=''
  $('#content').innerHTML=`<div class="frame list">
   <div class="titlebar">
    <div class="heading"><h1>${drift?'Drift':'Runs'}</h1>${drift?'<span class="subhead">Latest check per target</span>':''}</div>
    ${drift?'':`<div class="layout" role="group" aria-label="Runs view">
      ${['list','map'].map(key=>`<button data-layout="${key}" aria-pressed="${state.layout===key}">${ico(key,17)}${key==='list'?'List':'Map'}</button>`).join('')}
    </div>`}
   </div>
   <div class="toolbar">
    <div class="quick-nav">
      <button class="shift before" aria-controls="tabs" aria-label="Show earlier filters" data-shift="-1" hidden>${ico('chevron-left',19)}</button>
      <div id="tabs" class="tabs ${view}" role="group" aria-label="Quick filters"></div>
      <button class="shift after" aria-controls="tabs" aria-label="Show more filters" data-shift="1" hidden>${ico('chevron-right',19)}</button>
    </div>
    <div class="controls">
     <div class="search">${ico('search',16)}<input type="search" aria-label="Search ${view}" id="search" autocomplete="off" spellcheck="false" placeholder="Search target, type, PR, commit or run" value="${esc(state.query)}"><kbd>/</kbd></div>
     <label class="btn repo">${ico('github',16)}${select('repo','Repository',[...new Set(rows.map(r=>r.repo))].sort(),'All repositories')}${ico('chevron-down',14)}</label>
     <button class="btn filter" data-act="filters" aria-expanded="${state.filtersOpen}" aria-controls="filters">${ico('list-filter',17)}Filters<span id="fcount"></span></button>
     ${mapMode()?`<select id="maporder" data-order aria-label="Sort runs" title="Group each page by repository in order of first match">${orderOptions}</select>`:''}
     <span id="count" role="status"></span>
    </div>
   </div>
   <div class="filters" id="filters" ${state.filtersOpen?'':'hidden'}><label class="mobileorder">Sort by<select aria-label="Sort runs" data-order id="ordering">${orderOptions}</select></label>${more().map(([key,label,opts])=>`<label>${label}${select(key,label,opts)}</label>`).join('')}<button class="link" data-act="resetMore">Reset filters</button></div>
   <div id="active"></div><div id="results"></div>
  </div>`
  $('#tabs').addEventListener('scroll',filterEdges,{passive:true})
  results()
}
// Keep a focused shortcut and its count clear of either scroll control.
function filterEdges(){
  const rail=$('#tabs')
  if(!rail)return
  const before=$('.shift.before'),after=$('.shift.after')
  before.hidden=rail.scrollLeft<=1
  after.hidden=rail.scrollWidth-rail.clientWidth-rail.scrollLeft<=1
  // Name the active filter beside Clear all while its button is obscured.
  const chip=$('[data-act="clearGroup"]')
  if(!chip)return
  const active=$('#tabs [aria-pressed=true]')
  const left=active.offsetLeft-rail.scrollLeft
  const inset=control=>control.hidden?0:control.offsetWidth+8
  chip.hidden=left>=inset(before)&&left+active.offsetWidth<=rail.clientWidth-inset(after)
}
function showFilter(button){
  if(!button)return
  const rail=$('#tabs')
  filterEdges()
  const left=button.offsetLeft-rail.scrollLeft
  const right=left+button.offsetWidth
  if(left<$('.shift.before').offsetWidth+4)rail.scrollLeft+=left-48
  else if(right>rail.clientWidth-$('.shift.after').offsetWidth-4)rail.scrollLeft+=right-rail.clientWidth+48
  filterEdges()
}
function revealActive(){
  showFilter($('#tabs :focus')||$('#tabs [aria-pressed=true]'))
}
function scopeRows(){
  const base=isDrift()?checks:rows
  const terms=state.query.trim().toLowerCase().split(/\s+/)
  return base.filter(r=>{
    if(['repo','region','execution','verb'].some(k=>state[k]&&r[k]!==state[k]))return false
    if(state.when&&snapshot-r.time>({'Last hour':1,'Last 24 hours':24,'Last 3 days':72}[state.when]*36e5))return false
    const text=[r.id,r.sha,r.repo,r.actor,sourceLabel(r),r.pipeline,r.target,r.region,r.verb,r.execution,r.finding,
      r.risk?'risky':'',r.expired?'expired':'',r.automatic?'automatic':'',r.skipped?'skipped':'',r.requested_by,
      r.unmerged.length?'unmerged':'',...(r.removed_folders||[]),
      ...r.folders.flatMap(f=>[f.name,f.project,f.stack,f.account,f.execution_id,...(f.review||[]).map(item=>item.type)])].join(' ').toLowerCase()
    return terms.every(q=>text.includes(q))
  })
}
const quickTitles={attention:'Failed runs, risky or expired plans, unmerged applies, open drift findings',risk:'Plans with destructive changes',mutations:'Confirmed or attempted applies and destroys, with who asked and who confirmed',unknown:'No conclusive drift evidence',clean:'A successful check explicitly reported no differences'}
function pagination(pages){
  const index=state.page
  const visible=[...new Set([0,index-1,index,index+1,pages-1])].filter(n=>n>=0&&n<pages)
  const numbers=visible.map((n,i)=>{
    const gap=i&&n>visible[i-1]+1?'…':''
    return `${gap}<button class="iconbtn" data-goto="${n}" aria-label="Page ${n+1}" ${n===index?'aria-current="page"':''}>${n+1}</button>`
  }).join('')
  return `<div class="pages">
    <button class="iconbtn" aria-label="Previous page" data-page="-1" ${!index?'disabled':''}>${ico('chevron-left')}</button>
    ${numbers}
    <button class="iconbtn" aria-label="Next page" data-page="1" ${index===pages-1?'disabled':''}>${ico('chevron-right')}</button>
  </div>`
}
function results(){
  document.querySelectorAll('[data-order]').forEach(el=>el.value=state.sort+(state.asc?'-asc':'-desc'))
  const base=scopeRows(), options=filters[view], drift=isDrift()
  const focus=document.activeElement?.dataset
  $('#tabs').innerHTML=options.map(([key,name,pred])=>`<button data-group="${key}" aria-pressed="${state.group===key}" title="${quickTitles[key]||name}">${key==='all'?'':'<i aria-hidden="true"></i>'}${name}<span>${base.filter(pred).length}</span></button>`).join('')
  $('#fcount').textContent=filterCount()||''
  const [,groupName,matches]=options.find(o=>o[0]===state.group)
  const groupChip=state.group==='all'?'':`<button class="filtertag" data-act="clearGroup" aria-label="Remove ${groupName} filter" hidden>${groupName} ${ico('x',13)}</button>`
  $('#active').innerHTML=groupChip+more().filter(([k])=>state[k]).map(([k,label])=>`<button class="filtertag" data-unset="${k}">${label} · ${esc(state[k])} ${ico('x',13)}</button>`).join('')+(filtered()?'<button class="link" data-act="clear">Clear all</button>':'')
  const filteredRows=base.filter(matches).sort((a,b)=>(state.asc?1:-1)*(state.sort==='time'?a.time-b.time:a.target.localeCompare(b.target)))
  const count=filteredRows.length
  state.page=Math.max(0,Math.min(state.page,Math.ceil(count/limit)-1))
  const start=state.page*limit, page=filteredRows.slice(start,start+limit)
  const th=(label,k)=>`<th scope="col" aria-sort="${state.sort===k?(state.asc?'ascending':'descending'):'none'}"><button data-sort="${k}">${label}${ico(state.sort===k?state.asc?'arrow-up':'arrow-down':'arrow-up-down',14)}</button></th>`
  const targetCol=th('Target','target')
  const chronology=`<th class="checks-head" scope="col"><span class="sr check-label">Recent checks</span><span class="sequence">Older ${ico('arrow-right',14)} <strong>Latest</strong></span></th>`
  const headers=drift?targetCol+'<th>Drift status</th><th>Execution</th>'+chronology:'<th>Run</th>'+targetCol+'<th>Result</th><th>Execution</th>'
  const controls=count>limit?pagination(Math.ceil(count/limit)):''
  const unit=drift?'target':'run'
  const content=mapMode()?runMap(page):`<table class="${view}" aria-label="${drift?'Latest drift checks':'Run history'}"><thead><tr>${headers}<th>Source</th>${th(drift?'Checked':'Started','time')}<th aria-label="Details"></th></tr></thead><tbody>${page.map(row).join('')}</tbody></table>`
  disconnectMap()
  $('#results').innerHTML=count?`<div class="${mapMode()?'map-results':'panel registry'}">${content}
   <div class="foot"><span>${start+1}–${start+page.length} of ${count} ${unit}${count!==1?'s':''}</span>${controls}<span class="stamp">${ico('clock-3',14)} ${clock(snapshot)} UTC</span></div></div>`:`<div class="panel empty">${ico('search',28)}<h2>No matching ${unit}s</h2><p>Try a different search or remove a filter.</p><button data-act="clear" class="btn primary">Clear search and filters</button></div>`
  if(!count&&!filtered())$('#results').innerHTML=`<div class="panel empty"><h2>No ${drift?'drift checks':'runs'} yet</h2><p>No retained ${drift?'checks with known targets':'runs'} for the configured trigger. Refresh to check again.</p></div>`
  if(mapMode()&&count)connectMap()
  revealActive()
  $('#count').textContent=(count>limit?`${start+1}–${start+page.length} of `:'')+count+' '+unit+(count===1?'':'s')
  for(const k of ['group','sort','goto','page'])if(focus?.[k])document.querySelector(`[data-${k}="${focus[k]}"]:not(:disabled)`)?.focus({preventScroll:true})
}
function busyLabel(r){
  if(r.reason!=='Target busy')return ''
  return r.selection?(r.pipeline?'Pipeline target busy':'Selected target busy'):'Target busy'
}
function result(r){
  const recovery=r.uncertain?'Do not resubmit':busyLabel(r)
  const notice=recovery?`<div class="warn">${recovery}</div>`:''
  if(r.drift){
    const check=historicalCheck(r)?`<span class="past-result">${status(r.finding)}<small>Historical</small></span>`:status(r.finding)
    return notice?`<div>${check}${notice}</div>`:check
  }
  if(notice)return notice
  if(r.failed)return '<span class="bad">Failed</span>'
  if(r.running)return '<span class="muted">'+(r.status==='accepted'?'Accepted':'Running…')+'</span>'
  if(r.intent)return '<span>Confirmation requested</span>'
  if(r.skipped)return '<span class="muted">Skipped</span>'
  if(!r.complete)return '<span class="muted">Incomplete</span>'
  if(r.action==='report')return '<span>'+r.folders.reduce((n,f)=>n+f.managed,0)+' managed</span>'
  const warning=warningLabel(r)
  const totals=['create','update','replace','delete']
  const counts=totals.map((op,i)=>{
    const n=r.counts[op]||0
    return op==='replace'&&!n?'':`<span class="op o${Math.min(i,2)} ${n?'':'zero'}" title="${op} ${n}" aria-label="${op} ${n}">${['+','~','±','−'][i]}${n}</span>`
  }).join('')
  const other=Object.keys(r.counts).some(k=>!totals.includes(k)&&k!=='same'&&r.counts[k])
  const earlier=r.unmerged.length?`<span class="risk">${ico('git-fork',14)}Unmerged PR</span>`:''
  if(!warning&&!other&&!earlier&&!totals.some(op=>r.counts[op]))return '<span class="muted">No changes</span>'
  return `<div class="numbers">${other?"See details":counts}${warning?`<span class="risk">${ico('triangle-alert',15)}${warning}</span>`:''}${earlier}</div>`
}
function historyStrip(r){
  return `<div class="strip" role="group" aria-label="Checks, oldest to newest">${targetRuns(r).filter(t=>t.drift).slice(0,4).reverse().map(t=>{
    const label=`${t===r?'Latest drift check':'Historical check'} · ${runDate(t)} · ${t.finding} · ${t.execution}${stackLabel(t)}`
    return `<a href="${url(t.key)}" data-check="${t.key}" ${t===r?'aria-current="true"':''} class="${direction[t.finding]}" title="${label}" aria-label="${label}">${ico(t.finding==='Clean'?'check':t.finding==='Drifted'?'triangle-alert':'circle-question-mark',14)}</a>`
  }).join('')}</div>`
}
function runLink(r,label){
  return `<a class="open" href="${url(r.key)}" data-id="${r.key}" aria-label="${historicalCheck(r)?'Historical check':r.verb} · ${esc(r.target)}${stackLabel(r)} · ${findingLabel(r)?findingLabel(r)+" · ":""}${r.execution} · ${sourceLabel(r)}">${label}</a>`
}
function row(r){
  const drift=isDrift()
  const anchor=label=>runLink(r,label)
  const who=mutation(r)?`<small>${whoLabel(r)}</small>`:''
  const target=`<td class="target"><strong>${drift?anchor(esc(r.target)):esc(r.target)}</strong><small>${esc(r.repo)}${stackLabel(r)}</small>${who}</td>`
  const run=`<td class="run"><div>${rowIcon(r)}<div>${anchor(r.verb)}<small class="mono">${r.id.slice(0,8)}</small>${automatic(r)}</div></div></td>`
  const exec=`<td class="exec">${status(r.execution)}</td>`
  return `<tr data-key="${r.key}">
    ${drift?target+`<td class="out">${status(r.finding)}</td>`+exec+`<td class="trend">${historyStrip(r)}</td>`:run+target+`<td class="out">${result(r)}</td>`+exec}
    <td class="source"><div>${sourceLink(r)}<span class="truncate">${esc(r.actor||'')}</span></div><small>${ico('git-commit-horizontal',15)}<span class="mono">${r.sha.slice(0,7)}</span></small></td>
    <td class="time" title="${runDate(r)}">${ago(r.time)}<small>${clock(r.time)} UTC</small></td>
    <td class="go">${ico('chevron-right',17)}</td></tr>`
}
