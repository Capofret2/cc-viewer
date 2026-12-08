"""网页接口共用的：认人 who、只读拦截、按编号取会话并查看得到、付得起、几个域都用的小检查（2026-11 从 server.py 拆出）。
只给 server.py 和各域的 routes.py 用，core 的库模块不 import 它"""
import json
import time
from fastapi import HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from convo import personas
from tools import todos, workflows
from ledger import users, reserve
from accounts import agy_pool
from core.instance import WEB_ENTRIES, base_account, web_account, API, account_family, admins_only
from ledger.users import Who
from core.quota import quota
from core.runtime import config
from core.tabs import Tab, tabs


class Json(JSONResponse):
    """大回包用：和接口直接交回字典时 FastAPI 给的逐字节一样（先 jsonable_encoder 再 JSONResponse），只是不先整个过一遍 jsonable_encoder。
    它是纯 Python 一层层递归，比 json.dumps 慢五到十几倍，还在事件循环里跑：全部会话几千张卡片要上百毫秒，这段时间别的请求都得等。
    json 不认的（Path、集合、数据类等）照旧交给 jsonable_encoder 转，转出来的一样。接口里的字典不要用 _sa 开头的键：
    jsonable_encoder 会把它们丢掉（防 SQLAlchemy 的），这里不丢"""
    def render(self, content) -> bytes:
        return json.dumps(content, ensure_ascii=False, allow_nan=False, indent=None, separators=(",", ":"),
                          default=jsonable_encoder).encode("utf-8")


def full_only():
    """只读模式下，凡是要用到 Claude SDK 的接口一律拒绝：发话、打断、新建会话、会话信息、切模型和权限。"""
    if config.readonly:
        raise HTTPException(403, "只读模式下无法与 Claude 对话")


def get_tab(tid) -> Tab:
    if tid not in tabs:
        raise HTTPException(404, "标签页不存在")
    tab = tabs[tid]
    tab.seen = time.monotonic()
    return tab


def who(request: Request) -> Who:
    """这次请求是谁：单用户实例一律是主人；多用户实例按登录 cookie 认，认不出就是游客。"""
    return users.identify(request.cookies.get(users.COOKIE))


def check_see(me: Who, sid: str):
    if not users.can_see(me, sid):
        raise HTTPException(403, users.hidden_why(me))


def check_alive(sid: str):
    """归档的会话（users.archived）谁都打不开、用不了，要先取消归档。410 让前端认得出是归档了，不是文件不在。"""
    if users.is_archived(sid):
        raise HTTPException(410, users.archived_why(sid))


def seen_tab(tid, me: Who) -> Tab:
    """按编号拿会话，并确认这个人看得到它、它没归档。凡是按会话编号读写的接口都走这里。"""
    tab = get_tab(tid)
    check_see(me, tab.sid)
    check_alive(tab.sid)
    return tab


def used_tab(tid, me: Who) -> Tab:
    """要往会话里发话、驱动它的接口走这里：先得看得到，公开会话还得是它的主人（见 users.use_why）。"""
    tab = seen_tab(tid, me)
    if workflows.is_run(tab.sid):
        raise HTTPException(403, "工作流记录只读，请通过工作流接口操作任务")
    if why := users.use_why(me, tab.sid):
        raise HTTPException(403, why)
    return tab


def hidden_from(me: Who, account: str) -> bool:
    """这个号对这个人藏起来：查看器账号专属的号（instance.admins_only），别人的号清单、额度、自动挑号里都没有它。
    指名要用时由 users.paid_block 拦下（发话、新建会话都经 check_paid）。"""
    return admins_only(account) and not me.admin


def check_paid(me: Who, sid: str | None, account: str):
    """游客、无主会话、余额透支不能用限量号；余额透支但在这个号上还有预定的蓝，用蓝不扣钱，放行（用完由预测拦截停下）。"""
    account = base_account(account)
    def blue_on(payer):
        now = time.time()
        if agy_pool.native(account):   # 反重力号按池预定：哪个池里还有蓝都放行，用的模型归哪个池由预测拦截再管
            return any(reserve.blue_left(payer, k, agy_pool.snap(k, now), now) > 0
                       for k in (agy_pool.key(account, p) for p in agy_pool.POOLS))
        return reserve.blue_left(payer, account, quota(limit=0)["accounts"].get(account) or {}, now) > 0
    if why := users.paid_block(me, sid, account, blue_on):
        raise HTTPException(403, why)


def plain_sub(account: str) -> bool:
    """共用的 Claude 订阅号（ccNN 这类，连同它的API回环入口）：不是 GPT 号，也不是按 token 付费的 API 号、中转站。
    个人默认账号只有号主能固定成这种号（set_settings），前端设置页的下拉同一个规矩"""
    b = base_account(account)
    return account_family(b) == "claude" and b not in API


def check_web_account(account: str):
    if account in WEB_ENTRIES:
        raise HTTPException(400, f"{account} 原生入口已隐藏，请选择 {web_account(account)}")


ACG_SPENT_FEN = 50   # 累计花掉超过 5 毛的人，二次元没切过就开着


def used_features(name: str) -> dict:
    """这个人用过哪几样（users.features 没切过的开关按它定）：能选共用环境（users.uses_shared：名下有共用环境的会话，
    或者查看器账号给他打开了）、用过人设卡或者累计花掉超过 ACG_SPENT_FEN 分（二次元）。没用过共用环境的只用独立环境，没建好的页面上自动建（js/sessions.js）。
    自己在设置里切过二次元的照他切的，花得再多也不改（users.features）。"""
    with users._lock:
        mine = [(sid, r) for sid, r in users.owners.items() if r.get("owner") == name]
    return {"shared": users.uses_shared(name),
            "persona": personas.used_by(name, [sid for sid, _ in mine])
                       or users.cached_spent(name) * reserve.FEN > ACG_SPENT_FEN}


def my_features(me: Who) -> dict | None:
    return users.features(me, lambda: used_features(me.name))


# ---------- 待办（清单入口，见 todos.py）：侧边栏「待办」页列出登记的清单文件、快速新建、改几样（攒成操作，AI 下次读清单时写进文件）、勾选几条发到新会话 ----------

def todo_call(fn, *args, **kw):
    try:
        return fn(*args, **kw)
    except todos.Bad as e:
        raise HTTPException(400, str(e))
