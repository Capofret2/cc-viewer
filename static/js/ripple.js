// 点按水波：点按钮时从按下的那一点扩散出一个灰色圆，铺满整颗按钮后淡出，代替点完留着的一层灰底。
// 整页统一挂在捕获阶段，按钮、当按钮用的元素（role="button"）都算，以后新加的按钮自动就有（同 app.js 的振动）。
//
// 点完留灰底是手机上的 :hover 一直挂着（点过的元素算「指着」，直到点了别处），样式表里一百多条悬停规则大多没限定在有鼠标的设备上。
// 这里统一把只换颜色、底色、边色、阴影的悬停写法改成「最近一次是鼠标指的才生效」（前面套上 :where(html:not(.tap-touch))，不改优先级）：
// 手指一按下 <html> 挂上 tap-touch，鼠标一动就摘掉。不看设备报不报自己能悬停（hover: none）：有的手机、平板接了键鼠的、
// 浏览器开了桌面版网页时报的不准，按实际用的是手指还是鼠标才靠得住。
// 不用一条条去改样式表，以后新加的也自动跟上；悬停时显示、藏起、挪位置的（比如会话行指上去露出「⋯」）照旧，那些是功能不是打底。
// 「:not(:hover)」这种写的是没指着时的样子，不动。

const NO_RIPPLE = '.voice, .switch, :disabled, [aria-disabled="true"]';   // 语音键按住说话有自己的按下样子；拨动开关有自己的滑块动画
// 边框整个都算（底部小标签指上去写的是 border: none，展开成宽度、样式几项）；透明度不算，指上去才露出来的按钮靠它
const TINT = /^(background|border|color|box-shadow|filter|fill|stroke|text-decoration|outline|--)/;
const GROW_MS = 320, FADE_MS = 260, TOUCH_WAIT = 90, QUIT_MS = 120, TAP_SLOP = 10;

// 按顶层逗号拆选择器列表（:is(a, b) 里的逗号不拆）
function splitSel(s) {
  const out = [];
  let depth = 0, at = 0;
  for (let i = 0; i < s.length; i++) {
    const c = s[i];
    if (c === '(') depth++;
    else if (c === ')') depth--;
    else if (c === ',' && !depth) { out.push(s.slice(at, i).trim()); at = i + 1; }
  }
  out.push(s.slice(at).trim());
  return out;
}
// 去掉 :not(...) 以后还写着 :hover 的才是「指着时」
const hovers = sel => /:hover/.test(sel.replace(/:not\((?:[^()]|\([^()]*\))*\)/g, ''));
const onlyTint = rule => [...rule.style].every(p => TINT.test(p));
const GATE = ':where(html:not(.tap-touch))';
// 以 html、:root 开头的（比如 html.dark .x:hover）把条件接在开头那一段上，别的在前面加一层祖先
function gate(sel) {
  const m = /^(html|:root)([^\s>+~]*)/.exec(sel);
  if (m) return m[0] + ':where(:not(.tap-touch))' + sel.slice(m[0].length);
  return `${GATE} ${sel}`;
}
function gateTintHover(rules) {
  for (const r of rules) {
    if (r.cssRules && !(r instanceof CSSStyleRule)) { gateTintHover(r.cssRules); continue; }
    if (!(r instanceof CSSStyleRule) || !r.selectorText.includes(':hover') || r.selectorText.includes('tap-touch') || !onlyTint(r)) continue;
    const sels = splitSel(r.selectorText);
    if (!sels.some(hovers)) continue;
    r.selectorText = sels.map(s => hovers(s) ? gate(s) : s).join(', ');
  }
}
function gateSheets() {
  for (const sh of document.styleSheets) {
    let rules;
    try { rules = sh.cssRules; } catch { continue; }   // 别的源的样式表（CDN）读不了规则，本来也不是我们的悬停写法
    gateTintHover(rules);
  }
}
const root = document.documentElement;
root.classList.toggle('tap-touch', matchMedia('(hover: none)').matches);   // 还没碰过屏幕时先按设备报的猜
document.addEventListener('pointerdown', e => root.classList.toggle('tap-touch', e.pointerType === 'touch'), true);
document.addEventListener('pointermove', e => e.pointerType === 'mouse' && root.classList.remove('tap-touch'), { capture: true, passive: true });
if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', gateSheets, { once: true });
else gateSheets();
// 后来插进来、后加载完的 <link>/<style> 也要改：<link> 加载完会触发 load（不冒泡，捕获阶段收得到），<style> 插进来当场就有规则
document.addEventListener('load', e => { if (e.target.matches?.('link[rel="stylesheet"]')) gateSheets(); }, true);
new MutationObserver(ms => ms.some(m => [...m.addedNodes].some(n => n.nodeName === 'STYLE')) && gateSheets())
  .observe(document.head, { childList: true });

