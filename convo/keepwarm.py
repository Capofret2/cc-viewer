"""会话保温：普通 Claude 订阅号上的会话闲下来以后，每 45 分钟从主会话分叉出去发一句最小的请求，把主会话一小时的缓存期限重新算起。

规矩：
- 只对普通 Claude 订阅号（server.plain_sub），默认都保温，用户看不到；工作流会话、独立环境、归档的会话不保温（同会话摘要）。
- 「最后一次碰到缓存」取主会话最后一次调用、发出去了的会话摘要分叉、发出去了的上一次保温里最晚的那个，
  过了 IDLE（45 分钟）就发，最晚到 LATE（50 分钟）：再晚说明链条断了（查看器停过、上一次没发成），缓存多半已经凉了，
  再发就是整段重写，不发，等主会话下一次调用重新开始。
- 半夜 NIGHT（1 点到 8 点）不发，离主会话最后一次调用超过 MAX_SPAN（12 小时）不发。
- 分叉里的 AI 只回一个数字：1 照常，2 是它从对话判断用户不会再回来接着用了，这次空闲就不再保温（主会话再有调用重新算）。
- 和会话摘要一样从主会话分叉（号、模型、思考强度、权限模式、系统提示词都和主会话一样，缓存才命得中），工具一律拒绝。
  不一样的是带 --no-session-persistence，分叉不写会话记录：摘要的分叉每次都是主会话历史的一份副本（平均约 3MB），
  保温一次空闲要续十来次，会话多的实例一天有上千个会话动过，落盘的话一天多出几十 GB。
  代价是保温的花费不进会话记录，所以不进账本、不算到谁头上（和开窗服务一样）；每一次的用量在服务输出里打一行，累计记在这里的文件。
  实测过：SDK 续接 + 分叉 + 这个参数确实不写记录，发出去的前缀和普通分叉逐字一样（不落盘那次写入的内容，普通分叉全部命中）。
- 发之前照常过 check_paid 和预测拦截（按主会话的记录和归属的用户估），号用完了就不发。分叉不登记归属的用户：没有记录，登记了只会让会话归属表越来越长。
- 没发成、没命中缓存（命中比例低于 MIN_HIT），这次空闲就停；连着 BAD_LIMIT 次没命中，整个保温先停（只记在内存里，重启后重新开始），在服务输出里说明。
文件在数据目录，只给查看器自己读写；读不出来（不是没有）就整个停用、说清楚，不当成空的。
"""
import json
import threading
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from core import diskq
from core.instance import DATA

FILE = DATA / "session_warm.json"
IDLE, LATE = 45 * 60, 50 * 60   # 最后一次碰到缓存以后多少秒发、最晚到多少秒
NIGHT = (1, 8)                  # 这几点之间不发（北京时间，含头不含尾）
BEIJING = ZoneInfo("Asia/Shanghai")   # 系统时区不一定是北京时间，查看器进程才设了 TZ，所以明写时区
MAX_SPAN = 12 * 3600            # 离主会话最后一次调用超过这么久就不再发
AT_ONCE = 3                     # 同时最多几份
TIMEOUT = 300                   # 一份最多跑多久（秒）
MIN_HIT, BAD_LIMIT = 0.8, 3
KEEP = 2 * 86400                # 主会话最后一次调用超过这么久的记录，存盘时去掉

PROMPT = """【保温】这是查看器在后台替这个会话续缓存，用户看不到这条消息，也看不到你的回复。
不要调用任何工具，也不要接着做手上的事，只回复一个数字，别的什么都不写：
1：照常（拿不准就回 1）。
2：从上面的对话看，用户已经不会再回来接着用这个会话了（比如事情已经做完、用户已经道别），以后不用再保温。"""

_lock = threading.Lock()
broken = ""
bad = 0   # 连着几次没命中缓存


