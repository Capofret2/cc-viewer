// 对话与会话设置：输入框、发送、打断，以及模型、权限模式、上下文用量、信息面板
const { ref, reactive, computed, nextTick, watch, toRaw } = Vue;
import { api, me, touch, say, fail, fileSize, clock, modelName, composerBox } from './util.js';
import { rememberInput, historyKey } from './input-history.js';
import { screenSent } from './screen-clock.js';
import { useFilePicker } from './file-picker.js';
import { diagnosticSend, diagnosticResult, diagnosticQuiet } from './diagnostics.js';
import { withTab, takeRejected } from './tabs.js';
import { applyReply, pendingAfterRecords } from './state-sync.js';
import { loadQun } from './qun.js';
import { yuan } from './points.js';
import { lowBy } from './glyph.js';
import { phaseLine, agyPhaseLine, phaseStep, STEPS, SRC_CLASS, SRC_TIPS } from './phase.js';

// 权限模式：只影响网页发起的对话，终端里的会话不受影响
export const MODE_TIPS = {
  default: '逐项确认需要授权的原生工具操作',
  denyAll: '只能对话，所有工具调用一律拒绝',
  dontAsk: '拒绝所有未预先允许的操作',
  acceptEdits: '自动允许修改文件，命令按设置执行',
  auto: '由 Claude Code 自动判断是否放行',
  plan: '仅制定计划，不修改文件、不执行命令',
  bypassPermissions: '全部放行，不做任何检查',
};
// 反重力号走非交互模式（agy -p）时几种权限模式的实际行为和 Claude 不同，按 agy 实际行为提示。
// 服务器给的模式表里没有 default 才是非交互模式；有 default 的是原来的 ACP 驱动，照上面那张表
const PRINT_MODE_TIPS = {
  dontAsk: '全部放行，命令不进沙箱，看得到正常的文件系统',
  auto: '该账号没有 auto，按 Don\'t Ask 执行：全部放行，命令不进沙箱',
  acceptEdits: '自动允许修改文件，命令一律拒绝',
  plan: '只能读文件；写文件、跑命令都被拒，被拒时这一轮直接结束、没有回复',
};

