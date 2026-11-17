"""会话浏览的网页接口：配置和设置、打开标签页、推送、搜索、图片和文件、总览、侧边栏、分享和归档（2026-11 从 server.py 拆出）"""
import asyncio
import hashlib
import json
import math
import mimetypes
import re
import secrets
import time
import contextlib
from collections import Counter
from pathlib import Path
from urllib.parse import quote
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from pydantic import BaseModel
from core import runtime, diskq, hostfs, rates
from private import isolation
from family import subsessions, groups
from convo import voice
from tools import workflows
from ledger import users, agg, platform_costs
from accounts import api_relay
from extapi import api_gateway
from core.instance import WEB_ENTRIES, base_account, web_account, CALL, DATA, HOST_NAME, ICON_THEME, PC_SETUP_URL, XXLB, ANTIGRAVITY, PAID, PROXIES, SHARE_URL, GPT, GPT_MODELS, API, API_MODELS, PRESENT_AS, RELAY, account_family, EXPIRES, owns, DEFAULT_MODE, DEFAULT_EFFORT, DEFAULT_MODEL
from ledger.users import Who
from core.files import children, private_call, project_dirs, settings_effort, side_touched, tab_id, tab_path
from core.push import births, conn_who, delta_conns, deny_hidden, open_tab_async, open_target, publish, send, subs
from core.runtime import AUTO, EFFORTS, GPT_AUTO_MODE, HERE, PROBE_PROJECT, config, hooks
from core.side import PINS_FILE, Pin, SEEN_FILE, SIDE_FILTERS, SIDE_PAGE_MAX, Seen, _overview, card_of, kids_spend, pins, read_title, recent_since, recent_snapshot, save_seen, seen_at, side_conns, side_feed_msgs, side_heat, side_heat_map, side_root, side_rows, side_scan, side_sent, side_state_of, side_states, side_heat_pre
from core.tabs import SETTINGS_FILE, TAG_COLORS_FILE, remember_tags, saved, settings, spend_fields, tabs, tag_colors, tags, tid_sid
from core.web import Json, check_alive, check_see, check_web_account, full_only, hidden_from, my_features, plain_sub, seen_tab, used_tab, who

router = APIRouter()   # server.py 在原来这批接口的位置 include_router，注册顺序和拆之前一样


# 推送心跳的间隔：心跳里带着它，前端两个间隔都没收到任何消息就标黄（查看器卡住了也看得出来），旧后端 15 秒、不带间隔
HEARTBEAT_SECS = 3
class NewTab(BaseModel):
    path: str = ""
    sid: str = ""   # 分享链接只带会话编号，服务器自己去找文件
    # 是不是用户正在看的那个（前端带上）：正在看的直接解析，后台恢复的排队（见 open_tab_async）。
    # 旧网页不带（None），当作后台排队：只改先后、不丢东西，重启后旧网页一起冲上来也压得住
    focus: bool | None = None


@router.get("/api/config")
def get_config(me: Who = Depends(who)):
    exposed = set(api_gateway.allowed_accounts()) if api_gateway.enabled() and not config.readonly else set()
    return {"root": config.root, "readonly": config.readonly, "account": hooks.default_account()[0], "call": CALL,
            # host：机器在界面上的叫法；xxlb：部署者放好了看板娘的模型；pcSetupUrl：装卸电脑脚本对外的地址；
            # antigravity：实例配置打开了 Antigravity 入口（都见 instance.py）
            "host": HOST_NAME, "xxlb": XXLB, "pcSetupUrl": PC_SETUP_URL,
            "antigravity": ANTIGRAVITY and not config.readonly,
            # proxy 是手工登记的代理端口和节点地区（见 instance.py），没登记的给 null
            # effort：这个号设置里写的思考强度，会话没选过强度时就用它（见 settings_effort）
            # gpt：是不是 GPT 号（模型下拉换成 GPT 的模型，auto 权限模式在它上面按 dontAsk 跑，见 run_mode）
            # family：哪一家的号（claude / gpt / deepseek，模型下拉按它列这家的模型，见 instance.account_family）；
            # api：按 token 付费的 API 号写这家的名字（账号面板上写余额，不画额度血条），不是就是 null
            "accounts": [{"name": a, "banned": a in runtime.BANNED, "note": runtime.BANNED.get(a, ""), "paid": a in PAID,
                          "proxy": PROXIES.get(a), "effort": settings_effort(a), "gpt": a in GPT, "family": account_family(a),
                          "api": api_relay.vendor(a)["name"] if a in API else None,
                          # relay：中转站号能选的模型（[{value, label}]，第一个是默认；label 是配置里写的下拉名字，没写是 null，前端照 Claude 模型的叫法），
                          # 前端的模型下拉、缓存估价（中转站缓存默认一小时）按它认，不认站名
                          "relay": {"models": [{"value": m, "label": RELAY[a]["labels"].get(m)} for m in RELAY[a]["models"]]}
                                   if a in RELAY else None,
                          "costAudit": platform_costs.enabled(a),
                          # hidden：界面上不单列的号（API 回环的替代入口、同站第二把令牌 present_as 并进主号名下）
                          "apiAccess": a in exposed, "hidden": a in WEB_ENTRIES or a in PRESENT_AS}
                         for a in runtime.ACCOUNTS if not hidden_from(me, a)],   # 查看器账号专属的号别人整个不列
            "gptModels": GPT_MODELS, "gptAutoMode": GPT_AUTO_MODE, "apiModels": API_MODELS,
            # 单价（rates.py 换算好的、乘过收钱的比例 rates.PRICE，GPT 模型再乘 rates.GPT_PRICE），前端按最长前缀匹配模型名，只用来写花了多少分
            "rates": rates.load(price=True), "multi": users.MULTI,
            # 新会话标签页还没有会话，权限模式下拉的选项和默认值从这里拿
            "modes": runtime.MODES, "defaultMode": DEFAULT_MODE,
            "efforts": EFFORTS,   # 思考强度的几档（模型下拉里选）
            # 没选过、设置里也没写这个模型的强度时 CLI 带的那档（launch_effort），前端照它写；null 是不带、按 CLI 自己的默认
            "defaultEffort": DEFAULT_EFFORT,
            # Claude 号没选过模型、设置里也没写默认模型时 CLI 带的那个（launch_model），前端照它写；null 是不带
            "defaultModel": DEFAULT_MODEL,
            "shareUrl": SHARE_URL,   # 分享链接用的地址，null 就用浏览器当时的地址（见 instance.py）
            "publicShare": True,    # 前端先探测：旧后端运行期间不能复制一个并未开放的链接
            "firstMessageImages": True,  # 新前端只有看到后端明确支持，才会把首句图片交给新建接口
            "ctxEdit": True,   # 认得上下文管理的接口（/api/tabs/{id}/ctx-items、ctx-hide）；旧后端不给，前端不出「管理…」
            "sidePages": True,   # 认得 /api/side（侧边栏一页页取）；旧后端不给，前端照旧一次取全部
            "sideStatus": True,  # 认得 /api/side/status（侧边栏的状态点）；旧后端不给，只有这台设备上开着的会话有点
            "sideFilter": True,  # /api/side 认得 state、tag 两个筛选，也有 /api/side/tags；旧后端不给，前端只在取到的那些里筛
            "sidePins": True,    # /api/side 第一页带 pinned，有 /api/side/pin；旧后端不给，前端不出置顶
            "sideGroups": True,  # /api/side 第一页带 groups，有 /api/side/groups、/api/side/move；旧后端不给，前端不出分组
            "family": True,      # 有 /api/tabs/{tid}/family（左上角的分身药丸、返回主会话）；旧后端不给，前端不画
            "archive": True,     # 有 /api/sessions/{tid}/archived（分身、子会话跟着一起，看得到就能取消）；旧后端不给，前端照旧调 /deleted
            # 设备级的「桌面应用全屏打开」：前端在这台设备上写这个名字的 cookie，/manifest.json 看它；旧后端不给，前端不出这个开关
            "pwaCookie": users.PWA_COOKIE}


