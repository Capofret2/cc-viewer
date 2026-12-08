"""群聊会话：一个会话组（顶层会话加上它下面的分身、子会话）当成一个群聊。

- 群聊是一份实体记录，成员之间是公共知识：用户说的话，加上每个成员每轮最后那句（汇报），不含过程的话和工具调用；
  传话、任务说明、查看器转来的汇报不进。只有一份，所有成员看到的一样：用户的话每条留头尾共 USER_CLIP 字，AI 的话每条留头尾共 AI_CLIP 字，
  要全文就读原话（回忆、ccsub read），网页上点开气泡看全文（记录里存的是全文，截短只在拼给 AI 看、折叠显示时做）。
- 开关「群聊会话」按会话组记、默认关，只给 instance.GROUP_USERS 开放的账号用（两个实例都写了 true，所有人）；关着的会话走老路，一处不变（提示词也不变）。
  随时能打开：打开时从各成员的会话记录补出前文（backfill），已有的嵌套会话一起进群。
- 成员：1 号是顶层会话，嵌套会话按开的先后 2、3、4…，号码固定、不重复用；群聊会话开出的分身、子会话一律进群（join）。
- 附加：成员每次请求（提交消息、主对话的工具执行后）把没看过的气泡附进去，不叫醒（chat.Driver 的群聊钩子，走频道那条路）。
  钩子附的文字一个超过 1 万字就存成文件、只给开头，几个钩子各算各的（实测），所以切成 SEGS 段、每段最多 SEG_MAX 字。
- 压缩后自动带回：拉起 CLI 时给开放名单上的账号挂 SEGS 个压缩后的钩子（SessionStart，matcher compact，客户端 ccqun），
  开关没开时什么都不打印，中途打开不用重开 CLI。记录超过 WINDOW 时只带最近的，开头写明前面还有多少、要看就回忆。
- 汇报：成员一轮结束直接进记录（turn_ended），不再转一层【子会话汇报】；进群后 WAKE_AFTER 秒内用户没说话，就叫醒它的父会话一次
  （server.sub_tick 发一句包在 WAKE_TAG 里的话，页面上一行小字），带了 --now、--wait 的不等。
- 预期读者：一句话除了给全群看，还有它本来是说给谁的。成员这一轮是开它的会话引起的（开出来的第一轮、父会话传话追问），
  最后那句的预期读者是父会话；是回别的会话的传话（ccsub say）的，预期读者是传话的那个。附给预期读者的是全文（最多 FULL_MAX 字，同老汇报），
  别人照旧截短。用户的话直接交给谁（@ 了谁、在谁的页面上说的），谁的上下文里本来就是全文，同理。传话的回话也进群，不再另转【传话回复】。
- @：用户的话里行首或空格后面的 @号码（AT），有 @ 就只叫醒被 @ 的（正在干活算插话），不叫醒当前页面的会话；没有就是对当前页面的会话说。
数据在数据目录的 groupchat/<顶层会话编号>.json，一个群聊一份：
{root, on, ts 打开的时刻, by, v 版本号, members: [{sid, ts, seen 附到第几条, inh?: [父会话, 分叉时一共几条], owe?: [seen 以前、还欠着要附的几条]}],
 posts: [{ts, kind: user|ai, n 说话的成员号（用户是 0）, sid 说话的会话（用户的话是在哪个会话的页面上说的）, at: [@ 的号码], to: [直接交到上下文里的会话],
          for?: [预期读者，附给它们全文], text 全文, quiet? 回答用户的}],
 wake: {父会话: {due 什么时候叫醒, since 最早那条汇报进群的时刻, kids: [汇报了的成员], now? 有要求停下就叫醒的（--now、传话的回话）}}}
读不出来就停用、说清楚，不当成空的。
"""
import json
import re
import threading
import time
from datetime import datetime, timedelta, timezone

from core import diskq
from core.instance import DATA, GROUP_USERS

DIR = DATA / "groupchat"
USER_CLIP = 1000      # 用户的话每条留头尾共多少字
AI_CLIP = 150         # AI 的话每条留头尾共多少字（各 75）
FULL_MAX = 3000       # 附给预期读者的全文最多多少字，其余的用 ccsub read 看（同 subsessions.REPORT_MAX，老汇报就是这么多）
TEXT_KEEP = 20000     # 记录里每条最多存多少字（网页上点开看全文用）
WINDOW = 50000        # 兜底的滑动窗口（token，按 ctxmap.est 估）：超过只带最近的（尽量别让它生效）
SEGS = 6              # 一次最多附几段（几个钩子）
SEG_MAX = 9000        # 每段最多多少字：钩子附的文字超过 1 万字就存成文件、只给开头（实测）
WAKE_AFTER = 240      # 汇报进群后用户多久没说话就叫醒父会话（4 分钟）
TAG = "viewer-qun"    # 子会话第一句话里带的群聊记录包在这个标签里（session.py 显示时换成一句、ctxmap 归到「群聊」）
WAKE_TAG = "viewer-qun-wake"   # 叫醒父会话的那句话（session.py 认成一行小字）
HEAD = "【群聊】"      # 附进请求、压缩后带回的那段开头（ctxmap 认它归到「群聊」）
AT = re.compile(r"(?:^|(?<=\s))@(\d{1,3})(?![\d])")
BJ = timezone(timedelta(hours=8))
CLIENT = "ccqun"      # 压缩后钩子的客户端，server 设成代码目录里的完整路径

