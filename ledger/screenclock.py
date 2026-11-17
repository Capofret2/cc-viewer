"""屏幕时间实测：浏览器前端直接记下的前台、操作、正在看什么（js/screen-clock.js），在这里收、存、算。

前端每分钟报一次，转到后台时用 sendBeacon 补报，断网时存在浏览器里、回来再补；每批带编号，重复报的只算一次。
收报按登录 cookie 认人，批次里不带人名，谁也替不了别人报，游客不记。
原始事件原样按天存进数据目录的 screen/日期.jsonl（按事件发生的本地日期，断网攒下的跨天也分开存），一行一批：
  {"u": 人, "p": 页面, "b": 批次, "rx": 收到的时刻, "off": 服务器减浏览器的钟, "d": touch|mouse, "at": 封批的时刻（浏览器钟）,
   "sids": {标签页编号: 会话编号}, "ev": [事件…]}
事件（时刻都是浏览器的钟，秒）：
  ["f", t, 1|0]              到前台（标签页可见而且窗口有焦点）/ 离开前台
  ["o", t]                   操作：点、划、滚轮、按键、动鼠标（最多每 5 秒记一次）
  ["t", t, 标签页]            在这个标签页的输入框里打字（同上，最多每 5 秒一次）
  ["s", t, 标签页, 开头的哈希, 字数]   发出一句话
  ["k", t, 标签页, 发出时刻, 气泡]     那句话在会话里认出来了，是哪个气泡
  ["v", t, 标签页, AI 在不在干活, [[气泡, 露出的像素高], …]]   正在看什么（变了才记，前台时每 5 秒看一眼）
  ["n", t, 标签页]            正在看的会话有新内容（最多每 10 秒一次）
  ["d", t, 标签页]            正在看的会话这一轮回复完了（AI 停下）
  ["r", t, 旧编号, 新编号]     标签页换了编号（新会话页建成了真会话）
上线一两周后要拿手机的屏幕时间重新拟合 RULE 里的几个数，所以这里只读原始事件、不改它们，算法换了参数照样能重算。

规则（RULE，单位分钟）：
  - 只算前台；切到前台本身也算一次操作。前台期间相邻两次操作（连同切到前台、离开前台这两头）间隔不超过 W，这一整段算人在；
    正在看的会话里 AI 没在干活、这段里也没有新内容时，阈值是 I。超过的这段不算；
  - 每次操作之后另给 TAP、正在看的会话回复完了另给 R 读，都截到离开前台为止；
  - 几个标签页、几台设备同时算人在，同一时刻只算一次，记给最近操作过的那个页面；
  - 人在的时间记到当时正在看的会话，再按露出的高度分给当时的气泡；在输入框里接连打字的那几段记到发出去的那句话
    （认出了是哪个气泡就记到它，没认出记成「发出时刻」，没发出去的记成草稿 draft）。
"""
import json
import os
import threading
import time
from bisect import bisect_right
from collections import defaultdict
from datetime import date, timedelta

from core.instance import DATA

DIR = DATA / "screen"
FIRST = DIR / "first.json"   # 每个人第一次报上来的时刻：用量统计从这一刻起用实测，以前照旧按发话估
RULE = {"W": 8, "I": 3, "TAP": 0.5, "R": 0.5}
MAX_BODY = 512 * 1024
MAX_BATCHES = 60
MAX_EVENTS = 4000
MAX_BUBBLES = 60
BACK = 14 * 86400   # 秒：比报上来那一刻早这么久的事件不收（断网攒得再久也不会这么久）
EDGE = 15 * 60      # 秒：算某一天时前后各多看这么久，跨午夜的那段间隔照样能并起来
SHAPE = {"f": 3, "o": 2, "t": 3, "s": 5, "k": 5, "v": 5, "n": 3, "d": 3, "r": 4}   # 每种事件有几项
TID_AT = {"t": 2, "s": 2, "k": 2, "v": 2, "n": 2, "d": 2}

_lock = threading.Lock()
_write_lock = threading.Lock()
_seen: dict[str, float] = {}      # 最近收过的批次 → 收到的时刻（只留两天；重启后重复的由读的时候按编号去掉）
_first: dict[str, float] | None = None
_files: dict[str, tuple] = {}     # 今天、昨天的文件 → (inode, 读到的字节, 批次, 批次编号)，还在长，接着往下读
_days: dict[tuple, tuple] = {}    # (日期, 规则) → (三个文件的大小, 结果, 每个人的依据和结果)

