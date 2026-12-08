"""浏览器诊断原始分片：复用屏幕上报接口，在它的工作线程里追加；不进计费或屏幕统计。
按接收日归档，事件原时刻在data中保留。eid相同的i=0..n-1拼接后是完整JSON事件；
至少一次存储，收据丢失可出现重复b，分析时按用户+b去重。不自动删文件。"""
import json
import math
import os
import threading
import time

from core.instance import DATA

DIR = DATA / "diagnostics"
_lock = threading.Lock()


def receive(name: str, batches: list) -> dict:
    ok, bad, lines = [], [], []
    rx = time.time()
    for b in batches:
        bid = b.get("b")
        if b.get("u") != name:
            bad.append({"b": bid, "why": "登录身份已改变，等原用户登录后补报", "retry": True})
            continue
        strings = (bid, b.get("p"), b.get("eid"), b.get("entry"))
        i, n, at, data = b.get("i"), b.get("n"), b.get("at"), b.get("data")
        if not (all(isinstance(s, str) and 0 < len(s) <= 300 for s in strings)
                and type(i) is int and type(n) is int and 0 <= i < n
                and isinstance(at, (int, float)) and math.isfinite(at)
                and isinstance(data, str) and 0 < len(data) <= 8000):
            bad.append({"b": bid, "why": "诊断分片格式不对"})
            continue
        # 白名单外的顶层字段不落盘，所属用户以cookie身份为准。data由前端白名单采集器产生。
        rec = {k: b[k] for k in ("b", "p", "eid", "i", "n", "at", "entry", "data")}
        rec.update(u=name, rx=rx, d=b.get("d") if b.get("d") in ("touch", "mouse") else "")
        lines.append(json.dumps(rec, ensure_ascii=True, separators=(",", ":")))
        ok.append(bid)
    if lines:
        day = time.strftime("%Y-%m-%d", time.gmtime(rx + 8 * 3600))
        with _lock:
            DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
            fd = os.open(DIR / f"{day}.jsonl", os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as f:
                # 前导换行隔开上次写失败留下的半行；重传的完整记录仍能被逐行读出。
                f.write("\n" + "\n".join(lines) + "\n")
                f.flush()
                os.fsync(f.fileno())
    # 写盘或同步失败会抛异常，接口不回成功；不在写入前标记已收，也不丢客户端唯一副本。
    return {"ok": ok, "bad": bad}
