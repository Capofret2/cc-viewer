// 主程序：显示设置 + 把各块接起来。具体逻辑都在各自的模块里
const { createApp, ref, computed, watch, nextTick, provide } = Vue;
const { reactive } = Vue;
import { api, persistRef, persistReactive, touch, fileName, clock, kilo, kiloInt, ago, shortModel, modelName, modelTier, modelFamily, say, fail, who, OFFPEAK, buzz, LONG_MS, menuPop, todoSplit, dn } from './util.js';
import { vGrow } from './flow.js';
import { ItemRow, procMark } from './item-row.js';
import { Isle } from './isle.js';
import { fitGlyphs } from './glyph.js';
import { useTabs, openOnServer } from './tabs.js';
import { applyReply } from './state-sync.js';
import { loadQun } from './qun.js';
import { useMinimap } from './minimap.js';
import { useChat, MODE_TIPS } from './chat.js';
import { useSendFix } from './send-fix.js';
import { ComposerText } from './composer-text.js';
import { useSessions } from './sessions.js';
import { useNotify } from './notify.js';
import { useMenu, ContextMenu } from './menu.js';
import { ASK_RE, vMd } from './markdown.js';
import { exportMarkdown } from './export.js';
import { useSearch } from './search.js';
import { TagPicker } from './tag-picker.js';
import { FreshRipple } from './fresh-ripple.js';
import { UiSelect } from './ui-select.js';
import { XxlbLive2d, XxlbCredit, XxlbThemes } from './xxlb.js';
import { AcctTag, acctNumWidth, siteNames } from './acct-tag.js';
import { vPriceTags } from './acct-ptags.js';
import { PALETTE, autoColor, tagStyle, tagHue } from './tag-color.js';
import { useQuota, QuotaBar, QuotaCell, QuotaSegs, ACCOUNT_TYPES, ACCOUNT_TITLES, agyPoolOf } from './quota.js';
import { useReserve, longPress } from './reserve.js';
import { spentText, pointsVer, SpentPts, SplitPop, rateKey, yuanRate, priceStep, callPoints, AVG_CALL, FEN, splitPop } from './points.js';
import { useUsers } from './users.js';
import { GrantPlan } from './plan.js';
import { useStats, LineChart, BarChart } from './stats.js';
import { useLatency, LatencyChart, LatencyDd } from './latency.js';
import { startScreenClock } from './screen-clock.js';
import { startDiagnostics } from './diagnostics.js';
import { useQuotaRound, QuotaPie } from './quota-round.js';
import { useDevices } from './devices.js';
import { useSelfAdd } from './selfadd.js';
import { usePersonas } from './personas.js';
import { useTodos } from './todos.js';
import { useEat, EatPage, EAT_CMDS, eatOn, eatNote } from './eat.js';
import { useReviewBoard, ReviewBoard } from './review-board.js';
import { useVoice } from './voice.js';
import { useAvatar } from './avatar.js';
import { CtxViews, useCtxMap } from './ctx-ring.js';
import { CtxManage } from './ctx-manage.js';
import './ripple.js';   // 点按水波：导入时自己挂到整页上
import { imgView, close as closeImgView } from './img-view.js';   // 正文图片点开看大图：导入时自己挂到整页上
import './web-push.js';   // 前端推送：开发者推了新版，开着的页面当场换样式、换模板，换不了的（变了脚本）不替用户刷新，等用户自己刷新（ops/web_push.py）
import { useBack } from './back.js';
import { groupDrag } from './side-drag.js';
import { tagFit } from './tag-fit.js';

const THEMES = { green: '绿', blue: '蓝', purple: '紫', teal: '青', pink: '粉', amber: '橙' };
// 设置里只剩「附件」能关；工具、系统消息的开关用户说删掉、一直显示（app.js 的 show 读存档时把它们改回 true）
const filterLabels = { attachment: '附件' };

// 侧边栏会话行往右划：露出主题色的底，左边写「置顶」或「取消置顶」（行上的 data-pin），划过 PIN_AT 松手就切换。
// 只认先横着往右走的：越过 10px 时竖着走得多、或者往左，就交给列表滚动和抽屉的往左划收起。横着拖起来以后给滚动区临时写
// overflow-y: hidden 挡住上下滚（同跟手翻页，不靠 preventDefault，监听都是被动的）；长按菜单的计时碰到 touchmove 自己取消。
// 行里的字和盖在上面的药丸由样式按 --pull 挪（style.css「往右划置顶」），松手放过渡弹回；拖过的那一下松手不算点开会话。
// 绑定的值是切换函数，后端不认置顶时给 null，不起手
const PIN_AT = 72;
// 侧边栏正在跟手拖或松手后正在滑（app.js 里 sd 不空）：这时按下去是接住侧边栏，往右拖也是拖侧边栏，行不起手置顶。setup 里换成真的
let sideBusy = () => false;
const pinSwipe = {
  mounted(el, binding) {
    el._pin = binding.value;
    let x0 = 0, y0 = 0, mode = '', armed = false, scroller = null, quiet = 0;
    const pull = v => el.style.setProperty('--pull', `${v}px`);
    el.addEventListener('touchstart', e => {
      mode = el._pin && e.touches.length === 1 && !sideBusy() ? 'wait' : '';
      x0 = e.touches[0].clientX; y0 = e.touches[0].clientY;
    }, { passive: true });
    el.addEventListener('touchmove', e => {
      if (!mode) return;
      const t = e.touches[0], mx = t.clientX - x0, my = t.clientY - y0;
      if (mode === 'wait') {
        if (Math.abs(mx) < 10 && Math.abs(my) < 10) return;
        if (mx <= 0 || Math.abs(my) > mx * 0.7) { mode = ''; return; }
        mode = 'drag';
        x0 = t.clientX;   // 从越过门槛那一刻起算，行不会一开始就跳一下
        scroller = el.closest('.side-scroll');
        if (scroller) scroller.style.overflowY = 'hidden';
        el.classList.remove('pin-back');
        el.classList.add('pulling');
      }
      const raw = Math.max(0, t.clientX - x0);
      armed = raw >= PIN_AT;
      el.classList.toggle('pin-armed', armed);
      pull(armed ? PIN_AT + (raw - PIN_AT) * 0.35 : raw);   // 过了门槛带阻尼
    }, { passive: true });
    const end = done => {
      if (mode !== 'drag') { mode = ''; return; }
      mode = '';
      quiet = Date.now();
      if (scroller) scroller.style.overflowY = '';
      el.classList.remove('pin-armed');
      el.classList.add('pin-back');
      pull(0);
      setTimeout(() => { if (!mode) el.classList.remove('pulling', 'pin-back'); }, 260);
      if (done && armed) el._pin?.();
      armed = false;
    };
    el.addEventListener('touchend', () => end(true), { passive: true });
    el.addEventListener('touchcancel', () => end(false), { passive: true });
    el.addEventListener('click', e => {
      if (Date.now() - quiet < 400) { e.preventDefault(); e.stopImmediatePropagation(); }
    }, true);
  },
  updated(el, binding) { el._pin = binding.value; },
};

