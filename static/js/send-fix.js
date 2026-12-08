// 发出去还没落进记录的那颗半透明气泡（index.html 的 .row.sending）出了岔子时怎么办：没发出去、服务器没收到、送达待确认。
// 状态写在气泡里，按钮直接点得到（兼容移动端无悬停场景）。规则：
// - 只有确认没送达的（被拒、取消、服务器核对没收到并当场封存）才给「重新发送」「取回编辑」「移除」；重发换新编号，旧编号已封存，晚到的原请求落不了地。
// - 交给 Claude 以后、或者核对不出来的，不假装撤回：只给「复制到输入框」和「仅本页隐藏」（点两下，第二下写明不会撤回）。
// - 取回、复制都接在输入框已有的话后面，不盖掉正在写的草稿；图片、文件一并放回。
// - 送达待确认的气泡自动去问服务器（convo/delivery.py），问不到就隔一阵再问，三次以后留「再核对」按钮。
import { api, say, fail } from './util.js';
import { pendingAfterRecords, hideSend } from './state-sync.js';

const { nextTick, watch } = Vue;
const SURE_NOT_SENT = new Set(['rejected', 'sealed']);
// 热会话名额满了被退回的（accounts/hot_slots.py 的 FULL 开头）：不留在气泡里等人点，当场弹出原因、把话放回输入框
const HOT_FULL = '热会话名额满了';
const RETRY_MS = [1500, 5000, 15000];

