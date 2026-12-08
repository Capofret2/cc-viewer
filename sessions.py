#!/usr/bin/env python3
"""回忆：列出会话，或者在全部会话里抓正文气泡。只读，不改任何会话和数据。

    sessions.py ls [会话条件] [--slice a:b] [-n 80] [--cut 字数]
    sessions.py grep [词] [-u] [--human] [-a] [-s] [--long-summary] [--from 时刻] [--to 时刻] [--days 天数] [--slice a:b] [--head N] [--tail N] [--per N]
                     [会话条件] [-n 80] [--cut 字数]
    会话条件：[--who 名字] [--sess 编号开头,…] [--tag 标签,…] [--untagged] [--not-tag 标签,…] [--archived | --only-archived] [--cwd 字]
             [--born-from/--born-to 时刻] [--last-from/--last-to 时刻] [--min-bubbles/--max-bubbles N] [--min-user N] [--min-ctx/--max-ctx K] [--min-cost/--max-cost 元]

搜的是本实例的数据目录（环境变量 CC_VIEWER_DATA，不设就是代码目录）。

搜索时限：默认每个实例 15 秒；可加 --timeout 1min 或 --timeout 15min，最长 15 分钟。
超时不是没有匹配内容，不得据此断言记录不存在；不要以相同时限连续重试。外层工具时限须留足启动和收尾时间。
默认用法：先列会话找到要找的那个，再读它的气泡。
  sessions.py ls --slice :20                      最近活跃的 20 个会话，看名字和摘要挑出要找的
  sessions.py grep --sess <编号开头> --slice -40:   读它最后 40 条，往前翻照输出末尾的提示换切片（--slice -80:-40）
  sessions.py grep <词> --sess <编号开头>          在这个会话里搜词
不记得在哪个会话里说过，就不给 --sess，直接 grep <词> 搜全部会话。
每次都是三步：先按条件筛，再按切片切，最后看总数，超过 -n（默认 80）就在里面均匀随机抽 -n 个（再搜一次换一批），没超过就按顺序全给。
  切片 --slice 用 Python 的写法：a:b 是第 a 到第 b 个（不含 b，从 0 数），负数从末尾数，省掉的是一直到头；单个下标只取那一个
  （--slice 0 第一个，--slice -1 最后一个）。写成 --slice -80:-40 或 --slice=-80:-40 都行。--head N 就是 --slice :N，--tail N 就是 --slice -N:；
  可以写好几段，取的是它们合起来（--head 1 --tail 2 是开头一条加末尾两条）。切片作用在每一组上：列会话时全部会话是一组，
  按最后活跃从新到旧排；抓气泡时每个会话各是一组，组里从旧到新排，各切各的。输出末尾写一共几条、这是哪一段、前后一页的切片怎么写。

ls：列会话，每个会话一行，不带气泡，按最后一条气泡的时刻从新到旧排。一行里写：位置（切片用的下标）、编号开头、会话归属的用户、
名字（用户或 AI 起的）、是分身还是子会话（谁开的）、此刻在跑还是闲着、有没有用户没看过的新回复（分身和子会话不写）、
新建和最后一条的时刻、气泡条数、上下文、花费、冷热、工作目录、标签；有短摘要的写摘要，没有的写第一句用户的话和最后一句话（--cut 定截多少字，默认 100）。
  在跑还是闲着、未读和侧边栏的状态点是同一份，只看网页对话（终端里开的会话看不到）；查看器没在报的时候写明拿不到，不当成闲着。

grep：抓正文气泡。正文气泡就是 user / assistant 说的话（用户在助手干活中途插的话也算）；系统注入的上下文、元消息、
压缩摘要、工具调用和工具返回都不算。几秒出结果，每次都扫全部会话。
没搜全（有一部分会话读取出错、超时，或者有会话的新内容没进索引）时结果照样打出来、最前面写明原因，退出码是 3：脚本里调用要认退出码，不能当成「0 条」。
  词：大小写敏感，中文一个字、英文两个字母起。词可以不给，这时给出符合下面条件的全部气泡，但至少要给一个条件。
  气泡分几类：-u 用户（人）说的话，-a 助手说的话，-s 会话的 100 字短摘要，--long-summary 会话的 1000 字长摘要。
  写了几类就只要这几类（几类之间是「或」，比如 -u -s 是用户的话加短摘要）；一类都不写是前三类，不含长摘要。
  --human：用户的话只要人亲口说的。查看器以用户的名义交进会话的（分身、子会话的汇报和换号通知、传话、重启后续上的提示、
  分身和子会话的开场白、频道消息）和 CLI 记的打断（[Request interrupted by user]）整条不要；开头带着查看器的标签段、后面跟着用户的话的，只留后面的话。
  默认不滤，这些也算用户的话（会话概况里的用户条数、--min-user 照旧算上它们）。读用户亲口说的原话用 grep -u --human --sess …。
  气泡条件：--from、--to 按气泡说话的时刻筛（UTC+8，写 MM-DD、MM-DD HH:MM 或 YYYY-MM-DD HH:MM，--to 含那一分钟或那一天）；
  --days 只要最近几天说的话。切片切的是每个会话里符合上面条件的气泡（-u --tail 2 就是用户最后说的两句），
  --per N 是切完以后每个会话最多给 N 条、在这个会话里均匀抽（不让大会话占满名额）；摘要不算进切片和 --per。
会话条件（ls 和 grep 都能用，整个会话符合才要）：--who 会话归属的用户（网页账号名）；--sess 编号开头，好几个用逗号隔开（--sess 66fa44ba,85823d3f）；
  --tag 网页上给会话打的标签，好几个用逗号隔开或写好几次，带其中任何一个就算（--tag 论文,实验），不给就是不按标签筛；
  --untagged 没打标签的会话，和 --tag 之间是「或」（--tag 论文 --untagged 是带「论文」的或者没打标签的）；
  --not-tag 剔掉带这些标签的会话，好几个用逗号隔开或写好几次，带其中任何一个就剔掉（--tag 实验 --not-tag 实验归档）；
  默认不含归档了的会话，--archived 连归档的一起，--only-archived 只要归档的；
  --cwd 工作目录里含这几个字；--born-from、--born-to 新建（第一条气泡）的时刻；--last-from、--last-to 最后一条气泡的时刻；
  --min-bubbles、--max-bubbles 正文气泡的条数；--min-user 用户说的话至少几条（--min-user 3 能筛掉一问一答的测试会话）；
  --min-ctx、--max-ctx 现在的上下文（K token）；--min-cost、--max-cost 一共花了多少元（含子代理，按收钱单价算，没扣预定付掉的部分）。
  所有条件同时满足的才留下。判断不了的会话（原文件已删读不到工作目录、上下文和花费没在时限内算出来）不算符合，总数前面会报有几个。
  要看一批会话各在做什么、停在哪：ls --who … --last-from … --min-user 3（有摘要看摘要，没有的看第一句和最后一句）。
  要找某个时候说过话的会话：grep --from … --to …，看最前面「气泡最多的会话」。
grep 的输出先是总数和气泡最多的几个会话，再按会话分组：每组开头一行写会话编号开头、会话归属的用户、条数，和会话概况（同 ls 那一行，
不含摘要和第一句、最后一句）；组里一行一条：时间、谁说的、文字，按时间从旧到新；会话之间的先后每次随机，不代表什么。
  冷热是现在给那个会话说一句、它回一句要花多少：「热着」几乎不花钱（缓存还在，号也还够用），想问它什么可以用户同意后直接传话问它；
  「冷了」写着原因（过了缓存时效、换了号、号的额度不够要换号）和整段重写要花多少，这种别去叫醒它，用回忆读它说过的话。
  文字：给了词是命中处前后约 100 字，没给词是开头约 200 字，截掉的地方写明前面、后面还有多少字；--cut 改这个字数，--cut 0 给全文。
会话的名字只算用户或 AI 起的，CLI 自动起的标题不算；名字和摘要用来挑会话，要知道一个会话具体做了什么、停在哪，还是要读它的气泡。
要搜好几轮时可以开一个从头开始的子会话去搜（ccsub new --fresh，默认同一个模型，用户明确要求才换便宜的），但它只带回会话编号开头、时刻和用过的词，不带结论、不转述内容；
原文由你自己按这些编号和时刻用 --sess、--from、--to 再抓一遍来读，这一步不能省。
回忆是想起你自己做过的事：同一个用户的会话里同一个人设（没选人设卡就是默认人设）的 AI 都是你，讲它们说过、做过的事一律用第一人称，不说「那边的 AI」「他」。
原文件已被 Claude Code 按保留天数删掉的会话，索引里还留着正文的照样搜得到。
摘要是查看器在后台给每个会话写的（会话聊多了以后离开约 45 分钟才写，很多会话还没有），只算最新的一份，谁说的写「摘要」「长摘要」。
摘要的时刻是写摘要的时候，不一定是会话的最后一条：写完以后会话可能又往下聊了，要看停在哪还得看最后几条气泡（抬头里有最后一条的时刻）。"""
# 做法和查看器后端一样（isolation.roots 列出全部根目录，calls.snapshot 一趟清点，会话归属的用户照 users.owner_of 认，但不导入账本，见 _owner_of），
# 以当前用户、当前的 CC_VIEWER_DATA 在子进程里跑一遍再收回结果。
# 子进程只输出 ASCII 的 JSON 行：经伪终端按块转发时中文会被切坏，转义成 ASCII 就不会。
# grep 读数据目录里的正文索引 recall_index/（目录 0700、文件 0600，里面有密码之类的原话），见下面「正文索引」。
# 列会话的 ls 一行带名字、摘要（没有就第一句和最后一句）、
# 概况和侧边栏上的状态，先列会话挑出要找的、再按切片读它的气泡。ls 和 grep 走同一份筛选、切片、限量的代码（here_run、_pick、main）。
# 普通用户也能回忆：会话里敲 ccrecall，经人设卡接口的套接字（personas.handle 的 op=recall）到查看器，
# 查看器以自己的身份跑本脚本（serve_request，隐藏参数 --single、--only）：只搜这一个实例、只搜归属于他的会话。
import argparse
import bisect
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import hashlib
import itertools
import json
import os
import random
import re
import subprocess
import sys
import threading
import time
import zlib

# 回忆的时刻一律按 UTC+8：系统时区和会话里的 CLI 是 America/Los_Angeles，经 ssh 调用时这里拿到的是系统时区，
# 所以在这里定死；本进程和它为各实例拉起的子进程（再跑一遍这个文件）都按它算
os.environ["TZ"] = "Asia/Shanghai"
time.tzset()

HERE = os.path.dirname(os.path.abspath(__file__))
# 私有部署可以放一个 sessions_private.py（不在开源版里）：给出 PY、INSTANCES，和以别的实例的身份、数据目录跑本脚本的 run，
# 回忆就能一起搜同一台机器上别的实例；没有就只搜本实例
try:
    from private import sessions_private as _priv
except ImportError:
    _priv = None
