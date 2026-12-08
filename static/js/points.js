// 花费：单价、账本、余额在服务器上都按「点」存，界面上一律换成人民币写（FEN 换成分，yuan 再写成元）。气泡头部写这次请求花了几分，
// 各处会话标题前写这个会话一共花了几分；写的都是余额实际扣掉的钱，免费、折扣免掉的和预定付掉的在悬停的分项卡片里（见下面的 callCharge、vSplit）。
// 不写成 5 小时额度的百分之几：关掉计费标记时，同样的 token 只扣一半 5 小时额度，周额度却照扣，
// 点数和 5 小时额度对不上。
// 单价是服务器 points_rates.json 里的（取配置时拿到）：各模型每百万 token 算几个点，输入、缓存写入、缓存命中、
// 输出各一个。表里没有的模型（还没拟合过）不算花费
const { reactive, ref, watch } = Vue;
import { me } from './util.js';

// 1 点 = 5 分：1000 点兑 50 元。换汇率只改这里
export const FEN = 5;
// 界面上的花费、余额一律写成元（只在前端换算）：有效数字和原来写分时一样，
// 原来分留一位小数，元就留三位（1.6 分写成 0.016 元）。名字照旧叫 fen，各处的门槛（不到 0.05 分不写）也照旧按分算
// d 是小数位：侧边栏的会话花费、工作过程标题栏的总价只留到分（d = 2）
export const yuan = (fenAmount, d = 3) => `${(fenAmount / 100).toFixed(d)}元`;
export const fen = (points, d = 3) => yuan(points * FEN, d);
// 对话里的回复（气泡头、收成一行的一步、工作过程标题栏）把「元」写成符号放在数后面：0.03¥，别处照旧写元
export const fenSign = (points, d = 3) => `${(points * FEN / 100).toFixed(d)}¥`;

const rates = reactive({});
// 单价换了就加一：对话行有 v-memo，不带上它的话单价到了也不重画
export const pointsVer = ref(0);
export function setRates(r) {
  for (const k of Object.keys(rates)) delete rates[k];
  Object.assign(rates, r || {});
  pointsVer.value++;
}

// 模型名后面可能带日期或 [1m]：取最长的前缀匹配。号自己有一套价的（中转号，服务器 rates.billing_model）先查「模型@account=号」。
// 返回用的是单价表里哪一条，价目表要靠它认出号自己的价、把同一条价的几个号并成一行
// 号自己配了价的（单价表里有「…@account=号」的行），回包里不管是哪个模型都只查这个号的价：没有就是没有单价，
// 不按同名模型退回订阅号的单价（同服务器 rates.billing_model：这种号的回包里可能出现别的模型名）
const ownPriced = account => !!account && Object.keys(rates).some(k => k.endsWith(`@account=${account}`));
// 号自己的价只在「…@account=这个号」的行里找，模型名取最长前缀，前缀后面必须正好是结尾或「-」「[」：
// 中转站回包常接着自己的后缀（foo-1-high、日期），整串对不上也要查得到；不认 foo-1x，也不拿别的号的价（同服务器 rates._edge）
const edge = (name, key) => name.startsWith(key) && (name.length === key.length || '-['.includes(name[key.length]));
function ownKey(bare, account) {
  const tail = `@account=${account}`;
  return Object.keys(rates).filter(k => k.endsWith(tail) && !k.slice(0, -tail.length).includes('@account=')
    && edge(bare, k.slice(0, -tail.length))).sort((a, b) => b.length - a.length)[0] || null;
}
export function rateKey(model, account) {
  const name = model || '';
  const at = name.indexOf('@account=');
  if (at >= 0) return ownKey(name.slice(0, at), name.slice(at + '@account='.length));   // 服务器给的汇总按「模型@account=号」分
  if (ownPriced(account)) return ownKey(name.split('[')[0], account);
  return Object.keys(rates).filter(k => name.startsWith(k) && !k.includes('@account='))
    .sort((a, b) => b.length - a.length)[0] || null;
}
function rateOf(model, account) {
  const k = rateKey(model, account);
  return k ? rates[k] : null;
}
// 长上下文分档（同服务器 rates.tiered，某个中转站的 GPT-6 Astra）：一次调用的完整输入（未命中 + 缓存写入 + 缓存命中）
// 超过门槛 over，这一整笔都按长档（long_in 这样的键）的单价算；旧后端不给 over 就照旧
const TIER_KEYS = ['in', 'cw', 'cr', 'out', 'cw1h'];
function tiered(r, use) {
  if (!r || r.over == null || !use || (use.in || 0) + (use.cw || 0) + (use.cr || 0) <= r.over) return r;
  return { ...r, ...Object.fromEntries(TIER_KEYS.filter(k => r['long_' + k] != null).map(k => [k, r['long_' + k]])) };
}

