"""网页对话的接口：发话、打断、交接、新建会话、权限模式、思考强度、模型、号、上下文、花费、上传、人设卡、语音，以及发话确认、自动续上、起名、摘要和保温的后台（2026-11 从 server.py 拆出）"""
import asyncio
import itertools
import json
import re
import time
import traceback
import uuid
import contextlib
from pathlib import Path
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel
from starlette.requests import ClientDisconnect
from core.session import resets_at
from core import api_calls, call_jobs, runtime, calls, diskq, hostfs, imgconv, rates
from accounts import sendcheck
from convo import ctxmap, ctxedit, spendmap, personas, naming, voice, summaries, keepwarm, memory
from convo import delivery as sendlog   # 交付凭据；say_in 里的局部变量 delivery 是后台交付任务，模块换个名字
from private import isolation
from remote import devices, sshgw, workdev
from accounts import quick_usage
from accounts import hot_slots
from family import subsessions, groupchat
from tools import todos, workflows
from ledger import users, reserve
from core.instance import base_account, web_account, CALL, DATA, WEEK_ONLY, API, PRESENT_AS, RELAY, account_family, api_models, model_family, DEFAULT_MODE, relay_model
from ledger.users import Who
# 保温、摘要的分叉碰过的缓存，会话冷热和预测拦截都要认（reserve.last_touch 那段说明）
reserve.TOUCHES += [keepwarm.touched_at, summaries.touched_at]
reserve.TOUCHED += [keepwarm.touched_since, summaries.touched_since]
from datetime import datetime
from accounts.routes import NO_ACCOUNT, QUOTA_KINDS, SWITCH_KINDS, after_turn, cold_pick, compact_pick, default_account, lane_of_text, limit_block, log_send_block, may_switch, switched_n, web_ranked
from core.files import private_call, project_roots, read_cwd, side_touched, tab_id, tab_path
from core.push import notify_live, WatchRound, WatchState, births, busy_sid, open_tab, open_tab_async, publish, send, subs, watch_step
from core.quota import cooling_until, quota
from core.routes import upload_dir
from core.runtime import EFFORTS, RESUME_TAG, SWITCH_TEXT, WATCH_SLOW_SECS, config, hooks
from core.side import HEAT_SIDE, report_seen, tab_heat
from core.tabs import AUTO_GO_FILE, Tab, _add_sp, accounts, auto_go, chosen_models, efforts, launch_effort, launch_model, limit_stop, modes, new_driver, record_lap_marks, remember_account, remember_effort, remember_mode, remember_model, remember_tags, run_mode, run_model, tab_model, said_in, save_staged, save_titles, saved, spend_view, staged, stamp, tabs, tid_sid, titles
from core.web import check_paid, check_see, check_web_account, full_only, hidden_from, plain_sub, seen_tab, todo_call, used_tab, who

router = APIRouter()   # server.py 在原来这批接口的位置 include_router，注册顺序和拆之前一样


@watch_step("自动继续")
async def watch_auto_go(r: WatchRound, st: WatchState):
    if r.now - st.at > AUTO_GO_GAP:   # 额度恢复后自动继续：看停着的会话到点没有（见 auto_go_tick）
        st.at = r.now
        t0 = time.monotonic()
        try:
            await auto_go_tick()
        except Exception as e:
            print(f"额度恢复后自动继续那一圈出错：{type(e).__name__}: {e}\n{traceback.format_exc()}", flush=True)
        r.lap("自动继续", t0)


@watch_step("拦下后切号")
async def watch_switch(r: WatchRound, st: WatchState):
    if not config.readonly:   # Claude 干到一半被预测拦截拦下：这一轮停下以后自动切号接着干（见 switch_tick）
        t0 = time.monotonic()
        try:
            await switch_tick()
        except Exception as e:
            print(f"拦下后自动切号那一圈出错：{type(e).__name__}: {e}\n{traceback.format_exc()}", flush=True)
        r.lap("拦下后切号", t0)


@watch_step("整段重写确认")
async def watch_rewrite(r: WatchRound, st: WatchState):
    if not config.readonly:   # aws 会话要整段重写、用户关了先确认的：这一轮停下以后替他确认、接着干（见 rewrite_tick）
        t0 = time.monotonic()
        try:
            await rewrite_tick()
        except Exception as e:
            print(f"替用户确认整段重写那一圈出错：{type(e).__name__}: {e}\n{traceback.format_exc()}", flush=True)
        r.lap("整段重写确认", t0)


@watch_step("记下在干活的")
async def watch_working(r: WatchRound, st: WatchState):
    if not config.readonly:   # 重启后自动续上：一直记着谁在干活；起来一会儿以后把上次停下时在干活的续上（见 resume_round）
        t0 = time.monotonic()
        try:
            note_working()
            st.err = ""
        except Exception as e:
            if f"{e}" != st.err:   # 同一个错只说一次，不每圈刷屏
                st.err = f"{e}"
                print(f"没记下哪些会话在干活（重启后自动续上要用）：{type(e).__name__}: {e}", flush=True)
        # 续上一圈要逐个拉起 CLI，以前串在推送循环里，重启后会话一多就要占很久，这段时间谁的消息都推不出去：
        # 和分预定一样另开任务跑，上一圈没完不开新的
        if (resume_todo and r.now - st.at > RESUME_GAP and time.time() - STARTED > RESUME_SETTLE
                and not (st.job and not st.job.done())):
            st.at = r.now
            st.job = asyncio.create_task(resume_round())
        r.lap("记下在干活的", t0)


@watch_step("发话确认")
async def watch_say_tick(r: WatchRound, st: WatchState):
    # 替人发的话送到没有（见 say_watch）：要拉起 CLI、重发，另开任务跑，上一圈没完不开新的
    if not config.readonly and say_watch and r.now - st.at > SAY_GAP and not (st.job and not st.job.done()):
        st.at = r.now
        st.job = asyncio.create_task(say_tick())


@watch_step("AI 起名")
async def watch_names(r: WatchRound, st: WatchState):
    if not config.readonly and r.now - st.at > NAME_GAP and naming.pending():   # AI 起的名字等 Claude 停下再写（见 apply_names）
        st.at = r.now
        t0 = time.monotonic()
        try:
            await apply_names()
        except Exception as e:
            print(f"写 AI 起的名字那一圈出错：{type(e).__name__}: {e}\n{traceback.format_exc()}", flush=True)
        r.lap("AI 起名", t0)


@watch_step("新建会话")
async def watch_births(r: WatchRound, st: WatchState):
    t0 = time.monotonic()
    for b in list(births.values()):   # 网页新建、还没写出记录的会话（见 Birth）
        publish_birth(b)
        if b.done_at and r.now - b.done_at > BIRTH_KEEP_SECS:
            births.pop(b.id, None)
    r.lap("新建会话", t0)


def switch_target(me: Who, paid_ok: bool, environment: str | None, current: str, path, payer: str | None,
                  model: str | None, new_bytes: int, images: int = 0, call_account: dict | None = None) -> str | None:
    """自动切号（顶层会话才换，见 accounts.routes.may_switch）：当前的号被预测拦截拦下了、或者上游报了限额，按自动挑号同一套排法（auto_ranked）从最宽裕的往下，
    挑第一个这次请求过得去的号（带着上下文换号整段算缓存写入，limit_block 会算进去）；上游 LIMIT_AVOID 之内拒过、之后窗口还没重置的号不挑（见 limit_hits、cooling_until）。
    一个都没有是 None，照旧拦下。回环入口照常切（额度用完了那边也要换号接着干），
    只是不切回同一个底层号。只在和当前的号同一家的号里挑（auto_ranked 的 family），同一家没有过得去的就照旧拦下。"""
    if account_family(current) == "awsquick":
        # aws 会话（Amazon Quick）绑定在号上的一个上游会话里（quickproxy 增量发送），换到别的 aws 号就要把整段上下文分段重写、等很久，
        # 用户还不知道原因（aws 会话不自动换号，整段重写需让用户知情）：照旧拦下，由用户自己决定换不换
        print(f"[自动切号] {current} 被拦下，是 aws 会话，不自动换号", flush=True)
        return None
    now = time.time()
    # 同站并号的两个号（present_as）界面上是一家，同一个模型走的是同一把钥匙（model_keys），切过去照样被拦，
    # 只会在两个号之间来回空转（比如两个号都回了没单价的模型名，会每十来秒互切一次），所以当成同一个号不挑
    face = lambda x: PRESENT_AS.get(base_account(x), base_account(x))
    # 新建会话（Birth）被拦下时还没有记录，path 是 None：sid 照 auto_account 的约定给 None
    sid = users.sid_of(path) if path else None
    for a, why in web_ranked(me, paid_ok, environment, account_family(current), sid, model):
        # 热会话名额占不到的号（hot_slots.check）也不挑：route_rows 把它排进了用光的那组，可它额度过得去、limit_block 会放行，切过去照样被名额拦下
        if face(a) == face(current) or now < cooling_until(a) or hot_slots.check(sid, a, payer or me.name):
            continue
        if not limit_block(path, payer, a, launch_model(a, None, model), new_bytes, images, call_account):
            print(f"[自动切号] {current} 被拦下，换成 {a}（{why}）", flush=True)
            return a
    return None


class VoiceBody(BaseModel):
    service: int
    appid: str
    apiKey: str = ""      # 留空沿用已存的
    apiSecret: str = ""


@router.put("/api/voice")
def put_voice(body: VoiceBody, me: Who = Depends(who)):
    """保存自己的讯飞语音输入配置（voice.set_keys）"""
    return {"voice": voice.set_keys(me, body.service, body.appid, body.apiKey, body.apiSecret)}


@router.delete("/api/voice")
def delete_voice(me: Who = Depends(who)):
    return {"voice": voice.clear(me)}


@router.post("/api/voice/sign")
def sign_voice(me: Who = Depends(who)):
    """每次开口问一声（voice.sign）：选了讯飞是签好的地址，浏览器拿它直连讯飞；选了 DeepSeek 是 proto deepseek，录完整段交给 /api/voice/asr"""
    return voice.sign(me)


class VoiceUseBody(BaseModel):
    use: str   # xfyun / deepseek


@router.put("/api/voice/use")
def put_voice_use(body: VoiceUseBody, me: Who = Depends(who)):
    """选讯飞还是 DeepSeek（voice.set_use）"""
    return {"voice": voice.set_use(me, body.use)}


@router.post("/api/voice/asr")
async def voice_asr(request: Request, me: Who = Depends(who)):
    """DeepSeek 语音识别：请求体就是整段 wav（voice.recognize）。边收边数，超过 8 MiB 就不收了；转发给 DeepSeek 要几秒，放进线程里等"""
    from starlette.concurrency import run_in_threadpool
    buf = bytearray()
    async for chunk in request.stream():
        buf += chunk
        if len(buf) > voice.ASR_MAX_BYTES:
            raise HTTPException(413, "录音超过 DeepSeek 一次 8 MiB 的上限")
    return await run_in_threadpool(voice.recognize, me, bytes(buf))


class Say(BaseModel):
    text: str
    images: list[dict] | None = None   # 网页里贴的图：[{media_type, data(base64)}]
    files: list[str] | None = None     # 回形针传好的文件（upload 回的路径），发话时在话后面写明放在哪
    staged: bool = False              # 把这个会话的待发的话一起带上（排在输入框这句前面）
    nonce: str | None = None          # 前端给这句话起的编号：后台核对额度拦下时，推送里带着它，前端认得出是哪一句被退回


class NewSession(BaseModel):
    nonce: str | None = None   # 首句也使用SDK用户消息uuid，不借正文匹配确认。
    environment: str = "shared"
    cwd: str
    text: str = ""
    images: list[dict] | None = None   # 首句贴的图：同 Say.images；不传时旧的纯文字新建照旧
    account: str | None = None
    tags: list[str] = []
    mode: str | None = None    # 新会话标签页上选的权限模式，不选就是 DEFAULT_MODE
    model: str | None = None   # 新会话标签页上选的模型，不选就按 Claude Code 自己的设置
    effort: str | None = None  # 新会话标签页上选的思考强度，不选就按 Claude Code 自己的设置
    visible: str | list[str] | None = None   # 新会话标签页上选的可见范围（登录的人才有），不选就是只有自己
    persona: str | None = None   # 新会话标签页上选的人设卡编号，空字符串是不用；不给就按这个人设的默认（personas.pick）
    personaConsent: str | None = None   # 弹窗里同意过的那一版的指纹（带命令、脚本或很长的卡第一次用时，见 personas.pick）
    remember: bool = False       # 从新会话标签页发的：记下这次选的，下次开新会话标签页照着填（选文件夹新建的对话框不记）
    rememberPersona: bool = True  # 交 False 是这次的卡不记成默认；现在的页面不交了（二次元关着也照样用默认卡），旧页面关了人设卡那一项时还会交
    devicesOff: list[str] = []   # 新会话页上取消勾选的工作设备（workdev.py）；默认什么都不取消，登记了的都能用
    todos: list[str] = []        # 从待办页勾选了几条发到新会话（todos.py）：建会话时记上从它们开出、替它认领


class TitleBody(BaseModel):
    title: str


@router.post("/api/tabs/{tid}/title")
async def set_title(tid: str, body: TitleBody, me: Who = Depends(who)):
    """给会话起个自己的名字。
    可对话模式：和 CLI 里的 /rename 一样，往 .jsonl 末尾追加一条 custom-title 记录，终端的 /resume 列表里也是新名字。
    只读模式：只记在 titles.json 这个小文件里，绝不去改主人的 .jsonl；留空就恢复成记录里的标题。"""
    tab = used_tab(tid, me)
    name = body.title.strip()[:80]
    if not config.readonly:
        rename_in_log(tab, name)
        naming.forget(tab.sid)   # 用户自己起的名字，AI 之前起的、还没写进去的都作废（naming.py）
    elif name:
        titles[tid] = name
        save_titles()
    elif titles.pop(tid, None):
        save_titles()
    if owner := users.owner_of(tab.sid):   # 会话归属的用户别的设备上的侧边栏跟上新名字（side_feed_tick）
        side_touched.add(owner)
    return tab.brief()


def rename_in_log(tab: Tab, name: str):
    """照 /rename 的样子写一条 custom-title。网页连着的 CLI 进程内存里还记着旧名字，以后可能把旧名字再写一遍，
    所以 Claude 正在干活时不让改；空闲的就收掉，下次发话再续接，续接时读到的就是新名字。"""
    if not name:
        raise HTTPException(400, "名称不能为空")
    if (d := tab.driver) and d.running:
        raise HTTPException(409, "Claude 正在运行，请在本轮结束后重命名")
    try:
        append_title(tab.session.path, name)
    except OSError as e:
        raise HTTPException(500, f"无法写入会话记录：{e}")
    if not getattr(tab.driver, "no_model_auth", False):   # 反重力常驻进程内存里不记 custom-title，不用为改名收掉重起
        tab.drop_driver()
    if titles.pop(tab.id, None):   # 以前在只读模式下起的名字会压过记录里的，去掉它
        save_titles()
    tab.session.poll()


def append_title(path, name: str):
    """往会话记录末尾追加一条 custom-title（网页改名和 AI 起名都走这里）；写不进去抛 OSError。"""
    line = json.dumps({"type": "custom-title", "customTitle": name, "sessionId": path.stem},
                      ensure_ascii=False, separators=(",", ":"))
    with path.open("rb") as f:   # 万一最后一行没换行，先补上，别把两条记录粘在一起
        size = f.seek(0, 2)
        if size:
            f.seek(-1, 2)
        gap = bool(size) and f.read(1) != b"\n"
    with path.open("a", encoding="utf-8") as f:
        f.write(("\n" if gap else "") + line + "\n")


def last_custom_title(path) -> str:
    """整份记录里最近的 custom-title：会话没开着标签页时用（AI 起的名字等到标签页收掉了才写）。
    只看尾巴可能漏掉很早以前起的名字，漏了就会把用户起的名字当成没有，所以整份看；先按字节筛，含那个词的行才解析。"""
    found = ""
    with path.open("rb") as f:
        for line in f:
            if b'"custom-title"' in line:
                with contextlib.suppress(ValueError):
                    found = json.loads(line).get("customTitle") or found
    return found


def name_title(sid: str) -> str:
    """会话记录里最近的 custom-title（naming.title_of，ccname 在线程里问）。ccname 只会从连着 CLI 的会话里来：
    要么开着标签页，要么是还没写出记录的新会话（Birth，那就还没有名字）。都不是就说找不到，不能当成没有名字。"""
    tab = next((t for t in list(tabs.values()) if t.sid == sid), None)
    if tab:
        return tab.session.info.get("customTitle") or ""
    if f"birth-{sid}" in births:
        return ""
    raise HTTPException(409, "查看器这会儿找不到这个会话的标签页，过一会儿再试")


naming.title_of = name_title


def name_nudge(d: runtime.Driver) -> str:
    """起名提醒（chat.Driver.on_name：主对话里工具执行后、用户发话时，在线程里跑）。条件见 naming.py：
    上下文到了、用户说了够多句、AI 调用了够多次工具、还没有用户起的名字，每个会话只提醒一次。
    便宜的先看：提醒过的、无主会话（ccname 认不出人）、上下文还小的直接返回，不去数条目。"""
    sid = d.session_id
    if not personas.socket_path or naming.nudged(sid) or not users.owner_of(sid):
        return ""
    tab = next((t for t in list(tabs.values()) if t.driver is d), None)
    if not tab:
        return ""
    s = tab.session
    # 驱动的准数一轮结束才更新，一轮里头用记录里最后一次调用的大小（session.py 的 context）
    ctx = max((d.ctx or {}).get("total") or 0, s.info.get("context") or 0)
    if ctx < naming.NUDGE_CTX:
        return ""
    kind, title = naming.status(sid, s.info.get("customTitle"))
    if kind == "user":
        return ""
    items = list(s.items)
    # 用户说的话：不算 CLI 自己塞的（auto）、重复追加的（dup），一条消息里单独拆出来的图片也不另算
    said = sum(1 for x in items if x.get("kind") == "user" and x.get("text") and not x.get("auto") and not x.get("dup"))
    tools = sum(1 for x in items if x.get("kind") == "tool" and not x.get("dup"))
    from convo import chat
    return naming.nudge(sid, kind, title, ctx, said, tools, chat.name_cmd(bool(d.environment)))


NAME_GAP = 2   # 后台循环每隔这么多秒看一次有没有 AI 起的名字等着写（apply_names）


async def apply_names():
    """AI 起的名字（naming.py 的待写）等 Claude 停下再写进会话记录：这一轮结束、没有排着的话、后台任务和约好的叫醒，
    或者 CLI 已经收掉了。写完和网页改名一样收掉 CLI（它内存里记着旧名字，见 rename_in_log）；有后台任务、约好叫醒时收掉会断了它们，所以接着等。
    写之前再看一次：这期间用户自己起了名字，又不是用户要 AI 改的（没加 --force），就不写。"""
    from convo import chat
    live = list(personas.drivers()) or list(chat.LIVE)
    for sid, p in naming.pending().items():
        tab = next((t for t in list(tabs.values()) if t.sid == sid), None)
        d = tab.driver if tab else next((x for x in live if x.session_id == sid and x.alive), None)
        if d and d.alive and (d.running or d.waiting_bg() or d.next_wake()):
            continue
        if d and not tab:
            continue   # 新建的会话还没交给标签页（Birth），等它交过去
        try:
            path = None
            if tab:
                title = tab.session.info.get("customTitle") or ""
            else:
                path = await asyncio.to_thread(calls.find, sid)
                if not path:
                    if f"birth-{sid}" not in births:
                        naming.drop(sid)
                        print(f"会话 {sid} AI 起的名字「{p['name']}」没写：找不到这个会话的记录", flush=True)
                    continue
                title = await asyncio.to_thread(last_custom_title, path)
            kind, _ = naming.status(sid, title)
            if kind == "user" and not p.get("force"):
                naming.drop(sid)
                print(f"会话 {sid} AI 起的名字「{p['name']}」没写：用户自己起了名字「{title}」", flush=True)
                continue
            if title != p["name"]:
                if tab:
                    rename_in_log(tab, p["name"])
                else:
                    await asyncio.to_thread(append_title, path, p["name"])
            naming.written(sid, p["name"])
            if tab:
                publish(tab)
            if owner := users.owner_of(sid):
                side_touched.add(owner)
            print(f"会话 {sid} 改名为 AI 起的「{p['name']}」", flush=True)
        except Exception as e:
            why = e.detail if isinstance(e, HTTPException) else f"{type(e).__name__}: {e}"
            if naming.failed(sid, why):
                print(f"会话 {sid} AI 起的名字「{p['name']}」没写进去：{why}，过一会儿再试", flush=True)


