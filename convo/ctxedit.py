"""上下文管理：把思考、工具调用、工具结果从会话往后发的上下文里拿掉（上下文卡片里的「管理上下文」）。

CLI 续接会话时怎么从记录拼上下文（对 CLI 2.1.311 实测，并读过拼链那段代码）：
从最新一行顺着 parentUuid 往回走；链上有哪次回复的任意一行，就按回复编号（message.id）把这次回复的所有行都找回来，
挂在这些行底下的工具结果、按调用编号对得上的工具结果也一起找回来。所以只把某一行从链上摘掉是没用的（同一次回复的别的行会把它带回来），
得改行本身。三类各自的改法，都是就地改等长的字节（新值后面补空格，JSON 允许），文件大小、每行的偏移都不变，
按偏移增量读记录的地方（session、calls、spendmap、reserve.last_compact）不受影响：
- 工具结果：tool_result 的 content 换成一句「（……已隐藏）」，调用和结果的配对不动（API 要求每个调用后面紧跟它的结果）；
- 工具调用：tool_use 的 input 换成一个写明「用户事后隐藏了参数」的小对象，调用编号、工具名不动；
- 思考：思考块必须带原样的签名，签名清空 API 报 400，改坏了 CLI 会把整个会话的思考全丢掉重发，都不行。
  只能让 CLI 不读这一行：顶层的 "type":"assistant" 换成同样长的 "ctxhidden"（CLI、查看器都不认这个类型，跳过这一行），
  以它为父亲的行改接到它的父亲上（不改的话 CLI 找不到父亲会按时间猜一个）。同一次回复的别的行带着同样的用量，计账不受影响；
  所以只隐藏还有别的（说的话、工具调用）的那次回复里的思考。
改了中间的东西，服务器还会丢掉改动位置之后的思考（prefix_binding_mismatch），上下文实际比估的还少一些。
用户和 Claude 说的话（回忆搜得到的部分）不隐藏。改了哪几处（偏移、原值、新值）记进数据目录 ctx_hidden/<会话编号>.jsonl，
照它把原值写回就退回了（undo；解除先不做，界面上不给）。动手改之前还把整份记录压一份到 ctx_hidden/orig/（backup）：
会话记录的备份（archive_transcripts.py）是硬链接，和原文件是同一份数据，就地改的时候它跟着变，留不住改之前的样子。

什么时候生效：在界面上选好只是记下来（待生效，PENDING_FILE），实际发送之前都不动记录，界面上能「撤销这次编辑」。
下一次发话（server.hand_over 新的一轮）时：收掉连着的 CLI → 照记下的改记录 → 照常续接拉起新 CLI，它读进来的就是改过的。
改的是中间的东西，前缀变了，缓存接不上：从记下待生效起会话就算冷（edit_after，冷热、输入框提示、预测拦截都认），
直到改过以后的第一次调用进了记录。
"""
import copy
import gzip
import json
import os
import re
import shutil
import threading
import time

from convo import ctxmap
from core.hostfs import Path   # 会话记录在运行 Claude 的那个用户名下，经它读写（见 hostfs.py）
from core.instance import DATA

PENDING_FILE = DATA / "ctx_pending.json"   # 待生效：{会话编号: {keys 选中的各条, by 谁, t 何时记下, n 几条, save 约省多少 token, kinds 各类几条}}
DONE_DIR = DATA / "ctx_hidden"             # 生效过的：每个会话一份，改一次一行（含退回要用的偏移和原值）
CAT = {"思考": "think", "工具调用": "call", "工具结果": "result"}   # ctxmap 饼图第一圈的类 → 这里的类
HIDDEN_TYPE = "ctxhidden"                  # 和 "assistant" 一样长
# 占位要让模型看得出是事后隐藏的：只写「参数已隐藏」时，续接后的模型以为自己当时发错了参数（用 Haiku 实测过）。
# 原值短到连这句都放不下的不列出来，本来也省不了几个 token
RESULT_MARKS = ["（用户已把这次工具结果从上下文里隐藏）"]
CALL_MARKS = [{"说明": "用户事后把这次调用的参数从上下文里隐藏了，这不是当时发出的参数"}]
UUID_LEN = 36

_lock = threading.Lock()
_done_cache: dict = {}   # 会话编号 → (记录文件的 mtime, 最后一次生效的摘要)