// 价目表（账号卡片底栏的「价目表」，app.js 的 priceRows）：
// 「一次请求」把真实 Opus 5.5 调用的平均构成套到各家单价上比较（约 8 万次调用，
// 平均缓存写入 7600、缓存命中 28 万、输出 1232 token，输入少到可以不计）
export const AVG_CALL = { in: 0, cw: 7600, cr: 280000, out: 1232 };
// 每百万 token 合几元（{in, cw, cr, out}）：价目表按此刻已生效的调价报价；基础单价不动，免得气泡、账本重复乘。
export function yuanRate(model, account, t = Date.now() / 1000) {
  const r = rateOf(model, account), factor = priceStep(account, t, model || '');   // 调价按号和模型筛（instance.price_step）
  return r ? Object.fromEntries(['in', 'cw', 'cr', 'out'].map(k => [k, r[k] * FEN / 100 * factor])) : null;
}

function missingHourRate(use, model, account, r) {
  const tagged = (model || '').includes('@account=') || ownPriced(account);   // 号自己的价（含按前缀查到的）
  return tagged && use?.cw1h && r?.cw1h == null && !r?.estimate_only;
}

// 一次请求花了几点：use 是 {in, cw, cr, out}；这个模型没有单价就是 null
export function callPoints(use, model, account, mid) {
  const r = tiered(rateOf(model, account), use);
  if (use && !r) {
    // 模型没有单价，但平台实扣到了：照实扣写；实扣没到就是 null，气泡上写「单价未知 · 等实扣」（callUnpriced）
    if ('charge_yuan' in use) return use.charge_yuan * (100 / FEN);
    const actual = callPrices.get(mid);
    if (actual && actual.account === account && !actual.estimated && actual.yuan != null) return actual.yuan * (100 / FEN);
  }
  if (!use || !r) return null;
  if ('charge_yuan' in use && r.yuan) return use.charge_yuan * r.yuan;
  const actual = callPrices.get(mid);
  if (actual?.remote && actual.account === account && actual.yuan != null) return actual.yuan * (100 / FEN);
  if (r.estimate_only && actual && actual.account === account && !actual.estimated && actual.yuan != null) return actual.yuan * (100 / FEN);
  if (missingHourRate(use, model, account, r)) return null;
  return (use.in * r.in + use.cw * r.cw + use.cr * r.cr + use.out * r.out
    + (use.cw1h || 0) * (r.cw1h || 0)) / 1e6;
}

const callPrices = reactive(new Map());
export function setCallPrices(prices) {
  let changed = false;
  for (const [mid, value] of Object.entries(prices || {})) {
    const old = callPrices.get(mid);
    if (!old || old.account !== value.account || old.estimated !== value.estimated || old.yuan !== value.yuan || old.remote !== value.remote || old.error !== value.error) {
      callPrices.set(mid, value); changed = true;
    }
  }
  if (changed) pointsVer.value++;
}
export function callEstimated(use, model, account, mid) {
  const value = callPrices.get(mid);
  if (value?.remote && value.account === account) return value.estimated || value.yuan == null;
  if (!rateOf(model, account)?.estimate_only) return false;
  if (use && 'estimated_calls' in use) return use.estimated_calls > 0;
  return !value || value.account !== account || value.estimated || value.yuan == null;
}
// 号的单价表里没有这个模型、平台实扣也还没到：先不收钱，气泡上写「单价未知 · 等实扣」，到了换成实扣
export function callUnpriced(use, model, account, mid) {
  return !!use && ownPriced(account) && !rateOf(model, account) && callPoints(use, model, account, mid) == null;
}
// 还有单价未知、等实扣的（服务器 use.unpriced_calls）也算预估：总数里少了这几次
const spentEstimated = spent => Object.values(spent || {}).some(use => use.estimated_calls > 0 || use.unpriced_calls > 0);

// 气泡头部：几分
export const callText = (use, model) => {
  const p = callPoints(use, model);
  return p == null ? '' : fen(p);
};

// 悬停显示的几项里，某一项单独花了几分：part 是这一项含的 {in / cw / cr / out: token 数}，各按各的单价算再相加
// （界面上的「缓存写入」含输入，见 item-row.js 的 useParts）；这个模型没有单价就是空的。限时特惠不改单价，这里不打折
export const partPoints = (part, model, account) => {
  const r = rateOf(model, account);
  // 平台只给总扣费，没有各项金额；不把估算拆分伪装成平台实扣。
  if (r?.estimate_only) return null;
  if (missingHourRate(part, model, account, r)) return null;
  return r ? Object.entries(part).reduce((s, [k, n]) => s + (n || 0) * (r[k] || 0), 0) / 1e6 : null;
};
export const partText = (part, model) => {
  const p = partPoints(part, model);
  return p == null ? '' : fen(p);
};

