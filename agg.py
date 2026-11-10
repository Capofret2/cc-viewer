"""统一增量汇总（README「统一增量汇总」）：每个会话按依据存一份算好的账，后台一趟趟只重算变了的会话，
账本、余额看板、用户表、用量页、余额曲线、全部会话卡片的花费都从这里读，不再每次请求把一万多个会话逐个拼路径、查大小、按单价现算。

一份汇总（State）是一次清点（calls.snapshot）那一刻的样子：
- 每个会话一条（Rec）。依据和 users._spent_key 是同一套：会话和子代理各文件的大小（直接拿清点里的字符串路径比，不构造 Path）、
  调用记录里记在它名下的条数、分给预定或记下特惠免了几成的次数（reserve.settled_n）、回环记录的版本（api_usage）、
  平台实扣的版本（platform_costs.version_of，只有这个会话的实扣变了才变）。
  结果是 users._split_rows 拆好的调用和合计、users._cost_of_spending 的四个数，再加上逐次调用按收钱单价的全价、照常扣的钱（同 stats._charge）
  和「回复编号 → 照常扣的钱」（号主收入用，同 users._taken）。都是原来那几个函数算的，所以和以前逐个会话现算一样。
- 全局依据（调用索引的代次和开始记调用的时刻、自动特惠的版本、限量号名单、收钱用的单价表）变了，整份重算。
- 文件大小按「实际读到的位置」认，同 calls.file_sizes：清点时的大小和调用表已经读到的位置（calls.read_pos）里大的那个，
  calls.file_calls 给了大小就只读到这里，所以依据和内容是同一个位置。

谁来算：后台线程「ledger-agg」每 AGG_SECS 秒刷新一趟（最近 IDLE 秒有人读才刷）：一趟清点，先和上一次清点比出文件变了的会话（_changed），
没变的只看 _basis，不再逐个拼文件清单；变了的和上一份比依据，只重算真的变了的。每 FULL_EVERY 趟完整走一遍，顺便核对增量有没有漏（漏了记日志）。
接口线程只读发布出来的那份（view），不等它；那份太旧（后台卡住、刚启动第一份还没算完）或者全局依据已经变了，就当没有，
读的人照旧走原来逐个会话现算的路（users、stats 里原来的写法都留着）。
带着自己那次清点的读者（全部会话的卡片、现清点的账本）逐条核对依据（fresh），对不上的那几个会话照原来的路当场算，结果和以前一样新；
不带清点的（余额、余额看板、用户表、用量页、余额曲线）直接用这一份，最多晚 AGG_SECS 秒加一趟刷新的工夫（以前共用清点是 5 秒）。
按人、按号、按小时的累加在读的时候做，顺序和原来逐个会话加的一样（浮点一位不差）：一个人几千个会话加一遍是毫秒级。
State 里只有普通的数据（元组、字典、列表），刷新只读模块级的输入（调用索引、会话登记、预定、平台实扣），以后整块挪到单独进程（第 7 项）时换成从那边取结果就行。
"""
import os
import sys
import threading
import time

import api_calls
import api_usage
import calls
import platform_costs
import rates
import reserve

AGG_SECS = 3      # 后台每隔几秒刷新一趟；上一趟花得久就隔它的两倍（会话多了一趟要几秒时，后台最多占一个核的三分之一）
IDLE = 300        # 这么久没人读就不再刷新（再有人读时那份已经太旧，先照原来的路算，同时叫醒后台）
STALE = 30        # 发布的那份超过这么久没刷新就当没有
# 只有查看器本身（python server.py，复现实例也这样起）才开后台线程；分析脚本、测试导入 users 时不开，没有汇总就照原来的路算，要用自己调 refresh
# 环境变量 CC_AGG_BACKGROUND=0 也关掉（复现实例里做「缓存的 vs 清空重算的」核对时，后台线程会在两次之间把正在写的会话读得更远，两次本来就该不一样）
BACKGROUND = sys.argv[0].rsplit("/", 1)[-1] == "server.py" and os.environ.get("CC_AGG_BACKGROUND", "1") != "0"
ENABLED = True     # 关掉就一律照原来的路算（新旧比对用）
MISS = object()    # lookup 的结果：这份汇总里查不了，照原来的路
INCREMENTAL = True # 关掉就每趟逐个会话拼文件清单（新旧比对用）
FULL_EVERY = 200   # 每隔这么多趟完整走一遍，核对增量有没有漏
_trips = [0]

