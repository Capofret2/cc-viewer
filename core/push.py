"""推送：订阅表、推给前端的增量、打开标签页、网页新建还没写出记录的会话（births），以及盯会话文件的后台循环（watch）的调度：各步的先后集中写在 WATCH_ORDER，各步由所属的域用 watch_step 登记（2026-11 从 server.py 拆出）"""
import asyncio
import json
import re
import sys
import time
from collections import defaultdict
from pathlib import Path
from fastapi import HTTPException
from core import calls
from private import isolation
from ledger import users
from ledger.users import Who
from core.files import private_call, tab_id
from core.runtime import WATCH_SLOW_SECS, config
from core.tabs import Tab, tabs
from core.web import check_alive, check_see, get_tab


PROJECTS_DIR = calls.PROJECTS
EVICT_SECS = 600    # 没人订阅、也这么久没人来取，就释放内存
subs: dict[str, set[asyncio.Queue]] = defaultdict(set)   # 会话编号 → 订阅它的推送连接
conn_who: dict[asyncio.Queue, Who] = {}   # 推送连接是谁开的：可见范围改了，看不到的连接要当场撤掉
# 前端带 delta=1 订阅的推送连接：认得 tablesDelta，附带的几张表（DELTA_TABLES）只收变了的条目、自己合并。
# 没带的（升级前打开、还没刷新的页面）照旧收整份：老前端会把思考跳数表整份换掉，收到半份就丢了以前的
delta_conns: set[asyncio.Queue] = set()
DELTA_TABLES = ("calls", "covered", "free", "think", "callPrices")
def deny_hidden(sid: str):
    """可见范围或主人改了：订阅着这个会话、却从此看不到它的推送连接，当场告诉它并撤掉订阅。"""
    for tid, tab in tabs.items():
        if tab.sid != sid:
            continue
        for queue in list(subs.get(tid, ())):
            if not users.can_see(conn_who.get(queue, users.GUEST), sid):
                send(queue, json.dumps({"id": tid, "denied": users.hidden_why(conn_who.get(queue, users.GUEST))},
                                       ensure_ascii=False))
                subs[tid].discard(queue)


def send(queue: asyncio.Queue, data: str):
    """推给一条连接；它积压太多说明那台设备跟不上，清空后让它把所有标签重新拉一遍。"""
    try:
        queue.put_nowait(data)
    except asyncio.QueueFull:
        while not queue.empty():
            queue.get_nowait()
        queue.put_nowait('{"all": true}')


def publish(tab: Tab):
    """和上次推送的状态比，有新条目就把新增的那一截推给所有订阅者；换代了就让它们重新拉。
    每次都附带整份 brief，可里面几张表（回复是哪个号发的、预定付了几成、思考跳数）跟着会话一起长，平时只多出一两条：
    实测一个两千多次调用的会话，一条没有新条目的推送有 376KB，几乎全是这三张表，忙的时候一个浏览器十六分钟收了 311MB。
    所以对认得增量的连接（delta_conns），这几张表只推比上一次推送变了的条目；新订阅的连接先整段拉一遍（前端 onopen 时 syncAll），
    拿到的是那一刻的整份，之后的增量都是相对更早一次推送算的，只会多给、不会漏。"""
    old, tab.pushed = tab.pushed, tab.state()
    if old == tab.pushed or not subs.get(tab.id):
        return
    tab.push_n += 1   # 先加再取快照，这一次推送带的 v 就是新编号（见 Tab.push_n）
    if old and old[0] == tab.pushed[0] and old[1] <= tab.pushed[1]:
        msg = {**tab.brief(), "start": old[1], "items": tab.session.items[old[1]:]}
        prev, tab.pushed_tables = tab.pushed_tables, {k: msg.get(k) or {} for k in DELTA_TABLES}
        delta = None if prev is None else {
            "tablesDelta": True,
            **{k: {m: v for m, v in tab.pushed_tables[k].items() if prev[k].get(m) != v} for k in DELTA_TABLES}}
    else:
        msg, delta = {"id": tab.id, "resync": True}, None
    full = small = None
    for queue in subs[tab.id]:
        if delta is not None and queue in delta_conns:
            small = small or json.dumps({**msg, **delta}, ensure_ascii=False)
            send(queue, small)
        else:
            full = full or json.dumps(msg, ensure_ascii=False)
            send(queue, full)


