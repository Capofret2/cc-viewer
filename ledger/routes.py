"""用户和账的接口：注册登录、头像、账本、余额、预定、统计、屏幕时间、平台花费、流量、查看器账号的管理，以及分预定的后台（2026-11 从 server.py 拆出）"""
import asyncio
import base64
import binascii
import json
import math
import time
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel
from core import runtime, calls, inbox, rates, diagnostics
from remote import devices
from ledger import users, stats, screenclock, reserve, platform_costs
from extapi import api_gateway
from accounts import agy_pool   # 反重力号按额度池预定：面板、下单传池键（号名#gemini、号名#other）
from core.instance import base_account, DATA, EAT, PAID, five_in_week, NO_RESERVE, owns, OWNERS, SELF_ADD
from ledger.users import Who
from accounts.routes import probe_account
from core.files import children
from core.push import PROJECTS_DIR, WatchRound, WatchState, watch_step
from core.quota import account_quota, can_pay, estimate_tables, estimated, quota, room_for
from core.runtime import HERE, WATCH_SLOW_SECS, config
from core.side import recent_since, session_titles
from core.tabs import tabs
from core.web import Json, full_only, hidden_from, who

router = APIRouter()   # server.py 在原来这批接口的位置 include_router，注册顺序和拆之前一样
_screen_report_slots = asyncio.Semaphore(2)   # 上报忙时让浏览器稍后重试，不堆积线程任务


def adopt_new():
    """projects 下还没记主人的会话交给 users.adopt。目录清单按目录修改时间缓存（children），没新文件时几乎不花时间。"""
    if not users.TERMINAL_OWNER:
        return
    sids = [p.stem for d in children(PROJECTS_DIR, "*") if d.is_dir() for p in children(d, "*.jsonl")]
    if n := users.adopt(sids):
        print(f"{n} 个终端里建的会话记到了 {users.TERMINAL_OWNER} 名下", flush=True)


async def settle_once():
    """一趟分预定：认领终端会话 → 收状态栏记录 → 把新调用分给预定（reserve.process），三步按这个顺序（前两步要赶在分配之前）。
    以前串在推送循环里，重启后第一趟要把全部历史调用过一遍，历史多的实例上一趟近十分钟，
    这段时间谁的新消息和状态都推不出去，用户碰到的「回复不显示」「一直显示核对额度」「停在正在启动」
    都落在重启后的这十分钟里。现在由 watch 另开任务跑，推送循环不等它；慢了照样记一笔。"""
    took: dict[str, float] = {}
    t_all = time.monotonic()
    for name, job, why in (("认领终端会话", adopt_new, "把终端里建的会话记到 terminal_owner 名下失败"),
                           ("收状态栏记录", inbox.collect, "收 Claude 那边记下的额度和调用失败"),
                           ("分预定", lambda: reserve.process(users.owner_of, green_left, estimate_tables, can_pay), "把调用分给预定失败")):
        t0 = time.monotonic()
        try:
            await asyncio.to_thread(job)
        except Exception as e:
            print(f"{why}：{type(e).__name__}: {e}", flush=True)
        took[name] = time.monotonic() - t0
    if (total := time.monotonic() - t_all) > WATCH_SLOW_SECS:
        steps = "，".join(f"{k} {v:.1f}" for k, v in took.items())
        print(f"分预定一趟花了 {total:.1f} 秒（推送不受影响，只是这段时间新调用晚一点分给预定）：{steps}", flush=True)


@watch_step("分预定")
async def watch_settle(r: WatchRound, st: WatchState):
    # 新的调用里有预定的人发的：定下由哪几批的蓝来付。这一趟另开一个任务跑，推送循环不等它（见 settle_once）；
    # 上一趟还没跑完就不开新的，process 一次只跑一个
    if r.now - st.at > SETTLE_SECS and not (st.job and not st.job.done()):
        st.at = r.now
        st.job = asyncio.create_task(settle_once())
        if devices.ENABLED and not config.readonly:   # 设备页：记电脑最后在线、登记报到好的电脑（自己的线程里跑，见 devices.tick）
            devices.kick()


# ---------- 预定额度和预测拦截（算法在 reserve.py） ----------

SETTLE_SECS = 2   # 后台循环隔多久把新调用分给预定一次


def green_left(user: str, account: str, tables: dict | None = None, pay: bool | None = None) -> float:
    """这个人此刻在这个号上还剩多少绿的（5 小时百分点，付不起钱就是 0）：保底的预定只在它用完时才动，特惠免掉的那几成要它来出。
    不知道额度就当还有，而且足够（特惠按折扣全免，reserve._settle）。分预定拿着锁调它，调用表和付不付得起钱（can_pay，要算整本账）
    由 reserve.process 在拿锁之前算好交进来。"""
    sp, _ = room_for(user, account, time.time(), pay=pay, tables=tables)
    return sp["g"] if sp else math.inf


class ReserveBody(BaseModel):
    account: str
    front: bool = True        # 先用预定的（蓝条在绿条右边）；False 是当保底，最后才用（蓝条在左边）
    five: list[dict] = []     # 5 小时预定：[{start 窗口开始时刻（面板给的）, pct 订百分之几}]
    week: float = 0           # 周预定：本周额度的百分之几
    weeks: list[dict] = []    # 以后几周的周预定：[{start 那一周的开始时刻（面板给的）, pct 订那一周的百分之几}]


