'use strict';
const $ = id => document.getElementById(id);
const all = sel => [...document.querySelectorAll(sel)];
const narrow = () => matchMedia('(max-width:900px)').matches;
const fmt = n => Number(n).toLocaleString('ru-RU');
const plurals = new Intl.PluralRules('ru');
const quantity = (n,one,few,many) => ({one,few})[plurals.select(n)]||many;
const stamp = date => date ? date.slice(0,10).split('-').reverse().join('.') : 'Дата неизвестна';
const clock = ms => Math.floor(ms/60000)+':'+String(Math.floor(ms/1000)%60).padStart(2,'0');
let profile=null;
const scoped = path => path+'?session='+encodeURIComponent(profile.session);
const media = (a,kind) => scoped('/media/'+kind+'/'+a.id+'/'+a.version);
const icons = {
  trash:'M3 6H21M6 6L7 21H17L18 6M9 6V3H15V6M10 10V17M14 10V17',
  share:'M8 9H4V21H20V9H16M12 15V2M7 7L12 2L17 7',
  eye:'M2 12Q12 -3 22 12Q12 27 2 12ZM9 12A3 3 0 1 0 15 12A3 3 0 1 0 9 12',
  slash:'M3 3L21 21M8 6Q16 3 22 12L19 16M5 8L2 12Q8 21 16 18M10 10Q8 15 14 14',
  key:'M14 4A5 5 0 1 1 12 12L4 20H2V16L10 8A5 5 0 0 1 14 4M15 7H16M5 14L8 17',
  face:'M3 9V4H8M16 4H21V9M21 15V20H16M8 20H3V15M9 10V11M15 10V11M9 14Q12 17 15 14',
  panel:'M3 4H21V20H3ZM15 4V20',books:'M4 5V20M8 5V20M12 5V20M16 5L21 20',
  grid:'M3 3H13V13H3ZM16 3H21V8H16ZM16 11H21V21H16ZM3 16H13V21H3Z',
  pick:'M10 3H21V21H10ZM6 5V19M2 7V17',search:'M16 16L21 21M17 10A7 7 0 1 1 3 10A7 7 0 1 1 17 10',
  sliders:'M3 5H8M12 5H21M3 12H14M18 12H21M3 19H6M10 19H21M10 3V7M16 10V14M8 17V21',
  more:'M5 12h.2M12 12h.2M19 12h.2',plus:'M4 12H20M12 4V20',x:'M5 5L19 19M5 19L19 5',
  people:'M13 8A4 4 0 1 1 5 8A4 4 0 1 1 13 8M2 20Q2 14 9 14T16 20M16 4Q22 8 16 12M18 14Q22 15 22 20',
  place:'M12 22Q4 14 4 9A8 8 0 0 1 20 9Q20 14 12 22ZM15 9A3 3 0 1 1 9 9A3 3 0 1 1 15 9',
  process:'M21 10A9 9 0 1 0 21 15M21 5V10H16M12 8V13L15 15',
  sort:'M7 4V20M3 16L7 20L11 16M12 5H21M12 9H18M12 13H15',
  stack:'M3 9H18V21H3ZM6 5H21V17M9 2H21',logout:'M12 4H4V20H12M10 12H22M17 7L22 12L17 17',
  download:'M4 16V21H20V16M12 3V16M6 10L12 16L18 10',full:'M3 9V3H9M15 3H21V9M21 15V21H15M9 21H3V15',
  folder:'M2 5H10L12 7H22V20H2Z',movie:'M6 4L20 12L6 20Z'
};
function icon(key){
  const n='http://www.w3.org/2000/svg',svg=document.createElementNS(n,'svg'),path=document.createElementNS(n,'path');
  svg.setAttribute('viewBox','0 0 24 24');svg.setAttribute('aria-hidden','true');
  path.setAttribute('d',icons[key]); if(key==='more') path.setAttribute('stroke-width','3.4');
  svg.append(path);return svg;
}
function el(tag,text='',cls=''){
  const node=document.createElement(tag);node.textContent=text;node.className=cls;return node;
}
function button(label,fn,ico){
  const b=el('button',label);b.type='button';b.onclick=fn;if(ico)b.prepend(icon(ico));return b;
}
all('[data-icon]').forEach(n=>{
  if(!n.title)n.title=n.textContent;
  n.setAttribute('aria-label',n.title);n.prepend(icon(n.dataset.icon));
});
all('[data-close]').forEach(n=>n.onclick=()=>n.closest('dialog').close());
all('dialog').forEach(d=>d.addEventListener('click',e=>{
  const box=d.getBoundingClientRect();
  if(e.target===d&&(e.clientX<box.left||e.clientX>box.right||e.clientY<box.top||e.clientY>box.bottom))d.close();
}));
const prefs=localStorage;
prefs.removeItem('theme');
let logged=false,noticeTimer;
function notify(msg){
  $('notice').textContent=msg;$('notice').hidden=false;clearTimeout(noticeTimer);
  noticeTimer=setTimeout(()=>$('notice').hidden=true,3600);
}
function lock(){
  if(profile){logged=false;profile=null;location.replace('/?signin');return}
  $('gate').hidden=false;$('shell').hidden=true;$('user').focus();
}
async function request(path,data){
  const opts={cache:'no-store',credentials:'same-origin',headers:{}};
  if(profile)opts.headers['X-FotoArchive-Session']=profile.session;
  if(data!==undefined)Object.assign(opts,{method:'POST',headers:{...opts.headers,'Content-Type':'application/json','X-FotoArchive':'1'},body:JSON.stringify(data)});
  const res=await fetch(path,opts);
  if(!res.ok){
    if(res.status===401&&path!=='/api/login')lock();
    throw new Error(String(res.status));
  }
  return res.json();
}
$('gate').onsubmit=async e=>{
  e.preventDefault();const submit=e.currentTarget.querySelector('button');submit.disabled=true;
  $('authError').textContent='';
  try{
    const identity=await request('/api/login',{user:$('user').value,password:$('password').value});
    history.replaceState(null,'','/');
    unlock(identity);
  }catch(err){
    $('authError').textContent=err.message==='429'?'Слишком много попыток. Повторите через пять минут.':
      err.message==='401'?'Проверьте имя и пароль.':'Нет соединения с сервером';
  }finally{$('password').value='';submit.disabled=false}
};
$('logout').onclick=async()=>{try{await request('/api/logout',{});lock()}catch{if(logged)notify('Ошибка выхода. Повторите попытку.')}};
$('menu').onclick=()=>$('settings').showModal();

