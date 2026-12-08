"""自助加号：用户在网页上把自己的订阅账号接进来，无需管理员手工配置。

流程与手工加号一致，由查看器自动完成：
  1. 从实例配置 self_add 预先放行的号名里挑一个没人用的（Claude 那边的号目录、别名、启动脚本名单、代理端口表都已由管理员一次备好，
     查看器只能在这些名字里挑，造不出别的号），再在 self_add.ports 的范围里挑两个空端口；
  2. 在数据目录 selfadd/<号>/ 下生成两段代理的配置和三把钥匙（只有运行查看器的系统用户读得到，Claude 那边的用户碰不到）；
  3. 起 quickproxy 的手动登录，把它给的网址交给网页；用户在浏览器里登录，把跳转后的网址粘回网页，查看器原样写进登录程序的输入。
     网址里带着一次性的登录参数，只经网页交给后端，不经过模型、不进对话；
  4. 登录成功后把两段代理写成运行查看器的系统用户的 systemd 用户服务、启动，经转换程序发一句话，回得出来才算通；
  5. 登记进数据目录的 selfadd/accounts.json（instance.py 读配置时并进号表），热重读一次，号就上线了，号主是加号的人。
号主之后能重新登录（凭据失效、换了账号）和停用、恢复（停用是下架，不删记录、不碰账本）。
加到一半失败或取消的，把这次建的目录和服务全部收掉，号名和端口放回去；查看器重启时还没加完的同样收掉（登录程序跟着一起没了）。
"""
import asyncio
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from urllib.parse import urlsplit, parse_qs
from pydantic import BaseModel

from accounts import agy_scale
from core import hostfs, instance
from core.instance import DATA, SELF_ADD, SELF_FILE
from core.runtime import config
from core.web import who
from ledger.users import Who

router = APIRouter()
_CN = timezone(timedelta(hours=8))

ROOT = SELF_FILE.parent                     # 数据目录的 selfadd/：每个号一个子目录，加上登记表和进行中的占用表
CLAIMS = ROOT / "claims.json"               # 正在加的号：号 → {user, ports, at}，查看器重启后据此收掉没加完的
UNIT_DIR = Path.home() / ".config" / "systemd" / "user"
MODELS = ("claude-quick-smart", "claude-quick-fast")   # 转换程序里映射的模型名
LABELS = {"claude-quick-smart": "Quick Smart", "claude-quick-fast": "Quick Fast"}
STEPS = ["准备账号", "登录 Amazon Quick", "确认授权", "测试连接", "上线"]
LOGIN_TIMEOUT = 3600         # 登录程序自己也是一小时（config.json 的 oauth.timeout）
JOBS_MAX = 4                 # 同时在加的号最多几个（每个都开着一个登录程序）
_jobs: dict[str, "Job"] = {}
_lock = asyncio.Lock()
_recovered = False


def _names() -> list[str]:
    n = SELF_ADD["names"]
    return [f"{n['prefix']}{i}" for i in range(int(n["from"]), int(n["to"]) + 1)]


def _now_iso() -> str:
    return datetime.now(_CN).isoformat(timespec="seconds")


def _read(p: Path) -> dict:
    try:
        return json.loads(p.read_text())
    except FileNotFoundError:
        return {}


def _write(p: Path, data, mode=0o600):
    """先写到旁边再改名：instance.py 随时会读登记表，不能读到写了一半的"""
    p.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = p.with_name(f".{p.name}.{secrets.token_hex(4)}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    with os.fdopen(fd, "w") as f:
        f.write(data if isinstance(data, str) else json.dumps(data, ensure_ascii=False, indent=1))
    os.replace(tmp, p)


def registry() -> dict:
    return _read(SELF_FILE).get("accounts") or {}


def _save_registry(accts: dict):
    data = _read(SELF_FILE)
    data["accounts"] = accts
    _write(SELF_FILE, data)


def _units(name: str) -> tuple[str, str]:
    return f"cc-selfadd-{name}-quickproxy.service", f"cc-selfadd-{name}-gateway.service"


def _systemctl(*args, timeout=60) -> tuple[int, str]:
    uid = os.getuid()
    env = {**os.environ, "XDG_RUNTIME_DIR": f"/run/user/{uid}", "DBUS_SESSION_BUS_ADDRESS": f"unix:path=/run/user/{uid}/bus"}
    p = subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True, timeout=timeout, env=env)
    return p.returncode, (p.stderr or p.stdout).strip()


