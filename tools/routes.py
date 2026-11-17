"""会话里的工具的接口：待办、审稿看板（2026-11 从 server.py 拆出）"""
import asyncio
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from core import calls
from family import subsessions
from tools import todos, review_board
from ledger import users
from ledger.users import Who
from core.files import mtime_size, project_roots, tab_id
from core.push import busy_sid
from core.side import card_of, family_of, side_state_of
from core.tabs import Tab, _add_sp, remember_tags, spend_view, tabs, tags, tid_sid
from core.web import full_only, seen_tab, todo_call, who
from family.routes import sub_title

router = APIRouter()   # server.py 在原来这批接口的位置 include_router，注册顺序和拆之前一样


# ---------- 审稿看板（见 review_board.py）：自动审稿的会话点开的整页面板，只读 ----------

def review_family(tab: Tab, me: Who) -> list[dict]:
    """看板上能切换的工作区（一个会话可以有好几个工作区；底下好几个分身、子会话并行打不同的关，父会话上面要能统筹）：
    这个会话连同它开出的分身、子会话（一层层往下，family_of），看不到的、归档了的不列。开着的用 Session.info 的 reviewWs，
    没开着的从会话记录里认（review_board.transcript_ws，同一个口径）；训练集旁边审过的测试集也列上（人在终端里跑的测试集哪个会话都没记）。
    每项 {sid, id, path, title, fork, depth, running, ws, err, run_as}，自己在最前，没审过工作区的分身、子会话不列；run_as 只在后端用"""
    opened = {t.sid: t for t in list(tabs.values())}
    depth, out = {tab.sid: 0}, []
    for s in family_of(tab.sid):
        if s != tab.sid and (not users.can_see(me, s) or users.is_archived(s)):
            continue
        t = opened.get(s)
        path = t.session.path if t else calls.find(s)
        if path is None:
            continue
        depth[s] = 0 if s == tab.sid else depth.get(subsessions.parent_of(s), 0) + 1
        run_as, err = getattr(path, "run_as", None), None
        try:
            ws = list(t.session.info.get("reviewWs") or []) if t else review_board.transcript_ws(path)
        except OSError as e:
            ws, err = [], f"读不到这个会话的记录：{e}"
        for w in list(ws):
            if (sib := review_board.sibling(w)) and sib not in ws and review_board.has_history(sib, run_as):
                ws.insert(ws.index(w), sib)   # 排在训练集前面：默认打开的还是最近审的那个
        if s != tab.sid and not ws and not err:
            continue
        try:
            title = sub_title(s)
        except OSError:
            title = ""
        out.append({"sid": s, "id": tab_id(path), "path": str(path), "title": title, "fork": subsessions.is_fork(s),
                    "depth": depth[s], "running": busy_sid(s), "ws": ws, "err": err, "run_as": run_as})
    return out


def review_ws(tab: Tab, ws: str, fam: list[dict] | None = None):
    """看哪个工作区 → (路径, 以谁的身份读)。只认这个会话的 review.py 打印过的（reviewWs），给了 fam（review_family）的话
    这一家子审过的也认；不给 ws 就是这个会话最近审的那个，它自己没审过就是这一家子列出的最后一个
    （看板接口先按各工作区最近的动静挑好再传进来）。一个都没有是 (None, None)"""
    known = tab.session.info.get("reviewWs") or []
    own = getattr(tab.session.path, "run_as", None)
    if not ws:
        if known:
            return known[-1], own
        if fam and (every := [(w, f["run_as"]) for f in fam for w in f["ws"]]):
            return every[-1]
        return None, None
    if ws in known:
        return ws, own
    for f in fam or []:
        if ws in f["ws"]:
            return ws, f["run_as"]
    raise HTTPException(400, f"这个会话和它的分身、子会话都没有审过这个工作区：{ws}")


def recent_said(tab: Tab, n: int = 8) -> list[dict]:
    """会话里 AI 最近说的几段话（不算思考、子代理、重复的行），看板上「AI 最近说的话」"""
    out = []
    for it in reversed(tab.session.items):
        if it.get("kind") == "text" and not (it.get("thought") or it.get("sidechain") or it.get("dup")) and (it.get("text") or "").strip():
            out.append({"ts": it.get("ts"), "text": it["text"][:4000]})
            if len(out) >= n:
                break
    return out[::-1]