_state = None
_refresh_lock = threading.Lock()
_wake = threading.Event()
_last_read = 0.0
_thread = None
_thread_lock = threading.Lock()
_said: dict = {}   # 同一句出错只记一次：会话 → 原文
_pin = threading.local()   # pinned()：这个线程这次请求钉住的那份（见 view）


class Rec:
    """一个会话的一条。files：((路径, 大小), …)，同 calls.file_sizes（主会话在前、子代理按文件名排，大小是清点大小和已读位置里大的）；
    basis：(条数, 分给预定的次数, 回环版本, 平台实扣版本)；
    mtime：各文件修改时间最晚的（touched_since 用）；rows、total：users._split_rows 的两样；cost：四个数，算不出来是 None；
    full、charge：逐次调用的全价、照常扣的钱（点，收钱单价），算不出来的那一条是那个异常；took：回复编号 → 照常扣的钱，有算不出来的是 None"""
    __slots__ = ("sid", "files", "basis", "mtime", "rows", "total", "cost", "full", "charge", "took")


class State:
    """一次刷新的结果。roots：[(根目录字符串, 运行身份, 会话编号 → 这一条的键)]，会话的先后同清点（users._main_files 的先后）；
    recs：键 (主会话路径, 运行身份) → Rec，键和 users._spent 一样；snap：这次清点；
    api：外部接口的会话（api_usage.external_sessions）会话编号 → Rec，没有文件，依据同样是 _basis，结果是 users.api_rows 拆好的"""
    __slots__ = ("mono", "at", "glob", "table", "recs", "roots", "snap", "took", "built", "api", "over")


def _glob():
    import users
    idx = api_calls.INDEX
    return (idx.gen, idx.start, reserve.promo_version(), tuple(sorted(users.PAID)),
            tuple(sorted((users.PAID_SINCE or {}).items())))


def _basis(sid):
    """调用前先 api_usage.STORE.refresh() 一次（不在这里每个会话都去看文件）"""
    return (len(api_calls.INDEX.by_sid.get(sid, ())), reserve.settled_n.get(sid, 0),
            api_usage.STORE.versions.get(sid, 0), platform_costs.version_of(sid))


def _files(snap, s):
    """清点里这个主会话的文件和大小、最晚的修改时间，同 calls.file_sizes 和 users.touched_since，只是不构造 Path"""
    st = snap.stats.get(s)
    if st is None:
        return None, None
    pos = calls.read_pos
    folder = s[:-6]   # 去掉 .jsonl，同 Path.with_suffix("")
    names = snap.subs.get(folder)
    if not names:
        return ((s, max(st[0], pos(s))),), st[1]
    files, m = [(s, max(st[0], pos(s)))], st[1]
    for n in sorted(names):   # 同一个目录里的 Path 排序就是按文件名排
        p = folder + "/subagents/" + n
        x = snap.stats[p]
        files.append((p, max(x[0], pos(p))))
        if x[1] > m:
            m = x[1]
    return tuple(files), m


def _same(rec, files):
    return rec.files == files


def _over(stats):
    """调用表已经读过清点大小的文件 → 读到的位置：_files 里的大小是这两个里大的那个，所以它变了文件清单也跟着变"""
    zero = (0,)
    return {s: h[1]["off"] for s, h in list(calls._by_str.items()) if h[1]["off"] > stats.get(s, zero)[0]}


def _main_of(p):
    head, sep, _ = p.rpartition("/subagents/")
    return head + ".jsonl" if sep else p


def _changed(snap, old, over):
    """和上一趟比，文件变了（大小、修改时间、新增、消失、已读位置）的主会话路径；没有上一趟可比是 None"""
    if old is None:
        return None
    new, was, had = snap.stats, old.snap.stats, old.over
    hit = [k for k, v in new.items() if was.get(k) != v]
    hit.extend(was.keys() - new.keys())
    hit.extend(k for k, v in over.items() if had.get(k) != v)
    hit.extend(had.keys() - over.keys())
    return {_main_of(p) for p in hit}