def reserve_ctx(me: Who, account: str, book: bool = False) -> tuple[float, dict, float, float]:
    """预定面板和下单共用的前置检查；book 为真是下单。"""
    if agy_pool.is_pool(account):
        # 反重力号的额度池：号能不能用照原生号的规矩，开关别人预定按号名；读数之后的消耗只算归这个池的模型（reserve.spent_since）
        agy_pool.check_access(me, account)
        base = agy_pool.base_of(account)
        if not me.name:
            raise HTTPException(401, "请登录后预定")
        if base in users.reserve_closed and not owns(me.name, base) and (book or not me.admin):
            raise HTTPException(403, f"{base} 暂不接受预定")
        now = time.time()
        snap = account_quota(account, now)
        est5, estW = estimated(account, snap, now)
        return now, snap, est5, estW
    account = base_account(account)
    if account not in runtime.ACCOUNTS or account in runtime.BANNED:
        raise HTTPException(400, f"{account} 当前不可用，无法预定")
    if not me.name:
        raise HTTPException(401, "请登录后预定")
    # 号主关了别人的预定（users.set_reserve_open）：别人打开面板、下单都在这里挡下，号主自己照常订。
    # 查看器账号照样能打开面板看这个号上的预定、撤销，只是也不能下新单（closed 告诉前端）。
    # 用 403 和别的出错分开，前端认出它就只写这一句，不写成「打开失败」
    if account in users.reserve_closed and not owns(me.name, account) and (book or not me.admin):
        raise HTTPException(403, f"{account} 暂不接受预定")
    now = time.time()
    snap = quota(limit=0)["accounts"].get(account) or {}
    est5, estW = estimated(account, snap, now)
    pending = api_gateway.held(account)
    return now, snap, est5 + pending, estW + pending * five_in_week(account)


@router.get("/api/reserve/{account}")
def reserve_plan(account: str, me: Who = Depends(who)):
    """预定面板：从当前窗口起本周每个窗口最多还能订多少、本周还能订多少、自己在这个号上的每一批、开窗服务活着没有。"""
    account = base_account(account)
    if hidden_from(me, account):
        raise HTTPException(404, "未找到该账号")
    now, snap, est5, estW = reserve_ctx(me, account)
    # 不开放预定的号（NO_RESERVE，智谱这类订阅制 API 号也在里面）：号主的折扣进度条长在这个面板里，号主打开时不报错，
    # 只给折扣要用的几项（noReserve 告诉前端藏起预定部分）；别人打开照旧由 reserve.plan 报「不开放预定」
    if account in NO_RESERVE and owns(me.name, account):
        return {"account": account, "noReserve": True, "owner": True, "charge": account in PAID,
                "ownerPromo": reserve.owner_factor(account, now), "keeper": reserve.keeper_status(now)}
    try:
        p = reserve.plan(account, snap, me.name, now, est5, estW)
    except ValueError as e:
        raise HTTPException(400, str(e))
    base, pool = agy_pool.split(account)   # 反重力号的池：号主、收不收钱、开关、折扣都按号名
    return {**p, "account": account, "charge": base in PAID, "price": rates.price_of(account),   # 收钱时乘的比例（GPT 号再打折）
            **({"pool": pool, "base": base, "title": agy_pool.title(account)} if pool else {}),
            "mine": reserve.mine_list(account, me.name, now),
            # 这个号上所有人的每一批谁都看得到（血条上照旧看不出有人预定，点进面板才看详情）；
            # 别人的单只有查看器账号能逐批撤销（/api/admin/reserve/cancel），canCancel 告诉前端放不放撤销按钮
            "all": reserve.mine_list(account, None, now), "canCancel": bool(me.admin),
            # owner：看的人是这个号的号主，面板上有「接受别人预定」的开关（closed 是关着），「我的预定」每一批能自己撤销（/api/reserve/cancel）
            "owner": owns(me.name, base), "closed": base in users.reserve_closed,
            # ownerPromo：号主才给，这个号现在收原价的几成（号主自己定的折扣，reserve.owner_factor），面板上拖进度条改；
            # 反重力号的池按池键给，两个池各定各的
            "ownerPromo": reserve.owner_factor(account, now) if owns(me.name, base) else None,
            "keeper": reserve.keeper_status(now), "estimated": {"five": est5, "week": estW}}


@router.post("/api/reserve", dependencies=[Depends(full_only)])
def make_reservation(body: ReserveBody, me: Who = Depends(who)):
    # 从读余量到落下预定之间不让API插入另一笔预算，避免同一份容量被重复出售。
    # 锁里要核余额（整本账，沿用 10 秒）：先在锁外算一份，锁里直接用上，不让别人陪着等
    if me.name:
        users.cached_balance(me.name)
    with reserve._lock:
        return _make_reservation(body, me)