# 由 server 设：title_of(会话编号) → 名字；find(会话编号) → 会话记录的路径（calls.find，hostfs）；
# kids() → {子会话: 父会话}（subsessions.kids_map）；parent_of(会话编号) → 父会话
title_of = None
find = None
kids = None
parent_of = None

_lock = threading.RLock()
_groups: dict[str, dict] = {}     # 顶层会话 → 群聊记录
_root: dict[str, str] = {}        # 成员 → 顶层会话
broken = ""
# 推送只读这份简短快照，写方在原群聊锁内一次替换每个成员的不可变元组。
# 取名字、拼群消息即使很慢，也不应让事件循环等整把群聊锁。
_read_views: dict[str, tuple] = {}
_compact_guards: dict[str, threading.Lock] = {}


def _publish_read(g: dict):
    root, version, on = g["root"], g.get("v", 0), bool(g.get("on"))
    for i, m in enumerate(g["members"], 1):
        if _root.get(m["sid"]) == root:
            _read_views[m["sid"]] = (version, on, i)


def _copy_post(p: dict) -> dict:
    # 正文字符串不可变，共用即可；to/at/for 会原地追加，须复制这一层。
    return {**p, **{k: list(p[k]) for k in ("to", "at", "for") if isinstance(p.get(k), list)}}


def _render_snapshot(g: dict, posts=None) -> dict:
    """拿着群聊锁取得同一时刻的只读输入；文件读取和格式化在放锁后做。"""
    return {"root": g["root"], "on": bool(g.get("on")), "v": g.get("v", 0),
            "members": [{"sid": m["sid"]} for m in g["members"]],
            "posts": [_copy_post(p) for p in (g["posts"] if posts is None else posts)]}


class Bad(Exception):
    pass


def _load():
    global broken
    try:
        DIR.mkdir(exist_ok=True)
        for p in DIR.glob("*.json"):
            g = json.loads(p.read_text(encoding="utf-8"))
            _groups[g["root"]] = g
            for m in g["members"]:
                _root[m["sid"]] = g["root"]
            _publish_read(g)
    except (OSError, ValueError, KeyError) as e:
        broken = f"群聊记录读不出来（{type(e).__name__}: {e}），群聊会话先停用"
        print(broken, flush=True)


_load()


def _save(g: dict):
    """拿着 _lock 调。版本号跟着加，前端靠它（server.Tab.state）知道要重新取。"""
    if broken:
        return
    g["v"] = g.get("v", 0) + 1
    _publish_read(g)
    diskq.rewrite(DIR / f"{g['root']}.json", json.dumps(g, ensure_ascii=False))


def allowed(sid: str) -> bool:
    """这个会话归属的用户能不能用群聊会话（开放名单，True 是所有人）。"""
    if broken or not GROUP_USERS:
        return False
    if GROUP_USERS is True:
        return True
    from ledger import users
    return users.owner_of(sid) in GROUP_USERS


def _group(sid: str) -> dict | None:
    """sid 所在、开着的群聊（拿着 _lock 调）。"""
    g = _groups.get(_root.get(sid, ""))
    return g if g and g.get("on") else None


def root_of(sid: str) -> str | None:
    with _lock:
        g = _group(sid)
        return g["root"] if g else None


def num_of(sid: str) -> int:
    with _lock:
        g = _group(sid)
        return next((i for i, m in enumerate(g["members"], 1) if m["sid"] == sid), 0) if g else 0


def version(sid: str) -> int | None:
    """推送只读已发布元组，不等待群聊渲染或持锁写盘。"""
    hit = _read_views.get(sid)
    return hit[:2] if hit is not None else None


def _top(sid: str) -> str:
    seen = {sid}
    while (p := parent_of(sid) if parent_of else None) and p not in seen:
        sid = p
        seen.add(p)
    return sid


def brief(sid: str) -> dict | None:
    """群聊开关快照；权限仍现查，成员号和版本来自同一次发布。"""
    if not allowed(sid):
        return None
    v, on, me = _read_views.get(sid, (0, False, 0))
    return {"on": on, "me": me if on else 0, "v": v,
            "top": not (parent_of and parent_of(sid))}


