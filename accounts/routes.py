"""号和额度的接口：额度、本轮额度、手动刷新；挑号（推荐规则、新会话和压缩后用哪个号、下次用哪个号）、限额和冷却、预测拦截和拦下后的复核、换算系数自检，以及定时查额度、挑号的后台（换号的动作在 convo）（2026-11 从 server.py 拆出）"""
import asyncio
import itertools
import json
import math
import re
import time
import traceback
from collections import defaultdict
from fastapi import APIRouter, Depends, HTTPException
from core import api_calls, call_jobs, runtime, side, calls, hostfs, instance, notify
from accounts import routing, hot_slots
from private import isolation
from family import subsessions
from convo import heat
from tools import workflows
from ledger import users, reserve, traffic_quota
from core.instance import API_ENTRIES, REMOTE, REMOTE_GPT, base_account, web_account, CALL, PAID, plan_scale, week_scale, GPT, WEEK_ONLY, five_in_week, pts_per_five, account_family, EXPIRES, expired, week_end, owns, ADMINS_ONLY, admins_only, NO_AUTO
from ledger.users import Who
from datetime import datetime
from core.files import project_roots
from core.push import WatchRound, WatchState, watch_step
from core.quota import LANE_SHARE_GUESS, LIMIT_KEYS, QUOTA_DIR, can_pay, history_five, history_lock, lane_gone, lane_of, lane_out, lane_until, limit_hits, limit_until, quota, read_history, room_for, broken, broken_marks, probe_fails
from core.routes import ShowTestsBody
from core.runtime import AUTO, SWITCH_TEXT, config, hooks
from core.side import heat_last, save_seen, session_titles, tab_heat, turn_done
from core.tabs import Tab, tab_model, said_in, settings, tabs
from core.web import full_only, hidden_from, plain_sub, who

router = APIRouter()   # server.py 在原来这批接口的位置 include_router，注册顺序和拆之前一样


@watch_step("定时查额度")
async def watch_busy_probe(r: WatchRound, st: WatchState):
    if not config.readonly and r.now - st.at > BUSY_PROBE_GAP:   # 一直在跑也定时查额度（见 busy_probe）
        st.at = r.now
        try:
            busy_probe()
        except Exception as e:
            print(f"一直在跑的号定时查额度那一圈出错：{type(e).__name__}: {e}", flush=True)


@watch_step("挑号")
async def watch_route(r: WatchRound, st: WatchState):
    # 挑号（各号上的会话、冷了的会话下次用哪个号，见 route_tick）：同样另开任务，上一趟没跑完不开新的
    if r.now - st.at > ROUTE_GAP and not (st.job and not st.job.done()):
        st.at = r.now
        st.job = asyncio.create_task(route_tick())


NO_ACCOUNT = "现在没有能用的号，等额度恢复了再试"   # auto 一个能用的号都挑不出来时，发话、建会话就这样拦下
# 5 小时窗口用满大约等于本周额度的多少（FIVE_IN_WEEK）按实例配在 instance.py（各组的号拟合出来不一样）。
# 挑号、前端的 5 小时血条、预定额度都用它：本周快用完时，5 小时窗口剩得再多也只能用到本周剩的 ÷ 它
STALE_SECS = 3600   # 额度超过这么久没查过，挑号时照样算，但说明里要标出来

