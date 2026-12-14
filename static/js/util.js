// 小工具：网络、设置存取、格式化。谁都能用，不依赖别的模块
const { ref, reactive, watch } = Vue;

// 界面上怎么称呼用这个查看器的人（气泡、刻度预览、找话、导出里的那个名字）。
// 每个实例在服务器配置里自己定（/api/config 的 call），默认是「用户」；取到配置前也先用它。
// host 是查看器所在的机器在界面上的叫法（host），pcSetupUrl 是装卸电脑脚本对外的地址（pcSetupUrl，空就用当时打开页面的地址），都见 instance.py
export const who = reactive({ me: '用户', host: '服务器', pcSetupUrl: '' });

// 现在是谁在用（见 users.py、users.js）：name 为 null 是游客；单用户实例（multi 为 false）里一直是那一个人。
// loaded 之前、或者没取到（error）时不知道是谁，不能当成游客
export const me = reactive({ loaded: false, error: '', name: null, admin: false, multi: false, stale: '',
                             balance: null, granted: 0, unrated: 0, paid: [], paidSince: {}, promo: {}, autoPromo: {}, guestName: '游客',
                             owns: [],   // 自己是号主的号（旧服务器不给，就当没有）
                             devices: false, personas: false });
// /api/me 还给 names：注册名 → 改过的名字（只列改过的）。旧服务器不给，就都显示注册名，也没有改名的入口

// 界面上显示一个用户的名字：注册名是主键，接口、比对、存的都是它，只在画到界面上时换成本人改过的名字（users.set_display）
export const dn = id => (id && me.names?.[id]) || id;

// 网页密码（公网入口前面 nginx 要的账号密码，README「公网入口」）：10 分钟内输错 5 次封这个 IP 一小时。
// 浏览器手上没有密码时，同时发出去的几个请求一起被拒、只弹一个密码框，输进去的密码被这几个请求一起拿去重发，输错一次就算好几次
// （比如恢复的标签页一启动就并发好几个请求，输错一次就可能当场被封）。所以没确认过密码时只放一个请求（authProbe）去过，
// 通过了再放其余的，输错一次只算一次。网页本身刚经过网络取来（navigation 的 transferSize 大于 0，304 也算）就说明密码已经带上了，
// 不用等；从缓存恢复的页面（transferSize 为 0）、或者用着用着收到 nginx 的 401（带 Basic 质询头，后端自己的 401 不带）才先过这一关。
// 局域网、本机没有网页密码，多等的也只是这一个请求
let authOk = (() => {
  try { return performance.getEntriesByType('navigation')[0]?.transferSize > 0; } catch { return false; }
})();
// 探针被拒（密码框点了取消，或者一直输错到浏览器不再问）以后不再自己探：页面上别的请求接着就到，再探就是一个接一个地弹密码框，
// 每弹一次都多一次输错的机会。之后的请求直接报这个错，要用户刷新页面重新输
let authProbe = null, authDenied = null;
function passAuth() {
  if (authOk) return null;
  if (authDenied) return Promise.reject(authDenied);
  // 探针用 /api/config：新旧后端都有、不要登录、很快。连不上就放行，各个请求照常报「无法连接服务器」，下一个请求再探
  return authProbe ||= fetch('/api/config', { cache: 'no-store' }).then(r => {
    if (r.status === 401) throw (authDenied = Object.assign(new Error('网页密码没有通过，请刷新页面重新输入'), { status: 401 }));
    authOk = true;
  }, () => {}).finally(() => { authProbe = null; });
}

// 出错时的说法要让人看得懂：连不上、回的不是 JSON（比如代理回了个错误网页）都翻成中文，带上状态码
export const api = async (url, { method = 'GET', body, signal } = {}) => {
  await passAuth();
  let res;
  try {
    res = await fetch(url, {
      method, signal, body: body && JSON.stringify(body), headers: { 'Content-Type': 'application/json' },
    });
  } catch {
    throw Object.assign(new Error('无法连接服务器'), { status: 0 });
  }
  if (res.status === 401 && /^basic/i.test(res.headers.get('WWW-Authenticate') || '')) authOk = false;
  let data;
  try { data = await res.json(); } catch {
    const msg = res.status === 413 ? '请求内容过大，超出服务器限制（413）' : `服务器返回异常（${res.status} ${res.statusText}）`;
    throw Object.assign(new Error(msg), { status: res.status });
  }
  if (!res.ok) {
    const fallback = res.status === 413 ? '请求内容过大，超出服务器限制（413）' : `${res.status} ${res.statusText}`;
    throw Object.assign(new Error(data.detail || fallback), { status: res.status });
  }
  return data;
};

