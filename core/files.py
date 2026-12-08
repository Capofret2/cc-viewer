"""会话文件和目录：标签页编号、按会话的身份取路径、项目目录、目录清单缓存、工作目录的冷读、各号设置里的思考强度（2026-11 从 server.py 拆出）"""
import hashlib
import json
import time
from functools import lru_cache
from contextvars import ContextVar
from pathlib import Path
from fastapi import HTTPException
from core import runtime, calls, hostfs
from private import isolation
from core.instance import GPT, GPT_MODELS, API, RELAY, DEFAULT_MODEL, api_models, relay_model, account_family, model_family
from core.runtime import EFFORTS


_env_effort: dict[tuple, tuple] = {}   # (独立环境用户，共用环境是 None, 号) → (读的时刻, 结果)，见 settings_effort
ENV_EFFORT_SECS = 30
_config_meter = ContextVar("config_effort_meter", default=None)
_meter_window = None


def settings_effort(account: str, env=None) -> dict:
    """这个号的 Claude Code 用户设置（配置目录下的 settings.json）里和思考强度有关的几项：会话没选过强度时 CLI 用的就是设置里的那档，
    界面上照实写出来，不写含糊的「默认」。强度可以按模型分别写（modelSettings[模型].effortLevel），也可以不分模型写（effortLevel），
    所以连默认模型一起交给前端，由它按会话实际用的模型去查（app.js 的 effortOf）。
    独立环境（env）的 CLI 用的是那个环境自己的配置目录（isolation.launch_env 的 CLAUDE_CONFIG_DIR），不读号的：
    以前这里一律读号的，独立环境里的会话设置里什么都没写、CLI 按自己的默认 medium 跑，看板却照号的设置写 high。
    独立环境的要经文件助手以那个用户的身份读，每次推送都要拼快照（Tab.brief，共用环境的快照也要它算 runModel，见 launch_model），
    所以两种都记一会儿，改了设置最多晚这么久才显示、才用上。
    读不到就是空的（界面上说设置里没写）。项目目录里的 .claude/settings.json 也能改这些，这里不去找。"""
    meter = _config_meter.get()
    if meter is not None:
        meter[0] += 1
    key, now = (env.user if env else None, account), time.monotonic()
    if (hit := _env_effort.get(key)) and now - hit[0] < ENV_EFFORT_SECS:
        if meter is not None:
            meter[1] += 1
        return hit[1]
    out = _read_effort(account, env.path(env.home + "/.claude/settings.json") if env else
                       hostfs.Path(runtime.ACCOUNTS.get(account) or "~/.claude").expanduser() / "settings.json")
    _env_effort[key] = (now, out)
    return out


def default_model(account: str, env=None) -> str | None:
    """这个号的默认模型：会话没选模型、或者选的这个号用不了时，CLI 实际用的就是它（core.tabs.launch_model 照它带 --model）。
    GPT 号是 GPT_MODELS 的第一个（同启动脚本的 ANTHROPIC_MODEL），API 号是 api_models 的第一个，Claude 号是 CLI 读的那份 Claude Code 设置
    （独立环境是那个环境自己的，见 settings_effort）里写的，设置里也没写才用实例的默认模型（DEFAULT_MODEL）。
    只供 resolve_model 初始化新选择；已有会话保存明确模型，预测和冷热不独立读取偏好。"""
    if account in GPT:
        return GPT_MODELS[0]
    if account in API:
        return api_models(account)[0]
    return settings_effort(account, env).get("model") or DEFAULT_MODEL or None


def supported_model(account: str | None, model: str | None) -> str | None:
    """只判断号能否执行此模型；不支持返回 None，默认选择由 resolve_model 统一处理。"""
    if not model:
        return None
    if account in RELAY or account in API:
        picked = relay_model(account, model)
        return picked if picked in api_models(account) else None
    # Quick 的名字以 claude 开头，但订阅号不能执行这个渠道专属模型。
    if model.startswith('claude-quick-'):
        return None
    return model if model_family(model) == account_family(account) else None


def resolve_model(account: str, model: str | None, env=None, observed: str | None = None) -> str:
    """新建未选模型、换到不兼容号时定一次实际选择；调用方将结果保存成会话模型。
    已有兼容选择不再读取默认偏好。别名落成具体版本，避免默认版本变了而会话暗换。
    """
    picked = supported_model(account, model) or supported_model(account, observed) or default_model(account, env)
    if not picked or not supported_model(account, picked):
        raise ValueError(f'账号 {account} 没有可用的默认模型，请选择模型')
    return concrete_model(picked)


