// 账号卡片（输入框底下账号小标签弹出的那张）里号名后面的记号（Owned、特惠、峰谷、Fable 用完、API回环、AWS 几个）改挂成卡片左边外面的价签：
// 卡片上对着那一行最左边打一个真的孔（卡片的白底由 .acct-sheet 画，用遮罩挖掉，孔里透出底下的东西），一根细线从孔里穿出去连着价签，线和价签一起斜 6 度。
// 避免放在号名右上方当小角标时撑宽整个号名列。
// 号表在卡片里上下滚（.acct-body），价签放在滚动区外面的一层（index.html 的 .acct-ptags），不会被它裁掉，位置由这里逐帧对到各行：
// 一行快滚出号表上下边时价签和线渐渐变淡，孔滑进号表上下那两截白底里，滚进来时反过来；行逐行收起、长出来（app.js 的 rowFold）时跟着那一行的透明度走。
// 价签要让出的宽度写给卡片（--ptag-room）：app.js 的 place 摆卡片时左边至少让出这么宽，手机上卡片跟着收窄；
// 实在放不下（对话区太窄）才不挂 ptags，照旧是号名右上方的小角标。
// 只在有东西动的时候逐帧算（滚动、卡片弹出收起、行展开收起、模板更新、尺寸变化），连着几帧没变化就停。
// 挂着价签时号表的滚轮、手指拖动由这里接管（onWheel、onTouchMove），号表、价签和孔在同一帧里挪。
// 每一帧先量完再一起写，只量挂着记号的行，写之前比一比、没变不写：第一版量和写交替，40 个号一帧强制重算样式好几次，
// 避免读写交替和继承变量重算导致手机上滚动卡顿
const HOLE_X = 6;    // 孔心离卡片左边多远：卡片内边距 12px，各行的药丸从 12px 起，孔落在卡片边和药丸之间，选中那行的浅绿底不会盖住它
const HOLE_R = 3.5;  // 孔的半径（孔离卡片边、离药丸各剩 2.5px）
const FADE = 14;     // 孔离号表上下边还剩多少像素时开始变淡
const TILT = -6;     // 价签和线一起斜的角度
// 价签的尺寸都从卡片上的孔推出来（60-accounts-price-tags.css 照同样的式子算）：孔边到卡片边 M；
// 药丸形价签右头半圆和价签上的孔同心、孔一样大，孔边到半圆边也是 M，半圆半径 R；价签离卡片边最近处也是 M；两个孔心沿斜线隔 LINE
const M = HOLE_X - HOLE_R, R = HOLE_R + M, LINE = (HOLE_X + R + M) / Math.cos(TILT * Math.PI / 180);
const STILL = 8;     // 连着几帧没变就停
const gap = n => (n >= 3 ? 11 : 14);   // 一行挂几张时，几个孔上下隔多远
const clamp01 = v => Math.max(0, Math.min(1, v));

