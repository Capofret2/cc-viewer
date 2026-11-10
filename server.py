"""Claude Code 会话查看器后端：后台增量解析被订阅会话的 .jsonl，有新内容就推送给前端。

用法：python3 server.py [--port 8765] [--root ~/.claude/projects] [--mode readonly|full]

默认是只读模式：只读会话记录、渲染出来，不加载 Claude SDK，也不调用它的任何接口
（不能发话、不查上下文和账号信息）。要在网页里和 Claude 对话，用 --mode full 启动，
可以再加 --account 指定默认账号（账号表见 instance.py）、--proxy 指定 server 自己环境里的代理（默认是 instance.json 的 proxy_port，没写就拒绝启动，除非亲手打开了 allow_direct；配了代理而代理连不上就拒绝对话）。
运行时数据写在环境变量 CC_VIEWER_DATA 指定的目录（不设就是代码目录），见 instance.py。
"""
import argparse
import asyncio
import atexit
import hashlib
import hmac
import os
import concurrent.futures
import itertools
import json
import math
import mimetypes
import re
import secrets
import signal
import sys
import threading
import time
import traceback
import uuid
from collections import Counter, defaultdict
import contextlib
from contextlib import asynccontextmanager
from functools import lru_cache
from pathlib import Path
from urllib.parse import quote

import uvicorn
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from starlette.requests import ClientDisconnect

# 对话用的 SDK 只在 --mode full 时才加载（见 main），只读模式下连导入都不导入
Driver = None
MODES: tuple[str, ...] = ()
ACCOUNTS: dict[str, str | None] = {}
BANNED: dict[str, str] = {}   # 不能用的号 → 原因（暂时用不了 / 已被封 / 已搬走）
from session import Session, last_uuid, resets_at
import api_calls
import cardcache   # 总览卡片的标题、空会话这两样冷读和它们的存盘（重启前预写，见 cardcache.py）
import ctxmap   # 上下文里装着什么，拆到每个文件、每个气泡（上下文药丸的环形图）
import ctxedit   # 上下文管理：把思考、工具调用、工具结果从往后的上下文里隐藏（下一次发话时生效）
import spendmap   # 会话花了多少、花在哪（同一张卡片的花费视角）
import calls   # 会话记录里每次调用的 token 数，全查看器只此一处
import routing   # 挑号的推荐规则：预测余量、作废压力、会话预计用量表
import diskq   # 数据目录的小文件交给后台写盘线程写，事件循环不等磁盘
# Claude 那边的路径（会话记录、工作目录、各号的配置目录，以及用户和 CLI 交过来的路径）一律用 hostfs.Path，
# 配了 run_as 的实例以那个系统用户的身份读写；pathlib.Path 只给查看器自己的数据目录和代码目录用（见 hostfs.py）
import hostfs
import isolation
import devices   # 「设备」页：每人自己的设备列表、添加电脑和服务器（见 devices.py）
import personas  # 人设卡和注入的说明（见 personas.py）
import naming    # 会话的名字是谁起的、会话里的 AI 给自己的会话起名（见 naming.py）
import subsessions  # 子会话：会话里的 AI 用 ccsub 在自己下面开会话，停下时汇报发回来（见 subsessions.py、下面的 spawn_child）
import groupchat    # 群聊会话：会话组当成一个群聊，@ 谁叫醒谁、汇报进群（见 groupchat.py、下面的 say_in、sub_tick）
import groups    # 会话分组：侧边栏里各人自己的文件夹，会话里的 ccgroup 也能挪（见 groups.py、下面的 side_page）
import heat      # 会话冷热：现在给会话说一句要花多少（见 heat.py、下面的 heat_of）
import todos     # 待办清单，网页上的待办页和会话里的 cctodo 改同一份（见 todos.py）
import voice     # 讯飞语音输入：各人的服务和密钥、给浏览器签连接地址（见 voice.py）
import summaries  # 会话摘要：闲了 45 分钟从主会话分叉出去写（见 summaries.py、下面的 summary_loop）
import keepwarm  # 会话保温：闲下来每 45 分钟从主会话分叉出去续缓存，不落盘（见 keepwarm.py、下面的 warm_candidates）
import review_board  # 自动审稿会话的审稿看板（见 review_board.py）
import workflows  # 本机工作流：任务归属、队列和执行，复用人设卡套接字认人
import sshgw
import workdev   # 会话勾选的工作设备（见 workdev.py）
import inbox   # Claude 那边的状态栏脚本记下的额度和调用，收进自己的数据目录
import rates   # 点数单价
import users   # 用户、会话的主人和可见范围、额度账本
import stats   # 账号页的余额曲线、我的号、用量统计（只读，见 stats.py）
import agg   # 统一增量汇总（agg.py）：全部会话一次请求钉住一份（agg.pinned）
import screenclock   # 屏幕时间实测：浏览器报上来的前台、操作、正在看什么（见 screenclock.py、js/screen-clock.js）
import reserve   # 预定额度、预测拦截要用的算法
import gate   # 网络闸门：预测拦截拦下以后，CLI 一次请求都发不出去
import api_relay   # API 号（DeepSeek）：哪一家、接口在哪
import platform_costs   # 后台取得平台实扣后替换预估，不改原始会话记录
import api_gateway   # 对外API与网页回环，共用选号、额度、预定和账本
from instance import API_ENTRIES, WEB_ENTRIES, REMOTE, REMOTE_GPT, base_account, web_account
import peak   # 按时段计价的模型此刻是高峰还是空闲
from users import Who
from datetime import datetime, timedelta
from instance import CALL, DATA, HOST_NAME, ICON_THEME, PC_SETUP_URL, XXLB, FIVE_IN_WEEK, PAID, PROXIES, SHARE_URL   # 运行时小文件一律写在 DATA（见 instance.py），代码目录只放代码和前端
from instance import QUOTA_OF, plan_scale   # 套餐更大的 Claude 号：读数乘名义倍数（server.quota），所有号的 1% 都是 Pro 的 1%
from instance import GPT, GPT_MODELS, WEEK_ONLY, five_in_week, is_gpt_model   # GPT 号（经本机翻译层用 ChatGPT 订阅的 Claude Code）
from instance import pts_per_five   # 5 小时额度的 1% 合几点：挑号把会话预计用量（点）换成各号 5 小时的百分点
# API 号（DeepSeek，按 token 付费，请求经闸门补上密钥，见 api_relay.py）；模型分几家，号只能用自家的
from instance import API, API_MODELS, PRESENT_AS, RELAY, account_family, api_models, model_family
from instance import NO_RESERVE   # 不开放预定的号：号主打开面板只给折扣（reserve_plan）
from instance import EXPIRES, week_end   # 号的到期时间，额度接口一并给前端（倒计时取重置和到期里早的那个）；挑号按 week_end 排
from instance import owns   # 号主用自己的号不按余额拦，还能关掉别人的预定、撤销自己的单
from instance import OWNERS   # 号主：替专属号的号主订满额度（fill_for_owner）
import instance   # 配置热重读（instance.reload、VERSION）：VERSION 是数，要现取 instance.VERSION，不能 from 进来
from instance import ADMINS_ONLY, admins_only   # 只给查看器账号的号：别人列表里没有、挑号不挑、指名也拦（hidden_from）
# 网页对话没选过权限模式时用它，新建的会话和打开的已有会话都一样；各实例自己定（instance.json 的 default_mode，不写是 auto）
from instance import DEFAULT_MODE
# 没选过思考强度、设置里也没写这个模型的强度时带的 --effort（instance.json 的 default_effort，见 launch_effort）
from instance import DEFAULT_EFFORT
# Claude 号没选过模型、设置里也没写默认模型时带的 --model（instance.json 的 default_model，见 launch_model）
from instance import DEFAULT_MODEL
from usage_probe import CWD as USAGE_CWD

HERE = Path(__file__).parent
PROJECTS_DIR = calls.PROJECTS
# 刷新额度在专用空目录里开 CLI 跑 /usage，CLI 2.1.296 起每跑一次都在这里留下一个只有这条命令、没有标题的会话
# （会话列表里出现过一串文件名当标题、最近几分钟才更新的空会话）。这些不是对话，会话列表和找话都跳过它；
# 浏览文件夹是用户自己点进去的，照样列。目录名照 CLI 的编法：工作目录里字母数字以外的字符都换成 -
PROBE_PROJECT = re.sub(r"[^A-Za-z0-9]", "-", str(USAGE_CWD))
ROOT_CANDIDATES = ["~/.claude/projects"]
EVICT_SECS = 600    # 没人订阅、也这么久没人来取，就释放内存
THREADS = 200       # 接口线程池最多几个线程（同步接口、静态文件都在里面跑；默认 40，见 lifespan）
EFFORTS =["low", "medium", "high", "xhigh", "max"]   # 思考强度（CLI 的 --effort）；没选过的会话不传，按 CLI 自己的设置


_env_effort: dict[tuple, tuple] = {}   # (独立环境用户，共用环境是 None, 号) → (读的时刻, 结果)，见 settings_effort
ENV_EFFORT_SECS = 30


def settings_effort(account: str, env=None) -> dict:
    """这个号的 Claude Code 用户设置（配置目录下的 settings.json）里和思考强度有关的几项：会话没选过强度时 CLI 用的就是设置里的那档，
    界面上照实写出来，不写含糊的「默认」。强度可以按模型分别写（modelSettings[模型].effortLevel），也可以不分模型写（effortLevel），
    所以连默认模型一起交给前端，由它按会话实际用的模型去查（app.js 的 effortOf）。
    独立环境（env）的 CLI 用的是那个环境自己的配置目录（isolation.launch_env 的 CLAUDE_CONFIG_DIR），不读号的：
    以前这里一律读号的，独立环境里的会话设置里什么都没写、CLI 按自己的默认 medium 跑，看板却照号的设置写 high。
    独立环境的要经文件助手以那个用户的身份读，每次推送都要拼快照（Tab.brief，共用环境的快照也要它算 runModel，见 launch_model），
    所以两种都记一会儿，改了设置最多晚这么久才显示、才用上。
    读不到就是空的（界面上说设置里没写）。项目目录里的 .claude/settings.json 也能改这些，这里不去找。"""
    key, now = (env.user if env else None, account), time.monotonic()
    if (hit := _env_effort.get(key)) and now - hit[0] < ENV_EFFORT_SECS:
        return hit[1]
    out = _read_effort(account, env.path(env.home + "/.claude/settings.json") if env else
                       hostfs.Path(ACCOUNTS.get(account) or "~/.claude").expanduser() / "settings.json")
    _env_effort[key] = (now, out)
    return out


def _read_effort(account: str, path) -> dict:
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
        return {}


def settings_level(s: dict, model: str | None) -> str | None:
    """设置（settings_effort 读出来的）给这个模型写的强度，没写是 None。和前端 effortOf 一个查法：先去掉 [1m] 这类后缀按模型查，
    再看不分模型的。设置里的默认模型常写成别名（opus[1m]），按模型写的键却是全名（claude-opus-5-5），CLI 是认得的
    （查过：共用环境 model 写 opus[1m]、只按全名写了 high，没选过的会话都按 high 跑），所以别名去对全名里的那一段。"""
    m = re.sub(r"\[.*\]$", "", model or "")
    by = s.get("byModel") or {}
    hit = by.get(m) or (re.fullmatch(r"[a-z]+", m) and next((v for k, v in by.items() if f"-{m}-" in f"-{k}-"), None))
    return hit or s.get("level")


def launch_effort(chosen: str | None, account: str, env, model: str | None) -> str | None:
    """拉起 CLI 时带哪档 --effort：用户定过的就是它；没定过时，CLI 读的那份 Claude Code 设置（独立环境是那个环境自己的，见 settings_effort）
    给要跑的模型写了强度就不带、照设置，没写才带实例的默认档（DEFAULT_EFFORT）。默认档不是用户的选择，不存进 session_efforts.json：
    以后设置里写上了、或实例改了默认，没选过的会话下次续接就跟着变。
    以前没定过就一律不带，独立环境里没有设置文件、共用环境的设置只写了 Opus 和 Sonnet，CLI 都按自己的默认 medium 跑。"""
    if chosen or not DEFAULT_EFFORT:
        return chosen
    s = settings_effort(account, env)
    return None if settings_level(s, launch_model(account, env, model) or s.get("model")) else DEFAULT_EFFORT


def launch_model(account: str, env, model: str | None) -> str | None:
    """这个号上会话实际用哪个模型：拉起 CLI 照它带 --model（新建、续接都是），快照的 runModel 也是它，前端照着显示、不自己推。
    选的模型这个号能用（run_model）就是它；没选或用不了，就是这个号的默认模型：GPT 号是 GPT_MODELS 的第一个（同启动脚本的 ANTHROPIC_MODEL），
    API 号是 api_models 的第一个，Claude 号是 CLI 读的那份 Claude Code 设置（独立环境是那个环境自己的，见 settings_effort）里写的，
    设置里也没写才用实例的默认模型（DEFAULT_MODEL）。默认模型不是用户的选择，不记到标签页上。
    一定要明确带上：不带 --model 续接时，CLI 照会话记录里最近一条模型记录（type 为 model 的 attachment）恢复上次的模型、不看设置，
    从 GPT 号、智谱号换到 Claude 号后照旧请求 gpt-6-astra、glm-5.3[1m]，一发话就报模型不存在。"""
    if picked := run_model(account, model):
        return picked
    if account in GPT:
        return GPT_MODELS[0]
    if account in API:
        return api_models(account)[0]
    return settings_effort(account, env).get("model") or DEFAULT_MODEL or None


# GPT 号上用不了的两样，怎么处理：
# - auto 权限模式要 Claude Code 拿一个 Claude 模型审核每个动作，GPT 号没有 Claude 凭据，审核一律失败、动作全被拒。
#   那边就用 dontAsk：会话记着的照旧是选的 auto（换回 Claude 号还是 auto），GPT 号上实际按 dontAsk 跑，界面上写明（runMode）。
# - 模型分两家：Claude 号只能用 Claude 模型，GPT 号只能用 GPT 模型。会话选的模型和号不是一家的，这个号上就按它自己的默认模型跑
#   （不传 --model：Claude 号按设置里的，GPT 号按别名里的），选的照旧记着，换回去还是它
GPT_AUTO_MODE = "dontAsk"
# API 号（DeepSeek）照 GPT 号的做法：auto 要拿 Claude 模型审核，这家的号上同样按 dontAsk 跑；模型分成三家，号只能用自家的


def run_mode(account: str | None, mode: str) -> str:
    """这个号上 CLI 实际按哪个权限模式跑。"""
    return GPT_AUTO_MODE if account_family(account) != "claude" and mode == "auto" else mode


def run_model(account: str | None, model: str | None) -> str | None:
    """这个号上 CLI 实际传哪个 --model：选的模型和号是同一家才传，不是就按这个号的默认（None）。"""
    if account in RELAY:   # 中转站一个号接好几家的模型，看号的配置里接了哪几个，不按模型名分家
        # 没接的同样按这个号的默认（launch_model）：以前这里报错，从别的号换过来时前端显示着默认模型、发话却被拦
        return model if model in api_models(account) else None
    return model if model and model_family(model) == account_family(account) else None


def stamp(ts) -> float | None:
    """记录里的时间（ISO 字符串）换成秒数，好和 time.time() 比先后；没有或认不出是 None。"""
    try:
        return datetime.fromisoformat(ts).timestamp()
    except (TypeError, ValueError):
        return None
# 推送心跳的间隔：心跳里带着它，前端两个间隔都没收到任何消息就标黄（查看器卡住了也看得出来），旧后端 15 秒、不带间隔
HEARTBEAT_SECS = 3
SPENT_GAP = 2        # 同一个会话的总消耗两次重算至少隔这么多秒（见 Tab.refresh_spent）
SPENT_RECHECK = 30   # 有人看着的会话，没迹象也每隔这么多秒重算一次（子代理的花费）
# 重算总消耗专用的线程（Tab.kick_spent）：后台循环不等它，重启后一百多个会话同时要算、都在等算账线程池（users._heavy），
# 放进 asyncio 默认的线程池会把它占满，后台循环读会话记录（to_thread）也跟着排队；单独几个线程，排队只排在这里
SPENT_POOL = concurrent.futures.ThreadPoolExecutor(4, thread_name_prefix="spent")


class Tab:
    """服务器上一个会话文件只解析一份，所有设备共用；每台设备开了哪些标签由前端自己记在浏览器里。

    一个会话的全部服务器状态都在这里：解析出来的内容、网页驱动它的 SDK 任务、
    网页上给它选的权限模式、模型和账号。标签释放了，这些跟着一起没；
    其中用户选的权限模式和账号另外记在小文件里，重新打开时照原样恢复。
    """

    def __init__(self, path: Path):
        self.id = tab_id(path)
        self.sid = users.sid_of(path)   # 会话编号：主人和可见范围按它记（同一个文件经不同路径打开，编号一样）
        tid_sid[self.id] = self.sid
        self.session = Session(path)
        self.seen = time.monotonic()
        self.pushed = None            # 上次推送时的状态，用来算出这次要推哪一截
        self.pushed_tables: dict | None = None   # 上次推送时附带的那几张表（DELTA_TABLES），算增量用，见 publish
        # 推送编号：publish 每真推一次加一，推送和快照（brief）里都带着（v）。心跳里给最新的编号，前端收到的比它旧就是漏了，
        # 自己补拉（对账）；整段拉取的回复比已经收到的推送旧，前端就不拿它覆盖（见 README「推送和增量」）
        self.push_n = 0
        self.driver: Driver | None = None   # 网页驱动这个会话的 SDK 任务，没人在网页里说话就是 None
        # 网页对话的权限模式：用户选过就用记下的，没选过用默认（终端里的模式在 session.info 里，互不相干）
        self.mode = modes.get(self.id, DEFAULT_MODE)
        self.model: str | None = None   # 网页上给它选的模型，没选过就用会话原来的
        # 这个会话的思考强度（续接时 --effort 带的那档），没定过是 None（按 CLI 自己的设置）。怎么定的见 sync_effort
        self.effort: str | None = (efforts.get(self.id) or {}).get("effort")
        self.effort_seen = (None, 0)   # 记录里的 /effort 看到第几条了（连同记录的代号，整份重读时从头看），见 sync_effort
        # 最近一次从 CLI 拿到的完整上下文明细：CLI 收掉以后，上下文环形图的系统部分还按它拆（会注明是上次连着时的）
        self.cli_usage: dict | None = None
        # 网页对话用哪个号；没选过就按全局设置的默认号（第一次发话时再定一次并记下，见 say）
        # （auto 一个能用的都挑不出来时先占着启动时的号，发话时 prepare_speak 会重新挑，挑不出来就拦下）
        self.account = accounts.get(self.id) or default_account(users.NOBODY, users.paid_ok(users.NOBODY, self.sid))[0] \
            or config.account
        # 发话前查看器自己在做的那一步（发话接口只排队就回，额度核对挪到后台，见 speak）：{kind: checking, step, t0}，没有是 None。
        # step 是此刻在做哪件事：quota 预测额度、必要时换号，handing 记下记账起点、交给 CLI
        self.prep: dict | None = None
        # 用户按过几次打断：发话时记下这个数，交给 CLI 之前变了就不交（hand_over），不然这一轮停了，这句话又开一轮
        self.stops = 0
        self.unsent: str | None = None   # 最近交进驱动的那句话的编号（speak_later）：打断时它还排在驱动里没进 CLI，就退回给前端
        # 最近一句在后台被退回的话：{nonce 前端发话时带的编号, why 原因, n 第几次}，前端据此把这句话退回、给重试
        self.rejected: dict | None = None
        # 最近一次自动切号（hand_over）：{from 原来的号, to 换成的号, n 第几次, t 什么时候}，前端据此提示一行
        self.switched: dict | None = None
        # 下次发话要换成的号：缓存已经接不上的会话由后台挑好（next_pick），输入框上显示的就是它，发话时照它换（所见即所得）；不换是 None
        self.next_account: str | None = None
        # 用户自己在这个会话上点了号、还没发话：下一句就用它，不再替他挑。只管这一次，发过话就清掉，不记进文件
        self.manual_pick = False
        # 上一轮发话时记录里有几个压缩分界（Session.compacts），没发过话是 None；变多了就是压缩后的第一轮，重新挑号（compact_pick）
        self.compacts_seen: int | None = None
        self.speak_lock = asyncio.Lock()   # 一句一句交给 CLI：前一句还在核对额度时，后一句要排在它后面
        # 发话前的检查（prepare_speak）要算余额，放在线程里跑：连着发的两句各自等线程，后一句可能先核完、先排进去，
        # 所以核对和排进 speak_lock 这两步在这把锁里一起做，先到的先排
        self.say_lock = asyncio.Lock()
        # 总消耗（spend_fields）的缓存，见 refresh_spent：(依据, 算的时刻, 结果)；spent_ver 是结果变过几次，进 state 好在变了时推一次
        self.spent_cache: tuple | None = None
        self.spent_ver = 0
        self.spent_job = False   # 事件循环上要花费时还没算过：已经交给线程去算了（见 spent）

    def cwd(self):
        """这个会话的工作目录，看板上显示它比显示 .jsonl 路径有用。推送摘要每圈都要，找到过就不再 stat（见 _cwd_found）。"""
        if hit := _cwd_found.get(self.session.path):
            return hit
        try:
            return read_cwd(self.session.path, self.session.path.stat().st_mtime)
        except OSError:
            return ""

    def chat_state(self):
        """网页对话那一侧的状态，brief 和 state 都从这里取，不用各写一遍。"""
        d, p = self.driver, self.prep
        return {"running": bool(d and d.running) or bool(p), "chatError": d.error if d else "",
                # 一轮的结果消息收到过几条：打断后 CLI 马上开新的一轮（排着的插话），前端靠它变了撤掉「已请求打断」
                "results": d.results if d else 0,
                # 这一轮走到哪一步（查看器在核对额度 / 启动 Claude Code / 等上游 / 思考 / 执行工具……）
                "phase": {"kind": p["kind"], "step": p.get("step"), "age": round(time.monotonic() - p["t0"], 1)} if p
                else d.status() if d else None,
                "rejected": self.rejected,   # 后台退回的那句话（见 speak）
                "switched": self.switched,   # 最近一次自动切号（见 hand_over）
                # 最大的一次请求多大、上游单条上限多大（chat.Driver.req_size）：到了上限的一定比例，上下文用量旁边提醒
                "reqSize": d.req_size() if d else None,
                "bg": d.background() if d else [],     # 这一轮结束后还挂着的后台任务（结束时 Claude 会自己接着说）
                # Claude 约好什么时候自己接着干（ScheduleWakeup、定时任务，time.time）：在那之前 CLI 不会被空闲回收
                "wake": d.next_wake() if d and d.alive and not d.turn else None,
                "autoGo": auto_go_state(self),         # 额度恢复后自动继续：开没开、是不是因为额度停着、打算几点发
                "webMode": self.mode, "webModel": d.model if d else None, "account": self.account,
                # 下次发话会换成的号（next_pick），前端输入框上显示它、选号表里勾着它；旧前端不认这个键，照旧显示 account
                "nextAccount": self.next_account,
                # 这个号上实际按哪个权限模式跑（GPT 号上选的 auto 按 dontAsk 跑，见 run_mode），和 webMode 一样就是没换
                "runMode": run_mode(self.account, self.mode),
                # 这个号上实际用哪个模型（launch_model：选的这个号能用就是它，不然是号的默认）：前端照它显示，不自己推
                "runModel": launch_model(self.account, isolation.for_sid(self.sid), self.model),
                # 定下的强度还没有请求用上过：CLI 还没按它跑（Claude 正在回复时换的，/effort 排到这一轮结束才执行；
                # 没连着的，要等下次发话才起），或者最近一条回复记的实际强度还是别的档。面板上灰着，说明什么时候生效
                "effort": self.effort,
                "effortPending": bool((rec := efforts.get(self.id)) and (
                    rec["on"] is None or ((used := self.session.info.get("usedEffort")) and used != rec["effort"])))}

    def brief(self):
        """发给前端的一份完整快照（推送增量时也带上这些字段）。"""
        s, env = self.session, isolation.for_sid(self.sid)
        accs = self.call_accounts()   # 底层号：below 的 covered/free 和 prediction 都用它
        out = {"id": self.id, "path": str(s.path), "cwd": self.cwd(), "gen": s.gen, "total": len(s.items), "v": self.push_n,
               **s.info, **self.chat_state(), "modes": MODES, "ctx": self.ctx(), "tags": tags.get(self.id, []),
               "staged": staged.get(self.id, []),
               "environment": "private" if env else "shared",
               # 独立环境里 CLI 没选过强度时按那个环境自己的设置跑，不是号的（见 settings_effort）；共用环境的前端照旧用 /api/config 里号的
               "settingsEffort": settings_effort(self.account, env) if env else None,
               # 建会话时选的人设卡（personas.py 的快照），看板上写着；没选是 None
               "persona": (card := personas.of_session(self.sid)) and card["name"],
               # 跑过自动审稿 review.py 的工作区（session.py 认出来的，最近的在最后）。总是带上这个键：前端靠它知道后端有审稿看板
               "reviewWs": s.info.get("reviewWs") or [],
               # 能不能插话分身（handoff）：前端只在后端给了这个键、为真时才在 Claude 干活时出那个按钮，旧后端没有这个接口
               "handoff": not env and sub_loop is not None and not subsessions.broken,
               # 能不能强制打断（interrupt 的 force）：前端见到这个键才把按钮变成「强制中断」，旧后端没有，再按只是再打断一次
               "forceStop": True,
               # 群聊会话（groupchat.py）：开放名单上的账号才有这个键（on 开没开、me 这个会话几号、v 版本、top 是不是顶层），前端照它出开关、取群里的气泡
               **({"qun": q} if not env and (q := groupchat.brief(self.sid)) else {}),
               # 这个会话取消勾选的工作设备（workdev.py），其余登记了的都能用。没开门卫就没有这个键，前端不显示
               **({"workOff": workdev.off(self.sid)} if devices.ENABLED else {}),
               **self.spent(),                          # 总消耗和其中进账本的，前端换算成点数、分两种颜色写
               # 每条回复是哪个号发的：气泡详情写号名，限量号的点数换成限量色。
               # 回环按网页上看到的入口名给（选号那边也用入口名），不然前端会一直以为换了号、提示缓存不通用；
               # 上面那个 accs 仍是底层号，covered/free 和预测都用它。
               "calls": {m: web_account(a) for m, a in accs.items()},
               "callPrices": platform_costs.call_prices(accs),
               # 由预定付了的回复各有几成（reserve.frac）：气泡上那一份花费写成蓝的
               "covered": {m: f for m in accs if (f := reserve.frac(m)) > 0},
               # 特惠结算时记下的免了几成（reserve.recorded_free）：绿条不够时免得比折扣少，前端照它拆出免掉的那份
               "free": {m: x for m in accs if (x := reserve.recorded_free(m)) is not None},
               **users.share(self.sid),                  # 主人和可见范围
               "think": think.get(s.path.stem, {})}      # 各次请求的思考跳数（只有网页对话记得到）
        if titles.get(self.id):   # 主人自己起的名字压过记录里的标题
            out["title"] = titles[self.id]
        elif interim := sub_interim(self.sid):   # 子会话开出来时定的名字，还没写进记录（见 sub_interim）
            out["title"] = interim
        return out

    def spent_key(self):
        """总消耗可能变了的迹象，都不碰文件系统：记录换代或长了、记下了新调用、又有调用分给了预定。"""
        return (self.session.gen, len(self.session.items), users.call_count(self.sid), reserve.settled_n[self.sid], platform_costs.version())

    def spent_due(self) -> bool:
        """总消耗该不该重算了。算一次要把会话名下每次调用逐条分账、查预定付了几成，长会话（两千多次调用）要一百多毫秒
        （实测：原来每推一次都在事件循环里整份重算，大会话忙的时候光这一项就占了事件循环一成左右，推送也跟着慢）。
        所以有迹象（spent_key 变了）才算，同一个会话两次之间至少隔 SPENT_GAP 秒，攒着的变化由后台循环到点补算、再推一次，不会停在旧数上；
        子代理写自己的文件时主会话可以很久不动、迹象里看不出来，所以有人看着的会话每 SPENT_RECHECK 秒无条件再算一次。"""
        if not self.spent_cache:
            return True
        old_key, at, _ = self.spent_cache
        return time.monotonic() - at >= (SPENT_GAP if self.spent_key() != old_key else SPENT_RECHECK)

    def refresh_spent(self):
        """重算总消耗（后台循环放在线程里调），结果变了就让 spent_ver 加一：它在 state 里，后台循环会因此再推一次。
        先取迹象再算：算到一半又有了新调用，存下的迹象就是旧的，下一圈自然再算。"""
        key, now = self.spent_key(), time.monotonic()
        out = spend_fields(self.session.path)
        if not self.spent_cache or out != self.spent_cache[2]:
            self.spent_ver += 1
        self.spent_cache = (key, now, out)

    def spent(self) -> dict:
        """推送和接口里带的总消耗：用缓存（见 spent_due），还没算过就当场算。
        在事件循环上不当场算：没算过的大会话要读整份调用表、逐条分账，重启后冷算能有好几秒，这段时间所有请求和推送都停着。
        交给线程去算，这次先不带这几项（前端照旧显示原来的、或者先不显示），
        算完 spent_ver 加一，后台循环再推一次。"""
        if self.spent_cache:
            return self.spent_cache[2]
        try:
            asyncio.get_running_loop()
        except RuntimeError:   # 不在事件循环上（线程里）：当场算
            self.refresh_spent()
            return self.spent_cache[2]
        self.kick_spent()
        return {}

    def kick_spent(self):
        """在事件循环上把重算总消耗交给线程，不等它（spent、后台循环都用）；已经在算就不再交一份。"""
        if self.spent_job:
            return
        self.spent_job = True

        def done(f):
            self.spent_job = False
            if f.cancelled():   # 关服务时撤掉的（shutdown）
                return
            if f.exception():
                print(f"会话 {self.sid} 的总消耗没算出来：{type(f.exception()).__name__}: {f.exception()}", flush=True)

        try:
            fut = asyncio.get_running_loop().run_in_executor(SPENT_POOL, self.refresh_spent)
        except RuntimeError:   # 正在关服务，线程池已经不收活（shutdown）：这次不算了
            self.spent_job = False
            return
        fut.add_done_callback(done)

    def call_accounts(self) -> dict[str, str]:
        """回复编号 → 哪个号发的，以 api_calls.jsonl 的记录为准。网页对话的调用一发出请求就记，写进去、读回来之前的那一瞬，
        就看驱动这个会话的 CLI 自己发出过哪些回复编号：CLI 是用驱动的号启动的，所以就是这个号发的。
        同一个会话经不同路径打开（各号的 projects 是软链接、家目录也是）是不同的标签页，驱动只挂在发话的那个上，
        所以按会话编号把所有标签页的驱动都算上，不然别处打开来看的人看不到正在进行的这一轮是哪个号。"""
        out = {}
        for t in list(tabs.values()):
            if t.sid == self.sid and (d := t.driver):
                out.update(dict.fromkeys(d.mids, d.account))
        out.update(users.call_accounts(self.sid))
        return out

    def ctx(self):
        """上下文用量：CLI 连着就用它给的准数；没连就用记录里估的用量配上记下来的上限。"""
        d = self.driver
        if d and d.ctx and d.ctx.get("max"):
            remember_limit(self.id, d.ctx["max"])
            return d.ctx
        used, limit = self.session.info.get("context"), limits.get(self.id)
        if used and limit:
            return {"total": used, "max": limit, "percent": min(100, round(used / limit * 100)), "guess": True}
        return None

    def state(self):
        """比对用的轻量快照：变了才值得推一次，所以只取这几项，不去碰文件系统。"""
        s, c, d = self.session, self.chat_state(), self.driver
        return (s.gen, len(s.items), s.info.get("missing"), c["running"], c["chatError"], c["results"],
                d.phase_key() if d else None,   # 阶段只比内容不比秒数，不然每次都算变了
                (self.prep or {}).get("kind"), (self.prep or {}).get("step"),   # 查看器在核对额度 / 在交话
                (self.rejected or {}).get("n"),   # 有话被退回
                (self.switched or {}).get("n"),   # 自动切了号
                (d.ctx or {}).get("total") if d else None, self.account, self.next_account, self.effort,
                # 请求大小按上限的二十分之一分档：跨过一档才推，不然每过一批数据都要推一次
                (lambda r: r and int(r["bytes"] * 20 / r["limit"]))(c["reqSize"]),
                tuple(x["id"] for x in staged.get(self.id, [])),   # 待发的话变了也推给其他设备
                think_ver[s.path.stem],   # 记下了新的思考跳数（往往比那条回复写进记录还晚一点）
                users.call_count(self.sid),   # 网页对话的调用是一轮结束后才记的，比回复晚到，到了要再推一次
                reserve.settled_n[self.sid],  # 又有调用分给了预定（调用记下后几秒才分）：花费要变蓝
                self.spent_ver, platform_costs.version(),               # 总消耗补算出了新数（见 refresh_spent）
                users.share_key(self.sid),    # 主人、可见范围改了
                groupchat.version(self.sid),   # 群聊会话：开关、群里来了新气泡（前端照它重新取 /qun）
                str(workdev.off(self.sid)) if devices.ENABLED else None,   # 工作设备改了，其他设备上也跟着变
                json.dumps(c["autoGo"], sort_keys=True))   # 额度恢复后自动继续：开关、停没停、几点发

    def connect(self) -> Driver:
        """拿到驱动这个会话的 SDK 任务；还没有或已经结束了，就在会话原来的工作目录里续接一个。"""
        if self.driver and self.driver.alive:
            return self.driver
        path = self.session.path
        if isolation.for_sid(self.sid) and path.stem != self.sid:
            raise HTTPException(400, "独立环境的子代理记录只读，请回到主会话继续对话")
        cwd = read_cwd(path, path.stat().st_mtime)
        if not cwd or not tab_path(self, cwd).is_dir():
            raise HTTPException(400, f"找不到该会话的工作目录：{cwd or '会话记录中未记载'}")
        env = isolation.for_sid(self.sid)
        self.driver = new_driver(path.stem, cwd, resume=True, account=self.account, mode=run_mode(self.account, self.mode),
                                 model=launch_model(self.account, env, self.model),
                                 effort=launch_effort(self.effort, self.account, env, self.model))
        self.driver.wakes_from = path   # 续接时从这份记录接回约好的叫醒（chat.Driver.restore_wakes）
        if carried := getattr(self, "carried_wakes", None):   # 切号时从旧驱动带过来的（drop_driver(keep_wakes=True)）
            self.driver.wakes.update(carried)
        self.carried_wakes = None
        return self.driver

    def drop_driver(self, keep_wakes: bool = False):
        """这个驱动不行了：收掉它，下次再要的时候重建一个。keep_wakes（切号时）：它记着的约好的叫醒交给下一个驱动（connect），
        不然新 CLI 到点之前空闲 IDLE_SECS 就被收掉、闹钟跟着没了（续接时 chat.Driver.restore_wakes 还会从记录里再接一遍）。"""
        if self.driver:
            if keep_wakes and self.driver.wakes:
                self.carried_wakes = dict(self.driver.wakes)
            self.driver.task.cancel()
            self.driver = None

    def sync_effort(self):
        """会话的思考强度一律沿用用户最近一次指定的那档，存下来，续接时用 --effort 带上（续接时 CLI 不会恢复 /effort，实测过，
        不存的话 CLI 一收掉再续接就悄悄退回去）。存的是 {effort 哪档, t 什么时候定的, on 从什么时候起 CLI 真的按它跑，还没有是 None}。
        用户指定只有两种：
        - 面板上选（set_effort）：替用户往连着的 CLI 发一句 /effort，CLI 执行了才算用上；没连着的，下次带着 --effort 起来就算用上；
        - 对话里执行了 /effort（网页上打的、终端里打的都写在记录里那条 local_command，参数只在那里有）：从执行的时刻起就是这档。
          没写参数、写错的，CLI 只回用法或报错，不认；auto 是 CLI 认、--effort 不认的一档，续接带不过去，不认。
        回复上记着的实际强度（session.py 的 usedEffort）只用来显示、判断用上了没有（chat_state 的 effortPending），不拿来改存下的：
        它变了不一定是用户的意思（比如 Claude Code 设置里的默认强度被误删，CLI 续接时按自己的默认 medium 跑，
        当时以回复为准，就把两个会话错存成了 medium）。"""
        s, d = self.session, self.driver
        rec = new = efforts.get(self.id)
        gen, seen = self.effort_seen
        cmds = s.effort_cmds[seen if gen == s.gen else 0:]
        self.effort_seen = (s.gen, len(s.effort_cmds))
        for ts, arg in cmds:
            if arg not in EFFORTS:
                continue
            if (t := stamp(ts)) is None:
                print(f"会话 {s.path.stem} 的 /effort {arg} 认不出执行时间（{ts!r}），没跟着改思考强度", flush=True)
                continue
            if not new or t >= new["t"]:   # 比面板上后来选的早的不算
                new = {"effort": arg, "t": t, "on": t}
        if new and new["on"] is None and d and d.alive and d.since >= new["t"] and d.effort == new["effort"]:
            new = {**new, "on": d.since}   # 定下以后新起的 CLI，是带着 --effort 这档起的
        if new == rec:
            return
        if d:
            d.effort_to(new["effort"])
        # 这里可能在事件循环上、也可能在线程里（open_tab），不能 await：写完由写盘线程回调，没存下来要让页面看到，不然下次续接会悄悄退回去
        def done(fut):
            if e := fut.exception():
                if d:
                    d.error = f"思考强度保存失败：{e}"
                print(f"会话 {s.path.stem} 思考强度保存失败：{e}", flush=True)

        remember_effort(self, new).add_done_callback(done)

    async def live_driver(self) -> Driver:
        """拿一个确实能对话的驱动：等它连上并探活，进程已经没了就换一个新的重来。"""
        for attempt in range(2):
            d = self.connect()
            for _ in range(300):        # 等 CLI 连上，最多 30 秒
                if d.client or not d.alive:
                    break
                await asyncio.sleep(0.1)
            if d.client and await d.probe():
                return d
            self.drop_driver()          # 这个不行，收掉它，下一轮重建
            if attempt and d.error:
                raise HTTPException(500, d.error)
        raise HTTPException(500, "无法连接 Claude")


def new_driver(*args, **kw) -> Driver:
    """建驱动时账号不对、找不到 CLI 之类的问题，当成请求错误告诉前端。"""
    try:
        return Driver(*args, **kw)
    except (ValueError, RuntimeError) as e:
        raise HTTPException(400, str(e))


tabs: dict[str, Tab] = {}
# 标签编号（路径的散列）→ 会话编号（文件名）。打标签这类只给标签编号、会话不用先打开的接口，靠它查主人和可见范围；
# 打开过的会话、列出过的卡片都会记进来
tid_sid: dict[str, str] = {}
# 会话编号 → 上下文上限。CLI 连过一次就记下来，存成小文件；以后没连 CLI 也能照常画进度环
LIMITS_FILE = DATA / "ctx_limits.json"
try:
    limits: dict[str, int] = json.loads(LIMITS_FILE.read_text())
except (OSError, ValueError):
    limits = {}


# 会话编号 → 主人自己起的名字。只记在这个小文件里，不去改主人的 .jsonl
TITLES_FILE = DATA / "titles.json"
try:
    titles: dict[str, str] = json.loads(TITLES_FILE.read_text())
except (OSError, ValueError):
    titles = {}

# 会话编号 → 网页上给它选的账号，同样只记在小文件里
ACCOUNTS_FILE = DATA / "session_accounts.json"
try:
    accounts: dict[str, str] = json.loads(ACCOUNTS_FILE.read_text())
except (OSError, ValueError):
    accounts = {}

# 会话编号 → 网页上给它选的权限模式。用户的选择不能只放在内存里：会话没人看一阵就被释放，
# 服务器也会重启，重新打开时要照原样恢复，不能悄悄变回默认
MODES_FILE = DATA / "session_modes.json"
try:
    modes: dict[str, str] = json.loads(MODES_FILE.read_text())
except (OSError, ValueError):
    modes = {}

# 会话编号 → 这个会话定下的思考强度 {effort, t, on}（见 Tab.sync_effort）。和权限模式一样是用户的选择，存下来，
# 释放、重启后照原样恢复；没定过的不在里面
EFFORTS_FILE = DATA / "session_efforts.json"
try:
    efforts: dict[str, dict] = json.loads(EFFORTS_FILE.read_text())
    # 旧数据只存了档位：当成文件最后一次写入时定的、当时就用上了。只会比实际晚，
    # 所以比它早的回复不会被拿来改掉用户选的那档
    _t = EFFORTS_FILE.stat().st_mtime
    efforts = {k: v if isinstance(v, dict) else {"effort": v, "t": _t, "on": _t} for k, v in efforts.items()}
except (OSError, ValueError):
    efforts = {}

# 全局设置：所有设备共用一份（网页设置里的「全局设置」那组），改了推给所有打开着的页面。
# defaultAccount：新会话、以及没选过号的会话用哪个号——某个别名，或 auto（额度最宽裕的）；没设就用启动参数 --account
SETTINGS_FILE = DATA / "settings.json"
try:
    settings: dict = json.loads(SETTINGS_FILE.read_text())
except (OSError, ValueError):
    settings = {}

# 待发的话：会话编号 → [{id, text, ts}]。输入框旁的「+」只存不发，点发送时和输入框里的话一起作为同一条消息发出
STAGED_FILE = DATA / "staged.json"
try:
    staged: dict[str, list[dict]] = json.loads(STAGED_FILE.read_text())
except (OSError, ValueError):
    staged = {}


def save_staged():
    diskq.rewrite(STAGED_FILE, json.dumps(staged, ensure_ascii=False))


# 会话编号 → 打的标签（可以有好几个），也只记在小文件里。标签列表就是这里出现过的全部标签
TAGS_FILE = DATA / "session_tags.json"
try:
    tags: dict[str, list[str]] = json.loads(TAGS_FILE.read_text())
except (OSError, ValueError):
    tags = {}


# 额度记录：按时间先后的一串 {ts, account, source, type, utilization, status, resetsAt}。
# 现在只有 CLI 推来的限额事件（source=event）；以后手动查询的结果也记在这里，所有设备看到的是同一份
QUOTA_FILE = DATA / "quota_log.json"
QUOTA_KEEP = 2000   # 只留最近这么多条
try:
    quota_log: list[dict] = json.loads(QUOTA_FILE.read_text())
except (OSError, ValueError):
    quota_log = []


def record_limit(account: str, info):
    """记下一条限额事件（SDK 的 RateLimitInfo）。"""
    quota_log.append({"ts": time.time(), "account": account, "source": "event",
                      "type": info.rate_limit_type, "utilization": info.utilization,
                      "status": info.status, "resetsAt": info.resets_at})
    del quota_log[:-QUOTA_KEEP]
    # 驱动收到限额事件就在事件循环里调这里：两份文件都交给写盘线程（卡顿记录里这一处有几十次）
    diskq.rewrite(QUOTA_FILE, json.dumps(quota_log, ensure_ascii=False))
    if info.rate_limit_type and info.utilization is not None:   # 额度历史：和状态栏、/usage 同一种格式
        rec = {"ts": quota_log[-1]["ts"], "account": account, "source": "event", "status": info.status,
               info.rate_limit_type: {"used_percentage": info.utilization * 100, "resets_at": info.resets_at}}
        diskq.append(DATA / "quota_history.jsonl", json.dumps(rec, ensure_ascii=False) + "\n")


# 标签名 → 主人给它挑的颜色（前端色板里的第几种）。没挑过的前端按名字自动配色
TAG_COLORS_FILE = DATA / "tag_colors.json"
try:
    tag_colors: dict[str, int] = json.loads(TAG_COLORS_FILE.read_text())
except (OSError, ValueError):
    tag_colors = {}

# 思考跳数：会话编号 → {回复编号 → [每一串连续思考进度事件的条数]}。思考进度是 CLI 实时吐出来的，
# 会话记录里不存，所以只有网页对话收得到；数法和观察台一样（见 chat.Driver._count_think）。
# 一行一条追加进小文件，启动时读回来
THINK_FILE = DATA / "thinking_runs.jsonl"
think: defaultdict[str, dict[str, list[int]]] = defaultdict(dict)
think_ver: Counter = Counter()   # 每个会话记过几回：变了才值得推一次
with contextlib.suppress(OSError):
    for line in THINK_FILE.open():
        with contextlib.suppress(ValueError, KeyError, TypeError):
            r = json.loads(line)
            think[r["session"]].setdefault(r["mid"], []).extend(r["runs"])


LAP_FILE = DATA / "turn_timing.jsonl"   # 每一轮各步的时刻，一轮一行（见 chat.Driver.lap_mark）


def record_lap(d, rec: dict):
    """驱动交来的一轮各步的时刻（chat.Driver._lap_close），追加进 LAP_FILE。以后排查「哪一段慢」时按数字排先后，不靠印象。"""
    diskq.append(LAP_FILE, json.dumps(rec, ensure_ascii=False) + "\n")


def record_lap_marks(sid: str, account: str | None, marks: list, end: str):
    """没交到驱动手上的一轮（核对额度时被拦下、出错）：只有查看器这边的几步，照驱动的格式记一行。"""
    if not marks:
        return
    t0 = min(t for _, t in marks)
    record_lap(None, {"t": round(t0, 3), "sid": sid, "account": account, "end": end, "from": "web",
                      "steps": {n: round(t - t0, 3) for n, t in sorted(marks, key=lambda x: x[1])}, "nReqs": 0, "reqs": []})


def record_think(session: str, mid: str, runs: list[int]):
    """记下这次请求（回复编号）前面的几串思考进度。"""
    think[session].setdefault(mid, []).extend(runs)
    think_ver[session] += 1
    diskq.append(THINK_FILE, json.dumps({"ts": time.time(), "session": session, "mid": mid, "runs": runs}) + "\n")


def clean_tags(names: list[str]) -> list[str]:
    """去掉首尾空白、空的和重复的，每个最长 24 个字，最多 20 个，顺序按主人给的。"""
    out = []
    for n in names:
        n = str(n).strip()[:24]
        if n and n not in out:
            out.append(n)
    return out[:20]


def remember_tags(tid: str, names: list[str]) -> list[str]:
    names = clean_tags(names)
    if names:
        tags[tid] = names
    else:
        tags.pop(tid, None)
    diskq.rewrite(TAGS_FILE, json.dumps(tags, ensure_ascii=False))
    if (sid := tid_sid.get(tid)) and (owner := users.owner_of(sid)):   # 侧边栏卡片上的标签跟上（side_feed_tick）
        side_touched.add(owner)
    return names


def remember_limit(tid: str, value: int | None):
    if not value or limits.get(tid) == value:
        return
    limits[tid] = value
    diskq.rewrite(LIMITS_FILE, json.dumps(limits))   # 推送时 brief 里会调到这里，不能在事件循环里等磁盘
subs: dict[str, set[asyncio.Queue]] = defaultdict(set)   # 会话编号 → 订阅它的推送连接
conn_who: dict[asyncio.Queue, Who] = {}   # 推送连接是谁开的：可见范围改了，看不到的连接要当场撤掉
# 前端带 delta=1 订阅的推送连接：认得 tablesDelta，附带的几张表（DELTA_TABLES）只收变了的条目、自己合并。
# 没带的（升级前打开、还没刷新的页面）照旧收整份：老前端会把思考跳数表整份换掉，收到半份就丢了以前的
delta_conns: set[asyncio.Queue] = set()
DELTA_TABLES = ("calls", "covered", "free", "think", "callPrices")
# 侧边栏随推送下发（见 side_feed_tick）：前端带 side=1 连推送，状态点（连同冷热）、「分身药丸要重取」「侧边栏列表要重取」
# 都从推送来，不再每 3 秒、10 秒、30 秒各问一次（这三样轮询原来占了请求和后端等待时间的大头）。
# side_conns：这条连接是谁开的；side_sent：上次推给它的状态点原文，没变不推；side_touched：这些人点了置顶、分组、改名、标签，下一趟提醒重取列表
side_conns: dict[asyncio.Queue, Who] = {}
side_sent: dict[asyncio.Queue, str] = {}
side_touched: set[str] = set()
server: uvicorn.Server | None = None   # main 里建好；推送连接靠它知道服务器是不是要关了
config = argparse.Namespace(interval=0.2, root=None, readonly=True, account=None, gate_port=None, port=None)


def full_only():
    """只读模式下，凡是要用到 Claude SDK 的接口一律拒绝：发话、打断、新建会话、会话信息、切模型和权限。"""
    if config.readonly:
        raise HTTPException(403, "只读模式下无法与 Claude 对话")


def tab_id(path: Path) -> str:
    """同一个文件总是同一个编号，服务器重启后前端记住的编号也还能用。"""
    return hashlib.sha1(str(path).encode()).hexdigest()[:10]


def get_tab(tid) -> Tab:
    if tid not in tabs:
        raise HTTPException(404, "标签页不存在")
    tab = tabs[tid]
    tab.seen = time.monotonic()
    return tab


def who(request: Request) -> Who:
    """这次请求是谁：单用户实例一律是主人；多用户实例按登录 cookie 认，认不出就是游客。"""
    return users.identify(request.cookies.get(users.COOKIE))


def check_see(me: Who, sid: str):
    if not users.can_see(me, sid):
        raise HTTPException(403, users.hidden_why(me))


def check_alive(sid: str):
    """归档的会话（users.archived）谁都打不开、用不了，要先取消归档。410 让前端认得出是归档了，不是文件不在。"""
    if users.is_archived(sid):
        raise HTTPException(410, users.archived_why(sid))


def seen_tab(tid, me: Who) -> Tab:
    """按编号拿会话，并确认这个人看得到它、它没归档。凡是按会话编号读写的接口都走这里。"""
    tab = get_tab(tid)
    check_see(me, tab.sid)
    check_alive(tab.sid)
    return tab


def used_tab(tid, me: Who) -> Tab:
    """要往会话里发话、驱动它的接口走这里：先得看得到，公开会话还得是它的主人（见 users.use_why）。"""
    tab = seen_tab(tid, me)
    if workflows.is_run(tab.sid):
        raise HTTPException(403, "工作流记录只读，请通过工作流接口操作任务")
    if why := users.use_why(me, tab.sid):
        raise HTTPException(403, why)
    return tab


def hidden_from(me: Who, account: str) -> bool:
    """这个号对这个人藏起来：查看器账号专属的号（instance.admins_only），别人的号清单、额度、自动挑号里都没有它。
    指名要用时由 users.paid_block 拦下（发话、新建会话都经 check_paid）。"""
    return admins_only(account) and not me.admin


def check_paid(me: Who, sid: str | None, account: str):
    """游客、无主会话、余额透支不能用限量号；余额透支但在这个号上还有预定的蓝，用蓝不扣钱，放行（用完由预测拦截停下）。"""
    account = base_account(account)
    def blue_on(payer):
        now = time.time()
        return reserve.blue_left(payer, account, quota(limit=0)["accounts"].get(account) or {}, now) > 0
    if why := users.paid_block(me, sid, account, blue_on):
        raise HTTPException(403, why)


def deny_hidden(sid: str):
    """可见范围或主人改了：订阅着这个会话、却从此看不到它的推送连接，当场告诉它并撤掉订阅。"""
    for tid, tab in tabs.items():
        if tab.sid != sid:
            continue
        for queue in list(subs.get(tid, ())):
            if not users.can_see(conn_who.get(queue, users.GUEST), sid):
                send(queue, json.dumps({"id": tid, "denied": users.hidden_why(conn_who.get(queue, users.GUEST))},
                                       ensure_ascii=False))
                subs[tid].discard(queue)


def send(queue: asyncio.Queue, data: str):
    """推给一条连接；它积压太多说明那台设备跟不上，清空后让它把所有标签重新拉一遍。"""
    try:
        queue.put_nowait(data)
    except asyncio.QueueFull:
        while not queue.empty():
            queue.get_nowait()
        queue.put_nowait('{"all": true}')


def publish(tab: Tab):
    """和上次推送的状态比，有新条目就把新增的那一截推给所有订阅者；换代了就让它们重新拉。
    每次都附带整份 brief，可里面几张表（回复是哪个号发的、预定付了几成、思考跳数）跟着会话一起长，平时只多出一两条：
    实测一个两千多次调用的会话，一条没有新条目的推送有 376KB，几乎全是这三张表，忙的时候一个浏览器十六分钟收了 311MB。
    所以对认得增量的连接（delta_conns），这几张表只推比上一次推送变了的条目；新订阅的连接先整段拉一遍（前端 onopen 时 syncAll），
    拿到的是那一刻的整份，之后的增量都是相对更早一次推送算的，只会多给、不会漏。"""
    old, tab.pushed = tab.pushed, tab.state()
    if old == tab.pushed or not subs.get(tab.id):
        return
    tab.push_n += 1   # 先加再取快照，这一次推送带的 v 就是新编号（见 Tab.push_n）
    if old and old[0] == tab.pushed[0] and old[1] <= tab.pushed[1]:
        msg = {**tab.brief(), "start": old[1], "items": tab.session.items[old[1]:]}
        prev, tab.pushed_tables = tab.pushed_tables, {k: msg.get(k) or {} for k in DELTA_TABLES}
        delta = None if prev is None else {
            "tablesDelta": True,
            **{k: {m: v for m, v in tab.pushed_tables[k].items() if prev[k].get(m) != v} for k in DELTA_TABLES}}
    else:
        msg, delta = {"id": tab.id, "resync": True}, None
    full = small = None
    for queue in subs[tab.id]:
        if delta is not None and queue in delta_conns:
            small = small or json.dumps({**msg, **delta}, ensure_ascii=False)
            send(queue, small)
        else:
            full = full or json.dumps(msg, ensure_ascii=False)
            send(queue, full)


def adopt_new():
    """projects 下还没记主人的会话交给 users.adopt。目录清单按目录修改时间缓存（children），没新文件时几乎不花时间。"""
    if not users.TERMINAL_OWNER:
        return
    sids = [p.stem for d in children(PROJECTS_DIR, "*") if d.is_dir() for p in children(d, "*.jsonl")]
    if n := users.adopt(sids):
        print(f"{n} 个终端里建的会话记到了 {users.TERMINAL_OWNER} 名下", flush=True)


WATCH_SLOW_SECS = 3.0   # 推送循环一圈超过这么多秒就记一笔（见 watch_took）


def watch_took(total: float, took: dict[str, float], slow_tab: tuple[float, str] | None, n_tabs: int):
    """推送循环这一圈慢了：记下一共多久、最慢的几步、读记录最慢的是哪个会话。
    心跳是推送接口自己发的，这个循环卡着时前端不报断线，阶段停在发话时拿到的那一句、新消息也不来，刷新才看到进展
    （表现为「一直显示核对额度」），所以要看是这里哪一步拖的。"""
    steps = "，".join(f"{k} {v:.1f}" for k, v in sorted(took.items(), key=lambda x: -x[1])[:5] if v >= 0.1)
    worst = f"；读记录最慢的会话 {slow_tab[1]} {slow_tab[0]:.1f} 秒" if slow_tab and slow_tab[0] >= 0.1 else ""
    print(f"推送循环一圈花了 {total:.1f} 秒（这段时间新消息和状态都没推出去，{n_tabs} 个会话有人看着）：{steps}{worst}", flush=True)


async def settle_once():
    """一趟分预定：认领终端会话 → 收状态栏记录 → 把新调用分给预定（reserve.process），三步按这个顺序（前两步要赶在分配之前）。
    以前串在推送循环里，重启后第一趟要把全部历史调用过一遍，历史多的实例上一趟近十分钟，
    这段时间谁的新消息和状态都推不出去，用户碰到的「回复不显示」「一直显示核对额度」「停在正在启动」
    都落在重启后的这十分钟里。现在由 watch 另开任务跑，推送循环不等它；慢了照样记一笔。"""
    took: dict[str, float] = {}
    t_all = time.monotonic()
    for name, job, why in (("认领终端会话", adopt_new, "把终端里建的会话记到 terminal_owner 名下失败"),
                           ("收状态栏记录", inbox.collect, "收 Claude 那边记下的额度和调用失败"),
                           ("分预定", lambda: reserve.process(users.owner_of, green_left, estimate_tables, can_pay), "把调用分给预定失败")):
        t0 = time.monotonic()
        try:
            await asyncio.to_thread(job)
        except Exception as e:
            print(f"{why}：{type(e).__name__}: {e}", flush=True)
        took[name] = time.monotonic() - t0
    if (total := time.monotonic() - t_all) > WATCH_SLOW_SECS:
        steps = "，".join(f"{k} {v:.1f}" for k, v in took.items())
        print(f"分预定一趟花了 {total:.1f} 秒（推送不受影响，只是这段时间新调用晚一点分给预定）：{steps}", flush=True)


async def watch():
    """后台循环：只盯着有人订阅的会话，一个文件不管多少台设备在看都只检查一次；没人看的久了就释放。"""
    settled = went = resumed = named = subbed = busy_probed = heated = lived = routed = side_fed = said_at = 0.0
    side_job: asyncio.Task | None = None   # 正在跑的那一趟侧边栏推送（side_feed_tick）
    working_err = live_err = ""
    settling: asyncio.Task | None = None   # 正在跑的那一趟分预定（settle_once）
    heating: asyncio.Task | None = None    # 正在跑的那一趟会话冷热（heat_tick）
    route_job: asyncio.Task | None = None  # 正在跑的那一趟挑号（route_tick）
    resuming: asyncio.Task | None = None   # 正在跑的那一圈重启后续上（resume_round）
    saying: asyncio.Task | None = None     # 正在跑的那一圈核对替人发的话送到没有（say_tick）
    subbing: asyncio.Task | None = None    # 正在跑的那一圈子会话汇报（sub_tick）
    while True:
        now = time.monotonic()
        took: dict[str, float] = {}   # 这一圈各步花的秒数，慢了才打出来（watch_took）
        slow_tab = None               # 这一圈读记录最慢的会话：(秒数, 会话编号)

        def lap(name, t0):
            took[name] = took.get(name, 0.0) + time.monotonic() - t0

        if now - went > AUTO_GO_GAP:   # 额度恢复后自动继续：看停着的会话到点没有（见 auto_go_tick）
            went = now
            t0 = time.monotonic()
            try:
                await auto_go_tick()
            except Exception as e:
                print(f"额度恢复后自动继续那一圈出错：{type(e).__name__}: {e}\n{traceback.format_exc()}", flush=True)
            lap("自动继续", t0)
        if not config.readonly:   # 按估计拦下的先复核（recheck_tick），分身组额度用完一起停、组长切号发通知（group_tick）
            t0 = time.monotonic()
            try:
                await recheck_tick()
                if group_pending:
                    await group_tick()
            except Exception as e:
                print(f"拦下后复核、分身组联动那一圈出错：{type(e).__name__}: {e}\n{traceback.format_exc()}", flush=True)
            lap("拦下后复核", t0)
        if not config.readonly:   # Claude 干到一半被预测拦截拦下：这一轮停下以后自动切号接着干（见 switch_tick）
            t0 = time.monotonic()
            try:
                await switch_tick()
            except Exception as e:
                print(f"拦下后自动切号那一圈出错：{type(e).__name__}: {e}\n{traceback.format_exc()}", flush=True)
            lap("拦下后切号", t0)
        if not config.readonly and now - busy_probed > BUSY_PROBE_GAP:   # 一直在跑也定时查额度（见 busy_probe）
            busy_probed = now
            try:
                busy_probe()
            except Exception as e:
                print(f"一直在跑的号定时查额度那一圈出错：{type(e).__name__}: {e}", flush=True)
        if not config.readonly:   # 重启后自动续上：一直记着谁在干活；起来一会儿以后把上次停下时在干活的续上（见 resume_round）
            t0 = time.monotonic()
            try:
                note_working()
                working_err = ""
            except Exception as e:
                if f"{e}" != working_err:   # 同一个错只说一次，不每圈刷屏
                    working_err = f"{e}"
                    print(f"没记下哪些会话在干活（重启后自动续上要用）：{type(e).__name__}: {e}", flush=True)
            # 续上一圈要逐个拉起 CLI，以前串在推送循环里，重启后会话一多就要占很久，这段时间谁的消息都推不出去：
            # 和分预定一样另开任务跑，上一圈没完不开新的
            if (resume_todo and now - resumed > RESUME_GAP and time.time() - STARTED > RESUME_SETTLE
                    and not (resuming and not resuming.done())):
                resumed = now
                resuming = asyncio.create_task(resume_round())
            lap("记下在干活的", t0)
        # 替人发的话送到没有（见 say_watch）：要拉起 CLI、重发，另开任务跑，上一圈没完不开新的
        if not config.readonly and say_watch and now - said_at > SAY_GAP and not (saying and not saying.done()):
            said_at = now
            saying = asyncio.create_task(say_tick())
        if not config.readonly and now - lived > LIVE_GAP:   # 哪些会话在跑写进数据目录，给回忆（sessions.py，另一个进程）读（见 note_live）
            lived = now
            try:
                note_live()
                live_err = ""
            except Exception as e:
                if f"{e}" != live_err:   # 同一个错只说一次
                    live_err = f"{e}"
                    print(f"没记下哪些会话在跑（回忆要用）：{type(e).__name__}: {e}", flush=True)
        if not config.readonly and now - named > NAME_GAP and naming.pending():   # AI 起的名字等 Claude 停下再写（见 apply_names）
            named = now
            t0 = time.monotonic()
            try:
                await apply_names()
            except Exception as e:
                print(f"写 AI 起的名字那一圈出错：{type(e).__name__}: {e}\n{traceback.format_exc()}", flush=True)
            lap("AI 起名", t0)
        # 子会话的汇报发回父会话（见 sub_tick）：每个父会话都要拉起 CLI、核对额度，以前串在推送循环里，
        # 重启后一圈能占一两分钟、推送跟着停；和续上一样另开任务跑，上一圈没完不开新的
        if (not config.readonly and now - subbed > SUB_GAP and not (subbing and not subbing.done())
                and subsessions.due_parents()):
            subbed = now
            subbing = asyncio.create_task(sub_tick_safe())
        t0 = time.monotonic()
        try:   # 新记下的调用（网页对话一轮结束时才写）：气泡上的号、限量色和花费要跟上
            await asyncio.to_thread(users.refresh_calls)
        except Exception as e:
            print(f"读调用记录 api_calls.jsonl 失败：{e}", flush=True)
        lap("读调用记录", t0)
        # 新的调用里有预定的人发的：定下由哪几批的蓝来付。这一趟另开一个任务跑，推送循环不等它（见 settle_once）；
        # 上一趟还没跑完就不开新的，process 一次只跑一个
        if now - settled > SETTLE_SECS and not (settling and not settling.done()):
            settled = now
            settling = asyncio.create_task(settle_once())
            if devices.ENABLED and not config.readonly:   # 设备页：记电脑最后在线、登记报到好的电脑（自己的线程里跑，见 devices.tick）
                devices.kick()
        # 会话冷热（见 heat_tick）：同样另开任务，上一趟没跑完不开新的
        if now - heated > HEAT_GAP and not (heating and not heating.done()):
            heated = now
            heating = asyncio.create_task(heat_tick())
        # 挑号（各号上的会话、冷了的会话下次用哪个号，见 route_tick）：同样另开任务，上一趟没跑完不开新的
        if now - routed > ROUTE_GAP and not (route_job and not route_job.done()):
            routed = now
            route_job = asyncio.create_task(route_tick())
        # 侧边栏随推送下发（见 side_feed_tick）：有带 side=1 的连接才扫；同样另开任务，上一趟没跑完不开新的。
        # 没人连着时把上一趟的清掉，下次有人连上那一趟不拿很久以前的去比
        if not side_conns:
            side_prev["scan"] = None
        elif now - side_fed > SIDE_FEED_GAP and not (side_job and not side_job.done()):
            side_fed = now
            side_job = asyncio.create_task(side_feed_safe())
        n_tabs = 0
        for tab in list(tabs.values()):
            if subs.get(tab.id):
                n_tabs += 1
                tab.seen = now
                t0 = time.monotonic()
                await asyncio.to_thread(tab.session.poll)
                lap("读会话记录", t0)
                dt = time.monotonic() - t0
                if slow_tab is None or dt > slow_tab[0]:
                    slow_tab = (dt, tab.sid)
                tab.sync_effort()
                # 总消耗放到线程里补算：长会话一次一百多毫秒，放在这里会卡住所有请求和推送（见 Tab.refresh_spent）。
                # 也不等它算完：重启后账本全空，一个个等的话一圈要几十秒，这段时间谁的消息都推不出去；
                # 算完 spent_ver 加一，下一圈自然再推
                if tab.spent_due():
                    tab.kick_spent()
                t0 = time.monotonic()
                publish(tab)
                lap("推送", t0)
            elif now - tab.seen > EVICT_SECS and not (tab.driver and tab.driver.alive):
                tabs.pop(tab.id, None)
        t0 = time.monotonic()
        for b in list(births.values()):   # 网页新建、还没写出记录的会话（见 Birth）
            publish_birth(b)
            if b.done_at and now - b.done_at > BIRTH_KEEP_SECS:
                births.pop(b.id, None)
        lap("新建会话", t0)
        if (total := time.monotonic() - now) > WATCH_SLOW_SECS:
            watch_took(total, took, slow_tab, n_tabs)
        await asyncio.sleep(config.interval)


LOOP_LAG_SECS = 1.0   # 事件循环晚醒超过这么多秒就记一笔
SLOW_SECS = 3.0       # 请求过了这么多秒才回响应头就记一笔


LOOP_BEAT = 0.25      # 事件循环多久报一次平安，看门线程也按这个间隔看
loop_beat = time.monotonic()   # 事件循环最近一次报平安的时刻（看门线程读）


async def watch_loop_lag():
    """每 LOOP_BEAT 秒醒一次，报平安给看门线程（watchdog）；醒晚了说明事件循环被什么卡住了（有同步的慢操作占着它），
    这段时间所有请求和推送都停着。出过两个实例的推送一起断了三分多钟的事，事后分不清是查看器卡住还是通路卡住，所以记下来。
    这一行在卡完以后才写得出来，卡在哪一行由看门线程当场记。"""
    global loop_beat
    t = loop_beat = time.monotonic()
    while True:
        await asyncio.sleep(LOOP_BEAT)
        # 醒来先报平安再写日志：写日志也要抢全局锁，晚报的话看门线程会把写这一行的那一刻当成还卡着、记一份没用的调用栈
        now = loop_beat = time.monotonic()
        if (late := now - t - LOOP_BEAT) > LOOP_LAG_SECS:
            print(f"事件循环卡了 {late:.1f} 秒：这段时间所有请求和推送都停着", flush=True)
        t = now


# 线程最里面的那一帧是这些（文件名, 函数名）时算闲着：在等任务、等锁、等网络、等计时，不可能占着全局锁
IDLE_FRAMES = {("threading.py", "wait"), ("threading.py", "_wait_for_tstate_lock"), ("thread.py", "_worker"),
               ("queue.py", "get"), ("selectors.py", "select"), ("hostfs.py", "_recv")}
WATCH_THREAD_FRAMES = 14   # 其他线程每个只记最里面这么多帧


def watchdog(loop_thread: int, stop: threading.Event):
    """看门线程：事件循环超过 LOOP_LAG_SECS 秒没报平安，就把它这时正在执行的调用栈记进日志，一次卡顿只记一份。
    卡完以后才知道卡了多久（watch_loop_lag 那一行），卡在哪一行只能趁它卡着的时候看，所以单独开一个线程。
    只读调用栈，不碰事件循环里的任何东西；每 LOOP_BEAT 秒醒一次比一下时间，开销可以忽略。
    同时记下其他正在干活的线程（闲着的按 IDLE_FRAMES 跳过）：事件循环自己没做慢事、却被线程池里解析大文件的线程抢走了全局锁时
    （比如对一行几十 MB 的记录做 json.loads，整段不放锁），它的栈只停在等锁的那一行，看不出原因，原因在别的线程栈里
    （测试实例上记到过一次 1 秒的卡顿，栈停在写日志那一行，就是这样）。
    占着锁的是一整段 C 调用时，看门线程自己也抢不到锁，要等那段做完才记得下来，所以记到的是它刚做完、还没离开调用它的那几行
    （拿故意卡住事件循环的测试接口试过：栈里照样看得到 json.loads 那一行和调用它的函数；线程名可能已经取不到，只写编号）。"""
    # 已经记过的那次卡顿是从哪次报平安以后开始的。起头当成记过了：线程起来时 watch_loop_lag 可能还没轮上，
    # 手上的报平安时刻还是导入模块那一刻的，不能当成卡顿
    dumped = loop_beat
    me = threading.get_ident()
    snapped = 0.0   # 最近一次因为请求等太久抓快照的时刻（pending_snap）
    while not stop.wait(LOOP_BEAT):
        try:
            snapped = pending_snap(me, snapped)
        except Exception as e:   # 只是记日志的，出错不能把看门线程带走
            print(f"请求等太久时抓线程快照出错：{type(e).__name__}: {e}", flush=True)
            snapped = time.monotonic()
        beat = loop_beat
        if time.monotonic() - beat <= LOOP_LAG_SECS or beat == dumped:
            continue
        dumped = beat
        # 先把各线程的栈一口气抽出来再慢慢排版：抽的时候别的线程还在跑，拖久了看到的就是它们后来走到的地方
        names = {t.ident: t.name for t in threading.enumerate()}
        frames = sys._current_frames()
        frame = frames.get(loop_thread)
        loop_stack = traceback.extract_stack(frame)[-25:] if frame else None
        busy_stacks = [(ident, traceback.extract_stack(f)[-WATCH_THREAD_FRAMES:]) for ident, f in frames.items()
                       if ident not in (loop_thread, me)
                       and (f.f_code.co_filename.rsplit("/", 1)[-1], f.f_code.co_name) not in IDLE_FRAMES]
        del frames, frame
        stack = "".join(traceback.format_list(loop_stack)) if loop_stack else "（取不到事件循环线程的调用栈）\n"
        others = [f"--- 线程 {names.get(ident, ident)}\n" + "".join(traceback.format_list(s)).rstrip() for ident, s in busy_stacks]
        busy = ("\n其他正在干活的线程（事件循环自己没做慢事时，多半是它们占着全局锁）：\n" + "\n".join(others)) if others \
            else "\n没有别的线程在干活"
        print(f"事件循环已经卡了 {time.monotonic() - beat:.1f} 秒，它这时正在执行（最里面的在最后）：\n{stack.rstrip()}{busy}", flush=True)


PENDING_SNAP_SECS = 10   # 有请求过了这么多秒还没回响应头，就抓一份线程快照（pending_snap）
PENDING_SNAP_GAP = 60    # 两份之间至少隔这么多秒
in_flight: dict[int, tuple[float, str]] = {}   # 还没回响应头的请求：编号 → (开始的时刻, 方法和路径)，SlowRequests 记


def pending_snap(me: int, last: float) -> float:
    """看门线程每圈调：事件循环没卡、请求却等了好久时（比如重启后轻接口也要等几十秒，事件循环却一次都没卡过，
    看门线程没抓快照，看不出线程池里在等什么），把干活的线程按最里面几帧归类、数个数记进日志。返回最近一次抓的时刻。"""
    now = time.monotonic()
    if now - last < PENDING_SNAP_GAP or not in_flight:
        return last
    old = [(now - t, r) for t, r in list(in_flight.values()) if now - t > PENDING_SNAP_SECS]
    if not old:
        return last
    frames = sys._current_frames()
    groups: dict[str, int] = Counter()
    for ident, f in frames.items():
        if ident == me or (f.f_code.co_filename.rsplit("/", 1)[-1], f.f_code.co_name) in IDLE_FRAMES:
            continue
        groups["".join(traceback.format_list(traceback.extract_stack(f)[-6:])).rstrip()] += 1
    del frames
    waits = Counter(r for _, r in old)
    head = "，".join(f"{r} {n} 个" for r, n in waits.most_common(8))
    body = "\n".join(f"--- {n} 个线程停在：\n{s}" for s, n in groups.most_common(8))
    print(f"有 {len(old)} 个请求等了 {PENDING_SNAP_SECS} 秒以上还没回（最久 {max(o[0] for o in old):.0f} 秒；{head}），"
          f"事件循环没卡，干活的线程按最里面几帧归类：\n{body or '没有别的线程在干活'}", flush=True)
    return now


class SlowRequests:
    """过了 SLOW_SECS 秒才回响应头的请求记一笔（哪个接口、等了多久）。推送连接只看它多久回头，连着的时长不算。
    写成原生 ASGI 中间件：只多包一层 send，不碰响应体，推送的长连接照常一段段往外送。
    上传大文件时收请求体的时间也算在里面。"""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        t0 = time.monotonic()
        # 分享凭证放在地址里，慢请求日志也不能把它原样记下来。
        route = "/share/[凭证]" if scope["path"].startswith("/share/") else scope["path"]
        answered = False
        key = id(scope)
        # 推送连接、长等待的接口（ccsub --wait 之类）本来就久，不算进「等太久」（pending_snap）
        if not route.endswith(("/events", "/stream")) and "/wait" not in route:
            in_flight[key] = (t0, f"{scope['method']} {re.sub(r'/[0-9a-f]{8,}', '/…', route)}")

        async def timed_send(message):
            nonlocal answered
            if not answered and message["type"] == "http.response.start":
                answered = True
                in_flight.pop(key, None)
                if (spent := time.monotonic() - t0) > SLOW_SECS:
                    print(f"慢请求：{scope['method']} {route} 过了 {spent:.1f} 秒才回响应头（{message['status']}）", flush=True)
            await send(message)

        try:
            await self.app(scope, receive, timed_send)
        finally:
            in_flight.pop(key, None)
            if not answered and (spent := time.monotonic() - t0) > SLOW_SECS:
                print(f"慢请求：{scope['method']} {route} 过了 {spent:.1f} 秒，没回响应头就结束了（浏览器断开或出错）", flush=True)


class StampedStream:
    """标准输出、标准错误每行前面加上时间：日志原来没有时间戳，出了状况对不上是几点。
    print 可能从好几个线程来（asyncio.to_thread），加锁免得两行的时间戳插到一起；子进程直接写文件描述符的输出不经过这里，没有时间戳。
    真正往文件里写、刷盘的是一个「日志」线程：日志文件所在的磁盘慢时事件循环上 print(flush=True) 那一下卡过 3.6 秒。
    标准输出、标准错误共用这一个线程和一条队列，两边交进来的先后就是写进文件的先后；退出前 drain 把排着的写完（atexit）。"""
    _cv = threading.Condition()
    _queue: list = []          # (原来的流, 一段文字)
    _thread: threading.Thread | None = None

    def __init__(self, raw):
        self.raw, self.fresh = raw, True

    def write(self, s):
        if not s:
            return 0
        with self._cv:
            out = []
            for piece in re.findall(r"[^\n]*\n|[^\n]+", s):
                if self.fresh:
                    out.append(time.strftime("%m-%d %H:%M:%S "))
                out.append(piece)
                self.fresh = piece.endswith("\n")
            self._queue.append((self.raw, "".join(out)))
            if StampedStream._thread is None:
                StampedStream._thread = threading.Thread(target=StampedStream._run, name="日志", daemon=True)
                StampedStream._thread.start()
                atexit.register(StampedStream.drain)
            self._cv.notify_all()
        return len(s)

    def flush(self):   # 刷盘由日志线程每批写完就做，这里不等
        pass

    _busy = False              # 日志线程手上正有一批在写（drain 要等它写完）

    @classmethod
    def _run(cls):
        while True:
            with cls._cv:
                while not cls._queue:
                    cls._cv.wait()
                batch, cls._queue[:] = list(cls._queue), []
                cls._busy = True
            left = []
            try:
                touched = []
                for i, (raw, text) in enumerate(batch):
                    try:
                        raw.write(text)
                    except (OSError, ValueError):   # 日志文件本身写不进去（磁盘满）没处可说：这段和后面的排回去，过一会儿再写，不丢
                        left = batch[i:]
                        break
                    if raw not in touched:
                        touched.append(raw)
                for raw in touched:
                    with contextlib.suppress(OSError, ValueError):   # 没刷下去的留在流的缓冲里，下一批写完再刷
                        raw.flush()
            finally:
                with cls._cv:
                    cls._queue[:0] = left
                    cls._busy = False
                    cls._cv.notify_all()
            if left:
                time.sleep(5)

    @classmethod
    def drain(cls, timeout: float = 5.0):
        """等排着的日志写完，最多等 timeout 秒。"""
        end = time.monotonic() + timeout
        with cls._cv:
            while (cls._queue or cls._busy) and (left := end - time.monotonic()) > 0:
                cls._cv.wait(left)

    def __getattr__(self, name):   # isatty、fileno、encoding 这些照原样
        return getattr(self.raw, name)


@asynccontextmanager
async def lifespan(_):
    # 接口线程池放大（默认 40）：算账交给 users 的算账线程池，接口线程在那儿等着、不占 CPU（users._heavy）。
    # 重启后几十个页面一起打开时等着的有好几十个，默认的 40 个被它们占满，首页、静态文件、推送都要排队（首页等过 56 秒）
    import anyio.to_thread
    anyio.to_thread.current_default_thread_limiter().total_tokens = THREADS
    # 调用表存盘（见 calls.py「存盘」）：重启后不用把全组的会话记录从头读一遍才拿得到调用；
    # 花费视图里不再变化的文件拆好的也存盘（见 spendmap.py「存盘」）：重启后第一次打开大会话的花费不用从头拆
    try:
        calls.enable_disk(DATA / "calls_cache")
    except (OSError, ValueError) as e:   # ValueError：算存盘版本时出错（codever.py）
        print(f"调用表存盘开不了（{e}），重启后照旧从头读", flush=True)
    try:
        spendmap.enable_disk(DATA / "spend_cache")
    except (OSError, ValueError) as e:
        print(f"花费存盘开不了（{e}），重启后照旧从头拆", flush=True)
    # 总览卡片的标题这些也存盘（见 cardcache.py）：重启后第一次打开「全部会话」不用把每个会话文件的末尾读一遍
    try:
        cardcache.enable_disk(DATA / "card_cache")
    except OSError as e:
        print(f"卡片存盘开不了（{e}），重启后标题这些照旧现读", flush=True)
    # 号的额度换算和预定下单时记下的不一样（升了套餐、改了 quota_of 再重启）：还没过期的那几批列进日志，由查看器账号定要不要撤了重订
    for line in reserve.conversion_report(time.time()):
        print(f"额度换算和下单时不一样：{line}", flush=True)
    if not config.readonly:   # 网络闸门要在这个事件循环里起；起不来查看器照旧能看，但不许拉起 CLI（chat.check_proxy）
        import chat
        try:
            await gate.start(config.gate_port)
            from instance import DEFAULT_PROXY_PORT, PROXY_TABLE
            print(f"网络闸门在 127.0.0.1:{config.gate_port}，"
                  + (f"按号转给各自的代理端口（{PROXY_TABLE}，没写的号走 {DEFAULT_PROXY_PORT}）" if PROXY_TABLE
                     else f"经本机代理 127.0.0.1:{DEFAULT_PROXY_PORT} 出网" if DEFAULT_PROXY_PORT else "直连出网"), flush=True)
        except OSError as e:
            print(f"网络闸门起不来（端口 {config.gate_port}：{e}），网页对话拉不起 Claude，换个 --gate-port 重启", flush=True)
        import sshgw   # ssh 门卫：配了 gw_socket 才开（见 sshgw.py）
        sshgw.drivers = lambda: list(chat.LIVE)
        try:
            sshgw.start()
        except OSError as e:
            print(f"ssh 门卫起不来（{e}），会话里的 ccssh 用不了", flush=True)
        await workflows.start(sys.modules[__name__])
        summary_tasks.add(asyncio.create_task(summary_loop()))   # 会话摘要的后台清点（summaries.py）
        personas.drivers = lambda: list(chat.LIVE)   # 人设卡接口 ccpersona：认人和门卫一样（见 personas.py）
        try:
            personas.start(config.port)
        except OSError as e:
            print(f"人设卡接口起不来（{e}），会话里的 ccpersona 用不了，网页上照样能管人设卡", flush=True)
        install_subsessions(asyncio.get_running_loop())   # ccsub 从人设卡接口的线程里来，开子会话要交回事件循环
        if n := report_seen_backfill():   # 汇报算已读以前就报回去的分身、子会话，起来时补记，跑几次都一样
            print(f"启动时把 {n} 个已经报回父会话的分身、子会话记成看过", flush=True)
        asyncio.get_running_loop().add_signal_handler(signal.SIGUSR1, reload_personas)
        # 运行 Claude 的用户要用的文件权限（guest_files.py）：缺了 CLI 拉不起来。只记进日志、照常起服务，
        # 这时停下来 systemd 会反复拉起，大家连网页都打不开；拉起失败时用户那边看得到 CLI 报的原因（chat.Driver 的 stderr）
        import guest_files
        for line in await asyncio.to_thread(guest_files.problems):
            print(f"启动自检：{line}，这个实例拉起的 CLI 会失败（补法见 guest_files.py）", flush=True)
        # 归档改名以前记在 session_deleted.json：新文件还没有就写一份（只读实例不写，见 users.archived_from_old）
        try:
            if note := users.migrate_archived():
                print(note, flush=True)
        except HTTPException as e:
            print(f"归档记录迁移没写成（{e.detail}），这次照旧按旧文件里的记录算，下次起来再试", flush=True)
    try:   # 配置热重读的口令（reload_config.py 读它）；写不了只是同步脚本触发不了重读，查看器账号在网页上照样能调
        write_reload_token()
    except OSError as e:
        print(f"重读配置的口令写不了（{e}），同步脚本触发不了热重读，要用查看器账号调 /api/admin/config/reload", flush=True)
    if not config.readonly:
        await api_gateway._ACTIVE.start_bridge()
    await asyncio.to_thread(platform_costs.ensure_prices)
    task = asyncio.create_task(watch())
    lag = asyncio.create_task(watch_loop_lag())
    cost_poll = asyncio.create_task(platform_costs.poll()) if not config.readonly and (platform_costs.accounts() or any(r.get('billing') == 'upstream' for r in REMOTE.values())) else None
    stop_watchdog = threading.Event()
    threading.Thread(target=watchdog, args=(threading.get_ident(), stop_watchdog), name="看门", daemon=True).start()
    yield
    task.cancel()
    lag.cancel()
    if cost_poll:
        cost_poll.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await cost_poll
    stop_watchdog.set()
    await shutdown()


# 关服务的时限（秒）：服务定义的 TimeoutStopSec 是 20 时，超了被强杀，排着没写的小文件、最后几行日志都丢。
# 推送连接等 1 秒（main 里 timeout_graceful_shutdown），收工作流、收驱动、存调用表三件同时做、共用 STOP_MAIN，
# 关接口桥 STOP_BRIDGE，最后写盘 STOP_FLUSH，加起来 14 秒以内
STOP_MAIN = 6
STOP_BRIDGE = 2
STOP_FLUSH = 5
CLI_EOF_GRACE = 1.0   # 关掉 CLI 的输入以后等它自己退出多久，过了还在的直接发终止信号（见 close_drivers）


async def close_drivers():
    """收掉所有网页对话的 CLI。SDK 断开时先关输入、等 CLI 自己退出，固定等满 5 秒才发终止信号；空闲的 CLI 一关输入就退，
    正在干活的不退，所以以前每次关服务都要干等这 5 秒。
    重启时正在干活的那一轮反正要被掐断，所以只等 CLI_EOF_GRACE 让空闲的写完退出，还在的由这里直接发终止信号：
    SDK 拉起的进程就是 CLI 本身（启动脚本一路 exec），以另一个系统用户运行 Claude 的实例拉起的是转发信号的 sudo（它的真实用户是查看器自己，发得动）。"""
    pending, procs = [], []

    def grab(d):   # 取消以后驱动的 client 会被清掉，先把进程拿下来
        client = d.client or getattr(d, "starting_client", None)
        procs.append(getattr(getattr(client, "_transport", None), "_process", None))
        pending.append(d.task)

    for tab in tabs.values():
        if tab.driver:
            grab(tab.driver)
        tab.drop_driver()
    for birth in births.values():
        if birth.driver and birth.driver.alive:
            grab(birth.driver)
            birth.driver.task.cancel()
    if not pending:
        return
    _, rest = await asyncio.wait(pending, timeout=CLI_EOF_GRACE)
    if rest:
        n = 0
        for proc in procs:
            if proc is not None and proc.returncode is None:
                with contextlib.suppress(OSError):
                    proc.send_signal(signal.SIGTERM)
                    n += 1
        print(f"关服务：{len(pending) - len(rest)} 个对话的 CLI 关输入后自己退了，{n} 个还在干活，发了终止信号", flush=True)
        await asyncio.wait(rest)


async def shutdown():
    """关服务（lifespan 的后半）：各步限时、能同时做的同时做，每步的耗时记进日志。
    先等驱动把跨用户的 sudo/CLI 收尾：立即关闭事件循环会中断 disconnect，留下后台重试进程。
    工作流停止接单、收掉任务以后才关闭闸门，避免后台任务仍在发请求。"""
    took, t_all = {}, time.monotonic()
    # 排着的总消耗重算不用再算了（进程退出时要等这个线程池里的活，排着的不撤会拖住退出）；正在算的照旧算完
    SPENT_POOL.shutdown(wait=False, cancel_futures=True)

    async def step(name, aw, limit):
        t0 = time.monotonic()
        try:
            await asyncio.wait_for(aw, limit)
        except asyncio.TimeoutError:
            print(f"关服务：{name}过了 {limit} 秒还没做完，不等了", flush=True)
        except Exception as e:
            print(f"关服务：{name}出错：{type(e).__name__}: {e}", flush=True)
        took[name] = time.monotonic() - t0

    # 调用表最后存一次：上次存盘以后读到的新调用，重启后就不用再读
    await asyncio.gather(step("收工作流", workflows.stop(), STOP_MAIN), step("收对话", close_drivers(), STOP_MAIN),
                         step("存调用表", asyncio.to_thread(calls.save_dirty), STOP_MAIN))
    await step("关接口桥", api_gateway._ACTIVE.stop_bridge(), STOP_BRIDGE)
    t0 = time.monotonic()
    gate.stop()
    if not config.readonly:
        import sshgw
        sshgw.stop()
        personas.stop()
    took["关闸门和门卫"] = time.monotonic() - t0
    # 写盘线程排着的小文件最后写完（驱动收尾、闸门关连接时还会交来几份，所以放在最后）
    await step("写盘", asyncio.to_thread(diskq.flush, STOP_FLUSH), STOP_FLUSH + 1)
    # 之后事件循环关闭时还要等线程池里没做完的活（asyncio.to_thread、run_in_executor）：这一行到进程退出的时间（systemd 的 Stopped）就是它
    pool = sum(1 for t in threading.enumerate() if t.name.startswith("asyncio_"))
    print(f"关服务：收尾 {time.monotonic() - t_all:.1f} 秒（" + "，".join(f"{k} {v:.1f}" for k, v in took.items())
          + f"），线程池现有 {pool} 个线程", flush=True)


def reload_personas():
    """kill -USR1 <查看器的进程号>：就地重新加载 personas.py，改了人设卡的规矩（核对、上限、钩子怎么交给 Claude Code）不用重启实例、
    不打断正在跑的对话。卡和快照每改一次都已经落盘，重新加载时从文件读回来；
    各处都是用到时才取 personas.xxx，换掉的是同一个模块对象里的内容。ccpersona 的套接字关掉重开，中间那一下连不上会报错让 AI 重试。
    只管 personas.py：别的后端代码改了照样要重启。文字钩子由 persona_hook 每次现读，改它连这一步都不用。"""
    import importlib
    try:
        with personas._lock:
            personas.stop()
            importlib.reload(personas)
        print("人设卡模块重新加载好了", flush=True)
    except Exception:
        print(f"人设卡模块重新加载失败，还在用原来的：{traceback.format_exc()}", flush=True)
    personas.drivers = lambda: list(chat.LIVE)
    try:
        personas.start(config.port)
    except OSError as e:
        print(f"人设卡接口起不来（{e}），会话里的 ccpersona 用不了，网页上照样能管人设卡", flush=True)


app = FastAPI(lifespan=lifespan)
api_gateway.install(sys.modules[__name__])


@app.exception_handler(PermissionError)
async def file_permission_denied(request, exc):
    return JSONResponse(status_code=403, content={"detail": "当前系统用户没有访问该文件或目录的权限"})


@app.middleware("http")
async def no_cache(request, call_next):
    """让浏览器每次都先确认文件有没有更新，免得改完前端还在用缓存里的旧脚本。
    图片例外：一张图只对应记录里固定的那一处，永远不会变，让浏览器放心存着。
    头像取成功时也例外：地址带着版本，换了头像地址就变（get_avatar 自己写长缓存）；没取到（404）照旧不缓存"""
    response = await call_next(request)
    if request.url.path.startswith(("/v1/", "/api/access-keys", "/api/api-sessions")):
        response.headers["Cache-Control"] = "no-store"   # 密钥及模型内容不能进浏览器缓存
    elif request.url.path == "/api/avatar" and request.method == "GET" and response.status_code == 200:
        pass
    elif "/image/" not in request.url.path:
        response.headers["Cache-Control"] = "no-cache"
    return response


app.add_middleware(SlowRequests)   # 最后加的在最外层，量到的时间包括上面那层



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


@app.get("/api/environments")
def get_environments(me: Who = Depends(who)):
    out = isolation.info(me.name)
    # 新会话标签页选了独立环境、没选强度时，CLI 按这个环境自己的设置跑（见 settings_effort），前端照它写；GPT 号的默认模型前端另换
    env = isolation.get(me.name) if me.name else None
    out["effort"] = settings_effort("", env) if env else None
    # 共用环境运行 Claude 的那个用户的家目录：新会话页工作区那颗药丸填它的绝对路径（独立环境的在 environment.home）
    out["sharedHome"] = str(hostfs.HOME)
    return out


@app.post("/api/environments", dependencies=[Depends(full_only)])
def create_environment(me: Who = Depends(who)):
    if not me.name:
        raise HTTPException(401, "请登录后创建独立环境")
    return private_call(isolation.create, me.name)


class NewTab(BaseModel):
    path: str = ""
    sid: str = ""   # 分享链接只带会话编号，服务器自己去找文件
    # 是不是用户正在看的那个（前端带上）：正在看的直接解析，后台恢复的排队（见 open_tab_async）。
    # 旧网页不带（None），当作后台排队：只改先后、不丢东西，重启后旧网页一起冲上来也压得住
    focus: bool | None = None


@app.get("/api/config")
def get_config(me: Who = Depends(who)):
    exposed = set(api_gateway.allowed_accounts()) if api_gateway.enabled() and not config.readonly else set()
    return {"root": config.root, "readonly": config.readonly, "account": default_account()[0], "call": CALL,
            # host：机器在界面上的叫法；xxlb：部署者放好了看板娘的模型；pcSetupUrl：装卸电脑脚本对外的地址（都见 instance.py）
            "host": HOST_NAME, "xxlb": XXLB, "pcSetupUrl": PC_SETUP_URL,
            # proxy 是手工登记的代理端口和节点地区（见 instance.py），没登记的给 null
            # effort：这个号设置里写的思考强度，会话没选过强度时就用它（见 settings_effort）
            # gpt：是不是 GPT 号（模型下拉换成 GPT 的模型，auto 权限模式在它上面按 dontAsk 跑，见 run_mode）
            # family：哪一家的号（claude / gpt / deepseek，模型下拉按它列这家的模型，见 instance.account_family）；
            # api：按 token 付费的 API 号写这家的名字（账号面板上写余额，不画额度血条），不是就是 null
            "accounts": [{"name": a, "banned": a in BANNED, "note": BANNED.get(a, ""), "paid": a in PAID,
                          "proxy": PROXIES.get(a), "effort": settings_effort(a), "gpt": a in GPT, "family": account_family(a),
                          "api": api_relay.vendor(a)["name"] if a in API else None,
                          # relay：中转站号能选的模型（[{value, label}]，第一个是默认；label 是配置里写的下拉名字，没写是 null，前端照 Claude 模型的叫法），
                          # 前端的模型下拉、缓存估价（中转站缓存默认一小时）按它认，不认站名
                          "relay": {"models": [{"value": m, "label": RELAY[a]["labels"].get(m)} for m in RELAY[a]["models"]]}
                                   if a in RELAY else None,
                          "costAudit": platform_costs.enabled(a),
                          # hidden：界面上不单列的号（API 回环的替代入口、同站第二把令牌 present_as 并进主号名下）
                          "apiAccess": a in exposed, "hidden": a in WEB_ENTRIES or a in PRESENT_AS}
                         for a in ACCOUNTS if not hidden_from(me, a)],   # 查看器账号专属的号别人整个不列
            "gptModels": GPT_MODELS, "gptAutoMode": GPT_AUTO_MODE, "apiModels": API_MODELS,
            # 单价（rates.py 换算好的、乘过收钱的比例 rates.PRICE，GPT 模型再乘 rates.GPT_PRICE），前端按最长前缀匹配模型名，只用来写花了多少分
            "rates": rates.load(price=True), "multi": users.MULTI,
            # 新会话标签页还没有会话，权限模式下拉的选项和默认值从这里拿
            "modes": MODES, "defaultMode": DEFAULT_MODE,
            "efforts": EFFORTS,   # 思考强度的几档（模型下拉里选）
            # 没选过、设置里也没写这个模型的强度时 CLI 带的那档（launch_effort），前端照它写；null 是不带、按 CLI 自己的默认
            "defaultEffort": DEFAULT_EFFORT,
            # Claude 号没选过模型、设置里也没写默认模型时 CLI 带的那个（launch_model），前端照它写；null 是不带
            "defaultModel": DEFAULT_MODEL,
            "shareUrl": SHARE_URL,   # 分享链接用的地址，null 就用浏览器当时的地址（见 instance.py）
            "publicShare": True,    # 前端先探测：旧后端运行期间不能复制一个并未开放的链接
            "firstMessageImages": True,  # 新前端只有看到后端明确支持，才会把首句图片交给新建接口
            "ctxEdit": True,   # 认得上下文管理的接口（/api/tabs/{id}/ctx-items、ctx-hide）；旧后端不给，前端不出「管理…」
            "sidePages": True,   # 认得 /api/side（侧边栏一页页取）；旧后端不给，前端照旧一次取全部
            "sideStatus": True,  # 认得 /api/side/status（侧边栏的状态点）；旧后端不给，只有这台设备上开着的会话有点
            "sideFilter": True,  # /api/side 认得 state、tag 两个筛选，也有 /api/side/tags；旧后端不给，前端只在取到的那些里筛
            "sidePins": True,    # /api/side 第一页带 pinned，有 /api/side/pin；旧后端不给，前端不出置顶
            "sideGroups": True,  # /api/side 第一页带 groups，有 /api/side/groups、/api/side/move；旧后端不给，前端不出分组
            "family": True,      # 有 /api/tabs/{tid}/family（左上角的分身药丸、返回主会话）；旧后端不给，前端不画
            "archive": True,     # 有 /api/sessions/{tid}/archived（分身、子会话跟着一起，看得到就能取消）；旧后端不给，前端照旧调 /deleted
            # 设备级的「桌面应用全屏打开」：前端在这台设备上写这个名字的 cookie，/manifest.json 看它；旧后端不给，前端不出这个开关
            "pwaCookie": users.PWA_COOKIE}


AUTO = "auto"
NO_ACCOUNT = "现在没有能用的号，等额度恢复了再试"   # auto 一个能用的号都挑不出来时，发话、建会话就这样拦下
# 5 小时窗口用满大约等于本周额度的多少（FIVE_IN_WEEK）按实例配在 instance.py（各组的号拟合出来不一样）。
# 挑号、前端的 5 小时血条、预定额度都用它：本周快用完时，5 小时窗口剩得再多也只能用到本周剩的 ÷ 它
STALE_SECS = 3600   # 额度超过这么久没查过，挑号时照样算，但说明里要标出来

def room(snap: dict, now: float, account: str | None = None) -> tuple[tuple | None, str]:
    """一个号还能用多少：两个窗口都换算成本周额度的百分点（5 小时剩的 × 这个号的 five_in_week、本周剩的），取较小的那个；
    一样多时（比如几个号的 5 小时窗口都刚重置）再比本周剩的。返回可以直接比大小的元组，两个窗口都没查到就是 None。
    snap 要先经 reserve.decorate：别人订掉的部分（hold）当成已经用掉，和界面上写的剩余是同一个数；已过重置时间的窗口按满的算。
    第二项是写进日志、给开发者看的依据，不上界面。"""
    F, W = reserve.rest(snap.get("five_hour"), now), reserve.rest(snap.get("seven_day"), now)
    if F is None and W is None:
        return None, "还没查到额度"
    rest = [x for x in (None if F is None else F * five_in_week(account), W) if x is not None]
    why = "，".join(f"{label}剩 {x:.0f}%" for x, label in ((F, "5 小时"), (W, "本周")) if x is not None)
    ts = max((snap.get(k) or {}).get("ts") or 0 for k in ("five_hour", "seven_day"))
    if ts:
        mins = int((now - ts) // 60)
        why += f"，{mins // 60} 小时 {mins % 60} 分钟前查的（有点旧了）" if now - ts > STALE_SECS else f"，{mins} 分钟前查的"
    return (round(min(rest), 3), W or 0), why


# 挑号要知道每个号上有哪些会话、各自闲了多久（routing.need 查表用），后台每 ROUTE_GAP 秒算一次（route_scan）
route_load: dict[str, list[tuple[str, float]]] = {}   # 底层号 → [(会话编号, 最后一次主线调用的时刻)]，12 小时以内在这个号上调用过的
route_last: dict[str, float] = {}   # 会话编号 → 最后一次主线调用的时刻（同上，12 小时以内的）


def route_rows(me: Who, paid_ok: bool, environment: str | None, family: str = "claude",
               sid: str | None = None) -> list[dict]:
    """auto 的排法（推荐规则），从先到后每个号一行 {account, key, U, why}：
    这个人自己有先用的预定、血条右边此刻有蓝条的号整组排最前，此刻付不起的限量号整组排在后面，组里、组外都按 routing.rank 排：
    预测余量 H（此刻能用的，减掉号上各会话到这个号窗口重置前的预计用量，再减掉正在挑号的这个会话自己的）不为负、
    作废压力 U（本周剩的平均每小时至少要用多少才不作废）不低于 0.3 倍满速的号在前、U 大的先，其余按 H 大的先；
    用光了的排在能用的后面，没查到额度的排在最后。
    sid 是正在挑号的会话：它自己不算进号上的会话，按它闲了多久查自己的用量；新会话是 None，按新会话开头的用量算。
    用光了的号排在后面、照样列着：都用光了挑出来的那个由预测拦截拦下，说明里写着几点恢复。
    号本来就都要花钱，限量号照样挑；游客、无主会话、余额透支的人用不了限量号（除非在那个号上手里还有预定的蓝，
    或者他就是这个号的号主，和 check_paid 一样），这些号整组排在后面，不剔掉；
    别人订掉的部分算成已经用掉（被别人订光的就是用光了）。共用环境不挑留给独立环境的集中登录号
    （isolation.private_only，标了 shared 的集中登录号两边都挑），独立环境只挑支持它的号（和前端 accountGroups 一样）。
    family 是只在哪一家的号里挑（instance.account_family）：新建会话只挑 Claude 号，自动切号按当前的号是哪一家就只在那一家里挑。
    why 是写进日志、给开发者看的依据，不上界面；key 也交给前端排账号表（/api/quota 的 route）。"""
    now, snaps = time.time(), quota(limit=0)["accounts"]
    seen = json.loads(json.dumps(snaps))   # 给这个人看的那份（扣掉别人的预定）；算蓝要用没扣过的原样
    reserve.decorate(seen, me.name, now)
    private, iso, solo = environment == "private", isolation.accounts(), isolation.private_only()
    # 正在挑号的会话闲了多久（分钟）：新会话是 None；给了编号却不在 route_last 里的，是 12 小时以上没调用过了，预计用量按 0 算
    own_idle = None if not sid else (now - route_last[sid]) / 60 if sid in route_last else math.inf
    out = []
    for a in ACCOUNTS:
        # 只挑 family 这一家的号：自动挑号不该悄悄把新会话换成另一家的模型（GPT 号、API 号要用就自己选），
        # 自动切号也只能在同一家的号之间换，GPT 号、DeepSeek 号不切到 Claude 号，反过来也不行
        if a in BANNED or account_family(a) != family or a in API_ENTRIES or (a not in iso if private else a in solo) \
                or hidden_from(me, a):   # 查看器账号专属的号只给查看器账号挑
            continue
        # 这个人此刻付不起的限量号不剔掉，整组排在付得起的后面（用户反馈余额是 0 也要有挑好的号）：
        # 一个付得起的都没有时照样挑出最宽裕的那个，新会话页上看得到它，发话时由 check_paid 说清为什么用不了
        cant = a in PAID and not paid_ok and not owns(me.name, a) \
            and not (me.name and reserve.blue_left(me.name, a, snaps.get(a) or {}, now) > 0)
        snap = seen.get(a) or {}
        _, why = room(snap, now, a)
        week, fh = snap.get("seven_day") or {}, snap.get("five_hour") or {}
        # 这个人在这个号上有设成先用的预定、此刻血条右边画着蓝条的（reserve.split 的 ff + wf，和 quota.js 画血条同一个口径，
        # 只有本周限额的号拿本周当 5 小时、系数按 1），整组排在最前，组里照下面的规矩排
        F5 = reserve.rest(week if a in WEEK_ONLY else fh, now)
        W = reserve.rest(week, now)
        k = 1 if a in WEEK_ONLY else five_in_week(a)
        sp = reserve.split(F5, W, snap["mine"], k=k) if F5 is not None and snap.get("mine") else None
        front = bool(sp) and sp["ff"] + sp["wf"] > 0.05
        if front:
            why += "，自己有先用的预定"
        # 都换成这个号 5 小时额度的百分点：本周剩的 ÷ five_in_week；没有 5 小时限额的号（WEEK_ONLY）只看本周，系数按 1
        rest = [x for x in (None if a in WEEK_ONLY else F5, None if W is None else W / k) if x is not None]
        key, U = (3, 0), 0.0   # 没查到额度的排在最后（用光了的是 2，见 routing.rank）
        if rest:
            # 本周额度到头的时刻：已经过了的（新的一周还没读到）按 7 天一轮往后推；订阅在那之前就到期的按到期时刻（week_end），
            # 已经到期的照旧按重置时刻。不知道的当作不急（作废压力 0）
            at = week.get("resets_at") or math.inf
            while at <= now:
                at += 7 * 86400
            if (end := week_end(a, at)) > now:
                at = end
            hours = (at - now) / 3600
            # 离 5 小时窗口重置还有几分钟：窗口没开、已过重置时刻的按整整一个窗口算（定时开窗以后窗口一般都开着）
            reset = fh.get("resets_at") or 0
            tau = (reset - now) / 60 if a not in WEEK_ONLY and reset > now else routing.WINDOW_MIN
            p5 = pts_per_five(a)
            load = sum(routing.need((now - t) / 60, tau, p5) for s, t in route_load.get(a, ()) if s != sid)
            left = W / k if W is not None else min(rest)
            key, how = routing.rank(min(rest), load, routing.need(own_idle, tau, p5), left, hours, plan_scale(a))
            U = routing.pressure(left, hours)
            why += "，" + how
        out.append({"sort": (not front, cant, *key), "account": a, "key": key, "U": U,
                    "why": f"{why}（这个人付不起这个限量号）" if cant else why})
    out.sort(key=lambda x: x["sort"])   # 排序是稳定的：一样的保持账号表的顺序
    return out


def auto_ranked(me: Who, paid_ok: bool, environment: str | None, family: str = "claude",
                sid: str | None = None) -> list[tuple[str, str]]:
    """auto 的排法（route_rows），每个带上依据 [(号, 依据)]。新建会话的自动挑号（auto_account）、冷了回来和压缩后重新挑号
    （next_pick、compact_pick）和被拦下时的自动切号（switch_target）用的都是它。"""
    return [(r["account"], r["why"]) for r in route_rows(me, paid_ok, environment, family, sid)]


def web_ranked(me: Who, paid_ok: bool, environment: str | None, family: str = "claude",
               sid: str | None = None) -> list[tuple[str, str]]:
    """按底层容量排序后换成网页入口；网关仍使用 auto_ranked 的真实号，不把回环当第二个订阅。"""
    return [(web_account(a), why) for a, why in auto_ranked(me, paid_ok, environment, family, sid)
            if web_account(a) not in BANNED]


def plain_sub(account: str) -> bool:
    """共用的 Claude 订阅号（ccNN 这类，连同它的API回环入口）：不是 GPT 号，也不是按 token 付费的 API 号、中转站。
    个人默认账号只有号主能固定成这种号（set_settings），前端设置页的下拉同一个规矩"""
    b = base_account(account)
    return account_family(b) == "claude" and b not in API


def check_web_account(account: str):
    if account in WEB_ENTRIES:
        raise HTTPException(400, f"{account} 原生入口已隐藏，请选择 {web_account(account)}")


def auto_account(me: Who, paid_ok: bool, environment: str | None, sid: str | None = None) -> tuple[str | None, str]:
    """auto：按推荐规则挑这个人此刻能用的号（auto_ranked 的第一个），sid 是正在挑号的会话（新会话是 None）。
    一个都没有就是 None，不拿用不了的号顶上。"""
    if ranked := web_ranked(me, paid_ok, environment, sid=sid):
        return ranked[0][0], f"自动挑了 {ranked[0][0]}：{ranked[0][1]}"
    return None, "没有能用的号"


def switch_target(me: Who, paid_ok: bool, environment: str | None, current: str, path, payer: str | None,
                  model: str | None, new_bytes: int, images: int = 0, call_account: dict | None = None) -> str | None:
    """自动切号（users.auto_switch 开着时）：当前的号被预测拦截拦下了、或者上游报了限额，按自动挑号同一套排法（auto_ranked）从最宽裕的往下，
    挑第一个这次请求过得去的号（带着上下文换号整段算缓存写入，limit_block 会算进去）；上游 LIMIT_AVOID 之内拒过的号不挑（见 limit_hits）。
    一个都没有是 None，照旧拦下。回环入口照常切（额度用完了那边也要换号接着干），
    只是不切回同一个底层号。只在和当前的号同一家的号里挑（auto_ranked 的 family），同一家没有过得去的就照旧拦下。"""
    now = time.time()
    # 同站并号的两个号（present_as）界面上是一家，同一个模型走的是同一把钥匙（model_keys），切过去照样被拦，
    # 只会在两个号之间来回空转（比如两个号都回了没单价的模型名，会每十来秒互切一次），所以当成同一个号不挑
    face = lambda x: PRESENT_AS.get(base_account(x), base_account(x))
    # 新建会话（Birth）被拦下时还没有记录，path 是 None：sid 照 auto_account 的约定给 None
    for a, why in web_ranked(me, paid_ok, environment, account_family(current), users.sid_of(path) if path else None):
        if face(a) == face(current) or now < cooling_until(a):
            continue
        if not limit_block(path, payer, a, run_model(a, model), new_bytes, images, call_account):
            print(f"[自动切号] {current} 被拦下，换成 {a}（{why}）", flush=True)
            return a
    return None


switched_n = itertools.count(1)


def may_switch(me: Who, sid: str | None) -> bool:
    """这个会话能不能自动换号（被拦下时切号、压缩后重新挑号）：发话的人没在设置里关掉自动切号，而且它不是分身。
    分身（subsessions.is_fork，整段分叉出去的子会话）和父会话、别的分身的缓存都在同一个号上，自动换号就是把冷的上下文整段重写一遍，
    所以不自动换号；额度用完就停下，汇报里告诉父会话怎么接手（subsessions.TAKE_OVER）。"""
    return users.auto_switch(me) and not (sid and subsessions.is_fork(sid))


def compact_pick(tab: "Tab", me: Who) -> str | None:
    """上下文压缩以后的第一轮发话（记录里的压缩分界比上一轮发话时多了）：按新建会话同一套挑号（default_account，
    auto 时先用的预定优先、再挑最宽裕的）重新挑一次，挑出来的和现在用的不一样就返回它。
    压缩后上下文整段换成了摘要，这一轮的缓存本来就要重写，换号不会多写多少。发话的人关了自动切号就不换，分身也不换（may_switch，规矩简单：分身一律不自动换号）。
    这个标签页头一回发话（查看器刚启动、或标签释放后重新打开）只记下数到几、不换：不知道之前那几次压缩以后发没发过话。"""
    n, seen = tab.session.compacts, tab.compacts_seen
    tab.compacts_seen = n
    if tab.account in API_ENTRIES or seen is None or n <= seen or not may_switch(me, tab.sid):
        return None
    if k := tab.session.calls_after_compact:
        # 压缩发生在一轮中间（自动压缩），压缩完 CLI 已经接着发过请求，压缩后的上下文已经写进了现在这个号的缓存：
        # 这时再换号不是「本来就要重写」，而是把重建好的缓存整段丢掉，所以不换
        print(f"[压缩后重新挑号] 会话 {tab.sid}：压缩后已在 {tab.account} 上接着发了 {k} 次请求，缓存建在这个号上，不换", flush=True)
        return None
    to, why = default_account(me, users.paid_ok(me, tab.sid), "private" if isolation.for_sid(tab.sid) else None, tab.sid)
    if not to or to == tab.account:
        return None
    if account_family(to) != account_family(tab.account):   # 不换到另一家的号，同 switch_target
        print(f"[压缩后重新挑号] 会话 {tab.sid}：挑了 {to}，和现在的 {tab.account} 不是同一家的号，不换", flush=True)
        return None
    print(f"[压缩后重新挑号] 会话 {tab.sid}：{tab.account} → {to}（{why or '按设置'}）", flush=True)
    return to


def default_account(me: Who = users.NOBODY, paid_ok: bool | None = None,
                    environment: str | None = None, sid: str | None = None) -> tuple[str | None, str]:
    """新会话（和没选过号的会话）用哪个号，以及为什么（为什么只写进日志、给开发者看，不上界面）。
    登录的人看自己设的（没设就是 auto，users.user_default），游客看全局设置：固定某个号，或 auto 挑额度最宽裕的（auto_account，挑不出来是 None）；
    没设、或设的号现在用不了，就用启动参数 --account。paid_ok 为 False（游客、无主会话、余额透支）时设的限量号也算用不了，
    除非这个人就是那个号的号主（花的钱流回他自己，不按余额拦）。
    environment 是新会话的运行环境（shared / private），只影响 auto 在哪些号里挑；sid 是给哪个已有的会话重新挑（新会话是 None，见 route_rows）。"""
    if config.readonly:
        return config.account, ""
    if paid_ok is None:   # 没说是哪个会话：按新建会话算
        paid_ok = users.paid_ok(me)
    want = web_account(users.user_default(me) or settings.get("defaultAccount"))
    if want == AUTO:
        return auto_account(me, paid_ok, environment, sid)
    fallback = web_account(config.account)
    if want in PAID and not paid_ok and not owns(me.name, want):
        why ="游客不能用" if me.name is None else "会话没有主人或余额透支了"
        return fallback, f"设的 {want} 是限量号，{why}，先用启动时的 {fallback}"
    if want and hidden_from(me, want):
        return fallback, f"设的 {want} 只给查看器账号，先用启动时的 {fallback}"
    if want and want in ACCOUNTS and want not in BANNED:
        return want, ""
    if want:
        return fallback, f"设置的 {want} 现在用不了（{BANNED.get(want, '没有这个号')}），先用启动时的 {fallback}"
    return fallback, ""


@app.get("/api/settings")
def get_settings(me: Who = Depends(who)):
    """全局设置、这个人自己设的默认账号（多用户实例里登录了才有），外加此刻新建会话会用哪个号、为什么
    （auto 时随额度变，所以每次现算）。canGlobal：能不能改全局那份（单用户实例的主人、多用户实例的查看器账号）。"""
    account, why = default_account(me)
    # private：独立环境的新会话标签页此刻会用的号（auto 在支持独立环境的号里挑）。why 只给开发者看，前端不显示
    return {"settings": settings, "mine": users.user_default(me), "default": {"account": account, "why": why},
            "private": default_account(me, environment="private")[0],
            # fresh：上次在新会话标签页上发话时选的运行环境、工作区、标签（users.fresh_tab），游客没有
            "fresh": users.fresh_tab(me),
            # showTests：全部会话、最近会话里显示不显示测试会话（users.show_tests），游客没有
            "showTests": users.show_tests(me),
            # features：新会话页上人设卡、共用环境这几项开没开（users.features），游客没有
            "features": my_features(me),
            # autoSwitch：当前的号被预测拦截拦下时自动切号（users.auto_switch），游客没处关、不给（照样开着）
            "autoSwitch": users.auto_switch(me) if users.MULTI and me.name else None,
            # vibrate：手机上的振动反馈（users.vibrate），游客没处关、不给（照样振）；旧后端不给，前端照样振、不出这个开关
            "vibrate": users.vibrate(me),
            # voice：讯飞语音输入的配置（voice.info，没配是 {}），游客没有；旧后端不给，前端不出语音按钮和这项设置
            "voice": voice.info(me), "voiceServices": voice.services(),
            "fallback": web_account(config.account), "canGlobal": me.admin}


ACG_SPENT_FEN = 50   # 累计花掉超过 5 毛的人，二次元没切过就开着


def used_features(name: str) -> dict:
    """这个人用过哪几样（users.features 没切过的开关按它定）：能选共用环境（users.uses_shared：名下有共用环境的会话，
    或者查看器账号给他打开了）、用过人设卡或者累计花掉超过 ACG_SPENT_FEN 分（二次元）。没用过共用环境的只用独立环境，没建好的页面上自动建（js/sessions.js）。
    自己在设置里切过二次元的照他切的，花得再多也不改（users.features）。"""
    with users._lock:
        mine = [(sid, r) for sid, r in users.owners.items() if r.get("owner") == name]
    return {"shared": users.uses_shared(name),
            "persona": personas.used_by(name, [sid for sid, _ in mine])
                       or users.cached_spent(name) * reserve.FEN > ACG_SPENT_FEN}


def my_features(me: Who) -> dict | None:
    return users.features(me, lambda: used_features(me.name))


class ShowTestsBody(BaseModel):
    on: bool


@app.post("/api/settings/show-tests")
def set_show_tests(body: ShowTestsBody, me: Who = Depends(who)):
    """「显示测试会话」开关：登录的人一选就存下来，各设备共用。游客和单用户实例前端记在浏览器里，不走这里。"""
    users.set_show_tests(me, body.on)
    return {"showTests": users.show_tests(me)}


@app.post("/api/settings/auto-switch")
def set_auto_switch(body: ShowTestsBody, me: Who = Depends(who)):
    """「自动切号」开关：登录的人一选就存下来，各设备一样。"""
    users.set_auto_switch(me, body.on)
    return {"autoSwitch": users.auto_switch(me)}


@app.post("/api/settings/vibrate")
def set_vibrate(body: ShowTestsBody, me: Who = Depends(who)):
    """「振动反馈」开关：登录的人一选就存下来，各设备一样。"""
    users.set_vibrate(me, body.on)
    return {"vibrate": users.vibrate(me)}


class VoiceBody(BaseModel):
    service: int
    appid: str
    apiKey: str = ""      # 留空沿用已存的
    apiSecret: str = ""


@app.put("/api/voice")
def put_voice(body: VoiceBody, me: Who = Depends(who)):
    """保存自己的讯飞语音输入配置（voice.set_keys）"""
    return {"voice": voice.set_keys(me, body.service, body.appid, body.apiKey, body.apiSecret)}


@app.delete("/api/voice")
def delete_voice(me: Who = Depends(who)):
    return {"voice": voice.clear(me)}


@app.post("/api/voice/sign")
def sign_voice(me: Who = Depends(who)):
    """每次开口现签一个连讯飞的地址（voice.sign），浏览器拿它直连讯飞"""
    return voice.sign(me)


class FeatureBody(BaseModel):
    key: str   # users.FEATURES 里的一个
    on: bool


@app.post("/api/settings/feature")
def set_feature(body: FeatureBody, me: Who = Depends(who)):
    """简洁模式新会话页上人设卡、共用环境、标签那几项的开关：一选就存下来，各设备一样。"""
    users.set_feature(me, body.key, body.on)
    return {"features": my_features(me)}


class SettingsBody(BaseModel):
    defaultAccount: str | None = None   # 别名、auto，或空（不设：自己的就跟全局，全局的就用启动参数）
    scope: str = "global"               # global 全局那份（多用户实例里只给游客用），mine 自己的


@app.post("/api/settings", dependencies=[Depends(full_only)])
def set_settings(body: SettingsBody, me: Who = Depends(who)):
    """改默认账号，存下来。全局那份改了推给所有打开着的页面（各自重新取，因为每人看到的「此刻会用哪个号」不一样）。"""
    want = (body.defaultAccount or "").strip()
    check_web_account(want)
    if want and want != AUTO and (want not in ACCOUNTS or want in BANNED):
        raise HTTPException(400, f"{want} 不能设为默认账号：{BANNED.get(want, '账号不存在')}")
    if want and want != AUTO and EXPIRES.get(base_account(want), math.inf) < time.time():
        raise HTTPException(400, f"{want} 不能设为默认账号：订阅已到期")
    # 个人默认账号不能固定成共用的 Claude 订阅号：大家共用的号额度此起彼伏，固定了反而常常挤在用满的号上，
    # 选「自动」会挑此刻最宽裕的；自己是号主的号除外。已经设了的不动（选择是用户的数据），只是不能再新设
    if body.scope == "mine" and want and want != AUTO and plain_sub(want) and not owns(me.name, want) \
            and want != users.user_default(me):
        raise HTTPException(400, f"{want} 是共用的订阅号，只有号主可以设为默认账号；选「自动」会挑额度最充足的号")
    if body.scope == "mine":
        users.set_user_default(me, want or None)
        return get_settings(me)
    users.need_admin(me)
    if want in PAID and users.MULTI:
        raise HTTPException(400, f"{want} 是限量号，不能设为全局默认账号：全局默认账号供游客和未设置个人默认账号的用户使用，游客无法使用限量号")
    if want:
        settings["defaultAccount"] = want
    else:
        settings.pop("defaultAccount", None)
    try:
        SETTINGS_FILE.write_text(json.dumps(settings, ensure_ascii=False, indent=1))
    except OSError as e:
        raise HTTPException(500, f"设置保存失败：{e}")
    for queue in {q for qs in subs.values() for q in qs}:   # 一条连接订阅了好几个会话，只推一次
        send(queue, '{"settings": true}')
    return get_settings(me)


def new_tab(path: Path) -> Tab:
    """从头解析一个会话（大会话要几秒，在线程里调）。"""
    tab = Tab(path)
    tab.session.poll()
    tab.pushed = tab.state()
    return tab


def open_tab(path: Path) -> Tab:
    """打开一个会话；别的设备已经打开过的就直接共用那一份。"""
    tid = tab_id(path)
    if tid not in tabs:
        # setdefault：同一时刻 open_tab_async 那边可能刚解析好放进去，不拿自己这份顶掉它
        tabs.setdefault(tid, new_tab(path))
    tab = get_tab(tid)
    tab.session.poll()   # 没人订阅的会话不会被后台循环更新，打开时顺手读一下新内容
    tab.sync_effort()
    return tab


# 重启后大家一起重开标签页：十几个网页同时把几十个大会话各开好几遍，几十个线程一起从头解析、抢全局锁，
# 打开一个要 5～32 秒，别的请求跟着慢。所以网页打开会话分两种：用户正在看的（focus）直接解析；后台恢复的排队，
# 同时只解析 BG_OPEN_AT_ONCE 个。同一个会话不管谁、几个请求一起来，都只解析一遍，后来的等它解析好共用。
# 已经在内存里的不排队。排队在事件循环里等，不占线程池（add_tab 原来是同步接口，排着的请求会把线程池占满）
BG_OPEN_AT_ONCE = 1
bg_open = asyncio.Semaphore(BG_OPEN_AT_ONCE)
opening: dict[str, asyncio.Future] = {}   # 正在从头解析的会话 → 解析完（成没成都算）时置上


async def parse_once(tid: str, path: Path):
    while tid not in tabs:
        if (fut := opening.get(tid)) is not None:
            await asyncio.shield(fut)   # 别人正在解析同一个会话：等它；它没成的话下一圈自己来，出错原因各自报
            continue
        fut = opening[tid] = asyncio.get_running_loop().create_future()
        try:
            tabs.setdefault(tid, await asyncio.to_thread(new_tab, path))
        finally:
            opening.pop(tid, None)
            fut.set_result(None)


async def open_tab_async(path: Path, focus: bool) -> Tab:
    tid = tab_id(path)
    if tid not in tabs:
        if focus:
            await parse_once(tid, path)
        else:
            async with bg_open:
                await parse_once(tid, path)   # 排队时正在看的请求先把它解析好了，这里一进来就出去
    return await asyncio.to_thread(open_tab, path)   # 已经在内存里了：照旧顺手读一下新内容


def open_target(body: "NewTab", me: Who) -> Path:
    """网页要打开的会话文件，连同能不能打开的检查（在线程里调：经小助手查文件要跑来回）。"""
    if sid := body.sid.strip():
        # 会话编号是文件名，只许字母数字和横杠：要拿去拼 glob，不能让人塞通配符或路径进来
        if not re.fullmatch(r"[0-9A-Za-z-]+", sid):
            raise HTTPException(400, f"会话编号无效：{sid}")
        check_see(me, sid)   # 和按路径打开一样查：链接谁都能转发，能不能看还是按可见范围
        check_alive(sid)
        path = calls.find(sid)
        if not path:
            raise HTTPException(404, f"找不到该会话：{sid}")
        return path
    path = private_call(isolation.open_path, body.path.strip(), me.name, me.admin)
    env = isolation.for_sid(users.sid_of(path))
    expected = env.projects if env else PROJECTS_DIR
    if env and getattr(path, "run_as", None) != env.user:
        raise HTTPException(403, "会话路径与登记的运行环境不一致")
    if path.suffix != ".jsonl":
        raise HTTPException(400, f"仅可打开会话记录（.jsonl）：{path}")
    if not path.is_file():
        raise HTTPException(400, f"找不到文件：{path}")
    # 会话记录都在 projects 下。别处的 .jsonl（比如查看器自己的账本、调用记录）也能按会话来解析，内容就露出去了，
    # 所以不是查看器账号只许打开 projects 里的（按软链接指向的真文件认）
    if not me.admin and not path.resolve().is_relative_to(expected.resolve()):
        raise HTTPException(403, f"仅可打开会话目录中的会话记录：{path}")
    check_see(me, users.sid_of(path))   # 按路径直接打开，不能绕过列表里的筛选
    check_alive(users.sid_of(path))     # 归档的会话浏览文件夹还列得出来，打开要先取消归档
    return path


@app.post("/api/tabs")
async def add_tab(body: NewTab, me: Who = Depends(who)):
    path = await asyncio.to_thread(open_target, body, me)
    tab = await open_tab_async(path, bool(body.focus))
    return await asyncio.to_thread(tab.brief)


@app.get("/api/stream")
async def stream(ids: str = "", delta: int = 0, side: int = 0, me: Who = Depends(who)):
    """推送连接：订阅这几个会话，有新条目就推过来；服务器不认识的编号会让前端重新打开，看不到的告诉它没有权限。
    delta=1 是前端说自己认得表的增量（见 publish）。side=1 是前端要侧边栏随推送下发（见 side_feed_tick）：
    先回一声 sideFeed（前端听到才停掉轮询，旧后端不回就照旧轮询），再给此刻的状态点；一个会话都不订阅也能连"""
    wanted = [t for t in ids.split(",") if t]
    known = [t for t in wanted if t in tabs and users.can_see(me, tabs[t].sid) and not users.is_archived(tabs[t].sid)]
    dead = [t for t in wanted if t in tabs and t not in known and users.is_archived(tabs[t].sid)]   # 别的设备上归档了
    hidden = [t for t in wanted if t in tabs and t not in known and t not in dead]
    # 网页新建、还没写出记录的会话（见 Birth）：只有建它的人订阅得到
    born = [t for t in wanted if t in births and births[t].me.name == me.name]
    queue = asyncio.Queue(maxsize=256)
    conn_who[queue] = me
    if delta:
        delta_conns.add(queue)
    if side:
        side_conns[queue] = me
    for tid in known + born:
        subs[tid].add(queue)

    async def events():
        try:
            yield "retry: 2000\n\n"
            if side:
                yield 'data: {"sideFeed": 1}\n\n'
                first = (await asyncio.to_thread(side_feed_msgs, {me.name: me}, side_scan()))[me.name]
                side_sent[queue] = first
                yield f"data: {first}\n\n"
            for tid in born:   # 订阅前那段时间的进展前端没收到：先把这一刻的状态给它
                yield f"data: {json.dumps(births[tid].message(), ensure_ascii=False)}\n\n"
            for tid in set(wanted) - set(known) - set(hidden) - set(dead) - set(born):
                if tid.startswith("birth-"):   # 服务器重启过（或者早就清掉了），不知道它后来建成没有
                    yield f"data: {json.dumps({'id': tid, 'birth': True, 'gone': True})}\n\n"
                else:
                    yield f"data: {json.dumps({'id': tid, 'reopen': True})}\n\n"
            for tid in hidden:
                yield f"data: {json.dumps({'id': tid, 'denied': users.hidden_why(me)}, ensure_ascii=False)}\n\n"
            for tid in dead:   # 旧页面认的是 deleted，一起带上
                why = users.archived_why(tabs[tid].sid)
                yield f"data: {json.dumps({'id': tid, 'archived': why, 'deleted': why}, ensure_ascii=False)}\n\n"
            beat = time.monotonic()
            # 服务器要关了（Ctrl+C）就自己结束：这条连接不断，uvicorn 关停时就得干等
            while not (server and server.should_exit):
                try:
                    yield f"data: {await asyncio.wait_for(queue.get(), 1)}\n\n"
                except asyncio.TimeoutError:
                    pass
                # 心跳：让服务器发现已经断开的连接；发成一条前端收得到的消息（注释行前端看不见），
                # 前端据此判断连接是不是已经「半死」（手机切后台、隧道断过一下时，浏览器不报错也不重连）。
                # 带上这条连接订阅的各会话推到了第几次（v，见 Tab.push_n），前端拿来对账。忙的时候也照样按间隔发，
                # 以前只在闲了一个间隔时才发，一直有推送时就对不了账。排在它前面的推送都已经先发出去了，所以前端收到的比它旧就是真漏了
                if time.monotonic() - beat >= HEARTBEAT_SECS:
                    beat = time.monotonic()
                    v = {t: tabs[t].push_n for t in known if t in tabs and queue in subs.get(t, ())}
                    yield f"data: {json.dumps({'ping': 1, 'every': HEARTBEAT_SECS, 'v': v})}\n\n"
        finally:
            conn_who.pop(queue, None)
            delta_conns.discard(queue)
            side_conns.pop(queue, None)
            side_sent.pop(queue, None)
            for tid in known + born:
                if tid in subs:   # 可见范围改了被撤掉的，这里可能已经没了
                    subs[tid].discard(queue)
                    if not subs[tid]:
                        subs.pop(tid, None)

    return StreamingResponse(events(), media_type="text/event-stream", headers={"X-Accel-Buffering": "no"})


class Say(BaseModel):
    text: str
    images: list[dict] | None = None   # 网页里贴的图：[{media_type, data(base64)}]
    files: list[str] | None = None     # 回形针传好的文件（upload 回的路径），发话时在话后面写明放在哪
    staged: bool = False              # 把这个会话的待发的话一起带上（排在输入框这句前面）
    nonce: str | None = None          # 前端给这句话起的编号：后台核对额度拦下时，推送里带着它，前端认得出是哪一句被退回


class NewSession(BaseModel):
    environment: str = "shared"
    cwd: str
    text: str = ""
    images: list[dict] | None = None   # 首句贴的图：同 Say.images；不传时旧的纯文字新建照旧
    account: str | None = None
    tags: list[str] = []
    mode: str | None = None    # 新会话标签页上选的权限模式，不选就是 DEFAULT_MODE
    model: str | None = None   # 新会话标签页上选的模型，不选就按 Claude Code 自己的设置
    effort: str | None = None  # 新会话标签页上选的思考强度，不选就按 Claude Code 自己的设置
    visible: str | list[str] | None = None   # 新会话标签页上选的可见范围（登录的人才有），不选就是只有自己
    persona: str | None = None   # 新会话标签页上选的人设卡编号，空字符串是不用；不给就按这个人设的默认（personas.pick）
    personaConsent: str | None = None   # 弹窗里同意过的那一版的指纹（带命令、脚本或很长的卡第一次用时，见 personas.pick）
    remember: bool = False       # 从新会话标签页发的：记下这次选的，下次开新会话标签页照着填（选文件夹新建的对话框不记）
    rememberPersona: bool = True  # 交 False 是这次的卡不记成默认；现在的页面不交了（二次元关着也照样用默认卡），旧页面关了人设卡那一项时还会交
    devicesOff: list[str] = []   # 新会话页上取消勾选的工作设备（workdev.py）；默认什么都不取消，登记了的都能用
    todos: list[str] = []        # 从待办页勾选了几条发到新会话（todos.py）：建会话时记上从它们开出、替它认领


class TitleBody(BaseModel):
    title: str


def save_titles():
    diskq.rewrite(TITLES_FILE, json.dumps(titles, ensure_ascii=False))   # 写不进去由写盘线程在服务输出里说


@app.post("/api/tabs/{tid}/title")
async def set_title(tid: str, body: TitleBody, me: Who = Depends(who)):
    """给会话起个自己的名字。
    可对话模式：和 CLI 里的 /rename 一样，往 .jsonl 末尾追加一条 custom-title 记录，终端的 /resume 列表里也是新名字。
    只读模式：只记在 titles.json 这个小文件里，绝不去改主人的 .jsonl；留空就恢复成记录里的标题。"""
    tab = used_tab(tid, me)
    name = body.title.strip()[:80]
    if not config.readonly:
        rename_in_log(tab, name)
        naming.forget(tab.sid)   # 用户自己起的名字，AI 之前起的、还没写进去的都作废（naming.py）
    elif name:
        titles[tid] = name
        save_titles()
    elif titles.pop(tid, None):
        save_titles()
    if owner := users.owner_of(tab.sid):   # 会话归属的用户别的设备上的侧边栏跟上新名字（side_feed_tick）
        side_touched.add(owner)
    return tab.brief()


def rename_in_log(tab: Tab, name: str):
    """照 /rename 的样子写一条 custom-title。网页连着的 CLI 进程内存里还记着旧名字，以后可能把旧名字再写一遍，
    所以 Claude 正在干活时不让改；空闲的就收掉，下次发话再续接，续接时读到的就是新名字。"""
    if not name:
        raise HTTPException(400, "名称不能为空")
    if (d := tab.driver) and d.running:
        raise HTTPException(409, "Claude 正在运行，请在本轮结束后重命名")
    try:
        append_title(tab.session.path, name)
    except OSError as e:
        raise HTTPException(500, f"无法写入会话记录：{e}")
    tab.drop_driver()
    if titles.pop(tab.id, None):   # 以前在只读模式下起的名字会压过记录里的，去掉它
        save_titles()
    tab.session.poll()


def append_title(path, name: str):
    """往会话记录末尾追加一条 custom-title（网页改名和 AI 起名都走这里）；写不进去抛 OSError。"""
    line = json.dumps({"type": "custom-title", "customTitle": name, "sessionId": path.stem},
                      ensure_ascii=False, separators=(",", ":"))
    with path.open("rb") as f:   # 万一最后一行没换行，先补上，别把两条记录粘在一起
        size = f.seek(0, 2)
        if size:
            f.seek(-1, 2)
        gap = bool(size) and f.read(1) != b"\n"
    with path.open("a", encoding="utf-8") as f:
        f.write(("\n" if gap else "") + line + "\n")


def last_custom_title(path) -> str:
    """整份记录里最近的 custom-title：会话没开着标签页时用（AI 起的名字等到标签页收掉了才写）。
    只看尾巴可能漏掉很早以前起的名字，漏了就会把用户起的名字当成没有，所以整份看；先按字节筛，含那个词的行才解析。"""
    found = ""
    with path.open("rb") as f:
        for line in f:
            if b'"custom-title"' in line:
                with contextlib.suppress(ValueError):
                    found = json.loads(line).get("customTitle") or found
    return found


def name_title(sid: str) -> str:
    """会话记录里最近的 custom-title（naming.title_of，ccname 在线程里问）。ccname 只会从连着 CLI 的会话里来：
    要么开着标签页，要么是还没写出记录的新会话（Birth，那就还没有名字）。都不是就说找不到，不能当成没有名字。"""
    tab = next((t for t in list(tabs.values()) if t.sid == sid), None)
    if tab:
        return tab.session.info.get("customTitle") or ""
    if f"birth-{sid}" in births:
        return ""
    raise HTTPException(409, "查看器这会儿找不到这个会话的标签页，过一会儿再试")


naming.title_of = name_title


def name_nudge(d: Driver) -> str:
    """起名提醒（chat.Driver.on_name：主对话里工具执行后、用户发话时，在线程里跑）。条件见 naming.py：
    上下文到了、用户说了够多句、AI 调用了够多次工具、还没有用户起的名字，每个会话只提醒一次。
    便宜的先看：提醒过的、无主会话（ccname 认不出人）、上下文还小的直接返回，不去数条目。"""
    sid = d.session_id
    if not personas.socket_path or naming.nudged(sid) or not users.owner_of(sid):
        return ""
    tab = next((t for t in list(tabs.values()) if t.driver is d), None)
    if not tab:
        return ""
    s = tab.session
    # 驱动的准数一轮结束才更新，一轮里头用记录里最后一次调用的大小（session.py 的 context）
    ctx = max((d.ctx or {}).get("total") or 0, s.info.get("context") or 0)
    if ctx < naming.NUDGE_CTX:
        return ""
    kind, title = naming.status(sid, s.info.get("customTitle"))
    if kind == "user":
        return ""
    items = list(s.items)
    # 用户说的话：不算 CLI 自己塞的（auto）、重复追加的（dup），一条消息里单独拆出来的图片也不另算
    said = sum(1 for x in items if x.get("kind") == "user" and x.get("text") and not x.get("auto") and not x.get("dup"))
    tools = sum(1 for x in items if x.get("kind") == "tool" and not x.get("dup"))
    import chat
    return naming.nudge(sid, kind, title, ctx, said, tools, chat.name_cmd(bool(d.environment)))


NAME_GAP = 2   # 后台循环每隔这么多秒看一次有没有 AI 起的名字等着写（apply_names）


async def apply_names():
    """AI 起的名字（naming.py 的待写）等 Claude 停下再写进会话记录：这一轮结束、没有排着的话、后台任务和约好的叫醒，
    或者 CLI 已经收掉了。写完和网页改名一样收掉 CLI（它内存里记着旧名字，见 rename_in_log）；有后台任务、约好叫醒时收掉会断了它们，所以接着等。
    写之前再看一次：这期间用户自己起了名字，又不是用户要 AI 改的（没加 --force），就不写。"""
    import chat
    for sid, p in naming.pending().items():
        tab = next((t for t in list(tabs.values()) if t.sid == sid), None)
        d = tab.driver if tab else next((x for x in list(chat.LIVE) if x.session_id == sid and x.alive), None)
        if d and d.alive and (d.running or d.waiting_bg() or d.next_wake()):
            continue
        if d and not tab:
            continue   # 新建的会话还没交给标签页（Birth），等它交过去
        try:
            path = None
            if tab:
                title = tab.session.info.get("customTitle") or ""
            else:
                path = await asyncio.to_thread(calls.find, sid)
                if not path:
                    if f"birth-{sid}" not in births:
                        naming.drop(sid)
                        print(f"会话 {sid} AI 起的名字「{p['name']}」没写：找不到这个会话的记录", flush=True)
                    continue
                title = await asyncio.to_thread(last_custom_title, path)
            kind, _ = naming.status(sid, title)
            if kind == "user" and not p.get("force"):
                naming.drop(sid)
                print(f"会话 {sid} AI 起的名字「{p['name']}」没写：用户自己起了名字「{title}」", flush=True)
                continue
            if title != p["name"]:
                if tab:
                    rename_in_log(tab, p["name"])
                else:
                    await asyncio.to_thread(append_title, path, p["name"])
            naming.written(sid, p["name"])
            print(f"会话 {sid} 改名为 AI 起的「{p['name']}」", flush=True)
        except Exception as e:
            why = e.detail if isinstance(e, HTTPException) else f"{type(e).__name__}: {e}"
            if naming.failed(sid, why):
                print(f"会话 {sid} AI 起的名字「{p['name']}」没写进去：{why}，过一会儿再试", flush=True)


# 会话摘要（summaries.py）：后台每 SUMMARY_GAP 秒清点一次，到点的会话从主会话分叉出去写，不进主会话的上下文
SUMMARY_GAP = 30
SUMMARY_TAIL = 2 << 20   # 找主会话最后一条回复只读文件末尾这么多字节
summary_running: set[str] = set()
summary_tasks: set[asyncio.Task] = set()


def _iso_ts(ts: str) -> float | None:
    from datetime import datetime
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
    except (AttributeError, ValueError):
        return None


def summary_tail(path: Path) -> tuple[str, str, str] | None:
    """主会话最后一条真的回复：(时刻, 回复编号, 模型)。侧链、CLI 自己补的 <synthetic> 不算；读文件末尾一段就够。
    CLI 按内容块一块写一行，最后一行的时刻就是这次调用结束的时候。"""
    with path.open("rb") as f:
        size = f.seek(0, 2)
        f.seek(max(0, size - SUMMARY_TAIL))
        lines = f.read().splitlines()
    for raw in reversed(lines):
        if b'"type":"assistant"' not in raw:
            continue
        try:
            e = json.loads(raw)
        except ValueError:
            continue
        m = e.get("message") or {}
        if e.get("type") == "assistant" and not e.get("isSidechain") and m.get("id") and m.get("model") != "<synthetic>":
            return e.get("timestamp") or "", m["id"], m.get("model") or ""
    return None


def summary_candidates(now: float) -> list[dict]:
    """该写摘要的会话（在线程里跑）：会话归属的用户在名单里（summaries.USERS）、不是工作流、独立环境和归档的、上一次调用结束正好过了 45 分钟，
    号是做的那几家、和会话现在选的号和模型一样，上下文和调用次数比上次触发多出够多。"""
    if summaries.broken or config.readonly:
        return []
    out = []
    roots = list(project_roots())
    snap = calls.snapshot(roots)
    for root in roots:
        base = str(root).rstrip("/") + "/"
        for sid, rel in (snap.mains.get(str(root)) or {}).items():
            st = snap.stats.get(base + rel)
            if not st or st[1] < now - summaries.LATE - 60 or sid in summary_running:
                continue   # 最后一次调用结束不会晚于文件最后修改的时候
            owner = users.owner_of(sid)
            if not owner or (summaries.USERS is not None and owner not in summaries.USERS):
                continue
            if workflows.is_run(sid) or isolation.for_sid(sid) or users.is_archived(sid):
                continue   # 归档的会话没人用，不为它花钱写摘要
            path = root / rel
            try:
                tail = summary_tail(path)
                if not tail or (end := _iso_ts(tail[0])) is None or not summaries.IDLE <= now - end <= summaries.LATE:
                    continue
                main = calls.file_calls(path)
            except OSError:
                continue
            ts, mid, model = tail
            use = (main.get(mid) or {}).get("use") or {}
            ctx = (use.get("in") or 0) + (use.get("cw") or 0) + (use.get("cr") or 0)
            account = api_calls.INDEX.account(mid)
            family = account_family(account) if account else ""
            if not account or family not in summaries.FAMILIES or summaries.stopped(family):
                continue
            tid = tab_id(path)
            tab = tabs.get(tid)
            now_account = tab.account if tab else accounts.get(tid)
            if now_account and base_account(now_account) != base_account(account):
                continue   # 换过号：缓存在原来的号上，不切号才做
            if tab and tab.model and tab.model.split("[")[0] != model.split("[")[0]:
                continue   # 网页上换过模型
            if not summaries.due(sid, ctx, len(main)):
                continue
            out.append({"sid": sid, "path": path, "mtime": st[1], "tid": tid, "owner": owner, "account": account,
                        "family": family, "model": model, "ctx": ctx, "calls": len(main), "end": ts})
    return out


SummaryDriver = None   # 写摘要的分叉驱动，第一次用时才建：Driver 要等启动时才从 chat 导入（见 summary_driver_class）


def summary_driver_class():
    """写摘要的分叉：选项和主会话一样（缓存才命得中），工具一律拒绝，一轮结束就收。会话保温也用它，只换一句拒绝工具的理由（deny_why）。"""
    global SummaryDriver
    import chat
    from claude_agent_sdk import ResultMessage

    class _SummaryDriver(chat.Driver):
        deny_why = "现在是在后台写会话摘要，不能调用工具，请直接按要求写出来"

        async def _guard(self, inp, tool_use_id, ctx):
            out = await super()._guard(inp, tool_use_id, ctx)
            if out.get("continue_") is False:
                return out
            if inp.get("hook_event_name") == "PreToolUse":
                return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                               "permissionDecisionReason": self.deny_why}}
            return out

        async def _serve(self, client, retry):
            text = await self.inbox.get()
            self._new_turn()
            self.turn = True
            await client.query(text)
            async for msg in client.receive_response():
                self._handle(client, msg)
                if isinstance(msg, ResultMessage):
                    self.task_result = {"result": msg.result, "usage": msg.usage, "is_error": msg.is_error,
                                        "stop_reason": msg.stop_reason}
                    return None
            raise RuntimeError("运行结束前没有收到结果标记")

    SummaryDriver = _SummaryDriver
    return SummaryDriver


def summary_claim(fork: str, me: Who, base_sid: str):
    """分叉出来的会话记在原会话主人名下（照常计费），标成工作流：会话列表、搜索、回忆都不显示它。"""
    users.claim(fork, me, [])
    with users._lock:
        if fork in users.owners:
            users.owners[fork]["workflow"] = {"summary": base_sid}
            users._save(users.OWNERS_FILE, users.owners)


async def summary_run(c: dict):
    import chat
    from dataclasses import replace
    sid, d, summary, why, usage, fork = c["sid"], None, None, "", None, ""
    extra = {"account": c["account"], "model": c["model"], "ctx": c["ctx"]}
    try:
        me = users.Who(c["owner"], c["owner"] in users.ADMINS)
        tab = tabs.get(c["tid"])
        account = c["account"]
        model = launch_model(account, None, tab.model if tab else None)
        effort = launch_effort((efforts.get(c["tid"]) or {}).get("effort"), account, None, model)
        mode = run_mode(account, modes.get(c["tid"], DEFAULT_MODE))
        cwd = await asyncio.to_thread(read_cwd, c["path"], c["mtime"])
        if not cwd:
            raise RuntimeError("会话记录里没有工作目录")
        await asyncio.to_thread(check_paid, me, sid, account)
        if block := await asyncio.to_thread(limit_block, c["path"], c["owner"], account, model,
                                            len(summaries.PROMPT.encode())):
            raise RuntimeError(block)
        fork = str(uuid.uuid4())
        extra["fork"] = fork
        await asyncio.to_thread(summary_claim, fork, me, sid)
        d = (SummaryDriver or summary_driver_class())(fork, cwd, False, account, mode=mode, model=model, effort=effort)
        # 建好以后、事件循环还没跑到它的任务之前换成分叉：从主会话读历史，系统提示词照主会话的拼（CLI 续接时其实沿用记录里第一次的）
        d.options = replace(d.options, resume=sid, fork_session=True, session_id=fork,
                            system_prompt={"type": "preset", "preset": "claude_code",
                                           "append": chat.session_prompt(sid, False, chat.prompt_ratio(model, account))})
        d.send(summaries.PROMPT)
        try:
            await asyncio.wait_for(asyncio.shield(d.task), summaries.TIMEOUT)
        except asyncio.TimeoutError:
            raise RuntimeError(f"超过 {summaries.TIMEOUT} 秒没写完") from None
        result = getattr(d, "task_result", None)
        if d.blocked or d.error:
            raise RuntimeError(d.blocked or d.error)
        if not result:
            raise RuntimeError("没有拿到结果")
        usage = result.get("usage")
        if result.get("is_error"):
            raise RuntimeError(f"回复出错（{result.get('stop_reason')}）")
        text = result.get("result") or ""
        try:
            summary = summaries.parse(text)
        except ValueError as e:   # 回复开头一起记下：只记「没有长摘要」的话查不出是什么回复
            raise RuntimeError(f"{e}（回复开头：{text[:200] or '空的'}）") from None
    except Exception as e:
        why = str(getattr(e, "detail", e))
    finally:
        if d:
            if not d.task.done():
                d.task.cancel()
            await asyncio.gather(d.task, return_exceptions=True)
            try:   # 和网页、工作流一样按真实会话记录记调用是哪个号发的，账照常算
                if path := await asyncio.to_thread(calls.find, fork):
                    await asyncio.to_thread(api_calls.record, path, d.account, "web")
            except Exception as e:
                why = why or f"调用归属收尾失败：{e}"
        hit = summaries.done(sid, c["family"], summary, why, usage, extra)
        try:   # 起名出错（比如这会儿没开着标签页，name_title 抛 409）不能拦住下面的收尾：不然 summary_running 一直留着它，
            named = naming.propose(sid, summary["name"]) if summary else ""   # 到重启前这个会话都不再摘要、也不再保温
        except Exception as e:
            named = f"起名出错：{getattr(e, 'detail', e)}"
        rate = f"，缓存命中 {hit:.0%}" if hit is not None else ""
        if summary:
            print(f"会话 {sid} 写好了摘要（{c['account']}，上下文 {c['ctx'] // 1000}K{rate}）"
                  + (f"，名字没起：{named}" if named else ""), flush=True)
        else:
            print(f"会话 {sid} 的摘要没写成（{c['account']}{rate}）：{why}", flush=True)
        if summaries.stopped(c["family"]):
            print(f"{c['family']} 这一家的号连着 {summaries.BAD_LIMIT} 次没命中缓存，会话摘要在这家的号上先停做，重启后重新开始", flush=True)
        summary_running.discard(sid)


# 会话保温（keepwarm.py）：和会话摘要同一个后台循环，摘要先挑，保温后挑（摘要的分叉也算碰过缓存）
warm_running: set[str] = set()
warm_tails: dict[str, tuple[float, tuple | None]] = {}   # 会话记录 → (清点时的修改时刻, summary_tail)：文件没动过就不再读末尾


def warm_candidates(now: float) -> list[dict]:
    """该保温的会话（在线程里跑）：普通 Claude 订阅号（plain_sub）、不是工作流、独立环境和归档的、这会儿没在跑，
    最后一次碰到缓存（主会话最后一次调用、发出去了的摘要分叉和保温里最晚的）以后正好过了 45～50 分钟，
    离主会话最后一次调用不到 12 小时、不在半夜，号和模型和最后一次调用一样，这次空闲没停（keepwarm.stopped）。
    12 小时内动过的会话每 30 秒都要看一遍，末尾按文件修改时刻记着，没动过的不再读。"""
    global warm_tails
    if keepwarm.broken or config.readonly or keepwarm.night(now) or keepwarm.stopped_all():
        return []
    out, tails = [], {}
    roots = list(project_roots())
    snap = calls.snapshot(roots)
    for root in roots:
        base = str(root).rstrip("/") + "/"
        for sid, rel in (snap.mains.get(str(root)) or {}).items():
            st = snap.stats.get(base + rel)
            if not st or st[1] < now - keepwarm.MAX_SPAN - 60 or sid in warm_running or sid in summary_running:
                continue   # 最后一次调用结束不会晚于文件最后修改的时候
            if not users.owner_of(sid) or workflows.is_run(sid) or isolation.for_sid(sid) or users.is_archived(sid):
                continue
            path = root / rel
            try:
                got = warm_tails.get(str(path))
                tail = got[1] if got and got[0] == st[1] else summary_tail(path)
            except OSError:
                continue
            tails[str(path)] = (st[1], tail)
            if not tail or (end := _iso_ts(tail[0])) is None or now - end > keepwarm.MAX_SPAN:
                continue
            ts, mid, model = tail
            touch = max(end, keepwarm.touched(sid, ts) or 0, summaries.touched(sid, ts) or 0)
            if not keepwarm.IDLE <= now - touch <= keepwarm.LATE or keepwarm.stopped(sid, ts):
                continue
            account = api_calls.INDEX.account(mid)
            if not account or not plain_sub(account):
                continue
            tid = tab_id(path)
            tab = tabs.get(tid)
            now_account = tab.account if tab else accounts.get(tid)
            if now_account and base_account(now_account) != base_account(account):
                continue   # 换过号：缓存在原来的号上
            if tab and tab.model and tab.model.split("[")[0] != model.split("[")[0]:
                continue   # 网页上换过模型
            if busy_sid(sid):
                continue   # 在跑的会话自己会续上；一轮做到一半的记录分叉出去前缀也对不上
            out.append({"sid": sid, "path": path, "mtime": st[1], "tid": tid, "owner": users.owner_of(sid),
                        "account": account, "model": model, "end": ts, "endTs": end})
    warm_tails = tails
    return out


async def warm_run(c: dict):
    """保温一次：照 summary_run 从主会话分叉（号、模型、思考强度、权限模式、系统提示词都一样），
    带 --no-session-persistence 不写记录，所以不登记分叉、不记调用归属；只要回一个数字（keepwarm.PROMPT）。"""
    import chat
    from dataclasses import replace
    sid, d, usage, reply, why, at = c["sid"], None, None, "", "", 0.0
    try:
        me = users.Who(c["owner"], c["owner"] in users.ADMINS)
        tab = tabs.get(c["tid"])
        account = c["account"]
        model = launch_model(account, None, tab.model if tab else None)
        effort = launch_effort((efforts.get(c["tid"]) or {}).get("effort"), account, None, model)
        mode = run_mode(account, modes.get(c["tid"], DEFAULT_MODE))
        cwd = await asyncio.to_thread(read_cwd, c["path"], c["mtime"])
        if not cwd:
            raise RuntimeError("会话记录里没有工作目录")
        await asyncio.to_thread(check_paid, me, sid, account)
        if block := await asyncio.to_thread(limit_block, c["path"], c["owner"], account, model,
                                            len(keepwarm.PROMPT.encode())):
            raise RuntimeError(block)
        fork = str(uuid.uuid4())
        d = (SummaryDriver or summary_driver_class())(fork, cwd, False, account, mode=mode, model=model, effort=effort)
        d.deny_why = "现在是在后台给会话保温，不能调用工具，请直接回复一个数字"
        # 保温的分叉不登记归属的用户、不写记录（--no-session-persistence），钩子和请求刚发出时那道复核（guard、check）
        # 按分叉编号找不到付款人和记录：付款人成了 None，限量号上一律按付不起算，估算又当成会话的第一次请求，保温全会被拦。
        # 所以由这里告诉它们：钱照主会话归属的用户算，上下文照主会话的记录估
        d.payer, d.ctx_path = c["owner"], c["path"]
        d.options = replace(d.options, resume=sid, fork_session=True, session_id=fork,
                            system_prompt={"type": "preset", "preset": "claude_code",
                                           "append": chat.session_prompt(sid, False, chat.prompt_ratio(model, account))},
                            extra_args={**d.options.extra_args, "no-session-persistence": None})
        at = time.time()
        d.send(keepwarm.PROMPT)
        try:
            await asyncio.wait_for(asyncio.shield(d.task), keepwarm.TIMEOUT)
        except asyncio.TimeoutError:
            raise RuntimeError(f"超过 {keepwarm.TIMEOUT} 秒没回") from None
        result = getattr(d, "task_result", None)
        usage = (result or {}).get("usage")
        if d.blocked or d.error:
            raise RuntimeError(d.blocked or d.error)
        if not result:
            raise RuntimeError("没有拿到结果")
        if result.get("is_error"):
            raise RuntimeError(f"回复出错（{result.get('stop_reason')}）")
        reply = (result.get("result") or "").strip()
    except Exception as e:
        why = str(getattr(e, "detail", e))
    finally:
        if d:
            if not d.task.done():
                d.task.cancel()
            await asyncio.gather(d.task, return_exceptions=True)
        hit = keepwarm.done(sid, c["end"], c["endTs"], at, usage, reply, why)
        u = usage or {}
        ctx = (u.get("input_tokens") or 0) + (u.get("cache_creation_input_tokens") or 0) + (u.get("cache_read_input_tokens") or 0)
        rate = f"，上下文 {ctx // 1000}K，缓存命中 {hit:.0%}，写入 {(u.get('cache_creation_input_tokens') or 0) // 1000}K" \
            if hit is not None else ""
        if why:
            print(f"会话 {sid} 没保温成（{c['account']}{rate}）：{why}", flush=True)
        else:
            stop = keepwarm.stopped(sid, c["end"])
            print(f"会话 {sid} 保温了（{c['account']}{rate}）" + (f"，这次空闲不再保温：{stop}" if stop else ""), flush=True)
        if keepwarm.stopped_all():
            print(f"会话保温连着 {keepwarm.BAD_LIMIT} 次没命中缓存，先整个停下，重启后重新开始", flush=True)
        warm_running.discard(sid)


async def summary_loop():
    while True:
        await asyncio.sleep(SUMMARY_GAP)
        try:
            found = await asyncio.to_thread(summary_candidates, time.time())
        except Exception as e:
            print(f"会话摘要清点出错：{type(e).__name__}: {e}\n{traceback.format_exc()}", flush=True)
            found = []   # 不跳过这一格：下面的保温照常清点
        for c in found:
            if len(summary_running) >= summaries.AT_ONCE:
                break
            summaries.begin(c["sid"], c["ctx"], c["calls"], c["end"])
            summary_running.add(c["sid"])
            t = asyncio.create_task(summary_run(c))
            summary_tasks.add(t)
            t.add_done_callback(summary_tasks.discard)
        try:   # 摘要先挑完、先登记（summaries.begin），保温清点时才认得出刚触发的摘要
            warm = await asyncio.to_thread(warm_candidates, time.time())
        except Exception as e:
            print(f"会话保温清点出错：{type(e).__name__}: {e}\n{traceback.format_exc()}", flush=True)
            continue
        for c in warm:
            if len(warm_running) >= keepwarm.AT_ONCE:
                break
            warm_running.add(c["sid"])
            t = asyncio.create_task(warm_run(c))
            summary_tasks.add(t)
            t.add_done_callback(summary_tasks.discard)


@app.get("/api/tabs/{tid}/summary")
def session_summary(tid: str, me: Who = Depends(who)):
    """会话信息里显示的摘要（短的在前，点开看长的）；还没有是 null。前端把 404 当成旧后端没有这个接口，所以别的情况不回 404。"""
    if tid not in tid_sid:
        raise HTTPException(409, "服务器已重启，尚未载入该会话：请重新打开该会话后重试")
    check_see(me, tid_sid[tid])
    s = summaries.get(tid_sid[tid])
    return {"summary": {k: s.get(k) for k in ("short", "long", "at")} if s else None}


class TagsBody(BaseModel):
    tags: list[str]


@app.post("/api/sessions/{tid}/tags")
def set_tags(tid: str, body: TagsBody, me: Who = Depends(who)):
    """给会话打标签。按会话编号来，会话不用先打开；只动 session_tags.json，只读模式也能改。"""
    return {"id": tid, "tags": tag_session(me, tid, body.tags)}


def tag_session(me: Who, tid: str, names: list[str]) -> list[str]:
    """把会话的标签整份换成 names，返回存下的。网页改标签和会话里的 ccgroup tag（group_tags）都走这里，同一套权限：
    看得到、没删掉、能在网页上用它（users.use_why）。"""
    if not re.fullmatch(r"[0-9a-f]{10}", tid):
        raise HTTPException(400, f"会话编号无效：{tid}")
    if tid not in tid_sid:   # 不知道是哪个会话，就没法确认看不看得到；服务器重启后还没列出过它才会这样
        raise HTTPException(404, "服务器已重启，尚未载入该会话：请刷新全部会话或重新打开该会话后重试")
    check_see(me, tid_sid[tid])
    check_alive(tid_sid[tid])
    if why := users.use_why(me, tid_sid[tid]):
        raise HTTPException(403, why)
    return remember_tags(tid, names)


# 分享链接：拿到链接的人先过网页密码、登录，点开就在自己的查看器里打开这个会话，和公开会话一样只能看、不能发话
# （users.add_link_viewer）。只存随机凭证的散列；会话换了归属的用户、归档着的时候即使旧链接仍在也不再有效。
PUBLIC_SHARES_FILE = DATA / "public_shares.json"
public_shares: dict[str, dict] = users._load(PUBLIC_SHARES_FILE, {})
PUBLIC_TOKEN = re.compile(r"[A-Za-z0-9_-]{40,80}\Z")


def share_manager(me: Who, sid: str):
    if not me.name or (not me.admin and me.name != users.owner_of(sid)):
        raise HTTPException(403, "仅会话主人和查看器账号可分享或撤销分享")
    if (users._rec(sid) or {}).get("environment"):   # 和 users.set_visible 一个规矩
        raise HTTPException(400, "独立环境里的会话只供本人使用，不能分享给其他用户")


def share_record(token: str) -> tuple[str, dict]:
    if not PUBLIC_TOKEN.fullmatch(token):
        raise HTTPException(404, "分享链接不存在或已撤销")
    rec = public_shares.get(hashlib.sha256(token.encode()).hexdigest())
    if not isinstance(rec, dict) or not users.SID_RE.fullmatch(rec.get("sid", "")):
        raise HTTPException(404, "分享链接不存在或已撤销")
    sid = rec["sid"]
    if users.is_archived(sid) or users.owner_of(sid) != rec.get("owner"):
        raise HTTPException(404, "分享链接不存在或已撤销")
    return sid, rec


@app.post("/api/tabs/{tid}/public-share")
def create_public_share(tid: str, request: Request, me: Who = Depends(who)):
    tab = seen_tab(tid, me)
    share_manager(me, tab.sid)
    token = secrets.token_urlsafe(36)
    with users._lock:
        public_shares[hashlib.sha256(token.encode()).hexdigest()] = {"sid": tab.sid, "owner": users.owner_of(tab.sid)}
        try:
            users._save(PUBLIC_SHARES_FILE, public_shares)
        except HTTPException:
            public_shares.pop(hashlib.sha256(token.encode()).hexdigest(), None)
            raise
    base = (SHARE_URL or str(request.base_url)).rstrip("/")
    return {"url": f"{base}/share/{token}"}


@app.delete("/api/tabs/{tid}/public-share")
def revoke_public_share(tid: str, me: Who = Depends(who)):
    tab = seen_tab(tid, me)
    share_manager(me, tab.sid)
    with users._lock:
        removed = {k: v for k, v in public_shares.items() if v.get("sid") == tab.sid}
        for k in removed:
            del public_shares[k]
        try:
            users._save(PUBLIC_SHARES_FILE, public_shares)
        except HTTPException:
            public_shares.update(removed)
            raise
    users.clear_link_viewers(tab.sid)
    deny_hidden(tab.sid)   # 靠链接正开着它的标签页当场收到「没有权限」
    return {"revoked": len(removed)}


@app.get("/share/{token}")
def share_link(token: str):
    """分享链接：转进查看器，登录以后由 app.js 的 openShared 凭它打开（下面的 open_share）"""
    return RedirectResponse(f"/#share={token}", status_code=303)


@app.post("/api/share/{token}")
def open_share(token: str, me: Who = Depends(who)):
    """记下这个人能看分享的会话，交回会话编号，前端照常打开"""
    if not me.name:
        raise HTTPException(403, "请登录后打开分享的会话")
    sid, _ = share_record(token)
    users.add_link_viewer(sid, me.name)
    return {"sid": sid}


class ShareBody(BaseModel):
    visible: str | list[str]   # "public"，或者一串用户名


@app.post("/api/tabs/{tid}/share")
def set_share(tid: str, body: ShareBody, me: Who = Depends(who)):
    """改会话的可见范围（主人和查看器账号）。从此看不到它的人，正开着的标签页当场收到「没有权限」。"""
    tab = seen_tab(tid, me)
    users.set_visible(me, tab.sid, body.visible)
    deny_hidden(tab.sid)
    publish(tab)
    return tab.brief()


class OwnerBody(BaseModel):
    owner: str | None = None   # 空就是清掉主人，变回无主


class WorkDevicesBody(BaseModel):
    off: list[str]   # 这个会话取消勾选的工作设备（整份替换）


@app.post("/api/tabs/{tid}/devices", dependencies=[Depends(full_only)])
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


@app.post("/api/tabs/{tid}/owner")
def set_owner(tid: str, body: OwnerBody, me: Who = Depends(who)):
    """查看器账号改会话的主人。"""
    tab = seen_tab(tid, me)
    users.set_owner(me, tab.sid, (body.owner or "").strip() or None)
    deny_hidden(tab.sid)
    publish(tab)
    return tab.brief()


class ArchivedBody(BaseModel):
    archived: bool   # True 归档，False 取消归档


class DeletedBody(BaseModel):
    deleted: bool   # 改名以前的接口：True 归档，False 取消归档


def busy_sid(sid: str) -> bool:
    """会话这会儿在不在跑：标签页的驱动在跑一轮、还挂着后台任务，或者是还在建的子会话（同 sub_state 的 starting、running）。
    只读实例从不导入 chat，没有驱动就是没在跑。"""
    if (b := births.get(f"birth-{sid}")) and not b.error and not b.born:
        return True
    if any(t.sid == sid and t.driver and t.driver.running for t in list(tabs.values())):
        return True
    chat = sys.modules.get("chat")
    return bool(chat) and any(d.session_id == sid and d.alive and (d.running or d.waiting_bg()) for d in list(chat.LIVE))


def family_of(sid: str) -> list[str]:
    """会话连同它开出的分身、子会话（一层层往下），自己在最前。归档、取消归档都按这一家子一起做。"""
    out, todo = [], [sid]
    while todo:
        s = todo.pop(0)
        if s in out:
            continue
        out.append(s)
        todo += [k for k, _ in subsessions.children_of(s)]
    return out


def archive_family(me: Who, sid: str, on: bool) -> list[str]:
    """归档（on）或取消归档一个会话，它的分身、子会话跟着一起；返回动到的会话编号（自己在最前）。
    网页（/api/sessions/{tid}/archived）和会话里的 ccgroup archive、unarchive 都走这里，同一套规矩：
    归档要是会话归属的用户或查看器账号（users.archive_why），取消归档看得到就行；这一家子里有在跑的不让归档，说清是哪几个
    （归档了就没人看得到它在干什么）。归档后这一家子开着的标签页收掉空闲的 CLI，推一条 archived 让各设备上的标签页关掉。"""
    check_see(me, sid)
    fam = family_of(sid)
    if not on:
        hit = [s for s in fam if users.is_archived(s)]
        users.set_archived(me, hit, False)
        return hit
    if why := users.archive_why(me, sid):
        raise HTTPException(403, why)
    if live := [s for s in fam if busy_sid(s)]:
        if live == [sid]:
            raise HTTPException(409, "Claude 正在运行，请在本轮结束后归档")
        names = "、".join(f"「{sub_title(s) or s[:8]}」" for s in live)
        raise HTTPException(409, f"这个会话和它的分身、子会话里，{names}正在运行，请等它们停下后再归档")
    users.set_archived(me, fam, True)
    for s in fam:
        why = users.archived_why(s)
        for t, tab in [(t, tab) for t, tab in list(tabs.items()) if tab.sid == s]:
            tab.drop_driver()
            for queue in subs.pop(t, ()):
                # 旧页面认的是 deleted，一起带上：刷新以前也能当场关掉
                send(queue, json.dumps({"id": t, "archived": why, "deleted": why}, ensure_ascii=False))
    return fam


def archive_tids(sids: list[str]) -> list[str]:
    """这几个会话的标签页编号（开着的标签页，和侧边栏卡片那条路径的），前端照它把侧边栏的行、开着的标签页一起拿掉。"""
    out = {t for t, tab in list(tabs.items()) if tab.sid in sids}
    for s in sids:
        if path := calls.find(s):
            out.add(tab_id(path))
    return sorted(out)


def tid_to_sid(tid: str) -> str:
    """按标签编号找会话编号：取消归档时会话没打开，靠列出卡片时记下的 tid_sid。"""
    if not re.fullmatch(r"[0-9a-f]{10}", tid):
        raise HTTPException(400, f"会话编号无效：{tid}")
    sid = tabs[tid].sid if tid in tabs else tid_sid.get(tid)
    if not sid:
        raise HTTPException(404, "服务器已重启，尚未载入该会话：请刷新全部会话后重试")
    return sid


@app.post("/api/sessions/{tid}/archived")
def set_archived(tid: str, body: ArchivedBody, me: Who = Depends(who)):
    """归档或取消归档会话（会话菜单里归档，全部会话最下面的「已归档」里取消）。只在查看器里记一笔（users.archived），
    会话文件不动，所以只读模式也能做。分身、子会话跟着一起（archive_family）。
    返回动到的会话的标签页编号（ids）和个数，前端照它拿掉侧边栏的行、关掉开着的标签页。"""
    fam = archive_family(me, tid_to_sid(tid), body.archived)
    return {"id": tid, "archived": body.archived, "ids": archive_tids(fam), "count": len(fam)}


@app.post("/api/sessions/{tid}/deleted")
def set_deleted(tid: str, body: DeletedBody, me: Who = Depends(who)):
    """改名以前的接口，刷新以前的旧页面还会调：照归档、取消归档做，回的还是旧的样子。"""
    archive_family(me, tid_to_sid(tid), body.deleted)
    return {"id": tid, "deleted": body.deleted}


# 状态栏脚本（quota_statusline.py）按号存下的最新额度：quota/<号>.json
QUOTA_DIR = DATA / "quota"
LIMIT_KEYS = {"five_hour": "five_hour", "seven_day": "seven_day"}   # 限额事件的种类 → 快照里的键

# 账号血条上红的那段：最近 RECENT_SECS 秒用掉的 5 小时额度，拿额度历史里的读数前后相减。
# 历史文件只会追加，所以记着读到哪儿、每次只读新写的行，内存里只留最近 6 小时的 5 小时窗口读数
RECENT_SECS = 1800
FIVE_SECS = 5 * 3600
history_five: list[tuple[float, str, float, float]] = []   # (ts, 号, 用量百分比, 重置时刻)，按文件里的先后
history_pos = 0
history_lock = threading.Lock()   # quota() 在线程池里跑，几个请求可能同时来读


def read_history(now: float):
    global history_pos
    path = DATA / "quota_history.jsonl"
    try:
        with path.open("rb") as f:
            if path.stat().st_size < history_pos:   # 文件被换过，从头读
                history_pos = 0
                history_five.clear()
            f.seek(history_pos)
            chunk = f.read()
    except OSError:
        return
    end = chunk.rfind(b"\n") + 1   # 最后一行可能还没写完，留到下次
    history_pos += end
    for line in chunk[:end].splitlines():
        with contextlib.suppress(ValueError, KeyError, TypeError):
            r = json.loads(line)
            w = r.get("five_hour") or {}
            if w.get("used_percentage") is not None and w.get("resets_at"):
                history_five.append((float(r["ts"]), r["account"], float(w["used_percentage"]), float(w["resets_at"])))
    keep = now - FIVE_SECS - 3600
    while history_five and history_five[0][0] < keep:
        history_five.pop(0)


def five_recent(account: str, cur: dict, now: float, rows=None) -> float | None:
    """这个号最近 RECENT_SECS 秒用掉的 5 小时额度（百分点）= 现在的读数 − 这段开始那一刻的用量。
    血条上红的那段就是它，任何时候都要给出这个数，不能因为手上的读数不凑巧就不画。
    开始那一刻的用量按那一刻前后最近的两个读数（同一个窗口里的）连线估出来；开窗那一刻用量是 0，
    所以前面总有一个点（这段之前没有读数就用开窗那一刻），后面至少有现在这次读数。
    窗口是这段时间里才开的，整窗用量都算。只有现在这次读数本身缺东西时才给 None。
    rows：额度历史里这个号的那些行（quota 一次分好，先后不变），不给就过整份 history_five。"""
    if cur.get("used_percentage") is None or not cur.get("resets_at"):
        return None
    used, reset, cutoff = float(cur["used_percentage"]), float(cur["resets_at"]), now - RECENT_SECS
    if (cur.get("ts") or 0) <= cutoff:   # 这段时间里一次读数都没有，就是没用过
        return 0.0
    start = reset - FIVE_SECS
    if start >= cutoff:
        return used
    (t0, u0), (t1, u1) = (start, 0.0), (float(cur["ts"]), used)
    # 状态栏和 /usage 报的重置时刻会差一分钟左右，差 10 分钟以内都算同一个窗口
    for ts, a, u, r in history_five if rows is None else rows:
        if a != account or abs(r - reset) > 600:
            continue
        if t0 <= ts <= cutoff:
            t0, u0 = ts, u
        elif cutoff < ts < t1:
            t1, u1 = ts, u
    at_cutoff = u0 + (u1 - u0) * (cutoff - t0) / (t1 - t0) if t1 > t0 else u0
    return min(max(used - at_cutoff, 0.0), used)


@app.get("/api/quota/{account}/round")
def quota_round(account: str, me: Who = Depends(who)):
    """本轮额度只给登录用户；隐藏会话在后端按所属人合并，不下发明细。"""
    import quota_round as rounds
    if not me.name:
        raise HTTPException(401, "请登录后查看本轮额度")
    account = base_account(account)
    if account not in ACCOUNTS or hidden_from(me, account):
        raise HTTPException(404, "未找到该账号")
    q = quota(limit=0)
    snap = q["accounts"].get(account) or {}
    balance = q["balances"].get(account) or {}
    if "five" in balance:
        snap = {"five_hour": {"used_percentage": balance.get("five"), "resets_at": balance.get("five_reset"),
                              "ts": balance.get("ts")}}
    return rounds.current(me, account, snap, session_titles)


@app.get("/api/quota")
def get_quota(limit: int = 50, me: Who = Depends(who)):
    """给这个人看的额度：别人预定的部分算成已经用掉（five_hour.hold、seven_day.hold），自己的预定在 mine 里画蓝条
    （见 reserve.decorate）。其余同 quota。"""
    q = quota(limit)
    q["roundUsage"] = True
    q["configVersion"] = instance.VERSION   # 配置热重读认下过改动就变：前端看到变了重新要号表（app.js），不用刷新页面
    reserve.decorate(q["accounts"], me.name, time.time())
    # route：新建会话时各号的先后（route_rows 的 key），前端账号表照它排（quota.js 的 rankKey）；旧后端不给，前端照旧按血条自己排
    q["route"] = {} if config.readonly else \
        {web_account(r["account"]): list(r["key"]) for r in route_rows(me, users.paid_ok(me), None)}
    for name, entry in API_ENTRIES.items():
        q["accounts"][name] = q["accounts"].get(entry["account"], {})
    q["expires"] = {**q["expires"], **{name: EXPIRES[e["account"]] for name, e in API_ENTRIES.items()
                                        if e["account"] in EXPIRES}}
    if not me.admin and ADMINS_ONLY:   # 查看器账号专属的号：别人看到的额度、到期、限额记录里都不出现
        for key in ("accounts", "expires", "balances", "peak"):
            q[key] = {a: v for a, v in q[key].items() if not admins_only(a)}
        q["log"] = [e for e in q["log"] if not admins_only(e.get("account"))]
    return q


# quota() 一次请求要调好几遍（额度接口、挑号、预测拦截、本轮额度），采样里它占了全局锁不少时间，
# 大头是逐个打开各号的额度文件（近一半）、逐条过整份限额事件记录（约四分之一）、每个号都把整份额度历史过一遍。
# 额度文件按 (inode, 修改时间, 大小) 缓存解析出的内容，没变的不再打开：写这些文件的（状态栏脚本、inbox、/usage 探测、keeper）
# 都是先写临时文件再整个换上，内容一变 inode 和修改时间就跟着变。读不了、不是 JSON 的照旧跳过，也不缓存，下次再读
_quota_files: dict[str, tuple[tuple, dict]] = {}   # 文件名 → ((inode, 修改时间 ns, 大小), 解析出的内容)
_quota_log_win: list = [None, 0, {}]   # [挑的时候 quota_log 的最后一条（对象本身，认 is）, 条数, (号, 窗口) → 胜出的那条]
_quota_cache_lock = threading.Lock()


def _quota_reads() -> list[tuple[str, dict]]:
    """QUOTA_DIR 里各号的读数 [(文件名去掉 .json, 内容)]，按文件名排，和以前 sorted(glob) 的先后一样（同一个号后面的盖前面的）"""
    try:
        ents = sorted((e for e in os.scandir(QUOTA_DIR) if e.name.endswith(".json")), key=lambda e: e.name)
    except OSError:   # 目录还没有（还没有号报过额度）
        return []
    out, keep = [], {}
    for e in ents:
        try:
            st = e.stat()
            key = (st.st_ino, st.st_mtime_ns, st.st_size)
            hit = _quota_files.get(e.name)
            snap = hit[1] if hit and hit[0] == key else json.loads(Path(e.path).read_text())
        except (OSError, ValueError):
            continue
        keep[e.name] = (key, snap)
        out.append((Path(e.name).stem, snap))
    with _quota_cache_lock:
        _quota_files.clear()
        _quota_files.update(keep)
    return out


def _quota_log_winners() -> dict:
    """限额事件记录里每个（号、窗口）最后胜出的那条：按时间先后逐条盖、时刻更晚才盖（和 quota 里以前逐条盖的规矩一样），
    键按第一次出现的先后。quota_log 只在尾上追加、从头删（note_limit），最后一条（对象本身）和条数都没变就是没变，不用重挑"""
    log = quota_log
    last, n = (log[-1] if log else None), len(log)
    with _quota_cache_lock:
        if _quota_log_win[0] is last and _quota_log_win[1] == n:
            return _quota_log_win[2]
    win: dict[tuple[str, str], dict] = {}
    for e in log:
        key = LIMIT_KEYS.get(e.get("type") or "")
        if not key or e.get("utilization") is None:
            continue
        w = win.get((e["account"], key))
        if w is None or (w["ts"] or 0) < e["ts"]:
            win[(e["account"], key)] = e
    with _quota_cache_lock:
        _quota_log_win[:] = [last, n, win]
    return win


def quota(limit: int = 50):
    """各号最新的 5 小时和本周额度，外加最近的限额事件记录（最新的在前）。

    accounts[号] = {five_hour: {used_percentage, resets_at, ts, recent}, seven_day: {...}}，ts 是这一项记下的时间，
    fiveInWeek 是 5 小时窗口用满约合本周的多少（FIVE_IN_WEEK），
    recent 是最近 30 分钟用掉的 5 小时额度（百分点，不知道是 null，见 five_recent）。
    主要来自状态栏脚本（终端里每次收到回复都会更新）；网页对话收到的限额事件要是更新，就用它盖上去。"""
    accounts: dict[str, dict] = {}
    for stem, snap in _quota_reads():
        accounts[snap.get("account") or stem] = {
            k: {**snap[k], "ts": snap.get("ts")} for k in LIMIT_KEYS.values() if isinstance(snap.get(k), dict)}
    # 限额事件按时间先后，后来的盖掉先来的：每个（号、窗口）最后胜出的那条事先挑好（_quota_log_winners），按它们第一次出现的先后盖上去，
    # 和逐条盖的结果一模一样，连号、窗口在表里的先后都一样
    for (acc, key), e in _quota_log_winners().items():
        cur = accounts.setdefault(acc, {}).get(key)
        if not cur or (cur.get("ts") or 0) < e["ts"]:
            accounts[acc][key] = {"used_percentage": e["utilization"] * 100,
                                  "resets_at": e.get("resetsAt"), "ts": e["ts"]}
    now = time.time()
    with history_lock:
        read_history(now)
        rows: defaultdict[str, list] = defaultdict(list)   # 额度历史按号分好，各号只过自己的（以前每个号都把整份历史过一遍）
        for h in history_five:
            rows[h[1]].append(h)
        for name, snap in accounts.items():
            if snap.get("five_hour"):
                snap["five_hour"] = {**snap["five_hour"], "recent": five_recent(name, snap["five_hour"], now, rows.get(name, ()))}
    # 所有号的 1% 都是一个 Pro 号的 1%：套餐更大的号（quota_of 的 scale）官方读数是它自己满额的百分比，在这里乘上倍数，
    # 满额写进 cap（Max 5x 是 500）；用到读数的地方（reserve.rest、前端 quota.js、本轮额度、拦截）一律拿 cap 当满额，不再另乘倍数
    for name, snap in accounts.items():
        if (m := plan_scale(name)) != 1:
            for key in LIMIT_KEYS.values():
                if w := snap.get(key):
                    snap[key] = {**w, "cap": 100 * m, **{f: w[f] * m for f in ("used_percentage", "recent") if w.get(f) is not None}}
    # fiveInWeek：前端按它把本周快用完的号的 5 小时血条砍短；GPT 号和套餐更大的 Claude 号（quota_of）各有各的，写在 fiveInWeekOf 里。
    # weekOnly：没有 5 小时限额的号，血条画本周额度。
    # expires：号 → 到期时刻（unix 秒）。号在本周重置之前就到期时，前端的「in 2d5h」改按到期时刻倒数，
    # 不然用户看到的是一整周，实际到期以后就用不了了
    # API 号（DeepSeek）没有额度窗口：balances 是最近一次查到的平台余额（usage_probe.save_balance，号 → {total 元, available, ts…}），
    # peak 是此刻这个号上的调用按高峰还是空闲价算、到几点换（peak.py），账号面板上挂「高峰」「空闲半价」
    from usage_probe import BALANCE_DIR
    balances = {}
    for a in API:
        with contextlib.suppress(OSError, ValueError):
            balances[a] = json.loads((BALANCE_DIR / f"{a}.json").read_text())
    return {"accounts": accounts, "log": quota_log[::-1][:limit], "fiveInWeek": FIVE_IN_WEEK,
            "fiveInWeekOf": {a: five_in_week(a) for a in (*GPT, *QUOTA_OF)}, "weekOnly": sorted(WEEK_ONLY), "expires": EXPIRES,
            "balances": balances, "peak": {a: {"peak": peak.is_peak(now, m), "until": peak.next_switch(now, m)}
                                           for a in API for m in [api_models(a)[0]] if peak.priced(m)}}


quota_lock = asyncio.Lock()
probe_locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)   # 同一个号同时只跑一个 /usage
last_probe: dict[str, float] = {}   # 号 → 上次查 /usage 的时间
probe_waiting: set[str] = set()     # 已经排好一次延后自动查的号
AUTO_PROBE_GAP = 180   # 自动查同一个号至少隔这么久


async def probe_account(account: str, source: str):
    if account in REMOTE or account in REMOTE_GPT:
        return None   # 远端回环和远端 GPT 的额度不在这边查，要看就去那边看
    account = base_account(account)
    from usage_probe import probe
    async with probe_locks[account]:
        last_probe[account] = time.time()
        got = await probe(account, QUOTA_DIR, source)
    if got is not None:   # 新读数到了：顺手核一下换算系数（coef_check），核不了只是少一次自检
        asyncio.create_task(asyncio.to_thread(coef_check_safe, account))
    return got


def coef_check_safe(account: str):
    try:
        coef_check(account)
    except Exception as e:
        print(f"[换算系数自检] {account} 没核成：{type(e).__name__}: {e}", flush=True)


def after_turn(d: Driver):
    """网页对话一轮结束：按这个驱动的号记下这一轮的每次调用，再自动查一次这个号的限额百分比；
    记下这个会话干完的时刻（侧边栏的未读，见 turn_done）。"""
    tab = next((t for t in tabs.values() if t.driver is d), None)
    sid = tab.sid if tab else d.session_id
    turn_done[sid] = time.time()
    save_seen()   # 写不进去由写盘线程在服务输出里说；记不下来只是重启后侧边栏少一颗未读点
    # 是子会话的话，记下它最后说的话，等着报回父会话（sub_tick）；blocked 说明这一轮是被额度拦下停的（预测拦截、上游报了限额、同组一起停），
    # 汇报里写明到达限额那一行、引它停下前说的话（不引那条断线报错），附上怎么接手。别的原因拦下的（预测出错、没有单价）照出错报
    quota_stop = d.blocked and getattr(d, "block_kind", "") in QUOTA_KINDS
    # 传给它、还没确认进记录的话（say_watch 每 SAY_GAP 秒才看一次）：停下这一刻先核对，进了的这一轮就是回话，不能因为还没轮到核对就漏收
    if tab and (waiting := subsessions.unlanded(sid)):
        try:
            tab.session.poll()
            for rid, text, at in waiting:
                if said_in(tab, text, at):
                    subsessions.relay_landed(rid)
        except OSError as e:
            print(f"会话 {sid} 停下时核对传话进没进记录出错，交给 say_watch 接着看：{e}", flush=True)
    subsessions.turn_ended(sid, d.last_reply, (limit_line(d.blocked) or True) if quota_stop else False)
    path = (tab.session.path if tab else None) or calls.find(d.session_id)
    if path:
        asyncio.create_task(asyncio.to_thread(api_calls.record, path, d.account, api_calls.web_source(d.account)))
    asyncio.create_task(auto_probe(d.account))


def note_mid(d: Driver, mid: str):
    """网页对话的 CLI 一发出请求，就记下这次调用是驱动的号发的（见 api_calls.note）。"""
    async def run():
        try:
            await asyncio.to_thread(api_calls.note, mid, d.account, api_calls.web_source(d.account), d.session_id)
        except Exception as e:
            print(f"记回复编号 {mid} 是 {d.account} 发的失败：{e}", flush=True)
    asyncio.create_task(run())


async def auto_probe(account: str):
    """离上次查不到 AUTO_PROBE_GAP 秒就等到够了再查，这期间又结束的轮次共用这一次。"""
    if account in BANNED or account in REMOTE or account in REMOTE_GPT or account in probe_waiting:
        return
    probe_waiting.add(account)
    try:
        await asyncio.sleep(max(0, last_probe.get(account, 0) + AUTO_PROBE_GAP - time.time()))
        await probe_account(account, "usage-auto")
    except Exception as e:
        print(f"自动查 {account} 的限额百分比失败：{e}", flush=True)
    finally:
        probe_waiting.discard(account)


# 号 → 上游上次报限额的时刻（chat.Driver._upstream_limit）。上游刚拒过的号，读数说还有余量也不可信（那次拒绝就是在读数说还有的时候发生的），
# 这么久之内不当自动切号的目标：不然 A 被拒切到 B、B 被拒又按 A 的读数切回 A，能一直来回空转。和 AUTO_GO_MIN_GAP 同一个考虑
limit_hits: dict[str, float] = {}
limit_until: dict[str, float] = {}
LIMIT_AVOID = 1800      # 一次最多停这么久（上游给的再长也截到这里）
LIMIT_UNKNOWN = 0       # 上游没说停多久就不停：号可能只是被瞬时拒了一下，锁住它比空转更糟


def cool(account: str, wait: float | None = None):
    """号被上游拒了：停一段。上游说了停多久就按它说的（retry-after），没说就按 LIMIT_UNKNOWN。
    网页和对外接口共用这一处，不能一边半小时、一边按上游。"""
    account = base_account(account)
    now = time.time()
    limit_hits[account] = now          # 只作记录，查“上次被拒是什么时候”
    limit_until[account] = now + min(LIMIT_UNKNOWN if wait is None else max(0.0, wait), LIMIT_AVOID)


def cooling_until(account: str) -> float:
    """这个号停到什么时候。"""
    return limit_until.get(base_account(account), 0.0)


def upstream_limit(d: Driver):
    """上游报了限额：记下时刻，当场重查这个号的额度（不等 AUTO_PROBE_GAP，/usage 不花额度）。
    别的会话挑号、这个会话额度恢复后自动继续（resets_of）都要按新读数来，上一次读数正是没看出它已经满了的那个"""
    # CLI 报的限额（5 小时、本周用满）是真用完了，不是瞬时拒绝，查不到要停多久就按 LIMIT_AVOID 停半小时，不按 LIMIT_UNKNOWN：
    # 按 0 停等于不停，读数还说有余量时 switch_target 会在两个都被拒的号之间来回切
    cool(d.account, LIMIT_AVOID)

    async def run():
        try:
            await probe_account(d.account, "usage-limit")   # 正在查的话等它查完再查一次：那次可能是在被拒之前开始的
        except Exception as e:
            print(f"上游报了限额，重查 {d.account} 的额度失败：{e}", flush=True)
    asyncio.create_task(run())


@app.post("/api/quota/refresh", dependencies=[Depends(full_only)])
async def refresh_quota(me: Who = Depends(who)):
    """手动刷新额度：能用的号同时各开一次交互界面跑 /usage（不发消息、不花额度），结果记进 quota/。
    一个号大约十秒；同一时间只跑一次。"""
    if quota_lock.locked():
        raise HTTPException(409, "正在刷新，请稍候")
    async with quota_lock:
        names = [a for a in ACCOUNTS if a not in BANNED and a not in API_ENTRIES
                 and a not in REMOTE and a not in REMOTE_GPT]
        got = await asyncio.gather(*(probe_account(a, "usage") for a in names), return_exceptions=True)
    errors = {a: str(r) for a, r in zip(names, got) if isinstance(r, BaseException)}
    return {**get_quota(me=me), "errors": errors}


# ---------- 预定额度和预测拦截（算法在 reserve.py） ----------

SETTLE_SECS = 2   # 后台循环隔多久把新调用分给预定一次


def can_pay(payer: str | None, account: str) -> bool:
    """用绿的要付钱：限量号在多用户实例里要余额还没透支到 OVERDRAFT（和 users.paid_why 同一条线）。
    号主用自己的号不看余额：花的钱又流回他自己。"""
    account = base_account(account)
    if account in REMOTE and REMOTE[account].get('billing') == 'upstream':
        return payer is not None and payer == REMOTE[account].get('user')
    if account not in PAID or not users.MULTI or owns(payer, account):
        return True
    return payer is not None and users.cached_balance(payer) > users.OVERDRAFT


def live_uses() -> dict[str, dict]:
    """正在跑的网页对话从流事件里当场记下的最近几次请求（会话记录里可能还没写进去）：回复编号 → {model, use}。"""
    out = {}
    if Driver is None:
        return out
    import chat
    # 尚未挂到标签页上的新会话、工作流任务也要算，不能等落盘后才看见用量。
    for d in list(chat.LIVE):
        out.update({v["mid"]: v for v in list(d.last_use.values()) if v.get("mid")})
    return out


def _since_of(w: dict, now: float) -> float:
    """估读数以后的用量从哪一刻算起：读数的时刻；窗口已经过了重置时刻的，从重置那一刻算起。"""
    t = w.get("ts") or 0
    if w.get("resets_at") and w["resets_at"] <= now:
        t = max(t, w["resets_at"])
    return t


def estimated(account: str, snap: dict, now: float, tables: dict | None = None) -> tuple[float, float]:
    """读数之后这个号又用了多少（所有人的调用按单价估）：(5 小时百分点, 本周百分点)。
    读数要隔一阵才查一次，拦截和下单都要把这段补上。tables 是事先读好的调用表（estimate_tables），没给就当场读。"""
    out, live = [], live_uses()
    for key in ("five_hour", "seven_day"):
        w = snap.get(key)
        if not w:
            out.append(0.0)
            continue
        out.append(reserve.spent_since(account, _since_of(w, now), live, tables))
    return out[0], out[1] * five_in_week(account)


def estimate_tables(account: str, now: float | None = None) -> dict:
    """estimated 要读的各会话调用表，在拿预定的锁之前读好（reserve.tables_since）：要读会话记录，重启后冷读能有十几秒，
    以前在锁里读，看身份、看额度、事件循环里算花费全都等着这把锁。没有读数的号是空的（estimated 也用不上）。"""
    account, now = base_account(account), time.time() if now is None else now
    snap = quota(limit=0)["accounts"].get(account) or {}
    ts = [_since_of(w, now) for k in ("five_hour", "seven_day") if (w := snap.get(k))]
    return reserve.tables_since(account, min(ts)) if ts else {}


def room_for(payer: str | None, account: str, now: float, pay: bool | None = None,
             tables: dict | None = None) -> tuple[dict | None, dict]:
    # API用量与在途预算一起切换，预测必须拿到同一个时刻的快照。要读会话记录的那部分（estimate_tables）在拿锁之前读好，
    # 锁里只用内存里的数：调用的地方已经拿着这把锁（分预定、API 预算）时，由它们在拿锁之前读好交进来
    if tables is None:
        tables = estimate_tables(account, now)
    # 付不付得起钱（can_pay）要看余额，余额过了 10 秒就要整本账重算，重启后冷算十几秒：也在拿锁之前算好。
    # 以前在锁里算（_heavy 见拿着这把锁就当场算），分预定一趟能拿着锁好几秒，看身份、看额度、新建会话的线程全等它
    if pay is None and not reserve._lock._is_owned():
        pay = can_pay(payer, account)
    with reserve._lock:
        return _room_for(payer, account, now, pay, tables)


def _room_for(payer: str | None, account: str, now: float, pay: bool | None = None,
              tables: dict | None = None) -> tuple[dict | None, dict]:
    """这个人此刻在这个号上还能用多少（reserve.split 拆好的几段，按读数加上之后的估算，别人的预定算用掉），和用到的读数。
    从没查到过这个号的额度是 None：不知道就没法预测（界面上这个号本来就写着「–」）。"""
    account = base_account(account)
    snap = quota(limit=0)["accounts"].get(account) or {}
    if not snap.get("five_hour") and not snap.get("seven_day"):
        return None, snap
    view = {k: dict(v) for k, v in snap.items() if isinstance(v, dict)}
    reserve.decorate({account: view}, payer, now)
    est5, estW = estimated(account, snap, now, tables)
    pending = api_gateway.held(account)
    five = reserve.rest(view.get("five_hour"), now, est5 + pending)
    week = reserve.rest(view.get("seven_day"), now, estW + pending * five_in_week(account))
    # 没有 5 小时限额的号（WEEK_ONLY）只受本周额度限制，5 小时这层当成无穷大
    F = math.inf if account in WEEK_ONLY else 100.0 if five is None else five
    sp = reserve.split(F, week, view.get("mine"), can_pay(payer, account) if pay is None else pay, k=five_in_week(account))
    return sp, snap


def green_left(user: str, account: str, tables: dict | None = None, pay: bool | None = None) -> float:
    """这个人此刻在这个号上还剩多少绿的（5 小时百分点，付不起钱就是 0）：保底的预定只在它用完时才动，特惠免掉的那几成要它来出。
    不知道额度就当还有，而且足够（特惠按折扣全免，reserve._settle）。分预定拿着锁调它，调用表和付不付得起钱（can_pay，要算整本账）
    由 reserve.process 在拿锁之前算好交进来。"""
    sp, _ = room_for(user, account, time.time(), pay=pay, tables=tables)
    return sp["g"] if sp else math.inf


def en_time(ts: float, now: float) -> str:
    """照官方限额提示的写法：当天的「3:40pm」「3pm」，不是当天的带上「Oct 14, 」。"""
    d = datetime.fromtimestamp(ts)
    ap, h = ("am" if d.hour < 12 else "pm"), d.hour % 12 or 12
    t = f"{h}:{d.minute:02d}{ap}" if d.minute else f"{h}{ap}"
    return t if d.date() == datetime.fromtimestamp(now).date() else f"{d.strftime('%b')} {d.day}, {t}"


def pct(x: float) -> str:
    """给人看的百分点：小的多留一位，免得「要用 0.1%、只能用 0.1%」看不出差在哪。"""
    return f"{x:.2f}%" if x < 10 else f"{x:.1f}%"


def limit_head(snap: dict, sp: dict, now: float) -> str:
    """仿照官方写的到达限额那一行的开头。"""
    five, week = snap.get("five_hour") or {}, snap.get("seven_day") or {}
    if sp["weekBound"] and week.get("resets_at"):
        return f"Weekly limit reached ∙ resets {en_time(week['resets_at'], now)}"
    if five.get("resets_at") and five["resets_at"] > now:
        return f"5-hour limit reached ∙ resets {en_time(five['resets_at'], now)}"
    return "5-hour limit reached"


def limit_block(path, payer: str | None, account: str, model: str | None, new_bytes: int = 0, images: int = 0,
                call_account: dict | None = None, last: dict | None = None, tool: bool = False,
                extra: float = 0.0, extra_how: str = "", out_tokens: float | None = None) -> str:
    """预测拦截：预计下一次请求会把这个人在这个号上能用的额度（绿的加自己的蓝，5 小时和本周都算，
    别人的预定在他看来就是用掉了）扣到 0 以下，就不让它发出去，返回仿照官方写的到达限额那一行；能发是空字符串。
    不留余量、不问、没有强制继续：等重置，或者别的条件解除（发了额度、换了号、预定的窗口到了）才能接着用。
    最要防的是带着长上下文换号（整段重新写入缓存）和一次塞进很长的输入；别人预定的额度也靠它保住。
    extra 是同时还要花的（5 小时百分点，比如派出去的子代理的第一次请求），extra_how 说它是什么；out_tokens 指定输出多少（压缩用）。"""
    account = base_account(account)
    now = time.time()
    sp, snap = room_for(payer, account, now)
    if sp is None:
        return ""
    cost, how = reserve.next_cost(path, account, model, new_bytes, images, call_account, last, tool, out_tokens)
    cost += extra
    if cost <= sp["total"]:
        return ""
    # 没有 5 小时限额的号，换成本周额度的百分点给人看（算的时候用的是计价单位，见 instance.py 的 week_only）
    # 这段说明会话里的 AI 也看得到（工具被拒的理由），所以不提查看器、号和查看器账号，只说额度
    # （不能有让 AI 觉察到是共用环境、有人管着的提醒）
    k, of = (five_in_week(account), "本周额度") if account in WEEK_ONLY else (1.0, "5 小时额度")
    detail = (f"预测拦截：下一次请求预计要用{of}的 {pct(cost * k)}（{how}{extra_how}），"
              f"此刻只能用 {pct(sp['total'] * k)}")
    if not can_pay(payer, account):
        full, _ = room_for(payer, account, now, pay=True)
        if full and cost <= full["total"]:
            return f"余额不足，预定额度也不足以支付本次请求（{detail}）"
    return f"{limit_head(snap, sp, now)}（{detail}）"


COMPACT_OUT = 20000   # 压缩上下文那次请求大约输出多少 token（写摘要；实测一次 20673）


def guard(d: Driver, inp: dict) -> str:
    """网页对话里 CLI 发请求之前的预测拦截（chat.Driver._guard 调它），按钩子分：
    - 工具执行后 / 执行出错：下一次请求带上这次工具结果（出错时是出错信息）；
    - 工具执行前：被拒绝的工具不会再有执行后的钩子，下一次请求在这里就要核，结果多大还不知道，按 0 算；
      派子代理（Agent）还要加上子代理的第一次请求（系统提示词加上派给它的任务说明，整段算缓存写入）；
    - 开新的一轮（用户的话、后台任务完成的通知）：下一次请求带上这段话；
    - 压缩之前：整段上下文加上一份摘要的输出。
    子代理里的钩子按子代理自己那份记录估。"""
    ev = inp.get("hook_event_name") or ""
    main = d.environment.path(inp.get("transcript_path") or ".") if d.environment else hostfs.Path(inp.get("transcript_path") or "")
    path = main
    if aid := inp.get("agent_id"):
        sub = main.with_suffix("") / "subagents" / f"agent-{aid}.jsonl"
        path = sub if sub.exists() else main
    if not path.is_file():
        path = getattr(d, "ctx_path", None) or calls.find(d.session_id)   # 保温的分叉不写记录，照主会话的估（warm_run）
    tab = next((t for t in list(tabs.values()) if t.driver is d), None)
    accs = tab.call_accounts() if tab else dict.fromkeys(d.mids, d.account)
    # 主对话的上一次请求从驱动当场记的流事件里拿（这时 CLI 多半还没把它写进记录）；子代理对不上号，按它自己的记录
    last = None if inp.get("agent_id") else d.last_use.get(None)
    payer = getattr(d, "payer", None) or users.owner_of(d.session_id)   # 保温的分叉没登记归属的用户（warm_run）
    if ev in ("PostToolUse", "PostToolUseFailure"):
        got = inp.get("tool_response") if ev == "PostToolUse" else inp.get("error")
        nbytes = len(json.dumps(got, ensure_ascii=False, default=str).encode())
        return limit_block(path, payer, d.account, d.model, nbytes, 0, accs, last, tool=True)
    if ev == "PreToolUse":
        extra, extra_how = 0.0, ""
        if inp.get("tool_name") in ("Agent", "Task"):
            ti = inp.get("tool_input") or {}
            model = ti.get("model") or (last or {}).get("model") or d.model
            extra, _ = reserve.next_cost(None, d.account, model, len(json.dumps(ti, ensure_ascii=False).encode()))
            extra_how = f"，再加上派出去的子代理的第一次请求约 {pct(extra)}"
        return limit_block(path, payer, d.account, d.model, 0, 0, accs, last, tool=True, extra=extra, extra_how=extra_how)
    if ev == "UserPromptSubmit":
        return limit_block(path, payer, d.account, d.model, len((inp.get("prompt") or "").encode()), 0, accs, last)
    if ev == "PreCompact":
        return limit_block(path, payer, d.account, d.model, 0, 0, accs, last, out_tokens=COMPACT_OUT)
    return ""


def check(d: Driver) -> str:
    """一次请求刚发出（chat.Driver._check 调它）：此刻这个人在这个号上已经没有能用的了，就拦下，后面的一次都不许再发。
    钩子没问到就发出去的请求最多漏这一次。"""
    if getattr(d, "entry_account", d.account) in API_ENTRIES:
        return ""   # 网关已在发送前为整笔请求预留预算，不用自己的预留再把自己截断
    now = time.time()
    sp, snap = room_for(getattr(d, "payer", None) or users.owner_of(d.session_id), d.account, now)
    if sp is None or sp["total"] > 0:
        return ""
    return f"{limit_head(snap, sp, now)}（当前已无可用额度，后续请求不再发送）"   # 不提查看器和号，见 limit_block


class ReserveBody(BaseModel):
    account: str
    front: bool = True        # 先用预定的（蓝条在绿条右边）；False 是当保底，最后才用（蓝条在左边）
    five: list[dict] = []     # 5 小时预定：[{start 窗口开始时刻（面板给的）, pct 订百分之几}]
    week: float = 0           # 周预定：本周额度的百分之几
    weeks: list[dict] = []    # 以后几周的周预定：[{start 那一周的开始时刻（面板给的）, pct 订那一周的百分之几}]


def reserve_ctx(me: Who, account: str, book: bool = False) -> tuple[float, dict, float, float]:
    """预定面板和下单共用的前置检查；book 为真是下单。"""
    account = base_account(account)
    if account not in ACCOUNTS or account in BANNED:
        raise HTTPException(400, f"{account} 当前不可用，无法预定")
    if not me.name:
        raise HTTPException(401, "请登录后预定")
    # 号主关了别人的预定（users.set_reserve_open）：别人打开面板、下单都在这里挡下，号主自己照常订。
    # 查看器账号照样能打开面板看这个号上的预定、撤销，只是也不能下新单（closed 告诉前端）。
    # 用 403 和别的出错分开，前端认出它就只写这一句，不写成「打开失败」
    if account in users.reserve_closed and not owns(me.name, account) and (book or not me.admin):
        raise HTTPException(403, f"{account} 暂不接受预定")
    now = time.time()
    snap = quota(limit=0)["accounts"].get(account) or {}
    est5, estW = estimated(account, snap, now)
    pending = api_gateway.held(account)
    return now, snap, est5 + pending, estW + pending * five_in_week(account)


@app.get("/api/reserve/{account}")
def reserve_plan(account: str, me: Who = Depends(who)):
    """预定面板：从当前窗口起本周每个窗口最多还能订多少、本周还能订多少、自己在这个号上的每一批、开窗服务活着没有。"""
    account = base_account(account)
    if hidden_from(me, account):
        raise HTTPException(404, "未找到该账号")
    now, snap, est5, estW = reserve_ctx(me, account)
    # 不开放预定的号（NO_RESERVE，智谱这类订阅制 API 号也在里面）：号主的折扣进度条长在这个面板里，号主打开时不报错，
    # 只给折扣要用的几项（noReserve 告诉前端藏起预定部分）；别人打开照旧由 reserve.plan 报「不开放预定」
    if account in NO_RESERVE and owns(me.name, account):
        return {"account": account, "noReserve": True, "owner": True, "charge": account in PAID,
                "ownerPromo": reserve.owner_factor(account, now), "keeper": reserve.keeper_status(now)}
    try:
        p = reserve.plan(account, snap, me.name, now, est5, estW)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {**p, "account": account, "charge": account in PAID, "price": rates.price_of(account),   # 收钱时乘的比例（GPT 号再打折）
            "mine": reserve.mine_list(account, me.name, now),
            # 这个号上所有人的每一批谁都看得到（血条上照旧看不出有人预定，点进面板才看详情）；
            # 别人的单只有查看器账号能逐批撤销（/api/admin/reserve/cancel），canCancel 告诉前端放不放撤销按钮
            "all": reserve.mine_list(account, None, now), "canCancel": bool(me.admin),
            # owner：看的人是这个号的号主，面板上有「接受别人预定」的开关（closed 是关着），「我的预定」每一批能自己撤销（/api/reserve/cancel）
            "owner": owns(me.name, account), "closed": account in users.reserve_closed,
            # ownerPromo：号主才给，这个号现在收原价的几成（号主自己定的折扣，reserve.owner_factor），面板上拖进度条改
            "ownerPromo": reserve.owner_factor(account, now) if owns(me.name, account) else None,
            "keeper": reserve.keeper_status(now), "estimated": {"five": est5, "week": estW}}


@app.post("/api/reserve", dependencies=[Depends(full_only)])
def make_reservation(body: ReserveBody, me: Who = Depends(who)):
    # 从读余量到落下预定之间不让API插入另一笔预算，避免同一份容量被重复出售。
    # 锁里要核余额（整本账，沿用 10 秒）：先在锁外算一份，锁里直接用上，不让别人陪着等
    if me.name:
        users.cached_balance(me.name)
    with reserve._lock:
        return _make_reservation(body, me)


def _make_reservation(body: ReserveBody, me: Who):
    """下一批预定，一次付清（限量号才收钱），返回这一批和刷新后的面板。"""
    body.account = base_account(body.account)
    if hidden_from(me, body.account):
        raise HTTPException(404, "未找到该账号")
    now, snap, est5, estW = reserve_ctx(me, body.account, book=True)

    def check_money(cost: float):
        cost *= rates.price_of(body.account)   # 预定按单价算出的点数，收钱时和花费一样打折（账本里也这样算）
        # 号主订自己的号不看余额：付的钱马上又记进他的号上收入（users.earnings）
        if cost > 0 and users.MULTI and not owns(me.name, body.account):
            bal = users.ledger(me.name, users.all_sessions_snapshot())["balance"]   # 下单扣钱，现清点（同 my_ledger）
            if bal - cost < users.OVERDRAFT:
                raise ValueError(f"余额不够：这一批要 {cost * reserve.FEN:.1f} 分，余额只有 {bal * reserve.FEN:.1f} 分")
    try:
        b = reserve.book(body.account, snap, me.name, now, body.five, body.week, body.front, est5, estW,
                         body.account in PAID, check_money, body.weeks)
    except ValueError as e:
        raise HTTPException(400, str(e))
    users.forget_balance(me.name)
    return {"batch": b, "plan": reserve_plan(body.account, me)}


class CancelBody(BaseModel):
    id: str


@app.post("/api/admin/reserve/cancel")
def cancel_reservation(body: CancelBody, me: Who = Depends(who)):
    """查看器账号撤销某人的一批预定：没用掉的那几成退钱，这一批作废、占着的额度还回去（见 reserve.cancel）。
    用户自己只能撤销自己在自己号上的单（/api/reserve/cancel）。返回这一批（带 cancel）、退回的钱（乘过收钱比例的点数）和刷新后的面板。"""
    users.need_admin(me)
    return do_cancel(body.id, me)


class FillBody(BaseModel):
    account: str
    apply: bool = False   # 不给就只列出能订多少，不下单
    probe: bool = True    # 先给这个号跑一次 /usage（不发消息、不花额度），用新读数下单
    # 不订满时给上限（百分点，按这个号自己的本周额度）：week 是本周最多订多少，later 是以后每周最多订多少；不给就订满
    week: float | None = None
    later: float | None = None


@app.post("/api/admin/reserve/fill", dependencies=[Depends(full_only)])
async def fill_for_owner(body: FillBody, me: Who = Depends(who)):
    """查看器账号替专属号的号主把能订的额度全部订完：
    本周订满还没被任何人占的部分，以后各周（到到期为止）各订满还没被订的部分，先用预定；5 小时窗口不单订，
    周预定已经让别人看来本周用完、被预测拦截挡住。号主订自己的号不核余额，付的钱又记回他的号上收入。
    预定在这个进程的内存里，所以只能由查看器自己下单，不能让外面的脚本趁它跑着往预定文件里追加（两边会把同一份额度卖两次）。
    以后要放开给别人订，撤掉他以后几周的那份就行（他自己在「我的预定」里撤，或查看器账号 /api/admin/reserve/cancel）。
    week、later 给了就不订满：本周最多订 week，以后每周最多订 later（号升了套餐、只给号主一部分时用）。"""
    users.need_admin(me)
    account = base_account(body.account)
    if account not in ACCOUNTS:
        raise HTTPException(404, f"没有 {account} 这个号")
    for what, v in (("本周上限", body.week), ("以后每周上限", body.later)):
        if v is not None and not (math.isfinite(v) and v >= 0):
            raise HTTPException(400, f"{what}要写不小于 0 的百分数，现在是 {v}")
    owner = (OWNERS.get(account) or (None,))[0]
    if not owner:
        raise HTTPException(400, f"{account} 没有号主，不知道替谁订")
    if owner not in users.users:
        raise HTTPException(400, f"{account} 的号主 {owner} 不是这个实例的网页账号（账号名区分大小写），订不了")
    probed = None
    if body.probe:
        try:
            probed = await probe_account(account, "usage")
        except Exception as e:   # 查不到就停下，不拿旧读数悄悄下单
            raise HTTPException(502, f"{account} 查额度失败：{e}")

    def run():
        who_ = Who(owner)
        with reserve._lock:
            now, snap, est5, estW = reserve_ctx(who_, account, book=True)
            try:
                p = reserve.plan(account, snap, owner, now, est5, estW)
            except ValueError as e:
                raise HTTPException(400, str(e))
            cap = lambda m, c: m if c is None else min(m, c)
            week_pct = round(cap(p["weekMax"], body.week), 3)
            weeks = [{"start": w["start"], "pct": round(cap(w["max"], body.later), 3)} for w in p["weeks"]]
            weeks = [w for w in weeks if w["pct"] > 0]
            out = {"account": account, "owner": owner, "probed": probed is not None, "snapshot": snap,
                   "weekReset": p["weekReset"], "weekMax": p["weekMax"], "weekPick": week_pct,
                   "weeks": [{**{k: w[k] for k in ("start", "end", "max", "mine")}, "pick": round(cap(w["max"], body.later), 3)}
                             for w in p["weeks"]], "batch": None}
            if body.apply and (week_pct > 0 or weeks):
                try:
                    b = reserve.book(account, snap, owner, now, [], week_pct, True, est5, estW, account in PAID, lambda cost: None, weeks)
                except ValueError as e:
                    raise HTTPException(400, str(e))
                out["batch"] = {k: b[k] for k in ("id", "user", "account", "front", "week", "weeks")}
                print(f"{me.name} 替号主 {owner} 订了 {account}：批 {b['id']}，本周 {week_pct:.2f}%，以后 {len(weeks)} 周"
                      + (f"（以后每周最多 {body.later}%）" if body.later is not None else ""), flush=True)
        users.forget_balance(owner)
        return out
    return await asyncio.to_thread(run)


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


@app.post("/api/admin/config/reload")
async def reload_config(request: Request, me: Who = Depends(who)):
    """重读 instance.json：认下的原地换上，没认的（要重启才生效的）原样列出来；配置有错就一项不动，把原因交回去。
    返回 {ok, error, applied, rejected, version}，版本号变了前端会重新要号表（/api/quota 的 configVersion）"""
    token = request.headers.get(RELOAD_HEADER) or ""
    if not me.admin and not (token and hmac.compare_digest(token, _reload_token)):
        raise HTTPException(403, "只有查看器账号或运行这个实例的系统用户能重读配置")
    r = await asyncio.to_thread(instance.reload, {config.account} if config.account else set())
    if r["ok"] and r["applied"]:
        isolation.refresh_shared_only()
        if r["expiresChanged"]:
            reserve.rehistory()   # 自动特惠的时段按新到期时间重算
        # 额度换算改了：这几个号上还没过期的预定都列进日志（按下单时的大小收的钱，现在按新换算扣），要不要撤了重订由查看器账号定
        if r["quotaChanged"]:
            lines = reserve.conversion_report(time.time(), set(r["quotaChanged"]))
            for line in lines or [f"{'、'.join(r['quotaChanged'])} 上没有还没过期的预定"]:
                print(f"额度换算改了：{line}", flush=True)
    by = me.name or "同步脚本"
    if not r["ok"]:
        print(f"{by} 重读配置没成，照旧用原来的：{r['error']}", flush=True)
    else:
        print(f"{by} 重读了配置（版本 {r['version']}）：认下 {'；'.join(r['applied']) or '无'}"
              + (f"；要重启才生效的 {'；'.join(r['rejected'])}" if r["rejected"] else ""), flush=True)
    return {k: r[k] for k in ("ok", "error", "applied", "rejected", "version")}


@app.post("/api/reserve/cancel", dependencies=[Depends(full_only)])
def cancel_own_reservation(body: CancelBody, me: Who = Depends(who)):
    """号主撤销自己在自己号上的一批预定：付的钱本来就流回号主自己，撤了是把占着的额度还给别人。
    别人的单、在别人号上下的单都撤不了，那些只有查看器账号能撤。退钱、作废同 /api/admin/reserve/cancel。"""
    with reserve._lock:
        b = next((x for x in reserve.batches if x["id"] == body.id), None)
    if not b:
        raise HTTPException(400, "该批预定不存在，可能已被撤销")
    if b["user"] != me.name or not owns(me.name, b["account"]):
        raise HTTPException(403, "仅可撤销您在自己账号上的预定")
    return do_cancel(body.id, me)


class OpenBody(BaseModel):
    open: bool


@app.post("/api/reserve/{account}/open", dependencies=[Depends(full_only)])
def set_reserve_open(account: str, body: OpenBody, me: Who = Depends(who)):
    """号主开关别人在这个号上下新的预定（users.set_reserve_open）。只回开关现在的状态，不连带算面板：
    额度没查到时面板算不出来，开关却已经存下了，不能报成没改成。"""
    if account not in ACCOUNTS:
        raise HTTPException(400, f"账号 {account} 不存在")
    account = base_account(account)
    users.set_reserve_open(me, account, body.open)
    print(f"预定：{me.name} {'打开' if body.open else '关掉'}了别人在 {account} 上的预定", flush=True)
    return {"account": account, "closed": account in users.reserve_closed}


class PromoBody(BaseModel):
    factor: float   # 收原价的几成，0～1


@app.post("/api/reserve/{account}/promo", dependencies=[Depends(full_only)])
def set_owner_promo(account: str, body: PromoBody, me: Who = Depends(who)):
    """号主定自己名下的号从现在起收原价的几成（reserve.set_owner_promo）：只管以后的调用，以前的账不动。
    只有号主自己能定，查看器账号也不能替别人定。只回现在的折扣。"""
    if account not in ACCOUNTS:
        raise HTTPException(400, f"账号 {account} 不存在")
    account = base_account(account)
    if not owns(me.name, account):
        raise HTTPException(403, f"仅 {account} 的号主可设置折扣")
    if not 0 <= body.factor <= 1:
        raise HTTPException(400, "折扣须在原价的 0%～100% 之间")
    f, now = round(body.factor, 2), time.time()
    if f != reserve.owner_factor(account, now):
        try:
            reserve.set_owner_promo(account, f, me.name, now)
        except OSError as e:
            raise HTTPException(500, f"折扣保存失败：{e}")
        print(f"折扣：{me.name} 把 {account} 改成收原价的 {f * 100:g}%", flush=True)
    return {"account": account, "ownerPromo": f}


def do_cancel(batch_id: str, me: Who) -> dict:
    """撤销一批预定（谁能撤由调用的接口先核好），写日志，返回这一批、退回的钱和刷新后的面板。"""
    try:
        b = reserve.cancel(batch_id, me.name, time.time())
    except ValueError as e:
        raise HTTPException(400, str(e))
    users.forget_balance(b["user"])
    users.forget_balance((users.OWNERS.get(b["account"]) or (None,))[0])   # 退的钱也从号主的号上收入里减掉
    refund = b["cancel"]["refund"] * rates.price_of(b["account"])
    print(f"预定：{me.name} 撤销了 {b['user']} 在 {b['account']} 上的一批预定 {b['id']}，"
          f"下单 {b['points']:.4f} 点、退回 {b['cancel']['refund']:.4f} 点（收钱时乘 {rates.price_of(b['account'])}）", flush=True)
    return {"batch": b, "refund": refund, "plan": reserve_plan(b["account"], me)}


@app.get("/api/tags")
def all_tags(me: Who = Depends(who)):
    """只列这个用户看得到的会话标签，私有标签和颜色键也不能泄露给别人。"""
    for d in project_dirs(me):
        if d.is_dir():
            for p in children(d, "*.jsonl"):
                tid_sid[tab_id(p)] = p.stem
    count = Counter(n for tid, names in tags.items()
                    if tid in tid_sid and users.can_see(me, tid_sid[tid])
                    for n in names)
    return {"tags": [n for n, _ in count.most_common()], "colors": {n: c for n, c in tag_colors.items() if n in count}}


class TagColorBody(BaseModel):
    tag: str
    color: int | None = None   # 色板里的第几种；不给就回到按名字自动配色


@app.post("/api/tags/color")
def set_tag_color(body: TagColorBody, me: Who = Depends(who)):
    """给标签挑颜色，只记在 tag_colors.json 里，只读模式也能改；匿名看分享的人不能改。"""
    if not me.name:
        raise HTTPException(401, "请登录后修改标签颜色")
    name = body.tag.strip()[:24]
    if not name:
        raise HTTPException(400, "标签名不能为空")
    if body.color is None:
        tag_colors.pop(name, None)
    elif 0 <= body.color < 16:
        tag_colors[name] = body.color
    else:
        raise HTTPException(400, f"不支持该颜色：{body.color}")
    with contextlib.suppress(OSError):
        TAG_COLORS_FILE.write_text(json.dumps(tag_colors, ensure_ascii=False))
    return {"colors": all_tags(me)["colors"]}


class ModeBody(BaseModel):
    mode: str


@app.post("/api/tabs/{tid}/mode", dependencies=[Depends(full_only)])
async def set_mode(tid: str, body: ModeBody, me: Who = Depends(who)):
    """换网页对话用的权限模式；Claude 正在跑就当场切换，否则下次发话时生效。"""
    if body.mode not in MODES:
        raise HTTPException(400, f"不支持的模式：{body.mode}")
    tab = used_tab(tid, me)
    # 先让 CLI 切，切成功了再记下来：先记的话 CLI 一拒绝，页面上显示的、文件里存的就成了没切成功的模式，
    # 实际还按原来的模式跑，下次重新拉起 CLI 又会悄悄变过去
    if (d := tab.driver) and d.alive:
        try:
            await d.set_mode(run_mode(d.account, body.mode))   # GPT 号上选 auto 实际按 dontAsk 跑（见 run_mode）
        except Exception as e:
            raise HTTPException(500, f"切换失败，仍为 {tab.mode}：{e}")
    await remember_mode(tab, body.mode)
    return tab.brief()


@app.post("/api/tabs/{tid}/say", dependencies=[Depends(full_only)])
async def say(tid: str, body: Say, me: Who = Depends(who)):
    """往这个会话里发一句话；Claude 正忙就排在后面。回复会照常写进 .jsonl、推到页面上。
    staged=true 时，待发的话和这一句作为同一条消息里的几段文字一起发出（Claude 只回一次，记录里是几个气泡），交给 CLI 以后清空。
    只做马上能做完的检查就回复（前端「正在把这句话送到查看器」只代表浏览器到服务器这段路）：
    核对额度、拉起 CLI 都在后台，走到哪一步照常推送；被拦下就推一条 rejected（带着 nonce），前端把这句话退回、给重试。"""
    return await say_in(tid, body, me)


async def say_in(tid: str, body: Say, me: Who, lead: str = "", qun: bool = True) -> dict:
    """say 的本体。lead 是查看器替用户加在这句话前面的一段（插话分身的交接说明，见 handoff），在同一条消息里单独一段。
    qun：是用户在这个页面上说的话（群聊会话里要进群、按 @ 交给谁）；群聊里转交给被 @ 的成员时是 False，不再进一次群。"""
    marks = [("say", time.time())]   # 这一轮各步的时刻（见 chat.Driver.lap_mark），交话时交给驱动
    queued = [x["text"] for x in staged.get(tid, [])] if body.staged else []
    if not body.text.strip() and not body.images and not body.files and not queued:
        raise HTTPException(400, "请输入内容")
    tab = used_tab(tid, me)
    stops = tab.stops   # 这句话是按打断之前还是之后发的（见 hand_over）
    if body.files:   # 文件的说明接在这句话后面，记录里、气泡里都看得到传了什么、放在哪
        note = await asyncio.to_thread(upload_note, tab, body.files)
        body.text = f"{body.text.rstrip()}\n\n{note}" if body.text.strip() else note
    errs: list[str] = []   # 群聊里 @ 的别的成员没交过去的原因，回复里带给前端
    if qun and groupchat.root_of(tab.sid):
        if (out := await qun_route(tab, body, me, bool(lead), errs)) is not None:
            return out
    async with tab.say_lock:
        await asyncio.to_thread(prepare_speak, tab, me)
        marks.append(("prepared", time.time()))
        notes, note, upto = [], "", 0.0
        if not (tab.driver and tab.driver.running) and not tab.prep:   # 回复里就带上「查看器在核对额度」，不空着一拍
            # 新的一轮（正在跑时插的话并进这一轮，不算）：是子会话的话，用户自己开的这一轮停下不叫醒父会话；
            # 是父会话的话，攒着等它下一轮的汇报（用户自己在分身里说话引起的）拼成一段放在这句话前面，
            # 同一条消息里单独一段（session 按段认出汇报，画成一行小字）（同桌面版，subsessions.user_drove）
            if subsessions.parent_of(tab.sid):
                # 交代的第一句还没开工（被提交前的钩子扔掉了，用户「放回输入框」重发这类）：这一轮就是它的第一轮，照常叫醒父会话、
                # --now 照样管用（不然重发的那句会被当成用户自己说话，汇报一直扣着）；查看器不再替它重发那句
                if await asyncio.to_thread(subsessions.is_opening, tab.sid):
                    unwatch_say(tab.sid, "brief")
                else:
                    await asyncio.to_thread(subsessions.user_drove, tab.sid)
            if notes := await asyncio.to_thread(subsessions.quiet_due, tab.sid):
                upto = time.time()
                note = await asyncio.to_thread(subsessions.compose, notes)
            tab.prep = {"kind": "checking", "step": "quota", "t0": time.monotonic()}
        asyncio.create_task(speak_later(tab, me, body.text, body.images, [note] * bool(note) + [lead] * bool(lead) + queued,
                                        body.nonce, marks, bool(queued), (notes, upto), stops))
    return {**tab.brief(), "qunErr": errs} if errs else tab.brief()


async def qun_route(tab: Tab, body: Say, me: Who, plain: bool, errs: list[str]) -> dict | None:
    """群聊会话里用户在 tab 的页面上说了一句（groupchat.py）：这句话进群，所有成员都看得到；
    话里有 @号码（行首或空格后面的）就只交给被 @ 的成员（正在干活的算插话），当前页面的会话不叫醒，没有就照常交给当前页面的会话。
    交给别的成员走它们各自的 say_in（核对额度、记账、拉起 CLI 都照常）。当前页面的会话也要交就返回 None，由 say_in 接着照常发；
    不交就返回快照，带 qunHere 假（前端撤掉发送中的气泡，这句话照群里的气泡画）。plain：插话分身那句，只交给本体，不看 @。"""
    try:
        targets = [] if plain else await asyncio.to_thread(groupchat.parse_at, tab.sid, body.text)
    except groupchat.Bad as e:
        raise HTTPException(400, str(e)) from None
    to = targets or [tab.sid]
    await asyncio.to_thread(groupchat.post_user, tab.sid, body.text, to, len(body.images or []))
    for sid in to:
        if sid == tab.sid:
            continue
        other = next((t for t in list(tabs.values()) if t.sid == sid), None)
        try:
            if not other:
                path = await asyncio.to_thread(calls.find, sid)
                if not path:
                    raise HTTPException(404, "会话记录找不到了")
                other = await open_tab_async(path, False)
            await say_in(other.id, Say(text=body.text, images=body.images), me, qun=False)
        except HTTPException as e:   # 话已经进群了，别的成员照常收到；没交过去的这个写明原因
            errs.append(f"@{groupchat.num_of(sid)} 没交过去：{e.detail}")
    if tab.sid in to:
        return None
    return {**tab.brief(), "qunHere": False, **({"qunErr": errs} if errs else {})}


rejected_n = itertools.count(1)


async def speak_later(tab: Tab, me: Who, text: str, images: list[dict] | None, extra: list[str], nonce: str | None,
                      marks: list | None = None, with_staged: bool = False, notes: tuple[list[str], float] = ([], 0.0),
                      stops: int | None = None):
    """say 的后台那一半：交给 CLI；发不出去就记成退回（tab.rejected），推给前端。stops 见 hand_over。
    with_staged：extra 里带着待发的话，交出去了才清空，退回时还留着（extra 里也可能只是插话分身的交接说明）。
    notes：extra 里捎上的攒着的汇报（哪几个子会话、拼的时刻），交出去了才清掉，退回时留着等下一轮。"""
    marks = marks if marks is not None else []
    try:
        await hand_over(tab, me, text, images, extra, marks, stops=stops)
        tab.unsent = nonce
        if with_staged:
            staged.pop(tab.id, None)
            save_staged()
        if notes[0]:
            await asyncio.to_thread(subsessions.reported, notes[0], tab.sid, notes[1])
            report_seen(notes[0], notes[1])
    except Exception as e:
        why = e.detail if isinstance(e, HTTPException) else f"{type(e).__name__}: {e}"
        if not isinstance(e, HTTPException):
            print(f"会话 {tab.sid} 交话给 Claude Code 时出错：{why}\n{traceback.format_exc()}", flush=True)
        tab.rejected = {"nonce": nonce, "why": why, "n": next(rejected_n)}
        record_lap_marks(tab.sid, tab.account, marks, "rejected")
    finally:
        if tab.prep and not tab.speak_lock.locked():
            tab.prep = None


def prepare_speak(tab: Tab, me: Who):
    """发话前马上能做完的：从没选过号的会话按发话的人的设置当场定一次号（auto 挑的是此刻最宽裕的），记下来以后就固定用它；
    查能不能用限量号。不行就抛 HTTPException。
    要算余额（账本里逐个会话 stat 记录文件，配了 run_as 的实例是跨用户调用），所以在线程里调（tab.say_lock 管先后）：
    在事件循环里调时，卡顿记录里有二十几次卡在这条路上。"""
    if tab.id not in accounts and not (tab.driver and tab.driver.alive):
        account = default_account(me, users.paid_ok(me, tab.sid), "private" if isolation.for_sid(tab.sid) else None)[0]
        if not account:
            raise HTTPException(409, NO_ACCOUNT)
        remember_account(tab, account)
    check_paid(me, tab.sid, tab.account)   # 游客、无主会话不能用限量号发话


async def hand_over(tab: Tab, me: Who, text: str, images: list[dict] | None = None, extra: list[str] | None = None,
                    marks: list | None = None, switch: bool = True, stops: int | None = None):
    """预测拦截、记下这一轮用哪个号，再交给 CLI；一句一句来（speak_lock）。新的一轮在核对额度时 tab.prep 一直挂着，
    交给 CLI 以后驱动自己就算在干活了，中间不留「没在干活」的空当（不然前端会以为这一轮结束、撤掉发送中的气泡）。
    发不出去抛 HTTPException，说明是写给人看的。marks 是这一轮各步的时刻（chat.Driver.lap_mark），就地往后加，交话时交给驱动。
    switch=False：额度不够时不自动换号、直接拦下（传话：换号就是整段重写，见 relay）。
    stops：网页上用户发话时的 tab.stops。发话到交给 CLI 要走一阵（慢的十几秒），这期间按的打断 CLI 那边没东西可停，
    所以每一步都看一眼：按过了就不交，退回给前端。查看器替人发的话（汇报、传话、自动继续）没有 stops，不受打断影响。"""
    extra = extra or []
    marks = marks if marks is not None else []

    def mark(name):
        marks.append((name, time.time()))

    def go_on():
        if stops is not None and stops != tab.stops:
            raise HTTPException(409, STOPPED_TEXT)

    async with tab.speak_lock:
        mark("locked")
        go_on()
        fresh = not (tab.driver and tab.driver.running)   # 新的一轮；Claude 正在干活时插的话并进下一次请求，由钩子那边管（guard）
        if fresh:
            tab.prep = {"kind": "checking", "step": "quota", "t0": time.monotonic()}
        try:
            if fresh and (to := tab.next_account) and to != tab.account and not tab.manual_pick:
                # 冷了回来（缓存已经接不上、或者现在的号额度不够了）的第一轮：换成输入框上显示的那个号（next_pick 在后台挑好的，
                # 所见即所得：显示的就是发的，这里不再另挑）。它此刻用不了（付不起、独立环境不支持）就照旧用原来的号，原因写进日志。
                # 换过了，压缩后的那次重新挑号就不再做（compacts_seen 跟上），免得一轮换两次
                old = tab.account
                try:
                    await asyncio.to_thread(check_paid, me, tab.sid, to)   # 要算余额，不在事件循环里算（见 prepare_speak）
                    remember_account(tab, to)
                except HTTPException as e:
                    print(f"[冷了重新挑号] 会话 {tab.sid} 挑了 {to} 但用不了（{e.detail}），照旧用 {old}", flush=True)
                else:
                    if tab.driver and getattr(tab.driver, "entry_account", tab.driver.account) != to:
                        # 后台任务跟着旧号的 CLI 没了（见 bg_lost 上面的说明）：记在标签页上，交话时告诉 Claude（下面 connect 那里）
                        tab.lost_bg = getattr(tab, "lost_bg", []) + bg_lost(tab.driver)
                        tab.drop_driver(keep_wakes=True)
                    tab.compacts_seen = tab.session.compacts
                    print(f"[冷了重新挑号] 会话 {tab.sid}：{old} → {to}", flush=True)
            if fresh:
                tab.next_account = None   # 这一轮用哪个号已经定了，下次用哪个号等后台重新挑
            if fresh and (to := await asyncio.to_thread(compact_pick, tab, me)):
                # 压缩后的第一轮：换成重新挑出来的号（同自动切号：记下、收掉旧号的 CLI，用新号续接），页面提示一行。
                # 新号这个人此刻用不了（付不起、独立环境不支持）就照旧用原来的号，原因写进日志
                old = tab.account
                try:
                    await asyncio.to_thread(check_paid, me, tab.sid, to)   # 要算余额，不在事件循环里算（见 prepare_speak）
                    remember_account(tab, to)
                except HTTPException as e:
                    print(f"[压缩后重新挑号] 会话 {tab.sid} 挑了 {to} 但用不了（{e.detail}），照旧用 {old}", flush=True)
                else:
                    if tab.driver and getattr(tab.driver, "entry_account", tab.driver.account) != to:
                        # 后台任务跟着旧号的 CLI 没了（见 bg_lost 上面的说明）：记在标签页上，交话时告诉 Claude（下面 connect 那里）
                        tab.lost_bg = getattr(tab, "lost_bg", []) + bg_lost(tab.driver)
                        tab.drop_driver(keep_wakes=True)
                    tab.switched = {"from": old, "to": to, "n": next(switched_n), "t": time.time(), "kind": "compact"}
            if fresh:
                mark("compact_end")
                nbytes, payer = len((text + "".join(extra)).encode()), users.owner_of(tab.sid)
                mark("quota_start")
                why = await asyncio.to_thread(limit_block, tab.session.path, payer, tab.account,
                                              run_model(tab.account, tab.model), nbytes, len(images or []),
                                              tab.call_accounts())
                mark("quota_end")
                if why:
                    # 自动切号（发话的人没在设置里关掉、不是分身，见 may_switch）：换一个这次过得去的号接着发，CLI 用新号续接（同 set_account）；
                    # 页面上只提示一行（chat_state 的 switched）。一个都没有就照旧拦下
                    # paid_ok 要算余额，写在 lambda 里才在线程里算（直接当参数的话是在事件循环里先算好再交过去）
                    to = switch and may_switch(me, tab.sid) and await asyncio.to_thread(lambda: switch_target(
                        me, users.paid_ok(me, tab.sid), "private" if isolation.for_sid(tab.sid) else None,
                        tab.account, tab.session.path, payer, tab.model, nbytes, len(images or []), tab.call_accounts()))
                    if not to:
                        # 发话时被拦下、页面上显示的就是 why：日志里也写一行，事后才查得到是哪个会话、在哪个号上、因为什么
                        how = ("这次不自动切号" if not switch else "自动切号没开或者是分身" if not may_switch(me, tab.sid)
                               else "没有别的号过得去")
                        log_send_block(tab.sid, tab.account, f"{how}，退回给 {me.name or CALL}", why)
                        raise HTTPException(429, why)
                    # 等重置：原号快重置了、缓存撑得到那时，要换去的号额度又不急着用，就先不换（见 wait_reset），告诉用户要等多久
                    if until := await asyncio.to_thread(lambda: wait_reset(tab, me, users.paid_ok(me, tab.sid), to)):
                        log_send_block(tab.sid, tab.account, f"原号 {datetime.fromtimestamp(until):%H:%M} 重置、缓存撑得到那时，先等它，"
                                       f"不切到 {to}，退回给 {me.name or CALL}", why)
                        raise HTTPException(429, wait_text(until))
                    old = tab.account
                    remember_account(tab, to)
                    if tab.driver and getattr(tab.driver, "entry_account", tab.driver.account) != to:
                        # 后台任务跟着旧号的 CLI 没了（见 bg_lost 上面的说明）：记在标签页上，交话时告诉 Claude（下面 connect 那里）
                        tab.lost_bg = getattr(tab, "lost_bg", []) + bg_lost(tab.driver)
                        tab.drop_driver(keep_wakes=True)
                    tab.switched = {"from": old, "to": to, "n": next(switched_n), "t": time.time()}
                    # 挑号依据在 switch_target 打的上一行「[自动切号]」里；这一行补上是哪个会话、被拦下的原文
                    print(f"会话 {tab.sid} 发话时在 {old} 上被拦下，当场切到 {to}（{me.name or CALL} 发的话）：{why}", flush=True)
                    mark("switch_end")
                go_on()
                # 额度核过了，接下来记下记账起点（要抢调用记录的锁，最多等 5 秒）、交给 CLI：界面上换一句说，秒数从这里重新数
                tab.prep = {"kind": "checking", "step": "handing", "t0": time.monotonic()}
                if tab.driver:   # 核过了：之前拦下的放开（被拦下的 CLI 一次请求都发不出去，见 chat.Driver.block）
                    tab.driver.unblock()
                mark("handing_start")
                with contextlib.suppress(OSError, TimeoutError):   # 新的一轮：从这里起的调用记在这个号头上
                    await asyncio.to_thread(api_calls.start, tab.session.path, tab.account)
                mark("handing_end")
            go_on()
            if fresh and ctxedit.pending(tab.sid):
                # 上下文管理记下的隐藏在这一句交给 CLI 之前生效（ctxedit.py）：收掉连着的 CLI（它内存里还是改之前的上下文）、
                # 改会话记录、再照常续接，新 CLI 读进来的就是改过的。没改成就不发这句话，原因退回给用户，记下的隐藏留着
                await apply_ctx_edit(tab)
                go_on()   # 改记录要一会儿，这期间用户点了停止就不发（隐藏已经生效，下一句照常续接）
            drv = tab.connect()
            if lost := getattr(tab, "lost_bg", None):
                # 发话时换了号，挂着的后台任务跟着旧 CLI 没了：由钩子附进这一句的请求（chat.Driver._guard，只附一次），不然 Claude 会一直等结束通知。
                # 记在标签页上而不是局部变量：换完号这句话没交出去（被打断、核对没过），下一句照样带上
                drv.bg_lost = "（这条是自动附上的，用户看不到）" + subsessions.bg_lost_text(lost)
                tab.lost_bg = []
                print(f"会话 {tab.sid} 发话时换了号，{len(lost)} 个后台任务跟着旧 CLI 没了，附进这一句告诉 Claude", flush=True)
            drv.send(text, images, extra, marks)
            tab.unsent = None   # 网页发的话由 speak_later 接着记下编号，查看器替人发的话没有编号
            tab.manual_pick = False   # 用户点的号只管这一句，之后照规矩挑（next_pick）
        finally:
            if fresh:
                tab.prep = None


async def apply_ctx_edit(tab: Tab):
    """让记下的隐藏生效（hand_over 新的一轮、交给 CLI 之前）：收掉连着的 CLI，等它真的退出再改记录（免得它退出前又写一笔），
    下一句照常续接。改不成抛 HTTPException（说明写给用户看），这句话不发。"""
    d = tab.driver
    if d:
        task = d.task
        tab.drop_driver(keep_wakes=True)
        await asyncio.wait({task}, timeout=10)
    try:
        got = await asyncio.to_thread(ctxedit.apply, tab.sid, tab.session.path)
    except ctxedit.Refused as e:
        raise HTTPException(409, f"隐藏没有生效：{e}。这句话没有发出，可以撤销这次编辑后再发") from None
    except OSError as e:
        raise HTTPException(500, f"隐藏没有生效：改会话记录时出错（{e}）。这句话没有发出，可以撤销这次编辑后再发") from None
    if got:
        print(f"[上下文管理] 会话 {tab.sid} 发话前隐藏了 {got['n']} 条（约 {got['save']} token）", flush=True)


async def speak(tab: Tab, me: Who, text: str, images: list[dict] | None = None, extra: list[str] | None = None,
                switch: bool = True, watch: str | None = "other", ctx: dict | None = None):
    """以 me 的名义往会话里发一句话，等交给 CLI 再返回（额度恢复后自动继续走这里，它要当场知道发没发出去）。
    发不出去抛 HTTPException，说明是写给人看的。switch 见 hand_over。
    watch：交给 CLI 以后还要核对它真的进了记录（say_watch，见下面），是哪一种话（SAY_WHAT 的键）；ctx 是没送到时报回去要用的。
    重启后续上的提示另有一套（resume_one）、重发时不再记一遍，传 None"""
    marks = [("say", time.time())]   # 查看器替人发的话也记各步的时刻（见 say）
    try:
        async with tab.say_lock:
            await asyncio.to_thread(prepare_speak, tab, me)
            marks.append(("prepared", time.time()))
        await hand_over(tab, me, text, images, extra, marks, switch)
    except HTTPException:
        record_lap_marks(tab.sid, tab.account, marks, "rejected")
        raise
    if watch:
        watch_say(tab, text, watch, me.name, marks[0][1], {**(ctx or {}), "switch": switch})


# ---------- 查看器替人发的话确认送到了没有（say_watch） ----------
# 交给 CLI 不等于送到了：提交前的钩子（chat.Driver._guard）是 SDK 回调到查看器进程里的，查看器卡住 30 秒没回应，CLI 就把这句话扔掉，
# 不写进记录，只记一条系统提示（session.on_prompt_blocked）。用户自己发的话页面上有「消息未发送」那一行、能放回输入框重发；
# 查看器替人发的话（开分身、子会话的第一句，传话，汇报，传话的回话，群聊叫醒，切号续接、额度恢复后继续）以前交出去就算数，
# 被扔掉以后谁也不知道（比如分身的第一句被扔掉，父会话就一直等不到汇报）。
# 现在交出去时记下来，后台循环每 SAY_GAP 秒另开任务看一圈：进了记录（Session.landed）就算送到；被扔掉（Session.dropped），
# 或者交出去 SAY_LOST 秒还没进记录、CLI 又闲着，就隔一会儿（SAY_BACKOFF）照原样重发，一共最多发 SAY_TRIES 次；还不成就报回去（say_failed）。
# 重启后续上的提示另有一套（resume_one），不记在这里。记在数据目录里，查看器重启了接着看
SAY_FILE = DATA / "say_watch.json"
SAY_GAP = 3
SAY_LOST = 180
SAY_TRIES = 3
SAY_BACKOFF = (20, 60)   # 第一次、第二次重发前各等多久：被扔掉多半是查看器正卡着，马上重发还是会被扔
SAY_WHAT = {"brief": "第一句话（开分身、子会话时交代的事）", "relay": "传话", "report": "汇报", "reply": "传话的回话",
            "qun": "群聊里叫醒父会话的话", "other": "替人发的提示"}
try:
    say_watch: dict[str, dict] = json.loads(SAY_FILE.read_text())
except FileNotFoundError:
    say_watch = {}
except (OSError, ValueError) as e:
    print(f"读不了要核对送到没有的话（{SAY_FILE.name}），之前记下的这次不核对：{e}", flush=True)
    say_watch = {}


def save_say_watch():
    diskq.rewrite(SAY_FILE, json.dumps(say_watch, ensure_ascii=False))   # 写盘线程写；写不进去由它打日志、过一会儿再试


def watch_say(tab: Tab, text: str, what: str, by: str | None, at: float, ctx: dict):
    """记下一句交给了 CLI、还要确认进了记录的话（见上面）。at 是交话之前的时刻，记录里进来的时刻和它比。"""
    say_watch[f"{tab.sid}:{time.time_ns()}"] = {"sid": tab.sid, "text": text, "what": what, "by": by, "at": at,
                                                "tries": 1, "ctx": ctx}
    save_say_watch()


def unwatch_say(sid: str, what: str):
    """不用再替它核对、重发了（用户自己在页面上接着发了话，见 say_in）。"""
    if gone := [k for k, r in say_watch.items() if r["sid"] == sid and r["what"] == what]:
        for k in gone:
            say_watch.pop(k, None)
        save_say_watch()


def said_in(tab: Tab, text: str, at: float) -> bool:
    """at 以后这句话进了记录没有（Session.landed，按原话认）。"""
    t = stamp(tab.session.landed.get(text.strip()))   # 记的时候去掉了首尾空白（Session.note_landed）
    return t is not None and t >= at - 1


def say_fate(tab: Tab, rec: dict, now: float) -> tuple[str, str]:
    """这句话现在怎么样了：('landed', '') 进了记录；('dropped' 或 'lost', 原因) 要重发；('', '') 还说不准，接着等。"""
    if said_in(tab, rec["text"], rec["at"]):
        return "landed", ""
    for ts, prompt, why in reversed(tab.session.dropped):
        if (stamp(ts) or 0) < rec["at"] - 1:
            break
        if prompt is None or prompt.strip() == rec["text"].strip():   # 分身的第一句是拉起 CLI 时直接交的，不排队，认不出原话，按时刻认
            return "dropped", f"被提交前的钩子扔掉了（{why}）"
    d = tab.driver
    if now - rec["at"] > SAY_LOST and not ((d and d.running) or tab.prep or tab.speak_lock.locked()):
        return "lost", f"交给 Claude Code {SAY_LOST // 60} 分钟了还没进会话记录"
    return "", ""


async def say_confirm(tab: Tab, text: str, at: float, limit: float) -> bool:
    """最多等 limit 秒，看交出去的这句进没进记录（传话要当场回话，见 relay）。"""
    end = time.monotonic() + limit
    while True:
        await asyncio.to_thread(tab.session.poll)
        if said_in(tab, text, at):
            return True
        if time.monotonic() + 0.5 > end:
            return False
        await asyncio.sleep(0.5)


async def say_tick():
    """后台循环每 SAY_GAP 秒另开一个任务跑一圈（上一圈没完不开新的）：记下的每一句看一遍，见上面。"""
    dirty = False
    for key, rec in list(say_watch.items()):
        try:
            dirty |= await say_one(key, rec)
        except Exception as e:
            print(f"核对替人发的话送到没有时出错（会话 {rec.get('sid')}）：{type(e).__name__}: {e}\n{traceback.format_exc()}", flush=True)
    if dirty:
        save_say_watch()


async def say_one(key: str, rec: dict) -> bool:
    """看一句（say_tick 的一份）。改了 say_watch 返回 True（要存）。"""
    now, sid = time.time(), rec["sid"]
    if now < rec.get("next", 0):
        return False
    name = SAY_WHAT.get(rec["what"], SAY_WHAT["other"])
    tab = next((t for t in list(tabs.values()) if t.sid == sid), None)
    if not tab:
        path = await asyncio.to_thread(calls.find, sid)
        if not path:
            say_watch.pop(key, None)
            await say_failed(rec, "会话记录找不到了")
            return True
        tab = await open_tab_async(path, False)
    await asyncio.to_thread(tab.session.poll)
    fate, why = say_fate(tab, rec, now)
    if fate == "landed":
        say_watch.pop(key, None)
        if rec["what"] == "brief":
            await asyncio.to_thread(subsessions.opened, sid)
        elif rec["what"] == "relay" and (rid := (rec.get("ctx") or {}).get("rid")):
            await asyncio.to_thread(subsessions.relay_landed, rid)
        if rec["tries"] > 1:
            print(f"会话 {sid} 的{name}重发以后送到了（一共发了 {rec['tries']} 次）", flush=True)
        return True
    if rec.get("retry"):
        return await say_again(key, rec, tab, name)
    if not fate:
        return False
    if rec["tries"] >= SAY_TRIES:
        say_watch.pop(key, None)
        await say_failed(rec, why)
        return True
    wait = SAY_BACKOFF[min(rec["tries"], len(SAY_BACKOFF)) - 1]
    print(f"会话 {sid} 的{name}{why}，{wait} 秒后重发", flush=True)
    rec.update(retry=True, next=now + wait, why=why)
    return True


async def say_again(key: str, rec: dict, tab: Tab, name: str) -> bool:
    """到点重发（say_one 的一份）：以原来发话的人的名义，照原样再交一次。"""
    by = rec.get("by")
    me = Who(by, by in users.ADMINS) if users.MULTI else users.MASTER
    at = time.time()
    try:
        if users.MULTI and not by:
            raise HTTPException(403, "这个会话没有主人，替不了谁发话")
        await speak(tab, me, rec["text"], switch=bool(rec["ctx"].get("switch", True)), watch=None)
    except HTTPException as e:
        rec["tries"] += 1
        rec["why"] = f"重发时发不出去：{e.detail}"
        if rec["tries"] >= SAY_TRIES:
            say_watch.pop(key, None)
            await say_failed(rec, rec["why"])
        else:
            rec["next"] = time.time() + SAY_BACKOFF[-1]
        return True
    rec.update(at=at, tries=rec["tries"] + 1, retry=False, next=0)
    print(f"会话 {tab.sid} 的{name}重发了（第 {rec['tries']} 次）", flush=True)
    return True


async def say_failed(rec: dict, why: str):
    """重发了还是没送到：报回去，不许悄悄没了。分身、子会话的第一句，传给自己的分身、子会话的话：当成它出错停下，报回父会话；
    传给别的会话的话：当成它的回话（写明没送到）转回传话的会话；汇报、传话的回话：重新记成待报，sub_tick 下一次再发（宁可重复不丢）；
    群聊叫醒：放回去过一会儿再叫；别的提示（切号续接、额度恢复后继续）：是分身、子会话的话它就停在这里了，也报回父会话。"""
    what, sid, ctx = rec["what"], rec["sid"], rec.get("ctx") or {}
    tell = f"{why}，一共发了 {rec['tries']} 次都没收下"
    print(f"会话 {sid} 的{SAY_WHAT.get(what, SAY_WHAT['other'])}没送到：{tell}", flush=True)
    if what == "brief":
        kind = subsessions.KINDS[bool(ctx.get("fork"))]
        await asyncio.to_thread(subsessions.turn_ended, sid, {
            "text": f"{kind}没开工：交代给它的第一句话没送到（{tell}）。要做就重新开一个，或者打开它把那句话重发", "error": True})
    elif what == "relay":
        note = f"传过去的话没送到（{tell}），对方没收到，要传就再传一次"
        if rid := ctx.get("rid"):
            await asyncio.to_thread(subsessions.relay_undelivered, rid, note)
        else:
            await asyncio.to_thread(subsessions.turn_ended, sid, {"text": note, "error": True})
    elif what == "report":
        await asyncio.to_thread(subsessions.unreport, ctx.get("kids") or [])
    elif what == "reply":
        await asyncio.to_thread(subsessions.unreply, ctx.get("rids") or [])
    elif what == "qun":
        await asyncio.to_thread(groupchat.wake_back, sid, ctx.get("since", 0.0))
    elif subsessions.parent_of(sid):
        await asyncio.to_thread(subsessions.turn_ended, sid, {
            "text": f"查看器替它发的接着干的提示没送到（{tell}），它停在这里了", "error": True})


# 额度恢复后自动继续（按会话开关，默认关）：网页对话因为额度停下（CLI 自己报到达限额，或者查看器的
# 预测拦截仿照官方写的那一行），到了额度恢复的时刻，替打开开关的人发一句「继续」。花的是会话归属用户的额度，和自己发话一样记账，
# 所以由用户自己打开。标签编号 → {by 谁打开的（替谁发话）, path 会话文件, due 打算什么时候发（停下以后才定）, why 到点了还发不出去的原因,
# done 已经接过的那一行到达限额的时间（同一行不接第二次）, sent 上次自动发话的时刻}。在这里面就是开着；开关是用户的选择，存成小文件
AUTO_GO_FILE = DATA / "auto_continue.json"
try:
    auto_go: dict[str, dict] = json.loads(AUTO_GO_FILE.read_text())
except (OSError, ValueError):
    auto_go = {}
AUTO_GO_TEXT = "继续（额度恢复了。这句是查看器按「额度恢复后自动继续」开关替用户自动发的）"
AUTO_GO_GAP = 30          # 后台循环隔多久看一次
AUTO_GO_SLACK = 60        # 恢复时刻过了这么久再发：免得两边钟差一点、上游还没切到新窗口
# 两次自动发话至少隔这么久：读数不准、刚恢复又马上停下时，不至于一停就发、空耗额度
AUTO_GO_MIN_GAP = 1800
# 原文里写着到了限额的报错：上游报的已经由 session 记上 limit，这个留给别的写法（比如 GPT 号被网络闸门拦下时 CLI 记的「… limit reached ∙ resets …」）
LIMIT_TEXT = re.compile(r"hit your .*limit|limit reached", re.I)


def save_auto_go():
    AUTO_GO_FILE.write_text(json.dumps(auto_go, ensure_ascii=False))


def limit_stop(tab: Tab) -> dict | None:
    """这个会话的网页对话是不是因为额度停着：是就返回到达限额的那一条（text、ts），不是返回 None。
    从末尾往前找第一条算数的：之后又有人说话、Claude 又回了、后台任务又来了通知，就是已经接着动过了。"""
    d = tab.driver
    if d and d.running:
        return None
    for it in reversed(tab.session.items):
        k = it.get("kind")
        if k == "limit" or (k == "error" and (it.get("limit") or LIMIT_TEXT.search(it.get("text") or ""))):
            return it
        if k in ("user", "command", "text", "tool", "result", "task", "subreport", "relay", "error"):
            return None
    return None


def resets_of(tab: Tab, line: dict) -> float | None:
    """那一行到达限额说的恢复时刻（time.time）。按那一行写下的时刻推是哪一天（session.resets_at，认括号里的时区）；
    没写的就看这个号的额度读数：写的是本周的、或者这个号只有本周额度，看本周的窗口；上游只说拒了、没说是哪个窗口的
    （「Request rejected (429)」），看读数里已经用满的窗口（都满了取晚的那个），都没满就看 5 小时的。都不知道是 None。"""
    text, ts = line.get("text") or "", stamp(line.get("ts")) or time.time()
    if t := resets_at(text, ts):
        return t
    snap = quota(limit=0)["accounts"].get(tab.account) or {}
    if "week" in text.lower() or tab.account in WEEK_ONLY:
        keys = ["seven_day"]
    else:
        keys = [k for k in ("five_hour", "seven_day")
                if ((snap.get(k) or {}).get("used_percentage") or 0) >= ((snap.get(k) or {}).get("cap") or 100)] or ["five_hour"]
    due = [w["resets_at"] for k in keys if (w := snap.get(k) or {}).get("resets_at") and w["resets_at"] > ts]
    return max(due) if due else None


def plan_auto_go(tab: Tab, rec: dict) -> bool:
    """看这个开着开关的会话现在是不是因为额度停着、该几点发，记进 rec；变了返回 True（要存）。"""
    old = dict(rec)
    line = limit_stop(tab)
    if not line or line.get("ts") == rec.get("done"):
        rec.update(due=None, why="")
    elif rec.get("due") is None or rec.get("line") != line.get("ts"):
        due = resets_of(tab, line)
        rec.update(line=line.get("ts"), why="" if due else "认不出额度什么时候恢复，查到这个号的额度读数以后再定")
        rec["due"] = max(due, (rec.get("sent") or 0) + AUTO_GO_MIN_GAP) if due else None
    return rec != old


def auto_go_state(tab: Tab) -> dict | None:
    """给前端：开关开没开、是不是因为额度停着、打算几点发、到点了为什么还没发。都不沾边就是 None（不显示那一行）。"""
    rec, line = auto_go.get(tab.id) or {}, limit_stop(tab)
    if not rec and not line:
        return None
    # 停着的这一行已经替人发过「继续」（记录里还没出现那句话，或者 CLI 没起来、错误另有一行写着）：写明几点发的
    sent = rec.get("sent") if line and line.get("ts") == rec.get("done") else None
    return {"on": bool(rec), "stop": bool(line), "due": rec.get("due"), "why": rec.get("why") or "", "sent": sent}


async def auto_go_tick():
    """后台循环每 AUTO_GO_GAP 秒调一次：开着开关的会话停在到达限额上，到了恢复时刻就替打开开关的人发一句「继续」。
    没人看的会话标签可能已经释放了，到点时按存下的路径重新打开；发不出去（还被拦着、余额不够……）把原因写在那一行上，过一会儿再试。"""
    now, dirty = time.time(), False
    for tid, rec in list(auto_go.items()):
        tab = tabs.get(tid)
        # 归档的会话不替人发话（开关照旧记着，取消归档以后接着管）：没人看得到它，不能在背后接着花额度
        if users.is_archived(tab.sid if tab else users.sid_of(rec["path"])):
            continue
        if tab is None:
            if not rec.get("due") or now < rec["due"] + AUTO_GO_SLACK:
                continue
            try:
                tab = await asyncio.to_thread(open_tab, isolation.session_path(users.sid_of(rec["path"])) or hostfs.Path(rec["path"]))
            except Exception as e:
                why = f"到点了，但打不开这个会话：{type(e).__name__}: {e}"
                dirty |= rec.get("why") != why
                rec["why"] = why
                continue
        await asyncio.to_thread(tab.session.poll)
        dirty |= plan_auto_go(tab, rec)
        if not rec.get("due") or now < rec["due"] + AUTO_GO_SLACK:
            continue
        me = Who(rec.get("by")) if users.MULTI else users.MASTER
        try:
            if why := users.use_why(me, tab.sid) or (not users.can_see(me, tab.sid) and users.hidden_why(me)):
                raise HTTPException(403, why)
            await speak(tab, me, AUTO_GO_TEXT)
        except HTTPException as e:
            why = f"到点了，但还发不出去，过一会儿再试：{e.detail}"
            dirty |= rec.get("why") != why
            rec["why"] = why
            continue
        except Exception as e:   # 拉不起 CLI 之类：同样写在那一行上，下一次接着试
            rec["why"] = f"到点了，但发的时候出错，过一会儿再试：{type(e).__name__}: {e}"
            print(f"会话 {tab.sid} 额度恢复后自动继续出错：{rec['why']}\n{traceback.format_exc()}", flush=True)
            dirty = True
            continue
        print(f"会话 {tab.sid} 额度恢复了，替 {rec.get('by') or CALL} 自动发了一句继续（{tab.account}）", flush=True)
        rec.update(due=None, why="", done=rec.get("line"), sent=now)
        dirty = True
    if dirty:
        try:
            save_auto_go()
        except OSError as e:
            print(f"「额度恢复后自动继续」的状态没存下来：{e}", flush=True)


class AutoGoBody(BaseModel):
    on: bool


@app.post("/api/tabs/{tid}/autogo", dependencies=[Depends(full_only)])
def set_auto_go(tid: str, body: AutoGoBody, me: Who = Depends(who)):
    """开关「额度恢复后自动继续」。打开时记下是谁开的：到点替他发话，和他自己发话一样要过限量号、预测拦截那几道关。"""
    tab = used_tab(tid, me)
    if body.on and users.MULTI and not me.name:
        raise HTTPException(401, "请登录后开启：额度恢复后将以您的名义发送消息")
    old = auto_go.get(tab.id)
    if body.on:
        rec = auto_go[tab.id] = {**(old or {}), "by": me.name, "path": str(tab.session.path)}
        plan_auto_go(tab, rec)
    else:
        auto_go.pop(tab.id, None)
    try:
        save_auto_go()
    except OSError as e:   # 没存下来：撤回去，免得页面上显示开着、重启后却没了
        if old is None:
            auto_go.pop(tab.id, None)
        else:
            auto_go[tab.id] = old
        raise HTTPException(500, f"设置保存失败，未作更改：{e}")
    return tab.brief()


# 重启后自动续上：网页对话的 CLI 是实例的子进程，实例一重启，正在干的一轮、挂着的后台任务、
# 约好的叫醒全没了，无人值守的会话就此停住，只能一个个手动发话续上。
# 后台循环一直记着哪些会话在干活（变了才写文件），起来以后发一条只给 AI 看的提示叫醒它（
# 以前是以会话主人的名义发一句「继续（刚才连接断了一下……）」，页面上是一个绿色气泡）。提示包在 <viewer-restart> 里，
# session.on_user_text 认出来记成 restart 条目，页面上不显示、只当一轮的分界；对 AI 直说刚刚重启了，接不接、查不查后台由它自己判断。
# 不等退出时才记：systemd 停服务时 CLI 和查看器同时收到信号，等查看器收尾时驱动多半已经看到 CLI 没了，记下来的就不准了；
# 一直记着的，被 kill -9、内存不够被杀也照样接得上。
# 文件里是会话编号 → {path 会话文件, at 什么时候发（time.time，0 是起来就发；被额度拦下的改成额度恢复的时刻）,
# kind turn 在干活或挂着后台任务 / wake 约了叫醒}。
# 起来以后读进 resume_todo，提示进了会话记录或者不用发了就删掉；还没续上又重启的，照旧留在文件里
RESUME_FILE = DATA / "resume_after_restart.json"
try:
    resume_todo: dict[str, dict] = json.loads(RESUME_FILE.read_text())
except FileNotFoundError:
    resume_todo = {}
except (OSError, ValueError) as e:
    print(f"读不了要续上的会话（{RESUME_FILE.name}），这次不自动续：{e}", flush=True)
    resume_todo = {}
STARTED = time.time()      # 这个实例起来的时刻：记录里在这之后又有动静，就是有人接着管了
resume_why: dict[str, str] = {}   # 会话编号 → 上次没发出去的原因（变了才打日志）
resume_sent: dict[str, float] = {}   # 会话编号 → 这次起来以后发出续上提示的时刻（只在内存里：重启了就重新发）
resume_last = ""           # 上次写进文件的内容
RESUME_TAG = "viewer-restart"   # 和 session.RESTART_TAG 一致
RESUME_TEXT = {k: f"<{RESUME_TAG}>{v}</{RESUME_TAG}>" for k, v in {
    "turn": "查看器刚刚重启了一下（这条是查看器自动发给你的，用户看不到）。如果你手上的工作被打断了，就接着做；"
            "如果没有打断什么，忽略这条就好；在后台运行的命令或任务可能被中断了，有的话检查一下。"
            "重启那一刻正在跑的工具调用会显示成被用户拒绝（The user doesn't want to take this action right now…），"
            "那是重启掐断的，不是用户拒绝，该重做就重做。",
    "wake": "查看器刚才重启过（这条是查看器自动发给你的，用户看不到），你约好的叫醒随之没了，现在到了约好的时间，照原来的打算接着做；"
            "在后台运行的命令或任务可能被中断了，有的话检查一下；后面还要等的话重新约。",
}.items()}
RESUME_SETTLE = 15         # 起来以后先等这么久再发：网络闸门、ssh 门卫、后台循环都就绪
RESUME_GAP = 60            # 发不出去（被拦着、拉不起 CLI）隔多久再试
RESUME_GIVE_UP = 3600      # 停了这么久还没续上就不管了：停太久再自动接着干，用户反而会意外
NOT_LANDED = "交出去了，但没进记录、CLI 也没了（多半没起来）"
DROPPED = "被提交前的钩子扔掉了（查看器那会儿太卡、30 秒没回应），CLI 没收下"
PERCENT = re.compile(r"\d+(?:\.\d+)?%")


def note_working():
    """后台循环每圈调：现在在干活的网页对话（正在跑一轮、挂着后台任务、约了叫醒）连同还没续上的，变了就写进文件。
    被预测拦截拦着的不算：那是额度不够故意停的，额度停着的归「额度恢复后自动继续」管。"""
    global resume_last
    out = dict(resume_todo)
    for tab in list(tabs.values()):
        d = tab.driver
        if not (d and d.alive) or d.blocked:
            continue
        if d.running or (d.tasks and d.waiting_bg()):
            out[tab.sid] = {"path": str(tab.session.path), "at": 0, "kind": "turn"}
        elif wake := d.next_wake():
            out[tab.sid] = {"path": str(tab.session.path), "at": round(wake), "kind": "wake"}
    text = json.dumps(out, ensure_ascii=False, sort_keys=True)
    if text != resume_last:
        diskq.rewrite(RESUME_FILE, text)   # 写盘线程写；写不进去由它打日志、过一会儿再试，所以这里照样记下已交出
        resume_last = text


def touched_since(tab: Tab, t: float) -> bool:
    """t 以后这个会话又动过没有：有人说了话、Claude 又回了、后台任务又来了通知、子会话的汇报或传话发进来了，就是已经有人接着管了，不替人发。"""
    for it in reversed(tab.session.items):
        ts = stamp(it.get("ts"))
        if ts is None:
            continue
        if ts <= t:
            return False
        if it.get("kind") in ("user", "command", "text", "tool", "result", "task", "subreport", "relay"):
            return True
    return False


def landed(tab: Tab, t: float) -> bool:
    """t 以后发的续上提示已经进了会话记录（CLI 收下了）。"""
    return any(it.get("kind") == "restart" and (stamp(it.get("ts")) or 0) > t for it in tab.session.items[-200:])


RESUME_PARALLEL = 4   # 一圈里同时续上几个会话：一个要拉起 CLI、核对余额，十来秒；一个个来的话十几个会话要好几分钟


async def resume_round():
    """后台循环每 RESUME_GAP 秒另开一个任务跑一圈（起来 RESUME_SETTLE 秒以后才开始，上一圈没完不开新的）：
    把上次停下时还在干活的会话续上，最多 RESUME_PARALLEL 个同时发；约了叫醒的到点才发；发不出去的下一圈再试，起来太久还没续上的就不管了。
    交给 CLI 不等于续上了：CLI 可能在后台起不来（比如挂载没响应），所以发出去以后先留着，提示进了记录才算数，没进记录、CLI 也没了就再发。
    被额度拦下的改约到额度恢复的时刻再发，放弃的期限也从那时算起。"""
    now, t_all = time.time(), time.monotonic()
    gate_ = asyncio.Semaphore(RESUME_PARALLEL)

    async def one(sid, rec):
        async with gate_:
            try:
                await resume_one(sid, rec, now)
            except Exception as e:
                print(f"重启后自动续上 {sid} 出错：{type(e).__name__}: {e}\n{traceback.format_exc()}", flush=True)

    todo = list(resume_todo.items())
    await asyncio.gather(*(one(sid, rec) for sid, rec in todo))
    if (total := time.monotonic() - t_all) > WATCH_SLOW_SECS:
        print(f"重启后续上一圈花了 {total:.1f} 秒（{len(todo)} 个会话，推送不受影响）", flush=True)


async def resume_one(sid: str, rec: dict, now: float):
    """续上一个会话（resume_round 的一份）。名单里拿掉用 pop(sid, None)：几个会话同时在跑，不靠先后。"""
    if now < rec.get("at", 0):
        return
    if now - max(rec.get("at", 0), STARTED) > RESUME_GIVE_UP or users.is_archived(sid):
        print(f"会话 {sid} 没有自动续上：{'已归档' if users.is_archived(sid) else resume_why.get(sid) or '停得太久'}", flush=True)
        resume_todo.pop(sid, None)
        if not users.is_archived(sid) and subsessions.parent_of(sid):
            # 分身、子会话就此停住：当成它出错停下报回父会话，不然父会话一直以为它还在干
            subsessions.turn_ended(sid, {"text": f"查看器重启以后没能让它接着干（{resume_why.get(sid) or '一直没续上'}），"
                                                 "它停在被打断的地方了", "error": True})
        return
    owner = users.owner_of(sid)
    sent = resume_sent.get(sid)
    tab = None
    try:
        tab = await asyncio.to_thread(open_tab, isolation.session_path(sid) or hostfs.Path(rec["path"]))
        await asyncio.to_thread(tab.session.poll)
        if sent and landed(tab, STARTED):
            print(f"会话 {sid} 自动续上了，提示已经进了记录", flush=True)
            resume_todo.pop(sid, None)
            return
        # 续上提示被提交前的钩子扔掉了（刚起来时查看器最卡，30 秒没回应钩子）：CLI 还活着、闲着，再等也进不了记录，要再发一次。
        # 以前这里只要 CLI 活着就一律等下一圈，等过 RESUME_GIVE_UP 就放弃了（有的子会话就这样一直停住）
        dropped = bool(sent) and any((stamp(ts) or 0) > sent - 1 for ts, _, _ in tab.session.dropped)
        if tab.driver and tab.driver.alive and (not dropped or tab.driver.running):
            if not sent:   # 起来以后有人连上了，归他管
                resume_todo.pop(sid, None)
            return         # 是这边发的，CLI 还在起：下一圈再看
        # 已经有人接着管了（起来以后有人说了话、Claude 又动了），或者是额度停着（归额度恢复后自动继续管），不替人发
        if touched_since(tab, STARTED) or limit_stop(tab):
            resume_todo.pop(sid, None)
            return
        if sent and tab.driver and tab.driver.stuck:   # 挂载没响应：再拉起也是卡住、进程还收不掉，页面上已经说了原因
            print(f"会话 {sid} 没有自动续上：{tab.driver.error}", flush=True)
            resume_todo.pop(sid, None)
            return
        if sent and resume_why.get(sid) != (miss := DROPPED if dropped else NOT_LANDED):
            print(f"会话 {sid} 的续上提示{miss}，再发一次", flush=True)
            resume_why[sid] = miss
        if users.MULTI and not owner:   # 无主会话没有人可以替他说话
            resume_todo.pop(sid, None)
            return
        me = Who(owner, owner in users.ADMINS) if users.MULTI else users.MASTER
        if why := users.use_why(me, sid):
            raise HTTPException(403, why)
        await speak(tab, me, RESUME_TEXT["wake" if rec.get("kind") == "wake" else "turn"], watch=None)   # 自己核对进没进记录（见上面）
    except Exception as e:
        why = e.detail if isinstance(e, HTTPException) else f"{type(e).__name__}: {e}"
        # 拦截原因里的「此刻只能用百分之几」每分钟都在变，比较时去掉，同一种原因只打一次日志
        if PERCENT.sub("", why) != PERCENT.sub("", resume_why.get(sid, "")):
            print(f"会话 {sid} 自动续上还发不出去，过一会儿再试：{why}", flush=True)
        resume_why[sid] = why
        if tab and (t := resets_at(why, now)) and t > now:
            rec["at"] = round(t + AUTO_GO_SLACK)   # 额度用完了：等恢复了再发
        return
    print(f"会话 {sid} 上次停下时还在干活，替 {owner or CALL} 发了续上提示（{tab.account}）", flush=True)
    resume_sent[sid] = now


# 额度用完后切号接着干（照着重启后自动续上写）：Claude 干到一半，当前的号被预测拦截拦下（钩子、请求刚发出那两层），
# 或者预测没拦住、上游自己报了限额（chat.Driver._upstream_limit 同样记成拦下），
# 等这一轮停下，按自动挑号的排法换一个过得去的号，替会话主人发一句提示让 Claude 接着做。包在同一个标签里（session.RESTART_TAG），
# 记录里是 restart 条目，页面上不显示，和续上提示一样把前后分成两轮。说明 AI 看得到，所以不提查看器、号和换号（同 limit_block）
SWITCH_TEXT = (f"<{RESUME_TAG}>刚才因为用量到了上限被停下，现在可以接着用了（这条是自动发给你的，用户看不到）。"
               "如果你手上的工作被打断了，就接着做；如果没有打断什么，忽略这条就好。"
               "被停下那一刻正在跑的工具调用会显示成被用户拒绝（The user doesn't want to take this action right now…），"
               f"那不是用户拒绝，该重做就重做。</{RESUME_TAG}>")


# 切号要收掉旧号的 CLI，后台任务是它的子进程，跟着就没了，结束通知也不会再来（等后台任务时额度用完，切号会把它掐掉）。
# 所以 switch_tick、group_tick 切号前先等后台任务跑完（waiting_bg）：跑完 CLI 自己开一轮，照样被拦下，结束通知已经写进记录，换号续接后 Claude 看得到。
# 挂满 chat.BG_MAX_SECS（从任务开始算）还没结束的不再等，切号时它们被杀，提示里写明，不然 Claude 会一直等那条不会来的通知。
def bg_lost(d) -> list[str]:
    """d 的 CLI 一收就会跟着没了的后台任务（简述），没有驱动是空的。"""
    return [t.get("desc") or "没有简述" for t in d.tasks.values()] if d else []


def switch_text(lost: list[str]) -> str:
    """切号后替会话归属的用户发的那句提示：有后台任务被切号掐掉了就在后面补一句（subsessions.bg_lost_text）。"""
    if not lost:
        return SWITCH_TEXT
    return SWITCH_TEXT.removesuffix(f"</{RESUME_TAG}>") + "另外，" + subsessions.bg_lost_text(lost) + f"</{RESUME_TAG}>"


async def switch_tick():
    """后台循环每圈调：被预测拦截拦着（或上游报了限额）、这一轮已经停下的网页对话，会话归属的用户没关自动切号、又不是分身的（may_switch），
    挑一个这句提示过得去的号（switch_target），记成这个会话的号、收掉旧号的 CLI，再替会话归属的用户发 SWITCH_TEXT（用新号续接）。
    一次拦下只试一回（Driver.switch_tried）：挑不出号就照旧拦着，等用户自己发话或者额度恢复后自动继续。无主会话没有人可以替他说话，不切。"""
    for tab in list(tabs.values()):
        d = tab.driver
        if not (d and d.alive and d.blocked) or d.running or d.switch_tried:
            continue
        # 只有额度类的拦下才切号：别的原因（预测出错、回了没有单价的模型，block_kind 是 other）换号解决不了，
        # 切过去照样拦、再切回来，每一圈都真发一次请求
        if d.block_kind not in QUOTA_KINDS:
            continue
        # 按估计拦下的先复核（recheck_tick），确认真用完了（used_up）才切：误拦了还换号是最贵的错法（整段重写上下文）。
        # 分身组里的由 group_tick 统一切（group_event 已经记了 switch_tried）
        if d.recheck is not None or (d.block_kind in QUOTA_KINDS and not d.used_up):
            continue
        # 还有后台任务在跑就先不切（见 bg_lost 上面的说明），也不记 switch_tried：跑完那一轮被拦下以后这里接着看
        if d.waiting_bg():
            continue
        until = getattr(d, "wait_reset", None)
        if until and until < (d.blocked_at or 0):
            until = d.wait_reset = None   # 上一次拦下时等过的（那时的原号早重置了），这一次重新看等不等
        if until and time.time() < until + WAIT_SLACK:
            continue   # 等重置：原号窗口重置以前不切号，到点再看（见下面和 wait_reset）
        d.switch_tried = True
        owner = users.owner_of(tab.sid)
        if users.MULTI and not owner:
            continue
        me = Who(owner, owner in users.ADMINS) if users.MULTI else users.MASTER
        if not may_switch(me, tab.sid) or users.use_why(me, tab.sid):
            continue
        if until:   # 等到原号重置了：原号过得去就在原号上接着干（缓存还热着，一分不多花），过不去再照常切号
            d.wait_reset = None
            if not await asyncio.to_thread(limit_block, tab.session.path, owner, tab.account, run_model(tab.account, tab.model),
                                           len(SWITCH_TEXT.encode()), 0, tab.call_accounts()):
                print(f"会话 {tab.sid} 等到 {tab.account} 重置了，在原号上接着干", flush=True)
                asyncio.create_task(switch_go(tab, me, tab.account))
                continue
        # paid_ok 要算余额，写在 lambda 里才在线程里算（见 hand_over 里同样的一处）
        to = await asyncio.to_thread(lambda: switch_target(
            me, users.paid_ok(me, tab.sid), "private" if isolation.for_sid(tab.sid) else None,
            tab.account, tab.session.path, owner, tab.model, len(SWITCH_TEXT.encode()), 0, tab.call_accounts()))
        if not to:
            print(f"会话 {tab.sid}（{tab.account}）被拦下，没有别的号过得去，不自动切号", flush=True)
            continue
        if not until and (w := await asyncio.to_thread(lambda: wait_reset(tab, me, users.paid_ok(me, tab.sid), to))):
            d.switch_tried, d.wait_reset = False, w   # 先不切，到点由上面那段接着看
            print(f"会话 {tab.sid}（{tab.account}）被拦下，原号 {datetime.fromtimestamp(w):%H:%M} 重置、缓存撑得到那时，先等它，不切到 {to}", flush=True)
            continue
        old = tab.account
        lost = bg_lost(d)   # 挂满 BG_MAX_SECS 不再等的，收掉 CLI 时跟着没了
        remember_account(tab, to)
        tab.drop_driver(keep_wakes=True)
        tab.switched = {"from": old, "to": to, "n": next(switched_n), "t": time.time()}
        if lost:
            print(f"会话 {tab.sid} 切号时还挂着 {len(lost)} 个挂满时限的后台任务，跟着旧 CLI 没了，提示里写明", flush=True)
        asyncio.create_task(switch_go(tab, me, old, switch_text(lost)))


async def switch_go(tab: Tab, me: Who, old: str, text: str = SWITCH_TEXT):
    try:
        await speak(tab, me, text)
        print(f"会话 {tab.sid} 从 {old} 切到 {tab.account}，替 {me.name or CALL} 发了接着干的提示", flush=True)
    except Exception as e:
        why = e.detail if isinstance(e, HTTPException) else f"{type(e).__name__}: {e}"
        print(f"会话 {tab.sid} 切到 {tab.account} 以后接着干的提示没发出去：{why}", flush=True)


# ---------- 拦下后的复核和分身组额度联动 ----------
# 预测拦截按「最近一次读数 + 之后按单价的估计」算，估计总有误差（比如换算系数错了，还有余量就会判成用完）。
# 所以按估计拦下的（钩子上的 predict、请求刚发出时的 check）不当场认定用完：当场重查这个号的读数，等这一轮停下按新读数再核一次，
# 够就原号放开、替会话归属的用户发 SWITCH_TEXT 接着干（缓存还热着，一分不多花）；不够、查失败（拿不准就不放）才算真用完（used_up），
# 这时才自动切号、分身组一起停。上游自己报了限额的不用复核，当场算用完。
QUOTA_KINDS = ("predict", "check", "upstream", "group")   # chat.Driver.block_kind 里算额度的几种，other 不算
RECHECK_FRESH = 20   # 读数是拦下前这么多秒以内查的，不用再查，直接算用完；同一个号几个会话前后脚被拦，也共用这么近的一次重查
recheck_probes: dict[str, tuple[float, asyncio.Task]] = {}   # 号 → (开始重查的时刻, 任务)


# 发话被拦下的日志：拦着的会话会每分钟自动重试（额度恢复后接着干、换号通知），同一件事一小时能刷几十行。
# 同一个会话、同一个号、同样的去向和限额提示，10 分钟里只写第一行，下一次写的时候带上中间略过了几次
SEND_BLOCK_QUIET = 600
send_block_logged: dict[tuple, list] = {}   # (会话, 号, 去向, 限额那一行) → [上次写日志的时刻, 之后略过的次数]


def log_send_block(sid: str, account: str, how: str, why: str):
    now, key = time.time(), (sid, account, how, limit_line(why))
    got = send_block_logged.get(key)
    if got and now - got[0] < SEND_BLOCK_QUIET:
        got[1] += 1
        return
    if len(send_block_logged) > 2000:   # 长期跑着也不让表一直长
        for k in [k for k, v in send_block_logged.items() if now - v[0] >= SEND_BLOCK_QUIET]:
            del send_block_logged[k]
    send_block_logged[key] = [now, 0]
    more = f"（前 {SEND_BLOCK_QUIET // 60} 分钟里同样的又拦下 {got[1]} 次，没有逐条写）" if got and got[1] else ""
    print(f"会话 {sid}（{account}）发话时被拦下，{how}：{why}{more}", flush=True)


def limit_line(why: str) -> str:
    """拦下说明里到达限额那一行（「5-hour limit reached ∙ resets 11:40pm」），括号里的预测细节去掉。"""
    return (why or "").split("（", 1)[0].strip()


def on_block(d: Driver):
    """驱动第一次拦下时调（chat.Driver.block，在事件循环里）：上游报的当场算用完；按估计拦下的排上复核（recheck_tick）。"""
    if d.block_kind == "upstream":
        used_up(d)
    elif d.block_kind in ("predict", "check"):
        d.recheck = {"t": d.blocked_at, "probe": None}


def used_up(d: Driver):
    """确认这个号的额度真用完了：记下（switch_tick 这时才切号），分身组一起停（group_event）。"""
    d.used_up, d.recheck = True, None
    try:
        group_event(d)
    except Exception as e:   # 一起停没排上不影响这一个照常拦着、照普通会话的规矩切号，说出来
        print(f"会话 {d.session_id}（{d.account}）额度用完，让同组的一起停没排上：{type(e).__name__}: {e}\n{traceback.format_exc()}", flush=True)


def fresh_reading(account: str, since: float) -> bool:
    """这个号有没有 since 以后的读数（线程里调）。查不了的号（远端回环、远端 GPT）当成有：查不了就没法复核，按用完算。"""
    if account in REMOTE or account in REMOTE_GPT:
        return True
    snap = quota(limit=0)["accounts"].get(base_account(account)) or {}
    return max(((snap.get(k) or {}).get("ts") or 0) for k in LIMIT_KEYS.values()) >= since


def recheck_probe(account: str) -> asyncio.Task:
    acc = base_account(account)
    got = recheck_probes.get(acc)
    if got and (not got[1].done() or got[0] >= time.time() - RECHECK_FRESH):
        return got[1]
    task = asyncio.create_task(probe_account(acc, "usage-recheck"))
    recheck_probes[acc] = (time.time(), task)
    return task


async def recheck_tick():
    """后台循环每圈调：按估计拦下的驱动（d.recheck），先看读数是不是拦下前刚查的（是就直接算用完），不是就当场重查；
    新读数到了、这一轮也停下了，就照用户发话那样核一次（speak 替会话归属的用户发 SWITCH_TEXT，不换号）：过得去就是误拦，原号放开接着干；
    过不去、查失败、没有归属的用户可以替他发话，就算真用完（used_up）。"""
    import chat
    for d in list(chat.LIVE):
        r = d.recheck
        if not (r and d.blocked and d.alive):
            continue
        if r["probe"] is None:
            if await asyncio.to_thread(fresh_reading, d.account, r["t"] - RECHECK_FRESH):
                used_up(d)
                continue
            r["probe"] = recheck_probe(d.account)
        p = r["probe"]
        if not p.done() or d.running:
            continue
        d.recheck = None
        err = "重查被取消" if p.cancelled() else (f"{type(p.exception()).__name__}: {p.exception()}" if p.exception()
                                                  else "" if p.result() is not None else "这个号查不了")
        tab = next((t for t in list(tabs.values()) if t.driver is d), None)
        owner = users.owner_of(tab.sid) if tab else None
        if err or not tab or (users.MULTI and not owner):
            print(f"会话 {d.session_id}（{d.account}）按估计拦下，没法复核（{err or '没有标签页或主人，替不了谁发话'}），按用完算", flush=True)
            used_up(d)
            continue
        me = Who(owner, owner in users.ADMINS) if users.MULTI else users.MASTER
        try:
            await speak(tab, me, SWITCH_TEXT, switch=False)
        except HTTPException as e:
            print(f"会话 {tab.sid}（{d.account}）按估计拦下，复核后确实不够：{e.detail}", flush=True)
            used_up(d)
            continue
        print(f"会话 {tab.sid}（{tab.account}）按估计拦下，复核后还够，原号放开、替 {me.name or CALL} 发了接着干的提示", flush=True)


# 分身组（subsessions.group_of）：组里有一个确认用完了，同组同号还在跑的一起拦下（下一次要发请求时停，同预测拦截），
# 组长（父会话）这一轮停下以后照普通会话的规矩切号（本来闲着就当场），切完发一条换号通知（subsessions.compose_limit），
# 停下的那几个分身的汇报并进去，不再分两条发。分身任何时候都不自动切号（may_switch）。
# 组长 → {account 用完的号, head 到达限额那一行, t, stopped 被停下的会话, to 已经换到的号（通知没发出去、重试时用）, retry, why}，只在内存里：
# 重启后没发的通知就丢了，停下的分身照旧按汇报（附接手说明）报回去
group_pending: dict[str, dict] = {}


def live_driver(sid: str):
    """这个会话还活着的驱动，没有是 None。"""
    import chat
    return next((x for x in list(chat.LIVE) if x.session_id == sid and x.alive), None)


def group_event(d: Driver):
    """d 确认额度用完了：它在分身组里（组里不止它一个）就记进 group_pending，把同组、同一个号上还在跑的都拦下；
    不在组里什么都不做，照普通会话的规矩（switch_tick）。组按号分：父会话换过号以后，旧号上的分身用完只停旧号上的。"""
    tab = next((t for t in list(tabs.values()) if t.driver is d), None)
    sid = tab.sid if tab else d.session_id
    root, members = subsessions.group_of(sid)
    if len(members) < 2:
        return
    acc, head = base_account(d.account), limit_line(d.blocked)
    g = group_pending.get(root)
    if not g:
        g = group_pending[root] = {"account": acc, "head": head, "t": time.time(), "stopped": set()}
        print(f"分身组 {root}：{sid}（{acc}）额度用完，同组同号还在跑的一起停，组长停下后切号、发换号通知", flush=True)
    g["stopped"].add(sid)
    d.switch_tried = True   # 切号归 group_tick
    why = f"{head}（额度已用完，后续请求不再发送）"   # AI 看得到，同 limit_block 不提查看器和号
    for m in members:
        md = live_driver(m)
        if m == sid or not md or base_account(md.account) != acc:
            continue
        if md.blocked:   # 已经被拦着（多半也在复核）：号确认用完了，不用再复核
            md.recheck, md.used_up, md.switch_tried = None, True, True
            g["stopped"].add(m)
        elif md.running:
            md.block(why, "group", hold=True)
            md.used_up, md.switch_tried = True, True
            g["stopped"].add(m)


async def group_tick():
    """后台循环每圈调：组里停下的都停稳了、组长闲着，组长还在用完的号上就切号（照普通会话的规矩：没关自动切号、挑得出过得去的号），
    再以组长归属的用户的名义发换号通知（攒着的汇报一起并进去）。发不出去（挑不出号、额度还没恢复）隔 RETRY_SECS 再试，每次按那一刻的情况重写。"""
    for root, g in list(group_pending.items()):
        if g.get("retry", 0) > time.time():
            continue
        if any(sub_state(k) in ("starting", "running") for k in g["stopped"] if k != root):
            continue
        owner = users.owner_of(root)
        if users.MULTI and not owner:
            print(f"分身组 {root} 的组长没有主人，换号通知不发了", flush=True)
            group_pending.pop(root, None)
            continue
        tab = next((t for t in list(tabs.values()) if t.sid == root), None)
        if not tab:
            path = await asyncio.to_thread(calls.find, root)
            if not path:
                print(f"分身组 {root} 的组长记录找不到了，换号通知不发了", flush=True)
                group_pending.pop(root, None)
                continue
            tab = await open_tab_async(path, False)
        if (tab.driver and tab.driver.running) or tab.prep or tab.speak_lock.locked() or tab.say_lock.locked():
            continue
        me = Who(owner, owner in users.ADMINS) if users.MULTI else users.MASTER
        to, why_not = (g["to"] if g.get("to") == tab.account else None), ""
        # 组长要换号、还挂着后台任务的，先等它们跑完（见 bg_lost 上面的说明）；不用换号的（组长不在用完的号上、换不了）照常当场发通知
        ld = tab.driver
        if (not to and base_account(tab.account) == g["account"] and ld and ld.alive and ld.waiting_bg()
                and may_switch(me, root) and not users.use_why(me, root)):
            continue
        if not to and base_account(tab.account) == g["account"]:
            if not may_switch(me, root):
                why_not = "用户在设置里关了自动切号，没有换号"
            elif why := users.use_why(me, root):
                why_not = f"没有换号（{why}）"
            else:
                to = await asyncio.to_thread(lambda: switch_target(
                    me, users.paid_ok(me, root), "private" if isolation.for_sid(root) else None,
                    tab.account, tab.session.path, owner, tab.model, 4000, 0, tab.call_accounts()))   # 通知大约几 K
                if to:
                    old = tab.account
                    g["lost"] = bg_lost(tab.driver)   # 挂满 BG_MAX_SECS 不再等的，收掉 CLI 时跟着没了；记在 g 里，通知重发时照样写上
                    remember_account(tab, to)
                    tab.drop_driver(keep_wakes=True)
                    tab.switched = {"from": old, "to": to, "n": next(switched_n), "t": time.time()}
                    g["to"] = to
                    print(f"分身组 {root}：组长从 {old} 切到 {to}", flush=True)
                else:
                    why_not = "没有能换的号"
        kids = [k for k in sorted(g["stopped"]) if k != root]
        kids += [k for k in subsessions.due_parents().get(root, []) if k not in kids]   # 攒着的汇报一起并进来
        text = await asyncio.to_thread(subsessions.compose_limit, g["account"], g["head"], to, why_not, root, kids,
                                       root in g["stopped"], g.get("lost"))
        upto = time.time()
        try:
            await speak(tab, me, text, switch=False, watch="report", ctx={"kids": kids})
        except HTTPException as e:
            if g.get("why") != e.detail:
                print(f"分身组 {root} 的换号通知发不出去：{e.detail}（{subsessions.RETRY_SECS} 秒后再试）", flush=True)
            g["retry"], g["why"] = time.time() + subsessions.RETRY_SECS, e.detail
            continue
        subsessions.reported(kids, root, upto)
        report_seen(kids, upto)
        group_pending.pop(root, None)
        print(f"分身组 {root} 的换号通知发了（{g['account']} → {to or '没换'}，并进 {len(kids)} 个汇报）", flush=True)


# 换算系数自检（系数错了很难察觉）：每来一条新读数，拿这个 5 小时窗口里读数涨了多少
# 和同一段时间按单价估了多少比；涨得够多（整数读数，涨得少比值不准）而比值偏出 COEF_RANGE，就在日志里说一次（每个号每小时最多一次）
COEF_MIN = 15
COEF_RANGE = (0.7, 1.4)
COEF_SAY_GAP = 3600
coef_said: dict[str, float] = {}


def coef_ratio(points: list[tuple[float, float]], spent) -> tuple[float, float, float] | None:
    """points 是同一个窗口里的读数 [(ts, 用量百分比)]（按时间先后），spent(t) 是 t 以后按单价估的 5 小时百分点（reserve.spent_since）。
    读数涨得不到 COEF_MIN 是 None，否则 (读数涨了, 估的, 比值)；估的是 0 时比值是无穷大。"""
    if len(points) < 2:
        return None
    (t0, u0), (t1, u1) = points[0], points[-1]
    rise = u1 - u0
    if rise < COEF_MIN:
        return None
    est = spent(t0) - spent(t1)
    return rise, est, rise / est if est > 0 else math.inf


def coef_check(account: str):
    """新读数到了以后调（线程里）：见 COEF_RANGE 上面的说明。"""
    now = time.time()
    with history_lock:
        read_history(now)
        mine = [(ts, u, r) for ts, a, u, r in history_five if a == account]
    if not mine:
        return
    reset = mine[-1][2]
    got = coef_ratio([(ts, u) for ts, u, r in mine if abs(r - reset) <= 600], lambda t: reserve.spent_since(account, t))
    if not got or COEF_RANGE[0] <= got[2] <= COEF_RANGE[1] or now - coef_said.get(account, 0) < COEF_SAY_GAP:
        return
    coef_said[account] = now
    print(f"[换算系数自检] {account} 这个 5 小时窗口里读数涨了 {got[0]:.0f} 个百分点，按单价估的是 {got[1]:.1f}"
          f"（比值 {got[2]:.2f}，正常在 {COEF_RANGE[0]}～{COEF_RANGE[1]}）：instance.json 里 quota 的换算系数可能不对", flush=True)


BUSY_PROBE_GAP = 30   # 后台循环隔多久看一次：号上有网页对话正在干活、离上次查超过 AUTO_PROBE_GAP，就查一次


def busy_probe():
    """一轮没结束就不会触发每轮结束那次自动查（after_turn），号上的会话都在长时间干活时可以很久没有新读数、一直按估计走：
    这时也按同一个间隔查（auto_probe，和每轮结束触发的共用 AUTO_PROBE_GAP，不会查得更勤）。"""
    import chat
    for acc in {d.account for d in list(chat.LIVE) if d.alive and d.running and d.account}:
        if acc not in probe_waiting and time.time() - last_probe.get(base_account(acc), 0) >= AUTO_PROBE_GAP:
            asyncio.create_task(auto_probe(acc))


class StageBody(BaseModel):
    text: str


@app.post("/api/tabs/{tid}/staged", dependencies=[Depends(full_only)])
def add_staged(tid: str, body: StageBody, me: Who = Depends(who)):
    """输入框旁的「+」：只存不发。存在服务器上，换设备、刷新都还在。"""
    if not body.text.strip():
        raise HTTPException(400, "请输入内容")
    tab = used_tab(tid, me)
    staged.setdefault(tid, []).append({"id": uuid.uuid4().hex[:8], "text": body.text, "ts": time.time()})
    save_staged()
    return tab.brief()


@app.delete("/api/tabs/{tid}/staged/{sid}", dependencies=[Depends(full_only)])
def drop_staged(tid: str, sid: str, me: Who = Depends(who)):
    """删掉一条待发的话。"""
    tab = used_tab(tid, me)
    left = [x for x in staged.get(tid, []) if x["id"] != sid]
    if left:
        staged[tid] = left
    else:
        staged.pop(tid, None)
    save_staged()
    return tab.brief()


STOPPED_TEXT = "已中断，这句话没有发出"
INTERRUPT_SHOW_SECS = 0.5   # 打断后最多等这么久这一轮的结果消息（CLI 一般十几毫秒就回），等到了马上推给页面，不等推送循环下一圈


@app.post("/api/tabs/{tid}/interrupt", dependencies=[Depends(full_only)])
async def interrupt(tid: str, force: bool = False, me: Who = Depends(who)):
    """打断。还没交给 CLI 的话退回前端（hand_over、Birth.stop），CLI 正在干活就让它停；已经交给 CLI 的插话照旧会被回答。
    force（强制打断）见 force_stop。回复：noop 这一刻没东西可停（比如正好在两轮之间），前端不挂「等待停止」；
    running、results 是打断以后的状态，页面不用等推送。"""
    if (b := births.get(tid)) and b.me.name == me.name:
        b.stop()
        return {"ok": True, "running": False}
    if not (tab := tabs.get(tid)):
        return {"ok": True, "noop": True}
    used_tab(tid, me)
    tab.stops += 1
    if force:
        return await force_stop(tab)
    d = tab.driver
    busy = bool(tab.prep or (d and d.running))
    if not d:
        return {"ok": True, "noop": not busy}
    before, queued = d.results, d.inbox.qsize()
    try:
        await d.interrupt()
    except Exception as e:
        if d.forced:   # 等 CLI 回话时用户强制打断了，CLI 已经没了
            return {"ok": True, "running": False}
        # SDK 等满 60 秒没等到回应。不接住的话回的是一张出错网页，前端只能说「看不懂的内容」。
        # 卡在挂载上的驱动自己认得出来，不走到这里
        raise HTTPException(504, f"Claude Code 未响应中断请求（{type(e).__name__}: {e}），可以再按一次强制中断")
    if queued and tab.unsent:   # 这句话还排在驱动里（CLI 还在启动），打断时丢掉了：退回去，不让它悄悄没了
        tab.rejected = {"nonce": tab.unsent, "why": STOPPED_TEXT, "n": next(rejected_n)}
        tab.unsent = None
    for _ in range(int(INTERRUPT_SHOW_SECS * 20)):
        if not busy or d.results != before or not d.running:
            break
        await asyncio.sleep(0.05)
    publish(tab)
    return {"ok": True, "noop": not busy, "running": bool(tab.prep or d.running), "results": d.results}


async def force_stop(tab: Tab) -> dict:
    """强制打断：按了打断一阵还没停，按钮变成「强制中断」，再按走这里（总得有办法立刻停下）。
    结束这一轮的 CLI，收掉驱动；已经写进记录的都在，下次发话照常续接。没有结果消息，一轮结束的收尾这里替它做。
    回复里 bg 是挂着的后台任务个数：它们跟着 CLI 一起没了，前端要说出来。"""
    d, tab.prep = tab.driver, None
    if not (d and d.alive):
        publish(tab)
        return {"ok": True, "noop": True, "running": False}
    ran, bg = d.running, len(d.tasks)
    await d.kill()
    print(f"会话 {tab.sid}（{d.account}）强制打断：结束了 CLI，当时{'在' if ran else '没在'}干活，{bg} 个后台任务", flush=True)
    if ran:
        d.last_reply = {"text": "", "error": True, "said": d._said}
        after_turn(d)
    tab.drop_driver(keep_wakes=True)
    publish(tab)
    return {"ok": True, "killed": True, "bg": bg, "running": False, "results": 0}


HANDOFF_WAIT = 30   # 插话分身：请求打断以后最多等这么久这一轮停下


@app.post("/api/tabs/{tid}/handoff", dependencies=[Depends(full_only)])
async def handoff(tid: str, body: Say, me: Who = Depends(who)):
    """输入框旁「分身接着干活，先回答这句」（参考桌面版的 hand_off_to_session）：Claude 正在干活时用户插话，
    停下这一轮，从停下的地方分身接着把活做完，这句话连同交接说明交给本体回答（say_in 的 lead）。
    分叉点钉在打断后记录里的最后一条（session.last_uuid → resume_session_at），之后发给本体的话进不了分身，所以不用等分身建好就能发。
    能不能分身的检查都在打断之前做完：不然打断了却分不出去，手上的活就白停了。这一轮刚好已经停下，就照常发（回复里 handoff 是 false）。"""
    tab = used_tab(tid, me)
    if not ((d := tab.driver) and d.running):
        return {**await say_in(tid, body, me), "handoff": False}
    owner = users.owner_of(tab.sid)
    try:
        if not owner:
            raise subsessions.Bad("这个会话没有主人，不能分身")
        if subsessions.broken:
            raise subsessions.Bad(subsessions.broken)
        if not sub_loop:
            raise subsessions.Bad("查看器还没准备好，暂时不能分身，过一会儿再试")
        subsessions.check_room(tab.sid)
        subsessions.check_depth(tab.sid, user=True)   # 最多到孙会话，说给点按钮的用户看
        await child_check(tab, owner)
    except subsessions.Bad as e:
        raise HTTPException(409, f"{e}；手上的活没停，这句话没发") from None
    try:
        await d.interrupt()
    except Exception as e:   # 同 interrupt：SDK 等满 60 秒没等到回应
        raise HTTPException(504, f"Claude Code 未响应中断请求（{type(e).__name__}: {e}），这句话没发") from None
    for _ in range(HANDOFF_WAIT * 10):
        if not d.running:
            break
        await asyncio.sleep(0.1)
    else:
        raise HTTPException(504, f"已经请求中断，等了 {HANDOFF_WAIT} 秒这一轮还没停下，这句话没发；停下以后可以直接发")
    late = "手上这一轮已经停下，但没能分身：{}。这句话没发，可以直接再发，或者让 Claude 接着做"
    try:
        at = await asyncio.to_thread(last_uuid, tab.session.path)
    except OSError as e:
        raise HTTPException(500, late.format(f"会话记录读不出来（{e}）")) from None
    if not at:
        raise HTTPException(500, late.format("会话记录里找不到分叉点"))
    try:
        child = await spawn_child(tab.sid, owner, subsessions.HANDOFF_BRIEF, True, subsessions.HANDOFF_NAME, at)
    except subsessions.Bad as e:
        raise HTTPException(409, late.format(e)) from None
    lead = subsessions.handoff_note(subsessions.HANDOFF_NAME, child)
    return {**await say_in(tid, body, me, lead), "handoff": True}


class Birth:
    """网页新建、还没写出会话记录的会话（新会话的第一句话也要能看出卡在链路的哪一段）。
    原来新建接口要等 CLI 起来、写出会话记录（最多 30 秒）才回复，这段时间前端只能写「交给服务器」，启动、准备请求、
    节点连不上全看不出来。现在接口做完马上能做的检查就回一个编号（birth-<会话编号>），前端订阅它的推送：
    查看器核对额度 → 启动 Claude Code → 准备请求 → 出网 …… 和已有会话同一套阶段；会话记录出现就推 born（正式标签页的快照），
    没建成就推 error（连同最后停在哪一步）。只有建它的人订阅得到。建完或失败后留一会儿，晚到的订阅也能拿到结果。"""

    def __init__(self, me: Who, body: "NewSession", cwd, account: str, model: str | None, mode: str, card: dict | None,
                 work: tuple | None = None):
        self.sid = str(uuid.uuid4())
        self.id = f"birth-{self.sid}"
        self.me, self.body, self.cwd, self.account, self.model, self.mode = me, body, cwd, account, model, mode
        self.card = card   # 选的人设卡（personas.pick），拉起 CLI 之前存成这个会话的快照
        self.work = work   # (取消勾选的工作设备, 这个人登记的设备)，workdev.check 核对过；没开门卫、游客是 None
        self.t0 = time.monotonic()
        self.marks: list = []   # 第一句话各步的时刻（见 chat.Driver.lap_mark），new_session 填上发话和检查做完的时刻
        self.driver: Driver | None = None
        self.error, self.last, self.born = "", None, None   # 没建成的原因、那时停在哪一步；建成后的正式标签页快照
        self.switched: dict | None = None   # 第一句话被预测拦截拦下、自动切了号（同 Tab.switched）
        self.todos_born = False   # 已经在待办上记了从它开出（body.todos），没建成要撤掉
        self.todo_groups: list[str] = []   # 那几条待办的分组名：写出记录时当标签打上
        self.done_at: float | None = None
        self.pushed = None
        # 子会话（spawn_child）：inherit_from 是父会话，人设卡照搬它的快照；fork_from 是要整段分叉的父会话（不分叉是 None），
        # ctx_path 是它的记录：分叉的第一次请求带着父会话的全部上下文，预测拦截要按它算
        self.inherit_from: str | None = None
        self.fork_from: str | None = None
        self.fork_at: str | None = None   # 插话分身（handoff）：只读到父会话记录里这一条为止，之后本体再写进去的进不了分身
        self.ctx_path = None
        self.stopped = False   # 用户按了打断（stop）
        self.sent_at = 0.0     # 第一句话交给驱动的时刻（子会话的要核对它进了记录，见 found）
        self.limited = False   # 被额度拦下、没换号就没建成（子会话没建成时，报回父会话的汇报据此附上额度用完的说明）

    def status(self) -> dict | None:
        if self.born or self.error:
            return None
        if self.driver:
            return self.driver.status() or {"kind": "starting", "age": 0}
        return {"kind": "checking", "age": round(time.monotonic() - self.t0, 1)}

    def message(self) -> dict:
        return {"id": self.id, "birth": True, "running": not (self.born or self.error), "phase": self.status(),
                "error": self.error, "last": self.last, "born": self.born, "switched": self.switched}

    def key(self) -> str:
        s = self.status()
        view = {k: v for k, v in s.items() if k not in ("age", "quiet", "rxQuiet")} if s else None
        return json.dumps([view, self.error, bool(self.born), bool(self.switched)], sort_keys=True, ensure_ascii=False)

    def fail(self, why: str):
        if not self.driver:   # 没交到驱动手上就停了（额度拦下、存不下设置……）：只有查看器这边的几步
            record_lap_marks(self.sid, self.account, self.marks, "rejected")
        self.last, self.error = self.status(), why
        if self.driver and self.driver.alive:
            self.driver.task.cancel()

    def stop(self):
        """第一句话还没变成会话时用户按了打断：不建了，这句话退回输入框（前端 onBirth）；已经拉起的 CLI 由 fail 收掉。"""
        if not (self.born or self.error):
            self.stopped = True
            self.fail(STOPPED_TEXT)

    async def run(self):
        body, me = self.body, self.me
        try:
            # 预测拦截：第一次请求也可能把额度扣穿。图片和文字都计入，拦下时自动切号也要按同一份内容核对
            nbytes, images = len(body.text.encode()), len(body.images or [])
            self.marks.append(("quota_start", time.time()))
            why = await asyncio.to_thread(limit_block, self.ctx_path, me.name, self.account, self.model, nbytes, images)
            self.marks.append(("quota_end", time.time()))
            if why:
                # 分身开出来时也不换号（同 may_switch）：换了号，分叉过来的整段上下文要在新号上重写；没建成照旧报回父会话，附上额度用完的说明
                to = not self.fork_from and users.auto_switch(me) and await asyncio.to_thread(lambda: switch_target(   # paid_ok 在线程里算，见 hand_over
                    me, users.paid_ok(me), body.environment, self.account, None, me.name, body.model, nbytes, images))
                if not to:
                    self.limited = True
                    return self.fail(why)
                self.switched = {"from": self.account, "to": to, "n": next(switched_n), "t": time.time()}
                self.account, self.model = to, run_model(to, body.model)
                self.marks.append(("switch_end", time.time()))
            # 先记主人和可见范围再起 CLI；它整份重写用户表，放到线程里等它写完（存不下来照旧抛错、建会话失败）
            await asyncio.to_thread(users.claim, self.sid, me, body.visible)
            isolation.bind_session(self.sid, isolation.select(me.name, body.environment))
            if self.work:   # 工作设备也要在拉起 CLI 之前记下：系统提示词里写它，门卫按它放行
                try:
                    await asyncio.to_thread(workdev.start, self.sid, me.name, *self.work)   # 系统提示词按它写能用的设备
                except OSError as e:
                    return self.fail(f"工作设备保存失败：{e}")
            if self.inherit_from:   # 子会话照搬父会话的卡（资料、钩子还在父会话那份目录里）
                await asyncio.to_thread(personas.inherit, self.sid, self.inherit_from)
            else:
                try:   # 拼系统提示词时读它（chat.session_prompt），补充资料这时写到 Claude 那边
                    await asyncio.to_thread(personas.remember, self.sid, self.card, personas.folder(self.sid))
                except OSError as e:
                    return self.fail(f"人设卡「{self.card['name']}」的资料、钩子写不进 {personas.folder(self.sid)}：{e}")
            if body.todos:   # 拉起 CLI 之前记上：会话一开口就能用 cctodo mine 读到这几条；没建成在 finally 里撤掉
                try:
                    self.todo_groups = await asyncio.to_thread(todos.born, me.name, body.todos, self.sid)
                    self.todos_born = True
                except todos.Bad as e:
                    return self.fail(f"没能记下这个会话是从哪几条待办开出的：{e}")
            if self.stopped:
                return
            env = isolation.for_sid(self.sid)
            d = self.driver = new_driver(self.sid, str(self.cwd), resume=False, account=self.account,
                                         mode=run_mode(self.account, self.mode), model=launch_model(self.account, env, self.model),
                                         effort=launch_effort(body.effort, self.account, env, self.model))
            if self.fork_from:
                # 子会话整段分叉父会话：照会话摘要的写法（summary_run），建好以后、事件循环还没跑到它之前换成从父会话读历史，
                # 新会话用这里定好的编号（归属的用户、人设卡、工作设备都已经按它记下了）
                from dataclasses import replace
                d.options = replace(d.options, resume=self.fork_from, fork_session=True, session_id=self.sid,
                                    resume_session_at=self.fork_at)
            self.sent_at = time.time()
            d.send(body.text, body.images, marks=self.marks)
            for _ in range(300):   # 最多等 30 秒：启动 CLI 加上写下第一句话
                if self.stopped:
                    return
                if hit := calls.find(self.sid):
                    return await self.found(hit)
                if not d.alive:
                    return self.fail(d.error or "Claude Code 没能启动")
                await asyncio.sleep(0.1)
            self.fail("等了 30 秒，Claude Code 还没写出这个会话的记录，已经放弃")
        except HTTPException as e:
            self.fail(e.detail)
        except Exception as e:
            print(f"新建会话 {self.sid} 出错：{type(e).__name__}: {e}\n{traceback.format_exc()}", flush=True)
            self.fail(f"{type(e).__name__}: {e}")
        finally:
            self.done_at = time.monotonic()
            if self.error and self.inherit_from:   # 子会话没建成：当成它出错停下，把原因报回父会话，父会话的 AI 才知道没开出来
                kind = subsessions.KINDS[bool(self.fork_from)]
                subsessions.turn_ended(self.sid, {"text": f"{kind}没建成：{self.error}", "error": True}, self.limited)
            if self.error and self.todos_born:   # 会话没建成，待办上记的开出、认领都不成立
                try:
                    await asyncio.to_thread(todos.unborn, me.name, self.sid)
                except todos.Bad as e:
                    print(f"新建会话 {self.sid} 没建成，待办上的开出记录撤不掉：{e}", flush=True)

    async def found(self, path: Path):
        body, d = self.body, self.driver
        tab = open_tab(path)
        remember_account(tab, self.account)
        remember_tags(tab.id, body.tags + self.todo_groups)   # 从待办页开出的，连同那几条的分组名（todos.born）
        tab.model = body.model
        # 选的权限模式一建好就存下来（和换模式一样），释放、重启后照原样恢复。
        # 会话已经建出来了，存不下来不能当成建失败（前端会再建一个），写进这个标签页的出错原因里
        warn = ""
        try:
            await remember_mode(tab, self.mode)
            # CLI 已经带着 --effort 起来了，选的这档当场就用上。第一句就是 /effort 的话，open_tab 里已经看过了，
            # 存完从头按时间再比一遍（它比 CLI 起来晚，照样压过新建时选的）
            if body.effort:
                tab.effort_seen = (None, 0)
                await saved(remember_effort(tab, {"effort": body.effort, "t": d.since, "on": d.since}), "思考强度")
        except HTTPException as e:
            warn = e.detail
        with contextlib.suppress(OSError, TimeoutError):   # 网页新建的会话，从第一次调用起就记账号
            await asyncio.to_thread(api_calls.start, tab.session.path, self.account, True)
        tab.driver = d   # 刚才开会话用的就是这个驱动，直接交给这个标签接着用
        asyncio.create_task(mark_as_cli(tab.session.path, d))
        brief = tab.brief()
        if warn:
            brief["chatError"] = warn
        self.born = brief
        if self.inherit_from:
            # 分身一分叉就有记录（父会话的整段复制过来），这时第一句还没进记录，之后还可能被提交前的钩子扔掉：
            # 交给 say_watch 核对，扔掉了重发，还不成就报回父会话（不然分身可能一直开不了工）
            watch_say(tab, body.text, "brief", self.me.name, self.sent_at, {"fork": bool(self.fork_from), "switch": False})


births: dict[str, Birth] = {}
BIRTH_KEEP_SECS = 300   # 建完或失败后还留多久


def publish_birth(b: Birth):
    """和上次推送的比，变了才推（阶段内容变了、出错了、建成了）。"""
    old, b.pushed = b.pushed, b.key()
    if old == b.pushed or not subs.get(b.id):
        return
    data = json.dumps(b.message(), ensure_ascii=False)
    for queue in subs[b.id]:
        send(queue, data)


@app.post("/api/sessions", dependencies=[Depends(full_only)])
async def new_session(body: NewSession, me: Who = Depends(who)):
    """在某个工作目录里开一个新会话、说出第一句话。只做马上能做完的检查就回复，后面的在后台做（见 Birth）。
    登录的人建的会话记在他名下、默认只有他看得到；游客建的是无主会话。"""
    said = time.time()   # 第一句话到了查看器（计时，见 Birth.marks）
    env = private_call(isolation.select, me.name, body.environment)
    if env and body.visible:
        raise HTTPException(400, "独立环境的会话只供本人使用")
    cwd = env.path(body.cwd.strip() or "~") if env else hostfs.Path(body.cwd.strip() or "~").expanduser()
    if not await asyncio.to_thread(cwd.is_dir):   # 配了 run_as 时是跨用户调用，不在事件循环里等
        raise HTTPException(400, f"目录不存在：{cwd}")
    if not body.text.strip() and not body.images:
        raise HTTPException(400, "请输入内容")
    mode = body.mode or DEFAULT_MODE
    if mode not in MODES:
        raise HTTPException(400, f"不支持该权限模式：{mode}")
    if body.effort is not None and body.effort not in EFFORTS:
        raise HTTPException(400, f"不支持该思考强度：{body.effort}")
    if body.todos:   # 从待办页发来的：先核对这几条都在、没做完（游客没有待办）
        if not me.name:
            raise HTTPException(400, "待办只给登录的用户用")
        body.todos = await asyncio.to_thread(todo_call, todos.check, me.name, body.todos)   # 第一次要读文件，不在事件循环里等
    # 没指定就按这个人的设置（没设就是全局设置）。挑号和下面的 check_paid 都要算余额，放在线程里（见 prepare_speak）
    account = body.account or (await asyncio.to_thread(default_account, me, None, body.environment))[0]
    check_web_account(account)
    if not account:
        raise HTTPException(409, NO_ACCOUNT)
    private_call(isolation.check_account, env, account)
    await asyncio.to_thread(check_paid, me, None, account)
    model = run_model(account, body.model)   # 选的模型和号不是一家的，这个号上按它自己的默认模型（见 run_model）
    # 没有单价的模型不许用（rates.unpriced）；中转站的模型按号的单价查（Gemini 只在号的配置里有价，单价表里没有）
    if why := rates.unpriced(rates.billing_model(model, account)):
        raise HTTPException(400, why)
    card = persona_call(personas.pick, me.name, body.persona, body.personaConsent)
    work = None
    if devices.ENABLED and me.name:   # 开了门卫才有设备；游客建的无主会话门卫本来就不认
        mine = sshgw.targets(me.name)
        try:
            work = (workdev.check(body.devicesOff, mine), mine)
        except workdev.Bad as e:
            raise HTTPException(400, str(e))
    if body.remember and me.name:
        # 检查都过了、真要建了才记：人设卡就记成自己的默认，和人设卡页上设的是同一个值
        # 整份重写用户表：放到线程里等它写完，不在事件循环里等磁盘；存不下来照旧抛错给前端
        await asyncio.to_thread(users.remember_fresh_tab, me, body.environment, body.cwd.strip() or "~", body.tags)
        if body.persona is not None and body.rememberPersona:
            persona_call(personas.set_default, me.name, card and card["id"])
    b = Birth(me, body, cwd, account, model, mode, card, work)
    b.marks = [("say", said), ("prepared", time.time())]
    births[b.id] = b
    asyncio.create_task(b.run())
    b.pushed = b.key()   # 回复里已经带着这一刻的状态
    return b.message()


# ---------- 子会话（subsessions.py） ----------

SUB_GAP = 2   # 后台循环每隔这么多秒看一次有没有子会话的汇报要发回父会话（sub_tick）
sub_loop: asyncio.AbstractEventLoop | None = None


def install_subsessions(loop: asyncio.AbstractEventLoop):
    """对话模式起来时调：ccsub 从人设卡接口的线程里来，开子会话、传话要交回这个事件循环（sub_spawn、sub_relay）。"""
    global sub_loop
    import chat
    sub_loop = loop
    subsessions.CLIENT = chat.SUB_CLIENT
    subsessions.spawn, subsessions.state_of, subsessions.title_of = sub_spawn, sub_state, sub_title
    subsessions.relay, subsessions.warmth_of, subsessions.quota_of = sub_relay, sub_warmth, sub_quota
    subsessions.move_target = move_target
    subsessions.accounts_of = sub_accounts
    subsessions.archived_of = users.is_archived
    groupchat.title_of, groupchat.find, groupchat.parent_of = sub_title, calls.find, subsessions.parent_of
    groupchat.kids, groupchat.CLIENT = subsessions.kids_map, chat.QUN_CLIENT


def sub_state(sid: str) -> str:
    """子会话此刻在干什么：starting 还在建，failed 没建成，running 在跑（含还挂着的后台任务），idle 停着（CLI 还连着），
    gone CLI 已经收掉了（发话会续接）。ccsub ls 从线程里问，只读内存里的几张表。"""
    import chat
    if b := births.get(f"birth-{sid}"):
        if b.error:
            return "failed"
        if not b.born:
            return "starting"
    d = next((x for x in list(chat.LIVE) if x.session_id == sid and x.alive), None)
    if not d:
        return "gone"
    return "running" if d.running or d.waiting_bg() else "idle"


def sub_interim(sid: str) -> str:
    """子会话开出来时定的名字，还没写进记录的那段时间（naming.assign 记成待写，等它停下才写）先拿它显示：
    分叉把父会话的名字记录也复制过去了，不这样的话这段时间侧边栏、标签页上父子同名。不是子会话、已经写进去了是空字符串。
    开出来还没停下就升级成顶层的（ccsub up），待写的还是开出来时定的那个名字（by 是 subsession），照旧显示。"""
    got = naming.pending().get(sid) or {}
    return got.get("name", "") if got.get("by") == "subsession" or subsessions.parent_of(sid) else ""


def sub_title(sid: str) -> str:
    """会话现在的名字（汇报、ccsub ls、传话里好认）：子会话还没写进记录的名字、用户起的、记录里的。
    标签页收掉了就读记录里最近的 custom-title（以前这时返回空，CLI 收掉的分身在 ls 和汇报里都退回了任务说明开头）；
    记录也找不到才是空的，那边改用任务说明开头。读记录出错往外抛，由 subsessions._name 退回任务说明。"""
    if name := sub_interim(sid):
        return name
    tab = next((t for t in list(tabs.values()) if t.sid == sid), None)
    if tab:
        return titles.get(tab.id) or tab.session.info.get("title") or ""
    path = calls.find(sid)
    return last_custom_title(path) if path else ""


def sub_spawn(parent: str, owner: str, brief: str, fork: bool, name: str, model: str | None = None,
              effort: str | None = None, pick: str | None = None) -> str:
    """ccsub new（人设卡接口的线程里）：交给事件循环去建（spawn_child），等它登记好、交给 Birth，最多 30 秒。
    pick 是 --account 指定的号（只给子会话，见 chosen_account）。"""
    if not sub_loop:
        raise subsessions.Bad("查看器还没准备好，暂时不能分身或开子会话，过一会儿再试")
    fut = asyncio.run_coroutine_threadsafe(spawn_child(parent, owner, brief, fork, name, model=model, effort=effort, pick=pick),
                                           sub_loop)
    try:
        return fut.result(30)
    except TimeoutError:
        fut.cancel()
        raise subsessions.Bad("查看器现在太忙，30 秒内没来得及把新会话开出来。它可能过一会儿自己出现：等一两分钟用 ccsub ls 看看，还没有就再开一次") from None


async def child_check(tab: Tab, owner: str) -> str:
    """分身、开子会话之前当场做得完的检查（spawn_child 和插话分身 handoff 共用），不成立抛 subsessions.Bad；返回父会话的工作目录。"""
    if isolation.for_sid(tab.sid):
        raise subsessions.Bad("独立环境的会话不能分身、开子会话")
    cwd = await asyncio.to_thread(tab.cwd)
    if not cwd:
        raise subsessions.Bad("这个会话的记录里找不到工作目录，不能分身、开子会话")
    try:
        await asyncio.to_thread(check_paid, users.Who(owner, owner in users.ADMINS), None, tab.account)
    except HTTPException as e:
        raise subsessions.Bad(e.detail) from None
    return cwd


def child_account(me: Who, model: str | None) -> str | None:
    """不分叉的子会话用哪个号（走自动选号：它没有要复用的缓存，不必挤在父会话的号上）：
    和网页新建会话没选号时一样（default_account，这个人设成 auto 就挑此刻最宽裕的，固定了某个号就用那个号）；
    挑出来的号和要用的模型不是一家的（比如父会话用着 GPT 模型、点名要了 DeepSeek），就在那一家的号里按同一套排法挑最宽裕的。
    一个都没有是 None。要算余额，在线程里调。"""
    account = default_account(me)[0]
    family = model_family(model) if model else None
    if not family or (account and account_family(account) == family):
        return account
    ranked = web_ranked(me, users.paid_ok(me), None, family)
    return ranked[0][0] if ranked else None


def child_choices(me: Who, tab, want: str | None) -> dict:
    """ccsub 号、ccsub new --account（派活时能看号、选号，线程里调）：这个会话开子会话时能挑的号。
    范围和顺序就是自动挑号的（child_account 那一家的 web_ranked：同一家、此刻挑得到的，被封的、留给独立环境的、只给查看器账号的都不在），
    每个号的数照网页账号弹窗算（account_cells），本周用尽的单放在 out 里、按本周重置时刻排（同前端 app.js 的 sortedAccounts、acctSections）。
    返回 {family 哪一家, pick 不写 --account 时会挑的号, current 这个会话在用的号, rows 能挑的, out 本周用尽的}。"""
    pick = child_account(me, want)
    family = model_family(want) if want else account_family(base_account(pick)) if pick else "claude"
    now = time.time()
    q = quota(limit=0)
    seen = json.loads(json.dumps(q["accounts"]))   # 给这个人看的那份：别人的预定算已用、自己的在 mine（同 /api/quota）
    reserve.decorate(seen, me.name, now)
    rows, out = [], []
    for a, _ in web_ranked(me, users.paid_ok(me), None, family):
        c = account_cells(a, seen, q, now)
        (out if c["weekOut"] else rows).append(c)
    out.sort(key=lambda c: c["week_at"] or math.inf)
    return {"family": family, "pick": pick, "current": tab.account, "rows": rows, "out": out}


def account_cells(a: str, seen: dict, q: dict, now: float) -> dict:
    """一个号在网页账号弹窗里显示的那些数（static/js/quota.js 的 quotaCells，改一处要改两处），给 ccsub 号 用：
    value 5 小时那格写的（剩多少，本周不够时按本周砍过；窗口过了写「已重置」）、recent 近 30 分钟用掉多少（血条上红的那段）、
    reset_at 5 小时窗口几时重置、expires 号在那之前就到期的到期时刻、weekOnly 没有 5 小时限额（血条画本周）、
    weekOut 本周用尽（界面上写出来 1% 以内、窗口没过）、week_at 本周重置时刻；按余额计费、没有额度窗口的号只有 balance。"""
    b = base_account(a)
    snap, bal, exp = seen.get(b) or {}, (q.get("balances") or {}).get(b), (q.get("expires") or {}).get(b)
    has = lambda w: w if w and w.get("used_percentage") is not None else None   # noqa: E731
    sub = bool(bal) and bal.get("five") is not None   # 智谱这类订阅制的 API 号：余额那处存着 5 小时和本周的读数
    if sub:
        five = {"used_percentage": bal["five"], "resets_at": bal.get("five_reset") or 0}
        week = {"used_percentage": bal["week"], "resets_at": bal.get("week_reset") or 0} if bal.get("week") is not None else None
    else:
        week = has(snap.get("seven_day"))
        five = week if b in WEEK_ONLY else has(snap.get("five_hour"))
    c = {"name": a, "weekOut": False, "week_at": 0}
    if not five and not week:
        if bal:
            c["balance"] = bal.get("unavailable") or (f"余额 {bal['total']:.2f} 元" if bal.get("total") is not None else "无法查询余额")
        return c
    W = reserve.rest(week, now)   # 已过重置时刻的按满的算，扣掉别人的预定（同前端 restOf）
    if week:
        passed = bool(week.get("resets_at")) and week["resets_at"] <= now
        c["weekOut"] = not passed and math.floor(W + 0.5) <= 1   # 按界面上写出来的整数判断（同前端 Math.round）
        c["week_at"] = week.get("resets_at") or 0
    if five:
        k = None if sub else 1 if b in WEEK_ONLY else five_in_week(b)
        F = reserve.rest(five, now)
        sp = reserve.split(F, W if week and k else None, snap.get("mine"), k=k or 1)
        capped = sp["total"] < F - 0.5   # 差不到半个点就不砍（同前端）
        passed5 = bool(five.get("resets_at")) and five["resets_at"] <= now
        c["value"] = "已重置" if passed5 and not capped and not five.get("hold") \
            else f"{math.floor((sp['total'] if capped else F) + 0.5)}%"
        c["recent"] = 0 if passed5 else None if five.get("recent") is None else min(five["recent"], (five.get("cap") or 100) - F)
        c["weekOnly"] = b in WEEK_ONLY
        c["reset_at"] = five["resets_at"] if not passed5 and five.get("resets_at") else None
        c["expires"] = exp if exp and c["reset_at"] and exp < c["reset_at"] else None
    return c


def chosen_account(me: Who, tab, want: str | None, pick: str) -> str:
    """ccsub new --fresh --account（线程里调）：指定的号要在 child_choices 能挑的那份里，本周用尽的、不在里面的都拒，说清楚。"""
    ch = child_choices(me, tab, want)
    if any(c["name"] == pick for c in ch["rows"]):
        return pick
    cmd = subsessions.CLIENT
    if c := next((c for c in ch["out"] if c["name"] == pick), None):
        at = f"，{time.strftime('%m-%d %H:%M', time.localtime(c['week_at']))} 重置" if c["week_at"] else ""
        raise subsessions.Bad(f"--account {pick}：这个号本周额度已用尽{at}，换一个（`{cmd} 号` 看此刻能挑哪些）")
    raise subsessions.Bad(f"--account {pick}：不在这个会话开子会话能挑的号里（只能挑和自动挑号同一家、此刻挑得到的号），`{cmd} 号` 看能挑哪些")


def sub_accounts(sid: str, owner: str, model: str | None) -> dict:
    """ccsub 号（人设卡接口的线程里）：发命令的会话开子会话时能挑的号（child_choices），model 是 --model 点名的（号按模型分家）。"""
    tab = next((t for t in list(tabs.values()) if t.sid == sid), None)
    if not tab:
        raise subsessions.Bad("查看器这会儿找不到这个会话的标签页，过一会儿再试")
    me = users.Who(owner, owner in users.ADMINS)
    want = model or tab.model or (tab.driver.model if tab.driver else None)
    key = (owner, want, tab.account)
    # 几秒内的结果直接给：有的实验脚本定时跑 ccsub 号 看额度，好几个一起查时各算一遍（每个号都要扣一遍预定），
    # 接口会越来越慢。同一时刻只算一份，别的等它算完拿缓存
    with _sub_lock:
        now = time.monotonic()
        if (hit := _sub_cache.get(key)) and now - hit[0] < SUB_TTL:
            return hit[1]
        out = child_choices(me, tab, want)
        for k in [k for k, v in _sub_cache.items() if now - v[0] >= SUB_TTL]:
            del _sub_cache[k]
        _sub_cache[key] = (time.monotonic(), out)
        return out


SUB_TTL = 5   # ccsub 号 的结果留几秒
_sub_cache: dict = {}
_sub_lock = threading.Lock()


async def spawn_child(parent: str, owner: str, brief: str, fork: bool, name: str, at: str | None = None,
                      model: str | None = None, effort: str | None = None, pick: str | None = None) -> str:
    """在父会话下面开一个子会话（subsessions.py）：照网页新建那一套（Birth）走，权限模式、工作目录、
    可见范围、人设卡、工作设备都沿用父会话。分身（fork）连号和模型也沿用：从父会话读历史（同会话摘要的分叉），系统提示词也一样，
    缓存按号存，换了号就命中不了。不分叉的子会话照网页新建会话挑号（child_account）；模型用 model（用户点名的），没点名就跟父会话。
    思考强度不跟父会话：用 effort（AI 指定或用户点名的），没给就和网页新建会话没选强度时一样（launch_effort：
    设置里给这个模型写了就照设置，没写是实例默认的那档，两个实例都是 high）。
    at 是父会话记录里的一条（插话分身，见 handoff）：分身只读到它为止。
    只做马上能做完的检查就交给 Birth 在后台建；建没建成、停没停下都记在 subsessions 里，由 sub_tick 报回父会话。"""
    tab = next((t for t in list(tabs.values()) if t.sid == parent), None)
    if not tab:
        raise subsessions.Bad("查看器这会儿找不到这个会话的标签页，过一会儿再试")
    if effort and effort not in EFFORTS:
        raise subsessions.Bad(f"--effort {effort}：思考强度只能是 {'、'.join(EFFORTS)}")
    cwd = await child_check(tab, owner)
    me = users.Who(owner, owner in users.ADMINS)
    want = model or tab.model or (tab.driver.model if tab.driver else None)   # 网页上没选过模型就跟着父会话此刻的 CLI
    if fork:
        if pick:   # subsessions.handle 已经拦过，这里再核一次：分身沿用父会话的号
            raise subsessions.Bad(subsessions.FORK_PICK)
        account = tab.account
    else:   # --account 指定的号按 ccsub 号 列的那份核对（chosen_account），没指定照网页新建会话挑
        account = await asyncio.to_thread(chosen_account, me, tab, want, pick) if pick else \
            await asyncio.to_thread(child_account, me, want)
        if not account:
            raise subsessions.Bad(f"--model {model}：现在没有能用这个模型的号" if model else NO_ACCOUNT)
        try:   # 父会话的号在 child_check 里核过了，换了号要再核一次：限量号、余额照网页新建会话的规矩
            await asyncio.to_thread(check_paid, me, None, account)
        except HTTPException as e:
            raise subsessions.Bad(e.detail) from None
    if model and account in RELAY and model not in api_models(account):   # 点名的模型中转站没接：照实拒绝；没点名、跟着父会话的退回号的默认
        raise subsessions.Bad(f"--model {model}：{account} 只接入了 {'、'.join(api_models(account))}")
    launch = run_model(account, want)
    if not fork and (why := rates.unpriced(rates.billing_model(launch, account))):   # 点名的模型没有单价（多半是名字写错了）
        raise subsessions.Bad(f"--model {model}：{why}" if model else why)
    title = sub_title(parent) or "父会话"
    head = (f"【分身】你是从会话「{title}」分身出来的：前面的对话就是你在那边到此为止的记忆，你和那边是同一个你，只是从这里起各记各的。" if fork else
            f"【子会话】你是从会话「{title}」开出来的子会话，也是同一个你，只是不记得那边的对话，只知道下面这些。")
    text = (head + "你在那边决定交给这里做的事：\n\n" + brief + "\n\n做完用几句话说清结果。你每停下一轮，最后说的话会由查看器自动转回那边；"
            "那边也可能随时来问你这段经历里的事。用户也可能点开这里直接跟你说话，那时照用户说的做。")
    # 群聊会话（groupchat.py）：开出来的一律进群。不分叉的子会话不知道前文，记录写进第一句话（包在 groupchat.TAG 里，页面上只显示一句）；
    # 分身本来就带着父会话的上下文，从父会话附到的地方接着附
    qun = groupchat.root_of(parent)
    intro = await asyncio.to_thread(groupchat.intro, parent) if qun and not fork else None
    if qun:
        text = text.replace("你每停下一轮，最后说的话会由查看器自动转回那边；", "你每停下一轮，最后说的话会进群聊，那边和用户都看得到；")
    if intro:
        text += "\n\n" + intro[0]
    # 网页上打的标签也照搬（Birth.found 记下）：不然按标签筛侧边栏时子会话筛不出来，看着像丢了。只抄开出来那一刻的，以后各改各的
    body = NewSession(cwd=cwd, text=text, account=account, mode=tab.mode, model=want, effort=effort,
                      visible=users.share(parent)["visible"] or None, persona="", tags=list(tags.get(tab.id, [])))
    work = None
    if devices.ENABLED:   # 工作设备：父会话取消了哪些，子会话也取消哪些
        mine = await asyncio.to_thread(sshgw.targets, owner)
        try:
            work = (workdev.check([n for n in workdev.off(parent) if n in mine], mine), mine)
        except workdev.Bad as e:
            raise subsessions.Bad(str(e)) from None
    b = Birth(me, body, hostfs.Path(cwd), account, launch, tab.mode, None, work)
    b.inherit_from = parent
    if fork:
        b.fork_from, b.fork_at, b.ctx_path = parent, at, tab.session.path
    await asyncio.to_thread(subsessions.add, b.sid, parent, owner, fork, brief)   # 拉起 CLI 之前记下：它很快停下时也认得出来
    if qun:   # 进群也在拉起 CLI 之前：它的系统提示词照群聊会话写（chat.groupchat_on）
        await asyncio.to_thread(groupchat.join, b.sid, parent, fork, intro[1] if intro else None)
    try:   # 定下名字（等它停下才写进记录，在那之前 sub_interim 先拿它显示）
        naming.assign(b.sid, name)
    except HTTPException as e:
        subsessions.forget(b.sid)
        raise subsessions.Bad(f"--name {e.detail}") from None
    b.marks = [("say", time.time()), ("prepared", time.time())]
    births[b.id] = b
    asyncio.create_task(b.run())
    return b.sid


SUB_PARALLEL = 4   # 一圈里同时给几个父会话发汇报：一个要拉起 CLI、核对额度，十来秒


async def sub_tick_safe():
    """后台循环另开的任务（见 watch）：跑一圈 sub_tick，出错只记下，慢了记一笔。"""
    t0 = time.monotonic()
    try:
        await sub_tick()
    except Exception as e:
        print(f"子会话汇报发回父会话那一圈出错：{type(e).__name__}: {e}\n{traceback.format_exc()}", flush=True)
    if (total := time.monotonic() - t0) > WATCH_SLOW_SECS:
        print(f"子会话汇报一圈花了 {total:.1f} 秒（推送不受影响）", flush=True)


async def sub_tick():
    """子会话的汇报、传话回复发回去（subsessions.py）。默认等同一个父会话下的都停下了一起报（同桌面版），带了 --now 的那个停下就单独先报
    （subsessions.ready）；
    收的会话得闲着，正在干活就等它这一轮做完。拼成一条消息（subsessions.compose / compose_replies），以收的会话归属的用户的名义发进去：
    和用户发话一样核对额度、记账，它照常开一轮（同桌面版，就是一条普通的消息）。每个父会话一次发一条、汇报在先，
    不同的父会话最多 SUB_PARALLEL 个同时发；发不出去记下原因，隔一会儿再试，不丢。"""
    kids_due, replies_due = subsessions.due_parents(), subsessions.due_replies()
    for parent in list(kids_due):   # 群聊会话里按老办法攒着的汇报（开群之前停下的）改走群聊，不再另转一条（subsessions.into_qun）
        if moved := await asyncio.to_thread(subsessions.into_qun, parent, kids_due[parent]):
            if not (left := [k for k in kids_due[parent] if k not in moved]):
                del kids_due[parent]
            else:
                kids_due[parent] = left
    grouped = {k for g in list(group_pending.values()) for k in g["stopped"]}   # 额度用完一起停的：汇报并进换号通知（group_tick）
    gate_ = asyncio.Semaphore(SUB_PARALLEL)

    async def one(parent):
        if subsessions.retry_at(parent) > time.time():
            return
        kids = [] if parent in group_pending else subsessions.ready(parent, [k for k in kids_due.get(parent, []) if k not in grouped])
        rids = [] if kids else replies_due.get(parent, [])
        if not kids and not rids:
            return
        owner = users.owner_of(parent)
        if not owner:
            subsessions.drop_due(parent, "没有主人，不知道以谁的名义发")
            return
        async with gate_:
            tab = next((t for t in list(tabs.values()) if t.sid == parent), None)
            if not tab:
                path = await asyncio.to_thread(calls.find, parent)
                if not path:
                    subsessions.drop_due(parent, "的记录找不到了")
                    return
                tab = await open_tab_async(path, False)
            if (tab.driver and tab.driver.running) or tab.prep or tab.speak_lock.locked() or tab.say_lock.locked():
                return   # 正在干活、或者正有话在交：等它这一轮做完
            upto = time.time()
            try:
                await speak(tab, users.Who(owner, owner in users.ADMINS),
                            await asyncio.to_thread(subsessions.compose, kids) if kids
                            else await asyncio.to_thread(subsessions.compose_replies, rids),   # 都带号和额度，要算估计
                            watch="report" if kids else "reply", ctx={"kids": kids} if kids else {"rids": rids})
            except HTTPException as e:
                subsessions.failed(parent, e.detail)
                return
            if kids:
                subsessions.reported(kids, parent, upto)
                report_seen(kids, upto)
            else:
                subsessions.replied(rids, parent)

    async def one_safe(parent):   # 一个父会话出错不连累别的
        try:
            await one(parent)
        except Exception as e:
            print(f"子会话汇报发回 {parent} 出错：{type(e).__name__}: {e}\n{traceback.format_exc()}", flush=True)

    await asyncio.gather(*(one_safe(p) for p in {**kids_due, **replies_due}))
    await qun_wake_tick()


async def qun_wake_tick():
    """群聊会话（groupchat.py）：嵌套会话的汇报进群后 WAKE_AFTER 秒用户都没说话（带 --now 的马上），父会话闲着就叫醒它一次。
    它干活时群里的汇报已经附进去了就不叫（wake_take 返回空）；正在干活、有话正在交就等下一圈。发不出去（额度拦下）放回去，过一会儿再试。"""
    for parent in await asyncio.to_thread(groupchat.due_wakes):
        owner = users.owner_of(parent)
        tab = next((t for t in list(tabs.values()) if t.sid == parent), None)
        if not tab:
            path = await asyncio.to_thread(calls.find, parent)
            if not path or not owner:
                await asyncio.to_thread(groupchat.wake_take, parent)   # 记录没了、没有归属的用户：叫不了，清掉
                continue
            tab = await open_tab_async(path, False)
        if (tab.driver and tab.driver.running) or tab.prep or tab.speak_lock.locked() or tab.say_lock.locked():
            continue
        since = time.time()
        text = await asyncio.to_thread(groupchat.wake_take, parent)
        if not text:
            continue
        try:
            await speak(tab, users.Who(owner, owner in users.ADMINS), text, watch="qun", ctx={"since": since})
        except HTTPException as e:
            print(f"群聊会话叫醒 {parent} 没发出去：{e.detail}（过一会儿再试）", flush=True)
            await asyncio.to_thread(groupchat.wake_back, parent, since)


# ---------- 传话（ccsub say，subsessions.py） ----------

RELAY_WAIT = 35   # ccsub say 最多等查看器把话交给对方多少秒（客户端等 40 秒；对方 CLI 收掉了要先拉起来）
RELAY_SLACK = 5   # 交出去以后等它进记录（say_confirm），给 RELAY_WAIT 留的余量：等过头了 sub_relay 会当成没传


def sub_relay(sender: str, owner: str, prefix: str, text: str, force: bool, now: bool = False, wait: bool = False) -> str:
    """ccsub say（人设卡接口的线程里）：交给事件循环去过四关、发出去（relay），最多等 RELAY_WAIT 秒。"""
    if not sub_loop:
        raise subsessions.Bad("查看器还没准备好，暂时不能传话，过一会儿再试")
    fut = asyncio.run_coroutine_threadsafe(relay(sender, owner, prefix, text, force, now, wait), sub_loop)
    try:
        return fut.result(RELAY_WAIT)
    except TimeoutError:
        fut.cancel()
        raise subsessions.Bad(f"查看器 {RELAY_WAIT} 秒还没把话交过去（对方可能正在启动），这次算没传，过一会儿再传") from None


def relay_target(me: Who, sender: str, prefix: str) -> tuple[str, Path]:
    """传话的对象（在线程里调）：按编号开头在这个人看得到的会话里找，再核对能不能往里发话，和网页上发话一样（used_tab）。
    看不到的会话当成没有，不透露别人有哪些会话。"""
    roots = list(project_roots(me))
    snap = calls.snapshot(roots)
    hits = {sid: root / rel for root in roots for sid, rel in (snap.mains.get(str(root)) or {}).items()
            if sid.startswith(prefix) and users.can_see(me, sid)}
    if not hits:
        raise subsessions.Bad(f"找不到编号以 {prefix} 开头、你看得到的会话（分身、子会话的编号在 ccsub ls 里，别的会话从回忆里来）")
    if len(hits) > 1:
        raise subsessions.Bad(f"编号以 {prefix} 开头的会话不止一个，多写几位")
    sid, path = hits.popitem()
    if sid == sender:
        raise subsessions.Bad("这就是你自己所在的会话，不用传话")
    if users.is_archived(sid):
        raise subsessions.Bad(users.archived_why(sid))
    if workflows.is_run(sid):
        raise subsessions.Bad("那是工作流的记录，不能往里传话")
    if isolation.for_sid(sid):
        raise subsessions.Bad("那是独立环境的会话，不能往里传话")
    if why := users.use_why(me, sid):
        raise subsessions.Bad(why)
    return sid, path


def move_target(user: str, prefix: str, caller: str) -> tuple[str, str]:
    """ccsub up、pull 要动的会话（subsessions.move_target，在人设卡接口的线程里调）：按编号开头在这个人看得到的会话里找（看不到的当成没有，同 relay_target），
    刚开出来、记录还没写下的子会话也算（ccsub new 紧接着 up，快照里还没有它）。这是改它挂在哪里、汇报转给谁，一家子归档也跟着变，
    所以和归档一样只有会话归属的用户和查看器账号能做（users.archive_why），公开的、分享来的不行；归档的、工作流的、独立环境的不认。
    返回 (会话编号, 名字)。"""
    me = group_who(user)
    if isolation.for_sid(caller):
        raise subsessions.Bad("独立环境的会话不能升级或拉进来别的会话")
    roots = list(project_roots(me))
    snap = calls.snapshot(roots)
    hits = {sid for root in roots for sid in (snap.mains.get(str(root)) or {}) if sid.startswith(prefix) and users.can_see(me, sid)}
    hits |= {k for k in subsessions.kids_map() if k.startswith(prefix) and users.can_see(me, k)}
    if not hits:
        raise subsessions.Bad(f"找不到编号以 {prefix} 开头、你看得到的会话（分身、子会话的编号在 ccsub ls 里，别的会话从回忆里来）")
    if len(hits) > 1:
        raise subsessions.Bad(f"编号以 {prefix} 开头的会话不止一个，多写几位")
    sid = hits.pop()
    if users.is_archived(sid):
        raise subsessions.Bad(users.archived_why(sid, f"要用先取消归档（`{groups.CLIENT} unarchive {prefix}`，用户明确要求时才做）"))
    if workflows.is_run(sid):
        raise subsessions.Bad("那是工作流的记录，不是会话")
    if isolation.for_sid(sid):
        raise subsessions.Bad("那是独立环境的会话，不能升级或拉进来")
    owner = users.owner_of(sid)
    if owner != user and not me.admin:
        raise subsessions.Bad(("这个会话没有主人，只有查看器账号" if owner is None else f"这是 {owner} 的会话，只有 {owner} 和查看器账号") + "能升级或拉进来")
    try:
        title = sub_title(sid)
    except OSError:
        title = ""
    return sid, title


def heat_last(path: Path) -> dict | None:
    """主会话最后一次调用（heat.judge 要的 last），在线程里调：和预测拦截（reserve.next_cost）取的是同一次（reserve.latest_call），
    时刻也是调用表里记的那个，两边判缓存接不接得上才是同一个结果。没调用过是 None；读不了抛 OSError、ValueError。"""
    with calls._lock:   # file_calls 的缓存不是线程安全的（同 reserve.next_cost）
        table = dict(calls.file_calls(path))
    got = reserve.latest_call(table)
    if not got:
        return None
    mid, c = got
    if not c.get("ts") or (end := api_calls.stamp(c["ts"])) is None:
        raise ValueError(f"记录里最后一次调用的时刻读不出来：{c.get('ts')!r}")
    was = api_calls.INDEX.account(mid)
    # 之后压缩过上下文：heat.judge 按压缩后的大小算（reserve.compact_after，和预测拦截同一套）
    cp = reserve.compact_after(path, table, end)
    # 改过上下文（上下文管理，ctxedit.edit_after）：缓存接不上；系统部分照压缩那样拿第一次请求的上下文近似（reserve.next_cost 同一套）
    ed = ctxedit.edit_after(Path(path).stem, end)
    if ed:
        first = next(iter(table.values()), None)
        ed["base"] = sum(first["use"].get(k) or 0 for k in ("in", "cw", "cr")) if first else reserve.SYSTEM_GUESS
    return {"end": end, "use": c.get("use") or {}, "model": c.get("model") or "", "account": was and base_account(was),
            **({"compact": list(cp)} if cp else {}), **({"edit": ed} if ed else {})}


def heat_short(payer: str | None, account: str, model: str | None, path: Path, now: float) -> str:
    """号够不够接着说一句「收到」（预测拦截那一套：此刻能用的，和下一次请求按缓存命中估的花费比）。
    不够返回说明（接着用得换号，换号就是整段重写），够、不知道额度（没查到过读数的号不拦，这里也不算冷）是空字符串。"""
    if account in BANNED:
        return f"号 {account} 已经不能用了，接着用得换号"
    if cooling_until(account) > now:
        return f"号 {account} 刚被上游报了额度用完，接着用得换号"
    sp, _ = room_for(payer, account, now)
    if sp is None:
        return ""
    cost, _ = reserve.next_cost(path, account, model, heat.SAY_TOKENS * reserve.BYTES_PER_TOKEN)
    if cost <= sp["total"]:
        return ""
    return f"号 {account} 的{'本周' if sp['weekBound'] else ' 5 小时'}额度不够了，接着用得换号"


def heat_of(path: Path, account: str | None, payer: str | None, now: float | None = None,
            table: dict | None = None, model: str | None = None) -> dict:
    """现在给这个会话说一句「收到」要花多少、冷还是热（heat.judge），在线程里调。account、model 是它现在选的号和模型（不知道是 None），
    payer 是会话归属的用户（号够不够按他能用的算，和发话时的拦截是同一个数；None 是不问）。缓存接得上才问号够不够（已经冷了就不用问）。"""
    now = time.time() if now is None else now
    last = heat_last(path)
    acc = account and base_account(account)
    short = ""
    if last and payer and (on := acc or last["account"]) \
            and not reserve.cache_miss(last["end"], last["model"], last["account"], acc, model, now):
        short = heat_short(payer, on, model, path, now)
    return heat.judge(last, acc, now, short, table, model)


def tab_heat(tab) -> dict:
    """一个开着的标签页的冷热：按它现在选的号和模型（和发话时预测拦截看的是同一个号、同一个模型），会话归属的用户付钱。"""
    return heat_of(tab.session.path, tab.account, users.owner_of(tab.sid), model=tab.model)


def sub_warmth(sid: str) -> dict | None:
    """ccsub ls 每一行的冷热（人设卡接口的线程里）：标签页开着就看它现在选的号和模型，没开就看记下的号。记录还没有（没建成）的是 None。"""
    tab = next((t for t in list(tabs.values()) if t.sid == sid), None)
    if tab:
        return tab_heat(tab)
    path = calls.find(sid)
    if not path:
        return None
    return heat_of(path, accounts.get(tab_id(path)), users.owner_of(sid))


HEAT_GAP = 30   # 后台每隔这么多秒把最近一小时动过的会话的冷热算一遍（heat_tick）
heat_now: dict[str, dict] = {}   # 会话编号 → heat_of 的结果加 account：侧边栏、状态点那一问直接拿，不在请求里算号够不够
heat_err = ""   # 上一趟 heat_scan 出的错（同一个错只说一次）


def heat_scan() -> dict[str, dict]:
    """最近一小时（加一圈的余量）动过的会话各算一遍冷热，在线程里跑。再早的会话最后一次调用早过了时效，一定是冷的，
    谁要用谁按时效自己算（side_heat、回忆）。工作流记录、独立环境、归档的不算（归档的谁都用不了，算进去重启前的提醒就多报了）；
    单个会话算不出来记下原因，不当成冷热。"""
    now = time.time()
    table = rates.load(price=True)
    roots = list(project_roots())
    snap = calls.snapshot(roots)
    chosen = {t.sid: (t.account, t.model) for t in list(tabs.values())}
    out: dict[str, dict] = {}
    for root in roots:
        base = str(root).rstrip("/") + "/"
        for sid, rel in (snap.mains.get(str(root)) or {}).items():
            st = snap.stats.get(base + rel)
            if not st or st[1] < now - heat.RECENT - HEAT_GAP or workflows.is_run(sid) or isolation.for_sid(sid) or users.is_archived(sid):
                continue   # 最后一次调用结束不会晚于文件最后修改的时候
            path = root / rel
            account, model = chosen.get(sid) or (accounts.get(tab_id(path)), None)
            try:
                out[sid] = {**heat_of(path, account, users.owner_of(sid), now, table, model), "account": account and base_account(account)}
            except Exception as e:
                out[sid] = {"err": f"{type(e).__name__}: {e}"}
    return out


async def heat_tick():
    """后台循环隔 HEAT_GAP 秒调一次（另开任务，推送不等它）：算好放进 heat_now，完整模式再存进数据目录（heat.FILE），
    回忆和重启前的提醒（heat_report.py）读那份。只读实例不写数据目录。"""
    global heat_now, heat_err
    try:
        got = await asyncio.to_thread(heat_scan)
    except Exception as e:   # 这一趟没算成：留着上一趟的（侧边栏照旧），同一个错只说一次
        if f"{e}" != heat_err:
            heat_err = f"{e}"
            print(f"算会话冷热那一圈出错：{type(e).__name__}: {e}\n{traceback.format_exc()}", flush=True)
        return
    heat_err = ""
    heat_now = got
    if not config.readonly:
        diskq.rewrite(DATA / heat.FILE, json.dumps({"ts": time.time(), "sessions": got}))


# ---------- 挑号：各号上的会话、冷了的会话下次用哪个号、等重置（推荐规则） ----------
ROUTE_GAP = 60   # 后台每隔这么多秒重算一次各号上有哪些会话（route_scan）和输入框上显示的下次用哪个号（next_pick）
WAIT_SLACK = 30  # 等重置：过了原号窗口重置这么多秒再看原号（重置时刻一过，读数按满的算，见 reserve.rest）
route_errs: set[str] = set()   # 挑号这块已经说过的出错（同一个错只说一次）


def route_note(msg: str):
    if msg not in route_errs:
        route_errs.add(msg)
        print(msg, flush=True)


def route_scan() -> tuple[dict, dict]:
    """最近 12 小时动过的主会话，按最后一次主线调用的号归到那个号上（route_load、route_last），在线程里跑。
    挑号时号上这些会话的预计用量按各自闲了多久查表（routing.need）。工作流记录、独立环境、归档的不算（同 heat_scan）；
    最后一次调用认不出是哪个号的（终端里直接开的会话）不算。单个会话读不出来跳过并记一笔：少算一个会话只让挑号偏乐观一点。"""
    now = time.time()
    roots = list(project_roots())
    snap = calls.snapshot(roots)
    load: dict[str, list[tuple[str, float]]] = defaultdict(list)
    last: dict[str, float] = {}
    for root in roots:
        base = str(root).rstrip("/") + "/"
        for sid, rel in (snap.mains.get(str(root)) or {}).items():
            st = snap.stats.get(base + rel)
            if not st or st[1] < now - routing.LOAD_SECS - ROUTE_GAP or workflows.is_run(sid) \
                    or isolation.for_sid(sid) or users.is_archived(sid):
                continue   # 最后一次调用结束不会晚于文件最后修改的时候
            try:
                got = heat_last(root / rel)
            except (OSError, ValueError) as e:
                route_note(f"[挑号] 会话 {sid} 读不出最后一次调用，没算进号上的会话：{e}")
                continue
            if got and got["account"] and now - got["end"] < routing.LOAD_SECS:
                load[got["account"]].append((sid, got["end"]))
                last[sid] = got["end"]
    return dict(load), last


def next_pick(tab: Tab, paid: dict) -> str | None:
    """所见即所得的挑号：缓存已经接不上的会话（过了时效、压缩过、现在的号额度不够了……heat.judge 说冷了的），
    下次发话换到哪个号。后台每 ROUTE_GAP 秒挑一次，输入框上显示的就是它，发话时照它换（hand_over），不再另挑；不换是 None。
    热着的会话留在原号（原号接不了时照旧由预测拦截那一关切号）；用户自己点过号、还没发话的不挑（manual_pick）；
    发话的人关了自动切号的、分身（may_switch）、没有归属用户的、GPT 号和 API 号上的会话都不挑。按会话归属的用户的设置挑（default_account），
    和压缩后重新挑号（compact_pick）同一个规矩。paid 是这一趟里各人的 paid_ok（要算余额，同一个人只算一次）。在线程里调。"""
    if tab.manual_pick or tab.prep or (tab.driver and tab.driver.running):
        return None
    acc = tab.account
    if acc in API_ENTRIES or not plain_sub(acc) or workflows.is_run(tab.sid) or users.is_archived(tab.sid):
        return None
    owner = users.owner_of(tab.sid)
    if users.MULTI and not owner:
        return None
    me = Who(owner, owner in users.ADMINS) if users.MULTI else users.MASTER
    if not may_switch(me, tab.sid) or users.use_why(me, tab.sid):
        return None
    h = heat_now.get(tab.sid)
    h = heat.aged(h, time.time()) if h else tab_heat(tab)   # 最近一小时没动过的会话后台没算，当场算（一定是冷的）
    if "err" in h or h.get("warm") or h.get("ago") is None:
        return None
    if owner not in paid:
        paid[owner] = users.paid_ok(me, tab.sid)
    to, _ = default_account(me, paid[owner], "private" if isolation.for_sid(tab.sid) else None, tab.sid)
    if not to or to == acc or account_family(to) != account_family(acc):
        return None
    return to


def route_preview():
    """开着的会话各挑一次下次用哪个号（next_pick），在线程里跑。单个会话挑不出来记下原因，照旧显示原来的号。"""
    paid: dict = {}
    for tab in list(tabs.values()):
        try:
            tab.next_account = next_pick(tab, paid)
        except Exception as e:
            tab.next_account = None
            route_note(f"[冷了重新挑号] 会话 {tab.sid} 挑下次用哪个号时出错：{type(e).__name__}: {e}")


async def route_tick():
    """后台循环隔 ROUTE_GAP 秒调一次（另开任务，推送不等它）：先算各号上的会话，再给开着的会话挑下次用哪个号。只读实例不挑号。"""
    global route_load, route_last
    if config.readonly:
        return
    try:
        route_load, route_last = await asyncio.to_thread(route_scan)
        await asyncio.to_thread(route_preview)
    except Exception as e:   # 这一趟没算成：留着上一趟的，同一个错只说一次
        route_note(f"算挑号那一圈出错：{type(e).__name__}: {e}\n{traceback.format_exc()}")


def wait_reset(tab: Tab, me: Who, paid_ok: bool, target: str) -> float | None:
    """等重置：当前的号 5 小时满了、本周没满，主会话缓存在这个号上、
    而且撑得到它的窗口重置（离重置不到一小时，到那时还没过缓存时效），要换去的号 target 作废压力又不到 0.3 倍满速
    （它的额度晚点用也不会白白作废）时，这次先不换号、等原号重置：换过去要整段重写，等的话缓存还热着，一分不多花。
    返回原号窗口重置的时刻；不等是 None。在线程里调（要读额度和调用表）。"""
    acc, now = base_account(tab.account), time.time()
    if acc in WEEK_ONLY or acc in API_ENTRIES or not plain_sub(acc):
        return None
    sp, snap = room_for(users.owner_of(tab.sid), acc, now)
    if sp is None or sp["weekBound"]:
        return None   # 没查到读数的、本周额度不够的（等 5 小时窗口重置也没用）不等
    at = (snap.get("five_hour") or {}).get("resets_at") or 0
    if not now < at <= now + 3600:
        return None
    last = heat_last(tab.session.path)
    if not last or last["account"] != acc \
            or reserve.cache_miss(last["end"], last["model"], last["account"], acc, tab.model, at):
        return None
    rows = route_rows(me, paid_ok, "private" if isolation.for_sid(tab.sid) else None, account_family(acc), tab.sid)
    row = next((r for r in rows if r["account"] == base_account(target)), None)
    if row is None or row["U"] >= routing.RHO * routing.FULL * plan_scale(row["account"]):   # 满速按那个号自己的满额（Max 5x 是 Pro 的五倍）
        return None
    return at


def wait_text(until: float) -> str:
    """等重置时给用户看的那句话（发话被退回时显示）：只说要等多久、为什么值得等，不讲挑号的机制。"""
    m = max(1, math.ceil((until - time.time()) / 60))
    return f"这个号的 5 小时额度 {m} 分钟后恢复，到时候再发不用把上下文重新写一遍；着急的话可以在右下角换一个号再发"


HEAT_SIDE = ("warm", "kind", "until", "yuan", "cold", "ctx")   # 给侧边栏的几项（前端 sessions.js 的 sideCold、heatNote）


def side_heat(path: Path, mtime: float, table: dict, now: float) -> dict:
    """侧边栏卡片上的冷热（{heat: …}）：最近一小时动过的用后台算好的（heat_now，含号够不够），更早的按时效算（一定冷了，只要算冷了花多少）。
    API 会话、刚动过后台还没算到、算不出来的都不给（前端照常显示，不当成冷）。"""
    if str(path).startswith("api-session/"):
        return {}
    if h := heat_now.get(users.sid_of(path)):
        if "err" in h:
            return {}
        h = heat.aged(h, now)
    elif mtime >= now - heat.RECENT - HEAT_GAP:
        return {}
    else:
        try:
            h = heat_of(path, accounts.get(tab_id(path)), None, now, table)
        except (OSError, ValueError):
            return {}
    if h.get("ago") is None:   # 还没调用过：没有缓存可言
        return {}
    return {"heat": {k: h.get(k) for k in HEAT_SIDE}}


def side_heat_map(me: Who) -> dict[str, dict]:
    """状态点那一问（/api/side/status）顺带给的：自己名下最近动过的会话的冷热，号用完、冷热变了侧边栏几秒内跟上。"""
    return side_heat_many({me.name: me})[me.name]


def side_heat_many(whos: dict) -> dict:
    """好几个人的 side_heat_map 一起算：人名 → 冷热表，每人的结果和单独调 side_heat_map 一样。
    冷热表只过一遍、每个会话只查一次归属的用户，推送那一趟（side_feed_msgs）连着好几个人也不每人各过一遍（见 side_states_many）"""
    now, out = time.time(), {name: {} for name in whos}
    for sid, h in list(heat_now.items()):
        if "err" in h or h.get("ago") is None:
            continue
        if (o := users.owner_of(sid)) not in out or not users.can_see(whos[o], sid):
            continue
        a = heat.aged(h, now)
        out[o][sid] = {k: a.get(k) for k in HEAT_SIDE}
    return out


def sub_quota(sid: str) -> dict | None:
    """ccsub ls、汇报里写的号和额度（线程里调）：会话现在选的号，剩多少照预测拦截的算法（最近一次读数加上之后的估算），
    和拦不拦用同一个数。不知道选了哪个号是 None。"""
    tab = next((t for t in list(tabs.values()) if t.sid == sid), None)
    path = None if tab else calls.find(sid)
    account = tab.account if tab else (accounts.get(tab_id(path)) if path else None)
    if not account:
        return None
    now, acc = time.time(), base_account(account)
    snap = quota(limit=0)["accounts"].get(acc) or {}
    tables = estimate_tables(acc, now) if snap else {}   # 要读会话记录，在拿锁之前读好（同 room_for）
    with reserve._lock:
        est5, estW = estimated(acc, snap, now, tables) if snap else (0.0, 0.0)
    live = lambda w: w["resets_at"] if (w or {}).get("resets_at") and w["resets_at"] > now else None   # noqa: E731
    return {"account": account, "five": None if acc in WEEK_ONLY else reserve.rest(snap.get("five_hour"), now, est5),
            "week": reserve.rest(snap.get("seven_day"), now, estW),
            "five_reset": None if acc in WEEK_ONLY else live(snap.get("five_hour")), "week_reset": live(snap.get("seven_day"))}


async def relay(sender: str, owner: str, prefix: str, text: str, force: bool, now: bool = False, wait: bool = False) -> str:
    """ccsub say：过四关再以传话会话归属的用户的名义发进去（包在 subsessions.RELAY_TAG 里）。
    ① 网页上能不能往那个会话里发话（relay_target）；② 对方缓存冷了、要整段重写的先拒，加 --force 才发（传话只许小写入）；
    ③ 额度照网页发话核对（speak），不加 --force 也不自动换号（换号就是整段重写）；④ 对方 CLI 收掉了，speak 交话时拉起来。
    对方这一轮停下时最后的话由 sub_tick 转回来（subsessions.add_relay 记下）；带了 now（--now）、对方是自己的分身、子会话的，
    它这一轮停下就单独先报，不等别的（subsessions.mark_now）。
    wait（--wait）：回话末尾带 subsessions.wait_mark，ccsub 照它原地等对方这一轮停下（自己的分身、子会话同时打上 --now 的标记，等不到时退回它）。"""
    t_in = time.monotonic()
    me = users.Who(owner, owner in users.ADMINS)
    sid, path = await asyncio.to_thread(relay_target, me, sender, prefix)
    tab = next((t for t in list(tabs.values()) if t.sid == sid), None) or await open_tab_async(path, False)
    name = sub_title(sid) or "没有名字的会话"
    if not force:
        try:
            w = await asyncio.to_thread(tab_heat, tab)
        except (OSError, ValueError) as e:
            raise subsessions.Bad(f"没传：估不出会话「{name}」的缓存冷热（{e}）；确实要传（用户明确要了）就加 --force") from None
        # 号不够的不看上下文大小：不加 --force 不换号，发过去也是被额度拦下；加了才换号，换号就是整段重写
        if not w["warm"] and (w["kind"] == "quota" or w.get("write", w["ctx"]) > subsessions.RELAY_FREE):
            raise subsessions.Bad(f"没传：会话「{name}」冷了（{w['why']}），这句话会让它把约 {heat.kilo(w.get('write', w['ctx']))} 上下文重新写入缓存，"
                                  f"约 {heat.money(w['yuan'])}。传话只该引起几 K 的写入：确实要传（用户明确要了）就加 --force 再传"
                                  f"{'（加了才照网页发话的规矩换号）' if w['kind'] == 'quota' else ''}；要接着它的事做，不如从你这里重新分身，或者用回忆读它说过的话")
    busy = bool(tab.driver and tab.driver.running)
    rid = await asyncio.to_thread(subsessions.add_relay, sid, sender, owner, name)
    flag = (now or wait) and not rid   # 自己的分身、子会话（add_relay 不记）：先标上，免得它这一轮停得比标记还快
    since = await asyncio.to_thread(subsessions.mark_now, sid) if flag else 0.0
    # 父会话追问自己的子会话：又是父会话引起的轮次，停下照常汇报（用户之前自己点进去说过话的，不再算用户的，见 subsessions.user_drove）
    mine = subsessions.parent_of(sid) == sender
    was_user = await asyncio.to_thread(subsessions.parent_drove, sid) if mine else False
    said = subsessions.relay_text(sub_title(sender) or "另一个会话", sender, text, parent=mine,
                                  pulled=mine and subsessions.is_pulled(sid))
    at = time.time()
    if rid:   # 确认进了对方记录以前，它停下的那一轮不算回话（subsessions.relay_sent）
        await asyncio.to_thread(subsessions.relay_sent, rid, said, at)
    try:
        await speak(tab, me, said, switch=force, watch="relay", ctx={"rid": rid})
    except (HTTPException, asyncio.CancelledError) as e:   # CancelledError：等太久、sub_relay 不等了，当成没传，免得把它以后哪一轮的话当回话转回来
        subsessions.drop_relay(rid)
        if flag:
            subsessions.unmark_now(sid)
        if was_user:
            subsessions.user_drove(sid)
        if isinstance(e, HTTPException):
            raise subsessions.Bad(f"没传过去：{e.detail}") from None
        raise
    # 交给 CLI 不等于收下了（会被提交前的钩子扔掉，见 say_watch）：空闲的在剩下的时间里等它进记录，等到了才说「传过去了」；
    # 正在干活的要等这一轮做完才收下，不等。没等到的由 say_watch 接着看，没收下会自动重发，最终没送到报回来
    got = not busy and await say_confirm(tab, said, at, RELAY_WAIT - RELAY_SLACK - (time.monotonic() - t_in))
    if got and rid:
        await asyncio.to_thread(subsessions.relay_landed, rid)
    who = f"会话 {sid[:8]}「{name}」"
    if got:
        head = f"传过去了：{who}收下了，开始了新的一轮"
    elif busy:
        head = f"交给它了：{who}正在干活，这句排在它的队列里，等这一轮做完才收下；没收下会自动重发，最终没送到会报回给你"
    else:
        head = f"交给它了，还没确认收下：{who}还没把这句写进记录（查看器忙的时候要等半分钟以上）；没收下会自动重发，最终没送到会报回给你"
    if wait:
        return (f"{head}；带了 --wait：ccsub 停在这里等它这一轮停下，把它最后说的话直接打出来，这一轮不再另外转回。\n"
                + (subsessions.wait_mark("relay", rid) if rid else subsessions.wait_mark("child", sid, since)))
    if rid:   # 传话回复本来就是对方停下就转回，--now 只管自己的分身、子会话
        back = "它这一轮停下时最后说的话会自动转回给你" + ("（它不是你开的分身、子会话，回话本来就停下就转回，--now 用不着）" if now else "")
    else:
        back = "那是你自己开出的，" + ("带了 --now，那边这一轮停下就单独先转回来" if now else "那边停下时照常转回来（等你名下的都停下再一起报）")
    return (head
            # 传完再说的话那边看不到，跟这件活有关的应在传之前说完，传完就不再提；无关的照常说
            + f"；{back}。传完就不再提这件活（那边看不到，说了没用），跟它无关的话照常说。\n")


ENTRY_SDK, ENTRY_CLI = calls.ENTRY_SDK, calls.ENTRY_CLI   # 一样长，原地换不改文件长度；调用表、花费比对开头时不把它当改写（calls.head_key）


async def mark_as_cli(path: Path, d: Driver):
    """CLI 的 /resume 列表会藏起开头入口标记是 sdk-cli、sdk-py 的会话，网页新建的会话在终端里就看不到。
    CLI 在非交互模式下不认 CLAUDE_CODE_ENTRYPOINT=cli，只好等第一轮结束后，把记录里的 sdk-cli
    原地换成等长的 cli 写法（冒号后补空格，还是合法 JSON）。文件长度不变，CLI 同时往末尾追加也不受影响。"""
    while d.alive and d.running:
        await asyncio.sleep(1)
    try:
        with hostfs.Path(path).open("r+b") as f:
            data = f.read()
            at = data.find(ENTRY_SDK)
            while at >= 0:
                f.seek(at)
                f.write(ENTRY_CLI)
                at = data.find(ENTRY_SDK, at + 1)
    except OSError:
        pass


def remember_account(tab: Tab, account: str):
    private_call(isolation.check_account, isolation.for_sid(tab.sid), account)
    tab.account = accounts[tab.id] = account
    diskq.rewrite(ACCOUNTS_FILE, json.dumps(accounts))


async def saved(fut, what: str):
    """等写盘线程把用户的选择写进文件（diskq.rewrite_wait）：存不下来要说出来，否则释放或重启后会悄悄变回去；
    等的是线程，事件循环照常跑（磁盘慢时同步写这一下卡过 7 秒）。"""
    try:
        await asyncio.wrap_future(fut)
    except OSError as e:
        raise HTTPException(500, f"{what}保存失败：{e}")


async def remember_mode(tab: Tab, mode: str):
    tab.mode = modes[tab.id] = mode
    await saved(diskq.rewrite_wait(MODES_FILE, json.dumps(modes)), "权限模式")


def remember_effort(tab: Tab, rec: dict | None):
    """rec 是 {effort 哪档, t 什么时候定的, on 从什么时候起 CLI 真的按它跑（还没有是 None）}，None 是不指定（见 Tab.sync_effort）。
    内存里当场改好；返回写盘的 Future，异步的地方交给 saved 等它，存不下来就报出来，否则会悄悄变回 CLI 自己的设置。"""
    tab.effort = rec["effort"] if rec else None
    if rec:
        efforts[tab.id] = rec
    else:
        efforts.pop(tab.id, None)
    return diskq.rewrite_wait(EFFORTS_FILE, json.dumps(efforts))


class EffortBody(BaseModel):
    effort: str | None = None   # None：不指定，按 CLI 自己的设置


@app.post("/api/tabs/{tid}/effort", dependencies=[Depends(full_only)])
async def set_effort(tid: str, body: EffortBody, me: Who = Depends(who)):
    """换网页对话的思考强度。CLI 连着就替用户发一句 /effort，不收掉 CLI（后台任务也不会跟着没了）：
    CLI 空着时当场执行，下一次请求起生效；Claude 正在回复时，这句排到这一轮结束才执行（不会当成插话交给 Claude，
    这一轮剩下的请求还是旧档，实测过），所以 Claude 干活时也能换。
    没连着的，下次发话带着 --effort 起来。用上之前面板上灰着（chat_state 的 effortPending）。"""
    if body.effort is not None and body.effort not in EFFORTS:
        raise HTTPException(400, f"不支持该思考强度：{body.effort}")
    tab = used_tab(tid, me)
    d = tab.driver if tab.driver and tab.driver.alive else None
    if body.effort is None:
        # 不指定、回到 CLI 自己的设置：/effort 说不出这个意思（auto 不是一回事），只能像以前一样收掉 CLI 另起
        if d and d.running:
            raise HTTPException(409, "Claude 正在运行，请在本轮结束后恢复 Claude Code 的默认设置")
        await saved(remember_effort(tab, None), "思考强度")
        # 连着的 CLI 起来时带的就是不指定时该带的那档（设置没写时的默认档，见 launch_effort），就不用另起
        if d and d.effort != launch_effort(None, tab.account, isolation.for_sid(tab.sid), tab.model):
            tab.drop_driver()
        return tab.brief()
    await saved(remember_effort(tab, {"effort": body.effort, "t": time.time(), "on": None}), "思考强度")
    # 快照在发 /effort 之前取：CLI 空着时执行这句只要一眨眼，但发出去那一下驱动算「在跑」，
    # 页面会闪一下「Claude 正在回复」，说明也会写错
    brief = tab.brief()
    if d:
        d.effort_to(body.effort)   # CLI 要是没等到执行这句就没了，自己续接时也带上新的这档
        d.send(f"/effort {body.effort}")
    return brief


class AccountBody(BaseModel):
    account: str


@app.post("/api/tabs/{tid}/account", dependencies=[Depends(full_only)])
async def set_account(tid: str, body: AccountBody, me: Who = Depends(who)):
    """换网页对话用的账号。CLI 进程启动后就换不了号，所以要把连着的 CLI 收掉，下次发话用新号续接；
    Claude 正在干活时不让换，免得把这一轮掐断。此刻付不起的限量号照样能选（选号不花钱），
    发话、连 CLI 时 check_paid 才拦。"""
    check_web_account(body.account)
    if body.account not in ACCOUNTS or hidden_from(me, body.account):
        raise HTTPException(400, f"账号不存在：{body.account}")
    if body.account in BANNED:
        raise HTTPException(400, f"{body.account} {BANNED[body.account]}，无法使用")
    tab = used_tab(tid, me)
    if (d := tab.driver) and d.running:
        raise HTTPException(409, "Claude 正在运行，请在本轮结束后切换账号")
    old = tab.account
    remember_account(tab, body.account)
    tab.manual_pick, tab.next_account = True, None   # 用户自己点的号：下一句就用它，不再替他挑（发过话就清掉，见 hand_over）
    lost, dropped = [], False
    if d and getattr(d, "entry_account", d.account) != body.account:
        dropped = True
        # 后台任务是旧 CLI 的子进程，收掉就跟着没了（见 bg_lost 上面的说明）：记在标签页上，下一句交话时告诉 Claude（hand_over 的 connect 那里），
        # 不然它会一直等那条不会来的结束通知。约好的叫醒交给下一个 CLI，同自动切号
        lost = bg_lost(d)
        tab.lost_bg = getattr(tab, "lost_bg", []) + lost
        tab.drop_driver(keep_wakes=True)
    if old != body.account:
        # 手动换号原来一个字都不记，事后分不清是谁换的，只能靠调用记录推
        cli = ("当时没连着 CLI" if not dropped else f"收掉了旧号的 CLI，{len(lost)} 个后台任务跟着没了" if lost
               else "收掉了旧号的 CLI，没有在跑的后台任务")
        print(f"会话 {tab.sid}：{me.name or CALL} 手动换号 {old} → {body.account}，{cli}", flush=True)
    return tab.brief()


class ModelBody(BaseModel):
    model: str | None = None


@app.get("/api/tabs/{tid}/info", dependencies=[Depends(full_only)])
async def session_info(tid: str, connect: bool = True, me: Who = Depends(who)):
    """会话信息面板：模型、账号、上下文明细、MCP 状态等。会话没在跑的话，这里会先把 CLI 连起来。
    connect=0（前端悬停时用）：只取已经连着的，没连着就回 409，不为了看一眼去启动 CLI。"""
    tab = seen_tab(tid, me)
    if workflows.is_run(tab.sid):
        raise HTTPException(409, "工作流记录不通过网页重新启动，请查询任务状态")
    # 只能看的人（别人的公开会话）不许为了看信息去启动 CLI；已经连着的照样能看
    if connect and (why := users.use_why(me, tab.sid)):
        if not (tab.driver and tab.driver.client):
            raise HTTPException(403, f"{why}；会话当前未连接，无法查看信息")
        connect = False
    if connect:
        await asyncio.to_thread(check_paid, me, tab.sid, tab.account)   # 连起来就是用这个号启动 CLI；要算余额，不在事件循环里算
        d = await tab.live_driver()
    elif not ((d := tab.driver) and d.client):
        raise HTTPException(409, "会话未连接")
    try:
        return await d.info()
    except Exception as e:
        raise HTTPException(500, f"获取会话信息失败：{e}")


# 输入框打「/」时弹出的指令清单：CLI 连上时把它在网页对话（SDK）里认得的指令交给查看器（初始化结果里的 commands），
# 和终端里能用的不完全一样，以它为准。清单跟着 CLI 的版本、各人的自定义指令和技能变，会话没连着时用最近一次见到的（存在数据目录，重启后照样有）
COMMANDS_FILE = DATA / "slash_commands.json"
try:
    slash_seen = json.loads(COMMANDS_FILE.read_text())
except (OSError, ValueError):
    slash_seen = {}


def _commands_of(raw) -> list[dict]:
    """CLI 给的指令（一项一个 {name, description, argumentHint}，个别版本只给名字）整理成前端要的 {name, desc, hint}"""
    out = []
    for c in raw or []:
        if isinstance(c, str) and c.strip("/"):
            out.append({"name": c.strip().lstrip("/"), "desc": "", "hint": ""})
        elif isinstance(c, dict) and str(c.get("name") or "").strip("/"):
            out.append({"name": str(c["name"]).strip().lstrip("/"), "desc": str(c.get("description") or ""),
                        "hint": str(c.get("argumentHint") or "")})
    return out


@app.get("/api/commands", dependencies=[Depends(full_only)])
async def slash_commands(tab: str | None = None, me: Who = Depends(who)):
    """可用的指令。tab 给了、那个会话的 CLI 正连着，就当场取它的（只读初始化时记下的结果，不发请求）并记下来；
    否则用最近一次见到的。一次都没见过（实例起来以后还没有会话连上过 CLI，以前也没记过）就回空清单和原因，不拿别的东西顶替"""
    global slash_seen
    d = seen_tab(tab, me).driver if tab else None
    if d and d.client:
        info = await d.client.get_server_info() or {}
        got = _commands_of(info.get("commands"))
        if got and got != slash_seen.get("commands"):
            slash_seen = {"commands": got, "ts": time.time()}
            # 交给写盘线程（存不下由它在服务输出里说，重启后要等会话连上 CLI 才有）：磁盘慢时同步写这一下卡过 5 秒
            diskq.rewrite(COMMANDS_FILE, json.dumps(slash_seen, ensure_ascii=False))
        if got:
            return {"commands": got, "live": True}
    if slash_seen.get("commands"):
        return {"commands": slash_seen["commands"], "live": False, "ts": slash_seen.get("ts")}
    return {"commands": [], "why": "尚未有会话连接过 Claude，暂时无法列出可用指令；发送任意消息后再输入「/」即可查看"}


@app.get("/api/tabs/{tid}/heat")
async def tab_heat_api(tid: str, me: Who = Depends(who)):
    """输入框那行缓存提示（前端 chat.js 的 cacheNote）要的冷热：当场按这个标签页现在选的号和模型算（tab_heat），
    和侧边栏、ccsub ls、传话那一关、预测拦截是同一套规矩（reserve.cache_miss），前端不另算。"""
    tab = seen_tab(tid, me)
    try:
        h = await asyncio.to_thread(tab_heat, tab)
    except (OSError, ValueError) as e:
        raise HTTPException(500, f"缓存冷热算不出来：{e}")
    return {k: h.get(k) for k in (*HEAT_SIDE, "ago")}


# ---------- 群聊会话（groupchat.py） ----------

class QunBody(BaseModel):
    on: bool


class QunCheck(BaseModel):
    text: str


@app.post("/api/tabs/{tid}/qun", dependencies=[Depends(full_only)])
async def set_qun(tid: str, body: QunBody, me: Who = Depends(who)):
    """会话菜单里的「群聊会话」开关：只在顶层会话上开关，打开时从会话记录补出前文（读几份记录，在线程里）。"""
    tab = used_tab(tid, me)
    try:
        q = await asyncio.to_thread(groupchat.enable, tab.sid, me.name, body.on)
    except groupchat.Bad as e:
        raise HTTPException(409, str(e)) from None
    return {**tab.brief(), "qun": q}


@app.get("/api/tabs/{tid}/qun")
async def get_qun(tid: str, me: Who = Depends(who)):
    """这个会话页面上插进来的群聊气泡和成员表（groupchat.view）；不在开着的群聊里是 {on: false}。"""
    tab = seen_tab(tid, me)
    return await asyncio.to_thread(groupchat.view, tab.sid) or {"on": False}


@app.get("/api/tabs/{tid}/qun/full")
async def get_qun_full(tid: str, i: int, me: Who = Depends(who)):
    """点开群聊气泡看全文。"""
    tab = seen_tab(tid, me)
    try:
        return {"text": await asyncio.to_thread(groupchat.full, tab.sid, i)}
    except groupchat.Bad as e:
        raise HTTPException(404, str(e)) from None


@app.post("/api/tabs/{tid}/qun/check", dependencies=[Depends(full_only)])
async def check_qun(tid: str, body: QunCheck, me: Who = Depends(who)):
    """发之前看一眼 @ 的成员冷不冷（冷了提示要花多少，用户还要发就发）。当前页面的会话不在这里看（同平时发话）。"""
    tab = used_tab(tid, me)
    try:
        targets = await asyncio.to_thread(groupchat.parse_at, tab.sid, body.text)
    except groupchat.Bad as e:
        raise HTTPException(400, str(e)) from None
    cold = []
    for sid in targets:
        if sid == tab.sid:
            continue
        w = await asyncio.to_thread(sub_warmth, sid)
        if w and not w.get("warm") and not w.get("err"):
            cold.append({"n": groupchat.num_of(sid), "name": sub_title(sid) or sid[:8], "why": w.get("why") or "",
                         "yuan": w.get("cold") if w.get("cold") is not None else w.get("yuan")})
    return {"cold": cold}


@app.get("/api/tabs/{tid}/family")
async def tab_family(tid: str, me: Who = Depends(who)):
    """左上角那颗分身药丸（前端 sessions.js 的 family）：这个会话是谁开出来的（parent），它自己直接开出了哪些分身、子会话（kids，
    最近动过的在前），各一张和侧边栏一样的卡片，另带 fork（是不是分身）和 state（状态点，同 /api/side/status）。
    侧边栏一页页取、还会筛，正看着的会话的父会话、子会话不一定取到了，所以单独给。看不到的、归档了的不列；
    刚开出来、记录还没写下的子会话也先不列，前端隔几秒再问"""
    tab = seen_tab(tid, me)
    return await asyncio.to_thread(family_cards, tab.sid, me)


def family_cards(sid: str, me: Who) -> dict:
    table, now = rates.load(price=True), time.time()
    states = side_states(me)
    opened = {t.sid: t.session.path for t in list(tabs.values())}
    live = {t.sid: t for t in list(tabs.values())}
    # 没开着的会话从几秒内共用的那趟清点里找文件、拿大小和修改时间（users.shared_snapshot，账本也用它）：
    # 以前逐个 calls.find，索引里没有就把整个工作区重列一遍，子会话、孙会话、再下一层每个都可能来一次，
    # 采样里分身药丸曾是占全局锁最大的一块，一次要好几秒
    snap = users.shared_snapshot()

    def review(s: str, p) -> int | None:
        """审过几个审稿工作区：前端据此给父会话审稿看板的入口（review-board.js）。读不到记录是 None，不当成没有"""
        if t := live.get(s):
            return len(t.session.info.get("reviewWs") or [])
        try:
            return len(review_board.transcript_ws(p))
        except OSError:
            return None

    def found(s: str):
        """看得到、没归档、记录已经写下的会话交回（记录路径, 修改时间, 大小, 卡片算花费用的清点），不是就 None：
        one 和下面数「它自己下面还有几个」共用这条规矩"""
        if not users.can_see(me, s) or users.is_archived(s):
            return None
        # 开着的当场查：正在跑的、刚开出来还没进清点的子会话一定开着，清点最多晚 SNAP_TTL 秒，不能拿它的大小
        if p := opened.get(s):
            try:
                st = p.stat()
            except OSError:
                return None
            return p, st.st_mtime, st.st_size, None
        # 没开着的没有网页对话在写，清点里的就是现在的；那个根目录没清点成时 find_in 照旧一个个找，大小也当场查
        if not (p := calls.find_in(snap, s)):
            return None
        if (hit := snap.stats.get(str(p))) is not None:
            return p, hit[1], hit[0], snap
        try:
            st = p.stat()
        except OSError:
            return None
        return p, st.st_mtime, st.st_size, None

    def one(s: str) -> dict | None:
        if not (got := found(s)):
            return None
        p, mtime, size, sn = got
        return {**card_of(p, mtime, size, sn), **side_heat(p, mtime, table, now),
                "fork": subsessions.is_fork(s), "state": states.get(s, "idle"), "review": review(s, p)}
    parent = subsessions.parent_of(sid)
    cards = {k: c for k, _ in subsessions.children_of(sid) if (c := one(k))}
    kids = list(cards.values())
    # 孙会话（子会话开出的分身、子会话，左上角第二颗药丸）：只跟着看得到的子会话往下走一层。卡片的 id 不是会话编号，所以按 cards 的键走
    under = {kid: {k: c for k, _ in subsessions.children_of(kid) if (c := one(k))} for kid in cards}
    grandkids = [c for g in under.values() for c in g.values()]
    # subCount：每一行它自己下面还有几个，卡片里名字后面画分叉图标和个数（同侧边栏子会话那行）。
    # 孙会话再往下那一层只数、不做卡片，规矩同上（看得到、没归档、记录写下了）
    for kid, c in cards.items():
        c["subCount"] = len(under[kid])
    for g in under.values():
        for k, c in g.items():
            c["subCount"] = sum(1 for kk, _ in subsessions.children_of(k) if found(kk))
    # sid：这个会话自己的编号，前端拿它认推送里的 famDirty（side_feed_tick）是不是在说它
    return {"sid": sid, "parent": one(parent) if parent else None, "kids": sorted(kids, key=lambda c: -c["mtime"]),
            "grandkids": sorted(grandkids, key=lambda c: -c["mtime"])}


@app.get("/api/tabs/{tid}/context")
async def context_map(tid: str, me: Who = Depends(who)):
    """上下文的组成，一层层拆到每个文件、每个气泡（拆法见 ctxmap.py），给上下文药丸悬停卡片里的环形图。
    系统部分用 CLI 给的明细：连着就用刚取的，没连着用上次连着时记下的（stale 标出来），都没有就和开头几条合成一块估。
    不为了看一眼去启动 CLI；只读模式、只能看的人也能看（只读会话记录）。叶子上的记录行编号换成条目序号，前端点了能跳过去"""
    tab = seen_tab(tid, me)
    d = tab.driver
    if d and d.client and d.usage:
        tab.cli_usage = d.usage
    usage = tab.cli_usage
    try:
        tree = await asyncio.to_thread(ctxmap.cached, tab.session.path, usage, tab.cwd())
    except Exception as e:
        raise HTTPException(500, f"上下文分析失败：{e}")
    return {**with_seq(tree, tab.session.seq_of), "stale": bool(usage) and not (d and d.client and d.usage is usage)}


class CtxHide(BaseModel):
    keys: list[str]


def ctx_items_of(tab: Tab) -> dict:
    """上下文管理面板要的（在线程里调）：能隐藏的各条（带条目序号，点了跳到那个气泡）、待生效的、上次生效的。"""
    d = tab.driver
    if d and d.client and d.usage:
        tab.cli_usage = d.usage
    got = ctxedit.items(tab.session.path, tab.cli_usage, tab.cwd())
    for x in got["items"]:
        if (s := tab.session.seq_of.get(x["k"].rpartition("#")[0])) is not None:
            x["s"] = s
    return {**got, "pending": ctxedit.pending(tab.sid), "done": ctxedit.last_done(tab.sid)}


@app.get("/api/tabs/{tid}/ctx-items")
async def ctx_items(tid: str, me: Who = Depends(who)):
    """上下文管理：此刻上下文里能隐藏的思考、工具调用、工具结果（拆法同上下文环形图，ctxedit.items），和记下待生效的。只读会话记录。"""
    tab = seen_tab(tid, me)
    try:
        return await asyncio.to_thread(ctx_items_of, tab)
    except (OSError, ValueError) as e:
        raise HTTPException(500, f"上下文分析失败：{e}")


@app.post("/api/tabs/{tid}/ctx-hide")
async def ctx_hide(tid: str, body: CtxHide, me: Who = Depends(who)):
    """上下文管理：把选中的这些记成待生效（和已经记着的并在一起），下一次发话时生效。返回待生效的摘要。"""
    full_only()
    tab = used_tab(tid, me)
    if not body.keys:
        raise HTTPException(400, "没有选中要隐藏的内容")
    d = tab.driver
    if d and d.client and d.usage:
        tab.cli_usage = d.usage
    try:
        p = await asyncio.to_thread(ctxedit.stage, tab.sid, tab.session.path, body.keys, me.name or "",
                                    tab.cli_usage, tab.cwd())
    except ctxedit.Refused as e:
        raise HTTPException(409, str(e)) from None
    except (OSError, ValueError) as e:
        raise HTTPException(500, f"没有记下：{e}") from None
    return {"pending": p}


@app.delete("/api/tabs/{tid}/ctx-hide")
async def ctx_unhide(tid: str, me: Who = Depends(who)):
    """上下文管理：撤销这次编辑（还没生效、记着待生效的那些）。已经生效的不在这里退回。"""
    full_only()
    tab = used_tab(tid, me)
    try:
        gone = await asyncio.to_thread(ctxedit.cancel, tab.sid)
    except OSError as e:
        raise HTTPException(500, f"没有撤销：{e}") from None
    return {"pending": None, "cancelled": gone}


def with_seq(n: dict, seq: dict) -> dict:
    """环形图的树：叶子上的记录行编号（u）换成条目序号（s），前端点了能跳到那个气泡；子代理的行不在主会话的条目里，没有序号"""
    out = {k: v for k, v in n.items() if k not in ("c", "u")}
    if n.get("u") in seq:
        out["s"] = seq[n["u"]]
    if n.get("c"):
        out["c"] = [with_seq(c, seq) for c in n["c"]]
    return out


@app.get("/api/tabs/{tid}/spend")
async def spend_map(tid: str, me: Who = Depends(who)):
    """这个会话花了多少、花在哪（拆法见 spendmap.py），给上下文药丸卡片的「花费」视角：第一圈是缓存写入、缓存命中、输出，
    往外是哪一轮、哪次请求、具体花在什么上。t 是点数，前端换成分。叶子的记录行编号换成条目序号，点了能跳过去"""
    tab = seen_tab(tid, me)
    try:
        own = await asyncio.to_thread(users.own_calls, tab.session.path)
        tree = await asyncio.to_thread(spendmap.cached, tab.session.path, own, tab.cwd())
    except Exception as e:
        raise HTTPException(500, f"花费分析失败：{e}")
    out = with_seq(tree, tab.session.seq_of)
    try:
        out["runs"] = await asyncio.to_thread(spend_runs, tab.session.path.stem)
    except Exception as e:   # 说明拿不到不挡环形图，前端写原因
        out["runsError"] = f"派出去的任务的花费没取到：{e}"
    return out


def spend_runs(sid: str) -> list[dict]:
    """底部花费按钮、标题前的数（spend_fields）连同从这个会话派出去的工作流任务（ccrun、ccagent、包装 SDK 经查看器的对外接口发的），
    花费环形图只拆这个会话自己的调用，多出来的就是这些任务（至少说明多出来的来自哪里）。通用的，不认是哪种任务。
    按号和模型并成几行：几次、花了多少（users.spending 格式，前端和按钮上的数同一个算法换成分）、最近那份的任务名；最近发起的在前"""
    groups = {}
    for kid in workflows.runs_of(sid):
        if not (p := calls.find(kid)):
            continue
        sp, info = users.spending(p), workflows.run_info(kid) or {}
        model = info.get("model") if info.get("model") not in ("", "auto", None) else "、".join(sp["all"]) or "没有调用"
        acc = web_account(info["account"]) if info.get("account") and info["account"] != "auto" else ""
        g = groups.setdefault((acc, model), {"account": acc, "model": model, "n": 0, "sp": None, "label": "", "last": 0})
        g["n"] += 1
        g["sp"] = _add_sp(g["sp"], sp)
        if (info.get("created") or 0) >= g["last"]:
            g["last"], g["label"] = info.get("created") or 0, info.get("label") or ""
    out = [{**{k: v for k, v in g.items() if k != "sp"}, **spend_view(g["sp"])} for g in groups.values()]
    return sorted(out, key=lambda g: -g["last"])


# ---------- 审稿看板（见 review_board.py）：自动审稿的会话点开的整页面板，只读 ----------

def review_family(tab: Tab, me: Who) -> list[dict]:
    """看板上能切换的工作区（一个会话可以有好几个工作区；底下好几个分身、子会话并行打不同的关，父会话上面要能统筹）：
    这个会话连同它开出的分身、子会话（一层层往下，family_of），看不到的、归档了的不列。开着的用 Session.info 的 reviewWs，
    没开着的从会话记录里认（review_board.transcript_ws，同一个口径）；训练集旁边审过的测试集也列上（人在终端里跑的测试集哪个会话都没记）。
    每项 {sid, id, path, title, fork, depth, running, ws, err, run_as}，自己在最前，没审过工作区的分身、子会话不列；run_as 只在后端用"""
    opened = {t.sid: t for t in list(tabs.values())}
    depth, out = {tab.sid: 0}, []
    for s in family_of(tab.sid):
        if s != tab.sid and (not users.can_see(me, s) or users.is_archived(s)):
            continue
        t = opened.get(s)
        path = t.session.path if t else calls.find(s)
        if path is None:
            continue
        depth[s] = 0 if s == tab.sid else depth.get(subsessions.parent_of(s), 0) + 1
        run_as, err = getattr(path, "run_as", None), None
        try:
            ws = list(t.session.info.get("reviewWs") or []) if t else review_board.transcript_ws(path)
        except OSError as e:
            ws, err = [], f"读不到这个会话的记录：{e}"
        for w in list(ws):
            if (sib := review_board.sibling(w)) and sib not in ws and review_board.has_history(sib, run_as):
                ws.insert(ws.index(w), sib)   # 排在训练集前面：默认打开的还是最近审的那个
        if s != tab.sid and not ws and not err:
            continue
        try:
            title = sub_title(s)
        except OSError:
            title = ""
        out.append({"sid": s, "id": tab_id(path), "path": str(path), "title": title, "fork": subsessions.is_fork(s),
                    "depth": depth[s], "running": busy_sid(s), "ws": ws, "err": err, "run_as": run_as})
    return out


def review_ws(tab: Tab, ws: str, fam: list[dict] | None = None):
    """看哪个工作区 → (路径, 以谁的身份读)。只认这个会话的 review.py 打印过的（reviewWs），给了 fam（review_family）的话
    这一家子审过的也认；不给 ws 就是这个会话最近审的那个，它自己没审过就是这一家子列出的最后一个
    （看板接口先按各工作区最近的动静挑好再传进来）。一个都没有是 (None, None)"""
    known = tab.session.info.get("reviewWs") or []
    own = getattr(tab.session.path, "run_as", None)
    if not ws:
        if known:
            return known[-1], own
        if fam and (every := [(w, f["run_as"]) for f in fam for w in f["ws"]]):
            return every[-1]
        return None, None
    if ws in known:
        return ws, own
    for f in fam or []:
        if ws in f["ws"]:
            return ws, f["run_as"]
    raise HTTPException(400, f"这个会话和它的分身、子会话都没有审过这个工作区：{ws}")


def recent_said(tab: Tab, n: int = 8) -> list[dict]:
    """会话里 AI 最近说的几段话（不算思考、子代理、重复的行），看板上「AI 最近说的话」"""
    out = []
    for it in reversed(tab.session.items):
        if it.get("kind") == "text" and not (it.get("thought") or it.get("sidechain") or it.get("dup")) and (it.get("text") or "").strip():
            out.append({"ts": it.get("ts"), "text": it["text"][:4000]})
            if len(out) >= n:
                break
    return out[::-1]


def _add_sp(a, b):
    return b if a is None else users.add_spending(a, b)


def review_cost(refs: dict, me: Who) -> dict:
    """审稿看板的「开销」（面板里要呈现它的开销，各个组分和总消耗）：这个工作区花了多少、由哪几块组成。
    审稿调用是 review.py 经 ccrun 发的，审稿历史的每个结果记着那次运行的会话，按审稿模型并成几行；
    打这个工作区的会话（提交记录里的网页会话）是 AI 自己读稿、改稿、分析花的，按整个会话算（里面可能还有别的事，前端写明）。
    重试掉的、没跑完的审稿调用审稿历史里没有，不在这里（它们照样在那个会话底部花费按钮的说明里）。
    花费都是 users.spending 的格式，前端和花费按钮同一个算法换成分；看不到、找不到记录的数一下（missing）"""
    by, total, missing, sess = {}, None, 0, []
    for r in refs.get("runs") or []:
        p = calls.find(r["sid"]) if users.can_see(me, r["sid"]) else None
        if not p:
            missing += 1
            continue
        sp = users.spending(p)
        g = by.setdefault(r["model"] or "其他", {"model": r["model"] or "其他", "n": 0, "sp": None})
        g["n"] += 1
        g["sp"], total = _add_sp(g["sp"], sp), _add_sp(total, sp)
    for sid in refs.get("sessions") or []:
        p = calls.find(sid) if users.can_see(me, sid) else None
        if not p:
            continue
        sp = users.spending(p)
        total = _add_sp(total, sp)
        try:
            title = sub_title(sid)
        except OSError:
            title = ""
        sess.append({"sid": sid, "title": title, **spend_view(sp)})
    return {"models": [{"model": g["model"], "n": g["n"], **spend_view(g["sp"])} for g in by.values()],
            "sessions": sess, "total": spend_view(total) if total is not None else None, "missing": missing}


@app.get("/api/tabs/{tid}/review")
async def review_board_get(tid: str, ws: str = "", me: Who = Depends(who)):
    """看板的全部数据：选中那个工作区的看板（board），这一家子审过的工作区（family）和各自一张总览卡片（summaries，读不到的写 error），
    AI 最近说的话（said，审这个工作区的会话开着才有，saidFrom 是那个会话的编号）"""
    tab = seen_tab(tid, me)
    fam = await asyncio.to_thread(review_family, tab, me)

    def sums() -> dict:
        out = {}
        for f in fam:
            for w in f["ws"]:
                if w not in out:
                    try:
                        out[w] = review_board.summary(w, f["run_as"])
                    except OSError as e:
                        out[w] = {"ws": w, "error": f"读不到这个工作区：{e}"}
        return out
    summaries = await asyncio.to_thread(sums)
    known = tab.session.info.get("reviewWs") or []
    if not ws and not known and summaries:   # 父会话自己没审过：默认看这一家子里最近有动静的那个工作区
        ws = max(summaries, key=lambda w: summaries[w].get("last") or 0)
    path, run_as = review_ws(tab, ws, fam)
    out = {"known": known, "said": [], "board": None,
           "family": [{k: v for k, v in f.items() if k != "run_as"} for f in fam], "summaries": summaries}
    if path:
        # 现在打这个工作区的会话：最近在里面提交过的（总览的 by），都没记着就挑在干活的，再不然是这一家子里排在最后的。
        # 和前端 review-board.js 的 playersOf 同一个口径（卡片记在谁名下）
        by = (summaries.get(path) or {}).get("by") or []
        mine = [f for f in fam if path in f["ws"]]
        owner = max(mine, key=lambda f: (by.index(f["sid"]) if f["sid"] in by else -1, bool(f["running"]), mine.index(f)), default=None)
        if owner and (t := next((x for x in list(tabs.values()) if x.sid == owner["sid"]), None)):
            out["said"], out["saidFrom"] = recent_said(t), owner["sid"]
        try:
            out["board"] = await asyncio.to_thread(review_board.board, path, run_as)
        except OSError as e:
            raise HTTPException(500, f"读不到审稿工作区 {path}：{e}")
        refs = out["board"].pop("_refs", None) or {}
        try:
            out["cost"] = await asyncio.to_thread(review_cost, refs, me)
        except Exception as e:   # 开销算不出来不挡看板，前端在开销那一行写原因
            out["costError"] = f"开销没算出来：{e}"
    return out


@app.get("/api/tabs/{tid}/review/diff")
async def review_board_diff(tid: str, v: str, ws: str = "", me: Who = Depends(who)):
    """某一版和上一版差在哪（看板上点开某一版时取）"""
    tab = seen_tab(tid, me)
    path, run_as = review_ws(tab, ws, await asyncio.to_thread(review_family, tab, me) if ws else None)
    if not path:
        raise HTTPException(400, "这个会话还没有送审过")
    try:
        return await asyncio.to_thread(review_board.version_diff, path, v, run_as)
    except OSError as e:
        raise HTTPException(500, f"读不到这一版：{e}")


@app.get("/api/tabs/{tid}/review/notes")
async def review_board_notes(tid: str, ws: str = "", me: Who = Depends(who)):
    """小铃铛.md 全文（看板上平时只给末尾，点「看全部」时取）"""
    tab = seen_tab(tid, me)
    path, run_as = review_ws(tab, ws, await asyncio.to_thread(review_family, tab, me) if ws else None)
    if not path:
        raise HTTPException(400, "这个会话还没有送审过")
    try:
        return {"text": await asyncio.to_thread(review_board.notes_full, path, run_as)}
    except OSError as e:
        raise HTTPException(500, f"读不到 小铃铛.md：{e}")


@app.post("/api/tabs/{tid}/model", dependencies=[Depends(full_only)])
async def set_model(tid: str, body: ModelBody, me: Who = Depends(who)):
    """换网页对话用的模型；Claude 正连着就当场切换，否则下次发话时生效。"""
    tab = used_tab(tid, me)
    if body.model and tab.account in RELAY:
        if body.model not in api_models(tab.account):
            raise HTTPException(400, f"{tab.account} 只接入了 {'、'.join(api_models(tab.account))}")
    elif body.model and model_family(body.model) != account_family(tab.account):
        names = {"claude": "Claude", "gpt": "GPT", "deepseek": "DeepSeek", "glm": "智谱", "gemini": "Gemini"}
        kind, other = names.get(account_family(tab.account), account_family(tab.account)), names[model_family(body.model)]
        raise HTTPException(400, f"{tab.account} 是 {kind} 账号，不支持 {body.model}；如需使用，请先切换到 {other} 账号")
    if why := rates.unpriced(rates.billing_model(body.model, tab.account)):   # 没有单价的模型不许用；中转站按号的单价查
        raise HTTPException(400, why)
    await asyncio.to_thread(check_paid, me, tab.sid, tab.account)   # 要把 CLI 连起来才能换；要算余额，不在事件循环里算
    d = await tab.live_driver()
    try:
        await d.set_model(body.model)
        tab.model = body.model
    except Exception as e:
        raise HTTPException(500, f"切换失败：{e}")
    return tab.brief()


@app.get("/api/tabs/{tid}/items")
def get_items(tid: str, since: int = 0, gen: str = "", tail: int = 0, start: int = -1, end: int = -1,
              me: Who = Depends(who)):
    """三种取法：
    - 默认：接着 since 往后取（前端已经有前面的了）
    - start/end：往上补一段更早的（前端翻到顶的时候用）
    - tail：第一次打开、或者换代了，只取末尾这些条。
      长会话的首屏就不用等着几千条一起画出来了
    """
    tab = seen_tab(tid, me)
    s = tab.session
    if start >= 0:
        stop = len(s.items) if end < 0 else max(start, min(end, len(s.items)))
        return {**tab.brief(), "start": start, "items": s.items[start:stop]}
    # 先读一下记录新写的：内存里的条目只在后台循环那一圈才更新，可快照里「在不在跑」是从 CLI 那边现取的，
    # 一轮刚结束时不读就会给出「已经不跑了、回复还没有」
    s.poll()
    at = since if gen == s.gen else (max(0, len(s.items) - tail) if tail else 0)
    return {**tab.brief(), "start": at, "items": s.items[at:]}


class PushGap(BaseModel):
    id: str
    kind: str = "behind"     # behind 心跳说服务器推得比前端收到的多；stale 整段拉取的回复比已经收到的推送旧，没拿来覆盖
    have: int | None = None  # 前端收到的推送编号（见 Tab.push_n）
    want: int | None = None  # behind 是心跳里的编号，stale 是那份拉取回复带的编号
    n: int | None = None     # 前端手上一共几条


@app.post("/api/push_gap")
def push_gap(body: PushGap, me: Who = Depends(who)):
    """前端对账时发现前后端没对上，只记一笔日志（补拉由前端自己做），查漏推、查拉取和推送交错用。"""
    tab = tabs.get(body.id)
    if not tab or not users.can_see(me, tab.sid):
        return {"ok": False}
    pushed = tab.pushed[1] if tab.pushed else None
    what = (f"前端收到第 {body.have} 次推送、服务器已推到第 {body.want} 次，前端补拉一次" if body.kind == "behind"
            else f"整段拉取的回复是第 {body.want} 次推送时的、比前端已收到的第 {body.have} 次旧，没拿来覆盖")
    print(f"推送对账：{me.name or '游客'} 的会话 {tab.sid}：{what}（前端 {body.n} 条，服务器推过 {pushed} 条）", flush=True)
    return {"ok": True}


def snippet(text: str, at: int, n: int, around: int = 46):
    """命中的那一小段，前后各留一点上下文。"""
    start, stop = max(0, at - around), min(len(text), at + n + around)
    return ("…" if start else "") + text[start:stop].replace("\n", " ") + ("…" if stop < len(text) else "")


# 找话的筛选分类：用户说的（含斜杠命令）、Claude 的回复、思考、工具（调用和结果）、其他
SEARCH_GROUPS = ("user", "text", "thinking", "tool", "other")
KIND_GROUP = {"user": "user", "command": "user", "text": "text", "thinking": "thinking", "tool": "tool", "result": "tool"}
# 带字的思考块是说给用户听的过渡话（见 session.py），能搜到字的思考块就算回复
BLOCK_GROUP = {"text": "text", "thinking": "text", "tool_use": "tool"}


def line_group(line: bytes, q: str) -> str:
    """全部会话里命中的一行记录算哪一类。助手的一行里有好几块时，看词落在哪一块里。"""
    try:
        d = json.loads(line)
    except ValueError:
        return "other"
    content = (d.get("message") or {}).get("content")
    blocks = [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []
    if d.get("type") == "user" and not d.get("isMeta"):
        return "tool" if any(b.get("type") == "tool_result" for b in blocks) else "user"
    if d.get("type") == "assistant":
        for b in blocks:
            if q in json.dumps(b, ensure_ascii=False):
                return BLOCK_GROUP.get(b.get("type"), "other")
    return "other"


def file_hits(data: bytes, needle: bytes, q: str) -> Counter:
    """一个会话文件里每一类各有几行命中。只解析含有这个词的那几行，其余的不碰。"""
    counts, at = Counter(), data.find(needle)
    while at >= 0:
        start, end = data.rfind(b"\n", 0, at) + 1, data.find(b"\n", at)
        end = len(data) if end < 0 else end
        counts[line_group(data[start:end], q)] += 1
        at = data.find(needle, end)
    return counts


@app.get("/api/search")
def search(q: str, tid: str = "", limit: int = 80, kinds: str = "", me: Who = Depends(who)):
    """找文字。给了会话编号就在那个会话里精确找到第几条；不给就扫一遍全部会话，看哪些里面有。
    kinds 是要看的分类（逗号隔开，见 SEARCH_GROUPS），不给就是全部；counts 是每一类各命中多少，不受筛选影响。

    大小写敏感：中文用不上转换，英文精确匹配也更符合找代码、找路径的直觉。
    """
    q = q.strip()
    if not q or (len(q) < 2 and q.isascii()):   # 中文一个字也有得找，英文单个字母命中太多
        raise HTTPException(400, "英文至少两个字母，中文至少一个字")
    want = set(kinds.split(",")) & set(SEARCH_GROUPS) if kinds else set(SEARCH_GROUPS)

    if tid:
        tab = seen_tab(tid, me)
        hits, counts = [], Counter()
        for i, it in enumerate(tab.session.items):
            text = it.get("text") or ""
            if it.get("kind") == "tool":
                text = f"{it.get('name', '')} {json.dumps(it.get('input', {}), ensure_ascii=False)}"
            at = text.find(q)
            if at >= 0:
                group = KIND_GROUP.get(it.get("kind"), "other")
                counts[group] += 1
                if group in want and len(hits) < limit:
                    hits.append({"seq": i, "kind": it.get("kind"), "ts": it.get("ts"),
                                 "text": snippet(text, at, len(q))})
        shown = sum(counts[g] for g in want)
        return {"hits": hits, "more": shown > len(hits), "counts": counts, "total": len(tab.session.items)}

    needle = q.encode()
    found, counts = [], Counter()
    for d in project_dirs(me):
        if not d.is_dir() or d.name == PROBE_PROJECT:
            continue
        for p in children(d, "*.jsonl"):
            if workflows.is_run(p.stem):
                continue
            if not users.can_see(me, p.stem) or users.is_archived(p.stem):   # 看不到的、归档的会话，里面的话也搜不出来
                continue
            try:
                data = p.read_bytes()
                if needle not in data:
                    continue
                st = p.stat()
            except OSError:
                continue
            per = file_hits(data, needle, q)
            counts.update(per)
            if n := sum(per[g] for g in want):
                found.append({**card_of(p, st.st_mtime, st.st_size), "hits": n})
    found.sort(key=lambda s: (-s["hits"], -s["mtime"]))
    return {"sessions": found[:limit], "counts": counts}


@app.get("/api/tabs/{tid}/image/{key}")
def get_image(tid: str, key: str, me: Who = Depends(who)):
    """会话里的图片（贴的、工具结果里的）。条目里只带编号，看到了、点开了才来取这一张，
    服务器这时才回会话记录里读（Session.read_image），而且能被浏览器缓存住。"""
    try:
        got = seen_tab(tid, me).session.read_image(key)
    except (OSError, ValueError, KeyError, IndexError, TypeError) as e:
        raise HTTPException(500, f"无法从会话记录中读取该图片（{type(e).__name__}: {e}），请刷新页面后重试")
    if not got:
        raise HTTPException(404, "图片不存在")
    media, raw = got
    return Response(raw, media_type=media, headers={"Cache-Control": "public, max-age=604800, immutable"})


# 回复里能引用的服务器图片（前端 markdown.js 认的格式和这里一致）
IMAGE_FILES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif",
               ".webp": "image/webp", ".svg": "image/svg+xml"}


@app.get("/api/tabs/{tid}/file")
def get_file(tid: str, path: str, download: bool = False, check: bool = False, me: Who = Depends(who)):
    """回复和示意图里引用的服务器上的图片（Claude 用脚本画好存成文件的图），相对路径按会话的工作目录算。
    看得到这个会话才给，而且只给图片（按软链接指向的真文件认），不然谁都能借它把服务器上的登录凭据之类下载走。
    文件会被重新画，不让浏览器长存；svg 里能带脚本，单独打开这个地址时不能让它以查看器的身份跑，所以加 sandbox。
    download=1 是回复里的下载链接（见 download_file），check=1 只查能不能下、不回文件内容。"""
    tab = used_tab(tid, me) if download else seen_tab(tid, me)
    p = tab_path(tab, path)
    if not p.is_absolute():
        if not (cwd := tab.cwd()):
            raise HTTPException(400, f"会话记录中缺少工作目录，无法解析相对路径：{path}")
        p = tab_path(tab, cwd) / p
    p = p.resolve()
    if download:
        return download_file(tab, p, me, check)
    if not (media := IMAGE_FILES.get(p.suffix.lower())):
        raise HTTPException(403, f"仅支持查看图片（{'、'.join(IMAGE_FILES)}）：{p}")
    if not p.is_file():
        raise HTTPException(404, f"文件不存在：{p}")
    headers = {"Content-Security-Policy": "sandbox"}
    if hostfs.SPLIT or isolation.for_sid(tab.sid):
        try:
            return Response(p.read_bytes(), media_type=media, headers=headers)
        except OSError as e:
            raise HTTPException(500, f"无法读取该文件：{e}")
    return FileResponse(p, media_type=media, headers=headers)


# 网页上传的文件放在运行 Claude 的那个用户的家目录下、按会话分开：Claude 读得到，又不弄乱项目目录。
# 目录名不带点：下载不许经过隐藏目录（见 download_file），传上去的文件也要能原样下载回来
UPLOADS = hostfs.HOME / "cc_uploads"
MAX_UPLOAD = 50 << 20    # 单个文件的上限（50MB）：公网入口 cloud 的 nginx 只收 50MB 以内的请求（client_max_body_size 50m），再大从公网传不上来
NAME_BYTES = 150         # 文件名留多长（按 UTF-8 字节，前面还要加时间）


def upload_dir(tab) -> Path:
    env = isolation.for_sid(tab.sid)
    return (env.path(env.home) / "cc_uploads" if env else UPLOADS) / tab.sid


def size_text(n: int) -> str:
    return f"{n / (1 << 20):.1f} MB" if n >= 1 << 20 else f"{n / 1024:.1f} KB" if n >= 1024 else f"{n} 字节"


def clean_name(name: str) -> str:
    """只留文件名本身：去掉目录和控制字符；开头的点去掉，不然成了隐藏文件、下载不回来；太长的截短，保留扩展名。"""
    name = "".join(c for c in name.replace("\\", "/").rsplit("/", 1)[-1] if c.isprintable()).strip().lstrip(".")
    stem, ext = (name.rsplit(".", 1)[0], "." + name.rsplit(".", 1)[1]) if "." in name else (name, "")
    if len(ext.encode()) > 20:   # 不像扩展名，整个当名字截
        stem, ext = name, ""
    while stem and len((stem + ext).encode()) > NAME_BYTES:
        stem = stem[:-1]
    return (stem + ext) or "文件"


def open_new(folder, name: str):
    """在上传目录里新建一个文件（时间打头，同一秒重名的加 -2、-3），不覆盖任何已有的文件。"""
    stamp = time.strftime("%Y%m%d-%H%M%S")
    stem, dot, ext = name.rpartition(".") if "." in name else (name, "", "")
    for k in range(1, 100):
        p = folder / (f"{stamp}-{name}" if k == 1 else f"{stamp}-{stem}-{k}{dot}{ext}")
        try:
            return p.open("xb"), p
        except FileExistsError:
            continue
    raise HTTPException(500, f"上传目录中同一秒内的同名文件过多：{folder}")


@app.post("/api/tabs/{tid}/upload", dependencies=[Depends(full_only)])
async def upload(tid: str, name: str, request: Request, me: Who = Depends(who)):
    """网页上传一个文件（请求体就是文件内容），存进这个会话的上传目录，回给前端存在哪；发话时由 say 告诉 Claude。
    能往会话里发话的人才能传。写入以运行 Claude 的用户的身份（hostfs），文件归它，Claude 读得到。"""
    tab = used_tab(tid, me)
    try:
        size = int(request.headers["content-length"])
    except (KeyError, ValueError):
        raise HTTPException(411, f"「{name}」：请求中缺少文件大小")
    if size > MAX_UPLOAD:
        raise HTTPException(413, f"「{name}」大小为 {size_text(size)}，超过上限 {size_text(MAX_UPLOAD)}")
    folder = upload_dir(tab)
    try:
        await asyncio.to_thread(folder.mkdir, parents=True, exist_ok=True)
        f, p = await asyncio.to_thread(open_new, folder, clean_name(name))
    except OSError as e:
        raise HTTPException(500, f"「{name}」：无法在上传目录 {folder} 中创建文件：{e}")
    got = 0
    with f:
        try:
            async for chunk in request.stream():
                got += len(chunk)
                if got > size:
                    raise HTTPException(400, f"「{name}」：收到的数据超过声明的 {size_text(size)}，已停止接收（已收到的部分保留在 {p}）")
                await asyncio.to_thread(f.write, chunk)
        except ClientDisconnect:
            raise HTTPException(400, f"「{name}」上传至 {size_text(got)} 时连接中断（已收到的部分保留在 {p}）")
        except OSError as e:
            raise HTTPException(500, f"「{name}」写入至 {size_text(got)} 时出错：{e}（已收到的部分保留在 {p}）")
    if got != size:
        raise HTTPException(400, f"「{name}」仅收到 {size_text(got)}，应为 {size_text(size)}（已收到的部分保留在 {p}）")
    # 回解析过软链接的真路径：和发话时告诉 Claude 的（upload_note）是同一个写法
    return {"path": str(await asyncio.to_thread(p.resolve)), "name": p.name, "size": got}


def upload_note(tab, files: list[str]) -> str:
    """发话时附在话后面，告诉 Claude 这次传了哪些文件、放在哪。只认这个会话上传目录里真有的文件，别的路径当场报错。"""
    folder = upload_dir(tab).resolve()
    lines = []
    for f in files:
        p = tab_path(tab, f).resolve()
        if p.parent != folder:
            raise HTTPException(400, f"该文件不是此会话上传的：{f}")
        try:
            lines.append(f"{p}（{size_text(p.stat().st_size)}）")
        except OSError as e:
            raise HTTPException(400, f"找不到上传的文件：{f}（{e}）")
    return f"（通过网页上传了 {len(lines)} 个文件）\n" + "\n".join(lines)


def download_file(tab, p, me: Who, check: bool):
    """回复里的下载链接。查看器账号什么都能下；别人只能下这个会话工作目录和上传目录里的文件，
    而且不能经过隐藏目录、不能是隐藏文件：工作目录常常就是家目录，各号的登录凭据、ssh 钥匙都在点开头的目录里。"""
    if not me.admin:
        roots = [tab_path(tab, r).resolve() for r in (tab.cwd(), str(upload_dir(tab))) if r]
        rel = next((p.relative_to(r) for r in roots if p.is_relative_to(r)), None)
        if rel is None:
            raise HTTPException(403, f"仅可下载此会话工作目录和上传目录中的文件：{p}")
        if any(part.startswith(".") for part in rel.parts):
            raise HTTPException(403, f"不提供隐藏文件及隐藏目录中文件的下载（其中常存放登录凭据）：{p}")
    try:
        if not p.is_file():
            raise HTTPException(404, f"文件不存在：{p}")
        size = p.stat().st_size
    except OSError as e:
        raise HTTPException(500, f"无法查看该文件信息：{p}（{e}）")
    if check:
        return {"name": p.name, "size": size}
    media = mimetypes.guess_type(p.name)[0] or "application/octet-stream"
    headers = {"Content-Disposition": f"attachment; filename*=UTF-8''{quote(p.name)}", "Content-Length": str(size),
               "Content-Security-Policy": "sandbox"}
    try:
        f = p.open("rb")   # 经小助手打开（同一个用户时就是自己开），读还在这边，大文件也不用整个读进内存
    except OSError as e:
        raise HTTPException(500, f"无法打开该文件：{p}（{e}）")

    def chunks():
        with f:
            while data := f.read(1 << 20):
                yield data
    return StreamingResponse(chunks(), media_type=media, headers=headers)


@app.get("/api/browse")
def browse(path: str = "", environment: str = "shared", me: Who = Depends(who)):
    """列出目录下的子目录和 .jsonl 会话，隐藏的也列（按修改时间倒序，附带会话标题）。
    看不到的会话不列，以它的编号命名的目录（里面是它的子代理记录）也不列。
    这是以运行 Claude 的系统用户的身份去列的，谁都能列哪里都行的话，服务器上的目录结构就全露出去了：
    游客不能用；不是查看器账号的只能列这个用户家目录里面的（按软链接指向的真目录认），新建会话挑工作目录够用了。"""
    if not me.name:
        raise HTTPException(401, "请登录后浏览文件夹")
    env = private_call(isolation.select, me.name, environment)
    folder = env.path(path or "~") if env else hostfs.Path(path or config.root or "~").expanduser()
    home = env.path(env.home) if env else hostfs.HOME
    if not folder.is_dir():
        raise HTTPException(400, f"不是文件夹：{folder}")
    if not me.admin and not folder.resolve().is_relative_to(home.resolve()):
        raise HTTPException(403, f"仅可浏览 {home} 中的文件夹：{folder}")
    # 直接输入路径进到看不到的会话的子代理目录里，也不行（不是会话编号的目录名查不到主人，照常放行）
    check_see(me, folder.parent.name if folder.name == "subagents" else folder.name)
    entries = []
    for p in folder.iterdir():
        try:
            if not (p.is_dir() or p.suffix == ".jsonl"):
                continue
            st = p.stat()
        except OSError:   # 读不了的（比如掉线的挂载目录）就跳过，不让整个列表出错
            continue
        is_dir = p.is_dir()
        if not users.can_see(me, p.name if is_dir else users.sid_of(p)):
            continue
        entries.append({"name": p.name, "path": str(p), "dir": is_dir,
                        "mtime": st.st_mtime, "size": st.st_size,
                        "title": "" if is_dir else read_title(p, st.st_mtime, st.st_size),
                        **({"spent": {}, "spentPaid": {}} if is_dir else spend_fields(p))})
    entries.sort(key=lambda x: (not x["dir"], -x["mtime"]))
    return {"path": str(folder), "parent": str(folder.parent), "entries": entries[:300]}


def read_title(path: Path, mtime: float, size: int | None = None):
    """从文件末尾找会话标题：手动改的名字优先，其次是最近的自动标题，都没有就用最后一句用户说的话。
    按文件的修改时间和大小记着，重启前预写进存盘（cardcache.title）；没给大小就现查一次。"""
    return cardcache.title(path, mtime, path.stat().st_size if size is None else size)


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


# 测试工作区：agent 起测试时真的拉起 Claude Code 的会话，工作目录都放在这下面（README「测试工作区」）。
# 全部会话和最近会话里默认不显示，前端「显示测试会话」打开才显示；属主、花费照常记。
# 启动时经过的路径和解析软链接后的路径都认（实例可能是从一个软链接起的），只比字符串，不去碰 Claude 那边的文件
TEST_WORKSPACES = sorted({str(HERE.absolute() / "tests" / "scratchpad"), str(HERE.resolve() / "tests" / "scratchpad")})


def is_test_cwd(cwd: str) -> bool:
    """工作目录是不是测试工作区或它下面的子目录。整段比，tests/scratchpad-x 这种隔壁目录不算。"""
    return any(cwd == root or cwd.startswith(root + "/") for root in TEST_WORKSPACES)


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


@lru_cache(maxsize=4096)
def session_card(path: Path, mtime: float, size: int):
    """看板上的一张会话卡片。按文件的修改时间和大小缓存：文件没变就不用再去读标题。"""
    return {"id": tab_id(path), "path": str(path), "title": read_title(path, mtime, size), "mtime": mtime, "size": size}


def blocked_empty(path: Path, mtime: float, size: int) -> bool:
    """第一句话就被提交前的钩子拦下、此后再没人说过话的会话：记录里只有排队和一条拦下的系统提示，没有标题，
    列表里会显示成文件名（实例卡住时新开的会话可能这样）。会话列表跳过它们；
    对话里那一行「这句话没发出去」照样看得到（session.on_prompt_blocked），浏览文件夹也照样列。
    这种会话只有一两 KB，大的不用读。按文件的修改时间和大小记着，重启前预写进存盘（cardcache.blocked）。"""
    return cardcache.blocked(path, mtime, size)


def spend_fields(path: Path, since: float | None = None, snap: calls.Snapshot | None = None) -> dict:
    """会话标题前的总消耗：spent 全部、spentPaid 用户付的金额（含远端已结算的展示），spentBlue 由预定付掉的（见 users.spending），
    前端换算成点数，免费号的、照常扣钱的、预定付掉的各用各的颜色写。since、snap 见 users.spending。"""
    return spend_view(spend_raw(path, since, snap))


def spend_view(sp: dict) -> dict:
    """users.spending 格式的结果换成卡片上那三项（spend_fields、kids_spend）"""
    return {"spent": sp["all"], "spentPaid": users.display_paid(sp), "spentBlue": sp["blue"]}


def spend_raw(path: Path, since: float | None = None, snap: calls.Snapshot | None = None) -> dict:
    """spend_fields 换算之前的那份（users.spending 的格式），连同从它派出去的工作流任务；kids_spend 要几份先加在一起再换算"""
    s = str(path)
    api = s.startswith("api-session/")
    sp = users._sum_rows(users.api_rows(path.stem, since)) if api else users.spending(path, since, snap)
    # 从这个会话派出去的工作流任务（ccagent、ccrun、包装 SDK）也算进来：子代理是它的工具，花的钱该显示在它头上。
    # 只加在展示上，账本照旧按各自的会话记一次；任务会话本身不出现在会话列表里，不会被算两遍。
    # 上一级目录名按字符串取（同 Path(path).parent.name）：全部会话每张卡片都走这里，不为它另造一个路径对象
    if not api and os.path.basename(os.path.dirname(s)) != "subagents":
        if (kids := kids_spending(Path(path), since, snap)) is not None:
            sp = users.add_spending(sp, kids)
    return sp


# 发起会话（记录路径与运行身份）→ (依据, (早就停下的任务的花费合计或 None, 其中找不到记录的任务))，见 kids_spending
_kids_spent: dict[tuple, tuple[tuple, tuple]] = {}


def kids_spending(path: Path, since: float | None, snap: calls.Snapshot | None) -> dict | None:
    """从这个会话派出去的工作流任务的花费合计（users.spending 的格式），没有任务或一个都找不到是 None。
    派得多的会话（一个人名下两千多个任务）每张卡片都要逐个任务算，不给清点时每个任务都要跨用户问文件大小，
    分身药丸、总览都卡在这里。
    早就停下的任务（调用记录里最后一次调用早于 users.SETTLE，token 数早已写全，同号主收入 users._taken 的规矩）记录不会再变，
    它们的合计按发起会话缓存：依据是哪些任务、各自记下的调用条数、分给预定或记下特惠免了几成的次数、回环看到的调用的版本、
    调用索引的代次和开始记调用的时刻、自动特惠和平台实扣的版本，都没变就沿用。还在跑、刚停下、找不到记录的照旧每次逐个算。
    只缓存全部时间的；给了 since（最近 N 分钟）照旧逐个算。合计先加停下的、再加其余的，和以前逐个加的先后不同，只差浮点末位，只用于展示"""
    import api_usage
    kids = workflows.runs_of(path.stem)
    if not kids:
        return None
    sp = None

    def add(kid):
        nonlocal sp
        if p := calls.find_in(snap, kid):
            one = users.spending(p, since, snap)
            sp = one if sp is None else users.add_spending(sp, one)
            return True
        return False
    if since is not None:
        for kid in kids:
            add(kid)
        return sp
    idx, now = api_calls.INDEX, time.time()
    quiet = [k for k in kids if idx.last.get(k, 0.0) < now - users.SETTLE]
    key = (tuple(quiet), sum(idx.count(k) for k in quiet), sum(reserve.settled_n.get(k, 0) for k in quiet),
           sum(api_usage.version(k) for k in quiet), idx.gen, idx.start, reserve.promo_version(), platform_costs.version())
    identity = (str(path), getattr(path, "run_as", None))
    hit = _kids_spent.get(identity)
    if hit and hit[0] == key:
        sp, missing = hit[1]
    else:
        missing = tuple(k for k in quiet if not add(k))
        _kids_spent[identity] = (key, (sp, missing))
    done = set(quiet)
    for kid in [k for k in kids if k not in done] + list(missing):   # 找不到的每次照旧去找：记录可能后来才写下
        add(kid)
    return sp


def kids_spend(sid: str, me: Who, snap: calls.Snapshot | None) -> dict:
    """侧边栏主会话那行的花费合并整棵子树：它开出的分身、子会话（一层层往下，family_of）的花费之和，
    给成 kidsSpent / kidsSpentPaid / kidsSpentBlue，前端加到它自己的上面写一个数，悬停的分项卡片里主会话和分身子会话分两行（points.js 的 SpentPts）。
    归档了的分身、子会话也算（钱照样花了）；看不到的、找不到记录的不算，没有就是空的。只加在展示上，账本照旧按各自的会话记"""
    sp = None
    for k in family_of(sid)[1:]:
        if users.can_see(me, k) and (p := calls.find_in(snap, k)):
            one = spend_raw(p, snap=snap)
            sp = one if sp is None else users.add_spending(sp, one)
    if sp is None:
        return {}
    v = spend_view(sp)
    return {"kidsSpent": v["spent"], "kidsSpentPaid": v["spentPaid"], "kidsSpentBlue": v["spentBlue"]}


def card_of(path: Path, mtime: float, size: int, snap: calls.Snapshot | None = None):
    """卡片再盖一层：主人自己起过名字的就显示那个名字，再带上打的标签、会话的主人和可见范围、总消耗。
    这几样会变而文件不一定变（总消耗还看调用记录：哪个号发的、算在哪个会话名下），所以不进按文件缓存的 session_card。"""
    if str(path).startswith("api-session/"):
        rec = api_gateway._ACTIVE.conversations.get(path.stem)
        return {**api_gateway.api_sessions.card(rec), **spend_fields(path, snap=snap)}
    card = session_card(path, mtime, size)
    sid = users.sid_of(path)
    name = titles.get(card["id"]) or sub_interim(sid)   # 子会话开出来时定的名字，还没写进记录（见 sub_interim）
    tid_sid[card["id"]] = sid
    return {**card, "tags": tags.get(card["id"], []), **({"title": name} if name else {}),
            **users.share(sid), **spend_fields(path, snap=snap)}


def mtime_size(p: Path, snap: calls.Snapshot) -> tuple[float, int]:
    """会话文件的修改时间和大小：清点里有就用清点的，没有再去查（查不了照样抛 OSError）。"""
    if hit := snap.stats.get(str(p)):
        return hit[1], hit[0]
    st = p.stat()
    return st.st_mtime, st.st_size


def recent_since(mins: float | None) -> float | None:
    """按最近 N 分钟用量排序时，从哪个时刻算起；没给 N 就是 None。谁都能用（普通用户也能用，
    全部会话里各人只看得到自己看得到的会话的用量）。N 最多 30 天，再长和总消耗没什么区别，还白白多扫。"""
    if mins is None:
        return None
    if not 0 < mins <= 30 * 1440:
        raise HTTPException(400, "分钟数须大于 0 且不超过 43200")
    users.refresh_calls()
    return time.time() - mins * 60


@app.get("/api/overview")
def overview(mins: float | None = None, mine: int = 0, me: Who = Depends(who)):
    """家目录 .claude/projects 下的所有会话（这个人看得到的），按工作区分组，组内和组间都是最近更新的在前。
    给了 mins 时，每张卡片再带上最近这么多分钟的用量（recent，格式同 spent / spentPaid），按它怎么排、怎么分组由前端做。
    归档的会话不进分组，另外放在 archived 里（看得到的人都给：看得到就能取消归档），最近归档的在前；
    旧页面认的是 deleted，同一份也放在那里。
    mine=1 只列自己名下的（简洁模式侧边栏的「最近」只列自己的）：卡片上的总消耗每张都要算，
    查看器账号看得到全组几百个会话，以前算完了前端再扔掉别人的。游客没有名下的会话，照旧全列"""
    since = recent_since(mins)
    # 一次请求里所有卡片用同一份统一汇总（agg.pinned）：几千张卡片不用各自再核一遍全局依据
    with agg.pinned():
        return _overview(since, mine, me)


def overview_dirs(me: Who, snap: calls.Snapshot):
    """总览要列的工作区目录和里面的主会话文件：[(目录, [会话文件…])]，先后同 project_dirs + children（目录按名字、文件按名字）。
    清点成了的根目录直接从这次清点里拿：以前每个目录都要经小助手跨用户问一次是不是目录、修改时间（变了再列一遍），
    查看器账号一次一百多个来回，和后台的清点、算账抢小助手。没清点成的根目录照旧一个个列。
    按清点记下的全部主会话文件（Snapshot.listed）找，不按 mains（同一个会话编号在两个工作区里各有一份时 mains 只记一份，列目录是两份都列）"""
    for root in project_roots(me):
        rs = str(root)
        if rs not in snap.listed:
            for d in children(root, "*"):
                if d.is_dir() and d.name != PROBE_PROJECT:
                    yield d, children(d, "*.jsonl")
            continue
        by_dir: dict[str, list[str]] = {}
        for rel in snap.listed[rs]:
            dn, fn = rel.split("/")
            by_dir.setdefault(dn, []).append(fn)
        ra = getattr(root, "run_as", None)
        for dn in sorted(by_dir):
            if dn == PROBE_PROJECT:
                continue
            d = _ov_path(root, rs, ra, dn, dn)
            yield d, [_ov_path(d, rs, ra, dn + "/" + fn, fn) for fn in sorted(by_dir[dn])]


# (根目录, 运行身份, 相对根目录的路径) → 路径对象。造好的留着复用（同 children 留着列好的清单）：每次现造一万多个，
# 光拼路径、拆出编号就要一两百毫秒，只看自己那一百来个会话的人也得陪着造全组的
_ov_paths: dict[tuple, Path] = {}


def _ov_path(parent, rs: str, run_as, rel: str, name: str):
    key = (rs, run_as, rel)
    hit = _ov_paths.get(key)
    if hit is None:
        hit = _ov_paths[key] = parent / name
    return hit


OV_SNAP_FRESH = 10   # 秒：统一汇总最近一趟的清点这么新，全部会话就直接用它，不另清点


def _overview(since: float | None, mine: int, me: Who):
    only = me.name if mine and me.name else None
    groups, trash = [], []
    # 几百个会话连同子代理的文件大小和修改时间一趟清点好，下面各处都从这里拿（配了 run_as 时每查一个文件都要经小助手跑一个来回）。
    # 统一汇总后台每几秒清点一趟，那份够新就用它（同余额看板、用户表）：清点本身占这个接口一半的时间、几十个跨用户的来回，
    # 会话涨十倍要两三秒；卡片的花费也就直接是汇总里那一条，不用逐条核对。代价是卡片最多晚 OV_SNAP_FRESH 秒加一趟刷新的工夫，
    # 这之间新建的会话下一趟才列出来。汇总不在、太旧时照旧当场清点
    st = agg.view()
    snap = st.snap if st is not None and time.monotonic() - st.mono < OV_SNAP_FRESH else calls.snapshot(project_roots(me))
    for d, files in overview_dirs(me, snap):
        sessions = []
        for p in files:
            if workflows.is_run(p.stem):
                continue
            if not users.can_see(me, p.stem) or (only and users.owner_of(p.stem) != only):
                continue
            try:
                mtime, size = mtime_size(p, snap)
            except OSError:   # 刚被删掉的，跳过就好
                continue
            if blocked_empty(p, mtime, size):
                continue
            if users.is_archived(p.stem):
                rec = users.archived.get(p.stem, {})
                trash.append({**card_of(p, mtime, size, snap), "archived": rec, "deleted": rec})
                continue
            card = card_of(p, mtime, size, snap)
            if since is not None:
                card["recent"] = spend_fields(p, since, snap)
            sessions.append(card)
        if not sessions:
            continue
        sessions.sort(key=lambda s: -s["mtime"])
        newest = isolation.open_path(sessions[0]["path"], me.name, me.admin)
        cwd = read_cwd(newest, sessions[0]["mtime"])
        # test：这一组是测试工作区里的会话（一个目录就是一个工作目录，按组标就够了），前端默认藏起来
        groups.append({"name": cwd or d.name, "sessions": sessions, "test": is_test_cwd(cwd)})
    external = api_gateway.listed_cards(only or (None if me.admin else me.name)) if me.name else []
    for c in external:
        c.update(spend_fields(Path(c["path"])))
        if since is not None:
            c["recent"] = spend_fields(Path(c["path"]), since)
    if external:
        groups.append({"name": "API 会话", "sessions": external, "test": False})
    groups.sort(key=lambda g: -g["sessions"][0]["mtime"])
    trash.sort(key=lambda s: -s["archived"].get("ts", 0))
    # testWorkspace：前端见到它才出「显示测试会话」开关（旧后端不给组上的 test，开关开关都一样，就不出）
    return {"groups": groups, "archived": trash, "deleted": trash, "testWorkspace": TEST_WORKSPACES[0]}


SIDE_PAGE_MAX = 200   # 侧边栏一页最多要多少行


# 漏斗的几项（前端 app.js 的 sideStateMenu）→ 算进去的状态（side_states 给的）
SIDE_FILTERS = {"unread": {"unread"}, "attention": {"limit", "error"}, "run": {"run"}}


def side_rows(me: Who, tests: int, snap: calls.Snapshot) -> list[tuple]:
    """侧边栏「最近」列的会话，按最近更新排好（一样时按路径）：[(-修改时间, 路径字符串, 修改时间, 大小, 路径, 工作区, 是不是测试会话)]。
    筛法和前端原来对 /api/overview 的筛法一样：只列主人是自己的（游客是无主的），测试会话 tests=1 才列，
    归档的、第一句话就被钩子拦下的不列。分页（side_page）和列标签（side_tags）都从这里拿"""
    rows = []
    for d in project_dirs(me):
        if not d.is_dir() or d.name == PROBE_PROJECT:
            continue
        mine = []
        for p in children(d, "*.jsonl"):
            if workflows.is_run(p.stem):
                continue
            # 用 owner_of 不用 share：share 是发给前端的，单用户实例里不写主人，按它判断「最近」就永远是空的
            if not users.can_see(me, p.stem) or users.owner_of(users.sid_of(p)) != me.name:
                continue
            try:
                mtime, size = mtime_size(p, snap)
            except OSError:   # 刚被删掉的，跳过就好
                continue
            if blocked_empty(p, mtime, size) or users.is_archived(p.stem):
                continue
            mine.append((mtime, size, p))
        if not mine:
            continue
        # 测试工作区按组判断，和 /api/overview 一样从这一组最新的会话里读工作目录
        newest = max(mine, key=lambda r: r[0])
        cwd = read_cwd(isolation.open_path(str(newest[2]), me.name, me.admin), newest[0])
        test = is_test_cwd(cwd)
        if test and not tests:
            continue
        rows += [(-m, str(p), m, s, p, cwd or d.name, test) for m, s, p in mine]
    if me.name:
        rows += [(-c["mtime"], c["path"], c["mtime"], 0, Path(c["path"]), "API 会话", False)
                 for c in api_gateway.listed_cards(me.name)]
    rows.sort(key=lambda r: (r[0], r[1]))
    return rows


@app.get("/api/side")
def side_page(limit: int = 50, before: str = "", tests: int = 0, state: str = "", tag: str = "", me: Who = Depends(who)):
    """简洁模式侧边栏的「最近」，一页页给（用户反馈开侧边栏卡）：以前一次把名下全部会话连同总消耗交给前端、前端全画出来，
    主人名下八百多个，开侧边栏、换会话都要重画几百行。现在按最近更新排好（side_rows），只给 before 后面的 limit 个，
    总消耗也只给这几张卡片算，前端滚到哪儿再要下一页。before 是上一页最后一行的「修改时间:路径」；
    翻页的工夫里有会话更新了会挪到最上面，前端重新取第一页时拿到。more：后面还有没给的。
    state、tag 是「最近」右边漏斗和标签两个筛选：只列这个状态的（SIDE_FILTERS）、带这个标签的，
    在这里筛好再分页，没取到的那几页里符合的也不会漏"""
    if not 0 < limit <= SIDE_PAGE_MAX:
        raise HTTPException(400, f"每页行数须在 1 到 {SIDE_PAGE_MAX} 之间")
    if state and state not in SIDE_FILTERS:
        raise HTTPException(400, f"不支持「{state}」状态筛选")
    cut = None
    if before:
        t, _, at = before.partition(":")
        try:
            cut = (-float(t), at)
        except ValueError:
            raise HTTPException(400, "翻页位置格式错误，应为「修改时间:路径」")
    snap = calls.snapshot(project_roots(me))
    rows = side_rows(me, tests, snap)
    # 子会话跟着走的那一层：列得出来的最上面一层祖先。按筛之前的全部会话算，筛着的时候平铺的子会话照样认得出该进哪个组
    root = side_root(rows)
    if state:
        want, states = SIDE_FILTERS[state], side_states(me)
        rows = [r for r in rows if states.get(users.sid_of(r[4])) in want]
    if tag:
        rows = [r for r in rows if tag in tags.get(tab_id(r[4]), ())]
    # 置顶的（side_pin）从分页里拿出来，第一页（没有 before）一次全给，照样按最近更新排、照样受两个筛选管
    mine = set(pins.get(me.name, ())) if me.name else set()
    # 子会话（subsessions.py）折叠挂在父会话下面：父会话也列得出来时，子会话不单独占一行、不进分页，跟着父会话的卡片走（subs）；
    # 孙会话挂在它直接的父会话下面（那张卡片自己的 subs，一层层往下；以前一律挂最上面那一层，子会话自己的计数永远是 0）。
    # root 往上找到别的会话，说明直接的父会话列得出来；列不出来时 root 就是它自己，照旧单独一行。
    # 置顶了的子会话照旧单独一行；筛着状态、标签时照旧平铺，免得父会话被筛掉、子会话跟着不见
    under: dict[str, list] = {}
    if not state and not tag and (parents := subsessions.kids_map()):
        keep = []
        for r in rows:
            s = users.sid_of(r[4])
            if root(s) != s and tab_id(r[4]) not in mine:
                under.setdefault(parents[s], []).append(r)
            else:
                keep.append(r)
        rows = keep
    top = [r for r in rows if tab_id(r[4]) in mine]
    if top:
        rows = [r for r in rows if tab_id(r[4]) not in mine]
    # 分组（groups.py）：放进组的（子会话看它跟着的那一层）从分页里拿出来，第一页一次全给、按组装好，照样按最近更新排、受两个筛选管；
    # 置顶的照旧在最上面、不进组。组按建的先后列，筛着的时候没有符合的会话也照样列出来（items 是空的）
    mine_g = groups.view(me.name) if me.name and not groups.broken else {"groups": [], "of": {}}
    gids = {g["id"] for g in mine_g["groups"]}

    def gid_of(r) -> str | None:
        g = mine_g["of"].get(root(users.sid_of(r[4])))
        return g if g in gids else None
    boxes: dict[str, list] = {}
    if gids:
        keep = []
        for r in rows:
            (boxes.setdefault(g, []) if (g := gid_of(r)) else keep).append(r)
        rows = keep
    if cut is not None:
        rows = [r for r in rows if (r[0], r[1]) > cut]

    table, now = rates.load(price=True), time.time()   # 冷热（side_heat）：冷的会话名字字色变灰，「⋯」菜单里写接着聊要花多少

    def sub_cards(s: str, seen: set) -> list[dict]:
        """s 下面直接挂着的子会话的卡片，各自再带上自己下面的（subs）；fork：是分身（整段分叉出去的）"""
        out = []
        for k in under.get(s, ()):
            if (ks := users.sid_of(k[4])) in seen:
                continue
            kc = {**card_of(k[4], k[2], k[3], snap), "ws": k[5], "test": k[6], "fork": subsessions.is_fork(ks),
                  **side_heat(k[4], k[2], table, now)}
            if grand := sub_cards(ks, seen | {ks}):
                kc["subs"] = grand
            out.append(kc)
        return out

    def card(r) -> dict:
        c = {**card_of(r[4], r[2], r[3], snap), "ws": r[5], "test": r[6], **side_heat(r[4], r[2], table, now)}
        if subs := sub_cards(sid := users.sid_of(r[4]), {sid}):
            c["subs"] = subs
        if gids and (g := gid_of(r)):   # 在哪个组里（置顶的也带，会话菜单「移到分组」打勾用）
            c["group"] = g
        if root(s := users.sid_of(r[4])) != s:   # 跟着父会话走的子会话（筛着时平铺出来的、置顶的）：菜单里不给「移到分组」
            c["kid"] = True
        else:   # 主会话那行的花费合并它的分身、子会话（kids_spend）
            c.update(kids_spend(s, me, snap))
        return c
    out = {"items": [card(r) for r in rows[:limit]], "more": len(rows) > limit}
    if cut is None:
        out["pinned"] = [{**card(r), "pinned": True} for r in top]
        if me.name:   # 游客没有分组；分组的记录读不出来要说出来，不能当成没有分组
            out["groups"] = [{"id": g["id"], "name": g["name"], "items": [card(r) for r in boxes.get(g["id"], [])]}
                             for g in mine_g["groups"]]
            if groups.broken:
                out["groupsError"] = groups.broken
    return out


def side_root(rows: list[tuple]):
    """侧边栏里子会话跟着走的那一层（root(会话编号) → 会话编号）：列得出来（在 rows 里）的最上面一层祖先，不是子会话就是它自己。
    子会话折叠在它下面（side_page 的 under），分组也看它（groups.py）"""
    kids = subsessions.kids_map()
    listed = {users.sid_of(r[4]) for r in rows} if kids else set()

    def root(s: str) -> str:
        seen = {s}
        while (p := kids.get(s)) and p in listed and p not in seen:
            seen.add(p)
            s = p
        return s
    return root


@app.get("/api/side/tags")
def side_tags(tests: int = 0, me: Who = Depends(who)):
    """「最近」右边标签图标点开的那张单子：侧边栏列得出来的会话上打过的全部标签，连同各有几个会话，多的在前。"""
    counts: dict[str, int] = {}
    for r in side_rows(me, tests, calls.snapshot(project_roots(me))):
        for name in tags.get(tab_id(r[4]), ()):
            counts[name] = counts.get(name, 0) + 1
    return {"tags": [{"name": n, "count": c} for n, c in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))]}


SIDE_RANK = {"run": 3, "limit": 2, "error": 1}   # 同一个会话经几条路径开着时取最要紧的那个；有未读（unread）排在它们后面

# 侧边栏的未读（干完了留一颗不闪的绿点）：turn_done 是会话编号 → 网页对话最后一轮干完的时刻（after_turn 记），
# seen_at 是人 → 会话编号 → 最后一次看它的时刻（前端正看着哪个会话、页面在前台时报上来，哪台设备都算，见 side_seen）。
# 干完比看晚，就是有这个人还没看过的内容。存在数据目录，重启后照样在；只算网页对话，终端里的会话本来就是盯着终端看的
SEEN_FILE = DATA / "side_seen.json"
try:
    _seen = json.loads(SEEN_FILE.read_text())
except (OSError, ValueError):
    _seen = {}
turn_done: dict[str, float] = _seen.get("done", {})
seen_at: dict[str, dict[str, float]] = _seen.get("seen", {})


def save_seen():
    # 页面每看一下、每干完一轮都要存，都在事件循环里：交给写盘线程（卡顿记录里最多的几处之一）
    diskq.rewrite(SEEN_FILE, json.dumps({"done": turn_done, "seen": seen_at}))


def report_seen(kids: list[str], upto: float):
    """分身、子会话的汇报转回父会话了：它们最后那一轮说的话已经交到父会话手上，不再算未读（不然汇报回传了还亮着未读点，
    嵌套会话几乎全是未读）。记成会话归属的用户看过，时刻取那一轮干完的时刻、不超过拼汇报的时刻 upto：拼完以后又干完的一轮还没报，照样算未读。
    在事件循环里调（seen_at 只在这里改）"""
    changed = False
    for k in kids:
        owner, done = users.owner_of(k), turn_done.get(k)
        if not owner or not done:
            continue
        at = min(done, upto)
        if at > seen_at.get(owner, {}).get(k, 0):
            seen_at.setdefault(owner, {})[k] = at
            changed = True
    if changed:
        save_seen()


def report_seen_backfill() -> int:
    """汇报转回父会话就算已读（report_seen）以前送出的汇报：查看器起来时补记一遍（lifespan）。
    最后那一轮的汇报已经送出（subsessions.delivered），而且这个会话最后干完的就是那一轮（turn_done 不晚于它停下的时刻），
    就记成归属的用户看过、时刻取那一轮干完的时刻；之后又干完、还没报的照样算未读。只往后挪看过的时刻，跑几次结果都一样。返回补记了几个"""
    n = 0
    for k, stopped in subsessions.delivered().items():
        owner, done = users.owner_of(k), turn_done.get(k)
        if owner and done and done <= stopped and done > seen_at.get(owner, {}).get(k, 0):
            seen_at.setdefault(owner, {})[k] = done
            n += 1
    if n:
        save_seen()
    return n


def side_state(t: Tab) -> str | None:
    """侧边栏状态点（和前端 sessions.js 的 sideDot 对开着的标签页的判断一样）：run 正在干活（含查看器在核对额度），
    limit 停在额度上（被拦下、或这一轮停在到达限额上），error 上一轮出了错；闲着是 None。"""
    d = t.driver
    if (d and d.running) or t.prep:
        return "run"
    if (d and d.blocked) or limit_stop(t):
        return "limit"
    if d and d.error:
        return "error"
    return None


@app.get("/api/side/status")
async def side_status(me: Who = Depends(who)):
    """侧边栏的状态点：自己名下（筛法同 /api/side）、此刻不闲着的会话，会话编号 → run / limit / error / unread。
    简洁模式一次只开一个会话，别的会话前端没有标签页、不知道状态，所以由这里给；侧边栏开着时前端每几秒问一次。
    在事件循环里跑，驱动的状态都是在这里改的，读到的是一致的。
    heat 是顺带给的最近动过的会话的冷热（side_heat_map），号用完、冷热变了侧边栏几秒内跟上；旧前端不认，不碍事"""
    return {"states": await asyncio.to_thread(side_states, me), "heat": side_heat_map(me)}


def side_scan() -> dict[str, str]:
    """全部标签页的状态点扫一遍、不分人：会话编号 → run / limit / error（同一会话开了几个标签页取最要紧的）。只看内存"""
    out: dict[str, str] = {}
    for t in list(tabs.values()):
        if (st := side_state(t)) and SIDE_RANK[st] > SIDE_RANK.get(out.get(t.sid), 0):
            out[t.sid] = st
    return out


def side_states(me: Who, scan: dict[str, str] | None = None) -> dict[str, str]:
    """自己名下此刻不闲着的会话 → 状态（见 side_status）。网页对话只看内存里的标签页和驱动；外部会话（API 会话）要查库（listed_states）。
    没打开过、已经释放了的会话没有网页对话在跑，算闲着。分页按状态筛（side_page，在线程池里）也用它，只读，读到半截的也就差一拍。
    scan 是已经扫好的 side_scan()：推送那一趟（side_feed_tick）扫一遍分给所有人，不每人各扫一遍"""
    return side_states_many({me.name: me}, scan)[me.name]


def side_states_many(whos: dict, scan: dict[str, str] | None = None) -> dict:
    """好几个人的 side_states 一起算：人名 → 状态表，每人的结果和单独调 side_states 一样，连顺序也一样（推送靠原文比有没有变）。
    扫好的状态点和干完过的会话（turn_done，所有人的，越攒越多）都只过一遍、每个会话只查一次归属的用户，再分给各人。
    以前推送那一趟每个连着的人各把 turn_done 整个过一遍、每个会话各查一次归属的用户和可见范围，曾是剩下的消耗里最大的一块"""
    out = {name: api_gateway.listed_states(name) for name in whos}
    for sid, st in (side_scan() if scan is None else scan).items():
        if (o := users.owner_of(sid)) not in out or not users.can_see(whos[o], sid) or users.is_archived(sid):
            continue
        if SIDE_RANK[st] > SIDE_RANK.get(out[o].get(sid), 0):
            out[o][sid] = st
    # 闲着的里面有没看过的内容：unread。游客不记看过没有，也就不给
    seen = {name: seen_at.get(name, {}) for name in whos if name}
    for sid, at in list(turn_done.items()) if seen else ():
        if (mine := seen.get(o := users.owner_of(sid))) is None or sid in out[o] or at <= mine.get(sid, 0):
            continue
        if users.can_see(whos[o], sid) and not users.is_archived(sid):
            out[o][sid] = "unread"
    return out


SIDE_FEED_GAP = 2    # 侧边栏推送多久扫一趟（秒）：状态点最多晚这么久，以前轮询是 3 秒
SIDE_BUSY_GAP = 30   # 名下有会话在跑的人，至多隔这么久提醒一次重取列表（别的会话在说话，时间和顺序要跟上；同以前 30 秒重取一次）
side_prev: dict = {"scan": None, "kids": {}}   # 上一趟扫到的状态点和子会话登记，比出哪些变了；None 是还没扫过（没人连着时也清掉）
side_user_last: dict[str, str] = {}   # 上一趟推给每个人的状态点原文：变了（含未读）说明有会话一轮干完，列表的顺序也要跟上
side_busy_at: dict[str, float] = {}   # 上次因为「名下有会话在跑」提醒这个人重取列表的时刻（time.monotonic）


def side_feed_msgs(whos: dict, scan: dict[str, str]) -> dict:
    """（线程里跑）每个人的状态点和冷热各做成一份推送原文：人名 → 原文。外部会话的状态要查库，所以不在事件循环里。
    全部会话只过一遍再分给各人（side_states_many、side_heat_many），连着的人多了也不跟着成倍地扫"""
    states, heats = side_states_many(whos, scan), side_heat_many(whos)
    return {name: json.dumps({"side": {"states": states[name], "heat": heats[name]}}, ensure_ascii=False) for name in whos}


async def side_feed_tick():
    """侧边栏随推送下发的一趟（watch 每 SIDE_FEED_GAP 秒开一趟，有带 side=1 的推送连接才开）：
    - 状态点：扫一遍全部标签页（side_scan），每人一份，和上次推给这条连接的不一样才推 {"side": …}，同 /api/side/status 的回答；
    - 分身药丸：子会话登记变了（开出、升级、拉进来、归档）或者子会话、孙会话的状态点变了，推 {"famDirty": [父会话、祖父会话]}，
      只推给看得到它们的人，前端正看着其中一个才重取 /api/tabs/…/family；
    - 侧边栏列表：名下有会话状态变了、子会话登记变了、点了置顶分组改名标签（side_touched），或者名下有会话在跑、离上次提醒过了 SIDE_BUSY_GAP，
      推 {"sideDirty": 1}，前端侧边栏开着才重取第一页。终端里新建的会话这里不知道，前端另外每 5 分钟兜底取一次"""
    conns = list(side_conns.items())
    scan, kids = side_scan(), subsessions.kids_map()
    prev_scan, prev_kids = side_prev["scan"], side_prev["kids"]
    side_prev.update(scan=scan, kids=kids)
    whos: dict = {}
    for _, me in conns:
        whos.setdefault(me.name, me)
    msgs = await asyncio.to_thread(side_feed_msgs, whos, scan)
    fam: set[str] = set()
    dirty = set(side_touched)
    side_touched.clear()
    if prev_scan is not None:   # 头一趟没有可比的，不提醒
        moved = {s for s in kids.keys() | prev_kids.keys() if kids.get(s) != prev_kids.get(s)}
        flipped = {s for s in scan.keys() | prev_scan.keys() if scan.get(s) != prev_scan.get(s)}
        for s in moved | flipped:
            for m in (kids, prev_kids):
                if p := m.get(s):
                    fam.add(p)
                    if g := m.get(p):   # 左上角第二颗药丸是孙会话
                        fam.add(g)
            if o := users.owner_of(s):
                dirty.add(o)
        for name, m in msgs.items():
            if name in side_user_last and side_user_last[name] != m:
                dirty.add(name)
    side_user_last.clear()
    side_user_last.update(msgs)
    now = time.monotonic()
    for s, st in scan.items():
        if st == "run" and (o := users.owner_of(s)) and o in whos and now - side_busy_at.get(o, 0) >= SIDE_BUSY_GAP:
            side_busy_at[o] = now
            dirty.add(o)
    for queue, me in conns:
        if queue not in side_conns:   # 这一趟算的工夫里断开了
            continue
        if (m := msgs.get(me.name)) and side_sent.get(queue) != m:
            side_sent[queue] = m
            send(queue, m)
        if fam and (seen := sorted(p for p in fam if users.can_see(me, p) and not users.is_archived(p))):
            send(queue, json.dumps({"famDirty": seen}))
        if me.name in dirty:
            send(queue, '{"sideDirty": 1}')


async def side_feed_safe():
    try:
        await side_feed_tick()
    except Exception as e:
        print(f"侧边栏推送那一趟出错：{type(e).__name__}: {e}\n{traceback.format_exc()}", flush=True)


# 回忆（sessions.py ls、grep 的抬头）是另一个进程，看不到内存里的标签页和驱动：后台循环每 LIVE_GAP 秒把此刻不闲着的网页对话
# （side_state：run / limit / error，和侧边栏的状态点同一个判断）连同时刻写进数据目录，变了就写、没变每 LIVE_BEAT 秒也重写一次报个平安，
# 回忆看时刻太旧（sessions.LIVE_STALE）就写明拿不到，不当成都闲着。未读不另写，回忆直接读 side_seen.json。只读实例不写
LIVE_FILE = DATA / "session_live.json"
LIVE_GAP, LIVE_BEAT = 3, 60
live_last = ("", 0.0)   # 上次写进去的内容和时刻（time.monotonic）


def note_live():
    global live_last
    states: dict[str, str] = {}
    for t in list(tabs.values()):
        if (st := side_state(t)) and SIDE_RANK[st] > SIDE_RANK.get(states.get(t.sid), 0):
            states[t.sid] = st
    text, now = json.dumps(states, sort_keys=True), time.monotonic()
    if text != live_last[0] or now - live_last[1] > LIVE_BEAT:
        diskq.rewrite(LIVE_FILE, json.dumps({"ts": time.time(), "states": states}))   # 写盘线程写，写不进去由它打日志
        live_last = (text, now)


class Seen(BaseModel):
    id: str   # 标签页编号（tab_id）


@app.post("/api/side/seen")
async def side_seen(body: Seen, me: Who = Depends(who)):
    """前端报上来：这个人此刻正看着这个会话（正在看的那个、页面在前台；换到它、切回页面、它这一轮干完时都报一次）。
    记下时刻，比它早干完的就不算未读。游客不记"""
    t = tabs.get(body.id)
    if not t:
        raise HTTPException(404, "服务器未载入该会话，请重新打开后重试")
    if not users.can_see(me, t.sid):
        raise HTTPException(403, users.hidden_why(me))
    if me.name:
        seen_at.setdefault(me.name, {})[t.sid] = time.time()
        save_seen()
        if err := diskq.error(SEEN_FILE):   # 这次交出去的还没写，报的是上一次写这个文件时的错
            raise HTTPException(500, f"无法记录已读状态：{err}")
    return {"ok": True}


# 侧边栏置顶（手机上往右划一行露出主题色的底，松手就钉住或取消）：人 → 置顶的会话编号（tab_id）。
# 跟着网页账号存，哪台设备都一样，各人只管自己的；游客不能置顶。归档的、不归自己了的照样留在单子里，side_rows 列不出来也就不显示
PINS_FILE = DATA / "session_pins.json"
try:
    pins: dict[str, list[str]] = json.loads(PINS_FILE.read_text())
except (OSError, ValueError):
    pins = {}


class Pin(BaseModel):
    id: str        # 会话编号（侧边栏卡片的 id）
    pinned: bool


@app.post("/api/side/pin")
async def side_pin(body: Pin, me: Who = Depends(who)):
    """置顶或取消置顶侧边栏里的一个会话，只动 session_pins.json，只读模式也能改。"""
    if not me.name:
        raise HTTPException(403, "请登录后置顶会话")
    old = pins.get(me.name, [])
    mine = [i for i in old if i != body.id]
    pins[me.name] = [body.id, *mine] if body.pinned else mine
    try:
        await saved(diskq.rewrite_wait(PINS_FILE, json.dumps(pins)), "置顶")
    except HTTPException:
        pins[me.name] = old   # 没存上就当没改，免得重启前后不一样；写盘线程排着重试的是没撤回的那份，换成撤回后的
        diskq.rewrite(PINS_FILE, json.dumps(pins))
        raise
    side_touched.add(me.name)   # 别的设备上的侧边栏跟上（side_feed_tick）
    return {"ok": True}


# 会话分组（groups.py）：侧边栏里各人自己的文件夹。下面几个是网页上的入口（会话菜单「移到分组」、拖进组、组的「⋯」），
# 会话里的 ccgroup 走人设卡套接字（group_listing、group_target、group_rename 设给 groups）。都是同步接口：在线程池里等写盘线程写进去
class GroupName(BaseModel):
    name: str


class GroupMove(BaseModel):
    paths: list[str]            # 会话的路径（侧边栏卡片的 path）
    group: str | None = None    # 组 id；None 是移出分组


def group_call(fn, *a):
    try:
        return fn(*a)
    except groups.Bad as e:
        raise HTTPException(400, str(e)) from None


def group_user(me: Who) -> str:
    if not me.name:
        raise HTTPException(403, "请登录后使用分组")
    side_touched.add(me.name)   # 网页上的分组操作都经过这里：别的设备上的侧边栏跟上（side_feed_tick）
    return me.name


@app.post("/api/side/groups")
def group_new(body: GroupName, me: Who = Depends(who)):
    """新建一个分组（只读模式也能建：只动 session_groups.json）。"""
    return {"group": group_call(groups.create, group_user(me), body.name)}


@app.post("/api/side/groups/{gid}")
def group_rename(gid: str, body: GroupName, me: Who = Depends(who)):
    return {"group": group_call(groups.rename, group_user(me), gid, body.name)}


@app.delete("/api/side/groups/{gid}")
def group_delete(gid: str, me: Who = Depends(who)):
    """删掉分组：组里的会话回到「最近」，会话本身不动。"""
    name, n = group_call(groups.remove, group_user(me), gid)
    return {"name": name, "count": n}


@app.post("/api/side/move")
def group_move(body: GroupMove, me: Who = Depends(who)):
    """把会话放进分组或移出分组。能挪哪些照网页上的权限：看得到、没归档；分身、子会话跟着父会话走，不单独挪。"""
    user = group_user(me)
    if not body.paths:
        raise HTTPException(400, "没有要挪的会话")
    sids = []
    for p in body.paths:
        if p.startswith("api-session/"):
            raise HTTPException(400, "API 会话不能分组")
        sid = users.sid_of(p)
        check_see(me, sid)
        check_alive(sid)
        sids.append(sid)
    if any(subsessions.parent_of(s) for s in sids):
        root = side_root(side_rows(me, 1, calls.snapshot(project_roots(me))))
        if kid := next((s for s in sids if root(s) != s), None):
            raise HTTPException(400, f"「{sub_title(kid) or kid[:8]}」跟着它的父会话「{sub_title(root(kid)) or root(kid)[:8]}」走，请挪父会话")
    return {"group": body.group, "name": group_call(groups.move, user, sids, body.group)}


def group_who(user: str) -> Who:
    return Who(user, user in users.ADMINS) if users.MULTI else users.MASTER


def group_listing(user: str) -> list[dict]:
    """ccgroup ls、mv：侧边栏里这个人自己的会话（连测试会话），最近更新的在前，带名字和跟着走的那一层（groups.listing）。"""
    me = group_who(user)
    rows = side_rows(me, 1, calls.snapshot(project_roots(me)))
    root = side_root(rows)
    out = []
    for r in rows:
        if str(r[4]).startswith("api-session/"):
            continue
        sid = users.sid_of(r[4])
        try:
            title = titles.get(tab_id(r[4])) or sub_interim(sid) or read_title(r[4], r[2], r[3])
        except OSError:   # 刚被删掉、读不了：照样列出编号，名字空着
            title = ""
        out.append({"sid": sid, "title": title, "mtime": r[2], "head": root(sid)})
    return out


def group_target(user: str, prefix: str, rename: bool, archived: bool = False) -> tuple[str, str, Path]:
    """ccgroup 要动的会话（groups.target）：按编号开头在这个人看得到的会话里找（看不到的当成没有，不透露别人有哪些会话），
    归档的（archived=True 是取消归档要找的，这时只认归档的）、工作流的不认；改名还要照网页改名核对能不能用它（used_tab 那一关），
    独立环境的会话改不了。
    返回 (会话编号, 名字, 记录的路径)：路径和侧边栏卡片用的是同一条（根目录下的项目目录里），标签按它的标签页编号存"""
    me = group_who(user)
    roots = list(project_roots(me))
    snap = calls.snapshot(roots)
    hits = {sid: root / rel for root in roots for sid, rel in (snap.mains.get(str(root)) or {}).items()
            if sid.startswith(prefix) and users.can_see(me, sid)}
    if not hits:
        raise groups.Bad(f"找不到编号以 {prefix} 开头、用户看得到的会话（`ccgroup ls` 或回忆里有编号）")
    if len(hits) > 1:
        raise groups.Bad(f"编号以 {prefix} 开头的会话不止一个，多写几位")
    sid, path = hits.popitem()
    if archived and not users.is_archived(sid):
        raise groups.Bad(f"{sid[:8]} 没有归档")
    if not archived and users.is_archived(sid):
        raise groups.Bad(users.archived_why(sid, f"要用先取消归档（`{groups.CLIENT} unarchive {prefix}`，用户明确要求时才做）"))
    if workflows.is_run(sid):
        raise groups.Bad("那是工作流的记录，不是会话")
    if rename:
        if isolation.for_sid(sid):
            raise groups.Bad("那是独立环境的会话，不能在这里改名")
        if why := users.use_why(me, sid):
            raise groups.Bad(why)
    try:
        title = sub_title(sid)
    except OSError:
        title = ""
    return sid, title, path


def group_tags(user: str, sid: str, path: Path, add: list[str], drop: list[str]) -> tuple[list[str], list[str]]:
    """ccgroup tag（groups.tag_session）：在会话现有的标签上加几个、去掉几个，别的照旧，分组不动；返回 (原来的, 现在的)。
    什么都不加不去就是查看。写入走网页改标签那一条（tag_session），权限一样。"""
    tid = tab_id(path)
    tid_sid[tid] = sid   # 网页那条按标签页编号认会话：列过它才认得，这里就是在列它
    now = list(tags.get(tid, []))
    if not add and not drop:
        return now, now
    new = [t for t in now if t not in drop] + [t for t in add if t not in now]
    if clean_tags(new) != new:   # 网页那条会截短、限个数，这里先说清楚，不悄悄截掉
        raise groups.Bad(f"标签每个最多 24 个字、一个会话最多 20 个，改完会是 {len(new)} 个：" + "、".join(new))
    try:
        return now, tag_session(group_who(user), tid, new)
    except HTTPException as e:
        raise groups.Bad(str(e.detail)) from None


def group_rename(user: str, sid: str, name: str, force: bool, other: bool) -> str:
    """ccgroup name：给别的会话改名（groups.rename_session），规矩同 ccname（naming.set_for），等那个会话停下由 apply_names 写进去。"""
    tab = next((t for t in list(tabs.values()) if t.sid == sid), None)
    if tab:
        title = tab.session.info.get("customTitle") or ""
    elif f"birth-{sid}" in births:
        title = ""
    elif path := calls.find(sid):
        title = last_custom_title(path)
    else:
        raise groups.Bad("找不到这个会话的记录")
    try:
        return naming.set_for(sid, name, force, title, other=other)
    except HTTPException as e:
        raise groups.Bad(str(e.detail)) from None


def sub_cold(sid: str) -> str:
    """会话的缓存是不是冷了：冷了（或者还没调用过、没什么可凉的）是空字符串，否则是说给 AI 听的原因（热着多久、估不出来）。"""
    w = sub_warmth(sid)
    if w is None or (w.get("ago") is None and not w.get("err")):
        return ""
    if w.get("err") or w.get("warm"):
        return heat.line(w)
    return ""


def group_archive(user: str, sids: list[str], on: bool, caller: str, force: bool) -> list[list[tuple[str, str]]]:
    """ccgroup archive、unarchive（groups.archive_session）：走网页那一条（archive_family），权限、一家子一起、在跑的拒绝都一样。
    会话自己整理名下的小会话不用等用户开口：归档自己开出的（一层层往下的）分身、子会话，要它们连同底下的都冷了；
    别的会话、还热着的，只在用户明确要求时归档，那时加 force。几个都先核对完再动，有一个不成就都不动。
    返回每个点名的会话动到的 [(会话编号, 名字)]，自己在最前；取消归档时跟着父会话一起回来过的是空的。"""
    me = group_who(user)
    if on:
        mine = set(family_of(caller)[1:])
        for s in sids:
            fam = family_of(s)
            name = f"「{sub_title(s) or s[:8]}」"
            if not force:
                if s not in mine:
                    raise groups.Bad(f"{name}不是这个会话开出的分身、子会话：别的会话只在用户明确要求时才归档，用户要求了就加 --force")
                if warm := next(((k, why) for k in fam if (why := sub_cold(k))), None):
                    k, why = warm
                    raise groups.Bad(f"{name if k == s else f'{name}底下的「{sub_title(k) or k[:8]}」'}还没冷（{why}）："
                                     "自己整理名下的分身、子会话只归档冷掉的，用户明确要你归档它时加 --force")
            if why := users.archive_why(me, s):
                raise groups.Bad(why)
            if live := [k for k in fam if busy_sid(k)]:
                raise groups.Bad(f"{name}" + ("" if live == [s] else "和它的分身、子会话里，"
                                 + "、".join(f"「{sub_title(k) or k[:8]}」" for k in live)) + "正在运行，请等停下后再归档")
    out = []
    for s in sids:
        try:
            fam = archive_family(me, s, on)
        except HTTPException as e:
            raise groups.Bad(str(e.detail)) from None
        out.append([(k, sub_title(k)) for k in fam])
    return out


def group_archived(user: str) -> list[dict]:
    """ccgroup ls --archived（groups.archived_list）：这个人看得到的归档会话，最近归档的在前：[{sid, title, ts, by}]。"""
    me = group_who(user)
    out = []
    for sid, rec in sorted(users.archived.items(), key=lambda kv: -kv[1].get("ts", 0)):
        if not users.can_see(me, sid) or workflows.is_run(sid):
            continue
        try:
            title = sub_title(sid)
        except OSError:
            title = ""
        out.append({"sid": sid, "title": title, "ts": rec.get("ts", 0), "by": rec.get("by") or ""})
    return out


groups.listing, groups.target, groups.rename_session, groups.tag_session = group_listing, group_target, group_rename, group_tags
groups.archive_session, groups.archived_list = group_archive, group_archived
groups.CLIENT = str(Path(__file__).parent / "ccgroup")


# ---------- 用户（见 users.py）----------

class Cred(BaseModel):
    name: str
    password: str


def with_login(response: Response, token: str, me: Who) -> dict:
    """发 cookie：只给服务器看（httponly），30 天；局域网是 http，不加 secure。"""
    response.set_cookie(users.COOKIE, token, max_age=users.LOGIN_DAYS * 86400, httponly=True, samesite="lax")
    return users.me_info(me)


@app.get("/api/me")
def get_me(me: Who = Depends(who)):
    # devices：这个实例有没有「设备」页（开了 ssh 门卫、对话模式），登录了才给入口。personas：「人设卡」页，对话模式就有（游客也能看、能选公开的）
    # todos：侧边栏的「待办」入口（todos.py），对话模式、登录了才有（待办按网页账号存，游客没有）
    # screenClock：浏览器记屏幕时间、报给 /api/screen/report（screenclock.py），登录了才记；旧后端不给，前端就什么都不装
    return {**users.me_info(me), "devices": devices.ENABLED and not config.readonly and bool(me.name),
            "personas": not config.readonly, "todos": not config.readonly and bool(me.name),
            "screenClock": bool(me.name)}


# ---------- 头像（见 users.set_avatar、js/avatar.js）：只有本人取得到、换得了自己的 ----------

@app.get("/api/avatar")
def get_avatar(me: Who = Depends(who)):
    """自己的头像。地址带着版本（?v=），换了头像地址就变，所以能长缓存；只给本人（private）"""
    got = users.avatar_file(me)
    if not got or not got[0].is_file():
        raise HTTPException(404, "未设置头像")
    return FileResponse(got[0], media_type=got[1], headers={"Cache-Control": "private, max-age=31536000, immutable"})


@app.put("/api/avatar")
async def put_avatar(request: Request, me: Who = Depends(who)):
    """换头像：请求体就是图片。边收边数，超过上限当场拒收，不先整个读进内存"""
    if int(request.headers.get("content-length") or 0) > users.AVATAR_MAX:
        raise HTTPException(413, f"头像不能超过 {users.AVATAR_MAX // 1024} KB")
    data = bytearray()
    async for chunk in request.stream():
        data += chunk
        if len(data) > users.AVATAR_MAX:
            raise HTTPException(413, f"头像不能超过 {users.AVATAR_MAX // 1024} KB")
    return {"avatar": await asyncio.to_thread(users.set_avatar, me, bytes(data))}


@app.delete("/api/avatar")
def delete_avatar(me: Who = Depends(who)):
    """恢复成文字头像"""
    return {"avatar": users.set_avatar(me, None)}


# ---------- 人设卡（见 personas.py）：建、改、公开、删、设默认；新建会话时选一张 ----------

def persona_call(fn, *args, **kw):
    try:
        return fn(*args, **kw)
    except personas.Bad as e:
        raise HTTPException(400, str(e))


class PersonaFile(BaseModel):
    name: str
    text: str | None = None   # 新加的带全文
    sha: str | None = None    # 留着原来的（或者复制别人的卡时沿用）只交指纹，几十 MB 的资料不用来回传


class PersonaScript(BaseModel):
    name: str
    text: str


class PersonaBody(BaseModel):
    name: str | None = None
    text: str | None = None
    public: bool | None = None
    files: list[PersonaFile] | None = None       # 补充资料，整份替换；不给就是不改
    hooks: dict | None = None                    # 钩子，写法同 settings.json 的 hooks（见 personas.py），整份替换
    scripts: list[PersonaScript] | None = None   # 钩子用的脚本，整份替换


class PersonaDefault(BaseModel):
    id: str | None = None   # 空：新建会话默认不用人设卡


@app.get("/api/personas")
def persona_list(me: Who = Depends(who)):
    return personas.overview(me.name)


@app.post("/api/personas", dependencies=[Depends(full_only)])
def persona_new(body: PersonaBody, me: Who = Depends(who)):
    return persona_call(personas.create, me.name, body.name or "", body.text or "", bool(body.public),
                        [f.model_dump() for f in body.files or []], body.hooks, [s.model_dump() for s in body.scripts or []])


@app.get("/api/personas/{cid}")
def persona_get(cid: str, me: Who = Depends(who)):
    """一张卡连脚本的全文（列表里只有脚本名和字数）：编辑、复制成自己的、第一次用之前弹窗给人看的时候取。"""
    return persona_call(personas.card, me.name, cid)


@app.post("/api/personas/default", dependencies=[Depends(full_only)])
def persona_default(body: PersonaDefault, me: Who = Depends(who)):
    persona_call(personas.set_default, me.name, body.id or None)
    return personas.overview(me.name)


@app.put("/api/personas/{cid}", dependencies=[Depends(full_only)])
def persona_edit(cid: str, body: PersonaBody, me: Who = Depends(who)):
    return persona_call(personas.update, me.name, cid, body.name, body.text, body.public, admin=me.admin,
                        files=None if body.files is None else [f.model_dump() for f in body.files], hooks=body.hooks,
                        scripts=None if body.scripts is None else [s.model_dump() for s in body.scripts])


@app.delete("/api/personas/{cid}", dependencies=[Depends(full_only)])
def persona_delete(cid: str, me: Who = Depends(who)):
    return {"name": persona_call(personas.delete, me.name, cid)}


# ---------- 待办（清单入口，见 todos.py）：侧边栏「待办」页列出登记的清单文件、快速新建、改几样（攒成操作，AI 下次读清单时写进文件）、勾选几条发到新会话 ----------

def todo_call(fn, *args, **kw):
    try:
        return fn(*args, **kw)
    except todos.Bad as e:
        raise HTTPException(400, str(e))


def todo_tag(user: str, sid: str, group: str):
    """分组名当会话标签（todos.on_take）：认领了有分组的待办、待办换了分组时，给正在做它的会话加上这个标签，原有的不动。
    找不到会话记录、标签已经满了就记一行日志：待办照样认领、改好，标签是顺带的"""
    p = calls.find(sid)
    if not p:
        print(f"待办分组「{group}」没能打到会话 {sid} 上：找不到它的会话记录", flush=True)
        return
    tid = tab_id(p)
    have = tags.get(tid, [])
    if group in have:
        return
    if len(have) >= 20:   # clean_tags 最多留 20 个
        print(f"待办分组「{group}」没能打到会话 {sid} 上：它已经有 20 个标签", flush=True)
        return
    tid_sid[tid] = sid
    remember_tags(tid, have + [group])


todos.on_take = todo_tag


def todo_me(me: Who) -> str:
    if not me.name:
        raise HTTPException(403, "待办只给登录的用户用")
    return me.name


class TodoBody(BaseModel):
    """新建、修改：给了的字段才动（exclude_unset），null 是清掉。重要性、时限、耗时是 {v, src}，网页上点的 src 是 user"""
    title: str | None = None
    group: str | None = None
    parent: str | None = None
    level: int | None = None
    status: str | None = None
    importance: dict | None = None
    deadline: dict | None = None
    effort: dict | None = None
    summary: str | None = None
    body: str | None = None
    dir: str | None = None


def todo_view(me: Who) -> dict:
    """待办页要的全部：分组、每条待办（日志换成算好的会话链接，不整本给）、挂着的会话各自的卡片和此刻的状态点。
    会话卡片和侧边栏「最近」同一种（card_of）；找不到、看不到的写 missing，归档了的写 archived。
    正在做它的会话归档了就放手（记进日志），页面上不再挂在「正在做」底下。
    共用的待办（todos_shared）里另一个实例上的会话这边找不到，写 elsewhere（那个实例的端口），页面上照实写在哪"""
    user = todo_me(me)
    book = todo_call(todos.overview, user)
    marks = {x["sid"]: x.get("at", "") for it in book["items"].values() for v in todos.links(it).values() for x in v}
    cards = {sid: {"sid": sid, "missing": True, "elsewhere": at} for sid, at in marks.items() if at and at != todos.HERE}
    sids = set(marks) - set(cards)
    snap = calls.snapshot(project_roots(me)) if sids else None
    states = side_states(me) if sids else {}
    gone = []
    for sid in sids:
        p = calls.find_in(snap, sid)
        if not p or not users.can_see(me, sid):
            cards[sid] = {"sid": sid, "missing": True}
            continue
        try:
            mtime, size = mtime_size(p, snap)
        except OSError:
            cards[sid] = {"sid": sid, "missing": True}
            continue
        shelved = users.is_archived(sid)
        cards[sid] = {**card_of(p, mtime, size, snap), "sid": sid, "state": states.get(sid), "archived": shelved}
        if shelved:
            gone.append(sid)
    for sid in gone:
        if any(w["sid"] == sid for it in book["items"].values() for w in it["working"]):
            todo_call(todos.drop_session, user, sid, "会话已归档")
            book = todo_call(todos.overview, user)
    items = [{**{k: v for k, v in it.items() if k != "log"}, "links": todos.links(it)} for it in book["items"].values()]
    # lists：登记的几份清单（在哪、哪份默认、读不出来或格式不对的原因）；pending：网页上攒着、还没写进文件的操作有几条（见 todos.py 开头）
    return {"groups": book["groups"], "items": items, "sessions": cards, "lists": book.get("lists", []), "pending": book.get("pending", 0),
            "max": {"title": todos.MAX_TITLE, "group": todos.MAX_GROUP, "summary": todos.MAX_SUMMARY}}


@app.get("/api/todos")
def todo_list(me: Who = Depends(who)):
    return todo_view(me)


@app.post("/api/todos", dependencies=[Depends(full_only)])
def todo_new(body: TodoBody, me: Who = Depends(who)):
    it = todo_call(todos.add, todo_me(me), body.model_dump(exclude_unset=True))
    return {**{k: v for k, v in it.items() if k != "log"}, "links": todos.links(it)}


@app.put("/api/todos/{tid}", dependencies=[Depends(full_only)])
def todo_edit(tid: str, body: TodoBody, me: Who = Depends(who)):
    it, _ = todo_call(todos.edit, todo_me(me), tid, body.model_dump(exclude_unset=True))
    return {**{k: v for k, v in it.items() if k != "log"}, "links": todos.links(it)}


@app.post("/api/register")
def register(body: Cred, response: Response):
    """注册完直接登录。新注册的人用共用环境（users.register 存 sharedEnv），不再顺手建独立环境：独立环境要弃用了。"""
    token = users.register(body.name, body.password)
    return with_login(response, token, users.identify(token))


@app.post("/api/login")
def login(body: Cred, response: Response):
    token = users.login(body.name, body.password)
    return with_login(response, token, users.identify(token))


@app.post("/api/logout")
def logout(request: Request, response: Response):
    users.logout(request.cookies.get(users.COOKIE))
    response.delete_cookie(users.COOKIE)
    return users.me_info(users.GUEST)


class PasswordBody(BaseModel):
    old: str
    new: str


@app.post("/api/password")
def change_password(body: PasswordBody, request: Request, response: Response):
    """改自己的密码。别的设备上的登录随之失效，这台换一张新的凭据接着用。"""
    me = who(request)
    token = users.change_password(me, body.old, body.new)
    return with_login(response, token, me)


@app.get("/api/users")
def list_users(me: Who = Depends(who)):
    """全部用户名：选可见范围、查看器账号换主人时用。游客用不上，也不给看。"""
    if not me.name:
        raise HTTPException(401, "请登录后查看用户列表")
    return {"users": users.names()}


def session_titles(sids, snap: calls.Snapshot | None = None) -> dict[str, dict]:
    """账本里列会话用：会话编号 → 标题和路径（找不到文件的只给编号）。
    给了清点（账本页那次现清点）就从里面找文件、拿修改时间和大小：以前每个会话经小助手问一次在不在、两次大小和修改时间，
    名下几千个会话的人光这一步就要好几秒，账本本身只要零点几秒"""
    out = {}
    for sid in sids:
        hit = calls.find_in(snap, sid) if snap is not None else calls.find(sid)
        if hit:
            with contextlib.suppress(OSError):
                st = snap.stats.get(str(hit)) if snap is not None else None
                mtime, size = (st[1], st[0]) if st else (hit.stat().st_mtime, None)
                out[sid] = {"title": titles.get(tab_id(hit)) or read_title(hit, mtime, size), "path": str(hit)}
    return out


def with_titles(led: dict, snap: calls.Snapshot | None = None) -> dict:
    names = session_titles((s["sid"] for s in led["sessions"] if s.get("source") != "api"), snap)
    key_names = {"api-" + k["id"]: k["name"] for k in api_gateway._ACTIVE.keys.list(led["name"])}
    for s in led["sessions"]:
        if s.get("source") == "api":
            rec = api_gateway._ACTIVE.conversations.get(s["sid"])
            s["title"] = "API · " + (rec["key_name"] if rec else key_names.get(s["sid"], "历史密钥"))
            if rec:
                s["path"] = "api-session/" + s["sid"] + ".jsonl"
        else:
            s.update(names.get(s["sid"], {}))
    return led


@app.get("/api/ledger")
def my_ledger(me: Who = Depends(who)):
    """自己的账：收到的每一笔、名下每个会话在限量号上花了多少、余额。"""
    if not me.name:
        raise HTTPException(401, "游客没有账本，请登录后查看")
    # 账本页现清点一趟：不给清点就用几秒内共用的那趟（users.shared_snapshot），刚写下的调用可能还没进来；配名字也从这次清点里找文件
    snap = users.all_sessions_snapshot()
    return with_titles(users.ledger(me.name, snap), snap)


# ---------- 账号页的几张图（stats.py，前端 js/stats.js）----------

@app.get("/api/balance-history")
def balance_history(days: float = 30, me: Who = Depends(who)):
    """余额最近 days 天的曲线，每小时一个点，最后一点就是此刻的余额（和账本同一个数）"""
    if not me.name:
        raise HTTPException(401, "游客没有账本，请登录后查看")
    return stats.balance_series(me.name, max(1.0, min(days, 31)))


@app.get("/api/owned")
def owned_accounts(me: Who = Depends(who)):
    """自己是号主的号：起算以后自己和别人各在上面花了多少、几个人用过（号的额度、到期时间前端从额度接口拿）"""
    if not me.name:
        raise HTTPException(401, "请登录后查看")
    return {"accounts": stats.owned(me.name)}


@app.get("/api/usage-stats")
def usage_stats(days: float = 3, user: str | None = None, me: Who = Depends(who)):
    """用量统计页：user 不给是自己，all 是所有人，查看器账号还能写某个人。花得最多的几个会话配上名字（看得到的才配）"""
    out = stats.usage(me, days, user)
    top = out["sessions"].get("top") or []
    names = session_titles(s["sid"] for s in top if not s["sid"].startswith("api-"))
    for s in top:
        s["title"] = "API 调用" if s["sid"].startswith("api-") else (names.get(s["sid"]) or {}).get("title") or ""
    # 屏幕时间实测里看得最久的几个会话（stats.usage 只在看自己或查看器账号看时给）
    seen = (out.get("screen") or {}).get("sessions") or []
    names = session_titles(s["sid"] for s in seen if s["sid"] and not s["sid"].startswith(("tab:", "new")))
    for s in seen:
        s["title"] = (names.get(s["sid"]) or {}).get("title") or ""
    return out


@app.post("/api/screen/report")
async def screen_report(request: Request, me: Who = Depends(who)):
    """屏幕时间实测（screenclock.py、js/screen-clock.js）：浏览器每分钟报一次，转到后台时用 sendBeacon 补报（发的是纯文本，这里自己解析）。
    记到登录的人名下，批次里不带人名，替不了别人报；标签页只换成这个人看得到的会话。读写盘在线程里做，事件循环不等"""
    if not me.name:
        raise HTTPException(401, "请登录后再记屏幕时间")
    raw = await request.body()
    if len(raw) > screenclock.MAX_BODY:
        raise HTTPException(413, "屏幕时间：一次报的太多了")
    try:
        body = json.loads(raw)
    except ValueError:
        raise HTTPException(400, "屏幕时间：报上来的不是 JSON")

    def sid_of(tid):
        tab = tabs.get(tid)
        return tab.sid if tab and users.can_see(me, tab.sid) else None
    try:
        return await asyncio.to_thread(screenclock.receive, me.name, body, sid_of)
    except ValueError as e:
        raise HTTPException(400, f"屏幕时间：{e}")


@app.get("/api/screen-time")
def screen_time(day: str | None = None, user: str | None = None, me: Who = Depends(who)):
    """某人某一天的屏幕时间实测（日报、按待办分时间用）：每个钟点、每台设备、每个会话、每个气泡的分钟数。
    day 不给是今天；user 不给是自己，查看器账号能看别人。会话配上名字（看得到的才配）"""
    if not me.name:
        raise HTTPException(401, "请登录后查看屏幕时间")
    whom = user or me.name
    if whom != me.name and not me.admin:
        raise HTTPException(403, "只有查看器账号可以查看其他用户的屏幕时间")
    try:
        out = screenclock.day_detail(day or time.strftime("%Y-%m-%d"), whom)
    except ValueError:
        raise HTTPException(400, f"日期要写成 {time.strftime('%Y-%m-%d')} 这样")
    sids = [s["sid"] for s in out["sessions"] if s["sid"] and not s["sid"].startswith(("tab:", "new"))]
    names = session_titles(sids)
    for s in out["sessions"]:
        s["title"] = (names.get(s["sid"]) or {}).get("title") or ""
    return out


@app.get("/api/board")
def balance_board(mins: float | None = None):
    """余额看板：除查看器账号以外每个人的余额，按余额从多到少。谁都能看（游客也能），不含账本明细。
    给了 mins 就再带上每人最近这么多分钟的用量，前端拿来排序（和用户管理一样）。"""
    return {"users": users.board(recent_since(mins)), "overdraft": users.OVERDRAFT}


@app.get("/api/admin/users")
def admin_users(mins: float | None = None, me: Who = Depends(who)):
    """用户名单和每人的账；给了 mins 就再带上每人（和无主会话）最近这么多分钟的用量。"""
    users.need_admin(me)
    return users.roster(recent_since(mins))


TRAFFIC_ALERT_PER_HOUR = 1024 ** 3   # 一个会话一小时里往外传超过这么多就标红（出过一个会话一小时空转传掉好几 GB 的事）


def cost_audit_access(account: str, me: Who):
    if not me.name or not (me.admin or owns(me.name, account)):
        raise HTTPException(403, '只有号主或查看器账号可以查看平台账单')
    if not platform_costs.enabled(account):
        raise HTTPException(404, '此账号尚未开启平台账单查询')


@app.get('/api/platform-costs/{account}')
def get_platform_costs(account: str, limit: int = 100, me: Who = Depends(who)):
    cost_audit_access(account, me)
    try:
        return JSONResponse(platform_costs.report(account, limit), headers={'Cache-Control': 'no-store'})
    except platform_costs.CostError as exc:
        raise HTTPException(400, str(exc)) from None
    except (OSError, platform_costs.sqlite3.Error) as exc:
        raise HTTPException(503, f'平台账单存盘读不了（{type(exc).__name__}）') from None


@app.post('/api/platform-costs/{account}/refresh')
def refresh_platform_costs(account: str, me: Who = Depends(who)):
    cost_audit_access(account, me)
    if config.readonly:
        raise HTTPException(403, '只读实例不能同步平台账单')
    try:
        platform_costs.sync(account)
        return JSONResponse(platform_costs.report(account), headers={'Cache-Control': 'no-store'})
    except platform_costs.CostError as exc:
        raise HTTPException(502, str(exc)) from None
    except (OSError, platform_costs.sqlite3.Error) as exc:
        raise HTTPException(503, f'平台账单同步存不下来（{type(exc).__name__}）') from None


@app.get('/platform-costs')
def platform_costs_page(account: str, me: Who = Depends(who)):
    cost_audit_access(account, me)
    return FileResponse(HERE / 'static/platform-costs.html', headers={'Cache-Control': 'no-store'})


@app.get("/api/admin/traffic")
def admin_traffic(hours: float = 24, me: Who = Depends(who)):
    """流量（查看器账号）：网络闸门记下的每条连接（gate.py「数字节」、数据目录的 traffic.jsonl），最近 hours 小时按会话、按号加起来。
    按会话：这个会话的 CLI 自己的连接（GPT 号到本机翻译层的那段也算，量的就是它发出去的请求）；按号：真正出网的部分
    （不算本机那段，翻译层去 chatgpt.com 的算在号上，分不到会话）。某个小时传得特别多的会话标出来（alert）。
    文件读不了要报错，不能当成没有流量。"""
    users.need_admin(me)
    since = time.time() - hours * 3600
    path = DATA / "traffic.jsonl"
    sess: dict[str, dict] = {}
    accts: dict[str, dict] = {}
    if path.exists():   # 还没记过一条（新装的闸门还没有连接结束过）是真的没有
        try:
            with open(path) as f:
                for line in f:
                    try:
                        r = json.loads(line)
                    except ValueError:
                        continue
                    if r.get("t", 0) < since:
                        continue
                    if not r.get("local"):
                        a = accts.setdefault(r.get("account") or "?", {"account": r.get("account"), "up": 0, "down": 0, "n": 0})
                        a["up"] += r["up"]
                        a["down"] += r["down"]
                        a["n"] += 1
                    if sid := r.get("session"):
                        s = sess.setdefault(sid, {"sid": sid, "account": r.get("account"), "up": 0, "down": 0, "n": 0, "hours": {}})
                        s["up"] += r["up"]
                        s["down"] += r["down"]
                        s["n"] += 1
                        h = int(r["t"] // 3600)
                        s["hours"][h] = s["hours"].get(h, 0) + r["up"]
        except OSError as e:
            raise HTTPException(500, f"无法读取流量记录 {path}：{e}")
    names = session_titles(sess)
    out = []
    for s in sess.values():
        peak = max(s.pop("hours").values(), default=0)
        out.append({**s, **names.get(s["sid"], {}), "owner": users.owner_of(s["sid"]), "peakHour": peak,
                    "alert": peak >= TRAFFIC_ALERT_PER_HOUR})
    out.sort(key=lambda x: -x["up"])
    return {"hours": hours, "sessions": out, "accounts": sorted(accts.values(), key=lambda x: -x["up"]),
            "alertPerHour": TRAFFIC_ALERT_PER_HOUR}


@app.get("/api/admin/ledger")
def admin_ledger(name: str, me: Who = Depends(who)):
    users.need_admin(me)
    snap = users.all_sessions_snapshot()   # 现清点，理由同 my_ledger
    return with_titles(users.ledger(name, snap), snap)


class GrantBody(BaseModel):
    user: str
    amount: float
    note: str = ""


@app.post("/api/admin/grant")
def admin_grant(body: GrantBody, me: Who = Depends(who)):
    """发额度（负数就是扣回来），单位是点（5 小时额度的百分之几）。
    发完前端自己重取名单（要带上最近 N 分钟的用量），这里只回这一笔。"""
    return users.grant(me, body.user, body.amount, body.note)


class GrantPlanBody(BaseModel):
    user: str
    amount: float
    note: str = ""
    parts: int = users.PLAN_PARTS
    days: float = users.PLAN_DAYS
    start: float | None = None   # 开始时刻（unix 秒），不给就是现在；可以是以前


@app.post("/api/admin/grant-plan")
def admin_grant_plan(body: GrantPlanBody, me: Who = Depends(who)):
    """额度计划（users.grant_plan）：总额分几期发，从开始时刻发第一期，之后每隔几天到期一期。单位同发额度，是点。
    界面上只填总额和开始日期，期数和间隔用默认的（4 期、每 7 天）。回这份计划，前端自己重取名单。"""
    return users.grant_plan(me, body.user, body.amount, body.note, body.parts, body.days, body.start)


class PlanIdBody(BaseModel):
    id: str


@app.post("/api/admin/grant-plan/revoke")
def admin_revoke_plan(body: PlanIdBody, me: Who = Depends(who)):
    """撤销额度计划：当作没发生过，已经发了的几期一起收回（users.revoke_plan）。"""
    return users.revoke_plan(me, body.id)


@app.post("/api/admin/password")
def admin_password(body: Cred, me: Who = Depends(who)):
    """给忘了密码的人重设一个；这个人在所有设备上的登录都失效。"""
    users.reset_password(me, body.name, body.password)
    return {"ok": True}


class NewUserBody(BaseModel):
    name: str
    on: bool


@app.post("/api/admin/newuser")
def admin_newuser(body: NewUserBody, me: Who = Depends(who)):
    """查看器账号改某人只用独立环境（on）还是也能选共用环境（users.set_new；接口名沿用以前的新用户）。只改界面上怎么给他看：
    已经建好的独立环境、已有的会话都不动；改成只用独立环境时他还没有独立环境，下次打开网页会自动建。"""
    users.set_new(me, body.name, body.on)
    return {"ok": True, "newUser": users.is_new(body.name)}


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


@app.get("/pc-setup/{name}")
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


@app.post("/pc-setup/{name}")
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


@app.get("/api/devices")
def device_list(me: Who = Depends(who)):
    # work：认得会话的工作设备（workdev.py）；旧后端没有这个键，前端就不出工作设备这一项
    return {**device_call(devices.overview, device_user(me)), "work": True}


@app.post("/api/devices/links")
def device_new_link(me: Who = Depends(who)):
    return device_call(devices.create_link, device_user(me))


@app.get("/api/devices/links/{tok}")
def device_link(tok: str, me: Who = Depends(who)):
    return device_call(devices.link_state, tok, device_user(me))


class ServerBody(BaseModel):
    name: str
    login: str
    host: str
    port: int = 22
    via: str | None = None


@app.post("/api/devices/servers")
def device_add_server(body: ServerBody, me: Who = Depends(who)):
    return device_call(devices.add_server, device_user(me), body.name, body.login, body.host, body.port, body.via)


@app.post("/api/devices/{name}/server")
def device_edit_server(name: str, body: ServerBody, me: Who = Depends(who)):
    return device_call(devices.edit_server, device_user(me), name, body.login, body.host, body.port, body.via)


@app.post("/api/devices/{name}/test")
def device_test(name: str, me: Who = Depends(who)):
    return device_call(devices.test, device_user(me), name)


@app.get("/api/devices/{name}/history")
def device_history(name: str, me: Who = Depends(who)):
    return {"rows": device_call(devices.history, device_user(me), name)}


class DeviceEdit(BaseModel):
    to: str | None = None        # 改名
    paused: bool | None = None   # 暂停访问
    note: str | None = None      # 备注


@app.post("/api/devices/{name}")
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


@app.delete("/api/devices/{name}")
def device_delete(name: str, cleanup: bool = True, me: Who = Depends(who)):
    return device_call(devices.remove, device_user(me), name, cleanup)


@app.get("/manifest.json")
def manifest(request: Request):
    """装到桌面（PWA）的清单：内容照 static/manifest.json，只是这台设备开了「桌面应用全屏打开」（cookie users.PWA_COOKIE 是 1）时 display 换成 fullscreen。
    这个开关是设备级的（以前跟着账号）：浏览器取清单带着 cookie（index.html 的 crossorigin="use-credentials"），
    前端在本地偏好里写这个 cookie；不让缓存，改了开关下次取就是新的。要写在下面挂静态文件之前，不然被静态文件先接走"""
    data = json.loads((HERE / "static" / "manifest.json").read_text(encoding="utf-8"))
    if request.cookies.get(users.PWA_COOKIE) == "1":
        data["display"] = "fullscreen"
    return JSONResponse(data, media_type="application/manifest+json", headers={"Cache-Control": "no-cache"})


ICON_NAMES = {"icon-192.png", "icon-512.png", "icon-maskable-512.png", "apple-touch-icon.png"}


@app.get("/icons/{name}")
def icon(name: str):
    """网页图标：实例配置写了 icon_theme（instance.py）就发 static/icons/<主题>/ 里换了发色的那套，网址不变，
    index.html、manifest.json 照旧引用 icons/xxx.png；那套里没有这张就发原来的。要写在挂静态文件之前。
    公网入口的这几张不经这里，由公网入口那台机器按端口从各自的目录发"""
    if name not in ICON_NAMES:
        raise HTTPException(404)
    p = HERE / "static" / "icons" / ICON_THEME / name if ICON_THEME else None
    if p and not p.is_file():
        print(f"网页图标：配置的 icon_theme={ICON_THEME} 没有 {name}（重跑 make_icons.py），先发原来的", flush=True)
        p = None
    return FileResponse(p or HERE / "static" / "icons" / name, media_type="image/png")


app.mount("/", StaticFiles(directory=HERE / "static", html=True), name="static")


def main():
    global Driver, MODES, ACCOUNTS, BANNED
    # 要在 uvicorn 配日志之前换掉：它的日志处理器起来时取的是当时的 sys.stderr
    sys.stdout, sys.stderr = StampedStream(sys.stdout), StampedStream(sys.stderr)
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host", default="127.0.0.1",
                    help="监听地址，默认只让本机访问；对话模式能在这台机器上跑任意命令，别随便改成 0.0.0.0")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--interval", type=float, default=0.2, help="检查被订阅会话有没有新内容的间隔（秒）")
    ap.add_argument("--root", help="「浏览」默认打开的文件夹")
    ap.add_argument("--mode", choices=("readonly", "full"), default="readonly",
                    help="readonly（默认）：只看会话，不加载也不调用 Claude SDK；full：还能在网页里和 Claude 对话")
    ap.add_argument("--account", help="网页对话默认用的账号（账号表里的某个 cc 别名），不填就用启动 server 的 shell 所用的那个号")
    ap.add_argument("--proxy", help="server 自己的环境里写的代理，默认是 instance.json 的 proxy_port（没写就拒绝启动，除非 instance.json 打开了 allow_direct）；"
                                    "CLI 经网络闸门出网，配了代理而代理连不上就拒绝对话")
    ap.add_argument("--gate-port", type=int, help="网络闸门（gate.py）听的端口，默认 --port 加 1000")
    args = ap.parse_args()
    # 每个网页对话的 CLI 出网都经网络闸门，一条连接在本进程里占两个文件，二十来个 CLI 就能把 systemd 默认的软上限 1024 用光；
    # 用光以后开文件、接连接全报 Too many open files，门卫和 ccsub 的接口跟着停。
    # 软上限由进程自己提到硬上限以内的 65536，不靠服务定义，换了启动方式也照样有效。
    import resource
    nofile_soft, nofile_hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    nofile_want = 65536 if nofile_hard == resource.RLIM_INFINITY else min(65536, nofile_hard)
    if nofile_soft < nofile_want:
        resource.setrlimit(resource.RLIMIT_NOFILE, (nofile_want, nofile_hard))
        print(f"文件数软上限从 {nofile_soft} 提到 {nofile_want}", flush=True)
    from instance import ALLOW_DIRECT, DEFAULT_PROXY_PORT, NO_PROXY
    if DEFAULT_PROXY_PORT is None and not ALLOW_DIRECT:   # 只读模式也查：没配代理一律不起，不用先证明哪种模式一定不出网
        ap.error(NO_PROXY)
    if DEFAULT_PROXY_PORT is None:
        print("注意：instance.json 打开了 allow_direct、没写 proxy_port，出网都不经代理，直连", flush=True)
    config.gate_port = args.gate_port or args.port + 1000
    config.port = args.port   # 人设卡接口的套接字没配地址时按端口起名（personas.start）
    todos.HERE = str(args.port)   # 共用的待办里记下会话是哪个实例上的（todos.py 开头）
    roots = [hostfs.Path(r).expanduser() for r in ([args.root] if args.root else ROOT_CANDIDATES)]
    config.interval = args.interval
    config.readonly = args.mode == "readonly"
    if not config.readonly:
        from chat import ACCOUNTS, BANNED, MODES, Driver, launched_account, use_proxy
        if DEFAULT_MODE not in MODES:   # instance.json 里写错了就停下，不能拿认不得的模式去拉 CLI
            ap.error(f"instance.json 的 default_mode 写的是 {DEFAULT_MODE}，不是认得的权限模式（{'、'.join(MODES)}）")
        if DEFAULT_EFFORT is not None and DEFAULT_EFFORT not in EFFORTS:   # 同上，认不得的一档 CLI 会拒绝启动
            ap.error(f"instance.json 的 default_effort 写的是 {DEFAULT_EFFORT}，不是认得的思考强度（{'、'.join(EFFORTS)}）")
        if DEFAULT_MODEL and (model_family(DEFAULT_MODEL) != "claude" or rates.unpriced(DEFAULT_MODEL)):   # 只给 Claude 号用，没有单价的会被拦下
            ap.error(f"instance.json 的 default_model 写的是 {DEFAULT_MODEL}，要写一个有单价的 Claude 模型")
        config.account = args.account or launched_account()   # 要在 use_proxy 去掉 CLAUDE_CONFIG_DIR 之前反查
        if config.account not in ACCOUNTS or config.account in BANNED:
            why = BANNED.get(config.account, "没有这个别名")
            ap.error(f"不能用的账号：{config.account}（{why}），用 --account 换一个")
        import chat
        args.proxy = args.proxy or chat.PROXY
        use_proxy(args.proxy)
        Driver.on_limit = record_limit   # 网页对话收到限额事件就记进额度记录
        Driver.on_turn = after_turn      # 一轮结束按会话文件补记每次调用是哪个号发的，再自动查一次限额百分比
        Driver.on_mid = note_mid         # 一发出请求就记下这次调用是哪个号发的
        Driver.on_think = record_think   # 每次请求前面的思考跳数
        Driver.on_lap = record_lap       # 每一轮各步的时刻
        Driver.on_guard = guard          # CLI 发请求之前（各个钩子）的预测拦截
        Driver.on_name = name_nudge      # 聊了一阵子还没有用户起的名字：提醒 AI 起一个，只提醒一次（naming.py）
        Driver.on_check = check          # 每次请求一发出再核一次，已经没有能用的就拦下
        Driver.on_upstream_limit = upstream_limit   # 上游报了限额：记下、当场重查这个号的额度
        Driver.on_block = on_block       # 第一次拦下：按估计拦下的排上复核，上游报的当场算用完、分身组一起停
        chat.GATE_REQUIRED = True        # 网络闸门没起来就不许拉起 CLI
    config.root = str(next((r for r in roots if r.is_dir()), hostfs.HOME))
    mode = "只读模式" if config.readonly else f"可对话模式，默认账号 {config.account}，代理 {args.proxy or '不用（直连）'}"
    print(f"喵～打开 http://{args.host}:{args.port} 就能看会话啦（{mode}）", flush=True)
    # Python 3.12 下 uvicorn 关停时要等所有连接断开，Ctrl+C 按几次都不管用。推送连接看到 should_exit 会自己结束；
    # 万一还有没断的，等 1 秒就掐掉，接着照常收尾（收掉网页对话的 CLI，见 shutdown）
    global server
    server = uvicorn.Server(uvicorn.Config(app, host=args.host, port=args.port, log_level="warning",
                                           timeout_graceful_shutdown=1))
    with contextlib.suppress(KeyboardInterrupt):   # 收尾后 uvicorn 会把 Ctrl+C 再抛一次，和 uvicorn.run 一样吞掉
        server.run()


if __name__ == "__main__":
    main()
