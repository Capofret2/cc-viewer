"""总览和侧边栏：会话卡片、列表、状态点、冷热、已读、置顶（2026-11 从 server.py 拆出）"""
import asyncio
import json
import threading
import time
import traceback
import contextlib
from functools import lru_cache
from pathlib import Path
from fastapi import HTTPException
from pydantic import BaseModel
from core import api_calls, runtime, cardcache, calls, diskq, heatsum, hostfs, rates, where
from convo import ctxedit, heat
from private import isolation
from family import subsessions
from tools import workflows
from ledger import users, agg, reserve
from extapi import api_gateway
from core.instance import base_account, DATA
from ledger.users import Who
from core.files import children, mtime_size, project_roots, read_cwd, side_touched, tab_id
from core.push import WatchRound, WatchState, send, watch_step
from core.quota import cooling_until, estimate_tables, lane_gone, lane_of, lane_out, room_for
from core.runtime import HERE, PROBE_PROJECT, config
from core.tabs import Tab, accounts, chosen_models, tab_model, launch_model, limit_stop, spend_fields, spend_raw, spend_view, sub_interim, tabs, tags, tid_sid, titles


# 侧边栏随推送下发（见 side_feed_tick）：前端带 side=1 连推送，状态点（连同冷热）、「分身药丸要重取」「侧边栏列表要重取」
# 都从推送来，不再每 3 秒、10 秒、30 秒各问一次（这三样轮询原来占了请求和后端等待时间的大头）。
# side_conns：这条连接是谁开的；side_sent：上次推给它的状态点原文，没变不推；side_touched：这些人点了置顶、分组、改名、标签，下一趟提醒重取列表
side_conns: dict[asyncio.Queue, Who] = {}
side_sent: dict[asyncio.Queue, str] = {}
@watch_step("在跑记录")
async def watch_live(r: WatchRound, st: WatchState):
    if not config.readonly and r.now - st.at > LIVE_GAP:   # 哪些会话在跑写进数据目录，给回忆（sessions.py，另一个进程）读（见 note_live）
        st.at = r.now
        try:
            note_live()
            st.err = ""
        except Exception as e:
            if f"{e}" != st.err:   # 同一个错只说一次
                st.err = f"{e}"
                print(f"没记下哪些会话在跑（回忆要用）：{type(e).__name__}: {e}", flush=True)


@watch_step("会话冷热")
async def watch_heat(r: WatchRound, st: WatchState):
    # 会话冷热（见 heat_tick）：同样另开任务，上一趟没跑完不开新的
    if r.now - st.at > HEAT_GAP and not (st.job and not st.job.done()):
        st.at = r.now
        st.job = asyncio.create_task(heat_tick())


@watch_step("侧边栏")
async def watch_side(r: WatchRound, st: WatchState):
    # 侧边栏随推送下发（见 side_feed_tick）：有带 side=1 的连接才扫；同样另开任务，上一趟没跑完不开新的。
    # 没人连着时把上一趟的清掉，下次有人连上那一趟不拿很久以前的去比
    if not side_conns:
        side_prev["scan"] = None
    elif r.now - st.at > SIDE_FEED_GAP and not (st.job and not st.job.done()):
        st.at = r.now
        st.job = asyncio.create_task(side_feed_safe())


def family_of(sid: str) -> list[str]:
    """会话连同它开出的分身、子会话（一层层往下），自己在最前。归档、取消归档都按这一家子一起做。"""
    out, todo = [], [sid]
    while todo:
        s = todo.pop(0)
        if s in out:
            continue
        out.append(s)
        todo += subsessions.child_ids(s)
    return out


# 记录文件 (路径, 运行身份) → (那时的 (大小, 修改时间 ns, inode), 只看文件就定了的那几样)，见 heat_last 的 pre
# 这张表和怎么算（_heat_file）都在 heatsum.py：重启前的预写给每个主会话算好存下，查看器起来时读回这张表
_heat_files = heatsum.MEMO
_heat_file = heatsum.compute


def heat_last(path: Path, pre: tuple | None = None) -> dict | None:
    """主会话最后一次调用（heat.judge 要的 last），在线程里调：和预测拦截（reserve.next_cost）取的是同一次（reserve.latest_call），
    时刻也是调用表里记的那个，两边判缓存接不接得上才是同一个结果。没调用过是 None；读不了抛 OSError、ValueError。
    pre 是此刻查好的 (大小, 修改时间 ns, inode)（hostfs.stat_many）：和上次算时一样，文件就一个字节没动过，只看文件就定了的那几样
    （最后一次调用、压缩）照用上次的，不再读调用表、开文件找压缩；号和改上下文不在文件里，照旧每次现查"""
    key = (str(path), getattr(path, "run_as", None))
    if pre is not None and (hit := _heat_files.get(key)) and hit[0] == pre:
        got = hit[1]
    else:
        got = _heat_file(path, pre)
        if pre is not None:
            _heat_files[key] = (pre, got)
    if got is None:
        return None
    if got[0] == "err":
        raise ValueError(got[1])
    mid, c, end, cp, base = got
    was = api_calls.INDEX.account(mid)
    # 改过上下文（上下文管理，ctxedit.edit_after）：缓存接不上；系统部分照压缩那样拿第一次请求的上下文近似（reserve.next_cost 同一套）
    ed = ctxedit.edit_after(Path(path).stem, end)
    if ed:
        ed["base"] = base
    # 之后保温、摘要的分叉碰过缓存（reserve.last_touch）：不在文件里，照旧每次现查
    touch = reserve.last_touch(Path(path).stem, end)
    return {"end": end, "use": c.get("use") or {}, "model": c.get("model") or "", "account": was and base_account(was),
            **({"compact": list(cp)} if cp else {}), **({"edit": ed} if ed else {}), **({"touch": touch} if touch else {})}


def warm_heat(items):
    """调用表在后台恢复热块之外的那些时（calls.REST_HOOKS），顺手把这些主会话冷热要的那几样（_heat_file）算好记进 _heat_files：
    调用表过一阵会被淘汰，记下的这几样不淘汰，以后侧边栏翻到它们、文件又没动过，就不用再把存盘的整块解开。
    items 是 [(会话文件, (大小, 修改时间 ns, inode))]，和 heat_last 按同一个 pre 算，结果一样"""
    for path, pre in items:
        key = (str(path), getattr(path, "run_as", None))
        if (hit := _heat_files.get(key)) and hit[0] == pre:
            continue
        try:
            _heat_files[key] = (pre, _heat_file(path, pre))
        except (OSError, ValueError):
            continue   # 读不了的不记，侧边栏用到时照原来的路现算、照常报
        time.sleep(0)


calls.REST_HOOKS.append(warm_heat)


def heat_short(payer: str | None, account: str, model: str | None, path: Path, now: float, memo: dict | None = None, last=None) -> str:
    """号够不够接着说一句「收到」（预测拦截那一套：此刻能用的，和下一次请求按缓存命中估的花费比）。
    不够返回说明（接着用得换号，换号就是整段重写），够、不知道额度（没查到过读数的号不拦，这里也不算冷）是空字符串。
    memo 是 heat_scan 一趟里共用的「号 → 调用表」（estimate_tables），见那里"""
    if account in runtime.BANNED:
        return f"号 {account} 已经不能用了，接着用得换号"
    if cooling_until(account, now) > now:
        return f"号 {account} 刚被上游报了额度用完，接着用得换号"
    if lane_out(account, model, now)[0]:   # 只是这个模型单独的那份用完了：用别的模型的会话不受影响
        lane = lane_of(model)
        if lane_gone(account, lane):   # 这个号根本没有这个模型的额度（Pro 号和 Fable）
            return f"号 {account} 没有 {lane.title()} 的额度，接着用这个模型得换号"
        return f"号 {account} 的 {lane.title()} 本周额度用完了，接着用这个模型得换号"
    tables = None
    if memo is not None:   # estimate_tables 按 base_account 读、只看号和时刻：同一趟里同一个号读一次就够
        key = base_account(account)
        if key not in memo:
            memo[key] = estimate_tables(account, now)
        tables = memo[key]
    sp, _ = room_for(payer, account, now, tables=tables)
    if sp is None:
        return ""
    cost, _ = reserve.next_cost(path, account, model, heat.SAY_TOKENS * reserve.BYTES_PER_TOKEN, last=last)
    if cost <= sp["total"]:
        return ""
    return f"号 {account} 的{'本周' if sp['weekBound'] else ' 5 小时'}额度不够了，接着用得换号"


