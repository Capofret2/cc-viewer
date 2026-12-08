// 正文里的图片点开看大图（点击查看、能缩放、能保存，按钮只用图标）。
// 认这几种图：Claude 回复里引用的服务器图片（.md img）、用户气泡里贴的图、工具结果里点开的图（.shot img）、
// 示意图（svg 本来就画成图片；mermaid 是内联的 svg，序列化成图片再看），以及输入框里粘贴、拖进来还没发出去的预览图。
// 导入时自己挂到整页上，app.js 把 imgView 登记进返回键的层。
// 打开：图从正文里原来的位置放大飞到窗口正中，底下铺一层页面底色的磨砂，按钮那排从下面浮上来；关掉时飞回原位，
// 原位已经不在窗口里了（滚走了、换了标签页）就原地缩小淡出。缩放：滚轮、触摸板捏合、双指、双击、按钮；放大以后拖着挪，挪不出边。
// 缩放改的是图的宽高（只有这一个元素重排），不用 transform: scale：位图被 scale 放大时浏览器按原尺寸栅格化再拉伸，会糊。
// 位置用 transform 写（transform-origin 在左上角），开合的飞行动画也只动 transform
const { reactive } = Vue;
import { say, fail } from './util.js';
import { downloadPath } from './markdown.js';

export const imgView = reactive({ open: false });

// 吃什么页（eat.js）的照片也点开看大图：页面上画的是小图，data-big 给大图地址
// 输入框里还没发出去的图（index.html 的 .attachs）：小图是方形裁切的，点开看整张
const PICK = '.log :is(.md, .fold-body, .shot, .viz-view) img, .log .row.sending .bubble img, .log .viz-view > svg, .eat-page img.eat-zoom, form.composer .attach img';
const MS = 260, EASE = 'cubic-bezier(0.2, 0.7, 0.2, 1)';
const MIN = 0.5, MAX = 12;   // 缩放倍数相对「整张放进窗口」那一档
const still = () => matchMedia('(prefers-reduced-motion: reduce)').matches;
const NO_SHADOW = '0 8px 32px rgb(0 0 0 / 0)';   // 和 style.css 里 .iv-pic 的阴影同形、全透明，开合时阴影从这里淡入、淡回这里

const ICON = {
  out: '<circle cx="11" cy="11" r="7"/><path d="m20 20-4-4M8 11h6"/>',
  in: '<circle cx="11" cy="11" r="7"/><path d="m20 20-4-4M8 11h6M11 8v6"/>',
  fit: '<path d="M4 9V5h4M16 4h4v4M20 15v4h-4M8 20H4v-4"/>',
  save: '<path d="M12 4v11M7 10l5 5 5-5M5 20h14"/>',
  close: '<path d="M6 6l12 12M18 6 6 18"/>',
};
const LABEL = { out: '缩小', in: '放大', fit: '适应窗口', save: '保存图片', close: '关闭' };
const btn = k => `<button type="button" class="iv-btn${k === 'close' ? ' iv-close' : ''}" data-act="${k}" aria-label="${LABEL[k]}">`
  + `<svg viewBox="0 0 24 24">${ICON[k]}</svg></button>`;
const EXT = { 'image/png': 'png', 'image/jpeg': 'jpg', 'image/gif': 'gif', 'image/webp': 'webp', 'image/svg+xml': 'svg', 'image/avif': 'avif' };

let st = null, root = null, pic = null;

document.addEventListener('click', e => {
  if (st || e.button || e.defaultPrevented) return;
  const el = e.target.closest?.(PICK);
  if (!el || el.closest('.bubble.folded')) return;   // 收着的气泡点一下是展开（item-row.js 的 onBubbleClick 已经拦了，这里再保险一次）
  const src = srcOf(el);
  if (!src) return;   // 还没取到、取不到的图不开
  e.preventDefault();
  open(el, src);
});