def _port_free(port: int) -> bool:
    s = socket.socket()
    try:
        s.bind(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def _listening(port: int) -> bool:
    try:
        socket.create_connection(("127.0.0.1", port), timeout=1).close()
        return True
    except OSError:
        return False


def _guest_ready(name: str) -> str:
    """Claude 那边有没有备好这个号：号目录和 ~/.bashrc 里的别名（alias_only 没有别名就拉不起 CLI）。备好了回空串，没备好回原因"""
    d = instance.expand(f"~/.claude-{name}")
    if not hostfs.Path(d).is_dir():
        return f"没有号目录 {d}"
    if instance.ALIAS_ONLY and f"alias {name}=" not in hostfs.Path(instance.HOME + "/.bashrc").read_text():
        return f"~/.bashrc 里没有 {name} 的别名"
    return ""


def _scrub(s: str) -> str:
    """登录程序的输出里网址带着一次性的登录参数：给日志和报错的只留到问号"""
    return re.sub(r"(https?://[^\s?]+)\?\S*", r"\1?…", s)


# ---------- 两段代理的配置和服务 ----------

def _write_proxy_files(name: str, qp: int, gw: int):
    d = ROOT / name
    for sub in ("quickproxy", "gateway/auth", "gateway/home", "gateway/log", "gateway/work"):
        (d / sub).mkdir(parents=True, exist_ok=True, mode=0o700)
    qp_key, gw_key, mgmt_key = (secrets.token_urlsafe(32) for _ in range(3))
    _write(d / "quickproxy" / "config.json", {
        "addr": f"127.0.0.1:{qp}", "database": str(d / "quickproxy" / "quickwork.db"), "api_keys": [qp_key],
        "models": ["smart", "fast", "balanced", "auto"], "default_model": "smart", "request_timeout": "10m",
        "refresh_before": "10m", "max_attempts": 3, "app_version": "1.2.4660", "surface": "QUICK_WORK_DESKTOP_WINDOWS",
        "outpost_id": "", "working_session_id": "", "timezone": "Asia/Shanghai", "locale": "zh-CN", "thinking_effort": "",
        "keep_sessions": False,
        "oauth": {"provider": "social", "build_stage": "prod", "region": "", "callback_port": 18080, "timeout": "1h"}})
    # CLIProxyAPI：只听本机，把 quickproxy 的 OpenAI 接口转成 Anthropic 接口；只有一条上游，不冷却
    _write(d / "gateway" / "config.yaml", f"""# {name}：自助加的 Amazon Quick 号（accounts/selfadd.py 写的）
config-version: 8
server:
  host: 127.0.0.1
  port: {gw}
  discovery:
    enabled: false
management:
  allow-remote: false
  secret-key: "{mgmt_key}"
  disable-control-panel: true
access:
  api-keys:
  - "{gw_key}"
routing:
  strategy: fill-first
  retry:
    request-retry: 0
    max-retry-credentials: 1
    max-retry-interval: 0
requests:
  passthrough-headers: false
oauth:
  auth-dir: {d / "gateway" / "auth"}
api-keys:
  openai-compatibility:
  - name: quickwork
    base-url: http://127.0.0.1:{qp}/v1
    request-retry: 0
    disable-cooling: true
    models:
    - name: smart
      alias: claude-quick-smart
      force-mapping: true
    - name: fast
      alias: claude-quick-fast
      force-mapping: true
    keys:
    - api-key: "{qp_key}"
      proxy-url: direct
observability:
  logs:
    debug: false
    logging-to-file: false
    request-log: false
  usage:
    usage-statistics-enabled: false
  pprof:
    enable: false
""")
    _write(d / "gateway" / "internal-api.key", gw_key + "\n")


def _proxy_env() -> dict:
    px = f"http://127.0.0.1:{SELF_ADD['proxy_port']}"
    return {"HTTPS_PROXY": px, "HTTP_PROXY": px, "NO_PROXY": "127.0.0.1,localhost,::1"}


def _judge_env() -> dict:
    """拒绝判别器已停用（quickproxy 改为新开上游会话时探测），不再给 quickproxy 的服务带判别器的环境变量；
    self_add.judge 那段配置和 selfadd/judge.key 留着不用"""
    return {}


def _write_units(name: str):
    d, (uq, ug) = ROOT / name, _units(name)
    env = " ".join(f"{k}={v}" for k, v in {**_proxy_env(), **_judge_env()}.items())
    common = "Restart=on-failure\nRestartSec=5\n"
    UNIT_DIR.mkdir(parents=True, exist_ok=True)
    _write(UNIT_DIR / uq, f"""[Unit]
Description=自助加的 Amazon Quick 号 {name}：quickproxy（查看器 accounts/selfadd.py 写的）
After=network-online.target

[Service]
Type=simple
WorkingDirectory={d}/quickproxy
UMask=0077
Environment={env}
ExecStart={SELF_ADD['quickproxy']} serve -config {d}/quickproxy/config.json
{common}StandardOutput=append:{d}/quickproxy/service.log
StandardError=append:{d}/quickproxy/service.log

[Install]
WantedBy=default.target
""", 0o644)
    _write(UNIT_DIR / ug, f"""[Unit]
Description=自助加的 Amazon Quick 号 {name}：转成 Anthropic 接口的 CLIProxyAPI（查看器 accounts/selfadd.py 写的）
After=network-online.target {uq}
Wants={uq}

[Service]
Type=simple
WorkingDirectory={d}/gateway/work
Environment=HOME={d}/gateway/home
UMask=0077
ExecStart={SELF_ADD['gateway']} -config {d}/gateway/config.yaml -local-model
{common}StandardOutput=append:{d}/gateway/log/service.log
StandardError=append:{d}/gateway/log/service.log

[Install]
WantedBy=default.target
""", 0o644)


def _discard(name: str):
    """收掉一个没加完的号：停服务、删服务文件和目录、放回号名。只给还没登记上线的号用"""
    if name in registry():
        return
    uq, ug = _units(name)
    if (UNIT_DIR / uq).exists() or (UNIT_DIR / ug).exists():
        _systemctl("disable", "--now", ug, uq)
        for u in (uq, ug):
            (UNIT_DIR / u).unlink(missing_ok=True)
        _systemctl("daemon-reload")
    shutil.rmtree(ROOT / name, ignore_errors=True)
    claims = _read(CLAIMS)
    if claims.pop(name, None) is not None:
        _write(CLAIMS, claims)


def _recover():
    """查看器重启以后第一次用：上次没加完的号（登录程序已经跟着旧进程没了）全部收掉"""
    global _recovered
    if _recovered:
        return
    _recovered = True
    for name in list(_read(CLAIMS)):
        if name not in _jobs:
            print(f"自助加号：{name} 上次没加完，收掉", flush=True)
            _discard(name)


def _test(gw: int, key: str) -> str:
    """经转换程序发一句话，回得出字就返回空串，否则返回原因"""
    body = json.dumps({"model": MODELS[1], "max_tokens": 32,
                       "messages": [{"role": "user", "content": "请只回复两个字：你好"}]}).encode()
    req = urllib.request.Request(f"http://127.0.0.1:{gw}/v1/messages", data=body, method="POST",
                                 headers={"Authorization": f"Bearer {key}", "x-api-key": key,
                                          "content-type": "application/json", "anthropic-version": "2023-06-01"})
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=120) as r:
            got = json.loads(r.read())
    except urllib.error.HTTPError as e:
        return f"HTTP {e.code}：{_scrub(e.read().decode('utf-8', 'replace')[:300])}"
    except (OSError, ValueError) as e:
        return f"{type(e).__name__}: {e}"
    text = "".join(c.get("text", "") for c in got.get("content") or [] if isinstance(c, dict))
    return "" if text.strip() else f"回包里没有文字：{json.dumps(got, ensure_ascii=False)[:300]}"