def heat_of(path: Path, account: str | None, payer: str | None, now: float | None = None,
            table: dict | None = None, model: str | None = None, pre: tuple | None = None, memo: dict | None = None, live=None) -> dict:
    """现在给这个会话说一句「收到」要花多少、冷还是热（heat.judge），在线程里调。account、model 是它现在选的号和模型（不知道是 None），
    payer 是会话归属的用户（号够不够按他能用的算，和发话时的拦截是同一个数；None 是不问）。缓存接得上才问号够不够（已经冷了就不用问）。
    pre 见 heat_last，memo 见 heat_scan"""
    now = time.time() if now is None else now
    last = heat_last(path, pre)
    # 运行中的新调用先于记录落盘，使用驱动已收到的用量证据，不能一直按切换前那次判冷。
    fresh = (getattr(live, 'last_use', None) or {}).get(None) if live and getattr(live, 'alive', False) else None
    # 压缩/隐藏若晚于流式证据，保留文件侧事实，不能用旧请求把它抹掉。
    cp, ed = (last or {}).get('compact'), (last or {}).get('edit') or {}
    newer_than = max((last or {}).get('end', 0), cp[0] if cp else 0, ed.get('t', 0))
    live_last = None
    if fresh and fresh.get('end', 0) > newer_than and not ed.get('pending'):
        last = live_last = {**fresh, 'use': dict(fresh['use']), 'account': base_account(live.account)}
    if account:
        selected = model or (chosen_models.get(tab_id(path)) or {}).get('model')
        model = reserve.model_for(account, selected, (last or {}).get('model'), (last or {}).get('account'))
    acc = account and base_account(account)
    short = ""
    if last and payer and (on := acc or last["account"]) \
            and not reserve.cache_miss(last["end"], last["model"], last["account"], acc, model, now):
        short = heat_short(payer, on, model, path, now, memo, last=live_last)
    return heat.judge(last, acc, now, short, table, model)


def heat_choice(tab):
    """快照的选择代次含最新调用编号；换模型、换号、新调用都会令旧结果失效。"""
    d = getattr(tab, 'driver', None)
    last = (getattr(d, 'last_use', None) or {}).get(None) or {}
    return [tab.account, tab_model(tab), (chosen_models.get(tab.id) or {}).get('t'), last.get('mid')]


def tab_heat(tab) -> dict:
    """列表、输入框、传话共用执行身份；计算期间换了选择就重取，不返回旧身份的结果。"""
    for _ in range(2):
        key = heat_choice(tab)
        h = heat_of(tab.session.path, key[0], users.owner_of(tab.sid), model=key[1], live=getattr(tab, 'driver', None))
        if key == heat_choice(tab):
            return {**h, 'selection': key, 'checkedAt': time.time()}
    raise ValueError('会话模型正在切换，缓存状态待确认')


def cached_heat(sid, now=None, opened=None):
    """后台计算不是事实本身；只复用同一选择、同一调用且未过期的结果。"""
    now = time.time() if now is None else now
    h = heat_now.get(sid)
    if not h or now - h.get('checkedAt', 0) > heat.STALE:
        return None
    tab = opened.get(sid) if opened is not None else next((t for t in list(tabs.values()) if t.sid == sid), None)
    if tab and h.get('selection') != heat_choice(tab):
        return None
    return heat.aged(h, now)

HEAT_GAP = 30   # 后台每隔这么多秒把最近一小时动过的会话的冷热算一遍（heat_tick）
heat_now: dict[str, dict] = {}   # 会话编号 → heat_of 的结果加 account：侧边栏、状态点那一问直接拿，不在请求里算号够不够
heat_err = ""   # 上一趟 heat_scan 出的错（同一个错只说一次）


def heat_scan() -> dict[str, dict]:
    """最近一小时（加一圈的余量）动过的会话各算一遍冷热，在线程里跑。再早的会话最后一次调用早过了时效，一定是冷的，
    谁要用谁按时效自己算（side_heat、回忆）。工作流记录、独立环境、归档的不算（归档的谁都用不了，算进去重启前的提醒就多报了）；
    单个会话算不出来记下原因，不当成冷热。
    同一个号的调用表（estimate_tables）一趟只读一次（memo）：每读一次要把这个号本周用过的会话的调用全取出来、逐条算价，
    逐个会话现读就是「最近动过的会话数 × 号本周的会话数」，最近动过的会话一多就占全局锁一成多。
    一趟里时刻都是 now，结果和逐个现读一样；只差这一趟几秒里新写进记录的调用，后算的会话要到下一趟（HEAT_GAP 秒后）才算上。"""
    now = time.time()
    table = rates.load(price=True)
    roots = list(project_roots())
    snap = calls.snapshot(roots)
    opened = {t.sid: t for t in list(tabs.values())}
    out: dict[str, dict] = {}
    memo: dict = {}
    # 被保温、摘要分叉续着缓存的会话，记录文件很久没动，缓存却还热着：也要算（不然一过一小时就从这里掉出去，侧边栏、热会话名额都当它冷了）
    touched = reserve.touched_since(now - heat.RECENT - HEAT_GAP)
    for root in roots:
        base = str(root).rstrip("/") + "/"
        for sid, rel in (snap.mains.get(str(root)) or {}).items():
            st = snap.stats.get(base + rel)
            if not st or (st[1] < now - heat.RECENT - HEAT_GAP and sid not in touched) \
                    or workflows.is_run(sid) or isolation.for_sid(sid) or users.is_archived(sid):
                continue   # 最后一次调用结束不会晚于文件最后修改的时候
            path = root / rel
            try:
                tab = opened.get(sid)
                key = heat_choice(tab) if tab else None
                account, model = key[:2] if key else (accounts.get(tab_id(path)), (chosen_models.get(tab_id(path)) or {}).get('model'))
                h = heat_of(path, account, users.owner_of(sid), now, table, model, memo=memo, live=tab.driver if tab else None)
                if tab and key != heat_choice(tab):
                    continue
                out[sid] = {**h, 'selection': key, 'checkedAt': now, "account": account and base_account(account)}
            except Exception as e:
                out[sid] = {"err": f"{type(e).__name__}: {e}"}
    return out


async def heat_tick():
    """后台循环隔 HEAT_GAP 秒调一次（另开任务，推送不等它）：算好放进 heat_now，完整模式再存进数据目录（heat.FILE），
    回忆和重启前的提醒（heat_report.py）读那份。只读实例不写数据目录。"""
    global heat_now, heat_err
    try:
        got = await asyncio.to_thread(heat_scan)
    except Exception as e:   # 这一趟没算成：留着上一趟的（侧边栏照旧），同一个错只说一次
        if f"{e}" != heat_err:
            heat_err = f"{e}"
            print(f"算会话冷热那一圈出错：{type(e).__name__}: {e}\n{traceback.format_exc()}", flush=True)
        return
    heat_err = ""
    heat_now = got
    if not config.readonly:
        diskq.rewrite(DATA / heat.FILE, json.dumps({"schema": 2, "ts": time.time(), "sessions": got}))