def _price(rec, table):
    """逐次调用的全价（stats._window_calls）和照常扣的钱（stats._charge、users._taken），同样的单价、同样的算法"""
    full, charge, bad = [], [], False
    for r in rec.rows:
        try:
            full.append(rates.cost(table, r[1]))
        except ValueError as e:
            full.append(e)
        try:
            charge.append(rates.cost(table, r[2]) - (rates.cost(table, r[3]) if r[3] else 0.0) if r[2] else 0.0)
        except ValueError as e:
            charge.append(e)
            bad = True
    rec.full, rec.charge = full, charge
    rec.took = None if bad else {r[5]: ch for r, ch in zip(rec.rows, charge)}


def _build_api(sid, basis, table):
    """外部接口的会话：没有会话文件，调用全在 api_usage 里；拆法同 users.api_rows（账本、号主收入、用量页原来每次都现拆、现定价）"""
    import users
    rec = Rec()
    rec.sid, rec.basis, rec.files, rec.mtime = sid, basis, (), None
    rec.rows = users.api_rows(sid)
    rec.total = users._sum_rows(rec.rows)
    try:
        rec.cost = users._cost_of_spending(rec.total, table)
    except ValueError:
        rec.cost = None
    _price(rec, table)
    return rec


def _build(root, rel, sid, files, mtime, basis, table, snap):
    import users
    path = root / rel
    rec = Rec()
    rec.sid, rec.mtime, rec.basis = sid, mtime, basis
    # 依据先取再拆，同 users._split_rows：拆的时候别处读得更远了，记下的就比内容旧，下一趟对不上、再算一遍
    rec.files = tuple((str(p), size) for p, size in calls.file_sizes(path, snap))
    rec.rows, rec.total = users._split_rows(path, snap)
    try:
        rec.cost = users._cost_of_spending(rec.total, table)
    except ValueError:
        rec.cost = None   # 照原来的路算会照原样报错
    _price(rec, table)
    return rec


def refresh(snap=None):
    """刷新一趟：一次清点（或者用给的），只重算依据变了的会话，发布新的一份。同时只有一趟"""
    global _state
    with _refresh_lock:
        st = _refresh(snap)
        _state = st
        return st


