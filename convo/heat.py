"""会话冷热：现在给一个会话发一句「收到」、它回一句「收到」要花多少。
几乎为零（命中的那点小钱加上写入这一句话）就是热的，要把整段上下文重新写入就是冷的。主会话、分身、子会话都一样。

会变冷的情况：上一次调用的缓存接不上了——过了缓存时效、会话现在选的号或模型和上一次调用的不一样，这一条只认 reserve.cache_miss
（预测拦截、输入框那行提示用的也是它，必须是同一套规矩；以前这里另写过「一小时那档才按一小时、否则五分钟」，
GPT 号记录里看不出档位，五分钟就算冷，和输入框对不上）；号的额度不够这一句了（接着用就得换号，换号就是整段重写，所以一个号用完的那一刻，用它的会话一起变冷）；工具名单改了（单个会话看不出来，
改之前用 heat_report.py 看会让多少会话一起变冷）。重启查看器本身不会让会话变冷。

这里只放不碰查看器状态的算法：最后一次调用由调用的地方读好交进来，号够不够由查看器按预测拦截算好交进来（short）。
查看器（server.heat）、回忆（sessions.py）、ccsub、重启前的提醒（heat_report.py）都用它，写法一致，AI 照着读、不用自己推。
查看器每 HEAT_GAP 秒把最近一小时动过的会话算一遍，存进数据目录 FILE（回忆、heat_report.py 读它）。"""
import json
import time

# rates 用到时才导入：回忆的父进程只拿 line 排版，不该为此读实例配置
SAY_TOKENS = 40      # 「收到」这句话连同 CLI 包在外面的几行，大约写入多少 token
REPLY_TOKENS = 40    # 它回一句「收到」大约输出多少 token
RECENT = 3600        # 后台每一趟只算最近这么久动过的会话（缓存时效见 reserve.cache_ttl，更早的由调用的地方当场算）
FILE = "session_heat.json"        # 数据目录里查看器存下的冷热快照：{ts, sessions: {会话编号: judge 的结果 + account}}
STALE = 180          # 快照过了这么多秒还没更新，就当查看器没在算（回忆里退回只按时效判断）
KINDS = {"idle": "过了缓存时效", "moved": "换了号", "model": "换了模型", "quota": "号的额度不够了，接着用得换号",
         "compact": "刚压缩过上下文，压缩后的内容要重新写入", "edit": "改过上下文，改动位置之后的内容要重新写入"}
MISS_KIND = {"account": "moved", "model": "model", "idle": "idle"}   # reserve.cache_miss 的结果 → kind（moved 这个名字前端已经认）


def kilo(n: int) -> str:
    """token 数写成多少 K（跟用户、AI 说上下文大小都用 K）。"""
    return f"{max(1, round(n / 1000))}K"


def money(y: float | None) -> str:
    """给人、给 AI 看的钱数：不到一元写分，一元以上写元（不说点）。"""
    if y is None:
        return "估不出"
    if y < 1:
        return f"{y * 100:.1f} 分" if y * 100 < 10 else f"{y * 100:.0f} 分"
    return f"{y:.2f} 元"


def price(table: dict, model: str | None, account: str | None, cw: float, cr: float, out: float) -> float | None:
    """按收钱的单价（rates.load(price=True)）算这次调用多少元；模型没有单价是 None。缓存一律按一小时那档，号配了一小时写入价就按它算。"""
    from core import rates
    key = rates.billing_model(model or "", account)
    r = rates.rate(table, key)
    if not r:
        return None
    use = {"in": 0, "cw": cw, "cr": cr, "out": out}
    if "cw1h" in r:
        use["cw1h"] = cw
    return rates.cost(table, {"model": key, "use": use}) * rates.FEN / 100