def _make_reservation(body: ReserveBody, me: Who):
    """下一批预定，一次付清（限量号才收钱），返回这一批和刷新后的面板。"""
    body.account = base_account(body.account)
    if hidden_from(me, body.account):
        raise HTTPException(404, "未找到该账号")
    now, snap, est5, estW = reserve_ctx(me, body.account, book=True)

    def check_money(cost: float):
        cost *= rates.price_of(body.account)   # 预定按单价算出的点数，收钱时和花费一样打折（账本里也这样算）
        # 号主订自己的号不看余额：付的钱马上又记进他的号上收入（users.earnings）
        if cost > 0 and users.MULTI and not owns(me.name, agy_pool.base_of(body.account)):
            bal = users.ledger(me.name, users.all_sessions_snapshot())["balance"]   # 下单扣钱，现清点（同 my_ledger）
            if bal - cost < users.overdraft_of(me.name):
                raise ValueError(f"余额不够：这一批要 {cost * reserve.FEN:.1f} 分，余额只有 {bal * reserve.FEN:.1f} 分")
    try:
        b = reserve.book(body.account, snap, me.name, now, body.five, body.week, body.front, est5, estW,
                         agy_pool.base_of(body.account) in PAID, check_money, body.weeks)
    except ValueError as e:
        raise HTTPException(400, str(e))
    users.forget_balance(me.name)
    return {"batch": b, "plan": reserve_plan(body.account, me)}


class CancelBody(BaseModel):
    id: str


@router.post("/api/admin/reserve/cancel")
def cancel_reservation(body: CancelBody, me: Who = Depends(who)):
    """查看器账号撤销某人的一批预定：没用掉的那几成退钱，这一批作废、占着的额度还回去（见 reserve.cancel）。
    用户自己只能撤销自己在自己号上的单（/api/reserve/cancel）。返回这一批（带 cancel）、退回的钱（乘过收钱比例的点数）和刷新后的面板。"""
    users.need_admin(me)
    return do_cancel(body.id, me)


class FillBody(BaseModel):
    account: str
    apply: bool = False   # 不给就只列出能订多少，不下单
    probe: bool = True    # 先给这个号跑一次 /usage（不发消息、不花额度），用新读数下单
    # 不订满时给上限（百分点，按这个号自己的本周额度）：week 是本周最多订多少，later 是以后每周最多订多少；不给就订满
    week: float | None = None
    later: float | None = None


def _fill_pct(x: float) -> float:
    """订满时订多少（百分点，三位小数）。照旧按三位小数四舍五入，只有往上舍出了上限、下单那道检查（reserve.book 的「不超过上限 + 1e-6」）会整单拒掉时，才退一格取下面那个千分之一：
    不退的话会回「这一批折合本周 94.80%，本周只剩 94.80% 没被占」这种自相矛盾的拒绝。原来能订上的，结果一位不差。"""
    r = round(x, 3)
    if r > x + 1e-6:
        r = round(r - 0.001, 3)
    return r


@router.post("/api/admin/reserve/fill", dependencies=[Depends(full_only)])
async def fill_for_owner(body: FillBody, me: Who = Depends(who)):
    """查看器账号替专属号的号主把能订的额度全部订完：
    本周订满还没被任何人占的部分，以后各周（到到期为止）各订满还没被订的部分，先用预定；5 小时窗口不单订，
    周预定已经让别人看来本周用完、被预测拦截挡住。号主订自己的号不核余额，付的钱又记回他的号上收入。
    预定在这个进程的内存里，所以只能由查看器自己下单，不能让外面的脚本趁它跑着往预定文件里追加（两边会把同一份额度卖两次）。
    以后要放开给别人订，撤掉他以后几周的那份就行（他自己在「我的预定」里撤，或查看器账号 /api/admin/reserve/cancel）。
    week、later 给了就不订满：本周最多订 week，以后每周最多订 later（号升了套餐、只给号主一部分时用）。"""
    users.need_admin(me)
    account = base_account(body.account)
    if account not in runtime.ACCOUNTS:
        raise HTTPException(404, f"没有 {account} 这个号")
    for what, v in (("本周上限", body.week), ("以后每周上限", body.later)):
        if v is not None and not (math.isfinite(v) and v >= 0):
            raise HTTPException(400, f"{what}要写不小于 0 的百分数，现在是 {v}")
    owner = (OWNERS.get(account) or (None,))[0]
    if not owner:
        raise HTTPException(400, f"{account} 没有号主，不知道替谁订")
    if owner not in users.users:
        raise HTTPException(400, f"{account} 的号主 {owner} 不是这个实例的网页账号（账号名区分大小写），订不了")
    probed = None
    if body.probe:
        try:
            probed = await probe_account(account, "usage")
        except Exception as e:   # 查不到就停下，不拿旧读数悄悄下单
            raise HTTPException(502, f"{account} 查额度失败：{e}")

    def run():
        who_ = Who(owner)
        with reserve._lock:
            now, snap, est5, estW = reserve_ctx(who_, account, book=True)
            try:
                p = reserve.plan(account, snap, owner, now, est5, estW)
            except ValueError as e:
                raise HTTPException(400, str(e))
            cap = lambda m, c: m if c is None else min(m, c)
            week_pct = _fill_pct(cap(p["weekMax"], body.week))
            weeks = [{"start": w["start"], "pct": _fill_pct(cap(w["max"], body.later))} for w in p["weeks"]]
            weeks = [w for w in weeks if w["pct"] > 0]
            out = {"account": account, "owner": owner, "probed": probed is not None, "snapshot": snap,
                   "weekReset": p["weekReset"], "weekMax": p["weekMax"], "weekPick": week_pct,
                   "weeks": [{**{k: w[k] for k in ("start", "end", "max", "mine")}, "pick": _fill_pct(cap(w["max"], body.later))}
                             for w in p["weeks"]], "batch": None}
            if body.apply and (week_pct > 0 or weeks):
                try:
                    b = reserve.book(account, snap, owner, now, [], week_pct, True, est5, estW, account in PAID, lambda cost: None, weeks)
                except ValueError as e:
                    raise HTTPException(400, str(e))
                out["batch"] = {k: b[k] for k in ("id", "user", "account", "front", "week", "weeks")}
                print(f"{me.name} 替号主 {owner} 订了 {account}：批 {b['id']}，本周 {week_pct:.2f}%，以后 {len(weeks)} 周"
                      + (f"（以后每周最多 {body.later}%）" if body.later is not None else ""), flush=True)
        users.forget_balance(owner)
        return out
    return await asyncio.to_thread(run)


