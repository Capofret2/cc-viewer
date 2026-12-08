"""会话分组：侧边栏里像文件夹一样的组（README「会话分组」）。

- 和标签是两套、互不相干：标签是会话自己的，谁看到的都一样，用来交叉筛选；分组是每个网页用户自己的整理方式，
  同一个公开会话各人放各人的组，不动别人的。一个会话只在一个组里，没放进组的留在「最近」里。
- 分身、子会话不单独分组：跟着父会话（侧边栏里列得出来的最上面一层，server.side_page 的 root）进同一个组、挂在它下面，
  所以只记父会话在哪个组；挪子会话要挪它的父会话。置顶的照旧排在最上面，不进组（记着的组留着，取消置顶就回到组里）。
  子会话升级成顶层会话（ccsub up）时留在父会话那个组（inherit）；顶层会话拉到别的会话下面时自己记着的组留着，跟着父会话走，升级回来又回到那个组。
- 改动有两个入口：网页上（server 的 /api/side/groups、/api/side/move）和会话里的 ccgroup（personas.handle 的 op=group 转到 handle，
  只在用户明确要求时用，系统提示词 chat.VIEWER_GROUP）。都等写盘线程写进文件才算数（diskq.rewrite_wait），写不进去撤回、说清楚。
  ccgroup 还管给别的会话改名（name，naming.set_for）、改标签（tag，写入走网页改标签那一条 server.tag_session）
  和归档、取消归档（archive、unarchive、ls --archived，走网页归档那一条 server.archive_family），这几样不存在这里。
数据在数据目录的 session_groups.json：{人: {"groups": [{"id", "name", "ts"}], "of": {会话编号: 组 id}}}。
按会话编号记（不按标签页编号）：父子关系按会话编号记，子会话要找父会话的组。归档的、不归自己了的会话照样留在 of 里，列不出来就不显示。
读不出来（不是没有）就整个停用、说清楚，不能当成空的：那样一存就把各人的分组全冲掉。
"""
import copy
import json
import secrets
import threading
import time
import unicodedata
from concurrent.futures import TimeoutError as FutureTimeout

from core import diskq
from core.instance import DATA

FILE = DATA / "session_groups.json"
NAME_WIDTH = 24     # 组名最多多少个半角宽（汉字、全角字符算两个，同 naming.width），侧边栏一行放得下
GROUPS_MAX = 100    # 一个人最多建多少个组
SAVE_WAIT = 15      # 等写盘线程写进去最多多少秒
LS_OUT = 20         # ccgroup ls 默认列多少个没分组的会话
CLIENT = "ccgroup"  # 说给 AI 听时的命令名，server 设成代码目录里客户端的完整路径

# 由 server 设（ccgroup 用，在人设卡接口的线程里调）：
# listing(用户) → 侧边栏里这个人自己的会话，最近更新的在前：[{sid, title, mtime, head}]，head 是它跟着走的那一层（自己或父会话）；
# target(用户, 编号开头, 改名吗) → (会话编号, 名字, 记录的路径)：这个人看得到的会话，改名还要能在网页上往里发话，不成立抛 Bad；
# rename_session(用户, 会话编号, 名字, 强制, 是不是别的会话) → 回给 AI 的话（规矩同 ccname，naming.set_for）；
# tag_session(用户, 会话编号, 路径, 要加的, 要去的) → (原来的标签, 现在的标签)：走网页改标签那一条和它的权限，都不给就是查看；
# target 多一个参数 archived=True 时只认归档的会话（取消归档要找它们）；
# archive_session(用户, [会话编号], 归档吗, 发命令的会话, 用户要求了吗) → 每个点名的会话动到的 [(会话编号, 名字)]，自己在最前：
#   走网页归档那一条（分身、子会话跟着，在跑的拒绝）；不加 --force 只能归档发命令的会话自己开出的、冷了的分身和子会话；
# archived_list(用户, titles=None) → 这个人看得到的归档会话，最近归档的在前：[{sid, title, ts, by}]；
#   titles 是只给前几个取名字（None 全取），取名字慢，只数个数传 0（见 routes.group_archived）
listing = None
target = None
rename_session = None
tag_session = None
archive_session = None
archived_list = None

_lock = threading.Lock()
broken = ""


class Bad(Exception):
    """说给用户或会话里的 AI 听的错：网页那边变成 400，ccgroup 那边打在标准错误上。"""


