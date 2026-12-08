// 对话区里由内容带来的高度、位置变化不一下跳过去：边写边出的草稿长高、新来的行、工具卡片加进气泡、一步收成一行、状态块进出、
// 发送中那颗和草稿换成正式气泡。行的高度像弹簧一样从原来的长到新的，被挤动的行从原处滑到新位置；停在底部跟着最新内容时，
// 每一帧改完高度再把滚动位置贴到底（minimap.js 登记的 glue）：旧内容平滑地往上走，底下的状态块不动，
// 不会一会儿带着进度条被顶下去、一会儿顶着正文往上蹿。
// 高度、位移都在同一个 requestAnimationFrame 里推进：先改完全部高度和位移，最后贴底，同一帧里不差一拍。
// 弹簧是临界阻尼的：不回弹；走到一半又变了（又长了一行）从眼下的位置和速度接着走，连续出字时是一条顺滑的线，不会一顿一顿。
// 一条祖孙链上只让最外面那个弹：外面的行在弹时里面的部分变了，改外面的目标；外面的要开始弹时，里面在弹的放开、交给外面裁。
// 动画期间元素带着行内的 height 和 overflow-y: clip，不用类名：Vue 改 :class 时整个换掉 className，加上去的类会被冲掉。
// 只管内容带来的变化（minimap.js 的 watch 看推送、草稿、状态块这些），用户点开、收起有自己的动画（item-row.js 的 growBubble、growProc）。
// 设了减少动画的一律不动，直接是新的样子（照旧由 minimap.js 的 scrollToEnd 跟到底）
const W = 20;                // 弹簧的角频率：约 0.3 秒走完九成八
const BAND = 240;            // 只管视口上下各这么多像素以内的行：更远的变了看不见，动不动都一样
const heights = new Map();   // 元素 → { x 眼下画的高度, v 速度, to 目标高度, done 弹到了以后调, out 离场的（弹到 0 不放开，直接交还） }
const moves = new Map();     // 元素 → { x 眼下的位移, v 速度 }，目标都是 0
const rolls = new Set();     // 卷上去的帘子（rollUp）：{ x 眼下露着的总高, v 速度, rows: [{ el, off 离块顶多远, h 原高 }], done }
const leaving = new WeakSet();
let raf = 0, last = 0, glue = null;

export const reduced = () => matchMedia('(prefers-reduced-motion: reduce)').matches;
// minimap.js 登记：停在底部、开着「跟随最新」时把滚动位置贴到底，用户自己往上翻了就不贴
export const setGlue = fn => { glue = fn; };

// 临界阻尼弹簧的解析解：dt 再大也不发散（标签页卡了一下不会飞出去）
function step(s, to, dt) {
  const d = s.x - to, b = s.v + W * d, e = Math.exp(-W * dt);
  s.x = to + (d + b * dt) * e;
  s.v = (s.v - W * b * dt) * e;
  return Math.abs(s.x - to) < 0.4 && Math.abs(s.v) < 8;
}
function frame(now) {
  const dt = Math.min(0.05, Math.max(0.001, (now - last) / 1000));
  last = now;
  try {
    for (const [el, s] of heights) {
      if (!el.isConnected) { heights.delete(el); s.done?.(); continue; }
      if (!step(s, s.to, dt)) { el.style.height = `${Math.max(0, s.x)}px`; continue; }
      if (s.out) { heights.delete(el); s.done?.(); }   // 离场的停在 0 高交还，Vue 随即拿掉
      else { release(el); s.done?.(); }
    }
    for (const [el, s] of moves) {
      if (!el.isConnected || step(s, 0, dt)) { moves.delete(el); el.style.transform = ''; }
      else el.style.transform = `translateY(${s.x}px)`;
    }
    for (const s of rolls) {
      const fin = step(s, 0, dt);
      for (const r of s.rows) {
        const h = fin ? 0 : Math.min(r.h, Math.max(0, s.x - r.off));
        r.el.style.height = `${h}px`;
        r.el.style.opacity = r.h > 0 ? `${Math.min(1, h / r.h)}` : '0';
      }
      if (fin) { rolls.delete(s); s.done(); }
    }
    glue?.();
  } finally {   // 哪一步抛了错也照样排下一帧：循环断了，所有在弹的都会停在半路
    raf = heights.size || moves.size || rolls.size ? requestAnimationFrame(frame) : 0;
  }
}
function run() {
  if (raf) return;
  last = performance.now();
  raf = requestAnimationFrame(frame);
}
function release(el) {
  heights.delete(el);
  el.style.height = '';
  el.style.overflowY = '';
}
// 不定高时有多高（overflow-y: clip 照旧留着，不影响自然高度）
function naturalOf(el) {
  const h = el.style.height;
  el.style.height = '';
  const n = el.getBoundingClientRect().height;
  el.style.height = h;
  return n;
}
function retarget(el) {
  const s = heights.get(el);
  if (!s) return;
  s.to = naturalOf(el);
  run();
}
// 往上找正在弹的行（到 .log-body 为止）
function outer(el) {
  for (let p = el.parentElement; p && !p.classList.contains('log-body'); p = p.parentElement) if (heights.has(p)) return p;
  return null;
}
const hasInner = el => [...heights.keys()].some(d => d !== el && el.contains(d));

