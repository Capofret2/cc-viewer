"""公共存盘缓存层：查看器从会话记录这些文件算出来、重启后还要用的结果，统一在这里存、读、核对。

一条缓存对应一个来源文件，键是（文件路径，运行身份），记三样：
- 来源（src）：存的时候这个文件的 inode、大小、修改时间（ns），读到了哪个位置（off），开头一段的长度和指纹（head_len、head）；
- 结果（val）：从这个文件算出来的东西，由用它的模块定，这里只管存取；
- 版本：整种缓存一个版本（用它的模块按自己的代码算），存下的版本不对整种不用。

存法：每种缓存一个目录，条目按键的摘要分进 BUCKETS 个块，每块一个文件（开头一段写格式、种类、版本、条数，
后面按 CHUNK 条一段存）；另有一个热块（最近要用的那些整批一份，启动时只读它）。读的时候一段一段解，段与段之间让出全局锁。
写盘一律先写临时文件再换名；目录里的认领文件（同 calls.claim）说了算，版本不是自己的就不往里写。

核对（check）：一批条目按运行身份分组，先一次问回这批文件此刻的大小、修改时间、inode（hostfs.stat_many）：
inode、大小、修改时间都没变的直接可用；inode 一样、大小或修改时间变了的，再一次把它们开头那段都读回来（hostfs.heads_many）比指纹，
指纹一样、文件不比读到的位置短，就是只往后追加了，结果照用、接着往后读；别的（文件没了、换了、变短、指纹不同、打不开）这一条作废，用到时从头算。

出错一律退回：块读不了、读到一半坏了、版本不对、小助手不认新问法，都当这些条目没存，只记一行日志。所以存盘只影响快慢，不影响结果。
淘汰（哪些条目留在内存里、多久没用就丢）由用它的模块按自己的表做，这里提供「这一条写回盘了没有」的依据：写回以后才能丢。
只用标准库。"""
import hashlib
import os
import pickle
import threading
import time

from core import hostfs

FORMAT = 1
BUCKETS = 256
CHUNK = 200
HOT = "hot"
HEAD = 4096   # 来源里记开头这么多字节的指纹（不够这么长的文件记整个已读的部分）


def _digest(data: bytes) -> str:
    return hashlib.sha1(data).hexdigest()


digest = _digest   # 用它的模块算版本、记开头指纹也用同一种摘要


def _stat_local(path):
    """查看器自己的文件此刻的 (大小, 修改时间 ns, inode)，查不了是 None（同 hostfs.stat_many 的一项）"""
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_size, st.st_mtime_ns, st.st_ino)


def _head_local(path, n):
    """查看器自己的文件此刻的 (inode, 大小, 开头 n 个字节)，打不开是 None（同 hostfs.heads_many 的一项）"""
    try:
        with open(path, "rb") as f:
            st = os.fstat(f.fileno())
            return (st.st_ino, st.st_size, f.read(n))
    except OSError:
        return None


def bucket_of(key) -> int:
    return int(_digest(f"{key[1] or ''}\0{key[0]}".encode())[:8], 16) % BUCKETS


