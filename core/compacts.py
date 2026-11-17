"""会话记录里最后一次压缩上下文（compact_boundary），冷热和预测拦截要的（reserve.last_compact、compact_after；为什么要它见 reserve.py 那段）。
按文件记着读到哪儿（inode、读到的位置、最后一次压缩），只读新增的部分。

存盘（公共存盘缓存层 diskcache.py）：这张表只在内存的话，重启后每个文件第一次都要从头扫一遍
（主会话上万个、几十 GB 时，重启后第一次打开侧边栏要等一分多钟，都卡在这里）。
所以由重启前的预写（ops/prewarm_cache.py，实例还在跑旧代码时）把共用环境每个主会话接着读到末尾、整批存进分块存盘，
最近 calls.RECENT_DAYS 天动过的另写一份热块。新实例起来以后在后台把热块整批读回、整批核对（preload），别的用到时整批从各自的块里读回（prefetch）。
一条的来源是读完那一刻的 inode、大小、修改时间、读到的位置和开头一段的指纹，结果是最后一次压缩；核对同调用表（diskcache.Store.check）：
没动过的直接用，只往后追加了的接着往后读，换了文件、变短了、开头被改写了的作废、从头读。
旧版整张存成一个 compact_pos.json，每个文件第一次用时还要经小助手打开核对，而且读文件时拿着这张表的锁，所有文件排成一队
（打开一次全部会话累计 2 秒多）。现在读文件在锁外；手上有此刻查好的大小（冷热一趟批量查的）、和读到的位置一样时连文件都不开。
那个旧文件由第一次预写搬进分块存盘（migrate_old）以后删掉。
一个文件在表里只有几十字节，不淘汰。只有预写写存盘，查看器只读，所以只读实例、测试实例借正式数据目录起来也不会改它。"""
import json
import os
import threading
import time

from core import api_calls, calls, diskcache, hostfs
from core.instance import DATA

FOLDER = DATA / "compact_cache"
OLD_FILE = DATA / "compact_pos.json"
# 旧版（整张存一个文件的那版）代码算出的版本：找法（_scan）和现在一样，只是读文件挪到了锁外（_read），所以它存下的照样能用，第一次预写时搬进来
OLD_VERSION = "0387adf298552dfa5009a00d642ad07f5880ed8a"
NEEDLE = b'"compact_boundary"'
# 文件（带身份的路径）→ {ino, off 读到哪儿, hit 最后一次压缩 (时刻, 压缩后多少 token) 或 None，
# 存盘用的 size、mtime（读完那一刻的）和 head_len、head（开头一段的指纹）}。表里的每一份都不原地改，换就整份换
_files: dict = {}
_lock = threading.Lock()   # 只护着这张表，读文件不拿它
_tried: set = set()   # 已经从存盘恢复过（成了、对不上、没存过）的文件，不再读第二遍；只在 _lock 里改
_store = [None]       # 开了存盘（enable_disk）是这一种的 diskcache.Store
VERSION = None   # 第一次用时按 _scan、_read、last 的代码算（codever.py）：扫法、读法改了，存下的就不能用


def _version() -> str:
    global VERSION
    if VERSION is None:
        from convo import codever
        VERSION = codever.version([_scan, _read, last], ["core.compacts", "core.api_calls"])   # 模块要写全名（codever 按 __module__ 比）
    return VERSION


def _scan(data: bytes, end: int, st: dict):
    """data[:end] 里各行的 compact_boundary，最后一个算数（记进 st["hit"]）。和以前逐行切开再一行行找是同一个结果，
    只是直接在字节里找、碰上了才切出那一行：重启后第一次要把整份记录扫一遍，逐行切开在几十 MB 的记录上很慢"""
    i = data.find(NEEDLE, 0, end)
    while i >= 0:
        s = data.rfind(b"\n", 0, i) + 1
        e = data.find(b"\n", i, end)   # end 前一个字节就是换行，一定找得到
        try:
            ev = json.loads(data[s:e])
        except ValueError:
            ev = None
        if ev is not None:
            post = (ev.get("compactMetadata") or {}).get("postTokens")
            at = api_calls.stamp(ev["timestamp"]) if ev.get("subtype") == "compact_boundary" and ev.get("timestamp") else None
            if at is not None and isinstance(post, int):
                st["hit"] = (at, post)
        i = data.find(NEEDLE, e + 1, end)


