"""标签页（Tab）表和随它存盘的各张小表：限额、标题、号、权限模式、思考强度、暂存、标签、自动继续……（2026-11 从 server.py 拆出）"""
import asyncio
import os
import concurrent.futures
import json
import re
import time
import contextlib
from collections import Counter, defaultdict
from pathlib import Path
from fastapi import HTTPException
from core.session import Session
from core import api_calls, runtime, calls, diskq, rates
from private import isolation
from remote import devices, workdev
from convo import personas, naming
from family import subsessions, groupchat
from tools import workflows
from ledger import users, reserve, platform_costs
from core.instance import web_account, DATA, GPT, GPT_MODELS, API, RELAY, account_family, api_models, model_family, DEFAULT_MODE, DEFAULT_EFFORT, DEFAULT_MODEL, relay_model
from datetime import datetime
from core.files import _cwd_found, default_model, resolve_model, supported_model, concrete_model, private_call, read_cwd, settings_effort, side_touched, tab_id, tab_path
from core.runtime import EFFORTS, GPT_AUTO_MODE, config, hooks


def settings_level(s: dict, model: str | None) -> str | None:
    """设置（settings_effort 读出来的）给这个模型写的强度，没写是 None。和前端 effortOf 一个查法：先去掉 [1m] 这类后缀按模型查，
    再看不分模型的。设置里的默认模型常写成别名（opus[1m]），按模型写的键却是全名（claude-opus-5-5），CLI 是认得的
    （查过：共用环境 model 写 opus[1m]、只按全名写了 high，没选过的会话都按 high 跑），所以别名去对全名里的那一段。"""
    m = re.sub(r"\[.*\]$", "", model or "")
    by = s.get("byModel") or {}
    hit = by.get(m) or (re.fullmatch(r"[a-z]+", m) and next((v for k, v in by.items() if f"-{m}-" in f"-{k}-"), None))
    return hit or s.get("level")


def launch_effort(chosen: str | None, account: str, env, model: str | None) -> str | None:
    """拉起 CLI 时带哪档 --effort：用户定过的就是它；没定过时，CLI 读的那份 Claude Code 设置（独立环境是那个环境自己的，见 settings_effort）
    给要跑的模型写了强度就不带、照设置，没写才带实例的默认档（DEFAULT_EFFORT）。默认档不是用户的选择，不存进 session_efforts.json：
    以后设置里写上了、或实例改了默认，没选过的会话下次续接就跟着变。
    以前没定过就一律不带，独立环境里没有设置文件、共用环境的设置只写了 Opus 和 Sonnet，CLI 都按自己的默认 medium 跑。"""
    if chosen or not DEFAULT_EFFORT:
        return chosen
    s = settings_effort(account, env)
    return None if settings_level(s, launch_model(account, env, model) or s.get("model")) else DEFAULT_EFFORT


def launch_model(account: str, env, model: str | None) -> str:
    """兼容旧调用名；初始化与换号的实际模型只由 core.files.resolve_model 决定。"""
    return resolve_model(account, model, env)


def tab_model(tab) -> str:
    """当前执行身份优先，旧存档中不兼容的偏好不能覆盖正在运行的模型。
    未运行时用会话选择；老会话还没存选择时先认已有记录，最后才初始化默认。
    """
    d = getattr(tab, 'driver', None)
    if d and getattr(d, 'alive', False) and getattr(d, 'entry_account', d.account) == tab.account and d.model:
        return concrete_model(d.model)
    observed = (getattr(tab.session, 'info', None) or {}).get('model')
    if observed and observed.startswith('<'):   # CLI 合成提示不是执行过的模型
        observed = None
    return resolve_model(tab.account, tab.model, isolation.for_sid(tab.sid), observed=observed)

# API 号（DeepSeek）照 GPT 号的做法：auto 要拿 Claude 模型审核，这家的号上同样按 dontAsk 跑；模型分成三家，号只能用自家的


def run_mode(account: str | None, mode: str) -> str:
    """这个号上 CLI 实际按哪个权限模式跑。"""
    return GPT_AUTO_MODE if account_family(account) != "claude" and mode == "auto" else mode


def run_model(account: str | None, model: str | None) -> str | None:
    """兼容旧调用名，只核对能否执行；要实际模型必须用 launch_model/tab_model。"""
    return supported_model(account, model)

def stamp(ts) -> float | None:
    """记录里的时间（ISO 字符串）换成秒数，好和 time.time() 比先后；没有或认不出是 None。"""
    try:
        return datetime.fromisoformat(ts).timestamp()
    except (TypeError, ValueError):
        return None
SPENT_GAP = 2        # 同一个会话的总消耗两次重算至少隔这么多秒（见 Tab.refresh_spent）
SPENT_RECHECK = 30   # 有人看着的会话，没迹象也每隔这么多秒重算一次（子代理的花费）
# 重算总消耗专用的线程（Tab.kick_spent）：后台循环不等它，重启后一百多个会话同时要算、都在等算账线程池（users._heavy），
# 放进 asyncio 默认的线程池会把它占满，后台循环读会话记录（to_thread）也跟着排队；单独几个线程，排队只排在这里
SPENT_POOL = concurrent.futures.ThreadPoolExecutor(4, thread_name_prefix="spent")


