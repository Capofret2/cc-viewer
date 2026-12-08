"""查看器代管的用户级记忆（instance.json 的 memory，供多用户共用系统账号的环境开启）。

为什么：多用户共用同一个运行系统账号时，用户级的 ~/.claude/CLAUDE.md、家目录的 CLAUDE.md 和家目录那份原生自动记忆
是所有人的会话开头都会读进来的地方，锁成只读后用户要 AI「全局记住」的内容需要各自独立存放，因此由查看器按网页用户分别保管。
各人子目录照 Claude Code 原生来：项目的 CLAUDE.md、原生自动记忆都不动。
做法：
- 每个查看器用户一份用户级记忆，存在数据目录 memory/<账号键>/user/<文件名>，归查看器自己的系统用户（目录 0700、文件 0600），
  运行 Claude 的用户读不到；会话里的 AI 用代码目录的 ccmem 经人设卡的套接字读写（personas.handle 的 op=mem），
  认人靠内核报来的进程号，只碰会话所属用户自己的；查看器账号可以 --user 看、改别人的。文件内容原样存取，不做任何改写。
- 拉起 CLI 时，不管工作目录在哪，系统提示词里接上用法（chat.VIEWER_MEMORY）和这份里的 CLAUDE.md 全文（截到 25000 字节）、
  MEMORY.md 索引（同原生的读法：前 200 行、25000 字节）。原生自动记忆照常开着，管各个项目自己的。
- 拼进去的那段按会话拍快照（session_memory.json 记编号 → 版本、所属用户、正文指纹、号，正文按指纹存在 memory_snap/）：
  分身、子会话照搬父会话的（inherit），系统提示词一字不差，分叉才命中缓存；重新拉起 CLI 时缓存已经冷了
  （会话记录一小时没动过、换了号、换了所属用户）才按现在的记忆重拍，热着就沿用。旧版按工作目录拍的快照（没有 v=2）不再沿用。
独立环境、没开 memory 的实例一切照旧（没有这一段）。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone

from core import hostfs, instance
from core.instance import DATA

ROOT = DATA / "memory"
SNAP = DATA / "session_memory.json"
SNAP_TEXT = DATA / "memory_snap"        # 快照的正文：<sha256>.txt，同一份索引很多会话共用一份
INDEX = "MEMORY.md"
INDEX_LINES, INDEX_BYTES = 200, 25000   # 同原生：MEMORY.md 只读进前 200 行、25000 字节
CLAUDE = "CLAUDE.md"                    # 这个用户自己的用户级 CLAUDE.md：全文拼进开头，只截字节（同上 25000）
USER_DIR = "user"                       # 用户级那份的目录名；不以 - 开头，和旧版按工作目录分的目录键（-home-…）分得开
SNAP_V = 2                              # 快照格式：2 是用户级，旧版按工作目录拍的不沿用
MAX_FILE = 1 << 20                      # 单个文件
MAX_USER = 50 << 20                     # 一个用户合计
COLD_AFTER = 3600                       # 会话记录多久没动就当缓存已经冷了（一小时缓存的时效）
KEY_MAX = 200                           # 目录键超过这么长就截短加指纹（原生也截，指纹算法没公开，见 _resolve）
GREP_MAX = 500
TZ8 = timezone(timedelta(hours=8))


class Bad(Exception):
    pass


def on(private) -> bool:
    """这个会话用不用查看器代管的记忆：实例开了 memory、不是独立环境、人设卡的套接字开着（ccmem 走它）。"""
    from convo import personas
    return bool(instance.MEMORY) and not private and bool(personas.socket_path)


# ---------- 账号键、目录键（迁移脚本 cc-split/记忆迁移/migrate.py 也用这两个） ----------

_PLAIN = re.compile(r"[A-Za-z0-9._@-]+")


def user_key(name: str) -> str:
    """网页账号 → 数据目录里的目录名：只含字母数字和 ._@- 的照用；以点或 u_ 开头的、带别的字符的写成 u_ 加 UTF-8 十六进制（两种不会撞）。"""
    if _PLAIN.fullmatch(name) and not name.startswith((".", "u_")):
        return name
    return "u_" + name.encode().hex()


def dir_key(path: str) -> str:
    """项目目录 → 目录键：和原生 ~/.claude/projects 下的目录名一样，非字母数字换成 -；太长的截到 200 加 16 位 sha256。"""
    key = re.sub(r"[^A-Za-z0-9]", "-", path)
    if len(key) <= KEY_MAX:
        return key
    return key[:KEY_MAX] + "-" + hashlib.sha256(path.encode()).hexdigest()[:16]


# ---------- 存取 ----------

_glock = threading.Lock()
_ulocks: dict[str, threading.Lock] = {}


def _ulock(user: str) -> threading.Lock:
    with _glock:
        return _ulocks.setdefault(user, threading.Lock())


def _check_name(name) -> str:
    if (not isinstance(name, str) or not name or name.startswith(".") or "/" in name or "\\" in name
            or any(ord(c) < 32 or ord(c) == 127 for c in name) or len(name.encode()) > 200):
        raise Bad(f"文件名不行：{name!r}（不能带 / 和 \\、控制字符，不能以点开头，不超过 200 字节）")
    return name


def _put(path, data: bytes):
    """先写同目录的临时文件（点开头，列文件时跳过）再改名；目录 0700、文件 0600，只有查看器自己的用户读得到。"""
    for d in (ROOT, path.parent.parent, path.parent):
        d.mkdir(exist_ok=True)
        os.chmod(d, 0o700)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _files(d) -> list[tuple[str, int, float]]:
    """(文件名, 字节数, 修改时刻)，CLAUDE.md、MEMORY.md 在最前，其余按名字排。"""
    if not d.is_dir():
        return []
    out = []
    for e in os.scandir(d):
        if e.name.startswith(".") or not e.is_file(follow_symlinks=False):
            continue
        st = e.stat(follow_symlinks=False)
        out.append((e.name, st.st_size, st.st_mtime))
    return sorted(out, key=lambda x: (x[0] not in (CLAUDE, INDEX), x[0]))


def _keys(user: str) -> list[str]:
    d = ROOT / user_key(user)
    return sorted(e for e in os.listdir(d) if not e.startswith(".") and (d / e).is_dir()) if d.is_dir() else []


def _usage(user: str) -> int:
    d = ROOT / user_key(user)
    return sum(f[1] for k in _keys(user) for f in _files(d / k))


def _text(path, name: str) -> str:
    try:
        return path.read_bytes().decode("utf-8")
    except FileNotFoundError:
        raise Bad(f"没有 {name} 这个文件（ccmem ls 看有哪些）") from None
    except UnicodeDecodeError:
        raise Bad(f"{name} 不是 UTF-8 文本，不能按文字改") from None


def _desc(path) -> str:
    """frontmatter 里的 description（没有就空）。"""
    try:
        with open(path, "rb") as f:
            head = f.read(4096).decode("utf-8", "replace").splitlines()
    except OSError:
        return ""
    if not head or head[0].strip() != "---":
        return ""
    for ln in head[1:40]:
        if ln.strip() == "---":
            break
        if m := re.match(r"\s*description:\s*(.*)", ln):
            return m.group(1).strip().strip("\"'")
    return ""


def _when(ts: float) -> str:
    return datetime.fromtimestamp(ts, TZ8).strftime("%m-%d %H:%M")


def _size(n: int) -> str:
    return f"{n} 字节" if n < 10240 else f"{n / 1024:.0f}K"


# ---------- 拼进系统提示词的快照 ----------

_lock = threading.Lock()


def _load() -> dict:
    try:
        return json.loads(SNAP.read_text())
    except FileNotFoundError:
        return {}
    except ValueError as e:   # 坏了不能拦着拉起 CLI：从头拍，代价只是这些会话下次拉起时整段重写一次
        print(f"记忆快照 {SNAP} 读不了（{e}），从空的开始", flush=True)
        return {}


_snaps: dict = _load()


def _save():
    tmp = SNAP.with_name(SNAP.name + ".tmp")
    tmp.write_text(json.dumps(_snaps, ensure_ascii=False))
    os.replace(tmp, SNAP)


def _clip(owner: str, name: str, max_lines: int | None, advice: str) -> str | None:
    """用户级那份里 name 的正文，照原生 MEMORY.md 的读法截好（max_lines 行、INDEX_BYTES 字节），截了写明后面还有多少；没有这个文件就是 None。"""
    try:
        raw = (ROOT / user_key(owner) / USER_DIR / name).read_bytes()
    except FileNotFoundError:
        return None
    text = raw.decode("utf-8", "replace")
    lines = text.splitlines(keepends=True)
    keep = "".join(lines[:max_lines]) if max_lines else text
    if len(keep.encode()) > INDEX_BYTES:
        keep = keep.encode()[:INDEX_BYTES].decode("utf-8", "ignore")
        keep = keep[:keep.rfind("\n") + 1] or keep
    keep = keep.rstrip("\n")
    if len(keep) < len(text.rstrip("\n")):
        got = keep.count("\n") + 1
        keep += f"\n\n（{name} 一共 {len(lines)} 行、{len(raw)} 字节，只读进来前 {got} 行；后面的没读进来，{advice}）"
    return keep or None


def memory_text(owner: str) -> str:
    """拼进开头的正文：这个用户的 CLAUDE.md 全文和 MEMORY.md 索引，各自没有就写还没有。"""
    c = _clip(owner, CLAUDE, None, "请精简，长的内容挪进条目文件、在 MEMORY.md 里留一行索引。")
    m = _clip(owner, INDEX, INDEX_LINES, "请把索引精简一下，细节挪进各条自己的文件里。")
    return f"`{CLAUDE}`：\n\n{c or '（还没有）'}\n\n`{INDEX}`：\n\n{m or '（还没有）'}"


def _blob(text: str) -> str:
    sha = hashlib.sha256(text.encode()).hexdigest()
    p = SNAP_TEXT / f"{sha}.txt"
    if not p.exists():
        SNAP_TEXT.mkdir(exist_ok=True)
        os.chmod(SNAP_TEXT, 0o700)
        tmp = p.with_name(p.name + f".{os.getpid()}.tmp")
        tmp.write_text(text)
        os.replace(tmp, p)
    return sha


def _cold(sid: str, snap: dict, owner: str, cwd: str, account: str | None) -> bool:
    """重新拉起 CLI 时缓存是不是已经冷了（冷了才重拍，重拍不多花钱）：换了所属用户、换了号，或者会话记录一小时没动过。
    记录查不到（新会话、刚分叉）就当热着，沿用快照。"""
    if snap.get("owner") != owner or (account and snap.get("account") and account != snap["account"]):
        return True
    path = hostfs.HOME / ".claude" / "projects" / dir_key(cwd) / f"{sid}.jsonl"
    st = hostfs.stat_many([path])[0]
    return st is not None and time.time() - st[1] / 1e9 > COLD_AFTER


def snapshot(sid: str, owner: str | None, cwd: str | None = None, account: str | None = None) -> dict | None:
    """拼系统提示词用的那份：{v, owner, sha, account, ts, text}。无主会话没有记忆（None）。
    cwd 是 None（写摘要、保温这些分叉要和主会话一字不差）就只照现有的快照，没有就是 None、不拍；cwd 只用来找会话记录、判断冷热。
    读不了数据目录抛 RuntimeError：和注入的说明一样，不在少了记忆的情况下悄悄拉起。"""
    if not owner:
        return None
    with _lock:
        snap = _snaps.get(sid)
    if snap and snap.get("v") != SNAP_V:
        snap = None   # 旧版按工作目录拍的：说明和内容都换了，沿用也对不上，重拍
    try:
        if snap and (cwd is None or not _cold(sid, snap, owner, cwd, account)):
            p = SNAP_TEXT / f"{snap['sha']}.txt"
            if p.exists():
                return {**snap, "text": p.read_text()}
        if cwd is None:
            return None
        text = memory_text(owner)
        new = {"v": SNAP_V, "owner": owner, "sha": _blob(text), "account": account, "ts": time.time()}
        with _lock:
            _snaps[sid] = new
            _save()
    except OSError as e:
        raise RuntimeError(f"读不了查看器保管的记忆（{e}），为了不在少了记忆的情况下跑，拒绝启动 Claude") from None
    return {**new, "text": text}


def inherit(sid: str, parent: str):
    """分身、子会话照搬父会话的快照：系统提示词和父会话一模一样，分叉时缓存才命中。父会话没有快照就不记（第一次拉起时自己拍）。"""
    with _lock:
        snap = _snaps.get(parent)
        if not snap:
            return
        _snaps[sid] = {**snap, "ts": time.time()}
        _save()


# ---------- ccmem 的服务端（personas.handle 的 op=mem 转来） ----------

def handle(req: dict, user: str, sid: str) -> str:
    """ccmem 的一条命令，返回要打到标准输出上的字；不成立就抛 Bad。"""
    from convo import chat
    from ledger import users
    from private import isolation
    if not on(bool(isolation.for_sid(sid))):
        raise Bad("这个会话没用查看器代管的记忆（这个实例没开，或者是独立环境），记忆照 Claude Code 原生的自动记忆来")
    who = user
    if req.get("user") not in (None, "", user):
        if not chat.owner_admin(sid):
            raise Bad("只有查看器账号能看、改别人的记忆")
        who = req["user"]
        if who not in users.names():
            raise Bad(f"没有这个网页账号：{who}")
    cmd = req.get("cmd") or "ls"
    if req.get("dir"):
        raise Bad("现在每个用户只有一份用户级记忆，不再按工作目录分：去掉 --dir 再试（只跟某个项目有关的，照 Claude Code 原生的自动记忆写）")
    base = ROOT / user_key(who)
    d = base / USER_DIR
    tag = f"（{who} 的）" if who != user else ""
    if cmd == "ls":
        files = _files(d)
        out = [f"{tag}用户级记忆（不管在哪个工作目录，会话开头都读进 {CLAUDE} 全文和 {INDEX} 索引）"
               + ("：还没有文件" if not files else f"：{len(files)} 个文件")]
        for name, size, mt in files:
            desc = "" if name in (INDEX, CLAUDE) else _desc(d / name)
            out.append(f"  {name}  {_size(size)}  {_when(mt)}" + (f"  — {desc}" if desc else ""))
        return "\n".join(out) + "\n"
    if cmd == "cat":
        names = [_check_name(n) for n in req.get("names") or []]
        if not names:
            raise Bad("cat 要写文件名")
        missing = [n for n in names if not (d / n).is_file()]
        if missing:
            raise Bad(f"没有这些文件：{'、'.join(missing)}（ccmem ls 看有哪些）")
        out = []
        for n in names:
            t = (d / n).read_bytes().decode("utf-8", "replace")
            if req.get("number"):
                t = "".join(f"{i:>6}\t{ln}" for i, ln in enumerate(t.splitlines(keepends=True), 1))
            out.append((f"==> {n} <==\n" if len(names) > 1 else "") + t + ("" if t.endswith("\n") or not t else "\n"))
        return "\n".join(out)
    if cmd == "grep":
        word = req.get("word") or ""
        if not word:
            raise Bad("grep 要写找什么")
        out, low = [], word.lower()
        for name, _, _ in _files(d):
            t = (d / name).read_bytes().decode("utf-8", "replace")
            for i, ln in enumerate(t.splitlines(), 1):
                if low in ln.lower():
                    out.append(f"{name}:{i}: {ln}")
        if not out:
            return f"没找到「{word}」\n"
        more = len(out) - GREP_MAX
        return "\n".join(out[:GREP_MAX]) + (f"\n（还有 {more} 行没列，换个更具体的词）" if more > 0 else "") + "\n"
    if cmd not in ("write", "append", "edit", "rm", "mv"):
        raise Bad(f"不认识的命令 {cmd}")
    with _ulock(who):
        if cmd == "rm":
            names = [_check_name(n) for n in req.get("names") or []]
            if not names:
                raise Bad("rm 要写文件名")
            missing = [n for n in names if not (d / n).is_file()]
            if missing:
                raise Bad(f"没有这些文件：{'、'.join(missing)}，一个都没删")
            for n in names:
                (d / n).unlink()
            return f"删掉了 {'、'.join(names)}{tag}\n"
        if cmd == "mv":
            old, new = _check_name(req.get("old")), _check_name(req.get("new"))
            if not (d / old).is_file():
                raise Bad(f"没有 {old} 这个文件")
            if (d / new).exists():
                raise Bad(f"{new} 已经有了，不覆盖（要换掉就先 rm）")
            os.rename(d / old, d / new)
            return f"{old} 改名成 {new}{tag}\n"
        name = _check_name(req.get("name"))
        path = d / name
        if cmd == "write":
            text = req.get("text")
            if not isinstance(text, str):
                raise Bad("write 没收到内容")
        elif cmd == "append":
            add = req.get("text")
            if not isinstance(add, str) or not add:
                raise Bad("append 没收到要追加的文字")
            cur = _text(path, name) if path.exists() else ""
            text = cur + ("\n" if cur and not cur.endswith("\n") else "") + add + ("" if add.endswith("\n") else "\n")
        else:
            old, new = req.get("old"), req.get("new")
            if not isinstance(old, str) or not old or not isinstance(new, str):
                raise Bad("edit 要给原文和新文，原文不能是空的")
            if old == new:
                raise Bad("原文和新文一模一样，不用改")
            cur = _text(path, name)
            n = cur.count(old)
            if n == 0:
                raise Bad(f"{name} 里没找到原文（要一字不差，空格、换行都算）。原文开头：{old[:60]!r}")
            if n > 1 and not req.get("all"):
                raise Bad(f"原文在 {name} 里出现了 {n} 次，要恰好一次：多带几个字让它只出现一次，或者加 --all 全部换掉")
            text = cur.replace(old, new)
        data = text.encode()
        if len(data) > MAX_FILE:
            raise Bad(f"{name} 会有 {len(data)} 字节，超过单个文件的上限 {MAX_FILE} 字节：拆成几条")
        had = path.stat().st_size if path.exists() else 0
        if _usage(who) - had + len(data) > MAX_USER:
            raise Bad(f"这个账号的记忆合计会超过 {MAX_USER >> 20}MB 的上限：先删掉些用不着的")
        _put(path, data)
    done = {"write": "写好了", "append": "追加好了", "edit": f"改好了（换了 {n if cmd == 'edit' else 0} 处）"}[cmd]
    note = f"。{name} 的新内容从下一个新会话起读进开头，这个会话开头那份不跟着变" if name in (INDEX, CLAUDE) else ""
    return f"{done} {name}{tag}（现在 {len(data)} 字节）{note}\n"