@router.get("/api/settings")
def get_settings(me: Who = Depends(who)):
    """全局设置、这个人自己设的默认账号（多用户实例里登录了才有），外加此刻新建会话会用哪个号、为什么
    （auto 时随额度变，所以每次现算）。canGlobal：能不能改全局那份（单用户实例的主人、多用户实例的查看器账号）。"""
    account, why = hooks.default_account(me)
    # private：独立环境的新会话标签页此刻会用的号（auto 在支持独立环境的号里挑）。why 只给开发者看，前端不显示
    return {"settings": settings, "mine": users.user_default(me), "default": {"account": account, "why": why},
            "private": hooks.default_account(me, environment="private")[0],
            # fresh：上次在新会话标签页上发话时选的运行环境、工作区、标签（users.fresh_tab），游客没有
            "fresh": users.fresh_tab(me),
            # showTests：全部会话、最近会话里显示不显示测试会话（users.show_tests），游客没有
            "showTests": users.show_tests(me),
            # features：新会话页上人设卡、共用环境这几项开没开（users.features），游客没有
            "features": my_features(me),
            # autoSwitch：当前的号被预测拦截拦下时自动切号（users.auto_switch），游客没处关、不给（照样开着）
            "autoSwitch": users.auto_switch(me) if users.MULTI and me.name else None,
            # vibrate：手机上的振动反馈（users.vibrate），游客没处关、不给（照样振）；旧后端不给，前端照样振、不出这个开关
            "vibrate": users.vibrate(me),
            # voice：讯飞语音输入的配置（voice.info，没配是 {}），游客没有；旧后端不给，前端不出语音按钮和这项设置
            "voice": voice.info(me), "voiceServices": voice.services(),
            "fallback": web_account(config.account), "canGlobal": me.admin}


class ShowTestsBody(BaseModel):
    on: bool


@router.post("/api/settings/show-tests")
def set_show_tests(body: ShowTestsBody, me: Who = Depends(who)):
    """「显示测试会话」开关：登录的人一选就存下来，各设备共用。游客和单用户实例前端记在浏览器里，不走这里。"""
    users.set_show_tests(me, body.on)
    return {"showTests": users.show_tests(me)}


@router.post("/api/settings/vibrate")
def set_vibrate(body: ShowTestsBody, me: Who = Depends(who)):
    """「振动反馈」开关：登录的人一选就存下来，各设备一样。"""
    users.set_vibrate(me, body.on)
    return {"vibrate": users.vibrate(me)}


class FeatureBody(BaseModel):
    key: str   # users.FEATURES 里的一个
    on: bool


@router.post("/api/settings/feature")
def set_feature(body: FeatureBody, me: Who = Depends(who)):
    """简洁模式新会话页上人设卡、共用环境、标签那几项的开关：一选就存下来，各设备一样。"""
    users.set_feature(me, body.key, body.on)
    return {"features": my_features(me)}


class SettingsBody(BaseModel):
    defaultAccount: str | None = None   # 别名、auto，或空（不设：自己的就跟全局，全局的就用启动参数）
    scope: str = "global"               # global 全局那份（多用户实例里只给游客用），mine 自己的


@router.post("/api/settings", dependencies=[Depends(full_only)])
def set_settings(body: SettingsBody, me: Who = Depends(who)):
    """改默认账号，存下来。全局那份改了推给所有打开着的页面（各自重新取，因为每人看到的「此刻会用哪个号」不一样）。"""
    want = (body.defaultAccount or "").strip()
    check_web_account(want)
    if want and want != AUTO and (want not in runtime.ACCOUNTS or want in runtime.BANNED):
        raise HTTPException(400, f"{want} 不能设为默认账号：{runtime.BANNED.get(want, '账号不存在')}")
    if want and want != AUTO and EXPIRES.get(base_account(want), math.inf) < time.time():
        raise HTTPException(400, f"{want} 不能设为默认账号：订阅已到期")
    # 个人默认账号不能固定成共用的 Claude 订阅号：大家共用的号额度此起彼伏，固定了反而常常挤在用满的号上，
    # 选「自动」会挑此刻最宽裕的；自己是号主的号除外。已经设了的不动（选择是用户的数据），只是不能再新设
    if body.scope == "mine" and want and want != AUTO and plain_sub(want) and not owns(me.name, want) \
            and want != users.user_default(me):
        raise HTTPException(400, f"{want} 是共用的订阅号，只有号主可以设为默认账号；选「自动」会挑额度最充足的号")
    if body.scope == "mine":
        users.set_user_default(me, want or None)
        return get_settings(me)
    users.need_admin(me)
    if want in PAID and users.MULTI:
        raise HTTPException(400, f"{want} 是限量号，不能设为全局默认账号：全局默认账号供游客和未设置个人默认账号的用户使用，游客无法使用限量号")
    if want:
        settings["defaultAccount"] = want
    else:
        settings.pop("defaultAccount", None)
    try:
        SETTINGS_FILE.write_text(json.dumps(settings, ensure_ascii=False, indent=1))
    except OSError as e:
        raise HTTPException(500, f"设置保存失败：{e}")
    for queue in {q for qs in subs.values() for q in qs}:   # 一条连接订阅了好几个会话，只推一次
        send(queue, '{"settings": true}')
    return get_settings(me)