// 会话标题前：spent 是服务器给的 {模型: {in, cw, cr, out}}（主会话加子代理），只加有单价的模型
export function spentPoints(spent) {
  let sum = 0, any = false;
  for (const [model, use] of Object.entries(spent || {})) {
    const p = callPoints(use, model);
    if (p != null) { sum += p; any = true; }
  }
  return any ? sum : null;
}
export function spentText(spent) {
  const p = spentPoints(spent);
  return p == null ? '' : fen(p) + (spentEstimated(spent) ? ' 预估' : '');
}

// 每条回复是哪个号发的（回复编号 → 号）：各标签页的快照带来，服务器按 api_calls.jsonl 认，
// 网页对话还没记进去的按驱动它的 CLI 认。回复编号全局唯一，放一处就行。
// 气泡详情里写出号名；限量号（见 users.py，名单在 me.paid）发的，点数用对位色写，免费号的用主题色
const callAccounts = reactive(new Map());
export function setCallAccounts(calls) {
  let changed = false;
  for (const [mid, acc] of Object.entries(calls || {})) {
    if (callAccounts.get(mid) !== acc) { callAccounts.set(mid, acc); changed = true; }
  }
  if (changed) pointsVer.value++;   // 对话行有 v-memo，加一才会重画
}
export const accountOf = mid => (mid && callAccounts.get(mid)) || '';
// ts 是这次调用的时间：免费号改成限量号（me.paidSince，号 → unix 秒）以前发的，照旧算免费号的，和账本一致
// 会话记录里的时间字符串 → unix 秒，没有就是 null；callCharge 只解析一次，下面几项都拿它用
const tsSec = ts => (ts ? Date.parse(ts) / 1000 : null);
const paidAt = (a, t) => {
  if (!a || !me.paid.includes(a)) return false;
  const since = me.paidSince?.[a];
  return !since || t == null || t >= since;
};
export const isPaid = (mid, ts) => paidAt(accountOf(mid), tsSec(ts));
watch(() => [me.paid, me.paidSince, me.promo, me.autoPromo, me.priceSteps], () => pointsVer.value++);   // 限量号名单、特惠取到得晚，到了要重画

// 限时特惠（服务器 instance.PROMO，me.promo 是 号 → [{from, until, factor, label}]，一个号可以有好几段；旧服务器给的是单独一条）：
// 特惠时段里在这个号上的花费照单价算，只有 factor 那几成进账本（红的，有预定就由预定付），其余免掉（绿的），和账本一致。
// t 是 unix 秒；不知道时刻的按原价。几段重叠取低的
// 自动特惠（me.autoPromo 是 号 → {factor, label, windows: [[开始, 结束, 收几成, 标签]]}，服务器 reserve.auto_promo_view）也算，两个都在取低的；
// 分段的特惠每个时段折扣可以不一样，按时段自己的算，旧服务器的时段只有开始、结束，用外面那层 factor、label
const autoAt = (acc, t) => {
  const a = me.autoPromo?.[acc];
  return (a?.windows || []).filter(([x, y]) => x <= t && t < y)
    .map(([, y, k, label]) => ({ until: y, factor: k ?? a.factor, label: label ?? a.label }))
    .reduce((best, w) => (!best || w.factor < best.factor ? w : best), null);
};
const fixedAt = (acc, t) => [].concat(me.promo?.[acc] || []).filter(p => p.from <= t && t < p.until)
  .reduce((best, p) => (!best || p.factor < best.factor ? p : best), null);
