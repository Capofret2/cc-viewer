"""额度读数：各号的额度记录和历史、分道、限额和冷却、余量估计（2026-11 从 server.py 拆出）。查额度、挑号、换号这些动作在 accounts"""
import os
import json
import math
import re
import threading
import time
import contextlib
from collections import defaultdict
from pathlib import Path
from core import runtime, peak
from ledger import users, reserve
from accounts import agy_pool   # 反重力号的额度池（池键）
from extapi import api_gateway
from core.instance import REMOTE, base_account, DATA, FIVE_IN_WEEK, PAID, QUOTA_OF, plan_scale, week_scale, GPT, WEEK_ONLY, five_in_week, API, api_models, EXPIRES, owns
from core.tabs import quota_log


# 状态栏脚本（quota_statusline.py）按号存下的最新额度：quota/<号>.json
QUOTA_DIR = DATA / "quota"
LIMIT_KEYS = {"five_hour": "five_hour", "seven_day": "seven_day"}   # 限额事件的种类 → 快照里的键

# 账号血条上红的那段：最近 RECENT_SECS 秒用掉的 5 小时额度，拿额度历史里的读数前后相减。
# 历史文件只会追加，所以记着读到哪儿、每次只读新写的行，内存里只留最近 6 小时的 5 小时窗口读数
RECENT_SECS = 1800
FIVE_SECS = 5 * 3600
history_five: list[tuple[float, str, float, float]] = []   # (ts, 号, 用量百分比, 重置时刻)，按文件里的先后
history_pos = 0
history_lock = threading.Lock()   # quota() 在线程池里跑，几个请求可能同时来读


def read_history(now: float):
    global history_pos
    path = DATA / "quota_history.jsonl"
    try:
        with path.open("rb") as f:
            if path.stat().st_size < history_pos:   # 文件被换过，从头读
                history_pos = 0
                history_five.clear()
            f.seek(history_pos)
            chunk = f.read()
    except OSError:
        return
    end = chunk.rfind(b"\n") + 1   # 最后一行可能还没写完，留到下次
    history_pos += end
    for line in chunk[:end].splitlines():
        with contextlib.suppress(ValueError, KeyError, TypeError):
            r = json.loads(line)
            w = r.get("five_hour") or {}
            if w.get("used_percentage") is not None and w.get("resets_at"):
                history_five.append((float(r["ts"]), r["account"], float(w["used_percentage"]), float(w["resets_at"])))
            wk = r.get("seven_day") or {}
            if wk.get("used_percentage") is not None:
                for k, v in r.items():
                    if k.startswith(LANE_PREFIX) and isinstance(v, dict) and v.get("used_percentage") is not None:
                        lane_note((r["account"], k[len(LANE_PREFIX):]), float(wk.get("resets_at") or 0),
                                  float(wk["used_percentage"]), float(v["used_percentage"]))
    keep = now - FIVE_SECS - 3600
    while history_five and history_five[0][0] < keep:
        history_five.pop(0)


# 单独限额那一栏（lanes.fable）占本周额度的几成（share）：血条上紫段多长、预测拦截那一栏还剩多少都要它，按额度历史估，不写死。
# 同一个号、同一个本周窗口里前后两次读数，那一栏涨了 ΔL（不少于 LANE_STEP 个百分点）、本周涨了 ΔW：那一栏的用量全都算进本周，
# 所以 ΔW/ΔL 是几成的上界，那段时间只用这个模型时正好等于它。每个号取最小的比值，再取各号的中位数（单个号的最小值会被取整误差拉低）。
# 历史里一个比值都还没有时才按 LANE_SHARE_GUESS（Fable 大约占周额度一半）。读数是官方原样（不乘套餐倍数），比值是占这个号自己周额度的几成
LANE_STEP = 10
LANE_SHARE_GUESS = 0.5
lane_rows: dict[tuple[str, str], list] = {}    # (号, 那一栏) → 当前本周窗口里的 [(本周重置时刻, 本周用量, 那一栏用量)]
lane_min: dict[tuple[str, str], float] = {}    # (号, 那一栏) → 见过的最小比值


