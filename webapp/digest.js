'use strict';
// One bounded slice per worker. Small files can also use native Web Crypto.
importScripts('/sha256.js');
self.onmessage=async({data:file})=>{
  try{
    if(file.size<=8*1024*1024&&self.crypto?.subtle){
      const digest=await crypto.subtle.digest('SHA-256',await file.arrayBuffer());
      self.postMessage({digest:Array.from(new Uint8Array(digest),n=>n.toString(16).padStart(2,'0')).join('')});
      return;
    }
    const hash=self.sha256.create(),size=4*1024*1024;
    for(let start=0;start<file.size;start+=size){
      const bytes=await file.slice(start,start+size).arrayBuffer();
      if(bytes.byteLength!==Math.min(size,file.size-start))throw new Error('read');
      hash.update(bytes);
      if(file.size>size)self.postMessage({read:start+bytes.byteLength});
    }
    self.postMessage({digest:hash.hex()});
  }catch{self.postMessage({error:true})}
};