HEAT_SIDE = ("warm", "kind", "until", "yuan", "cold", "ctx", "selection", "checkedAt")   # 给侧边栏的几项（前端 sessions.js 的 sideCold、heatNote）


def side_heat_pre(rows) -> dict:
    """一页卡片里要按时效现算冷热的那些（side_heat 走 heat_of 的：不是 API 会话、后台没算、不是最近动过的），此刻的大小、修改时间、inode
    一次问完（hostfs.stat_many）：路径字符串 → (大小, 修改时间 ns, inode)，查不了的不在里面（side_heat 照原来的路当场查）。
    rows 是 [(路径, 清点里的修改时间)]；用不用现算按清点里的修改时间挑，和 side_heat 一样"""
    now = time.time()
    want = [p for p, mtime in rows if not str(p).startswith("api-session/") and not heat_now.get(users.sid_of(p))
            and mtime < now - heat.RECENT - HEAT_GAP]
    try:
        got = hostfs.stat_many(want)
    except OSError as e:   # 小助手连不上：每张卡片照原来的路一个个查（和以前一样，查不了的那张不给冷热）
        print(f"侧边栏冷热：一次查 {len(want)} 个文件没成，改成一个个查：{e}", flush=True)
        return {}
    return {str(p): st for p, st in zip(want, got) if st is not None}


def side_heat(path: Path, mtime: float, table: dict, now: float, pre: dict | None = None) -> dict:
    """侧边栏卡片上的冷热（{heat: …}）：最近一小时动过的用后台算好的（heat_now，含号够不够），更早的按时效算（一定冷了，只要算冷了花多少）。
    API 会话、刚动过后台还没算到、算不出来的都不给（前端照常显示，不当成冷）。pre 是 side_heat_pre 一次查好的，有这一张的就交给 heat_last"""
    if str(path).startswith("api-session/"):
        return {}
    if h := cached_heat(users.sid_of(path), now):
        if "err" in h:
            return {}
        h = heat.aged(h, now)
    elif mtime >= now - heat.RECENT - HEAT_GAP:
        return {}
    else:
        try:
            h = heat_of(path, accounts.get(tab_id(path)), None, now, table, pre=(pre or {}).get(str(path)))
        except (OSError, ValueError):
            return {}
    if h.get("ago") is None:   # 还没调用过：没有缓存可言
        return {}
    return {"heat": {k: h.get(k) for k in HEAT_SIDE}}


def side_heat_map(me: Who) -> dict[str, dict]:
    """状态点那一问（/api/side/status）顺带给的：自己名下最近动过的会话的冷热，号用完、冷热变了侧边栏几秒内跟上。"""
    return side_heat_many({me.name: me})[me.name]


def side_heat_many(whos: dict) -> dict:
    """好几个人的 side_heat_map 一起算：人名 → 冷热表，每人的结果和单独调 side_heat_map 一样。
    冷热表只过一遍、每个会话只查一次归属的用户，推送那一趟（side_feed_msgs）连着好几个人也不每人各过一遍（见 side_states_many）"""
    now, out = time.time(), {name: {} for name in whos}
    opened = {t.sid: t for t in list(tabs.values())}
    for sid in list(heat_now):
        h = cached_heat(sid, now, opened)
        if not h or "err" in h or h.get("ago") is None:
            continue
        if (o := users.owner_of(sid)) not in out or not users.can_see(whos[o], sid):
            continue
        a = heat.aged(h, now)
        out[o][sid] = {k: a.get(k) for k in HEAT_SIDE}
    return out


def read_title(path: Path, mtime: float, size: int | None = None):
    """从文件末尾找会话标题：手动改的名字优先，其次是最近的自动标题，都没有就用最后一句用户说的话。
    按文件的修改时间和大小记着，重启前预写进存盘（cardcache.title）；没给大小就现查一次。"""
    return cardcache.title(path, mtime, path.stat().st_size if size is None else size)


# 测试工作区：agent 起测试时真的拉起 Claude Code 的会话，工作目录都放在这下面（README「测试工作区」）。
# 全部会话和最近会话里默认不显示，前端「显示测试会话」打开才显示；属主、花费照常记。
# 启动时经过的路径和解析软链接后的路径都认（实例可能是从一个软链接起的），只比字符串，不去碰 Claude 那边的文件
TEST_WORKSPACES = sorted({str(HERE.absolute() / "tests" / "scratchpad"), str(HERE.resolve() / "tests" / "scratchpad")})


def is_test_cwd(cwd: str) -> bool:
    """工作目录是不是测试工作区或它下面的子目录。整段比，tests/scratchpad-x 这种隔壁目录不算。"""
    return any(cwd == root or cwd.startswith(root + "/") for root in TEST_WORKSPACES)


@lru_cache(maxsize=4096)
def session_card(path: Path, mtime: float, size: int):
    """看板上的一张会话卡片。按文件的修改时间和大小缓存：文件没变就不用再去读标题。"""
    return {"id": tab_id(path), "path": str(path), "title": read_title(path, mtime, size), "mtime": mtime, "size": size}


def blocked_empty(path: Path, mtime: float, size: int) -> bool:
    """第一句话就被提交前的钩子拦下、此后再没人说过话的会话：记录里只有排队和一条拦下的系统提示，没有标题，
    列表里会显示成文件名（实例卡住时新开的会话可能这样）。会话列表跳过它们；
    对话里那一行「这句话没发出去」照样看得到（session.on_prompt_blocked），浏览文件夹也照样列。
    这种会话只有一两 KB，大的不用读。按文件的修改时间和大小记着，重启前预写进存盘（cardcache.blocked）。"""
    return cardcache.blocked(path, mtime, size)


def kids_spend(sid: str, me: Who, snap: calls.Snapshot | None) -> dict:
    """侧边栏主会话那行的花费合并整棵子树：它开出的分身、子会话（一层层往下，family_of）的花费之和，
    给成 kidsSpent / kidsSpentPaid / kidsSpentBlue，前端加到它自己的上面写一个数，悬停的分项卡片里主会话和分身子会话分两行（points.js 的 SpentPts）。
    归档了的分身、子会话也算（钱照样花了）；看不到的、找不到记录的不算，没有就是空的。只加在展示上，账本照旧按各自的会话记"""
    sp = None
    for k in family_of(sid)[1:]:
        if users.can_see(me, k) and (p := calls.find_in(snap, k)):
            one = spend_raw(p, snap=snap)
            sp = one if sp is None else users.add_spending(sp, one)
    if sp is None:
        return {}
    v = spend_view(sp)
    return {"kidsSpent": v["spent"], "kidsSpentPaid": v["spentPaid"], "kidsSpentBlue": v["spentBlue"]}


def card_of(path: Path, mtime: float, size: int, snap: calls.Snapshot | None = None):
    """卡片再盖一层：主人自己起过名字的就显示那个名字，再带上打的标签、会话的主人和可见范围、总消耗。
    这几样会变而文件不一定变（总消耗还看调用记录：哪个号发的、算在哪个会话名下），所以不进按文件缓存的 session_card。"""
    if str(path).startswith("api-session/"):
        rec = api_gateway._ACTIVE.conversations.get(path.stem)
        return {**api_gateway.api_sessions.card(rec), **spend_fields(path, snap=snap)}
    card = session_card(path, mtime, size)
    sid = users.sid_of(path)
    name = titles.get(card["id"]) or sub_interim(sid)   # 子会话开出来时定的名字，还没写进记录（见 sub_interim）
    tid_sid[card["id"]] = sid
    return {**card, "tags": tags.get(card["id"], []), **({"title": name} if name else {}),
            **users.share(sid), **spend_fields(path, snap=snap)}


