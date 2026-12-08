"""会话之间的接口：分身和子会话、群聊、侧边栏分组，以及它们的后台（2026-11 从 server.py 拆出）"""
import asyncio
import json
import math
import re
import threading
import time
import traceback
from pathlib import Path
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from core.session import last_uuid
from core import runtime, calls, hostfs, rates
from private import isolation
from remote import devices, sshgw, workdev
from convo import naming, heat
from family import subsessions, groupchat, groups
from tools import review_board, workflows
from ledger import users, reserve
from core.instance import API, base_account, WEEK_ONLY, five_in_week, RELAY, account_family, api_models, model_family, expired, relay_model
from ledger.users import Who
from accounts.routes import NO_ACCOUNT, default_account, drv_model, lane_of_text, limit_line, may_switch, recheck_tick, switched_n, web_ranked
from convo.routes import Birth, NewSession, Say, bg_lost, last_custom_title, say_in, speak, switch_target
from core.files import project_roots, side_touched, tab_id
from core.push import WatchRound, WatchState, births, busy_sid, open_tab_async, send, subs, watch_step
from core.quota import estimate_tables, estimated, lane_of, lane_out, quota
from core.routes import tag_session
from core.runtime import EFFORTS, WATCH_SLOW_SECS, config, hooks
from core.side import card_of, family_of, heat_of, read_title, recent_snapshot, report_seen, side_heat, side_heat_pre, side_root, side_rows, side_state_of, tab_heat
from core.tabs import Tab, accounts, clean_tags, remember_account, run_model, launch_model, tab_model, said_in, sub_interim, tabs, tags, tid_sid, titles
from core.web import Json, check_alive, check_paid, check_see, full_only, hidden_from, seen_tab, used_tab, who

router = APIRouter()   # server.py 在原来这批接口的位置 include_router，注册顺序和拆之前一样


@watch_step("拦下后复核")
async def watch_recheck(r: WatchRound, st: WatchState):
    if not config.readonly:   # 按估计拦下的先复核（recheck_tick），分身组额度用完一起停、组长切号发通知（group_tick）
        t0 = time.monotonic()
        try:
            await recheck_tick()
            if group_pending:
                await group_tick()
        except Exception as e:
            print(f"拦下后复核、分身组联动那一圈出错：{type(e).__name__}: {e}\n{traceback.format_exc()}", flush=True)
        r.lap("拦下后复核", t0)


@watch_step("子会话汇报")
async def watch_subs(r: WatchRound, st: WatchState):
    # 子会话的汇报发回父会话（见 sub_tick）：每个父会话都要拉起 CLI、核对额度，以前串在推送循环里，
    # 重启后一圈能占一两分钟、推送跟着停；和续上一样另开任务跑，上一圈没完不开新的
    if (not config.readonly and r.now - st.at > SUB_GAP and not (st.job and not st.job.done())
            and subsessions.due_parents()):
        st.at = r.now
        st.job = asyncio.create_task(sub_tick_safe())


class ArchivedBody(BaseModel):
    archived: bool   # True 归档，False 取消归档


class DeletedBody(BaseModel):
    deleted: bool   # 改名以前的接口：True 归档，False 取消归档


def archive_family(me: Who, sid: str, on: bool) -> list[str]:
    """归档（on）或取消归档一个会话，它的分身、子会话跟着一起；返回动到的会话编号（自己在最前）。
    网页（/api/sessions/{tid}/archived）和会话里的 ccgroup archive、unarchive 都走这里，同一套规矩：
    归档要是会话归属的用户或查看器账号（users.archive_why），取消归档看得到就行；这一家子里有在跑的不让归档，说清是哪几个
    （归档了就没人看得到它在干什么）。归档后这一家子开着的标签页收掉空闲的 CLI，推一条 archived 让各设备上的标签页关掉。"""
    check_see(me, sid)
    fam = family_of(sid)
    if not on:
        hit = [s for s in fam if users.is_archived(s)]
        users.set_archived(me, hit, False)
        return hit
    if why := users.archive_why(me, sid):
        raise HTTPException(403, why)
    if live := [s for s in fam if busy_sid(s)]:
        if live == [sid]:
            raise HTTPException(409, "Claude 正在运行，请在本轮结束后归档")
        names = "、".join(f"「{sub_title(s) or s[:8]}」" for s in live)
        raise HTTPException(409, f"这个会话和它的分身、子会话里，{names}正在运行，请等它们停下后再归档")
    users.set_archived(me, fam, True)
    for s in fam:
        why = users.archived_why(s)
        for t, tab in [(t, tab) for t, tab in list(tabs.items()) if tab.sid == s]:
            tab.drop_driver()
            for queue in subs.pop(t, ()):
                # 旧页面认的是 deleted，一起带上：刷新以前也能当场关掉
                send(queue, json.dumps({"id": t, "archived": why, "deleted": why}, ensure_ascii=False))
    return fam


def archive_tids(sids: list[str]) -> list[str]:
    """这几个会话的标签页编号（开着的标签页，和侧边栏卡片那条路径的），前端照它把侧边栏的行、开着的标签页一起拿掉。"""
    out = {t for t, tab in list(tabs.items()) if tab.sid in sids}
    for s in sids:
        if path := calls.find(s):
            out.add(tab_id(path))
    return sorted(out)


def tid_to_sid(tid: str) -> str:
    """按标签编号找会话编号：取消归档时会话没打开，靠列出卡片时记下的 tid_sid。"""
    if not re.fullmatch(r"[0-9a-f]{10}", tid):
        raise HTTPException(400, f"会话编号无效：{tid}")
    sid = tabs[tid].sid if tid in tabs else tid_sid.get(tid)
    if not sid:
        raise HTTPException(404, "服务器已重启，尚未载入该会话：请刷新全部会话后重试")
    return sid


@router.post("/api/sessions/{tid}/archived")
def set_archived(tid: str, body: ArchivedBody, me: Who = Depends(who)):
    """归档或取消归档会话（会话菜单里归档，全部会话最下面的「已归档」里取消）。只在查看器里记一笔（users.archived），
    会话文件不动，所以只读模式也能做。分身、子会话跟着一起（archive_family）。
    返回动到的会话的标签页编号（ids）和个数，前端照它拿掉侧边栏的行、关掉开着的标签页。"""
    fam = archive_family(me, tid_to_sid(tid), body.archived)
    return {"id": tid, "archived": body.archived, "ids": archive_tids(fam), "count": len(fam)}


@router.post("/api/sessions/{tid}/deleted")
def set_deleted(tid: str, body: DeletedBody, me: Who = Depends(who)):
    """改名以前的接口，刷新以前的旧页面还会调：照归档、取消归档做，回的还是旧的样子。"""
    archive_family(me, tid_to_sid(tid), body.deleted)
    return {"id": tid, "deleted": body.deleted}


async def say_confirm(tab: Tab, text: str, at: float, limit: float) -> bool:
    """最多等 limit 秒，看交出去的这句进没进记录（传话要当场回话，见 relay）。"""
    end = time.monotonic() + limit
    while True:
        await asyncio.to_thread(tab.session.poll)
        if said_in(tab, text, at):
            return True
        if time.monotonic() + 0.5 > end:
            return False
        await asyncio.sleep(0.5)


# 分身组（subsessions.group_of）：组里有一个确认用完了，同组同号还在跑的一起拦下（下一次要发请求时停，同预测拦截），
# 组长（父会话）这一轮停下以后照普通会话的规矩切号（本来闲着就当场），切完发一条换号通知（subsessions.compose_limit），
# 停下的那几个分身的汇报并进去，不再分两条发。分身、子会话任何时候都不自动切号（may_switch）；
# 组长自己挂在别的会话下面（从头开的子会话带着分身）时也不换，组里停下的各自照常汇报（group_tick）。
# 组长 → {account 用完的号, head 到达限额那一行, t, stopped 被停下的会话, to 已经换到的号（通知没发出去、重试时用）, retry, why}，只在内存里：
# 重启后没发的通知就丢了，停下的分身照旧按汇报（附接手说明）报回去
group_pending: dict[str, dict] = {}


def live_driver(sid: str):
    """这个会话还活着的驱动，没有是 None。"""
    from convo import chat
    return next((x for x in list(chat.LIVE) if x.session_id == sid and x.alive), None)


def group_event(d: runtime.Driver):
    """d 确认额度用完了：它在分身组里（组里不止它一个）就记进 group_pending，把同组、同一个号上还在跑的都拦下；
    不在组里什么都不做，照普通会话的规矩（switch_tick）。组按号分：父会话换过号以后，旧号上的分身用完只停旧号上的。"""
    tab = next((t for t in list(tabs.values()) if t.driver is d), None)
    sid = tab.sid if tab else d.session_id
    root, members = subsessions.group_of(sid)
    if len(members) < 2:
        return
    acc, head = base_account(d.account), limit_line(d.blocked)
    lane = lane_of_text(head)   # 只是某个模型单独的那份用完了（Fable 那一栏）：组里用别的模型的照常跑，只停用这个模型的
    g = group_pending.get(root)
    if not g:
        g = group_pending[root] = {"account": acc, "head": head, "t": time.time(), "stopped": set(), "lane": lane}
        print(f"分身组 {root}：{sid}（{acc}）额度用完，同组同号还在跑的一起停，组长停下后切号、发换号通知", flush=True)
    g["stopped"].add(sid)
    d.switch_tried = True   # 切号归 group_tick
    why = f"{head}（额度已用完，后续请求不再发送）"   # AI 看得到，同 limit_block 不提查看器和号
    for m in members:
        md = live_driver(m)
        if m == sid or not md or base_account(md.account) != acc or (g.get("lane") and lane_of(drv_model(md)) != g["lane"]):
            continue
        if md.blocked:   # 已经被拦着（多半也在复核）：号确认用完了，不用再复核
            md.recheck, md.used_up, md.switch_tried = None, True, True
            g["stopped"].add(m)
        elif md.running:
            md.block(why, "group", hold=True)
            md.used_up, md.switch_tried = True, True
            g["stopped"].add(m)