// 能看的图的地址；mermaid 的内联 svg 补上宽高和命名空间序列化成图片
function srcOf(el) {
  if (el.tagName === 'IMG') return el.complete && el.naturalWidth ? el.dataset.big || el.currentSrc || el.src : '';
  const r = contentRect(el);
  if (!r.width) return '';
  const c = el.cloneNode(true);
  c.setAttribute('xmlns', 'http://www.w3.org/2000/svg');
  c.setAttribute('width', r.width);
  c.setAttribute('height', r.height);
  c.style.maxWidth = '';
  return 'data:image/svg+xml;charset=utf-8,' + encodeURIComponent(new XMLSerializer().serializeToString(c));
}
// 原位那张图在窗口上画图的那块（去掉内边距和框线）：示意图四周垫着 12px 白边（style.css 的 .viz-view > img），
// 拿外框当图的宽高比，大图上下会多出两条透明空带、阴影画在空带外面，看着像顶上多一条细边；起飞、落回也对准这块
function contentRect(el) {
  const r = el.getBoundingClientRect(), cs = getComputedStyle(el), px = k => parseFloat(cs[k]) || 0;
  const l = px('paddingLeft') + px('borderLeftWidth'), t = px('paddingTop') + px('borderTopWidth');
  const w = Math.max(0, r.width - l - px('paddingRight') - px('borderRightWidth'));
  const h = Math.max(0, r.height - t - px('paddingBottom') - px('borderBottomWidth'));
  return { left: r.left + l, top: r.top + t, right: r.left + l + w, bottom: r.top + t + h, width: w, height: h };
}

// 留给图的区域：上面让出关闭键，下面让出按钮那排
function area() {
  const vw = innerWidth, vh = innerHeight, side = vw < 600 ? 12 : 48, top = vw < 600 ? 60 : 72, bottom = 84;
  return { x: side, y: top, w: Math.max(40, vw - 2 * side), h: Math.max(40, vh - top - bottom) };
}
// 「放进窗口」那一档的尺寸：位图不超过原尺寸，矢量图（svg）铺满可用区域
function fitBase() {
  const a = area();
  let k = Math.min(a.w / st.nw, a.h / st.nh);
  if (!st.vector) k = Math.min(k, 1);
  st.bw = st.nw * k;
  st.bh = st.nh * k;
}
const size = () => [st.bw * st.s, st.bh * st.s];
// 比留给它的区域小的那一边居中；大的那一边边缘不许离开窗口边。
// 刚好铺满的那一边是按比例乘回来的，浮点误差会比区域多出一丁点（351.953125 × (360 / 351.953125) = 360.00000000000006），
// 当成「比区域大」就不居中、贴到窗口左边，右边空出两倍边距：比较时让出半个像素
const FIT_EPS = 0.5;
function clampPos() {
  const [w, h] = size(), a = area(), vw = innerWidth, vh = innerHeight;
  st.x = w <= a.w + FIT_EPS ? a.x + (a.w - w) / 2 : Math.min(Math.max(st.x, Math.min(0, vw - w)), Math.max(0, vw - w));
  st.y = h <= a.h + FIT_EPS ? a.y + (a.h - h) / 2 : Math.min(Math.max(st.y, Math.min(0, vh - h)), Math.max(0, vh - h));
}
const maxS = () => Math.max(MAX, st.nw / st.bw * 2);
function render() {
  const [w, h] = size();
  pic.style.width = `${w}px`;
  pic.style.height = `${h}px`;
  pic.style.transform = `translate(${st.x}px, ${st.y}px)`;
  root.classList.toggle('zoomed', w > innerWidth || h > innerHeight || st.s > 1.001);
  root.querySelector('[data-act="out"]').disabled = st.s <= MIN + 1e-3;
  root.querySelector('[data-act="in"]').disabled = st.s >= maxS() - 1e-3;
  root.querySelector('[data-act="fit"]').disabled = Math.abs(st.s - 1) < 1e-3;
}
// 以窗口上的 (cx, cy) 为中心缩放到 ns 倍：那一点下面的像素不动
function zoomAt(ns, cx, cy, ease = false) {
  ns = Math.min(Math.max(ns, MIN), maxS());
  const k = ns / st.s;
  st.x = cx - (cx - st.x) * k;
  st.y = cy - (cy - st.y) * k;
  st.s = ns;
  clampPos();
  glide(ease);
  render();
}
// 按钮、双击、捏合松手回弹这几下带过渡；拖、捏、滚轮跟手，不带
let glideTimer = 0;
function glide(on) {
  clearTimeout(glideTimer);
  pic.classList.toggle('ease', on && !still());
  if (on) glideTimer = setTimeout(() => pic?.classList.remove('ease'), MS);
}
const center = () => { const a = area(); return [a.x + a.w / 2, a.y + a.h / 2]; };
function toFit() {
  st.s = 1;
  clampPos();
  glide(true);
  render();
}
// 双击：放着整张时放大到原尺寸（至少两倍），已经放大了就回到整张
function toggleAt(cx, cy) {
  if (st.s > 1.001) toFit();
  else zoomAt(Math.max(2, st.nw / st.bw), cx, cy, true);
}