// 页面底部的小提示条：复制、导出的结果，以及各种动作失败的原因都从这里说，谁都能用。
// 出错的停久一点、标成红色；ms 为 0 就一直挂着，直到下一句或 say('') 把它换掉
export const toast = reactive({ text: '', err: false });
// 输入框此刻的高度（chat.js 的 setComposerH 写）：提示条照它往上让，menu.js 直接写在提示条自己身上（--composer-h），
// 不从 body 继承：往 body 上写样式变量，长会话一次要把整页样式重算一遍，很慢
export const composerBox = reactive({ h: 0 });
let toastTimer = 0;
export function say(text, { err = false, ms } = {}) {
  Object.assign(toast, { text, err });
  clearTimeout(toastTimer);
  const hold = ms ?? (err ? 6000 : 1600);
  if (text && hold) toastTimer = setTimeout(() => (toast.text = ''), hold);
}
// 某个动作失败了：「什么失败了：为什么」
export const fail = (what, e) => say(`${what}失败：${e?.message || e}`, { err: true });
// 拆分发送的进度（Amazon Quick 这类号：上游一条消息限 64 KB，本机 quickproxy 把一次请求拆成几条依次发，进度当思考内容推下来，
// 每段一行「〔分段 i/n〕已发出···· 收到 · 9.4 秒」，最后一段写「回复」，出错写「出错」；README「思考块」）。
// 一个思考块里每一行都是这种（空行不算）才算进度，混着真思考的照旧是思考
export const SPLIT_LINE = /^〔分段 (\d+)\/(\d+)〕(.*)$/;
// 整段重写：quickproxy 接不上原来的上游会话、带着历史整段新开时，在进度最前面推一行「〔整段重写〕原因 · 约 120 KB」
// （开新会话的第一次请求不推）。和分段进度一样不当思考画，挂到这一轮用户那句话上方写成黄字（tabs.js、item-row.js 的 splitNotes）
export const REWRITE_LINE = /^〔整段重写〕(.*)$/;
// 新开会话的探测那一轮（quickproxy 的 refusal.go）：「〔探测〕请它按约定运行一次 ls··· 通过 · 6.1 秒」，同样是进度
export const PROBE_LINE = /^〔探测〕/;
export const isSplitOnly = t => { const ls = (t || '').split('\n').filter(l => l.trim()); return ls.length > 0 && ls.every(l => SPLIT_LINE.test(l) || REWRITE_LINE.test(l) || PROBE_LINE.test(l)); };
// 一次请求里的整段重写，一次一项（那一行后面的原文：原因 · 大小）
export function rewriteNotes(parts) {
  const out = [];
  for (const p of parts || []) {
    if (p.kind !== 'thinking' || !isSplitOnly(p.text)) continue;
    for (const l of p.text.split('\n')) { const m = l.match(REWRITE_LINE); if (m) out.push(m[1].trim()); }
  }
  return out;
}
// 一次请求（请求气泡的 parts）里的拆分进度，一段一项：{ i, n, result（收到 / 回复 / 出错，没等到是空）, secs }
export function splitProgress(parts) {
  const out = [];
  for (const p of parts || []) {
    if (p.kind !== 'thinking' || !isSplitOnly(p.text)) continue;
    for (const l of p.text.split('\n')) {
      const m = l.match(SPLIT_LINE);
      if (!m) continue;
      const r = m[3].match(/(收到|回复|出错)(?: · ([\d.]+) 秒)?\s*$/);
      out.push({ i: +m[1], n: +m[2], result: r?.[1] || '', secs: r?.[2] || '' });
    }
  }
  return out;
}