def room(snap: dict, now: float, account: str | None = None) -> tuple[tuple | None, str]:
    """一个号还能用多少：两个窗口都换算成本周额度的百分点（5 小时剩的 × 这个号的 five_in_week、本周剩的），取较小的那个；
    一样多时（比如几个号的 5 小时窗口都刚重置）再比本周剩的。返回可以直接比大小的元组，两个窗口都没查到就是 None。
    snap 要先经 reserve.decorate：别人订掉的部分（hold）当成已经用掉，和界面上写的剩余是同一个数；已过重置时间的窗口按满的算。
    第二项是写进日志、给开发者看的依据，不上界面。"""
    F, W = reserve.rest(snap.get("five_hour"), now), reserve.rest(snap.get("seven_day"), now)
    if F is None and W is None:
        return None, "还没查到额度"
    rest = [x for x in (None if F is None else F * five_in_week(account), W) if x is not None]
    why = "，".join(f"{label}剩 {x:.0f}%" for x, label in ((F, "5 小时"), (W, "本周")) if x is not None)
    ts = max((snap.get(k) or {}).get("ts") or 0 for k in ("five_hour", "seven_day"))
    if ts:
        mins = int((now - ts) // 60)
        why += f"，{mins // 60} 小时 {mins % 60} 分钟前查的（有点旧了）" if now - ts > STALE_SECS else f"，{mins} 分钟前查的"
    return (round(min(rest), 3), W or 0), why


# 挑号要知道每个号上有哪些会话、各自闲了多久（routing.need 查表用），后台每 ROUTE_GAP 秒算一次（route_scan）
route_load: dict[str, list[tuple[str, float]]] = {}   # 底层号 → [(会话编号, 最后一次主线调用的时刻)]，12 小时以内在这个号上调用过的
route_last: dict[str, float] = {}   # 会话编号 → 最后一次主线调用的时刻（同上，12 小时以内的）


def route_rows(me: Who, paid_ok: bool, environment: str | None, family: str = "claude",
               sid: str | None = None, model: str | None = None) -> list[dict]:
    """auto 的排法（推荐规则），从先到后每个号一行 {account, key, U, why}：
    这个人自己有先用的预定、血条右边此刻有蓝条的号整组排最前，此刻付不起的限量号整组排在后面，组里、组外都按 routing.rank 排：
    预测余量 H（此刻能用的，减掉号上各会话到这个号窗口重置前的预计用量，再减掉正在挑号的这个会话自己的）不为负、
    作废压力 U（本周剩的平均每小时至少要用多少才不作废）不低于 0.3 倍满速的号在前、U 大的先，其余按 H 大的先；
    用光了的排在能用的后面，没查到额度的排在最后。
    sid 是正在挑号的会话：它自己不算进号上的会话，按它闲了多久查自己的用量；新会话是 None，按新会话开头的用量算。
    用光了的号排在后面、照样列着：都用光了挑出来的那个由预测拦截拦下，说明里写着几点恢复。
    model 是要用的模型（不知道是 None）：这个模型单独的那份本周额度用完了的号（Fable 那一栏，lane_out）对它来说就是用光了，排进用光的那组。
    号本来就都要花钱，限量号照样挑；游客、无主会话、余额透支的人用不了限量号（除非在那个号上手里还有预定的蓝，
    或者他就是这个号的号主，和 check_paid 一样），这些号整组排在后面，不剔掉；
    别人订掉的部分算成已经用掉（被别人订光的就是用光了）。共用环境不挑留给独立环境的集中登录号
    （isolation.private_only，标了 shared 的集中登录号两边都挑），独立环境只挑支持它的号（和前端 accountGroups 一样）。
    family 是只在哪一家的号里挑（instance.account_family）：新建会话只挑 Claude 号，自动切号按当前的号是哪一家就只在那一家里挑。
    why 是写进日志、给开发者看的依据，不上界面；key 也交给前端排账号表（/api/quota 的 route）。"""
    now, snaps = time.time(), quota(limit=0)["accounts"]
    seen = json.loads(json.dumps(snaps))   # 给这个人看的那份（扣掉别人的预定）；算蓝要用没扣过的原样
    reserve.decorate(seen, me.name, now)
    private, iso, solo = environment == "private", isolation.accounts(), isolation.private_only()
    # 正在挑号的会话闲了多久（分钟）：新会话是 None；给了编号却不在 route_last 里的，是 12 小时以上没调用过了，预计用量按 0 算
    own_idle = None if not sid else (now - route_last[sid]) / 60 if sid in route_last else math.inf
    # 热会话名额按谁算（同 hot_slots.gate 的调用处）：已有的会话按它的归属用户，新会话按挑号的这个人
    payer = (users.owner_of(sid) if sid else None) or me.name
    out = []
    for a in runtime.ACCOUNTS:
        # 只挑 family 这一家的号：自动挑号不该悄悄把新会话换成另一家的模型（GPT 号、API 号要用就自己选），
        # 自动切号也只能在同一家的号之间换，GPT 号、DeepSeek 号不切到 Claude 号，反过来也不行
        if a in runtime.BANNED or account_family(a) != family or a in API_ENTRIES or (a not in iso if private else a in solo) \
                or hidden_from(me, a) or expired(a, now):   # 查看器账号专属的号只给查看器账号挑；过了登记到期时刻的号不挑（instance.expired）
            continue
        # 这个人此刻付不起的限量号不剔掉，整组排在付得起的后面（用户反馈余额是 0 也要有挑好的号）：
        # 一个付得起的都没有时照样挑出最宽裕的那个，新会话页上看得到它，发话时由 check_paid 说清为什么用不了
        cant = a in PAID and not paid_ok and not owns(me.name, a) \
            and not (me.name and reserve.blue_left(me.name, a, snaps.get(a) or {}, now) > 0)
        snap = seen.get(a) or {}
        _, why = room(snap, now, a)
        week, fh = snap.get("seven_day") or {}, snap.get("five_hour") or {}
        # 这个人在这个号上有设成先用的预定、此刻血条右边画着蓝条的（reserve.split 的 ff + wf，和 quota.js 画血条同一个口径，
        # 只有本周限额的号拿本周当 5 小时、系数按 1），整组排在最前，组里照下面的规矩排
        F5 = reserve.rest(week if a in WEEK_ONLY else fh, now)
        W = reserve.rest(week, now)
        k = 1 if a in WEEK_ONLY else five_in_week(a)
        sp = reserve.split(F5, W, snap["mine"], k=k) if F5 is not None and snap.get("mine") else None
        front = bool(sp) and sp["ff"] + sp["wf"] > 0.05
        if front:
            why += "，自己有先用的预定"
        # 都换成这个号 5 小时额度的百分点：本周剩的 ÷ five_in_week。没有 5 小时限额的号（WEEK_ONLY）只看本周：
        # GPT 的系数按 1（只和同一家的 GPT 号比）；Claude 的（quota_of 的 week_only）要和别的 Claude 号比，
        # 照样 ÷ five_in_week 换成 Pro 的 5 小时百分点，不然本周的百分点会被当成 5 小时的、显得少了七倍多
        kr = 1 if a in WEEK_ONLY and a in GPT else five_in_week(a)
        rest = [x for x in (None if a in WEEK_ONLY else F5, None if W is None else W / kr) if x is not None]
        key, U = (3, 0), 0.0   # 没查到额度的排在最后（用光了的是 2，见 routing.rank）
        if rest:
            # 本周额度到头的时刻：已经过了的（新的一周还没读到）按 7 天一轮往后推；订阅在那之前就到期的按到期时刻（week_end），
            # 已经到期的照旧按重置时刻。不知道的当作不急（作废压力 0）
            at = week.get("resets_at") or math.inf
            while at <= now:
                at += 7 * 86400
            if (end := week_end(a, at)) > now:
                at = end
            hours = (at - now) / 3600
            # 离 5 小时窗口重置还有几分钟：窗口没开、已过重置时刻的按整整一个窗口算（定时开窗以后窗口一般都开着）
            reset = fh.get("resets_at") or 0
            tau = (reset - now) / 60 if a not in WEEK_ONLY and reset > now else routing.WINDOW_MIN
            p5 = pts_per_five(a)
            load = sum(routing.need((now - t) / 60, tau, p5) for s, t in route_load.get(a, ()) if s != sid)
            left = W / kr if W is not None else min(rest)
            key, how = routing.rank(min(rest), load, routing.need(own_idle, tau, p5), left, hours, plan_scale(a))
            U = routing.pressure(left, hours)
            why += "，" + how
        if model and lane_out(a, model, now, snaps.get(a) or {})[0]:
            key, U = (2, 0.0), 0.0
            lane = lane_of(model)
            why += f"，这个号没有 {lane.title()} 的额度" if lane_gone(a, lane, snaps.get(a) or {}) else f"，{lane.title()} 单独的本周额度用完了"
        if hot_slots.check(sid, a, payer, now):
            # 热会话名额（accounts/hot_slots.py）：这个会话此刻在这个号上占不到名额，挑了也会被拦下，对它就当这个号用光了（同上面的 lane_out），
            # 自己先用的预定也不往前提（同一个人在某号上已经占满名额时，新会话、冷了回来的会话不再自动挑到该号）
            key, U, front = (2, 0.0), 0.0, False
            why += "，热会话名额满了"
        if (bad := broken(a, now)) or base_account(a) in probe_fails:
            # 号用不了、或者最近一次查额度失败（读数是旧的，看着满也不可信）：排到最后，自己先用的预定也不往前提
            key, U, front = (3, 0.0), 0.0, False
            why += "，刚回不了话" if bad else "，最近一次查额度失败"
        out.append({"sort": (not front, cant, *key), "account": a, "key": key, "U": U,
                    "why": f"{why}（这个人付不起这个限量号）" if cant else why})
    out.sort(key=lambda x: x["sort"])   # 排序是稳定的：一样的保持账号表的顺序
    return out


def auto_ranked(me: Who, paid_ok: bool, environment: str | None, family: str = "claude",
                sid: str | None = None, model: str | None = None, pick: bool = True) -> list[tuple[str, str]]:
    """auto 的排法（route_rows），每个带上依据 [(号, 依据)]。新建会话的自动挑号（auto_account）、冷了回来和压缩后重新挑号
    （next_pick、compact_pick）和被拦下时的自动切号（switch_target）用的都是它。
    pick 为真（自动挑号）时跳过不参加自动挑号的号（instance.NO_AUTO）；只是列出能指名的号（ccsub 号）时传 False。"""
    return [(r["account"], r["why"]) for r in route_rows(me, paid_ok, environment, family, sid, model)
            if not (pick and r["account"] in NO_AUTO)]


def web_ranked(me: Who, paid_ok: bool, environment: str | None, family: str = "claude",
               sid: str | None = None, model: str | None = None, pick: bool = True) -> list[tuple[str, str]]:
    """按底层容量排序后换成网页入口；网关仍使用 auto_ranked 的真实号，不把回环当第二个订阅。"""
    return [(web_account(a), why) for a, why in auto_ranked(me, paid_ok, environment, family, sid, model, pick)
            if web_account(a) not in runtime.BANNED]


def auto_account(me: Who, paid_ok: bool, environment: str | None, sid: str | None = None,
                 model: str | None = None) -> tuple[str | None, str]:
    """auto：按推荐规则挑这个人此刻能用的号（auto_ranked 的第一个），sid 是正在挑号的会话（新会话是 None），model 是要用的模型（不知道是 None）。
    一个都没有就是 None，不拿用不了的号顶上。"""
    if ranked := web_ranked(me, paid_ok, environment, sid=sid, model=model):
        return ranked[0][0], f"自动挑了 {ranked[0][0]}：{ranked[0][1]}"
    return None, "没有能用的号"


switched_n = itertools.count(1)


def may_switch(sid: str | None, forced: bool = False) -> bool:
    """这个会话能不能自动换号（被拦下时切号、压缩后重新挑号、冷了以后重新挑号）：顶层会话一律能，没有开关
    （自动切号始终开启、所有人一致，界面上不设开关；以前存下的「关」不认，见 ledger/users.py 读用户表那里）；
    挂在别的会话下面的不换（分身、从头开的子会话都算，subsessions.parent_of）。
    分身和父会话、别的分身的缓存都在同一个号上，自动换号就是把冷的上下文整段重写一遍；从头开的子会话也一样不换（子会话额度用完就停下），
    由开它的会话管：额度用完就停下，汇报马上转回开它的会话、写明是额度停的和怎么接手（subsessions.TAKE_OVER、FRESH_LIMIT），
    由那边决定换号接手还是等额度。升级成顶层会话（ccsub up）以后照普通会话的规矩换。
    forced：传话加了 --force（family.routes.relay → convo.routes.hand_over），是开它的会话（或用户明确要求）认下整段重写、显式接手，
    分身、子会话也换（带强制就是允许切号，冷了无需固守原号）。"""
    return bool(forced or not (sid and subsessions.parent_of(sid)))


def compact_pick(tab: "Tab", me: Who) -> str | None:
    """上下文压缩以后的第一轮发话（记录里的压缩分界比上一轮发话时多了）：按新建会话同一套挑号（default_account，
    auto 时先用的预定优先、再挑最宽裕的）重新挑一次，挑出来的和现在用的不一样就返回它。
    压缩后上下文整段换成了摘要，这一轮的缓存本来就要重写，换号不会多写多少。挂在别的会话下面的分身、子会话不换（may_switch，规矩简单：一律不自动换号）。
    这个标签页头一回发话（查看器刚启动、或标签释放后重新打开）只记下数到几、不换：不知道之前那几次压缩以后发没发过话。"""
    n, seen = tab.session.compacts, tab.compacts_seen
    tab.compacts_seen = n
    # aws 会话（Amazon Quick）绑定在号上的上游会话里，不自动换号（同 switch_target）：用户的默认号也是 aws 号时，压缩后也不换过去
    if tab.account in API_ENTRIES or account_family(tab.account) == "awsquick" or seen is None or n <= seen or not may_switch(tab.sid):
        return None
    if k := tab.session.calls_after_compact:
        # 压缩发生在一轮中间（自动压缩），压缩完 CLI 已经接着发过请求，压缩后的上下文已经写进了现在这个号的缓存：
        # 这时再换号不是「本来就要重写」，而是把重建好的缓存整段丢掉，所以不换
        print(f"[压缩后重新挑号] 会话 {tab.sid}：压缩后已在 {tab.account} 上接着发了 {k} 次请求，缓存建在这个号上，不换", flush=True)
        return None
    to, why = default_account(me, users.paid_ok(me, tab.sid), "private" if isolation.for_sid(tab.sid) else None, tab.sid, tab_model(tab))
    if not to or to == tab.account:
        return None
    if account_family(to) != account_family(tab.account):   # 不换到另一家的号，同 switch_target
        print(f"[压缩后重新挑号] 会话 {tab.sid}：挑了 {to}，和现在的 {tab.account} 不是同一家的号，不换", flush=True)
        return None
    print(f"[压缩后重新挑号] 会话 {tab.sid}：{tab.account} → {to}（{why or '按设置'}）", flush=True)
    return to


def default_account(me: Who = users.NOBODY, paid_ok: bool | None = None,
                    environment: str | None = None, sid: str | None = None, model: str | None = None) -> tuple[str | None, str]:
    """新会话（和没选过号的会话）用哪个号，以及为什么（为什么只写进日志、给开发者看，不上界面）。
    登录的人看自己设的（没设就是 auto，users.user_default），游客看全局设置：固定某个号，或 auto 挑额度最宽裕的（auto_account，挑不出来是 None）；
    没设、或设的号现在用不了，就用启动参数 --account。paid_ok 为 False（游客、无主会话、余额透支）时设的限量号也算用不了，
    除非这个人就是那个号的号主（花的钱流回他自己，不按余额拦）。
    environment 是新会话的运行环境（shared / private），只影响 auto 在哪些号里挑；sid 是给哪个已有的会话重新挑（新会话是 None，见 route_rows）。"""
    if config.readonly:
        return config.account, ""
    if paid_ok is None:   # 没说是哪个会话：按新建会话算
        paid_ok = users.paid_ok(me)
    want = web_account(users.user_default(me) or settings.get("defaultAccount"))
    if want == AUTO:
        return auto_account(me, paid_ok, environment, sid, model)
    fallback = web_account(config.account)
    if want in PAID and not paid_ok and not owns(me.name, want):
        why ="游客不能用" if me.name is None else "会话没有主人或余额透支了"
        return fallback, f"设的 {want} 是限量号，{why}，先用启动时的 {fallback}"
    if want and hidden_from(me, want):
        return fallback, f"设的 {want} 只给查看器账号，先用启动时的 {fallback}"
    if want and want in runtime.ACCOUNTS and want not in runtime.BANNED:
        return want, ""
    if want:
        return fallback, f"设置的 {want} 现在用不了（{runtime.BANNED.get(want, '没有这个号')}），先用启动时的 {fallback}"
    return fallback, ""


hooks.default_account = default_account   # 登记给 core（runtime.hooks）：Tab 和配置接口用它定没选过号的会话用哪个号


@router.get("/api/quota/{account}/round")
def quota_round(account: str, me: Who = Depends(who)):
    """本轮额度只给登录用户；隐藏会话在后端按所属人合并，不下发明细。"""
    from accounts import quota_round as rounds
    if not me.name:
        raise HTTPException(401, "请登录后查看本轮额度")
    from accounts import agy_pool
    if agy_pool.is_pool(account):
        # 反重力号的额度池（agy_pool）：看得见、能用这个号才给；读数是这个池的两栏，没有 5 小时栏的池（WEEK_ONLY）照「最近 5 小时」统计
        from core.quota import account_quota
        agy_pool.check_access(me, account)
        snap = account_quota(account, time.time())
        if not snap and agy_pool.reading(agy_pool.base_of(account)):
            # 读数里根本没有这个池（例如免费档只报了 Gemini 本周一栏）：直接写明，不写「请稍后重试」让人一直等
            return {"account": account, "status": "empty", "reset": None, "remaining": None, "slices": [],
                    "message": f"这个号的额度读数里没有 {agy_pool.POOLS[agy_pool.split(account)[1]]} 这一栏"}
        return rounds.current(me, account, snap, session_titles)
    account = base_account(account)
    if account not in runtime.ACCOUNTS or hidden_from(me, account):
        raise HTTPException(404, "未找到该账号")
    q = quota(limit=0)
    snap = q["accounts"].get(account) or {}
    balance = q["balances"].get(account) or {}
    if "five" in balance:
        snap = {"five_hour": {"used_percentage": balance.get("five"), "resets_at": balance.get("five_reset"),
                              "ts": balance.get("ts")}}
    return rounds.current(me, account, snap, session_titles)


@router.get("/api/quota")
def get_quota(limit: int = 50, me: Who = Depends(who)):
    """给这个人看的额度：别人预定的部分算成已经用掉（five_hour.hold、seven_day.hold），自己的预定在 mine 里画蓝条
    （见 reserve.decorate）。其余同 quota。"""
    q = quota(limit)
    q["roundUsage"] = True
    q["configVersion"] = instance.VERSION   # 配置热重读认下过改动就变：前端看到变了重新要号表（app.js），不用刷新页面
    reserve.decorate(q["accounts"], me.name, time.time())
    # route：新建会话时各号的先后（route_rows 的 key），前端账号表照它排（quota.js 的 rankKey）；旧后端不给，前端照旧按血条自己排
    q["route"] = {} if config.readonly else \
        {web_account(r["account"]): list(r["key"]) for r in route_rows(me, users.paid_ok(me), None)}
    for name, entry in API_ENTRIES.items():
        q["accounts"][name] = q["accounts"].get(entry["account"], {})
    q["expires"] = {**q["expires"], **{name: EXPIRES[e["account"]] for name, e in API_ENTRIES.items()
                                        if e["account"] in EXPIRES}}
    if not me.admin and ADMINS_ONLY:   # 查看器账号专属的号：别人看到的额度、到期、限额记录里都不出现
        for key in ("accounts", "expires", "balances", "peak"):
            q[key] = {a: v for a, v in q[key].items() if not admins_only(a)}
        q["log"] = [e for e in q["log"] if not admins_only(e.get("account"))]
    # 热会话名额（hot_slots.quota_extra）排到最后补：它只给 q 里已经有的号补 hotSlots，反重力号的 agyQuota 是 acp_viewer 启动时
    # 追加到列表末尾的，排在它前面就会漏掉反重力号。按模块名认，热更新换了函数对象也照样排到最后
    for f in sorted(QUOTA_EXTRA, key=lambda f: getattr(f, "__module__", "") == "accounts.hot_slots"):
        f(q, me)
    return q


quota_lock = asyncio.Lock()
probe_locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)   # 同一个号同时只跑一个 /usage
last_probe: dict[str, float] = {}   # 号 → 上次查 /usage 的时间
probe_waiting: set[str] = set()     # 已经排好一次延后自动查的号
AUTO_PROBE_GAP = 180   # 自动查同一个号至少隔这么久
def promo_version(q: dict, me: Who):
    """号主折扣的版本（reserve.owner_promo_version）：前端每分钟取额度时看到变了就重新要 /api/me（app.js），
    号主改了折扣，别人开着的页面上特惠标签不用刷新就跟着变。手写特惠在配置里，改了走热重读的 configVersion。"""
    q["promoVersion"] = reserve.owner_promo_version()