class Refused(Exception):
    """做不了（说明是写给用户看的中文）。"""


def ser(v) -> bytes:
    """和 CLI 写记录时一样的紧凑 JSON（JSON.stringify：不转义中文，没有空格）。"""
    return json.dumps(v, ensure_ascii=False, separators=(",", ":")).encode()


def mark_for(kind: str, old: bytes):
    """这一块换成哪个占位：放得下（比原值短）的那个；放不下（原值本来就很短）是 None，不值得隐藏。"""
    for m in RESULT_MARKS if kind == "result" else CALL_MARKS:
        if len(ser(m)) < len(old):
            return m
    return None


def kind_of(d: dict, i: int, others: bool) -> str | None:
    """记录行 d 的第 i 个内容块能不能隐藏：think / call / result，不能是 None。
    others：同一次回复里还有不是思考的行（说的话、工具调用）留着，思考行才能整行藏起来（计账靠它们带着用量）。"""
    blocks = ctxmap.blocks_of(d)
    if not 0 <= i < len(blocks) or d.get("isSidechain"):
        return None
    b, t = blocks[i], d.get("type")
    if t == "assistant" and (d.get("message") or {}).get("model") != "<synthetic>":
        if b.get("type") == "thinking":
            # 带字的思考块是说给用户听的过渡话（ctxmap 算作回复），不算思考；一行里混着别的块的不整行藏
            ok = all(x.get("type") in ("thinking", "redacted_thinking") and not (x.get("thinking") or "").strip() for x in blocks)
            return "think" if ok and others and not d.get("kept") and len(d.get("parentUuid") or "") == UUID_LEN else None
        if b.get("type") == "tool_use" and isinstance(b.get("input"), dict):
            return "call" if mark_for("call", ser(b["input"])) is not None and b["input"] not in CALL_MARKS else None
    if t == "user" and b.get("type") == "tool_result":
        c = b.get("content")
        return "result" if c not in RESULT_MARKS and mark_for("result", ser(c)) is not None else None
    return None


# ---------- 列出能隐藏的 ----------

def items(path, usage: dict | None, cwd: str) -> dict:
    """当前上下文里能隐藏的各条（饼图里思考、工具调用、工具结果那三类的叶子）：
    {items: [{k 编号, kind, t 约多少 token, e 是不是估的, at 时刻, tool 工具名, what 文件或命令, label}], total 上下文总量, base 系统部分}。"""
    units, base, chain = ctxmap.measure(Path(path), usage, cwd)
    by = {}
    for d in chain:
        by.setdefault(d.get("uuid"), d)
    others = set()   # 还有不是思考的行留在链上的回复编号
    for d in chain:
        if d.get("type") == "assistant" and any(b.get("type") != "thinking" for b in ctxmap.blocks_of(d)):
            others.add((d.get("message") or {}).get("id"))
    out = []
    for u in units:
        kind = CAT.get(u["p"][0])
        d = by.get(u.get("u"))
        if not kind or d is None or "i" not in u:
            continue
        if kind_of(d, u["i"], (d.get("message") or {}).get("id") in others) != kind:
            continue
        p = u["p"]
        out.append({"k": f"{u['u']}#{u['i']}", "kind": kind, "t": round(u.get("t") or 0), "e": int(bool(u.get("e"))),
                    "at": u.get("at"), "tool": p[1] if kind != "think" else "", "what": p[2] if kind != "think" else "",
                    "label": p[-1]})
    total = round(sum(u.get("t") or 0 for u in units) + (base or 0))
    return {"items": out, "total": total, "base": base}


# ---------- 待生效 ----------

def _load() -> dict:
    try:
        return json.loads(PENDING_FILE.read_text())
    except (OSError, ValueError):
        return {}


_pending: dict = _load()


def _save():
    tmp = PENDING_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(_pending, ensure_ascii=False))
    os.replace(tmp, PENDING_FILE)


def pending(sid: str) -> dict | None:
    with _lock:
        p = _pending.get(sid)
        return dict(p) if p else None