def _sync(g: dict) -> bool:
    """会话组里有还没进群的嵌套会话（开开关之前开的、拉进来的、旧代码开的），按开的先后补进来。拿着 _lock 调，返回有没有变。"""
    if not kids:
        return False
    table = kids()
    by_parent = {}
    for child, parent in table.items():
        by_parent.setdefault(parent, []).append(child)
    have = {m["sid"] for m in g["members"]}
    out, todo = [], [g["root"]]
    while todo:
        p = todo.pop()
        for k in by_parent.get(p, ()):
            out.append(k)
            todo.append(k)
    new = [k for k in out if k not in have and _root.get(k, g["root"]) == g["root"]]
    if not new:
        return False
    from family import subsessions
    born = {k: r.get("ts", 0) for k, r in subsessions.records(new)}
    for k in sorted(new, key=lambda k: born.get(k, 0)):
        g["members"].append({"sid": k, "ts": born.get(k, time.time()), "seen": 0})
        _root[k] = g["root"]
    _publish_read(g)
    return True


# ---------- 开关和补前文 ----------

def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _when(ts: str | float) -> float:
    if isinstance(ts, (int, float)):
        return float(ts)
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return 0.0


# 用户消息里不算用户说的话：查看器、CLI 塞进来的（包在标签里的汇报、传话、通知、命令），子会话第一句的任务说明，打断
NOT_USER = re.compile(r"^\s*(<|\[Request interrupted|【分身】|【子会话】|Caveat:)")


def _texts(content) -> list[str]:
    if isinstance(content, str):
        return [content]
    return [b.get("text") or "" for b in content or [] if isinstance(b, dict) and b.get("type") == "text"]


def _scan(sid: str, fork: bool) -> list[dict]:
    """从一个成员的会话记录里补出群聊的气泡：用户说的话（排队插进来的也算），每一轮最后那句（同一个回复编号只有文字、没调工具，
    不是 CLI 补的，不是 No response requested；被打断、还在调工具的那一轮没有）。分身从任务说明那句起算，前面是复制来的父会话的前文。"""
    path = find(sid) if find else None
    if not path:
        return []
    out, turn, started = [], [], not fork
    opener_user = False

    def close():
        nonlocal turn
        if turn:
            blocks = turn[-1]["blocks"]
            text = "\n\n".join(b.get("text") or "" for b in blocks if b.get("type") == "text").strip()
            if text and not any(b.get("type") in ("tool_use", "server_tool_use") for b in blocks) \
                    and text != "No response requested.":
                out.append({"ts": turn[-1]["ts"], "kind": "ai", "sid": sid, "text": text[:TEXT_KEEP], "quiet": opener_user})
        turn = []
    with path.open("rb") as f:
        for raw in f:
            try:
                d = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(d, dict) or d.get("isSidechain"):
                continue
            t = d.get("type")
            if t == "user":
                msg = d.get("message") or {}
                content = msg.get("content")
                if isinstance(content, list) and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
                    continue
                texts = _texts(content)
                if not started:
                    if any(x.lstrip().startswith("【分身】") for x in texts):
                        started = True
                    continue
                close()
                said = [x.strip() for x in texts if x.strip() and not NOT_USER.match(x)]
                opener_user = bool(said)
                if d.get("isMeta") or d.get("isCompactSummary") or d.get("origin"):
                    continue
                for x in said:
                    out.append({"ts": d.get("timestamp"), "kind": "user", "sid": sid, "text": x[:TEXT_KEEP]})
            elif t == "attachment" and started:
                a = d.get("attachment") or {}
                if a.get("type") == "queued_command" and isinstance(a.get("prompt"), str):
                    x = a["prompt"].strip()
                    if x and not NOT_USER.match(x):
                        out.append({"ts": d.get("timestamp"), "kind": "user", "sid": sid, "text": x[:TEXT_KEEP]})
            elif t == "assistant" and started:
                msg = d.get("message") or {}
                if msg.get("model") == "<synthetic>":
                    continue
                mid = msg.get("id") or d.get("uuid")
                blocks = [b for b in msg.get("content") or [] if isinstance(b, dict)]
                if turn and turn[-1]["mid"] == mid:
                    turn[-1]["blocks"] += blocks
                    turn[-1]["ts"] = d.get("timestamp")
                else:
                    turn.append({"mid": mid, "blocks": blocks, "ts": d.get("timestamp")})
        close()
    return out


def backfill(members: list[str], forks: set[str]) -> list[dict]:
    """几个成员的会话记录补出来的气泡，按时间排好。同一句话 @ 了几个人会在几份记录里各出现一次：一分钟以内一字不差的并成一条。"""
    posts = []
    for n, sid in enumerate(members, 1):
        for p in _scan(sid, sid in forks):
            p["n"] = n if p["kind"] == "ai" else 0
            if p["kind"] == "ai" and n == 1:
                p.pop("quiet", None)
            posts.append(p)
    posts.sort(key=lambda p: _when(p["ts"]))
    out: list[dict] = []
    for p in posts:
        p["ts"] = _when(p["ts"])
        if p["kind"] == "user":
            twin = next((q for q in reversed(out[-8:]) if q["kind"] == "user" and q["text"] == p["text"] and p["ts"] - q["ts"] < 60), None)
            if twin:
                twin["to"].append(p["sid"])
                continue
            p["to"] = [p["sid"]]
            p["at"] = [int(x) for x in AT.findall(p["text"])]
        if not p.get("quiet"):
            p.pop("quiet", None)
        out.append(p)
    return out