# get_quota 拼好以后依次调 f(q, me) 往 q 里补：号主折扣的版本（promo_version），别的引擎的号（convo.acp_viewer.install 登记，8777 的反重力号）；
# refresh_quota 同时跑 REFRESH_EXTRA 里的 async 函数，各自返回 {号名: 出错原因}，并进 errors
QUOTA_EXTRA: list = [promo_version, hot_slots.quota_extra]   # hot_slots.quota_extra：限额的号补上热会话名额（hotSlots）
REFRESH_EXTRA: list = []


async def probe_account(account: str, source: str):
    if account in REMOTE or account in REMOTE_GPT:
        return None   # 远端回环和远端 GPT 的额度不在这边查，要看就去那边看
    account = base_account(account)
    from accounts.usage_probe import probe
    async with probe_locks[account]:
        t0 = last_probe[account] = time.time()
        try:
            got = await probe(account, QUOTA_DIR, source)
        except Exception as e:
            # 查不到：读数还停在上一次查成功的时候，号可能已经坏了（封号、登录到期、代理断了）。记下来，挑号把它排到最后（route_rows），
            # 隔 PROBE_FAIL_RETRY 再查（busy_probe），查成功就回到原来的位置
            probe_fails[account] = (time.time(), f"{type(e).__name__}: {e}"[:300])
            raise
    probe_fails.pop(account, None)
    if (m := broken_marks.get(account)) and m[2] == "auth" and m[0] < t0:
        # 登录又查得动了（有人重新登录了这个号）：认证失败记的那一停当场放开。
        # 连不上、欠费的照旧等到时刻：/usage 查得动不说明对话发得出去（欠费的号查余额照样成功）
        broken_marks.pop(account, None)
        print(f"[号用不了] {account} 记下认证失败以后又查得到额度了，放开", flush=True)
    if got is not None:   # 新读数到了：顺手核一下换算系数（coef_check），核不了只是少一次自检
        asyncio.create_task(asyncio.to_thread(coef_check_safe, account))
    return got