// 水波不插进按钮：画在整页最上面单独的一层（.tap-ripple-layer）里，每帧贴着按钮现在的位置、大小和圆角。
// 插进按钮的话，放着的那半秒多里按钮里的 :last-child、:nth-last-child、:only-child、:empty、相邻选择器都会落到它身上，
// 也会多算进 children（比如账号卡片的一行里靠「最后一格」藏起来的格子会闪出来）。
// 不在按钮里，就得自己做按钮里本来白给的几样：跟着按钮挪（侧边栏收起、卡片缩放），按外面裁切按钮的那几层裁掉（滚动区、卡片圆角），
// 透明度乘上按钮和各层祖先的（菜单淡出时跟着淡），按钮被摘掉、藏起来或者被盖住（点开的卡片、长按菜单压在按下的地方）就不画
let layer = null;
function rippleLayer() {
  if (!layer?.isConnected) {
    layer = document.createElement('div');
    layer.className = 'tap-ripple-layer';
    layer.setAttribute('aria-hidden', 'true');
    document.body.appendChild(layer);
  }
  return layer;
}
// 按钮此刻在屏幕上的样子：位置、透明度、被外面几层裁到哪；看不见了是 null。px、py 是按下的点相对按钮左上角的位置，用来看有没有被盖住
function where(el, px, py) {
  if (!el.isConnected) return null;
  const r = el.getBoundingClientRect();
  if (!r.width || !r.height || getComputedStyle(el).visibility === 'hidden') return null;
  let op = 1, cl = -Infinity, ct = -Infinity, cr = Infinity, cb = Infinity;
  for (let n = el; n && n !== document.documentElement; n = n.parentElement) {
    const cs = getComputedStyle(n);
    op *= +cs.opacity;
    if (n !== el && (cs.overflowX !== 'visible' || cs.overflowY !== 'visible')) {
      const a = n.getBoundingClientRect();
      cl = Math.max(cl, a.left); ct = Math.max(ct, a.top); cr = Math.min(cr, a.right); cb = Math.min(cb, a.bottom);
    }
  }
  if (op <= 0) return null;
  const hit = document.elementFromPoint(r.left + Math.min(px, r.width - 1), r.top + Math.min(py, r.height - 1));
  if (hit && !el.contains(hit) && !hit.contains(el)) return null;
  return { r, op, clip: [ct - r.top, r.right - cr, r.bottom - cb, cl - r.left].map(v => Math.max(0, v)) };
}
function ripple(el, x, y) {
  const r = el.getBoundingClientRect();
  if (!r.width || !r.height) return;
  const px = x - r.left, py = y - r.top;
  const box = document.createElement('span');
  box.className = 'tap-ripple';
  box.style.borderRadius = getComputedStyle(el).borderRadius;
  const dot = document.createElement('i');
  const dx = Math.max(px, r.width - px), dy = Math.max(py, r.height - py);
  const d = 2 * Math.hypot(dx, dy);   // 圆心到最远的角就是半径，铺满整颗按钮
  Object.assign(dot.style, { width: `${d}px`, height: `${d}px`, left: `${px - d / 2}px`, top: `${py - d / 2}px` });
  box.appendChild(dot);
  let live = true;
  const place = () => {
    if (!live) return;
    const w = where(el, px, py);
    if (!w) box.style.visibility = 'hidden';
    else Object.assign(box.style, { visibility: '', left: `${w.r.left}px`, top: `${w.r.top}px`, width: `${w.r.width}px`, height: `${w.r.height}px`,
                                    opacity: w.op, clipPath: w.clip.some(Boolean) ? `inset(${w.clip.map(v => `${v}px`).join(' ')})` : '' });
    requestAnimationFrame(place);
  };
  place();
  rippleLayer().appendChild(box);
  const done = () => { live = false; box.remove(); };
  let quitting = false;
  const grow = dot.animate([{ transform: 'scale(0)' }, { transform: 'scale(1)' }], { duration: GROW_MS, easing: 'cubic-bezier(0.2, 0.6, 0.35, 1)', fill: 'forwards' });
  grow.finished.then(() => quitting || dot.animate([{ opacity: 1 }, { opacity: 0 }], { duration: FADE_MS, easing: 'ease-out', fill: 'forwards' }).finished.then(done, done),
    () => quitting || done());
  // 放出来以后手指拖起来了（这一下是在滑列表，不是点）：用很短的时间淡掉，不再放完整个半秒多，也就不再每帧去量按钮和各层祖先
  return () => {
    if (!live || quitting) return;
    quitting = true;
    dot.animate([{ opacity: getComputedStyle(dot).opacity }, { opacity: 0 }], { duration: QUIT_MS, easing: 'ease-out', fill: 'forwards' }).finished.then(done, done);
  };
}

