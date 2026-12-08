"""hostfs.py 的小助手：以运行 Claude 的那个系统用户（instance.RUN_AS）的身份，替查看器打开文件、查状态、列目录、
找文件、跑个小命令、给那边的进程发信号（为什么要它、怎么用见 hostfs.py 开头）。

由查看器经 sudo 拉起（python -I，不从当前目录导入任何东西），标准输入是和查看器之间的一个 socketpair，别的什么都不听。
一来一回都是「4 字节长度 + JSON」：请求 {"id", "op", ...参数}，回复 {"id", "ok": true, "r": 结果, "fd": 带没带文件描述符}
或 {"id", "ok": false, "errno", "msg", "file"}。打开文件时把文件描述符随回复一起交回去（SCM_RIGHTS），读写在查看器那边做，
大文件也不用经这里转一遍。每个请求一个线程，某个挂载卡住只卡住那一个请求。查看器那头一关就退出。
只用标准库。
"""
# 共用环境的小助手可交给 Go 版双跑前台 bin/hostfs-dual（存在该二进制时启用）。
# 前台用 Go 版回所有请求，另拉一份这个文件（带 CC_HOSTFS_PY=1，走下面的旧代码）当影子，只读的请求两边比对；对不上或出错就当场改由旧的回，
# 并写下切回标记 ~/.cc_viewer/hostfs_dual/tripped（有它就一直走旧的）。开关文件在才换；退回就删开关文件（前台两秒内转给旧的）。独立环境用的是另装的拷贝，不经过这里。
import os as _os
import pwd as _pwd
import sys as _sys

if _os.environ.get("CC_HOSTFS_PY") != "1":
    _me = _pwd.getpwuid(_os.getuid())
    _next = _os.path.dirname(_os.path.abspath(__file__)) + "_next"
    _on = _os.path.join(_next, "ops", "hostfs", "on")
    _dual = _os.path.join(_me.pw_dir, ".cc_viewer", "hostfs_dual")
    if not _me.pw_name.startswith("cciso_") and _os.path.exists(_on) and not _os.path.exists(_os.path.join(_dual, "tripped")):
        _os.environ.update(CC_HOSTFS_PYTHON=_sys.executable, CC_HOSTFS_HELPER=_os.path.abspath(__file__),
                           CC_HOSTFS_DUAL_DIR=_dual, CC_HOSTFS_DUAL_ON=_on)
        try:
            _os.execv(_os.path.join(_next, "bin", "hostfs-dual"), ["hostfs-dual"])
        except OSError as _e:   # 前台起不来就照旧走下面的旧代码，在查看器日志里写明
            print(f"读文件小助手双跑前台起不来（{_e}），这次照旧用 Python 小助手", file=_sys.stderr, flush=True)

import array
import base64
import errno
import json
import os
import pathlib
import socket
import struct
import subprocess
import sys
import threading

sock = socket.socket(fileno=os.dup(0))
os.close(0)
send_lock = threading.Lock()
# 清点只回变化（tree2）：查看器每几秒清点一趟 projects 底下全部会话文件，文件多时整份回包可达数 MB，
# 光查看器那边解析就占它全局锁的百分之几。这里记住每个 (根目录, 式样) 上一次给出的那一份，查看器带着它手上那份的号来问，
# 号是这个进程上一次给的就只回差别（tree_diff），查看器照着拼出来和整份的一样（连先后）；号对不上（小助手重新拉起过、别处先问过）整份给
TREES = {}   # (根目录, 式样) → (号, {路径: [大小, 修改时间]})
TREES_LOCK = threading.Lock()
TOKEN = os.urandom(8).hex()   # 这个小助手进程的标识：查看器手上的号不是这个进程发的就整份给
_gen = [0]


def list_tree(root: str, patterns) -> dict:
    """一趟清点 root 底下符合这几个式样的文件 → [大小, 修改时间]，取的时候没了的不列；同 tree 那段"""
    out = {}
    for pattern in patterns:
        for p in pathlib.Path(root).glob(pattern):
            try:
                st = os.stat(p)
            except OSError:
                continue
            out[str(p)] = [st.st_size, st.st_mtime]
    return out