@router.post("/api/reserve/cancel", dependencies=[Depends(full_only)])
def cancel_own_reservation(body: CancelBody, me: Who = Depends(who)):
    """号主撤销自己在自己号上的一批预定：付的钱本来就流回号主自己，撤了是把占着的额度还给别人。
    别人的单、在别人号上下的单都撤不了，那些只有查看器账号能撤。退钱、作废同 /api/admin/reserve/cancel。"""
    with reserve._lock:
        b = next((x for x in reserve.batches if x["id"] == body.id), None)
    if not b:
        raise HTTPException(400, "该批预定不存在，可能已被撤销")
    if b["user"] != me.name or not owns(me.name, agy_pool.base_of(b["account"])):
        raise HTTPException(403, "仅可撤销您在自己账号上的预定")
    return do_cancel(body.id, me)


class OpenBody(BaseModel):
    open: bool


@router.post("/api/reserve/{account}/open", dependencies=[Depends(full_only)])
def set_reserve_open(account: str, body: OpenBody, me: Who = Depends(who)):
    """号主开关别人在这个号上下新的预定（users.set_reserve_open）。只回开关现在的状态，不连带算面板：
    额度没查到时面板算不出来，开关却已经存下了，不能报成没改成。"""
    account = agy_pool.base_of(account)   # 反重力号的池按号名开关（池只是同一个号的两份额度）
    if account not in runtime.ACCOUNTS and not agy_pool.native(account):
        raise HTTPException(400, f"账号 {account} 不存在")
    account = base_account(account)
    users.set_reserve_open(me, account, body.open)
    print(f"预定：{me.name} {'打开' if body.open else '关掉'}了别人在 {account} 上的预定", flush=True)
    return {"account": account, "closed": account in users.reserve_closed}


class PromoBody(BaseModel):
    factor: float   # 收原价的几成，0～1


@router.post("/api/reserve/{account}/promo", dependencies=[Depends(full_only)])
def set_owner_promo(account: str, body: PromoBody, me: Who = Depends(who)):
    """号主定自己名下的号从现在起收原价的几成（reserve.set_owner_promo）：只管以后的调用，以前的账不动。
    只有号主自己能定，查看器账号也不能替别人定。只回现在的折扣。
    反重力号的两个额度池各定各的（池键「号#gemini」「号#other」），号主按号名核对。"""
    base = agy_pool.base_of(account)
    if base not in runtime.ACCOUNTS and not agy_pool.native(base):
        raise HTTPException(400, f"账号 {base} 不存在")
    account = account if agy_pool.is_pool(account) and agy_pool.native(base) else base_account(base)
    base = agy_pool.base_of(account)
    if not owns(me.name, base):
        raise HTTPException(403, f"仅 {base} 的号主可设置折扣")
    if not 0 <= body.factor <= 1:
        raise HTTPException(400, "折扣须在原价的 0%～100% 之间")
    f, now = round(body.factor, 2), time.time()
    if f != reserve.owner_factor(account, now):
        try:
            reserve.set_owner_promo(account, f, me.name, now)
        except OSError as e:
            raise HTTPException(500, f"折扣保存失败：{e}")
        print(f"折扣：{me.name} 把 {account} 改成收原价的 {f * 100:g}%", flush=True)
    return {"account": account, "ownerPromo": f}


def do_cancel(batch_id: str, me: Who) -> dict:
    """撤销一批预定（谁能撤由调用的接口先核好），写日志，返回这一批、退回的钱和刷新后的面板。"""
    try:
        b = reserve.cancel(batch_id, me.name, time.time())
    except ValueError as e:
        raise HTTPException(400, str(e))
    users.forget_balance(b["user"])
    users.forget_balance((users.OWNERS.get(agy_pool.base_of(b["account"])) or (None,))[0])   # 退的钱也从号主的号上收入里减掉
    refund = b["cancel"]["refund"] * rates.price_of(b["account"])
    print(f"预定：{me.name} 撤销了 {b['user']} 在 {b['account']} 上的一批预定 {b['id']}，"
          f"下单 {b['points']:.4f} 点、退回 {b['cancel']['refund']:.4f} 点（收钱时乘 {rates.price_of(b['account'])}）", flush=True)
    return {"batch": b, "refund": refund, "plan": reserve_plan(b["account"], me)}


# ---------- 用户（见 users.py）----------

class Cred(BaseModel):
    name: str
    password: str


def with_login(response: Response, token: str, me: Who) -> dict:
    """发 cookie：只给服务器看（httponly），30 天；局域网是 http，不加 secure。"""
    response.set_cookie(users.COOKIE, token, max_age=users.LOGIN_DAYS * 86400, httponly=True, samesite="lax")
    return users.me_info(me)


