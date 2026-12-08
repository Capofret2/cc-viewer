// 屏幕时间实测（后端 screenclock.py）：这个页面什么时候在前台、人在不在动、正在看哪个会话、屏幕上露着哪些气泡、在输入框里打了多久，
// 记成一串小事件，每分钟报一次；转到后台时用 sendBeacon 把剩下的补报，没报成的存在浏览器里（localStorage），联网后再补，服务器按批次编号去重。
// 只用浏览器的标准事件，不要任何授权。后端没有这个功能（旧后端的 /api/me 不给 screenClock）或者没登录就什么都不装、不记。
// 人在不在不在这里判断：这里只记原始事件，几分钟没操作算走开的规则在后端，上线后要拿手机的屏幕时间重新拟合。
// 不听 scroll：AI 写字时对话区会自己往下滚，那不是人在动；滚轮、触摸、按键、拖滚动条（pointerdown）照样都听得到
const { watch } = Vue;
import { me, touch, composerBox } from './util.js';
import { diagnosticPut, diagnosticBatch, diagnosticAck, diagnosticBlock, diagnosticBind, diagnosticMemory, cleanDiagnostic, migrateLegacyDiagnostics } from './diagnostic-store.js';

const OP_GAP = 5;          // 秒：操作最多每 5 秒记一次。判断走开看的是几分钟的间隔，记得再密也没用，只多占流量
const NEW_GAP = 10;        // 秒：正在看的会话有新内容，最多每 10 秒记一次
const SAMPLE_MS = 5000;    // 前台时每 5 秒看一眼：正在看哪个会话、AI 在不在干活、露着哪些气泡（和上次一样就不记）
const REPORT_MS = 60000;
const MAX_BUBBLES = 40;
const LINK_S = 1800;       // 秒：发出去的话半小时内在会话里认出是哪个气泡（排队、待发的会晚一些写进记录）
const LINK_CHARS = 64;     // 认气泡时比开头这么多个字（服务器可能在后面接上传文件的说明）
const QUEUE_MAX = 600;     // 存在浏览器里等着补报的批次最多这么多（一分钟一批，约十小时）；再多就丢最早的，丢了几批照实报给服务器
const BEACON_MAX = 60000;  // 字节：sendBeacon 一次能交的有上限（浏览器一般 64KB），超出的留到下次
const KEY = 'screenq3:';   // 只存原屏幕事件；旧screenq2大缓存留给Worker只读处理，绝不重新搬入活动队列
const bytes = s => new TextEncoder().encode(s).length;
const STALE_MS = 180000;   // 别的页面那份三分钟没动过（页面关了、被系统收掉了），由这个页面接过来补报
const URL = '/api/screen/report';

const now = () => Math.round(Date.now() / 100) / 10;
const page = Date.now().toString(36) + Math.random().toString(36).slice(2, 8);
const hash = s => {   // FNV-1a：发出去的话只记开头的哈希和字数，认气泡时拿会话里的话比，原文不另存一份
  let h = 0x811c9dc5;
  for (let i = 0; i < s.length; i++) { h ^= s.charCodeAt(i); h = Math.imul(h, 0x01000193); }
  return (h >>> 0).toString(36);
};
// 气泡的键：用户的话是 u+时间戳，Claude 的回复是 m+回复编号（服务器那边按同样的键记时间，日报拿它找回原话）
export const bubbleKey = it => (it.kind === 'user' ? `u${it.ts}`
  : (it.mid || it.all?.[0]?.mid) ? `m${it.mid || it.all[0].mid}` : `${it.kind}:${it.key || it.ts || it.seq}`);

let ctx = null, on = false, user = '', fg = false, buf = [], queue = [], lost = 0, seq = 0, sending = false, warned = false;
let lastOp = 0, lastType = 0, lastNew = 0, lastV = { sig: '', px: '', t: 0 }, lastBusy = null, lastCount = null, timers = [];
let lastFail = '';   // 最近一次没报出去的原因（断网、服务器重启），批次照旧留着
let retryTimer = 0, retryAt = 0, backoff = 5000;
const pending = [];   // 发出去、还没在会话里认出来的话 { tid, t, h, n }
const linked = new Set();

function push(e) { if (on) buf.push(e); }

