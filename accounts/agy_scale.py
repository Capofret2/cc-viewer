"""反重力 Ultra 号的套餐档位（5 倍档或 20 倍档）。

为什么：Google 的 Ultra 有两档，用量分别为 Pro 的 5 倍与 20 倍。两档在启动横幅、模型表、额度读数里
都只写「Google AI Ultra」，查看器无法自动区分（convo/antigravity.py 的 plan_tier 只认得出 ultra）。
热会话名额默认只限制 20 倍档，所以需要记录每个 Ultra 号是哪一档。
- 谁定：号主在加号页「已登记的号」里自己选一次；选过以后只有查看器账号能改（accounts/selfadd.py 的 native_scale）。
  存在号的登记里：antigravity/accounts.json 那一行的 ultraScale（5 或 20）。
- 还没选的 Ultra 号按 20 倍档限制名额（declared 的 default）：避免未选档位时绕过名额限制。
- 管热会话名额（hot_slots.limited）和额度换算：选了 20 倍档的，agy_pool.conv、scale 在 Ultra 5 倍档拟合基准上
  再乘 agy_pool.ULTRA_20X（4）；没选的换算照 5 倍档。下面的核对照旧直接拿 5 倍档的拟合值比。
- 核对（check，后台每 CHECK_GAP 秒一趟）：拿最近 CHECK_DAYS 天的额度读数和记下的用量比：
  Gemini 池 5 小时栏相邻两次读数之间（同一个窗口）掉了多少百分点，和这一段里记下的生成按 Ultra 5 倍档换算该掉多少比。
  5 倍档的比值在 1 上下，20 倍档同样的用量只掉四分之一左右：比值不到 LOOKS_20 像 20 倍档，
  超过 LOOKS_5 像 5 倍档，中间的不下结论；按换算该掉的合计不到 MIN_PRED 个百分点（用得太少）也不下结论。
  掉了却没有一次记下的生成的那一段（号主在外部使用）不算。
  结果写进 antigravity/scale_check.json；和选的对不上（或者还没选），查看器账号在加号页的列表里看到一句提示，由人来改，程序不自动改。
"""
import asyncio
import json
import time

from core.instance import DATA

ROOT = DATA / "antigravity"
KEY = "ultraScale"                   # 号的登记（antigravity/accounts.json 一行）里存档位的字段
SCALES = (5, 20)
CHECK_FILE = ROOT / "scale_check.json"
CHECK_GAP = 6 * 3600                 # 核对多久一趟：读数、用量要攒一阵子才看得出来，不用常算
CHECK_FIRST = 600                    # 查看器起来以后多久做第一趟：避开刚起来时的忙
CHECK_DAYS = 7
MIN_PRED = 20.0                      # 按换算该掉的合计（百分点）不到这么多就不下结论
LOOKS_20, LOOKS_5 = 0.4, 0.6         # 实际掉的 / 按换算该掉的：不到 0.4 像 20 倍档，超过 0.6 像 5 倍档
TAIL_CHUNK = 4 << 20                 # 从文件末尾往前读，每次多读这么多字节，直到读到 CHECK_DAYS 天以前


def _row(base: str) -> dict:
    from accounts import agy_pool
    rows = agy_pool._read(ROOT / "accounts.json") or {}
    return next((r for r in rows.values() if isinstance(r, dict) and r.get("label") == base), {})


def declared(base: str, default=None):
    """这个号登记的档位（5 或 20），没选过是 default。只对 Ultra 号有意义，调用方先看 agy_pool.tier。"""
    v = _row(base).get(KEY)
    return v if v in SCALES else default


def seen() -> dict:
    """上一趟核对的结果：{号名: {ts, drop, pred, ratio, looks, segments}}，没核对过是 {}。"""
    from accounts import agy_pool
    return agy_pool._read(CHECK_FILE) or {}


def warning(base: str) -> str:
    """给查看器账号看的一句提示：按用量看像哪一档、和选的对不上；对得上、看不出来、没核对过都是空的。"""
    rec = seen().get(base) or {}
    looks, mine = rec.get("looks"), declared(base)
    if looks not in SCALES or looks == mine:
        return ""
    how = f"按最近 {CHECK_DAYS} 天的用量看像 {looks} 倍档（同样的用量掉的额度是 5 倍档换算的 {rec['ratio']:.2f} 倍）"
    return f"{how}，还没选档位" if mine is None else f"{how}，和选的 {mine} 倍档对不上"


