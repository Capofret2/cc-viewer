// 执行状态与记录内容分别合并。任何旧记录快照都不能倒写更新的运行事实。
export const LIVE_KEYS = ['running', 'phase', 'chatError', 'results', 'rejected', 'switched'];
export function applyLive(tab, live, authoritative = false) {
  if (!live || typeof live.epoch !== 'string' || !Number.isInteger(live.version)) return false;
  if (tab.liveEpoch && live.epoch !== tab.liveEpoch) {
    if (!authoritative || (tab.retiredEpochs || []).includes(live.epoch)) return false;
    tab.retiredEpochs = [...(tab.retiredEpochs || []), tab.liveEpoch].slice(-8);
    // 本页取消、从没发出去的不受换代影响（send-fix.js）
    for (const p of tab.pending || []) if (!live.receipts?.[p.nonce] && !p.recordKeys?.length && !p.neverSent) p.state = 'unknown';
  } else if (tab.liveEpoch === live.epoch && live.version < tab.liveVersion) return false;
  tab.liveEpoch = live.epoch;
  tab.liveVersion = live.version;
  tab.sendFIFO = live.sendFIFO === 1;
  tab.stopForInput = live.stopForInput === 1;
  tab.inputCtl = live.inputCtl === 1;   // 后端能核对、取消送达未知的消息（convo/delivery.py）；旧后端没有，气泡上不给这两样
  tab.liveRun = live.run;
  tab.running = live.running;
  tab.phase = live.phase;
  tab.phaseAt = Date.now();
  tab.turnResults = live.results;
  tab.chatError = live.chatError;
  tab.stateError = '';
  tab.statePending = false;
  tab.replyStates = live.replies || {};
  tab.recoveryProtocol = live.protocol || 1;
  if (tab.drafting) tab.drafting = tab.drafting.filter(x => tab.replyStates[x.mid]?.state !== 'dropped');
  tab.rejected = live.rejected;
  tab.switched = live.switched;
  for (const p of tab.pending || []) {
    const receipt = live.receipts?.[p.nonce];
    if (receipt) {
      p.state = receipt.state; p.error = receipt.why || '';
      p.bound = !!receipt.bound;
      if (receipt.uuid) p.messageUuid = receipt.uuid;
      if (receipt.uuid && receipt.records?.[p.part || 0]) p.recordKeys = receipt.records[p.part || 0];
      if (!p.messageUuid && receipt.state === 'recorded') p.state = 'unknown';
    }
  }
  if (tab.items && tab.pending) tab.pending = pendingAfterRecords(tab.pending, tab.items, tab.offset || 0, tab.gen);
  if (!tab.running || (tab.stopping && tab.turnResults !== tab.stopAt)) tab.stopping = false;
  return true;
}

// 接口回包的元数据不能抬高记录水位；内容和执行状态各由自己的合并入口管理。
export function applyReply(tab, reply, authoritative = false) {
  if (!reply.metaStamp && reply.live && tab.liveEpoch === reply.live.epoch && reply.live.version < tab.liveVersion) return false;
  if (reply.live && tab.retiredEpochs?.includes(reply.live.epoch)) return false;
  const rest = { ...reply };
  for (const k of [...LIVE_KEYS, 'live', 'items', 'start', 'gen', 'v', 'total']) delete rest[k];
  applyMetadata(tab, rest);
  if (reply.live) return applyLive(tab, reply.live, authoritative);
  if (!tab.liveEpoch) {
    for (const k of LIVE_KEYS) if (k in reply) tab[k === 'results' ? 'turnResults' : k] = reply[k];
    if ('phase' in reply) tab.phaseAt = Date.now();
  }
  return false;
}

// 一条正式记录最多接替一条临时消息（CLI 合成的那条按行算）；执行结束不是消息落地的证据。
// 先按编号认；认不到再按文字认，只从发话时的会话末尾（p.at）往后找，不认更早的同样的话。
// 只按编号认时有三种情况会导致发送中气泡一直挂着：旧驱动交给 CLI 的话不带编号；
// CLI 把忙时排着的几句合成一条记录（「5\n6」只带其中一句的编号）；一轮中途收下的插话（queued_command）带的是记录自己的编号。
export function pendingAfterRecords(pending, items, offset, gen) {
  const keys = new Set(items.filter(i => !i.dup).map(i => i.recordKey).filter(Boolean));
  const left = new Map(), shotsUsed = new Set();   // 每条记录还没被认走的行；已经被认走的图片
  const norm = t => String(t || '').split('\n').map(x => x.trim()).filter(Boolean).join('\n');
  const said = i => i.kind === 'user' ? i.text
    : i.kind === 'command' ? [i.tags?.['command-name'], i.tags?.['command-args']].filter(Boolean).join(' ') : '';
  const byText = p => {
    const from = Math.max(0, (p.at || 0) - (offset || 0));
    // 带文件的气泡里多出的「📎 文件名」行记录里是完整路径，不拿来比
    const wants = [...new Set([p.matchText, p.text].map(t => norm(String(t || '').split('\n')
      .filter(x => !x.trim().startsWith('📎 ')).join('\n'))).filter(Boolean))];
    for (const want of wants) {
      for (let k = from; k < items.length; k++) {
        const i = items[k];
        if (i.dup) continue;
        const rest = left.has(i) ? left.get(i) : norm(said(i));
        const padded = '\n' + rest + '\n', at = padded.indexOf('\n' + want + '\n');
        if (!rest || at < 0) continue;
        left.set(i, norm(padded.slice(0, at) + padded.slice(at + want.length + 1)));
        return true;
      }
    }
    if (wants.length || !p.shots?.length) return false;
    // 只发了图：后面有同样张数、还没被别的气泡认走的图，就算落地
    const free = items.slice(from).filter(i => !i.dup && i.kind === 'user' && i.image && !shotsUsed.has(i));
    if (free.length < p.shots.length) return false;
    free.slice(0, p.shots.length).forEach(i => shotsUsed.add(i));
    return true;
  };
  return pending.filter(p => {
    if (p.localQueued || p.state === 'rejected') return true;
    if (p.state === 'routed') return false;
    if (p.messageUuid && p.recordKeys?.length && p.recordKeys.every(k => keys.has(k))) return false;
    if (p.messageUuid && !p.recordKeys?.length) {
      const own = items.filter(i => !i.dup && i.recordKey?.startsWith(p.messageUuid + ':'));
      if (own.length && own.filter(i => i.image).length >= (p.shots?.length || 0)) return false;
    }
    // 有序协议有服务端收据；不能用另一条同文记录替它认领。
    return p.nonce?.startsWith('fifo1.') || !byText(p);
  });
}
export const pendingText = p => p.localQueued ? '已排队，等待提交' : ({ capacity_wait: '等待可用账号，将按顺序一起发送', accepted: '查看器已接收，等待送达', handed: '已交给 CLI，等待记录确认',
  recorded: '已记录，正在同步消息', unknown: '送达待确认，请勿重复发送', rejected: p.error || '消息已被拒绝',
  absent: '服务器没有收到', sealed: '服务器没有收到', lost: '无法确认是否送达', unprovable: '无法确认是否送达' }[p.state] || '发送中…');