def enable(sid: str, by: str, on: bool) -> dict:
    """打开、关上群聊会话（网页上的开关，server 在线程里调）。只在顶层会话上开关；打开时从会话记录补出前文，已有的嵌套会话一起进群。
    关上只是不再生效，记录留着；再打开时重新补（关着的那段时间也补进来）。"""
    if broken:
        raise Bad(broken)
    if not allowed(sid):
        raise Bad("这个账号还不能用群聊会话")
    if parent_of and parent_of(sid):
        raise Bad("群聊会话的开关在最上面那个会话上：回到父会话里打开")
    with _lock:
        g = _groups.get(sid)
        if not on:
            if g and g.get("on"):
                g["on"] = False
                g["wake"] = {}
                _save(g)
            return brief(sid)
        if g and g.get("on"):
            return brief(sid)
        g = g or {"root": sid, "members": [{"sid": sid, "ts": time.time(), "seen": 0}]}
        g.update(on=True, ts=time.time(), by=by, wake={})
        _root[sid] = sid
        _sync(g)
        members = [m["sid"] for m in g["members"]]
    from family import subsessions
    forks = {k for k in members if subsessions.is_fork(k)}
    posts = backfill(members, forks)
    with _lock:
        g["posts"] = posts
        for m in g["members"]:
            # 顶层会话自己的上下文里本来就有这些（用户的话、它的回复、收到过的汇报）；嵌套会话进群拿前文，下一次请求时附上（窗口兜底）
            m["seen"] = len(posts) if m["sid"] == sid else 0
            m.pop("inh", None)
            m["note"] = True   # 下一次请求先附一句这个会话进了群聊、怎么看（系统提示词是拉起时定的，中途打开改不了）
        _groups[sid] = g
        _save(g)
    print(f"群聊会话打开了：{sid}，{len(members)} 个成员，补出 {len(posts)} 条", flush=True)
    return brief(sid)


def noprompt(sid: str) -> bool:
    with _lock:
        g = _group(sid)
        return bool(g and next((m.get("noprompt") for m in g["members"] if m["sid"] == sid), False))


def launched(sid: str, prompted: bool):
    """拉起了这个成员的 CLI（chat.Driver），系统提示词里有没有群聊那段：分身开出来时照父会话最近一次拉起的来（join）。"""
    with _lock:
        g = _group(sid)
        m = next((m for m in g["members"] if m["sid"] == sid), None) if g else None
        if m and m.get("prompted") != prompted:
            m["prompted"] = prompted
            _save(g)


def join(child: str, parent: str, fork: bool, upto: int | None = None):
    """群聊会话里开出的分身、子会话进群（server.spawn_child 在登记子会话以后调）。分身带着父会话到此为止的上下文，从父会话附到的地方接着附，
    分叉那一刻以前父会话自己说的、直接交给父会话的不再附（inh）；子会话的第一句话里带了记录（intro），从 upto 接着附。
    分身的系统提示词要和父会话最近一次拉起时（launched 记的 prompted）一字不差，缓存才命中：父会话那时还没开群聊（提示词里没有群聊那段），
    分身也不写（noprompt），下一次请求附一次说明（note）。"""
    with _lock:
        g = _group(parent)
        if not g or child in _root:
            return
        pm = next(m for m in g["members"] if m["sid"] == parent)
        m = {"sid": child, "ts": time.time()}
        if fork:
            m.update(seen=pm["seen"], inh=[parent, len(g["posts"])])
            if not pm.get("prompted"):
                m.update(noprompt=True, note=True)
        else:
            m["seen"] = len(g["posts"]) if upto is None else upto
        g["members"].append(m)
        _root[child] = g["root"]
        _save(g)


# ---------- 记录 ----------

def parse_at(sid: str, text: str) -> list[str]:
    """用户的话里 @ 了谁（行首或空格后面的 @号码），返回那几个成员的会话编号；没有 @ 是空的。群里没有那个号就抛 Bad。"""
    nums = sorted({int(x) for x in AT.findall(text or "")})
    if not nums:
        return []
    with _lock:
        g = _group(sid)
        if not g:
            return []
        _sync(g)
        bad = [n for n in nums if not 1 <= n <= len(g["members"])]
        if bad:
            raise Bad("群里没有 " + "、".join(f"{n} 号" for n in bad) + f"（现在 1～{len(g['members'])} 号）")
        return [g["members"][n - 1]["sid"] for n in nums]


def post_user(page: str, text: str, to: list[str], images: int = 0) -> int | None:
    """用户在 page 的页面上说了一句（server.say_in），to 是这句话直接交过去的会话。用户说话了，等着叫醒的父会话都不用叫了。"""
    with _lock:
        g = _group(page)
        if not g:
            return None
        _sync(g)
        body = (text or "").strip()[:TEXT_KEEP] + (f"\n（附了 {images} 张图）" if images else "")
        g["posts"].append({"ts": time.time(), "kind": "user", "n": 0, "sid": page, "to": list(to),
                           "at": sorted({int(x) for x in AT.findall(text or "")})})
        g["posts"][-1]["text"] = body
        g["wake"] = {}
        _save(g)
        return len(g["posts"]) - 1


