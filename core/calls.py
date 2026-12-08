"""会话记录里的 API 调用：每次调用（一个回复编号）是什么模型、什么时候发的、四个 token 数各多少。

查看器里所有的 token 数都从这里来，只此一处：气泡上的四个数（session.py）、会话的总消耗、账本（users.py）、
拟合额度单价。哪个号发的不在这里，见 api_calls.py。

CLI 把同一条回复按内容块拆成好几行写，每行都抄一份用量，靠前的行可能是流式写到一半的中间数，
所以同一个回复编号的四个数各取见过的最大值（merge）。出错时 CLI 自己补的回复（模型是 <synthetic>）不是真的调用，不算。
子代理的记录在会话旁边的 <会话编号>/subagents/ 里，和主会话合在一起算。

会话文件只会往后追加，每个文件记着读到哪儿，下次只读新增的部分；文件变短了（被改写）就从头再来。
只解析 Claude 回复的行（行里有 "type":"assistant" 和 "usage"），工具结果那种可能有整份文件内容的行不解析。
只用标准库：状态栏脚本也要导入它。可以单独跑：python3 calls.py <会话文件>…
"""
import hashlib
import json
import os
import pickle
import sys
import threading
import time

from core import hostfs
from core import memtrim
from core import peak
from core.hostfs import Path   # 会话记录在运行 Claude 的那个用户名下，一律经它读（见 hostfs.py）

PROJECTS = hostfs.HOME / ".claude" / "projects"   # 各号的 projects 都软链接到这里
FIELDS = (("in", "input_tokens"), ("cw", "cache_creation_input_tokens"),
          ("cr", "cache_read_input_tokens"), ("out", "output_tokens"))


def usage_of(msg: dict) -> dict | None:
    """一行回复里的四个数；这一行没带用量就是 None。"""
    u = msg.get("usage")
    if not u:
        return None
    out = {k: u.get(f) or 0 for k, f in FIELDS}
    # 一小时写入是 cw 的子集，只在有独立 API 价的号上补差价；不改变订阅号的四项计费。
    out["cw1h"] = (u.get("cache_creation") or {}).get("ephemeral_1h_input_tokens") or 0
    return out


def merge(old: dict | None, new: dict) -> dict:
    return {k: max(old.get(k, 0), new.get(k, 0)) for k in old.keys() | new.keys()} if old else dict(new)


def parse(raw: bytes) -> tuple[str, dict] | None:
    """一行会话记录 → (回复编号, {model, ts, use})；不是一次真的调用就是 None。"""
    if (b'"type":"assistant"' not in raw and b'"type": "assistant"' not in raw) or b'"usage"' not in raw:
        return None
    try:
        e = json.loads(raw)
    except ValueError:
        return None
    msg = e.get("message") if e.get("type") == "assistant" else None
    if not isinstance(msg, dict) or not msg.get("id") or msg.get("model") == "<synthetic>":
        return None
    use = usage_of(msg)
    # 按时段计价的模型（DeepSeek）在空闲时段的调用换成单价表里那一条的名字（peak.py）
    model = peak.tag(msg.get("model") or "", e.get("timestamp"))
    native = {"engine": "acp"} if e.get("engine") == "acp" else {}
    return (msg["id"], {"model": model, "ts": e.get("timestamp"), "use": use, **native}) if use else None


CHUNK = 8 << 20   # 大文件分块读，每块这么多字节（session.py、spendmap.py 也用它）


def scan(path: Path, start: int = 0) -> tuple[dict[str, dict], int]:
    """从 start 往后读完整的行：返回这一段里的调用（回复编号 → {model, ts, use}，按出现顺序）和读到了哪儿。
    最后一行可能还没写完，留到下次。分块读：第一次碰到大会话时要从头读几百 MB，一口气读进来内存会冲得很高（见 memtrim.py）。
    读到一半出错，已经读完的那些行照样算数，下次从停下的地方接着读。"""
    calls, off, _ = _scan(path, start)
    return calls, off


HEAD = 4096   # 存盘时记下文件开头这么多字节的指纹，读盘时对一下，认出文件被整个换掉或改写过

# 网页新建的会话第一轮结束后，server.mark_as_cli 把开头的入口标记 sdk-cli 原地换成等长的 cli 写法，只改这几个字节、不动调用。
# 开头对不对得上要先统一成换过的写法再比（head_key）：以前不统一，运行中的实例记着换之前的指纹、一直不重算，每次存盘都写回旧指纹，
# 每次重启预写从头读一遍、新实例起来又从头读一遍
ENTRY_SDK, ENTRY_CLI = b'"entrypoint":"sdk-cli"', b'"entrypoint":    "cli"'   # 一样长，原地换不改文件长度


