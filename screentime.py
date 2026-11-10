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
只有查看器本身（python server.py，复现实例也是）开这个线程；分析脚本、测试导入时不开，照原来的路算。"""
import json
import os
import sys
import threading
import time
from collections import defaultdict
from datetime import datetime

import sessions
import users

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
START_DELAY = 20     # 查看器起来以后先等这么久再补第一趟（等它启动完）；这期间有人要屏幕时间就马上开始，那一次照原来的路算
AGG_FRESH = 10       # 统一汇总的清点这么新就拿来用，不另清点
# 同 agg.BACKGROUND：只有查看器本身开后台线程；环境变量 CC_SCREEN_BACKGROUND=0 也关掉（新旧比对时用）
BACKGROUND = sys.argv[0].rsplit("/", 1)[-1] == "server.py" and os.environ.get("CC_SCREEN_BACKGROUND", "1") != "0"

_lock = threading.Lock()
_bodies: dict[str, tuple] = {}   # 索引正文文件 → (会话记录的 inode, 读到的字节数, 气泡)
_evc: dict[str, tuple] = {}      # 索引正文文件 → (会话记录的 inode, 读到的字节数, _events 的结果)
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
    return ev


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
    with _lock:
        rows = _rows(files, st, d)
    return _tally(since, rows)


def _snapshot():
    """统一汇总最近一趟的清点够新就用它（同一套根目录，users.all_sessions_snapshot），不然自己清点"""
    import agg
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
    with _lock:
        rows = _rows(files, st, d)
    p = _Pub()
    p.rows, p.lo, p.at, p.pending = rows, lo, t0, pending
    p.took = time.time() - t0
    p.mono = time.monotonic()
    _pub = p
    if p.took > 5:
        print(f"屏幕时间：后台补一趟 {p.took:.1f} 秒，{len(rows)} 个会话，还没补完 {pending if pending is not None else '（回忆正占着索引）'}", flush=True)
    # 浏览器实测那一半（screenclock.window）每天的结果按前后几天的文件大小缓存在它自己那里：第一趟顺手把整个窗口算一遍，
    # 重启后第一次打开用量页、余额看板不用把一个月的原始事件现读一遍；以后每趟只算最近一天，今天的文件由后台接着往下读
    try:
        import screenclock
        screenclock.window(t0 - (KEEP if _warm[0] else 86400), time.time())
        _warm[0] = False
    except Exception as e:   # 接口那边照常自己算、照常报错，这里只记一笔
        print(f"屏幕时间：后台预读浏览器实测出错：{e!r}", flush=True)
    return p


def _loop():
    _wake.wait(START_DELAY)
    while True:
        _wake.clear()
        try:
            refresh()
        except Exception as e:   # 下一趟再试；这期间读的人拿上一份，太旧了照原来的路算
            print(f"屏幕时间后台补索引出错：{e!r}", flush=True)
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