class Tab:
    """服务器上一个会话文件只解析一份，所有设备共用；每台设备开了哪些标签由前端自己记在浏览器里。

    一个会话的全部服务器状态都在这里：解析出来的内容、网页驱动它的 SDK 任务、
    网页上给它选的权限模式、模型和账号。标签释放了，这些跟着一起没；
    其中用户选的权限模式和账号另外记在小文件里，重新打开时照原样恢复。
    """

    def __init__(self, path: Path):
        self.id = tab_id(path)
        self.sid = users.sid_of(path)   # 会话编号：主人和可见范围按它记（同一个文件经不同路径打开，编号一样）
        tid_sid[self.id] = self.sid
        self.session = Session(path)
        self.seen = time.monotonic()
        self.pushed = None            # 上次推送时的状态，用来算出这次要推哪一截
        self.pushed_tables: dict | None = None   # 上次推送时附带的那几张表（DELTA_TABLES），算增量用，见 publish
        # 推送编号：publish 每真推一次加一，推送和快照（brief）里都带着（v）。心跳里给最新的编号，前端收到的比它旧就是漏了，
        # 自己补拉（对账）；整段拉取的回复比已经收到的推送旧，前端就不拿它覆盖（见 README「推送和增量」）
        self.push_n = 0
        from convo.live import LiveState
        self.live = LiveState()
        self.driver: runtime.Driver | None = None   # 网页驱动这个会话的 SDK 任务，没人在网页里说话就是 None
        # 网页对话的权限模式：用户选过就用记下的，没选过用默认（终端里的模式在 session.info 里，互不相干）
        self.mode = modes.get(self.id, DEFAULT_MODE)
        # 会话最后一次换到的模型（网页上选的、对话里 /model 或 ccmodel 换的，见 sync_model），没换过是 None，按号的默认模型（launch_model）
        self.model: str | None = (chosen_models.get(self.id) or {}).get("model")
        self.model_seen = (None, 0)   # 记录里的 /model 看到第几条了（连同记录的代号），同 effort_seen
        # 这个会话的思考强度（续接时 --effort 带的那档），没定过是 None（按 CLI 自己的设置）。怎么定的见 sync_effort
        self.effort: str | None = (efforts.get(self.id) or {}).get("effort")
        self.effort_seen = (None, 0)   # 记录里的 /effort 看到第几条了（连同记录的代号，整份重读时从头看），见 sync_effort
        # 最近一次从 CLI 拿到的完整上下文明细：CLI 收掉以后，上下文环形图的系统部分还按它拆（会注明是上次连着时的）
        self.cli_usage: dict | None = None
        # 网页对话用哪个号；没选过就按全局设置的默认号（第一次发话时再定一次并记下，见 say）
        # （auto 一个能用的都挑不出来时先占着启动时的号，发话时 prepare_speak 会重新挑，挑不出来就拦下）
        self.account = accounts.get(self.id) or hooks.default_account(users.NOBODY, users.paid_ok(users.NOBODY, self.sid))[0] \
            or config.account
        # 发话前查看器自己在做的那一步（发话接口只排队就回，额度核对挪到后台，见 speak）：{kind: checking, step, t0}，没有是 None。
        # step 是此刻在做哪件事：quota 预测额度、必要时换号，handing 记下记账起点、交给 CLI
        self.prep: dict | None = None
        # 用户按过几次打断：发话时记下这个数，交给 CLI 之前变了就不交（hand_over），不然这一轮停了，这句话又开一轮
        self.stops = 0
        self.unsent: str | None = None   # 最近交进驱动的那句话的编号（speak_later）：打断时它还排在驱动里没进 CLI，就退回给前端
        # 最近一句在后台被退回的话：{nonce 前端发话时带的编号, why 原因, n 第几次}，前端据此把这句话退回、给重试
        self.rejected: dict | None = None
        # 最近一次自动切号（hand_over）：{from 原来的号, to 换成的号, n 第几次, t 什么时候}，前端据此提示一行
        self.switched: dict | None = None
        # 下次发话要换成的号：缓存已经接不上的会话由后台挑好（next_pick），输入框上显示的就是它，发话时照它换（所见即所得）；不换是 None
        self.next_account: str | None = None
        # 用户自己在这个会话上点了号、还没发话：下一句就用它，不再替他挑。只管这一次，发过话就清掉，不记进文件
        self.manual_pick = False
        # 上一轮发话时记录里有几个压缩分界（Session.compacts），没发过话是 None；变多了就是压缩后的第一轮，重新挑号（compact_pick）
        self.compacts_seen: int | None = None
        self.speak_lock = asyncio.Lock()   # 一句一句交给 CLI：前一句还在核对额度时，后一句要排在它后面
        # 发话前的检查（prepare_speak）要算余额，放在线程里跑：连着发的两句各自等线程，后一句可能先核完、先排进去，
        # 所以核对和排进 speak_lock 这两步在这把锁里一起做，先到的先排
        self.say_lock = asyncio.Lock()
        # 总消耗（spend_fields）的缓存，见 refresh_spent：(依据, 算的时刻, 结果)；spent_ver 是结果变过几次，进 state 好在变了时推一次
        self.spent_cache: tuple | None = None
        self.spent_ver = 0
        self.spent_job = False   # 事件循环上要花费时还没算过：已经交给线程去算了（见 spent）

    def cwd(self):
        """这个会话的工作目录，看板上显示它比显示 .jsonl 路径有用。推送摘要每圈都要，找到过就不再 stat（见 _cwd_found）。"""
        if hit := _cwd_found.get(self.session.path):
            return hit
        try:
            return read_cwd(self.session.path, self.session.path.stat().st_mtime)
        except OSError:
            return ""

    def chat_state(self):
        """网页对话那一侧的状态，brief 和 state 都从这里取，不用各写一遍。"""
        from convo import timers
        d, p = self.driver, self.prep
        return {"running": bool(d and d.running) or bool(p), "chatError": d.error if d else "",
                # 一轮的结果消息收到过几条：打断后 CLI 马上开新的一轮（排着的插话），前端靠它变了撤掉「已请求打断」
                "results": d.results if d else 0,
                # 这一轮走到哪一步（查看器在核对额度 / 启动 Claude Code / 等上游 / 思考 / 执行工具……）
                "phase": {"kind": p["kind"], "step": p.get("step"), "age": round(time.monotonic() - p["t0"], 1)} if p
                else d.status() if d else None,
                "rejected": self.rejected,   # 后台退回的那句话（见 speak）
                "switched": self.switched,   # 最近一次自动切号（见 hand_over）
                # 最大的一次请求多大、上游单条上限多大（chat.Driver.req_size）：到了上限的一定比例，上下文用量旁边提醒
                "reqSize": d.req_size() if d else None,
                "bg": d.background() if d else [],     # 这一轮结束后还挂着的后台任务（结束时 Claude 会自己接着说）
                # Claude 约好什么时候自己接着干（ScheduleWakeup、定时任务，time.time）：在那之前 CLI 不会被空闲回收
                "wake": d.next_wake() if d and d.alive and not d.turn else None,
                "timer": timers.view(self.sid),  # 查看器计时，不依赖 CLI 活着，也不随分身继承
                "autoGo": auto_go_state(self),         # 额度恢复后自动继续：开没开、是不是因为额度停着、打算几点发
                "webMode": self.mode, "webModel": d.model if d else None, "account": self.account,
                # 下次发话会换成的号（next_pick），前端输入框上显示它、选号表里勾着它；旧前端不认这个键，照旧显示 account
                "nextAccount": self.next_account,
                # 这个号上实际按哪个权限模式跑（GPT 号上选的 auto 按 dontAsk 跑，见 run_mode），和 webMode 一样就是没换
                "runMode": run_mode(self.account, self.mode),
                # 这个号上实际用哪个模型（launch_model：选的这个号能用就是它，不然是号的默认）：前端照它显示，不自己推
                "runModel": tab_model(self),
                # 定下的强度还没有请求用上过：CLI 还没按它跑（Claude 正在回复时换的，/effort 排到这一轮结束才执行；
                # 没连着的，要等下次发话才起），或者最近一条回复记的实际强度还是别的档。面板上灰着，说明什么时候生效
                "effort": self.effort,
                "effortPending": bool((rec := efforts.get(self.id)) and (
                    rec["on"] is None or ((used := self.session.info.get("usedEffort")) and used != rec["effort"])))}

    def brief(self):
        """发给前端的一份完整快照（推送增量时也带上这些字段）。"""
        s, env = self.session, isolation.for_sid(self.sid)
        accs = self.call_accounts()   # 底层号：below 的 covered/free 和 prediction 都用它
        out = {"id": self.id, "path": str(s.path), "cwd": self.cwd(), "gen": s.gen, "total": len(s.items), "v": self.push_n,
               "metaStamp": {"epoch": self.live.epoch, "revision": time.monotonic_ns() // 1000},
               **s.info, **self.chat_state(), "live": self.live.read(self), "modes": runtime.MODES, "ctx": self.ctx(), "tags": tags.get(self.id, []),
               "staged": staged.get(self.id, []),
               "environment": "private" if env else "shared",
               # 独立环境里 CLI 没选过强度时按那个环境自己的设置跑，不是号的（见 settings_effort）；共用环境的前端照旧用 /api/config 里号的
               "settingsEffort": settings_effort(self.account, env) if env else None,
               # 建会话时选的人设卡（personas.py 的快照），看板上写着；没选是 None
               "persona": (card := personas.of_session(self.sid)) and card["name"],
               # 跑过自动审稿 review.py 的工作区（session.py 认出来的，最近的在最后）。总是带上这个键：前端靠它知道后端有审稿看板
               "reviewWs": s.info.get("reviewWs") or [],
               # 能不能插话分身（handoff）：前端只在后端给了这个键、为真时才在 Claude 干活时出那个按钮，旧后端没有这个接口。
               # Amazon Quick 的号不能分身（family.routes.child_check），不出按钮
               "handoff": not env and runtime.sub_loop is not None and not subsessions.broken and account_family(self.account) != "awsquick",
               # aws 会话等用户确认的整段重写（chat.Driver.rewrite_ask）：网页弹确认框（chat.js 的 rewriteAsk 那个 watch），旧前端不认就当没有。
               # 会话归属的用户关了「整段重写前先确认」的（标了 auto）不给，由 convo.routes.rewrite_tick 替他确认；替他确认没成的清掉 auto、带上 autoFail，照旧弹框
               "rewriteAsk": a if (a := getattr(self.driver, "rewrite_ask", None)) and not a.get("auto") else None,
               # 能不能强制打断（interrupt 的 force）：前端见到这个键才把按钮变成「强制中断」，旧后端没有，再按只是再打断一次
               "forceStop": True,
               # 群聊会话（groupchat.py）：开放名单上的账号才有这个键（on 开没开、me 这个会话几号、v 版本、top 是不是顶层），前端照它出开关、取群里的气泡
               **({"qun": q} if not env and (q := groupchat.brief(self.sid)) else {}),
               # 这个会话取消勾选的工作设备（workdev.py），其余登记了的都能用。没开门卫就没有这个键，前端不显示
               **({"workOff": workdev.off(self.sid)} if devices.ENABLED else {}),
               **self.spent(),                          # 总消耗和其中进账本的，前端换算成点数、分两种颜色写
               # 每条回复是哪个号发的：气泡详情写号名，限量号的点数换成限量色。
               # 回环按网页上看到的入口名给（选号那边也用入口名），不然前端会一直以为换了号、提示缓存不通用；
               # 上面那个 accs 仍是底层号，covered/free 和预测都用它。
               "calls": {m: web_account(a) for m, a in accs.items()},
               "callPrices": platform_costs.call_prices(accs),
               # 由预定付了的回复各有几成（reserve.frac）：气泡上那一份花费写成蓝的
               "covered": {m: f for m in accs if (f := reserve.frac(m)) > 0},
               # 特惠结算时记下的免了几成（reserve.recorded_free）：绿条不够时免得比折扣少，前端照它拆出免掉的那份
               "free": {m: x for m in accs if (x := reserve.recorded_free(m)) is not None},
               **users.share(self.sid),                  # 主人和可见范围
               "think": think.get(s.path.stem, {})}      # 各次请求的思考跳数（只有网页对话记得到）
        if titles.get(self.id):   # 主人自己起的名字压过记录里的标题
            out["title"] = titles[self.id]
        elif interim := sub_interim(self.sid):   # 子会话开出来时定的名字，还没写进记录（见 sub_interim）
            out["title"] = interim
        return out

    def spent_key(self):
        """总消耗可能变了的迹象，都不碰文件系统：记录换代或长了、记下了新调用、又有调用分给了预定。"""
        return (self.session.gen, len(self.session.items), users.call_count(self.sid), reserve.settled_n[self.sid], platform_costs.version())

    def spent_due(self) -> bool:
        """总消耗该不该重算了。算一次要把会话名下每次调用逐条分账、查预定付了几成，长会话（两千多次调用）要一百多毫秒
        （实测：原来每推一次都在事件循环里整份重算，大会话忙的时候光这一项就占了事件循环一成左右，推送也跟着慢）。
        所以有迹象（spent_key 变了）才算，同一个会话两次之间至少隔 SPENT_GAP 秒，攒着的变化由后台循环到点补算、再推一次，不会停在旧数上；
        子代理写自己的文件时主会话可以很久不动、迹象里看不出来，所以有人看着的会话每 SPENT_RECHECK 秒无条件再算一次。"""
        if not self.spent_cache:
            return True
        old_key, at, _ = self.spent_cache
        return time.monotonic() - at >= (SPENT_GAP if self.spent_key() != old_key else SPENT_RECHECK)

    def refresh_spent(self):
        """重算总消耗（后台循环放在线程里调），结果变了就让 spent_ver 加一：它在 state 里，后台循环会因此再推一次。
        先取迹象再算：算到一半又有了新调用，存下的迹象就是旧的，下一圈自然再算。"""
        key, now = self.spent_key(), time.monotonic()
        out = spend_fields(self.session.path)
        if not self.spent_cache or out != self.spent_cache[2]:
            self.spent_ver += 1
        self.spent_cache = (key, now, out)

    def spent(self) -> dict:
        """推送和接口里带的总消耗：用缓存（见 spent_due），还没算过就当场算。
        在事件循环上不当场算：没算过的大会话要读整份调用表、逐条分账，重启后冷算能有好几秒，这段时间所有请求和推送都停着。
        交给线程去算，这次先不带这几项（前端照旧显示原来的、或者先不显示），
        算完 spent_ver 加一，后台循环再推一次。"""
        if self.spent_cache:
            return self.spent_cache[2]
        try:
            asyncio.get_running_loop()
        except RuntimeError:   # 不在事件循环上（线程里）：当场算
            self.refresh_spent()
            return self.spent_cache[2]
        self.kick_spent()
        return {}

    def kick_spent(self):
        """在事件循环上把重算总消耗交给线程，不等它（spent、后台循环都用）；已经在算就不再交一份。"""
        if self.spent_job:
            return
        self.spent_job = True

        def done(f):
            self.spent_job = False
            if f.cancelled():   # 关服务时撤掉的（shutdown）
                return
            if f.exception():
                print(f"会话 {self.sid} 的总消耗没算出来：{type(f.exception()).__name__}: {f.exception()}", flush=True)

        try:
            fut = asyncio.get_running_loop().run_in_executor(SPENT_POOL, self.refresh_spent)
        except RuntimeError:   # 正在关服务，线程池已经不收活（shutdown）：这次不算了
            self.spent_job = False
            return
        fut.add_done_callback(done)

    def call_accounts(self) -> dict[str, str]:
        """回复编号 → 哪个号发的，以 api_calls.jsonl 的记录为准。网页对话的调用一发出请求就记，写进去、读回来之前的那一瞬，
        就看驱动这个会话的 CLI 自己发出过哪些回复编号：CLI 是用驱动的号启动的，所以就是这个号发的。
        同一个会话经不同路径打开（各号的 projects 是软链接、家目录也是）是不同的标签页，驱动只挂在发话的那个上，
        所以按会话编号把所有标签页的驱动都算上，不然别处打开来看的人看不到正在进行的这一轮是哪个号。"""
        out = {}
        for t in list(tabs.values()):
            if t.sid == self.sid and (d := t.driver):
                out.update(dict.fromkeys(d.mids, d.account))
        out.update(users.call_accounts(self.sid))
        return out

    def ctx(self):
        """上下文用量：CLI 连着就用它给的准数；没连就用记录里估的用量配上记下来的上限。"""
        d = self.driver
        if d and d.ctx and d.ctx.get("max"):
            remember_limit(self.id, d.ctx["max"])
            return d.ctx
        used, limit = self.session.info.get("context"), limits.get(self.id)
        if used and limit:
            return {"total": used, "max": limit, "percent": min(100, round(used / limit * 100)), "guess": True}
        return None

    def state(self):
        """比对用的轻量快照：变了才值得推一次，所以只取这几项，不去碰文件系统。"""
        s, c, d = self.session, self.chat_state(), self.driver
        return (s.gen, len(s.items), s.info.get("missing"), c["running"], c["chatError"], c["results"],
                d.phase_key() if d else None,   # 阶段只比内容不比秒数，不然每次都算变了
                (self.prep or {}).get("kind"), (self.prep or {}).get("step"),   # 查看器在核对额度 / 在交话
                (self.rejected or {}).get("n"),   # 有话被退回
                (self.switched or {}).get("n"),   # 自动切了号
                (d.ctx or {}).get("total") if d else None, self.account, self.next_account, self.effort, self.model,
                # 请求大小按上限的二十分之一分档：跨过一档才推，不然每过一批数据都要推一次
                (lambda r: r and int(r["bytes"] * 20 / r["limit"]))(c["reqSize"]),
                tuple(x["id"] for x in staged.get(self.id, [])),   # 待发的话变了也推给其他设备
                think_ver[s.path.stem],   # 记下了新的思考跳数（往往比那条回复写进记录还晚一点）
                users.call_count(self.sid),   # 网页对话的调用是一轮结束后才记的，比回复晚到，到了要再推一次
                reserve.settled_n[self.sid],  # 又有调用分给了预定（调用记下后几秒才分）：花费要变蓝
                self.spent_ver, platform_costs.version(),               # 总消耗补算出了新数（见 refresh_spent）
                users.share_key(self.sid),    # 主人、可见范围改了
                groupchat.version(self.sid),   # 群聊会话：开关、群里来了新气泡（前端照它重新取 /qun）
                str(workdev.off(self.sid)) if devices.ENABLED else None,   # 工作设备改了，其他设备上也跟着变
                json.dumps(c["autoGo"], sort_keys=True))   # 额度恢复后自动继续：开关、停没停、几点发

    def connect(self) -> runtime.Driver:
        """拿到驱动这个会话的 SDK 任务；还没有或已经结束了，就在会话原来的工作目录里续接一个。
        一个会话只能有一个驱动：两个 CLI 续接同一份记录会各写各的、记录分叉，还会同时改工作区。
        所以新建之前先确认这个标签页还在 tabs 里、这个会话没有别的驱动活着。"""
        self.seen = time.monotonic()   # 正要用：后台循环这时不能释放它（watch）
        if self.driver and self.driver.alive:
            return self.driver
        cur = tabs.setdefault(self.id, self)   # 手里的标签页已经被释放、又没人重新打开：放回去，不然新驱动挂在一个谁也找不到的标签页上
        if cur is not self:
            print(f"[标签页] 会话 {self.sid}：手里的标签页已经释放、有人重新打开了，话交给重新打开的那个", flush=True)
            return cur.connect()
        path = self.session.path
        if held := held_driver(path.stem):
            if getattr(held, "entry_account", held.account) == self.account:
                print(f"[标签页] 会话 {self.sid}：已经有驱动活着（{held.account}），认领它，不再拉起第二个 CLI", flush=True)
                self.driver = held
                return held
            print(f"[标签页] 会话 {self.sid}：活着的驱动用的是 {held.account}，现在要用 {self.account}，收掉它再拉起", flush=True)
            held.dropped = True
            held.task.cancel()
        if isolation.for_sid(self.sid) and path.stem != self.sid:
            raise HTTPException(400, "独立环境的子代理记录只读，请回到主会话继续对话")
        cwd = read_cwd(path, path.stat().st_mtime)
        if not cwd or not tab_path(self, cwd).is_dir():
            raise HTTPException(400, f"找不到该会话的工作目录：{cwd or '会话记录中未记载'}")
        env = isolation.for_sid(self.sid)
        self.sync_model()   # 跟上记录并保存实际模型；默认偏好只初始化一次
        self.driver = new_driver(path.stem, cwd, resume=True, account=self.account, mode=run_mode(self.account, self.mode),
                                 model=tab_model(self),
                                 effort=launch_effort(self.effort, self.account, env, self.model))
        self.driver.wakes_from = path   # 续接时从这份记录接回约好的叫醒（chat.Driver.restore_wakes）
        if carried := getattr(self, "carried_wakes", None):   # 切号时从旧驱动带过来的（drop_driver(keep_wakes=True)）
            self.driver.wakes.update(carried)
        self.carried_wakes = None
        return self.driver

    def drop_driver(self, keep_wakes: bool = False):
        """这个驱动不行了：收掉它，下次再要的时候重建一个。keep_wakes（切号时）：它记着的约好的叫醒交给下一个驱动（connect），
        不然新 CLI 到点之前空闲 IDLE_SECS 就被收掉、闹钟跟着没了（续接时 chat.Driver.restore_wakes 还会从记录里再接一遍）。"""
        # 收掉到下一个 CLI 拉起之间 tab.driver 是空的，切号时还要等额度核对：没人看的标签页 seen 早过期了，
        # 不刷新的话后台循环正好在这时把它释放（watch），发话的一方手里还拿着它，就拉起一个没人找得到的 CLI
        self.seen = time.monotonic()
        if self.driver:
            if keep_wakes and self.driver.wakes:
                self.carried_wakes = dict(self.driver.wakes)
            self.driver.dropped = True   # 它还要几秒才真的退出，这期间 connect 不能把它认领回来（held_driver）
            self.driver.task.cancel()
            self.driver = None

    def sync_effort(self):
        """会话的思考强度一律沿用用户最近一次指定的那档，存下来，续接时用 --effort 带上（续接时 CLI 不会恢复 /effort，实测过，
        不存的话 CLI 一收掉再续接就悄悄退回去）。存的是 {effort 哪档, t 什么时候定的, on 从什么时候起 CLI 真的按它跑，还没有是 None}。
        用户指定只有两种：
        - 面板上选（set_effort）：替用户往连着的 CLI 发一句 /effort，CLI 执行了才算用上；没连着的，下次带着 --effort 起来就算用上；
        - 对话里执行了 /effort（网页上打的、终端里打的都写在记录里那条 local_command，参数只在那里有）：从执行的时刻起就是这档。
          没写参数、写错的，CLI 只回用法或报错，不认；auto 是 CLI 认、--effort 不认的一档，续接带不过去，不认。
        回复上记着的实际强度（session.py 的 usedEffort）只用来显示、判断用上了没有（chat_state 的 effortPending），不拿来改存下的：
        它变了不一定是用户的意思（比如 Claude Code 设置里的默认强度被误删，CLI 续接时按自己的默认 medium 跑，
        当时以回复为准，就把两个会话错存成了 medium）。"""
        s, d = self.session, self.driver
        rec = new = efforts.get(self.id)
        gen, seen = self.effort_seen
        cmds = s.effort_cmds[seen if gen == s.gen else 0:]
        self.effort_seen = (s.gen, len(s.effort_cmds))
        for ts, arg in cmds:
            if arg not in EFFORTS:
                continue
            if (t := stamp(ts)) is None:
                print(f"会话 {s.path.stem} 的 /effort {arg} 认不出执行时间（{ts!r}），没跟着改思考强度", flush=True)
                continue
            if not new or t >= new["t"]:   # 比面板上后来选的早的不算
                new = {"effort": arg, "t": t, "on": t}
        if new and new["on"] is None and d and d.alive and d.since >= new["t"] and d.effort == new["effort"]:
            new = {**new, "on": d.since}   # 定下以后新起的 CLI，是带着 --effort 这档起的
        if new == rec:
            return
        if d:
            d.effort_to(new["effort"])
        # 这里可能在事件循环上、也可能在线程里（open_tab），不能 await：写完由写盘线程回调，没存下来要让页面看到，不然下次续接会悄悄退回去
        def done(fut):
            if e := fut.exception():
                if d:
                    d.error = f"思考强度保存失败：{e}"
                print(f"会话 {s.path.stem} 思考强度保存失败：{e}", flush=True)

        remember_effort(self, new).add_done_callback(done)

    def sync_model(self):
        """会话用的模型一律沿用最后一次换到的那个，存下来，续接（换号、空闲收掉以后再发话、实例重启后续上）时用 --model 带上。
        不存的话 launch_model 会给续接的 CLI 明确带上号的默认模型，盖掉换过的（网页选单换到别的模型，
        实例重启后续接就回到了号的默认模型）。存的是 {model 哪个（None 是换回号的默认）, t 什么时候换的}。换模型有两路，晚的为准：
        - 对话里执行了 /model（终端、网页输入框里打的，网页模型选单经 SDK 换的也写成这一条）：记录里那句「Set model to `模型`」（session.py 的 model_cmds）；
        - 网页模型选单（set_model）、会话里的 ccmodel（model_cmd）：换成了当场记下（remember_model）。
        单价表里没有的模型不认（多半是别名之类的写法，或者已经下架了），模型照旧，打一行日志。只读解析好的记录，不碰磁盘。"""
        s, d = self.session, self.driver
        rec = new = chosen_models.get(self.id)
        gen, seen = self.model_seen
        cmds = s.model_cmds[seen if gen == s.gen else 0:]
        self.model_seen = (s.gen, len(s.model_cmds))
        for ts, name in cmds:
            if (t := stamp(ts)) is None:
                print(f"会话 {s.path.stem} 的 /model {name} 认不出执行时间（{ts!r}），没跟着改模型", flush=True)
                continue
            if new and t < new["t"]:   # 比网页上、ccmodel 后来换的早的不算
                continue
            try:
                why = rates.unpriced(name)
            except Exception as e:   # 读不了单价表就先不认，整份重读时再看
                why = f"单价表读不出来：{e}"
            if why:
                print(f"会话 {s.path.stem} 的 /model {name} 不认，模型照旧：{why}", flush=True)
                continue
            new = {"model": name, "t": t}
        if new == rec:
            self.ensure_model()
            return
        if d and d.alive:   # 连着的 CLI 已经换过去了：照实记到驱动上（chat.Driver.model_to），它自己续接、预测拦截都按它
            d.model_to(launch_model(d.account, isolation.for_sid(self.sid), new["model"]))

        def done(fut):   # 同 sync_effort：可能在线程里，不能 await
            if e := fut.exception():
                if d:
                    d.error = f"模型保存失败：{e}"
                print(f"会话 {s.path.stem} 模型保存失败：{e}", flush=True)

        remember_model(self, new).add_done_callback(done)

    def ensure_model(self):
        """老会话第一次解析后补齐实际选择；已有会话不再跟着默认偏好变化。"""
        model = tab_model(self)
        rec = chosen_models.get(self.id) or {}
        if rec.get('model') == model and rec.get('account') == self.account:
            self.model = model
            return
        if config.readonly:
            self.model = model
            return
        remember_model(self, {'model': model, 't': time.time()})

    async def live_driver(self) -> runtime.Driver:
        """拿一个确实能对话的驱动：等它连上并探活，进程已经没了就换一个新的重来。"""
        for attempt in range(2):
            d = self.connect()
            for _ in range(300):        # 等 CLI 连上，最多 30 秒
                if d.client or not d.alive:
                    break
                await asyncio.sleep(0.1)
            if d.client and await d.probe():
                return d
            self.drop_driver()          # 这个不行，收掉它，下一轮重建
            if attempt and d.error:
                raise HTTPException(500, d.error)
        raise HTTPException(500, "无法连接 Claude")


def held_driver(sid: str) -> "Driver | None":
    """这个会话已经活着、没在收摊的网页对话驱动（Tab.connect 认领用）。摘要、保温、工作流的驱动是子类，不算：它们有自己的用途，不接网页的话。"""
    from convo import chat
    return next((x for x in list(chat.LIVE) if type(x) is runtime.Driver and x.session_id == sid and x.alive and not x.dropped), None)


def new_driver(*args, **kw) -> runtime.Driver:
    """建驱动时账号不对、找不到 CLI 之类的问题，当成请求错误告诉前端。"""
    try:
        return runtime.Driver(*args, **kw)
    except (ValueError, RuntimeError) as e:
        raise HTTPException(400, str(e))


tabs: dict[str, Tab] = {}
# 标签编号（路径的散列）→ 会话编号（文件名）。打标签这类只给标签编号、会话不用先打开的接口，靠它查主人和可见范围；
# 打开过的会话、列出过的卡片都会记进来
tid_sid: dict[str, str] = {}
# 会话编号 → 上下文上限。CLI 连过一次就记下来，存成小文件；以后没连 CLI 也能照常画进度环
LIMITS_FILE = DATA / "ctx_limits.json"
try:
    limits: dict[str, int] = json.loads(LIMITS_FILE.read_text())
except (OSError, ValueError):
    limits = {}


# 会话编号 → 主人自己起的名字。只记在这个小文件里，不去改主人的 .jsonl
TITLES_FILE = DATA / "titles.json"
try:
    titles: dict[str, str] = json.loads(TITLES_FILE.read_text())
except (OSError, ValueError):
    titles = {}

# 会话编号 → 网页上给它选的账号，同样只记在小文件里
ACCOUNTS_FILE = DATA / "session_accounts.json"
try:
    accounts: dict[str, str] = json.loads(ACCOUNTS_FILE.read_text())
except (OSError, ValueError):
    accounts = {}

# 会话编号 → 网页上给它选的权限模式。用户的选择不能只放在内存里：会话没人看一阵就被释放，
# 服务器也会重启，重新打开时要照原样恢复，不能悄悄变回默认
MODES_FILE = DATA / "session_modes.json"
try:
    modes: dict[str, str] = json.loads(MODES_FILE.read_text())
except (OSError, ValueError):
    modes = {}

# 会话编号 → 这个会话定下的思考强度 {effort, t, on}（见 Tab.sync_effort）。和权限模式一样是用户的选择，存下来，
# 释放、重启后照原样恢复；没定过的不在里面
EFFORTS_FILE = DATA / "session_efforts.json"
try:
    efforts: dict[str, dict] = json.loads(EFFORTS_FILE.read_text())
    # 旧数据只存了档位：当成文件最后一次写入时定的、当时就用上了。只会比实际晚，
    # 所以比它早的回复不会被拿来改掉用户选的那档
    _t = EFFORTS_FILE.stat().st_mtime
    efforts = {k: v if isinstance(v, dict) else {"effort": v, "t": _t, "on": _t} for k, v in efforts.items()}
except (OSError, ValueError):
    efforts = {}

# 标签编号 → 明确的会话选择 {account, model, t}。账号与模型同一文件恢复，不保留另一家隐藏的模型偏好。
# 老数据没有 account 或模型为空时，首次解析结合运行事实与记录初始化一次；以后默认配置变化不影响它。
MODELS_FILE = DATA / "session_models.json"
try:
    chosen_models: dict[str, dict] = json.loads(MODELS_FILE.read_text())
except (OSError, ValueError):
    chosen_models = {}
# 新格式把账号和模型作为一个选择持久化，崩溃时不拼接两个文件的不同代次。
accounts.update({tid: r['account'] for tid, r in chosen_models.items() if r.get('account')})

# 全局设置：所有设备共用一份（网页设置里的「全局设置」那组），改了推给所有打开着的页面。
# defaultAccount：新会话、以及没选过号的会话用哪个号——某个别名，或 auto（额度最宽裕的）；没设就用启动参数 --account
SETTINGS_FILE = DATA / "settings.json"
try:
    settings: dict = json.loads(SETTINGS_FILE.read_text())
except (OSError, ValueError):
    settings = {}

# 待发的话：会话编号 → [{id, text, ts}]。输入框旁的「+」只存不发，点发送时和输入框里的话一起作为同一条消息发出
STAGED_FILE = DATA / "staged.json"
try:
    staged: dict[str, list[dict]] = json.loads(STAGED_FILE.read_text())
except (OSError, ValueError):
    staged = {}


def save_staged():
    diskq.rewrite(STAGED_FILE, json.dumps(staged, ensure_ascii=False))


# 会话编号 → 打的标签（可以有好几个），也只记在小文件里。标签列表就是这里出现过的全部标签
TAGS_FILE = DATA / "session_tags.json"
try:
    tags: dict[str, list[str]] = json.loads(TAGS_FILE.read_text())
except (OSError, ValueError):
    tags = {}


# 额度记录：按时间先后的一串 {ts, account, source, type, utilization, status, resetsAt}。
# 现在只有 CLI 推来的限额事件（source=event）；以后手动查询的结果也记在这里，所有设备看到的是同一份
QUOTA_FILE = DATA / "quota_log.json"
QUOTA_KEEP = 2000   # 只留最近这么多条
try:
    quota_log: list[dict] = json.loads(QUOTA_FILE.read_text())
except (OSError, ValueError):
    quota_log = []


def record_limit(account: str, info):
    """记下一条限额事件（SDK 的 RateLimitInfo）。"""
    quota_log.append({"ts": time.time(), "account": account, "source": "event",
                      "type": info.rate_limit_type, "utilization": info.utilization,
                      "status": info.status, "resetsAt": info.resets_at})
    del quota_log[:-QUOTA_KEEP]
    # 驱动收到限额事件就在事件循环里调这里：两份文件都交给写盘线程（卡顿记录里这一处有几十次）
    diskq.rewrite(QUOTA_FILE, json.dumps(quota_log, ensure_ascii=False))
    if info.rate_limit_type and info.utilization is not None:   # 额度历史：和状态栏、/usage 同一种格式
        rec = {"ts": quota_log[-1]["ts"], "account": account, "source": "event", "status": info.status,
               info.rate_limit_type: {"used_percentage": info.utilization * 100, "resets_at": info.resets_at}}
        diskq.append(DATA / "quota_history.jsonl", json.dumps(rec, ensure_ascii=False) + "\n")


# 标签名 → 主人给它挑的颜色（前端色板里的第几种）。没挑过的前端按名字自动配色
TAG_COLORS_FILE = DATA / "tag_colors.json"
try:
    tag_colors: dict[str, int] = json.loads(TAG_COLORS_FILE.read_text())
except (OSError, ValueError):
    tag_colors = {}

# 思考跳数：会话编号 → {回复编号 → [每一串连续思考进度事件的条数]}。思考进度是 CLI 实时吐出来的，
# 会话记录里不存，所以只有网页对话收得到；数法和观察台一样（见 chat.Driver._count_think）。
# 一行一条追加进小文件，启动时读回来
THINK_FILE = DATA / "thinking_runs.jsonl"
think: defaultdict[str, dict[str, list[int]]] = defaultdict(dict)
think_ver: Counter = Counter()   # 每个会话记过几回：变了才值得推一次
with contextlib.suppress(OSError):
    for line in THINK_FILE.open():
        with contextlib.suppress(ValueError, KeyError, TypeError):
            r = json.loads(line)
            think[r["session"]].setdefault(r["mid"], []).extend(r["runs"])


LAP_FILE = DATA / "turn_timing.jsonl"   # 每一轮各步的时刻，一轮一行（见 chat.Driver.lap_mark）


def record_lap(d, rec: dict):
    """驱动交来的一轮各步的时刻（chat.Driver._lap_close），追加进 LAP_FILE。以后排查「哪一段慢」时按数字排先后，不靠印象。"""
    diskq.append(LAP_FILE, json.dumps(rec, ensure_ascii=False) + "\n")


def record_lap_marks(sid: str, account: str | None, marks: list, end: str):
    """没交到驱动手上的一轮（核对额度时被拦下、出错）：只有查看器这边的几步，照驱动的格式记一行。"""
    if not marks:
        return
    t0 = min(t for _, t in marks)
    record_lap(None, {"t": round(t0, 3), "sid": sid, "account": account, "end": end, "from": "web",
                      "steps": {n: round(t - t0, 3) for n, t in sorted(marks, key=lambda x: x[1])}, "nReqs": 0, "reqs": []})


def record_think(session: str, mid: str, runs: list[int]):
    """记下这次请求（回复编号）前面的几串思考进度。"""
    think[session].setdefault(mid, []).extend(runs)
    think_ver[session] += 1
    diskq.append(THINK_FILE, json.dumps({"ts": time.time(), "session": session, "mid": mid, "runs": runs}) + "\n")


def clean_tags(names: list[str]) -> list[str]:
    """去掉首尾空白、空的和重复的，每个最长 24 个字，最多 20 个，顺序按主人给的。"""
    out = []
    for n in names:
        n = str(n).strip()[:24]
        if n and n not in out:
            out.append(n)
    return out[:20]


def remember_tags(tid: str, names: list[str]) -> list[str]:
    names = clean_tags(names)
    if names:
        tags[tid] = names
    else:
        tags.pop(tid, None)
    diskq.rewrite(TAGS_FILE, json.dumps(tags, ensure_ascii=False))
    if (sid := tid_sid.get(tid)) and (owner := users.owner_of(sid)):   # 侧边栏卡片上的标签跟上（side_feed_tick）
        side_touched.add(owner)
    return names


def remember_limit(tid: str, value: int | None):
    if not value or limits.get(tid) == value:
        return
    limits[tid] = value
    diskq.rewrite(LIMITS_FILE, json.dumps(limits))   # 推送时 brief 里会调到这里，不能在事件循环里等磁盘
def save_titles():
    diskq.rewrite(TITLES_FILE, json.dumps(titles, ensure_ascii=False))   # 写不进去由写盘线程在服务输出里说


def said_in(tab: Tab, text: str, at: float) -> bool:
    """at 以后这句话进了记录没有（Session.landed，按原话认）。"""
    t = stamp(tab.session.landed.get(text.strip()))   # 记的时候去掉了首尾空白（Session.note_landed）
    return t is not None and t >= at - 1


# 额度恢复后自动继续（按会话开关，默认关）：网页对话因为额度停下（CLI 自己报到达限额，或者查看器的
# 预测拦截仿照官方写的那一行），到了额度恢复的时刻，替打开开关的人发一句「继续」。花的是会话归属用户的额度，和自己发话一样记账，
# 所以由用户自己打开。标签编号 → {by 谁打开的（替谁发话）, path 会话文件, due 打算什么时候发（停下以后才定）, why 到点了还发不出去的原因,
# done 已经接过的那一行到达限额的时间（同一行不接第二次）, sent 上次自动发话的时刻}。在这里面就是开着；开关是用户的选择，存成小文件
AUTO_GO_FILE = DATA / "auto_continue.json"
try:
    auto_go: dict[str, dict] = json.loads(AUTO_GO_FILE.read_text())
except (OSError, ValueError):
    auto_go = {}
# 原文里写着到了限额的报错：上游报的已经由 session 记上 limit，这个留给别的写法（比如 GPT 号被网络闸门拦下时 CLI 记的「… limit reached ∙ resets …」）
LIMIT_TEXT = re.compile(r"hit your .*limit|limit reached", re.I)


def limit_stop(tab: Tab) -> dict | None:
    """这个会话的网页对话是不是因为额度停着：是就返回到达限额的那一条（text、ts），不是返回 None。
    从末尾往前找第一条算数的：之后又有人说话、Claude 又回了、后台任务又来了通知，就是已经接着动过了。"""
    d = tab.driver
    if d and d.running:
        return None
    for it in reversed(tab.session.items):
        k = it.get("kind")
        if k == "limit" or (k == "error" and (it.get("limit") or LIMIT_TEXT.search(it.get("text") or ""))):
            return it
        if k in ("user", "command", "text", "tool", "result", "task", "subreport", "relay", "error"):
            return None
    return None


def auto_go_state(tab: Tab) -> dict | None:
    """给前端：开关开没开、是不是因为额度停着、打算几点发、到点了为什么还没发。都不沾边就是 None（不显示那一行）。"""
    rec, line = auto_go.get(tab.id) or {}, limit_stop(tab)
    if not rec and not line:
        return None
    # 停着的这一行已经替人发过「继续」（记录里还没出现那句话，或者 CLI 没起来、错误另有一行写着）：写明几点发的
    sent = rec.get("sent") if line and line.get("ts") == rec.get("done") else None
    return {"on": bool(rec), "stop": bool(line), "due": rec.get("due"), "why": rec.get("why") or "", "sent": sent}


def sub_interim(sid: str) -> str:
    """子会话开出来时定的名字，还没写进记录的那段时间（naming.assign 记成待写，等它停下才写）先拿它显示：
    分叉把父会话的名字记录也复制过去了，不这样的话这段时间侧边栏、标签页上父子同名。不是子会话、已经写进去了是空字符串。
    开出来还没停下就升级成顶层的（ccsub up），待写的还是开出来时定的那个名字（by 是 subsession），照旧显示。"""
    got = naming.pending().get(sid) or {}
    return got.get("name", "") if got.get("by") == "subsession" or subsessions.parent_of(sid) else ""


def remember_account(tab: Tab, account: str):
    private_call(isolation.check_account, isolation.for_sid(tab.sid), account)
    model = resolve_model(account, tab_model(tab), isolation.for_sid(tab.sid))
    tab.account = accounts[tab.id] = account
    fut = remember_model(tab, {'model': model, 't': time.time()})
    diskq.rewrite(ACCOUNTS_FILE, json.dumps(accounts))
    return fut

async def saved(fut, what: str):
    """等写盘线程把用户的选择写进文件（diskq.rewrite_wait）：存不下来要说出来，否则释放或重启后会悄悄变回去；
    等的是线程，事件循环照常跑（磁盘慢时同步写这一下卡过 7 秒）。"""
    try:
        await asyncio.wrap_future(fut)
    except OSError as e:
        raise HTTPException(500, f"{what}保存失败：{e}")


async def remember_mode(tab: Tab, mode: str):
    tab.mode = modes[tab.id] = mode
    await saved(diskq.rewrite_wait(MODES_FILE, json.dumps(modes)), "权限模式")


def remember_effort(tab: Tab, rec: dict | None):
    """rec 是 {effort 哪档, t 什么时候定的, on 从什么时候起 CLI 真的按它跑（还没有是 None）}，None 是不指定（见 Tab.sync_effort）。
    内存里当场改好；返回写盘的 Future，异步的地方交给 saved 等它，存不下来就报出来，否则会悄悄变回 CLI 自己的设置。"""
    tab.effort = rec["effort"] if rec else None
    if rec:
        efforts[tab.id] = rec
    else:
        efforts.pop(tab.id, None)
    return diskq.rewrite_wait(EFFORTS_FILE, json.dumps(efforts))


def remember_model(tab: Tab, rec: dict):
    """保存明确的会话选择，不保存等待换回另一家后恢复的隐藏偏好。"""
    rec = {**rec, 'model': resolve_model(tab.account, rec['model'], isolation.for_sid(tab.sid)), 'account': tab.account}
    tab.model = rec['model']
    chosen_models[tab.id] = rec
    fut = diskq.rewrite_wait(MODELS_FILE, json.dumps(chosen_models))
    def done(f):
        if e := f.exception():
            if tab.driver:
                tab.driver.error = f'模型保存失败：{e}'
            print(f'会话 {tab.sid} 模型保存失败：{e}', flush=True)
    fut.add_done_callback(done)
    return fut

def _add_sp(a, b):
    return b if a is None else users.add_spending(a, b)


def spend_fields(path: Path, since: float | None = None, snap: calls.Snapshot | None = None) -> dict:
    """会话标题前的总消耗：spent 全部、spentPaid 用户付的金额（含远端已结算的展示），spentBlue 由预定付掉的（见 users.spending），
    前端换算成点数，免费号的、照常扣钱的、预定付掉的各用各的颜色写。since、snap 见 users.spending。"""
    return spend_view(spend_raw(path, since, snap))


def spend_view(sp: dict) -> dict:
    """users.spending 格式的结果换成卡片上那三项（spend_fields、kids_spend）"""
    return {"spent": sp["all"], "spentPaid": users.display_paid(sp), "spentBlue": sp["blue"]}


def spend_raw(path: Path, since: float | None = None, snap: calls.Snapshot | None = None) -> dict:
    """spend_fields 换算之前的那份（users.spending 的格式），连同从它派出去的工作流任务；kids_spend 要几份先加在一起再换算"""
    s = str(path)
    api = s.startswith("api-session/")
    sp = users._sum_rows(users.api_rows(path.stem, since)) if api else users.spending(path, since, snap)
    # 从这个会话派出去的工作流任务（ccagent、ccrun、包装 SDK）也算进来：子代理是它的工具，花的钱该显示在它头上。
    # 只加在展示上，账本照旧按各自的会话记一次；任务会话本身不出现在会话列表里，不会被算两遍。
    # 上一级目录名按字符串取（同 Path(path).parent.name）：全部会话每张卡片都走这里，不为它另造一个路径对象
    if not api and os.path.basename(os.path.dirname(s)) != "subagents":
        if (kids := kids_spending(Path(path), since, snap)) is not None:
            sp = users.add_spending(sp, kids)
    return sp


# 发起会话（记录路径与运行身份）→ (依据, (早就停下的任务的花费合计或 None, 其中找不到记录的任务))，见 kids_spending
_kids_spent: dict[tuple, tuple[tuple, tuple]] = {}


def kids_spending(path: Path, since: float | None, snap: calls.Snapshot | None) -> dict | None:
    """从这个会话派出去的工作流任务的花费合计（users.spending 的格式），没有任务或一个都找不到是 None。
    派得多的会话（一个人名下两千多个任务）每张卡片都要逐个任务算，不给清点时每个任务都要跨用户问文件大小，
    分身药丸、总览都卡在这里。
    早就停下的任务（调用记录里最后一次调用早于 users.SETTLE，token 数早已写全，同号主收入 users._taken 的规矩）记录不会再变，
    它们的合计按发起会话缓存：依据是哪些任务、各自记下的调用条数、分给预定或记下特惠免了几成的次数、回环看到的调用的版本、
    调用索引的代次和开始记调用的时刻、自动特惠和平台实扣的版本，都没变就沿用。还在跑、刚停下、找不到记录的照旧每次逐个算。
    只缓存全部时间的；给了 since（最近 N 分钟）照旧逐个算。合计先加停下的、再加其余的，和以前逐个加的先后不同，只差浮点末位，只用于展示"""
    from ledger import api_usage
    kids = workflows.runs_of(path.stem)
    if not kids:
        return None
    sp = None

    def add(kid):
        nonlocal sp
        if p := calls.find_in(snap, kid):
            one = users.spending(p, since, snap)
            sp = one if sp is None else users.add_spending(sp, one)
            return True
        return False
    if since is not None:
        for kid in kids:
            add(kid)
        return sp
    idx, now = api_calls.INDEX, time.time()
    quiet = [k for k in kids if idx.last.get(k, 0.0) < now - users.SETTLE]
    key = (tuple(quiet), sum(idx.count(k) for k in quiet), sum(reserve.settled_n.get(k, 0) for k in quiet),
           api_usage.version_total(quiet), idx.gen, idx.start, reserve.promo_version(), platform_costs.version())
    identity = (str(path), getattr(path, "run_as", None))
    hit = _kids_spent.get(identity)
    if hit and hit[0] == key:
        sp, missing = hit[1]
    else:
        missing = tuple(k for k in quiet if not add(k))
        _kids_spent[identity] = (key, (sp, missing))
    done = set(quiet)
    # 还没停稳的任务每次都找（记录可能刚写下）。停稳了还找不到记录的（missing，多是失败、中断时没写出记录的）不再每次重找：
    # 找不到时 calls.find 要把整个环境重列一遍，父会话名下有几个这样的任务时，标签页每 30 秒重算一次花费
    # 就要重列几遍，主进程吃不消。它以后真有了记录，必然先有新调用，key 里的调用数跟着变，整份重算时照样重找
    for kid in [k for k in kids if k not in done]:
        add(kid)
    return sp