def review_cost(refs: dict, me: Who) -> dict:
    """审稿看板的「开销」（面板里要呈现它的开销，各个组分和总消耗）：这个工作区花了多少、由哪几块组成。
    审稿调用是 review.py 经 ccrun 发的，审稿历史的每个结果记着那次运行的会话，按审稿模型并成几行；
    打这个工作区的会话（提交记录里的网页会话）是 AI 自己读稿、改稿、分析花的，按整个会话算（里面可能还有别的事，前端写明）。
    重试掉的、没跑完的审稿调用审稿历史里没有，不在这里（它们照样在那个会话底部花费按钮的说明里）。
    花费都是 users.spending 的格式，前端和花费按钮同一个算法换成分；看不到、找不到记录的数一下（missing）"""
    by, total, missing, sess = {}, None, 0, []
    for r in refs.get("runs") or []:
        p = calls.find(r["sid"]) if users.can_see(me, r["sid"]) else None
        if not p:
            missing += 1
            continue
        sp = users.spending(p)
        g = by.setdefault(r["model"] or "其他", {"model": r["model"] or "其他", "n": 0, "sp": None})
        g["n"] += 1
        g["sp"], total = _add_sp(g["sp"], sp), _add_sp(total, sp)
    for sid in refs.get("sessions") or []:
        p = calls.find(sid) if users.can_see(me, sid) else None
        if not p:
            continue
        sp = users.spending(p)
        total = _add_sp(total, sp)
        try:
            title = sub_title(sid)
        except OSError:
            title = ""
        sess.append({"sid": sid, "title": title, **spend_view(sp)})
    return {"models": [{"model": g["model"], "n": g["n"], **spend_view(g["sp"])} for g in by.values()],
            "sessions": sess, "total": spend_view(total) if total is not None else None, "missing": missing}


@router.get("/api/tabs/{tid}/review")
async def review_board_get(tid: str, ws: str = "", me: Who = Depends(who)):
    """看板的全部数据：选中那个工作区的看板（board），这一家子审过的工作区（family）和各自一张总览卡片（summaries，读不到的写 error），
    AI 最近说的话（said，审这个工作区的会话开着才有，saidFrom 是那个会话的编号）"""
    tab = seen_tab(tid, me)
    fam = await asyncio.to_thread(review_family, tab, me)

    def sums() -> dict:
        out = {}
        for f in fam:
            for w in f["ws"]:
                if w not in out:
                    try:
                        out[w] = review_board.summary(w, f["run_as"])
                    except OSError as e:
                        out[w] = {"ws": w, "error": f"读不到这个工作区：{e}"}
        return out
    summaries = await asyncio.to_thread(sums)
    known = tab.session.info.get("reviewWs") or []
    if not ws and not known and summaries:   # 父会话自己没审过：默认看这一家子里最近有动静的那个工作区
        ws = max(summaries, key=lambda w: summaries[w].get("last") or 0)
    path, run_as = review_ws(tab, ws, fam)
    out = {"known": known, "said": [], "board": None,
           "family": [{k: v for k, v in f.items() if k != "run_as"} for f in fam], "summaries": summaries}
    if path:
        # 现在打这个工作区的会话：最近在里面提交过的（总览的 by），都没记着就挑在干活的，再不然是这一家子里排在最后的。
        # 和前端 review-board.js 的 playersOf 同一个口径（卡片记在谁名下）
        by = (summaries.get(path) or {}).get("by") or []
        mine = [f for f in fam if path in f["ws"]]
        owner = max(mine, key=lambda f: (by.index(f["sid"]) if f["sid"] in by else -1, bool(f["running"]), mine.index(f)), default=None)
        if owner and (t := next((x for x in list(tabs.values()) if x.sid == owner["sid"]), None)):
            out["said"], out["saidFrom"] = recent_said(t), owner["sid"]
        try:
            out["board"] = await asyncio.to_thread(review_board.board, path, run_as)
        except OSError as e:
            raise HTTPException(500, f"读不到审稿工作区 {path}：{e}")
        refs = out["board"].pop("_refs", None) or {}
        try:
            out["cost"] = await asyncio.to_thread(review_cost, refs, me)
        except Exception as e:   # 开销算不出来不挡看板，前端在开销那一行写原因
            out["costError"] = f"开销没算出来：{e}"
    return out


@router.get("/api/tabs/{tid}/review/diff")
async def review_board_diff(tid: str, v: str, ws: str = "", me: Who = Depends(who)):
    """某一版和上一版差在哪（看板上点开某一版时取）"""
    tab = seen_tab(tid, me)
    path, run_as = review_ws(tab, ws, await asyncio.to_thread(review_family, tab, me) if ws else None)
    if not path:
        raise HTTPException(400, "这个会话还没有送审过")
    try:
        return await asyncio.to_thread(review_board.version_diff, path, v, run_as)
    except OSError as e:
        raise HTTPException(500, f"读不到这一版：{e}")


@router.get("/api/tabs/{tid}/review/notes")
async def review_board_notes(tid: str, ws: str = "", me: Who = Depends(who)):
    """审稿笔记全文（看板上平时只给末尾，点「看全部」时取）"""
    tab = seen_tab(tid, me)
    path, run_as = review_ws(tab, ws, await asyncio.to_thread(review_family, tab, me) if ws else None)
    if not path:
        raise HTTPException(400, "这个会话还没有送审过")
    try:
        return {"text": await asyncio.to_thread(review_board.notes_full, path, run_as)}
    except OSError as e:
        raise HTTPException(500, f"读不到审稿笔记：{e}")