@router.get("/api/me")
def get_me(me: Who = Depends(who)):
    # devices：这个实例有没有「设备」页（开了 ssh 门卫、对话模式），登录了才给入口。personas：「人设卡」页，对话模式就有（游客也能看、能选公开的）
    # todos：侧边栏的「待办」入口（todos.py），对话模式、登录了才有（待办按网页账号存，游客没有）
    # screenClock：浏览器记屏幕时间、报给 /api/screen/report（screenclock.py），登录了才记；旧后端不给，前端就什么都不装
    # eat：这个实例开了「吃什么」（instance.json 的 eat），登录了才给；账号页的开关、侧边栏那一行入口、斜杠指令 /吃什么 都看它，旧后端不给就都没有。
    # eatCli：/吃什么 交给 AI 的说明里写的 cceat 完整路径（和别的 cc* 命令一样在代码目录里）
    # selfAdd：这个实例开放了自助加号（instance.json 的 self_add，accounts/selfadd.py），登录了才给；账号页「名下」的「＋ 添加号」看它，旧后端不给就没有
    eat_on = bool(EAT and EAT.get("dir")) and bool(me.name)
    return {**users.me_info(me), "devices": devices.ENABLED and not config.readonly and bool(me.name),
            "personas": not config.readonly, "todos": not config.readonly and bool(me.name),
            "screenClock": bool(me.name), "diagnostics": 1 if me.name else 0, "eat": eat_on,
            "selfAdd": bool(SELF_ADD) and not config.readonly and bool(me.name), **({"eatCli": str(HERE / "cceat")} if eat_on else {})}


# ---------- 头像（见 users.set_avatar、js/avatar.js）：只有本人取得到、换得了自己的 ----------

@router.get("/api/avatar")
def get_avatar(me: Who = Depends(who)):
    """自己的头像。地址带着版本（?v=），换了头像地址就变，所以能长缓存；只给本人（private）"""
    got = users.avatar_file(me)
    if not got or not got[0].is_file():
        raise HTTPException(404, "未设置头像")
    return FileResponse(got[0], media_type=got[1], headers={"Cache-Control": "private, max-age=31536000, immutable"})


@router.put("/api/avatar")
async def put_avatar(request: Request, me: Who = Depends(who)):
    """换头像：请求体就是图片。边收边数，超过上限当场拒收，不先整个读进内存"""
    if int(request.headers.get("content-length") or 0) > users.AVATAR_MAX:
        raise HTTPException(413, f"头像不能超过 {users.AVATAR_MAX // 1024} KB")
    data = bytearray()
    async for chunk in request.stream():
        data += chunk
        if len(data) > users.AVATAR_MAX:
            raise HTTPException(413, f"头像不能超过 {users.AVATAR_MAX // 1024} KB")
    return {"avatar": await asyncio.to_thread(users.set_avatar, me, bytes(data))}


@router.delete("/api/avatar")
def delete_avatar(me: Who = Depends(who)):
    """恢复成文字头像"""
    return {"avatar": users.set_avatar(me, None)}


@router.post("/api/register")
def register(body: Cred, response: Response):
    """注册完直接登录。新注册的人用共用环境（users.register 存 sharedEnv），不再顺手建独立环境：独立环境要弃用了。"""
    token = users.register(body.name, body.password)
    return with_login(response, token, users.identify(token))


@router.post("/api/login")
def login(body: Cred, response: Response):
    token = users.login(body.name, body.password)
    return with_login(response, token, users.identify(token))


@router.get("/api/outer-gate")
def outer_gate(request: Request):
    """反向代理外层基础认证的第二道核对：外层 nginx 先比对共用口令，不匹配时经 auth_request 转来这里，
    用查看器自己的网页账号密码核对（users.outer_ok）。认得回 204，认不得回 401。反向代理侧与 auth_basic 配成 satisfy any 时质询头由 auth_basic 发出，
    这里不带；nginx 给了 X-Gate-Realm（单用 auth_request、没有 auth_basic 时）才带上这个 realm 的质询头。
    带了账号密码却对不上的另加 X-Gate: deny，nginx 记进访问日志，fail2ban 按它封 IP；没带账号密码（浏览器第一次来）不算输错"""
    kind, _, raw = (request.headers.get("authorization") or "").partition(" ")
    if kind.lower() == "basic" and raw.strip():
        try:
            pair = base64.b64decode(raw.strip(), validate=True)
        except (binascii.Error, ValueError):
            pair = b""
        try:
            text = pair.decode()   # 现在的浏览器按 UTF-8 发中文用户名
        except UnicodeDecodeError:
            text = pair.decode("latin-1")
        name, sep, password = text.partition(":")
        if sep and users.outer_ok(name, password):
            return Response(status_code=204)
        denied = {"X-Gate": "deny"}
    else:
        denied = {}
    realm = (request.headers.get("x-gate-realm") or "").replace('"', "")
    return Response(status_code=401, headers={**({"WWW-Authenticate": f'Basic realm="{realm}"'} if realm else {}), **denied})


@router.post("/api/logout")
def logout(request: Request, response: Response):
    users.logout(request.cookies.get(users.COOKIE))
    response.delete_cookie(users.COOKIE)
    return users.me_info(users.GUEST)


