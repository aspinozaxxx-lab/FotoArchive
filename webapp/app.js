'use strict';
const $ = id => document.getElementById(id);
const all = sel => [...document.querySelectorAll(sel)];
const narrow = () => matchMedia('(max-width:900px)').matches;
const fmt = n => Number(n).toLocaleString('ru-RU');
const stamp = date => date ? date.slice(0,10).split('-').reverse().join('.') : 'Дата неизвестна';
const clock = ms => Math.floor(ms/60000)+':'+String(Math.floor(ms/1000)%60).padStart(2,'0');
const media = (a,kind) => '/media/'+kind+'/'+a.id+'/'+a.version;
const icons = {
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
function applyTheme(v){
  document.documentElement.dataset.theme=v;$('theme').value=v;prefs.setItem('theme',v);
}
applyTheme(prefs.getItem('theme')==='orbit'?'orbit':'polar');
$('theme').onchange=e=>applyTheme(e.target.value);
let logged=false,noticeTimer;
function notify(msg){
  $('notice').textContent=msg;$('notice').hidden=false;clearTimeout(noticeTimer);
  noticeTimer=setTimeout(()=>$('notice').hidden=true,3600);
}
function lock(){
  if(logged){logged=false;location.replace('/');return}
  $('gate').hidden=false;$('shell').hidden=true;$('user').focus();
}
async function request(path,data){
  const opts={cache:'no-store',credentials:'same-origin'};
  if(data!==undefined)Object.assign(opts,{method:'POST',headers:{'Content-Type':'application/json','X-FotoArchive':'1'},body:JSON.stringify(data)});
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
    await request('/api/login',{user:$('user').value,password:$('password').value});
    unlock();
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
  for(const k of ['q','people','similar','any'])delete state[k];
  $('query').value='';
}
function setScope(k,v){
  delete state.folder;delete state.collection_id;resetSearch();
  if(k)state[k]=v;
  closeRail();reload();
}
$('archive').onclick=()=>{
  Object.keys(state).filter(k=>!['stacks','sort'].includes(k)).forEach(k=>delete state[k]);
  state.media_kind='';form.reset();$('findFolder').value='';
  setScope();renderFolders();
};
$('search').onsubmit=e=>{e.preventDefault();const query=$('query').value.trim();resetSearch();state.q=query;$('query').value=query;reload()};
$('query').onsearch=()=>{if(!$('query').value&&state.q){resetSearch();reload()}};
$('filter').onclick=()=>{
  for(const n of form.elements)if(n.name){
    if(n.type==='checkbox')n.checked=!!state[n.name];else n.value=state[n.name]||'';
  }
  $('filters').showModal();
};
$('places').onclick=()=>{$('filter').click();$('location').focus()};
form.onsubmit=e=>{
  e.preventDefault();
  for(const n of form.elements)if(n.name){
    const val=n.type==='checkbox'?n.checked:n.value.trim();if(val)state[n.name]=val;else delete state[n.name];
  }
  if(state.unknown_date){delete state.date_from;delete state.date_to}
  $('filters').close();closeRail();reload();
};
$('reset').onclick=()=>{form.reset();form.requestSubmit()};
$('persons').onclick=()=>{
  $('names').replaceChildren();$('any').checked=!!state.any;
  for(const p of nav.people||[]){
    const label=el('label',p.name,'inline'),check=el('input');check.type='checkbox';check.value=p.id;
    check.checked=!!state.people?.includes(p.id);label.prepend(check);$('names').append(label);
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

const opened=new Set();
function renderFolders(){
  const needle=$('findFolder').value.toLocaleLowerCase().trim();
  const frag=document.createDocumentFragment(),tree=new Map();
  for(const [path,count] of nav.folders||[]){
    const parts=path.split('/');let key='';
    parts.forEach((s,i)=>{
      const parent=key;key=parent?parent+'/'+s:s;
      if(!tree.has(key))tree.set(key,{name:s,count:0,parent,depth:i,children:false});
      tree.get(key).count+=count;
      if(parent)tree.get(parent).children=true;
    });
  }
  const visible=new Set(['']);
  for(const [key,item] of tree){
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
    b.classList.toggle('on',key===state.folder);
    b.append(el('span',item.name),el('small',fmt(item.count)));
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
    $('collections').append(b);$('albums').add(new Option(a.name,a.id));
  }
}
async function navigate(){
  nav=await request('/api/navigation');
  for(const [key,items] of [['camera',nav.cameras],['extension',nav.formats]]){
    const field=form.elements[key];field.length=1;
    for(const text of items)field.add(new Option(text,text));
  }
  renderFolders();renderCollections();tags();
}
$('stats').onclick=async()=>{
  $('numbers').textContent='Загружаю…';$('processing').showModal();
  try{
    const values=await request('/api/status');$('numbers').replaceChildren();
    for(const [key,title] of Object.entries({total:'Найдено файлов',metadata:'В каталоге',embeddings:'Поиск',faces:'Проверено на лица',captions:'Описания',errors:'Ошибки'})){
      const line=el('p',title);line.append(el('strong',fmt(values[key]||0)));$('numbers').append(line);
    }
    $('numbers').append(el('p','Последние данные приложения'));
  }catch{$('numbers').textContent='Нет данных'}
};
function tags(){
  const ranked=!!(state.q||state.similar||state.people);
  $('title').textContent=state.q?'Результаты поиска':state.similar?'Похожие кадры':state.people?'Люди':
    (nav.collections||[]).find(x=>x.id===state.collection_id)?.name||state.folder?.split('/').pop()||'Весь архив';
  $('sort').disabled=ranked;$('order').hidden=ranked;
  $('stacks').disabled=ranked;$('stacks').classList.toggle('on',state.stacks&&!ranked);
  $('archive').classList.toggle('on',!ranked&&!state.folder&&!state.collection_id);
  $('persons').classList.toggle('on',!!state.people);
  for(const n of all('[data-type]'))n.classList.toggle('on',n.dataset.type===state.media_kind);
  $('tags').replaceChildren();
  for(const [k,v] of Object.entries(state)){
    if(!v||['media_kind','sort','stacks','any'].includes(k))continue;
    const text=({similar:'Похожие кадры',has_gps:'С координатами',unknown_date:'Без даты',
      date_from:'С '+v,date_to:'По '+v,collection_id:'В подборке',
      people:(nav.people||[]).filter(p=>state.people?.includes(p.id)).map(p=>p.name).join(', ')||'Люди'})[k]||v;
    $('tags').append(button(text+'  ×',()=>{
      if(['q','similar','people'].includes(k))resetSearch();else delete state[k];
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
  if(a.media_kind==='video'){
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
      tile.remove();painted.delete(i);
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
  $('add').disabled=$('collect').disabled=!selected.size;
  if(rows.length&&sc.scrollTop+sc.clientHeight+step*4>=edge&&!busy&&(rows.length<total||more))fetchPage();
}
function schedule(){if(!queued){queued=true;requestAnimationFrame(()=>{queued=false;paint()})}}
sc.onscroll=schedule;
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
async function fetchPage(anchor=null){
  if(busy)return;
  busy=true;
  const gen=epoch,progress=$('progress');
  progress.textContent='Загружаю…';
  let success=false;
  try{
    const p=await request('/api/page',{...state,expanded:[...expanded],offset:anchor?anchor.start:rows.length});
    if(gen!==epoch)return;
    if(anchor)rows.length=anchor.start;
    rows.push(...p.items);total=p.total;more=p.more;
    $('count').textContent=fmt(total)+(more?'+':'')+(state.stacks&&!state.q&&!state.similar&&!state.people?' карточек':' файлов');
    progress.textContent='';
    if(!p.items.length){
      if(anchor){reload();return}
      if(more)progress.append(button('Продолжить поиск',()=>fetchPage()));
      else if(!rows.length)progress.textContent='По этим условиям ничего не найдено';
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
  tags();renderFolders();renderCollections();if(!anchor)measure();fetchPage(anchor);
}
function toggleDetails(show){
  $('details').hidden=!show;$('info').classList.toggle('on',show);
  if(show){closeRail();updateInfo()}
}
$('info').onclick=()=>toggleDetails($('details').hidden);
$('closeInfo').onclick=()=>toggleDetails(false);
function similar(a){
  $('viewer').close();resetSearch();state.similar=a.id;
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
    box.replaceChildren(img,el('strong',item.filename));
    for(const text of [stamp(item.captured_at),item.folder,item.camera,item.user_place||item.geo_text,
            item.width+' × '+item.height+' · '+(item.size/1048576).toFixed(1)+' МБ',item.description]){
      if(text)box.append(el('p',text));
    }
    box.append(button('Открыть',()=>openViewer(focus),'full'),button('Найти похожие',()=>similar(a),'search'),download);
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
    nav.collections=r.collections;renderCollections();$('basket').close();
    notify('Добавлено в подборку · '+r.changed);
  }catch{$('saveResult').textContent='Не удалось сохранить. Проверьте название и состав подборки.'}
  finally{submit.disabled=false}
};
const viewer=$('viewer'),stage=$('stage'),film=$('film');
function openViewer(i){
  if(!rows[i])return;
  closeRail();choose(i);
  if(!viewer.open)viewer.showModal();
  const a=rows[i];
  $('caption').textContent=a.filename+' · '+stamp(a.captured_at);
  $('download').href=media(a,'original');
  const video=a.media_kind==='video',node=el(video?'video':'img');
  stage.replaceChildren(node);
  if(video){
    node.controls=true;node.playsInline=true;node.poster=media(a,'thumb');node.preload='metadata';
    node.onloadedmetadata=()=>{if(a.timestamp_ms&&state.q)node.currentTime=a.timestamp_ms/1000};
  }else{
    node.alt=a.filename;node.onclick=()=>node.classList.toggle('big');
  }
  node.onerror=()=>{if(node.isConnected)stage.replaceChildren(el('p',video?
    'Браузер не поддерживает это видео. Скачайте оригинал для просмотра.':'Не удалось открыть снимок.'))};
  node.src=media(a,video?'video':'preview');
  film.replaceChildren();
  for(let j=Math.max(0,i-5);j<=Math.min(rows.length-1,i+5);j++){
    const b=button('',()=>openViewer(j)),img=el('img');
    img.src=media(rows[j],'thumb');img.alt=rows[j].filename;b.append(img);b.classList.toggle('on',i===j);film.append(b);
  }
  if(rows.length-i<14&&(total>rows.length||more))fetchPage();
}
viewer.onclose=()=>{
  if(document.fullscreenElement)document.exitFullscreen();
  stage.replaceChildren();film.replaceChildren();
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
  if(stage.querySelector('.big')||e.ctrlKey||e.target.closest('video'))return;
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
function unlock(){
  logged=true;$('gate').hidden=true;shell.hidden=false;closeRail();
  measure();reload();navigate().catch(()=>notify('Не удалось загрузить список папок'));
}
request('/api/me').then(unlock).catch(lock);
