"""按用户分盘：会话进程按用户放进各自的 cgroup，用 io.weight 分读写盘的份额。

AI 扫盘、一个人的工作流一下子读很多文件时，会把放会话记录的那块机械盘占满，查看器自己和别人的会话跟着卡。
根 cgroup 上给盘打开 iocost 以后（开机由 cc-iocost.service 打开），同一父组下的子组按 io.weight 分盘：
盘空闲时谁都不限，抢起来时按权重分。查看器自己在 viewer 子组、权重 VIEWER_WEIGHT，每个用户一个 u-<用户> 子组、权重 USER_WEIGHT，
所以一个人怎么扫，查看器和别人还拿得到自己那份。

查看器要作为委托了 io 的 systemd 服务跑（服务的 drop-in 写 Delegate=io memory pids）：服务根的 cgroup 归查看器的用户，
起来时把自己挪进 viewer 子组（开了子树控制器的组里不能直接挂进程），再在服务根上开 +io。
会话进程由启动脚本在 exec 之前把自己写进对应用户组的 cgroup.procs（环境变量 CC_VIEWER_IOCG）；
查看器和 Claude 分属两个系统用户的部署，在 sudo 换成 RUN_AS 之前写，那时进程还归查看器的用户。

服务是 KillMode=process，重启时留下的会话进程让服务的 cgroup 一直在：服务根上的 +io 不关，systemd 把新主进程放进服务根会报 EBUSY、
服务起不来（用户级 systemd 249 上就是这样，ExecStartPre 也一样放不进去）。所以关服务第一步就关掉（release），
被强杀、崩了来不及关的，由服务每次启动前拉起的 cc-cgfix@<服务>.service 关；没装这个单元就不开分盘，照原样跑。
哪一步不成（不是系统服务、没委托、没装收尾单元、写不进去）都退回原样：会话照常起，只在服务输出里说一次为什么。
"""
import os
import re
import threading
from pathlib import Path

ROOT = Path("/sys/fs/cgroup")
FIX_UNIT = Path("/etc/systemd/system/cc-cgfix@.service")   # 服务启动前关掉上次留下的 +io，见上面
VIEWER_WEIGHT = 1000   # 查看器自己：抢盘时比一个用户多拿十倍
USER_WEIGHT = 100      # 每个用户（io.weight 的默认值也是 100）
NO_OWNER = "未归属"     # 查不到主人的会话（工作流之类）放在同一个组里

_base: Path | None = None   # 服务根的 cgroup 目录；没开分盘是 None
_lock = threading.Lock()
_made: set[str] = set()     # 这次起来以后建好、设过权重的用户组
_warned: set[str] = set()   # 已经在服务输出里说过建不成的用户组，不重复刷


def _own_cgroup() -> str:
    """本进程在 cgroup v2 里的路径（/proc/self/cgroup 里 0:: 那一行）。"""
    for line in Path("/proc/self/cgroup").read_text().splitlines():
        if line.startswith("0::"):
            return line[3:]
    raise OSError("没有 cgroup v2 那一行")


def _write(path: Path, text: str) -> None:
    with open(path, "w") as f:
        f.write(text)


def setup(root: Path = ROOT, fix_unit: Path = FIX_UNIT, cgroup: str | None = None, main: bool | None = None) -> str:
    """起来时调一次：条件都满足就把自己挪进 viewer 子组、开 +io、设权重。返回给服务输出的一句话。
    main：自己是不是服务的主进程（不给就按父进程是不是 systemd 判断）。"""
    global _base
    try:
        path = cgroup if cgroup is not None else _own_cgroup()
    except OSError as e:
        return f"按用户分盘没开：读不出自己在哪个 cgroup（{e}），会话照常起"
    base = root / path.lstrip("/")
    # 只有服务的主进程在服务根上做：从会话里起的测试实例要么在 u-<用户> 组里，要么（还没开分盘时）就在服务根里，
    # 在那里动了会把别人的会话进程挪乱。两个服务的 ExecStart 最后都 exec 成 python，主进程的父进程就是 systemd
    if not base.name.endswith(".service") or not (os.getppid() == 1 if main is None else main):
        return f"按用户分盘没开：查看器不是作为 systemd 服务的主进程跑的（在 {path}），会话照常起"
    if not fix_unit.exists():
        return f"按用户分盘没开：没装 {fix_unit.name}（开了以后服务被强杀会起不来），会话照常起"
    try:
        if "io" not in (base / "cgroup.controllers").read_text().split():
            return "按用户分盘没开：服务没有委托 io 控制器（drop-in 的 Delegate），会话照常起"
        if not os.access(base / "cgroup.subtree_control", os.W_OK) or not os.access(base / "cgroup.procs", os.W_OK):
            return "按用户分盘没开：服务的 cgroup 不归查看器（委托要等服务重启以后才生效），会话照常起"
        viewer = base / "viewer"
        viewer.mkdir(exist_ok=True)
        # 服务根上的进程（查看器自己、起来时已经拉起的帮手）都挪进 viewer：开了子树控制器的组里不能直接挂进程
        for pid in (base / "cgroup.procs").read_text().split():
            try:
                _write(viewer / "cgroup.procs", pid)
            except ProcessLookupError:   # 读完到写之间退了
                pass
        _write(base / "cgroup.subtree_control", "+io")
        _write(viewer / "io.weight", f"default {VIEWER_WEIGHT}")
    except OSError as e:
        return f"按用户分盘没开：{type(e).__name__}: {e}，会话照常起"
    _base = base
    return f"按用户分盘开了：查看器权重 {VIEWER_WEIGHT}，每个用户 {USER_WEIGHT}（{path}）"


def group_name(user: str | None) -> str:
    """用户组的目录名：u- 开头（和 cgroup 自己的接口文件分开），斜杠、换行这类换成下划线。"""
    return "u-" + (re.sub(r"[/\x00\n\r]", "_", user)[:100] if user else NO_OWNER)


def procs_for(user: str | None) -> str | None:
    """拉起这个用户的会话之前调：返回要写进的 cgroup.procs 路径（交给启动脚本），没开分盘或建不成就是 None（照原样起）。"""
    base = _base
    if base is None:
        return None
    name = group_name(user)
    d = base / name
    with _lock:
        if name not in _made:
            try:
                d.mkdir(exist_ok=True)
                _write(d / "io.weight", f"default {USER_WEIGHT}")
            except OSError as e:
                if name not in _warned:
                    _warned.add(name)
                    print(f"按用户分盘：{name} 建不成（{type(e).__name__}: {e}），这个用户的会话照原样起", flush=True)
                return None
            _made.add(name)
    return str(d / "cgroup.procs")


def release() -> None:
    """关服务第一步：服务根上的 +io 关掉，重启时新主进程才放得进服务根（见开头）。会话进程留在各自的组里，只是不再分盘。"""
    global _base
    base, _base = _base, None
    if base is None:
        return
    try:
        _write(base / "cgroup.subtree_control", "-io")
        print("关服务：按用户分盘关了（服务根上的 +io）", flush=True)
    except OSError as e:
        print(f"关服务：按用户分盘没关掉（{type(e).__name__}: {e}），下次启动前由 cc-cgfix 关", flush=True)