class PasswordBody(BaseModel):
    old: str
    new: str


@router.post("/api/password")
def change_password(body: PasswordBody, request: Request, response: Response):
    """改自己的密码。别的设备上的登录随之失效，这台换一张新的凭据接着用。"""
    me = who(request)
    token = users.change_password(me, body.old, body.new)
    return with_login(response, token, me)


class DisplayBody(BaseModel):
    display: str
    name: str | None = None   # 替谁改（注册名），不给是自己；替别人改只有查看器账号


@router.post("/api/display-name")
def set_display_name(body: DisplayBody, me: Who = Depends(who)):
    """改名：只改界面上显示的名字（users.set_display），注册名照旧是主键、照样能登录。交回改好的名字和整张对照表"""
    return {"display": users.set_display(me, body.name, body.display), "names": users.display_map()}


@router.get("/api/users")
def list_users(me: Who = Depends(who)):
    """全部用户名：选可见范围、查看器账号换主人时用。游客用不上，也不给看。"""
    if not me.name:
        raise HTTPException(401, "请登录后查看用户列表")
    return {"users": users.names()}


def with_titles(led: dict, snap: calls.Snapshot | None = None) -> dict:
    names = session_titles((s["sid"] for s in led["sessions"] if s.get("source") not in ("api", "voice")), snap)
    key_names = {"api-" + k["id"]: k["name"] for k in api_gateway._ACTIVE.keys.list(led["name"])}
    for s in led["sessions"]:
        if s.get("source") == "voice":   # 语音识别的花费合成的一条（users._ledger_now），没有会话可打开
            s["title"] = "语音输入 · DeepSeek"
        elif s.get("source") == "api":
            rec = api_gateway._ACTIVE.conversations.get(s["sid"])
            s["title"] = "API · " + (rec["key_name"] if rec else key_names.get(s["sid"], "历史密钥"))
            if rec:
                s["path"] = "api-session/" + s["sid"] + ".jsonl"
        else:
            s.update(names.get(s["sid"], {}))
    return led


@router.get("/api/ledger")
def my_ledger(me: Who = Depends(who)):
    """自己的账：收到的每一笔、名下每个会话在限量号上花了多少、余额。"""
    if not me.name:
        raise HTTPException(401, "游客没有账本，请登录后查看")
    # 账本页现清点一趟：不给清点就用几秒内共用的那趟（users.shared_snapshot），刚写下的调用可能还没进来；配名字也从这次清点里找文件
    snap = users.all_sessions_snapshot()
    return Json(with_titles(users.ledger(me.name, snap), snap))   # 名下几千个会话，不在事件循环里过 jsonable_encoder


# ---------- 账号页的几张图（stats.py，前端 js/stats.js）----------

@router.get("/api/balance-history")
def balance_history(days: float = 30, me: Who = Depends(who)):
    """余额最近 days 天的曲线，每小时一个点，最后一点就是此刻的余额（和账本同一个数）"""
    if not me.name:
        raise HTTPException(401, "游客没有账本，请登录后查看")
    return stats.balance_series(me.name, max(1.0, min(days, 31)))


@router.get("/api/owned")
def owned_accounts(me: Who = Depends(who)):
    """自己是号主的号：起算以后自己和别人各在上面花了多少、几个人用过（号的额度、到期时间前端从额度接口拿）"""
    if not me.name:
        raise HTTPException(401, "请登录后查看")
    return {"accounts": stats.owned(me.name)}


@router.get("/api/usage-stats")
def usage_stats(days: float = 3, user: str | None = None, me: Who = Depends(who)):
    """用量统计页：user 不给是自己，all 是所有人，查看器账号还能写某个人。花得最多的几个会话配上名字（看得到的才配）"""
    out = stats.usage(me, days, user)
    top = out["sessions"].get("top") or []
    names = session_titles(s["sid"] for s in top if not s["sid"].startswith("api-"))
    for s in top:
        s["title"] = "API 调用" if s["sid"].startswith("api-") else (names.get(s["sid"]) or {}).get("title") or ""
    # 屏幕时间实测里看得最久的几个会话（stats.usage 只在看自己或查看器账号看时给）
    seen = (out.get("screen") or {}).get("sessions") or []
    names = session_titles(s["sid"] for s in seen if s["sid"] and not s["sid"].startswith(("tab:", "new")))
    for s in seen:
        s["title"] = (names.get(s["sid"]) or {}).get("title") or ""
    return Json(out)