def coef_check_safe(account: str):
    try:
        coef_check(account)
    except Exception as e:
        print(f"[换算系数自检] {account} 没核成：{type(e).__name__}: {e}", flush=True)


def after_turn(d: runtime.Driver):
    """网页对话一轮结束：按这个驱动的号记下这一轮的每次调用，再自动查一次这个号的限额百分比；
    记下这个会话干完的时刻（侧边栏的未读，见 turn_done）。"""
    tab = next((t for t in tabs.values() if t.driver is d), None)
    sid = tab.sid if tab else d.session_id
    turn_done[sid] = time.time()
    save_seen()   # 写不进去由写盘线程在服务输出里说；记不下来只是重启后侧边栏少一颗未读点
    # 是子会话的话，记下它最后说的话，等着报回父会话（sub_tick）；blocked 说明这一轮是被额度拦下停的（预测拦截、上游报了限额、同组一起停），
    # 汇报里写明到达限额那一行、引它停下前说的话（不引那条断线报错），附上怎么接手。别的原因拦下的（预测出错、没有单价）照出错报
    quota_stop = d.blocked and getattr(d, "block_kind", "") in QUOTA_KINDS
    # 完工提醒（core/notify.py）：顶层会话一轮做完，提醒会话所属用户（页面在前台推左上角的药丸，在后台推系统通知）。出错只记一行，不耽误下面的收尾
    notify.turn_ended(tab, "limit" if quota_stop else "error" if (d.error or (d.last_reply or {}).get("error")) else "done", d.last_reply)
    # 传给它、还没确认进记录的话（say_watch 每 SAY_GAP 秒才看一次）：停下这一刻先核对，进了的这一轮就是回话，不能因为还没轮到核对就漏收
    if tab and (waiting := subsessions.unlanded(sid)):
        try:
            tab.session.poll()
            for rid, text, at in waiting:
                if said_in(tab, text, at):
                    subsessions.relay_landed(rid)
        except OSError as e:
            print(f"会话 {sid} 停下时核对传话进没进记录出错，交给 say_watch 接着看：{e}", flush=True)
    subsessions.turn_ended(sid, d.last_reply, (limit_line(d.blocked) or True) if quota_stop else False)
    path = tab.session.path if tab else None
    sid, account = d.session_id, d.account
    # 没开着标签页的（子会话、包装 SDK 的会话）要 calls.find 找记录：索引里没有时要经小助手重列整个环境，放进线程里找，不卡事件循环
    mids = dict(getattr(d, "_mid_times", {})) or {m: time.time() for m in getattr(d, "mids", ())}
    async def remember():
        while True:
            try:
                p = path or await asyncio.to_thread(calls.find, sid)
                if p:
                    await asyncio.to_thread(call_jobs.record, p, account, api_calls.web_source(account), mids)
                return
            except OSError as e:
                print(f"会话 {sid} 的调用补记尚未排入：{e}；保留后重试", flush=True)
                await asyncio.sleep(2)
    asyncio.create_task(remember())
    asyncio.create_task(auto_probe(d.account))


def note_mid(d: runtime.Driver, mid: str):
    """网页对话的 CLI 一发出请求，就记下这次调用是驱动的号发的（见 api_calls.note）。"""
    account, source, sid = d.account, api_calls.web_source(d.account), d.session_id
    if not hasattr(d, "_mid_times"):
        d._mid_times = {}
    at = d._mid_times.setdefault(mid, time.time())
    async def run():
        while True:
            try:
                await asyncio.to_thread(call_jobs.note, mid, account, source, sid, at)
                return
            except OSError as e:
                print(f"记回复编号 {mid} 是 {account} 发的暂未成功：{e}；保留后重试", flush=True)
                await asyncio.sleep(2)
    asyncio.create_task(run())


async def auto_probe(account: str):
    """离上次查不到 AUTO_PROBE_GAP 秒就等到够了再查，这期间又结束的轮次共用这一次。"""
    if account in runtime.BANNED or account in REMOTE or account in REMOTE_GPT or account in probe_waiting:
        return
    probe_waiting.add(account)
    try:
        await asyncio.sleep(max(0, last_probe.get(account, 0) + AUTO_PROBE_GAP - time.time()))
        await probe_account(account, "usage-auto")
    except Exception as e:
        print(f"自动查 {account} 的限额百分比失败：{e}", flush=True)
    finally:
        probe_waiting.discard(account)


# limit_hits：号 → 上游上次报限额的时刻（chat.Driver._upstream_limit；放在 core.quota，cooling_until 要用）。上游刚拒过的号，读数说还有余量也不可信（那次拒绝就是在读数说还有的时候发生的），
# 这么久之内不当自动切号的目标：不然 A 被拒切到 B、B 被拒又按 A 的读数切回 A，能一直来回空转。和 AUTO_GO_MIN_GAP 同一个考虑。
# 被拒以后限额窗口真的重置过、此刻读数没有哪一栏用满的，不等满这么久就放开（core.quota.refilled）
LIMIT_AVOID = 1800      # 一次最多停这么久（上游给的再长也截到这里）
LIMIT_UNKNOWN = 0       # 上游没说停多久就不停：号可能只是被瞬时拒了一下，锁住它比空转更糟


def cool(account: str, wait: float | None = None):
    """号被上游拒了：停一段。上游说了停多久就按它说的（retry-after），没说就按 LIMIT_UNKNOWN。
    网页和对外接口共用这一处，不能一边半小时、一边按上游。"""
    account = base_account(account)
    now = time.time()
    limit_hits[account] = now          # 被拒的时刻：cooling_until 拿它判这以后窗口重置过没有（core.quota.refilled）
    limit_until[account] = now + min(LIMIT_UNKNOWN if wait is None else max(0.0, wait), LIMIT_AVOID)


LANE_HIT_RE = re.compile(r"(?i)\b(fable|sonnet|opus|haiku) limit\b")
def lane_of_text(text: str | None) -> str | None:
    """限额提示点名的那一栏（上游的「You've reached your Fable limit」、limit_block 写的「Fable limit reached」），不是这种是 None"""
    m = LANE_HIT_RE.search(text or "")
    return m[1].lower() if m else None