def stage(sid: str, path, keys: list[str], by: str, usage: dict | None, cwd: str) -> dict:
    """把选中的这些记成待生效（和已经记着的并在一起），返回待生效的摘要。一条都不在能隐藏的里面就抛 Refused。"""
    got = {x["k"]: x for x in items(path, usage, cwd)["items"]}
    with _lock:
        old = _pending.get(sid) or {}
        keys = [k for k in dict.fromkeys(list(old.get("keys") or []) + list(keys)) if k in got]
        if not keys:
            raise Refused("选中的这些已经不在上下文里，或者已经隐藏过了")
        kinds = {}
        for k in keys:
            kinds[got[k]["kind"]] = kinds.get(got[k]["kind"], 0) + 1
        _pending[sid] = {"keys": keys, "by": by, "t": old.get("t") or time.time(), "n": len(keys),
                         "save": sum(got[k]["t"] for k in keys), "kinds": kinds}
        _save()
        return dict(_pending[sid])


def cancel(sid: str) -> bool:
    """撤销这次编辑（还没生效的那些）。原来就没有返回 False。"""
    with _lock:
        if sid not in _pending:
            return False
        del _pending[sid]
        _save()
        return True


# ---------- 生效：改记录 ----------

def span(raw: bytes, d: dict, path: tuple, new) -> tuple[int, bytes, bytes] | None:
    """一行记录 raw（解析出来是 d）里 path 指着的那个值换成 new：返回 (在行里的偏移, 原来那段, 换成的那段（补空格到一样长）)。
    按「键:原值」找，换完整行重新解析必须和只改了这一处的 d 一模一样才算找对；找不到、新值比原值长都是 None。"""
    v = d
    for k in path:
        v = v[k]
    old, rep = ser(v), ser(new)
    if len(rep) > len(old):
        return None
    rep += b" " * (len(old) - len(rep))
    want = copy.deepcopy(d)
    w = want
    for k in path[:-1]:
        w = w[k]
    w[path[-1]] = new
    pat, start = ser(path[-1]) + b":" + old, 0
    while (j := raw.find(pat, start)) >= 0:
        s = j + len(pat) - len(old)
        try:
            if json.loads(raw[:s] + rep + raw[s + len(old):]) == want:
                return s, old, rep
        except ValueError:
            pass
        start = j + 1
    return None


def plan(chain: list[dict], keys: list[str]) -> tuple[dict, dict, dict]:
    """照选中的各条定要改什么：(值 {行编号: [(内容块序号, 键, 新值)]}, 藏起来的思考行 {行编号: 新父亲}, 实际隐藏的 {编号: 类})。
    生效时重新判断一遍：已经不在上下文里的、已经隐藏过的跳过。"""
    by = {}
    for d in chain:
        by.setdefault(d.get("uuid"), d)
    others = {(d.get("message") or {}).get("id") for d in chain
              if d.get("type") == "assistant" and any(b.get("type") != "thinking" for b in ctxmap.blocks_of(d))}
    values, thinks, done = {}, {}, {}
    for k in keys:
        u, _, i = k.rpartition("#")
        d = by.get(u)
        if d is None or not i.isdigit():
            continue
        kind = kind_of(d, int(i), (d.get("message") or {}).get("id") in others)
        if kind == "think":
            thinks[u] = d["parentUuid"]
        elif kind == "call":
            values.setdefault(u, []).append((int(i), "input", mark_for("call", ser(ctxmap.blocks_of(d)[int(i)]["input"]))))
        elif kind == "result":
            values.setdefault(u, []).append((int(i), "content", mark_for("result", ser(ctxmap.blocks_of(d)[int(i)].get("content")))))
        else:
            continue
        done[k] = kind
    for u in list(thinks):   # 父亲也是要藏的思考行：再往上找
        p, seen = thinks[u], {u}
        while p in thinks and p not in seen:
            seen.add(p)
            p = thinks[p]
        if p in thinks or len(p or "") != UUID_LEN:
            del thinks[u]
            done = {k: v for k, v in done.items() if not k.startswith(u + "#")}
        else:
            thinks[u] = p
    return values, thinks, done


