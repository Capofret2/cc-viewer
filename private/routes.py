"""运行环境的接口：独立环境（已弃用，原样保留）的状态和新建，以及共用环境里每人自己的工作目录（2026-11 从 server.py 拆出）"""
import re
from fastapi import APIRouter, Depends, HTTPException
from core import hostfs, instance
from private import isolation
from ledger import users
from ledger.users import Who
from core.files import private_call, settings_effort
from core.web import full_only, who

router = APIRouter()   # server.py 在原来这批接口的位置 include_router，注册顺序和拆之前一样


@router.get("/api/environments")
def get_environments(me: Who = Depends(who)):
    out = isolation.info(me.name)
    # 新会话标签页选了独立环境、没选强度时，CLI 按这个环境自己的设置跑（见 settings_effort），前端照它写；GPT 号的默认模型前端另换
    env = isolation.get(me.name) if me.name else None
    out["effort"] = settings_effort("", env) if env else None
    # 共用环境运行 Claude 的那个用户的家目录：新会话页工作区那颗药丸填它的绝对路径（独立环境的在 environment.home）
    out["sharedHome"] = str(hostfs.HOME)
    # 开了每人一个工作目录（instance.USER_DIRS）：共用环境的新会话页填这个人自己的目录，不填家目录（见 user_dir）；建不成照实报错
    if instance.USER_DIRS and me.name:
        out["userHome"] = private_call(user_dir, me.name)
    return out


def user_dir(name: str) -> str:
    """这个网页账号在共用环境里的工作目录：家目录/<账号目录>，没有就建。账号目录是账号名，带 @ 的（邮箱、chenzx@276 这类）取 @ 前面那段，
    只留字母、数字和 . _ -；取出来是空的、或者和别人的账号名撞了，就把整个账号名里不能用的字符换成 _。
    Claude Code 的自动记忆按工作目录分（~/.claude/projects/<目录>/memory），大家都在家目录开会话，记忆就全堆进同一份，所以分开。"""
    base = re.sub(r"[^A-Za-z0-9._-]", "", name.split("@")[0]).lstrip(".-")
    if not base or (base != name and base in users.users):
        base = re.sub(r"[^A-Za-z0-9._-]", "_", name).lstrip(".-") or "user"
    path = hostfs.HOME / base
    path.mkdir(exist_ok=True)
    return str(path)


@router.post("/api/environments", dependencies=[Depends(full_only)])
def create_environment(me: Who = Depends(who)):
    if not me.name:
        raise HTTPException(401, "请登录后创建独立环境")
    return private_call(isolation.create, me.name)
