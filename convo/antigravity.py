"""8777 的 Antigravity 内测入口：官方 ACP、独立账号、原生会话；不触碰 Claude 驱动。

数据放在 DATA/antigravity；不读/导出订阅令牌，不接账本，不自动切号。
非交互驱动跨号迁移原生会话数据，ACP 跨号仍拒绝，绝不将失败的 load 偷换成 new。
"""
from __future__ import annotations
import asyncio
import contextlib
import copy
import fcntl
import hashlib
import json
import shutil
import sqlite3
import os
from pathlib import Path
import pty
import re
import signal
import subprocess
import sys
import termios
import threading
import time
import uuid

from fastapi import HTTPException
from pydantic import BaseModel, Field
from core.instance import DATA
from core import instance, hostfs
from core.runtime import config

CLI = instance._conf.get('antigravity_cli') or (str(instance.GUEST_DATA/'antigravity/bin/agy') if hostfs.SPLIT else (shutil.which('agy') or str(Path.home()/'.local/bin/agy')))
ROOT = DATA / 'antigravity'
MAX_CLIENTS = 8
CROSS_ACCOUNT_NOTE = '当前账号与原生会话映射不一致，没有新建或丢弃历史；请先核对上一次换号是否完成。'
CLIENTS: dict[str, Client] = {}
LOGINS: dict[str, Login] = {}
LOGIN_TIMEOUT = 600
SESSIONS: dict[str, Session] = {}
POOL_LOCK = asyncio.Lock()
START_LOCK = asyncio.Lock()
ANSI = re.compile(r'\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07]*(?:\x07|\x1b\\)')


def live_get_config(me):
    # 热补丁专用代码模板：使用 core.routes 的全局命名空间。保留运行中的原配置实现，
    # 不把磁盘上其他尚未上线的配置改动夹带进本次更新。原函数由引导精确保存。
    return {**_agy_previous_get_config(me), 'antigravity': config.port == 8777 and not config.readonly}


def enabled():
    # 实例显式启用，测试端口/正式端口规则一致；8778生产配置仍关闭，不由代码替用户开。
    return instance.ANTIGRAVITY and not config.readonly






def ident(value):
    try:
        if str(uuid.UUID(value)) != value:
            raise ValueError()
    except (ValueError, TypeError, AttributeError):
        raise HTTPException(400, '无效的账号或会话标识')
    return value


NATIVE_HELPER = Path(__file__).resolve().parents[1] / 'ops' / 'agy_worker.py'
_NATIVE_CLIENT = None

def native_client():
    global _NATIVE_CLIENT
    if _NATIVE_CLIENT is None:_NATIVE_CLIENT = hostfs._Client(helper=NATIVE_HELPER)
    return _NATIVE_CLIENT

def runtime_root():
    if not hostfs.SPLIT:return ROOT
    base=instance.GUEST_DATA if instance.GUEST_DATA!=DATA else hostfs.HOME/'.cc_viewer'
    return hostfs.Path(str(base))/'antigravity'

def native_open(path,mode):
    flags={'a':os.O_WRONLY|os.O_APPEND|os.O_CREAT,'x':os.O_WRONLY|os.O_EXCL|os.O_CREAT,'w':os.O_WRONLY|os.O_TRUNC|os.O_CREAT,'r':os.O_RDONLY}
    if hostfs.SPLIT:
        _,fd=native_client().call('open',path=str(path),mode=mode)
    else:fd=os.open(path,flags[mode]|os.O_NOFOLLOW,0o600)
    return os.fdopen(fd,mode,encoding='utf-8')

def native_replace(source,target):
    if hostfs.SPLIT:native_client().call('replace',source=str(source),target=str(target))
    else:os.replace(source,target)

def command(argv,cwd,env,announce=False,iocg_procs=None):
    # 同身份和双UID统一经agy_worker.py的exec落盘前准备：服务组里把继承的oom_score_adj=-900调回0、nice 10，并写进按用户分盘的子组（双UID在sudo前由cgroup子命令写）。
    if not hostfs.SPLIT:
        if iocg_procs:env={**env,'CC_VIEWER_IOCG':iocg_procs}
        return [sys.executable,'-I',str(NATIVE_HELPER),'exec',str(cwd),'quiet',*argv],None,env
    user=instance.RUN_AS or hostfs.ME
    env={**env,'USER':user,'LOGNAME':user,'PATH':str(hostfs.HOME/'.local/bin')+':'+env.get('PATH',os.defpath)}
    if iocg_procs and user==hostfs.ME:env={**env,'CC_VIEWER_IOCG':iocg_procs}
    cmd=['/usr/bin/env','-i',*(f'{k}={v}' for k,v in env.items()),sys.executable,'-I',str(NATIVE_HELPER),'exec',str(cwd),'announce' if announce else 'quiet',*argv]
    if user!=hostfs.ME:
        cmd=['sudo','-n','-u',user,'--',*cmd]
        if iocg_procs:cmd=[sys.executable,'-I',str(NATIVE_HELPER),'cgroup',iocg_procs,*cmd]
    return cmd,None,{'PATH':os.defpath,'LANG':env.get('LANG','C.UTF-8')}


def mkdir(path):
    if isinstance(path,hostfs.HostPath) and path.client is not None:
        native_client().call('mkdir',path=str(path));return path
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.is_symlink() or path.stat().st_uid != os.getuid():
        raise RuntimeError('Antigravity 数据目录属主或类型不符')
    os.chmod(path, 0o700)
    return path