function open(el, src) {
  const r = contentRect(el);
  const vector = el.tagName !== 'IMG' || src.startsWith('data:image/svg') || /\.svg$/i.test(el.dataset.path || '');
  st = { el, src, vector, s: 1, x: 0, y: 0, nw: vector ? r.width : el.naturalWidth, nh: vector ? r.height : el.naturalHeight,
         name: el.dataset.path ? '' : el.closest('.viz') ? '示意图' : '图片', vis: el.style.visibility, closing: false };
  root = document.createElement('div');
  root.className = 'img-view';
  root.setAttribute('role', 'dialog');
  root.setAttribute('aria-modal', 'true');
  root.setAttribute('aria-label', '查看图片');
  root.innerHTML = `<div class="iv-shade"></div><img class="iv-pic" alt="" draggable="false">${btn('close')}`
    + `<div class="iv-bar">${['out', 'in', 'fit', 'save'].map(btn).join('')}</div>`;
  pic = root.querySelector('.iv-pic');
  pic.alt = el.getAttribute('alt') || '';
  fitBase();
  clampPos();
  render();
  root.style.visibility = 'hidden';   // 解码完再露出来起飞，不然头一帧是空白的框
  document.body.append(root);
  // 原位被页面上下的界面压着一截时，这些界面在磨砂底下淡掉，关掉、图落回原位后才淡回来（style.css 同名那段）；没压着就不动它们
  if (covered(r, el)) document.documentElement.classList.add('iv-ui-out');
  imgView.open = true;
  bind();
  const me = st;
  pic.onerror = () => { if (st === me) { fail('打开图片', '浏览器无法显示此图片'); close(); } };
  pic.src = src;
  pic.decode().catch(() => {}).then(() => {
    if (st !== me || me.closing) return;
    root.style.visibility = '';
    el.style.visibility = 'hidden';   // 原位的图「飞」起来了，留在原处的那张藏着，关掉时飞回去再露出
    if (still()) return;
    const [w, h] = size();
    pic.animate([{ transform: `translate(${r.left}px, ${r.top}px) scale(${r.width / w}, ${r.height / h})`, boxShadow: NO_SHADOW },
                 { transform: `translate(${st.x}px, ${st.y}px)` }], { duration: MS, easing: EASE });
    fade(1);
  });
}
// 窗口上的这块（原位的图）有没有被页面上下盖在正文上的界面压着：输入框、小标签那排和它底下的渐隐（.tools-fade）、标签页栏、顶上的圆按钮、
// 回到顶部 / 底部、刻度盘、沉浸开关，加上对话区顶上 64px 的渐隐（.logwrap::before）。收着界面（ui-hide）时都没有。
// 看透明度：没露出来的（回到顶部平时藏着、刻度盘放不下时淡掉）不算；所以要在挂 iv-ui-out 之前量，挂上以后它们都是 0
const COVER = '.log:not(.off) > :is(form.composer, p.composer-off, .tools-slot, .tools-fade), .tabbar, .bar-head :is(.icon-btn, .fam-pill), .to-jump, .mm, .immerse-btn';
// el 是原位那张图：图本身就在这些界面里面的（输入框里还没发出去的图）不算被它压着，不然一打开整个输入框连图一起淡掉，落回去时落进一块空白
function covered(r, el) {
  if (!r?.width || document.documentElement.classList.contains('ui-hide')) return false;
  const hit = b => b.width > 0 && b.height > 0 && b.right > r.left && b.left < r.right && b.bottom > r.top && b.top < r.bottom;
  const shown = (el, pseudo) => { const cs = getComputedStyle(el, pseudo); return cs.display !== 'none' && cs.visibility !== 'hidden' && +cs.opacity > 0.05; };
  const wrap = document.querySelector('#app > .logwrap');
  if (wrap && shown(wrap, '::before')) {
    const w = wrap.getBoundingClientRect();
    if (hit({ left: w.left, right: w.right, top: w.top, bottom: w.top + 64, width: w.width, height: 64 })) return true;
  }
  return [...document.querySelectorAll(COVER)].some(c => !c.contains(el) && shown(c) && hit(c.getBoundingClientRect()));
}

// 磨砂底淡入淡出，按钮从下面浮上来、往下沉走
function fade(on) {
  const k = on ? [0, 1] : [1, 0], opt = { duration: MS, easing: EASE, fill: 'forwards' };
  return [root.querySelector('.iv-shade').animate({ opacity: k }, opt),
          ...[...root.querySelectorAll('.iv-bar, .iv-close')].map(b =>
            b.animate({ opacity: k, transform: on ? ['translateY(12px)', 'none'] : ['none', 'translateY(12px)'] }, opt))];
}