def head_key(data: bytes) -> bytes:
    """文件开头一段拿来比对的样子：入口标记统一成换过的写法；末尾去掉不够一个标记长的那截（标记可能正好被截在那里，换前换后不一样）。"""
    data = data.replace(ENTRY_SDK, ENTRY_CLI)
    return data[:max(0, len(data) - len(ENTRY_SDK) + 1)]


def _digest(data: bytes) -> str:
    return hashlib.sha1(data).hexdigest()


def _scan(path: Path, start: int = 0, stop: int | None = None) -> tuple[dict[str, dict], int, dict | None]:
    """scan，外加这个文件的 inode 和（从头读时）开头一段的指纹：{ino, head_len, head}，存盘时用（见 _restore）。
    stop 不为 None 就只读到这个位置为止（预写抽查存盘时，从头读到存下的位置对一遍，见 prewarm_cache.py）。"""
    calls: dict[str, dict] = {}
    off, rest, meta = start, b"", None   # off 是 rest 开头在文件里的位置
    try:
        with Path(path).open("rb") as f:
            meta = {"ino": os.fstat(f.fileno()).st_ino}
            f.seek(start)
            pos = start   # 读到了文件的哪儿（stop 用；off 只到最后一个完整行）
            while (stop is None or pos < stop) and (chunk := f.read(CHUNK if stop is None else min(CHUNK, stop - pos))):
                pos += len(chunk)
                data = rest + chunk
                end = data.rfind(b"\n") + 1
                if start == 0 and off == 0 and end:   # 开头那几行已经写完、不会再变（文件只往后追加）
                    n = min(HEAD, end)
                    meta.update(head_len=n, head=_digest(head_key(data[:n])))
                for raw in data[:end].split(b"\n"):
                    if hit := parse(raw):
                        mid, c = hit
                        old = calls.get(mid)
                        calls[mid] = {**c, "ts": old["ts"], "use": merge(old["use"], c["use"])} if old else c
                off, rest = off + end, data[end:]
            fs = os.fstat(f.fileno())   # 读完那一刻的大小和修改时间：存盘以后重启时，这两样都没变就不用再读开头核对（见 diskcache）
            meta.update(size=fs.st_size, mtime=fs.st_mtime_ns)
    except OSError:
        pass
    memtrim.read(off - start)
    return calls, off, meta


_files: dict[Path, dict] = {}   # 文件 → {off 读到哪儿, calls 回复编号 → {model, ts, use}, ino, head_len, head、size、mtime（存盘用），used 最近用到的时刻、saved 写回盘时读到的位置（淘汰用）}
_lock = threading.Lock()
# 路径字符串 → (Path, _files 里那一份)：统一汇总（agg.py）拿清点里的字符串路径问读到哪儿（read_pos），不用一个个构造 Path
_by_str: dict[str, tuple] = {}


def _put(path: Path, st: dict) -> dict:
    _files[path] = st
    _by_str[str(path)] = (path, st)
    return st


def read_pos(s: str) -> int:
    """这个文件（清点里的字符串路径）调用表已经读到哪儿，没读过是 0。_files 被清掉、换成新的一份时认得出（比的是那一份本身）"""
    hit = _by_str.get(s)
    if hit is None or _files.get(hit[0]) is not hit[1]:
        return 0
    return hit[1]["off"]


def file_calls(path: Path, size: int | None = -1) -> dict[str, dict]:
    """这个文件里的全部调用（读新增的部分并进缓存）。size 是调用的地方已经查好的大小（None 是查不了），不给就自己查。
    只读到这个大小为止：以前一律读到文件此刻的末尾，内容比调用的地方记下的依据新，
    按依据缓存的花费（users._own、_spent_key、_cost_key）在正在写的会话上就和清空重算的对不上。
    别处已经读得更远时照给已读的全部，所以 file_sizes 交出的大小是清点大小和已读位置里大的那个，依据和内容还是同一个位置"""
    st = _file_calls(path, size)
    if (hit := _files.get(path)) is not None:
        hit["used"] = time.monotonic()   # 淘汰看它（_evict）
    return st


