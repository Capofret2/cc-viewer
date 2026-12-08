"""网页的用户：注册登录、会话的主人和可见范围、额度账本。

共用环境保留原来的运行方式；可选的独立环境以不同 Linux uid 运行，私有文件由系统权限隔离。
独立会话的环境编号保存在查看器自己的主人登记中，只供本人使用，不随网页分享或转移主人改变运行身份。

两种实例（instance.py 的 MULTI）：
- 单用户（没写多用户配置的实例，比如测试实例）：没有注册登录，谁打开都是主人，主人就是查看器账号；没记主人的会话也算主人的。
- 多用户：网页上能注册、登录，不登录就是游客。查看器账号是 instance.json 里 admins 列出的用户名。
  配了 terminal_owner 的实例，终端里建的会话也算那个用户的、只有他看得到（instance.TERMINAL_OWNER），游客什么会话都看不到。

会话按会话编号（.jsonl 的文件名，子代理记录算它所属的会话）记主人，不按路径：同一个文件经不同的软链接打开，
路径不一样、编号一样，按路径记会被绕过去。
- 登录后在网页上新建的会话记下主人，默认只有主人自己看得到；可见范围是 "public"，或者一串用户名（主人自己总看得到）。
- 没记主人的（终端里建的、以前的、游客建的）是无主会话，谁都能看能用。
- 看得到就能用（发话、改名、换号……）；改可见范围只有主人和查看器账号，改主人只有查看器账号。

额度：单位和界面上的点数一样，1 点 = 5 小时额度的 1%。余额 = 查看器账号发的（grants.jsonl，可以是负数；额度计划 grant_plans.json 里已经到期的各期也算，见 plan_grants）加上号主收入（earnings）
减去名下会话在限量号上花的：token 数从会话记录里取（calls.py），哪个号发的查 api_calls.jsonl，按 rates.py 换算。
查不到是哪个号发的调用，只要是开始记调用以后的，一律按限量号算。
花费按会话现在的主人算：会话转给别人，以前花的也跟着过去。没有单价的模型不计费，单独数出来，界面上要说。
游客和无主会话不能用限量号：花掉的额度没有人可记。

文件都在实例的数据目录里，写的时候先写临时文件再整体换掉，写到一半出错旧文件也不坏。
读的时候文件不在就是还没有；在却读不了、格式不对，就报错停下，不能当成空的（比如用户表读坏了当成没人，别人就能抢注同名）。
"""
import atexit
import contextlib
from ledger import platform_costs
import copy
import hashlib
import hmac
import itertools
import json
import math
import os
import re
import secrets
import threading
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

from fastapi import HTTPException

from core import api_calls   # 每次调用是哪个号发的
from ledger import api_usage   # 外部API的可信用量，网页回环仍按CLI记录收费
from ledger import voice_usage   # 语音识别按时长的花费（DeepSeek），不在会话里
from core import calls       # 每次调用的 token 数（和气泡、拟合同一份）
from core import rates       # 点数单价
from ledger import reserve     # 预定额度：付预定的钱、预定付掉的调用（见 ledger）
from accounts import agy_pool  # 反重力号的调用按模型归到额度池，号主折扣按池查（_charge_rows、me_info）
from ledger import spentdisk   # 拆分结果存盘：重启后第一次算账直接读回预写好的合计（_total、earnings）
from core import instance
from private import isolation   # 独立环境；can_see 全部会话一次要问几千次，不在函数里 import
from core.instance import ADMINS, CALL, DATA, MULTI, OWNERS, PAID, PAID_SINCE, PROMO, TERMINAL_OWNER
from core.instance import PRICE_STEPS, price_step   # 按时间生效的调价：进账本的那份乘倍数（_charge_rows），/api/me 交给前端

USERS_FILE = DATA / "users.json"            # 用户名 → {salt, hash, ts, defaultAccount, features, vibrate, sharedEnv, avatar, overdraft}；newUser 是以前注册时打的标记，
                                            # simpleUi 是经典模式弃用以前存的界面选择，bottomTabs 和 features 里的 tags 是已经删掉的两个开关存的，都不再用
LOGINS_FILE = DATA / "logins.json"          # 登录凭据的散列 → {user, exp}；cookie 里是凭据本身
GRANTS_FILE = DATA / "grants.jsonl"         # 发额度：一笔一行 {ts, user, amount, note, by}
PLANS_FILE = DATA / "grant_plans.json"      # 额度计划：计划编号 → {user, total, parts, days, start, note, by, ts, revoked?: {ts, by}, stopped?: {ts, by}}（见 grant_plan、stop_plan）
OWNERS_FILE = DATA / "session_owners.json"  # 会话编号 → {owner, visible, ts}
RESERVE_CLOSED_FILE = DATA / "reserve_closed.json"   # 号主关了别人预定的号 → {by, ts}（见 set_reserve_open）
# cookie 只认主机不认端口，两个实例经同一个地址访问时会互相看到，名字里带上数据目录区分开。
# 配置里写了名字就用它：数据目录搬了家，名字不能跟着变，不然已有的登录全都失效（见 instance.py 的 cookie）
COOKIE = instance.COOKIE or "ccv_" + hashlib.sha1(str(DATA).encode()).hexdigest()[:8]
# 「桌面应用全屏打开」（设备级）：记在这台设备的浏览器里，浏览器取桌面应用清单只带 cookie，
# 所以由前端写这个 cookie（值是 1），server 的 /manifest.json 看它。名字跟着登录 cookie，两个实例分开
PWA_COOKIE = COOKIE + "_pwafull"
LOGIN_DAYS = 30
PUBLIC = "public"
GUEST_NAME = "游客"

_lock = threading.RLock()   # 接口在线程池里跑，几个请求可能同时改同一份表


def _load(path: Path, default):
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return default


_owners_ver = 0   # 会话登记（owners）整份写回过几次：改登记（主人、可见范围、独立环境）一律经 _save 写回，按人缓存的账本按它作废（_led_basis）


def _save(path: Path, data):
    """整份写回。只给查看器自己读写（0600）：数据目录可能就是代码目录，别的系统用户（比如 RUN_AS 下的 Claude）读得到，
    用户表里有密码散列，拿去慢慢试就能试出密码。"""
    global _owners_ver
    if path == OWNERS_FILE:
        _owners_ver += 1   # 改完内存里的登记才来写，先加：在这之前按旧版本记下的账（可能已经用了新登记）一律作废
        _owners_later()    # 会话登记攒一会儿合并写，见 _owners_later
        return
    _write(path, json.dumps(data, ensure_ascii=False, indent=1))


def _write(path: Path, text: str):
    """先写临时文件再换上去：写到一半被打断，原文件还是完整的（_load 读到半截的 json 会让整个实例起不来）。"""
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
            f.write(text)
        os.chmod(tmp, 0o600)   # 上次写到一半留下的临时文件可能是别的权限
        tmp.replace(path)
    except OSError as e:
        raise HTTPException(500, f"无法写入 {path.name}：{e}")


# 会话登记（session_owners.json）合并写。工作流一批批建会话，每建一个都要登记主人、再补工作流标记，
# 原来每次都把整张表（会话多时几万条、几 MB）带缩进整份写回：带缩进的 json 走纯 Python 编码，
# 每分钟建二十多个会话时这一项能占主进程两成多，页面刷新要排十来秒。
# 现在内存里的 owners 才是准的（改了当场生效，_owners_ver 当场就加），文件只是存一份：改完排一次写，
# OWNERS_DELAY 秒内再改的并进同一次，不缩进（走 C 写的编码器）。写不进去在服务输出里说、隔 OWNERS_RETRY 秒再试；
# 关服务时 flush_owners 写完（server 的 shutdown，atexit 兜底）。
# 代价：进程被强杀时，最后不到 OWNERS_DELAY 秒里的登记没落盘，重启后那几个会话变回无主。
OWNERS_DELAY = 0.5
OWNERS_RETRY = 5.0
_owners_cv = threading.Condition()
_owners_due: float | None = None   # 排着的那次什么时候写（monotonic）；None 是没排着
_owners_gen = 0      # 登记改过几次（_owners_later 时加，都在 _lock 里）
_owners_saved = 0    # 文件里存的是第几次改完的样子
_owners_wlock = threading.Lock()   # 写盘一次只一个（后台线程和 flush_owners）：取全文和写都在里面，后写的一定是更新的
_owners_thread: threading.Thread | None = None
_owners_err: str | None = None


def _owners_later():
    global _owners_due, _owners_gen, _owners_thread
    with _owners_cv:
        _owners_gen += 1
        if _owners_due is None:
            _owners_due = time.monotonic() + OWNERS_DELAY
        if _owners_thread is None:
            _owners_thread = threading.Thread(target=_owners_run, name="登记存盘", daemon=True)
            _owners_thread.start()
        _owners_cv.notify_all()


def _owners_run():
    global _owners_due
    while True:
        with _owners_cv:
            while _owners_due is None or _owners_due > time.monotonic():
                _owners_cv.wait(None if _owners_due is None else _owners_due - time.monotonic())
            _owners_due = None
        if not _owners_write():
            with _owners_cv:
                if _owners_due is None:
                    _owners_due = time.monotonic() + OWNERS_RETRY


def _owners_write() -> bool:
    """把此刻的登记整份写下去（没有新改动就不写）；写进去了或者本来就不用写是 True。"""
    global _owners_saved, _owners_err
    with _owners_wlock:
        with _lock:
            gen = _owners_gen
            if gen == _owners_saved:
                return True
            text = json.dumps(owners, ensure_ascii=False)
        try:
            _write(OWNERS_FILE, text)
        except HTTPException as e:
            if _owners_err != e.detail:
                print(f"会话登记存盘失败（{e.detail}），{OWNERS_RETRY:g} 秒后再试，内存里的照旧是准的", flush=True)
            _owners_err = e.detail
            return False
        _owners_saved = gen
        if _owners_err is not None:
            print("会话登记又写得进去了", flush=True)
            _owners_err = None
        return True


def flush_owners() -> bool:
    """排着的登记马上写完（关服务时调）；写不进去返回 False（原因已经在服务输出里）。"""
    return _owners_write()


atexit.register(flush_owners)


def _load_lines(path: Path) -> list[dict]:
    try:
        lines = path.read_text().splitlines()
    except FileNotFoundError:
        return []
    return [json.loads(x) for x in lines if x.strip()]


users: dict[str, dict] = _load(USERS_FILE, {})
# 「自动切号」开关已取消（顶层会话始终自动切号，所有人一致，accounts.routes.may_switch）：
# 以前存下的 autoSwitch（关）一律不认，读进来就丢掉，下次存盘时文件里跟着没了
for _u in users.values():
    _u.pop("autoSwitch", None)
logins: dict[str, dict] = _load(LOGINS_FILE, {})
grants: list[dict] = _load_lines(GRANTS_FILE)
plans: dict[str, dict] = _load(PLANS_FILE, {})
owners: dict[str, dict] = _load(OWNERS_FILE, {})
reserve_closed: dict[str, dict] = _load(RESERVE_CLOSED_FILE, {})


@dataclass(frozen=True)
class Who:
    """这次请求是谁。name 为 None 是游客；stale 是带了 cookie 却认不出来的原因（过期了、被退出了），界面上要说出来。"""
    name: str | None
    admin: bool = False
    stale: str = ""


GUEST = Who(None)
MASTER = Who(CALL, True)   # 单用户实例里，谁打开都是同一个人
NOBODY = MASTER if not MULTI else GUEST   # 不知道是谁的时候按谁算（比如标签刚打开、还没人发话时先显示的号）


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _hash(password: str, salt: bytes) -> str:
    return hashlib.scrypt(password.encode(), salt=salt, n=2 ** 14, r=8, p=1, dklen=32).hex()


def identify(token: str | None) -> Who:
    """按 cookie 认人。登录 30 天有效，用过就顺延（一天最多写一次文件）。"""
    if not MULTI:
        return MASTER
    if not token:
        return GUEST
    now = time.time()
    with _lock:
        rec = logins.get(_digest(token))
        if not rec:
            return Who(None, stale="这台设备上的登录已经失效（退出过，或者在别处改过密码），现在是游客")
        if rec["exp"] < now:
            return Who(None, stale=f"登录过期了（{LOGIN_DAYS} 天没用），现在是游客")
        if rec["user"] not in users:
            return Who(None, stale=f"用户「{rec['user']}」已经不在了，现在是游客")
        if rec["exp"] - now < (LOGIN_DAYS - 1) * 86400:
            rec["exp"] = now + LOGIN_DAYS * 86400
            _save(LOGINS_FILE, logins)
        return Who(rec["user"], rec["user"] in ADMINS)


def _check_name(name: str) -> str:
    name = name.strip()
    if not 1 <= len(name) <= 20:
        raise HTTPException(400, "用户名须为 1 到 20 个字")
    if re.search(r"[\x00-\x1f\x7f,/\\]", name):
        raise HTTPException(400, "用户名不能包含逗号、斜杠或控制字符")
    if name in (GUEST_NAME, CALL) and name not in ADMINS:
        raise HTTPException(400, f"「{name}」为界面保留称呼，请使用其他用户名")
    return name


def display_of(name: str | None) -> str | None:
    """界面上显示的名字：本人改过就是改的那个（users.json 的 display），没改过就是注册名。注册名照旧是主键，别处一律存它、比它"""
    return (users.get(name) or {}).get("display") or name if name else name


def display_map() -> dict[str, str]:
    """改过名字的人：注册名 → 显示的名字，交给前端（/api/me 的 names），前端画名字时查它"""
    with _lock:
        return {n: u["display"] for n, u in users.items() if u.get("display")}