let recordError = null;
function recordWarning(message, error) {
  const name = ['QuotaExceededError', 'SecurityError', 'TypeError', 'ReferenceError', 'RangeError'].includes(error?.name) ? error.name : 'Error';
  recordError = { name, at: Date.now() };
  console.error(message, recordError);   // 不记录异常原文/堆栈，不递归写回诊断队列，不弹给用户
  warned = true;
}
// 调用方只交诊断白名单字段，绝不交正文、工具参数或原始错误文本。每条立即封口保存，上传仍合批。
export function recordDiagnostic(event, owner = me.name) {
  if (me.loaded && !owner) return;
  try {
    const id = `${page}.d${++seq}`, at = Date.now();
    const text = JSON.stringify({ ...cleanDiagnostic(event), t: at, mono: performance.now(), visible: !document.hidden, focus: document.hasFocus() });
    const n = Math.ceil(text.length / 8000);   // 超长记录完整分片，连同最坏的JSON转义也能放进Beacon，不截断
    for (let i = 0; i < n; i++) diagnosticPut({ b: `${id}.${i}`, diag: 1, u: owner || null, at: at / 1000,
      p: page, d: touch ? 'touch' : 'mouse', entry: location.origin, eid: id, i, n, data: text.slice(i * 8000, (i + 1) * 8000) });
    return id;
  } catch (e) { recordWarning('诊断记录封包失败。', e); }
}

// 前台：标签页可见，而且窗口有焦点（点进对话里的示意图小框时焦点在框里，document.hasFocus() 照样是真的）
function check() {
  if (!on) return;
  const f = document.visibilityState === 'visible' && document.hasFocus();
  if (f === fg) return;
  fg = f;
  const t = now();
  push(['f', t, f ? 1 : 0]);
  if (f) { lastOp = t; sample(); return; }
  lastBusy = lastCount = null;   // 不在前台时到的回复不算「看着它到」
  if (document.visibilityState === 'hidden') report(true);
}

function op(e) {
  if (!on || !e.isTrusted) return;
  if (!fg) check();
  if (!fg) return;   // 窗口没有焦点、标签页不可见时的动静不算（规则只算前台）
  const t = now();
  if ((e.type === 'keydown' || e.type === 'input') && e.target?.closest?.('form.composer')) {
    if (t - lastType < OP_GAP) return;
    lastType = t;
    push(['t', t, ctx?.current.value?.id || '']);
    return;
  }
  if (t - lastOp < OP_GAP) return;
  lastOp = t;
  push(['o', t]);
}

// 屏幕上露着哪些气泡、各露出多高（像素）：对话行按位置排好的，二分找到第一个露出来的，往下数到看不见为止
function visible(tab) {
  const el = tab?.el, rows = tab?.rows;
  if (!el || !rows?.length) return [];
  const box = el.getBoundingClientRect();
  const top = Math.max(box.top, 0), bot = Math.min(box.bottom, innerHeight) - (composerBox.h || 0);
  if (bot <= top) return [];
  const els = el.querySelectorAll(':scope > .log-body > .row');
  let lo = 0, hi = els.length;
  while (lo < hi) {
    const m = (lo + hi) >> 1;
    if (els[m].getBoundingClientRect().bottom <= top) lo = m + 1; else hi = m;
  }
  const out = [];
  for (let i = lo; i < els.length && out.length < MAX_BUBBLES; i++) {
    const r = els[i].getBoundingClientRect();
    if (r.top >= bot) break;
    const px = Math.round(Math.min(r.bottom, bot) - Math.max(r.top, top)), it = rows[+els[i].dataset.idx];
    if (px > 0 && it) out.push([bubbleKey(it), px]);
  }
  return out;
}

function sample() {
  if (!on || !ctx) return;
  check();
  link();
  if (!fg) return;
  const t = now(), tab = ctx.current.value, tid = tab?.id || '', busy = tab?.running ? 1 : 0;
  const count = tab ? (tab.offset || 0) + (tab.items?.length || 0) : 0;
  if (lastCount?.tid === tid && count > lastCount.n) {
    if (t - lastNew >= NEW_GAP) { push(['n', t, tid]); lastNew = t; lastCount.n = count; }
  } else lastCount = { tid, n: count };
  if (lastBusy?.tid === tid && lastBusy.busy && !busy) push(['d', t, tid]);
  lastBusy = { tid, busy };
  const bub = tab && !tab.fresh ? visible(tab) : [];
  const sig = `${tid}|${busy}|${bub.map(b => b[0]).join(',')}`, px = bub.map(b => b[1]).join(',');
  if (sig !== lastV.sig || (px !== lastV.px && t - lastV.t >= 60)) {
    push(['v', t, tid, busy, bub]);
    lastV = { sig, px, t };
  }
}