# 存盘（公共存盘缓存层 diskcache.py）：每天算好的（_days 的一项）存下来，重启后第一趟不用把一个月的原始事件重读重算。
# 一条对应一天（那天的原始记录文件，在查看器自己的数据目录里，核对时直接查），来源是那个文件的 inode、大小、修改时间、开头一段的指纹，
# 结果就是 _days 里那一项。读回来以后照原来的路比三个文件的大小，没变直接用、变了只重算批次变了的人，所以和现算的一样。
# 版本是本文件整个文件，改了整种作废
_disk = {"store": None}
_dirty: set = set()   # 算过、还没存的 (日期, 规则)
_tried: set = set()   # 已经试过从盘上读回的


def enable_disk(data):
    """查看器启动时、重启前预写时调（screentime.enable_disk 顺带调）：存在数据目录的 screen_days 里"""
    from core import calls, diskcache
    with open(__file__, "rb") as a:
        ver = diskcache.digest(a.read())
    folder = os.path.join(str(data), "screen_days")
    os.makedirs(folder, mode=0o700, exist_ok=True)
    os.chmod(folder, 0o700)
    calls.claim(folder, ver)
    _disk["store"] = diskcache.Store(folder, "屏幕时间实测", ver, local=True)


def _key(rk) -> tuple:
    return (str(DIR / f"{rk[0]}.jsonl"), repr(rk[1]))


def _restore(rk):
    """这一天存下的结果读回、核对，对得上就放进 _days 并交回，否则 None。每个 (日期, 规则) 只试一次"""
    store = _disk["store"]
    with _lock:
        if store is None or rk in _tried:
            return None
        _tried.add(rk)
    k = _key(rk)
    got = store.get([k])
    ok = store.check([(k, src, val) for k, (src, val) in got.items()])
    if not ok:
        return None
    with _lock:
        return _days.setdefault(rk, ok[0][2])


def save_dirty() -> int:
    """算过的那几天写进存盘，返回写了几天（screentime.save_dirty 顺带调）"""
    from core import calls, diskcache
    store = _disk["store"]
    if store is None or not calls.still_mine(store.folder, store.version):
        return 0
    with _lock:
        todo = [(rk, _days[rk]) for rk in _dirty if rk in _days]
        _dirty.clear()
    items = {}
    for rk, val in todo:
        size = val[0][1]   # 那天的文件算的时候的大小
        if not size:
            continue
        src = store.local_source(DIR / f"{rk[0]}.jsonl", size, min(diskcache.HEAD, size))
        if src is not None:
            items[_key(rk)] = (src, val)
    try:
        store.put(items)
    except OSError:
        with _lock:
            _dirty.update(rk for rk, _ in todo)
        raise
    return len(items)


def _str(x, empty=False) -> bool:
    return isinstance(x, str) and len(x) <= 200 and (empty or bool(x))


def _num(x) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool)


def _ok(e, lo: float, hi: float) -> bool:
    """一项事件的样子对不对：种类认得、项数对、时刻在合理范围里、各项类型对"""
    if not isinstance(e, list) or not e or SHAPE.get(e[0]) != len(e) or not _num(e[1]) or not lo <= e[1] <= hi:
        return False
    k = e[0]
    if k == "f":
        return e[2] in (0, 1)
    if k in ("t", "n", "d"):
        return _str(e[2], empty=True)
    if k == "s":
        return _str(e[2]) and _str(e[3], empty=True) and _num(e[4])
    if k == "k":
        return _str(e[2]) and _num(e[3]) and _str(e[4])
    if k == "r":
        return _str(e[2]) and _str(e[3])
    if k == "v":
        return (_str(e[2], empty=True) and e[3] in (0, 1) and isinstance(e[4], list) and len(e[4]) <= MAX_BUBBLES
                and all(isinstance(b, list) and len(b) == 2 and _str(b[0]) and _num(b[1]) and 0 <= b[1] <= 100000 for b in e[4]))
    return True


def _day(ts: float) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(ts))


