"""以运行 Claude 的那个系统用户的身份读写「Claude 那边」的东西：会话记录、各号的配置目录、工作目录、Claude 跑起来的进程。

多人共用的实例可以让查看器以专用系统用户运行，Claude 以另一个用户运行（instance.RUN_AS）：
大家的 Claude 都是 RUN_AS，查看器要是也是这个用户，它们就能改查看器的数据（用户和密码、会话主人、账本、预定、调用记录），
也能杀掉、冒充查看器和网络闸门。分开以后，查看器自己却读不到 RUN_AS 的会话了：
Claude Code 写会话记录时把文件权限定成只有 RUN_AS 能读，加用户组、ACL 都不管用。所以查看器经 sudo 起一个以 RUN_AS
身份运行的小助手（hostfs_helper.py，和查看器之间只有一对 socketpair），Claude 那边的文件一律由它打开，
再把打开的文件描述符交回来（SCM_RIGHTS），读写照常在查看器这边做；查状态、列目录、找文件、在那边跑个小命令、
给那边的进程发信号也都由它代办。拉起 CLI 不经它，经 sudo 直接换用户（chat.cli_launch、claude_as_user.sh）。

用法：凡是指向 Claude 那边的路径，一律用这里的 Path（和 pathlib.Path 一样用）和 HOME（那个用户的家目录）；
查看器自己的数据目录（instance.DATA）照旧用 pathlib.Path。用户或 CLI 交过来的路径（按路径打开会话、浏览文件夹、取图片、
钩子里的记录路径）尤其要用这里的 Path：用 pathlib.Path 就成了以查看器自己的身份去读，读得到它存密码和账本的目录。
Path 对象固定携带运行身份，复制和派生路径保持身份；共用环境仍使用 instance.RUN_AS。
本机同身份直接读写，跨身份通过各自的小助手；for_user 只接受已登记的独立用户。
测试时设环境变量 CC_VIEWER_HOSTFS=helper，同一个用户也走小助手。
只用标准库（状态栏脚本、只读模式都会经 calls.py 导入它）。
"""
import array
import base64
import contextlib
import errno
import io
import json
import os
import pathlib
import pwd
import socket
import struct
import subprocess
import sys
import threading
import time

from core import instance

ME = pwd.getpwuid(os.getuid()).pw_name
SPLIT = bool(instance.RUN_AS) and (instance.RUN_AS != ME or os.environ.get("CC_VIEWER_HOSTFS") == "helper")
HELPER = pathlib.Path(__file__).resolve().parent.parent / "hostfs_helper.py"
TIMEOUT = 20   # 一件事最多等这么久（比如路过一个没响应的 sshfs 挂载），过了就当出错，不让调用的地方一直卡着
OPS = {"stat": "查看", "open": "打开", "listdir": "列出", "glob": "查找", "realpath": "解析", "readlink": "读软链接",
       "mkdir": "建目录", "read": "读取", "run": "执行命令", "kill": "发信号", "tree": "清点", "stats": "查看", "heads": "读开头",
       "tree2": "清点"}