@router.post("/api/tabs")
async def add_tab(body: NewTab, me: Who = Depends(who)):
    path = await asyncio.to_thread(open_target, body, me)
    tab = await open_tab_async(path, bool(body.focus))
    return await asyncio.to_thread(tab.brief)


@router.get("/api/stream")
async def stream(ids: str = "", delta: int = 0, side: int = 0, me: Who = Depends(who)):
    """推送连接：订阅这几个会话，有新条目就推过来；服务器不认识的编号会让前端重新打开，看不到的告诉它没有权限。
    delta=1 是前端说自己认得表的增量（见 publish）。side=1 是前端要侧边栏随推送下发（见 side_feed_tick）：
    先回一声 sideFeed（前端听到才停掉轮询，旧后端不回就照旧轮询），再给此刻的状态点；一个会话都不订阅也能连"""
    wanted = [t for t in ids.split(",") if t]
    known = [t for t in wanted if t in tabs and users.can_see(me, tabs[t].sid) and not users.is_archived(tabs[t].sid)]
    dead = [t for t in wanted if t in tabs and t not in known and users.is_archived(tabs[t].sid)]   # 别的设备上归档了
    hidden = [t for t in wanted if t in tabs and t not in known and t not in dead]
    # 网页新建、还没写出记录的会话（见 Birth）：只有建它的人订阅得到
    born = [t for t in wanted if t in births and births[t].me.name == me.name]
    queue = asyncio.Queue(maxsize=256)
    conn_who[queue] = me
    if delta:
        delta_conns.add(queue)
    if side:
        side_conns[queue] = me
    for tid in known + born:
        subs[tid].add(queue)

    async def events():
        try:
            yield "retry: 2000\n\n"
            if side:
                yield 'data: {"sideFeed": 1}\n\n'
                first = (await asyncio.to_thread(side_feed_msgs, {me.name: me}, side_scan()))[me.name]
                side_sent[queue] = first
                yield f"data: {first}\n\n"
            for tid in born:   # 订阅前那段时间的进展前端没收到：先把这一刻的状态给它
                yield f"data: {json.dumps(births[tid].message(), ensure_ascii=False)}\n\n"
            for tid in set(wanted) - set(known) - set(hidden) - set(dead) - set(born):
                if tid.startswith("birth-"):   # 服务器重启过（或者早就清掉了），不知道它后来建成没有
                    yield f"data: {json.dumps({'id': tid, 'birth': True, 'gone': True})}\n\n"
                else:
                    yield f"data: {json.dumps({'id': tid, 'reopen': True})}\n\n"
            for tid in hidden:
                yield f"data: {json.dumps({'id': tid, 'denied': users.hidden_why(me)}, ensure_ascii=False)}\n\n"
            for tid in dead:   # 旧页面认的是 deleted，一起带上
                why = users.archived_why(tabs[tid].sid)
                yield f"data: {json.dumps({'id': tid, 'archived': why, 'deleted': why}, ensure_ascii=False)}\n\n"
            beat = time.monotonic()
            # 服务器要关了（Ctrl+C）就自己结束：这条连接不断，uvicorn 关停时就得干等
            while not (runtime.server and runtime.server.should_exit):
                try:
                    yield f"data: {await asyncio.wait_for(queue.get(), 1)}\n\n"
                except asyncio.TimeoutError:
                    pass
                # 心跳：让服务器发现已经断开的连接；发成一条前端收得到的消息（注释行前端看不见），
                # 前端据此判断连接是不是已经「半死」（手机切后台、隧道断过一下时，浏览器不报错也不重连）。
                # 带上这条连接订阅的各会话推到了第几次（v，见 Tab.push_n），前端拿来对账。忙的时候也照样按间隔发，
                # 以前只在闲了一个间隔时才发，一直有推送时就对不了账。排在它前面的推送都已经先发出去了，所以前端收到的比它旧就是真漏了
                if time.monotonic() - beat >= HEARTBEAT_SECS:
                    beat = time.monotonic()
                    v = {t: tabs[t].push_n for t in known if t in tabs and queue in subs.get(t, ())}
                    yield f"data: {json.dumps({'ping': 1, 'every': HEARTBEAT_SECS, 'v': v})}\n\n"
        finally:
            conn_who.pop(queue, None)
            delta_conns.discard(queue)
            side_conns.pop(queue, None)
            side_sent.pop(queue, None)
            for tid in known + born:
                if tid in subs:   # 可见范围改了被撤掉的，这里可能已经没了
                    subs[tid].discard(queue)
                    if not subs[tid]:
                        subs.pop(tid, None)

    return StreamingResponse(events(), media_type="text/event-stream", headers={"X-Accel-Buffering": "no"})


class TagsBody(BaseModel):
    tags: list[str]


@router.post("/api/sessions/{tid}/tags")
def set_tags(tid: str, body: TagsBody, me: Who = Depends(who)):
    """给会话打标签。按会话编号来，会话不用先打开；只动 session_tags.json，只读模式也能改。"""
    return {"id": tid, "tags": tag_session(me, tid, body.tags)}


def tag_session(me: Who, tid: str, names: list[str]) -> list[str]:
    """把会话的标签整份换成 names，返回存下的。网页改标签和会话里的 ccgroup tag（group_tags）都走这里，同一套权限：
    看得到、没删掉、能在网页上用它（users.use_why）。"""
    if not re.fullmatch(r"[0-9a-f]{10}", tid):
        raise HTTPException(400, f"会话编号无效：{tid}")
    if tid not in tid_sid:   # 不知道是哪个会话，就没法确认看不看得到；服务器重启后还没列出过它才会这样
        raise HTTPException(404, "服务器已重启，尚未载入该会话：请刷新全部会话或重新打开该会话后重试")
    check_see(me, tid_sid[tid])
    check_alive(tid_sid[tid])
    if why := users.use_why(me, tid_sid[tid]):
        raise HTTPException(403, why)
    return remember_tags(tid, names)


# 分享链接：拿到链接的人先过网页密码、登录，点开就在自己的查看器里打开这个会话，和公开会话一样只能看、不能发话
# （users.add_link_viewer）。只存随机凭证的散列；会话换了归属的用户、归档着的时候即使旧链接仍在也不再有效。
PUBLIC_SHARES_FILE = DATA / "public_shares.json"
public_shares: dict[str, dict] = users._load(PUBLIC_SHARES_FILE, {})
PUBLIC_TOKEN = re.compile(r"[A-Za-z0-9_-]{40,80}\Z")