def lane_note(key: tuple[str, str], reset: float, W: float, L: float):
    """额度历史里一行带着某一栏的读数（read_history 调，拿着 history_lock）。重置时刻差一小时以内算同一个窗口（官方写到分钟，前后读数会差一点）"""
    rows = lane_rows.setdefault(key, [])
    if rows and abs(rows[-1][0] - reset) > 3600:
        rows.clear()
    for r in reversed(rows):   # 往回找离得最近、那一栏涨够 LANE_STEP 的那次
        if L - r[2] >= LANE_STEP:
            ratio = (W - r[1]) / (L - r[2])
            if 0 < ratio <= 1:   # 窗口里升过套餐、读数往回掉的不算
                lane_min[key] = min(ratio, lane_min.get(key, ratio))
            break
    rows.append((reset, W, L))
    if len(rows) > 2000:
        del rows[:1000]


def lane_shares() -> dict[str, float]:
    """各栏占本周额度的几成（各号最小比值的中位数），拿着 history_lock 调"""
    by: defaultdict[str, list] = defaultdict(list)
    for (_, lane), v in lane_min.items():
        by[lane].append(v)
    out = {}
    for lane, vs in by.items():
        vs.sort()
        n = len(vs)
        out[lane] = vs[n // 2] if n % 2 else (vs[n // 2 - 1] + vs[n // 2]) / 2
    return out


def five_recent(account: str, cur: dict, now: float, rows=None) -> float | None:
    """这个号最近 RECENT_SECS 秒用掉的 5 小时额度（百分点）= 现在的读数 − 这段开始那一刻的用量。
    血条上红的那段就是它，任何时候都要给出这个数，不能因为手上的读数不凑巧就不画。
    开始那一刻的用量按那一刻前后最近的两个读数（同一个窗口里的）连线估出来；开窗那一刻用量是 0，
    所以前面总有一个点（这段之前没有读数就用开窗那一刻），后面至少有现在这次读数。
    窗口是这段时间里才开的，整窗用量都算。只有现在这次读数本身缺东西时才给 None。
    rows：额度历史里这个号的那些行（quota 一次分好，先后不变），不给就过整份 history_five。"""
    if cur.get("used_percentage") is None or not cur.get("resets_at"):
        return None
    used, reset, cutoff = float(cur["used_percentage"]), float(cur["resets_at"]), now - RECENT_SECS
    if (cur.get("ts") or 0) <= cutoff:   # 这段时间里一次读数都没有，就是没用过
        return 0.0
    start = reset - FIVE_SECS
    if start >= cutoff:
        return used
    (t0, u0), (t1, u1) = (start, 0.0), (float(cur["ts"]), used)
    # 状态栏和 /usage 报的重置时刻会差一分钟左右，差 10 分钟以内都算同一个窗口
    for ts, a, u, r in history_five if rows is None else rows:
        if a != account or abs(r - reset) > 600:
            continue
        if t0 <= ts <= cutoff:
            t0, u0 = ts, u
        elif cutoff < ts < t1:
            t1, u1 = ts, u
    at_cutoff = u0 + (u1 - u0) * (cutoff - t0) / (t1 - t0) if t1 > t0 else u0
    return min(max(used - at_cutoff, 0.0), used)


# quota() 一次请求要调好几遍（额度接口、挑号、预测拦截、本轮额度），采样里它占了全局锁不少时间，
# 大头是逐个打开各号的额度文件（近一半）、逐条过整份限额事件记录（约四分之一）、每个号都把整份额度历史过一遍。
# 额度文件按 (inode, 修改时间, 大小) 缓存解析出的内容，没变的不再打开：写这些文件的（状态栏脚本、inbox、/usage 探测、keeper）
# 都是先写临时文件再整个换上，内容一变 inode 和修改时间就跟着变。读不了、不是 JSON 的照旧跳过，也不缓存，下次再读
_quota_files: dict[str, tuple[tuple, dict]] = {}   # 文件名 → ((inode, 修改时间 ns, 大小), 解析出的内容)
_balance_files: dict[str, tuple[tuple, dict]] = {}   # API 号 → ((路径, inode, 修改时间 ns, 大小), 解析出的余额)
_quota_log_win: list = [None, 0, {}]   # [挑的时候 quota_log 的最后一条（对象本身，认 is）, 条数, (号, 窗口) → 胜出的那条]
_quota_cache_lock = threading.Lock()


def _read_balances() -> dict[str, dict]:
    """API 号的平台余额（usage_probe.save_balance 先写临时文件再换上）：同 _quota_reads 按 stat 缓存，挑号和查额度不再每次打开文件。"""
    from accounts.usage_probe import BALANCE_DIR
    out, keep = {}, {}
    for a in API:
        p = BALANCE_DIR / f"{a}.json"
        try:
            st = p.stat()
            key = (str(p), st.st_ino, st.st_mtime_ns, st.st_size)
            hit = _balance_files.get(a)
            bal = hit[1] if hit and hit[0] == key else json.loads(p.read_text())
        except (OSError, ValueError):
            continue
        if isinstance(bal, dict):
            keep[a] = (key, bal)
            out[a] = dict(bal)
        else:
            out[a] = bal
    with _quota_cache_lock:
        _balance_files.clear()
        _balance_files.update(keep)
    return out


def _quota_reads() -> list[tuple[str, dict]]:
    """QUOTA_DIR 里各号的读数 [(文件名去掉 .json, 内容)]，按文件名排，和以前 sorted(glob) 的先后一样（同一个号后面的盖前面的）"""
    try:
        ents = sorted((e for e in os.scandir(QUOTA_DIR) if e.name.endswith(".json")), key=lambda e: e.name)
    except OSError:   # 目录还没有（还没有号报过额度）
        return []
    out, keep = [], {}
    for e in ents:
        try:
            st = e.stat()
            key = (st.st_ino, st.st_mtime_ns, st.st_size)
            hit = _quota_files.get(e.name)
            snap = hit[1] if hit and hit[0] == key else json.loads(Path(e.path).read_text())
        except (OSError, ValueError):
            continue
        keep[e.name] = (key, snap)
        out.append((Path(e.name).stem, snap))
    with _quota_cache_lock:
        _quota_files.clear()
        _quota_files.update(keep)
    return out


def _quota_log_winners() -> dict:
    """限额事件记录里每个（号、窗口）最后胜出的那条：按时间先后逐条盖、时刻更晚才盖（和 quota 里以前逐条盖的规矩一样），
    键按第一次出现的先后。quota_log 只在尾上追加、从头删（note_limit），最后一条（对象本身）和条数都没变就是没变，不用重挑"""
    log = quota_log
    last, n = (log[-1] if log else None), len(log)
    with _quota_cache_lock:
        if _quota_log_win[0] is last and _quota_log_win[1] == n:
            return _quota_log_win[2]
    win: dict[tuple[str, str], dict] = {}
    for e in log:
        key = LIMIT_KEYS.get(e.get("type") or "")
        if not key or e.get("utilization") is None:
            continue
        w = win.get((e["account"], key))
        if w is None or (w["ts"] or 0) < e["ts"]:
            win[(e["account"], key)] = e
    with _quota_cache_lock:
        _quota_log_win[:] = [last, n, win]
    return win


def account_quota(account: str, now: float | None = None) -> dict:
    """发话只要一个号的额度，不顺带生成全站血条、API余额和高峰价。
    读数仍走原目录缓存，保留文件内账号重定向、覆盖顺序和限额事件的原规则。"""
    now = time.time() if now is None else now
    if agy_pool.is_pool(account):   # 反重力号的额度池：读数在 antigravity/quota 里，换成同样的样子
        return agy_pool.snap(account, now)
    out = {}
    for stem, snap in _quota_reads():
        if (snap.get("account") or stem) != account:
            continue
        out = {k: {**snap[k], "ts": snap.get("ts")}
               for k in LIMIT_KEYS.values() if isinstance(snap.get(k), dict)}
        lanes = {k[len(LANE_PREFIX):]: {**v, "ts": snap.get("ts")}
                 for k, v in snap.items() if k.startswith(LANE_PREFIX)
                 and isinstance(v, dict) and v.get("used_percentage") is not None}
        if lanes:
            out["lanes"] = lanes
        if isinstance(snap.get("lanes_gone"), list) and snap["lanes_gone"]:
            out["lanesGone"] = list(snap["lanes_gone"])
    for (acc, key), event in _quota_log_winners().items():
        if acc != account:
            continue
        cur = out.get(key)
        if not cur or (cur.get("ts") or 0) < event["ts"]:
            out[key] = {"used_percentage": event["utilization"] * 100,
                        "resets_at": event.get("resetsAt"), "ts": event["ts"]}
    with history_lock:
        read_history(now)
        if out.get("five_hour"):
            out["five_hour"] = {**out["five_hour"],
                                "recent": five_recent(account, out["five_hour"], now)}
        shares = lane_shares() if out.get("lanes") else {}
    for lane, window in (out.get("lanes") or {}).items():
        window["share"] = round(shares.get(lane, LANE_SHARE_GUESS), 4)
    if account in WEEK_ONLY:
        out.pop("five_hour", None)
    for key in LIMIT_KEYS.values():
        scale = plan_scale(account) if key == "five_hour" else week_scale(account)
        if scale != 1 and (window := out.get(key)):
            out[key] = {**window, "cap": 100 * scale,
                        **{f: window[f] * scale for f in ("used_percentage", "recent")
                           if window.get(f) is not None}}
    return out


def quota(limit: int = 50):
    """各号最新的 5 小时和本周额度，外加最近的限额事件记录（最新的在前）。

    accounts[号] = {five_hour: {used_percentage, resets_at, ts, recent}, seven_day: {...}}，ts 是这一项记下的时间，
    fiveInWeek 是 5 小时窗口用满约合本周的多少（FIVE_IN_WEEK），
    recent 是最近 30 分钟用掉的 5 小时额度（百分点，不知道是 null，见 five_recent）。
    主要来自状态栏脚本（终端里每次收到回复都会更新）；网页对话收到的限额事件要是更新，就用它盖上去。"""
    accounts: dict[str, dict] = {}
    for stem, snap in _quota_reads():
        acc = accounts[snap.get("account") or stem] = {
            k: {**snap[k], "ts": snap.get("ts")} for k in LIMIT_KEYS.values() if isinstance(snap.get(k), dict)}
        # 单独限额的那几栏（seven_day_fable → lanes.fable，见 lane_out）：只有 /usage 的读数有，限额事件和状态栏脚本没有。
        # 照官方原样（那一栏自己的百分比，不乘套餐倍数），share 是它占本周额度的几成（lane_shares）
        if lanes := {k[len(LANE_PREFIX):]: {**v, "ts": snap.get("ts")} for k, v in snap.items()
                     if k.startswith(LANE_PREFIX) and isinstance(v, dict) and v.get("used_percentage") is not None}:
            acc["lanes"] = lanes
        # 这个号的 /usage 上根本没有的那几栏（usage_probe.lane_presence，比如 Pro 号的 Fable）：不给那个模型额度，lane_out 当成用完
        if isinstance(snap.get("lanes_gone"), list) and snap["lanes_gone"]:
            acc["lanesGone"] = list(snap["lanes_gone"])
    # 限额事件按时间先后，后来的盖掉先来的：每个（号、窗口）最后胜出的那条事先挑好（_quota_log_winners），按它们第一次出现的先后盖上去，
    # 和逐条盖的结果一模一样，连号、窗口在表里的先后都一样
    for (acc, key), e in _quota_log_winners().items():
        cur = accounts.setdefault(acc, {}).get(key)
        if not cur or (cur.get("ts") or 0) < e["ts"]:
            accounts[acc][key] = {"used_percentage": e["utilization"] * 100,
                                  "resets_at": e.get("resetsAt"), "ts": e["ts"]}
    now = time.time()
    with history_lock:
        read_history(now)
        rows: defaultdict[str, list] = defaultdict(list)   # 额度历史按号分好，各号只过自己的（以前每个号都把整份历史过一遍）
        for h in history_five:
            rows[h[1]].append(h)
        for name, snap in accounts.items():
            if snap.get("five_hour"):
                snap["five_hour"] = {**snap["five_hour"], "recent": five_recent(name, snap["five_hour"], now, rows.get(name, ()))}
        shares = lane_shares()
    for snap in accounts.values():
        for lane, w in (snap.get("lanes") or {}).items():
            w["share"] = round(shares.get(lane, LANE_SHARE_GUESS), 4)
    # 所有号的 1% 都是一个 Pro 号的 1%：套餐更大的号（quota_of 的 scale）官方读数是它自己满额的百分比，在这里乘上倍数，
    # 满额写进 cap（Max 5x 是 500）；用到读数的地方（reserve.rest、前端 quota.js、本轮额度、拦截）一律拿 cap 当满额，不再另乘倍数
    # 只有周限额的 Claude 号（quota_of 的 week_only，比如现在的 Max 20x）：官方接口照样报 5 小时读数，但这个套餐没有 5 小时限额，
    # 那份读数不算数，在这里去掉，挑号、拦截、估算、限额提示就和 GPT 的周限额号一样只看本周（GPT 号本来就没有这一项）
    for name in [n for n in accounts if n in WEEK_ONLY]:
        accounts[name].pop("five_hour", None)
    # 5 小时乘 scale、本周乘 week_scale（Max 20x 是 20 和 10，没写 week_scale 两个一样）
    for name, snap in accounts.items():
        for key in LIMIT_KEYS.values():
            m = plan_scale(name) if key == "five_hour" else week_scale(name)
            if m != 1 and (w := snap.get(key)):
                snap[key] = {**w, "cap": 100 * m, **{f: w[f] * m for f in ("used_percentage", "recent") if w.get(f) is not None}}
    # fiveInWeek：前端按它把本周快用完的号的 5 小时血条砍短；GPT 号和套餐更大的 Claude 号（quota_of）各有各的，写在 fiveInWeekOf 里。
    # weekOnly：没有 5 小时限额的号，血条画本周额度。
    # displayScaleOf：号 → 只管展示的倍数（GPT 号配置的 display_scale），前端选号卡片照它放大百分比；计费、预定、拦截都不用它，
    # 没写的号不在表里，前端照原公式（旧后端不给这一项，前端也照原公式）
    # expires：号 → 到期时刻（unix 秒）。号在本周重置之前就到期时，前端的「in 2d5h」改按到期时刻倒数，
    # 不然用户看到的是一整周，实际到期以后就用不了了
    # API 号（DeepSeek）没有额度窗口：balances 是最近一次查到的平台余额（usage_probe.save_balance，号 → {total 元, available, ts…}），
    # peak 是此刻这个号上的调用按高峰还是空闲价算、到几点换（peak.py），账号面板上挂「高峰」「空闲半价」
    balances = _read_balances()
    return {"accounts": accounts, "log": quota_log[::-1][:limit], "fiveInWeek": FIVE_IN_WEEK,
            "fiveInWeekOf": {a: five_in_week(a) for a in (*GPT, *QUOTA_OF)}, "weekOnly": sorted(WEEK_ONLY), "expires": EXPIRES,
            "displayScaleOf": {a: float(g["display_scale"]) for a, g in GPT.items() if g.get("display_scale") is not None},
            "balances": balances, "peak": {a: {"peak": peak.is_peak(now, m), "until": peak.next_switch(now, m)}
                                           for a in API for m in [api_models(a)[0]] if peak.priced(m)}}


limit_until: dict[str, float] = {}   # 号 → 上游报了限额以后停到什么时候（accounts.routes.cool 记）
limit_hits: dict[str, float] = {}    # 号 → 上游上次报限额的时刻（同上），cooling_until 拿它判被拒以后窗口重置过没有
WINDOW_SECS = {"five_hour": FIVE_SECS, "seven_day": 7 * 86400}   # 读数里两个窗口各多长：重置时刻往前推这么久就是窗口开始的时刻


def refilled(snap: dict, hit: float, now: float) -> bool:
    """上游在 hit 那一刻拒了这个号以后，它的限额窗口重置过、此刻读数也没有哪一栏用满：算回满了。snap 是 quota() 里这个号的那一份。
    重置过认两种：读数里的重置时刻落在被拒之后、已经过了（重置以后还没有新读数）；读数的窗口是被拒之后才开始的（重置以后的新读数）。
    读数只说还有一点余量不算：号被拒前后 /usage 仍可能显示 99%，光凭它放开会导致两个都被拒的号互相当成切号目标"""
    reset = full = False
    for key, span in WINDOW_SECS.items():
        w = snap.get(key) or {}
        at = w.get("resets_at")
        if not at:
            continue
        if hit < at <= now or at - span > hit:
            reset = True
        if at > now and w.get("used_percentage") is not None and w["used_percentage"] >= (w.get("cap") or 100):
            full = True
    return reset and not full


def cooling_until(account: str, now: float | None = None) -> float:
    """这个号停到什么时候（上游报了限额，accounts.routes.cool），没停是 0；过了这个时刻就是不停了。
    停着的时候号回满了（refilled）就当场放开、返回 0：上游没说停多久时一停就是半小时（LIMIT_AVOID），号在这半小时里重置了还当成用完，
    停在它上面的会话会被误判为冷、自动切号也会跳过刚重置恢复的账号"""
    account = base_account(account)
    until = limit_until.get(account, 0.0)
    now = time.time() if now is None else now
    if until <= now or account not in limit_hits:
        return until
    snap = quota(limit=0)["accounts"].get(account) or {}
    return 0.0 if refilled(snap, limit_hits[account], now) else until


# 号用不了：额度看着充足的号遇到故障回不了话——封号、登录到期（「this login reached its time limit」）、没登录、欠费、代理断掉。
# CLI 把这类回复标成 authentication_failed、billing_error，连不上的标成 server_error；读数还停在上一次查成功时的满额，挑号、预测拦截都看不出来，
# 会话就一直留在它上面。和上游报限额（limit_until）分开记：限额等窗口重置就好，号坏了不会跟着窗口好起来，refilled 那套放开规则不适用。
# accounts.routes.mark_broken 记，limit_block 拦（这个号上的请求不发、自动切号不挑它），route_rows 把它排到最后
broken_marks: dict[str, tuple[float, float, str, str]] = {}   # 号 → (记下的时刻, 停到什么时候, 种类 auth/billing/network, 上游原文)
probe_fails: dict[str, tuple[float, str]] = {}   # 号 → (最近一次查额度失败的时刻, 原因)：查成功就清掉；挂着时挑号把它排到最后（读数是旧的，不可信）


def broken(account: str, now: float | None = None) -> str:
    """这个号此刻是不是记成用不了：是就返回上游的原文（拦下说明里用），不是空串。过了时刻的当场清掉"""
    account = base_account(account)
    got = broken_marks.get(account)
    if not got:
        return ""
    if got[1] <= (time.time() if now is None else now):
        broken_marks.pop(account, None)
        return ""
    return got[3] or "上游拒绝了这次请求"


# 单独限额的那几栏：/usage 里除了全模型的本周额度，还有只算某个模型的本周额度（「Current week (Fable)」，
# 读数里存成 seven_day_fable，quota() 放进 lanes.fable）。那一栏用满了，上游只拒这个模型（「You've reached your Fable limit」），
# 号照常能给别的模型用：以前当成整号用完停半小时（cool），这个号上用别的模型的会话也全被判冷、换号。现在只按（号、那一栏）停
LANE_PREFIX = "seven_day_"
LANE_RE = re.compile(r"(?i)\b(fable|sonnet|opus|haiku)\b")
lane_until: dict[tuple[str, str], tuple[float, float]] = {}   # (号, 那一栏) → (上游按这一栏拒的时刻, 停到什么时候)


def lane_of(model: str | None) -> str | None:
    """模型 → 读数里单独那一栏的名字（claude-fable-5-2、fable → fable），认不出是 None。号的读数里没有这一栏就等于没有单独限额"""
    m = LANE_RE.search(model or "")
    return m[1].lower() if m else None


def lane_gone(account: str, lane: str | None, snap: dict | None = None) -> bool:
    """这个号的 /usage 上根本没有这一栏（quota() 的 lanesGone，usage_probe.lane_presence 认定的）：不给这个模型额度"""
    if not lane:
        return False
    if snap is None:
        snap = quota(limit=0)["accounts"].get(base_account(account)) or {}
    return lane in (snap.get("lanesGone") or ())


def lane_out(account: str, model: str | None, now: float, snap: dict | None = None) -> tuple[bool, float | None]:
    """这个号上这个模型单独那份本周额度是不是用完了：(用完没有, 几时重置，不知道是 None)。
    读数里那一栏用满了、没过重置时刻算用完；上游刚按这一栏拒过（lane_until）也算，除非之后又有读数说没满（比如用了重置卡）。
    号的 /usage 上根本没有这一栏（lane_gone，例如 Pro 套餐不提供 Fable 栏）也算用完，没有重置时刻，等那一栏再出现"""
    lane = lane_of(model)
    if not lane:
        return False, None
    account = base_account(account)
    if snap is None:
        snap = quota(limit=0)["accounts"].get(account) or {}
    if lane_gone(account, lane, snap):
        return True, None
    w = (snap.get("lanes") or {}).get(lane) or {}
    at = w.get("resets_at") if (w.get("resets_at") or 0) > now else None
    full = w.get("used_percentage") is not None and w["used_percentage"] >= 100 and not (w.get("resets_at") and w["resets_at"] <= now)
    hit, until = lane_until.get((account, lane), (0.0, 0.0))
    cooling = until > now and not ((w.get("ts") or 0) > hit and not full)
    return full or cooling, at


def can_pay(payer: str | None, account: str) -> bool:
    """用绿的要付钱：限量号在多用户实例里要余额还没降到付钱的人的透支线（users.overdraft_of，和 users.paid_why 同一条线）。
    号主用自己的号不看余额：花的钱又流回他自己。"""
    account = agy_pool.base_of(base_account(account))   # 反重力号的池按号名看收不收钱、是不是号主
    if account in REMOTE and REMOTE[account].get('billing') == 'upstream':
        return payer is not None and payer == REMOTE[account].get('user')
    if account not in PAID or not users.MULTI or owns(payer, account):
        return True
    return payer is not None and users.cached_balance(payer) > users.overdraft_of(payer)


def live_uses() -> dict[str, dict]:
    """正在跑的网页对话从流事件里当场记下的最近几次请求（会话记录里可能还没写进去）：回复编号 → {model, use}。"""
    out = {}
    if runtime.Driver is None:
        return out
    from convo import chat
    # 尚未挂到标签页上的新会话、工作流任务也要算，不能等落盘后才看见用量。
    for d in list(chat.LIVE):
        out.update({v["mid"]: v for v in list(d.last_use.values()) if v.get("mid")})
    return out


def _since_of(w: dict, now: float) -> float:
    """估读数以后的用量从哪一刻算起：读数的时刻；窗口已经过了重置时刻的，从重置那一刻算起。"""
    t = w.get("ts") or 0
    if w.get("resets_at") and w["resets_at"] <= now:
        t = max(t, w["resets_at"])
    return t


def estimated(account: str, snap: dict, now: float, tables: dict | None = None) -> tuple[float, float]:
    """读数之后这个号又用了多少（所有人的调用按单价估）：(5 小时百分点, 本周百分点)。
    读数要隔一阵才查一次，拦截和下单都要把这段补上。tables 是事先读好的调用表（estimate_tables），没给就当场读。"""
    out, live = [], live_uses()
    for key in ("five_hour", "seven_day"):
        w = snap.get(key)
        if not w:
            out.append(0.0)
            continue
        out.append(reserve.spent_since(account, _since_of(w, now), live, tables))
    return out[0], out[1] * five_in_week(account)


def estimate_tables(account: str, now: float | None = None) -> dict:
    """estimated 要读的各会话调用表，在拿预定的锁之前读好（reserve.tables_since）：要读会话记录，重启后冷读能有十几秒，
    以前在锁里读，看身份、看额度、事件循环里算花费全都等着这把锁。没有读数的号是空的（estimated 也用不上）。"""
    account, now = base_account(account), time.time() if now is None else now
    return _estimate_from_snapshot(account, now, account_quota(account, now))


def _estimate_from_snapshot(account: str, now: float, snap: dict) -> dict:
    ts = [_since_of(w, now) for k in ("five_hour", "seven_day") if (w := snap.get(k))]
    return reserve.tables_since(account, min(ts)) if ts else {}


def room_for(payer: str | None, account: str, now: float, pay: bool | None = None,
             tables: dict | None = None) -> tuple[dict | None, dict]:
    # API用量与在途预算一起切换，预测必须拿到同一个时刻的快照。要读会话记录的那部分（estimate_tables）在拿锁之前读好，
    # 锁里只用内存里的数：调用的地方已经拿着这把锁（分预定、API 预算）时，由它们在拿锁之前读好交进来
    base = base_account(account)
    snap = account_quota(base, now)
    if tables is None:
        tables = _estimate_from_snapshot(base, now, snap)
    # 付不付得起钱（can_pay）要看余额，余额过了沿用时效（users.BAL_TTL）就要整本账重算，重启后冷算十几秒：也在拿锁之前算好。
    # 以前在锁里算（_heavy 见拿着这把锁就当场算），分预定一趟能拿着锁好几秒，看身份、看额度、新建会话的线程全等它
    if pay is None and not reserve._lock._is_owned():
        pay = can_pay(payer, account)
    with reserve._lock:
        return _room_from_snapshot(payer, base, now, pay, tables, snap)


def _room_for(payer: str | None, account: str, now: float, pay: bool | None = None,
              tables: dict | None = None) -> tuple[dict | None, dict]:
    """这个人此刻在这个号上还能用多少（reserve.split 拆好的几段，按读数加上之后的估算，别人的预定算用掉），和用到的读数。
    从没查到过这个号的额度是 None：不知道就没法预测（界面上这个号本来就写着「–」）。"""
    account = base_account(account)
    return _room_from_snapshot(payer, account, now, pay, tables, account_quota(account, now))


def _room_from_snapshot(payer: str | None, account: str, now: float, pay: bool | None,
                        tables: dict | None, snap: dict) -> tuple[dict | None, dict]:
    # 一次检查使用同一份额度读数；预定和在途占用仍在原来的锁内现取。
    if not snap.get("five_hour") and not snap.get("seven_day"):
        return None, snap
    view = {k: dict(v) for k, v in snap.items() if isinstance(v, dict)}
    reserve.decorate({account: view}, payer, now)
    est5, estW = estimated(account, snap, now, tables)
    pending = api_gateway.held(account)
    five = reserve.rest(view.get("five_hour"), now, est5 + pending)
    week = reserve.rest(view.get("seven_day"), now, estW + pending * five_in_week(account))
    # 没有 5 小时限额的号（WEEK_ONLY）只受本周额度限制，5 小时这层当成无穷大
    F = math.inf if account in WEEK_ONLY else 100.0 if five is None else five
    sp = reserve.split(F, week, view.get("mine"), can_pay(payer, account) if pay is None else pay, k=five_in_week(account))
    return sp, snap
