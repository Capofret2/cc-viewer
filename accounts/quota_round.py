"""本轮额度：只读当前五小时窗口，按首次调用归属去重，在后端按查看权限合并。

剩余来自账号读数；会话占比按本窗口已记录请求的原价用量分摊已用部分，是估算，
不代表逐请求的官方扣量。不用账本实扣（免费、特惠和预定都不改变消耗）。
会话记录里找不到的请求（刚发出还没写进记录、中途断掉没写回、被预测拦截没真发出去）不计入分摊，
已用部分照已找到的请求的比例分：以前一个找不到就整张不画，有会话在干活时几乎永远画不出来。
整轮都找不到可计量的请求时才说用量还没齐全。权限和名字不缓存。
没有 5 小时限额的号（instance.WEEK_ONLY）没有本轮可言，改成统计从此刻往前 5 小时（recent）。
"""
import math
import time
from collections import defaultdict

from core import api_calls
from ledger import api_usage
from core import calls
from core import instance
from core import rates
from ledger import reserve
from ledger import users


def _session_calls(sid):
    return api_usage.merge_for(sid, _file_calls(sid))


def _file_calls(sid):
    """会话记录里的调用（还没和 API 记录合并）。复用调用缓存；同编号出现在主会话和子代理文件里也只合成一次。
    正在干活的会话尾行常常还没写完：只取已写完的那些行，没写完的那次请求下回再算。"""
    path = reserve._path_of(sid)
    out = {}
    if path:
        sizes = calls.file_sizes(path)
        calls.prefetch(p for p, size in sizes if size is not None)   # 存盘在锁外先恢复（同 calls.calls_of）
        with calls._lock:
            for p, size in sizes:
                if size is None:
                    continue   # 查不了的文件里的请求照找不到处理，不拖累同一会话的其他文件。
                found = calls.file_calls(p, size)
                for mid, c in found.items():
                    old = out.get(mid)
                    out[mid] = {**c, "use": calls.merge(old["use"], c["use"])} if old else c
    return out


def current(me, account, snapshot, titles, now=None):
    """titles 只接收有权查看的编号；响应里的隐藏会话只有所属人及合计占比。"""
    now = time.time() if now is None else now
    out = {"account": account, "status": "unavailable", "message": "尚未取得本轮额度，请稍后重试",
           "reset": None, "remaining": None, "slices": []}
    if account in instance.WEEK_ONLY:
        return recent(me, account, titles, now)
    w = snapshot.get("five_hour") or {}
    end, used, observed = w.get("resets_at"), w.get("used_percentage"), w.get("ts")
    if w and end is None and used == 0:
        # 反重力号的池：窗口第一次用了才开始计时，还没开始就是这一轮还没有用量（agy_pool.snap 记成用了 0、没有重置时刻）
        return {**out, "status": "empty", "message": "这一轮还没开始，没有用量"}
    if any(not isinstance(v, (int, float)) or not math.isfinite(v) for v in (end, used, observed)):
        return out
    start = end - reserve.FIVE
    if end <= now:
        return {**out, "message": "上一轮已重置，正在等待新一轮额度读数"}
    if not start <= observed <= now or not start <= now < end or used < 0:
        return out
    # 所有号的 1% 都是 Pro 的 1%：套餐更大的号读数已经乘过倍数，满额是 cap（Max 5x 是 500，server.quota）；饼图整圈是 cap
    cap = float(w.get("cap") or 100.0)
    used = min(cap, used)
    out.update(reset=end, remaining=cap - used, observed=observed, cap=cap)

    weights = _weights(account, start, now, end)
    total = sum(weights.values())
    # 没有可计量记录时，不能拿读数凭空分配给某个人；读数仍为零也不能抹去已发生的消耗。
    if (used > 0 and total <= 0) or (used == 0 and total > 0):
        return {**out, "status": "incomplete", "message": "本轮用量尚未齐全，请稍后重试"}
    slices = [{"kind": "remaining", "name": "剩余额度", "percent": cap - used}]
    slices += _slices(me, weights, titles, lambda w: used * w / total)
    return {**out, "status": "ready", "message": "", "slices": slices}