// 手机上长按和轻点的分界（统一 200ms）：正文按住这么久弹菜单（menu.js 的 longTouch），
// 会话区点一下收起全部界面（app.js）不再自己量时长，松手时以「这一下里菜单弹没弹过」为准，两件事只发生一件。
// menuPop.at 是正文长按菜单最近一次弹出的时刻（performance.now，和触摸事件的 timeStamp 同一个时基）
// 不是用户说的气泡：后端标了 auto（压缩摘要、CLI 塞的），或者分身、子会话的开场白（只能认这段固定的话，同 session.py 的 OPENER；旧后端没给它标 auto）
const OPENER = /^【(?:分身|子会话)】你是从会话「[\s\S]*?」(?:分身|开)出来的[\s\S]*?你在那边决定交给这里做的事：/;
// 从待办页开出的第一句（todos.js 的 todoNote，chat.js 的 deliver 拼上去）：前面那段说明是页面代写的，用户写了话才隔一道 ---。
// 斜杠指令 /吃什么 换成的那段说明（eat.js 的 eatNote）同一个样子。
// 只认这几段固定的开头，用户自己打的话不会被拆。返回 { note, said }，不是这种话返回 null
const TODO_NOTE = /^(?:从待办页开出：(?:请)?接着做下面(?:这条|这几条)待办（|待办清单「[^」\n]*」（[^）\n]*）的文件不符合格式|帮我新建一份待办清单：先运行 cctodo guide|【吃什么】用户想让你帮忙挑吃什么。)/;
export function todoSplit(text) {
  if (!text || !TODO_NOTE.test(text)) return null;
  const i = text.indexOf('\n---\n');
  return { note: (i < 0 ? text : text.slice(0, i)).trim(), said: i < 0 ? '' : text.slice(i + 5).trim() };
}
export const isAuto = it => { const t = todoSplit(it.text); return !!it.auto || OPENER.test(it.text || '') || (!!t && !t.said); };
export const LONG_MS = 200;
export const menuPop = { at: -1 };

// 统一的振动（Vibration API）：整个页面只从这里振，几种场合各一种手感，要调都在 BUZZ 里调。
// 浏览器不弹权限框，但用户在页面上点过以后才准振（userActivation，之后异步的也行）；没点过就不调，免得控制台报拦截。
// 安卓上 Chromium 系的浏览器有，iPhone 上的浏览器都没有这个接口，什么也不做。
//   tap：点按钮（app.js 在整页上统一挂，不用一个个按钮去加；点会话、新会话的不振）；
//   settle：侧边栏呼出、收回滑到位，切会话时会话区左右滑到位（点标签页、在输入框上横滑翻页）；
//   press：按下语音键；live：语音连上讯飞、可以说了（短短两下）；end：语音结束、状态卡片收起
// 设置里「振动反馈」是账号级的开关（服务器 users.vibrate，默认开），sessions.js 取到设置后经 setBuzz 告诉这里；游客、取到之前照样振
// 时长：手机的振动马达要转起来才感觉得到，十几毫秒以下的一下几乎感觉不到（在安卓 Chrome 上试过：8、12 毫秒的没感觉，15、20 的弱）。
// 点按钮最频繁，比滑到位轻一档；语音的按下、收起比中间连上的两下轻一点
const BUZZ = { tap: 25, settle: 35, press: 25, live: [40, 70, 40], end: 25 };
export const canBuzz = typeof navigator.vibrate === 'function';
let buzzOn = true;
export const setBuzz = on => { buzzOn = on; };
export function buzz(kind = 'tap') {
  if (!buzzOn || !canBuzz || navigator.userActivation?.hasBeenActive === false) return;
  navigator.vibrate(BUZZ[kind]);
}

// 每台设备开了哪些标签、各种开关只记在自己的浏览器里；隐私模式等拿不到存储时就不记
export const store = {
  get(key, fallback) {
    try { return JSON.parse(localStorage.getItem(key)) ?? fallback; } catch { return fallback; }
  },
  set(key, value) {
    try { localStorage.setItem(key, JSON.stringify(value)); } catch {}
  },
};

// 存取统一走这两个：读出来的值直接就是响应式的，之后改了自动写回去
export function persistRef(key, fallback) {
  const r = ref(store.get(key, fallback));
  watch(r, v => store.set(key, v));
  return r;
}
// migrate 用来把旧格式的存档改写成现在的样子（读一次，之后就按新格式存）；
// 存档里没有的项（值是 undefined）不覆盖默认值
export function persistReactive(key, defaults, migrate) {
  const saved = store.get(key, {}) || {};
  const o = reactive({ ...defaults });
  for (const [k, v] of Object.entries(migrate ? migrate(saved) : saved)) {
    if (v !== undefined) o[k] = v;
  }
  watch(o, v => store.set(key, { ...v }));
  return o;
}

