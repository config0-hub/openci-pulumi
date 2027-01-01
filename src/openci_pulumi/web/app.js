let view,state,current,toastTimer,loading=false,error=""
const limit=10, states={}
const isDrift=()=>view==='drift'
const initial=()=>({layout:'map',collapsed:new Set(),expanded:new Set(),query:'',repo:'',page:0,group:'all',sort:'time',asc:false,scroll:0,last:'',lastCheck:'',filtersOpen:false})
const dialog=$('dialog')
const scrollRoot=document.scrollingElement
function revealRow(link){
  const row=link.closest('[data-key]')
  const bounds=(row||link).getBoundingClientRect()
  const bottom=scrollRoot.clientHeight
  const visibleTop=Math.max(0,$('#mast').getBoundingClientRect().bottom)
  if(!row&&bounds.top>=visibleTop&&bounds.bottom<=bottom)return
  if(bounds.top<visibleTop+8)scrollRoot.scrollTop+=Math.floor(bounds.top-visibleTop-8)
  else if(bounds.bottom>bottom-8)scrollRoot.scrollTop+=Math.ceil(bounds.bottom-bottom+8)
}
function rememberDetail(link=history.state?.link){
  // Traversal can change the URL before hashchange replaces the old detail.
  if(!current||location.hash!==url(current.key))return
  const pane=$('[data-pane][aria-pressed=true]')?.dataset.pane
  const scroll=scrollRoot.scrollTop
  if(pane!=='history')link=null
  if(pane&&(history.state?.pane!==pane||history.state.scroll!==scroll||history.state.link!==link)){
    history.replaceState({pane,scroll,link},'')
  }
}
function route(refreshing=false){
  const [,,v,id]=location.hash.split('/')
  view=v==='drift'?'drift':'runs'
  state=states[view]??=initial()
  current=records.get(id)
  document.title=`${current?current.verb+(current.folders.length||current.pipeline?' · '+current.target:''):isDrift()?'Drift':'Runs'} — OpenCI Pulumi`
  if(dialog.open&&!refreshing)dialog.close()
  disconnectMap()
  mast()
  $('[data-act=refresh]').disabled=loading
  if(!snapshot||error||id&&!current){
    $('#content').innerHTML=`<div class="frame"><section class="panel empty" role="status"><h2>${error?'Registry unavailable':loading?'Reading registry…':'Run unavailable'}</h2><p>${esc(error)}</p>${id?`<a class="link" href="${url()}">Back to ${view}</a>`:''}</section></div>`
    return
  }
  if(refreshing&&!current)state.scroll=scrollRoot.scrollTop
  if(current)detail(current)
  else list()
  scrollRoot.scrollTop=current?history.state?.scroll||0:state.scroll
  if(refreshing)return
  const remembered=!current&&state.last&&(
    (state.lastCheck&&$(`[data-check="${state.lastCheck}"]`))||$(`[data-id="${state.last}"]:not([hidden] *)`)
  )
  const link=current&&history.state?.link&&$(`a.hist-row[href="${history.state.link}"]`)
  const destination=link||remembered||$('#content')
  destination.focus({preventScroll:true})
  if(link||remembered)revealRow(destination)
}
// A refresh replaces the controls, including the one a modal would return to.
function restoreFocus(el){
  if(el.isConnected||dialog.open)return
  if(document.activeElement!==document.body&&!dialog.contains(document.activeElement))return
  const key=el.getAttributeNames().find(name=>name.startsWith('data-'))
  const control=el.id?document.getElementById(el.id):
    key?$(`[${key}="${CSS.escape(el.getAttribute(key))}"]`):
    el.href&&[...document.links].find(a=>a.href===el.href&&a.className===el.className)
  control?.focus({preventScroll:true})
  if(control?.matches('a.hist-row')&&control===document.activeElement)revealRow(control)
}
async function refresh(){
  if(loading)return
  if(current)rememberDetail()
  loading=true
  error=''
  route(true)
  try{
    const response=await fetch('/api/runs',{headers:{'X-OpenCI':'console'}})
    if(!response.ok)error=await response.text()||'Registry request failed.'
    else populate(await response.json())
  }catch{
    error='Could not load runs. Check the local console process and refresh.'
  }
  if(error){rows=[];checks=[];records.clear();historyByTarget.clear();snapshot=null}
  loading=false
  const active=document.activeElement
  const selection=active.id==='search'&&[active.selectionStart,active.selectionEnd,active.selectionDirection]
  route(true)
  restoreFocus(active)
  if(selection)$('#search')?.setSelectionRange(...selection)
}
function update(patch={},page=0,paging=false){
  state.collapsed.clear()
  Object.assign(state,patch,{page})
  results()
  if(paging){$('#results').scrollIntoView({block:'start'});$('.open')?.focus({preventScroll:true})}
}
function clearAll(){
  for(const [k] of more())delete state[k]
  Object.assign(state,initial(),{layout:state.layout})
  list()
  $('#search').focus()
}
function notify(text){
  $('#toast').textContent=text
  clearTimeout(toastTimer)
  toastTimer=setTimeout(()=>$('#toast').textContent='',2000)
}
async function copyValue(value,button){
  try{
    await navigator.clipboard.writeText(value)
    if(!button.classList.contains('copy')){notify('Review summary copied');return}
    const before=button.innerHTML
    button.innerHTML=ico('check',15)
    setTimeout(()=>button.innerHTML=before,1400)
    notify('Copied to clipboard')
  }catch{
    dialog.innerHTML=`<div class="sectionhead"><h2 id="dialogTitle">Copy selected text</h2>${action('close','x','Close','iconbtn')}</div><div class="help"><p>Clipboard access is unavailable. Use your device’s copy command.</p><textarea readonly aria-label="Text to copy">${esc(value)}</textarea></div>`
    dialog.showModal()
    $('textarea').select()
  }
}
document.addEventListener('input',e=>{
  if(e.target.id==='search')update({query:e.target.value})
  if(e.target.id==='changes'){changeFilter.query=e.target.value;filterChanges()}
})
document.addEventListener('change',e=>{
  if(e.target.hasAttribute('data-order')){
    const [sort,order]=e.target.value.split('-')
    update({sort,asc:order==='asc'})
  }
  const key=e.target.dataset.filter
  if(key)update({[key]:e.target.value})
})
document.addEventListener('click',e=>{
  const a=e.target.closest('a')
  if(e.target===dialog&&e.target.closest('dialog')){ const b=dialog.getBoundingClientRect();if(e.clientX<b.left||e.clientX>b.right||e.clientY<b.top||e.clientY>b.bottom)dialog.close();return }
  if(a?.classList.contains('skip')){e.preventDefault();$('#content').focus();return}
  const tr=e.target.closest('[data-key]')
  if(current&&a)rememberDetail(a.matches('.hist-row')?a.hash:null)
  if(!current&&a){
    state.scroll=scrollRoot.scrollTop
    if(tr){
      state.last=tr.dataset.key
      state.lastCheck=a?.dataset.check||''
    }
  }
  if(tr&&!a&&!e.target.closest('button,.info')&&!window.getSelection().toString()){tr.querySelector('.open').click();return}
  const b=e.target.closest('button')
  if(!b)return
  const d=b.dataset
  if(d.act==='theme'){
    const root=document.documentElement
    root.dataset.theme=root.dataset.theme==='dark'?'light':'dark'
    themeButton()
    revealActive()
    drawMap()
  }
  if(d.layout&&state.layout!==d.layout){
    state.layout=d.layout
    state.collapsed.clear()
    list()
    $('[data-layout="'+d.layout+'"]').focus({preventScroll:true})
  }
  if(d.repository||d.info)toggleNode(b)
  if(d.copy)copyValue(d.copy,b)
  if(d.shift){
    const rail=$('#tabs')
    const forward=d.shift==='1'
    const options=[...rail.children]
    const next=forward?options.find(o=>o.offsetLeft+o.offsetWidth>rail.scrollLeft+rail.clientWidth-b.offsetWidth):
      options.reverse().find(o=>o.offsetLeft<rail.scrollLeft+b.offsetWidth)
    rail.scrollLeft=forward?rail.scrollWidth:0
    next?.focus({preventScroll:true})
    filterEdges()
  }
  if(d.group)update({group:d.group})
  if(d.sort)update({sort:d.sort,asc:state.sort===d.sort?!state.asc:d.sort==='target'})
  if(d.page||d.goto)update({},d.page?state.page+Number(d.page):Number(d.goto),true)
  if(d.unset){update({[d.unset]:''});$('select[data-filter="'+d.unset+'"]').value='';$('.filter').focus()}
  if(d.act==='refresh')refresh()
  if(d.act==='filters'){
    const panel=$('.filters')
    state.filtersOpen=panel.hidden
    panel.hidden=!state.filtersOpen
    b.setAttribute('aria-expanded',String(state.filtersOpen))
  }
  if(d.act==='resetMore'){
    state.sort='time';state.asc=false
    for(const [key] of more()){state[key]='';$('select[data-filter="'+key+'"]').value=''}
    update()
  }
  if(d.act==='clearGroup'){
    update({group:'all'})
    $('[data-group="all"]').focus({preventScroll:true})
  }
  if(d.act==='clear')clearAll()
  if(d.act==='close')dialog.close()
  if(d.act==='guide')openHelp()
  if(d.risky){changeFilter.risky=!changeFilter.risky;filterChanges()}
  if(d.pane){showPane(d.pane);rememberDetail()}
})
document.addEventListener('focusin',e=>{
  if(e.target.matches('[data-group]'))showFilter(e.target)
  if(e.target.matches('tbody a:focus-visible,.leaf .open:focus-visible'))revealRow(e.target)
})
window.addEventListener('resize',revealActive)
document.fonts.ready.then(revealActive)
document.addEventListener('keydown',e=>{
  if(e.ctrlKey||e.metaKey||e.altKey||dialog.open)return
  const key=e.key
  if(e.target.matches('[data-group]')&&['ArrowRight','ArrowLeft','Home','End'].includes(key)){
    e.preventDefault()
    const options=[...$('#tabs').children]
    const i=options.indexOf(e.target)
    const n={Home:0,End:options.length-1,ArrowRight:i+1,ArrowLeft:i-1}[key]
    options[n]?.focus({preventScroll:true})
    return
  }
  if(key==='Escape'){
    if(e.target.id==='search'&&state.query){e.preventDefault();e.target.value='';update({query:''});return}
    if(e.target.id==='changes'&&changeFilter.query){e.preventDefault();e.target.value=changeFilter.query='';filterChanges();return}
    if(current){location.hash=url();return}
    if($('.filters')&&!$('.filters').hidden){$('.filter').click();$('.filter').focus();return}
    e.target.blur();return
  }
  if(e.target.matches('input,select,textarea'))return
  if(key==='?'){e.preventDefault();openHelp(true);return}
  const search=$('#search,#changes')
  if(key==='/'&&search){e.preventDefault();search.focus();search.select();return}
  if(key==='ArrowDown'||key==='ArrowUp'){
    const links=[...document.querySelectorAll('.open:not([hidden] *)')]
    if(!links.length||!e.target.matches('.open,body,main'))return
    e.preventDefault()
    const i=links.indexOf(e.target)
    links[i<0?0:(i+(key==='ArrowDown'?1:-1)+links.length)%links.length].focus({preventScroll:true})
  }
})
history.scrollRestoration='manual'
document.addEventListener('scrollend',()=>rememberDetail())
window.addEventListener('hashchange',()=>route())
refresh()