def _name_owner(name: str, but: str | None = None) -> str | None:
    """这个名字已经被谁占着（注册名或改过的名字，不分大小写，免得 Ykx、ykx 认不出谁是谁），but 是自己、不算占用"""
    key = name.casefold()
    for n, u in users.items():
        if n != but and (n.casefold() == key or (u.get("display") or "").casefold() == key):
            return n
    return None


def set_display(who: Who, name: str | None, display: str) -> str:
    """改名：只改界面上显示的名字，注册名照旧是主键、登录照样能用它；改的名字也能用来登录（见 login）。
    本人改自己的，查看器账号能替别人改（name 是注册名，不给就是自己）。填空或填回注册名就是恢复。返回改好以后显示的名字"""
    _need_multi()
    if not who.name:
        raise HTTPException(401, "请先登录再改名")
    name = name or who.name
    if name != who.name:
        need_admin(who)
    display = _check_name(display) if display.strip() else name
    with _lock:
        if name not in users:
            raise HTTPException(404, f"用户「{name}」不存在")
        if _name_owner(display, name) is not None:
            raise HTTPException(409, f"名字「{display}」已被占用")
        if display == name:
            users[name].pop("display", None)
        else:
            users[name]["display"] = display
        _save(USERS_FILE, users)
    return display


def _check_password(password: str):
    if len(password) < 4:
        raise HTTPException(400, "密码至少 4 位")


def _issue(name: str) -> str:
    """发一张新的登录凭据，cookie 里放它本身，文件里只记散列。顺手清掉过期的。"""
    token, now = secrets.token_urlsafe(32), time.time()
    for k in [k for k, v in logins.items() if v["exp"] < now]:
        del logins[k]
    logins[_digest(token)] = {"user": name, "exp": now + LOGIN_DAYS * 86400}
    _save(LOGINS_FILE, logins)
    return token


def _need_multi():
    if not MULTI:
        raise HTTPException(400, f"当前为单用户实例，仅供{CALL}使用，无需注册或登录")


def register(name: str, password: str) -> str:
    _need_multi()
    name = _check_name(name)
    _check_password(password)
    with _lock:
        # 注册名之间照旧只查一模一样的（以前就是这样，已有的人不受影响）；和别人改过的名字不分大小写也不能撞，不然登录时认不出是谁
        if name in users or any((u.get("display") or "").casefold() == name.casefold() for u in users.values()):
            raise HTTPException(409, f"用户名「{name}」已被占用")
        salt = secrets.token_bytes(16)
        # 独立环境要弃用了：新注册的人照存的来用共用环境（sharedEnv，查看器账号在用户管理里照样能改），
        # 不再按「没用过共用环境」算成只用独立环境的人；以前注册的那几位不动，还按 uses_shared 算
        users[name] = {"salt": salt.hex(), "hash": _hash(password, salt), "ts": time.time(), "sharedEnv": True}
        _save(USERS_FILE, users)
        return _issue(name)


def shared_users() -> set[str]:
    """名下有共用环境会话（会话登记里没记独立环境）的人，扫一遍会话登记。"""
    with _lock:
        return {r["owner"] for r in owners.values() if r.get("owner") and not r.get("environment")}


def uses_shared(name: str | None, shared: set[str] | None = None) -> bool:
    """这个人的新会话能不能选共用环境（不按注册时的「新用户」标记一刀切成新老用户）：
    查看器账号在用户管理里改过的照存的来（sharedEnv）；没改过的按用没用过：名下有共用环境的会话就能选，
    没有就只用自己的独立环境（没建好的页面上自动建，见 js/sessions.js）。
    用户自己在设置里切的「共用环境」开关（features.shared）不算在这里：它只管新会话页上放不放这一项；
    算进来的话，关掉以后这个人就成了只用独立环境的人，设置里的开关跟着没了，再也打不开。
    shared 是 shared_users() 的结果，一次查好几个人时传进来，不用每人扫一遍。"""
    u = users.get(name, {}) if name else {}
    if "sharedEnv" in u:
        return bool(u["sharedEnv"])
    return name in (shared if shared is not None else shared_users())


def is_new(name: str | None, shared: set[str] | None = None) -> bool:
    """只用独立环境的人（接口里沿用 newUser 这个名字）：界面上只有这一种环境、不提共用环境，没建好的自动建，
    会话列表默认只列自己的（别人的收起来，只改显示，见 js/sessions.js）。就是 uses_shared 的反面：没用过共用环境、
    查看器账号也没给他打开的人。新注册的不是（注册时存了 sharedEnv）。游客和单用户实例都不是。"""
    return bool(MULTI and name and name in users and not uses_shared(name, shared))


def set_new(who: Who, name: str, on: bool):
    """查看器账号在用户管理里改某人只用独立环境（on）还是也能选共用环境，存成 sharedEnv。
    和他自己在设置里切的「共用环境」开关（features.shared）分开存，不动他自己的选择。"""
    _need_multi()
    need_admin(who)
    with _lock:
        if name not in users:
            raise HTTPException(404, f"用户「{name}」不存在")
        users[name].pop("newUser", None)   # 以前注册时打的标记，不再用
        users[name]["sharedEnv"] = not on
        _save(USERS_FILE, users)


def _verify(name: str, password: str) -> bool:
    u = users.get(name)
    return bool(u) and hmac.compare_digest(_hash(password, bytes.fromhex(u["salt"])), u["hash"])


# 反向代理外层的密码框同时支持查看器自己的网页账号：外层 nginx 先比对共用口令，不匹配时转来这里（ledger/routes.py 的 outer_gate）。
# 浏览器过了密码框以后每个请求都带着账号密码，nginx 每个请求都要问；scrypt 一次几十毫秒，所以按「账号密码」的摘要记住结果，
# 连同当时那人的密码哈希一起记：改了密码哈希就变了，记的作废重算。对不上的也记一分钟：输错时浏览器在路上的几个请求会一起带着错密码来
_OUTER_OK_S, _OUTER_BAD_S, _OUTER_MAX = 600, 60, 2000
_outer_seen: dict[str, tuple[bool, str | None, float]] = {}


def outer_ok(name: str, password: str) -> bool:
    name = name.strip()
    key = hashlib.sha256(f"{name}\0{password}".encode()).hexdigest()
    now = time.time()
    with _lock:
        # 注册名找不到再按改过的名字找（不分大小写）；空名字不找，也只比改过名字的人：
        # 不然空名字会对上第一个没改过名字的人（他的 display 是空的），拿空密码去算他的哈希
        if name and name not in users:
            name = next((n for n, u in users.items() if u.get("display") and u["display"].casefold() == name.casefold()), name)
        cur = (users.get(name) or {}).get("hash")
        hit = _outer_seen.get(key)
        if hit and hit[1] == cur and hit[2] > now:
            return hit[0]
        ok = _verify(name, password)
        if len(_outer_seen) >= _OUTER_MAX:
            _outer_seen.clear()
        _outer_seen[key] = (ok, cur, now + (_OUTER_OK_S if ok else _OUTER_BAD_S))
        return ok


def login(name: str, password: str) -> str:
    _need_multi()
    name = name.strip()
    with _lock:
        if name not in users:   # 注册名找不到再按改过的名字找（不分大小写；改名时查过重，最多一个人）
            name = next((n for n, u in users.items() if (u.get("display") or "").casefold() == name.casefold()), name)
        if not _verify(name, password):
            raise HTTPException(401, "用户名或密码错误")
        return _issue(name)


def logout(token: str | None):
    if token:
        with _lock:
            if logins.pop(_digest(token), None):
                _save(LOGINS_FILE, logins)


def _set_password(name: str, password: str):
    """换密码，并让这个人在所有设备上的登录都失效（改密码的这台由调用方重新发一张）。"""
    _check_password(password)
    salt = secrets.token_bytes(16)
    users[name].update(salt=salt.hex(), hash=_hash(password, salt))
    _save(USERS_FILE, users)
    for k in [k for k, v in logins.items() if v["user"] == name]:
        del logins[k]
    _save(LOGINS_FILE, logins)


def change_password(who: Who, old: str, new: str) -> str:
    _need_multi()
    if not who.name:
        raise HTTPException(401, "请先登录再修改密码")
    with _lock:
        if not _verify(who.name, old):
            raise HTTPException(401, "原密码错误")
        _set_password(who.name, new)
        return _issue(who.name)


def need_admin(who: Who):
    if not who.admin:
        raise HTTPException(403, "仅查看器账号可执行此操作")


def reset_password(who: Who, name: str, password: str):
    """查看器账号给忘了密码的人重设一个。"""
    _need_multi()
    need_admin(who)
    with _lock:
        if name not in users:
            raise HTTPException(404, f"用户「{name}」不存在")
        _set_password(name, password)


def names() -> list[str]:
    """全部用户名（选可见范围时用），按注册先后。单用户实例只有那一个人。"""
    if not MULTI:
        return [CALL]
    return sorted(users, key=lambda n: users[n]["ts"])


def user_default(who: Who) -> str | None:
    """这个人自己设的新会话默认账号，登录了没设就是 auto；
    游客和单用户实例没有，用全局设置（多用户实例里全局设置因此只管游客）。"""
    if not (MULTI and who.name):
        return None
    return users.get(who.name, {}).get("defaultAccount") or "auto"


def set_user_default(who: Who, account: str | None):
    if not (MULTI and who.name):
        raise HTTPException(400, "请登录后设置个人默认账号")
    with _lock:
        if account:
            users[who.name]["defaultAccount"] = account
        else:
            users[who.name].pop("defaultAccount", None)
        _save(USERS_FILE, users)


def fresh_tab(who: Who) -> dict | None:
    """这个人上次在新会话标签页上发第一句话时选的运行环境、工作区、标签，下次开新会话标签页照着填。
    游客和单用户实例没有，前端记在浏览器里。"""
    return users.get(who.name, {}).get("freshTab") if MULTI and who.name else None


def remember_fresh_tab(who: Who, environment: str, cwd: str, tags: list[str]):
    if not (MULTI and who.name):
        return
    with _lock:
        if who.name in users:
            users[who.name]["freshTab"] = {"environment": environment, "cwd": cwd, "tags": list(tags)}
            _save(USERS_FILE, users)


def show_tests(who: Who) -> bool | None:
    """这个人在全部会话、最近会话里要不要看到测试工作区的会话（server.is_test_cwd），没选过是不看。
    游客和单用户实例是 None，前端记在浏览器里。"""
    if not (MULTI and who.name):
        return None
    return bool(users.get(who.name, {}).get("showTests"))


def set_show_tests(who: Who, on: bool):
    if not (MULTI and who.name):
        raise HTTPException(400, "请登录后保存此设置")
    with _lock:
        if who.name not in users:
            raise HTTPException(404, f"用户 {who.name} 不存在")
        if on:
            users[who.name]["showTests"] = True
        else:
            users[who.name].pop("showTests", None)
        _save(USERS_FILE, users)


def aws_rewrite_ask(who: Who) -> bool:
    """aws 会话（Amazon Quick 的号）要整段重写时，先弹框问这个人（convo.routes.answer_rewrite），还是直接替他确认、接着发（convo.routes.rewrite_tick）。
    默认问，在设置里关了才记成 False；游客和单用户实例没处关，一律问。"""
    return not (MULTI and who.name) or users.get(who.name, {}).get("awsRewriteAsk", True) is not False


def set_aws_rewrite_ask(who: Who, on: bool):
    if not (MULTI and who.name):
        raise HTTPException(400, "请登录后保存此设置")
    with _lock:
        if who.name not in users:
            raise HTTPException(404, f"用户 {who.name} 不存在")
        if on:
            users[who.name].pop("awsRewriteAsk", None)
        else:
            users[who.name]["awsRewriteAsk"] = False
        _save(USERS_FILE, users)


def vibrate(who: Who) -> bool | None:
    """手机上的振动反馈（前端 util.js 的 buzz：点按钮、侧边栏和会话区滑到位、语音输入）。默认开着，在设置里关了才记成 False；
    游客和单用户实例是 None，没处关，照样振。"""
    if not (MULTI and who.name):
        return None
    return users.get(who.name, {}).get("vibrate", True) is not False


def set_vibrate(who: Who, on: bool):
    if not (MULTI and who.name):
        raise HTTPException(400, "请登录后保存此设置")
    with _lock:
        if who.name not in users:
            raise HTTPException(404, f"用户 {who.name} 不存在")
        if on:
            users[who.name].pop("vibrate", None)
        else:
            users[who.name]["vibrate"] = False
        _save(USERS_FILE, users)


# 头像：页面先在浏览器里裁成 256×256、压成 WebP 再传（js/avatar.js），这里只认文件头是 PNG、JPEG、WebP 的，
# 超过 AVATAR_MAX 就拒收（绕过页面直接调接口也传不了大文件）。文件按用户名的散列和内容的散列起名放在 avatars/ 下（用户名里可能有空格、
# 汉字、@ 这些），users.json 里记 {"v": 内容散列, "type": 类型}；换了内容散列就变，页面按它取（/api/avatar?v=），浏览器能放心长缓存。
# 恢复成文字头像只去掉记录，旧文件不删（什么都不删）。现在只有本人看得到自己的头像
AVATAR_DIR = DATA / "avatars"
AVATAR_MAX = 256 * 1024


def _avatar_type(data: bytes) -> str | None:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def avatar(who: Who) -> str | None:
    """头像的版本（内容散列），没传过是空字符串；游客和单用户实例是 None（没有头像这一项）"""
    if not (MULTI and who.name):
        return None
    return (users.get(who.name, {}).get("avatar") or {}).get("v", "")