class _Client:
    """和小助手之间的那条连接。几个线程可以同时发请求：按编号认回复，由一个收信线程分发；
    文件描述符随回复的头几个字节到达，按到达的先后排队，解析到带描述符的那一帧时认领。
    小助手没了（被杀、sudo 起不来）就让还在等的请求都报错，下一个请求再重新拉起。"""

    def __init__(self, run_as=None, helper=None):
        self.run_as = run_as or instance.RUN_AS or ME
        self.helper = helper or HELPER   # 原生文件助手复用同一套UID/描述符传输；默认入口不变
        self.lock = threading.Lock()
        self.sock: socket.socket | None = None
        self.proc: subprocess.Popen | None = None
        self.pending: dict[int, list] = {}   # 编号 → [Event, 回复, 描述符]
        self.seq = 0
        self.started = 0.0

    def _start(self):
        if self.started and time.monotonic() - self.started < 1:   # 刚起过又没了：别一直狂拉
            time.sleep(1)
        a, b = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        argv = [sys.executable, "-I", str(self.helper)]
        if self.run_as in _private:
            argv = ["sudo", "-n", "--", "/usr/local/libexec/cc-viewer-isolation", "hostfs", _private[self.run_as]]
        elif self.run_as != ME:
            argv = ["sudo", "-n", "-u", self.run_as, "--", *argv]
        try:
            # 输出接到查看器自己的日志里；单独一个会话，终端里按 Ctrl+C 不会直接打到它
            self.proc = subprocess.Popen(argv, stdin=b, stdout=subprocess.DEVNULL, start_new_session=True)
        finally:
            b.close()
        self.sock, self.started = a, time.monotonic()
        threading.Thread(target=self._recv, args=(a, self.proc), daemon=True, name="hostfs-recv").start()

    def _recv(self, sock: socket.socket, proc: subprocess.Popen):
        # 收到的字节接在 bytearray 后面，解析完的帧一次从开头剪掉：清点（tree）的回包有三四 MB，
        # 以前 bytes 每收 64KB 就把整个缓冲区拼一遍、每解一帧又把剩下的拷一遍，一包要拷几十遍
        buf, fds = bytearray(), []
        why = "小助手退出了"
        try:
            while True:
                data, anc, _, _ = sock.recvmsg(1 << 16, socket.CMSG_SPACE(64 * 4), socket.MSG_CMSG_CLOEXEC)
                for level, kind, raw in anc:
                    if level == socket.SOL_SOCKET and kind == socket.SCM_RIGHTS:
                        got = array.array("i")
                        got.frombytes(raw[:len(raw) - len(raw) % got.itemsize])
                        fds.extend(got)
                if not data:
                    break
                buf += data
                pos = 0
                while len(buf) - pos >= 4:
                    (n,) = struct.unpack_from("!I", buf, pos)
                    if len(buf) - pos < 4 + n:
                        break
                    msg = json.loads(buf[pos + 4:pos + 4 + n])
                    pos += 4 + n
                    fd = fds.pop(0) if msg.get("fd") and fds else None
                    if msg.get("fd") and fd is None:
                        # 那边交了描述符、这边没收到：本进程文件数用光时内核会把它丢掉（MSG_CTRUNC）。不能把空的当成打开好的文件交出去
                        # （那样会在 io.open 里报一堆 TypeError），照文件用光报错
                        msg = {"ok": False, "errno": errno.EMFILE, "file": msg.get("file"),
                               "msg": "收不到小助手交回的文件描述符，多半是查看器的文件数用光了（看查看器的日志）"}
                    slot = self.pending.pop(msg.get("id"), None)
                    if slot:
                        slot[1], slot[2] = msg, fd
                        slot[0].set()
                    elif fd is not None:   # 等的人已经超时走了
                        os.close(fd)
                if pos:
                    del buf[:pos]
        except (OSError, ValueError) as e:
            why = f"和小助手的连接出错：{e}"
        with self.lock:
            if self.sock is sock:
                self.sock = None
            dead = [k for k, v in self.pending.items() if v[3] is sock]
            for k in dead:
                slot = self.pending.pop(k)
                slot[1] = {"ok": False, "errno": errno.EIO, "msg": f"{why}（以 {self.run_as} 身份读写的小助手，看查看器的日志）"}
                slot[0].set()
        sock.close()
        for fd in fds:
            os.close(fd)
        with contextlib.suppress(Exception):
            proc.wait(timeout=5)

    def call(self, op: str, timeout: float = TIMEOUT, **kw):
        """办一件事，返回 (结果, 文件描述符或 None)；那边出错就在这边抛同样的 OSError。"""
        with self.lock:
            if self.sock is None:
                self._start()
            self.seq += 1
            rid, sock = self.seq, self.sock
            slot = self.pending[rid] = [threading.Event(), None, None, sock]
            data = json.dumps({"id": rid, "op": op, **kw}, ensure_ascii=False).encode()
            try:
                sock.sendall(struct.pack("!I", len(data)) + data)
            except OSError as e:
                self.pending.pop(rid, None)
                raise OSError(errno.EIO, f"发不出去给小助手：{e}") from None
        if not slot[0].wait(timeout):
            with self.lock:
                self.pending.pop(rid, None)
            raise OSError(errno.ETIMEDOUT, f"以 {self.run_as} 身份{OPS.get(op, op)}等了 {timeout:.0f} 秒没回来",
                          kw.get("path") or kw.get("root"))
        msg = slot[1]
        if not msg.get("ok"):
            raise OSError(msg.get("errno") or errno.EIO, msg.get("msg") or "小助手出错", msg.get("file"))
        return msg.get("r"), slot[2]


