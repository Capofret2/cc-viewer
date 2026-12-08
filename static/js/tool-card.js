// 工具卡片：请求气泡里一行灰字细条，点那一行或眼睛就在细条底下展开一张卡片（命令、对比、结果），再点收起
import { vMd, whyNot } from './markdown.js';

// 工具卡片头上写的那句（导出给 item-row.js：工作过程里收成一行的一步，没有文字时拿第一个工具的这句）
export const TOOL_HEAD = {
  Bash: i => i.description || i.command,
  Read: i => i.file_path, Write: i => i.file_path, Edit: i => i.file_path,
  NotebookEdit: i => i.notebook_path,
  Grep: i => `${i.pattern}  ${i.path || ''}`, Glob: i => i.pattern,
  WebFetch: i => i.url, WebSearch: i => i.query, ToolSearch: i => i.query,
  Agent: i => i.description, Task: i => i.description, Skill: i => i.skill,
  // 反重力（agy）自己那套工具里，换不成 Claude 同类的那几个（换得成的见下面的 asClaude）
  manage_task: i => [i.Action, i.TaskId].filter(Boolean).join(' '), manage_subagents: i => i.Action,
  schedule: i => i.Prompt, send_message: i => i.Message, enter_plan_mode: i => i.reason,
  ask_question: i => (i.questions || []).map(q => q.question).join('；'),
};

// 反重力的工具名和参数跟 Claude Code 不一样（run_command 的 CommandLine、read_file 的 Path……），认不出就只剩一个工具名、点开什么都没有。
// 换得成 Claude 同类的就换过去，图标、头上那句、卡片里画什么、收成一行时的动词都照同类走；卡片上写的名字还是原名。
// agy 交给查看器的参数是精简过的（write_file、edit_file 只有路径，没有内容），没有的就不画
const num = v => (Number.isFinite(Number(v)) && v !== '' && v != null ? Number(v) : null);
const AGY_AS = {
  run_command: i => ['Bash', { command: i.CommandLine, description: i.toolSummary }],
  read_file: i => {
    const a = num(i.StartLine), b = num(i.EndLine);
    return ['Read', { file_path: i.Path, ...(a != null ? { offset: a } : {}), ...(a != null && b != null && b >= a ? { limit: b - a + 1 } : {}) }];
  },
  write_file: i => ['Write', { file_path: i.Path, ...(typeof i.Content === 'string' ? { content: i.Content } : {}) }],
  edit_file: i => (Array.isArray(i.Edits)
    ? ['MultiEdit', { file_path: i.Path, edits: i.Edits.map(e => ({ old_string: e.Target, new_string: e.Replacement })) }]
    : ['Edit', { file_path: i.Path, ...(typeof i.Target === 'string' ? { old_string: i.Target, new_string: i.Replacement ?? '' } : {}) }]),
  search_web: i => ['WebSearch', { query: i.query, ...(i.domain ? { domain: i.domain } : {}) }],
  update_steps: i => ['TodoWrite', { todos: (i.steps || []).map(s => ({ content: s.title, status: s.status === 'done' ? 'completed' : s.status })) }],
  invoke_subagent: i => {
    const subs = Array.isArray(i.subagents) ? i.subagents : [i];
    const prompt = subs.map(s => s.Prompt).filter(Boolean).join('\n\n---\n\n');
    return ['Agent', { description: subs.map(s => s.Role || s.TypeName).filter(Boolean).join('、'), ...(prompt ? { prompt } : {}) }];
  },
};
const asCache = new WeakMap();
// 一个工具条目按 Claude 同类看：{ name, input }；不用换的原样给。条目冻结不变，算过的按条目记住
export function asClaude(item) {
  if (asCache.has(item)) return asCache.get(item);
  const to = AGY_AS[item.name];
  let v = { name: item.name, input: item.input || {} };
  if (to) {
    try {
      const [name, input] = to(item.input || {});
      v = { name, input: Object.fromEntries(Object.entries(input).filter(([, x]) => x !== undefined && x !== null)) };   // 没给的项不留空键
    } catch { /* 参数长得不对就照原样 */ }
  }
  asCache.set(item, v);
  return v;
}
// 反重力的工具调用编号：「<会话编号>_<步号>」（agy_print.tool_id）
const isAgy = item => /^[0-9a-f-]{36}_\d+$/.test(item?.id || '');