// 发出去的话在会话里出现了：记下是哪个气泡，打字的时间就记到它
function link() {
  const t = now();
  for (let i = pending.length - 1; i >= 0; i--) {
    const p = pending[i], tab = ctx.tabs.value.find(x => x.id === p.tid), items = tab?.items || [];
    let hit = null;
    for (let k = items.length - 1; k >= Math.max(0, items.length - 200); k--) {
      const it = items[k];
      if (it.kind !== 'user' || !it.ts || Date.parse(it.ts) / 1000 < p.t - 120) continue;
      if (!linked.has(bubbleKey(it)) && hash((it.text || '').trim().slice(0, p.n)) === p.h) hit = it;   // 往前找，留下最早的那个
    }
    if (hit) {
      const key = bubbleKey(hit);
      linked.add(key);
      push(['k', t, p.tid, p.t, key]);
      pending.splice(i, 1);
    } else if (t - p.t > LINK_S) pending.splice(i, 1);   // 认不出就算了：服务器那边按发出的时刻记
  }
}

// chat.js 发话时调：这一句是在哪个标签页、什么时候发的
export function screenSent(tab, text) {
  if (!on || !tab) return;
  const s = (text || '').trim(), n = Math.min(LINK_CHARS, s.length), t = now(), h = hash(s.slice(0, n));
  push(['s', t, tab.id, h, s.length]);
  pending.push({ tid: tab.id, t, h, n });
  lastOp = lastType = t;
}

// tabs.js 换标签页编号时调（新会话页建成了真会话、刷新后占位的编号换成服务器给的）
export function screenRename(old, neu) {
  if (!on || !old || old === neu) return;
  push(['r', now(), old, neu]);
  for (const p of pending) if (p.tid === old) p.tid = neu;
}

// ---- 报给服务器 ----
function save() {
  try {
    if (queue.length || lost) localStorage.setItem(KEY + page, JSON.stringify({ at: Date.now(), lost, q: queue }));
    else localStorage.removeItem(KEY + page);
    return true;
  } catch (e) {
    recordWarning('诊断缓存写入失败，待上传记录仍保留在内存。', e);
    return false;
  }
}
// 攒着的事件封成一批放进队伍
function close() {
  if (!buf.length) return;
  queue.push({ b: `${page}.${++seq}`, u: user, at: now(), ev: buf });
  buf = [];
  let excess = queue.filter(q => !q.diag).length - QUEUE_MAX;
  if (excess > 0) { lost += excess; queue = queue.filter(q => q.diag || excess-- <= 0); }
  save();
}
// 别的页面没报完就关了（或被系统收掉了）：它存下的那份由这个页面接过来
function adopt() {
  const got = [], known = new Set(queue.map(q => q.b));
  try {
    for (let i = localStorage.length - 1; i >= 0; i--) {
      const k = localStorage.key(i);
      if ((!k?.startsWith(KEY) && !k?.startsWith('screenq:')) || k === KEY + page) continue;
      let v, original;
      try { original = localStorage.getItem(k); v = JSON.parse(original); }
      catch (e) { recordWarning('浏览器里有一份记录无法解析，已保留原件，没有删除。'); continue; }
      if (!Array.isArray(v?.q) || Date.now() - v.at < STALE_MS) continue;
      if (!v.q.every(q => q && typeof q.b === 'string')) {
        recordWarning('浏览器待上传记录的格式异常，已保留原件，没有接管或删除。'); continue;
      }
      got.push([k, original]);
      for (const q of v.q) if (!known.has(q.b)) { queue.push(q); known.add(q.b); }
      lost += v.lost || 0;
    }
    if (got.length && save()) for (const [k, original] of got) {
      if (localStorage.getItem(k) === original) localStorage.removeItem(k);
    }
  } catch (e) { recordWarning('未能接管浏览器中的待上传记录，原件仍保留。'); }
}
function body(batches) { return JSON.stringify({ page, d: touch ? 'touch' : 'mouse', now: now(), lost, batches }); }
// beacon：页面要转到后台或关掉了，交给浏览器在后面发；收没收到不知道，所以批次照旧留在队伍里，下次用 fetch 再报一遍（服务器认得编号，只算一次）
async function report(beacon) {
  if (!on || (!beacon && (sending || Date.now() < retryAt))) return;
  close();
  if (!beacon) sending = true;   // 在异步读缓存之前占住本页名额，避免两个上传同时进入
  const owner = me.name;
  const saved = me.diagnostics === 1 ? (beacon ? diagnosticMemory(owner) : await diagnosticBatch(owner)) : [];
  if (!on || me.name !== owner) { if (!beacon) sending = false; return; }
  const mine = [...queue.filter(q => q.u === owner && !q.rejected), ...saved];
  if (!mine.length && !lost) { if (!beacon) sending = false; return; }
  const out = [], cap = beacon ? BEACON_MAX : 500000;
  let size = bytes(body([]));
  for (const q of mine) {
    const len = bytes(JSON.stringify(q)) + 1;
    if (size + len > cap) continue;
    size += len; out.push(q);
    if (out.length === 50) break;
  }
  if (!out.length && !lost) { if (!beacon) sending = false; return; }
  if (beacon) {
    if (navigator.sendBeacon) navigator.sendBeacon(URL, body(out));
    return;   // Beacon没有收据，不能清本地副本
  }
  const ctl = new AbortController(), timeout = setTimeout(() => ctl.abort(), 15000);
  let more = false, delivered = false;
  clearTimeout(retryTimer);
  try {
    const res = await fetch(URL, { method: 'POST', body: body(out), signal: ctl.signal, headers: { 'Content-Type': 'application/json' } });
    const r = await res.json().catch(() => ({}));
    if (res.ok) {
      const sent = new Set(out.map(q => q.b)), done = new Set((r.ok || []).filter(b => sent.has(b)));
      for (const bad of r.bad || []) {
        const q = out.find(q => q.b === bad.b && sent.has(q.b));
        if (!q) continue;
        if (q.diag) {
          if (bad.retry !== true) await diagnosticBlock(q);
          recordWarning('有诊断记录未获服务器确认，原件已保留，未删除。');
        } else { done.add(q.b); console.error('屏幕时间：服务器看不懂这一批', bad.b); }
      }
      queue = queue.filter(q => !done.has(q.b));
      await diagnosticAck([...done]);
      lost = 0;
      save();
      delivered = done.size > 0 || !out.length;
      more = saved.length === 50 || mine.length > done.size;
    } else if (res.status === 401) {
      stop();   // 登录过期了：攒下的留在浏览器里，重新登录后接着报
    } else if (res.status >= 502 && res.status <= 504) {
      lastFail = `${res.status} ${res.statusText}`;   // 经 nginx 时服务器正在重启：和断网一样留着下次再报，不算出错
    } else console.error(`屏幕时间：报给服务器失败（${res.status} ${r.detail || res.statusText}），留着下次再报`);
  } catch (e) {
    // 断网或服务器重启：批次留在队伍里（已存进浏览器），联网（online）或下一分钟再报
    lastFail = e.message;
  }
  clearTimeout(timeout);
  sending = false;
  backoff = delivered ? 5000 : Math.min(60000, backoff * 2);
  const delay = delivered ? 2000 + Math.random() * 3000 : backoff * (0.75 + Math.random() * 0.5);
  retryAt = Date.now() + delay;
  if (on && (more || !delivered)) retryTimer = setTimeout(() => report(false), delay);
}