def watch_took(total: float, took: dict[str, float], slow_tab: tuple[float, str] | None, n_tabs: int):
    """推送循环这一圈慢了：记下一共多久、最慢的几步、读记录最慢的是哪个会话。
    心跳是推送接口自己发的，这个循环卡着时前端不报断线，阶段停在发话时拿到的那一句、新消息也不来，刷新才看到进展
    （表现为「一直显示核对额度」），所以要看是这里哪一步拖的。"""
    steps = "，".join(f"{k} {v:.1f}" for k, v in sorted(took.items(), key=lambda x: -x[1])[:5] if v >= 0.1)
    worst = f"；读记录最慢的会话 {slow_tab[1]} {slow_tab[0]:.1f} 秒" if slow_tab and slow_tab[0] >= 0.1 else ""
    print(f"推送循环一圈花了 {total:.1f} 秒（这段时间新消息和状态都没推出去，{n_tabs} 个会话有人看着）：{steps}{worst}", flush=True)


# 后台循环（watch）每圈按这个先后调一遍各步。各步由所属的域用 watch_step 登记（core 不 import 域），先后只在这里写一处，
# 不靠哪个模块先被 import；每一步的代码、间隔、出错的处理照 2026-11 拆 server.py 之前 watch 里写在一起的那一版原样搬过去。
WATCH_ORDER = (
    "自动继续",      # convo：额度恢复后自动继续（auto_go_tick）
    "拦下后复核",    # family：按估计拦下的先复核（accounts 的 recheck_tick），分身组一起停、组长切号（group_tick）
    "拦下后切号",    # convo：被预测拦截拦下的，这一轮停下以后自动切号接着干（switch_tick）
    "定时查额度",    # accounts：一直在跑的号也定时查额度（busy_probe）
    "记下在干活的",  # convo：一直记着谁在干活，重启后续上（note_working、resume_round）
    "发话确认",      # convo：替人发的话送到没有（say_tick）
    "在跑记录",      # core/side：哪些会话在跑写进数据目录，给回忆读（note_live）
    "AI 起名",       # convo：AI 起的名字等 Claude 停下再写（apply_names）
    "子会话汇报",    # family：子会话的汇报发回父会话（sub_tick）
    "读调用记录",    # core/push：新记下的调用（users.refresh_calls）
    "分预定",        # ledger：新调用分给预定（settle_once），设备页的定时活（devices.kick）
    "会话冷热",      # core/side：heat_tick
    "挑号",          # accounts：route_tick
    "侧边栏",        # core/side：侧边栏随推送下发（side_feed_tick）
    "推送",          # core/push：读有人看着的会话、推增量、释放没人看的
    "新建会话",      # convo：网页新建、还没写出记录的会话（publish_birth）
    "权限自检",      # ops：代码目录的主人每分钟照清单补 RUN_AS、独立环境要用的文件权限（guest_files.fix）
)
WATCH_STEPS: dict = {}   # 步骤名 → async 函数 (这一圈 WatchRound, 这一步自己的 WatchState)


def watch_step(name: str):
    """登记后台循环的一步（装饰器）。名字必须在 WATCH_ORDER 里、只能登记一次：写错了 import 时就报出来，不会悄悄少跑一步。"""
    def reg(fn):
        if name not in WATCH_ORDER:
            raise RuntimeError(f"后台循环没有「{name}」这一步（见 WATCH_ORDER）")
        if name in WATCH_STEPS:
            raise RuntimeError(f"后台循环的「{name}」登记了两次：{WATCH_STEPS[name]} 和 {fn}")
        WATCH_STEPS[name] = fn
        return fn
    return reg


class WatchState:
    """后台循环一步自己记着的：上次跑的时刻（at，time.monotonic，从 0 起）、正在跑的那一趟任务（job）、上次报过的错（err，同一个错只说一次）。"""

    def __init__(self):
        self.at = 0.0
        self.job: asyncio.Task | None = None
        self.err = ""