def write_json(path, value):
    if isinstance(path,hostfs.HostPath) and path.client is not None:
        native_client().call('json',path=str(path),value=value);return
    mkdir(path.parent)
    if path.is_symlink():
        raise RuntimeError('不覆盖符号链接')
    tmp = path.parent / ('.' + str(uuid.uuid4()))
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, 'w') as f:
            json.dump(value, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def print_env(aid):
    """非交互模式（agy -p）起这个号用的环境：沿用 profile() 的 env（不用它的 acp 参数）。非交互模式没有 --gemini-dir，新号靠 $HOME/.gemini 认号，
    所以账号目录里要有 .gemini -> gemini；默认登录号用本人 HOME，不碰。驱动（agy_print.environment）和查额度（quota_fetch）共用。"""
    env = profile(aid)[1]
    if pool().get(aid, {}).get('profile') == 'default':
        return env
    link = hostfs.Path(env['HOME']) / '.gemini'
    if hostfs.SPLIT:
        native_client().call('link',path=str(link),target='gemini');return env
    if link.is_symlink():
        if os.readlink(link) != 'gemini':
            raise RuntimeError('账号目录里的 .gemini 没有指向 gemini，没有改动它；请先核对这个账号目录。')
    elif link.exists():
        raise RuntimeError('账号目录里的 .gemini 不是软链接，没有改动它；请先核对这个账号目录。')
    else:
        os.symlink('gemini', link)
    return env


# —— 原生跨号续接：只迁移会话数据，认证、设置、全局缓存绝不复制 ——
def conversation_home(aid):
    return hostfs.Path(print_env(aid)['HOME']).resolve() / '.gemini' / 'antigravity-cli'


def generation_data(aid,cid,after=None):
    path=conversation_home(aid)/'conversations'/(ident(cid)+'.db')
    if after is None:
        if hostfs.SPLIT:return native_client().call('generation-boundary',path=str(path))[0]
        from ops.agy_worker import generation_boundary
        return generation_boundary(path)
    # 计费读取单独使用短命只读助手；不重置持有迁移锁的常驻文件助手。
    import sys
    rc,out,err=hostfs.run([sys.executable,'-I',str(NATIVE_HELPER),'generations',json.dumps({'path':str(path),'after':after})],timeout=20)
    if rc:raise RuntimeError('原生生成用量读取失败：'+err.decode(errors='replace')[-600:])
    rows=json.loads(out)
    if not isinstance(rows,list):raise RuntimeError('原生生成用量返回格式不正确')
    return rows


def checkpoint_data(aid,cid,after=None):
    """会话库里压缩检查点（step_type=23）的边界与新行：after 为 None 返回当前最大步号，给了整数返回该步之后已完成的检查点列表。"""
    home=conversation_home(aid);path=home/'conversations'/(ident(cid)+'.db')
    if after is None:
        if hostfs.SPLIT:return native_client().call('step-boundary',path=str(path))[0]
        from ops.agy_worker import step_boundary
        return step_boundary(path)
    rc,out,err=hostfs.run([sys.executable,'-I',str(NATIVE_HELPER),'checkpoints',json.dumps({'home':str(home),'cid':ident(cid),'after':after})],timeout=20)
    if rc:raise RuntimeError('原生压缩检查点读取失败：'+err.decode(errors='replace')[-600:])
    rows=json.loads(out)
    if not isinstance(rows,list):raise RuntimeError('原生压缩检查点返回格式不正确')
    return rows


def child_scan(aid):
    """这个号目录里 agy 派出的子代理会话（ops/agy_worker.child_rows）：同 generation_data，用短命只读助手、照执行身份跑。"""
    rc,out,err=hostfs.run([sys.executable,'-I',str(NATIVE_HELPER),'children',json.dumps({'home':str(conversation_home(aid))})],timeout=30)
    if rc:raise RuntimeError('原生子代理会话清点失败：'+err.decode(errors='replace')[-600:])
    rows=json.loads(out)
    if not isinstance(rows,list):raise RuntimeError('原生子代理会话清点返回格式不正确')
    return rows


def conversation_items(home, cid):
    """只认会话自己的数据库、brain 和注释，不扫描或搬运号目录里的其他文件。"""
    ident(cid)
    items = [home / 'conversations' / (cid + suffix) for suffix in ('.db', '.db-wal', '.db-shm')]
    items += [home / 'brain' / cid]
    annotation = home / 'annotations'
    if annotation.exists():
        items += sorted(annotation.glob('*' + cid + '*'))
    return [p for p in items if p.exists() or p.is_symlink()]


def conversation_sig(home, cid):
    """离开时的散列是下次覆盖的凭据：目标自己多聊过、被外部改过，就拒绝覆盖。shm 只是锁表，不算历史。"""
    h = hashlib.sha256()
    for root in conversation_items(home, cid):
        if root.name.endswith('-shm') or (root.name.endswith('-wal') and root.is_file() and not root.is_symlink() and root.stat().st_size == 0): continue
        for p in [root, *(sorted(root.rglob('*')) if root.is_dir() and not root.is_symlink() else [])]:
            if p.is_symlink() or not (p.is_file() or p.is_dir()):
                raise RuntimeError('会话数据含链接或特殊文件，未迁移：' + str(p))
            h.update(str(p.relative_to(home)).encode()); h.update(b'\0')
            if p.is_file():
                with p.open('rb') as f:
                    for chunk in iter(lambda: f.read(1024 * 1024), b''): h.update(chunk)
            h.update(b'\0')
    return h.hexdigest()


class ConversationTransfer:
    """调用方先等旧驱动完全退出，再 prepare；commit 前任一步失败都 rollback。
    源数据保留不动，目标原件留在事务目录；往返只允许替换离开后未变化的已登记副本。
    """
    def __new__(cls,src,dst,cid,expected=None):
        if hostfs.SPLIT:return RemoteTransfer(src,dst,cid,expected)
        return super().__new__(cls)

    def __init__(self, src, dst, cid, expected=None):
        self.src, self.dst, self.cid, self.expected = src, dst, ident(cid), expected
        self.source, self.target = conversation_home(src), conversation_home(dst)
        if self.source.resolve() == self.target.resolve(): raise RuntimeError('两个号指向同一个原生目录，未迁移')
        self.folder = mkdir(mkdir(ROOT / 'transfers') / str(uuid.uuid4()))
        self.old, self.new = mkdir(self.folder / 'old'), mkdir(self.folder / 'new')
        self.locks, self.moved, self.installed = [], [], []
        self.signature = None

    def lock(self):
        for home in sorted((self.source, self.target)):
            # agy 的 presence 文件用 flock 标记占用；目标在别处打开时也不动它。
            parent = mkdir(home / 'presence')
            fd = os.open(parent / (self.cid + '.lock'), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            try: fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                os.close(fd)
                raise RuntimeError('原生会话仍在其他进程中打开，请关闭后再切换账号') from None
            self.locks.append(fd)

    def close(self):
        for fd in self.locks: os.close(fd)
        self.locks.clear()

    def prepare(self):
        try:
            self.lock()
            for home in (self.source, self.target):
                for name in ('conversations', 'brain', 'annotations'):
                    if (home / name).is_symlink(): raise RuntimeError('会话数据目录是链接，未迁移')
            db = self.source / 'conversations' / (self.cid + '.db')
            if not db.is_file(): raise RuntimeError('源账号找不到原生会话数据库，未切换账号')
            self.signature = conversation_sig(self.source, self.cid)
            existing = conversation_items(self.target, self.cid)
            if existing and (not self.expected or conversation_sig(self.target, self.cid) != self.expected):
                raise RuntimeError('目标账号已有同名会话，且不是上次离开时的副本；为保留两边历史，没有覆盖或切换')
            out = self.new / 'conversations' / db.name; mkdir(out.parent)
            deadline = time.monotonic() + 5
            def progress(*_):
                if time.monotonic() > deadline: raise RuntimeError('会话数据库忙，未切换账号')
            # SQLite 一致备份包含已经提交的 WAL，不直接复制写入中的 .db 或 -wal/-shm。
            wal = Path(str(db) + '-wal')
            # 已退出的原生数据库仍标着 WAL 模式。没有 WAL 时只读连接也会造空 WAL/shm，
            # 用 immutable 避免这种附带写入；有已提交 WAL 时必须照常读取，不能漏掉它。
            uri = db.as_uri() + '?mode=ro' + ('&immutable=1' if not wal.exists() or wal.stat().st_size == 0 else '')
            with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=2)) as a, contextlib.closing(sqlite3.connect(out)) as b:
                a.backup(b, pages=256, progress=progress, sleep=.02)
                if b.execute('pragma quick_check').fetchone()[0] != 'ok': raise RuntimeError('会话数据库完整性检查失败')
            os.chmod(out, 0o600)
            for p in conversation_items(self.source, self.cid):
                if p.parent.name == 'conversations': continue
                q = self.new / p.relative_to(self.source); mkdir(q.parent)
                shutil.copytree(p, q) if p.is_dir() else shutil.copy2(p, q)
            if conversation_sig(self.source, self.cid) != self.signature:
                raise RuntimeError('准备期间源会话发生变化，未迁移')
            write_json(self.folder / 'state.json', {'state': 'prepared', 'source': self.src, 'target': self.dst, 'native_id': self.cid})
            for p in existing:
                q = self.old / p.relative_to(self.target); mkdir(q.parent)
                os.replace(p, q); self.moved.append((p, q))
            for p in conversation_items(self.new, self.cid):
                q = self.target / p.relative_to(self.new); mkdir(q.parent)
                os.replace(p, q); self.installed.append(q)
            return self.signature
        except BaseException:
            try: self.rollback()
            finally: self.close()
            raise

    def rollback(self):
        # 新副本也留存，避免回滚时把未知内容删掉；恢复目标原件，源始终不动。
        failed = mkdir(self.folder / 'failed')
        for p in reversed(self.installed):
            if p.exists():
                q = failed / p.relative_to(self.target); mkdir(q.parent); os.replace(p, q)
        self.installed.clear()
        for p, q in reversed(self.moved): os.replace(q, p)
        self.moved.clear()

    def commit(self):
        write_json(self.folder / 'state.json', {'state': 'committed', 'source': self.src, 'target': self.dst, 'native_id': self.cid})
        self.close()


class RemoteTransfer:
    # 只让执行用户碰原生SQLite/锁；账号选择与meta由查看器保存，远端prepare到commit之间不释放锁。
    def __init__(self,src,dst,cid,expected=None):
        self.source,self.target=conversation_home(src),conversation_home(dst)
        self.client=native_client();r,_=self.client.call('transfer-new',args={'src':src,'dst':dst,'cid':ident(cid),'source':str(self.source),'target':str(self.target),'root':str(runtime_root()),'expected':expected})
        self.key=r['key'];self.folder=hostfs.Path(r['folder']);self.old=self.folder/'old';self.new=self.folder/'new';self.closed=False
    def prepare(self):return self.client.call('transfer-prepare',key=self.key)[0]
    def commit(self):self.client.call('transfer-commit',key=self.key)
    def rollback(self):self.client.call('transfer-rollback',key=self.key)
    def close(self):
        if not self.closed:self.client.call('transfer-close',key=self.key);self.closed=True


# —— 额度（账号表按池分两组展示、一轮结束后查 + 手动刷新 + 定时轮询且读数没变不重复记、每轮用量另记一份）——
# 取法是 agy 自己的只读斜杠命令：非交互模式 `agy -p /quota` 每行一栏、制表符分隔「哪一家、哪个窗口、剩余百分比、重置时刻」
# （不调模型、不消耗额度，与 /usage 输出一致）。
QUOTA_DIR = ROOT / 'quota'                       # 各号最新一次读数：<号编号>.json
QUOTA_HISTORY = DATA / 'quota_history.jsonl'     # 额度历史和别的号共用一份。反重力的行把读数放在 agy 键下、不写 five_hour/seven_day：
                                                 # 别处按那两个键读的（core.quota 的近 30 分钟、预定认窗口、拟合脚本）都会跳过它，不会当成 Claude 号的窗口
USAGE_LOG = ROOT / 'usage.jsonl'                 # 每轮用量（agy_print.PrintDriver.log_round 写，花费记 0）：拟合时和额度历史按时刻对
QUOTA_GROUPS = {'Gemini Models': 'gemini', 'Claude and GPT models': 'other'}
QUOTA_KINDS = {'Weekly Limit Remaining': 'week', 'Five Hour Limit Remaining': 'five'}
QUOTA_TIMEOUT = 60
QUOTA_GAP = 180          # 一轮结束后自动查同一个号至少隔这么久（同 accounts.routes.AUTO_PROBE_GAP），这期间又结束的轮次共用这一次
QUOTA_HEARTBEAT = 600    # 轮询读数没变时多久记一行（同 accounts/quota_poll.py）：拟合时知道这段时间里确实没涨
QUOTA_LAST: dict[str, float] = {}           # 号编号 → 本进程上次查的时刻
QUOTA_WAIT: set[str] = set()                # 已经排好一次延后自动查的号
QUOTA_FAILS: dict[str, tuple] = {}          # 号编号 → (时刻, 原因)：本进程最近一次查失败（轮询在另一个进程，失败只写它自己的日志）
QUOTA_LOCKS: dict[str, asyncio.Lock] = {}


def _iso(s):
    from datetime import datetime
    try:
        return datetime.fromisoformat(s.strip().replace('Z', '+00:00')).timestamp()
    except ValueError:
        return None


QUOTA_SPAN = {'week': 7 * 86400, 'five': 5 * 3600}
ROLLING_SLACK = 300


def quota_parse(text, now=None):
    """`agy -p /quota` 的输出换成 {gemini_week, other_week, other_five: {remaining 剩余百分比, used_percentage, resets_at}}。
    这两种算窗口还没开始计，resets_at 记 None，界面写「未开始」：重置时刻是 1970-01-01 的；
    或者剩满 100% 且重置时刻随每次查询时刻顺延「查询时刻 + 窗口长度」的。
    认不出的行原样放进 other，不丢；一栏都认不出就报错，不拿空读数顶。"""
    now = time.time() if now is None else now
    out, other = {}, []
    for line in text.splitlines():
        parts = [p.strip() for p in line.split('\t')]
        g, k = (QUOTA_GROUPS.get(parts[0]), QUOTA_KINDS.get(parts[1])) if len(parts) == 4 else (None, None)
        try:
            rest = float(parts[2].rstrip('%')) if g and k and parts[2].endswith('%') else None
        except ValueError:
            rest = None
        if rest is None:
            if line.strip(): other.append(line.strip())
            continue
        at = _iso(parts[3])
        if not at or at <= 86400 or (rest >= 100 and abs(at - now - QUOTA_SPAN[k]) < ROLLING_SLACK):
            at = None
        out[f'{g}_{k}'] = {'remaining': rest, 'used_percentage': round(100 - rest, 4), 'resets_at': at}
    if not out:
        raise RuntimeError('agy /quota 没有给出认得的额度栏：' + (text.strip()[:300] or '（没有输出）'))
    if other: out['other'] = other
    return out


