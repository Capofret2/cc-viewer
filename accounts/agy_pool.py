"""反重力（agy）号按额度池预定、预测拦截和开窗。

agy 号的额度分两个池，各管各的：Gemini 模型一份（gemini_five、gemini_week），Claude 和 GPT 模型一份（other_five、other_week），
读数来自 `agy -p /quota`（convo/antigravity.py 的 quota_parse，存在数据目录 antigravity/quota/<号编号>.json）。
预定按池下：池键写成「号名#gemini」「号名#other」，在 ledger/reserve.py 里池键就当一个号用（reservations.jsonl 的 account 写池键），
窗口、周、蓝条、撤销、退款全照 Claude 号那一套；这里负责把池键接到额度读数、换算、调用归池、号主和收钱上：
- 额度快照（snap）：把池的两栏换成 five_hour / seven_day 的样子，core.quota.account_quota 遇到池键就用它。
  没有 5 小时栏的池（例如免费档的 Gemini 池只有本周栏）当只有周额度，登记进 instance.WEEK_ONLY（同一个集合对象，各处判断都看它）。
  栏还没开始计时（剩 100%、重置时刻是空的，quota_parse 记 None）：5 小时栏照没有正在走的窗口算；本周栏按「此刻开始」算重置时刻，
  订了以后开窗服务马上替号发一句把这一周开起来，两边差不了几分钟。
- 调用归池（call_account）：调用的模型名 gemini-* 归 Gemini 池（Orchestrator 的编号也是 gemini- 开头），claude-*、gpt-* 归另一个池。
- 换算（pts_per_five、five_in_week）：每个池一组，instance.pts_per_five / five_in_week 遇到池键转到这里。
- 号主、收不收钱、开关别人预定、号主折扣、到期都按真号名（base_of），池只是同一个号的两份额度。
- 预测拦截（block_reason、watch_step）：agy 没有钩子，发一轮之前（agy_print.PrintDriver.say_once）核一次，
  一轮里每来一步用量（step）在后台再核一次，这个人在这个池里能用的（绿的加自己的蓝，别人的预定算用掉）不够下一步就拦下、停掉这一轮。
- 开窗（keep_windows）：agy 的窗口也是第一次用才开始计时，池上还有没过去的预定时，由开窗服务（accounts/keeper.py）每圈看一次，
  窗口没在走就替号发一句最小的请求（池里最便宜的模型），再查一次额度确认开成了。
只对配了原生单价的号（instance.NATIVE）开放：没有单价的号收不了钱，也就没有按价卖额度这回事。
"""
import asyncio
import json
import math
import threading
import time

from core import instance
from core.instance import DATA, NATIVE

SEP = "#"
POOLS = {"gemini": "Gemini", "other": "Claude/GPT"}
FIVE = 5 * 3600
WEEK = 7 * 86400
ROOT = DATA / "antigravity"

# 每个池的换算：pts_per_five 是 5 小时 1% 合多少点（按原生号的元单价算，1 元 = rates.YUAN 点），
# five_in_week 是 5 小时的 1% 约合本周百分之几。只有本周栏的池（WEEK_ONLY）「5 小时 1%」只是计价单位，按 five_in_week 折成本周。
# Gemini 池的点数按模型权重折成基准模型的扣法（QUOTA_WEIGHT），换算按历史读数与用量拟合：Pro 5 小时 1% 合 2.92 点、折合本周 0.26。
CONV = {"gemini": {"pts_per_five": 2.92, "five_in_week": 0.26},
        "other": {"pts_per_five": 1.24, "five_in_week": 0.50}}
