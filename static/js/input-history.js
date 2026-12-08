// 输入框的历史：每个会话各记各的，发出去（和点「+」存起来）的话记在这台浏览器的 localStorage 里，刷新、关掉重开都还在，
// 每个会话只留最近 20 条，同一句话只留最近那次，和命令行的历史一样。
// 在输入框里按上键往前翻、下键往回翻，翻过最新一句就回到翻之前没写完的那段。
// 多行的话光标不在第一行时上键照常移动光标；翻出来的那句没改动时上下键一直翻，一改动就算重新写的，下次从最新一句翻起。
// 新会话页还没有会话编号，先记在它的临时编号（new-…）下，建成时 tabs.js 的 promote 调 renameHistory 挪到会话编号下。
// 存的是一张表：会话编号 → { t 最后记的时刻, list 从旧到新 }，最多记 200 个会话；浏览器存储满了就从最久没记过的会话丢起。
// 翻到哪了、翻之前写到一半的字记在各自的标签页上（WeakMap，不进标签页的数据）
const KEY = 'composerHistory2';
const MAX = 20, SESS = 200;
const browsing = new WeakMap();   // 标签页 → { at 翻到第几条, saved 翻之前的字, shown 放进输入框的那句 }

// 清理早期所有会话共用的旧键 composerHistory（现已改为按会话分开存储）
try { localStorage.removeItem('composerHistory'); } catch {}

function loadAll() {
  try {
    const v = JSON.parse(localStorage.getItem(KEY));
    return v && typeof v === 'object' && !Array.isArray(v) ? v : {};
  } catch { return {}; }
}
const listOf = (all, id) => (Array.isArray(all[id]?.list) ? all[id].list : []).filter(x => typeof x === 'string');

// 存回去：超过 200 个会话的丢掉最久没记过的；存不下（存储满了）也从最久没记过的丢起，丢到只剩 keep 还存不下（隐私模式这类拿不到存储）就不记
function saveAll(all, keep) {
  const ids = Object.keys(all).sort((a, b) => (all[b].t || 0) - (all[a].t || 0));
  for (const id of ids.splice(SESS)) delete all[id];
  for (;;) {
    try { localStorage.setItem(KEY, JSON.stringify(all)); return; } catch {}
    const old = ids.pop();
    if (!old || old === keep) return;
    delete all[old];
  }
}

// 同一句只留最近那次：后出现的盖掉前面的
function dedupe(list) {
  const out = [];
  for (const x of list) {
    const i = out.indexOf(x);
    if (i >= 0) out.splice(i, 1);
    out.push(x);
  }
  return out.slice(-MAX);
}

export function rememberInput(id, text) {
  const t = (text || '').trim();
  if (!id || !t) return;
  const all = loadAll();
  all[id] = { t: Date.now(), list: dedupe([...listOf(all, id), t]) };
  saveAll(all, id);
}

// 新会话建成：临时编号下记的那几句挪到会话编号下
export function renameHistory(from, to) {
  if (!from || !to || from === to) return;
  const all = loadAll();
  if (!all[from]) return;
  all[to] = { t: Math.max(all[from].t || 0, all[to]?.t || 0), list: dedupe([...listOf(all, to), ...listOf(all, from)]) };
  delete all[from];
  saveAll(all, to);
}

// 输入框上的上下键（index.html 挂 .up.exact / .down.exact，带 Shift、Ctrl 这些的照常）。
// 翻了就把那句写进 tab.draft、调 after（chat.js 在那里把光标放到末尾、重新量高度）；不翻就什么都不做，按键照常移动光标
export function historyKey(e, tab, el, after) {
  if (!tab || !el || e.isComposing || e.keyCode === 229 || tab.composing) return;   // 输入法选字时上下键是挑候选词
  if (el.selectionStart !== el.selectionEnd) return;
  const list = listOf(loadAll(), tab.id), up = e.key === 'ArrowUp';
  let b = browsing.get(tab);
  if (b && tab.draft !== b.shown) { browsing.delete(tab); b = null; }
  if (!b) {
    if (!up || !list.length || el.value.slice(0, el.selectionStart).includes('\n')) return;
    b = { at: list.length, saved: tab.draft || '', shown: null };
  }
  const j = Math.min(b.at, list.length) + (up ? -1 : 1);
  e.preventDefault();
  if (j < 0) return;                  // 已经是最早的一句
  if (j >= list.length) {             // 翻过最新一句：放回翻之前写的
    browsing.delete(tab);
    tab.draft = b.saved;
  } else {
    b.at = j;
    b.shown = list[j];
    browsing.set(tab, b);
    tab.draft = list[j];
  }
  after();
}
