// 完工提醒（服务端见 core/notify.py）：顶层会话一轮做完了，提醒会话所属用户。
// 前台：服务器经推送连接推 {done: 事件}（只推顶层会话、只推给所属用户本人），正看着的那个之外的进左上角的完工药丸（index.html 的 .done-kids，
//   分身药丸右边）。只有一条时点药丸直接跳过去；不止一条点开卡片（借分身药丸的卡片样式和 family.open，点外面、按 Esc 收起），点哪个跳到哪个。
//   跳过去了、别的设备上看过了（状态点不再是没看过）、它又开始干活了，就从药丸里拿掉。页面在后台时收到的不进药丸（那时弹系统通知）。
// 后台：Chrome、火狐经网页推送（Web Push）弹系统通知，这台设备在「本机偏好」里打开「后台完工通知」才有（../sw.js 收推送、弹通知）；
//   订阅了的页面切前台、后台时报给服务器，在前台的设备服务器不推（药丸管，免得重复）。
//   安卓壳（cc-shell）里是 WebView，没有网页推送，开关不出，由壳自己常驻的服务弹；iPhone 上的浏览器、局域网的 http 地址不是安全上下文，
//   开关也不出，没有后台通知。旧后端不给公钥（/api/config 的 notify）、不推 done：开关、药丸都不出
import { api, fail } from './util.js';

const { ref, computed, watch } = Vue;

const NOTE_MAX = 8;          // 药丸里最多攒几条，旧的挤掉
const SETTLE_MS = 4000;      // 事件到了以后这么久内不按状态点拿掉：状态点每 2 秒才推一次，刚做完时手里可能还是「在跑」
const KEY_SEEN = 'cc-push-key';   // 这台设备订阅时用的服务器公钥：服务器换了钥匙（数据目录清过）以前的订阅就作废了，要重订
const KIND_TEXT = { done: '做完了', error: '出错停下', limit: '额度停下' };
const KIND_DOT = { done: 'unread', error: 'error', limit: 'limit' };   // 和侧边栏状态点同一套：没看过的绿点、出错红、停在额度上橙
const sidOf = path => (path || '').split('/').pop().replace(/\.jsonl$/, '');
const b64uBytes = s => Uint8Array.from(atob(s.replace(/-/g, '+').replace(/_/g, '/') + '='.repeat((4 - s.length % 4) % 4)), c => c.charCodeAt(0));