def members(sid: str) -> set[str]:
    """sid 所在、开着的群聊的全部成员（subsessions 拿着自己的锁之前先问好，两边的锁不嵌套）；不在群聊里是空的。"""
    with _lock:
        g = _group(sid)
        return {m["sid"] for m in g["members"]} if g else set()


def turn_ended(sid: str, text: str, quiet: bool, readers: list[str] | tuple = ()) -> int | None:
    """成员一轮结束（subsessions.turn_ended）：最后那句进记录。quiet：这一轮是用户自己在它页面上说话引起的（回答用户）。没说话就不记。
    readers：这句话的预期读者（开它的会话、给它传过话的会话），附给它们的是全文（最多 FULL_MAX 字），别的成员照旧截短。"""
    text = (text or "").strip()
    with _lock:
        g = _group(sid)
        if not g or not text:
            return None
        n = next(i for i, m in enumerate(g["members"], 1) if m["sid"] == sid)
        p = {"ts": time.time(), "kind": "ai", "n": n, "sid": sid, "text": text[:TEXT_KEEP]}
        if quiet and n > 1:
            p["quiet"] = True
        have = {m["sid"] for m in g["members"]}
        if fr := [r for r in dict.fromkeys(readers) if r in have and r != sid]:
            p["for"] = fr
        g["posts"].append(p)
        _save(g)
        return len(g["posts"]) - 1


def report(child: str, parent: str, now: bool):
    """嵌套会话的汇报进群了（不是用户引起的一轮）：WAKE_AFTER 秒内用户没说话就叫醒父会话一次，带了 --now、--wait 的马上（server.sub_tick 发）。
    传话的回话也走这里（parent 是传话的会话，now 为真：传话本来就是对方停下就转回）。"""
    t = time.time()
    with _lock:
        g = _group(child)
        if not g:
            return
        w = g.setdefault("wake", {}).setdefault(parent, {"due": t + WAKE_AFTER, "since": t, "kids": []})
        w["due"] = min(w["due"], t if now else t + WAKE_AFTER)
        if now:
            w["now"] = True   # 叫醒那句照实写原因，不说成「几分钟用户都没说话」
        if child not in w["kids"]:
            w["kids"].append(child)
        _save(g)


def took(child: str, parent: str):
    """--wait 把这一轮的话直接交给了父会话（subsessions.took）：这一轮的汇报父会话已经有了，不再附、不为它叫醒。"""
    with _lock:
        g = _group(child)
        if not g:
            return
        last = next((p for p in reversed(g["posts"]) if p["kind"] == "ai" and p["sid"] == child), None)
        if last and parent not in last.setdefault("to", []):
            last["to"].append(parent)
        w = (g.get("wake") or {}).get(parent)
        if w and child in w["kids"]:
            w["kids"].remove(child)
            if not w["kids"]:
                g["wake"].pop(parent)
        _save(g)


def owe(child: str, parent: str) -> bool:
    """开群聊之前按老办法攒着、还没报回去的汇报（subsessions 的 due，subsessions.into_qun 调）改走群聊：child 群里最后那句记成说给 parent 的（for），
    parent 已经算看过它的（开开关时顶层会话从记录补出的前文一律算看过，可那条汇报其实还没交过去）记成欠它的（owe），下一次请求补附全文。
    返回改没改成：群里没有 child 说的话、两个不在同一个群里就是 False，照老办法报。"""
    with _lock:
        g = _group(parent)
        if not g:
            return False
        if _sync(g):
            _save(g)
        if _root.get(child) != g["root"]:
            return False
        i = next((i for i in range(len(g["posts"]) - 1, -1, -1) if g["posts"][i]["kind"] == "ai" and g["posts"][i]["sid"] == child), None)
        pm = next((m for m in g["members"] if m["sid"] == parent), None)
        if i is None or not pm:
            return False
        p = g["posts"][i]
        if parent not in p.setdefault("for", []):
            p["for"].append(parent)
        if parent not in p.get("to", []) and i < pm["seen"] and i not in pm.setdefault("owe", []):
            pm["owe"].append(i)
        _save(g)
        return True


def due_wakes() -> list[str]:
    """到点该叫醒的父会话。"""
    t = time.time()
    with _lock:
        return [p for g in _groups.values() if g.get("on") for p, w in (g.get("wake") or {}).items() if w["due"] <= t]