// 元数据与运行态各有水位；旧接口回包不能把账号、模型、待发列表改回去。
export function applyMetadata(tab, meta) {
  const stamp = meta.metaStamp, old = tab.metaStamp;
  if (stamp && tab.retiredEpochs?.includes(stamp.epoch)) return false;
  if (stamp && old?.epoch === stamp.epoch && stamp.revision < old.revision) return false;
  if (!stamp && old) return false;
  Object.assign(tab, meta);
  return true;
}
export const recordRequest = tab => ({gen:tab.gen, epoch:tab.liveEpoch});
export function recordsCurrent(tab, reply, asked) {
  if (reply.live && tab.retiredEpochs?.includes(reply.live.epoch)) return false;
  if (reply.gen && tab.retiredGens?.includes(reply.gen)) return false;
  if (reply.gen === tab.gen) return !(reply.v != null && tab.v != null && reply.v < tab.v);
  return !asked || asked.gen === tab.gen;
}
export function needsRecords(tab) {
  const count = {};
  for (const it of tab.items || []) if (it.kind === 'text' && !it.thought && !it.dup && it.mid) count[it.mid] = (count[it.mid] || 0) + 1;
  return Object.entries(tab.replyStates || {}).some(([mid,r]) =>
    (r.state === 'complete' || (r.state === 'landed' && (r.run === tab.liveRun || tab.drafting?.some(x => x.mid === mid))))
    && (count[mid] || 0) < (r.parts || 1));
}
// 本页点过「隐藏」「移除」「取回编辑」的消息编号：存在这个浏览器标签的 sessionStorage 里，刷新后恢复的输入不再挂回来
// （只管本页，换个设备、换个浏览器标签照旧按服务器的记录显示）
const HIDE_KEY = tab => 'send-hidden-v1:' + tab.id;
export function hiddenSends(tab) {
  if (!tab.hiddenSends) {
    try { tab.hiddenSends = JSON.parse(sessionStorage.getItem(HIDE_KEY(tab)) || '{}'); } catch { tab.hiddenSends = {}; }
  }
  return tab.hiddenSends;
}
export function hideSend(tab, nonce) {
  const h = hiddenSends(tab);
  h[nonce] = Date.now();
  const keep = Object.entries(h).sort((a, b) => b[1] - a[1]).slice(0, 200);
  tab.hiddenSends = Object.fromEntries(keep);
  try { sessionStorage.setItem(HIDE_KEY(tab), JSON.stringify(tab.hiddenSends)); } catch { /* 存不下只影响刷新后会不会再挂出来，本页已经撤了 */ }
}
export function applyRecovery(tab, reply, merge) {
  if (!applyLive(tab, reply.live, true)) return false;
  for (const r of reply.ownInputs || []) {
    // 本页点过「隐藏」「移除」的不再挂回来（send-fix.js）
    if (!r.nonce || hiddenSends(tab)[r.nonce] || (tab.pending || []).some(p => p.nonce === r.nonce)) continue;
    tab.pending.push({id:r.nonce, nonce:r.nonce, part:0, text:r.text, state:r.state, error:r.error,
      sent:true, mid:true, oldRun:r.run, inputEpoch:reply.live.epoch, messageUuid:r.uuid, at:0, shots:[], images:r.images || 0});
  }
  if (reply.stopInputError) tab.stateError = reply.stopInputError;
  // HTTP快照返回期间新草稿可能已到：只有同一版本的恢复结果才能覆盖草稿正文。
  for (const d of reply.drafts || []) {
    if (tab.replyStates?.[d.mid]?.state === 'dropped') continue;
    const before = tab.drafting.filter(x => x.mid === d.mid);
    if (before.some(x => (d.parts?.find(p => p.k === x.k)?.add || '').length < x.text.length)) continue;
    merge(tab.drafting, d, tab.items);
  }
  for (const x of tab.drafting) x.t ??= Date.now();
  tab.draftN = (tab.draftN || 0) + 1;
  return true;
}
export function legacyState(tab) {
  // 已确认本次连接是旧协议，不能永久锁在上一台后端的live模式。
  delete tab.liveEpoch; delete tab.liveVersion; delete tab.metaStamp;
  tab.replyStates = {}; tab.statePending = false; tab.stateError = '';
}