# 会话摘要（summaries.py）：后台每 SUMMARY_GAP 秒清点一次，到点的会话从主会话分叉出去写，不进主会话的上下文
SUMMARY_GAP = 30
SUMMARY_TAIL = 2 << 20   # 找主会话最后一条回复只读文件末尾这么多字节
summary_running: set[str] = set()
summary_tasks: set[asyncio.Task] = set()


def _iso_ts(ts: str) -> float | None:
    from datetime import datetime
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
    except (AttributeError, ValueError):
        return None


def summary_tail(path: Path) -> tuple[str, str, str] | None:
    """主会话最后一条真的回复：(时刻, 回复编号, 模型)。侧链、CLI 自己补的 <synthetic> 不算；读文件末尾一段就够。
    CLI 按内容块一块写一行，最后一行的时刻就是这次调用结束的时候。"""
    with path.open("rb") as f:
        size = f.seek(0, 2)
        f.seek(max(0, size - SUMMARY_TAIL))
        lines = f.read().splitlines()
    for raw in reversed(lines):
        if b'"type":"assistant"' not in raw:
            continue
        try:
            e = json.loads(raw)
        except ValueError:
            continue
        m = e.get("message") or {}
        if e.get("type") == "assistant" and not e.get("isSidechain") and m.get("id") and m.get("model") != "<synthetic>":
            return e.get("timestamp") or "", m["id"], m.get("model") or ""
    return None


def summary_candidates(now: float) -> list[dict]:
    """该写摘要的会话（在线程里跑）：会话归属的用户在名单里（summaries.USERS）、不是工作流、独立环境和归档的、上一次调用结束正好过了 45 分钟，
    号是做的那几家、和会话现在选的号和模型一样，上下文和调用次数比上次触发多出够多。"""
    if summaries.broken or config.readonly:
        return []
    out = []
    roots = list(project_roots())
    snap = calls.snapshot(roots)
    for root in roots:
        base = str(root).rstrip("/") + "/"
        for sid, rel in (snap.mains.get(str(root)) or {}).items():
            st = snap.stats.get(base + rel)
            if not st or st[1] < now - summaries.LATE - 60 or sid in summary_running:
                continue   # 最后一次调用结束不会晚于文件最后修改的时候
            owner = users.owner_of(sid)
            if not owner or (summaries.USERS is not None and owner not in summaries.USERS):
                continue
            if workflows.is_run(sid) or isolation.for_sid(sid) or users.is_archived(sid):
                continue   # 归档的会话没人用，不为它花钱写摘要
            path = root / rel
            try:
                tail = summary_tail(path)
                if not tail or (end := _iso_ts(tail[0])) is None or not summaries.IDLE <= now - end <= summaries.LATE:
                    continue
                main = calls.one_file(path)   # 以前在这里不拿锁直接调 file_calls，和别的线程同时改调用表的缓存
            except OSError:
                continue
            ts, mid, model = tail
            use = (main.get(mid) or {}).get("use") or {}
            ctx = (use.get("in") or 0) + (use.get("cw") or 0) + (use.get("cr") or 0)
            account = api_calls.INDEX.account(mid)
            family = account_family(account) if account else ""
            if not account or family not in summaries.FAMILIES or summaries.stopped(family):
                continue
            tid = tab_id(path)
            tab = tabs.get(tid)
            now_account = tab.account if tab else accounts.get(tid)
            if now_account and base_account(now_account) != base_account(account):
                continue   # 换过号：缓存在原来的号上，不切号才做
            selected = tab_model(tab) if tab else (chosen_models.get(tid) or {}).get('model')
            if selected and not reserve.same_model(selected, model):
                continue   # 已确认的会话模型变了，不按旧模型保温或写摘要
            if not summaries.due(sid, ctx, len(main)):
                continue
            out.append({"sid": sid, "path": path, "mtime": st[1], "tid": tid, "owner": owner, "account": account,
                        "family": family, "model": model, "ctx": ctx, "calls": len(main), "end": ts})
    return out


SummaryDriver = None   # 写摘要的分叉驱动，第一次用时才建：Driver 要等启动时才从 chat 导入（见 summary_driver_class）


def summary_driver_class():
    """写摘要的分叉：选项和主会话一样（缓存才命得中），工具一律拒绝，一轮结束就收。会话保温也用它，只换一句拒绝工具的理由（deny_why）。"""
    global SummaryDriver
    from convo import chat
    from claude_agent_sdk import ResultMessage

    class _SummaryDriver(chat.Driver):
        deny_why = "现在是在后台写会话摘要，不能调用工具，请直接按要求写出来"
        memory_snap = False   # 分叉的编号不拍记忆快照：系统提示词随后换成照主会话的（memory.snapshot 不带 cwd）

        async def _guard(self, inp, tool_use_id, ctx):
            out = await super()._guard(inp, tool_use_id, ctx)
            if out.get("continue_") is False:
                return out
            if inp.get("hook_event_name") == "PreToolUse":
                return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                               "permissionDecisionReason": self.deny_why}}
            return out

        async def _serve(self, client, retry):
            text = await self.inbox.get()
            self._new_turn()
            self.turn = True
            await client.query(text)
            async for msg in client.receive_response():
                self._handle(client, msg)
                if isinstance(msg, ResultMessage):
                    self.task_result = {"result": msg.result, "usage": msg.usage, "is_error": msg.is_error,
                                        "stop_reason": msg.stop_reason}
                    return None
            raise RuntimeError("运行结束前没有收到结果标记")

    SummaryDriver = _SummaryDriver
    return SummaryDriver


def summary_claim(fork: str, me: Who, base_sid: str):
    """分叉出来的会话记在原会话主人名下（照常计费），标成工作流：会话列表、搜索、回忆都不显示它。"""
    users.claim(fork, me, [])
    with users._lock:
        if fork in users.owners:
            users.owners[fork]["workflow"] = {"summary": base_sid}
            users._save(users.OWNERS_FILE, users.owners)


def background_model(c: dict) -> str:
    """后台分叉沿用候选会话的明确选择；排队期间换号/换模型就取消，不套默认。"""
    tab = tabs.get(c['tid'])
    account = tab.account if tab else accounts.get(c['tid'])
    if account and base_account(account) != base_account(c['account']):
        raise RuntimeError('会话已换账号，取消本次后台分叉')
    selected = tab_model(tab) if tab else launch_model(c['account'], None, (chosen_models.get(c['tid']) or {}).get('model') or c['model'])
    if not reserve.same_model(selected, c['model']):
        raise RuntimeError('会话已换模型，取消本次后台分叉')
    return selected


async def summary_run(c: dict):
    from convo import chat
    from dataclasses import replace
    sid, d, summary, why, usage, fork = c["sid"], None, None, "", None, ""
    extra = {"account": c["account"], "model": c["model"], "ctx": c["ctx"]}
    try:
        me = users.Who(c["owner"], c["owner"] in users.ADMINS)
        tab = tabs.get(c["tid"])
        account = c["account"]
        model = background_model(c)
        effort = launch_effort((efforts.get(c["tid"]) or {}).get("effort"), account, None, model)
        mode = run_mode(account, modes.get(c["tid"], DEFAULT_MODE))
        cwd = await asyncio.to_thread(read_cwd, c["path"], c["mtime"])
        if not cwd:
            raise RuntimeError("会话记录里没有工作目录")
        await asyncio.to_thread(check_paid, me, sid, account)
        if block := await asyncio.to_thread(limit_block, c["path"], c["owner"], account, model,
                                            len(summaries.PROMPT.encode())):
            raise RuntimeError(block)
        fork = str(uuid.uuid4())
        extra["fork"] = fork
        await asyncio.to_thread(summary_claim, fork, me, sid)
        d = (SummaryDriver or summary_driver_class())(fork, cwd, False, account, mode=mode, model=model, effort=effort)
        # 建好以后、事件循环还没跑到它的任务之前换成分叉：从主会话读历史，系统提示词照主会话的拼（CLI 续接时其实沿用记录里第一次的）
        d.options = replace(d.options, resume=sid, fork_session=True, session_id=fork,
                            system_prompt={"type": "preset", "preset": "claude_code",
                                           "append": chat.session_prompt(sid, False, chat.prompt_ratio(model, account))})
        d.send(summaries.PROMPT)
        try:
            await asyncio.wait_for(asyncio.shield(d.task), summaries.TIMEOUT)
        except asyncio.TimeoutError:
            raise RuntimeError(f"超过 {summaries.TIMEOUT} 秒没写完") from None
        result = getattr(d, "task_result", None)
        if d.blocked or d.error:
            raise RuntimeError(d.blocked or d.error)
        if not result:
            raise RuntimeError("没有拿到结果")
        usage = result.get("usage")
        if result.get("is_error"):
            raise RuntimeError(f"回复出错（{result.get('stop_reason')}）")
        text = result.get("result") or ""
        try:
            summary = summaries.parse(text)
        except ValueError as e:   # 回复开头一起记下：只记「没有长摘要」的话查不出是什么回复
            raise RuntimeError(f"{e}（回复开头：{text[:200] or '空的'}）") from None
    except Exception as e:
        why = str(getattr(e, "detail", e))
    finally:
        if d:
            if not d.task.done():
                d.task.cancel()
            await asyncio.gather(d.task, return_exceptions=True)
            try:   # 和网页、工作流一样按真实会话记录记调用是哪个号发的，账照常算
                if path := await asyncio.to_thread(calls.find, fork):
                    await asyncio.to_thread(api_calls.record, path, d.account, "web")
            except Exception as e:
                why = why or f"调用归属收尾失败：{e}"
        hit = summaries.done(sid, c["family"], summary, why, usage, extra)
        try:   # 起名出错（比如这会儿没开着标签页，name_title 抛 409）不能拦住下面的收尾：不然 summary_running 一直留着它，
            named = naming.propose(sid, summary["name"]) if summary else ""   # 到重启前这个会话都不再摘要、也不再保温
        except Exception as e:
            named = f"起名出错：{getattr(e, 'detail', e)}"
        rate = f"，缓存命中 {hit:.0%}" if hit is not None else ""
        if summary:
            print(f"会话 {sid} 写好了摘要（{c['account']}，上下文 {c['ctx'] // 1000}K{rate}）"
                  + (f"，名字没起：{named}" if named else ""), flush=True)
        else:
            print(f"会话 {sid} 的摘要没写成（{c['account']}{rate}）：{why}", flush=True)
        if summaries.stopped(c["family"]):
            print(f"{c['family']} 这一家的号连着 {summaries.BAD_LIMIT} 次没命中缓存，会话摘要在这家的号上先停做，重启后重新开始", flush=True)
        summary_running.discard(sid)


# 会话保温（keepwarm.py）：和会话摘要同一个后台循环，摘要先挑，保温后挑（摘要的分叉也算碰过缓存）
warm_running: set[str] = set()
warm_tails: dict[str, tuple[float, tuple | None]] = {}   # 会话记录 → (清点时的修改时刻, summary_tail)：文件没动过就不再读末尾


def warm_candidates(now: float) -> list[dict]:
    """该保温的会话（在线程里跑）：普通 Claude 订阅号（plain_sub）、不是工作流、独立环境和归档的、这会儿没在跑，
    最后一次碰到缓存（主会话最后一次调用、发出去了的摘要分叉和保温里最晚的）以后正好过了 45～50 分钟，
    离主会话最后一次调用不到 12 小时、不在半夜，号和模型和最后一次调用一样，这次空闲没停（keepwarm.stopped）。
    12 小时内动过的会话每 30 秒都要看一遍，末尾按文件修改时刻记着，没动过的不再读。"""
    global warm_tails
    if keepwarm.broken or config.readonly or keepwarm.night(now) or keepwarm.stopped_all():
        return []
    out, tails = [], {}
    roots = list(project_roots())
    snap = calls.snapshot(roots)
    for root in roots:
        base = str(root).rstrip("/") + "/"
        for sid, rel in (snap.mains.get(str(root)) or {}).items():
            st = snap.stats.get(base + rel)
            if not st or st[1] < now - keepwarm.MAX_SPAN - 60 or sid in warm_running or sid in summary_running:
                continue   # 最后一次调用结束不会晚于文件最后修改的时候
            if not users.owner_of(sid) or workflows.is_run(sid) or isolation.for_sid(sid) or users.is_archived(sid):
                continue
            path = root / rel
            try:
                got = warm_tails.get(str(path))
                tail = got[1] if got and got[0] == st[1] else summary_tail(path)
            except OSError:
                continue
            tails[str(path)] = (st[1], tail)
            if not tail or (end := _iso_ts(tail[0])) is None or now - end > keepwarm.MAX_SPAN:
                continue
            ts, mid, model = tail
            touch = max(end, keepwarm.touched(sid, ts) or 0, summaries.touched(sid, ts) or 0)
            if not keepwarm.IDLE <= now - touch <= keepwarm.LATE or keepwarm.stopped(sid, ts):
                continue
            account = api_calls.INDEX.account(mid)
            if not account or not plain_sub(account) or hot_slots.limited(account):
                continue   # 限热会话名额的号不保温：保温一直续着缓存，一个会话就一直占着名额（hot_slots.py）
            tid = tab_id(path)
            tab = tabs.get(tid)
            now_account = tab.account if tab else accounts.get(tid)
            if now_account and base_account(now_account) != base_account(account):
                continue   # 换过号：缓存在原来的号上
            selected = tab_model(tab) if tab else (chosen_models.get(tid) or {}).get('model')
            if selected and not reserve.same_model(selected, model):
                continue   # 已确认的会话模型变了，不按旧模型保温或写摘要
            if busy_sid(sid):
                continue   # 在跑的会话自己会续上；一轮做到一半的记录分叉出去前缀也对不上
            out.append({"sid": sid, "path": path, "mtime": st[1], "tid": tid, "owner": users.owner_of(sid),
                        "account": account, "model": model, "end": ts, "endTs": end})
    warm_tails = tails
    return out


async def warm_run(c: dict):
    """保温一次：照 summary_run 从主会话分叉（号、模型、思考强度、权限模式、系统提示词都一样），
    带 --no-session-persistence 不写记录，所以不登记分叉、不记调用归属；只要回一个数字（keepwarm.PROMPT）。"""
    from convo import chat
    from dataclasses import replace
    sid, d, usage, reply, why, at = c["sid"], None, None, "", "", 0.0
    try:
        me = users.Who(c["owner"], c["owner"] in users.ADMINS)
        tab = tabs.get(c["tid"])
        account = c["account"]
        model = background_model(c)
        effort = launch_effort((efforts.get(c["tid"]) or {}).get("effort"), account, None, model)
        mode = run_mode(account, modes.get(c["tid"], DEFAULT_MODE))
        cwd = await asyncio.to_thread(read_cwd, c["path"], c["mtime"])
        if not cwd:
            raise RuntimeError("会话记录里没有工作目录")
        await asyncio.to_thread(check_paid, me, sid, account)
        if block := await asyncio.to_thread(limit_block, c["path"], c["owner"], account, model,
                                            len(keepwarm.PROMPT.encode())):
            raise RuntimeError(block)
        fork = str(uuid.uuid4())
        d = (SummaryDriver or summary_driver_class())(fork, cwd, False, account, mode=mode, model=model, effort=effort)
        d.deny_why = "现在是在后台给会话保温，不能调用工具，请直接回复一个数字"
        # 保温的分叉不登记归属的用户、不写记录（--no-session-persistence），钩子和请求刚发出时那道复核（guard、check）
        # 按分叉编号找不到付款人和记录：付款人成了 None，限量号上一律按付不起算，估算又当成会话的第一次请求，保温全会被拦。
        # 所以由这里告诉它们：钱照主会话归属的用户算，上下文照主会话的记录估
        d.payer, d.ctx_path = c["owner"], c["path"]
        d.options = replace(d.options, resume=sid, fork_session=True, session_id=fork,
                            system_prompt={"type": "preset", "preset": "claude_code",
                                           "append": chat.session_prompt(sid, False, chat.prompt_ratio(model, account))},
                            extra_args={**d.options.extra_args, "no-session-persistence": None})
        at = time.time()
        d.send(keepwarm.PROMPT)
        try:
            await asyncio.wait_for(asyncio.shield(d.task), keepwarm.TIMEOUT)
        except asyncio.TimeoutError:
            raise RuntimeError(f"超过 {keepwarm.TIMEOUT} 秒没回") from None
        result = getattr(d, "task_result", None)
        usage = (result or {}).get("usage")
        if d.blocked or d.error:
            raise RuntimeError(d.blocked or d.error)
        if not result:
            raise RuntimeError("没有拿到结果")
        if result.get("is_error"):
            raise RuntimeError(f"回复出错（{result.get('stop_reason')}）")
        reply = (result.get("result") or "").strip()
    except Exception as e:
        why = str(getattr(e, "detail", e))
    finally:
        if d:
            if not d.task.done():
                d.task.cancel()
            await asyncio.gather(d.task, return_exceptions=True)
        hit = keepwarm.done(sid, c["end"], c["endTs"], at, usage, reply, why)
        u = usage or {}
        ctx = (u.get("input_tokens") or 0) + (u.get("cache_creation_input_tokens") or 0) + (u.get("cache_read_input_tokens") or 0)
        rate = f"，上下文 {ctx // 1000}K，缓存命中 {hit:.0%}，写入 {(u.get('cache_creation_input_tokens') or 0) // 1000}K" \
            if hit is not None else ""
        if why:
            print(f"会话 {sid} 没保温成（{c['account']}{rate}）：{why}", flush=True)
        else:
            stop = keepwarm.stopped(sid, c["end"])
            print(f"会话 {sid} 保温了（{c['account']}{rate}）" + (f"，这次空闲不再保温：{stop}" if stop else ""), flush=True)
        if keepwarm.stopped_all():
            print(f"会话保温连着 {keepwarm.BAD_LIMIT} 次没命中缓存，先整个停下，重启后重新开始", flush=True)
        warm_running.discard(sid)


async def summary_loop():
    while True:
        await asyncio.sleep(SUMMARY_GAP)
        try:
            found = await asyncio.to_thread(summary_candidates, time.time())
        except Exception as e:
            print(f"会话摘要清点出错：{type(e).__name__}: {e}\n{traceback.format_exc()}", flush=True)
            found = []   # 不跳过这一格：下面的保温照常清点
        for c in found:
            if len(summary_running) >= summaries.AT_ONCE:
                break
            summaries.begin(c["sid"], c["ctx"], c["calls"], c["end"])
            summary_running.add(c["sid"])
            t = asyncio.create_task(summary_run(c))
            summary_tasks.add(t)
            t.add_done_callback(summary_tasks.discard)
        try:   # 摘要先挑完、先登记（summaries.begin），保温清点时才认得出刚触发的摘要
            warm = await asyncio.to_thread(warm_candidates, time.time())
        except Exception as e:
            print(f"会话保温清点出错：{type(e).__name__}: {e}\n{traceback.format_exc()}", flush=True)
            continue
        for c in warm:
            if len(warm_running) >= keepwarm.AT_ONCE:
                break
            warm_running.add(c["sid"])
            t = asyncio.create_task(warm_run(c))
            summary_tasks.add(t)
            t.add_done_callback(summary_tasks.discard)


@router.get("/api/tabs/{tid}/summary")
def session_summary(tid: str, me: Who = Depends(who)):
    """会话信息里显示的摘要（短的在前，点开看长的）；还没有是 null。前端把 404 当成旧后端没有这个接口，所以别的情况不回 404。"""
    if tid not in tid_sid:
        raise HTTPException(409, "服务器已重启，尚未载入该会话：请重新打开该会话后重试")
    check_see(me, tid_sid[tid])
    s = summaries.get(tid_sid[tid])
    return {"summary": {k: s.get(k) for k in ("short", "long", "at")} if s else None}


class ModeBody(BaseModel):
    mode: str