export function close() {
  if (!st || st.closing) return;
  const me = st, view = root, img = pic;
  me.closing = true;
  imgView.open = false;
  unbind();
  view.style.pointerEvents = 'none';
  const el = me.el, r = el.isConnected && !el.closest('.log.off') ? contentRect(el) : null;
  const seen = r && r.width && r.bottom > 0 && r.top < innerHeight && r.right > 0 && r.left < innerWidth;
  // 不落回原位（原位不在窗口里）就不用等，界面跟着磨砂一起淡回来；开着时正文变了、原位挪到界面底下了，飞回去之前补着淡掉
  const ui = document.documentElement.classList;
  if (!seen) ui.remove('iv-ui-out');
  else if (!ui.contains('iv-ui-out') && covered(r, el)) ui.add('iv-ui-out');
  let gone = false;
  const done = () => {
    if (gone) return;
    gone = true;
    el.style.visibility = me.vis;
    view.remove();
    document.documentElement.classList.remove('iv-ui-out');
    if (st === me) st = root = pic = null;
  };
  if (still() || view.style.visibility === 'hidden') return done();
  img.classList.remove('ease');
  const [w, h] = size();
  const at = getComputedStyle(img).transform;   // 按钮缩放的过渡还没放完时从画面上的位置接着走
  // 飞回原位时阴影跟着一起淡掉：正文里的图没有阴影，落下那一刻才撤掉的话阴影是一下没的
  const to = seen ? { transform: `translate(${r.left}px, ${r.top}px) scale(${r.width / w}, ${r.height / h})`, boxShadow: NO_SHADOW }
    : { transform: `translate(${me.x + w * 0.04}px, ${me.y + h * 0.04}px) scale(0.92)`, opacity: 0 };
  const anims = [img.animate([{ transform: at === 'none' ? `translate(${me.x}px, ${me.y}px)` : at }, to], { duration: MS, easing: EASE, fill: 'forwards' }), ...fade(0)];
  // 只等动画放完再收，不另设按墙上时间的兜底：页面忙（长会话、磨砂层）时头几帧会出得晚，动画整体往后推，
  // 按时间到点就收会把还在半路的图、按钮和磨砂一下撤掉。迟到时它们都停在全透明、点不着，不碍事
  Promise.all(anims.map(a => a.finished)).then(done, done);
}

async function save(b) {
  if (b.classList.contains('busy')) return;
  b.classList.add('busy');
  const { el, src } = st;
  try {
    if (el.dataset.path) return await downloadPath(el.closest('[data-tab]')?.dataset.tab, el.dataset.path);
    let res;
    try { res = await fetch(src); } catch { throw new Error('无法连接服务器'); }
    if (!res.ok) throw new Error(`${res.status} ${res.statusText}`);
    const blob = await res.blob();
    const t = new Date(), p = n => String(n).padStart(2, '0');
    const name = `${st?.name || '图片'}-${t.getFullYear()}${p(t.getMonth() + 1)}${p(t.getDate())}-${p(t.getHours())}${p(t.getMinutes())}${p(t.getSeconds())}`
      + `.${EXT[blob.type] || 'png'}`;
    const url = URL.createObjectURL(blob);
    const a = Object.assign(document.createElement('a'), { href: url, download: name });
    document.body.append(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 60000);
    say(`开始下载「${name}」`);
  } catch (err) {
    fail('保存图片', err);
  } finally {
    b.classList.remove('busy');
  }
}

// ---- 手势：一根手指（鼠标）放大以后拖着挪，两根捏合；没挪动就是点：点空白处关掉，双击（双点）图切换整张 / 原尺寸
const ptrs = new Map();
let g = null, lastTap = null;
const mid = () => { const p = [...ptrs.values()]; return p.length > 1 ? [(p[0].x + p[1].x) / 2, (p[0].y + p[1].y) / 2] : [p[0].x, p[0].y]; };
const spread = () => { const [a, b] = [...ptrs.values()]; return Math.hypot(a.x - b.x, a.y - b.y) || 1; };
const begin = () => { const [mx, my] = mid(); g = { ...g, mx, my, x: st.x, y: st.y, s: st.s, d: ptrs.size > 1 ? spread() : 0 }; };