# 按套餐的换算：号的套餐在加号核对时读启动横幅检测（convo/antigravity.py 的 plan_probe，存在 antigravity/plans.json 的 tier），
# 检测出来的套餐在这里有一档就盖在上面的默认（Pro）上。Ultra 的 Claude/GPT 池与免费档未单独拟合，暂照默认。
# 没检测出套餐的号照默认算，加号页上写明没检测出来
TIER_CONV = {"ultra": {"gemini": {"pts_per_five": 10.59, "five_in_week": 0.27}}}
# 账号表上展示用的倍数（scale）按套餐另写，不拿混模型的换算值现比：Ultra 的 Gemini 池按同模型实测比例取 5 倍，满额约 500%，同 Claude 的 5x。
# 只管显示：额度判断、预定换算、拦截、价钱照旧按 TIER_CONV。
TIER_SCALE = {"ultra": {"gemini": {"five": 5.0, "week": 5.0}}}
# Ultra 分 5 倍档和 20 倍档（accounts/agy_scale.py，由号主选择），TIER_CONV、TIER_SCALE 的 Ultra 那一档对应 5 倍档。
# 20 倍档按名义倍数比，5 小时 1% 合的点数、账号表上的倍数都乘 4，本周和 5 小时的比例照旧；后续单独拟合值可写进 CONV_FILE 覆盖。
# 只乘 Ultra 有拟合值的池（Gemini）：别的池 Ultra 本来就照 Pro 的默认，大多少不知道。还没选档位的照 5 倍档算（热会话名额那边按 20 倍档限）
ULTRA_20X = 4.0


def ultra_factor(base: str | None, pool: str) -> float:
    """这个号这个池的换算、展示倍数在 Ultra 那一档上再乘几倍：号主选了 20 倍档的 Ultra 号、Ultra 有拟合值的池是 ULTRA_20X，别的都是 1。"""
    t = tier(base)
    if pool not in (TIER_CONV.get(t) or {}) or t != "ultra":
        return 1.0
    from accounts import agy_scale
    return ULTRA_20X if agy_scale.declared(base) == 20 else 1.0
# 扣额度的模型权重：按分模型拟合，同样按原价花 1 元，Carbon（及同价的 Argon）扣的 Gemini 额度约为 Neon 的 2.08 倍，
# Hydrogen、Flash 与 Neon 接近。额度侧算点数（预测拦截估一步的 _rate、估下一次的 reserve.next_cost、预定扣用量的 reserve._points）乘它，
# 换算常数按同一口径拟合；记账照旧按单价和 price_steps，不乘它。
# Orchestrator（Carbon）结账时实际模型报成 gemini-pro-orchestrator，单价与权重均照 Carbon。
QUOTA_WEIGHT = {"gemini-4-carbon": 2.08, "gemini-4-argon": 2.08, "gemini-pro-orchestrator": 2.08}


def quota_weight(model) -> float:
    """这个模型扣额度按原价的几倍算（QUOTA_WEIGHT，模型名开头对得上；带档位、@号名后缀的也认），别的模型是 1"""
    m = str(model or "").split("@")[0]
    for k, w in QUOTA_WEIGHT.items():
        if m.startswith(k):
            return w
    return 1.0
PLAN_FILE = ROOT / "plans.json"
PLAN_LABEL = {"ultra": "Ultra", "pro": "Pro", "free": "免费档"}
# 按号另配的换算（数据目录里的小文件，查看器只读、改了马上生效）：{号名: {池: {pts_per_five, five_in_week}}}，盖在套餐那一档上面。
# 留给套餐相同、额度却明显不同的号（比如号主在外面也用、读数对不上的），一般不用写
CONV_FILE = ROOT / "pool_conv.json"


def split(account: str | None) -> tuple[str | None, str | None]:
    """池键拆成 (号名, 池)；不是池键是 (原样, None)。"""
    if account and SEP in account:
        base, pool = account.rsplit(SEP, 1)
        if pool in POOLS and base in NATIVE:
            return base, pool
    return account, None


def key(base: str, pool: str) -> str:
    return f"{base}{SEP}{pool}"


def is_pool(account: str | None) -> bool:
    return split(account)[1] is not None


def base_of(account: str | None) -> str | None:
    """池键换回号名，别的原样：号主、收不收钱、开关预定、折扣、调用索引都按号名。"""
    return split(account)[0]


def native(account: str | None) -> bool:
    """这个号的调用要按池分：配了原生单价的 agy 号。"""
    return bool(account) and account in NATIVE


def pool_of_model(model: str | None) -> str | None:
    m = (model or "").split("@account=")[0].lower()
    if m.startswith("gemini-"):
        return "gemini"
    if m.startswith(("claude-", "gpt-")):
        return "other"
    return None


def call_account(account: str, model: str | None) -> str:
    """一次调用记在哪个号上（预定按它分）：agy 号的调用按模型归到池键，认不出模型的、别的号原样。"""
    pool = pool_of_model(model) if native(account) else None
    return key(account, pool) if pool else account