const sc=$('scroller'),grid=$('grid'),shell=$('shell'),form=$('filterForm');
const state={media_kind:'',sort:'newest',stacks:true};
let nav={},expanded=new Set(),rows=[],total=0,more=false,busy=false,epoch=0,focus=-1,mode='library';
let selected=new Map(),painted=new Map(),period=[],step=1,cols=1,queued=false,metaId=0;
let mosaic=prefs.getItem('mosaic')!=='0',anchorLoading=false;
$('zoom').value=prefs.getItem('zoom')||(narrow()?126:185);
function closeRail(){if(narrow())shell.classList.add('collapsed')}
$('nav').onclick=()=>{shell.classList.toggle('collapsed');if(narrow())toggleDetails(false)};
$('scroller').onclick=()=>closeRail();
function resetSearch(){
  for(const k of ['q','people','similar','any','examples','rejected'])delete state[k];
  $('query').value='';
}
function setScope(k,v){
  delete state.folder;
  if(k!=='folder')delete state.collection_id;
  resetSearch();
  if(k)state[k]=v;
  closeRail();reload();
}
$('archive').onclick=()=>{
  closeMap(false);
  Object.keys(state).filter(k=>!['stacks','sort'].includes(k)).forEach(k=>delete state[k]);
  state.media_kind='';form.elements.date_to.setCustomValidity('');form.reset();$('findFolder').value='';
  setScope();
};
$('search').onsubmit=e=>{e.preventDefault();const query=$('query').value.trim();resetSearch();state.q=query;if(query)state.sort='relevance';$('query').value=query;reload()};
$('query').onsearch=()=>{if(!$('query').value&&state.q){resetSearch();reload()}};
$('filter').onclick=()=>{
  form.elements.date_to.setCustomValidity('');
  for(const n of form.elements)if(n.name){
    if(n.type==='checkbox')n.checked=!!state[n.name];else n.value=state[n.name]||'';
  }
  $('filters').showModal();
};
for(const name of ['date_from','date_to']){
  form.elements[name].oninput=()=>{
    form.elements.date_to.setCustomValidity('');
    form.elements.unknown_date.checked=false;
  };
}
form.elements.unknown_date.onchange=()=>{
  if(form.elements.unknown_date.checked){
    form.elements.date_to.setCustomValidity('');
    form.elements.date_from.value='';form.elements.date_to.value='';
  }
};
form.onsubmit=e=>{
  e.preventDefault();
  const {date_from:lo,date_to:hi}=form.elements;
  if(lo.value&&hi.value&&lo.value>hi.value){
    hi.setCustomValidity('Конец периода раньше начала');hi.reportValidity();return;
  }
  for(const n of form.elements)if(n.name){
    const val=n.type==='checkbox'?n.checked:n.value.trim();if(val)state[n.name]=val;else delete state[n.name];
  }
  if(state.unknown_date){delete state.date_from;delete state.date_to}
  $('filters').close();closeRail();reload();
};
$('resetFilters').onclick=()=>{form.elements.date_to.setCustomValidity('');form.reset();form.requestSubmit()};
$('persons').onclick=()=>{
  $('names').replaceChildren();$('any').checked=!!state.any;
  for(const p of nav.people||[]){
    const label=el('label',p.name,'inline'),check=el('input');check.type='checkbox';check.value=p.id;
    check.checked=!!state.people?.includes(p.id);label.prepend(check);
    const row=el('div','','row');
    row.append(label,button('Уточнить',()=>editPerson(p.id),'face'));$('names').append(row);
  }
  if(!nav.people?.length)$('names').textContent='Именованных персон пока нет';
  $('people').showModal();
};
$('usePeople').onclick=()=>{
  const keys=all('#names input:checked').map(i=>i.value);
  if(keys.length>8){notify('Можно выбрать до восьми человек');return}
  resetSearch();if(keys.length){state.people=keys;state.any=$('any').checked}
  $('people').close();closeRail();reload();
};

// Date arithmetic is in whole calendar days. Never turn a capture date into
// a local-time instant (which would move it by one day in some time zones).
const DAY=86400000;
const day=s=>Math.floor(Date.parse(s+'T00:00:00Z')/DAY);
const iso=d=>new Date(d*DAY).toISOString().slice(0,10);
const clamp=(n,min,max)=>Math.max(min,Math.min(n,max));
const periodBox=$('interval'),track=$('track');
let minDay=0,maxDay=0,leftDay=0,rightDay=0,drag=null,rangeReady=false;
let counterId=0,countsKey='',lastHistogram=[];
function drawHistogram(){
  const c=$('histogram'),w=c.clientWidth,h=c.clientHeight;
  if(!w||!rangeReady)return;
  const scale=window.devicePixelRatio||1;
  c.width=w*scale;c.height=h*scale;
  const ctx=c.getContext('2d');ctx.scale(scale,scale);
  const stack=new Array(Math.max(1,Math.floor(w/3))).fill(0);
  for(const {month,count} of lastHistogram){
    if(!month)continue;
    const pos=(day(month+'-01')-minDay)/Math.max(1,maxDay-minDay);
    stack[clamp(Math.floor(pos*stack.length),0,stack.length-1)]+=count;
  }
  ctx.fillStyle=getComputedStyle(document.documentElement).getPropertyValue('--accent').trim();
  const biggest=Math.sqrt(Math.max(1,...stack)),step=w/stack.length;
  for(let i=0;i<stack.length;i++){
    const height=h*Math.sqrt(stack[i])/biggest;
    const d=minDay+(maxDay-minDay)*(i+.5)/stack.length;
    ctx.globalAlpha=d>=leftDay&&d<=rightDay ? .66 : .18;
    ctx.fillRect(i*step,h-height,Math.max(1,step-1),height);
  }
}
function renderInterval(){
  if(!rangeReady)return;
  const percent=d=>100*(d-minDay)/Math.max(1,maxDay-minDay);
  $('band').style.left=percent(leftDay)+'%';
  $('band').style.width=(percent(rightDay)-percent(leftDay))+'%';
  for(const [id,input,d,min,max] of [['startDay','fromDay',leftDay,minDay,rightDay],['endDay','toDay',rightDay,leftDay,maxDay]]){
    const knob=$(id),field=$(input);
    knob.style.left=percent(d)+'%';
    knob.setAttribute('aria-valuemin',min);
    knob.setAttribute('aria-valuemax',max);
    knob.setAttribute('aria-valuenow',d);
    knob.setAttribute('aria-valuetext',stamp(iso(d)));knob.title=stamp(iso(d));
    field.min=iso(minDay);field.max=iso(maxDay);field.value=iso(d);
  }
  drawHistogram();
}
function syncInterval(){
  $('noDate').checked=!!state.unknown_date;
  $('period').classList.toggle('muted',!!state.unknown_date);
  $('allDates').disabled=!(state.date_from||state.date_to||state.unknown_date);
  if(!rangeReady||drag)return;
  leftDay=state.date_from?clamp(day(state.date_from),minDay,maxDay):minDay;
  rightDay=state.date_to?clamp(day(state.date_to),leftDay,maxDay):maxDay;
  renderInterval();
}
function clearPeriod(){
  delete state.date_from;delete state.date_to;delete state.unknown_date;
}
function useInterval(){
  clearPeriod();
  if(leftDay!==minDay||rightDay!==maxDay){
    state.date_from=iso(leftDay);state.date_to=iso(rightDay);
  }
  reload();
}
$('allDates').onclick=()=>{clearPeriod();reload()};
$('noDate').onchange=e=>{clearPeriod();if(e.target.checked)state.unknown_date=true;reload()};
for(const id of ['fromDay','toDay']){
  $(id).onchange=e=>{
    const d=day(e.target.value);
    if(!Number.isFinite(d)){syncInterval();return}
    if(id==='fromDay')leftDay=clamp(d,minDay,rightDay);
    else rightDay=clamp(d,leftDay,maxDay);
    useInterval();
  };
}
function shiftPeriod(lo,hi,amount){
  const move=clamp(amount,minDay-lo,maxDay-hi);
  leftDay=lo+move;rightDay=hi+move;
}
function dragPeriod(e){
  if(!drag||drag.id!==e.pointerId)return;
  const offset=Math.round((e.clientX-drag.x)*(maxDay-minDay)/drag.width);
  if(drag.which==='range')shiftPeriod(drag.lo,drag.hi,offset);
  else if(drag.which==='startDay')leftDay=clamp(drag.lo+offset,minDay,rightDay);
  else rightDay=clamp(drag.hi+offset,leftDay,maxDay);
  renderInterval();
}
periodBox.onpointerdown=e=>{
  if(!rangeReady||drag||e.button!==0)return;
  const rect=track.getBoundingClientRect(),width=Math.max(1,rect.width);
  const x=e.clientX-rect.left,scale=width/Math.max(1,maxDay-minDay);
  const l=(leftDay-minDay)*scale,r=(rightDay-minDay)*scale;
  let which=Math.abs(x-l)<=Math.abs(x-r)?'startDay':'endDay';
  if(x>l+9&&x<r-9)which='range';
  if(l===r)which=(x<l||rightDay===maxDay)?'startDay':'endDay';
  const jump=which!=='range'&&Math.min(Math.abs(x-l),Math.abs(x-r))>10;
  drag={which,width,x:jump?rect.left+(which==='startDay'?l:r):e.clientX,lo:leftDay,hi:rightDay,id:e.pointerId};
  if(which!=='range')$(which).focus({preventScroll:true});
  periodBox.setPointerCapture(e.pointerId);periodBox.classList.add('dragging');
  dragPeriod(e);e.preventDefault();
};
periodBox.onpointermove=dragPeriod;
periodBox.onpointerup=e=>{
  if(!drag||drag.id!==e.pointerId)return;
  dragPeriod(e);drag=null;periodBox.classList.remove('dragging');useInterval();
};
periodBox.onlostpointercapture=periodBox.onpointercancel=()=>{
  if(drag){drag=null;periodBox.classList.remove('dragging');syncInterval()}
};
periodBox.onkeydown=e=>{
  if(!rangeReady||!['ArrowLeft','ArrowRight','ArrowDown','ArrowUp','Home','End'].includes(e.key))return;
  e.preventDefault();
  const amount=({Home:minDay-maxDay,End:maxDay-minDay,ArrowLeft:-1,ArrowDown:-1})[e.key]??1;
  if(e.shiftKey)shiftPeriod(leftDay,rightDay,amount);
  else if(e.target.id==='startDay')leftDay=clamp(leftDay+amount,minDay,rightDay);
  else rightDay=clamp(rightDay+amount,leftDay,maxDay);
  useInterval();
};
new ResizeObserver(drawHistogram).observe($('histogram'));

