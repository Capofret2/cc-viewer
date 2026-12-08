"""查看器自己的 agy 闹钟：任务存盘，空闲再投递；不使用 CLI 内置 schedule，也不随分身复制。
所有写盘在线程里完成；交付之前先记 sending。重启遇到交付中的任务暂停核对，宁可明示也不重复发收费请求。
"""
import asyncio
import copy
from datetime import datetime
import json
import math
import os
from pathlib import Path
import threading
import time
import uuid
from zoneinfo import ZoneInfo

from core.instance import DATA

TZ = ZoneInfo('Asia/Shanghai')
CLIENT = str(Path(__file__).resolve().parent.parent / 'cctimer')
# 给 AI 的用法说明写进会话的 GEMINI.md（acp_viewer.write_rules、timer_rule），agy 每次起来都读进上下文，用户看不到。
# 不捎在用户消息前面，避免污染会话气泡或在查看器重启后重复注入。
RULE = f"""

定时叫醒：
- 这个会话需要定时叫醒时，用 `{CLIENT}`：`after 秒数 "任务"`；`at "YYYY-MM-DD HH:MM" "任务"`（上海时间）；`every 秒数 "任务"`；`list` 列出；`cancel 编号` 或 `cancel all` 取消。一次性至少 10 秒，周期至少 60 秒。
- 任务由网页查看器存盘计时，会话忙时排队，不随分身复制。不要用 agy 内置的 schedule 代替，那个周期任务不能及时显示。
- 只在用户要求或批准时设定。"""
TASK = None
STORE = None
BROKEN = ''
PUBLISHED = {}  # 每个标签上次送出的定时状态；取消最后一个任务也要把空状态推走
ACTIVE = frozenset(('ready', 'sending', 'sent', 'error'))


class Bad(ValueError):
    pass


def stamp(t):
    return datetime.fromtimestamp(t, TZ).strftime('%Y-%m-%d %H:%M:%S')


def timing(cmd, value, now):
    if cmd in ('after', 'every'):
        try:
            secs = float(value)
        except (TypeError, ValueError):
            raise Bad('秒数要填数字') from None
        lo = 60 if cmd == 'every' else 10
        if not math.isfinite(secs) or not lo <= secs <= 366 * 86400:
            raise Bad(f'秒数须在 {lo} 到 31622400 之间')
        return now + secs, secs if cmd == 'every' else 0
    if cmd == 'at':
        try:
            dt = datetime.fromisoformat(value)
            when = (dt if dt.tzinfo else dt.replace(tzinfo=TZ)).timestamp()
        except (TypeError, ValueError, OverflowError):
            raise Bad('时间请写 YYYY-MM-DD HH:MM（上海时间），也可带明确时区') from None
        if not now < when <= now + 366 * 86400:
            raise Bad('指定时间必须在未来一年以内')
        return when, 0
    raise Bad('不认识这个定时操作')