def tree_diff(old: dict, new: dict):
    """把 old 改成 new 的改法，先后照 new（查看器照它拼出来的和整份给的一样，连先后都一样）：
    edit 是一串 ["k", n]（沿用 old 接下来的 n 个）、["d", n]（去掉 old 接下来的 n 个）、["i", [[路径, 大小, 修改时间], …]]（插进这几个）；
    set 是沿用的里面大小或修改时间变了的 [[在 new 里的下标, 大小, 修改时间], …]。
    沿用的在 new 里的先后和 old 里不一样（列目录的先后变了）就没法这样说，返回 None，整份给"""
    pos = {k: i for i, k in enumerate(old)}
    edit, chg, j = [], [], 0
    for n, (k, v) in enumerate(new.items()):
        i = pos.get(k)
        if i is None:
            if edit and edit[-1][0] == "i":
                edit[-1][1].append([k, *v])
            else:
                edit.append(["i", [[k, *v]]])
            continue
        if i < j:
            return None
        if i > j:
            edit.append(["d", i - j])
        if edit and edit[-1][0] == "k":
            edit[-1][1] += 1
        else:
            edit.append(["k", 1])
        j = i + 1
        if old[k] != v:
            chg.append([n, *v])
    if j < len(old):
        edit.append(["d", len(old) - j])
    return {"edit": edit, "set": chg}


def flags_of(mode: str) -> int:
    """open() 的模式字符串 → os.open 的标志，和内置 open 的规矩一样。"""
    plus = "+" in mode
    if "r" in mode:
        f = os.O_RDWR if plus else os.O_RDONLY
    elif "w" in mode:
        f = (os.O_RDWR if plus else os.O_WRONLY) | os.O_CREAT | os.O_TRUNC
    elif "a" in mode:
        f = (os.O_RDWR if plus else os.O_WRONLY) | os.O_CREAT | os.O_APPEND
    elif "x" in mode:
        f = (os.O_RDWR if plus else os.O_WRONLY) | os.O_CREAT | os.O_EXCL
    else:
        raise ValueError(f"认不出的打开方式：{mode}")
    return f | os.O_CLOEXEC


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


