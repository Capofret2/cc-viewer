"""热会话名额：大套餐账号上同一时间缓存热着的会话有上限，满了新来的直接不让发。

为什么：Max 5x 及以上的 Claude 号、反重力高倍 Ultra 号常由多人合用，热着的会话一多，几个会话同时工作就会迅速耗尽额度。
所以按号限制同一时间缓存热着的会话个数。
- 哪些号：instance.json 写了 hot_limit 才限（没写一个号都不限，见 core/instance.py 的 HOT_LIMIT）。Claude 订阅号（不含 GPT 号、API 号）
  按套餐倍数 plan_scale ≥ min_scale（默认 5，即 Max 5x 及以上）；反重力号按检测出的档位（agy_pool.tier）在 tiers 里（默认 ultra），
  Ultra 号再看选定的档位（agy_scale.declared，还没选的按 20 倍档算），到 ultra_min_scale（默认 20）才限。
- 名额：每个人 personal 个（默认 1），只给自己用；号主（owners，出资者暂按号主算）另加 owner_extra 里给这个号写的个数（0～5）；
  再加上这个号上大家共用的 public 个（默认 5；public_of 里给这个号单写了就按单写的，例如写成 0）。
  一个人先用自己的（自己的、号主另加的），用完了才占公共的。
  分身、子会话各是一个会话，各占一个；写摘要、保温这类后台分叉共用主会话的缓存，不占。
- 什么算热：会话最后一次碰到这个号的缓存（最后一次调用，或者之后的保温、摘要分叉）没过缓存时效（heat.judge 的 hotOn、hotUntil，
  和会话冷热同一套）；网页对话正在跑的算热；刚放行、调用还没进记录的，放行后 ADMIT_HOLD 秒内算热。
- 闸门（gate）：只拦从冷变热的那一次，已经热着、占着名额的照常发。名额满了不排队：
  网页发话交给 CLI 之前（convo.routes.hand_over，开分身、传话、汇报这些查看器替人发的话也走这里）拦下就退回，
  网页上弹一句原因、话放回输入框（static/js/send-fix.js 认 FULL 这几个字）；CLI 开新一轮的钩子（accounts.routes.quota_guard 的 UserPromptSubmit：
  后台任务通知、约好的叫醒）拦下就不发，CLI 在会话里记一行原因。
- 挑号避开（check，只判断、不放行）：自动挑号（新建、冷了回来、压缩后，accounts.routes.route_rows）把这个人此刻占不到名额的号
  排进用光的那组，自动切号（convo.routes.switch_target）不挑它；网页发话（hand_over）、新建会话（Birth.run）被名额拦下时，照被额度拦下一样
  自动切到别的号（顶层会话才换，同 may_switch），切不成才退回。CLI 钩子那道（后台任务通知、约好的叫醒）照旧不换号。
- 限了的号上不做会话保温（convo.routes.warm_candidates）：保温会一直续着缓存，使单个会话长期占用名额。
- 账号表上看得到（quota_extra，挂在 accounts.routes 的 QUOTA_EXTRA）：限额的号底下一行「热名额：公共 x/5 · 我的 y/1」，满了标红；
  点开是自己占着名额的会话、还热多久，点会话跳过去。别人占着的只算进个数、不给名字；查看器账号看全部并标出归属。
放行记录只在内存里：查看器重启后按会话冷热重新算。
"""
import threading
import time
from collections import Counter

from core import instance
from core.instance import base_account

ADMIT_HOLD = 600     # 放行以后这么多秒内算它占着名额：调用进记录、后台冷热（每 30 秒一趟）算到它之前不能让名额看着是空的
FULL = "热会话名额满了"   # 拦下的原因都以它开头：前端（send-fix.js 的 HOT_FULL）认它，弹提示、把话放回输入框
LOG_QUIET = 600      # 同一个会话被拦下，这么多秒里只打一行日志（钩子、发话可能连着来）

_lock = threading.Lock()
admitted: dict[str, tuple[str, float]] = {}   # 会话 → (号, 放行时刻)
_logged: dict[str, float] = {}                # 会话 → 上次打「拦下」日志的时刻