export function useNotify({ current, family, sideStates, pushKey, openSid }) {
  // ---------- 前台：左上角的完工药丸 ----------
  const doneNotes = ref([]);   // 新的在前：服务器的事件 { id, sid, kind, title, body, t }，外加收到的时刻 at
  const seenIds = new Set();   // 换推送连接那一会儿新旧两条都会收到同一条，按编号去重
  const curSid = () => sidOf(current.value?.path);
  function onDone(ev) {
    if (!ev?.sid || seenIds.has(ev.id)) return;
    seenIds.add(ev.id);
    if (seenIds.size > 200) seenIds.delete(seenIds.values().next().value);
    if (document.hidden || ev.sid === curSid()) return;   // 后台的交给系统通知；正看着的不用提醒
    doneNotes.value = [{ ...ev, at: Date.now() }, ...doneNotes.value.filter(n => n.sid !== ev.sid)].slice(0, NOTE_MAX);
  }
  function setNotes(list) {
    if (list.length !== doneNotes.value.length) doneNotes.value = list;
    if (!list.length && family.open === 'done') family.open = '';
  }
  // 跳到了那个会话：拿掉
  watch(() => current.value?.path, () => setNotes(doneNotes.value.filter(n => n.sid !== curSid())));
  // 状态点：做完了的不再是「没看过」（别的设备上看过了）、出错和额度停下的状态点变了（重新发了话、额度回来了）、又开始干活了，都拿掉
  function prune() {
    const now = Date.now(), st = sideStates.value || {};
    setNotes(doneNotes.value.filter(n => now - n.at < SETTLE_MS || st[n.sid] === KIND_DOT[n.kind]));
  }
  watch(sideStates, prune);
  setInterval(() => doneNotes.value.length && prune(), 5000);   // 状态点不变就不推：刚过 SETTLE_MS 的这里补判一次
  function openDoneNote(n) {
    family.open = '';
    setNotes(doneNotes.value.filter(x => x.sid !== n.sid));
    Promise.resolve(openSid(n.sid)).catch(e => fail('打开会话', e));
  }
  function doneClick() {
    if (doneNotes.value.length === 1) return openDoneNote(doneNotes.value[0]);
    family.open = family.open === 'done' ? '' : 'done';
  }
  function clearDoneNotes() {
    family.open = '';
    setNotes([]);
  }
  const doneKind = n => KIND_TEXT[n?.kind] || KIND_TEXT.done;
  const doneDot = n => KIND_DOT[n?.kind] || KIND_DOT.done;
  // 药丸上只有名字和个数，这句给读屏
  const doneLabel = computed(() => {
    const list = doneNotes.value;
    return list.length === 1 ? `${list[0].title || '一个会话'}${doneKind(list[0])}，点一下打开` : `${list.length} 个会话有结果了，点开看`;
  });

  // ---------- 后台：网页推送 ----------
  const pushOk = computed(() => !!pushKey.value && window.isSecureContext && 'serviceWorker' in navigator && 'PushManager' in window
                                && 'Notification' in window);
  const pushOn = ref(false), pushBusy = ref(false), pushNote = ref(''), pushErr = ref(false);
  let endpoint = '';
  function why(e) {
    const m = e?.message || String(e);
    if (e?.name === 'AbortError' || /push service/i.test(m)) return `连不上浏览器的推送服务（Chrome 要能连上谷歌，火狐要能连上 Mozilla）：${m}`;
    if (e?.name === 'NotAllowedError') return '浏览器没给发通知的权限，请在浏览器的网站设置里允许通知';
    return m;
  }
  async function register(sub, test) {
    const r = await api('/api/notify/sub', { method: 'POST', body: { sub: sub.toJSON(), test } });
    endpoint = sub.endpoint;
    localStorage.setItem(KEY_SEEN, pushKey.value);
    front();
    return r;
  }
  async function subscribe(reg) {
    let sub = await reg.pushManager.getSubscription();
    if (sub && localStorage.getItem(KEY_SEEN) !== pushKey.value) {   // 订阅时用的不是服务器现在这把钥匙：作废重订
      await sub.unsubscribe();
      sub = null;
    }
    return sub || reg.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: b64uBytes(pushKey.value) });
  }
  // 打开页面时核对：这台设备订阅过、通知权限还在，就当开着，再登记一次（服务器那边丢了、订阅换了地址都能接上）
  async function pushCheck() {
    if (!pushOk.value) return;
    try {
      const reg = await navigator.serviceWorker.getRegistration('/');
      if (!reg || !(await reg.pushManager.getSubscription())) return;
      if (Notification.permission !== 'granted') {
        pushOn.value = false;
        return;
      }
      await register(await subscribe(reg), false);
      pushOn.value = true;
    } catch (e) {
      pushErr.value = true;
      pushNote.value = `后台完工通知没核对上：${why(e)}`;
      console.warn(pushNote.value, e);
    }
  }
  watch(pushKey, pushCheck, { immediate: true });
  // 「本机偏好」里的开关：打开要先拿到通知权限、注册 sw.js、向浏览器的推送服务订阅，再交给服务器，服务器当场发一条测试通知
  async function setPush(el) {
    const want = el.checked;
    el.checked = pushOn.value;   // 做完了再按结果改
    pushBusy.value = true;
    pushErr.value = false;
    pushNote.value = want ? '正在打开…' : '正在关掉…';
    try {
      if (want) {
        const perm = await Notification.requestPermission();
        if (perm !== 'granted') {
          throw new Error(perm === 'denied' ? '浏览器没给这个网站发通知的权限，请在浏览器的网站设置里允许通知后再打开' : '没有允许发通知');
        }
        const reg = await navigator.serviceWorker.register('/sw.js', { scope: '/' });
        await navigator.serviceWorker.ready;
        const r = await register(await subscribe(reg), true);
        pushOn.value = true;
        pushErr.value = !!r.testError;
        pushNote.value = r.testError ? `已打开，但测试通知没发到推送服务：${r.testError}`
          : '已打开，刚发了一条测试通知。过一会儿还没弹出来，多半是这台设备连不上浏览器的推送服务（Chrome 要能连上谷歌）';
      } else {
        const reg = await navigator.serviceWorker.getRegistration('/');
        const sub = reg && await reg.pushManager.getSubscription();
        if (sub) {
          await api('/api/notify/unsub', { method: 'POST', body: { endpoint: sub.endpoint } });
          await sub.unsubscribe();
        }
        endpoint = '';
        pushOn.value = false;
        pushNote.value = '已关掉';
      }
    } catch (e) {
      pushErr.value = true;
      pushNote.value = `${want ? '没打开' : '没关掉'}：${why(e)}`;
      console.warn(pushNote.value, e);
    } finally {
      pushBusy.value = false;
    }
  }
  // 订阅了的页面切前台、后台时报给服务器，在前台时每分钟再报一次：在前台的设备服务器不推（药丸管）。
  // 切后台时页面可能马上被冻住、被关掉：keepalive 让这一下在那之后照样发得出去（api() 不带它，这里直接用 fetch）
  function front() {
    if (!endpoint) return;
    const fg = !document.hidden;
    fetch('/api/notify/presence', { method: 'POST', headers: { 'Content-Type': 'application/json' }, keepalive: true,
                                    body: JSON.stringify({ endpoint, fg }) })
      .then(r => (r.ok ? r.json() : Promise.reject(new Error(`HTTP ${r.status}`))))
      .then(r => { if (r.known === false && fg) pushCheck(); })   // 服务器那边没有这个订阅了：重新登记
      .catch(e => console.warn('后台完工通知：前台、后台没报上去，服务器可能会往这台设备多推几条', e));
  }
  document.addEventListener('visibilitychange', front);
  setInterval(() => !document.hidden && front(), 60000);
  // 点了系统通知：sw.js 把查看器切到前台、叫这一页打开那个会话
  if ('serviceWorker' in navigator) {
    navigator.serviceWorker.addEventListener('message', e => {
      if (e.data?.cc === 'open' && e.data.sid) Promise.resolve(openSid(e.data.sid)).catch(err => fail('打开会话', err));
    });
    navigator.serviceWorker.startMessages?.();
  }

  return { doneNotes, onDone, doneClick, openDoneNote, clearDoneNotes, doneKind, doneDot, doneLabel,
           pushOk, pushOn, pushBusy, pushNote, pushErr, setPush };
}