def wake_take(parent: str) -> str:
    """要叫醒 parent 了（server.sub_tick，它闲着）：清掉这一条，返回叫醒的那句话；它其实已经看过那几条汇报（干活时附进去了）就不叫，返回空字符串。"""
    with _lock:
        g = _group(parent)
        w = (g.get("wake") or {}).pop(parent, None) if g else None
        if not w:
            return ""
        m = next((m for m in g["members"] if m["sid"] == parent), None)
        if not m:
            _save(g)
            return ""
        todo = sorted(set(m.get("owe", [])) | set(range(m["seen"], len(g["posts"]))))
        fresh = [p for i in todo if i < len(g["posts"]) and (p := g["posts"][i])["kind"] == "ai" and p["sid"] in w["kids"]
                 and parent not in p.get("to", [])]
        _save(g)
        if not fresh:
            return ""
        g = _render_snapshot(g, fresh)
        fresh = g["posts"]
        # 照实写为什么现在叫：带 --now、回传话的停下就叫；别的是进群以后几分钟用户都没说话（以前叫醒的话一律写成后者，--now 的也是，看着像没等就叫）
        why = ("这是开的时候、传话时带了 --now 的，或者是回你传话的，停下就叫醒你。" if w.get("now")
               else f"汇报进群 {WAKE_AFTER // 60} 分钟用户都没说话，查看器叫醒你看一眼。")
    names = "、".join(dict.fromkeys(f"{_num(g, p['sid'])} 号「{_name(p['sid'])}」" for p in fresh))
    return (f"<{WAKE_TAG}>群里有新的汇报：{names}停下了，{why}"
            f"这句是查看器发的，不是用户说的话；群里的新消息附在这次请求里（【群聊】那段），说给你的那几条带着全文（最多 {FULL_MAX} 字）。"
            "用户交代的事还有没做完、这些结果能让它往下做的就接着做；要不要告诉用户、怎么说由你定，要说就用一两句话。</" + WAKE_TAG + ">")


def wake_back(parent: str, since: float):
    """叫醒的话没发出去（额度拦下等）：放回去，过一会儿 sub_tick 再试。"""
    with _lock:
        g = _group(parent)
        if g:
            g.setdefault("wake", {}).setdefault(parent, {"due": time.time() + 60, "since": since, "kids": []})
            kids_ = [p["sid"] for p in g["posts"][-50:] if p["kind"] == "ai" and p["sid"] != parent]
            g["wake"][parent]["kids"] = sorted(set(g["wake"][parent]["kids"]) | set(kids_))
            _save(g)


# ---------- 拼给 AI 看 ----------

def clip(text: str, total: int) -> str:
    text = (text or "").strip()
    if len(text) <= total:
        return text
    half = total // 2
    return f"{text[:half]}……（中间省略 {len(text) - total} 字）……{text[-half:]}"


def short(p: dict) -> str:
    """记录里那份（截短的）：拼给 AI 看的、网页上折叠时显示的都是它。"""
    return clip(p["text"], USER_CLIP if p["kind"] == "user" else AI_CLIP)


def _name(sid: str) -> str:
    try:
        return (title_of(sid) if title_of else "") or sid[:8]
    except Exception:
        return sid[:8]


def _num(g: dict, sid: str) -> int:
    return next((i for i, m in enumerate(g["members"], 1) if m["sid"] == sid), 0)


def _clock(ts: float) -> str:
    return datetime.fromtimestamp(ts, BJ).strftime("%m-%d %H:%M")


def _full(p: dict, reader: str) -> str:
    """附给预期读者的那份：前 FULL_MAX 字，多的写明用 ccsub read 看；提了申请的同老汇报那样单独写出来（subsessions.ask_line）。"""
    from family import subsessions
    text = p["text"].strip()
    more = len(text) - FULL_MAX
    out = text[:FULL_MAX] + (f"……（后面还有 {more} 字，`{subsessions.CLIENT} read {p['sid'][:8]}` 看全文）" if more > 0 else "")
    own = bool(parent_of and parent_of(p["sid"]) == reader)   # 说话的是 reader 开出的分身、子会话（就是它自己）
    if ask := subsessions.ask_line(text, p["sid"], own=own):
        out += "\n" + ask
    return out


def _line(g: dict, i: int, p: dict, names: dict, reader: str | None = None) -> str:
    """一条拼给 AI 看的。reader 是要附给的成员：它是这条的预期读者（for）就给全文，别的截短（short）。"""
    full = False
    if p["kind"] == "user":
        page = _num(g, p["sid"])
        where = f"（在 {page} 号的页面上说的）" if page != 1 else ""
        who = f"用户{where}"
    else:
        full = bool(reader) and reader in p.get("for", [])
        who = (f"{p['n']} 号「{names.get(p['sid']) or p['sid'][:8]}」" + ("（回答用户）" if p.get("quiet") else "")
               + ("（说给你的，下面是全文）" if full else ""))
    return f"#{i + 1} {_clock(p['ts'])} {who}：" + (_full(p, reader) if full else short(p)).replace("\n", "\n  ")


def _mine(m: dict, i: int, p: dict) -> bool:
    """这条已经在这个成员的上下文里了：它自己说的，直接交给它的，分叉时从父会话带过来的。"""
    if (p["kind"] == "ai" and p["sid"] == m["sid"]) or m["sid"] in p.get("to", []):
        return True
    inh = m.get("inh")
    return bool(inh and i < inh[1] and ((p["kind"] == "ai" and p["sid"] == inh[0]) or inh[0] in p.get("to", [])))


