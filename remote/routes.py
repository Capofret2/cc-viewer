"""设备和门卫的网页接口：「设备」页、会话的工作设备、用户电脑的安装脚本下载和进度回报（2026-11 从 server.py 拆出）"""
import asyncio
import re
import time
import contextlib
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel
from starlette.requests import ClientDisconnect
from core import hostfs
from remote import devices, sshgw, workdev
from ledger import users
from ledger.users import Who
from core.push import publish
from core.runtime import config
from core.web import full_only, seen_tab, who

router = APIRouter()   # server.py 在原来这批接口的位置 include_router，注册顺序和拆之前一样


class WorkDevicesBody(BaseModel):
    off: list[str]   # 这个会话取消勾选的工作设备（整份替换）


@router.post("/api/tabs/{tid}/devices", dependencies=[Depends(full_only)])
def set_work_devices(tid: str, body: WorkDevicesBody, me: Who = Depends(who)):
    """改会话的工作设备（workdev.py）：只有会话主人能改，设备是他名下的。门卫当场按新的放行，Claude 在下一句话收到新清单。"""
    user = device_user(me)
    tab = seen_tab(tid, me)
    if users.owner_of(tab.sid) != user:
        raise HTTPException(403, "仅会话主人可修改工作设备")
    try:
        workdev.change(tab.sid, user, body.off, sshgw.targets(user))
    except workdev.Bad as e:
        raise HTTPException(400, str(e))
    except OSError as e:
        raise HTTPException(500, f"工作设备保存失败：{e}")
    publish(tab)
    return tab.brief()


# ---------- 用户电脑的安装脚本下载（见添加电脑的安装脚本 make-pc-setup.sh）----------
# 给用户电脑配反向通路时，Claude 在 Claude 那边的 ~/tunnels/dl/ 放一份随机名的安装脚本，用户在电脑上一行命令从这里下载运行，
# 不用钥匙、不用密码；公网入口（反向代理）对这个路径不要网页密码。给不了时回一段报错的脚本，用户那边运行就能看到原因。
# 几条做法：
# - 名字是 128 位随机数，60 分钟内能反复下载，不再「用一次就作废」：第一次没装成、Windows 脚本自己弹出管理员窗口重新下载，都不用再找 Claude。
# - 电脑边装边把进度和报错 POST 回 <名字>.log，和每次下载一起记进 Claude 那边的 ~/tunnels/dl/<名字>.log（以那边的身份追加），
#   会话里的 wait-pc.py 看着它，装好、出错、卡住都会叫醒 Claude，用户不用把输出复制回来。
# - Windows 的 SSH 服务装微软官方的 OpenSSH 安装包，也从这里下（~/tunnels/files/，不要名字，谁都能下），不再走常常卡住的 Windows Update。

PC_SETUP_NAME = re.compile(r"([0-9a-f]{32})\.(sh|ps1)")
PC_SETUP_LOG = re.compile(r"([0-9a-f]{32})\.log")
PC_SETUP_FILE = re.compile(r"OpenSSH-(Win64|ARM64)-v[0-9.]+\.msi|uninstall\.(sh|ps1)")   # 卸载脚本：设备页、用户自己卸都用它
PC_SETUP_SECS = 3600           # 链接多久内能下载
PC_SETUP_REPORT_SECS = 3 * 3600   # 电脑多久内能报进度：下载以后还要装一阵，链接快过期时下载的也要报得上来
PC_SETUP_LOG_MAX = 64 << 10    # 一个链接的进度记录最多这么大，免得被灌满
PC_SETUP_JUNK = re.compile(r"[\x00-\x1f\x7f]")


def pc_setup_error(kind: str, why: str) -> str:
    why = why.replace("'", "")   # 下面用单引号包着；电脑上的控制台不一定显示得了中文，所以说明用英文
    return f"echo '{why}' >&2; exit 1\n" if kind == "sh" else f"throw '{why}'\n"


def pc_setup_note(tok: str, src: str, text: str):
    """往这个链接的进度记录追加一行（时刻、谁记的、内容，用制表符隔开）。记不下来只写日志：不能因此不给下载。"""
    path = hostfs.HOME / "tunnels" / "dl" / f"{tok}.log"
    try:
        with contextlib.suppress(FileNotFoundError):
            if path.stat().st_size > PC_SETUP_LOG_MAX:
                print(f"用户电脑的安装进度 {tok} 记满了，这一行没记：{text[:200]}", flush=True)
                return
        with path.open("a", encoding="utf-8") as f:
            f.write(f"{time.time():.0f}\t{src}\t{text}\n")
    except OSError as e:
        print(f"用户电脑的安装进度 {tok} 记不下来（{e}）：{text[:200]}", flush=True)


def pc_setup_ip(request: Request) -> str:
    return request.headers.get("x-real-ip") or (request.client.host if request.client else "?")