class WatchRound:
    """后台循环的一圈：开始的时刻 now（各步按它比间隔）、各步花的秒数 took（慢了才打出来，见 watch_took）、
    读记录最慢的会话 slow_tab（(秒数, 会话编号)）、有人看着的会话数 n_tabs。"""

    def __init__(self, now: float):
        self.now = now
        self.took: dict[str, float] = {}
        self.slow_tab = None
        self.n_tabs = 0

    def lap(self, name, t0):
        self.took[name] = self.took.get(name, 0.0) + time.monotonic() - t0


async def watch():
    """后台循环：只盯着有人订阅的会话，一个文件不管多少台设备在看都只检查一次；没人看的久了就释放。
    每圈按 WATCH_ORDER 的先后调各步（各域用 watch_step 登记）。"""
    if missing := [n for n in WATCH_ORDER if n not in WATCH_STEPS]:
        print(f"后台循环有几步没登记，推送循环起不来：{'、'.join(missing)}", flush=True)
        raise RuntimeError(f"后台循环有几步没登记：{missing}")
    states = {n: WatchState() for n in WATCH_ORDER}
    while True:
        now = time.monotonic()
        r = WatchRound(now)
        for name in WATCH_ORDER:
            await WATCH_STEPS[name](r, states[name])
        if (total := time.monotonic() - now) > WATCH_SLOW_SECS:
            watch_took(total, r.took, r.slow_tab, r.n_tabs)
        await asyncio.sleep(config.interval)


@watch_step("读调用记录")
async def watch_calls(r: WatchRound, st: WatchState):
    t0 = time.monotonic()
    try:   # 新记下的调用（网页对话一轮结束时才写）：气泡上的号、限量色和花费要跟上
        await asyncio.to_thread(users.refresh_calls)
    except Exception as e:
        print(f"读调用记录 api_calls.jsonl 失败：{e}", flush=True)
    r.lap("读调用记录", t0)


@watch_step("推送")
async def watch_tabs(r: WatchRound, st: WatchState):
    now = r.now
    for tab in list(tabs.values()):
        if subs.get(tab.id):
            r.n_tabs += 1
            tab.seen = now
            t0 = time.monotonic()
            await asyncio.to_thread(tab.session.poll)
            r.lap("读会话记录", t0)
            dt = time.monotonic() - t0
            if r.slow_tab is None or dt > r.slow_tab[0]:
                r.slow_tab = (dt, tab.sid)
            tab.sync_effort()
            tab.sync_model()
            # 总消耗放到线程里补算：长会话一次一百多毫秒，放在这里会卡住所有请求和推送（见 Tab.refresh_spent）。
            # 也不等它算完：重启后账本全空，一个个等的话一圈要几十秒，这段时间谁的消息都推不出去；
            # 算完 spent_ver 加一，下一圈自然再推
            if tab.spent_due():
                tab.kick_spent()
            t0 = time.monotonic()
            publish(tab)
            r.lap("推送", t0)
        elif now - tab.seen > EVICT_SECS and not (tab.driver and tab.driver.alive):
            print(f"[标签页] 会话 {tab.sid}：没人订阅、{now - tab.seen:.0f} 秒没人来取、CLI 也不在跑，释放", flush=True)
            tabs.pop(tab.id, None)


def new_tab(path: Path) -> Tab:
    """从头解析一个会话（大会话要几秒，在线程里调）。"""
    tab = Tab(path)
    tab.session.poll()
    tab.pushed = tab.state()
    return tab


def open_tab(path: Path) -> Tab:
    """打开一个会话；别的设备已经打开过的就直接共用那一份。"""
    tid = tab_id(path)
    if tid not in tabs:
        # setdefault：同一时刻 open_tab_async 那边可能刚解析好放进去，不拿自己这份顶掉它
        tabs.setdefault(tid, new_tab(path))
    tab = get_tab(tid)
    tab.session.poll()   # 没人订阅的会话不会被后台循环更新，打开时顺手读一下新内容
    tab.sync_effort()
    tab.sync_model()
    return tab


