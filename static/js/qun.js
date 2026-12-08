// 群聊会话（服务器 groupchat.py）：会话组当成一个群聊，别的成员每轮最后那句、没交到这个会话的用户的话，
// 按时间插进这个会话的对话里（不写进会话记录，单独从 /api/tabs/{id}/qun 取）。
// - 插进来的 AI 气泡紧贴左边，样式学用户气泡，每个成员一个颜色（六套主题色循环，跳过用户当前那套），
//   头上一行是彩色小圆圈加号码、名字和时间（和 Claude 回复头上那行同位置），不影响气泡贴边；用户的话照用户气泡画，没有头像。
// - 气泡里是全文，照普通气泡渲染 Markdown 和公式；过长的照普通气泡收起，只露开头几行，点开看全文、再点收回
//   （给人看的不要「中间省略多少字」那份，截短只在拼给 AI 看时做）。
// - 右键（电脑）、长按（手机）头像，把 @号码 写进输入框；直接敲效果一样（服务器解析）。
const { reactive } = Vue;
import { api } from './util.js';

const THEME_ORDER = ['green', 'blue', 'purple', 'teal', 'pink', 'amber'];

// 成员 n 的配色：六套主题色按号码循环，跳过用户当前的主题（和用户自己的气泡分得开）
export function qunTone(n) {
  const mine = document.documentElement.dataset.theme || 'green';
  const pool = THEME_ORDER.filter(t => t !== mine);
  return 'qc-' + pool[(Math.max(1, n) - 1) % pool.length];
}

// 取这个会话页面上要插的群聊气泡；版本号没变不重取（apply 每次推送都会问）
export async function loadQun(tab, force = false) {
  const q = tab.qun;
  if (!q?.on) { tab.qunView = null; tab.qunV = null; tab.qunError = ''; return; }
  if (tab.qunLoading || (!force && (tab.qunV === q.v || Date.now() < (tab.qunRetryAt || 0)))) return;
  tab.qunLoading = true;
  const want = q.v, tid = tab.id;
  let ok = false;
  try {
    const v = await api(`/api/tabs/${tid}/qun`);
    if (tab.id !== tid || !tab.qun?.on) return;
    if (tab.qun.v !== want) { ok = true; return; }
    tab.qunView = v.on ? v : null;
    tab.qunV = want;
    tab.qunError = '';
    tab.qunRetryAt = 0;
    ok = true;
    if (v.on) await fillFull(tid, v.posts);
  } catch (e) {
    if (tab.id === tid && tab.qun?.on) {
      tab.qunError = `群聊消息未同步完整：${e.message}`;
      tab.qunRetryAt = Date.now() + 5000;
    }
  } finally {
    tab.qunLoading = false;
    if (ok && tab.qun?.on && tab.qun.v !== want) loadQun(tab);
  }
}

// 全文没有取到不能把截短的内容冒充全文；错误留在对应气泡，重试不影响其他消息。
const fullText = reactive({});
export const qunFullErrors = reactive({});
async function fillFull(tid, posts) {
  for (const p of posts || []) {
    const k = `${tid}:${p.i}`;
    if (!p.long || k in fullText) continue;
    try {
      const r = await api(`/api/tabs/${tid}/qun/full?i=${p.i}`);
      if (typeof r.text !== 'string') throw new Error('服务器未返回全文');
      fullText[k] = r.text;
      delete qunFullErrors[k];
    } catch (e) { qunFullErrors[k] = `全文加载失败：${e.message}`; }
  }
}
export const retryQunFull = row => fillFull(row.tid, [row.post]);

// 点开了的（过长、默认收起的气泡）：按这个会话、这一条记着，组件重建（往上补内容、标签页释放后重画）也不散
export const qunOpen = reactive({});   // `${tab.id}:${i}` → true
export function qunToggle(tid, post) {
  const k = `${tid}:${post.i}`;
  if (qunOpen[k]) delete qunOpen[k];
  else qunOpen[k] = true;
}

// 一轮的分界（同 tabs.js 的 cuts）：插进来的气泡落在一轮回复中间（Claude 正在干活时别人说的）时挪到这一轮后面，
// 不然会被收进工作过程块里看不见
const TURN_KINDS = new Set(['task', 'restart', 'meta', 'subreport', 'handoff', 'relay']);
const AI_ROWS = new Set(['call', 'text']);
const rowCache = new WeakMap();

// 对话行（tabs.js 的 calls 排好的）里按时间插进群聊气泡。手上这批前面还有没取的（offset）时，比第一行早的等翻上去再插；
// 底下卸掉了（cut）时，比最后一行晚的等回到底部再插
export function mergeQun(rows, tab) {
  const v = tab.qunView;
  if (!v?.posts?.length) return rows;
  const firstTs = tab.offset ? rows.find(r => r.ts)?.ts : null;
  let lastTs = null;
  if (tab.cut) for (let i = rows.length - 1; i >= 0; i--) if (rows[i].ts) { lastTs = rows[i].ts; break; }
  const posts = v.posts.filter(p => (!firstTs || p.ts >= firstTs) && (!lastTs || p.ts <= lastTs));
  if (!posts.length) return rows;
  const cache = rowCache.get(tab) || new Map(), next = new Map();
  const make = (p, prev, k) => {
    const seq = (prev ? prev.seq : -1) + 0.001 * (k + 1);
    const key = `${p.i}:${seq}:${p.text.length}`;
    let row = cache.get(key);
    if (!row) {
      const who = v.members.find(m => m.n === p.n);
      row = Object.freeze({ kind: 'qun', seq, ts: p.ts, post: p, name: who?.name || '', me: v.me, tid: tab.id });
    }
    next.set(key, row);
    return row;
  };
  // 先按时间排进去
  const merged = [];
  let k = 0;
  for (const r of rows) {
    while (k < posts.length && r.ts && posts[k].ts < r.ts) merged.push(['q', posts[k++]]);
    merged.push(['r', r]);
  }
  while (k < posts.length) merged.push(['q', posts[k++]]);
  // 再把落在一轮回复中间的挪到这一轮后面（下一句用户的话、下一个分界之前）
  const out = [], hold = [];
  let inRun = false, prev = null, n = 0;
  const put = p => { const row = make(p, prev, n++); out.push(row); };
  for (const [t, x] of merged) {
    if (t === 'q') { if (inRun) hold.push(x); else put(x); continue; }
    if (x.kind === 'user' || (TURN_KINDS.has(x.kind) && x.turn)) { hold.splice(0).forEach(put); inRun = false; }
    else if (AI_ROWS.has(x.kind)) inRun = true;
    out.push(x);
    prev = x;
    n = 0;
  }
  hold.forEach(put);
  rowCache.set(tab, next);
  return out;
}

// 气泡上写的字：用户在别的页面上说、没 @ 人的，写成 @ 那个页面的会话；成员回答用户的写 @用户
export function qunText(row) {
  const p = row.post, body = fullText[`${row.tid}:${p.i}`] ?? p.text;
  if (p.kind === 'user') return !p.at?.length && p.page && p.page !== row.me ? `@${p.page} ${body}` : body;
  return p.quiet ? `@用户 ${body}` : body;
}