hooks.group_event = group_event   # 登记给下层（runtime.hooks）：accounts 的 used_up 确认用完时整组一起停


async def group_tick():
    """后台循环每圈调：组里停下的都停稳了、组长闲着，组长还在用完的号上就切号（照普通会话的规矩：挑得出过得去的号就换），
    再以组长归属的用户的名义发换号通知（攒着的汇报一起并进去）。发不出去（挑不出号、额度还没恢复）隔 RETRY_SECS 再试，每次按那一刻的情况重写。"""
    for root, g in list(group_pending.items()):
        if g.get("retry", 0) > time.time():
            continue
        if any(sub_state(k) in ("starting", "running") for k in g["stopped"] if k != root):
            continue
        owner = users.owner_of(root)
        if users.MULTI and not owner:
            print(f"分身组 {root} 的组长没有主人，换号通知不发了", flush=True)
            group_pending.pop(root, None)
            continue
        tab = next((t for t in list(tabs.values()) if t.sid == root), None)
        if not tab:
            path = await asyncio.to_thread(calls.find, root)
            if not path:
                print(f"分身组 {root} 的组长记录找不到了，换号通知不发了", flush=True)
                group_pending.pop(root, None)
                continue
            tab = await open_tab_async(path, False)
        if (tab.driver and tab.driver.running) or tab.prep or tab.speak_lock.locked() or tab.say_lock.locked():
            continue
        me = Who(owner, owner in users.ADMINS) if users.MULTI else users.MASTER
        to, why_not = (g["to"] if g.get("to") == tab.account else None), ""
        # 组长要换号、还挂着后台任务的，先等它们跑完（见 bg_lost 上面的说明）；不用换号的（组长不在用完的号上、换不了）照常当场发通知
        ld = tab.driver
        # 组长在用完的号上：只是某个模型单独的那份用完了（g 的 lane）时，组长用的也得是这个模型才算，用别的模型的不用换号
        on_hit = base_account(tab.account) == g["account"] and (
            not g.get("lane") or lane_of(tab_model(tab)) == g["lane"])
        if (not to and on_hit and ld and ld.alive and ld.waiting_bg()
                and may_switch(root) and not users.use_why(me, root)):
            continue
        if not to and on_hit and subsessions.parent_of(root):
            # 组长是从头开的子会话：子会话不自动换号（may_switch），它自己也在用完的号上，换号通知发不进去；
            # 不再攒着，组里停下的照各自的汇报报回去（sub_tick）：组长的马上报回它的父会话（附额度用完的说明），
            # 分身的报给组长，等组长能用了再收。不然组长的汇报一直压在 group_pending 里，父会话不知道它停了
            group_pending.pop(root, None)
            print(f"分身组 {root}：组长是子会话、不自动换号，不发换号通知，停下的各自照常汇报", flush=True)
            continue
        if not to and on_hit:
            # 走到这里组长一定是顶层会话（组长是子会话的上面已经跳过），一律换号（may_switch，没有开关）
            if why := users.use_why(me, root):
                why_not = f"没有换号（{why}）"
            else:
                to = await asyncio.to_thread(lambda: switch_target(
                    me, users.paid_ok(me, root), "private" if isolation.for_sid(root) else None,
                    tab.account, tab.session.path, owner, tab_model(tab), 4000, 0, tab.call_accounts()))   # 通知大约几 K
                if to:
                    old = tab.account
                    g["lost"] = bg_lost(tab.driver)   # 挂满 BG_MAX_SECS 不再等的，收掉 CLI 时跟着没了；记在 g 里，通知重发时照样写上
                    remember_account(tab, to)
                    tab.drop_driver(keep_wakes=True)
                    tab.switched = {"from": old, "to": to, "n": next(switched_n), "t": time.time()}
                    g["to"] = to
                    print(f"分身组 {root}：组长从 {old} 切到 {to}", flush=True)
                else:
                    why_not = "没有能换的号"
        kids = [k for k in sorted(g["stopped"]) if k != root]
        kids += [k for k in subsessions.due_parents().get(root, []) if k not in kids]   # 攒着的汇报一起并进来
        text = await asyncio.to_thread(subsessions.compose_limit, g["account"], g["head"], to, why_not, root, kids,
                                       root in g["stopped"], g.get("lost"))
        upto = time.time()
        try:
            await speak(tab, me, text, switch=False, watch="report", ctx={"kids": kids})
        except HTTPException as e:
            if g.get("why") != e.detail:
                print(f"分身组 {root} 的换号通知发不出去：{e.detail}（{subsessions.RETRY_SECS} 秒后再试）", flush=True)
            g["retry"], g["why"] = time.time() + subsessions.RETRY_SECS, e.detail
            continue
        subsessions.reported(kids, root, upto)
        report_seen(kids, upto)
        group_pending.pop(root, None)
        print(f"分身组 {root} 的换号通知发了（{g['account']} → {to or '没换'}，并进 {len(kids)} 个汇报）", flush=True)


HANDOFF_WAIT = 30   # 插话分身：请求打断以后最多等这么久这一轮停下


@router.post("/api/tabs/{tid}/handoff", dependencies=[Depends(full_only)])
async def handoff(tid: str, body: Say, me: Who = Depends(who)):
    """输入框旁「分身接着干活，先回答这句」（参考桌面版的 hand_off_to_session）：Claude 正在干活时用户插话，
    停下这一轮，从停下的地方分身接着把活做完，这句话连同交接说明交给本体回答（say_in 的 lead）。
    分叉点钉在打断后记录里的最后一条（session.last_uuid → resume_session_at），之后发给本体的话进不了分身，所以不用等分身建好就能发。
    能不能分身的检查都在打断之前做完：不然打断了却分不出去，手上的活就白停了。这一轮刚好已经停下，就照常发（回复里 handoff 是 false）。"""
    tab = used_tab(tid, me)
    if not ((d := tab.driver) and d.running):
        return {**await say_in(tid, body, me), "handoff": False}
    owner = users.owner_of(tab.sid)
    try:
        if not owner:
            raise subsessions.Bad("这个会话没有主人，不能分身")
        if subsessions.broken:
            raise subsessions.Bad(subsessions.broken)
        if not runtime.sub_loop:
            raise subsessions.Bad("查看器还没准备好，暂时不能分身，过一会儿再试")
        subsessions.check_room(tab.sid)
        subsessions.check_depth(tab.sid, user=True)   # 最多到孙会话，说给点按钮的用户看
        await child_check(tab, owner, True)
    except subsessions.Bad as e:
        raise HTTPException(409, f"{e}；手上的活没停，这句话没发") from None
    try:
        await d.interrupt()
    except Exception as e:   # 同 interrupt：SDK 等满 60 秒没等到回应
        raise HTTPException(504, f"Claude Code 未响应中断请求（{type(e).__name__}: {e}），这句话没发") from None
    for _ in range(HANDOFF_WAIT * 10):
        if not d.running:
            break
        await asyncio.sleep(0.1)
    else:
        raise HTTPException(504, f"已经请求中断，等了 {HANDOFF_WAIT} 秒这一轮还没停下，这句话没发；停下以后可以直接发")
    late = "手上这一轮已经停下，但没能分身：{}。这句话没发，可以直接再发，或者让 Claude 接着做"
    try:
        at = await asyncio.to_thread(last_uuid, tab.session.path)
    except OSError as e:
        raise HTTPException(500, late.format(f"会话记录读不出来（{e}）")) from None
    if not at:
        raise HTTPException(500, late.format("会话记录里找不到分叉点"))
    try:
        child = await spawn_child(tab.sid, owner, subsessions.HANDOFF_BRIEF, True, subsessions.HANDOFF_NAME, at)
    except subsessions.Bad as e:
        raise HTTPException(409, late.format(e)) from None
    lead = subsessions.handoff_note(subsessions.HANDOFF_NAME, child)
    return {**await say_in(tid, body, me, lead), "handoff": True}


# ---------- 子会话（subsessions.py） ----------

SUB_GAP = 2   # 后台循环每隔这么多秒看一次有没有子会话的汇报要发回父会话（sub_tick）
def install_subsessions(loop: asyncio.AbstractEventLoop):
    """对话模式起来时调：ccsub 从人设卡接口的线程里来，开子会话、传话要交回这个事件循环（sub_spawn、sub_relay）。"""
    from convo import chat
    runtime.sub_loop = loop
    subsessions.CLIENT = chat.SUB_CLIENT
    subsessions.spawn, subsessions.state_of, subsessions.title_of = sub_spawn, sub_state, sub_title
    subsessions.relay, subsessions.warmth_of, subsessions.quota_of = sub_relay, sub_warmth, sub_quota
    subsessions.move_target = move_target
    subsessions.accounts_of = sub_accounts
    subsessions.native_of = native_auto
    subsessions.archived_of = users.is_archived
    subsessions.reports_watching = reports_watching
    groupchat.title_of, groupchat.find, groupchat.parent_of = sub_title, calls.find, subsessions.parent_of
    groupchat.kids, groupchat.CLIENT = subsessions.kids_map, chat.QUN_CLIENT


def sub_state(sid: str) -> str:
    """子会话此刻在干什么：starting 还在建，failed 没建成，running 在跑（含还挂着的后台任务），idle 停着（CLI 还连着），
    gone CLI 已经收掉了（发话会续接）。ccsub ls 从线程里问，只读内存里的几张表。"""
    from convo import chat
    if b := births.get(f"birth-{sid}"):
        if b.error:
            return "failed"
        if not b.born:
            return "starting"
    d = next((x for x in list(chat.LIVE) if x.session_id == sid and x.alive), None)
    if not d:
        return "gone"
    return "running" if d.running or d.waiting_bg() else "idle"


def reports_watching(parent: str) -> dict[str, int]:
    """ccsub 状态：父会话这边已经交给 CLI、还在核对有没有进记录的汇报（convo.routes.say_watch 里 what 是 report 的）→ {子会话编号: 第几次交}。
    从人设卡接口的线程里问；say_watch 在事件循环里改，list() 在一次 C 调用里拷完值、中途不让出，拷到的是某一刻的整份。"""
    from convo import routes as convo_routes
    out: dict[str, int] = {}
    for r in list(convo_routes.say_watch.values()):
        if r.get("sid") == parent and r.get("what") == "report":
            for k in (r.get("ctx") or {}).get("kids") or []:
                out[k] = max(out.get(k, 0), int(r.get("tries") or 1))
    return out


