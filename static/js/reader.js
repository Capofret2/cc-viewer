// 仅接收经宿主校验的 UTF-8 文本；不做自动语言猜测，不将任何文件内容作为 HTML 插入 DOM
const languages = {
  py: 'Python', js: 'JavaScript', ts: 'TypeScript', c: 'C', cpp: 'C++', h: 'C',
  java: 'Java', go: 'Go', rs: 'Rust', sh: 'Bash', json: 'JSON', css: 'CSS', yml: 'YAML', yaml: 'YAML',
};
const colors = new Map(Object.entries({
  keyword: 'kw', literal: 'val', number: 'val', string: 'str', regexp: 'str', comment: 'note',
  title: 'fn', type: 'type', built_in: 'type', meta: 'meta', attr: 'attr', attribute: 'attr',
  variable: 'attr', symbol: 'val', doctag: 'kw',
}));

function tokenize(language, text, signal) {
  return new Promise(resolve => {
    let worker, timer;
    const abort = () => finish(null);
    function finish(data) {
      clearTimeout(timer); worker?.terminate(); signal.removeEventListener('abort', abort);
      resolve(data);
    }
    try {
      worker = new Worker(new URL('./reader-worker.js', import.meta.url));
      signal.addEventListener('abort', abort, { once: true });
      timer = setTimeout(abort, 1200);
      worker.onerror = e => { e.preventDefault(); abort(); };
      worker.onmessage = e => finish(e.data);
      worker.postMessage({ language, text });
    } catch { abort(); }
  });
}

function append(parent, cls, text) {
  const el = document.createElement('span'); el.className = cls;
  if (text) el.textContent = text;
  parent.append(el); return el;
}

function render(pre, lines, runs) {
  const sheet = document.createElement('span'); sheet.className = 'rd-sheet';
  let row = 0;
  function next() {
    const line = append(sheet, 'rd-line');
    line.dataset.number = String(row + 1);
    const body = append(line, 'rd-body');
    let indent = 0;
    for (const ch of lines[row++]) {
      if (ch === ' ') indent++;
      else if (ch === '\t') indent += 4 - indent % 4;
      else break;
    }
    body.style.setProperty('--indent', Math.min(128, indent) + 'ch');
    return body;
  }
  let body = next();
  for (const [scope, raw] of runs) {
    const cls = colors.get(scope.split('.')[0]);
    const pieces = raw.split('\n');
    for (let i = 0; i < pieces.length; i++) {
      if (i) { body.append('\n'); body = next(); }
      if (!pieces[i]) continue;
      if (cls) append(body, 'rd-' + cls, pieces[i]); else body.append(pieces[i]);
    }
  }
  pre.replaceChildren(sheet);
}

