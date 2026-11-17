"""语音识别（DeepSeek，按音频时长计费，见 convo/voice.py）的花费：一次一行追加在数据目录的 voice_usage.jsonl，
{ts, user, account, ms 平台报的音频时长, sec 计费秒数, yuan 按当时单价算的元, billed 进不进账本, rid 平台的请求编号}。

钱在识别那一刻按当时的单价算好存下（单价表 voice_rates.json 以后改了，以前的不跟着变，和平台按当时的价扣一样）。
进不进账本（billed）照这个号当时是不是限量号定（users._paid_then 同一条）：免费号上的识别只记不收。
账本（users._ledger_now）把一个人的识别合成一条 source 为 voice 的花费；号主收入（users.earnings）照常算进他号上别人的识别，
和号主自己在自己号上用、钱流回自己一样（同 API 号的调用）。只追加、不改不删。"""
import json
import os
import threading
import time

from core import rates
from core.instance import DATA

FILE = DATA / "voice_usage.jsonl"
POINTS_PER_YUAN = 100 / rates.FEN   # 账本的点：1 点 = FEN 分（同 rates.YUAN 的注释，收钱用的单价乘过 PRICE 以后的点）

_lock = threading.Lock()
_rows: list[dict] = []
_by_user: dict[str, int] = {}


def _load():
    try:
        lines = FILE.read_text().splitlines()
    except FileNotFoundError:
        return
    for i, line in enumerate(lines):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            # 最后一行写了一半（写的时候停了机）只少那一次；中间坏了说明文件被动过，照实报出来，不悄悄跳过
            if i == len(lines) - 1:
                print(f"语音识别花费：{FILE.name} 最后一行没写完，这一次不算", flush=True)
                continue
            raise
        _rows.append(row)
        _by_user[row["user"]] = _by_user.get(row["user"], 0) + 1


_load()


def add(user: str, account: str, ms: int, sec: int, yuan: float, billed: bool, rid: str | None) -> dict:
    row = {"ts": time.time(), "user": user, "account": account, "ms": ms, "sec": sec, "yuan": yuan, "billed": billed, "rid": rid}
    line = json.dumps(row, ensure_ascii=False) + "\n"
    with _lock:
        fd = os.open(FILE, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(fd, line.encode())
        finally:
            os.close(fd)
        _rows.append(row)
        _by_user[user] = _by_user.get(user, 0) + 1
    return row


def charges(name: str) -> list[tuple[float, float]]:
    """这个人进账本的每次识别 (时刻, 点)"""
    with _lock:
        return [(r["ts"], r["yuan"] * POINTS_PER_YUAN) for r in _rows if r["user"] == name and r["billed"]]


def earned(mine: dict[str, float]) -> list[tuple[float, float]]:
    """号主收入里语音识别那部分：他是号主的号（号 → 起算时刻）上、起算以后进账本的每次识别 (时刻, 点)"""
    if not mine:
        return []
    with _lock:
        return [(r["ts"], r["yuan"] * POINTS_PER_YUAN) for r in _rows
                if r["billed"] and r["account"] in mine and r["ts"] >= mine[r["account"]]]


def version(name: str, owner: bool) -> tuple[int, int]:
    """按人缓存的账本（users._led_basis）要的依据：这个人自己识别了几次；他是号主时再看一共几次（号上别人的识别算进他的收入）"""
    with _lock:
        return _by_user.get(name, 0), len(_rows) if owner else 0