export const vPriceTags = {
  mounted(layer) {
    const panel = layer.parentElement, narrow = matchMedia('(max-width: 760px)');
    layer.style.setProperty('--hx', `${HOLE_X}px`);   // 样式里价签的尺寸照这两个数推（见上面 M、R、LINE）
    layer.style.setProperty('--hr', `${HOLE_R}px`);
    let raf = 0, still = 0, last = '', on = false, clipLeft = 0, need = 0, dirty = true, mask = '', sheet = null, win = null, band = '', shift = '';
    const rows = new Map();   // 价签那一组 → 号表里那一行，模板一变（dirty）就清
    const wheel = { b: null, to: 0, smooth: false };   // 滚轮、手指接管的那一段：哪个表身、要滚到哪、要不要分几帧滑过去
    const fling = { b: null, v: 0 };   // 手指拖完松手后的惯性：哪个表身、速度（px/ms）
    // 价签往左最远能伸到哪：往上找会裁掉溢出的祖先（对话区那个滚动区），取它们左边最靠右的那个，没有就是窗口左边
    const measureClip = () => {
      clipLeft = 0;
      for (let el = panel.parentElement; el && el !== document.documentElement; el = el.parentElement) {
        if (getComputedStyle(el).overflowX !== 'visible') clipLeft = Math.max(clipLeft, el.getBoundingClientRect().left);
      }
    };
    // 价签层里一组对应号表里的哪一行：AWS 收起来的那一行按它在哪一段（data-sec）认，
    // 反重力号拆开的两颗按「号#池」认（号名 data-acct 加池 data-pool，app.js 的 agySplit），别的按号名认
    const rowOf = (body, key) => {
      let row = rows.get(key);
      if (row === undefined || (row && !row.isConnected)) {
        row = (key.startsWith('#aws-')
          ? body.querySelector(`:scope > .acct-group[data-sec="${CSS.escape(key.slice(5))}"]`)
          : body.querySelector(`:scope > .acct-row[data-acct="${CSS.escape(key.split('#')[0])}"]${key.includes('#')
            ? `[data-pool="${CSS.escape(key.split('#')[1])}"]` : ''}:not(.acct-group)`)) || null;
        rows.set(key, row);
      }
      return row;
    };
    const frame = () => {
      raf = 0;
      if (!panel.isConnected) return;
      // 滚轮、手指接管的滚动先在这一帧里走一步，下面量各行时量到的就是走完后的位置：号表、价签和孔同一帧画出来。
      // 分几帧滑时每帧走剩下的三成、至少 1px；设了没动（到头了、取整卡住）就收手
      if (wheel.b) {
        const b = wheel.b, d = wheel.to - b.scrollTop, before = b.scrollTop;
        b.scrollTop = before + (!wheel.smooth || Math.abs(d) <= 1 ? d : Math.sign(d) * Math.max(1, Math.abs(d) * 0.3));
        if (b.scrollTop === before || Math.abs(wheel.to - b.scrollTop) <= 0.5) wheel.b = null;
      }
      // 手指松手后的惯性：每帧按速度走一段、速度衰减到 95%，到头了或慢下来就停
      if (fling.v && fling.b && !wheel.b) {
        const b = fling.b, before = b.scrollTop;
        b.scrollTop = before + fling.v * 16;
        fling.v *= 0.95;
        if (b.scrollTop === before || Math.abs(fling.v) < 0.02) fling.v = 0;
      }
      // ---- 量：这一段只读不写 ----
      // 卡片弹出、收起时带着缩放：各处位置都换算回卡片自己没缩放时的坐标（除以 s）；
      // 左边外面还剩多宽也按没缩放时卡片的左边算，不然弹到一半时放得下、放不下来回跳
      const pr = panel.getBoundingClientRect(), s = pr.width / (panel.offsetWidth || 1) || 1;
      // 卡片停稳了（没在缩放）就不读计算样式：读一次就得把样式算到最新，每帧白花
      const drawer = panel.closest('.acct-drawer-side');
      let left = drawer ? innerWidth - panel.offsetWidth : pr.left;
      if (Math.abs(s - 1) > 0.005) {
        const cs = getComputedStyle(panel), m = new DOMMatrixReadOnly(cs.transform), ox = parseFloat(cs.transformOrigin) || 0;
        left = pr.left - m.e - ox * (1 - m.a);
      }
      if (dirty) {   // 模板变了：重新量最宽的一张价签，重新找各行
        dirty = false;
        rows.clear();
        need = 0;
        for (const b of layer.querySelectorAll('.acct-ptag b')) need = Math.max(need, b.offsetWidth);
      }
      // 价签最左边伸出卡片多远：药丸宽 - 半圆半径 + 两个孔心的距离 - 卡片孔心到卡片边，再留几像素给斜下去的那截和阴影
      const room = need > 0 ? Math.ceil(need - R + LINE - HOLE_X + 6) : 0;
      const fits = room > 0 && left - clipLeft >= room - 0.5;
      const body = panel.querySelector('.acct-body'), br = body?.getBoundingClientRect();
      const top = br ? (br.top - pr.top) / s : 0, bottom = br ? (br.bottom - pr.top) / s : 0, scroll = body ? body.scrollTop : 0;
      const put = [], holes = [];
      for (const set of layer.children) {
        if (!set.firstElementChild) continue;   // 没挂记号的号不量
        const row = fits && body ? rowOf(body, set.dataset.row || '') : null, rr = row?.getBoundingClientRect();
        // 收着的行（display: none）高 0，价签也不露；行逐行收起、长出来时（rowFold 动画期间挂着 overflow: hidden）才读它的透明度，平时不读
        const op = !rr?.height ? 0 : row.style.overflow === 'hidden' ? +getComputedStyle(row).opacity : 1;
        const cy = rr ? (rr.top + rr.height / 2 - pr.top) / s : 0;
        // 正在淡出的那张不算数，留在原地淡完
        const tags = [...set.children].filter(t => !t.classList.contains('ptag-pop-leave-active'));
        tags.forEach((t, i) => {
          const y = cy + (i - (tags.length - 1) / 2) * gap(tags.length);
          const f = op * clamp01((Math.min(y - top, bottom - y) - HOLE_R) / FADE);
          put.push([t, y, f, tags.length - i]);   // 只记数，字符串到写的时候、看得见的才拼；z 是上面那张压在下面那张前面
          // 孔记在号表内容里的位置（不随滚动变）：白底那一条里跟着号表滚的那一块（.acct-sheet u）在这些地方挖孔
          // 取整到半像素：量出来的位置带着滚动的小数误差，每帧差零点几像素遮罩就变、就得重画；孔和线头最多差 0.25px，看不出来
          if (rr?.height) holes.push(Math.round((y - top + scroll) * 2) / 2);
        });
      }
      // ---- 写：没变的不写 ----
      // 让出的宽度写给卡片并告诉 app.js（ptag-room 事件）：place 摆卡片时左边让出这么宽，手机上卡片跟着收窄（60 册）
      if (panel.style.getPropertyValue('--ptag-room') !== `${room}px`) {
        panel.style.setProperty('--ptag-room', `${room}px`);
        panel.dispatchEvent(new CustomEvent('ptag-room', { bubbles: true }));
      }
      if (fits !== on) { on = fits; panel.classList.toggle('ptags', on); }
      const seen = [];
      for (const [t, y, f, z] of put) {
        const fs = f.toFixed(3);
        // 看不见、上一帧也看不见的（滚出号表远了的）不挪不写，也不算进有没有变：等它快露出来那一帧再写位置
        if (fs === '0.000' && t._pf === '0.000') continue;
        const tf = `translate(${HOLE_X}px, ${y.toFixed(1)}px) rotate(${TILT}deg)`, zs = String(z);
        seen.push(tf, fs);
        if (t._ptf !== tf) { t._ptf = tf; t.style.transform = tf; }
        if (t._pf !== fs) { t._pf = fs; t.style.opacity = fs; }   // 直接写透明度：价签单独一层，改透明度不用重画
        if (t._pz !== zs) { t._pz = zs; t.style.zIndex = zs; }
      }
      // 白底左边那一条（.acct-sheet）：号表上下两截不动；对着号表那一截由里面的 u 画，孔挖在号表内容的坐标里，每帧只按滚动挪它（合成层，不重画）。
      // 以前孔一挪就改遮罩，遮罩一改整页就得重新走一遍绘制（降速 4 倍时每帧约 6ms，perf.py 量过）；现在只有行增减、展开收起时才改遮罩
      if (!sheet?.isConnected) { sheet = panel.querySelector(':scope > .acct-sheet'); win = sheet?.querySelector('u') || null; band = mask = shift = ''; }
      if (sheet && win) {
        const bd = `${top.toFixed(1)}|${(bottom - top).toFixed(1)}|${body ? body.scrollHeight : 0}`;
        if (bd !== band) {
          band = bd;
          const [bt, bh, ch] = bd.split('|');
          sheet.style.setProperty('--band-top', `${bt}px`); sheet.style.setProperty('--band-h', `${bh}px`); sheet.style.setProperty('--content-h', `${ch}px`);
        }
        const next = on && holes.length ? holes.map(y => `radial-gradient(circle at ${HOLE_X}px ${y}px, #0000 ${HOLE_R - 0.5}px, #000 ${HOLE_R + 0.5}px)`).join(', ') : 'none';
        if (next !== mask) { mask = next; win.style.webkitMaskImage = next; win.style.maskImage = next; }
        const sh = `translateY(${(-scroll).toFixed(1)}px)`;
        if (sh !== shift) { shift = sh; win.style.transform = sh; }
      }
      const now = `${on}|${mask}|${shift}|${seen.join('|')}`;
      still = now === last ? still + 1 : 0;
      last = now;
      if (still < STILL || wheel.b || fling.v) raf = requestAnimationFrame(frame);
    };
    const kick = () => { still = 0; if (!raf) raf = requestAnimationFrame(frame); };
    // 自己写的位置（价签层里的 style）、让出的宽度（卡片的 style）、孔（.acct-sheet 的 style）不算，不然每帧写完又把自己叫醒；
    // 卡片外面那格（place 写 --hang-left）挪了也要重对。增删了元素（价签、行）或卡片换了类名，下一帧重新量价签多宽、重新找行
    // 分开挂，自己每帧写的地方（价签层里各张的 style、白底那一条）根本不在监视范围里，不产生记录：
    // 卡片本身只看自己的属性和直接的子元素，号表那一块（.acct-scroll）看整棵，价签层只看增删
    const LOOK = { attributes: true, attributeFilter: ['style', 'class'] };
    const mo = new MutationObserver(rs => {
      let wake = false;
      for (const r of rs) {
        if (r.type === 'attributes' && r.target === panel && r.attributeName === 'style') continue;   // 自己写的 --ptag-room
        wake = true;
        if (r.type === 'childList' || r.target === panel) dirty = true;
        if (r.type === 'childList' && r.target === panel) watchTable();   // 号表那一块重新生成了，换到新的上面
      }
      if (wake) kick();
    });
    const watchTable = () => { const box = panel.querySelector(':scope > .acct-scroll'); if (box) mo.observe(box, { ...LOOK, subtree: true, childList: true }); };
    mo.observe(panel, { ...LOOK, childList: true });
    mo.observe(layer, { childList: true, subtree: true });
    watchTable();
    if (panel.parentElement) mo.observe(panel.parentElement, LOOK);
    // 滚轮在号表上滚时由这里接管（挂着价签时才接）：浏览器自己滚是在合成线程上当帧画出来的，脚本要等 scroll 事件、到下一帧才挪价签和孔，
    // 总会慢一帧以上，主线程忙时滞后更明显。改成这里在动画帧里设 scrollTop，同一帧里一起挪。
    // 触控板一次只来几像素，当帧走到；鼠标滚轮一格（按行、按页算的，或一次 50px 以上）分几帧滑过去，补上浏览器自带的平滑。
    // 横着滚（表太宽时）和按住 Ctrl 缩放照旧交给浏览器；到头了也不往外层传（表身本来就是 overscroll-behavior: contain）
    const onWheel = e => {
      const b = on && !e.ctrlKey && Math.abs(e.deltaY) > Math.abs(e.deltaX) ? e.target.closest?.('.acct-body') : null;
      if (!b || !panel.contains(b)) return;
      e.preventDefault();
      const unit = e.deltaMode === 1 ? 16 : e.deltaMode === 2 ? b.clientHeight : 1;
      const from = wheel.b === b ? wheel.to : b.scrollTop;
      wheel.to = Math.max(0, Math.min(b.scrollHeight - b.clientHeight, from + e.deltaY * unit));
      wheel.smooth = e.deltaMode !== 0 || Math.abs(e.deltaY) >= 50;
      wheel.b = b;
      kick();
    };
    // 手机上手指拖号表也接管（理由同滚轮）：竖着拖时自己设 scrollTop，松手按最后的速度惯性滑一段；
    // 先挪 4px 看方向，横着拖（表太宽时左右滑）、两指缩放照旧交给浏览器。只拦拖动，点一下照常是点
    const touch = { b: null, x: 0, y: 0, t: 0, v: 0, axis: '' };
    const onTouchStart = e => {
      fling.v = 0;
      const b = on && e.touches.length === 1 ? e.target.closest?.('.acct-body') : null;
      touch.b = b && panel.contains(b) ? b : null;
      if (touch.b) Object.assign(touch, { x: e.touches[0].clientX, y: e.touches[0].clientY, t: e.timeStamp, v: 0, axis: '' });
    };
    const onTouchMove = e => {
      if (!touch.b || e.touches.length !== 1) return;
      const p = e.touches[0], dx = touch.x - p.clientX, dy = touch.y - p.clientY;
      if (!touch.axis) {
        if (Math.abs(dx) < 4 && Math.abs(dy) < 4) return;
        touch.axis = Math.abs(dy) >= Math.abs(dx) ? 'y' : 'x';
      }
      if (touch.axis !== 'y') { touch.b = null; return; }
      e.preventDefault();
      touch.v = 0.7 * (dy / Math.max(1, e.timeStamp - touch.t)) + 0.3 * touch.v;
      Object.assign(touch, { x: p.clientX, y: p.clientY, t: e.timeStamp });
      const b = touch.b, from = wheel.b === b ? wheel.to : b.scrollTop;
      Object.assign(wheel, { b, to: Math.max(0, Math.min(b.scrollHeight - b.clientHeight, from + dy)), smooth: false });
      kick();
    };
    const onTouchEnd = e => {
      if (!touch.b) return;
      // 停住一会儿才松手的不滑
      Object.assign(fling, { b: touch.b, v: e.timeStamp - touch.t > 100 ? 0 : touch.v });
      touch.b = null;
      if (fling.v) kick();
    };
    const ro = new ResizeObserver(() => { dirty = true; measureClip(); kick(); });
    ro.observe(panel);
    const onResize = () => { measureClip(); kick(); };
    panel.addEventListener('wheel', onWheel, { passive: false });
    panel.addEventListener('touchstart', onTouchStart, { passive: true });
    panel.addEventListener('touchmove', onTouchMove, { passive: false });
    panel.addEventListener('touchend', onTouchEnd);
    panel.addEventListener('touchcancel', onTouchEnd);
    panel.addEventListener('scroll', kick, true);       // 表身滚动（scroll 不冒泡，在捕获阶段接）
    panel.addEventListener('transitionrun', kick);      // 卡片弹出、收起，行里的血条变化
    addEventListener('resize', onResize);
    narrow.addEventListener('change', kick);
    layer._ptags = () => {
      cancelAnimationFrame(raf);
      mo.disconnect(); ro.disconnect();
      panel.removeEventListener('wheel', onWheel);
      panel.removeEventListener('touchstart', onTouchStart);
      panel.removeEventListener('touchmove', onTouchMove);
      panel.removeEventListener('touchend', onTouchEnd);
      panel.removeEventListener('touchcancel', onTouchEnd);
      panel.removeEventListener('scroll', kick, true);
      panel.removeEventListener('transitionrun', kick);
      removeEventListener('resize', onResize);
      narrow.removeEventListener('change', kick);
      panel.classList.remove('ptags');
      panel.style.removeProperty('--ptag-room');
      if (win) { win.style.webkitMaskImage = ''; win.style.maskImage = ''; win.style.transform = ''; }
    };
    measureClip();
    kick();
  },
  unmounted(layer) { layer._ptags?.(); },
};