def _load() -> dict:
    global broken
    try:
        d = json.loads(FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        d = {}
    except (OSError, ValueError) as e:
        broken = f"会话分组的记录 {FILE} 读不出来（{type(e).__name__}: {e}），分组先停用"
        print(broken, flush=True)
        d = {}
    return {u: {"groups": list(v.get("groups") or []), "of": dict(v.get("of") or {})} for u, v in d.items() if isinstance(v, dict)}


_state = _load()


def view(user: str) -> dict:
    """这个人的分组（副本）：{"groups": [{id, name, ts}]，按建的先后，"of": {会话编号: 组 id}}。"""
    with _lock:
        return copy.deepcopy(_state.get(user) or {"groups": [], "of": {}})


def _commit(user: str, change):
    """在这个人的分组上改一笔（change 拿到一份副本、就地改、返回结果），等写进文件；写不进去撤回、抛 Bad。"""
    if broken:
        raise Bad(broken)
    with _lock:
        old = _state.get(user)
        mine = copy.deepcopy(old) if old else {"groups": [], "of": {}}
        out = change(mine)
        _state[user] = mine
        fut = diskq.rewrite_wait(FILE, json.dumps(_state, ensure_ascii=False))
    try:
        fut.result(SAVE_WAIT)
    except (OSError, FutureTimeout) as e:
        with _lock:
            if _state.get(user) is mine:   # 没存上就当没改，免得重启前后不一样；写盘线程排着重试的是没撤回的那份，换成撤回后的
                if old is None:
                    _state.pop(user, None)
                else:
                    _state[user] = old
                diskq.rewrite(FILE, json.dumps(_state, ensure_ascii=False))
        raise Bad(f"分组保存失败：{e or '写盘超时'}") from None
    return out


def _width(s: str) -> int:
    return sum(2 if unicodedata.east_asian_width(c) in "WFA" else 1 for c in s)


def _name(name: str, mine: dict, skip: str = "") -> str:
    name = " ".join(str(name or "").split())
    if not name:
        raise Bad("组名不能是空的")
    if any(unicodedata.category(c).startswith("C") for c in name):
        raise Bad("组名里不能有控制字符")
    if (w := _width(name)) > NAME_WIDTH:
        raise Bad(f"组名「{name}」有 {w / 2:g} 个字宽，最多 {NAME_WIDTH // 2} 个（汉字算一个，字母、数字和半角符号算半个）")
    if any(g["name"] == name and g["id"] != skip for g in mine["groups"]):
        raise Bad(f"已经有叫「{name}」的分组了")
    return name


def _group(mine: dict, gid: str) -> dict:
    for g in mine["groups"]:
        if g["id"] == gid:
            return g
    raise Bad("这个分组已经不在了（可能在别的设备上删掉了），刷新列表再试")


def create(user: str, name: str) -> dict:
    def change(mine):
        if len(mine["groups"]) >= GROUPS_MAX:
            raise Bad(f"分组最多 {GROUPS_MAX} 个")
        g = {"id": secrets.token_hex(4), "name": _name(name, mine), "ts": time.time()}
        mine["groups"].append(g)
        return dict(g)
    return _commit(user, change)


def rename(user: str, gid: str, name: str) -> dict:
    def change(mine):
        g = _group(mine, gid)
        g["name"] = _name(name, mine, skip=gid)
        return dict(g)
    return _commit(user, change)


def remove(user: str, gid: str) -> tuple[str, int]:
    """删掉一个组：组里的会话回到外面（只是不再记着它在这个组里），会话本身不动。返回 (组名, 记着在组里的会话数)。"""
    def change(mine):
        g = _group(mine, gid)
        mine["groups"].remove(g)
        out = [s for s, x in mine["of"].items() if x == gid]
        for s in out:
            del mine["of"][s]
        return g["name"], len(out)
    return _commit(user, change)


def move(user: str, sids: list[str], gid: str | None) -> str | None:
    """把这几个会话放进这个组（gid 是 None 就是移出分组、回到「最近」），返回组名。谁能挪哪个会话由调用的地方核对。"""
    def change(mine):
        name = _group(mine, gid)["name"] if gid else None
        for s in sids:
            if gid:
                mine["of"][s] = gid
            else:
                mine["of"].pop(s, None)
        return name
    return _commit(user, change)


def inherit(child: str, chain: list[str], user: str) -> str:
    """子会话升级成顶层会话（subsessions._up）：不再跟着父会话走了，各人都把它留在父会话所在的组里，不然一升级就从组里掉到「最近」。
    chain 是它一层层往上的父会话，最上面一层在前（侧边栏里跟着走的是最上面的）；自己记过组的（拉进来之前在组里）照旧。
    返回 user 现在把它放在哪个组（组名，没有是空字符串）；写不进去抛 Bad。"""
    if broken:
        raise Bad(broken)
    with _lock:
        who = [u for u, v in _state.items() if child not in v["of"] and any(s in v["of"] for s in chain)]

    def change(mine):
        if child not in mine["of"] and (gid := next((mine["of"][s] for s in chain if s in mine["of"]), None)):
            mine["of"][child] = gid
    for u in who:
        _commit(u, change)
    mine = view(user)
    gid = mine["of"].get(child)
    return next((g["name"] for g in mine["groups"] if g["id"] == gid), "")


def _find(mine: dict, name: str) -> dict | None:
    name = " ".join(str(name or "").split())
    return next((g for g in mine["groups"] if g["name"] == name), None)


# ---------- 会话里的 ccgroup ----------

def _line(s: dict) -> str:
    when = time.strftime("%m-%d %H:%M", time.localtime(s["mtime"]))
    return f"  {s['sid'][:8]}「{s['title'] or '还没有名字'}」{when}"


def handle(req: dict, user: str, sid: str) -> str:
    """ccgroup 的一条命令（personas.serve 在线程里调），返回要打到标准输出上的字；不成立就抛 Bad。user 是会话归属的用户。"""
    if broken:
        raise Bad(broken)
    if listing is None or target is None or rename_session is None:
        raise Bad("这个查看器还不支持会话分组（新代码要等查看器重启后才生效）")
    cmd = req.get("cmd")
    if cmd in ("archive", "unarchive") or req.get("archived"):
        if archive_session is None or archived_list is None:
            raise Bad("这个查看器还不支持归档（新代码要等查看器重启后才生效）")
    if cmd == "ls" and req.get("archived"):
        rows = archived_list(user, None if req.get("all") else LS_OUT)
        if not rows:
            return "没有归档的会话。\n"
        n = len(rows) if req.get("all") else min(len(rows), LS_OUT)
        out = [f"归档的会话共 {len(rows)} 个，最近归档的" + ("在前：" if n == len(rows)
               else f" {n} 个（`{CLIENT} ls --archived --all` 全列）：")]
        for s in rows[:n]:
            when = time.strftime("%m-%d %H:%M", time.localtime(s["ts"])) if s["ts"] else "不知道什么时候"
            out.append(f"  {s['sid'][:8]}「{s['title'] or '还没有名字'}」{s['by'] or '未知用户'} {when} 归档")
        return "\n".join(out) + "\n"
    if cmd in ("archive", "unarchive"):
        on = cmd == "archive"
        ids = [str(x).strip() for x in req.get("ids") or [] if str(x).strip()]
        if not ids:
            raise Bad(f"要写会话编号开头（`{CLIENT} ls`{'' if on else ' --archived'} 或回忆里有）")
        hits = []
        for prefix in ids:
            if len(prefix) < 4:
                raise Bad(f"会话编号开头至少写 4 位：{prefix}")
            hits.append(target(user, prefix, False, archived=not on)[0])
        lines = []
        for done in archive_session(user, list(dict.fromkeys(hits)), on, sid, bool(req.get("force"))):
            if not done:   # 取消归档时这一家子已经在前面跟着父会话一起取消了
                continue
            head, *kids = done
            what = f"{head[0][:8]}「{head[1] or '还没有名字'}」"
            tail = f"，它的分身、子会话{'、'.join(f'「{t or k[:8]}」' for k, t in kids)}跟着一起" if kids else ""
            lines.append(f"{what}{'归档了' if on else '取消了归档'}{tail}。")
        if on:
            lines.append(f"归档的会话谁都打不开、不能发话，要接着用先 `{CLIENT} unarchive <编号开头>`。")
        return "\n".join(lines) + "\n"
    if cmd == "ls":
        mine, rows = view(user), listing(user)
        names = {g["id"]: g["name"] for g in mine["groups"]}
        box: dict[str, list] = {g: [] for g in names}
        out_rows = []
        for s in rows:
            if s["head"] != s["sid"]:
                continue   # 分身、子会话跟着父会话，不单列
            g = mine["of"].get(s["sid"])
            (box[g] if g in box else out_rows).append(s)
        out = []
        for g in mine["groups"]:
            items = box[g["id"]]
            out.append(f"分组「{g['name']}」（{len(items)} 个会话）" + ("" if items else "：空的"))
            out += [_line(s) for s in items]
        if not out:
            out.append("用户还没有分组。")
        n = len(out_rows) if req.get("all") else min(len(out_rows), LS_OUT)
        out.append(f"没分组的会话共 {len(out_rows)} 个" + (f"，最近更新的 {n} 个：" if n else "。")
                   + ("" if n == len(out_rows) else f"（`{CLIENT} ls --all` 全列）"))
        out += [_line(s) for s in out_rows[:n]]
        if archived_list is not None and (k := len(archived_list(user, 0))):
            out.append(f"另有 {k} 个归档的会话不在上面（`{CLIENT} ls --archived` 列出）。")
        return "\n".join(out) + "\n"
    if cmd == "new":
        g = create(user, str(req.get("name") or ""))
        return f"建好了分组「{g['name']}」。\n"
    if cmd == "rename":
        g = _find(view(user), req.get("name"))
        if not g:
            raise Bad(f"没有叫「{req.get('name')}」的分组（`{CLIENT} ls` 看有哪些）")
        new = rename(user, g["id"], str(req.get("to") or ""))
        return f"分组「{g['name']}」改名为「{new['name']}」。\n"
    if cmd == "rm":
        g = _find(view(user), req.get("name"))
        if not g:
            raise Bad(f"没有叫「{req.get('name')}」的分组（`{CLIENT} ls` 看有哪些）")
        name, n = remove(user, g["id"])
        return f"删掉了分组「{name}」，" + (f"组里的会话回到了外面，会话本身没动。\n" if n else "它本来就是空的。\n")
    if cmd in ("mv", "out"):
        ids = [str(x).strip() for x in req.get("ids") or [] if str(x).strip()]
        if not ids:
            raise Bad("要写会话编号开头（`ccgroup ls` 或回忆里有）")
        heads = {s["sid"]: s for s in listing(user)}
        hit = []
        for prefix in ids:
            if len(prefix) < 4:
                raise Bad(f"会话编号开头至少写 4 位：{prefix}")
            s, title, _ = target(user, prefix, False)
            rec = heads.get(s)
            if rec and rec["head"] != s:
                parent = heads.get(rec["head"])
                raise Bad(f"{s[:8]}「{title}」是「{(parent or {}).get('title') or rec['head'][:8]}」（{rec['head'][:8]}）的分身或子会话，"
                          "跟着父会话走，挪父会话就行")
            hit.append((s, title))
        made = ""
        gid = None
        if cmd == "mv":
            name = " ".join(str(req.get("name") or "").split())
            g = _find(view(user), name)
            if not g:
                g = create(user, name)
                made = f"新建了分组「{g['name']}」，"
            gid = g["id"]
        move(user, [s for s, _ in hit], gid)
        who = "、".join(f"「{t or s[:8]}」" for s, t in hit)
        return (f"{made}{who}放进了分组「{g['name']}」" if gid else f"{who}移出了分组，回到「最近」里") + \
            "（分身、子会话跟着一起）。\n"
    if cmd == "name":
        prefix = str(req.get("id") or "").strip()
        if len(prefix) < 4:
            raise Bad("会话编号开头至少写 4 位（`ccgroup ls` 或回忆里有）")
        s, _, _ = target(user, prefix, True)
        return rename_session(user, s, str(req.get("set") or ""), bool(req.get("force")), s != sid)
    if cmd == "tag":
        # 标签是会话自己的、谁看到的都一样（和分组不同）：只动点名的几个，别的照旧，分组不动
        if tag_session is None:
            raise Bad("这个查看器还不支持改标签（新代码要等查看器重启后才生效）")
        prefix = str(req.get("id") or "").strip()
        if len(prefix) < 4:
            raise Bad("会话编号开头至少写 4 位（`ccgroup ls` 或回忆里有）")
        add = list(dict.fromkeys(t for t in (" ".join(str(x).split()) for x in req.get("add") or []) if t))
        drop = list(dict.fromkeys(t for t in (" ".join(str(x).split()) for x in req.get("rm") or []) if t))
        if both := set(add) & set(drop):
            raise Bad("同一个标签不能又加又去：" + "、".join(sorted(both)))
        s, title, path = target(user, prefix, False)
        before, after = tag_session(user, s, path, add, drop)
        name = f"{s[:8]}「{title or '还没有名字'}」"
        now = "、".join(after) if after else "没有标签"
        if not add and not drop:
            return f"{name}的标签：{now}\n"
        notes = [f"加了 {'、'.join(t for t in add if t not in before)}" if any(t not in before for t in add) else "",
                 f"去掉了 {'、'.join(t for t in drop if t in before)}" if any(t in before for t in drop) else "",
                 f"{'、'.join(t for t in add if t in before)} 本来就有" if any(t in before for t in add) else "",
                 f"{'、'.join(t for t in drop if t not in before)} 本来就没有" if any(t not in before for t in drop) else ""]
        return f"{name}现在的标签：{now}（{'，'.join(n for n in notes if n)}）。\n"
    raise Bad(f"不认识的操作 {cmd}")
