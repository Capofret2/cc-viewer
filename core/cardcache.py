"""总览卡片要冷读的两样：会话标题（在文件末尾一截里找）、是不是第一句话就被钩子拦下的空会话（只有一两 KB 的小文件，整份读），
连同它们的存盘。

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
TAIL = 64_000    # 标题在文件末尾这么长的一截里找
SMALL = 16_000   # 被拦下的空会话只有一两 KB，比这大的不用读
SAVE_SECS = 120
NAME = "cards.pkl"

VERSION = None   # enable_disk 时算；不存盘的用法（测试、脚本）不用算
_disk_dir = None
_items: dict = {}   # (身份, 路径字符串) → [修改时间, 大小, 标题（还没读是 None）, 是不是被拦下的空会话（还没读是 None）]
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
    """会话标题：手动改的名字优先，其次是最近的自动标题，都没有就用最后一句用户说的话。读不了文件照样抛 OSError（不记下）。"""
    e = _entry(path, mtime, size)
    if e[2] is not None:
        stats["hit"] += 1
        return e[2]
    stats["read"] += 1
    t = read_title(path)
    _fill(e, 2, t)
    return t


def read_title(path, tail: int = TAIL) -> str:
    """从文件末尾一截里找标题（不缓存，title 记下结果）。"""
    with path.open("rb") as f:
        f.seek(max(0, path.stat().st_size - tail))
        lines = f.read().decode("utf-8", "ignore").splitlines()
    ai_title = fallback = ""
    for line in reversed(lines):
        if '"custom-title"' in line or '"ai-title"' in line or '"last-prompt"' in line:
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if d.get("customTitle"):
                return d["customTitle"]
            ai_title = ai_title or d.get("aiTitle", "")
            fallback = fallback or d.get("lastPrompt", "")[:60]
    return ai_title or fallback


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
    if rec.get("v") != VERSION:
        print(f"卡片存盘是别的版本的 cardcache.py 写的（{str(rec.get('v'))[:12]}，这边是 {VERSION[:12]}）：整份不用，标题这些照旧现读", flush=True)
        return
    with _lock:
        for k, e in rec["items"].items():
            _items.setdefault(k, list(e))
    print(f"卡片存盘读回 {len(rec['items'])} 项", flush=True)


def save(force: bool = False) -> int:
    """变了才写（force 照样写），返回写了几项；目录已被新版本的代码认领就不写。"""
    global _dirty
    if _disk_dir is None or not (_dirty or force) or not calls.still_mine(_disk_dir, VERSION):
        return 0
    with _lock:
        items = {k: list(e) for k, e in _items.items()}
        _dirty = False
    name = os.path.join(_disk_dir, NAME)
    tmp = f"{name}.{os.getpid()}.tmp"
    try:
        with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as f:
            pickle.dump({"v": VERSION, "items": items}, f, protocol=pickle.HIGHEST_PROTOCOL)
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