function countOptions(){
  const data={};
  for(const k of ['folder','collection_id','date_from','date_to','unknown_date','media_kind','extension','camera','place','has_gps','geo_bounds'])
    if(state[k])data[k]=state[k];
  return data;
}
function countResult(data){
  nav.folders=data.folders;
  nav.media=data.media;
  lastHistogram=data.dates||[];
  $('folderTotal').textContent=fmt(data.folders.reduce((sum,r)=>sum+r[1],0));
  for(const b of all('[data-type]')){
    const count=b.dataset.type?data.media?.[b.dataset.type]||0:Object.values(data.media||{}).reduce((a,b)=>a+b,0);
    b.title=b.textContent+' · '+fmt(count);
  }
  renderFolders();drawHistogram();
}
async function refreshCounts(force=false){
  if(!nav.folders)return;
  const data=countOptions(),key=JSON.stringify(data);
  if(!force&&key===countsKey)return;
  countsKey=key;
  const id=++counterId;
  $('folderTitle').setAttribute('aria-busy','true');
  try{
    const counts=await request('/api/counts',data);
    if(id===counterId)countResult(counts);
  }catch{
    if(id===counterId){countsKey='';notify('Не удалось обновить счётчики папок')}
  }finally{if(id===counterId)$('folderTitle').removeAttribute('aria-busy')}
}

