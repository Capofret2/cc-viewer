// 查看器端到端卡顿探针：问 /api/ping（服务器只回此刻，不做别的计算），不写服务器状态。
// 以前问 /api/config，每次都要服务器替这个人挑一遍默认号，开着的页面一多，光探针就把服务器压慢了。
// 后端还没有 /api/ping（没重启过的旧后端回 404）时，这个页面以后都改问 /api/config。
let PROBE = '/api/ping';
const { reactive, computed, onBeforeUnmount } = Vue;
import { api } from './util.js';
import { recordDiagnostic } from './screen-clock.js';

const AGE = 10 * 60 * 1000;
const EVERY = 3000;
const LIMIT = 220;
// 备用入口自动切换：配置了 window.__CC_FAILOVER_ENTRIES 时两个入口互为备用，探针 8 秒无响应记一次失败，连续失败达阈值后可倒计时跳转。
// 默认关闭自动跳转（AUTO_SWITCH / AUTO_BACK 为 false）：探针照常计时并展示连接状态，不自动跳走。
const TIMEOUT = 8000, SWITCH_AFTER = 3, COUNTDOWN = 5, AUTO_SWITCH = false, AUTO_BACK = false;
const ENTRIES = window.__CC_FAILOVER_ENTRIES || [];
const otherEntry = () => { const i = ENTRIES.indexOf(location.origin); return i < 0 ? '' : ENTRIES[1 - i]; };
// 切回主入口：启用 AUTO_BACK 且处于备用入口时，每 30 秒用 no-cors 探测主入口，401 也算连上；
// 连续 3 次连上就倒计时 5 秒原地跳回。点了取消，这个页面就不再提示切回；输入框里有没发出去的字时先不跳。
const BACK_EVERY = 30000, BACK_AFTER = 3;
const typing = () => [...document.querySelectorAll('textarea')].some(t => t.value.trim());

const toneOf = p => !p ? 'pending' : !p.ok ? 'bad' : p.ms <= 1000 ? 'good' : p.ms <= 3000 ? 'warn' : 'bad';
const statusOf = l => { const tone = toneOf(l.last); return tone === 'bad' && l.failures >= 3 ? 'disconnected' : tone; };
const labelOf = l => !l.last ? '检测中…' : !l.last.ok ? (l.failures >= 3 ? '断开' : '失败') : `${l.last.ms}ms`;