// 反重力号的调用按模型归到额度池（服务器 agy_pool.call_account），号主可以给两个池各定折扣（池键「号#gemini」「号#other」）：
// me.promo 里有这个池键就按池找（服务器已把号名的限时特惠并进去），没有照旧按号名。自动特惠只按号名
const poolOf = model => {
  const m = String(model || '').split('@account=')[0].toLowerCase();
  return m.startsWith('gemini-') ? 'gemini' : /^(claude-|gpt-)/.test(m) ? 'other' : null;
};
const poolKey = (acc, pool) => { const k = acc && pool && `${acc}#${pool}`; return k && me.promo?.[k] ? k : acc; };
// 「号#池」是账号卡片里反重力号拆开的那一颗（app.js 的 agySplit）：按池找，池没单独定折扣的落回号名；只给号名照旧
export const promoKey = name => { const [acc, pool] = String(name || '').split('#'); return pool ? poolKey(acc, pool) : name; };
export function promoFactor(acc, t) {
  if (!acc || t == null) return 1;
  const p = fixedAt(acc, t), a = autoAt(acc.split('#')[0], t);
  const f = p ? p.factor : 1;
  return a ? Math.min(f, a.factor) : f;
}
// 这次调用按原价的几成收（ts 是会话记录里的时间字符串）
export const promoOf = (mid, ts) => promoFactor(accountOf(mid), tsSec(ts));
// 这个号此刻在特惠里就给标签上写的字和截止时刻（选号的地方挂「特惠 1折」「特惠半价」），不在就是 null；
// 手写的和自动的同时在，按折扣低的那个写
export function promoTag(name) {
  const now = Date.now() / 1000;
  // 拆开的那一颗（「号#池」）只挂自己那个池的折扣；只给号名时，两个池各定了折扣就按低的那个池挂
  const keys = name?.includes('#') ? [promoKey(name)]
    : name && ['gemini', 'other'].some(p => me.promo?.[`${name}#${p}`]) ? ['gemini', 'other'].map(p => poolKey(name, p)) : [name];
  const acc = keys.reduce((x, y) => (promoFactor(y, now) < promoFactor(x, now) ? y : x)), f = promoFactor(acc, now);
  if (f === 1) return null;
  const p = fixedAt(acc, now), fixed = p && p.factor === f, a = autoAt(acc.split('#')[0], now);
  const label = fixed ? p.label : a.label, until = fixed ? p.until : a.until;
  const d = new Date(until * 1000), pad = n => String(n).padStart(2, '0');
  // badge：账号卡片里的特惠价签（窄屏放不下时是号名右上角的角标），按折扣写「50% OFF」
  return { label, badge: `${Math.round((1 - f) * 100)}% OFF`, title: `限时特惠：该账号按原价的 ${f * 10} 成收费，${d.getMonth() + 1}/${d.getDate()} ${pad(d.getHours())}:${pad(d.getMinutes())} 截止` };
}

// 限量号的调用里由预定付了的各有几成（回复编号 → 0～1，服务器 reserve.frac 给的，标签页快照带来）。
// 这一份不再扣钱，界面上写成蓝的（和额度血条上自己预定的蓝同一个意思）。
// 调用记下后几秒服务器才把它分给预定，所以刚发出的那次先是红的，过一会儿变蓝
const callCovered = reactive(new Map());
export function setCallCovered(covered) {
  let changed = false;
  for (const [mid, f] of Object.entries(covered || {})) {
    if (callCovered.get(mid) !== f) { callCovered.set(mid, f); changed = true; }
  }
  if (changed) pointsVer.value++;
}
export const coveredOf = mid => (mid && callCovered.get(mid)) || 0;

// 特惠结算时记下的免了几成（回复编号 → 0～1，服务器 reserve.recorded_free 给的）：绿条不够时免得比折扣少，用完了就不免。
// 没记的（会话所属用户没有预定、不用结算的，只能花绿条，绿条总是够）按折扣算；旧后端不给这张表，也是按折扣算
const callFree = reactive(new Map());
export function setCallFree(free) {
  let changed = false;
  for (const [mid, f] of Object.entries(free || {})) {
    if (callFree.get(mid) !== f) { callFree.set(mid, f); changed = true; }
  }
  if (changed) pointsVer.value++;
}
const freeAt = (mid, a, t) => (mid && callFree.has(mid) ? callFree.get(mid) : 1 - promoFactor(a, t));
export const freeOf = (mid, ts) => freeAt(mid, accountOf(mid), tsSec(ts));

// 按时间生效的调价（服务器 instance.PRICE_STEPS，me.priceSteps 是 [{since unix 秒, factor, accounts 正则[, models 正则]}]，旧后端不给）：
// since 以后在号名开头对得上 accounts、模型名开头对得上 models（不写就是 claude）的调用，进账本的那份乘 factor，几段都对得上就连乘，
// 和账本 users._charge_rows（instance.price_step）一致。models 用于在同一账号混用多模型族时按模型匹配调价。
// 调用处没给模型（model 是 undefined）时照老样子只乘没写 models 的那几段（cc 号上本来只有 Claude 模型）。t 是 unix 秒
// 每条气泡每次重画都要问：正则只在服务器换了一份 priceSteps 时编译一次，号对得上哪几段按号记住
let stepSrc = null, stepRes = [], stepsByAcc = new Map();
function stepsOf(acc) {
  const src = me.priceSteps || null;
  if (src !== stepSrc) {
    stepSrc = src;
    stepRes = (src || []).map(s => ({ since: s.since, factor: s.factor, re: new RegExp(`^(?:${s.accounts})`),
                                     mre: new RegExp(`^(?:${s.models || 'claude'})`), own: !!s.models }));
    stepsByAcc = new Map();
  }
  let hit = stepsByAcc.get(acc);
  if (!hit) stepsByAcc.set(acc, hit = stepRes.filter(s => s.re.test(acc)));
  return hit;
}
export function priceStep(acc, t, model) {
  if (!acc || t == null || Number.isNaN(t)) return 1;
  const ok = model === undefined ? s => !s.own : s => s.mre.test(model || '');
  return stepsOf(acc).reduce((k, s) => (t >= s.since && ok(s) ? k * s.factor : k), 1);
}

