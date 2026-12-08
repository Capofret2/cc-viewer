// 边生成边推的正文草稿：Claude 正在写、还没写进会话记录的那段（服务器 convo/chat.py 的 Driver._draft 攒字，core/push.py 的 push_draft
// 直接推给订阅时带了 draft=1 的连接）。只画临时气泡（index.html 的 .row.drafting），不进 items、不算推送编号，记录里出现同一段就撤掉。
// 都是纯函数：tabs.js 调，tests/check_draft_1120.mjs 也直接调。
// 标签页手上的草稿 tab.drafting：[{ mid 回复编号, k 这条回复的第几个文字块, text 到此刻的字, n 收到几个字（按 Unicode 字符数，和服务器一样）,
//   view 给 v-md 的条目（每次变了换一个新对象：markdown.js 按对象缓存渲染结果） }]

const count = s => { let n = 0; for (const _ of s) n++; return n; };   // eslint-disable-line no-unused-vars
const LOOK_BACK = 400;   // 只往回看这么多条：正在写的回复总在末尾

// 记录里这条回复的第 k 个文字块到了没有：同一个回复编号的正文条目（不算思考里带字的过渡话 thought）数到第 k 个，或者有一条字一模一样
export function landed(items, mid, k, text) {
  let n = 0;
  for (let i = items.length - 1; i >= Math.max(0, items.length - LOOK_BACK); i--) {
    const it = items[i];
    if (it.mid !== mid || it.kind !== 'text' || it.thought) continue;
    if (++n > k || it.text === text) return true;
  }
  return false;
}

// 把一帧（{ mid, parts: [{ k, at, add }] } 或 { mid, drop }）并进 list，返回有没有变化。
// 每段按 at（前面已经推过几个字）接上，接不上的这段丢掉：服务器记着这条连接推到了哪，下一帧照旧往后推，连接清空过会从头整段推（at 为 0）。
// 记录里已经有了的不再加回来（推送循环先到、草稿帧后到的时候）
export function mergeDraft(list, d, items) {
  if (d.drop) {   // 这条回复没写完就断了（打断、上游出错重试），记录里不会有完整的它
    let changed = false;
    for (let i = list.length - 1; i >= 0; i--) if (list[i].mid === d.mid) { list.splice(i, 1); changed = true; }
    return changed;
  }
  let changed = false;
  for (const p of d.parts || []) {
    const x = list.find(x => x.mid === d.mid && x.k === p.k);
    let text, n;
    if (p.at === 0) { text = p.add; n = count(p.add); }
    else if (x && x.n === p.at) { text = x.text + p.add; n = x.n + count(p.add); }
    else continue;
    if (landed(items, d.mid, p.k, text)) continue;
    const view = { kind: 'text', text };
    const identity = { model: d.model || x?.model || '', effort: d.effort || x?.effort || '' };
    if (x) Object.assign(x, { text, n, view, ...identity });
    else list.push({ mid: d.mid, k: p.k, text, n, view, ...identity });
    changed = true;
  }
  return changed;
}

// 正式记录来了才接替；结束不撤，作废由drop或恢复快照明确确认。
// 没有要撤的返回 null；有的返回 { keep 留下的, landed 有没有是落进了记录才撤的（那一下不播离场，见 tabs.js 的 landing） }
export function pruneDrafts(list, items, running) {
  if (!list.length) return null;
  const gone = list.filter(x => landed(items, x.mid, x.k, x.text));
  if (!gone.length) return null;
  return { keep: list.filter(x => !gone.includes(x)), landed: true };
}