def _read(p, st: dict | None) -> dict | None:
    """从 st 读到的地方接着读到末尾（st 是 None、换了文件、文件比读到的位置短就从头读），交回新的一份，不改 st。
    读到一半出错，交回已经读到的那些（同以前边读边改表：出错前读到的照样算数），这时不记大小和修改时间，存盘时不存它；打不开是 None"""
    try:
        f = p.open("rb")
    except OSError:
        return None
    with f:
        try:
            fs = os.fstat(f.fileno())
        except OSError:
            return None
        if not st or st["ino"] != fs.st_ino or fs.st_size < st["off"]:   # 换了文件或被改写：从头读
            st = {"ino": fs.st_ino, "off": 0, "hit": None}
        else:
            st = {k: v for k, v in st.items() if k not in ("size", "mtime")}
        try:
            f.seek(st["off"])
            rest = b""
            while chunk := f.read(calls.CHUNK):
                data = rest + chunk
                end = data.rfind(b"\n") + 1   # 最后一行可能还没写完，留到下次
                if st["off"] == 0 and end:   # 从头读、开头那几行已经写完不会再变（文件只往后追加）：记下指纹，存盘核对用（同 calls._scan）
                    n = min(diskcache.HEAD, end)
                    st.update(head_len=n, head=diskcache.digest(calls.head_key(data[:n])))
                _scan(data, end, st)
                st["off"] += end
                rest = data[end:]
            fs = os.fstat(f.fileno())   # 读完那一刻的：存盘以后重启时这两样都没变，就不用再读开头核对（diskcache.Store.check）
            st.update(size=fs.st_size, mtime=fs.st_mtime_ns)
        except OSError:
            pass
    return st


def last(path, pre: tuple | None = None) -> tuple[float, int] | None:
    """这份记录里最后一次压缩：(时刻, 压缩后的消息多少 token)；没压缩过是 None。按文件记着读到哪儿，只读新增的部分
    （先按字节找 compact_boundary，碰上了才解析那一行）；读不了照旧返回已经读到的结果。
    pre 是此刻查好的 (大小, 修改时间 ns, inode)（hostfs.stat_many，冷热一趟批量查的）：还是同一个文件、大小正好是读到的位置，
    就是读完以后一个字节没加过，不开文件直接交回（开了也什么都读不到）。读文件在锁外：读的这段时间表里没换过就直接换上读到的
    （包括文件被改写、从头读，读到的位置反而靠前的）；别的线程这期间已经换过，就留读得远的那份"""
    p = calls.Path(path)
    prefetch((p,))
    with _lock:
        st = _files.get(p)
        if st and pre is not None and pre[2] == st["ino"] and pre[0] == st["off"]:
            return st["hit"]
    new = _read(p, st)
    with _lock:
        if new is not None:
            cur = _files.get(p)
            if cur is st or cur is None or cur["ino"] != new["ino"] or cur["off"] <= new["off"]:
                _files[p] = new
        cur = _files.get(p)
        return cur["hit"] if cur else None


# ---------- 存盘（公共存盘缓存层，见开头） ----------
def enable_disk(writer: bool = False):
    """查看器启动时、预写时调：存盘在数据目录的 compact_cache 里。writer（预写）顺带清掉上次写到一半留下的临时文件"""
    os.makedirs(FOLDER, mode=0o700, exist_ok=True)
    if writer:
        os.chmod(FOLDER, 0o700)
        for name in os.listdir(FOLDER):
            if name.endswith(".tmp"):
                try:
                    os.remove(FOLDER / name)
                except OSError:
                    pass
    _store[0] = diskcache.Store(FOLDER, "压缩位置", _version(), calls.head_key)


def _key(p) -> tuple:
    return (str(p), getattr(p, "run_as", None))


def _entry(src: dict, val) -> dict:
    """存下的一条 → 表里的一份"""
    return {"ino": src["ino"], "off": src["off"], "hit": tuple(val) if val else None, "size": src["size"], "mtime": src["mtime"],
            "head_len": src["head_len"], "head": src["head"]}


def prefetch(paths):
    """这几个文件存下的在锁外整批读回、整批核对，最后拿一次锁把对得上的放进表里（别处已经读了的不放）。没开存盘、已经恢复过的跳过"""
    store = _store[0]
    if store is None:
        return
    todo = [p for p in paths if p not in _tried and p not in _files]
    if not todo:
        return
    by_key = {_key(p): p for p in todo}
    try:
        got = store.get(by_key)
        ok = store.check([(k, src, val) for k, (src, val) in got.items()])
    except OSError as e:
        print(f"压缩位置存盘：一批 {len(todo)} 个读不回来，照旧从头读：{e}", flush=True)
        ok = []
    ready = {by_key[k]: _entry(src, val) for k, src, val, _ in ok}
    with _lock:
        for p in todo:
            if p in _tried:
                continue
            _tried.add(p)
            if (st := ready.get(p)) is not None and p not in _files:
                _files[p] = st