function onDown(e) {
  if (!st || st.closing || e.target.closest('.iv-btn') || (e.pointerType === 'mouse' && e.button)) return;
  st.shadeTap = false;
  root.setPointerCapture?.(e.pointerId);
  ptrs.set(e.pointerId, { x: e.clientX, y: e.clientY });
  if (ptrs.size === 1) g = { moved: false, sx: e.clientX, sy: e.clientY, onPic: e.target === pic, multi: false };
  else g.multi = true;
  glide(false);
  begin();
}
function onMove(e) {
  if (!g || !ptrs.has(e.pointerId)) return;
  ptrs.set(e.pointerId, { x: e.clientX, y: e.clientY });
  const [mx, my] = mid();
  if (!g.moved && Math.hypot(e.clientX - g.sx, e.clientY - g.sy) > 6) g.moved = true;
  if (!g.moved && ptrs.size < 2) return;
  if (ptrs.size > 1) {
    // 捏合：手指中点下面的那一点跟着中点走；可以捏到比最小档再小一点，松手弹回
    const ns = Math.min(Math.max(g.s * spread() / g.d, MIN * 0.7), maxS() * 1.2), k = ns / g.s;
    st.s = ns;
    st.x = mx - (g.mx - g.x) * k;
    st.y = my - (g.my - g.y) * k;
  } else if (root.classList.contains('zoomed')) {
    st.x = g.x + mx - g.mx;
    st.y = g.y + my - g.my;
    root.classList.add('grabbing');
  } else return;
  clampPos();
  render();
}
function onUp(e) {
  if (!g || !ptrs.has(e.pointerId)) return;
  ptrs.delete(e.pointerId);
  root.classList.remove('grabbing');
  if (ptrs.size) return begin();   // 捏合松开一根，剩下那根接着拖
  const tap = !g.moved && !g.multi && e.type === 'pointerup', onPic = g.onPic;
  g = null;
  if (st.s < MIN || st.s > maxS()) zoomAt(st.s, ...center(), true);   // 捏过头的弹回范围里
  if (!tap) return;
  // 点空白处等随后的 click 再关：这里就关的话外层先变成点不着，那个 click 会落到底下的正文上（点开另一张图、点了链接）
  if (!onPic) return void (st.shadeTap = true);
  const now = e.timeStamp;
  if (lastTap && now - lastTap.t < 320 && Math.hypot(e.clientX - lastTap.x, e.clientY - lastTap.y) < 30) {
    lastTap = null;
    return toggleAt(e.clientX, e.clientY);
  }
  lastTap = { t: now, x: e.clientX, y: e.clientY };
}
function onWheel(e) {
  e.preventDefault();
  if (!st || st.closing) return;
  // 触摸板捏合是带 ctrlKey 的滚轮，一下的量小，系数大一些
  const d = e.deltaY * (e.deltaMode === 1 ? 16 : e.deltaMode === 2 ? innerHeight : 1);
  zoomAt(st.s * Math.exp(-d * (e.ctrlKey ? 0.01 : 0.0015)), e.clientX, e.clientY);
}
function onClick(e) {
  if (!st || st.closing) return;
  const b = e.target.closest('.iv-btn');
  if (!b) return st.shadeTap && close();
  const act = b.dataset.act;
  if (act === 'close') return close();
  if (act === 'save') return save(b);
  if (act === 'fit') return toFit();
  zoomAt(st.s * (act === 'in' ? 1.6 : 1 / 1.6), ...center(), true);
}
// 键盘：Esc 关掉，+ − 缩放，0 回到整张；看图时这几个键不交给页面
function onKey(e) {
  if (!st || st.closing) return;
  const k = e.key;
  if (k === 'Escape') close();
  else if (k === '+' || k === '=') zoomAt(st.s * 1.6, ...center(), true);
  else if (k === '-' || k === '_') zoomAt(st.s / 1.6, ...center(), true);
  else if (k === '0') toFit();
  else return;
  e.preventDefault();
  e.stopImmediatePropagation();
}
function onResize() {
  if (!st || st.closing) return;
  fitBase();
  clampPos();
  render();
}
function bind() {
  root.addEventListener('pointerdown', onDown);
  root.addEventListener('pointermove', onMove);
  root.addEventListener('pointerup', onUp);
  root.addEventListener('pointercancel', onUp);
  root.addEventListener('wheel', onWheel, { passive: false });
  root.addEventListener('click', onClick);
  root.addEventListener('contextmenu', e => e.stopPropagation());   // 右键、长按照浏览器自己的图片菜单（另存为、复制），不弹页面的菜单
  window.addEventListener('keydown', onKey, true);
  window.addEventListener('resize', onResize);
}
function unbind() {
  ptrs.clear();
  g = lastTap = null;
  window.removeEventListener('keydown', onKey, true);
  window.removeEventListener('resize', onResize);
}