def _refresh(snap):
    import isolation
    import users
    t0 = time.time()
    if snap is None:
        snap = users.all_sessions_snapshot()
        reserve.note_listing(snap, t0)   # 预测拦截找会话文件用这份清单，不用另外重列工作区
    users.refresh_calls()
    api_usage.STORE.refresh()
    table = rates.load(price=True)
    glob = _glob()
    old = _state
    prev = old.recs if old is not None and old.glob == glob and old.table == table else {}
    over = _over(snap.stats)
    changed = _changed(snap, old, over)
    _trips[0] += 1
    walk = not INCREMENTAL or changed is None or _trips[0] % FULL_EVERY == 0
    missed = []
    recs, roots, built = {}, [], 0
    for root in isolation.roots(internal=True):
        rs = str(root)
        mains = snap.mains.get(rs)
        if mains is None:
            continue   # 没清点成的根目录：读的人照原来的路一个个问
        run_as = getattr(root, "run_as", None)
        base = rs.rstrip("/") + "/"
        ids = {}
        for sid, rel in mains.items():
            s = base + rel
            key = (s, run_as)
            rec = prev.get(key)
            if not walk and rec is not None and s not in changed and rec.basis == _basis(sid):
                ids[sid] = key   # 文件和依据都没变：不用拼文件清单
                recs[key] = rec
                continue
            files, mtime = _files(snap, s)
            if files is None:
                continue
            ids[sid] = key
            basis = _basis(sid)
            if (walk and INCREMENTAL and changed is not None and rec is not None and s not in changed
                    and rec.basis == basis and (rec.files != files or rec.mtime != mtime)):
                missed.append(s)
            if rec is not None and rec.basis == basis and _same(rec, files):
                if rec.files != files or rec.mtime != mtime:
                    nr = Rec()   # 已经发布的那份不改，换一条新的（结果照用）
                    for f in Rec.__slots__:
                        setattr(nr, f, getattr(rec, f))
                    nr.files, nr.mtime = files, mtime
                    rec = nr
                recs[key] = rec
                continue
            try:
                recs[key] = _build(root, rel, sid, files, mtime, basis, table, snap)
                _said.pop(sid, None)
            except Exception as e:   # 这一个会话照原来的路算（会照原样报错），别的照常
                if _said.get(sid) != repr(e):
                    _said[sid] = repr(e)
                    print(f"统一汇总：会话 {sid} 没算出来，读的时候照原来的路算：{e!r}", flush=True)
            built += 1
        roots.append((rs, run_as, ids))
    api, prev_api = {}, old.api if prev else {}
    for sid in api_usage.external_sessions():
        basis = _basis(sid)
        rec = prev_api.get(sid)
        if rec is None or rec.basis != basis:
            try:
                rec = _build_api(sid, basis, table)
                _said.pop(sid, None)
            except Exception as e:
                if _said.get(sid) != repr(e):
                    _said[sid] = repr(e)
                    print(f"统一汇总：外部接口会话 {sid} 没算出来，读的时候照原来的路算：{e!r}", flush=True)
                continue
            finally:
                built += 1
        api[sid] = rec
    st = State()
    st.api = api
    st.mono, st.at, st.glob, st.table, st.recs, st.roots, st.snap = time.monotonic(), t0, glob, table, recs, roots, snap
    st.over = over
    if missed:   # 这几个会话这一趟已经按完整的路算对了，只是说明增量比对有漏洞，要查
        print(f"统一汇总：增量比对漏了 {len(missed)} 个会话，比如 {missed[0]}", flush=True)
    st.took, st.built = time.time() - t0, built
    if st.took > 5:
        print(f"统一汇总：刷新一趟 {st.took:.1f} 秒，重算了 {built} 个会话（共 {len(recs)} 个）", flush=True)
    return st


def _loop():
    while True:
        st = _state
        _wake.wait(max(AGG_SECS, 2 * st.took) if st is not None else AGG_SECS)
        _wake.clear()
        if time.monotonic() - _last_read > IDLE:
            continue
        try:
            refresh()
        except Exception as e:   # 下一趟再试；这期间读的人照原来的路算
            print(f"统一汇总刷新出错：{e!r}", flush=True)
            time.sleep(AGG_SECS)


def _ensure_thread():
    global _thread
    if _thread is not None or not BACKGROUND:
        return
    with _thread_lock:
        if _thread is None:
            # 线程名以 ledger 开头：users._heavy 见到它就当场自己算，不再交给算账线程池排队
            _thread = threading.Thread(target=_loop, name="ledger-agg", daemon=True)
            _thread.start()


def view():
    """发布出来的那份汇总；没有、太旧、全局依据已经变了就是 None（读的人照原来逐个会话现算的路）。顺带让后台知道有人在读"""
    global _last_read
    pin = getattr(_pin, "st", MISS)
    if pin is not MISS:
        return pin
    if not ENABLED:
        return None
    _last_read = time.monotonic()
    _ensure_thread()
    st = _state
    if st is None or time.monotonic() - st.mono > STALE:
        _wake.set()
        return None
    if st.table != rates.load(price=True) or st.glob != _glob():
        _wake.set()
        return None
    return st


class pinned:
    """一次请求里用同一份汇总：with agg.pinned(): 里这个线程的 view() 都直接给进来时取的那份（可能是 None，那就都照原来的路）。
    全部会话一次要给几千张卡片（连同派出去的任务）算花费，每张都调 view()，每次都重新核一遍全局依据和单价表（排序限量号名单、比单价表），
    一次请求光这一项就占三成；钉住以后只核一次，各张卡片还是照样逐条核对依据（fresh），对不上的照原来的路当场算，所以结果不变，
    只是这次请求里不会半路换成后台刚发布的那份（那份对这次的清点给的也是同样的数）"""
    def __enter__(self):
        self.prev = getattr(_pin, "st", MISS)
        if self.prev is not MISS:   # 套在里面的照外面那份
            return self.prev
        _pin.st = view()
        return _pin.st

    def __exit__(self, *exc):
        if self.prev is MISS:
            del _pin.st
        return False


