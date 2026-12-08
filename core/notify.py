"""完工提醒：会话一轮做完了，提醒会话所属用户。
页面在前台时，网页左上角分身药丸右边出一颗药丸（js/notify.js，正看着的那个会话不提醒）；页面在后台时弹系统通知：
- Chrome、火狐：Web Push。这台设备在「本机偏好」里打开「后台完工通知」时订阅（static/sw.js 收推送、弹通知）。服务器把事件加密
  （RFC 8291，aes128gcm）、带上 VAPID 签名（RFC 8292），发给浏览器厂商的推送服务（Chrome 是谷歌的 FCM，火狐是 Mozilla 的），
  经这一组的上游代理出网（谷歌的要代理）；手机那头连不连得上推送服务这里管不了，订阅时发一条测试通知让人自己看。
- 安卓客户端壳：WebView 里没有 Web Push，常驻服务经 /api/notify/wait 长轮询拿事件、自己弹系统通知，不经第三方推送服务。
- 别的（iPhone 上的浏览器、局域网 http 地址这类不是安全上下文的页面）：没有后台通知。
前台、后台按设备分：订阅了的页面切前台、后台时报上来（presence，在前台时每分钟再报一次），在前台的设备不推（药丸管，免得重复）；
安卓壳自己知道在不在前台。只提醒顶层会话：分身、子会话做完了汇报会转回父会话，父会话那一轮做完再提醒；
只提醒有网页标签页的对话（包装 SDK 的会话、会话摘要这类没有标签页）。
事件只在内存里留每人最近 EV_KEEP 条（重启就清；编号按毫秒时刻起，重启后照样往上长，长轮询接得上），
订阅存在数据目录 notify_subs.json，VAPID 钥匙存在数据目录 notify_vapid.pem（只给实例自己的系统用户读）。"""
import asyncio
import base64
import hashlib
import hmac
import json
import os
import re
import struct
import threading
import time
from collections import defaultdict, deque
from urllib.parse import urlsplit

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi import HTTPException

from core import diskq, instance, runtime
from core.instance import DATA
from core.push import send
from core.side import side_conns
from core.tabs import sub_interim, titles
from family import subsessions
from ledger import users

EV_KEEP = 50          # 每人在内存里留最近几条：安卓壳断开一阵再连上能补上这么多
HOLD = 25             # 长轮询最多挂多久（秒）：比 cloud 上 nginx 转发的读超时短，不让它先把连接掐了
FG_FRESH = 150        # 页面报了「在前台」以后多久没再报就当它不在前台了（页面在前台时每 60 秒报一次，见 js/notify.js）
TTL = 12 * 3600       # 设备离线时推送服务替它留多久
BODY_MAX = 80         # 通知正文最多几个字
SUBS_FILE = DATA / "notify_subs.json"
KEY_FILE = DATA / "notify_vapid.pem"
VAPID_SUB = str(instance._conf.get("share_url") or instance._conf.get("pc_setup_url") or "https://localhost")   # VAPID 里的联系方式（推送服务有事找谁）：写查看器的公网入口
# 只往浏览器厂商的推送服务发：订阅里的地址是页面交上来的，不限的话谁都能让服务器经代理往任意地址发请求
PUSH_HOSTS = ("fcm.googleapis.com", ".push.services.mozilla.com", ".notify.windows.com", ".push.apple.com")
KIND_TEXT = {"done": "做完了", "error": "出错停下了", "limit": "停在额度上了"}

events: dict[str, deque] = defaultdict(lambda: deque(maxlen=EV_KEEP))   # 人 → 最近的事件（旧的在前）
_wake: dict[str, asyncio.Event] = {}   # 人 → 正在长轮询的那几个在等的信号，来了事件就放开、换新的
_last_id = 0
_tasks: set = set()   # 在发的推送（留着引用，免得任务被回收）

try:
    subs: dict[str, dict[str, dict]] = json.loads(SUBS_FILE.read_text())   # 人 → 订阅地址 → {keys, ua, at}
    subs_err = ""
except FileNotFoundError:
    subs, subs_err = {}, ""
except (OSError, ValueError) as e:
    # 读不出来不能当成没有：当成空的，下次一存就把别人的订阅全冲掉了。停用订阅，说清楚
    subs, subs_err = {}, f"订阅记录 {SUBS_FILE} 读不出来（{type(e).__name__}: {e}），后台完工通知先停用"
    print(f"[完工提醒] {subs_err}", flush=True)
