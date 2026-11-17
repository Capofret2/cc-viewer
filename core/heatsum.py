"""冷热摘要存盘：侧边栏给旧会话算冷热，只要「最后一次调用」那几样（compute），用不着整份调用表。
重启前的预写（ops/prewarm_cache.py）给共用环境每个主会话算好，整份写进公共存盘缓存（diskcache.py）的热块 heat_cache/（save），
查看器起来时在后台一次读回 MEMO（preload），侧边栏（side.heat_last）从起来第一秒就不用为旧会话把调用表的整块解开。
存的时候记下文件那时的 (大小, 修改时间 ns, inode)，用的地方拿此刻批量查到的来比，一样才用（同 side.heat_last 的 pre），所以不用另外核对，
文件动过的照旧现算。版本按算它的代码（codever.py）加调用表的版本算，任何一样改了，存下的整份不用。只有预写写它，查看器只读。"""
import hashlib
import os
import time

from core import calls, diskcache
from core.instance import DATA

FOLDER = DATA / "heat_cache"
# 记录文件 (路径, 运行身份) → (那时的 (大小, 修改时间 ns, inode), compute 的结果)；side._heat_files 就是这张表，见 side.heat_last 的 pre
MEMO: dict = {}
_ver = [None]


def compute(path, pre: tuple | None):
    """只看记录文件就定了的那几样：(最后一次调用的回复编号, 那次调用, 它的时刻, compact_after 的结果, 第一次请求的上下文)；
    没调用过是 None，最后一次的时刻读不出来是 ("err", 原因)"""
    from core import api_calls
    from ledger import reserve
    if pre is None:
        table = calls.one_file(path)   # 查大小、恢复存盘都在锁外（同 reserve.next_cost）
    else:   # 同 calls.one_file，只是大小用一次批量查好的（hostfs.stat_many），不再经小助手单独查一趟
        calls.prefetch((path,))
        with calls._lock:
            table = dict(calls.file_calls(path, pre[0]))
    got = reserve.latest_call(table)
    if not got:
        return None
    mid, c = got
    if not c.get("ts") or (end := api_calls.stamp(c["ts"])) is None:
        return "err", f"记录里最后一次调用的时刻读不出来：{c.get('ts')!r}"
    # 之后压缩过上下文：heat.judge 按压缩后的大小算（reserve.compact_after，和预测拦截同一套）
    cp = reserve.compact_after(path, table, end, pre)
    first = next(iter(table.values()), None)
    return mid, c, end, cp, sum(first["use"].get(k) or 0 for k in ("in", "cw", "cr")) if first else reserve.SYSTEM_GUESS


def _version() -> str:
    """算摘要的代码（compute 和它用到的）加上调用表的版本：调用表的解析改了，存下的最后一次调用也可能不同"""
    if _ver[0] is None:
        from convo import codever
        from core import api_calls
        from ledger import reserve
        code = codever.version([compute, reserve.latest_call, reserve.compact_after, api_calls.stamp],
                               ["core.heatsum", "ledger.reserve", "core.api_calls", "core.compacts"])
        _ver[0] = hashlib.sha1(f"{code}|{calls.VERSION}".encode()).hexdigest()
    return _ver[0]


def save(items) -> int:
    """预写用：items 是 [(会话文件, 此刻的 (大小, 修改时间 ns, inode))]，算好整份重写热块，返回写了几个。读不了、算不出来的不写（用到时现算）"""
    os.makedirs(FOLDER, mode=0o700, exist_ok=True)
    os.chmod(FOLDER, 0o700)
    rows = []
    for path, pre in items:
        try:
            got = compute(path, pre)
        except (OSError, ValueError):
            continue
        rows.append(((str(path), getattr(path, "run_as", None)), {"pre": tuple(pre)}, got))
    diskcache.Store(FOLDER, "冷热摘要", _version()).put_hot(rows)
    return len(rows)


def preload():
    """查看器起来时在后台把预写存的整份读回 MEMO（在它自己的线程里调）：没存过、版本不对、读坏了都什么也不放，侧边栏照旧现算"""
    if not FOLDER.is_dir():
        return
    t, n = time.monotonic(), 0
    try:
        for chunk in diskcache.Store(FOLDER, "冷热摘要", _version()).hot():
            for k, src, val in chunk:
                if k not in MEMO:   # 起来以后已经现算过的（更新）不盖
                    MEMO[k] = (tuple(src["pre"]), val)
                    n += 1
    except Exception as e:
        print(f"冷热摘要存盘：启动时读回出错，没读回的侧边栏照旧现算：{type(e).__name__}: {e}", flush=True)
    print(f"冷热摘要存盘：启动时读回 {n} 个会话，用了 {time.monotonic() - t:.1f} 秒", flush=True)
