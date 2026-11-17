"""账号页上的几张图（前端 js/stats.js）：余额最近一个月的曲线、号主看自己名下的号、用量统计页。

都是只读的：用统一汇总（agg.py）里每个会话拆好、按收钱单价算好的调用（全价、照常扣的钱），汇总不在时用账本已经拆好、缓存好的调用（users._split_rows、users._taken），不改账本。
余额曲线把账本里的每一笔按时刻排开累加，最后一点和账本的余额是同一个数（对不上就写日志）：
  + 收到的额度（grants.jsonl 一笔笔、额度计划到期的各期）
  − 名下会话每次调用照常扣的钱（进账本的减去预定付掉的，同 _ledger_now 的 spent）
  − 下预定付的钱（下单那一刻，撤销了的只算没退的）
  + 号主收入（他的号上每次调用照常扣的钱，同 users.earnings；别人在他号上下的预定，下单那一刻）
用量统计按「这段时间里发的每次调用」算，免费号也算（同 users.recent_by_owner），花费写两种：按单价的全价和实际扣的钱。
屏幕时间（每小时有几分钟在看查看器）：每个人从浏览器开始实测（screenclock.py）那一刻起用实测，以前从发话的时刻估（screentime.py），
曲线的口径和花费一样；有实测时另给一条按发话估的线对照。
点数只在这里和接口里出现，前端一律换成元或分。
"""
import bisect
import math
import statistics
import threading
import time
from collections import defaultdict

from fastapi import HTTPException

from ledger import agg
from core import api_calls
from ledger import api_usage
from core import calls
from core import instance
from core import rates
from ledger import reserve
from ledger import screenclock
from ledger import screentime
from ledger import users
from ledger import voice_usage
from core.instance import ADMINS, OWNERS

_lock = threading.Lock()
_cache: dict[tuple, tuple[float, dict]] = {}
_refreshing: set[tuple] = set()
TTL = 60          # 同一份结果一分钟内沿用：几张图一起打开、来回切范围时不重算
STALE_MAX = 600   # 过了一分钟、没过十分钟：先给旧的，后台重算；更旧的当场算，不让人看着很久以前的数


def _cached(key, fn):
    """现算一份要好几秒（远端费用一同步，账本那几层缓存就整份作废），
    几张统计图打开都慢，所以过期不久的先把旧结果给出去，同时在后台重算一份，下次打开就是新的。
    后台算失败只写日志，旧结果最多给到 STALE_MAX，再往后当场算，出错照常报给页面"""
    with _lock:
        hit = _cache.get(key)
        age = time.time() - hit[0] if hit else None
        if hit and age < TTL:
            return hit[1]
        if hit and age < STALE_MAX:
            if key not in _refreshing:
                _refreshing.add(key)
                threading.Thread(target=_refresh, args=(key, fn), name="stats-refresh", daemon=True).start()
            return hit[1]
    val = fn()
    with _lock:
        _cache[key] = (time.time(), val)
    return val


def _refresh(key, fn):
    try:
        val = fn()
        with _lock:
            _cache[key] = (time.time(), val)
    except Exception as e:   # 旧结果照旧给到 STALE_MAX，下次打开再试
        print(f"统计图后台重算出错（{key[0]}）：{e!r}", flush=True)
    finally:
        with _lock:
            _refreshing.discard(key)


def _charge(table, r) -> float:
    """一次调用照常扣了多少（点）：进账本的那份减去预定付掉的，同 users._taken"""
    return rates.cost(table, r[2]) - (rates.cost(table, r[3]) if r[3] else 0.0) if r[2] else 0.0