# ---------- 一次加号或重新登录 ----------

class Job:
    def __init__(self, user: str, name: str, kind: str, ports: tuple[int, int]):
        self.id, self.user, self.name, self.kind, self.ports = secrets.token_urlsafe(12), user, name, kind, ports
        self.at = time.time()
        self.step = 0            # STEPS 里走到第几步
        self.phase = "login"     # login → starting → testing → done | error | cancelled
        self.error = self.tip = self.email = ""
        self.sent = 0            # 往登录程序里写过几次网址
        self.proc: subprocess.Popen | None = None
        self.log = ROOT / name / "quickproxy" / ("login.log" if kind == "add" else f"relogin-{int(self.at)}.log")
        self.events: list[dict] = []
        self.task: asyncio.Task | None = None

    def note(self, text: str):
        self.events.append({"ts": time.time(), "text": text})
        print(f"自助加号：{self.user} 的 {self.name}（{'加号' if self.kind == 'add' else '重新登录'}）{text}", flush=True)

    def login_text(self) -> str:
        try:
            return self.log.read_text(errors="replace")
        except OSError:
            return ""

    def view(self) -> dict:
        text = self.login_text() if self.phase == "login" else ""
        urls = re.findall(r"^(https://\S+)", text, re.M)
        need = self.phase == "login" and text.count("callback URL:") > self.sent
        return {"id": self.id, "name": self.name, "kind": self.kind, "phase": self.phase, "step": self.step, "steps": STEPS,
                "url": urls[-1] if urls and self.phase == "login" else "", "round": len(urls), "need": need,
                "error": self.error, "tip": self.tip, "email": self.email, "events": self.events[-30:],
                "left": max(0, int(self.at + LOGIN_TIMEOUT - time.time()))}


def _login_cmd(name: str) -> list[str]:
    return [SELF_ADD["quickproxy"], "login", "-manual", "-config", str(ROOT / name / "quickproxy" / "config.json")]


async def _run(job: Job):
    """登录 → 起服务 → 测试 → 登记上线。每一步出错都停在那一步，原因写进 job，加号的把建了一半的收掉"""
    try:
        logf = open(job.log, "wb")
        os.chmod(job.log, 0o600)
        env = {"PATH": "/usr/bin:/bin", "HOME": str(ROOT / job.name / "quickproxy"), "TZ": "Asia/Shanghai", **_proxy_env()}
        job.proc = subprocess.Popen(_login_cmd(job.name), stdin=subprocess.PIPE, stdout=logf, stderr=subprocess.STDOUT,
                                    cwd=ROOT / job.name / "quickproxy", env=env, start_new_session=True)
        logf.close()
        job.step = 1
        job.note("开始登录")
        while True:
            await asyncio.sleep(0.5)
            if job.phase == "cancelled":
                return
            text = job.login_text()
            if len(re.findall(r"^https://\S+", text, re.M)) >= 2:
                job.step = 2
            if m := re.search(r"Login complete: (\S+)", text):
                job.email = m.group(1)
                break
            if job.proc.poll() is not None:
                lines = [ln for ln in _scrub(text).splitlines() if ln.strip()]
                raise _Fail("登录没有成功", "登录程序退出了：" + "；".join(lines[-3:])[-400:],
                            "多半是粘贴的网址不完整、粘贴得太晚（过期了），或者两次用的不是同一个浏览器窗口。请重新开始。")
            if time.time() - job.at > LOGIN_TIMEOUT:
                raise _Fail("登录超时", "一小时内没有完成登录", "请重新开始。")
        await asyncio.to_thread(job.proc.wait, 30)
        job.note(f"登录成功：{job.email}")
        qp, gw = job.ports
        uq, ug = _units(job.name)
        job.phase, job.step = "starting", 3
        if job.kind == "add":
            await asyncio.to_thread(_write_units, job.name)
            rc, out = await asyncio.to_thread(_systemctl, "daemon-reload")
            if rc == 0:
                rc, out = await asyncio.to_thread(_systemctl, "enable", "--now", uq, ug)
        else:
            rc, out = await asyncio.to_thread(_systemctl, "restart", uq, ug)
        if rc != 0:
            raise _Fail("代理服务没有起来", out[-400:], "这是服务器这边的问题，请联系管理员。")
        for _ in range(60):
            if _listening(gw) and _listening(qp):
                break
            await asyncio.sleep(0.5)
        else:
            raise _Fail("代理服务没有起来", f"30 秒内本机端口 {qp}、{gw} 没有都在监听", "这是服务器这边的问题，请联系管理员。")
        job.phase = "testing"
        job.note("代理服务已启动，测试连接")
        key = (ROOT / job.name / "gateway" / "internal-api.key").read_text().strip()
        why = await asyncio.to_thread(_test, gw, key)
        if why:
            raise _Fail("测试没有通过", why, "请确认这个 Amazon Quick 账号能正常使用，然后重新开始。")
        job.step = 4
        if job.kind == "add":
            await _register(job)
        job.phase = "done"
        job.note("完成")
    except _Fail as f:
        job.phase, job.error, job.tip = "error", f"{f.what}：{f.why}", f.tip
        job.note(f"失败：{f.what}：{f.why}")
        await _cleanup(job)
    except Exception as e:   # 没想到的错也要说出来，不能卡在「正在……」
        job.phase, job.error, job.tip = "error", f"{type(e).__name__}: {_scrub(str(e))}", "这是服务器这边的问题，请联系管理员。"
        job.note(f"出错：{job.error}")
        await _cleanup(job)