export async function showReader({ pre, head, close, info, name, text, n, signal }) {
  const ext = name.split('.').pop().toLowerCase(), language = languages[ext];
  const raw = text.replace(/\r\n?/g, '\n');
  const lines = raw.split('\n');
  const regular = lines.length <= 4000 && lines.every(line => line.length <= 8192);
  const size = n < 1024 ? `${n} B` : `${(n / 1024).toFixed(1)} KB`;
  const title = head.querySelector('strong');
  const filename = document.createElement('button');
  filename.type = 'button'; filename.className = 'rd-name'; filename.title = name;
  filename.setAttribute('aria-label', `完整文件名：${name}`);
  const chars = Array.from(name), end = Math.min(chars.length, ext.length + 6);
  append(filename, 'rd-prefix', chars.slice(0, -end).join(''));
  append(filename, 'rd-tail', chars.slice(-end).join(''));
  filename.setAttribute('aria-expanded', 'false');
  filename.onclick = () => filename.setAttribute('aria-expanded', String(filename.getAttribute('aria-expanded') !== 'true'));
  title.replaceWith(filename);
  info.textContent = '只读';
  const wrap = document.createElement('button'); wrap.type = 'button'; wrap.className = 'rd-wrap';
  function icon(button, label, path) {
    const ns = 'http://www.w3.org/2000/svg';
    const svg = document.createElementNS(ns, 'svg'), line = document.createElementNS(ns, 'path');
    svg.setAttribute('viewBox', '0 0 20 20'); svg.setAttribute('aria-hidden', 'true');
    line.setAttribute('d', path); svg.append(line); button.replaceChildren(svg);
    button.setAttribute('aria-label', label); button.title = label;
  }
  icon(wrap, '自动换行', 'M2 4h16M2 9h12a3 3 0 0 1 0 6h-4m2.5-2.5L10 15l2.5 2.5M2 15h4');
  icon(close, '关闭预览', 'M4 4l12 12M16 4L4 16');
  head.insertBefore(wrap, close);
  function toggle(on) {
    pre.classList.toggle('rd-soft', on); wrap.setAttribute('aria-pressed', String(on));
    wrap.title = on ? '关闭自动换行' : '开启自动换行'; pre.scrollLeft = 0;
  }
  toggle(!language || matchMedia('(max-width:760px)').matches);
  wrap.onclick = () => toggle(!pre.classList.contains('rd-soft'));
  pre.classList.add('rd-code'); pre.setAttribute('aria-label', '文件内容'); pre.removeAttribute('aria-live');
  const rich = regular && language && n <= 65536 && lines.every(line => line.length <= 1024);
  const tokens = rich ? await tokenize(language === 'C++' ? 'cpp' : language.toLowerCase(), raw, signal) : null;
  if (signal.aborted) return;
  const valid = tokens?.length && tokens.map(t => t[1]).join('') === raw;
  info.title = `${valid ? language : '纯文本'}  ·  ${lines.length} 行  ·  ${size}  ·  只读`;
  if (!regular || !raw) pre.textContent = raw || '（空文件）';
  else render(pre, lines, valid ? tokens : [['', raw]]);
  // 复制选区时只写回真实代码文本，不包含 CSS 生成的行号与缩进引导线
  pre.addEventListener('copy', e => {
    const s = getSelection();
    if (s?.rangeCount !== 1 || !pre.contains(s.anchorNode) || !pre.contains(s.focusNode) || s.isCollapsed) return;
    e.clipboardData.setData('text/plain', s.getRangeAt(0).cloneContents().textContent);
    e.preventDefault(); e.stopPropagation();
  });
}

