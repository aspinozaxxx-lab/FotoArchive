'use strict';
// Boxes are normalized to the actual, EXIF-oriented photo, including when zoomed.
let boxesVisible=prefs.getItem('faceBoxes')!=='0',review=null,picking=null;
function positionBoxes(img){
  if(!img.isConnected||!img.naturalWidth)return;
  const layer=img.nextElementSibling;
  if(!layer?.classList.contains('faceLayer'))return;
  const scale=Math.min(img.clientWidth/img.naturalWidth,img.clientHeight/img.naturalHeight);
  const w=img.naturalWidth*scale,h=img.naturalHeight*scale;
  Object.assign(layer.style,{width:w+'px',height:h+'px',left:(img.offsetLeft+(img.clientWidth-w)/2)+'px',
    top:(img.offsetTop+(img.clientHeight-h)/2)+'px'});
}
const boxObserver=new ResizeObserver(entries=>entries.forEach(entry=>{
  if(entry.target.isConnected)positionBoxes(entry.target);else boxObserver.unobserve(entry.target);
}));
function addBoxes(img,faces,interactive=true){
  if(!faces?.length)return;
  const layer=el('div','','faceLayer'+(interactive?'':' context'));
  img.after(layer);
  for(const face of faces){
    const [x,y,r,b]=face.box;
    const hit=interactive?button('',e=>{e.stopPropagation();chooseFace(face.id)}):el('span');
    hit.className='faceHit';
    Object.assign(hit.style,{left:100*x+'%',top:100*y+'%',width:100*(r-x)+'%',height:100*(b-y)+'%',
      zIndex:String(Math.round(1000*(1-(r-x)*(b-y))))});
    if(interactive){
      hit.title='Искать по этому лицу';hit.setAttribute('aria-label',hit.title);
    }
    layer.append(hit);
  }
  img.addEventListener('load',()=>positionBoxes(img),{once:true});
  boxObserver.observe(img);positionBoxes(img);
}
function setBoxes(visible){
  boxesVisible=visible;
  prefs.setItem('faceBoxes',visible?'1':'0');
  document.body.classList.toggle('noBoxes',!visible);
  for(const b of all('#faceToggle,.detailToggle')){
    b.setAttribute('aria-pressed',String(visible));b.classList.toggle('on',visible);
    b.title=visible?'Скрыть рамки лиц. Нажатия останутся доступны':'Показать рамки лиц';
    b.setAttribute('aria-label',b.title);
  }
}
function viewerFaces(a,node,playing,video){
  const toggle=$('faceToggle');
  toggle.hidden=video;
  if(video)return;
  if(playing){
    toggle.title='Показать лица на неподвижном снимке';
    toggle.setAttribute('aria-label',toggle.title);toggle.classList.remove('on');
    toggle.setAttribute('aria-pressed','false');
    toggle.onclick=()=>{setBoxes(true);showMedia(a,false)};
    return;
  }
  toggle.onclick=()=>setBoxes(!boxesVisible);
  setBoxes(boxesVisible);
  request(media(a,'details')).then(data=>{
    if(!node.isConnected)return;
    addBoxes(node,data.faces);
    if(!data.faces?.length)toggle.title='На снимке нет распознанных лиц';
  }).catch(()=>{if(node.isConnected)toggle.title='Не удалось загрузить лица'});
}
function detailFaces(img,a){
  const wrap=el('div','','detailPhoto'),area=el('div','','imageArea');
  area.append(img);wrap.append(area);
  if(a.faces?.length){
    const b=button('Рамки лиц · '+a.faces.length,()=>setBoxes(!boxesVisible),'face');
    b.className='detailToggle';b.classList.toggle('on',boxesVisible);
    b.setAttribute('aria-pressed',String(boxesVisible));wrap.append(b);
    addBoxes(img,a.faces);
  }
  return wrap;
}
setBoxes(boxesVisible);
function portrait(id){
  const img=el('img');img.alt='Пример лица';img.loading='lazy';
  img.src=scoped('/portrait/'+encodeURIComponent(id));
  img.onerror=()=>{img.alt='Нет фото';img.classList.add('missing')};
  return img;
}
function runFaceFilter(examples,rejected=[]){
  resetSearch();
  if(examples.length){state.examples=examples;state.rejected=rejected}
  reload();
}
function exitForFace(){
  if(viewer.open)viewer.close();
  if(narrow())toggleDetails(false);
  closeRail();
}
function chooseFace(id){
  if(picking){
    const saved=picking;picking=null;exitForFace();
    restoreScope(saved.scope);reload();
    openReview(saved.draft,id);return;
  }
  if(!state.examples&&!state.people){
    exitForFace();runFaceFilter([id]);return;
  }
  const options=$('choiceList');
  options.replaceChildren(portrait(id));
  const choose=fn=>()=>{$('faceChoice').close();exitForFace();fn()};
  if(state.examples){
    const b=button(state.examples.includes(id)?'Уже в примерах':'Добавить к примерам этого человека',
      choose(()=>runFaceFilter([...state.examples,id],state.rejected.filter(k=>k!==id))),'plus');
    b.disabled=state.examples.includes(id)||state.examples.length>=128;options.append(b);
  }
  for(const key of state.people||[]){
    const person=nav.people.find(p=>p.id===key);
    if(person)options.append(button('Уточнить · '+person.name,choose(()=>editPerson(key,id)),'plus'));
  }
  options.append(button('Начать новый поиск по этому лицу',choose(()=>runFaceFilter([id])),'search'));
  $('faceChoice').showModal();
}
function renderFaceTags(){
  const tags=$('tags');
  if(picking){
    const b=button('Выберите лицо · Вернуться к уточнению',()=>{
      const saved=picking;picking=null;restoreScope(saved.scope);reload();openReview(saved.draft);
    },'face');
    tags.append(b);return;
  }
  if(state.examples){
    const edit=button('Уточнить фильтр · '+state.examples.length,()=>openReview({examples:state.examples,rejected:state.rejected}));
    edit.prepend(portrait(state.examples[0]));
    tags.append(edit,button('Сбросить поиск по лицу',()=>runFaceFilter([]),'x'));
  }
  for(const id of state.people||[]){
    const name=nav.people?.find(p=>p.id===id)?.name||'Человек';
    const remove=button('',()=>{
      state.people=state.people.filter(key=>key!==id);
      if(!state.people.length)resetSearch();
      reload();
    },'x');
    remove.title='Снять фильтр · '+name;remove.setAttribute('aria-label',remove.title);
    tags.append(button(name+' · Уточнить',()=>editPerson(id),'face'),remove);
  }
}
function restoreScope(scope){
  for(const key of Object.keys(state))delete state[key];
  Object.assign(state,scope);
  $('query').value=state.q||'';$('sort').value=state.sort;
  if(state.geo_bounds&&panel.hidden)delete state.geo_bounds;
}
async function editPerson(id,extra){
  try{
    const data=await request('/api/person',{id});
    $('people').close();
    openReview({...data,previous:data},extra);
  }catch{notify('Не удалось открыть примеры. Обновите список людей.')}
}
function openReview(data,extra){
  const d=review={...data,examples:new Set(data.examples),rejected:new Set(data.rejected),
    decisions:new Map(),seen:new Set(),history:[],items:[],loading:false,serial:0};
  if(extra){d.examples.add(extra);d.rejected.delete(extra)}
  $('reviewTitle').textContent=d.id?'Уточнить · '+d.name:'Уточнить фильтр человека';
  $('personName').value=d.name||'';$('reviewError').textContent='';
  $('savePerson').textContent=d.id?'Сохранить изменения':'Сохранить человека';
  $('reviewStatus').textContent='';
  $('review').showModal();$('review').scrollTop=0;renderReview();suggest();
}
$('review').onclose=()=>{review=null};
function changeReview(change){
  const d=review;
  d.history.push({examples:new Set(d.examples),rejected:new Set(d.rejected),decisions:new Map(d.decisions)});
  if(d.history.length>50)d.history.shift();
  change(d);renderReview();
}
function decide(key,choice){
  changeReview(d=>{
    d.examples.delete(key);d.rejected.delete(key);
    if(choice==='yes')d.examples.add(key);
    if(choice==='no')d.rejected.add(key);
    d.decisions.set(key,choice);
  });
}
function renderReview(){
  const d=review,n=d.examples.size;
  $('exampleCount').textContent='Примеры · '+n;
  $('examples').replaceChildren();
  for(const key of d.examples){
    const b=button('',()=>decide(key,'skip'));b.title='Убрать пример';b.setAttribute('aria-label',b.title);
    b.append(portrait(key),el('span','×'));$('examples').append(b);
  }
  const add=button('Из каталога',()=>{
    const scope={...state};
    picking={draft:{id:d.id,name:$('personName').value,examples:[...d.examples],rejected:[...d.rejected],previous:d.previous},scope};
    $('review').close();resetSearch();closeRail();reload();
  },'plus');
  add.disabled=n>=128;$('examples').append(add);
  $('undoFace').disabled=!d.history.length;
  $('moreFaces').disabled=!n||d.loading||n>128;
  $('restoreFaces').textContent='Снять исключения · '+d.rejected.size;
  $('restoreFaces').hidden=!d.rejected.size;
  $('applyFace').textContent=n?'Применить фильтр':'Сбросить фильтр';
  $('applyFace').disabled=n>128||!!d.saving;
  $('savePerson').disabled=!n||n>128||!!d.saving;
  $('suggestions').replaceChildren();
  for(const f of d.items){
    const card=el('article'),key=f.id,label=el('span',f.inside_filter?'Слабое совпадение':'За границей поиска');
    const pic=button('',()=>showContext(f));pic.title='Показать кадр';pic.append(portrait(key));
    const actions=el('div','','choices');
    for(const [choice,title] of [['yes','Тот же'],['no','Другой'],['skip','Пропустить']]){
      const b=button(title,()=>decide(key,choice));b.dataset.decision=choice;
      b.setAttribute('aria-pressed',String(d.decisions.get(key)===choice));
      b.disabled=choice==='yes'&&n>=128;actions.append(b);
    }
    card.dataset.choice=d.decisions.get(key)||'';
    card.append(pic,label,actions);$('suggestions').append(card);
  }
}
async function showContext(f){
  const a={id:f.asset_id,version:f.file_version};
  const box=$('contextPhoto'),img=el('img');
  img.alt='Кадр с выбранным лицом';box.replaceChildren(img);
  $('facePhoto').showModal();
  img.src=f.timestamp_ms!=null?scoped('/face-frame/'+encodeURIComponent(f.id)):media(a,'preview');
  img.onerror=()=>{if(img.isConnected)box.textContent='Кадр недоступен'};
  addBoxes(img,[f],false);
}
$('facePhoto').onclose=()=>$('contextPhoto').replaceChildren();
$('undoFace').onclick=()=>{Object.assign(review,review.history.pop());renderReview()};
$('restoreFaces').onclick=()=>changeReview(d=>{
  for(const key of d.rejected)d.decisions.delete(key);
  d.rejected.clear();
});
async function suggest(){
  const d=review;
  if(!d.examples.size||d.loading)return;
  const serial=++d.serial;
  d.loading=true;
  $('reviewStatus').textContent='Подбираю похожие лица…';
  $('moreFaces').disabled=true;
  try{
    const res=await request('/api/suggestions',{...countOptions(),person:d.id||'',examples:[...d.examples],
      excluded:[...new Set([...d.rejected,...d.seen,...d.decisions.keys()])].slice(-1536)});
    if(review!==d||serial!==d.serial)return;
    d.items=res.items.filter(f=>!d.examples.has(f.id)&&!d.rejected.has(f.id));
    for(const f of d.items)d.seen.add(f.id);
    $('reviewStatus').textContent=d.items.length?'Это тот же человек? Нажмите на портрет, чтобы увидеть кадр.':'В выбранной области новых примеров нет. Можно добавить другой ракурс из каталога.';
  }catch{if(review===d)$('reviewStatus').textContent='Не удалось подобрать лица. Попробуйте ещё раз.'}
  finally{if(review===d){d.loading=false;renderReview()}}
}
$('moreFaces').onclick=suggest;
$('applyFace').onclick=()=>{
  const d=review;
  $('review').close();closeRail();
  runFaceFilter([...d.examples],[...d.rejected]);
  if(d.id)notify('Применён временный фильтр. Сохранённые примеры не изменены.');
};
$('savePerson').onclick=async()=>{
  const d=review,name=$('personName').value.trim();
  if(!name){$('reviewError').textContent='Введите имя человека';$('personName').focus();return}
  d.saving=true;$('reviewError').textContent='';
  for(const b of $('review').querySelectorAll('button,input'))b.disabled=true;
  try{
    const saved=await request('/api/save-person',{id:d.id||'',name,examples:[...d.examples],
      rejected:[...d.rejected],previous:d.previous});
    nav.people=nav.people.filter(p=>p.id!==saved.id).concat([{id:saved.id,name:saved.name}]);
    if(review!==d)return;
    $('review').close();closeRail();
    if(!state.people?.includes(saved.id)){resetSearch();state.people=[saved.id]}
    reload();notify('Примеры сохранены в каталоге');
  }catch(err){
    $('reviewError').textContent=err.message==='409'?'Человек уже изменён. Откройте уточнение заново.':'Не удалось сохранить. Проверьте примеры и повторите попытку.';
  }finally{
    for(const b of $('review').querySelectorAll('button,input'))b.disabled=false;
    d.saving=false;if(review===d)renderReview();
  }
};