// el 的高度从 from 弹到 to；已经在弹的从眼下的位置、速度接着走，只换目标。里面在弹的放开（外面接手），这时目标照放开以后重新量（离场的照旧是 0）
export function growTo(el, from, to, done) {
  if (reduced()) return false;
  let freed = false;
  for (const d of [...heights.keys()]) if (d !== el && el.contains(d)) { release(d); freed = true; }
  let s = heights.get(el);
  if (!s) {
    heights.set(el, s = { x: from, v: 0, to });
    el.style.overflowY = 'clip';
  } else s.to = to;
  if (freed && to) s.to = naturalOf(el);
  if (done) s.done = done;
  el.style.height = `${Math.max(0, s.x)}px`;
  run();
  return true;
}
// 从偏开 dy 的地方滑回原位（transform，不动排版）；已经在滑的接着加
export function nudge(el, dy) {
  if (Math.abs(dy) < 0.5 || reduced()) return;
  let s = moves.get(el);
  if (!s) moves.set(el, s = { x: 0, v: 0 });
  s.x += dy;
  el.style.transform = `translateY(${s.x}px)`;
  run();
}

// 里面的东西不经 Vue 变了高（markdown.js 画好示意图、小框报上高度）：fn 同步改界面，前后量一次所在的行。
// 祖先里有正在弹的，改它的目标；没有就让这一行从原高弹到新高。离视口远的不弹：看不见，弹起来还会一帧帧挪动眼前的内容
export function reflow(el, fn) {
  const row = el.closest('.log-body > *');
  if (!row || reduced()) return fn();
  const h0 = row.getBoundingClientRect().height;
  fn();
  for (let p = el; p && p !== row.parentElement; p = p.parentElement) if (heights.has(p)) return retarget(p);
  const r = row.getBoundingClientRect(), box = row.closest('.log')?.getBoundingClientRect();
  if (Math.abs(r.height - h0) > 0.5 && box && r.bottom > box.top - BAND && r.top < box.bottom + BAND) growTo(row, h0, r.height);
}