def _file_calls(path: Path, size: int | None = -1) -> dict[str, dict]:
    st = _files.get(path)
    given = size != -1
    if not given:
        try:
            size = Path(path).stat().st_size
        except OSError:
            size = None
    if size is None:
        return st["calls"] if st else {}
    # 重启以前存下的（见「存盘」），接着往后读。多半已经由 prefetch、preload_all 在锁外恢复好了，这里只兜没恢复过的；
    # 恢复过、对不上或没存过的（_tried）不再读第二遍
    if st is None and _disk_dir is not None and path not in _tried:
        _tried.add(path)
        if (st := _restore(path)) is not None:
            _put(path, st)
    if st and size < st["off"] and given:   # 给的大小是清点那一刻的，这期间别处已经读得更远了：已读的照给，当场再查一次只为认出真变短了
        try:
            real = Path(path).stat().st_size
        except OSError:
            return st["calls"]
        if real >= st["off"]:
            return st["calls"]
        size = real
    if not st or size < st["off"]:
        st = _put(path, {"off": 0, "calls": {}})
    if size > st["off"]:
        new, off, meta = _scan(path, st["off"], size)
        if meta and st.get("ino", meta["ino"]) != meta["ino"]:   # 同一个路径换成了别的文件：接着旧位置读是错的，从头来
            st = _put(path, {"off": 0, "calls": {}})
            new, off, meta = _scan(path, 0, size)
        st["off"] = off
        if meta:
            st.update(meta)
        for mid, c in new.items():
            old = st["calls"].get(mid)
            st["calls"][mid] = {**c, "ts": old["ts"], "use": merge(old["use"], c["use"])} if old else c
        _dirty.add(path)
    return st["calls"]


# ---------- 存盘 ----------
# 重启以后查看器账号第一次打开「全部会话」，要把全组几千个会话和子代理文件（十几 GB）从头读一遍才拿得到调用，单独实测 46 秒，
# 这期间它还占着全局锁拖慢所有请求。所以每个文件读到哪儿、里面的调用存在数据目录里，重启后先读存下的，再从存下的位置接着往后读。
# 存法、核对都走公共存盘缓存层（diskcache.py：分块存、热块启动时读、成批经小助手核对）：一条是一个文件，
# 来源是读完那一刻的 inode、大小、修改时间、读到的位置、开头一段的指纹，结果是回复编号 → 调用。只有查看器打开（enable_disk），状态栏脚本导入时不存不读。
# 存下的对不上就当没存、从头读：代码改了（按 calls.py、peak.py 整个文件算的版本）、文件换了 inode、
# 文件比存的时候短、开头一段的指纹变了（被改写过；mark_as_cli 原地换入口标记不算，见 head_key）。
# 版本故意按整个文件算、不像花费存盘那样只看相关的代码（codever.py）：这里读出的调用直接进账本，宁可多作废、多读一遍，
# 不能有漏算的代码让旧结果进账（账本要谨慎）。重启前会先预写（prewarm_cache.py），多读的那一遍旧实例还在照常服务。
# 用 pickle：数据目录只有查看器自己读写，缓存目录再收紧成 0700、文件 0600
SAVE_SECS = 120
IDLE_SECS = 1800   # 这么久没用到、改动也写回盘了的文件，调用表从内存里丢掉（_evict），再用到时从盘上读回、接着往后读
RECENT_DAYS = 2    # 预写把最近这么多天动过的文件写进热块（write_hot），启动时只先恢复它们，别的用到再从各自的块里读
REST_DELAY = 180   # 热块之外的等起来这么久再在后台恢复（_preload_rest）：重启后各跑一趟的后台活大多在三分钟内做完，不和它们抢全局锁
rest_thread: threading.Thread | None = None   # 热块之外的后台恢复线程（preload_all 起的）：gcfreeze 等它读完再冻一次（server.py 交过去）
REST_PAUSE = 0.2   # 恢复热块之外的那些时，每恢复完一块歇这么久
REST_HOOKS: list = []   # 热块之外的每恢复进来一段，交给这些回调 [(会话文件, (大小, 修改时间 ns, inode))]，只给文件没动过的主会话；冷热（side.warm_heat）登记在这里
_store_obj = None
VERSION = None   # enable_disk 时算；状态栏脚本不存盘，不用算
_disk_dir = None
_dirty: set = set()
_disk_lock = threading.Lock()   # 存盘只许一个线程在做