def line_edits(raw: bytes, values: dict, thinks: dict) -> list[tuple[int, bytes, bytes]]:
    """一行要改的几处：[(在行里的偏移, 原来那段, 新的那段)]。几处依次在改过的那份上找，最后整行必须仍是合法 JSON、只改了这几处。
    对不上的抛 Refused（不改一半）。"""
    d = json.loads(raw)
    u, out = d.get("uuid"), []
    todo = []
    if u in thinks and d.get("type") == "assistant":
        todo.append((("type",), HIDDEN_TYPE))
    if d.get("parentUuid") in thinks:
        todo.append((("parentUuid",), thinks[d["parentUuid"]]))
    for i, key, new in values.get(u, []):
        blocks = ctxmap.blocks_of(d)
        if i < len(blocks) and key in blocks[i] and new is not None:
            todo.append((("message", "content", i, key), new))
    for path, new in todo:
        got = span(raw, d, path, new)
        if got is None:
            raise Refused(f"会话记录里有一行的格式认不出（{u}），没有改")
        s, old, rep = got
        out.append((s, old, rep))
        raw = raw[:s] + rep + raw[s + len(old):]
        d = json.loads(raw)
    return out


def backup(sid: str, path, log_dir=None) -> str:
    """改之前把整份会话记录原样压一份进数据目录的 ctx_hidden/orig/，返回存到哪。会话记录的备份是硬链接（archive_transcripts.py），
    就地改会把它一起改掉；ctx_hidden 里记的原值能逐处写回，这份是兜底的整份原样（用户点了隐藏才有，不常有，压缩取最快的一档）。
    先写临时文件再改名，存一半失败不留半份。"""
    d = (DONE_DIR if log_dir is None else log_dir) / "orig"
    d.mkdir(parents=True, exist_ok=True)
    dst = d / f"{sid}-{time.strftime('%Y%m%d-%H%M%S')}.jsonl.gz"
    tmp = dst.with_name(dst.name + ".tmp")
    try:
        with Path(path).open("rb") as src, gzip.open(tmp, "wb", compresslevel=1) as out:
            shutil.copyfileobj(src, out, 1 << 20)
        os.replace(tmp, dst)
    finally:
        if tmp.exists():
            tmp.unlink()
    return str(dst)