def recent_since(mins: float | None) -> float | None:
    """按最近 N 分钟用量排序时，从哪个时刻算起；没给 N 就是 None。谁都能用（普通用户也能用，
    全部会话里各人只看得到自己看得到的会话的用量）。N 最多 30 天，再长和总消耗没什么区别，还白白多扫。"""
    if mins is None:
        return None
    if not 0 < mins <= 30 * 1440:
        raise HTTPException(400, "分钟数须大于 0 且不超过 43200")
    users.refresh_calls()
    return time.time() - mins * 60


def overview_dirs(me: Who, snap: calls.Snapshot):
    """总览要列的工作区目录和里面的主会话文件：[(目录, [会话文件…])]，先后同 project_dirs + children（目录按名字、文件按名字）。
    清点成了的根目录直接从这次清点里拿：以前每个目录都要经小助手跨用户问一次是不是目录、修改时间（变了再列一遍），
    查看器账号一次一百多个来回，和后台的清点、算账抢小助手。没清点成的根目录照旧一个个列。
    按清点记下的全部主会话文件（Snapshot.listed）找，不按 mains（同一个会话编号在两个工作区里各有一份时 mains 只记一份，列目录是两份都列）"""
    for root in project_roots(me):
        rs = str(root)
        if rs not in snap.listed:
            for d in children(root, "*"):
                if d.is_dir() and d.name != PROBE_PROJECT:
                    yield d, children(d, "*.jsonl")
            continue
        ra = getattr(root, "run_as", None)
        for dn, fns in dir_index(snap, rs):
            d = _ov_path(root, rs, ra, dn, dn)
            yield d, [_ov_path(d, rs, ra, dn + "/" + fn, fn) for fn in fns]


def dir_index(snap: calls.Snapshot, rs: str) -> list[tuple[str, list[str]]]:
    """清点里这个根目录的主会话按工作区分好：[(目录名, [文件名…])]，目录、文件都按名字排，不含探测额度用的工作区。
    同一份清点只分一次（记在清点对象上）：三万多个文件，总览、侧边栏每个请求各分一遍要几十毫秒"""
    memo = snap.__dict__.setdefault("_dir_index", {})
    if (hit := memo.get(rs)) is None:
        by_dir: dict[str, list[str]] = {}
        for rel in snap.listed[rs]:
            dn, fn = rel.split("/")
            by_dir.setdefault(dn, []).append(fn)
        hit = memo[rs] = [(dn, sorted(by_dir[dn])) for dn in sorted(by_dir) if dn != PROBE_PROJECT]
    return hit


# (根目录, 运行身份, 相对根目录的路径) → 路径对象。造好的留着复用（同 children 留着列好的清单）：每次现造一万多个，
# 光拼路径、拆出编号就要一两百毫秒，只看自己那一百来个会话的人也得陪着造全组的
_ov_paths: dict[tuple, Path] = {}


def _ov_path(parent, rs: str, run_as, rel: str, name: str):
    key = (rs, run_as, rel)
    hit = _ov_paths.get(key)
    if hit is None:
        hit = _ov_paths[key] = parent / name
    return hit


OV_SNAP_FRESH = 10   # 秒：统一汇总最近一趟的清点这么新，全部会话、侧边栏就直接用它，不另清点


def recent_snapshot(me: Who) -> calls.Snapshot:
    """全部会话、侧边栏用的清点：统一汇总后台每几秒清点一趟（全部根目录），那份够新、又包含这个人的每个根目录就用它，
    不够新、汇总不在、缺了哪个根目录（那里没清点成）就当场清点这个人的根目录。
    一趟清点要小助手把 projects 下全部会话文件（可能几万个）的大小、修改时间一次发回来，一包三四 MB，
    光收包解析就几十毫秒；侧边栏以前每来一个请求就现清点一趟，占了等清点的大半。
    代价是修改时间、大小最多晚 OV_SNAP_FRESH 秒加一趟刷新的工夫；清点以后才出现的会话不在清点里，照旧当场查"""
    roots = list(project_roots(me))
    st = agg.view()
    if (st is not None and time.monotonic() - st.mono < OV_SNAP_FRESH
            and all(str(r) in st.snap.mains for r in roots)):
        return st.snap
    return _shared_listing(roots)


# 汇总那份用不上时（重启后第一份还没建好，冷建要几分钟）的当场清点，同样的根目录 users.SNAP_TTL 秒内共用，
# 正在清点的后来者等这一趟（同 users.shared_snapshot）。以前每个侧边栏、全部会话请求各清点一趟，重启后几十个页面一起来，
# 每趟都让小助手发回三四 MB，全挤在全局锁上。代价同 users.shared_snapshot：最多晚 SNAP_TTL 秒
_listings: dict[tuple, list] = {}   # 根目录们 → [清点的时刻（monotonic）, calls.Snapshot, 这组根目录的锁]
_listings_lock = threading.Lock()


def _shared_listing(roots) -> calls.Snapshot:
    key = tuple(sorted((str(r), getattr(r, "run_as", None) or "") for r in roots))
    with _listings_lock:
        slot = _listings.setdefault(key, [0.0, None, threading.Lock()])
    with slot[2]:
        if slot[1] is None or time.monotonic() - slot[0] > users.SNAP_TTL:
            slot[1] = calls.snapshot(roots)
            slot[0] = time.monotonic()
        return slot[1]


def _overview(since: float | None, mine: int, me: Who, lo: float | None = None):
    """全部会话（/api/overview）。lo：只列这之后更新过的，更早的只数个数（older），不做卡片、不算总消耗；
    归档的会话归档时刻或修改时间有一个在这之后就列"""
    only = me.name if mine and me.name else None
    groups, trash = [], []
    older = 0
    # 几百个会话连同子代理的文件大小和修改时间一趟清点好，下面各处都从这里拿（配了 run_as 时每查一个文件都要经小助手跑一个来回）。
    # 统一汇总那份够新就用它（recent_snapshot，同余额看板、用户表）：清点本身占这个接口一半的时间、几十个跨用户的来回，
    # 会话涨十倍要两三秒；卡片的花费也就直接是汇总里那一条，不用逐条核对。代价是卡片最多晚 OV_SNAP_FRESH 秒加一趟刷新的工夫，
    # 这之间新建的会话下一趟才列出来
    snap = recent_snapshot(me)
    for d, files in overview_dirs(me, snap):
        sessions = []
        for p in files:
            if workflows.is_run(p.stem):
                continue
            if not users.can_see(me, p.stem) or (only and users.owner_of(p.stem) != only):
                continue
            try:
                mtime, size = mtime_size(p, snap)
            except OSError:   # 刚被删掉的，跳过就好
                continue
            if blocked_empty(p, mtime, size):
                continue
            if users.is_archived(p.stem):
                rec = users.archived.get(p.stem, {})
                if lo is not None and mtime < lo and rec.get("ts", 0) < lo:   # 时间范围外归档的、之后也没再动过的，不列
                    continue
                trash.append({**card_of(p, mtime, size, snap), "archived": rec, "deleted": rec})
                continue
            if lo is not None and mtime < lo:   # 时间范围外的：只数个数
                older += 1
                continue
            card = card_of(p, mtime, size, snap)
            if since is not None:
                card["recent"] = spend_fields(p, since, snap)
            sessions.append(card)
        if not sessions:
            continue
        sessions.sort(key=lambda s: -s["mtime"])
        newest = isolation.open_path(sessions[0]["path"], me.name, me.admin)
        cwd = read_cwd(newest, sessions[0]["mtime"])
        # test：这一组是测试工作区里的会话（一个目录就是一个工作目录，按组标就够了），前端默认藏起来
        groups.append({"name": cwd or d.name, "sessions": sessions, "test": is_test_cwd(cwd)})
    external = api_gateway.listed_cards(only or (None if me.admin else me.name)) if me.name else []
    if lo is not None:
        older += sum(c["mtime"] < lo for c in external)
        external = [c for c in external if c["mtime"] >= lo]
    for c in external:
        c.update(spend_fields(Path(c["path"])))
        if since is not None:
            c["recent"] = spend_fields(Path(c["path"]), since)
    if external:
        groups.append({"name": "API 会话", "sessions": external, "test": False})
    groups.sort(key=lambda g: -g["sessions"][0]["mtime"])
    trash.sort(key=lambda s: -s["archived"].get("ts", 0))
    # testWorkspace：前端见到它才出「显示测试会话」开关（旧后端不给组上的 test，开关开关都一样，就不出）
    return {"groups": groups, "archived": trash, "deleted": trash, "testWorkspace": TEST_WORKSPACES[0], "older": older}