def todo_tag(user: str, sid: str, group: str):
    """分组名当会话标签（todos.on_take）：认领了有分组的待办、待办换了分组时，给正在做它的会话加上这个标签，原有的不动。
    找不到会话记录、标签已经满了就记一行日志：待办照样认领、改好，标签是顺带的"""
    p = calls.find(sid)
    if not p:
        print(f"待办分组「{group}」没能打到会话 {sid} 上：找不到它的会话记录", flush=True)
        return
    tid = tab_id(p)
    have = tags.get(tid, [])
    if group in have:
        return
    if len(have) >= 20:   # clean_tags 最多留 20 个
        print(f"待办分组「{group}」没能打到会话 {sid} 上：它已经有 20 个标签", flush=True)
        return
    tid_sid[tid] = sid
    remember_tags(tid, have + [group])


todos.on_take = todo_tag


def todo_me(me: Who) -> str:
    if not me.name:
        raise HTTPException(403, "待办只给登录的用户用")
    return me.name


class TodoBody(BaseModel):
    """新建、修改：给了的字段才动（exclude_unset），null 是清掉。重要性、时限、耗时是 {v, src}，网页上点的 src 是 user"""
    title: str | None = None
    group: str | None = None
    parent: str | None = None
    level: int | None = None
    status: str | None = None
    importance: dict | None = None
    deadline: dict | None = None
    effort: dict | None = None
    summary: str | None = None
    body: str | None = None
    dir: str | None = None


def todo_view(me: Who) -> dict:
    """待办页要的全部：分组、每条待办（日志换成算好的会话链接，不整本给）、挂着的会话各自的卡片和此刻的状态点。
    会话卡片和侧边栏「最近」同一种（card_of）；找不到、看不到的写 missing，归档了的写 archived。
    正在做它的会话归档了就放手（记进日志），页面上不再挂在「正在做」底下。
    共用的待办（todos_shared）里另一个实例上的会话这边找不到，写 elsewhere（那个实例的端口），页面上照实写在哪"""
    user = todo_me(me)
    book = todo_call(todos.overview, user)
    marks = {x["sid"]: x.get("at", "") for it in book["items"].values() for v in todos.links(it).values() for x in v}
    cards = {sid: {"sid": sid, "missing": True, "elsewhere": at} for sid, at in marks.items() if at and at != todos.HERE}
    sids = set(marks) - set(cards)
    snap = calls.snapshot(project_roots(me)) if sids else None
    state = side_state_of(me) if sids else None   # 只问挂着的这几个会话
    gone = []
    for sid in sids:
        p = calls.find_in(snap, sid)
        if not p or not users.can_see(me, sid):
            cards[sid] = {"sid": sid, "missing": True}
            continue
        try:
            mtime, size = mtime_size(p, snap)
        except OSError:
            cards[sid] = {"sid": sid, "missing": True}
            continue
        shelved = users.is_archived(sid)
        cards[sid] = {**card_of(p, mtime, size, snap), "sid": sid, "state": state(sid), "archived": shelved}
        if shelved:
            gone.append(sid)
    for sid in gone:
        if any(w["sid"] == sid for it in book["items"].values() for w in it["working"]):
            todo_call(todos.drop_session, user, sid, "会话已归档")
            book = todo_call(todos.overview, user)
    items = [{**{k: v for k, v in it.items() if k != "log"}, "links": todos.links(it)} for it in book["items"].values()]
    # lists：登记的几份清单（在哪、哪份默认、读不出来或格式不对的原因）；pending：网页上攒着、还没写进文件的操作有几条（见 todos.py 开头）
    return {"groups": book["groups"], "items": items, "sessions": cards, "lists": book.get("lists", []), "pending": book.get("pending", 0),
            "max": {"title": todos.MAX_TITLE, "group": todos.MAX_GROUP, "summary": todos.MAX_SUMMARY}}


@router.get("/api/todos")
def todo_list(me: Who = Depends(who)):
    return todo_view(me)


@router.post("/api/todos", dependencies=[Depends(full_only)])
def todo_new(body: TodoBody, me: Who = Depends(who)):
    it = todo_call(todos.add, todo_me(me), body.model_dump(exclude_unset=True))
    return {**{k: v for k, v in it.items() if k != "log"}, "links": todos.links(it)}


@router.put("/api/todos/{tid}", dependencies=[Depends(full_only)])
def todo_edit(tid: str, body: TodoBody, me: Who = Depends(who)):
    it, _ = todo_call(todos.edit, todo_me(me), tid, body.model_dump(exclude_unset=True))
    return {**{k: v for k, v in it.items() if k != "log"}, "links": todos.links(it)}
