// 额度：各号的 5 小时和本周额度。服务器从状态栏脚本存的快照和网页对话收到的限额事件里汇总，
// 这里只管取回来、画到看板的账号标签上（后面一根当前号的 5 小时血条），以及账号面板、新会话标签页里每个号的额度。
// 界面上一律写剩下多少（0% 是用满了），服务器给的是用了多少，在这里倒过来。血条都是直的
const { reactive, computed, watch } = Vue;
import { api, ago } from './util.js';
import { promoTag as accountPromoTag, promoFactor } from './points.js';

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
    v-for="t in (f.view || f).ticks || []" :key="'t' + t" class="q-tick" :style="{ left: t + '%' }"></i>`,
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
  const quota = reactive({ accounts: {}, fiveInWeek: null, fiveInWeekOf: {}, displayScaleOf: {}, weekOnly: [], expires: {}, balances: {}, peak: {},
                           route: {}, roundUsage: false, busy: false, errors: {}, loadError: '', configVersion: null });
  let at = 0;
  // 读的是服务器上的小文件，很便宜；悬停面板时 10 秒内重复悬停不再取
  async function loadQuota(force = false) {
    if (readonly.value || (!force && Date.now() - at < 10000)) return;
    at = Date.now();
    try {
      const r = await api('/api/quota?limit=0');
      Object.assign(quota, { roundUsage: r.roundUsage === true, accounts: r.accounts || {}, fiveInWeek: r.fiveInWeek ?? null, fiveInWeekOf: r.fiveInWeekOf || {},
                             weekOnly: r.weekOnly || [], expires: r.expires || {}, balances: r.balances || {}, peak: r.peak || {},
                             displayScaleOf: r.displayScaleOf || {}, route: r.route || {}, configVersion: r.configVersion ?? null });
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
                             displayScaleOf: r.displayScaleOf || {}, errors: r.errors || {}, configVersion: r.configVersion ?? null });
      at = Date.now();
    } catch (e) {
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
  const hasBlue = name => { const m = quota.accounts[name]?.mine; return !!m && m.ff + m.fb + m.wf + m.wb > 0.05; };
  const pct = w => `${Math.round(restOf(w))}%`;

  // 看板上账号标签显示的号：会话下次发话用的号（冷了的会话服务器已经挑好要换的那个，nextAccount，所见即所得），
  // 没有要换的就是会话现在用的号；新会话标签页没指定时，是按设置此刻会用的那个
  const acctName = computed(() => current.value?.nextAccount || current.value?.account || (current.value?.fresh ? fallback?.() || '' : ''));
  // 看板上的账号小标签：名字、5 小时还剩多少，后面一根直的小血条（和账号面板里的同一份数：按本周砍短、分三档上色）。
  // 不写本周。没查到、或已过重置时间还没查到新数的写「–」、不画血条，不拿旧数顶着；
  // 本周额度用完了，5 小时剩多少没意义，只写一句灰字。
  // warn 是号名字的提醒色，按标签上写的那个百分比分档：不到 40% 黄、不到 30% 橙、不到 20% 红、
  // 不到 10%（含本周用完了）红色还呼吸；没有读数的不上色
  const acctChip = computed(() => {
    const q = quotaCells(acctName.value);
    const pk = q.peak ? ` · ${q.peak.label}` : '';
    if (q.balance) return { text: q.balance.text + pk, bar: null, warn: q.balance.low ? 'warn-r' : '' };
    if (q.weekOut) return { weekOut: true, warn: 'warn-r warn-pulse' };
    if (!q.five || q.five.passed) return { text: '–' + pk, bar: null, warn: '' };
    const r = Math.round(q.five.rest);
    return { text: q.five.value + pk, bar: q.five,
             warn: r < 10 ? 'warn-r warn-pulse' : r < 20 ? 'warn-r' : r < 30 ? 'warn-o' : r < 40 ? 'warn-y' : '' };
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
  function quotaCells(name) {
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
    const fl = quota.accounts[name]?.lanes?.fable;
    let fableOut = false;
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
    const balance = sub || (!b && !pk) ? null : {
      text: b?.unavailable || (b && b.total != null ? `余额 ${b.total.toFixed(2)} 元` : '无法查询余额'), low: !!b && b.available === false,
      until: peak && pk.until ? `${peak.label}到 ${when(pk.until)}` : '' };
    const ts = Math.max(five?.ts || 0, week?.ts || 0, b?.ts || 0);
    if (balance) return { five: null, week: null, balance, peak, ts: ts ? ago(ts) : '', tsAt: ts, out: false, weekOut: false };
    // 订阅已过登记的到期时刻：读数的窗口过了也不是「已重置」，两格都写「已到期」、按 0 算，算用不了（out），
    // 不算本周用尽（weekOut 是等重置的）。同服务器 account_cells（不这样的话到期的号会一直显示「已重置」）
    if (gone) {
      const tip = `该账号已于 ${when(exp)} 到期，订阅已停止，不能使用`;
      const dead = { value: '已到期', cls: 'q-low', rest: 0, green: 0, bars: [], recent: 0, clipped: 0, reset: '', inText: '', inTip: tip,
                     capText: tip, auth: true, passed: false, isReset: false, expired: true, at: 0, view: layer([], 0, 0, 100) };
      return { five: dead, week: { ...dead }, peak, ts: ts ? ago(ts) : '', tsAt: ts, out: true, weekOut: false, fableOut: false };
    }
    // 按界面上写的那个整数百分比判断，不按原始小数：别人的预定常把一个号吃到只剩 0.004% 这种零头，
    // 写出来是 0%，按小数判断却算还有余量，就留在能用的号里了。本周剩 1% 以内（写出来是 0% 或 1%）就算订完
    // （自己订下的那 1% 也一样）
    const spent = (c, n) => !!c && !c.isReset && Math.round(c.rest) <= n;
    const weekOut = spent(wk, 1);
    return { five: f, week: wk, display: gptDisplay(name, f, wk, mine), peak, ts: ts ? ago(ts) : '', tsAt: ts,
             out: spent(f, 0) || weekOut, weekOut, fableOut };
  }
  // fiveInWeekOf 是既有额度换算单位，历史暂定比例不能证明当前套餐倍率。
  // 号配置写了 display_scale 的（后端 /api/quota 的 displayScaleOf）按它展示（比如写 10 就按 10× 展示）；
  // 它的旧比例和计费配置不动。这是配置里写明的展示覆盖，不是从编号猜套餐；没写的号和旧后端照原公式。
  // 这里只给选号卡片做展示副本，额度判断、排序、预定和其他界面仍拿原始的百分比。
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
  function when(s) {
    const d = new Date(s * 1000), now = new Date();
    const hm = d.toLocaleTimeString('zh-CN', { hour12: false, hour: '2-digit', minute: '2-digit' });
    return d.toDateString() === now.toDateString() ? hm : `${d.getMonth() + 1}/${d.getDate()} ${hm}`;
  }

  // 账号表的基础排法（和自动挑号对齐）：服务器给了 route（server.route_rows 按推荐规则排好的键，要知道号上有哪些会话，前端算不了）
  // 就照它排，前后两组（自己的预定、付不起）照旧在这里分；API 号和旧后端照下面这套按血条排。
  // 显示本周订完的号由 app.js 的 sortedAccounts 单独置后、按重置时间排，不走这套基础排法。
  // 自己有先用的预定、血条右边此刻画着蓝条的整组在前；此刻付不起的限量号（cant）整组在后；
  // 组里只看预测绿条：血条上 5 小时剩的（本周不够时已经砍短了）减掉一半红的（最近 30 分钟用掉的）。
  // 它超过 ROOMY 的都算足够充裕、不再比多少，其中本周最快重置的在前，然后是不够充裕的、它多的在前，没读数的最后；一样时保持账号表的顺序（sort 是稳定的）。返回能逐项比大小的数组
  // API 号（api 为真）不进服务器的自动挑号，只在账号表里照这套规矩排（它们也该一起往前排，至少排在用不了的号前面）：
  // 智谱这类订阅制的（余额那处存着 5 小时读数）照血条排，本周重置按它自己的 week_reset；
  // DeepSeek、中转站这类按 token 付费、没有额度窗口的不会用满，算作充裕、排在充裕的号里最后（它没有到期作废的额度，先用快重置的订阅号）；
  // 平台说没钱了的（balance.low）算作用光
  const ROOMY = 50;
  function rankKey(name, cant, api = false) {
    const bal = quota.balances[name], q = quotaCells(name), f = q.five;
    const blue = f ? f.bars.filter(b => b.key === 'ff' || b.key === 'wf').reduce((s, b) => s + b.w, 0) : 0;
    const green = f ? f.rest - (f.recent || 0) / 2 : 0;
    let key;
    if (f?.expired) key = [2, 0];   // 已到期的排最后（服务器 route_rows 不挑它，没有 route）
    else if (!api && quota.route[name]) key = quota.route[name];
    else if (!f) key = !api || (bal && 'five' in bal) ? [2, 0] : q.balance?.low ? [1, 0] : [0, Infinity];
    else if (green > ROOMY) {
      // 已经过了的重置时刻（新的一周还没读到）按 7 天一轮往后推；不知道的排在充裕的里面最后
      // 订阅在那之前就到期的按到期时刻排，已经到期的照旧（同 instance.week_end）
      const now = Date.now() / 1000, exp = quota.expires[name];
      let at = (bal ? bal.week_reset : quota.accounts[name]?.seven_day?.resets_at) || Infinity;
      while (at <= now) at += 7 * 86400;
      if (exp > now && exp < at) at = exp;
      key = [0, at];
    } else key = [1, -green];
    return [blue > 0.05 ? 0 : 1, cant ? 1 : 0, ...key];
  }
  const byRank = (x, y) => { for (let i = 0; i < x.length; i++) if (x[i] !== y[i]) return x[i] < y[i] ? -1 : 1; return 0; };

  // 半价要有公共绿条才有意义：已订完或绿条不足 1% 就不挂标签，自己的蓝条不算；没读数时不当成已经用完。
  function promoTag(name) {
    const tag = accountPromoTag(name);
    if (!tag || promoFactor(name, Date.now() / 1000) !== 0.5) return tag;
    const q = quotaCells(name);
    return q.weekOut || (q.five && q.five.green < 1) ? null : tag;
  }

  return { quota, loadQuota, refreshQuota, acctName, acctChip, quotaCells, hasBlue, promoTag, rankKey, byRank };
}
