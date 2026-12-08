"""开窗服务：有预定计划的号和普通 Claude 订阅号，每次 5 小时窗口一重置就立刻开下一个窗口。
有预定的号靠它，以后各个窗口的时刻才和预定时说的一样（见 reserve.py）；普通 Claude 订阅号不管有没有预定都开（定时开窗）：
窗口首尾相接，重置以后没人用的那段时间不会白白空过去。
普通号排在有预定的号后面，每一圈最多开一个（一个要十几秒，刚起来时几十个号都要开，不能让预定的号跟着晚开），
没开成隔 RETRY_PLAIN 秒再开；本周额度用完的、订阅已经到期的不开。

为什么要开：5 小时窗口从重置后的第一次请求算起，重置以后没人用，下一个窗口就往后推，后面预定的窗口全对不上。
所以只要某个号还有没过去的预定窗口，到最后一个为止，每次重置都要立刻发一次最小的请求（Haiku 回一个字，不存会话记录），
中间没人预定的窗口也一样开（链条不许断，允许有小的偏移，但要尽量没有）。
各来源报的重置时刻都正好落在整分钟上（额度历史里统计过），所以在重置后 KICK_DELAY 秒发；发完马上用 /usage 确认
新窗口开了，没开就隔 RETRY 秒再开，直到开成为止。开窗花的那一点点不记在任何人账上（不存会话记录，账本里没有它）。

和查看器分开跑：查看器重启、改代码都不影响它。由 crontab 每分钟用 flock 拉一次（已经在跑就直接退出），
机器重启后一分钟内自己起来，装法见 keeper_cron.sh。每 TICK 秒醒一次，心跳和最近的错误写在数据目录的 keeper_state.json，
查看器的预定面板会显示它是不是活着；日志在数据目录的 keeper.log。
开窗请求和查看器的对话一样经 claude_via_bashrc.sh 用别名启动（铁律：只能在加载了 .bashrc 的 bash 里用别名启动）。
"""
import asyncio
import json
import os
import sys
import time
import traceback
from datetime import datetime

from core import instance
from ledger import reserve
from accounts import agy_pool   # 反重力号按额度池预定的，窗口也由这里接上
from convo import chat
from convo.chat import check_proxy, cli_launch, launch_env, use_proxy
from core.instance import ACCOUNTS, API_ENTRIES, BANNED, DATA, EXPIRES, GPT, WEEK_ONLY, account_family
from accounts.usage_probe import CWD, probe   # 刷新额度用的空目录（各号都信任过，在 Claude 那边）；-p 不问信任，放这里只是不在别处留东西

QUOTA_DIR = DATA / "quota"
TICK = 5            # 多久醒一次
KICK_DELAY = 3      # 重置后多少秒发开窗请求
RETRY = 15          # 没开成，隔多久再开
RETRY_PLAIN = 300   # 没有预定的普通号没开成，隔多久再开：多半是登录、网络这类不会马上好的，不用每 15 秒发一次
KICK_MODEL = "claude-haiku-5-5"
KICK_MODEL_GPT = "gpt-6-luna"   # GPT 号（见 instance.py）用不了 Claude 模型，开窗用 GPT 里最小的
KICK_PROMPT = "只回复一个字：好"
state = {"pid": os.getpid(), "ts": 0, "error": "", "kicks": []}


def log(msg: str):
    print(datetime.now().strftime("%m-%d %H:%M:%S"), msg, flush=True)