def _avatar_path(name: str, v: str) -> Path:
    return AVATAR_DIR / f"{hashlib.sha1(name.encode()).hexdigest()[:16]}-{v}"


def avatar_file(who: Who) -> tuple[Path, str] | None:
    """自己头像的文件和类型，没有就是 None"""
    if not (MULTI and who.name):
        return None
    rec = users.get(who.name, {}).get("avatar")
    return (_avatar_path(who.name, rec["v"]), rec["type"]) if rec else None


def set_avatar(who: Who, data: bytes | None) -> str:
    """换头像（data 为 None 是恢复成文字头像），返回新的版本"""
    if not (MULTI and who.name):
        raise HTTPException(400, "请登录后更换头像")
    rec = None
    if data is not None:
        if len(data) > AVATAR_MAX:
            raise HTTPException(413, f"头像大小为 {len(data) // 1024} KB，不能超过 {AVATAR_MAX // 1024} KB")
        kind = _avatar_type(data)
        if not kind:
            raise HTTPException(400, "头像仅支持 PNG、JPEG、WebP 格式")
        rec = {"v": hashlib.sha256(data).hexdigest()[:16], "type": kind}
        path = _avatar_path(who.name, rec["v"])
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        try:
            AVATAR_DIR.mkdir(mode=0o700, exist_ok=True)
            with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as f:
                f.write(data)
            tmp.replace(path)
        except OSError as e:
            raise HTTPException(500, f"头像保存失败：{e}")
    with _lock:
        if who.name not in users:
            raise HTTPException(404, f"用户 {who.name} 不存在")
        if rec:
            users[who.name]["avatar"] = rec
        else:
            users[who.name].pop("avatar", None)
        _save(USERS_FILE, users)
    return rec["v"] if rec else ""


# 简洁模式的新会话页上，这几项选不选得到由用户自己在设置里开关：人设卡、共用环境（关着就只用自己的独立环境）。
# 标签那一项现在对所有人一直有、没有开关（以前存的 features.tags 不再读）。
# persona 在设置里叫「二次元」：前端拿它同时管新会话页的颜文字和人设卡，键名不变，以前存的选择照旧算数。
# eat 是账号页的「吃什么」开关（tools/eat.py）：开着侧边栏才有那一行入口，未切换过默认关闭
FEATURES = ("persona", "shared", "eat")
OFF_UNLESS_SET = ("eat",)


def features(who: Who, used) -> dict | None:
    """这几项开没开。用户自己切过的照存的来；没切过的按用没用过定（used() 现算，server.used_features）：
    用过就开着，没用过就关着，以后用上了自然就开了（OFF_UNLESS_SET 里的没切过就是关）。游客和单用户实例是 None，前端全都显示。"""
    if not (MULTI and who.name):
        return None
    mine = users.get(who.name, {}).get("features", {})
    seen = used() if any(k not in mine for k in FEATURES if k not in OFF_UNLESS_SET) else {}
    return {k: bool(mine[k]) if k in mine else (False if k in OFF_UNLESS_SET else bool(seen.get(k))) for k in FEATURES}


def set_feature(who: Who, key: str, on: bool):
    if not (MULTI and who.name):
        raise HTTPException(400, "请登录后保存此设置")
    if key not in FEATURES:
        raise HTTPException(400, f"不支持「{key}」设置")
    with _lock:
        if who.name not in users:
            raise HTTPException(404, f"用户 {who.name} 不存在")
        users[who.name].setdefault("features", {})[key] = bool(on)   # 关也要明写：没写过的按用没用过
        _save(USERS_FILE, users)


# ---------- 会话的主人和可见范围 ----------

def sid_of(path: Path | str) -> str:
    """会话编号：主会话是文件名；子代理记录（<会话编号>/subagents/agent-*.jsonl）算它所属的那个会话。"""
    p = Path(path)
    return p.parent.parent.name if p.parent.name == "subagents" else p.stem


def _rec(sid: str) -> dict | None:
    """会话的主人和可见范围。没记的，实例配了 terminal_owner 就算他的、只有他看得到（适合 Claude 这个系统用户
    只有一个人在用的实例，终端里新建的会话也是他的）；没配就是无主。后台循环随后会把它正式记下来（adopt）。
    只认长得像会话编号的：浏览文件夹时普通目录的名字也拿来问（以会话编号命名的是子代理目录），不能把它们都当成他的会话藏起来。"""
    if rec := owners.get(sid):
        return rec
    return {"owner": TERMINAL_OWNER, "visible": []} if TERMINAL_OWNER and SID_RE.fullmatch(sid) else None


SID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")   # Claude Code 的会话编号


def adopt(sids) -> int:
    """把还没记主人的会话正式记到 terminal_owner 名下（server 的后台循环定时调）：判断能不能看靠 _rec 当场就对，
    账本却是按记下的主人去找会话的，不记下来，终端里建的会话在限量号上的花费就算不到他头上。返回记了几个。"""
    if not TERMINAL_OWNER:
        return 0
    with _lock:
        new = [s for s in sids if s not in owners]
        if new:
            now = time.time()
            owners.update({s: {"owner": TERMINAL_OWNER, "visible": [], "ts": now} for s in new})
            _save(OWNERS_FILE, owners)
    return len(new)


def owner_of(sid: str) -> str | None:
    """会话的主人；无主就是 None。单用户实例里没记主人的也算主人的（只有这一个人）。
    _rec 的那两步就地写开、少一层调用：侧边栏状态点每趟要把干完过的会话（所有人的，几万个）各查一次（side_states_many）"""
    if sid and sid.startswith("api-"):
        return api_usage.owner_of(sid)
    if rec := owners.get(sid):
        return rec["owner"]
    if TERMINAL_OWNER and SID_RE.fullmatch(sid):
        return TERMINAL_OWNER
    return None if MULTI else CALL


# 只保存侧栏分组要用的归属，不把可见权限缓存进去；由现有 _owners_ver 当场失效。
_side_owners = None


def side_owner_snapshot():
    """归属快照供侧栏建候选索引，不能用来放行权限；调用方不可改动返回的映射。"""
    global _side_owners
    key = (id(owners), _owners_ver, TERMINAL_OWNER, MULTI, CALL)
    hit = _side_owners
    if hit is not None and hit[0] == key:
        return hit   # 没变时不等登记存盘持有的锁；权限仍现查
    with _lock:
        key = (id(owners), _owners_ver, TERMINAL_OWNER, MULTI, CALL)
        if _side_owners is None or _side_owners[0] != key:
            _side_owners = (key, {sid: rec["owner"] for sid, rec in owners.items() if rec})
        return _side_owners


def sees_own(who: Who, sid: str) -> bool:
    """can_see(who, sid) 在已经知道 owner_of(sid) == who.name 时的快路，结果和 can_see 一样：主人看自己名下的会话，
    要查的只剩独立环境那一条，没登记环境就一定看得到。外部会话（主人另有来处）、游客、登记了环境的照旧走 can_see。
    状态点每趟要对几千个自己名下的会话各问一次（side_states_many），can_see 每次都要 import、查环境登记，是那一趟最大的一块"""
    if who.admin:
        return True
    if who.name is None or sid.startswith("api-") or ((rec := owners.get(sid)) and rec.get("environment")):
        return can_see(who, sid)
    return True


def can_see(who: Who, sid: str) -> bool:
    # 独立环境的会话只给本人和查看器账号看，分享给别人照旧不行
    if not who.admin and not isolation.can_see(who.name, sid):
        return False
    rec = _rec(sid)
    if not rec or who.admin:
        return True
    return rec["visible"] == PUBLIC or (who.name is not None and (
        who.name == rec["owner"] or who.name in rec["visible"] or who.name in rec.get("links", ())))


def use_why(who: Who, sid: str) -> str:
    """看得到的会话能不能往里发话、驱动它（换号、换模式、打断……）；空字符串就是能。
    公开会话和靠分享链接看到的会话只有主人和查看器账号能用，别人只能看；指定了人的会话照旧看得到就能用，无主会话谁都能用。"""
    rec = _rec(sid)
    if not rec or who.admin or who.name == rec["owner"] or (rec["visible"] != PUBLIC and who.name in rec["visible"]):
        return ""
    # 操作被拒时回这句，要说清是谁才能操作，但别冲（「只有 X 能往里发话，你只能看」这种提示味太冲）
    return (f"这是 {rec['owner']} {'公开的' if rec['visible'] == PUBLIC else '分享给你的'}会话，"
            f"只有 {rec['owner']} 本人能更改设置或继续对话")


def add_link_viewer(sid: str, name: str):
    """拿分享链接打开会话的人（server 的 open_share）记进 links：之后和公开会话一样能看、不能发话。"""
    with _lock:
        rec = _rec(sid)
        if not rec or name == rec["owner"] or name in rec.get("links", ()):
            return
        rec = owners.setdefault(sid, {**rec, "ts": time.time()})   # 算在 terminal_owner 名下、还没记下来的，这时记下
        rec["links"] = [*rec.get("links", []), name]
        _save(OWNERS_FILE, owners)


def clear_link_viewers(sid: str):
    """撤销分享链接：靠链接看到的人一起看不到了。"""
    with _lock:
        if (owners.get(sid) or {}).pop("links", None) is not None:
            _save(OWNERS_FILE, owners)


def hidden_why(who: Who) -> str:
    return "没有权限看这个会话：它的主人没开放给" + ("游客，登录后也许能看" if not who.name else "你")


def share(sid: str) -> dict:
    """发给前端的主人和可见范围（谁都一样，前端按自己是谁决定能不能改）。单用户实例不显示。"""
    rec = _rec(sid)
    return {"owner": rec["owner"], "visible": rec["visible"]} if MULTI and rec else {"owner": None, "visible": None}


def share_key(sid: str):
    """比对用：主人或可见范围变了，推送要把新的发出去。"""
    rec = _rec(sid)
    return (rec["owner"], str(rec["visible"])) if rec else None


def clean_visible(visible, owner: str):
    """可见范围整理成要存的样子：PUBLIC 原样；一串用户名去重，不认识的名字和主人自己丢掉。"""
    if visible == PUBLIC:
        return visible
    if not isinstance(visible, list):
        raise HTTPException(400, "可见范围须为公开或用户名列表")
    return [n for n in dict.fromkeys(visible) if n in users and n != owner]


def claim(sid: str, who: Who, visible=None):
    """网页上新建的会话记下主人；可见范围是新会话标签页上选的，没选就只有自己看得到。
    游客建的、单用户实例里建的不记（无主 / 本来就是主人的）。"""
    if not (MULTI and who.name):
        return
    with _lock:
        owners[sid] = {"owner": who.name, "visible": clean_visible(visible or [], who.name), "ts": time.time()}
        _save(OWNERS_FILE, owners)


def set_visible(who: Who, sid: str, visible) -> dict:
    """改可见范围：PUBLIC，或者一串用户名（不认识的名字丢掉，主人自己不用写）。只有主人和查看器账号能改。"""
    with _lock:
        rec = _rec(sid)
        if not rec:
            raise HTTPException(400, "无主会话对所有人可见，无法修改可见范围")
        if not (who.admin or who.name == rec["owner"]):
            raise HTTPException(403, "仅会话主人和查看器账号可修改可见范围")
        if rec.get("environment") and visible:
            raise HTTPException(400, "独立环境里的会话只供本人使用，不能分享给其他用户")
        visible = clean_visible(visible, rec["owner"])
        rec = owners.setdefault(sid, {**rec, "ts": time.time()})   # 算在 terminal_owner 名下、还没记下来的，这时记下
        rec["visible"] = visible
        _save(OWNERS_FILE, owners)
        return share(sid)


def set_owner(who: Who, sid: str, name: str | None) -> dict:
    """查看器账号改主人：给无主会话指定一个，转给别人，或者清掉变回无主。可见范围照旧（新主人不在名单里也总看得到）。"""
    _need_multi()
    need_admin(who)
    with _lock:
        if (_rec(sid) or {}).get("environment"):
            raise HTTPException(400, "独立环境里的会话不能转给其他用户")
        if not name:
            owners.pop(sid, None)
        elif name not in users:
            raise HTTPException(404, f"用户「{name}」不存在")
        else:
            old = _rec(sid) or {"visible": []}
            vis = old["visible"] if old["visible"] == PUBLIC else [n for n in old["visible"] if n != name]
            owners[sid] = {"owner": name, "visible": vis, "ts": time.time()}
        _save(OWNERS_FILE, owners)
        return share(sid)


# ---------- 归档的会话 ----------
# 归档就是停用：记一笔，全部会话（底部「已归档」那组除外）、最近会话、找话、分享链接里都不再出现，打开着的标签页关掉，
# 谁都打不开、不能发话，不自动继续、不重启续上、不收传话，后台摘要和冷热扫描也跳过；要接着用先取消归档。
# 会话文件一个字节不动（铁律：什么都不删），账本照样按文件算花费，终端的 /resume 里也照样看得到。
# 和会话归属表一样按会话编号记，换个软链接路径、子代理记录都一起停住。回忆（sessions.py）也读这份文件筛归档，名字和格式不要改