class Store:
    """一种缓存。folder：它的目录（数据目录下）；kind：名字（日志里用）；version：用它的代码的版本；
    head_fn：开头一段 → 拿来比的样子（比如统一入口标记的写法），默认原样；
    local：来源是查看器自己数据目录里的文件（比如回忆索引的正文、浏览器实测的原始记录），核对时直接查，不经小助手（小助手以 Claude 那边的身份读不到它们）。
    这时键的第二项（运行身份）不用，写空串"""

    def __init__(self, folder, kind: str, version: str, head_fn=None, local=False):
        self.folder, self.kind, self.version, self.local = str(folder), kind, version, local
        self.head_fn = head_fn or (lambda b: b)
        self.lock = threading.Lock()   # 同一个块同时只有一个线程在读改写（目录由用它的模块建好、收紧权限；只读借用的不建）

    # ---------- 来源 ----------
    def fingerprint(self, head: bytes) -> str:
        return _digest(self.head_fn(head))

    # ---------- 读写块 ----------
    def _path(self, name) -> str:
        return os.path.join(self.folder, name if isinstance(name, str) else f"b{name:03d}")

    def _read(self, name, slow=False):
        """一个块文件里的条目，一段一段交出来：[(键, 来源, 结果)…]。没有、版本不对是空的；读坏了记一行，交出读坏以前的那些。
        slow：段与段之间让出全局锁（启动时后台读热块用）"""
        try:
            f = open(self._path(name), "rb")
        except FileNotFoundError:
            return
        with f:
            try:
                head = pickle.load(f)
            except Exception as e:
                print(f"{self.kind}存盘：{os.path.basename(self._path(name))} 读不了，这些照常从头算：{e!r}", flush=True)
                return
            if head.get("format") != FORMAT or head.get("version") != self.version:
                return
            while True:
                try:
                    chunk = pickle.load(f)
                except EOFError:
                    return
                except Exception as e:
                    print(f"{self.kind}存盘：{os.path.basename(self._path(name))} 读到一半坏了，后面的照常从头算：{e!r}", flush=True)
                    return
                yield chunk
                if slow:
                    time.sleep(0)

    def _write(self, name, rows: list):
        tmp = f"{self._path(name)}.{os.getpid()}.{threading.get_ident()}.tmp"
        with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as f:
            pickle.dump({"format": FORMAT, "kind": self.kind, "version": self.version, "n": len(rows)}, f,
                        protocol=pickle.HIGHEST_PROTOCOL)
            for i in range(0, len(rows), CHUNK):
                pickle.dump(rows[i:i + CHUNK], f, protocol=pickle.HIGHEST_PROTOCOL)
        os.replace(tmp, self._path(name))

    def get(self, keys) -> dict:
        """这几个键存下的 {键: (来源, 结果)}（没存的不在里面）。按块读，一个块只读一遍"""
        want: dict = {}
        for k in keys:
            want.setdefault(bucket_of(k), set()).add(k)
        out = {}
        for b, ks in want.items():
            for chunk in self._read(b):
                for k, src, val in chunk:
                    if k in ks:
                        out[k] = (src, val)
        return out

    def hot(self):
        """热块里的条目，一段一段交出来（启动时后台读，段之间让出全局锁）"""
        yield from self._read(HOT, slow=True)

    def bucket(self, b: int):
        """第 b 块（0～BUCKETS-1）里的条目，一段一段交出来（后台慢慢读，段之间让出全局锁）"""
        yield from self._read(b, slow=True)

    def put(self, items: dict, drop=()):
        """把 {键: (来源, 结果)} 写进各自的块（块里别的条目照留），drop 里的键从块里去掉。只改用到的那几个块"""
        by: dict = {}
        for k, v in items.items():
            by.setdefault(bucket_of(k), {})[k] = v
        for k in drop:
            by.setdefault(bucket_of(k), {})[k] = None
        with self.lock:
            for b, upd in by.items():
                rows = {}
                for chunk in self._read(b):
                    for k, src, val in chunk:
                        rows[k] = (src, val)
                for k, v in upd.items():
                    if v is None:
                        rows.pop(k, None)
                    else:
                        rows[k] = v
                self._write(b, [(k, s, v) for k, (s, v) in rows.items()])

    def put_hot(self, rows: list):
        """重写热块：[(键, 来源, 结果)…]，先后就是启动时恢复的先后"""
        with self.lock:
            self._write(HOT, rows)

    def retain(self, keep) -> int:
        """预写清点齐了以后用：各块里键不在 keep 里的（会话没了）去掉，返回去掉了几条"""
        gone = 0
        with self.lock:
            for b in range(BUCKETS):
                rows = [r for chunk in self._read(b) for r in chunk]
                left = [r for r in rows if r[0] in keep]
                if len(left) != len(rows):
                    gone += len(rows) - len(left)
                    self._write(b, left)
        return gone

    # ---------- 核对 ----------
    def check(self, rows):
        """rows：[(键, 来源, 结果)…]。交回 [(键, 来源, 结果, 怎样)…]，怎样是 "same"（文件没动过）、"grown"（同一个文件只往后追加了），
        对不上、打不开的不在里面（用到时从头算）。整批：每个身份最多来回两趟（先问大小和修改时间，变了的再读开头）"""
        rows = list(rows)
        if not rows:
            return []
        if self.local:
            paths = [k[0] for k, _, _ in rows]
            stats = [_stat_local(p) for p in paths]
        else:
            paths = [hostfs.Path(k[0], run_as=k[1]) if k[1] else hostfs.Path(k[0]) for k, _, _ in rows]
            try:
                stats = hostfs.stat_many(paths)
            except OSError as e:
                print(f"{self.kind}存盘：一批 {len(rows)} 个文件查不了大小，用到时从头算：{e}", flush=True)
                return []
        out, changed = [], []
        for i, ((k, src, val), st) in enumerate(zip(rows, stats)):
            if st is None:
                continue
            size, mtime, ino = st
            if ino != src["ino"] or size < src["off"]:
                continue
            if size == src.get("size") and mtime == src.get("mtime"):
                out.append((k, src, val, "same"))
            else:
                changed.append(i)
        if changed and self.local:
            heads = [_head_local(paths[i], rows[i][1]["head_len"]) for i in changed]
        elif changed:
            try:
                heads = hostfs.heads_many([(paths[i], rows[i][1]["head_len"]) for i in changed])
            except OSError as e:
                print(f"{self.kind}存盘：一批 {len(changed)} 个文件读不了开头，用到时从头算：{e}", flush=True)
                heads = [None] * len(changed)
            for i, h in zip(changed, heads):
                k, src, val = rows[i]
                if h is None:
                    continue
                ino, size, head = h
                if ino == src["ino"] and size >= src["off"] and len(head) == src["head_len"] and self.fingerprint(head) == src["head"]:
                    out.append((k, src, val, "grown"))
        return out

    def local_source(self, path, off: int, head_len: int) -> dict | None:
        """查看器自己的文件（local）此刻的来源：结果是从它的前 off 个字节算出来的，开头 head_len 个字节记指纹。
        打不开、比 off 短是 None（这一条不存）"""
        h = _head_local(path, head_len)
        if h is None:
            return None
        ino, size, head = h
        if size < off or len(head) != head_len:
            return None
        st = _stat_local(path)
        if st is None or st[2] != ino:
            return None
        return source(ino, st[0], st[1], off, head_len, self.fingerprint(head))   # 大小和修改时间取同一次查的，核对「没动过」时两样才对得上


def source(ino: int, size: int, mtime: int, off: int, head_len: int, head: str) -> dict:
    """一条的来源（见开头）"""
    return {"ino": ino, "size": size, "mtime": mtime, "off": off, "head_len": head_len, "head": head}
