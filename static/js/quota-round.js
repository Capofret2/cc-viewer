// 当前五小时额度：权限已经由服务器聚合；这里没有隐藏会话的编号、名字或内容。
// 没有 5 小时限额的号（weekOnly）服务器给的是从此刻往前 5 小时（rolling、start）：没有剩余那块，整圈 cap 是这段时间的合计。
// 采用强调色 + 灰色：剩余固定绿色，选中的一块蓝色，其余用编号和下方列表对应，不生成几十种颜色。
const { reactive, computed, watch } = Vue;
import { api } from './util.js';

export const roundPercent = v => v > 0 && v < 0.1 ? '<0.1%' : `${v.toFixed(1)}%`;
export const roundTime = s => new Date(s * 1000).toLocaleString('zh-CN', {
  month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit', hour12: false,
});

// poolsOf(号)：这个号的额度分几个池就给 [[池键, 名字], ...]（反重力号分 Gemini、Claude/GPT 两个池，各画一张饼图），不分池是 null
export function useQuotaRound(poolsOf = () => null) {
  // pools：分池的号各池一份 {key, label, loading, error, data}，和不分池的 data 同样的内容
  const qr = reactive({ open: false, account: '', loading: false, error: '', data: null, pools: null });
  let seq = 0, onOld = null;
  async function loadPool(p, id) {
    p.loading = true;
    p.error = '';
    try {
      const data = await api(`/api/quota/${encodeURIComponent(p.key)}/round`);
      if (id === seq) p.data = data;
    } catch (e) {
      if (id === seq) { p.data = null; p.error = `本轮额度加载失败：${e.message}`; }
    } finally {
      if (id === seq) p.loading = false;
    }
  }
  async function loadRound() {
    const id = ++seq, account = qr.account;
    if (qr.pools) {   // 两个池同时取，各自出结果，一个出错不挡另一个
      qr.loading = true;
      await Promise.all(qr.pools.map(p => loadPool(p, id)));
      if (id === seq) qr.loading = false;
      return;
    }
    qr.loading = true;
    qr.error = '';
    try {
      const data = await api(`/api/quota/${encodeURIComponent(account)}/round`);
      if (id === seq) qr.data = data;
    } catch (e) {
      if (id === seq) {
        qr.data = null;
        // 旧后端没有这个接口（FastAPI 的「Not Found」）：照旧打开预定。不靠额度接口带的标记先判断，
        // 那个标记要等下一次取额度才更新，查看器刚重启时长按会一直走旧路
        if (e.status === 404 && e.message === 'Not Found' && onOld) { qr.open = false; onOld(); return; }
        qr.error = `本轮额度加载失败：${e.message}`;
      }
    } finally {
      if (id === seq) qr.loading = false;
    }
  }
  function openRound(account, old = null) {
    onOld = old;
    const pools = poolsOf(account);
    Object.assign(qr, { open: true, account, data: null, error: '',
                        pools: pools ? pools.map(([key, label]) => ({ key, label, loading: false, error: '', data: null })) : null });
    loadRound();
  }
  let resetTimer = 0;
  // 分池的号按最早重置的那个池算，到点两个池一起重取
  const nextReset = () => qr.pools ? Math.min(...qr.pools.map(p => p.data?.reset || Infinity)) : qr.data?.reset;
  watch(() => [qr.open, nextReset()], ([open, reset]) => {
    clearTimeout(resetTimer);
    if (!open || !reset || reset === Infinity) return;
    resetTimer = setTimeout(() => {
      // 不能把上一轮留在当前窗口里；先撤下旧图，再取新窗口，没读数就明确提示。
      qr.data = null;
      for (const p of qr.pools || []) p.data = null;
      loadRound();
    }, Math.max(0, reset * 1000 - Date.now()) + 30);
  });
  const roundState = computed(() => qr.loading && !qr.data ? 'loading' : qr.error ? 'error' : qr.data?.status || 'loading');
  const poolState = p => p.loading && !p.data ? 'loading' : p.error ? 'error' : p.data?.status || 'loading';
  return { qr, openRound, loadRound, roundState, poolState, roundTime, roundPercent };
}

export const QuotaPie = {
  // cap：整圈是多少（套餐更大的号是 100 × 倍数，Max 5x 整圈 500%，quota_round.current 给的）；各块的百分比照写，按它折成角度
  props: { slices: { type: Array, required: true }, cap: { type: Number, default: 100 } },
  data: () => ({ selected: 0 }),
  computed: {
    parts() {
      let angle = -Math.PI / 2;
      return this.slices.map((s, i) => {
        const sweep = s.percent / this.cap * 2 * Math.PI, end = angle + sweep, mid = angle + sweep / 2;
        const x = a => 120 + 108 * Math.cos(a), y = a => 120 + 108 * Math.sin(a);
        // 整圆用两段弧，100% 的起点终点相同，单段弧画不出来。留十亿分之一的容差：只有一块时服务器的 used * w / total
        // 会算成 99.99999999999999 这样差一丁点的数，按单段弧画起点终点重合、整块空白。
        const path = s.percent >= this.cap * (1 - 1e-9) ? 'M120 12A108 108 0 1 1 120 228A108 108 0 1 1 120 12Z'
          : `M120 120L${x(angle)} ${y(angle)}A108 108 0 ${sweep > Math.PI ? 1 : 0} 1 ${x(end)} ${y(end)}Z`;
        angle = end;
        return { ...s, i, path, x: 120 + 74 * Math.cos(mid), y: 120 + 74 * Math.sin(mid) };
      });
    },
    active() { return this.parts[this.selected] || this.parts[0]; },
  },
  methods: { pct: roundPercent },
  template: `<div class="round-chart">
    <svg viewBox="0 0 240 240" class="round-pie" role="img" aria-label="本轮额度占比，完整数值见下方列表">
      <template v-for="s in parts" :key="s.i"><path v-if="s.percent > 0" :d="s.path" class="round-slice"
        :class="{ remaining: s.kind === 'remaining', on: selected === s.i }" @pointerenter="selected = s.i" @click="selected = s.i"/>
        <text v-if="s.percent >= cap / 20":x="s.x" :y="s.y" class="round-label">{{ s.i + 1 }}</text></template>
    </svg>
    <div class="round-read" aria-live="polite"><transition name="side-subs-text" mode="out-in"><span :key="selected">{{ active?.name }} · {{ active ? pct(active.percent) : '' }}</span></transition></div>
    <div class="round-legend" role="list" aria-label="名称和本轮占比">
      <button v-for="s in parts" :key="s.i" type="button" role="listitem" class="round-row" :class="{ on: selected === s.i }"
        @pointerenter="selected = s.i" @focus="selected = s.i" @click="selected = s.i">
        <span class="round-key" :class="{ remaining: s.kind === 'remaining' }">{{ s.i + 1 }}</span>
        <span class="round-name">{{ s.name }}</span><b>{{ pct(s.percent) }}</b>
      </button>
    </div>
  </div>`,
};