SIDE_PAGE_MAX = 200   # 侧边栏一页最多要多少行


# 漏斗的几项（前端 app.js 的 sideStateMenu）→ 算进去的状态（side_states 给的）
SIDE_FILTERS = {"unread": {"unread"}, "attention": {"limit", "error"}, "run": {"run"}}


# 同一个人、同一份清点的侧边栏列表正在算时，后来的请求等它算完拿同一份，不各算一遍（重启后常有十几个 /api/side 同时各自在算）
_rows_busy: dict[tuple, list] = {}   # (用户, 是不是查看器账号, tests, 清点对象) → [算完的信号, 结果, 出的错]
_rows_lock = threading.Lock()


def side_rows(me: Who, tests: int, snap: calls.Snapshot) -> list[tuple]:
    """侧边栏「最近」列的会话，按最近更新排好（一样时按路径）：[(-修改时间, 路径字符串, 修改时间, 大小, 路径, 工作区, 是不是测试会话)]。
    筛法和前端原来对 /api/overview 的筛法一样：只列主人是自己的（游客是无主的），测试会话 tests=1 才列，
    归档的、第一句话就被钩子拦下的不列。分页（side_page）和列标签（side_tags）都从这里拿。交出去的是一份拷贝，调用的地方可以随便改"""
    key = (me.name, me.admin, tests, id(snap))   # 算的时候清点对象一直被拿着，编号不会被别的对象占用
    with _rows_lock:
        slot = _rows_busy.get(key)
        first = slot is None
        if first:
            slot = _rows_busy[key] = [threading.Event(), None, None]
    if not first:
        slot[0].wait()
        if slot[2] is not None:
            raise slot[2]
        return list(slot[1])
    try:
        slot[1] = _side_rows(me, tests, snap)
        return list(slot[1])
    except BaseException as e:
        slot[2] = e
        raise
    finally:
        with _rows_lock:
            _rows_busy.pop(key, None)
        slot[0].set()


def _mine(me: Who, sid: str) -> bool:
    # 用 owner_of 不用 share：share 是发给前端的，单用户实例里不写主人，按它判断「最近」就永远是空的
    return not workflows.is_run(sid) and users.can_see(me, sid) and users.owner_of(sid) == me.name


_side_owner_lock = threading.Lock()


def owner_dir_index(snap: calls.Snapshot, rs: str, owner) -> list[tuple[str, list[str]]]:
    """同一份清点按所属用户分一次，侧栏不再为每个人各筛一遍全站。
    只分候选文件名，保留同一会话的所有路径；权限、工作流和归档仍由请求现查。
    归属改变后重分，文件增删改随清点换代；索引随清点对象回收，不累积旧代。
    """
    stamp, owners = users.side_owner_snapshot()
    _, _, terminal, multi, default = stamp
    memo = snap.__dict__.setdefault("_side_owner_dirs", {})
    hit = memo.get(rs)
    if hit is None or hit[0] != stamp:
        with _side_owner_lock:
            hit = memo.get(rs)
            if hit is None or hit[0] != stamp:
                grouped, dynamic = {}, []
                for dn, files in dir_index(snap, rs):
                    by_owner, extra = {}, []
                    for fn in files:
                        sid = fn[:-len(".jsonl")]
                        # api- 会话的归属在另一份账里，不能拿会话登记的版本缓存；这类文件照旧现筛。
                        if sid.startswith("api-"):
                            extra.append(fn)
                            continue
                        if sid in owners:
                            name = owners[sid]
                        else:
                            name = terminal if terminal and users.SID_RE.fullmatch(sid) else (None if multi else default)
                        by_owner.setdefault(name, []).append(fn)
                    for name, names in by_owner.items():
                        grouped.setdefault(name, []).append((dn, names))
                    if extra:
                        dynamic.append((dn, extra))
                hit = memo[rs] = (stamp, grouped, dynamic)
    listed = hit[1].get(owner, [])
    if not hit[2]:
        return listed
    # 极少见的 api- 文件仍按旧目录和文件顺序混回候选，不能因索引把它漏掉。
    merged = dict(listed)
    for dn, names in hit[2]:
        merged[dn] = sorted(merged.get(dn, []) + names)
    return sorted(merged.items())


def _side_dirs(me: Who, snap: calls.Snapshot):
    """侧边栏要看的工作区和里面属于这个人的主会话文件：[(目录, [会话文件…])]。
    清点成了的根目录用 owner_dir_index 直接取自己的候选，再现查权限，只给自己的造路径对象：
    以前每个请求都对 846 个工作区各经小助手问两次（是不是目录、修改时间），ccrun 那个一万多个文件的工作区每建一个任务修改时间就变、整个重列一遍。
    清点以后查看器新开的会话（where.recent，驱动拉起 CLI 时登记的）也补进来，新建的会话不用等下一趟清点就列得出来。
    没清点成的根目录照旧一个个列"""
    fresh: dict[tuple[str, str], list[str]] = {}
    for sid, p in where.recent(FRESH_LAUNCHED):
        if str(p) not in snap.stats and _mine(me, sid):
            fresh.setdefault((str(p.parent.parent), p.parent.name), []).append(p.name)
    for root in project_roots(me):
        rs = str(root)
        if rs not in snap.listed:
            for d in children(root, "*"):
                if d.is_dir() and d.name != PROBE_PROJECT:
                    yield d, [p for p in children(d, "*.jsonl") if _mine(me, p.stem)]
            continue
        ra = getattr(root, "run_as", None)
        listed = owner_dir_index(snap, rs, me.name)
        names = {dn for dn, _ in listed}
        for dn, fns in listed + [(dn, []) for (r, dn) in fresh if r == rs and dn not in names]:
            got = [fn for fn in fns if _mine(me, fn[:-len(".jsonl")])] + fresh.get((rs, dn), [])
            if got:
                d = _ov_path(root, rs, ra, dn, dn)
                yield d, [_ov_path(d, rs, ra, dn + "/" + fn, fn) for fn in got]


FRESH_LAUNCHED = 300   # 秒：这么久以内查看器新开的会话，清点里还没有的也补进侧边栏（清点隔几秒一趟，留足余量）