def sub_title(sid: str) -> str:
    """会话现在的名字（汇报、ccsub ls、传话里好认）：子会话还没写进记录的名字、用户起的、记录里的。
    标签页收掉了就读记录里最近的 custom-title（以前这时返回空，CLI 收掉的分身在 ls 和汇报里都退回了任务说明开头）；
    记录也找不到才是空的，那边改用任务说明开头。读记录出错往外抛，由 subsessions._name 退回任务说明。"""
    if name := sub_interim(sid):
        return name
    tab = next((t for t in list(tabs.values()) if t.sid == sid), None)
    if tab:
        return titles.get(tab.id) or tab.session.info.get("title") or ""
    path = calls.find_in(users.shared_snapshot(), sid)   # 在几秒内共用的那趟清点里找（users.shared_snapshot，最多晚 SNAP_TTL 秒）：calls.find 没找到就把整个环境三万多个文件重列一遍、结果不记，没有记录的会话每问一次列一次，8778 上占过一半全局锁
    return last_custom_title(path) if path else ""


def sub_spawn(parent: str, owner: str, brief: str, fork: bool, name: str, model: str | None = None,
              effort: str | None = None, pick: str | None = None) -> str:
    """ccsub new（人设卡接口的线程里）：交给事件循环去建（spawn_child），等它登记好、交给 Birth，最多 30 秒。
    pick 是 --account 指定的号（只给子会话，见 chosen_account）。"""
    if not runtime.sub_loop:
        raise subsessions.Bad("查看器还没准备好，暂时不能分身或开子会话，过一会儿再试")
    fut = asyncio.run_coroutine_threadsafe(spawn_child(parent, owner, brief, fork, name, model=model, effort=effort, pick=pick),
                                           runtime.sub_loop)
    try:
        return fut.result(30)
    except TimeoutError:
        fut.cancel()
        raise subsessions.Bad("查看器现在太忙，30 秒内没来得及把新会话开出来。它可能过一会儿自己出现：等一两分钟用 ccsub ls 看看，还没有就再开一次") from None


async def child_check(tab: Tab, owner: str, fork: bool) -> str:
    """分身、开子会话之前当场做得完的检查（spawn_child 和插话分身 handoff 共用），不成立抛 subsessions.Bad；返回父会话的工作目录。"""
    if isolation.for_sid(tab.sid):
        raise subsessions.Bad("独立环境的会话不能分身、开子会话")
    # Amazon Quick 的号不能分身：quickproxy 按前文对上游会话，分身的前文和父会话一字不差，两边会接续同一个上游会话、互相串话；
    # 不带前文的子会话对不上，会另开一个，照旧放行
    if fork and account_family(tab.account) == "awsquick":
        raise subsessions.Bad(subsessions.AWS_FORK)
    cwd = await asyncio.to_thread(tab.cwd)
    if not cwd:
        raise subsessions.Bad("这个会话的记录里找不到工作目录，不能分身、开子会话")
    try:
        await asyncio.to_thread(check_paid, users.Who(owner, owner in users.ADMINS), None, tab.account)
    except HTTPException as e:
        raise subsessions.Bad(e.detail) from None
    return cwd


def parent_model(tab) -> str | None:
    """开子会话、ccsub 号 跟着父会话的模型。反重力会话的模型（Gemini 这些，acp_viewer 的模型表）不是 Claude、GPT 号的：
    跟着它挑号挑不到、也起不了，当成没点名（照网页新建会话挑号，用那个号的默认模型）。开在反重力号上的子会话不走这里（acp_viewer.native_spawn）。"""
    return None if account_family(tab.account) == "antigravity" else tab_model(tab)


def brief_text(parent: str, brief: str, fork: bool) -> str:
    """分身、子会话的第一句话：说明它是谁、从哪来、要做什么（spawn_child 和反重力的 acp_viewer.native_spawn 共用；群聊的改写在 spawn_child 里）。"""
    title = sub_title(parent) or "父会话"
    head = (f"【分身】你是从会话「{title}」分身出来的：前面的对话就是你在那边到此为止的记忆，你和那边是同一个你，只是从这里起各记各的。" if fork else
            f"【子会话】你是从会话「{title}」开出来的子会话，也是同一个你，只是不记得那边的对话，只知道下面这些。")
    return (head + "你在那边决定交给这里做的事：\n\n" + brief + "\n\n做完用几句话说清结果。你每停下一轮，最后说的话会由查看器自动转回那边；"
            "那边也可能随时来问你这段经历里的事。用户也可能点开这里直接跟你说话，那时照用户说的做。")


def child_account(me: Who, model: str | None) -> str | None:
    """不分叉的子会话用哪个号（走自动选号：它没有要复用的缓存，不必挤在父会话的号上）：
    和网页新建会话没选号时一样（default_account，这个人设成 auto 就挑此刻最宽裕的，固定了某个号就用那个号）；
    挑出来的号和要用的模型不是一家的（比如父会话用着 GPT 模型、点名要了 DeepSeek），就在那一家的号里按同一套排法挑最宽裕的。
    一个都没有是 None。要算余额，在线程里调。"""
    account = default_account(me, model=model)[0]
    family = model_family(model) if model else None
    if not family or (account and account_family(account) == family):
        return account
    ranked = web_ranked(me, users.paid_ok(me), None, family, model=model)
    return ranked[0][0] if ranked else None


def child_choices(me: Who, tab, want: str | None, family: str | None = None) -> dict:
    """ccsub 号、ccsub new --account（派活时能看号、选号，线程里调）：这个会话开子会话时能挑的号。
    范围和顺序就是自动挑号的（child_account 那一家的 web_ranked：同一家、此刻挑得到的，被封的、留给独立环境的、只给查看器账号的都不在；
    不参加自动挑号的号（instance.NO_AUTO）不会被自动挑到，但照样列着、能用 --account 指名），
    每个号的数照网页账号弹窗算（account_cells），本周用尽的单放在 out 里、按本周重置时刻排（同前端 app.js 的 sortedAccounts、acctSections）。
    返回 {family 哪一家, pick 不写 --account 时会挑的号, current 这个会话在用的号, rows 能挑的, out 本周用尽的}。"""
    pick = child_account(me, want)
    family = family or (model_family(want) if want else account_family(base_account(pick)) if pick else "claude")
    now = time.time()
    q = quota(limit=0)
    seen = json.loads(json.dumps(q["accounts"]))   # 给这个人看的那份：别人的预定算已用、自己的在 mine（同 /api/quota）
    reserve.decorate(seen, me.name, now)
    rows, out = [], []
    for a, _ in web_ranked(me, users.paid_ok(me), None, family, pick=False):
        c = account_cells(a, seen, q, now)
        (out if c["weekOut"] else rows).append(c)
    out.sort(key=lambda c: c["week_at"] or math.inf)
    native = native_list(me, want)   # 只能 --account 点名的原生反重力号（不参加自动挑号）；写了反重力模型、普通挑号挑不到时自动挑最宽裕的
    if not pick and want:
        pick = native_best(native, want)
    return {"family": family, "pick": pick, "current": tab.account, "rows": rows, "out": out, "native": native, "want": want}


def native_list(me: Who, model: str | None) -> list:
    """这个人能点名的原生反重力号（convo.acp_viewer.native_choices；没接反重力的实例是空的）。线程里调。"""
    import sys
    av = sys.modules.get("convo.acp_viewer")
    if av is None or not hasattr(av, "native_choices"):
        return []
    try:
        return av.native_choices(me, model)
    except Exception as e:   # 列不出来不能让 ccsub 号、开子会话跟着出错：照没有反重力号算，原因写进日志
        print(f"ccsub：列反重力号出错：{type(e).__name__}: {e}", flush=True)
        return []


def native_best(native: list, model: str | None) -> str | None:
    """native_list 里能用、认这个模型的第一个（已经按剩得多的排在前面），没有是 None。"""
    return next((c["name"] for c in native if not c["why_not"] and (not model or c["knows"])), None)


def native_auto(sid: str, owner: str, model: str) -> str | None:
    """ccsub new --fresh --model 写了模型、没写 --account（subsessions.handle 调，线程里）：普通挑号挑得到（Claude、GPT、API 号接这个模型）就照旧，返回 None；
    挑不到就在这个人能点名的原生反重力号里挑认这个模型、余量最多的；有号认它但都用不了，说明原因、指去 ccsub 号；
    没有号认它：gemini 开头的（看着是反重力那边的模型）说明没有号接、列出各号能用的模型；别的返回 None，照原来的路报「没有能挑的号」。"""
    me = users.Who(owner, owner in users.ADMINS)
    if child_account(me, model):
        return None
    native = native_list(me, model)
    if best := native_best(native, model):
        return best
    if known := [c for c in native if c["knows"]]:
        raise subsessions.Bad(f"--model {model}：能接这个模型的反重力号现在都用不了（" + "；".join(f"{c['name']}：{c['why_not']}" for c in known)
                              + f"），`{subsessions.CLIENT} 号 --model {model}` 看能点名的号")
    if native and model.startswith("gemini-"):   # 看着是反重力那边的模型、可没有号接：说清楚，列出各号能用的模型
        ok = [c for c in native if not c["why_not"]]
        have = "；".join(f"{c['name']}：{'、'.join(c['models']) or '还没取到模型表'}" for c in ok) if ok \
            else "；".join(f"{c['name']}：{c['why_not']}" for c in native)
        raise subsessions.Bad(f"--model {model}：你能点名的 Antigravity 号都不接这个模型（{have}），换一个模型；`{subsessions.CLIENT} 号` 看各号")
    return None