def share_manager(me: Who, sid: str):
    if not me.name or (not me.admin and me.name != users.owner_of(sid)):
        raise HTTPException(403, "仅会话主人和查看器账号可分享或撤销分享")
    if (users._rec(sid) or {}).get("environment"):   # 和 users.set_visible 一个规矩
        raise HTTPException(400, "独立环境里的会话只供本人使用，不能分享给其他用户")


def share_record(token: str) -> tuple[str, dict]:
    if not PUBLIC_TOKEN.fullmatch(token):
        raise HTTPException(404, "分享链接不存在或已撤销")
    rec = public_shares.get(hashlib.sha256(token.encode()).hexdigest())
    if not isinstance(rec, dict) or not users.SID_RE.fullmatch(rec.get("sid", "")):
        raise HTTPException(404, "分享链接不存在或已撤销")
    sid = rec["sid"]
    if users.is_archived(sid) or users.owner_of(sid) != rec.get("owner"):
        raise HTTPException(404, "分享链接不存在或已撤销")
    return sid, rec


@router.post("/api/tabs/{tid}/public-share")
def create_public_share(tid: str, request: Request, me: Who = Depends(who)):
    tab = seen_tab(tid, me)
    share_manager(me, tab.sid)
    token = secrets.token_urlsafe(36)
    with users._lock:
        public_shares[hashlib.sha256(token.encode()).hexdigest()] = {"sid": tab.sid, "owner": users.owner_of(tab.sid)}
        try:
            users._save(PUBLIC_SHARES_FILE, public_shares)
        except HTTPException:
            public_shares.pop(hashlib.sha256(token.encode()).hexdigest(), None)
            raise
    base = (SHARE_URL or str(request.base_url)).rstrip("/")
    return {"url": f"{base}/share/{token}"}


@router.delete("/api/tabs/{tid}/public-share")
def revoke_public_share(tid: str, me: Who = Depends(who)):
    tab = seen_tab(tid, me)
    share_manager(me, tab.sid)
    with users._lock:
        removed = {k: v for k, v in public_shares.items() if v.get("sid") == tab.sid}
        for k in removed:
            del public_shares[k]
        try:
            users._save(PUBLIC_SHARES_FILE, public_shares)
        except HTTPException:
            public_shares.update(removed)
            raise
    users.clear_link_viewers(tab.sid)
    deny_hidden(tab.sid)   # 靠链接正开着它的标签页当场收到「没有权限」
    return {"revoked": len(removed)}


@router.get("/share/{token}")
def share_link(token: str):
    """分享链接：转进查看器，登录以后由 app.js 的 openShared 凭它打开（下面的 open_share）"""
    return RedirectResponse(f"/#share={token}", status_code=303)


@router.post("/api/share/{token}")
def open_share(token: str, me: Who = Depends(who)):
    """记下这个人能看分享的会话，交回会话编号，前端照常打开"""
    if not me.name:
        raise HTTPException(403, "请登录后打开分享的会话")
    sid, _ = share_record(token)
    users.add_link_viewer(sid, me.name)
    return {"sid": sid}


class ShareBody(BaseModel):
    visible: str | list[str]   # "public"，或者一串用户名


@router.post("/api/tabs/{tid}/share")
def set_share(tid: str, body: ShareBody, me: Who = Depends(who)):
    """改会话的可见范围（主人和查看器账号）。从此看不到它的人，正开着的标签页当场收到「没有权限」。"""
    tab = seen_tab(tid, me)
    users.set_visible(me, tab.sid, body.visible)
    deny_hidden(tab.sid)
    publish(tab)
    return tab.brief()


class OwnerBody(BaseModel):
    owner: str | None = None   # 空就是清掉主人，变回无主


@router.post("/api/tabs/{tid}/owner")
def set_owner(tid: str, body: OwnerBody, me: Who = Depends(who)):
    """查看器账号改会话的主人。"""
    tab = seen_tab(tid, me)
    users.set_owner(me, tab.sid, (body.owner or "").strip() or None)
    deny_hidden(tab.sid)
    publish(tab)
    return tab.brief()


@router.get("/api/tags")
def all_tags(me: Who = Depends(who)):
    """只列这个用户看得到的会话标签，私有标签和颜色键也不能泄露给别人。"""
    for d in project_dirs(me):
        if d.is_dir():
            for p in children(d, "*.jsonl"):
                tid_sid[tab_id(p)] = p.stem
    count = Counter(n for tid, names in tags.items()
                    if tid in tid_sid and users.can_see(me, tid_sid[tid])
                    for n in names)
    return {"tags": [n for n, _ in count.most_common()], "colors": {n: c for n, c in tag_colors.items() if n in count}}


class TagColorBody(BaseModel):
    tag: str
    color: int | None = None   # 色板里的第几种；不给就回到按名字自动配色


@router.post("/api/tags/color")
def set_tag_color(body: TagColorBody, me: Who = Depends(who)):
    """给标签挑颜色，只记在 tag_colors.json 里，只读模式也能改；匿名看分享的人不能改。"""
    if not me.name:
        raise HTTPException(401, "请登录后修改标签颜色")
    name = body.tag.strip()[:24]
    if not name:
        raise HTTPException(400, "标签名不能为空")
    if body.color is None:
        tag_colors.pop(name, None)
    elif 0 <= body.color < 16:
        tag_colors[name] = body.color
    else:
        raise HTTPException(400, f"不支持该颜色：{body.color}")
    with contextlib.suppress(OSError):
        TAG_COLORS_FILE.write_text(json.dumps(tag_colors, ensure_ascii=False))
    return {"colors": all_tags(me)["colors"]}


@router.get("/api/tabs/{tid}/items")
def get_items(tid: str, since: int = 0, gen: str = "", tail: int = 0, start: int = -1, end: int = -1,
              me: Who = Depends(who)):
    """三种取法：
    - 默认：接着 since 往后取（前端已经有前面的了）
    - start/end：往上补一段更早的（前端翻到顶的时候用）
    - tail：第一次打开、或者换代了，只取末尾这些条。
      长会话的首屏就不用等着几千条一起画出来了
    """
    tab = seen_tab(tid, me)
    s = tab.session
    if start >= 0:
        stop = len(s.items) if end < 0 else max(start, min(end, len(s.items)))
        return Json({**tab.brief(), "start": start, "items": s.items[start:stop]})
    # 先读一下记录新写的：内存里的条目只在后台循环那一圈才更新，可快照里「在不在跑」是从 CLI 那边现取的，
    # 一轮刚结束时不读就会给出「已经不跑了、回复还没有」
    s.poll()
    at = since if gen == s.gen else (max(0, len(s.items) - tail) if tail else 0)
    return Json({**tab.brief(), "start": at, "items": s.items[at:]})   # 几百条对话内容，不过 jsonable_encoder（Json）