def _tail(path, since: float, ts_of) -> list:
    """从文件末尾往前读到 since 以前，返回 since 以后的行（解析好的），按文件里的先后。ts_of(行文字) 给时刻，不要的行给 None。"""
    try:
        f = open(path, "rb")
    except FileNotFoundError:
        return []
    with f:
        size = f.seek(0, 2)
        start = size
        while True:
            start = max(0, start - TAIL_CHUNK)
            f.seek(start)
            raw = f.read(size - start)
            lines = raw.split(b"\n")
            if start > 0:
                lines = lines[1:]   # 第一行可能是半行
            first = next((t for l in lines if (t := ts_of(l)) is not None), None)
            if start == 0 or (first is not None and first < since):
                break
    out = []
    for l in lines:
        t = ts_of(l)
        if t is not None and t >= since:
            try:
                out.append(json.loads(l))
            except ValueError:
                continue
    return out


def _ts(line: bytes, need: bytes | None = None):
    if not line or (need and need not in line):
        return None
    try:
        return float(json.loads(line)["ts"])
    except (ValueError, KeyError, TypeError):
        return None


def check(now: float | None = None) -> dict:
    """核对一趟（见开头），结果写进 CHECK_FILE 并返回。在线程里跑：要读额度历史和用量记录的尾巴。"""
    from accounts import agy_pool
    from convo.antigravity import write_json   # 同号登记、套餐记录的写法（临时文件再改名）
    now = time.time() if now is None else now
    since = now - CHECK_DAYS * 86400
    ultra = {r["label"] for r in (agy_pool._read(ROOT / "accounts.json") or {}).values()
             if isinstance(r, dict) and r.get("label") and agy_pool.tier(r["label"]) == "ultra"}
    if not ultra:
        write_json(CHECK_FILE, {})
        return {}
    conv = dict(agy_pool.CONV["gemini"])
    conv.update(agy_pool.TIER_CONV["ultra"]["gemini"])
    per = conv["pts_per_five"]   # Ultra 那一档（5 倍档的号拟合的）5 小时 1% 合多少点
    gens = {}
    for r in _tail(ROOT / "usage.jsonl", since - 3600, lambda l: _ts(l)):
        acc = r.get("account")
        if acc not in ultra:
            continue
        for g in r.get("generations") or []:
            model = g.get("model") or ""
            if agy_pool.pool_of_model(model) != "gemini":
                continue
            rate = agy_pool._rate(model, acc)
            if not rate:
                continue
            u = g.get("usage") or {}
            pts = (u.get("input_tokens", 0) * rate["in"] + u.get("cache_write_tokens", 0) * rate["cw"]
                   + u.get("cache_read_tokens", 0) * rate["cr"] + u.get("output_tokens", 0) * rate["out"]) / 1e6
            gens.setdefault(acc, []).append((float(g.get("created") or r.get("ts") or 0), pts))
    reads = {}
    for r in _tail(DATA / "quota_history.jsonl", since, lambda l: _ts(l, b'"engine": "agy"')):
        lane = (r.get("agy") or {}).get("gemini_five")
        if r.get("account") in ultra and isinstance(lane, dict) and lane.get("remaining") is not None and lane.get("resets_at"):
            reads.setdefault(r["account"], []).append((float(r["ts"]), lane))
    out = {}
    for acc in sorted(ultra):
        mine = gens.get(acc, [])
        drop = pred = 0.0
        n = 0
        rs = sorted(reads.get(acc, []), key=lambda x: x[0])
        for (t0, x0), (t1, x1) in zip(rs, rs[1:]):
            if abs(x0["resets_at"] - x1["resets_at"]) > 120 or x1["remaining"] <= 0 or x1["remaining"] > x0["remaining"]:
                continue
            p = sum(pts for ts, pts in mine if t0 < ts <= t1) / per
            d = x0["remaining"] - x1["remaining"]
            if d > 0 and p == 0:
                continue   # 掉了却没有记下的生成：外面的用量
            drop += d
            pred += p
            n += 1
        ratio = drop / pred if pred else None
        looks = None
        if pred >= MIN_PRED and ratio is not None:
            looks = 20 if ratio < LOOKS_20 else 5 if ratio > LOOKS_5 else None
        out[acc] = {"ts": now, "drop": round(drop, 2), "pred": round(pred, 2), "ratio": round(ratio, 3) if ratio is not None else None,
                    "looks": looks, "segments": n}
    write_json(CHECK_FILE, out)
    for acc, rec in out.items():
        if (w := warning(acc)):
            print(f"[Ultra 档位] {acc}：{w}（按换算该掉 {rec['pred']:.1f}、实际掉 {rec['drop']:.1f} 个百分点）", flush=True)
    return out


async def check_loop():
    await asyncio.sleep(CHECK_FIRST)
    while True:
        try:
            await asyncio.to_thread(check)
        except Exception as e:
            print(f"核对 Ultra 号档位这一趟出错：{type(e).__name__}: {e}", flush=True)
        await asyncio.sleep(CHECK_GAP)


TASK = None


def start():
    """起后台核对（在事件循环里调，acp_viewer.start_background）。已经在跑就不再起。"""
    global TASK
    if TASK is None or TASK.done():
        TASK = asyncio.get_running_loop().create_task(check_loop())
    return TASK