def conv(account: str) -> dict:
    """这个池的换算：默认（Pro）上面先盖检测出的套餐那一档（TIER_CONV），再盖按号另配的（CONV_FILE）；
    另配里写得不对的项（不是正的有限数）不用、照前面的，并在日志里说一次。"""
    base, pool = split(account)
    out = dict(CONV[pool])
    out.update((TIER_CONV.get(tier(base)) or {}).get(pool) or {})
    out["pts_per_five"] *= ultra_factor(base, pool)   # 20 倍档的 Ultra 号（见 ULTRA_20X）
    for k, v in (((_read(CONV_FILE) or {}).get(base) or {}).get(pool) or {}).items():
        if k in out and isinstance(v, (int, float)) and math.isfinite(v) and v > 0:
            out[k] = float(v)
        elif (base, pool, k) not in _told:
            _told.add((base, pool, k))
            print(f"{CONV_FILE} 里 {base} 的 {pool} 池 {k}={v!r} 用不了（要正数），照默认 {out.get(k)}", flush=True)
    return out


_told: set = set()


def plan_of(base: str | None) -> dict:
    """这个号检测出的套餐记录（convo/antigravity.py 的 plan_probe 写的）：{plan, tier, ts[, error]}，没检测过是 {}。"""
    aid = aid_of(base) if base else None
    rec = (_read(PLAN_FILE) or {}).get(aid) if aid else None
    return rec if isinstance(rec, dict) else {}


def tier(base: str | None) -> str | None:
    return plan_of(base).get("tier")


def scale(account: str) -> dict:
    """账号表上展示用的倍数，同 Claude 大号的「5x」：这个池 5 小时、本周的 1% 各是 Pro 默认的几倍，只给比 1 大的。
    只给前端画格子、写总百分比用；额度判断、预定、拦截、本轮额度照旧按这个池自己的百分比（同 GPT 号的 display_scale）。
    套餐在 TIER_SCALE 里有写的按写的（Ultra 的 Gemini 池 5 倍），没写的照换算现比。"""
    base, pool = split(account)
    if (fixed := (TIER_SCALE.get(tier(base)) or {}).get(pool)) is not None:
        f = ultra_factor(base, pool)   # 20 倍档的 Ultra 号：5 倍档的 5 倍再乘 4，满额约 2000%
        return {k: v * f for k, v in fixed.items()}
    c, d = conv(account), CONV[pool]
    five = c["pts_per_five"] / d["pts_per_five"]
    week = (c["pts_per_five"] / c["five_in_week"]) / (d["pts_per_five"] / d["five_in_week"])
    return {k: round(v, 2) for k, v in (("five", five), ("week", week)) if v > 1.05}


def pts_per_five(account: str) -> float:
    return conv(account)["pts_per_five"]


def five_in_week(account: str) -> float:
    return conv(account)["five_in_week"]


# ---------- 读数 ----------

_files: dict[str, tuple[tuple, object]] = {}   # 文件 → ((inode, 修改时间 ns, 大小), 内容)：没变就不再打开（预测拦截每一步都要看）
_files_lock = threading.Lock()


def _read(path):
    try:
        st = path.stat()
        stamp = (st.st_ino, st.st_mtime_ns, st.st_size)
        with _files_lock:
            hit = _files.get(str(path))
        if hit and hit[0] == stamp:
            return hit[1]
        value = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    with _files_lock:
        _files[str(path)] = (stamp, value)
    return value


def aid_of(base: str) -> str | None:
    """号名对应的号编号（antigravity/accounts.json 的 label）。"""
    for aid, row in (_read(ROOT / "accounts.json") or {}).items():
        if isinstance(row, dict) and (row.get("label") or aid) == base:
            return aid
    return None


def reading(base: str) -> dict | None:
    """这个号最新一次额度读数（antigravity.quota_save 写的那份）：{ts, agy: {gemini_week: {...}, ...}}。"""
    aid = aid_of(base)
    return _read(ROOT / "quota" / f"{aid}.json") if aid else None