def enable_disk(folder):
    """查看器启动时调：调用表存在 folder 里（数据目录下），并开一个线程每 SAVE_SECS 秒把变了的写下去。"""
    global _disk_dir, VERSION
    # 版本连 peak.py 一起算：节假日表改了，存下的调用里打的时段标记也要重打。自己的源码以自己的身份读（代码目录不给 Claude 那边的用户读）
    with open(__file__, "rb") as src, open(peak.__file__, "rb") as pk:
        VERSION = _digest(src.read() + pk.read())
    os.makedirs(folder, mode=0o700, exist_ok=True)
    os.chmod(folder, 0o700)
    _disk_dir = str(folder)
    claim(_disk_dir, VERSION)
    with os.scandir(_disk_dir) as it:   # 上次写到一半就退出（被杀、崩溃）留下的临时文件，清掉
        for e in it:
            if e.name.endswith(".tmp"):
                try:
                    os.remove(e.path)
                except OSError:
                    pass
    threading.Thread(target=_saver, name="calls-save", daemon=True).start()


def _store():
    """公共存盘缓存层里调用表那一种；没开存盘是 None。借用存盘的（回忆）只设了 _disk_dir 和 VERSION，用到时才建"""
    global _store_obj
    if _disk_dir is None:
        return None
    if _store_obj is None or _store_obj.folder != _disk_dir or _store_obj.version != VERSION:
        from core import diskcache
        _store_obj = diskcache.Store(_disk_dir, "调用表", VERSION, head_key)
    return _store_obj


# 存盘目录归哪个版本的代码写：最后一个 enable_disk 的说了算（目录里的 CLAIM 文件）。重启前预写（新代码）先认领，
# 旧实例照旧每 SAVE_SECS 秒、关服务时存盘，以前会用旧版本号把预写刚存好的又盖回去，新实例起来只好再冷读一遍；
# 所以写之前先看还是不是自己的，不是就不写了，留给新代码
CLAIM = "VERSION"
_yielded: set = set()   # 已经说过「让给新代码」的存盘目录，同一句只说一次


def claim(folder: str, version: str):
    """认领这个存盘目录：以后只有这个版本的代码往里写（见 still_mine）。"""
    tmp = os.path.join(folder, f"{CLAIM}.{os.getpid()}.tmp")
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        f.write(version)
    os.replace(tmp, os.path.join(folder, CLAIM))


def still_mine(folder: str, version: str) -> bool:
    """存盘目录还归这个版本的代码：认领文件读不了也当是自己的，照旧写（不能因为它坏了就一直不存）。"""
    try:
        with open(os.path.join(folder, CLAIM)) as f:
            owner = f.read().strip()
    except OSError:
        return True
    if owner and owner != version:
        if folder not in _yielded:
            _yielded.add(folder)
            print(f"存盘目录 {folder} 已被新版本的代码认领（{owner[:12]}，这边是 {version[:12]}）：这边不再往里写", flush=True)
        return False
    return True


def _key(path: Path) -> tuple:
    return (str(path), getattr(path, "run_as", None))


def _entry(src: dict, val: dict) -> dict:
    """存下的一条 → _files 里的一项；从盘上读回的算已经写回盘了（saved），淘汰时不用再写"""
    return {"off": src["off"], "calls": val, "ino": src["ino"], "head_len": src["head_len"], "head": src["head"],
            "size": src["size"], "mtime": src["mtime"], "saved": src["off"], "used": time.monotonic()}


def _restore_many(paths) -> dict:
    """这几个文件存下的调用表成批读回、成批核对，对得上的交回 {文件: _files 里的一项}。不碰 _files，不用拿 _lock"""
    store = _store()
    if store is None or not paths:
        return {}
    by_key = {_key(p): p for p in paths}
    got = store.get(by_key)
    ok = store.check([(k, src, val) for k, (src, val) in got.items()])
    return {by_key[k]: _entry(src, val) for k, src, val, _ in ok}


def _restore(path: Path) -> dict | None:
    """读这个文件存下的调用表，对得上就交回去（同 _files 里的一项），对不上或没存过是 None。不碰 _files，不用拿 _lock。"""
    return _restore_many([path]).get(path)


# 重启后存盘是用到一个恢复一个，以前恢复（pickle.load，加上经小助手打开文件核对开头）是在 file_calls 里、拿着 _lock 做的：
# 几万个文件这样一个个恢复，所有要调用表的请求（冷热、额度、算账、侧边栏）都排在这把锁后面，
# 重启后请求能等上一两分钟。所以恢复挪到锁外：prefetch 给要用的那几个先恢复好，
# preload_all 启动时在后台把存下的整批恢复进来；锁里只把恢复好的放进 _files，已经有了（别处读得更新）就扔掉这份
_tried: set = set()   # 已经恢复过（成了、对不上、没存过）的文件，不再读第二遍；只在 _lock 里改