class PushGap(BaseModel):
    id: str
    kind: str = "behind"     # behind 心跳说服务器推得比前端收到的多；stale 整段拉取的回复比已经收到的推送旧，没拿来覆盖
    have: int | None = None  # 前端收到的推送编号（见 Tab.push_n）
    want: int | None = None  # behind 是心跳里的编号，stale 是那份拉取回复带的编号
    n: int | None = None     # 前端手上一共几条


@router.post("/api/push_gap")
def push_gap(body: PushGap, me: Who = Depends(who)):
    """前端对账时发现前后端没对上，只记一笔日志（补拉由前端自己做），查漏推、查拉取和推送交错用。"""
    tab = tabs.get(body.id)
    if not tab or not users.can_see(me, tab.sid):
        return {"ok": False}
    pushed = tab.pushed[1] if tab.pushed else None
    what = (f"前端收到第 {body.have} 次推送、服务器已推到第 {body.want} 次，前端补拉一次" if body.kind == "behind"
            else f"整段拉取的回复是第 {body.want} 次推送时的、比前端已收到的第 {body.have} 次旧，没拿来覆盖")
    print(f"推送对账：{me.name or '游客'} 的会话 {tab.sid}：{what}（前端 {body.n} 条，服务器推过 {pushed} 条）", flush=True)
    return {"ok": True}


def snippet(text: str, at: int, n: int, around: int = 46):
    """命中的那一小段，前后各留一点上下文。"""
    start, stop = max(0, at - around), min(len(text), at + n + around)
    return ("…" if start else "") + text[start:stop].replace("\n", " ") + ("…" if stop < len(text) else "")


# 找话的筛选分类：用户说的（含斜杠命令）、Claude 的回复、思考、工具（调用和结果）、其他
SEARCH_GROUPS = ("user", "text", "thinking", "tool", "other")
KIND_GROUP = {"user": "user", "command": "user", "text": "text", "thinking": "thinking", "tool": "tool", "result": "tool"}
# 带字的思考块是说给用户听的过渡话（见 session.py），能搜到字的思考块就算回复
BLOCK_GROUP = {"text": "text", "thinking": "text", "tool_use": "tool"}


def line_group(line: bytes, q: str) -> str:
    """全部会话里命中的一行记录算哪一类。助手的一行里有好几块时，看词落在哪一块里。"""
    try:
        d = json.loads(line)
    except ValueError:
        return "other"
    content = (d.get("message") or {}).get("content")
    blocks = [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []
    if d.get("type") == "user" and not d.get("isMeta"):
        return "tool" if any(b.get("type") == "tool_result" for b in blocks) else "user"
    if d.get("type") == "assistant":
        for b in blocks:
            if q in json.dumps(b, ensure_ascii=False):
                return BLOCK_GROUP.get(b.get("type"), "other")
    return "other"


def file_hits(data: bytes, needle: bytes, q: str) -> Counter:
    """一个会话文件里每一类各有几行命中。只解析含有这个词的那几行，其余的不碰。"""
    counts, at = Counter(), data.find(needle)
    while at >= 0:
        start, end = data.rfind(b"\n", 0, at) + 1, data.find(b"\n", at)
        end = len(data) if end < 0 else end
        counts[line_group(data[start:end], q)] += 1
        at = data.find(needle, end)
    return counts


@router.get("/api/search")
def search(q: str, tid: str = "", limit: int = 80, kinds: str = "", me: Who = Depends(who)):
    """找文字。给了会话编号就在那个会话里精确找到第几条；不给就扫一遍全部会话，看哪些里面有。
    kinds 是要看的分类（逗号隔开，见 SEARCH_GROUPS），不给就是全部；counts 是每一类各命中多少，不受筛选影响。

    大小写敏感：中文用不上转换，英文精确匹配也更符合找代码、找路径的直觉。
    """
    q = q.strip()
    if not q or (len(q) < 2 and q.isascii()):   # 中文一个字也有得找，英文单个字母命中太多
        raise HTTPException(400, "英文至少两个字母，中文至少一个字")
    want = set(kinds.split(",")) & set(SEARCH_GROUPS) if kinds else set(SEARCH_GROUPS)

    if tid:
        tab = seen_tab(tid, me)
        hits, counts = [], Counter()
        for i, it in enumerate(tab.session.items):
            text = it.get("text") or ""
            if it.get("kind") == "tool":
                text = f"{it.get('name', '')} {json.dumps(it.get('input', {}), ensure_ascii=False)}"
            at = text.find(q)
            if at >= 0:
                group = KIND_GROUP.get(it.get("kind"), "other")
                counts[group] += 1
                if group in want and len(hits) < limit:
                    hits.append({"seq": i, "kind": it.get("kind"), "ts": it.get("ts"),
                                 "text": snippet(text, at, len(q))})
        shown = sum(counts[g] for g in want)
        return {"hits": hits, "more": shown > len(hits), "counts": counts, "total": len(tab.session.items)}

    needle = q.encode()
    found, counts = [], Counter()
    for d in project_dirs(me):
        if not d.is_dir() or d.name == PROBE_PROJECT:
            continue
        for p in children(d, "*.jsonl"):
            if workflows.is_run(p.stem):
                continue
            if not users.can_see(me, p.stem) or users.is_archived(p.stem):   # 看不到的、归档的会话，里面的话也搜不出来
                continue
            try:
                data = p.read_bytes()
                if needle not in data:
                    continue
                st = p.stat()
            except OSError:
                continue
            per = file_hits(data, needle, q)
            counts.update(per)
            if n := sum(per[g] for g in want):
                found.append({**card_of(p, st.st_mtime, st.st_size), "hits": n})
    found.sort(key=lambda s: (-s["hits"], -s["mtime"]))
    return {"sessions": found[:limit], "counts": counts}


@router.get("/api/tabs/{tid}/image/{key}")
def get_image(tid: str, key: str, me: Who = Depends(who)):
    """会话里的图片（贴的、工具结果里的）。条目里只带编号，看到了、点开了才来取这一张，
    服务器这时才回会话记录里读（Session.read_image），而且能被浏览器缓存住。"""
    try:
        got = seen_tab(tid, me).session.read_image(key)
    except (OSError, ValueError, KeyError, IndexError, TypeError) as e:
        raise HTTPException(500, f"无法从会话记录中读取该图片（{type(e).__name__}: {e}），请刷新页面后重试")
    if not got:
        raise HTTPException(404, "图片不存在")
    media, raw = got
    return Response(raw, media_type=media, headers={"Cache-Control": "public, max-age=604800, immutable"})


# 回复里能引用的服务器图片（前端 markdown.js 认的格式和这里一致）
IMAGE_FILES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif",
               ".webp": "image/webp", ".svg": "image/svg+xml"}