def snap(account: str, now: float | None = None) -> dict:
    """池的额度快照，样子同 core.quota.account_quota：{five_hour: {used_percentage, resets_at, ts}, seven_day: {...}}。
    没读数是 {}（不知道就不拦、不能订）。没有 5 小时栏的池登记进 WEEK_ONLY，有了再拿掉。"""
    base, pool = split(account)
    now = time.time() if now is None else now
    rec = reading(base) if pool else None
    if not rec:
        return {}
    lanes, ts, out = rec.get("agy") or {}, rec.get("ts"), {}
    for kind, name in (("five", "five_hour"), ("week", "seven_day")):
        lane = lanes.get(f"{pool}_{kind}")
        if not isinstance(lane, dict) or lane.get("used_percentage") is None:
            continue
        w = {"used_percentage": float(lane["used_percentage"]), "resets_at": lane.get("resets_at"), "ts": ts}
        if not w["resets_at"]:
            w["used_percentage"] = 0.0   # 还没开始计时：这一栏是满的
            if kind == "week":
                w["resets_at"], w["pending"] = now + WEEK, True
        out[name] = w
    if out.get("seven_day") and not out.get("five_hour"):
        instance.WEEK_ONLY.add(account)
    else:
        instance.WEEK_ONLY.discard(account)
    return out


# ---------- 网页上的权限 ----------

def check_access(me, account: str, book: bool = False):
    """预定面板、下单前：看的人看得见这个号（同 acp_viewer.native_visible），不然和别的号一样报找不到；
    号要能发话（acp_viewer.active_account：启用、登录、核对过、到了计价生效时刻、号主和计费对齐），不能用的照它的原话报。"""
    from fastapi import HTTPException
    from convo import acp_viewer as av
    base = base_of(account)
    row = av.account_row(base)
    if not row or not av.native_visible(row, me):
        raise HTTPException(404, "未找到该账号")
    av.active_account(base)


def title(account: str) -> str:
    base, pool = split(account)
    return f"{base} · {POOLS[pool]}" if pool else account


def decorate_view(view: dict, me):
    """/api/quota 的 agyQuota（号名 → 读数，原地改）：检测出套餐的号带 plan（Ultra、Pro、免费档），比 Pro 大的池带 scale（scale()）；
    配了单价的号带 reserve: true（前端据此放预定入口）；
    别人在池里订下、还没用掉的写进那一栏的 hold（单位同那一栏的 used_percentage），自己的预定放进 mine[池]（同 Claude 号的 mine）。"""
    from ledger import reserve
    now, user = time.time(), getattr(me, "name", None)
    for base, v in view.items():
        if not isinstance(v, dict):
            continue
        if (t := tier(base)) in PLAN_LABEL:
            v["plan"] = PLAN_LABEL[t]   # 检测出的套餐（Ultra、Pro、免费档）：账号表现在只用下面的 scale 画格子，这一项留给要写套餐名的地方
        if not native(base):
            continue
        v["reserve"] = True
        if sc := {pool: s for pool in POOLS if (s := scale(key(base, pool)))}:
            v["scale"] = sc   # 比 Pro 大的池：前端照 Claude 大号那样按格子画、写总百分比
        for pool in POOLS:
            k = key(base, pool)
            sn = snap(k, now)
            hs = reserve.holdings(k, sn, now) if sn else {}
            if not hs:
                continue
            others = [h for u, h in hs.items() if u != user]
            if isinstance(lane := v.get(f"{pool}_five"), dict):
                lane["hold"] = round(sum(h["ff"] + h["fb"] for h in others), 4)
            if isinstance(lane := v.get(f"{pool}_week"), dict):
                lane["hold"] = round(sum(h["lock"] for h in others), 4)
            if user in hs:
                v.setdefault("mine", {})[pool] = {f: round(x, 4) for f, x in hs[user].items()}


# ---------- 预测拦截 ----------

STEP_GAP = 3.0   # 一轮里每来一步用量就核一次，同一个会话最多这么多秒核一次（流式正文的每一小段都带着用量）
_seen: dict[str, tuple] = {}   # 会话编号 → (这一轮开始的时刻, {步骤 → 第一次看到的时刻})：读数之后才来的步骤才算进「读数以后又用了多少」
_watching: dict[str, float] = {}   # 会话编号 → 上次核的时刻


def _rate(model: str, base: str) -> dict | None:
    """额度这边用的单价：原价乘扣额度的模型权重（quota_weight），不乘调价"""
    from core import rates
    table = rates.load()
    r = rates.rate(table, rates.billing_model(model, base))
    w = quota_weight(model)
    return {k: v * w if isinstance(v, (int, float)) and not isinstance(v, bool) else v for k, v in r.items()} if r and w != 1.0 else r


