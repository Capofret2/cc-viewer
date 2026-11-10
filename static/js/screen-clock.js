// 屏幕时间实测（后端 screenclock.py）：这个页面什么时候在前台、人在不在动、正在看哪个会话、屏幕上露着哪些气泡、在输入框里打了多久，
// 记成一串小事件，每分钟报一次；转到后台时用 sendBeacon 把剩下的补报，没报成的存在浏览器里（localStorage），联网后再补，服务器按批次编号去重。
// 只用浏览器的标准事件，不要任何授权。后端没有这个功能（旧后端的 /api/me 不给 screenClock）或者没登录就什么都不装、不记。
// 人在不在不在这里判断：这里只记原始事件，几分钟没操作算走开的规则在后端，上线后要拿手机的屏幕时间重新拟合。
// 不听 scroll：AI 写字时对话区会自己往下滚，那不是人在动；滚轮、触摸、按键、拖滚动条（pointerdown）照样都听得到
const { watch } = Vue;
import { me, touch, composerBox } from './util.js';

const OP_GAP = 5;          // 秒：操作最多每 5 秒记一次。判断走开看的是几分钟的间隔，记得再密也没用，只多占流量
const NEW_GAP = 10;        // 秒：正在看的会话有新内容，最多每 10 秒记一次
const SAMPLE_MS = 5000;    // 前台时每 5 秒看一眼：正在看哪个会话、AI 在不在干活、露着哪些气泡（和上次一样就不记）
const REPORT_MS = 60000;
const MAX_BUBBLES = 40;
const LINK_S = 1800;       // 秒：发出去的话半小时内在会话里认出是哪个气泡（排队、待发的会晚一些写进记录）
const LINK_CHARS = 64;     // 认气泡时比开头这么多个字（服务器可能在后面接上传文件的说明）
const QUEUE_MAX = 600;     // 存在浏览器里等着补报的批次最多这么多（一分钟一批，约十小时）；再多就丢最早的，丢了几批照实报给服务器
const BEACON_MAX = 60000;  // 字节：sendBeacon 一次能交的有上限（浏览器一般 64KB），超出的留到下次
const KEY = 'screenq:';    // 每个页面各存一份：同一个浏览器开着几个页面时各写各的，不抢同一个键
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
const pending = [];   // 发出去、还没在会话里认出来的话 { tid, t, h, n }
const linked = new Set();

function push(e) { if (on) buf.push(e); }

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
  } catch (e) {
    if (!warned) console.error(`屏幕时间：存不进浏览器（${e.message}），断网时这一段补不回来`);
    warned = true;
  }
}
// 攒着的事件封成一批放进队伍
function close() {
  if (!buf.length) return;
  queue.push({ b: `${page}.${++seq}`, u: user, at: now(), ev: buf });
  buf = [];
  if (queue.length > QUEUE_MAX) { lost += queue.length - QUEUE_MAX; queue.splice(0, queue.length - QUEUE_MAX); }
  save();
}
// 别的页面没报完就关了（或被系统收掉了）：它存下的那份由这个页面接过来
function adopt() {
  const got = [];
  for (let i = localStorage.length - 1; i >= 0; i--) {
    const k = localStorage.key(i);
    if (!k?.startsWith(KEY) || k === KEY + page) continue;
    let v = null;
    try { v = JSON.parse(localStorage.getItem(k)); } catch (e) { console.error(`屏幕时间：浏览器里存的 ${k} 读不了（${e.message}），丢掉`); }
    if (v && Date.now() - v.at < STALE_MS) continue;   // 那个页面还在，由它自己报
    got.push(k);
    if (v?.q) queue.push(...v.q);
    lost += v?.lost || 0;
  }
  if (!got.length) return;
  save();
  for (const k of got) localStorage.removeItem(k);
}
function body(batches) { return JSON.stringify({ page, d: touch ? 'touch' : 'mouse', now: now(), lost, batches }); }
// beacon：页面要转到后台或关掉了，交给浏览器在后面发；收没收到不知道，所以批次照旧留在队伍里，下次用 fetch 再报一遍（服务器认得编号，只算一次）
async function report(beacon) {
  if (!on) return;
  close();
  const mine = queue.filter(q => q.u === me.name);   // 别人登录时攒下的留着，等他自己登录再报
  if (!mine.length && !lost) return;
  if (beacon) {
    const out = [];
    let size = 200;
    for (const q of mine) { size += JSON.stringify(q).length; if (size > BEACON_MAX) break; out.push(q); }
    if (navigator.sendBeacon) navigator.sendBeacon(URL, body(out));
    return;
  }
  if (sending) return;
  sending = true;
  try {
    const res = await fetch(URL, { method: 'POST', body: body(mine.slice(0, 50)), headers: { 'Content-Type': 'application/json' } });
    const r = await res.json().catch(() => ({}));
    if (res.ok) {
      const done = new Set([...(r.ok || []), ...(r.bad || []).map(x => x.b)]);
      if (r.bad?.length) console.error('屏幕时间：服务器看不懂这几批，丢掉', r.bad);
      queue = queue.filter(q => !done.has(q.b));
      lost = 0;
      save();
    } else if (res.status === 401) {
      stop();   // 登录过期了：攒下的留在浏览器里，重新登录后接着报
    } else if (res.status >= 502 && res.status <= 504) {
      lastFail = `${res.status} ${res.statusText}`;   // 经 nginx 时服务器正在重启：和断网一样留着下次再报，不算出错
    } else console.error(`屏幕时间：报给服务器失败（${res.status} ${r.detail || res.statusText}），留着下次再报`);
  } catch (e) {
    // 断网或服务器重启：批次留在队伍里（已存进浏览器），联网（online）或下一分钟再报
    lastFail = e.message;
  }
  sending = false;
}

function start() {
  if (on) return;
  on = true;
  user = me.name;
  fg = false;
  adopt();
  check();
  timers = [setInterval(sample, SAMPLE_MS), setInterval(() => report(false), REPORT_MS)];
  report(false);
}
function stop() {
  if (!on) return;
  if (fg) push(['f', now(), 0]);
  close();
  on = false;
  fg = false;
  for (const t of timers) clearInterval(t);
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
