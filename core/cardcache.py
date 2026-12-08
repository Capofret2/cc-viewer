"""总览卡片要冷读的两样：会话标题（记着上次读到哪，文件长了只补读新写的那截）、是不是第一句话就被钩子拦下的空会话（只有一两 KB 的小文件，整份读），
连同它们的存盘。

标题以前只在文件末尾 64K 里找：会话一轮会写进几百 K 的请求内容和工具结果，最近一条名字记录常被挤出这一截，
侧边栏找不到名字就退回显示文件名（会话编号），标签页整份解析却是对的。现在和标签页一样认整份记录里最近的：
第一次读一个文件从末尾往回找，遇到手动起的名字就停（它就是最近的），没有的话找到别的标题以后再至少往回看 COLD 那么多；
以后记着读到的位置，只补读追加的部分。扫描状态单独按 SCAN_V 存盘，cardcache.py 别处改了也不作废，免得每次都冷读一大截。

以前这两样只缓存在内存里（server 的 lru_cache），重启就没了：重启后第一次打开「全部会话」要把每个会话文件的末尾 64K 读一遍，
会话文件一多就要读很久。所以和调用表一样存盘、重启前预写（prewarm_cache.py），
新实例起来直接读回（会话管理要的东西也放进预写）。
每一项按文件的修改时间和大小校验，两样都对得上才用，对不上就当场现读、换掉；代码（整个 cardcache.py）改过，存盘整份不用、照旧现读，
日志里写一行。读回来的只是省掉一次读文件，结果和现读一模一样，所以不像调用表那样要抽查。
存盘是数据目录 card_cache/cards.pkl 一个文件（几千项也就几百 K），目录 0700、文件 0600；谁往里写按 calls.claim 那套认领：
重启前预写的新代码一认领，还在跑的旧实例就不再往里写，不会拿旧版本把它盖掉。
路径带着运行身份（hostfs.Path 的 run_as），键是「身份 + 路径」，和调用表存盘一样，两个实例、独立环境都各认各的。
"""
import hashlib
import json
import os
import pickle
import threading
import time

from core import calls

BLOCKED_HEAD = "UserPromptSubmit operation blocked by hook:"   # CLI 记「提交前的钩子拦下了这句话」的固定开头
COLD = 1_000_000  # 第一次读标题时往回找：遇到手动起的名字就停，没有的话找到别的标题以后至少看到离末尾这么远（比这更早、后来又没再写过的名字认不到）
CHUNK = 1 << 20   # 读标题时每次读这么多字节
SCAN_V = 1        # 标题扫描状态的存法；改了扫描的认法要加一，存下的扫描状态才作废
MARKS = (b'"custom-title"', b'"ai-title"', b'"last-prompt"')   # 含标题的几种行，别的行不解析
SMALL = 16_000   # 被拦下的空会话只有一两 KB，比这大的不用读
SAVE_SECS = 120
NAME = "cards.pkl"

VERSION = None   # enable_disk 时算；不存盘的用法（测试、脚本）不用算
_disk_dir = None
_items: dict = {}   # (身份, 路径字符串) → [修改时间, 大小, 标题（还没读是 None）, 是不是被拦下的空会话（还没读是 None）]
_scans: dict = {}   # (身份, 路径字符串) → [inode, 读到的位置（只算完整的行）, 最近的手动名字, 最近的自动标题, 最近一句话的前 60 字]；文件变了也留着，接着往后补读
_lock = threading.Lock()
_dirty = False
stats = {"hit": 0, "read": 0}   # 读回来直接用的、现读的各几次（测试看）


def _key(path) -> tuple[str, str]:
    return (getattr(path, "run_as", None) or "", str(path))


def _entry(path, mtime: float, size: int) -> list:
    """这个文件对得上的那一项；没有、或者修改时间和大小有一样对不上，就换成一项空的（下面现读再填）。"""
    k = _key(path)
    with _lock:
        e = _items.get(k)
        if e is None or e[0] != mtime or e[1] != size:
            e = _items[k] = [mtime, size, None, None]
        return e


def _fill(e: list, i: int, value):
    global _dirty
    with _lock:
        e[i] = value
        _dirty = True