const opened=new Set();
function renderFolders(){
  const needle=$('findFolder').value.toLocaleLowerCase().trim();
  const frag=document.createDocumentFragment(),tree=new Map();
  const folders=nav.folders||[];
  const paths=state.folder?[...folders,[state.folder,0]]:folders;
  for(const [path,count] of paths){
    const parts=path.split('/');let key='';
    parts.forEach((s,i)=>{
      const parent=key;key=parent?parent+'/'+s:s;
      if(!tree.has(key))tree.set(key,{name:s,count:0,parent,depth:i,children:false});
      tree.get(key).count+=count;
      if(parent)tree.get(parent).children=true;
    });
  }
  const visible=new Set(['']);
  for(const key of [...tree.keys()].sort()){
    const item=tree.get(key);
    if(needle?!key.toLowerCase().includes(needle):!visible.has(item.parent))continue;
    const div=el('div','','folder');div.style.paddingLeft=Math.min(item.depth*10,50)+'px';
    const isOpen=opened.has(key);
    if(isOpen)visible.add(key);
    const exp=button(item.children?(isOpen?'⌄':'›'):'',()=>{
      if(isOpen)opened.delete(key);else opened.add(key);
      renderFolders();
    });
    exp.className='expand';exp.disabled=!item.children;exp.title=isOpen?'Свернуть':'Раскрыть';
    const b=button('',()=>setScope('folder',key),'folder');b.title=key;
    b.setAttribute('aria-label',key+' · '+fmt(item.count));
    b.classList.toggle('on',key===state.folder);
    const sum=el('small',fmt(item.count));
    sum.title='Число файлов с подпапками, включая все кадры в стопках';
    b.append(el('span',item.name),sum);
    div.append(exp,b);frag.append(div);
  }
  $('folders').replaceChildren(frag);
}
$('findFolder').oninput=renderFolders;
function renderCollections(){
  $('collections').replaceChildren();
  $('albums').replaceChildren(new Option('Новая подборка',''));
  for(const a of nav.collections||[]){
    const b=button('',()=>setScope('collection_id',a.id),'stack');
    b.append(el('span',a.name),el('small',fmt(a.total)));b.classList.toggle('on',a.id===state.collection_id);
    const line=el('div','','row'),download=button('',()=>exportCollection(a),'download');
    download.disabled=!a.total;download.title='Скачать подборку «'+a.name+'»';
    download.setAttribute('aria-label',download.title);line.append(b,download);
    $('collections').append(line);$('albums').add(new Option(a.name,a.id));
  }
}
function exportCollection(record){
  $('exportName').textContent=record.name+' · '+fmt(record.total);
  for(const [id,kind] of [['zipOriginal','original'],['zipJpeg','jpeg']]){
    $(id).href=scoped('/download/'+encodeURIComponent(record.id)+'/'+kind+'.zip');
    $(id).onclick=()=>{$('exportBox').close();notify('Скачивание ZIP можно отслеживать в загрузках браузера')};
  }
  $('exportBox').showModal();
}
async function navigate(){
  nav=await request('/api/navigation');
  rangeReady=false;
  $('histogram').getContext('2d').clearRect(0,0,$('histogram').width,$('histogram').height);
  if(nav.bounds?.every(Boolean)){
    minDay=day(nav.bounds[0]);maxDay=day(nav.bounds[1]);rangeReady=true;
    for(const field of [form.elements.date_from,form.elements.date_to]){
      field.min=iso(minDay);field.max=iso(maxDay);
    }
  }
  for(const field of [$('fromDay'),$('toDay')])field.disabled=!rangeReady;
  syncInterval();
  for(const [key,items] of [['camera',nav.cameras],['extension',nav.formats]]){
    const field=form.elements[key];field.length=1;
    for(const text of items)field.add(new Option(text,text));
  }
  countsKey='{}';countResult(nav);renderCollections();tags();refreshCounts();
}
function byteSize(size){
  let unit=0;
  while(size>=1000&&unit<5){size/=1000;unit++}
  return size.toLocaleString('ru-RU',{maximumFractionDigits:2})+' '+['Б','КБ','МБ','ГБ','ТБ','ПБ'][unit];
}
$('showStats').onclick=()=>{$('settings').close();$('stats').click()};
{
  const dialog=$('visibility'),list=$('visibilityList'),find=$('visibilityFind'),back=$('visibilityBack');
  const status=$('visibilityStatus'),tabs=[$('visibilityAll'),$('visibilityHidden')];
  const parentOf=path=>path.slice(0,Math.max(0,path.lastIndexOf('/')));
  let folders=[],branches=new Set(),hidden=new Set(),parent='',only=false,dirty=false,saving=false,serial=0;
  function excluded(path){
    for(let p=path;p;p=parentOf(p))if(hidden.has(p))return p;
    return '';
  }
  function render(reset=true){
    const needle=find.value.toLocaleLowerCase().trim(),flat=only||!!needle;
    for(const [index,tab] of tabs.entries()){
      const active=!!index===only;
      tab.classList.toggle('on',active);tab.setAttribute('aria-pressed',String(active));
    }
    tabs[1].textContent='Скрытые · '+fmt(hidden.size);
    back.hidden=flat||!parent;back.textContent='‹  '+parent;
    const fragment=document.createDocumentFragment(),top=reset?0:list.scrollTop;
    for(const [path,count] of folders){
      if(only&&!hidden.has(path))continue;
      if(needle?!path.toLocaleLowerCase().includes(needle):!only&&parentOf(path)!==parent)continue;
      const outer=excluded(parentOf(path)),off=!!outer||hidden.has(path),nested=branches.has(path)&&!only;
      const row=el('div','','row'),label=flat?path:path.slice(path.lastIndexOf('/')+1);
      const open=button('',()=>{parent=path;find.value='';render()},'folder');
      open.title=path;open.className='branch';open.disabled=!nested;
      const name=el('span',label);
      if(outer)name.append(el('small','Скрыта вместе с «'+outer+'»'));
      open.append(name,el('small',fmt(count)),el('b',nested?'›':''));
      const toggle=button('',()=>save(path,!off),off?'slash':'eye');
      toggle.title=outer?'Сначала покажите «'+outer+'»':(off?'Показать ':'Скрыть ')+path;
      toggle.setAttribute('aria-label',toggle.title);toggle.disabled=!!outer||saving;
      row.classList.toggle('excluded',off);row.append(open,toggle);fragment.append(row);
    }
    if(!fragment.childElementCount)fragment.append(el('p',only&&!needle?'Скрытых папок нет':'Папок не найдено'));
    list.replaceChildren(fragment);list.scrollTop=top;
  }
  async function loadFolders(){
    const ticket=++serial;
    status.textContent='Загружаю папки…';list.replaceChildren();
    try{
      const result=await request('/api/folders');
      if(ticket!==serial)return;
      folders=result.folders;branches=new Set(folders.map(([path])=>parentOf(path)));
      hidden=new Set(result.hidden);status.textContent='';render();
    }catch{
      if(ticket===serial)status.replaceChildren(el('span','Список папок недоступен '),button('Повторить',loadFolders));
    }
  }
  async function save(folder,hide){
    if(saving)return;
    dirty=saving=true;status.textContent='Сохраняю…';list.inert=true;
    try{
      hidden=new Set((await request('/api/folders',{folder,hidden:hide})).hidden);
      status.textContent='';
    }catch{
      await loadFolders();
      if(!status.textContent&&hidden.has(folder)!==hide)status.textContent='Не удалось сохранить. Повторите ещё раз.';
    }finally{
      list.inert=false;saving=false;
      if(dialog.open)render(false);else refresh();
    }
  }
  function refresh(){
    if(!dirty||saving)return;
    dirty=false;
    if(excluded(state.folder))delete state.folder;
    counterId++;countsKey='';nav.folders=[];lastHistogram=[];
    $('folderTitle').removeAttribute('aria-busy');
    reload();navigate().catch(()=>notify('Не удалось обновить список папок'));
  }
  tabs.forEach((tab,i)=>tab.onclick=()=>{only=!!i;render()});
  back.onclick=()=>{parent=parentOf(parent);render()};
  find.oninput=()=>render();
  dialog.onclose=()=>{serial++;refresh()};
  $('showVisibility').onclick=()=>{
    if(saving)return;
    $('settings').close();parent=find.value='';only=false;folders=[];hidden.clear();render();
    dialog.showModal();loadFolders();
  };
}
$('stats').onclick=async()=>{
  $('numbers').textContent='Загружаю…';$('processing').showModal();
  try{
    const values=await request('/api/status');$('numbers').replaceChildren();
    const row=(title,value)=>{
      const line=el('p',title);line.append(el('strong',value));$('numbers').append(line);
    };
    $('numbers').append(el('h3',profile.user));
    row('Фото',fmt(values.photos));
    row('Видео',fmt(values.videos));
    row('Файлов',fmt(values.original_files));
    row('Объём оригиналов',byteSize(values.original_bytes));
  }catch{$('numbers').textContent='Нет данных'}
};
const jobNames={disk:'Папки на диске',preview:'Миниатюры',embedding:'Поиск по смыслу',faces:'Лица',caption:'Описания',location:'Места',video:'Анализ видео'};
let reportTimer,reportId=0,changing=false;
function dashboard(data){
  const stages=data.archives.flatMap(a=>a.stages||[]),gpu=data.gpu;
  const state={offline:'Нет связи',waiting_training:'Занят',gpu_unavailable:'Недоступен',working:'В работе',
    ready:'Доступен',paused:'Доступен',disconnected:'Доступен'}[gpu.state]||'Подключение';
  const sum=k=>fmt(stages.reduce((s,j)=>s+Number(j[k]),0));
  const metric=(title,text)=>{const box=el('div');box.append(el('small',title),el('strong',text));return box};
  const load=v=>Number.isInteger(v)&&v>=0&&v<=100?v+' %':'—';
  $('activity').replaceChildren(metric('GPU · '+state,load(gpu.util)),
    metric('CPU сервера с GPU',load(gpu.cpu_util)),
    metric('Видеопамять',gpu.total?fmt(gpu.used)+' / '+fmt(gpu.total)+' МБ':'—'),
    metric('Кэш GPU',gpu.cache_limit?byteSize(gpu.cache_bytes)+' / '+byteSize(gpu.cache_limit):'—'),
    metric('В работе',sum('active')),metric('В очереди',sum('pending')),metric('За минуту',sum('recent')));
  const controls=[];
  function toggle(a,stage,checked){
    const box=el('input');box.type='checkbox';box.checked=checked;box.disabled=changing;
    box.setAttribute('aria-label',a.name+' · '+(jobNames[stage]||'Обработка'));
    box.onchange=()=>readReport({archive:a.name,stage,enabled:box.checked});
    controls.push(box);return box;
  }
  const focus=Array.from($('archives').querySelectorAll('input')).indexOf(document.activeElement);
  const cards=data.archives.map(a=>{
    const panel=el('section','','archiveCard'),title=el('div','','row');
    title.append(el('strong',a.name));panel.append(title);
    if(a.unavailable){panel.append(el('p','Архив недоступен','issues'));return panel}
    title.append(el('span',a.enabled?'Обработка':'Пауза'),toggle(a,'all',a.enabled));
    const sizes=el('div','','row sizes');
    sizes.append(el('span','Фото · '+fmt(a.photos)),el('span','Видео · '+fmt(a.videos)),el('strong',byteSize(a.original_bytes)));
    panel.append(sizes);
    for(const job of a.stages){
      if(['preview','embedding'].includes(job.id)){
        const label=el('div','','row jobHeader');
        label.append(el('b',job.id==='preview'?'Домашний сервер':'GPU'),el('span','Готово / В очереди'));
        panel.append(label);
      }
      const line=el('div','','job'),work=el('div'),names=el('div','','row');
      names.append(el('span',jobNames[job.id]),el('span',fmt(job.done)+' / '+fmt(job.pending)));
      const bar=el('progress');bar.max=Math.max(1,job.done+job.pending+job.errors+Number(job.active));bar.value=job.done;
      work.append(names,bar);
      const note=el('div','','row');
      if(job.active)note.append(el('small',job.enabled&&a.enabled?'В работе':'Завершение','working'));
      if(job.recent)note.append(el('small',fmt(job.recent)+' за минуту'));
      if(job.retrying)note.append(el('small','На повторе · '+fmt(job.retrying),'working'));
      if(job.errors)note.append(el('small','Ошибок · '+fmt(job.errors),'issues'));
      if(note.children.length)work.append(note);
      for(const issue of job.issues||[])work.append(el('small',issue,'row'));
      line.classList.toggle('paused',!a.enabled||!job.enabled);
      line.append(work,toggle(a,job.id,job.enabled));panel.append(line);
    }
    if(a.unreadable)panel.append(el('small','Ошибки чтения при индексации · '+fmt(a.unreadable),'issues'));
    return panel;
  });
  $('archives').replaceChildren(...cards);
  if(focus>=0)controls[focus]?.focus({preventScroll:true});
}
async function readReport(change){
  if(changing||!$('dashboard').open)return;
  const id=++reportId;
  clearTimeout(reportTimer);
  if(change){changing=true;all('#archives input').forEach(node=>node.disabled=true)}
  try{
    const result=await request('/api/admin',change);
    if(id===reportId&&$('dashboard').open){changing=false;dashboard(result)}
  }catch{
    if(id===reportId){
      $('activity').textContent='Не удалось обновить данные. Повторяю запрос…';
      $('archives').replaceChildren();
    }
  }finally{
    if(id===reportId){changing=false;if($('dashboard').open)reportTimer=setTimeout(readReport,6000)}
  }
}
$('admin').onclick=()=>{
  $('settings').close();$('activity').textContent='Проверяю состояние очередей…';
  $('dashboard').showModal();readReport();
};
$('dashboard').onclose=()=>{clearTimeout(reportTimer);$('archives').replaceChildren()};
function tags(){
  const ranked=!!(state.q||state.similar||state.people||state.examples);
  $('title').textContent=state.q?'Результаты поиска':state.similar?'Похожие кадры':state.people||state.examples?'Люди':
    (nav.collections||[]).find(x=>x.id===state.collection_id)?.name||state.folder?.split('/').pop()||'Архив · '+profile.user;
  if(!ranked && state.sort==='relevance')state.sort='newest';
  $('sort').querySelector('[value=relevance]').disabled=!ranked;
  $('sort').value=state.sort;
  $('order').title='Сортировка · '+$('sort').selectedOptions[0].textContent;
  $('order').classList.toggle('on',state.sort==='relevance');
  $('stacks').disabled=ranked;$('stacks').classList.toggle('on',state.stacks&&!ranked);
  $('archive').classList.toggle('on',!ranked&&!state.folder&&!state.collection_id&&!state.geo_bounds);
  $('persons').classList.toggle('on',!!(state.people||state.examples));
  for(const n of all('[data-type]'))n.classList.toggle('on',n.dataset.type===state.media_kind);
  $('tags').replaceChildren();
  renderFaceTags();
  if(state.collection_id){
    const collection=nav.collections?.find(c=>c.id===state.collection_id);
    if(collection?.total)$('tags').append(button('Скачать подборку',()=>exportCollection(collection),'download'));
  }
  for(const [k,v] of Object.entries(state)){
    if(!v||['media_kind','sort','stacks','any','people','examples','rejected'].includes(k))continue;
    const text=({similar:'Похожие кадры',has_gps:'С координатами',unknown_date:'Без даты',
      date_from:'С '+v,date_to:'По '+v,collection_id:'В подборке',
      geo_bounds:'Область карты'})[k]||v;
    $('tags').append(button(text+'  ×',()=>{
      if(k==='geo_bounds'){$('mapFollow').checked=false;$('mapFollow').onchange();return}
      if(['q','similar'].includes(k))resetSearch();else delete state[k];
      reload();
    }));
  }
}
all('[data-type]').forEach(b=>b.onclick=()=>{state.media_kind=b.dataset.type;reload()});
$('sort').onchange=e=>{state.sort=e.target.value;reload()};
$('stacks').onclick=()=>{state.stacks=!state.stacks;reload()};
$('layout').onclick=()=>{mosaic=!mosaic;prefs.setItem('mosaic',mosaic?'1':'0');measure()};
$('zoom').oninput=()=>{prefs.setItem('zoom',$('zoom').value);measure()};
all('[data-mode]').forEach(b=>b.onclick=()=>{
  mode=b.dataset.mode;all('[data-mode]').forEach(n=>n.classList.toggle('on',n===b));
  shell.classList.toggle('collapsed',mode!=='library'||narrow());
  if(mode==='pick'&&rows.length)openViewer(Math.max(0,focus));
});

