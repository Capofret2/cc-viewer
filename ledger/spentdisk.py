"""逐会话拆分结果存盘：重启以后第一次打开全部会话、算账，不用把每个会话从头拆一遍。

存什么：每个会话（主会话路径 + 运行身份，同 users._spent 的键）全部时间的 spending 结果（users._split_rows 的第二样），
连同号主收入里每个会话那一项（users.earnings：这个号主的号上记在这个会话名下的前 n 次调用照常扣的钱加起来，users._earn_sums 里的合计）。
拆好的逐次调用不存：读回来要解码的量和调用表存盘差不多；最近 N 分钟、用量页、统一汇总照旧现拆。

谁写：只有重启前的预写（ops/prewarm_cache.py 调 prewarm）。它是单独一个进程，把调用索引、回环记录、预定、特惠时段、平台实扣读进来以后冻住，
在同一份状态下从头拆一遍全部会话、算一遍号主收入，再连同这份状态的依据整份写下。查看器自己不写：它的这几样一直在变，
存下的结果和记下的依据可能差一拍。没有存盘、读不了、对不上，照原来的路拆（和没有这个存盘一样），日志里说一句为什么。

怎么认（全按内容，不用本进程从 0 数起的计数：那些计数重启以后数到同一个数，内容却可能不同）：
- 整份的：代码（_code 列的模块整个文件）、配置（instance.json 读进来的那份）、单价表、自动特惠时段和号主折扣、
  调用记录文件开头那一段（存的时候读到哪儿；重启后的调用记录必须以这一段开头，只往后追加过）、
  调用记录里没写会话的调用的平台实扣和没写会话的预定分摊（这两样一变所有会话一起变，同 platform_costs.touched）。有一样不同整份不用。
- 每个会话的：主会话和子代理每个文件的路径、大小、修改时间（和清点里的一样，大小还要和 calls.file_sizes 一样），
  调用记录里记在它名下的条数和开始记调用的时刻，分给预定或记下特惠免了几成的次数和这些记录的内容，回环记录里它的那几行，
  它名下调用的平台实扣和远端费用（会话的认法同 platform_costs.touched）。有一样不同这个会话照常拆。号主收入那一项还要条数一样。
读回来核对的时候只把预定记录按会话分好组，每个会话那几条记录的摘要等核对到这个会话时才算、算过记住（_uses_at）：
冷启动时全局锁抢得厉害，读回核对是第一批要合计的请求在锁上等的那段（预定记录多到几万条时，整份摘要能占读回的一大半）。
读回来核对过以后本进程里的状态还会变：整份的那几样一变（调用索引从头再读、特惠时段、平台实扣整份变了、配置热重读、单价表），整份停用；
每个会话的回环记录、平台实扣按本进程的版本认（核对时记下，变了这个会话就不用存盘），条数、分预定次数、文件每次当场比。

统一汇总的那一份（AGG_FILE）：统一汇总（agg.py）第一趟要把每个会话从头拆一遍（拆好的逐次调用、合计、四个数、逐次的全价和照常扣的钱），
重启后这一趟和调用表恢复、第一批请求抢全局锁，会话多的实例上要七八分钟。所以预写时把这几样连同合计一起存下（同一次预写、同一个批号），
统一汇总第一趟读回来，依据照上面逐项核对（和合计用的是同一条 _same），对得上的直接用、不再拆。它比合计大得多，单独一个文件、
分成一小块一小块存：读回时一块一块解，块与块之间让出全局锁，不让一次解一整份把事件循环卡住。只在统一汇总的线程里读，第一趟用完就扔。
核对：tests/check_spent_disk.py。
"""
import hashlib
import json
import math
import os
import pickle
import sys
import threading
import time

from core import api_calls, calls, hostfs, instance, peak, rates
from ledger import api_usage, platform_costs, remote_costs, reserve
from private import isolation

FILE = instance.DATA / "spent_cache.pkl"
AGG_FILE = instance.DATA / "agg_cache.pkl"
FORMAT = 2   # 存盘的格式；改了格式加一
AGG_CHUNK = 200   # 统一汇总那一份每块几个会话：一块解出来几十毫秒，块之间让出全局锁

_lock = threading.Lock()
_st = None   # None：还没读；False：没有、对不上或已停用；dict：读回来核对过的（见 _load）


def _sha(*parts) -> str:
    h = hashlib.sha1()
    for p in parts:
        h.update(p if isinstance(p, bytes) else repr(p).encode())
        h.update(b"\0")
    return h.hexdigest()