def title(path, mtime: float, size: int) -> str:
    """会话标题：手动改的名字优先，其次是最近的自动标题，都没有就用最后一句用户说的话（和标签页整份解析出来的一样）。
    修改时间、大小对得上直接用记下的；对不上就从上次读到的位置往后补读。读不了文件照样抛 OSError（不记下）。"""
    e = _entry(path, mtime, size)
    if e[2] is not None:
        stats["hit"] += 1
        return e[2]
    stats["read"] += 1
    k = _key(path)
    with _lock:
        old = _scans.get(k)
    s = _scan(path, list(old) if old else None)
    with _lock:
        _scans[k] = s
    t = _pick(s)
    _fill(e, 2, t)
    return t


def read_title(path) -> str:
    """整份记录的标题（不缓存、不记扫描状态，测试对照用）：往回一直找到手动起的名字或者文件开头。"""
    with path.open("rb") as f:
        return _pick(_cold(f, None))


def _pick(s) -> str:
    return s[2] or s[3] or s[4]


def _scan(path, s):
    """接着上次的扫描状态 s 往后补读；没有、文件换过（inode 不同）或者变短了（整份重写过）就从末尾往回冷读。"""
    with path.open("rb") as f:
        st = os.fstat(f.fileno())
        if s and s[0] == st.st_ino and s[1] <= st.st_size:
            return _forward(f, s)
        return _cold(f, COLD)


def _meta(line: bytes):
    """含标题的那几种行解析出来；别的行（绝大多数）不解析，返回 None。"""
    if not any(m in line for m in MARKS):
        return None
    try:
        d = json.loads(line)
    except ValueError:
        return None
    return d if isinstance(d, dict) else None


def _forward(f, s):
    """从 s 记的位置往后读到末尾，后写的盖掉先写的。只认完整的行：最后半行可能正在写，位置停在它前面，下次再读。"""
    pos = s[1]
    f.seek(pos)
    rest = b""
    while chunk := f.read(CHUNK):
        lines = (rest + chunk).split(b"\n")
        rest = lines.pop()
        for line in lines:
            if (d := _meta(line)) is not None:
                s[2] = d.get("customTitle") or s[2]
                s[3] = d.get("aiTitle") or s[3]
                s[4] = (d.get("lastPrompt") or "")[:60] or s[4]
        pos += len(chunk)
    s[1] = pos - len(rest)
    return s


def _last_newline(f, size: int) -> int:
    """最后一个换行之后的位置（之后那半行可能正在写）；一个换行都没有是 0。"""
    pos = size
    while pos > 0:
        start = max(0, pos - CHUNK)
        f.seek(start)
        i = f.read(pos - start).rfind(b"\n")
        if i >= 0:
            return start + i + 1
        pos = start
    return 0


def _cold(f, limit):
    """从末尾往回找，先遇到的就是最近的：遇到手动起的名字就停；limit 不是 None 时，已经有自动标题或最后一句、又往回看了 limit 那么多也停。
    返回扫描状态，位置记在最后一个换行之后，以后从那里往后补读。"""
    st = os.fstat(f.fileno())
    end = _last_newline(f, st.st_size)
    s = [st.st_ino, end, "", "", ""]
    pos, carry = end, b""
    while pos > 0:
        start = max(0, pos - CHUNK)
        f.seek(start)
        lines = (f.read(pos - start) + carry).split(b"\n")
        pos = start
        carry = lines.pop(0) if start else b""   # 这一块开头的半行，接到更前面那块后面再认
        for line in reversed(lines):
            if (d := _meta(line)) is None:
                continue
            if d.get("customTitle"):
                s[2] = d["customTitle"]
                return s
            s[3] = s[3] or d.get("aiTitle") or ""
            s[4] = s[4] or (d.get("lastPrompt") or "")[:60]
        if limit is not None and (s[3] or s[4]) and end - pos >= limit:
            break
    return s


def blocked(path, mtime: float, size: int) -> bool:
    """第一句话就被提交前的钩子拦下、此后再没人说过话的会话（见 server.blocked_empty）。"""
    if size > SMALL:
        return False
    e = _entry(path, mtime, size)
    if e[3] is not None:
        stats["hit"] += 1
        return e[3]
    stats["read"] += 1
    b = read_blocked(path)
    _fill(e, 3, b)
    return b