// createFrom：新会话标签页说出第一句话时，用它把会话建出来（在 sessions.js 里）
// pushQuiet：推送连接多久没收到东西了（毫秒），用来看出网页和服务器之间是不是断了（在 tabs.js 里）
// pushEvery：服务器说的心跳间隔（秒），旧后端不说是 0
// gptTab(tab)：这个标签页用的是不是 GPT 号（经本机翻译层用 ChatGPT 订阅的 Claude Code，见 instance.py）；
// familyTab(tab)：这个标签页的号是哪一家的（claude / gpt / deepseek，服务器 instance.account_family），没给就按 gptTab 分两家
// slashExtra：查看器自己的斜杠指令（如 /吃什么，eat.js），列在指令卡片最后面；slashNote：发话前把这种指令换成给 AI 的说明
// nativeModes(tab)：服务器给这个号的权限模式表（账号行的 modes），新会话页切到反重力号时照它列，旧后端不给就是 null
export function useChat({ modelAura, auraModel, current, stickToBottom, readonly, createFrom, pushQuiet, pushEvery = () => 0, gptTab, familyTab, relayTab, nativeModes = () => null, nativeFeatures = () => null,
                          accountFamily = () => null, accountDefaultModel = () => '', openPath = null, closeTab = null, closeModelMenu = null, personaName, apiModels = () => null,
                          slashExtra = () => [], slashNote = t => t, attachmentOpen = () => true }) {
  const familyOf = tab => familyTab?.(tab) || (gptTab?.(tab) ? 'gpt' : 'claude');
  // 是不是反重力会话：同服务器 acp_viewer.is_tab，号是反重力号，或者记录在反重力的镜像目录里。不只看 engine：
  // 切到 Claude、GPT 号以后复制出来的 Claude 会话文件里还有反重力那几轮，旧后端的 brief 照旧带 engine: acp，
  // 只看它就会把已经在 Claude、GPT 号上的会话误当成反重力会话，导致切回去时不弹确认直接报 409
  const nativeTab = tab => familyOf(tab) === 'antigravity' || (tab?.engine === 'acp' && /\/antigravity\/viewer_projects\//.test(tab?.path || ''));
  // 反重力会话接了哪几样（服务器给的 nativeFeatures：effort、persona、todos、devices）：新会话页看号那一行，建好的会话看会话自己的；
  // 旧后端不给就当都没接、照旧藏起来。不是反重力会话一律算接了
  const nativeHas = (tab, f) => !nativeTab(tab) || ((tab?.fresh ? nativeFeatures(tab) : tab?.nativeFeatures) || []).includes(f);
  // 输入框下面那行：只提示当前反重力驱动尚不支持的功能，已全部支持时不显示
  const nativeMissing = tab => [(tab.modes || []).includes('default') && '图片', !nativeHas(tab, 'persona') && '人设卡',
    !nativeHas(tab, 'fork') && '分身', !nativeHas(tab, 'schedule') && '定时任务'].filter(Boolean);
  const nativeWhy = tab => {
    const miss = nativeMissing(tab);
    return (miss.length ? `Antigravity 的${miss.join('、')}暂未接入。` : '')
      + (nativeHas(tab, 'accountSwitch') ? '' : '两个 Antigravity 号之间不能互相切换（切到 Claude、GPT 号可以）。');
  };
  // 权限模式下拉里每一项下面那句说明
  const modeTip = (tab, m) => (nativeTab(tab) && !(tab.modes || []).includes('default') && PRINT_MODE_TIPS[m]) || MODE_TIPS[m];
  // 权限模式下拉列哪几项。反重力非交互模式不提供 plan（工具被拒后该轮会直接以空回复结束）：新后端的模式表里已经没有，
  // 这里替还没重启的后端先藏起来；正在用 plan 的会话照旧露着这一项，好看清现在是什么、换走
  const shownModes = tab => (nativeTab(tab) && !(tab.modes || []).includes('default')
    ? tab.modes.filter(m => m !== 'plan' || m === tab.webMode) : tab.modes || []);
  // 中转站号（转 Claude 模型的平台）能选的模型 [{value, label}]，不是中转站是 null（app.js 的 relayOf）
  const relayOf = tab => relayTab?.(tab) || null;
  // 草稿跟着标签走（tab.draft），回复不从这里拿，会照常写进会话记录、推送过来
  const composerInput = ref(null);
  // 字比行框中线高多少像素（style.css 的 --cjk-nudge，输入框上边多垫、下边少垫这么多）：用 glyph.js 的探针按输入框的字号、行高
  // 排一行量（手机、电脑各用各的字体，偏多少不一样；汉字中心和大写字母中心只差约 0.02 个字高），同一种字号、行高只量一次
  const nudges = new Map();
  function cjkNudge(cs) {
    const key = `${cs.fontSize}/${cs.lineHeight}`;
    if (!nudges.has(key)) {
      const off = -lowBy(parseFloat(cs.fontSize), parseFloat(cs.lineHeight));
      nudges.set(key, Number.isFinite(off) ? Math.max(-4, Math.min(4, off)) : 0);   // 量不出来就不挪
    }
    return nudges.get(key);
  }
  // 输入框的实际高度交给样式（--composer-h）。不写在根元素上：没注册的自定义属性是继承的，根上一改整页每个元素都要重算样式，
  // 长会话一次几百毫秒，打字折行、粘贴、发出去缩回都会来。
  // style.css 里把它注册成不继承的（@property），只写到用它的那几层：输入框（指令卡片 inherit）、对话区的 .log-body、
  // .logwrap（回到顶部/底部那颗 inherit）；改了只重算这几个元素。屏幕下方的提示条由 menu.js 照 composerBox 写在自己身上
  // （写在 body 上让它继承不行：body 上一写，长会话整页重算约 200ms）。
  // 新挂上来的 .log-body、.logwrap 跟着输入框一起挂上，ResizeObserver 一开始就量一次，会写到它们
  function setComposerH(h) {
    const v = `${h}px`;
    for (const el of document.querySelectorAll('.logwrap, .log-body, form.composer')) el.style.setProperty('--composer-h', v);
    composerBox.h = h;
  }
  // 每打一个字都走这里（先读后写）：以前读写交替，一键强制样式 5 次、强制排版 5 次，
  // 还每键往输入框和小标签那一排写一个随字数变的 --composer-w（继承的变量，一变底下全部元素重算样式）。现在：
  // 样式值一次读齐；样式变量值没变就不写（setVar）；--composer-w 先按样式的公式夹好再写，手机上每键都是同一个值；
  // 影子的字体样式没变不重设；输入框外框的高度（--composer-h）不在这里量，交给 composerWatcher（ResizeObserver，同一帧画之前就到）
  const setVar = (el, k, v) => { if (!el || el.style.getPropertyValue(k) === v) return false; el.style.setProperty(k, v); return true; };
  const LINER_KEYS = ['fontFamily', 'fontSize', 'fontWeight', 'fontStyle', 'letterSpacing', 'tabSize'];
  const SHADOW_KEYS = ['fontFamily', 'fontSize', 'fontWeight', 'fontStyle', 'lineHeight', 'letterSpacing', 'wordBreak',
                       'tabSize', 'paddingTop', 'paddingRight', 'paddingBottom', 'paddingLeft', 'minHeight'];
  // 快路（打字时几乎都走这条）：先只写看不见的影子、把高度放开（auto），一次排版把要量的全量完，再一起写——每键只逼一次排版。
  // 影子按上一键量到的文字框宽度（lastCW）排：打字时它不变。量完对一下，对不上、宽度这一键变了（电脑上越打越宽）、
  // 高度顶到 200 要出滚动条（滚动条会占宽度）时走慢路，照原来的先后：定宽、量高、写高、再量让不让位
  const lastCW = new WeakMap();
  const MAX_H = 200;
  function autoGrow() {
    const el = composerInput.value;
    if (!el) return;
    const box = el.closest('.composer');
    const cs = getComputedStyle(el);
    setVar(box, '--cjk-nudge', `${cjkNudge(cs).toFixed(2)}px`);
    // 改了 --cjk-nudge（内边距跟着变）以后再读，读到的是新的；平时它不变，这里只是把值抄下来，后面写高度不会让它们变
    const btns = box?.querySelector('.composer-btns'), host = box?.parentElement;
    const pre = box && { bs: getComputedStyle(box), vals: SHADOW_KEYS.map(k => cs[k]), liner: LINER_KEYS.map(k => cs[k]) };
    // 缓存失效的提示（cache-ph）写在透明的 placeholder 里，比平时的提示长，窄屏上会折行；浏览器量 scrollHeight 时把折行的提示也算进去，
    // 删空时输入框平白高成两行。显示它的那行字本来就只有一行（.cache-hint），所以空着时按一行（rows=1）的高度算
    const empty = !el.value && el.classList.contains('cache-ph');
    if (!btns || !host) {   // 没有外框、按钮（不该出现）：只管高度
      el.style.height = 'auto';
      el.style.height = Math.min(empty ? el.clientHeight : el.scrollHeight, MAX_H) + 'px';
      return;
    }
    const shift = box.classList.contains('drop') ? parseFloat(pre.bs.getPropertyValue('--drop-shift')) || 0 : 0;
    // 写：两个看不见的影子，和放开高度
    putLiner(pre.liner, el.value);
    const guess = lastCW.get(el);
    if (guess) putShadow(pre.vals, guess - shift, el);
    el.style.height = 'auto';
    // 读（一次排版）
    const slot = host.querySelector(':scope > .tools-slot');
    const w = composerW(box, host, slot, pre.bs, shift, el.value ? liner.getBoundingClientRect().width : 0, btns.offsetWidth);
    const cw = el.clientWidth, h0 = empty ? el.clientHeight : el.scrollHeight;
    const m = guess === cw && cw > 0 && h0 < MAX_H && measure(el, btns, false);
    // 写
    const wide = setVar(box, '--composer-w', w) | setVar(slot, '--composer-w', w);   // 先定宽再量高：宽度变了，折不折行跟着变
    if (m && !wide) {
      el.style.height = h0 + 'px';
      dropApply(box, shift, pre.vals, m);
      return;
    }
    el.style.height = Math.min(empty ? el.clientHeight : el.scrollHeight, MAX_H) + 'px';   // 慢路：宽度变了要重新量
    fitButtons(pre);
  }
  // 输入框先窄（样式里的 --composer-min），打字时先往两边变宽，宽到正文那一栏才折行变高（电脑上一开始就很长不好看）。
  // 拿一个不折行的影子量最长那一行多宽，加上左边（「＋」那一截）、按钮那一块和两头的边，写进输入框和同一页小标签那一排（.tools-slot）的 --composer-w，
  // 不写在外层（main.log）上：它是整段正文的祖先，继承的变量在它上面一改，长会话每打一个字都要重算整段正文的样式，
  // 样式按 min(100%, max(起始宽度, 它)) 定宽；手机上那一栏本来就比起始宽度窄，照旧撑满。底下小标签那一排跟着一样宽
  // 写进去的值先夹到 [起始宽度, 两处容器里较宽的内容宽度] 之间：样式是 min(100%, max(起始宽度, 它))，两处的 100% 都不超过上界，
  // 所以算出来的宽度和不夹时一样；手机上那一栏比起始宽度窄，夹完每键都是这一栏的宽度，值不变就不写
  let liner = null, linerFont = '';
  const contentW = (el, st = getComputedStyle(el)) => el.clientWidth - parseFloat(st.paddingLeft) - parseFloat(st.paddingRight);
  function putLiner(font, text) {
    if (!liner) {
      liner = document.createElement('span');
      liner.setAttribute('aria-hidden', 'true');
      Object.assign(liner.style, { position: 'fixed', left: '-9999px', top: '0', visibility: 'hidden', whiteSpace: 'pre' });
      document.body.append(liner);
    }
    const key = font.join('|');
    if (key !== linerFont) { linerFont = key; LINER_KEYS.forEach((k, i) => (liner.style[k] = font[i])); }
    liner.textContent = text;   // 多行时影子宽度就是最长那一行
  }
  // text：影子量到的最长那一行多宽；btnsW：按钮那一块多宽。只读不写，返回要写的 --composer-w
  function composerW(box, host, slot, bs, shift, text, btnsW) {
    // 左边一律按没让到底下时算（让了以后左边少了「＋」那一截，按它算会来回跳）；右边是按钮离边 --pad、按钮、按钮前留的 8px（同 fitButtons）
    const need = parseFloat(bs.borderLeftWidth) + parseFloat(bs.paddingLeft) + shift + text + 8
      + btnsW + (parseFloat(bs.getPropertyValue('--pad')) || 0) + parseFloat(bs.borderRightWidth) + 4;
    const cap = Math.max(contentW(host), slot ? contentW(slot) : 0);
    const min = parseFloat(bs.getPropertyValue('--composer-min')) || 0;
    return Math.ceil(Math.min(cap, Math.max(min, need))) + 'px';
  }
  // 按钮和文字互相让：文字占满整宽，按钮浮在右下角。拿一个看不见的影子照着输入框排一遍字（没字就排占位提示），
  // 有哪一行伸进了按钮那一块（左边再留 8px），就给输入框加 drop，按钮落到文字下面另起一排；
  // 输入框到了最高、里面能滚时，哪一行都可能滚到按钮底下，也算碰到
  // pre：autoGrow 先读好的样式值（写高度之前读的，省一次强制样式）；ResizeObserver 单独调时自己读
  let shadow = null, shadowStyle = '';
  // 末尾补一个零宽字符：结尾是换行时，影子里也要有那一行空行。
  // 缓存失效的提示（cache-ph，见 index.html）不量：它比平时的提示长，量了按钮就让到底下、输入框平白高出一行，
  // 叠上去显示它的那行字从文字区的左边起、到按钮左边 8px 为止（--hint-left、--hint-w），放不下截成省略号
  function putShadow(vals, width, el) {
    if (!shadow) {
      shadow = document.createElement('div');
      shadow.setAttribute('aria-hidden', 'true');
      Object.assign(shadow.style, { position: 'fixed', left: '-9999px', top: '0', visibility: 'hidden',
                                    whiteSpace: 'pre-wrap', overflowWrap: 'break-word', boxSizing: 'border-box' });
      document.body.append(shadow);
    }
    const key = vals.join('|');
    if (key !== shadowStyle) { shadowStyle = key; SHADOW_KEYS.forEach((k, i) => (shadow.style[k] = vals[i])); }
    shadow.style.width = width + 'px';
    const ph = el.classList.contains('cache-ph') ? '' : el.placeholder;
    shadow.textContent = (el.value || ph) + '\u200b';
  }
  // 只读：文字框、按钮、影子的位置。scrolls：输入框里能不能滚（快路高度没顶到上限，不会滚）
  function measure(el, btns, scrolls) {
    const range = document.createRange();
    range.selectNodeContents(shadow);
    return { eLeft: el.offsetLeft, eL: el.getBoundingClientRect().left, bL: btns.getBoundingClientRect().left, btnsH: btns.offsetHeight,
             s: shadow.getBoundingClientRect(), rects: [...range.getClientRects()], scrolls };
  }
  // 只写：提示的位置、让不让位
  function dropApply(box, shift, vals, m) {
    setVar(box, '--hint-left', `${m.eLeft}px`);
    setVar(box, '--hint-w', `${Math.max(0, m.bL - m.eL - 8)}px`);
    // 按钮比文字区更靠右（文字两边留得一样宽，按钮贴得更近），横向按按钮实际的位置算
    const left = m.bL - m.eL - shift - 8;
    const top = m.s.height - m.btnsH;
    // 药丸：字一超过一行就让（「＋」、按钮都落到底下那一行，文字左右一样宽，谷歌的输入框也是这样；
    // 不然多行时左边让着「＋」、右边没让，左右边距对不齐）
    const multi = m.s.height > parseFloat(vals[SHADOW_KEYS.indexOf('minHeight')]) + 1;
    const hit = multi || m.scrolls || m.rects.some(r => r.width > 0.5 && r.right - m.s.left > left && r.bottom - m.s.top > top);
    box.classList.toggle('drop', hit);
  }
  // pre：autoGrow 先读好的样式值；ResizeObserver 单独调时自己读
  function fitButtons(pre) {
    const el = composerInput.value;
    const box = el?.closest('.composer');
    const btns = box?.querySelector('.composer-btns');
    if (!btns || !el.clientWidth) return;
    const vals = pre?.vals || (cs => SHADOW_KEYS.map(k => cs[k]))(getComputedStyle(el));
    const bs = pre?.bs || getComputedStyle(box);
    // 让到底下以后文字往左多出「＋」那一截（--drop-shift）：一律按没让时的宽度量，
    // 不然变宽以后字又排得下、取消让位，变窄了又碰到按钮，来回跳
    const shift = box.classList.contains('drop') ? parseFloat(bs.getPropertyValue('--drop-shift')) || 0 : 0;
    const cw = el.clientWidth;
    putShadow(vals, cw - shift, el);
    // 空着挂缓存失效提示时不看能不能滚：浏览器把折行的透明提示算进 scrollHeight，窄屏上就判成碰到、让到底下，
    // 让了文字区宽出 --drop-shift 提示又排得下、取消让位，变窄又折行，每一帧来回切，输入框上下跳个不停（手机上碰到过）
    const scrolls = !(!el.value && el.classList.contains('cache-ph')) && el.scrollHeight > el.clientHeight + 1;
    const m = measure(el, btns, scrolls);
    lastCW.set(el, cw);
    dropApply(box, shift, vals, m);
  }
  // 输入框的高度一变（包括刚画出来的那一下）就告诉样式，「折叠」「回到底部」按钮据此往上让。
  // 只在打字、切标签页时量不够：页面刚打开时输入框还没画出来，量到的是 0，按钮会压住发送和打断键
  const composerWatcher = new ResizeObserver(([e]) => setComposerH(e.target.offsetHeight));
  // 按钮多了少了（开始干活多出打断键）、输入框变宽变窄，都要重新看一遍让不让
  const btnsWatcher = new ResizeObserver(() => fitButtons());
  watch(composerInput, el => {
    composerWatcher.disconnect();
    btnsWatcher.disconnect();
    const box = el?.closest('.composer');
    // 按整个边框盒子盯：让到底下（drop）变的是下内边距，内容区不变，只盯内容区就察觉不到，
    // 「回到底部」这些按钮停在旧高度、压到输入框上
    if (box) composerWatcher.observe(box, { box: 'border-box' });
    const btns = box?.querySelector('.composer-btns');
    if (btns) { btnsWatcher.observe(btns); btnsWatcher.observe(el); }
  });
  function onEnter(e) {
    if (touch) return;                                // 手机上回车就是换行，发送点按钮
    if (e.isComposing || e.keyCode === 229) return;   // 输入法还在选字，这个回车不算发送
    e.preventDefault();
    sendChat();
  }
  // 上下键翻发过的话（input-history.js）：翻出来的那句放进输入框，光标放到末尾，输入框按新内容长高缩矮
  function onHistKey(e) {
    const el = e.target;
    historyKey(e, current.value, el, () => nextTick(() => { el.setSelectionRange(el.value.length, el.value.length); autoGrow(); }));
  }
  // 粘贴、拖进来或者点按钮选的图片，跟着这一条一起发给 Claude
  const MAX_IMAGE = 4_000_000;   // 单张上限，太大 CLI 那边也吃不下
  const MAX_SIDE = 2000;         // 超过上限的图缩到这个长边再压成 JPEG，Claude 看图本来也用不到更大
  // 手机拍的原图动不动就超过上限，与其拒掉不如在浏览器里缩一下。按照片里记的方向摆正，免得竖拍的变横
  async function shrink(f) {
    const bmp = await createImageBitmap(f, { imageOrientation: 'from-image' });
    const k = Math.min(1, MAX_SIDE / Math.max(bmp.width, bmp.height));
    const c = document.createElement('canvas');
    c.width = Math.round(bmp.width * k);
    c.height = Math.round(bmp.height * k);
    c.getContext('2d').drawImage(bmp, 0, 0, c.width, c.height);
    bmp.close();
    const blob = await new Promise(res => c.toBlob(res, 'image/jpeg', 0.85));
    if (!blob) throw new Error('浏览器无法将图片压缩为 JPEG');
    return blob;
  }
  // Claude 只收这几种图（官方 vision 文档）。别的（手机相机直出的 HEIC / HEIF 这类，浏览器多半画不出来，在这里缩不了也转不了）
  // 交给服务器转成 JPEG（/api/img/jpeg，长边 2000、不带 EXIF），拿回来当普通图片附上。以前直接原样附上，发出去报格式不兼容
  const CLAUDE_TYPES = ['image/jpeg', 'image/png', 'image/gif', 'image/webp'];
  const looksImage = f => f.type?.startsWith('image/') || /\.(heic|heif)$/i.test(f.name || '');
  async function toJpeg(f) {
    let res;
    try { res = await fetch(`/api/img/jpeg?name=${encodeURIComponent(f.name || '')}`, { method: 'POST', body: f }); }
    catch { throw new Error('无法连接服务器'); }
    if (!res.ok) {
      let d = null;
      try { d = await res.json(); } catch { /* 下面按状态码说 */ }
      throw new Error(d?.detail || (res.status === 413 ? '图片过大，超出服务器限制（413）' : `服务器返回异常（${res.status} ${res.statusText}）`));
    }
    return res.blob();
  }
  function attachmentTarget(original, owner) {
    let tab = original;
    for (let i = 0; tab?.fifoPromoted && i < 8; i++) tab = tab.fifoPromoted;
    if (!tab || owner !== me.name || !attachmentOpen(tab)) {
      say('原聊天已关闭或登录身份已变化，附件没有放入其他聊天，请重新选择', { err: true });
      return null;
    }
    return tab;
  }
  const picker = useFilePicker(attachmentTarget);
  function pickImages(tab, event, camera = false) {
    picker.open(tab, event.currentTarget.closest('.composer')?.querySelector(camera ? '.pick-cam' : '.pick-img'), camera ? 'camera' : 'image', event);
  }
  const onPickCancel = event => picker.cancel(event);
  async function addImages(files, target = current.value, owner = me.name) {
    if (!attachmentTarget(target, owner)) return;
    for (const f of files) {
      const tab = attachmentTarget(target, owner);
      if (!tab) return;
      if (!looksImage(f)) continue;
      const name = f.name || '截图';
      let img = f;
      if (!CLAUDE_TYPES.includes(f.type)) {
        say(`正在把「${name}」转成 JPEG…`, { ms: 0 });
        try { img = await toJpeg(f); say(''); }
        catch (e) { say(''); tab.chatError = `「${name}」（${f.type || '未知格式'}）转成 JPEG 失败：${e.message}`; continue; }
      } else if (f.size > MAX_IMAGE) {
        try { img = await shrink(f); }
        catch (e) { tab.chatError = `「${name}」超过 4 MB，压缩失败：${e.message || e}`; continue; }
        if (img.size > MAX_IMAGE) { tab.chatError = `「${name}」压缩至长边 ${MAX_SIDE} 像素后仍超过 4 MB`; continue; }
      }
      const url = await new Promise(res => {
        const r = new FileReader();
        r.onload = () => res(r.result);
        r.onerror = () => res('');
        r.readAsDataURL(img);
      });
      const m = /^data:([^;]+);base64,(.*)$/.exec(url || '');
      const destination = attachmentTarget(target, owner);
      if (!destination) return;
      if (m) destination.attach.push({ media_type: m[1], data: m[2], url, name });
      else tab.chatError = `无法读取「${name}」`;
    }
    nextTick(autoGrow);
  }
  // 手机上没法拖、剪贴板里的图也粘不进来，只能点按钮选；「＋」里的「拍照」是同一条路，只是选文件框带 capture、直接开相机。
  // 选完把输入框清空，不然同一张图再选一次不会触发 change
  function onPickFiles(e) {
    const choice = picker.take(e);
    if (choice) addImages(choice.files, choice.tab, choice.owner);
  }

  // 回形针：什么文件都行，选好就开始传到服务器上这个会话的上传目录（server.upload），发话时由服务器在话后面写明放在哪。
  // 图片走上面那条（直接给 Claude 看）；要把图片原样存到服务器上，就用回形针选
  const MAX_UPLOAD = 500 * 1024 * 1024;   // 和 server.MAX_UPLOAD 一致
  function uploadFiles(files, target = current.value, owner = me.name) {
    const tab = attachmentTarget(target, owner);
    if (!tab || !files.length) return;
    if (tab.fresh) return say('新会话需先发送一条消息，才能上传文件', { err: true });
    for (const f of files) {
      const item = reactive({ name: f.name || '文件', size: f.size, loaded: 0, path: '', error: '', xhr: null });
      tab.files.push(item);
      if (f.size > MAX_UPLOAD) { item.error = '这个文件 ' + Math.ceil(f.size / 1048576) + ' MB，超过 500 MB 上限'; continue; }
      // 用 XMLHttpRequest 是为了拿到上传进度（fetch 给不了）
      const xhr = item.xhr = new XMLHttpRequest();
      xhr.open('POST', `/api/tabs/${tab.id}/upload?name=${encodeURIComponent(item.name)}`);
      xhr.upload.onprogress = e => { item.loaded = e.loaded; };
      xhr.onload = () => {
        let data = null;
        try { data = JSON.parse(xhr.responseText); } catch { /* 下面按状态码说 */ }
        if (xhr.status === 200 && data?.path) Object.assign(item, { path: data.path, size: data.size, loaded: data.size });
        else item.error = data?.detail || (xhr.status === 413 ? '文件过大，超出服务器限制（413）' : `服务器返回异常（${xhr.status} ${xhr.statusText}）`);
        item.xhr = null;
      };
      xhr.onerror = () => { item.error = '无法连接服务器'; item.xhr = null; };
      xhr.onabort = () => { item.error = '已取消'; item.xhr = null; };
      xhr.send(f);
    }
    nextTick(autoGrow);
  }
  // 卡片上的叉：还在传就取消，传好的只是这次不带上（服务器上的文件留着）
  function dropFile(tab, i) {
    tab.files[i].xhr?.abort();
    tab.files.splice(i, 1);
    nextTick(autoGrow);
  }
  // 新会话标签页还没有会话、没有上传目录，点了当场说清楚，不弹选文件。
  // 隐藏的选文件框按 class 在这个输入框里找（简洁模式从「＋」菜单点进来，按钮旁边不是它）
  function pickUpload(e, tab = current.value) {
    if (tab?.fresh) return say('新会话需先发送一条消息，才能上传文件', { err: true });
    picker.open(tab, e.currentTarget.closest('.composer')?.querySelector('.pick-any'), 'file', e);
  }
  function onPickAny(e) {
    const choice = picker.take(e);
    if (choice) uploadFiles(choice.files, choice.tab, choice.owner);
  }
  const isImage = f => f.type?.startsWith('image/');
  function onPaste(e) {
    const files = [...(e.clipboardData?.files || [])];
    if (files.length) {
      e.preventDefault();   // 别再把图片的文件名当文字粘进来
      addImages(files.filter(isImage));
      uploadFiles(files.filter(f => !isImage(f)));
    }
  }
  // 拖进来的：图片照旧直接给 Claude 看，别的文件传到服务器
  function onDropFiles(e) {
    const files = [...(e.dataTransfer?.files || [])];
    addImages(files.filter(isImage));
    uploadFiles(files.filter(f => !isImage(f)));
  }

  // 表单提交时会把事件当参数传进来，所以发送和插话分身各包一层，不直接拿参数当开关
  // 语音输入还开着（含等最后几个字）时不让发：发送键灰着，回车、插话分身也在这里一起拦住。
  // 语音模块在 app.js 里比这里晚建，由它用 setVoiceBusy 把判断交进来
  let voiceBusy = () => false;
  const setVoiceBusy = f => { voiceBusy = f; };
  const sendChat = () => send(false);
  // 输入框旁「分身接着干活，先回答这句」（Claude 在干活、输入框里有字时才有）：服务器停下这一轮、
  // 从停下的地方分身接着做，这句话交给本体先回答（server.handoff）
  const handoffChat = () => send(true);
  async function send(handoff) {
    const tab = current.value, text = tab && tab.draft.trim();
    // 从待办页开出的新会话（tab.todoNote，todos.js）输入框空着也能发：发的就是那段说明
    if (!tab || (!text && !tab.attach.length && !tab.files.length && !tab.staged?.length && !(tab.fresh && tab.todoNote))) return;
    if (voiceBusy(tab)) return say("正在语音输入，结束后再发送");
    // 先查再清空：上一句还没发出去时直接清掉输入框，这句就丢了
    if (tab.sending && (handoff || nativeTab(tab))) return say('上一项操作尚未完成，输入已保留');
    if (tab.files.some(f => f.xhr)) return say('文件仍在上传，请稍候');
    if (tab.files.some(f => f.error)) return say('有文件上传失败，请先移除', { err: true });
    // 群聊会话里 @ 了冷了的成员：提示一下要花多少，用户还要发就发
    if (tab.qun?.on && !handoff && /(^|\s)@\d/.test(text) && !(await qunColdOk(tab, text))) return;
    if (!tab.fresh && /^\/model(\s|$)/.test(text) && !(await awsModelOk(tab, '用 /model 换模型'))) return;   // 对话里换模型同样离开 aws 会话
    rememberInput(tab.id, text);   // 记进这个会话的输入框历史，上下键能翻出来（发不出去也留着，正好翻出来再发）
    const images = tab.attach.splice(0), files = tab.files.splice(0);
    const shrink = shrinkFrom();
    tab.draft = '';
    nextTick(() => { autoGrow(); shrink(); });
    await deliver(tab, slashNote(text), images, files, handoff);
  }
  // 发出去以后输入框缩回一行，带动画（大段话发出去后不能一下子缩回去）：清空前记下输入框和底下那排小标签（简洁模式）的宽高，
  // 清空、重新量好以后从旧的宽高动画到新的。字已经清空了，中间只是框在变：输入框是贴底的，文字和按钮都靠底，看着是上沿往下收、两边往里收。
  // 动画结束不留样式，宽高照旧由样式和 --composer-w 定
  function shrinkFrom() {
    const box = composerInput.value?.closest('.composer');
    if (!box || matchMedia('(prefers-reduced-motion: reduce)').matches) return () => {};
    const els = [box, box.parentElement?.querySelector(':scope > .tools-slot > .bar-tools')].filter(Boolean);
    const was = els.map(e => [e.offsetWidth, e.offsetHeight]);
    return () => els.forEach((e, k) => {
      const [w, h] = was[k], tall = k === 0;   // 小标签那排只变宽窄
      if (!e.isConnected || (Math.abs(w - e.offsetWidth) < 2 && (!tall || Math.abs(h - e.offsetHeight) < 2))) return;
      const at = (ww, hh) => ({ boxSizing: 'border-box', width: `${ww}px`, ...(tall ? { height: `${hh}px` } : {}) });
      e.animate([at(w, h), at(e.offsetWidth, e.offsetHeight)], { duration: 260, easing: 'cubic-bezier(0.2, 0.8, 0.2, 1)' });
    });
  }
  // 输入框旁的「+」：只存不发。存在服务器上，显示成空心气泡，点发送时和输入框里的话一起发出
  async function stageChat() {
    const tab = current.value, text = tab?.draft.trim();
    if (!tab || tab.fresh || !text || tab.staging) return;
    tab.staging = true;
    try {
      applyReply(tab, await withTab(tab, () => api(`/api/tabs/${tab.id}/staged`, { method: 'POST', body: { text } })));
      rememberInput(tab.id, text);
      if (tab.draft.trim() === text) tab.draft = '';   // 存的时候又接着写了，就别把新写的清掉
      nextTick(autoGrow);
    } catch (e) { fail('保存待发消息', e); }
    tab.staging = false;
  }
  async function unstage(tab, s) {
    try {
      applyReply(tab, await withTab(tab, () => api(`/api/tabs/${tab.id}/staged/${s.id}`, { method: 'DELETE' })));
    } catch (e) { fail('删除待发消息', e); }
  }
  // 上次没发出去的，原样再发一遍（草稿里可能已经写了别的，所以不往回塞）
  async function retrySend() {
    const tab = current.value;
    if (!tab?.failed) return;
    if (tab.sending && nativeTab(tab)) return say('原生客户端正在提交，输入已保留');
    const { text, images, files } = tab.failed;
    tab.failed = null;
    await deliver(tab, text, images, files);
  }
  // 没发出去的内容放回输入框，图片也一并放回；输入框里已有新内容时不要盖掉
  function restoreFailed(tab) {
    if (!tab?.failed) return;
    const { text, images, files } = tab.failed;
    tab.draft = (tab.draft.trim() ? `${tab.draft.replace(/\s*$/, '')}\n\n` : '') + text;
    tab.attach.push(...(images || []));
    tab.files.push(...(files || []));
    tab.failed = null;
    nextTick(autoGrow);
  }
  // handoff：插话分身（见 handoffChat）。这句话不排在这一轮后面，而是打断以后开新的一轮
  async function deliver(tab, text, images = [], files = [], handoff = false) {
    if (tab.sending && (handoff || nativeTab(tab))) return say('上一项操作尚未完成，输入已保留');
    const lane = tab.sendLane || (tab.sendLane = { tail: Promise.resolve(), n: 0, stop: 0 });
    const previous = lane.tail, turn = lane.stop, owner = me.name;
    let unlock; lane.tail = new Promise(r => { unlock = r; });
    lane.n++; tab.sending = true;
    try {
    // 从待办页开出的新会话：那段说明拼在前面，用户写了话才隔一道 ---。
    // 没建成时退回输入框的照旧只是用户写的那句（tab.failed.text），说明还挂在卡片上，重发时再拼
    const said = text;
    if (tab.fresh && lane.n === 1 && tab.todoNote) text = tab.todoNote.text + (said ? `\n---\n${said}` : '');
    screenSent(tab, text);   // 屏幕时间：输入框里打字的时间记到这句话
    const fifo = !!tab.sendFIFO && !tab.fresh && !handoff && !tab.qun?.on && !nativeTab(tab) && !tab.staged?.length;
    const firstBirth = tab.fresh && lane.n === 1;
    const sendId = diagnosticSend(tab, !!tab.running && !handoff, firstBirth ? 'birth2.' : fifo ? 'fifo1.' : '');
    if (firstBirth) tab.birthAttempt = tab.diagnosticAttempt;
    const diagnostic = tab.diagnosticAttempt;   // 回应晚于退出或换人时，仍归发话的人
    // 先把话挂出来、清空输入框，用户立刻看到反馈。待发的话排在前面，每一条各挂一个「发送中」气泡
    const withStaged = !tab.fresh && tab.staged?.length > 0;
    // 带着文件的，「发送中」气泡里先列出文件名（服务器写进记录的是完整路径，记录到了就换成那份）
    const shown = [text, ...files.map(f => `📎 ${f.name}`)].filter(Boolean).join('\n');
    const texts = [...(withStaged ? tab.staged.map(s => s.text.trim()) : []), shown].filter(Boolean);
    // 从会话末尾往后找自己这句（apply 里的 pending）。往上翻远了、手上这批没到末尾（tabs.js 的 cut）时末尾是 total，
    // 用手上这批的结尾的话，回到底部换成末尾那段以后会从更早的地方找，前面有一样的话（比如「现在呢」）就把气泡提前撤了
    const at = tab.cut ? tab.total : tab.offset + tab.items.length, mid = !!tab.running && !handoff, base = Date.now() + Math.random();
    const last = Math.max(texts.length, 1) - 1;
    const ids = (texts.length ? texts : ['']).map((t, k) => {
      // src：原样留着这次发的话、图片、文件（send-fix.js 的重发、取回编辑用），挂在最后一段上
      tab.pending.push({ id: base + k, nonce: sendId, part: k, createdAt: Date.now(), text: t, at, gen: tab.gen, state: 'sending', localQueued: true, sent: false, mid, oldRun:tab.liveRun, inputEpoch:tab.liveEpoch, priorityText: fifo && !images.length && !files.length && !withStaged ? text : undefined,
                         shots: k === last ? images.map(im => im.url) : [], src: k === last ? { text: said, images, files } : null });
      return base + k;
    });
    // 本地只知道正在提交；运行事实保留服务器最后确认的值。
    stickToBottom();
    await previous;
    tab = tab.fifoPromoted || tab;
    const mine = () => tab.pending.filter(p => ids.includes(p.id));
    // 排在前面那条还没回来时，用户在气泡上点了「取消发送」（send-fix.js）：这句从没离开本页，不再提交
    if (mine().length && mine().every(p => p.cancelled)) return;
    if (owner !== me.name || turn !== lane.stop || (tab.fresh && lane.birthFailed) || lane.uncertain) {
      for (const p of mine()) Object.assign(p, {localQueued:false, neverSent:true, state:'rejected', error:'尚未发送：上一项未确认、已停止或登录已改变'});
      return;
    }
    for (const p of mine()) p.localQueued = false;
    try {
      if (tab.fresh) {   // 新会话标签页：这句话就是第一句，建好会话后这个标签页会换成真正的那个
        await createFrom(tab, text, images);   // 建成才返回，没建成抛出原因（推送来的，见 tabs.js 的 onBirth）
      } else {
        // 服务器在后台核对额度、拦下时推一条带着这个编号的 rejected，那时再把这句话退回来（见 tabs.js 的 takeRejected）
        // 点发送时还没建成的标签，实际提交时才能确定它的协议；保留每次点击的身份。
        const useFIFO = !!tab.sendFIFO && !handoff && !tab.qun?.on && !nativeTab(tab) && !withStaged;
        const nonce = useFIFO ? (sendId.startsWith('fifo1.') ? sendId : 'fifo1.' + sendId) : sendId.replace(/^fifo1\./, '');
        for (const p of mine()) p.nonce = nonce;
        tab.inflight[nonce] = { text, images, files, ids, diagnostic };
        const body = { text, nonce, ...(withStaged ? { staged: true } : {}),
                       ...(images.length ? { images: images.map(im => ({ media_type: im.media_type, data: im.data })) } : {}),
                       ...(files.length ? { files: files.map(f => f.path) } : {}) };
        let r;
        const asked = Date.now();
        try {
          r = await withTab(tab, () => api(`/api/tabs/${tab.id}/${handoff ? 'handoff' : 'say'}`, { method: 'POST', body }));
        } catch (e) { if (e.status >= 400 && e.status < 500 && e.status !== 408) delete tab.inflight[nonce]; throw e; }
        diagnosticResult(tab, diagnostic, 'accepted');
        if (handoff && r.handoff === false) say('这一轮刚好做完了，这句话照常发出，没有分身');
        // 群聊会话：这句话 @ 了别人、没交给这个会话（服务器 qun_route）。发送中的气泡撤掉，这句话照群里的气泡画；@ 的成员有没交过去的写明原因
        if (r.qunErr?.length) say(r.qunErr.join('；'), { err: true });
        if (r.qunHere === false) {
          tab.pending = tab.pending.filter(x => !ids.includes(x.id));
          tab.running = r.running;
          loadQun(tab);
        }
        // 推送可能比这个回复先到（apply 收到推送会记 phaseAt）：那时推来的是更新的状态，服务器认为已经推过、不会再推，
        // 拿回复里的旧状态（多半是「正在核对额度」，待发的话也还没清）盖掉它，界面就停在那里直到状态再变
        if (!r.queued && (r.live || !(tab.phaseAt > asked))) applyReply(tab, r);
        for (const p of tab.pending) if (ids.includes(p.id)) {
          p.sent = true;
          if (p.state === 'sending') p.state = 'accepted';
          if (p.id === ids[ids.length - 1] && r.acceptedText) p.matchText = r.acceptedText;
        }
        tab.pending = pendingAfterRecords(tab.pending, tab.items, tab.offset, tab.gen);
        takeRejected(tab, r.rejected);
      }
    } catch (e) {
      // 没发出去：撤掉气泡，把这句话连同图片留着，旁边给个重试按钮（待发的话还在服务器上，重试时照样一起带上）
      // 新会话：建会话的请求没等到回复（断网、超时、5xx），或者等建成时服务器重启了，都不知道服务器建没建。
      // 这种不退回输入框（再点一次可能建出第二个会话），气泡转成待确认，由 send-fix.js 拿首句编号去核对。
      // 发之前就被本页拦下的（图片、环境、人设卡确认）没有 status，照旧退回输入框
      const uncertain = tab.fresh
        ? e.birth === 'gone' || (!e.birth && 'status' in e && (!e.status || e.status >= 500 || e.status === 408))
        : (!e.status || e.status >= 500 || e.status === 408);
      if (uncertain) {
        for (const p of tab.pending) if (ids.includes(p.id) && (p.state === 'sending' || tab.fresh)) { p.state = 'unknown'; p.error = e.message; p.sent = true; }
      } else {
        tab.pending = tab.pending.filter(x => !ids.includes(x.id));
        tab.failed = { text: said, images, files, error: e.message };
      }
      if (tab.fresh) lane.birthFailed = true;
      if (uncertain && !tab.fresh) lane.uncertain = true;
      diagnosticResult(tab, diagnostic, 'failed', e.status || 0);
      if (tab.fresh) tab.running = tab.stopping = false;   // 还没有会话，没有推送来把状态那一块收掉
    }
    } finally {
      tab = tab.fifoPromoted || tab;
      tab.sending = --lane.n > 0;
      if (!lane.n) { lane.birthFailed = false; lane.uncertain = false; }
      unlock();
    }
  }
  // 群聊会话 @ 冷了的成员前问一句（服务器 /qun/check 按冷热估要整段重写多少）；查不出来不拦，照常发
  async function qunColdOk(tab, text) {
    let cold = [];
    try { cold = (await api(`/api/tabs/${tab.id}/qun/check`, { method: 'POST', body: { text } })).cold || []; }
    catch (e) { say(e.message, { err: true }); return false; }   // 群里没有这个号：说清楚，这句话留在输入框里
    if (!cold.length) return true;
    const lines = cold.map(c => `@${c.n}「${c.name}」${c.why ? `（${c.why}）` : ''}${c.yuan != null ? `，说一句约 ${c.yuan.toFixed(2)} 元` : ''}`);
    return confirm(`这几个成员的缓存冷了，叫醒要把上下文整段重写：\n${lines.join('\n')}\n还要发吗？`);
  }
  // 群聊气泡头像上右键、长按（item-row.js 的 qunAt）：把 @号码 写进输入框，光标停在后面接着写
  function atMember(n) {
    const tab = current.value;
    if (!tab) return;
    const el = composerInput.value, tag = `@${n} `;
    const at = el && document.activeElement === el ? el.selectionStart : tab.draft.length;
    const before = tab.draft.slice(0, at), after = tab.draft.slice(at);
    const lead = before && !/\s$/.test(before) ? ' ' : '';
    tab.draft = before + lead + tag + after;
    nextTick(() => {
      autoGrow();
      if (!el) return;
      el.focus();
      const pos = (before + lead + tag).length;
      el.setSelectionRange(pos, pos);
    });
  }
  // 引用回复：把这段话逐行加上 > 放进草稿，光标停在后面接着写
  function quote(text) {
    const tab = current.value;
    if (!tab) return;
    const q = text.trim().split('\n').map(l => `> ${l}`).join('\n');
    tab.draft = (tab.draft.trim() ? `${tab.draft.replace(/\s*$/, '')}\n\n` : '') + `${q}\n\n`;
    nextTick(() => {
      autoGrow();
      composerInput.value?.focus();
    });
  }

  // 被钩子拦下、没发出去的那句话放回输入框（「这句话没发出去」那一行的按钮）：接在已经写了的后面，不覆盖
  function refill(text) {
    const tab = current.value;
    if (!tab) return;
    tab.draft = (tab.draft.trim() ? `${tab.draft.replace(/\s*$/, '')}\n\n` : '') + text;
    nextTick(() => {
      autoGrow();
      composerInput.value?.focus();
    });
  }

  // 申请卡片上的「同意」「不同意」（markdown.js 画、item-row.js 认出会话最后那个申请）：等于在输入框里打这几个字点发送，
  // 待发的话照常一起带上；输入框里正写着的话不动
  async function answer(text) {
    const tab = current.value;
    if (!tab || tab.fresh || readonly.value) return;
    await deliver(tab, text);
  }

  // 打断：点下去输入框上方写「已请求中断」，等这一轮真的停下（推送来 running=false）再撤；没打断成就说出来。
  // 按钮一直能按（灰着按不动时模型还在说话，人什么也做不了）：FORCE_AFTER 以内再按就是再打断一次，
  // 连点两下不会误伤；过了还没停，后端支持的话（forceStop）它展开成「强制中断」，再按就结束这一轮的 Claude Code。旧后端一直是再打断一次
  const FORCE_AFTER = 1500;
  async function stopChat() {
    const tab = current.value;
    if (!tab) return;
    const inputs = tab.stopForInput && me.name && !tab.fresh && !tab.qun?.on && !nativeTab(tab)
      ? tab.pending.filter(p => p.mid && p.nonce?.startsWith('fifo1.') && p.oldRun && p.inputEpoch === tab.liveEpoch && p.state !== 'rejected') : [];
    if (inputs.length) {
      const last=inputs[inputs.length-1], run=last.oldRun, epoch=last.inputEpoch, owner=me.name;
      const rows=inputs.filter(p=>p.oldRun===run), nonces=[...new Set(rows.map(p=>p.nonce))];
      const words=Object.fromEntries(rows.filter(p=>typeof p.priorityText==='string').map(p=>[p.nonce,p.priorityText]));
      const key='stop-input-v1:'+JSON.stringify([owner,tab.id]);
      const request={nonces,epoch,run,inputs:words,force:!!(tab.stopping && tab.stopForce)};
      // 只在本人点终止时保存文字到当前浏览器标签。恢复时只查状态，不自动重发。
      try { sessionStorage.setItem(key,JSON.stringify(request)); } catch(e) { say('本页无法本地保存，服务器收件后可恢复'); }
      try {
        // 顺序提交不受这次点击取消；绝不能让 stop 比对应 say 更早到达。
        if (rows.some(p=>typeof p.priorityText!=='string')) {const sent=tab.sendLane?.tail; if(sent) await sent;}
        if (me.name!==owner || tab.liveEpoch!==epoch) return;
        const r=await api(`/api/tabs/${tab.id}/stop-for-input`,{method:'POST',body:request});
        try { if(sessionStorage.getItem(key)===JSON.stringify(request))sessionStorage.removeItem(key); } catch(e) { /* 服务端已确认 */ }
        if(r.stopping && tab.running && tab.liveRun===run){
          tab.stopAt=tab.turnResults;tab.stopping=true;
          if(tab.forceStop)setTimeout(()=>{if(tab.stopping && tab.liveRun===run)tab.stopForce=true;},FORCE_AFTER);
        }
        if(r.inDelivery) say('插话已开始交付，未再次中断或重发');
      } catch(e){fail('停止旧任务并处理插话',e);}
      return;
    }
    if (tab.sendLane) tab.sendLane.stop++;
    const id = tab.fresh ? tab.birth : tab.id, force = tab.stopping && tab.stopForce;
    if (!id) return say('这句话还没到服务器，请稍后再按');
    if (!tab.stopping) {
      const t = tab.stopT = Date.now();   // 「已请求打断」的秒数从点下这一刻数起（见 workLine）
      tab.stopping = true;
      tab.stopForce = false;
      tab.stopAt = tab.turnResults || 0;   // 结果消息数变了，就是被打断的那一轮停了（见 tabs.js 的 apply）
      if (tab.forceStop) setTimeout(() => { if (tab.stopping && tab.stopT === t) tab.stopForce = true; }, FORCE_AFTER);
    }
    try {
      const r = await withTab(tab, () => api(`/api/tabs/${id}/interrupt${force ? '?force=1' : ''}`, { method: 'POST' }));
      if (r.live) applyReply(tab, r);
      if (r.killed) {
        if (!tab.liveEpoch) Object.assign(tab, { running: false, phase: null });
        say(`已强制中断，下次发话时自动续上${r.bg ? `；${r.bg} 个后台任务也一起结束了` : ''}`);
      }
      // 这一刻没东西可停（正好在两轮之间）或者已经停了：不挂着「等待停止」，下一轮照常是普通的打断
      if (r.noop || r.running === false || (r.results != null && r.results !== tab.stopAt)) tab.stopping = false;
    } catch (e) {
      // 打断没成：还能强制就留着按钮等用户按，强制也没成才撤
      if (tab.forceStop && !force) tab.stopForce = true;
      else tab.stopping = false;
      fail(force ? '强制中断' : '中断', e);
    }
  }

  // 上下文用量：CLI 连着时用它给的真实数值（带上限和百分比），否则退回从会话记录里估的数字。
  // warn 是看板上那个数字的提醒色：20 万起黄、30 万起橙、40 万起红、50 万起红色还呼吸
  const ctxWarn = n => (n >= 500000 ? 'warn-r warn-pulse' : n >= 400000 ? 'warn-r' : n >= 300000 ? 'warn-o' : n >= 200000 ? 'warn-y' : '');
  const ctx = computed(() => {
    const t = current.value;
    if (t?.ctx?.max) return { total: t.ctx.total, max: t.ctx.max, percent: t.ctx.percent ?? 0, warn: ctxWarn(t.ctx.total) };
    return t?.context ? { total: t.context, max: 0, percent: 0, warn: ctxWarn(t.context) } : null;
  });

  // 请求大小提醒：每次请求都把整个上下文（连读过的图片）重新上传，大到上游的单条上限会被拒收。
  // 服务器给最大的一次请求多大、上限多大、到上限的几成才提醒（chat.Driver.req_size）；没到就不显示（提醒不要一直显示）
  const reqWarn = computed(() => {
    const t = current.value, r0 = t?.reqSize;
    // GPT 号的上游单条上限为 128 MiB（chat.REQ_LIMIT_GPT）；兼容尚未重启、仍报 16 MiB 的旧后端，
    // 前端遇到这个旧数就按 128 MiB 算，刷新页面即生效；后端重启后报的就是 128 MiB，这里不再起作用
    const r = r0 && familyOf(t) === 'gpt' && r0.limit === 16 * 1024 * 1024 ? { ...r0, limit: 128 * 1024 * 1024 } : r0;
    if (!r || r.bytes < r.limit * r.warnAt) return null;
    const mb = n => (n / 1e6).toFixed(1);
    const up = { gpt: 'ChatGPT', deepseek: 'DeepSeek', glm: '智谱' }[familyOf(t)] || 'Claude';
    return {
      text: `请求 ${mb(r.bytes)} / ${mb(r.limit)} MB`,
      over: r.bytes >= r.limit,
      tip: `每次请求都会上传完整上下文（含已读图片），最大一次约 ${mb(r.bytes)} MB，${up} 单次上限约 ${mb(r.limit)} MB，`
        + '超出将被拒绝。建议使用 /compact 压缩上下文或新建会话。',
    };
  });

  // 会话信息面板
  // summary 是后台写的会话摘要（服务器 summaries.py），sumOpen 是点开了没有
  const info = reactive({ open: false, loading: false, error: '', data: null, tab: '', summary: null, sumOpen: false, sumError: '' });
  // 模型下拉只给这几个，不列 CLI 报上来的那份，所以新会话标签页也不用等取列表。
  // 后两个性价比低，名字后面写明不推荐。GPT 号只能用 GPT 的模型，换成下面那几个（服务器的 instance.GPT_MODELS，第一个是默认）
  const claudeModels = [
    { value: 'claude-opus-5-5', displayName: 'Opus 5.5' },
    // Fable 5.2 按 Opus 5.5 的 3.7 倍收（points_rates.json），名字后面写明价钱
    { value: 'claude-fable-5-2', displayName: 'Fable 5.2（3.7 倍价）' },
    { value: 'claude-sonnet-5-5', displayName: 'Sonnet 5.5（性价比低，不推荐）' },
    { value: 'claude-haiku-5-5', displayName: 'Haiku 5.5（性价比低，不推荐）' },
  ];
  const gptModels = [
    { value: 'gpt-6-sol', displayName: 'GPT-6 Sol' },
    { value: 'gpt-6.1-sol', displayName: 'GPT-6.1 Sol' },
    { value: 'gpt-6.2-sol', displayName: 'GPT-6.2 Sol' },
    { value: 'gpt-6-astra', displayName: 'GPT-6 Astra' },
    { value: 'gpt-6.2-astra', displayName: 'GPT-6.2 Astra' },
    { value: 'gpt-6-luna', displayName: 'GPT-6 Luna' },
    // 快速档：思考强度不变、出字更快，价格是普通档的 2.5 倍（暂定价）
    { value: 'gpt-6-sol-fast', displayName: 'GPT-6 Sol 快速（2.5 倍价）' },
    { value: 'gpt-6.1-sol-fast', displayName: 'GPT-6.1 Sol 快速（2.5 倍价）' },
    { value: 'gpt-6.2-sol-fast', displayName: 'GPT-6.2 Sol 快速（2.5 倍价）' },
    { value: 'gpt-6-astra-fast', displayName: 'GPT-6 Astra 快速（2.5 倍价）' },
    { value: 'gpt-6.2-astra-fast', displayName: 'GPT-6.2 Astra 快速（2.5 倍价）' },
    { value: 'gpt-6-luna-fast', displayName: 'GPT-6 Luna 快速（2.5 倍价）' },
  ];
  // DeepSeek 号（API 号）只接了 Flash（服务器 instance.API_MODELS）；[1m] 让 Claude Code 按 1M 上下文算
  const deepseekModels = [
    { value: 'deepseek-flash[1m]', displayName: 'DeepSeek Flash' },
  ];
  // 智谱号（API 号）接了 GLM-5.4 和 GLM-5.3（服务器 instance.API_MODELS，第一个是默认）
  const glmModels = [
    { value: 'glm-5.4[1m]', displayName: 'GLM-5.4' },
    { value: 'glm-5.3[1m]', displayName: 'GLM-5.3' },
  ];
  const lists = { claude: claudeModels, gpt: gptModels, deepseek: deepseekModels, glm: glmModels };
  // 中转站号的下拉只列它接了的那几个：配置里写了名字就用，没写就照订阅号同一个模型的叫法，订阅号没有的（Gemini）照模型名写
  const relayList = models => models.map(m => ({ value: m.value, efforts: m.efforts,
    displayName: m.label || claudeModels.find(c => c.value === m.value)?.displayName || modelName(m.value) }));
  // 智谱、DeepSeek 这类 API 号只列服务器配置 apiModels 里有的（instance.API_MODELS）：网页文件两个实例现读，实例还没重启时
  // 旧后端只认 GLM-5.3，列出 5.4 选了也发不出去；旧后端不给这个字段就照前端写的全列
  const modelList = computed(() => {
    const t = current.value, relay = t && relayOf(t);
    if (relay) return relayList(relay);
    const list = (t && lists[familyOf(t)]) || claudeModels, served = t && apiModels(familyOf(t));
    const shown = served ? list.filter(m => served.includes(m.value)) : list;
    return shown.length ? shown : list;
  });
  // GPT 号、DeepSeek 号上 auto 权限模式用不了（要 Claude 模型审核每个动作），选着 auto 时实际按 dontAsk 跑（服务器 run_mode，快照里的 runMode）
  const runModeOf = tab => tab.runMode || (nativeTab(tab) ? tab.webMode : tab.webMode === 'auto' && familyOf(tab) !== 'claude' ? 'dontAsk' : tab.webMode);
  // 这个号能不能用 auto（权限模式下拉里那句说明用）：以前模板写 runModeOf({ ...current, webMode: 'auto', runMode: null })，
  // 展开时把整个标签页读了一遍，整页就跟着草稿变，每打一个字重画两次，改成只看号是哪家的
  const autoFallback = tab => familyOf(tab) !== 'claude';
  // 会话正在用的模型是不是这一项：两边都可能带着上下文长度之类的后缀（比如 [1m]，DeepSeek 下拉里的那项带、记录里回的不带），去掉再比
  const bare = m => (m || '').replace(/\[.*\]$/, '');
  const isModel = (value, model) => !!model && bare(model) === bare(value);
  const switching = ref(null), modelError = ref('');
  const modelBusy = computed(() => switching.value === current.value && !!current.value);
  function applyInfo(tab, data) {
    Object.assign(info, { data, tab: tab.id });
    const u = data.usage || {};
    if (u.maxTokens) tab.ctx = { total: u.totalTokens, max: u.maxTokens, percent: u.percentage };
  }
  async function loadInfo(force = false, connect = true) {
    const tab = current.value;
    // 只读模式不连 Claude：面板只显示会话记录里有的东西，这里一次都不问
    // 新会话标签页还没有会话，没什么可问的
    if (readonly.value || !tab || tab.fresh || (info.data && info.tab === tab.id && !force)) return;
    if (!connect) {   // 没连着服务器回 409，悬停时不算错误，不用提示
      try { applyInfo(tab, await api(`/api/tabs/${tab.id}/info?connect=0`)); } catch {}
      return;
    }
    Object.assign(info, { loading: true, error: '', tab: tab.id });
    try {
      applyInfo(tab, await api(`/api/tabs/${tab.id}/info`));
    } catch (e) { info.error = e.message; }
    info.loading = false;
  }
  function openInfo() {
    info.open = true;
    loadInfo(true);
    loadSummary();
  }
  // 会话摘要另取：会话信息要连着 Claude，摘要不用；还没写过是 null。旧后端没有这个接口（404）就不显示，别的错写明原因
  async function loadSummary() {
    const tab = current.value;
    Object.assign(info, { summary: null, sumOpen: false, sumError: '' });
    if (!tab || tab.fresh) return;
    try {
      const r = await api(`/api/tabs/${tab.id}/summary`);
      if (current.value === tab) info.summary = r.summary;
    } catch (e) {
      if (e.status !== 404 && current.value === tab) info.sumError = `会话摘要取不到：${e.message}`;
    }
  }
  // aws 会话（Amazon Quick 号上的会话）：quickproxy 把它接在号上的一个上游会话里，每次只发新内容。换模型（上游会话按模型分开）、
  // 换号都会离开它；换进来、换回来接不上时，要把整段上下文分段重写，要等很久（README「思考块」末段）。
  // 离开或进入 aws 会话前先弹窗提醒，用户点确定才切换；新会话页上选号、选模型不提醒（开新会话本来就从头写）
  const awsOf = name => !!name && familyOf({ account: name }) === 'awsquick';
  // 上下文大小用 token 数（K），传输数据大小用 KB，两者不混用。单条上限是 quickproxy 的 frameLimit：整条消息序列化成 JSON 后的 60×1024 字节
  // 要发的数据量用网络闸门量到的这个会话上一轮最大的一次请求（tab.reqSize，chat.Driver.req_size：带着整段上下文，最接近整段重写要发的数据）；
  // 会话最近没连着时没有这个数，照实写查不到，不拿 token 数硬换算字节数。段数、时间照数据量和单条 60 KB 算，每段十秒左右
  const awsSlow = (tab, where = '去') => {
    const k = tab.ctx?.total ? `上下文约 ${Math.round(tab.ctx.total / 1000)}K，` : '', r = tab.reqSize;
    if (!r?.bytes) return `整段对话重新写进${where}：${k}这次要发的数据量现在查不到（这个会话最近没有连着），会按单条最多 60 KB 分段发送，每段要等十秒左右`;
    const kb = Math.round(r.bytes / 1024), parts = Math.max(1, Math.ceil(kb / 60));
    return `整段对话重新写进${where}：${k}要发的数据约 ${kb} KB（按这个会话上一轮最大的一次请求算），单条最多 60 KB，大约分 ${parts} 段，要等 ${parts * 10} 秒左右`;
  };
  // 页内确认框（index.html 的 ask-box：压暗的底淡入、卡片弹出，关掉时淡出缩回，card-mask）：askOk(标题, 正文, 确定按钮的字) 返回 Promise<boolean>，
  // 不用浏览器自带的无动画 confirm。又弹一个时，前一个当成取消
  const askBox = reactive({ open: false, title: '', text: '', ok: '', resolve: null });
  function askOk(title, text, ok = '确定') {
    askBox.resolve?.(null);   // 被新确认框顶掉的给 null（用户没回答）；调用的地方都按假处理，整段重写那个认 null 不回答服务器
    return new Promise(resolve => Object.assign(askBox, { open: true, title, text, ok, resolve }));
  }
  function askDone(yes) {
    const r = askBox.resolve;
    Object.assign(askBox, { open: false, resolve: null });
    r?.(yes);
  }
  const awsModelOk = async (tab, what) => !awsOf(tab.account) || askOk('离开 aws 会话',
    `Amazon Quick 的上游会话是按模型分开的，${what}以后就离开了现在接着的上游会话，下一次请求要把${awsSlow(tab)}。`, '换模型');
  async function awsAccountOk(tab, to) {
    const from = tab.account;
    if (to === from || (!awsOf(from) && !awsOf(to))) return true;
    if (!awsOf(to)) return askOk('离开 aws 会话', `这个会话接在 ${from} 的 Amazon Quick 上游会话上。换到 ${to} 就离开了它；以后换回来，要是接不上原来的上游会话（比如隔了三小时以上），就要把${awsSlow(tab)}。`, '换号');
    if (awsOf(from)) return askOk('换到另一个 aws 号', `${from} 和 ${to} 的上游会话是分开的：换过去以后，下一次请求要把${awsSlow(tab, ` ${to} 的新上游会话`)}。`, '换号');
    return askOk('进入 aws 会话', `换到 ${to}（Amazon Quick）以后，这个会话就成了 aws 会话，绑定在它的一个上游会话上。下一次请求要先把${awsSlow(tab)}。`, '换号');
  }
  // quickproxy 要整段重写、停下来等确认（服务器给 rewriteAsk，旧后端不给就没有）：弹页内确认框，点确定带着许可接着干，点取消停在那里不发。
  // 服务器上那一次作废了（用户又发了话，或者换成了新的一次）：开着的确认框跟着关掉，不替用户回答；被别的确认框顶掉的也不回答。
  // （避免旧框被顶掉时发送取消请求误把服务器上新一次待确认请求清掉而报 409）
  const rewriteSeen = new Set();
  const rewriteKey = a => `${a.id}-${a.t}`;
  let rewriteOpen = null;   // 正开着的整段重写确认框：{ tid, key, resolve }
  watch(() => { const t = current.value, a = t?.rewriteAsk; return t ? `${t.id} ${a ? rewriteKey(a) : ''}` : ''; }, async () => {
    const tab = current.value, a = tab?.rewriteAsk;
    if (rewriteOpen && tab && rewriteOpen.tid === tab.id && (!a || rewriteKey(a) !== rewriteOpen.key) && askBox.resolve === rewriteOpen.resolve) {
      const r = askBox.resolve;
      Object.assign(askBox, { open: false, resolve: null });
      r(null);
    }
    if (!a || !tab || rewriteSeen.has(rewriteKey(a))) return;
    rewriteSeen.add(rewriteKey(a));
    // a.kb 是 quickproxy 报的数据量（这次要发的正文和系统提示词的字节数 ÷ 1024），段数照它和单条 60 KB 的上限估
    const parts = Math.max(1, Math.ceil(a.kb / 60));
    const asked = askOk('要整段重写', `${a.autoFail ? `没能自动确认：${a.autoFail}。请手动确认。\n` : ''}${a.account} 这次接不上原来的 Amazon Quick 上游会话：${a.why}。\n要把整段对话的数据（约 ${a.kb} KB）重新发过去，单条最多 60 KB，大约分 ${parts} 段，每段要等十秒左右，大约 ${parts * 10} 秒。\n点取消就停在这里，不发。`, '确定发送');
    const mine = rewriteOpen = { tid: tab.id, key: rewriteKey(a), resolve: askBox.resolve };
    const ok = await asked;
    if (rewriteOpen === mine) rewriteOpen = null;
    if (ok === null) return;   // 作废了、被顶掉了：用户没回答，不发
    if (!tab.rewriteAsk || rewriteKey(tab.rewriteAsk) !== mine.key) return;   // 点的时候服务器上已经不是这一次了：不回答，新的那一次自己会弹
    try { applyReply(tab, await api(`/api/tabs/${tab.id}/rewrite`, { method: 'POST', body: { ok } })); }
    catch (e) { fail('确认整段重写', e); }
  });
  // 模型品牌签名与输入区 60fps 呼吸流光（受设置页「模型流光与氛围」与系统减少动态共同约束，关闭或隐藏时零动画循环）
  const mQuiet = matchMedia('(prefers-reduced-motion: reduce)');
  const mAllowed = () => !document.hidden && !mQuiet.matches && !!Element.prototype.animate;
  const mLog = tab => Array.from(document.querySelectorAll('main.log:not(.off,.slide-out)')).find(el => el.dataset.tab === String(tab.id));
  const modelDark = () => {
    const a = document.documentElement.dataset.appearance;
    return a ? a === 'dark' : matchMedia('(prefers-color-scheme: dark)').matches;
  };
  // 按会话当前显示的模型解析品牌家族，不读取计费账号或未生效草稿
  function signature(id) {
    if (/gemini|gemma/i.test(id)) return 'gemini';
    if (/claude|sonnet|haiku|opus|fable|anthropic/i.test(id)) return 'claude';
    if (/deepseek|(?:^|[\s/:_-])ds\w*/i.test(id)) return 'deepseek';
    if (/gpt|codex|openai|(?:^|[\s/:_-])o[134](?!\d)/i.test(id)) return 'gpt';
    if (/qwen|glm|zhipu|kimi|moonshot|minimax|doubao|ernie|baichuan|hunyuan|stepfun|mimo|通义|豆包|智谱|文心|混元/i.test(id)) return 'cn';
    return 'default';
  }
  function auraOf(tab) { return modelAura?.value && tab ? signature(auraModel?.(tab) || '') : null; }
  const palettes = {
    gemini: ['#4285F4', '#34A853', '#EA4335', '#FBBC05'],
    claude: ['#D97757', '#E8A87C', '#F3C59F', '#D97757'],
    gpt: ['#38BDF8', '#10A37F', '#A78BFA', '#E2E8F0'],
    moon: ['#38BDF8', '#10A37F', '#A78BFA', '#E2E8F0'],
    deepseek: ['#4D6BFE', '#2563EB', '#38BDF8', '#60E3FF'],
    cn: ['#627DA8', '#829FCA', '#93AEC9', '#6086B9'],
    default: ['#3B82F6', '#8B5CF6', '#F43F5E', '#F59E0B'],
  };
  const monograms = {
    gemini: ['M12 1Q11 11 1 12L12 12Z', 'M1 12Q11 13 12 23L12 12Z', 'M12 23Q13 13 23 12L12 12Z', 'M23 12Q13 11 12 1L12 12Z'],
    claude: ['M12 1v22M1 12h22M2.5 6.5l19 11M6.5 2.5l11 19M2.5 17.5l19-11M6.5 21.5l11-19'],
    gpt: [
      'M12 2.1c3.3 0 5.2 2.3 5.2 5.1v7.7L12 18l-5.2-3.1V7.2c0-2.8 1.9-5.1 5.2-5.1Z',
      'M20.6 17c-1.6 2.8-4.5 3.3-7 1.9L7 15.1V9l5.2-3 6.6 3.9c2.4 1.4 3.4 4.3 1.8 7.1Z',
      'M3.4 17c-1.6-2.8-.6-5.7 1.8-7.1L11.8 6 17 9v6.1l-6.6 3.8c-2.5 1.4-5.4.9-7-1.9Z',
    ],
    deepseek: [
      'M.6 12.7C.6 8.2 4.5 6 9.1 7.2c4 1 5.2 5.5 8.6 4.2C16.9 9.2 16.9 6.9 18 5c1.9 1.3 2.5 2.6 2.5 4 1.2-.8 2.4-.9 3.5-.6-.5 2.7-2.1 4.1-4.1 4.7C16 22.7 1.3 21.5.6 12.7Z',
      'M1.4 14.9c4.1 2.4 8.7 2.1 12.9.3-2.4 4.7-10.3 5-12.9-.3Z',
      'M4 11.6a1.2 1.2 0 1 0 2.4 0 1.2 1.2 0 1 0-2.4 0',
      'M7.6 5.8Q5.7 2.4 3.9 4.1Q5 1 7.6 3.3Q9.8.6 12 3.5Q9.1 2.9 7.6 5.8Z',
    ],
    default: ['M12 2L14.8 9.2L22 12L14.8 14.8L12 22L9.2 14.8L2 12L9.2 9.2Z'],
  };
  function signaturePaths(key) { return monograms[key] || monograms.default; }
  function mark(key) {
    const ns = 'http://www.w3.org/2000/svg', svg = document.createElementNS(ns, 'svg');
    svg.setAttribute('class', 'signature-mark'); svg.setAttribute('aria-hidden', 'true');
    svg.setAttribute('viewBox', '0 0 24 24'); svg.dataset.sign = key;
    for (const d of signaturePaths(key)) {
      const path = document.createElementNS(ns, 'path'); path.setAttribute('d', d); svg.append(path);
    }
    return svg;
  }
  function auraHint(tab, original) {
    const id = modelAura?.value && auraModel?.(tab);
    if (!id) return original;
    const label = (relayOf(tab)?.find(m => m.value === id)?.label || modelName(id) || id).split('（')[0];
    return `向 ${label} 提问…`;
  }
  let liveOwner, leaveLive, tip, tipTimer, stopOrbit;
  const life = new AbortController();
  function reconcile() {
    const tab = current.value;
    if (!tab || !modelAura?.value || !mAllowed()) { stopOrbit?.(); return; }
    if (!tab.running) { leaveLive?.(); return; }
    if (stopOrbit && !liveOwner) return; // 已确认的模型切换环光优先播完
    const form = mLog(tab)?.querySelector('form.composer');
    const key = auraOf(tab);
    if (liveOwner?.form === form && liveOwner?.key === key && !liveOwner.leaving) return;
    stopOrbit?.();
    if (form) orbit(form, () => current.value === tab && modelAura.value, true);
  }
  Vue.onMounted(() => {
    watch([current, () => current.value?.running, () => auraOf(current.value), modelBusy], reconcile, { immediate: true, flush: 'post' });
    if (modelAura) watch(modelAura, on => { if (!on) { stopOrbit?.(); clearTip(); } }, { flush: 'sync' });
    const resume = () => nextTick(reconcile);
    document.addEventListener('visibilitychange', resume, { signal: life.signal });
    window.addEventListener('pageshow', resume, { signal: life.signal });
    mQuiet.addEventListener('change', () => {
      if (mQuiet.matches && tip) { tip.getAnimations?.().forEach(a => a.cancel()); clearTimeout(tipTimer); tipTimer = setTimeout(clearTip, 2900); }
      resume();
    }, { signal: life.signal });
  });
  Vue.onBeforeUnmount(() => { life.abort(); stopOrbit?.(); clearTip(); });
  function clearTip() {
    clearTimeout(tipTimer);
    tip?.getAnimations?.().forEach(a => a.cancel());
    tip?.remove(); tip = null;
  }
  function notice(text, err = false, target = '') {
    clearTip();
    const rect = mLog(current.value)?.querySelector('form.composer')?.getBoundingClientRect();
    const dark = modelDark(), el = tip = document.createElement('div');
    el.className = err ? 'ctx-tip err' : 'ctx-tip';
    el.setAttribute('role', 'status');
    el.setAttribute('aria-atomic', 'true');
    el.style.cssText = `position:fixed;z-index:61;pointer-events:none;animation:none;transition:none;
      display:flex;align-items:center;gap:8px;width:max-content;max-width:calc(100vw - 32px);
      box-sizing:border-box;white-space:normal;overflow-wrap:anywhere;padding:5px 12px;border-radius:18px;
      left:50%;transform:translateX(-50%);bottom:max(76px,env(safe-area-inset-bottom));
      font-size:12px;line-height:18px;font-weight:500;letter-spacing:.01em;text-shadow:none;
      color:${dark ? '#e6e8ee' : '#384051'};backdrop-filter:blur(12px);
      background:${dark ? 'rgba(28,30,36,.82)' : 'rgba(255,255,255,.82)'};
      border:1px solid ${dark ? 'rgba(255,255,255,.10)' : 'rgba(15,23,42,.08)'};
      box-shadow:${dark ? '0 3px 12px #0002,inset 0 1px #ffffff06' : '0 2px 8px #0f172a0b,0 1px 2px #0f172a05'}`;
    if (modelAura?.value && !mQuiet.matches) {
      if (!err) el.append(mark(target ? signature(target) : (auraOf(current.value) || 'default')));
      else {
        const dot = document.createElement('span'); dot.setAttribute('aria-hidden', 'true');
        dot.style.cssText = 'width:6px;height:6px;flex:none;border-radius:50%;background:#ED6573'; el.append(dot);
      }
    }
    el.append(text);
    document.body.append(el);
    if (rect && rect.top > el.offsetHeight + 24) {
      const inset = el.offsetWidth / 2 + 12;
      el.style.left = `${Math.max(inset, Math.min(innerWidth - inset, rect.left + rect.width / 2))}px`;
      el.style.bottom = `${innerHeight - rect.top + 14}px`;
    }
    const duration = err ? 6000 : 2900;
    if (!modelAura?.value || !mAllowed()) { tipTimer = setTimeout(clearTip, duration); return; }
    const fade = el.animate([
      { opacity: 0, translate: '0 4px', easing: 'ease-out' },
      { opacity: 1, translate: '0 0', offset: 180 / duration },
      { opacity: 1, translate: '0 0', offset: 1 - 180 / duration, easing: 'ease-in' },
      { opacity: 0, translate: '0 -4px' },
    ], { duration, fill: 'both' });
    fade.onfinish = () => { if (tip === el) clearTip(); };
  }

  // 沿输入框外缘绘制双峰流光：live=false 为切模 1.45s 环光，live=true 为回复中 7.2s 缓速呼吸流光
  function orbit(form, valid, live = false) {
    stopOrbit?.();
    if (!form?.isConnected || !mAllowed() || !valid()) return;
    const veil = document.createElement('canvas'), ctx = veil.getContext('2d', { willReadFrequently: true });
    if (!ctx) return;
    const dark = modelDark(), pad = 32, ac = new AbortController(), { signal } = ac;
    const clamp = x => Math.min(1, Math.max(0, x));
    const smooth = x => { const u = clamp(x); return u * u * (3 - 2 * u); };
    let clock, frame, w, h, scale, pieces, loop, radius;
    function end() {
      if (signal.aborted) return;
      ac.abort(); cancelAnimationFrame(frame); clock?.cancel(); veil.remove();
      if (stopOrbit === end) { stopOrbit = undefined; liveOwner = leaveLive = undefined; }
    }
    function fit() {
      const rect = form.getBoundingClientRect(), dpr = Math.min(3, window.devicePixelRatio || 1);
      if (w === rect.width && h === rect.height && scale === dpr) return;
      w = rect.width; h = rect.height; scale = dpr;
      if (!w || !h) return;
      const style = getComputedStyle(form);
      radius = Math.min(parseFloat(style.borderTopLeftRadius) || 28, h / 2, w / 2);
      const r = radius, q = Math.PI / 2, x = w - r, y = h - r;
      veil.width = Math.ceil((w + 2 * pad) * scale); veil.height = Math.ceil((h + 2 * pad) * scale);
      Object.assign(veil.style, {
        left: `${-pad - form.clientLeft}px`, top: `${-pad - form.clientTop}px`,
        width: `${veil.width / scale}px`, height: `${veil.height / scale}px`,
      });
      ctx.setTransform(scale, 0, 0, scale, pad * scale, pad * scale);
      pieces = []; loop = 0;
      function piece(length, at, arc) {
        if (length > 0) pieces.push({ start: loop, length, at, arc });
        loop += length;
      }
      function corner(cx, cy, a) {
        piece(q * r, t => [cx + r * Math.cos(a + q * t), cy + r * Math.sin(a + q * t)],
          (i, j) => ctx.arc(cx, cy, r, a + q * i, a + q * j));
      }
      piece(x - r, t => [r + (x - r) * t, 0]); corner(x, r, -q);
      piece(y - r, t => [w, r + (y - r) * t]); corner(x, y, 0);
      piece(x - r, t => [x - (x - r) * t, h]); corner(r, y, q);
      piece(y - r, t => [0, y - (y - r) * t]); corner(r, r, 2 * q);
    }
    // 用多层同心轮廓近似高斯模糊卷积，避免每帧分配离屏模糊位图
    const kernels = new Map();
    function kernel(width, blur) {
      const k = `${width}/${blur}`;
      if (kernels.has(k)) return kernels.get(k);
      const layers = [], sigma = Math.hypot(blur, width / Math.sqrt(12));
      const peak = width / (Math.sqrt(2 * Math.PI) * sigma);
      let last = 0;
      for (let i = 8; i >= 1; --i) {
        const u = (i - .5) / 3, value = peak * Math.exp(-.5 * u * u);
        layers.push([2 * sigma * i / 3, value - last]); last = value;
      }
      kernels.set(k, layers); return layers;
    }
    function ribbon(from, to, stops, width, alpha, blur = 0) {
      if (alpha <= 0 || to - from < .1) return;
      const len = to - from;
      ctx.save(); ctx.globalAlpha = clamp(alpha); ctx.lineWidth = width;
      const layers = blur && kernel(width, blur);
      for (let base = Math.floor(from / loop) * loop; base < to; base += loop) {
        for (const p of pieces) {
          const s = base + p.start, a = Math.max(from, s), b = Math.min(to, s + p.length);
          if (b - a < .01) continue;
          const i = (a - s) / p.length, j = (b - s) / p.length;
          const [ax, ay] = p.at(i), [bx, by] = p.at(j);
          const dx = (bx - ax) / (b - a), dy = (by - ay) / (b - a);
          const gx = ax + (from - a) * dx, gy = ay + (from - a) * dy;
          const g = ctx.createLinearGradient(gx, gy, gx + len * dx, gy + len * dy);
          for (const [u, c] of stops) g.addColorStop(u, c);
          ctx.strokeStyle = g; ctx.beginPath(); ctx.moveTo(ax, ay);
          if (p.arc) p.arc(i, j); else ctx.lineTo(bx, by);
          if (!layers) ctx.stroke();
          else for (const [size, weight] of layers) {
            ctx.globalAlpha = alpha * weight; ctx.lineWidth = size; ctx.stroke();
          }
        }
      }
      ctx.restore();
    }
    const duration = live ? 7200 : 1450, easing = live ? 'linear' : 'cubic-bezier(.36,.03,.39,1)';
    const key = auraOf(current.value) || 'default';
    const band = (x, y) => [[0, x + '00'], [.33, x], [.67, y], [1, y + '00']];
    let previous, cool, warm;
    function recolor() {
      const theme = key === 'gpt' && modelDark() ? 'moon' : key;
      if (theme === previous) return;
      const [a, b, c, d] = palettes[theme] || palettes.default;
      previous = theme;
      if (key === 'gpt') {
        const ice = theme === 'moon' ? '#F0FDFF' : '#AFD6E8';
        cool = [[0, a + '00'], [.22, a + 'ac'], [.38, a], [.51, ice], [.68, b + 'cc'], [1, b + '00']];
        warm = [[0, c + '00'], [.3, c + 'dc'], [.52, d], [.73, theme === 'moon' ? '#C4B5FD' : '#9D92D9'], [1, c + '00']];
      } else { cool = band(a, b); warm = band(c, d); }
    }
    const pearl = [[0, '#fff7ee00'], [.5, '#fff7ee'], [1, '#fff7ee00']];
    function paint(ms, t) {
      recolor();
      const breath = Math.sin(Math.PI * t) ** 2;
      if (live) {
        const alpha = smooth(ms / 460) * (.71 + .29 * Math.cos(4 * Math.PI * t)) * (key === 'deepseek' ? 1.33 : key === 'gpt' ? 1.14 : 1);
        const x = (.13 + t) * loop, reach = (.105 + .016 * breath) * loop;
        const y = x + loop * (.5 + .045 * Math.sin(2 * Math.PI * t));
        for (const [mid, stops] of [[x, cool], [y, warm]]) {
          ribbon(mid - reach, mid + reach, stops, 7, alpha * (dark ? .10 : .065));
          ribbon(mid - reach, mid + reach, stops, 3.6, alpha * (dark ? .16 : .10));
          ribbon(mid - reach, mid + reach, stops, 1.45, alpha * (dark ? .58 : .5));
        }
        return;
      }
      const alpha = smooth(ms / 240) * smooth((duration - ms) / 350);
      const center = (.49 + .94 * t) * loop, gap = (.25 - .208 * breath) * loop;
      const reach = (.122 - .024 * breath) * loop;
      function wave(x, stops) {
        ribbon(x - reach, x + reach, stops, 13, alpha * (dark ? .43 : .31) * (key === 'deepseek' ? 1.32 : 1), dark ? 8 : 9);
        ribbon(x - reach, x + reach, stops, 5.5, alpha * (dark ? .17 : .12));
        ribbon(x - reach, x + reach, stops, 1.9, alpha * (dark ? .95 : .86));
      }
      wave(center - gap, cool); wave(center + gap, warm);
      const blend = Math.max(0, reach - gap);
      if (blend) ribbon(center - blend, center + blend, pearl, 3, .58 * alpha * blend / reach);
    }
    function draw() {
      try {
        if (!form.isConnected || !veil.isConnected || !valid() || !mAllowed()) return end();
        fit();
        const ms = clock.currentTime || 0;
        if (!w || !h) return end();
        if (!live && ms >= duration) { end(); nextTick(reconcile); return; }
        ctx.clearRect(-pad, -pad, w + pad * 2, h + pad * 2);
        paint(ms, clock.effect.getComputedTiming().progress || 0);
        frame = requestAnimationFrame(draw);
      } catch { end(); }
    }
    try {
      stopOrbit = end;
      veil.dataset.auraPulse = 'model'; veil.setAttribute('aria-hidden', 'true');
      veil.style.cssText = 'position:absolute;pointer-events:none;z-index:2;max-width:none;max-height:none;display:block';
      form.append(veil);
      clock = veil.animate([], { duration, easing, fill: 'both', iterations: live ? Infinity : 1 });
      if (live) {
        veil.dataset.auraRunning = key;
        liveOwner = { form, key, leaving: false };
        leaveLive = () => {
          if (liveOwner.leaving) return;
          liveOwner.leaving = true;
          const fade = veil.animate([{ opacity: 1 }, { opacity: 0 }], { duration: 390, easing: 'ease-out', fill: 'both' });
          fade.onfinish = end;
        };
      } else clock.onfinish = () => { if (!signal.aborted) { end(); nextTick(reconcile); } };
      document.addEventListener('visibilitychange', end, { signal });
      window.addEventListener('pagehide', end, { signal });
      mQuiet.addEventListener('change', end, { signal });
      draw();
    } catch { end(); }
  }
  watch(() => [current.value, current.value?.account], () => {
    stopOrbit?.(); modelError.value = ''; clearTip();
  }, { flush: 'sync' });
  const unconfirmed = '模型状态已变化，请核对当前选择';
  function mConfirm(tab, before, value, name, reply) {
    if (tab !== current.value) return;
    const stamp = reply.metaStamp;
    if (reply.id !== tab.id || !stamp?.epoch || !Number.isInteger(stamp.revision) ||
        stamp.epoch !== tab.metaStamp?.epoch || stamp.revision !== tab.metaStamp.revision)
      return notice(unconfirmed);
    const selected = isModel(value, reply.webModel) && tab.webModel === reply.webModel;
    const matches = isModel(value, reply.runModel) && tab.runModel === reply.runModel;
    // ACP 模式允许先记偏好、下次发话生效；单凭 runModel 可能是默认值，需要同时核对
    if (selected && (!matches || nativeTab(tab))) return notice(`已设为 ${name}，下次发送生效`, false, value);
    if (!matches || nativeTab(tab) || (reply.webModel && !selected)) return notice(unconfirmed);
    if (isModel(value, before)) return notice(`当前已是 ${name}`, false, value);
    notice(`已切换至 ${name}`, false, value);
    if (!before || !value || !modelAura?.value || !mAllowed()) return;
    const form = mLog(tab)?.querySelector('form.composer');
    orbit(form, () => current.value === tab && tab.runModel === reply.runModel);
  }
  // 合并新会话同一次点击里的换号与选模型，在下一绘制帧校验可见输入框并触发一次流光
  let freshFrame;
  function showFresh(tab, before, chosen = '') {
    cancelAnimationFrame(freshFrame);
    const id = tab.id, account = tab.account;
    const here = () => tab === current.value && tab.fresh && tab.id === id && tab.account === account && !tab.busy && !tab.pending?.length;
    freshFrame = requestAnimationFrame(() => {
      if (!here()) return;
      const after = auraModel?.(tab), changed = !!after && before !== after;
      if (!changed && !chosen) return;
      const value = chosen || after;
      const label = modelList.value.find(m => m.value === value)?.displayName || modelName(value) || value;
      notice(`已选择 ${label.split('（')[0]}，下次发送生效`, false, value);
      if (!changed || !modelAura?.value || !mAllowed()) return;
      const form = mLog(tab)?.querySelector('form.composer');
      orbit(form, () => here() && modelAura.value && auraModel(tab) === after);
    });
  }
  Vue.onBeforeUnmount(() => cancelAnimationFrame(freshFrame));
  async function setModel(value) {
    const tab = current.value;
    if (!tab || !value || modelBusy.value) return;
    closeModelMenu?.();
    const name = modelList.value.find(m => m.value === value)?.displayName.split('（')[0] || value;
    if (tab.fresh) {
      const before = auraModel?.(tab);
      tab.webModel = value;
      return showFresh(tab, before, value);
    }
    const { id, account } = tab;
    const here = () => tab === current.value && tab.id === id && tab.account === account;
    if (switching.value) return notice('请等待上一会话切换完成');
    if (!isModel(value, tab.model) && !(await awsModelOk(tab, `换成 ${value}`))) return;
    if (!here() || switching.value) return;
    switching.value = tab;
    if (!liveOwner) stopOrbit?.();
    modelError.value = '';
    notice(`正在切换至 ${name}…`, false, value);
    try {
      const before = tab.runModel, epoch = tab.metaStamp?.epoch;
      const reply = await api(`/api/tabs/${id}/model`, { method: 'POST', body: { model: value } });
      const stamp = reply.metaStamp;
      if (tab.id !== id || tab.account !== account || reply.id !== id || reply.account !== account ||
          !stamp?.epoch || !Number.isInteger(stamp.revision) || (epoch && stamp.epoch !== epoch) ||
          (tab.metaStamp && (stamp.epoch !== tab.metaStamp.epoch || stamp.revision < tab.metaStamp.revision)) ||
          (reply.live && reply.live.epoch !== stamp.epoch)) {
        if (here()) notice(unconfirmed);
        return;
      }
      applyReply(tab, reply);
      await nextTick();
      if (!here()) return;
      if (info.tab === id && info.data && tab.metaStamp?.epoch === stamp.epoch && tab.metaStamp.revision === stamp.revision)
        info.data.model = tab.webModel || tab.runModel;
      mConfirm(tab, before, value, name, reply);
    } catch (e) {
      if (here()) {
        modelError.value = e.message;
        notice(`切换模型失败：${e.message}`, true);
      }
    } finally { switching.value = null; }
  }

  // 换思考强度（null = 不指定，按 Claude Code 自己的设置）。CLI 连着时服务器替用户发一句 /effort，Claude 正在回复也能换，
  // 排到这一轮结束才执行；没连着的下次发话带着新强度续接。用上之前面板上灰着、写明什么时候生效（effortOf 的 pending）
  const effortError = ref(''), effortBusy = ref(false);
  async function setEffort(effort) {
    const tab = current.value;
    if (!tab || effortBusy.value) return;
    if (tab.fresh) return (tab.webEffort = effort);   // 新会话标签页：先记着，建会话时一起交给服务器
    if ((tab.effort || null) === effort) return;
    effortBusy.value = true;
    try {
      applyReply(tab, await withTab(tab, () => api(`/api/tabs/${tab.id}/effort`, { method: 'POST', body: { effort } })));
      effortError.value = '';
    } catch (e) {
      effortError.value = e.message;
      fail('切换思考强度', e);
    }
    effortBusy.value = false;
  }

  // 切换中看板上的小标签直接写「切换中」；出错除了面板里那行，底部也说一声（悬停面板一收起就看不见了）
  const modeError = ref(''), modeBusy = ref(false);
  async function setMode(mode) {
    const tab = current.value;
    if (!tab || mode === tab.webMode || modeBusy.value) return;
    if (mode === 'bypassPermissions' && !confirm('全部放行后，Claude 可不经确认执行任何命令、修改任何文件。确定开启吗？')) return;
    if (tab.fresh) return (tab.webMode = mode);   // 新会话标签页：先记着，建会话时一起交给服务器
    modeBusy.value = true;
    try {
      applyReply(tab, await withTab(tab, () => api(`/api/tabs/${tab.id}/mode`, { method: 'POST', body: { mode } })));
      modeError.value = '';
    } catch (e) {
      modeError.value = e.message;
      fail('切换权限模式', e);
    }
    modeBusy.value = false;
  }

  // 换账号：服务器会收掉连着的 CLI，下次发话用新号续接；信息面板里的账号、模型列表都跟着作废。
  // 用户点的号只管下一句，服务器不再替他挑（manual_pick）。比的是输入框上显示的那个（nextAccount）：
  // 冷了的会话显示着服务器挑好的号时，点回原来的号也要告诉服务器
  const accountError = ref(''), accountBusy = ref(false);
  // 目标模型只存进弹窗草稿；确定以前不碰会话，也不发换模型请求。
  const nativePick = reactive({ open: false, account: '', note: '', models: [], model: '', effort: '' });
  const nativePickEfforts = computed(() => nativePick.models.find(m => m.value === nativePick.model)?.efforts || []);
  const nativePickReady = computed(() => !!nativePick.model && (!nativePickEfforts.value.length || nativePickEfforts.value.includes(nativePick.effort)));
  let nativePickResolve = null, accountRequest = 0;
  function nativePickModel(model) {
    nativePick.model = model;
    const tiers = nativePickEfforts.value;
    nativePick.effort = tiers.includes('high') ? 'high' : tiers[0] || '';
  }
  function nativePickDone(ok) {
    if (ok && !nativePickReady.value) return;
    const resolve = nativePickResolve; nativePickResolve = null;
    nativePick.open = false;
    resolve?.(ok ? { nativeModel: nativePick.model, nativeEffort: nativePick.effort || null } : null);
  }
  // 原生模型菜单的默认展示先后顺序。
  const nativeOrder = ['gemini-4-carbon', 'gemini-4-neon', 'gemini-4-argon', 'gemini-4-hydrogen', 'gemini-3.8-flash'];
  // 模型/档位分组沿用后端 model_groups；只在比较时按同一 TIER_SUFFIX 规则认基础名，提交仍保留原value和efforts，尤其不能改坏单档项。
  const nativeBase = value => (value || '').replace(/-(low|medium|high|xhigh|max)$/, '');
  const nativeRank = option => { const i = nativeOrder.indexOf(nativeBase(option.value)); return i < 0 ? nativeOrder.length : i; };
  const nativeSingle = value => value?.startsWith('gemini-') && !value.includes('orchestrator');
  // 新会话默认和换号弹窗共用；只在目标号实际支持的模型里选，不改原表和档位编号。
  function nativePreferred(models, preferred) {
    for (const base of nativeOrder) {
      const hit = models.find(m => nativeBase(m.value) === base);
      if (hit) return hit;
    }
    return models.find(m => nativeSingle(m.value) && nativeBase(m.value) === nativeBase(preferred));
  }
  function chooseNative(p) {
    // 仅把已知Gemini单模型排到前面，其余保持原顺序且可手选；不知道的新模型不冒充已有排名。
    const models = [...p.models].sort((a, b) => nativeRank(a) - nativeRank(b));
    const model = nativePreferred(models, accountDefaultModel(p.account));
    // 没有已知Gemini或可核对的Gemini原默认时留空，请用户选，不能掉到Claude/GPT或Orchestrator。
    Object.assign(nativePick, { open: true, account: p.account, note: p.note, models });
    nativePickModel(model?.value || '');
    nextTick(() => document.querySelector('.native-account-pick .ui-select')?.focus());
    return new Promise(resolve => { nativePickResolve = resolve; });
  }
  // 离开当前会话会作废预览；迟到的模型表不能在另一页打开选择框或提交换号。
  watch(current, () => { accountRequest++; nativePickDone(false); });
  async function setAccount(account) {
    const tab = current.value;
    if (!tab || account === (tab.nextAccount || tab.account) || accountBusy.value) return;
    if (tab.fresh) {
      const wasNative = nativeTab(tab), before = auraModel?.(tab);
      tab.account = account;
      if (nativeTab(tab) && !wasNative) {
        tab.beforeNative = { modes: tab.modes, webMode: tab.webMode, webModel: tab.webModel, webEffort: tab.webEffort };
        // 模式表照服务器给这个号的列（非交互模式和 ACP 驱动不一样）；旧后端不给就照 ACP 那两项
        const modes = nativeModes(tab)?.length ? [...nativeModes(tab)] : ['default', 'plan'];
        Object.assign(tab, { modes, webMode: modes[0], webModel: null, webEffort: null });
        // 模式表里有 default 是 ACP 驱动（逐项确认，图片没接）；非交互驱动图片、附件都接了
        const miss = nativeMissing(tab);
        if (modes.includes('default')) say('Antigravity 使用逐项确认；图片、人设卡、分身和定时任务暂未接入。');
        else if (miss.length) say(`Antigravity 的${miss.join('、')}暂未接入。`);
      } else if (wasNative && !nativeTab(tab) && tab.beforeNative) {
        Object.assign(tab, tab.beforeNative); delete tab.beforeNative;
      }
      return showFresh(tab, before);
    }
    if (!(await awsAccountOk(tab, account)) || current.value !== tab || accountBusy.value) return;
    const request = ++accountRequest;
    const stillHere = () => request === accountRequest && current.value === tab;
    accountBusy.value = true;
    try {
      const body = { account };
      let directBack = false;
      if (nativeTab(tab) && accountFamily(account) !== 'antigravity') {
        const ok = await askOk('离开 Antigravity 会话',
          `切换到 ${account} 后，现有对话会保留。离开后没有新增对话，切回原来的 agy 号可直接续接；有新增对话时，切回会先确认并补入那部分历史。`, '切换账号');
        if (!ok || !stillHere()) return;
      }
      if (accountFamily(account) === 'antigravity' && nativeTab(tab) && nativeHas(tab, 'accountSwitchModel')) {
        const p = await withTab(tab, () => api(`/api/tabs/${tab.id}/native-account-options?account=${encodeURIComponent(account)}`));
        if (!stillHere()) return;
        if (p.account !== account || !p.state || !Array.isArray(p.models)) throw new Error('目标账号的模型表返回异常，请重试');
        body.nativeState = p.state;
        if (!p.compatible) {
          const choice = await chooseNative(p);
          if (!choice || !stillHere()) return;
          Object.assign(body, choice);
        }
      }
      // 有历史要导入才确认；空切回原来的原生会话直接恢复，不提示重新发送。旧后端没有 direct 时仍走确认。
      if (accountFamily(account) === 'antigravity' && !nativeTab(tab)) {
        const p = await withTab(tab, () => api(`/api/tabs/${tab.id}/native-switch?account=${encodeURIComponent(account)}`));
        if (!stillHere()) return;
        directBack = p.direct === true && p.back === true && p.chars === 0;
        if (!directBack) {
          if (!(await askOk(p.back ? '切回 Antigravity 会话' : '进入 Antigravity 会话', p.note, '切换账号')) || !stillHere()) return;
          body.nativeConfirm = true;
        }
      }
      if (!stillHere()) return;
      const reply = await withTab(tab, () => api(`/api/tabs/${tab.id}/account`, { method: 'POST', body }));
      // 反重力会话切到 Claude、GPT 号：记录复制成了一份 Claude 会话文件，网页会话改接那份（编号跟着文件变）：打开它、收掉原来这个
      if (reply.id !== tab.id && openPath) { await openPath(reply.path); closeTab?.(tab); } else applyReply(tab, reply);
      if (directBack) say('已切回原来的 Antigravity 会话，没有重新导入历史');
      accountError.value = '';
      if (info.tab === tab.id) Object.assign(info, { data: null, tab: '' });
    } catch (e) {
      if (!stillHere()) return;
      // 旧后端把完整模型表塞在错误里；尚未加载新接口时只保留短说明，不假装已经支持选后切换。
      const message = nativeTab(tab) && accountFamily(account) === 'antigravity' && !nativeHas(tab, 'accountSwitchModel')
        && /当前模型|默认档位|目标账号可用/.test(e.message)
        ? '目标账号不支持当前模型或档位；选好模型再切换的功能尚未加载。' : e.message;
      accountError.value = message;
      fail('切换账号', new Error(message));
    } finally { accountBusy.value = false; }
  }

  const nativeOptionLabel = option => ({ allow_once: '允许这一次', reject_once: '拒绝这一次',
    allow_always: '始终允许此范围', reject_always: '始终拒绝此范围' }[option.kind] || option.name || option.optionId);
  async function nativeDecision(tab, permission, option) {
    if (tab.nativeDecisionBusy) return;
    tab.nativeDecisionBusy = permission.id;
    try {
      const state = await api(`/api/tabs/${tab.id}/native-permission/${permission.id}`,
        { method: 'POST', body: { option: option.optionId } });
      applyReply(tab, state);
    } catch (e) { fail('工具授权', e); }
    finally { tab.nativeDecisionBusy = ''; }
  }

  // 状态那一行：卡在链路的哪一段、在等什么、等了多久（写法见 phase.js，每条只说一件事）。
  // 服务器只在阶段变了时才推，秒数由前端每秒往上数
  const tick = ref(Date.now());
  setInterval(() => { tick.value = Date.now(); diagnosticQuiet(pushQuiet(), pushEvery()); }, 1000);
  // 上游多久没下发数据不拿来报慢、报卡：第一次握手本来就可能久，不写正文和思考直接写工具调用时，
  // 参数又不是流式下发的，长时间没新数据都是常态
  const secs = s => (s < 60 ? `${s} 秒` : `${Math.floor(s / 60)} 分 ${s % 60} 秒`);
  // 这个会话里回话的是谁：挂了人设卡是卡名（新会话标签页是下拉里选中的那张），没挂时 GPT 号是 GPT、DeepSeek 号是 DeepSeek，都不是就是 fallback
  const aiName = (tab, fallback = 'Claude') => personaName(tab) || ({ gpt: 'GPT', deepseek: 'DeepSeek', glm: 'GLM', antigravity: 'Antigravity' }[familyOf(tab)] || fallback);
  // 简洁模式新会话页输入框里的提示：「向助手提问」「向 GPT 提问」，名字是拉丁字母开头的和「向」之间空一格
  const askHint = tab => { const n = aiName(tab); return `向${/^[\x00-\x7f]/.test(n) ? ' ' : ''}${n}${/^[\x00-\x7f]/.test(n) ? ' ' : ''}提问`; };
  // 新会话页的问候：按此刻的时段问好，后面接用户名；游客（没有名字）和单用户实例默认的「用户」只问好、不写对象
  // 问候只看钟点：整页模板读的是这个 computed，钟点变了才重画；以前直接读 tick，开着新会话页时整页每秒重画一次
  const hourNow = computed(() => new Date(tick.value).getHours());
  function greet(name) {
    const h = hourNow.value;
    const part = h >= 5 && h < 11 ? '早上好' : h >= 11 && h < 13 ? '中午好' : h >= 13 && h < 18 ? '下午好' : '晚上好';
    return (name && name !== '用户' && name !== '游客' ? `${part}，${name}` : part) + '~';
  }
  function workLine(tab) {
    const w = workState(tab);
    // 换句时上下滚动（index.html 的 work-roll）认的是段名和那句话；秒数、token 数、重试第几次这些数字变了不算换句，不然每秒滚一次
    w.roll = `${w.src}|${w.text.replace(/\d+/g, '#')}`;
    return w;
  }
  // 状态那句话放不下时末尾是省略号：有鼠标的设备悬停弹出全文卡片，点一下固定住、再点收起（这一轮结束时 tabs.js 收掉）。
  // 放得下就不弹，免得同一句话再摆一遍；手机不认悬停（它会把悬停粘在点过的地方），只靠点
  const clipped = el => { const t = el.querySelector('.work-say:last-child .work-text'); return !!t && t.scrollWidth > t.clientWidth; };
  function workTipHover(tab, e, on) {
    if (!matchMedia('(hover: hover)').matches) return;
    tab.workHover = on && clipped(e.currentTarget);
  }
  function workTipPin(tab, e) {
    if (tab.workPin) Object.assign(tab, { workPin: false, workHover: false });
    else if (clipped(e.currentTarget)) tab.workPin = true;
  }
  function workState(tab) {
    const now = tick.value, silent = Math.round(pushQuiet() / 1000);
    if (!tab.running && tab.sending) return { src: '网络', text: '正在发送至查看器', sec: '', tip: '', step: { i: 0 } };
    if (!tab.running && (tab.recordsLoading || tab.recordPending)) return { src: '查看器', text: tab.loadError ? '回复同步失败，正在重试' : '正在同步回复', sec: '', tip: tab.loadError || '', step: { i: 0 } };
    const p = tab.stopping ? { kind: 'stopping', age: 0, force: tab.stopForce } : tab.phase;
    // 秒数：阶段从收到推送那刻接着数；「已请求打断」从点打断那刻数，不接着算原来那一步已经过了多久
    const gone = Math.max(0, (now - ((tab.stopping && tab.stopT) || tab.phaseAt || now)) / 1000);
    // 主语：挂了人设卡写卡名，没挂按号写，GPT 号写 GPT（和气泡上的标签一致）
    // 反重力会话另有写法（phase.js 的 agyPhaseLine）。agy 一步生成完才交出来，长内容（整份文件）生成期间状态不变、看着像卡住；
    // 正在干活时发的话排在这一轮后面（convo/acp_viewer.say）：这两样写在括号里，免得用户误以为卡住或没发出去。
    // 排着的话：还没进记录的气泡是 accepted（这一轮开始时驱动才把它写进记录），刚开始那一下（starting）不算；
    // 只在后端说了会排队（nativeFeatures 有 queue）时写，旧后端插话是先停再发
    const native = nativeTab(tab);
    let w = native ? agyPhaseLine(p, aiName(tab, '')) : phaseLine(p, aiName(tab, ''));
    if (native && p && !tab.stopping) {
      const more = [];
      if ((p.kind === 'waiting' || p.kind === 'responding') && p.age + gone >= 60) more.push('生成长内容时不显示进度');
      if (p.kind !== 'starting' && nativeHas(tab, 'queue') && tab.pending?.some(x => x.state === 'accepted')) more.push('新消息已排队，这一轮做完就发出');
      if (more.length) w = { ...w, text: `${w.text}（${more.join('；')}）` };
    }
    // 进度条按真实阶段画：点了打断也停在原来那格
    const step = phaseStep(tab.phase);
    const out = { ...w, cls: SRC_CLASS[w.src] || '', sec: p ? secs(Math.round(p.age + gone)) : '',
                  tip: p?.why || p?.error || '', step };
    if (tab.statePending || tab.stateError) return { src: '查看器', text: '状态待同步' + (tab.drafting?.length ? '，已收到回复内容' : ''),
      sec: '', warn: true, tip: tab.stateError || '', step: { ...step, warn: true } };
    // 推送断了：这段时间真正卡在哪一步看不到了，写明最后知道的是哪一步，不盖掉它；进度条停在最后所知那格、标红
    if (silent >= 20) {
      return { src: '网络', cls: SRC_CLASS.网络, warn: true, sec: '', tip: out.tip, step: { ...step, lost: true },
               text: `${silent} 秒未收到推送，正在重新连接；最后状态：${w.src} · ${w.text}` };
    }
    // 两个心跳间隔都没收到任何消息：查看器卡住了或者网络不好，原来那句的秒数已经不可信了，标黄写明（旧后端不说间隔就不标）
    const every = pushEvery();
    if (every && silent >= 2 * every) {
      return { src: '网络', cls: SRC_CLASS.网络, warn: true, sec: '', tip: out.tip, step: { ...step, warn: true },
               text: `${silent} 秒未收到查看器消息；最后状态：${w.src} · ${w.text}` };
    }
    return out;
  }

  // 缓存失效提醒：缓存接不上了（过了时效、换了号或模型、号的额度不够要换号），下一次请求要把整段上下文重新写入缓存，比接着缓存贵得多。
  // 输入框里最上面一行常驻的小字（淡红药丸），写明为什么、重新写入大约要花几分。冷还是热、花多少都由服务器算（/api/tabs/{id}/heat，
  // heat.judge），和侧边栏变灰、ccsub ls、传话那一关、预测拦截是同一套规矩（reserve.cache_miss：一律按一小时，DeepSeek 不按时间失效），
  // 前端不另算（以前这里自己按一小时算、冷热按五分钟算，和服务器对不上）。热着的到了 until 跟着每秒的 tick 自己变冷（同 heat.aged）；
  // 换号、换模型、一轮干完、记录长了就重新问一次，开着的时候每 HEAT_POLL 再问一次（号的额度会变）。
  // 正在跑的不提醒（请求刚发出去）。旧后端没有这个接口就不提醒。
  // 金额写在最前面、原因跟在后面：手机上一行放不下时从末尾截成省略号，截掉的是原因而不是金额。
  // 写成 pre、cost、why 三段：输入框里显示时只有金额用主题色（index.html 的 .cache-hint），text 是拼好的整句，给原生提示用
  const HEAT_POLL = 30000;
  const HEAT_WHY = { idle: '1H缓存已过期', moved: '换了账号缓存不通用', model: '换了模型缓存不通用', quota: '额度不够要换账号',
                     compact: '刚压缩过要重写摘要', edit: '改过上下文要重写' };
  async function loadHeat(tab) {
    if (!tab || tab.fresh || readonly.value || tab.heatGone) return;
    const key = () => JSON.stringify([tab.id, tab.account, tab.runModel, tab.webModel]);
    const asked = key(), n = tab.heatQuery = (tab.heatQuery || 0) + 1;
    try {
      const h = await api(`/api/tabs/${tab.id}/heat`);
      if (key() === asked && n === tab.heatQuery) tab.heat = h;
    } catch (e) {
      if (key() !== asked || n !== tab.heatQuery) return;
      if (e.status === 404 && e.message === 'Not Found') tab.heatGone = true;   // 旧后端：没有这个接口（FastAPI 的默认 404），不再问
      else tab.heat = null;   // 这一次没算出来：不提醒，下一次再问（不把取不到当成热或冷）
    }
  }
  watch(() => { const t = current.value; return t && !t.fresh && [t.id, t.account, t.runModel, t.webModel, t.running, t.total]; },
        v => v && !current.value.running && loadHeat(current.value));
  setInterval(() => !document.hidden && current.value && !current.value.running && loadHeat(current.value), HEAT_POLL);
  // 缓存还热不热只在过了 until 那一刻变一次：每个标签页一个 computed 盯着 tick，翻转时才让整页重画
  // （以前 cacheNote 直接读 tick，热着的会话开着时整页每秒重画一次）
  const warmMemo = new WeakMap();
  function warmNow(tab) {
    const raw = toRaw(tab);
    let c = warmMemo.get(raw);
    if (!c) {
      const t = reactive(raw);
      warmMemo.set(raw, c = computed(() => { const u = t.heat?.until; return !u || tick.value / 1000 <= u; }));
    }
    return c.value;
  }
  function cacheNote(tab) {
    if (tab.fresh || tab.running) return null;
    const h = tab.heat;
    if (!h || h.ago == null) return null;   // 没问到，或者还没调用过
    const warm = h.warm && warmNow(tab);
    if (warm) return null;
    const why = '，' + (HEAT_WHY[h.warm ? 'idle' : h.kind] || HEAT_WHY.idle);
    const c = h.warm ? h.cold : h.yuan;   // 热着拿到的、已经过了 until：按冷了的算
    // 只有金额本身高亮（主题色），「约需」和原因照常灰字
    const pre = c == null ? '价格未知' : '约需', cost = c == null ? '' : yuan(c * 100);
    return { pre, cost, why, text: pre + cost + why };
  }

  // 输入框里打「/」开头、还在打指令名（没打空格）时，输入框上方长出一张灰色卡片，列出以它开头的可用指令。
  // 清单问服务器（/api/commands：这个会话的 CLI 连着就用它的，否则用最近一次见到的），每个标签页取一次；点一项、或者按 Tab 填第一项，
  // 填成「/指令 」接着打参数。取不到（比如后端还没更新到有这个接口的版本）就在卡片里写明原因
  async function loadCmds(tab) {
    if (tab.cmds || tab.cmdsBusy) return;
    tab.cmdsBusy = true;
    try {
      tab.cmds = await api(`/api/commands${tab.id && !tab.fresh ? `?tab=${encodeURIComponent(tab.id)}` : ''}`);
    } catch (e) {
      tab.cmds = { commands: [], why: `指令列表加载失败：${e.message || e}` };
    }
    tab.cmdsBusy = false;
  }
  // 手机输入法打英文字母也要组字（字母下面带下划线），组字期间 v-model 不写回 tab.draft，卡片一直按「/」列出全部、不跟着筛
  // 所以组字时改看输入框的实时内容 tab.typed（输入框的 input 事件记下，含还没上屏的字母），平时照旧看草稿
  const cmdText = tab => (tab?.composing ? tab.typed : tab?.draft) || '';
  watch(() => cmdText(current.value), d => { if (d.startsWith('/') && current.value) loadCmds(current.value); });
  // 根模板（index.html）不直接读 tab.draft、tab.composing、tab.typed：读了就每打一个字整页重画一次，
  // 号多、页面大的实例上整页重画很慢，手机上打字要好一会儿才出字。输入框拆成了 ComposerText（composer-text.js），
  // 根模板只经这两个 computed 看「有没有字」（hasText）和「在打哪条指令」（cmdMenu），值变了才让整页重画。每个标签页各一份
  const draftMemo = new WeakMap();
  function draftOf(tab) {
    const raw = toRaw(tab);
    let d = draftMemo.get(raw);
    if (!d) {
      const t = reactive(raw);
      draftMemo.set(raw, d = { has: computed(() => !!t.draft?.trim()),
                               cmd: computed(() => { const m = /^\/(\S*)$/.exec(cmdText(t)); return m ? m[1] : null; }) });
    }
    return d;
  }
  const hasText = tab => !!tab && draftOf(tab).has.value;
  function cmdMenu(tab) {
    const w = draftOf(tab).cmd.value;
    if (w == null) return null;
    const extra = slashExtra();
    if (!tab.cmds && !extra.length) return { items: [], why: '正在加载指令…' };
    const q = w.toLowerCase(), all = [...(tab.cmds?.commands || []), ...extra];
    const items = all.filter(c => c.name.toLowerCase().startsWith(q)).sort((a, b) => (b.name.toLowerCase() === q) - (a.name.toLowerCase() === q));
    return { items, why: items.length ? '' : !tab.cmds ? '正在加载指令…' : tab.cmds.why || `没有以「/${w}」开头的指令` };
  }
  function pickCmd(tab, c) {
    // 组字的半路点选：v-model 在组字期间不往输入框里写，先失焦把组字结束掉，再清掉 Vue 记的组字标记，填进去的指令才显示得出来
    const el = composerInput.value;
    if (tab.composing && el) { el.blur(); el.composing = false; tab.composing = false; }
    tab.draft = `/${c.name} `;
    nextTick(() => { composerInput.value?.focus(); autoGrow(); });
  }
  // 卡片长高的动画：每次画出来、内容变了（清单取回来、打字筛掉几项）都量一下实际高度，从上次的高度（刚画出来时是输入框半高，
  // 整张藏在输入框后面）动画过去。以前用 CSS 把 max-height 从半高放到限高，卡片实际矮得多，几十毫秒就放过了它的高度，看不出在长
  // （等于没有动画）。挂在 @vue:mounted / @vue:updated 上，根组件每秒重画一次也会来，所以内容（字）没变就什么都不做；
  // 动画半路内容又变了，从眼下的高度接着过去（先停掉旧动画才量得到新的实际高度）。
  // 藏起来的那一帧（cardHidden）连上下内边距一起收掉：卡片最矮只能矮到上下内边距之和（比输入框半高高出十几像素），
  // 只收高度的话开头一下冒出、结尾一下没了一截（量过）
  const cardHidden = el => {
    const half = (parseFloat(getComputedStyle(el).getPropertyValue('--composer-h')) || 56) / 2;
    return { boxSizing: 'border-box', height: `${half}px`, paddingTop: '0px', paddingBottom: `${half}px` };
  };
  const cardNow = el => {
    const cs = getComputedStyle(el);
    return { boxSizing: 'border-box', height: `${el.offsetHeight}px`, paddingTop: cs.paddingTop, paddingBottom: cs.paddingBottom };
  };
  function cardGrow(vnode) {
    const el = vnode.el;
    if (!el?.isConnected || el.textContent === el._sig) return;
    el._sig = el.textContent;
    const from = el._grow?.playState === 'running' ? cardNow(el) : el._grown ?? cardHidden(el);
    el._grow?.cancel();
    el.style.overflowY = '';
    const to = el._grown = cardNow(el);
    if (from.height === to.height || matchMedia('(prefers-reduced-motion: reduce)').matches) return;
    // 长的途中卡片比内容矮，overflow-y: auto 会冒出几百毫秒的滚动条，动画期间先不让它滚
    el.style.overflowY = 'hidden';
    el._grow = el.animate([from, to], { duration: 260, easing: 'cubic-bezier(0.2, 0.9, 0.3, 1)' });
    el._grow.onfinish = () => { el.style.overflowY = ''; };
  }
  // 收起：打掉「/」、选中一项时卡片要消失，v-if 直接删掉就是一下没了，没有收起动画。
  // 挂在 <transition> 的 leave 上：从眼下的样子（长到一半也接得上）缩回藏起来的那一帧、整张躲回输入框后面，缩完才删；缩的途中不接点击
  function cardShrink(el, done) {
    const from = cardNow(el);
    el._grow?.cancel();
    if (matchMedia('(prefers-reduced-motion: reduce)').matches) return done();
    el.style.overflowY = 'hidden';
    el.style.pointerEvents = 'none';
    el.animate([from, cardHidden(el)], { duration: 260, easing: 'cubic-bezier(0.2, 0.9, 0.3, 1)', fill: 'forwards' }).onfinish = done;
  }
  function onCmdTab(e) {
    const tab = current.value, first = tab && cmdMenu(tab)?.items[0];
    if (!first) return;
    e.preventDefault();
    pickCmd(tab, first);
  }

  // 这一轮结束了、后台还挂着任务：一直显示着，免得以为什么都没在跑。任务结束时 Claude 会自己开一轮接着说
  function bgLine(tab) {
    const gone = Math.max(0, (tick.value - (tab.bgAt || tick.value)) / 1000);
    return (tab.bg || []).map(t => `${t.desc || '后台任务'} · 已运行 ${secs(Math.round(t.age + gone))}`).join('；');
  }

  // Claude 约好了过一会儿自己接着干（ScheduleWakeup、定时任务）：写明几点、还有多久，在那之前 CLI 不会被空闲回收
  function wakeLine(tab) {
    if (tab.timer) {
      const t = tab.timer;
      if (t.error) return `定时任务：${t.error}`;
      if (t.queued) return `定时任务已到点，等当前工作结束后继续（${t.count} 个任务）`;
      const left = Math.max(0, Math.round(t.at - tick.value / 1000));
      return `定时任务将于 ${clock(t.at * 1000)} 叫醒（剩余 ${secs(left)}，${t.count} 个任务）`;
    }
    const left = Math.max(0, Math.round(tab.wake - tick.value / 1000));
    return `Claude 将于 ${clock(tab.wake * 1000)} 继续（剩余 ${secs(left)}）`;
  }

  // 额度恢复后自动继续（服务器的 auto_go_state）：因为额度停着、或者开关开着时，对话末尾一行带开关，写明打算几点发、为什么还没发；关着时只有开关
  function autoGoLine(tab) {
    const a = tab.autoGo;
    if (!a.on) return '';
    if (!a.stop) return '已开启：会话因额度暂停时，额度恢复后将自动发送「继续」';
    if (a.sent) return `额度已恢复，已于 ${clock(a.sent * 1000)} 自动发送「继续」`;
    if (a.why) return a.why;
    return a.due ? `额度预计 ${clock(a.due * 1000)} 恢复，恢复一分钟后将自动发送「继续」` : '正在查询额度恢复时间';
  }
  async function setAutoGo(tab, el) {
    const on = el.checked;
    el.checked = !!tab.autoGo.on;
    if (tab.autoGoBusy) return;
    tab.autoGoBusy = true;
    try {
      applyReply(tab, await withTab(tab, () => api(`/api/tabs/${tab.id}/autogo`, { method: 'POST', body: { on } })));
    } catch (e) { fail(on ? '开启额度恢复后自动继续' : '关闭额度恢复后自动继续', e); }
    el.checked = !!tab.autoGo.on;
    tab.autoGoBusy = false;
  }

  return {
    workLine, workTipHover, workTipPin, askHint, greet, bgLine, wakeLine, autoGoLine, setAutoGo, SRC_TIPS, STEPS, cacheNote, cmdMenu, hasText, autoFallback, pickCmd, onCmdTab, cardGrow, cardShrink,
    composerInput, autoGrow, setComposerH, onEnter, onHistKey, sendChat, setVoiceBusy, handoffChat, stageChat, unstage, retrySend, restoreFailed, stopChat, quote, atMember, refill, answer, onPaste, onDropFiles, onPickFiles, onPickAny, onPickCancel, pickImages, pickUpload, dropFile, fileSize,
    redeliver: deliver,   // send-fix.js 重发用：照常排进这个会话的发送顺序，新编号
    ctx, reqWarn,
    auraOf, auraHint, signaturePaths, modelAura, info, openInfo, loadInfo, modelList, claudeModels, isModel, modelBusy, modelError, setModel, askBox, askDone, awsAccountOk, awsModelOk, effortBusy, effortError, setEffort, runModeOf,
    MODE_TIPS, modeTip, shownModes, modeError, modeBusy, setMode, accountError, accountBusy, setAccount, nativeTab, nativeHas, nativeWhy, nativeDecision, nativeOptionLabel,
    nativePick, nativePickEfforts, nativePickReady, nativePickModel, nativePickDone, nativePreferred,
    composerHint: touch ? '输入消息…' : 'Enter 发送，Shift+Enter 换行，/ 输入指令',
  };
}