// 界面上直接写出来的花费只能是余额实际扣掉的钱：限量号照常扣钱的和由预定付掉的合成一个数
// （预定只对号主开放、用来给自己的号留额度，下单时已经从余额扣过），免费号、特惠和号主折扣免掉的不算进去；
// 这几项各是多少放进悬停（手机上点一下）立刻浮出的分项卡片（vSplit）。账本照旧由后端分三段算，这里只改怎么显示。
// 一次调用：p0 是照单价的全价（点），返回 {pay 实扣, red 照常扣钱, blue 由预定付掉, free 免掉的, why 免掉的是什么}
export function callCharge(p0, mid, ts, model) {   // model：这次调用计价用的模型名，调价按它筛（agy 号的 Gemini 新价）
  const remote = callPrices.get(mid);
  if (remote?.remote) return { pay: p0, red: p0, blue: 0, free: 0, remote: p0, error: remote.error, why: '远端结算，本地不重复扣费' };
  const acc = accountOf(mid), t = tsSec(ts);   // 号和时刻只取一次，限量号、调价、特惠都拿它用
  if (!paidAt(acc, t)) return { pay: 0, red: 0, blue: 0, free: p0, why: acc ? '免费号，不扣钱' : '没有账号记录，不扣钱' };
  const p1 = p0 * priceStep(acc, t, model);   // 调价以后的全价，免掉的照它算
  const p = p1 * (1 - freeAt(mid, poolKey(acc, poolOf(model)), t)), f = coveredOf(mid);   // 反重力号按池找号主折扣
  return { pay: p, red: p * (1 - f), blue: p * f, free: p1 - p, why: '特惠或折扣免掉' };
}
// 分项卡片的内容（SplitPop 照它排版）：{ full 按单价全价, rows 各项 [{label, value, free}], notes 出错说明 }，
// 一项一行，不到 0.05 分的不写；有免掉的才写全价，写在最上面、底下各项加起来对得上。一项都没有、也没有说明就是 null（不弹卡片）。
// 气泡头上的再由 item-row.js 补上 usage（缓存写入、命中、输出各多少 token、按单价各几分）和 meta（账号、峰谷）。
// full 给 null 就不写全价（余额看板那种按花钱算的，下单付的预定不是调用的全价）；blueLabel 换掉「由预定付掉」的说法
export function chargeSplit(c, fmt = fen, blueLabel = '由预定付掉') {
  const rows = [['照常扣钱', Math.max(0, c.red - (c.remote || 0))], ['远端费用，本地不重复扣费', c.remote || 0], [blueLabel, c.blue], [c.why, c.free, true]]
    .filter(([, p]) => p * FEN >= 0.05).map(([label, p, free]) => ({ label, value: fmt(p), free: !!free }));
  const full = c.full === undefined ? c.pay + c.free : c.full;
  const notes = c.error ? String(c.error).split('\n').filter(Boolean) : [];
  if (!rows.length && !notes.length) return null;
  return { full: full != null && c.free * FEN >= 0.05 ? fmt(full) : '', rows, notes };
}