def limited(account: str | None) -> bool:
    """这个号限不限热会话名额（见开头）。"""
    conf = instance.HOT_LIMIT
    if not conf or not account:
        return False
    b = base_account(account)
    if b in instance.NATIVE:
        from accounts import agy_pool, agy_scale
        t = agy_pool.tier(b)
        return t in conf["tiers"] and (t != "ultra" or agy_scale.declared(b, 20) >= conf["ultra_min_scale"])
    return instance.account_family(b) == "claude" and b not in instance.API and instance.plan_scale(b) >= conf["min_scale"]


def own_slots(payer: str | None, account: str) -> int:
    """这个人在这个号上自己的名额：每人 personal 个，号主再加 owner_extra 里写的。"""
    conf = instance.HOT_LIMIT
    n = conf["personal"]
    if payer and instance.owns(payer, account):
        n += conf["owner_extra"].get(base_account(account), 0)
    return n


def public_slots(account: str) -> int:
    """这个号上大家共用的公共名额：hot_limit 的 public_of 给这个号写了就按写的，没写是 public。"""
    conf = instance.HOT_LIMIT
    return (conf.get("public_of") or {}).get(base_account(account), conf["public"])


def admin_slots(account: str) -> int:
    """查看器账号（admins）在这个号上合用的另加名额：hot_limit 的 admin_extra 给这个号写的，所有查看器账号合用这么多个，不是每人这么多个。"""
    return (instance.HOT_LIMIT.get("admin_extra") or {}).get(base_account(account), 0)


def usage(held: dict, account: str) -> tuple[int, int]:
    """占着名额的会话（会话 → 人）怎么分摊：每人先用自己的（own_slots），管理员超出的再用管理员合用的（admin_slots），
    剩下的都算公共的。返回 (管理员合用的用了几个, 公共的用了几个)；公共的可能超过 public（配置刚改小时）。"""
    adm = pub = 0
    for p, n in Counter(held.values()).items():
        over = max(0, n - own_slots(p, account))
        if p and p in instance.ADMINS:
            adm += over
        else:
            pub += over
    pool = admin_slots(account)
    return min(adm, pool), pub + max(0, adm - pool)


def hot_in(h: dict | None, account: str, now: float) -> bool:
    """一份冷热（heat.judge 的结果）说这个会话的缓存此刻热在这个号上。没调用过的（ago 是 None）没有缓存，不算。"""
    return bool(h) and "err" not in h and h.get("ago") is not None and h.get("hotOn") == account \
        and (h.get("hotUntil") or 0) > now


def holders(account: str, now: float, skip: str | None = None) -> dict[str, str | None]:
    """此刻在这个号上占着名额的会话 → 会话归属的用户（skip 那个不算，它自己另外判断）。拿着 _lock 调。
    后台冷热（side.heat_now，每 30 秒一趟）说热着的，网页对话正在跑的，刚放行的。"""
    from core import side
    from core.tabs import tabs
    from ledger import users
    out = set()
    for sid, h in list(side.heat_now.items()):
        if sid != skip and hot_in(h, account, now):
            out.add(sid)
    for t in list(tabs.values()):
        d = t.driver
        if t.sid != skip and d and d.running and base_account(t.account) == account:
            out.add(t.sid)
    for sid, (a, at) in list(admitted.items()):
        if now - at > ADMIT_HOLD:
            del admitted[sid]
        elif a == account and sid != skip:
            out.add(sid)
    return {sid: users.owner_of(sid) for sid in out}


