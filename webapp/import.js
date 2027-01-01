'use strict';
// A batch never changes identity. Only File objects selected in the current tab
// are retained. The server is the sole source of truth for resume offsets.
let batch=null;
function diskBusy(){return !!batch?.running}
function openDisk(){
  $('settings').close();closeRail();
  $('destination').textContent='Архив · '+profile.user;
  $('disk').showModal();
}
$('importFolder').onclick=$('importMenu').onclick=openDisk;
$('chooseDisk').onclick=()=>{if(!diskBusy())$('diskInput').click()};
$('diskShow').onclick=()=>{$('disk').close();$('archive').click()};
const diskKinds=/\.(heif|heic|jpe?g|png|gif|webp|dng|avif|tiff?|bmp|mov|mp4|m4v)$/i;
const diskSize=n=>n<1048576?Math.ceil(n/1024)+' КБ':n<1073741824?
  fmt(Math.round(n/1048576))+' МБ':(n/1073741824).toFixed(1)+' ГБ';
$('diskInput').onchange=e=>{
  if(diskBusy())return;
  const entries=[...e.target.files];
  e.target.value='';
  if(!entries.length)return;
  const files=entries.filter(f=>diskKinds.test(f.name)&&!f.webkitRelativePath.split('/').some(s=>s.startsWith('.')));
  batch={scope:profile.session,name:entries[0].webkitRelativePath.split('/')[0],files,index:0,
    skipped:entries.length-files.length,added:0,known:0,failed:[],running:false,done:false,
    bytes:files.reduce((sum,f)=>sum+f.size,0),completed:0,offset:0};
  $('diskList').replaceChildren();$('diskErrors').open=false;
  $('batch').hidden=$('diskControls').hidden=false;
  runBatch(batch);
};
function diskView(b,state,current=''){
  $('diskName').textContent=b.name;
  $('diskState').textContent=state;
  $('diskCurrent').textContent=current;
  $('diskCount').textContent=fmt(b.index)+' из '+fmt(b.files.length);
  $('diskBar').value=b.bytes?Math.min(1,(b.completed+b.offset)/b.bytes):0;
  $('diskReport').replaceChildren(...['Загружено · '+fmt(b.added),'Уже в архиве · '+fmt(b.known),
    b.failed.length?'Ошибок · '+fmt(b.failed.length):'',b.skipped?'Других файлов · '+fmt(b.skipped):'']
    .filter(Boolean).map(line=>el('span',line)));
  $('diskErrors').hidden=!b.failed.length;
  $('diskPause').hidden=!b.running;
  $('diskResume').hidden=b.running||b.done;
  $('diskShow').hidden=b.running;
  $('chooseDisk').hidden=b.running;
  $('reselect').hidden=b.running||b.done;
  $('chooseDisk').textContent=b.done?'Выбрать ещё одну папку':'Выбрать папку на диске';
  $('importFolder').querySelector('span').textContent=b.done?'Загрузить папку':
    (b.running?'Загрузка · ':'Пауза · ')+fmt(b.index)+' / '+fmt(b.files.length);
}
class DiskError extends Error {
  constructor(message,code=0,retry=false){super(message);this.code=code;this.retry=retry}
}
async function diskRequest(b,path,data,binary=false){
  if(!profile||profile.session!==b.scope)throw new DiskError('Сеанс изменился');
  const timeout=AbortSignal.timeout(180000);
  let reply;
  try{
    reply=await fetch('/api/phone/'+path,{method:binary?'PUT':'POST',credentials:'same-origin',cache:'no-store',
      redirect:'error',headers:{'X-FotoArchive':'1','X-FotoArchive-Session':b.scope,
        'Content-Type':binary?'application/octet-stream':'application/json'},
      signal:AbortSignal.any([b.controller.signal,timeout]),body:binary?data:JSON.stringify(data)});
    if(reply.ok)return await reply.json();
  }catch{throw new DiskError('Нет связи с сервером',0,true)}
  const code=reply.status;
  if(code===401){lock();throw new DiskError('Войдите снова',401)}
  const reason=await reply.json().catch(()=>({}));
  const text=({400:'Проверьте имя и формат файла',403:'Нет доступа',409:'Изменилось смещение',
    413:'Слишком большой файл',422:reason.error==='checksum'?'Не совпала контрольная сумма':'Формат файла не распознан',
    429:'Сервер занят',507:'На сервере нет места'})[code]||'Ошибка сервера · '+code;
  throw new DiskError(text,code,[408,409,429,500,502,503,504].includes(code)||reason.error==='checksum');
}
function fileDigest(b,file){
  const signal=b.controller.signal;
  if(signal.aborted)throw new DiskError('Пауза');
  return new Promise((resolve,reject)=>{
    const worker=b.worker;
    const stop=()=>reject(new DiskError('Пауза'));
    function finish(){
      signal.removeEventListener('abort',stop);
      worker.onmessage=worker.onerror=null;
    }
    signal.addEventListener('abort',stop,{once:true});
    worker.onmessage=({data})=>{
      if(data.read){diskView(b,'Проверка · '+diskSize(data.read)+' из '+diskSize(file.size),file.name);return}
      finish();
      if(data.error)reject(new DiskError('Проверьте диск и выберите папку заново'));
      else resolve(data.digest);
    };
    worker.onerror=()=>{finish();reject(new DiskError('Ошибка проверки файла'))};
    worker.postMessage(file);
  });
}
async function sendDiskFile(b,file){
  if(!file.size||file.size>128*1024**3)throw new DiskError('Неподдерживаемый размер',400);
  const directory=file.webkitRelativePath.slice(0,-file.name.length-1);
  if(!directory)throw new DiskError('Не удалось определить папку',400);
  diskView(b,'Проверка · '+diskSize(file.size),file.name);
  b.digest??=await fileDigest(b,file);
  const spec={directory,files:[{role:'main',filename:file.name,size:file.size,sha256:b.digest}]};
  const signal=b.controller.signal;
  let checked=false,attempt=0;
  while(true){
    try{
      if(!checked){
        const {results}=await diskRequest(b,'check',{items:[spec]});
        if(['archive','inbox'].includes(results[0]))return 'known';
        checked=true;
      }
      const info=await diskRequest(b,'begin',spec);
      if(info.complete)return 'known';
      if(!/^[a-f0-9]{64}$/.test(info.upload_id)||!Number.isSafeInteger(info.chunk_size)||
          info.chunk_size<1||info.chunk_size>4*1024**2)throw new DiskError('Неверный ответ сервера');
      b.offset=info.offsets.main;
      if(!Number.isSafeInteger(b.offset)||b.offset<0||b.offset>file.size)throw new DiskError('Ошибка позиции файла');
      while(b.offset<file.size){
        const end=Math.min(b.offset+info.chunk_size,file.size);
        diskView(b,'Передача · '+diskSize(b.offset)+' из '+diskSize(file.size),file.name);
        let chunk;
        try{chunk=await file.slice(b.offset,end).arrayBuffer()}
        catch{throw new DiskError('Проверьте диск и выберите папку заново')}
        if(chunk.byteLength!==end-b.offset)throw new DiskError('Не удалось прочитать файл');
        const result=await diskRequest(b,'chunk/'+info.upload_id+'/main?offset='+b.offset,chunk,true);
        if(result.offset!==end)throw new DiskError('Проверка позиции',409,true);
        b.offset=end;
      }
      diskView(b,'Подтверждение приёма',file.name);
      const result=await diskRequest(b,'finish',{upload_id:info.upload_id});
      if(!result.complete)throw new DiskError('Приём не подтверждён');
      return 'added';
    }catch(err){
      if(signal.aborted||!err.retry||attempt>=3)throw err;
      diskView(b,'Повтор подключения · '+(++attempt)+' из 3',file.name);
      await new Promise(resolve=>setTimeout(resolve,1000*2**(attempt-1)));
      if(signal.aborted)throw err;
    }
  }
}
async function runBatch(b){
  if(!b||b.running||b.done||b.scope!==profile?.session)return;
  b.running=true;b.controller=new AbortController();
  const signal=b.controller.signal;
  let message='Пауза';
  try{
    b.worker=new Worker('/digest.js');
    while(b.index<b.files.length&&!signal.aborted){
      const file=b.files[b.index];
      try{
        const result=await sendDiskFile(b,file);
        b[result]++;
      }catch(err){
        if(signal.aborted)break;
        if(![400,413,422].includes(err.code)){message=err.message;break}
        b.failed.push(file);
        if(b.failed.length<=100)$('diskList').append(el('li',file.webkitRelativePath+' · '+err.message));
        if(b.failed.length===101)$('diskList').append(el('li','Показаны первые 100 ошибок'));
      }
      b.completed+=file.size;b.offset=0;b.digest=null;b.index++;
    }
    if(b.index===b.files.length){
      b.done=true;message=!b.files.length?'В папке нет поддерживаемых фото и видео':
        b.failed.length?'Загрузка завершена с ошибками':'Загрузка завершена';
    }
  }catch{message='Не удалось запустить загрузку'}
  finally{
    b.worker?.terminate();b.worker=null;b.running=false;
    diskView(b,message,b.done?'':b.files[b.index]?.name);
    if(b.done){
      if(!$('disk').open)notify(message);
      b.files=[];b.failed=[];
      if(b.added&&logged){navigate().catch(()=>notify('Обновите список папок'));reload()}
    }
  }
}
$('diskResume').onclick=()=>runBatch(batch);
$('diskPause').onclick=()=>batch?.controller.abort();
window.addEventListener('pagehide',()=>batch?.controller.abort());