// 分项卡片：v-split="chargeSplit 给的内容"，有鼠标的设备悬停立刻浮出，手机上点一下浮出、再点或点别处收起（点到的这下不再交给外面，
// 免得别的一点就有动作的行抢走）。不用 title（停一会儿才冒，界面上不用）。
// v-split.hover：只在有鼠标时悬停浮出，触屏上点它不弹卡片、照常交给外面（侧边栏会话卡片上的花费，用户要求手机上点哪儿都是进会话）。
// 卡片只有一张，由 index.html 最底下的 <split-pop> 画、position: fixed，不会被侧边栏、表格这些会裁剪的容器挡住。
// 卡片开着时数字挂 .split-open（数字左边的小三角转向，告诉人卡片是它的）
export const splitPop = reactive({ card: null, x: 0, top: 0, bottom: 0 });
const canHover = matchMedia('(hover: hover)').matches;
let popEl = null, hideTimer = 0;
function popAt(el) {
  clearTimeout(hideTimer);
  const r = el.getBoundingClientRect();
  if (popEl && popEl !== el) popEl.classList.remove('split-open');
  el.classList.add('split-open');
  Object.assign(splitPop, { card: el._split, x: r.left + r.width / 2, top: r.top, bottom: r.bottom });
  popEl = el;
}
function popHide() {
  clearTimeout(hideTimer);
  popEl?.classList.remove('split-open');
  splitPop.card = null; popEl = null;
}
// 鼠标从一个花费挪到挨着的另一个（工作过程那一列）：晚一点再收，下一个接上的话卡片不收不弹、直接挪过去换内容
const popLeave = () => { clearTimeout(hideTimer); hideTimer = setTimeout(popHide, 90); };
document.addEventListener('click', e => { if (popEl && !popEl.contains(e.target)) popHide(); }, true);
addEventListener('scroll', () => popEl && popHide(), true);   // 卡片是按数字当时的位置放的，一滚就对不上了
export const vSplit = {
  mounted(el, { value, modifiers }) {
    el._split = value;
    el.addEventListener('mouseenter', () => { if (canHover && el._split) popAt(el); });
    el.addEventListener('mouseleave', () => { if (canHover && popEl === el) popLeave(); });
    el.addEventListener('click', e => {
      if (canHover || modifiers.hover || !el._split) return;
      e.stopPropagation();
      if (popEl === el) popHide(); else popAt(el);
    });
  },
  updated(el, { value }) {
    el._split = value;
    if (popEl === el) value ? (splitPop.card = value) : popHide();
  },
  beforeUnmount(el) { if (popEl === el) popHide(); },
};

