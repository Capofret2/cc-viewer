"""讯飞语音输入：每个网页账号可以自己配讯飞开放平台的服务和密钥；没配的人用查看器账号配的那份，
所以所有用户都有语音输入，除非自己配了；两边都没有才不出语音按钮。别人只知道能用、用的是哪种识别服务，查看器账号的 APPID、APIKey 不给他们看。

浏览器直接连讯飞的 WebSocket 送音频、收文字，这里只做两件事：存各人的配置，按配置签好连接地址交给本人的浏览器。
APISecret 只在服务器上用来签名，任何接口都不往外给；APIKey 在签好的地址里本来就带着（讯飞的鉴权就是这样），界面上只显示末四位。
协议照一套已在用的讯飞语音输入脚本：1、2 是听写 v2（iat-api.xfyun.cn/v2/iat），
5 是中英识别大模型 v1（iat.xf-yun.com/v1）。实时转写（rtasr，那边的 3、4）鉴权和帧格式另是一套，这里没做。

存在数据目录的 voice_keys.json（0600）：用户名 → {service, appid, apiKey, apiSecret, ts, use}。

第二种识别服务是 DeepSeek 的语音识别（讯飞仍是第一项）：用查看器接的 DeepSeek 号（instance.API 里 vendor 是 deepseek 的那个）的密钥，
不用各人自己配；它不支持流式，浏览器录完整段（最长 120 秒）交上来（recognize），这里经那个号的代理转给 DeepSeek（api_relay.asr），
按平台报的音频时长、照 voice_rates.json 的单价从这个人的余额扣（ledger/voice_usage.py，账本里合成一条「语音输入」）。
选哪一种（use：xfyun / deepseek）跟着账号存在同一个文件里，和讯飞的密钥互不影响：改用 DeepSeek 不丢自己配的讯飞，清除讯飞配置也不改选择。
"""
import base64
import hashlib
import hmac
import io
import json
import math
import os
import threading
import time
import wave
from datetime import datetime, timedelta, timezone
from email.utils import formatdate
from pathlib import Path
from urllib.parse import urlencode

from fastapi import HTTPException

from core import instance
from core.instance import ADMINS, DATA, MULTI

VOICE_FILE = DATA / "voice_keys.json"
RATES_FILE = Path(__file__).resolve().parent.parent / "voice_rates.json"
ASR_MAX_SEC = 120                 # DeepSeek 一段音频最长 120 秒、文件最大 8 MiB（官方说明）；浏览器录到 120 秒自动结束
ASR_MAX_BYTES = 8 * 1024 * 1024
USES = ("xfyun", "deepseek")

# 服务编号沿用那套脚本的 config.json 里的 service，抄过来的配置不用改号。
# proto 决定帧格式（前端 js/voice.js 照它拼），resId 是中文识别大模型要带的资源号（同一份脚本里的）
SERVICES = {
    1: {"name": "语音听写（基础版）", "proto": "v2", "host": "iat-api.xfyun.cn", "path": "/v2/iat", "resId": None},
    2: {"name": "中文识别大模型", "proto": "v2", "host": "iat-api.xfyun.cn", "path": "/v2/iat",
        "resId": "ZDVjMTZiYWUyMTg1NzkxOTQ5OWJtYw=="},
    5: {"name": "中英识别大模型", "proto": "v1", "host": "iat.xf-yun.com", "path": "/v1", "resId": None},
}

_lock = threading.Lock()


def _load() -> dict:
    try:
        return json.loads(VOICE_FILE.read_text())
    except FileNotFoundError:
        return {}


def _save(data: dict):
    """整份写回，只给查看器自己读写（0600）：里面是各人的密钥"""
    tmp = VOICE_FILE.with_name(f".{VOICE_FILE.name}.{os.getpid()}.tmp")
    try:
        with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
            f.write(json.dumps(data, ensure_ascii=False, indent=1))
        os.chmod(tmp, 0o600)
        tmp.replace(VOICE_FILE)
    except OSError as e:
        raise HTTPException(500, f"无法写入 {VOICE_FILE.name}：{e}")