def _side_rows(me: Who, tests: int, snap: calls.Snapshot) -> list[tuple]:
    rows = []
    for d, files in _side_dirs(me, snap):
        mine = []
        for p in files:
            try:
                mtime, size = mtime_size(p, snap)
            except OSError:   # 刚被删掉的，跳过就好
                continue
            if blocked_empty(p, mtime, size) or users.is_archived(p.stem):
                continue
            mine.append((mtime, size, p))
        if not mine:
            continue
        # 测试工作区按组判断，和 /api/overview 一样从这一组最新的会话里读工作目录
        newest = max(mine, key=lambda r: r[0])
        cwd = read_cwd(isolation.open_path(str(newest[2]), me.name, me.admin), newest[0])
        test = is_test_cwd(cwd)
        if test and not tests:
            continue
        rows += [(-m, str(p), m, s, p, cwd or d.name, test) for m, s, p in mine]
    if me.name:
        rows += [(-c["mtime"], c["path"], c["mtime"], 0, Path(c["path"]), "API 会话", False)
                 for c in api_gateway.listed_cards(me.name)]
    rows.sort(key=lambda r: (r[0], r[1]))
    return rows


def side_root(rows: list[tuple]):
    """侧边栏里子会话跟着走的那一层（root(会话编号) → 会话编号）：列得出来（在 rows 里）的最上面一层祖先，不是子会话就是它自己。
    子会话折叠在它下面（side_page 的 under），分组也看它（groups.py）"""
    kids = subsessions.kids_map()
    listed = {users.sid_of(r[4]) for r in rows} if kids else set()

    def root(s: str) -> str:
        seen = {s}
        while (p := kids.get(s)) and p in listed and p not in seen:
            seen.add(p)
            s = p
        return s
    return root


SIDE_RANK = {"run": 3, "limit": 2, "error": 1}   # 同一个会话经几条路径开着时取最要紧的那个；有未读（unread）排在它们后面

# 侧边栏的未读（干完了留一颗不闪的绿点）：turn_done 是会话编号 → 网页对话最后一轮干完的时刻（after_turn 记），
# seen_at 是人 → 会话编号 → 最后一次看它的时刻（前端正看着哪个会话、页面在前台时报上来，哪台设备都算，见 side_seen）。
# 干完比看晚，就是有这个人还没看过的内容。存在数据目录，重启后照样在；只算网页对话，终端里的会话本来就是盯着终端看的
SEEN_FILE = DATA / "side_seen.json"
try:
    _seen = json.loads(SEEN_FILE.read_text())
except (OSError, ValueError):
    _seen = {}
turn_done: dict[str, float] = _seen.get("done", {})
seen_at: dict[str, dict[str, float]] = _seen.get("seen", {})


SEEN_DELAY = 2.0   # 已读记录攒多久合并写一次
_seen_due: asyncio.TimerHandle | None = None   # 排着的那次合并写；None 是没排着
_seen_ver = 0      # turn_done / seen_at 改过几次：线上所有写点都紧跟 save_seen，未读索引按它增量更新


def save_seen():
    # 页面每看一下、每干完一轮都要存，都在事件循环里：交给写盘线程（卡顿记录里最多的几处之一）。
    # 全文要在事件循环里当场序列化（表随时在改），会话多时这张表有几 MB，工作流一批批跑的时候每轮干完都整份编码一次，
    # 所以攒 SEEN_DELAY 秒合并成一次。丢了最多是重启后少几颗未读点；关服务时 flush_seen 先交出去
    global _seen_due, _seen_ver
    _seen_ver += 1
    if _seen_due is not None:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:   # 不在事件循环里（测试、脚本直接调）：当场交
        _seen_write()
        return
    _seen_due = loop.call_later(SEEN_DELAY, _seen_write)


def _seen_write():
    global _seen_due
    if _seen_due is not None:
        _seen_due.cancel()   # flush_seen 提前写了：排着的那次不用再写
        _seen_due = None
    diskq.rewrite(SEEN_FILE, json.dumps({"done": turn_done, "seen": seen_at}))


def flush_seen():
    """排着的已读记录马上交给写盘线程（关服务时、在事件循环里调）。"""
    if _seen_due is not None:
        _seen_write()


def report_seen(kids: list[str], upto: float):
    """分身、子会话的汇报转回父会话了：它们最后那一轮说的话已经交到父会话手上，不再算未读（不然汇报回传了还亮着未读点，
    嵌套会话几乎全是未读）。记成会话归属的用户看过，时刻取那一轮干完的时刻、不超过拼汇报的时刻 upto：拼完以后又干完的一轮还没报，照样算未读。
    在事件循环里调（seen_at 只在这里改）"""
    changed = False
    for k in kids:
        owner, done = users.owner_of(k), turn_done.get(k)
        if not owner or not done:
            continue
        at = min(done, upto)
        if at > seen_at.get(owner, {}).get(k, 0):
            seen_at.setdefault(owner, {})[k] = at
            changed = True
    if changed:
        save_seen()


def report_seen_backfill() -> int:
    """汇报转回父会话就算已读（report_seen）以前送出的汇报：查看器起来时补记一遍（lifespan）。
    最后那一轮的汇报已经送出（subsessions.delivered），而且这个会话最后干完的就是那一轮（turn_done 不晚于它停下的时刻），
    就记成归属的用户看过、时刻取那一轮干完的时刻；之后又干完、还没报的照样算未读。只往后挪看过的时刻，跑几次结果都一样。返回补记了几个"""
    n = 0
    for k, stopped in subsessions.delivered().items():
        owner, done = users.owner_of(k), turn_done.get(k)
        if owner and done and done <= stopped and done > seen_at.get(owner, {}).get(k, 0):
            seen_at.setdefault(owner, {})[k] = done
            n += 1
    if n:
        save_seen()
    return n


def side_state(t: Tab) -> str | None:
    """侧边栏状态点（和前端 sessions.js 的 sideDot 对开着的标签页的判断一样）：run 正在干活（含查看器在核对额度），
    limit 停在额度上（被拦下、或这一轮停在到达限额上），error 上一轮出了错；闲着是 None。"""
    d = t.driver
    if (d and d.running) or t.prep:
        return "run"
    if (d and d.blocked) or limit_stop(t):
        return "limit"
    if d and d.error:
        return "error"
    return None


def side_scan() -> dict[str, str]:
    """全部标签页的状态点扫一遍、不分人：会话编号 → run / limit / error（同一会话开了几个标签页取最要紧的）。只看内存"""
    out: dict[str, str] = {}
    for t in list(tabs.values()):
        if (st := side_state(t)) and SIDE_RANK[st] > SIDE_RANK.get(out.get(t.sid), 0):
            out[t.sid] = st
    return out


def side_states(me: Who, scan: dict[str, str] | None = None) -> dict[str, str]:
    """自己名下此刻不闲着的会话 → 状态（见 side_status）。网页对话只看内存里的标签页和驱动；外部会话（API 会话）要查库（listed_states）。
    没打开过、已经释放了的会话没有网页对话在跑，算闲着。分页按状态筛（side_page，在线程池里）也用它，只读，读到半截的也就差一拍。
    scan 是已经扫好的 side_scan()：推送那一趟（side_feed_tick）扫一遍分给所有人，不每人各扫一遍"""
    return side_states_many({me.name: me}, scan)[me.name]


_unread_lock = threading.Lock()
_unread_state: dict | None = None