def recent(me, account, titles, now=None):
    """没有 5 小时限额的号（instance.WEEK_ONLY：GPT 的周限额号、Max 20x 这类只有周限额的 Claude 号）没有本轮可言，
    统计从此刻往前 5 小时各会话用了多少：原价点数 ÷ 5 小时 1% 合几点 × 5 小时 1% 合本周几，
    换成本周额度的百分点，和这个号的血条同一个单位（Claude 的是 Pro 的百分点）。没有 5 小时读数可对，整圈就是这些块的合计，
    不画剩余。和本轮一样是估算，会话记录里找不到的请求不计。"""
    now = time.time() if now is None else now
    start = now - reserve.FIVE
    k = instance.five_in_week(account) / instance.pts_per_five(account)
    slices = _slices(me, _weights(account, start, now), titles, lambda w: w * k)
    total = sum(s["percent"] for s in slices)
    out = {"account": account, "rolling": True, "start": start, "observed": now, "reset": None, "remaining": None}
    if total <= 0:
        return {**out, "status": "empty", "message": "最近 5 小时没有用量", "cap": None, "slices": []}
    return {**out, "status": "ready", "message": "", "cap": total, "slices": slices}


def _weights(account, start, now, end=None):
    """这个号 [start, now] 里各会话（API 会话也算）的调用按原价单价算的点数：会话编号 → 点数。
    只认首次登记的归属；不能扫到分叉文件就把复制的旧请求再算一遍。会话记录里找不到、单价表里没有的请求不计。"""
    users.refresh_calls()
    from accounts import agy_pool
    base, pool = agy_pool.split(account)   # 反重力号的池：调用索引按号名记，只算归这个池的模型（同 reserve.spent_since）
    by = defaultdict(list)
    for ts, mid, acc, sid in list(api_calls.INDEX.order):
        if acc == base and start <= ts <= now and (end is None or ts < end):
            by[sid].append(mid)
    table = rates.load()
    weights = {}
    merged = api_usage.merge_many({sid: _file_calls(sid) for sid in by if sid})   # 一起合并：新增的 API 记录只读一次
    for sid, mids in by.items():
        got = (merged[sid] if sid else None) or {}
        total = 0.0
        for mid in mids:
            c = got.get(mid)
            if c and c.get("engine") == "acp":
                # 原生调用按号的专属价查（同 calls.calls_of）：记录里是原始模型名，单价表里 Gemini 只有带号的那条，
                # 不换的话 Gemini 池的调用全查不到单价被跳过（整池「用量尚未齐全」），Claude/GPT 池按 Claude 订阅价分摊
                c = {**c, "model": rates.native_model(c["model"], base, c["ts"])}
            if not c or not rates.rate(table, c["model"]) or (pool and agy_pool.pool_of_model(c["model"]) != pool):
                continue
            amount = rates.cost(table, c)
            if math.isfinite(amount) and amount > 0:
                total += amount
        weights[sid] = total
    return weights


def _slices(me, weights, titles, percent):
    """按查看权限切块：看得到的会话各一块、写名字，看不到的按所属人合并。percent 把一个会话的点数换成它那块的百分比。"""
    visible, hidden = {}, defaultdict(float)
    for sid, weight in weights.items():
        if weight <= 0:
            continue
        owner = users.owner_of(sid)
        # API 会话不经普通会话的公开规则：只给本人和查看器账号看。
        seen = ((me.admin or owner == me.name) if sid.startswith("api-") else users.can_see(me, sid)) and not users.is_archived(sid)
        if seen:
            visible[sid] = weight
        else:
            hidden[owner] += weight
    names = titles(sid for sid in visible if not sid.startswith("api-"))
    slices = []
    for sid, weight in visible.items():
        slices.append({"kind": "session", "sid": sid,
                       "name": "API 调用" if sid.startswith("api-") else (names.get(sid) or {}).get("title") or "未命名会话",
                       "percent": percent(weight)})
    for owner, weight in hidden.items():
        slices.append({"kind": "user", "name": owner or "未知用户", "percent": percent(weight)})
    return slices