def account_cells(a: str, seen: dict, q: dict, now: float) -> dict:
    """一个号在网页账号弹窗里显示的那些数（static/js/quota.js 的 quotaCells，改一处要改两处），给 ccsub 号 用：
    value 5 小时那格写的（剩多少，本周不够时按本周砍过；窗口过了写「已重置」）、recent 近 30 分钟用掉多少（血条上红的那段）、
    reset_at 5 小时窗口几时重置、expires 号在那之前就到期的到期时刻、weekOnly 没有 5 小时限额（血条画本周）、
    weekOut 本周用尽（界面上写出来 1% 以内、窗口没过）、week_at 本周重置时刻；按余额计费、没有额度窗口的号只有 balance。"""
    b = base_account(a)
    snap, bal, exp = seen.get(b) or {}, (q.get("balances") or {}).get(b), (q.get("expires") or {}).get(b)
    has = lambda w: w if w and w.get("used_percentage") is not None else None   # noqa: E731
    sub = bool(bal) and bal.get("five") is not None   # 智谱这类订阅制的 API 号：余额那处存着 5 小时和本周的读数
    if sub:
        five = {"used_percentage": bal["five"], "resets_at": bal.get("five_reset") or 0}
        week = {"used_percentage": bal["week"], "resets_at": bal.get("week_reset") or 0} if bal.get("week") is not None else None
    else:
        week = has(snap.get("seven_day"))
        five = week if b in WEEK_ONLY else has(snap.get("five_hour"))
    c = {"name": a, "weekOut": False, "week_at": 0}
    if expired(b, now):   # 过了登记的到期时刻：读数的窗口过了也不写「已重置」，同前端 quotaCells 的 gone
        c.update(value="已到期", recent=0, expired=True)
        return c
    # 单独那份本周额度用完了的模型（Fable 那一栏，同前端号名旁的「Fable 用完」）：号照常能给别的模型用
    c["laneOut"] = [lane.title() for lane in (snap.get("lanes") or {}) if lane_out(b, lane, now, snap)[0]]
    c["laneNone"] = [lane.title() for lane in snap.get("lanesGone") or ()]   # 这个号根本没有那个模型的额度（Pro 号和 Fable）
    if not five and not week:
        if bal:
            c["balance"] = bal.get("unavailable") or (f"余额 {bal['total']:.2f} 元" if bal.get("total") is not None else "无法查询余额")
        return c
    W = reserve.rest(week, now)   # 已过重置时刻的按满的算，扣掉别人的预定（同前端 restOf）
    if week:
        passed = bool(week.get("resets_at")) and week["resets_at"] <= now
        c["weekOut"] = not passed and math.floor(W + 0.5) <= 1   # 按界面上写出来的整数判断（同前端 Math.round）
        c["week_at"] = week.get("resets_at") or 0
    if five:
        k = None if sub else 1 if b in WEEK_ONLY else five_in_week(b)
        F = reserve.rest(five, now)
        sp = reserve.split(F, W if week and k else None, snap.get("mine"), k=k or 1)
        capped = sp["total"] < F - 0.5   # 差不到半个点就不砍（同前端）
        passed5 = bool(five.get("resets_at")) and five["resets_at"] <= now
        c["value"] = "已重置" if passed5 and not capped and not five.get("hold") \
            else f"{math.floor((sp['total'] if capped else F) + 0.5)}%"
        c["recent"] = 0 if passed5 else None if five.get("recent") is None else min(five["recent"], (five.get("cap") or 100) - F)
        c["weekOnly"] = b in WEEK_ONLY
        c["reset_at"] = five["resets_at"] if not passed5 and five.get("resets_at") else None
        c["expires"] = exp if exp and c["reset_at"] and exp < c["reset_at"] else None
    return c


def chosen_account(me: Who, tab, want: str | None, pick: str) -> str:
    """ccsub new --fresh --account（线程里调）：指定的号要在 child_choices 能挑的那份里，本周用尽的、不在里面的都拒，说清楚。"""
    # 点名才用的 API 号（aws、中转站、DeepSeek 这类，ccagent models 里列着的）不参加自动挑号、不按家排，child_choices 里没有它们；
    # 不带前文的子会话不会和父会话串上游会话（aws 不能分身的原因，见 child_check），点名了就照 ccagent 那样放行：
    # 被封、到期、只给查看器账号的照旧拒，余额和限量由调用方的 check_paid 再核，模型由 run_model 换成这个号接的
    if pick in API and pick not in runtime.BANNED and not hidden_from(me, pick) and not expired(pick, time.time()):
        return pick
    # 反重力会话没有能跟的模型（parent_model 是 None），不写 --account 时挑到哪一家只看这个人的默认号：点名了就按点名的号那一家核对，
    # 不然自动挑号挑到 GPT 号时，点名 Claude 订阅号会被当成「不是同一家」拒掉
    fam = account_family(base_account(pick)) if not want and account_family(tab.account) == "antigravity" else None
    ch = child_choices(me, tab, want, fam)
    if any(c["name"] == pick for c in ch["rows"]):
        return pick
    cmd = subsessions.CLIENT
    if c := next((c for c in ch["out"] if c["name"] == pick), None):
        at = f"，{time.strftime('%m-%d %H:%M', time.localtime(c['week_at']))} 重置" if c["week_at"] else ""
        raise subsessions.Bad(f"--account {pick}：这个号本周额度已用尽{at}，换一个（`{cmd} 号` 看此刻能挑哪些）")
    raise subsessions.Bad(f"--account {pick}：不在这个会话开子会话能挑的号里（只能挑和自动挑号同一家、此刻挑得到的号），`{cmd} 号` 看能挑哪些")


def sub_accounts(sid: str, owner: str, model: str | None) -> dict:
    """ccsub 号（人设卡接口的线程里）：发命令的会话开子会话时能挑的号（child_choices），model 是 --model 点名的（号按模型分家）。"""
    tab = next((t for t in list(tabs.values()) if t.sid == sid), None)
    if not tab:
        raise subsessions.Bad("查看器这会儿找不到这个会话的标签页，过一会儿再试")
    me = users.Who(owner, owner in users.ADMINS)
    want = model or parent_model(tab)
    key = (owner, want, tab.account)
    # 几秒内的结果直接给：有的实验脚本定时跑 ccsub 号 看额度，好几个一起查时各算一遍（每个号都要扣一遍预定），
    # 接口会越来越慢。同一时刻只算一份，别的等它算完拿缓存
    with _sub_lock:
        now = time.monotonic()
        if (hit := _sub_cache.get(key)) and now - hit[0] < SUB_TTL:
            return hit[1]
        out = child_choices(me, tab, want)
        for k in [k for k, v in _sub_cache.items() if now - v[0] >= SUB_TTL]:
            del _sub_cache[k]
        _sub_cache[key] = (time.monotonic(), out)
        return out


SUB_TTL = 5   # ccsub 号 的结果留几秒
_sub_cache: dict = {}
_sub_lock = threading.Lock()


async def spawn_child(parent: str, owner: str, brief: str, fork: bool, name: str, at: str | None = None,
                      model: str | None = None, effort: str | None = None, pick: str | None = None) -> str:
    """在父会话下面开一个子会话（subsessions.py）：照网页新建那一套（Birth）走，权限模式、工作目录、
    可见范围、人设卡、工作设备都沿用父会话。分身（fork）连号和模型也沿用：从父会话读历史（同会话摘要的分叉），系统提示词也一样，
    缓存按号存，换了号就命中不了。不分叉的子会话照网页新建会话挑号（child_account）；模型用 model（用户点名的），没点名就跟父会话。
    思考强度不跟父会话：用 effort（AI 指定或用户点名的），没给就和网页新建会话没选强度时一样（launch_effort：
    设置里给这个模型写了就照设置，没写是实例默认的那档，两个实例都是 high）。
    at 是父会话记录里的一条（插话分身，见 handoff）：分身只读到它为止。
    只做马上能做完的检查就交给 Birth 在后台建；建没建成、停没停下都记在 subsessions 里，由 sub_tick 报回父会话。"""
    tab = next((t for t in list(tabs.values()) if t.sid == parent), None)
    if not tab:
        raise subsessions.Bad("查看器这会儿找不到这个会话的标签页，过一会儿再试")
    if effort and effort not in EFFORTS:
        raise subsessions.Bad(f"--effort {effort}：思考强度只能是 {'、'.join(EFFORTS)}")
    cwd = await child_check(tab, owner, fork)
    me = users.Who(owner, owner in users.ADMINS)
    want = model or parent_model(tab)   # 继承父会话实际模型，不复制另一家遗留的偏好
    if fork:
        if pick:   # subsessions.handle 已经拦过，这里再核一次：分身沿用父会话的号
            raise subsessions.Bad(subsessions.FORK_PICK)
        account = tab.account
    else:   # --account 指定的号按 ccsub 号 列的那份核对（chosen_account），没指定照网页新建会话挑
        account = await asyncio.to_thread(chosen_account, me, tab, want, pick) if pick else \
            await asyncio.to_thread(child_account, me, want)
        if not account:
            raise subsessions.Bad(f"--model {model}：现在没有能用这个模型的号" if model else NO_ACCOUNT)
        try:   # 父会话的号在 child_check 里核过了，换了号要再核一次：限量号、余额照网页新建会话的规矩
            await asyncio.to_thread(check_paid, me, None, account)
        except HTTPException as e:
            raise subsessions.Bad(e.detail) from None
    # 不带 [1m] 的 Quick 模型名也认（instance.relay_model）；真正拉起时 run_model 同样认回带后缀的那个
    if model and account in RELAY and relay_model(account, model) not in api_models(account):   # 点名的模型中转站没接：照实拒绝；没点名、跟着父会话的退回号的默认
        raise subsessions.Bad(f"--model {model}：{account} 只接入了 {'、'.join(api_models(account))}")
    launch = launch_model(account, isolation.for_sid(parent), want)
    if not fork and (why := rates.unpriced(rates.billing_model(launch, account))):   # 点名的模型没有单价（多半是名字写错了）
        raise subsessions.Bad(f"--model {model}：{why}" if model else why)
    text = brief_text(parent, brief, fork)
    # 群聊会话（groupchat.py）：开出来的一律进群。不分叉的子会话不知道前文，记录写进第一句话（包在 groupchat.TAG 里，页面上只显示一句）；
    # 分身本来就带着父会话的上下文，从父会话附到的地方接着附
    qun = groupchat.root_of(parent)
    intro = await asyncio.to_thread(groupchat.intro, parent) if qun and not fork else None
    if qun:
        text = text.replace("你每停下一轮，最后说的话会由查看器自动转回那边；", "你每停下一轮，最后说的话会进群聊，那边和用户都看得到；")
    if intro:
        text += "\n\n" + intro[0]
    # 网页上打的标签也照搬（Birth.found 记下）：不然按标签筛侧边栏时子会话筛不出来，看着像丢了。只抄开出来那一刻的，以后各改各的
    body = NewSession(cwd=cwd, text=text, account=account, mode=tab.mode, model=want, effort=effort,
                      visible=users.share(parent)["visible"] or None, persona="", tags=list(tags.get(tab.id, [])))
    work = None
    if devices.ENABLED:   # 工作设备：父会话取消了哪些，子会话也取消哪些
        mine = await asyncio.to_thread(sshgw.targets, owner)
        try:
            work = (workdev.check([n for n in workdev.off(parent) if n in mine], mine), mine)
        except workdev.Bad as e:
            raise subsessions.Bad(str(e)) from None
    b = Birth(me, body, hostfs.Path(cwd), account, launch, tab.mode, None, work)
    b.inherit_from = parent
    if fork:
        b.fork_from, b.fork_at, b.ctx_path = parent, at, tab.session.path
    await asyncio.to_thread(subsessions.add, b.sid, parent, owner, fork, brief)   # 拉起 CLI 之前记下：它很快停下时也认得出来
    if qun:   # 进群也在拉起 CLI 之前：它的系统提示词照群聊会话写（chat.groupchat_on）
        await asyncio.to_thread(groupchat.join, b.sid, parent, fork, intro[1] if intro else None)
    try:   # 定下名字（等它停下才写进记录，在那之前 sub_interim 先拿它显示）
        naming.assign(b.sid, name)
    except HTTPException as e:
        subsessions.forget(b.sid)
        raise subsessions.Bad(f"--name {e.detail}") from None
    b.marks = [("say", time.time()), ("prepared", time.time())]
    births[b.id] = b
    asyncio.create_task(b.run())
    return b.sid