PY = getattr(_priv, "PY", None) or sys.executable
INSTANCES = getattr(_priv, "INSTANCES", None) or {"local": None}   # 实例 → 数据目录；None 是本实例（当前环境的 CC_VIEWER_DATA，不设就是代码目录）
START = time.time()   # 搜索按总时间收口：整个命令要在十秒内给结果
CHILD_LIMIT = 15      # 一份子进程最多等这么久：补索引 6.5 秒就收手，换身份再花两三秒；卡住了也不能让人干等
GONE = ("list", "show", "index")   # 以前的子命令，敲了提示改用 ls、grep
LIVE_STALE = 180      # 查看器每分钟至少重写一次 session_live.json（server.note_live），比这旧就是它没在报，在跑还是闲着拿不到
SNAP = None           # _all_mains 那次清点


def _queued_text(d):
    """用户在助手干活中途插的话：只存成一条 attachment（queued_command、commandMode 为 prompt），
    不会再有对应的 user 记录，不认它就搜不到。
    不是这种记录返回 None；commandMode 为 task-notification 的是后台任务的系统通知，不算用户的话"""
    a = d.get("attachment") if d.get("type") == "attachment" else None
    if not isinstance(a, dict) or a.get("type") != "queued_command" or a.get("commandMode") != "prompt":
        return None
    t = a.get("prompt")
    if isinstance(t, list):
        t = "\n".join(b.get("text", "") for b in t if isinstance(b, dict) and b.get("type") == "text")
    return (t or "").strip() if isinstance(t, str) else ""


def _all_mains(snap=None, since=None):
    """这个实例看得到的全部主会话：(根目录, 编号, 完整路径, 大小, 修改时间, 环境身份)。
    给了 snap（同一套根目录 isolation.roots 的一次清点，屏幕时间的后台线程拿统一汇总那次的）就用它、不另清点，也不动 SNAP；
    给了 since 只给修改时间不早于它的，先后不变，窗口外的不构造路径（会话多了每趟光构造路径就要一秒）"""
    if HERE not in sys.path:   # 查看器里屏幕时间的后台线程每半分钟调一次，每次都插一份的话 sys.path 一天长几千项
        sys.path.insert(0, HERE)
    from core import calls
    from private import isolation
    global SNAP
    roots = list(isolation.roots(internal=True))
    # 独立回忆进程不加载server的原生根目录挂接，直接读同一份影子CC记录。
    from core import instance, hostfs
    base = (instance.GUEST_DATA if instance.GUEST_DATA != instance.DATA else hostfs.HOME / '.cc_viewer') if hostfs.SPLIT else instance.DATA
    native = hostfs.Path(str(base)) / 'antigravity' / 'viewer_projects'
    if str(native) not in {str(r) for r in roots} and native.is_dir():
        roots.append(native)
    if snap is None:
        snap = SNAP = _snapshot(roots)   # 算花费时找子代理文件也用这次清点
    for root in roots:
        base = str(root).rstrip("/") + "/"
        mains = snap.mains.get(str(root))
        if mains is None:   # 这个根目录没清点成，照旧一个个列
            mains = {}
            for d in root.iterdir():
                if d.is_dir():
                    for f in d.glob("*.jsonl"):
                        mains[f.stem] = f"{d.name}/{f.name}"
        for sid, rel in mains.items():
            if (_owners().get(sid) or {}).get("workflow"):
                continue   # 脚本派发不算用户原话，记录仍在账本和工作流查询里
            st = snap.stats.get(base + rel)
            if st is None:
                s = (root / rel).stat()
                st = [s.st_size, s.st_mtime]
            if since is not None and st[1] < since:
                continue
            yield root, sid, root / rel, st[0], st[1], getattr(root, "run_as", None) or "共用"


def _snapshot(roots):
    """同 calls.snapshot(roots)，只是各根目录同时清点再合起来。calls.snapshot 一个个根目录排队问小助手，
    登记着几十个独立环境时各是一个根目录，回忆的子进程里每个都要新起一个小助手，串行排队耗时较长；
    查看器里小助手常驻，用不着这样。各根目录的清点互不相干（mains、listed 按根目录分开记），合起来和一趟清点的结果一样。
    不改 calls.snapshot 本身：calls.py 整个文件是调用表存盘的版本，改了查看器重启要冷读"""
    from core import calls
    if len(roots) < 2:
        return calls.snapshot(roots)
    with ThreadPoolExecutor(max_workers=min(16, len(roots))) as ex:
        parts = list(ex.map(lambda r: calls.snapshot([r]), roots))
    snap = calls.Snapshot()
    for s in parts:
        snap.add(s.stats)
        snap.mains.update(s.mains)
        snap.listed.update(s.listed)
    return snap


def _emit(obj):
    print(json.dumps(obj, ensure_ascii=True), flush=True)


# ---- 会话归属：不导入账本 ----
# 回忆只要知道会话归谁，可 ledger.users 一导入就连带导入 ledger.reserve，它在模块顶层把预定、额度历史整份读一遍再重放
# （会话与历史记录多时导入耗时很长，容易占满子进程时限导致搜索超时）。
# 所以子进程直接读会话登记 session_owners.json，认法照 users.owner_of（改那边要一起改这里）；
# 查看器进程里（屏幕时间的后台线程调 _all_mains）users 早就导入了，就用它内存里的那份：登记攒一会儿才合并写回文件，内存里的才是最新的
_OWNERS = None
_CHILD = False   # 回忆的子进程（here_run）里为真：后台线程正在导入账本，sys.modules 里的 ledger.users 可能还是半截，一律读文件
SID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")   # 同 users.SID_RE


def _owners():
    """会话登记：会话编号 → {owner, visible, workflow, …}"""
    global _OWNERS
    if not _CHILD and (u := sys.modules.get("ledger.users")) is not None:
        return u.owners
    if _OWNERS is None:
        from core import instance
        try:
            _OWNERS = json.loads((instance.DATA / "session_owners.json").read_text())
        except FileNotFoundError:
            _OWNERS = {}
    return _OWNERS


def _owner_of(sid):
    """会话的所属用户，无归属是 None，同 users.owner_of"""
    if not _CHILD and (u := sys.modules.get("ledger.users")) is not None:
        return u.owner_of(sid)
    from core import instance
    if sid and sid.startswith("api-"):
        from ledger import api_usage   # 它只导入 core.instance，不拉起账本
        return api_usage.owner_of(sid)
    if rec := _owners().get(sid):
        return rec["owner"]
    if instance.TERMINAL_OWNER and SID_RE.fullmatch(sid):
        return instance.TERMINAL_OWNER
    return None if instance.MULTI else instance.CALL


# 概况里的上下文、花费、冷热要用账本里的几个函数（users.own_calls、reserve.latest_call、heat.judge 里的 reserve.cache_miss），
# 它们只能连整本账一起导入：放到后台线程里导，气泡不等它；概况照旧算到时限为止，到那时还没导完就写「这次没来得及算」
# 导账本的线程和主线程抢解释器：数据量大时赶不上时限，还会把 ls 拖到超时，
# 所以每个实例记下导入花了多久（正文索引目录里的 ledger_import.json），慢的一天内不再导，那边的概况一律写「这次没来得及算」
_LEDGER = threading.Event()
_ledger = {}          # 这次的导入：file 记录文件，t0 开始的时刻；没开导是空的
LEDGER_SLOW = 2       # 导入要这么久以上算慢（8777 约 0.7 秒）
LEDGER_RETRY = 86400  # 判成慢的隔一天再试一次：账本变小、导入变快了就又能算


def _ledger_load(d, probe):
    """在后台线程里导入账本。上次的记录是 {t 开始导入的时刻, s 导完用了几秒（没导完进程就退出了是 None）, ran 退出时已经导了几秒}：
    一天内判成慢的不导；没有记录（或过了一天）时只在 probe（grep）里试，ls 本身就要好几秒，再抢解释器会超时"""
    f = d / "ledger_import.json"
    try:
        last = json.loads(f.read_text())
    except (FileNotFoundError, ValueError):
        last = None
    if last and time.time() - last.get("t", 0) < LEDGER_RETRY:
        took = last["s"] if last.get("s") is not None else last.get("ran", 0)
        if took > LEDGER_SLOW:
            return
    elif not probe:
        return
    _ledger.update(file=f, t0=time.time())
    _ledger_note(None)

    def go():
        try:
            from ledger import reserve, users   # noqa: F401
            from convo import heat   # noqa: F401
            _ledger_note(time.time() - _ledger["t0"])
        finally:   # 导不成也放行：_money 里再导一次会照样出错，由它报「上下文和花费没算成」和原因
            _LEDGER.set()
    threading.Thread(target=go, daemon=True, name="recall-ledger").start()