@router.post("/api/screen/report")
async def screen_report(request: Request, me: Who = Depends(who)):
    """屏幕时间实测（screenclock.py、js/screen-clock.js）：浏览器每分钟报一次，转到后台时用 sendBeacon 补报（发的是纯文本，这里自己解析）。
    记到登录的人名下，批次里不带人名，替不了别人报；标签页只换成这个人看得到的会话。读写盘在线程里做，事件循环不等"""
    if not me.name:
        raise HTTPException(401, "请登录后再记屏幕时间")
    if _screen_report_slots.locked():
        raise HTTPException(503, "记录上报繁忙，请稍后补传", headers={"Retry-After": "5"})

    def sid_of(tid):
        tab = tabs.get(tid)
        return tab.sid if tab and users.can_see(me, tab.sid) else None
    def receive(raw):
        body = json.loads(raw)
        if not isinstance(body, dict) or not isinstance(body.get("batches", []), list):
            raise ValueError("批次格式不对")
        batches = body.get("batches", [])
        if len(batches) > screenclock.MAX_BATCHES:
            raise ValueError("一次上报的批次太多")
        diag = [b for b in batches if isinstance(b, dict) and b.get("diag") == 1]
        normal = [b for b in batches if not (isinstance(b, dict) and b.get("diag") == 1)]
        # 诊断不经过屏幕时间解析、首次实测标记或统计缓存，也不受14天窗口限制。
        out = diagnostics.receive(me.name, diag) if diag else {"ok": [], "bad": []}
        if normal or body.get("lost"):
            old = screenclock.receive(me.name, {**body, "batches": normal}, sid_of)
            for k in ("ok", "bad"):
                out[k].extend(old[k])
        return out
    async with _screen_report_slots:
        raw = bytearray()
        try:
            # 请求体限长、限时；JSON校验、序列化与写盘都在工作线程内。
            async with asyncio.timeout(15):
                async for chunk in request.stream():
                    if len(raw) + len(chunk) > screenclock.MAX_BODY:
                        raise HTTPException(413, "记录上报过大，请分批补传")
                    raw.extend(chunk)
            job = asyncio.create_task(asyncio.to_thread(receive, raw))
            try:
                return await asyncio.shield(job)
            except asyncio.CancelledError:
                # 客户端走了也等这笔写完再归还名额，不能让取消请求绕过并发上限。
                await job
                raise
        except TimeoutError:
            raise HTTPException(408, "记录上报超时，请稍后补传")
        except ValueError:
            raise HTTPException(400, "记录上报格式不正确，原件应保留")


@router.get("/api/screen-time")
def screen_time(day: str | None = None, user: str | None = None, me: Who = Depends(who)):
    """某人某一天的屏幕时间实测（日报、按待办分时间用）：每个钟点、每台设备、每个会话、每个气泡的分钟数。
    day 不给是今天；user 不给是自己，查看器账号能看别人。会话配上名字（看得到的才配）"""
    if not me.name:
        raise HTTPException(401, "请登录后查看屏幕时间")
    whom = user or me.name
    if whom != me.name and not me.admin:
        raise HTTPException(403, "只有查看器账号可以查看其他用户的屏幕时间")
    try:
        out = screenclock.day_detail(day or time.strftime("%Y-%m-%d"), whom)
    except ValueError:
        raise HTTPException(400, f"日期要写成 {time.strftime('%Y-%m-%d')} 这样")
    sids = [s["sid"] for s in out["sessions"] if s["sid"] and not s["sid"].startswith(("tab:", "new"))]
    names = session_titles(sids)
    for s in out["sessions"]:
        s["title"] = (names.get(s["sid"]) or {}).get("title") or ""
    return out


@router.get("/api/board")
def balance_board(mins: float | None = None):
    """余额看板：除查看器账号以外每个人的余额，按余额从多到少。谁都能看（游客也能），不含账本明细。
    给了 mins 就再带上每人最近这么多分钟的用量，前端拿来排序（和用户管理一样）。"""
    return Json({"users": users.board(recent_since(mins)), "overdraft": users.OVERDRAFT})


@router.get("/api/admin/users")
def admin_users(mins: float | None = None, me: Who = Depends(who)):
    """用户名单和每人的账；给了 mins 就再带上每人（和无主会话）最近这么多分钟的用量。"""
    users.need_admin(me)
    return Json(users.roster(recent_since(mins)))


TRAFFIC_ALERT_PER_HOUR = 1024 ** 3   # 一个会话一小时里往外传超过这么多就标红（出过一个会话一小时空转传掉好几 GB 的事）


def cost_audit_access(account: str, me: Who):
    if not me.name or not (me.admin or owns(me.name, account)):
        raise HTTPException(403, '只有号主或查看器账号可以查看平台账单')
    if not platform_costs.enabled(account):
        raise HTTPException(404, '此账号尚未开启平台账单查询')


@router.get('/api/platform-costs/{account}')
def get_platform_costs(account: str, limit: int = 100, me: Who = Depends(who)):
    cost_audit_access(account, me)
    try:
        return JSONResponse(platform_costs.report(account, limit), headers={'Cache-Control': 'no-store'})
    except platform_costs.CostError as exc:
        raise HTTPException(400, str(exc)) from None
    except (OSError, platform_costs.sqlite3.Error) as exc:
        raise HTTPException(503, f'平台账单存盘读不了（{type(exc).__name__}）') from None


@router.post('/api/platform-costs/{account}/refresh')
def refresh_platform_costs(account: str, me: Who = Depends(who)):
    cost_audit_access(account, me)
    if config.readonly:
        raise HTTPException(403, '只读实例不能同步平台账单')
    try:
        platform_costs.sync(account)
        return JSONResponse(platform_costs.report(account), headers={'Cache-Control': 'no-store'})
    except platform_costs.CostError as exc:
        raise HTTPException(502, str(exc)) from None
    except (OSError, platform_costs.sqlite3.Error) as exc:
        raise HTTPException(503, f'平台账单同步存不下来（{type(exc).__name__}）') from None


@router.get('/platform-costs')
def platform_costs_page(account: str, me: Who = Depends(who)):
    cost_audit_access(account, me)
    return FileResponse(HERE / 'static/platform-costs.html', headers={'Cache-Control': 'no-store'})