class Store:
    def __init__(self, path):
        self.path = Path(path)
        self.lock = threading.RLock()
        try:
            d = json.loads(self.path.read_text())
        except FileNotFoundError:
            d = {'version': 1, 'jobs': {}}
        if d.get('version') != 1 or not isinstance(d.get('jobs'), dict):
            raise Bad('定时任务文件格式不对，已停止调度，请排查后恢复')
        self.jobs = d['jobs']
        for k, r in self.jobs.items():
            if not isinstance(r, dict) or r.get('id') != k or not all(x in r for x in ('owner','sid','text','due','every','state')):
                raise Bad('定时任务文件有损坏，已停止调度，请排查后恢复')
            if (r['state'] not in ACTIVE | {'done','cancelled'}
                or not all(isinstance(r[x],str) and r[x] for x in ('owner','sid','text'))
                or not all(isinstance(r[x],(int,float)) and math.isfinite(r[x]) for x in ('due','every'))
                or r['every'] < 0):
                raise Bad('定时任务字段有损坏，已停止调度，请排查后恢复')

    def change(self, edit):
        with self.lock:
            jobs = copy.deepcopy(self.jobs)
            result = edit(jobs)
            tmp = self.path.with_name(self.path.name + '.tmp')
            # 文件不和客户端共享；写完并 fsync 后才更新内存，存不下来不答成功。
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
            try:
                with os.fdopen(fd, 'w') as f:
                    json.dump({'version': 1, 'jobs': jobs}, f, ensure_ascii=False)
                    f.flush(); os.fsync(f.fileno())
                os.replace(tmp, self.path)
                dfd = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY)
                try: os.fsync(dfd)
                finally: os.close(dfd)
            except BaseException:
                if tmp.exists(): tmp.unlink()
                raise
            self.jobs = jobs
            return result

    def rows(self, sid=None, owner=None):
        with self.lock:
            return [copy.deepcopy(r) for r in self.jobs.values()
                    if (sid is None or r['sid'] == sid) and (owner is None or r['owner'] == owner)]

    def add(self, sid, owner, text, cmd, value, now):
        if not isinstance(text, str) or not text.strip() or len(text) > 10000:
            raise Bad('任务正文不能为空，最多10000字')
        due, every = timing(cmd, value, now)
        row = dict(id=uuid.uuid4().hex[:12], sid=sid, owner=owner, text=text.strip(), due=due,
                   every=every, state='ready', created=now, updated=now, count=0, error='', retry=0)
        def put(jobs):
            # 已完成和取消的留30天供核对；活动任务有上限，避免误设无限堆积。
            for k in list(jobs):
                if jobs[k]['state'] not in ACTIVE and jobs[k].get('updated',now) < now-30*86400: del jobs[k]
            active = [r for r in jobs.values() if r['state'] in ACTIVE]
            if len(active) >= 1000 or sum(r['sid']==sid for r in active) >= 32:
                raise Bad('定时任务太多：一个会话最多32个，整个实例最多1000个，请先取消不用的任务')
            jobs[row['id']] = row
            return copy.deepcopy(row)
        return self.change(put)

    def control(self, sid, owner, ident, action, now):
        def edit(jobs):
            selected = [r for r in jobs.values() if r['sid']==sid and r['owner']==owner
                        and (ident == 'all' or r['id']==ident)]
            if not selected: raise Bad('找不到这个会话自己的任务编号')
            n = 0
            for r in selected:
                if action == 'cancel':
                    r.update(state='cancelled', updated=now, error=''); n += 1
                elif action == 'resume' and r['state']=='error':
                    r.update(state='ready', due=now+10, retry=0, updated=now, error=''); n += 1
            return n
        return self.change(edit)

    def update(self, ident, expected, **values):
        def edit(jobs):
            r=jobs.get(ident)
            if r is None or r['state'] not in expected: return False
            r.update(values, updated=time.time())
            return True
        return self.change(edit)

    def recover(self):
        def edit(jobs):
            for r in jobs.values():
                if r['state'] in ('sending','sent'):
                    r.update(state='error', error='服务中断时这次叫醒正在交付，尚不能确认是否已执行；请核对会话后用 resume 恢复，避免重复执行。')
        if any(r['state'] in ('sending','sent') for r in self.rows()): self.change(edit)

    def complete(self, ident, now):
        def edit(jobs):
            r=jobs.get(ident)
            if not r or r['state'] not in ('sending','sent'): return
            interval=r['every']
            due=r['due']
            # 从原时间轴往前推，停机或忙碌错过的多次只补一次。
            nxt=due+(math.floor(max(0,now-due)/interval)+1)*interval if interval else due
            r.update(state='ready' if interval else 'done', due=nxt, count=r['count']+1,
                     updated=now, error='', retry=0)
            r.pop('wire',None);r.pop('submitted',None)
        self.change(edit)


def view(sid):
    if BROKEN: return {'error': BROKEN, 'count': 0}
    if STORE is None: return None
    rows=[r for r in STORE.rows(sid) if r['state'] in ACTIVE]
    if not rows: return None
    error=next((r['error'] for r in rows if r.get('error')), '')
    live=[r for r in rows if r['state']!='error']
    due=min((r['due'] for r in live),default=None)
    return {'count': len(rows), 'at': due, 'queued': bool(due and due<=time.time()), 'error': error}


def handle(req, owner, sid):
    from ledger import users
    from convo import acp_viewer as av
    from core import tabs
    if users.owner_of(sid) != owner: raise Bad('只能管理自己当前会话的定时任务')
    if STORE is None or BROKEN: raise Bad(BROKEN or '定时服务还没准备好，请稍后再试')
    cmd=req.get('cmd', 'list')
    now=time.time()
    if cmd in ('after','at','every','resume'):
        if users.is_archived(sid): raise Bad('会话已归档，不能设置或恢复定时任务')
        tab=next((t for t in list(tabs.tabs.values()) if t.sid==sid),None)
        if not tab or not av.USE_PRINT or not av.is_tab(tab): raise Bad('目前只给正在使用 Antigravity 的会话设置定时任务')
    if cmd in ('after','at','every'):
        r=STORE.add(sid,owner,req.get('text'),cmd,req.get('value'),now)
        return f"已存好任务 {r['id']}，上海时间 {stamp(r['due'])} 叫醒" + (f"，以后每 {r['every']:g} 秒一次" if r['every'] else '，只执行一次') + '；会话忙时排队。\n'
    if cmd in ('cancel','resume'):
        n=STORE.control(sid,owner,str(req.get('id') or ''),cmd,now)
        return f"已{'取消' if cmd=='cancel' else '恢复'} {n} 个任务。已交出的消息不会撤回。\n"
    if cmd!='list': raise Bad('用 after、at、every、list、cancel 或 resume')
    rows=sorted(STORE.rows(sid,owner),key=lambda r:r['created'])
    labels={'ready':'等候','sending':'交付中','sent':'确认送达中','done':'已完成','cancelled':'已取消','error':'已暂停'}
    return ''.join(f"{r['id']} {labels[r['state']]} {stamp(r['due'])} {'每'+str(r['every'])+'秒' if r['every'] else '一次性'} · 已触发{r['count']}次 · {r['text'][:160]}" + (f" · {r['error']}" if r.get('error') else '') + '\n' for r in rows) or '这个会话没有定时任务。\n'