// 手机、平板这类没有悬停的设备：菜单和工具预览改成点一下展开
export const touch = matchMedia('(hover: none), (pointer: coarse)').matches;
// iPhone、iPad：Safari 长按不发右键事件（长按归系统选字），手机上弹菜单只能靠双击；
// 安卓长按会发右键事件，双击留给浏览器选字（见 menu.js 的 on）。新 iPad 的 Safari 报成 Mac，靠多点触控认出来
export const ios = /iPad|iPhone|iPod/.test(navigator.userAgent) || (navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1);

// 复制到剪贴板。局域网是 http，不是安全上下文，navigator.clipboard 根本拿不到，
// 所以一定要留着 execCommand 这条老路（它不挑上下文）
export async function copyText(text) {
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch { /* 没权限或不是安全上下文，走下面 */ }
  const ta = document.createElement('textarea');
  ta.value = text;
  ta.setAttribute('readonly', '');
  ta.style.cssText = 'position:fixed;top:0;left:0;opacity:0;pointer-events:none';
  document.body.appendChild(ta);
  ta.select();
  ta.setSelectionRange(0, ta.value.length);   // iOS 上不加这句选不中
  let ok = false;
  try { ok = document.execCommand('copy'); } catch { ok = false; }
  ta.remove();
  return ok;
}

export const fileName = p => p.split('/').pop();
// 文件大小写给人看（和 server.size_text 一样的写法）
export const fileSize = n => (n >= 1 << 20 ? `${(n / (1 << 20)).toFixed(1)} MB` : n >= 1024 ? `${(n / 1024).toFixed(1)} KB` : `${n} 字节`);
// 看板地方小，模型名只留简称：claude-opus-5 → opus-5，末尾的日期版本号也去掉（完整名字在悬停说明里）
export const shortModel = m => (m || '').replace(/^claude-/, '').replace(/-\d{8}$/, '');
// 模型编号写成给人看的名字（气泡头部写是哪个模型回的）：claude-opus-5-5 → Opus 5.5，gpt-6.1-sol-fast → GPT-6.1 Sol 快速，
// 和模型下拉里的写法一致；[1m] 这类后缀、末尾的日期去掉。认不出的照原样写编号，不猜；
// 没有模型（CLI 自己写的 <synthetic> 提示）照旧写 Claude
// DeepSeek 空闲时段的调用，服务器给的模型名后面接着 @offpeak（按时段计价，见服务器 peak.py）。模型名里不写峰谷，
// 气泡上的「峰」「谷」写在花费左边、悬停才显示（item-row.js 的 peakMark）
export const OFFPEAK = '@offpeak';
export function modelName(m, { compactGpt = false } = {}) {
  const id = (m || '').replace(OFFPEAK, '').replace(/\[.*\]$/, '');
  if (!id || id === '<synthetic>') return 'Claude';
  const cap = s => s[0].toUpperCase() + s.slice(1);
  // Amazon Quick 订阅的档位：上游只给 smart、fast 这样的档位名，不报具体是哪个 Claude，claude-quick-smart → Quick Smart
  let x = id.match(/^claude-quick-([a-z]+)$/);
  if (x) return `Quick ${cap(x[1])}`;
  x = id.match(/^claude-([a-z]+)-(\d+)(?:-(\d{1,2}))?(?:-\d{8})?$/);
  if (x) return `${cap(x[1])} ${x[2]}${x[3] ? '.' + x[3] : ''}`;
  x = id.match(/^gpt-(\d+(?:\.\d+)?)-([a-z]+)(-fast)?$/);
  if (x) return compactGpt ? `${cap(x[2])} ${x[1]}${x[3] ? ' Fast' : ''}` : `GPT-${x[1]} ${cap(x[2])}${x[3] ? ' 快速' : ''}`;
  x = id.match(/^deepseek-([a-z0-9.-]+)$/);
  if (x) return `DeepSeek ${x[1].split('-').map(cap).join(' ')}`;
  x = id.match(/^glm-([0-9.]+)(?:-([a-z]+))?$/);   // 智谱：glm-5.3 → GLM-5.3，glm-5.3-flash → GLM-5.3 Flash
  if (x) return `GLM-${x[1]}${x[2] ? ' ' + cap(x[2]) : ''}`;
  x = id.match(/^gemini-([0-9.]+)-([a-z-]+)$/);   // Gemini（经某个中转站接入）：gemini-4-argon → Gemini 4 Argon
  if (x) return `Gemini ${x[1]} ${x[2].split('-').map(cap).join(' ')}`;
  return id;
}
// 模型是哪一家的：gpt、deepseek、glm（智谱）、gemini，其余都算 claude（同服务器 instance.model_family）。号只能用自家的模型
export const modelFamily = m => (/^gpt-/.test(m || '') ? 'gpt' : /^deepseek-/.test(m || '') ? 'deepseek' : /^glm-/.test(m || '') ? 'glm'
  : /^gemini-/.test(m || '') ? 'gemini' : 'claude');
