"""按会话编号找会话文件（calls.find）：驱动登记 + 清点索引，找不到就是没有，不为一次没命中重列整个环境。

以前 calls.find 每没命中一次就经小助手把整个环境的会话文件重列一遍、逐个取文件名，结果不记。会话文件多到几万个时，
没有文件的会话（保温的分叉不写记录、失败的任务、刚建还没写出第一句的）每问一次就重列一次：流量页一个请求给几百个保温分叉各列一遍，
跑了十几分钟、占住四成多的全局锁，所有人的侧边栏等一百多秒、点开会话等几分钟。

现在两处来源：
- 查看器开的会话，驱动拉起 CLI 写新会话（新建、分叉）之前登记它要写的文件（launched，路径按工作目录拼出来），不写记录的登记成没有文件；
- 其余的（终端里开的、CLI 里 /clear 换出来的、查看器重启以前开的）从清点里认：每趟 calls.snapshot（账本汇总的后台线程隔几秒一趟，
  侧边栏、账本也用）顺带整份换上那个根目录的索引。
find 只查这两处。这个根目录从没清点过，或者没命中而索引已经旧过 WHERE_STALE 秒（实例闲着、汇总线程没在清点），才自己清点一次，
同一时刻只清点一个，排在后面的直接用它的结果。

为什么不直接改在 calls.py 里：调用表存盘的版本是 calls.py 整个文件的散列（calls.enable_disk），改一个字下次预写就要把调用表从头读
（几十 GB 的会话记录），所以 calls.py 一字不动，导入本模块时把 calls.find、calls.snapshot 换成这里的（install）。
calls.find_in 在 calls.py 里按模块里的名字调 find，换掉以后也走这里。状态栏脚本这类只导入 calls 的进程照旧用原来的找法。
convo/chat.py 导入本模块（驱动要登记），查看器进程一起来就换上了。"""
import contextlib
import re
import threading
import time

from core import calls, hostfs
from core.hostfs import Path

_where: dict[str, dict[str, str]] = {}   # 根目录 → 编号 → 相对根目录的路径；按根目录（运行身份）分开，不能跨用户共用
_where_at: dict[str, float] = {}   # 根目录 → 那份索引开始清点的时刻（time.time，和调用记录的时刻比）
_paths: dict[tuple[str, str], Path] = {}   # (根目录, 相对路径) → 路径对象：拼路径本身也贵，同一个文件只拼一次
_lock = threading.Lock()
_relist_lock = threading.Lock()   # 同一时刻只有一个 find 自己清点，排在后面的直接用它的结果
# 编号 → (CLI 要写的会话文件，不写记录的是 None, 登记时刻 monotonic)；按登记先后排（dict 保留插入顺序），recent 从后往前看
_launched: dict[str, tuple[Path | None, float]] = {}
_prune_at = 1000
WHERE_STALE = 15   # 没命中、索引又旧过这么多秒时 find 自己清点一次
WHERE_TRUST = 60   # 索引比这还旧时，列着的文件要再确认一次还在；更新的直接信（同预测拦截以前的 LIST_TRUST）
CALL_MARGIN = 15   # 秒：给了这个会话最后一次调用的时刻时，索引要比它晚这么久还没有它，才算它真的没有文件（文件可能比调用晚一点才出现）
LAUNCHED_KEEP = 86400   # 登记留一天：有文件的早进了清点；不写记录的，流量记录里另有标记（gate 的 nofile）


def project_dir(cwd: str) -> str:
    """CLI 放这个工作目录的会话的文件夹名：字母数字以外都换成横杠（runtime.PROBE_PROJECT 同一个写法）。
    工作目录很长时 CLI 会截短再加散列，拼出来的就不对：find 照样从清点里认出来，只是晚一趟清点"""
    return re.sub(r"[^A-Za-z0-9]", "-", cwd)


def launched(sid: str, root: Path, cwd: str | None):
    """驱动拉起 CLI 写新会话（新建、分叉）时登记它要写的文件；cwd 是 None 表示带了 --no-session-persistence，不会有文件"""
    global _prune_at
    now = time.monotonic()
    with _lock:
        _launched[sid] = (root / project_dir(cwd) / f"{sid}.jsonl" if cwd is not None else None, now)
        if len(_launched) >= _prune_at:
            for k in [k for k, (_, t) in _launched.items() if now - t > LAUNCHED_KEEP]:
                del _launched[k]
            _prune_at = len(_launched) + 1000


