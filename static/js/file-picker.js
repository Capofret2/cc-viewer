// 选图/拍照/文件的归属在点击时固定，不使用选择器返回时的 current。
// 诊断只记事件、会话编号、布尔值、耗时和数量；没有文件名、路径或内容。
import { me, say } from './util.js';
import { recordDiagnostic } from './screen-clock.js';
export function useFilePicker(resolveTarget) {
  const pending = new WeakMap();
  let serial = 0;
  const emit = (p, stage, extra = {}) => recordDiagnostic({ type: 'picker', tid: p.tid, run: p.id,
    source: p.kind, outcome: stage, ms: Math.round(performance.now() - p.start),
    ok: navigator.userActivation?.isActive ?? null, ...extra }, p.owner);
  function release(p) { p.events.abort(); clearTimeout(p.wait); clearTimeout(p.expire); p.observer?.disconnect(); }
  function open(tab, input, kind, event) {
    if (!input || !resolveTarget(tab, me.name)) return;
    const owner = me.name, old = pending.get(input);
    if (old) {
      if (old.owner !== owner || old.tab !== tab) return say('上一次选择尚未结束，请先取消后重新选择', { err: true });
      emit(old, 'repeat_click'); release(old); pending.delete(input);
    }
    const p = { tab, tid: tab.id, owner, kind, start: performance.now(), id: `picker-${Date.now()}-${++serial}`, events: new AbortController() };
    pending.set(input, p);
    const delay = Math.max(0, p.start - (event?.timeStamp || p.start));
    emit(p, 'click', { phase: { delay: Math.round(delay) } });
    // 窗口焦点变化只作证据，不当成“相册已经打开”或取消。
    let transitions = 0;
    for (const type of ['blur', 'focus', 'visibilitychange']) {
      const target = type === 'visibilitychange' ? document : window;
      target.addEventListener(type, () => { if (transitions++ < 8) emit(p, type); }, { signal: p.events.signal });
    }
    try {
      if (globalThis.PerformanceObserver?.supportedEntryTypes?.includes('longtask')) {
        let count = 0;
        p.observer = new PerformanceObserver(list => {
          for (const entry of list.getEntries()) if (entry.startTime >= p.start && count++ < 5)
            emit(p, 'long_task', { phase: { delay: Math.round(entry.duration) } });
        });
        p.observer.observe({ type: 'longtask' });
      }
    } catch { /* 旧浏览器不支持长任务观测，不影响选择 */ }
    p.wait = setTimeout(() => emit(p, 'still_waiting', { phase: { delay: Math.max(0, Math.round(performance.now() - p.start - 1500)) } }), 1500);
    // 30秒后停止观测，但不丢归属；系统相册晚很久返回仍投回原会话。
    p.expire = setTimeout(() => release(p), 30000);
    try { input.click(); emit(p, 'call_return'); }
    catch (e) {
      emit(p, 'call_error', { status: ['NotAllowedError', 'SecurityError', 'InvalidStateError', 'TypeError'].includes(e?.name) ? e.name : 'Error' });
      release(p); pending.delete(input); say('浏览器未能打开选择页面，请再点一次', { err: true });
    }
  }
  function take(event) {
    const input = event.target, files = [...(input.files || [])], p = pending.get(input);
    input.value = '';
    if (!p) { if (files.length) say('这次选择没有对应的聊天，未放入任何输入框，请重新选择', { err: true }); return null; }
    pending.delete(input); release(p); emit(p, files.length ? 'selected' : 'cancel', { phase: { n: files.length } });
    if (!files.length) return null;
    const tab = resolveTarget(p.tab, p.owner);
    if (!tab) { emit(p, 'target_gone'); return null; }
    return { tab, owner: p.owner, files };
  }
  function cancel(event) {
    const p = pending.get(event.target);
    if (p) { pending.delete(event.target); release(p); emit(p, 'cancel'); }
  }
  return { open, take, cancel };
}