def lane_rest(account: str, lane: str, snap: dict, now: float) -> float | None:
    """那一栏还剩多少，换成本周额度的百分点（Pro 的 1%，和 seven_day 同一个单位）：那一栏剩的 × 它占本周额度的几成（share，lane_share 估的）
    × 本周的倍数（week_scale）。没有这一栏的读数是 None"""
    w = (snap.get("lanes") or {}).get(lane)
    if not w or w.get("used_percentage") is None:
        return None
    used = 0.0 if w.get("resets_at") and w["resets_at"] <= now else w["used_percentage"]
    return max(0.0, 100 - used) * (w.get("share") or LANE_SHARE_GUESS) * week_scale(account)


def lane_head(lane: str, at: float | None, now: float) -> str:
    """照官方写法的那一栏用满的开头（「Fable limit reached ∙ resets Nov 18, 8:59pm」）"""
    return f"{lane.title()} limit reached" + (f" ∙ resets {en_time(at, now)}" if at else "")


def drv_model(d) -> str | None:
    """驱动现在用的模型：网页上选的，没选（用会话原来的）就看它最近一次主线请求里上游报的模型"""
    return getattr(d, "model", None) or ((getattr(d, "last_use", None) or {}).get(None) or {}).get("model") or None


def upstream_limit(d: runtime.Driver):
    """上游报了限额：记下时刻，当场重查这个号的额度（不等 AUTO_PROBE_GAP，/usage 不花额度）。
    别的会话挑号、这个会话额度恢复后自动继续（resets_of）都要按新读数来，上一次读数正是没看出它已经满了的那个"""
    # CLI 报的限额（5 小时、本周用满）是真用完了，不是瞬时拒绝，查不到要停多久就按 LIMIT_AVOID 停半小时，不按 LIMIT_UNKNOWN：
    # 按 0 停等于不停，读数还说有余量时 switch_target 会在两个都被拒的号之间来回切。号在这半小时里重置了就提前放开（core.quota.cooling_until）。
    # 只拒了某个模型的（「You've reached your Fable limit」，那个模型单独的本周额度用满）只停这个号上的这个模型（lane_until），
    # 号照常给别的模型用；停多久同样按 LIMIT_AVOID，重查回来的读数说那一栏满了，就由读数管到它重置
    if lane := lane_of_text(getattr(d, "upstream_why", "")):
        now = time.time()
        lane_until[(base_account(d.account), lane)] = (now, now + LIMIT_AVOID)
    else:
        cool(d.account, LIMIT_AVOID)

    async def run():
        try:
            await probe_account(d.account, "usage-limit")   # 正在查的话等它查完再查一次：那次可能是在被拒之前开始的
        except Exception as e:
            print(f"上游报了限额，重查 {d.account} 的额度失败：{e}", flush=True)
    asyncio.create_task(run())


# 号用不了（core.quota.broken_marks）停多久：登录失效、欠费多半自己好不了，停得久，期间有人重新登录、查得到额度了就提前放开（probe_account）；
# 连不上多半是代理或链路的事，停一会儿再让会话去试
BROKEN_AVOID = {"auth": 6 * 3600, "billing": 6 * 3600, "network": 600}
BROKEN_NAMES = {"auth": "认证失败", "billing": "欠费", "network": "连不上"}


def mark_broken(account: str, kind: str, why: str):
    """记下这个号用不了（chat.Driver._upstream_broken 经 upstream_broken 调）：BROKEN_AVOID 之内 limit_block 拦它、自动切号不挑、挑号排最后"""
    account = base_account(account)
    now, span = time.time(), BROKEN_AVOID.get(kind, 600)
    broken_marks[account] = (now, now + span, kind, (why or "").strip()[:500])
    print(f"[号用不了] {account} {BROKEN_NAMES.get(kind, kind)}，{span // 60} 分钟内不发、不挑：{(why or '')[:200]}", flush=True)


def upstream_broken(d: runtime.Driver, kind: str, why: str):
    """驱动看到这个号回不了话（认证失败、欠费、连着几轮连不上）：记下（mark_broken），当场重查一次额度（查不动就进 probe_fails）。
    拦下由驱动自己做（block_kind 是 account），切号照上游报了限额一样由 switch_tick 等这一轮停下再换"""
    mark_broken(d.account, kind, why)

    async def run():
        try:
            await probe_account(d.account, "usage-auto")
        except Exception as e:
            print(f"{d.account} 记成用不了以后重查额度也失败：{e}", flush=True)
    asyncio.create_task(run())


@router.post("/api/quota/refresh", dependencies=[Depends(full_only)])
async def refresh_quota(me: Who = Depends(who)):
    """手动刷新额度：能用的号同时各开一次交互界面跑 /usage（不发消息、不花额度），结果记进 quota/。
    一个号大约十秒；同一时间只跑一次。"""
    if quota_lock.locked():
        raise HTTPException(409, "正在刷新，请稍候")
    async with quota_lock:
        names = [a for a in runtime.ACCOUNTS if a not in runtime.BANNED and a not in API_ENTRIES
                 and a not in REMOTE and a not in REMOTE_GPT]
        got, extra = await asyncio.gather(asyncio.gather(*(probe_account(a, "usage") for a in names), return_exceptions=True),
                                          asyncio.gather(*(f() for f in REFRESH_EXTRA), return_exceptions=True))
    errors = {a: str(r) for a, r in zip(names, got) if isinstance(r, BaseException)}
    for r in extra:   # 挂进来的别的引擎（反重力号）：整个查不了也写进 errors，不当成没有
        errors.update({"反重力": str(r)} if isinstance(r, BaseException) else r)
    return {**get_quota(me=me), "errors": errors}


def en_time(ts: float, now: float) -> str:
    """照官方限额提示的写法：当天的「3:40pm」「3pm」，不是当天的带上「Oct 14, 」。"""
    d = datetime.fromtimestamp(ts)
    ap, h = ("am" if d.hour < 12 else "pm"), d.hour % 12 or 12
    t = f"{h}:{d.minute:02d}{ap}" if d.minute else f"{h}{ap}"
    return t if d.date() == datetime.fromtimestamp(now).date() else f"{d.strftime('%b')} {d.day}, {t}"


def pct(x: float) -> str:
    """给人看的百分点：小的多留一位，免得「要用 0.1%、只能用 0.1%」看不出差在哪。"""
    return f"{x:.2f}%" if x < 10 else f"{x:.1f}%"


def limit_head(snap: dict, sp: dict, now: float) -> str:
    """仿照官方写的到达限额那一行的开头。"""
    five, week = snap.get("five_hour") or {}, snap.get("seven_day") or {}
    if sp["weekBound"] and week.get("resets_at"):
        return f"Weekly limit reached ∙ resets {en_time(week['resets_at'], now)}"
    if five.get("resets_at") and five["resets_at"] > now:
        return f"5-hour limit reached ∙ resets {en_time(five['resets_at'], now)}"
    return "5-hour limit reached"


class CapacityLimit(str):
    """只有预计可用额度不足，才可留在发送前队列等待；不是所有429都能重试。"""