keys: dict[str, dict] = _load()


def _service_name(service) -> str:
    svc = SERVICES.get(service)
    return svc["name"] if svc else f"服务 {service}"


def _creds(rec: dict | None) -> dict | None:
    """这条记录里有没有讯飞的密钥（只选了 DeepSeek、没配讯飞的人记录里只有 use）"""
    return rec if rec and rec.get("appid") else None


def _shared() -> dict | None:
    """查看器账号配的那份讯飞，给没自己配的人用；查看器账号有几个时按名字顺序取第一个配过的"""
    return next((keys[n] for n in sorted(ADMINS) if _creds(keys.get(n))), None)


def _rec(who) -> dict | None:
    """这个人用讯飞开口时用哪份：自己配了用自己的，没配用查看器账号的；游客和单用户实例没有"""
    if not (MULTI and who.name):
        return None
    return _creds(keys.get(who.name)) or _shared()


def _use(who) -> str:
    return (keys.get(who.name) or {}).get("use") or "xfyun"


def ds_account() -> str | None:
    """语音识别用哪个 DeepSeek 号：查看器接的 API 号里 vendor 是 deepseek 的第一个（远端结算的号这边没有原平台的密钥，不算）；没接就是 None"""
    return next((a for a, g in instance.API.items() if g.get("vendor") == "deepseek" and a not in instance.REMOTE), None)


_rates_cache: list = [None, None]   # [文件的修改时刻, deepseek 那一项]


def _at(s) -> float | None:
    """单价表里的时刻：ISO 写法，没写时区按北京时间（官方价格页的时刻都是北京时间）；不写是不限"""
    if not s:
        return None
    t = datetime.fromisoformat(s)
    return (t if t.tzinfo else t.replace(tzinfo=timezone(timedelta(hours=8)))).timestamp()


def asr_price(at: float | None = None) -> dict:
    """此刻（或 at 那一刻）的单价：{yuan 每小时多少元, list 刊例价, label 折扣名（不打折是空）, until 折扣截止的时刻（不限是 None）}。
    voice_rates.json 每次按修改时刻重读，改了不用重启；限时折扣过了 until 自动回到刊例价，几段同时有效取最低的。读不了照实报错，不拿默认价顶"""
    try:
        mt = RATES_FILE.stat().st_mtime_ns
        if _rates_cache[0] != mt:
            _rates_cache[:] = [mt, json.loads(RATES_FILE.read_text())["deepseek"]]
        r = _rates_cache[1]
        at = time.time() if at is None else at
        best = None
        for p in r.get("promos") or []:
            since, until = _at(p.get("since")), _at(p.get("until"))
            if (since is None or at >= since) and (until is None or at < until) and (best is None or p["yuan"] < best[0]["yuan"]):
                best = (p, until)
        if best:
            return {"yuan": float(best[0]["yuan"]), "list": float(r["list"]), "label": best[0].get("label") or "", "until": best[1]}
        return {"yuan": float(r["list"]), "list": float(r["list"]), "label": "", "until": None}
    except (OSError, ValueError, KeyError, TypeError) as e:
        raise HTTPException(500, f"语音识别的单价表 {RATES_FILE.name} 读不了：{type(e).__name__}: {e}") from None


def info(who) -> dict | None:
    """给前端的：自己配了讯飞是服务、APPID 和 APIKey 末四位；没配但能用查看器账号那份是 {"shared": True, "serviceName"}；
    都没有是 {}；游客和单用户实例是 None（设置里不出这一项）。
    接了 DeepSeek 号时再带 deepseek（此刻的单价、一段最长几秒，见 asr_price）和 use（这个人选的是哪一种，没选过是 xfyun）；
    旧前端不认这两样，照旧按讯飞那几样显示"""
    if not (MULTI and who.name):
        return None
    rec = _creds(keys.get(who.name))
    if not rec:
        shared = _shared()
        out = {"shared": True, "serviceName": _service_name(shared["service"])} if shared else {}
    else:
        out = {"service": rec["service"], "serviceName": _service_name(rec["service"]),
               "appid": rec["appid"], "keyTail": rec["apiKey"][-4:]}
    if ds_account():
        out["deepseek"] = {**asr_price(), "maxSec": ASR_MAX_SEC}
    if ds_account() or _use(who) != "xfyun":   # 选了 DeepSeek 后号被撤了：照实给出选的是什么，开口时说清楚用不了
        out["use"] = _use(who)
    return out