def recent(within: float) -> list[tuple[str, Path]]:
    """这么多秒以内登记的、会有文件的新会话：[(编号, 文件)]，新的在前（侧边栏补上清点以后才开的会话，side._side_dirs）"""
    cut, out = time.monotonic() - within, []
    with _lock:
        for sid, (p, t) in reversed(_launched.items()):
            if t < cut:
                break
            if p is not None:
                out.append((sid, p))
    return out


def _indexed(root, mains: dict[str, str], t: float):
    """换上这个根目录的索引（清点里的 编号 → 相对路径直接拿来用，不另建几万个路径对象）；t 是开始清点的时刻，比手上那份旧就不换"""
    with _lock:
        if _where_at.get(str(root), 0.0) <= t:
            _where[str(root)] = mains
            _where_at[str(root)] = t


def _relist(root, need: float) -> dict[str, str]:
    """find 自己清点一次（只列主会话）。排队等锁的时候别人已经清点过（开始清点晚于 need），就直接用那一份"""
    key = str(root)
    with _relist_lock:
        if _where_at.get(key, 0.0) > need:
            return _where[key]
        t = time.time()
        try:
            names = list(hostfs.tree(root, ("*/*.jsonl",)))
        except OSError:   # 独立环境的小助手是旧拷贝、不认清点（见 hostfs.tree），改成列目录
            names = [str(q) for q in root.glob("*/*.jsonl")]
        base, mains = key.rstrip("/") + "/", {}
        for s in names:
            rel = s[len(base):] if s.startswith(base) else ""
            if rel.count("/") == 1 and rel.endswith(".jsonl"):
                mains.setdefault(rel.rsplit("/", 1)[1][:-len(".jsonl")], rel)
        _indexed(root, mains, t)
        return _where[key]


def _path(rs: str, root, rel: str) -> Path:
    if (p := _paths.get((rs, rel))) is None:
        p = _paths[(rs, rel)] = root / rel
    return p


def find(sid: str, last_call: float | None = None) -> Path | None:
    """按会话编号找会话文件：先查最近一趟清点的索引（按会话所属身份，不看别人的目录），再查驱动登记的，都没有就是没有。
    这个根目录从没清点过、或者没命中而索引旧过 WHERE_STALE 秒，才自己清点一次。
    last_call 是这个会话最后一次调用的时刻（预测拦截按调用记录找文件时给，reserve._path_of）：索引比它晚不到 CALL_MARGIN 秒时没命中不算数，
    要清点一次再看（终端里开的会话没经驱动登记，刚开出来时可能还不在索引里）"""
    from private import isolation
    env = isolation.for_sid(sid)
    root = env.projects if env else calls.PROJECTS
    rs = str(root)
    mains, at = _where.get(rs), _where_at.get(rs, 0.0)
    if mains is not None and (rel := mains.get(sid)) is not None:
        p = _path(rs, root, rel)
        if time.time() - at <= WHERE_TRUST:
            return p
        with contextlib.suppress(OSError):
            if p.exists():
                return p
        mains = None   # 清点以后被删掉的（或挪了地方）：清点一次再看
    if hit := _launched.get(sid):
        if hit[0] is None:
            return None
        with contextlib.suppress(OSError):   # 工作目录太长时拼出来的文件名超长，查一下就报 ENAMETOOLONG
            if hit[0].exists():
                return hit[0]
        # 还没写出记录（新建会话等第一句话落盘），或者拼出来的路径不对（见 project_dir）：往下看清点
    # 索引要晚于这个时刻才信得过「没有」：不旧过 WHERE_STALE，给了最后一次调用时还要比它晚 CALL_MARGIN
    now = time.time()
    need = max(now - WHERE_STALE, last_call + CALL_MARGIN if last_call is not None else 0.0)
    if mains is not None and at > need:
        return None   # 索引够新、里面没有它：就是没有
    # 刚列出来的不用再确认在不在；排队时别人在这之后开始的清点也算数（调用刚发生时 need 在将来，等不到）
    rel = _relist(root, min(need, now)).get(sid)
    return _path(rs, root, rel) if rel is not None else None


def snapshot(roots) -> "calls.Snapshot":
    """calls.snapshot 照旧清点，清点成了的根目录顺带换上 find 的索引（清点本来就列了全部会话文件，不用 find 另外再列）"""
    roots, t = list(roots), time.time()
    snap = _snapshot(roots)
    for root in roots:
        if (mains := snap.mains.get(str(root))) is not None:
            _indexed(root, mains, t)
    return snap


_snapshot = calls.snapshot


def install():
    calls.find = find
    calls.snapshot = snapshot


install()