let nextChart = 0;
export const LatencyChart = {
  props: { samples: { type: Array, default: () => [] }, now: { type: Number, required: true } },
  data: () => ({ hover: -1, gradient: 'latency-height-' + ++nextChart }),
  computed: {
    points() { return this.samples.filter(p => p.t >= this.start); },
    // Date.now() 没有响应式依赖，会被 computed 永久缓存；时间轴与探测清理共用同一时刻。
    start() { return this.end - AGE; },
    end() { return this.now; },
    max() {
      const m = Math.max(0, ...this.points.filter(p => p.ok).map(p => p.ms));
      return Math.max(1000, Math.ceil(m / 500) * 500);
    },
    segments() {
      const out = [], cur = [];
      for (const p of this.points) {
        if (p.ok) cur.push(p);
        else if (cur.length) { out.push(cur.splice(0)); }
      }
      if (cur.length) out.push(cur);
      return out;
    },
    hovered() { return this.hover < 0 ? null : this.points[this.hover] || null; },
  },
  methods: {
    x(t) { return 20 + Math.max(0, Math.min(1, (t - this.start) / (this.end - this.start))) * 280; },
    y(p) { return p.ok ? 94 - p.ms / this.max * 70 : 94; },
    line(seg) { return seg.map(p => `${this.x(p.t).toFixed(1)},${this.y(p).toFixed(1)}`).join(' '); },
    tone(p) { return toneOf(p); },
    text(p) { return p.ok ? `${p.ms}ms` : '请求失败'; },
    time(p) { return new Date(p.t).toLocaleTimeString('zh-CN', { hour12: false }); },
    move(e) {
      const r = this.$refs.hit.getBoundingClientRect();
      if (!r.width || !this.points.length) return;
      const t = this.start + Math.max(0, Math.min(1, (e.clientX - r.left) / r.width)) * (this.end - this.start);
      let best = 0, dist = Infinity;
      this.points.forEach((p, i) => { const d = Math.abs(p.t - t); if (d < dist) { best = i; dist = d; } });
      this.hover = best;
    },
  },
  template: `<div class="latency-chart">
    <div class="latency-read" aria-live="polite"><template v-if="hovered"><b>{{ time(hovered) }}</b><span :class="tone(hovered)">{{ text(hovered) }}</span></template><span v-else>指向曲线查看具体时刻</span></div>
    <svg class="latency-svg" viewBox="-20 12 340 103" role="img" :aria-label="'最近十分钟的延迟（秒），纵轴上限 ' + max / 1000 + ' 秒；探测失败处断线'">
      <defs><linearGradient :id="gradient" gradientUnits="userSpaceOnUse" x1="0" y1="94" x2="0" y2="24">
        <stop offset="0" class="latency-low"/><stop :offset="Math.min(1, 1000 / max)" class="latency-low"/>
        <template v-if="max > 1000"><stop :offset="1000 / max" class="latency-mid"/><stop :offset="Math.min(1, 3000 / max)" class="latency-mid"/></template>
        <template v-if="max > 3000"><stop :offset="3000 / max" class="latency-high"/><stop offset="1" class="latency-high"/></template>
      </linearGradient></defs>
      <g v-for="v in [0, max / 2, max]" :key="v" :transform="'translate(0,' + (94 - v / max * 70) + ')'">
        <line class="latency-grid" x1="20" x2="300" y1="0" y2="0"/><text class="latency-axis-label" x="16" y="3" text-anchor="end">{{ v / 1000 }}秒</text>
      </g>
      <path class="latency-ruler" d="M20 24V94H300"/>
      <g v-for="n in [10, 8, 6, 4, 2, 0]" :key="n" :transform="'translate(' + x(end - n * 60000) + ',94)'">
        <line class="latency-ruler" y2="4"/><text class="latency-axis-label" y="16" text-anchor="middle">{{ n ? n + '分前' : '现在' }}</text>
      </g>
      <polyline v-for="(seg, i) in segments" :key="i" class="latency-line" :stroke="'url(#' + gradient + ')'" :points="line(seg)" vector-effect="non-scaling-stroke"></polyline>
      <line v-if="hovered" class="latency-guide" :x1="x(hovered.t)" :x2="x(hovered.t)" y1="24" y2="94"/>
      <rect ref="hit" class="latency-hit" x="20" y="24" width="280" height="70" @pointermove="move" @pointerdown="move" @pointerleave="hover = -1"></rect>
    </svg>
  </div>`,
};

// 顶栏的延迟小标签连同点开的卡片：单独成组件，探针每 3 秒改一次 latency 只重画这一颗。
// 以前写在根模板里，根组件读了 latency 里的字段，每 3 秒整页重画一遍（账号表 40 多行跟着重算），
// 避免根组件每 3 秒因读取延迟字段而触发整页重绘导致移动端滚动卡顿。
// latency 整个对象当 prop 传进来：根组件只取到对象本身、不读里面的字段，探针改数据时只有这里跟着重画
export const LatencyDd = {
  components: { LatencyChart },
  props: { latency: { type: Object, required: true }, on: Boolean },
  emits: ['toggle'],
  computed: {
    status() { return statusOf(this.latency); },
    label() { return labelOf(this.latency); },
  },
  template: `<div class="dd latency-dd" :class="{ on }">
    <button type="button" class="chip latency-chip" :class="status" :aria-label="'查看器连接：' + label"
            @click.stop="$emit('toggle')"><i class="latency-dot" aria-hidden="true"></i><span>{{ label }}</span></button>
    <div class="dd-panel latency-panel" role="dialog" aria-label="查看器卡顿详情">
      <div class="dd-title"><b>查看器卡顿</b><small>最近 10 分钟</small></div>
      <p class="latency-summary" :class="status"><i class="latency-dot" aria-hidden="true"></i><span>{{ label }}</span><small>{{ latency.failures ? '连续失败 ' + latency.failures + ' 次' : '端到端请求延迟' }}</small></p>
      <latency-chart :samples="latency.samples" :now="latency.now"></latency-chart>
      <p v-if="latency.lastError" class="latency-error">最近一次探测失败：{{ latency.lastError }}</p>
    </div>
  </div>`,
};

