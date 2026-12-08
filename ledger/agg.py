"""统一增量汇总（README「统一增量汇总」）：每个会话按依据存一份算好的账，后台一趟趟只重算变了的会话，
账本、余额看板、用户表、用量页、余额曲线、全部会话卡片的花费都从这里读，不再每次请求把一万多个会话逐个拼路径、查大小、按单价现算。

一份汇总（State）是一次清点（calls.snapshot）那一刻的样子：
- 每个会话一条（Rec）。依据和 users._spent_key 是同一套：会话和子代理各文件的大小（直接拿清点里的字符串路径比，不构造 Path）、
  调用记录里记在它名下的条数、分给预定或记下特惠免了几成的次数（reserve.settled_n）、回环记录的版本（api_usage）、
  平台实扣的版本（platform_costs.version_of，只有这个会话的实扣变了才变）。
  结果是 users._split_rows 拆好的调用和合计、users._cost_of_spending 的四个数，再加上逐次调用按收钱单价的全价、照常扣的钱（同 stats._charge）
  和「回复编号 → 照常扣的钱」（号主收入用，同 users._taken）。都是原来那几个函数算的，所以和以前逐个会话现算一样。
- 全局依据（调用索引的代次和开始记调用的时刻、自动特惠的版本、限量号名单的版本、收钱用的单价表）变了，整份重算。
  限量号名单的版本只在名单变动波及已经有调用的号时才换（_paid_version），加一个还没用过的号不会让整份作废；
  单价表同样，只多了、改了还没有调用的号自己的价（热加 API 号）不算变（same_table）。
- 文件大小按「实际读到的位置」认，同 calls.file_sizes：清点时的大小和调用表已经读到的位置（calls.read_pos）里大的那个，
  calls.file_calls 给了大小就只读到这里，所以依据和内容是同一个位置。

谁来算：后台线程「ledger-agg」每 AGG_SECS 秒刷新一趟（最近 IDLE 秒有人读才刷）：一趟清点，先和上一次清点比出文件变了的会话（_changed），
没变的只看 _basis，不再逐个拼文件清单；变了的和上一份比依据，只重算真的变了的。增量的那几趟连没变的会话也不再逐个过：上一份整份拷过来，
只过文件变了、依据记下了变动、上一份里没有的会话（_increment）。每 FULL_EVERY 趟完整走一遍，顺便核对增量有没有漏（漏了记日志）。
接口线程只读发布出来的那份（view），不等它；还没有第一份、全局依据已经变了、或者后台没在正常地算（没人读停过、卡住了），就当没有，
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
from collections import deque

from core import api_calls
from ledger import api_usage
from core import calls
from ledger import platform_costs
from core import rates
from ledger import reserve
from private import isolation   # lookup 一次账本要调几万次，函数里 import 每次都要走一趟导入机制

AGG_SECS = 3      # 后台每隔几秒刷新一趟；上一趟花得久就隔它的两倍（会话多了一趟要几秒时，后台最多占一个核的三分之一）
IDLE = 300        # 这么久没人读就不再刷新（再有人读时那份已经太旧，先照原来的路算，同时叫醒后台）
STALE = 30        # 发布的那份超过这么久没刷新就叫醒后台；后台没在正常地算（没人读停过、卡住了、线程没了）才当没有（见 view）
STUCK = 300       # 后台这一趟这么久没有进展（_beat）就当卡住了
# 只有查看器本身（python server.py，复现实例也这样起）才开后台线程；分析脚本、测试导入 users 时不开，没有汇总就照原来的路算，要用自己调 refresh
# 环境变量 CC_AGG_BACKGROUND=0 也关掉（复现实例里做「缓存的 vs 清空重算的」核对时，后台线程会在两次之间把正在写的会话读得更远，两次本来就该不一样）
BACKGROUND = sys.argv[0].rsplit("/", 1)[-1] == "server.py" and os.environ.get("CC_AGG_BACKGROUND", "1") != "0"
ENABLED = True     # 关掉就一律照原来的路算（新旧比对用）
MISS = object()    # lookup 的结果：这份汇总里查不了，照原来的路
INCREMENTAL = True # 关掉就每趟逐个会话拼文件清单（新旧比对用）
TOUCHED_ONLY = True # 增量的那几趟只过可能变了的会话（_increment）；关掉就照旧逐个会话过一遍（新旧比对用，tests/check_agg_increment.py）
DISK = True        # 第一趟读回预写存下的那一份（spentdisk.agg_disk）；关掉就照常拆（新旧比对用）
MISS_SHOW = 60     # 第一趟没读回的会话日志里最多逐个列几个（各卡在哪一样依据上）
FULL_EVERY = 200   # 每隔这么多趟完整走一遍，核对增量有没有漏
_trips = [0]
CHANGE_KEEP = 2000   # 记最近这么多趟各自换了哪些会话（changed_since；每趟 3 秒起，约一个多小时）
_changes: deque = deque(maxlen=CHANGE_KEEP)   # (第几趟, 这一趟那一条换了的会话编号；整份重算是 None)
_memo: dict = {}   # (根目录字符串, 运行身份) → 上一趟这个根目录的 (ids, 清点里会话编号的先后, 对应的相对路径, ids 里没算出来的编号)，见 _increment

_state = None
_refresh_lock = threading.Lock()
_wake = threading.Event()
_last_read = 0.0
_beat = [0.0]          # 后台这一趟最近一次有进展的时刻（_refresh 开头和每算一个会话记一次），view 按它认后台卡没卡住
_idle_left = [None]    # 没人读、后台停下（IDLE）时手上那一份：再有人读时可能是很久以前的，新的一份发布以前照原来的路算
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
    __slots__ = ("mono", "at", "glob", "table", "recs", "roots", "snap", "took", "built", "api", "over", "trip", "reused")


def _glob():
    idx = api_calls.INDEX
    return (idx.gen, idx.start, reserve.promo_version(), _paid_version())


# 限量号名单（instance.PAID）和免费号改成限量号的时刻（PAID_SINCE）以前整份放在全局依据里：加一个号、下一个号，名单一变，
# 几万个会话的账就会整份作废、从头重算，重算期间每个页面都只能逐个会话现算。
# 名单其实只影响在变动的号上有过调用的会话（users._charge_rows 按每次调用的号看收不收钱、从哪一刻起收），新加的号还没有调用，谁的账都不变。
# 所以只在名单的变动波及已经有调用的号时才换代，同 reserve.promo_gen（_rebuild_auto）。以后才有调用的会话由调用索引记成变了（dirty_sids），照新名单算
_paid_lock = threading.Lock()   # 后台刷新和接口线程（view）都会来取
_paid_seen = {"key": None, "gen": 0}


def _paid_version() -> int:
    from ledger import users
    key = (frozenset(users.PAID), frozenset((users.PAID_SINCE or {}).items()))
    with _paid_lock:
        old = _paid_seen["key"]
        if key != old:
            if old is not None and _paid_hits(old, key):
                _paid_seen["gen"] += 1
            _paid_seen["key"] = key
        return _paid_seen["gen"]


def _paid_hits(old: tuple, new: tuple) -> bool:
    """名单从 old 变成 new 有没有波及已经发生的调用：收不收钱、从哪一刻起收变了的号里，有在调用索引里出现过的。
    名单从空变成不空或者反过来也算：记不清是哪个号的调用要看名单空不空（users._charge_rows）"""
    if bool(old[0]) != bool(new[0]):
        return True
    since_old, since_new = dict(old[1]), dict(new[1])
    moved = (old[0] ^ new[0]) | {a for a in since_old.keys() | since_new.keys() if since_old.get(a) != since_new.get(a)}
    by_acc = api_calls.INDEX.by_acc
    return any(by_acc.get(a) for a in moved)


# 收钱单价表以前也是整张比：热加一个 API 号（aws 这类每个号在单价表里各有一条）会清空单价表重建，新号的那几条一加表就不相等，
# 会导致全站会话的汇总与各处花费缓存整份作废、从头重算。
# 带号后缀的条目只给这个号自己的调用查价（rates._rate：带后缀的只在这个号的价里找，不带后缀的查法排除了带后缀的键），
# 所以两张表只在「还没有调用的号」的条目上不同，谁的账都不变，汇总和缓存照用；以后才有调用的会话依据（调用条数）本来就变，照新表算。
# 不带号后缀的条目、已经有调用的号的价变了，照旧整份重算（单价改了要不要只管以后，是账本的规矩，没动）
_table_lock = threading.Lock()
_table_seen = [None, None, True]   # 上一次比的两张表和结果：比对的人每次请求都来，表不变时是同两个对象，不用每次逐条比


def same_table(a, b) -> bool:
    """用 a 算出来的账拿 b 算是不是一样（见上面）。a、b 是 rates.load 给的单价表，可以是 None（还没有）"""
    if a is b:
        return True
    if a is None or b is None:
        return False
    with _table_lock:
        if _table_seen[0] is a and _table_seen[1] is b:
            return _table_seen[2]
    moved = (a.keys() ^ b.keys()) | {k for k in a.keys() & b.keys() if a[k] != b[k]}
    by_acc = api_calls.INDEX.by_acc
    same = True
    for k in moved:
        _, tag, acct = k.partition("@account=")
        if not tag or by_acc.get(acct):
            same = False
            break
    with _table_lock:
        _table_seen[:] = [a, b, same]
    return same


def _basis(sid):
    """调用前先 api_usage.STORE.refresh() 一次（不在这里每个会话都去看文件）"""
    return (len(api_calls.INDEX.by_sid.get(sid, ())), reserve.settled_n.get(sid, 0),
            api_usage.STORE.versions.get(sid, 0), platform_costs.version_of(sid))


# 依据（_basis）的四样里哪些会话变了：调用索引、预定、平台实扣各自记下（api_calls.INDEX / reserve / platform_costs 的 dirty_sids），
# 回环记录在私有模块里（开源版是替身），由这里每趟比它的 versions 认出来。增量的那几趟只核对这些会话的依据，不再每趟把几万个会话的依据都现取一遍。
# 取走的先并进 _dirty，这一趟发布了才清掉：中途出错的话下一趟照样核对它们
_dirty: set = set()
_seen = {"versions": None, "all_gen": None}   # 上一趟看到的回环版本表（拷贝）、平台实扣的 _all_gen


def _take_dirty() -> tuple[set, bool]:
    """取走这趟以前依据可能变了的会话；第二个是「全部都要核对」（第一趟、平台实扣整份变了）。要在读任何依据以前调：
    各处都是改完再记，取走以后才改的下一趟取到，不会漏"""
    for s in (api_calls.INDEX.dirty_sids, reserve.dirty_sids, platform_costs.dirty_sids):
        while s:
            _dirty.add(s.pop())
    if _seen["all_gen"] != platform_costs._all_gen:
        _seen["every"] = True
    _seen["all_gen"] = platform_costs._all_gen
    cur, was = dict(api_usage.STORE.versions), _seen["versions"]
    if was is None:
        _seen["every"] = True
    else:
        _dirty.update(k for k, v in cur.items() if was.get(k) != v)
        _dirty.update(was.keys() - cur.keys())
    _seen["versions"] = cur
    return _dirty, bool(_seen.get("every"))


def _dirty_done(taken: set):
    """这一趟发布了：取走的那些核对过了。发布以后又并进来的留着"""
    _dirty.difference_update(taken)
    _seen["every"] = False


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


def _memo_of(ids, mains, recs, missing=None):
    """记下这一趟这个根目录的会话清单，下一趟 _increment 比出清单没变就整份沿用 ids：清点里会话编号、相对路径的先后
    （自己拷一份，别处改了那份清点也不影响这里）和 ids 里没算出来（recs 里没有）的编号（给了 missing 就用它，不给现数一遍）。
    ids 比清点里的少（_files 查不到，按清点的来历不会有）就不记，下一趟照清单重排"""
    if len(ids) != len(mains):
        return None
    if missing is None:
        missing = [sid for sid, key in ids.items() if key not in recs]
    return ids, tuple(mains), tuple(mains.values()), frozenset(missing)


def _increment(snap, old, prev, changed, taken, table):
    """增量的那几趟（不完整走、不全部核对、上一份接得上）只过可能变了的会话，结果和 _refresh 里逐个会话过一遍的一样。
    逐个过的时候，上一份里有、文件没变（不在 changed 里）、依据没记下变动（不在 taken 里）的会话原样沿用上一份那一条；
    这里把上一份整份拷过来，只过 changed、taken 里的和上一份里没有的（新出现的、上一趟没算出来的），过的写法和逐个过的一样。
    会话几万个时，每 3 秒一趟逐个遍历会在全局锁里持续消耗可观的 CPU 时间。
    各根目录会话的先后（ids）要和清点一样（读的人照它的先后加，浮点一位不差）：编号和相对路径的先后都和上一趟一样就沿用上一趟的 ids，
    变了（有会话新出现、删掉、挪了工作区）照清点重排，用集合比出增删了哪些；上一份里没有的根目录逐个过。
    返回 (recs, roots, built, reused, 这一条可能换了的键, 下一趟的 _memo)；同一个根目录列了两次这种说不清的情形返回 None，照逐个过一遍"""
    olds = {}
    for r in old.roots:
        if (r[0], r[1]) in olds:
            return None
        olds[(r[0], r[1])] = r[2]
    hit = {}   # 文件变了的主会话按根目录分：主会话是 根目录/工作区/编号.jsonl（子代理文件的变动 _changed 已经换成了它的主会话）
    for p in changed:
        d, _, name = p.rpartition("/")
        b, _, ws = d.rpartition("/")
        if name.endswith(".jsonl"):
            hit.setdefault(b + "/", []).append((name[:-len(".jsonl")], ws + "/" + name))
    plans, gone, seen = [], [], set()
    for root in isolation.roots(internal=True):
        rs = str(root)
        mains = snap.mains.get(rs)
        if mains is None:
            continue   # 没清点成的根目录逐个过时也跳过；上一份里它的会话下面一起去掉
        run_as = getattr(root, "run_as", None)
        if (rs, run_as) in seen:
            return None
        seen.add((rs, run_as))
        base = rs.rstrip("/") + "/"
        old_ids = olds.get((rs, run_as))
        if old_ids is None:
            plans.append((root, rs, run_as, base, mains, None, None, None))
            continue
        memo = _memo.get((rs, run_as))
        if memo is not None and memo[0] is not old_ids:
            memo = None   # 不是对着上一份记的（上一趟没发布、刚换上这段代码）
        if memo is not None and tuple(mains) == memo[1] and tuple(mains.values()) == memo[2]:
            ids, visit, keep = old_ids, set(memo[3]), memo
        else:
            stats = snap.stats
            ids = {sid: (s, run_as) for sid, rel in mains.items() if (s := base + rel) in stats}   # 同逐个过：_files 查不到的不列
            was, now = old_ids.items(), ids.items()
            gone.extend(key for _, key in was - now)
            visit = {sid for sid, _ in now - was}   # 新出现的、挪了地方的：上一份里没有这个键
            if memo is not None:
                visit.update(sid for sid in memo[3] if sid in ids)
            else:
                visit.update(sid for sid, key in ids.items() if key not in prev)
            keep = None
        for sid, rel in hit.get(base, ()):
            if sid in ids and mains.get(sid) == rel:
                visit.add(sid)
        visit.update(sid for sid in taken if sid in ids)
        plans.append((root, rs, run_as, base, mains, ids, visit, keep))
    for k, ids_old in olds.items():
        if k not in seen:   # 这一趟没清点成、不在了的根目录
            gone.extend(ids_old.values())
    recs = dict(prev)
    for key in gone:
        recs.pop(key, None)
    roots, cand, memo_new = [], list(gone), {}
    counts = [0, 0]   # 重算了几个、其中几个读回存盘

    def one(root, sid, key, rel):
        """过一个会话，同 _refresh 逐个过时走到「拼文件清单」以后的写法；_files 查不到返回 False（逐个过的不列进 ids）"""
        rec = prev.get(key)
        files, mtime = _files(snap, key[0])
        if files is None:
            recs.pop(key, None)
            return False
        basis = _basis(sid)
        if rec is not None and rec.basis == basis and _same(rec, files):
            if rec.files != files or rec.mtime != mtime:
                nr = Rec()   # 已经发布的那份不改，换一条新的（结果照用）
                for f in Rec.__slots__:
                    setattr(nr, f, getattr(rec, f))
                nr.files, nr.mtime = files, mtime
                rec = nr
            recs[key] = rec
            return True
        try:
            recs[key], got, _ = _build(root, rel, sid, files, mtime, basis, table, snap)
            counts[1] += got
            _said.pop(sid, None)
        except Exception as e:   # 这一个会话照原来的路算（会照原样报错），别的照常
            recs.pop(key, None)
            if _said.get(sid) != repr(e):
                _said[sid] = repr(e)
                print(f"统一汇总：会话 {sid} 没算出来，读的时候照原来的路算：{e!r}", flush=True)
        counts[0] += 1
        return True

    for root, rs, run_as, base, mains, ids, visit, keep in plans:
        _beat[0] = time.monotonic()
        if ids is None:   # 上一份里没有这个根目录：逐个过，同 _refresh
            ids = {}
            for sid, rel in mains.items():
                _beat[0] = time.monotonic()
                s = base + rel
                key = (s, run_as)
                rec = prev.get(key)
                if rec is not None and s not in changed and sid not in taken:
                    ids[sid] = key
                    recs[key] = rec
                elif one(root, sid, key, rel):
                    ids[sid] = key
                cand.append(key)
            missing = [sid for sid, key in ids.items() if key not in recs]
        else:
            order = [sid for sid in ids if sid in visit] if len(visit) > 1 else list(visit)   # 先后同逐个过
            dropped = set()
            for sid in order:
                _beat[0] = time.monotonic()
                key = ids[sid]
                if not one(root, sid, key, mains[sid]):
                    dropped.add(sid)
                cand.append(key)
            if dropped:
                ids, keep = {sid: key for sid, key in ids.items() if sid not in dropped}, None
            missing = [sid for sid in order if sid not in dropped and ids[sid] not in recs]
        roots.append((rs, run_as, ids))
        memo_new[(rs, run_as)] = keep[:3] + (frozenset(missing),) if keep is not None else _memo_of(ids, mains, recs, missing)
    return recs, roots, counts[0], counts[1], cand, memo_new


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


def _finish(rec, table):
    """拆好的逐次调用和合计（rec.rows、rec.total）定价：四个数、逐次的全价和照常扣的钱"""
    from ledger import users
    try:
        rec.cost = users._cost_of_spending(rec.total, table)
    except ValueError:
        rec.cost = None   # 照原来的路算会照原样报错
    _price(rec, table)


def derive(rows, total, table):
    """重启前的预写（spentdisk.prewarm）用：一个会话拆好的逐次调用和合计定好价，交回统一汇总存盘的那几样，同 _build 算的"""
    rec = Rec()
    rec.rows, rec.total = rows, total
    _finish(rec, table)
    return rec.rows, rec.total, rec.cost, rec.full, rec.charge, rec.took


def _build_api(sid, basis, table):
    """外部接口的会话：没有会话文件，调用全在 api_usage 里；拆法同 users.api_rows（账本、号主收入、用量页原来每次都现拆、现定价）"""
    from ledger import users
    rec = Rec()
    rec.sid, rec.basis, rec.files, rec.mtime = sid, basis, (), None
    rec.rows = users.api_rows(sid)
    rec.total = users._sum_rows(rec.rows)
    _finish(rec, table)
    return rec


def _build(root, rel, sid, files, mtime, basis, table, snap, disk=None):
    """算这个会话的那一条；第二个是不是从存盘读回的（disk：spentdisk.agg_disk 读回的那一份，只有第一趟给），
    第三个是给了 disk 却没读回的原因（spentdisk.agg_why），别的时候是 None"""
    from ledger import users
    path = root / rel
    rec = Rec()
    rec.sid, rec.mtime, rec.basis = sid, mtime, basis
    # 依据先取再拆，同 users._split_rows：拆的时候别处读得更远了，记下的就比内容旧，下一趟对不上、再算一遍
    rec.files = tuple((str(p), size) for p, size in calls.file_sizes(path, snap))
    if disk:
        from ledger import spentdisk
        identity = (str(path), getattr(path, "run_as", None))
        got = spentdisk.agg_take(disk, identity, path, snap, table)
        if got is not None:
            rec.rows, rec.total, rec.cost, rec.full, rec.charge, rec.took = got
            return rec, True, None
        why = spentdisk.agg_why(disk, identity, path, snap, table)
    else:
        why = None
    rec.rows, rec.total = users._split_rows(path, snap)
    _finish(rec, table)
    return rec, False, why


def refresh(snap=None):
    """刷新一趟：一次清点（或者用给的），只重算依据变了的会话，发布新的一份。同时只有一趟。
    整份重算（第一趟、全局依据或单价表变了）发布以后，查看器进程里马上把新来的对象冻住（gcfreeze.top_up）：
    新的一份带进来几百万个对象，等每小时的定时才冻的话，这一小时里每次全量垃圾回收都要拿着全局锁把它们挨个查一遍，
    会导致下一次定时冻结前频繁触发长耗时的全量垃圾回收。冻这一下照旧卡一次，和一次全量回收一样长"""
    global _state
    with _refresh_lock:
        st = _refresh(snap)
        _state = st
        full = bool(_changes) and _changes[-1] == (st.trip, None)
    if full and BACKGROUND:   # 分析脚本、检查脚本导入时不冻（同后台线程，只在查看器本身）
        from core import gcfreeze
        gcfreeze._try(gcfreeze.top_up, f"统一汇总整份重算了 {st.built} 个会话、发布了")
    return st


def _refresh(snap):
    from private import isolation
    from ledger import users
    t0 = time.time()
    _beat[0] = time.monotonic()
    if snap is None:
        snap = users.all_sessions_snapshot()   # 清点顺带换上按编号找文件的索引（core/where.py），预测拦截也从那里找
    users.refresh_calls()
    api_usage.STORE.refresh()
    dirty, every = _take_dirty()   # 两样记录都读进来以后、读依据以前取（见 _take_dirty）
    taken = set(dirty)
    table = rates.load(price=True)
    glob = _glob()
    old = _state
    prev = old.recs if old is not None and old.glob == glob and same_table(old.table, table) else {}
    over = _over(snap.stats)
    changed = _changed(snap, old, over)
    _trips[0] += 1
    walk = not INCREMENTAL or changed is None or _trips[0] % FULL_EVERY == 0
    missed, missed_basis = [], []
    recs, roots, built, reused = {}, [], 0, 0
    misses = []   # 第一趟给了存盘却没读回的会话和原因
    # 第一趟（重启后）先读回预写存下的那一份（spentdisk.agg_disk），对得上的会话不用再拆；用完就扔，以后的趟只重算变了的
    disk = None
    if old is None and DISK:
        from ledger import spentdisk
        disk = spentdisk.agg_disk()
    # 增量的那几趟只过可能变了的会话，其余原样沿用上一份（_increment，结果和下面逐个过一遍的一样）；完整走、全部核对、上一份接不上的照旧逐个过
    inc = _increment(snap, old, prev, changed, taken, table) if TOUCHED_ONLY and not walk and not every and prev else None
    cand, memo = None, {}   # cand：增量的那几趟这一条可能换了的键（算这一趟换了哪些会话用）；memo：下一趟的 _memo
    if inc is not None:
        recs, roots, built, reused, cand, memo = inc
    for root in (() if inc is not None else isolation.roots(internal=True)):
        rs = str(root)
        mains = snap.mains.get(rs)
        if mains is None:
            continue   # 没清点成的根目录：读的人照原来的路一个个问
        run_as = getattr(root, "run_as", None)
        base = rs.rstrip("/") + "/"
        ids = {}
        for sid, rel in mains.items():
            _beat[0] = time.monotonic()   # 有进展（view 按它认后台卡没卡住）
            s = base + rel
            key = (s, run_as)
            rec = prev.get(key)
            # 依据没记下变动的（_take_dirty）就是上一趟那份，不用现取；完整走的那几趟照旧逐个现取，顺带查增量有没有漏
            if not walk and rec is not None and s not in changed and ((not every and sid not in taken) or rec.basis == _basis(sid)):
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
            if walk and INCREMENTAL and rec is not None and not every and sid not in taken and rec.basis != basis:
                missed_basis.append(sid)   # 依据变了却没记下变动：_take_dirty 那几处漏了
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
                recs[key], hit, why = _build(root, rel, sid, files, mtime, basis, table, snap, disk)
                reused += hit
                if why is not None:
                    misses.append((s, why))
                _said.pop(sid, None)
            except Exception as e:   # 这一个会话照原来的路算（会照原样报错），别的照常
                if _said.get(sid) != repr(e):
                    _said[sid] = repr(e)
                    print(f"统一汇总：会话 {sid} 没算出来，读的时候照原来的路算：{e!r}", flush=True)
            built += 1
        roots.append((rs, run_as, ids))
        memo[(rs, run_as)] = _memo_of(ids, mains, recs)
    api, prev_api = {}, old.api if prev else {}
    for sid in api_usage.external_sessions():
        _beat[0] = time.monotonic()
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
    # 这一趟哪些会话的那一条换了（新算的、换了文件清单的、没了的，外部接口的会话也算）：按人缓存的账本按它认（users._ledger_mine）。
    # 发布过的不改，没变的会话这一趟用的还是同一个对象，所以按对象比；没有上一份可接（第一趟、全局依据或单价表变了整份重算）记 None，所有会话都算变了
    if prev:
        if cand is None:
            ch = {r.sid for k, r in recs.items() if prev.get(k) is not r}
            ch.update(r.sid for k, r in prev.items() if k not in recs)
        else:   # 增量的那几趟：没过的会话那一条就是上一份那个对象，只有过了的、去掉的键可能换了
            ch = set()
            for k in cand:
                r, p = recs.get(k), prev.get(k)
                if r is not None and r is not p:
                    ch.add(r.sid)
                elif r is None and p is not None:
                    ch.add(p.sid)
        ch.update(sid for sid, r in api.items() if prev_api.get(sid) is not r)
        ch.update(prev_api.keys() - api.keys())
    else:
        ch = None
    st.trip = _trips[0]
    _changes.append((st.trip, ch))
    if missed:   # 这几个会话这一趟已经按完整的路算对了，只是说明增量比对有漏洞，要查
        print(f"统一汇总：增量比对漏了 {len(missed)} 个会话，比如 {missed[0]}", flush=True)
    if missed_basis:   # 同上：这一趟已经按完整的路算对了，说明记依据变动的地方有漏洞，要查
        print(f"统一汇总：依据变了却没记下变动的有 {len(missed_basis)} 个会话，比如 {missed_basis[0]}", flush=True)
    if misses:
        print(f"统一汇总存盘：第一趟没读回 {len(misses)} 个会话，各自卡在：", flush=True)
        for s, why in misses[:MISS_SHOW]:
            print(f"  {s}：{why}", flush=True)
        if len(misses) > MISS_SHOW:
            print(f"  另外 {len(misses) - MISS_SHOW} 个不一一列", flush=True)
    _dirty_done(taken)
    _memo.clear()   # 这一趟发布了才换：中途出错没发布的话，下一趟接的还是上一份，_memo 也还是对着它记的
    _memo.update(memo)
    st.took, st.built, st.reused = time.time() - t0, built, reused
    if st.took > 5 or disk is not None:
        print(f"统一汇总：刷新一趟 {st.took:.1f} 秒，重算了 {built} 个会话（共 {len(recs)} 个"
              f"{f'，其中 {reused} 个读回存盘' if disk is not None else ''}）", flush=True)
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
    """发布出来的那份汇总；没有、全局依据已经变了、后台没在正常地算（见下）就是 None（读的人照原来逐个会话现算的路）。顺带让后台知道有人在读"""
    global _last_read
    pin = getattr(_pin, "st", MISS)
    if pin is not MISS:
        return pin
    if not ENABLED:
        return None
    now = time.monotonic()
    if now - _last_read > IDLE:
        _idle_left[0] = _state   # 这么久没人读，后台停过（_loop），手上这份可能是很久以前的
    _last_read = now
    _ensure_thread()
    st = _state
    if st is None:
        _wake.set()
        return None
    if now - st.mono > STALE:
        # 有一阵没刷新了：叫醒后台（上一趟算得久的话，它要隔两倍的工夫才算下一趟）。后台在正常地算就接着用这一份：
        # 带着自己清点的读者照样逐条核对依据（fresh），对不上的那几个会话当场算；不带清点的最多晚这一趟的工夫。
        # 若超过 STALE 一律当没有，一趟算得久时所有页面就会一起逐个会话现算、和后台争抢全局锁导致恶性循环。
        # 只有没人读停过以后留下的旧的、后台这一趟 STUCK 秒没进展、叫醒了 STALE + STUCK 秒还没在算（后台线程没了）才当没有
        _wake.set()
        busy = _refresh_lock.locked()
        if st is _idle_left[0] or (busy and now - _beat[0] > STUCK) or (not busy and now - st.mono > STALE + STUCK):
            return None
    if not same_table(st.table, rates.load(price=True)) or st.glob != _glob():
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


def changed_since(t0, t1):
    """第 t0 趟以后到第 t1 趟（含）那一条换过的会话编号（集合）。中间缺了哪一趟（出错没发布、太久以前已经不记了）或者有一趟整份重算，是 None：
    不知道哪些变了，按人缓存的账本当作全变了"""
    got = {t: ch for t, ch in list(_changes) if t0 < t <= t1}
    if len(got) != t1 - t0 or any(ch is None for ch in got.values()):
        return None
    out = set()
    for ch in got.values():
        out |= ch
    return out


def ready_state():
    """测试用：只要有一份就给（不看新旧）"""
    return _state


def lookup(st, sid, snap=None):
    """按会话编号找这一条，找法同 calls.find_in（按会话登记的环境找根目录）：Rec；None 是那个根目录清点了、里面没有（找不到）；
    MISS 是这份汇总里查不了（根目录没清点成、这个会话没算出来、给了清点而依据对不上），照原来的路。
    给了别的 snap 就按它找文件、核对依据（调用前先 api_usage.STORE.refresh()）；不给或给的就是这份汇总自己的清点，不核对。isolation.for_sid 的异常照样抛"""
    env = isolation.for_sid(sid)
    root = env.projects if env else calls.PROJECTS
    rs = str(root)
    mains = (snap if snap is not None else st.snap).mains.get(rs)
    if mains is None:
        return MISS
    rel = mains.get(sid)
    if rel is None:
        # 纯反重力会话的记录在镜像目录、不在这个根目录：照原来的路（calls.find_in 补上镜像文件），不能当成找不到
        return MISS if calls.native_file(sid) is not None else None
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
    from ledger import users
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