def judge(last: dict | None, account: str | None, now: float, short: str = "", table: dict | None = None,
          model: str | None = None) -> dict:
    """last 是主会话最后一次调用：{end 它的时刻, use {in, cw, cr, out}, model, account 那次的号（不知道是 None）}，
    没调用过是 None；account、model 是会话现在选的号和模型（不知道是 None，不比）；short 是号额度不够时的说明（查看器按预测拦截算的，空是够）。
    缓存接不接得上只认 reserve.cache_miss（和预测拦截同一条规矩）。
    返回 {warm, kind, why, ctx, ago, left, until, yuan, cold}：kind 是空（热）或 KINDS 里的一种，why 是给人看的原因；
    ctx 是冷了要重写的上下文（上次的输入、写入、命中加上它的输出）；yuan 是现在说一句要花多少元，cold 是冷了（整段重写）要花多少元；
    热的过了 until 就按 idle 变冷，花费变成 cold；不按时间失效的（DeepSeek）热着时 until、left 是 None。没调用过的没有缓存可言，算热，ctx 0。"""
    if last is None:
        return {"warm": True, "kind": "", "why": "", "ctx": 0, "ago": None, "left": None, "until": None, "yuan": None, "cold": None}
    from ledger import reserve
    if table is None:
        from core import rates
        table = rates.load(price=True)
    u = last.get("use") or {}
    ctx = sum(u.get(k) or 0 for k in ("in", "cw", "cr", "out"))
    # 之后压缩过上下文（reserve.compact_after）：[压缩的时刻, 系统提示词那段, 压缩后的消息]。上下文按压缩后的算，
    # 时效从压缩那一刻算；压缩后的消息缓存里没有，接着聊一定要写入它，所以不算热（kind compact），系统提示词那段接得上就算命中
    cp = last.get("compact")
    if cp:
        ctx = cp[1] + cp[2]
    # 改过上下文（上下文管理隐藏了一些，ctxedit.edit_after，查看器拼 last 时带上系统部分 base）：上下文按省下之后的算；
    # 改动位置之后的缓存里没有，接着聊一定要写入，不算热（kind edit），系统那段接得上就算命中（同压缩）
    ed = last.get("edit")
    if ed:
        ctx = max(ed["base"], ctx - (ed.get("save") or 0))
    at = cp[0] if cp else last["end"]
    ago = max(0.0, now - at)
    # 之后保温、摘要的分叉碰过缓存（heat_last 带的 touch，reserve.last_touch）：缓存期限从那时重新算起。ago 照旧是离上次调用多久
    fresh_at = max(at, last.get("touch") or 0)
    was, called = last.get("account"), last.get("model")
    model = reserve.model_for(account, model, called, was)
    kind = MISS_KIND.get(reserve.cache_miss(fresh_at, called, was, account, model, now)) or ("quota" if short else "") \
        or ("edit" if ed else "") or ("compact" if cp else "")
    why = {"moved": f"换了号：上次调用用的 {was}，现在选的是 {account}", "model": f"换了模型：上次调用用的 {called}，现在选的是 {model}",
           "quota": short, "idle": f"上次调用是 {span(ago)}前，过了缓存时效",
           "compact": f"刚压缩过上下文，压缩后的 {kilo(cp[2])} 要重新写入" if cp else "",
           "edit": f"{'要隐藏' if ed.get('pending') else '隐藏了'} {ed['n']} 项内容，改动位置之后的上下文要重新写入" if ed else ""}.get(kind, "")
    ttl = reserve.cache_ttl(called)
    # 热会话名额（accounts/hot_slots.py）认的：缓存热在哪个号上（上次调用的号，不知道就按现在选的）、热到什么时候。
    # 不管现在选的号和模型（换了号、模型，缓存还占在原来的号上）、额度够不够，只看时效
    hot_on = was or account
    hot_until = fresh_at + ttl if ttl is not None else None
    on, use_model = account or was, reserve.model_for(account, model, called, was)   # 上次是别家的号：按这个号的默认模型算
    cold = price(table, use_model, on, ctx + SAY_TOKENS, 0, REPLY_TOKENS)
    if kind == "compact":
        yuan = price(table, use_model, on, cp[2] + SAY_TOKENS, cp[1], REPLY_TOKENS)
    elif kind == "edit":
        yuan = price(table, use_model, on, ctx - ed["base"] + SAY_TOKENS, ed["base"], REPLY_TOKENS)
    else:
        yuan = cold if kind else price(table, use_model, on, (u.get("out") or 0) + SAY_TOKENS, ctx - (u.get("out") or 0), REPLY_TOKENS)
    alive = not kind and ttl is not None
    # write：接着说一句要新写入缓存的上下文（热的只有上次的输出，刚压缩过的是压缩后的消息，冷的是整段），传话那一关按它拦
    write = (u.get("out") or 0) if not kind else cp[2] if kind == "compact" else ctx - ed["base"] if kind == "edit" else ctx
    return {"warm": not kind, "kind": kind, "why": why, "ctx": ctx, "write": write, "ago": ago, "end": at,
            "left": fresh_at + ttl - now if alive else None, "until": fresh_at + ttl if alive else None,
            "yuan": yuan, "cold": cold, "hotOn": hot_on, "hotUntil": hot_until}


