"""运维接口：热重读配置，和同步脚本调它要带的口令文件（2026-11 从 server.py 拆出）"""
import asyncio
import hmac
import os
import secrets
import time
from pathlib import Path
from fastapi import APIRouter, Depends, HTTPException, Request
from convo import gate
from private import isolation
from ledger import reserve
from ledger.users import Who
from core.instance import DATA
from core import instance
from core.runtime import config
from core.web import who
from core.push import WatchRound, WatchState, watch_step
from ops import guest_files

router = APIRouter()   # server.py 在原来这批接口的位置 include_router，注册顺序和拆之前一样


# 配置热重读（见 instance.reload）：加号、下号改完配置、同步脚本装好以后调它，不用重启。
# 查看器账号在网页上能调；同步脚本没有网页账号的密码，带数据目录里那张只有运行实例的系统用户读得到的口令来（reload_config.py）
RELOAD_HEADER = "X-Reload-Token"
_reload_token = secrets.token_urlsafe(32)


def reload_token_file() -> Path:
    return DATA / f".reload_token.{config.port}"


def write_reload_token():
    """起来时写口令：一个端口一份（测试实例和正式实例可能共用数据目录），只有自己能读"""
    p = reload_token_file()
    tmp = p.with_name(p.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(_reload_token)
    os.replace(tmp, p)


@router.post("/api/admin/config/reload")
async def reload_config(request: Request, me: Who = Depends(who)):
    """重读 instance.json：认下的原地换上，没认的（要重启才生效的）原样列出来；配置有错就一项不动，把原因交回去。
    返回 {ok, error, applied, rejected, version}，版本号变了前端会重新要号表（/api/quota 的 configVersion）"""
    token = request.headers.get(RELOAD_HEADER) or ""
    if not me.admin and not (token and hmac.compare_digest(token, _reload_token)):
        raise HTTPException(403, "只有查看器账号或运行这个实例的系统用户能重读配置")
    r = await apply_reload(me.name or "同步脚本")
    return {k: r[k] for k in ("ok", "error", "applied", "rejected", "version")}


async def apply_reload(by: str) -> dict:
    """重读配置并做完认下以后要补的事，日志里记是谁重读的：网页、同步脚本和自助加号（accounts/selfadd.py）都走这里"""
    r = await asyncio.to_thread(instance.reload, {config.account} if config.account else set())
    if r["ok"] and r["applied"]:
        isolation.refresh_shared_only()
        # 新加的 GPT 号、解除下架的 GPT 号：闸门补登记翻译层的端口和固定口令，不然它的会话和翻译层出网都过不了闸门
        if more := gate.refresh_bridges():
            print(f"闸门登记了 {'、'.join(more)} 的翻译层", flush=True)
        if r["expiresChanged"] or r.get("promoChanged"):
            reserve.rehistory()   # 自动特惠的时段按新到期时间、新的分段重算
        # 额度换算改了：这几个号上还没过期的预定都列进日志（按下单时的大小收的钱，现在按新换算扣），要不要撤了重订由查看器账号定
        if r["quotaChanged"]:
            lines = reserve.conversion_report(time.time(), set(r["quotaChanged"]))
            for line in lines or [f"{'、'.join(r['quotaChanged'])} 上没有还没过期的预定"]:
                print(f"额度换算改了：{line}", flush=True)
    if not r["ok"]:
        print(f"{by} 重读配置没成，照旧用原来的：{r['error']}", flush=True)
    else:
        print(f"{by} 重读了配置（版本 {r['version']}）：认下 {'；'.join(r['applied']) or '无'}"
              + (f"；要重启才生效的 {'；'.join(r['rejected'])}" if r["rejected"] else ""), flush=True)
    return r


GUEST_FILES_GAP = 60   # 秒


def _guest_files_once() -> tuple[list[str], list[str]]:
    """补一趟：返回 (补了什么, 补不了、要人来管的)。软链接被换成普通文件这类只报不挪"""
    return guest_files.fix(), guest_files.layout_problems()


@watch_step("权限自检")
async def watch_guest_files(r: WatchRound, st: WatchState):
    # 只有以代码目录的主人运行的实例补得了：改文件的工具整份换掉文件时挂在文件上的放行会丢，Claude 和查看器分属两个用户的实例就拉不起 CLI（guest_files.py 开头）。
    # 补了就记一行；补不了的同一个错只说一次，好了再说一声
    if config.readonly or r.now - st.at < GUEST_FILES_GAP or (st.job and not st.job.done()):
        return
    st.at = r.now
    if not guest_files.owner():
        return

    async def once():
        try:
            done, left = await asyncio.to_thread(_guest_files_once)
        except Exception as e:
            done, left = [], [f"{type(e).__name__}: {e}"]
        for line in done:
            print(f"权限自检：{line}", flush=True)
        err = "；".join(left)
        if err != st.err:
            print(f"权限自检：{err}" if err else "权限自检：之前报的都好了", flush=True)
            st.err = err

    st.job = asyncio.create_task(once())