def _step_points(u: dict, r: dict) -> float:
    """一步的原始用量按单价算多少点：输出不含思考（total_tokens = 输入 + 输出），思考按输出价另算。"""
    return (u.get("input_tokens", 0) * r["in"] + u.get("cache_write_tokens", 0) * r["cw"] + u.get("cache_read_tokens", 0) * r["cr"]
            + (u.get("output_tokens", 0) + u.get("thinking_tokens", 0)) * r["out"]) / 1e6


def _stamps(d) -> dict:
    sid, t0 = d.session_id, getattr(d, "round_t0", None)
    got = _seen.get(sid)
    if not got or got[0] != t0:
        got = _seen[sid] = (t0, {})
    return got[1]


def note_step(d, step: str):
    """驱动收到一步用量时当场记下时刻（agy_print.PrintDriver.step 调）：读数之后才来的步骤才算进「读数以后又用了多少」。
    不能等核额度时才记：核的那一刻往往晚于中间的一次读数，读数里已经包含的步骤会被重复计入而提前误拦"""
    _stamps(d).setdefault(step, time.time())


def _round_costs(d, model: str, base: str, since: float) -> tuple[float, float]:
    """这一轮里读数之后才来的步骤一共多少点，和最后一步多少点（估下一步）。没记下时刻的步骤（note_step 之前就有的）按这一轮开始的时刻算。"""
    r = _rate(model, base)
    if not r:
        return 0.0, 0.0
    stamps, t0 = _stamps(d), getattr(d, "round_t0", None) or 0.0
    spent, last = 0.0, 0.0
    for k, u in list(getattr(d, "round_steps", {}).items()):
        p = _step_points(u, r)
        last = p
        # 每次调用后已经结算进记录的（agy_print.PrintDriver.settle_some 标了 settled），读数以后的那部分 estimated 已经从记录里算过，这里不再重复加
        if stamps.get(k, t0) > since and not u.get("settled"):
            spent += p
    return spent, last


def _first_step(d, model: str, base: str) -> float:
    """一轮开头第一步大约多少点：照 Claude 号的估法（reserve.next_cost，接着上一次的缓存、输出取最近的中位数），按号名的单价算。估不出是 0。"""
    from ledger import reserve
    try:
        pct, _ = reserve.next_cost(getattr(d, "path", None), base, model)
        return pct * instance.pts_per_five(base)
    except Exception:
        return 0.0


def block_reason(d, mid_round: bool = False) -> str | None:
    """这个反重力会话接下来这一步该不该拦：这个人在这个池里此刻能用的（绿的加自己的蓝，别人的预定算用掉，读数以后的消耗按单价补上）
    不够下一步就返回原因（给人看），够、不归哪个池、没读数（不知道就没法预测）都是 None。不留余量，和 Claude 号的预测拦截同一条规矩。"""
    base = getattr(d, "account", None)
    if not native(base):
        return None
    if not mid_round:
        # 热会话名额（accounts/hot_slots.py）：网页发话、传话、新建、分身之前已经过了闸门、记着放行，这里照样放；定时叫醒、后台任务的通知这类
        # 没经过那几处的冷了再热要占名额，满了这一轮不发、原因写进会话。放在这里是因为反重力驱动发一轮（say_once、compact_once）之前都调它
        from accounts import hot_slots
        if why := hot_slots.gate_driver(d):
            return why
    model = (getattr(d, "round_key", None) or (getattr(d, "model", None),))[0]
    pool = pool_of_model(model)
    if not pool:
        return None
    from core.quota import can_pay, room_for
    from ledger import users, reserve
    k, now = key(base, pool), time.time()
    payer = users.owner_of(d.session_id)
    pay = can_pay(payer, k)
    sp, sn = room_for(payer, k, now, pay=pay)
    if sp is None:
        return None
    since = max((w.get("ts") or 0) for w in (sn.get("five_hour"), sn.get("seven_day")) if w) if sn else 0
    spent, last = _round_costs(d, model, base, since) if mid_round else (0.0, 0.0)
    nxt = last if mid_round else _first_step(d, model, base)
    per = pts_per_five(k)
    left = sp["total"] - spent / per
    if left > 0 and left >= nxt / per:
        return None
    blue = sp["ff"] + sp["wf"] + sp["fb"] + sp["wb"]
    if not pay and blue <= 0:
        return f"余额不足，{title(k)} 这个额度池里也没有自己的预定可用，这一步没有发出去。"
    w = sn.get("seven_day" if sp.get("weekBound") or k in instance.WEEK_ONLY else "five_hour") or {}
    when = f"{reserve.clock(w['resets_at'])} 重置" if w.get("resets_at") and not w.get("pending") else "窗口还没开始计时"
    span = "本周" if sp.get("weekBound") or k in instance.WEEK_ONLY else "5 小时"
    return (f"{title(k)} 的{span}额度不够下一步了（别人预定的部分不能用），{when}。"
            f"可以换到别的号或别的模型，或者等重置以后再发。")