def _code() -> str:
    """拆分、定价、号主收入、统一汇总那几样用到的代码：这些模块整个文件（改一行注释也整份作废，和调用表存盘一样宁可多拆一遍）"""
    from ledger import agg, users
    h = hashlib.sha1()
    for m in (calls, peak, api_calls, rates, instance, hostfs, users, reserve, platform_costs, remote_costs, api_usage, isolation, agg,
              sys.modules[__name__]):
        with open(m.__file__, "rb") as f:
            h.update(m.__name__.encode() + b"\0" + f.read() + b"\0")
    return h.hexdigest()


def _prefix(path, off: int) -> str | None:
    """文件开头 off 个字节的摘要；文件比这短（被换掉、截短了）是 None"""
    with open(path, "rb") as f:
        data = f.read(off)
    return _sha(data) if len(data) == off else None


def _uses_digest(mids) -> str | None:
    """这几次调用的预定记录的摘要（按回复编号排好）；一条都没有是 None"""
    got = [(m, json.dumps(u, sort_keys=True, default=repr)) for m in mids if (u := reserve.uses.get(m)) is not None]
    return _sha(sorted(got)) if got else None


def _uses_at(st, sid):
    """读回来的存盘里，这个会话此刻的预定记录摘要：按读回时分好的组现算，算过记住。读回以后又分给预定或记了免几成的，
    分预定次数变了（_same 里比 settled_n），不靠这个摘要认"""
    memo = st["uses_d"]
    d = memo.get(sid, memo)
    if d is memo:
        d = memo[sid] = _uses_digest(st["uses_g"].get(sid, ()))
    return d


def _maps():
    """每个会话的平台实扣（连同远端费用）、回环记录的内容摘要，各是 {会话编号: 摘要}，和预定记录按会话分好的组 {会话编号: [回复编号…]}；
    键 None 是没写会话的那份。
    平台实扣归到哪个会话同 platform_costs.touched：调用记录里第一次记下它的会话（没写会话的归 None），加上回环记录里写的会话；
    两边都没有的不在任何会话的账里，不算"""
    idx, store = api_calls.INDEX, api_usage.STORE
    price: dict = {}

    def put(item, mid):
        hit, row = idx.first.get(mid), store.rows.get(mid)
        for sid in {hit[1]} if hit is not None else set():
            price.setdefault(sid, []).append(item)
        if row and (hit is None or row.get("sid") != hit[1]):
            price.setdefault(row.get("sid"), []).append(item)
    for (acc, mid), v in list(platform_costs._prices.items()):
        put(("p", acc, mid, str(v)), mid)
    for (acc, mid), v in list(remote_costs._prices.items()):
        put(("r", acc, mid, v["yuan"], v["estimated"]), mid)
    au = {sid: _sha([(m, json.dumps(store.rows[m], sort_keys=True)) for m in mids]) for sid, mids in list(store.by_sid.items())}
    uses: dict = {}
    for mid, u in list(reserve.uses.items()):
        uses.setdefault(u.get("sid") or None, []).append(mid)
    return {sid: _sha(sorted(v)) for sid, v in price.items()}, au, uses


def _header(price, uses, index=True) -> dict:
    """整份的依据（见开头）。调之前各样状态先读到最新（_settle）。index 为假时不算调用记录那一项（读回时另按存的位置比，见 _load）"""
    idx = api_calls.INDEX
    return {"format": FORMAT, "code": _code(),
            "conf": _sha(json.dumps(instance._conf, sort_keys=True, ensure_ascii=False, default=repr)),
            "rates": _sha(json.dumps(rates.load(True), sort_keys=True), json.dumps(rates.load(False), sort_keys=True)),
            "promo": _sha(sorted(reserve._auto.items()), sorted((a, list(v)) for a, v in reserve._owner_promo.items())),
            "nobody": _sha(price.get(None), _uses_digest(uses.get(None, ()))),
            **({"index": (idx.off, _prefix(idx.path, idx.off))} if index else {})}


def _settle():
    """调用索引、回环记录读到最新，平台实扣、远端费用读进来，特惠时段按额度历史算到最新"""
    api_calls.INDEX.refresh()
    api_usage.STORE.refresh()
    platform_costs.ensure_prices()
    reserve.promo_version()