def read_blocked(path) -> bool:
    """记录里只有排队和一条拦下的系统提示，没有用户、助手说的话。读不了当作不是（和以前一样，也记下）。"""
    found = False
    try:
        with path.open("rb") as f:
            for line in f:
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                if d.get("type") in ("user", "assistant"):
                    return False
                found = found or str(d.get("content") or "").startswith(BLOCKED_HEAD)
    except OSError:
        return False
    return found


def retain(keep) -> int:
    """只留下 keep 里这些文件的项（预写时用这次清点到的，删掉了的会话不一直留着），返回扔掉几项。"""
    global _dirty
    keep = {_key(p) for p in keep}
    with _lock:
        gone = [k for k in _items if k not in keep]
        for k in gone:
            del _items[k]
        for k in [k for k in _scans if k not in keep]:
            del _scans[k]
        _dirty = _dirty or bool(gone)
    return len(gone)


def enable_disk(folder, saver: bool = True):
    """存盘放在 folder 里（数据目录下）：认领、读回上次存的，saver 时再开一个线程每 SAVE_SECS 秒把变了的写下去。"""
    global _disk_dir, VERSION
    with open(__file__, "rb") as src:   # 自己的源码以自己的身份读（同 calls.enable_disk）
        VERSION = hashlib.sha1(src.read()).hexdigest()
    os.makedirs(folder, mode=0o700, exist_ok=True)
    os.chmod(folder, 0o700)
    _disk_dir = str(folder)
    calls.claim(_disk_dir, VERSION)
    with os.scandir(_disk_dir) as it:   # 上次写到一半就退出留下的临时文件，清掉
        for e in it:
            if e.name.endswith(".tmp"):
                try:
                    os.remove(e.path)
                except OSError:
                    pass
    _load()
    if saver:
        threading.Thread(target=_saver, name="cards-save", daemon=True).start()


def _load():
    name = os.path.join(_disk_dir, NAME)
    try:
        with open(name, "rb") as f:
            rec = pickle.load(f)
    except FileNotFoundError:
        print(f"卡片存盘还没有（{name}）：标题这些照旧现读", flush=True)
        return
    except Exception as e:
        print(f"卡片存盘读不了，标题这些照旧现读：{type(e).__name__}: {e}", flush=True)
        return
    if rec.get("sv") == SCAN_V:   # 标题扫描状态只认自己的存法版本：代码别处改了照样接着补读，不从头冷读
        with _lock:
            for k, s in (rec.get("scan") or {}).items():
                _scans.setdefault(k, list(s))
    if rec.get("v") != VERSION:
        print(f"卡片存盘是别的版本的 cardcache.py 写的（{str(rec.get('v'))[:12]}，这边是 {VERSION[:12]}）：结果整份不用、照旧现读，"
              f"标题从读回的 {len(_scans)} 项扫描位置往后补读", flush=True)
        return
    with _lock:
        for k, e in rec["items"].items():
            _items.setdefault(k, list(e))
    print(f"卡片存盘读回 {len(rec['items'])} 项，标题扫描位置 {len(_scans)} 项", flush=True)


def save(force: bool = False) -> int:
    """变了才写（force 照样写），返回写了几项；目录已被新版本的代码认领就不写。"""
    global _dirty
    if _disk_dir is None or not (_dirty or force) or not calls.still_mine(_disk_dir, VERSION):
        return 0
    with _lock:
        items = {k: list(e) for k, e in _items.items()}
        scan = {k: list(s) for k, s in _scans.items()}
        _dirty = False
    name = os.path.join(_disk_dir, NAME)
    tmp = f"{name}.{os.getpid()}.tmp"
    try:
        with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as f:
            pickle.dump({"v": VERSION, "items": items, "sv": SCAN_V, "scan": scan}, f, protocol=pickle.HIGHEST_PROTOCOL)
        os.replace(tmp, name)
    except OSError as e:
        print(f"卡片存盘没写成：{e}", flush=True)
        with _lock:
            _dirty = True   # 下一圈再试
        return 0
    return len(items)


def _saver():
    while True:
        time.sleep(SAVE_SECS)
        try:
            save()
        except Exception as e:
            print(f"卡片存盘出错：{type(e).__name__}: {e}", flush=True)