async def watch_step(d):
    """一轮里来了一步用量：最多每 STEP_GAP 秒在后台核一次，不够了就写明原因、停掉这一轮（同点了停止）。
    查不准（出错）不拦：发一轮之前那道已经核过，这里只是一轮很长时的补充，出错只记日志。"""
    sid = d.session_id
    now = time.monotonic()
    if now - _watching.get(sid, -math.inf) < STEP_GAP:
        return
    _watching[sid] = now
    try:
        why = await asyncio.to_thread(block_reason, d, True)
    except Exception as e:
        print(f"反重力会话 {sid} 一轮中核额度出错：{type(e).__name__}: {e}", flush=True)
        return
    if why and d.turn and not d.stopping:
        print(f"反重力会话 {sid} 一轮中额度不够，停下这一轮：{why}", flush=True)
        await d.emit("system", subtype="acp_error", content=why)
        await d.interrupt()


# ---------- 开窗 ----------

KICK_PROMPT = "只回复一个字：好"
KICK_MODELS = {"gemini": ("gemini-3.8-flash-low", "gemini-3.8-flash", "gemini-4-hydrogen-low", "gemini-4-hydrogen"),
               "other": ("gpt-oss-120b-medium", "gpt-oss-120b", "claude-sonnet-4-6", "claude-sonnet-5-5")}
KICK_GAP = 300    # 同一个池没开成，隔多久再开（agy 一次要十几秒，登录、网络这类问题不会马上好）
KICK_PLAIN_MAX = 3600   # 没预定的池连着开不成，隔的时间从 KICK_GAP 起每次翻倍，到这么久为止（有预定的照旧每 KICK_GAP 秒再开）
KICK_FRESH = 180  # 读数旧过这么多秒，开之前先现查一次额度：窗口可能已经被人用开了，免得重复开
EFFORTS = ("-low", "-medium", "-high", "-xhigh", "-max", "-thinking")
_kick_fails: dict[str, int] = {}   # 池键 → 没预定的池连着开不成几次（开成了清掉），退避用
# 开窗以后隔这么久再核对窗口开没开：额度只给整数百分比，刚开的窗口剩 100%、重置时刻又正好是「现在 + 5 小时」，和没开始的分不出
# （antigravity.quota_parse 把这种当没开始，容差 ROLLING_SLACK 300 秒；若开窗后立刻核对会把刚开成的池误判为未开而重复发送）。
# 核对之前这个池不再开，核对只认开窗 ROLLING_SLACK 秒以后现查的读数
KICK_VERIFY = 360
KICKS_FILE = ROOT / "keeper_kicks.json"   # _kicked 存盘：开窗服务换进程（改代码、改配置）以后接着等核对，不在看不准的那几分钟里重开


def _load_kicks() -> dict[str, float]:
    try:
        return {str(k): float(v) for k, v in json.loads(KICKS_FILE.read_text()).items()}
    except (OSError, ValueError, AttributeError, TypeError):
        return {}