def _unread_lists() -> dict[str, tuple[str, ...]]:
    """各人名下满足 turn_done[sid] > seen_at[o][sid] 的会话编号（按 turn_done 的先后排好，元组只读）。
    线上改 turn_done、seen_at 都紧跟 save_seen（_seen_ver 递增）：平时没变动直接复用；有人刚看过会话（turn_done 没变）
    只滤已有的未读项；有会话刚干完一轮只对新增或时刻变了的那几条查归属，不再每 2 秒把几万条历史记录逐个查一遍归属。"""
    global _unread_state
    okey = (id(users.owners), users._owners_ver, len(users.owners), users.MULTI, users.TERMINAL_OWNER, users.CALL,
            id(users.api_usage.owner_of))
    sver = _seen_ver
    td_id, td_len, sa_id = id(turn_done), len(turn_done), id(seen_at)
    sa_cur = {u: (id(d), len(d)) for u, d in list(seen_at.items()) if isinstance(d, dict)}
    st = _unread_state
    if (st is not None and st["okey"] == okey and st["sver"] == sver and st["td_id"] == td_id
            and st["td_len"] == td_len and st["sa_id"] == sa_id and st["sa_ids"] == sa_cur):
        return st["ordered"]
    with _unread_lock:
        okey = (id(users.owners), users._owners_ver, len(users.owners), users.MULTI, users.TERMINAL_OWNER, users.CALL,
                id(users.api_usage.owner_of))
        sver = _seen_ver
        td_id, td_len, sa_id = id(turn_done), len(turn_done), id(seen_at)
        sa_raw = [(u, d) for u, d in list(seen_at.items()) if isinstance(d, dict)]
        sa_cur = {u: (id(d), len(d)) for u, d in sa_raw}
        st = _unread_state
        if (st is not None and st["okey"] == okey and st["sver"] == sver and st["td_id"] == td_id
                and st["td_len"] == td_len and st["sa_id"] == sa_id and st["sa_ids"] == sa_cur):
            return st["ordered"]
        owner_of = users.owner_of
        td_now = dict(turn_done)
        sa_now = {u: dict(d) for u, d in sa_raw}
        sa_meta = {u: (id(d), len(sa_now[u])) for u, d in sa_raw}
        if (st is not None and st["okey"] == okey and st["td_id"] == td_id and st["sa_id"] == sa_id
                and len(td_now) >= len(st["td_prev"])
                and all(u in sa_meta and sa_meta[u][0] == oid and sa_meta[u][1] >= olen
                        for u, (oid, olen) in st["sa_ids"].items())):
            td_prev, td_pos, next_pos = st["td_prev"], st["td_pos"], st["next_pos"]
            by_owner = st["by_owner"]
            dirty: set[str] = set()
            ok = True
            if td_now != td_prev:
                added = 0
                changed: list[tuple[str, float]] = []
                for sid, at in td_now.items():
                    prev_at = td_prev.get(sid)
                    if prev_at is None:
                        added += 1
                        changed.append((sid, at))
                    elif at != prev_at:
                        if at < prev_at:
                            ok = False
                            break
                        changed.append((sid, at))
                if ok and len(td_prev) + added != len(td_now):
                    ok = False
                if ok:
                    for sid, at in changed:
                        if sid not in td_pos:
                            td_pos[sid] = next_pos
                            next_pos += 1
                        if o := owner_of(sid):
                            s = by_owner.setdefault(o, set())
                            if at > sa_now.get(o, {}).get(sid, 0):
                                if sid not in s:
                                    s.add(sid)
                                    dirty.add(o)
                            elif sid in s:
                                s.discard(sid)
                                dirty.add(o)
            if ok:
                for o, s in list(by_owner.items()):
                    if not s:
                        continue
                    mine = sa_now.get(o)
                    if not mine:
                        continue
                    gone = [sid for sid in s if td_now[sid] <= mine.get(sid, 0)]
                    if gone:
                        s.difference_update(gone)
                        dirty.add(o)
                ordered = dict(st["ordered"])
                for o in dirty:
                    s = by_owner.get(o)
                    if s:
                        ordered[o] = tuple(sorted(s, key=td_pos.__getitem__))
                    else:
                        ordered.pop(o, None)
                        by_owner.pop(o, None)
                _unread_state = {"okey": okey, "sver": sver, "td_id": td_id, "td_len": len(td_now),
                                 "sa_id": sa_id, "sa_ids": sa_meta, "td_prev": td_now, "td_pos": td_pos,
                                 "next_pos": next_pos, "by_owner": by_owner, "ordered": ordered}
                return ordered
        td_pos, by_owner = {}, {}
        for idx, (sid, at) in enumerate(td_now.items()):
            td_pos[sid] = idx
            if (o := owner_of(sid)) and at > sa_now.get(o, {}).get(sid, 0):
                by_owner.setdefault(o, set()).add(sid)
        ordered = {o: tuple(sorted(s, key=td_pos.__getitem__)) for o, s in by_owner.items() if s}
        _unread_state = {"okey": okey, "sver": sver, "td_id": td_id, "td_len": len(td_now),
                         "sa_id": sa_id, "sa_ids": sa_meta, "td_prev": td_now, "td_pos": td_pos,
                         "next_pos": len(td_now), "by_owner": by_owner, "ordered": ordered}
        return ordered


def side_states_many(whos: dict, scan: dict[str, str] | None = None) -> dict:
    """好几个人的 side_states 一起算：人名 → 状态表，每人的结果和单独调 side_states 一样，连顺序也一样（推送靠原文比有没有变）。
    扫好的状态点只过一遍，未读走按人维护的增量索引（_unread_lists），不再每趟把几万条 turn_done 逐个查归属。
    whos 的键就是各人的名字，所以查到的主人 o 在 whos 里时 whos[o] 就是主人自己，可见范围用 users.sees_own 的快路（结果同 can_see）"""
    owner_of, sees_own, archived = users.owner_of, users.sees_own, users.archived
    out = {name: api_gateway.listed_states(name) for name in whos}
    for sid, st in (side_scan() if scan is None else scan).items():
        if (o := owner_of(sid)) not in out or not sees_own(whos[o], sid) or sid in archived:
            continue
        if SIDE_RANK[st] > SIDE_RANK.get(out[o].get(sid), 0):
            out[o][sid] = st
    # 闲着的里面有没看过的内容：unread。游客不记看过没有，也就不给
    if any(whos):
        unreads = _unread_lists()
        for name in whos:
            if not name:
                continue
            me, mine_out = whos[name], out[name]
            for sid in unreads.get(name, ()):
                if sid not in mine_out and sees_own(me, sid) and sid not in archived:
                    mine_out[sid] = "unread"
    return out


def side_state_of(me: Who):
    """side_states(me) 的逐个查法：交回「会话编号 → 状态（闲着是 None）」的函数，查到的和从 side_states(me) 那整张表里取的一样。
    分身药丸、待办页只要几个会话的状态点，不用为它们把干完过的会话（所有人的，几万个）整个过一遍：
    分身药丸以前每次都整张算一遍（side_states），稳态里占全局锁一成多"""
    listed, scan = api_gateway.listed_states(me.name), side_scan()
    mine = seen_at.get(me.name, {}) if me.name else None

    def of(sid: str) -> str | None:
        st = listed.get(sid)
        if ((sc := scan.get(sid)) and users.owner_of(sid) == me.name and users.can_see(me, sid) and not users.is_archived(sid)
                and SIDE_RANK[sc] > SIDE_RANK.get(st, 0)):
            st = sc
        if (st is None and mine is not None and (at := turn_done.get(sid)) is not None and users.owner_of(sid) == me.name
                and at > mine.get(sid, 0) and users.can_see(me, sid) and not users.is_archived(sid)):
            st = "unread"
        return st
    return of