def _ledger_note(s):
    """记下这次导入用了几秒；s 是 None 表示还没导完（进程要退出了），记已经导了多久。记不下来只是下次照样再试"""
    rec = {"t": _ledger["t0"], "s": s, "ran": round(time.time() - _ledger["t0"], 2)}
    tmp = _ledger["file"].with_name(f"ledger_import.json.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as g:
            json.dump(rec, g)
        os.replace(tmp, _ledger["file"])
    except OSError as e:
        _emit({"err": f"账本导入用了多久没记下（不影响这次结果）：{e}"})


# ---- 正文索引（grep 用）----
# 一个会话平均几 MB，正文气泡只占百分之一二，其余是工具返回和图片；每次从头解析全部记录要近一分钟（几千个会话时量的）。
# 所以每个会话只把正文气泡抽出来存一份，记下读到的字节位置，以后只读追加的部分。
INDEX_VER = 2   # 2：收进用户中途插的话


def _index_dir():
    from core import instance
    d = instance.DATA / "recall_index"
    d.mkdir(exist_ok=True)
    os.chmod(d, 0o700)   # 正文里有密码之类的原话，数据目录别人可能读得到，索引只给本用户
    return d


def _body_file(d, p):
    return d / (hashlib.sha1(str(p).encode()).hexdigest()[:20] + ".jsonl")


def _load_state(d):
    try:
        s = json.loads((d / "state.json").read_text())
    except (FileNotFoundError, ValueError):
        return {}
    return s.get("files", {}) if s.get("v") == INDEX_VER else {}   # 版本变了就全部重建


def _save_state(d, st):
    tmp = d / "state.json.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump({"v": INDEX_VER, "files": st}, f)
    os.replace(tmp, d / "state.json")


def _bubbles(raw):
    """一行会话记录里的正文气泡 [(时间, u/a, 文字)]：只要 user / assistant 的 text 块，
    元消息、压缩摘要、侧链、只给界面看的、工具调用和工具返回、以 < 开头的系统插话都不算"""
    # 先按字节筛掉工具返回和别的类型，不解析：时间几乎都花在解析这些大行上。
    # 正文里写到这几个词时引号会被转义成 \"，不会误筛
    if b'"type":"tool_result"' in raw or b'"type": "tool_result"' in raw or (b'"type":"user"' not in raw and b'"type":"assistant"' not in raw
            and b'"type": "user"' not in raw and b'"type": "assistant"' not in raw and b'"queued_command"' not in raw):
        return []
    try:
        d = json.loads(raw)
    except ValueError:
        return []
    said = _queued_text(d)
    if said is not None:
        return [(d.get("timestamp") or "", "u", said)] if said else []
    kind = d.get("type")
    if kind not in ("user", "assistant") or d.get("isSidechain") or d.get("isMeta") \
            or d.get("isCompactSummary") or d.get("isVisibleInTranscriptOnly") or d.get("nativeImport") or d.get("copyOf"):
        return []
    c = d.get("message", {}).get("content")
    if isinstance(c, str):
        c = [{"type": "text", "text": c}]
    if not isinstance(c, list):
        return []
    out = []
    for b in c:
        if isinstance(b, dict) and b.get("type") == "text":
            t = b.get("text") or ""
            if not isinstance(t, str):continue
            if not d.get("nativeChunk"):t = t.strip()
            if t and not (kind == "user" and (t.startswith("<") or t.startswith("（查看器附注："))):
                out.append((d.get("timestamp") or "", "a" if kind == "assistant" else "u", t))
    return out


# ---- 只要人说的话（grep --human）----
# 查看器以用户的名义交进会话的气泡不是人说的：分身、子会话的汇报和换号通知（<viewer-subsessions>；第一版没包标签，开头是【子会话汇报】）、
# 传话（<viewer-relay>）、重启后续上的提示（<viewer-restart>）、插话分身的交接说明（<viewer-handoff>，同一条里后面跟着的才是用户的话）、
# 群聊叫醒（<viewer-qun-wake>）、分身和子会话的开场白、频道消息，还有 CLI 记的打断。
# 以 < 开头的普通用户消息本来就不进索引（_bubbles），可 Claude 忙时排队交进去的（queued_command，_queued_text）不过那道筛，
# 查看器这时转进来的就进了索引；打断以 [ 开头，也不受那道筛。认法照抄查看器页面上的（core/session.py 的 VIEWER_LEAD、SUB_OLD、
# LIMIT_HEAD、OPENER，groupchat.NOT_USER）：不导入它们，回忆的子进程不拉起查看器的模块
VIEWER_BLOCK = re.compile(r"\s*<(viewer-[a-z-]+)>.*?</\1>\s*", re.S)
NOT_HUMAN = re.compile(r"^(?:<|\[Request interrupted|Caveat: The messages below"
                       r"|【(?:子会话汇报|分身汇报|额度用完[^】]*)】这条是查看器自动转来的|【频道消息】"
                       r"|【(?:分身|子会话)】你是从会话「[\s\S]*?」(?:分身|开)出来的)")


def _human(t):
    """一条用户气泡里人亲口说的部分：开头查看器的标签段拆掉（排队时几段拼成一条，后面的可能是用户说的），
    剩下的整条是查看器或 CLI 塞进来的就返回空字符串"""
    while (m := VIEWER_BLOCK.match(t)):
        t = t[m.end():]
    t = t.strip()
    return "" if not t or NOT_HUMAN.match(t) else t


def _title_line(raw):
    """一行会话记录是 custom-title 就返回名字（网页改名、/rename、AI 起名都追加它，见 naming.py），不是返回 None"""
    try:
        d = json.loads(raw)
    except ValueError:
        return None
    return (d.get("customTitle") or "") if isinstance(d, dict) and d.get("type") == "custom-title" else None


def _last_title(f, end):
    """会话记录前 end 个字节里最近的 custom-title（没有是空字符串）。从末尾往前按字节找，不逐行解析：
    名字记录很少，正文里写到这个词时引号会被转义，不会误认"""
    import mmap
    if end <= 0:
        return ""
    with mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as m:
        i = m.rfind(b'"custom-title"', 0, end)
        while i >= 0:
            a = m.rfind(b"\n", 0, i) + 1
            b = m.find(b"\n", i, end)
            t = _title_line(m[a:b if b >= 0 else end])
            if t is not None:
                return t
            i = m.rfind(b'"custom-title"', 0, a)
    return ""


def _index_one(d, p, sid, rec, st, deadline):
    """从影子CC记录增量建正文索引；原生流式片段按回复ID合成一句。"""
    body = _body_file(d, p)
    with p.open("rb") as f:
        info = os.fstat(f.fileno())
        if rec and rec["ino"] == info.st_ino and info.st_size >= rec["off"]:
            off, blen = rec["off"], rec["blen"]
            title = rec.get("title", "") if rec.get("tv") else _last_title(f, off)
        else:
            off, blen, title = 0, 0, ""
        out, n = [], 0
        # 上次读到流式回复中间时，仅重写索引最后一个气泡，不把片段另当新回复。
        tail = rec.get("nt") if rec and rec.get("pv") == 3 and off else None
        if tail is not None:
            try:
                with body.open('rb') as old:
                    old.seek(tail);last=json.loads(old.read(blen-tail))
                if last.get('m'):
                    out.append(last);blen=tail
            except (OSError,ValueError):
                off,blen,title,out=0,0,"",[]
        f.seek(off)
        for raw in f:
            if not raw.endswith(b"\n"):break
            off += len(raw)
            bubbles = _bubbles(raw)
            mid = None
            if bubbles and b'"nativeChunk"' in raw:
                row=json.loads(raw)
                if row.get('nativeChunk'):mid=(row.get('message') or {}).get('id')
            for ts, who, text in bubbles:
                if mid and who=='a' and out and out[-1].get('m')==mid:
                    out[-1]['x'] += text
                else:
                    out.append({'t':ts,'w':who,'x':text,**({'m':mid} if mid and who=='a' else {})})
            if b'"custom-title"' in raw and (t := _title_line(raw)) is not None:title=t
            n += 1
            if deadline and n % 2000 == 0 and time.time() > deadline:break
    encoded=[json.dumps(row,ensure_ascii=False).encode()+b"\n" for row in out]
    data=b''.join(encoded)
    fd=os.open(body,os.O_RDWR|os.O_CREAT,0o600)
    with os.fdopen(fd,'r+b') as g:
        g.truncate(blen);g.seek(blen);g.write(data)
    entry={'sid':sid,'ino':info.st_ino,'off':off,'blen':blen+len(data),'title':title,'tv':1,'pv':3}
    if out and out[-1].get('m'):entry['nt']=blen+sum(map(len,encoded[:-1]))
    st[str(p)]=entry


def _update_index(inst, files, deadline):
    """补索引，新改过的会话先补。返回 (状态, 还没补完的会话数)；别的搜索正在补时不等，返回 (状态, None) 只搜现有的"""
    import fcntl
    d = _index_dir()
    lock = open(d / ".lock", "w")
    while True:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except BlockingIOError:
            if deadline and time.time() > deadline:
                return _load_state(d), None
            time.sleep(0.1)
    try:
        st = _load_state(d)
        from core import instance
        native_ids = {p.parent.name for p in (instance.DATA / 'antigravity' / 'sessions').glob('*/meta.json')}
        def repair(f):
            return st.get(str(f[2]), {}).get('pv') != 3 and (f[1] in native_ids or '/antigravity/viewer_projects/' in str(f[2]))
        todo = sorted((f for f in files if (st.get(str(f[2])) or {}).get("off") != f[3]
                       or not st[str(f[2])].get("tv") or repair(f)),
                      key=lambda f: -f[4])
        pending, saved = 0, time.time()
        for i, (root, sid, p, size, mtime, env) in enumerate(todo):
            if deadline and time.time() > deadline:
                pending = len(todo) - i
                break
            try:
                _index_one(d, p, sid, None if repair((root,sid,p,size,mtime,env)) else st.get(str(p)), st, deadline)
            except OSError as e:
                _emit({"err": f"读 {p} 没成：{e}", "lost": True})   # 这个会话的新内容没进索引，结果不全（父进程按退出码 3 报）
            if time.time() - saved > 3:   # 中途被掐掉也不白干
                _save_state(d, st)
                saved = time.time()
        if todo:
            _save_state(d, st)
        return st, pending
    finally:
        lock.close()


# 索引里每行都是 json.dumps({"t": 时间, "w": u/a, "x": 文字})，时间和谁说的在开头，筛的时候不用解析整行
HEAD = re.compile(rb'^\{"t": "([^"]*)", "w": "([ua])"')


def _when(s, end):
    """UTC+8（文件开头定死的时区）的 10-25、10-25 20:00、2026-10-25、2026-10-25 20:00 换成 UTC 时刻；
    end 为真时换成那一分钟（只给日期就是那一天）结束的时刻，当不含的上界用。看不懂返回 None"""
    s = " ".join(s.split())
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d", "%m-%d %H:%M", "%m-%d"):
        try:
            dt = datetime.strptime(s, fmt)
            break
        except ValueError:
            continue
    else:
        return None
    if not fmt.startswith("%Y"):
        now = datetime.now()
        dt = dt.replace(year=now.year)
        if dt > now + timedelta(days=1):   # 年初查去年年底的，算去年
            dt = dt.replace(year=now.year - 1)
    if end:
        dt += timedelta(minutes=1) if "%H" in fmt else timedelta(days=1)
    return dt.astimezone(timezone.utc)


def _span(a):
    """--from、--to、--days 合成 (下界, 上界) 两个 UTC 时刻，下界含、上界不含，没给的是 None；写错了直接退出"""
    lo = hi = None
    for flag, s, end in (("--from", a.since, False), ("--to", a.until, True)):
        if not s:
            continue
        t = _when(s, end)
        if t is None:
            sys.exit(f"{flag} {s} 看不懂：写成 10-25、10-25 20:00 或 2026-10-25 20:00（UTC+8）")
        lo, hi = (lo, t) if end else (t, hi)
    if a.days:
        t = datetime.now(timezone.utc) - timedelta(days=a.days)
        lo = max(lo, t) if lo else t
    return lo, hi


def _iso(t):
    # 索引里的时间是 2026-10-25T12:00:17.046Z 这样的 UTC 串，截到秒以后按字符串比大小就是按时间比
    return t.strftime("%Y-%m-%dT%H:%M:%S") if t else ""


def _summary_rows(kinds):
    """这个实例数据目录里每个会话最新的摘要（summaries.py 写的 session_summaries.json），排成和索引一样的行：(会话编号, 行)。
    kinds 里有 s 给短摘要、有 l 给长摘要。时刻是写摘要的时候；读不出来要说出来，不当成没有。"""
    from core import instance
    try:
        d = json.loads((instance.DATA / "session_summaries.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as e:
        _emit({"err": f"会话摘要的记录读不出来：{e}"})
        return []
    out = []
    for sid, r in (d.get("sessions") or {}).items():
        s = r.get("summary") or {}
        if not s.get("at"):
            continue
        t = datetime.fromtimestamp(s["at"], timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        for w, key in (("s", "short"), ("l", "long")):
            if w in kinds and s.get(key):
                out.append((sid, json.dumps({"t": t, "w": w, "x": s[key]}, ensure_ascii=False).encode()))
    return out


# ---- 会话的概况（会话条件和每组抬头用）----
# 新建、最后一条、气泡数从正文索引现数（索引就在手里，数一遍很快）；工作目录、上下文、花费要读原文件或调用表，
# 记在 recall_index/meta.json 里：工作目录按会话编号记一次就够（不会变），上下文和花费按会话和子代理文件的大小记，大小变了才重算。
TS_W = re.compile(rb'^\{"t": "([^"]*)", "w": "([ua])"', re.M)
CWD = re.compile(rb'"cwd":"((?:[^"\\]|\\.)*)"')


def _load_meta(d):
    try:
        return json.loads((d / "meta.json").read_text())
    except (FileNotFoundError, ValueError):
        return {}


def _save_meta(d, m):
    tmp = d / f"meta.json.{os.getpid()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(m, f)
    os.replace(tmp, d / "meta.json")   # 两个搜索同时写，后写的为准；丢的只是缓存，下次重算


def _counts(data):
    """正文索引里一个会话的 (第一条气泡的时刻, 最后一条的时刻, 气泡总数, 其中用户说的条数, 第一句用户的话在哪一行开头, 最后一条在哪一行开头)；
    摘要不算。行开头是字节位置，没有是 -1（ls 要第一句和最后一句，只解析这两行）"""
    first = last = ""
    n = nu = 0
    fu = end = -1
    for m in TS_W.finditer(data):
        t = m.group(1).decode()
        first = first or t
        last = t
        n += 1
        if m.group(2) == b"u":
            nu += 1
            if fu < 0:
                fu = m.start()
        end = m.start()
    return first, last, n, nu, fu, end


def _counts_of(sid, rec, data, meta):
    """_counts，按会话缓存在概况缓存里（cnt：[索引是哪一份 ino, 数到哪 blen, 那之前 256 字节的校验, _counts 的六项]）。
    正文索引只往后追加（_index_one），下次只数追加的那截；索引重建过（换了 ino，或者数到的地方前面变了）就从头数。
    会话多时 ls 每次要数几千个会话，全量从头数耗时较长"""
    m = meta.setdefault(sid, {})
    c = m.get("cnt")
    if c and c[0] == rec["ino"] and c[1] <= len(data) and c[2] == zlib.crc32(data[max(0, c[1] - 256):c[1]]):
        base = c[1]
        first, last, n, nu, fu, end = c[3:]
        if base < len(data):
            tf, tl, tn, tnu, tfu, tend = _counts(data[base:])
            first, last, n, nu = first or tf, tl or last, n + tn, nu + tnu
            fu = fu if fu >= 0 else (base + tfu if tfu >= 0 else -1)
            end = base + tend if tend >= 0 else end
    else:
        first, last, n, nu, fu, end = _counts(data)
    b = len(data)
    m["cnt"] = [rec["ino"], b, zlib.crc32(data[max(0, b - 256):b]), first, last, n, nu, fu, end]
    return first, last, n, nu, fu, end


def _counts_in(sid, rec, f, meta):
    """同 _counts_of，只是不把正文索引整份读进来：缓存对得上时只读校验用的 256 字节和追加的那截，对不上才整份读、交给 _counts_of。
    f 是打开的正文索引。返回 (_counts 的六项, 读到的长度, 整份正文或 None)；长度和 f.read(rec["blen"]) 读到的一样。
    磁盘负载高时，每个会话整份读一遍会让 ls 超过子进程时限"""
    size = min(rec["blen"], os.fstat(f.fileno()).st_size)
    c = (meta.get(sid) or {}).get("cnt")
    if c and c[0] == rec["ino"] and c[1] <= size:
        s = max(0, c[1] - 256)
        f.seek(s)
        part = f.read(size - s)
        if len(part) == size - s and c[2] == zlib.crc32(part[:c[1] - s]):
            base = c[1]
            first, last, n, nu, fu, end = c[3:]
            if base < size:
                tf, tl, tn, tnu, tfu, tend = _counts(part[base - s:])
                first, last, n, nu = first or tf, tl or last, n + tn, nu + tnu
                fu = fu if fu >= 0 else (base + tfu if tfu >= 0 else -1)
                end = base + tend if tend >= 0 else end
            meta[sid]["cnt"] = [rec["ino"], size, zlib.crc32(part[max(0, size - 256) - s:]), first, last, n, nu, fu, end]
            return (first, last, n, nu, fu, end), size, None
    f.seek(0)
    data = f.read(rec["blen"])
    return _counts_of(sid, rec, data, meta), len(data), data


def _row_in(f, off, size):
    """同 _row_at(f 的前 size 个字节, off)，只读那一行"""
    f.seek(off)
    raw = f.readline()[:size - off]
    r = json.loads(raw[:-1] if raw.endswith(b"\n") else raw)
    return r["w"], r["x"]


def _row_at(data, off):
    """索引里从 off 开始的那一行（_counts 给的位置）：(u/a, 文字)"""
    e = data.find(b"\n", off)
    r = json.loads(data[off:e if e >= 0 else len(data)])
    return r["w"], r["x"]


def _cwd(p, sid, meta):
    """会话的工作目录：会话记录前面几行里的 cwd。原文件已删、读不到是 None（显示成不知道，不当成空）"""
    m = meta.setdefault(sid, {})
    if "cwd" in m:
        return m["cwd"]
    try:
        with p.open("rb") as f:
            hit = CWD.search(f.read(256 << 10))
    except (OSError, AttributeError):
        return None
    m["cwd"] = json.loads(b'"' + hit.group(1) + b'"') if hit else ""
    return m["cwd"]


_calls_ready = False


def _money(p, sid, meta, snap):
    """(上下文 token 数, 花费元)：上下文是主会话最后一次调用的输入、缓存写入、缓存命中之和；
    花费是这个会话名下的全部调用（含子代理，users.own_calls，和标签页上的总消耗同一份）按收钱单价算的，没扣预定付掉的部分。
    调用表先读查看器存下的（数据目录 calls_cache，只读不写），对不上就从会话记录读。算不出来是 (None, None)"""
    global _calls_ready
    from core import calls
    if p is None or isinstance(p, str):
        return None, None
    m = meta.setdefault(sid, {})
    try:
        sizes = [s for _, s in calls.file_sizes(p, snap)]
        if m.get("sizes") == sizes and "yuan" in m and "last" in m:   # 没有 last 的是冷热上线以前记的，重算一次
            return m["ctx"], m["yuan"]
        if not _calls_ready:   # 只借用查看器存下的调用表，不开存盘线程；版本算法和 calls.enable_disk 一样，对不上就当没存
            from core import instance
            from core import peak
            with open(calls.__file__, "rb") as a, open(peak.__file__, "rb") as b:
                calls.VERSION = calls._digest(a.read() + b.read())
            calls._disk_dir = str(instance.DATA / "calls_cache")
            _calls_ready = True
        from core import rates
        from ledger import reserve
        from ledger import users
        table = rates.load(price=True)
        yuan = sum(rates.cost(table, c) for c in users.own_calls(p).values()) * reserve.FEN / 100
        mine = calls.file_calls(p)
        lastc = (reserve.latest_call(dict(mine)) or (None, None))[1]
        ctx = sum(lastc["use"].get(k, 0) for k in ("in", "cw", "cr")) if lastc else 0
        # 冷热要的最后一次调用（heat.judge 的 last，不含会变的号）：和 server.heat_last、预测拦截取的是同一次，时效由 heat.judge 按同一条规矩算
        last = lastc and {"ts": lastc["ts"], "use": lastc["use"], "model": lastc.get("model") or ""}
        # 之后压缩过上下文：上下文按压缩后的算，冷热也按它算（reserve.compact_after，同 server.heat_last）
        if lastc and lastc["ts"] and (cp := reserve.compact_after(p, dict(mine), reserve.api_calls.stamp(lastc["ts"]))):
            ctx = cp[1] + cp[2]
            last["compact"] = list(cp)
    except Exception as e:   # 单价表、调用表哪里出错都要说出来，不当成零
        _emit({"err": f"会话 {sid[:8]} 的上下文和花费没算成：{type(e).__name__}: {e}"})
        return None, None
    m.update(sizes=sizes, ctx=ctx, yuan=round(yuan, 4), last=last)
    return ctx, m["yuan"]


_heat_snap = False   # 查看器存下的冷热快照（heat.load），一次搜索只读一次；False 是还没读
_chosen = None       # 各会话在网页上选的号（数据目录 session_accounts.json，按 _tab_id 记），一次搜索只读一次


def _heat(p, sid, meta):
    """抬头里的冷热（heat.judge 的结果）：查看器最近一小时算过的（快照里有，含号够不够）用它，按现在的时刻把过了时效的变冷；
    快照里没有（更早动过的，或者查看器没在算）就按最后一次调用只看时效和现在选的号。算不出来是 None"""
    global _heat_snap, _chosen
    from convo import heat
    from core import instance
    if _heat_snap is False:
        _heat_snap = heat.load(instance.DATA)
    now = time.time()
    if _heat_snap and (h := _heat_snap["sessions"].get(sid)) and "err" not in h:
        return heat.aged(h, now)
    m = meta.get(sid) or {}
    if "last" not in m or p is None or isinstance(p, str):   # 上下文和花费没算出来、原文件已删
        return None
    if (last := m["last"]) is None:   # 还没调用过
        return heat.judge(None, None, now)
    if _chosen is None:
        try:
            _chosen = json.loads((instance.DATA / "session_accounts.json").read_text())
        except FileNotFoundError:
            _chosen = {}
        except (OSError, ValueError) as e:   # 读不出来不当成没选：不比号，只看时效
            _emit({"err": f"各会话选的号读不出来，冷热只看缓存时效：{e}"})
            _chosen = {}
    try:
        end = datetime.fromisoformat(last["ts"].replace("Z", "+00:00")).timestamp()
        return heat.judge({**last, "end": end, "account": None}, _chosen.get(_tab_id(p)), now)
    except Exception as e:   # 单价表出错之类：抬头里写估不出来，不当成冷或热
        _emit({"err": f"会话 {sid[:8]} 的冷热没算成：{type(e).__name__}: {e}"})
        return {"err": True}


def _snippet(t, word, width=100):
    i = t.find(word)
    s = max(0, i - 30)
    e = min(len(t), max(s + width, i + len(word)))
    return _cut_mark(t, s, e)


def _cut_mark(t, s, e):
    """t[s:e]，前后被截掉的地方写明截了多少字：和抽样报总数一样，看的人知道自己只看了一部分，要不要 --cut 0 看全文"""
    return (f"（前面还有 {s} 字）…" if s else "") + t[s:e] + (f"…（后面还有 {len(t) - e} 字）" if e < len(t) else "")


def _text(x, word, cut):
    """一条气泡要显示的文字：cut 为 0 给全文；给了词是命中处前后约 cut 字，没给词是开头 cut 字。
    先把空白压成一个空格再截，报的剩余字数和看到的字数是同一种数法"""
    t = " ".join(x.split())
    if cut == 0:
        return t
    if word:
        return _snippet(t, word, cut)
    return _cut_mark(t, 0, min(cut, len(t)))


def here_run(inst, a):
    """在这个实例的正文索引里筛会话、抓气泡，先把新增的部分补进索引。
    grep：发回符合条件的总数、每个会话的条数和切片前的条数，和从中随机抽的至多 -n 条；抽出来的保持随机顺序发回，父进程才能按各份的条数均匀合并。
    ls：发回过了条件的全部会话，每个一行（row），全部会话的切片和限量要等各实例合起来、按最后活跃排好以后由父进程做；
    概况里贵的几样（上下文、花费、冷热、工作目录）只给切完以后可能留下的那些算（_could_stay）。"""
    global _CHILD
    _CHILD = True
    extra_time = TIMEOUTS[a.timeout] - CHILD_LIMIT
    ls = a.cmd == "ls"
    _ledger_load(_index_dir(), probe=not ls)
    word = a.word
    sess = _prefixes(a.sess)
    files = list(_all_mains())
    if sess:   # 只看这几个会话就只补它们的索引：补全站时它们要和几千个会话一起排队，6.5 秒里不一定轮得到，结果就缺了最新的话
        files = [f for f in files if f[1].startswith(sess)]
    if a.only:   # ccrecall 来的普通用户：只看归属于他的会话，补索引也只补他的，别人的会话连条数、路径都不出现
        files = [f for f in files if _owner_of(f[1]) == a.only]
    st, pending = _update_index(inst, files, START + 6.5 + extra_time)
    d = _index_dir()
    # 原文件已经不在的会话（Claude Code 按 cleanupPeriodDays 把超过 30 天的会话记录删了）：
    # 索引里的正文还在，照样搜。按会话编号认，同一个会话换了位置的不重复算；修改时间当成无穷大，--from 不会把它筛掉
    have = {f[1] for f in files}
    for path, rec in st.items():
        sid = rec.get("sid")
        if sid and sid not in have and not (_owners().get(sid) or {}).get("workflow") \
                and not (a.only and _owner_of(sid) != a.only):
            files.append((None, sid, path, 0, float("inf"), None))
            have.add(sid)
    key = json.dumps(word, ensure_ascii=False)[1:-1].encode() if word else b""   # 索引里文字按 JSON 存，词也照样转义了再按字节找
    lo, hi = _span(a)
    lo_s, hi_s = _iso(lo), _iso(hi)
    want = _kinds(a)
    cond = _conds(a)
    meta = _load_meta(d)
    n_meta = len(json.dumps(meta))
    saved = [time.time()]

    def tick():
        """概况缓存跑的过程中每隔几秒写一次盘（同补索引的 _save_state）：子进程过了时限被掐掉也不白算。
        没写成不在这里报，最后那次照旧写、写不成照旧报"""
        nonlocal n_meta
        if time.time() - saved[0] <= 3:
            return
        saved[0] = time.time()
        n = len(json.dumps(meta))
        if n != n_meta:
            try:
                _save_meta(d, meta)
                n_meta = n
            except OSError:
                pass

    info = {}   # 会话编号 → 概况（新建、最后、气泡数、工作目录、上下文、花费），只给最后抽到的会话发回去
    where = {}   # 会话编号 → 原文件（原文件已删的是索引里记的路径字符串）
    found, per, before = [], {}, {}   # before：grep 每个会话切片以前符合条件的气泡条数（翻页提示用）
    kept = []   # ls：过了会话条件的会话
    slices = _slices(a)
    tag_of = _session_tags()   # 标签按会话文件路径的编号记（server.tab_id），网页上打的那份；读不出来是 None
    want_tags, drop_tags = _tag_set(a.tag), _tag_set(a.not_tag)
    by_tag = bool(want_tags or a.untagged or drop_tags)
    # 归档（另一处做的「删除会话」改成的归档，数据目录 session_archived.json，键是会话编号）：默认不含，--archived 全要，--only-archived 只要归档的
    arch = _archived() if a.only_archived or not a.archived else {}
    side = _Side()

    def tag_ok(p):
        """标签条件：--tag 的几个标签和 --untagged（没打标签）之间是「或」，都没给就不限；--not-tag 带其中任何一个就剔掉"""
        have = set(tag_of.get(_tab_id(p), ()))
        if (want_tags or a.untagged) and not (want_tags & have or (a.untagged and not have)):
            return False
        return not drop_tags & have

    rows_at = {}   # ls：会话编号 → (第一句用户的话在哪一行开头, 最后一条在哪一行开头, 读到的长度)，只给切完以后留下的会话去读这两行

    def session_ok(sid, p, f):
        """会话条件：新建、最后一条、气泡数、用户说的条数、工作目录。上下文和花费贵，等有了命中再看（money_ok）。
        返回 (符不符合, 整份正文或 None)：概况缓存对得上时不读整份（_counts_in）"""
        (first, last, n, nu, fu, end), size, data = _counts_in(sid, st[str(p)], f, meta)
        info[sid] = {"born": first, "last": last, "n": n, "nu": nu}
        if ls:   # 没有摘要时 ls 写第一句用户的话和最后一句话；有没有摘要等清点完再看，这里先记下位置
            rows_at[sid] = (fu, end, size)
        if (cond["born_lo"] and first < cond["born_lo"]) or (cond["born_hi"] and first >= cond["born_hi"]) \
                or (cond["last_lo"] and last < cond["last_lo"]) or (cond["last_hi"] and last >= cond["last_hi"]) \
                or (a.min_bubbles and n < a.min_bubbles) or (a.max_bubbles is not None and n > a.max_bubbles) \
                or (a.min_user and nu < a.min_user):
            return False, data
        if a.cwd:
            c = _cwd(p, sid, meta)
            if c is None or a.cwd not in c:   # 读不到工作目录的会话判断不了，不算符合（总数前面会报有几个）
                skipped["cwd"] += c is None
                return False, data
        return True, data

    skipped = {"cwd": 0, "money": 0, "tags": 0, "archived": 0}
    for root, sid, p, size, mtime, env in files:
        tick()
        rec = st.get(str(p))
        if not rec or not rec["blen"] or (sess and not sid.startswith(sess)):
            continue
        if (lo or cond["last_lo"]) and mtime < max(x.timestamp() for x in (lo, cond["last_lo_t"]) if x):
            continue   # 起点之前就没再动过的会话，里面不会有更晚的气泡
        if a.who and (_owner_of(sid) or "") != a.who:
            continue
        if by_tag:
            if tag_of is None:   # 标签记录读不出来，哪个会话都判断不了（尤其不能把谁都当成没打标签），不算符合，总数前面报有几个
                skipped["tags"] += 1
                continue
            if not tag_ok(p):
                continue
        if a.only_archived or not a.archived:
            if arch is None:   # 归档记录读不出来：分不出哪些归档了，不当成都没归档，不算符合，总数前面报有几个
                skipped["archived"] += 1
                continue
            if (sid in arch) != bool(a.only_archived):
                continue
        with open(_body_file(d, p), "rb") as f:
            where[sid] = p
            ok, data = session_ok(sid, p, f)
            info[sid]["bad"] = not ok   # 摘要那一段要用，不再读一遍正文
            if not ok:
                continue
            if ls:
                kept.append(sid)
                continue
            if data is None:   # 先用概况缓存筛过会话条件，过了的 grep 才整份读
                f.seek(0)
                data = f.read(rec["blen"])   # 只认状态里记着的长度，别的搜索正在写的那截不算
        if key and key not in data:
            continue
        sel = []
        for raw in data.splitlines():
            if key and key not in raw:
                continue
            m = HEAD.match(raw)
            if not m:
                continue
            t, w = m.group(1).decode(), m.group(2).decode()
            if w not in want or (lo_s and t < lo_s) or (hi_s and t >= hi_s):
                continue
            if a.human and w == "u":   # 只要人说的：查看器、CLI 塞进来的整条不要，开头带了查看器标签段的只留后面的话（_human）
                x = json.loads(raw)["x"]
                h = _human(x)
                if not h or (word and word not in h):
                    continue
                if h != x:
                    raw = json.dumps({"t": t, "w": w, "x": h}, ensure_ascii=False).encode()
            elif word and word not in json.loads(raw)["x"]:   # 按字节找到的也可能落在时间或转义里，对着原文再核一遍
                continue
            sel.append(raw)
        # 切片（--slice、--head、--tail）在筛完类别、时间和词以后切，每个会话各切各的（-u --tail 2 就是用户最后说的两句）
        before[sid] = len(sel)
        sel = [sel[i] for i in _pick(len(sel), slices)]
        if a.per and len(sel) > a.per:   # 每个会话最多给几条：在这个会话的气泡里均匀抽，不让大会话占满名额
            sel = [sel[i] for i in sorted(random.sample(range(len(sel)), a.per))]
        for raw in sel:
            found.append((sid, raw))
            per[sid] = per.get(sid, 0) + 1
    # 每个会话最新的摘要也算气泡；要哪类由 -s、--long-summary 定，和 -u、-a 是「或」
    if want & {"s", "l"}:
        for sid, raw in _summary_rows(want):
            e = json.loads(raw)
            if sid not in where or (lo_s and e["t"] < lo_s) or (hi_s and e["t"] >= hi_s) or (word and word not in e["x"]):
                continue   # 不在 where 里的是没过编号、会话归属的用户、时间这些前置条件的
            if info[sid]["bad"]:
                continue
            found.append((sid, raw))
            per[sid] = per.get(sid, 0) + 1
    # 上下文、花费：只给有命中的会话（ls 是过了别的条件的会话）算，算到时限为止；没算出来的会话判断不了，不算符合，总数前面报有几个
    if cond["money"]:
        keep = set()
        if _ledger:   # 要按上下文、花费筛就得等账本导入完，等到时限为止；这个实例判成慢、没导的就都判断不了
            _LEDGER.wait(max(0, START + 8.5 + extra_time - time.time()))
        for sid in (kept if ls else per):
            tick()
            if time.time() > START + 8.5 + extra_time or not _LEDGER.is_set():
                skipped["money"] += 1
                continue
            ctx, yuan = _money(where.get(sid), sid, meta, SNAP)
            if ctx is None:
                skipped["money"] += 1
                continue
            if (a.min_ctx is not None and ctx < a.min_ctx * 1000) or (a.max_ctx is not None and ctx > a.max_ctx * 1000) \
                    or (a.min_cost is not None and yuan < a.min_cost) or (a.max_cost is not None and yuan > a.max_cost):
                continue
            keep.add(sid)
        found = [x for x in found if x[0] in keep]
        per = {s: c for s, c in per.items() if s in keep}
        kept = [s for s in kept if s in keep]

    def card(sid):
        """一个会话的概况：grep 每组的抬头、ls 的一行都用它。贵的几样算到时限为止，过了时限的写明这次没来得及算"""
        m = dict(info.get(sid) or {})
        m.pop("bad", None)
        p = where.get(sid)
        m["gone"] = isinstance(p, str)
        m["tags"] = (tag_of or {}).get(_tab_id(p), [])
        rec = st.get(str(p)) or {}
        m.update(side.of(sid, _owner_of(sid), rec.get("title") if rec.get("tv") else None))
        if arch:
            m["archived"] = sid in arch
        if time.time() > START + 9 + extra_time or not _LEDGER.is_set():   # 账本还没在后台导入完也是没来得及（_ledger_load）
            m["late"] = True
            return m
        m["cwd"] = _cwd(p, sid, meta)
        m["ctx"], m["yuan"] = _money(p, sid, meta, SNAP)
        if m["ctx"] is not None:
            m["heat"] = _heat(p, sid, meta)
        return m

    head = {"inst": inst, "pending": pending, "skipped": skipped, **side.notes()}
    cut = a.cut if a.cut is not None else (100 if word or ls else 200)
    if ls:
        # 全部会话的切片要等各实例合起来再切；这里按同样的排法排好，只给切完以后可能留下的发全概况，其余只发排序用的时刻
        kept.sort(key=lambda s: info[s]["last"], reverse=True)
        stay = _could_stay(kept, slices)
        summ = {sid: json.loads(raw)["x"] for sid, raw in _summary_rows({"s"})}
        _emit({**head, "count": len(kept)})
        for sid in kept:
            if sid not in stay:
                _emit({"inst": inst, "row": sid, "last": info[sid]["last"], "far": True})
                continue
            m = card(sid)
            tick()
            if summ.get(sid):   # 有短摘要写摘要，没有的写第一句用户的话和最后一句话
                m["summary"] = " ".join(summ[sid].split())
            else:
                fu, last_at, size = rows_at[sid]   # 只解析这两行
                first = end = None
                if fu >= 0 or last_at >= 0:
                    with open(_body_file(d, where[sid]), "rb") as f:
                        first = _row_in(f, fu, size)[1] if fu >= 0 else None
                        end = _row_in(f, last_at, size) if last_at >= 0 else None
                m["first"] = first and _text(first, "", cut)
                m["end"] = end and ({"a": "助手", "u": "用户"}[end[0]], _text(end[1], "", cut))
            _emit({"inst": inst, "row": sid, "owner": _owner_of(sid), **m})
    else:
        _emit({**head, "count": len(found), "per": per, "before": before})
        picked = random.sample(found, min(len(found), a.n or 80))
        for sid, raw in picked:
            e = json.loads(raw)
            _emit({"inst": inst, "ts": e["t"], "sid": sid, "owner": _owner_of(sid),
                   "who": {"a": "助手", "u": "用户", "s": "摘要", "l": "长摘要"}[e["w"]], "text": _text(e["x"], word, cut)})
        # 抽到的会话各发一行概况，父进程写进每组的抬头。上下文、花费算到时限为止，没算出来的抬头上写明
        for sid in {s for s, _ in picked}:
            _emit({"inst": inst, "meta": sid, **card(sid)})
            tick()
    if len(json.dumps(meta)) != n_meta:
        try:
            _save_meta(d, meta)
        except OSError as e:
            _emit({"err": f"会话概况的缓存没写成（不影响这次结果）：{e}"})


def _conds(a):
    """会话条件里的时刻换成和索引一样的 UTC 串；money 为真时要算上下文或花费"""
    out = {"money": any(x is not None for x in (a.min_ctx, a.max_ctx, a.min_cost, a.max_cost))}
    for name, s, end in (("born_lo", a.born_from, False), ("born_hi", a.born_to, True),
                         ("last_lo", a.last_from, False), ("last_hi", a.last_to, True)):
        t = _when(s, end) if s else None
        out[name] = _iso(t)
        out[name + "_t"] = t
    return out


def _kinds(a):
    """要哪几类气泡：u 用户、a 助手、s 短摘要、l 长摘要。写了几类就是这几类的「或」，一类都没写是 u、a、s（长摘要太长，要明说才给）"""
    got = {w for w, on in (("u", a.user), ("a", a.assistant), ("s", a.summary), ("l", a.long_summary)) if on}
    return got or {"u", "a", "s"}


def _prefixes(s):
    """--sess 的值拆成编号开头的元组（逗号、中文逗号、空白都算分隔），没给是空元组；str.startswith 直接认元组"""
    return tuple(x for x in re.split(r"[,，\s]+", s or "") if x)


# ---- 切片：先筛、再切、最后限量，ls 和 grep 是同一份 ----
SLICE = re.compile(r"^\s*([+-]?\d+)?\s*(:)?\s*([+-]?\d+)?\s*$")


def _slice_of(s):
    """--slice 的一段，Python 的写法：a:b（不含 b，负数从末尾数，省掉的是一直到头），单个下标只取那一个。
    返回 (start, stop, 用没用负数)，用没用负数决定翻页提示照哪种写法写；看不懂抛 ValueError"""
    m = SLICE.match(s or "")
    if not m or not (m.group(1) or m.group(2)):
        raise ValueError(f"--slice {s or '后面没给值'}，看不懂：写成 a:b（比如 -80:-40、:20、100:）或者单个下标（0、-1），不带步长")
    a, b = (int(x) if x else None for x in (m.group(1), m.group(3)))
    if not m.group(2):   # 单个下标
        return a, (a + 1 or None), a < 0
    return a, b, any(x is not None and x < 0 for x in (a, b))


def _slices(a):
    """--slice（可以写好几次）和它的简写 --head N（:N）、--tail N（-N:）合成一串；好几段取的是合起来，一段都没有是不切"""
    return [_slice_of(s) for s in a.slice] + ([(None, a.head, False)] if a.head else []) \
        + ([(-a.tail, None, True)] if a.tail else [])


def _norm(sl, n):
    """一段切片落在 n 个里的 [s, e)，和 Python 切片一样越界就截到头"""
    s, e, _ = slice(sl[0], sl[1]).indices(n)
    return s, max(s, e)


def _pick(n, slices):
    """n 个里切下来的那些下标，按原来的先后；不切就是全部"""
    if not slices:
        return range(n)
    return sorted(set().union(*(range(*_norm(sl, n)) for sl in slices)))


def _could_stay(rows, slices):
    """ls 在一个实例里：rows 已经照全部会话同样的排法排好，各实例合起来再切以后能留下的，一定在这里面。
    合起来以后一个会话离开头、离末尾都只会更远（前后多了别的实例的会话）：从头数的（a:b 都不是负数）只要本地前 b 个，
    从末尾数起的（a 是负数）只要本地末尾 -a 个，别的写法整份都要"""
    if not slices:
        return set(rows)
    out = set()
    for start, stop, _ in slices:
        if (start is None or start >= 0) and stop is not None and stop >= 0:
            out.update(rows[:stop])
        elif start is not None and start < 0:
            out.update(rows[start:])
        else:
            return set(rows)
    return out


def _fmt(s, e, n, neg):
    """[s, e) 写回切片：用户用负数写的照负数写（-80:-40），否则照正数；到头的那一边省掉"""
    if neg:
        return f"{'' if s == 0 else s - n}:{'' if e >= n else e - n}"
    return f"{s or ''}:{'' if e >= n else e}"


def _page_note(n, slices, unit, newest_first):
    """输出末尾那一句：一共几条、这是哪一段、前后一页的切片怎么写。newest_first：组里从新到旧排（ls），否则从旧到新（grep）"""
    if not slices:
        return f"一共 {n} {unit}，没有切片，全都算上了"
    if len(slices) > 1:
        return f"一共 {n} {unit}，几段切片合起来取了 {len(_pick(n, slices))} {unit}"
    s, e = _norm(slices[0], n)
    neg = slices[0][2]
    out = f"一共 {n} {unit}，这是 [{_fmt(s, e, n, neg)}]" + (f"（第 {s + 1} 到第 {e} {unit}）" if e > s else "（这一段是空的）")
    w = max(e - s, 1)
    before, after = ("更新的一页", "更早的一页") if newest_first else ("更早的一页", "更晚的一页")
    pages = []
    if 0 < s <= n:
        pages.append(f"{before} --slice {_fmt(max(0, s - w), s, n, neg)}")
    if e < n:
        pages.append(f"{after} --slice {_fmt(e, min(n, e + w), n, neg)}")
    return out + ("，" + "，".join(pages) if pages else "，前后都没有了")


def _limit(items, n):
    """限量：超过 n 个就在里面均匀随机抽 n 个、保持原来的先后，没超过原样全给。返回 (留下的, 抽没抽)"""
    if len(items) <= n:
        return items, False
    return [items[i] for i in sorted(random.sample(range(len(items)), n))], True


def _archived():
    """数据目录里的 session_archived.json（键是会话编号，归档那边写）：没有这个文件就是没有归档的会话；
    读不出来要说出来、返回 None，不当成没有（不然归档的会话会混进默认结果）"""
    from core import instance
    try:
        d = json.loads((instance.DATA / "session_archived.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        _emit({"err": f"归档记录 session_archived.json 读不出来，分不出哪些会话归档了：{e}"})
        return None
    if not isinstance(d, dict):
        _emit({"err": "归档记录 session_archived.json 不是「会话编号 → 记录」的样子，分不出哪些会话归档了"})
        return None
    return d


class _Side:
    """侧边栏上看得到的几样（ls 的一行、grep 每组的抬头）：名字、是不是分身或子会话、谁开的、在跑还是闲着、有没有未读。
    各读一次查看器写在数据目录里的文件；读不出来的那一项写明拿不到，不当成没有"""
    WHAT = {"parents": "分身和子会话的记录", "names": "待写的名字", "seen": "未读的记录", "live": "在跑的记录"}

    def __init__(self):
        from core import instance
        self.err = {}
        self.parents = self._load(instance.DATA / "session_parents.json", "parents")
        names = self._load(instance.DATA / "session_names.json", "names")
        # AI 刚起、等这一轮结束才写进记录的名字（naming.py 的 pending），网页上已经显示它了
        self.pending = {s: r["name"] for s, r in ((names or {}).get("pending") or {}).items() if isinstance(r, dict) and r.get("name")}
        self.seen = self._load(instance.DATA / "side_seen.json", "seen")
        # 在跑：查看器后台循环写的 session_live.json（server.note_live），变了就写、没变每分钟也重写一次；
        # 没有这份（查看器还是旧版本）或者太久没重写（查看器没在跑）就拿不到
        live = self._load(instance.DATA / "session_live.json", "live", missing=None)
        self.live = None
        if live is not None:
            age = time.time() - (live.get("ts") or 0)
            if age > LIVE_STALE:
                self.err["live"] = f"查看器 {round(age / 60)} 分钟没报过哪些会话在跑了，多半没在运行"
            else:
                self.live = live.get("states") or {}
        elif "live" not in self.err:
            self.err["live"] = "查看器还没记过哪些会话在跑（它重启到新版本以后才有）"

    def _load(self, path, k, missing=dict):
        try:
            d = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return missing() if missing else None
        except (OSError, ValueError) as e:
            self.err[k] = f"{self.WHAT[k]}读不出来：{e}"
            return None
        if not isinstance(d, dict):
            self.err[k] = f"{self.WHAT[k]}不是该有的样子"
            return None
        return d

    def notes(self):
        """拿不到的几项，父进程在最前面各说一次"""
        tail = {"parents": "是不是分身、子会话拿不到", "names": "AI 刚起、还没写进记录的名字这次看不到",
                "seen": "有没有未读拿不到", "live": "在跑还是闲着拿不到"}
        return {"notes": [f"{v}，{tail[k]}" for k, v in self.err.items()]}

    def of(self, sid, owner, title):
        """title 是索引里记的最近的名字：空字符串是没有名字，None 是还没读到（老索引还没补完）"""
        name = self.pending.get(sid) or title
        out = {"name": name if name or title is None else ""}
        kid = None
        if self.parents is None:
            out["kid"] = "?"
        elif kid := (self.parents.get("children") or {}).get(sid):
            out["kid"] = {"parent": kid.get("parent") or "", "fork": bool(kid.get("fork"))}
        out["state"] = "?" if self.live is None else (self.live.get(sid) or "idle")
        if not kid:   # 分身和子会话的未读不写（它们的结果会汇报回父会话）
            if self.seen is None:
                out["unread"] = "?"
            else:
                done = (self.seen.get("done") or {}).get(sid)
                out["unread"] = bool(done and done > ((self.seen.get("seen") or {}).get(owner) or {}).get(sid, 0))
        return out


def _tag_set(vals):
    """--tag 可以写好几次、一次也可以用逗号（中文逗号）隔开好几个，合成一个集合；没给是空集合，就是不按标签筛。
    标签名里可以有空格（server.clean_tags 只去首尾空白），所以空白不算分隔"""
    return {x.strip() for v in vals or () for x in re.split(r"[,，]", v) if x.strip()}


def _tab_id(p):
    """会话文件在查看器里的编号，和 server.tab_id 同一种算法；标签就按它记。原文件已删的会话 p 是索引里记的路径字符串，算出来一样"""
    return hashlib.sha1(str(p).encode()).hexdigest()[:10] if p is not None else ""


def _session_tags():
    """这个实例数据目录里的 session_tags.json：编号 → 标签列表。没有这个文件就是谁都没打过标签；
    读不出来要说出来、返回 None，不当成没有（不然 --untagged 会把全部会话都当成没打标签）"""
    from core import instance
    try:
        return json.loads((instance.DATA / "session_tags.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        _emit({"err": f"会话标签的记录读不出来，按标签筛不了、抬头里也不写标签：{e}"})
        return None


def _local(ts):
    try:
        return datetime.fromisoformat(ts[:19] + "+00:00").astimezone().strftime("%m-%d %H:%M")
    except ValueError:
        return ts[:16]


TIMEOUTS = {"15s": 15, "1min": 60, "15min": 900}


def _timeout_seconds(argv):
    # 外层入口只认这一项，其余参数由 main 完整校验；别把 --to 当成 --timeout。
    p = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    p.add_argument("--timeout", "--timeou", "--timeo", "--time", "--tim", "--ti",
                   choices=TIMEOUTS, default="15s")
    a, _ = p.parse_known_args(argv)
    return TIMEOUTS[a.timeout]


def _timeout_notice(inst, seconds):
    return (f"！【回忆未完成】实例 {inst} 搜索超过 {seconds} 秒，本次未包含该实例的结果。"
            "这不是没有匹配内容，不得据此断言记录不存在。不要以相同时限连续重试。"
            "需要更长等待时，可显式指定 --timeout 1min 或 --timeout 15min（最长 15 分钟）；"
            "外层命令或工具的时限也须留足。若已用最长时限仍超时，应检查负载和服务状态，"
            "不要循环重试，也不要自行扫描原始会话文件。")


def run_child(inst, argv, local=False, limit=CHILD_LIMIT):
    """在那个实例的身份和数据目录下跑本脚本，收回 JSON 行；超时就当这份没搜到。
    local 为真（--single，查看器自己调的）是就以当前身份、当前数据目录搜，环境原样传下去"""
    me = [PY, os.path.abspath(__file__), *argv, "--here", inst]
    try:
        if not local and _priv is not None:   # 别的实例怎么跑由私有模块定（换身份、换数据目录）
            r = _priv.run(inst, me, limit)
        elif not local and INSTANCES[inst] is not None:   # 只搜本实例：照当前环境的 CC_VIEWER_DATA
            sys.exit(f"不支持搜别的实例：{inst}")
        else:
            r = subprocess.run(me, capture_output=True, text=True, timeout=limit, env=dict(os.environ))
    except subprocess.TimeoutExpired:
        print(_timeout_notice(inst, limit), file=sys.stderr)
        return []
    out, err = r.stdout, r.stderr
    got = []
    for line in out.replace("\r", "").splitlines():
        if line.startswith("{"):
            try:
                got.append(json.loads(line))
            except ValueError:
                pass
    if r.returncode != 0:
        tail = (err or out).replace("\r", "").strip()[-1500:]
        print(f"！读一部分会话时出错了（退出码 {r.returncode}）：\n{tail}", file=sys.stderr)
        got.append({"failed": r.returncode})   # 子进程出错就算没搜全，哪怕它已经发回了一部分
    return got


def _q(s):
    return "'" + str(s).replace("'", "'\\''") + "'"


# ---- 给查看器调的（ccrecall）----
HIDDEN = ("--here", "--single", "--only")


class Refused(Exception):
    """ccrecall 那边要看到的错（参数不对、超时、脚本出错）"""


def serve_request(argv, only):
    """会话里 ccrecall 的一次搜索（personas.handle 的 op=recall 在线程里调）：以查看器自己的身份、数据目录只搜这个实例，
    only 是网页账号名时只搜归属于他的会话（普通用户），None 是不限（查看器账号）。返回要打到标准输出上的字，不成立就抛 Refused。
    用户给的参数原样交给本脚本，隐藏参数放在最后（argparse 同一个参数以后写的为准）；看着像隐藏参数（含缩写）的先拒掉"""
    argv = [str(x) for x in argv]
    for x in argv:
        k = x.split("=", 1)[0]
        if len(k) >= 3 and k.startswith("--") and any(h.startswith(k) for h in HIDDEN):
            raise Refused(f"不认识的参数 {x}（ccrecall --help 看用法）")
    cmd = [PY, os.path.abspath(__file__), *argv, "--single", "here"] + (["--only", only] if only else [])
    try:
        limit = _timeout_seconds(argv) + 8
    except SystemExit:
        raise Refused("--timeout 只接受 15s、1min、15min") from None
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=limit, env={**os.environ, "RECALL_PROG": "ccrecall"})
    except subprocess.TimeoutExpired:
        raise Refused(_timeout_notice("当前实例（含启动和收尾）", limit)) from None
    if r.returncode != 0:
        raise Refused((r.stderr or r.stdout).strip() or f"出错了（退出码 {r.returncode}）")
    return r.stderr + r.stdout   # 标准错误里是「有一部分没搜到」这类提醒，放在最前面


def main():
    if len(sys.argv) > 1 and sys.argv[1] in GONE:
        sys.exit(f"{sys.argv[1]} 已经去掉了：列会话用 ls，看一个会话用 grep --sess <编号开头> --slice -40:，"
                 "按时间找用 grep --from … --to …，用法见 --help")
    # --slice -80:-40 分开写时，argparse 会把负号开头的值当成另一个选项、报缺值；先并成 --slice=-80:-40。
    # 子进程和 ccrecall 都拿并好的这份
    argv, it = [], iter(sys.argv[1:])
    for x in it:
        argv.append("--slice=" + next(it, "") if x == "--slice" else x)
    # 用法说明就是文件开头那段：--help 原先只有一串没解释的参数名，换了模型的 AI 看了也不知道怎么用
    # ccrecall 经查看器调时 RECALL_PROG 是 ccrecall，参数写错时的提示照它的名字说
    ap = argparse.ArgumentParser(prog=os.environ.get("RECALL_PROG") or None, description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--timeout", choices=TIMEOUTS, default="15s",
                    help="每个实例的搜索时限：默认 15s，可选 1min、15min；超时不要以相同时限连续重试")
    ap.add_argument("cmd", choices=["ls", "grep"], help="ls 列会话，grep 抓正文气泡")
    ap.add_argument("word", nargs="?", default="", help="要找的词，可以不给（只有 grep 用）")
    ap.add_argument("-n", type=int, default=None, help="最多给几条（默认 80），切完还多就在里面均匀随机抽")
    ap.add_argument("--slice", action="append", default=[], help="Python 切片 a:b 或单个下标，负数从末尾数；可以写好几次，取合起来的")
    ap.add_argument("--archived", action="store_true", help="连归档了的会话一起（默认不含）")
    ap.add_argument("--only-archived", action="store_true", help="只要归档了的会话")
    ap.add_argument("--who", default="", help="只要这个网页账号名的会话")
    ap.add_argument("--sess", default="", help="只要编号以它开头的会话，好几个用逗号隔开")
    ap.add_argument("--from", dest="since", default="", help="只要这个时刻以后说的（UTC+8，如 10-25 20:00）")
    ap.add_argument("--to", dest="until", default="", help="只要这个时刻以前说的（含那一分钟或那一天）")
    ap.add_argument("--days", type=float, default=None, help="只要最近几天说的")
    ap.add_argument("--head", type=int, default=None, help="--slice :N 的简写")
    ap.add_argument("--tail", type=int, default=None, help="--slice -N: 的简写")
    ap.add_argument("--per", type=int, default=None, help="每个会话最多给几条，多了在这个会话里均匀抽（摘要不占名额）")
    ap.add_argument("--cut", type=int, default=None, help="每条给多少字：给了词默认 100，没给词默认 200，0 是全文")
    # 会话条件：整个会话符合才要它的气泡
    ap.add_argument("--tag", action="append", default=[], help="带这个标签的会话；好几个用逗号隔开或者写好几次，之间是「或」")
    ap.add_argument("--untagged", action="store_true", help="没打标签的会话；和 --tag 之间是「或」")
    ap.add_argument("--not-tag", action="append", default=[], help="剔掉带这个标签的会话；好几个用逗号隔开或者写好几次，带其中任何一个就剔掉")
    ap.add_argument("--cwd", default="", help="工作目录里含这几个字的会话")
    ap.add_argument("--born-from", default="", help="新建（第一条气泡）在这个时刻以后的会话")
    ap.add_argument("--born-to", default="", help="新建在这个时刻以前的会话（含那一分钟或那一天）")
    ap.add_argument("--last-from", default="", help="最后一条气泡在这个时刻以后的会话")
    ap.add_argument("--last-to", default="", help="最后一条气泡在这个时刻以前的会话（含那一分钟或那一天）")
    ap.add_argument("--min-bubbles", type=int, default=None, help="正文气泡（用户和助手说的话）至少这么多条的会话")
    ap.add_argument("--max-bubbles", type=int, default=None, help="正文气泡至多这么多条的会话")
    ap.add_argument("--min-user", type=int, default=None, help="用户说的话至少这么多条的会话（筛掉测试会话）")
    ap.add_argument("--min-ctx", type=float, default=None, help="现在的上下文至少这么多 K token 的会话")
    ap.add_argument("--max-ctx", type=float, default=None, help="现在的上下文至多这么多 K token 的会话")
    ap.add_argument("--min-cost", type=float, default=None, help="一共花了至少这么多元的会话")
    ap.add_argument("--max-cost", type=float, default=None, help="一共花了至多这么多元的会话")
    # 气泡的类别：写了几类就要这几类的「或」，一类都不写是用户、助手和短摘要
    ap.add_argument("--user", "-u", action="store_true", help="要用户（人）说的话")
    ap.add_argument("--assistant", "-a", action="store_true", help="要助手说的话")
    ap.add_argument("--summary", "-s", action="store_true", help="要会话的 100 字短摘要")
    ap.add_argument("--long-summary", action="store_true", help="要会话的 1000 字长摘要")
    ap.add_argument("--human", action="store_true",
                    help="用户的话只要人亲口说的：查看器转进来的汇报、传话、通知、开场白和打断不要，开头带了查看器标签段的只留后面的话（默认不滤）")
    ap.add_argument("--here", default="", help=argparse.SUPPRESS)
    ap.add_argument("--single", default="", help=argparse.SUPPRESS)   # 只搜当前身份的这个实例（serve_request）
    ap.add_argument("--only", default="", help=argparse.SUPPRESS)     # 只搜归属于这个网页账号的会话（serve_request）
    a = ap.parse_args(argv)
    if a.here:
        here_run(a.here, a)
        # 后台导入账本的线程（_ledger_load）可能还没导完，照常退出要陪它跑完退出流程（atexit 里账本的 flush 等）；
        # 子进程该写的（索引、概况缓存）here_run 里都已经写完了，账本那边只读不写，所以直接退出
        if _ledger and not _LEDGER.is_set():
            _ledger_note(None)
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(0)
    ls = a.cmd == "ls"
    if ls:
        bad = [f for f, v in (("词", a.word), ("-u", a.user), ("-a", a.assistant), ("-s", a.summary), ("--long-summary", a.long_summary),
                              ("--from", a.since), ("--to", a.until), ("--days", a.days), ("--per", a.per), ("--human", a.human)) if v]
        if bad:
            sys.exit(f"ls 列的是会话，不认 {'、'.join(bad)}（抓气泡才用）：按时刻筛会话用 --last-from、--last-to、--born-from、--born-to，"
                     "在会话里搜词、读气泡用 grep --sess <编号开头>")
    else:
        if a.word and a.word.isascii() and len(a.word) < 2:
            sys.exit("英文至少两个字母，中文至少一个字")
        session_conds = (a.cwd, a.born_from, a.born_to, a.last_from, a.last_to, a.min_bubbles, a.max_bubbles, a.min_user,
                         a.min_ctx, a.max_ctx, a.min_cost, a.max_cost)
        if not (a.word or a.who or _prefixes(a.sess) or _tag_set(a.tag) or a.untagged or _tag_set(a.not_tag) or a.only_archived
                or a.since or a.until or a.days or a.user or a.assistant or a.human
                or a.summary or a.long_summary or any(x not in (None, "") for x in session_conds)):
            sys.exit("要给一个词，或者至少一个条件（气泡的类别、时刻，或者会话条件），用法见 --help；只想看有哪些会话用 ls")
    for flag, v in (("--head", a.head), ("--tail", a.tail), ("--per", a.per), ("-n", a.n)):
        if v is not None and v < 1:
            sys.exit(f"{flag} 要给正整数")
    try:
        slices = _slices(a)
    except ValueError as e:
        sys.exit(str(e))
    _span(a)   # 时刻写错了在这里就报，不去开子进程
    for flag, s in (("--born-from", a.born_from), ("--born-to", a.born_to), ("--last-from", a.last_from), ("--last-to", a.last_to)):
        if s and _when(s, False) is None:
            sys.exit(f"{flag} {s} 看不懂：写成 10-25、10-25 20:00 或 2026-10-25 20:00（UTC+8）")
    insts = [a.single] if a.single else list(INSTANCES)
    with ThreadPoolExecutor(max_workers=len(insts)) as ex:
        parts = list(ex.map(lambda inst: run_child(inst, argv, local=bool(a.single), limit=TIMEOUTS[a.timeout]), insts))
    limit = a.n or 80
    heads, shown, per, before, failed, busy, pending = [], [], {}, {}, False, False, 0
    metas, skipped, notes, lines = {}, {}, [], []
    for got in parts:
        rows, h, broken = [], None, False
        for e in got:
            if "failed" in e:
                broken = True
            elif "err" in e:
                print("！" + e["err"], file=sys.stderr)
                broken |= bool(e.get("lost"))
            elif "count" in e:
                h = e
                for k, v in (e.get("skipped") or {}).items():
                    skipped[k] = skipped.get(k, 0) + v
                notes += [x for x in e.get("notes") or () if x not in notes]
            elif "meta" in e:
                metas[e["meta"]] = e
            elif "row" in e:
                lines.append(e)
            else:
                rows.append(e)
        failed |= broken
        if h is None:
            failed = True
            continue
        heads.append(h)
        shown.append(rows)
        per.update(h.get("per") or {})
        before.update(h.get("before") or {})
        busy |= h["pending"] is None
        pending += h["pending"] or 0

    def warn():
        """没搜全、判断不了、拿不到的都放在最前面：调用的人常在后面接 head，放末尾会被截掉"""
        if failed:
            print("！有一部分会话这次没搜到：读取出错或超时了，原因见上面的报错")
        if busy:
            print("（另有一个搜索正在补索引，这次只搜了已经进索引的部分）")
        if pending:
            print(f"（还有 {pending} 个会话的新内容没进索引，这次没搜到它们；再搜一次会接着补）")
        if skipped.get("cwd"):
            print(f"（有 {skipped['cwd']} 个会话读不到工作目录（原文件已删），判断不了，这次没算进去）")
        if skipped.get("tags"):
            print(f"（标签记录读不出来，有 {skipped['tags']} 个会话按标签判断不了，这次没算进去）")
        if skipped.get("archived"):
            print(f"（归档记录读不出来，有 {skipped['archived']} 个会话判断不了归档了没有，这次没算进去；加 --archived 连归档的一起就不用判断）")
        if skipped.get("money"):
            print(f"（有 {skipped['money']} 个会话的上下文和花费这次没算出来，判断不了，没算进去；再搜一次会接着算）")
        for x in notes:
            print(f"（{x}）")

    def done():
        """没搜全（子进程出错、超时，有会话的新内容没进索引）就退出码 3：结果照样打出来，
        调用方靠退出码认出结果不全，避免把超时误当成「0 条」"""
        if failed or busy or pending:
            print("！这次没搜全（原因见最前面的提醒），退出码 3", file=sys.stderr)
            sys.exit(3)

    if ls:
        # 全部会话是一组：按最后一条气泡从新到旧排，切，超过 -n 再随机抽
        lines.sort(key=lambda r: r["last"], reverse=True)
        total = len(lines)
        idx = _pick(total, slices)
        chosen, sampled = _limit(list(idx), limit)
        print(f"符合条件的会话共 {total} 个，按最后一条气泡从新到旧排" + (f"，切片取了 {len(idx)} 个" if slices else "")
              + (f"；超过 -n {limit}，随机抽了 {len(chosen)} 个，再列一次换一批" if sampled else "") + "。")
        warn()
        names = {r["row"]: r.get("name") for r in lines if r.get("name")}
        if chosen:
            print("每行开头方括号里是它在全部会话里的位置（切片用的下标）：")
        for i in chosen:
            r = lines[i]
            tail = ""
            if r.get("summary"):
                tail = f" · 摘要：{r['summary']}"
            elif not r.get("far"):
                end = r.get("end")
                tail = (f" · 第一句用户的话：{r['first']}" if r.get("first") else " · 用户没说过话") \
                    + (f" · 最后一句（{end[0]}）：{end[1]}" if end else "")
            print(f"[{i}] {r['row'][:8]}（{r.get('owner') or '无主'}）{_brief(r, names)}{tail}")
        print("\n" + _page_note(total, slices, "个", True) + ("；" + (f"切完还有 {len(idx)} 个，" if slices else "")
                                                               + f"超过 -n {limit}，随机抽了 {len(chosen)} 个" if sampled else "") + "。")
        done()
        return
    total = sum(h["count"] for h in heads)
    # 在全部符合条件的气泡里均匀地抽：先在总数里不放回地抽 limit 个位置，数出每份落了几个，
    # 再从那份自己随机抽好的样本里按顺序取这么多（样本本身是均匀随机排的，取前几个仍然均匀）
    take = [0] * len(heads)
    ends = list(itertools.accumulate(h["count"] for h in heads))
    for i in random.sample(range(total), min(limit, total)):
        take[bisect.bisect_right(ends, i)] += 1
    picked = [e for k, rows in zip(take, shown) for e in rows[:k]]
    # 按会话分组、组里照旧按时间从旧到新；会话之间没有该排的先后，每次随机排
    groups = {}
    for e in sorted(picked, key=lambda e: e["ts"]):
        groups.setdefault(e["sid"], []).append(e)
    order = list(groups)
    random.shuffle(order)
    # 总数、气泡最多的会话和没搜全的提示都放在最前面：调用的人常在后面接 head，放末尾会被截掉
    sampled = total > len(picked)
    print((f"共命中 {total} 条" if a.word else f"符合条件的气泡共 {total} 条") + f"，在 {len(per)} 个会话里" +
          (f"（每个会话各切了一段）" if slices else "") +
          (f"；超过 -n {limit}，随机抽 {len(picked)} 条，再搜一次换一批" + ("" if slices else "；要按顺序一段段读，用 --slice 切")
           if sampled else "") + "。")
    if len(per) > 1:
        top = sorted(per.items(), key=lambda kv: -kv[1])[:10]
        print(("命中最多的会话：" if a.word else "气泡最多的会话：") + "  ".join(f"{s[:8]}（{c}）" for s, c in top))
    warn()
    if picked:
        print("按会话分组，会话的先后随机，组里按时间从旧到新：")
    names = {s: m.get("name") for s, m in metas.items() if m.get("name")}
    for sid in order:
        items = groups[sid]
        n = per.get(sid, len(items))
        print(f"\n== 会话 {sid[:8]}（{items[0]['owner'] or '无主'}）："
              + (f"{n} 条里抽到 {len(items)} 条" if n > len(items) else f"{len(items)} 条") + _brief(metas.get(sid), names) + " ==")
        for e in items:
            print(f"{_local(e['ts'])} {e['who']}：{e['text']}")
        if slices and sid in before:   # 每个会话各切各的：这一组切的是哪一段、前后一页怎么写（摘要不算在里面）
            print(f"（这个会话符合条件的气泡{_page_note(before[sid], slices, '条', False)}）")
    if picked:
        print(f"\n以上 {len(picked)} 条" + (f"，是从符合条件的 {total} 条里随机抽的（超过了 -n {limit}）" if sampled else "，符合条件的全在这里") + "。")
    done()


def _brief(m, names=None):
    """会话概况（grep 每组的抬头、ls 的一行）：名字、分身还是子会话、在跑还是闲着、未读、新建和最后一条、气泡数、上下文、花费、冷热、工作目录、标签。
    算不出来、拿不到的写明，不省掉。names 是这次见到的会话的名字，写开它的父会话时用"""
    if not m:
        return ""
    out = []
    if m.get("name"):
        out.append(f"名字「{m['name']}」")
    elif "name" in m and m["name"] is None:
        out.append("名字还没读到（再搜一次会接着读）")
    kid = m.get("kid")
    if kid == "?":
        out.append("是不是分身、子会话拿不到")
    elif kid:
        pn = (names or {}).get(kid["parent"])
        out.append(f"{'分身' if kid['fork'] else '子会话'}，{kid['parent'][:8]}{f'「{pn}」' if pn else ''} 开的")
    if "state" in m:
        s = {"?": "在跑还是闲着拿不到", "run": "在跑", "limit": "停在额度上", "error": "上一轮出错停下", "idle": "闲着"}.get(m["state"], m["state"])
        u = m.get("unread")
        out.append(s + ("，有用户没看过的新回复" if u is True else "，未读拿不到" if u == "?" else ""))
    if m.get("archived"):
        out.append("已归档")
    if m.get("born"):
        out.append(f"新建 {_local(m['born'])}，最后 {_local(m['last'])}")
    if "n" in m:
        out.append(f"气泡 {m['n']} 条（用户 {m['nu']}）")
    if m.get("late"):
        out.append("上下文、花费、冷热、工作目录这次没来得及算（再搜一次会接着算）")
    elif m.get("ctx") is not None:
        out.append(f"上下文 {round(m['ctx'] / 1000)}K，花费 {m['yuan']:.2f} 元")
        from convo import heat
        out.append(heat.line(m.get("heat")))
    elif m.get("gone"):
        out.append("原文件已删，上下文和花费算不了")
    else:
        out.append("上下文和花费这次没算出来")
    cwd = m.get("cwd")
    if not m.get("late"):
        out.append(f"工作目录 {cwd}" if cwd else "工作目录不知道" if cwd is None else "记录里没有工作目录")
    if m.get("tags"):
        out.append("标签 " + "、".join(m["tags"]))
    return " · " + " · ".join(out)


if __name__ == "__main__":
    main()