def roster(g: dict) -> str:
    from family import subsessions
    parts = []
    for i, m in enumerate(g["members"], 1):
        kind = "父会话" if i == 1 else subsessions.KINDS[subsessions.is_fork(m["sid"])]
        parts.append(f"{i} 号「{_name(m['sid'])}」（{kind}，{m['sid'][:8]}）")
    return "成员：" + "、".join(parts) + "。"


def _window(lines: list[str], budget_tokens: int, budget_chars: int) -> tuple[list[str], int]:
    """从最近的往前留，留到 token 和字数都不超（兜底），返回留下的和丢掉了几条。"""
    from convo.ctxmap import est
    keep, tok, chars = [], 0, 0
    for line in reversed(lines):
        t, c = est(line), len(line) + 1
        if keep and (tok + t > budget_tokens or chars + c > budget_chars):
            break
        keep.append(line)
        tok, chars = tok + t, chars + c
    keep.reverse()
    return keep, len(lines) - len(keep)


def _segments(head: str, lines: list[str]) -> list[str]:
    """切成每段不超过 SEG_MAX 字的几段（每个钩子附一段），第一段带开头说明；不止一段时每段写明第几段。"""
    segs, cur = [], head
    for line in lines:
        if len(cur) + len(line) + 1 > SEG_MAX - 40 and cur.strip():
            segs.append(cur)
            cur = ""
        cur += ("\n" if cur else "") + line
    if cur.strip():
        segs.append(cur)
    if len(segs) > 1:
        segs = [f"{HEAD}（第 {k} 段，共 {len(segs)} 段）\n" + s if k > 1 else s for k, s in enumerate(segs, 1)]
    return segs


RULES = ("用户的话每条留头尾共 {u} 字、AI 的话每条留头尾共 {a} 字（说给你的汇报、回你传话的给全文），中间省略的要全文就用回忆，分身、子会话最后说的也可以 `ccsub read <编号开头>`。"
         "群里的话所有成员都看得到；附进来的不叫醒你，也不一定是对你说的：用户直接对你说的话是这一轮的用户消息，不在这里。")


def take(sid: str) -> list[str]:
    """附进这次请求的群聊新消息（chat.Driver 的群聊钩子，在线程里）：没看过的、不在它上下文里的气泡，切成几段；没有是空的。
    积得太多（刚进群拿前文、很久没请求）超过窗口就只带最近的，开头写明前面还有多少。"""
    with _lock:
        g = _group(sid)
        if not g:
            return []
        m = next((m for m in g["members"] if m["sid"] == sid), None)
        if not m:
            return []
        note = m.pop("note", False)
        if m["seen"] >= len(g["posts"]) and not note and not m.get("owe"):
            return []
        start, n = m["seen"], len(g["posts"])
        owed = sorted(i for i in set(m.pop("owe", [])) if i < min(start, n))   # 算看过、其实还欠着的（owe）排在前面补上
        todo = [(i, g["posts"][i]) for i in owed] + [(i, p) for i, p in enumerate(g["posts"][start:], start) if not _mine(m, i, p)]
        m["seen"] = n
        if m.get("inh") and n >= m["inh"][1]:
            m.pop("inh")
        _save(g)
        todo = [(i, _copy_post(p)) for i, p in todo]
        g = _render_snapshot(g, ())
        me = _num(g, sid)
    names = {x["sid"]: _name(x["sid"]) for x in g["members"]}
    lines = [_line(g, i, p, names, sid) for i, p in todo]
    who = roster(g) if note else ""
    if not lines and not note:
        return []
    lines, dropped = _window(lines, WINDOW, SEGS * (SEG_MAX - 200))
    if note:   # 刚打开开关、刚进群：系统提示词是拉起 CLI 时定的，没有群聊那段，附一次同样的话（chat.QUN_PROMPT）
        from convo import chat
        who = "这个会话组刚打开了「群聊会话」。" + chat.QUN_PROMPT.format(ccsub=chat.SUB_CLIENT).strip() + "\n" + who
    head = (f"{HEAD}你在一个群聊里，你是 {me} 号。" + (who + "\n" if who else "")
            + ("下面是群里你还没看过的新消息。" if lines else "群里现在没有你没看过的新消息。")
            + RULES.format(u=USER_CLIP, a=AI_CLIP)
            + (f"（太多了，前面还有 {dropped} 条没附上，要看就回忆。）" if dropped else "") + "\n")
    return _segments(head, lines)