SUB_PARALLEL = 4   # 一圈里同时给几个父会话发汇报：一个要拉起 CLI、核对额度，十来秒


async def sub_tick_safe():
    """后台循环另开的任务（见 watch）：跑一圈 sub_tick，出错只记下，慢了记一笔。"""
    t0 = time.monotonic()
    try:
        await sub_tick()
    except Exception as e:
        print(f"子会话汇报发回父会话那一圈出错：{type(e).__name__}: {e}\n{traceback.format_exc()}", flush=True)
    if (total := time.monotonic() - t0) > WATCH_SLOW_SECS:
        print(f"子会话汇报一圈花了 {total:.1f} 秒（推送不受影响）", flush=True)


async def sub_tick():
    """子会话的汇报、传话回复发回去（subsessions.py）。每次停下都马上报，不等同一个父会话下别的
    （subsessions.ready）；
    收的会话得闲着，正在干活就等它这一轮做完。拼成一条消息（subsessions.compose / compose_replies），以收的会话归属的用户的名义发进去：
    和用户发话一样核对额度、记账，它照常开一轮（同桌面版，就是一条普通的消息）。每个父会话一次发一条、汇报在先，
    不同的父会话最多 SUB_PARALLEL 个同时发；发不出去记下原因，隔一会儿再试，不丢。"""
    kids_due, replies_due = subsessions.due_parents(), subsessions.due_replies()
    for parent in list(kids_due):   # 群聊会话里按老办法攒着的汇报（开群之前停下的）改走群聊，不再另转一条（subsessions.into_qun）
        if moved := await asyncio.to_thread(subsessions.into_qun, parent, kids_due[parent]):
            if not (left := [k for k in kids_due[parent] if k not in moved]):
                del kids_due[parent]
            else:
                kids_due[parent] = left
    grouped = {k for g in list(group_pending.values()) for k in g["stopped"]}   # 额度用完一起停的：汇报并进换号通知（group_tick）
    gate_ = asyncio.Semaphore(SUB_PARALLEL)

    async def one(parent):
        if subsessions.retry_at(parent) > time.time():
            return
        kids = [] if parent in group_pending else subsessions.ready(parent, [k for k in kids_due.get(parent, []) if k not in grouped])
        rids = [] if kids else replies_due.get(parent, [])
        if not kids and not rids:
            return
        owner = users.owner_of(parent)
        if not owner:
            subsessions.drop_due(parent, "没有主人，不知道以谁的名义发")
            return
        async with gate_:
            tab = next((t for t in list(tabs.values()) if t.sid == parent), None)
            if not tab:
                path = await asyncio.to_thread(calls.find, parent)
                if not path:
                    subsessions.drop_due(parent, "的记录找不到了")
                    return
                tab = await open_tab_async(path, False)
            if (tab.driver and tab.driver.running) or tab.prep or tab.speak_lock.locked() or tab.say_lock.locked():
                return   # 正在干活、或者正有话在交：等它这一轮做完
            upto = time.time()
            try:
                await speak(tab, users.Who(owner, owner in users.ADMINS),
                            await asyncio.to_thread(subsessions.compose, kids) if kids
                            else await asyncio.to_thread(subsessions.compose_replies, rids),   # 收的是分身、子会话时带号和额度（subsessions.own_quota），要算估计
                            watch="report" if kids else "reply", ctx={"kids": kids} if kids else {"rids": rids})
            except HTTPException as e:
                subsessions.failed(parent, e.detail)
                return
            if kids:
                subsessions.reported(kids, parent, upto)
                report_seen(kids, upto)
            else:
                subsessions.replied(rids, parent)

    async def one_safe(parent):   # 一个父会话出错不连累别的
        try:
            await one(parent)
        except Exception as e:
            print(f"子会话汇报发回 {parent} 出错：{type(e).__name__}: {e}\n{traceback.format_exc()}", flush=True)

    await asyncio.gather(*(one_safe(p) for p in {**kids_due, **replies_due}))
    await qun_wake_tick()


async def qun_wake_tick():
    """群聊会话（groupchat.py）：嵌套会话的汇报进群后 WAKE_AFTER 秒用户都没说话（带 --now 的马上），父会话闲着就叫醒它一次。
    它干活时群里的汇报已经附进去了就不叫（wake_take 返回空）；正在干活、有话正在交就等下一圈。发不出去（额度拦下）放回去，过一会儿再试。"""
    for parent in await asyncio.to_thread(groupchat.due_wakes):
        owner = users.owner_of(parent)
        tab = next((t for t in list(tabs.values()) if t.sid == parent), None)
        if not tab:
            path = await asyncio.to_thread(calls.find, parent)
            if not path or not owner:
                await asyncio.to_thread(groupchat.wake_take, parent)   # 记录没了、没有归属的用户：叫不了，清掉
                continue
            tab = await open_tab_async(path, False)
        if (tab.driver and tab.driver.running) or tab.prep or tab.speak_lock.locked() or tab.say_lock.locked():
            continue
        since = time.time()
        text = await asyncio.to_thread(groupchat.wake_take, parent)
        if not text:
            continue
        try:
            await speak(tab, users.Who(owner, owner in users.ADMINS), text, watch="qun", ctx={"since": since})
        except HTTPException as e:
            print(f"群聊会话叫醒 {parent} 没发出去：{e.detail}（过一会儿再试）", flush=True)
            await asyncio.to_thread(groupchat.wake_back, parent, since)


# ---------- 传话（ccsub say，subsessions.py） ----------

RELAY_WAIT = 35   # ccsub say 最多等查看器把话交给对方多少秒（客户端等 40 秒；对方 CLI 收掉了要先拉起来）
RELAY_SLACK = 5   # 交出去以后等它进记录（say_confirm），给 RELAY_WAIT 留的余量：等过头了 sub_relay 会当成没传


def sub_relay(sender: str, owner: str, prefix: str, text: str, force: bool, now: bool = False, wait: bool = False) -> str:
    """ccsub say（人设卡接口的线程里）：交给事件循环去过四关、发出去（relay），最多等 RELAY_WAIT 秒。"""
    if not runtime.sub_loop:
        raise subsessions.Bad("查看器还没准备好，暂时不能传话，过一会儿再试")
    fut = asyncio.run_coroutine_threadsafe(relay(sender, owner, prefix, text, force, now, wait), runtime.sub_loop)
    try:
        return fut.result(RELAY_WAIT)
    except TimeoutError:
        fut.cancel()
        raise subsessions.Bad(f"查看器 {RELAY_WAIT} 秒还没把话交过去（对方可能正在启动），这次算没传，过一会儿再传") from None


def relay_target(me: Who, sender: str, prefix: str) -> tuple[str, Path]:
    """传话的对象（在线程里调）：按编号开头在这个人看得到的会话里找，再核对能不能往里发话，和网页上发话一样（used_tab）。
    看不到的会话当成没有，不透露别人有哪些会话。"""
    roots = list(project_roots(me))
    snap = calls.snapshot(roots)
    hits = {sid: root / rel for root in roots for sid, rel in (snap.mains.get(str(root)) or {}).items()
            if sid.startswith(prefix) and users.can_see(me, sid)}
    if not hits:
        raise subsessions.Bad(f"找不到编号以 {prefix} 开头、你看得到的会话（分身、子会话的编号在 ccsub ls 里，别的会话从回忆里来）")
    if len(hits) > 1:
        raise subsessions.Bad(f"编号以 {prefix} 开头的会话不止一个，多写几位")
    sid, path = hits.popitem()
    if sid == sender:
        raise subsessions.Bad("这就是你自己所在的会话，不用传话")
    if users.is_archived(sid):
        raise subsessions.Bad(users.archived_why(sid))
    if workflows.is_run(sid):
        raise subsessions.Bad("那是工作流的记录，不能往里传话")
    if isolation.for_sid(sid):
        raise subsessions.Bad("那是独立环境的会话，不能往里传话")
    if why := users.use_why(me, sid):
        raise subsessions.Bad(why)
    return sid, path