ARCHIVED_FILE = DATA / "session_archived.json"   # 会话编号 → {by 谁归档的, ts 什么时候}
OLD_DELETED_FILE = DATA / "session_deleted.json"   # 改名以前叫「删除」时的记录，同一个格式；不删不改，只在迁移时读
archived: dict[str, dict] = _load(ARCHIVED_FILE, None)
# 新文件还没有：沿用旧的删除记录，完整模式起来时写成新文件（migrate_archived）。
# 只读实例不写：测试实例借正式数据目录起来时，新文件一写，还在跑旧代码的正式实例往旧文件里记的就再也迁不过来了
archived_from_old = archived is None
if archived is None:
    archived = _load(OLD_DELETED_FILE, {})


def migrate_archived() -> str:
    """完整模式起来时调：新文件不在、记录是从旧文件沿用的，就写成新文件。返回要记进日志的一句话，没做就是空的。"""
    global archived_from_old
    with _lock:
        if not archived_from_old or ARCHIVED_FILE.exists():
            return ""
        _save(ARCHIVED_FILE, archived)
        archived_from_old = False
        return f"归档记录从 {OLD_DELETED_FILE.name} 迁到了 {ARCHIVED_FILE.name}（{len(archived)} 个会话，旧文件留着没动）"


def is_archived(sid: str) -> bool:
    return sid in archived


def archive_why(who: Who, sid: str) -> str:
    """能不能归档这个会话；空字符串就是能。归档了所有人都用不了，所以只有会话归属的用户和查看器账号能归档，
    无主会话谁都能用、认不出该由谁做主，只有查看器账号能归档。单用户实例里打开的人就是查看器账号。
    取消归档不看这个：看得到这个会话的人都能取消（server 那边核对 can_see）。"""
    if who.admin:
        return ""
    owner = owner_of(sid)
    if owner is None:
        return "仅查看器账号可归档无主会话"
    return "" if who.name == owner else f"这是 {owner} 的会话，只有 {owner} 和查看器账号能归档"


def archived_why(sid: str, how: str = "先在全部会话底部的「已归档」中取消归档再用") -> str:
    """打开、订阅、往里发话碰到归档的会话时怎么说；how 是怎么取消归档（会话里的 ccgroup 换成命令）。"""
    rec = archived.get(sid) or {}
    at = time.strftime("%m-%d %H:%M", time.localtime(rec["ts"])) if rec.get("ts") else "不知道什么时候"
    return f"该会话已由 {rec.get('by') or '未知用户'} 归档（{at}），{how}"


def set_archived(who: Who, sids: list[str], on: bool):
    """归档（on）或取消归档这几个会话（父会话连同它的分身、子会话），一次写进文件；权限由调用的地方核对。
    没存下来就撤回内存里的改动，免得页面上归档了、重启后又冒出来。"""
    with _lock:
        old = {sid: archived.get(sid) for sid in sids}
        now = time.time()
        for sid in sids:
            if on:
                archived.setdefault(sid, {"by": who.name or GUEST_NAME, "ts": now})
            else:
                archived.pop(sid, None)
        try:
            _save(ARCHIVED_FILE, archived)
        except HTTPException:
            for sid, rec in old.items():
                if rec is None:
                    archived.pop(sid, None)
                else:
                    archived[sid] = rec
            raise


# ---------- 限量号 ----------

# 余额降到这个数（点）或更低，记在他头上的限量号就不能再用了，等查看器账号发额度。
# 这是大家默认的线；查看器账号能在用户管理里给某个人单独设一条（users.json 里他那条的 overdraft，见 set_overdraft）
OVERDRAFT = 0


def overdraft_of(name: str | None) -> float:
    """这个人的透支线（点）：单独设过就用他自己的，没设过用 OVERDRAFT。拦发话（paid_why）、挑号时能不能付钱（quota.can_pay）、
    下预定查余额、余额看板标停用都按它，几处必须是同一条线。"""
    v = users.get(name, {}).get("overdraft") if name else None
    return OVERDRAFT if v is None else float(v)


def set_overdraft(who: Who, name: str, value: float | None):
    """查看器账号在用户管理里给某人单独设透支线（点，负数就是允许透支到多少）；None 是去掉，回到大家默认的 OVERDRAFT。
    线是每次现读的，改完马上生效，不用清余额缓存。"""
    _need_multi()
    need_admin(who)
    if value is not None and not math.isfinite(value):
        raise HTTPException(400, "透支线须是有效的数字")
    with _lock:
        if name not in users:
            raise HTTPException(404, f"用户「{name}」不存在")
        if value is None:
            users[name].pop("overdraft", None)
        else:
            users[name]["overdraft"] = value
        _save(USERS_FILE, users)


def paid_why(who: Who, sid: str | None = None, blue_on=None, account: str | None = None) -> str:
    """限量号现在为什么不能用；空字符串就是能用。sid 为 None 是新建会话（建出来就是自己的）。
    要登录（单用户实例总是登录着的）；已有的会话还得有主人；花费记在谁头上（会话主人，新建的就是自己），
    谁的余额就不能降到他的透支线（overdraft_of，没单独设的是 OVERDRAFT）。单用户实例只有一个人，不按余额拦。
    blue_on(付钱的人) 为真：他在这个号上还有预定的蓝，用蓝不扣钱，余额不够也能用（用完蓝就由预测拦截停下）。
    给了 account、付钱的人又是这个号的号主，也不按余额拦：花的钱又流回他自己（earnings）。"""
    if who.name is None:
        return "请登录后使用"
    payer = who.name if sid is None else owner_of(sid)
    if payer is None:
        return "无主会话无法使用限量号（花费无人承担），请联系管理员为其指定主人"
    if account and instance.remote_billed(account):
        return "" if payer == instance.REMOTE[account].get('user') else "这个远端账号仅供指定用户使用"
    if account and instance.owns(payer, account):
        return ""
    if MULTI:
        balance, line = cached_balance(payer), overdraft_of(payer)
        if balance <= line and not (blue_on and blue_on(payer)):
            whose = "您的" if payer == who.name else f"会话主人 {payer} 的"
            # 点只是存账的单位，给人看的一律换成元（和账本一样；1 点 = reserve.FEN 分）
            return (f"{whose}余额为 {balance * reserve.FEN / 100:.2f} 元，降至 {line * reserve.FEN / 100:g} 元后无法继续使用限量号，"
                    "请联系管理员发放额度")
    return ""


def paid_ok(who: Who, sid: str | None = None) -> bool:
    return not paid_why(who, sid)


def paid_block(who: Who, sid: str | None, account: str, blue_on=None) -> str:
    """用这个号会不会被拦、为什么；空字符串就是不拦。blue_on 见 paid_why。"""
    # 查看器账号专属的号：看的是此刻动手的人，不是会话归属的用户（查看器账号替别人的会话发话照样能用）
    if instance.admins_only(account) and not who.admin:
        return f"{account} 只给查看器账号使用"
    if instance.remote_billed(account):
        payer = who.name if sid is None else owner_of(sid)
        return '' if payer is not None and payer == instance.REMOTE[account].get('user') else '这个远端账号仅供指定用户使用'
    if account not in PAID:
        return ""
    why = paid_why(who, sid, blue_on, account)
    return f"{account} 是限量号，{why}" if why else ""


# ---------- 账本 ----------

# 算账排队：多用户实例重启后内存里的缓存全空，三十多个页面同时打开，每个请求（看身份、取设置、看额度、全部会话）
# 都在接口线程里从头算整本账，同一个会话被好几个线程同时拆、同一个人的账同时算好几份，Python 同一时刻只有一个线程在算，
# 总时间是几十份相加；接口线程池（默认 40 个）也被占满，首页、推送都排在后面，卡了近四分钟。所以：
# - 同一样东西（一个会话按同样依据拆、一个人的账）正在算，后来的就等这一份，不另算（_flights）；
# - 真正去算的放进只有 HEAVY_WORKERS 个线程的算账线程池：同时在算的少，事件循环抢得到 CPU，先来的先算完；
# - 接口线程只是等，不占 CPU；查看器把接口线程池放大了（server.lifespan），等着的不会挤掉首页这些轻请求。
# 不排队、当场自己算的情况（_heavy）：事件循环自己（不能让它等）；已经在算账线程里（再排队等自己会卡死）；
# 拿着账本要用到的锁（下单时 reserve.book 拿着预定的锁查余额）：排队的那份要拿这把锁，等它就是互相等死。
HEAVY_WORKERS = 2
_pool = ThreadPoolExecutor(max_workers=HEAVY_WORKERS, thread_name_prefix="ledger")
_flights: dict = {}
_flights_lock = threading.Lock()


def _heavy(key, fn):
    """fn() 的结果：同一个 key 正在算就等它，不然交给算账线程池算，自己等着。几种情况当场自己算，见上面。"""
    from private import isolation
    t = threading.current_thread()
    if (t is threading.main_thread() or t.name.startswith("ledger")
            or _lock._is_owned() or reserve._lock._is_owned() or isolation._lock._is_owned()):
        return fn()
    with _flights_lock:
        fut = _flights.get(key)
        if fut is None:
            fut = _flights[key] = _pool.submit(_flight, key, fn)
    return fut.result()


def _flight(key, fn):
    try:
        return fn()
    finally:
        with _flights_lock:
            _flights.pop(key, None)   # 算完了，再来的按那时的依据重新排（多半直接命中缓存）


def refresh_calls():
    """把调用记录新增的行读进来。后台循环每一圈调一次。"""
    api_calls.INDEX.refresh()


def call_accounts(sid: str) -> dict[str, str]:
    """这个会话里记下的每条回复是哪个号发的：{回复编号: 号}。"""
    return api_calls.INDEX.accounts_of(sid)


def call_count(sid: str) -> int:
    return api_calls.INDEX.count(sid)


def touched_since(path: Path, since: float, snap: calls.Snapshot | None = None) -> bool:
    """会话（连同子代理）的文件在这个时刻以后写过没有。没写过的，这段时间里不可能有调用，不用逐条去看；
    子代理干活时主会话的文件可以很久不动，所以子代理的文件也要看。给了清点结果（calls.snapshot）就用里面的修改时间。"""
    for p in calls.files_of(path, snap):
        hit = snap.stats.get(str(p)) if snap is not None and snap.has(path) else None
        if hit is not None:
            if hit[1] >= since:
                return True
            continue
        with contextlib.suppress(OSError):
            if p.stat().st_mtime >= since:
                return True
    return False


def _paid_then(acc: str, ts) -> bool:
    """这次调用发出时，这个号是不是已经是限量号：免费号改成限量号（instance.PAID_SINCE）以前在它上面的调用不进账本。
    会话记录里没有时间的，按已经是限量号算（取不到不能当成没花）。"""
    start = PAID_SINCE.get(acc)
    return not start or not ts or api_calls.stamp(ts) >= start


def own_calls(path: Path | str) -> dict[str, dict]:
    """这个会话名下的调用（回复编号 → {model, ts, use}）：分叉续接的会话抄过来的历史不算，算在原来那个会话名下。
    总消耗、账本、上下文卡片的额度视角都按它，几处的数才对得上。"""
    sid, idx = sid_of(path), api_calls.INDEX
    return {mid: c for mid, c in calls.session_calls(path).items() if not ((o := idx.owner(mid)) and o != sid)}


# 文件与运行身份 → (依据, 这个会话名下的调用连同时间和号)，不跨身份复用。
# 依据是会话和子代理每个文件的大小（文件只往后追加，大小不变内容就不变）和调用记录索引读到哪儿（谁名下、哪个号都从它查）；
# 两样都没变，结果就和重新算一遍一样。总览每次打开都要给几百张卡片算，不缓存的话光是逐条解析时间、查号就要一两秒
_owned: dict[tuple, tuple[tuple, list]] = {}


def _own(path: Path | str, snap: calls.Snapshot | None = None) -> list[tuple[str, dict, float | None, str | None]]:
    """own_calls 的每一条连同调用时间（会话记录里没写的是 None）和哪个号发的：[(回复编号, 调用, 时间, 号)]，顺序同 own_calls。"""
    path = calls.Path(path)
    idx = api_calls.INDEX
    sizes = calls.file_sizes(path, snap)
    sid = sid_of(path)
    # 先取依据再算：算到一半索引变了，存下的依据就是旧的，下次自然对不上。平台实扣只看这个会话名下的（version_of）
    key = (tuple((str(p), s) for p, s in sizes), idx.gen, idx.off, platform_costs.version_of(sid))
    identity = (str(path), getattr(path, "run_as", None))
    hit = _owned.get(identity)
    if hit and hit[0] == key:
        return hit[1]
    out = [(mid, c, api_calls.stamp(c["ts"]) if c["ts"] else None, idx.account(mid))
           for mid, c in calls.calls_of(sizes).items() if not ((o := idx.owner(mid)) and o != sid)]
    _owned[identity] = (key, out)
    return out


# 会话与运行身份 → (依据, 逐条拆好的调用, 全部时间的 spending 结果)，不跨身份复用。
# 总览每次打开都给每张卡片算总消耗：查看器账号四百多张卡片、七万多次调用，每次都逐条查特惠免了几成、预定付了几成再按模型加，
# 热的时候也要 0.7 秒，可绝大多数会话根本没变。依据是：会话和子代理每个文件的大小（新调用写进来就变）、调用记录索引的代次和
# 这个会话记下的条数（哪个号发的、算在谁名下都从它查；不用全局读到哪儿，不然任何会话来一次调用就全部作废）、开始记调用的时刻、
# 这个会话分给预定或记下特惠免了几成的次数（reserve.settled_n）、自动特惠时段的版本。都没变，拆出来的就和重新拆一遍一样
_spent: dict[tuple, tuple[tuple, list, dict]] = {}