def _adopt(path: Path, st: dict | None):
    with _lock:
        if path in _tried:
            return
        _tried.add(path)
        if st is not None and path not in _files:
            _put(path, st)


def prefetch(paths):
    """把这几个文件存下的调用表在锁外恢复好（成批读块、成批核对），之后拿着 _lock 调 file_calls 就不用在锁里恢复。没开存盘、已经恢复过的跳过。"""
    if _disk_dir is None:
        return
    todo = [p for p in paths if p not in _tried and p not in _files]
    if not todo:
        return
    got = _restore_many(todo)
    with _lock:
        for p in todo:
            if p in _tried:
                continue
            _tried.add(p)
            if (st := got.get(p)) is not None and p not in _files:
                _put(p, st)


def one_file(path: Path) -> dict[str, dict]:
    """一个文件里的全部调用（拷一份交回去，调的地方随便用）：大小在锁外经小助手查、存盘在锁外恢复，锁里只读新增的部分。
    冷热（server.heat_last）、预测拦截（reserve.next_cost）、会话摘要挑候选用；以前它们拿着 _lock 调 file_calls(path)，
    查大小那一趟跨用户来回也算在锁里"""
    path = Path(path)
    try:
        size = path.stat().st_size
    except OSError:
        size = None
    prefetch((path,))
    with _lock:
        return dict(file_calls(path, size))


def _src(st: dict) -> dict:
    from core import diskcache
    return diskcache.source(st["ino"], st["size"], st["mtime"], st["off"], st["head_len"], st["head"])


def write_hot(entries) -> int:
    """预写用：entries 是最近 RECENT_DAYS 天动过的 [(会话文件, 运行身份)]（从新到旧），它们读好的调用表整批写进热块，返回写了几个。
    启动时只先恢复热块里的（preload_all），开头指纹、大小还没记下的不写（用到时照常从各自的块里读）"""
    rows = []
    for s, who in entries:
        p = Path(s, run_as=who)
        with _lock:
            st = _files.get(p)
            if not st or not st["off"] or any(k not in st for k in ("ino", "head", "size", "mtime")):
                continue
            rows.append((_key(p), _src(st), dict(st["calls"])))
    _store().put_hot(rows)
    return len(rows)


def retain(keep) -> int:
    """预写清点齐了以后用：块里会话已经没了的条目去掉（keep 是这次清点到的全部 (文件, 运行身份)），返回去掉了几条"""
    return _store().retain(set(keep))


def _old_format_cleanup(folder: str):
    """以前一个文件一份的小存盘（*.pkl）和它的清单、成批文件，换成分块存以后没人再读，后台慢慢删掉"""
    n = 0
    try:
        with os.scandir(folder) as it:
            names = [e.path for e in it if e.name.endswith(".pkl") or e.name in ("MANIFEST", "RECENT")]
    except OSError:
        return
    for name in names:
        try:
            os.remove(name)
            n += 1
        except OSError:
            pass
        if n % 500 == 0:
            time.sleep(0.05)
    if n:
        print(f"调用表存盘：删掉了旧的一文件一份的存盘 {n} 个", flush=True)


def preload_all():
    """启动时在后台把热块里的调用表恢复进来（在它自己的线程里调）：一段一段读热块（段之间让出全局锁），每段成批核对，
    全部在锁外备好，最后只拿一次 _lock 整批放进去（备的这段时间里别处已经恢复或读过的不放）。对不上、打不开的不放，用到时从各自的块里读、从头算。
    热块之外的用到时再读（prefetch、file_calls）。做完在后台删掉以前一个文件一份的旧存盘"""
    global rest_thread
    store = _store()
    if store is None:
        return
    t = time.monotonic()
    ready, seen = [], 0
    for chunk in store.hot():
        todo = [r for r in chunk if (p := Path(r[0][0], run_as=r[0][1])) not in _tried and p not in _files]
        seen += len(chunk)
        for k, src, val, _ in store.check(todo):
            ready.append((Path(k[0], run_as=k[1]), _entry(src, val)))
    n = 0
    with _lock:
        for p, st in ready:
            if p in _tried or p in _files:
                continue
            _tried.add(p)
            _put(p, st)
            n += 1
    print(f"调用表存盘：启动时后台恢复了 {n} 个文件（热块里最近 {RECENT_DAYS} 天动过的 {seen} 个，对不上或打不开的 {seen - len(ready)} 个用到时从头读），"
          f"用了 {time.monotonic() - t:.1f} 秒", flush=True)
    threading.Thread(target=_old_format_cleanup, args=(_disk_dir,), name="calls-cleanup", daemon=True).start()
    rest_thread = threading.Thread(target=_preload_rest, name="calls-rest", daemon=True)
    rest_thread.start()