def _own_charges(name: str, snap, table, st) -> list[tuple]:
    """名下会话（连外部接口的会话）里进账本的每次调用的 (时刻, 照常扣的钱)，和 users._ledger_now 同一份会话名单、同一套拆法。
    统一汇总（st）里有的会话直接拿它按收钱单价算好的（agg.Rec.charge），查不了的照旧拆、照旧算"""
    with users._lock:
        sids = [sid for sid, rec in users.owners.items() if rec["owner"] == name] if users.PAID else []
    out = []
    for sid in sids:
        hit = agg.MISS
        try:
            if st is not None:
                hit = agg.lookup(st, sid, snap)
            path = calls.find_in(snap, sid) if hit is agg.MISS else hit
        except (OSError, ValueError) as e:
            print(f"余额曲线：{name} 的会话 {sid} 读不了：{e}", flush=True)
            path = None
        if not path:
            continue
        if hit is agg.MISS:
            out += [(r[0], _charge(table, r)) for r in users._split_rows(path, snap)[0] if r[2]]
        else:
            out += [(r[0], agg.pick(hit.charge, i)) for i, r in enumerate(hit.rows) if r[2]]
    for sid in api_usage.external_sessions(name):
        rec = agg.api_rec(st, sid) if st is not None else None
        if rec is None:
            out += [(r[0], _charge(table, r)) for r in users.api_rows(sid) if r[2]]
        else:
            out += [(r[0], agg.pick(rec.charge, i)) for i, r in enumerate(rec.rows) if r[2]]
    return out + voice_usage.charges(name)   # 语音识别（同 _ledger_now 里 source 为 voice 那条）


def _earning_events(name: str, snap, table, st=None) -> list[tuple[float, float]]:
    """号主收入一笔笔的时刻和点数，同 users.earnings（会话文件找不到的那几次它也不算，这里同样不算）。
    按会话分好的调用从 users._earn_rows 拿（只扫调用记录新增的行），每个会话照常扣的钱同 earnings（users.took_of）"""
    mine = {acc: since for acc, (user, since) in OWNERS.items() if user == name}
    if not mine:
        return []
    old = time.time() - users.SETTLE
    out = []
    for sid, mids, n, at, when in users._earn_rows(name, mine):
        took = users.took_of(sid, table, snap, at < old, st) if sid else None
        if took:
            out += [(when[i], took.get(mids[i], 0.0)) for i in range(n)]
    for acc, since in mine.items():
        out += [(b["ts"], reserve.charged(b) * rates.price_of(acc)) for b in reserve.sold(acc) if b["ts"] >= since]
    return out + voice_usage.earned(mine)