def _spent_key(path: Path, snap: calls.Snapshot | None) -> tuple:
    sid, idx = sid_of(path), api_calls.INDEX
    return (tuple((str(p), s) for p, s in calls.file_sizes(path, snap)), idx.gen, idx.count(sid), idx.start,
            reserve.settled_n.get(sid, 0), reserve.promo_version(), api_usage.version(sid), platform_costs.version_of(sid))


def _split_rows(path: Path | str, snap: calls.Snapshot | None = None) -> tuple[list, dict]:
    """这个会话名下的每次调用拆成 (时间, 调用, 进账本的那份或 None, 其中预定付掉的那份或 None, 是不是查不到号按限量号算的, 回复编号)，
    连同全部时间的 spending 结果；按 _spent 的依据缓存。"""
    path = calls.Path(path)
    key = _spent_key(path, snap)   # 先取依据再拆：拆到一半变了，存下的依据就是旧的，下次自然对不上
    identity = (str(path), getattr(path, "run_as", None))
    hit = _spent.get(identity)
    if hit and hit[0] == key:
        return hit[1], hit[2]
    return _heavy(("split", identity, key), lambda: _split_rows_now(path, snap, identity, key))


def _split_rows_now(path: Path, snap: calls.Snapshot | None, identity: tuple, key: tuple) -> tuple[list, dict]:
    hit = _spent.get(identity)   # 排队的时候别人可能已经按同样的依据拆好了
    if hit and hit[0] == key:
        return hit[1], hit[2]
    own = _own(path, snap)
    # 回环多看到的后台辅助调用也要进账本，和外部API同一套算法（见 api_usage.billable_for）。
    own += [(mid, c, c["ts"], acc) for mid, c, acc in api_usage.extra(sid_of(path), {m for m, *_ in own})]
    rows = _charge_rows(own)
    total = _sum_rows(rows)
    _spent[identity] = (key, rows, total)
    return rows, total


# 文件与运行身份 → (依据, 全部时间的 spending 结果)：从拆分存盘（spentdisk）读回来的，依据同 _spent，见 _total
_disk_tot: dict[tuple, tuple[tuple, dict]] = {}


def _total(path: Path | str, snap: calls.Snapshot | None = None) -> dict:
    """全部时间的 spending 结果（_split_rows 的第二样）。本进程按同样的依据拆过就用那份；还没拆过先问拆分存盘
    （spentdisk：重启前的预写在冻住的状态下拆好存下的，这个会话的依据按内容逐项对得上才给），读回来的按 _spent 的依据记着；都不行才拆。
    重启后第一次打开全部会话、算账，不用为了合计把每个会话从头拆一遍；读回来的和现拆的逐位相同（tests/check_spent_disk.py）"""
    path = calls.Path(path)
    key = _spent_key(path, snap)   # 先取依据再查，理由同 _split_rows
    identity = (str(path), getattr(path, "run_as", None))
    hit = _spent.get(identity)
    if hit and hit[0] == key:
        return hit[2]
    got = _disk_tot.get(identity)
    if got and got[0] == key:
        return got[1]
    if (total := spentdisk.total(path, identity, snap)) is not None:
        _disk_tot[identity] = (key, total)
        return total
    return _split_rows(path, snap)[1]


def _charge_rows(own):
    """网页和外部API共用计价、特惠、预定分摊规则，保留整批读取的性能优化。"""
    idx, rows = api_calls.INDEX, []
    billed = [acc in PAID and _paid_then(acc, c["ts"]) and mid not in idx.remote for mid, c, _, acc in own]
    # 反重力号的调用按模型归到额度池（agy_pool.call_account）：两个池的号主折扣各定各的（reserve.owner_factor）
    got = iter(reserve.shares([(mid, agy_pool.call_account(acc, c.get("model")), t) for (mid, c, t, acc), b in zip(own, billed) if b]))
    for (mid, c, t, acc), b in zip(own, billed):
        paid = blue = None
        unknown = False
        if b:
            free, fr = next(got)
            paid = c
            step = price_step(acc, c.get("model"), t)   # 调价（instance.PRICE_STEPS）：进账本的那份按原价的几倍收
            if free > 0 or step != 1:
                paid = {**c, "use": {k: v * (1 - free) * step for k, v in c["use"].items()}}
            if fr > 0:
                blue = {**paid, "use": {k: v * fr for k, v in paid["use"].items()}}
        elif acc is None and PAID and idx.recorded(c["ts"]):
            paid, unknown = c, True
        rows.append((t, c, paid, blue, unknown, mid))
    return rows


def api_rows(sid, since=None):
    return _charge_rows([(mid, c, c["ts"], api_calls.INDEX.account(mid))
                         for mid, c in api_usage.session(sid).items()
                         if since is None or c["ts"] >= since])


def _sum_rows(rows: list) -> dict:
    return {"all": calls.by_model([r[1] for r in rows]), "paid": calls.by_model([r[2] for r in rows if r[2] is not None]),
            "blue": calls.by_model([r[3] for r in rows if r[3] is not None]), "unknown": sum(r[4] for r in rows),
            "remote": calls.by_model([r[1] for r in rows if r[5] in api_calls.INDEX.remote])}


def display_paid(sp):
    """远端已扣的金额只合进会话展示，不能写回本地账本的 paid。"""
    paid = {model: dict(use) for model, use in sp['paid'].items()}
    for model, use in sp.get('remote', {}).items():
        total = paid.setdefault(model, {})
        for key, value in use.items():
            total[key] = total.get(key, 0) + value
    return paid


def add_spending(a: dict, b: dict) -> dict:
    """两份 spending 的结果加在一起：会话卡片和底部的花费把从它派出去的工作流任务也算进来（server.spend_fields）。
    只用于展示，账本照旧按各自的会话记一次"""
    out = {}
    for k in ("all", "paid", "blue", "remote"):
        m = {model: dict(use) for model, use in a.get(k, {}).items()}
        for model, use in b.get(k, {}).items():
            tot = m.setdefault(model, {})
            for kk, v in use.items():
                tot[kk] = tot.get(kk, 0) + v
        out[k] = m
    out["unknown"] = a.get("unknown", 0) + b.get("unknown", 0)
    return out


def _split(path: Path | str, since: float | None = None, snap: calls.Snapshot | None = None) -> tuple[list, list, list, int]:
    """这个会话名下的调用（mine）、其中进账本的（paid）、进账本的里面由预定付掉的那几成（blue，用量按 reserve.frac 折过）、
    查不到号按限量号算的有几次。since 不为 None 时只要这个时刻以后发的（按会话记录里这次调用的时间）。
    snap 是总览一次清点好的文件大小和修改时间（calls.snapshot），不给就一个个去查。"""
    if since is not None and not touched_since(calls.Path(path), since, snap):
        return [], [], [], 0
    rows, _ = _split_rows(path, snap)
    if since is not None:
        rows = [r for r in rows if r[0] is not None and r[0] >= since]
    return ([r[1] for r in rows], [r[2] for r in rows if r[2] is not None], [r[3] for r in rows if r[3] is not None],
            sum(r[4] for r in rows))


def spending(path: Path | str, since: float | None = None, snap: calls.Snapshot | None = None) -> dict:
    """这个会话花了多少：all 是全部，paid 是其中进账本的（限量号发的，加上开始记调用以后查不到号的），
    blue 是 paid 里由预定付掉、不再扣钱的那部分（界面上写成蓝的），
    格式都是 {模型: {in, cw, cr, out, n}}，前端换算成点数；unknown 是查不到号、按限量号算了的有几次。
    一次调用只算在第一次记下它的会话里：分叉续接的会话抄过来的历史，算在原来那个会话名下（见 api_calls.py）。
    since 不为 None 就只算这个时刻以后的（按最近 N 分钟用量排序时用）。snap 见 _split。
    全部时间的直接给缓存里加好的（见 _spent；本进程还没拆过的先问拆分存盘，见 _total），最近 N 分钟的从缓存里拆好的调用按时间挑出来加。
    给了清点（全部会话的卡片）先问统一汇总（agg.spending）：这个会话的依据和清点对得上就直接拿那里算好的，不再一个个拼路径、查大小"""
    if snap is not None:
        from ledger import agg
        if (got := agg.spending(path, since, snap)) is not None:
            return got
    if since is None:
        return dict(_total(path, snap))
    if not touched_since(calls.Path(path), since, snap):
        return _sum_rows([])
    return _sum_rows([r for r in _split_rows(path, snap)[0] if r[0] is not None and r[0] >= since])


def all_sessions_snapshot() -> calls.Snapshot:
    """所有会话根目录（共用环境和每个独立环境）的一次清点：余额看板、用户管理要给每个人算账，各自开头清点一次往下传，
    找文件、查大小、看最近改没改都从这里拿，不再经小助手一个个去问（不然余额看板卡几十秒）"""
    from private import isolation
    return calls.snapshot(list(isolation.roots(internal=True)))


def _main_files(root, snap: calls.Snapshot | None):
    """一个根目录底下的主会话文件：清点成了从清点里拿，没清点成照旧列目录"""
    mains = snap.mains.get(str(root)) if snap is not None else None
    if mains is not None:
        yield from (root / rel for rel in mains.values())
        return
    for d in root.iterdir():
        if d.is_dir():
            yield from d.glob("*.jsonl")


def recent_by_owner(since: float, snap: calls.Snapshot | None = None, st=None) -> dict[str | None, dict]:
    """这个时刻以后每个人名下会话花了多少（主人 → {all, paid, blue}，格式同 spending），无主会话记在 None 下；
    bought 是这段时间下单付的预定（点数，乘过收钱比例，和前端的单价一个单位），这段时间只下了单、没用过的人也列出来。
    不只看账本里那些会话：免费号花的也算，查看器账号要看的是谁在用、用了多少。snap 见 all_sessions_snapshot。
    st 是统一汇总（agg.view）：给了就从它拿每个会话拆好的调用，先后和逐个会话拆的一样（同一个根目录按清点的先后），没算出来的那几个照旧拆"""
    from ledger import agg
    from private import isolation
    refresh_calls()
    lists: dict[str | None, tuple[list, list, list]] = {}

    def put(owner, mine, paid, blue):
        got = lists.setdefault(owner, ([], [], []))
        got[0].extend(mine)
        got[1].extend(paid)
        got[2].extend(blue)
    for root in isolation.roots(internal=True):
        recs = agg.main_recs(st, root) if st is not None else None
        if recs is None:
            for p in _main_files(root, snap):
                mine, paid, blue, _ = _split(p, since, snap)
                if mine:
                    put(owner_of(p.stem), mine, paid, blue)
            continue
        for sid, key, rec in recs:
            if rec is None:
                mine, paid, blue, _ = _split(agg.path_of(root, key), since, st.snap)
            elif rec.mtime < since:   # 同 touched_since：这段时间文件没写过
                continue
            else:
                rows = [r for r in rec.rows if r[0] is not None and r[0] >= since]
                mine = [r[1] for r in rows]
                paid = [r[2] for r in rows if r[2] is not None]
                blue = [r[3] for r in rows if r[3] is not None]
            if mine:
                put(owner_of(sid), mine, paid, blue)
    for sid, owner in api_usage.external_sessions().items():
        rec = agg.api_rec(st, sid) if st is not None else None
        rows = api_rows(sid, since) if rec is None else [r for r in rec.rows if r[0] is not None and r[0] >= since]
        got = lists.setdefault(owner, ([], [], []))
        got[0].extend(r[1] for r in rows)
        got[1].extend(r[2] for r in rows if r[2] is not None)
        got[2].extend(r[3] for r in rows if r[3] is not None)
    out = {o: {"all": calls.by_model(m), "paid": calls.by_model(pd), "blue": calls.by_model(b), "bought": 0.0}
           for o, (m, pd, b) in lists.items()}
    for user, pts in reserve.bought_since(since, rates.price_of).items():
        out.setdefault(user, {"all": {}, "paid": {}, "blue": {}})["bought"] = pts
    return out


_cost: dict[tuple, tuple[tuple, tuple]] = {}   # 文件与运行身份 → (依据, 结果)，不跨身份复用
_cost_table: dict | None = None


def _cost_key(path: Path, snap: calls.Snapshot | None = None) -> tuple:
    """会话和子代理的大小、调用归属及预定结算不变，就不用重算花费。给了清点结果就从里面拿大小（查不了的记 -1，同以前）。"""
    sizes = [(str(p), -1 if s is None else s) for p, s in calls.file_sizes(path, snap)]
    sid, idx = sid_of(path), api_calls.INDEX
    return tuple(sizes), idx.count(sid), idx.start, reserve.settled_n.get(sid, 0), reserve.promo_gen, platform_costs.version_of(sid)   # 自动特惠的时段变了也要重算


def session_cost(path: Path, table: dict, snap: calls.Snapshot | None = None) -> tuple[float, float, int, int]:
    """按会话与运行身份缓存；沿用已有的余额性能优化，不混用不同用户的结果。snap 见 all_sessions_snapshot。"""
    global _cost_table
    if table is not _cost_table:
        from ledger import agg
        if not agg.same_table(_cost_table, table):   # 只多了还没调用的号的价（热加 API 号）不清，见 agg.same_table
            _cost.clear()
        _cost_table = table
    key = _cost_key(path, snap)
    identity = (str(path), getattr(path, "run_as", None))
    hit = _cost.get(identity)
    if hit and hit[0] == key:
        return hit[1]
    out = _session_cost(path, table, snap)
    _cost[identity] = (key, out)
    return out


def _session_cost(path: Path, table: dict, snap: calls.Snapshot | None = None) -> tuple[float, float, int, int]:
    return _cost_of_spending(spending(path, snap=snap), table)