def quota_fetch(aid):
    """用这个号自己的环境跑一次 agy -p /quota（同驱动的 print_env），工作目录是数据目录里单开的 quota-work。"""
    env = print_env(aid)
    work = mkdir(mkdir(runtime_root()) / 'quota-work')
    argv,cwd,env=command([CLI,'-p','/quota'],work,env)
    try:
        p = subprocess.run(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=QUOTA_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f'agy /quota {QUOTA_TIMEOUT} 秒没有返回') from None
    if p.returncode:
        raise RuntimeError(f'agy /quota 退出码 {p.returncode}：' + ((p.stderr or p.stdout).strip()[-300:] or '没有输出'))
    return quota_parse(p.stdout)


def quota_save(aid, q, source, force=True):
    """最新的换掉 quota/<号编号>.json；读数（各栏剩余、重置时刻）和上次记进历史的不一样，或者 force（一轮结束后、手动刷新），
    或者离上次记过了 QUOTA_HEARTBEAT，才往 quota_history.jsonl 追加一行（轮询用 force=False，读数没变不记）。"""
    path, now = QUOTA_DIR / f'{ident(aid)}.json', time.time()
    try:
        prev = json.loads(path.read_text())
    except (OSError, ValueError):
        prev = {}
    # 剩满 100% 的栏不看重置时刻（还没开始计时它可能跟着查询时刻挪），只看剩多少
    sig = json.dumps({k: [v.get('remaining'), v.get('resets_at') if (v.get('remaining') or 0) < 100 else None] if isinstance(v, dict) else v
                      for k, v in q.items()}, sort_keys=True, ensure_ascii=False)
    rec = {'ts': now, 'account': pool().get(aid, {}).get('label') or aid, 'aid': aid, 'source': source, 'engine': 'agy', 'agy': q}
    log = force or sig != prev.get('sig') or now - (prev.get('logged') or 0) >= QUOTA_HEARTBEAT
    write_json(path, {**rec, 'sig': sig, 'logged': now if log else prev.get('logged')})
    if log:
        with open(QUOTA_HISTORY, 'a', encoding='utf-8') as f:
            f.write(json.dumps(rec, ensure_ascii=False) + '\n')
    return rec


QUOTA_SKIP = ROOT / 'quota_skip.json'   # 不再查额度的号：{号编号: 原因}（停查后轮询、自动查、手动刷新都不再对它发请求）


def quota_skip():
    try:
        return json.loads(QUOTA_SKIP.read_text())
    except (OSError, ValueError):
        return {}


def quota_rows(skipped=False):
    """要查额度的号：启用、授权了的，去掉 quota_skip.json 里的（skipped=True 时不去掉，给 quota_view 显示最后一次的读数）。"""
    skip = {} if skipped else quota_skip()
    return {a: r for a, r in pool().items() if r.get('enabled') and r.get('authenticated') and a not in skip}


def quota_view():
    """给 /api/quota 的 agyQuota：号名 → {gemini_week, other_week, other_five, ts, source[, error]}；还没查过的号是 {}（界面写「–」）。"""
    out, skip = {}, quota_skip()
    for aid, row in quota_rows(skipped=True).items():
        try:
            rec = json.loads((QUOTA_DIR / f'{aid}.json').read_text())
        except (OSError, ValueError):
            rec = None
        v = {**(rec.get('agy') or {}), 'ts': rec.get('ts'), 'source': rec.get('source')} if rec else {}
        if (f := QUOTA_FAILS.get(aid)) and f[0] > (v.get('ts') or 0):
            v['error'] = f[1]
        if aid in skip:
            v['skipped'] = skip[aid]
        out[row.get('label') or aid] = v
    return out


async def quota_probe(aid, source):
    """查一个号并存下（source：手动刷新 usage，一轮结束后自动查 usage-auto）；查不到抛错，读数不动。"""
    async with QUOTA_LOCKS.setdefault(aid, asyncio.Lock()):
        QUOTA_LAST[aid] = time.time()
        try:
            q = await asyncio.to_thread(quota_fetch, aid)
        except Exception as e:
            QUOTA_FAILS[aid] = (time.time(), str(e)[:300])
            raise
        QUOTA_FAILS.pop(aid, None)
        return await asyncio.to_thread(quota_save, aid, q, source)


async def quota_after_round(aid):
    """一轮结束后查一次（agy_print.PrintDriver.finish 约的）：离上次查不到 QUOTA_GAP 就等到够了再查。"""
    if aid in QUOTA_WAIT:
        return
    QUOTA_WAIT.add(aid)
    try:
        await asyncio.sleep(max(0, QUOTA_LAST.get(aid, 0) + QUOTA_GAP - time.time()))
        await quota_probe(aid, 'usage-auto')
    except Exception as e:
        print(f'自动查反重力号 {pool().get(aid, {}).get("label") or aid} 的额度失败：{e}', flush=True)
    finally:
        QUOTA_WAIT.discard(aid)


async def quota_refresh():
    """账号面板的「刷新额度」（accounts.routes.REFRESH_EXTRA）：各号同时查一次，返回 {号名: 出错原因}。"""
    rows = quota_rows()
    got = await asyncio.gather(*(quota_probe(a, 'usage') for a in rows), return_exceptions=True)
    return {(r.get('label') or a): str(g) for (a, r), g in zip(rows.items(), got) if isinstance(g, BaseException)}


def quota_poll():
    """crontab 每分钟一次（顶层 agy_quota_poll.py）：各号依次查，读数没变不记历史；查不到只写日志，不拿旧值顶。"""
    for aid, row in quota_rows().items():
        try:
            quota_save(aid, quota_fetch(aid), 'poll', force=False)
        except Exception as e:
            print(f"{time.strftime('%F %T')} 查反重力号 {row.get('label') or aid} 的额度失败：{type(e).__name__}: {e}", flush=True)


# ---------- 套餐检测（加号完成后自动识别对应的套餐档位） ----------
# agy 没有专门查套餐的命令，套餐只写在交互模式启动横幅的账号标识后面（形如「(Google AI Pro)」）：
# ops/agy_plan_probe.py 以号自己的执行身份在 tmux 里起一次交互模式读它，新号的首次引导按默认配色、不提供交互数据、信任 quota-work 通过。
# 加号核对通过后和点「核对连接」时查（accounts/selfadd.py 的 _native_run），accounts/agy_pool.py 按 tier 挑这个号各池的额度换算。
PLAN_HELPER = Path(__file__).resolve().parents[1] / 'ops' / 'agy_plan_probe.py'
PLAN_FILE = ROOT / 'plans.json'   # {号编号: {plan 横幅原文, tier, ts[, error, error_ts]}}
PLAN_TIMEOUT = 100                 # 检测本身 75 秒就收（agy_plan_probe.LIMIT），这里多等一会儿让它收尾
PLAN_LOCK = threading.Lock()
PLAN_LOCKS: dict[str, asyncio.Lock] = {}
PLAN_WHY = {'not_signed_in': '这个号还没有登录', 'timeout': 'agy 启动后 75 秒内没有显示套餐',
            'agy_exited': 'agy 启动后自己退出了', 'tmux_failed': '没能起检测用的终端',
            'tos_unknown': '服务条款页的样子认不出来，没有替号主选择', 'tos_toggle': '服务条款页的数据共享选项没能取消',
            'tos_nav': '服务条款页找不到「Done」按钮，没有替号主选择', 'tos_left': '服务条款页按键后跳到了别的页面',
            'tos_stuck': '服务条款页点了「Done」以后没有往下走', 'trust_unknown': '信任工作目录那一页认不出来，没有替号主选择'}


def plan_tier(plan):
    """横幅上的套餐原文换成换算用的档：Google AI Ultra → ultra，Google AI Pro → pro，Antigravity Starter Quota（免费档）→ free，认不出是 unknown。"""
    p = (plan or '').lower()
    if 'ultra' in p: return 'ultra'
    if 'pro' in p: return 'pro'
    if 'starter' in p or 'free' in p: return 'free'
    return 'unknown'


def plan_fetch(aid):
    """以这个号自己的环境（同查额度的 print_env）、工作目录 quota-work 跑一次 ops/agy_plan_probe.py，返回横幅上的套餐原文。
    没读到抛错，错误是给人看的一句话；屏幕最后几行（邮箱已经换掉）写进日志。"""
    env = print_env(aid)
    work = mkdir(mkdir(runtime_root()) / 'quota-work')
    argv, cwd, env = command([sys.executable, '-I', str(PLAN_HELPER), CLI], work, env)
    try:
        p = subprocess.run(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=PLAN_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f'检测套餐 {PLAN_TIMEOUT} 秒没有结束') from None
    last = next((l for l in reversed(p.stdout.splitlines()) if l.startswith('{')), '')
    try:
        r = json.loads(last)
    except ValueError:
        raise RuntimeError(f'检测套餐没有给出结果（退出码 {p.returncode}）') from None
    label = pool().get(aid, {}).get('label') or aid
    if not r.get('ok'):
        shot = ' / '.join(x.strip() for x in (r.get('screen') or [])[-8:] if x.strip())
        print(f"检测反重力号 {label} 的套餐没成：{r.get('error')}（过了 {r.get('pages')}）；最后一屏：{shot[:800]}", flush=True)
        raise RuntimeError(PLAN_WHY.get(r.get('error'), '检测没有完成'))
    print(f"检测反重力号 {label} 的套餐：{r['plan']}（过了 {r.get('pages')}）", flush=True)
    return r['plan']