// 分项卡片本身（index.html 底下一张）。排成几段，段与段之间一道细线：
// 最上面「按单价全价」（有免掉的才有），下面各项名目靠左、金额靠右，免掉的那项灰一点；
// 气泡头上的再接一段「用量」（缓存写入、命中、输出：token 数和按单价的几分各一列），最后一行灰字写账号、峰谷，出错说明写在最底下。
// 动画：出现时从数字那边轻轻放大淡入，收起时缩回去淡出；开着时换了内容（挪到别的花费、数变了）卡片尺寸平滑过渡、内容淡入，位置也滑过去。
// 放在数字上面，上面放不下才放下面；左右按量出来的宽度往里挪，不顶出窗口
const POP_GAP = 8, POP_EDGE = 8;
export const SplitPop = {
  data: () => ({ pop: splitPop, last: null, ver: 0, sig: '', w: 0, h: 0 }),
  computed: {
    // 有内容的几段，按顺序：主会话和分身子会话各多少（侧边栏主会话那行才有，SpentPts 的 kids）、全价、扣费各项、用量、账号峰谷、出错说明
    secs() {
      const c = this.last;
      if (!c) return [];
      return [c.parts?.length && 'parts', c.full && 'full', c.rows.length && 'rows', c.usage?.length && 'usage', c.meta?.length && 'meta', c.notes.length && 'notes'].filter(Boolean);
    },
    below() { return this.h > 0 && this.pop.top - POP_GAP - this.h < POP_EDGE && this.pop.bottom + POP_GAP + this.h <= innerHeight - POP_EDGE; },
    style() {
      const half = (this.w || 240) / 2;
      const x = Math.min(Math.max(this.pop.x, half + POP_EDGE), innerWidth - half - POP_EDGE);
      return { left: `${x}px`, top: `${this.below ? this.pop.bottom + POP_GAP : this.pop.top - POP_GAP}px` };
    },
  },
  watch: {
    'pop.card': {
      // 换内容之前先量一下旧尺寸（flush: 'pre'），换完再量新的、从旧尺寸过渡过去
      handler(card) {
        if (!card) return;
        const sig = JSON.stringify(card);
        if (sig === this.sig) return;
        const box = this.$refs.box, old = this.last && box ? box.getBoundingClientRect() : null;
        this.sig = sig; this.last = card;
        if (old) this.ver++;   // 开着时换了内容：换一把 key，新内容淡入
        this.$nextTick(() => this.measure(old));
      },
      flush: 'pre',
    },
  },
  methods: {
    measure(old) {
      const box = this.$refs.box;
      if (!box) return;
      box.getAnimations?.().forEach(a => a.id === 'sp-size' && a.cancel());
      const r = box.getBoundingClientRect();
      this.w = r.width; this.h = r.height;
      if (!old || matchMedia('(prefers-reduced-motion: reduce)').matches) return;
      if (Math.abs(old.width - r.width) < 1 && Math.abs(old.height - r.height) < 1) return;
      const a = box.animate([{ width: `${old.width}px`, height: `${old.height}px` }, { width: `${r.width}px`, height: `${r.height}px` }],
        { duration: 180, easing: 'cubic-bezier(0.2, 0.8, 0.2, 1)' });
      a.id = 'sp-size';
    },
    // 收起的动画播完：下次弹出是新的一张，不从这次的尺寸过渡
    gone() { if (!this.pop.card) { this.last = null; this.sig = ''; } },
    zeroLead,
  },
  // 整张卡片是一个三列的网格（名目、token 数、金额），各段的金额都落在最右那一列、右边对齐；扣费那几行没有 token 数，名目占前两列。
  // 段与段之间一道细线（.sp-hr），只画在两段中间
  template: `<Transition name="sp" @after-leave="gone"><div v-if="pop.card && last" ref="box" class="split-pop" :class="{ below }" :style="style">
    <div class="sp-body" :key="ver"><template v-for="(s, k) in secs" :key="s"><i v-if="k" class="sp-hr"></i>
      <template v-if="s === 'full'"><span class="sp-k sp-wide sp-dim">按单价全价</span><span class="sp-v sp-dim"><i
        class="pts-zero">{{ zeroLead(last.full)[0] }}</i>{{ zeroLead(last.full)[1] }}</span></template>
      <template v-else-if="s === 'parts'"><template v-for="r in last.parts" :key="r.label"><span class="sp-k sp-wide">{{ r.label }}</span><span
        class="sp-v sp-pay"><i class="pts-zero">{{ zeroLead(r.value)[0] }}</i>{{ zeroLead(r.value)[1] }}</span></template></template>
      <template v-else-if="s === 'rows'"><template v-for="r in last.rows" :key="r.label"><span class="sp-k sp-wide" :class="{ 'sp-dim': r.free }">{{ r.label }}</span><span
        class="sp-v" :class="r.free ? 'sp-dim' : 'sp-pay'"><i class="pts-zero">{{ zeroLead(r.value)[0] }}</i>{{ zeroLead(r.value)[1] }}</span></template></template>
      <template v-else-if="s === 'usage'"><span class="sp-title">用量 · 按单价</span><template v-for="u in last.usage" :key="u.label"><span
        class="sp-k">{{ u.label }}</span><span class="sp-n">{{ u.n }}</span><span class="sp-v sp-dim"><template v-if="u.p"><i
        class="pts-zero">{{ zeroLead(u.p)[0] }}</i>{{ zeroLead(u.p)[1] }}</template><i v-else class="pts-zero">–</i></span></template></template>
      <span v-else-if="s === 'meta'" class="sp-line sp-dim">{{ last.meta.join(' · ') }}</span>
      <template v-else><span v-for="n in last.notes" :key="n" class="sp-line sp-note">{{ n }}</span></template>
    </template></div></div></Transition>`,
};
// 按花钱算的总数（余额看板、用户管理按最近用量排序用）：r 是 {all, paid, blue, bought}，和上面 bought 那种写法加起来一样
export function spentMoney(r) {
  return Math.max(0, (spentPoints(r?.all) || 0) - (spentPoints(r?.blue) || 0)) + (r?.bought || 0);
}
// 各处会话标题前的总消耗：<spent-pts :spent="s.spent" :paid="s.spentPaid" :blue="s.spentBlue">；
// spent 是全价，paid 是其中进账本的（限量号花的、已去掉特惠和折扣免掉的），blue 是 paid 里由预定付掉的（格式都和 spent 一样）。
// 只写一个数：实扣 = paid（照常扣钱的 + 预定付掉的），三段各多少在分项卡片里（见 callCharge 上面的说明）。
// bought（点数）给了就是按花钱算（余额看板、用户管理里每个人最近 N 分钟）：预定下了单钱就花掉了，
// 这时写的是照常扣钱的 + 这段时间下单付的预定，预定付掉的那些调用不再算（钱下单时已经算过）
// stack：最近会话、标签下拉、全部会话的卡片上，数固定在标题右上角（.pts-stack 是右浮动，写在标题文字前面，标题绕着它排）
// bare：不写「元」、只留到分，只写数（简洁模式侧边栏的会话底下那行，接在几分钟前后面，省地方）；分项卡片只悬停浮出，手机上点它照常进会话
// 底下那排的花费小标签：两位有效数字，一百元以上不留小数，数后面写 ¥（和对话里气泡头一样）
export function chipYuan(points) {
  const y = points * FEN / 100;
  if (!(y >= 1e-6)) return '0¥';
  return (y >= 99.5 ? String(Math.round(y)) : y.toPrecision(2)) + '¥';
}