class _Fail(Exception):
    def __init__(self, what, why, tip):
        self.what, self.why, self.tip = what, why, tip


async def _cleanup(job: Job):
    if job.proc and job.proc.poll() is None:
        job.proc.kill()
        await asyncio.to_thread(job.proc.wait, 10)
    if job.kind == "add":
        async with _lock:
            await asyncio.to_thread(_discard, job.name)


async def _register(job: Job):
    """登记进 selfadd/accounts.json 再热重读：号表里一有它，同学们新建会话就能选"""
    qp, gw = job.ports
    rates = SELF_ADD["rates"]
    entry = {"dir": f"~/.claude-{job.name}", "owner": {"user": job.user, "since": _now_iso()}, "email": job.email,
             "ports": [qp, gw], "added": _now_iso(), "banned": None,
             "api": {"vendor": "awsquick", "key_file": str(ROOT / job.name / "gateway" / "internal-api.key"), "context_window": 1000000,
                     "relay": {"name": "Amazon Quick", "host": "127.0.0.1", "local_port": gw, "models": list(MODELS), "labels": LABELS},
                     "rates": {m: dict(rates) for m in MODELS}}}
    async with _lock:
        accts = registry()
        accts[job.name] = entry
        await asyncio.to_thread(_save_registry, accts)
        claims = _read(CLAIMS)
        claims.pop(job.name, None)
        await asyncio.to_thread(_write, CLAIMS, claims)
    r = await _reload(f"{job.user}（自助加号 {job.name}）")
    if job.name not in instance.ACCOUNTS:
        raise _Fail("登记没有成功", r.get("error") or "；".join(x for x in r.get("rejected", []) if job.name in x) or "重读配置后号表里没有它",
                    "这是服务器这边的问题，请联系管理员。")


async def _reload(by: str) -> dict:
    from ops import routes as ops_routes   # 放在这里导入：ops.routes 导入了闸门等一大串，这个模块被导入时还不一定都好了
    return await ops_routes.apply_reload(by)


# ---------- 接口 ----------

def _check(me: Who):
    if not SELF_ADD:
        raise HTTPException(404, "这个实例没有开放自助加号")
    if config.readonly:
        raise HTTPException(403, "只读模式下不能加号")
    if not me.name:
        raise HTTPException(401, "请先登录")


def _mine(me: Who) -> list[dict]:
    out = []
    for name, e in registry().items():
        if e["owner"]["user"] == me.name or me.admin:
            out.append({"name": name, "email": e.get("email", ""), "paused": bool(e.get("banned")), "added": e.get("added"),
                        "owner": e["owner"]["user"], "job": next((j.id for j in _jobs.values()
                                                                    if j.name == name and j.phase not in ("done", "error", "cancelled")), None)})
    return out


def _job_of(me: Who, jid: str) -> Job:
    job = _jobs.get(jid)
    if not job or (job.user != me.name and not me.admin):
        raise HTTPException(404, "这次添加已经结束或不存在，请重新开始")
    return job


def _prune():
    for jid, j in list(_jobs.items()):
        if j.phase in ("done", "error", "cancelled") and time.time() - j.at > 2 * LOGIN_TIMEOUT:
            _jobs.pop(jid, None)


@router.get("/api/selfadd")
def selfadd_info(me: Who = Depends(who)):
    _check(me)
    _recover()
    return {"providers": ['aws', *(['antigravity'] if _native_conf() else [])],
            "registerUrl": SELF_ADD.get("register_url", ""), "rates": SELF_ADD["rates"], "mine": _mine(me),
            "jobs": [j.view() for j in _jobs.values() if j.user == me.name and j.phase not in ("done", "error", "cancelled")]}


async def _start(me: Who, name: str | None) -> dict:
    _recover()
    _prune()
    if any(j.user == me.name and j.phase in ("login", "starting", "testing") for j in _jobs.values()):
        raise HTTPException(409, "您已经有一个号正在添加或重新登录，请先完成或取消它")
    if sum(j.phase in ("login", "starting", "testing") for j in _jobs.values()) >= JOBS_MAX:
        raise HTTPException(503, "现在同时添加的人比较多，请过几分钟再试")
    async with _lock:
        if name is None:   # 新加：挑号名和端口
            claims, reg = _read(CLAIMS), registry()
            used = {p for c in claims.values() for p in c["ports"]} | {p for e in reg.values() for p in e["ports"]}
            why = []
            for n in _names():
                if n in instance.ACCOUNTS or n in claims or n in reg:
                    continue
                if w := await asyncio.to_thread(_guest_ready, n):
                    why.append(f"{n}：{w}")
                    continue
                name = n
                break
            if name is None:
                if why:
                    print(f"自助加号：预留的号名都没备好：{'；'.join(why[:3])}", flush=True)
                raise HTTPException(503, "可以添加的号已经用完了，请联系管理员")
            lo, hi = SELF_ADD["ports"]
            free = [p for p in range(lo, hi + 1) if p not in used and _port_free(p)]
            pair = next(((p, p + 1) for p in free if p + 1 in free), None)
            if not pair:
                raise HTTPException(503, "服务器上没有空闲的端口了，请联系管理员")
            claims[name] = {"user": me.name, "ports": list(pair), "at": _now_iso()}
            await asyncio.to_thread(_write, CLAIMS, claims)
            try:
                await asyncio.to_thread(_write_proxy_files, name, *pair)
            except Exception:
                await asyncio.to_thread(_discard, name)
                raise
            job = Job(me.name, name, "add", pair)
        else:
            e = registry().get(name)
            if not e or (e["owner"]["user"] != me.name and not me.admin):
                raise HTTPException(404, "没有这个号，或者它不是您的")
            job = Job(e["owner"]["user"], name, "relogin", tuple(e["ports"]))
        _jobs[job.id] = job
    job.note("准备好了")
    job.task = asyncio.create_task(_run(job))
    await asyncio.sleep(1.5)   # 登录程序一起来就打印登录网址，等一下让第一次回包就带上它
    return job.view()