@router.get("/api/admin/traffic")
def admin_traffic(hours: float = 24, me: Who = Depends(who)):
    """流量（查看器账号）：网络闸门记下的每条连接（gate.py「数字节」、数据目录的 traffic.jsonl），最近 hours 小时按会话、按号加起来。
    按会话：这个会话的 CLI 自己的连接（GPT 号到本机翻译层的那段也算，量的就是它发出去的请求）；按号：真正出网的部分
    （不算本机那段，翻译层去 chatgpt.com 的算在号上，分不到会话）。某个小时传得特别多的会话标出来（alert）。
    文件读不了要报错，不能当成没有流量。按小时攒好的在 ledger/traffic.py（后台记着读到哪、只读新增的），这里只加起来，「最近 N 小时」按整点算。"""
    users.need_admin(me)
    from ledger import agg, traffic
    try:
        sess, accts = traffic.totals(hours)
    except OSError as e:
        raise HTTPException(500, f"无法读取流量记录 {traffic.PATH}：{e}")
    # 名字从后台汇总最近那趟清点里找（找文件、拿大小和修改时间都不用再经小助手去问）；
    # 不写记录的会话（保温的分叉，闸门记了 nofile）本来就没有文件，不去找
    st = agg.view()
    names = session_titles([s["sid"] for s in sess if not s.get("nofile")], st.snap if st is not None else None)
    out = [{**s, **names.get(s["sid"], {}), "owner": users.owner_of(s["sid"]), "alert": s["peakHour"] >= TRAFFIC_ALERT_PER_HOUR}
           for s in sess]
    out.sort(key=lambda x: -x["up"])
    return {"hours": hours, "sessions": out, "accounts": sorted(accts, key=lambda x: -x["up"]),
            "alertPerHour": TRAFFIC_ALERT_PER_HOUR}


@router.get("/api/admin/ledger")
def admin_ledger(name: str, me: Who = Depends(who)):
    users.need_admin(me)
    snap = users.all_sessions_snapshot()   # 现清点，理由同 my_ledger
    return with_titles(users.ledger(name, snap), snap)


class GrantBody(BaseModel):
    user: str
    amount: float
    note: str = ""


@router.post("/api/admin/grant")
def admin_grant(body: GrantBody, me: Who = Depends(who)):
    """发额度（负数就是扣回来），单位是点（5 小时额度的百分之几）。
    发完前端自己重取名单（要带上最近 N 分钟的用量），这里只回这一笔。"""
    return users.grant(me, body.user, body.amount, body.note)


class GrantPlanBody(BaseModel):
    user: str
    amount: float
    note: str = ""
    parts: int = users.PLAN_PARTS
    days: float = users.PLAN_DAYS
    start: float | None = None   # 开始时刻（unix 秒），不给就是现在；可以是以前


@router.post("/api/admin/grant-plan")
def admin_grant_plan(body: GrantPlanBody, me: Who = Depends(who)):
    """额度计划（users.grant_plan）：总额分几期发，从开始时刻发第一期，之后每隔几天到期一期。单位同发额度，是点。
    界面上只填总额和开始日期，期数和间隔用默认的（4 期、每 7 天）。回这份计划，前端自己重取名单。"""
    return users.grant_plan(me, body.user, body.amount, body.note, body.parts, body.days, body.start)


class PlanIdBody(BaseModel):
    id: str


@router.post("/api/admin/grant-plan/revoke")
def admin_revoke_plan(body: PlanIdBody, me: Who = Depends(who)):
    """撤销额度计划：当作没发生过，已经发了的几期一起收回（users.revoke_plan）。"""
    return users.revoke_plan(me, body.id)


@router.post("/api/admin/grant-plan/stop")
def admin_stop_plan(body: PlanIdBody, me: Who = Depends(who)):
    """终止额度计划：已经发了的几期保留，余下的不再发（users.stop_plan）。"""
    return users.stop_plan(me, body.id)


@router.post("/api/admin/password")
def admin_password(body: Cred, me: Who = Depends(who)):
    """给忘了密码的人重设一个；这个人在所有设备上的登录都失效。"""
    users.reset_password(me, body.name, body.password)
    return {"ok": True}


class NewUserBody(BaseModel):
    name: str
    on: bool


@router.post("/api/admin/newuser")
def admin_newuser(body: NewUserBody, me: Who = Depends(who)):
    """查看器账号改某人只用独立环境（on）还是也能选共用环境（users.set_new；接口名沿用以前的新用户）。只改界面上怎么给他看：
    已经建好的独立环境、已有的会话都不动；改成只用独立环境时他还没有独立环境，下次打开网页会自动建。"""
    users.set_new(me, body.name, body.on)
    return {"ok": True, "newUser": users.is_new(body.name)}


class OverdraftBody(BaseModel):
    name: str
    value: float | None = None   # 点；不给（None）就是回到大家默认的线


@router.post("/api/admin/overdraft")
def admin_overdraft(body: OverdraftBody, me: Who = Depends(who)):
    """查看器账号给某人单独设透支线（users.set_overdraft）：他的余额降到这条线就不能再用限量号。"""
    users.set_overdraft(me, body.name, body.value)
    return {"ok": True, "overdraft": users.overdraft_of(body.name)}