def record(sid: str, mark: bool = True) -> list[str]:
    """整份记录（最近的 WINDOW 以内），切成几段：压缩以后带回（ccqun 的钩子）、子会话第一句话里带上。mark：算这个成员都看过了。"""
    with _lock:
        g = _group(sid)
        if not g:
            return []
        m = next((m for m in g["members"] if m["sid"] == sid), None)
        state, posts = g, g["posts"]
        n, inherit, note = len(posts), m.get("inh") if m else None, m.get("note") if m else None
        g = _render_snapshot(g)
        me = _num(g, sid)
    names = {x["sid"]: _name(x["sid"]) for x in g["members"]}
    lines = [_line(g, i, p, names) for i, p in enumerate(g["posts"])]
    who = roster(g)
    if m and mark:
        with _lock:
            # 渲染期间新消息或另一次 take 可能已推进水位，不能把它退回，也不能吞掉新到的消息。
            if _group(sid) is state and state["posts"] is posts and any(x is m for x in state["members"]):
                m["seen"] = max(m["seen"], n)
                if m.get("inh") == inherit:
                    m.pop("inh", None)
                if m.get("note") == note:
                    m.pop("note", None)
                _save(state)
    lines, dropped = _window(lines, WINDOW, SEGS * (SEG_MAX - 200))
    head = (f"{HEAD}你在一个群聊里，你是 {me} 号。{who}\n下面是群聊记录（用户说的话和每个成员每轮最后那句，按时间先后）。"
            + RULES.format(u=USER_CLIP, a=AI_CLIP)
            + (f"（太长了，前面还有 {dropped} 条没带上，要看就回忆。）" if dropped else "") + "\n")
    return _segments(head, lines)


def intro(parent: str) -> tuple[str, int] | None:
    """不分叉的子会话第一句话里带的群聊记录（包在 TAG 里）和那一刻一共几条（join 的 upto）；父会话不在开着的群聊里是 None。"""
    with _lock:
        g = _group(parent)
        if not g:
            return None
        n = len(g["posts"])
        g = _render_snapshot(g)
    names = {x["sid"]: _name(x["sid"]) for x in g["members"]}
    lines = [_line(g, i, p, names) for i, p in enumerate(g["posts"])]
    who, me = roster(g), len(g["members"]) + 1
    lines, dropped = _window(lines, WINDOW, 10 ** 9)
    body = (f"你进了这个会话组的群聊，你是 {me} 号（开好以后才排上号）。{who}\n下面是到现在为止的群聊记录（用户说的话和每个成员每轮最后那句）。"
            + RULES.format(u=USER_CLIP, a=AI_CLIP) + (f"（太长了，前面还有 {dropped} 条没带上，要看就回忆。）" if dropped else "")
            + "\n" + "\n".join(lines))
    return f"<{TAG}>{body}</{TAG}>", n


def handle(req: dict, user: str, sid: str) -> str:
    """ccqun 的一条命令（压缩后的钩子，personas.handle 的 op=qun 转来）：seg <k> 打出整份记录的第 k 段（从 0 数），没有就是空的。
    几个钩子同时来要，先到的那个拼好、记成看过，后到的用同一份（一分钟以内）。"""
    if req.get("cmd") != "seg":
        raise Bad(f"不认识的命令 {req.get('cmd')}")
    k = int(req.get("k") or 0)
    with _lock:
        guard = _compact_guards.setdefault(sid, threading.Lock())
    # 同一会话的几个压缩钩子共用一份结果，只在会话自己的锁上等，不占全群聊锁。
    with guard:
        hit = _compact.get(sid)
        if not hit or time.time() - hit[0] > 60:
            hit = _compact[sid] = (time.time(), record(sid))
    segs = hit[1]
    return (segs[k] + "\n") if k < len(segs) else ""


_compact: dict[str, tuple[float, list[str]]] = {}


# ---------- 网页上看 ----------

def view(sid: str) -> dict | None:
    """这个会话页面上插进来的群聊气泡（/api/tabs/{tid}/qun）：别的成员每轮最后那句，和没交到这个会话的用户的话
    （在别的页面上说的、@ 了别人的）。它自己说的、交给它的已经在它自己的会话记录里，页面上照常画，不再插。
    给的是全文，页面上照普通气泡渲染、过长的照普通气泡收起（给人看不要「中间省略多少字」）；long 一律假，旧前端就不再去取全文。"""
    with _lock:
        g = _group(sid)
        if not g:
            return None
        if _sync(g):
            _save(g)
        g = _render_snapshot(g)
    me = _num(g, sid)
    members = [{"n": i, "sid": m["sid"], "name": _name(m["sid"])} for i, m in enumerate(g["members"], 1)]
    posts = []
    for i, p in enumerate(g["posts"]):
        if (p["kind"] == "ai" and p["sid"] == sid) or sid in p.get("to", []):
            continue
        posts.append({"i": i, "ts": _iso(p["ts"]), "kind": p["kind"], "n": p["n"], "page": _num(g, p["sid"]) if p["kind"] == "user" else p["n"],
                      "at": p.get("at", []), "to": [_num(g, x) for x in p.get("to", [])], "quiet": bool(p.get("quiet")),
                      "text": p["text"].strip(), "long": False})
    return {"on": True, "me": me, "v": g.get("v", 0), "members": members, "posts": posts}


def full(sid: str, i: int) -> str:
    with _lock:
        g = _group(sid)
        if not g or not 0 <= i < len(g["posts"]):
            raise Bad("这条群聊消息找不到了")
        return g["posts"][i]["text"]