_client = _Client()
_private = {}
_clients = {}
_clients_lock = threading.Lock()


def register_private(user, key):
    import re
    # 用户名只是这边认客户端用的；真正换成谁由系统组件按编号查它自己的登记（private_root.py），这里只防乱写的名字。
    # 新建的环境按登录名起用户名（isolation.create），老版本建的是 cciso_ 加编号
    if not re.fullmatch(r"[0-9a-f]{32}", key) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", user):
        raise ValueError("独立环境身份不合法")
    with _clients_lock:
        _private[user] = key


def client_for(user=None):
    if not user or user == (instance.RUN_AS or ME):
        return _client if SPLIT else None
    with _clients_lock:
        if user not in _private:
            raise PermissionError("没有登记这个独立系统用户")
        if user not in _clients:
            _clients[user] = _Client(user)
        return _clients[user]


def for_user(path, user):
    client_for(user)   # 未登记的名字不能借文件接口变成 sudo 的目标
    return HostPath(path, run_as=user)


class HostPath(pathlib.PosixPath):
    """和 pathlib.Path 一样用，只是碰文件系统的那几样（查状态、打开、列目录、找文件、解析软链接、建目录）由小助手以
    运行 Claude 的用户的身份去做。exists、is_file、is_dir、read_bytes、read_text 这些都是基于 stat 和 open 的，跟着就对了。
    拼出来的路径（/、parent、with_suffix……）还是 HostPath。没列在这里的写操作（删除、改名……）照旧以查看器自己的身份做，
    对那边的文件做不成，本来也不该做。"""

    def __init__(self, *segments, run_as=None):
        self.run_as = run_as or (getattr(segments[0], "run_as", None) if segments else None) or instance.RUN_AS or ME
        super().__init__(*segments)

    def with_segments(self, *segments):
        return type(self)(*segments, run_as=self.run_as)

    def __eq__(self, other):
        return isinstance(other, HostPath) and super().__eq__(other) is True and self.run_as == other.run_as

    def __hash__(self):
        return hash((super().__hash__(), self.run_as))

    @property
    def client(self):
        return client_for(self.run_as)

    def stat(self, *, follow_symlinks=True):
        if not (c := self.client):
            return super().stat(follow_symlinks=follow_symlinks)
        r, _ = c.call("stat", path=str(self), follow=follow_symlinks)
        return os.stat_result(r)

    def open(self, mode="r", buffering=-1, encoding=None, errors=None, newline=None):
        if not (c := self.client):
            return super().open(mode, buffering, encoding, errors, newline)
        if "b" not in mode:
            encoding = io.text_encoding(encoding)
        _, fd = c.call("open", path=str(self), mode=mode)
        return io.open(fd, mode, buffering, encoding, errors, newline)

    def iterdir(self):
        if not (c := self.client):
            yield from super().iterdir()
            return
        names, _ = c.call("listdir", path=str(self))
        for name in names:
            yield self / name

    def glob(self, pattern, *, case_sensitive=None):
        if not (c := self.client):
            yield from super().glob(pattern, case_sensitive=case_sensitive)
            return
        found, _ = c.call("glob", root=str(self), pattern=pattern)
        for p in found:
            yield self.with_segments(p)

    def rglob(self, pattern, *, case_sensitive=None):
        return self.glob(f"**/{pattern}", case_sensitive=case_sensitive)

    def resolve(self, strict=False):
        if not (c := self.client):
            return super().resolve(strict=strict)
        r, _ = c.call("realpath", path=str(self.absolute()), strict=strict)
        return self.with_segments(r)

    def readlink(self):
        if not (c := self.client):
            return super().readlink()
        r, _ = c.call("readlink", path=str(self))
        return self.with_segments(r)

    def mkdir(self, mode=0o777, parents=False, exist_ok=False):
        if not (c := self.client):
            return super().mkdir(mode, parents, exist_ok)
        c.call("mkdir", path=str(self), mode=mode, parents=parents, exist_ok=exist_ok)

    def expanduser(self):
        """运行身份随路径传播，转换、拼接和解析软链接都不改变它。"""
        if not (self.drive or self.root) and self.parts and self.parts[0] == "~":
            home = pwd.getpwnam(self.run_as).pw_dir if self.run_as in _private else instance.HOME
            return self.with_segments(home, *self.parts[1:])
        return self