def set_use(who, use: str) -> dict:
    """选讯飞还是 DeepSeek（设置里语音输入那一行的下拉）。选 DeepSeek 要查看器接了 DeepSeek 号"""
    if not (MULTI and who.name):
        raise HTTPException(400, "请登录后配置语音输入")
    if use not in USES:
        raise HTTPException(400, f"不认得的识别服务：{use}")
    if use == "deepseek" and not ds_account():
        raise HTTPException(400, "查看器没有接 DeepSeek 号，用不了 DeepSeek 语音识别")
    with _lock:
        rec = dict(keys.get(who.name) or {})
        if use == "xfyun":
            rec.pop("use", None)
        else:
            rec["use"] = use
        if rec:
            keys[who.name] = rec
        else:
            keys.pop(who.name, None)
        _save(keys)
    return info(who)


def services() -> list[dict]:
    return [{"id": k, "name": v["name"]} for k, v in SERVICES.items()]


def set_keys(who, service: int, appid: str, api_key: str, api_secret: str) -> dict:
    """保存自己的配置。APIKey、APISecret 留空是沿用已存的（改服务、改 APPID 不用重填密钥）"""
    if not (MULTI and who.name):
        raise HTTPException(400, "请登录后配置语音输入")
    if service not in SERVICES:
        raise HTTPException(400, f"不支持的识别服务：{service}")
    appid, api_key, api_secret = appid.strip(), api_key.strip(), api_secret.strip()
    with _lock:
        old = keys.get(who.name) or {}
        api_key = api_key or old.get("apiKey", "")
        api_secret = api_secret or old.get("apiSecret", "")
        if not (appid and api_key and api_secret):
            raise HTTPException(400, "APPID、APIKey、APISecret 都要填")
        keys[who.name] = {"service": service, "appid": appid, "apiKey": api_key, "apiSecret": api_secret,
                          "ts": int(time.time()), **({"use": old["use"]} if old.get("use") else {})}
        _save(keys)
    return info(who)


def clear(who) -> dict:
    """清掉自己的讯飞配置（回到查看器账号那份）；选了 DeepSeek 的照旧选着"""
    if not (MULTI and who.name):
        raise HTTPException(400, "请登录后配置语音输入")
    with _lock:
        old = keys.pop(who.name, None)
        if old is not None:
            if old.get("use"):
                keys[who.name] = {"use": old["use"], "ts": int(time.time())}
            _save(keys)
    return info(who)


def _ds_block(who) -> str:
    """这个人现在能不能用 DeepSeek 语音识别；能用是空字符串。和用 DeepSeek 号发话同一条（users.paid_block：号主不拦、余额到底了拦）"""
    from ledger import users
    acc = ds_account()
    if not acc:
        return "查看器没有接 DeepSeek 号，请在设置 → 个人设置 → 语音输入里改用讯飞"
    if instance.admins_only(acc) and not who.admin:
        return "DeepSeek 语音识别只给查看器账号使用"
    why = users.paid_why(who, None, None, acc) if acc in instance.PAID else ""
    return f"DeepSeek 语音识别按时长从余额扣费，{why}" if why else ""