@router.get("/api/tabs/{tid}/file")
def get_file(tid: str, path: str, download: bool = False, check: bool = False, me: Who = Depends(who)):
    """回复和示意图里引用的服务器上的图片（Claude 用脚本画好存成文件的图），相对路径按会话的工作目录算。
    看得到这个会话才给，而且只给图片（按软链接指向的真文件认），不然谁都能借它把服务器上的登录凭据之类下载走。
    文件会被重新画，不让浏览器长存；svg 里能带脚本，单独打开这个地址时不能让它以查看器的身份跑，所以加 sandbox。
    download=1 是回复里的下载链接和看大图时的保存（见 download_file），check=1 只查能不能下、不回文件内容。"""
    tab = seen_tab(tid, me)
    p = tab_path(tab, path)
    if not p.is_absolute():
        if not (cwd := tab.cwd()):
            raise HTTPException(400, f"会话记录中缺少工作目录，无法解析相对路径：{path}")
        p = tab_path(tab, cwd) / p
    p = p.resolve()
    media = IMAGE_FILES.get(p.suffix.lower())
    if download:
        # 图片照看图的规矩给：下载拿到的字节和看图时一模一样，不多露任何东西，再按下载的规矩拦就成了能看不能存。
        # 别的文件照旧要能往会话里发话，范围也照旧
        return download_file(tab if media else used_tab(tid, me), p, me, check, image=bool(media))
    if not media:
        raise HTTPException(403, f"仅支持查看图片（{'、'.join(IMAGE_FILES)}）：{p}")
    if not p.is_file():
        raise HTTPException(404, f"文件不存在：{p}")
    headers = {"Content-Security-Policy": "sandbox"}
    if hostfs.SPLIT or isolation.for_sid(tab.sid):
        try:
            return Response(p.read_bytes(), media_type=media, headers=headers)
        except OSError as e:
            raise HTTPException(500, f"无法读取该文件：{e}")
    return FileResponse(p, media_type=media, headers=headers)


# 网页上传的文件放在运行 Claude 的那个用户的家目录下、按会话分开：Claude 读得到，又不弄乱项目目录。
# 目录名不带点：下载不许经过隐藏目录（见 download_file），传上去的文件也要能原样下载回来
UPLOADS = hostfs.HOME / "cc_uploads"
def upload_dir(tab) -> Path:
    env = isolation.for_sid(tab.sid)
    return (env.path(env.home) / "cc_uploads" if env else UPLOADS) / tab.sid


def download_file(tab, p, me: Who, check: bool, image: bool = False):
    """回复里的下载链接和看大图时的保存。查看器账号什么都能下；别人只能下这个会话工作目录和上传目录里的文件，
    而且不能经过隐藏目录、不能是隐藏文件：工作目录常常就是家目录，各号的登录凭据、ssh 钥匙都在点开头的目录里。
    image 是页面上本来就能看的图片（后缀已按软链接指向的真文件认过），看得到会话就能下，不受上面的范围限制。"""
    if not me.admin and not image:
        roots = [tab_path(tab, r).resolve() for r in (tab.cwd(), str(upload_dir(tab))) if r]
        rel = next((p.relative_to(r) for r in roots if p.is_relative_to(r)), None)
        if rel is None:
            raise HTTPException(403, f"仅可下载此会话工作目录和上传目录中的文件：{p}")
        if any(part.startswith(".") for part in rel.parts):
            raise HTTPException(403, f"不提供隐藏文件及隐藏目录中文件的下载（其中常存放登录凭据）：{p}")
    try:
        if not p.is_file():
            raise HTTPException(404, f"文件不存在：{p}")
        size = p.stat().st_size
    except OSError as e:
        raise HTTPException(500, f"无法查看该文件信息：{p}（{e}）")
    if check:
        return {"name": p.name, "size": size}
    media = mimetypes.guess_type(p.name)[0] or "application/octet-stream"
    headers = {"Content-Disposition": f"attachment; filename*=UTF-8''{quote(p.name)}", "Content-Length": str(size),
               "Content-Security-Policy": "sandbox"}
    try:
        f = p.open("rb")   # 经小助手打开（同一个用户时就是自己开），读还在这边，大文件也不用整个读进内存
    except OSError as e:
        raise HTTPException(500, f"无法打开该文件：{p}（{e}）")

    def chunks():
        with f:
            while data := f.read(1 << 20):
                yield data
    return StreamingResponse(chunks(), media_type=media, headers=headers)


@router.get("/api/browse")
def browse(path: str = "", environment: str = "shared", me: Who = Depends(who)):
    """列出目录下的子目录和 .jsonl 会话，隐藏的也列（按修改时间倒序，附带会话标题）。
    看不到的会话不列，以它的编号命名的目录（里面是它的子代理记录）也不列。
    这是以运行 Claude 的系统用户的身份去列的，谁都能列哪里都行的话，服务器上的目录结构就全露出去了：
    游客不能用；不是查看器账号的只能列这个用户家目录里面的（按软链接指向的真目录认），新建会话挑工作目录够用了。"""
    if not me.name:
        raise HTTPException(401, "请登录后浏览文件夹")
    env = private_call(isolation.select, me.name, environment)
    folder = env.path(path or "~") if env else hostfs.Path(path or config.root or "~").expanduser()
    home = env.path(env.home) if env else hostfs.HOME
    if not folder.is_dir():
        raise HTTPException(400, f"不是文件夹：{folder}")
    if not me.admin and not folder.resolve().is_relative_to(home.resolve()):
        raise HTTPException(403, f"仅可浏览 {home} 中的文件夹：{folder}")
    # 直接输入路径进到看不到的会话的子代理目录里，也不行（不是会话编号的目录名查不到主人，照常放行）
    check_see(me, folder.parent.name if folder.name == "subagents" else folder.name)
    entries = []
    for p in folder.iterdir():
        try:
            if not (p.is_dir() or p.suffix == ".jsonl"):
                continue
            st = p.stat()
        except OSError:   # 读不了的（比如掉线的挂载目录）就跳过，不让整个列表出错
            continue
        is_dir = p.is_dir()
        if not users.can_see(me, p.name if is_dir else users.sid_of(p)):
            continue
        entries.append({"name": p.name, "path": str(p), "dir": is_dir,
                        "mtime": st.st_mtime, "size": st.st_size,
                        "title": "" if is_dir else read_title(p, st.st_mtime, st.st_size),
                        **({"spent": {}, "spentPaid": {}} if is_dir else spend_fields(p))})
    entries.sort(key=lambda x: (not x["dir"], -x["mtime"]))
    return {"path": str(folder), "parent": str(folder.parent), "entries": entries[:300]}