SIDE_FEED_GAP = 2    # 侧边栏推送多久扫一趟（秒）：状态点最多晚这么久，以前轮询是 3 秒
SIDE_BUSY_GAP = 30   # 名下有会话在跑的人，至多隔这么久提醒一次重取列表（别的会话在说话，时间和顺序要跟上；同以前 30 秒重取一次）
side_prev: dict = {"scan": None, "kids": {}}   # 上一趟扫到的状态点和子会话登记，比出哪些变了；None 是还没扫过（没人连着时也清掉）
side_user_last: dict[str, str] = {}   # 上一趟推给每个人的状态点原文：变了（含未读）说明有会话一轮干完，列表的顺序也要跟上
side_busy_at: dict[str, float] = {}   # 上次因为「名下有会话在跑」提醒这个人重取列表的时刻（time.monotonic）


def side_feed_msgs(whos: dict, scan: dict[str, str]) -> dict:
    """（线程里跑）每个人的状态点和冷热各做成一份推送原文：人名 → 原文。外部会话的状态要查库，所以不在事件循环里。
    全部会话只过一遍再分给各人（side_states_many、side_heat_many），连着的人多了也不跟着成倍地扫"""
    states, heats = side_states_many(whos, scan), side_heat_many(whos)
    return {name: json.dumps({"side": {"states": states[name], "heat": heats[name]}}, ensure_ascii=False) for name in whos}


async def side_feed_tick():
    """侧边栏随推送下发的一趟（watch 每 SIDE_FEED_GAP 秒开一趟，有带 side=1 的推送连接才开）：
    - 状态点：扫一遍全部标签页（side_scan），每人一份，和上次推给这条连接的不一样才推 {"side": …}，同 /api/side/status 的回答；
    - 分身药丸：子会话登记变了（开出、升级、拉进来、归档）或者子会话、孙会话的状态点变了，推 {"famDirty": [父会话、祖父会话]}，
      只推给看得到它们的人，前端正看着其中一个才重取 /api/tabs/…/family；
    - 侧边栏列表：名下有会话状态变了、子会话登记变了、点了置顶分组改名标签（side_touched），或者名下有会话在跑、离上次提醒过了 SIDE_BUSY_GAP，
      推 {"sideDirty": 1}，前端侧边栏开着才重取第一页。终端里新建的会话这里不知道，前端另外每 5 分钟兜底取一次"""
    conns = list(side_conns.items())
    scan, kids = side_scan(), subsessions.kids_map()
    prev_scan, prev_kids = side_prev["scan"], side_prev["kids"]
    side_prev.update(scan=scan, kids=kids)
    whos: dict = {}
    for _, me in conns:
        whos.setdefault(me.name, me)
    msgs = await asyncio.to_thread(side_feed_msgs, whos, scan)
    fam: set[str] = set()
    dirty = set(side_touched)
    side_touched.clear()
    if prev_scan is not None:   # 头一趟没有可比的，不提醒
        moved = {s for s in kids.keys() | prev_kids.keys() if kids.get(s) != prev_kids.get(s)}
        flipped = {s for s in scan.keys() | prev_scan.keys() if scan.get(s) != prev_scan.get(s)}
        for s in moved | flipped:
            for m in (kids, prev_kids):
                if p := m.get(s):
                    fam.add(p)
                    if g := m.get(p):   # 左上角第二颗药丸是孙会话
                        fam.add(g)
            if o := users.owner_of(s):
                dirty.add(o)
        for name, m in msgs.items():
            if name in side_user_last and side_user_last[name] != m:
                dirty.add(name)
    side_user_last.clear()
    side_user_last.update(msgs)
    now = time.monotonic()
    for s, st in scan.items():
        if st == "run" and (o := users.owner_of(s)) and o in whos and now - side_busy_at.get(o, 0) >= SIDE_BUSY_GAP:
            side_busy_at[o] = now
            dirty.add(o)
    for queue, me in conns:
        if queue not in side_conns:   # 这一趟算的工夫里断开了
            continue
        if (m := msgs.get(me.name)) and side_sent.get(queue) != m:
            side_sent[queue] = m
            send(queue, m)
        if fam and (seen := sorted(p for p in fam if users.can_see(me, p) and not users.is_archived(p))):
            send(queue, json.dumps({"famDirty": seen}))
        if me.name in dirty:
            send(queue, '{"sideDirty": 1}')


async def side_feed_safe():
    try:
        await side_feed_tick()
    except Exception as e:
        print(f"侧边栏推送那一趟出错：{type(e).__name__}: {e}\n{traceback.format_exc()}", flush=True)


# 回忆（sessions.py ls、grep 的抬头）是另一个进程，看不到内存里的标签页和驱动：后台循环每 LIVE_GAP 秒把此刻不闲着的网页对话
# （side_state：run / limit / error，和侧边栏的状态点同一个判断）连同时刻写进数据目录，变了就写、没变每 LIVE_BEAT 秒也重写一次报个平安，
# 回忆看时刻太旧（sessions.LIVE_STALE）就写明拿不到，不当成都闲着。未读不另写，回忆直接读 side_seen.json。只读实例不写
LIVE_FILE = DATA / "session_live.json"
LIVE_GAP, LIVE_BEAT = 3, 60
live_last = ("", 0.0)   # 上次写进去的内容和时刻（time.monotonic）


def note_live():
    global live_last
    states: dict[str, str] = {}
    for t in list(tabs.values()):
        if (st := side_state(t)) and SIDE_RANK[st] > SIDE_RANK.get(states.get(t.sid), 0):
            states[t.sid] = st
    text, now = json.dumps(states, sort_keys=True), time.monotonic()
    if text != live_last[0] or now - live_last[1] > LIVE_BEAT:
        diskq.rewrite(LIVE_FILE, json.dumps({"ts": time.time(), "states": states}))   # 写盘线程写，写不进去由它打日志
        live_last = (text, now)


class Seen(BaseModel):
    id: str   # 标签页编号（tab_id）


# 侧边栏置顶（手机上往右划一行露出主题色的底，松手就钉住或取消）：人 → 置顶的会话编号（tab_id）。
# 跟着网页账号存，哪台设备都一样，各人只管自己的；游客不能置顶。归档的、不归自己了的照样留在单子里，side_rows 列不出来也就不显示
PINS_FILE = DATA / "session_pins.json"
try:
    pins: dict[str, list[str]] = json.loads(PINS_FILE.read_text())
except (OSError, ValueError):
    pins = {}


class Pin(BaseModel):
    id: str        # 会话编号（侧边栏卡片的 id）
    pinned: bool


def session_titles(sids, snap: calls.Snapshot | None = None) -> dict[str, dict]:
    """账本里列会话用：会话编号 → 标题和路径（找不到文件的只给编号）。
    给了清点（账本页那次现清点）就从里面找文件、拿修改时间和大小：以前每个会话经小助手问一次在不在、两次大小和修改时间，
    名下几千个会话的人光这一步就要好几秒，账本本身只要零点几秒"""
    out = {}
    if snap is None:   # 没给清点（流量页这些）：在几秒内共用的那趟清点里找（users.shared_snapshot，最多晚 SNAP_TTL 秒）：calls.find 没找到就把整个环境三万多个文件重列一遍、结果不记，没有记录的会话每问一次列一次，8778 上占过一半全局锁
        snap = users.shared_snapshot()
    for sid in sids:
        hit = calls.find_in(snap, sid)
        if hit:
            with contextlib.suppress(OSError):
                st = snap.stats.get(str(hit)) if snap is not None else None
                mtime, size = (st[1], st[0]) if st else (hit.stat().st_mtime, None)
                out[sid] = {"title": titles.get(tab_id(hit)) or read_title(hit, mtime, size), "path": str(hit)}
    return out