@router.post("/api/tabs/{tid}/mode", dependencies=[Depends(full_only)])
async def set_mode(tid: str, body: ModeBody, me: Who = Depends(who)):
    """换网页对话用的权限模式；Claude 正在跑就当场切换，否则下次发话时生效。"""
    if body.mode not in runtime.MODES:
        raise HTTPException(400, f"不支持的模式：{body.mode}")
    tab = used_tab(tid, me)
    # 先让 CLI 切，切成功了再记下来：先记的话 CLI 一拒绝，页面上显示的、文件里存的就成了没切成功的模式，
    # 实际还按原来的模式跑，下次重新拉起 CLI 又会悄悄变过去
    if (d := tab.driver) and d.alive:
        try:
            await d.set_mode(run_mode(d.account, body.mode))   # GPT 号上选 auto 实际按 dontAsk 跑（见 run_mode）
        except Exception as e:
            raise HTTPException(500, f"切换失败，仍为 {tab.mode}：{e}")
    await remember_mode(tab, body.mode)
    return tab.brief()


@router.post("/api/tabs/{tid}/say", dependencies=[Depends(full_only)])
async def say(tid: str, body: Say, me: Who = Depends(who)):
    """往这个会话里发一句话；Claude 正忙就排在后面。回复会照常写进 .jsonl、推到页面上。
    staged=true 时，待发的话和这一句作为同一条消息里的几段文字一起发出（Claude 只回一次，记录里是几个气泡），交给 CLI 以后清空。
    只做马上能做完的检查就回复（前端「正在把这句话送到查看器」只代表浏览器到服务器这段路）：
    核对额度、拉起 CLI 都在后台，走到哪一步照常推送；被拦下就推一条 rejected（带着 nonce），前端把这句话退回、给重试。"""
    if body.nonce and body.nonce.startswith('fifo1.'):
        import sys
        from convo import web_fifo
        return web_fifo.accept(sys.modules[__name__], tid, body, me)
    return await say_in(tid, body, me)


class InputCheck(BaseModel):
    items: list[dict]          # [{nonce, since(浏览器发出时刻 ms), uuid(收到过的回执编号，可无)}]
    seal: bool = False         # 确认没收到的当场封存：前端要重发、取回编辑之前带上


@router.post("/api/tabs/{tid}/inputs/check", dependencies=[Depends(full_only)])
async def inputs_check(tid: str, body: InputCheck, me: Who = Depends(who)):
    """送达待确认的气泡来问这几条到底到没到（convo/delivery.py）。先在线程里把记录读到最新，
    再在事件循环上一口气核对、封存，中间不让出，同编号的晚到请求插不进来。"""
    if not 1 <= len(body.items) <= 96:
        raise HTTPException(400, '缺少要核对的消息')
    tab = used_tab(tid, me)
    s = tab.session

    def fresh_records():
        s.poll()
        with s.lock:
            tab.live.records(s)
    await asyncio.to_thread(fresh_records)
    try:
        return {'results': sendlog.check_tab(tab, me, body.items, body.seal)}
    except OSError as e:
        raise HTTPException(503, f'交付凭据读不出来（{e}），暂时无法确认是否送达') from None


@router.post("/api/tabs/{tid}/inputs/cancel", dependencies=[Depends(full_only)])
async def inputs_cancel(tid: str, body: dict, me: Who = Depends(who)):
    """取消还在排队、没开始交付的一条；开始交付了就如实说取消不了。"""
    n = body.get('nonce')
    if not isinstance(n, str) or not n or len(n) > 160:
        raise HTTPException(400, '缺少消息编号')
    import sys
    return sendlog.cancel(sys.modules[__name__], used_tab(tid, me), me, n)


@router.post("/api/births/check", dependencies=[Depends(full_only)])
async def births_check(body: dict, me: Who = Depends(who)):
    """建新会话的请求没等到回复：问服务器这个首句编号建没建、建到哪了。查不到、封存了才让前端重新建。"""
    n = body.get('nonce')
    if not isinstance(n, str) or not n or len(n) > 160:
        raise HTTPException(400, '缺少消息编号')
    try:
        r = sendlog.check_birth(births, me, n, body.get('since'), bool(body.get('seal')))
    except OSError as e:
        raise HTTPException(503, f'交付凭据读不出来（{e}），暂时无法确认新会话是否建成') from None
    if r['state'] == 'lost' and r.get('sid'):
        if path := await asyncio.to_thread(calls.find, r['sid']):
            r['path'] = str(path)
    return r


async def say_in(tid: str, body: Say, me: Who, lead: str = "", qun: bool = True) -> dict:
    """say 的本体。lead 是查看器替用户加在这句话前面的一段（插话分身的交接说明，见 handoff），在同一条消息里单独一段。
    qun：是用户在这个页面上说的话（群聊会话里要进群、按 @ 交给谁）；群聊里转交给被 @ 的成员时是 False，不再进一次群。"""
    marks = [("say", time.time())]   # 这一轮各步的时刻（见 chat.Driver.lap_mark），交话时交给驱动
    queued = [x["text"] for x in staged.get(tid, [])] if body.staged else []
    if not body.text.strip() and not body.images and not body.files and not queued:
        raise HTTPException(400, "请输入内容")
    tab = used_tab(tid, me)
    stops = tab.stops   # 这句话是按打断之前还是之后发的（见 hand_over）
    if body.files:   # 文件的说明接在这句话后面，记录里、气泡里都看得到传了什么、放在哪
        note = await asyncio.to_thread(upload_note, tab, body.files)
        body.text = f"{body.text.rstrip()}\n\n{note}" if body.text.strip() else note
    errs: list[str] = []   # 群聊里 @ 的别的成员没交过去的原因，回复里带给前端
    if qun and groupchat.root_of(tab.sid):
        if (out := await qun_route(tab, body, me, bool(lead), errs)) is not None:
            return out
    async with tab.say_lock:
        await asyncio.to_thread(prepare_speak, tab, me)
        marks.append(("prepared", time.time()))
        notes, note, upto = [], "", 0.0
        if not (tab.driver and tab.driver.running) and not tab.prep:   # 回复里就带上「查看器在核对额度」，不空着一拍
            # 新的一轮（正在跑时插的话并进这一轮，不算）：是子会话的话，用户自己开的这一轮停下不叫醒父会话；
            # 是父会话的话，攒着等它下一轮的汇报（用户自己在分身里说话引起的）拼成一段放在这句话前面，
            # 同一条消息里单独一段（session 按段认出汇报，画成一行小字）（同桌面版，subsessions.user_drove）
            if subsessions.parent_of(tab.sid):
                # 交代的第一句还没开工（被提交前的钩子扔掉了，用户「放回输入框」重发这类）：这一轮就是它的第一轮，照常叫醒父会话、
                # --now 照样管用（不然重发的那句会被当成用户自己说话，汇报一直扣着）；查看器不再替它重发那句
                if await asyncio.to_thread(subsessions.is_opening, tab.sid):
                    unwatch_say(tab.sid, "brief")
                else:
                    await asyncio.to_thread(subsessions.user_drove, tab.sid)
            if notes := await asyncio.to_thread(subsessions.quiet_due, tab.sid):
                upto = time.time()
                note = await asyncio.to_thread(subsessions.compose, notes)
            tab.prep = {"kind": "checking", "step": "quota", "t0": time.monotonic()}
            notify_live(tab)
        if body.nonce is None or (getattr(tab,'_fifo_attempt',None) or {}).get('nonce') != body.nonce:
            # 和收下在同一拍：核对时确认没收到、已经封存的编号，晚到的原请求到这里被拒，不和重发的那条重复
            sendlog.refuse_sealed(body.nonce)
            tab.live.accept(body.nonce, queued + [body.text], len(body.images or []), tab.session)
        notify_live(tab)
        delivery = asyncio.create_task(speak_later(tab, me, body.text, body.images, [note] * bool(note) + [lead] * bool(lead) + queued,
                                                  body.nonce, marks, bool(queued), (notes, upto), stops))
    # 网页收件箱已回执；消费者等这一单实际交话，不能只等新建后台任务。
    if getattr(tab, '_web_task', None) is asyncio.current_task():
        pre_send = await delivery
        if pre_send is not None: return pre_send
    return {**tab.brief(), "acceptedText": body.text, "qunErr": errs}


async def qun_route(tab: Tab, body: Say, me: Who, plain: bool, errs: list[str]) -> dict | None:
    """群聊会话里用户在 tab 的页面上说了一句（groupchat.py）：这句话进群，所有成员都看得到；
    话里有 @号码（行首或空格后面的）就只交给被 @ 的成员（正在干活的算插话），当前页面的会话不叫醒，没有就照常交给当前页面的会话。
    交给别的成员走它们各自的 say_in（核对额度、记账、拉起 CLI 都照常）。当前页面的会话也要交就返回 None，由 say_in 接着照常发；
    不交就返回快照，带 qunHere 假（前端撤掉发送中的气泡，这句话照群里的气泡画）。plain：插话分身那句，只交给本体，不看 @。"""
    try:
        targets = [] if plain else await asyncio.to_thread(groupchat.parse_at, tab.sid, body.text)
    except groupchat.Bad as e:
        raise HTTPException(400, str(e)) from None
    to = targets or [tab.sid]
    await asyncio.to_thread(groupchat.post_user, tab.sid, body.text, to, len(body.images or []))
    for sid in to:
        if sid == tab.sid:
            continue
        other = next((t for t in list(tabs.values()) if t.sid == sid), None)
        try:
            if not other:
                path = await asyncio.to_thread(calls.find, sid)
                if not path:
                    raise HTTPException(404, "会话记录找不到了")
                other = await open_tab_async(path, False)
            await say_in(other.id, Say(text=body.text, images=body.images), me, qun=False)
        except HTTPException as e:   # 话已经进群了，别的成员照常收到；没交过去的这个写明原因
            errs.append(f"@{groupchat.num_of(sid)} 没交过去：{e.detail}")
    if tab.sid in to:
        return None
    return {**tab.brief(), "qunHere": False, **({"qunErr": errs} if errs else {})}


rejected_n = itertools.count(1)


async def speak_later(tab: Tab, me: Who, text: str, images: list[dict] | None, extra: list[str], nonce: str | None,
                      marks: list | None = None, with_staged: bool = False, notes: tuple[list[str], float] = ([], 0.0),
                      stops: int | None = None):
    """say 的后台那一半：交给 CLI；发不出去就记成退回（tab.rejected），推给前端。stops 见 hand_over。
    with_staged：extra 里带着待发的话，交出去了才清空，退回时还留着（extra 里也可能只是插话分身的交接说明）。
    notes：extra 里捎上的攒着的汇报（哪几个子会话、拼的时刻），交出去了才清掉，退回时留着等下一轮。"""
    marks = marks if marks is not None else []
    try:
        await hand_over(tab, me, text, images, extra, marks, stops=stops, nonce=nonce)
        tab.unsent = nonce
        if with_staged:
            staged.pop(tab.id, None)
            save_staged()
        if notes[0]:
            await asyncio.to_thread(subsessions.reported, notes[0], tab.sid, notes[1])
            report_seen(notes[0], notes[1])
    except Exception as e:
        attempt = getattr(tab, '_fifo_attempt', None)
        if attempt and attempt['nonce'] == nonce:
            from accounts.routes import CapacityLimit
            from convo.web_fifo import Rebatch
            if isinstance(e, Rebatch): return {'preSend': 'regroup'}
            if attempt['safe_wait'] and isinstance(e, HTTPException) and e.status_code == 429 and isinstance(e.detail, CapacityLimit):
                return {'preSend': 'capacity'}
        why = e.detail if isinstance(e, HTTPException) else f"{type(e).__name__}: {e}"
        if not isinstance(e, HTTPException):
            print(f"会话 {tab.sid} 交话给 Claude Code 时出错：{why}\n{traceback.format_exc()}", flush=True)
        tab.rejected = {"nonce": nonce, "why": why, "n": next(rejected_n)}
        tab.live.receipt(nonce, "rejected", why)
        record_lap_marks(tab.sid, tab.account, marks, "rejected")
    finally:
        if tab.prep and not tab.speak_lock.locked():
            tab.prep = None
            notify_live(tab)


def prepare_speak(tab: Tab, me: Who):
    """发话前马上能做完的：从没选过号的会话按发话的人的设置当场定一次号（auto 挑的是此刻最宽裕的），记下来以后就固定用它；
    查能不能用限量号。不行就抛 HTTPException。
    要算余额（账本里逐个会话 stat 记录文件，配了 run_as 的实例是跨用户调用），所以在线程里调（tab.say_lock 管先后）：
    在事件循环里调时，卡顿记录里有二十几次卡在这条路上。"""
    if tab.id not in accounts and not (tab.driver and tab.driver.alive):
        account = default_account(me, users.paid_ok(me, tab.sid), "private" if isolation.for_sid(tab.sid) else None,
                                  model=tab_model(tab))[0]
        if not account:
            raise HTTPException(409, NO_ACCOUNT)
        remember_account(tab, account)
    check_paid(me, tab.sid, tab.account)   # 游客、无主会话不能用限量号发话


async def hand_over(tab: Tab, me: Who, text: str, images: list[dict] | None = None, extra: list[str] | None = None,
                    marks: list | None = None, switch: bool | str = True, stops: int | None = None, nonce: str | None = None):
    """预测拦截、记下这一轮用哪个号，再交给 CLI；一句一句来（speak_lock）。新的一轮在核对额度时 tab.prep 一直挂着，
    交给 CLI 以后驱动自己就算在干活了，中间不留「没在干活」的空当（不然前端会以为这一轮结束、撤掉发送中的气泡）。
    发不出去抛 HTTPException，说明是写给人看的。marks 是这一轮各步的时刻（chat.Driver.lap_mark），就地往后加，交话时交给驱动。
    switch=False：额度不够时不换号、直接拦下（复核在原号上替人核的那一句、分身组的换号通知用它：换不换号由它们自己定）。
    默认（True）照自动切号换：顶层会话一律换，挂在别的会话下面的分身、子会话不换（may_switch）。
    switch="force"：传话加了 --force（relay）：冷了先照新建会话的规矩重新挑号（cold_pick），被拦下照自动切号换，分身、子会话也换（may_switch 的 forced）。
    stops：网页上用户发话时的 tab.stops。发话到交给 CLI 要走一阵（慢的十几秒），这期间按的打断 CLI 那边没东西可停，
    所以每一步都看一眼：按过了就不交，退回给前端。查看器替人发的话（汇报、传话、自动继续）没有 stops，不受打断影响。"""
    extra = extra or []
    marks = marks if marks is not None else []
    first_check = None

    def mark(name):
        marks.append((name, time.time()))

    def go_on():
        if stops is not None and stops != tab.stops:
            raise HTTPException(409, STOPPED_TEXT)

    async with tab.speak_lock:
        mark("locked")
        go_on()
        fresh = not (tab.driver and tab.driver.running)   # 新的一轮；Claude 正在干活时插的话并进下一次请求，由钩子那边管（guard）
        if fresh:
            tab.prep = {"kind": "checking", "step": "quota", "t0": time.monotonic()}
            notify_live(tab)
        try:
            if fresh and switch == "force" and not tab.manual_pick:
                # 传话加了 --force（family.routes.relay）：冷了就照新建会话的规矩重新挑号（同 next_pick），分身、子会话也挑，
                # 不死守原来的号（冷了固守原号没有意义，带强制就是允许切号）。热着的、挑出来还是原号的不换。
                # 挑不出来照旧用原来的号，被拦下时下面照样切号；原因写进日志
                try:
                    tab.next_account = await asyncio.to_thread(cold_pick, tab, {}, True)
                except Exception as e:
                    print(f"[传话强制换号] 会话 {tab.sid} 重新挑号时出错，先照旧用 {tab.account}：{type(e).__name__}: {e}", flush=True)
            if fresh and (to := tab.next_account) and to != tab.account and not tab.manual_pick:
                # 冷了回来（缓存已经接不上、或者现在的号额度不够了）的第一轮：换成输入框上显示的那个号（next_pick 在后台挑好的，
                # 所见即所得：显示的就是发的，这里不再另挑）。它此刻用不了（付不起、独立环境不支持）就照旧用原来的号，原因写进日志。
                # 换过了，压缩后的那次重新挑号就不再做（compacts_seen 跟上），免得一轮换两次
                old = tab.account
                try:
                    await asyncio.to_thread(check_paid, me, tab.sid, to)   # 要算余额，不在事件循环里算（见 prepare_speak）
                    remember_account(tab, to)
                except HTTPException as e:
                    print(f"[冷了重新挑号] 会话 {tab.sid} 挑了 {to} 但用不了（{e.detail}），照旧用 {old}", flush=True)
                else:
                    if tab.driver and getattr(tab.driver, "entry_account", tab.driver.account) != to:
                        # 后台任务跟着旧号的 CLI 没了（见 bg_lost 上面的说明）：记在标签页上，交话时告诉 Claude（下面 connect 那里）
                        tab.lost_bg = getattr(tab, "lost_bg", []) + bg_lost(tab.driver)
                        tab.drop_driver(keep_wakes=True)
                    if (attempt := getattr(tab, '_fifo_attempt', None)) and attempt['nonce'] == nonce:
                        attempt['switched'](old, to)
                    tab.compacts_seen = tab.session.compacts
                    print(f"[冷了重新挑号] 会话 {tab.sid}：{old} → {to}", flush=True)
            if fresh:
                tab.next_account = None   # 这一轮用哪个号已经定了，下次用哪个号等后台重新挑
            if fresh and (to := await asyncio.to_thread(compact_pick, tab, me)):
                # 压缩后的第一轮：换成重新挑出来的号（同自动切号：记下、收掉旧号的 CLI，用新号续接），页面提示一行。
                # 新号这个人此刻用不了（付不起、独立环境不支持）就照旧用原来的号，原因写进日志
                old = tab.account
                try:
                    await asyncio.to_thread(check_paid, me, tab.sid, to)   # 要算余额，不在事件循环里算（见 prepare_speak）
                    remember_account(tab, to)
                except HTTPException as e:
                    print(f"[压缩后重新挑号] 会话 {tab.sid} 挑了 {to} 但用不了（{e.detail}），照旧用 {old}", flush=True)
                else:
                    if tab.driver and getattr(tab.driver, "entry_account", tab.driver.account) != to:
                        # 后台任务跟着旧号的 CLI 没了（见 bg_lost 上面的说明）：记在标签页上，交话时告诉 Claude（下面 connect 那里）
                        tab.lost_bg = getattr(tab, "lost_bg", []) + bg_lost(tab.driver)
                        tab.drop_driver(keep_wakes=True)
                    if (attempt := getattr(tab, '_fifo_attempt', None)) and attempt['nonce'] == nonce:
                        attempt['switched'](old, to)
                    tab.switched = {"from": old, "to": to, "n": next(switched_n), "t": time.time(), "kind": "compact"}
            if fresh:
                mark("compact_end")
                nbytes, payer = len((text + "".join(extra)).encode()), users.owner_of(tab.sid)
                mark("quota_start")
                why, first_check = await asyncio.to_thread(sendcheck.check, limit_block, tab.session.path, payer, tab.account,
                                              tab_model(tab), nbytes, len(images or []),
                                              tab.call_accounts())
                mark("quota_end")

                def switch_to(to: str, why: str):
                    """被拦下（额度或热会话名额）以后切到 to：记下、收掉旧号的 CLI，用新号续接（同 set_account），页面上只提示一行（chat_state 的 switched）"""
                    old = tab.account
                    remember_account(tab, to)
                    if tab.driver and getattr(tab.driver, "entry_account", tab.driver.account) != to:
                        # 后台任务跟着旧号的 CLI 没了（见 bg_lost 上面的说明）：记在标签页上，交话时告诉 Claude（下面 connect 那里）
                        tab.lost_bg = getattr(tab, "lost_bg", []) + bg_lost(tab.driver)
                        tab.drop_driver(keep_wakes=True)
                    tab.switched = {"from": old, "to": to, "n": next(switched_n), "t": time.time()}
                    # 挑号依据在 switch_target 打的上一行「[自动切号]」里；这一行补上是哪个会话、被拦下的原文
                    print(f"会话 {tab.sid} 发话时在 {old} 上被拦下，当场切到 {to}（{me.name or CALL} 发的话）：{why}", flush=True)
                    if (attempt := getattr(tab, '_fifo_attempt', None)) and attempt['nonce'] == nonce:
                        attempt['switched'](old, to)
                    mark("switch_end")

                if why:
                    # 自动切号（顶层会话一律换，挂在别的会话下面的分身、子会话不换，见 may_switch）：换一个这次过得去的号接着发，CLI 用新号续接（同 set_account）；
                    # 页面上只提示一行（chat_state 的 switched）。一个都没有就照旧拦下
                    # paid_ok 要算余额，写在 lambda 里才在线程里算（直接当参数的话是在事件循环里先算好再交过去）
                    to = switch and may_switch(tab.sid, switch == "force") and await asyncio.to_thread(lambda: switch_target(
                        me, users.paid_ok(me, tab.sid), "private" if isolation.for_sid(tab.sid) else None,
                        tab.account, tab.session.path, payer, tab_model(tab), nbytes, len(images or []), tab.call_accounts()))
                    if not to:
                        # 发话时被拦下、页面上显示的就是 why：日志里也写一行，事后才查得到是哪个会话、在哪个号上、因为什么
                        how = ("这次不换号" if not switch else "分身、子会话不自动换号" if not may_switch(tab.sid, switch == "force")
                               else "没有别的号过得去")
                        log_send_block(tab.sid, tab.account, f"{how}，退回给 {me.name or CALL}", why)
                        raise HTTPException(429, why)
                    switch_to(to, why)
                # 热会话名额（accounts/hot_slots.py）：这一轮用哪个号定下了，冷了回来、新会话要占一个名额，满了不排队。
                # 满了照被额度拦下一样自动切号（switch_target 只挑占得到名额、额度也过得去的号），切不成才退回。
                # 原因不是 CapacityLimit，网页发送队列不留着重核：退回以后前端弹提示、把话放回输入框（send-fix.js）
                if why := await asyncio.to_thread(hot_slots.gate_tab, tab, payer):
                    to = switch and may_switch(tab.sid, switch == "force") and await asyncio.to_thread(lambda: switch_target(
                        me, users.paid_ok(me, tab.sid), "private" if isolation.for_sid(tab.sid) else None,
                        tab.account, tab.session.path, payer, tab_model(tab), nbytes, len(images or []), tab.call_accounts()))
                    if to:
                        switch_to(to, why)
                        # 在新号上占名额（新号也可能限额）：switch_target 刚核过占得到，一般能过
                        why = await asyncio.to_thread(hot_slots.gate_tab, tab, payer)
                    if why:
                        how = ("这次不换号" if not switch else "分身、子会话不自动换号" if not may_switch(tab.sid, switch == "force")
                               else "没有别的号过得去" if not to else "切过去的号也满了")
                        log_send_block(tab.sid, tab.account, f"热会话名额满了，{how}，退回给 {me.name or CALL}", why)
                        raise HTTPException(429, why)
                go_on()
                # 额度核过了，接下来记下记账起点（要抢调用记录的锁，最多等 5 秒）、交给 CLI：界面上换一句说，秒数从这里重新数
                tab.prep = {"kind": "checking", "step": "handing", "t0": time.monotonic()}
                notify_live(tab)
                if tab.driver:   # 核过了：之前拦下的放开（被拦下的 CLI 一次请求都发不出去，见 chat.Driver.block）
                    tab.driver.unblock()
                mark("handing_start")
                try:
                    await asyncio.to_thread(call_jobs.prepare, tab.session.path, tab.account)
                except (OSError, TimeoutError) as e:
                    print(f"会话 {tab.sid} 登记发话边界失败：{type(e).__name__}: {e}", flush=True)
                    raise HTTPException(503, "本次发话的账号记录暂时保存不了，消息尚未发送，请稍后重试") from None
                mark("handing_end")
            go_on()
            if fresh and ctxedit.pending(tab.sid):
                first_check = None
                # 上下文管理记下的隐藏在这一句交给 CLI 之前生效（ctxedit.py）：收掉连着的 CLI（它内存里还是改之前的上下文）、
                # 改会话记录、再照常续接，新 CLI 读进来的就是改过的。没改成就不发这句话，原因退回给用户，记下的隐藏留着
                await apply_ctx_edit(tab)
                go_on()   # 改记录要一会儿，这期间用户点了停止就不发（隐藏已经生效，下一句照常续接）
            attempt = getattr(tab, '_fifo_attempt', None)
            if attempt and attempt['nonce'] == nonce and attempt['can_extend']():
                from convo.web_fifo import Rebatch
                raise Rebatch()  # 驱动还没收到；把刚到的也合进来，再按整批大小核额度。
            if nonce:
                # 交给 CLI 之前先记下（convo/delivery.py）：合批的几条共用这一次输入，一起记，重启后核对哪一条都认得出交出去过
                rows = attempt['rows'] if attempt and attempt['nonce'] == nonce else ()
                with tab.live.lock:
                    uid = (getattr(tab.live, 'messages', {}).get(nonce) or {}).get('uuid')
                sendlog.handing(tab.sid, [nonce] + [r[0].nonce for r in rows if r[0].nonce != nonce],
                                 uid or sendlog.message_uuid(nonce))
            drv = tab.connect()
            if fresh:   # 认领来的驱动可能还被拦着，额度刚核过，和上面一样放开
                drv.unblock()
            if lost := getattr(tab, "lost_bg", None):
                # 发话时换了号，挂着的后台任务跟着旧 CLI 没了：由钩子附进这一句的请求（chat.Driver._guard，只附一次），不然 Claude 会一直等结束通知。
                # 记在标签页上而不是局部变量：换完号这句话没交出去（被打断、核对没过），下一句照样带上
                drv.bg_lost = "（这条是自动附上的，用户看不到）" + subsessions.bg_lost_text(lost)
                tab.lost_bg = []
                print(f"会话 {tab.sid} 发话时换了号，{len(lost)} 个后台任务跟着旧 CLI 没了，附进这一句告诉 Claude", flush=True)
            if fresh:
                sendcheck.arm(drv, first_check, text, images, extra, nonce)
            drv.send(text, images, extra, marks, **({"nonce": nonce} if nonce else {}))
            tab.unsent = None   # 网页发的话由 speak_later 接着记下编号，查看器替人发的话没有编号
            tab.manual_pick = False   # 用户点的号只管这一句，之后照规矩挑（next_pick）
        finally:
            if fresh:
                tab.prep = None
                notify_live(tab)