def _judge(sid: str | None, b: str, payer: str | None, fresh: dict | None, now: float) -> tuple[str, str, str]:
    """gate、check 共用的判断，拿着 _lock 调，b 是底层号。返回 (用哪份名额, 拦下的原因, 日志里写的计数)：
    已经热着、占着名额是 ("热着", "", "")；能放行是 ("自己的名额" 这类, "", 计数)；满了是 ("", 原因, 计数)。
    sid 是 None（还没有编号的新会话，自动挑号时）就只看名额够不够。"""
    from core import side
    held = holders(b, now, skip=sid)
    # 只认它自己占过名额的：后台冷热（side.heat_now）已经记下它热在这个号上，或者刚放行过（下面的 got）。
    # 现算的冷热（fresh）只用来否定：后台说热、现算说已经冷了（换了模型、过了时效），照样要占名额。
    # 不能拿现算的单独说热：分身第一句的记录里带着从主会话复制来的整段历史，最后一次调用就在刚才、在这个号上，
    # 现算说它热着，不能直接当成「已经热着」放过去，因为它是一个新热起来的会话。
    # 正在跑的也不算：钩子那道闸门调用时 CLI 本来就在跑，算上的话冷了一小时以后的后台叫醒都会溜过去。
    mine = hot_in(side.heat_now.get(sid), b, now) and (fresh is None or hot_in(fresh, b, now))
    got = admitted.get(sid)
    if mine or (got and got[0] == b and now - got[1] <= ADMIT_HOLD):
        return "热着", "", ""   # 已经热着、占着名额：照常发
    pub = public_slots(b)
    cap = own_slots(payer, b)
    n_mine = sum(1 for p in held.values() if p == payer)
    adm_used, used = usage(held, b)
    adm_cap = admin_slots(b) if payer and payer in instance.ADMINS else 0
    how = "自己的名额" if n_mine < cap else "管理员合用的名额" if adm_used < adm_cap else "公共名额" if used < pub else ""
    if how:
        return how, "", f"此刻热着 {len(held) + 1} 个"
    count = (f"此刻热着 {len(held)} 个，自己的 {n_mine}/{cap}，" + (f"管理员合用 {adm_used}/{adm_cap}，" if adm_cap else "")
             + f"公共 {used}/{pub}")
    return "", (f"{FULL}：{b} 上同时热着的会话已经到了上限（每人自己 {cap} 个，" + (f"管理员合用的 {adm_cap} 个、" if adm_cap else "")
                + f"公共的 {pub} 个也都有人在用），"
                f"这句没有发出。请稍后再发（有会话闲了一小时、缓存冷下来就空出名额），或者换一个号"), count


def gate(sid: str, account: str, payer: str | None, fresh: dict | None, now: float | None = None) -> str:
    """这个会话这次要在这个号上发，热会话名额让不让：能发是空字符串（从冷变热的记下放行），满了返回给人看的原因（以 FULL 开头）。
    fresh 是这个会话此刻现算的冷热（side.heat_of 的结果），算不出来是 None（这时照后台冷热）。在线程里调。"""
    if not limited(account):
        return ""
    now = time.time() if now is None else now
    b = base_account(account)
    with _lock:
        how, why, count = _judge(sid, b, payer, fresh, now)
        if how == "热着":
            return ""
        if how:
            admitted[sid] = (b, now)
            _logged.pop(sid, None)
            print(f"[热会话名额] 会话 {sid} 在 {b} 上放行，用{how}（{payer or '无主'}；{count}）", flush=True)
            return ""
        if now - _logged.get(sid, 0) > LOG_QUIET:
            _logged[sid] = now
            print(f"[热会话名额] 会话 {sid} 在 {b} 上被拦下（{payer or '无主'}；{count}）", flush=True)
    return why


def check(sid: str | None, account: str, payer: str | None, now: float | None = None) -> str:
    """只判断、不放行（不记进 admitted、不打日志）：这个会话此刻要在这个号上发，会不会被热会话名额拦下，会就返回和 gate 一样的原因。
    自动挑号（accounts.routes.route_rows）、自动切号（convo.routes.switch_target）用它避开占不到名额的号，新建会话（Birth.run）用它在拉起 CLI 之前决定要不要切号
    （避免同一个人在某号上已经占满名额时，新会话或冷了回来的会话仍自动挑到该号而被拦下）。
    冷热照后台的（不现算）；sid 是 None（还没有编号的新会话）只看名额够不够。在线程里调。"""
    if not limited(account):
        return ""
    with _lock:
        return _judge(sid, base_account(account), payer, None, time.time() if now is None else now)[1]


def gate_tab(tab, payer: str | None) -> str:
    """网页对话这一轮要发（hand_over、钩子）：按标签页现在选的号和模型现算这个会话的冷热，再过 gate。在线程里调。"""
    if not limited(tab.account):
        return ""
    from core import side
    try:
        fresh = side.heat_of(tab.session.path, tab.account, None, model=side.tab_model(tab), live=tab.driver)
    except (OSError, ValueError):
        fresh = None   # 记录还没有（新会话）、读不了：照后台冷热和放行记录判断
    except Exception as e:   # 别的错也不能让发话、钩子跟着出错：照后台冷热判断，原因写进日志
        print(f"[热会话名额] 会话 {tab.sid} 现算冷热出错，照后台冷热判断：{type(e).__name__}: {e}", flush=True)
        fresh = None
    return gate(tab.sid, tab.account, payer, fresh)