// 气泡头部的模型名用什么样式：按模型编号标记推荐样式，不改变账号的默认模型。
// Opus 5.5、Fable 5.2（最强的模型，贵但不是性价比低）、DeepSeek Flash（这家只接了它）、Gemini 4 Argon（用户要用的三个模型之一）、
// Quick Smart（Amazon Quick 订阅的默认档位）照常写；GPT-6 Astra 和 GPT-6.2 Astra 加粗；
// 其余的（含认不出的编号）都是不推荐的，黄色加粗；CLI 自己写的提示不是模型请求，不标
export function modelTier(m) {
  const id = (m || '').replace(OFFPEAK, '').replace(/\[.*\]$/, '');
  if (!id || id === '<synthetic>' || ['claude-opus-5-5', 'claude-fable-5-2', 'deepseek-flash', 'glm-5.4', 'gemini-4-argon', 'claude-quick-smart'].includes(id)) return '';
  return ['gpt-6-astra', 'gpt-6.2-astra'].includes(id) ? 'model-gpt' : 'model-warn';
}
// 记录里的时间：当天的只写时分秒，不是当天的前面写上日期（不是今年的再加年份），不然旧会话看着像今天发生的
const sameDay = (a, b) => a.toDateString() === b.toDateString();
const dateOf = d => `${d.getFullYear() === new Date().getFullYear() ? '' : d.getFullYear() + '年'}${d.getMonth() + 1}月${d.getDate()}日`;
const timeOf = d => d.toLocaleTimeString('zh-CN', { hour12: false });
export const clock = t => { const d = new Date(t); return sameDay(d, new Date()) ? timeOf(d) : `${dateOf(d)} ${timeOf(d)}`; };
// 一段起止时间：止和起是同一天就只写止的时分秒
export const clockSpan = (from, to) => {
  const a = new Date(from), b = new Date(to);
  return `${clock(from)}–${sameDay(a, b) ? timeOf(b) : clock(to)}`;
};
export const kilo = n => (n >= 1e6 ? (n / 1e6).toFixed(1) + 'M' : n >= 1e3 ? (n / 1e3).toFixed(1) + 'k' : String(n));
// 不留小数的 k（底下那排的上下文小标签用）：一千以上一律写多少 k，一百万写 1000k
export const kiloInt = n => (n >= 1e3 ? Math.round(n / 1e3) + 'k' : String(n));
export const ago = s => {
  const m = Math.round((Date.now() / 1000 - s) / 60);
  return m < 1 ? '刚刚' : m < 60 ? `${m} 分钟前` : m < 1440 ? `${Math.round(m / 60)} 小时前` : `${Math.round(m / 1440)} 天前`;
};
// 一段时长（秒）只写最大的一个单位（侧边栏的时间）：1y、2mo、3d、5h、12m，不到一分钟写 <1m；
// 一年按 365 天、一个月按 30 天，零头舍掉。侧边栏的「多久以前」和手机账号卡片的「多久后重置」共用
const SHORT_UNITS = [[31536000, 'y'], [2592000, 'mo'], [86400, 'd'], [3600, 'h'], [60, 'm']];
export const shortSpan = s => {
  for (const [n, u] of SHORT_UNITS) if (s >= n) return `${Math.floor(s / n)}${u}`;
  return '<1m';
};


// 同一件事一帧只做一次（滚动事件一帧能来好几个）
const frames = new Map();
export const frameOnce = fn =>
  frames.get(fn) || frames.set(fn, requestAnimationFrame(() => { frames.delete(fn); fn(); }));