def _preload_rest():
    """热块之外存下的调用表，等热身大多做完（REST_DELAY）以后在后台一块一块恢复进来：同 preload_all，锁外读、成批核对，锁里只放进去。
    只恢复热块时，侧边栏翻到旧会话，每张卡片都要把它所在的整块解开才拿得到最后一次调用，一页几十张就要解几十块，全局锁被占满。
    恢复进来的照常按 IDLE_SECS 淘汰；冷热要的那几样由 REST_HOOKS 另外记下，淘汰了也不用再解块"""
    store = _store()
    if store is None:
        return
    from core import diskcache
    time.sleep(REST_DELAY)
    t, n, seen = time.monotonic(), 0, 0
    for b in range(diskcache.BUCKETS):
        for chunk in store.bucket(b):
            seen += len(chunk)
            todo = [r for r in chunk if (p := Path(r[0][0], run_as=r[0][1])) not in _tried and p not in _files]
            ready = [(Path(k[0], run_as=k[1]), _entry(src, val), how) for k, src, val, how in store.check(todo)]
            fresh = []
            with _lock:
                for p, st, how in ready:
                    if p in _tried or p in _files:
                        continue
                    _tried.add(p)
                    _put(p, st)
                    n += 1
                    if how == "same" and "/subagents/" not in str(p):
                        fresh.append((p, (st["size"], st["mtime"], st["ino"])))
            for hook in REST_HOOKS:
                try:
                    hook(fresh)
                except Exception as e:
                    name = getattr(hook, "__name__", repr(hook))
                    print(f"调用表存盘：后台恢复的一段交给 {name} 出错（这一段的冷热用到时照常现算）：{type(e).__name__}: {e}", flush=True)
        time.sleep(REST_PAUSE)
    print(f"调用表存盘：热块之外的后台恢复了 {n} 个文件（块里看了 {seen} 个），用了 {time.monotonic() - t:.1f} 秒", flush=True)


def save_dirty() -> int:
    """把读过新内容的那些文件的调用表写下去，返回写了几个。先在锁里抄一份，写盘在锁外（几十 MB 的 pickle 要零点几秒）。"""
    if _disk_dir is None:
        return 0
    if not still_mine(_disk_dir, VERSION):
        return 0
    with _disk_lock:
        with _lock:
            todo = [(p, _files[p], {**_files[p], "calls": dict(_files[p]["calls"])}) for p in _dirty
                    if p in _files and _files[p]["off"] and "ino" in _files[p]]
            _dirty.clear()
        t, items, live = time.monotonic(), {}, []
        for p, orig, st in todo:
            if "head" not in st or "mtime" not in st:   # 第一次读到它时开头一行还没写完、没记下指纹，或者读到一半出错没记下大小：这里补一次
                try:
                    with Path(p).open("rb") as f:
                        fs = os.fstat(f.fileno())
                        if fs.st_ino != st["ino"]:
                            continue   # 已经换成别的文件了，下次读到时会从头来
                        head = f.read(min(HEAD, st["off"]))
                except OSError:
                    continue
                if "head" not in st:
                    st.update(head_len=len(head), head=_digest(head_key(head)))
                if "mtime" not in st:   # 修改时间记得比读完那一刻晚，最多让下次核对多读一回开头，不会认错
                    st.update(size=fs.st_size, mtime=fs.st_mtime_ns)
            items[_key(p)] = (_src(st), st["calls"])
            live.append((orig, st["off"]))
        try:
            _store().put(items)
        except OSError as e:
            print(f"调用表存盘没写成（{len(items)} 个文件，下一圈再试）：{e}", flush=True)
            with _lock:
                _dirty.update(p for p, _, _ in todo)
            return 0
        with _lock:
            for orig, off in live:
                orig["saved"] = off   # 写回盘时读到这里；之后又读了新内容的会再进 _dirty，saved 比 off 小，淘汰时不丢
        if time.monotonic() - t > 1:
            print(f"调用表存盘：写了 {len(items)} 个文件，用了 {time.monotonic() - t:.1f} 秒", flush=True)
        return len(items)


