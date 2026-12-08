// 只记用户实际看见的状态变化；不采集正文、工具参数、工具说明或错误原文。
import { recordDiagnostic } from './screen-clock.js';
import { phaseStep } from './phase.js';
import { me } from './util.js';
const { watch, ref } = Vue;
const quiet = ref('');
const traces = new Map();
let observer;
const id = () => `${Date.now()}-${Math.random().toString(36).slice(2)}`;
const fields = ['kind', 'under', 'stage', 'step', 'attempt', 'max', 'status', 'i', 'n', 'resume', 'sub', 'reused', 'bridge', 'account', 'host', 'port', 'tag', 'vendor', 'vhost', 'delay'];
function trace(tid) {
  if (!traces.has(tid)) traces.set(tid, { run: '', send: '', last: '' });
  return traces.get(tid);
}
function state(tab) {
  const p = tab.phase, phase = {};
  for (const k of fields) {
    const v = p?.[k];
    if (typeof v === 'string' || typeof v === 'boolean' || (typeof v === 'number' && Number.isFinite(v))) phase[k] = v;
  }
  if (Array.isArray(p?.tools)) phase.tools = p.tools.map(t => t.name).filter(n => typeof n === 'string');
  if (typeof p?.tool === 'string') phase.tool = p.tool;
  if (p?.rewrite) phase.rewrite = true;   // 只记进入重写，不复制自由文本原因
  return { phase, step: phaseStep(p), running: !!tab.running, stopping: !!tab.stopping,
    force: !!tab.stopForce, failed: !!(tab.failed || tab.chatError),
    silent: tab.running ? quiet.value : '', birth: tab.birth || '' };
}
export function diagnosticQuiet(ms, every) {
  const secs = Math.round(ms / 1000);
  quiet.value = secs >= 20 ? 'lost' : every && secs >= every * 2 ? 'warn' : '';
}
export function diagnosticSend(tab, mid = false, prefix = '') {
  const t = trace(tab.id), send = prefix + id();
  if (!mid || !t.run) t.run = send;
  t.send = send;
  tab.diagnosticAttempt = { id: send, owner: me.name, run: t.run };
  recordDiagnostic({ type: 'send', tid: tab.id, run: t.run, send, mid, fresh: !!tab.fresh });
  return send;
}
export function diagnosticResult(tab, send, outcome, status = 0) {
  const t = trace(tab.id);
  const attempt = typeof send === 'object' && send ? send :
    (!send || send === tab.diagnosticAttempt?.id) && tab.diagnosticAttempt || { id: send || t.send, owner: me.name, run: t.run };
  recordDiagnostic({ type: 'send_result', tid: tab.id, run: attempt.run || t.run, send: attempt.id, outcome, status }, attempt.owner);
}
export function diagnosticBirth(tab, birth) {
  const t = trace(tab.id);
  const attempt = tab.birthAttempt || tab.diagnosticAttempt || { owner: me.name, run: t.run, id: t.send };
  recordDiagnostic({ type: 'birth', tid: tab.id, run: attempt.run, send: attempt.id, birth }, attempt.owner);
}
export function diagnosticRename(old, neu) {
  if (!old || old === neu) return;
  const t = trace(old);
  recordDiagnostic({ type: 'rename', tid: old, to: neu, run: t.run, send: t.send });
  traces.set(neu, t); traces.delete(old);
}
export function startDiagnostics({ tabs }) {
  // 只依赖阶段元信息。tab.results是包含工具输出正文的渲染字典，绝不能读取或序列化。
  // age、quiet、token涨动不会使这一条产生迁移记录。
  watch(() => [me.name, tabs.value.map(t => [t.id, JSON.stringify(state(t))])], ([name, rows]) => {
    if (name !== observer) { traces.clear(); observer = name; }
    const alive = new Set();
    for (const [tid, sig] of rows) {
      alive.add(tid);
      const tab = tabs.value.find(t => t.id === tid), t = trace(tid), s = JSON.parse(sig);
      if (sig === t.last) continue;
      if (!t.last && !s.running && !s.failed) { t.last = sig; continue; }
      if (s.running && !t.run) t.run = id();
      recordDiagnostic({ type: 'phase', tid, run: t.run, send: t.send, ...s,
        age: tab.phase?.age ?? null, tokens: tab.phase?.tokens ?? null, upstreamQuiet: tab.phase?.quiet ?? null,
        rxQuiet: tab.phase?.rxQuiet ?? null, received: tab.phaseAt ?? null, push: tab.v ?? null });
      t.last = sig;
      if (!s.running) t.run = '';
    }
    for (const [tid, t] of traces) if (!alive.has(tid)) {
      recordDiagnostic({ type: 'close', tid, run: t.run, send: t.send });
      traces.delete(tid);
    }
  }, { immediate: true, flush: 'post' });
}