def _cost_of_spending(sp, table):
    points, covered, unrated = 0.0, 0.0, 0
    for model, u in sp["paid"].items():
        if rates.rate(table, model) or "charge_yuan" in u:   # 没有单价但平台实扣到了的，照实扣记
            points += rates.cost(table, {"model": model, "use": u})
            if b := sp["blue"].get(model):
                covered += rates.cost(table, {"model": model, "use": b})
            # 号的单价表里没有、实扣还没到的那几次（platform_costs.quote 记的 unpriced_calls）：先不收钱，记成没单价的，
            # 特惠免掉几成时这个数也跟着折过，有零头就按一次算
            unrated += math.ceil(u.get("unpriced_calls", 0) - 1e-9)
        else:
            unrated += u["n"]
    return points, covered, unrated, sp["unknown"]


# ---------- 号主 ----------

# 号主（instance.OWNERS）：谁在一个号上花了钱，同样的数记进这个号的号主的收入。
# 号主自己用，先扣后收、结果是零，「自己用免费」是这样自然算出来的，不是一条规则；界面上的红蓝、预定、拦截都照旧。

SETTLE = 600   # 调用记下以后过了这么久，token 数早已写全：会话在调用记录里有更新的调用就先不缓存

# 会话编号 → (依据, 回复编号 → 照常扣的钱)。依据是调用记录里记在它名下的条数、分给预定或记下特惠免了几成的次数、
# 自动特惠时段的版本，都没变扣的钱就没变：不用为了确认这一点去查文件大小，查看器账号是大多数号的号主，
# 几百个会话每个都经小助手问一遍要好几秒
_takings: dict[str, tuple[tuple, dict[str, float]]] = {}
_takings_table: dict | None = None


def _taken(sid: str, table: dict, snap: calls.Snapshot | None, settled: bool) -> dict[str, float] | None:
    """这个会话里每次调用照常扣了多少钱（进账本的减去预定付掉的，点数；不进账本的是 0）：回复编号 → 点数。会话文件找不到是 None。
    settled：这个会话在调用记录里最近一次调用也是 SETTLE 以前的，算出来的才缓存"""
    global _takings_table
    if sid.startswith("api-"):
        return {r[5]: rates.cost(table, r[2]) - (rates.cost(table, r[3]) if r[3] else 0.0)
                if r[2] else 0.0 for r in api_rows(sid)}
    if table is not _takings_table:
        from ledger import agg
        if not agg.same_table(_takings_table, table):   # 同 session_cost
            _takings.clear()
        _takings_table = table
    key = (api_calls.INDEX.count(sid), reserve.settled_n.get(sid, 0), reserve.promo_version(), platform_costs.version_of(sid))   # 先取依据再算，理由同 _split_rows
    hit = _takings.get(sid)
    # 找不到的也记着：不带清点时每次去找，找不到就要把整个环境重列一遍（calls.find），号主收入一算就是几十个这样的会话。
    # 带了清点就照旧再找，从清点里找很便宜，文件回来了也认得出
    if hit and hit[0] == key and (hit[1] is not None or snap is None):
        return hit[1]
    try:
        path = calls.find_in(snap, sid)
    except (OSError, ValueError) as e:
        print(f"号主收入：会话 {sid} 读不了：{e}", flush=True)
        path = None
    if not path:
        _takings[sid] = (key, None)
        return None
    rows, _ = _split_rows(path, snap)
    out = {r[5]: rates.cost(table, r[2]) - (rates.cost(table, r[3]) if r[3] else 0.0) if r[2] else 0.0 for r in rows}
    if settled:
        _takings[sid] = (key, out)
    return out


def took_of(sid: str, table: dict, snap: calls.Snapshot | None, settled: bool, st=None) -> dict[str, float] | None:
    """号主收入要的「回复编号 → 照常扣的钱」：统一汇总（st）里有就直接拿它算好的（agg.Rec.took，依据同 _split_rows、含文件大小，
    所以用不着 SETTLE 那条规矩），查不了照旧 _taken。找不到会话文件是 None。snap 见 agg.lookup"""
    from ledger import agg
    if st is not None and sid.startswith("api-") and agg.same_table(st.table, table):
        rec = agg.api_rec(st, sid)
        if rec is not None and rec.took is not None:
            return rec.took
    elif st is not None and agg.same_table(st.table, table):
        try:
            hit = agg.lookup(st, sid, snap)
        except (OSError, ValueError) as e:
            print(f"号主收入：会话 {sid} 读不了：{e}", flush=True)
            return None
        if hit is None:
            return None
        if hit is not agg.MISS and hit.took is not None:
            return hit.took
    if st is not None:
        _led_miss.hit = True   # 给了汇总却照原来的路算：这本账不按人缓存（_ledger_mine）
    return _taken(sid, table, snap, settled)


# 号主 → [调用索引的 order 列表本身, 号和起算时刻, 扫到第几行, 会话 → 记在这些号上的回复编号, 会话 → 它在 order 里最后一行的时刻,
#        会话 → 那些回复编号各自的时刻（余额曲线按时刻排开号主收入用）]，见 _earn_rows
_earn_scan: dict[str, list] = {}
_earn_lock = threading.Lock()
# (号主, 会话) → (算它用的那份 _taken 结果, 回复编号表, 条数, 合计)，见 _earn_sum
_earn_sums: dict[tuple, tuple] = {}


def _earn_rows(name: str, mine: dict) -> list[tuple]:
    """号主收入要的：记在这个号主的号上、起算时刻以后的调用按会话分好 [(会话, 回复编号表, 这次算到第几条, 调用记录里它最后一行的时刻, 各条的时刻表)]，
    会话按第一次出现的先后，和以前每次从头扫出来的一模一样。
    以前每算一次就把调用索引的全部行从头扫一遍，调用多了光这一段就很占全局锁；
    现在每个号主记着扫到哪儿，只扫新增的。调用索引同一代里 order 只往后追加（api_calls.Index.refresh），
    文件变短、从头再读时换成一份新列表：认列表本身（is），不认代次，不会拿新代次配上还没换掉的旧列表；号或起算时刻变了（热重读配置）也从头扫。
    回复编号表之后还会被接着往后追加，所以连同这次的条数一起交出去，用的地方只看前这么多条"""
    order, basis = api_calls.INDEX.order, tuple(sorted(mine.items()))
    with _earn_lock:
        st = _earn_scan.get(name)
        if not st or st[0] is not order or st[1] != basis:
            st = _earn_scan[name] = [order, basis, 0, {}, {}, {}]
        by_sid, last, when = st[3], st[4], st[5]
        end = len(order)
        for ts, mid, acc, sid in itertools.islice(order, st[2], end):
            last[sid] = ts
            if acc in mine and ts >= mine[acc]:
                by_sid.setdefault(sid, []).append(mid)
                when.setdefault(sid, []).append(ts)
        st[2] = end
        return [(sid, mids, len(mids), last[sid], when[sid]) for sid, mids in by_sid.items()]


def _earn_sum(name: str, sid: str, took: dict, mids: list, n: int) -> float:
    """一个会话的前 n 条照常扣的钱加起来。_taken 命中缓存时交回的是同一份结果（同一个对象），条数也没变，合计就和上次一样，
    不用逐条再加；逐条加的先后和以前一样，合计一位不差"""
    hit = _earn_sums.get((name, sid))
    if hit and hit[0] is took and hit[1] is mids and hit[2] == n:
        return hit[3]
    total = sum(took.get(mid, 0.0) for mid in itertools.islice(mids, n))
    _earn_sums[(name, sid)] = (took, mids, n, total)
    return total


def earnings(name: str, snap: calls.Snapshot | None = None, st=None) -> tuple[float, int]:
    """号主的收入（点数，收钱用的单价）：他是号主的那些号从起算时刻以后，所有人照常扣的钱，加上所有人在这些号上下预定付的钱。
    和付钱的人账本里扣掉的是同一份，单价改了、预定撤销了都跟着变。
    第二个数是算不进来的调用有几次：会话文件找不到，不知道扣了多少（取不到不能当成没扣钱）。
    调用记录里有、会话记录里却没有的调用（实际数出过几百次）付钱的人那边也没扣，号主这边同样不算，两边才对得上。snap 见 ledger。"""
    mine = {acc: since for acc, (user, since) in OWNERS.items() if user == name}
    if not mine:
        return 0.0, 0
    table, old = rates.load(price=True), time.time() - SETTLE
    earned, missing = 0.0, 0
    for sid, mids, n, at, _ in _earn_rows(name, mine):
        # 统一汇总还没有（重启后头一阵子）时先问拆分存盘：这个会话的依据和条数都对得上，就是预写时按同样的算法加好的那个数
        if st is None and sid and (got := spentdisk.earned(name, sid, n, table, snap)) is not None:
            earned += got
            continue
        took = took_of(sid, table, snap, at < old, st) if sid else None   # st 见 took_of
        if took is None:
            missing += n
        else:
            earned += _earn_sum(name, sid, took, mids, n)
    for acc, since in mine.items():
        earned += sum(reserve.charged(b) for b in reserve.sold(acc) if b["ts"] >= since) * rates.price_of(acc)
    earned += sum(p for _, p in voice_usage.earned(mine))   # 他号上的语音识别，和账本里扣的是同一份
    return earned, missing


def set_reserve_open(who: Who, account: str, on: bool):
    """号主开关别人在这个号上下新的预定：只有号主自己能开关，查看器账号也不能替别人开关。
    关了只挡别人打开预定面板、下新的单（server.reserve_ctx），号主自己照常订；已有的预定照旧占额度、付调用，一批都不动。
    没存下来就撤回内存里的改动，免得页面上关了、重启后又开着。"""
    if not instance.owns(who.name, account):
        raise HTTPException(403, f"仅 {account} 的号主可开启或关闭预定")
    with _lock:
        old = reserve_closed.get(account)
        if on:
            reserve_closed.pop(account, None)
        else:
            reserve_closed[account] = {"by": who.name, "ts": time.time()}
        try:
            _save(RESERVE_CLOSED_FILE, reserve_closed)
        except HTTPException:
            if old is None:
                reserve_closed.pop(account, None)
            else:
                reserve_closed[account] = old
            raise


