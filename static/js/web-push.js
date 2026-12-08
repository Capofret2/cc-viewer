// 前端热推送：改完前端后运行一次 ops/web_push.py，
// 它给页面用到的文件各算一个指纹，写进 static/web-push.json（两个实例共用代码目录，推一次两边都有）；
// 开着的页面看到新的一份，就和自己打开时取到的那份比，按变了什么分档更新，能不刷新就不刷新：
//   只变了样式（css/）：当场换样式表，新的加载完才撤旧的，不闪；
//   只变了页面模板（index.html 里 #app 那段）：取新页面现场编译模板，换掉根组件的渲染函数重画，
//     再把组件树走一遍：稳定插槽的子组件（isle 这类，见 isle.js）在根组件重画时不更新，手里还是旧模板编出来的插槽，
//     把新插槽抄给它们、各重画一次。数据都在根组件和各模块里，草稿、滚动位置、展开着的东西都不动；
//   变了脚本、库或页面外壳（index.html 其余部分）：在跑的脚本换不掉，要刷新页面才能换上。不自动替用户刷新，也不弹窗打扰（
//     以前会挑不打扰的时候自己重新加载、顶上挂一颗「现在更新」的药丸，都去掉了）：这一页停在它的版本，之后推的样式、模板也不再往上换
//     （它们可能要配新脚本），也不再取版本信息，等用户自己刷新。
// 页面怎么知道有新版：在前台时每 30 秒取一次 web-push.json（几 KB 的静态文件），切回前台、重新联网时马上取。
// 这份文件和新页面都不走缓存（no-store）：静态文件按修改时间判断变没变，只精确到秒，同一秒里推两次，按 304 拿到的还是上一版
// 打开页面时取到的那份当作这一页的底；那时还没推过（404）、取失败的，取到的第一份当底。
// 模板换不上（新模板编不过、重画报错）就换回旧的，同样停在这一版等用户自己刷新
const { compile } = Vue;

const SRC = '/web-push.json';
const EVERY = 30000;
let base = null, seen = null, busy = false, stuck = false;

async function latest() {
  const r = await fetch(SRC, { cache: 'no-store' });
  if (r.status === 404) return null;   // 还没推过
  if (!r.ok) throw new Error(`HTTP ${r.status}`);
  return r.json();
}

// 取一次最新的版本信息，有新的就更新（测试页直接调它，不等 30 秒）
export async function check() {
  if (busy || stuck) return;   // 停在这一版了（见 stay），不用再取
  busy = true;
  try {
    const m = await latest();
    if (!m?.files) return;
    if (!base) { base = m; seen = m.v; return; }
    if (m.v === seen) return;
    seen = m.v;
    await apply(m);
  } catch (e) {
    console.warn('前端推送：这次没取到版本信息，过一会儿再取', e);   // 网断了一下这类，不打扰用户
  } finally { busy = false; }
}

async function apply(m) {
  const keys = new Set([...Object.keys(base.files), ...Object.keys(m.files)]);
  const changed = [...keys].filter(k => base.files[k] !== m.files[k]);
  const css = changed.filter(k => k.startsWith('css/')), tpl = changed.includes('index.html#app');
  const hard = changed.filter(k => !k.startsWith('css/') && k !== 'index.html#app');
  if (hard.length) return stay(hard);
  if (changed.length) {
    try {
      if (css.length) await swapCss(css, m.files);
      if (tpl) await swapTemplate();
    } catch (e) {
      console.warn('前端推送：当场换不上，这一页停在原来的版本，刷新以后才是新的', e);
      return stay(changed);
    }
    // 当场换完不弹通知
  }
  base = m;
}

// 换样式表：照原来那个 link 复制一个（media 这些属性跟着），地址加上新指纹，插在原来那个后面（层叠先后不变），加载完撤掉旧的
export function swapCss(files, hashes) {
  const links = [...document.querySelectorAll('link[rel="stylesheet"]')];
  return Promise.all(files.map(f => {
    const old = links.find(l => new URL(l.href).pathname.endsWith('/' + f));
    if (!old) return null;   // 这一页没用这份样式（新加样式表要改页面外壳，那样走重新加载）
    const u = new URL(old.href);
    u.searchParams.set('push', hashes[f] || String(Date.now()));
    const l = old.cloneNode();
    l.href = u.href;
    return new Promise((ok, bad) => {
      l.onload = () => { old.remove(); ok(); };
      l.onerror = () => { l.remove(); bad(new Error(`样式表 ${f} 没取到`)); };
      old.after(l);
    });
  }));
}

const internal = k => k[0] === '_' || k === '$stable';
// 根组件重画以后，稳定插槽的子组件不跟着更新，手里还是旧插槽；它的组件 vnode 上已经是新的（父组件重画时换上了）：抄过去、让它重画，一路往下走
function resync(vnode) {
  if (!vnode || typeof vnode !== 'object') return;
  const c = vnode.component;
  if (c) {
    const kids = c.vnode.children;
    let stale = false;
    if (kids && typeof kids === 'object' && !Array.isArray(kids)) {
      for (const k in kids) if (!internal(k) && c.slots[k] !== kids[k]) { c.slots[k] = kids[k]; stale = true; }
    }
    if (stale) c.update();
    resync(c.subTree);
  } else if (Array.isArray(vnode.children)) {
    for (const ch of vnode.children) resync(ch);
  }
}
function rerender(root, render) {
  root.render = render;
  root.renderCache = [];   // 编出来的渲染函数按下标缓存事件处理、v-once：新旧模板的下标对不上，不清掉会串
  root.update();
  resync(root.subTree);
}
// 换页面模板：取新的 index.html，拿 #app 那段编译（和挂载时 Vue 读 #app 的 innerHTML 编译是同一条路），换上重画
export async function swapTemplate() {
  const el = document.getElementById('app'), app = el?.__vue_app__, root = app?._instance || el?._vnode?.component;
  if (!root) throw new Error('找不到页面的根组件');
  const r = await fetch('/', { cache: 'no-store' });
  if (!r.ok) throw new Error(`新页面没取到：HTTP ${r.status}`);
  const tpl = new DOMParser().parseFromString(await r.text(), 'text/html').getElementById('app')?.innerHTML;
  if (!tpl) throw new Error('新页面里没有 #app');
  const render = compile(tpl);   // 编不过在这里就抛错
  const old = root.render, errs = [], prev = app?.config.errorHandler;
  if (app) app.config.errorHandler = (e, inst, info) => { errs.push(e); prev ? prev(e, inst, info) : console.error(e); };
  try { rerender(root, render); } finally { if (app) app.config.errorHandler = prev; }
  if (errs.length) {
    rerender(root, old);
    throw errs[0];
  }
}

// 要刷新页面才能换上：不替用户刷新、不提示，停在这一版（用户自己刷新以后就是新的）
function stay(files) {
  stuck = true;
  console.info('前端推送：这几份变了，要刷新页面才能换上，这一页停在原来的版本', files);
}

document.addEventListener('visibilitychange', () => { if (!document.hidden) check(); });
addEventListener('online', () => check());
check();   // 打开页面时取到的那份当底
(function poll() { setTimeout(() => { if (!document.hidden) check(); poll(); }, EVERY); })();