def _token():
    """整份那几样在本进程里的版本：读回来核对时记下，变了整份停用（见 _ready）"""
    return (api_calls.INDEX.gen, reserve.promo_version(), platform_costs._all_gen, id(instance._conf),
            id(rates.load(True)), id(rates.load(False)))


def _load():
    global _st
    t = time.perf_counter()
    try:
        with open(FILE, "rb") as f:
            data = pickle.load(f)
    except FileNotFoundError:
        print("拆分存盘：没有存盘，冷启动照常拆", flush=True)
        _st = False
        return
    except Exception as e:   # 读坏了：照常拆，不能当成什么都没花
        print(f"拆分存盘：读不了，冷启动照常拆：{e!r}", flush=True)
        _st = False
        return
    _settle()
    # 先记下本进程的版本再取内容：取的时候又变了的，版本对不上，那个会话照常拆（见 _same）
    token, au_v, price_v = _token(), dict(api_usage.STORE.versions), dict(platform_costs._sid_gen)
    price, au, uses = _maps()
    head = _header(price, uses, index=False)   # 调用记录那一项下面按存的位置比，不用把现在整份再摘要一遍
    saved = data.get("head") or {}
    bad = [k for k in head if k != "index" and saved.get(k) != head[k]]
    off, digest = saved.get("index") or (None, None)
    if not bad and (off is None or api_calls.INDEX.off < off or _prefix(api_calls.INDEX.path, off) != digest):
        bad.append("index")
    if bad:
        names = {"format": "格式", "code": "代码", "conf": "配置", "rates": "单价表", "promo": "特惠时段或号主折扣",
                 "nobody": "没写会话的平台实扣或预定", "index": "调用记录（不是只往后追加过）"}
        print(f"拆分存盘：{'、'.join(names.get(k, k) for k in bad)}和存的时候不一样，整份不用，冷启动照常拆", flush=True)
        _st = False
        return
    _st = {"token": token, "conf": instance._conf, "tables": (rates.load(True), rates.load(False)), "table": rates.load(True),
           "au_v": au_v, "price_v": price_v, "price": price, "au": au, "uses_g": uses, "uses_d": {},
           "entries": data["entries"], "earn": data["earn"], "batch": data.get("batch")}
    print(f"拆分存盘：读回 {len(data['entries'])} 个会话、号主收入 {len(data['earn'])} 项（{data.get('made', '')} 预写），"
          f"{time.perf_counter() - t:.1f} 秒", flush=True)


def _ready():
    """读回来核对过、整份那几样也没变的存盘；没有是 None"""
    global _st
    st = _st
    if st is None:
        with _lock:
            if _st is None:
                _load()
            st = _st
    if not st:
        return None
    if _token() != st["token"]:
        with _lock:
            if _st:
                print("拆分存盘：调用索引、特惠时段、平台实扣、配置或单价表在本进程里变了，整份停用", flush=True)
            _st = False
        return None
    return st


def _same(e, path, snap, st) -> bool:
    """存下的这一条和这个会话此刻的依据逐项对得上（见开头）"""
    return _diff(e, path, snap, st) is None


def _diff(e, path, snap, st) -> str | None:
    """_same 的逐项核对，先后和短路同原来那一串 and：都对得上是 None，不然说第一样对不上的是什么（统一汇总第一趟没读回时记日志，见 agg_why）"""
    sid, files, cnt, start, settled, ud, ad, pd = e[:8]
    if snap is None or not snap.has(path):
        return "清点里没有这个会话"
    cur = calls.file_sizes(path, snap)
    if len(cur) != len(files):
        return f"文件个数变了（预写时 {len(files)} 个，现在 {len(cur)} 个）"
    for (p, size), (s, ss, sm) in zip(cur, files):
        hit = snap.stats.get(s)
        if str(p) != s:
            return f"文件换了（预写时 {s}，现在 {p}）"
        if hit is None:
            return f"清点里没有 {s}"
        if size != ss or hit[0] != ss or hit[1] != sm:
            return f"{s} 变了（预写时 {ss} 字节、修改时刻 {sm}；现在读到 {size} 字节，清点 {hit[0]} 字节、修改时刻 {hit[1]}）"
    idx = api_calls.INDEX
    if (n := idx.count(sid)) != cnt:
        return f"调用记录里记在它名下的条数变了（预写时 {cnt}，现在 {n}）"
    if idx.start != start:
        return "调用记录开始记的时刻变了"
    if (n := reserve.settled_n.get(sid, 0)) != settled:
        return f"分给预定或记了免几成的次数变了（预写时 {settled}，现在 {n}）"
    if _uses_at(st, sid) != ud:
        return "它的预定记录变了"
    if st["au"].get(sid) != ad:
        return "回环记录里它的行变了"
    if st["price"].get(sid) != pd:
        return "它名下调用的平台实扣或远端费用变了"
    if api_usage.STORE.versions.get(sid, 0) != st["au_v"].get(sid, 0):
        return "读回以后回环记录里它的行又变了"
    if platform_costs._sid_gen.get(sid, 0) != st["price_v"].get(sid, 0):
        return "读回以后它的平台实扣又变了"
    return None