def _evict(now: float | None = None) -> int:
    """内存里 IDLE_SECS 没用到、改动也写回盘了的文件，调用表丢掉（再用到时从盘上读回、核对、接着往后读，和没丢过一样），返回丢了几个"""
    now = time.monotonic() if now is None else now
    n = 0
    with _lock:
        for p, st in list(_files.items()):
            if p in _dirty or st.get("saved") != st["off"] or now - st.get("used", now) < IDLE_SECS:
                continue
            del _files[p]
            _by_str.pop(str(p), None)
            _tried.discard(p)
            n += 1
    return n


def _saver():
    while True:
        time.sleep(SAVE_SECS)
        try:
            save_dirty()
            if (n := _evict()) >= 100:
                print(f"调用表：{n} 个文件 {IDLE_SECS // 60} 分钟没用到，从内存里丢掉了（存盘里还有，用到时读回）", flush=True)
        except Exception as e:
            print(f"调用表存盘出错：{type(e).__name__}: {e}", flush=True)


TREE = ("*/*.jsonl", "*/*/subagents/*.jsonl")   # projects 底下的会话文件和子代理文件


class Snapshot:
    """一次清点到的 projects 底下全部会话和子代理文件的大小、修改时间（hostfs.tree，一个根目录一趟）。
    总览要给几百张卡片各查一遍主会话和子代理文件变没变（几千个文件），经小助手一个个问要好几秒；
    同一次请求里改从这里拿，和当场一个个去问是同一回事。清点里没有的主会话（清点以后才出现的、那个根目录没清点成的）照旧一个个问。"""

    def __init__(self):
        self.stats: dict[str, list] = {}   # 路径 → [大小, 修改时间]
        self.subs: dict[str, list[str]] = {}   # 会话目录（主会话文件去掉 .jsonl）→ 里面 subagents/ 下的文件名
        # 清点成了的根目录 → 会话编号 → 主会话文件相对根目录的路径（find_in 按编号找会话用，不用再一个个去问）
        self.mains: dict[str, dict[str, str]] = {}
        # 清点成了的根目录 → 全部主会话文件（工作区/编号.jsonl），先后同清点。同一个编号在两个工作区里各有一份时 mains 只记一份，
        # 这里两份都在（全部会话按目录列卡片用，server.overview_dirs，不用把连子代理在内的整份清点扫一遍）
        self.listed: dict[str, list[str]] = {}

    def add(self, stats: dict[str, list]):
        self.stats.update(stats)
        for s in stats:
            folder, name = s.rsplit("/", 1)
            if folder.endswith("/subagents"):
                self.subs.setdefault(folder[:-len("/subagents")], []).append(name)

    def has(self, path) -> bool:
        return str(path) in self.stats


def snapshot(roots) -> Snapshot:
    """清点这几个 projects 根目录。哪个根目录清点不成（比如独立环境的小助手还是旧的拷贝），那里的会话就照旧一个个问，结果一样，只是慢些。"""
    snap = Snapshot()
    for root in roots:
        try:
            stats = hostfs.tree(root, TREE)
        except OSError as e:
            print(f"清点 {root} 没成，那里的会话改成一个个查：{e}", flush=True)
            continue
        snap.add(stats)
        base, mains = str(root).rstrip("/") + "/", snap.mains.setdefault(str(root), {})
        listed = snap.listed.setdefault(str(root), [])
        for s in stats:
            rel = s[len(base):] if s.startswith(base) else ""
            if rel.count("/") == 1 and rel.endswith(".jsonl"):   # 工作区/编号.jsonl，子代理的在更深一层
                mains.setdefault(rel.rsplit("/", 1)[1][:-len(".jsonl")], rel)
                listed.append(rel)
    return snap


def files_of(main: Path, snap: Snapshot | None = None) -> list[Path]:
    """主会话的文件，加上它的子代理文件。给了清点结果、里面又有这个会话时，子代理文件从清点里拿，不再去找。"""
    main = Path(main)
    if snap is not None and snap.has(main):
        folder = main.with_suffix("")
        return [main, *sorted(folder / "subagents" / name for name in snap.subs.get(str(folder), ()))]
    return [main, *sorted(main.with_suffix("").glob("subagents/*.jsonl"))]


def file_sizes(main: Path, snap: Snapshot | None = None) -> list[tuple[Path, int | None]]:
    """会话（主会话加子代理）的每个文件和它的大小，查不了的是 None。大小是清点（或当场查）到的和调用表已经读到的位置里大的那个：
    file_calls 给了大小就只读到这里，别处已经读得更远时交出的是已读的全部，按这个大小记的依据才和内容是同一个位置"""
    out = []
    for p in files_of(main, snap):
        hit = snap.stats.get(str(p)) if snap is not None and snap.has(main) else None
        if hit is not None:
            size = hit[0]
        else:
            try:
                size = p.stat().st_size
            except OSError:
                out.append((p, None))
                continue
        st = _files.get(p)
        out.append((p, st["off"] if st is not None and st["off"] > size else size))
    return out