def _load() -> dict:
    global broken
    try:
        d = json.loads(FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        d = {}
    except (OSError, ValueError) as e:
        broken = f"会话保温的记录 {FILE} 读不出来（{type(e).__name__}: {e}），会话保温先停用"
        print(broken, flush=True)
        d = {}
    return {"sessions": dict(d.get("sessions") or {}), "total": dict(d.get("total") or {})}


_state = _load()


def _save(now: float):
    """拿着 _lock 调。顺手去掉主会话早就不动了的记录。写不进去由写盘线程在服务输出里说，内存里的照旧是准的。"""
    ss = _state["sessions"]
    for sid in [s for s, r in ss.items() if now - (r.get("endTs") or 0) > KEEP]:
        del ss[sid]
    if not broken:
        diskq.rewrite(FILE, json.dumps(_state, ensure_ascii=False))


def night(now: float) -> bool:
    return NIGHT[0] <= datetime.fromtimestamp(now, BEIJING).hour < NIGHT[1]


def touched(sid: str, end: str) -> float | None:
    """这次空闲（主会话最后一次调用是 end）里最后一次发出去的保温是什么时候；没有是 None。"""
    with _lock:
        r = _state["sessions"].get(sid) or {}
        return r.get("at") if r.get("end") == end else None


# 主会话的记录里 end 是调用表记的时刻，这里记的 endTs 是记录末尾那一行的时刻（summary_tail），同一次调用两者能差出几分钟（长回复边生成边写）
SAME_END = 900


def touched_at(sid: str, end_ts: float) -> float | None:
    """主会话最后一次调用的时刻是 end_ts（调用表里记的），这之后最后一次发出去了的保温是什么时候；没有是 None。
    会话冷热、预测拦截拿它把缓存期限往后续（reserve.last_touch）：保温的分叉不写记录，不问这里就认不出缓存还热着"""
    with _lock:
        r = _state["sessions"].get(sid) or {}
        at, base = r.get("at"), r.get("endTs") or 0
    return at if at and base >= end_ts - SAME_END and at > end_ts else None


def touched_since(since: float) -> set[str]:
    """这之后发出去过保温的会话。"""
    with _lock:
        return {sid for sid, r in _state["sessions"].items() if (r.get("at") or 0) >= since}


def stopped(sid: str, end: str) -> str:
    """这次空闲里停了保温的原因；没停是空的。"""
    with _lock:
        r = _state["sessions"].get(sid) or {}
        return r.get("stop") or "" if r.get("end") == end else ""


def stopped_all() -> bool:
    return bad >= BAD_LIMIT


def hit_of(usage: dict | None) -> float | None:
    """输入里命中缓存的比例（同 summaries.hit_of）；没有用量是 None。"""
    u = usage or {}
    cr = u.get("cache_read_input_tokens") or 0
    total = (u.get("input_tokens") or 0) + (u.get("cache_creation_input_tokens") or 0) + cr
    return cr / total if total else None


def done(sid: str, end: str, end_ts: float, at: float, usage: dict | None, reply: str, why: str) -> float | None:
    """记下这一次：发出去了（有用量）才算碰到了缓存、算一次；没发成、没命中、AI 回了 2，这次空闲就停。返回命中比例。"""
    global bad
    hit = hit_of(usage)
    u = {k: (usage or {}).get(k) or 0 for k in ("input_tokens", "cache_creation_input_tokens",
                                               "cache_read_input_tokens", "output_tokens")}
    with _lock:
        r = _state["sessions"].get(sid) or {}
        if r.get("end") != end:
            r = {"end": end, "endTs": end_ts, "n": 0}
        if hit is not None:
            r["at"], r["n"] = at, r.get("n", 0) + 1
            t = _state["total"]
            t["n"] = t.get("n", 0) + 1
            for k, v in u.items():
                t[k] = t.get(k, 0) + v
            bad = 0 if hit >= MIN_HIT else bad + 1
        stop = why or ("" if hit is None or hit >= MIN_HIT else f"没命中缓存（命中 {hit:.0%}）") \
            or ("AI 判断用户不会再回来" if reply.strip().startswith("2") else "")
        if stop:
            r["stop"] = stop
        r["last"] = {"at": at, "hit": hit, "usage": u, "reply": reply[:40], "why": why}
        _state["sessions"][sid] = r
        _save(time.time())
    return hit
