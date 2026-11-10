// 右键菜单（安卓上长按、iPhone 和 iPad 上双击）：气泡和工具卡片的快捷操作都挂在这里
const { reactive, nextTick } = Vue;
import { copyText, touch, ios, say, toast, composerBox, buzz, LONG_MS, menuPop } from './util.js';

export function useMenu({ quote, refill, answer }) {
  // items 为空就是没打开；x/y 是菜单左上角，打开后再按视口边界修正。底部提示条是公共的（util.js 的 say）
  // selCopy 是「选择文字」之后浮在选区下方的「复制」按钮的位置，null 就是不显示
  // holding：安卓长按弹出菜单以后手指还没松开（见 longTouch），这时菜单不接触摸，浏览器自己的长按落到底下的正文上
  const menu = reactive({ items: [], x: 0, y: 0, selCopy: null, holding: false });
  function close() { menu.items = []; }

  // 「选择文字」：用浏览器的选区接口选中一整块，选区的高亮、手柄、原生工具条都归浏览器（脚本选的出不出手柄、工具条各家不一样）。
  // 网页看不出原生工具条有没有弹出来，所以选区下方一直补一个自己的「复制」；工具条一般在选区上方，两个不叠在一起。
  // 选区被拖动就跟着挪，选区没了（点了别处）就收起
  function placeSelCopy() {
    const sel = getSelection();
    if (!sel.rangeCount || sel.isCollapsed) { menu.selCopy = null; return; }
    const r = sel.getRangeAt(0).getBoundingClientRect();
    menu.selCopy = { x: Math.min(Math.max(r.left + r.width / 2, 48), innerWidth - 48),
                     y: Math.min(Math.max(r.bottom + 10, 8), innerHeight - 48) };
  }
  document.addEventListener('selectionchange', () => menu.selCopy && placeSelCopy());
  window.addEventListener('scroll', () => menu.selCopy && placeSelCopy(), true);

  function open(e, items) {
    if (!items.length) return;
    e.preventDefault();
    Object.assign(menu, { items, x: e.clientX, y: e.clientY });
    // 贴着边打开时会伸出屏幕，量出真实尺寸再掰回来
    nextTick(() => {
      const el = document.querySelector('.ctx-menu:not(.ctx-menu-leave-active)');   // 上一个还在放离场动画时不量它
      if (!el) return;
      const r = el.getBoundingClientRect();
      if (r.right > innerWidth - 8) menu.x = Math.max(8, innerWidth - r.width - 8);
      if (r.bottom > innerHeight - 8) menu.y = Math.max(8, innerHeight - r.height - 8);
    });
  }

  // 安卓上长按自己计时（浏览器自己的长按要按半秒以上才发右键事件，太慢）：按住 LONG_MS 不动就弹，
  // 手指挪开 10px 以上算在滚动，不弹。早于浏览器长按就松手的话，后面会跟一次点击，吞掉，不然菜单一出来就被它收掉、气泡还当成点了一下。
  // 在手机上试过，200ms 跟手
  // 弹出以后手指一直按着、等到浏览器自己的长按（约半秒，以浏览器发来的那次右键事件为准，不自己定时长）：收起菜单（有离场动画），
  // 右键事件不拦，浏览器照常在手指那里选字，用户要能选正文里的一部分。所以弹出后到松手前菜单不接触摸（holding），
  // 浏览器的长按落到底下的正文上；以前按下就给这一块挂 menu-press 禁止选字、右键事件也拦掉，浏览器选不了字，现在都不做了。
  // 已经有选区（从菜单的「选择文字」进来、正在拖手柄）时不计时，整个交给浏览器，不然拖手柄拖到一半菜单就弹出来。
  // LONG_MS 和会话区「点一下收起界面」共用（util.js）：弹出时记下 menuPop.at，app.js 松手时看到这一下弹过菜单就不收界面
  let press = null, firedAt = 0, swallow = false;
  const unpress = () => { if (press) clearTimeout(press.timer); press = null; };
  const unhold = () => { menu.holding = false; };
  // 输入框里的选区也算 isCollapsed 为假，但取不出字，不算
  const selecting = () => { const s = getSelection(); return !!s && !s.isCollapsed && s.toString().trim() !== ''; };
  window.addEventListener('click', e => {
    if (!swallow) return;
    swallow = false;
    e.stopPropagation();
    e.preventDefault();
  }, true);
  // 触摸的几个监听写成被动的（键名后缀 Passive，Vue 认这个写法）：满屏气泡都挂着，不被动的话浏览器每次滚动前都要等它们
  function longTouch(handler) {
    return {
      contextmenu: e => {
        if (e._menuSeen) return;   // 里外两层都挂着：最里面那层处理过了
        e._menuSeen = true;
        // 弹出菜单以后一直按着到了浏览器的长按：收起菜单，默认动作（选字）放行
        if (menu.holding) { unhold(); close(); return; }
        if (Date.now() - firedAt < 2000) return e.preventDefault();   // 同一下的补发，不再弹第二次
        if (selecting()) return;
        menuPop.at = performance.now();
        handler(e);
      },
      touchstartPassive: e => {
        // 里外两层都挂着菜单时，手指底下最里面那层说了算（事件往外冒，里层先到）
        if (e._menuPress) return;
        e._menuPress = true;
        unpress();
        unhold();
        if (e.touches.length !== 1 || selecting()) return;
        const { clientX, clientY } = e.touches[0], target = e.target, currentTarget = e.currentTarget;
        press = { x: clientX, y: clientY, timer: setTimeout(() => {
          press = null;
          firedAt = Date.now();
          menuPop.at = performance.now();
          swallow = true;
          buzz('tap');   // 菜单弹出的这一刻振一下，和点按钮一样强
          handler({ target, currentTarget, clientX, clientY, preventDefault() {}, stopPropagation() {} });
          if (menu.items.length) menu.holding = true;
        }, LONG_MS) };
      },
      touchmovePassive: e => {
        const t = e.touches[0];
        if (press && Math.hypot(t.clientX - press.x, t.clientY - press.y) > 10) unpress();
      },
      // 手指挪动以指针事件为准：Chrome 在手指挪出十几像素以前不发 touchmove（触摸的防抖），慢慢拖 200ms 内挪不出那么远，
      // 光看 touchmove 时计时器先到点、菜单照弹（慢慢横拖拉侧边栏时会弹出菜单还振一下）；
      // pointermove 每挪一点都发
      pointermovePassive: e => {
        if (press && e.pointerType === 'touch' && Math.hypot(e.clientX - press.x, e.clientY - press.y) > 10) unpress();
      },
      touchendPassive: () => { unpress(); unhold(); if (swallow) setTimeout(() => (swallow = false), 400); },
      touchcancelPassive: () => { unpress(); unhold(); },
    };
  }

  // 点别处、滚动、按 Esc 都收起（菜单自己吃掉点击，不会自己关掉自己）
  window.addEventListener('click', close);
  window.addEventListener('scroll', close, true);
  window.addEventListener('keydown', e => e.key === 'Escape' && close());

  const api = {
    menu, open, close, say,
    async copy(text, what = '') {
      close();
      const ok = await copyText(text);
      if (ok) say(`已复制${what}`);
      else say('复制失败：浏览器禁止写入剪贴板', { err: true });
      return ok;
    },
    quote(text) {
      close();
      quote(text);
      say('已引用到输入框');
    },
    refill(text) {
      close();
      refill(text);
      say('已放回输入框');
    },
    // 申请卡片的按钮（item-row.js 的 onAsk）：发出「同意」或「不同意」，气泡立刻挂出来，不用另外提示
    answer(text) {
      close();
      return answer?.(text);
    },
    select(el) {
      close();
      const sel = getSelection(), r = document.createRange();
      r.selectNodeContents(el);
      sel.removeAllRanges();
      sel.addRange(r);
      placeSelCopy();
    },
    // 复制的是按下时的选区（手柄拖过就是拖过以后的），复制完收起选区和按钮
    async copySel() {
      const sel = getSelection(), text = sel.toString();
      if (!text) { menu.selCopy = null; return; }
      if (await api.copy(text, '选中的文字')) { sel.removeAllRanges(); menu.selCopy = null; }
    },
    // 电脑上右键；手机上按系统只留一种（安卓上双击是选字复制，菜单弹出来会挡着）：
    // 安卓长按（浏览器发右键事件），双击留给浏览器选字；iPhone、iPad 长按不发右键事件、归系统选字，只能双击
    // （双击还要靠样式挡住浏览器自己的放大）
    on(handler) {
      if (!touch) return { contextmenu: handler };
      return ios ? { contextmenu: handler, dblclick: handler } : longTouch(handler);
    },
  };
  return api;
}