def receive(name: str, body, sid_of) -> dict:
    """收一次报：body = {"page", "d", "now", "lost", "batches": [{"b", "at", "ev"}]}，name 是登录的人（服务器按 cookie 认的）。
    sid_of(标签页编号) 给出这个人看得到的会话编号（看不到、不认识就是 None）。
    返回收下的批次（以前收过的也算收下）和看不懂、不收的批次（前端丢掉它们并报错，不再重报）"""
    if not isinstance(body, dict):
        raise ValueError("报上来的不是一个对象")
    page, cnow, batches = body.get("page"), body.get("now"), body.get("batches") or []
    if not _str(page):
        raise ValueError("缺页面编号")
    if not _num(cnow):
        raise ValueError("缺浏览器此刻的时间")
    if not isinstance(batches, list) or len(batches) > MAX_BATCHES:
        raise ValueError(f"一次最多报 {MAX_BATCHES} 批")
    rx = time.time()
    off = rx - cnow   # 浏览器的钟和服务器差多少：算的时候把事件的时刻换成服务器的钟
    dev = body.get("d") if body.get("d") in ("touch", "mouse") else ""
    ok, bad, lines, first = [], [], defaultdict(list), None
    for b in batches:
        bid = b.get("b") if isinstance(b, dict) else None
        if not _str(bid):
            bad.append({"b": None, "why": "缺批次编号"})
            continue
        ev, at = b.get("ev"), b.get("at")
        if not isinstance(ev, list) or len(ev) > MAX_EVENTS or not _num(at):
            bad.append({"b": bid, "why": f"批次的样子不对（事件最多 {MAX_EVENTS} 项）"})
            continue
        wrong = next((e for e in ev if not _ok(e, cnow - BACK, cnow + 60)), None)
        if wrong is not None:
            bad.append({"b": bid, "why": f"有一项看不懂：{json.dumps(wrong, ensure_ascii=False)[:120]}"})
            continue
        ok.append(bid)
        with _lock:
            if bid in _seen:
                continue
            _seen[bid] = rx
        tids = {e[TID_AT[e[0]]] for e in ev if e[0] in TID_AT} | {e[3] for e in ev if e[0] == "r"}
        sids = {t: s for t in sorted(tids) if t and (s := sid_of(t))}
        by_day = defaultdict(list)
        for e in ev:
            by_day[_day(e[1] + off)].append(e)
            first = e[1] + off if first is None else min(first, e[1] + off)
        for d, evs in by_day.items():
            lines[d].append(json.dumps({"u": name, "p": page, "b": bid, "rx": round(rx, 1), "off": round(off, 2), "d": dev,
                                        "at": at, "sids": sids, "ev": evs}, ensure_ascii=False, separators=(",", ":")))
    lost = body.get("lost")
    if _num(lost) and lost > 0:
        # 浏览器里存不下、丢掉的批次：照实记下来，算的时候这一段就是缺的
        print(f"屏幕时间：{name} 的页面 {page} 有 {int(lost)} 批没能报上来（断网太久、浏览器里存不下）", flush=True)
        lines[_day(rx)].append(json.dumps({"u": name, "p": page, "rx": round(rx, 1), "lost": int(lost)}, ensure_ascii=False))
    if lines:
        DIR.mkdir(parents=True, exist_ok=True)
        with _write_lock:
            for d, ls in lines.items():
                with open(DIR / f"{d}.jsonl", "a", encoding="utf-8") as f:
                    f.write("\n".join(ls) + "\n")
    if first is not None:
        _note_first(name, first)
    if bad:
        print(f"屏幕时间：{name} 报上来的 {len(bad)} 批看不懂，没收：{bad[:3]}", flush=True)
    with _lock:
        for k in [k for k, t in _seen.items() if rx - t > 2 * 86400]:
            del _seen[k]
    return {"ok": ok, "bad": bad}


def _firsts() -> dict[str, float]:
    global _first
    with _lock:
        if _first is None:
            try:
                _first = json.loads(FIRST.read_text(encoding="utf-8"))
            except FileNotFoundError:
                _first = {}
        return dict(_first)