def total(path, identity, snap):
    """这个会话全部时间的 spending 结果（users._total 用）：存盘里有、依据逐项对得上就给存下的，不然 None。
    要给清点（snap），没给清点、清点里没有这个会话的不用存盘。调之前回环记录要先读到最新（users._spent_key 里 api_usage.version 读过）"""
    st = _ready()
    if st is None:
        return None
    e = st["entries"].get(identity)
    return e[8] if e is not None and _same(e, path, snap, st) else None


def earned(name, sid, n, table, snap):
    """号主收入里这个会话那一项（users.earnings 用）：存盘里有、条数一样、单价表还是核对时那份、会话的依据逐项对得上，就给存下的合计，不然 None"""
    st = _ready() if snap is not None else None
    if st is None or table is not st["table"]:
        return None
    hit = st["earn"].get((name, sid))
    if hit is None or hit[0] != n:
        return None
    try:
        path = calls.find_in(snap, sid)
    except (OSError, ValueError):
        return None   # 照原来的路找，会照原样报错、记日志
    if not path:
        return None
    api_usage.STORE.refresh()
    e = st["entries"].get((str(path), getattr(path, "run_as", None)))
    return hit[1] if e is not None and _same(e, path, snap, st) else None


def agg_disk() -> dict | None:
    """统一汇总第一趟用：读回同一次预写存下的那一份，{(主会话路径, 运行身份): (拆好的逐次调用, 合计, 四个数, 全价, 照常扣的钱, 回复编号 → 照常扣的钱)}。
    合计那份没读回、对不上（_ready），或者这一份不是同一次预写的、没写完，就是 None（统一汇总照常拆）。一块一块解，块之间让出全局锁"""
    st = _ready()
    if st is None:
        return None
    t = time.perf_counter()
    out = {}
    try:
        with open(AGG_FILE, "rb") as f:
            head = pickle.load(f)
            if head.get("format") != FORMAT or head.get("batch") != st["batch"]:
                print("统一汇总存盘：和合计那份不是同一次预写的，不用，第一趟照常拆", flush=True)
                return None
            while True:
                try:
                    out.update(pickle.load(f))
                except EOFError:
                    break
                time.sleep(0)
    except FileNotFoundError:
        print("统一汇总存盘：没有存盘，第一趟照常拆", flush=True)
        return None
    except Exception as e:   # 读坏了：照常拆
        print(f"统一汇总存盘：读不了，第一趟照常拆：{e!r}", flush=True)
        return None
    if len(out) != head["n"]:
        print(f"统一汇总存盘：只读回 {len(out)} 个会话（该有 {head['n']} 个），不用，第一趟照常拆", flush=True)
        return None
    print(f"统一汇总存盘：读回 {len(out)} 个会话，{time.perf_counter() - t:.1f} 秒", flush=True)
    return out


def agg_take(disk: dict, identity, path, snap, table):
    """统一汇总拆这个会话之前先问：存下的那几样、依据逐项对得上（同 total）、单价表还是核对时那份，就给存下的，不然 None。
    调之前回环记录要先读到最新（agg._refresh 开头读过）"""
    got = disk.get(identity)
    if got is None:
        return None
    st = _ready()
    if st is None or table is not st["table"]:
        return None
    e = st["entries"].get(identity)
    return got if e is not None and _same(e, path, snap, st) else None


def agg_why(disk: dict, identity, path, snap, table) -> str:
    """agg_take 给了 None 时说为什么，先后同 agg_take（统一汇总第一趟记日志用，只对没读回的那几个会话调）"""
    if disk.get(identity) is None:
        return "预写存下的里没有这个会话（预写以后新建的、预写时清点以后又写了没存，或预写时没拆成）"
    st = _ready()
    if st is None:
        return "合计那份没读回或已停用"
    if table is not st["table"]:
        return "单价表不是核对时那份"
    e = st["entries"].get(identity)
    if e is None:
        return "合计那份里没有这个会话"
    return _diff(e, path, snap, st) or "依据逐项对得上，却没读回（要查）"