def grant(who: Who, name: str, amount: float, note: str) -> dict:
    """查看器账号发额度（负数就是扣回来），一笔一行追加。"""
    need_admin(who)
    if name not in names():
        raise HTTPException(404, f"用户「{name}」不存在")
    if not math.isfinite(amount) or not amount:
        raise HTTPException(400, "请输入非零额度")
    rec = {"ts": time.time(), "user": name, "amount": round(amount, 4), "note": note.strip()[:200], "by": who.name}
    with _lock:
        try:
            with open(GRANTS_FILE, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except OSError as e:
            raise HTTPException(500, f"无法写入 {GRANTS_FILE.name}：{e}")
        grants.append(rec)
    forget_balance(name)
    return rec


# ---------- 额度计划 ----------
# 号主贡献一个号，查看器账号按月给他一笔额度（比如 178 元）。一次发完他很快就用光，别人一阵子缺号，所以分几期发：
# 从开始那一刻发第一期，之后每隔几天到期一期，默认 4 期、每 7 天一期，一个月发完。期数和间隔接口上能改，界面上只填总额和开始日期。
# 开始时刻可以是以前的某一天（比如从他的号上来的那天算起），已经到期的几期建好就算发了。
# 到期不靠定时任务：计划只记一次（PLANS_FILE），账本算账时把已经到期的那几期当成收到的额度并进去（plan_grants），
# 到点自然就进了余额，实例停着、重启都不会漏发或重发。
# 撤销就是当作这个计划没发生过（和别的撤销一个逻辑）：已经发出去的几期一起收回，记录留着、标上撤销。
# 终止是半路停下：终止那一刻已经到期的几期照旧算数，之后的不再发；stopped 记下时刻，到期判断都拿它截断（_plan_cut）。
# 终止过的还能再撤销，那时就全部收回。
PLAN_PARTS, PLAN_DAYS = 4, 7


def _plan_items(p: dict) -> list[dict]:
    """计划的每一期：第几期、到期时刻、金额。按总额均分，最后一期补齐零头，几期加起来正好是总额。"""
    n = p["parts"]
    each = round(p["total"] / n, 4)
    return [{"i": i + 1, "due": p["start"] + i * p["days"] * 86400,
             "amount": each if i < n - 1 else round(p["total"] - each * (n - 1), 4)} for i in range(n)]


def _plan_cut(p: dict, now: float) -> float:
    """到哪个时刻为止到期的几期算发了：平时是此刻，终止了的是终止那一刻（之后到期的不再发）。"""
    st = p.get("stopped")
    return min(now, st["ts"]) if st else now


def plan_grants(name: str, now: float | None = None) -> list[dict]:
    """名下计划里已经发出去的各期，写成和 grants.jsonl 一样的一笔笔（多 plan、part、parts 三个字段），账本把它们和直接发的并在一起。"""
    now = time.time() if now is None else now
    with _lock:
        mine = [(pid, dict(p)) for pid, p in plans.items() if p["user"] == name]
    out = []
    for pid, p in mine:
        if p.get("revoked"):
            continue   # 撤销了就当没发生过，发过的几期也不算
        cut = _plan_cut(p, now)
        for it in _plan_items(p):
            if it["due"] <= cut:
                out.append({"ts": it["due"], "user": name, "amount": it["amount"], "note": p["note"], "by": p["by"],
                            "plan": pid, "part": it["i"], "parts": p["parts"]})
    return out


def plan_view(pid: str, p: dict, now: float | None = None) -> dict:
    """给界面的一份计划：每一期发了没有（done）、不再发了没有（dropped：撤销了就每期都是，终止了就是终止以后才到期的那几期），
    已经发了多少（given）。"""
    now = time.time() if now is None else now
    rv, cut, st = bool(p.get("revoked")), _plan_cut(p, now), p.get("stopped")
    items = [{**it, "done": it["due"] <= cut and not rv, "dropped": rv or bool(st and it["due"] > st["ts"])} for it in _plan_items(p)]
    return {"id": pid, "user": p["user"], "total": p["total"], "parts": p["parts"], "days": p["days"], "start": p["start"],
            "note": p["note"], "by": p["by"], "revoked": p.get("revoked"), "stopped": st, "items": items,
            "given": round(sum(it["amount"] for it in items if it["done"]), 4)}


def plans_of(name: str, current: bool = False) -> list[dict]:
    """某人的计划，新的在前。current 是账号页上给本人看的：撤销了、终止了的不给（已经发的照旧在账本里），
    发完以后再留一期的工夫（最后一期之后再过一个间隔）就不再显示。"""
    now = time.time()
    with _lock:
        mine = [(pid, dict(p)) for pid, p in plans.items() if p["user"] == name]
    out = []
    for pid, p in mine:
        if current and (p.get("revoked") or p.get("stopped") or now > p["start"] + p["parts"] * p["days"] * 86400):
            continue
        out.append(plan_view(pid, p, now))
    out.sort(key=lambda v: -v["start"])
    return out


def grant_plan(who: Who, name: str, total: float, note: str, parts: int = PLAN_PARTS, days: float = PLAN_DAYS,
               start: float | None = None) -> dict:
    """查看器账号建一个额度计划：total 分 parts 期，从 start（不给就是现在）发第一期，之后每 days 天到期一期。
    start 可以是以前，到期了的几期建好就算发了。只能是正数，扣钱用一次发放填负数。"""
    need_admin(who)
    if name not in names():
        raise HTTPException(404, f"用户「{name}」不存在")
    if not math.isfinite(total) or total <= 0:
        raise HTTPException(400, "请输入大于零的总额")
    if not 1 <= parts <= 52:
        raise HTTPException(400, "期数须在 1 到 52 之间")
    if not math.isfinite(days) or not 0 < days <= 366:
        raise HTTPException(400, "间隔天数须大于 0 且不超过 366")
    now = time.time()
    if start is not None and (not math.isfinite(start) or abs(start - now) > 366 * 86400):
        raise HTTPException(400, "开始日期须在一年以内")
    rec = {"user": name, "total": round(total, 4), "parts": parts, "days": days, "start": now if start is None else start,
           "note": note.strip()[:200], "by": who.name, "ts": now}
    with _lock:
        pid = secrets.token_hex(6)
        plans[pid] = rec
        try:
            _save(PLANS_FILE, plans)
        except HTTPException:
            plans.pop(pid, None)   # 没存下来就当没建，免得界面上有、重启后没了
            raise
    forget_balance(name)
    return plan_view(pid, rec, now)


def revoke_plan(who: Who, pid: str) -> dict:
    """撤销计划：当作没发生过，已经发了的几期一起收回，还没到期的不再发；记录留着、标上谁什么时候撤的。没存下来就撤回内存里的改动。"""
    need_admin(who)
    with _lock:
        p = plans.get(pid)
        if not p:
            raise HTTPException(404, "这个额度计划不存在")
        if p.get("revoked"):
            raise HTTPException(400, "这个额度计划已经撤销过了")
        now = time.time()
        p["revoked"] = {"ts": now, "by": who.name}
        try:
            _save(PLANS_FILE, plans)
        except HTTPException:
            p.pop("revoked", None)
            raise
        view = plan_view(pid, p, now)
    forget_balance(p["user"])
    return view


def stop_plan(who: Who, pid: str) -> dict:
    """终止计划：已经发了的几期照旧算数，还没到期的不再发；记录留着、标上谁什么时候终止的。没存下来就撤回内存里的改动。
    和撤销不同，不收回已发的；终止过的还能再撤销（那时就全部收回）。"""
    need_admin(who)
    with _lock:
        p = plans.get(pid)
        if not p:
            raise HTTPException(404, "这个额度计划不存在")
        if p.get("revoked"):
            raise HTTPException(400, "这个额度计划已经撤销了")
        if p.get("stopped"):
            raise HTTPException(400, "这个额度计划已经终止过了")
        now = time.time()
        if all(it["due"] <= now for it in _plan_items(p)):
            raise HTTPException(400, "这个额度计划已经全部发放完了，无需终止")
        p["stopped"] = {"ts": now, "by": who.name}
        try:
            _save(PLANS_FILE, plans)
        except HTTPException:
            p.pop("stopped", None)
            raise
        view = plan_view(pid, p, now)
    forget_balance(p["user"])
    return view


SNAP_TTL = 5   # 算余额时共用的那趟清点（shared_snapshot）沿用几秒
_snap_shared: list = [0.0, None]   # [清点的时刻（monotonic）, calls.Snapshot]
_snap_lock = threading.Lock()


def shared_snapshot() -> calls.Snapshot:
    """账本没给清点时用的一趟清点（all_sessions_snapshot），SNAP_TTL 秒内的沿用。以前不给清点就一个个会话跨用户去问大小、
    找不到的还要把整个环境重列一遍，会话多的人一本账要好几秒；
    带清点快得多，算出来和不带清点的逐项一样。
    清点一趟约 0.2 秒（本进程的 CPU 约 0.06 秒，其余在小助手那边），算余额的人多了每人现清点一趟也不便宜，所以几秒内共用：
    余额本来就 10 秒内沿用（cached_balance），共用的清点最多再晚 SNAP_TTL 秒看到会话文件新写的调用，清点以后才写下记录的会话这几秒里列在 lost。
    账本页（server.my_ledger、admin_ledger）给的是现清点的，不用这一份。"""
    with _snap_lock:   # 正在清点的，后来的等这一趟，不另清点
        if _snap_shared[1] is None or time.monotonic() - _snap_shared[0] > SNAP_TTL:
            _snap_shared[1] = all_sessions_snapshot()
            _snap_shared[0] = time.monotonic()
        return _snap_shared[1]


def _agg_view():
    from ledger import agg
    return agg.view()


def ledger(name: str, snap: calls.Snapshot | None = None, st=None, owned=None) -> dict:
    """一个人的账：收到的每一笔、号主收入（earned，见 earnings）、名下每个会话进账本花了多少、付的预定、余额。没有限量号的实例不记账。
    名下会话的文件找不到的，列在 lost 里（取不到不能当成没花）。
    预定额度（reserve.py）：下单时一次付清（reserved），之后由预定的蓝付掉的那部分调用不再扣钱（covered，从花掉里减掉）。
    covered 按名下各会话逐次调用算（这次调用有几成由预定付了 × 它现在按单价算的花费），和花费同一份调用、同一份单价：
    单价重新拟合、会话换了主人、号后来才改成限量号，减掉的都跟着花费走，不会多减或少减。
    snap：一次清点好的所有会话文件（all_sessions_snapshot），给了就从里面找文件、查大小；不给就用几秒内共用的那趟（shared_snapshot）。
    同一个人的账正在算就等那一份（_heavy）：等到的和自己算是同一刻的账，只是开始算的时刻早一点（最多早算一本账的工夫）；
    发额度、下单、撤单以后（forget_balance）换一代，之后来的不会等到那以前开始算的那份。每人拿到的是各自的一份拷贝，改了不影响别人。
    统一汇总（agg.view，st 不给就自己取）在的时候不排队、当场算：每个会话的四个数从汇总里拿，一个人几千个会话也是毫秒级；
    给了 snap 就按它逐条核对依据（账本页、下单要现清点的），对不上的那几个会话当场现算。sessions 里每一条都是这次新建的，只拷别的几样。
    owned 是 _owned_all() 按人分好的名下会话和收到的额度（余额看板、用户表一次算所有人时给，见那里）"""
    st = _agg_view() if st is None else st
    if st is not None:
        # 不带清点、不带分好的名下会话的（身份接口、余额）按人缓存（_ledger_mine）；每条会话也拷一份，缓存的那份不让调用的地方改到
        led = _ledger_mine(name, st) if snap is None and owned is None else _ledger_now(name, snap, st, owned)
        return {**led, "grants": copy.deepcopy(led["grants"]), "batches": copy.deepcopy(led["batches"]), "lost": list(led["lost"]),
                "sessions": [dict(s) for s in led["sessions"]]}
    # 带不带清点分开排：账本页、下单给的是现清点的，不去等一份用共用清点（可能早几秒）在算的
    key = ("ledger", name, _ledger_gen.get(name, 0), platform_costs.version(), snap is None)
    return copy.deepcopy(_heavy(key, lambda: _ledger_now(name, snap, None, owned)))


_ledger_gen: dict[str, int] = {}   # 人 → 第几代账（forget_balance 加一）

# 人 → (依据, 汇总第几趟, 这本账用到的会话编号, 账)：身份接口、余额（cached_balance）每次要整本账，查看器账号一本账要在汇总里查两万多个会话
# （一次约 250 毫秒）。依据（_led_basis）一样、汇总从那一趟到现在换过的会话（agg.changed_since）和这本账用到的会话不沾边，
# 账就和重算一样，直接给；算的时候有会话在汇总里查不了、照原来的路现算了（_led_miss），这本账不记
_led: dict[str, tuple] = {}
_led_miss = threading.local()


# 依据的写法版本：放在原来放配置对象（instance._conf）的位置，各项的下标不变（_ledger_mine 按下标取他是号主的号和外部接口会话），
# 热补丁换 _led_basis 时新旧写法交替也取得对；以后依据换了写法就加一，记住的旧账一律对不上、各重算一次
_LED_FORMAT = 2


class _SameTable:
    """按人缓存账本的依据里放单价表用它包一层，比的时候按 agg.same_table 比、不按对象比：热加 API 号、原生号时 instance.reload
    清空单价表重建（rates._tables.clear()），新表只多了还没有调用的号自己的价，谁的账都不变（与统一汇总口径一致）；
    按对象比的话，加一个号所有人记住的账本都要作废重算"""
    __slots__ = ("table",)

    def __init__(self, table):
        self.table = table

    def __eq__(self, other):
        from ledger import agg
        return isinstance(other, _SameTable) and agg.same_table(self.table, other.table)

    __hash__ = None


def _led_basis(name: str, st) -> tuple:
    """按人缓存的账本除了汇总里各会话的那一条以外用到的全部东西（先读到最新再取，同 _ledger_now 开头）：
    汇总的全局依据和单价表、这个人第几代账（发额度、下单、撤单）、会话登记和独立环境登记的版本、额度计划已经到期的各期、
    预定的批（下单、撤销、读进别的进程写的）、他是号主的号和调用索引读到哪儿（号主收入）、他的外部接口会话和它们此刻的依据、
    语音识别记了几次（自己的；是号主时连同别人的，见 voice_usage.version）。
    配置不放进依据：热重读对已有的号只认下架、到期、额度倍数和几样开关，账本用不到；账本用到的限量号名单、号主、GPT 号只在加新号时变，
    新号还没有调用，谁的账都不变。名单变动波及已有调用时全局依据（agg._paid_version）会变，号主的号在 mine 里。以前放的是配置对象，
    热重读每次都换掉它（什么都没认下也换），同步脚本跑一次，所有人记住的账本就都作废；那个位置现在放依据的写法版本（_LED_FORMAT）"""
    refresh_calls()
    ext = api_usage.external_sessions(name)
    mine = tuple(sorted((acc, since) for acc, (user, since) in OWNERS.items() if user == name))
    order = api_calls.INDEX.order
    from ledger import agg
    return (st.glob, _SameTable(st.table), _SameTable(rates.load(price=True)), _LED_FORMAT, _ledger_gen.get(name, 0), _owners_ver, isolation.VERSION,
            tuple((g["plan"], g["part"]) for g in plan_grants(name)), len(reserve.batches), len(reserve.dropped), len(reserve.cancelled),
            mine, (id(order), len(order)) if mine else None, tuple((sid, agg._basis(sid)) for sid in ext),
            voice_usage.version(name, bool(mine)))


def _ledger_mine(name: str, st) -> dict:
    """_ledger_now(name, None, st, None)，按人缓存（见 _led）。核对：tests/check_me_cache.py"""
    from ledger import agg
    basis = _led_basis(name, st)
    hit = _led.get(name)
    if hit is not None and hit[0] == basis and (ch := agg.changed_since(hit[1], st.trip)) is not None and ch.isdisjoint(hit[2]):
        return hit[3]
    _led_miss.hit = False
    led = _ledger_now(name, None, st, None)
    if not _led_miss.hit:
        with _lock:
            used = {sid for sid, rec in owners.items() if rec["owner"] == name} if PAID else set()
        used.update(sid for sid, *_ in basis[13])
        if basis[11]:
            used.update(r[0] for r in _earn_rows(name, dict(basis[11])))
        _led[name] = (basis, st.trip, used, led)
    return led


def _owned_all() -> tuple[dict, dict]:
    """余额看板、用户表一次算所有人的账：名下会话（只在有限量号时要）和收到的额度先按人分好，交给各人的 ledger（owned）。
    分出来的和 _ledger_now 里逐人筛的一样，先后也一样；以前每人各把全部会话（几万个）和全部发放过一遍，几十个人就是上百万次"""
    sids, got = defaultdict(list), defaultdict(list)
    with _lock:
        if PAID:
            for sid, rec in owners.items():
                sids[rec["owner"]].append(sid)
        for g in grants:
            got[g["user"]].append(g)
    return sids, got


def _ledger_now(name: str, snap: calls.Snapshot | None, st=None, owned=None) -> dict:
    """st 是统一汇总（agg.view）：给了就从它拿每个会话的四个数和号主收入要的明细（agg.lookup；给了别的 snap 就按它逐条核对依据），
    查不了的那几个照旧现算；没给就和以前一样逐个会话算。owned 见 ledger"""
    from ledger import agg
    refresh_calls()
    table = rates.load(price=True)   # 收钱用的单价（乘过 rates.PRICE，GPT 模型再打折）
    if st is not None and not agg.same_table(st.table, table):
        st = None   # 单价表刚换、换的地方碰到已有的调用（同 agg.view），那一份是按旧单价算的
    if owned is not None:
        mine, sids = list(owned[1].get(name, ())), list(owned[0].get(name, ()))
    else:
        with _lock:
            mine = [g for g in grants if g["user"] == name]
            sids = [sid for sid, rec in owners.items() if rec["owner"] == name] if PAID else []
    mine = sorted(mine + plan_grants(name), key=lambda g: g["ts"])   # 额度计划已经到期的各期，和直接发的按时间排在一起
    need = bool(sids) or any(u == name for u, _ in OWNERS.values())   # 名下有会话、或者是号主（earnings 要找别人的会话）才要清点
    if st is not None:
        if snap is None:
            snap = st.snap   # 汇总自己那次清点：不用核对，查不了的那几个也按它现算
        elif need:
            api_usage.STORE.refresh()   # 按给的清点核对依据要看回环记录的版本
    elif snap is None and need:
        snap = shared_snapshot()
    sessions, lost = [], []
    for sid in sids:
        hit = agg.MISS
        try:
            if st is not None:
                hit = agg.lookup(st, sid, snap)
                if hit is not None and hit is not agg.MISS and hit.cost is None:
                    hit = agg.MISS   # 汇总里没算出来的照原来的路算（会照原样报错）
                if hit is agg.MISS:
                    _led_miss.hit = True   # 照原来的路现算了：这本账不按人缓存（_ledger_mine）
            path = calls.find_in(snap, sid) if hit is agg.MISS else hit
        except (OSError, ValueError) as e:
            # 会话所在的独立环境读不了（比如系统用户的登记没了），或者环境已经删掉、会话登记还指着它
            # （isolation.for_sid 报登记不一致，比如删掉重建过）：和找不到一样列进 lost、日志里写明原因，
            # 不能让一个环境出错把整本账连同确认身份一起拖垮
            print(f"账本：{name} 的会话 {sid} 读不了：{e}", flush=True)
            path = None
        if not path:
            lost.append(sid)
            continue
        points, cov, unrated, unknown = session_cost(path, table, snap) if hit is agg.MISS else hit.cost
        if points or unrated:
            sessions.append({"sid": sid, "points": points, "covered": cov, "unrated": unrated, "unknown": unknown})
    for sid in api_usage.external_sessions(name):
        rec = agg.api_rec(st, sid) if st is not None else None   # 外部接口的会话也在汇总里，依据对得上才用
        if st is not None and (rec is None or rec.cost is None):
            _led_miss.hit = True
        points, cov, unrated, unknown = (rec.cost if rec is not None and rec.cost is not None
                                         else _cost_of_spending(_sum_rows(api_rows(sid)), table))
        if points or unrated:
            sessions.append({"sid": sid, "source": "api", "points": points, "covered": cov,
                             "unrated": unrated, "unknown": unknown})
    # 语音识别（DeepSeek 按时长）不在哪个会话里，合成一条，账本页上写「语音输入」（ledger.routes.with_titles）
    if voice := voice_usage.charges(name):
        sessions.append({"sid": "voice", "source": "voice", "points": sum(p for _, p in voice), "covered": 0.0,
                         "unrated": 0, "unknown": 0})
    sessions.sort(key=lambda s: -s["points"])
    covered = sum(s["covered"] for s in sessions)   # table 已经乘过 rates.PRICE
    batches = reserve.paid_batches(name)
    # 预定记的是按单价算的点数，收钱时和花费一样乘收钱比例（GPT 号再打折，rates.price_of；价格改了，以前的预定也按新价格算）
    # 查看器账号撤销了的批只收没退的那部分（reserve.charged）
    reserved = sum(reserve.charged(b) * rates.price_of(b["account"]) for b in batches)
    granted, spent = sum(g["amount"] for g in mine), sum(s["points"] for s in sessions) - covered
    earned, unearned = earnings(name, snap, st)
    return {"name": name, "granted": granted, "earned": earned, "unearned": unearned, "spent": spent,
            "balance": granted + earned - spent - reserved,
            "covered": covered, "reserved": reserved, "batches": batches[::-1],
            "unrated": sum(s["unrated"] for s in sessions), "unknown": sum(s["unknown"] for s in sessions),
            "lost": lost, "grants": mine[::-1], "sessions": sessions}


_bal: dict[str, tuple[float, dict]] = {}   # 人 → (算的时刻, {余额 balance, 累计花掉 spent})


def _brief(led: dict) -> dict:
    """整本账里 cached_balance、cached_spent 要的两个数。花掉和账本页一样，算上下预定付的"""
    return {"balance": led["balance"], "spent": led["spent"] + led["reserved"]}


# 余额沿用多久（秒）。余额只用来判断能不能用限量号（还有对外接口的预算、二次元开不开），有钱到没钱很少来回变，
# 晚一点看到最多让人多透支一阵子的用量，不值得每 10 秒整本账重算（普通人 10 分钟）。
# 号主（OWNERS 里的人，主要是查看器账号这边）一天算一次：他的账要连带算号主收入，最贵（多用户实例上曾占主进程三成多的时间），又不会去拦他。
# 号主用自己的号本来就不看余额（quota.can_pay 的 owns）。发额度、下单、撤单以后 forget_balance 照旧立刻清掉，不等这么久。
BAL_TTL, BAL_TTL_OWNER = 600.0, 86400.0


def _cached(name: str) -> dict:
    hit = _bal.get(name)
    ttl = BAL_TTL_OWNER if any(u == name for u, _ in OWNERS.values()) else BAL_TTL
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    b = _brief(ledger(name))
    _bal[name] = (time.time(), b)
    return b


def cached_balance(name: str) -> float:
    """余额，BAL_TTL（号主 BAL_TTL_OWNER）内沿用上次算的：能不能用限量号（打开页面时的设置接口、预测拦截的每个工具结果）都要问，账本整份重算太贵。
    发额度、下单付钱以后由 forget_balance 立刻清掉，不等到时。"""
    return _cached(name)["balance"]


def cached_spent(name: str) -> float:
    """累计花掉多少（点，进账本的花费加下预定付的），和 cached_balance 同一份、同样沿用（BAL_TTL）：
    设置里二次元没切过的人按它定开不开（server.used_features），打开页面时设置接口要问。"""
    return _cached(name)["spent"]


def forget_balance(name: str | None):
    _bal.pop(name, None)
    with _flights_lock:
        _ledger_gen[name] = _ledger_gen.get(name, 0) + 1


def me_info(who: Who) -> dict:
    """界面上那行身份：是谁、是不是查看器账号、余额（只在有限量号或收到过额度时才有意义，前端自己决定显不显示）。"""
    # promo：限时特惠（号 → {from, until, factor, label}），前端按它挂标签、算气泡上的花费；
    # autoPromo：自动特惠（号 → {factor, label, windows}，reserve.auto_promo_view），用法一样
    # 号主自己定的折扣（reserve.owner_promo_view）和限时特惠同一个样子，并进 promo 一起给，前端不用另外认
    # overdraft：他自己的透支线（overdraft_of），前端拿它先提示限量号还能不能用
    promo = {a: list(ps) for a, ps in PROMO.items()}
    for a, segs in reserve.owner_promo_view().items():
        base = agy_pool.base_of(a)   # 反重力号的池键（号主给两个池各定了折扣）：并上号名的限时特惠，前端有池键就按池找（points.js）
        promo[a] = promo.get(a, list(PROMO.get(base, ())) if base != a else []) + segs
    out = {"name": who.name, "admin": who.admin, "multi": MULTI, "stale": who.stale, "paid": sorted(PAID),
           "paidSince": PAID_SINCE, "guestName": GUEST_NAME, "overdraft": overdraft_of(who.name), "promo": promo,
           "autoPromo": reserve.auto_promo_view(), "priceSteps": PRICE_STEPS,
           # names：改过名字的人（注册名 → 显示的名字），前端画名字时查它；只给登录了的人
           "names": display_map() if who.name else {}}
    for label in ("promo", "autoPromo"):
        values = out[label]
        out[label] = {**values, **{name: values[e["account"]] for name, e in instance.API_ENTRIES.items()
                                  if e["account"] in values}}
    if who.name:
        led = ledger(who.name)
        _bal[who.name] = (time.time(), _brief(led))   # 刚算的整本账，顺手给 cached_balance、cached_spent 用
        # owns：他是号主的号，账号表上挂「我的」，这些号用起来不按余额拦（paid_why）
        # avatar：头像的版本，没传过是空字符串（见 set_avatar）；旧后端不给，前端就没有换头像这一项
        # plans：还在发的额度计划，账号页上画进度条（plans_of 的 current）；旧后端不给，前端就不画
        out.update(balance=led["balance"], unrated=led["unrated"], granted=led["granted"], newUser=is_new(who.name),
                   # 原生反重力号不在号表里，另从 NATIVE 列，本轮额度里号主才有它两个池的折扣条
                   owns=sorted(a for a in {*instance.ACCOUNTS, *instance.NATIVE} if instance.owns(who.name, a)), avatar=avatar(who),
                   plans=plans_of(who.name, current=True))
    return out


def board(since: float | None = None) -> list[dict]:
    """余额看板：谁都能看，查看器账号不列；按余额从多到少排，一样多按名字。余额降到各自透支线（overdraft_of）的标出来（限量号已经用不了）。
    带上注册时间，since 不为 None 时再带上每人这个时刻以后的用量（recent，同 roster）和屏幕时间（screen，口径同用量统计页），换别的排法由前端做。"""
    # 统一汇总在就全从它拿（最多晚几秒，同 cached_balance 的口径），不另清点；不在才一次清点，所有人的账都从这里找文件、查大小（见 all_sessions_snapshot）
    st = _agg_view()
    snap = st.snap if st is not None else all_sessions_snapshot()
    recent = recent_by_owner(since, snap, st) if since is not None else {}
    # 屏幕时间排行（stats.screen_minutes）：每人 screen = {min, unread[, measErr]}；算不出来不能让看板打不开，
    # 也不能当成 0 分钟，每人带上 {error}，页面照实写。stats 自己 import 了 users，所以在这里才 import
    scr = None
    if since is not None:
        from ledger import stats
        try:
            s = stats.screen_minutes((time.time() - since) / 60)
            scr = lambda n: {"min": s["min"].get(n, 0.0), "unread": s["unread"], **({"measErr": s["measErr"]} if "measErr" in s else {})}
        except Exception as e:
            print(f"余额看板的屏幕时间没算出来：{e!r}", flush=True)
            scr = lambda n, e=e: {"error": f"屏幕时间没算出来：{e}"}
    out, owned = [], _owned_all()
    for n in names():
        if n in ADMINS:
            continue
        led = ledger(n, snap, st, owned)
        # 花掉的连付预定的钱一起算（下了单钱就花掉了），收到的连号主收入一起算，收到 − 花掉 = 余额
        out.append({"name": n, "ts": users.get(n, {}).get("ts"), "granted": led["granted"] + led["earned"], "balance": led["balance"],
                    "spent": led["spent"] + led["reserved"], "blocked": MULTI and led["balance"] <= overdraft_of(n),
                    **({"recent": recent.get(n, {"all": {}, "paid": {}, "blue": {}, "bought": 0.0}), "screen": scr(n)} if since is not None else {})})
    out.sort(key=lambda u: (-u["balance"], u["name"]))
    return out


def roster(since: float | None = None) -> dict:
    """查看器账号看的用户列表：每人的注册时间和账。since 不为 None 时每人再带上这个时刻以后的用量（recent，格式同 spending），
    无主会话的那份单独放在 orphan（单用户实例没有无主会话）。"""
    st = _agg_view()   # 同余额看板：统一汇总在就全从它拿，不在才一次清点往下传
    snap = st.snap if st is not None else all_sessions_snapshot()
    recent = recent_by_owner(since, snap, st) if since is not None else {}
    out, shared, owned = [], shared_users(), _owned_all()
    for n in names():
        led = ledger(n, snap, st, owned)
        out.append({"name": n, "ts": users.get(n, {}).get("ts"), "admin": n in ADMINS or not MULTI, "newUser": is_new(n, shared),
                    "overdraft": users.get(n, {}).get("overdraft"),   # 单独设的透支线（点），None 是没设、按默认的 OVERDRAFT
                    **{k: led[k] for k in ("balance", "unrated")}, "granted": led["granted"] + led["earned"],   # 同余额看板
                    "spent": led["spent"] + led["reserved"],
                    "grants": led["grants"], "plans": plans_of(n),
                    "recent": recent.get(n, {"all": {}, "paid": {}, "blue": {}, "bought": 0.0})})
    return {"users": out, "orphan": recent.get(None, {"all": {}, "paid": {}, "blue": {}}) if MULTI else None, "overdraft": OVERDRAFT}