def limit_block(path, payer: str | None, account: str, model: str | None, new_bytes: int = 0, images: int = 0,
                call_account: dict | None = None, last: dict | None = None, tool: bool = False,
                extra: float = 0.0, extra_how: str = "", out_tokens: float | None = None) -> str:
    """预测拦截：预计下一次请求会把这个人在这个号上能用的额度（绿的加自己的蓝，5 小时和本周都算，
    别人的预定在他看来就是用掉了）扣到 0 以下，就不让它发出去，返回仿照官方写的到达限额那一行；能发是空字符串。
    不留余量、不问、没有强制继续：等重置，或者别的条件解除（发了额度、换了号、预定的窗口到了）才能接着用。
    最要防的是带着长上下文换号（整段重新写入缓存）和一次塞进很长的输入；别人预定的额度也靠它保住。
    extra 是同时还要花的（5 小时百分点，比如派出去的子代理的第一次请求），extra_how 说它是什么；out_tokens 指定输出多少（压缩用）。"""
    account = base_account(account)
    now = time.time()
    if b := broken(account, now):
        # 号用不了（认证失败、欠费、连不上，core.quota.broken）：读数看着够也不发；自动切号、发话前的检查都走这里，也就不会再挑它
        return f"{b}（这次请求暂停发送）"
    sp, snap = room_for(payer, account, now)
    # 这个模型单独的那份本周额度（Fable 那一栏）用完了：只拦这个模型，号照常给别的模型用（lane_out）
    lane = lane_of(model)
    if lane and (got := lane_out(account, model, now, snap))[0]:
        if lane_gone(account, lane, snap):   # 这个号根本没有这个模型的额度（Pro 号和 Fable），等不到重置
            return f"{lane_head(lane, None, now)}（这个号没有 {lane.title()} 模型的额度，换用其他模型或换号）"
        return CapacityLimit(f"{lane_head(lane, got[1], now)}（{lane.title()} 模型单独的本周额度已用完，换用其他模型或等它重置）")
    if sp is None:
        return ""
    try:
        cost, how = reserve.next_cost(path, account, model, new_bytes, images, call_account, last, tool, out_tokens)
    except ValueError as e:
        return str(e)   # 不能按最贵价伪装成额度不足，也不能按零价放行
    cost += extra
    if cost <= sp["total"]:
        # 整号够，再看这个模型单独的那份：按读数（读数之后的用量分不出模型，不补）够不够这一次，换成本周百分点比
        lr = lane_rest(account, lane, snap, now) if lane else None
        need = cost * five_in_week(account)
        if lr is None or need <= lr:
            return ""
        w = snap["lanes"][lane]
        at = w["resets_at"] if (w.get("resets_at") or 0) > now else None
        return CapacityLimit(f"{lane_head(lane, at, now)}（预测拦截：下一次请求预计要用本周额度的 {pct(need)}（{how}{extra_how}），"
                f"{lane.title()} 模型单独的那份此刻只剩 {pct(lr)}）")
    # 没有 5 小时限额的号，换成本周额度的百分点给人看（算的时候用的是计价单位，见 instance.py 的 week_only）
    # 这段说明会话里的 AI 也看得到（工具被拒的理由），所以不提查看器、号和查看器账号，只说额度
    # （不能有让 AI 觉察到是共用环境、有人管着的提醒）
    k, of = (five_in_week(account), "本周额度") if account in WEEK_ONLY else (1.0, "5 小时额度")
    detail = (f"预测拦截：下一次请求预计要用{of}的 {pct(cost * k)}（{how}{extra_how}），"
              f"此刻只能用 {pct(sp['total'] * k)}")
    if not can_pay(payer, account):
        full, _ = room_for(payer, account, now, pay=True)
        if full and cost <= full["total"]:
            return f"余额不足，预定额度也不足以支付本次请求（{detail}）"
    return CapacityLimit(f"{limit_head(snap, sp, now)}（{detail}）")


COMPACT_OUT = 20000   # 压缩上下文那次请求大约输出多少 token（写摘要；实测一次 20673）


def guard(d: runtime.Driver, inp: dict) -> str:
    """CLI 发请求之前（chat.Driver._guard 调它）：先照旧做额度的预测拦截，没拦下再核流量按人限量（ledger/traffic_quota.py）。"""
    return quota_guard(d, inp) or traffic_quota.check_driver(d)


def quota_guard(d: runtime.Driver, inp: dict) -> str:
    """网页对话里 CLI 发请求之前的预测拦截（chat.Driver._guard 调它），按钩子分：
    - 工具执行后 / 执行出错：下一次请求带上这次工具结果（出错时是出错信息）；
    - 工具执行前：被拒绝的工具不会再有执行后的钩子，下一次请求在这里就要核，结果多大还不知道，按 0 算；
      派子代理（Agent）还要加上子代理的第一次请求（系统提示词加上派给它的任务说明，整段算缓存写入）；
    - 开新的一轮（用户的话、后台任务完成的通知）：下一次请求带上这段话；
    - 压缩之前：整段上下文加上一份摘要的输出。
    子代理里的钩子按子代理自己那份记录估。"""
    ev = inp.get("hook_event_name") or ""
    main = d.environment.path(inp.get("transcript_path") or ".") if d.environment else hostfs.Path(inp.get("transcript_path") or "")
    path = main
    if aid := inp.get("agent_id"):
        sub = main.with_suffix("") / "subagents" / f"agent-{aid}.jsonl"
        path = sub if sub.exists() else main
    if not path.is_file():
        # 保温的分叉不写记录，照主会话的估（warm_run）。全新的会话（启动 CLI 时没带 resume，不是续接、分叉）编号是刚定的，
        # 记录还没写出来就是没有历史，不用找：找不到时 calls.find 要重列整个环境，
        # 工作流一批批建会话时每个头一次拦截都要重列一次，主进程吃不消
        new = getattr(getattr(d, "options", None), "resume", True) is None
        path = getattr(d, "ctx_path", None) or (None if new else calls.find(d.session_id))
    tab = next((t for t in list(tabs.values()) if t.driver is d), None)
    accs = tab.call_accounts() if tab else dict.fromkeys(d.mids, d.account)
    # 主对话的上一次请求从驱动当场记的流事件里拿（这时 CLI 多半还没把它写进记录）；子代理对不上号，按它自己的记录
    last = None if inp.get("agent_id") else d.last_use.get(None)
    payer = getattr(d, "payer", None) or users.owner_of(d.session_id)   # 保温的分叉没登记归属的用户（warm_run）
    if ev in ("PostToolUse", "PostToolUseFailure"):
        got = inp.get("tool_response") if ev == "PostToolUse" else inp.get("error")
        nbytes = len(json.dumps(got, ensure_ascii=False, default=str).encode())
        return limit_block(path, payer, d.account, d.model, nbytes, 0, accs, last, tool=True)
    if ev == "PreToolUse":
        extra, extra_how = 0.0, ""
        if inp.get("tool_name") in ("Agent", "Task"):
            ti = inp.get("tool_input") or {}
            model = ti.get("model") or (last or {}).get("model") or d.model
            extra, _ = reserve.next_cost(None, d.account, model, len(json.dumps(ti, ensure_ascii=False).encode()))
            extra_how = f"，再加上派出去的子代理的第一次请求约 {pct(extra)}"
        return limit_block(path, payer, d.account, d.model, 0, 0, accs, last, tool=True, extra=extra, extra_how=extra_how)
    if ev == "UserPromptSubmit":
        # 开新的一轮（后台任务通知、约好的叫醒也是）：额度之外再过热会话名额（hot_slots.py），满了就不发，CLI 在会话里记一行原因。
        # 网页发的话交给 CLI 之前已经过了一道、放行记着，这里照样放
        return limit_block(path, payer, d.account, d.model, len((inp.get("prompt") or "").encode()), 0, accs, last) \
            or (hot_slots.gate_tab(tab, payer) if tab and tab.driver is d else "")
    if ev == "PreCompact":
        return limit_block(path, payer, d.account, d.model, 0, 0, accs, last, out_tokens=COMPACT_OUT)
    return ""


def check(d: runtime.Driver) -> str:
    """一次请求刚发出（chat.Driver._check 调它）：先照旧核额度，没拦下再核流量按人限量（ledger/traffic_quota.py）。"""
    return quota_check(d) or traffic_quota.check_driver(d)


def quota_check(d: runtime.Driver) -> str:
    """一次请求刚发出（chat.Driver._check 调它）：此刻这个人在这个号上已经没有能用的了，就拦下，后面的一次都不许再发。
    钩子没问到就发出去的请求最多漏这一次。"""
    if getattr(d, "entry_account", d.account) in API_ENTRIES:
        return ""   # 网关已在发送前为整笔请求预留预算，不用自己的预留再把自己截断
    now = time.time()
    sp, snap = room_for(getattr(d, "payer", None) or users.owner_of(d.session_id), d.account, now)
    if sp is None or sp["total"] > 0:
        return ""
    return f"{limit_head(snap, sp, now)}（当前已无可用额度，后续请求不再发送）"   # 不提查看器和号，见 limit_block