def save_state():
    state["ts"] = time.time()
    tmp = reserve.KEEPER_STATE.with_name(f".keeper_state.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False))
    tmp.replace(reserve.KEEPER_STATE)


def snap_of(acc: str) -> dict:
    """这个号最新的额度读数（quota/<号>.json，三个来源都写这里）；读不了就是空的，按「不知道窗口在不在走」处理，照样开。"""
    try:
        return json.loads((QUOTA_DIR / f"{acc}.json").read_text())
    except (OSError, ValueError):
        return {}


def planned() -> dict[str, list[float]]:
    """各号还有哪些预定窗口（开始时刻，只要订了的）。"""
    reserve.reload()
    out: dict[str, list[float]] = {}
    with reserve._lock:
        for b in reserve.batches:
            if b["account"] in ACCOUNTS and b["account"] not in BANNED:
                out.setdefault(b["account"], []).extend(s["start"] for s in b["five"] if s["pct"] > 0)
    return out


def plain(now: float) -> list[str]:
    """普通 Claude 订阅号（同 server.plain_sub：不是 GPT 号，也不是按 token 付费的 API 号、中转站；回环入口按底层号算，不另开），订阅还没到期。"""
    # 只有周限额的号（quota_of 的 week_only）没有 5 小时窗口，官方接口照样报的那份读数不算数，开了也白开
    return [a for a in ACCOUNTS if a not in BANNED and a not in API_ENTRIES and account_family(a) == "claude" and a not in WEEK_ONLY
            and not (a in EXPIRES and EXPIRES[a] <= now)]


def week_used_up(snap: dict, now: float) -> bool:
    w = snap.get("seven_day") or {}
    return (w.get("used_percentage") or 0) >= 100 and (w.get("resets_at") or 0) > now


async def kick(acc: str) -> str:
    """发一次最小的请求开出新窗口；出错返回原因。"""
    check_proxy(acc)
    from private import cc_credentials
    if acc in cc_credentials.accounts():
        return await asyncio.to_thread(cc_credentials.kick, acc, KICK_PROMPT, KICK_MODEL)
    cli, cwd, more = cli_launch(str(CWD))   # 配了 RUN_AS 时经 sudo 换用户拉起（见 chat.cli_launch）
    p = await asyncio.create_subprocess_exec(
        cli, "-p", KICK_PROMPT, "--model", KICK_MODEL_GPT if acc in GPT else KICK_MODEL, "--no-session-persistence",
        cwd=cwd, env={**os.environ, **launch_env(acc), **more},
        stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(p.communicate(), 180)
    except asyncio.TimeoutError:
        p.terminate()   # 经 sudo 拉起时收到的是 sudo，它会把这个信号转给 CLI；SIGKILL 转不过去
        try:
            await asyncio.wait_for(p.wait(), 5)
        except asyncio.TimeoutError:
            p.kill()
        return "等待 180 秒未返回"
    if p.returncode:
        return f"退出码 {p.returncode}：{(err or out).decode(errors='ignore').strip()[-300:]}"
    return ""


async def open_window(acc: str) -> str:
    """开窗并确认：/usage 里的重置时刻离现在差不多 5 小时才算开成了。"""
    t0 = time.time()
    if err := await kick(acc):
        return f"开启新窗口失败：{err}"
    try:
        w = await probe(acc, QUOTA_DIR, "keeper")
    except Exception as e:
        return f"开启后查询额度失败：{e}"
    r = (w.get("five_hour") or {}).get("resets_at")
    if not r or r < t0 + reserve.FIVE - 600:
        return f"开启后查询到的重置时间为 {reserve.clock(r) if r else '空'}，新窗口尚未开启"
    state["kicks"] = (state["kicks"] + [{"account": acc, "ts": t0, "resetsAt": r}])[-20:]
    log(f"{acc} 开了新窗口，{reserve.clock(r)} 重置")
    return ""


def config_changed() -> bool:
    """配置文件或端口表和这个进程读进来的不一样了，而且新的整份校验得过（instance._fresh，和查看器热重读同一套）。
    同步脚本正写到一半、文件暂时不在、新配置有错时先不换，照旧配置转，下一圈再看：配置文件不在时 instance.py 会退回单用户默认配置，
    拿那个去开窗就开错了号；有错的配置换过去导入就失败，开窗服务整个停掉，查看器那边却还照旧配置在跑"""
    global _told
    if (stamp := instance.disk_stamp()) == instance.STAMP:
        return False
    try:
        instance._fresh()
    except Exception as e:
        if _told != stamp:   # 同一份坏的只说一次，不每五秒刷一行
            log(f"配置文件变了但现在读不了（{e}），先照旧配置转，下一圈再看")
            _told = stamp
        return False
    return True


_told = ""


async def main():
    CWD.mkdir(exist_ok=True)
    retry_at: dict[str, float] = {}
    log(f"开窗服务起来了（进程 {os.getpid()}，数据目录 {DATA}，{len(plain(time.time()))} 个普通订阅号要定时开窗）")
    while True:
        # 加号、下号热重读以后（server.reload_config）不用再手动换开窗服务：配置一变，就在原地换成新进程重新读配置。
        # exec 不换进程号，cron 那边 flock 拿着的锁还在，不会多拉起一个；新配置有错导入失败就退出，cron 一分钟后照旧拉起再试
        if config_changed():
            log("配置文件变了，换成新进程重新读配置")
            save_state()
            # 要经代码目录里的入口 keeper.py 起（cron 跑的就是它，它先把代码目录放进导入路径）：经 runpy 转过来时 sys.argv[0]
            # 已被换成 accounts/keeper.py，照它直接跑，导入路径里只有 accounts/，报 No module named 'core' 退出
            os.execv(sys.executable, [sys.executable, str(instance.CODE / "keeper.py"), *sys.argv[1:]])
        try:
            now, errors = time.time(), []
            # 有预定的号在前（值是 True：链条不许断），预定窗口都过去了的不用再接；普通号跟在后面（值是 False）
            todo = {acc: True for acc, starts in planned().items() if any(reserve.phase(s, None, now) != "past" for s in starts)}
            for acc in plain(now):
                todo.setdefault(acc, False)
            for acc, chained in todo.items():
                snap = snap_of(acc)
                r = (snap.get("five_hour") or {}).get("resets_at")
                if r and now < r + KICK_DELAY:
                    continue   # 窗口还在走
                if retry_at.get(acc, 0) > now:
                    continue
                if not chained and week_used_up(snap, now):
                    continue   # 本周额度用完了，开了也用不上
                gap = RETRY if chained else RETRY_PLAIN
                if err := await open_window(acc):
                    retry_at[acc] = time.time() + gap
                    errors.append(f"{acc}：{err}")
                    log(f"{acc} {err}，{gap} 秒后再开")
                else:
                    retry_at.pop(acc, None)
                if not chained:
                    break   # 普通号一圈只开一个，下一圈先看有预定的号
            # 反重力号的两个池：有预定的照旧接上；没预定的也像普通号一样定时开，都用 agy 自己发一句（agy_pool.keep_windows）
            if agy_pool.NATIVE:
                errors += await agy_pool.keep_windows(now, retry_at, log)
            state["error"] = "；".join(errors)
        except Exception as e:   # 一圈出错不能让服务停下，记下来接着转
            state["error"] = f"{type(e).__name__}: {e}"
            log(traceback.format_exc())
        save_state()
        await asyncio.sleep(TICK)


if __name__ == "__main__":
    # 和查看器一样把代理写进环境（这一组的默认端口）；开窗拉起的 CLI 另由 launch_env 的 CC_VIEWER_PROXY 按号换上自己的端口
    use_proxy(chat.PROXY)
    asyncio.run(main())