def plans():
    try:
        return json.loads(PLAN_FILE.read_text())
    except (OSError, ValueError):
        return {}


def plan_save(aid, rec):
    with PLAN_LOCK:
        cur = plans()
        cur[aid] = rec
        write_json(PLAN_FILE, cur)
    return rec


async def plan_probe(aid):
    """检测这个号的套餐并存下，返回 (记录, 没检测出来的原因或 None)。读到了就换成新的；没读到保留上次读到的套餐，另记这次的原因，
    不拿默认值顶（agy_pool 看不到 tier 时照 Pro 的换算算，界面上写明没检测出来）。"""
    async with PLAN_LOCKS.setdefault(aid, asyncio.Lock()):
        old = plans().get(aid) or {}
        try:
            plan = await asyncio.to_thread(plan_fetch, aid)
        except Exception as e:
            why = str(e)[:200] or type(e).__name__
            rec = {**{k: old[k] for k in ('plan', 'tier', 'ts') if k in old}, 'error': why, 'error_ts': time.time()}
            await asyncio.to_thread(plan_save, aid, rec)
            return rec, why
        rec = {'plan': plan, 'tier': plan_tier(plan), 'ts': time.time()}
        await asyncio.to_thread(plan_save, aid, rec)
        return rec, None


MODELS_TTL = 600
MODELS_SEEN: dict[str, tuple] = {}   # 号编号 → (取到的时刻, [(模型编号, 名字)])
MODELS_DIR = ROOT / 'models'          # 每个号上次取到的模型表 <号编号>.json：查看器重启后、现取失败时退回它
MODELS_BUSY: set[str] = set()         # 正在后台现取的号，同一个号不叠着起


def models_fetch(aid):
    """现场跑 `agy models`（每行「编号<TAB>名字」，向服务端拉取当前可用列表），记进内存和 MODELS_DIR，返回 [(编号, 名字)]；查不了抛 RuntimeError。
    模型表由服务端动态下发、会随时间调整，因此网页的模型菜单、新建和换模型的核对都按这里的表走，不再写死静态列表。"""
    argv,cwd,env=command([CLI,'models'],mkdir(mkdir(runtime_root())/'quota-work'),print_env(aid))
    try:
        p = subprocess.run(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                           capture_output=True, text=True, timeout=QUOTA_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f'agy models {QUOTA_TIMEOUT} 秒没有返回') from None
    rows = [(a.strip(), b.strip() or a.strip()) for a, _, b in (line.partition('\t') for line in p.stdout.splitlines() if '\t' in line) if a.strip()]
    if p.returncode or not rows:
        raise RuntimeError(f'agy models 退出码 {p.returncode}：' + ((p.stderr or p.stdout).strip()[-300:] or '没有输出'))
    now = time.time()
    MODELS_SEEN[aid] = (now, rows)
    try:
        tmp = mkdir(MODELS_DIR) / f'.{aid}.{uuid.uuid4().hex}.json.tmp'
        tmp.write_text(json.dumps({'ts': now, 'models': rows}, ensure_ascii=False))
        os.replace(tmp, MODELS_DIR / f'{aid}.json')
    except OSError as e:
        print(f"{time.strftime('%F %T')} 反重力号 {aid} 的模型表存盘失败（{e}），内存里的照旧能用", flush=True)
    return rows


def models_saved(aid):
    """内存里的表，没有就读 MODELS_DIR 里上次存的（读到的放进内存，时刻照存的时刻，过期照样会被现取换掉）；都没有返回 (0, [])。"""
    hit = MODELS_SEEN.get(aid)
    if hit:
        return hit
    try:
        d = json.loads((MODELS_DIR / f'{aid}.json').read_text())
        hit = (float(d['ts']), [tuple(r) for r in d['models']])
    except (OSError, ValueError, KeyError, TypeError):
        return 0, []
    MODELS_SEEN[aid] = hit
    return hit


def models_table(aid, wait=True):
    """这个号能用的模型 [(编号, 名字)]：缓存不到 MODELS_TTL 秒就用缓存；过期了 wait=True 当场现取，wait=False 在后台线程现取、先给上次的表
    （网页拿账号表时用，不让 /api/config 等 agy）。现取失败退回上次的表（写日志）；从没取到过、又现取失败：wait=True 抛 RuntimeError，wait=False 返回 []。
    停用、没授权的号和 quota_skip.json 里的号（同 quota_rows）后台不去取，只给上次的表。"""
    ts, rows = models_saved(aid)
    if rows and time.time() - ts < MODELS_TTL:
        return rows
    if not wait:
        if aid not in MODELS_BUSY and aid in quota_rows():
            MODELS_BUSY.add(aid)
            def bg():
                try:
                    models_fetch(aid)
                except Exception as e:
                    print(f"{time.strftime('%F %T')} 后台取反重力号 {aid} 的模型表失败（{e}），照旧用上次的表", flush=True)
                finally:
                    MODELS_BUSY.discard(aid)
            threading.Thread(target=bg, daemon=True, name=f'agy-models-{aid[:8]}').start()
        return rows
    try:
        return models_fetch(aid)
    except RuntimeError as e:
        if not rows:
            raise
        print(f"{time.strftime('%F %T')} 现取反重力号 {aid} 的模型表失败（{e}），退回 {time.strftime('%m-%d %H:%M', time.localtime(ts))} 取到的表", flush=True)
        return rows


def models_of(aid):
    """这个号能用的模型编号（models_table 当场取，失败退回上次的表）；从没取到过、又查不了抛 RuntimeError。"""
    return [m for m, _ in models_table(aid)]


TIER_SUFFIX = ('low', 'medium', 'high', 'xhigh', 'max')   # 模型编号末尾表示思考强度的那一段（同 agy --effort 认的几档）


def model_groups(rows):
    """把 agy models 的表按基础名并起来，给网页菜单用：[(值, 名字, [档位…])]，照表里第一次出现的先后。
    agy 的思考强度绑在模型编号上：gemini-4-hydrogen + --effort low 解析成 gemini-4-hydrogen-low，
    带档位的编号再带不一致的 --effort 报「conflicts with --effort」，只有一档的（claude-sonnet-4-6）带 --effort 就报「--effort is not supported」。
    所以同一基础名有两档以上的并成一项（值是基础名、档位从低到高排，网页上是一条从左到右的滑块；agy 表里是 high、xhigh、medium、low 这样乱的），
    只有一项的照原编号、没有档位（gpt-oss-120b-medium 末尾虽是 medium，只此一档，照原样）。"""
    groups, order = {}, []
    for mid, name in rows:
        base, _, tier = mid.rpartition('-')
        key = base if base and tier in TIER_SUFFIX else mid
        if key not in groups:
            groups[key] = []; order.append(key)
        groups[key].append((mid, name, tier if key != mid else None))
    out = []
    for key in order:
        g = groups[key]
        if len(g) < 2 or any(t is None for _, _, t in g):
            out += [(mid, name, []) for mid, name, _ in g]
            continue
        label = re.sub(r'\s*\((low|medium|high|xhigh|max)\)\s*$', '', g[0][1], flags=re.I)
        out.append((key, key if label == g[0][0] else label, sorted((t for _, _, t in g), key=TIER_SUFFIX.index)))
    return out


def model_ok(model, ids):
    """模型编号认不认：表里有，或者表里有它带档位后缀的（gemini-3.8-flash 对上 gemini-3.8-flash-high；agy 认不带后缀的写法）。"""
    return model in ids or any(i.startswith(model + '-') for i in ids)


# —— 分身（使用 agy 原生的 /fork）——
# 非交互模式不支持 /fork（「/fork is not available in print mode」），ACP 也没有分叉；只有交互界面的 /fork 能用：伪终端里续上父会话、敲 /fork，
# 日志里写「Forked conversation 父 -> 子」（分出来的会话可用 -p --conversation 独立续接）。交互模式在未信任的目录会先询问信任，
# 因此启动前先把工作目录写进该账号的 trustedWorkspaces（非交互模式不问也不记）。
FORK_TIMEOUT = 60
FORK_RE = r'Forked conversation {} -> ([0-9a-f]{{8}}-[0-9a-f]{{4}}-[0-9a-f]{{4}}-[0-9a-f]{{4}}-[0-9a-f]{{12}})'


def trust_dir(aid, cwd):
    """把工作目录（真实路径：agy 按 getcwd 认目录）写进这个号的 gemini/antigravity-cli/settings.json 的 trustedWorkspaces，别的键照留；已经有就不动。"""
    path = hostfs.Path(print_env(aid)['HOME']) / '.gemini' / 'antigravity-cli' / 'settings.json'
    if hostfs.SPLIT:
        native_client().call('trust',path=str(path),cwd=str(cwd));return True
    real = os.path.realpath(cwd)
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        data = {}
    except ValueError as e:
        raise RuntimeError(f'{path} 不是合法的 JSON（{e}），没有改它；请先核对') from None
    if not isinstance(data, dict):
        raise RuntimeError(f'{path} 不是 JSON 对象，没有改它；请先核对')
    have = data.get('trustedWorkspaces') or []
    if real in have:
        return False
    if path.is_symlink():
        raise RuntimeError(f'{path} 是软链接，不经由它写入')
    data['trustedWorkspaces'] = [*have, real]
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / ('.' + str(uuid.uuid4()))
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, 'w') as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
    return True