// A repeating four-row pattern allows scrolling through the full library while
// keeping only visible tiles and a small overscan area in the document.
function measure(){
  const oldFirst=period.length?Math.floor(sc.scrollTop/(4*step))*period.length:0;
  const w=Math.max(1,sc.clientWidth-6),gap=innerWidth<=660?4:6;
  cols=Math.max(1,Math.round(w/Number($('zoom').value)));
  step=Math.max(1,Math.round(w/cols*.82))+gap;period=[];
  grid.style.setProperty('--cols',cols);grid.style.setProperty('--tile',(step-gap)+'px');
  const used=new Set();
  for(let y=0;y<4;y++)for(let x=0;x<cols;x++){
    if(used.has(x+','+y))continue;
    let a=1,b=1;
    if(mosaic&&cols>=3&&((y===0&&x===0)||(y===2&&x===cols-2)))a=b=2;
    else if(mosaic&&cols>=5&&((y===0&&x===cols-2)||(y===2&&x===1)))b=2;
    period.push({x,y,a,b});
    for(let i=0;i<a;i++)for(let j=0;j<b;j++)used.add((x+i)+','+(y+j));
  }
  if(rows.length){
    const target=oldFirst?Math.min(rows.length-1,oldFirst):0;
    const prev=sc.scrollTop;
    const pos=topOf(target);
    paint(true);sc.scrollTop=oldFirst?pos:Math.min(prev,step*3);schedule();
  }
}
function topOf(i){return (Math.floor(i/period.length)*4+period[i%period.length].y)*step}
let hovering=null;
function stopHover(cell){
  if(!hovering||cell&&hovering.cell!==cell)return;
  const {timer,video}=hovering;hovering=null;
  clearTimeout(timer);
  if(video){
    video.onplaying=video.onerror=null;video.pause();video.removeAttribute('src');video.load();video.remove();
  }
}
function hoverPhoto(cell,a){
  stopHover();
  const entry=hovering={cell};
  entry.timer=setTimeout(()=>{
    if(entry!==hovering||!cell.isConnected||!cell.matches(':hover')||document.hidden||document.querySelector('dialog[open]'))return;
    const clip=entry.video=el('video','','tileMotion');
    clip.defaultMuted=clip.muted=clip.loop=clip.playsInline=true;
    clip.onplaying=()=>clip.classList.add('playing');
    clip.onerror=()=>stopHover(cell);
    cell.firstChild.after(clip);
    clip.src=scoped('/media/hover/'+a.live_id+'/'+a.live_version);
    clip.play().catch(()=>{if(entry===hovering)stopHover()});
  },170);
}
document.addEventListener('visibilitychange',()=>stopHover());
window.addEventListener('blur',()=>stopHover());
function makeTile(a,i,old){
  const cell=el('div','','tile');cell.setAttribute('role','button');cell.tabIndex=0;cell.dataset.id=a.id;
  cell.title=a.filename+' · '+stamp(a.captured_at);cell.setAttribute('aria-label',cell.title);
  const src=media(a,'thumb');
  const img=old?.firstChild?.getAttribute('src')===src?old.firstChild:el('img');
  if(!img.hasAttribute('src')){img.alt='';img.src=src;img.decoding='async';img.draggable=false}
  cell.append(img);
  if(a.stack_count>1){
    const badge=button(fmt(a.stack_count),e=>{e.stopPropagation();toggleStack(a,i)},'stack');
    badge.className='badge';badge.title=a.stack_expanded?'Свернуть стопку':'Раскрыть стопку';cell.append(badge);
  }
  if(a.live_id){
    const mark=el('span','LIVE','badge live');
    mark.title='Live Photo';mark.prepend(el('i'));cell.append(mark);
    cell.title+=' · Live Photo';cell.setAttribute('aria-label',cell.title);
    cell.onpointerenter=e=>{if(e.pointerType==='mouse')hoverPhoto(cell,a)};
    cell.onpointerleave=()=>stopHover(cell);
  }else if(a.media_kind==='video'){
    const clip=el('span',clock(a.duration_ms||0),'badge movie');clip.prepend(icon('movie'));cell.append(clip);
  }
  const tick=el('span','','tick');tick.title='Выбрать несколько';cell.append(tick);
  cell.onclick=e=>{
    const multi=e.ctrlKey||e.metaKey||e.target===tick;
    if(narrow()&&!multi&&!e.shiftKey&&mode!=='pick'){openViewer(i);return}
    choose(i,multi,e.shiftKey);
  };
  cell.ondblclick=e=>{if(!e.target.closest('button'))openViewer(i)};
  cell.onkeydown=e=>{if(e.key==='Enter')openViewer(i);if(e.key===' '){e.preventDefault();choose(i,true)}};
  return cell;
}
function paint(force=false){
  if(!period.length||anchorLoading)return;
  const n=period.length,first=Math.max(0,Math.floor(sc.scrollTop/(4*step))-1)*n;
  const last=Math.min(rows.length,(Math.ceil((sc.scrollTop+sc.clientHeight)/(4*step))+1)*n);
  let edge=0;
  for(let i=Math.max(0,rows.length-n);i<rows.length;i++)edge=Math.max(edge,topOf(i)+period[i%n].b*step);
  grid.style.height=edge+'px';
  const reuse=new Map();
  for(const [i,tile] of painted){
    if(i<first||i>=last||force){
      if(force)reuse.set(tile.dataset.id,tile);
      stopHover(tile);tile.remove();painted.delete(i);
    }
  }
  for(let i=first;i<last;i++){
    const a=rows[i];
    if(!painted.has(i)){
      const cell=makeTile(a,i,reuse.get(String(a.id))),{x,y,a:w,b:h}=period[i%n];
      cell.style.gridColumn=(x+1)+' / span '+w;
      cell.style.gridRow=(4*Math.floor(i/n)+y+1)+' / span '+h;
      grid.append(cell);painted.set(i,cell);
    }
    const active=selected.has(a.id);
    painted.get(i).classList.toggle('selected',active);
    painted.get(i).setAttribute('aria-pressed',String(active));
  }
  const at=Math.min(rows.length-1,Math.floor(sc.scrollTop/(4*step))*n);
  $('position').textContent=selected.size>1?'Выбрано '+fmt(selected.size):at>=0?stamp(rows[at].captured_at):'';
  $('sendSelected').disabled=$('trashSelected').disabled=$('add').disabled=$('collect').disabled=!selected.size;
  if(rows.length&&sc.scrollTop+sc.clientHeight+step*4>=edge&&!busy&&(rows.length<total||more))fetchPage();
}
function schedule(){if(!queued){queued=true;requestAnimationFrame(()=>{queued=false;paint()})}}
sc.onscroll=()=>{stopHover();schedule()};
new ResizeObserver(measure).observe(sc);
sc.onwheel=e=>{
  if(e.ctrlKey){e.preventDefault();$('zoom').value=Number($('zoom').value)-Math.sign(e.deltaY)*12;$('zoom').oninput()}
};
function choose(i,multi=false,range=false){
  if(!rows[i])return;
  if(!multi)selected.clear();
  if(range&&focus>=0){
    for(let j=Math.min(i,focus);j<=Math.max(i,focus);j++)selected.set(rows[j].id,rows[j]);
  }else if(multi&&selected.has(rows[i].id))selected.delete(rows[i].id);else selected.set(rows[i].id,rows[i]);
  focus=i;paint();updateInfo();
}
function toggleStack(a,i){
  if(anchorLoading)return;
  if(expanded.has(a.stack_key))expanded.delete(a.stack_key);else expanded.add(a.stack_key);
  reload({key:a.stack_key,index:i,dy:topOf(i)-sc.scrollTop});
}
function recordLatency(p,elapsed){
  if(!profile?.owner)return;
  const timing=p.timing;
  if(!timing)return;
  const ms=v=>Math.round(v).toLocaleString('ru-RU')+' мс';
  const detail=[['Ответ',elapsed],['Сервер',timing.server_ms],['В очереди',timing.queue_ms],
    ['Запрос',timing.encode_ms],['Отбор',timing.prepare_ms],['Поиск',timing.rank_ms],
    ['Сортировка',timing.order_ms],['Карточки',timing.cards_ms],
    ['Вне сервера',Math.max(0,elapsed-timing.server_ms)]]
    .filter(([,v])=>Number.isFinite(v)).map(([k,v])=>k+' · '+ms(v));
  if(timing.cached)detail.push('Повторный запрос');
  const panel=$('pageTimings');
  panel.querySelector('summary').textContent='Время отклика · '+ms(elapsed);
  panel.querySelector('div').replaceChildren(...detail.map(text=>el('span',text)));
  panel.hidden=false;
}
async function fetchPage(anchor=null){
  if(busy)return;
  busy=true;
  const gen=epoch,progress=$('progress');
  progress.textContent='Загружаю…';
  let success=false;
  try{
    const started=performance.now();
    const p=await request('/api/page',{...state,include_phone:true,import_stacks:true,expanded:[...expanded],offset:anchor?anchor.start:rows.length});
    const elapsed=performance.now()-started;
    if(gen!==epoch)return;
    if(p.points)mapPoints(p.points);
    if(anchor)rows.length=anchor.start;
    rows.push(...p.items);total=p.total;more=p.more;
    const files=p.files??total;
    $('count').textContent=fmt(files)+(more?'+ файлов':' '+quantity(files,'файл','файла','файлов'))+
      (total!==files?' · '+fmt(total)+' '+quantity(total,'карточка','карточки','карточек'):'');
    if(!p.offset)recordLatency(p,elapsed);
    progress.textContent='';
    if(!p.items.length){
      if(anchor){reload();return}
      if(more)progress.append(button('Продолжить поиск',()=>fetchPage()));
      else if(!rows.length){
        progress.textContent=state.media_kind==='video'?'Нет видео по выбранным условиям':
          state.media_kind==='photo'?'Нет фотографий по выбранным условиям':'По этим условиям ничего не найдено';
        if(state.folder){
          progress.append(button('Показать всё в этой папке',()=>{
            const folder=state.folder;
            closeMap(false);
            Object.keys(state).filter(k=>!['stacks','sort'].includes(k)).forEach(k=>delete state[k]);
            state.media_kind='';state.folder=folder;resetSearch();reload();
          }));
        }else progress.append(button('Показать весь архив',()=>$('archive').click()));
      }
      return;
    }
    success=true;
    if(anchor){
      const idx=rows.findIndex((a,i)=>i>=anchor.start&&a.stack_key===anchor.key);
      if(idx>=0||rows.length>anchor.index||rows.length>=total){
        const i=idx<0?Math.min(rows.length-1,anchor.index):idx;
        const oldPositions=new Map();
        for(const [j,tile] of painted)oldPositions.set(tile.dataset.id,tile.getBoundingClientRect());
        anchorLoading=false;paint(true);sc.scrollTop=topOf(i)-anchor.dy;choose(i);anchor=null;
        if(!matchMedia('(prefers-reduced-motion:reduce)').matches){
          for(const cell of painted.values()){
            const from=oldPositions.get(cell.dataset.id),to=cell.getBoundingClientRect();
            if(from&&(from.x!==to.x||from.y!==to.y)){
              cell.animate([{transform:'translate('+(from.x-to.x)+'px,'+(from.y-to.y)+'px)'},{transform:'none'}],
                  {duration:185,easing:'ease-out'});
            }else if(!from){
              cell.animate([{opacity:.45,transform:'scale(.93)'},{opacity:1,transform:'none'}],{duration:185,easing:'ease-out'});
            }
          }
        }
      }
    }else if(focus<0)choose(0);
  }catch(err){
    if(gen!==epoch)return;
    if(anchor){
      if(expanded.has(anchor.key))expanded.delete(anchor.key);else expanded.add(anchor.key);
      anchorLoading=false;
      notify('Не удалось изменить стопку. Повторите попытку.');
      return;
    }
    progress.textContent=err.message==='400'?'Проверьте фильтры или готовность данных поиска. ':'Ошибка загрузки. ';
    progress.append(button('Повторить',()=>fetchPage(anchor)));
  }finally{
    if(gen===epoch){
      busy=false;
      if(success&&anchor)fetchPage(anchor);else if(success)schedule();
    }
  }
}
function reload(anchor=null){
  stopHover();
  anchorLoading=!!anchor;
  epoch++;busy=false;focus=-1;selected.clear();total=0;more=false;metaId++;
  if(anchor){
    // Nothing before the first member of this stack changes, even deep in the library.
    const start=rows.findIndex(a=>a.stack_key===anchor.key);
    if(start<0){reload();return}
    anchor.index=start;
    anchor.start=Math.max(0,start-12);
  }else rows=[];
  if(!anchor){expanded.clear();grid.replaceChildren();painted.clear();grid.style.height='0px';sc.scrollTop=0}
  $('metadata').replaceChildren();$('count').textContent='Загружаю…';
  if(!anchor){
    syncInterval();tags();renderFolders();renderCollections();measure();refreshCounts();
  }
  fetchPage(anchor);
}
function toggleDetails(show){
  $('details').hidden=!show;$('info').classList.toggle('on',show);
  if(show){closeRail();updateInfo()}
}
$('info').onclick=()=>toggleDetails($('details').hidden);
$('closeInfo').onclick=()=>toggleDetails(false);
function similar(a){
  $('viewer').close();resetSearch();state.similar=a.id;state.sort='relevance';
  if(narrow())toggleDetails(false);
  reload();
}
async function updateInfo(){
  const a=rows[focus],id=++metaId;if($('details').hidden||!a)return;
  const box=$('metadata');box.textContent='Загружаю…';
  try{
    const item=await request(media(a,'details'));if(id!==metaId)return;
    const img=el('img');img.src=media(a,'thumb');img.alt=a.filename;
    const download=el('a','Скачать оригинал');download.href=media(a,'original');download.download='';
    box.replaceChildren(detailFaces(img,item),el('strong',item.filename));
    for(const text of [stamp(item.captured_at),item.folder,item.camera,item.user_place||item.geo_text,
            item.width+' × '+item.height+' · '+(item.size/1048576).toFixed(1)+' МБ',item.description]){
      if(text)box.append(el('p',text));
    }
    box.append(button('Открыть',()=>openViewer(focus),'full'));
    if(a.id<1e12)box.append(button('Найти похожие',()=>similar(a),'search'));
    box.append(download);
  }catch{if(id===metaId)box.textContent='Сведения недоступны'}
}
let selection=[];
function openBasket(one){
  selection=one?[one]:[...selected.values()];
  if(!selection.length)return;
  $('saveResult').textContent='';$('albums').value='';$('albumName').value='';$('albums').onchange();
  if(selection.length>500){notify('За один раз можно добавить до 500 файлов');return}
  $('basket').showModal();
}
$('albums').onchange=()=>{
  const existing=!!$('albums').value;$('newLabel').hidden=existing;$('albumName').required=!existing;
};
$('add').onclick=$('collect').onclick=()=>openBasket();
$('save').onsubmit=async e=>{
  e.preventDefault();const submit=e.currentTarget.querySelector('.primary');submit.disabled=true;
  try{
    const r=await request('/api/collect',{id:$('albums').value,name:$('albumName').value,items:selection.map(a=>[a.id,a.version])});
    nav.collections=r.collections;renderCollections();$('basket').close();refreshCounts(true);
    if(state.collection_id===r.collection_id)reload();
    notify('Добавлено в подборку · '+r.changed);
  }catch{$('saveResult').textContent='Не удалось сохранить. Проверьте название и состав подборки.'}
  finally{submit.disabled=false}
};
// Never infer a destructive action from the current focus. Keep the IDs and
// versions on the confirmation screen fixed even if the grid refreshes.
const idsFor = items=>items.map(a=>[a.id,a.version]);
const bin=$('trash'), confirmRemoval=$('removeItems');
let binItems=[], binOffset=0, binBusy=false;
function confirmItems(items,permanent=false){
  if(!items.length)return;
  if(items.length>500){notify('Выберите до 500 снимков');return}
  const action=$('removeConfirm');
  $('removeTitle').textContent=permanent?'Удалить с диска сервера?':'Удалить из библиотеки?';
  $('removeCount').textContent=items.length===1?items[0].filename:'Выбрано · '+fmt(items.length);
  $('removeMessage').textContent=permanent?
    'Восстановить оригинал из архива будет невозможно.'+(items[0].live_id?' Удалятся обе части Live Photo.':''):
    'Оригиналы останутся на диске. Снимки можно вернуть из корзины вместе с подборками.';
  action.textContent=permanent?'Удалить навсегда':'В корзину';
  $('removeError').textContent='';
  action.onclick=async()=>{
    action.disabled=true;
    try{
      await request('/api/trash',{items:idsFor(items),op:permanent?'purge':'remove',ticket:items[0].trash_ticket});
      confirmRemoval.close();
      if(viewer.open)viewer.close();
      if(permanent)await listTrash(true);
      else notify('В корзине · '+items.length);
      refreshLibrary();
    }catch{
      $('removeError').textContent='Не удалось подтвердить удаление. Обновите список и проверьте корзину.';
      if(permanent)await listTrash(true);
    }finally{action.disabled=false}
  };
  confirmRemoval.showModal();
}
function refreshLibrary(){
  counterId++;countsKey='';
  reload();
  navigate().catch(()=>notify('Не удалось обновить список подборок'));
}
$('trashSelected').onclick=()=>confirmItems([...selected.values()]);
$('trashCurrent').onclick=()=>{if(rows[focus])confirmItems([rows[focus]])};
async function restoreItems(items){
  if(binBusy||!items.length)return;
  binBusy=true;
  try{
    await request('/api/trash',{op:'restore',items:idsFor(items)});
    binBusy=false;
    await listTrash(true);
    refreshLibrary();
  }catch{
    binBusy=false;
    $('trashStatus').textContent='Не удалось восстановить. Откройте корзину заново.';
  }
}
async function listTrash(reset){
  if(binBusy)return;
  binBusy=true;
  const list=$('trashList'), restore=$('trashRestore'), more=$('trashMore');
  if(reset){binItems=[];binOffset=0;list.replaceChildren()}
  $('trashStatus').textContent='Загружаю…';
  more.hidden=restore.hidden=true;
  try{
    const page=await request('/api/trash',{op:'list',offset:binOffset,limit:100});
    binOffset=page.offset+100;
    for(const a of page.items){
      if(binItems.some(old=>old.id===a.id))continue;
      binItems.push(a);
      const row=el('div','','row'),img=el('img'),label=el('span',a.filename);
      img.loading='lazy';img.src=media(a,'thumb');img.alt='';label.title=a.filename+' · '+stamp(a.captured_at);
      const remove=button('',()=>{if(!binBusy)confirmItems([a],true)},'trash');
      remove.title='Удалить навсегда';remove.setAttribute('aria-label',remove.title+' '+a.filename);
      row.append(img,label);
      if(!a.purge_pending)row.append(button('Вернуть',()=>restoreItems([a])));
      else row.append(el('small','Завершите удаление'));
      row.append(remove);list.append(row);
    }
    $('trashStatus').textContent=binItems.length||page.more?'':'Корзина пуста';
    more.hidden=!page.more;
    const batch=binItems.filter(x=>!x.purge_pending).slice(0,500);
    restore.hidden=batch.length<2;
    restore.textContent='Вернуть · '+fmt(batch.length);
    restore.onclick=()=>restoreItems(batch);
  }catch{
    $('trashStatus').textContent='Не удалось обновить корзину.';
    more.hidden=false;
  }finally{binBusy=false}
}
$('showTrash').onclick=()=>{$('settings').close();bin.showModal();listTrash(true)};
$('trashMore').onclick=()=>listTrash(false);