@router.get("/pc-setup/{name}")
def pc_setup(name: str, request: Request):
    if PC_SETUP_FILE.fullmatch(name):
        try:
            body = (hostfs.HOME / "tunnels" / "files" / name).read_bytes()
        except FileNotFoundError:
            raise HTTPException(404, "文件不存在")
        except OSError as e:
            print(f"用户电脑要的 {name} 读不出来：{e}", flush=True)
            raise HTTPException(500, f"The viewer could not read {name} ({e.strerror})")
        print(f"用户电脑下载了 {name}（{pc_setup_ip(request)}）", flush=True)
        return Response(body, media_type="application/x-msi" if name.endswith(".msi") else "text/plain; charset=utf-8")
    m = PC_SETUP_NAME.fullmatch(name)
    if not m:
        raise HTTPException(404, "下载不存在")
    path = hostfs.HOME / "tunnels" / "dl" / name
    kind = "Windows" if m[2] == "ps1" else "Mac/Linux"
    try:
        if time.time() - path.stat().st_mtime > PC_SETUP_SECS:
            print(f"用户电脑的安装脚本 {name}：过期了，没给", flush=True)
            pc_setup_note(m[1], "web", f"expired\t{kind} {pc_setup_ip(request)}")
            return Response(pc_setup_error(m[2], "This link has expired (links work for 60 minutes). Ask Claude for a new command."),
                            media_type="text/plain; charset=utf-8")
        body = path.read_text()
    except FileNotFoundError:
        return Response(pc_setup_error(m[2], "This link does not exist. Ask Claude for a new command."),
                        media_type="text/plain; charset=utf-8")
    except OSError as e:   # 读不到不能当成没有：说清楚是查看器这边出错了
        print(f"用户电脑的安装脚本 {name} 读不出来：{e}", flush=True)
        return Response(pc_setup_error(m[2], f"The viewer could not read the setup script ({e.strerror}). Tell Claude."),
                        media_type="text/plain; charset=utf-8")
    pc_setup_note(m[1], "web", f"download\t{kind} {pc_setup_ip(request)}")
    print(f"用户电脑的安装脚本 {name} 下载走了（{pc_setup_ip(request)}）", flush=True)
    return Response(body, media_type="text/plain; charset=utf-8")


@router.post("/pc-setup/{name}")
async def pc_setup_report(name: str, request: Request):
    """电脑上的安装脚本报进度、报错：一次最多 5 行，每行最多 300 字，去掉控制字符后记进进度记录。"""
    m = PC_SETUP_LOG.fullmatch(name)
    if not m:
        raise HTTPException(404, "地址不存在")
    try:
        raw = (await request.body())[:4096]
    except ClientDisconnect:
        return Response(status_code=400)

    def note() -> int:
        try:
            if time.time() - (hostfs.HOME / "tunnels" / "dl" / f"{m[1]}.sh").stat().st_mtime > PC_SETUP_REPORT_SECS:
                return 410
        except FileNotFoundError:
            return 404
        except OSError as e:
            print(f"用户电脑的安装进度 {m[1]}：查不了链接（{e}）", flush=True)
            return 500
        for line in [x for x in raw.decode("utf-8", "replace").splitlines() if x.strip()][:5]:
            pc_setup_note(m[1], "pc", PC_SETUP_JUNK.sub(" ", line).strip()[:300])
        return 200

    code = await asyncio.to_thread(note)
    return Response("ok\n" if code == 200 else "no such link\n", status_code=code, media_type="text/plain; charset=utf-8")


# ---------- 「设备」页（见 devices.py）：每人自己的设备列表，添加电脑和服务器、测试、改名、暂停访问、删除 ----------

def device_user(me: Who) -> str:
    if not devices.ENABLED or config.readonly:
        raise HTTPException(404, "当前实例未启用 SSH 门卫，无设备页")
    if not me.name:
        raise HTTPException(401, "请登录后管理设备：设备登记在各用户名下")
    return me.name


def device_call(fn, *args):
    try:
        return fn(*args)
    except devices.DeviceError as e:
        raise HTTPException(400, str(e))


@router.get("/api/devices")
def device_list(me: Who = Depends(who)):
    # work：认得会话的工作设备（workdev.py）；旧后端没有这个键，前端就不出工作设备这一项
    return {**device_call(devices.overview, device_user(me)), "work": True}


@router.post("/api/devices/links")
def device_new_link(me: Who = Depends(who)):
    return device_call(devices.create_link, device_user(me))


@router.get("/api/devices/links/{tok}")
def device_link(tok: str, me: Who = Depends(who)):
    return device_call(devices.link_state, tok, device_user(me))


class ServerBody(BaseModel):
    name: str
    login: str
    host: str
    port: int = 22
    via: str | None = None


@router.post("/api/devices/servers")
def device_add_server(body: ServerBody, me: Who = Depends(who)):
    return device_call(devices.add_server, device_user(me), body.name, body.login, body.host, body.port, body.via)


@router.post("/api/devices/{name}/server")
def device_edit_server(name: str, body: ServerBody, me: Who = Depends(who)):
    return device_call(devices.edit_server, device_user(me), name, body.login, body.host, body.port, body.via)


@router.post("/api/devices/{name}/test")
def device_test(name: str, me: Who = Depends(who)):
    return device_call(devices.test, device_user(me), name)


@router.get("/api/devices/{name}/history")
def device_history(name: str, me: Who = Depends(who)):
    return {"rows": device_call(devices.history, device_user(me), name)}


class DeviceEdit(BaseModel):
    to: str | None = None        # 改名
    paused: bool | None = None   # 暂停访问
    note: str | None = None      # 备注


@router.post("/api/devices/{name}")
def device_edit(name: str, body: DeviceEdit, me: Who = Depends(who)):
    user = device_user(me)
    out = {}
    if body.paused is not None:
        out["device"] = device_call(devices.set_paused, user, name, body.paused)
    if body.note is not None:
        out["device"] = device_call(devices.set_note, user, name, body.note)
    if body.to is not None and body.to.strip() != name:
        out["text"] = device_call(devices.rename, user, name, body.to)
    return out


@router.delete("/api/devices/{name}")
def device_delete(name: str, cleanup: bool = True, me: Who = Depends(who)):
    return device_call(devices.remove, device_user(me), name, cleanup)