def fork_native(aid, native_id, cwd, model=None):
    """用 agy 交互界面的 /fork 分叉会话，返回新会话编号；不成就抛 RuntimeError（带屏幕最后几行）。在线程里调，最多 FORK_TIMEOUT 秒。"""
    trust_dir(aid, cwd)
    log = mkdir(mkdir(runtime_root()) / 'fork-logs') / f'{native_id}-{int(time.time())}.log'
    env = {**print_env(aid), 'TERM': 'xterm-256color', 'COLUMNS': '120', 'LINES': '40'}
    env.pop('NO_COLOR', None)
    args = [CLI, '--conversation', native_id, '--log-file', str(log), *(['--model', model] if model else [])]
    master, slave = pty.openpty()
    args,run_cwd,env=command(args,cwd,env,announce=True)
    p = subprocess.Popen(args, cwd=run_cwd, env=env, stdin=slave, stdout=slave, stderr=slave, start_new_session=True)
    os.close(slave)
    native_pid=None
    screen, end = bytearray(), time.time() + FORK_TIMEOUT
    clean = lambda b: re.sub(r'\x1b\[[0-9;?<>=]*[A-Za-z~]|\x1b\][^\x07]*\x07|\x1b[()][A-Z0-9]|[\x00-\x08\x0b-\x1f]', ' ', bytes(b).decode(errors='replace'))
    def pump(until):
        nonlocal native_pid
        import select
        while time.time() < end:
            if until(): return True
            if p.poll() is not None: return until()
            r, _, _ = select.select([master], [], [], .2)
            if r:
                try: screen.extend(os.read(master, 65536))
                except OSError: return until()
                if hostfs.SPLIT and native_pid is None and (m:=re.search(rb'"agy_viewer_pid":\s*(\d+)',screen)):
                    from convo import chat
                    candidate=int(m.group(1))
                    if p.pid in chat.lineage(candidate):native_pid=candidate
        return until()
    found = lambda: re.search(FORK_RE.format(re.escape(native_id)), log.read_text(errors='replace') if log.exists() else '')
    try:
        if not pump(lambda: b'for shortcuts' in screen or b'trust the contents' in screen):
            raise RuntimeError('agy 交互界面没有起来：' + clean(screen)[-300:].strip())
        if b'trust the contents' in screen:
            raise RuntimeError('agy 还是问了要不要信任这个目录（trustedWorkspaces 没生效），没有替它答；屏幕：' + clean(screen)[-200:].strip())
        os.write(master, b'/fork'); time.sleep(.8)   # 斜杠命令先出补全菜单，停一下再回车
        os.write(master, b'\r')
        if not pump(found):
            raise RuntimeError('敲了 /fork，agy 日志里没等到「Forked conversation」：' + clean(screen)[-300:].strip())
        return found().group(1)
    finally:
        with contextlib.suppress(OSError): os.write(master, b'\x03'); time.sleep(.3); os.write(master, b'\x03')
        def signal_fork(sig):
            if native_pid:hostfs.kill(-native_pid,sig)
            else:os.killpg(p.pid,sig)
        with contextlib.suppress(ProcessLookupError):signal_fork(signal.SIGTERM)
        try:p.wait(5)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(ProcessLookupError):signal_fork(signal.SIGKILL)
        os.close(master)


COMPACT_TIMEOUT = 180
SLASH_WAIT = 12


def compact_native(aid, native_id, cwd, model=None, effort=None, dirs=(), mode_args=(), holder=None):
    """用 agy 交互界面的 /compact 手动压缩会话上下文（非交互模式不支持 /compact，ACP 不能传 --effort）。
    带原会话模型、思考强度、权限参数和 --add-dir（保住 GEMINI.md 失忆规则并复用缓存），等登录后斜杠命令加载完毕再发 /compact，
    返回落盘的检查点字典；中途停止或失败抛 RuntimeError。在线程里调，最多 COMPACT_TIMEOUT 秒。"""
    trust_dir(aid, cwd)
    cid = ident(native_id)
    before_step = checkpoint_data(aid, cid)
    log = mkdir(mkdir(runtime_root()) / 'compact-logs') / f'{cid}-{int(time.time() * 1000)}.log'
    env = {**print_env(aid), 'TERM': 'xterm-256color', 'COLUMNS': '120', 'LINES': '40'}
    env.pop('NO_COLOR', None)
    args = [CLI, '--conversation', cid, '--log-file', str(log), *mode_args]
    if model: args += ['--model', model]
    if effort: args += ['--effort', effort]
    for d in dirs: args += ['--add-dir', str(d)]
    if holder and holder.get('cancel'): raise RuntimeError('已停止上下文压缩')
    master, slave = pty.openpty()
    args, run_cwd, env = command(args, cwd, env, announce=True)
    if holder and holder.get('cancel'):
        os.close(master); os.close(slave)
        raise RuntimeError('已停止上下文压缩')
    p = subprocess.Popen(args, cwd=run_cwd, env=env, stdin=slave, stdout=slave, stderr=slave, start_new_session=True)
    os.close(slave)
    if holder is not None:
        holder['proc'] = p; holder['agy_pid'] = None
        if holder.get('cancel'):
            with contextlib.suppress(ProcessLookupError): os.killpg(p.pid, signal.SIGTERM)
    native_pid = None
    screen, end = bytearray(), time.time() + COMPACT_TIMEOUT
    clean = lambda b: re.sub(r'\x1b\[[0-9;?<>=]*[A-Za-z~]|\x1b\][^\x07]*\x07|\x1b[()][A-Z0-9]|[\x00-\x08\x0b-\x1f]', ' ', bytes(b).decode(errors='replace'))
    def pump(until, limit=None):
        nonlocal native_pid
        import select
        deadline = min(end, time.time() + limit) if limit is not None else end
        while time.time() < deadline:
            if holder and holder.get('cancel'): raise RuntimeError('已停止上下文压缩')
            if until(): return True
            if p.poll() is not None: return until()
            r, _, _ = select.select([master], [], [], .2)
            if r:
                try: screen.extend(os.read(master, 65536))
                except OSError: return until()
                if hostfs.SPLIT and native_pid is None and (m := re.search(rb'"agy_viewer_pid":\s*(\d+)', screen)):
                    from convo import chat
                    candidate = int(m.group(1))
                    if p.pid in chat.lineage(candidate):
                        native_pid = candidate
                        if holder is not None: holder['agy_pid'] = candidate
        return until()
    def log_text():
        with contextlib.suppress(OSError):
            if log.exists(): return log.read_text(errors='replace')
        return ''
    def slash_loaded():
        t = log_text()
        if not t or 'Launching CLI mode' not in t: return None   # 假 CLI 脚本或尚未写启动日志
        for mark in ('Experiments refreshed after login', 'serving AICode FetchConfig'):
            pos = t.rfind(mark)
            if pos >= 0 and ('Reloading system slash commands' in t[pos:] or 'Slash commands unchanged' in t[pos:]):
                return True
        return False
    try:
        if not pump(lambda: b'for shortcuts' in screen or b'trust the contents' in screen, 30):
            raise RuntimeError('agy 交互界面没有起来：' + clean(screen)[-300:].strip())
        if b'trust the contents' in screen:
            raise RuntimeError('agy 还是问了要不要信任这个目录（trustedWorkspaces 没生效），没有替它答；屏幕：' + clean(screen)[-200:].strip())
        pump(lambda: False, .2)
        if slash_loaded() is False:
            pump(lambda: bool(slash_loaded()), SLASH_WAIT)
            pump(lambda: False, .3)
        sent_at = len(screen)
        os.write(master, b'/compact')
        pump(lambda: False, .8)
        if holder and holder.get('cancel'): raise RuntimeError('已停止上下文压缩')
        submit_at = len(screen)
        os.write(master, b'\r')
        got, last_db, err_msg = [], 0.0, None
        def compact_done():
            nonlocal got, last_db, err_msg
            after_txt = re.sub(r' +', ' ', clean(screen[submit_at:]))
            if 'Unknown command: /compact' in after_txt:
                err_msg = 'agy 未加载 /compact 命令（上游配置拉取超时或不可用），本次未压缩'
                return True
            for bad in ('Nothing to compact', 'nothing to compact', 'Compaction failed', 'Failed to compact'):
                if bad in after_txt:
                    err_msg = 'agy 未能执行压缩：' + after_txt[-240:].strip()
                    return True
            now = time.time()
            compacted = 'Conversation compacted' in after_txt
            if compacted or now - last_db >= 1.0:
                last_db = now
                rows = checkpoint_data(aid, cid, before_step)
                if rows:
                    got = rows
                    if compacted: return True
            return False
        pump(compact_done)
        if err_msg: raise RuntimeError(err_msg)
        if got:
            pump(lambda: False, .3)   # 等完整日志 transcript_full.jsonl 刷完最后一行
            got = checkpoint_data(aid, cid, before_step) or got
            return got[-1]
        got = checkpoint_data(aid, cid, before_step)
        if got: return got[-1]
        raise RuntimeError('敲了 /compact，agy 没有完成上下文压缩：' + re.sub(r' +', ' ', clean(screen[sent_at:]))[-300:].strip())
    finally:
        with contextlib.suppress(OSError): os.write(master, b'\x03'); time.sleep(.2); os.write(master, b'\x03')
        def signal_compact(sig):
            if native_pid: hostfs.kill(-native_pid, sig)
            else: os.killpg(p.pid, sig)
        with contextlib.suppress(ProcessLookupError): signal_compact(signal.SIGTERM)
        try: p.wait(5)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(ProcessLookupError): signal_compact(signal.SIGKILL)
            with contextlib.suppress(subprocess.TimeoutExpired): p.wait(3)
        if holder is not None: holder['proc'] = None
        os.close(master)


def usage_log(rec):
    mkdir(ROOT)
    with open(USAGE_LOG, 'a', encoding='utf-8') as f:
        f.write(json.dumps(rec, ensure_ascii=False) + '\n')


_POOL_LOCK = threading.Lock()
_pool_cache: tuple = (None, {}, {})   # ((路径, inode, 修改时间 ns, 大小), 原表, 号名 → 记录元组)


def _pool_ro() -> tuple[dict, dict[str, tuple]]:
    """按 stat 缓存 accounts.json（write_json 先写临时文件再换上，内容一变 inode 和修改时间就变）：
    推送轮询每圈查标签页模型都要经 account_row 问一次号表，不再每次打开文件解析 JSON。调用方不可改返回值。"""
    global _pool_cache
    p = ROOT / 'accounts.json'
    try:
        st = p.stat()
    except FileNotFoundError:
        return {}, {}
    key = (str(p), st.st_ino, st.st_mtime_ns, st.st_size)
    hit = _pool_cache
    if hit[0] == key:
        return hit[1], hit[2]
    rows = json.loads(p.read_text())
    by_label: dict[str, list] = {}
    for r in rows.values():
        if isinstance(r, dict) and 'label' in r:
            by_label.setdefault(r['label'], []).append(r)
    ro_label = {k: tuple(v) for k, v in by_label.items()}
    with _POOL_LOCK:
        _pool_cache = (key, rows, ro_label)
    return rows, ro_label