presence: dict[str, tuple[bool, float]] = {}   # 订阅地址 → (页面在不在前台, 报上来的时刻)，只在内存里


def _next_id() -> int:
    global _last_id
    _last_id = max(_last_id + 1, int(time.time() * 1000))
    return _last_id


def _brief(text: str) -> str:
    """回复开头一截当通知正文：代码块整段不要，链接、图片只留字，去掉 Markdown 的记号、合并空白，截到 BODY_MAX 个字"""
    t = re.sub(r"```.*?(```|$)", " ", text or "", flags=re.S)
    t = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", t)
    t = re.sub(r"[*_`#>|~]+", "", t)
    t = re.sub(r"\s+", " ", t).strip()
    return t[:BODY_MAX] + ("…" if len(t) > BODY_MAX else "")


def turn_ended(tab, kind: str, reply: dict | None):
    """网页对话一轮结束（accounts.routes.after_turn、反重力的 acp_viewer.after_round 调，在事件循环里）：
    是顶层会话就记一条事件，推给所属用户开着的页面（药丸），叫醒客户端长轮询，给不在前台的订阅设备发网页推送。
    tab 是这个会话的标签页（没有就不提醒）；kind：done 做完了、error 出错停下、limit 停在额度上；reply 是驱动的 last_reply。
    哪一步出错都只记一行，不耽误一轮结束别的收尾"""
    try:
        if tab is None:
            return
        sid = tab.sid
        owner = users.owner_of(sid)
        if not owner or users.is_archived(sid) or subsessions.parent_of(sid):
            return
        reply = reply or {}
        # 做完了引最后的回复；出错、额度停下的引停下前说的最后一段（said，不带那条报错）
        said = _brief((reply.get("text") if kind == "done" else reply.get("said")) or reply.get("text") or "")
        head = KIND_TEXT.get(kind, KIND_TEXT["done"])
        ev = {"id": _next_id(), "sid": sid, "kind": kind if kind in KIND_TEXT else "done",
              "title": titles.get(tab.id) or sub_interim(sid) or tab.session.info.get("title") or "",
              "body": f"{head}：{said}" if said else head, "t": round(time.time(), 3)}
        events[owner].append(ev)
        if w := _wake.pop(owner, None):
            w.set()
        msg = json.dumps({"done": ev}, ensure_ascii=False)
        for queue, me in list(side_conns.items()):   # 开着的页面（带 side=1 的推送连接）
            if me.name == owner:
                send(queue, msg)
        if subs.get(owner):
            task = asyncio.get_running_loop().create_task(_push_all(owner, ev))
            _tasks.add(task)
            task.add_done_callback(_tasks.discard)
    except Exception as e:
        print(f"[完工提醒] 会话 {getattr(tab, 'sid', '?')} 这一轮的提醒没发出去：{type(e).__name__}: {e}", flush=True)


# ---------- 安卓壳的长轮询 ----------

def latest(owner: str) -> int:
    """此刻的编号：从这里往后等就是只要以后的"""
    q = events.get(owner)
    return max(q[-1]["id"] if q else 0, _last_id, int(time.time() * 1000))


async def wait(owner: str, after: int) -> dict:
    """编号比 after 新的事件；没有就挂着等，最多 HOLD 秒。after 不大于 0 是刚连上：不补以前的，只交回此刻的编号"""
    if after <= 0:
        return {"events": [], "last": latest(owner)}
    end = time.monotonic() + HOLD
    while True:
        got = [e for e in events.get(owner, ()) if e["id"] > after]
        if got or time.monotonic() >= end or (runtime.server and runtime.server.should_exit):
            return {"events": got, "last": max([after] + [e["id"] for e in got])}
        sig = _wake.setdefault(owner, asyncio.Event())
        try:   # 每秒醒一次看服务器要不要关：挂着的长轮询不能拖住关服务
            await asyncio.wait_for(sig.wait(), min(1.0, max(0.05, end - time.monotonic())))
        except asyncio.TimeoutError:
            pass


# ---------- 网页推送的订阅和前后台 ----------