const DiffView = {
  props: ['before', 'after'],
  computed: {
    lines() {
      return Diff.diffLines(this.before || '', this.after || '').flatMap(part => {
        const sign = part.added ? '+' : part.removed ? '-' : ' ';
        let rows = part.value.replace(/\n$/, '').split('\n');
        if (sign === ' ' && rows.length > 6) rows = [...rows.slice(0, 3), '⋯', ...rows.slice(-3)];
        return rows.map(text => ({ sign, text }));
      });
    },
  },
  template: `<pre class="diff"><div v-for="(l, i) in lines" :key="i" :class="'d' + l.sign">{{ l.sign }} {{ l.text }}</div></pre>`,
};

// 工具名左边那个小图标：都是 16×16 的线条图，跟站里其他图标一路画法，不用表情符号（也导出给收成一行的一步，写成「图标×次数」）
export const TOOL_ICON = {
  Bash: 'M3.5 5L6 7.5 3.5 10M7.5 11.5h5',                                  // 终端提示符
  Read: 'M4 2.5h5l3 3v8H4zM9 2.5v3h3',                                     // 文件
  Write: 'M3.5 12.5l.8-2.6 6.4-6.4 1.8 1.8-6.4 6.4zM9.5 4.5l2 2',          // 笔
  Edit: 'M3.5 12.5l.8-2.6 6.4-6.4 1.8 1.8-6.4 6.4zM9.5 4.5l2 2',
  MultiEdit: 'M2.5 11.5l.7-2.2 5.6-5.6 1.5 1.5-5.6 5.6zM11 9.5l2.5 2.5M11 12l2.5-2.5',
  NotebookEdit: 'M4 2.5h8v11H4zM6.5 2.5v11M8.5 6h2M8.5 9h2',               // 笔记本
  Grep: 'M7 10.5a3.5 3.5 0 100-7 3.5 3.5 0 000 7zM9.6 9.6l3 3',            // 放大镜
  Glob: 'M8 3v10M3.7 5.5l8.6 5M12.3 5.5l-8.6 5',                           // 通配星号
  WebFetch: 'M8 2.5a5.5 5.5 0 100 11 5.5 5.5 0 000-11zM2.5 8h11M8 2.5c1.6 1.8 1.6 9.2 0 11M8 2.5c-1.6 1.8-1.6 9.2 0 11',
  WebSearch: 'M7 10.5a3.5 3.5 0 100-7 3.5 3.5 0 000 7zM9.6 9.6l3 3M3.5 7h7',
  ToolSearch: 'M7 10.5a3.5 3.5 0 100-7 3.5 3.5 0 000 7zM9.6 9.6l3 3M3.5 7h7',
  Agent: 'M4 4h3.2v3.2H4zM8.8 4H12v3.2H8.8zM4 8.8h3.2V12H4zM8.8 8.8H12V12H8.8',   // 分头去做
  Task: 'M4 4h3.2v3.2H4zM8.8 4H12v3.2H8.8zM4 8.8h3.2V12H4zM8.8 8.8H12V12H8.8',
  TodoWrite: 'M3 5l1.4 1.4L7 3.8M3 11.2l1.4 1.4L7 10M9.5 5.2h3.5M9.5 11.4h3.5',   // 清单打勾
  Skill: 'M9 2.5L4.5 9H7.5l-.5 4.5L11.5 7H8.5z',                           // 闪电
};
export const ICON_OTHER = 'M8 2.5l5 2.8v5.4L8 13.5 3 10.7V5.3z';   // 认不出的工具：一个六边形

// 一段时长写成人话：56 毫秒 / 3.3 秒 / 2 分 5 秒
// Bash 跑得快（不到 10 秒）就不写用时，把地方让给中文描述
const SPENT_MIN = 10000;
function spentText(ms) {
  if (!(ms >= 0)) return '';
  if (ms < 1000) return `${ms} 毫秒`;
  if (ms < 60000) return `${(ms / 1000).toFixed(1)} 秒`;
  const m = Math.floor(ms / 60000);
  return `${m} 分 ${Math.round((ms - m * 60000) / 1000)} 秒`;
}