def _save_kicks():
    import os
    try:
        tmp = KICKS_FILE.with_name(f".keeper_kicks.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(_kicked))
        tmp.replace(KICKS_FILE)
    except OSError:
        pass


_kicked: dict[str, float] = _load_kicks()   # 池键 → 发开窗请求的时刻（还没核对）
KICK_TIMEOUT = 120


def _kick_price(model: str, base: str, table: dict) -> float | None:
    """开窗挑模型用：原价输入加输出（每百万 token）乘扣额度的权重，没单价是 None"""
    from core import rates
    try:
        r = rates.rate(table, rates.billing_model(model, base))
    except Exception:
        return None
    return (r["in"] + r["out"]) * quota_weight(model) if r else None


def _kick_model(aid: str, pool: str, base: str | None = None) -> str | None:
    """开窗用的模型：这个号实时能用的模型（ag.models_table，缓存不到 10 分钟用缓存，过期当场现取）里归这个池、最便宜的那个
    （原价输入加输出乘扣额度的权重；同价的按 KICK_MODELS 的先后、思考档位低的在前），Orchestrator 不用。
    都没单价（或没给号名）时照 KICK_MODELS 的先后，再退到池里第一个"""
    from convo import antigravity as ag
    from core import rates
    ids = [m for m, _ in ag.models_table(aid, wait=True)]
    cands = [m for m in ids if pool_of_model(m) == pool and "orchestrator" not in m]
    if not cands:
        return None
    table = rates.load() if base else {}
    pref = KICK_MODELS[pool]

    def rank(m):
        p = _kick_price(m, base, table) if base else None
        eff = next((i for i, s in enumerate(EFFORTS) if m.endswith(s)), len(EFFORTS))
        return (p is None, p or 0.0, pref.index(m) if m in pref else len(pref), eff, m)
    return min(cands, key=rank)


def kick(account: str) -> str:
    """替这个池发一句最小的请求开出窗口，再查一次额度存下（照常进额度历史）；出错返回原因。开窗花的那一点点不记在任何人账上。"""
    from convo import antigravity as ag
    base, pool = split(account)
    aid = aid_of(base)
    if not aid:
        return "找不到这个号的登记"
    model = _kick_model(aid, pool, base)
    if not model:
        return "这个号的模型表里没有这个池的模型"
    import subprocess
    env = ag.print_env(aid)
    work = ag.mkdir(ag.mkdir(ag.runtime_root()) / "quota-work")
    argv, cwd, env = ag.command([ag.CLI, "-p", KICK_PROMPT, "--model", model], work, env)
    try:
        p = subprocess.run(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=KICK_TIMEOUT)
    except subprocess.TimeoutExpired:
        return f"开窗请求 {KICK_TIMEOUT} 秒没有返回"
    if p.returncode:
        return f"开窗请求退出码 {p.returncode}：" + ((p.stderr or p.stdout).strip()[-300:] or "没有输出")
    try:
        ag.quota_save(aid, ag.quota_fetch(aid), "keeper")
    except Exception as e:
        return f"开窗后查询额度失败：{e}"
    return ""


def wanted(now: float) -> dict[str, tuple[bool, bool]]:
    """各池要不要开窗：(5 小时窗口要接上, 本周要开起来)。池上还有没过去的 5 小时预定就要一直接着开（链条不许断，见 reserve.py），
    有还没到期的周预定（本周或以后的周）就要让周开始计时。"""
    from ledger import reserve
    reserve.reload()
    out: dict[str, list[bool]] = {}
    with reserve._lock:
        for b in reserve.batches:
            if not is_pool(b["account"]):
                continue
            w = out.setdefault(b["account"], [False, False])
            w[0] |= any(s["pct"] > 0 and reserve.phase(s["start"], None, now) != "past" for s in b["five"])
            w[1] |= any(pct > 0 and until > now for _, _, until, pct in reserve.week_slots(b))
    return {k: (a, b) for k, (a, b) in out.items()}


def _running(w: dict | None, now: float) -> bool:
    return bool(w) and not w.get("pending") and bool(w.get("resets_at")) and w["resets_at"] > now


def plain_pools() -> list[str]:
    """没有预定也定时开窗的池（同普通 Claude 订阅号）：配了原生单价（NATIVE）、启用、授权了、
    没停查额度（antigravity.quota_rows，被封、停用的不在里面）的号的两个池"""
    from convo import antigravity as ag
    rows = ag.quota_rows()
    out = []
    for base in NATIVE:
        aid = aid_of(base)
        if aid and aid in rows:
            out += [key(base, p) for p in POOLS]
    return out


def _week_used_up(sn: dict, now: float) -> bool:
    w = sn.get("seven_day") or {}
    return (w.get("used_percentage") or 0) >= 100 and not w.get("pending") and (w.get("resets_at") or 0) > now


def _need(sn: dict, now: float, want: tuple[bool, bool] | None) -> bool:
    """这个池现在要不要开：有预定的（want 是 (5 小时要接上, 本周要开起来)）照预定要的那几栏；没预定的只开 5 小时窗口，
    本周额度用完的不开。读数里没有的栏（免费档的 Gemini 池只有本周栏这类）不当成要开"""
    five, week = sn.get("five_hour"), sn.get("seven_day")
    if want is not None:
        return (want[0] and five is not None and not _running(five, now)) or (want[1] and week is not None and not _running(week, now))
    return five is not None and not _running(five, now) and not _week_used_up(sn, now)


def _fresh_snap(k: str, after: float = 0.0) -> tuple[dict, str]:
    """开之前、核对时的读数：最后一次读数旧过 KICK_FRESH 秒、或早于 after，就先现查一次存下（照常进额度历史），免得窗口已经被人用开了还去开"""
    base, _ = split(k)
    rec = reading(base)
    ts = (rec or {}).get("ts") or 0
    if not rec or time.time() - ts > KICK_FRESH or ts < after:
        from convo import antigravity as ag
        aid = aid_of(base)
        try:
            ag.quota_save(aid, ag.quota_fetch(aid), "keeper")
        except Exception as e:
            return {}, f"开窗前查询额度失败：{e}"
    return snap(k, time.time()), ""


async def keep_windows(now: float, retry_at: dict, log) -> list[str]:
    """开窗服务每圈调一次：有预定的池，预定要的窗口没在走（还没开始计时、或已经过了重置时刻）就开，链条不许断；
    没预定的池（plain_pools）像普通 Claude 订阅号一样，5 小时窗口没在走就开，本周额度用完的跳过，一圈最多开一个、排在有预定的后面。
    开之前读数旧了先现查一次（_fresh_snap）；开完过 KICK_VERIFY 秒、拿那以后现查的读数核对窗口真开起来没有，核对之前不再开，没开起来算没开成。
    没开成的：有预定的隔 KICK_GAP 秒再开，没预定的从 KICK_GAP 起每次翻倍、到 KICK_PLAIN_MAX 为止。返回这一圈的错误（给面板看）。"""
    from convo import antigravity as ag
    errors = []
    want = wanted(now)
    todo = [(k, want[k]) for k in want] + [(k, None) for k in plain_pools() if k not in want]
    for k, w in todo:
        if retry_at.get(k, 0) > now:
            continue
        t_kick = _kicked.get(k)
        if t_kick and now - t_kick < KICK_VERIFY:
            continue   # 刚开过，读数还分不清开没开，等核对
        if not t_kick:
            sn = snap(k, now)
            if not sn or not _need(sn, now, w):
                continue
        sn, err = await asyncio.to_thread(_fresh_snap, k, t_kick + ag.ROLLING_SLACK + 10 if t_kick else 0.0)
        acted = False
        if not err:
            if not (sn and _need(sn, time.time(), w)):
                if t_kick:   # 核对过了：窗口在走
                    _kicked.pop(k, None)
                    _save_kicks()
                    _kick_fails.pop(k, None)
                    log(f"{title(k)} 核对过了，窗口在走")
                continue   # 窗口在走（或没读数）
            if t_kick:
                _kicked.pop(k, None)
                _save_kicks()
                err = f"{KICK_VERIFY // 60} 分钟前发过开窗请求，窗口仍没开始计时"
            else:
                acted = True
                err = await asyncio.to_thread(kick, k)
                if not err:
                    _kicked[k] = time.time()
                    _save_kicks()
                    retry_at.pop(k, None)
                    log(f"{title(k)} 发了开窗请求，{KICK_VERIFY // 60} 分钟后核对" + ("" if w is not None else "（没有预定，定时开窗）"))
        if err:
            n = _kick_fails[k] = _kick_fails.get(k, 0) + 1
            gap = KICK_GAP if w is not None else min(KICK_PLAIN_MAX, KICK_GAP * 2 ** (n - 1))
            retry_at[k] = time.time() + gap
            errors.append(f"{title(k)}：{err}")
            log(f"{title(k)} 开窗失败：{err}，{gap} 秒后再开")
        if w is None and acted:
            break   # 没预定的一圈只开一个，下一圈先看有预定的
    return errors