def move_target(user: str, prefix: str, caller: str) -> tuple[str, str]:
    """ccsub up、pull 要动的会话（subsessions.move_target，在人设卡接口的线程里调）：按编号开头在这个人看得到的会话里找（看不到的当成没有，同 relay_target），
    刚开出来、记录还没写下的子会话也算（ccsub new 紧接着 up，快照里还没有它）。这是改它挂在哪里、汇报转给谁，一家子归档也跟着变，
    所以和归档一样只有会话归属的用户和查看器账号能做（users.archive_why），公开的、分享来的不行；归档的、工作流的、独立环境的不认。
    返回 (会话编号, 名字)。"""
    me = group_who(user)
    if isolation.for_sid(caller):
        raise subsessions.Bad("独立环境的会话不能升级或拉进来别的会话")
    roots = list(project_roots(me))
    snap = calls.snapshot(roots)
    hits = {sid for root in roots for sid in (snap.mains.get(str(root)) or {}) if sid.startswith(prefix) and users.can_see(me, sid)}
    hits |= {k for k in subsessions.kids_map() if k.startswith(prefix) and users.can_see(me, k)}
    if not hits:
        raise subsessions.Bad(f"找不到编号以 {prefix} 开头、你看得到的会话（分身、子会话的编号在 ccsub ls 里，别的会话从回忆里来）")
    if len(hits) > 1:
        raise subsessions.Bad(f"编号以 {prefix} 开头的会话不止一个，多写几位")
    sid = hits.pop()
    if users.is_archived(sid):
        raise subsessions.Bad(users.archived_why(sid, f"要用先取消归档（`{groups.CLIENT} unarchive {prefix}`，用户明确要求时才做）"))
    if workflows.is_run(sid):
        raise subsessions.Bad("那是工作流的记录，不是会话")
    if isolation.for_sid(sid):
        raise subsessions.Bad("那是独立环境的会话，不能升级或拉进来")
    owner = users.owner_of(sid)
    if owner != user and not me.admin:
        raise subsessions.Bad(("这个会话没有主人，只有查看器账号" if owner is None else f"这是 {owner} 的会话，只有 {owner} 和查看器账号") + "能升级或拉进来")
    try:
        title = sub_title(sid)
    except OSError:
        title = ""
    return sid, title


def sub_warmth(sid: str) -> dict | None:
    """ccsub ls 每一行的冷热（人设卡接口的线程里）：标签页开着就看它现在选的号和模型，没开就看记下的号。记录还没有（没建成）的是 None。"""
    tab = next((t for t in list(tabs.values()) if t.sid == sid), None)
    if tab:
        return tab_heat(tab)
    path = calls.find_in(users.shared_snapshot(), sid)   # 同 sub_title：刚建、还没进清点的这几秒照「记录还没有」算
    if not path:
        return None
    return heat_of(path, accounts.get(tab_id(path)), users.owner_of(sid))


def sub_quota(sid: str) -> dict | None:
    """ccsub ls、汇报里写的号和额度（线程里调）：会话现在选的号，剩多少照预测拦截的算法（最近一次读数加上之后的估算），
    和拦不拦用同一个数。不知道选了哪个号是 None。"""
    tab = next((t for t in list(tabs.values()) if t.sid == sid), None)
    path = None if tab else calls.find_in(users.shared_snapshot(), sid)   # 同 sub_title
    account = tab.account if tab else (accounts.get(tab_id(path)) if path else None)
    if not account:
        return None
    now, acc = time.time(), base_account(account)
    snap = quota(limit=0)["accounts"].get(acc) or {}
    tables = estimate_tables(acc, now) if snap else {}   # 要读会话记录，在拿锁之前读好（同 room_for）
    with reserve._lock:
        est5, estW = estimated(acc, snap, now, tables) if snap else (0.0, 0.0)
    live = lambda w: w["resets_at"] if (w or {}).get("resets_at") and w["resets_at"] > now else None   # noqa: E731
    return {"account": account, "five": None if acc in WEEK_ONLY else reserve.rest(snap.get("five_hour"), now, est5),
            "week": reserve.rest(snap.get("seven_day"), now, estW),
            "five_reset": None if acc in WEEK_ONLY else live(snap.get("five_hour")), "week_reset": live(snap.get("seven_day"))}


async def relay(sender: str, owner: str, prefix: str, text: str, force: bool, now: bool = False, wait: bool = False) -> str:
    """ccsub say：过四关再以传话会话归属的用户的名义发进去（包在 subsessions.RELAY_TAG 里）。
    ① 网页上能不能往那个会话里发话（relay_target）；② 对方缓存冷了、要整段重写的先拒，加 --force 才发（传话只许小写入）；
    ③ 额度照网页发话核对（speak）：被拦下照自动切号换，顶层会话一律自动切号，
    分身、子会话不加 --force 不换（换号就是整段重写）；加了就是认下整段重写，冷了照新建会话的规矩重新挑号、
    被拦下照自动切号换，分身、子会话也换（带强制就是允许切号，冷了无需固守原号）；④ 对方 CLI 收掉了，speak 交话时拉起来。
    对方这一轮停下时最后的话由 sub_tick 转回来（subsessions.add_relay 记下）；对方是自己的分身、子会话的照常汇报，
    每次停下都马上报；now（--now）还认，只在群聊会话里管用（subsessions.mark_now）。
    wait（--wait）：回话末尾带 subsessions.wait_mark，ccsub 照它原地等对方这一轮停下（自己的分身、子会话同时打上 --now 的标记，等不到时退回它）。"""
    t_in = time.monotonic()
    me = users.Who(owner, owner in users.ADMINS)
    sid, path = await asyncio.to_thread(relay_target, me, sender, prefix)
    tab = next((t for t in list(tabs.values()) if t.sid == sid), None) or await open_tab_async(path, False)
    name = sub_title(sid) or "没有名字的会话"
    if not force:
        try:
            w = await asyncio.to_thread(tab_heat, tab)
        except (OSError, ValueError) as e:
            raise subsessions.Bad(f"没传：估不出会话「{name}」的缓存冷热（{e}）；确实要传（用户明确要了）就加 --force") from None
        # 号的额度不够这一句（kind quota：缓存本身还在时效里）：对方是顶层会话就不算冷，照发，被拦下当场换号
        # （号额度用完不算缓存变冷，顶层会话号用完传话时直接换号）；分身、子会话不加 --force 不换号，
        # 发过去也是被额度拦下，照旧不看大小一律先拒。别的冷（过了时效、换了号、换了模型、压缩过、隐藏过）照旧按要重写多少拦
        quota_ok = w["kind"] == "quota" and not subsessions.parent_of(sid)
        if not w["warm"] and not quota_ok and (w["kind"] == "quota" or w.get("write", w["ctx"]) > subsessions.RELAY_FREE):
            raise subsessions.Bad(f"没传：会话「{name}」冷了（{w['why']}），这句话会让它把约 {heat.kilo(w.get('write', w['ctx']))} 上下文重新写入缓存，"
                                  f"约 {heat.money(w['yuan'])}。传话只该引起几 K 的写入：确实要传（用户明确要了）就加 --force 再传"
                                  "（加了会照新建会话的规矩重新挑一个有额度的号发，不死守原来的号）；要接着它的事做，不如从你这里重新分身，或者用回忆读它说过的话")
    busy = bool(tab.driver and tab.driver.running)
    rid = await asyncio.to_thread(subsessions.add_relay, sid, sender, owner, name)
    flag = (now or wait) and not rid   # 自己的分身、子会话（add_relay 不记）：先标上，免得它这一轮停得比标记还快
    since = await asyncio.to_thread(subsessions.mark_now, sid) if flag else 0.0
    # 父会话追问自己的子会话：又是父会话引起的轮次，停下照常汇报（用户之前自己点进去说过话的，不再算用户的，见 subsessions.user_drove）
    mine = subsessions.parent_of(sid) == sender
    was_user = await asyncio.to_thread(subsessions.parent_drove, sid) if mine else False
    said = subsessions.relay_text(sub_title(sender) or "另一个会话", sender, text, parent=mine,
                                  pulled=mine and subsessions.is_pulled(sid))
    at = time.time()
    if rid:   # 确认进了对方记录以前，它停下的那一轮不算回话（subsessions.relay_sent）
        await asyncio.to_thread(subsessions.relay_sent, rid, said, at)
    before = tab.account
    try:
        await speak(tab, me, said, switch="force" if force else True, watch="relay", ctx={"rid": rid})
    except (HTTPException, asyncio.CancelledError) as e:   # CancelledError：等太久、sub_relay 不等了，当成没传，免得把它以后哪一轮的话当回话转回来
        subsessions.drop_relay(rid)
        if flag:
            subsessions.unmark_now(sid)
        if was_user:
            subsessions.user_drove(sid)
        if isinstance(e, HTTPException):
            raise subsessions.Bad(f"没传过去：{e.detail}") from None
        raise
    # 交给 CLI 不等于收下了（会被提交前的钩子扔掉，见 say_watch）：空闲的在剩下的时间里等它进记录，等到了才说「传过去了」；
    # 正在干活的和用户直接插话一样，CLI 等它手上这次工具调用做完就收进去（最多晚一次模型调用），不等这一轮做完；这里不等它进记录。没等到的由 say_watch 接着看，没收下会自动重发，最终没送到报回来
    got = not busy and await say_confirm(tab, said, at, RELAY_WAIT - RELAY_SLACK - (time.monotonic() - t_in))
    if got and rid:
        await asyncio.to_thread(subsessions.relay_landed, rid)
    who = f"会话 {sid[:8]}「{name}」"
    if got:
        head = f"传过去了：{who}收下了，开始了新的一轮"
    elif busy and (note := getattr(tab.driver, "BUSY_NOTE", None)):   # 反重力会话不能在一轮中间收话（agy_print.PrintDriver）
        head = f"交给它了：{who}{note}；没收下会自动重发，最终没送到会报回给你"
    elif busy:
        head = f"交给它了：{who}正在干活，这句和用户直接插话一样，它手上这次工具调用做完就会收下（最多晚一次模型调用），不用等这一轮做完；没收下会自动重发，最终没送到会报回给你"
    else:
        head = f"交给它了，还没确认收下：{who}还没把这句写进记录（查看器忙的时候要等半分钟以上）；没收下会自动重发，最终没送到会报回给你"
    if before and tab.account != before:   # --force 换了号（hand_over：冷了重新挑号，或被拦下切号）：当场告诉传话的会话
        head += f"（它原来的号 {before} 接不上了，这次换到 {tab.account} 发的）"
    if wait:
        return (f"{head}；带了 --wait：ccsub 停在这里等它这一轮停下，把它最后说的话直接打出来，这一轮不再另外转回。\n"
                + (subsessions.wait_mark("relay", rid) if rid else subsessions.wait_mark("child", sid, since)))
    if rid:   # 传话回复本来就是对方停下就转回，--now 只管自己的分身、子会话
        back = "它这一轮停下时最后说的话会自动转回给你" + ("（它不是你开的分身、子会话，回话本来就停下就转回，--now 用不着）" if now else "")
    else:
        # 回话里要留着「--now」：ccsub 客户端照它认出查看器认这个标记
        back = "那是你自己开出的，那边这一轮停下就马上转回来，不等别的" + ("（--now 现在是默认，不用再加）" if now else "")
    return (head
            # 传完再说的话那边看不到，跟这件活有关的应在传之前说完，传完就不再提；无关的照常说
            + f"；{back}。传完就不再提这件活（那边看不到，说了没用），跟它无关的话照常说。\n")