@router.post("/api/selfadd/start")
async def selfadd_start(me: Who = Depends(who)):
    _check(me)
    return await _start(me, None)


@router.post("/api/selfadd/{name}/relogin")
async def selfadd_relogin(name: str, me: Who = Depends(who)):
    _check(me)
    return await _start(me, name)


@router.get("/api/selfadd/job/{jid}")
def selfadd_job(jid: str, me: Who = Depends(who)):
    _check(me)
    return _job_of(me, jid).view()


class UrlBody(BaseModel):
    url: str


@router.post("/api/selfadd/job/{jid}/url")
async def selfadd_url(jid: str, body: UrlBody, me: Who = Depends(who)):
    """用户粘回来的回跳网址，原样写进登录程序的输入（只认本机回调地址，防止把别的东西喂进去）"""
    _check(me)
    job = _job_of(me, jid)
    url = body.url.strip()
    if not job.view()["need"]:
        raise HTTPException(409, "现在不需要粘贴网址，请稍候")
    if len(url) > 8000 or not re.fullmatch(r"http://(localhost|127\.0\.0\.1):18080/\S*", url):
        raise HTTPException(400, "这不是登录后跳转到的网址：应当以 http://localhost:18080/ 或 http://127.0.0.1:18080/ 开头，"
                                 "请从浏览器地址栏完整复制")
    try:
        job.proc.stdin.write(url.encode() + b"\n")
        job.proc.stdin.flush()
    except (OSError, AttributeError) as e:
        raise HTTPException(409, f"登录程序已经退出，请重新开始（{type(e).__name__}）")
    job.sent += 1
    job.note(f"收到第 {job.sent} 次粘贴的网址")
    await asyncio.sleep(2)   # 登录程序处理一下，第一次回包就能带上下一步
    return job.view()


@router.post("/api/selfadd/job/{jid}/cancel")
async def selfadd_cancel(jid: str, me: Who = Depends(who)):
    _check(me)
    job = _job_of(me, jid)
    if job.phase == "login":
        job.phase = "cancelled"
        job.note("取消了")
        await _cleanup(job)
    return job.view()


class PauseBody(BaseModel):
    paused: bool


class ScaleBody(BaseModel):
    scale: int


@router.post("/api/selfadd/{name}/pause")
async def selfadd_pause(name: str, body: PauseBody, me: Who = Depends(who)):
    """停用：下架这个号（新会话选不了、正在用的下次拉起时拦下），停掉两段代理；恢复反过来。记录和账本都不动"""
    _check(me)
    async with _lock:
        accts = registry()
        e = accts.get(name)
        if not e or (e["owner"]["user"] != me.name and not me.admin):
            raise HTTPException(404, "没有这个号，或者它不是您的")
        e["banned"] = "号主停用了这个号" if body.paused else None
        await asyncio.to_thread(_save_registry, accts)
    uq, ug = _units(name)
    rc, out = await asyncio.to_thread(_systemctl, "stop" if body.paused else "start", ug, uq)
    r = await _reload(f"{me.name}（{'停用' if body.paused else '恢复'}自助号 {name}）")
    if rc != 0 or not r.get("ok"):
        raise HTTPException(500, f"{'停用' if body.paused else '恢复'}没有完全成功：{out or r.get('error')}")
    print(f"自助加号：{me.name} {'停用' if body.paused else '恢复'}了 {name}", flush=True)
    return {"mine": _mine(me)}


# 原生Google登录复用同一加号弹窗和Who权限，不启动代理、临时查看器或管理套接字。
_NATIVE_STEPS=['准备独立账号','登录 Google','确认授权','核对模型和额度','登记完成']
_native_jobs={}
_native_lock=asyncio.Lock()

def _native_conf():
    value=instance._conf.get('native_self_add')
    if not isinstance(value,dict) or value.get('enabled') is not True:return {}
    if value.get('default_public') is True:
        # 实例明确批准新号默认公测；授权、核对、计价、号主检查照旧。
        names=set(value.get('public_accounts') or [])
        names.update(r['label'] for r in _ag().pool().values())
        return {**value,'public_accounts':sorted(names)}
    return value

def _native_check(me):
    _check(me)
    if not _native_conf():raise HTTPException(404,'此实例尚未开放原生账号网页登录')

def _ag():
    from convo import antigravity
    return antigravity

def _native_owner(row):
    return row.get('owner') or instance.OWNERS.get(row['label'],(None,))[0]

def _native_row(me,name):
    matches=[r for r in _ag().pool().values() if r['label']==name]
    if len(matches)!=1 or (not me.admin and _native_owner(matches[0])!=me.name):
        raise HTTPException(404,'没有这个号，或没有管理权限')
    return matches[0]

async def _native_update(aid,changes):
    ag=_ag()
    async with ag.POOL_LOCK:
        rows=await asyncio.to_thread(ag.pool)
        if aid not in rows:raise HTTPException(404,'账号不存在')
        rows[aid].update(changes)
        await asyncio.to_thread(ag.write_json,ag.ROOT/'accounts.json',rows)
        return rows[aid]