async def apply_ctx_edit(tab: Tab):
    """让记下的隐藏生效（hand_over 新的一轮、交给 CLI 之前）：收掉连着的 CLI，等它真的退出再改记录（免得它退出前又写一笔），
    下一句照常续接。改不成抛 HTTPException（说明写给用户看），这句话不发。"""
    d = tab.driver
    if d:
        task = d.task
        tab.drop_driver(keep_wakes=True)
        await asyncio.wait({task}, timeout=10)
    try:
        got = await asyncio.to_thread(ctxedit.apply, tab.sid, tab.session.path)
    except ctxedit.Refused as e:
        raise HTTPException(409, f"隐藏没有生效：{e}。这句话没有发出，可以撤销这次编辑后再发") from None
    except OSError as e:
        raise HTTPException(500, f"隐藏没有生效：改会话记录时出错（{e}）。这句话没有发出，可以撤销这次编辑后再发") from None
    if got:
        print(f"[上下文管理] 会话 {tab.sid} 发话前隐藏了 {got['n']} 条（约 {got['save']} token）", flush=True)


async def speak(tab: Tab, me: Who, text: str, images: list[dict] | None = None, extra: list[str] | None = None,
                switch: bool | str = True, watch: str | None = "other", ctx: dict | None = None):
    """以 me 的名义往会话里发一句话，等交给 CLI 再返回（额度恢复后自动继续走这里，它要当场知道发没发出去）。
    发不出去抛 HTTPException，说明是写给人看的。switch 见 hand_over。
    watch：交给 CLI 以后还要核对它真的进了记录（say_watch，见下面），是哪一种话（SAY_WHAT 的键）；ctx 是没送到时报回去要用的。
    重启后续上的提示另有一套（resume_one）、重发时不再记一遍，传 None"""
    marks = [("say", time.time())]   # 查看器替人发的话也记各步的时刻（见 say）
    try:
        async with tab.say_lock:
            await asyncio.to_thread(prepare_speak, tab, me)
            marks.append(("prepared", time.time()))
        await hand_over(tab, me, text, images, extra, marks, switch)
    except HTTPException:
        record_lap_marks(tab.sid, tab.account, marks, "rejected")
        raise
    if watch:
        watch_say(tab, text, watch, me.name, marks[0][1], {**(ctx or {}), "switch": switch})


hooks.speak = speak   # 登记给下层（runtime.hooks）：accounts 的拦下后复核替人发切号提示


# ---------- 查看器替人发的话确认送到了没有（say_watch） ----------
# 交给 CLI 不等于送到了：提交前的钩子（chat.Driver._guard）是 SDK 回调到查看器进程里的，查看器卡住 30 秒没回应，CLI 就把这句话扔掉，
# 不写进记录，只记一条系统提示（session.on_prompt_blocked）。用户自己发的话页面上有「消息未发送」那一行、能放回输入框重发；
# 查看器替人发的话（开分身、子会话的第一句，传话，汇报，传话的回话，群聊叫醒，切号续接、额度恢复后继续）以前交出去就算数，
# 被扔掉以后谁也不知道（比如分身的第一句被扔掉，父会话就一直等不到汇报）。
# 现在交出去时记下来，后台循环每 SAY_GAP 秒另开任务看一圈：进了记录（Session.landed）就算送到；被扔掉（Session.dropped），
# 或者交出去 SAY_LOST 秒还没进记录、CLI 又闲着，就隔一会儿（SAY_BACKOFF）照原样重发，一共最多发 SAY_TRIES 次；还不成就报回去（say_failed）。
# 重启后续上的提示另有一套（resume_one），不记在这里。记在数据目录里，查看器重启了接着看
SAY_FILE = DATA / "say_watch.json"
SAY_GAP = 3
SAY_LOST = 180
SAY_TRIES = 3
SAY_BACKOFF = (20, 60)   # 第一次、第二次重发前各等多久：被扔掉多半是查看器正卡着，马上重发还是会被扔
SAY_WHAT = {"brief": "第一句话（开分身、子会话时交代的事）", "relay": "传话", "report": "汇报", "reply": "传话的回话",
            "qun": "群聊里叫醒父会话的话", "other": "替人发的提示"}
try:
    say_watch: dict[str, dict] = json.loads(SAY_FILE.read_text())
except FileNotFoundError:
    say_watch = {}
except (OSError, ValueError) as e:
    print(f"读不了要核对送到没有的话（{SAY_FILE.name}），之前记下的这次不核对：{e}", flush=True)
    say_watch = {}


def save_say_watch():
    diskq.rewrite(SAY_FILE, json.dumps(say_watch, ensure_ascii=False))   # 写盘线程写；写不进去由它打日志、过一会儿再试


def watch_say(tab: Tab, text: str, what: str, by: str | None, at: float, ctx: dict):
    """记下一句交给了 CLI、还要确认进了记录的话（见上面）。at 是交话之前的时刻，记录里进来的时刻和它比。"""
    say_watch[f"{tab.sid}:{time.time_ns()}"] = {"sid": tab.sid, "text": text, "what": what, "by": by, "at": at,
                                                "tries": 1, "ctx": ctx}
    save_say_watch()


def unwatch_say(sid: str, what: str):
    """不用再替它核对、重发了（用户自己在页面上接着发了话，见 say_in）。"""
    if gone := [k for k, r in say_watch.items() if r["sid"] == sid and r["what"] == what]:
        for k in gone:
            say_watch.pop(k, None)
        save_say_watch()


def say_fate(tab: Tab, rec: dict, now: float) -> tuple[str, str]:
    """这句话现在怎么样了：('landed', '') 进了记录；('dropped' 或 'lost', 原因) 要重发；('', '') 还说不准，接着等。"""
    if said_in(tab, rec["text"], rec["at"]):
        return "landed", ""
    for ts, prompt, why in reversed(tab.session.dropped):
        if (stamp(ts) or 0) < rec["at"] - 1:
            break
        if prompt is None or prompt.strip() == rec["text"].strip():   # 分身的第一句是拉起 CLI 时直接交的，不排队，认不出原话，按时刻认
            return "dropped", f"被提交前的钩子扔掉了（{why}）"
    d = tab.driver
    if now - rec["at"] > SAY_LOST and not ((d and d.running) or tab.prep or tab.speak_lock.locked()):
        return "lost", f"交给 Claude Code {SAY_LOST // 60} 分钟了还没进会话记录"
    return "", ""


async def say_tick():
    """后台循环每 SAY_GAP 秒另开一个任务跑一圈（上一圈没完不开新的）：记下的每一句看一遍，见上面。"""
    dirty = False
    for key, rec in list(say_watch.items()):
        try:
            dirty |= await say_one(key, rec)
        except Exception as e:
            print(f"核对替人发的话送到没有时出错（会话 {rec.get('sid')}）：{type(e).__name__}: {e}\n{traceback.format_exc()}", flush=True)
    if dirty:
        save_say_watch()


async def say_one(key: str, rec: dict) -> bool:
    """看一句（say_tick 的一份）。改了 say_watch 返回 True（要存）。"""
    now, sid = time.time(), rec["sid"]
    if now < rec.get("next", 0):
        return False
    name = SAY_WHAT.get(rec["what"], SAY_WHAT["other"])
    tab = next((t for t in list(tabs.values()) if t.sid == sid), None)
    if not tab:
        path = await asyncio.to_thread(calls.find, sid)
        if not path:
            say_watch.pop(key, None)
            await say_failed(rec, "会话记录找不到了")
            return True
        tab = await open_tab_async(path, False)
    await asyncio.to_thread(tab.session.poll)
    fate, why = say_fate(tab, rec, now)
    if fate == "landed":
        say_watch.pop(key, None)
        if rec["what"] == "brief":
            await asyncio.to_thread(subsessions.opened, sid)
        elif rec["what"] == "relay" and (rid := (rec.get("ctx") or {}).get("rid")):
            await asyncio.to_thread(subsessions.relay_landed, rid)
        if rec["tries"] > 1:
            print(f"会话 {sid} 的{name}重发以后送到了（一共发了 {rec['tries']} 次）", flush=True)
        return True
    if rec.get("retry"):
        return await say_again(key, rec, tab, name)
    if not fate:
        return False
    if rec["tries"] >= SAY_TRIES:
        say_watch.pop(key, None)
        await say_failed(rec, why)
        return True
    wait = SAY_BACKOFF[min(rec["tries"], len(SAY_BACKOFF)) - 1]
    print(f"会话 {sid} 的{name}{why}，{wait} 秒后重发", flush=True)
    rec.update(retry=True, next=now + wait, why=why)
    return True


async def say_again(key: str, rec: dict, tab: Tab, name: str) -> bool:
    """到点重发（say_one 的一份）：以原来发话的人的名义，照原样再交一次。"""
    by = rec.get("by")
    me = Who(by, by in users.ADMINS) if users.MULTI else users.MASTER
    at = time.time()
    try:
        if users.MULTI and not by:
            raise HTTPException(403, "这个会话没有主人，替不了谁发话")
        sw = rec["ctx"].get("switch", True)   # 传话加了 --force 记的是 "force"，重发时照样能换号（hand_over）
        await speak(tab, me, rec["text"], switch="force" if sw == "force" else bool(sw), watch=None)
    except HTTPException as e:
        rec["tries"] += 1
        rec["why"] = f"重发时发不出去：{e.detail}"
        if rec["tries"] >= SAY_TRIES:
            say_watch.pop(key, None)
            await say_failed(rec, rec["why"])
        else:
            rec["next"] = time.time() + SAY_BACKOFF[-1]
        return True
    rec.update(at=at, tries=rec["tries"] + 1, retry=False, next=0)
    print(f"会话 {tab.sid} 的{name}重发了（第 {rec['tries']} 次）", flush=True)
    return True


async def say_failed(rec: dict, why: str):
    """重发了还是没送到：报回去，不许悄悄没了。分身、子会话的第一句，传给自己的分身、子会话的话：当成它出错停下，报回父会话；
    传给别的会话的话：当成它的回话（写明没送到）转回传话的会话；汇报、传话的回话：重新记成待报，sub_tick 下一次再发（宁可重复不丢）；
    群聊叫醒：放回去过一会儿再叫；别的提示（切号续接、额度恢复后继续）：是分身、子会话的话它就停在这里了，也报回父会话。"""
    what, sid, ctx = rec["what"], rec["sid"], rec.get("ctx") or {}
    tell = f"{why}，一共发了 {rec['tries']} 次都没收下"
    print(f"会话 {sid} 的{SAY_WHAT.get(what, SAY_WHAT['other'])}没送到：{tell}", flush=True)
    if what == "brief":
        kind = subsessions.KINDS[bool(ctx.get("fork"))]
        await asyncio.to_thread(subsessions.turn_ended, sid, {
            "text": f"{kind}没开工：交代给它的第一句话没送到（{tell}）。要做就重新开一个，或者打开它把那句话重发", "error": True})
    elif what == "relay":
        note = f"传过去的话没送到（{tell}），对方没收到，要传就再传一次"
        if rid := ctx.get("rid"):
            await asyncio.to_thread(subsessions.relay_undelivered, rid, note)
        else:
            await asyncio.to_thread(subsessions.turn_ended, sid, {"text": note, "error": True})
    elif what == "report":
        await asyncio.to_thread(subsessions.unreport, ctx.get("kids") or [])
    elif what == "reply":
        await asyncio.to_thread(subsessions.unreply, ctx.get("rids") or [])
    elif what == "qun":
        await asyncio.to_thread(groupchat.wake_back, sid, ctx.get("since", 0.0))
    elif subsessions.parent_of(sid):
        await asyncio.to_thread(subsessions.turn_ended, sid, {
            "text": f"查看器替它发的接着干的提示没送到（{tell}），它停在这里了", "error": True})


AUTO_GO_TEXT = "继续（额度恢复了。这句是查看器按「额度恢复后自动继续」开关替用户自动发的）"
AUTO_GO_GAP = 30          # 后台循环隔多久看一次
AUTO_GO_SLACK = 60        # 恢复时刻过了这么久再发：免得两边钟差一点、上游还没切到新窗口
# 两次自动发话至少隔这么久：读数不准、刚恢复又马上停下时，不至于一停就发、空耗额度
AUTO_GO_MIN_GAP = 1800
def save_auto_go():
    AUTO_GO_FILE.write_text(json.dumps(auto_go, ensure_ascii=False))


def resets_of(tab: Tab, line: dict) -> float | None:
    """那一行到达限额说的恢复时刻（time.time）。按那一行写下的时刻推是哪一天（session.resets_at，认括号里的时区）；
    没写的就看这个号的额度读数：写的是本周的、或者这个号只有本周额度，看本周的窗口；上游只说拒了、没说是哪个窗口的
    （「Request rejected (429)」），看读数里已经用满的窗口（都满了取晚的那个），都没满就看 5 小时的。都不知道是 None。"""
    text, ts = line.get("text") or "", stamp(line.get("ts")) or time.time()
    if t := resets_at(text, ts):
        return t
    snap = quota(limit=0)["accounts"].get(tab.account) or {}
    if lane := lane_of_text(text):   # 只拒了某个模型（Fable 那一栏用满）：恢复时刻是那一栏的重置时刻，不是 5 小时的
        w = (snap.get("lanes") or {}).get(lane) or {}
        return w["resets_at"] if (w.get("resets_at") or 0) > ts else None
    if "week" in text.lower() or tab.account in WEEK_ONLY:
        keys = ["seven_day"]
    else:
        keys = [k for k in ("five_hour", "seven_day")
                if ((snap.get(k) or {}).get("used_percentage") or 0) >= ((snap.get(k) or {}).get("cap") or 100)] or ["five_hour"]
    due = [w["resets_at"] for k in keys if (w := snap.get(k) or {}).get("resets_at") and w["resets_at"] > ts]
    return max(due) if due else None


def plan_auto_go(tab: Tab, rec: dict) -> bool:
    """看这个开着开关的会话现在是不是因为额度停着、该几点发，记进 rec；变了返回 True（要存）。"""
    old = dict(rec)
    line = limit_stop(tab)
    if not line or line.get("ts") == rec.get("done"):
        rec.update(due=None, why="")
    elif rec.get("due") is None or rec.get("line") != line.get("ts"):
        due = resets_of(tab, line)
        rec.update(line=line.get("ts"), why="" if due else "认不出额度什么时候恢复，查到这个号的额度读数以后再定")
        rec["due"] = max(due, (rec.get("sent") or 0) + AUTO_GO_MIN_GAP) if due else None
    return rec != old