def rows_by_label(label: str) -> tuple:
    """按网页号名只读查匹配记录；调用方要改字段须另拷。"""
    return _pool_ro()[1].get(label, ())


def pool():
    return copy.deepcopy(_pool_ro()[0])


def account(aid, active=True):
    row = pool().get(ident(aid))
    if not row:
        raise HTTPException(404, '找不到这个 Antigravity 账号')
    if active and not row['enabled']:
        raise HTTPException(409, '此账号已暂停；请先恢复使用')
    return row


def profile(aid):
    ident(aid)
    if pool().get(aid, {}).get('profile') == 'default':
        if hostfs.SPLIT:raise RuntimeError('跨用户实例不使用查看器本人的默认登录，请为专用原生账号完成官方授权')
        # 本机已有的默认登录原位使用，不复制钥匙环或令牌。
        # 1.5.9在SSH_*存在时选了不能读到这份本机登录的认证路径；只清本子进程标记。
        keys = {'PATH', 'LANG', 'LC_ALL', 'TZ', 'USER', 'LOGNAME', 'SSL_CERT_FILE', 'SSL_CERT_DIR',
                'HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY', 'NO_PROXY', 'http_proxy', 'https_proxy',
                'all_proxy', 'no_proxy', 'DBUS_SESSION_BUS_ADDRESS', 'XDG_CONFIG_HOME', 'XDG_RUNTIME_DIR'}
        env = {k: v for k, v in os.environ.items() if k in keys}
        env['HOME'] = str(Path.home())
        runtime = Path('/run/user') / str(os.getuid())
        if (runtime / 'bus').exists():
            env.setdefault('XDG_RUNTIME_DIR', str(runtime))
            env.setdefault('DBUS_SESSION_BUS_ADDRESS', 'unix:path=' + str(runtime / 'bus'))
        env.update(TERM='dumb', NO_COLOR='1')
        return [CLI, 'acp', '--disable-telemetry'], env
    home = mkdir(mkdir(runtime_root()) / 'profiles' / ident(aid))
    paths = {k: mkdir(home / k) for k in ('gemini', 'runtime', 'config', 'cache')}
    # 不继承原来的 HOME、桌面钥匙环、Google ADC/API key。也不导出任何别人的订阅登录。
    env = {k: v for k, v in os.environ.items() if k in {
        'PATH', 'LANG', 'LC_ALL', 'TZ', 'USER', 'LOGNAME', 'SSL_CERT_FILE', 'SSL_CERT_DIR',
        'HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY', 'NO_PROXY', 'http_proxy', 'https_proxy',
        'all_proxy', 'no_proxy', 'SSH_CONNECTION', 'SSH_CLIENT'}}
    if hostfs.SPLIT:
        # 新的双UID执行环境不依赖su/服务恰好继承的代理变量，和实例现有出网配置一致；同UID旧接入不变。
        port=instance.proxy_port(pool().get(aid,{}).get('label') or '')
        for key in ('http_proxy','https_proxy','all_proxy','HTTP_PROXY','HTTPS_PROXY','ALL_PROXY'):
            if port:env[key]='http://127.0.0.1:'+str(port)
            else:env.pop(key,None)
    elif (ns_port:=(instance._conf.get('native_self_add') or {}).get('proxy_port')):
        for key in ('http_proxy','https_proxy','all_proxy','HTTP_PROXY','HTTPS_PROXY','ALL_PROXY'):
            env[key]='http://127.0.0.1:'+str(int(ns_port))
    env.update(HOME=str(home), XDG_CONFIG_HOME=str(paths['config']), XDG_CACHE_HOME=str(paths['cache']),
               XDG_RUNTIME_DIR=str(paths['runtime']), DBUS_SESSION_BUS_ADDRESS='unix:path=' + str(paths['runtime'] / 'bus'),
               TERM='dumb', NO_COLOR='1')
    # 不传 --app-data-dir：agy 把它当成 gemini 目录下的子目录名，绝对路径会让语言服务器拒绝启动
    # （传绝对路径会报 must not be absolute）。应用数据照默认落在各自 gemini 目录的 antigravity-cli 下，账号之间照样隔开。
    args = [CLI, 'acp', '--gemini-dir', str(paths['gemini']), '--disable-telemetry']
    return args, env


async def register_default(label='agy'):
    # 只能从属主本机命令登记；网页建号不能指定任意目录或冒领默认登录。
    async with POOL_LOCK:
        rows = await asyncio.to_thread(pool)
        same = next((r for r in rows.values() if r.get('profile') == 'default'), None)
        if same:
            return same
        aid = str(uuid.uuid4())
        row = {'id': aid, 'label': label, 'enabled': True, 'authenticated': True, 'profile': 'default'}
        rows[aid] = row
        await asyncio.to_thread(write_json, ROOT / 'accounts.json', rows)
        return row


async def set_auth(aid, ready):
    async with POOL_LOCK:
        rows = await asyncio.to_thread(pool)
        if aid not in rows:
            return
        rows[aid]['authenticated'] = ready
        await asyncio.to_thread(write_json, ROOT / 'accounts.json', rows)


class Login:
    def __init__(self, aid):
        self.aid, self.text, self.state, self.error = aid, '', 'starting', ''
        self.proc = None
        self.native_pid = None
        self.lock_fd = None
        self.fd = None
        self.task = None

    def view(self):
        return {'state': self.state, 'output': self.text, 'error': self.error}

    async def start(self):
        args, env = await asyncio.to_thread(profile, self.aid)
        master, slave = pty.openpty()
        attrs = termios.tcgetattr(slave)
        attrs[3] &= ~termios.ECHO   # 授权码不回显、不记入日志。
        termios.tcsetattr(slave, termios.TCSANOW, attrs)
        args,cwd,env=command([*args,'--login'],env['HOME'],env,announce=True)
        try:
            self.proc = await asyncio.create_subprocess_exec(*args, stdin=slave, stdout=slave,
                stderr=slave, cwd=cwd, env=env, start_new_session=True)
        except BaseException:
            os.close(master)
            raise
        finally:
            os.close(slave)
        self.fd, self.state = master, 'waiting'
        os.set_blocking(master, False)
        asyncio.get_running_loop().add_reader(master, self.read)
        self.task = asyncio.create_task(self.finish())

    def read(self):
        try:
            data = os.read(self.fd, 65536)
            if data:
                self.text = (self.text + ANSI.sub('', data.decode('utf-8', 'replace')))[-24000:]
                if hostfs.SPLIT and (m:=re.search(r'\{"agy_viewer_pid":\s*(\d+)\}\r?\n',self.text)):
                    from convo import chat
                    candidate=int(m.group(1))
                    if self.proc.pid in chat.lineage(candidate):self.native_pid=candidate
                    self.text=self.text[:m.start()]+self.text[m.end():]
        except (OSError, TypeError):
            pass  # PTY 子进程退出时读端会报 EIO；finish 负责报告实际退出状态。

    async def finish(self):
        try:
            rc = await asyncio.wait_for(self.proc.wait(), LOGIN_TIMEOUT)
            self.read()
            self.state = 'success' if rc == 0 else 'error'
            if rc:
                self.error = '官方登录程序退出，退出码 ' + str(rc) + '；请查看上面的提示后重试。'
            await set_auth(self.aid, rc == 0)
        except asyncio.TimeoutError:
            self.error, self.state = '登录超过十分钟，请重新发起授权。', 'error'
            await self.kill()
        finally:
            if self.fd is not None:
                asyncio.get_running_loop().remove_reader(self.fd)
                os.close(self.fd)
                self.fd = None
            if self.lock_fd is not None:
                os.close(self.lock_fd);self.lock_fd=None

    async def kill(self):
        if self.proc and self.proc.returncode is None:
            async def signal_login(sig):
                if self.native_pid:await asyncio.to_thread(hostfs.kill,-self.native_pid,sig)
                else:os.killpg(self.proc.pid,sig)
            with contextlib.suppress(ProcessLookupError):await signal_login(signal.SIGTERM)
            try:
                await asyncio.wait_for(self.proc.wait(), 3)
            except asyncio.TimeoutError:
                with contextlib.suppress(ProcessLookupError):await signal_login(signal.SIGKILL)
                await self.proc.wait()


class RPCError(RuntimeError):
    pass