def _native_mine(me):
    out=[]
    allowed=set(_native_conf().get('public_accounts') or [])
    plans=_ag().plans()   # 检测出的套餐（convo/antigravity.py 的 plan_probe），列表里写在邮箱后面；没检测出来写原因
    for r in _ag().pool().values():
        owner=_native_owner(r)
        if owner!=me.name and not me.admin:continue
        ready=bool(instance.ANTIGRAVITY and r.get('verified') and r.get('authenticated') and r['label'] in instance.NATIVE
                   and instance.OWNERS.get(r['label'],(None,))[0]==owner and time.time()>=instance.PAID_SINCE[r['label']])
        out.append({'name':r['label'],'owner':owner or '尚未确认','email':r.get('email') or '',
                    'paused':not (r.get('enabled') and ready),'authenticated':bool(r.get('authenticated')),
                    'verified':bool(r.get('verified')),'public':r.get('public') is True,
                    'plan':(plans.get(r['id']) or {}).get('plan') or '','planError':(plans.get(r['id']) or {}).get('error') or '',
                    # Ultra 号买的是哪一档（accounts/agy_scale.py）：ultra 才给选；号主选一次，选过以后只有查看器账号能改；
                    # 后台核对和选的对不上的提示只给查看器账号看
                    'ultra':(plans.get(r['id']) or {}).get('tier')=='ultra','scale':r.get(agy_scale.KEY) if r.get(agy_scale.KEY) in agy_scale.SCALES else None,
                    'canScale':(plans.get(r['id']) or {}).get('tier')=='ultra' and (me.admin or r.get(agy_scale.KEY) not in agy_scale.SCALES),
                    'scaleWarn':agy_scale.warning(r['label']) if me.admin and (plans.get(r['id']) or {}).get('tier')=='ultra' else '',
                    'canEnable':ready,
                    'canPublish':me.admin and (r.get('public') is True or (ready and r['label'] in allowed)),
                    'job':next((j.id for j in _native_jobs.values() if j.aid==r['id'] and j.phase in ('login','testing')),None)})
    return out

class NativeJob:
    def __init__(self,me,row,kind):
        self.id=secrets.token_urlsafe(12);self.user=_native_owner(row) or me.name
        self.aid=row['id'];self.name=row['label'];self.kind=kind;self.at=time.time()
        self.phase='testing' if kind=='verify' else 'login';self.step=3 if kind=='verify' else 0
        self.email=row.get('email') or '';self.error=self.tip='';self.sent=False;self.events=[];self.task=None;self.login=None;self.submit_lock=asyncio.Lock()
        self.plan=self.planError=''   # 核对通过后检测出的套餐 / 没检测出来的原因（_native_run）
    def note(self,text):
        # 调用方只给固定阶段说明，不传授权输入、官方原始输出或异常正文。
        self.events.append({'ts':time.time(),'text':text})
        print(f'原生加号：{self.user} 的 {self.name} {text}',flush=True)
    def login_url(self):
        if not self.login or self.phase!='login':return ''
        for url in re.findall(r'https://[^\s]+',self.login.text):
            p=urlsplit(url)
            if p.hostname=='accounts.google.com' and p.path=='/o/oauth2/auth':return url
        return ''
    def view(self):
        url=self.login_url()
        return {'id':self.id,'name':self.name,'kind':self.kind,'provider':'antigravity','phase':self.phase,'step':self.step,
                'steps':_NATIVE_STEPS,'url':url,'round':1,'need':bool(url and not self.sent),
                'email':self.email,'plan':getattr(self,'plan',''),'planError':getattr(self,'planError',''),'error':self.error,'tip':self.tip,'retryVerify':self.step>=3 and bool(self.email),'events':self.events[-30:],
                'left':max(0,int(self.at+_ag().LOGIN_TIMEOUT-time.time()))}

def _native_job(me,jid):
    job=_native_jobs.get(jid)
    if not job or (job.user!=me.name and not me.admin):raise HTTPException(404,'登录任务不存在或没有访问权限')
    return job

def _official_email(text):
    found=re.findall(r'^(?:Logged in as |.*OAuth: authenticated successfully as )([^\s]+?)(?:\.)?$',text.replace('\r',''),re.M)
    return found[-1].rstrip('.') if found and re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+',found[-1].rstrip('.')) else ''

async def _native_probe(aid):
    ag=_ag()
    models=await asyncio.to_thread(ag.models_fetch,aid)
    quota=await ag.quota_probe(aid,'selfadd-verify')
    def email_from_log():
        path=ag.conversation_home(aid)/'cli.log'
        with path.open('rb') as f:
            f.seek(max(0,path.stat().st_size-131072));return _official_email(f.read(131072).decode('utf-8','replace'))
    try:email=await asyncio.to_thread(email_from_log)
    except OSError:email=''
    return models,quota,email

async def _native_register(job):
    """核验成功即接上既定价格与本人使用；公开仍只按已批准范围。"""
    if not instance.ANTIGRAVITY:
        return False
    if job.name not in instance.NATIVE:
        template = _native_conf().get('rates')
        if not template:
            tables = [r.get('rates') for r in instance.NATIVE.values()]
            if tables and all(r == tables[0] for r in tables):
                template = tables[0]
        if not template:
            raise RuntimeError('原生新号缺少已批准默认价表')
        stamp = _now_iso()
        async with _lock:
            data = _read(SELF_FILE)
            native = data.setdefault('native_accounts', {})
            if job.name in native:
                if native[job.name]['owner']['user'] != job.user:
                    raise RuntimeError('原生号登记归属不一致')
            else:
                native[job.name] = {'owner': {'user': job.user, 'since': stamp},
                                    'config': {'since': stamp, 'rates': template}}
                await asyncio.to_thread(_write, SELF_FILE, data)
        result = await _reload(f'{job.user}（原生账号 {job.name} 授权完成）')
        if not result.get('ok') or job.name not in instance.NATIVE:
            raise RuntimeError('原生号价格登记热加载未完成')
    if instance.OWNERS.get(job.name, (None,))[0] != job.user:
        raise RuntimeError('原生号计价号主与登录归属不一致')
    publish = job.name in set(_native_conf().get('public_accounts') or [])
    await _native_update(job.aid, {'enabled': True, **({'public': True} if publish else {})})
    return True