def span(s: float) -> str:
    """多久：不到两小时写分钟（一小时上下正是时效的分界，写「1 小时」看不出过没过），不到两天写小时，再长写天。"""
    if s < 7200:
        return f"{max(1, round(s / 60))} 分钟"
    if s < 2 * 86400:
        return f"{s / 3600:.0f} 小时"
    return f"{s / 86400:.0f} 天"


def aged(h: dict, now: float) -> dict:
    """快照里存的一项到了 now 是什么样：热的过了 until 就按 idle 变冷（快照最多晚 HEAT_GAP 秒，时效这一项当场重算）。"""
    if h.get("end") is not None:
        h = {**h, "ago": max(0.0, now - h["end"])}
        if h.get("kind") == "idle":
            h["why"] = f"上次调用是 {span(h['ago'])}前，过了缓存时效"
    if not h.get("warm") or not h.get("until"):
        return h
    if now <= h["until"]:
        return {**h, "left": h["until"] - now}
    return {**h, "warm": False, "kind": "idle", "why": f"上次调用是 {span(h['ago'])}前，过了缓存时效",
            "left": None, "until": None, "yuan": h.get("cold")}


def line(h: dict | None) -> str:
    """写给 AI 的一句冷热（ccsub ls、回忆每组的抬头）：热的写接着聊要花多少、大约还热多久，冷的写原因、要重写多少、花多少。"""
    if h is None:
        return "冷热估不出来"
    if h.get("err"):
        return "冷热估不出来"
    if h.get("ago") is None and h.get("warm"):
        return "还没调用过"
    if h["warm"]:
        if h.get("left") is None:   # DeepSeek：缓存不按时间失效
            return f"热着：接着聊约 {money(h['yuan'])}，缓存不按时间过期"
        return f"热着：接着聊约 {money(h['yuan'])}，大约还热 {span(h['left'])}"
    if h.get("kind") in ("compact", "edit"):
        return f"{h['why']}：上下文约 {kilo(h['ctx'])}，接着聊约 {money(h['yuan'])}"
    return f"冷了（{h['why']}）：接着聊要整段重写约 {kilo(h['ctx'])} 上下文，约 {money(h['yuan'])}"


def load(data_dir) -> dict | None:
    """读数据目录里的冷热快照，过了 STALE 秒没更新、没有、读不出来都是 None（调用的地方退回只按时效判断）。"""
    try:
        snap = json.loads((data_dir / FILE).read_text())
    except (OSError, ValueError):
        return None
    if snap.get("schema") != 2 or time.time() - (snap.get("ts") or 0) > STALE:
        return None
    return snap
