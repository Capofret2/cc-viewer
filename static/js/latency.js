// 查看器端到端卡顿探针：只问现有的轻量配置接口，不改后端、不写服务器状态。
const { reactive, computed, onBeforeUnmount } = Vue;
import { api } from './util.js';

const AGE = 10 * 60 * 1000;
const EVERY = 3000;
const LIMIT = 220;

const toneOf = p => !p ? 'pending' : !p.ok ? 'bad' : p.ms <= 1000 ? 'good' : p.ms <= 3000 ? 'warn' : 'bad';

export const LatencyChart = {
  props: { samples: { type: Array, default: () => [] } },
  data: () => ({ hover: -1 }),
  computed: {
    points() {
      const from = Date.now() - AGE;
      return this.samples.filter(p => p.t >= from);
    },
    start() { return Date.now() - AGE; },
    end() { return Date.now(); },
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
    <svg class="latency-svg" viewBox="0 0 320 112" role="img" :aria-label="'最近十分钟查看器延迟，最高刻度 ' + max + ' 毫秒'">
      <line v-for="y in [24, 59, 94]" :key="y" class="latency-grid" x1="20" x2="300" :y1="y" :y2="y" vector-effect="non-scaling-stroke"></line>
      <text class="latency-axis-label" x="300" y="18" text-anchor="end">{{ max }}ms</text>
      <text class="latency-axis-label" x="20" y="108">0</text>
      <polyline v-for="(seg, i) in segments" :key="i" class="latency-line" :points="line(seg)" vector-effect="non-scaling-stroke"></polyline>
      <circle v-for="(p, i) in points" :key="p.t" :cx="x(p.t)" :cy="y(p)" r="3.5" class="latency-point" :class="tone(p)"></circle>
      <rect ref="hit" class="latency-hit" x="20" y="8" width="280" height="88" @pointermove="move" @pointerdown="move" @pointerleave="hover = -1"></rect>
      <circle v-if="hovered" class="latency-focus" :cx="x(hovered.t)" :cy="y(hovered)" r="6" :class="tone(hovered)"></circle>
    </svg>
    <div class="latency-axis"><span>10分钟前</span><span>现在</span></div>
    <div class="latency-recent" role="list" aria-label="最近几次探针结果"><span v-for="p in points.slice(-4).reverse()" :key="'r' + p.t" role="listitem"><i class="latency-mini" :class="tone(p)"></i>{{ time(p) }} · {{ text(p) }}</span></div>
  </div>`,
};

export function useLatency() {
  const latency = reactive({ samples: [], last: null, failures: 0, pending: false, lastError: '' });
  let timer = 0;

  const trim = now => {
    latency.samples = latency.samples.filter(p => now - p.t <= AGE);
    if (latency.samples.length > LIMIT) latency.samples.splice(0, latency.samples.length - LIMIT);
  };
  const probe = async () => {
    if (latency.pending) return;
    latency.pending = true;
    const started = performance.now();
    try {
      // 时间戳让每次地址都不同，配合现有配置接口避免浏览器或中间层复用旧回答。
      await api(`/api/config?__latency=${Date.now()}`);
      const p = { t: Date.now(), ms: Math.max(0, Math.round(performance.now() - started)), ok: true };
      latency.samples.push(p);
      latency.last = p;
      latency.failures = 0;
      latency.lastError = '';
    } catch (e) {
      const p = { t: Date.now(), ms: null, ok: false };
      latency.samples.push(p);
      latency.last = p;
      latency.failures += 1;
      latency.lastError = e?.message || '请求失败';
    } finally {
      trim(Date.now());
      latency.pending = false;
    }
  };

  probe();
  timer = setInterval(probe, EVERY);
  onBeforeUnmount(() => clearInterval(timer));

  const status = computed(() => {
    const tone = toneOf(latency.last);
    return tone === 'bad' && latency.failures >= 3 ? 'disconnected' : tone;
  });
  const label = computed(() => {
    if (!latency.last) return '检测中…';
    if (!latency.last.ok) return latency.failures >= 3 ? '断开' : '失败';
    return `${latency.last.ms}ms`;
  });
  const aria = computed(() => `查看器连接：${label.value}`);
  return { latency, latencyStatus: status, latencyLabel: label, latencyAria: aria, probeLatency: probe };
}