def _note_first(name: str, t: float):
    _firsts()
    with _lock:
        if name in _first and _first[name] <= t:
            return
        _first[name] = t
        tmp = FIRST.with_suffix(".tmp")
        tmp.write_text(json.dumps(_first, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, FIRST)


def _size(p) -> int:
    try:
        return p.stat().st_size
    except FileNotFoundError:
        return 0


def _parse(path, keep: bool) -> list[dict]:
    """一个文件里的批次，同一个文件里重复报的只留一份。keep：还在长的文件（今天、昨天）和算昨天要带上的前天记着读到哪，下次接着往下读"""
    key = str(path)
    try:
        st = path.stat()
    except FileNotFoundError:
        return []
    with _lock:
        ino, pos, got, ids = _files.get(key, (None, 0, [], frozenset()))
    if ino != st.st_ino or pos > st.st_size:
        pos, got, ids = 0, [], frozenset()
    if pos < st.st_size:
        got, ids = list(got), set(ids)
        with open(path, "rb") as f:
            f.seek(pos)
            data = f.read(st.st_size - pos)
        cut = data.rfind(b"\n") + 1   # 只读到最后一个完整的行：别的线程可能正写到一半
        for raw in data[:cut].splitlines():
            if not raw.strip():
                continue
            try:
                b = json.loads(raw)
            except ValueError as e:
                print(f"屏幕时间：{path.name} 里有一行读不了：{e}", flush=True)
                continue
            if "ev" in b and b["b"] not in ids:
                ids.add(b["b"])
                got.append(b)
        pos += cut
        ids = frozenset(ids)
    with _lock:
        if keep:
            _files[key] = (st.st_ino, pos, got, ids)
        else:
            _files.pop(key, None)
    return got


def _merge(iv) -> list[list[float]]:
    out: list[list[float]] = []
    for a, b in sorted(iv):
        if b <= a:
            continue
        if out and a <= out[-1][1]:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return out


def _inside(iv, starts, x) -> bool:
    k = bisect_right(starts, x) - 1
    return k >= 0 and iv[k][0] <= x < iv[k][1]


def _page(p: dict, rule: dict, canon, sends: list):
    """一个页面人在的时段（cover，已合并）、其中接连打字的几段（typing）、操作的时刻（ot，挑页面用）、正在看什么（views）"""
    W, I, TAP, R = (rule[k] * 60 for k in ("W", "I", "TAP", "R"))
    fg, start, ops, views, hot, reads = [], None, [], [], [], []
    for t, e in p["ev"]:
        k = e[0]
        if k == "f":
            if e[2] and start is None:
                start = t
            elif not e[2] and start is not None:
                fg.append((start, t))
                start = None
        elif k in ("o", "t", "s"):
            tid = canon(e[2]) if k != "o" else ""
            ops.append((t, k, tid))
            if k == "s":
                sends.append((t, tid, e[1]))
        elif k == "v":
            views.append((t, canon(e[2]), e[3], e[4]))
            if e[3]:
                hot.append(t)
        elif k in ("n", "d"):
            hot.append(t)
            if k == "d":
                reads.append(t)
    if start is not None:   # 还在前台（或者页面没来得及报离开就没了）：算到最后一次有消息的时刻
        fg.append((start, max(start, p["last"])))
    ot_all = [o[0] for o in ops]
    vt = [v[0] for v in views]
    hot.sort()

    def busy(x, y) -> bool:
        k = bisect_right(vt, x) - 1
        if k >= 0 and views[k][2]:
            return True
        h = bisect_right(hot, x)
        return h < len(hot) and hot[h] <= y

    cover, typing, ot = [], [], []
    for s, e in fg:
        inner = ops[bisect_right(ot_all, s):bisect_right(ot_all, e)]
        inner = [o for o in inner if s < o[0] < e]
        pts = [(s, "f", "")] + inner + [(e, "end", "")]
        ot += [s] + [o[0] for o in inner]
        for (x, kx, tx), (y, ky, ty) in zip(pts, pts[1:]):
            if y - x <= (W if busy(x, y) else I):
                cover.append((x, y))
                if kx == "t" and ky in ("t", "s") and tx == ty:
                    typing.append((x, y, ty))
        for x, _, _ in pts[:-1]:
            cover.append((x, min(x + TAP, e)))
        for r in reads:
            if s <= r < e:
                cover.append((r, min(r + R, e)))
    p["cover"] = _merge(cover)
    p["cs"] = [c[0] for c in p["cover"]]
    p["typing"], p["ts"] = typing, [x[0] for x in typing]
    p["ot"] = sorted(ot)
    p["views"], p["vt"] = views, vt


def _user(batches: list[dict], rule: dict, lo: float, hi: float) -> dict:
    """一个人 lo 到 hi 之间的结果：segs 人在的时段，sess [开始, 结束, 会话, 是否打字, 设备] 一段段，
    bubbles {会话: {气泡: 分钟}}，devs {设备: 分钟}"""
    alias, sids = {}, {}
    for b in batches:
        sids.update(b.get("sids") or {})
        for e in b["ev"]:
            if e[0] == "r":
                alias[e[2]] = e[3]

    def canon(t):
        for _ in range(10):   # 新会话页建成真会话：前后几个编号连成一串，取最后那个
            if t not in alias:
                break
            t = alias[t]
        return t

    pages, links = {}, {}
    for b in batches:
        off = b.get("off") or 0.0
        p = pages.setdefault(b["p"], {"ev": [], "last": 0.0, "dev": b.get("d") or ""})
        p["last"] = max(p["last"], b["at"] + off)
        for e in b["ev"]:
            if e[0] == "k":
                links[(canon(e[2]), e[3])] = e[4]
            t = e[1] + off
            if lo - EDGE <= t <= hi + EDGE and e[0] not in ("k", "r"):
                p["ev"].append((t, e))
    sends = []
    for p in pages.values():
        p["ev"].sort(key=lambda x: x[0])
        if p["ev"]:
            p["last"] = max(p["last"], p["ev"][-1][0])
        _page(p, rule, canon, sends)

    def sid_of(tid):
        if not tid:
            return ""
        if tid.startswith("new-"):
            return "new"   # 新会话页（还没说第一句话）
        return sids.get(tid) or f"tab:{tid}"

    # 同一时刻只算一次：每一小段在几个页面都算人在时，记给最近操作过的那个
    bounds = sorted({t for p in pages.values() for c in p["cover"] for t in c} | {t for p in pages.values() for t in p["ot"]})
    pieces, bubbles, devs, typed = [], defaultdict(lambda: defaultdict(float)), defaultdict(float), []
    for a, b in zip(bounds, bounds[1:]):
        a, b = max(a, lo), min(b, hi)
        if b <= a:
            continue
        m = (a + b) / 2
        best, bt = None, None
        for p in pages.values():
            if _inside(p["cover"], p["cs"], m):
                k = bisect_right(p["ot"], m) - 1
                lt = p["ot"][k] if k >= 0 else float("-inf")
                if bt is None or lt > bt:
                    best, bt = p, lt
        if best is None:
            continue
        p = best
        devs[p["dev"]] += (b - a) / 60
        k = bisect_right(p["ts"], m) - 1
        if k >= 0 and p["typing"][k][0] <= m < p["typing"][k][1]:
            tid = p["typing"][k][2]
            sid = sid_of(tid)
            pieces.append([a, b, sid, 1, p["dev"]])
            typed.append((b, tid, (b - a) / 60, sid))
            continue
        cuts = [a] + [t for t in p["vt"][bisect_right(p["vt"], a):bisect_right(p["vt"], b)] if a < t < b] + [b]
        for x, y in zip(cuts, cuts[1:]):
            k = bisect_right(p["vt"], x) - 1
            tid, bub = (p["views"][k][1], p["views"][k][3]) if k >= 0 else ("", [])
            sid = sid_of(tid)
            pieces.append([x, y, sid, 0, p["dev"]])
            mins, tot = (y - x) / 60, sum(px for _, px in bub)
            if tot:
                for key, px in bub:
                    bubbles[sid][key] += mins * px / tot
            else:
                bubbles[sid][""] += mins
    # 打字的时间记到发出去的那句话：同一个标签页里，到下一次发出为止打的字都算这句
    acc = defaultdict(list)
    for _, kind, x in sorted([(c[0], 0, c) for c in typed] + [(s[0], 1, s) for s in sends], key=lambda z: (z[0], z[1])):
        if kind == 0:
            acc[x[1]].append((x[2], x[3]))
        else:
            key = links.get((x[1], x[2])) or f"s{x[2]}"
            for mins, sid in acc.pop(x[1], []):
                bubbles[sid][key] += mins
    for lst in acc.values():
        for mins, sid in lst:
            bubbles[sid]["draft"] += mins
    sess: list[list] = []
    for pc in sorted(pieces):
        if sess and sess[-1][1] == pc[0] and sess[-1][2:] == pc[2:]:
            sess[-1][1] = pc[1]
        else:
            sess.append(pc)
    return {"segs": _merge([(x[0], x[1]) for x in pieces]), "sess": sess,
            "bubbles": {s: dict(v) for s, v in bubbles.items()}, "devs": dict(devs)}


def day(d: str, rule: dict | None = None) -> dict:
    """某一天（本地日期，YYYY-MM-DD）每个人的结果 {人: _user 的结果}。前后两天的文件也读，跨午夜的间隔照样能并起来；
    三个文件都没变就沿用上次算的。今天的文件一直在长：只重算这几个文件里批次变了的人，别人沿用（_user 只看这个人的批次）"""
    rule = rule or RULE
    dd = date.fromisoformat(d)
    paths = [DIR / f"{(dd + timedelta(days=k)).isoformat()}.jsonl" for k in (-1, 0, 1)]
    sig = tuple(_size(p) for p in paths)
    rk = (d, tuple(sorted(rule.items())))
    with _lock:
        hit = _days.get(rk)
    if hit is None:
        hit = _restore(rk)   # 重启后第一次用到这一天：存盘里有、对得上就接着用（三个文件的大小照旧比）
    if hit and hit[0] == sig:
        return hit[1]
    lo = time.mktime(dd.timetuple())
    hi = time.mktime((dd + timedelta(days=1)).timetuple())
    # 算昨天要带上前天的文件：今天的文件一长昨天就要重算，前天也记着读到哪，不然后台每一趟都把它从头解析一遍
    recent = (date.today() - timedelta(days=2)).isoformat()
    by_user = defaultdict(list)
    counts = defaultdict(lambda: [0, 0, 0])
    for i, p in enumerate(paths):
        for b in _parse(p, keep=p.stem >= recent):
            by_user[b["u"]].append(b)
            counts[b["u"]][i] += 1
    was = hit[2] if hit else {}
    out, done = {}, {}
    for u, bs in by_user.items():
        key = (tuple(counts[u]), bs[-1]["b"])   # 批次只往后追加：每个文件的批数和最后一批都没变，就是同一份
        old = was.get(u)
        r = old[1] if old is not None and old[0] == key else _user(bs, rule, lo, hi)
        done[u] = (key, r)
        if r["segs"]:
            out[u] = r
    with _lock:
        _days[rk] = (sig, out, done)
        if _disk["store"] is not None:
            _dirty.add(rk)
    return out


def clip(segs, a: float, b: float) -> list[list[float]]:
    return [[max(x, a), min(y, b)] for x, y in segs if y > a and x < b]


def window(t0: float, t1: float, rule: dict | None = None) -> dict:
    """t0 到 t1 之间每个人实测的结果：segs {人: 时段}，sess {人: 一段段（同 _user）}，since {人: 第一次报上来的时刻}"""
    segs, sess = defaultdict(list), defaultdict(list)
    d, end = date.fromtimestamp(t0), date.fromtimestamp(t1)
    while d <= end:
        for u, r in day(d.isoformat(), rule).items():
            segs[u] += clip(r["segs"], t0, t1)
            sess[u] += [[max(x[0], t0), min(x[1], t1), *x[2:]] for x in r["sess"] if x[1] > t0 and x[0] < t1]
        d += timedelta(days=1)
    return {"segs": dict(segs), "sess": dict(sess), "since": _firsts()}


def by_session(pieces) -> list[dict]:
    """一段段归到会话：[{sid, min, type}]，看得最久的在前"""
    by = defaultdict(lambda: [0.0, 0.0])
    for a, b, sid, typing, _ in pieces:
        by[sid][0] += (b - a) / 60
        if typing:
            by[sid][1] += (b - a) / 60
    return [{"sid": s, "min": round(v[0], 2), "type": round(v[1], 2)} for s, v in sorted(by.items(), key=lambda x: -x[1][0])]


def day_detail(d: str, who: str) -> dict:
    """日报用：某人某一天每个钟点、每台设备、每个会话、每个气泡的分钟数（气泡键：u+时间戳 是用户的话，m+回复编号 是 Claude 的回复，
    s+时刻 是没认出来的一句发出去的话，draft 是没发出去的草稿，空键是没露出气泡的时候）"""
    dd = date.fromisoformat(d)
    lo = time.mktime(dd.timetuple())
    r = day(d).get(who) or {"segs": [], "sess": [], "bubbles": {}, "devs": {}}
    hours = [0.0] * 24
    for a, b in r["segs"]:
        x = a
        while x < b:
            h = min(23, int((x - lo) // 3600))
            e = min(b, lo + (h + 1) * 3600)
            hours[h] += (e - x) / 60
            x = e
    return {"day": d, "user": who, "rule": RULE, "total": round(sum(hours), 2), "hours": [round(v, 2) for v in hours],
            "devs": {k: round(v, 2) for k, v in r["devs"].items()}, "sessions": by_session(r["sess"]),
            "bubbles": {s: sorted(([k, round(v, 3)] for k, v in bs.items()), key=lambda x: -x[1]) for s, bs in r["bubbles"].items()}}