@router.get("/api/overview")
def overview(mins: float | None = None, mine: int = 0, me: Who = Depends(who)):
    """家目录 .claude/projects 下的所有会话（这个人看得到的），按工作区分组，组内和组间都是最近更新的在前。
    给了 mins 时，每张卡片再带上最近这么多分钟的用量（recent，格式同 spent / spentPaid），按它怎么排、怎么分组由前端做。
    归档的会话不进分组，另外放在 archived 里（看得到的人都给：看得到就能取消归档），最近归档的在前；
    旧页面认的是 deleted，同一份也放在那里。
    mine=1 只列自己名下的（简洁模式侧边栏的「最近」只列自己的）：卡片上的总消耗每张都要算，
    查看器账号看得到全组几百个会话，以前算完了前端再扔掉别人的。游客没有名下的会话，照旧全列"""
    since = recent_since(mins)
    # 一次请求里所有卡片用同一份统一汇总（agg.pinned）：几千张卡片不用各自再核一遍全局依据。
    # 几千张卡片过 jsonable_encoder 要上百毫秒、还在事件循环里，所以直接编好交回（Json）
    with agg.pinned():
        return Json(_overview(since, mine, me))


@router.get("/api/side")
def side_page(limit: int = 50, before: str = "", tests: int = 0, state: str = "", tag: str = "", me: Who = Depends(who)):
    """简洁模式侧边栏的「最近」，一页页给（用户反馈开侧边栏卡）：以前一次把名下全部会话连同总消耗交给前端、前端全画出来，
    主人名下八百多个，开侧边栏、换会话都要重画几百行。现在按最近更新排好（side_rows），只给 before 后面的 limit 个，
    总消耗也只给这几张卡片算，前端滚到哪儿再要下一页。before 是上一页最后一行的「修改时间:路径」；
    翻页的工夫里有会话更新了会挪到最上面，前端重新取第一页时拿到。more：后面还有没给的。
    state、tag 是「最近」右边漏斗和标签两个筛选：只列这个状态的（SIDE_FILTERS）、带这个标签的，
    在这里筛好再分页，没取到的那几页里符合的也不会漏"""
    if not 0 < limit <= SIDE_PAGE_MAX:
        raise HTTPException(400, f"每页行数须在 1 到 {SIDE_PAGE_MAX} 之间")
    if state and state not in SIDE_FILTERS:
        raise HTTPException(400, f"不支持「{state}」状态筛选")
    cut = None
    if before:
        t, _, at = before.partition(":")
        try:
            cut = (-float(t), at)
        except ValueError:
            raise HTTPException(400, "翻页位置格式错误，应为「修改时间:路径」")
    snap = recent_snapshot(me)
    rows = side_rows(me, tests, snap)
    # 子会话跟着走的那一层：列得出来的最上面一层祖先。按筛之前的全部会话算，筛着的时候平铺的子会话照样认得出该进哪个组
    root = side_root(rows)
    if state:
        want, state_of = SIDE_FILTERS[state], side_state_of(me)   # 只问列出来的这些，不把干完过的会话整个过一遍
        rows = [r for r in rows if state_of(users.sid_of(r[4])) in want]
    if tag:
        rows = [r for r in rows if tag in tags.get(tab_id(r[4]), ())]
    # 置顶的（side_pin）从分页里拿出来，第一页（没有 before）一次全给，照样按最近更新排、照样受两个筛选管
    mine = set(pins.get(me.name, ())) if me.name else set()
    # 子会话（subsessions.py）折叠挂在父会话下面：父会话也列得出来时，子会话不单独占一行、不进分页，跟着父会话的卡片走（subs）；
    # 孙会话挂在它直接的父会话下面（那张卡片自己的 subs，一层层往下；以前一律挂最上面那一层，子会话自己的计数永远是 0）。
    # root 往上找到别的会话，说明直接的父会话列得出来；列不出来时 root 就是它自己，照旧单独一行。
    # 置顶了的子会话照旧单独一行；筛着状态、标签时照旧平铺，免得父会话被筛掉、子会话跟着不见
    under: dict[str, list] = {}
    if not state and not tag and (parents := subsessions.kids_map()):
        keep = []
        for r in rows:
            s = users.sid_of(r[4])
            if root(s) != s and tab_id(r[4]) not in mine:
                under.setdefault(parents[s], []).append(r)
            else:
                keep.append(r)
        rows = keep
    top = [r for r in rows if tab_id(r[4]) in mine]
    if top:
        rows = [r for r in rows if tab_id(r[4]) not in mine]
    # 分组（groups.py）：放进组的（子会话看它跟着的那一层）从分页里拿出来，第一页一次全给、按组装好，照样按最近更新排、受两个筛选管；
    # 置顶的照旧在最上面、不进组。组按建的先后列，筛着的时候没有符合的会话也照样列出来（items 是空的）
    mine_g = groups.view(me.name) if me.name and not groups.broken else {"groups": [], "of": {}}
    gids = {g["id"] for g in mine_g["groups"]}

    def gid_of(r) -> str | None:
        g = mine_g["of"].get(root(users.sid_of(r[4])))
        return g if g in gids else None
    boxes: dict[str, list] = {}
    if gids:
        keep = []
        for r in rows:
            (boxes.setdefault(g, []) if (g := gid_of(r)) else keep).append(r)
        rows = keep
    if cut is not None:
        rows = [r for r in rows if (r[0], r[1]) > cut]

    table, now = rates.load(price=True), time.time()   # 冷热（side_heat）：冷的会话名字字色变灰，「⋯」菜单里写接着聊要花多少
    # 这一页要画的卡片（连同下面挂着的子会话、孙会话）里要现算冷热的，此刻的文件状态一次问完（side_heat_pre），不每张各经小助手来回几趟
    shown, seen_s = [], set()

    def collect(rs):
        for r in rs:
            if (s := users.sid_of(r[4])) not in seen_s:
                seen_s.add(s)
                shown.append(r)
                collect(under.get(s, ()))
    collect(rows[:limit] + (top + [r for g in boxes.values() for r in g] if cut is None else []))
    pre = side_heat_pre([(r[4], r[2]) for r in shown])

    def sub_cards(s: str, seen: set) -> list[dict]:
        """s 下面直接挂着的子会话的卡片，各自再带上自己下面的（subs）；fork：是分身（整段分叉出去的）"""
        out = []
        for k in under.get(s, ()):
            if (ks := users.sid_of(k[4])) in seen:
                continue
            kc = {**card_of(k[4], k[2], k[3], snap), "ws": k[5], "test": k[6], "fork": subsessions.is_fork(ks),
                  **side_heat(k[4], k[2], table, now, pre)}
            if grand := sub_cards(ks, seen | {ks}):
                kc["subs"] = grand
            out.append(kc)
        return out

    def card(r) -> dict:
        c = {**card_of(r[4], r[2], r[3], snap), "ws": r[5], "test": r[6], **side_heat(r[4], r[2], table, now, pre)}
        if subs := sub_cards(sid := users.sid_of(r[4]), {sid}):
            c["subs"] = subs
        if gids and (g := gid_of(r)):   # 在哪个组里（置顶的也带，会话菜单「移到分组」打勾用）
            c["group"] = g
        if root(s := users.sid_of(r[4])) != s:   # 跟着父会话走的子会话（筛着时平铺出来的、置顶的）：菜单里不给「移到分组」
            c["kid"] = True
        else:   # 主会话那行的花费合并它的分身、子会话（kids_spend）
            c.update(kids_spend(s, me, snap))
        return c
    out = {"items": [card(r) for r in rows[:limit]], "more": len(rows) > limit}
    if cut is None:
        out["pinned"] = [{**card(r), "pinned": True} for r in top]
        if me.name:   # 游客没有分组；分组的记录读不出来要说出来，不能当成没有分组
            out["groups"] = [{"id": g["id"], "name": g["name"], "items": [card(r) for r in boxes.get(g["id"], [])]}
                             for g in mine_g["groups"]]
            if groups.broken:
                out["groupsError"] = groups.broken
    return Json(out)