export function useSendFix({ tabs, redeliver, composerInput, autoGrow, openTab, takeBirth, syncRecords, nativeTab }) {
  const group = (tab, p) => tab.pending.filter(x => x.nonce === p.nonce);
  const srcOf = (tab, p) => group(tab, p).find(x => x.src)?.src || null;
  const isBirth = (tab, p) => tab.fresh && p.nonce?.startsWith('birth2.');
  const canCheck = (tab, p) => !nativeTab?.(tab) && !p.noCheck && (isBirth(tab, p) || (!tab.fresh && !!tab.inputCtl));
  const cancelOk = (tab, p) => p.localQueued
    || (!tab.fresh && tab.inputCtl && p.sent && p.nonce?.startsWith('fifo1.') && ['accepted', 'capacity_wait'].includes(p.state));
  // 重发要能原样发：本页发的留着原文原图；刷新后恢复的只有字，原来带图的就不给重发，免得悄悄少了图
  const resendOk = (tab, p) => { const s = srcOf(tab, p); return s ? !!(s.text || s.images?.length || s.files?.length) : !!p.text && !(p.images > 0); };

  const A = {
    resend: { id: 'resend', label: '重新发送', main: true }, edit: { id: 'edit', label: '取回编辑' }, drop: { id: 'drop', label: '移除' },
    copy: { id: 'copy', label: '复制到输入框' }, recheck: { id: 'recheck', label: '再核对', main: true },
    cancel: { id: 'cancel', label: '取消发送' }, open: { id: 'open', label: '打开新会话', main: true },
  };
  const hideOf = p => (p.hideAsk ? { id: 'hide', label: '确认隐藏（不会撤回）', warn: true } : { id: 'hide', label: '仅本页隐藏' });

  // 气泡里那一行：{ key（内容变了换动画）, tone, text, acts }；没事就是 null，气泡照旧半透明
  function sendFix(tab, p) {
    if (p.part !== group(tab, p).at(-1)?.part) return null;   // 待发的话连着几段时只在最后一段上写
    if (p.busy) return { key: 'busy', tone: 'wait', text: p.busy, acts: [] };
    const again = resendOk(tab, p) ? [A.resend] : [];
    switch (p.state) {
      case 'rejected': {
        const cut = p.error === '已取消发送';
        return { key: 'rej', tone: cut ? 'mute' : 'bad', text: cut ? '已取消发送，这条没有发出' : `没有发出：${p.error || '查看器拒绝了这条消息'}`,
                 acts: [...again, A.edit, A.drop] };
      }
      case 'absent': case 'sealed':
        return { key: 'absent', tone: 'bad', text: '服务器没有收到这条消息，可以放心重发', acts: [...again, A.edit, A.drop] };
      case 'lost':
        return { key: 'lost', tone: 'warn', text: `${p.error || '已交给 Claude，但记录里没有找到，无法确认是否收到'}。为免重复，不提供重发`,
                 acts: [...(p.openPath ? [A.open] : []), A.copy, hideOf(p)] };
      case 'unprovable':
        return { key: 'unp', tone: 'warn', text: `${p.error || '无法确认是否送达'}。为免重复，不提供重发`, acts: [A.recheck, A.copy, hideOf(p)] };
      case 'unknown':
        if (tab.recordsLoading || tab.statePending) return { key: 'sync', tone: 'wait', text: '正在同步会话记录，不会重复发送…', acts: [] };
        if (!canCheck(tab, p)) return { key: 'nochk', tone: 'warn', text: '送达待确认：服务器暂不支持核对，请刷新页面查看记录后再决定，不要直接重发', acts: [A.copy, hideOf(p)] };
        if (p.checkError && !p.checking) return { key: 'chkerr', tone: 'warn', text: `送达待确认，核对失败：${p.checkError}`, acts: [A.recheck, A.copy, hideOf(p)] };
        return { key: 'chk', tone: 'wait', text: '送达待确认，正在核对…', acts: [] };
      case 'recorded':
        return p.checked ? { key: 'rec', tone: 'ok', text: '已送达，记录稍后显示', acts: [{ id: 'seen', label: '从本页移除' }] } : null;
      case 'capacity_wait':
        return { key: 'cap', tone: 'wait', text: '等待可用账号，消息已保留', acts: cancelOk(tab, p) ? [A.cancel] : [] };
    }
    if (p.open && cancelOk(tab, p)) return { key: 'open', tone: 'mute', text: '还没交给 Claude，可以取消', acts: [A.cancel] };
    return null;
  }
  // 点一下还在排队的气泡：露出「取消发送」（手机上没有悬停，也不常驻占地方），再点收起
  // 能点开的气泡标成可点（样式里 cursor: pointer）：页面的触屏处理（app.js 的 lift）点在不可点的地方会切沉浸模式，
  // 版面一挪，点击就落到下面那一行去了
  const sendTappable = (tab, p) => cancelOk(tab, p) && p.state !== 'capacity_wait';
  function sendTap(tab, p) {
    if (sendTappable(tab, p)) p.open = !p.open;
  }

  // 核对：一个会话一次问完它所有待确认的。结果照服务器的结论改气泡，live 推送随后到的回执照常覆盖（迟到的回执以服务器为准）
  function apply(tab, ps, r) {
    for (const p of ps) {
      p.checked = true; p.checkError = ''; p.tries = 0;
      if (r.state === 'recorded') {
        Object.assign(p, { state: 'recorded', messageUuid: r.uuid || p.messageUuid });
        const keys = r.records?.[p.part || 0] || r.records?.[0];
        if (keys?.length) p.recordKeys = keys;
      }
      else if (r.state === 'born') { takeBirth?.(tab, { born: r.born }); }
      else if (r.state === 'birthing') { Object.assign(p, { state: 'accepted' }); tab.birth = r.id; tab.birthWait = birthLater(tab, p); }
      else Object.assign(p, { state: { unknown: 'unprovable' }[r.state] || r.state, error: r.why || '', open: false,
                               ...(r.path ? { openPath: r.path } : {}), ...(r.queued ? { canCancel: r.cancel } : {}) });
    }
    if (!tab.fresh) {
      tab.pending = pendingAfterRecords(tab.pending, tab.items, tab.offset, tab.gen);
      if (r.state === 'recorded' && ps.some(p => tab.pending.includes(p))) syncRecords?.(tab);
    }
  }
  // 核对发现新会话其实还在建：接着等它的推送（tabs.js 的 onBirth），建成照常换成正式标签，没建成写明原因
  const birthLater = (tab, p) => ({ resolve() {}, reject(e) { Object.assign(p, e.birth === 'gone' ? { state: 'unknown', checked: false } : { state: 'rejected', error: e.message }); } });

  async function check(tab, ps, seal = false) {
    const byNonce = new Map();
    for (const p of ps) if (p.nonce && canCheck(tab, p)) byNonce.set(p.nonce, [...(byNonce.get(p.nonce) || []), p]);
    if (!byNonce.size) return null;
    for (const g of byNonce.values()) for (const p of g) p.checking = true;
    try {
      let results;
      if (tab.fresh) {
        const [[nonce, g]] = byNonce;
        results = { [nonce]: await api('/api/births/check', { method: 'POST', body: { nonce, since: g[0].createdAt, seal } }) };
      } else {
        const items = [...byNonce].map(([nonce, g]) => ({ nonce, since: g[0].createdAt, ...(g[0].messageUuid ? { uuid: g[0].messageUuid } : {}) }));
        results = (await api(`/api/tabs/${tab.id}/inputs/check`, { method: 'POST', body: { items, seal } })).results || {};
      }
      for (const [nonce, g] of byNonce) {
        if (results[nonce]) apply(tab, g, results[nonce]);
        else for (const p of g) p.checkError = '服务器没有答复这一条';
      }
      return results;
    } catch (e) {
      for (const g of byNonce.values()) for (const p of g) {
        if ((e.status === 404 || e.status === 405) && (tab.fresh || !tab.inputCtl)) p.noCheck = true;   // 旧后端没有核对接口
        else { p.checkError = e.message; p.tries = (p.tries || 0) + 1; }
      }
      if (e.status === 404 && !tab.fresh && tab.inputCtl) await syncRecords?.(tab);
      throw e;
    } finally {
      for (const g of byNonce.values()) for (const p of g) p.checking = false;
    }
  }
  // 自动核对：哪个会话里出现了待确认的，过一拍去问；失败按 RETRY_MS 隔开再问，三次以后等人点「再核对」
  const timers = new Map();
  function soon(tab, ms = 400) {
    if (timers.has(tab)) return;
    timers.set(tab, setTimeout(async () => {
      timers.delete(tab);
      if (!tabs.value.includes(tab)) return;
      const due = tab.pending.filter(p => p.state === 'unknown' && !p.checking && canCheck(tab, p) && (p.tries || 0) < RETRY_MS.length);
      if (!due.length) return;
      try { await check(tab, due); }
      catch { const n = Math.max(...due.map(p => p.tries || 0)); if (n < RETRY_MS.length) soon(tab, RETRY_MS[n]); }
    }, ms));
  }
  watch(() => tabs.value.map(t => t.pending.filter(p => p.state === 'rejected' && p.error?.startsWith(HOT_FULL) && !p.hotBack).map(p => p.nonce).join()).join('|'),
    () => {
      for (const tab of tabs.value) for (const p of tab.pending) {
        if (p.state !== 'rejected' || !p.error?.startsWith(HOT_FULL) || p.hotBack) continue;
        p.hotBack = true;
        const why = p.error;
        (async () => {
          if (!(await sealed(tab, p))) return;   // 封不上就留在气泡里（「取回编辑」照旧能点）
          const lostImg = toComposer(tab, p); remove(tab, p, true);
          say(why + (lostImg ? '。话已放回输入框，原来的图片没能保留，请重新添加' : '。话已放回输入框'), { ms: 8000 });
        })();
      }
    });
  watch(() => tabs.value.map(t => [t.id, t.inputCtl, t.pending.filter(p => p.state === 'unknown' && !p.checking && !p.checkError).map(p => p.nonce).join()].join(':')).join('|'),
        () => { for (const t of tabs.value) if (t.pending.some(p => p.state === 'unknown' && !p.checkError)) soon(t); }, { immediate: true });
  // 切回这个网页时，上次没问成的再问一遍
  document.addEventListener('visibilitychange', () => {
    if (document.hidden) return;
    for (const t of tabs.value) for (const p of t.pending) if (p.state === 'unknown' && p.checkError) { p.tries = 0; p.checkError = ''; }
  });

  // 要重发、取回之前把「没收到」钉死：服务器当场封存这个编号，封不住（刚好到了）就照新结论改气泡、不动
  async function sealed(tab, p) {
    if (SURE_NOT_SENT.has(p.state)) return true;
    if (p.state !== 'absent') return false;
    p.busy = '正在确认没有送达…';
    try {
      const r = await check(tab, group(tab, p), true);
      if (r?.[p.nonce]?.state === 'sealed') return true;
      say('这条刚刚有了新进展，已按最新状态显示，没有重发');
      return false;
    } catch (e) { fail('确认没有送达', e); return false; }
    finally { p.busy = ''; }
  }
  function remove(tab, p, hidden) {
    const ns = p.nonce;
    tab.pending = tab.pending.filter(x => x.nonce !== ns || (!ns && x !== p));
    if (ns && hidden) hideSend(tab, ns);
    if (ns && tab.inflight) delete tab.inflight[ns];
  }
  // 接在输入框已有的话后面；同样的话已经在输入框里就不再贴一遍
  function toComposer(tab, p) {
    const s = srcOf(tab, p), text = s ? s.text : group(tab, p).map(x => x.text).filter(Boolean).join('\n\n');
    const have = tab.draft || '';
    if (text && !have.includes(text)) tab.draft = (have.trim() ? `${have.replace(/\s*$/, '')}\n\n` : '') + text;
    if (s && !p.copied) { tab.attach.push(...(s.images || [])); tab.files.push(...(s.files || [])); p.copied = true; }
    nextTick(() => { autoGrow?.(); composerInput?.value?.focus({ preventScroll: true }); });
    return !s && p.images > 0;   // 刷新后恢复的只剩字：图片要用户自己重新加
  }
  async function cancel(tab, p) {
    if (p.localQueued) {   // 还在本页排着、没交出去：直接拦下（chat.js 的 deliver 看到 cancelled 就不提交）
      for (const x of group(tab, p)) Object.assign(x, { cancelled: true, neverSent: true, localQueued: false, state: 'rejected', error: '已取消发送', open: false });
      return;
    }
    p.busy = '正在取消…';
    try {
      const r = await api(`/api/tabs/${tab.id}/inputs/cancel`, { method: 'POST', body: { nonce: p.nonce } });
      for (const x of group(tab, p)) {
        x.open = false;
        if (r.cancelled) Object.assign(x, { state: 'rejected', error: r.why || '已取消发送' });
        else if (r.state) x.state = r.state;
      }
      if (!r.cancelled) say(r.why || '这条已经开始交付，无法取消');
    } catch (e) { fail('取消发送', e); }
    finally { p.busy = ''; }
  }
  async function sendAct(tab, p, id) {
    if (p.busy) return;
    if (id === 'hide') {
      if (!p.hideAsk) { p.hideAsk = true; setTimeout(() => { p.hideAsk = false; }, 4000); return; }
      remove(tab, p, true);
      return say('已从本页隐藏，没有撤回；如果它其实已送达，会照常出现在记录里', { ms: 4000 });
    }
    if (id === 'seen') return remove(tab, p, true);
    if (id === 'drop') { if (await sealed(tab, p)) remove(tab, p, true); return; }
    if (id === 'copy') {
      const lostImg = toComposer(tab, p);
      return say(lostImg ? '已复制文字；原来的图片没能保留，需要的话请重新添加' : '已复制到输入框。这条可能已经送达，发送前请先看一眼记录', { ms: 4000 });
    }
    if (id === 'edit') {
      if (!(await sealed(tab, p))) return;
      const lostImg = toComposer(tab, p); remove(tab, p, true);
      return say(lostImg ? '已放回输入框；原来的图片没能保留，请重新添加' : '已放回输入框');
    }
    if (id === 'resend') {
      if (!resendOk(tab, p) || !(await sealed(tab, p))) return;
      const s = srcOf(tab, p), text = s ? s.text : p.text;
      remove(tab, p, true);
      return redeliver(tab, text, s ? [...(s.images || [])] : [], s ? [...(s.files || [])] : []);
    }
    if (id === 'recheck') {
      for (const x of group(tab, p)) Object.assign(x, { state: 'unknown', tries: 0, checkError: '', noCheck: false });
      try { await check(tab, group(tab, p)); } catch (e) { /* 原因写在气泡里 */ }
      return;
    }
    if (id === 'cancel') return cancel(tab, p);
    if (id === 'open' && p.openPath) {
      try { await openTab(p.openPath); } catch (e) { fail('打开新会话', e); }
    }
  }
  return { sendFix, sendTap, sendTappable, sendAct };
}