# ---------- 群聊会话（groupchat.py） ----------

class QunBody(BaseModel):
    on: bool


class QunCheck(BaseModel):
    text: str


@router.post("/api/tabs/{tid}/qun", dependencies=[Depends(full_only)])
async def set_qun(tid: str, body: QunBody, me: Who = Depends(who)):
    """会话菜单里的「群聊会话」开关：只在顶层会话上开关，打开时从会话记录补出前文（读几份记录，在线程里）。"""
    tab = used_tab(tid, me)
    try:
        q = await asyncio.to_thread(groupchat.enable, tab.sid, me.name, body.on)
    except groupchat.Bad as e:
        raise HTTPException(409, str(e)) from None
    return {**tab.brief(), "qun": q}


@router.get("/api/tabs/{tid}/qun")
async def get_qun(tid: str, me: Who = Depends(who)):
    """这个会话页面上插进来的群聊气泡和成员表（groupchat.view）；不在开着的群聊里是 {on: false}。"""
    tab = seen_tab(tid, me)
    return await asyncio.to_thread(groupchat.view, tab.sid) or {"on": False}


@router.get("/api/tabs/{tid}/qun/full")
async def get_qun_full(tid: str, i: int, me: Who = Depends(who)):
    """点开群聊气泡看全文。"""
    tab = seen_tab(tid, me)
    try:
        return {"text": await asyncio.to_thread(groupchat.full, tab.sid, i)}
    except groupchat.Bad as e:
        raise HTTPException(404, str(e)) from None


@router.post("/api/tabs/{tid}/qun/check", dependencies=[Depends(full_only)])
async def check_qun(tid: str, body: QunCheck, me: Who = Depends(who)):
    """发之前看一眼 @ 的成员冷不冷（冷了提示要花多少，用户还要发就发）。当前页面的会话不在这里看（同平时发话）。"""
    tab = used_tab(tid, me)
    try:
        targets = await asyncio.to_thread(groupchat.parse_at, tab.sid, body.text)
    except groupchat.Bad as e:
        raise HTTPException(400, str(e)) from None
    cold = []
    for sid in targets:
        if sid == tab.sid:
            continue
        w = await asyncio.to_thread(sub_warmth, sid)
        if w and not w.get("warm") and not w.get("err"):
            cold.append({"n": groupchat.num_of(sid), "name": sub_title(sid) or sid[:8], "why": w.get("why") or "",
                         "yuan": w.get("cold") if w.get("cold") is not None else w.get("yuan")})
    return {"cold": cold}


@router.get("/api/tabs/{tid}/family")
async def tab_family(tid: str, me: Who = Depends(who)):
    """左上角那颗分身药丸（前端 sessions.js 的 family）：这个会话是谁开出来的（parent），它自己直接开出了哪些分身、子会话（kids，
    最近动过的在前），各一张和侧边栏一样的卡片，另带 fork（是不是分身）和 state（状态点，同 /api/side/status）。
    侧边栏一页页取、还会筛，正看着的会话的父会话、子会话不一定取到了，所以单独给。看不到的、归档了的不列；
    刚开出来、记录还没写下的子会话也先不列，前端隔几秒再问"""
    tab = seen_tab(tid, me)
    return Json(await asyncio.to_thread(family_cards, tab.sid, me))   # 几百个子会话的卡片，不在事件循环里过 jsonable_encoder


def family_cards(sid: str, me: Who) -> dict:
    table, now = rates.load(price=True), time.time()
    state = side_state_of(me)   # 只问卡片上这几个会话的状态点，不整张算
    opened = {t.sid: t.session.path for t in list(tabs.values())}
    live = {t.sid: t for t in list(tabs.values())}
    # 没开着的会话从几秒内共用的那趟清点里找文件、拿大小和修改时间（users.shared_snapshot，账本也用它）：
    # 以前逐个 calls.find，索引里没有就把整个工作区重列一遍，子会话、孙会话、再下一层每个都可能来一次，
    # 采样里分身药丸曾是占全局锁最大的一块，一次要好几秒
    snap = users.shared_snapshot()

    def review(s: str, p) -> int | None:
        """审过几个审稿工作区：前端据此给父会话审稿看板的入口（review-board.js）。读不到记录是 None，不当成没有"""
        if t := live.get(s):
            return len(t.session.info.get("reviewWs") or [])
        try:
            return len(review_board.transcript_ws(p))
        except OSError:
            return None

    memo: dict = {}

    def found(s: str):
        """found_now 的结果，同一次请求里每个会话只查一次（下面先为一次查好文件状态把它们过一遍）"""
        if s not in memo:
            memo[s] = found_now(s)
        return memo[s]

    def found_now(s: str):
        """看得到、没归档、记录已经写下的会话交回（记录路径, 修改时间, 大小, 卡片算花费用的清点），不是就 None：
        one 和下面数「它自己下面还有几个」共用这条规矩"""
        if not users.can_see(me, s) or users.is_archived(s):
            return None
        # 开着的当场查：正在跑的、刚开出来还没进清点的子会话一定开着，清点最多晚 SNAP_TTL 秒，不能拿它的大小
        if p := opened.get(s):
            try:
                st = p.stat()
            except OSError:
                return None
            return p, st.st_mtime, st.st_size, None
        # 没开着的没有网页对话在写，清点里的就是现在的；那个根目录没清点成时 find_in 照旧一个个找，大小也当场查
        if not (p := calls.find_in(snap, s)):
            return None
        if (hit := snap.stats.get(str(p))) is not None:
            return p, hit[1], hit[0], snap
        try:
            st = p.stat()
        except OSError:
            return None
        return p, st.st_mtime, st.st_size, None

    def one(s: str) -> dict | None:
        if not (got := found(s)):
            return None
        p, mtime, size, sn = got
        return {**card_of(p, mtime, size, sn), **side_heat(p, mtime, table, now, pre),
                "fork": subsessions.is_fork(s), "state": state(s) or "idle", "review": review(s, p)}
    parent = subsessions.parent_of(sid)
    # 要做卡片的（父会话、子会话、子会话下面的孙会话）里要现算冷热的，此刻的文件状态一次问完（side_heat_pre），
    # 不每张各经小助手来回几趟：几百个子会话的药丸以前光这一项就要几百趟
    first = subsessions.child_ids(sid)
    near = [*([parent] if parent else []), *first, *(k for kid in first for k in subsessions.child_ids(kid))]
    pre = side_heat_pre([(got[0], got[1]) for s in near if (got := found(s))])
    cards = {k: c for k in subsessions.child_ids(sid) if (c := one(k))}
    kids = list(cards.values())
    # 孙会话（子会话开出的分身、子会话，左上角第二颗药丸）：只跟着看得到的子会话往下走一层。卡片的 id 不是会话编号，所以按 cards 的键走
    under = {kid: {k: c for k in subsessions.child_ids(kid) if (c := one(k))} for kid in cards}
    grandkids = [c for g in under.values() for c in g.values()]
    # subCount：每一行它自己下面还有几个，卡片里名字后面画分叉图标和个数（同侧边栏子会话那行）。
    # 孙会话再往下那一层只数、不做卡片，规矩同上（看得到、没归档、记录写下了）
    for kid, c in cards.items():
        c["subCount"] = len(under[kid])
    for g in under.values():
        for k, c in g.items():
            c["subCount"] = sum(1 for kk in subsessions.child_ids(k) if found(kk))
    # sid：这个会话自己的编号，前端拿它认推送里的 famDirty（side_feed_tick）是不是在说它
    return {"sid": sid, "parent": one(parent) if parent else None, "kids": sorted(kids, key=lambda c: -c["mtime"]),
            "grandkids": sorted(grandkids, key=lambda c: -c["mtime"])}


# 会话分组（groups.py）：侧边栏里各人自己的文件夹。下面几个是网页上的入口（会话菜单「移到分组」、拖进组、组的「⋯」），
# 会话里的 ccgroup 走人设卡套接字（group_listing、group_target、group_rename 设给 groups）。都是同步接口：在线程池里等写盘线程写进去
class GroupName(BaseModel):
    name: str


class GroupMove(BaseModel):
    paths: list[str]            # 会话的路径（侧边栏卡片的 path）
    group: str | None = None    # 组 id；None 是移出分组


def group_call(fn, *a):
    try:
        return fn(*a)
    except groups.Bad as e:
        raise HTTPException(400, str(e)) from None


def group_user(me: Who) -> str:
    if not me.name:
        raise HTTPException(403, "请登录后使用分组")
    side_touched.add(me.name)   # 网页上的分组操作都经过这里：别的设备上的侧边栏跟上（side_feed_tick）
    return me.name