// 零头补到的格：既是整 CSS 像素、又是整物理像素的最短长度。实测 Chromium 的滚动位置停在物理像素上，Firefox 停在整 CSS 像素上，
// 两种都整除才都吸得住：缩放 100%、200% 是 1px，150% 是 2px，125%、175% 是 4px。5px 以内凑不出的只按物理像素（Chromium 照样吸住）：
// 补在顶上的这截翻到最顶上才看得见，不让它太高
function grid() {
  const d = devicePixelRatio;
  for (let q = 1; q <= 5; q++) if (Math.abs(d * q - Math.round(d * q)) < 0.01) return q;
  return 1 / d;
}
// 贴底之前把 .log-body 补到整像素格上（minimap.js 的每帧贴底和 scrollToEnd 调）。正文是小数高度，滚动位置只能停在格上，
// 滚到底时差着不足一格的零头；零头随正文长高一直在变，底下的状态行、正在写的气泡底边、输入框就跟着上下跳 1px。
// 补齐以后零头不变，贴着底时底下的东西离视口底边永远一样远。补在 .log-body 顶上：贴着底时顶上看不见；
// 只在贴底时补，往上翻着看时不调，免得挪动眼前的内容。内容不满一屏不能滚、没有零头，补的拿掉
// 设过的补白原样记在这里：从 style.paddingTop 读回来只剩 6 位有效数字，差的那十万分之几一帧帧累积，
// 总高差出 0.01px 正好跨过取整的分界时照样跳 1 个物理像素（1.5 倍缩放实测）。写进样式时多给万分之一像素：
// Chromium 换成排版单位（1/64 物理像素）时截掉零头，浮点上差一丝就少一格，又是这 0.01px
const evened = new WeakMap();
// 排版单位（CSS 像素）：Chromium 是 1/64 物理像素，Firefox 是 1/60 CSS 像素。正文几千像素高时 getBoundingClientRect 只有单精度，
// 量出来差着万分之几（只读页面 6400px 高的会话实测），按单位取整回去才是排版里的真值。拿一个 0.3px 高的探针量，缩放变了重量
let unitAt = 0, unit = 0;
function layoutUnit() {
  if (unitAt === devicePixelRatio) return unit;
  const probe = document.createElement('div');
  probe.style.cssText = 'position: absolute; visibility: hidden; height: 0.3px';
  document.body.append(probe);
  const h = probe.getBoundingClientRect().height;
  probe.remove();
  unitAt = devicePixelRatio;
  const fits = n => Math.abs(h * n - Math.round(h * n)) < 1e-4;
  unit = fits(64 * unitAt) ? 1 / (64 * unitAt) : fits(60) ? 1 / 60 : 0;
  return unit;
}
export function evenOut(log) {
  const body = log.querySelector(':scope > .log-body');
  if (!body) return;
  const was = evened.get(body) || 0;
  let pad = 0;
  if (log.scrollHeight > log.clientHeight + 1) {
    const g = grid(), u = layoutUnit();
    let h = body.getBoundingClientRect().height - was;
    if (u) h = Math.round(h / u) * u;
    const r = h % g;
    pad = r > 0.002 && g - r > 0.002 ? g - r : 0;
  }
  if (pad === was) return;
  evened.set(body, pad);
  body.style.paddingTop = pad ? `${pad + 1e-4}px` : '';
}
// 视口附近的行（.log-body 的子元素）：在哪、多高、前一个是谁、里面有几段草稿。从末尾往上找，过了视口上沿就停。
// 往上翻得远、末尾离视口还隔着两屏以上：底下的变化看不见，整个不管（null）
function rowsNear(log) {
  const body = log?.querySelector(':scope > .log-body');
  if (!body) return null;
  const box = log.getBoundingClientRect(), kids = body.children, out = new Map();
  if (kids.length && kids[kids.length - 1].getBoundingClientRect().top > box.bottom + 2 * box.height) return null;
  for (let i = kids.length - 1; i >= 0; i--) {
    const el = kids[i], r = el.getBoundingClientRect();
    if (r.bottom < box.top - BAND) break;
    if (r.top > box.bottom + BAND) continue;
    out.set(el, { top: r.top, h: r.height, prev: el.previousElementSibling, drafts: el.querySelectorAll('.call-part.drafting').length });
  }
  return out;
}
// 挪了位置的行从原处滑过去。scroll0：改之前的滚动位置。滚动位置被别的代码跳了一大截（发话时从上面直接回到底部）不扶，只扶内容自己挪的
function slide(log, rows, scroll0) {
  const s2 = log.scrollTop, visual = Math.abs(s2 - scroll0) < log.clientHeight / 2;
  for (const [el, o] of rows) {
    if (!el.isConnected) continue;
    const top = el.getBoundingClientRect().top, d = visual ? o.top - top : o.top + scroll0 - (top + s2);
    if (Math.abs(d) < log.clientHeight) nudge(el, d);
  }
}