def gate_driver(d) -> str:
    """反重力会话每一轮发出之前（agy_pool.block_reason，say_once、compact_once 都调它）补的那一道：网页发话、传话、新建、分身在交给驱动之前已经过了闸门、
    记着放行，这里照样放；没经过那几处的（定时叫醒、后台任务的通知这类）冷了再热要占名额，满了这一轮不发、原因写进会话。在线程里调。"""
    if not limited(getattr(d, "account", None)):
        return ""
    from ledger import users
    return gate(d.session_id, d.account, users.owner_of(d.session_id), None)


def quota_extra(q: dict, me) -> None:
    """账号表的额度接口（accounts.routes.get_quota，前端每分钟取一次）补上 hotSlots：限额的号名 →
    公共名额用了几个、一共几个（publicUsed、public），这个人自己的名额用了几个、一共几个（ownUsed、own），
    他这会儿再让一个冷会话发话会不会被拦（full），以及占着名额的会话（sessions：名字、正在跑还是热到几时、是谁的）。
    别人占着的只算进个数、不列出来；查看器账号列出全部，标出是谁的。没配 hot_limit 就不给这一项（前端没有就不画那行字）。
    用量和 gate 同一个算法：每人先用自己的，超出的才算公共的。"""
    conf = instance.HOT_LIMIT
    if not conf:
        return
    from core import side
    from core.tabs import tabs
    now = time.time()
    who = getattr(me, "name", None)
    admin = bool(getattr(me, "admin", False))
    out, sids = {}, set()
    for name in sorted(set(q.get("accounts") or {}) | set(q.get("agyQuota") or {})):
        b = base_account(name)
        if not limited(b):
            continue
        with _lock:
            held = holders(b, now)
            got = {sid: at for sid, (a, at) in admitted.items() if a == b}
        running = {t.sid for t in list(tabs.values()) if t.driver and t.driver.running and base_account(t.account) == b}
        cap = own_slots(who, b)
        n_mine = sum(1 for p in held.values() if p == who)
        adm_used, used = usage(held, b)
        adm_cap = admin_slots(b) if who and who in instance.ADMINS else 0
        rows = []
        for sid, p in held.items():
            if p != who and not admin:
                continue
            h = side.heat_now.get(sid)
            until = h["hotUntil"] if hot_in(h, b, now) else got[sid] + ADMIT_HOLD if sid in got else None
            rows.append({"sid": sid, "running": sid in running, "until": until, "who": p or "", "mine": p == who})
            sids.add(sid)
        # 自己的在前，正在跑的在前，其余按还热多久从长到短
        rows.sort(key=lambda r: (not r["mine"], not r["running"], -(r["until"] or 0)))
        pub = public_slots(b)
        out[name] = {"public": pub, "publicUsed": min(used, pub), "own": cap, "ownUsed": min(n_mine, cap),
                     "full": n_mine >= cap and adm_used >= adm_cap and used >= pub, "sessions": rows}
        if adm_cap:   # 管理员才看得到管理员合用的那几个（前端 quota.js 的 hotLine 多写一段「管理员 x/y」）
            out[name].update(admin=adm_cap, adminUsed=adm_used)
    if sids:
        try:
            titles = side.session_titles(sorted(sids))
        except Exception as e:   # 名字取不到不能让整张账号表跟着出错：照标签页里的名字，原因写进日志
            print(f"[热会话名额] 取会话名字出错：{type(e).__name__}: {e}", flush=True)
            titles = {}
        live = {t.sid: (getattr(t.session, "info", None) or {}).get("customTitle") for t in list(tabs.values()) if t.sid in sids}
        for v in out.values():
            for r in v["sessions"]:
                r["title"] = (titles.get(r["sid"]) or {}).get("title") or live.get(r["sid"]) or "未命名会话"
    q["hotSlots"] = out