def handle(req: dict):
    """办一件事：返回 (结果, 要交回去的文件描述符或 None)。"""
    op = req["op"]
    if op == "stat":
        st = os.stat(req["path"], follow_symlinks=req.get("follow", True))
        return [*st[:10], st.st_atime, st.st_mtime, st.st_ctime, st.st_atime_ns, st.st_mtime_ns, st.st_ctime_ns], None
    if op == "open":
        return None, os.open(req["path"], flags_of(req["mode"]), 0o666)
    if op == "listdir":
        return os.listdir(req["path"]), None
    if op == "glob":   # 和 pathlib 的 glob 同一套规矩（隐藏文件也算），所以直接用它
        return [str(p) for p in pathlib.Path(req["root"]).glob(req["pattern"])], None
    if op == "tree":   # 一趟清点 root 底下符合这几个式样的文件 → [大小, 修改时间]，取的时候没了的不列（hostfs.tree，两边是同一段代码）
        out = {}
        for pattern in req["patterns"]:
            for p in pathlib.Path(req["root"]).glob(pattern):
                try:
                    st = os.stat(p)
                except OSError:
                    continue
                out[str(p)] = [st.st_size, st.st_mtime]
        return out, None
    if op == "tree2":   # 同 tree，只是 base（查看器手上那份：[TOKEN, 号]）是这个进程上一次给的就只回差别（hostfs.tree_delta、core/where.py）
        key = (req["root"], tuple(req["patterns"]))
        new = list_tree(req["root"], req["patterns"])
        with TREES_LOCK:
            _gen[0] += 1
            gen = _gen[0]
            last = TREES.get(key)
            TREES[key] = (gen, new)
        if last is not None and req.get("base") == [TOKEN, last[0]]:
            d = tree_diff(last[1], new)
            if d is not None:
                return {"token": TOKEN, "gen": gen, **d}, None
        return {"token": TOKEN, "gen": gen, "full": new}, None
    if op == "stats":   # 一次查好几个文件 → 各自 [大小, 修改时间 ns, inode]，查不了的是 null（hostfs.stat_many：侧边栏一页几百张卡片不用一个个来回）
        out = []
        for p in req["paths"]:
            try:
                st = os.stat(p)
            except OSError:
                out.append(None)
                continue
            out.append([st.st_size, st.st_mtime_ns, st.st_ino])
        return out, None
    if op == "heads":   # 一次读好几个文件的开头 → 各自 [inode, 大小, 开头那么多字节（base64）]，打不开的是 null（hostfs.heads_many：重启后整批核对调用表存盘）
        out = []
        for p, n in req["items"]:
            try:
                with open(p, "rb") as f:
                    st = os.fstat(f.fileno())
                    out.append([st.st_ino, st.st_size, b64(f.read(n))])
            except OSError:
                out.append(None)
        return out, None
    if op == "realpath":
        return os.path.realpath(req["path"], strict=req.get("strict", False)), None
    if op == "readlink":
        return os.readlink(req["path"]), None
    if op == "mkdir":
        pathlib.Path(req["path"]).mkdir(req.get("mode", 0o777), req.get("parents", False), req.get("exist_ok", False))
        return None, None
    if op == "read":   # 在这边读完再交回去：/proc 里有的文件（比如 wchan）按读的那一刻是谁来判断给不给看
        with open(req["path"], "rb") as f:
            return b64(f.read(req.get("limit", 1 << 20))), None
    if op == "run":
        try:
            p = subprocess.run(req["argv"], stdin=subprocess.DEVNULL, capture_output=True, timeout=req.get("secs", 30),
                               cwd=req.get("cwd"))
        except subprocess.TimeoutExpired as e:
            return {"rc": None, "out": b64(e.stdout or b""), "err": b64(e.stderr or b"")}, None
        return {"rc": p.returncode, "out": b64(p.stdout), "err": b64(p.stderr)}, None
    if op == "kill":
        os.kill(int(req["pid"]), int(req["sig"]))
        return None, None
    raise ValueError(f"不认识的操作：{op}")


def reply(rid, body: dict, fd: int | None = None):
    data = json.dumps({"id": rid, **body}, ensure_ascii=False).encode()
    frame = struct.pack("!I", len(data)) + data
    with send_lock:
        try:
            if fd is None:
                sock.sendall(frame)
            else:   # 描述符挂在这一帧的头几个字节上，查看器那边按到达顺序认领
                n = sock.sendmsg([frame], [(socket.SOL_SOCKET, socket.SCM_RIGHTS, array.array("i", [fd]))])
                sock.sendall(frame[n:])
        except OSError:
            os._exit(0)   # 查看器那头没了
        finally:
            if fd is not None:
                os.close(fd)


def serve(req: dict):
    rid = req.get("id")
    try:
        r, fd = handle(req)
    except OSError as e:
        reply(rid, {"ok": False, "errno": e.errno or errno.EIO, "msg": e.strerror or str(e), "file": e.filename})
        return
    except Exception as e:   # 参数不对之类：照样回一句，不能让查看器那边干等到超时
        reply(rid, {"ok": False, "errno": errno.EINVAL, "msg": f"{type(e).__name__}: {e}", "file": None})
        return
    reply(rid, {"ok": True, "r": r, "fd": fd is not None}, fd)


def read_exact(n: int) -> bytes:
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise EOFError
        buf += chunk
    return buf


def main():
    try:
        while True:
            (n,) = struct.unpack("!I", read_exact(4))
            req = json.loads(read_exact(n))
            threading.Thread(target=serve, args=(req,), daemon=True).start()
    except (EOFError, OSError):
        pass
    except Exception as e:   # 收到的东西解析不了：说明两边对不上，退出让查看器重新拉起
        print(f"hostfs 小助手（{os.getpid()}）收到解析不了的请求，退出：{type(e).__name__}: {e}", file=sys.stderr, flush=True)
    os._exit(0)


if __name__ == "__main__":
    main()