def concrete_model(picked: str) -> str:
    """仅展开模型别名，不根据账号改写已经确认的运行事实。"""
    from core import rates
    bare, sep, suffix = picked.partition('[')
    if bare in rates.CLI_ALIASES:
        names = [k for k in rates.load() if k.startswith(f'claude-{bare}-') and '@' not in k]
        if not names:
            raise ValueError(f'模型别名 {picked} 无法解析为具体模型')
        picked = max(names) + (sep + suffix if sep else '')
    return picked


def _read_effort(account: str, path) -> dict:
    meter = _config_meter.get()
    if meter is not None:
        meter[2] += 1
    try:
        s = json.loads(path.read_text())
        by_model = {m: v.get("effortLevel") for m, v in (s.get("modelSettings") or {}).items()
                    if isinstance(v, dict) and v.get("effortLevel") in EFFORTS}
        level = s.get("effortLevel")
        # GPT 号的别名里用 ANTHROPIC_MODEL 定了默认模型（GPT_MODELS 的第一个），压过设置里写的 Claude 模型；
        # API 号的默认模型是拉起时 --settings 里给的（api_relay.launch_env，instance.api_models 的第一个）
        model = GPT_MODELS[0] if account in GPT else api_models(account)[0] if account in API else s.get("model")
        return {"model": model, "level": level if level in EFFORTS else None, "byModel": by_model}
    except (OSError, ValueError, AttributeError):
        if meter is not None:
            meter[3] += 1
        return {}


side_touched: set[str] = set()
def tab_id(path: Path) -> str:
    """同一个文件总是同一个编号，服务器重启后前端记住的编号也还能用。"""
    return hashlib.sha1(str(path).encode()).hexdigest()[:10]


def tab_path(tab, value):
    env = isolation.for_sid(tab.sid)
    if not env:
        return hostfs.Path(value).expanduser()
    # 图片等相对路径仍由调用方按会话工作目录展开，不能偷偷改成家目录。
    return env.path(value) if str(value) == "~" or str(value).startswith("~/") else hostfs.for_user(value, env.user)


def project_roots(me=None):
    return isolation.roots(owner=me.name if me else None, internal=me is None or me.admin)   # 查看器账号看得到所有独立环境


def project_dirs(me=None):
    for root in project_roots(me):
        yield from children(root, "*")


def private_call(fn, *args):
    try:
        return fn(*args)
    except PermissionError as e:
        raise HTTPException(403, str(e))
    except (ValueError, OSError, TimeoutError) as e:
        raise HTTPException(400, str(e))


# 会话文件 → 找到的工作目录。会话记录只往后追加，第一条写了工作目录的行找到以后就不会变，
# 不用再按修改时间重读：正在聊的会话每回一句修改时间都变，推送摘要（brief）每圈都要它，以前每变一次就在事件循环上重读一遍文件开头，
# 磁盘慢的时候一次能卡两秒多（看门线程记到过）；配了 run_as 时连 stat 都是跨用户调用
_cwd_found: dict = {}


def read_cwd(path: Path, mtime: float):
    """从文件开头往下找第一条写了工作目录的行，用来给工作区起名、续接对话。找到了就一直记着；没找到的按修改时间缓存，文件变了再读。"""
    if hit := _cwd_found.get(path):
        return hit
    if cwd := _read_cwd(path, mtime):
        _cwd_found[path] = cwd
    return cwd


@lru_cache(maxsize=256)
def _read_cwd(path: Path, mtime: float):
    """不能只读开头固定的一截：第一条消息贴了长文时，开头那几行（排队记录、消息本身）能有几十 KB，
    截断的行解析不了，就会把明明写着的工作目录当成没有。正常会话几行之内就找到了。"""
    with path.open("rb") as f:
        for line in f:
            if b'"cwd"' in line:
                try:
                    cwd = json.loads(line).get("cwd")
                except ValueError:
                    continue
                if cwd:
                    return cwd
    return ""


# 目录路径 → (上次看到的目录修改时间, 里面的文件清单)。
# 目录的修改时间只在增删文件时才变，会话写入新内容不会变，所以清单可以放心留着用
_listing: dict[Path, tuple[float, list[Path]]] = {}


def children(folder: Path, pattern: str) -> list[Path]:
    """目录里符合条件的东西；目录没动过就直接用上次列好的清单，不再翻一遍磁盘。"""
    try:
        mtime = folder.stat().st_mtime
    except OSError:
        return []
    hit = _listing.get(folder)
    if hit and hit[0] == mtime:
        return hit[1]
    found = sorted(folder.glob(pattern))
    _listing[folder] = (mtime, found)
    return found


def mtime_size(p: Path, snap: calls.Snapshot) -> tuple[float, int]:
    """会话文件的修改时间和大小：清点里有就用清点的，没有再去查（查不了照样抛 OSError）。"""
    if hit := snap.stats.get(str(p)):
        return hit[1], hit[0]
    st = p.stat()
    return st.st_mtime, st.st_size