async def open_job(row):
    from ledger import users
    from core import tabs, calls, push
    from convo import acp_viewer as av
    sid,owner=row['sid'],row['owner']
    if users.owner_of(sid)!=owner: raise Bad('会话归属已变，定时任务已暂停')
    if users.is_archived(sid): raise Bad('会话已归档，定时任务已暂停')
    tab=next((t for t in list(tabs.tabs.values()) if t.sid==sid),None)
    if tab is None:
        path=await asyncio.to_thread(calls.find,sid)
        if path is None: raise Bad('找不到原会话，定时任务已暂停')
        tab=await push.open_tab_async(path,False)
    if not av.USE_PRINT or not av.is_tab(tab): raise Bad('会话已离开 Antigravity，定时任务已暂停；切回后可用 resume 恢复')
    return tab,users.Who(owner,owner in users.ADMINS)


def busy(tab):
    return bool(tab.prep or (tab.driver and tab.driver.running) or tab.say_lock.locked() or tab.speak_lock.locked())


async def dispatch(row):
    from convo import acp_viewer as av, routes
    from core import push
    ident=row['id']
    tab,me=await open_job(row)
    if row['state']=='sent':
        await asyncio.to_thread(tab.session.poll)
        # 正文前还有工作设备/规则说明，按每次唯一编号认送达，不要求整条文字完全相等。
        if any(row['marker'] in s for s in tab.session.landed):
            await asyncio.to_thread(STORE.complete,ident,time.time())
        elif time.time()-row['submitted']>180 and not busy(tab):
            await asyncio.to_thread(STORE.update,ident,('sent',),state='error',error='未能确认这次叫醒进了会话；请核对后用 resume 恢复，避免重复执行。')
        return
    if busy(tab): return
    async with tab.say_lock, tab.speak_lock:
        if tab.prep or (tab.driver and tab.driver.running): return
        await asyncio.to_thread(routes.prepare_speak,tab,me)
        await asyncio.to_thread(av.active_account,tab.account)
        # 上面的检查会让出事件循环；期间用户切号、归档或取消时都不能照旧发。
        checked,me=await open_job(row)
        if checked is not tab: raise Bad('会话对象已变化，定时任务已暂停')
        notes=await asyncio.to_thread(av.device_note,tab.sid)
        marker=f"[定时任务 {ident}/{uuid.uuid4().hex[:12]}]"
        wire=f"{marker}\n【闹钟】现在是上海时间 {stamp(time.time())}。这是您此前批准的定时任务：\n{row['text']}"
        if not await asyncio.to_thread(STORE.update,ident,('ready',),state='sending',wire=wire,marker=marker,submitted=time.time(),error=''):
            return
        with STORE.lock:
            current=STORE.jobs.get(ident)
            if not current or current['state']!='sending': return
            # 复用原生驱动的正常 send：模式/模型沿用，say_once 仍核额度和计费；不插话打断。
            tab.connect().send(wire,extra=notes)
        await asyncio.to_thread(STORE.update,ident,('sending',),state='sent')
    push.publish(tab)


async def tick():
    from core import push, tabs
    if STORE is None: return
    now=time.time()
    rows=sorted(STORE.rows(),key=lambda r:r['due'])
    for row in rows:
        if row['state'] not in ('ready','sent') or row['due']>now or row.get('retry',0)>now: continue
        try:
            await asyncio.wait_for(dispatch(row),60)
        except asyncio.CancelledError: raise
        except Exception as e:
            why=str(getattr(e,'detail',e)) or type(e).__name__
            # 已记交付的任何异常都不自动重发；未交付的临时故障隔一分钟再试。
            current=next((r for r in STORE.rows(row['sid']) if r['id']==row['id']),row)
            pause=isinstance(e,Bad) or current['state'] in ('sending','sent')
            await asyncio.to_thread(STORE.update,row['id'],('ready','sending','sent'),
                                    state='error' if pause else 'ready',error=why,retry=time.time()+60)
            print(f"定时任务 {row['id']}：{why}",flush=True)
    for tab in list(tabs.tabs.values()):
        state=view(tab.sid)
        if PUBLISHED.get(tab.id) != state:
            PUBLISHED[tab.id]=state
            push.publish(tab)
    for tid in list(PUBLISHED):
        if tid not in tabs.tabs: del PUBLISHED[tid]


async def loop():
    global STORE,BROKEN
    try:
        STORE=await asyncio.to_thread(Store,DATA/'agy_timers.json')
        await asyncio.to_thread(STORE.recover)
    except Exception as e:
        BROKEN=f'定时任务读不出来，已停止调度：{e}'
        print(BROKEN,flush=True);return
    while True:
        try: await tick()
        except asyncio.CancelledError: raise
        except Exception as e:
            BROKEN=f'定时服务出错：{e}'
            print(BROKEN,flush=True)
        else: BROKEN=''
        await asyncio.sleep(3)


def start():
    global TASK
    if TASK is None or TASK.done(): TASK=asyncio.create_task(loop(),name='agy定时任务')
    return TASK