export function useLatency() {
  const latency = reactive({ samples: [], now: Date.now(), last: null, failures: 0, pending: false, lastError: '' });
  let timer = 0;
  const failover = reactive({ left: 0, cancelled: false, target: '', msg: '', back: false, backCancelled: false });
  let tick = 0;
  const stopCountdown = () => { clearInterval(tick); failover.left = 0; };
  const cancelFailover = () => { stopCountdown(); if (failover.back) failover.backCancelled = true; else failover.cancelled = true; };
  const countdown = (to, msg, back) => {
    Object.assign(failover, { target: to, left: COUNTDOWN, msg, back });
    tick = setInterval(() => {
      if (back && typing()) return;   // 正在打字就停在这一秒，等发出去或清空
      if (--failover.left <= 0) { clearInterval(tick); location.href = to + '/'; }
    }, 1000);
  };
  let backTimer = 0, backOk = 0;
  const probeBack = async () => {
    if (location.origin !== ENTRIES[1] || failover.left || failover.backCancelled) return;
    const ctl = new AbortController(), kill = setTimeout(() => ctl.abort(), TIMEOUT);
    try {
      await fetch(`${ENTRIES[0]}/?__back=${Date.now()}`, { mode: 'no-cors', cache: 'no-store', credentials: 'omit', signal: ctl.signal });
      backOk += 1;
      if (backOk >= BACK_AFTER && !failover.left) countdown(ENTRIES[0], '主入口已恢复', true);
    } catch { backOk = 0; } finally { clearTimeout(kill); }
  };

  const trim = now => {
    latency.now = now;
    latency.samples = latency.samples.filter(p => now - p.t <= AGE);
    if (latency.samples.length > LIMIT) latency.samples.splice(0, latency.samples.length - LIMIT);
  };
  const probe = async () => {
    if (latency.pending) return;
    latency.pending = true;
    const started = performance.now(), startedAt = Date.now();
    let serverTime = null, status = 0;
    const ctl = new AbortController();
    const kill = setTimeout(() => ctl.abort(), TIMEOUT);
    try {
      // 时间戳让每次地址都不同，避免浏览器或中间层复用旧回答。
      try {
        const reply = await api(`${PROBE}?__latency=${Date.now()}`, { signal: ctl.signal });
        serverTime = typeof reply?.t === 'number' ? reply.t : null;
      } catch (e) {
        if (PROBE !== '/api/ping' || e?.status !== 404) throw e;
        PROBE = '/api/config';
        await api(`${PROBE}?__latency=${Date.now()}`, { signal: ctl.signal });
      }
      status = 200;
      const p = { t: Date.now(), ms: Math.max(0, Math.round(performance.now() - started)), ok: true };
      latency.samples.push(p);
      latency.last = p;
      latency.failures = 0;
      latency.lastError = '';
      if (!failover.back) { stopCountdown(); failover.cancelled = false; }
    } catch (e) {
      status = e?.status || 0;
      const p = { t: Date.now(), ms: Math.max(0, Math.round(performance.now() - started)), ok: false };
      latency.samples.push(p);
      latency.last = p;
      latency.failures += 1;
      latency.lastError = ctl.signal.aborted ? `${TIMEOUT / 1000} 秒没有回应` : (e?.message || '请求失败');
      const to = otherEntry();
      if (AUTO_SWITCH && to && latency.failures >= SWITCH_AFTER && !failover.left && !failover.cancelled) {
        countdown(to, '当前入口连不上', false);
      }
    } finally {
      clearTimeout(kill);
      trim(Date.now());
      latency.pending = false;
      recordDiagnostic({ type: 'latency', start: startedAt, end: latency.last.t, ms: latency.last.ms, ok: latency.last.ok,
        status, timeout: ctl.signal.aborted, endpoint: PROBE, server: serverTime, failures: latency.failures });
    }
  };

  probe();
  timer = setInterval(probe, EVERY);
  if (AUTO_BACK && location.origin === ENTRIES[1]) backTimer = setInterval(probeBack, BACK_EVERY);
  onBeforeUnmount(() => { clearInterval(timer); clearInterval(tick); clearInterval(backTimer); });

  // 根模板里不要读这几个（读了探针每 3 秒就让整页重画），顶栏那颗用 LatencyDd
  const status = computed(() => statusOf(latency));
  const label = computed(() => labelOf(latency));
  const aria = computed(() => `查看器连接：${label.value}`);
  return { latency, latencyStatus: status, latencyLabel: label, latencyAria: aria, probeLatency: probe, failover, cancelFailover };
}