export const ContextMenu = {
  props: ['api'],
  computed: { menu() { return this.api.menu; }, toast() { return toast; }, composerH() { return composerBox.h; } },
  methods: {
    pick(item) { item.run(); },
  },
  template: `
    <teleport to="body">
      <!-- 收起时淡出（ctx-menu 离场）；holding：安卓长按弹出后手指还按着，菜单不接触摸（见 longTouch） -->
      <transition name="ctx-menu">
      <div v-if="menu.items.length" class="ctx-menu dd-panel" :class="{ holding: menu.holding }"
           :style="{ left: menu.x + 'px', top: menu.y + 'px' }" @click.stop @contextmenu.prevent>
        <!-- dot 是标签色点的色相；stateDot 是侧边栏的状态点（unread、attention、run，样子同侧边栏会话行左边那颗）；
             check 是选中的那项，右边打勾（侧边栏的漏斗、标签筛选）；
             tone 给要小心的项上色：warn 橙（关闭其他标签页）、danger 红（删除分组）；
             note 是不能点的一行小字（侧边栏会话的「⋯」最上面写接着聊要花多少），跟着菜单一起淡入 -->
        <template v-for="(it, i) in menu.items" :key="i">
        <p v-if="it.note" class="menu-note">{{ it.note }}</p>
        <button v-else class="dd-item" :class="[{ checked: it.check }, it.tone && 'tone-' + it.tone]" @click="pick(it)">
          <span><i v-if="it.stateDot" class="menu-state" :class="it.stateDot"></i><i v-else-if="it.dot != null" class="menu-dot"
                :style="{ '--h': it.dot }"></i>{{ it.label }}</span>
          <small v-if="it.hint">{{ it.hint }}</small>
          <svg v-if="it.check" class="menu-check" viewBox="0 0 16 16"><path d="M3.5 8.5l3 3 6-7"/></svg>
        </button>
        </template>
      </div>
      </transition>
      <!-- 按下时不让浏览器拿去改选区（不然手指一碰选区就没了、复制不到东西） -->
      <button v-if="menu.selCopy" class="sel-copy" :style="{ left: menu.selCopy.x + 'px', top: menu.selCopy.y + 'px' }"
              @pointerdown.prevent @mousedown.prevent @click.stop="api.copySel()">复制</button>
      <div v-if="toast.text" class="ctx-tip" :class="{ err: toast.err }" :style="{ '--composer-h': composerH + 'px' }" role="status">{{ toast.text }}</div>
    </teleport>`,
};
