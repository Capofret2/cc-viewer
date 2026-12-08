// 额度：各号的 5 小时和本周额度。服务器从状态栏脚本存的快照和网页对话收到的限额事件里汇总，
// 这里只管取回来、画到看板的账号标签上（后面一根当前号的 5 小时血条），以及账号面板、新会话标签页里每个号的额度。
// 界面上一律写剩下多少（0% 是用满了），服务器给的是用了多少，在这里倒过来。血条都是直的
const { reactive, computed, watch } = Vue;
import { api, ago, clock } from './util.js';
import { promoTag as accountPromoTag, promoFactor, promoKey } from './points.js';

// 5 小时额度的血条：总长是 100%，左边绿的是还能用的（固定绿色；百分比按剩多少分绿、黄、红三档），
// 接着淡红、和绿的一样高、呼吸闪烁的是最近 30 分钟用掉的（不会回来，不是还能用的血），再往右空着（更早用掉的）。本周额度快用完时，这个 5 小时窗口剩得再多也用不满，
// 血条右端按本周剩的折算砍掉一截（clip），还能用的那段和百分比都只算砍剩的。
// 预定额度（见 reserve.py）：别人预定的部分服务器已经算成用掉了（hold，画在右边的空槽里，不画红色），
// 自己的预定画成蓝的：周预定深蓝，5 小时预定浅一点、会呼吸。各段从左到右是保底的周预定、保底的 5 小时预定、绿的、
// 先用的周预定、先用的 5 小时预定——消耗从右往左吃，先用的在最右边（QuotaSegs，看板小标签里的小血条也用它）。
// q 是 quotaCells 给的一个号的格子。看板账号面板和新会话标签页的账号表都用它：外层不占位，血条和百分比各是表格的一格，
// 百分比后面跟着「in 2h 13m」。本周额度剩 1% 以内的号不用它：那一行只有号名和一句「本周用完了，几时重置」（真用完和被别人订掉一样写），
// 排在能用的号后面（index.html 的两张账号表、app.js 的 accountGroups；官方读数真到 100% 也这么写）。
// 权威读数的百分比带 q-auth（垫一层淡底），按拟合比例算出来的不带（账号卡片的 QuotaCell 不垫）
export const AUTH_TIP = '权威读数：来自 /usage、状态栏或限额事件';
// 套餐比 Pro 大的号（满额 cap 超过 100，Max 5x 是 500%）：文字照写总剩余（340%），血条按格子画（见 layer）：一格是一个普通号的满额，
// 每行最多 5 格，格与格之间一道细刻度。单根血条（新会话标签页、看板小标签）只画剩余所在的最上面那行（view，20 倍号一行 500%）；
// 下面还有满行时（view.more）血条没填满的底色是浅绿（q-more），只剩最后一行时回到原来的灰。Pro 号的 view 就是原样。
// 画血条一律用 view，bars、recent 留着整份给排序和文字用。账号卡片（QuotaCell）把各行都画出来，一行一根（view.lines）
// 近 30 分钟没用掉的（淡红宽 0）不画那一截：它带一个一直呼吸的动画，账号卡片关着也在页面上，
// 改成几根细线以后空的淡红多了好几倍（最多 10 倍），前端变卡
export const QuotaSegs = {
  props: { f: Object },
  template: `<i v-for="s in (f.view || f).bars" :key="s.key" class="q-seg" :class="[s.cls, { end: s.end }]" :style="{ width: s.w + '%' }"></i><i
    v-if="((f.view || f).recent || 0) > 0.05" class="q-recent" :style="{ width: (f.view || f).recent + '%' }"></i><i
    v-for="t in (f.view || f).ticks || []" :key="'t' + t" class="q-tick" :style="{ '--tick-at': t + '%' }"></i>`,
};
export const QuotaBar = {
  props: { q: Object },
  components: { QuotaSegs },
  data: () => ({ authTip: AUTH_TIP }),
  template: `<div class="q-bar-row">
    <span class="q-bar" :class="{ 'q-more': q.five?.view?.more }" :style="{ clipPath: q.five?.view?.clip || null }"><quota-segs
      v-if="q.five" :f="q.five"></quota-segs></span>
    <b class="q-bar-pct" :class="[q.five?.cls, { 'q-auth': q.five?.auth, 'q-reset': q.five?.isReset }]">{{ q.five ? q.five.value : '–' }}<small
      v-if="q.five?.mineShort" class="q-mine">{{ q.five.mineShort }}</small></b>
    <!-- in 单独一格（没有也占着），上下各行的 in 才左边对齐；「in 」单独包一层，手机上省列宽时藏掉它 -->
    <small class="q-in"><template v-if="q.five?.inText"><span class="q-in-pre">in </span>{{ q.five.inText }}</template></small>
  </div>`,
};

// 账号卡片里一格额度（c 是 quotaCells 给的 five 或 week）：数字和重置时间在上、细血条在下，5 小时和本周长得一样。
// 颜色只画在血条上，数字只有快见底（q-low）才变红。重置时间前面不写「in」。
// 套餐比 Pro 大的号一行一根（view.lines，每行最多 5 格），所有号的管子一样粗；r2～r6 是行数，账号表按最多的那个号统一各行高度
export const QuotaCell = {
  props: { c: Object },
  components: { QuotaSegs },
  template: `<div class="q-cell" :class="c?.cls">
    <span class="q-cell-top"><b :class="[c?.cls, { 'q-own': c?.own }]">{{ c ? c.own || c.value : '–' }}<small v-if="c?.mineShort" class="q-mine">{{ c.mineShort }}</small></b><small
      class="q-in">{{ c?.inText || '' }}</small></span>
    <span class="q-lines" :class="c?.view?.lines?.length > 1 ? ['multi', 'r' + Math.min(6, c.view.lines.length)] : null"><template v-if="c?.view?.lines"><span v-for="l in c.view.lines" :key="l.key"
      class="q-bar" :style="{ clipPath: l.clip || null, width: l.len < 99.9 ? l.len + '%' : null }"><quota-segs :f="l"></quota-segs></span></template><span v-else
      class="q-bar" :class="{ 'q-more': c?.view?.more }" :style="{ clipPath: c?.view?.clip || null }"><quota-segs v-if="c" :f="c"></quota-segs></span></span>
  </div>`,
};

// 选号只在同一类型里比较额度；不同家的排序键含义不同，不能混排。
export const ACCOUNT_TYPES = ['cc', 'agy', 'gpt', 'ds', 'glm', 'aws', 'relay'];
export const ACCOUNT_TITLES = { cc: 'Claude', agy: '反重力', gpt: 'GPT', ds: 'DeepSeek', glm: '智谱', aws: 'AWS', relay: '中转' };
export function accountType(a) {
  const family = a.family || (a.gpt ? 'gpt' : 'claude');
  if (a.engine === 'acp' || family === 'antigravity') return 'agy';
  return ({ gpt: 'gpt', deepseek: 'ds', glm: 'glm', awsquick: 'aws' })[family] || (family === 'claude' && !a.api ? 'cc' : 'relay');
}
export const agyPoolOf = model => /^(gemini)-/i.test(model || '') ? 'gemini' : /^(claude|gpt)-/i.test(model || '') ? 'other' : '';