const PEEK_EDGE = 8;   // 点开的卡片离对话区底边至少留这么多

// Edit / MultiEdit 加几减几，Write 加几；和展开后的对比用同一套逐行比对。
// 逐行比对不便宜，算过的按条目记住：条目是冻结不变的，弱引用表会跟着条目一起释放
const deltaCache = new WeakMap();
function deltaOf(item) {
  if (deltaCache.has(item)) return deltaCache.get(item);
  const v = asClaude(item), value = countDelta(v, v.input);
  deltaCache.set(item, value);
  return value;
}
function countDelta(item, input) {
  const count = s => (s ? s.replace(/\n$/, '').split('\n').length : 0);
  if (item.name === 'Write') return typeof input.content === 'string' ? { add: count(input.content) } : null;   // 没给内容的（agy）不写「+0」
  const edits = item.name === 'Edit' ? ('old_string' in input ? [input] : []) : item.name === 'MultiEdit' ? input.edits || [] : [];
  if (!edits.length) return null;
  let add = 0, del = 0;
  for (const e of edits) {
    for (const part of Diff.diffLines(e.old_string || '', e.new_string || '')) {
      if (part.added) add += part.count;
      else if (part.removed) del += part.count;
    }
  }
  return { add, del };
}

// 结果区的标题：只有图没有字的（Read 读图片）不写「1 行」
const resultHead = r => {
  const head = [r.error ? '出错了' : '结果'];
  if (r.text || !r.images) head.push(`${r.text.split('\n').length} 行`);
  if (r.images) head.push(`${r.images.length} 张图`);
  return head.join(' · ');
};

const kb = n => n >= 1 << 20 ? `${(n / (1 << 20)).toFixed(1)}MB` : `${Math.max(1, Math.round(n / 1024))}KB`;

// 工具结果里的图：一张一行折叠条，写着格式、尺寸、大小。用户点开那一张才生成图片去取，没点开一个字节都不传；
// 取过的由浏览器缓存（接口给了长期缓存），再收起展开不会重传
const ResultShots = {
  props: ['images'],
  data: () => ({ shown: {}, why: {} }),
  methods: {
    label(im) {
      return ['图片', (im.type || '').replace('image/', '').toUpperCase(),
              im.w && `${im.w}×${im.h}`, im.bytes && kb(im.bytes)].filter(Boolean).join(' · ');
    },
    onToggle(i, e) { if (e.target.open) this.shown[i] = true; },
    async onError(i, im) { this.why[i] = await whyNot(im.url); },
  },
  template: `
    <div class="shots">
      <template v-for="(im, i) in images" :key="i">
        <small v-if="!im.url" class="shot-err">图片无法显示：{{ im.why }}</small>
        <details v-else class="shot" @toggle="onToggle(i, $event)">
          <summary>{{ label(im) }}</summary>
          <small v-if="why[i]" class="shot-err">图片无法显示：{{ why[i] }}</small>
          <img v-else-if="shown[i]" :src="im.url" @error="onError(i, im)">
        </details>
      </template>
    </div>`,
};