@router.post("/api/side/groups")
def group_new(body: GroupName, me: Who = Depends(who)):
    """新建一个分组（只读模式也能建：只动 session_groups.json）。"""
    return {"group": group_call(groups.create, group_user(me), body.name)}


@router.post("/api/side/groups/{gid}")
def group_rename(gid: str, body: GroupName, me: Who = Depends(who)):
    return {"group": group_call(groups.rename, group_user(me), gid, body.name)}


@router.delete("/api/side/groups/{gid}")
def group_delete(gid: str, me: Who = Depends(who)):
    """删掉分组：组里的会话回到「最近」，会话本身不动。"""
    name, n = group_call(groups.remove, group_user(me), gid)
    return {"name": name, "count": n}


@router.post("/api/side/move")
def group_move(body: GroupMove, me: Who = Depends(who)):
    """把会话放进分组或移出分组。能挪哪些照网页上的权限：看得到、没归档；分身、子会话跟着父会话走，不单独挪。"""
    user = group_user(me)
    if not body.paths:
        raise HTTPException(400, "没有要挪的会话")
    sids = []
    for p in body.paths:
        if p.startswith("api-session/"):
            raise HTTPException(400, "API 会话不能分组")
        sid = users.sid_of(p)
        check_see(me, sid)
        check_alive(sid)
        sids.append(sid)
    if any(subsessions.parent_of(s) for s in sids):
        root = side_root(side_rows(me, 1, recent_snapshot(me)))   # 同侧边栏：用统一汇总最近那趟清点，不每次现清点
        if kid := next((s for s in sids if root(s) != s), None):
            raise HTTPException(400, f"「{sub_title(kid) or kid[:8]}」跟着它的父会话「{sub_title(root(kid)) or root(kid)[:8]}」走，请挪父会话")
    return {"group": body.group, "name": group_call(groups.move, user, sids, body.group)}


def group_who(user: str) -> Who:
    return Who(user, user in users.ADMINS) if users.MULTI else users.MASTER


def group_listing(user: str) -> list[dict]:
    """ccgroup ls、mv：侧边栏里这个人自己的会话（连测试会话），最近更新的在前，带名字和跟着走的那一层（groups.listing）。"""
    me = group_who(user)
    rows = side_rows(me, 1, recent_snapshot(me))
    root = side_root(rows)
    out = []
    for r in rows:
        if str(r[4]).startswith("api-session/"):
            continue
        sid = users.sid_of(r[4])
        try:
            title = titles.get(tab_id(r[4])) or sub_interim(sid) or read_title(r[4], r[2], r[3])
        except OSError:   # 刚被删掉、读不了：照样列出编号，名字空着
            title = ""
        out.append({"sid": sid, "title": title, "mtime": r[2], "head": root(sid)})
    return out


def group_target(user: str, prefix: str, rename: bool, archived: bool = False) -> tuple[str, str, Path]:
    """ccgroup 要动的会话（groups.target）：按编号开头在这个人看得到的会话里找（看不到的当成没有，不透露别人有哪些会话），
    归档的（archived=True 是取消归档要找的，这时只认归档的）、工作流的不认；改名还要照网页改名核对能不能用它（used_tab 那一关），
    独立环境的会话改不了。
    返回 (会话编号, 名字, 记录的路径)：路径和侧边栏卡片用的是同一条（根目录下的项目目录里），标签按它的标签页编号存"""
    me = group_who(user)
    roots = list(project_roots(me))
    snap = calls.snapshot(roots)
    hits = {sid: root / rel for root in roots for sid, rel in (snap.mains.get(str(root)) or {}).items()
            if sid.startswith(prefix) and users.can_see(me, sid)}
    if not hits:
        raise groups.Bad(f"找不到编号以 {prefix} 开头、用户看得到的会话（`ccgroup ls` 或回忆里有编号）")
    if len(hits) > 1:
        raise groups.Bad(f"编号以 {prefix} 开头的会话不止一个，多写几位")
    sid, path = hits.popitem()
    if archived and not users.is_archived(sid):
        raise groups.Bad(f"{sid[:8]} 没有归档")
    if not archived and users.is_archived(sid):
        raise groups.Bad(users.archived_why(sid, f"要用先取消归档（`{groups.CLIENT} unarchive {prefix}`，用户明确要求时才做）"))
    if workflows.is_run(sid):
        raise groups.Bad("那是工作流的记录，不是会话")
    if rename:
        if isolation.for_sid(sid):
            raise groups.Bad("那是独立环境的会话，不能在这里改名")
        if why := users.use_why(me, sid):
            raise groups.Bad(why)
    try:
        title = sub_title(sid)
    except OSError:
        title = ""
    return sid, title, path


def group_tags(user: str, sid: str, path: Path, add: list[str], drop: list[str]) -> tuple[list[str], list[str]]:
    """ccgroup tag（groups.tag_session）：在会话现有的标签上加几个、去掉几个，别的照旧，分组不动；返回 (原来的, 现在的)。
    什么都不加不去就是查看。写入走网页改标签那一条（tag_session），权限一样。"""
    tid = tab_id(path)
    tid_sid[tid] = sid   # 网页那条按标签页编号认会话：列过它才认得，这里就是在列它
    now = list(tags.get(tid, []))
    if not add and not drop:
        return now, now
    new = [t for t in now if t not in drop] + [t for t in add if t not in now]
    if clean_tags(new) != new:   # 网页那条会截短、限个数，这里先说清楚，不悄悄截掉
        raise groups.Bad(f"标签每个最多 24 个字、一个会话最多 20 个，改完会是 {len(new)} 个：" + "、".join(new))
    try:
        return now, tag_session(group_who(user), tid, new)
    except HTTPException as e:
        raise groups.Bad(str(e.detail)) from None


def group_rename(user: str, sid: str, name: str, force: bool, other: bool) -> str:
    """ccgroup name：给别的会话改名（groups.rename_session），规矩同 ccname（naming.set_for），等那个会话停下由 apply_names 写进去。"""
    tab = next((t for t in list(tabs.values()) if t.sid == sid), None)
    if tab:
        title = tab.session.info.get("customTitle") or ""
    elif f"birth-{sid}" in births:
        title = ""
    elif path := calls.find(sid):
        title = last_custom_title(path)
    else:
        raise groups.Bad("找不到这个会话的记录")
    try:
        return naming.set_for(sid, name, force, title, other=other)
    except HTTPException as e:
        raise groups.Bad(str(e.detail)) from None


def sub_cold(sid: str) -> str:
    """会话的缓存是不是冷了：冷了（或者还没调用过、没什么可凉的）是空字符串，否则是说给 AI 听的原因（热着多久、估不出来）。"""
    w = sub_warmth(sid)
    if w is None or (w.get("ago") is None and not w.get("err")):
        return ""
    if w.get("err") or w.get("warm"):
        return heat.line(w)
    return ""


def group_archive(user: str, sids: list[str], on: bool, caller: str, force: bool) -> list[list[tuple[str, str]]]:
    """ccgroup archive、unarchive（groups.archive_session）：走网页那一条（archive_family），权限、一家子一起、在跑的拒绝都一样。
    会话自己整理名下的小会话不用等用户开口：归档自己开出的（一层层往下的）分身、子会话，要它们连同底下的都冷了；
    别的会话、还热着的，只在用户明确要求时归档，那时加 force。几个都先核对完再动，有一个不成就都不动。
    返回每个点名的会话动到的 [(会话编号, 名字)]，自己在最前；取消归档时跟着父会话一起回来过的是空的。"""
    me = group_who(user)
    if on:
        mine = set(family_of(caller)[1:])
        for s in sids:
            fam = family_of(s)
            name = f"「{sub_title(s) or s[:8]}」"
            if not force:
                if s not in mine:
                    raise groups.Bad(f"{name}不是这个会话开出的分身、子会话：别的会话只在用户明确要求时才归档，用户要求了就加 --force")
                if warm := next(((k, why) for k in fam if (why := sub_cold(k))), None):
                    k, why = warm
                    raise groups.Bad(f"{name if k == s else f'{name}底下的「{sub_title(k) or k[:8]}」'}还没冷（{why}）："
                                     "自己整理名下的分身、子会话只归档冷掉的，用户明确要你归档它时加 --force")
            if why := users.archive_why(me, s):
                raise groups.Bad(why)
            if live := [k for k in fam if busy_sid(k)]:
                raise groups.Bad(f"{name}" + ("" if live == [s] else "和它的分身、子会话里，"
                                 + "、".join(f"「{sub_title(k) or k[:8]}」" for k in live)) + "正在运行，请等停下后再归档")
    out = []
    for s in sids:
        try:
            fam = archive_family(me, s, on)
        except HTTPException as e:
            raise groups.Bad(str(e.detail)) from None
        out.append([(k, sub_title(k)) for k in fam])
    return out


def group_archived(user: str, titles: int | None = None) -> list[dict]:
    """ccgroup ls --archived（groups.archived_list）：这个人看得到的归档会话，最近归档的在前：[{sid, title, ts, by}]。
    titles 是只给最近归档的前几个取名字（None 全取，没取的 title 是 None）：取名字要找会话记录，越早归档的越不在缓存里，
    归档会话有几千个时全量取名字会触发客户端超时。ls 只数个数传 0，ls --archived 只给列出来的那几个取。"""
    me = group_who(user)
    out = []
    for sid, rec in sorted(users.archived.items(), key=lambda kv: -kv[1].get("ts", 0)):
        if not users.can_see(me, sid) or workflows.is_run(sid):
            continue
        title = None
        if titles is None or len(out) < titles:
            try:
                title = sub_title(sid)
            except OSError:
                title = ""
        out.append({"sid": sid, "title": title, "ts": rec.get("ts", 0), "by": rec.get("by") or ""})
    return out


groups.listing, groups.target, groups.rename_session, groups.tag_session = group_listing, group_target, group_rename, group_tags
groups.archive_session, groups.archived_list = group_archive, group_archived
groups.CLIENT = str(Path(__file__).parent.parent / "ccgroup")