# ---------- 拦下后的复核和分身组额度联动 ----------
# 预测拦截按「最近一次读数 + 之后按单价的估计」算，估计总有误差（比如换算系数错了，还有余量就会判成用完）。
# 所以按估计拦下的（钩子上的 predict、请求刚发出时的 check）不当场认定用完：当场重查这个号的读数，等这一轮停下按新读数再核一次，
# 够就原号放开、替会话归属的用户发 SWITCH_TEXT 接着干（缓存还热着，一分不多花）；不够、查失败（拿不准就不放）才算真用完（used_up），
# 这时才自动切号、分身组一起停。上游自己报了限额的不用复核，当场算用完。
QUOTA_KINDS = ("predict", "check", "upstream", "group")   # chat.Driver.block_kind 里算额度的几种，other 不算
# 自动切号认的：额度类的，加上号用不了（account：认证失败、欠费、连不上，chat.Driver._upstream_broken）。
# account 不是额度用完，不进 QUOTA_KINDS：等窗口重置好不了，「额度恢复后自动继续」和子会话汇报里的限额那一行都不该认它
SWITCH_KINDS = QUOTA_KINDS + ("account",)
RECHECK_FRESH = 20   # 读数是拦下前这么多秒以内查的，不用再查，直接算用完；同一个号几个会话前后脚被拦，也共用这么近的一次重查
recheck_probes: dict[str, tuple[float, asyncio.Task]] = {}   # 号 → (开始重查的时刻, 任务)


# 发话被拦下的日志：拦着的会话会每分钟自动重试（额度恢复后接着干、换号通知），同一件事一小时能刷几十行。
# 同一个会话、同一个号、同样的去向和限额提示，10 分钟里只写第一行，下一次写的时候带上中间略过了几次
SEND_BLOCK_QUIET = 600
send_block_logged: dict[tuple, list] = {}   # (会话, 号, 去向, 限额那一行) → [上次写日志的时刻, 之后略过的次数]


def log_send_block(sid: str, account: str, how: str, why: str):
    now, key = time.time(), (sid, account, how, limit_line(why))
    got = send_block_logged.get(key)
    if got and now - got[0] < SEND_BLOCK_QUIET:
        got[1] += 1
        return
    if len(send_block_logged) > 2000:   # 长期跑着也不让表一直长
        for k in [k for k, v in send_block_logged.items() if now - v[0] >= SEND_BLOCK_QUIET]:
            del send_block_logged[k]
    send_block_logged[key] = [now, 0]
    more = f"（前 {SEND_BLOCK_QUIET // 60} 分钟里同样的又拦下 {got[1]} 次，没有逐条写）" if got and got[1] else ""
    print(f"会话 {sid}（{account}）发话时被拦下，{how}：{why}{more}", flush=True)


def limit_line(why: str) -> str:
    """拦下说明里到达限额那一行（「5-hour limit reached ∙ resets 11:40pm」），括号里的预测细节去掉。"""
    return (why or "").split("（", 1)[0].strip()


def on_block(d: runtime.Driver):
    """驱动第一次拦下时调（chat.Driver.block，在事件循环里）：上游报的当场算用完；按估计拦下的排上复核（recheck_tick）。"""
    if traffic_quota.is_traffic(d.blocked):
        d.block_kind = "other"   # 流量限额拦下的不是额度用完：不复核、不切号、不自动接着干（ledger/traffic_quota.py）
        return
    if d.block_kind in ("upstream", "account"):   # 号用不了的同上游报限额：不用复核，当场算用完、分身组一起停
        used_up(d)
    elif d.block_kind in ("predict", "check"):
        d.recheck = {"t": d.blocked_at, "probe": None}


def used_up(d: runtime.Driver):
    """确认这个号的额度真用完了：记下（switch_tick 这时才切号），分身组一起停（group_event）。"""
    d.used_up, d.recheck = True, None
    try:
        hooks.group_event(d)
    except Exception as e:   # 一起停没排上不影响这一个照常拦着、照普通会话的规矩切号，说出来
        print(f"会话 {d.session_id}（{d.account}）额度用完，让同组的一起停没排上：{type(e).__name__}: {e}\n{traceback.format_exc()}", flush=True)


def fresh_reading(account: str, since: float) -> bool:
    """这个号有没有 since 以后的读数（线程里调）。查不了的号（远端回环、远端 GPT）当成有：查不了就没法复核，按用完算。"""
    if account in REMOTE or account in REMOTE_GPT:
        return True
    snap = quota(limit=0)["accounts"].get(base_account(account)) or {}
    return max(((snap.get(k) or {}).get("ts") or 0) for k in LIMIT_KEYS.values()) >= since


def recheck_probe(account: str) -> asyncio.Task:
    acc = base_account(account)
    got = recheck_probes.get(acc)
    if got and (not got[1].done() or got[0] >= time.time() - RECHECK_FRESH):
        return got[1]
    task = asyncio.create_task(probe_account(acc, "usage-recheck"))
    recheck_probes[acc] = (time.time(), task)
    return task


async def recheck_tick():
    """后台循环每圈调：按估计拦下的驱动（d.recheck），先看读数是不是拦下前刚查的（是就直接算用完），不是就当场重查；
    新读数到了、这一轮也停下了，就照用户发话那样核一次（speak 替会话归属的用户发 SWITCH_TEXT，不换号）：过得去就是误拦，原号放开接着干；
    过不去、查失败、没有归属的用户可以替他发话，就算真用完（used_up）。"""
    from convo import chat
    for d in list(chat.LIVE):
        r = d.recheck
        if not (r and d.blocked and d.alive):
            continue
        if r["probe"] is None:
            if await asyncio.to_thread(fresh_reading, d.account, r["t"] - RECHECK_FRESH):
                used_up(d)
                continue
            r["probe"] = recheck_probe(d.account)
        p = r["probe"]
        if not p.done() or d.running:
            continue
        d.recheck = None
        err = "重查被取消" if p.cancelled() else (f"{type(p.exception()).__name__}: {p.exception()}" if p.exception()
                                                  else "" if p.result() is not None else "这个号查不了")
        tab = next((t for t in list(tabs.values()) if t.driver is d), None)
        owner = users.owner_of(tab.sid) if tab else None
        if err or not tab or (users.MULTI and not owner):
            print(f"会话 {d.session_id}（{d.account}）按估计拦下，没法复核（{err or '没有标签页或主人，替不了谁发话'}），按用完算", flush=True)
            used_up(d)
            continue
        me = Who(owner, owner in users.ADMINS) if users.MULTI else users.MASTER
        try:
            await hooks.speak(tab, me, SWITCH_TEXT, switch=False)
        except HTTPException as e:
            print(f"会话 {tab.sid}（{d.account}）按估计拦下，复核后确实不够：{e.detail}", flush=True)
            used_up(d)
            continue
        print(f"会话 {tab.sid}（{tab.account}）按估计拦下，复核后还够，原号放开、替 {me.name or CALL} 发了接着干的提示", flush=True)


# 换算系数自检（系数错了很难察觉）：每来一条新读数，拿这个 5 小时窗口里读数涨了多少
# 和同一段时间按单价估了多少比；涨得够多（整数读数，涨得少比值不准）而比值偏出 COEF_RANGE，就在日志里说一次（每个号每小时最多一次）
COEF_MIN = 15
COEF_RANGE = (0.7, 1.4)
COEF_SAY_GAP = 3600
coef_said: dict[str, float] = {}


def coef_ratio(points: list[tuple[float, float]], spent) -> tuple[float, float, float] | None:
    """points 是同一个窗口里的读数 [(ts, 用量百分比)]（按时间先后），spent(t) 是 t 以后按单价估的 5 小时百分点（reserve.spent_since）。
    读数涨得不到 COEF_MIN 是 None，否则 (读数涨了, 估的, 比值)；估的是 0 时比值是无穷大。"""
    if len(points) < 2:
        return None
    (t0, u0), (t1, u1) = points[0], points[-1]
    rise = u1 - u0
    if rise < COEF_MIN:
        return None
    est = spent(t0) - spent(t1)
    return rise, est, rise / est if est > 0 else math.inf