createApp({
  components: { Isle, ComposerText, ItemRow, ContextMenu, TagPicker, FreshRipple, UiSelect, XxlbLive2d, XxlbCredit, XxlbThemes, AcctTag, SpentPts, SplitPop, QuotaBar, QuotaCell, QuotaSegs, QuotaPie, CtxViews, CtxManage, GrantPlan, LineChart, BarChart, ReviewBoard , LatencyChart, LatencyDd, EatPage },
  setup() {
    // 设置全都记在这台设备的浏览器里，改了自动写回去
    // 思考默认不显示：CC 不把真正的思考写进记录，这些块基本是空的
    // 工具、系统消息没有开关了：以前关过的存档也一律显示
    const show = persistReactive('show', { tool: true, system: true, attachment: false }, s => ({ ...s, tool: true, system: true }));
    const follow = persistRef('follow', true);
    // 主题色：只换强调色，工具调用的状态色不受影响
    const theme = persistRef('theme', 'green');
    watch(theme, v => { document.documentElement.dataset.theme = v; }, { immediate: true });
    // 性能：常驻 = 切换标签不销毁已经渲染好的内容（切换快，内存多）
    // 「屏幕外不跳过渲染」默认开：两个平台向上惯性滚动都会抽搐，所以默认不省这一下
    // 常驻默认 5 个
    const perf = persistReactive('perf', { keepAlive: true, keepMax: 5, noSkip: true }, saved => ({
      keepAlive: saved.keepAlive,
      keepMax: saved.keepMax,
      // 兼容旧设置：以前存的是反过来的「跳过」
      noSkip: saved.noSkip ?? (saved.skipOffscreen === undefined ? undefined : !saved.skipOffscreen),
    }));
    const KEEP_CHOICES = { 1: '只留当前', 2: '2 个', 3: '3 个', 5: '5 个', 99: '不限' };
    // 常驻几个（含正在看的）：关了常驻就只留当前。没有标签页栏时（没开底部标签页）也按它在后台留着最近打开的几个会话
    const keepN = () => (perf.keepAlive ? perf.keepMax || 5 : 1);

    const { tabs, active, current, scroller, rows, setLog, load, connect, select, close, openTab, openSid,
            loadEarlier, loadLater, loadHead, loadTail, trim, stepTab, ensureLoaded, newFresh, promote, pushQuiet, pushEvery, pushLost,
            retrySync, syncState, pendingText, retryQun, takeBirth } = useTabs({ show, onSettings: () => sessions.loadSettings(),
                                    // 侧边栏随推送下发（server.side_feed_tick）：消息交给 sessions.js，下发着没有由它决定停不停轮询
                                    onSide: msg => (msg.done ? notify.onDone(msg.done) : sessions.onSide(msg)), onSideFeed: on => { sessions.sideFeed.value = on; },
                                    // 推送断过又连上（多半是服务器重启）：侧边栏开着就马上重取第一页，不等下一个 30 秒
                                    onResume: () => sessions.sideOpen.value && !document.hidden && sessions.loadRecent({ flip: true }) });   // 标签页栏一直开着，不用 single
    // 屏幕时间实测（screen-clock.js）：后端有这个功能、登录了才开始记
    startScreenClock({ tabs, current });
    startDiagnostics({ tabs });

    // 常驻：最近看过的几个标签留着已经画好的内容，切过去很快；更早的切走就释放，省内存。
    // 留几个由用户在设置里定
    const seen = ref([]);
    watch(active, id => {
      if (id) seen.value = [id, ...seen.value.filter(x => x !== id)];
    }, { immediate: true });
    // 切标签的翻页动画（像手机桌面翻页）：往右边的标签切，新页面从右边整页滑进来、旧页面往左滑出去，反过来同理。
    // 旧页面要还留着（常驻）才有滑出；关掉标签后跳到邻居、系统要求减少动效时不做。时长和样式里的动画一致
    const SLIDE_MS = 280;
    const slide = reactive({ from: '', to: '', dir: 0 });
    let slideTimer = 0, slideAt = 0;   // slideAt：这一遍翻页动画开始的时刻（sideHidden 看它）
    let skipSlide = false;
    // 跟手翻页时标签页栏的高亮先跟着页面走（哪一页占了一大半就亮哪个），不等停稳 select（不然高亮很迟滞）；空着就是 active
    const pagerOn = ref('');
    watch(active, (id, old) => {
      const order = tabs.value.map(t => t.id), a = order.indexOf(old), b = order.indexOf(id);
      clearTimeout(slideTimer);
      // 跟手翻页已经把新页面拖到位了，不再放一遍翻页动画（见下面跟手翻页的 finish）；看板和控件那排（bar-in 只看 dir）照样按方向滑进来，
      // 和点标签页切换一样有这段动画（这里不能把 dir 也清了）
      if (skipSlide) {
        Object.assign(slide, { from: '', to: '', dir: b > a ? 1 : -1 });
        slideTimer = setTimeout(() => Object.assign(slide, { from: '', to: '', dir: 0 }), SLIDE_MS);
        return;
      }
      if (!old || !id || a < 0 || b < 0 || matchMedia('(prefers-reduced-motion: reduce)').matches) {
        return Object.assign(slide, { from: '', to: '', dir: 0 });
      }
      Object.assign(slide, { from: old, to: id, dir: b > a ? 1 : -1 });
      slideAt = performance.now();
      slideTimer = setTimeout(() => {
        Object.assign(slide, { from: '', to: '', dir: 0 });
        buzz('settle');   // 会话区左右滑到位（点标签页切过来的；跟手翻页的在 finish 里振）
      }, SLIDE_MS);
    });
    // 正在看的标签页一换（点、滑、新开），标签页栏就横滚到把它整个露出来、两边留一点空；本来就看得见的不动
    // （不然手机上滑到右边的标签页时，它的标签已经不在可见区域了）。自己算着滚 .tabs，不用 scrollIntoView，免得把页面也带着滚
    watch(() => pagerOn.value || active.value, () => {
      const el = document.querySelector('.tabbar .tab.on'), box = el?.parentElement;
      if (!box) return;
      const r = el.getBoundingClientRect(), b = box.getBoundingClientRect(), pad = 16;
      const by = r.left < b.left + pad ? r.left - b.left - pad : r.right > b.right - pad ? r.right - b.right + pad : 0;
      const smooth = !matchMedia('(prefers-reduced-motion: reduce)').matches;
      if (by) box.scrollBy({ left: by, behavior: smooth ? 'smooth' : 'auto' });
    }, { flush: 'post' });
    const keepShown = tab => {
      if (tab.id === slide.from) return true;   // 正在滑出去的那页，滑完再藏
      if (tab.id === active.value) return true;
      if (!perf.keepAlive) return false;
      const at = seen.value.indexOf(tab.id);
      return at >= 0 && at < keepN();
    };

    // 窄屏（和样式里的 max-width: 760px 同一条线）：可见范围那一格要不要搬到上看板，转屏、拖窗口时跟着变
    const narrowMq = matchMedia('(max-width: 760px)');
    const narrow = ref(narrowMq.matches);
    narrowMq.addEventListener('change', e => (narrow.value = e.matches));

    // 手机上在弹出的卡片（找话、改名、选文件夹……都在 .mask 里）里打字时，输入法把整页压矮，底下的对话、输入框、
    // 标签页栏也跟着往上挤。这时把主界面钉在键盘弹出前的高度（html.kb-freeze、--app-h），
    // 只让卡片随键盘上移；钉在屏幕底边的标签页栏按 --kb（键盘挡掉的高度）往下补回去。
    // 键盘收完、焦点也不在卡片里了才松开，焦点刚离开时键盘还在收，马上松开主界面会先被压一下再弹回来
    {
      const root = document.documentElement;
      let h0 = 0, w0 = 0;
      const inCard = () => !!document.activeElement?.closest?.('.mask');
      const release = () => {
        h0 = 0;
        root.classList.remove('kb-freeze');
        root.style.removeProperty('--app-h');
        root.style.removeProperty('--kb');
      };
      addEventListener('focusin', e => {
        if (h0 || !narrow.value || !e.target.closest?.('.mask') || !e.target.matches('input, textarea, [contenteditable]')) return;
        h0 = innerHeight; w0 = innerWidth;   // focusin 先于键盘弹出，这时量的还是完整高度
        root.style.setProperty('--app-h', `${h0}px`);
        root.classList.add('kb-freeze');
      });
      const settle = () => {
        if (!h0) return;
        if (innerWidth !== w0) return release();   // 转屏了，原来量的高度不再作数
        const kb = Math.max(0, h0 - innerHeight);
        root.style.setProperty('--kb', `${kb}px`);
        if (kb < 2 && !inCard()) release();
      };
      addEventListener('resize', settle);
      // 焦点离开卡片：键盘本来就没弹（外接键盘）或者已经收了，就不会再有 resize，在这里收尾
      addEventListener('focusout', () => setTimeout(settle));
    }

    // 手机上点输入框：输入法弹出时页面要等浏览器改了视口才跟着变矮，比输入法慢一拍、还是一下子跳上去的。
    // 改成一获得焦点就把输入框（连同底下那排小标签、回到顶部 / 底部两个按钮，停在最底下时连整段对话，最后几条跟着上移、不被盖住）
    // 用 transform 往上推，推多少按这台设备上次量到的输入法高度（localStorage，横竖屏分开记）；浏览器真的改了视口以后按实际高度校准
    // （还在动就从眼下的位置接着过去），推到位了再一次性把主界面的高度（--app-h，html.kb-lift）收矮、去掉 transform，画面不变。
    // 收起时反过来：先把高度放回去，再让这些东西从原来的高处落回；按返回键收起输入法（焦点还在）就等视口变高了再落。
    // 以前直接动画主界面的高度，每一帧整页重排，手机上不丝滑：现在动画期间只动 transform，开头、结尾各排一次，
    // 节奏和权限栏弹出卡片一样带一点回弹。第一次用还没记过高度，照旧等视口变了再动画过去。
    // 记下的高度只管起头：切成只有悬浮窗的语音输入时视口根本不变矮，推上去等不到 resize 就一直悬着。
    // 所以先推以后过 WAIT 视口还没变矮，就落回原处、把高度记成没量过；输入法开着时切到语音、再切回键盘，也都按视口实际变化跟着走
    {
      // 底部标签页栏不跟着上移：它钉在视口底边，视口变矮时用 --kb（视口实际矮了多少）往下补回去、躲在输入法后面；
      // 输入框底下给它让出的那截（--tabbar-h）也一起沉到输入法后面：往上推的量少推这么多（th），主界面多出来的被 body 按视口裁掉
      const root = document.documentElement, KEY = 'cc-kb-h', DUR = 420, WAIT = 1000, EASE = 'cubic-bezier(0.3, 1.18, 0.5, 1)';
      let h0 = 0, w0 = 0, th = 0, stick = false, shutting = false, lifted = 0, aim = 0, moving = false, anims = [], els = [], token = 0, waitT = 0;
      let fh = innerHeight, fw = innerWidth;   // 没在打字时最近一次的完整视口，焦点不动、输入法自己弹出来（从语音切回键盘）时拿它当 h0
      const known = () => +(JSON.parse(localStorage.getItem(KEY) || '{}')[innerWidth > innerHeight ? 'land' : 'port'] || 0);
      const remember = kb => {
        const all = JSON.parse(localStorage.getItem(KEY) || '{}');
        all[w0 > h0 ? 'land' : 'port'] = Math.round(kb);
        localStorage.setItem(KEY, JSON.stringify(all));
      };
      const inComposer = el => !!el?.closest?.('form.composer') && el.matches('textarea');
      const atEnd = () => { const el = scroller.value; return !!el && el.scrollHeight - el.scrollTop - el.clientHeight < 80; };
      // 要跟着动的几样：输入框、底下那排小标签和它底下的淡出、回到顶部 / 底部，停在最底下时还有整段对话
      const parts = () => {
        const log = scroller.value, wrap = log?.closest('.logwrap');
        if (!log) return [];
        return [...log.querySelectorAll(':scope > form.composer, :scope > .tools-slot, :scope > .tools-fade'),
                ...(wrap ? wrap.querySelectorAll(':scope > .to-jump') : []),
                ...(stick ? [log.querySelector(':scope > .log-body')] : [])].filter(Boolean);
      };
      // 新会话页上不能整段推的几样（不然问候先跟着上去、键盘到位又往下瞬移，云等键盘到位才瞬移上去）：
      // 颜文字和问候在输入框上面那块空里上下居中，云按对话区的百分比贴着底摆，终点都跟着主界面的高度变，和输入框推的不是一个量。
      // 手机上工作区、标签、人设卡这些选项（.fresh-opts-in 的各块）也排在输入框上面，一样按自然位置跟着挪
      const floaters = () => {
        const log = scroller.value, wrap = log?.closest('.logwrap');
        if (!log?.querySelector(':scope > .log-body > .fresh')) return [];
        return [...log.querySelectorAll(':scope > .log-body > .fresh :is(.kao, .fresh-hi, .fresh-opts-in > *)'),
                ...(wrap ? wrap.querySelectorAll(':scope > .fresh-clouds > i') : [])];
      };
      const offsetOf = e => new DOMMatrixReadOnly(getComputedStyle(e).transform).m42;
      const stop = () => { anims.forEach(a => a.cancel()); anims = []; moving = false; };
      // 整段对话推多高不能照搬输入框的量：收矮以后滚到底，对话实际上移的是滚动量的变化。消息少、一屏装得下时根本滚不动，
      // 对话原地不动，照输入框的量推上去，收矮那一下就瞬间落回原处（手机上消息少的会话点输入框，正文会抬起又一下子掉下来）。
      // 同一帧里把主界面临时改成收矮后的高度，量那时滚到底的位置再改回来，只排版不画
      const logLift = to => {
        const log = scroller.value;
        if (!to || !log) return 0;
        const keep = root.style.getPropertyValue('--app-h');
        root.style.setProperty('--app-h', `${h0 - to}px`);
        const end = log.scrollHeight - log.clientHeight;
        root.style.setProperty('--app-h', keep);
        return Math.max(0, end - log.scrollTop);
      };
      // 从眼下的位置（各自此刻的 transform，或者统一给的 from；整段对话另给 bodyFrom）动画挪到比排版位置高 to 像素
      // （整段对话按 logLift 挪），挪完调 then
      const slide = (to, then, from, bodyFrom) => {
        const body = els.find(e => e.classList.contains('log-body')), bto = body ? logLift(to) : to;
        const t = ++token, start = els.map(e => (e === body && bodyFrom != null ? bodyFrom : from ?? offsetOf(e)));
        stop();
        aim = to; moving = true;
        const dur = matchMedia('(prefers-reduced-motion: reduce)').matches ? 1 : DUR;
        anims = els.map((e, i) => e.animate([{ transform: `translateY(${start[i]}px)` }, { transform: `translateY(${e === body ? -bto : -to}px)` }],
                                            { duration: dur, easing: EASE, fill: 'forwards' }));
        anims.push(...floatAnims(to, start, dur, bto));
        Promise.all(anims.map(a => a.finished)).then(() => { if (t === token) { moving = false; then?.(); } }, () => {});
      };
      // 新会话页那几样跟着一起挪：同一帧里把主界面临时改成起点、终点那两个高度（输入框此刻推高了多少、要推到多少），量它们的自然位置再改回来，
      // 只排版不画，屏幕上看不出来；然后从起点位置挪到终点位置，曲线、时长和输入框一样。主界面真的改成终点高度（commit、落完交还）时它们正好在自然位置上。
      // 在 .log-body 里的（颜文字、问候）停在最底下时还跟着整段一起推（推 bto），这一截要扣掉；云要缩放（宽高按百分比变），以左上角为原点
      function floatAnims(to, start, dur, bto) {
        const fl = floaters();
        if (!fl.length) return [];
        const ci = els.findIndex(e => e.matches('form.composer')), lb = els.findIndex(e => e.classList.contains('log-body'));
        const was = ci < 0 ? 0 : -start[ci];
        const keep = root.style.getPropertyValue('--app-h');
        const base = fl.map(e => e.getBoundingClientRect());
        const at = h => { root.style.setProperty('--app-h', `${h}px`); return fl.map(e => e.getBoundingClientRect()); };
        const a = at(h0 - was), b = at(h0 - to);
        root.style.setProperty('--app-h', keep);
        return fl.map((e, i) => {
          const o = base[i], inLog = lb >= 0 && els[lb].contains(e);
          const key = (r, logOff) => (e.tagName === 'I'
            ? { transform: `translate(${r.left - o.left}px, ${r.top - o.top}px) scale(${r.width / o.width}, ${r.height / o.height})`, transformOrigin: '0 0' }
            : { transform: `translateY(${r.top - o.top - (inLog ? logOff : 0)}px)` });
          return e.animate([key(a[i], lb >= 0 ? start[lb] : 0), key(b[i], -bto)], { duration: dur, easing: EASE, fill: 'forwards' });
        });
      }
      const release = () => {
        stop();
        clearTimeout(waitT);
        h0 = 0; shutting = false; lifted = 0; aim = 0; els = [];
        root.classList.remove('kb-lift');
        root.style.removeProperty('--app-h');
        root.style.removeProperty('--kb');
      };
      // 推到位、浏览器也改好了视口：主界面收矮这么多、去掉 transform、停在底部的滚到底，同一帧里做完，画面不变。
      // 视口还没变（输入法还没真弹出来）就先推着，等 resize
      const commit = () => {
        if (shutting || h0 - innerHeight < 80) return;
        lifted = aim;
        root.style.setProperty('--app-h', `${h0 - lifted}px`);
        stop();
        if (stick && scroller.value) scroller.value.scrollTop = scroller.value.scrollHeight;
      };
      // 落回：已经收矮了就先把高度放回去（停在底部的滚到底），再让这几样从原来的高处落下来；还在往上推的半路就从眼下的位置落
      const finish = () => { if (innerHeight >= h0 - 2) release(); };   // 输入法也收完了才交还；还没收完等 resize
      const down = () => {
        if (!h0 || shutting) return;
        shutting = true;
        clearTimeout(waitT);
        const was = lifted;
        stick = atEnd();
        els = parts();
        if (!was) return slide(0, finish);
        // 整段对话从哪里落：放回高度、滚到底以后滚动量少了多少，就从高这么多的地方落（一屏装得下、滚不动时就是原地，不先跳上去）
        const s1 = scroller.value?.scrollTop ?? 0;
        root.style.setProperty('--app-h', `${h0}px`);
        lifted = 0;
        stop();
        if (stick && scroller.value) scroller.value.scrollTop = scroller.value.scrollHeight;
        slide(0, finish, -was, (scroller.value?.scrollTop ?? 0) - s1);
      };
      const begin = (h, w) => {
        h0 = h; w0 = w;
        th = parseFloat(getComputedStyle(root).getPropertyValue('--tabbar-h')) || 0;
        root.style.setProperty('--app-h', `${h0}px`);
        root.classList.add('kb-lift');
      };
      const lift = e => {
        if (!narrow.value || !inComposer(e.target) || root.classList.contains('kb-freeze')) return;
        if (h0 && !shutting) return;   // 已经推上去了
        if (!h0) begin(innerHeight, innerWidth);   // focusin 先于输入法弹出，这时量的还是完整高度
        shutting = false;
        stick = atEnd();
        els = parts();
        const kb = known();
        if (!kb) return;
        slide(Math.max(0, kb - th), commit);
        // 过了 WAIT 视口还没变矮：这回的输入法不占地方（悬浮的语音输入之类），落回去，记成没量过，下次点输入框不先推、等视口真变了再动画
        clearTimeout(waitT);
        waitT = setTimeout(() => {
          if (!h0 || shutting || lifted || h0 - innerHeight >= 80) return;
          remember(0);
          down();
        }, WAIT);
      };
      addEventListener('focusin', lift);
      // 按返回键收起输入法时焦点还留在输入框里，再点它不会有 focusin，输入法照样弹出来：这时按点完的那一下（click）算。
      // 不能按按下（pointerdown）算：手机上按下以后才补发 mousedown，这时界面已经开始往上收，mousedown 落到了输入框外面，
      // 焦点被拿走、又往下放，要点两下才能打字，界面还上下抽一下
      addEventListener('click', e => { if (!h0 && e.target === document.activeElement) lift(e); });
      addEventListener('focusout', () => setTimeout(() => {
        if (h0 && !inComposer(document.activeElement)) down();   // 焦点又回到输入框（点了发送之类）就不落
      }));
      addEventListener('resize', () => {
        if (!h0) {
          // 焦点一直在输入框里、输入法自己弹了出来（开着时切到语音，前面已经落回交还了，现在又切回键盘）：没有 focusin，按视口变矮接上
          if (narrow.value && inComposer(document.activeElement) && !root.classList.contains('kb-freeze')
              && innerWidth === fw && fh - innerHeight > 80) {
            begin(fh, fw);
            stick = atEnd();
            els = parts();
          } else {
            fh = innerHeight; fw = innerWidth;
            return;
          }
        }
        if (innerWidth !== w0) return release();   // 转屏了，原来量的高度不再作数
        const kb = h0 - innerHeight;
        root.style.setProperty('--kb', `${Math.max(0, kb)}px`);
        if (kb > 80 && !shutting) {   // 输入法弹出来了：记下高度，按实际校准
          clearTimeout(waitT);
          remember(kb);
          const L = Math.max(0, kb - th);
          if (lifted) {   // 已经收矮过、高度又变了（换了输入法）：直接按新的来
            if (Math.abs(L - lifted) >= 1) { lifted = aim = L; root.style.setProperty('--app-h', `${h0 - L}px`); }
          } else if (Math.abs(L - aim) >= 1) slide(L, commit);
          else if (!moving) commit();   // 猜的高度刚好对、早就推到位了，只差视口
          return;
        }
        if (kb < 2) shutting ? !moving && release() : down();   // 输入法收完了；焦点还在（按了返回键）就从这里开始落
      });
    }

    // 手机上往右划打开侧边栏（手不用去够左上角的两条横线）。
    // 按起手位置分开，见下面。
    // 宽松一点：哪里起手都行、不用贴着屏幕边，方向偏水平（竖着走的不到横着走的七成）。窄屏上是跟手拉出来的（startSideDrag，见下面）；
    // 宽屏常驻的收着时划过 50px、0.8 秒内就算（swipeDir）。
    // 在输入框、弹出的卡片和下拉、本身能左右滚的地方（宽到要滚的代码块、表格，hScrolls 认）上划不算，那些地方的手指要留给它们自己；
    // 代码块、表格本身不进 NO_SWIPE：窄的不用滚，在上面照样能划开（不然正文表格上右滑拉不出侧边栏）。
    // 往右划两头都要，按起手的位置分开：输入框顶边往下（输入框、底下那排小标签）
    // 左右划切标签页，上面和中间往右划打开会话栏，窄屏往左划打开账号栏。标签页栏本身不算（它不在对话区里，触摸到不了这里），留给它自己横滚。
    // 这时输入框没在打字（没有焦点）也能起手，在打字时照旧留给移光标、选字
    let swipe = null;
    // 吃什么页的地图、地图上那一叠卡片、弹出的店铺页和分享（eat.js）：手指留给拖地图、翻卡片、滚照片
    const NO_SWIPE = '.tool-wrap, textarea, input, .dd-panel, .ui-select-list, .plus-menu, .eat-map, .eat-deck, .eat-mask';
    // 手指底下到 stop 为止，有没有能左右滚的
    function hScrolls(el, stop) {
      for (; el && el !== stop; el = el.parentElement) {
        if (el.scrollWidth > el.clientWidth + 1 && /auto|scroll/.test(getComputedStyle(el).overflowX)) return true;
      }
      return false;
    }
    const swipeStart = (e, account = false) => {
      const ta = e.target.closest('form.composer textarea');
      const free = account ? !e.target.closest('textarea, input, .ui-select-list, .plus-menu')
        : !e.target.closest(NO_SWIPE) || (ta && ta !== document.activeElement);
      const y = e.touches[0]?.clientY;
      swipe = e.touches.length === 1 && free && !hScrolls(e.target, e.currentTarget)
        ? { x: e.touches[0].clientX, y, t: Date.now(), low: lowZone(e.currentTarget, y) } : null;
    };
    // 起手在不在输入框顶边往下
    function lowZone(main, y) {
      const box = main.querySelector?.('form.composer');
      return !!box && y >= box.getBoundingClientRect().top;
    }
    // 返回这一下算不算宽松的横划：1 往右、-1 往左、0 不算
    function swipeDir(e) {
      if (!swipe) return 0;
      const t = e.changedTouches[0];
      const dx = t.clientX - swipe.x, dy = t.clientY - swipe.y;
      return Date.now() - swipe.t < 800 && Math.abs(dx) > 50 && Math.abs(dy) < Math.abs(dx) * 0.7 ? Math.sign(dx) : 0;
    }
    // 跟手翻页的弹簧还没停稳时手指按下：当场接住（见下面 grab）。pager 只在有标签页栏、正在翻页时才有，别的时候只多这一下判空
    const onTouchStart = e => {
      if (e.touches.length !== 1 && sd?.drag) sideRelease(0, true);
      swipeStart(e);
      if (pager && !pager.drag && swipe && canDragTabs()) grab(e);
    };
    // 侧边栏（抽屉的时候）里往左拖收起，和往右拖拉出一样跟手（见下面 startSideDrag）：侧边栏跟着手指往回缩，
    // 松手按还露着多少定，过一半留着、不到一半收起，甩一下按甩的方向。在右边压暗的那条缝上起手也算；往右拖留给会话行的置顶（pinSwipe）。
    // 宽屏常驻的只有点两条横线才收。松手后还在滑的时候手指一按就当场接住（grabSide），停在手指底下，往左往右都能接着拖。
    // 按下没挪（不到 GRAB_PX，tapOnly）就抬手的是在点东西（比如划开以后马上点会话行的「⋯」）：接着朝原来的方向滑完，这一下的点击照常放行。
    // 以前一律当拖松手、按停在哪儿判开收，还把随后的点击吞掉（sideQuiet），只剩水波、得等滑完再点一次
    const GRAB_PX = 6;
    // 甩开侧边栏以后紧跟的那一下点按，浏览器（Chrome）当成按停甩出来的惯性吃掉，不发 click：一样只剩水波、点了没反应。
    // 慢慢拖开、停稳再松手的没有惯性，不受影响；甩开后 400ms 以内点才会被吃。
    // 所以甩开（sideRelease）后 FLUNG_MS 内在侧边栏里的点按记下来（sideTap）：按下没挪、LONG_MS 内抬起（再长是长按，归长按菜单），
    // 抬起后等 TAP_LATE 还没等到 click 的，替浏览器在按下的那个元素上补发一个；等到了（sideClicks 变了）就什么都不做，不会点两下
    const FLUNG_MS = 600, TAP_LATE = 100;
    let flungAt = -Infinity, sideTap = null, sideClicks = 0;
    const onSideTouchStart = e => {
      const right = e.currentTarget.classList.contains('acct-drawer-wrap');
      swipeStart(e, right);
      if (e.touches.length !== 1 && sd?.drag) sideRelease(0, true);
      if (sd?.anim && sd.right === right && swipe && e.touches.length === 1) { grabSide(e); sd.tapOnly = true; }
      const t = e.touches[0];
      sideTap = e.touches.length === 1 && performance.now() - flungAt < FLUNG_MS
        ? { x: t.clientX, y: t.clientY, at: performance.now(), target: e.target } : null;
    };
    // 接住那一下松手以后浏览器还会补一个点按，别让它落到压暗处（收起）或者会话行（打开会话）上
    let sideQuiet = 0;
    const onSideClickCapture = e => {
      sideClicks++;
      if (Date.now() - sideQuiet < 400) { e.preventDefault(); e.stopPropagation(); }
    };
    const onSideTouchMove = e => {
      if (e.touches.length !== 1) { sideTap = null; if (sd?.drag) sideRelease(0, true); return; }
      if (sideTap && Math.hypot(e.touches[0].clientX - sideTap.x, e.touches[0].clientY - sideTap.y) > 10) sideTap = null;
      if (!swipe || swipe.noDrag || e.touches.length !== 1) return;
      const t = e.touches[0];
      const dx = t.clientX - swipe.x, dy = t.clientY - swipe.y;
      if (sd?.drag) {
        if (sd.tapOnly && Math.hypot(dx, dy) >= GRAB_PX) sd.tapOnly = false;
        return sideMove(t.clientX);
      }
      if (Math.abs(dx) < 10 && Math.abs(dy) < 10) return;
      const right = e.currentTarget.classList.contains('acct-drawer-wrap'), dir = right ? -1 : 1;
      if (dx * dir >= 0 || Math.abs(dy) >= Math.abs(dx) * 0.7 || sd || sessions.sideWide.value || !drawerOpen(right)
          || !startSideDrag(e.currentTarget.querySelector(right ? '.acct-body' : '.side-scroll'), t.clientX, true, right)) swipe.noDrag = true;
    };
    const onSideTouchEnd = e => {
      if (sd?.drag) sideRelease(e.changedTouches[0].clientX, false, sd.tapOnly);
      swipe = null;
      const tap = sideTap, seen = sideClicks;
      sideTap = null;
      if (!tap || performance.now() - tap.at >= LONG_MS || Date.now() - sideQuiet < 400) return;
      setTimeout(() => {
        if (sideClicks !== seen || !tap.target.isConnected) return;
        tap.target.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true, view: window, clientX: tap.x, clientY: tap.y }));
      }, TAP_LATE);
    };
    const onSideTouchCancel = () => {
      if (sd?.drag) sideRelease(0, true);
      swipe = null;
      sideTap = null;
    };
    // 跟手翻页（像手机桌面一样能中途接住、能连着快速翻）。
    // 能切标签页的地方（输入框往下那块）一横着拖，页面就跟着手指走，两边的标签页跟着露出来
    // （已经收掉的先拿「正在打开」那一页顶上）；第一个、最后一个再往外拉带阻尼。
    // 做法是一个小翻页器 pager：所有页面的位置由一个连续的数 p 定（起手时正在看的那页是 0，单位是一整页，往左拖变大），
    // 第 k 页（标签页序号 i0 + k）摆在 (k − p) 页宽的地方。松手后按甩的速度定停在哪一页（release），用临界阻尼的弹簧一帧帧推过去（settle）；
    // 弹簧没停稳时手指一按就当场接住、接着拖（grab），连着甩几下就一页页往后翻。只有停稳的那一页才真正 select 过去
    // （中途路过的只露脸，不切、不加载），翻完撤掉手写的样式（finish）。
    // 不卡的几样做法：
    // - 触摸移动、取消的监听是被动的（index.html 里 v-on="dragOn"）；
    //   拖起来以后挡住上下滚动靠给当前页临时写 overflow-y: hidden，不靠 preventDefault
    // - 露着的页面标成 will-change: transform，各自一层由合成器挪，不重绘；拖的时候位置一帧只写一次（requestAnimationFrame）
    // - 从越过 10px 门槛那一刻起算位移，页面不会一开始就跳一下
    const peeks = ref([]);   // 要露脸却没有画好内容的标签页编号，各拿一页「正在打开」顶上
    let pager = null;
    const SPRING = 0.02;     // 弹簧的角频率（每毫秒）：临界阻尼，两三百毫秒停稳
    const canDragTabs = () => !sessions.sideOpen.value && !acctDrawerOpen.value && !acctDrag.value && swipe.low;
    // 往右划拉出侧边栏是跟手的：横着往右拖起来以后，侧边栏从左边跟着手指露出来，拖多远露多少，压暗的那层跟着加深；
    // 松手按露出来的多少定：过了一半就打开，不到一半收回去；轻轻一甩（过 0.3px/ms）按甩的方向算，原来那样短短一划照样能打开。
    // 只在窄屏的抽屉上这样，宽屏常驻的往右划照旧直接打开。拖的时候靠 sideDrag 让侧边栏先露出来，松手定了打开才置上 sideOpen，
    // 收回去的那一下不算打开过，返回键的历史不多记一步。位置写在侧边栏那几层的行内样式上，盖过 side-in 的进场样式，一帧只写一次；
    // 拖的时候同跟手翻页一样给当前页临时写 overflow-y: hidden，页面不跟着上下滚。
    // 慢慢拖不发抖：侧边栏、压暗、阴影都标上 will-change 各占一层，由合成器挪、调透明度，
    // 不每帧重画（不标的话拖的时候每一帧都要重画）；拖的时候不去取最近的会话，
    // 免得结果半路回来、重画列表卡几帧，松手打开时 openSide 再取；对话区是 touch-action: pan-y（style.css），横着起手浏览器不当成滚动接走。
    // 阴影是单独一层 .side-glow，透明度跟着露出的比例走：收着时侧边栏挪出屏幕，阴影不会在屏幕边上多留一条再一下子没了
    const sideDrag = ref(false), acctDrag = ref(false);
    // 左右共用同一套跟手、速度判定、接住和就位反馈；只有方向与开关不同。
    const drawerOpen = right => right ? acctDrawerOpen.value : sessions.sideOpen.value;
    const drawerDrag = right => right ? acctDrag : sideDrag;
    // 正在拖（drag）或松手后正在滑到位（anim）的这一下。滑的时候手指按在侧边栏、压暗处上就接住（不然收回的半路没法往右拉；按住没挪就抬手的是点击，接着滑完、点击照常放行）；
    // 收起的滑到屏幕外就清空、整层放开触摸（pointer-events: none），手指马上落回对话区能再拉出来，不等 side-in 的退场放完
    let sd = null;
    let hiding = null, hideTimer = 0;   // 收起滑完、等退场放完再撤行内样式的那一下
    sideBusy = () => !!sd;
    const SIDE_MS = 260;   // 和 style.css 里 side-in 的时长一样
    const canDragSide = dx => dx > 0 && !sd && !sessions.sideWide.value && !sessions.sideOpen.value && !acctDrawerOpen.value && !swipe.low;
    const canDragAccount = (dx, page) => dx < 0 && !sd && !sessions.sideWide.value && !sessions.sideOpen.value && !acctDrawerOpen.value
      && !swipe.low && page.matches('main.log') && !readonly.value && !!current.value && !!document.querySelector('.acct-chip');
    function sideReset(g) {
      if (g.side) Object.assign(g.side.style, { transition: '', transform: '', willChange: '' });
      for (const el of [g.shade, g.glow]) if (el) Object.assign(el.style, { transition: '', opacity: '', willChange: '' });
      if (g.wrap) g.wrap.style.pointerEvents = '';
    }
    function stopHiding() {
      clearTimeout(hideTimer);
      hideTimer = 0;
      hiding = null;
    }
    // 侧边栏呼出、收回滑到位（index.html 的 side-in 放完）振一下。跟手拖的那一下由 sideRelease 在滑到位时振：
    // 拖起来那一刻 v-show 就放了一遍进场（被行内样式盖住，看不见），放完时还在拖或在滑（sd 还在），不振；
    // 拖着收起的，滑到屏幕外已经振过，之后 v-show 再放的那遍退场也不振（dragHid，放完或又打开时清掉）
    // 点按钮振一下（util.js 的 buzz）：整页在捕获阶段统一挂一个，所有按钮、当按钮用的元素（role="button"）、拨动开关都算，
    // 不用一个个去加，以后新加的按钮自动就有。语音键按下那一刻自己振（voice.js 的 voiceDown），这里跳过它，不振两下；
    // 点拨动开关时浏览器还会替里面的勾选框再发一次 click，那一次也跳过。
    // 点会话、新会话不振：侧边栏里的会话行、标签页、全部会话的卡片、分身药丸卡片里的行和「返回主会话」、几处新会话按钮（NO_TAP）；
    // 换过去以后侧边栏收回、会话区左右滑到位时照样振（sideSettled、sideHidden、翻页动画放完），两样同时到位只振翻页那下
    const NO_TAP = '.voice, .side-sess, button.tab, button.card, .fam-row, .fam-back, .tab-new, .new-btn, .side-new:not(.side-todo)';
    document.addEventListener('click', e => {
      const el = e.target.closest?.('button, [role="button"], .switch');
      // 认的是点中的那颗按钮自己：会话行里的「⋯」照样振
      if (el && !el.matches(NO_TAP) && !e.target.matches('.switch input')) buzz('tap');
    }, true);
    // 一甩就开的那一下拖加滑可能比进场还短，进场放完时 sd 已经没了：刚由 sideRelease 振过的（settledAt）也不再振
    const sideFeedback = [{ hid: false, at: 0 }, { hid: false, at: 0 }];
    function sideSettled(right = false) {
      const f = sideFeedback[+right];
      if (f.hid) return void (f.hid = false);
      if ((!sd || sd.right !== right) && performance.now() - f.at > 200) buzz('settle');
    }
    // 收起放完：在侧边栏里点会话、新会话时，侧边栏收起和会话区翻页几乎同时到位，只振翻页那一下。
    // 翻页是同一下点出来的，开始得和收起一样早、早半拍到位，所以看翻页是不是刚开始过；没开底部标签页没有翻页，照旧振收起这一下
    function sideHidden(right = false) {
      if (!right && performance.now() - slideAt < SLIDE_MS + 400) return void (sideFeedback[0].hid = false);
      sideSettled(right);
    }
    // 退场还没放完又点两条横线打开了：马上撤掉收着时的样式，照常放进场。
    // sessions 在下面才建好，watch 会当场读一次 getter，所以等 setup 跑完再挂（直接挂会让整个页面起不来）
    nextTick(() => watch(() => sessions.sideOpen.value, v => {
      if (v && hiding && !hiding.right && !sd) { sideReset(hiding); stopHiding(); }
      if (v) sideFeedback[0].hid = false;   // 退场被打断，不会放完
    }));
    // closing：在开着的侧边栏上往左拖收起。它本来就显示着，当场找到、量好宽度，从整张露着（off 取宽度）起算；
    // 拖的时候同样置上 sideDrag，松手定了收起、sideOpen 先落下，侧边栏也照样留着滑完再藏。返回假就是没找到侧边栏，这一下不拖
    function startSideDrag(page, x, closing, right = false) {
      if (right) acctWarm();
      else if (!closing) sessions.sideView.value = 'main';
      if (hiding && hiding.right !== right) sideReset(hiding);
      stopHiding();   // 上一下的退场还没放完：样式归这一下管，不再撤
      drawerDrag(right).value = true;
      // 起手越过门槛的这一点也记进速度历史：短短一甩可能只再来一两个触摸点，不记它就算不出速度、甩不动
      sd = { drag: true, closing, right, dir: right ? -1 : 1, x0: x, page, off: closing ? Infinity : 0, w: 0, hist: [{ x, t: performance.now() }], frame: 0, side: null, shade: null, glow: null };
      if (closing) {
        sideRender();
        if (!sd.side) { sd = null; drawerDrag(right).value = false; return false; }
        sd.off = sd.w;
      }
      if (page) page.style.overflowY = 'hidden';
      return true;
    }
    // 拉出来时侧边栏是 sideDrag 置上以后才显示的，第一帧再找它、量宽度
    function sideRender() {
      const g = sd;
      g.frame = 0;
      if (!g.side) {
        const wrap = document.querySelector(g.right ? '.acct-drawer-wrap' : '.side-wrap');
        g.side = wrap?.querySelector(':scope > .side');
        g.shade = wrap?.querySelector(':scope > .side-shade');
        g.glow = g.side?.querySelector(':scope > .side-glow');
        if (!g.side || !g.shade || !g.glow) return void (g.side = null);
        g.wrap = g.side.parentElement;
        g.wrap.style.pointerEvents = '';
        g.w = g.side.offsetWidth || 1;
        Object.assign(g.side.style, { transition: 'none', willChange: 'transform' });
        for (const el of [g.shade, g.glow]) Object.assign(el.style, { transition: 'none', willChange: 'opacity' });
      }
      // 首次呼出时价签才量好宽度，运动外壳随之扩展；只读布局尺寸，不逐帧重排。
      if (g.right) g.w = g.side.offsetWidth || 1;
      const off = Math.min(g.off, g.w);
      g.side.style.transform = `translateX(${g.dir * (off - g.w)}px)`;
      g.shade.style.opacity = g.glow.style.opacity = off / g.w;
    }
    // 滑到半路被接住：停在这一帧的位置（读过渡算到哪儿了），撤掉过渡，这一下直接算拖，往哪边都跟（free），不用再过 10px 门槛
    function grabSide(e) {
      const g = sd, x = e.touches[0].clientX;
      clearTimeout(g.timer);
      g.anim = false;
      g.off = Math.max(0, Math.min(g.w, g.w + g.dir * new DOMMatrix(getComputedStyle(g.side).transform).m41));
      for (const el of [g.side, g.shade, g.glow]) el.style.transition = 'none';
      sideRender();
      Object.assign(g, { drag: true, free: true, grabbed: true, x0: x, off0: g.off, hist: [{ x, t: performance.now() }],
                         page: e.currentTarget.querySelector(g.right ? '.acct-body' : '.side-scroll') });
      if (g.page) g.page.style.overflowY = 'hidden';
      drawerDrag(g.right).value = true;
    }
    function sideMove(x) {
      const g = sd, now = performance.now();
      const dx = g.dir * (x - g.x0);
      g.off = g.free ? Math.max(0, Math.min(g.w, g.off0 + dx))
        : g.closing ? Math.max(0, g.w + Math.min(0, dx)) : Math.max(0, dx);
      g.hist.push({ x, t: now });
      while (g.hist.length > 2 && now - g.hist[0].t > 100) g.hist.shift();
      if (!g.frame) g.frame = requestAnimationFrame(sideRender);
    }
    // 松手：定下打开还是收回，从手指停下的地方滑过去；cancel 是被系统收走的触摸，回到起手时的样子（拉出来的收回，收起的留着，接住的停到近的那头）。
    // tap：滑的半路接住、没挪就抬手（点了一下），接着朝接住前的方向（g.open）滑完，点击不吞
    function sideRelease(x, cancel, tap = false, target = null) {
      const g = sd, now = performance.now(), was = drawerOpen(g.right);
      clearTimeout(g.timer);
      g.drag = false;
      if (!cancel) flungAt = now;   // 接下来一小会儿里侧边栏上的点按可能被浏览器吃掉，见 sideTap
      if (g.page) g.page.style.overflowY = '';
      if (g.frame) cancelAnimationFrame(g.frame);
      sideRender();
      if (g.grabbed && !tap) sideQuiet = Date.now();
      const h = g.hist.find(q => now - q.t <= 80) || g.hist[g.hist.length - 1];
      const vx = h && now - h.t > 0 ? g.dir * (x - h.x) / (now - h.t) : 0;
      const open = target != null ? target : tap && g.open != null ? g.open
        : cancel && !g.free ? !!g.closing : !cancel && Math.abs(vx) > 0.3 ? vx > 0 : g.off > g.w / 2;
      g.open = open;
      g.tapOnly = false;
      // 从收着拉出来的才走 openSide（从会话那一页看起）；收到半路又拉回来的直接置回去，还停在原来那页
      if (g.right) {
        if (open) sessions.openDd.value = 'account';
        else if (sessions.openDd.value === 'account') sessions.openDd.value = '';
      } else {
        if (open && !sessions.sideOpen.value) {
          if (g.free || g.closing) sessions.sideOpen.value = true;
          else sessions.openSide();
        }
        if (!open && sessions.sideOpen.value) sessions.sideOpen.value = false;
      }
      if (!g.side) { drawerDrag(g.right).value = false; sd = null; return sideReset(g); }
      const ms = matchMedia('(prefers-reduced-motion: reduce)').matches ? 0 : SIDE_MS;
      void g.side.offsetWidth;   // 先让手指停下的那个位置生效，下面换上过渡才从这里滑过去
      Object.assign(g.side.style, { transition: `transform ${ms}ms cubic-bezier(0.2, 0.7, 0.2, 1)`, transform: open ? 'translateX(0)' : `translateX(${-g.dir * 100}%)` });
      for (const el of [g.shade, g.glow]) Object.assign(el.style, { transition: `opacity ${ms}ms ease`, opacity: open ? 1 : 0 });
      g.anim = true;
      g.timer = setTimeout(() => {
        g.anim = false;
        drawerDrag(g.right).value = false;
        if (sd === g) sd = null;
        if (open !== was) { buzz('settle'); sideFeedback[+g.right].at = performance.now(); }   // 滑到位了振一下；没拉开、弹回原样的不振
        if (open) return sideReset(g);   // sideOpen 已经接上，直接撤样式
        // 收起的：滑到屏幕外就放开触摸；v-show 还要放一遍 side-in 的退场，放完、藏起来以后才撤样式，不然撤掉的那一帧会闪出整张侧边栏
        sideFeedback[+g.right].hid = true;   // 接下来那遍退场是拖出来的（收起了的上面已经振过，没拉开弹回去的本来就不振）
        g.wrap.style.pointerEvents = 'none';
        hiding = g;
        hideTimer = setTimeout(() => { sideReset(g); stopHiding(); }, SIDE_MS + 40);
      }, ms);
    }
    function pageEl(k) {
      const tab = tabs.value[pager.i0 + k];
      if (!tab) return null;
      const el = pager.wrap.querySelector(`main.log[data-tab="${tab.id}"]`) || pager.wrap.querySelector(`.log-peek[data-peek="${tab.id}"]`);
      if (!el && !peeks.value.includes(tab.id)) peeks.value = [...peeks.value, tab.id];   // 下一帧才画出来，这一帧先空着
      return el;
    }
    // 按 p 摆好露着的一两页；离开视野的撤掉手写样式（起手那页一直是当前页，不撤，摆在屏幕外）。
    // 露着的邻居临时能接触摸（.off 本来不接），弹簧没停时按在它上面也接得住
    function render() {
      pager.frame = 0;
      const { p, w } = pager, show = new Map();
      for (let k = Math.floor(p); k <= Math.ceil(p); k++) {
        const el = k === 0 ? pager.cur : pageEl(k);
        if (el) show.set(el, k);
      }
      for (const el of pager.shown) {
        if (show.has(el)) continue;
        if (el === pager.cur) el.style.transform = `translateX(${-p * w}px)`;
        else Object.assign(el.style, { transform: '', visibility: '', willChange: '', pointerEvents: '' });
      }
      for (const [el, k] of show) {
        if (!pager.shown.has(el) && el !== pager.cur) Object.assign(el.style, { visibility: 'visible', willChange: 'transform', pointerEvents: 'auto' });
        el.style.transform = `translateX(${(k - p) * w}px)`;
        pager.touched.add(el);
      }
      pager.shown = new Set(show.keys());
      // 新会话页的云（.fresh-clouds）不在页面里、垫在所有页后面，跟着起手那页一起挪；停到别的页时它已经挪出屏幕，随后 v-if 撤掉也看不出来
      if (pager.clouds) pager.clouds.style.transform = `translateX(${-p * w}px)`;
      // 高亮跟着占了一大半屏幕的那页走，只在换页时写一次
      const near = tabs.value[pager.i0 + Math.round(p)];
      if (near && pagerOn.value !== near.id) pagerOn.value = near.id;
    }
    function startPager(cur) {
      const wrap = cur.closest('.logwrap');
      // clouds：起手那页是新会话页时它的云（只有正看着新会话页时才有），由 render 跟着这页挪，finish 照样撤样式
      const clouds = wrap.querySelector(':scope > .fresh-clouds');
      pager = { cur, wrap, w: wrap.clientWidth, i0: tabs.value.findIndex(t => t.id === active.value), p: 0, clouds,
                shown: new Set(), touched: new Set(clouds ? [cur, clouds] : [cur]), frame: 0, anim: 0, drag: null };
      wrap.classList.add('dragging');
      Object.assign(cur.style, { willChange: 'transform', overflowY: 'hidden' });   // 拖着的时候页面不跟着上下滚
    }
    // 弹簧没停稳时手指按下：停在这一帧的位置，这一下直接算拖，不用再过 10px 门槛
    function grab(e) {
      cancelAnimationFrame(pager.anim);
      pager.anim = 0;
      pager.drag = { x0: e.touches[0].clientX, p0: pager.p, hist: [], base: pager.target };   // base：接住前正要停的那页
    }
    function dragTo(x) {
      const g = pager.drag, lo = -pager.i0, hi = tabs.value.length - 1 - pager.i0;
      let p = g.p0 - (x - g.x0) / pager.w;
      if (p < lo) p = lo - (lo - p) * 0.3;
      else if (p > hi) p = hi + (p - hi) * 0.3;
      pager.p = p;
      // 记下最近 100 毫秒的手指位置，松手时按这段算速度
      const now = performance.now();
      g.hist.push({ x, t: now });
      while (g.hist.length > 2 && now - g.hist[0].t > 100) g.hist.shift();
      if (!pager.frame) pager.frame = requestAnimationFrame(render);
    }
    const onTouchMove = e => {
      if (e.touches.length !== 1 && sd?.drag) { sideRelease(0, true); swipe = null; return; }
      if (!swipe || swipe.noDrag || e.touches.length !== 1) return;
      const t = e.touches[0];
      if (sd?.drag) return sideMove(t.clientX);
      if (!pager?.drag) {
        const dx = t.clientX - swipe.x, dy = t.clientY - swipe.y;
        if (Math.abs(dx) < 10 && Math.abs(dy) < 10) return;
        if (Math.abs(dy) >= Math.abs(dx) * 0.7) { swipe.noDrag = true; return; }
        // 窄屏上往右拖、这里不切标签页：拉出侧边栏，从越过门槛那一刻起算
        if (canDragSide(dx)) { startSideDrag(e.currentTarget, t.clientX); return; }
        if (canDragAccount(dx, e.currentTarget)) { startSideDrag(e.currentTarget, t.clientX, false, true); return; }
        // 竖着走的（上面）、这里不能切标签页的（还在翻却没接住的也是）：这一下不拖（松手时照旧看是不是往下拉）
        if (pager || !canDragTabs()) { swipe.noDrag = true; return; }
        startPager(e.currentTarget);
        pager.drag = { x0: t.clientX, p0: 0, hist: [] };
      }
      dragTo(t.clientX);
    };
    // 松手：按松手前约 80 毫秒的速度定停在哪一页（不然要划太长、常常划短了页面左右抽一下）。
    // 甩过 0.3px/ms（轻轻一甩）、这一下拖过 15px：停到甩的方向上的下一页；慢慢拖着走的：朝走的方向越过六分之一页就停到前面那页，否则退回；
    // 松手时往回拉（反方向过 0.1px/ms）的同样按拉的方向算，所以拖得再远也能反悔；手指停着不动的按这一下拖的方向算
    function release(x) {
      const g = pager.drag, now = performance.now();
      pager.drag = null;
      if (pager.frame) { cancelAnimationFrame(pager.frame); pager.frame = 0; }
      const h = g.hist.find(q => now - q.t <= 80) || g.hist[g.hist.length - 1];
      const vx = h && now - h.t > 0 ? (x - h.x) / (now - h.t) : 0;   // 手指往右为正（px/ms）
      const p = pager.p, f = Math.floor(p), c = Math.ceil(p);
      const fwd = Math.abs(vx) > 0.1 ? vx < 0 : p - g.p0 > 0 ? true : p - g.p0 < 0 ? false : null;
      let k;
      // 接住正在翻的再甩：从正要停的那页再往前一页（连着甩两下就是翻两页），不然停在半路上甩一下还落回刚才那页
      if (Math.abs(vx) > 0.3 && Math.abs(x - g.x0) > 15) {
        k = vx < 0 ? f + 1 : c - 1;
        if (g.base != null) k = vx < 0 ? Math.max(k, g.base + 1) : Math.min(k, g.base - 1);
      }
      else if (fwd === true) k = p - f > 1 / 6 ? f + 1 : f;
      else if (fwd === false) k = c - p > 1 / 6 ? c - 1 : c;
      else k = Math.round(p);
      k = Math.max(-pager.i0, Math.min(tabs.value.length - 1 - pager.i0, k));
      settle(k, -vx / pager.w);
    }
    // 临界阻尼弹簧：x(t) = (x0 + (v0 + ω·x0)·t)·e^(−ωt)，接着手指的速度推过去，不过冲来回晃
    function settle(k, v0) {
      const g = pager, x0 = g.p - k, t0 = performance.now(), w = SPRING;
      g.target = k;
      if (matchMedia('(prefers-reduced-motion: reduce)').matches) return finish(k);
      const step = now => {
        const t = now - t0, e = Math.exp(-w * t);
        const x = (x0 + (v0 + w * x0) * t) * e, v = (v0 - w * (v0 + w * x0) * t) * e;
        if (t > 800 || (Math.abs(x) * g.w < 0.5 && Math.abs(v) * g.w < 0.05)) return finish(k);
        g.p = k + x;
        render();
        g.anim = requestAnimationFrame(step);
      };
      g.anim = requestAnimationFrame(step);
    }
    async function finish(k) {
      const g = pager;
      g.anim = 0;
      g.p = k;
      render();
      const tab = tabs.value[g.i0 + k];
      if (k && tab) { skipSlide = true; select(tab); buzz('settle'); }   // 翻到别的会话、停稳了振一下；弹回原页不振
      pagerOn.value = '';
      await nextTick();
      skipSlide = false;
      for (const el of g.touched) {
        if (el === g.clouds && k) continue;   // 翻走了：云正在被撤掉（还要等一两帧），留在屏幕外，撤了位移会闪回原处
        Object.assign(el.style, { transform: '', visibility: '', willChange: '', overflowY: '', pointerEvents: '' });
      }
      peeks.value = [];
      g.wrap.classList.remove('dragging');
      if (pager === g) pager = null;
    }
    const onTouchCancel = () => {
      if (sd?.drag) sideRelease(0, true);
      if (pager?.drag) {
        pager.drag.hist = [];   // 被系统收走的触摸不算甩
        release(pager.drag.x0);
      }
      swipe = null;
    };
    const onTouchEnd = e => {
      if (!swipe) return;
      if (sd?.drag) {
        swipe = null;
        return sideRelease(e.changedTouches[0].clientX);
      }
      if (pager?.drag) {
        swipe = null;
        return release(e.changedTouches[0].clientX);
      }
      // 宽屏常驻的收着时往右划直接打开；窄屏的抽屉由上面跟手拉出来，这里不管
      const tabZone = swipe.low;   // 在输入框往下起的手：只切标签页
      if (sessions.sideWide.value && !tabZone && !sessions.sideOpen.value && swipeDir(e) > 0) {
        swipe = null;
        return sessions.openSide();
      }
      const t = e.changedTouches[0];
      const dx = t.clientX - swipe.x, dy = t.clientY - swipe.y;
      swipe = null;
      // 切标签页全由上面的跟手翻页管（没有标签页栏时后台留着的几个看不见，canDragTabs 不让拖）；
      // 在顶上往下拉：页面滚不动时没有滚动事件，靠这一下去补更早的；手上这批底下卸掉过时，在底下往上推同样去接后面的
      const el = e.currentTarget;
      if (el.classList.contains('todo-page')) return;   // 待办页借这套手势只为往右划拉出侧边栏，上下拉不去补对话
      if (dy > 60 && Math.abs(dx) < dy && el.scrollTop < 600) minimap.fetchEarlier();
      else if (dy < -60 && Math.abs(dx) < -dy && el.scrollHeight - el.scrollTop - el.clientHeight < 600) minimap.fetchLater();
    };
    // 用户说的话要不要按 Markdown 和公式渲染：默认不渲染。语音输入常带出半角波浪号这类符号，
    // 两个 ~ 一配对中间整段就被划掉了；关着时按原样显示纯文字
    const mdUser = persistRef('mdUser', false);
    provide('mdUser', mdUser);
    // 全屏：手机上收起顶上的时间电量栏和底下的导航栏，网页占满整个屏幕。
    // 开关记在这台设备上，开一次就一直算数：浏览器只认用户亲手点的那一下，没法一打开页面就全屏，
    // 所以刷新以后、按返回键退出以后，下一次点页面任何地方就顺手回到全屏，不用再进设置。关掉开关才真的不全屏。
    // 苹果手机的网页没有这个接口（fullscreenEnabled 为假），不出这一项
    // 装到桌面的应用本身就是全屏打开的（「桌面应用全屏打开」，server.py 的 /manifest.json）：不再用网页的全屏接口、也不出这一项，
    // 不然又弹提示气泡、返回键又先被拿去退出全屏
    const canFull = !!document.fullscreenEnabled && !matchMedia('(display-mode: fullscreen)').matches;
    const full = persistRef('fullscreen', false);
    const enterFull = () => document.documentElement.requestFullscreen({ navigationUI: 'hide' })
      .catch(e => say(`进入全屏失败：${e.message || e}`, { err: true }));
    const setFull = on => {
      full.value = on;
      if (on && !document.fullscreenElement) enterFull();
      else if (!on && document.fullscreenElement) {
        document.exitFullscreen().catch(e => say(`退出全屏失败：${e.message || e}`, { err: true }));
      }
    };
    // 捕获阶段先接住每一次点击，点的东西照常响应；点开关本身不算（交给 setFull，免得关的那一下又把全屏打开）。
    // 在会话区按返回退出的也一样，点一下就回去
    if (canFull) document.addEventListener('click', e => {
      if (full.value && !document.fullscreenElement && !e.target.closest?.('.full-switch')) enterFull();
    }, true);
    const minimap = useMinimap({ scroller, rows, current, follow, loadEarlier, loadLater, loadHead, loadTail, trim });
    // 只读模式（服务器默认）：没有输入框，也不去问 Claude 要任何东西。
    // 拿到服务器配置之前先按只读算，宁可输入框晚一点出现，也不先去连 Claude
    const readonly = ref(true);
    const modelAura = persistRef('modelAura', true);
    const chat = useChat({ modelAura, auraModel: tab => displayAura(tab), current, stickToBottom: minimap.stickToBottom, readonly, pushQuiet, pushEvery,
                           createFrom: (tab, text, images) => sessions.createFromTab(tab, text, images), gptTab: tab => isGpt(acctOf(tab)),
                           familyTab: tab => familyOf(acctOf(tab)), relayTab: tab => relayOf(acctOf(tab)), apiModels: fam => sessions.apiModels.value?.[fam],
                           nativeModes: tab => sessions.accounts.value.find(x => x.name === acctOf(tab))?.modes || null,
                           nativeFeatures: tab => sessions.accounts.value.find(x => x.name === acctOf(tab))?.nativeFeatures || null,
                           accountFamily: name => familyOf(name), accountDefaultModel: name => sessions.accounts.value.find(x => x.name === name)?.effort?.model || '',
                           openPath: p => openTab(p), closeTab: t => close(t),
                           closeModelMenu() {
                             if (sessions.openDd.value === 'model') sessions.openDd.value = '';
                             const panel = document.querySelector('.model-dd .dd-panel');
                             if (!panel) return;
                             // 选中后主动收起悬浮展开态，避免鼠标还停在菜单上时遮住输入框流光
                             if (panel.contains(document.activeElement)) document.activeElement.blur();
                             panel.style.display = 'none';
                             requestAnimationFrame(() => requestAnimationFrame(() => panel.style.removeProperty('display')));
                           },
                           attachmentOpen: t => tabs.value.some(x => Vue.toRaw(x) === Vue.toRaw(t)),
                           // 状态那行的主语：建好的会话用服务器简报里的卡名，新会话标签页还在建时用下拉里选中的那张
                           personaName: tab => (tab.fresh
                             ? personas.pc.cards.find(c => c.id === sessions.freshPersona(tab))?.name : tab.persona) || '',
                           // 查看器自己的斜杠指令 /吃什么（eat.js）：开了吃什么的人才有，发话前换成给 AI 的说明
                           slashExtra: () => (eatOn(sessions.globalSettings.features) ? EAT_CMDS : []),
                           slashNote: t => (eatOn(sessions.globalSettings.features) ? eatNote(t) : t) });
    // 人设卡（personas.js）：新建会话时交给服务器的是界面上选中的那张
    const personas = usePersonas();
    const sessions = useSessions({ tabs, current, select, openTab, readonly, newFresh, promote, personaOf: personas.personaOf,
                                   rememberPersona: personas.rememberPersona, confirmPersona: personas.confirmPersona,
                                   // 新会话发话时交界面上显示的模型（modelOf 在下面定义，发话时才调，那时早就有了）
                                   shownModel: tab => modelOf(tab).model });
    // 完工提醒（notify.js）：别的会话一轮做完了，页面在前台时左上角药丸提醒，在后台时弹系统通知（Chrome、火狐经网页推送；安卓壳自己弹）
    const notify = useNotify({ current, family: sessions.family, sideStates: sessions.sideStates, pushKey: sessions.notifyKey, openSid });
    // 端到端卡顿指示：纯前端定时探测现有轻量接口，刷新页面即可生效。
    const latencyMonitor = useLatency();
    // 新会话标签页没点过号时选中的号：服务器按设置挑好的（独立环境另挑一个），挑不出来是空
    const fallbackAccount = (tab = current.value) => sessions.pickedAccount(tab?.environment);
    // 标签页用的号；是不是 GPT 号（经本机翻译层用 ChatGPT 订阅，模型只能选 GPT 的，见服务器 instance.py）
    const acctOf = tab => tab.account || (tab.fresh ? fallbackAccount(tab) : '');
    const isGpt = name => !!sessions.accounts.value.find(a => a.name === name)?.gpt;
    // 号是哪一家的（claude / gpt / deepseek，服务器 /api/config 的 family）；旧后端不给就按 gpt 分两家
    const familyOf = name => { const a = sessions.accounts.value.find(x => x.name === name); return a?.family || (a?.gpt ? 'gpt' : 'claude'); };
    // 中转站号（转 Claude 模型的平台，服务器 instance.RELAY）能选的模型：[{value, label}]，不是中转站是 null。
    const relayOf = name => sessions.accounts.value.find(x => x.name === name)?.relay?.models || null;
    // 这个标签页此刻用哪档思考强度：自己选过的（set），没选过就是所用账号在 Claude Code 设置里写的那档
    // （服务器随配置给，见 server.settings_effort）：先按会话实际用的模型（没有就是设置里的默认模型，去掉 [1m] 这类后缀）
    // 查按模型写的那档，没有再用不分模型的；都没写是 null，界面上照实说，不写含糊的「默认」
    // 模型也一样照实写：新会话标签页没选模型时，CLI 用的是所用账号 Claude Code 设置里的默认模型，直接写它，不写「默认模型」
    // 模型分 Claude 和 GPT 两家，号只能用自家的：选的（或会话最近用的）和号不是一家的，这个号上按它自己的默认模型跑
    // （服务器 run_model），这里也照实写那个默认模型
    // CLI 读的是哪份 Claude Code 设置：独立环境的 CLI 用那个环境自己的配置目录，不是号的（服务器 settings_effort），
    // 已有的会话服务器随快照给（settingsEffort），新会话标签页用 /api/environments 给的；旧后端不给这两个字段时照旧用号的
    const settingsOf = tab => {
      const name = acctOf(tab), acct = sessions.accounts.value.find(a => a.name === name)?.effort || {};
      const own = tab.fresh ? (tab.environment === 'private' ? sessions.environments.effort : null) : tab.settingsEffort;
      if (!own) return acct;
      return familyOf(name) !== 'claude' ? { ...own, model: acct.model } : own;   // GPT 号、DeepSeek 号的默认模型是启动时定的，压过设置里写的
    };
    // 设置里写的别名（比如 opus[1m]）换成下拉里那一项的全名、留着后缀：小标签写「Opus 5.5」而不是「Opus」，面板也勾得上那一项
    // （CLI 把别名解析成最新的那个：设置写 opus[1m] 的会话回复上记的都是 claude-opus-5-5）
    const fullModel = m => {
      const a = (m || '').match(/^([a-z]+)(\[.*\])?$/), hit = a && chat.claudeModels.find(x => x.value.includes(`-${a[1]}-`));
      return hit ? hit.value + (a[2] || '') : m;
    };
    // 设置里也没写默认模型的（独立环境没有设置文件），Claude 号上服务器拉起 CLI 带实例的默认模型（defaultModel，server.launch_model），
    // 照它写（dflt），不写「模型未设」，也不说「来自 CC 默认设置」；旧后端不给就照旧
    const modelOf = tab => {
      // 已有会话：服务器给了这个号上实际用的模型（快照的 runModel，server.launch_model）就照它写，不自己推；新会话页和旧后端照下面推
      if (!tab.fresh && tab.runModel) return { model: fullModel(tab.runModel), set: false };
      const name = acctOf(tab), fam = familyOf(name), relay = relayOf(name), same = m => !!m &&
        (relay ? relay.some(x => x.value === m) : modelFamily(m) === fam);
      if (same(tab.webModel)) return { model: tab.webModel, set: true };
      if (!tab.fresh && same(tab.model)) return { model: tab.model, set: false };
      const own = settingsOf(tab).model, dflt = fam === 'claude' && sessions.defaultModel.value;
      // 新会话选号也走换号弹窗的默认顺序；上面的手选优先，已有会话不重选。首句由 shownModel 提交同一个模型。
      if (tab.fresh && fam === 'antigravity') {
        const preferred = chat.nativePreferred(relay || [], own);
        if (preferred) return { model: preferred.value, set: false };
      }
      if (own || !dflt) return { model: fullModel(own) || '', set: false };
      return { model: dflt, set: false, dflt: true };
    };
    // 快速是同一个 GPT 模型的两种实际代号。开关从会话当前代号读，不另存一份可能过期的偏好。
    // 仅用于流光与签名展示：新会话未设默认型号时按账号家族回退，不改动实际提交的模型字段
    function displayAura(tab) {
      const id = modelOf(tab).model;
      if (id || !tab.fresh) return id;
      const name = acctOf(tab), a = sessions.accounts.value.find(row => row.name === name);
      const family = (a?.family || (a?.gpt ? 'gpt' : '')).toLowerCase();
      const label = { claude: 'Claude', gpt: 'GPT', deepseek: 'DeepSeek', antigravity: 'Gemini', gemini: 'Gemini', glm: 'GLM' };
      if (label[family]) return label[family];
      if (/^(agy|gemini|antigravity)/i.test(name)) return 'Gemini';
      if (/^(gpt|codex)/i.test(name)) return 'GPT';
      if (/^(deepseek|ds)/i.test(name)) return 'DeepSeek';
      if (/^(cc|claude)/i.test(name) || (name && !family)) return 'Claude';
      return '';
    }
    const menuModel = computed(() => {
      const t = current.value;
      if (!t) return '';
      return t.fresh || t.runModel ? modelOf(t).model : t.webModel || (chat.info.tab === t.id && chat.info.data?.model) || modelOf(t).model;
    });
    const modelMenu = computed(() => {
      const list = chat.modelList.value, t = current.value;
      if (!t || !isGpt(acctOf(t)) || relayOf(acctOf(t))) return list;
      const ids = new Set(list.map(m => m.value));
      return list.filter(m => !(m.value.endsWith('-fast') && ids.has(m.value.slice(0, -5))))
        .map(m => ids.has(m.value + '-fast') ? { ...m, fast: m.value + '-fast' } : m);
    });
    // 反重力号的模型菜单按额度池分两段，和账号卡片里的两颗药丸对应；认不出池的放最后、不加小字。别的号照旧一整段
    const modelGroups = computed(() => {
      const list = modelMenu.value, t = current.value;
      if (!t || familyOf(acctOf(t)) !== 'antigravity') return [{ key: 'all', title: '', items: list }];
      return [['gemini', 'Gemini'], ['other', 'Claude、GPT'], ['', '']]
        .map(([key, title]) => ({ key: key || 'rest', title, items: list.filter(m => agyPoolOf(m.value) === key) }))
        .filter(g => g.items.length);
    });
    const fastPair = computed(() => modelMenu.value.find(m => m.fast && (chat.isModel(m.value, menuModel.value) || chat.isModel(m.fast, menuModel.value))));
    const fastOn = computed(() => !!fastPair.value && chat.isModel(fastPair.value.fast, menuModel.value));
    const menuTarget = m => fastOn.value && m.fast ? m.fast : m.value;
    function toggleFast(el) {
      const want = el.checked;
      el.checked = fastOn.value;   // 以切换结果为准，失败时保留原档
      if (fastPair.value) chat.setModel(want ? fastPair.value.fast : fastPair.value.value);
    }
    // pending：定下的这档还没有请求用上过（服务器比对最近一条回复记的实际强度，见 server.Tab.sync_effort），
    // 界面上灰着，并写明这一轮还按哪档（used）、什么时候改用新的。
    // 没选过的，有回复就照最近一条回复记的实际强度写（actual），设置是推测、回复上记的才是 CLI 真按的那档；还没有回复才按设置推。
    // 设置里的默认模型常写成别名（opus），按模型写的键是全名（claude-opus-5-5），别名去对全名里的那一段（同服务器 settings_level）。
    // 设置里也没给这个模型写的，服务器拉起 CLI 时带实例的默认档（defaultEffort，server.launch_effort），照它写（dflt），不说「来自 CC 默认设置」
    // 反重力号的思考强度绑在模型上（服务器 acp_viewer.launch_pair）：菜单只列基础名，每项带这个模型有的几档（efforts），只有一档的是 []；
    // 旧后端不给 efforts 是 null，照原来列全部五档
    const agyEfforts = tab => relayOf(acctOf(tab))?.find(x => x.value === modelOf(tab).model)?.efforts ?? null;
    const effortChoices = tab => (familyOf(acctOf(tab)) === 'antigravity' && agyEfforts(tab)) || sessions.effortList.value;
    const effortOf = tab => {
      if (familyOf(acctOf(tab)) === 'antigravity') {
        // 反重力会话只看用户定过的那档（agy 起的时候带 --effort），不看 Claude Code 的设置；旧后端没接就不显示。
        // 没定过的：有几档的模型服务器一律带一档（建好的会话快照给 nativeEffort，新会话页按 high、没有 high 用第一档），照它写（dflt）；只有一档的没有强度
        const row = sessions.accounts.value.find(x => x.name === acctOf(tab)), opts = agyEfforts(tab);
        if (opts && !opts.length) return { level: null, set: false };
        const chosen = ((tab.fresh ? row?.nativeFeatures : tab.nativeFeatures) || []).includes('effort') && (tab.fresh ? tab.webEffort : tab.effort);
        if (chosen && (!opts || opts.includes(chosen))) return { level: chosen, set: true, pending: !tab.fresh && !!tab.effortPending };
        const dflt = (!tab.fresh && tab.nativeEffort) || (opts && (opts.includes('high') ? 'high' : opts[0]));
        return dflt ? { level: dflt, set: false, dflt: true } : { level: null, set: false };
      }
      const chosen = tab.fresh ? tab.webEffort : tab.effort;
      if (chosen) return { level: chosen, set: true, pending: !tab.fresh && !!tab.effortPending, used: tab.usedEffort };
      if (!tab.fresh && tab.usedEffort) return { level: tab.usedEffort, set: false, actual: true };
      const s = settingsOf(tab), by = s.byModel || {};
      const model = (tab.webModel || (!tab.fresh && tab.model) || s.model || '').replace(/\[.*\]$/, '');
      const hit = by[model] || (/^[a-z]+$/.test(model) && Object.entries(by).find(([k]) => `-${k}-`.includes(`-${model}-`))?.[1]);
      const level = hit || s.level || null, dflt = sessions.defaultEffort.value;
      return level || !dflt ? { level, set: false } : { level: dflt, set: false, dflt: true };
    };
    const quota = useQuota({ current, readonly, fallback: fallbackAccount, accounts: sessions.accounts });
    const people = useUsers({ current, openTab, view: sessions.ovView, promoTag: quota.promoTag });   // 身份、登录注册、账本、可见范围
    // 服务器热重读了配置（加号、下号，server.reload_config）：/api/quota 带的版本号变了就重新要号表和身份（限量号名单在 /api/me 里），
    // 不用刷新页面。第一次取到（null 变成数）不算变；旧后端一直不给，什么都不做
    watch(() => quota.quota.configVersion, (v, old) => {
      if (v == null || old == null || v === old) return;
      sessions.reloadAccounts(rowOut);   // 下架的号那一行先收起来再换号表（rowOut 在下面定义，到这里调用时早就有了）
      people.loadMe();
    });
    // 号主改了自己号的折扣（/api/quota 的 promoVersion 变了）：重新要身份，账号表上的特惠标签跟着变，不用刷新页面（最多晚一分钟，同额度）。
    // 第一次取到（null 变成数）不算变；旧后端不给，什么都不做
    watch(() => quota.quota.promoVersion, (v, old) => {
      if (v == null || old == null || v === old) return;
      people.loadMe();
    });
    // 账号页上的余额曲线、我的号、用量小图和用量统计页（stats.js）
    const stats = useStats({ accounts: sessions.accounts, quota, sideWide: sessions.sideWide });
    // 每次打开账号页取一次（各自一分钟或半分钟内不重取）；额度要现取，我的号的血条照它画
    watch(() => sessions.sideOpen.value && sessions.sideView.value === 'me' && !!people.me.name, v => {
      if (!v) return;
      stats.loadBalance();
      stats.loadOwned();
      stats.loadMini();
      quota.loadQuota();
    });
    // 长按（电脑右键）账号看本轮额度；旧后端没有这个接口时照旧打开预定（quota-round.js 的 onOld）。
    // 号主的「接受他人预定」「折扣」直接放在本轮额度里，不藏进「预定额度」
    const reserve = useReserve({ loadQuota: quota.loadQuota, loadMe: people.loadMe });
    // 反重力号分 Gemini、Claude/GPT 两个额度池（后端给了 reserve 才分，旧后端照旧一张图）
    const poolsOf = a => (quota.quota.agy?.[a]?.reserve ? [[`${a}#gemini`, 'Gemini'], [`${a}#other`, 'Claude/GPT']] : null);
    const round = useQuotaRound(poolsOf);
    function accountRound(account) {
      if (!account) return;   // 小标签写着「选择账号」时长按：还没有号，没有本轮额度可看
      sessions.openDd.value = '';
      round.openRound(account, () => reserve.openReserve(account));
      reserve.loadOwnerCtl(account, poolsOf(account));   // 反重力号两个池各有一根折扣条
    }
    // 设备页（devices.js）：哪里解决不了就开个新对话，把问题写进输入框，用户看一眼再发
    function askClaude(text) {
      if (readonly.value) return say('只读模式不能和 Claude 对话', { err: true });
      const tab = sessions.openFresh({ blank: true });
      if (!tab) return;
      tab.draft = text;
      tab.todoIds = null;   // 这个标签页以前从待办页写过话又清空了：这次不是从待办开出
      nextTick(chat.autoGrow);
      say('问题写进新对话的输入框了，看一眼没问题就发送', { ms: 4000 });
    }
    const devices = useDevices({ askClaude, meReady: people.meReady });
    // 自助加号：加好、停用、恢复以后名下和号表马上重取（名下 30 秒内不重取，所以先清掉时间戳）
    const selfAdd = useSelfAdd({ onAdded: () => { stats.owned.at = 0; stats.loadOwned(); sessions.reloadAccounts(); } });
    // 待办页（todos.js）：盖住对话区；换到别的会话（侧边栏里挑、搜索、从待办页点会话、发到新会话）就收起
    const todos = useTodos({ openTab, scroller, openFresh: o => sessions.openFresh(o), afterDraft: () => nextTick(chat.autoGrow) });
    // 吃什么页（eat.js）：和待办页一样盖住对话区，两页互相顶替；换到别的会话就收起
    const eat = useEat();
    const overPage = computed(() => todos.td.open || eat.ea.open);   // 有整页盖着对话区：会话自己的按钮（「⋯」、分身药丸……）不画
    const closePages = () => { todos.closeTodos(); eat.closeEat(); };
    watch(active, closePages);
    // 审稿看板（review-board.js）：自动审稿的会话才有入口，看的是正在看的会话，换到别的会话就收起。
    // 父会话自己没审过、开出的分身子会话审过的也有入口（看左上角分身药丸那份 family 里的 review）
    const review = useReviewBoard(sessions.family);
    watch(active, () => review.closeReview());
    // 看板里点「去那个会话」：这个工作区是别的分身、子会话在打，收起看板切过去（没开着的先打开）
    review.openReviewed = async path => {
      review.closeReview();
      const t = tabs.value.find(x => x.path === path);
      try { t ? select(t) : await openTab(path); } catch (e) { fail('打开会话', e); }
    };
    // 讯飞语音输入（voice.js）：配过的人输入框里多一个波形按钮，识别出的字写进开口时那个标签页的草稿
    const voice = useVoice({ current, composerInput: chat.composerInput, autoGrow: chat.autoGrow, globalSettings: sessions.globalSettings });
    chat.setVoiceBusy(voice.voiceOn);   // 语音输入开着时不让发（chat.js 的 send）
    // 「发送中」气泡出岔子以后的核对、重发、取回、取消
    const sendFix = useSendFix({ tabs, redeliver: chat.redeliver, composerInput: chat.composerInput, autoGrow: chat.autoGrow, openTab, takeBirth, syncRecords: retrySync, nativeTab: chat.nativeTab });
    // 吃什么的发帖框也用这一套语音输入（和输入框里那颗按钮同一个条件：自己配了讯飞、用查看器账号那份、或者选了 DeepSeek）
    eat.bindVoice?.(voice, () => { const v = sessions.globalSettings.voice; return !!(v?.service || v?.shared || v?.use === 'deepseek'); });
    // 侧边栏的账号页顶上直接列出自己的设备：每次打开账号页取一次设备列表
    watch(() => sessions.sideOpen.value && sessions.sideView.value === 'me' && people.me.devices,
          v => { if (v) devices.loadDevices(); });
    // 页面打开就取一次：新会话标签页的 Remotes 小标签要按它数、按它勾，一台设备都没有时的小红点（devDot）也要靠它
    people.meReady.then(() => people.me.devices && devices.loadDevices());
    // 下看板权限小标签地方紧：bypassPermissions 只写 bypass，面板里照旧写全
    // 小标签那一行的写法：权限、思考强度首字母大写、驼峰拆成词（bypass → Bypass，dontAsk → Don't Ask），
    // 模型写正式名字（opus-5-5 → Opus 5.5，同气泡头部的 modelName）；只改这一行，点开的卡片里照旧
    const MODE_LABEL = { bypassPermissions: 'Bypass', auto: 'Auto', dontAsk: "Don't Ask", acceptEdits: 'Accept Edits', plan: 'Plan', denyAll: 'Deny All', default: 'Default' };
    const modeShort = m => MODE_LABEL[m] || m;
    const EFFORT_LABEL = { low: 'Low', medium: 'Medium', high: 'High', xhigh: 'XHigh', max: 'Max' };
    const effortLabel = e => EFFORT_LABEL[e] || e;
    // 草稿身份只认本次回复的证据；未知时不拿上次模型或下次选择补位。
    const draftHead = (tab, g) => {
      const call = tab.rows.find(x => x.kind === 'call' && x.mid === g.mid);
      const model = call?.model || g.parts.find(x => x.model)?.model;
      const effort = call?.effort || g.parts.find(x => x.effort)?.effort;
      return { name: model ? modelName(model) : '', cls: model ? modelTier(model) : '', effort: effort ? effortLabel(effort) : '' };
    };
    // 设置里写的别名（opus、sonnet）modelName 认不出、原样返回，这里补个首字母大写；别的认不出的编号照原样写
    // 小标签上 Gemini 只写短型号名（如 Gemini 4 Carbon 简写为 Carbon，同 Claude 简写为 Opus）；气泡头部、模型菜单照旧写全名
    const chipModel = m => { const n = modelName(m, { compactGpt: true }).replace(/^Gemini [0-9.]+ /, ''); return /^[a-z]+$/.test(n) ? n[0].toUpperCase() + n.slice(1) : n; };
    // 尚未选反重力模型时沿用新会话原有的模型优先级；已有反重力会话按输入框里选定的模型所在池排序。
    const agySortModel = computed(() => {
      if (chat.nativePick.open) return chat.nativePick.model;
      if (current.value && familyOf(acctOf(current.value)) === 'antigravity') return menuModel.value;
      const models = sessions.accounts.value.filter(a => quota.accountType(a) === 'agy' && !a.banned && !quota.accountExpired(a))
        .flatMap(a => a.relay?.models || []);
      return chat.nativePreferred(models)?.value || '';
    });
    // 所有选号共用类型顺序和到期过滤；本周用尽只在本组置后，不与其他类型比较排序分数。
    const sortedAccounts = computed(() => quota.sortedAccounts(sessions.accounts.value,
      (a, blue) => people.paidBlock(a, current.value, blue), agySortModel.value));
    // 账号面板先列此刻能选的号；被封、已搬走或当前身份不能用的限量号只在横线下说明原因。
    // 余额透支了，但在这个号上还有预定的蓝，照样能用（用蓝不扣钱）。
    // 留给独立环境的集中登录号（后端的 private_only）共用环境的面板里不列（只改显示）；
    // 标了 shared 的集中登录号两边都列。旧后端不给 private_only，就照旧把独立环境支持表里除 GPT 以外的号都当专用
    const accountGroups = computed(() => {
      const available = [], unavailable = [];
      const envs = sessions.environments;
      const privateOnly = a => envs.private_only ? envs.private_only.includes(a.name) : !a.gpt && envs.accounts.includes(a.name);
      for (const a of sortedAccounts.value) {
        if (current.value?.environment === 'private' ? !sessions.environments.accounts.includes(a.name) : privateOnly(a)) continue;
        // 被封、搬走的号选不了；此刻付不起的限量号（余额是 0、游客）照样能选（选号不花钱，
        // 发话时服务器 check_paid 才拦），payWhy 写为什么现在用不了，选中它时表底下一行红字说出来
        if (a.banned) unavailable.push({ ...a, why: a.note || '不可用' });
        else available.push({ ...a, why: '', payWhy: people.paidBlock(a, current.value, quota.hasBlue(a.name, agySortModel.value)) || '' });
      }
      return { available, unavailable };
    });
    // 设置页「新会话默认账号」能选的号：被封、订阅到期的不列；共用的 Claude 订阅号（不是 API 号）只有号主能固定，
    // 别人固定它没有意义，「自动」会挑此刻最宽裕的。已设且未到期的照旧列着；到期只隐藏候选，不改用户存下的设置
    const defaultChoices = computed(() => sortedAccounts.value.filter(a => {
      if (a.noDefault) return false;
      if (a.name === sessions.globalSettings.mine) return true;
      const exp = quota.quota.expires[a.name];
      if (a.banned || (exp && exp * 1000 < Date.now())) return false;
      return familyOf(a.name) !== 'claude' || !!a.api || (people.me.owns || []).includes(a.name);
    }));
    // 用不了的号（被封、搬走的墓碑）默认收成一行「另有 N 个号用不了」，点了才展开（多的时候十几个，
    // 原来一行行全列着，账号卡片一限高，被挤得只剩一行的反而是能选的号）。看板账号卡片和新会话账号表共用这一个开关
    const deadOpen = ref(false);
    // 每种类型内部把本周用尽的收成一行；各组独立展开，选着的未到期号照样露着（keep）。
    const waitOpen = reactive({});
    // 账号卡片关着时不画表格：号多时表格有几千个元素，以前一直画着、只靠样式藏，整页每重画一次都要把它们过一遍。
    // 鼠标移进这一格、键盘聚焦、点开时才画（acctLive）；三样都没了，等收起的动画放完（样式里最长 0.35 秒）再拆掉。
    // 画出来以后卡片变大，panelWatcher 照常按新尺寸重摆、量限高
    const acctLive = ref(false);
    const acctDrawerOpen = computed(() => !sessions.sideWide.value && sessions.openDd.value === 'account');
    const acctTo = ref('');
    nextTick(() => { acctTo.value = '#acct-drawer-slot'; });
    function closeAcctDrawer() {
      if (sd?.right) sideRelease(0, true, false, false);
      else if (sessions.openDd.value === 'account') sessions.openDd.value = '';
    }
    // 选模型弹窗不能叠在手机账号抽屉后面；先收原菜单，草稿仍不改原账号。
    watch(() => chat.nativePick.open, on => {
      if (on) { closeAcctDrawer(); sessions.openDd.value = ''; }
    });
    // 选中同一个号也能收起；切换失败、运行中被拒仍留在原地。
    // 新会话切号后主动收起宽屏悬浮菜单，避免挡住输入框与切换流光
    function dismissFreshAccount(tab) {
      if (!tab?.fresh || current.value !== tab) return;
      if (sessions.openDd.value === 'account') sessions.openDd.value = '';
      const panel = document.querySelector('.acct-dd .dd-panel');
      if (!panel) return;
      if (panel.contains(document.activeElement)) document.activeElement.blur();
      panel.style.display = 'none';
      requestAnimationFrame(() => requestAnimationFrame(() => panel.style.removeProperty('display')));
    }
    async function pickAccount(name) {
      const tab = current.value;
      if (!tab) return;
      await chat.setAccount(name);
      dismissFreshAccount(tab);
      if (acctDrawerOpen.value && current.value === tab && (tab.nextAccount || tab.account) === name) closeAcctDrawer();
    }
    let acctCold = 0;
    const acctWarm = () => { clearTimeout(acctCold); acctLive.value = true; };
    const acctCool = dd => {
      clearTimeout(acctCold);
      acctCold = setTimeout(() => {
        if (!acctDrag.value && sessions.openDd.value !== 'account' && (!sessions.sideWide.value || !dd?.matches(':hover, :focus-within'))) acctLive.value = false;
      }, 400);
    };
    watch(() => sessions.openDd.value === 'account', on => (on ? acctWarm() : acctCool(document.querySelector('.acct-dd'))));
    watch(acctDrag, on => on ? acctWarm() : acctCool(document.querySelector('.acct-dd')));
    watch(acctDrawerOpen, on => {
      if (on) {
        sessions.sideOpen.value = false;
        sideFeedback[1].hid = false;
        if (hiding?.right && !sd) { sideReset(hiding); stopHiding(); }
        quota.loadQuota();
      }
      if (sd?.right && sd.anim && sd.open !== on) sideRelease(0, true, false, on);
    });
    watch(() => sessions.sideOpen.value, on => { if (on && acctDrawerOpen.value) closeAcctDrawer(); });
    // 换会话、转屏跨过抽屉门槛时撤掉旧拖动，避免把旧会话的选号或位移带过去。
    watch([active, () => sessions.sideWide.value, readonly], () => {
      if (sd?.right) {
        const g = sd; clearTimeout(g.timer); cancelAnimationFrame(g.frame);
        if (g.page) g.page.style.overflowY = '';
        sideReset(g); sd = null; swipe = null; acctDrag.value = false;
      }
      if (hiding?.right) { sideReset(hiding); stopHiding(); }
      if (sessions.openDd.value === 'account') sessions.openDd.value = '';
    });
    // 每个号的额度格子只算一次（quotaCells 不便宜；以前 weekOut 前后各算一遍，号多时每次重画都明显变慢）
    const acctSections = (rows, keep) => {
      const visible = rows.filter(a => !quota.accountExpired(a));
      const cells = new Map(visible.map(a => [a.name, quota.quotaCells(a.name)]));
      return ACCOUNT_TYPES.flatMap(type => {
        const group = visible.filter(a => quota.accountType(a) === type);
        if (!group.length) return [];
        const out = group.filter(a => cells.get(a.name).weekOut), plain = group.filter(a => !cells.get(a.name).weekOut);
        const first = out.map(a => cells.get(a.name)).filter(q => q.week?.at).sort((x, y) => x.week.at - y.week.at)[0];
        const title = ACCOUNT_TITLES[type];
        return [...(plain.length ? [{ key: `${type}-plain`, title, rows: plain, keep }] : []),
          ...(out.length ? [{ key: `${type}-out`, title: plain.length ? '' : title, rows: out, keep, open: !!waitOpen[type],
            toggle: () => (waitOpen[type] = !waitOpen[type]),
            label: `本周已用尽 · ${out.length} 个${first?.week.reset ? `，最早 ${first.week.reset} 重置` : ''}` }] : [])];
      });
    };
    // AWS（Amazon Quick）账号较多时逐行平铺在账号面板里太长：可选账号有两个以上时收成一行「AWS」，
    // 点这一行直接用其中最宽裕的那个，点它右边的「全部」逐行展开所有 AWS 号自己挑。只收 AWS 这一家，别的家照旧一个号一行。
    // AWS 是本月和滚动会话额度（quota.js 的 awsCell），各处选号共用 awsRankKey，折叠行也用同一份：
    // 此刻付不起的、额度标红的（状态异常、本月用完、会话在等恢复、查询失败）、没读数的依次往后，其余按本月和会话两项里剩得少的那项多的在前，再比本月
    const awsOpen = ref(false);
    const isAws = name => familyOf(name) === 'awsquick';
    const awsKey = a => quota.awsRankKey(a.name, !!a.payWhy);
    // 把一段号里的 AWS 号收到第一个 AWS 号的位置：先放一行收起来的「AWS」（group），后面跟着按 awsKey 排好的各个 AWS 号（inGroup，模板里展开了才露）。
    // pick 是点这一行用哪个：会话已经接在一个还能用的 AWS 号上就留在它上面（换到另一个 AWS 号，下一次请求要把整段重写一遍，见 chat.js 的 awsAccountOk），
    // 否则用排在最前的
    function awsFold(rows) {
      const aws = rows.filter(a => isAws(a.name));
      if (aws.length < 2) return rows;
      const keys = new Map(aws.map(a => [a.name, awsKey(a)]));
      aws.sort((x, y) => quota.byRank(keys.get(x.name), keys.get(y.name)));
      const tab = current.value, now = tab && !tab.fresh ? tab.nextAccount || tab.account : '';
      const ok = name => keys.has(name) && keys.get(name)[0] === 0 && keys.get(name)[1] === 0;
      const at = rows.findIndex(a => isAws(a.name)), others = rows.filter(a => !isAws(a.name));
      const group = { name: '#aws', group: true, rows: aws, pick: ok(now) ? now : aws[0].name };
      return [...others.slice(0, at), group, ...aws.map(a => ({ ...a, inGroup: true })), ...others.slice(at)];
    }
    const pickAwsGroup = g => pickAccount(g.pick);
    // 反重力号两个额度池各管各的（Gemini 一个，Claude 和 GPT 共用一个），账号卡片里拆成两颗药丸：
    // 号名、图标照旧，每颗只画自己那个池的 5 小时和本周，折扣按池各挂各的（points.js 的 promoKey，两个池的折扣可以不一样）。
    // 两颗的 data-acct 都写号名（下架时 sessions.js 按号名把两颗一起收起），另挂 data-pool；价签层按「号#池」对行（acct-ptags.js）
    const AGY_POOLS = ['gemini', 'other'];
    const agySplit = rows => rows.flatMap(a => (!a.group && quota.accountType(a) === 'agy'
      ? AGY_POOLS.map(pool => ({ ...a, pool, key: `${a.name}#${pool}` })) : [a]));
    // 亮哪颗：号对上，池是这个标签页此刻的模型所在的那个；还认不出池的（模型还没定）算 Gemini，新会话默认也先挑 Gemini
    const acctOn = a => {
      const t = current.value, now = t ? t.nextAccount || t.account || (t.fresh ? fallbackAccount() : '') : '';
      return a.name === now && (!a.pool || a.pool === (agyPoolOf(menuModel.value) || 'gemini'));
    };
    // 换到某个池时用哪个模型：Gemini 照新会话的默认顺序挑（chat.js 的 nativePreferred），Claude/GPT 取这个号模型表里这个池的第一个
    const poolModel = pool => {
      const list = modelMenu.value.filter(m => agyPoolOf(m.value) === pool);
      return ((pool === 'gemini' && chat.nativePreferred(list, '')) || list[0])?.value || '';
    };
    // 点一颗：先换到这个号（和点别的号一样，该确认的照样确认），换成了再看模型在不在这个池，不在就换成这个池的模型
    async function pickPool(a) {
      if (!a.pool) return pickAccount(a.name);
      const tab = current.value;
      if (!tab) return;
      if ((tab.nextAccount || tab.account) !== a.name) {
        await chat.setAccount(a.name);
        if (current.value !== tab || (tab.nextAccount || tab.account) !== a.name) return;   // 取消了、没换成：模型也不动
      }
      if (agyPoolOf(menuModel.value) !== a.pool) {
        const m = poolModel(a.pool);
        if (!m) return say(`${a.name} 没有 ${a.pool === 'gemini' ? 'Gemini' : 'Claude、GPT'} 的模型可选`, { err: true });
        await chat.setModel(m);
      }
      dismissFreshAccount(tab);
      if (acctDrawerOpen.value && current.value === tab) closeAcctDrawer();
    }
    // 号名后面挂哪几个记号，先后和号行里的小角标一样（index.html 的 .marks-up，再接 API回环）：账号卡片左边外面的价签（acct-ptags.js）照它画。
    // key 跟着字变（峰换成谷、特惠换了字），换字时旧的那张淡出、新的淡入
    // 反重力号拆开的那一颗传「号#池」：额度、Owned 看号，折扣看池
    function acctMarks(key) {
      const name = key.split('#')[0], q = quota.quotaCells(name), p = quota.promoTag(key), marks = [];
      if ((people.me.owns || []).includes(name)) marks.push({ key: 'own', cls: 'mine-mark', text: 'Owned' });
      if (q.peak) marks.push({ key: `peak-${q.peak.off ? 'off' : 'on'}`, cls: { 'peak-tag': true, off: q.peak.off }, text: q.peak.label });
      if (q.fableOut) marks.push({ key: q.fableNone ? 'fable-none' : 'fable-out', cls: 'fable-out', text: q.fableNone ? '无 Fable' : 'Fable 用完' });
      if (p) marks.push({ key: `promo-${p.badge}`, cls: 'promo-mark', text: p.badge });
      if (name.endsWith('（API回环）')) marks.push({ key: 'loop', cls: 'loop-mark', text: 'API回环' });
      return marks;
    }
    // 价签层的各组：每个能选的号一组，AWS 收成一行时那一行另有一组「N 个」（按它在哪一段认，同 awsFold 的分法）
    function acctTagRows(rows) {
      const out = agySplit(rows).map(a => ({ key: a.key || a.name, marks: acctMarks(a.key || a.name) }));
      if (rows.filter(a => isAws(a.name)).length >= 2) {
        for (const sec of acctSections(rows, '')) for (const g of awsFold(sec.rows)) {
          if (g.group) out.push({ key: `#aws-${sec.key}`, marks: [{ key: `n${g.rows.length}`, cls: 'aws-count', text: `${g.rows.length} 个` }] });
        }
      }
      return out;
    }
    // 价目表（账号卡片底栏「刷新额度」左边）：只列此刻能选的号用得上的模型，每家只列默认模型（同 util.modelTier 认的推荐模型）。
    // 号自己有一套价的（ccapi1 这类中转号）单独一行、名字后面挂号；按时段计价的（DeepSeek、智谱）高峰、非高峰各一行，此刻适用的那行标「现在」。
    // 数全从前端拿到的单价现算（和气泡、账本同一份），单价重新拟合后跟着变；「是 Opus 的几倍」以订阅号的 Opus 5.5 为准，这里没有 Claude 号也照样比。
    // 行的先后固定按家排，不跟着账号表的额度排序跳
    const PRICE_MODEL = { claude: 'claude-opus-5-5', gpt: 'gpt-6-astra', deepseek: 'deepseek-flash', glm: 'glm-5.4' };
    // API 号那几家的默认模型以服务器给的为准（apiModels 的第一个，去掉 [1m]）：旧后端只接 GLM-5.3、单价里没有 5.4，照上面写的去查整行就没了
    const apiDefault = fam => sessions.apiModels.value?.[fam]?.[0]?.split('[')[0];
    const OFF_LABEL = { deepseek: '空闲', glm: '空闲' };   // 智谱官方叫非高峰，表里和 DeepSeek 统一写空闲
    // GPT 订阅紧跟在订阅号的 Opus 5.5 后面排第二行，号自己单独配价的（反重力、中转站等）排在后面
    const PRICE_ORDER = ['claude', 'gpt', 'own', 'deepseek', 'glm'];
    const priceList = reactive({ open: false });
    const priceRows = computed(() => {
      priceList.open;   // 每次打开重新取时刻，不能一直留着调价生效前的报价
      const now = Date.now() / 1000;
      const step = (model, account) => priceStep(account, now, model);   // 调价按号和模型筛（agy 号的 Gemini 新价只乘 Gemini）
      const yuanOf = (model, account) => { const p = callPoints(AVG_CALL, model, account); return p == null ? null : p * FEN / 100 * step(model, account); };
      // 保留真实号名，订阅号虽共用基础单价，调价仍须按账号匹配；中转价不拿来作订阅基准。
      const subscription = a => familyOf(a.name) === 'claude' && !a.api;
      const baseAccount = (accountGroups.value.available.find(subscription) || sessions.accounts.value.find(subscription))?.name;
      const base = yuanOf(PRICE_MODEL.claude, baseAccount), baseStep = step(PRICE_MODEL.claude, baseAccount);
      const rows = [], seen = new Set();
      // 中转站一个号可以接好几个模型（某个中转站的 Opus 5.5 和 Gemini 4 Argon），每个模型各一行
      for (const a of accountGroups.value.available) for (const relayModel of relayOf(a.name)?.map(m => m.value) || [null]) {
        const fam = familyOf(a.name), model = relayModel || apiDefault(fam) || PRICE_MODEL[fam] || PRICE_MODEL.claude;
        const key = rateKey(model, a.name);
        const factor = step(model, a.name), rowKey = `${key}@step=${factor}`;
        if (!key || seen.has(rowKey)) continue;   // 基础单价和生效倍率都一样才合并
        seen.add(rowKey);
        const own = key.includes('@account=') ? a.name : '';
        const pk = quota.quotaCells(a.name).peak;
        const split = OFF_LABEL[fam] && rateKey(model + OFFPEAK) === model + OFFPEAK;
        for (const [m, peak] of split ? [[model, '高峰'], [model + OFFPEAK, OFF_LABEL[fam]]] : [[model, '']]) {
          const call = yuanOf(m, a.name);
          rows.push({ key: rowKey + peak, name: modelName(m) + (peak ? ` ${peak}` : ''), account: own || (fam === 'claude' && factor !== baseStep ? a.name : ''),
                      rank: PRICE_ORDER.indexOf(own ? 'own' : fam), fam, r: yuanRate(m, a.name, now), call,
                      times: base && call != null ? call / base : null, now: !!(peak && pk && (peak !== '高峰') === pk.off) });
        }
      }
      // 按号单独登记单价但数字完全相同的账号，同一家、同一个模型、四项单价和单次估算都一致时合并为一行，
      // 号收进 accounts、只挂一个图标（priceTags）；单价不同的照旧分开
      const merged = [], byPrice = new Map();
      for (const row of rows) {
        if (!row.account) { merged.push(row); continue; }
        const sig = JSON.stringify([row.fam, row.name, row.r, row.call]), hit = byPrice.get(sig);
        if (hit) { (hit.accounts ||= [hit.account]).push(row.account); continue; }
        byPrice.set(sig, row);
        merged.push(row);
      }
      merged.sort((x, y) => (x.rank < 0 ? 99 : x.rank) - (y.rank < 0 ? 99 : y.rank));
      // 同一家、同一个模型名出现不止一次（例如公共价与号主自定义价并存）：只挂图标分不出来，这几行号自己定价的照旧写编号（priceTags 的 own）。
      // 不同家的同名模型（如订阅号的 Opus 5.5 和反重力号的 Opus 5.5）靠家族图标即可区分，只挂图标、不罗列号
      const count = {}, same = row => `${row.fam}|${row.name}`;
      for (const row of merged) count[same(row)] = (count[same(row)] || 0) + 1;
      for (const row of merged) row.dup = count[same(row)] > 1;
      return merged;
    });
    // 价目表行后面挂的号：只挂家族图标、不写编号，几个号并成一行也只挂一个，不再罗列每个号。
    // 中转站号的图标都一样，后面写站名区分；并进一行的号家族或站不同时，各挂一个。
    // 没挂号的行（订阅号的 Opus 5.5 基准行、GPT 订阅等）也挂这一家的图标
    // 同名的行（p.dup）不去重，号自己定价的每个号都挂上、写编号（模板里 own 的不 bare）
    function priceTags(p) {
      const seen = new Map();
      for (const n of p.accounts || (p.account ? [p.account] : [])) {
        const site = siteNames[n.replace(/（API回环）$/, '')];
        const k = p.dup ? n : site ? 's:' + site : 'f:' + familyOf(n);
        if (!seen.has(k)) seen.set(k, { name: n, family: familyOf(n), own: true });
      }
      return seen.size ? [...seen.values()] : [{ name: p.fam, family: p.fam, own: false }];
    }
    // 表里一律写两位小数，悬停（手机上点一下）那一格立刻弹出完整的数：
    // 完整的数取 6 位有效数字，单价乘出来的浮点尾巴（1.1602800000000001）不算精度
    const priceNum = v => v.toFixed(2);
    const priceFull = v => String(Number(v.toPrecision(6)));
    // 收进去、放出来的那几行：挂在每行的 <transition> 上，高度连上下内边距一起从 0 长出来、缩回 0（只收高度最矮只能矮到内边距之和，
    // 同 chat.js 的 cardHidden），字跟着淡入淡出。半路又点了，从眼下的样子接着过去
    const ROW_GONE = { boxSizing: 'border-box', height: '0px', paddingTop: '0px', paddingBottom: '0px', opacity: 0 };
    const rowNow = el => {
      const cs = getComputedStyle(el);
      return { boxSizing: 'border-box', height: `${el.offsetHeight}px`, paddingTop: cs.paddingTop, paddingBottom: cs.paddingBottom, opacity: cs.opacity };
    };
    function rowFold(el, done, open) {
      const from = el._fold?.playState === 'running' || !open ? rowNow(el) : ROW_GONE;
      el._fold?.cancel();
      if (matchMedia('(prefers-reduced-motion: reduce)').matches) return done();
      const to = open ? rowNow(el) : ROW_GONE;
      el.style.overflow = 'hidden';   // 矮下去时里面的字不漏到别的行上
      el._fold = el.animate([from, to], { duration: 220, easing: 'cubic-bezier(0.2, 0.9, 0.3, 1)', fill: open ? 'none' : 'forwards' });
      el._fold.onfinish = () => { el.style.overflow = ''; done(); };
    }
    const rowIn = (el, done) => rowFold(el, done, true);
    const rowOut = (el, done) => rowFold(el, done, false);
    // 新会话标签页上直接点账号卡片选号。一开始选中的是服务器挑好的号（fallbackAccount），点哪张就换成哪个
    function pickFreshAccount(tab, name) {
      if (tab.account !== name) chat.setAccount(name);
    }
    // 新会话页的账号表收着时露几个：以前只露选中的那一个。
    // 现在按排好的顺序从上往下露，能放几个放几个，前提是对话区不多出能滚的余量；最多 4 个、至少 1 个，剩下的收进「其他 N 个号」。
    // 选中的号不在前几个里（用户点过排在后面的号）就顶掉最后一个，照样露着
    const acctFit = ref(3);
    function acctShown(rows, picked) {
      const top = rows.slice(0, acctFit.value).map(a => a.name);
      if (picked && !top.includes(picked)) top.splice(Math.max(0, top.length - 1), 1, picked);
      return top;
    }
    // 量还空着多少，够放几行就多露几行，不够就少露；改了以后下一帧再量一次（「其他 N 个号」那一行会出现、消失），几次以内就定下来。
    // 宽屏（输入框居中，见下面 freshPage）：输入框下面那块选项区（.fresh-opts，自己能滚）的可视高度里，内容（.fresh-opts-in）之外还空多少，前提是这块不用滚；
    // 手机（照旧整页一起滚）：输入框的顶边到新会话页这一段的底边（加上它底下留的那段）之间还空多少。
    // 正在输入框里打字时不量：手机上键盘弹起来对话区变矮，账号一行行收起来反而晃眼
    function fitAccts(depth = 0) {
      const tab = current.value;
      if (!tab?.fresh || tab.acctOpen || depth > 4) return;
      const log = document.querySelector('.log:not(.off)'), sec = log?.querySelector(':scope > .log-body > section.fresh');
      const opts = sec?.querySelector(':scope > .fresh-opts'), inner = opts?.firstElementChild, box = log?.querySelector('form.composer');
      const row = [...(sec?.querySelectorAll('.fresh-acct') || [])].find(e => e.offsetHeight);
      // 工作区、人设卡、环境这些是后取到的，内容会后变高；窗口变了选项区也跟着变：都盯着，变了再量
      // （section 在宽屏上是 display: contents，盯它不会报大小变化，所以三样一起盯）
      if (inner && inner !== freshSeen) {
        freshWatcher.disconnect();
        for (const e of [sec, opts, inner]) freshWatcher.observe(e);
        freshSeen = inner;
      }
      if (!row || !box || box.contains(document.activeElement)) return;
      const gap = parseFloat(getComputedStyle(row.parentElement).rowGap) || 0;
      let free;
      if (narrow.value) {
        free = box.getBoundingClientRect().top - sec.getBoundingClientRect().bottom - log.scrollTop - parseFloat(getComputedStyle(sec).marginBottom);
      } else {
        const cs = getComputedStyle(opts);
        free = opts.clientHeight - parseFloat(cs.paddingTop) - parseFloat(cs.paddingBottom) - inner.offsetHeight;
      }
      const n = Math.max(1, Math.min(4, acctFit.value + Math.floor(free / (row.offsetHeight + gap))));
      if (n !== acctFit.value) { acctFit.value = n; nextTick(() => fitAccts(depth + 1)); }
    }
    // 新会话页：宽屏上输入框停在正中间，颜文字在上面，别的选项在下面自己滚。
    // 说出第一句话（发送中、正在建会话）就换回普通会话的排法，输入框落到最底下；没建成、话退回来时又回到正中间。
    // 手机上不这样：颜文字、选项、输入框整页一起排，发出第一句话时新会话页也不藏
    const freshPage = t => !!(!narrow.value && t?.fresh && !t.busy && !t.pending.length);
    // 宽屏上说出第一句话以后、会话建成之前：新会话页藏起来，输入框不再带新会话页那种带主题色的边
    const freshGone = t => !!(!narrow.value && t?.fresh && (t.busy || t.pending.length));
    // 两种排法一个是网格里的一行、一个是贴底悬浮，CSS 过渡接不上：换之前（watch 默认在页面更新前跑）记下输入框和底下那排小标签的位置，
    // 换好以后从旧位置动画回新位置（先算位移再放动画），落下时末尾稍微冲过一点再收回，像落地。
    // 只在同一个标签页里、窗口没跨过手机那条线时动：切标签页、转屏拖窗口换了排法不算
    watch(() => [current.value?.id, freshPage(current.value), narrow.value], ([id, now, thin], [was, then, wasThin]) => {
      if (id !== was || now === then || thin !== wasThin || matchMedia('(prefers-reduced-motion: reduce)').matches) return;
      const log = document.querySelector(`.log[data-tab="${id}"]`);
      // 槽底下那层淡出（.tools-fade）跟着槽一起落：它在新会话页上不画、量不到旧位置，直接用槽的位移
      const fadeEl = log?.querySelector(':scope > .tools-fade');
      const els = [log?.querySelector(':scope > form.composer'), log?.querySelector(':scope > .tools-slot')].filter(Boolean);
      const tops = els.map(e => e.getBoundingClientRect().top);
      nextTick(() => els.forEach((e, k) => {
        const dy = tops[k] - e.getBoundingClientRect().top;
        if (e.isConnected && Math.abs(dy) > 1) (e.matches('.tools-slot') && fadeEl ? [e, fadeEl] : [e]).forEach(x => x.animate([{ transform: `translateY(${dy}px)` }, { transform: 'none' }],
                                                          { duration: 460, easing: 'cubic-bezier(0.3, 1.18, 0.5, 1)' }));
      }));
    });
    const fitSoon = () => nextTick(() => requestAnimationFrame(() => fitAccts()));
    const freshWatcher = new ResizeObserver(fitSoon);
    let freshSeen = null;
    watch(() => [current.value?.id, current.value?.fresh, current.value?.acctOpen, accountGroups.value.available.length,
                 narrow.value], fitSoon);
    addEventListener('resize', fitSoon);
    // 标签页的悬停卡片：悬停立刻出来、往上冒，写花费、用户最近说的一句话（不写路径）。
    // 最近一句从前端常驻的条目里倒着找，还没加载过内容的标签页就不写这一项
    // 垂直标签页（侧边栏里那一列，side）的卡片弹在标签页右边、和它上下居中，从左边长出来
    const tabTip = reactive({ tab: null, x: 0, y: 0, ox: 0, side: false });
    function showTabTip(e, t, side = false) {
      // 卡片上一项都写不出来（新会话标签页就是这样）就不弹，不然是一张空卡片
      if (touch || !(spentText(t.spent) || lastSaid(t))) return;
      const r = e.currentTarget.getBoundingClientRect();
      if (side) {
        // 横着从侧边栏外沿再空 8px（按药丸的右端会压在侧边栏的分隔线上）；
        // 竖直方向只按中线摆，离窗口上下边至少留一截，三行以内的卡片不会出窗口
        const right = e.currentTarget.closest('.side')?.getBoundingClientRect().right ?? r.right;
        const y = Math.max(60, Math.min(r.top + r.height / 2, innerHeight - 60));
        return void Object.assign(tabTip, { tab: t, x: Math.min(right + 8, innerWidth - 368), y, ox: 0, side });
      }
      const x = Math.max(8, Math.min(r.left, innerWidth - 368));
      // ox：标签页的中点离卡片左边多远，卡片从那里长出来
      Object.assign(tabTip, { tab: t, x, y: r.top - 6, ox: r.left + r.width / 2 - x, side });
    }
    function lastSaid(t) {
      const items = t.items || [];
      for (let i = items.length - 1; i >= 0; i--) {
        const it = items[i];
        if (it.kind === 'user' && !it.sidechain && it.text?.trim()) return it.text.trim();
      }
      return '';
    }
    // 没有输入框时「回到底部」这些按钮不用再给它让位置
    watch(readonly, v => v ? chat.setComposerH(0)
                           : nextTick(chat.autoGrow), { immediate: true });
    const finder = useSearch({ current, openTab, ensureLoaded });
    // 上下文 / 花费的环形图（上下文药丸的悬停卡片、会话信息弹窗最上面）：点到具体某一条就收起卡片或弹窗、
    // 跳到那个气泡（和搜索结果同一个跳法）。弹窗打开时也取一次
    const { ctxMap, ctxView, loadCtxMap } = useCtxMap({ current });
    const ctxManage = ref(false);   // 上下文管理面板开着没有（ctx-manage.js）：上下文卡片、会话信息里点「管理…」打开
    watch(() => chat.info.open, open => open && loadCtxMap());
    function jumpCtx(seq) {
      sessions.openDd.value = '';
      chat.info.open = false;
      document.activeElement?.blur?.();   // 键盘切进来展开的，不失焦卡片就一直开着
      finder.jumpTo({ seq });
    }
    // Ctrl/Cmd+F 不接管，留给浏览器自带的查找（浏览器只找得到已经画出来的那几百行，找全部要用页面上的找话）。
    // 找话从侧边栏顶上、收起时笔底下的搜索按钮进
    window.addEventListener('keydown', e => {
      if (e.key === 'Escape') {
        finder.search.open = false;
        if (acctDrawerOpen.value || acctDrag.value) closeAcctDrawer();
        if (!sessions.sideWide.value) sessions.sideOpen.value = false;   // 宽屏上常驻的侧边栏只有点两条横线才收
      }
    });
    // 页面根上的 simple 写死在 index.html 的 <html> 上：样式里各处还按它选（弃用经典模式前，界面在两种之间切）。
    // 权限、模型、账号、上下文这一排（下看板）放在输入框正下方，不在任何容器里，就是几个灰字（照 Claude 网页版：
    // 权限在左边，模型、账号、上下文在右边）。它要和输入框在同一个滚动区里：触摸板滚到底再往上拉时内容会回弹，
    // 输入框跟着一起动，这一排也得跟着动（做成 position: fixed 摆在输入框里的话，回弹时输入框走了、它留在原地）。
    // 所以模板里把下看板整个 teleport 进正在看的那个会话输入框底下的槽（index.html 的 .tools-slot，id 是 tools-会话编号）。
    // 槽是和输入框一起画出来的，要等这一轮画完才找得到：先挂空、下一拍再指过去（toolsTo 空着就是不搬，留在下看板原处）。
    // 同一个会话的输入框重画了（槽换了一个元素、编号没变），Vue 不会自己重新找目标，所以先撤回原处再指过去
    const toolsTo = ref('');
    let toolsAt = null;
    function aimTools() {
      const id = active.value ? `tools-${active.value}` : '';
      const el = id ? document.getElementById(id) : null;
      if (el === toolsAt) return;
      toolsAt = el;
      toolsTo.value = '';
      if (el) nextTick(() => { if (toolsAt === el) toolsTo.value = '#' + id; });
    }
    watch([active, () => chat.composerInput.value], () => nextTick(aimTools), { immediate: true });
    // 看板上的弹出卡片挂在看板朝着对话区的那条边上（样式见 style.css「看板上的弹出卡片」）：悬停、点开、键盘切进来时现算位置交给样式——
    // 上看板的往下挂，顶边对齐上看板底线；下看板的往上挂，底边对齐下看板顶线；都往里多盖 --hang-over 把线盖住，
    // 在这一格正对着的地方居中，碰到窗口边往里收。看板高度、药丸位置都会变，所以每次现算。
    // 已经有一张卡片开着时换到另一格，给看板挂一下 swap，新的直接出现、旧的直接消失，像同一张卡片换了内容
    let swapTimer = 0;
    // 卡片开着时自己变了大小（最近会话悬停时才取标签，取到后多出一栏、变宽），按新尺寸再摆一次，不然会伸出窗口
    // 价签要让出的宽度变了（acct-ptags.js 发 ptag-room）：开着的账号卡片按新的宽度重摆
    document.addEventListener('ptag-room', e => {
      const drawer = e.target.closest('.acct-drawer-side');
      if (drawer) drawer.style.setProperty('--ptag-room', e.target.style.getPropertyValue('--ptag-room'));
      else if (getComputedStyle(e.target).visibility === 'visible') place(e.target.parentElement);
    });
    const panelWatcher = new ResizeObserver(es => {
      for (const e of es) if (getComputedStyle(e.target).visibility === 'visible') place(e.target.parentElement);
    });
    // 卡片的位置是相对这一格算的偏移：同一排的小标签变宽变窄（换号后账号小标签从「本周额度用完了」变成一个百分比、切换中…），
    // 这一格跟着挪，卡片也被带着平移出去（这一排靠右排，手机上换号时卡片会横移出屏幕）。
    // 所以同一排每一格的大小都盯着，变了就把开着的卡片按新位置重摆
    const chipWatcher = new ResizeObserver(es => {
      const rows = new Set(es.map(e => e.target.parentElement));
      for (const row of rows) for (const dd of row?.querySelectorAll(':scope > .dd') || []) {
        const panel = dd.querySelector(':scope > .dd-panel');
        if (panel && getComputedStyle(panel).visibility === 'visible') place(dd);
      }
    });
    function place(dd) {
      if (dd.closest('.acct-drawer-wrap')) return;
      // 看板外壳是 display: contents，量不出位置，要量这一格所在的那半块
      const half = dd.closest('.bar-head, .bar-tools'), panel = dd.querySelector(':scope > .dd-panel');
      if (!half || !panel) return;
      const b = half.getBoundingClientRect(), d = dd.getBoundingClientRect(), w = panel.offsetWidth;
      // 账号卡片挂价签（acct-ptags.js）：左边至少让出价签那么宽（--ptag-room，从对话区左边算起；手机上卡片已经跟着收窄了）
      const tagRoom = parseFloat(panel.style.getPropertyValue('--ptag-room')) || 0;
      const tagMin = tagRoom ? (dd.closest('.log')?.getBoundingClientRect().left || 0) + 8 + tagRoom : 0;
      let left = Math.max(8, Math.min(d.left + d.width / 2 - w / 2, innerWidth - w - 8));
      // 小标签在输入框底下，卡片是单独一张、浮在小标签上面，左边和小标签对齐（右边的小标签卡片往左收），左右都不出输入框
      // （不然权限卡片会飞出输入框、压到侧边栏上）；卡片比输入框还宽就只管不出窗口。--hang-origin 是小标签的中点，卡片从那里长出来
      if (half.classList.contains('bar-tools')) {
        const c = document.querySelector('.log:not(.off) form.composer')?.getBoundingClientRect();
        const lo = Math.max(8, c && c.width >= w ? c.left : 0, tagMin), hi = Math.min(innerWidth - 8, c && c.width >= w ? c.right : innerWidth);
        left = Math.max(lo, Math.min(d.left - 4, hi - w));
        dd.style.setProperty('--hang-origin', `${d.left + d.width / 2 - left}px`);
      }
      const over = parseFloat(getComputedStyle(half).getPropertyValue('--hang-over')) || 0;
      if (half.classList.contains('bar-tools')) {
        dd.style.setProperty('--hang-bottom', `${d.bottom - b.top - over}px`);
        dd.style.setProperty('--hang-gap', `${Math.max(0, d.top - b.top)}px`);
      } else {
        dd.style.setProperty('--hang-top', `${b.bottom - d.top - over}px`);
        dd.style.setProperty('--hang-gap', `${Math.max(0, b.bottom - d.bottom)}px`);
      }
      dd.style.setProperty('--hang-left', `${left - d.left}px`);
      // 卡片不许冲出窗口上下沿（号多了，矮屏幕上账号卡片会往上出界）：量出卡片这一头到窗口边还剩多高（留 8px）交给样式当最大高度。
      // 放不下的挂 tall，卡片整张滚；账号卡片例外，只有表头下面的表身（能选的号连同收起来的墓碑，.acct-body）自己缩、自己滚（见 style.css 最后一段）。
      // 量的时候先摘掉 tall，按内容原本多高来比，不然挂上以后变矮、下一次又摘掉，来回跳
      // 往上弹的卡片还要让开顶上浮着的圆按钮（手机上会盖住那三颗）：卡片横向跨过哪颗，上沿就停在哪颗底下 8px，按钮的位置当场量
      let ceil = 8;
      if (half.classList.contains('bar-tools')) {
        for (const btn of document.querySelectorAll('.bar-head > *')) {
          const r = btn.getBoundingClientRect();
          if (r.height && r.right > left && r.left < left + w) ceil = Math.max(ceil, r.bottom + 8);
        }
      }
      const room = Math.floor(half.classList.contains('bar-tools') ? d.top - 10 - ceil
        : innerHeight - (innerWidth > 760 ? b.bottom - over : b.bottom + 4) - 8);
      dd.style.setProperty('--hang-max', `${Math.max(120, room)}px`);
      panel.classList.remove('tall');
      panel.classList.toggle('tall', panel.scrollHeight > Math.max(120, room));
      // 宽屏的新会话页（.log.fresh-page）输入框在对话区正中间，往上弹空间不足：账号卡片改从小标签左边弹出。
      // 右边离小标签 10px（和往上弹时离小标签一样），上下以小标签为中心、用满对话区（各留 8px）；左边放不下就往右挪，
      // 宁可盖住小标签也不出对话区（对话区裁掉溢出的部分）。从小标签那里（--hang-ox、--hang-oy）长出来；小标签左边那段空隙由 .dd[data-hang-side]::after 连上。
      // 标记写成属性 data-hang-side、不挂类名：这一格的类名由 Vue 管（:class 的 on），点一下钉住时 Vue 把类名整个重写，
      // 若挂类名会被 Vue 重写抹掉而退回往上弹的位置；也不取名 side，避免与侧边栏的 .side 冲突。
      // 下沿让开底部标签页栏：栏固定贴窗口底、层级高于小标签那排（z-index 10 对 9），避免卡片下沿被底栏遮挡；
      // 栏收进窗口外（tab-tuck，宽窗口开着侧边栏）时量出来的上沿在窗口外，不用让
      const side = half.classList.contains('bar-tools') && panel.classList.contains('acct-panel') && innerWidth > 760
        && !!dd.closest('.log.fresh-page:not(.fresh-gone)');
      dd.toggleAttribute('data-hang-side', side);
      if (side) {
        const L = dd.closest('.log').getBoundingClientRect(), tb = document.querySelector('#app .tabbar')?.getBoundingClientRect();
        const floor = Math.min(L.bottom, tb?.height && tb.top < innerHeight ? tb.top : Infinity) - 8;
        dd.style.setProperty('--hang-max', `${Math.max(120, Math.floor(floor - L.top - 8))}px`);
        const h = panel.offsetHeight, x = Math.max(L.left + 8 + tagRoom, d.left - 10 - w);
        const y = Math.max(L.top + 8, Math.min(d.top + d.height / 2 - h / 2, floor - h));
        dd.style.setProperty('--hang-left', `${x - d.left}px`);
        dd.style.setProperty('--side-top', `${y - d.top}px`);
        dd.style.setProperty('--hang-ox', `${d.left + d.width / 2 - x}px`);
        dd.style.setProperty('--hang-oy', `${d.top + d.height / 2 - y}px`);
      }
    }
    // 窗口变高变矮（转屏、拖窗口、手机键盘弹出）时开着的卡片按新的空间重摆
    addEventListener('resize', () => {
      for (const p of document.querySelectorAll('.bar .dd-panel, .bar-tools .dd-panel')) {
        if (getComputedStyle(p).visibility === 'visible') place(p.parentElement);
      }
    });
    function hang(dd) {
      if (dd.closest('.acct-drawer-wrap')) return;
      // 下看板被搬进了输入框底下（toolsTo），不在 .bar 里
      const bar = dd.closest('.bar') || dd.closest('.bar-tools'), panel = dd.querySelector(':scope > .dd-panel');
      if (!bar || !panel) return;
      place(dd);
      panelWatcher.observe(panel);
      for (const x of dd.parentElement?.children || []) chipWatcher.observe(x);
      const other = [...bar.querySelectorAll('.dd-panel')].some(x => x !== panel && getComputedStyle(x).visibility === 'visible');
      if (other) {
        bar.classList.add('swap');
        clearTimeout(swapTimer);
        swapTimer = setTimeout(() => bar.classList.remove('swap'), 250);
      }
    }
    for (const type of ['pointerover', 'focusin']) {
      document.addEventListener(type, e => {
        const dd = e.target.closest?.('.bar .dd, .bar-tools .dd');
        if (dd && !(e.relatedTarget && dd.contains(e.relatedTarget))) hang(dd);   // 在同一格里移动不重算
      });
    }

    // 右键菜单（安卓长按、iPhone 和 iPad 双击，见 menu.js 的 on）：气泡和工具卡片都从这里拿，所以往下提供给所有子组件
    const menu = useMenu({ quote: chat.quote, refill: chat.refill, answer: chat.answer });
    // 菜单不带灰色说明小字（重命名后面那些，多余）；挑标签颜色那份的「当前」照留，那是在标哪个选着
    const openMenu = menu.open;
    menu.open = (e, items) => openMenu(e, items.map(it => (it.dot != null ? it : { ...it, hint: '' })));
    provide('menu', menu);
    provide('canQuote', () => !readonly.value);
    // 申请卡片（markdown.js 的 ```申请）：会话里 Claude 最后说的那段话带着申请、这一轮停下了、后面还没有人说话时，
    // 那张卡片的「同意」「不同意」才亮出来（item-row.js 的 markAsk）。只读、往上翻着没到末尾、正在发话时都不亮；
    // 中间插进来的汇报、传话、插话分身也算有人说过话了，前面的申请不再亮。按画出来的行（tab.rows）找，ItemRow 拿到的就是这些对象
    const hasAsk = it => ASK_RE.test(it.text || '') || (it.parts || []).some(p => p.kind === 'text' && ASK_RE.test(p.text || ''));
    const askLive = computed(() => {
      const tab = current.value;
      if (!tab || tab.fresh || tab.running || tab.cut || readonly.value) return null;
      const rows = tab.rows || [];
      for (let i = rows.length - 1; i >= 0; i--) {
        const it = rows[i];
        if (it.sidechain) continue;
        if (it.kind === 'text' || it.kind === 'call') return hasAsk(it) ? it : null;
        if (['user', 'subreport', 'handoff', 'relay'].includes(it.kind)) return null;
      }
      return null;
    });
    provide('askLive', askLive);
    // 带申请卡片的话答过了没有：点按钮交进来的「同意/不同意」在记录里被解析成紧跟其后的一行小字（session.py 的 notice，带 ask），
    // 看它后面那条小字就知道。答过的按钮恢复成点过的样子（item-row.js 的 markAsk），重开页面也在
    const askAnswer = it => {
      const rows = current.value?.rows || [];
      const nx = rows[rows.indexOf(it) + 1];
      return nx?.kind === 'notice' ? (nx.ask || null) : null;
    };
    provide('askAnswer', askAnswer);
    // 头像（avatar.js）：账号页「头像」那一行换、恢复；各处头像有图画图、没图画名字头一个字
    const avatar = useAvatar({ menu });   // 只读模式没有输入框，右键菜单里就不给「引用回复」

    // 标签页上点右键（手机上长按，v-longpress 自己计时，苹果设备上也能用；双击不弹）：重命名、编辑标签、复制路径、导出、关掉、归档
    const rename = reactive({ open: false, tab: null, name: '', error: '', busy: false });
    const openRename = tab => Object.assign(rename, { open: true, tab, name: tab.title || '', error: '', busy: false });
    async function saveRename() {
      const tab = rename.tab;
      if (!tab || rename.busy) return;
      rename.busy = true;   // 完整模式下要等 Claude 空闲、收掉连着的 CLI，可能要一会儿
      try {
        // 侧边栏里没开着的会话（sideMenu 交来的是会话摘要）：先在服务器上打开它（不切过去），改好只把名字写回摘要。
        // 用户正等着改名的结果，照正在看的打开（focus），不排在后台恢复的队伍后面
        const own = tabs.value.includes(tab);
        if (!own) await openOnServer(tab.path);
        const r = await api(`/api/tabs/${tab.id}/title`, { method: 'POST', body: { title: rename.name } });
        own ? applyReply(tab, r) : (tab.title = r.title);
        sessions.renamed(tab.id, r.title);
        rename.open = false;
      } catch (e) {
        rename.error = e.message;
      }
      rename.busy = false;
    }
    async function copyPublicShare(tab) {
      if (people.shareBusy.value) return;
      people.shareBusy.value = true;
      say('正在创建分享链接…', { ms: 0 });
      try {
        const url = await sessions.shareLink(tab);
        if (!await menu.copy(url, '分享链接')) {
          window.prompt('分享链接已经创建；请从这里手动复制：', url);
        }
      } catch (e) { fail('创建分享链接', e); }
      finally { people.shareBusy.value = false; }
    }
    async function revokePublicShare(tab) {
      if (people.shareBusy.value) return;
      people.shareBusy.value = true;
      say('正在撤销分享链接…', { ms: 0 });
      try {
        const { revoked } = await sessions.revokeShare(tab);
        say(revoked ? `已撤销 ${revoked} 条分享链接` : '这个会话没有待撤销的分享链接');
      } catch (e) { fail('撤销分享链接', e); }
      finally { people.shareBusy.value = false; }
    }
    // 关闭其他标签页（橙字）：先切到这个，再把别的一个个关掉，和点它们的 × 一样只是从这台设备的标签栏拿掉。
    // 先切过去，免得每关一个、正在看的就跳到旁边那个上去。只剩它一个时不给这一项
    const closeOthersItem = tab => (tabs.value.length > 1 ? [{ icon: 'closeOthers', label: '关闭其他标签页', tone: 'warn', run: () => {
      menu.close();
      select(tab);
      tabs.value.filter(t => t !== tab).forEach(close);
    } }] : []);
    // 打开、关上群聊会话：打开时服务器从各成员的会话记录补出前文，要读几份记录，先说一句在做
    async function toggleQun(tab) {
      const on = !tab.qun?.on;
      if (on) say('正在打开群聊会话，从会话记录补出前文…', { ms: 0 });
      try {
        const r = await api(`/api/tabs/${tab.id}/qun`, { method: 'POST', body: { on } });
        applyReply(tab, r);
        say(on ? `群聊会话已打开：这个会话是 1 号，下面的分身、子会话按开的先后排号，@号码 叫谁就只叫醒谁` : '群聊会话已关上，照原来的方式汇报');
        loadQun(tab);
      } catch (e) { fail(on ? '打开群聊会话' : '关上群聊会话', e); }
    }
    function tabMenu(e, tab, head = []) {
      if (tab.source === 'api') return menu.open(e, [...head, { icon: 'eye', label: '查看只读会话', run: () => openTab(tab.path) }]);
      if (tab.fresh) {   // 还没建出会话，能做的只有关掉
        return menu.open(e, [{ icon: 'close', label: '关闭标签页', run: () => { menu.close(); close(tab); } }, ...closeOthersItem(tab)]);
      }
      menu.open(e, [
        ...head,
        // 自动审稿的会话才有（跑过 review.py 或选了审稿人设卡）：侧边栏里没开着的先打开、切过去再开看板
        ...(review.reviewable(tab) ? [{ icon: 'board', label: '审稿看板', run: async () => {
          menu.close();
          try { tabs.value.includes(tab) ? select(tab) : await openTab(tab.path); } catch (e) { return fail('打开会话', e); }
          nextTick(review.openReview);
        } }] : []),
        { icon: 'pencil', label: '重命名', hint: readonly.value ? '仅修改显示名称' : '同步写入会话记录',
          run: () => { menu.close(); openRename(tab); } },
        { icon: 'tag', label: '编辑标签…', run: () => { menu.close(); sessions.openTagEdit(tab); } },
        // 自己的会话：打开下看板工作设备那一格的卡片（devices.js、服务器 workdev.py）。侧边栏里没开着的先打开、切过去
        ...(people.me.devices && devices.dev.work && devices.workMine(tab) ? [{ icon: 'monitor', label: '工作设备…',
          hint: 'workOff' in tab ? devices.workText(tab) : '',
          run: async () => {
            menu.close();
            try { tabs.value.includes(tab) ? select(tab) : await openTab(tab.path); } catch (e) { return fail('打开会话', e); }
            devices.loadDevices();
            setTimeout(() => (sessions.openDd.value = 'work'));   // 等这次点击传完再展开，理由同下面的可见范围
          } }] : []),
        // 群聊会话（服务器 groupchat.py，开放名单上的账号才有 qun）：开关在顶层会话上，打勾表示开着
        ...(tab.qun?.top ? [{ icon: 'chat', label: '群聊会话', check: !!tab.qun.on, run: () => { menu.close(); toggleQun(tab); } }] : []),
        { icon: 'copy', label: '复制会话路径', run: () => menu.copy(tab.path, '路径') },
        ...(people.canPublicShare(tab) ? [
          { icon: 'link', label: '复制分享链接', hint: '对方登录后仅可查看', run: () => { menu.close(); copyPublicShare(tab); } },
          { icon: 'unlink', label: '撤销分享链接', run: () => { menu.close(); revokePublicShare(tab); } },
        ] : []),
        // 导出的是正在看的那个：侧边栏里没开着的会话先打开、切过去再导出
        { icon: 'download', label: '导出 Markdown', run: async () => {
          menu.close();
          try { tabs.value.includes(tab) ? select(tab) : await openTab(tab.path); } catch (e) { return fail('打开会话', e); }
          nextTick(exportMd);
        } },
        // 侧边栏里没开着的会话没有「关闭标签页」
        ...(!tabs.value.includes(tab) ? []
          : [{ icon: 'close', label: '关闭标签页', hint: '仅本设备', run: () => { menu.close(); close(tab); } }, ...closeOthersItem(tab)]),
        { icon: 'archive', label: '归档', tone: 'warn', run: () => { menu.close(); archiveWhy(tab) ? say(archiveWhy(tab), { err: true }) : archive(tab); } },
      ]);
    }
    // 侧边栏「最近」右边的漏斗和标签（漏斗的几项照 Gemini）：选中的那项打勾（菜单的 check），前面画状态点（stateDot）或标签色点
    function sideStateMenu(e) {
      const f = sessions.sideFilter, pick = state => () => { menu.close(); f.state = state; };
      menu.open(e, [
        { label: '全部', check: !f.state, run: pick('') },
        { label: '有新消息', stateDot: 'unread', check: f.state === 'unread', run: pick('unread') },
        { label: '需要处理', stateDot: 'attention', check: f.state === 'attention', run: pick('attention') },
        { label: '进行中', stateDot: 'run', check: f.state === 'run', run: pick('run') },
      ]);
    }
    let sideTagSnapshot = { tests: null, items: null };
    async function sideTagMenu(e) {
      const f = sessions.sideFilter, pick = tag => () => { menu.close(); f.tag = tag; };
      const anchor = { clientX: e.clientX, clientY: e.clientY, preventDefault() {} };
      e.preventDefault();
      const tests = sessions.showTests.value;
      const cached = sideTagSnapshot.tests === tests ? sideTagSnapshot.items : null;
      const rows = (data, note = '', retry = false) => {
        let list = data ? [...data] : [];
        if (f.tag && !list.some(t => t.name === f.tag)) list.unshift({ name: f.tag, count: 0 });
        return [
          ...(note ? [{ note }] : []),
          ...(retry ? [{ label: '重试加载标签', run: () => sideTagMenu(anchor) }] : []),
          { label: data && !data.length && !note ? '暂无带标签的会话' : '全部标签', check: !f.tag, run: pick('') },
          ...list.map(t => ({ label: t.name, dot: tagHue(t.name), hint: String(t.count), check: f.tag === t.name, run: pick(t.name) })),
        ];
      };
      menu.open(anchor, rows(cached, cached ? '正在更新标签…' : '正在加载标签…'));
      const mine = menu.menu.items;
      try {
        const list = await sessions.loadSideTags();
        if (!Array.isArray(list)) throw new Error('标签列表格式不正确');
        if (sessions.showTests.value !== tests) return;
        sideTagSnapshot = { tests, items: list };
        if (menu.menu.items === mine) menu.open(anchor, rows(list));
      } catch (err) {
        if (menu.menu.items !== mine) return;  // 用户已经关掉或换了菜单，不重新弹出来。
        menu.open(anchor, rows(cached, (cached ? '标签未更新，显示上次结果' : '标签暂未加载') + '：' + err.message, true));
      }
    }
    // 侧边栏里的会话：第二行的「⋯」、右键（手机上长按）弹出和右上角「⋯」同一份菜单。
    // 开着的就用那个标签页；没开着的直接用会话摘要（编号、路径、名字、标签、所属用户都有），不为了弹菜单切过去
    // 置顶放在最前面：手机上往右划这一行也行（pinSwipe），电脑上没有划的手势，靠这一项。
    // 再往上是一行不能点的小字：接着聊要花多少（会话冷热，sessions.js 的 heatNote；旧后端不给就没有）
    // 置顶后面是「移到分组」（sessions.js 的分组）：点了换成挑组的菜单。挂在父会话下面的分身、子会话（kid）跟着父会话走，不给这一项
    const sideMenu = (e, s, kid = false) => tabMenu(e, tabs.value.find(t => t.id === s.id) || s, [
      ...(sessions.heatNote(s) ? [{ note: sessions.heatNote(s) }] : []),
      ...(sessions.sidePins.value ? [{ icon: 'pin', label: s.pinned ? '取消置顶' : '置顶', run: () => { menu.close(); sessions.togglePin(s); } }] : []),
      ...(sessions.groupsOn.value && !kid && !s.kid && s.source !== 'api' ? [{ icon: 'folder', label: '移到分组',
        hint: sessions.groupsAll.value.find(g => g.id === s.group)?.name || '', run: () => groupPick(e, s) }] : [])]);
    // 挑组：各组（现在在的那个打勾）、新建分组、在组里的再给「移出分组」，就在原来那个菜单的位置换上
    function groupPick(e, s) {
      menu.open(e, [
        ...sessions.groupsAll.value.map(g => ({ label: g.name, check: s.group === g.id,
          run: () => { menu.close(); sessions.moveToGroup(s, g.id); } })),
        { label: '新建分组…', run: () => { menu.close(); sessions.openGroupEdit('new', null, s); } },
        ...(s.group ? [{ label: '移出分组', run: () => { menu.close(); sessions.moveToGroup(s, null); } }] : []),
      ]);
    }
    // 分组标题的「⋯」、右键（手机上长按）：改名、删掉（组里的会话回到「最近」，会话本身不删）
    const groupMenu = (e, g) => menu.open(e, [
      { label: '重命名分组…', run: () => { menu.close(); sessions.openGroupEdit('rename', g); } },
      { label: '删除分组…', tone: 'danger', run: () => { menu.close(); sessions.openGroupEdit('del', g); } },
    ]);

    // 归档：停用这个会话（连同它的分身、子会话），谁都打不开、不能发话，会话文件不动，随时能取消（见服务器 users.py「归档的会话」）。
    // 能不能归档和服务器 users.archive_why 一个规矩：所属用户和查看器账号，无主会话只有查看器账号，单用户实例里打开的人就是查看器账号。
    // 不弹确认（取消归档一下就回来）；归档好了这台设备上开着的这一家子的标签页关掉、侧边栏的行淡出，别的设备上开着的由推送关
    const archiveWhy = tab => (!people.me.multi || people.me.admin ? ''
      : !tab.owner ? '无主会话仅查看器账号可归档'
      : tab.owner === people.me.name ? '' : `这是 ${dn(tab.owner)} 的会话，仅 ${dn(tab.owner)} 和查看器账号可归档`);
    const archiving = new Set();
    async function archive(tab) {
      if (archiving.has(tab.id)) return;
      archiving.add(tab.id);
      const name = tab.title || fileName(tab.path);
      say(`正在归档「${name}」…`, { ms: 0 });
      try {
        const r = await sessions.setArchived(tab.id, true);
        const ids = r.ids?.length ? r.ids : [tab.id];
        tabs.value.filter(t => t === tab || ids.includes(t.id)).forEach(close);
        sessions.forget(ids);
        say(`已归档「${name}」${r.count > 1 ? `和它的 ${r.count - 1} 个分身、子会话` : ''}，可在全部会话底部的「已归档」中取消归档`, { ms: 6000 });
      } catch (e) { fail(`归档「${name}」`, e); }
      archiving.delete(tab.id);
    }
    // 标签上点右键：挑颜色。「自动多彩」是按名字自动配的那种，前面的色点就是它会用的颜色
    function tagColorMenu(e, name) {
      const cur = sessions.tagColors[name];
      const pick = color => { menu.close(); sessions.setTagColor(name, color); };
      menu.open(e, [
        { label: '自动多彩', dot: PALETTE[autoColor(name)].h, hint: cur == null ? '当前' : '', run: () => pick(null) },
        ...PALETTE.map((p, i) => ({ label: p.name, dot: p.h, hint: cur === i ? '当前' : '', run: () => pick(i) })),
      ]);
    }
    provide('tagColorMenu', tagColorMenu);

    // 全部会话里的卡片上点右键（安卓长按、iPhone 和 iPad 双击）：编辑标签、复制路径
    function cardMenu(e, s) {
      if (s.source === 'api') return tabMenu(e, s);
      menu.open(e, [
        { label: '编辑标签…', run: () => { menu.close(); sessions.openTagEdit(s); } },
        { label: '复制会话路径', run: () => menu.copy(s.path, '路径') },
        ...(people.canPublicShare(s) ? [
          { label: '复制分享链接', run: () => { menu.close(); copyPublicShare(s); } },
          { label: '撤销分享链接', run: () => { menu.close(); revokePublicShare(s); } },
        ] : []),
      ]);
    }

    // 分享链接（地址后面带 #s=<会话编号>，或者服务器把 /share/<凭证> 转来的 #share=<凭证>，凭它换会话编号，见 server.open_share）：
    // 打开那个会话并切过去，打开了就把这截从地址栏去掉，刷新不会再开一次。游客被拒时链接留着：登录后整页刷新，会再开一次
    async function openShared() {
      const hash = new URLSearchParams(location.hash.slice(1)), token = hash.get('share');
      if (!hash.get('s') && !token) return;
      // 带着原来的 state：返回键（back.js）靠它认这一步
      const drop = () => history.replaceState(history.state, '', location.pathname + location.search);
      try {
        await openSid(token ? (await api(`/api/share/${encodeURIComponent(token)}`, { method: 'POST' })).sid : hash.get('s'));
        drop();
      } catch (e) {
        if (e.status === 403 && people.me.multi && !people.me.name) {
          say(`${e.message}（登录后将自动打开此会话）`, { err: true, ms: 0 });
        } else {
          drop();
          fail('打开分享的会话', e);
        }
      }
    }

    // 已有内容的后台同步不再挤进正文：短请求不闪，较久的只用悬浮小球提示。
    const cachedSync = t => !!(t && !t.fresh && t.contentReady && !t.running && !t.sending && !t.stateError && !t.loadError
      && (t.recordsLoading || t.recordPending || t.statePending));
    const cacheSyncOrb = ref(false);
    let cacheSyncTimer = 0;
    watch(() => cachedSync(current.value), busy => {
      clearTimeout(cacheSyncTimer);
      if (!busy) cacheSyncOrb.value = false;
      else cacheSyncTimer = setTimeout(() => { cacheSyncOrb.value = cachedSync(current.value); }, 160);
    });

    // 导出成 Markdown 存到本地（整段对话，不只是已经画出来的那一截）
    const exporting = ref(false);
    async function exportMd() {
      const tab = current.value;
      if (!tab || exporting.value) return;
      exporting.value = true;
      try {
        const r = await exportMarkdown(tab);
        menu.say(`已导出 ${r.items} 条`);
      } catch (e) {
        fail('导出', e);
      }
      exporting.value = false;
    }

    // 首次恢复要等内容排好再定位；占位标签不能提前成为“已经显示过”，否则首批正文会被当成增量弹起来。
    let placedLog = null;
    watch(() => [active.value, scroller.value, current.value?.loading, current.value?.recordsLoading, current.value?.contentReady], () => {
      const tab = current.value, el = scroller.value;
      if (!tab || !el) return;
      if (placedLog !== el) {
        placedLog = el;
        chat.autoGrow();
        if (tab.shown) minimap.recalibrate();
      }
      if (tab.shown || tab.loading || tab.recordsLoading || (!tab.fresh && !tab.contentReady)) return;
      chat.autoGrow();
      el.scrollTop = tab.fresh ? 0 : el.scrollHeight;
      minimap.recalibrate();
      tab.shown = true;
    }, { flush: 'post' });

    // 多用户实例没有游客（只改前端交互，服务器那边照旧）：没登录、登录失效、退出以后，
    // 整页只有登录 / 注册那一个界面（login），别的什么都不画，也不去恢复标签页、连推送。
    // wait：还没确认是谁，先空着，免得游客先闪一下主界面；确认是谁失败了照常画主界面，那里写着出错原因和重试
    const authGate = computed(() => {
      const me = people.me;
      if (!me.loaded && !me.error) return 'wait';
      return me.loaded && me.multi && !me.name ? 'login' : 'app';
    });
    // 启动画面（index.html 的 #boot）等当前会话的首批内容显示出来才收起：确认是谁（wait）、恢复标签页、取最后一段记录，
    // 这几步以前整页白着或空着。登录页、没有标签页、新会话页、打开出错（页面上写着原因）都直接收；
    // 不设自动超时收起：某一步等待较久时在启动画面上提供「先进去」「重新加载」按钮由用户选择
    const bootTabs = ref(false);   // 标签页恢复完了没有（下面 load 那条，成功失败都算完）
    watch(authGate, g => g === 'app' && window.__boot?.stage?.('正在取会话内容'), { immediate: true });
    watch(() => {
      if (authGate.value === 'login') return true;
      if (authGate.value !== 'app' || !bootTabs.value) return false;
      const t = current.value;
      return !t || !!(t.shown || t.fresh || t.failed || t.loadError || t.stateError);
    }, ok => ok && window.__boot?.done(), { immediate: true });
    // 宽屏上侧边栏常驻（sessions.js 的 sideWide）：页面根上挂 side-docked，样式把页面挤到侧边栏右边、去掉压暗的那层。
    // 只在主界面挂：登录页、还没确认是谁时根本没画侧边栏，挂上了登录卡片会偏到右边去
    // 页面让开、回来以前是 #app 的 margin-left 过渡 0.26 秒：每一帧都要把整段正文重排重画，长会话一帧几百毫秒，开合会卡。
    // 现在只排一次版：类名一挂正文就到新位置，再把正文那块（.logwrap，里面没有固定定位的东西）用 transform 从原来的位置平移过去，只挪画面。
    // 顶上那排、标签页栏、待办页底下那条是固定定位，照旧自己过渡 left。
    // 平移多少按正文那一栏（.log-body）的中线算，不按 .logwrap 自己的左边：正文那栏在页面里居中，侧边栏挤进来时外框左边挪 290、
    // 正文那栏的中线只挪一半左右，按外框算的话开头那一帧正文先往反方向跳一截再滑回来
    // 宽屏的新会话页（fresh-page）里 .log-body 是 display: contents，没有框，量出来是 0，两头相减不动、整页瞬移：
    // 这时量 .log 本身去掉滚动条的中线，它左右内边距一样，正文那栏的中线就在这里
    let dockSlide = null, dockPins = [];
    const dockMid = wrap => {
      const log = wrap.querySelector(':scope > .log:not(.off)');
      const r = (log?.querySelector(':scope > .log-body') || wrap).getBoundingClientRect();
      if (r.width || !log) return (r.left + r.right) / 2;
      return log.getBoundingClientRect().left + log.clientLeft + log.clientWidth / 2;
    };
    // 宽屏（sideWide）挂 side-wide：侧边栏的样子（不压暗、没阴影、窄框）跟它走，不跟 side-docked 走。
    // 收起时 side-docked 一摘掉，侧边栏还在滑出去，以前那 0.26 秒铺满全屏的压暗层从不透明淡到透明，整页闪一下黑
    watch(() => authGate.value === 'app' && sessions.sideWide.value, v => {
      document.documentElement.classList.toggle('side-wide', v);
    }, { immediate: true });
    watch(() => authGate.value === 'app' && sessions.sideOpen.value && sessions.sideWide.value, v => {
      const root = document.documentElement, wrap = document.querySelector('#app > .logwrap');
      const move = !!wrap && root.classList.contains('side-docked') !== v && !matchMedia('(prefers-reduced-motion: reduce)').matches;
      const from = move ? dockMid(wrap) : 0;   // 上一次还在平移时量到的是画面上的位置，从那里接着走
      root.classList.toggle('side-docked', v);
      if (!move) return;
      dockSlide?.cancel();
      for (const a of dockPins) a.cancel();
      const dx = from - dockMid(wrap), opt = { duration: 260, easing: 'cubic-bezier(0.2, 0.7, 0.2, 1)' };
      dockSlide = dx ? wrap.animate([{ transform: `translateX(${dx}px)` }, { transform: 'none' }], opt) : null;
      // 贴着 .logwrap 右边的刻度盘、回到顶部 / 底部，还有顶上那段渐隐（::before，整宽）：侧边栏开合不改右边，它们本来就不动，
      // 跟着整块平移的话起手一帧被甩开一大截再滑回原处，看着像闪现。
      // 同样的曲线、同样的时长反着挪回来，正好抵消。用 translate 属性，不碰它们自己的 transform（刻度盘的居中、按钮的浮出）
      const back = [{ translate: `${-dx}px 0` }, { translate: '0 0' }];
      dockPins = dx ? [...wrap.querySelectorAll(':scope > .mm, :scope > .to-jump')].map(el => el.animate(back, opt))
        .concat(wrap.animate(back, { ...opt, pseudoElement: '::before' })) : [];
    }, { immediate: true });
    // 没固定垂直标签栏、宽窗口开着侧边栏时，底部标签页栏移出窗口（sessions.tabbarTuck）：输入框和小标签那排跟着降下去、收起侧边栏一起升回来
    // （style.css 的 html.tab-tuck）
    watch(() => authGate.value === 'app' && sessions.tabbarTuck.value, v => {
      document.documentElement.classList.toggle('tab-tuck', v);
    }, { immediate: true });
    // 开了底部标签页：标签页栏固定贴在窗口最底下，量出它的高度交给样式（--tabbar-h），底下那排小标签连同输入框往上让开这么高，
    // 不被它盖住（不然开了以后被控制区挡住）；没有标签页栏时是 0。栏的高度会变（手机上标签页高一点），所以一直盯着
    const tabbarWatcher = new ResizeObserver(([e]) =>
      document.documentElement.style.setProperty('--tabbar-h', `${e.target.offsetHeight}px`));
    // 垂直标签页（sessions.sideTabs）时标签页在侧边栏里，底下没有栏，也是 0
    watch([() => sessions.sideTabs.value, authGate], () => nextTick(() => {
      tabbarWatcher.disconnect();
      const bar = document.querySelector('#app .tabbar');
      if (bar) tabbarWatcher.observe(bar);
      else document.documentElement.style.setProperty('--tabbar-h', '0px');
    }), { immediate: true });
    // 顶上那几颗按钮（侧边栏、分身药丸、新建、审稿、「⋯」、沉浸）压没压到正文那一栏：压到了一起垫页面同色的圆底（style.css 的 html.bar-over），
    // 没压到都不垫。不按屏宽一刀切：以前窄过 760px 才垫、沉浸那颗一直垫，中间那段按钮已经叠在字上了却没底。
    // 正文那一栏 = 正在看的 .log 去掉左右留白；只看横向，往下滑时正文会从所有按钮底下走过。
    // 窗口、正文区大小变了，顶上按钮增减、药丸里的字变了，换了会话都重量，一帧最多量一次；侧边栏开合那段平移进行中量到的是半路的位置，平移完再量。
    // 只量正在看的那一页：后台常驻的页只是 visibility: hidden，也有 offsetParent，以前取第一个有 offsetParent 的，
    // 切到排在最前面的常驻页时量到的是它刚起步、还停在屏幕外的翻页动画，判成没压到，动画走完又没人重量，打底就一直没了。
    // 翻页动画进行中同理不量，滑完（slide.to 清空）再量
    {
      let queued = false;
      const soon = () => { if (!queued) { queued = true; requestAnimationFrame(markBarOver); } };
      function markBarOver() {
        queued = false;
        if (dockSlide?.playState === 'running' || slide.to) return;
        const log = document.querySelector(`#app .log[data-tab="${CSS.escape(active.value || '')}"]`)
          || [...document.querySelectorAll('#app .log:not(.log-peek):not(.off)')].find(l => l.offsetParent);
        let over = false;
        if (log) {
          const r = log.getBoundingClientRect(), cs = getComputedStyle(log);
          const left = r.left + parseFloat(cs.paddingLeft), right = r.left + log.clientWidth - parseFloat(cs.paddingRight);
          over = [...document.querySelectorAll('.bar-head .icon-btn, .bar-head .fam-pill, .immerse-btn')].some(b => {
            const br = b.getBoundingClientRect();
            return br.width > 0 && br.right > left && br.left < right;
          });
        }
        document.documentElement.classList.toggle('bar-over', over);
      }
      const ro = new ResizeObserver(soon), mo = new MutationObserver(soon);
      const attach = () => nextTick(() => {
        ro.disconnect(); mo.disconnect();
        for (const l of document.querySelectorAll('#app .log:not(.log-peek)')) ro.observe(l);
        const head = document.querySelector('header.bar');
        if (head) mo.observe(head, { childList: true, subtree: true, characterData: true });
        soon();
      });
      watch([current, authGate, () => tabs.value.length], attach, { immediate: true });
      watch(() => sessions.sideOpen.value && sessions.sideWide.value, () => nextTick(() => (dockSlide ? dockSlide.finished.then(soon, soon) : soon())));
      watch(() => slide.to, to => !to && soon());
      window.addEventListener('resize', soon);
    }
    const rootReady = sessions.loadRoot();
    rootReady.then(sessions.loadSettings);   // 失败时它自己会报、看板上挂着重试
    // 宽屏上侧边栏一打开页面就常驻着：登录确认好了就先画这台设备上存的上次那一页、再取新的（打开侧边栏那一下才取的话，这里没人点）。
    // 不等标签页恢复完（load）：等它的话，页面打开要 1.5 秒左右才有列表
    people.meReady.then(() => {
      if (authGate.value !== 'login' && sessions.sideOpen.value) {
        sessions.prefillSide();
        sessions.loadRecent();
      }
    });
    people.meReady.then(() => authGate.value !== 'login' && load(people.meReady).finally(() => { bootTabs.value = true; }).then(async () => {
      // 首屏定位由上面的就绪watch完成，避免恢复末尾再拉一次视口。
      connect();
      // 常驻着时换了会话（新建的会话也算）就顺手刷新列表，里面的选中和顺序跟着变
      watch(active, () => sessions.sideOpen.value && sessions.sideWide.value && sessions.loadRecent());
      // 侧边栏开着时列表不会自己变（每 3 秒问的只有状态点），别的会话说了话、时间和顺序都停在上次取的时候：
      // 开着、页面在前台就每 30 秒重取一次第一页（很轻），切回页面时也取一次；顺序变了的行滑过去
      // 推送下发着的时候（sessions.sideFeed）列表变了服务器会说（sideDirty），这里只每 5 分钟兜底一次，接住终端里新建的会话这类服务器不提醒的
      const sideTick = () => sessions.sideOpen.value && !document.hidden && sessions.loadRecent({ flip: true });
      setInterval(() => (!sessions.sideFeed.value || sessions.recentAge() > 300000) && sideTick(), 30000);
      document.addEventListener('visibilitychange', sideTick);
      await openShared();
      // 页面开着时又粘贴了一个分享链接：只换了 # 后面那截，页面不会刷新
      window.addEventListener('hashchange', openShared);
      // 新设备（或者标签页都关了）打开页面，一个标签页都没有：直接开一个新会话标签页，不用先去找加号。
      // 只读模式不能新建，得等服务器配置到了才知道是不是只读；配置没取到就不开，看板上挂着重试
      await rootReady;
      const freshIfEmpty = () => {
        if (!tabs.value.length && !readonly.value && !sessions.configError.value) sessions.openFresh();
      };
      freshIfEmpty();
      // 之后标签页全没了（关掉最后一个，不管它是不是新会话；或者看不到了被撤掉）也一样补一个新会话标签页，
      // 和浏览器关掉最后一个标签页就开新标签页一个道理：空页面没有意义
      watch(() => tabs.value.length, freshIfEmpty);
    }));

    // 底下那排小标签放不下时按先后让地方：先把 Remotes 缩成图标加台数（.bar-tools.fit-dev），
    // 还不够再不写模型后面的思考强度（fit-effort），再挤先截模型名（最窄留到「Opu…」，39-core-chip-row.css 的 model-dd 最小宽度；权限不截）。
    // 花费并回上下文那颗（fit-merge：花费那颗藏起来，上下文的卡片里带回两种视角的切换，toolsMerged）排在模型截到最窄之后（优先保留金额显示）。
    // 窄屏与宽屏均保持单行与相同的让位顺序。
    // 量法：每次从不让开始一档一档加，看小标签里的字有没有被截、三段有没有出界；在同一帧里改 class、量，画出来的只有最后那一档。
    // 宽度变了（ResizeObserver）、小标签里的字变了（MutationObserver：换会话、换模型、台数和花费变了）都重量，一帧最多量一次
    const toolsMerged = ref(false);
    {
      let bar = null, queued = false;
      const ro = new ResizeObserver(() => soon()), mo = new MutationObserver(() => soon());
      const attach = () => {
        if (bar?.isConnected) return true;
        ro.disconnect(); mo.disconnect();
        // 页面里不止一个 .bar-tools：窄屏的账号抽屉里也有一个（acct-drawer-tools，只放账号卡片，一直在页面里）。这一排搬进输入框底下的槽以后排在它后面，
        // 只取第一个会抓到抽屉里的空壳而测不出拥挤：认带小标签那排（.chips）的那个
        bar = [...document.querySelectorAll('.bar-tools')].find(b => b.querySelector(':scope > .chips')) || null;
        if (!bar) return false;
        ro.observe(bar);
        mo.observe(bar, { childList: true, subtree: true, characterData: true });
        return true;
      };
      // skipModel：模型名截了不算挤（它有最小宽度，截到底还放不下会出界，照样量得到）
      const tight = (skipModel = false) => {
        const chips = bar.querySelector(':scope > .chips');
        if (!chips) return false;
        const box = chips.getBoundingClientRect();
        // 一颗颗看有没有出界（手机上三段拆开排，分段本身没有框；状态那几颗多包了一层 grp-cs，所以按后代找）；藏起来的、不成框的量出来是 0 宽，跳过
        for (const el of chips.querySelectorAll('.chip-grp > *')) {
          const r = el.getBoundingClientRect();
          if (r.width && (r.left < box.left - 1 || r.right > box.right + 1)) return true;
        }
        for (const t of chips.querySelectorAll('.chip > .chip-text')) if (!(skipModel && t.closest('.model-chip')) && t.scrollWidth > t.clientWidth + 1) return true;
        return false;
      };
      function fit() {
        queued = false;
        if (!attach()) return;
        bar.classList.remove('fit-dev', 'fit-effort', 'fit-merge');
        if (tight()) {
          bar.classList.add('fit-dev');
          if (tight()) {
            bar.classList.add('fit-effort');
            if (tight(true)) bar.classList.add('fit-merge');
          }
        }
        toolsMerged.value = bar.classList.contains('fit-merge');
      }
      function soon() {
        if (queued) return;
        queued = true;
        requestAnimationFrame(fit);
      }
      watch(() => authGate.value === 'app', on => on && nextTick(soon), { immediate: true });
      // 换会话、这一排搬到别的槽里时重新找、重量：刚进页面时这一排可能还没画出来，以前就再也不量了
      watch([active, toolsTo], () => nextTick(soon));
    }

    const exposed = {
      cachedSync, cacheSyncOrb, authGate, tabs, active, current, setLog, select, close, keepShown, slide, narrow, onTouchStart, onTouchEnd, onSideTouchStart, onSideTouchMove, onSideTouchEnd, onSideTouchCancel, onSideClickCapture, sideSettled, sideHidden, pushLost, retrySync, syncState, pendingText, retryQun,
      dragOn: { touchmovePassive: onTouchMove, touchcancelPassive: onTouchCancel }, peeks, pagerOn, sideDrag, acctDrag, acctDrawerOpen, acctTo, closeAcctDrawer, pickAccount,
      // 账号表里热名额展开的会话：点了收起账号面板、打开那个会话（quota.js 的 hotLine）
      openHotSid: sid => { closeAcctDrawer(); sessions.openDd.value = ''; openSid(sid); },
      show, filterLabels, follow, mdUser, canFull, full, setFull, perf, KEEP_CHOICES, THEMES, theme,
      ...minimap, ...chat, ...sendFix, ...sessions, ...finder, ...quota, ...people, ...reserve, ...devices, ...selfAdd, ...personas, ...avatar, ...todos, ...stats, ...latencyMonitor, ...round, accountRound, ...voice, ...review, ...notify,
      // 侧边栏里挑会话、开新会话、去搜索都先调它：待办页、吃什么页开着就收起（挑的正是眼下这个会话时 active 不变，上面那个 watch 接不到）
      sideDone: () => { closePages(); sessions.sideDone(); }, closePages, overPage,
      // 待办页、吃什么页互相顶替：开一个就收起另一个
      openTodos: () => { eat.closeEat(); todos.openTodos(); }, openEat: () => { todos.closeTodos(); eat.openEat(); }, ea: eat.ea, eatOn, ctxMap, ctxView, loadCtxMap, jumpCtx, ctxManage, sortedAccounts, accountGroups, defaultChoices, deadOpen, acctSections, awsFold, awsOpen, pickAwsGroup, acctTagRows, agySplit, acctOn, pickPool, acctLive, acctWarm, acctCool, priceList, priceRows, priceNum, priceFull, priceTags, splitPop, rowIn, rowOut, fallbackAccount, effortOf, modelOf, pickFreshAccount, MODE_TIPS, menu, exportMd, exporting,
      acctFit, acctShown, toolsMerged, freshPage, freshGone, toolsTo, modeShort, effortLabel, effortChoices, draftHead, chipModel, modelMenu, modelGroups, menuModel, fastPair, fastOn, menuTarget, toggleFast, tabMenu, sideMenu, groupMenu, sideStateMenu, sideTagMenu, cardMenu, tagColorMenu, tagStyle, rename, saveRename, readonly, tabTip, showTabTip, lastSaid,
      copyPublicShare, revokePublicShare,
      accountExpired: quota.accountExpired,
      acctFamily: familyOf,   // 号名写成图标 + 编号（acct-tag.js）时认是哪一家
      acctNumWidth,
      todoSplit, touch, fileName, clock, kilo, kiloInt, ago, shortModel, spentText, pointsVer, procMark, promoTag: quota.promoTag,      say,   // 模板里直接弹说明（请求大小提醒，手机上没有悬停）
    };
    // 返回键先收起最上面那一层（back.js）。从上往下排：菜单、小标签的卡片（只算手机上点开的，电脑上悬停开关不记步）、
    // 弹窗（.over 那两个压在最上面，其余照 index.html 里的先后、后写的盖在先写的上面）、侧边栏的设置页和账号页、窄屏上的侧边栏抽屉；
    // 最底下：正看着分身、子会话时，返回键和左上角的「返回主会话」一样，回到开它出来的会话（再往上还有就接着回）
    const ex = exposed, mask = (o, close = () => (o.open = false)) => ({ open: () => !!o.open, close });
    const imgLayer = { open: () => imgView.open, close: closeImgView };
    const layers = [
      imgLayer,   // 看大图盖在最上面（img-view.js）
      { open: () => !!menu.menu.items.length, close: menu.close },
      { open: () => touch && !!sessions.openDd.value && !acctDrawerOpen.value, close: () => (sessions.openDd.value = '') },
      { open: () => !!(ex.rv.open && ex.rv.confirm), close: () => ex.rv.busy || (ex.rv.confirm = false) },
      mask(ex.ledger), mask(ex.priceList), mask(ex.traffic), mask(ex.admin), mask(ex.board), mask(ex.us), mask(ex.qr), mask(ex.dev, ex.closeDevices),
      { open: () => !!ex.pc.ask, close: () => ex.answerAsk(false) }, mask(ex.pc, ex.closePersonas),
      mask(ex.rb), mask(ex.rv), mask(ex.pw), mask(ex.newChat), mask(ex.search), mask(ex.tagEdit), mask(ex.grpEdit), mask(ex.rename), mask(ex.info),
      mask(ex.overview), mask(ex.picker),
      { open: () => acctDrawerOpen.value, close: closeAcctDrawer },
      { open: () => sessions.sideOpen.value && sessions.sideView.value === 'set', close: () => (sessions.sideView.value = 'me') },
      { open: () => sessions.sideOpen.value && sessions.sideView.value !== 'main', close: () => (sessions.sideView.value = 'main') },
      { open: () => sessions.sideOpen.value && !sessions.sideWide.value, close: () => (sessions.sideOpen.value = false) },
      // 吃什么页里从上往下：在地图上选位置、发帖框、加号弹出的两颗、店铺页（连同正在补的信息，叠在帖子上面）、帖子、地图上弹出的那一叠卡片，最后是整页
      { open: () => eat.ea.pick.open, close: eat.closePick },
      { open: () => eat.ea.cp.open, close: eat.closeCompose },
      { open: () => !!eat.ea.add, close: () => eat.closeAdd?.() },
      { open: () => !!eat.ea.place, close: eat.closePlace },
      { open: () => !!eat.ea.post, close: () => eat.closePost?.() },
      { open: () => !!eat.ea.deck.pid, close: eat.closeDeck },
      { open: () => eat.ea.open, close: eat.closeEat },
      { open: () => todos.td.open, close: todos.closeTodos },   // 待办页压在侧边栏抽屉底下、对话区上面
    ];
    // 分身、子会话回主会话只是返回键最底下的一层，不是盖在页面上的东西，不进 layers：下面 stay 按 layers 判断，放进去的话在分身里永远收不起界面
    const back = useBack([...layers, { open: () => !!sessions.family.parent, close: () => sessions.openFamily(sessions.family.parent) }]);
    // 触屏上点一下会话区收起全部界面（不分宽窄：折叠屏展开、平板也一样）：输入框（或只能看时那行说明）、底下那排小标签、标签页栏、顶上那几颗圆按钮、回到顶部 / 底部，
    // 连同正文上下两头的渐隐，一起原地淡出（html.ui-hide，样式在 style.css 最后），正文铺满整屏；再点一下全部淡回来，回到顶部 / 底部浮出来停 2.5 秒（peekJump）。
    // 点到能点的东西（链接、按钮、图片，能点开的气泡、工具卡片这些样式上是手形指针）只做它自己的事，不切换；拖动、按住惯性滚动让它停下也不算点一下。
    // 新会话页、开着菜单弹窗侧边栏这些层、输入框报错时不收，收着的淡回来；输入法开着时点一下不切换；换标签页、窄屏宽屏互换也回来
    // 有鼠标的（窄窗口也算）没有点一下，由右上角的沉浸阅读开关（index.html 的 .immerse-btn）切换；宽屏的触屏开关和点一下都有，收起的是同一批东西；常驻的侧边栏不算这些层，开着就留着
    {
      // 算不算点一下不量时长，看这一下里正文长按菜单弹没弹过（util.js 的 menuPop，和菜单共用 LONG_MS）：
      // 以前按住不到 400ms 就算点一下，菜单 200ms 就弹，按 200～400ms 两件事一起发生。
      // 没弹菜单、按满 LONG_MS 又选上了字的（浏览器自己的长按选字）也不算点一下；SLOP：手指挪过这么多就是拖，不算点
      const root = document.documentElement, SLOP = 8, immersive = ref(false);
      // coast：手指滚动（连同松手后的惯性）最后动的时刻，按住正在惯性滚的页面让它停下不算点一下
      let g = null, coast = -1e9;
      // 收起、淡回来时正文上下让出的位置跟着变（style.css 的 html.ui-hide，一步到位）：滚在底上的贴着底、滚在顶上的贴着顶，
      // 正文跟着铺过去、退回来；滚在中间的按屏幕上第一行扶住，原地不动（贴底时滚不了那么远的，差的那点也照样平移过去）。
      // 只排版一次：换好位置、定好滚动位置，再把正文用 transform 放回原来的地方、FILL_MS 里平移到新位置，过程中只挪画面
      // （先前是让上下留白本身过渡、每帧扶滚动位置，每帧都要把整段正文重新排版，长会话卡）
      const FILL_MS = 260, still = matchMedia('(prefers-reduced-motion: reduce)');
      let fillEnd = null;
      const fill = v => {
        fillEnd?.();   // 上一次还在平移：直接收尾，从现在的位置算
        const log = scroller.value, body = log?.querySelector(':scope > .log-body');
        const rows = body ? body.querySelectorAll(':scope > .row') : [];
        if (!rows.length) return void root.classList.toggle('ui-hide', v);
        const top = log.scrollTop < 2, bottom = log.scrollHeight - log.clientHeight - log.scrollTop < 2;
        const pin = bottom ? rows[rows.length - 1] : top ? rows[0] : [...rows].find(r => r.getBoundingClientRect().bottom > 0);
        const y0 = pin.getBoundingClientRect().top;
        log.style.overflowAnchor = 'none';   // 滚动位置由这里定，浏览器自己的滚动锚定不掺和
        root.classList.toggle('ui-hide', v);
        if (bottom) log.scrollTop = log.scrollHeight;
        else if (top) log.scrollTop = 0;
        else log.scrollTop += pin.getBoundingClientRect().top - y0;
        log.style.overflowAnchor = '';
        const dy = y0 - pin.getBoundingClientRect().top;
        if (Math.abs(dy) < 1 || still.matches) return;
        body.style.transition = 'none';
        body.style.transform = `translateY(${dy}px)`;
        body.getBoundingClientRect();   // 先把起点定下来，下面的过渡才从这里开始
        body.style.transition = `transform ${FILL_MS}ms ease`;
        body.style.transform = '';
        const done = e => {
          if (e && (e.target !== body || e.propertyName !== 'transform')) return;   // 正文里别的东西的过渡结束会冒泡上来
          clearTimeout(timer);
          body.removeEventListener('transitionend', done);
          body.style.transition = body.style.transform = '';
          fillEnd = null;
        };
        const timer = setTimeout(done, FILL_MS + 100);
        body.addEventListener('transitionend', done);
        fillEnd = done;
      };
      const hide = v => {
        if (root.classList.contains('ui-hide') === v) return;
        fill(v);
        immersive.value = v;
        if (!v) minimap.peekJump();
      };
      const typing = () => root.classList.contains('kb-lift') || root.classList.contains('kb-freeze');
      const stay = () => authGate.value !== 'app' || !current.value || !!current.value.fresh || !!current.value.failed
        || !!current.value.chatError || layers.some(l => l !== imgLayer && l.open());
      // 看大图不算这些层：收着界面看正文时点开一张图，以前一开就把输入框、顶上按钮、上下渐隐淡回来，
      // 藏在磨砂底后面，关掉、图落回原位时它们一下全冒出来。看大图自己盖满全屏，收着的照样收着
      const tappable = el => !!el.closest?.('a, button, input, textarea, select, label, summary, video, audio, img, [role="button"], [contenteditable], .composer, .tools-slot')
        || getComputedStyle(el).cursor === 'pointer';
      if (touch) {
        const opt = { capture: true, passive: true };
        addEventListener('touchstart', e => {
          g = null;
          const log = scroller.value;
          if (e.touches.length !== 1 || !log?.contains(e.target) || stay() || typing()) return;
          g = { x: e.touches[0].clientX, y: e.touches[0].clientY, moved: false, t0: e.timeStamp, stop: e.timeStamp - coast < 100, target: e.target };
        }, opt);
        addEventListener('touchmove', e => {
          if (!g || g.moved) return;
          const t = e.touches[0];
          if (Math.abs(t.clientX - g.x) >= SLOP || Math.abs(t.clientY - g.y) >= SLOP) g.moved = true;
        }, opt);
        const lift = e => {
          if (!g || e.touches.length) return;
          const { moved, t0, stop, target } = g;
          g = null;
          if (moved) { coast = e.timeStamp; return; }
          if (e.type !== 'touchend' || stop || tappable(target) || menuPop.at >= t0) return;
          if (e.timeStamp - t0 >= LONG_MS && getSelection()?.toString().trim()) return;
          hide(!root.classList.contains('ui-hide'));
        };
        addEventListener('touchend', lift, opt);
        addEventListener('touchcancel', lift, opt);
        // 手指滚动和松手后接着的惯性记进 coast（跟着新消息往下走这类程序滚的不算）
        addEventListener('scroll', e => {
          if (e.target !== scroller.value) return;
          if (g?.moved || e.timeStamp - coast < 150) coast = e.timeStamp;
        }, opt);
      }
      watch(stay, v => { if (v) hide(false); });
      watch(active, () => hide(false));
      watch(narrow, () => hide(false));
      exposed.immersive = immersive;
      exposed.canImmerse = computed(() => (!narrow.value || !touch) && !stay());
      // 收起时开关挪到「⋯」的位置（style.css 的 --immerse-shift），停 3 秒淡掉，鼠标扫过那里再出现；淡掉后还接点按。
      // 触屏没有扫过这回事，淡掉了就找不着，一直留着
      const immerseIdle = ref(false);
      let idleTimer = 0;
      const immerseWake = () => { clearTimeout(idleTimer); immerseIdle.value = false; };
      const immerseRest = () => { immerseWake(); if (immersive.value && !touch) idleTimer = setTimeout(() => (immerseIdle.value = true), 3000); };
      watch(immersive, immerseRest);
      Object.assign(exposed, { immerseIdle, immerseWake, immerseRest, immerseAt: r => ({ right: `${r}px`, '--immerse-shift': `${r - 12}px` }) });
      exposed.toggleImmersive = () => hide(!immersive.value);
    }
    // 全屏时按返回键，浏览器先拿去退出全屏，网页收不到这次返回（没有 popstate），也拦不住（实测）。
    // 所以把开着全屏开关时的退出当成一次返回：开着弹窗、侧边栏这些就收起最上面那层，下一次点页面回到全屏
    // （浏览器只认用户亲手点的那一下，没法当场回去，中间会露一下状态栏）；什么都没开（会话区）就只是退出全屏，点一下页面照样回去。
    // 关开关时 setFull 先把 full 置成关，不会走到这里；切到别的应用时浏览器也可能退出全屏，页面在后台时的退出不算返回
    if (canFull) document.addEventListener('fullscreenchange', () => {
      if (document.fullscreenElement || !full.value || document.hidden) return;
      back.closeTop();
    });
    return exposed;
  },
}).use({ install: app => (app.config.globalProperties.$who = who) })   // 所有模板里都能直接写 $who.me
  .directive('longpress', longPress)   // 账号行上右键、手机上长按：打开预定面板
  .directive('pin-swipe', pinSwipe)   // 侧边栏会话行往右划：置顶、取消置顶
  .directive('group-drag', groupDrag)   // 电脑上把侧边栏的会话拖进分组、拖回「最近」（side-drag.js）
  .directive('tag-fit', tagFit)   // 侧边栏会话行的标签放不下时缩成同色小点（tag-fit.js）
  .directive('md', vMd)   // 根模板里边生成边推的草稿气泡（index.html 的 .row.drafting）照正式气泡渲染 Markdown；组件里各自登记的照旧
  .directive('grow', vGrow)   // 同一行草稿多了字：高度从原来的弹到新的（flow.js），不一下跳
  .directive('price-tags', vPriceTags)   // 账号卡片左边外面的价签：孔、线和价签逐帧对到各行（acct-ptags.js）
  .mount('#app');
window.__boot?.mounted();   // 界面搭好了：启动画面改写「正在确认登录身份」（index.html 的加载器）
// 小标签、标签页里的字按字形中心居中（不认识 text-box 的浏览器才用得上）：等字体加载完再量，不然量的是后备字体
document.fonts.ready.then(() => fitGlyphs());