def calls_of(sizes: list[tuple[Path, int | None]]) -> dict[str, dict]:
    """file_sizes 列出的这些文件里的全部调用：回复编号 → {model, ts, use}。"""
    out: dict[str, dict] = {}
    prefetch(p for p, size in sizes if size is not None)   # 存盘在锁外先恢复（见 prefetch）
    with _lock:
        for p, size in sizes:
            out.update(file_calls(p, size))
    # 归属可能比回复晚到：取出时才选账号价，不把尚未认主的结果固化进调用缓存。
    from core import api_calls
    from core import rates
    from ledger import platform_costs
    platform_costs.ensure_prices()
    result = {}
    for mid, c in out.items():
        account = api_calls.INDEX.account(mid)
        model = rates.billing_model(c["model"], account)
        if c.get("engine") == "acp":
            # 原生渠道未定价不能套同名Claude/GPT订阅价；旧记录没归属也明确标成未定价，不凭当前账号补历史。
            model = rates.native_model(c['model'], account, c['ts'])
        result[mid] = {**c, "model": model,
                       "use": platform_costs.quote(mid, account, c["model"], c["use"])}
    return result


def session_calls(main: Path | str, snap: Snapshot | None = None) -> dict[str, dict]:
    """一个会话（主会话加子代理）的全部调用：回复编号 → {model, ts, use}。"""
    return calls_of(file_sizes(Path(main), snap))


_where: dict[Path, dict[str, Path]] = {}   # 运行身份及会话根目录 → 编号 → 文件，不能跨用户共用索引
_where_lock = threading.Lock()


def find(sid: str) -> Path | None:
    """按会话所属身份查索引；未命中才重列该环境的工作区，不扫描别人的目录。"""
    from private import isolation
    env = isolation.for_sid(sid)
    root = env.projects if env else PROJECTS
    p = _where.get(root, {}).get(sid)
    if p is not None and p.exists():
        return p
    with _where_lock:
        found: dict[str, Path] = {}
        for q in root.glob("*/*.jsonl"):
            found.setdefault(q.stem, q)
        _where[root] = found
    return found.get(sid)


def find_in(snap: Snapshot | None, sid: str) -> Path | None:
    """和 find 一样按会话所属身份找文件，但从一次清点（snapshot）里拿：余额看板、用户管理要给几百个会话各找一遍，
    经小助手一个个确认、找不到就重列整个环境，几千个会话的实例要十几秒。那个根目录清点成了、里面没有，就是没有；
    没清点成（或者没给清点结果）照旧 find。路径从根目录对象拼出来，独立环境的照样带着那个环境的身份"""
    from private import isolation
    env = isolation.for_sid(sid)
    root = env.projects if env else PROJECTS
    mains = snap.mains.get(str(root)) if snap is not None else None
    if mains is None:
        return find(sid) or native_file(sid)
    rel = mains.get(sid)
    return root / rel if rel else native_file(sid)


def native_file(sid: str) -> Path | None:
    """纯反重力会话的记录文件（convo.acp_viewer.mirror_file）：它在 agy 的镜像目录里、不在 Claude 的会话目录，
    按编号找（find、find_in、统一汇总的 agg.lookup）都找不到，账本就会把这些会话列成「找不到记录」而漏计。
    只认本进程里已知的反重力会话（acp_viewer.KNOWN），
    别的会话一次集合查找就回 None；没加载反重力的进程（状态栏脚本这类）没有这个模块，照旧 None"""
    av = sys.modules.get("convo.acp_viewer")
    return av.mirror_file(sid) if av is not None and hasattr(av, "mirror_file") else None


def by_model(calls) -> dict[str, dict]:
    """一串调用按模型加起来：{模型: {in, cw, cr, out, n 几次}}，前端换算成点数。"""
    out: dict[str, dict] = {}
    for c in calls:
        tot = out.setdefault(c["model"], {**dict.fromkeys(c["use"], 0), "n": 0})
        for k, v in c["use"].items():
            tot[k] = tot.get(k, 0) + v
        tot["n"] += 1
    return out


if __name__ == "__main__":
    for a in sys.argv[1:]:
        print(a, by_model(session_calls(a).values()))
