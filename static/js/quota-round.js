// 当前五小时额度：权限已经由服务器聚合；这里没有隐藏会话的编号、名字或内容。
// 没有 5 小时限额的号（weekOnly）服务器给的是从此刻往前 5 小时（rolling、start）：没有剩余那块，整圈 cap 是这段时间的合计。
// 采用强调色 + 灰色：剩余固定绿色，选中的一块蓝色，其余用编号和下方列表对应，不生成几十种颜色。
const { reactive, computed, watch } = Vue;
import { api } from './util.js';

export const roundPercent = v => v > 0 && v < 0.1 ? '<0.1%' : `${v.toFixed(1)}%`;
export const roundTime = s => new Date(s * 1000).toLocaleString('zh-CN', {
  month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit', hour12: false,
});

export function useQuotaRound() {
  const qr = reactive({ open: false, account: '', loading: false, error: '', data: null });
  let seq = 0, onOld = null;
  async function loadRound() {
    const id = ++seq, account = qr.account;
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
    Object.assign(qr, { open: true, account, data: null, error: '' });
    loadRound();
  }
  let resetTimer = 0;
  watch(() => [qr.open, qr.data?.reset], ([open, reset]) => {
    clearTimeout(resetTimer);
    if (!open || !reset) return;
    resetTimer = setTimeout(() => {
      // 不能把上一轮留在当前窗口里；先撤下旧图，再取新窗口，没读数就明确提示。
      qr.data = null;
      loadRound();
    }, Math.max(0, reset * 1000 - Date.now()) + 30);
  });
  const roundState = computed(() => qr.loading && !qr.data ? 'loading' : qr.error ? 'error' : qr.data?.status || 'loading');
  return { qr, openRound, loadRound, roundState, roundTime, roundPercent };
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
        // 整圆用两段弧，100% 的起点终点相同，单段弧画不出来。
        const path = s.percent >= this.cap ? 'M120 12A108 108 0 1 1 120 228A108 108 0 1 1 120 12Z'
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