def _b64u(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _unb64u(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _host_ok(endpoint: str) -> bool:
    u = urlsplit(endpoint)
    host = (u.hostname or "").lower()
    return u.scheme == "https" and any(host == h.lstrip(".") or (h.startswith(".") and host.endswith(h)) for h in PUSH_HOSTS)


def _save():
    diskq.rewrite(SUBS_FILE, json.dumps(subs, ensure_ascii=False))   # 写不进去由写盘线程在服务输出里说


def add(owner: str, sub: dict, ua: str) -> str:
    """登记一台设备的订阅（页面打开开关、每次打开页面核对时交上来，PushSubscription.toJSON()），交回订阅地址。
    同一个地址原来登记在别人名下（这台设备换了账号登录）就挪过来"""
    if subs_err:
        raise HTTPException(503, subs_err)
    ep, keys = str(sub.get("endpoint") or ""), sub.get("keys") or {}
    if not _host_ok(ep):
        raise HTTPException(400, f"这不是认得的浏览器推送服务地址：{urlsplit(ep).hostname or ep[:60]}")
    try:
        if len(_unb64u(keys["p256dh"])) != 65 or len(_unb64u(keys["auth"])) != 16:
            raise ValueError("长度不对")
    except (KeyError, TypeError, ValueError) as e:
        raise HTTPException(400, f"订阅里的加密钥匙不对（{type(e).__name__}: {e}）") from None
    changed = False
    for name, mine in subs.items():
        if name != owner and mine.pop(ep, None):
            changed = True
    old = subs.get(owner, {}).get(ep)
    rec = {"keys": {"p256dh": keys["p256dh"], "auth": keys["auth"]}, "ua": (ua or "")[:200], "at": (old or {}).get("at") or round(time.time())}
    if old != rec:
        subs.setdefault(owner, {})[ep] = rec
        changed = True
    if changed:
        _save()
    return ep


def drop(owner: str, endpoint: str) -> bool:
    if (mine := subs.get(owner)) and mine.pop(endpoint, None):
        presence.pop(endpoint, None)
        if not mine:
            subs.pop(owner, None)
        _save()
        return True
    return False


def set_presence(owner: str, endpoint: str, fg: bool) -> bool:
    """页面报上来的前台、后台（只认这个人登记过的订阅）。交回认没认"""
    if endpoint in subs.get(owner, {}):
        presence[endpoint] = (fg, time.time())
        return True
    return False


def _in_front(endpoint: str, now: float) -> bool:
    p = presence.get(endpoint)
    return bool(p and p[0] and now - p[1] < FG_FRESH)


# ---------- 网页推送：VAPID 签名和加密 ----------

_key_lock = threading.Lock()
_key = None
_jwt: dict[str, tuple[str, float]] = {}   # 推送服务的源 → (签好的令牌, 到期时刻)


def _vapid():
    """服务器的 VAPID 钥匙（P-256）：没有就生成一把存进数据目录，只给实例自己的系统用户读。浏览器订阅时认的是它的公钥，换了钥匙以前的订阅全都作废"""
    global _key
    with _key_lock:
        if _key is None:
            try:
                fd = os.open(KEY_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                _key = serialization.load_pem_private_key(KEY_FILE.read_bytes(), None)
            else:
                k = ec.generate_private_key(ec.SECP256R1())
                with os.fdopen(fd, "wb") as f:
                    f.write(k.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
                _key = k
        return _key


def public_key() -> str | None:
    """给页面订阅用的服务器公钥（/api/config 的 notify）。只读实例不发推送、订阅记录读不出来时都给 None，页面不出开关"""
    if runtime.config.readonly or subs_err:
        return None
    try:
        return _b64u(_vapid().public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint))
    except (OSError, ValueError) as e:
        print(f"[完工提醒] VAPID 钥匙 {KEY_FILE} 取不到：{type(e).__name__}: {e}", flush=True)
        return None


def _auth(endpoint: str) -> str:
    """VAPID 的 Authorization 头（RFC 8292）：给这个推送服务签一个 12 小时的令牌（ES256），快到期前一小时换新的"""
    u = urlsplit(endpoint)
    aud = f"{u.scheme}://{u.netloc}"
    tok, exp = _jwt.get(aud, ("", 0))
    if exp - time.time() < 3600:
        exp = int(time.time()) + 12 * 3600
        head = _b64u(b'{"typ":"JWT","alg":"ES256"}')
        body = _b64u(json.dumps({"aud": aud, "exp": exp, "sub": VAPID_SUB}, separators=(",", ":")).encode())
        r, s = decode_dss_signature(_vapid().sign(f"{head}.{body}".encode(), ec.ECDSA(hashes.SHA256())))
        tok = f"{head}.{body}.{_b64u(r.to_bytes(32, 'big') + s.to_bytes(32, 'big'))}"
        _jwt[aud] = (tok, exp)
    return f"vapid t={tok}, k={public_key()}"


def _hmac(key: bytes, msg: bytes) -> bytes:
    return hmac.new(key, msg, hashlib.sha256).digest()


def encrypt(payload: bytes, p256dh: str, auth: str, salt: bytes | None = None, server_key=None) -> bytes:
    """按 RFC 8291 加密推送内容（Content-Encoding: aes128gcm，一条记录）：
    服务器临时钥匙和设备公钥做 ECDH，经设备的 auth 密钥和随机盐两步 HKDF 得出内容密钥和随机数。
    salt、server_key 只给测试用（对 RFC 8291 附录 A 的例子）"""
    ua_pub, secret = _unb64u(p256dh), _unb64u(auth)
    ua_key = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), ua_pub)
    as_key = server_key or ec.generate_private_key(ec.SECP256R1())
    as_pub = as_key.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    shared = as_key.exchange(ec.ECDH(), ua_key)
    ikm = _hmac(_hmac(secret, shared), b"WebPush: info\x00" + ua_pub + as_pub + b"\x01")
    salt = salt or os.urandom(16)
    prk = _hmac(salt, ikm)
    cek = _hmac(prk, b"Content-Encoding: aes128gcm\x00\x01")[:16]
    nonce = _hmac(prk, b"Content-Encoding: nonce\x00\x01")[:12]
    body = AESGCM(cek).encrypt(nonce, payload + b"\x02", None)   # 0x02：最后一条记录的分隔符，不另外补零
    return salt + struct.pack("!I", 4096) + bytes([len(as_pub)]) + as_pub + body


def _client() -> httpx.AsyncClient:
    port = instance.DEFAULT_PROXY_PORT   # 这一组的上游代理：Chrome 的推送服务在谷歌，要经代理
    return httpx.AsyncClient(proxy=f"http://127.0.0.1:{port}" if port else None, timeout=20, trust_env=False)


async def _deliver(client: httpx.AsyncClient, owner: str, endpoint: str, payload: bytes, topic: str | None) -> str | None:
    """发一条，交回没发成的原因（发成了是 None）。推送服务说这个订阅没了（404、410）就删掉它"""
    sub = subs.get(owner, {}).get(endpoint)
    if not sub:
        return "这台设备的订阅已经不在了"
    try:
        headers = {"TTL": str(TTL), "Urgency": "high", "Content-Encoding": "aes128gcm",
                   "Content-Type": "application/octet-stream", "Authorization": _auth(endpoint)}
        if topic:   # 同一个会话还没送到的那条被新的顶掉，设备离线一阵回来不会一下子弹好几条同一个会话的
            headers["Topic"] = topic
        r = await client.post(endpoint, content=encrypt(payload, sub["keys"]["p256dh"], sub["keys"]["auth"]), headers=headers)
    except (httpx.HTTPError, OSError, ValueError, KeyError) as e:
        why = f"连不上推送服务（{type(e).__name__}: {e}）"
    else:
        if r.status_code in (200, 201, 202):
            return None
        if r.status_code in (404, 410):
            drop(owner, endpoint)
            why = f"推送服务说这台设备的订阅已经失效（{r.status_code}），已删掉，要在那台设备上重新打开"
        else:
            why = f"推送服务回了 {r.status_code}：{r.text[:200]}"
    print(f"[完工提醒] 给 {owner} 的一台设备（{urlsplit(endpoint).hostname}）推送没成：{why}", flush=True)
    return why


def _payload(ev: dict) -> bytes:
    return json.dumps({k: ev.get(k) for k in ("id", "sid", "kind", "title", "body", "t")}, ensure_ascii=False).encode()


async def _push_all(owner: str, ev: dict):
    now = time.time()
    targets = [ep for ep in list(subs.get(owner, {})) if not _in_front(ep, now)]
    if not targets:
        return
    payload, topic = _payload(ev), _b64u(hashlib.sha256(ev["sid"].encode()).digest()[:16])
    async with _client() as c:
        for ep in targets:
            await _deliver(c, owner, ep, payload, topic)


async def test(owner: str, endpoint: str) -> str | None:
    """刚打开开关：给这台设备发一条测试通知，交回没发成的原因（发成了是 None；发成了也只说明到了推送服务，到没到设备要人看）"""
    ev = {"id": _next_id(), "sid": "", "kind": "done", "title": "后台完工通知已打开",
          "body": "会话做完时会像这样提醒（查看器在前台时改在左上角提醒）", "t": round(time.time(), 3)}
    async with _client() as c:
        return await _deliver(c, owner, endpoint, _payload(ev), None)