async def _native_run(job):
    ag=_ag()
    try:
        if job.kind!='verify':
            job.step=1;job.note('开始官方Google授权')
            await ag.start_login(job.aid);job.login=ag.LOGINS[job.aid]
            while job.login.state in ('starting','waiting'):
                await asyncio.sleep(.1)
            if job.login.state!='success':
                job.error='授权超时，请重新开始' if '超过' in job.login.error else '官方授权未完成，请核对账号后重试'
                raise RuntimeError('official-login')
            job.email=_official_email(job.login.text)
            if not job.email:raise RuntimeError('official-email')
        job.phase='testing';job.step=3;job.note('核对模型和额度')
        probe=asyncio.create_task(_native_probe(job.aid))
        try:models,quota,email=await asyncio.shield(probe)
        except asyncio.CancelledError:
            # 官方只读查询在线程中执行，取消后等它退出再允许同号重登，防旧查询覆盖新登录的模型缓存。
            try:await probe
            except Exception:pass
            raise
        if job.kind=='verify' and not email:raise RuntimeError('fresh-official-email-missing')
        if job.email and email and job.email!=email:
            job.email=email;job.error='官方返回的邮箱与原登记不一致，已暂停此号，请核对账号身份'
            await _native_update(job.aid,{'verified':False,'enabled':False})
            raise RuntimeError('email-mismatch')
        job.email=email or job.email
        if not job.email or not models or not quota:raise RuntimeError('incomplete-verification')
        await _native_update(job.aid,{'owner':job.user,'email':job.email,'verified':True,'verified_at':_now_iso()})
        ready = await _native_register(job)
        # 套餐检测：读启动横幅，按检测出的档位挑这个号各池的额度换算（accounts/agy_pool.py）。
        # 检测不出来不挡加号：照 Pro 的换算算，结果页和列表里写明没检测出来、为什么，点「核对连接」会再检测一次
        job.note('检测套餐')
        rec,why=await ag.plan_probe(job.aid)
        job.plan='' if why else rec.get('plan') or ''
        job.planError=why or ''
        job.note('套餐检测完成' if not why else '套餐没有检测出来')
        job.phase='done';job.step=4
        job.tip='账号已可使用，按页面价目计费。' if ready else '已完成授权及连接核对，原生聊天尚未开放。'
        job.note('授权、连接及启用完成' if ready else '授权与连接核对完成')
    except asyncio.CancelledError:
        job.phase='cancelled';job.note('已取消，独立账号资料保留')
    except Exception:
        job.phase='error';job.error=job.error or ('官方账号身份核对未完成' if job.step<3 else '模型、额度或官方邮箱核对未完成，请重试连接检查')
        job.tip='登录窗口已结束，可从已登记账号重试；未公开账号或开启收费。';job.note('本次未完成')
    finally:
        if job.login:
            await job.login.kill()
            if job.login.task:
                try:await job.login.task
                except asyncio.CancelledError:pass
            job.login.text=''   # 原始登录输出只在本次流程内存里使用，结束后不保留回调/错误回显

async def _native_start(me,name=None,verify=False):
    _native_check(me);ag=_ag()
    async with _native_lock:
        for jid,j in list(_native_jobs.items()):
            if j.phase in ('done','error','cancelled') and time.time()-j.at>1200:_native_jobs.pop(jid,None)
        live=[j for j in [*_jobs.values(),*_native_jobs.values()] if j.phase in ('login','starting','testing') or (j in _native_jobs.values() and j.task and not j.task.done())]
        if any(j.user==me.name for j in live):raise HTTPException(409,'已有账号正在添加，请先完成或取消')
        if len(live)>=JOBS_MAX:raise HTTPException(503,'同时添加的人较多，请稍后再试')
        if name is None:
            cfg=_native_conf().get('names') or {};prefix=cfg.get('prefix','agy');lo=cfg.get('from',3);hi=cfg.get('to',99)
            if not re.fullmatch(r'[a-z][a-z0-9_-]{0,15}',prefix) or type(lo)is not int or type(hi)is not int or not 0<=lo<=hi<=9999:raise HTTPException(503,'原生账号预留范围未配置正确')
            used=set(instance.ACCOUNTS)|{r['label'] for r in ag.pool().values()}
            name=next((f'{prefix}{n}' for n in range(lo,hi+1) if f'{prefix}{n}' not in used),None)
            if name is None:raise HTTPException(503,'原生账号预留名称已用完')
            row=await ag.add_account(ag.AccountBody(label=name),owner=me.name,public=False,enabled=False)
            kind='add'
        else:
            row=_native_row(me,name);kind='verify' if verify else 'relogin'
            if any(j.aid==row['id'] and j.task and not j.task.done() for j in _native_jobs.values()):raise HTTPException(409,'这个账号已有登录任务或仍在收尾')
            from convo import acp_viewer
            if not verify and any(d.account==name and d.alive for d in acp_viewer.DRIVERS.values()):raise HTTPException(409,'此号仍有打开的会话，请先关闭对应会话再重新登录')
            if verify and not row.get('authenticated'):raise HTTPException(409,'此号尚未完成官方授权')
            if not verify:row=await _native_update(row['id'],{'enabled':False,'verified':False})
        job=NativeJob(me,row,kind);_native_jobs[job.id]=job;job.task=asyncio.create_task(_native_run(job))
    return job.view()

@router.get('/api/selfadd/antigravity')
def native_info(me:Who=Depends(who)):
    _native_check(me)
    return {'providers':['aws','antigravity'],'provider':'antigravity','defaultPublic':_native_conf().get('default_public') is True,'rates':{},'rateLabel':'按已批准的逐模型价目表；授权本身不开始收费',
            'mine':_native_mine(me),'jobs':[j.view() for j in _native_jobs.values() if j.user==me.name and j.phase in ('login','testing')]}

