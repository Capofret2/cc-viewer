"""屏幕时间：从用户发话的时刻估每个人每小时有多少分钟在看查看器（用量统计页的「屏幕时间」，后端 stats.usage）。

规则照一位用户手机浏览器每小时的屏幕时间拟合出来（只用来上查看器的那个浏览器）：
  - 每句真人发话往前补打字时间：每字 p1 秒，最多 C 分钟；「+ 」开头的是粘贴，不补；
  - 发出的那一分钟算在看；回复 W 分钟内到了，就算一直在等，回复到了再加 R 分钟读；
  - 两段之间的空档不超过 T 分钟才并起来（T=0：只并重叠的），同一个人几个会话同时在动只算一次。
发话和回复取自回忆的气泡索引（sessions.py 的 _bubbles / _update_index），和拟合时用的是同一份气泡：
分身整段抄了父会话的记录，同一句话会在几个会话里出现，按（那一分钟，开头几个字）只算一次。
只读：不改会话记录，索引照回忆的做法补（补不完的会话照实报出来，不当成没有）。

谁来补索引：以前每次请求当场补（最多 INDEX_BUDGET 秒）、当场把窗口里每个会话的气泡从头拆一遍，
线上慢请求的快照里常见它（余额看板、用量页跟着等）。现在查看器里有个后台线程「screen-est」一趟趟补：
清点最近 KEEP 秒改过的会话（统一汇总 agg.py 的清点够新就用它的，不另清点），补索引（每趟最多 INDEX_BUDGET 秒，补不完的下一趟接着补），
把每个会话真人说的话拆好（按索引读到的位置缓存，只拆变了的），发布一份（_Pub，发布过的不再改）。
接口（by_owner）只按窗口从这一份里挑、去重、套规则，不读文件、不补索引；「没读完」照旧是这一份里索引还没补到最新的会话数。
有人看（最近 IDLE 秒里有人要过）时每 SCREEN_SECS 秒一趟，没人看时 IDLE_SECS 秒一趟，索引一直是热的。
这一份还没有（刚启动、第一趟没补完）、太旧（后台卡住）、窗口比 KEEP 长时，照原来的路当场补、当场算（_by_owner_now）。
只有查看器本身（python server.py，复现实例也是）开这个线程；分析脚本、测试导入时不开，照原来的路算。

拆好的结果存盘（公共存盘缓存层 diskcache.py，见下面「存盘」）：重启后第一趟不用把一个月的会话从头拆一遍；浏览器实测每天的结果同样存盘（screenclock.py）。"""
import json
import os
import sys
import threading
import time
from collections import defaultdict
from datetime import datetime

import sessions
from core import diskcache
from ledger import screenclock
from ledger import users

RULE = {"T": 0, "p1": 0.5, "C": 2, "W": 8, "R": 0.5}
# 不是真人在说话的：查看器转来的汇报和传话、续接时的开场、打断标记、截断提示（压缩摘要和系统插话不进气泡）
NOT_HUMAN = ("【", "<viewer", "This session is being", "[Request", "（前面还有")
KEY_CHARS = 40       # 去重看开头几个字
MARGIN = 15          # 分钟：窗口起点之前这么久说的话也取，补的打字时间、等回复会盖进窗口
INDEX_BUDGET = 8     # 秒：补索引一次最多花这么久，剩下的照实报「没读完」（后台那趟下一趟接着补）

SCREEN_SECS = 30     # 有人看时后台每隔几秒补一趟；上一趟花得久就隔它的四倍（最多占一个核的五分之一）
IDLE = 600           # 这么久没人要过屏幕时间，就改成 IDLE_SECS 一趟（索引照样保持是热的，再有人看时不用一口气补一大段）
IDLE_SECS = 300
STALE = 900          # 发布的那份超过这么久没换新的（后台卡住了），就当没有、照原来的路当场算
KEEP = 31 * 86400 + 3600   # 后台维护最近这么久改过的会话：用量页最长 31 天（744 小时），余额看板的 N 最多 30 天
START_DELAY = 20     # 查看器起来以后先等这么久（等它启动完），再等统一汇总第一份（_wait_agg）才补第一趟；这期间有人要屏幕时间，那一次照原来的路算
FIRST_WAIT = 300     # 过了 START_DELAY 再等统一汇总第一份发布，最多等这么久（_wait_agg）
AGG_FRESH = 10       # 统一汇总的清点这么新就拿来用，不另清点
# 同 agg.BACKGROUND：只有查看器本身开后台线程；环境变量 CC_SCREEN_BACKGROUND=0 也关掉（新旧比对时用）
BACKGROUND = sys.argv[0].rsplit("/", 1)[-1] == "server.py" and os.environ.get("CC_SCREEN_BACKGROUND", "1") != "0"

