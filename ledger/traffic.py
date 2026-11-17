"""流量面板（查看器账号，ledger.routes.admin_traffic）的按小时汇总：网络闸门每条连接结束时往数据目录的 traffic.jsonl 追加一行（gate._log_traffic），
这里记着读到哪，只读新增的整行，按小时攒好每个号、每个会话的上下行和条数；接口只把要的那几个小时加起来。

以前每打开一次面板就把整个文件从头逐行解析（用久了有上百万行），一次几秒到十几秒，全程拿着全局锁；
现在第一次打开时从头读一遍（之后后台线程每 SCAN_SECS 秒读一次新增的，接口自己也先补读一下，看到的和文件一样新）。
按小时攒，所以「最近 N 小时」按整点算：从 N 小时前那一刻所在的那个小时的开头算起（最多多算不到一小时）；每个会话的「最大的一小时」本来就按整点小时算，不变。
文件被换掉（inode 变了）或变短了就从头再读。读不了照实抛 OSError，接口报错，不能当成没有流量。"""
import json
import os
import threading
import time

from core.instance import DATA

PATH = DATA / "traffic.jsonl"
KEEP_HOURS = 721   # 面板最多看 720 小时（users.js 的上限），多留一个小时给整点对齐
SCAN_SECS = 60
CHUNK = 16 << 20   # 一次读这么多字节：第一次读整个文件（几百 MB）不一次读进内存

_lock = threading.Lock()   # 读文件、并进汇总、取结果都拿它
_ino: int | None = None
_pos = 0
_acct: dict[int, dict[str, list]] = {}   # 小时（time // 3600）→ 号 → [上行, 下行, 条数]；只算真正出网的（local 的不算）
_sess: dict[int, dict[str, list]] = {}   # 小时 → 会话编号 → [上行, 下行, 条数, 号, 不写记录]
_thread: threading.Thread | None = None


def _add(r: dict):
    h = int(r.get("t", 0) // 3600)
    if not r.get("local"):
        a = _acct.setdefault(h, {}).setdefault(r.get("account") or "?", [0, 0, 0])
        a[0] += r["up"]
        a[1] += r["down"]
        a[2] += 1
    if sid := r.get("session"):
        s = _sess.setdefault(h, {}).get(sid)
        if s is None:
            s = _sess[h][sid] = [0, 0, 0, r.get("account"), False]
        s[0] += r["up"]
        s[1] += r["down"]
        s[2] += 1
        if r.get("nofile"):
            s[4] = True


def _ingest():
    """把文件新写的整行并进汇总（拿着 _lock 调）"""
    global _ino, _pos
    try:
        st = os.stat(PATH)
    except FileNotFoundError:   # 闸门还没记过一条
        return
    if st.st_ino != _ino or st.st_size < _pos:
        _ino, _pos = st.st_ino, 0
        _acct.clear()
        _sess.clear()
    if st.st_size == _pos:
        return
    old = time.time() - KEEP_HOURS * 3600
    with open(PATH, "rb") as f:
        f.seek(_pos)
        left, buf = st.st_size - _pos, b""
        while left > 0:
            data = f.read(min(CHUNK, left))
            if not data:
                break
            left -= len(data)
            buf += data
            cut = buf.rfind(b"\n") + 1   # 只读到最后一个完整的行：写盘线程可能正写到一半，剩下的下次接着读
            for raw in buf[:cut].splitlines():
                # 闸门写的每行都以 {"t": 开头，太旧的不用整行解析
                if raw.startswith(b'{"t": '):
                    try:
                        if float(raw[6:raw.index(b",", 6)]) < old:
                            continue
                    except ValueError:
                        pass
                try:
                    _add(json.loads(raw))
                except (ValueError, KeyError, TypeError):
                    continue
            _pos += cut
            buf = buf[cut:]
    for table in (_acct, _sess):
        for h in [h for h in table if h < old // 3600]:
            del table[h]


def _loop():
    while True:
        time.sleep(SCAN_SECS)
        try:
            with _lock:
                _ingest()
        except Exception as e:   # 下一趟再试；面板打开时照样会补读，读不了在那里报
            print(f"流量汇总读 {PATH} 出错：{e!r}", flush=True)


def totals(hours: float) -> tuple[list[dict], list[dict]]:
    """最近 hours 小时（按整点，见开头）：(按会话 [{sid, account, up, down, n, peakHour, nofile}], 按号 [{account, up, down, n}])，没排序。
    第一次调时起后台线程（只有查看器账号打开面板才用得上，不在启动时就读几百 MB）"""
    global _thread
    with _lock:
        _ingest()
        if _thread is None:
            _thread = threading.Thread(target=_loop, name="流量汇总", daemon=True)
            _thread.start()
        first = int((time.time() - hours * 3600) // 3600)
        sess: dict[str, dict] = {}
        accts: dict[str, dict] = {}
        for h in sorted(_sess):
            if h < first:
                continue
            for sid, (up, down, n, acct, nofile) in _sess[h].items():
                s = sess.get(sid)
                if s is None:
                    s = sess[sid] = {"sid": sid, "account": acct, "up": 0, "down": 0, "n": 0, "peakHour": 0}
                s["up"] += up
                s["down"] += down
                s["n"] += n
                s["peakHour"] = max(s["peakHour"], up)
                if nofile:
                    s["nofile"] = True
        for h, by in _acct.items():
            if h < first:
                continue
            for acct, (up, down, n) in by.items():
                a = accts.setdefault(acct, {"account": None if acct == "?" else acct, "up": 0, "down": 0, "n": 0})
                a["up"] += up
                a["down"] += down
                a["n"] += n
    return list(sess.values()), list(accts.values())