class Client:
    def __init__(self, session):
        self.session, self.proc = session, None
        self.pending, self.serial = {}, 0
        self.reader = self.stderr = None
        self.error_tail = ''
        self.caps = {}
        self.loading = True
        self.send_lock = asyncio.Lock()
        self.requests = set()

    async def start(self):
        if hostfs.SPLIT:raise RuntimeError('双UID实例只使用非交互原生驱动，不以查看器身份运行旧ACP会话')
        args, env = await asyncio.to_thread(profile, self.session.meta['account'])
        self.proc = await asyncio.create_subprocess_exec(*args, stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, cwd=self.session.meta['cwd'],
            env=env, start_new_session=True, limit=16 * 1024 * 1024)
        self.reader = asyncio.create_task(self.read())
        self.stderr = asyncio.create_task(self.drain_errors())
        result = await self.call('initialize', {'protocolVersion': 1,
            'clientInfo': {'name': 'cc-viewer', 'title': 'CC Viewer', 'version': '1'},
            'clientCapabilities': {'fs': {'readTextFile': False, 'writeTextFile': False}, 'terminal': False}})
        if result.get('protocolVersion') != 1:
            raise RPCError('ACP 协议版本不兼容；未发出对话请求。')
        self.caps = result.get('agentCapabilities', {})

    async def send(self, value):
        if not self.proc or self.proc.returncode is not None:
            raise RPCError('Antigravity 进程已退出')
        async with self.send_lock:
            self.proc.stdin.write((json.dumps(value, ensure_ascii=False) + '\n').encode())
            await self.proc.stdin.drain()

    async def call(self, method, params, timeout=45):
        self.serial += 1
        i = self.serial
        fut = asyncio.get_running_loop().create_future()
        self.pending[i] = fut
        try:
            await self.send({'jsonrpc': '2.0', 'id': i, 'method': method, 'params': params})
            return await asyncio.wait_for(fut, timeout) if timeout else await fut
        finally:
            self.pending.pop(i, None)

    async def notify(self, method, params):
        await self.send({'jsonrpc': '2.0', 'method': method, 'params': params})

    async def read(self):
        why = 'Antigravity 连接已关闭；历史已保留，请重新打开会话续接。'
        try:
            while raw := await self.proc.stdout.readline():
                msg = json.loads(raw)
                if 'method' in msg:
                    if 'id' in msg:
                        t = asyncio.create_task(self.request(msg))
                        self.requests.add(t)
                        t.add_done_callback(self.requests.discard)
                    elif msg['method'] == 'session/update':
                        p = msg.get('params', {})
                        native = self.session.meta.get('native_id')
                        if native and p.get('sessionId') != native:
                            raise RPCError('ACP 回传了其他会话的事件，已停止以防串会话。')
                        if not self.loading:
                            await self.session.update(p.get('update', {}))
                elif msg.get('id') in self.pending:
                    fut = self.pending[msg['id']]
                    if not fut.done():
                        if 'error' in msg:
                            err = msg['error']
                            fut.set_exception(RPCError(str(err.get('message', err))))
                        else:
                            fut.set_result(msg.get('result', {}))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            why = 'ACP 连接错误：' + str(exc)
        finally:
            for fut in list(self.pending.values()):
                if not fut.done():
                    fut.set_exception(RPCError(why))
            for task in list(self.requests):
                task.cancel()
            self.session.permissions.clear()
            if self.session.busy:
                self.session.error = why
            self.session.publish({'type': 'state', **self.session.state()})
            await self.close()

    async def drain_errors(self):
        while raw := await self.proc.stderr.read(4096):
            self.error_tail = (self.error_tail + raw.decode('utf-8', 'replace'))[-8000:]

    async def request(self, msg):
        rid, p, method = msg['id'], msg.get('params', {}), msg['method']
        try:
            if method != 'session/request_permission':
                await self.send({'jsonrpc': '2.0', 'id': rid, 'error': {'code': -32601, 'message': '此客户端不支持该能力'}})
                return
            if not self.session.busy or p.get('sessionId') != self.session.meta.get('native_id'):
                await self.send({'jsonrpc': '2.0', 'id': rid, 'result': {'outcome': {'outcome': 'cancelled'}}})
                return
            key = str(uuid.uuid4())
            fut = asyncio.get_running_loop().create_future()
            self.session.permissions[key] = {'id': key, 'tool': p.get('toolCall', {}), 'options': p.get('options', []), 'future': fut}
            self.session.publish({'type': 'state', **self.session.state()})
            try:
                outcome = await fut
                await self.send({'jsonrpc': '2.0', 'id': rid, 'result': {'outcome': outcome}})
            finally:
                self.session.permissions.pop(key, None)
                self.session.publish({'type': 'state', **self.session.state()})
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.session.error = '审批回传失败：' + str(exc)
            self.session.publish({'type': 'state', **self.session.state()})

    async def close(self):
        for p in list(self.session.permissions.values()):
            if not p['future'].done():
                p['future'].set_result({'outcome': 'cancelled'})
        if self.proc and self.proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(self.proc.pid, signal.SIGTERM)
            try:
                await asyncio.wait_for(self.proc.wait(), 3)
            except asyncio.TimeoutError:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(self.proc.pid, signal.SIGKILL)
                await self.proc.wait()
        for task in (self.reader, self.stderr):
            if task and task is not asyncio.current_task():
                task.cancel()
        CLIENTS.pop(self.session.meta['id'], None)


def model_options(result):
    for c in result.get('configOptions', []):
        if c.get('category') == 'model' or c.get('id') == 'model':
            options = []
            for row in c.get('options', []):
                for opt in row.get('options', [row]):
                    value, name = opt.get('value', ''), opt.get('name', '')
                    if 'gemini' in (str(value) + ' ' + name).lower():
                        options.append({'id': value, 'name': name or value})
            return options, c.get('currentValue'), c.get('id')
    m = result.get('models', {})
    return ([{'id': x['modelId'], 'name': x.get('name', x['modelId'])}
             for x in m.get('availableModels', []) if 'gemini' in (x['modelId'] + ' ' + x.get('name', '')).lower()],
            m.get('currentModelId'), None)


class Session:
    def __init__(self, meta):
        self.meta, self.items, self.sinks, self.permissions = meta, [], set(), {}
        self.busy, self.error, self.task = False, '', None
        self.lock = asyncio.Lock()
        self.client = None
        self.models, self.model_config = [], None
        self.text_id = None

    @property
    def folder(self):
        return ROOT / 'sessions' / self.meta['id']

    def state(self):
        return {'running': self.busy, 'error': self.error, 'model': self.meta.get('model'), 'models': self.models,
                'permissions': [{k: v for k, v in p.items() if k != 'future'} for p in self.permissions.values()]}

    def snapshot(self):
        return {'meta': self.meta, 'items': self.items, **self.state()}

    def publish(self, event):
        for q in list(self.sinks):
            try:
                q.put_nowait(event)
            except asyncio.QueueFull:
                # 慢页面必须重新取快照，不静默漏掉工具和审批。
                while not q.empty():
                    q.get_nowait()
                q.put_nowait({'type': 'resync'})

    async def save(self):
        await asyncio.to_thread(write_json, self.folder / 'meta.json', self.meta)

    def append_disk(self, event):
        mkdir(self.folder)
        path = self.folder / 'events.jsonl'
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, 'a') as f:
            f.write(json.dumps(event, ensure_ascii=False) + '\n')
            f.flush()

    def apply(self, event):
        if event['type'] == 'item':
            item = event['item']
            old = next((x for x in self.items if x['id'] == item['id']), None)
            if old is None:
                self.items.append(item)
            else:
                old.update(item)
        elif event['type'] == 'append':
            old = next(x for x in self.items if x['id'] == event['id'])
            old['text'] += event['text']

    async def record(self, event):
        await asyncio.to_thread(self.append_disk, event)
        self.apply(event)
        self.publish(event)

    async def update(self, update):
        kind = update.get('sessionUpdate')
        if kind in ('agent_message_chunk', 'agent_thought_chunk'):
            content = update.get('content', {})
            if content.get('type') != 'text':
                self.error = '收到暂不支持的非文字输出；原生会话仍保留该内容。'
                self.publish({'type': 'state', **self.state()})
                return
            row_kind = 'thinking' if kind == 'agent_thought_chunk' else 'text'
            if not self.text_id or not self.items or self.items[-1]['id'] != self.text_id or self.items[-1]['kind'] != row_kind:
                self.text_id = str(uuid.uuid4())
                await self.record({'type': 'item', 'item': {'id': self.text_id, 'seq': len(self.items), 'kind': row_kind,
                    'text': '', 'ts': int(time.time() * 1000), 'model': self.meta.get('model', 'Gemini')}})
            await self.record({'type': 'append', 'id': self.text_id, 'text': content.get('text', '')})
        elif kind in ('tool_call', 'tool_call_update'):
            self.text_id = None
            key = 'tool-' + str(update.get('toolCallId'))
            old = next((x for x in self.items if x['id'] == key), {})
            tool = {**old, **{k: v for k, v in update.items() if k not in ('sessionUpdate', 'kind')}}
            tool.update(id=key, seq=old.get('seq', len(self.items)), kind='agy-tool', ts=old.get('ts', int(time.time() * 1000)))
            await self.record({'type': 'item', 'item': tool})
        elif kind == 'config_option_update':
            self.models, current, self.model_config = model_options(update)
            self.meta['model'] = current
            self.publish({'type': 'state', **self.state()})
        elif kind == 'session_info_update':
            if update.get('title'):
                self.meta['title'] = update['title']
                await self.save()
                self.publish({'type': 'meta', 'meta': self.meta})

    async def connect(self):
        login = LOGINS.get(self.meta['account'])
        if login and login.state in ('starting', 'waiting'):
            raise RPCError('这个账号正在重新登录，请完成授权后再连接。')
        if self.client and self.client.proc and self.client.proc.returncode is None and not self.client.reader.done():
            return self.client
        async with START_LOCK:
            if len(CLIENTS) >= MAX_CLIENTS:
                idle = next((c for c in CLIENTS.values() if not c.session.busy), None)
                if not idle:
                    raise RPCError('已有八个 Antigravity 会话正在运行，请等其中一个结束。')
                await idle.close()
            client = Client(self)
            self.client = client
            CLIENTS[self.meta['id']] = client
            try:
                await client.start()
                params = {'cwd': self.meta['cwd'], 'mcpServers': []}
                if self.meta.get('native_id'):
                    if not client.caps.get('loadSession'):
                        raise RPCError('此版本未声明支持加载会话；历史已保留，没有新建空会话。')
                    client.loading = True
                    result = await client.call('session/load', {**params, 'sessionId': self.meta['native_id']})
                    client.loading = False
                else:
                    result = await client.call('session/new', params)
                    self.meta['native_id'] = result['sessionId']
                client.loading = False
                self.models, current, self.model_config = model_options(result)
                if not self.models:
                    raise RPCError('官方接口没有返回可选 Gemini 模型，未发出提示词。')
                self.meta['model'] = current
                await self.save()
                return client
            except BaseException:
                await client.close()
                raise

    async def choose_model(self, selected):
        allowed = {x['id'] for x in self.models}
        if selected not in allowed:
            raise HTTPException(400, '请从官方返回的 Gemini 模型列表中选择；不支持第三方模型。')
        if selected != self.meta.get('model'):
            if self.model_config:
                await self.client.call('session/set_config_option', {'sessionId': self.meta['native_id'], 'configId': self.model_config, 'value': selected})
            else:
                await self.client.call('session/set_model', {'sessionId': self.meta['native_id'], 'modelId': selected})
            self.meta['model'] = selected
            await self.save()

    async def turn(self, text, selected):
        try:
            self.text_id = None
            await self.record({'type': 'item', 'item': {'id': str(uuid.uuid4()), 'seq': len(self.items),
                'kind': 'user', 'text': text, 'ts': int(time.time() * 1000)}})
            client = await self.connect()
            await self.choose_model(selected)
            result = await client.call('session/prompt', {'sessionId': self.meta['native_id'],
                'prompt': [{'type': 'text', 'text': text}]}, timeout=None)
            reason = result.get('stopReason', '')
            if reason not in ('end_turn', 'cancelled'):
                self.error = '本轮结束原因：' + (reason or '官方接口未给出原因')
        except Exception as exc:
            self.error = str(exc)
        finally:
            self.busy = False
            for p in list(self.permissions.values()):
                if not p['future'].done():
                    p['future'].set_result({'outcome': 'cancelled'})
            self.meta['updated'] = time.time()
            await self.save()
            self.publish({'type': 'state', **self.state()})