_lock = threading.Lock()
_bodies: dict[str, tuple] = {}   # 索引正文文件 → (会话记录的 inode, 读到的字节数, 气泡)
_evc: dict[str, tuple] = {}      # 索引正文文件 → (会话记录的 inode, 读到的字节数, _events 的结果)
_head: dict[str, tuple] = {}     # 索引正文文件 → (开头一段的长度, 指纹)：从头拆的那一刻记下，存盘时比一下正文还是不是拆的那份
_mins: dict[str, int | None] = {}

_pub = None          # 后台最近发布的一份（_Pub）
_warm = [True]       # 浏览器实测还没整个窗口预读过
_wake = threading.Event()
_last_read = 0.0
_thread = None
_thread_lock = threading.Lock()


class _Pub:
    """后台一趟的结果。rows：[(会话编号, 修改时间, 索引补到最新没有, 真人说的话或 None)]，先后同 sessions._all_mains（去重时同分同字的先到先得，先后要一样）；
    lo：只收了修改时间不早于它的会话；mono：发布的时刻（单调钟）；took：这一趟花了多久"""
    __slots__ = ("rows", "lo", "mono", "at", "took", "pending")


def _minute(ts: str) -> int | None:
    """时间戳落在哪一分钟（从纪元起的分钟数）。同一分钟的气泡很多，按前 16 个字符记下来不重复解析"""
    k = ts[:16]
    if k not in _mins:
        try:
            _mins[k] = int(datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp() // 60)
        except ValueError:
            _mins[k] = None
    return _mins[k]


def _read(d, p, rec) -> list[tuple]:
    """一个会话的气泡 [('u', 分钟, 字数, 正文开头) | ('a', 分钟)]，接着上次读到的地方往下读。
    索引重建过（会话记录换了文件、正文变短）就从头读"""
    path = str(sessions._body_file(d, p))
    ino, blen, bub = _bodies.get(path, (None, 0, []))
    if ino != rec["ino"] or blen > rec["blen"]:
        blen, bub = 0, []
    if blen < rec["blen"]:
        bub = list(bub)
        with open(path, "rb") as f:
            if blen == 0 or path not in _head:   # 从头拆：记下开头一段的指纹（存盘用，见「存盘」）
                n = min(diskcache.HEAD, rec["blen"])
                _head[path] = (n, diskcache.digest(f.read(n)))
            f.seek(blen)
            data = f.read(rec["blen"] - blen)
        for raw in data.split(b"\n"):
            m = sessions.HEAD.match(raw)
            if not m:
                continue
            t = _minute(m.group(1).decode())
            if t is None:
                continue
            if m.group(2) == b"a":
                bub.append(("a", t))
            else:
                x = json.loads(raw)["x"]
                bub.append(("u", t, len(x), x[:KEY_CHARS]))
        blen = rec["blen"]
    _bodies[path] = (rec["ino"], blen, bub)
    return bub


def _events(bub: list[tuple]) -> list[tuple]:
    """一个会话里真人说的每句话：(分钟, 开头, 算打字的字数, 最后一个回复气泡的分钟或 None)。
    回复是紧跟着的那串助手气泡，到下一个用户气泡为止（往后数下标，不切片：切片每句话都要把后面整段拷一遍，大会话是平方级）"""
    out = []
    n = len(bub)
    for i, b in enumerate(bub):
        if b[0] != "u" or b[3].startswith(NOT_HUMAN):
            continue
        r = None
        j = i + 1
        while j < n and bub[j][0] == "a":
            r = bub[j][1]
            j += 1
        out.append((b[1], b[3], 0 if b[3].startswith("+ ") else b[2], r))
    return out


def _events_of(d, p, rec) -> list[tuple]:
    """_events(_read(…))，按索引读到的位置缓存：_read 对同一个位置给的就是同一份气泡，所以结果一样，只拆变了的会话"""
    path = str(sessions._body_file(d, p))
    hit = _evc.get(path)
    if hit is not None and hit[0] == rec["ino"] and hit[1] == rec["blen"]:
        return hit[2]
    ev = _events(_read(d, p, rec))
    _evc[path] = (rec["ino"], rec["blen"], ev)
    if _disk["store"] is not None:
        _dirty.add(path)
    return ev


# ---------- 存盘 ----------
# 重启后第一趟要把最近一个月动过的会话的索引正文一份份打开、从头拆一遍（屏幕时间第一趟要一两分钟，连同下面浏览器实测的一个月）。
# 所以拆好的存进公共存盘缓存层：一条对应一个索引正文文件（在查看器自己的数据目录里，核对时直接查，不经小助手），
# 来源是正文文件的 inode、大小、修改时间、拆到的位置（blen）和开头一段的指纹（拆的那一刻记的，见 _head），
# 结果是 (会话记录的 inode, blen, 气泡, 真人说的话)。重启后整批读回、整批核对，对得上的放进 _bodies、_evc，
# 之后照原来的路比索引状态里的 inode 和 blen、只往后接着拆，所以和从头拆的一样；对不上的照旧从头拆。
# 版本是本文件加回忆的 sessions.py 整个文件（索引的写法、气泡怎么认都在那里），改了整种作废，重启前预写（prewarm_cache.py）重新存好。
# 最近 KEEP 秒没改过、已经存下的会话（窗口外）从内存里丢掉，窗口更长的当场算再用到时从盘上读回
SAVE_SECS = 300
_disk = {"store": None}
_dirty: set = set()      # 拆过新内容、还没存的索引正文文件
_restored: set = set()   # 已经试过从盘上读回的（成了、对不上、没存过），不再读第二遍
_saved_at = [0.0]


def enable_disk(data):
    """查看器启动时、重启前预写时调：拆好的存在数据目录的 screen_cache 里，浏览器实测每天的结果存在 screen_days 里（screenclock.enable_disk）"""
    from core import calls   # 存盘目录的认领同调用表（calls.claim）：预写的新代码认领以后，旧实例不再往里写
    with open(__file__, "rb") as a, open(sessions.__file__, "rb") as b:
        ver = diskcache.digest(a.read() + b.read())
    folder = os.path.join(str(data), "screen_cache")
    os.makedirs(folder, mode=0o700, exist_ok=True)
    os.chmod(folder, 0o700)   # 存的有会话里真人说的话的开头，同回忆索引只给本用户
    calls.claim(folder, ver)
    for name in os.listdir(folder):   # 上次写到一半就退出留下的临时文件
        if name.endswith(".tmp"):
            try:
                os.remove(os.path.join(folder, name))
            except OSError:
                pass
    _disk["store"] = diskcache.Store(folder, "屏幕时间", ver, local=True)
    screenclock.enable_disk(data)


def _prefetch(files, st, d):
    """这一趟要用的会话里还没在内存里的，从存盘整批读回、整批核对，在锁外备好，最后拿一次 _lock 放进去（别处已经拆了的不放）"""
    store = _disk["store"]
    if store is None:
        return
    todo = []
    for f in files:
        if str(f[2]) in st:
            path = str(sessions._body_file(d, f[2]))
            if path not in _bodies and path not in _restored:
                todo.append(path)
    if not todo:
        return
    got = store.get([(p, "") for p in todo])
    ok = store.check([(k, src, val) for k, (src, val) in got.items()])
    with _lock:
        _restored.update(todo)
        for (path, _), src, (ino, blen, bub, ev), _how in ok:
            if path in _bodies:
                continue
            _bodies[path] = (ino, blen, bub)
            _evc[path] = (ino, blen, ev)
            _head[path] = (src["head_len"], src["head"])


def _forget(files, d):
    """窗口外（最近 KEEP 秒没改过）的会话拆好的从内存里丢掉；还没存的不丢"""
    if _disk["store"] is None:
        return
    keep = {str(sessions._body_file(d, f[2])) for f in files}
    with _lock:
        for path in [p for p in _bodies if p not in keep and p not in _dirty]:
            _bodies.pop(path, None)
            _evc.pop(path, None)
            _head.pop(path, None)
            _restored.discard(path)


def save_dirty() -> int:
    """拆过新内容的会话写进存盘，返回写了几个；浏览器实测每天的结果一起存（screenclock.save_dirty）。后台每 SAVE_SECS 秒、关服务时、预写时调"""
    from core import calls
    store = _disk["store"]
    if store is None:
        return 0
    _saved_at[0] = time.monotonic()
    try:
        screenclock.save_dirty()
    except OSError as e:
        print(f"屏幕时间实测存盘没写成（下一趟再试）：{e}", flush=True)
    if not calls.still_mine(store.folder, store.version):
        return 0
    with _lock:
        todo = [(p, _bodies[p], _evc.get(p), _head.get(p)) for p in _dirty if p in _bodies]
        _dirty.clear()
    items, drop = {}, []
    for path, (ino, blen, bub), ev, head in todo:
        if ev is None or ev[:2] != (ino, blen) or head is None or not blen:
            continue
        src = store.local_source(path, blen, head[0])
        if src is None or src["head"] != head[1]:   # 拆完以后正文被重写过（索引重建）：这份不存，存过的也去掉，重启后照旧从头拆
            drop.append((path, ""))
            continue
        items[(path, "")] = (src, (ino, blen, bub, ev[2]))
    try:
        store.put(items, drop)
    except OSError as e:
        print(f"屏幕时间存盘没写成（{len(items)} 个会话，下一趟再试）：{e}", flush=True)
        with _lock:
            _dirty.update(p for p, *_ in todo)
        return 0
    return len(items)


def _rows(files, st, d) -> list[tuple]:
    """每个会话一行 (会话编号, 修改时间, 索引补到最新没有, 真人说的话或 None)，先后同 files。调用方拿着 _lock"""
    out = []
    for root, sid, p, size, mtime, env in files:
        rec = st.get(str(p))
        out.append((sid, mtime, bool(rec) and rec.get("off") == size, _events_of(d, p, rec) if rec else None))
    return out


def segments(evs, T, p1, C, W, R) -> list[list[float]]:
    """规则本身：每句话盖住 [打字开始, 发出那一分钟末或读完回复]，空档不超过 T 分钟的并成一段。单位都是分钟"""
    seg = []
    for t, n, r in evs:
        a = t - min(C, p1 * n / 60)
        b = r + 1 + R if r is not None and r - t <= W else t + 1
        seg.append((a, max(b, t + 1)))
    seg.sort()
    out: list[list[float]] = []
    for a, b in seg:
        if out and a - out[-1][1] <= T:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return out


def _tally(since: float, rows) -> dict:
    """按窗口挑会话和话、同一个人的几个会话先合在一起去重，再套规则。rows 见 _rows"""
    since_min = since / 60 - MARGIN
    lo = since - MARGIN * 60
    best: dict[str, dict] = defaultdict(dict)   # 会话归属的用户 → {(分钟, 开头): (字数, 回复)}
    unread = 0
    for sid, mtime, ok, evs in rows:
        if mtime < lo:
            continue
        if not ok:
            unread += 1   # 索引还没补到最新（别的回忆正占着、或者那一趟的时间用完了），照实报
            if evs is None:
                continue
        owner = users.owner_of(sid) or ""
        mine = best[owner]
        for t, x, n, r in evs:
            if t < since_min:
                continue
            old = mine.get((t, x))
            if old is None or (r is not None and (old[1] is None or r < old[1])):
                mine[(t, x)] = (n, r)
    segs = {}
    for owner, evs in best.items():
        s = segments([(t, n, r) for (t, x), (n, r) in evs.items()], **RULE)   # segments 自己排序；回复可能是 None，这里排会报错
        segs[owner] = [[a * 60, b * 60] for a, b in s]
    return {"segs": segs, "unread": unread}


def by_owner(since: float) -> dict:
    """since（秒）以后每个用户在看的时段：{"segs": {用户: [[开始, 结束] 秒]}, "unread": 没读完的会话数}。
    有后台补好的一份就从它算（不读文件、不补索引），没有照原来的路当场算"""
    global _last_read
    _last_read = time.monotonic()
    _ensure_thread()
    p = _pub
    if p is None or time.monotonic() - p.mono > STALE or since - MARGIN * 60 < p.lo:
        _wake.set()
        return _by_owner_now(since)
    if time.monotonic() - p.mono > SCREEN_SECS:
        _wake.set()   # 没人看的那段隔得久，有人来了马上补一趟，下一次就是新的
    return _tally(since, p.rows)


def _by_owner_now(since: float) -> dict:
    """原来的路：清点、当场补索引（最多 INDEX_BUDGET 秒）、当场拆"""
    files = [f for f in sessions._all_mains() if f[4] >= since - MARGIN * 60]
    st, _ = sessions._update_index(None, files, time.time() + INDEX_BUDGET)
    d = sessions._index_dir()
    _prefetch(files, st, d)
    with _lock:
        rows = _rows(files, st, d)
    return _tally(since, rows)


def _snapshot():
    """统一汇总最近一趟的清点够新就用它（同一套根目录，users.all_sessions_snapshot），不然自己清点"""
    from ledger import agg
    st = agg.ready_state()
    if st is not None and time.monotonic() - st.mono < AGG_FRESH:
        return st.snap
    return users.all_sessions_snapshot()


def refresh() -> _Pub:
    """后台一趟：清点、补索引、拆好，发布。测试也直接调它"""
    global _pub
    t0 = time.time()
    lo = t0 - KEEP - MARGIN * 60
    files = list(sessions._all_mains(_snapshot(), since=lo))
    st, pending = sessions._update_index(None, files, time.time() + INDEX_BUDGET)
    d = sessions._index_dir()
    _prefetch(files, st, d)
    with _lock:
        rows = _rows(files, st, d)
    _forget(files, d)
    p = _Pub()
    p.rows, p.lo, p.at, p.pending = rows, lo, t0, pending
    p.took = time.time() - t0
    p.mono = time.monotonic()
    _pub = p
    if p.took > 5:
        print(f"屏幕时间：后台补一趟 {p.took:.1f} 秒，{len(rows)} 个会话，还没补完 {pending if pending is not None else '（回忆正占着索引）'}", flush=True)
    # 浏览器实测那一半（screenclock.window）每天的结果按前后几天的文件大小缓存在它自己那里：第一趟顺手把整个窗口算一遍，
    # 重启后第一次打开用量页、余额看板不用把一个月的原始事件现读一遍；以后每趟只算最近一天，今天的文件由后台接着往下读。
    # 每天的结果也存盘（screenclock「存盘」），重启后第一趟只有文件变了的那几天要重算
    try:
        screenclock.window(t0 - (KEEP if _warm[0] else 86400), time.time())
        _warm[0] = False
    except Exception as e:   # 接口那边照常自己算、照常报错，这里只记一笔
        print(f"屏幕时间：后台预读浏览器实测出错：{e!r}", flush=True)
    return p


def _wait_agg():
    """第一趟要把一个月的浏览器实测原始事件整个预读一遍（refresh 里的 screenclock.window），刚起来时它和统一汇总第一趟、
    第一次打开全部会话（每个会话的花费都要重拆）抢全局锁，冷启动时它能占到两成。
    所以等统一汇总第一份发布了再开始，最多等 FIRST_WAIT 秒（没人打开页面、汇总没起来时不一直等）。
    这期间有人要屏幕时间照原来的路当场算（view 里），算出来的一样，只是后台那份晚一点才有"""
    from ledger import agg
    t = time.monotonic()
    while agg.BACKGROUND and agg.ENABLED and agg.ready_state() is None and time.monotonic() - t < FIRST_WAIT:
        time.sleep(1)


def _loop():
    _wake.wait(START_DELAY)
    _wait_agg()
    while True:
        _wake.clear()
        try:
            refresh()
        except Exception as e:   # 下一趟再试；这期间读的人拿上一份，太旧了照原来的路算
            print(f"屏幕时间后台补索引出错：{e!r}", flush=True)
        if _disk["store"] is not None and time.monotonic() - _saved_at[0] > SAVE_SECS:
            try:
                save_dirty()
            except Exception as e:
                print(f"屏幕时间存盘出错：{e!r}", flush=True)
        p = _pub
        busy = time.monotonic() - _last_read < IDLE
        gap = max(SCREEN_SECS, 4 * p.took) if busy and p is not None else (SCREEN_SECS if busy else IDLE_SECS)
        _wake.wait(gap)


def _ensure_thread():
    global _thread
    if _thread is not None or not BACKGROUND:
        return
    with _thread_lock:
        if _thread is None:
            _thread = threading.Thread(target=_loop, name="screen-est", daemon=True)
            _thread.start()


def ready() -> _Pub | None:
    """测试用：后台最近发布的一份（不看新旧）"""
    return _pub


def series(segs: list, t0: float, n: int, step: float) -> list[float]:
    """按 step 秒分桶，每桶有多少分钟在看"""
    s = [0.0] * n
    for a, b in segs:
        for k in range(max(0, int((a - t0) // step)), min(n - 1, int((b - t0) // step)) + 1):
            lo = t0 + k * step
            s[k] += max(0.0, min(b, lo + step) - max(a, lo)) / 60
    return s


def clock(segs: list, t0: float, t1: float) -> list[float]:
    """t0 到 t1 之间，按一天里的钟点（本地时间）叠起来，每个钟点一共多少分钟"""
    h = [0.0] * 24
    for a, b in segs:
        x, b = max(a, t0), min(b, t1)
        while x < b:
            lt = time.localtime(x)
            e = min(b, x - lt.tm_min * 60 - lt.tm_sec - (x % 1) + 3600)
            h[lt.tm_hour] += (e - x) / 60
            x = e
    return h


if BACKGROUND:
    _ensure_thread()   # 查看器一起来就开始（先等 START_DELAY），重启后头一个打开用量页、余额看板的人不用当场补