async def auto_go_tick():
    """后台循环每 AUTO_GO_GAP 秒调一次：开着开关的会话停在到达限额上，到了恢复时刻就替打开开关的人发一句「继续」。
    没人看的会话标签可能已经释放了，到点时按存下的路径重新打开；发不出去（还被拦着、余额不够……）把原因写在那一行上，过一会儿再试。"""
    now, dirty = time.time(), False
    for tid, rec in list(auto_go.items()):
        tab = tabs.get(tid)
        # 归档的会话不替人发话（开关照旧记着，取消归档以后接着管）：没人看得到它，不能在背后接着花额度
        if users.is_archived(tab.sid if tab else users.sid_of(rec["path"])):
            continue
        if tab is None:
            if not rec.get("due") or now < rec["due"] + AUTO_GO_SLACK:
                continue
            try:
                tab = await asyncio.to_thread(open_tab, isolation.session_path(users.sid_of(rec["path"])) or hostfs.Path(rec["path"]))
            except Exception as e:
                why = f"到点了，但打不开这个会话：{type(e).__name__}: {e}"
                dirty |= rec.get("why") != why
                rec["why"] = why
                continue
        await asyncio.to_thread(tab.session.poll)
        dirty |= plan_auto_go(tab, rec)
        if not rec.get("due") or now < rec["due"] + AUTO_GO_SLACK:
            continue
        me = Who(rec.get("by")) if users.MULTI else users.MASTER
        try:
            if why := users.use_why(me, tab.sid) or (not users.can_see(me, tab.sid) and users.hidden_why(me)):
                raise HTTPException(403, why)
            await speak(tab, me, AUTO_GO_TEXT)
        except HTTPException as e:
            why = f"到点了，但还发不出去，过一会儿再试：{e.detail}"
            dirty |= rec.get("why") != why
            rec["why"] = why
            continue
        except Exception as e:   # 拉不起 CLI 之类：同样写在那一行上，下一次接着试
            rec["why"] = f"到点了，但发的时候出错，过一会儿再试：{type(e).__name__}: {e}"
            print(f"会话 {tab.sid} 额度恢复后自动继续出错：{rec['why']}\n{traceback.format_exc()}", flush=True)
            dirty = True
            continue
        print(f"会话 {tab.sid} 额度恢复了，替 {rec.get('by') or CALL} 自动发了一句继续（{tab.account}）", flush=True)
        rec.update(due=None, why="", done=rec.get("line"), sent=now)
        dirty = True
    if dirty:
        try:
            save_auto_go()
        except OSError as e:
            print(f"「额度恢复后自动继续」的状态没存下来：{e}", flush=True)


class AutoGoBody(BaseModel):
    on: bool


@router.post("/api/tabs/{tid}/autogo", dependencies=[Depends(full_only)])
def set_auto_go(tid: str, body: AutoGoBody, me: Who = Depends(who)):
    """开关「额度恢复后自动继续」。打开时记下是谁开的：到点替他发话，和他自己发话一样要过限量号、预测拦截那几道关。"""
    tab = used_tab(tid, me)
    if body.on and users.MULTI and not me.name:
        raise HTTPException(401, "请登录后开启：额度恢复后将以您的名义发送消息")
    old = auto_go.get(tab.id)
    if body.on:
        rec = auto_go[tab.id] = {**(old or {}), "by": me.name, "path": str(tab.session.path)}
        plan_auto_go(tab, rec)
    else:
        auto_go.pop(tab.id, None)
    try:
        save_auto_go()
    except OSError as e:   # 没存下来：撤回去，免得页面上显示开着、重启后却没了
        if old is None:
            auto_go.pop(tab.id, None)
        else:
            auto_go[tab.id] = old
        raise HTTPException(500, f"设置保存失败，未作更改：{e}")
    return tab.brief()


# 重启后自动续上：网页对话的 CLI 是实例的子进程，实例一重启，正在干的一轮、挂着的后台任务、
# 约好的叫醒全没了，无人值守的会话就此停住，只能一个个手动发话续上。
# 后台循环一直记着哪些会话在干活（变了才写文件），起来以后发一条只给 AI 看的提示叫醒它（
# 以前是以会话主人的名义发一句「继续（刚才连接断了一下……）」，页面上是一个绿色气泡）。提示包在 <viewer-restart> 里，
# session.on_user_text 认出来记成 restart 条目，页面上不显示、只当一轮的分界；对 AI 直说刚刚重启了，接不接、查不查后台由它自己判断。
# 不等退出时才记：systemd 停服务时 CLI 和查看器同时收到信号，等查看器收尾时驱动多半已经看到 CLI 没了，记下来的就不准了；
# 一直记着的，被 kill -9、内存不够被杀也照样接得上。
# 文件里是会话编号 → {path 会话文件, at 什么时候发（time.time，0 是起来就发；被额度拦下的改成额度恢复的时刻）,
# kind turn 在干活或挂着后台任务 / wake 约了叫醒}。
# 起来以后读进 resume_todo，提示进了会话记录或者不用发了就删掉；还没续上又重启的，照旧留在文件里
RESUME_FILE = DATA / "resume_after_restart.json"
try:
    resume_todo: dict[str, dict] = json.loads(RESUME_FILE.read_text())
except FileNotFoundError:
    resume_todo = {}
except (OSError, ValueError) as e:
    print(f"读不了要续上的会话（{RESUME_FILE.name}），这次不自动续：{e}", flush=True)
    resume_todo = {}
STARTED = time.time()      # 这个实例起来的时刻：记录里在这之后又有动静，就是有人接着管了
resume_why: dict[str, str] = {}   # 会话编号 → 上次没发出去的原因（变了才打日志）
resume_sent: dict[str, float] = {}   # 会话编号 → 这次起来以后发出续上提示的时刻（只在内存里：重启了就重新发）
resume_last = ""           # 上次写进文件的内容
RESUME_TEXT = {k: f"<{RESUME_TAG}>{v}</{RESUME_TAG}>" for k, v in {
    "turn": "查看器刚刚重启了一下（这条是查看器自动发给你的，用户看不到）。如果你手上的工作被打断了，就接着做；"
            "如果没有打断什么，忽略这条就好；在后台运行的命令或任务可能被中断了，有的话检查一下。"
            "重启那一刻正在跑的工具调用会显示成被用户拒绝（The user doesn't want to take this action right now…），"
            "那是重启掐断的，不是用户拒绝，该重做就重做。",
    "wake": "查看器刚才重启过（这条是查看器自动发给你的，用户看不到），你约好的叫醒随之没了，现在到了约好的时间，照原来的打算接着做；"
            "在后台运行的命令或任务可能被中断了，有的话检查一下；后面还要等的话重新约。",
}.items()}
RESUME_SETTLE = 15         # 起来以后先等这么久再发：网络闸门、ssh 门卫、后台循环都就绪
RESUME_GAP = 60            # 发不出去（被拦着、拉不起 CLI）隔多久再试
RESUME_GIVE_UP = 3600      # 停了这么久还没续上就不管了：停太久再自动接着干，用户反而会意外
NOT_LANDED = "交出去了，但没进记录、CLI 也没了（多半没起来）"
DROPPED = "被提交前的钩子扔掉了（查看器那会儿太卡、30 秒没回应），CLI 没收下"
PERCENT = re.compile(r"\d+(?:\.\d+)?%")


def note_working():
    """后台循环每圈调：现在在干活的网页对话（正在跑一轮、挂着后台任务、约了叫醒）连同还没续上的，变了就写进文件。
    被预测拦截拦着的不算：那是额度不够故意停的，额度停着的归「额度恢复后自动继续」管。"""
    global resume_last
    out = dict(resume_todo)
    for tab in list(tabs.values()):
        d = tab.driver
        if not (d and d.alive) or d.blocked:
            continue
        if d.running or (d.tasks and d.waiting_bg()):
            out[tab.sid] = {"path": str(tab.session.path), "at": 0, "kind": "turn"}
        elif wake := d.next_wake():
            out[tab.sid] = {"path": str(tab.session.path), "at": round(wake), "kind": "wake"}
    text = json.dumps(out, ensure_ascii=False, sort_keys=True)
    if text != resume_last:
        diskq.rewrite(RESUME_FILE, text)   # 写盘线程写；写不进去由它打日志、过一会儿再试，所以这里照样记下已交出
        resume_last = text


def touched_since(tab: Tab, t: float) -> bool:
    """t 以后这个会话又动过没有：有人说了话、Claude 又回了、后台任务又来了通知、子会话的汇报或传话发进来了，就是已经有人接着管了，不替人发。"""
    for it in reversed(tab.session.items):
        ts = stamp(it.get("ts"))
        if ts is None:
            continue
        if ts <= t:
            return False
        if it.get("kind") in ("user", "command", "text", "tool", "result", "task", "subreport", "relay"):
            return True
    return False


def landed(tab: Tab, t: float) -> bool:
    """t 以后发的续上提示已经进了会话记录（CLI 收下了）。"""
    return any(it.get("kind") == "restart" and (stamp(it.get("ts")) or 0) > t for it in tab.session.items[-200:])


RESUME_PARALLEL = 4   # 一圈里同时续上几个会话：一个要拉起 CLI、核对余额，十来秒；一个个来的话十几个会话要好几分钟


async def resume_round():
    """后台循环每 RESUME_GAP 秒另开一个任务跑一圈（起来 RESUME_SETTLE 秒以后才开始，上一圈没完不开新的）：
    把上次停下时还在干活的会话续上，最多 RESUME_PARALLEL 个同时发；约了叫醒的到点才发；发不出去的下一圈再试，起来太久还没续上的就不管了。
    交给 CLI 不等于续上了：CLI 可能在后台起不来（比如挂载没响应），所以发出去以后先留着，提示进了记录才算数，没进记录、CLI 也没了就再发。
    被额度拦下的改约到额度恢复的时刻再发，放弃的期限也从那时算起。"""
    now, t_all = time.time(), time.monotonic()
    gate_ = asyncio.Semaphore(RESUME_PARALLEL)

    async def one(sid, rec):
        async with gate_:
            try:
                await resume_one(sid, rec, now)
            except Exception as e:
                print(f"重启后自动续上 {sid} 出错：{type(e).__name__}: {e}\n{traceback.format_exc()}", flush=True)

    todo = list(resume_todo.items())
    await asyncio.gather(*(one(sid, rec) for sid, rec in todo))
    if (total := time.monotonic() - t_all) > WATCH_SLOW_SECS:
        print(f"重启后续上一圈花了 {total:.1f} 秒（{len(todo)} 个会话，推送不受影响）", flush=True)


async def resume_one(sid: str, rec: dict, now: float):
    """续上一个会话（resume_round 的一份）。名单里拿掉用 pop(sid, None)：几个会话同时在跑，不靠先后。"""
    if now < rec.get("at", 0):
        return
    if now - max(rec.get("at", 0), STARTED) > RESUME_GIVE_UP or users.is_archived(sid):
        print(f"会话 {sid} 没有自动续上：{'已归档' if users.is_archived(sid) else resume_why.get(sid) or '停得太久'}", flush=True)
        resume_todo.pop(sid, None)
        if not users.is_archived(sid) and subsessions.parent_of(sid):
            # 分身、子会话就此停住：当成它出错停下报回父会话，不然父会话一直以为它还在干
            subsessions.turn_ended(sid, {"text": f"查看器重启以后没能让它接着干（{resume_why.get(sid) or '一直没续上'}），"
                                                 "它停在被打断的地方了", "error": True})
        return
    owner = users.owner_of(sid)
    sent = resume_sent.get(sid)
    tab = None
    try:
        tab = await asyncio.to_thread(open_tab, isolation.session_path(sid) or hostfs.Path(rec["path"]))
        await asyncio.to_thread(tab.session.poll)
        if sent and landed(tab, STARTED):
            print(f"会话 {sid} 自动续上了，提示已经进了记录", flush=True)
            resume_todo.pop(sid, None)
            return
        # 续上提示被提交前的钩子扔掉了（刚起来时查看器最卡，30 秒没回应钩子）：CLI 还活着、闲着，再等也进不了记录，要再发一次。
        # 以前这里只要 CLI 活着就一律等下一圈，等过 RESUME_GIVE_UP 就放弃了（有的子会话就这样一直停住）
        dropped = bool(sent) and any((stamp(ts) or 0) > sent - 1 for ts, _, _ in tab.session.dropped)
        if tab.driver and tab.driver.alive and (not dropped or tab.driver.running):
            if not sent:   # 起来以后有人连上了，归他管
                resume_todo.pop(sid, None)
            return         # 是这边发的，CLI 还在起：下一圈再看
        # 已经有人接着管了（起来以后有人说了话、Claude 又动了），或者是额度停着（归额度恢复后自动继续管），不替人发
        if touched_since(tab, STARTED) or limit_stop(tab):
            resume_todo.pop(sid, None)
            return
        if sent and tab.driver and tab.driver.stuck:   # 挂载没响应：再拉起也是卡住、进程还收不掉，页面上已经说了原因
            print(f"会话 {sid} 没有自动续上：{tab.driver.error}", flush=True)
            resume_todo.pop(sid, None)
            return
        if sent and resume_why.get(sid) != (miss := DROPPED if dropped else NOT_LANDED):
            print(f"会话 {sid} 的续上提示{miss}，再发一次", flush=True)
            resume_why[sid] = miss
        if users.MULTI and not owner:   # 无主会话没有人可以替他说话
            resume_todo.pop(sid, None)
            return
        me = Who(owner, owner in users.ADMINS) if users.MULTI else users.MASTER
        if why := users.use_why(me, sid):
            raise HTTPException(403, why)
        await speak(tab, me, RESUME_TEXT["wake" if rec.get("kind") == "wake" else "turn"], watch=None)   # 自己核对进没进记录（见上面）
    except Exception as e:
        why = e.detail if isinstance(e, HTTPException) else f"{type(e).__name__}: {e}"
        # 拦截原因里的「此刻只能用百分之几」每分钟都在变，比较时去掉，同一种原因只打一次日志
        if PERCENT.sub("", why) != PERCENT.sub("", resume_why.get(sid, "")):
            print(f"会话 {sid} 自动续上还发不出去，过一会儿再试：{why}", flush=True)
        resume_why[sid] = why
        if tab and (t := resets_at(why, now)) and t > now:
            rec["at"] = round(t + AUTO_GO_SLACK)   # 额度用完了：等恢复了再发
        return
    print(f"会话 {sid} 上次停下时还在干活，替 {owner or CALL} 发了续上提示（{tab.account}）", flush=True)
    resume_sent[sid] = now


# 切号要收掉旧号的 CLI，后台任务是它的子进程，跟着就没了，结束通知也不会再来（等后台任务时额度用完，切号会把它掐掉）。
# 所以 switch_tick、group_tick 切号前先等后台任务跑完（waiting_bg）：跑完 CLI 自己开一轮，照样被拦下，结束通知已经写进记录，换号续接后 Claude 看得到。
# 挂满 chat.BG_MAX_SECS（从任务开始算）还没结束的不再等，切号时它们被杀，提示里写明，不然 Claude 会一直等那条不会来的通知。
def bg_lost(d) -> list[str]:
    """d 的 CLI 一收就会跟着没了的后台任务（简述），没有驱动是空的。"""
    return [t.get("desc") or "没有简述" for t in d.tasks.values()] if d else []


def switch_text(lost: list[str]) -> str:
    """切号后替会话归属的用户发的那句提示：有后台任务被切号掐掉了就在后面补一句（subsessions.bg_lost_text）。"""
    if not lost:
        return SWITCH_TEXT
    return SWITCH_TEXT.removesuffix(f"</{RESUME_TAG}>") + "另外，" + subsessions.bg_lost_text(lost) + f"</{RESUME_TAG}>"


async def switch_tick():
    """后台循环每圈调：被预测拦截拦着（或上游报了限额）、这一轮已经停下的网页对话，不挂在别的会话下面的（may_switch：顶层会话一律换），
    挑一个这句提示过得去的号（switch_target），记成这个会话的号、收掉旧号的 CLI，再替会话归属的用户发 SWITCH_TEXT（用新号续接）。
    一次拦下只试一回（Driver.switch_tried）：挑不出号就照旧拦着，等用户自己发话或者额度恢复后自动继续。无主会话没有人可以替他说话，不切。"""
    for tab in list(tabs.values()):
        d = tab.driver
        if not (d and d.alive and d.blocked) or d.running or d.switch_tried:
            continue
        # 只有额度类的拦下才切号：别的原因（预测出错、回了没有单价的模型，block_kind 是 other）换号解决不了，
        # 切过去照样拦、再切回来，每一圈都真发一次请求
        if d.block_kind not in SWITCH_KINDS:   # 号用不了（account）也切：认证失败、欠费、连不上，留在原号上永远发不出去
            continue
        # 按估计拦下的先复核（recheck_tick），确认真用完了（used_up）才切：误拦了还换号是最贵的错法（整段重写上下文）。
        # 分身组里的由 group_tick 统一切（group_event 已经记了 switch_tried）
        if d.recheck is not None or (d.block_kind in SWITCH_KINDS and not d.used_up):
            continue
        # 还有后台任务在跑就先不切（见 bg_lost 上面的说明），也不记 switch_tried：跑完那一轮被拦下以后这里接着看
        if d.waiting_bg():
            continue
        d.switch_tried = True
        owner = users.owner_of(tab.sid)
        if users.MULTI and not owner:
            continue
        me = Who(owner, owner in users.ADMINS) if users.MULTI else users.MASTER
        if not may_switch(tab.sid) or users.use_why(me, tab.sid):
            continue
        # paid_ok 要算余额，写在 lambda 里才在线程里算（见 hand_over 里同样的一处）
        to = await asyncio.to_thread(lambda: switch_target(
            me, users.paid_ok(me, tab.sid), "private" if isolation.for_sid(tab.sid) else None,
            tab.account, tab.session.path, owner, tab_model(tab), len(SWITCH_TEXT.encode()), 0, tab.call_accounts()))
        if not to:
            print(f"会话 {tab.sid}（{tab.account}）被拦下，没有别的号过得去，不自动切号", flush=True)
            continue
        old = tab.account
        lost = bg_lost(d)   # 挂满 BG_MAX_SECS 不再等的，收掉 CLI 时跟着没了
        remember_account(tab, to)
        tab.drop_driver(keep_wakes=True)
        tab.switched = {"from": old, "to": to, "n": next(switched_n), "t": time.time()}
        if lost:
            print(f"会话 {tab.sid} 切号时还挂着 {len(lost)} 个挂满时限的后台任务，跟着旧 CLI 没了，提示里写明", flush=True)
        asyncio.create_task(switch_go(tab, me, old, switch_text(lost)))


async def switch_go(tab: Tab, me: Who, old: str, text: str = SWITCH_TEXT):
    try:
        await speak(tab, me, text)
        print(f"会话 {tab.sid} 从 {old} 切到 {tab.account}，替 {me.name or CALL} 发了接着干的提示", flush=True)
    except Exception as e:
        why = e.detail if isinstance(e, HTTPException) else f"{type(e).__name__}: {e}"
        print(f"会话 {tab.sid} 切到 {tab.account} 以后接着干的提示没发出去：{why}", flush=True)


class RewriteBody(BaseModel):
    ok: bool


@router.post("/api/tabs/{tid}/rewrite", dependencies=[Depends(full_only)])
async def answer_rewrite(tid: str, body: RewriteBody, me: Who = Depends(who)):
    """aws 会话整段重写的确认（除开新会话外，整段重写先经用户确认）：quickproxy 要整段重写时先停下、
    回「〔整段重写待确认 …〕」，chat.Driver 记在 rewrite_ask。点确定就给这个号的 quickproxy 一次许可（aws_quota.allow_rewrite），
    再替用户发一句接着干的提示（同自动切号的 SWITCH_TEXT）；点取消就清掉，停在那里不发。"""
    from accounts import aws_quota
    tab = used_tab(tid, me)
    d = tab.driver
    ask = getattr(d, "rewrite_ask", None) if d else None
    if not ask:
        raise HTTPException(409, "这个会话现在没有等确认的整段重写")
    d.rewrite_ask = None
    if body.ok:
        try:
            await asyncio.to_thread(aws_quota.allow_rewrite, ask["account"], ask["id"])
        except RuntimeError as e:
            d.rewrite_ask = ask
            raise HTTPException(502, str(e))
        print(f"会话 {tab.sid}：{me.name or CALL} 确认了整段重写（{ask['account']}，约 {ask['kb']} KB），接着发", flush=True)
        await speak(tab, me, SWITCH_TEXT)
    else:
        print(f"会话 {tab.sid}：{me.name or CALL} 没同意整段重写（{ask['account']}），停着不发", flush=True)
    return tab.brief()


class AwsRewriteBody(BaseModel):
    on: bool