async def get_session(sid):
    ident(sid)
    if sid not in SESSIONS:
        def load():
            folder = ROOT / 'sessions' / sid
            if not (folder / 'meta.json').exists():
                raise HTTPException(404, '找不到这个 Antigravity 会话')
            s = Session(json.loads((folder / 'meta.json').read_text()))
            if (folder / 'events.jsonl').exists():
                with (folder / 'events.jsonl').open() as f:
                    for line in f:
                        s.apply(json.loads(line))
            return s
        loaded = await asyncio.to_thread(load)
        SESSIONS.setdefault(sid, loaded)
    return SESSIONS[sid]


class AccountBody(BaseModel):
    label: str = Field(min_length=1, max_length=60)


class EnableBody(BaseModel):
    enabled: bool


class CodeBody(BaseModel):
    code: str = Field(min_length=1, max_length=4096)


class NewBody(BaseModel):
    account: str
    cwd: str = Field(min_length=1, max_length=4096)


class PromptBody(BaseModel):
    account: str
    text: str = Field(min_length=1, max_length=200000)
    model: str
    images: list = Field(default_factory=list)


class ApprovalBody(BaseModel):
    option: str


class ModelBody(BaseModel):
    model: str


async def overview():
    rows = await asyncio.to_thread(pool)
    def sessions():
        root = ROOT / 'sessions'
        return sorted([json.loads(p.read_text()) for p in root.glob('*/meta.json')], key=lambda x: x.get('updated', 0), reverse=True)
    return {'accounts': list(rows.values()), 'sessions': await asyncio.to_thread(sessions),
            'crossAccount': False, 'crossAccountNote': CROSS_ACCOUNT_NOTE,
            'unsupported': ['图片输入', '跨引擎切换', '分身', '定时任务'], 'billing': False}


async def add_account(body: AccountBody, *, owner=None, public=False, enabled=True):
    async with POOL_LOCK:
        rows = await asyncio.to_thread(pool)
        aid = str(uuid.uuid4())
        row = {'id': aid, 'label': body.label.strip(), 'enabled': enabled, 'authenticated': False}
        if owner:row.update(owner=owner,public=public,verified=False)
        if not row['label']:
            raise HTTPException(400, '请输入账号名称')
        if row['label'] in instance.ACCOUNTS or any(r['label']==row['label'] for r in rows.values()):raise HTTPException(409,'账号名称已存在，未替换任何登记')
        await asyncio.to_thread(profile, aid)
        rows[aid] = row
        await asyncio.to_thread(write_json, ROOT / 'accounts.json', rows)
    return row


async def toggle_account(aid: str, body: EnableBody):
    async with POOL_LOCK:
        rows = await asyncio.to_thread(pool)
        if ident(aid) not in rows:
            raise HTTPException(404, '找不到这个账号')
        rows[aid]['enabled'] = body.enabled
        await asyncio.to_thread(write_json, ROOT / 'accounts.json', rows)
    return rows[aid]


async def start_login(aid: str):
    await asyncio.to_thread(account, aid, False)
    if any(c.session.meta['account'] == aid for c in CLIENTS.values()):
        raise HTTPException(409, '此账号还有打开的原生连接，请先关闭对应会话连接，再登录。')
    async with POOL_LOCK:
        old = LOGINS.get(aid)
        if old and old.state in ('starting', 'waiting'):
            return old.view()
        login = LOGINS[aid] = Login(aid)
        try:
            lock_path=mkdir(ROOT/'login-locks')/(ident(aid)+'.lock')
            login.lock_fd=os.open(lock_path,os.O_RDWR|os.O_CREAT|os.O_NOFOLLOW,0o600)
            fcntl.flock(login.lock_fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
            await login.start()
        except Exception as exc:
            if login.lock_fd is not None:os.close(login.lock_fd);login.lock_fd=None
            login.state, login.error = 'error', '无法启动官方登录：' + type(exc).__name__
            raise HTTPException(502, login.error)
        return login.view()


async def login_status(aid: str):
    await asyncio.to_thread(account, aid, False)
    return LOGINS[aid].view() if aid in LOGINS else {'state': 'none', 'output': '', 'error': ''}


async def login_code(aid: str, body: CodeBody):
    await asyncio.to_thread(account, aid, False)
    login = LOGINS.get(aid)
    if not login or login.state != 'waiting' or login.fd is None:
        raise HTTPException(409, '没有正在等待授权的登录流程')
    if any(ord(x) < 32 or ord(x) == 127 for x in body.code):
        raise HTTPException(400, '授权码不能含控制字符或换行')
    os.write(login.fd, (body.code + '\n').encode())
    return {'ok': True}


async def new_session(body: NewBody):
    a = await asyncio.to_thread(account, body.account)
    if not a.get('authenticated'):
        raise HTTPException(409, '请先为这个账号完成官方 Google 登录')
    path = Path(body.cwd).expanduser()
    if not await asyncio.to_thread(path.is_dir):
        raise HTTPException(400, '工作目录不存在')
    sid = str(uuid.uuid4())
    s = Session({'id': sid, 'account': body.account, 'cwd': str(path.resolve()), 'title': '新对话',
                 'native_id': None, 'updated': time.time(), 'model': None})
    SESSIONS[sid] = s
    try:
        await s.connect()
    except Exception as exc:
        s.error = '原生会话创建失败：' + str(exc)
        await s.save()
        raise HTTPException(502, s.error)
    return s.snapshot()


async def snapshot(sid: str):
    return (await get_session(sid)).snapshot()


async def reconnect(sid: str):
    s = await get_session(sid)
    await asyncio.to_thread(account, s.meta['account'])
    async with s.lock:
        if s.busy:
            return s.snapshot()
        try:
            await s.connect()
        except Exception as exc:
            raise HTTPException(502, '原生会话恢复失败，原历史保持不变：' + str(exc))
    return s.snapshot()


async def select_model(sid: str, body: ModelBody):
    s = await get_session(sid)
    await asyncio.to_thread(account, s.meta['account'])
    async with s.lock:
        if s.busy:
            raise HTTPException(409, '当前正在运行，请停止或等待本轮结束后再切换模型。')
        try:
            await s.connect()
            await s.choose_model(body.model)
        except RPCError as exc:
            raise HTTPException(502, str(exc))
        s.publish({'type': 'state', **s.state()})
        return s.state()


async def prompt(sid: str, body: PromptBody):
    s = await get_session(sid)
    if body.account != s.meta['account']:
        raise HTTPException(409, CROSS_ACCOUNT_NOTE)
    await asyncio.to_thread(account, body.account)
    if body.images:
        raise HTTPException(400, '当前内测版尚不支持图片输入；未发送这句话。')
    if body.text.lstrip().startswith('/'):
        raise HTTPException(400, '当前网页内测版暂不开放斜杠命令；请使用网页上的模型和会话控件。')
    async with s.lock:
        if s.busy:
            raise HTTPException(409, '这轮仍在运行，请先停止或等待结束。')
        if body.model not in {x['id'] for x in s.models}:
            raise HTTPException(400, '请先连接会话并选择官方 Gemini 模型')
        s.busy, s.error = True, ''
        s.task = asyncio.create_task(s.turn(body.text, body.model))
        s.publish({'type': 'state', **s.state()})
    return {'accepted': True}


async def approve(sid: str, pid: str, body: ApprovalBody):
    s = await get_session(sid)
    p = s.permissions.get(pid)
    if not s.busy or not p or p['future'].done():
        raise HTTPException(409, '这项审批已结束或过期，没有执行新的授权。')
    if body.option not in {x.get('optionId') for x in p['options']}:
        raise HTTPException(400, '无效的审批选项')
    p['future'].set_result({'outcome': 'selected', 'optionId': body.option})
    return {'ok': True}


async def stop(sid: str):
    s = await get_session(sid)
    if s.busy and s.client:
        for p in list(s.permissions.values()):
            if not p['future'].done():
                p['future'].set_result({'outcome': 'cancelled'})
        try:
            await s.client.notify('session/cancel', {'sessionId': s.meta['native_id']})
            await asyncio.wait_for(asyncio.shield(s.task), 5)
        except (asyncio.TimeoutError, RPCError, BrokenPipeError):
            await s.client.close()
            if s.task and not s.task.done():
                s.task.cancel()
            s.busy = False
            s.error = '原生取消未及时完成，已关闭本会话连接；历史保留，可重新连接续接。'
            s.publish({'type': 'state', **s.state()})
    return s.state()


async def disconnect(sid: str):
    s = await get_session(sid)
    if s.busy:
        raise HTTPException(409, '请先停止这一轮，再关闭连接')
    if s.client:
        await s.client.close()
    return {'ok': True}