class Path(pathlib.PosixPath):
    """保留原来同身份时使用标准 Path 的行为（状态栏可能仍由 Python 3.10 执行）。
    跨身份对象只由 Python 3.12 的查看器构造；再次包装时不得丢掉已有身份。
    """
    def __new__(cls, *segments, run_as=None):
        user = run_as or (getattr(segments[0], "run_as", None) if segments else None)
        if user or SPLIT:
            return HostPath(*segments, run_as=user)
        return pathlib.Path(*segments)


HOME = Path(instance.HOME)


def read_small(path, limit: int = 1 << 20, run_as=None) -> bytes:
    """在那边读完再拿回来。/proc 里有的文件（比如 wchan）按读的那一刻是谁来决定给不给看，打开了交过来再读就看不到了。"""
    c = client_for(run_as or getattr(path, "run_as", None))
    if c is None:
        with open(path, "rb") as f:
            return f.read(limit)
    r, _ = c.call("read", path=str(path), limit=limit)
    return base64.b64decode(r)


_stats_unknown: set = set()   # 不认 stats 的小助手（独立环境装的旧拷贝）：说过一次，以后这个身份直接一个个查


def stat_many(paths) -> list[tuple[int, int, int] | None]:
    """这几个文件此刻的 (大小, 修改时间 ns, inode)，和 paths 一一对应；查不了的是 None（用的地方照原来的路当场查，会照原样报错）。
    同一个身份的一次问完（小助手的 stats）：侧边栏一页几百张卡片的冷热，以前每张都要经小助手来回好几趟。
    小助手不认这个操作（独立环境装的旧拷贝）就一个个查，结果一样，只是慢"""
    paths = list(paths)
    out: list = [None] * len(paths)
    groups: dict = {}
    for i, p in enumerate(paths):
        groups.setdefault(getattr(p, "run_as", None), []).append(i)
    for run_as, idx in groups.items():
        c = client_for(run_as)
        if c is not None and run_as not in _stats_unknown:
            try:
                r, _ = c.call("stats", paths=[str(paths[i]) for i in idx])
            except OSError as e:
                if "不认识的操作" not in str(e):
                    raise
                _stats_unknown.add(run_as)
                print(f"以 {run_as or instance.RUN_AS or ME} 身份的小助手不认一次查好几个文件（stats），改成一个个查：{e}", flush=True)
            else:
                for i, v in zip(idx, r):
                    out[i] = tuple(v) if v is not None else None
                continue
        for i in idx:
            try:
                st = paths[i].stat() if c is not None else os.stat(paths[i])
            except OSError:
                continue
            out[i] = (st.st_size, st.st_mtime_ns, st.st_ino)
    return out


_heads_unknown: set = set()   # 不认 heads 的小助手（独立环境装的旧拷贝、换代码以前起的）：说过一次，以后这个身份直接一个个读


def heads_many(items) -> list[tuple[int, int, bytes] | None]:
    """items 是 [(文件, 字节数)]：各自此刻的 (inode, 大小, 开头那么多字节)，和 items 一一对应；打不开的是 None。
    同一个身份的一次问完（小助手的 heads）：重启后整批核对调用表存盘，以前一个文件经小助手来回一趟（打开、交回描述符），一万多个要排一万多次。
    小助手不认这个操作就一个个打开读，结果一样，只是慢"""
    items = list(items)
    out: list = [None] * len(items)
    groups: dict = {}
    for i, (p, _) in enumerate(items):
        groups.setdefault(getattr(p, "run_as", None), []).append(i)
    for run_as, idx in groups.items():
        c = client_for(run_as)
        if c is not None and run_as not in _heads_unknown:
            try:
                r, _ = c.call("heads", items=[[str(items[i][0]), items[i][1]] for i in idx])
            except OSError as e:
                if "不认识的操作" not in str(e):
                    raise
                _heads_unknown.add(run_as)
                print(f"以 {run_as or instance.RUN_AS or ME} 身份的小助手不认一次读好几个文件的开头（heads），改成一个个读：{e}", flush=True)
            else:
                for i, v in zip(idx, r):
                    out[i] = (v[0], v[1], base64.b64decode(v[2])) if v is not None else None
                continue
        for i in idx:
            p, n = items[i]
            try:
                with (p.open("rb") if c is not None else open(p, "rb")) as f:
                    st = os.fstat(f.fileno())
                    out[i] = (st.st_ino, st.st_size, f.read(n))
            except OSError:
                continue
    return out