// 同步改一下界面（fn），前后各量一次视口附近的行，挪了的从原处滑过去：拿掉离场的元素时外边距的合并会变一点
export function settle(log, fn) {
  const rows = log && !reduced() ? rowsNear(log) : null, top = log?.scrollTop;
  fn();
  if (!rows) return;
  glue?.();
  slide(log, rows, top);
}

// 离场（<transition> 的 leave 钩子）：淡出，高度弹到 0，再交还 done 让 Vue 拿掉
export function leave(el, done) {
  if (reduced() || !el.isConnected) return done();
  leaving.add(el);
  const log = el.closest('.log');
  el.animate([{ opacity: 1 }, { opacity: 0 }], { duration: 160, easing: 'ease-in', fill: 'forwards' });
  growTo(el, el.getBoundingClientRect().height, 0, () => settle(log, done));
  heights.get(el).out = true;
}

// 一整块行从下往上卷起来（这一轮停下、过程自动收起时，item-row.js 的 closing）：els 从上到下排，露着的总高从整块的高弹到 0，
// 下面的行先收到 0、再轮到上面的，收着的那一截跟着淡掉；后面的行跟着往上走，停在底部时上面的内容往下落（每帧贴底）。
// 卷完调 commit（真收起，Vue 拿掉这几行），拿掉那一下外边距的合并、汇报换了样子带来的一点高度差照 after 弹过去
export function rollUp(els, commit) {
  const log = els[0]?.closest('.log');
  if (reduced() || !log) return commit();
  const top = els[0].getBoundingClientRect().top;
  const rows = els.map(el => { const r = el.getBoundingClientRect(); return { el, off: r.top - top, h: r.height }; });
  const last = rows[rows.length - 1];
  for (const { el } of rows) {
    leaving.add(el);
    if (heights.has(el)) release(el);
    el.style.overflowY = 'clip';
  }
  rolls.add({ x: last.off + last.h, v: 0, rows, done: () => {
    const s = snap(log, true);
    commit();
    Vue.nextTick(() => {
      // 照理都拿掉了；万一还留着（又接着回复、又展开了），恢复原样，别停在 0 高看不见
      for (const { el } of rows) if (el.isConnected) {
        leaving.delete(el);
        Object.assign(el.style, { height: '', opacity: '', overflowY: '' });
      }
      after(log, s);
    });
  } });
  run();
}