def preload():
    """查看器启动时在后台把热块整批读回（在它自己的线程里调）：一段一段读（段之间让出全局锁），每段整批核对，
    全部在锁外备好，最后只拿一次锁放进去（这期间别处已经读了的不放）。对不上、打不开的用到时从头读"""
    store = _store[0]
    if store is None:
        return
    t = time.monotonic()
    ready, seen = [], 0
    try:
        for chunk in store.hot():
            seen += len(chunk)
            todo = [r for r in chunk if (p := calls.Path(r[0][0], run_as=r[0][1])) not in _tried and p not in _files]
            for k, src, val, _ in store.check(todo):
                ready.append((calls.Path(k[0], run_as=k[1]), _entry(src, val)))
    except Exception as e:
        print(f"压缩位置存盘：热块读到一半出错，没读回的用到时照旧读：{type(e).__name__}: {e}", flush=True)
    n = 0
    with _lock:
        for p, st in ready:
            if p in _tried or p in _files:
                continue
            _tried.add(p)
            _files[p] = st
            n += 1
    print(f"压缩位置存盘：启动时后台读回了 {n} 个文件（热块里 {seen} 个，对不上或打不开的 {seen - len(ready)} 个用到时从头读），"
          f"用了 {time.monotonic() - t:.1f} 秒", flush=True)


def migrate_old() -> int:
    """预写用：旧版整张存下的 compact_pos.json（版本是 OLD_VERSION 的）里、表里还没有的放进来，返回放了几个。
    只认运行身份和现在一样的（同那版）。它没记开头指纹，接着读到末尾以后由 save 整批读开头补上"""
    try:
        raw = json.loads(OLD_FILE.read_text())
    except FileNotFoundError:
        return 0
    except (OSError, ValueError) as e:
        print(f"压缩位置旧存盘读不了，不搬：{e}", flush=True)
        return 0
    if raw.get("version") != OLD_VERSION:
        print("压缩位置旧存盘不是旧版（整张存一个文件的那版）代码写的，不搬", flush=True)
        return 0
    n = 0
    with _lock:
        for path, (run_as, ino, off, hit) in raw.get("files", {}).items():
            p = calls.Path(path)
            if getattr(p, "run_as", None) != run_as or p in _files:
                continue
            _files[p] = {"ino": ino, "off": off, "hit": tuple(hit) if hit else None}
            n += 1
    return n


def save(recent=(), keep=None) -> int:
    """预写调：表里读完了的（记着大小和修改时间）整批写进分块存盘，返回写了几个。缺开头指纹的（从旧存盘搬来的）先整批经小助手读开头补上，
    读不到、换了文件的这次不存。recent 是最近动过的文件（从新到旧），写进热块；keep 给了是这次清点到的全部文件，块里别的去掉。
    写不进去抛 OSError"""
    store = _store[0]
    with _lock:
        snap = {p: dict(st) for p, st in _files.items() if st["off"] and "size" in st}
    need = [p for p, st in snap.items() if "head" not in st]
    for i in range(0, len(need), 500):
        part = need[i:i + 500]
        want = [min(diskcache.HEAD, snap[p]["off"]) for p in part]
        try:
            heads = hostfs.heads_many(list(zip(part, want)))
        except OSError as e:
            print(f"压缩位置存盘：一批 {len(part)} 个读不了开头，这次不存：{e}", flush=True)
            heads = [None] * len(part)
        for p, n, h in zip(part, want, heads):
            if h is None or h[0] != snap[p]["ino"] or len(h[2]) != n:
                snap.pop(p)
                continue
            snap[p].update(head_len=n, head=diskcache.digest(calls.head_key(h[2])))
    items = {_key(p): (diskcache.source(st["ino"], st["size"], st["mtime"], st["off"], st["head_len"], st["head"]), st["hit"])
             for p, st in snap.items()}
    store.put(items)
    if keep is not None:
        store.retain({_key(p) for p in keep})
    store.put_hot([(k, *items[k]) for k in (_key(p) for p in recent) if k in items])
    return len(items)