def ready_state():
    """测试用：只要有一份就给（不看新旧）"""
    return _state


def lookup(st, sid, snap=None):
    """按会话编号找这一条，找法同 calls.find_in（按会话登记的环境找根目录）：Rec；None 是那个根目录清点了、里面没有（找不到）；
    MISS 是这份汇总里查不了（根目录没清点成、这个会话没算出来、给了清点而依据对不上），照原来的路。
    给了别的 snap 就按它找文件、核对依据（调用前先 api_usage.STORE.refresh()）；不给或给的就是这份汇总自己的清点，不核对。isolation.for_sid 的异常照样抛"""
    import isolation
    env = isolation.for_sid(sid)
    root = env.projects if env else calls.PROJECTS
    rs = str(root)
    mains = (snap if snap is not None else st.snap).mains.get(rs)
    if mains is None:
        return MISS
    rel = mains.get(sid)
    if rel is None:
        return None
    s = rs.rstrip("/") + "/" + rel
    rec = st.recs.get((s, getattr(root, "run_as", None)))
    if rec is None or (snap is not None and snap is not st.snap and not fresh(rec, snap, s, sid)):
        return MISS
    return rec


def api_rec(st, sid):
    """外部接口会话的那一条，依据和此刻对得上才给（没有清点可比，回环记录、调用记录、预定、实扣的版本都现看），不然 None 照原来的路"""
    rec = st.api.get(sid)
    if rec is None:
        return None
    _store_refresh()
    return rec if rec.basis == _basis(sid) else None


def fresh(rec, snap, s, sid):
    files, _ = _files(snap, s)
    return files is not None and _same(rec, files) and rec.basis == _basis(sid)


_store_seen = [0.0]


def _store_refresh():
    """全部会话一次要核对几千张卡片，回环记录看一眼文件最多半秒一次"""
    now = time.monotonic()
    if now - _store_seen[0] > 0.5:
        api_usage.STORE.refresh()
        _store_seen[0] = now


def spending(path, since, snap):
    """users.spending 带着清点时的快路：这份汇总里有这个会话、依据和清点对得上，就从它给（格式、算法同 users.spending）；
    不然 None，照原来的路算"""
    st = view()
    if st is None:
        return None
    s = str(path)
    rec = st.recs.get((s, getattr(path, "run_as", None)))
    if rec is None:
        return None
    files, mtime = _files(snap, s)
    _store_refresh()
    if files is None or not _same(rec, files) or rec.basis != _basis(rec.sid):
        return None
    import users
    if since is None:
        return dict(rec.total)
    if mtime < since:   # 同 touched_since：这段时间文件没写过
        return users._sum_rows([])
    return users._sum_rows([r for r in rec.rows if r[0] is not None and r[0] >= since])


def main_recs(st, root):
    """这个根目录在这份汇总里的会话，先后同 users._main_files：[(会话编号, 键, Rec 或 None)]，键的第一项是主会话路径，
    Rec 是 None 的没算出来（照原来的路算这一个）；整个根目录这次没清点成是 None"""
    rs, ra = str(root), getattr(root, "run_as", None)
    for r in st.roots:
        if r[0] == rs and r[1] == ra:
            return [(sid, key, st.recs.get(key)) for sid, key in r[2].items()]
    return None


def path_of(root, key):
    """main_recs 给的键换回 Path（带着根目录的身份），照原来的路算那一个用"""
    return root / key[0][len(str(root).rstrip("/")) + 1:]


def pick(vals, i):
    """full、charge 里的一项；算不出来的那一条照原来的样子报错"""
    v = vals[i]
    if isinstance(v, Exception):
        raise v
    return v


if __name__ == "__main__":
    BACKGROUND = False
    t = time.time()
    s = refresh()
    print(f"冷建 {time.time() - t:.1f} 秒，{len(s.recs)} 个会话", file=sys.stderr)