@router.post('/api/selfadd/antigravity/start')
async def native_start(me:Who=Depends(who)):return await _native_start(me)

@router.post('/api/selfadd/antigravity/{name}/relogin')
async def native_relogin(name:str,me:Who=Depends(who)):return await _native_start(me,name)

@router.post('/api/selfadd/antigravity/{name}/verify')
async def native_verify(name:str,me:Who=Depends(who)):return await _native_start(me,name,True)

@router.get('/api/selfadd/antigravity/job/{jid}')
def native_job(jid:str,me:Who=Depends(who)):
    _native_check(me);return _native_job(me,jid).view()

@router.post('/api/selfadd/antigravity/job/{jid}/url')
async def native_code(jid:str,request:Request,me:Who=Depends(who)):
    _native_check(me);job=_native_job(me,jid)
    async with job.submit_lock:return await _native_submit(job,request)

async def _native_submit(job,request):
    if not job.view()['need']:raise HTTPException(409,'当前不需要提交授权，请稍候或重新开始')
    # 不用Pydantic校验敏感输入：422会带回原值。连错误JSON也只回固定说明。
    raw=bytearray()
    async for chunk in request.stream():
        raw.extend(chunk)
        if len(raw)>8192:raise HTTPException(400,'授权输入过长，请重新复制')
    try:body=json.loads(raw)
    except (ValueError,UnicodeError):raise HTTPException(400,'授权输入格式不正确') from None
    value=body.get('authorization_code') if isinstance(body,dict) else None
    if not isinstance(value,str) or not value or len(value)>4096 or any(ord(c)<32 or ord(c)==127 for c in value):raise HTTPException(400,'请填写完整授权码或官方回调网址')
    value=value.strip()
    if not value:raise HTTPException(400,'请填写完整授权码或官方回调网址')
    if '://' in value:
        try:p=urlsplit(value);q=parse_qs(p.query);state=parse_qs(urlsplit(job.login_url()).query).get('state')
        except ValueError:raise HTTPException(400,'官方回调网址格式不正确') from None
        if p.scheme!='https' or p.netloc!='antigravity.google' or p.path!='/oauth-callback' or not q.get('code') or not state or q.get('state')!=state:raise HTTPException(400,'请使用本次Google授权生成的完整回调网址')
    try:await _ag().login_code(job.aid,_ag().CodeBody(code=value))
    except Exception:raise HTTPException(409,'授权窗口已结束，请重新开始') from None
    job.sent=True;job.step=2;job.note('已提交授权，等待官方确认');return job.view()

@router.post('/api/selfadd/antigravity/job/{jid}/cancel')
async def native_cancel(jid:str,me:Who=Depends(who)):
    _native_check(me);job=_native_job(me,jid)
    if job.phase in ('login','testing') and job.task:
        job.phase='cancelled';job.task.cancel()
    return job.view()

@router.post('/api/selfadd/antigravity/{name}/pause')
async def native_pause(name:str,body:PauseBody,me:Who=Depends(who)):
    _native_check(me)
    async with _native_lock:
        row=_native_row(me,name)
        if any(j.aid==row['id'] and j.task and not j.task.done() for j in _native_jobs.values()):raise HTTPException(409,'此号仍在登录或核对，请稍后操作')
        if not body.paused and not instance.ANTIGRAVITY:raise HTTPException(409,'原生聊天尚未开放，本次没有启用账号')
        if not body.paused and (not row.get('verified') or not row.get('authenticated') or name not in instance.NATIVE or instance.OWNERS.get(name,(None,))[0]!=_native_owner(row) or time.time()<instance.PAID_SINCE[name]):raise HTTPException(409,'须先完成授权、连接核对、号主及计价配置，尚未启用')
        await _native_update(row['id'],{'enabled':not body.paused})
    return {'mine':_native_mine(me)}

@router.post('/api/selfadd/antigravity/{name}/scale')
async def native_scale(name:str,body:ScaleBody,me:Who=Depends(who)):
    # Ultra 号的套餐档位（accounts/agy_scale.py）：号主选一次，选过以后只有查看器账号能改，避免改为 5 倍档绕过热会话名额
    _native_check(me)
    if body.scale not in agy_scale.SCALES:raise HTTPException(400,'档位只有 5 倍和 20 倍两种')
    async with _native_lock:
        row=_native_row(me,name)
        if (_ag().plans().get(row['id']) or {}).get('tier')!='ultra':raise HTTPException(409,'这个号的套餐不是 Ultra，不用选档位')
        if row.get(agy_scale.KEY) in agy_scale.SCALES and not me.admin:raise HTTPException(403,'档位已经选过了，要改请联系管理员')
        await _native_update(row['id'],{agy_scale.KEY:body.scale})
    print(f'原生加号：{me.name} 把 {name} 的档位定为 {body.scale} 倍',flush=True)
    return {'mine':_native_mine(me)}

@router.post('/api/selfadd/antigravity/{name}/public')
async def native_public(name:str,body:PauseBody,me:Who=Depends(who)):
    _native_check(me)
    if not me.admin:raise HTTPException(403,'只有查看器账号可调整公测开放范围')
    async with _native_lock:
        row=_native_row(me,name)
        if any(j.aid==row['id'] and j.task and not j.task.done() for j in _native_jobs.values()):raise HTTPException(409,'此号仍在登录或核对，请稍后操作')
        if not body.paused and not instance.ANTIGRAVITY:raise HTTPException(409,'原生聊天尚未开放，本次没有公开账号')
        if not body.paused and (name not in set(_native_conf().get('public_accounts') or []) or name not in instance.NATIVE or not row.get('verified') or not row.get('authenticated') or instance.OWNERS.get(name,(None,))[0]!=_native_owner(row)):raise HTTPException(409,'此号不在已批准且完成核对的公测范围内')
        await _native_update(row['id'],{'public':not body.paused})
    return {'mine':_native_mine(me)}