// fallback：新会话标签页没指定账号时，按设置此刻会用哪个号（在 app.js 里接上）
export function useQuota({ current, readonly, fallback, accounts }) {
  // busy：正在手动刷新；errors：上次刷新时各号的出错原因；loadError：后台取最新额度失败的原因
  // （每分钟自动取一次，失败了不弹提示条免得刷屏，账号面板里写一行，数字旁本来就标着是几分钟前查的）
  // fiveInWeek：5 小时窗口用满约合本周额度的多少（服务器拟合的，见 server.FIVE_IN_WEEK）；旧版服务器不给是 null。
  // GPT 号（ChatGPT 的订阅）各有各的，在 fiveInWeekOf 里。weekOnly：没有 5 小时限额、只有本周额度的号，血条画本周的
  // expires：号 → 到期时刻（秒）；旧版服务器不给就是空的，倒计时照旧只看重置时刻
  // balances：API 号（DeepSeek，按 token 付费、没有额度窗口）最近一次查到的平台余额，号 → {total 元, available, ts}；
  // peak：这些号此刻按高峰还是空闲价算、到几点换（号 → {peak, until}）。旧后端不给就是空的
  // route：新建会话时各号的先后（server.route_rows 按推荐规则排的，号 → 排序键），账号表照它排（rankKey）；旧后端不给就是空的
  // configVersion：服务器热重读配置（加号、下号）认下过改动就变，app.js 看到变了重新要号表；旧后端不给就一直是 null，什么都不做
  // promoVersion：号主改过几次自己号的折扣（服务器 reserve.owner_promo_version），app.js 看到变了重新要 /api/me 挂特惠标签；旧后端不给就是 null
  // agy：反重力号的额度（服务器的 agyQuota，号名 → {gemini_week, other_week, other_five, ts}）；旧后端不给就是空的
  const quota = reactive({ accounts: {}, agy: {}, fiveInWeek: null, fiveInWeekOf: {}, displayScaleOf: {}, weekOnly: [], expires: {}, balances: {}, peak: {},
                           route: {}, roundUsage: false, busy: false, errors: {}, loadError: '', configVersion: null, promoVersion: null, hot: {} });
  let at = 0;
  // 读的是服务器上的小文件，很便宜；悬停面板时 10 秒内重复悬停不再取
  async function loadQuota(force = false) {
    if (readonly.value || (!force && Date.now() - at < 10000)) return;
    at = Date.now();
    try {
      const r = await api('/api/quota?limit=0');
      Object.assign(quota, { roundUsage: r.roundUsage === true, accounts: r.accounts || {}, fiveInWeek: r.fiveInWeek ?? null, fiveInWeekOf: r.fiveInWeekOf || {},
                             weekOnly: r.weekOnly || [], expires: r.expires || {}, balances: r.balances || {}, peak: r.peak || {},
                             displayScaleOf: r.displayScaleOf || {}, route: r.route || {}, agy: r.agyQuota || {}, configVersion: r.configVersion ?? null,
                             promoVersion: r.promoVersion ?? null });
      quota.hot = r.hotSlots || {};   // 热会话名额（服务器 hot_slots.quota_extra）；旧后端不给就是空的，账号表不画那行字
      quota.loadError = '';
    } catch (e) {
      at = 0;
      quota.loadError = e.message;
    }
  }
  watch(readonly, v => v || loadQuota(true), { immediate: true });
  // 手动刷新：服务器给每个号开一次交互界面跑 /usage，大约十秒
  async function refreshQuota() {
    if (readonly.value || quota.busy) return;
    quota.busy = true;
    try {
      const r = await api('/api/quota/refresh', { method: 'POST' });
      Object.assign(quota, { roundUsage: r.roundUsage === true, accounts: r.accounts || {}, fiveInWeek: r.fiveInWeek ?? null, fiveInWeekOf: r.fiveInWeekOf || {},
                             weekOnly: r.weekOnly || [], expires: r.expires || {}, balances: r.balances || {}, peak: r.peak || {},
                             displayScaleOf: r.displayScaleOf || {}, route: r.route || {}, errors: r.errors || {}, agy: r.agyQuota || {}, configVersion: r.configVersion ?? null,
                             promoVersion: r.promoVersion ?? null });
      at = Date.now();
      quota.loadError = '';
    } catch (e) {
      quota.loadError = e.message;
      quota.errors = { 刷新: e.message };
    }
    quota.busy = false;
  }
  setInterval(() => loadQuota(true), 60000);

  // 某个号某个窗口的用量；窗口已经过了重置时间，旧数字就不算了
  function windowOf(name, key) {
    const w = quota.accounts[name]?.[key];
    if (!w || w.used_percentage == null) return null;
    return w.resets_at && w.resets_at * 1000 < Date.now() ? { ...w, reset: true } : w;
  }
  // 剩下多少（百分点）：已过重置时间的窗口是满的；别人预定的部分（hold，服务器按看的人算好）当成已经用掉。
  // 所有号的 1% 都是 Pro 的 1%：套餐更大的号读数服务器已经乘过倍数，满额是 cap（Max 5x 是 500，server.quota），没给就是 100
  const capOf = w => w?.cap || 100;
  const restOf = w => Math.max(0, (w.reset ? capOf(w) : Math.min(capOf(w), Math.max(0, capOf(w) - w.used_percentage))) - (w.hold || 0));
  // 叠层血条（见 QuotaSegs 上面）：bars 从左到右、宽度按 Pro 的百分点，recent 跟在后面，clipped 是右端按本周砍掉多少。
  // 满额超过 100 时按格子排：一格是一个普通号的满额（100），格数等于这个窗口的倍数（cap ÷ 100，
  // 服务器照配置的 scale、week_scale 乘好的，见 server.quota），每行最多 5 格，一行装 R = min(5, 倍数) × 100。
  // 从 0 起先排满最下面一行再往上排，零头那行在最上面、管子短一截（len，占整行宽的百分比）；消耗从右往左、先吃最上面一行。
  // 5 倍号 1 行 5 格；5 小时 20 倍、本周 10 倍的号，5 小时 4 行、本周 2 行。格与格之间一道细刻度（ticks，这根管子宽度的百分比）。
  // lines 是各行，从上往下排，账号卡片（QuotaCell）一行一根；单根血条（新会话标签页的 QuotaBar、看板小标签）放不下几行，
  // 只画剩余所在的那一行（返回值本身），more 是它下面还有满行。右端按本周砍掉的那截落在哪一行就砍哪一行。满额 100 的号原样返回。
  // 以前一层是满额的十分之一、账号卡片最多画 10 根细线：5 倍号、20 倍号的 5 小时和本周看着都是一样的几根，看不出倍数，
  // 细线也不好看
  function layer(bars, recent, clipped, cap) {
    if (cap <= 100) return { bars, recent, clip: clipped > 0 ? `inset(0 ${clipped}% 0 0 round 99px)` : '', more: false };
    const R = Math.min(5, cap / 100) * 100;
    const total = bars.reduce((s, b) => s + b.w, 0), right = cap - (clipped || 0);
    const k = Math.max(1, Math.ceil(cap / R - 1e-6)), n = Math.min(k, Math.max(1, Math.ceil((total - 0.05) / R)));
    // 第 i 行 [R·i, min(R·i + R, cap)] 里各段和近 30 分钟用掉的各占多少（换成这根管子宽度的百分比）
    const slice = i => {
      const lo = i * R, hi = Math.min(cap, lo + R), len = hi - lo, pc = x => x * 100 / len;
      const cut = (a, b) => pc(Math.max(0, Math.min(b, hi) - Math.max(a, lo)));
      let at = 0;
      const vis = bars.map(b => { const w = cut(at, at + b.w); at += b.w; return { ...b, w, end: false }; }).filter(b => b.w > 0.05);
      if (vis.length) vis[vis.length - 1].end = true;
      const trim = right < hi ? pc(hi - Math.max(lo, right)) : 0, ticks = [];
      for (let t = lo + 100; t < hi - 0.5; t += 100) ticks.push(pc(t - lo));
      return { bars: vis, recent: cut(total, total + (recent || 0)), ticks, len: len * 100 / R,
               clip: trim > 0.5 ? `inset(0 ${trim}% 0 0 round 99px)` : '' };
    };
    const lines = [];
    for (let i = k - 1; i >= 0; i--) lines.push({ key: i, ...slice(i) });
    return { ...slice(n - 1), more: n > 1, lines };
  }
  // 这个人在这个号上手里还有没有预定的蓝（余额透支时，有蓝的限量号照样能用，见 users.paid_why）
  function hasBlue(name, model = '', cell = null) {
    if (quota.agy[name] || isAgy(name)) {
      const p = (cell || agyCells(name)).agy.find(p => p.key === agyPoolOf(model));
      return !!p?.five && !!p.week && p.five.rest > 0 && p.week.rest > 0 &&
        (blueIn(p.five, ['ff', 'fb']) + blueIn(p.week, ['wf', 'wb']) > 0.05);
    }
    const m = quota.accounts[name]?.mine;
    return !!m && m.ff + m.fb + m.wf + m.wb > 0.05;
  }
  const blueIn = (cell, keys) => (cell?.bars || []).filter(b => keys.includes(b.key)).reduce((s, b) => s + b.w, 0);
  function accountExpired(account) {
    const name = (typeof account === 'string' ? account : account.name).replace(/#(gemini|other)$/, '');
    const a = typeof account === 'string' ? accounts?.value?.find(a => a.name === name) : account;
    const end = quota.expires[name];
    return (end != null && Number.isFinite(Number(end)) && Number(end) <= Date.now() / 1000) ||
      !!(a?.banned && /^(订阅)?已到期$/.test(a.note || ''));
  }
  const pct = w => `${Math.round(restOf(w))}%`;

  // 看板上账号标签显示的号：会话下次发话用的号（冷了的会话服务器已经挑好要换的那个，nextAccount，所见即所得），
  // 没有要换的就是会话现在用的号；新会话标签页没指定时，是按设置此刻会用的那个
  const acctName = computed(() => current.value?.nextAccount || current.value?.account || (current.value?.fresh ? fallback?.() || '' : ''));
  // 看板上的账号小标签：名字、5 小时还剩多少，后面一根直的小血条（和账号面板里的同一份数：按本周砍短、分三档上色）。
  // 不写本周。没查到、或已过重置时间还没查到新数的写「–」、不画血条，不拿旧数顶着；
  // 本周额度用完了，5 小时剩多少没意义，只写一句灰字。
  // warn 是号名字的提醒色，按标签上写的那个百分比分档：不到 40% 黄、不到 30% 橙、不到 20% 红、
  // 不到 10%（含本周用完了）红色还呼吸；没有读数的不上色
  const chipLast = new Map();
  const makeChip = q => {
    const pk = q.peak ? ` · ${q.peak.label}` : '';
    if (q.balance) return { text: (q.balance.bar ? q.balance.bar.value : q.balance.chip || q.balance.text) + pk, bar: q.balance.bar || null,
                            warn: q.balance.low ? 'warn-r' : '' };
    if (q.weekOut) return { weekOut: true, warn: 'warn-r warn-pulse' };
    if (!q.five || q.five.passed) return { text: '–' + pk, bar: null, warn: '' };
    const cell = q.display?.five || q.five;
    const r = Number.parseInt(cell.value, 10);
    return { text: cell.value + pk, bar: cell,
             warn: r < 10 ? 'warn-r warn-pulse' : r < 20 ? 'warn-r' : r < 30 ? 'warn-o' : r < 40 ? 'warn-y' : '' };
  };
  const acctChip = computed(() => {
    const name = acctName.value, q = quotaCells(name);
    const why = quota.loadError || quota.errors[name] || quota.balances[name]?.error || '';
    if (!why) chipLast.set(name, { ...makeChip(q), checkedAt: q.tsAt || 0 });
    const last = chipLast.get(name) || { ...makeChip(q), checkedAt: q.tsAt || 0 };
    return { ...last, stale: !!why, why, warn: why ? '' : last.warn,
      checked: last.checkedAt ? clock(last.checkedAt * 1000) : '查询时间未知' };
  });

  // 剩余额度按颜色分档：一半以上绿、剩两成以上黄、再少就红（血条还能用的那段和百分比都用它）
  const tier = rest => (rest <= 20 ? 'q-low' : rest <= 50 ? 'q-mid' : 'q-ok');

  // 一个号的额度格子。本周那格在账号面板的表里（定语在表头上，这里只给数）。
  // 5 小时那格画成血条（QuotaBar）：rest 还能用的、recent 最近 30 分钟用掉的（服务器从额度历史里减出来的，不知道是 null）。
  // 还能用的 = 5 小时剩的和本周剩的折成 5 小时百分点（÷ fiveInWeek）里较小的那个；本周不够时 clip 把血条右端砍掉多出来的那截，
  // capText 说明为什么。已过重置时间的 5 小时窗口按满的算（passed），本周不够照样砍。
  // 重置：5 小时窗口写还有多久，本周的写日期和钟点；inText 是跟在百分比后面的紧凑写法（5 小时「2h 13m」、本周「2d 5h」）。
  // 查询时间取两项里较新的那个：ts 是「几分钟前」的写法，tsAt 是原始时刻（秒，没有是 0），给简洁模式的悬停卡片按侧栏的写法另写。
  // 没查到的窗口给 null，界面上写「–」。
  // auth：这个百分比是权威读数（/usage、状态栏、限额事件，或由它们直接算出来的，比如已重置）；按拟合比例砍过的不算。
  // out：估计用不了了，5 小时写着 0% 或本周订完了（没过重置时间）；weekOut：本周那个窗口写着 1% 以内。week.at 是本周重置的时间戳（秒，没有是 0），给账号表排序
  // 5 小时还剩 F、本周还剩 W（都已扣掉别人的预定；W 为 null 是不按本周砍）、自己的预定 mine：此刻能用的部分按 5 小时百分点
  // 拆成几段，按消耗先后：ff 先用的 5 小时预定、wf 先用的周预定、g 绿的、fb 保底的 5 小时预定、wb 保底的周预定。
  // 和服务器 reserve.split 是同一套算法（预测拦截用那边的），改一处要改两处
  function segments(F, W, mine, k) {
    const m = mine || { ff: 0, fb: 0, wf: 0, wb: 0, lock: 0 };
    // 自己的预定也花本周额度：每一段都不超过本周还剩的（按消耗先后扣），本周用光了蓝条就没有了；本周够的时候不起作用
    const inWeek = (x, spent) => W == null ? x : Math.min(x, Math.max(0, W / k - spent));
    const ff = inWeek(Math.min(m.ff, F), 0), fb5 = Math.min(m.fb, F - ff), room = F - ff - fb5;
    const free = W == null ? Infinity : Math.max(0, W / k - m.lock / k);
    const wf = inWeek(Math.min(m.wf / k, room), ff), g = Math.min(free, room - wf);
    const fb = inWeek(fb5, ff + wf + g), wb = inWeek(Math.min(m.wb / k, room - wf - g), ff + wf + g + fb);
    return { ff, wf, g, fb, wb, total: ff + wf + g + fb + wb };
  }
  // 没有 5 小时限额的号（weekOnly）：5 小时那格照样画血条，画的是本周额度（本周百分点，k 当 1，不用再按本周砍）
  // 智谱（订阅制的 API 号）：服务器存在余额那处的是 5 小时和本周用了百分之几、几时重置（api_relay.quota），
  // 换成和 Claude 号一样的窗口，账号表里照样画血条、写百分比和重置倒数，和别的号对齐。
  // 用满 5 小时约合本周多少没有拟合过，不按本周砍血条；没有近 30 分钟用量
  function subWindow(b, used, at) {
    const w = { used_percentage: used, resets_at: at || 0, ts: b.ts };
    return at && at * 1000 < Date.now() ? { ...w, reset: true } : w;
  }
  // 反重力号（agy -p /quota 的读数，服务器的 agyQuota）：两家各管各的额度，账号表那一行画两组：
  // Gemini 与 Claude、GPT 两组分别按账号实际返回的 5 小时和本周读数显示。剩余是官方原样的整数百分比，不按本周折算、没有近 30 分钟用量。
  // 预定（服务器给了 reserve: true 才有，见 reserve.py、accounts/agy_pool.py）：两组各是一个能单独预定的池。别人在这个池订下、还没用掉的
  // （各栏的 hold，单位同这一栏的读数）算成已经用掉、从剩余里扣，和 Claude 号一样不画红色；自己的预定（agyQuota 的 mine[池]）画蓝条：
  // 5 小时那格画当前窗口的 5 小时预定（浅蓝），百分比后面跟「订x」；本周那格照 Claude 号本周细血条的顺序排（左边保底、中间绿、右边先用），只写自己一共占着的「订x%」
  // 重置时刻 1970（服务器记成 null）是这个窗口还没开始计，写「未开始」：剩满 100% 的那一格只写「未开始」（手机上「100% 未开始」挤不下），
  // 没剩满的照旧写百分比、右边写「未开始」；过了重置时刻还没新读数写「已重置」，同别的号。某个窗口没有返回读数时，那一格画「–」
  // 还没查过、旧后端不给 agyQuota：各格写「–」。号是不是反重力的看号表里的 engine（acp）
  // sc：比 Pro 大的池（服务器 agyQuota 的 scale，accounts/agy_pool.py 的 scale()，比如 Ultra 的 Gemini 池按套餐写的 5 倍）：
  // 照 Claude 大号（Max 5x）那样写总百分比、按格子画，一格是一个 Pro 号的满额（layer）。只改展示：用完没有、排序、预定、本轮额度
  // 照旧按这个池自己的百分比（rest、green、cls 都不乘），同 GPT 号的 gptDisplay。旧后端不给 scale 就是 1，照原样
  function agyCell(w, mine = null, kind = 'five', sc = 1) {
    if (!w || w.remaining == null) return null;
    const k = sc > 1 ? sc : 1;
    const raw = Math.max(0, Math.min(100, w.remaining)), passed = !!w.resets_at && w.resets_at * 1000 < Date.now();
    const hold = passed ? 0 : Math.max(0, Math.min(raw, w.hold || 0));   // 过了重置时刻，别人订的那个窗口、那一周也过去了
    const rest = passed ? 100 : raw - hold;
    const idle = !w.resets_at && raw >= 100 && !hold;   // 窗口没开始、剩满、也没人订
    let bars = [{ key: 'g', cls: 'q-rest', w: rest, end: true }], own = '', mineShort = '', parts = null;
    // 自己订的不会超过这一栏剩的，万一读数先后对不上就按比例缩进血条里（同 Claude 号的本周那格）
    if (mine && !passed && kind === 'five' && mine.ff + mine.fb > 0.05) {
      const s5 = mine.ff + mine.fb, sc = s5 > rest ? rest / s5 : 1;
      parts = [['fb', 'q-blue-5', mine.fb * sc], ['g', 'q-rest', Math.max(0, rest - s5)], ['ff', 'q-blue-5', mine.ff * sc]];
      mineShort = `订${(s5 * k).toFixed(1)}`;
    } else if (mine && !passed && kind === 'week' && mine.lock > 0.05) {
      const lock5 = Math.max(0, mine.lock - mine.wf - mine.wb), s5 = mine.ff + mine.fb, ffW = s5 > 0 ? lock5 * mine.ff / s5 : 0;
      const sc = mine.lock > rest ? rest / mine.lock : 1;
      parts = [['wb', 'q-blue-w', mine.wb * sc], ['fb', 'q-blue-5', (lock5 - ffW) * sc], ['g', 'q-rest', Math.max(0, rest - mine.lock)],
               ['wf', 'q-blue-w', mine.wf * sc], ['ff', 'q-blue-5', ffW * sc]];
      own = `订${(mine.lock * k).toFixed(1)}%`;
    }
    if (parts) {
      bars = parts.filter(b => b[2] > 0.05).map(([key, cls, len]) => ({ key, cls, w: len }));
      if (bars.length) bars[bars.length - 1].end = true;
    }
    const shown = k > 1 ? bars.map(b => ({ ...b, w: b.w * k })) : bars;
    return { rest, green: rest, cls: tier(rest), own, mineShort,
             value: passed ? '已重置' : idle ? '未开始' : `${Math.round(rest * k)}%`,
             isReset: passed, passed, recent: 0, clipped: 0, auth: !hold, at: w.resets_at || 0, capText: '',
             reset: w.resets_at && !passed ? when(w.resets_at) : '', inText: idle || passed ? '' : !w.resets_at ? '未开始' : short(w.resets_at), inTip: '',
             bars: shown, view: layer(shown, 0, 0, 100 * k) };
  }
  const isAgy = name => !!accounts?.value?.some(a => a.name === name && a.engine === 'acp');
  function agyCells(name) {
    const a = quota.agy[name] || {}, m = a.mine || {};
    const s = a.scale || {};
    const agy = [{ key: 'gemini', label: 'Gemini', five: agyCell(a.gemini_five, m.gemini, 'five', s.gemini?.five),
                   week: agyCell(a.gemini_week, m.gemini, 'week', s.gemini?.week) },
                 { key: 'other', label: 'Claude、GPT', five: agyCell(a.other_five, m.other, 'five', s.other?.five),
                   week: agyCell(a.other_week, m.other, 'week', s.other?.week) }];
    // 本周可用量已扣掉别人的预定；为零时，同池五小时直接显示0，不另加原因提示。
    // 只改显示格子，不改官方快照；自己的预定不在hold里，不会被误清零。缺失的窗口仍显示「–」。
    for (const p of agy) {
      if (p.five && p.week?.rest === 0) {
        const bars = [], scale = Math.max(1, s[p.key]?.five || 1);
        p.five = { ...p.five, rest: 0, green: 0, cls: tier(0), value: '0%', own: '', mineShort: '',
                   isReset: false, auth: false, bars, view: layer(bars, 0, 0, 100 * scale) };
      }
    }
    return { five: null, week: null, agy, agyError: a.error || '', peak: null, ts: a.ts ? ago(a.ts) : '', tsAt: a.ts || 0,
             out: false, weekOut: false, fableOut: false, fableNone: false };
  }
  function quotaCells(name) {
    if (quota.agy[name] || isAgy(name)) return agyCells(name);
    const b = quota.balances[name], pk = quota.peak[name], sub = !!b && b.five != null;
    // 按高峰还是空闲价算，挂在号名右上角，只写一个字，不写到几点
    const peak = pk ? { label: pk.peak ? '峰' : '谷', off: !pk.peak } : null;
    const week = sub ? subWindow(b, b.week, b.week_reset) : windowOf(name, 'seven_day'), weekOnly = quota.weekOnly.includes(name);
    const five = sub ? subWindow(b, b.five, b.five_reset) : weekOnly ? week : windowOf(name, 'five_hour'), mine = quota.accounts[name]?.mine || null;
    // 号在窗口重置之前就到期（订阅到头），「in 2d 5h」改按到期时刻倒数，悬停写明原因；reset 那句「几时重置」照旧写重置时刻
    const exp = quota.expires[name], gone = !!exp && exp * 1000 <= Date.now();   // gone：已过登记的到期时刻（同服务器 instance.expired）
    const inOf = s => (exp && exp < s ? short(exp) : short(s));
    const inTip = s => (exp && exp < s ? `该账号于 ${when(exp)} 到期，早于本窗口重置时间（${when(s)}），按到期时间倒计时` : '');
    const wk = !week ? null : week.reset ? { value: '已重置', cls: 'q-ok', reset: '', inText: '', rest: capOf(week), isReset: true, auth: true }
      : { value: pct(week), reset: week.resets_at ? when(week.resets_at) : '', inText: week.resets_at ? inOf(week.resets_at) : '',
          inTip: week.resets_at ? inTip(week.resets_at) : '', at: week.resets_at || 0,
          rest: restOf(week), cls: tier(restOf(week)), auth: !week.hold };
    if (wk) wk.bars = [{ key: 'g', cls: 'q-rest', w: wk.rest, end: true }];   // 账号卡片本周那格的细血条
    // 在这个号上订了周额度（周预定加上 5 小时预定占的周额度）的人只关心自己那份：本周那格只写「订x%」（own，蓝字）和重置时间，
    // 整个号还剩多少不写（写了手机上会把重置时间挤出卡片）；value 照旧是整号剩的，账号页「名下」等处还用它。
    // 细血条照 5 小时那根的顺序画蓝和绿，消耗从右往左吃：左边保底的周预定、保底的 5 小时预定，中间没订的绿，右边先用的周预定、先用的 5 小时预定
    if (wk && !wk.isReset && mine?.lock > 0.05) {
      const lock5 = Math.max(0, mine.lock - mine.wf - mine.wb), s5 = mine.ff + mine.fb;
      const ffW = s5 > 0 ? lock5 * mine.ff / s5 : 0;
      const sc = mine.lock > wk.rest ? wk.rest / mine.lock : 1;   // 自己订的不会超过整号剩的，万一读数先后对不上就按比例缩进血条里
      wk.bars = [['wb', 'q-blue-w', mine.wb * sc], ['fb', 'q-blue-5', (lock5 - ffW) * sc], ['g', 'q-rest', Math.max(0, wk.rest - mine.lock)],
                 ['wf', 'q-blue-w', mine.wf * sc], ['ff', 'q-blue-5', ffW * sc]]
        .filter(b => b[2] > 0.05).map(([key, cls, w]) => ({ key, cls, w }));
      if (wk.bars.length) wk.bars[wk.bars.length - 1].end = true;
      wk.own = `订${mine.lock.toFixed(1)}%`;
    }
    // Fable 单独那份本周额度（服务器的 lanes.fable；旧后端没有就不画）：share 是它占本周额度的几成（服务器按额度历史估的），
    // 那一栏剩的 × share × 本周满额就是 Fable 还能用多少本周百分点。血条左端是 0、从右往左消耗，紫段从左端画起（有自己保底的蓝时接在蓝的右边），
    // 长度取 Fable 还剩的和整条还剩的里小的那个，从绿的里划出来：紫的 Fable 和 Opus 都能用，右边剩下的绿只有 Opus 能用。
    // fableOut：那一栏用满了、没过重置时刻，号名旁标「Fable 用完」（号照常能给别的模型用）
    // fableNone：这个号的 /usage 上根本没有 Fable 那一栏（服务器的 lanesGone，旧后端没有这一项就不标），不给 Fable 额度：
    // 服务器已经去掉了 lanes.fable，紫段不画，号名旁标「无 Fable」。只标套餐比 Pro 大的号（本周满额 capOf 超过 100，Max 号原本有这一栏）：
    // Pro 套餐本来就不含 Fable 栏，无需额外标注；不派 Fable、发话前拦照旧由服务器的 lanesGone 管
    const fl = quota.accounts[name]?.lanes?.fable;
    const fableNone = !!quota.accounts[name]?.lanesGone?.includes('fable') && capOf(week) > 100;
    let fableOut = fableNone;
    if (wk && fl && fl.used_percentage != null && fl.share) {
      const passed = !!fl.resets_at && fl.resets_at * 1000 < Date.now();
      fableOut = !passed && fl.used_percentage >= 100;
      let left = Math.min((passed ? 100 : Math.max(0, 100 - fl.used_percentage)) / 100 * fl.share * capOf(week), wk.rest);
      wk.bars = wk.bars.flatMap(b => {
        if (b.key !== 'g' || left <= 0.05) return [b];
        const p = Math.min(left, b.w);
        left -= p;
        return [{ key: 'fable', cls: 'q-fable', w: p }, { ...b, w: b.w - p }];
      }).filter(b => b.w > 0.05).map((b, i, all) => ({ ...b, end: i === all.length - 1 }));
    }
    if (wk) wk.view = layer(wk.bars, 0, 0, capOf(week));
    let f = null;
    if (five) {
      const k = sub ? null : weekOnly ? 1 : quota.fiveInWeekOf[name] ?? quota.fiveInWeek, rest = restOf(five);
      const sp = segments(rest, wk && k ? wk.rest : null, mine, k || 1);
      const usable = sp.total;
      const capped = usable < rest - 0.5;   // 差不到半个点就不砍，免得取整后数字一样、血条却短了一丝
      const shown = capped ? usable : rest;
      const blue5 = sp.ff + sp.fb, blueW = sp.wf + sp.wb;
      // 从左到右：保底的周、保底的 5 小时、绿的、先用的周、先用的 5 小时；最右边那段带圆头
      const bars = [['wb', 'q-blue-w', sp.wb], ['fb', 'q-blue-5', sp.fb], ['g', 'q-rest', capped ? sp.g : sp.g + rest - usable],
                    ['wf', 'q-blue-w', sp.wf], ['ff', 'q-blue-5', sp.ff]]
        .filter(b => b[2] > 0.05).map(([key, cls, w]) => ({ key, cls, w }));
      if (bars.length) bars[bars.length - 1].end = true;
      f = { rest: shown, green: sp.g, bars, cls: tier(shown), passed: !!five.reset, isReset: !!five.reset && !capped && !five.hold,
            value: five.reset && !capped && !five.hold ? '已重置' : `${Math.round(shown)}%`,
            recent: five.reset ? 0 : five.recent == null ? null : Math.min(five.recent, capOf(five) - rest),
            reset: !five.reset && five.resets_at ? left(five.resets_at) : '',
            inText: !five.reset && five.resets_at ? inOf(five.resets_at) : '',
            inTip: !five.reset && five.resets_at ? inTip(five.resets_at) : '',
            auth: !capped && !five.hold,
            clipped: capped ? rest - usable : 0,
            capText: [weekOnly ? '该账号无 5 小时限额，额度条显示本周额度' : '', capped ? `本周剩余额度不足以用满本窗口（本周剩余 ${Math.round(wk.rest)}%，用满 5 小时额度约占本周 ${(k * 100).toFixed(1)}%${mine?.lock ? '，其中含您的预定' : ''}），本窗口最多还可使用 ${Math.round(usable)}%`
              : wk && k == null && !sub ? '服务器版本过旧，额度条未按本周额度折算' : '',
              blue5 + blueW > 0.05 ? `蓝色为您的预定：5 小时预定 ${blue5.toFixed(1)}%（浅蓝，本窗口结束后作废）、周预定 ${blueW.toFixed(1)}%（深蓝，本周结束后作废），使用预定额度不另扣费` : '']
              .filter(Boolean).join('；') };
      f.view = layer(f.bars, f.recent, f.clipped, capOf(five));
      if (!five.reset && !weekOnly && !sub) f.recentText = f.recent == null ? '暂无近 30 分钟用量数据' : `近 30 分钟已用 ${Math.round(f.recent)}%`;
      // 当前这个窗口里自己订下、还没用掉的 5 小时预定，跟在百分比后面写「订x」（和本周那格一样，只给自己看）
      const held5 = (mine?.ff || 0) + (mine?.fb || 0);
      if (held5 > 0.05) Object.assign(f, { mineShort: `订${held5.toFixed(1)}`,
                                           mine: `其中您在本窗口预定且尚未使用的 ${held5.toFixed(1)}%` });
    }
    // API 号（DeepSeek）：没有额度窗口，账号表里那几格换成一格余额（index.html 的 acct-balance），后面灰字写「峰到 18:00」；
    // 平台说没钱了（available 为假）也照样能选，发话时上游自己会拒
    // Amazon Quick 的号（服务器 aws_quota 存在余额那处，kind 是 awsquick）：本月额度和滚动的会话额度，不是 5 小时、本周，
    // 所以不画血条、不借 5 小时那格，余额那一格写「本月剩 84% · 会话剩 99%」，灰字写本月几时重置。旧后端不给这一份，照旧写「未接入余额查询」。
    // 没给的项写「–」，查不到不当成满额；本月过了重置时刻还没有新读数写「本月待更新」。会话额度用满时 resume_min 是查询那一刻起还要等几分钟，
    // 按查询时刻换成「约几点恢复」，过了那个钟点还没新读数写「会话待更新」，不编固定的重置时间。
    // low（字标红、看板小标签标红）：额度状态不是 ALLOWED、本月用完、会话在等恢复、最近一次查询失败。wrap：手机上字长，允许折行
    const awsCell = b => {
      const m = b.month, s = b.session, now = Date.now() / 1000, has = v => v != null;
      const rest = u => (has(u) ? `${Math.max(0, Math.round(100 - u))}%` : '–');
      const passed = !!m?.resets_at && m.resets_at <= now;
      const month = !m ? '本月 –' : passed ? '本月待更新' : `本月剩 ${rest(m.used)}`;
      const wait = s?.resume_min > 0 ? (b.ts || now) + s.resume_min * 60 : 0;
      const sess = !s ? '会话 –' : wait > now ? `会话额度约 ${when(wait)} 恢复` : wait ? '会话待更新' : `会话剩 ${rest(s.used)}`;
      const odd = !!b.entitlement && b.entitlement !== 'ALLOWED';
      if (!m && !s) return { text: b.error ? '额度查询失败' : '额度未知', chip: b.error ? '额度查询失败' : '额度未知', low: !!b.error, until: '', wrap: true };
      const used = !passed && ((has(m?.used) && m.used >= 100) || (has(m?.available) && m.available <= 0));
      // 输入框下面那一格和别的号一样画血条：本月剩多少就是血条（一整段绿，没有近 30 分钟用量）；
      // 额度状态异常、会话在等恢复、本月没读数时不画，照旧写文字提醒
      const mr = !passed && has(m?.used) ? Math.max(0, 100 - m.used) : null;
      const bar = mr == null || odd || wait > now ? null : { rest: mr, green: mr, cls: tier(mr), value: `${Math.round(mr)}%`, recent: 0, clipped: 0,
        bars: [{ key: 'g', cls: 'q-rest', w: mr, end: true }], view: layer([{ key: 'g', cls: 'q-rest', w: mr, end: true }], 0, 0, 100) };
      return { text: odd ? `额度状态 ${b.entitlement}` : `${month} · ${sess}`,
               chip: odd ? '额度状态异常' : wait > now ? '会话额度等待恢复' : month,
               low: odd || used || wait > now || !!b.error, wrap: true, bar,
               until: [m?.resets_at && !passed ? `${when(m.resets_at)} 重置` : '', b.error ? '最近一次查询失败' : ''].filter(Boolean).join(' · ') };
    };
    const balance = sub || (!b && !pk) ? null : b?.kind === 'awsquick' ? awsCell(b) : {
      text: b?.unavailable || (b && b.total != null ? `余额 ${b.total.toFixed(2)} 元` : '无法查询余额'), low: !!b && b.available === false,
      // yuan：按元算余额的号（不是 AWS 那种本月、会话百分比）；amount：拆出来的金额，账号卡片里「余额」靠左、数字连「元」靠右，各行小数点对齐
      yuan: true, amount: !b?.unavailable && b?.total != null ? b.total.toFixed(2) : null,
      until: peak && pk.until ? `${peak.label}到 ${when(pk.until)}` : '' };
    const ts = Math.max(five?.ts || 0, week?.ts || 0, b?.ts || 0);
    if (balance) return { five: null, week: null, balance, peak, ts: ts ? ago(ts) : '', tsAt: ts, out: false, weekOut: false };
    // 订阅已过登记的到期时刻：读数的窗口过了也不是「已重置」，两格都写「已到期」、按 0 算，算用不了（out），
    // 不算本周用尽（weekOut 是等重置的）。同服务器 account_cells（不这样的话到期的号会一直显示「已重置」）
    if (gone) {
      const tip = `该账号已于 ${when(exp)} 到期，订阅已停止，不能使用`;
      const dead = { value: '已到期', cls: 'q-low', rest: 0, green: 0, bars: [], recent: 0, clipped: 0, reset: '', inText: '', inTip: tip,
                     capText: tip, auth: true, passed: false, isReset: false, expired: true, at: 0, view: layer([], 0, 0, 100) };
      return { five: dead, week: { ...dead }, peak, ts: ts ? ago(ts) : '', tsAt: ts, out: true, weekOut: false, fableOut: false, fableNone: false };
    }
    // 按界面上写的那个整数百分比判断，不按原始小数：别人的预定常把一个号吃到只剩 0.004% 这种零头，
    // 写出来是 0%，按小数判断却算还有余量，就留在能用的号里了。本周剩 1% 以内（写出来是 0% 或 1%）就算订完
    // （自己订下的那 1% 也一样）
    const spent = (c, n) => !!c && !c.isReset && Math.round(c.rest) <= n;
    const weekOut = spent(wk, 1);
    return { five: f, week: wk, display: gptDisplay(name, f, wk, mine), peak, ts: ts ? ago(ts) : '', tsAt: ts,
             out: spent(f, 0) || weekOut, weekOut, fableOut, fableNone };
  }
  // fiveInWeekOf 是既有额度换算单位，历史暂定比例不能证明当前套餐倍率。
  // 号配置写了 display_scale 的（后端 /api/quota 的 displayScaleOf）按它展示（比如写 10 就按 10× 展示）；
  // 它的旧比例和计费配置不动。这是配置里写明的展示覆盖，不是从编号猜套餐；没写的号和旧后端照原公式。
  // 这里只给选号卡片和输入框账号标签做展示副本，额度判断、排序、预定和其他界面仍拿原始的百分比。
  function gptDisplay(name, five, week, mine) {
    if (!quota.weekOnly.includes(name) || !accounts?.value?.some(a => a.name === name && a.gpt)) return null;
    const k = quota.fiveInWeekOf[name], cap = capOf(windowOf(name, 'seven_day'));
    if (!(Number.isFinite(k) && k > 0) || cap !== 100) return null;
    const scale = quota.displayScaleOf[name] ?? Math.round(0.155 / k * 1e6) / 1e6;
    if (!(scale > 1 && Number.isFinite(scale))) return null;
    const cell = c => {
      if (!c) return null;
      const bars = (c.bars || []).map(b => ({ ...b, w: b.w * scale }));
      return { ...c, value: c.isReset ? c.value : `${Math.round(c.rest * scale)}%`, cls: tier(c.rest * scale),
        own: c.own ? `订${(mine.lock * scale).toFixed(1)}%` : c.own,
        mineShort: c.mineShort ? `订${(((mine?.ff || 0) + (mine?.fb || 0)) * scale).toFixed(1)}` : c.mineShort,
        view: layer(bars, (c.recent || 0) * scale, (c.clipped || 0) * scale, cap * scale) };
    };
    return { five: cell(five), week: cell(week) };
  }
  // 离重置还有多久：几小时几分（不到一小时就只写几分）
  function left(s) {
    const m = Math.max(0, Math.round((s * 1000 - Date.now()) / 60000));
    return m >= 60 ? `${Math.floor(m / 60)}小时${m % 60 ? `${m % 60}分` : ''}` : `${m}分`;
  }

  // 离重置还有多久的紧凑写法，跟在百分比后面：一天以上「2d 5h」，一小时以上「2h 13m」，再短「13m」
  function short(s) {
    const m = Math.max(0, Math.round((s * 1000 - Date.now()) / 60000));
    const d = Math.floor(m / 1440), h = Math.floor((m % 1440) / 60);
    return d ? `${d}d ${h}h` : h ? `${h}h ${m % 60}m` : `${m}m`;
  }

  // 本周的重置时间：当天的只写钟点，不是当天的带上月/日
  // 钟点格式器只建一次：避免每次调用 toLocaleTimeString 带选项时重复构造 Intl 格式器
  const HM = new Intl.DateTimeFormat('zh-CN', { hour12: false, hour: '2-digit', minute: '2-digit' });
  function when(s) {
    const d = new Date(s * 1000), now = new Date();
    const hm = HM.format(d);
    return d.toDateString() === now.toDateString() ? hm : `${d.getMonth() + 1}/${d.getDate()} ${hm}`;
  }

  // 账号表的基础排法（和自动挑号对齐）：服务器给了 route（server.route_rows 按推荐规则排好的键，要知道号上有哪些会话，前端算不了）
  // 就照它排，前后两组（自己的预定、付不起）照旧在这里分；API 号和旧后端照下面这套按血条排。
  // 显示本周订完的号由下面的 sortedAccounts 在本类型内置后、按重置时间排，不走这套基础排法。
  // 自己有先用的预定、血条右边此刻画着蓝条的整组在前；此刻付不起的限量号（cant）整组在后；
  // 组里只看预测绿条：血条上 5 小时剩的（本周不够时已经砍短了）减掉一半红的（最近 30 分钟用掉的）。
  // 它超过 ROOMY 的都算足够充裕、不再比多少，其中本周最快重置的在前，然后是不够充裕的、它多的在前，没读数的最后；一样时保持账号表的顺序（sort 是稳定的）。返回能逐项比大小的数组
  // API 号（api 为真）不进服务器的自动挑号，只在账号表里照这套规矩排（它们也该一起往前排，至少排在用不了的号前面）：
  // 智谱这类订阅制的（余额那处存着 5 小时读数）照血条排，本周重置按它自己的 week_reset；
  // DeepSeek、中转站这类按 token 付费、没有额度窗口的，在各自类型里保持登记顺序；
  // 平台说没钱了的（balance.low）算作用光
  const ROOMY = 50;
  function rankKey(name, cant, api = false, model = '', cell = null) {
    const bal = quota.balances[name], q = cell || quotaCells(name), f = q.five;
    if (q.agy) {
      // 按已选模型所在池排；另一个池用完不影响这个池，也不把它的预定借过来。缺读数不当满额。
      const p = q.agy.find(p => p.key === agyPoolOf(model));
      const known = !!p?.five && !!p.week, rest = known ? Math.min(p.five.rest, p.week.rest) : 0;
      // agyError 跟随最新快照；上次手动刷新的 errors 不代表后来自动查询仍失败。
      const bad = !!q.agyError;
      const front = !bad && rest > 0 && blueIn(p?.five, ['ff']) + blueIn(p?.week, ['wf']) > 0.05;
      return [bad ? 3 : !known ? 2 : rest <= 0 ? 1 : 0, cant ? 1 : 0, front ? 0 : 1, -rest, -(p?.week?.rest || 0)];
    }
    const route = !api && quota.route[name];
    // 后端把坏号、最近查询失败和无读数的号归到 3；不能再用蓝条把它提回前面。
    const bad = (route && route[0] >= 3) || !!bal?.error;
    const blue = bad ? 0 : blueIn(f, ['ff', 'wf']);
    const green = f ? f.rest - (f.recent || 0) / 2 : 0;
    let key;
    if (f?.expired) key = [2, 0];
    else if (route) key = route;
    else if (!f) key = !api || (bal && 'five' in bal) ? [2, 0] : q.balance?.low ? [1, 0] : [0, Infinity];
    else if (green > ROOMY) {
      // 已经过了的重置时刻按下一周算；订阅更早到期的优先消耗，实际到期后由选号过滤掉。
      const now = Date.now() / 1000, exp = quota.expires[name];
      let at = (bal ? bal.week_reset : quota.accounts[name]?.seven_day?.resets_at) || Infinity;
      while (at <= now) at += 7 * 86400;
      if (exp > now && exp < at) at = exp;
      key = [0, at];
    } else key = [1, -green];
    return [bad ? 1 : 0, blue > 0.05 ? 0 : 1, cant ? 1 : 0, ...key];
  }
  // AWS 的各处选号共用原先折叠行内的规则，不再只有展开「全部」才排好。
  function awsRankKey(name, cant, cell = null) {
    const b = quota.balances[name], c = (cell || quotaCells(name)).balance, now = Date.now() / 1000;
    const rest = u => u == null ? null : Math.max(0, 100 - u);
    const month = b?.month && !(b.month.resets_at && b.month.resets_at <= now) ? rest(b.month.used) : null;
    const sess = b?.session && !(b.session.resume_min > 0) ? rest(b.session.used) : null;
    const known = [month, sess].filter(v => v != null);
    return [cant ? 1 : 0, !c || c.low ? 1 : 0, known.length ? 0 : 1, -Math.min(...known, 100), -(month ?? 0)];
  }
  function sortedAccounts(rows, cant = () => false, model = '') {
    const visible = rows.filter(a => !a.hidden && !accountExpired(a));
    const keys = new Map(visible.map(a => {
      const q = quotaCells(a.name), type = accountType(a), blocked = !!cant(a, hasBlue(a.name, model, q));
      const rank = type === 'aws' ? awsRankKey(a.name, blocked, q) : rankKey(a.name, blocked, !!a.api, model, q);
      return [a.name, [ACCOUNT_TYPES.indexOf(type), ...(q.weekOut ? [1, q.week?.at || Infinity] : [0, ...rank])]];
    }));
    return visible.sort((a, b) => byRank(keys.get(a.name), keys.get(b.name)));
  }
  const byRank = (x, y) => { for (let i = 0; i < x.length; i++) if (x[i] !== y[i]) return x[i] < y[i] ? -1 : 1; return 0; };

  // 半价要有公共绿条才有意义：已订完或绿条不足 1% 就不挂标签，自己的蓝条不算；没读数时不当成已经用完。
  // 反重力号拆开的那一颗（「号#池」）按自己那个池的折扣和格子看：有 5 小时看 5 小时，没有看本周
  function promoTag(name) {
    const tag = accountPromoTag(name);
    if (!tag || promoFactor(promoKey(name), Date.now() / 1000) !== 0.5) return tag;
    const [acc, pool] = name.split('#'), q = quotaCells(acc), g = pool && q.agy?.find(x => x.key === pool);
    const c = pool ? g?.five || g?.week : q.five;
    return q.weekOut || (c && c.green < 1) ? null : tag;
  }

  // 热会话名额（服务器 accounts/hot_slots.py 的 quota_extra）：限额的号底下一行「热名额：公共 x/5 · 我的 y/1」，自己再开一个会被拦时标红；
  // 点开列出占着名额的会话和还热多久（自己的；查看器账号看到全部，后面写是谁的）。分钟数每分钟随额度一起取一次时重算
  const hotOpen = reactive(new Set());
  function hotLine(name) {
    const h = quota.hot[name];
    if (!h) return null;
    const now = Date.now() / 1000;
    const rows = (h.sessions || []).map(s => ({ ...s,
      left: s.running ? '正在回复' : s.until ? `还热 ${Math.max(1, Math.ceil((s.until - now) / 60))} 分钟` : '' }));
    // 管理员合用的另加名额（服务器 admin、adminUsed，只给管理员）：多写一段「管理员 x/y」
    const adm = h.admin ? ` · 管理员 ${h.adminUsed}/${h.admin}` : '';
    return { text: `热名额：公共 ${h.publicUsed}/${h.public}${adm} · 我的 ${h.ownUsed}/${h.own}`, full: !!h.full, rows, open: hotOpen.has(name) };
  }
  const toggleHot = name => { hotOpen.has(name) ? hotOpen.delete(name) : hotOpen.add(name); };

  return { quota, loadQuota, refreshQuota, acctName, acctChip, quotaCells, hasBlue, promoTag, rankKey, byRank, hotLine, toggleHot,
           accountExpired, accountType, sortedAccounts, awsRankKey };
}