def tree(root, patterns) -> dict[str, list]:
    """root 底下符合这几个式样（glob 的写法）的文件 → [大小, 修改时间]，取的时候没了的不列。
    总览要知道几千个会话和子代理文件变没变，经小助手一个个查要几秒，所以一趟清点完再拿回来（代码和小助手的 tree 那段一样）。
    独立环境的小助手是系统组件装的一份拷贝，重装以前不认这件事，会报「不认识的操作」，由调用的地方改回一个个查。"""
    c = client_for(getattr(root, "run_as", None))
    if c is not None:
        r, _ = c.call("tree", root=str(root), patterns=list(patterns))
        return r
    out = {}
    for pattern in patterns:
        for p in pathlib.Path(root).glob(pattern):
            try:
                st = os.stat(p)
            except OSError:
                continue
            out[str(p)] = [st.st_size, st.st_mtime]
    return out


_tree2_no: dict = {}   # 身份 → 说过不认 tree2 的那个小助手进程（独立环境装的旧拷贝、换代码以前起的）：同一个进程不再问，换了进程（relaunch、重新拉起）再试


def tree_delta(root, patterns, base):
    """同 tree，只是带着手上那份的号问（base：小助手上一次给的 [标识, 号]，没有是 None），小助手对得上就只回差别（hostfs_helper.tree_diff）：
    返回小助手给的 {"token", "gen", "full"} 或 {"token", "gen", "edit", "set"}，拼法见 core/where.py。
    不经小助手（同一个身份，直接在本进程里清点，用不着省回包）、小助手不认这件事，返回 None，由调用的地方照旧整份清点（tree）"""
    run_as = getattr(root, "run_as", None)
    c = client_for(run_as)
    if c is None or (c.proc is not None and _tree2_no.get(run_as) is c.proc):
        return None
    try:
        r, _ = c.call("tree2", root=str(root), patterns=list(patterns), base=base)
    except OSError as e:
        if "不认识的操作" not in str(e):
            raise
        _tree2_no[run_as] = c.proc
        print(f"以 {run_as or instance.RUN_AS or ME} 身份的小助手不认只回变化的清点（tree2），这个小助手改成整份清点：{e}", flush=True)
        return None
    return r


def relaunch(run_as=None, wait: float = 120) -> bool:
    """这个身份的小助手换成新拉起的（换了 hostfs_helper.py 以后不重启查看器也能用上）：新请求一律走新进程，
    旧进程把已经交给它的请求答完（最多等 wait 秒）再关掉它那头，它读到结尾自己退出，收信线程随后收尾（_recv），手上的请求不会失败。
    不经小助手的身份返回 False"""
    c = client_for(run_as)
    if c is None:
        return False
    with c.lock:
        old, c.sock = c.sock, None   # 下一个请求由 call 里的 _start 拉起新的
    if old is None:
        return True

    def drain():
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            with c.lock:
                busy = any(v[3] is old for v in c.pending.values())
            if not busy:
                break
            time.sleep(0.2)
        with contextlib.suppress(OSError):
            old.shutdown(socket.SHUT_WR)

    threading.Thread(target=drain, daemon=True, name="hostfs-relaunch").start()
    return True


def run(argv: list[str], timeout: float = 30, cwd=None, run_as=None) -> tuple[int | None, bytes, bytes]:
    """以那边的身份跑一个小命令（tmux、探挂载的 stat……），等它跑完：(退出码，超时是 None；标准输出；标准错误)。"""
    c = client_for(run_as or getattr(cwd, "run_as", None))
    if c is None:
        try:
            p = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout,
                               cwd=str(cwd) if cwd else None)
        except subprocess.TimeoutExpired as e:
            return None, e.stdout or b"", e.stderr or b""
        return p.returncode, p.stdout, p.stderr
    r, _ = c.call("run", timeout=timeout + 5, secs=timeout, argv=[str(a) for a in argv], cwd=str(cwd) if cwd else None)
    return r["rc"], base64.b64decode(r["out"]), base64.b64decode(r["err"])


def kill(pid: int, sig: int, run_as=None):
    """给那边的进程发信号（比如收掉停在 FUSE 上的 CLI）。查看器自己没有权限动别的用户的进程。"""
    c = client_for(run_as)
    if c is None:
        os.kill(pid, sig)
    else:
        c.call("kill", pid=pid, sig=int(sig))
