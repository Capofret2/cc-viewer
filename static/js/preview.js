import { showReader, readerStyle } from './reader.js';
// 仅紧邻 Markdown 渲染器生成的下载链接的「预览」按钮可以打开只读预览面板
const limit = 256 * 1024;
const ext = /\.(?:txt|md|log|csv|tsv|json|jsonl|yaml|yml|toml|py|js|ts|css|c|h|cpp|java|go|rs|sh)$/i;
const marker = Array.from(crypto.getRandomValues(new Uint32Array(4))).join('-');
const source = new WeakMap();
let enabled = false, canOffer = () => false;
const reply = 'main.log[data-tab] .bubble.ai.call .call-part.p-text:not(.drafting) > .md';

export function markPreview(path) {
  if (!enabled || !ext.test(path) || path.length > 2048 || /[\x00-\x1f\x7f\\:?#\u202a-\u202e\u2066-\u2069]/.test(path)
      || path.startsWith('//') || path.split('/').some(p => p.startsWith('.'))) return '';
  return ` data-cc-preview="${marker}"`;
}

export function bindPreview(el) {
  for (const link of el.querySelectorAll('a.file-dl[data-cc-preview]')) {
    const valid = link.dataset.ccPreview === marker;
    link.removeAttribute('data-cc-preview');
    if (!valid || !el.matches(reply) || !link.dataset.path || link.getAttribute('href') !== '#') continue;
    const b = document.createElement('button');
    b.type = 'button'; b.className = 'cc-preview-open'; b.textContent = '预览';
    const path = link.dataset.path;
    b.setAttribute('aria-label', `预览 ${path.split('/').pop()}`);
    source.set(b, { link, path });
    b.hidden = !canOffer(link);
    link.after(b);
  }
}

const textMime = /^(?:text\/(?:plain|markdown|csv|tab-separated-values|javascript|css|yaml|x-(?:python|c|c\+\+|java-source|sh|go|rust))|application\/(?:json|javascript|octet-stream|yaml|x-yaml|x-sh|toml|jsonl))$/i;
const mime = r => (r.headers.get('content-type') || '').split(';')[0].trim();
const invalid = () => { throw new Error(); };
const denied = Symbol(), large = Symbol();

// 严格按字节上限读取流，即使代理去掉了 Content-Length 也不会超限读入内存
async function read(response, max, signal) {
  const length = response.headers.get('content-length');
  if (length !== null && (!/^\d+$/.test(length) || Number(length) > max)) invalid();
  const reader = response.body.getReader(), bytes = new Uint8Array(max);
  let n = 0;
  try {
    for (;;) {
      const { done, value } = await reader.read();
      signal.throwIfAborted();
      if (done) break;
      if (n + value.length > max) invalid();
      bytes.set(value, n); n += value.length;
    }
  } finally {
    reader.cancel().catch(() => {});
    reader.releaseLock();
  }
  if (length !== null && Number(length) !== n) invalid();
  return { n, text: new TextDecoder('utf-8', { fatal: true }).decode(bytes.subarray(0, n)) };
}

async function load(url, name, signal, owner) {
  async function get(suffix) {
    const r = await fetch(url + suffix, {
      mode: 'same-origin', credentials: 'same-origin', cache: 'no-store',
      redirect: 'error', referrerPolicy: 'no-referrer', signal,
    });
    signal.throwIfAborted();
    if ([401, 403].includes(r.status)) throw denied;
    if (r.status === 413) throw large;
    if (r.status !== 200 || r.redirected || !r.body) invalid();
    if (decodeURIComponent(r.headers.get('X-Reader-Owner') || '') !== owner) throw denied;
    return r;
  }
  const check = await get('&check=1');
  if (mime(check) !== 'application/json') invalid();
  const meta = JSON.parse((await read(check, 4096, signal)).text);
  if (meta.name !== name || !Number.isSafeInteger(meta.size) || meta.size < 0) invalid();
  if (meta.size > limit) throw large;
  signal.throwIfAborted();
  const r = await get('');
  const disposition = /^attachment; filename\*=UTF-8''(.+)$/i.exec(r.headers.get('content-disposition') || '');
  if (!textMime.test(mime(r)) || !disposition || decodeURIComponent(disposition[1]) !== name) invalid();
  const { n, text } = await read(r, meta.size, signal);
  if (n !== meta.size || /[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]/.test(text) || /^%PDF-/.test(text)) invalid();
  return { n, text };
}

export function installPreview({ active, current, people, authGate, readonly, fileUrl }) {
  enabled = true;
  const { me } = people;
  let job;
  function clear() {
    if (!job) return;
    const old = job; job = null;
    clearTimeout(old.timer); clearTimeout(old.expire);
    old.controller.abort();
    old.pre.textContent = '';
    old.panel.replaceChildren(); old.panel.close(); old.panel.remove();
  }
  let changed = false;
  const allowed = () => !changed && me.multi === true && me.loaded === true && me.stale === ''
    && typeof me.name === 'string' && current.value?.readerOwner === me.name && current.value.owner === me.name
    && Array.isArray(current.value.visible) && !current.value.visible.length && !current.value.fresh && !current.value.loading
    && current.value.id === active.value && readonly.value === false && authGate.value === 'app' && me.loaded && me.name && !me.error && !readonly.value
    && !people.loggingOut.value && navigator.onLine && !document.hidden && current.value?.contentReady && !current.value.loadError && !people.useBlock(current.value);
  canOffer = link => !!allowed() && link.closest('main.log')?.dataset.tab === active.value;
  function refresh() {
    clear();
    for (const b of document.querySelectorAll('.cc-preview-open')) {
      const entry = source.get(b);
      if (entry) b.hidden = !canOffer(entry.link);
    }
  }
  Vue.watch(() => me.name, (_, prev) => { if (prev) { changed = true; refresh(); } }, { flush: 'sync' });
  Vue.watch([
    () => me.stale, () => me.multi, () => current.value?.readerOwner, () => current.value?.loading,
    () => current.value?.fresh, () => current.value?.id, active, current, authGate, readonly, people.loggingOut,
    () => me.name, () => me.admin, () => me.loaded, () => me.error,
    () => current.value?.owner, () => JSON.stringify(current.value?.visible), () => current.value?.loadError,
    () => current.value?.contentReady,
  ], refresh, { flush: 'sync' });
  window.addEventListener('pagehide', clear);
  window.addEventListener('offline', refresh);
  window.addEventListener('cc-preview-denied', clear);
  document.addEventListener('visibilitychange', refresh);
  window.addEventListener('online', refresh);
  const style = document.createElement('style');
  style.textContent = `
    .md button.cc-preview-open {margin:0 0 0 5px; padding:1px 7px; border:1px solid var(--line); border-radius:12px;
      font:inherit; font-size:13px; line-height:1.5; color:var(--text); background:var(--panel); cursor:pointer}
    .md button.cc-preview-open:hover {border-color:var(--me-strong)}
    dialog.cc-preview[open] {display:flex; flex-direction:column; position:fixed; z-index:1100; inset:0 0 0 auto;
      margin:0; width:clamp(360px,40vw,680px); max-width:100vw; height:100dvh; max-height:100dvh; box-sizing:border-box;
      border:none; border-left:1px solid var(--line); padding:env(safe-area-inset-top) 0 env(safe-area-inset-bottom);
      background:var(--panel); color:var(--text); box-shadow:-8px 0 28px #0001; overflow:hidden}
    .cc-preview header {display:flex; align-items:center; gap:16px; padding:16px 18px 16px 22px; border-bottom:1px solid var(--line)}
    .cc-preview header div {min-width:0; flex:1}
    .cc-preview strong {display:block; font-size:16px; overflow:hidden; text-overflow:ellipsis; white-space:nowrap}
    .cc-preview small {display:block; font-size:12px; color:var(--muted); margin-top:5px}
    .cc-preview header button {width:58px; height:42px; padding:0; white-space:nowrap; font:inherit; border:0; border-radius:10px; color:inherit; background:var(--bg); cursor:pointer}
    .cc-preview pre {margin:0; padding:22px; background:none; color:inherit; overflow:auto; overscroll-behavior:contain;
      white-space:pre-wrap; overflow-wrap:anywhere; tab-size:4; font:14px/1.8 Consolas,monospace; user-select:text; flex:1}
    @media(width > 760px){dialog.cc-preview[open]:not(:modal){height:calc(100dvh - var(--tabbar-h, 0px))}}
    @media(max-width:760px){dialog.cc-preview[open]{width:100vw; border:0}}
  ` + readerStyle;
  document.head.append(style);
  document.addEventListener('click', async e => {
    const entry = source.get(e.target);
    if (!e.isTrusted || !entry) return;
    e.preventDefault(); e.stopPropagation(); clear();
    const { link, path } = entry, tid = active.value;
    if (!canOffer(link) || !link.isConnected || link.nextSibling !== e.target || link.dataset.path !== path || !markPreview(path)
        || !link.closest(reply) || link.closest('main.log')?.dataset.tab !== tid || !/^[\w-]+$/.test(tid)) return;
    const panel = document.createElement('dialog'); panel.className = 'cc-preview';
    panel.setAttribute('aria-label', '只读预览');
    const add = (parent, tag, text) => {
      const el = document.createElement(tag); el.textContent = text; parent.append(el); return el;
    };
    const head = add(panel, 'header', ''), label = add(head, 'div', ''), name = path.split('/').pop();
    const title = add(label, 'strong', name), info = add(label, 'small', '只读预览');
    const close = add(head, 'button', '关闭'); close.type = 'button';
    const pre = add(panel, 'pre', '正在读取…'); pre.tabIndex = 0; pre.setAttribute('aria-live', 'polite');
    const controller = new AbortController();
    const mine = job = { controller, panel, pre, expire: setTimeout(clear, 5 * 60_000) };
    const dismiss = () => { if (job === mine) clear(); };
    panel.oncancel = panel.onclose = close.onclick = dismiss;
    document.body.append(panel);
    if (matchMedia('(max-width:760px)').matches) panel.showModal(); else panel.show();
    try {
      if (!allowed()) throw denied;
      mine.timer = setTimeout(() => controller.abort(), 15000);
      const { n, text } = await load(`${fileUrl(tid, path)}&download=1&preview=1`, name, controller.signal, me.name);
      if (job !== mine) return;
      if (!allowed() || !link.isConnected || link.dataset.path !== path) return clear();
      clearTimeout(mine.timer);
      await showReader({ pre, head, close, info, name, text, n, signal: controller.signal });
    } catch (err) {
      if (job !== mine) return;
      title.textContent = '无法预览';
      pre.textContent = err === denied ? '没有权限或登录已失效。'
        : err === large ? '超过 256 KiB，请使用原下载按钮。'
        : '无法安全读取这个文件，请使用原下载按钮。';
    } finally {
      clearTimeout(mine.timer); controller.abort();
    }
  }, true);
  window.addEventListener('keydown', e => {
    if (job && e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); clear(); }
  }, true);
}