export const ToolCard = {
  props: ['item', 'result'],
  components: { DiffView, ResultShots },
  directives: { md: vMd },
  inject: { menu: { default: null } },
  // open：卡片点开着；sinking：正在收起，细条那一行先挪回原位、写全的描述缩回去，外层才量得到收起的高度。
  // resultOpen：结果区被用户点着收起 / 展开过；没点过时出错就展开（点开卡片时一律展开）
  data: () => ({ open: false, resultOpen: null, sinking: false }),
  methods: {
    // 点开的卡片要是有一截掉在屏幕外，就把对话区往下带一点；
    // 但顶部不能带出去，宁可露不全也要让卡片的开头还看得见
    reveal(card) {
      const log = this.$el.closest('.log');
      if (!card || !log) return;
      const r = card.getBoundingClientRect(), box = log.getBoundingClientRect();
      const over = r.bottom - box.bottom + PEEK_EDGE;      // 下面超出了多少
      const room = r.top - box.top - PEEK_EDGE;            // 上面还能让出多少
      const by = Math.min(over, Math.max(0, room));
      if (by > 2) log.scrollBy({ top: by, behavior: 'smooth' });
    },
    // 点细条那一行：不让 details 自己展开，和点眼睛一样（点一下就展开，不用先选中）
    onSummary(e) {
      e.preventDefault();
      this.toggle();
    },
    // 点开：卡片就地出现，外层从细条高平滑长到「细条 + 卡片」，把后面的内容推开；
    // 收起：外层缩回细条高，后面的内容跟上来，缩完卡片才拿掉
    toggle() {
      clearTimeout(this.pinTimer);
      const wrap = this.$el;
      if (this.open) {
        wrap.style.height = `${wrap.getBoundingClientRect().height}px`;
        wrap.style.overflow = 'hidden';
        this.sinking = true;
        // 等描述缩回去再量细条，量到的才是收起后的高度，不然缩完还会再跳一下
        this.$nextTick(() => {
          const to = this.$refs.card.getBoundingClientRect().height;
          void wrap.offsetHeight;   // 先坐实起点，不然和下一步同帧，动画会被跳过
          wrap.style.transition = 'height 0.2s ease';
          wrap.style.height = `${to}px`;
          this.pinTimer = setTimeout(() => {
            this.open = this.sinking = false;
            wrap.style.height = wrap.style.transition = wrap.style.overflow = '';
          }, 220);
        });
        return;
      }
      const strip = this.$refs.card.getBoundingClientRect().height;
      this.resultOpen = true;   // 点开就连结果一起看
      this.open = true;
      this.$nextTick(() => {
        const full = wrap.getBoundingClientRect().height;
        wrap.style.height = `${strip}px`;
        wrap.style.overflow = 'hidden';
        void wrap.offsetHeight;
        wrap.style.transition = 'height var(--lift-ms) var(--lift-ease)';
        wrap.style.height = `${full}px`;
        this.pinTimer = setTimeout(() => {
          wrap.style.height = wrap.style.transition = wrap.style.overflow = '';
          this.reveal(this.$refs.slimCard);
        }, 260);
      });
    },
    onResultToggle(e) { this.resultOpen = e.target.open; },
    resultHead,
    // 工具卡片上的菜单：有什么就给什么，最后总兜底一个完整输入参数
    onMenu(e) {
      const i = this.input, items = [];
      const path = i.file_path || i.notebook_path || i.path;
      if (i.command) items.push({ icon: 'terminal', label: '复制命令', run: () => this.menu.copy(i.command, '命令') });
      if (path) items.push({ icon: 'folder', label: '复制文件路径', run: () => this.menu.copy(path, '路径') });
      if (this.result?.text) {
        items.push({ icon: this.result.error ? 'alert' : 'lines', label: this.result.error ? '复制错误信息' : '复制结果',
                     hint: `${this.result.text.split('\n').length} 行`,
                     run: () => this.menu.copy(this.result.text, '结果') });
      }
      items.push({ icon: 'braces', label: '复制输入参数', hint: 'JSON', run: () => this.menu.copy(this.json, '参数') });
      this.menu.open(e, items);
    },
  },
  computed: {
    // 电脑上右键；手机上安卓长按、iPhone 和 iPad 双击（menu.js 的 on）
    menuEvents() { return this.menu ? this.menu.on(this.onMenu) : {}; },
    showResult() { return this.resultOpen ?? !!this.result?.error; },
    // as：按 Claude 同类看的名字和参数（反重力的工具换过去，见 asClaude）；kind 是同类的名字，卡片上照旧写 item.name
    as() { return asClaude(this.item); },
    kind() { return this.as.name; },
    input() { return this.as.input; },
    icon() { return TOOL_ICON[this.kind] || ICON_OTHER; },
    head() { return (TOOL_HEAD[this.kind] || (() => ''))(this.input) || ''; },
    // 原始参数不能因适配时没识别出字段而藏掉；agy 单参数（常见的是路径）也在展开后显示。
    showJson() {
      const n = Object.keys(this.item.input || {}).length;
      return n > 1 || (n === 1 && (isAgy(this.item) || !TOOL_HEAD[this.kind]));
    },
    // 空记录不画空结果框，也不把未记录正文误说成工具实际没有输出。
    noOutput() {
      const r = this.result;
      if (!r || r.text || r.images) return '';
      if (r.error) return '出错了，没有错误信息';
      return isAgy(this.item) ? '这条调用记录没有结果正文' : '没有输出';
    },
    status() { return !this.result ? 'wait' : this.result.error ? 'err' : 'ok'; },
    json() { return JSON.stringify(this.item.input || {}, null, 2); },   // 原样的参数（反重力的也写原名原参数）
    // Read 读了几行，不用展开就能看到；只读了一部分时带上文件总行数
    lines() {
      const l = this.result?.lines;
      if (!l) return '';
      return l.total && l.total !== l.num ? `${l.num} 行 / 共 ${l.total}` : `${l.num} 行`;
    },
    // Bash 右边写这条命令跑了多久：工具调用的时间到结果写回记录的时间，不到 10 秒不写
    spent() {
      if (this.kind !== 'Bash' || !this.item.ts || !this.result?.ts) return '';
      const ms = new Date(this.result.ts) - new Date(this.item.ts);
      return ms >= SPENT_MIN ? spentText(ms) : '';
    },
    // Edit / MultiEdit 加几减几，Write 加几；算过的按条目记住
    delta() { return deltaOf(this.item); },
  },
  // 细条用 details 只是为了 summary 的读屏和键盘语义，展开由 onSummary 接管，details 自己永远不开；
  // 眼睛在最右边，和点那一行一样
  template: `
    <div class="tool-wrap" :class="[status, { open, sinking, bash: kind === 'Bash' }]" v-on="menuEvents">
      <button type="button" class="peek-btn" aria-label="展开" @click.prevent.stop="toggle">
        <svg viewBox="0 0 16 16"><path d="M1.5 8S4 3.5 8 3.5 14.5 8 14.5 8 12 12.5 8 12.5 1.5 8 1.5 8z"/><circle cx="8" cy="8" r="2"/></svg>
      </button>
      <details ref="card" class="tool" :class="status">
        <summary @click="onSummary"><small v-if="lines" class="lines">{{ lines }}</small><small v-else-if="delta" class="lines"><span class="plus">+{{ delta.add }}</span><span v-if="'del' in delta" class="minus"> −{{ delta.del }}</span></small><small v-else-if="spent" class="lines">{{ spent }}</small><svg class="ticon" viewBox="2 2 12 12"><path :d="icon"/></svg><span class="tline"><b>{{ item.name }}</b><span class="head">{{ head }}</span></span>
          <i v-if="status === 'wait'">运行中…</i></summary>
      </details>
      <!-- 点开后细条下面的圆角卡片，落在页面里占位 -->
      <div v-if="open" ref="slimCard" class="slim-card" :class="status">
        <pre v-if="kind === 'Bash'"><code>{{ input.command }}</code></pre>
        <diff-view v-else-if="kind === 'Edit' && 'old_string' in input" :before="input.old_string" :after="input.new_string"></diff-view>
        <template v-else-if="kind === 'MultiEdit' && input.edits?.length">
          <diff-view v-for="(e, k) in input.edits" :key="k" :before="e.old_string" :after="e.new_string"></diff-view>
        </template>
        <diff-view v-else-if="kind === 'Write' && typeof input.content === 'string'" before="" :after="input.content"></diff-view>
        <div v-else-if="input.prompt && !input.url" class="md" v-md="input.prompt"></div>
        <div v-else-if="typeof input.plan === 'string' && input.plan" class="md" v-md="input.plan"></div>
        <ul v-else-if="kind === 'TodoWrite'" class="todos">
          <li v-for="t in input.todos" :class="t.status">{{ t.content }}</li>
        </ul>
        <pre v-else-if="showJson"><code>{{ json }}</code></pre>
        <small v-if="noOutput" class="res-none">{{ noOutput }}</small>
        <details v-else-if="result" class="result" :open="showResult" @toggle="onResultToggle">
          <summary>{{ resultHead(result) }}</summary>
          <!-- 左边那道状态色竖条画在外面这层上：结果长了 pre 自己会滚，画在 pre 里会跟着内容滚走 -->
          <div v-if="result.text || !result.images" class="res-text"><pre>{{ result.text }}</pre></div>
          <result-shots v-if="result.images" :images="result.images"></result-shots>
        </details>
      </div>
    </div>`,
};