def balance_series(name: str, days: float = 30, step: float = 3600) -> dict:
    """余额最近 days 天的曲线：每 step 秒一个点，最后一点是此刻。points 是 [时刻, 余额（点）]"""
    def run():
        users.refresh_calls()
        st = agg.view()   # 统一汇总在就全从它拿，不另清点
        snap = st.snap if st is not None else users.all_sessions_snapshot()
        table = rates.load(price=True)
        if st is not None and not (st.table is table or st.table == table):
            st = None
        led = users.ledger(name, snap, st)   # 只算一本：开头收到的各笔和最后核对的余额是同一刻的（以前算了两遍）
        ev = [(g["ts"], g["amount"]) for g in led["grants"]]   # 直接发的连同额度计划到期的各期
        ev += [(t or 0.0, -ch) for t, ch in _own_charges(name, snap, table, st)]
        ev += [(b["ts"], -reserve.charged(b) * rates.price_of(b["account"])) for b in reserve.paid_batches(name)]
        ev += _earning_events(name, snap, table, st)
        ev.sort(key=lambda e: e[0])
        now = time.time()
        t0 = now - days * 86400
        n = int(days * 86400 // step)
        ts = [t0 + k * step for k in range(n)] + [now]
        out, acc, i = [], 0.0, 0
        for t in ts:
            while i < len(ev) and ev[i][0] <= t:
                acc += ev[i][1]
                i += 1
            out.append([round(t), round(acc, 4)])
        bal = led["balance"]
        if abs(bal - acc) > 0.01:
            print(f"余额曲线：{name} 累加到此刻是 {acc:.4f} 点，账本余额是 {bal:.4f} 点，对不上", flush=True)
        return {"points": out, "step": step, "balance": bal}
    return _cached(("balance", name, days, step), run)


def owned(name: str) -> list[dict]:
    """号主看自己名下的号：每个号从起算时刻以后，自己照常扣了多少、别人照常扣了多少（连同下预定付的），有几个别人用过，
    多少次调用找不到会话、没算进来（同 users.earnings 的 unearned）。都是点"""
    def run():
        users.refresh_calls()
        snap = users.all_sessions_snapshot()
        mine = {acc: since for acc, (user, since) in OWNERS.items() if user == name}
        table, old = rates.load(price=True), time.time() - users.SETTLE
        ext = api_usage.external_sessions()
        by, last, at = defaultdict(list), {}, {}
        for ts, mid, acc, sid in list(api_calls.INDEX.order):
            last[sid] = ts
            if acc in mine and ts >= mine[acc]:
                by[(acc, sid)].append(mid)
                at[acc] = ts   # 调用记录按时间排，最后记下的就是这个号最近一次调用
        out = {acc: {"account": acc, "since": since or None, "self": 0.0, "others": 0.0, "users": set(), "calls": 0,
                     "missing": 0, "last": at.get(acc)} for acc, since in mine.items()}
        for (acc, sid), mids in by.items():
            o = out[acc]
            o["calls"] += len(mids)
            took = users._taken(sid, table, snap, last[sid] < old) if sid else None
            if took is None:
                o["missing"] += len(mids)
                continue
            payer = ext.get(sid) if sid in ext else users.owner_of(sid)
            amt = sum(took.get(m, 0.0) for m in mids)
            if payer == name:
                o["self"] += amt
            else:
                o["others"] += amt
                if amt:
                    o["users"].add(payer)
        for acc, since in mine.items():
            for b in reserve.sold(acc):
                if b["ts"] >= since:
                    amt = reserve.charged(b) * rates.price_of(acc)
                    if b["user"] == name:
                        out[acc]["self"] += amt
                    else:
                        out[acc]["others"] += amt
                        out[acc]["users"].add(b["user"])
        # 同站第二把令牌（present_as 并号）的收入并到主号那张卡上一起看，不单列成两家
        for child, parent in list(instance.PRESENT_AS.items()):
            if child in out and parent in out:
                c, p = out[child], out[parent]
                p["self"], p["others"] = p["self"] + c["self"], p["others"] + c["others"]
                p["calls"], p["missing"] = p["calls"] + c["calls"], p["missing"] + c["missing"]
                p["users"] |= c["users"]
                p["last"] = max(p["last"] or 0, c["last"] or 0) or None
                del out[child]
        return [{**o, "users": len(o["users"]), "self": round(o["self"], 4), "others": round(o["others"], 4)}
                for o in out.values()]
    return _cached(("owned", name), run)


# ---------- 用量统计 ----------

def _window_calls(span: float) -> list[tuple]:
    """最近 span 秒里发的每次调用：(时刻, 会话归属的用户, 会话编号, 号, 模型, use, 全价点数, 实扣点数)。免费号也算。
    按窗口长短缓存（不按起点：起点每分钟都变，过期了先给旧的就用不上）；给出去的可能是早一会儿算的，起点比现在要的早，调用方自己按起点筛"""
    def run():
        since = time.time() - span
        users.refresh_calls()
        st = agg.view()   # 统一汇总在就从它拿每个会话按收钱单价算好的全价、照常扣的钱，不再每次逐条现算单价
        snap = st.snap if st is not None else users.all_sessions_snapshot()
        table = rates.load(price=True)
        if st is not None and not (st.table is table or st.table == table):
            st, snap = None, users.all_sessions_snapshot()
        from private import isolation
        acct = api_calls.INDEX.account
        out = []
        def add(owner, sid, rows):
            for r in rows:
                if r[0] is None or r[0] < since:
                    continue
                c = r[1]
                full = rates.cost(table, c)   # 没有单价的是 0，没单价但有平台实扣的按实扣
                out.append((r[0], owner, sid, acct(r[5]), c["model"], c["use"], full, _charge(table, r)))
        for root in isolation.roots(internal=True):
            recs = agg.main_recs(st, root) if st is not None else None
            if recs is None:
                for p in users._main_files(root, snap):
                    if users.touched_since(calls.Path(p), since, snap):
                        add(users.owner_of(p.stem), p.stem, users._split_rows(p, snap)[0])
                continue
            for sid, key, rec in recs:   # 先后同上面逐个会话的（清点的先后），排序以后一样多的也排得一样
                if rec is None:
                    p = agg.path_of(root, key)
                    if users.touched_since(p, since, snap):
                        add(users.owner_of(sid), sid, users._split_rows(p, snap)[0])
                    continue
                if rec.mtime < since:   # 同 touched_since
                    continue
                owner, full, charge = users.owner_of(sid), rec.full, rec.charge
                for i, r in enumerate(rec.rows):
                    if r[0] is None or r[0] < since:
                        continue
                    c = r[1]
                    out.append((r[0], owner, sid, acct(r[5]), c["model"], c["use"], agg.pick(full, i), agg.pick(charge, i)))
        for sid, owner in api_usage.external_sessions().items():
            rec = agg.api_rec(st, sid) if st is not None else None
            if rec is None:
                add(owner, sid, users.api_rows(sid, since))
                continue
            for i, r in enumerate(rec.rows):
                if r[0] is None or r[0] < since:
                    continue
                c = r[1]
                out.append((r[0], owner, sid, acct(r[5]), c["model"], c["use"], agg.pick(rec.full, i), agg.pick(rec.charge, i)))
        out.sort(key=lambda x: x[0])
        return out
    return _cached(("calls", span), run)


def _screen(span: float) -> dict:
    """最近 span 秒里每个人在看的时段（screentime.by_owner）。和调用一样按窗口长短缓存，给出去前由调用方按起点切"""
    return _cached(("screen", span), lambda: screentime.by_owner(time.time() - span))


def _measured(span: float) -> dict:
    """最近 span 秒里浏览器实测的屏幕时间（screenclock.window），同样按窗口长短缓存"""
    return _cached(("measured", span), lambda: screenclock.window(time.time() - span, time.time()))


def _blend(sc: dict, meas: dict, u: str) -> list:
    """某人在看的时段：第一次实测报上来以前按发话估（sc，screentime），以后用实测（meas，screenclock）。
    用量统计页的曲线和余额看板的屏幕时间排行都用这一套，口径才对得上"""
    est, cut = sc["segs"].get(u, []), meas["since"].get(u)
    if cut is None:
        return est
    return screenclock.clip(est, -math.inf, cut) + screenclock.clip(meas["segs"].get(u, []), cut, math.inf)


def screen_minutes(mins: float) -> dict:
    """余额看板的屏幕时间排行：最近 mins 分钟里每个人看了几分钟，{"min": {人: 分钟}, "unread": 没读完的会话数}，
    实测坏了另带 measErr（照旧给按发话估的，同用量统计页）。缓存和用量统计页一样按窗口长短，
    所以先取整到分钟：不取整的话每次请求都是一个新键，缓存越攒越多、也从来命中不了"""
    span = max(1, round(mins)) * 60
    sc = _screen(span)
    try:
        meas = _measured(span)
    except Exception as e:
        print(f"屏幕时间实测没算出来：{e!r}", flush=True)
        meas, merr = {"segs": {}, "sess": {}, "since": {}}, f"浏览器实测没算出来（{e}），屏幕时间全是按发话估的"
    else:
        merr = ""
    now = time.time()
    t0 = now - span
    out = {u: round(sum(max(0.0, min(b, now) - max(a, t0)) for a, b in _blend(sc, meas, u)) / 60, 1)
           for u in set(sc["segs"]) | set(meas["segs"])}
    return {"min": out, "unread": sc["unread"], **({"measErr": merr} if merr else {})}


TOK = ("in", "cw", "cr", "out")
BINS = [0] + [round(10 ** (k / 4)) for k in range(4, 29)]   # 一次调用的 token 数分箱：0，10 起每档 ×1.78，到一千万


def _hist(vals: list[float]) -> list[int]:
    """落在哪一档：最后一个不大于它的档（BINS 严格递增，二分和以前一档档往上数是同一个结果，十万次调用从一秒多降到几十毫秒）"""
    h = [0] * len(BINS)
    for v in vals:
        h[max(0, bisect.bisect_right(BINS, v) - 1)] += 1
    return h


def _quart(vals: list[float]) -> list[float] | None:
    if not vals:
        return None
    if len(vals) == 1:
        return [vals[0]] * 3
    # 先排好再交给 quantiles、median：它们里面各自还要排一遍，排好的（稳定排序，先后不变）再排只是扫一遍，几十万个数省掉两次整排
    vals = sorted(vals)
    q = statistics.quantiles(vals, n=4)
    return [round(q[0], 1), round(statistics.median(vals), 1), round(q[2], 1)]


def _profile(rows: list[tuple]) -> dict:
    """一群调用的画像：典型的一次请求（四种 token 和花费的四分位）、三种 token 的分布、按模型分、缓存命中占比"""
    if not rows:
        return {"n": 0}
    model = defaultdict(lambda: {"n": 0, "full": 0.0, "paid": 0.0, **dict.fromkeys(TOK, 0)})
    for r in rows:
        m = model[(r[4] or "?").split("@")[0]]   # 计费用的后缀（@account=某号、@offpeak）并回同一个模型
        m["n"] += 1
        m["full"] += r[6]
        m["paid"] += r[7]
        for k in TOK:
            m[k] += r[5].get(k, 0)
    # 每种 token 逐次的数只取一遍，合计、四分位、分布都用这一份（以前各取一遍，所有人 30 天几十万次调用要多走好几趟）。
    # 合计照旧是 sum 同样先后的同一串数（3.12 起浮点的 sum 带补偿，不能换成逐个 +=）
    vals = {k: [r[5].get(k, 0) for r in rows] for k in TOK}
    tot = {k: sum(vals[k]) for k in TOK}
    inp = tot["in"] + tot["cw"] + tot["cr"]
    return {"n": len(rows), "full": round(sum(r[6] for r in rows), 4), "paid": round(sum(r[7] for r in rows), 4),
            "tokens": tot, "hit": round(tot["cr"] / inp, 4) if inp else None,
            "typical": {k: _quart(vals[k]) for k in TOK} | {"cost": _quart([r[6] for r in rows])},
            "hist": {k: _hist(vals[k]) for k in ("cw", "cr", "out")},
            "models": sorted(({"model": k, **{kk: (round(v, 4) if isinstance(v, float) else v) for kk, v in m.items()}}
                              for k, m in model.items()), key=lambda m: -m["full"])}


def _series(rows: list[tuple], t0: float, n: int, step: float) -> dict:
    """按 step 分桶的时间序列：每桶全价、实扣、调用次数、四种 token"""
    s = {k: [0.0] * n for k in ("full", "paid", "n", *TOK)}
    for r in rows:
        k = int((r[0] - t0) // step)
        if 0 <= k < n:
            s["full"][k] += r[6]
            s["paid"][k] += r[7]
            s["n"][k] += 1
            for kk in TOK:
                s[kk][k] += r[5].get(kk, 0)
    return {k: [round(v, 4) for v in vs] for k, vs in s.items()}


def _sessions(rows: list[tuple], titled: bool) -> dict:
    """按会话汇总：会话数、每个会话调用次数和花费的四分位、每个会话的全价花费（从小到大，前端画分布）；
    titled 时给花得最多的十个会话的编号（前端自己找名字）"""
    by = defaultdict(lambda: [0, 0.0, 0.0, 0, 0])   # 次数、全价、实扣、最早、最晚
    for r in rows:
        b = by[r[2]]
        b[0] += 1
        b[1] += r[6]
        b[2] += r[7]
        b[3] = b[3] or r[0]
        b[4] = r[0]
    costs = sorted(b[1] for b in by.values())
    out = {"count": len(by), "callsPer": _quart([b[0] for b in by.values()]), "costPer": _quart(costs),
           "costs": [round(c, 4) for c in costs]}
    if titled:
        out["top"] = [{"sid": sid, "n": b[0], "full": round(b[1], 4), "paid": round(b[2], 4), "first": b[3], "last": b[4]}
                      for sid, b in sorted(by.items(), key=lambda x: -x[1][1])[:10]]
    return out


def usage(me, days: float = 3, who: str | None = None) -> dict:
    """用量统计页：days 天里，「看的人」（who：自己、all 全部人、或者查看器账号指定的某个人）和其余所有人的对照。
    时间序列按小时一桶（30 天也是一小时，720 个点），按一天里的钟点叠起来的作息另给一份；
    查看器账号多一份每人的合计。点数都是点，前端换成元"""
    if not me.name:
        raise HTTPException(401, "请登录后查看用量统计")
    who = who or me.name
    if who not in ("all", me.name) and not me.admin:
        raise HTTPException(403, "只有查看器账号可以查看其他用户的用量")
    days = max(1 / 24, min(float(days), 31))
    now = time.time()
    step = 3600
    n = math.ceil(days * 86400 / step)
    t0 = now - n * step
    rows = [r for r in _window_calls(n * step) if r[0] >= t0]
    mine = rows if who == "all" else [r for r in rows if r[1] == who]
    others = [] if who == "all" else [r for r in rows if r[1] != who]
    # 一天里各钟点的占比：每次调用只换算一次钟点（以前每个钟点各对每次调用调一次 localtime，十万次调用是两百四十万次），同一钟点里照旧按调用的先后加
    hours = [time.localtime(r[0]).tm_hour for r in rows]
    mine_i = range(len(rows)) if who == "all" else [i for i, r in enumerate(rows) if r[1] == who]

    def clock(sel):
        s = [0] * 24
        for i in sel:
            s[hours[i]] += rows[i][6]
        return s
    accts = defaultdict(lambda: [0, 0.0])
    for r in mine:
        a = accts[r[3] or "?"]
        a[0] += 1
        a[1] += r[6]
    out = {"who": who, "days": days, "t0": t0, "step": step, "now": now, "bins": BINS,
           "series": _series(mine, t0, n, step), "pool": _series(rows, t0, n, step),
           "profile": _profile(mine), "others": _profile(others), "all": _profile(rows),
           "clock": [round(v, 4) for v in clock(mine_i)], "clockAll": [round(v, 4) for v in clock(range(len(rows)))],
           "sessions": _sessions(mine, titled=who == me.name or me.admin),
           "othersSessions": _sessions(others, titled=False),
           "accounts": sorted(({"account": a, "n": v[0], "full": round(v[1], 4)} for a, v in accts.items()), key=lambda x: -x["full"]),
           "people": len({r[1] for r in rows})}
    # 屏幕时间：看的人一条、所有人一条（每个人各自的分钟数加起来，两个人同时在看算两份），和花费的两条线一一对应。
    # 每个人从第一次实测报上来那一刻起用实测（screenclock），以前按发话估（screentime）；看的人有实测时另给一条按发话估的（screenEst）对照。
    # 算不出来不能让整页打不开，也不能当成 0：把原因交给页面，曲线那里照实写
    try:
        sc = _screen(n * step)
        try:
            meas = _measured(n * step)
        except Exception as e:   # 实测坏了照旧给估的那条，原因写在曲线上方
            print(f"屏幕时间实测没算出来：{e!r}", flush=True)
            meas, merr = {"segs": {}, "sess": {}, "since": {}}, f"浏览器实测没算出来（{e}），这里全是按发话估的"
        else:
            merr = ""
        since = meas["since"]

        blend = lambda u: _blend(sc, meas, u)   # 余额看板的屏幕时间排行也用它（screen_minutes）
        ppl = set(sc["segs"]) | set(meas["segs"])
        everyone = [g for u in ppl for g in blend(u)]
        ser = lambda segs: [round(v, 2) for v in screentime.series(segs, t0, n, step)]
        out["series"]["screen"] = ser(everyone if who == "all" else blend(who))
        out["pool"]["screen"] = ser(everyone)
        out["screen"] = {"total": round(sum(out["series"]["screen"]), 1), "unread": sc["unread"], **({"measErr": merr} if merr else {})}
        cut = (min(since.values()) if since else None) if who == "all" else since.get(who)
        if cut is not None and cut < now:
            est = [g for v in sc["segs"].values() for g in v] if who == "all" else sc["segs"].get(who, [])
            out["series"]["screenEst"] = ser(est)
            out["screen"] |= {"measuredFrom": cut, "estTotal": round(sum(out["series"]["screenEst"]), 1)}
        if who == me.name or me.admin:
            pieces = [p for u, ps in meas["sess"].items() if who == "all" or u == who for p in ps]
            pieces = [[max(p[0], t0), *p[1:]] for p in pieces if p[1] > t0]
            out["screen"]["sessions"] = screenclock.by_session(pieces)[:10]
    except Exception as e:
        print(f"屏幕时间没算出来：{e!r}", flush=True)
        out["screen"] = {"error": f"屏幕时间没算出来：{e}"}
    if me.admin:
        per = defaultdict(lambda: [0, 0.0, 0.0])
        for r in rows:
            p = per[r[1] or ""]
            p[0] += 1
            p[1] += r[6]
            p[2] += r[7]
        out["users"] = sorted(({"name": k or None, "n": v[0], "full": round(v[1], 4), "paid": round(v[2], 4)}
                               for k, v in per.items()), key=lambda x: -x["full"])
        out["names"] = [n for n in users.names() if n not in ADMINS or n == me.name]
    return out
