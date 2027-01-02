'use strict';
// All vector tiles, glyphs and sprites come from the same local cache as Windows.
const panel=$('mapArea'),follow=$('mapFollow'),hint=$('mapHint');
let atlas=null,atlasReady=false,opening=null,mapTimer,visibleBounds='',markers=[];
function script(src){
  return new Promise((resolve,reject)=>{
    const tag=el('script');tag.src=src;tag.onload=resolve;tag.onerror=reject;document.head.append(tag);
  });
}
async function buildMap(){
  const css=el('link');css.rel='stylesheet';css.href='/map/maplibre-gl.css';
  document.head.append(css);
  await Promise.all([script('/map/maplibre-gl.js'),script('/map/basemaps.js')]);
  const path=location.origin+'/map/';
  atlas=new maplibregl.Map({container:'mapCanvas',center:[37.7,55.65],zoom:7,maxZoom:19,
    style:{version:8,glyphs:path+'fonts/{fontstack}/{range}.pbf',sprite:path+'sprites/v4/dark',
      sources:{world:{type:'vector',tiles:[path+'tiles/{z}/{x}/{y}.mvt'],minzoom:0,maxzoom:15,
        attribution:'© OpenStreetMap contributors · Protomaps · ESA WorldCover'}},
      layers:basemaps.layers('world',basemaps.namedFlavor('dark'),{lang:'ru'})},
    attributionControl:{compact:true},renderWorldCopies:false,fadeDuration:100});
  atlas.addControl(new maplibregl.NavigationControl({showCompass:false}),'top-right');
  atlas.dragRotate.disable();atlas.touchZoomRotate.disableRotation();atlas.touchPitch.disable();
  atlas.on('load',()=>{
    atlas.addSource('photos',{type:'geojson',data:{type:'FeatureCollection',features:[]}});
    atlas.addLayer({id:'clusters',type:'circle',source:'photos',paint:{
      'circle-radius':['case',['>', ['get','count'],1],15,7],
      'circle-color':['case',['>', ['get','manual_count'],0],'#6963ce','#057d74'],
      'circle-stroke-width':1.5,'circle-stroke-color':'#bdfff9'}});
    atlas.addLayer({id:'totals',type:'symbol',source:'photos',filter:['>', ['get','count'],1],
      layout:{'text-field':['get','label'],'text-font':['Noto Sans Medium'],'text-size':12,
        'text-allow-overlap':true},paint:{'text-color':'#fff'}});
    atlasReady=true;mapPoints(markers);scheduleMap();
  });
  atlas.on('click','clusters',e=>{
    atlas.easeTo({center:e.features[0].geometry.coordinates,zoom:Math.min(19,atlas.getZoom()+2),duration:250});
  });
  atlas.on('mouseenter','clusters',()=>atlas.getCanvas().style.cursor='pointer');
  atlas.on('mouseleave','clusters',()=>atlas.getCanvas().style.cursor='');
  atlas.on('movestart',()=>clearTimeout(mapTimer));
  atlas.on('moveend',scheduleMap);
  atlas.on('error',()=>{hint.textContent='Часть карты недоступна'});
  new ResizeObserver(()=>{if(!panel.hidden)atlas.resize()}).observe($('mapCanvas'));
}
function mapPoints(points){
  markers=points;
  if(!atlasReady||panel.hidden)return;
  atlas.getSource('photos').setData({type:'FeatureCollection',features:points.map(p=>({
    type:'Feature',geometry:{type:'Point',coordinates:[p.longitude,p.latitude]},
    properties:{count:p.count,manual_count:p.manual_count||0,label:p.count>=1000?(p.count/1000).toFixed(1)+'к':String(p.count)}
  }))});
  hint.textContent=points.length?'На карте · '+fmt(points.reduce((sum,p)=>sum+p.count,0)):'Здесь нет снимков или видео';
}
function scheduleMap(){
  clearTimeout(mapTimer);
  if(panel.hidden||!atlas)return;
  mapTimer=setTimeout(()=>{
    if(panel.hidden||!follow.checked||atlas.isMoving())return;
    const b=atlas.getBounds(),box=[Math.max(-180,b.getWest()),Math.max(-90,b.getSouth()),
      Math.min(180,b.getEast()),Math.min(90,b.getNorth())];
    if(box[2]<=box[0]||box[3]<=box[1])return;
    visibleBounds=box.map(v=>v.toFixed(7)).join(',');
    if(state.geo_bounds!==visibleBounds){
      state.geo_bounds=visibleBounds;hint.textContent='Ищу…';reload();
    }
  },170);
}
function resizeMap(h){
  const max=Math.max(130,$('workspace').clientHeight-180);
  const height=Math.round(clamp(h,130,max));
  panel.style.height=height+'px';$('mapHandle').setAttribute('aria-valuenow',height);
}
async function openMap(){
  closeRail();stopHover();panel.hidden=false;follow.checked=true;
  $('places').classList.add('on');$('mapToggle').classList.add('on');
  $('mapToggle').setAttribute('aria-pressed','true');
  resizeMap(Number(prefs.getItem('mapHeight'))||Math.round(innerHeight*.39));
  hint.textContent='Загружаю карту…';
  try{
    if(!opening)opening=buildMap();
    await opening;
    if(panel.hidden)return;
    atlas.resize();scheduleMap();
  }catch{
    opening=null;hint.textContent='Карта недоступна';
    notify('Не удалось открыть карту. Проверьте поддержку WebGL в браузере.');
  }
}
function closeMap(refresh=true){
  clearTimeout(mapTimer);panel.hidden=true;markers=[];
  if(atlasReady)atlas.getSource('photos').setData({type:'FeatureCollection',features:[]});
  $('places').classList.remove('on');$('mapToggle').classList.remove('on');
  $('mapToggle').setAttribute('aria-pressed','false');
  if(state.geo_bounds){delete state.geo_bounds;if(refresh)reload()}
}
$('places').onclick=()=>{if(panel.hidden)openMap();else{closeRail();follow.checked=true;scheduleMap()}};
$('mapToggle').onclick=()=>panel.hidden?openMap():closeMap();
$('mapClose').onclick=()=>closeMap();
$('mapHome').onclick=()=>atlas?.jumpTo({center:[37.7,55.65],zoom:7});
$('mapWorld').onclick=()=>atlas?.fitBounds([[-179,-76],[179,80]],{padding:10,duration:250});
$('mapPlace').onclick=()=>{$('filter').click();$('location').focus()};
follow.onchange=()=>{
  if(follow.checked)scheduleMap();
  else{clearTimeout(mapTimer);delete state.geo_bounds;mapPoints([]);hint.textContent='Фильтр по карте выключен';reload()}
};
const handle=$('mapHandle');
handle.onpointerdown=e=>{handle.setPointerCapture(e.pointerId);e.preventDefault()};
handle.onpointermove=e=>{if(handle.hasPointerCapture(e.pointerId))resizeMap(e.clientY-panel.getBoundingClientRect().top+4)};
handle.onlostpointercapture=()=>prefs.setItem('mapHeight',panel.clientHeight);
handle.onkeydown=e=>{
  if(e.key==='ArrowDown'||e.key==='ArrowUp'){
    e.preventDefault();resizeMap(panel.clientHeight+(e.key==='ArrowDown'?20:-20));prefs.setItem('mapHeight',panel.clientHeight);
  }
};
window.addEventListener('resize',()=>{if(!panel.hidden)resizeMap(Number(prefs.getItem('mapHeight'))||innerHeight*.39)});