@router.get("/api/side/tags")
def side_tags(tests: int = 0, me: Who = Depends(who)):
    """「最近」右边标签图标点开的那张单子：侧边栏列得出来的会话上打过的全部标签，连同各有几个会话，多的在前。"""
    counts: dict[str, int] = {}
    for r in side_rows(me, tests, recent_snapshot(me)):
        for name in tags.get(tab_id(r[4]), ()):
            counts[name] = counts.get(name, 0) + 1
    return {"tags": [{"name": n, "count": c} for n, c in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))]}


@router.get("/api/side/status")
async def side_status(me: Who = Depends(who)):
    """侧边栏的状态点：自己名下（筛法同 /api/side）、此刻不闲着的会话，会话编号 → run / limit / error / unread。
    简洁模式一次只开一个会话，别的会话前端没有标签页、不知道状态，所以由这里给；侧边栏开着时前端每几秒问一次。
    在事件循环里跑，驱动的状态都是在这里改的，读到的是一致的。
    heat 是顺带给的最近动过的会话的冷热（side_heat_map），号用完、冷热变了侧边栏几秒内跟上；旧前端不认，不碍事"""
    # 有人名下几千个没看过的会话，这张表不小：直接编好交回（Json），不在事件循环里过 jsonable_encoder
    return Json({"states": await asyncio.to_thread(side_states, me), "heat": side_heat_map(me)})


@router.post("/api/side/seen")
async def side_seen(body: Seen, me: Who = Depends(who)):
    """前端报上来：这个人此刻正看着这个会话（正在看的那个、页面在前台；换到它、切回页面、它这一轮干完时都报一次）。
    记下时刻，比它早干完的就不算未读。游客不记"""
    t = tabs.get(body.id)
    if not t:
        raise HTTPException(404, "服务器未载入该会话，请重新打开后重试")
    if not users.can_see(me, t.sid):
        raise HTTPException(403, users.hidden_why(me))
    if me.name:
        seen_at.setdefault(me.name, {})[t.sid] = time.time()
        save_seen()
        if err := diskq.error(SEEN_FILE):   # 这次交出去的还没写，报的是上一次写这个文件时的错
            raise HTTPException(500, f"无法记录已读状态：{err}")
    return {"ok": True}


@router.post("/api/side/pin")
async def side_pin(body: Pin, me: Who = Depends(who)):
    """置顶或取消置顶侧边栏里的一个会话，只动 session_pins.json，只读模式也能改。"""
    if not me.name:
        raise HTTPException(403, "请登录后置顶会话")
    old = pins.get(me.name, [])
    mine = [i for i in old if i != body.id]
    pins[me.name] = [body.id, *mine] if body.pinned else mine
    try:
        await saved(diskq.rewrite_wait(PINS_FILE, json.dumps(pins)), "置顶")
    except HTTPException:
        pins[me.name] = old   # 没存上就当没改，免得重启前后不一样；写盘线程排着重试的是没撤回的那份，换成撤回后的
        diskq.rewrite(PINS_FILE, json.dumps(pins))
        raise
    side_touched.add(me.name)   # 别的设备上的侧边栏跟上（side_feed_tick）
    return {"ok": True}


@router.get("/manifest.json")
def manifest(request: Request):
    """装到桌面（PWA）的清单：内容照 static/manifest.json，只是这台设备开了「桌面应用全屏打开」（cookie users.PWA_COOKIE 是 1）时 display 换成 fullscreen。
    这个开关是设备级的（以前跟着账号）：浏览器取清单带着 cookie（index.html 的 crossorigin="use-credentials"），
    前端在本地偏好里写这个 cookie；不让缓存，改了开关下次取就是新的。要写在下面挂静态文件之前，不然被静态文件先接走"""
    data = json.loads((HERE / "static" / "manifest.json").read_text(encoding="utf-8"))
    if request.cookies.get(users.PWA_COOKIE) == "1":
        data["display"] = "fullscreen"
    return JSONResponse(data, media_type="application/manifest+json", headers={"Cache-Control": "no-cache"})


ICON_NAMES = {"icon-192.png", "icon-512.png", "icon-maskable-512.png", "apple-touch-icon.png"}


@router.get("/icons/{name}")
def icon(name: str):
    """网页图标：实例配置写了 icon_theme（instance.py）就发 static/icons/<主题>/ 里换了发色的那套，网址不变，
    index.html、manifest.json 照旧引用 icons/xxx.png；那套里没有这张就发原来的。要写在挂静态文件之前。
    公网入口的这几张不经这里，由公网入口那台机器按端口从各自的目录发"""
    if name not in ICON_NAMES:
        raise HTTPException(404)
    p = HERE / "static" / "icons" / ICON_THEME / name if ICON_THEME else None
    if p and not p.is_file():
        print(f"网页图标：配置的 icon_theme={ICON_THEME} 没有 {name}（重跑 make_icons.py），先发原来的", flush=True)
        p = None
    return FileResponse(p or HERE / "static" / "icons" / name, media_type="image/png")