def freeze():
    """预写和核对用：调用索引、回环记录、特惠时段冻在这一刻，整个过程用同一份状态（只在单独的进程里调，不在查看器里）"""
    _settle()
    api_calls.INDEX.refresh = lambda: None
    api_usage.STORE.refresh = lambda: None
    reserve._auto_checked = math.inf   # _refresh_auto 不再读额度历史


def prewarm(log=print) -> tuple[int, int]:
    """重启前的预写：冻住状态，拆全部会话（同 users._split_rows）、算每个号主的收入（同 users.earnings），整份写进 FILE。
    返回 (存了几个会话, 号主收入几项)。冻住期间不该变的变了（单价表文件改了之类）就报错、不写"""
    global _st
    from ledger import agg, users
    _st = False   # 预写自己不读上次的存盘：号主收入每个会话那一项得在这份状态下现算，不然 users.earnings 直接拿存盘的数，_earn_sums 里就没有它
    freeze()
    token = _token()
    price, au, uses = _maps()
    head = _header(price, uses)
    snap = users.all_sessions_snapshot()
    table = rates.load(price=True)
    idx, entries, aggs, failed, partial = api_calls.INDEX, {}, {}, [], 0
    for root in isolation.roots(internal=True):
        mains = snap.mains.get(str(root))
        if mains is None:
            log(f"  {root}：清点没成，这个环境不存")
            continue
        run_as = getattr(root, "run_as", None)
        for sid, rel in mains.items():
            path = root / rel
            try:
                rows, total = users._split_rows(path, snap)
            except Exception as e:   # 这个会话照原来的路算（会照原样报错），别的照常
                failed.append(f"{path}：{e!r}")
                continue
            files = []
            for p, size in calls.file_sizes(path, snap):
                hit = snap.stats.get(str(p))
                if size is None or hit is None or hit[0] != size:
                    break   # 读到的位置超过了清点的大小（清点以后又写了），对不上清点，不存
                files.append((str(p), size, hit[1]))
            else:
                entries[(str(path), run_as)] = (sid, tuple(files), idx.count(sid), idx.start, reserve.settled_n.get(sid, 0),
                                                _uses_digest(uses.get(sid, ())), au.get(sid), price.get(sid), total)
                aggs[(str(path), run_as)] = agg.derive(rows, total, table)
                continue
            partial += 1
    for name in sorted({user for user, _ in instance.OWNERS.values()}):
        users.earnings(name, snap)
    earn = {(name, sid): (n, tot) for (name, sid), (took, mids, n, tot) in users._earn_sums.items()
            if not sid.startswith("api-") and took is not None}
    if _token() != token or _maps() != (price, au, uses) or _header(price, uses) != head or rates.load(price=True) is not table:
        raise RuntimeError("预写期间调用索引、特惠时段、平台实扣、配置或单价表变了，没写")
    # 统一汇总那一份先写、合计那份后写：后者没写成的话两边批号对不上，统一汇总那一份不会被用
    batch = os.urandom(8).hex()
    items = list(aggs.items())
    tmp = f"{AGG_FILE}.{os.getpid()}.tmp"
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as f:
        pickle.dump({"format": FORMAT, "batch": batch, "n": len(items)}, f, protocol=pickle.HIGHEST_PROTOCOL)
        for i in range(0, len(items), AGG_CHUNK):
            pickle.dump(dict(items[i:i + AGG_CHUNK]), f, protocol=pickle.HIGHEST_PROTOCOL)
    os.replace(tmp, AGG_FILE)
    data = {"head": head, "entries": entries, "earn": earn, "made": time.strftime("%m-%d %H:%M"), "batch": batch}
    tmp = f"{FILE}.{os.getpid()}.tmp"
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as f:
        pickle.dump(data, f, protocol=pickle.HIGHEST_PROTOCOL)
    os.replace(tmp, FILE)
    if failed:
        log(f"  {len(failed)} 个会话没拆成（重启后照原来的路算），比如 {failed[0]}")
    if partial:
        log(f"  {partial} 个会话清点以后又写了，不存（重启后照常拆）")
    return len(entries), len(earn)
