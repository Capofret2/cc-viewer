// 旧大缓存只读迁移：解析、分片重组和白名单提取都在Worker，不占用页面的触摸/绘制线程。
import { diagnosticDB, diagnosticPut, cleanDiagnostic } from './diagnostic-store.js';
self.onmessage = async ({ data: { key, raw } }) => {
  try {
    if (!raw) { self.postMessage({ done: true }); return; }
    const db = await diagnosticDB();
    const digest = self.crypto?.subtle ? [...new Uint8Array(await crypto.subtle.digest('SHA-256', new TextEncoder().encode(raw)))].map(x => x.toString(16).padStart(2,'0')).join('') : null;
    const read = db.transaction('imports').objectStore('imports').get(key);
    const previous = await new Promise((resolve,reject) => { read.onsuccess=()=>resolve(read.result); read.onerror=()=>reject(read.error); });
    if (digest && previous === digest) { self.postMessage({ done: true }); return; }
    const snapshot = JSON.parse(raw), groups = new Map();
    let ok = true, incomplete = 0, recovered = 0;
    for (const q of snapshot.q || []) {
      if (!q || typeof q.b !== 'string' || !q.u) continue;
      if (!q.diag) { ok = await diagnosticPut(q) && ok; continue; }
      const groupKey = JSON.stringify([q.u,q.eid]);
      if (!groups.has(groupKey)) groups.set(groupKey,new Map());
      groups.get(groupKey).set(q.i,q);
    }
    for (const parts of groups.values()) {
      const first = parts.get(0);
      if (!first || parts.size !== first.n) { incomplete++; continue; }
      const slices = [];
      for (let i=0;i<first.n;i++) { const q=parts.get(i); if (!q || q.n!==first.n) break; slices.push(q.data); }
      if (slices.length!==first.n) { incomplete++; continue; }
      let event;
      try { event = JSON.parse(slices.join('')); } catch { incomplete++; continue; }
      const clean = cleanDiagnostic(event);
      clean.legacySource = first.eid;
      const text = JSON.stringify(clean), eid = first.eid + '-metadata-v1', n = Math.ceil(text.length/8000);
      for (let i=0;i<n;i++) ok = await diagnosticPut({ b:`${eid}.${i}`,diag:1,u:first.u,at:first.at,p:first.p,d:first.d,entry:first.entry,eid,i,n,data:text.slice(i*8000,(i+1)*8000) }) && ok;
      recovered++;
    }
    if (ok && digest) {
      const tx=db.transaction('imports','readwrite'); tx.objectStore('imports').put(digest,key);
      await new Promise((resolve,reject)=>{tx.oncomplete=resolve;tx.onabort=()=>reject(tx.error);});
    }
    // 原localStorage键完全不改、不删；缺片记录也留在原件中，不能冒充恢复成功。
    self.postMessage({ done: true, recovered, incomplete, saved: ok });
  } catch (e) {
    console.error('旧诊断缓存迁移未完成，原件保留。', { name: e?.name || 'Error' });
    self.postMessage({ done: true, saved: false });
  }
};