// 手指按下先等一小会儿：在按钮上起手滑动列表时浏览器会发 pointercancel，那种不是点，不放水波（不然侧边栏一滑满屏闪灰圈）。
// 等的这会儿内抬手了就当场放；鼠标、触控笔按下就放。
// 由脚本接管手指拖动的列表（挂着价签的账号表，acct-ptags.js）浏览器自己不滚，也就不发 pointercancel：
// 所以手指挪出 TAP_SLOP、或者按下的按钮所在的滚动区滚起来了，也算在滑动，没放的不放，已经放了的提前淡掉
const wait = new Map(), held = new Map();   // pointerId → 还在等着放的 / 已经放了、手指还按着的
const slide = id => {
  const w = wait.get(id);
  if (w) { clearTimeout(w.t); wait.delete(id); }
  held.get(id)?.quit();
  held.delete(id);
};
document.addEventListener('pointerdown', e => {
  if (e.button) return;
  const el = e.target.closest?.('button, [role="button"]');
  if (!el || el.matches(NO_RIPPLE)) return;
  if (matchMedia('(prefers-reduced-motion: reduce)').matches) return;
  const touch = e.pointerType === 'touch', at = { el, x: e.clientX, y: e.clientY };
  const go = () => {
    wait.delete(e.pointerId);
    const quit = ripple(el, e.clientX, e.clientY);
    if (touch && quit) held.set(e.pointerId, { ...at, quit });
  };
  if (!touch) return go();
  wait.set(e.pointerId, { ...at, go, t: setTimeout(go, TOUCH_WAIT) });
}, true);
document.addEventListener('pointermove', e => {
  const w = e.pointerType === 'touch' && (wait.get(e.pointerId) || held.get(e.pointerId));
  if (w && Math.hypot(e.clientX - w.x, e.clientY - w.y) > TAP_SLOP) slide(e.pointerId);
}, { capture: true, passive: true });
document.addEventListener('pointerup', e => {
  const w = wait.get(e.pointerId);
  if (w) { clearTimeout(w.t); w.go(); }
  held.delete(e.pointerId);   // 抬手了：已经放出来的照常放完
}, true);
document.addEventListener('pointercancel', e => slide(e.pointerId), true);
// 按着的按钮所在的滚动区滚了（脚本设 scrollTop 也会发 scroll）也算滑动；整页滚的 target 是 document
document.addEventListener('scroll', e => {
  if (!wait.size && !held.size) return;
  const box = e.target === document ? document.documentElement : e.target;
  for (const [id, w] of [...wait, ...held]) if (box.contains?.(w.el)) slide(id);
}, { capture: true, passive: true });