def apply(sid: str, path, log_dir=None) -> dict | None:
    """把待生效的改进记录（CLI 必须已经收掉）：返回 {n 隐藏了几条, save 约省多少 token, t 何时}；没有待生效的是 None。
    先把整份记录里要改的行都找出来、算好每一处（同一行被 CLI 重复追加过的每一份都改），动手前整份备份一次（backup，存不下就不改），
    写之前核对原值，写完逐行重新解析，有一行坏了就把这次的全部写回原样再报错。改了哪几处、备份存在哪记进 log_dir/<会话编号>.jsonl。"""
    rec = pending(sid)
    if not rec:
        return None
    path = Path(path)
    values, thinks, done = plan(ctxmap.active_lines(path), rec["keys"])
    want = set(values) | set(thinks)
    edits = []   # [文件里的偏移, 原来那段, 新的那段]
    touched = {}   # 改到的行：行首偏移 → 行长（不含换行），写完逐行重新解析
    orig = ""      # 改之前整份记录的备份存在哪（backup）
    if want:
        pat = re.compile(rb'"(?:uuid|parentUuid)":"(' + b"|".join(re.escape(x.encode()) for x in want) + rb')"')
        seen = set()
        with path.open("rb") as f:
            end = ctxmap.last_newline(f, f.seek(0, 2))
            for pos, block in ctxmap.blocks_fwd(f, 0, end):
                for m in pat.finditer(block):
                    s, raw = ctxmap.line_at(block, m.start())
                    if pos + s in seen:
                        continue
                    seen.add(pos + s)
                    try:
                        d = json.loads(raw)
                    except ValueError:
                        continue
                    if d.get("uuid") in want or d.get("parentUuid") in thinks:
                        got = line_edits(raw, values, thinks)
                        edits += [[pos + s + a, old, new] for a, old, new in got]
                        if got:
                            touched[pos + s] = len(raw)
        if edits:
            try:
                orig = backup(sid, path, log_dir)
            except OSError as e:
                raise Refused(f"改之前备份会话记录没有成功（{e}），这次没有隐藏") from e
        with path.open("r+b") as f:
            for off, old, _ in edits:
                f.seek(off)
                if f.read(len(old)) != old:
                    raise Refused("会话记录在改之前变了，这次没有改，请再发一次")
            try:
                for off, _, new in edits:
                    f.seek(off)
                    f.write(new)
                f.flush()
                for start, n in touched.items():   # 改过的行逐行重新解析一遍
                    f.seek(start)
                    json.loads(f.read(n))
            except Exception:
                for off, old, _ in edits:
                    f.seek(off)
                    f.write(old)
                f.flush()
                raise Refused("会话记录改完核对不通过，已经原样写回，这次没有隐藏")
            os.fsync(f.fileno())
    save = 0
    with _lock:
        cur = _pending.get(sid) or {}
        save = cur.get("save") or 0
        _pending.pop(sid, None)
        _save()
    out = {"t": time.time(), "by": rec.get("by", ""), "path": str(path), "n": len(done), "save": save,
           "kinds": {k: list(done.values()).count(k) for k in set(done.values())}, "keys": list(done), "orig": orig,
           "edits": [[off, old.decode(), new.decode()] for off, old, new in edits]}
    d = DONE_DIR if log_dir is None else log_dir
    d.mkdir(parents=True, exist_ok=True)
    with open(d / f"{sid}.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps(out, ensure_ascii=False) + "\n")
    _done_cache.pop(sid, None)
    return {"n": out["n"], "save": save, "t": out["t"]}


def undo(path, rec: dict) -> int:
    """把某一次生效（ctx_hidden 里的一行）改过的几处写回原值，只写回现在仍是新值的那几处，返回写回了几处。"""
    n = 0
    with Path(path).open("r+b") as f:
        for off, old, new in rec["edits"]:
            old, new = old.encode(), new.encode()
            f.seek(off)
            if f.read(len(new)) == new:
                f.seek(off)
                f.write(old)
                n += 1
        f.flush()
        os.fsync(f.fileno())
    return n


# ---------- 冷热：改过上下文就接不上缓存 ----------

def last_done(sid: str) -> dict | None:
    """这个会话最近一次生效的摘要 {t, n, save}；没有是 None。按记录文件的 mtime 记着，不每次都读。"""
    f = DONE_DIR / f"{sid}.jsonl"
    try:
        mt = f.stat().st_mtime
    except OSError:
        return None
    hit = _done_cache.get(sid)
    if hit and hit[0] == mt:
        return hit[1]
    last = None
    try:
        with open(f, "rb") as fh:
            fh.seek(max(0, fh.seek(0, 2) - (1 << 20)))
            lines = fh.read().splitlines()
        last = json.loads(lines[-1]) if lines else None
    except (OSError, ValueError):
        last = None
    got = {"t": last["t"], "n": last.get("n", 0), "save": last.get("save", 0)} if last else None
    _done_cache[sid] = (mt, got)
    return got


def edit_after(sid: str, at: float | None) -> dict | None:
    """会话最后一次调用（at 是它的时刻，None 是驱动刚记下、还没进记录的）以后改没改过上下文：
    有待生效的，或者最后一次调用以前就生效了、生效以后还没调用过，返回 {t, n, save 约省多少 token, pending}；没有是 None。"""
    p = pending(sid)
    if p:
        return {"t": p["t"], "n": p["n"], "save": p["save"], "pending": True}
    d = last_done(sid)
    if d and at is not None and d["t"] > at:
        return {**d, "pending": False}
    return None


if __name__ == "__main__":   # 测试、退回用：python3 ctxedit.py items|hide|undo <记录.jsonl> [编号…]（hide 直接生效，记录写到 CTX_EDIT_LOG 或数据目录）
    import pathlib
    import sys
    cmd, p = sys.argv[1], Path(sys.argv[2])
    log = pathlib.Path(os.environ["CTX_EDIT_LOG"]) if os.environ.get("CTX_EDIT_LOG") else None
    if cmd == "items":
        got = items(p, None, "")
        for x in got["items"]:
            print(x["k"], x["kind"], x["t"], x["at"], x["tool"], x["label"])
        print("上下文约", got["total"], "其中系统部分", got["base"])
    elif cmd == "hide":
        _pending[p.stem] = {"keys": sys.argv[3:], "by": "命令行", "t": time.time(), "n": len(sys.argv[3:]), "save": 0, "kinds": {}}
        print(apply(p.stem, p, log))
    elif cmd == "undo":
        rec = json.loads((log or DONE_DIR).joinpath(f"{p.stem}.jsonl").read_text().splitlines()[-1])
        print("写回", undo(p, rec), "处")