def coef_check(account: str):
    """新读数到了以后调（线程里）：见 COEF_RANGE 上面的说明。"""
    now = time.time()
    with history_lock:
        read_history(now)
        mine = [(ts, u, r) for ts, a, u, r in history_five if a == account]
    if not mine:
        return
    reset = mine[-1][2]
    got = coef_ratio([(ts, u) for ts, u, r in mine if abs(r - reset) <= 600], lambda t: reserve.spent_since(account, t))
    if not got or COEF_RANGE[0] <= got[2] <= COEF_RANGE[1] or now - coef_said.get(account, 0) < COEF_SAY_GAP:
        return
    coef_said[account] = now
    print(f"[换算系数自检] {account} 这个 5 小时窗口里读数涨了 {got[0]:.0f} 个百分点，按单价估的是 {got[1]:.1f}"
          f"（比值 {got[2]:.2f}，正常在 {COEF_RANGE[0]}～{COEF_RANGE[1]}）：instance.json 里 quota 的换算系数可能不对", flush=True)


BUSY_PROBE_GAP = 30   # 后台循环隔多久看一次：号上有网页对话正在干活、离上次查超过 AUTO_PROBE_GAP，就查一次
AWS_IDLE_GAP = 900    # Amazon Quick 的号闲着时多久查一次额度（问它自己的 quickproxy，不发消息、不花额度）
PROBE_FAIL_RETRY = 600   # 查额度失败的号（probe_fails）隔多久再查一次


def busy_probe():
    """一轮没结束就不会触发每轮结束那次自动查（after_turn），号上的会话都在长时间干活时可以很久没有新读数、一直按估计走：
    这时也按同一个间隔查（auto_probe，和每轮结束触发的共用 AUTO_PROBE_GAP，不会查得更勤）。"""
    from convo import chat
    for acc in {d.account for d in list(chat.LIVE) if d.alive and d.running and d.account}:
        if acc not in probe_waiting and time.time() - last_probe.get(base_account(acc), 0) >= AUTO_PROBE_GAP:
            asyncio.create_task(auto_probe(acc))
    # Amazon Quick 的号没人在用时也隔 AWS_IDLE_GAP 查一次：会话额度是滚动的，闲着也会回升，不能一直挂着上次用完时的数（aws_quota）
    from accounts import aws_quota
    for acc in aws_quota.accounts():
        if acc not in runtime.BANNED and acc not in probe_waiting and time.time() - last_probe.get(acc, 0) >= AWS_IDLE_GAP:
            asyncio.create_task(auto_probe(acc))
    # 查额度失败的号挑号排在最后，没人用就没有每轮结束那次自动查，会一直排在最后：隔 PROBE_FAIL_RETRY 再查，查成功就回到原来的位置
    for acc in list(probe_fails):
        if acc not in runtime.BANNED and acc not in probe_waiting and time.time() - last_probe.get(acc, 0) >= PROBE_FAIL_RETRY:
            asyncio.create_task(auto_probe(acc))


# ---------- 挑号：各号上的会话、冷了的会话下次用哪个号（推荐规则） ----------
ROUTE_GAP = 60   # 后台每隔这么多秒重算一次各号上有哪些会话（route_scan）和输入框上显示的下次用哪个号（next_pick）
route_errs: set[str] = set()   # 挑号这块已经说过的出错（同一个错只说一次）


def route_note(msg: str):
    if msg not in route_errs:
        route_errs.add(msg)
        print(msg, flush=True)


def route_scan() -> tuple[dict, dict]:
    """最近 12 小时动过的主会话，按最后一次主线调用的号归到那个号上（route_load、route_last），在线程里跑。
    挑号时号上这些会话的预计用量按各自闲了多久查表（routing.need）。工作流记录、独立环境、归档的不算（同 heat_scan）；
    最后一次调用认不出是哪个号的（终端里直接开的会话）不算。单个会话读不出来跳过并记一笔：少算一个会话只让挑号偏乐观一点。"""
    now = time.time()
    roots = list(project_roots())
    snap = calls.snapshot(roots)
    load: dict[str, list[tuple[str, float]]] = defaultdict(list)
    last: dict[str, float] = {}
    for root in roots:
        base = str(root).rstrip("/") + "/"
        for sid, rel in (snap.mains.get(str(root)) or {}).items():
            st = snap.stats.get(base + rel)
            if not st or st[1] < now - routing.LOAD_SECS - ROUTE_GAP or workflows.is_run(sid) \
                    or isolation.for_sid(sid) or users.is_archived(sid):
                continue   # 最后一次调用结束不会晚于文件最后修改的时候
            try:
                got = heat_last(root / rel)
            except (OSError, ValueError) as e:
                route_note(f"[挑号] 会话 {sid} 读不出最后一次调用，没算进号上的会话：{e}")
                continue
            if got and got["account"] and now - got["end"] < routing.LOAD_SECS:
                load[got["account"]].append((sid, got["end"]))
                last[sid] = got["end"]
    return dict(load), last


def next_pick(tab: Tab, paid: dict) -> str | None:
    """所见即所得的挑号：缓存已经接不上的会话（过了时效、压缩过、现在的号额度不够了……heat.judge 说冷了的），
    下次发话换到哪个号。后台每 ROUTE_GAP 秒挑一次，输入框上显示的就是它，发话时照它换（hand_over），不再另挑；不换是 None。
    热着的会话留在原号（原号接不了时照旧由预测拦截那一关切号）；用户自己点过号、还没发话的不挑（manual_pick）；
    挂在别的会话下面的分身和子会话（may_switch）、没有归属用户的、GPT 号和 API 号上的会话都不挑。按会话归属的用户的设置挑（default_account），
    和压缩后重新挑号（compact_pick）同一个规矩。paid 是这一趟里各人的 paid_ok（要算余额，同一个人只算一次）。在线程里调。"""
    if tab.manual_pick or tab.prep or (tab.driver and tab.driver.running):
        return None
    return cold_pick(tab, paid)


def cold_pick(tab: Tab, paid: dict, forced: bool = False) -> str | None:
    """next_pick 去掉「这会儿该不该挑」那几条以后的部分：会话冷了就按归属用户的设置重新挑号（default_account），不换是 None。在线程里调。
    forced：传话加了 --force（convo.routes.hand_over 在新的一轮里调，那时 tab.prep 已经挂上）：分身、子会话也挑（may_switch 的 forced）。"""
    acc = tab.account
    if acc in API_ENTRIES or not plain_sub(acc) or workflows.is_run(tab.sid) or users.is_archived(tab.sid):
        return None
    owner = users.owner_of(tab.sid)
    if users.MULTI and not owner:
        return None
    me = Who(owner, owner in users.ADMINS) if users.MULTI else users.MASTER
    if not may_switch(tab.sid, forced) or users.use_why(me, tab.sid):
        return None
    h = side.cached_heat(tab.sid)
    h = h if h else tab_heat(tab)   # 最近一小时没动过的会话后台没算，当场算（一定是冷的）
    if "err" in h or h.get("warm") or h.get("ago") is None:
        return None
    if owner not in paid:
        paid[owner] = users.paid_ok(me, tab.sid)
    to, _ = default_account(me, paid[owner], "private" if isolation.for_sid(tab.sid) else None, tab.sid, tab_model(tab))
    if not to or to == acc or account_family(to) != account_family(acc):
        return None
    return to


def route_preview():
    """开着的会话各挑一次下次用哪个号（next_pick），在线程里跑。单个会话挑不出来记下原因，照旧显示原来的号。"""
    paid: dict = {}
    for tab in list(tabs.values()):
        try:
            tab.next_account = next_pick(tab, paid)
        except Exception as e:
            tab.next_account = None
            route_note(f"[冷了重新挑号] 会话 {tab.sid} 挑下次用哪个号时出错：{type(e).__name__}: {e}")


async def route_tick():
    """后台循环隔 ROUTE_GAP 秒调一次（另开任务，推送不等它）：先算各号上的会话，再给开着的会话挑下次用哪个号。只读实例不挑号。"""
    global route_load, route_last
    if config.readonly:
        return
    try:
        route_load, route_last = await asyncio.to_thread(route_scan)
        await asyncio.to_thread(route_preview)
    except Exception as e:   # 这一趟没算成：留着上一趟的，同一个错只说一次
        route_note(f"算挑号那一圈出错：{type(e).__name__}: {e}\n{traceback.format_exc()}")
