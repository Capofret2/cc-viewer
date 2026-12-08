// 找会话、开会话：文件选择器、全部会话看板、最近会话菜单、新建会话，以及给会话打标签
const { ref, reactive, computed, watch, nextTick } = Vue;
import { api, fileName, touch, store, say, fail, who, me, dn, persistRef, persistReactive, shortSpan, canBuzz, setBuzz } from './util.js';
import { setXxlb } from './xxlb.js';
import { setTagColors, tagColors } from './tag-color.js';
import { setRates, spentPoints, yuan } from './points.js';
import { noteSites } from './acct-tag.js';
import { withTab } from './tabs.js';
import { diagnosticBirth } from './diagnostics.js';

export function useSessions({ tabs, current, select, openTab, readonly, newFresh, promote, personaOf, rememberPersona, confirmPersona, shownModel }) {
  // 添加会话 / 浏览文件夹
  const picker = reactive({ open: false, input: '', error: '', path: '', parent: '', entries: [], root: '' });
  // 本组账号（不能用的号带 banned 和原因）和服务器启动时定的默认账号，只读模式下都是空的
  const accounts = ref([]);
  // sharedHome：共用环境运行 Claude 的那个用户的家目录（服务器 /api/environments 给，旧后端没有）
  const environments = reactive({ enabled: false, ready: false, environment: null, sharedHome: '', userHome: '', accounts: [], busy: false, error: '' });
  async function loadEnvironments() {
    try { Object.assign(environments, await api('/api/environments'), { error: '' }); }
    catch (e) { environments.error = e.message; }
  }
  async function createEnvironment() {
    if (environments.busy) return;
    environments.busy = true;
    environments.error = '';
    try {
      Object.assign(environments, await api('/api/environments', { method: 'POST' }));
      say(me.newUser ? '您的工作环境已就绪' : '独立环境已创建，旧会话不变');
    } catch (e) { environments.error = e.message; }
    finally { environments.busy = false; }
  }
  // 新用户（服务器 users.is_new；旧后端不给 newUser，一切照旧）只有独立环境，界面上不提共用环境。
  // 注册时服务器就建好了；那时没建成，打开页面时这里再建一次（一次页面只自动建一回，再不成由用户点「重试」），
  // 还没建好时不让发话、不让选文件夹新建，不会改用共用环境
  const needEnvironment = () => !!me.newUser && environments.enabled && !environments.environment;
  let autoTried = false;
  watch(() => needEnvironment() && environments.ready && !environments.error && !environments.busy, go => {
    if (go && !autoTried) { autoTried = true; createEnvironment(); }
  });
  // 只能在独立环境里开会话：新用户，或者在设置里关了共用环境（feature，在下面）的人，都得已经有了独立环境
  const onlyPrivate = () => !!environments.environment && (!!me.newUser || !feature('shared'));
  const envNotReady = () => (environments.busy ? '您的工作环境正在准备，请稍候'
    : `您的工作环境尚未就绪${environments.error ? `：${environments.error}` : ''}`);
  // 这个环境的家目录（绝对路径），新会话页工作区那颗药丸照它填；取不到（旧后端、环境信息还没到）是空的，照旧用 ~。
  // 实例开了每人一个工作目录时（服务器给 userHome，见 server.user_dir），共用环境填这个人自己的目录：
  // Claude Code 的自动记忆按工作目录分，大家都在家目录里开会话，记忆就全混在一份里
  const homeOf = kind => (kind === 'private' ? environments.environment?.home : environments.userHome || environments.sharedHome) || '';
  function changeEnvironment(tab, kind) {
    if (tab.busy) return;
    tab.environment = kind;
    // 换环境时工作区一律回到新环境的家目录：两边的家目录互相进不去，
    // 一个环境里填的路径换过去多半打不开
    tab.cwd = homeOf(kind) || '~';
    if (kind === 'private') tab.visible = [];
  }
  // 新会话页上选环境：还没建独立环境的，选「独立」就当场创建，建好再换过去；没建成原因写在工作区那一行下面（environments.error）
  async function pickEnvironment(tab, kind) {
    if (tab.busy) return;
    if (kind === 'private' && !environments.environment) {
      tab.envCreating = true;
      try { await createEnvironment(); } finally { tab.envCreating = false; }
      if (!environments.environment) return;
    }
    changeEnvironment(tab, kind);
  }
  // 环境信息比新会话标签页晚到时，标签页先填了 ~（或上次记下的共用家目录）：还没动过的换成家目录的绝对路径（开了每人一个目录就是自己的目录）
  watch(() => [environments.sharedHome, environments.userHome, environments.environment?.home], () => {
    for (const t of tabs.value) if (t.fresh && !t.busy && homeOf(t.environment)
      && (t.cwd === '~' || (t.environment !== 'private' && t.cwd === environments.sharedHome))) t.cwd = homeOf(t.environment);
  });
  const defaultAccount = ref('');
  // 权限模式的选项和默认值：新会话标签页还没有会话，看板上的权限下拉从这里拿
  const modeList = ref([]), defaultMode = ref('');
  // 思考强度的几档（模型下拉里选；不选就按 Claude Code 自己的设置）
  const effortList = ref([]);
  // 没选过、Claude Code 设置里也没给这个模型写强度时，服务器拉起 CLI 带的那档（server.launch_effort）；旧后端不给是 null
  const defaultEffort = ref(null);
  // Claude 号没选过模型、设置里也没写默认模型时，服务器拉起 CLI 带的那个（server.launch_model）；旧后端不给是 null
  const defaultModel = ref(null);
  // API 号（智谱、DeepSeek）各家能选的模型（服务器 instance.API_MODELS，第一个是默认）；旧后端不给是 null
  const apiModels = ref(null);
  // 服务器的配置：浏览的起点，以及是不是只读模式启动的（只读就没有输入框、不连 Claude）。
  // 没取到时不能当成只读：说清楚，看板上挂着「点这里重试」，「只读」标签也不显示
  const configError = ref('');
  // 分享链接由后端签发随机凭证；旧后端没有这项能力时明说，不复制一个打不开的旧式链接。
  const publicShare = ref(false);
  const sidePages = ref(false);   // 后端认得 /api/side（侧边栏一页页取）；旧后端不给，照旧一次取全部
  // 侧边栏随推送下发着（tabs.js 的推送连接收到了新后端的 sideFeed，见 onSide）：状态点不再每 3 秒问，分身药丸、列表等服务器说变了再取；
  // 推送断了、连的是没重启的旧后端时是 false，一切照旧轮询
  const sideFeed = ref(false);
  const sideStatus = ref(false);  // 后端认得 /api/side/status（侧边栏的状态点）；旧后端不给，只有这台设备上开着的会话有点
  const sideFilterOk = ref(false);  // 后端认得侧边栏的筛选（/api/side 的 state、tag 和 /api/side/tags）
  const sidePins = ref(false);   // 后端认得置顶（/api/side 第一页带 pinned、/api/side/pin）；旧后端不给，不出置顶
  const sideGroups = ref(false);   // 后端认得分组（/api/side 第一页带 groups、/api/side/groups、/api/side/move）；旧后端不给，不出分组
  const archiveApi = ref(false);   // 后端认得归档（/api/sessions/{tid}/archived）；旧后端不给，照旧调改名以前的 /deleted，做的是同一件事
  const firstMessageImages = ref(false);   // 旧后端没有这个能力标记：带图首句要明确拦下，不能只发文字
  async function shareLink(s) {
    if (!publicShare.value) throw new Error('当前服务器还没有启用分享链接；请等服务更新后重试');
    // 看板/侧边栏的卡片未必开过；旧的打开接口照常能用，签发仍只由有权的人完成。
    if (!tabs.value.some(t => t.id === s.id)) await api('/api/tabs', { method: 'POST', body: { path: s.path, focus: true } });
    const { url } = await api(`/api/tabs/${s.id}/public-share`, { method: 'POST' });
    return url;
  }
  async function revokeShare(s) {
    if (!publicShare.value) throw new Error('当前服务器还没有启用分享链接；请等服务更新后重试');
    if (!tabs.value.some(t => t.id === s.id)) await api('/api/tabs', { method: 'POST', body: { path: s.path, focus: true } });
    return api(`/api/tabs/${s.id}/public-share`, { method: 'DELETE' });
  }
  // 侧边栏的「最近」要先知道后端认不认分页（sidePages），所以取会话列表之前先等配置（rootDone，loadRootNow 自己接住错误、不会抛）
  let rootDone = null;
  const loadRoot = () => (rootDone = loadRootNow());
  const loadRootNow = async () => {
    try {
      const c = await api('/api/config');
      picker.root = c.root;
      readonly.value = c.readonly !== false;
      accounts.value = c.accounts || [];
      noteSites(accounts.value);   // 中转站号的标签写站名（acct-tag.js）
      defaultAccount.value = c.account || '';
      modeList.value = c.modes || [];
      defaultMode.value = c.defaultMode || '';
      effortList.value = c.efforts || [];
      defaultEffort.value = c.defaultEffort || null;
      defaultModel.value = c.defaultModel || null;
      apiModels.value = c.apiModels || null;
      publicShare.value = !!c.publicShare;
      sidePages.value = !!c.sidePages;
      sideStatus.value = !!c.sideStatus;
      sideFilterOk.value = !!c.sideFilter;
      sidePins.value = !!c.sidePins;
      sideGroups.value = !!c.sideGroups;
      archiveApi.value = !!c.archive;
      familyApi.value = !!c.family;
      notifyKey.value = c.notify || '';
      ctxEditApi.value = c.ctxEdit === true;
      pwaCookie.value = c.pwaCookie || '';
      readPwa();
      firstMessageImages.value = c.firstMessageImages === true;
      if (c.call) who.me = c.call;
      if (c.host) who.host = c.host;
      who.pcSetupUrl = c.pcSetupUrl || '';
      setXxlb(c.xxlb === true);   // 部署者放好了看板娘的模型才画（xxlb.js）
      setRates(c.rates);   // 换算点数用的单价
      configError.value = '';
      await loadEnvironments();
    } catch (e) {
      firstMessageImages.value = false;
      configError.value = e.message;
      fail('加载服务器配置', e);
    }
  };
  // 服务器热重读了配置（加号、下号，app.js 看 /api/quota 的 configVersion）：只换号表和默认账号，别的设置照旧。
  // 下架、解除下架、删掉的号先在原来那一组里把那一行收起来（fold 是 app.js 的 rowOut，和折叠那一组同一个动画），收完再换号表：
  // 行外面的 <transition> 跟着行一起删掉，自己播不了离场动画，所以先播完再删。
  // 换过去以后新冒出来的号、能不能用变了的号记进 arrived，那一行播一遍长出来的动画（style.css 的 acct-arrive），一秒后清掉
  const arrived = ref(new Set());
  async function reloadAccounts(fold) {
    try {
      const c = await api('/api/config');
      const next = c.accounts || [];
      const was = new Map(accounts.value.map(a => [a.name, a.banned]));
      const now = new Map(next.map(a => [a.name, a.banned]));
      const going = [...was].filter(([n, b]) => now.get(n) !== b).map(([n]) => n);
      const els = going.flatMap(n => [...document.querySelectorAll(`[data-acct="${CSS.escape(n)}"]`)]);
      // 最后一个下架的号也放出来了：「另有 N 个账号不可用」那一行和展开着的列表换完就没了，一起先收起来
      if (accounts.value.some(a => a.banned) && !next.some(a => a.banned)) els.push(...document.querySelectorAll('.acct-dead, .acct-unavailable'));
      if (fold && els.length) await Promise.all(els.map(el => new Promise(done => fold(el, done))));
      accounts.value = next;
      noteSites(accounts.value);
      defaultAccount.value = c.account || '';
      arrived.value = new Set(next.filter(a => was.get(a.name) !== a.banned).map(a => a.name));
      setTimeout(() => { arrived.value = new Set(); }, 1000);
      // 收起来的行要是换完还在（能不能用变了却还在同一组），停在收起的样子上就看不见了：撤掉收起，让它照 arrived 再长出来
      await nextTick();
      for (const el of els) if (el.isConnected) { el._fold?.cancel(); el.style.overflow = ''; }
    } catch (e) {
      fail('重新读取账号列表', e);
    }
  }
  // 新用户（和关了共用环境的人）在自己的独立环境里浏览、新建（pickerEnv）；别人照旧是共用环境
  const pickerEnv = () => (onlyPrivate() ? 'private' : '');
  async function browse(path) {
    if (needEnvironment()) return (picker.error = envNotReady());
    const env = pickerEnv();
    try {
      Object.assign(picker, await api(`/api/browse?path=${encodeURIComponent(path || '')}${env ? `&environment=${env}` : ''}`), { error: '' });
    } catch (e) { picker.error = e.message; }
  }
  function openPicker() {
    picker.open = true;
    browse(picker.path || picker.root);
  }
  async function addTab(path) {
    try {
      await openTab(path);
      Object.assign(picker, { open: false, input: '', error: '' });
    } catch (e) { picker.error = e.message; }
  }
  // 回车：.jsonl 就打开；留空就在当前文件夹新建会话；输入文件夹（只写名字就按当前文件夹算）就在那里新建
  // 只读模式不能新建会话，输入文件夹就是跳过去找
  async function submitPath() {
    const input = picker.input.trim();
    if (input.endsWith('.jsonl')) return addTab(input);
    const target = !input ? picker.path : /^[\/~]/.test(input) ? input : `${picker.path.replace(/\/$/, '')}/${input}`;
    if (needEnvironment()) return (picker.error = envNotReady());
    const env = pickerEnv();
    try {
      // 顺便确认文件夹存在、把 ~ 展开
      const { path } = await api(`/api/browse?path=${encodeURIComponent(target)}${env ? `&environment=${env}` : ''}`);
      if (readonly.value) { picker.input = ''; return browse(path); }
      Object.assign(picker, { open: false, input: '', error: '' });
      openNewChat(path);
    } catch (e) { picker.error = e.message; }
  }

  // 标签：一个会话可以打好几个，只记在服务器的小文件里，不碰会话记录。
  // allTags 是全部标签（打得多的在前），新建会话和编辑标签时拿来挑
  // 颜色也一起取：页面一打开就要用到（看板标题后面的标签）
  const allTags = ref([]);
  const tagLoad = reactive({ loading: false, loaded: false, error: '' });
  let tagFlight = null, tagTimer = 0, tagFailures = 0, tagAgain = false;
  const TAG_RETRY = [1000, 3000, 8000];
  function loadTags(force = false) {
    if (force === true) { tagFailures = 0; clearTimeout(tagTimer); }
    if (tagFlight) { if (force === true) tagAgain = true; return tagFlight; }
    clearTimeout(tagTimer);
    tagLoad.loading = true;
    tagFlight = api('/api/tags').then(r => {
      if (!Array.isArray(r.tags)) throw new Error('标签列表格式不正确');
      allTags.value = r.tags;
      setTagColors(r.colors);
      tagLoad.loaded = true; tagLoad.error = ''; tagFailures = 0;
      return true;
    }).catch(e => {
      // 后台预取失败只记在标签功能内；旧列表保留，不能当成“没有标签”。
      tagLoad.error = e.message || '标签暂时无法加载';
      const retryable = !e.status || e.status >= 500 || e.status === 408 || e.status === 429;
      if (retryable && !document.hidden && tagFailures < TAG_RETRY.length) {
        const delay = TAG_RETRY[tagFailures++] * (0.9 + Math.random() * 0.2);
        tagTimer = setTimeout(() => loadTags(), delay);
      }
      return false;
    }).finally(() => {
      tagFlight = null; tagLoad.loading = false;
      if (tagAgain) { tagAgain = false; loadTags(); }
    });
    return tagFlight;
  }
  const retryTags = () => loadTags(true);
  const restoreTags = () => { if (!document.hidden && tagLoad.error && !tagLoad.loading) retryTags(); };
  window.addEventListener('online', restoreTags);
  document.addEventListener('visibilitychange', restoreTags);
  loadTags();
  // 给标签挑颜色，color 为 null 就回到按名字自动配色
  async function setTagColor(tag, color) {
    try {
      setTagColors((await api('/api/tags/color', { method: 'POST', body: { tag, color } })).colors);
    } catch (e) { fail(`修改「${tag}」的颜色`, e); }
  }

  // 全部会话总览：分组的卡片墙，左边一栏标签，选中哪个就只看带这个标签的会话（tag 为空是全部）。
  // 服务器给的 groups 总是按工作区分好的；换别的分组方式、按用量排都在这里重排，不用重新请求
  // archived 是归档的会话（服务器给看得到它的人；旧后端叫 deleted，只给会话所属用户和查看器账号），排在卡片墙最下面
  // testWorkspace：服务器给了才出「显示测试会话」开关（旧后端不在组上标 test，开不开都一样）
  // older：时间范围外没列出的会话个数（旧后端不给，是 null）；daysOf：这批卡片是最近几天的（0 是没限）
  const overview = reactive({ open: false, loading: false, error: '', more: false, groups: [], archived: [], tag: '', recentOf: 0, testWorkspace: '',
                             older: null, daysOf: 0 });
  // 测试会话：工作目录在测试工作区里的（服务器在组上标 test），全部会话和最近会话里默认不显示，开关打开才显示。
  // 登录了存在服务器上、各设备共用（一选就存，同默认账号），游客、单用户实例和取不到设置时记在这个浏览器里
  // 开关用 v-model 绑它：存失败时值没变，正在存那一下的重画会把勾选框拨回去，不会显示成已经打开
  const localTests = persistRef('showTests', false);
  const showTests = computed({ get: () => globalSettings.showTests ?? localTests.value, set: on => setShowTests(on) });
  const testsBusy = ref(false);
  async function setShowTests(on) {
    if (typeof globalSettings.showTests !== 'boolean') { localTests.value = on; return; }
    if (testsBusy.value) return;
    testsBusy.value = true;
    try {
      globalSettings.showTests = (await api('/api/settings/show-tests', { method: 'POST', body: { on } })).showTests;
    } catch (e) { fail(on ? '开启「显示测试会话」' : '关闭「显示测试会话」', e); }
    testsBusy.value = false;
  }
  const testFree = computed(() => (showTests.value ? overview.groups : overview.groups.filter(g => !g.test)));
  // 侧边栏的「最近」只列自己的会话（见 recentShown）：别人的（公开的、无主的，查看器账号还有别人的私有会话）
  // 只收在全部会话那一页最下面默认折叠的「其他人的会话」里。只改显示，看得到哪些照旧由服务器定。
  // 全部会话那一页（从账号页的「管理会话」进）：查看器账号看到所有人的会话（查看器账号在那里就是要管所有人的），
  // 别人照旧只看自己的；新用户（me.newUser）是查看器账号也只看自己的
  const ovOwn = computed(() => !!me.newUser || !me.admin);
  // 是不是自己的会话：单用户实例里服务器不发所属用户（owner 一律是 null），会话都是这一个人的
  const isMine = owner => !me.multi || owner === me.name;
  const mineOnly = (groups, mine) => groups.map(g => ({ ...g, sessions: g.sessions.filter(s => isMine(s.owner) === mine) }))
    .filter(g => g.sessions.length);
  const visibleGroups = computed(() => (ovOwn.value ? mineOnly(testFree.value, true) : testFree.value));
  const othersOpen = ref(false);
  const archOpen = ref(false);   // 已归档默认收成一行
  const othersGroup = computed(() => {
    if (!ovOwn.value) return { key: 'others', sessions: [] };
    const all = mineOnly(testFree.value, false).flatMap(g => g.sessions.map(s => ({ ...s, ws: g.name })));
    return { key: 'others', sessions: (overview.tag ? all.filter(s => s.tags?.includes(overview.tag)) : all).sort((a, b) => b.mtime - a.mtime) };
  });
  // 看法存在浏览器里（和主题、显示开关一样是本地偏好）：group 按目录 dir / 按所属用户 owner / 不分组 none；
  // sort 是最近更新 mtime，或最近 mins 分钟的用量 recent（谁都能选，只算自己看得到的会话）。
  // 用户管理、余额看板里的「最近多少分钟」也用这个 mins，几处填一样的数才对得上
  // adminSort 是用户管理的排序：注册先后 join，或最近用量 recent；boardSort 是余额看板的：余额 balance、join、recent、屏幕时间 screen。
  // 一开始全部会话不分组，三处都按最近 300 分钟的用量排。v 是这套默认值的版本：
  // 以前存下的看法是旧默认值时期的，整份作废一次，让每个人都从新的初始状态开始
  // days 是只列最近几天更新过的（OV_DAYS，0 是不限；旧本地存档里没有该字段时取默认的 7 天）
  const ovView = persistReactive('overviewView',
    { v: 3, group: 'none', sort: 'recent', mins: 300, adminSort: 'recent', boardSort: 'recent', days: 7 },
    saved => (saved.v === 3 ? saved : {}));
  const OV_DAYS = [7, 14, 30, 90, 0];
  const ovDayOptions = OV_DAYS.map(d => ({ value: d, label: d ? `最近 ${d} 天` : '全部时间' }));
  // 实际生效的：按所属用户分组只在多用户实例里有（单用户实例的会话都是同一个人的）
  const ovGroup = computed(() => (ovView.group === 'owner' && !me.multi ? 'dir' : ovView.group));
  const byRecent = computed(() => ovView.sort === 'recent');
  const okMins = () => Number.isFinite(ovView.mins) && ovView.mins > 0 && ovView.mins <= 43200;
  const openedIds = computed(() => new Set(tabs.value.map(t => t.id)));
  async function openOverview() {
    Object.assign(overview, { open: true, loading: true, error: '', more: false });
    const recent = byRecent.value;
    if (recent && !okMins()) {
      Object.assign(overview, { loading: false, error: '分钟数须大于 0 且不超过 43200' });
      return;
    }
    if (!OV_DAYS.includes(ovView.days)) {
      Object.assign(overview, { loading: false, error: '时间范围无效，请在右上角重新选择' });
      return;
    }
    try {
      const span = ovView.days;
      const qs = [recent && `mins=${ovView.mins}`, span && `days=${span}`].filter(Boolean).join('&');
      const { groups, archived, deleted, testWorkspace, older } = await api(`/api/overview${qs ? `?${qs}` : ''}`);
      overview.groups = groups;
      // 服务器给了 older 才是按时间范围列的；旧后端不认 days、照旧全列，不能写成「只列了最近几天」
      overview.older = typeof older === 'number' ? older : null;
      overview.daysOf = typeof older === 'number' ? span : 0;
      // 卡片上谁、什么时候归档的：新后端在 archived，旧后端在 deleted
      overview.archived = (archived || deleted || []).map(s => ({ ...s, archived: s.archived || s.deleted || {} }));
      overview.testWorkspace = testWorkspace || '';
      // 记下这批卡片上的用量是最近几分钟的，标题上照它写；没带用量就是 0。
      // 旧版服务器不认 mins、卡片上不带 recent：那是取不到，不能写成「没有用量」
      const stale = recent && groups.some(g => g.sessions.some(s => !s.recent));
      overview.recentOf = recent && !stale ? ovView.mins : 0;
      // 旧后端不认的两样照实写出来：最近用量、时间范围（不给 older 就是照旧全列了）
      const old = [stale && '服务器版本过旧，暂不支持最近用量，已按最近更新排序',
                   typeof older !== 'number' && span && '服务器版本较旧，暂不支持按时间范围列，列出的是全部会话'].filter(Boolean);
      if (old.length) overview.error = old.join('；');
    } catch (e) { overview.error = e.message; }
    overview.loading = false;
  }
  // 「显示更早的」：时间范围放宽一档再列（7 → 14 → 30 → 90 天 → 全部），一档档来，不一下子全扫
  function widenOverview() {
    ovView.days = OV_DAYS[OV_DAYS.indexOf(ovView.days) + 1] ?? 0;
    openOverview();
  }
  // 卡片上这段时间的用量合计成点数（免费加限量），没用过、或者模型没有单价就是 0
  const recentPts = s => spentPoints(s.recent?.spent) || 0;
  // 按模型的 token 数（{模型: {in, cw, cr, out, n}}）加进 into
  function addModels(into, add) {
    for (const [model, u] of Object.entries(add || {})) {
      const t = into[model] ||= {};
      for (const [k, v] of Object.entries(u)) t[k] = (t[k] || 0) + v;
    }
  }
  // 左栏：看板里出现的标签和各自的会话数，多的在前（藏起来的测试会话不算）
  const tagCounts = computed(() => {
    const n = {};
    for (const g of visibleGroups.value) for (const s of g.sessions) for (const t of s.tags || []) n[t] = (n[t] || 0) + 1;
    return Object.entries(n).sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0], 'zh'))
      .map(([name, count]) => ({ name, count }));
  });
  // 按选的分组方式重新分组、排序，再按标签筛，筛空了的组整组不显示。
  // 按用量排时组内用量多的在前，这段时间没用过的排在后面、按最近更新；组和组之间按组内合计，一样（都是 0）再按最近更新
  const shownGroups = computed(() => {
    const all = visibleGroups.value.flatMap(g => g.sessions.map(s => ({ ...s, ws: g.name })));
    const kept = overview.tag ? all.filter(s => s.tags?.includes(overview.tag)) : all;
    const parts = new Map();
    for (const s of kept) {
      const key = ovGroup.value === 'dir' ? s.ws : ovGroup.value === 'owner' ? (s.owner || '') : '';
      if (!parts.has(key)) parts.set(key, []);
      parts.get(key).push(s);
    }
    const recent = overview.recentOf > 0;
    const byTime = (a, b) => b.mtime - a.mtime;
    const groups = [...parts].map(([key, sessions]) => {
      sessions.sort(recent ? (a, b) => recentPts(b) - recentPts(a) || byTime(a, b) : byTime);
      // 组标题上的合计：各会话按模型的 token 数加起来，免费、限量、预定付掉的照样分颜色写
      const use = { spent: {}, paid: {}, blue: {} };
      if (recent) {
        for (const s of sessions) {
          addModels(use.spent, s.recent?.spent); addModels(use.paid, s.recent?.spentPaid); addModels(use.blue, s.recent?.spentBlue);
        }
      }
      return { key: `${ovGroup.value}:${key}`, name: ovGroup.value === 'dir' ? key : ovGroup.value === 'owner' ? (key ? dn(key) : '无主') : '全部会话',
               dir: ovGroup.value === 'dir', sessions, newest: Math.max(...sessions.map(s => s.mtime)),
               use, recent: recent ? spentPoints(use.spent) || 0 : 0 };
    });
    return groups.sort((a, b) => b.recent - a.recent || b.newest - a.newest);
  });
  // 电脑上悬停就筛，移开不取消（不然挪去点卡片的路上筛选就没了）；手机上点一下
  const hoverTag = t => { if (!touch) overview.tag = t; };
  // 手机上的标签是两行药丸，各按自己的宽度排、一起横滑：按顺序分成两段，取两段最接近的分法，把外层定成长的那段宽，
  // 折行就正好落在这里。量 offsetWidth（弹窗弹出时带缩放，量外框会偏小）；它是取整的，还多出第三行就再放宽一点
  let tagRowsEl = null;
  function fitTagRows() {
    const el = tagRowsEl;
    if (!el) return;
    el.style.width = '';
    if (!narrow.matches || el.children.length < 2) return;
    const ws = [...el.children].map(b => b.offsetWidth), gap = 6;
    // 刚插进页面、还没排版时量到的是 0，拿它定宽会把标签排成一列（关了再打开时碰到过）：下一帧画之前再量
    if (ws.some(w => !w)) { requestAnimationFrame(() => tagRowsEl === el && el.isConnected && fitTagRows()); return; }
    const len = a => a.reduce((n, w) => n + w, 0) + gap * (a.length - 1);
    let best = Infinity;
    for (let k = 1; k < ws.length; k++) best = Math.min(best, Math.max(len(ws.slice(0, k)), len(ws.slice(k))));
    let width = best + 1;
    el.style.width = `${width}px`;
    for (let i = 0; i < 20 && new Set([...el.children].map(b => b.offsetTop)).size > 2; i++) el.style.width = `${width += 4}px`;
  }
  function tagRowsRef(el) { tagRowsEl = el; if (el) fitTagRows(); }

  // 会话多的工作区默认只露前三行卡片，其余收起来。一行几张按卡片墙的宽度算（和样式里
  // 「每张至少 200px、间距 8px、自动排满」一致；窄屏固定两列，和样式里 760px 那一档一致），
  // 展开过的工作区在页面开着时记住
  const FOLD_ROWS = 3;
  const perRow = ref(4);
  const openGroups = reactive(new Set());
  const narrow = matchMedia('(max-width: 760px)');
  narrow.addEventListener('change', fitTagRows);
  const groupsWatcher = new ResizeObserver(([e]) => {
    perRow.value = narrow.matches ? 0 : Math.max(1, Math.floor((e.target.clientWidth - 4 + 8) / (200 + 8)));
  });
  function groupsRef(el) {
    groupsWatcher.disconnect();
    if (el) groupsWatcher.observe(el);
  }
  // 手机上一行一个会话，先露十个（perRow 记 0）；电脑上卡片墙露三行
  const foldAt = computed(() => (perRow.value ? perRow.value * FOLD_ROWS : 10));
  const cardsOf = g => (openGroups.has(g.key) ? g.sessions : g.sessions.slice(0, foldAt.value));
  const toggleGroup = name => (openGroups.has(name) ? openGroups.delete(name) : openGroups.add(name));
  // 归档的会话（见服务器 users.py「归档的会话」）：照样按标签筛，和工作区一样只露前三行
  // 已归档收着时露几张：一行（手机上 perRow 是 0，一张不露）；点开了照常按折叠行数算
  const archCards = computed(() => (archOpen.value ? cardsOf(archGroup.value) : archGroup.value.sessions.slice(0, perRow.value)));
  const archGroup = computed(() => ({ key: 'archived',
    sessions: overview.tag ? overview.archived.filter(s => s.tags?.includes(overview.tag)) : overview.archived }));
  // 归档、取消归档（父会话连同分身、子会话，服务器 archive_family）：交回动到的会话的标签页编号。
  // 旧后端没有 /archived，调改名以前的 /deleted（同一件事，只是分身、子会话不跟着，交回的就只有它自己）
  async function setArchived(id, on) {
    if (!archiveApi.value) {
      await api(`/api/sessions/${id}/deleted`, { method: 'POST', body: { deleted: on } });
      return { ids: [id], count: 1 };
    }
    return api(`/api/sessions/${id}/archived`, { method: 'POST', body: { archived: on } });
  }
  // 刚归档的会话：卡片墙和最近会话里拿掉，最近会话下次悬停重新取。侧边栏里的行先原地淡出，再让别的行补上来（同 movePin）
  async function forget(ids) {
    const drop = new Set(ids);
    const calm = matchMedia('(prefers-reduced-motion: reduce)').matches;
    const els = sideRowEls().filter(el => drop.has(el.dataset.id));
    if (els.length && !calm) {
      await Promise.all(els.map(el => el.animate([{ opacity: 1 }, { opacity: 0 }], { duration: 160, fill: 'forwards' }).finished.catch(() => {})));
    }
    await flipSide(() => {
      for (const g of overview.groups) g.sessions = g.sessions.filter(s => !drop.has(s.id));
      overview.groups = overview.groups.filter(g => g.sessions.length);
      recentAll.value = recentAll.value.filter(s => !drop.has(s.id));
      pinnedAll.value = pinnedAll.value.filter(s => !drop.has(s.id));
      for (const g of groupsAll.value) g.rows = g.rows.filter(s => !drop.has(s.id));
      for (const id of drop) rowMap.delete(id);
    });
    recentAt = 0;
  }
  // 取消归档：卡片上的按钮写「正在取消…」防连点；好了这张卡片从「已归档」里淡出，整个卡片墙重新取一遍，
  // 它回到原来的工作区里，回来的卡片淡入一下（cardIn），一眼看得出回到了哪里
  const cardIn = ref(new Set());
  // 「已归档」的卡片离场时钉在原位（绝对定位在 .cards 里）：网格里留着它，别的卡片要等它删掉才挪、会一下跳过去；
  // 不钉的话绝对定位的网格项跳到左上角
  function pinLeave(el) {
    const { offsetTop: top, offsetLeft: left, offsetWidth: width, offsetHeight: height } = el;
    Object.assign(el.style, { position: 'absolute', top: `${top}px`, left: `${left}px`, width: `${width}px`, height: `${height}px` });
  }
  async function unarchive(s) {
    if (s.restoring) return;
    s.restoring = true;
    const name = s.title || fileName(s.path);
    try {
      const r = await setArchived(s.id, false);
      const back = new Set(r.ids?.length ? r.ids : [s.id]);
      say(r.count > 1 ? `已取消归档「${name}」和它的 ${r.count - 1} 个分身、子会话` : `已取消归档「${name}」`, { ms: 4000 });
      overview.archived = overview.archived.filter(x => !back.has(x.id));
      recentAt = 0;
      await openOverview();
      cardIn.value = back;
      setTimeout(() => { if (cardIn.value === back) cardIn.value = new Set(); }, 1200);
    } catch (e) { fail(`取消归档「${name}」`, e); }
    s.restoring = false;
  }
  // 选了卡片就关弹窗：一次只看一个会话
  async function pickCard(s) {
    try {
      await openTab(s.path);
      overview.error = '';
      overview.open = false;
    } catch (e) { overview.error = e.message; }
  }

  // 没有悬停的设备上，菜单改成点一下展开；点别处收起
  const openDd = ref('');
  function toggleDd(name) {
    openDd.value = openDd.value === name ? '' : name;
  }
  window.addEventListener('click', e => { if (!e.target.closest('.dd')) openDd.value = ''; });

  // 侧边栏的「最近」：打开侧边栏时取；5 秒内重复打开不重新拉
  const recentAll = ref([]);
  // 置顶的会话：服务器从分页里拿出来、第一页一次全给（/api/side 的 pinned），排在「最近」最上面，不进 recentAll
  const pinnedAll = ref([]);
  // 分组（见下面 sideSections）：[{id, name, rows}]，rows 和「最近」共用 rowMap 里的行对象，同置顶一样第一页一次全给
  const groupsAll = ref([]);
  const groupsErr = ref('');   // 服务器说分组的记录读不出来：写在列表顶上，不能当成没有分组
  // recentState：'' 还没取过，loading 正在取，ok 取到了，否则是出错的原因（面板里写出来，下次悬停再试）
  const recentState = ref('');
  let recentAt = 0;
  // 侧边栏一页页取、看到哪儿画到哪儿（一次取回名下八百多个会话、全画出来的话，
  // 开侧边栏、换会话都要重画几百行，很卡）。recentKind 是 recentAll 里装的是哪种：side 侧边栏分页取的（带着测试会话开没开），
  // all 一次取全部的（不认分页的旧后端）；换了种类整份重来。
  // 行按会话编号留着同一个对象（rowMap），重新取到只改变了的字段，没变的行不用重画
  const SIDE_PAGE = 50;
  const recentKind = ref('');
  const rowMap = new Map();
  const sideShown = ref(SIDE_PAGE);   // 侧边栏画到第几行，每次打开侧边栏从头算
  const sideMore = ref(false);   // 服务器那边还有更早的没取
  const sideMoreState = ref('');   // 取更早的那一页：'' 闲着，loading 正在取，否则是出错的原因
  let sideGen = 0;   // 换了种类就加一，还在路上的翻页回来对不上就扔掉
  function patchRows(cards) {
    return cards.map(c => {
      const row = rowMap.get(c.id);
      if (!row) {
        const r = reactive(c);
        rowMap.set(c.id, r);
        return r;
      }
      for (const [k, v] of Object.entries(c)) if (JSON.stringify(row[k]) !== JSON.stringify(v)) row[k] = v;
      return row;
    });
  }
  const sideCard = c => ({ ...c, ws: fileName(c.ws) || c.ws });
  // 第二级缓存：第一页存在这台设备上（各实例端口不同，本来就分开；再按人、按开没开测试会话分开），
  // 页面一打开先画出上次的，取到新的马上换上；没取到新的，列表顶上写明下面是上次的。退出登录时清掉（users.js 的 logout）
  const sideKey = kind => `sideRows:${me.name || ''}:${kind}`;
  // 「最近」右边漏斗（state：unread 有新消息、attention 需要处理、run 进行中，空是全部）和标签（tag，空是全部）两个筛选，
  // 记在这台设备上。服务器那边筛好再分页（/api/side 的 state、tag）；前端在取到的里面照样再筛一遍（recentShown）：
  // 状态一变（进行中的干完了）这一行马上按新的点走，旧后端不认这两个参数时也只是少了没取到的那几页
  const sideFilter = persistReactive('sideFilter', { state: '', tag: '' });
  const SIDE_STATES = { unread: ['unread'], attention: ['limit', 'error'], run: ['run'] };
  const SIDE_STATE_NAMES = { unread: '有新消息', attention: '需要处理', run: '进行中' };
  const sideFilterLabel = computed(() => [SIDE_STATE_NAMES[sideFilter.state], sideFilter.tag].filter(Boolean).join(' · ') || '全部');
  // 种类里带着筛选：换了筛选整份重来，存在设备上的第一页也按筛选分开
  const sideKind = () => `side${showTests.value ? 1 : 0}:${sideFilter.state}:${sideFilter.tag}`;
  function prefillSide() {
    if (recentAll.value.length) return;
    const kind = sideKind();
    const rows = store.get(sideKey(kind), null), pinned = store.get(`${sideKey(kind)}:pin`, []), grp = store.get(`${sideKey(kind)}:grp`, []);
    if (!Array.isArray(rows) || !rows.length) return;
    recentKind.value = kind;
    rowMap.clear();
    recentAll.value = patchRows(rows);
    pinnedAll.value = Array.isArray(pinned) ? patchRows(pinned) : [];
    groupsAll.value = Array.isArray(grp) ? grp.map(g => ({ id: g.id, name: g.name, rows: patchRows(g.rows || []) })) : [];
  }
  const sideUrl = more => `/api/side?limit=${SIDE_PAGE}&tests=${showTests.value ? 1 : 0}`
    + `${sideFilter.state ? `&state=${sideFilter.state}` : ''}${sideFilter.tag ? `&tag=${encodeURIComponent(sideFilter.tag)}` : ''}${more}`;
  // 排在 last 后面的（更早更新的；一样时按路径，同服务器）
  const olderThan = (s, last) => s.mtime < last.mtime || (s.mtime === last.mtime && s.path > last.path);
  // flip：定时重取（app.js）时用，顺序变了的行滑到新位置，不在用户眼前直接跳
  async function loadRecent({ flip = false } = {}) {
    await rootDone;
    const kind = sidePages.value ? sideKind() : 'all';
    if (kind === recentKind.value && Date.now() - recentAt < 5000) return;
    recentAt = Date.now();
    if (kind !== recentKind.value) {
      recentKind.value = kind;
      rowMap.clear();
      recentAll.value = [];
      pinnedAll.value = [];
      sideMore.value = false;
      sideMoreState.value = '';
      sideGen++;
      recentState.value = 'loading';
    } else if (recentState.value !== 'ok') recentState.value = 'loading';
    const gen = sideGen;
    try {
      if (kind !== 'all') {
        // 只重新取第一页，和手里已经取到的接起来：后面那些没更新过（更新过的会挪进第一页），原样留着；
        // 第一页最后一行之前、却不在第一页里的，是删掉了或者不归自己了，扔掉
        const r = await api(sideUrl(''));
        if (gen !== sideGen) return;
        // 置顶的先换上，手里后面那些里有它们（别的设备上刚钉住的）就拿掉；反过来刚取消的会出现在第一页或者以后的页里
        const apply = () => {
          // 分组里的（旧后端不给 groups 就是没有分组）和置顶的一样：手里后面那些里有它们（别的设备上刚挪进组的）就拿掉
          const grps = (r.groups || []).map(g => ({ id: g.id, name: g.name, rows: patchRows(g.items.map(sideCard)) }));
          const pinned = patchRows((r.pinned || []).map(sideCard));
          const pinIds = new Set(pinned.concat(grps.flatMap(g => g.rows)).map(s => s.id));
          const top = patchRows(r.items.map(sideCard));
          if (!r.more) {
            recentAll.value = top;
            sideMore.value = false;
          } else {
            const ids = new Set(top.map(s => s.id)), last = top[top.length - 1];
            const rest = recentAll.value.filter(s => !ids.has(s.id) && !pinIds.has(s.id) && olderThan(s, last));
            for (const s of recentAll.value) if (!ids.has(s.id) && !pinIds.has(s.id) && !olderThan(s, last)) rowMap.delete(s.id);
            recentAll.value = top.concat(rest);
            if (!rest.length) sideMore.value = true;
          }
          for (const s of pinnedAll.value.concat(groupsAll.value.flatMap(g => g.rows))) {
            if (!pinIds.has(s.id) && !recentAll.value.includes(s)) rowMap.delete(s.id);
          }
          pinnedAll.value = pinned;
          groupsAll.value = grps;
          groupsErr.value = r.groupsError || '';
        };
        if (flip) await flipSide(apply);
        else apply();
        store.set(sideKey(kind), recentAll.value.slice(0, SIDE_PAGE));
        store.set(`${sideKey(kind)}:pin`, pinnedAll.value);
        saveGroups();
      } else {
        // 走到这里是不认分页的旧后端：mine=1 让它只算自己名下的，不认就照旧全给，下面照样筛
        const { groups } = await api('/api/overview?mine=1');
        if (gen !== sideGen) return;
        recentAll.value = patchRows(groups.flatMap(g => g.sessions.map(s => ({ ...s, ws: fileName(g.name) || g.name, test: !!g.test })))
          .sort((a, b) => b.mtime - a.mtime));
      }
      recentState.value = 'ok';
    } catch (e) {
      if (gen !== sideGen) return;
      recentAt = 0;
      recentState.value = `加载失败：${e.message}`;
    }
  }
  // 侧边栏滚到底：手里还有没画的就多画一页，都画完了、服务器那边还有，就取下一页。接上了返回 true
  async function moreSide() {
    if (sideMoreState.value === 'loading') return false;
    if (recentShown.value.length > sideShown.value) {
      sideShown.value += SIDE_PAGE;
      return true;
    }
    const last = recentAll.value[recentAll.value.length - 1];
    if (recentKind.value === 'all' || !sideMore.value || !last) return false;
    sideMoreState.value = 'loading';
    const gen = sideGen;
    try {
      const r = await api(sideUrl(`&before=${encodeURIComponent(`${last.mtime}:${last.path}`)}`));
      if (gen !== sideGen) return false;
      const have = new Set(recentAll.value.map(s => s.id));
      recentAll.value = recentAll.value.concat(patchRows(r.items.map(sideCard).filter(c => !have.has(c.id))));
      sideMore.value = r.more;
      sideShown.value += SIDE_PAGE;
      sideMoreState.value = '';
      return true;
    } catch (e) {
      if (gen === sideGen) sideMoreState.value = `更早的会话加载失败：${e.message}`;
      return false;
    } finally {
      if (gen !== sideGen) sideMoreState.value = '';
    }
  }
  // 列表底下垫一行（sideMoreRef），滚到离它 300px 就接下一页。接上以后它要是还在眼前（列表短），观察者不会再报一次，
  // 所以重新挂一遍让它再看一眼；没接上（出错、到底了）不重挂，免得出错时一直重试，出错由那一行写出来、点它重试
  let moreEl = null;
  const moreIo = new IntersectionObserver(es => {
    if (es.some(e => e.isIntersecting)) moreSide().then(ok => ok && Vue.nextTick(rewatch));
  }, { rootMargin: '300px 0px' });
  function rewatch() {
    if (!moreEl) return;
    moreIo.unobserve(moreEl);
    moreIo.observe(moreEl);
  }
  const sideMoreRef = el => {
    if (el === moreEl) return;
    if (moreEl) moreIo.unobserve(moreEl);
    moreEl = el;
    if (el) moreIo.observe(el);
  };
  const sideHasMore = computed(() => recentShown.value.length > sideShown.value || (recentKind.value !== 'all' && sideMore.value));
  function retryMore() {
    if (sideMoreState.value === 'loading') return;
    sideMoreState.value = '';
    moreSide().then(ok => ok && Vue.nextTick(rewatch));
  }
  // 测试会话照全部会话那个开关藏起来，只列自己的，再按右边漏斗和标签筛，下面几样都从这份拿
  // 置顶的排在最前面，筛法一样
  const sideKeep = s => (showTests.value || !s.test) && isMine(s.owner)
    && (!sideFilter.tag || s.tags?.includes(sideFilter.tag))
    && (!sideFilter.state || SIDE_STATES[sideFilter.state].includes(sideDot(s)));
  const recentShown = computed(() => pinnedAll.value.concat(recentAll.value).filter(sideKeep));
  // 置顶、取消置顶（手机上往右划一行，电脑上会话菜单里）：当场挪过去，再告诉服务器；没存上就挪回去、说清楚。
  // 置顶的照最近更新排在最上面；取消的插回「最近」里它该在的位置，比手里最后一行还早、后面还有没取的，就等翻到那一页再出现
  const byNewest = (a, b) => b.mtime - a.mtime || (a.path < b.path ? -1 : 1);
  function placePin(s, on) {
    s.pinned = on;
    if (on) {
      recentAll.value = recentAll.value.filter(x => x !== s);
      pinnedAll.value = [...pinnedAll.value.filter(x => x !== s), s].sort(byNewest);
    } else {
      pinnedAll.value = pinnedAll.value.filter(x => x !== s);
      const last = recentAll.value[recentAll.value.length - 1];
      if (!sideMore.value || !last || !olderThan(s, last)) recentAll.value = [...recentAll.value, s].sort(byNewest);
    }
  }
  // 挪的时候各行从原来的位置滑到新位置：挪之前量一遍各行，挪完再量，差多少就从那里动画回原位（FLIP），
  // 节奏同侧边栏别处那条带回弹的曲线；新露出来的行淡入。取消置顶的要去的位置还没取到（会从列表里消失）就先原地淡出，再让别的行补上来
  const FLIP_MS = 300, FLIP_EASE = 'cubic-bezier(0.3, 1.18, 0.5, 1)';
  // 分组的标题行也一起量（data-id 写 g:组 id）：建组、删组、挪进挪出时它们一样滑到新位置、新的淡入
  const sideRowEls = () => [...document.querySelectorAll('.side .side-sess[data-id], .side .side-grp-head[data-id]')];
  async function movePin(s, on) {
    const calm = matchMedia('(prefers-reduced-motion: reduce)').matches;
    const last = recentAll.value[recentAll.value.length - 1];
    const gone = !on && sideMore.value && last && olderThan(s, last);
    const self = sideRowEls().find(el => el.dataset.id === s.id);
    if (gone && self && !calm) await self.animate([{ opacity: 1 }, { opacity: 0 }], { duration: 160, fill: 'forwards' }).finished.catch(() => {});
    await flipSide(() => placePin(s, on));
  }
  // 各行从改之前的位置滑到改之后的位置，新露出来的行淡入（置顶、定时重取列表时顺序变了都用它）
  async function flipSide(change) {
    const calm = matchMedia('(prefers-reduced-motion: reduce)').matches;
    const before = new Map(sideRowEls().map(el => [el.dataset.id, el.getBoundingClientRect().top]));
    change();
    await Vue.nextTick();
    if (calm) return;
    for (const el of sideRowEls()) {
      const y0 = before.get(el.dataset.id);
      if (y0 == null) {
        el.animate([{ opacity: 0 }, { opacity: 1 }], { duration: FLIP_MS, easing: 'ease-out' });
        continue;
      }
      const dy = y0 - el.getBoundingClientRect().top;
      if (Math.abs(dy) >= 1) el.animate([{ transform: `translateY(${dy}px)` }, { transform: 'none' }], { duration: FLIP_MS, easing: FLIP_EASE });
    }
  }
  async function togglePin(s) {
    const on = !s.pinned, name = s.title || fileName(s.path);
    await movePin(s, on);
    try {
      await api('/api/side/pin', { method: 'POST', body: { id: s.id, pinned: on } });
      store.set(`${sideKey(recentKind.value)}:pin`, pinnedAll.value);
    } catch (e) {
      movePin(s, !on);
      fail(on ? `置顶「${name}」` : `取消置顶「${name}」`, e);
    }
  }
  // 「最近」列出自己的全部会话（按最近更新排，列表自己滚），但只画到 sideShown（滚到底再接，见 moreSide）
  const recent = computed(() => recentShown.value.slice(0, sideShown.value));

  // 分组（服务器 groups.py）：像文件夹，每个人自己的，和标签是两回事。服务器把放进组的会话从分页里拿出来、第一页一次全给（/api/side 的 groups），
  // 子会话跟着父会话（挂在它的 subs 里，自己不单独分组）；置顶的照旧在最上面、不进组。列表从上往下：置顶的、各组（按建的先后）、其余的「最近」。
  // 按状态、标签筛着时各组照样列出来，组里只列符合的。展开了哪些组记在这台设备上；正在看的会话在哪个组里，那个组照样展开
  const groupsOpen = persistReactive('groupsOpen', {});
  const groupsOn = computed(() => sideGroups.value && !!me.name);
  const sideFiltering = computed(() => !!(sideFilter.state || sideFilter.tag));
  // 子会话一层层挂在直接的父会话下面（服务器 side_page 的 sub_cards），孙会话在子会话自己的 subs 里
  const inRow = (s, id) => s.id === id || !!s.subs?.some(c => inRow(c, id));
  // false 是手动收起了正在看的会话所在的组：点标题要收得起来；换到别的会话就作废（下面的 watch），再回到这个组里照样展开
  const groupHasCurrent = g => g.rows.some(s => inRow(s, current.value?.id));
  const sideGroupOpen = g => groupsOpen[g.id] !== false && (!!groupsOpen[g.id] || groupHasCurrent(g));
  watch(() => current.value?.id, () => {
    for (const id of Object.keys(groupsOpen)) if (groupsOpen[id] === false) delete groupsOpen[id];
  });
  const sideSections = computed(() => {
    const list = recent.value, n = list.findIndex(s => !s.pinned);
    return [
      { key: 'pin', rows: n < 0 ? list : list.slice(0, n) },
      ...(groupsOn.value ? groupsAll.value.map(g => ({ key: `g:${g.id}`, group: g, rows: g.rows.filter(sideKeep) })) : []),
      { key: 'rest', rows: n < 0 ? [] : list.slice(n), coldAt: coldTail(n < 0 ? [] : list.slice(n)) },
    ];
  });
  const saveGroups = () => store.set(`${sideKey(recentKind.value)}:grp`, groupsAll.value);
  const calm = () => matchMedia('(prefers-reduced-motion: reduce)').matches;
  const fadeOut = els => Promise.all(calm() ? [] : els.map(el => el.animate([{ opacity: 1 }, { opacity: 0 }], { duration: 160, fill: 'forwards' }).finished.catch(() => {})));
  // 展开、收起一个组：展开时组里的行淡入、下面的行滑下去；收起时组里的行先淡出，下面的再滑上来
  async function toggleSideGroup(g) {
    if (sideGroupOpen(g)) {
      await fadeOut([...document.querySelectorAll(`.side .side-grp-body[data-gid="${g.id}"]`)]);
      await flipSide(() => (groupHasCurrent(g) ? groupsOpen[g.id] = false : delete groupsOpen[g.id]));
    } else await flipSide(() => (groupsOpen[g.id] = true));
  }
  // 一行挪到别的组（gid 为空是移出分组、回到「最近」）：当场挪过去，挪完看不见了（目标组收着、回到「最近」里还没取到的位置）的先原地淡出。
  // 置顶的照旧在最上面，只记下它在哪个组里（取消置顶后回到组里）
  function placeGroup(s, gid) {
    s.group = gid || undefined;
    if (s.pinned) return;
    for (const g of groupsAll.value) if (g.rows.includes(s)) g.rows = g.rows.filter(x => x !== s);
    recentAll.value = recentAll.value.filter(x => x !== s);
    const g = gid && groupsAll.value.find(x => x.id === gid);
    if (g) g.rows = [...g.rows, s].sort(byNewest);
    else {
      const last = recentAll.value[recentAll.value.length - 1];
      if (!sideMore.value || !last || !olderThan(s, last)) recentAll.value = [...recentAll.value, s].sort(byNewest);
    }
  }
  async function moveRow(s, gid) {
    const g = gid && groupsAll.value.find(x => x.id === gid), last = recentAll.value[recentAll.value.length - 1];
    const gone = !s.pinned && (g ? !sideGroupOpen(g) : sideMore.value && last && olderThan(s, last));
    const self = sideRowEls().filter(el => el.dataset.id === s.id);
    if (gone) await fadeOut(self);
    await flipSide(() => placeGroup(s, gid));
  }
  async function moveToGroup(s, gid) {
    const was = s.group || null, name = s.title || fileName(s.path);
    gid = gid || null;
    if (was === gid) return;
    await moveRow(s, gid);
    try {
      await api('/api/side/move', { method: 'POST', body: { paths: [s.path], group: gid } });
      saveGroups();
      if (s.pinned && gid) say(`已把「${name}」放进分组「${groupsAll.value.find(x => x.id === gid)?.name || ''}」，置顶期间仍排在最上面`);
    } catch (e) {
      moveRow(s, was);
      fail(gid ? `把「${name}」移到分组` : `把「${name}」移出分组`, e);
    }
  }
  // 新建、重命名、删除分组的小弹窗（index.html 的 grpEdit）。从会话菜单「移到分组 → 新建分组…」进来的带着那个会话（sess），建好就把它放进去
  const grpEdit = reactive({ open: false, mode: 'new', group: null, sess: null, name: '', error: '', busy: false });
  const openGroupEdit = (mode, group = null, sess = null) =>
    Object.assign(grpEdit, { open: true, mode, group, sess, name: mode === 'rename' ? group.name : '', error: '', busy: false });
  async function saveGroupEdit() {
    if (grpEdit.busy) return;
    grpEdit.busy = true;
    const { mode, group: g, sess } = grpEdit;
    try {
      if (mode === 'new') {
        const { group } = await api('/api/side/groups', { method: 'POST', body: { name: grpEdit.name } });
        grpEdit.open = false;
        // 新组淡入、下面的行滑下去；带着会话的再把它挪进去（新组还没展开过，先展开，免得挪进去就看不见了）
        if (sess) groupsOpen[group.id] = true;
        await flipSide(() => groupsAll.value.push({ id: group.id, name: group.name, rows: [] }));
        saveGroups();
        if (sess) await moveToGroup(sess, group.id);
      } else if (mode === 'rename') {
        const { group } = await api(`/api/side/groups/${g.id}`, { method: 'POST', body: { name: grpEdit.name } });
        g.name = group.name;
        grpEdit.open = false;
        saveGroups();
      } else {
        await api(`/api/side/groups/${g.id}`, { method: 'DELETE' });
        grpEdit.open = false;
        // 这个组的标题和里面的行先淡出，再把行放回「最近」（各回各的位置，还没取到的那一段就等翻到再出现），别的行滑过去
        await fadeOut([...document.querySelectorAll(`.side [data-gid="${g.id}"]`)]);
        await flipSide(() => {
          groupsAll.value = groupsAll.value.filter(x => x !== g);
          for (const s of g.rows) placeGroup(s, null);
          for (const s of pinnedAll.value) if (s.group === g.id) s.group = undefined;
        });
        delete groupsOpen[g.id];
        saveGroups();
        say(`已删除分组「${g.name}」，组里的会话回到了「最近」`);
      }
    } catch (e) { grpEdit.error = e.message; }
    grpEdit.busy = false;
  }
  // 「最近」最上面再列出还不在列表里的自己的标签页：新会话标签页（正在创建的写「正在创建…」），
  // 和刚建成（bornAt，tabs.js 的 promote）、列表还没重新取到的会话；重新取到以后它就在下面的列表里了，这里自然不再列。
  // 列表是一页页取的，没取到的老会话不算。开着垂直标签页时它们都在上面的标签页里，这里不再重复列
  const recentTabs = computed(() => {
    if (sideTabList.value) return [];
    const ids = new Set(recentAll.value.concat(pinnedAll.value, groupsAll.value.flatMap(g => g.rows)).map(s => s.id));
    return tabs.value.filter(t => t.fresh || (t.bornAt && isMine(t.owner) && !ids.has(t.id))).reverse();
  });
  // 侧边栏每行最左边的状态点：run 正在干活（绿点一闪一闪，同标签栏的 .dot.run），
  // limit 停在额度上（橙），error 上一轮出错、会话文件不在了（红，标签栏的 .dot.gone 也是红），
  // unread 干完了、还有没看过的内容（不闪的绿点，服务器按 turn_done 和 seen_at 算）；闲着不画、照样占着位置，名字对齐。
  // 这台设备上开着的会话看标签页自己的状态（推送一到就变），没看过的内容看服务器的，或者标签页自己数的未读（底部标签页开着时）；
  // 正在看的那个永远不算未读。没开着的全看服务器给的（sideStates，判断同服务器 side_state）
  const sidOf = path => path.split('/').pop().replace(/\.jsonl$/, '');
  function sideDot(s) {
    const t = tabs.value.find(x => x.id === s.id);
    if (t?.fresh) return t.running ? 'run' : 'idle';
    if (t) {
      const st = t.running ? 'run' : t.missing ? 'error' : t.autoGo?.stop ? 'limit' : t.chatError ? 'error' : '';
      if (st) return st;
      return t.id !== current.value?.id && (t.unread || sideStates.value[sidOf(t.path)] === 'unread') ? 'unread' : 'idle';
    }
    return sideStates.value[sidOf(s.path)] || 'idle';
  }
  const sideStates = ref({});
  const sideStatesErr = ref('');   // 没取到：写在列表顶上，不能把取不到画成闲着
  let polling = false;
  // 会话冷热（服务器 heat.py）：现在接着聊一句要花多少。冷的（缓存过了时效、换了账号、额度用完要换账号，接着聊要整段重写）名字字色稍微变灰，
  // 热的照常；不加点、不加标签。卡片带 heat（/api/side），最近动过的再由状态点那一问（/api/side/status 的 heat）几秒一更新，
  // 号用完了侧边栏跟着变；热的到了 until 自己变冷（sideNow 每 30 秒走一格）。旧后端不给 heat，就都照常显示
  const sideHeat = ref({});
  const heatOf = s => {
    const h = sideHeat.value[sidOf(s.path)] || s.heat || null;
    const t = tabs.value.find(t => t.path === s.path);
    // 开着的会话已换选择时，旧侧栏快照不能盖回去；旧后端无 selection 的保持原协议。
    if (h?.selection && t && (h.selection[0] !== t.account || (t.runModel && h.selection[1] !== t.runModel))) return null;
    return h;
  };
  const heatWarm = h => h.warm && (!h.until || Date.now() / 1000 <= h.until);
  function sideCold(s) {
    sideNow.value;
    const h = heatOf(s);
    return !!h && !heatWarm(h);
  }
  // 「最近」末尾冷了的那一段：从末尾往上数连着冷了的几行，上面画一条分界线「冷了的会话」（index.html 的 side-cold-head），
  // 默认展开，点它折起来，记在这台设备上。只认末尾连着的一段、不挪顺序：中间夹着的冷会话（换了号、额度用完变冷的）照旧原地变灰。
  // 返回分界线画在第几行前面，没有冷的给 -1。折着时正在看的那个照样露着，底下「加载更早的会话」那一行也不画（不然它一直在眼前、一页页取到底）
  function coldTail(rows) {
    let k = rows.length;
    while (k > 0 && sideCold(rows[k - 1])) k--;
    return k < rows.length ? k : -1;
  }
  const coldFold = persistReactive('coldFold', {});
  const sideColdShut = () => !!coldFold.side;
  async function toggleSideCold() {
    if (!coldFold.side) {
      await fadeOut([...document.querySelectorAll('.side [data-cold]')]);
      await flipSide(() => (coldFold.side = true));
    } else await flipSide(() => delete coldFold.side);
  }
  // 「⋯」菜单（右键、长按）最上面那一行小字：接着聊要花多少，热的另起一行写大约还热多久（.menu-note 按换行显示）
  function heatNote(s) {
    sideNow.value;
    const h = heatOf(s);
    if (!h) return '';
    if (heatWarm(h)) {
      if (h.yuan == null) return '';
      const left = h.until ? Math.max(1, Math.round((h.until - Date.now() / 1000) / 60)) : null;
      return `接着聊约 ${yuan(h.yuan * 100)}` + (left ? `\n缓存大约还热 ${left} 分钟` : '');
    }
    const cost = h.warm ? h.cold : h.yuan;   // 热着拿到的、已经过了 until：按冷了的算
    const why = h.warm || h.kind === 'idle' ? '缓存已过期' : h.kind === 'moved' ? '换了账号' : h.kind === 'model' ? '换了模型'
      : h.kind === 'compact' ? '刚压缩过，摘要要重新写入' : '账号额度用完，要换账号';
    return cost == null ? `${why}，接着聊要重新写入整段上下文` : `${why}，接着聊约 ${yuan(cost * 100)}`;
  }
  const openRecent = s => openTab(s.path).catch(e => fail('打开会话', e));
  // 子会话（服务器 subsessions.py，/api/side 的卡片带 subs）：折叠挂在父会话下面，默认收起，展开了哪些记在这台设备上。
  // 正在看的是某个子会话时，它那一组照样展开（不然看不到自己在哪）。
  // 每行第二行开头（和状态点同一列）一颗点，后面「一分为二」的图标和分身、子会话一共几个，点这个数展开收起（
  // 以前是父会话下面单独一行「N 分身 · M 子会话 · K 在跑」）：点只有主题色一种，有在跑的是一圈来回呼吸的圆环，
  // 都停了、有没看过的新内容是实心点，别的不画；数是 0 灰色，有的主题色。左上角的分身药丸右边同一颗点（famKidsDot）
  const subsOpen = persistReactive('subsOpen', {});
  const toggleSubs = s => { if (subsOpen[s.id]) delete subsOpen[s.id]; else subsOpen[s.id] = true; };
  const kidsDot = dots => dots.includes('run') ? 'run' : dots.includes('unread') ? 'unread' : '';
  // 点看的是一层层往下全部的（孙会话在跑，父会话这里也呼吸）
  const subsDots = s => (s.subs || []).flatMap(c => [sideDot(c), ...subsDots(c)]);
  const subsDot = s => kidsDot(subsDots(s));
  // 展开的卡片：父会话那行变成一颗白药丸，子会话列在垫在它后面的灰卡片里（同输入框上的指令卡片），正在看的是其中一个（或更下面的）时照样展开
  const subsShow = s => !!s.subs?.length && (!!subsOpen[s.id] || s.subs.some(c => inRow(c, current.value?.id)));
  // 卡片里冷了的默认折在一行「N 个冷了的」后面（同左上角卡片的 famShown）：热的在前、冷的在后，
  // 点那一行展开收起，展开了哪几组记在这台设备上；折着时正在看的那个（或它下面有正在看的）照样露着
  const subsColdOpen = persistReactive('subsColdOpen', {});
  const subsShown = s => {
    const list = s.subs || [], hot = list.filter(c => !sideCold(c)), cold = list.filter(c => sideCold(c));
    if (!cold.length) return hot;
    const open = !!subsColdOpen[s.id];
    return [...hot, { id: '__cold', toggle: true, n: cold.length, open }, ...(open ? cold : cold.filter(c => inRow(c, current.value?.id)))];
  };
  const toggleSubsCold = s => { if (subsColdOpen[s.id]) delete subsColdOpen[s.id]; else subsColdOpen[s.id] = true; };
  // 卡片长出、缩回（同 chat.js 指令卡片的 cardGrow / cardShrink）：藏起来的那一帧只剩藏在父会话那行后面的那截（style.css 的 --tuck），
  // 内容变了（冷了的展开收起、多了少了一个）从上次的高度接着过去；字没变就不动。
  // 药丸和卡片的影子画在卡片的 ::before 上（伸到药丸顶上），藏起来时连同影子一起淡掉，不然收完那一下影子突然没了。
  // 动画期间要截掉还没长出来的行：用 clip-path 只截底下，上面和两边留出影子的位置（overflow: hidden 会把伸上去的影子一起截掉）
  const subsHidden = el => {
    const tuck = parseFloat(getComputedStyle(el).getPropertyValue('--tuck')) || 24;
    return { boxSizing: 'border-box', height: `${tuck}px`, paddingTop: `${tuck}px`, paddingBottom: '0px', opacity: 0 };
  };
  const subsNow = el => {
    const cs = getComputedStyle(el);
    return { boxSizing: 'border-box', height: `${el.offsetHeight}px`, paddingTop: cs.paddingTop, paddingBottom: cs.paddingBottom, opacity: 1 };
  };
  const SUBS_CLIP = 'inset(-60px -40px 0 -40px round 0 0 24px 24px)';
  const noMotion = () => matchMedia('(prefers-reduced-motion: reduce)').matches;
  function subsGrow(vnode) {
    const el = vnode.el;
    if (!el?.isConnected || el.textContent === el._sig) return;
    subsFit(el);
  }
  // 卡片里多了、少了行（冷了的展开收起、多了少了一个子会话）只重画卡片里那个 transition-group，卡片自己的 @vue:updated 不来，
  // 要等根组件下一次重画（每秒一次）才来：那时高度早就跳过去了，再从记着的旧高度动画一遍，看着是闪出来又收一次。
  // 所以行进场、离场时（index.html 的 transition-group 的 @enter / @leave）就排一次，同一轮里几行只排一次，
  // 在这一轮改完 DOM、画出来之前量（微任务）；离场的行这时还在，按字比较看不出变化，所以不看字直接量
  function subsRowsChanged(row) {
    const card = row.parentElement;
    if (!card || card._q) return;
    card._q = true;
    queueMicrotask(() => { card._q = false; if (card.isConnected) subsFit(card); });
  }
  function subsFit(el) {
    el._sig = el.textContent;
    const from = el._grow?.playState === 'running' ? subsNow(el) : el._grown ?? subsHidden(el);
    el._grow?.cancel();
    // 正在淡出的行（冷了的收起、少了一个）这时还占着位置：量目标高度时先不算它们，卡片直接往收完的高度缩，
    // 淡出的那几行在底下被截掉。算进去的话这一下量到的是原来的高度、不动，淡完行一删卡片突然变矮，
    // 下一次重画再从记着的旧高度缩一遍，看着是闪出来又收一次
    const leaving = [...el.querySelectorAll(':scope > .side-subs-row-leave-active')];
    for (const x of leaving) x.style.display = 'none';
    const to = el._grown = subsNow(el);
    for (const x of leaving) x.style.display = '';
    if (from.height === to.height || noMotion()) return;
    el.style.clipPath = SUBS_CLIP;
    el._grow = el.animate([from, to], { duration: 260, easing: 'cubic-bezier(0.2, 0.9, 0.3, 1)' });
    el._grow.onfinish = () => { el.style.clipPath = ''; };
  }
  // 缩回的途中父会话那行照旧是白药丸、压在卡片上面（subsLeaving 留着 .fam-open，缩完才去掉）：
  // 一点收起就去掉的话，药丸的白底一下没了、卡片反过来压住它的第二行（收起时两行会分别闪一下）
  const subsLeaving = reactive({});
  const subsOpenRow = s => subsShow(s) || !!subsLeaving[s.id];
  function subsShrink(el, done) {
    const from = subsNow(el), id = el.dataset.for;
    el._grow?.cancel();
    if (noMotion()) return done();
    if (id) subsLeaving[id] = true;
    el.style.clipPath = SUBS_CLIP;
    el.style.pointerEvents = 'none';
    el.animate([from, subsHidden(el)], { duration: 260, easing: 'cubic-bezier(0.2, 0.9, 0.3, 1)', fill: 'forwards' }).onfinish = () => {
      delete subsLeaving[id];
      done();
    };
  }
  // 左上角的分身药丸（index.html 的 .fam，侧边栏按钮右边）：正看着的会话直接开出的分身和子会话（服务器 /api/tabs/{tid}/family），
  // 点开一张小卡片列出来，点哪个跳到哪个；它自己是别的会话开出来的，再放一颗返回主会话的圆按钮。旧后端不给（配置里没有 family）就都不画。
  // 侧边栏一页页取、还会筛，不一定取到了这几个会话，所以单独问。换会话、切回页面、点开卡片时马上问，页面在前台时每 10 秒问一次
  // （新开的分身、状态点跟上）；问过的按会话记着，换回来先画记着的。没问到不清空、不当成没有：卡片开着就把原因写在卡片顶上
  const familyApi = ref(false);
  const notifyKey = ref('');   // 完工提醒（notify.js）：网页推送订阅用的服务器公钥（/api/config 的 notify）；旧后端不给、只读实例给 null，不出开关
  const ctxEditApi = ref(false);   // 后端认得上下文管理（/api/config 的 ctxEdit）：旧后端不给，上下文卡片里不出「管理…」
  // open：开着哪颗药丸的卡片（kids、grand）；sid：这个会话自己的编号（新后端才给），认推送里的 famDirty 用
  const family = reactive({ id: '', sid: '', parent: null, kids: [], grandkids: [], err: '', open: '' });
  const famSeen = new Map();
  let famGen = 0, famAt = 0;   // famAt：上次问到的时刻
  function showFamily(t) {
    const got = famSeen.get(t?.id);
    Object.assign(family, { id: t?.id || '', sid: got?.sid || '', parent: got?.parent || null, kids: got?.kids || [],
                            grandkids: got?.grandkids || [], err: '', open: '' });
  }
  async function loadFamily() {
    const t = current.value;
    if (!familyApi.value || !t || t.fresh || document.hidden) return;
    const gen = ++famGen;
    try {
      const r = await withTab(t, () => api(`/api/tabs/${t.id}/family`));
      if (gen !== famGen || current.value !== t) return;
      const got = { sid: r.sid || '', parent: r.parent, kids: r.kids, grandkids: r.grandkids || [] };   // 旧后端不给孙会话、不给 sid
      famSeen.set(t.id, got);
      famAt = Date.now();
      Object.assign(family, { id: t.id, ...got, err: '' });
    } catch (e) {
      if (gen !== famGen || current.value !== t) return;
      family.err = `分身和子会话加载失败：${e.message}`;
      console.warn(family.err);
    }
  }
  watch(() => [familyApi.value, current.value?.id], () => { showFamily(current.value); loadFamily(); });
  watch(() => family.open, v => v && loadFamily());
  // 推送下发着的时候（sideFeed），子会话开出来、状态点变了服务器会说（famDirty，见 onSide），不用每 10 秒问；
  // 只有子会话、孙会话在跑时照旧每 10 秒问（卡片上的上下文、花费、时间要跟上，服务器不为这些提醒），别的时候每 2 分钟兜底一次
  const famRunning = () => [...family.kids, ...family.grandkids].some(c => famDot(c) === 'run');
  setInterval(() => (!sideFeed.value || famRunning() || Date.now() - famAt > 120000) && loadFamily(), 10000);
  document.addEventListener('visibilitychange', loadFamily);
  // 卡片外面点一下、按 Esc 收起
  document.addEventListener('pointerdown', e => { if (family.open && !e.target.closest?.('.fam-kids')) family.open = ''; });
  document.addEventListener('keydown', e => { if (e.key === 'Escape') family.open = ''; });
  // 状态点：这台设备上开着的看标签页自己的（同侧边栏），没开着的看服务器这一问顺带给的
  const famDot = c => tabs.value.some(t => t.id === c.id) ? sideDot(c) : c.state || 'idle';
  // 药丸上只有图标和数字，这句给读屏：都是分身「N 分身」，都是子会话「N 子会话」，两种都有「N 分身与子会话」
  const famLabel = list => {
    const n = list.length, forks = list.filter(c => c.fork).length;
    return `${n} ${!forks ? '子会话' : forks === n ? '分身' : '分身与子会话'}`;
  };
  // 两颗药丸：直接开出的，和它们再开出的（孙会话）
  const famGroups = computed(() => [
    { key: 'kids', list: family.kids, dot: kidsDot(family.kids.map(famDot)), label: famLabel(family.kids) },
    { key: 'grand', list: family.grandkids, dot: kidsDot(family.grandkids.map(famDot)), label: `下一层 ${famLabel(family.grandkids)}` },
  ]);
  // 左上角卡片里冷了的分身、子会话默认折在一行「N 个冷了的」后面，点它才列出来；卡片每次打开都先折着
  const famShown = g => {
    const hot = g.list.filter(c => !sideCold(c)), cold = g.list.filter(c => sideCold(c));
    if (!cold.length) return hot;
    return [...hot, { id: '__cold', toggle: true, n: cold.length }, ...(family.coldOpen ? cold : [])];
  };
  watch(() => family.open, () => { family.coldOpen = false; });
  // 卡片里名字后面「它自己下面还有几个」：后端给了 subCount 就用它；没给（没重启的旧后端）就到侧边栏取到的置顶、分组、最近里按 id 找同一个会话，
  // 数它的 subs（侧边栏那行的数就是这个）。侧边栏一页页取、只列自己名下的、还会筛，找不到就不画，不当成没有
  function famSubN(c) {
    if (c.subCount != null) return c.subCount;
    const find = list => {
      for (const s of list || []) { const hit = s.id === c.id ? s : find(s.subs); if (hit) return hit; }
      return null;
    };
    const hit = find(pinnedAll.value) || groupsAll.value.reduce((h, g) => h || find(g.rows), null) || find(recentAll.value);
    return hit?.subs?.length || 0;
  }
  function openFamily(c) {
    family.open = '';
    openRecent(c);
  }
  // 药丸离场时钉在原地（index.html 的 .fam，按它定位）：脱离排版，新来的那颗照常排进来，它在原来的位置淡出，不被挤到右边。
  // 一次换会话可能好几颗一起离场（有孙会话时子会话、孙会话两颗）：前一颗钉成 absolute 以后后面那颗往左补位，再量它就量到前一颗的位置，
  // 两颗叠在一起淡出。所以同一轮更新里第一颗离场时把这一排都量好记下，这一轮离场的都按这份钉；
  // 量之前先把刚插进来、正要淡入的那几颗藏掉，量到的是换之前的位置。这一轮更新是同步跑完的，下一个微任务就把这份作废
  let famSnap = null;
  function famPin(el) {
    const box = el.parentElement;
    if (famSnap?.box !== box) {
      const fresh = [...box.children].filter(c => c.classList.contains('fam-pill-enter-from'));
      for (const c of fresh) c.style.display = 'none';
      famSnap = { box, at: new Map() };
      for (const c of box.children) if (c.style.position !== 'absolute') famSnap.at.set(c, [c.offsetLeft, c.offsetTop, c.offsetWidth]);
      for (const c of fresh) c.style.display = '';
      queueMicrotask(() => (famSnap = null));
    }
    const [left, top, width] = famSnap.at.get(el) || [el.offsetLeft, el.offsetTop, el.offsetWidth];
    Object.assign(el.style, { position: 'absolute', left: left + 'px', top: top + 'px', width: width + 'px' });
  }

  // 全局设置：存在服务器上、所有设备共用（设置面板里「全局设置」那组），别的设备改了会推过来。
  // default 是按设置此刻会用哪个号、为什么（auto 时随额度变，所以开新会话前都重新取一次）。
  // 多用户实例里登录的人还能设自己的默认账号（mine）；全局那份只有查看器账号能改（canGlobal），给游客和没设自己的人用
  // default.account：新会话此刻会用的号（auto 时是服务器挑好的，挑不出来是空）；private：独立环境的新会话会用的号。
  // default.why 是服务器为什么这么挑，只给开发者看，界面上不写
  // fresh：上次在新会话标签页上发话时选的运行环境、工作区、标签（登录了才有，见 openFresh）
  // showTests：「显示测试会话」存在服务器上的那份，登录了才是 true / false，否则是 null（用浏览器里记的）
  // features：新会话页上人设卡（persona）、共用环境（shared）开没开，服务器给了才有，否则是 null（全都显示）；
  // 旧后端还会多给一个 tags，不再理它（新会话页上的标签现在对所有人一直有）
  // voice / voiceServices：讯飞语音输入的配置和能选的识别服务（voice.js、服务器 voice.py）
  const globalSettings = reactive({ settings: {}, mine: null, canGlobal: false, default: { account: '', why: '' }, private: '',
                                    fresh: null, showTests: null, features: null, awsRewriteAsk: null, vibrate: null,
                                    voice: null, voiceServices: [], fallback: '', loaded: false, busy: false, error: '' });
  function applySettings(r) {
    Object.assign(globalSettings, { settings: r.settings || {}, mine: r.mine || null,
                                    canGlobal: !!r.canGlobal, default: r.default || {},
                                    private: r.private || '', fresh: r.fresh || null,
                                    showTests: typeof r.showTests === 'boolean' ? r.showTests : null,
                                    features: r.features || null,
                                    // awsRewriteAsk：aws 会话整段重写前先确认（users.aws_rewrite_ask），游客和旧后端是 null（不出这个开关）
                                    awsRewriteAsk: typeof r.awsRewriteAsk === 'boolean' ? r.awsRewriteAsk : null,
                                    vibrate: typeof r.vibrate === 'boolean' ? r.vibrate : null,
                                    // voice：讯飞语音输入的配置（voice.js），{} 是没配、null 是游客或旧后端（不出这项设置和语音按钮）
                                    voice: r.voice && typeof r.voice === 'object' ? r.voice : null, voiceServices: r.voiceServices || [],
                                    // loaded：取到过设置。默认号是空的时要分清「还没取到」和「一个都挑不出来」，后一种新会话页上写「选择账号」
                                    fallback: r.fallback || '', loaded: true });
  }
  async function loadSettings() {
    if (readonly.value) return;
    try {
      applySettings(await api('/api/settings'));
      globalSettings.error = '';
    } catch (e) {
      globalSettings.error = e.message;
      fail('加载全局设置', e);
    }
  }

  // 新会话页只放用户开了的几项：人设卡、共用环境各一个开关，跟着账号存（users.features），
  // 没切过的按用没用过定（二次元另外累计花掉超过 5 毛也开）。persona 那个键在设置里叫「二次元风格UI」，
  // 同时管新会话页的颜文字；它只管外观，关着时人设卡照样用（最近选的那张，人设卡页上改）。共用环境关着时新会话页上不出现，也不偷偷生效：
  // 只在自己的独立环境里开会话。游客、旧后端（不给这个键）照旧全有。标签那一项不再有开关，对所有人一直有
  const feature = k => globalSettings.features?.[k] !== false;
  const featureBusy = ref('');
  async function setFeature(key, on) {
    if (featureBusy.value) return;
    featureBusy.value = key;
    try {
      globalSettings.features = (await api('/api/settings/feature', { method: 'POST', body: { key, on } })).features;
    } catch (e) {
      fail('保存设置', e);
      globalSettings.features = { ...globalSettings.features };   // 开关弹回存着的样子（勾选框自己已经变了）
    }
    featureBusy.value = '';
  }
  // aws 会话整段重写前先确认（users.aws_rewrite_ask，账号级，默认开），一选就存；关了就不弹框，服务器替自己点确定接着发
  const rewriteBusy = ref(false);
  async function setAwsRewrite(el) {
    const on = el.checked;
    if (rewriteBusy.value) return void (el.checked = !on);
    rewriteBusy.value = true;
    try {
      globalSettings.awsRewriteAsk = (await api('/api/settings/aws-rewrite', { method: 'POST', body: { on } })).awsRewriteAsk;
    } catch (e) {
      fail(on ? '开启整段重写前先确认' : '关闭整段重写前先确认', e);
      el.checked = !on;   // 没存上：勾选框弹回存着的样子
    }
    rewriteBusy.value = false;
  }
  // 振动反馈（users.vibrate，账号级，默认开）：util.js 的 buzz 看它；游客、旧后端（null）照样振，不出开关。
  // 开关只在有振动接口的浏览器上出（canBuzz），iPhone 上的浏览器没有，出了也白开
  watch(() => globalSettings.vibrate, v => setBuzz(v !== false), { immediate: true });
  const buzzBusy = ref(false);
  async function setVibrate(el) {
    const on = el.checked;
    if (buzzBusy.value) return void (el.checked = !on);
    buzzBusy.value = true;
    try {
      globalSettings.vibrate = (await api('/api/settings/vibrate', { method: 'POST', body: { on } })).vibrate;
    } catch (e) {
      fail(on ? '开启振动反馈' : '关闭振动反馈', e);
      el.checked = !on;
    }
    buzzBusy.value = false;
  }
  // 标签页栏对所有人一直开着（设置里不再有「底部标签页」开关）：换会话不收掉旧的
  // 固定使用垂直标签栏（设备级，默认关，以前叫「垂直标签页」）：标签页不再排在页面底下，
  // 改成竖着列在侧边栏「最近」上面（index.html 的 .side-tabs）
  const vertTabs = persistRef('vertTabs', false);
  const sideBalance = persistRef('sideBalance', false);
  const sideTabs = computed(() => !!vertTabs.value);
  // 没固定时，宽窗口（比 760px 宽，和 app.js 的 narrow 同一条线）侧边栏里也常驻这一列，底部标签页栏照旧在：
  // 侧边栏打开时栏向下移出窗口（index.html 的 .tabbar.tuck），收起时移回来，两处不同时露着。窄窗口（手机和窄的电脑窗口，不适用）照旧只有底下那一栏
  const narrowNow = ref(narrow.matches);
  narrow.addEventListener('change', e => (narrowNow.value = e.matches));
  const sideTabList = computed(() => !!vertTabs.value || !narrowNow.value);
  const tabbarTuck = computed(() => !sideTabs.value && sideTabList.value && sideOpen.value);
  // 桌面应用全屏打开（设备级）：记在这台设备浏览器的 cookie 里（名字服务器给，两个实例分开），
  // 浏览器取桌面应用清单（/manifest.json）时带上它，服务器按它给。装好的应用什么时候重新取清单由浏览器定，所以写好以后说明怎么让它换过来
  const pwaCookie = ref('');   // 后端认得设备级的这个开关时给 cookie 名；旧后端不给，不出这个开关
  const pwaFull = ref(false);
  const readPwa = () => (pwaFull.value = !!pwaCookie.value && document.cookie.split('; ').includes(`${pwaCookie.value}=1`));
  function setPwaFull(el) {
    const on = el.checked;
    document.cookie = `${pwaCookie.value}=${on ? 1 : ''}; path=/; max-age=${on ? 10 * 365 * 86400 : 0}; samesite=lax`;
    readPwa();
    if (pwaFull.value !== on) {
      el.checked = pwaFull.value;
      return fail(on ? '开启桌面应用全屏' : '关闭桌面应用全屏', '浏览器未能保存此设置（可能已禁用 Cookie）');
    }
    say(`已${on ? '开启' : '关闭'}，重新打开桌面应用后生效；如未生效，请卸载后重新安装`, { ms: 6000 });
  }
  // 新会话页交给服务器的人设卡：二次元只管外观，关着时下拉不显示，照样用自己最近选的那张（人设卡页上的默认）
  const freshPersona = tab => personaOf(tab);
  // 变成只能用独立环境了（页面刚打开时环境、设置晚取到，刚建好环境，或者刚关了共用环境）：还没发话、没动过的新会话标签页换过去。
  // 要等 feature 声明了才能挂（这个监听一挂上就会算一遍 onlyPrivate）
  watch(onlyPrivate, ok => {
    if (ok) for (const t of tabs.value) if (t.fresh && !t.busy && t.environment !== 'private') changeEnvironment(t, 'private');
  });
  // 侧边栏：最近的会话、新会话、搜索，齿轮进账号页和设置页（sideView）。两种用法按窗口宽窄分：
  // 宽屏（sideWide）常驻在左边、把页面挤到右边，挑会话、开新会话、搜索都不收，只有点两条横线才收，
  // 开没开着记在这台设备上（sideDocked），下次打开页面照旧；窄屏（手机、拉窄的窗口）是盖在页面上的抽屉，用完就收、按 Esc 也收。
  // 每次打开都从会话那一页看起。
  // 两道门槛都由刻度盘放不放得下推出来（窗口往窄里拉，刻度盘左边到正文的距离第一次小于它右边到窗口边的距离，
  // 就收起侧边栏；第二次就藏刻度盘）。正文区要 ≥ 正文最宽 + 2 ×（刻度盘宽 + 2 × 离右边），刻度盘才放得下（mmRoom，现在 1112px，
  // 推导见 style.css 的 .mm 前面）。常驻时正文那栏先收窄、最窄到 --col-shrink 倍（两边留白照样给刻度盘留够），
  // 常驻门槛 = 侧边栏宽 + 正文最宽 × --col-shrink + 两边留白（现在 1218px；正文先收窄到至多 80%，免得常驻门槛太高）。
  // 常驻时留白至少 96，刻度盘一定放得下，所以藏不藏刻度盘只看窗口宽
  const cssPx = name => parseFloat(getComputedStyle(document.documentElement).getPropertyValue(name));
  const mmRoom = cssPx('--col-max') + 2 * (cssPx('--mm-w') + 2 * cssPx('--mm-r'));
  const dockRoom = cssPx('--side-w') + cssPx('--col-max') * cssPx('--col-shrink') + 2 * (cssPx('--mm-w') + 2 * cssPx('--mm-r'));
  if (!Number.isFinite(mmRoom) || !Number.isFinite(dockRoom)) console.error('读不到 style.css 里 --col-max、--col-shrink、--mm-w、--mm-r、--side-w，侧边栏常驻和刻度盘的门槛算不出来');
  const mmMq = matchMedia(`(min-width: ${mmRoom}px)`);
  const markMm = () => document.documentElement.classList.toggle('mm-room', mmMq.matches);
  markMm();
  mmMq.addEventListener('change', markMm);
  const wideMq = matchMedia(`(min-width: ${dockRoom}px)`);
  const sideWide = ref(wideMq.matches);
  const dockOpen = persistRef('sideDocked', true);
  const sideOpen = ref(sideWide.value && !!dockOpen.value);
  const sideView = ref('main');   // main 会话那一页，me 账号页，set 设置页
  wideMq.addEventListener('change', e => {
    sideWide.value = e.matches;
    sideOpen.value = e.matches && !!dockOpen.value;   // 拉宽了按上次常驻的样子，拉窄了先收起来，不盖住页面
  });
  watch(sideOpen, v => {
    if (sideWide.value) dockOpen.value = v;
    if (v) {
      sideShown.value = SIDE_PAGE;   // 打开时从最上面看起，只画第一页，取到过的留着，滚下去马上接上
      loadRecent();
    }
  });
  // 侧边栏开着时开关了测试会话、换了筛选：要的那份变了，马上重新取
  watch(() => [showTests.value, sideFilter.state, sideFilter.tag], () => sideOpen.value && loadRecent());
  // 标签图标点开的单子：服务器列侧边栏列得出来的会话上的全部标签和个数（/api/side/tags）；旧后端没有，就数手里取到的那些
  async function loadSideTags() {
    if (!sideFilterOk.value) {
      const n = {};
      for (const s of recentAll.value) for (const t of s.tags || []) n[t] = (n[t] || 0) + 1;
      return Object.entries(n).sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0], 'zh')).map(([name, count]) => ({ name, count }));
    }
    return (await api(`/api/side/tags?tests=${showTests.value ? 1 : 0}`)).tags;
  }
  // 状态点：侧边栏开着、页面在前台时每 3 秒问一次服务器；打开侧边栏、切回页面时马上问。
  // 推送下发着的时候（sideFeed）不问：服务器连上时给过一份，之后变了就推过来（onSide）
  async function pollStates() {
    if (polling || sideFeed.value || !sideStatus.value || !sideOpen.value || document.hidden) return;
    polling = true;
    try {
      const { states, heat } = await api('/api/side/status');
      if (JSON.stringify(states) !== JSON.stringify(sideStates.value)) sideStates.value = states;
      if (heat && JSON.stringify(heat) !== JSON.stringify(sideHeat.value)) sideHeat.value = heat;   // 会话冷热（见 sideCold）
      sideStatesErr.value = '';
    } catch (e) {
      sideStatesErr.value = `会话状态加载失败：${e.message}`;
    }
    polling = false;
  }
  setInterval(pollStates, 3000);
  // 侧边栏随推送下发的消息（tabs.js 转来，server.side_feed_tick）：
  // side 是状态点和冷热，同 /api/side/status 的回答；famDirty 是哪些会话的分身、子会话变了，正看着其中一个就重取药丸；
  // sideDirty 是列表变了（别的会话说了话、改了名、置顶、分组），侧边栏开着、页面在前台才重取第一页，同一份 5 秒内不重取（loadRecent）
  function onSide(msg) {
    if (msg.sideError) sideStatesErr.value = msg.sideError;
    if (msg.side) {
      const { states, heat } = msg.side;
      if (JSON.stringify(states) !== JSON.stringify(sideStates.value)) sideStates.value = states;
      if (heat && JSON.stringify(heat) !== JSON.stringify(sideHeat.value)) sideHeat.value = heat;
      sideStatesErr.value = '';
    }
    if (msg.famDirty && family.sid && msg.famDirty.includes(family.sid)) loadFamily();
    if (msg.sideDirty) sideDirtySoon();
  }
  // 连着来几条 sideDirty 只取一次：离上次取不到 5 秒就等到满 5 秒再取（loadRecent 自己 5 秒内会直接跳过，不能让它吞掉）
  let dirtyTimer = 0;
  function sideDirtySoon() {
    if (dirtyTimer) return;
    dirtyTimer = setTimeout(() => {
      dirtyTimer = 0;
      if (sideOpen.value && !document.hidden) loadRecent({ flip: true });
    }, Math.max(0, 5000 - (Date.now() - recentAt)));
  }
  // 离上次取侧边栏第一页过了多少毫秒（app.js 推送下发着的时候拿它做 5 分钟兜底）
  const recentAge = () => Date.now() - recentAt;
  // 配置、侧边栏开着这两样哪个最后到位都马上问一次（宽屏上侧边栏一打开页面就开着，sideOpen 自己不会变）
  watch(() => sideStatus.value && sideOpen.value, v => v && pollStates());
  // 看过了（侧边栏的未读点，服务器 side_seen）：正看着哪个会话、页面在前台时报一次——换到它、切回页面、它这一轮干完的时候。
  // 在哪台设备上看过都算。手机在后台放久了，服务器会把会话放掉，切回来时这一报会先撞上 404，所以套 withTab 重开再报。
  // 这是后台自己报的，用户什么都没做，报不上只写控制台不上界面：最多那颗点多亮一会儿，下次换到它、它干完时还会再报
  async function markSeen() {
    const t = current.value;
    if (!sideStatus.value || !t || t.fresh || document.hidden) return;
    try {
      await withTab(t, () => api('/api/side/seen', { method: 'POST', body: { id: t.id } }));   // 编号要现取，重开后可能变了
    } catch (e) {
      console.warn(`未能将「${t.title || fileName(t.path)}」标记为已读：${e.message}`);
    }
  }
  watch(() => [sideStatus.value, current.value?.id], markSeen);
  watch(() => current.value?.running, (now, was) => was && !now && markSeen());
  document.addEventListener('visibilitychange', () => {
    if (document.hidden) return;
    markSeen();
    pollStates();
  });
  // 两条横线：宽屏上开着再点就收（常驻只能这样手动收），其余时候打开
  function openSide() {
    if (sideWide.value && sideOpen.value) return void (sideOpen.value = false);
    sideView.value = 'main';
    sideOpen.value = true;
    loadRecent();
  }
  // 新会话页右上角的头像：直接打开侧边栏的账号页（照 Gemini）
  function openMe() {
    sideView.value = 'me';
    sideOpen.value = true;
  }
  // 在侧边栏里挑了会话、开了新会话、去搜索：窄屏上用完就收，宽屏上常驻不收
  function sideDone() {
    if (!sideWide.value) sideOpen.value = false;
  }
  // 会话那一页的列表滚动区：滚下去了，顶上新会话药丸下沿露出一条淡出；下面还有，账号那一行上沿露出一条淡出（照 Gemini）
  const sideScrolled = ref(false), sideMoreBelow = ref(false);
  function onSideScroll(e) {
    const el = e?.target || document.querySelector('.side-scroll');
    if (!el) return;
    sideScrolled.value = el.scrollTop > 0;
    sideMoreBelow.value = el.scrollTop + el.clientHeight < el.scrollHeight - 1;
  }
  // 列表变长变短（取到了、接了一页）也要重新看一眼下面还有没有
  watch(() => recent.value.length + recentTabs.value.length, () => Vue.nextTick(onSideScroll));
  // 侧边栏的时间只写最大的一个单位（util.js 的 shortSpan）。Date.now() 不是响应式的，光靠它要等别的东西变了才顺带重算，
  // 侧边栏开着不动时「<1m」会一直挂着：读一下每 30 秒走一格的 sideNow，到点就重算（时间只到分钟，再勤也看不出来）
  const sideNow = ref(0);
  setInterval(() => sideNow.value++, 30000);
  const shortAgo = t => (sideNow.value, shortSpan(Date.now() / 1000 - t));
  // 简洁模式手机上新会话页账号卡片的查询时间：同上只写最大的一个单位，后面跟 ago，不到一分钟写 just now
  const agoEn = t => { const s = shortAgo(t); return s === '<1m' ? 'just now' : `${s} ago`; };
  // scope：global 全局那份，mine 自己的
  async function saveSetting(key, value, scope = 'global') {
    if (globalSettings.busy) return;
    globalSettings.busy = true;
    try {
      applySettings(await api('/api/settings', { method: 'POST', body: { [key]: value, scope } }));
      globalSettings.error = '';
      say(scope === 'mine' ? '您的默认账号已保存，所有设备生效' : '全局设置已保存，所有设备生效');
    } catch (e) {
      globalSettings.error = e.message;
      fail(scope === 'mine' ? '保存默认账号' : '保存全局设置', e);
    }
    globalSettings.busy = false;
  }
  // 新会话没点过号时用的号：服务器按设置挑好的（auto 是此刻最宽裕的），界面上直接当成选中了它，
  // 不写「自动」「默认」这些机制（内部怎么挑的只给开发者看）；挑不出来是空，就哪个都不选
  const pickedAccount = environment => (environment === 'private' ? globalSettings.private
    : globalSettings.default.account || defaultAccount.value) || '';

  // 新建会话：在某个工作目录里说出第一句话，会话文件建出来就打开它
  // 账号一打开就选好服务器挑的那个号（取到设置以后），想换就在下拉里换；标签默认用上次选的，在全部会话里正筛着某个标签时再把它也带上
  const newChat = reactive({ open: false, cwd: '', text: '', account: '', tags: [], error: '', busy: false });
  function openNewChat(cwd = '') {
    if (readonly.value) return;
    const tags = store.get('newChatTags', []);
    if (overview.open && overview.tag && !tags.includes(overview.tag)) tags.push(overview.tag);
    Object.assign(newChat, { open: true, cwd, text: '', account: pickedAccount(pickerEnv()), tags, error: '' });
    loadTags();
    loadSettings().then(() => newChat.account || (newChat.account = pickedAccount(pickerEnv())));
  }
  async function createChat() {
    if (readonly.value || newChat.busy || !newChat.text.trim()) return;
    Object.assign(newChat, { busy: true, error: '' });
    try {
      if (needEnvironment()) throw new Error(envNotReady());
      store.set('newChatTags', newChat.tags);
      // 这里不选人设卡，服务器按这个人设的默认来；默认那张要先问的话一样弹窗
      const persona = freshPersona({});
      const personaConsent = await confirmPersona(persona);
      const env = pickerEnv();
      const brief = await api('/api/sessions', { method: 'POST',
        body: { cwd: newChat.cwd, text: newChat.text, account: newChat.account || null, tags: newChat.tags,
                ...(env ? { environment: env } : {}), ...(persona === '' ? { persona } : {}),
                ...(personaConsent ? { personaConsent } : {}) } });
      await openTab(brief.path);
      newChat.open = overview.open = false;
      loadTags();
    } catch (e) { newChat.error = e.message; }
    newChat.busy = false;
  }

  // 标签页栏的加号：左键开一个空白的新会话标签页（家目录、不带标签、账号按全局设置），
  // 说出第一句话才真正建会话；右键走选文件夹的交互式新建。只读模式不能新建，左右键都是打开会话。
  // 权限、模型、账号在看板的小标签上选（和已有的会话一样），先记在这个标签页上，建会话时一起交给服务器；
  // 模型不选就按 Claude Code 自己的设置。多用户实例里还有会话所属用户和可见范围：登录了就是自己的、默认只有自己看得到（可改），
  // 游客建的是无主会话
  // 运行环境、工作区、标签照上次发第一句话时选的填：登录了存在服务器上、各设备共用，
  // 游客和单用户实例记在这个浏览器里。上次选的独立环境现在没有了就是共用环境。人设卡另有自己的默认，见 personas.js
  const lastFresh = () => (me.multi && me.name ? globalSettings.fresh : store.get('freshTab', null)) || {};
  // 新会话标签页上一次选的标签按设备记（createFromTab 发话时存）；这台设备上没记过的，照旧用账号上记的（lastFresh）
  const freshTagsKey = () => `freshTags:${me.name || ''}`;
  function freshPrefs(owner) {
    const p = lastFresh();
    // 新用户（和关了共用环境的人）只有独立环境；还没建好时先填共用，建好了由上面的 watch 换过去，没建好发不了话
    const environment = (onlyPrivate() || p.environment === 'private') && environments.environment ? 'private' : 'shared';
    const here = store.get(freshTagsKey(), null);
    // 上次的工作区只在环境和上次一样时填回去（另一个环境的路径多半进不去）；上次就是家目录（~）的写成绝对路径。
    // 开了每人一个工作目录（userHome）时，上次停在共用家目录也当没选过，填自己的目录
    const shareHome = environment === 'shared' && environments.userHome ? environments.sharedHome : '';
    const last = p.environment === environment && p.cwd && p.cwd !== '~' && p.cwd !== shareHome ? p.cwd : '';
    return { environment, cwd: last || homeOf(environment) || '~', tags: [...(Array.isArray(here) ? here : p.tags || [])], visible: owner ? [] : null };
  }
  // blank：要往输入框里写话（设备页「让 Claude 帮我看看」），只复用草稿是空的，免得盖掉人写了一半的话
  function openFresh({ blank = false } = {}) {
    if (readonly.value) return openPicker();
    // 已经有一个还没发出第一句话的新会话标签页就切过去，写了一半的草稿留着，不再多开一个
    // （不然连点几次新会话，侧边栏里多出好几颗「新会话」）。发出了、正在建的不算
    const idle = tabs.value.find(t => t.fresh && !t.busy && !t.birth && !(blank && t.draft?.trim()));
    if (idle) {
      select(idle);
      return idle;
    }
    const owner = me.multi && me.name ? me.name : null;
    const start = freshPrefs(owner);
    const tab = newFresh({ ...start, account: '', modes: modeList.value, webMode: defaultMode.value, webModel: null, webEffort: null, owner });
    loadTags();
    // 页面刚打开时设置可能还没取到：取到以后，这几项还没动过就换成上次选的
    loadSettings().then(() => {
      // 工作区还停在开头填的、或者只是被换成了家目录的绝对路径（上面 environments 的 watch），都算没动过
      if (tab.fresh && !tab.busy && tab.environment === start.environment && [start.cwd, homeOf(start.environment)].includes(tab.cwd)
          && tab.tags.join('\n') === start.tags.join('\n')) Object.assign(tab, freshPrefs(owner));
    });
    return tab;   // 设备页「请 Claude 排查」要往它的输入框里写话
  }
  // 说出第一句话：服务器做完马上能做完的检查就回一个编号（见 server.Birth），这个标签页订阅它的推送，
  // 核对额度、启动 Claude Code、出网……走到哪一步和已有会话一样显示；建成了才返回，没建成抛出原因（连同最后停在哪一步，见 tabs.js 的 onBirth）
  async function createFromTab(tab, text, images = []) {
    if (images.length && !firstMessageImages.value) throw new Error('当前服务器还不能用图片开新会话，图片已保留；请等服务更新后重试');
    if (needEnvironment()) throw new Error(envNotReady());
    tab.busy = true;
    try {
      const persona = freshPersona(tab), tags = tab.tags;
      // 这次选的标签记在这台设备上，下次开新会话标签页照着预先选好（见 freshPrefs）
      store.set(freshTagsKey(), [...tags]);
      const environment = onlyPrivate() ? 'private' : tab.environment || 'shared';
      // 选的卡要先问（带命令、脚本，或者很长）：弹窗同意了才往下走，取消了这句话退回输入框（personas.js 的 confirmPersona）
      const personaConsent = await confirmPersona(persona);
      const r = await api('/api/sessions', { method: 'POST',
        // 没点过号就用界面上选中的那个（服务器挑好的），不让服务器再挑一次换成别的
        body: { cwd: tab.cwd, text, nonce: tab.pending?.[0]?.nonce || null, ...(images.length ? { images: images.map(im => ({ media_type: im.media_type, data: im.data })) } : {}),
                account: tab.account || pickedAccount(tab.environment) || null, tags,
                // 没亲手选过模型就交界面上显示的那个（app.js 的 modelOf），所见即所得：不交 null 让服务器自己推；
                // 什么都没显示才交 null。显示的模型在这个号上没有单价、没接入，由服务器照常拦下并说明，这里不换
                mode: tab.webMode || null, model: tab.webModel || shownModel?.(tab) || null, effort: tab.webEffort || null,
                visible: tab.owner ? tab.visible : null, environment,
                // 人设卡同样交界面上选中的那张（没选过就是自己设的默认），空字符串是不用
                persona, ...(personaConsent ? { personaConsent } : {}), remember: true,
                // 取消勾选的工作设备（devices.js 的 toggleWork），没取消过不交：登记了的都能用
                ...(tab.workOff?.length ? { devicesOff: tab.workOff } : {}),
                // 从待办页勾选发来的那几条（todos.js 的 sendPicked）：服务器记上从它们开出、替这个会话认领。旧后端不认这个字段，照常建会话
                ...(tab.todoIds?.length ? { todos: tab.todoIds } : {}) } });
      // 服务器收下了就记住这次选的（登录了服务器已经存好，这里只是不用等下次取设置），下个新会话标签页照着填
      const fresh = { environment, cwd: tab.cwd.trim() || '~', tags: [...tags] };
      if (me.multi && me.name) globalSettings.fresh = fresh;
      else store.set('freshTab', fresh);
      rememberPersona(persona);
      const born = new Promise((resolve, reject) => (tab.birthWait = { resolve, reject }));
      Object.assign(tab, { birth: r.id, running: !!r.running, phase: r.phase, phaseAt: Date.now() });
      diagnosticBirth(tab, r.id);
      await born;
      // 建成了才清：没建成话退回输入框，说明卡片还挂着，再发一次照样算从这几条待办开出
      Object.assign(tab, { todoIds: null, todoNote: null });
      loadTags();
    } finally { tab.busy = false; }
  }

  // 改了名（app.js 的 saveRename）：侧边栏那一行和全部会话里的卡片跟着换，不用等重新取。
  // 会话开着时改名改的是标签页，它们是另外的对象，以前要等下次取列表才变（宽屏常驻的侧边栏只在换会话、重新打开时取）
  function renamed(id, title) {
    if (rowMap.has(id)) rowMap.get(id).title = title;
    for (const g of overview.groups) for (const s of g.sessions) if (s.id === id) s.title = title;
  }

  // 编辑标签：标签页和全部会话里的卡片右键都能打开，按会话编号改，会话不用先打开
  const tagEdit = reactive({ open: false, id: '', title: '', tags: [], typed: '', error: '', busy: false });
  function openTagEdit(s) {
    Object.assign(tagEdit, { open: true, id: s.id, title: s.title || fileName(s.path), tags: [...(s.tags || [])], typed: '', error: '' });
    loadTags();
  }
  async function saveTags() {
    if (tagEdit.busy) return;
    // 输入框里写了新标签、没回车就点了保存：一起存上（规则同 tag-picker.js 的 add）
    const typed = tagEdit.typed.trim().slice(0, 24);
    if (typed && !tagEdit.tags.includes(typed)) tagEdit.tags = [...tagEdit.tags, typed];
    tagEdit.busy = true;
    try {
      const { id, tags } = await api(`/api/sessions/${tagEdit.id}/tags`, { method: 'POST', body: { tags: tagEdit.tags } });
      // 开着的标签页和看板上的卡片都跟着换，不用重新拉
      for (const t of tabs.value) if (t.id === id) t.tags = tags;
      for (const g of overview.groups) for (const s of g.sessions) if (s.id === id) s.tags = tags;
      if (rowMap.has(id)) rowMap.get(id).tags = tags;
      tagEdit.open = false;
      retryTags();
    } catch (e) { tagEdit.error = e.message; }
    tagEdit.busy = false;
  }

  // 放在最后：watch 一上来就要算一次 tagCounts，它用到后面才定义的设置
  watch(tagCounts, fitTagRows, { flush: 'post' });

  return {
    environments, loadEnvironments, createEnvironment, changeEnvironment, pickEnvironment, homeOf,
    picker, loadRoot, reloadAccounts, arrived, configError, shareLink, revokeShare, browse, globalSettings, loadSettings, saveSetting, applySettings, pickedAccount, effortList, defaultEffort, defaultModel, apiModels, openPicker, addTab, submitPath, accounts, defaultAccount,
    feature, featureBusy, setFeature, rewriteBusy, setAwsRewrite, canBuzz, buzzBusy, setVibrate, sideBalance, vertTabs, sideTabs, sideTabList, tabbarTuck,pwaCookie, pwaFull, setPwaFull, freshPersona, onlyPrivate, sideOpen, sideView, sideWide, openSide, openMe, sideDone,
    overview, ovView, ovGroup, byRecent, openedIds, openOverview, ovDayOptions, widenOverview, pickCard, tagCounts, shownGroups, hoverTag,
    showTests, testsBusy, visibleGroups, othersGroup, othersOpen, archOpen, archCards, tagRowsRef, ovOwn,
    groupsRef, foldAt, cardsOf, openGroups, toggleGroup, archGroup, setArchived, forget, unarchive, cardIn, pinLeave,
    openDd, toggleDd, recent, recentTabs, loadRecent, openRecent, recentState, sidePins, togglePin, subsOpen, toggleSubs, subsDot, inRow, subsShow, subsOpenRow, subsShown, toggleSubsCold, subsGrow, subsRowsChanged, subsShrink, familyApi, ctxEditApi, family, famDot, famGroups, openFamily, famPin, famSubN, notifyKey, sideStates,
    sideMoreRef, sideHasMore, sideMoreState, retryMore, prefillSide, sideDot, sideStatesErr, sideCold, heatNote, sideColdShut, toggleSideCold, famShown,
    sideScrolled, sideMoreBelow, onSideScroll, shortAgo, agoEn, sideFilter, sideFilterLabel, loadSideTags, sideFeed, onSide, recentAge,
    newChat, openNewChat, createChat, openFresh, createFromTab,
    allTags, tagLoad, loadTags, retryTags, tagEdit, openTagEdit, saveTags, tagColors, setTagColor, renamed,
    sideGroups, groupsAll, groupsErr, groupsOn, sideSections, sideGroupOpen, toggleSideGroup, moveToGroup, sideFiltering,
    grpEdit, openGroupEdit, saveGroupEdit,
  };
}
