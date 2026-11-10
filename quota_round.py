"""本轮额度：只读当前五小时窗口，按首次调用归属去重，在后端按查看权限合并。

剩余来自账号读数；会话占比按本窗口已记录请求的原价用量分摊已用部分，是估算，
不代表逐请求的官方扣量。不用账本实扣（免费、特惠和预定都不改变消耗）。
会话记录里找不到的请求（刚发出还没写进记录、中途断掉没写回、被预测拦截没真发出去）不计入分摊，
已用部分照已找到的请求的比例分：以前一个找不到就整张不画，有会话在干活时几乎永远画不出来。
整轮都找不到可计量的请求时才说用量还没齐全。权限和名字不缓存。
"""
import math
import time
from collections import defaultdict

import api_calls
import api_usage
import calls
import instance
import rates
import reserve
import users


def _session_calls(sid):
    return api_usage.merge_for(sid, _file_calls(sid))


def _file_calls(sid):
    """会话记录里的调用（还没和 API 记录合并）。复用调用缓存；同编号出现在主会话和子代理文件里也只合成一次。
    正在干活的会话尾行常常还没写完：只取已写完的那些行，没写完的那次请求下回再算。"""
    path = reserve._path_of(sid)
    out = {}
    if path:
        sizes = calls.file_sizes(path)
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
        return {**out, "message": "该账号没有五小时额度窗口"}
    w = snapshot.get("five_hour") or {}
    end, used, observed = w.get("resets_at"), w.get("used_percentage"), w.get("ts")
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

    users.refresh_calls()
    # 只认首次登记的归属；不能扫到分叉文件就把复制的旧请求再算一遍。
    by = defaultdict(list)
    for ts, mid, acc, sid in list(api_calls.INDEX.order):
        if acc == account and start <= ts <= now and ts < end:
            by[sid].append(mid)
    table = rates.load()
    weights = {}
    merged = api_usage.merge_many({sid: _file_calls(sid) for sid in by if sid})   # 一起合并：新增的 API 记录只读一次
    for sid, mids in by.items():
        got = (merged[sid] if sid else None) or {}
        total = 0.0
        for mid in mids:
            c = got.get(mid)
            if not c or not rates.rate(table, c["model"]):
                continue
            amount = rates.cost(table, c)
            if math.isfinite(amount) and amount > 0:
                total += amount
        weights[sid] = total
    total = sum(weights.values())
    # 没有可计量记录时，不能拿读数凭空分配给某个人；读数仍为零也不能抹去已发生的消耗。
    if (used > 0 and total <= 0) or (used == 0 and total > 0):
        return {**out, "status": "incomplete", "message": "本轮用量尚未齐全，请稍后重试"}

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
    slices = [{"kind": "remaining", "name": "剩余额度", "percent": cap - used}]
    for sid, weight in visible.items():
        slices.append({"kind": "session", "sid": sid,
                       "name": "API 调用" if sid.startswith("api-") else (names.get(sid) or {}).get("title") or "未命名会话",
                       "percent": used * weight / total})
    for owner, weight in hidden.items():
        slices.append({"kind": "user", "name": owner or "未知用户", "percent": used * weight / total})
    return {**out, "status": "ready", "message": "", "slices": slices}