export const readerStyle = `
  dialog.cc-preview[open] {width:clamp(470px,48vw,850px); --rd-ink:#212b3b; --rd-line:#dce3ec; --rd-paper:#fff;
    --rd-dim:#6d7a8d; --rd-bar:#f7f9fc; --rd-kw:#883ab6; --rd-fn:#1559bd; --rd-str:#067455; --rd-meta:#b2461b;
    --rd-type:#046f91; --rd-val:#bc4518; --rd-sel:#e7f4ed; --rd-green:#197348; --rd-hover:#f4f7fb;
    background:var(--rd-paper); box-shadow:none; border-color:var(--rd-line); color:var(--rd-ink)}
  @media(prefers-color-scheme:dark){:root:not([data-appearance="light"]) dialog.cc-preview[open]{--rd-ink:#d9e2f1; --rd-line:#334053; --rd-paper:#151b25;
    --rd-dim:#91a1b8; --rd-bar:#1a222e; --rd-kw:#d8a3ff; --rd-fn:#8ebaff; --rd-str:#83d7aa; --rd-meta:#ffbc75;
    --rd-type:#70d3e6; --rd-val:#ffa382; --rd-sel:#193a35; --rd-green:#89dfba; --rd-hover:#202b3a}}
  :root[data-appearance="dark"] dialog.cc-preview[open]{--rd-ink:#d9e2f1; --rd-line:#334053; --rd-paper:#151b25;
    --rd-dim:#91a1b8; --rd-bar:#1a222e; --rd-kw:#d8a3ff; --rd-fn:#8ebaff; --rd-str:#83d7aa; --rd-meta:#ffbc75;
    --rd-type:#70d3e6; --rd-val:#ffa382; --rd-sel:#193a35; --rd-green:#89dfba; --rd-hover:#202b3a}
  .cc-preview header {flex:none;gap:4px;padding:4px 8px 4px 14px;border-color:var(--rd-line);background:var(--rd-bar)}
  .cc-preview header div {display:flex;align-items:center;gap:8px}
  .cc-preview header button.rd-name {display:flex;min-width:0;flex:0 1 auto;height:auto;min-height:32px;gap:0;padding:0;
    text-align:left;direction:ltr;font:500 14px/20px 'Segoe UI',sans-serif;unicode-bidi:isolate}
  .cc-preview .rd-prefix {overflow:hidden;text-overflow:ellipsis;white-space:nowrap;min-width:0}
  .cc-preview .rd-tail {flex:none;white-space:nowrap}
  .cc-preview header button.rd-name[aria-expanded=true] {display:block;white-space:normal;overflow-wrap:anywhere}
  .cc-preview .rd-name[aria-expanded=true] span {display:inline;white-space:normal;overflow:visible}
  .cc-preview header button.rd-name:hover {text-decoration:underline;background:none}
  .cc-preview header button:focus-visible {outline:2px solid var(--rd-green);outline-offset:-1px}
  .cc-preview header button svg {width:18px;height:18px;pointer-events:none;stroke:currentColor;fill:none;stroke-width:1.55;stroke-linecap:round;stroke-linejoin:round}
  .cc-preview header button:not(.rd-name){display:grid;place-items:center;width:32px;padding:0}
  .cc-preview header small {flex:none;white-space:nowrap;margin:0;font-size:12px;color:var(--rd-dim)}
  .cc-preview header button {flex:none;width:auto;height:32px;padding:0 9px;border:0;border-radius:3px;background:none;font-size:13px}
  .cc-preview header button:hover {background:var(--rd-line)}
  .cc-preview header button[aria-pressed=true]{color:var(--rd-green);background:var(--rd-sel);box-shadow:inset 0 -2px var(--rd-green)}
  .cc-preview pre.rd-code {--gutter:39px;--gap:11px;min-height:0;min-width:0;max-height:none;border-radius:0;position:relative;padding:10px 0;
    color:var(--rd-ink);background:var(--rd-paper);font:15px/21px Consolas,'Cascadia Mono','Microsoft YaHei',monospace;
    font-variant-ligatures:none;tab-size:4;white-space:pre;word-break:normal;overflow-wrap:normal;user-select:text;scrollbar-width:thin}
  .cc-preview pre.rd-code:not(:has(.rd-sheet)){padding-inline:18px}
  .cc-preview .rd-sheet {display:block;width:max-content;min-width:100%}
  .cc-preview .rd-line {display:flex;align-items:stretch;min-height:1lh}
  .cc-preview .rd-line::before {content:attr(data-number);position:sticky;left:0;z-index:1;box-sizing:border-box;flex:none;
    width:var(--gutter);text-align:right;padding-right:7px;user-select:none;color:var(--rd-dim);font-size:13px;line-height:inherit;
    background:var(--rd-paper);border-right:1px solid var(--rd-line)}
  .cc-preview .rd-body {position:relative;display:block;flex:1;min-width:0;margin:0 var(--gap);unicode-bidi:isolate}
  .cc-preview .rd-body::before {content:'';pointer-events:none;position:absolute;inset:0 auto 0 0;width:min(100%,var(--indent));
    background:repeating-linear-gradient(90deg,var(--rd-line) 0 1px, transparent 1px 4ch)}
  .cc-preview .rd-code.rd-soft {white-space:pre-wrap;overflow-wrap:anywhere}
  .cc-preview .rd-soft .rd-sheet{width:100%}
  .cc-preview .rd-soft .rd-body{--hang:min(25%,var(--indent));padding-left:var(--hang);text-indent:calc(-1 * var(--hang))}
  .cc-preview .rd-soft .rd-body::before{width:var(--hang)}
  .cc-preview .rd-line:hover {background:var(--rd-hover)}
  .cc-preview .rd-line:hover::before {color:var(--rd-green);background:var(--rd-sel)}
  .cc-preview .rd-kw {color:var(--rd-kw)} .cc-preview .rd-str {color:var(--rd-str)}
  .cc-preview .rd-fn {color:var(--rd-fn)} .cc-preview .rd-type {color:var(--rd-type)}
  .cc-preview .rd-note {color:var(--rd-dim);font-style:normal} .cc-preview .rd-val {color:var(--rd-val)}
  .cc-preview .rd-meta {color:var(--rd-meta)} .cc-preview .rd-attr {color:var(--rd-fn)}
  @media(max-width:760px){dialog.cc-preview[open]{width:100vw}
    .cc-preview header{padding:2px 5px 2px 10px;gap:1px}
    .cc-preview header button:not(.rd-name){height:40px;width:40px}.cc-preview header button.rd-name{min-height:40px}
    .cc-preview pre.rd-code{--gutter:34px;--gap:8px;font-size:14px;line-height:21px;padding-block:9px}
    .cc-preview .rd-line::before{padding-right:6px;font-size:12px}}
`;