@router.post("/api/settings/aws-rewrite")
def set_aws_rewrite(body: AwsRewriteBody, me: Who = Depends(who)):
    """「aws 会话整段重写前先确认」开关（users.aws_rewrite_ask）：登录的人一选就存下来，各设备一样。"""
    users.set_aws_rewrite_ask(me, body.on)
    return {"awsRewriteAsk": users.aws_rewrite_ask(me)}


def rewrite_owner(sid: str) -> Who | None:
    """替谁确认整段重写：会话归属的用户；多用户实例里的无主会话没有人可以替他说话，是 None。"""
    owner = users.owner_of(sid)
    if users.MULTI and not owner:
        return None
    return Who(owner, owner in users.ADMINS) if users.MULTI else users.MASTER


def rewrite_auto(d) -> bool:
    """chat.Driver 认出 aws 会话要整段重写、等确认时问（Driver.on_rewrite_ask，server 登记）：会话归属的用户关了「整段重写前先确认」
    （users.aws_rewrite_ask），就不弹框，由 rewrite_tick 替他点确定。无归属会话照旧问。"""
    me = rewrite_owner(d.session_id)
    return bool(me) and not users.aws_rewrite_ask(me)


async def rewrite_tick():
    """后台循环每圈调：aws 会话要整段重写、标了 auto（会话归属的用户关了先确认）、这一轮已经停下的，替他做点确定那一套（answer_rewrite）：
    给这个号的 quickproxy 一次许可，再替他发 SWITCH_TEXT 接着干。许可没送到就清掉 auto、带上原因（autoFail），网页照旧弹框问。"""
    from accounts import aws_quota
    for tab in list(tabs.values()):
        d = tab.driver
        ask = getattr(d, "rewrite_ask", None) if d else None
        if not (ask and ask.get("auto")) or d.running:
            continue
        me = rewrite_owner(tab.sid)
        if not me:   # 标 auto 以后会话归属变了、没主了：照旧问
            d.rewrite_ask = {**ask, "auto": False}
            continue
        d.rewrite_ask = None
        try:
            await asyncio.to_thread(aws_quota.allow_rewrite, ask["account"], ask["id"])
        except RuntimeError as e:
            d.rewrite_ask = {**ask, "auto": False, "autoFail": str(e)}
            print(f"会话 {tab.sid}：替 {me.name or CALL} 确认整段重写没成，改成弹框问：{e}", flush=True)
            continue
        asyncio.create_task(rewrite_go(tab, me, ask))


async def rewrite_go(tab: Tab, me: Who, ask: dict):
    """rewrite_tick 给了许可以后替用户发接着干的提示（同 answer_rewrite 点确定）。没发出去就退回成弹框问，框里写明原因
    （许可 15 分钟内有效，用户点确定会再给一次）。"""
    try:
        await speak(tab, me, SWITCH_TEXT)
        print(f"会话 {tab.sid}：{me.name or CALL} 设了不用确认，替他确认了整段重写（{ask['account']}，约 {ask['kb']} KB），接着发", flush=True)
    except Exception as e:
        why = e.detail if isinstance(e, HTTPException) else f"{type(e).__name__}: {e}"
        print(f"会话 {tab.sid}：替 {me.name or CALL} 确认了整段重写，接着干的提示没发出去，改成弹框问：{why}", flush=True)
        if tab.driver:
            tab.driver.rewrite_ask = {**ask, "auto": False, "autoFail": f"接着干的提示没发出去：{why}"}


class StageBody(BaseModel):
    text: str


@router.post("/api/tabs/{tid}/staged", dependencies=[Depends(full_only)])
def add_staged(tid: str, body: StageBody, me: Who = Depends(who)):
    """输入框旁的「+」：只存不发。存在服务器上，换设备、刷新都还在。"""
    if not body.text.strip():
        raise HTTPException(400, "请输入内容")
    tab = used_tab(tid, me)
    staged.setdefault(tid, []).append({"id": uuid.uuid4().hex[:8], "text": body.text, "ts": time.time()})
    save_staged()
    return tab.brief()


@router.delete("/api/tabs/{tid}/staged/{sid}", dependencies=[Depends(full_only)])
def drop_staged(tid: str, sid: str, me: Who = Depends(who)):
    """删掉一条待发的话。"""
    tab = used_tab(tid, me)
    left = [x for x in staged.get(tid, []) if x["id"] != sid]
    if left:
        staged[tid] = left
    else:
        staged.pop(tid, None)
    save_staged()
    return tab.brief()


STOPPED_TEXT = "已中断，这句话没有发出"
INTERRUPT_SHOW_SECS = 0.5   # 打断后最多等这么久这一轮的结果消息（CLI 一般十几毫秒就回），等到了马上推给页面，不等推送循环下一圈


@router.post("/api/tabs/{tid}/interrupt", dependencies=[Depends(full_only)])
async def interrupt(tid: str, force: bool = False, me: Who = Depends(who)):
    """打断。还没交给 CLI 的话退回前端（hand_over、Birth.stop），CLI 正在干活就让它停；已经交给 CLI 的插话照旧会被回答。
    force（强制打断）见 force_stop。回复：noop 这一刻没东西可停（比如正好在两轮之间），前端不挂「等待停止」；
    running、results 是打断以后的状态，页面不用等推送。"""
    if (b := births.get(tid)) and b.me.name == me.name:
        b.stop()
        return {"ok": True, "running": False}
    if not (tab := tabs.get(tid)):
        return {"ok": True, "noop": True}
    used_tab(tid, me)
    tab.stops += 1
    if force:
        return await force_stop(tab)
    d = tab.driver
    busy = bool(tab.prep or (d and d.running))
    if not d:
        return {"ok": True, "noop": not busy}
    before, queued = d.results, d.inbox.qsize()
    try:
        await d.interrupt()
    except Exception as e:
        if d.forced:   # 等 CLI 回话时用户强制打断了，CLI 已经没了
            return {"ok": True, "running": False}
        # SDK 等满 60 秒没等到回应。不接住的话回的是一张出错网页，前端只能说「看不懂的内容」。
        # 卡在挂载上的驱动自己认得出来，不走到这里
        raise HTTPException(504, f"Claude Code 未响应中断请求（{type(e).__name__}: {e}），可以再按一次强制中断")
    if queued and tab.unsent:   # 这句话还排在驱动里（CLI 还在启动），打断时丢掉了：退回去，不让它悄悄没了
        tab.rejected = {"nonce": tab.unsent, "why": STOPPED_TEXT, "n": next(rejected_n)}
        tab.unsent = None
    for _ in range(int(INTERRUPT_SHOW_SECS * 20)):
        if not busy or d.results != before or not d.running:
            break
        await asyncio.sleep(0.05)
    publish(tab)
    return {"ok": True, "noop": not busy, "running": bool(tab.prep or d.running), "results": d.results, "live": tab.live.read(tab)}


async def force_stop(tab: Tab) -> dict:
    """强制打断：按了打断一阵还没停，按钮变成「强制中断」，再按走这里（总得有办法立刻停下）。
    结束这一轮的 CLI，收掉驱动；已经写进记录的都在，下次发话照常续接。没有结果消息，一轮结束的收尾这里替它做。
    回复里 bg 是挂着的后台任务个数：它们跟着 CLI 一起没了，前端要说出来。"""
    d, tab.prep = tab.driver, None
    if not (d and d.alive):
        publish(tab)
        return {"ok": True, "noop": True, "running": False, "live": tab.live.read(tab)}
    ran, bg = d.running, len(d.tasks)
    await d.kill()
    print(f"会话 {tab.sid}（{d.account}）强制打断：结束了 CLI，当时{'在' if ran else '没在'}干活，{bg} 个后台任务", flush=True)
    if ran:
        d.last_reply = {"text": "", "error": True, "said": d._said}
        after_turn(d)
    tab.drop_driver(keep_wakes=True)
    publish(tab)
    return {"ok": True, "killed": True, "bg": bg, "running": False, "results": 0, "live": tab.live.read(tab)}


from convo import priority_input
router.include_router(priority_input.router)


class Birth:
    """网页新建、还没写出会话记录的会话（新会话的第一句话也要能看出卡在链路的哪一段）。
    原来新建接口要等 CLI 起来、写出会话记录（最多 30 秒）才回复，这段时间前端只能写「交给服务器」，启动、准备请求、
    节点连不上全看不出来。现在接口做完马上能做的检查就回一个编号（birth-<会话编号>），前端订阅它的推送：
    查看器核对额度 → 启动 Claude Code → 准备请求 → 出网 …… 和已有会话同一套阶段；会话记录出现就推 born（正式标签页的快照），
    没建成就推 error（连同最后停在哪一步）。只有建它的人订阅得到。建完或失败后留一会儿，晚到的订阅也能拿到结果。"""

    def __init__(self, me: Who, body: "NewSession", cwd, account: str, model: str | None, mode: str, card: dict | None,
                 work: tuple | None = None):
        self.sid = str(uuid.uuid4())
        self.id = f"birth-{self.sid}"
        self.me, self.body, self.cwd, self.account, self.model, self.mode = me, body, cwd, account, model, mode
        self.card = card   # 选的人设卡（personas.pick），拉起 CLI 之前存成这个会话的快照
        self.work = work   # (取消勾选的工作设备, 这个人登记的设备)，workdev.check 核对过；没开门卫、游客是 None
        self.t0 = time.monotonic()
        self.marks: list = []   # 第一句话各步的时刻（见 chat.Driver.lap_mark），new_session 填上发话和检查做完的时刻
        self.driver: runtime.Driver | None = None
        self.error, self.last, self.born = "", None, None   # 没建成的原因、那时停在哪一步；建成后的正式标签页快照
        self.switched: dict | None = None   # 第一句话被预测拦截拦下、自动切了号（同 Tab.switched）
        self.live_version, self.live_key = 0, None
        self.todos_born = False   # 已经在待办上记了从它开出（body.todos），没建成要撤掉
        self.todo_groups: list[str] = []   # 那几条待办的分组名：写出记录时当标签打上
        self.done_at: float | None = None
        self.pushed = None
        # 子会话（spawn_child）：inherit_from 是父会话，人设卡照搬它的快照；fork_from 是要整段分叉的父会话（不分叉是 None），
        # ctx_path 是它的记录：分叉的第一次请求带着父会话的全部上下文，预测拦截要按它算
        self.inherit_from: str | None = None
        self.fork_from: str | None = None
        self.fork_at: str | None = None   # 插话分身（handoff）：只读到父会话记录里这一条为止，之后本体再写进去的进不了分身
        self.ctx_path = None
        self.stopped = False   # 用户按了打断（stop）
        self.sent_at = 0.0     # 第一句话交给驱动的时刻（子会话的要核对它进了记录，见 found）
        self.limited = False   # 被额度拦下、没换号就没建成（子会话没建成时，报回父会话的汇报据此附上额度用完的说明）

    def status(self) -> dict | None:
        if self.born or self.error:
            return None
        if self.driver:
            return self.driver.status() or {"kind": "starting", "age": 0}
        return {"kind": "checking", "age": round(time.monotonic() - self.t0, 1)}

    def message(self) -> dict:
        key = self.key()
        if key != self.live_key:
            self.live_version += 1
            self.live_key = key
        return {"id": self.id, "birth": True, "birthVersion": self.live_version, "running": not (self.born or self.error), "phase": self.status(),
                "error": self.error, "last": self.last, "born": self.born, "switched": self.switched}

    def key(self) -> str:
        s = self.status()
        view = {k: v for k, v in s.items() if k not in ("age", "quiet", "rxQuiet")} if s else None
        return json.dumps([view, self.error, bool(self.born), bool(self.switched)], sort_keys=True, ensure_ascii=False)

    def fail(self, why: str):
        if not self.driver:   # 没交到驱动手上就停了（额度拦下、存不下设置……）：只有查看器这边的几步
            record_lap_marks(self.sid, self.account, self.marks, "rejected")
        self.last, self.error = self.status(), why
        if self.driver and self.driver.alive:
            self.driver.task.cancel()

    def stop(self):
        """第一句话还没变成会话时用户按了打断：不建了，这句话退回输入框（前端 onBirth）；已经拉起的 CLI 由 fail 收掉。"""
        if not (self.born or self.error):
            self.stopped = True
            self.fail(STOPPED_TEXT)

    async def run(self):
        body, me = self.body, self.me
        try:
            # 预测拦截：第一次请求也可能把额度扣穿。图片和文字都计入，拦下时自动切号也要按同一份内容核对
            nbytes, images = len(body.text.encode()), len(body.images or [])
            self.marks.append(("quota_start", time.time()))
            why = await asyncio.to_thread(limit_block, self.ctx_path, me.name, self.account, self.model, nbytes, images)
            if not why and not self.inherit_from:
                # 热会话名额（accounts/hot_slots.py）：这个号上占不到名额的话，下面拉起 CLI 之前那道闸门一定拦下；在这里先看，
                # 照被额度拦下一样自动切号。分身、子会话照旧不换号，由那道闸门拦下、报回父会话
                why = await asyncio.to_thread(hot_slots.check, self.sid, self.account, me.name)
            self.marks.append(("quota_end", time.time()))
            if why:
                # 分身、子会话开出来时也不换号（同 may_switch）：分身换了号，分叉过来的整段上下文要在新号上重写；
                # 从头开的子会话虽然还没有缓存，也一律不自动换号，没建成报回父会话（附上额度用完的说明），由父会话另挑号再开
                to = not self.inherit_from and await asyncio.to_thread(lambda: switch_target(   # paid_ok 在线程里算，见 hand_over
                    me, users.paid_ok(me), body.environment, self.account, None, me.name, body.model, nbytes, images))
                if not to:
                    self.limited = True
                    return self.fail(why)
                self.switched = {"from": self.account, "to": to, "n": next(switched_n), "t": time.time()}
                self.account, self.model = to, launch_model(to, isolation.select(me.name, body.environment), self.model)
                self.marks.append(("switch_end", time.time()))
            # 先记主人和可见范围再起 CLI；它整份重写用户表，放到线程里等它写完（存不下来照旧抛错、建会话失败）
            await asyncio.to_thread(users.claim, self.sid, me, body.visible)
            isolation.bind_session(self.sid, isolation.select(me.name, body.environment))
            if self.work:   # 工作设备也要在拉起 CLI 之前记下：系统提示词里写它，门卫按它放行
                try:
                    await asyncio.to_thread(workdev.start, self.sid, me.name, *self.work)   # 系统提示词按它写能用的设备
                except OSError as e:
                    return self.fail(f"工作设备保存失败：{e}")
            if self.inherit_from:   # 子会话照搬父会话的卡（资料、钩子还在父会话那份目录里）
                await asyncio.to_thread(personas.inherit, self.sid, self.inherit_from)
                await asyncio.to_thread(memory.inherit, self.sid, self.inherit_from)   # 记忆快照也照搬，提示词才一字不差
            else:
                try:   # 拼系统提示词时读它（chat.session_prompt），补充资料这时写到 Claude 那边
                    await asyncio.to_thread(personas.remember, self.sid, self.card, personas.folder(self.sid))
                except OSError as e:
                    return self.fail(f"人设卡「{self.card['name']}」的资料、钩子写不进 {personas.folder(self.sid)}：{e}")
            if body.todos:   # 拉起 CLI 之前记上：会话一开口就能用 cctodo mine 读到这几条；没建成在 finally 里撤掉
                try:
                    self.todo_groups = await asyncio.to_thread(todos.born, me.name, body.todos, self.sid)
                    self.todos_born = True
                except todos.Bad as e:
                    return self.fail(f"没能记下这个会话是从哪几条待办开出的：{e}")
            if self.stopped:
                return
            # 热会话名额（accounts/hot_slots.py）：新会话、分身、子会话的第一句也要占一个名额。CLI 钩子那道闸门（accounts.routes.quota_guard）
            # 靠标签页认会话，第一句交出去时标签页还没建（found 才建），走不到钩子那道，所以在拉起 CLI 之前先过：
            # 满了就不拉起，原因照新建失败报给用户，子会话报回父会话（finally 里 turn_ended）
            if why := await asyncio.to_thread(hot_slots.gate, self.sid, self.account, users.owner_of(self.sid) or me.name, None):
                return self.fail(why)
            env = isolation.for_sid(self.sid)
            d = self.driver = new_driver(self.sid, str(self.cwd), resume=False, account=self.account,
                                         mode=run_mode(self.account, self.mode), model=launch_model(self.account, env, self.model),
                                         effort=launch_effort(body.effort, self.account, env, self.model))
            if self.fork_from:
                # 子会话整段分叉父会话：照会话摘要的写法（summary_run），建好以后、事件循环还没跑到它之前换成从父会话读历史，
                # 新会话用这里定好的编号（归属的用户、人设卡、工作设备都已经按它记下了）
                from dataclasses import replace
                d.options = replace(d.options, resume=self.fork_from, fork_session=True, session_id=self.sid,
                                    resume_session_at=self.fork_at)
            if nonce := getattr(body, 'nonce', None):   # 首句交出去之前记下：重启后核对得出「会话可能已经建出来」，不让前端再建一个
                sendlog.handing(self.sid, [nonce], sendlog.message_uuid(nonce), who=me.name, birth=True)
            self.sent_at = time.time()
            d.send(body.text, body.images, marks=self.marks, **({'nonce': body.nonce} if getattr(body, 'nonce', None) else {}))
            for _ in range(300):   # 最多等 30 秒：启动 CLI 加上写下第一句话
                if self.stopped:
                    return
                # 放进线程：还没写出记录时 find 每次都要经小助手把整个环境的工作区重列一遍，以前在事件循环上同步做，
                # 新建会话的这几秒里每 0.1 秒卡一次全部请求和推送
                if hit := await asyncio.to_thread(calls.find, self.sid):
                    return await self.found(hit)
                if not d.alive:
                    return self.fail(d.error or "Claude Code 没能启动")
                await asyncio.sleep(0.1)
            self.fail("等了 30 秒，Claude Code 还没写出这个会话的记录，已经放弃")
        except HTTPException as e:
            self.fail(e.detail)
        except Exception as e:
            print(f"新建会话 {self.sid} 出错：{type(e).__name__}: {e}\n{traceback.format_exc()}", flush=True)
            self.fail(f"{type(e).__name__}: {e}")
        finally:
            self.done_at = time.monotonic()
            if self.error and self.inherit_from:   # 子会话没建成：当成它出错停下，把原因报回父会话，父会话的 AI 才知道没开出来
                kind = subsessions.KINDS[bool(self.fork_from)]
                subsessions.turn_ended(self.sid, {"text": f"{kind}没建成：{self.error}", "error": True}, self.limited)
            if self.error and self.todos_born:   # 会话没建成，待办上记的开出、认领都不成立
                try:
                    await asyncio.to_thread(todos.unborn, me.name, self.sid)
                except todos.Bad as e:
                    print(f"新建会话 {self.sid} 没建成，待办上的开出记录撤不掉：{e}", flush=True)

    async def found(self, path: Path):
        body, d = self.body, self.driver
        tab = open_tab(path)
        remember_account(tab, self.account)
        remember_tags(tab.id, body.tags + self.todo_groups)   # 从待办页开出的，连同那几条的分组名（todos.born）
        tab.model = d.model or launch_model(self.account, isolation.for_sid(tab.sid), body.model)
        # 选的权限模式一建好就存下来（和换模式一样），释放、重启后照原样恢复。
        # 会话已经建出来了，存不下来不能当成建失败（前端会再建一个），写进这个标签页的出错原因里
        warn = ""
        try:
            await remember_mode(tab, self.mode)
            # 选的模型（新建会话页选的、ccsub --model 点名的、分身和子会话跟着父会话的）也一建好就存进 session_models.json：
            # 以前只记在内存里，标签页释放、实例重启以后再续接（换号、空闲后再发话）就退回号的默认模型
            # （否则指定了模型的子会话在额度恢复续跑时会退回账号默认模型）。
            # 时刻记成 CLI 起来的时候：第一句就是 /model 的照样压过它，存完从头按时间再比一遍（同下面的思考强度）
            tab.model_seen = (None, 0)
            await saved(remember_model(tab, {"model": tab.model, "t": d.since}), "模型")
            # CLI 已经带着 --effort 起来了，选的这档当场就用上。第一句就是 /effort 的话，open_tab 里已经看过了，
            # 存完从头按时间再比一遍（它比 CLI 起来晚，照样压过新建时选的）
            if body.effort:
                tab.effort_seen = (None, 0)
                await saved(remember_effort(tab, {"effort": body.effort, "t": d.since, "on": d.since}), "思考强度")
        except HTTPException as e:
            warn = e.detail
        with contextlib.suppress(OSError, TimeoutError):   # 网页新建的会话，从第一次调用起就记账号
            await asyncio.to_thread(api_calls.start, tab.session.path, self.account, True)
        tab.driver = d   # 刚才开会话用的就是这个驱动，直接交给这个标签接着用
        if nonce := getattr(body, 'nonce', None):
            tab.live.accept(nonce, [body.text], len(body.images or []), tab.session)
            with tab.session.lock:
                tab.live.records(tab.session)
        asyncio.create_task(mark_as_cli(tab.session.path, d))
        brief = tab.brief()
        if warn:
            brief["chatError"] = warn
        self.born = brief
        if self.inherit_from:
            # 分身一分叉就有记录（父会话的整段复制过来），这时第一句还没进记录，之后还可能被提交前的钩子扔掉：
            # 交给 say_watch 核对，扔掉了重发，还不成就报回父会话（不然分身可能一直开不了工）
            watch_say(tab, body.text, "brief", self.me.name, self.sent_at, {"fork": bool(self.fork_from), "switch": False})