# 重启后大家一起重开标签页：十几个网页同时把几十个大会话各开好几遍，几十个线程一起从头解析、抢全局锁，
# 打开一个要 5～32 秒，别的请求跟着慢。所以网页打开会话分两种：用户正在看的（focus）直接解析；后台恢复的排队，
# 同时只解析 BG_OPEN_AT_ONCE 个。同一个会话不管谁、几个请求一起来，都只解析一遍，后来的等它解析好共用。
# 已经在内存里的不排队。排队在事件循环里等，不占线程池（add_tab 原来是同步接口，排着的请求会把线程池占满）
BG_OPEN_AT_ONCE = 1
bg_open = asyncio.Semaphore(BG_OPEN_AT_ONCE)
opening: dict[str, asyncio.Future] = {}   # 正在从头解析的会话 → 解析完（成没成都算）时置上


async def parse_once(tid: str, path: Path):
    while tid not in tabs:
        if (fut := opening.get(tid)) is not None:
            await asyncio.shield(fut)   # 别人正在解析同一个会话：等它；它没成的话下一圈自己来，出错原因各自报
            continue
        fut = opening[tid] = asyncio.get_running_loop().create_future()
        try:
            tabs.setdefault(tid, await asyncio.to_thread(new_tab, path))
        finally:
            opening.pop(tid, None)
            fut.set_result(None)


async def open_tab_async(path: Path, focus: bool) -> Tab:
    tid = tab_id(path)
    if tid not in tabs:
        if focus:
            await parse_once(tid, path)
        else:
            async with bg_open:
                await parse_once(tid, path)   # 排队时正在看的请求先把它解析好了，这里一进来就出去
    return await asyncio.to_thread(open_tab, path)   # 已经在内存里了：照旧顺手读一下新内容


def open_target(body: "NewTab", me: Who) -> Path:
    """网页要打开的会话文件，连同能不能打开的检查（在线程里调：经小助手查文件要跑来回）。"""
    if sid := body.sid.strip():
        # 会话编号是文件名，只许字母数字和横杠：要拿去拼 glob，不能让人塞通配符或路径进来
        if not re.fullmatch(r"[0-9A-Za-z-]+", sid):
            raise HTTPException(400, f"会话编号无效：{sid}")
        check_see(me, sid)   # 和按路径打开一样查：链接谁都能转发，能不能看还是按可见范围
        check_alive(sid)
        path = calls.find(sid)
        if not path:
            raise HTTPException(404, f"找不到该会话：{sid}")
        return path
    path = private_call(isolation.open_path, body.path.strip(), me.name, me.admin)
    env = isolation.for_sid(users.sid_of(path))
    expected = env.projects if env else PROJECTS_DIR
    if env and getattr(path, "run_as", None) != env.user:
        raise HTTPException(403, "会话路径与登记的运行环境不一致")
    if path.suffix != ".jsonl":
        raise HTTPException(400, f"仅可打开会话记录（.jsonl）：{path}")
    if not path.is_file():
        raise HTTPException(400, f"找不到文件：{path}")
    # 会话记录都在 projects 下。别处的 .jsonl（比如查看器自己的账本、调用记录）也能按会话来解析，内容就露出去了，
    # 所以不是查看器账号只许打开 projects 里的（按软链接指向的真文件认）
    from core.files import project_roots
    if not me.admin and not any(path.resolve().is_relative_to(root.resolve()) for root in project_roots(me)):
        raise HTTPException(403, f"仅可打开会话目录中的会话记录：{path}")
    check_see(me, users.sid_of(path))   # 按路径直接打开，不能绕过列表里的筛选
    check_alive(users.sid_of(path))     # 归档的会话浏览文件夹还列得出来，打开要先取消归档
    return path


def busy_sid(sid: str) -> bool:
    """会话这会儿在不在跑：标签页的驱动在跑一轮、还挂着后台任务，或者是还在建的子会话（同 sub_state 的 starting、running）。
    只读实例从不导入 chat，没有驱动就是没在跑。"""
    if (b := births.get(f"birth-{sid}")) and not b.error and not b.born:
        return True
    if any(t.sid == sid and t.driver and t.driver.running for t in list(tabs.values())):
        return True
    chat = sys.modules.get("convo.chat")
    return bool(chat) and any(d.session_id == sid and d.alive and (d.running or d.waiting_bg()) for d in list(chat.LIVE))


births: dict[str, "Birth"] = {}