function start() {
  if (on) return;
  on = true;
  user = me.name;
  // 只认领本页面在首次身份返回前采到的记录，不能把别人的遗留记录改记到当前人名下。
  diagnosticBind(page, user);
  migrateLegacyDiagnostics();
  fg = false;
  adopt();
  // 被拒收的诊断在独立数据库内保留，不反复复制到页面活动队列。
  retryAt = 0;
  save();
  check();
  timers = [setInterval(sample, SAMPLE_MS), setInterval(() => { adopt(); report(false); }, REPORT_MS + Math.random() * 10000)];
  report(false);
}
function stop() {
  if (!on) return;
  if (fg) push(['f', now(), 0]);
  close();
  on = false;
  fg = false;
  for (const t of timers) clearInterval(t);
  clearTimeout(retryTimer);
  timers = [];
}

// app.js 里调一次：tabs、current 是 tabs.js 交出来的标签页和正在看的那个
export function startScreenClock({ tabs, current }) {
  ctx = { tabs, current };
  const opts = { capture: true, passive: true };
  for (const t of ['pointerdown', 'pointermove', 'wheel', 'keydown', 'touchstart', 'touchmove', 'input']) addEventListener(t, op, opts);
  document.addEventListener('visibilitychange', check);
  addEventListener('focus', () => setTimeout(check, 0));
  addEventListener('blur', () => setTimeout(check, 0));
  addEventListener('pagehide', () => { if (on) { if (fg) { fg = false; push(['f', now(), 0]); } report(true); } });
  addEventListener('pageshow', check);
  addEventListener('online', () => report(false));
  // 换了人（退出、换号登录）：先把前一个人的封好，再按新的人开始
  watch(() => (me.loaded && me.screenClock && me.name) || '', (name, old) => {
    if (old) { report(false); stop(); }
    if (name) start();
  }, { immediate: true });
}