// Web Share requires a fresh user gesture *after* downloads have finished.
// Only local File objects go to the recipient, never URLs with session data.
const send=$('sendSelected'),sharing=$('sharing'),shareNow=$('shareNow');
send.hidden=!(navigator.share&&navigator.canShare);
send.onclick=async()=>{
  const items=[...selected.values()];
  if(!items.length)return;
  if(items.length>500){notify('Выберите до 500 снимков');return}
  const abort=new AbortController(), files=[], status=$('shareStatus');
  shareNow.disabled=true;
  sharing.onclose=()=>{abort.abort();shareNow.onclick=null;sharing.onclose=null};
  sharing.showModal();
  try{
    for(const a of items){
      status.textContent='Загрузка оригиналов · '+fmt(files.length+1)+' из '+fmt(items.length);
      const resp=await fetch(media(a,'original'),{signal:abort.signal,cache:'no-store',credentials:'same-origin'});
      if(!resp.ok)throw new Error();
      const blob=await resp.blob();
      const type=({jpg:'image/jpeg',jpeg:'image/jpeg',png:'image/png',heic:'image/heic',webp:'image/webp',
        mov:'video/quicktime',mp4:'video/mp4'})[a.filename.split('.').pop().toLowerCase()]||blob.type;
      files.push(new File([blob],a.filename,{type}));
    }
    if(abort.signal.aborted)return;
    if(!navigator.canShare({files})){
      status.textContent='Браузер не поддерживает отправку этих файлов. Скачайте их через подборку.';return;
    }
    status.textContent='Готово к отправке · '+fmt(files.length);
    shareNow.disabled=false;
    shareNow.onclick=async()=>{
      try{await navigator.share({files});sharing.close()}
      catch(e){if(e.name!=='AbortError')status.textContent='Не удалось отправить. Попробуйте выбрать меньше файлов.'}
    };
  }catch{if(!abort.signal.aborted)status.textContent='Не удалось подготовить файлы.'}
};
const viewer=$('viewer'),stage=$('stage'),film=$('film');
function stopPlayback(){
  const image=stage.querySelector('img');
  if(image)boxObserver.unobserve(image);
  const clip=stage.querySelector('video');
  if(clip){
    clip.onerror=null;clip.pause();clip.removeAttribute('src');clip.load();
  }
  stage.replaceChildren();
}
function showMedia(a,moving){
  stopPlayback();
  const live=!!a.live_id,playing=live&&moving,video=a.media_kind==='video';
  $('liveToggle').hidden=!live;
  $('liveToggle').setAttribute('aria-pressed',String(playing));
  const node=el(playing||video?'video':'img');
  stage.append(node);
  viewerFaces(a,node,playing,video);
  if(playing){
    node.poster=media(a,'thumb');
    node.autoplay=true;node.loop=true;node.defaultMuted=true;node.muted=true;node.playsInline=true;
    node.className='motion';
    node.onclick=()=>showMedia(a,false);
    node.onerror=()=>{
      if(!node.isConnected)return;
      showMedia(a,false);notify('Движение недоступно. Открыт снимок.');
    };
    node.src=scoped('/media/live/'+a.live_id+'/'+a.live_version);
    node.play().catch(()=>{
      if(node.isConnected&&node.paused&&!node.error){
        node.onclick=()=>node.play().catch(()=>showMedia(a,false));
        node.controls=true;
      }
    });
    return;
  }
  if(video){
    node.controls=true;node.playsInline=true;node.poster=media(a,'thumb');node.preload='metadata';
    node.onloadedmetadata=()=>{if(a.timestamp_ms&&state.q)node.currentTime=a.timestamp_ms/1000};
  }else{
    node.alt=a.filename;node.onclick=()=>{node.classList.toggle('big');positionBoxes(node)};
  }
  node.onerror=()=>{if(node.isConnected)stage.replaceChildren(el('p',video?
    'Браузер не поддерживает это видео. Скачайте оригинал для просмотра.':'Не удалось открыть снимок.'))};
  node.src=media(a,video?'video':'preview');
}
$('liveToggle').onclick=()=>showMedia(rows[focus],$('liveToggle').getAttribute('aria-pressed')!=='true');
function openViewer(i){
  if(!rows[i])return;
  stopHover();
  closeRail();choose(i);
  if(!viewer.open)viewer.showModal();
  const a=rows[i];
  $('caption').textContent=a.filename+' · '+stamp(a.captured_at);
  $('download').href=media(a,'original');
  $('like').hidden=a.id>=1e12;
  showMedia(a,true);
  film.replaceChildren();
  for(let j=Math.max(0,i-5);j<=Math.min(rows.length-1,i+5);j++){
    const b=button('',()=>openViewer(j)),img=el('img');
    img.src=media(rows[j],'thumb');img.alt=rows[j].filename;b.append(img);b.classList.toggle('on',i===j);film.append(b);
  }
  if(rows.length-i<14&&(total>rows.length||more))fetchPage();
}
viewer.onclose=()=>{
  if(document.fullscreenElement)document.exitFullscreen();
  stopPlayback();film.replaceChildren();
  if(focus>=0){
    const top=topOf(focus);
    if(top<sc.scrollTop||top>sc.scrollTop+sc.clientHeight-step)sc.scrollTop=Math.max(0,top-step);
    schedule();
  }
  if(mode==='pick')document.querySelector('[data-mode=library]').click();
};
$('like').onclick=()=>similar(rows[focus]);$('pick').onclick=()=>openBasket(rows[focus]);
$('full').onclick=()=>{if(document.fullscreenElement)document.exitFullscreen();else document.documentElement.requestFullscreen?.()};
let delta=0,then=0,startX=0,startY=0;
viewer.onwheel=e=>{
  if(stage.querySelector('.big')||e.ctrlKey||e.target.closest('video:not(.motion)'))return;
  e.preventDefault();
  if(Date.now()-then>240||delta*e.deltaY<0)delta=0;
  then=Date.now();delta+=e.deltaY*(e.deltaMode===1?35:1);
  if(Math.abs(delta)>=70){openViewer(focus+Math.sign(delta));delta=0}
};
stage.ontouchstart=e=>{startX=e.touches[0].clientX;startY=e.touches[0].clientY};
stage.ontouchend=e=>{
  const dx=e.changedTouches[0].clientX-startX,dy=e.changedTouches[0].clientY-startY;
  if(!stage.querySelector('.big')&&Math.abs(dx)>60&&Math.abs(dx)>Math.abs(dy)*1.5)openViewer(focus-Math.sign(dx));
};
document.onkeydown=e=>{
  if(!logged||document.querySelector('dialog[open]:not(#viewer)'))return;
  if(viewer.open){
    if(e.key==='ArrowRight'||e.key==='ArrowLeft'){e.preventDefault();openViewer(focus+(e.key==='ArrowLeft'?-1:1))}
  }else if(e.ctrlKey&&e.key.toLowerCase()==='k'){e.preventDefault();$('query').focus();$('query').select()}
  else if(e.key==='Escape'){closeRail();toggleDetails(false)}
};
function unlock(identity){
  profile=identity;
  if(profile.needs_change){editAccount(false);return}
  $('myArchive').textContent='Архив · '+profile.user;
  $('addUser').hidden=!profile.owner;
  $('admin').hidden=!profile.owner;
  $('menu').title='Архив · '+profile.user;
  if(!profile.owner){
    for(const id of ['persons','places','mapToggle'])$(id).hidden=true;
    $('query').placeholder='Имя файла или папки';
  }
  logged=true;$('gate').hidden=true;shell.hidden=false;closeRail();
  measure();reload();navigate().catch(()=>notify('Не удалось загрузить список папок'));
}
document.addEventListener('DOMContentLoaded',()=>location.search==='?signin'?lock():request('/api/me').then(unlock).catch(lock));
window.addEventListener('pageshow',e=>{if(e.persisted)location.reload()});
document.addEventListener('visibilitychange',()=>{
  if(!document.hidden&&logged)request('/api/me').catch(()=>{});
});