BIRTH_KEEP_SECS = 300   # 建完或失败后还留多久


def publish_birth(b: Birth):
    """和上次推送的比，变了才推（阶段内容变了、出错了、建成了）。"""
    old, b.pushed = b.pushed, b.key()
    if old == b.pushed or not subs.get(b.id):
        return
    data = json.dumps(b.message(), ensure_ascii=False)
    for queue in subs[b.id]:
        send(queue, data)


hooks.publish_birth = publish_birth


@router.post("/api/sessions", dependencies=[Depends(full_only)])
async def new_session(body: NewSession, me: Who = Depends(who)):
    """在某个工作目录里开一个新会话、说出第一句话。只做马上能做完的检查就回复，后面的在后台做（见 Birth）。
    登录的人建的会话记在他名下、默认只有他看得到；游客建的是无主会话。"""
    said = time.time()   # 第一句话到了查看器（计时，见 Birth.marks）
    env = private_call(isolation.select, me.name, body.environment)
    if env and body.visible:
        raise HTTPException(400, "独立环境的会话只供本人使用")
    cwd = env.path(body.cwd.strip() or "~") if env else hostfs.Path(body.cwd.strip() or "~").expanduser()
    if not await asyncio.to_thread(cwd.is_dir):   # 配了 run_as 时是跨用户调用，不在事件循环里等
        raise HTTPException(400, f"目录不存在：{cwd}")
    if not body.text.strip() and not body.images:
        raise HTTPException(400, "请输入内容")
    mode = body.mode or DEFAULT_MODE
    if mode not in runtime.MODES:
        raise HTTPException(400, f"不支持该权限模式：{mode}")
    if body.effort is not None and body.effort not in EFFORTS:
        raise HTTPException(400, f"不支持该思考强度：{body.effort}")
    if body.todos:   # 从待办页发来的：先核对这几条都在、没做完（游客没有待办）
        if not me.name:
            raise HTTPException(400, "待办只给登录的用户用")
        body.todos = await asyncio.to_thread(todo_call, todos.check, me.name, body.todos)   # 第一次要读文件，不在事件循环里等
    # 没指定就按这个人的设置（没设就是全局设置）。挑号和下面的 check_paid 都要算余额，放在线程里（见 prepare_speak）
    account = body.account or (await asyncio.to_thread(default_account, me, None, body.environment))[0]
    check_web_account(account)
    if not account:
        raise HTTPException(409, NO_ACCOUNT)
    private_call(isolation.check_account, env, account)
    await asyncio.to_thread(check_paid, me, None, account)
    model = launch_model(account, env, body.model)   # 出生时定下明确模型，默认只初始化这一次
    # 没有单价的模型不许用（rates.unpriced）；中转站的模型按号的单价查（Gemini 只在号的配置里有价，单价表里没有）
    if why := rates.unpriced(rates.billing_model(model, account)):
        raise HTTPException(400, why)
    card = persona_call(personas.pick, me.name, body.persona, body.personaConsent)
    work = None
    if devices.ENABLED and me.name:   # 开了门卫才有设备；游客建的无主会话门卫本来就不认
        mine = sshgw.targets(me.name)
        try:
            work = (workdev.check(body.devicesOff, mine), mine)
        except workdev.Bad as e:
            raise HTTPException(400, str(e))
    if body.remember and me.name:
        # 检查都过了、真要建了才记：人设卡就记成自己的默认，和人设卡页上设的是同一个值
        # 整份重写用户表：放到线程里等它写完，不在事件循环里等磁盘；存不下来照旧抛错给前端
        await asyncio.to_thread(users.remember_fresh_tab, me, body.environment, body.cwd.strip() or "~", body.tags)
        if body.persona is not None and body.rememberPersona:
            persona_call(personas.set_default, me.name, card and card["id"])
    # 同一个首句编号只建一个会话：入口超时后同编号再来，交回原来那个；已经封存的编号不再建（convo/delivery.py）
    if (hit := sendlog.born.get(body.nonce or '')) and hit[0] == me.name:
        return hit[1].message()
    sendlog.refuse_sealed(body.nonce)
    b = Birth(me, body, cwd, account, model, mode, card, work)
    b.marks = [("say", said), ("prepared", time.time())]
    births[b.id] = b
    sendlog.remember_birth(body.nonce, me.name, b)
    asyncio.create_task(b.run())
    b.pushed = b.key()   # 回复里已经带着这一刻的状态
    return b.message()


ENTRY_SDK, ENTRY_CLI = calls.ENTRY_SDK, calls.ENTRY_CLI   # 一样长，原地换不改文件长度；调用表、花费比对开头时不把它当改写（calls.head_key）


async def mark_as_cli(path: Path, d: runtime.Driver):
    """CLI 的 /resume 列表会藏起开头入口标记是 sdk-cli、sdk-py 的会话，网页新建的会话在终端里就看不到。
    CLI 在非交互模式下不认 CLAUDE_CODE_ENTRYPOINT=cli，只好等第一轮结束后，把记录里的 sdk-cli
    原地换成等长的 cli 写法（冒号后补空格，还是合法 JSON）。文件长度不变，CLI 同时往末尾追加也不受影响。"""
    while d.alive and d.running:
        await asyncio.sleep(1)
    try:
        with hostfs.Path(path).open("r+b") as f:
            data = f.read()
            at = data.find(ENTRY_SDK)
            while at >= 0:
                f.seek(at)
                f.write(ENTRY_CLI)
                at = data.find(ENTRY_SDK, at + 1)
    except OSError:
        pass


class EffortBody(BaseModel):
    effort: str | None = None   # None：不指定，按 CLI 自己的设置


@router.post("/api/tabs/{tid}/effort", dependencies=[Depends(full_only)])
async def set_effort(tid: str, body: EffortBody, me: Who = Depends(who)):
    """换网页对话的思考强度。CLI 连着就替用户发一句 /effort，不收掉 CLI（后台任务也不会跟着没了）：
    CLI 空着时当场执行，下一次请求起生效；Claude 正在回复时，这句排到这一轮结束才执行（不会当成插话交给 Claude，
    这一轮剩下的请求还是旧档，实测过），所以 Claude 干活时也能换。
    没连着的，下次发话带着 --effort 起来。用上之前面板上灰着（chat_state 的 effortPending）。"""
    if body.effort is not None and body.effort not in EFFORTS:
        raise HTTPException(400, f"不支持该思考强度：{body.effort}")
    tab = used_tab(tid, me)
    d = tab.driver if tab.driver and tab.driver.alive else None
    if body.effort is None:
        # 不指定、回到 CLI 自己的设置：/effort 说不出这个意思（auto 不是一回事），只能像以前一样收掉 CLI 另起
        if d and d.running:
            raise HTTPException(409, "Claude 正在运行，请在本轮结束后恢复 Claude Code 的默认设置")
        await saved(remember_effort(tab, None), "思考强度")
        # 连着的 CLI 起来时带的就是不指定时该带的那档（设置没写时的默认档，见 launch_effort），就不用另起
        if d and d.effort != launch_effort(None, tab.account, isolation.for_sid(tab.sid), tab.model):
            tab.drop_driver()
        return tab.brief()
    await saved(remember_effort(tab, {"effort": body.effort, "t": time.time(), "on": None}), "思考强度")
    # 快照在发 /effort 之前取：CLI 空着时执行这句只要一眨眼，但发出去那一下驱动算「在跑」，
    # 页面会闪一下「Claude 正在回复」，说明也会写错
    brief = tab.brief()
    if d:
        d.effort_to(body.effort)   # CLI 要是没等到执行这句就没了，自己续接时也带上新的这档
        d.send(f"/effort {body.effort}")
    return brief


class AccountBody(BaseModel):
    account: str
    nativeConfirm: bool = False   # 从 Claude、GPT 切进反重力会话：用户在网页上确认过要把前面的对话整理成文字带过去（acp_viewer.switch_in）
    nativeState: str | None = None   # 原生跨号预览对应的源选择，拒绝迟到的确认
    nativeModel: str | None = None   # 在目标账号模型表里明确选定，和换号一起提交
    nativeEffort: str | None = None


@router.post("/api/tabs/{tid}/account", dependencies=[Depends(full_only)])
async def set_account(tid: str, body: AccountBody, me: Who = Depends(who)):
    """换网页对话用的账号。CLI 进程启动后就换不了号，所以要把连着的 CLI 收掉，下次发话用新号续接；
    Claude 正在干活时不让换，免得把这一轮掐断。此刻付不起的限量号照样能选（选号不花钱），
    发话、连 CLI 时 check_paid 才拦。"""
    check_web_account(body.account)
    if body.account not in runtime.ACCOUNTS or hidden_from(me, body.account):
        raise HTTPException(400, f"账号不存在：{body.account}")
    if body.account in runtime.BANNED:
        raise HTTPException(400, f"{body.account} {runtime.BANNED[body.account]}，无法使用")
    tab = used_tab(tid, me)
    if (d := tab.driver) and d.running:
        raise HTTPException(409, "Claude 正在运行，请在本轮结束后切换账号")
    old = tab.account
    selection_saved = remember_account(tab, body.account)
    tab.manual_pick, tab.next_account = True, None   # 用户自己点的号：下一句就用它，不再替他挑（发过话就清掉，见 hand_over）
    lost, dropped = [], False
    if d and getattr(d, "entry_account", d.account) != body.account:
        dropped = True
        # 后台任务是旧 CLI 的子进程，收掉就跟着没了（见 bg_lost 上面的说明）：记在标签页上，下一句交话时告诉 Claude（hand_over 的 connect 那里），
        # 不然它会一直等那条不会来的结束通知。约好的叫醒交给下一个 CLI，同自动切号
        lost = bg_lost(d)
        tab.lost_bg = getattr(tab, "lost_bg", []) + lost
        tab.drop_driver(keep_wakes=True)
    if old != body.account:
        # 手动换号原来一个字都不记，事后分不清是谁换的，只能靠调用记录推
        cli = ("当时没连着 CLI" if not dropped else f"收掉了旧号的 CLI，{len(lost)} 个后台任务跟着没了" if lost
               else "收掉了旧号的 CLI，没有在跑的后台任务")
        print(f"会话 {tab.sid}：{me.name or CALL} 手动换号 {old} → {body.account}，{cli}", flush=True)
    await saved(selection_saved, "账号和模型")
    return tab.brief()


class ModelBody(BaseModel):
    model: str | None = None


@router.get("/api/tabs/{tid}/info", dependencies=[Depends(full_only)])
async def session_info(tid: str, connect: bool = True, me: Who = Depends(who)):
    """会话信息面板：模型、账号、上下文明细、MCP 状态等。会话没在跑的话，这里会先把 CLI 连起来。
    connect=0（前端悬停时用）：只取已经连着的，没连着就回 409，不为了看一眼去启动 CLI。"""
    tab = seen_tab(tid, me)
    if workflows.is_run(tab.sid):
        raise HTTPException(409, "工作流记录不通过网页重新启动，请查询任务状态")
    # 只能看的人（别人的公开会话）不许为了看信息去启动 CLI；已经连着的照样能看
    if connect and (why := users.use_why(me, tab.sid)):
        if not (tab.driver and tab.driver.client):
            raise HTTPException(403, f"{why}；会话当前未连接，无法查看信息")
        connect = False
    if connect:
        await asyncio.to_thread(check_paid, me, tab.sid, tab.account)   # 连起来就是用这个号启动 CLI；要算余额，不在事件循环里算
        d = await tab.live_driver()
    elif not ((d := tab.driver) and d.client):
        raise HTTPException(409, "会话未连接")
    try:
        return await d.info()
    except Exception as e:
        raise HTTPException(500, f"获取会话信息失败：{e}")


# 输入框打「/」时弹出的指令清单：CLI 连上时把它在网页对话（SDK）里认得的指令交给查看器（初始化结果里的 commands），
# 和终端里能用的不完全一样，以它为准。清单跟着 CLI 的版本、各人的自定义指令和技能变，会话没连着时用最近一次见到的（存在数据目录，重启后照样有）
COMMANDS_FILE = DATA / "slash_commands.json"
try:
    slash_seen = json.loads(COMMANDS_FILE.read_text())
except (OSError, ValueError):
    slash_seen = {}


def _commands_of(raw) -> list[dict]:
    """CLI 给的指令（一项一个 {name, description, argumentHint}，个别版本只给名字）整理成前端要的 {name, desc, hint}"""
    out = []
    for c in raw or []:
        if isinstance(c, str) and c.strip("/"):
            out.append({"name": c.strip().lstrip("/"), "desc": "", "hint": ""})
        elif isinstance(c, dict) and str(c.get("name") or "").strip("/"):
            out.append({"name": str(c["name"]).strip().lstrip("/"), "desc": str(c.get("description") or ""),
                        "hint": str(c.get("argumentHint") or "")})
    return out


@router.get("/api/commands", dependencies=[Depends(full_only)])
async def slash_commands(tab: str | None = None, me: Who = Depends(who)):
    """可用的指令。tab 给了、那个会话的 CLI 正连着，就当场取它的（只读初始化时记下的结果，不发请求）并记下来；
    否则用最近一次见到的。一次都没见过（实例起来以后还没有会话连上过 CLI，以前也没记过）就回空清单和原因，不拿别的东西顶替"""
    global slash_seen
    d = seen_tab(tab, me).driver if tab else None
    if d and d.client:
        info = await d.client.get_server_info() or {}
        got = _commands_of(info.get("commands"))
        if got and got != slash_seen.get("commands"):
            slash_seen = {"commands": got, "ts": time.time()}
            # 交给写盘线程（存不下由它在服务输出里说，重启后要等会话连上 CLI 才有）：磁盘慢时同步写这一下卡过 5 秒
            diskq.rewrite(COMMANDS_FILE, json.dumps(slash_seen, ensure_ascii=False))
        if got:
            return {"commands": got, "live": True}
    if slash_seen.get("commands"):
        return {"commands": slash_seen["commands"], "live": False, "ts": slash_seen.get("ts")}
    return {"commands": [], "why": "尚未有会话连接过 Claude，暂时无法列出可用指令；发送任意消息后再输入「/」即可查看"}


@router.get("/api/tabs/{tid}/heat")
async def tab_heat_api(tid: str, me: Who = Depends(who)):
    """输入框那行缓存提示（前端 chat.js 的 cacheNote）要的冷热：当场按这个标签页现在选的号和模型算（tab_heat），
    和侧边栏、ccsub ls、传话那一关、预测拦截是同一套规矩（reserve.cache_miss），前端不另算。"""
    tab = seen_tab(tid, me)
    try:
        h = await asyncio.to_thread(tab_heat, tab)
    except (OSError, ValueError) as e:
        raise HTTPException(500, f"缓存冷热算不出来：{e}")
    return {k: h.get(k) for k in (*HEAT_SIDE, "ago")}


@router.get("/api/tabs/{tid}/context")
async def context_map(tid: str, me: Who = Depends(who)):
    """上下文的组成，一层层拆到每个文件、每个气泡（拆法见 ctxmap.py），给上下文药丸悬停卡片里的环形图。
    系统部分用 CLI 给的明细：连着就用刚取的，没连着用上次连着时记下的（stale 标出来），都没有就和开头几条合成一块估。
    不为了看一眼去启动 CLI；只读模式、只能看的人也能看（只读会话记录）。叶子上的记录行编号换成条目序号，前端点了能跳过去"""
    tab = seen_tab(tid, me)
    d = tab.driver
    if d and d.client and d.usage:
        tab.cli_usage = d.usage
    usage = tab.cli_usage
    try:
        tree = await asyncio.to_thread(ctxmap.cached, tab.session.path, usage, tab.cwd())
    except Exception as e:
        raise HTTPException(500, f"上下文分析失败：{e}")
    return {**with_seq(tree, tab.session.seq_of), "stale": bool(usage) and not (d and d.client and d.usage is usage)}


class CtxHide(BaseModel):
    keys: list[str]


def ctx_items_of(tab: Tab) -> dict:
    """上下文管理面板要的（在线程里调）：能隐藏的各条（带条目序号，点了跳到那个气泡）、待生效的、上次生效的。"""
    d = tab.driver
    if d and d.client and d.usage:
        tab.cli_usage = d.usage
    got = ctxedit.items(tab.session.path, tab.cli_usage, tab.cwd())
    for x in got["items"]:
        if (s := tab.session.seq_of.get(x["k"].rpartition("#")[0])) is not None:
            x["s"] = s
    return {**got, "pending": ctxedit.pending(tab.sid), "done": ctxedit.last_done(tab.sid)}


@router.get("/api/tabs/{tid}/ctx-items")
async def ctx_items(tid: str, me: Who = Depends(who)):
    """上下文管理：此刻上下文里能隐藏的思考、工具调用、工具结果（拆法同上下文环形图，ctxedit.items），和记下待生效的。只读会话记录。"""
    tab = seen_tab(tid, me)
    try:
        return await asyncio.to_thread(ctx_items_of, tab)
    except (OSError, ValueError) as e:
        raise HTTPException(500, f"上下文分析失败：{e}")


@router.post("/api/tabs/{tid}/ctx-hide")
async def ctx_hide(tid: str, body: CtxHide, me: Who = Depends(who)):
    """上下文管理：把选中的这些记成待生效（和已经记着的并在一起），下一次发话时生效。返回待生效的摘要。"""
    full_only()
    tab = used_tab(tid, me)
    if not body.keys:
        raise HTTPException(400, "没有选中要隐藏的内容")
    d = tab.driver
    if d and d.client and d.usage:
        tab.cli_usage = d.usage
    try:
        p = await asyncio.to_thread(ctxedit.stage, tab.sid, tab.session.path, body.keys, me.name or "",
                                    tab.cli_usage, tab.cwd())
    except ctxedit.Refused as e:
        raise HTTPException(409, str(e)) from None
    except (OSError, ValueError) as e:
        raise HTTPException(500, f"没有记下：{e}") from None
    return {"pending": p}


@router.delete("/api/tabs/{tid}/ctx-hide")
async def ctx_unhide(tid: str, me: Who = Depends(who)):
    """上下文管理：撤销这次编辑（还没生效、记着待生效的那些）。已经生效的不在这里退回。"""
    full_only()
    tab = used_tab(tid, me)
    try:
        gone = await asyncio.to_thread(ctxedit.cancel, tab.sid)
    except OSError as e:
        raise HTTPException(500, f"没有撤销：{e}") from None
    return {"pending": None, "cancelled": gone}


def with_seq(n: dict, seq: dict) -> dict:
    """环形图的树：叶子上的记录行编号（u）换成条目序号（s），前端点了能跳到那个气泡；子代理的行不在主会话的条目里，没有序号"""
    out = {k: v for k, v in n.items() if k not in ("c", "u")}
    if n.get("u") in seq:
        out["s"] = seq[n["u"]]
    if n.get("c"):
        out["c"] = [with_seq(c, seq) for c in n["c"]]
    return out


@router.get("/api/tabs/{tid}/spend")
async def spend_map(tid: str, me: Who = Depends(who)):
    """这个会话花了多少、花在哪（拆法见 spendmap.py），给上下文药丸卡片的「花费」视角：第一圈是缓存写入、缓存命中、输出，
    往外是哪一轮、哪次请求、具体花在什么上。t 是点数，前端换成分。叶子的记录行编号换成条目序号，点了能跳过去"""
    tab = seen_tab(tid, me)
    try:
        own = await asyncio.to_thread(users.own_calls, tab.session.path)
        tree = await asyncio.to_thread(spendmap.cached, tab.session.path, own, tab.cwd())
    except Exception as e:
        raise HTTPException(500, f"花费分析失败：{e}")
    out = with_seq(tree, tab.session.seq_of)
    try:
        out["runs"] = await asyncio.to_thread(spend_runs, tab.session.path.stem)
    except Exception as e:   # 说明拿不到不挡环形图，前端写原因
        out["runsError"] = f"派出去的任务的花费没取到：{e}"
    return out