// 两份按模型的用量（{模型: {字段: 数}}）加在一起，返回新的一份，原来的两份不动（SpentPts 的 kids 合进自己的）
function addUse(a, b) {
  const out = {};
  for (const u of [a, b]) for (const [model, use] of Object.entries(u || {})) {
    const t = out[model] ||= {};
    for (const [key, v] of Object.entries(use || {})) t[key] = typeof v === 'number' ? (t[key] || 0) + v : t[key] || v;
  }
  return out;
}

export const SpentPts = {
  // chip：底下那排的花费小标签用，写短的（chipYuan，估的也不加记号），不挂分项卡片（点它要开自己的卡片，分项卡片会抢走这一下）
  // sign：和 bare 一起用，写成对话里那列的样子（三位小数、「¥」在数后面，fenSign），分身卡片那列用
  // noEst：不在数后面写「预估」（侧边栏那列只留数、靠右对齐）
  // kids：侧边栏主会话那行，它的分身、子会话（一层层往下）的花费之和（{spent, paid, blue}，server.kids_spend）：
  // 数写合起来的，分项卡片最上面分「主会话」「分身和子会话」两行，下面各项按合起来的算
  props: { spent: Object, paid: Object, blue: Object, bought: { type: Number, default: null }, stack: Boolean, bare: Boolean, chip: Boolean,
           sign: Boolean, noEst: Boolean, kids: Object },
  directives: { split: vSplit },
  computed: {
    t() {
      pointsVer.value;
      const k = this.kids, spent = k ? addUse(this.spent, k.spent) : this.spent, paid = k ? addUse(this.paid, k.paid) : this.paid;
      const all = spentPoints(spent), p = spentPoints(paid) || 0, b = Math.min(spentPoints(k ? addUse(this.blue, k.blue) : this.blue) || 0, p);
      const money = this.bought != null, pay = money ? p - b + this.bought : p;
      if (all == null && !pay) return null;
      let text = this.sign ? fenSign(pay, 3) : fen(pay, this.bare ? 2 : 3);
      if (this.bare && !this.sign) text = text.replace(/元$/, '');
      if (spentEstimated(spent) && !this.noEst) text += ' 预估';
      const remote = Object.values(paid || {}).reduce((n, use) => n + (use.remote_yuan || 0), 0) * (100 / FEN);
      let split = chargeSplit({ red: p - b, remote, blue: money ? this.bought : b, free: Math.max(0, (all || 0) - p), why: '免费或折扣免掉',
                                  full: money ? null : all || 0 }, fen, money ? '这段时间下单付的预定' : '由预定付掉');
      if (k) {   // 合并了分身、子会话：分项卡片最上面先分开写主会话自己的和它们的
        const parts = [['主会话', spentPoints(this.paid) || 0], ['分身和子会话', spentPoints(k.paid) || 0]].map(([label, v]) => ({ label, value: fen(v) }));
        split = { ...(split || { full: '', rows: [], notes: [] }), parts };
      }
      return { text, split, chip: chipYuan(pay) };
    },
  },
  template: `<span v-if="stack" v-show="t" class="pts-stack"><b v-if="t" class="pts" v-split="t.split">{{ t.text }}</b></span><b
    v-else-if="t && chip" class="pts">{{ t.chip }}</b><b v-else-if="t && bare" class="pts" v-split.hover="t.split"><i
    v-if="kids" class="pts-total">总</i><i class="pts-zero">{{ zeroLead(t.text)[0] }}</i>{{ zeroLead(t.text)[1] }}</b><b v-else-if="t" class="pts" v-split="t.split">{{ t.text }}</b>`,
  // 侧边栏会话底下那行（bare）的花费是等宽字体，前面的「0.0」画成灰的，同对话里那列花费
  // 合并了分身、子会话的（kids，旧后端不给就没有）数前面一个灰的「总」字，表明写的是合计
  methods: { zeroLead },
};

// 等宽字体的一列花费里，数前面的零画成灰的（.pts-zero，全写成黑的看着累），有效数字一眼就出来：
// 「0.031¥」拆成 ["0.0", "31¥"]，小数点前后、第一个非零数字之前的零是前缀；一元以上的没有前缀
export function zeroLead(s) {
  const m = /^0\.0*/.exec(s || '');
  return m ? [m[0], s.slice(m[0].length)] : ['', s];
}
