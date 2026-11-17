// 上下文管理：「上下文」卡片和会话信息里点「管理上下文…」打开。后端见 ctxedit.py。
// 把思考、工具调用、工具结果从往后的上下文里隐藏：按类型（饼图里的那三类）、工具、大小、时间范围筛出来，
// 点「隐藏」只是记下，实际发送之前都不生效，记着的时候顶上有「撤销这次编辑」。生效以后不能恢复（解除先不做），界面上不给。
// 用户和 Claude 说的话能被回忆到，不隐藏，所以这里根本不列。记下以后缓存接不上，输入框那行提示照常会写（chat.js 的 cacheNote），
// 这里记下、撤销以后顺手重问一次冷热（tab.heat），不等它每 30 秒那一问。
const { reactive, computed, watch } = Vue;
import { api, kilo } from './util.js';

const KINDS = [['think', '思考', '#8a2272'], ['call', '工具调用', '#a07cf2'], ['result', '工具结果', '#f0861a']];   // 颜色同环形图
const SHOW = 200;   // 列表最多画这么多条（从大到小），隐藏时按全部符合条件的算

function when(s) {
  const d = new Date(s);
  if (isNaN(d)) return '';
  const p = n => String(n).padStart(2, '0');
  return `${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
}

export const CtxManage = {
  props: { tab: Object, open: Boolean },
  emits: ['close', 'jump'],
  setup(props, { emit }) {
    const st = reactive({ loading: false, error: '', data: null, busy: false, err: '' });
    const f = reactive({ kinds: ['think', 'call', 'result'], tool: '', min: 0, from: '', to: '' });

    async function load() {
      const t = props.tab;
      if (!t || t.fresh) return;
      Object.assign(st, { loading: true, error: '', err: '' });
      try {
        const data = await api(`/api/tabs/${t.id}/ctx-items`);
        if (props.tab === t) st.data = data;
      } catch (e) {
        st.error = `没有取到上下文：${e.message}`;
      }
      st.loading = false;
    }
    watch(() => props.open && props.tab?.id, v => { if (v) { st.data = null; load(); } }, { immediate: true });

    async function heatAgain() {   // 输入框那行提示跟着变（冷热由服务器算）
      const t = props.tab;
      try { t.heat = await api(`/api/tabs/${t.id}/heat`); } catch { /* 取不到不提醒，照旧等它自己那一问 */ }
    }

    const pending = computed(() => st.data?.pending || null);
    const pool = computed(() => {
      const gone = new Set(pending.value?.keys || []);
      return (st.data?.items || []).filter(x => !gone.has(x.k));
    });
    const tools = computed(() => [...new Set(pool.value.filter(x => x.tool).map(x => x.tool))].sort());
    // 除了类型以外的条件（工具、大小、时间）筛过的：类型那几颗按钮上的条数和大小按它算
    const cond = computed(() => {
      const a = f.from ? Date.parse(f.from) : null, b = f.to ? Date.parse(f.to) : null;   // datetime-local 按本机时间解析
      const min = Math.max(0, Number(f.min) || 0) * 1000;
      return pool.value.filter(x => (!f.tool || x.tool === f.tool) && x.t >= min
        && (a == null || Date.parse(x.at) >= a) && (b == null || Date.parse(x.at) <= b));
    });
    const byKind = computed(() => Object.fromEntries(KINDS.map(([k]) => {
      const xs = cond.value.filter(x => x.kind === k);
      return [k, { n: xs.length, t: xs.reduce((s, x) => s + x.t, 0) }];
    })));
    const matched = computed(() => cond.value.filter(x => f.kinds.includes(x.kind)).sort((p, q) => q.t - p.t));
    const shown = computed(() => matched.value.slice(0, SHOW));
    const sum = computed(() => matched.value.reduce((s, x) => s + x.t, 0));

    function toggleKind(k) {
      f.kinds = f.kinds.includes(k) ? f.kinds.filter(x => x !== k) : [...f.kinds, k];
    }
    function clearTime() { f.from = ''; f.to = ''; }

    async function hide() {
      const keys = matched.value.map(x => x.k);
      if (!keys.length || st.busy) return;
      Object.assign(st, { busy: true, err: '' });
      try {
        const r = await api(`/api/tabs/${props.tab.id}/ctx-hide`, { method: 'POST', body: { keys } });
        st.data = { ...st.data, pending: r.pending };
        heatAgain();
      } catch (e) {
        st.err = `没有记下：${e.message}`;
      }
      st.busy = false;
    }
    async function undo() {
      if (st.busy) return;
      Object.assign(st, { busy: true, err: '' });
      try {
        await api(`/api/tabs/${props.tab.id}/ctx-hide`, { method: 'DELETE' });
        st.data = { ...st.data, pending: null };
        heatAgain();
      } catch (e) {
        st.err = `没有撤销：${e.message}`;
      }
      st.busy = false;
    }
    const kindText = p => KINDS.filter(([k]) => p?.kinds?.[k]).map(([k, name]) => `${name} ${p.kinds[k]} 项`).join('、');
    const rowName = x => x.kind === 'think' ? x.label.replace(/^\d\d:\d\d /, '') : `${x.tool} · ${x.what}`;
    function jump(x) { if (x.s != null) emit('jump', x.s); }

    return { st, f, KINDS, pending, pool, tools, byKind, matched, shown, sum, SHOW, toggleKind, clearTime, hide, undo,
             kindText, rowName, jump, when, kilo };
  },
  template: `<transition name="ctxm">
  <div v-if="open" class="mask over" @click.self="$emit('close')">
    <section class="picker ctxm">
      <header class="info-head">
        <strong>管理上下文</strong>
        <small v-if="st.data">现在约 {{ kilo(st.data.total) }}</small>
        <span class="head-btns"><button type="button" class="ico-btn ico-no ico-plain" aria-label="关闭" @click="$emit('close')"></button></span>
      </header>
      <div class="ctxm-body">
        <p class="ctxm-note">把思考、工具调用、工具结果从往后的上下文里隐藏，Claude 之后就看不到这些内容了。用户和 Claude 说的话不能隐藏。
          隐藏在下一次发送时生效，生效后不能恢复。</p>
        <transition name="ctxm-fold">
          <div v-if="pending" class="ctxm-pending">
            <p>已选好隐藏 {{ pending.n }} 项（{{ kindText(pending) }}），约 {{ kilo(pending.save) }}，下一次发送时生效。
              这一次缓存接不上，改动位置之后的上下文要重新写入。</p>
            <button class="mini" :disabled="st.busy" @click="undo">撤销这次编辑</button>
          </div>
        </transition>
        <transition name="ctxm-fold">
          <p v-if="!pending && st.data?.done" class="ctxm-done">{{ when(st.data.done.t * 1000) }} 隐藏过 {{ st.data.done.n }} 项。</p>
        </transition>
        <p v-if="st.loading && !st.data" class="empty">正在分析上下文…</p>
        <p v-if="st.error" class="error">{{ st.error }}</p>
        <template v-if="st.data">
          <div class="ctxm-filters">
            <div class="ctxm-kinds">
              <button v-for="[k, name, color] in KINDS" :key="k" type="button" class="chip ctxm-kind" :class="{ on: f.kinds.includes(k) }"
                      :style="{ '--k': color }" @click="toggleKind(k)">
                <i></i>{{ name }}<small>{{ byKind[k].n }} 项 · {{ kilo(byKind[k].t) }}</small>
              </button>
            </div>
            <label>工具
              <select v-model="f.tool"><option value="">全部</option><option v-for="t in tools" :key="t" :value="t">{{ t }}</option></select>
            </label>
            <label>每条至少 <input type="number" min="0" step="0.5" v-model="f.min"> k</label>
            <label>从 <input type="datetime-local" v-model="f.from"></label>
            <label>到 <input type="datetime-local" v-model="f.to"></label>
            <button v-if="f.from || f.to" type="button" class="mini" @click="clearTime">不限时间</button>
          </div>
          <p v-if="!pool.length" class="empty">{{ pending ? '能隐藏的都已经选好了' : '上下文里没有能隐藏的内容了' }}</p>
          <p v-else-if="!matched.length" class="empty">没有符合条件的</p>
          <transition-group v-else name="ctxm-row" tag="div" class="ctxm-list">
            <div v-for="x in shown" :key="x.k" class="ctxm-row" :class="{ go: x.s != null }" @click="jump(x)">
              <i :style="{ background: KINDS.find(k => k[0] === x.kind)[2] }"></i>
              <span class="ctxm-name">{{ rowName(x) }}</span>
              <span class="ctxm-at">{{ when(x.at) }}</span>
              <span class="ctxm-t">{{ kilo(x.t) }}</span>
            </div>
          </transition-group>
          <p v-if="matched.length > SHOW" class="ctxm-more">只列出最大的 {{ SHOW }} 项，隐藏时按全部 {{ matched.length }} 项算</p>
        </template>
        <p v-if="st.err" class="error">{{ st.err }}</p>
      </div>
      <footer v-if="st.data && matched.length" class="ctxm-foot">
        <span>符合条件 {{ matched.length }} 项，约 {{ kilo(sum) }}</span>
        <button class="primary" :disabled="st.busy" @click="hide">{{ st.busy ? '正在记下…' : '隐藏这 ' + matched.length + ' 项' }}</button>
      </footer>
    </section>
  </div>
  </transition>`,
};