@router.get("/api/tabs/{tid}/upstream-usage")
async def upstream_usage(tid: str, me: Who = Depends(who)):
    """Amazon Quick 号每条回复的真实上游用量（quick_usage.py）：报给 Claude Code 的那份、上游每一步的明细和加总。
    别的号没有这份记录，replies 就是空的；取不到的原因在 notes 里"""
    tab = seen_tab(tid, me)
    try:
        return await asyncio.to_thread(quick_usage.for_session, tab.session.path.stem)
    except Exception as e:
        raise HTTPException(500, f"真实用量没取到：{e}")


def spend_runs(sid: str) -> list[dict]:
    """底部花费按钮、标题前的数（spend_fields）连同从这个会话派出去的工作流任务（ccrun、ccagent、包装 SDK 经查看器的对外接口发的），
    花费环形图只拆这个会话自己的调用，多出来的就是这些任务（至少说明多出来的来自哪里）。通用的，不认是哪种任务。
    按号和模型并成几行：几次、花了多少（users.spending 格式，前端和按钮上的数同一个算法换成分）、最近那份的任务名；最近发起的在前"""
    groups = {}
    for kid in workflows.runs_of(sid):
        if not (p := calls.find(kid)):
            continue
        sp, info = users.spending(p), workflows.run_info(kid) or {}
        model = info.get("model") if info.get("model") not in ("", "auto", None) else "、".join(sp["all"]) or "没有调用"
        acc = web_account(info["account"]) if info.get("account") and info["account"] != "auto" else ""
        g = groups.setdefault((acc, model), {"account": acc, "model": model, "n": 0, "sp": None, "label": "", "last": 0})
        g["n"] += 1
        g["sp"] = _add_sp(g["sp"], sp)
        if (info.get("created") or 0) >= g["last"]:
            g["last"], g["label"] = info.get("created") or 0, info.get("label") or ""
    out = [{**{k: v for k, v in g.items() if k != "sp"}, **spend_view(g["sp"])} for g in groups.values()]
    return sorted(out, key=lambda g: -g["last"])


@router.post("/api/tabs/{tid}/model", dependencies=[Depends(full_only)])
async def set_model(tid: str, body: ModelBody, me: Who = Depends(who)):
    """换网页对话用的模型；Claude 正连着就当场切换，否则下次发话时生效。"""
    tab = used_tab(tid, me)
    if why := model_refused(tab.account, body.model):
        raise HTTPException(400, why)
    body.model = launch_model(tab.account, isolation.for_sid(tab.sid), body.model)
    await asyncio.to_thread(check_paid, me, tab.sid, tab.account)   # 要把 CLI 连起来才能换；要算余额，不在事件循环里算
    d = await tab.live_driver()
    try:
        await d.set_model(body.model)
    except Exception as e:
        raise HTTPException(500, f"切换失败：{e}")
    # 记下来，不只放在内存里：释放、重启以后续接，还有自动切号，都照它带 --model（Tab.sync_model）
    await saved(remember_model(tab, {"model": body.model, "t": time.time()}), "模型")
    return tab.brief()


MODEL_NAMES = {"claude": "Claude", "gpt": "GPT", "deepseek": "DeepSeek", "glm": "智谱", "gemini": "Gemini"}


def model_refused(account: str, model: str | None) -> str:
    """换模型（网页上的模型选单、会话里的 ccmodel）之前的核对：这个号用不了这个模型就返回说明，能用是空字符串。
    读不了单价表照样往外抛，由调用的地方拦下。"""
    if model and account in RELAY:
        if model not in api_models(account):
            return f"{account} 只接入了 {'、'.join(api_models(account))}"
    elif model and not run_model(account, model):
        kind = MODEL_NAMES.get(account_family(account), account_family(account))
        other = MODEL_NAMES.get(model_family(model), model_family(model))
        return f"{account} 是 {kind} 账号，不支持 {model}；如需使用，请先切换到 {other} 账号"
    return rates.unpriced(rates.billing_model(launch_model(account, None, model), account))   # 不以空模型或最贵档兜底


MODEL_SWITCH_WAIT = 20   # ccmodel set 最多等 CLI 确认切换这么多秒（等不到就先回话，切换照样在事件循环里做完）


def model_choices(account: str) -> str:
    """ccmodel 里写的「这个号能换哪些模型」：中转站、API 号是号上接的那几个，别的按单价表里同一家的（同 ccagent models）。"""
    try:
        if account in RELAY or account in API:
            names = api_models(account)
        else:
            names = sorted(k for k in rates.load() if model_family(k) == account_family(account) and "@" not in k)
    except Exception as e:
        return f"（单价表读不出来，列不出号 {account} 能换哪些模型：{e}）"
    return f"号 {account} 能换的模型：{'、'.join(names) or '没有'}"


def model_cmd(req: dict, user: str, sid: str) -> str:
    """ccmodel（人设卡接口的线程里，personas.handle 经 chat.model_cmd 调）：看、换发命令的这个会话用的模型。
    换法同网页上的模型选单（set_model）：同样的核对（model_refused），CLI 连着就当场切换，再记下来（续接、换号、重启后续上都用它，见 Tab.sync_model）。
    不用 live_driver：命令就是从连着的 CLI 里发出来的。"""
    from convo import personas
    tab = next((t for t in list(tabs.values()) if t.sid == sid), None)
    if not tab:
        raise personas.Bad("查看器这会儿找不到这个会话的标签页，过一会儿再试")
    if "effort" in req:
        return effort_cmd(tab, str(req.get("effort") or "").strip())
    if "set" not in req:
        d = tab.driver if tab.driver and tab.driver.alive else None
        run = tab_model(tab)
        lines = [f"现在用的模型：{run or '号的默认模型'}（号 {tab.account}）"]
        lines.append("这是本会话确定的模型；续接沿用，换号不支持时同步更新，不恢复隐藏的旧选择")
        return "\n".join(lines + [model_choices(tab.account), effort_line(tab)]) + "\n"
    want = relay_model(tab.account, str(req.get("set") or "").strip())   # 不带 [1m] 的 Quick 模型名也认（instance.relay_model）
    try:
        why = model_refused(tab.account, want) if want else "要写换成哪个模型"
    except Exception as e:
        raise personas.Bad(f"单价表读不出来，现在换不了模型：{e}") from None
    if why:
        raise personas.Bad(f"{why}\n{model_choices(tab.account)}")
    if not runtime.sub_loop:
        raise personas.Bad("查看器还没准备好，暂时不能换模型，过一会儿再试")
    fut = asyncio.run_coroutine_threadsafe(model_switch(tab, want), runtime.sub_loop)
    try:
        fut.result(MODEL_SWITCH_WAIT)
    except TimeoutError:   # 不撤：CLI 多半要等这条命令结束才腾出手来确认，那时照样换过去、记下来
        return f"已经交给 Claude Code 换成 {want}，它还没确认，多半要等这条命令结束后才换过去；换好以后换号、续接都沿用它\n"
    except HTTPException as e:
        raise personas.Bad(e.detail) from None
    # aws 会话（Amazon Quick）的上游会话按模型分开（quickproxy 的 requestKey 带着模型），换了模型就要整段重写：写明，让会话里的 AI 告诉用户
    note = ("\n这是 aws 会话（Amazon Quick）：上游会话按模型分开，换了模型以后，下一次请求要把整段上下文重新写进新的上游会话，要等一阵"
            if account_family(tab.account) == "awsquick" else "")
    return f"已换成 {want}（号 {tab.account}），从下一次请求起生效；续接和重启沿用，换号不支持时同步更新会话模型{note}\n"


async def model_switch(tab: Tab, model: str):
    """ccmodel set 交回事件循环做的那一段：CLI 连着就当场切换，再记下来（同 set_model）。"""
    model = launch_model(tab.account, isolation.for_sid(tab.sid), model)
    d = tab.driver if tab.driver and tab.driver.alive else None
    if d:
        try:
            await d.set_model(model)
        except Exception as e:
            print(f"会话 {tab.sid}：会话里的 ccmodel 换成 {model} 没成：{type(e).__name__}: {e}", flush=True)
            raise HTTPException(500, f"Claude Code 没能换成 {model}：{e}")
    await saved(remember_model(tab, {"model": model, "t": time.time()}), "模型")
    print(f"会话 {tab.sid}：会话里的 ccmodel 把模型换成 {model}（{tab.account}）", flush=True)


def effort_line(tab: Tab) -> str:
    """ccmodel 里写的「现在的思考强度」：定过的照存下的那档（续接时 --effort 带它），说清用上了没有（同 chat_state 的 effortPending）；
    没定过的按 Claude Code 自己的设置，连着的 CLI 起来时带的是哪档就写哪档。"""
    d = tab.driver if tab.driver and tab.driver.alive else None
    rec = efforts.get(tab.id)
    if not rec:
        run = getattr(d, "effort", None) if d else launch_effort(None, tab.account, isolation.for_sid(tab.sid), tab.model)
        return f"思考强度：没定过，按 Claude Code 的设置跑{f'（{run}）' if run else ''}"
    used = (getattr(tab.session, "info", None) or {}).get("usedEffort")
    pending = rec.get("on") is None or (used and used != rec["effort"])
    return f"思考强度：{rec['effort']}" + ("（刚换的，还没用上：这一轮结束后才执行，从下一轮起按它跑）" if pending else "")


def effort_cmd(tab: Tab, want: str) -> str:
    """ccmodel effort [档]（人设卡接口的线程里）：看、换发命令的这个会话的思考强度。换法同网页上的思考强度选单（set_effort），
    交回事件循环做（effort_switch）。「不指定、回到 CLI 自己的设置」那一档不给：网页上那样选要收掉 CLI 另起，
    而这条命令就是从连着的 CLI 里发出来的，收掉就把发命令的这一轮掐断了。"""
    from convo import personas
    if not want:
        return effort_line(tab) + "\n"
    if want not in EFFORTS:
        raise personas.Bad(f"没有「{want}」这一档，能选的是：{'、'.join(EFFORTS)}")
    if not runtime.sub_loop:
        raise personas.Bad("查看器还没准备好，暂时不能换思考强度，过一会儿再试")
    fut = asyncio.run_coroutine_threadsafe(effort_switch(tab, want), runtime.sub_loop)
    try:
        sent = fut.result(MODEL_SWITCH_WAIT)
    except TimeoutError:   # 不撤：存盘慢，存好以后照样发 /effort
        return f"思考强度已经交给查看器换成 {want}，还没存好；存好以后这一轮结束时执行，以后换号、续接都沿用它\n"
    except HTTPException as e:
        raise personas.Bad(e.detail) from None
    when = "这一轮结束后才执行，从下一轮起生效" if sent else "下次发话时带着它起来"
    return f"思考强度定成 {want}（号 {tab.account}）：{when}；以后换号、续接、查看器重启后续上都沿用它\n"


async def effort_switch(tab: Tab, effort: str) -> bool:
    """ccmodel effort <档> 交回事件循环做的那一段，同 set_effort：先记下来（还没用上，on 是 None），CLI 连着就记进驱动、替它发一句 /effort。
    命令是从正在回复的这一轮里发出来的，/effort 排到这一轮结束才执行（set_effort 注释里实测过，不会当成插话交给 Claude）；
    CLI 执行了，sync_effort 从记录里认出来，标成用上了。返回发没发 /effort（没连着的下次带着 --effort 起来）。"""
    await saved(remember_effort(tab, {"effort": effort, "t": time.time(), "on": None}), "思考强度")
    d = tab.driver if tab.driver and tab.driver.alive else None
    if d:
        d.effort_to(effort)   # CLI 要是没等到执行这句就没了，自己续接时也带上新的这档
        d.send(f"/effort {effort}")
    print(f"会话 {tab.sid}：会话里的 ccmodel 把思考强度换成 {effort}（{tab.account}）", flush=True)
    return bool(d)


MAX_UPLOAD = 500 << 20    # 单个文件的上限（500MB；反向代理的 client_max_body_size 需同步放宽）
NAME_BYTES = 150         # 文件名留多长（按 UTF-8 字节，前面还要加时间）


def size_text(n: int) -> str:
    return f"{n / (1 << 20):.1f} MB" if n >= 1 << 20 else f"{n / 1024:.1f} KB" if n >= 1024 else f"{n} 字节"


def clean_name(name: str) -> str:
    """只留文件名本身：去掉目录和控制字符；开头的点去掉，不然成了隐藏文件、下载不回来；太长的截短，保留扩展名。"""
    name = "".join(c for c in name.replace("\\", "/").rsplit("/", 1)[-1] if c.isprintable()).strip().lstrip(".")
    stem, ext = (name.rsplit(".", 1)[0], "." + name.rsplit(".", 1)[1]) if "." in name else (name, "")
    if len(ext.encode()) > 20:   # 不像扩展名，整个当名字截
        stem, ext = name, ""
    while stem and len((stem + ext).encode()) > NAME_BYTES:
        stem = stem[:-1]
    return (stem + ext) or "文件"


def open_new(folder, name: str):
    """在上传目录里新建一个文件（时间打头，同一秒重名的加 -2、-3），不覆盖任何已有的文件。"""
    stamp = time.strftime("%Y%m%d-%H%M%S")
    stem, dot, ext = name.rpartition(".") if "." in name else (name, "", "")
    for k in range(1, 100):
        p = folder / (f"{stamp}-{name}" if k == 1 else f"{stamp}-{stem}-{k}{dot}{ext}")
        try:
            return p.open("xb"), p
        except FileExistsError:
            continue
    raise HTTPException(500, f"上传目录中同一秒内的同名文件过多：{folder}")


@router.post("/api/tabs/{tid}/upload", dependencies=[Depends(full_only)])
async def upload(tid: str, name: str, request: Request, me: Who = Depends(who)):
    """网页上传一个文件（请求体就是文件内容），存进这个会话的上传目录，回给前端存在哪；发话时由 say 告诉 Claude。
    能往会话里发话的人才能传。写入以运行 Claude 的用户的身份（hostfs），文件归它，Claude 读得到。"""
    tab = used_tab(tid, me)
    try:
        size = int(request.headers["content-length"])
    except (KeyError, ValueError):
        raise HTTPException(411, f"「{name}」：请求中缺少文件大小")
    if size > MAX_UPLOAD:
        raise HTTPException(413, f"「{name}」大小为 {size_text(size)}，超过上限 {size_text(MAX_UPLOAD)}")
    folder = upload_dir(tab)
    try:
        await asyncio.to_thread(folder.mkdir, parents=True, exist_ok=True)
        f, p = await asyncio.to_thread(open_new, folder, clean_name(name))
    except OSError as e:
        raise HTTPException(500, f"「{name}」：无法在上传目录 {folder} 中创建文件：{e}")
    got = 0
    with f:
        try:
            async for chunk in request.stream():
                got += len(chunk)
                if got > size:
                    raise HTTPException(400, f"「{name}」：收到的数据超过声明的 {size_text(size)}，已停止接收（已收到的部分保留在 {p}）")
                await asyncio.to_thread(f.write, chunk)
        except ClientDisconnect:
            raise HTTPException(400, f"「{name}」上传至 {size_text(got)} 时连接中断（已收到的部分保留在 {p}）")
        except OSError as e:
            raise HTTPException(500, f"「{name}」写入至 {size_text(got)} 时出错：{e}（已收到的部分保留在 {p}）")
    if got != size:
        raise HTTPException(400, f"「{name}」仅收到 {size_text(got)}，应为 {size_text(size)}（已收到的部分保留在 {p}）")
    # 回解析过软链接的真路径：和发话时告诉 Claude 的（upload_note）是同一个写法
    return {"path": str(await asyncio.to_thread(p.resolve)), "name": p.name, "size": got}


MAX_CONVERT = 40 << 20   # 手机直出的原图十几 MB 封顶，留足余量


@router.post("/api/img/jpeg")
async def img_to_jpeg(request: Request, name: str = "", me: Who = Depends(who)):
    """输入框贴的图浏览器自己画不出来时（手机相机直出的 HEIC / HEIF，Claude 也不收）交到这里转成 JPEG（长边 2000、不带 EXIF），
    前端拿回去当普通图片附上（js/chat.js 的 addImages）。只转码、不落盘"""
    if int(request.headers.get("content-length") or 0) > MAX_CONVERT:
        raise HTTPException(413, f"「{name or '图片'}」超过 {MAX_CONVERT >> 20} MB")
    data = bytearray()
    async for chunk in request.stream():
        data += chunk
        if len(data) > MAX_CONVERT:
            raise HTTPException(413, f"「{name or '图片'}」超过 {MAX_CONVERT >> 20} MB")
    try:
        out = await asyncio.to_thread(imgconv.to_jpeg, bytes(data))
    except imgconv.Bad as e:
        raise HTTPException(400, str(e))   # 前端自己在前面写是哪张图
    return Response(out, media_type="image/jpeg")


def upload_note(tab, files: list[str]) -> str:
    """发话时附在话后面，告诉 Claude 这次传了哪些文件、放在哪。只认这个会话上传目录里真有的文件，别的路径当场报错。"""
    folder = upload_dir(tab).resolve()
    lines = []
    for f in files:
        p = tab_path(tab, f).resolve()
        if p.parent != folder:
            raise HTTPException(400, f"该文件不是此会话上传的：{f}")
        try:
            lines.append(f"{p}（{size_text(p.stat().st_size)}）")
        except OSError as e:
            raise HTTPException(400, f"找不到上传的文件：{f}（{e}）")
    return f"（通过网页上传了 {len(lines)} 个文件）\n" + "\n".join(lines)


# ---------- 人设卡（见 personas.py）：建、改、公开、删、设默认；新建会话时选一张 ----------

def persona_call(fn, *args, **kw):
    try:
        return fn(*args, **kw)
    except personas.Bad as e:
        raise HTTPException(400, str(e))


class PersonaFile(BaseModel):
    name: str
    text: str | None = None   # 新加的带全文
    sha: str | None = None    # 留着原来的（或者复制别人的卡时沿用）只交指纹，几十 MB 的资料不用来回传


class PersonaScript(BaseModel):
    name: str
    text: str


class PersonaBody(BaseModel):
    name: str | None = None
    text: str | None = None
    public: bool | None = None
    files: list[PersonaFile] | None = None       # 补充资料，整份替换；不给就是不改
    hooks: dict | None = None                    # 钩子，写法同 settings.json 的 hooks（见 personas.py），整份替换
    scripts: list[PersonaScript] | None = None   # 钩子用的脚本，整份替换


class PersonaDefault(BaseModel):
    id: str | None = None   # 空：新建会话默认不用人设卡


@router.get("/api/personas")
def persona_list(me: Who = Depends(who)):
    return personas.overview(me.name)


@router.post("/api/personas", dependencies=[Depends(full_only)])
def persona_new(body: PersonaBody, me: Who = Depends(who)):
    return persona_call(personas.create, me.name, body.name or "", body.text or "", bool(body.public),
                        [f.model_dump() for f in body.files or []], body.hooks, [s.model_dump() for s in body.scripts or []])


@router.get("/api/personas/{cid}")
def persona_get(cid: str, me: Who = Depends(who)):
    """一张卡连脚本的全文（列表里只有脚本名和字数）：编辑、复制成自己的、第一次用之前弹窗给人看的时候取。"""
    return persona_call(personas.card, me.name, cid)


@router.post("/api/personas/default", dependencies=[Depends(full_only)])
def persona_default(body: PersonaDefault, me: Who = Depends(who)):
    persona_call(personas.set_default, me.name, body.id or None)
    return personas.overview(me.name)


@router.put("/api/personas/{cid}", dependencies=[Depends(full_only)])
def persona_edit(cid: str, body: PersonaBody, me: Who = Depends(who)):
    return persona_call(personas.update, me.name, cid, body.name, body.text, body.public, admin=me.admin,
                        files=None if body.files is None else [f.model_dump() for f in body.files], hooks=body.hooks,
                        scripts=None if body.scripts is None else [s.model_dump() for s in body.scripts])


@router.delete("/api/personas/{cid}", dependencies=[Depends(full_only)])
def persona_delete(cid: str, me: Who = Depends(who)):
    return {"name": persona_call(personas.delete, me.name, cid)}