def sign(who) -> dict:
    """开口前问一声：选了讯飞就签一个连讯飞的地址给本人的浏览器（讯飞只认签名时刻前后 5 分钟内的，每次开口都现签一个）。
    签名原文是 host、date、请求行三行，用 APISecret 做 HMAC-SHA256，和笔记本上那份 create_url 一样。
    选了 DeepSeek 不用签，只回 proto deepseek 和一段最长几秒，浏览器录完整段交给 recognize；余额已经不够就在开口前说，不等说完"""
    if MULTI and who.name and _use(who) == "deepseek":
        if why := _ds_block(who):
            raise HTTPException(403, why)
        return {"proto": "deepseek", "maxSec": ASR_MAX_SEC, "maxBytes": ASR_MAX_BYTES}
    rec = _rec(who)
    if not rec:
        raise HTTPException(400, "还没有配置语音输入（设置 → 个人设置 → 语音输入）")
    svc = SERVICES.get(rec["service"])
    if not svc:
        raise HTTPException(400, f"不支持的识别服务：{rec['service']}，请在设置里重新选择")
    date = formatdate(usegmt=True)
    origin = f"host: {svc['host']}\ndate: {date}\nGET {svc['path']} HTTP/1.1"
    signature = base64.b64encode(hmac.new(rec["apiSecret"].encode(), origin.encode(), hashlib.sha256).digest()).decode()
    auth = (f'api_key="{rec["apiKey"]}", algorithm="hmac-sha256", '
            f'headers="host date request-line", signature="{signature}"')
    query = urlencode({"authorization": base64.b64encode(auth.encode()).decode(), "date": date, "host": svc["host"]})
    return {"url": f"wss://{svc['host']}{svc['path']}?{query}", "appid": rec["appid"], "proto": svc["proto"],
            "resId": svc["resId"]}


def recognize(who, data: bytes) -> dict:
    """DeepSeek 语音识别：浏览器录好的整段 wav（16 位 PCM，单声道 16kHz）经查看器的 DeepSeek 号识别，
    按平台报的音频时长（duration_ms，不足 1 秒按 1 秒，同官方计费）× 此刻单价算钱，记进这个人的账（voice_usage）。
    回 {text, sec 计费秒数, yuan 这次多少元}。平台报错不记账；识别成功、没认出字（静音）照样按时长记，平台照样收"""
    from accounts import api_relay
    from ledger import users, voice_usage
    if not (MULTI and who.name):
        raise HTTPException(400, "请登录后使用语音输入")
    if why := _ds_block(who):
        raise HTTPException(403, why)
    acc = ds_account()
    if len(data) > ASR_MAX_BYTES:
        raise HTTPException(413, f"录音有 {len(data) / 1048576:.1f} MiB，超过 DeepSeek 一次 8 MiB 的上限")
    try:
        with wave.open(io.BytesIO(data)) as w:
            if w.getsampwidth() != 2:
                raise ValueError("不是 16 位 PCM")
            frames, rate = w.getnframes(), w.getframerate()
    except (wave.Error, EOFError, ValueError) as e:
        raise HTTPException(400, f"录音不是 DeepSeek 认的 16 位 PCM WAV：{e}") from None
    if not frames:
        raise HTTPException(400, "没有录到声音")
    if frames / rate > ASR_MAX_SEC + 1:
        raise HTTPException(413, f"录音有 {frames / rate:.0f} 秒，超过 DeepSeek 一次 {ASR_MAX_SEC} 秒的上限")
    try:
        got = api_relay.asr(acc, data)
    except RuntimeError as e:
        raise HTTPException(502, str(e)) from None
    ms = got.get("duration_ms")
    ms = int(ms) if isinstance(ms, (int, float)) and ms > 0 else round(frames / rate * 1000)   # 平台没报时长就按录音算
    sec = max(1, math.ceil(ms / 1000))
    now = time.time()
    yuan = sec * asr_price(now)["yuan"] / 3600
    start = instance.PAID_SINCE.get(acc)
    billed = acc in instance.PAID and (not start or now >= start)   # 免费号上的只记不收（同 users._paid_then）
    voice_usage.add(who.name, acc, ms, sec, yuan, billed, got.get("request_id"))
    users.forget_balance(who.name)   # 余额立刻按扣过的算，不等 10 秒的缓存
    if (owner := instance.OWNERS.get(acc)) and owner[0] != who.name:
        users.forget_balance(owner[0])   # 号主那边多了一笔收入
    return {"text": got["text"], "sec": sec, "yuan": yuan if billed else 0.0}
