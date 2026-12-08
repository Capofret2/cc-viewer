// 诊断逐条异步保存：不把整个积压队列序列化回localStorage，也不碰旧缓存原件。
const memory = new Map();
let opened;
export let storageError = null;
function failed(e) {
  const name = ['QuotaExceededError', 'SecurityError', 'AbortError', 'UnknownError'].includes(e?.name) ? e.name : 'Error';
  storageError = { name, at: Date.now() };
  console.error('诊断异步存储未完成，待上传数据仍保留。', storageError);
}
export function diagnosticDB() {
  if (!opened) opened = new Promise((resolve, reject) => {
    const r = indexedDB.open('ccv-diagnostics-v1', 1);
    r.onupgradeneeded = () => {
      const s = r.result.createObjectStore('batches', { keyPath: 'b' });
      s.createIndex('ready', 'ready'); s.createIndex('page', 'p');
      r.result.createObjectStore('imports');
    };
    r.onsuccess = () => { r.result.onversionchange = () => { r.result.close(); opened = null; }; resolve(r.result); };
    r.onerror = () => reject(r.error);
    r.onblocked = () => console.error('诊断数据库升级等待旧连接关闭。');
  }).catch(e => { opened = null; throw e; });
  return opened;
}
function complete(tx) { return new Promise((resolve, reject) => { tx.oncomplete = () => resolve(); tx.onabort = () => reject(tx.error); tx.onerror = () => {}; }); }
export async function diagnosticPut(q) {
  const row = { ...q, ready: q.rejected ? null : q.u };
  memory.set(row.b, row);
  try {
    const tx = (await diagnosticDB()).transaction('batches', 'readwrite');
    tx.objectStore('batches').put(row); await complete(tx);
    if (memory.get(row.b) === row) memory.delete(row.b);
    return true;
  } catch (e) { failed(e); return false; }
}
export function diagnosticMemory(owner, limit = 50) {
  const out = [];
  for (const q of memory.values()) if (q.u === owner && !q.rejected) { out.push(q); if (out.length >= limit) break; }
  return out;
}
export async function diagnosticBatch(owner, limit = 50) {
  const out = new Map(diagnosticMemory(owner, limit).map(q => [q.b, q]));
  try {
    const tx = (await diagnosticDB()).transaction('batches');
    const r = tx.objectStore('batches').index('ready').getAll(owner, limit);
    const rows = await new Promise((resolve, reject) => { r.onsuccess = () => resolve(r.result); r.onerror = () => reject(r.error); });
    for (const q of rows) if (out.size < limit) out.set(q.b, q);
  } catch (e) { failed(e); }
  return [...out.values()];
}
export async function diagnosticAck(ids) {
  for (const b of ids) memory.delete(b);
  try {
    const tx = (await diagnosticDB()).transaction('batches', 'readwrite');
    for (const b of ids) tx.objectStore('batches').delete(b);
    await complete(tx);
  } catch (e) { failed(e); }   // 删除失败只会重传，不会把未确认记录当成成功
}
export async function diagnosticBlock(q) { return diagnosticPut({ ...q, rejected: true }); }
export async function diagnosticBind(page, owner) {
  for (const q of [...memory.values()]) if (q.p === page && q.u === null) diagnosticPut({ ...q, u: owner });
  try {
    const tx = (await diagnosticDB()).transaction('batches', 'readwrite'), s = tx.objectStore('batches');
    const r = s.index('page').openCursor(page);
    r.onsuccess = () => { const c = r.result; if (!c) return; if (c.value.u === null) c.update({ ...c.value, u: owner, ready: owner }); c.continue(); };
    await complete(tx);
  } catch (e) { failed(e); }
}
const scalars = new Set('type t mono visible focus tid run send mid fresh start end ms ok status timeout endpoint server failures outcome birth to age tokens upstreamQuiet rxQuiet received push running stopping force failed silent source test port legacySource'.split(' '));
const phases = new Set('kind under stage step attempt max status i n resume sub reused bridge account host port tag vendor vhost delay tool rewrite'.split(' '));
const scalar = v => v === null || typeof v === 'string' || typeof v === 'boolean' || (typeof v === 'number' && Number.isFinite(v));
export function cleanDiagnostic(e) {
  const out = {};
  for (const [k,v] of Object.entries(e)) if (scalars.has(k) && scalar(v)) out[k] = v;
  if (e.phase && typeof e.phase === 'object') {
    out.phase = {};
    for (const [k,v] of Object.entries(e.phase)) if (phases.has(k) && scalar(v)) out.phase[k] = v;
    if (Array.isArray(e.phase.tools)) out.phase.tools = e.phase.tools.filter(v => typeof v === 'string');
  }
  if (e.step && typeof e.step === 'object') out.step = Object.fromEntries(Object.entries(e.step).filter(([k,v]) => ['i','warn','lost'].includes(k) && (typeof v === 'number' || typeof v === 'boolean')));
  return out;
}
let importing = false;
export function migrateLegacyDiagnostics() {
  if (importing) return;
  importing = true;
  try {
    const keys = [];
    for (let i = 0; i < localStorage.length; i++) { const k = localStorage.key(i); if (k?.startsWith('screenq2:')) keys.push(k); }
    if (!keys.length) return;
    const worker = new Worker(new URL('./diagnostic-migrate.js', import.meta.url), { type: 'module' });
    const idle = fn => typeof requestIdleCallback === 'function' ? requestIdleCallback(fn, { timeout: 2000 }) : setTimeout(fn, 50);
    const next = () => idle(() => {
      const key = keys.shift(); if (!key) { worker.terminate(); return; }
      try { worker.postMessage({ key, raw: localStorage.getItem(key) }); }
      catch (e) { failed(e); worker.terminate(); }
    });
    worker.onmessage = () => next();
    worker.onerror = () => { failed({ name: 'Error' }); worker.terminate(); };
    next();
  } catch (e) { failed(e); }
}