// Vue 改界面之前（minimap.js 里 flush: 'pre' 的 watch）记下视口附近的行；following：此刻停在底部、跟着最新内容
export function snap(log, following) {
  if (!log || reduced()) return null;
  const rows = rowsNear(log);
  // all：改之前就有的全部行。滚动位置变了、原来在视口附近之外的行挪了进来，不能当成新来的从 0 长出来
  return rows && { rows, all: new Set(log.querySelector(':scope > .log-body').children), following, top: log.scrollTop };
}
const FADED = { drafting: 0.8, sending: 0.55 };   // 草稿、发送中那颗淡着画（样式里 .row.drafting、.row.sending 的透明度）
// 改完以后（nextTick）：高度变了的从原来的弹到新的，新来的从 0 长出来、淡入；
// 换掉草稿、发送中那颗的正式气泡从它们原来的高度接着长、不淡入，只从淡色亮回来。最后贴底、把挪了的行滑过去
export function after(log, s) {
  if (!s || !log?.isConnected || reduced()) return;
  const now = rowsNear(log);
  if (!now) return;
  const gone = [...s.rows].filter(([el]) => !el.isConnected);
  const plan = [];
  for (const [el, n] of now) {
    if (leaving.has(el) || hasInner(el)) continue;   // 正在离场的、里面的草稿自己在长的不管
    if (heights.has(el)) { plan.push({ el, again: true }); continue; }
    const old = s.rows.get(el);
    if (old) { if (Math.abs(n.h - old.h) > 0.5) plan.push({ el, from: old.h, to: n.h }); continue; }
    if (s.all.has(el)) continue;   // 原来就有、只是挪进了视口附近
    // 草稿行按回复编号认（正式的请求气泡行上也写着 data-mid；换的时候前后可能多出标题栏、「收起工作过程」，挨着谁靠不住），
    // 发送中那颗认紧挨着同一行的用户的话
    const ph = gone.find(([g, o]) => !o.used && (g.classList.contains('drafting') ? !!g.dataset.mid && g.dataset.mid === el.dataset.mid
      : g.classList.contains('sending') && el.classList.contains('k-user') && o.prev === n.prev));
    if (ph) {
      ph[1].used = true;
      plan.push({ el, from: ph[1].h, to: n.h, faded: FADED[ph[0].classList.contains('drafting') ? 'drafting' : 'sending'] });
    } else plan.push({ el, from: 0, to: n.h, fresh: true });
  }
  // 一下子变得太多（断线重连补了一大段）：直接是新的样子，几屏内容飞过去没有意义
  if (plan.reduce((t, p) => t + (p.again ? 0 : Math.abs(p.to - p.from)), 0) > log.clientHeight * 1.5) return;
  for (const p of plan) {
    if (p.again) { retarget(p.el); continue; }
    growTo(p.el, p.from, p.to);
    // 状态块、发送中那颗有自己的入场动画（样式里的 fade-in、rise-in），不再叠一层淡入
    if (p.fresh && !p.el.matches('.working, .sending')) p.el.animate([{ opacity: 0 }, { opacity: 1 }], { duration: 220, easing: 'ease-out' });
    if (p.faded) {
      // 草稿挪进了这个气泡、还没写完的（思考那一行晚到）：还在写的那段照旧淡着，只把头部、已经写进记录的段从淡色亮回来
      const b = p.el.querySelector(':scope > .bubble');
      const lit = !b ? [] : b.querySelector('.call-part.drafting') ? [...b.querySelectorAll(':scope > small, :scope > .fold-body > .call-part:not(.drafting)')] : [b];
      for (const e of lit) e.animate([{ opacity: p.faded }, { opacity: 1 }], { duration: 260, easing: 'ease-out' });
    }
  }
  // 草稿接在已有气泡里的（思考那一行先写进了记录）：落进记录后正式的那段字从草稿的淡色亮回来
  for (const [el, o] of s.rows) {
    if (!o.drafts || !el.isConnected) continue;
    const n = o.drafts - el.querySelectorAll('.call-part.drafting').length;
    if (n > 0) [...el.querySelectorAll('.call-part.p-text:not(.drafting)')].slice(-n)
      .forEach(p => p.animate([{ opacity: FADED.drafting }, { opacity: 1 }], { duration: 260, easing: 'ease-out' }));
  }
  if (s.following) glue?.();
  slide(log, s.rows, s.top);
}

// v-grow="内容的版本"：边写边出的草稿换了内容（版本变了）时，高度不跟着一下跳上去，从原来的高度弹到新的。
// 改界面前（beforeUpdate）先把高度定在眼下的值，里面换了字也撑不开；改完（updated，里面的 v-md 已经画好）量出新的自然高度弹过去。
// 外面的行正在弹（刚进来、刚换成正式气泡）就不自己弹，改外面的目标。
// 不写 unmounted：Vue 在离场动画开始时就调它，那时删掉弹簧，离场的行就停在原高、永远交不回去；拿掉了的元素由 frame 自己清
export const vGrow = {
  beforeUpdate(el, { value, oldValue }) {
    if (value === oldValue || reduced() || heights.has(el) || outer(el)) return;
    const h = el.getBoundingClientRect().height;
    heights.set(el, { x: h, v: 0, to: h });
    el.style.overflowY = 'clip';
    // 多给万分之一像素：照原值写回去，Chromium 换成排版单位时截掉零头会少一格（1/64 物理像素）。
    // 这次改界面排在当帧贴底之后时，少的这一格来不及补齐就画出来，底下的东西跳 1 个物理像素（evenOut）
    el.style.height = `${h + 1e-4}px`;
    run();
  },
  updated(el, { value, oldValue }) {
    if (value === oldValue || reduced()) return;
    const o = outer(el);
    if (!o) return retarget(el);
    if (heights.has(el)) release(el);
    retarget(o);
  },
};
