// 自助加号（后端 accounts/selfadd.py）：用户在账号页「名下」点「＋ 添加号」，把自己的 Amazon Quick 订阅接进来，不用找管理员。
// 后端开了不止一种号（providers）时先选类型（choose），各类型的开始页、登录页、结果页的说明和按钮各管各的，不混用。
// 四页：选类型 → 开始前（号主、单价、注意事项和自己已加的号）→ 登录（打开登录页、把跳转后的网址或授权码粘回来）→ 结果。
// 网址和授权码只经这里交给后端，不经过模型、不进对话。只在后端给了 me.selfAdd 时才有入口；旧后端不给 providers，就只有 Amazon Quick、不出选类型页。
// 原生 Antigravity 已登记但还没授权的号（authenticated=false）排在已登记列表后面、按状态给「继续登录」；「新登记一个号」放最后并写明会另分配号名
const { reactive, computed } = Vue;
import { api, me, say, copyText } from './util.js';

const POLL_MS = 2000;
const LIVE = new Set(['login', 'starting', 'testing']);

export function useSelfAdd({ onAdded }) {
  // view：intro 开始前、login 登录和后面几步、result 结果（成功或失败）
  const sa = reactive({ open: false, view: 'intro', loading: false, error: '', info: null, job: null, url: '', busy: false, provider: 'aws', providers: ['aws'],
                        urlError: '', pausing: '', pauseError: '' });
  let timer = 0, loadEpoch = 0;
  const base = () => sa.provider === 'antigravity' ? '/api/selfadd/antigravity' : '/api/selfadd';
  const saNative = computed(() => sa.provider === 'antigravity');
  // 选好类型进它的开始页；p 不给就用 sa.provider（旧写法）
  async function saSelectProvider(p) {
    if (p) sa.provider = p;
    clearTimeout(timer);Object.assign(sa, { job: null, url: '', urlError: '', error: '', pauseError: '', info: null, view: 'intro' });
    await loadSelfAdd();
    const job = sa.info?.jobs?.[0];
    if (job) { sa.job = job; sa.view = 'login'; poll(); }
  }
  // 标题栏的返回：开始页回选类型，结果页回这个类型的开始页（列表会刷新，看得到号的新状态）
  const saCanBack = computed(() => (sa.view === 'intro' && sa.providers.length > 1) || sa.view === 'result');
  function saBack() {
    if (sa.view === 'intro') { clearTimeout(timer);Object.assign(sa, { view: 'choose', error: '', pauseError: '' });return; }
    clearTimeout(timer);Object.assign(sa, { view: 'intro', job: null, url: '', urlError: '' });
    loadSelfAdd();
  }

  async function loadSelfAdd() {
    const epoch = ++loadEpoch;sa.loading = true;
    try {
      const info = await api('/api/selfadd');
      if (epoch !== loadEpoch) return;
      sa.providers = info.providers || ['aws'];
      if (!sa.providers.includes(sa.provider)) sa.provider = 'aws';
      const selected = sa.provider === 'aws' ? info : await api(base());
      if (epoch !== loadEpoch) return;
      sa.info = selected;sa.error = '';
    } catch (e) { if (epoch === loadEpoch) sa.error = `无法获取信息：${e.message}`; }
    if (epoch === loadEpoch) sa.loading = false;
  }
  async function openSelfAdd() {
    Object.assign(sa, { open: true, view: 'intro', provider: 'aws', job: null, info: null, url: '', urlError: '', pauseError: '', error: '' });
    await loadSelfAdd();
    let live = sa.info?.jobs?.[0];   // 关了窗口又打开：接着那次没做完的（两种类型都看一眼）
    if (!live && !sa.error && sa.providers.includes('antigravity')) {
      sa.provider = 'antigravity';
      await loadSelfAdd();
      live = sa.info?.jobs?.[0];
    }
    if (live) { sa.job = live; sa.view = 'login'; poll(); }
    else if (sa.providers.length > 1 && !sa.error) sa.view = 'choose';
    else if (sa.error && sa.provider !== 'aws') { sa.provider = 'aws'; await loadSelfAdd(); }
  }
  function closeSelfAdd() {
    sa.open = false;sa.url = '';
    clearTimeout(timer);
  }
  function settle(job) {
    sa.job = job;
    if (job.phase === 'done') {
      sa.view = 'result';
      onAdded?.();
      if (saNative.value) loadSelfAdd();   // 结果页要写这个号现在能不能选用，从列表里取它的最新状态
      if (job.kind === 'add') say(saNative.value ? `已新登记 ${job.name}` : `已添加 ${job.name}`);
    } else if (job.phase === 'error' || job.phase === 'cancelled') sa.view = 'result';
  }
  async function poll() {
    clearTimeout(timer);
    if (!sa.open || !sa.job || !LIVE.has(sa.job.phase)) return;
    try {
      settle(await api(`${base()}/job/${sa.job.id}`));
    } catch (e) {
      sa.job = { ...sa.job, phase: 'error', error: e.message, tip: '' };
      sa.view = 'result';
      return;
    }
    if (LIVE.has(sa.job.phase)) timer = setTimeout(poll, POLL_MS);
  }
  async function begin(path) {
    sa.busy = true;
    sa.error = '';
    try {
      settle(await api(path, { method: 'POST' }));
      sa.view = sa.view === 'result' ? 'result' : 'login';
      sa.url = '';
      poll();
    } catch (e) { sa.error = e.message; }
    sa.busy = false;
  }
  const saStart = () => begin(`${base()}/start`);
  const saRelogin = name => begin(`${base()}/${encodeURIComponent(name)}/relogin`);
  const saVerify = name => begin(`${base()}/${encodeURIComponent(name)}/verify`);

  async function saSubmit() {
    const url = sa.url.trim();
    if (!url) { sa.urlError = saNative.value ? '请先粘贴授权码或官方回调网址' : '请先粘贴网址'; return; }
    sa.busy = true;
    sa.urlError = '';
    try {
      sa.url = '';
      settle(await api(`${base()}/job/${sa.job.id}/url`, { method: 'POST', body: saNative.value ? { authorization_code: url } : { url } }));
      sa.url = '';
      poll();
    } catch (e) { sa.urlError = e.message; }
    sa.busy = false;
  }
  async function saCancel() {
    if (!sa.job || sa.busy) return;
    sa.busy = true;
    try {
      settle(await api(`${base()}/job/${sa.job.id}/cancel`, { method: 'POST' }));
      clearTimeout(timer);Object.assign(sa, { view: 'intro', job: null, url: '' });loadSelfAdd();
    } catch (e) { sa.urlError = e.message; }
    sa.busy = false;
  }
  async function saPause(a) {
    sa.pausing = a.name;
    sa.pauseError = '';
    try {
      const r = await api(`${base()}/${encodeURIComponent(a.name)}/pause`, { method: 'POST', body: { paused: !a.paused } });
      sa.info = { ...sa.info, mine: r.mine };
      onAdded?.();
    } catch (e) { sa.pauseError = `${a.name}：${e.message}`; }
    sa.pausing = '';
  }
  async function saPublish(a) {
    if (!window.confirm(a.public ? `将 ${a.name} 收回为号主私有？` : `确认将已批准的 ${a.name} 向公测用户开放？`)) return;
    sa.pausing = a.name;sa.pauseError = '';
    try { const r = await api(`${base()}/${encodeURIComponent(a.name)}/public`, { method: 'POST', body: { paused: a.public } });sa.info = { ...sa.info, mine: r.mine };onAdded?.(); }
    catch (e) { sa.pauseError = e.message; }
    sa.pausing = '';
  }
  // Ultra 号买的是哪一档（accounts/agy_scale.py）：号主选一次，选过以后只有查看器账号能改
  async function saScale(a, scale) {
    sa.pausing = a.name;sa.pauseError = '';
    try { const r = await api(`${base()}/${encodeURIComponent(a.name)}/scale`, { method: 'POST', body: { scale } });sa.info = { ...sa.info, mine: r.mine }; }
    catch (e) { sa.pauseError = `${a.name}：${e.message}`; }
    sa.pausing = '';
  }
  function saOpenLogin() {
    if (sa.job?.url) window.open(sa.job.url, '_blank', 'noopener');
  }
  async function saCopyLogin() {
    if (sa.job?.url && await copyText(sa.job.url)) say('已复制登录链接，请粘贴到无痕窗口打开');
  }
  function saAgain() {
    if (saNative.value && sa.job?.name && sa.job.phase === 'error') {
      const job = sa.job;return job.kind === 'verify' || job.retryVerify ? saVerify(job.name) : saRelogin(job.name);
    }
    Object.assign(sa, { view: 'intro', job: null, url: '', urlError: '' });
    loadSelfAdd();
  }
  // 原生号的状态，用户看得懂的一句话；tone 给颜色：ok 能用，wait 还差一步，bad 不能用
  function saState(a) {
    if (a.job) return { text: '正在登录或核对', tone: 'wait' };
    if (!a.authenticated) return { text: '还没接上 Google 账号', tone: 'wait' };
    if (!a.verified) return { text: '已授权，还没核对连接', tone: 'wait' };
    if (!a.paused) return { text: a.public ? '已启用 · 公测开放' : '已启用 · 仅号主可用', tone: 'ok' };
    if (a.canEnable) return { text: '已核对，点「启用」后可在新建会话中选用', tone: 'wait' };
    return { text: '已核对，暂时不能启用，请联系管理员', tone: 'bad' };
  }

  // 五步进度：0 准备账号，1 登录，2 确认授权（登录程序给出第二个网址以后），3 测试连接，4 上线
  const saSteps = computed(() => {
    const j = sa.job;
    if (!j) return [];
    const bad = j.phase === 'error' ? j.step : -1, done = j.phase === 'done';
    return j.steps.map((name, i) => ({
      name, state: i === bad ? 'bad' : done || i < j.step ? 'done' : i === j.step ? 'now' : 'todo',
      note: i === j.step && !done && j.phase !== 'error'
        ? (j.need ? (saNative.value ? '请打开 Google 授权页' : j.round > 1 ? '请打开下面的新网址确认授权' : '请打开登录页登录') : j.phase === 'login' ? '正在处理…' : '') : '',
    }));
  });
  const saRate = computed(() => {
    if (sa.info?.rateLabel) return sa.info.rateLabel;
    const r = sa.info?.rates;
    return r ? `输入 ${r.in} 元、输出 ${r.out} 元、缓存命中 ${r.cr} 元（每百万 token）` : '';
  });
  const saMine = computed(() => sa.info?.mine || []);
  // 原生：已登记的号一个列表，接上了 Google 账号的在前，还没接的在后（行里给「继续登录」）
  const saPending = computed(() => saNative.value ? saMine.value.filter(a => !a.authenticated) : []);
  const saReady = computed(() => saNative.value ? [...saMine.value.filter(a => a.authenticated), ...saPending.value] : saMine.value);
  const saJobRow = computed(() => saMine.value.find(a => a.name === sa.job?.name) || null);
  const saTitle = computed(() => {
    const j = sa.job;
    if (j && sa.view !== 'intro') {
      if (j.kind === 'verify') return `核对 ${j.name}`;
      if (j.kind === 'relogin') return saNative.value ? `继续登录 ${j.name}` : `重新登录 ${j.name}`;
      if (saNative.value) return `新登记 ${j.name}`;
    }
    if (sa.view === 'choose') return '添加号';
    return saNative.value ? '原生 Antigravity 号' : '添加 Amazon Quick 号';
  });

  return { sa, openSelfAdd, closeSelfAdd, saStart, saRelogin, saSubmit, saCancel, saPause, saScale, saOpenLogin, saCopyLogin, saAgain,
           saSteps, saRate, saMine, saNative, saSelectProvider, saVerify, saPublish, saCanBack, saBack, saState, saPending, saReady,
           saJobRow, saTitle };
}
